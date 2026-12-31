#!/usr/bin/env python3
"""
device_registry: small named values that this Pi's device modules keep and share (0.25). Standard library only.

It runs as its own user (kyle-registry), with no network and nothing else to do, and answers one JSON line each way on a
Unix socket. The kernel says who is calling:

- a module (dm-<name>): its own items, and those of others whose level lets it read them. class Shared in
  device_module.py is the Python side; any language can send the same lines.
- the Pi's shared mic (sense-mic, sense_mic.py): tc.sense/mic, which says where modules get its sound. Nobody else
  changes it, the owner's AI neither.
- the screen helper (kyle-helper): the owner's AI, through Kyle (ai.*). It never gets a secret's value, so nothing that
  talks to the internet or to a web page ever holds one.

An item is tc.birds/place: a prefix, then the module's own name for it. The prefix is worked out here from who signed the
module (device_module.signed_as), never taken from the module: tc.<name> for ours, tcx.<name> for another maker's that
we signed, <name> for any other. tc.home/ belongs to all of ours together. So an unsigned module can't pass for a signed
one, and one that was changed by hand loses the signed one's items.

    define {name, level, about, secret, check}   what an item is; anything left out stays as it was
    set {name, value, only_if_new, rev}          {name, saved, rev}
    get {name}                                   {value, rev}, both null when it isn't there or isn't the caller's to read
    delete {name}                                {deleted}
    list                                         the items the caller may read, without values
    whoami                                       {prefix, by}
    ai.list, ai.read, ai.write, ai.delete        for the helper
    changes {since, boot}                        for the helper: what changed, and which modules to tell

Items stay when their module is removed, and go with a reset. Values aren't encrypted: whoever has the card has them.
"""
import json, os, re, sys, threading, time

sys.path[:0] = [os.path.dirname(os.path.realpath(__file__)), '/usr/local/share/kyle-pi']
import device_module as dm

DIR = os.environ.get('DEVICE_REGISTRY_DIR', '/var/lib/device-registry')
SOCKET = os.environ.get('DEVICE_REGISTRY_SOCKET', '/run/device-registry/registry.sock')
HELPER = 'kyle-helper'
HOME = 'tc.home'
OWN = {'sense-mic': 'sense'}   # the Pi's own services, by user: no module can have these names
LEVELS = ('module', 'signed', 'all')
PREFIX = re.compile(r'^(tcx?\.)?[a-z][a-z0-9_]{0,28}$')
KEY = re.compile(r'^[a-z][a-z0-9_.]{0,59}$')
MAX_VALUE, MAX_ITEMS, MAX_BYTES = 12 * 1024, 64, 256 * 1024    # a value; one prefix's items, and all their values


class Refused(dm.IPCError):
    pass


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


class Registry:
    def __init__(self, folder=DIR, signed=dm.signed_as, now=time.time, log=dm.log):
        self.dir, self.signed, self.now, self.log = folder, signed, now, log
        self.lock = threading.RLock()
        self.items = {}                  # prefix -> {key: item}
        self.seq, self.moved = 0, {}     # counts changes; name -> the count at its last one
        self.boot = os.urandom(6).hex()  # a new run: the helper starts its count again
        self.asked = {}                  # name -> modules that asked for it before it was there
        os.makedirs(folder, mode=0o700, exist_ok=True)
        for f in sorted(os.listdir(folder)):
            if f.endswith('.json') and PREFIX.match(f[:-5]):
                self._load(f[:-5])

    # -- on disk: one file for each prefix, replaced whole, so a power cut leaves the old one

    def _path(self, prefix):
        return os.path.join(self.dir, prefix + '.json')

    def _load(self, prefix):
        try:
            with open(self._path(prefix)) as f:
                items = json.load(f)
            self.items[prefix] = {k: i for k, i in items.items() if KEY.match(k) and i['level'] in LEVELS and isinstance(i['readers'], dict)}
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as e:
            self.log('registry:', prefix, 'can\'t be read, so it was put aside:', type(e).__name__)
            os.replace(self._path(prefix), self._path(prefix) + '.bad')

    def _save(self, prefix, items):
        """Written before it counts: when the disk refuses, nothing changed."""
        path = self._path(prefix)
        fd = os.open(path + '.part', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(items, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + '.part', path)
        d = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
        self.items[prefix] = items

    # -- who may do what

    def me(self, module):
        by = 'kyle' if module in OWN.values() else (self.signed(module) or {}).get('by', 'none')
        return {'module': module, 'by': by, 'prefix': dm.shared_prefix(module, by)}

    @staticmethod
    def split(name, me=None):
        if isinstance(name, str):
            prefix, slash, key = name.rpartition('/')
            if not slash and me:
                prefix = me['prefix']
            if PREFIX.match(prefix) and KEY.match(key):
                return prefix, key
        raise Refused('bad_args', 'A name is like "place", or "tc.birds/place" for another module\'s: lowercase letters, digits, _ and dots.')

    @staticmethod
    def owns(me, prefix):
        return prefix == me['prefix'] or (prefix == HOME and me['by'] == 'kyle')

    def reads(self, me, prefix, item):
        return self.owns(me, prefix) or item['level'] == 'all' or (item['level'] == 'signed' and me['by'] in dm.SIGNERS_OF)

    def _mine(self, name, me):
        prefix, key = self.split(name, me)
        if not self.owns(me, prefix):
            raise Refused('not_yours', f'Only {prefix}\'s own module changes its items. Yours are {me["prefix"]}/...')
        return prefix, key

    # -- changing

    def _put(self, prefix, key, item):
        """Keep a changed item (None: gone), within the prefix's limits."""
        items = dict(self.items.get(prefix) or {})
        if item is None:
            items.pop(key, None)
        else:
            if key not in items and len(items) >= MAX_ITEMS:
                raise Refused('full', f'{prefix} has {MAX_ITEMS} items, the most it can.')
            items[key] = item
            if sum(size(i['value']) for i in items.values() if i['value'] is not None) > MAX_BYTES:
                raise Refused('full', f'{prefix}\'s items come to over {MAX_BYTES // 1024} KB.')
        self._save(prefix, items)

    def _moved(self, name):
        self.seq += 1
        self.moved[name] = self.seq

    def _value(self, prefix, key, item, value, who):
        if not isinstance(value, dict):
            raise Refused('bad_args', 'A value is a JSON object, like {"pct": 40}.')
        if size(value) > MAX_VALUE:
            raise Refused('too_big', f'A value is up to {MAX_VALUE // 1024} KB.')
        # Counted on from the last one even after a delete, so a revision never means two values.
        rev = max(item['rev'], int(self.now() * 1000)) + 1
        self._put(prefix, key, {**item, 'value': value, 'rev': rev, 'at': int(self.now()), 'who': who})
        self._moved(f'{prefix}/{key}')
        return rev

    @staticmethod
    def new():
        return {'value': None, 'level': 'module', 'secret': False, 'about': '', 'check': False, 'module': None,
                'rev': 0, 'at': None, 'who': None, 'readers': {}}

    # -- a module's calls

    def define(self, me, a):
        prefix, key = self._mine(a.get('name'), me)
        old = (self.items.get(prefix) or {}).get(key)
        item = {**(old or self.new())}
        if a.get('level') is not None:
            if a['level'] not in LEVELS:
                raise Refused('bad_args', f'level is one of {", ".join(LEVELS)}.')
            item['level'] = a['level']
        if a.get('about') is not None:
            item['about'] = ' '.join(str(a['about']).split())[:dm.ABOUT_MAX]
        if a.get('secret') is not None:
            if item['secret'] and a['secret'] is not True and item['value'] is not None:
                raise Refused('secret', 'It\'s a secret with a value. Delete it first: a secret isn\'t opened up later.')
            item['secret'] = a['secret'] is True
        if item['secret'] and item['level'] == 'all':
            raise Refused('bad_args', 'A secret can\'t be for all modules.')
        item['check'], item['module'] = a.get('check') is True, me['module']
        if item != old:
            self._put(prefix, key, item)
            if old and old['level'] != item['level']:
                self._moved(f'{prefix}/{key}')
        return {'name': f'{prefix}/{key}'}

    def set(self, me, a):
        prefix, key = self._mine(a.get('name'), me)
        item = (self.items.get(prefix) or {}).get(key) or {**self.new(), 'module': me['module']}
        name = f'{prefix}/{key}'
        if a.get('only_if_new') and item['value'] is not None:
            return {'name': name, 'saved': False, 'rev': item['rev']}
        self._expect(a, item)
        if a.get('value') == item['value'] and item['value'] is not None:
            return {'name': name, 'saved': True, 'rev': item['rev']}    # the same again: no news, and no write
        return {'name': name, 'saved': True, 'rev': self._value(prefix, key, item, a.get('value'), me['module'])}

    @staticmethod
    def _expect(a, item):
        if a.get('rev') is not None and a['rev'] != item['rev']:
            raise Refused('changed', 'It changed since you read it. Read it again.')

    def get(self, me, a):
        prefix, key = self.split(a.get('name'), me)
        name, item = f'{prefix}/{key}', (self.items.get(prefix) or {}).get(key)
        if item is None or item['value'] is None or not self.reads(me, prefix, item):
            # The same answer for all three, so nobody can feel out what's there. Told later if it becomes theirs to read.
            if len(self.asked) < 1000 or name in self.asked:
                self.asked.setdefault(name, set()).add(me['module'])
            return {'value': None, 'rev': None}
        if me['module'] != item['module']:
            known = me['module'] in item['readers']
            item['readers'][me['module']] = int(self.now())
            if not known:   # the time alone is kept with the next write: reading shouldn't wear the card
                self._save(prefix, self.items[prefix])
        return {'value': item['value'], 'rev': item['rev']}

    def delete(self, me, a):
        prefix, key = self._mine(a.get('name'), me)
        return self._delete(prefix, key)

    def _delete(self, prefix, key):
        item = (self.items.get(prefix) or {}).get(key)
        if item is None:
            return {'deleted': False}
        name = f'{prefix}/{key}'
        self.asked.setdefault(name, set()).update(item['readers'])
        self._put(prefix, key, None)
        self._moved(name)
        return {'deleted': True}

    @staticmethod
    def shown(name, i):
        return {'name': name, 'level': i['level'], 'about': i['about'], **({'secret': True} if i['secret'] else {}), 'set': i['value'] is not None}

    def list(self, me, a):
        return [self.shown(f'{p}/{k}', i) for p in sorted(self.items) for k, i in sorted(self.items[p].items()) if self.reads(me, p, i)]

    def whoami(self, me, a):
        return {'prefix': me['prefix'], 'by': me['by']}

    # -- the owner's AI, through the helper

    def _changeable(self, a):
        prefix, key, item = self._item(a)
        if prefix in ('tc.' + m for m in OWN.values()):
            raise Refused('not_yours', 'That one is the Pi\'s own. sense.mic chooses the mic.')
        return prefix, key, item

    def _item(self, a):
        prefix, key = self.split(a.get('name'))
        item = (self.items.get(prefix) or {}).get(key)
        if item is None:
            raise Refused('unknown', 'There\'s no item of that name. shared.read with no name lists them.')
        return prefix, key, item

    def _told(self, name, i):
        """An item for the AI and for Kyle: everything but its value."""
        day = lambda t: time.strftime('%Y-%m-%d', time.gmtime(t))
        return {**self.shown(name, i), 'module': i['module'], **({'changed': day(i['at']), 'by': i['who']} if i['at'] else {}),
                'read_by': {m: day(t) for m, t in sorted(i['readers'].items())}}

    def ai_list(self, a):
        return [self._told(f'{p}/{k}', i) for p in sorted(self.items) for k, i in sorted(self.items[p].items())]

    def ai_read(self, a):
        prefix, key, i = self._item(a)
        return {**self._told(f'{prefix}/{key}', i), 'rev': i['rev'], 'check': i['check'], **({} if i['secret'] else {'value': i['value']})}

    def ai_write(self, a):
        """checked: the helper asked the module that owns it (shared.check). Only an item that a module made."""
        prefix, key, i = self._changeable(a)
        if i['check'] and a.get('checked') is not True:
            raise Refused('check', 'Its module checks what\'s saved here first.')
        self._expect(a, i)
        return {'rev': self._value(prefix, key, i, a.get('value'), 'ai')}

    def ai_delete(self, a):
        prefix, key, _ = self._changeable(a)
        return self._delete(prefix, key)

    def changes(self, a):
        """{seq, boot, tell: {module: [names]}}: what changed since the count the helper has, for the modules that have read
        it (or asked for it before it was there) and may read it. A count from another run: again true, and nobody named."""
        if a.get('boot') != self.boot:
            return {'seq': self.seq, 'boot': self.boot, 'again': True, 'tell': {}}
        tell = {}
        for name, n in sorted(self.moved.items(), key=lambda x: x[1]):
            if n <= (a.get('since') or 0):
                continue
            prefix, key = self.split(name)
            item = (self.items.get(prefix) or {}).get(key)
            who = set(self.asked.get(name) or ()) | set(item['readers'] if item else ()) | ({item['module']} if item and item['module'] else set())
            for module in who:
                if item is None or self.reads(self.me(module), prefix, item):
                    tell.setdefault(module, []).append(name)
        return {'seq': self.seq, 'boot': self.boot, 'tell': tell}

    # -- the socket

    MODULE_OPS = {'define': define, 'set': set, 'get': get, 'delete': delete, 'list': list, 'whoami': whoami}
    HELPER_OPS = {'ai.list': ai_list, 'ai.read': ai_read, 'ai.write': ai_write, 'ai.delete': ai_delete, 'changes': changes}

    def handle(self, msg, fds, user):
        op = msg.get('op') if isinstance(msg, dict) else None
        module = user[3:] if user.startswith('dm-') else OWN.get(user)
        ops = self.MODULE_OPS if module else self.HELPER_OPS if user == HELPER else {}
        if op not in ops:
            raise Refused('unknown', f'The registry has no {op} for {user}.')
        with self.lock:
            return {'ok': True, 'value': ops[op](self, self.me(module), msg) if module else ops[op](self, msg)}


def main():
    os.umask(0o077)
    r = Registry()
    dm.log('device-registry:', sum(len(i) for i in r.items.values()), 'items, listening on', SOCKET)
    # Anyone may open the socket; the kernel says who they are, and only modules and the helper get an answer.
    dm.serve(SOCKET, r.handle, allow=lambda u: u == HELPER or u in OWN or (u or '').startswith('dm-'), mode=0o666)


if __name__ == '__main__':
    main()
