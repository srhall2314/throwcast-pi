#!/usr/bin/env python3
"""
module_host: the screen helper's side of device modules (0.17). Standard library only.

Every 5 s it reads /opt/device-modules/*/module.json, looks at the USB devices plugged in, and keeps each module whose
hardware is there running (kyle-pi-root starts and stops device-module@<name>). For the running ones it asks each its
state over its socket: its tools and streams (hello, when its rev changes), whether it's busy, its reading for a live
session. The helper merges their tools and streams into this Pi's declaration, routes device_action calls by the
module's name, sends readings in a session, and posts each module's notices to the owner's Inbox.

It knows nothing about any one device.
"""
import glob, json, os, re, threading, time

import device_module as dm

RUN_DIR = os.environ.get('DEVICE_MODULES_RUN', '/run/device-modules')
STATE_DIR = os.environ.get('DEVICE_MODULES_STATE', '/var/lib/device-modules')
REGISTRY = os.environ.get('DEVICE_REGISTRY_SOCKET', '/run/device-registry/registry.sock')
USB_SYSFS = os.environ.get('DEVICE_USB_SYSFS', '/sys/bus/usb/devices')
GONE_AFTER = 30      # s: hardware gone this long (and the module not busy): stopped
RETRY_START = 60     # s: a module that didn't come up is asked again after this
UNCLAIMED_EVERY = 600  # s: new hardware asks kyle-update (our signed modules) at most this often
MAX_FILE = 50 * 1024 * 1024  # what Kyle sends a device (protocol section 17)
ROWS_EVERY = 60       # s: modules' rows go to Kyle at most this often
ROWS_WAIT = 600      # s: after no board is chosen, or Kyle is out of reach or full, before asking again
SHA256 = re.compile(r'^[0-9a-f]{64}$')


def usb_ids(sysfs=None):
    """The vid:pid of every USB device plugged in, lowercase."""
    out = set()
    for d in glob.glob(os.path.join(sysfs or USB_SYSFS, '*')):
        try:
            with open(os.path.join(d, 'idVendor')) as f:
                v = f.read().strip().lower()
            with open(os.path.join(d, 'idProduct')) as f:
                p = f.read().strip().lower()
            out.add(f'{v}:{p}')
        except OSError:
            pass
    return out


def wanted(manifest, ids):
    d = manifest['detect']
    if d == 'always':
        return True
    return any(u in ids or (u.endswith(':*') and any(i.startswith(u[:5]) for i in ids)) for u in d['usb'])


def is_file(v):
    """A file Kyle sent for a "file" argument: {id, name, type, bytes, sha256, url} (protocol section 17)."""
    return isinstance(v, dict) and isinstance(v.get('url'), str) and isinstance(v.get('id'), str) and 'sha256' in v and 'bytes' in v


def take_files(args, fetch):
    """The args with each file Kyle sent fetched by the helper: (args, fds). Each file becomes {id, name, type, bytes,
    sha256, fd: n}, n its place in fds; the module gets the open files over its socket and never the link or the
    screen's cookie. fetch(handle) -> an fd open on the checked bytes, or raises dm.ToolError. Up to dm.MAX_FDS files."""
    out, fds = {}, []
    try:
        for k, v in (args or {}).items():
            if not is_file(v):
                out[k] = v
                continue
            if len(fds) >= dm.MAX_FDS:
                raise dm.ToolError('bad_args', f'At most {dm.MAX_FDS} files in one call.')
            if not isinstance(v['bytes'], int) or not 0 <= v['bytes'] <= MAX_FILE or not isinstance(v['sha256'], str) \
                    or not SHA256.match(v['sha256']):
                raise dm.ToolError('bad_args', f'{k}: the file from Kyle is not right (size or checksum).')
            fds.append(fetch(v))
            name = os.path.basename(str(v.get('name') or 'file').replace('\\', '/'))[:120] or 'file'
            out[k] = {'id': v['id'][:64], 'name': name, 'type': str(v.get('type') or '')[:100], 'bytes': v['bytes'],
                      'sha256': v['sha256'], 'fd': len(fds) - 1}
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise
    return out, fds


def tool_ok(name, t):
    return isinstance(t, dict) and isinstance(t.get('name'), str) and t['name'].startswith(name + '.') \
        and dm.NAME.match(t['name'].split('.', 1)[1] or '-') is not None


def own_tools(name, hello):
    return [t for t in (hello or {}).get('tools') or [] if tool_ok(name, t)][:dm.TOOLS_MAX]


def read_known(path):
    """{module: its actions as it last declared them}, from the file Host.remember keeps. Unreadable: none."""
    try:
        with open(path) as f:
            o = json.load(f)
    except (OSError, TypeError, ValueError):
        return {}
    known = {n: own_tools(n, {'tools': t}) for n, t in o.items() if isinstance(t, list)} if isinstance(o, dict) else {}
    return {n: t for n, t in known.items() if t}


def stream_ok(name, s):
    return isinstance(s, dict) and isinstance(s.get('name'), str) and dm.NAME.match(s['name']) is not None


class Running:
    """One module the helper keeps: its manifest, its last hello and state."""

    def __init__(self, manifest):
        self.manifest = manifest
        self.name = manifest['name']
        self.hello, self.rev, self.state = None, None, None
        self.started_at = 0.0
        self.gone_since = None
        self.up = False
        self.setup = None  # what kyle-pi-root last said when it was asked to start it: started, installing or files_failed

    @property
    def socket(self):
        return os.path.join(RUN_DIR, self.name, 'module.sock')


class Host:
    def __init__(self, ask, log=print, modules_dir=None, call=None, ids=None, notices=None, save_rows=None, known=None):
        """ask(op, args): the root service (kyle-pi-root). notices: the helper's Inbox queue (add(id, event, notice)).
        save_rows(module, rows): (HTTP status, Kyle's answer) for a module's rows. known: the file that keeps each
        module's actions as it last declared them, so they can still be read while its hardware is off (0.28)."""
        self.ask, self.log = ask, log
        self.dir = modules_dir or dm.MODULES_DIR
        self.call = call or dm.call
        self.ids = ids or usb_ids
        self.notices = notices
        self.save_rows, self.rows_at = save_rows, {}  # name -> when its rows may next go
        self.mods = {}          # name -> Running
        self.known_path, self.known = known, read_known(known)  # name -> its actions as it last declared them
        self.bad = {}           # name -> why its manifest isn't loaded (logged once)
        self.lock = threading.Lock()
        self.changes = 0        # counts up when tools or streams change
        self.reloaded = 'unset'
        self.on_unclaimed = None  # fn(): new USB hardware no module here claims (the helper starts kyle-update)
        self.seen_ids, self.unclaimed_at = None, 0.0
        self.scanned = False    # the folder has been read once: before that, entries() knows nothing
        self.checked = {}       # name -> (its manifest, who signed it), until it has started once
        self.shares, self.seq, self.registry_run = {}, 0, None

    # -- what the helper asks

    def names(self):
        with self.lock:
            return {n for n, r in self.mods.items() if r.up}

    def has(self, name):
        """Is it on this Pi, running or not?"""
        with self.lock:
            return name in self.mods

    def tools(self):
        out = []
        with self.lock:
            for n in sorted(self.mods):
                r = self.mods[n]
                if r.up and r.hello:
                    out += own_tools(n, r.hello)
        return out

    def remember(self):
        """Keep each running module's actions, and drop those of a module that's gone. On disk only when they change."""
        with self.lock:
            live = {n: own_tools(n, r.hello) for n, r in self.mods.items() if r.up}
            known = {n: live.get(n) or self.known.get(n) for n in self.mods}
            known = {n: t for n, t in known.items() if t}
            if known == self.known:
                return
            self.known = known
        if self.known_path:
            try:
                dm.private_write(self.known_path, json.dumps(known))
            except OSError as e:
                self.log('modules: their actions not saved:', e)

    def streams(self):
        out = []
        with self.lock:
            for n in sorted(self.mods):
                r = self.mods[n]
                if r.up and r.hello:
                    out += [s for s in r.hello.get('streams') or [] if stream_ok(n, s)][:dm.STREAMS_MAX]
        return out

    @staticmethod
    def why(r):
        """Why a module isn't running (protocol 1.9): off (its hardware is off or unplugged), setting_up (its packages and
        files are being fetched) or download_failed (a file didn't come or wasn't the right one: tried again within the
        hour, or when the Pi starts). None: this Pi can't tell, like a program that was just started."""
        if r.up or r.gone_since:
            return 'off'
        return {'installing': 'setting_up', 'files_failed': 'download_failed'}.get(r.setup)

    def entries(self, shares=None):
        """The modules on this Pi, for the modules message (protocol 1.6): each with its version and own words, whether
        it's running, who signed it (which this Pi says, never the module), its settings, what it shares (shares: from
        shared_items), its tools, and while it runs its streams. One whose hardware is off or unplugged is still here, not
        running, with the tools it last had, so an AI can plan with them (0.28); one taken off the Pi isn't listed."""
        def entry(n, m):
            # A title that only repeats the name (none in the manifest) isn't sent.
            words = {k: m[k] for k in ('title', 'about', 'instructions') if m.get(k) and not (k == 'title' and m[k] == n)}
            r = self.mods[n]
            rows = (r.hello or {}).get('rows')
            who = self.signed(n, m)
            up = r.up and r.hello or {}
            tools = own_tools(n, up)
            # Running with no tools where it had some: its program is up, and the thing itself isn't answering (available).
            running = r.up and bool(tools or not self.known.get(n))
            why = None if running else self.why(r)
            return {'name': n, 'version': m['version'], **words, 'running': running, **({'why': why} if why else {}), 'signed': who['by'],
                    **({'maker': m['author']} if m['author'] else {}), **({'rows': rows} if isinstance(rows, dict) else {}),
                    'tools': tools or self.known.get(n) or [],
                    'streams': [s for s in up.get('streams') or [] if stream_ok(n, s)][:dm.STREAMS_MAX],
                    'settings': m['settings'], 'shares': (shares or {}).get(n, [])}
        with self.lock:
            return [entry(n, r.manifest) for n, r in sorted(self.mods.items())]

    def signed(self, name, manifest):
        """Who signed it: as its unit found when it last started, or, before a first start, as its folder is now."""
        who = dm.signed_as(name)
        if who is None:
            # Read through once for each manifest: a folder can hold a lot.
            key = json.dumps(manifest, sort_keys=True)
            if self.checked.get(name, ('',))[0] != key:
                self.checked[name] = (key, dm.check_signed(name, self.dir))
            who = self.checked[name][1]
        return who

    # -- the registry (device_registry.py): the owner's AI reads and changes items here, and modules hear of changes

    def ask_registry(self, op, **a):
        try:
            r = self.call(REGISTRY, {'op': op, **a}, timeout=10)
        except dm.IPCError:
            raise dm.ToolError('unavailable', 'The Pi\'s shared items can\'t be reached now. Try again in a moment.')
        if not r.get('ok'):
            raise dm.ToolError(r.get('code') or 'failed', r.get('error') or 'It failed on the Pi.')
        return r.get('value')

    def shared(self, action, a):
        """shared.read, shared.write and shared.delete, from the owner's AI. A secret's value never comes this far."""
        name = a.get('name')
        if action == 'read':
            if name:
                i = self.ask_registry('ai.read', name=name)
                i.pop('check', None)
                return i
            items = self.ask_registry('ai.list')
            out = {'items': items}
            # An answer is up to 16 KB: past that, names and levels only.
            return out if len(json.dumps(out)) < dm.MAX_ANSWER else \
                {'items': [{k: i[k] for k in ('name', 'level') if k in i} for i in items], 'note': 'Too many to describe here. Read one by its name for the rest.'}
        if not name:
            raise dm.ToolError('bad_args', 'name is an item\'s full name, as shared.read lists it.')
        if action == 'delete':
            return self.ask_registry('ai.delete', name=name)
        if action != 'write':
            raise dm.ToolError('unknown', f'There\'s no shared.{action}.')
        i = self.ask_registry('ai.read', name=name)
        rev = a.get('rev') if a.get('rev') is not None else i['rev']
        if i['check']:
            with self.lock:
                r = self.mods.get(i['module'])
            if not r or not r.up:
                raise dm.ToolError('unavailable', f'{i["module"]} checks what\'s saved here, and it isn\'t running. Nothing was changed.')
            try:
                ok = self.call(r.socket, {'op': 'shared.check', 'name': name, 'value': a.get('value')}, timeout=30)
            except dm.IPCError:
                raise dm.ToolError('unavailable', f'{i["module"]} checks what\'s saved here, and it didn\'t answer. Nothing was changed.')
            if not ok.get('ok'):
                raise dm.ToolError('refused', ok.get('error') or f'{i["module"]} refused that value.')
        self.ask_registry('ai.write', name=name, value=a.get('value'), rev=rev, checked=True)
        return {'saved': name}

    def shared_items(self):
        """What each module shares, for Kyle: {module: [{name, level, about, secret?}]}, never a value. The last answer stands
        while the registry can't be reached."""
        try:
            items = self.ask_registry('ai.list')
        except dm.ToolError:
            return self.shares
        out = {}
        for i in items:
            out.setdefault(i['module'], []).append({k: i[k] for k in ('name', 'level', 'about', 'secret') if i.get(k)})
        # Items an unsigned copy left behind (or the signed one, before it) aren't the running module's.
        mine = lambda n: ('tc.home/', dm.shared_prefix(n, self.signed(n, self.mods[n].manifest)['by']) + '/')
        with self.lock:
            self.shares = {n: [x for x in l if x['name'].startswith(mine(n))][:64] for n, l in out.items() if n in self.mods}
        return self.shares

    def relay_shared(self):
        """Tell each running module that something it reads has changed: its name, which the module then reads again."""
        try:
            c = self.ask_registry('changes', since=self.seq, boot=self.registry_run)
        except dm.ToolError:
            return
        with self.lock:
            up = {n: r.socket for n, r in self.mods.items() if r.up}
        # Another run of the registry has forgotten who was told: every module looks again.
        tell = {n: [] for n in up} if c.get('again') else {n: names for n, names in c['tell'].items() if n in up}
        for n, names in tell.items():
            try:
                self.call(up[n], {'op': 'shared.changed', 'names': names}, timeout=5)
            except dm.IPCError:
                pass
        self.seq, self.registry_run = c['seq'], c['boot']

    def busy(self, name):
        with self.lock:
            r = self.mods.get(name)
            return bool(r and r.state and r.state.get('busy'))

    def run(self, name, action, args, timeout=120, fetch=None, picture=None):
        """A device tool: its value, or dm.ToolError with the module's code and words. fetch gets the files Kyle sent
        (take_files); without one a file argument is refused. picture(base64) sends the answer's picture to Kyle (0.27) and
        answers None, or why it couldn't; without one the picture is dropped."""
        with self.lock:
            r = self.mods.get(name)
            here = r is not None and wanted(r.manifest, self.seen_ids or set())
        if r and not r.up and not here:
            raise dm.ToolError('offline', f'{name} is offline: its hardware is off or unplugged. Nothing was done. It works again once it\'s on and plugged in')
        if not r or not r.up:
            why = {'setting_up': 'It\'s still downloading and setting up, which can take several minutes.',
                   'download_failed': 'A file it needs didn\'t download. The Pi tries again within the hour, or when it restarts.'}.get(r and self.why(r))
            raise dm.ToolError('unavailable', f'{name} isn\'t running on this Pi.' + (f' {why}' if why else ''))
        if any(is_file(v) for v in (args or {}).values()) and not fetch:
            raise dm.ToolError('unavailable', 'This Pi can\'t take files yet.')
        args, fds = take_files(args, fetch) if fetch else (args or {}, [])
        try:
            a = self.call(r.socket, {'op': 'run', 'action': action, 'args': args}, fds=fds, timeout=timeout)
        except dm.IPCError as e:
            raise dm.ToolError('unavailable', f'{name} isn\'t answering on this Pi ({e.code}).')
        finally:
            for fd in fds:
                os.close(fd)
        if not a.get('ok'):
            raise dm.ToolError(a.get('code') or 'failed', a.get('error') or 'It failed on the Pi.')
        value = a.get('value')
        if picture and isinstance(a.get('image'), str):
            # What was asked for is done by now, so a picture that didn't go is a note, not a failure.
            problem = picture(a['image'])
            if problem:
                value = {**(value if isinstance(value, dict) else {'value': value}), 'picture_problem': problem}
        return value

    def settings(self):
        """[(name, title, items)] for the running modules that have settings (module.json's settings)."""
        with self.lock:
            return [(n, r.manifest['title'], r.manifest['settings']) for n, r in sorted(self.mods.items())
                    if r.up and r.manifest.get('settings')]

    def screen_run(self, name, action, args):
        """An action asked for by one of the owner's apps on this screen: only those the module's manifest names."""
        with self.lock:
            r = self.mods.get(name) if isinstance(name, str) else None
        if not r or not r.up:
            raise dm.ToolError('unavailable', 'That module isn\'t running on this Pi.')
        if action not in r.manifest['screen']:
            raise dm.ToolError('not_allowed', f'{name} lets apps on the screen call: {", ".join(r.manifest["screen"]) or "nothing"}.')
        return self.run(name, action, args, timeout=30)

    def dismissed(self, name, job):
        """Its status card was tapped away: the module may want to know (an alarm snoozes)."""
        with self.lock:
            r = self.mods.get(name)
        if r and r.up:
            try:
                self.call(r.socket, {'op': 'dismissed', 'job': job}, timeout=5)
            except dm.IPCError:
                pass

    def statuses(self):
        """[(module, status)] for the running modules with a long job to show (their last state's status card)."""
        out = []
        with self.lock:
            for name, r in sorted(self.mods.items()):
                st = r.up and r.state and dm.clean_status(r.state.get('status'))
                if st:
                    out.append((name, st))
        return out

    def reading(self, name):
        """A running module's latest reading's data (its telemetry), or None."""
        with self.lock:
            r = self.mods.get(name)
            x = r and r.up and r.state and r.state.get('reading')
        return x.get('data') if isinstance(x, dict) and isinstance(x.get('data'), dict) else None

    def readings(self):
        """[(stream, data)] from the running modules' last state: what goes up in a live session."""
        out = []
        with self.lock:
            for r in self.mods.values():
                x = r.up and r.state and r.state.get('reading')
                if isinstance(x, dict) and isinstance(x.get('stream'), str) and isinstance(x.get('data'), dict):
                    out.append((x['stream'], x['data']))
        return out

    # -- keeping them running

    def scan(self):
        """The manifests here now, checked; a bad one is logged once and left out."""
        found = {}
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            names = []
        for n in names:
            folder = os.path.join(self.dir, n)
            if not os.path.isdir(folder) or n.startswith('.'):
                continue
            try:
                found[n] = dm.read_manifest(folder)
                self.bad.pop(n, None)
            except dm.ManifestError as e:
                if self.bad.get(n) != str(e):
                    self.log('modules:', n, 'not loaded:', e)
                self.bad[n] = str(e)
        return found

    def tick(self, now=None):
        now = now or time.time()
        manifests = self.scan()
        ids = self.ids()
        if self.seen_ids is not None and ids - self.seen_ids and self.on_unclaimed and now - self.unclaimed_at > UNCLAIMED_EVERY:
            claimed = lambda i: any(wanted(m, {i}) for m in manifests.values() if m['detect'] != 'always')
            if any(not claimed(i) for i in ids - self.seen_ids):
                self.unclaimed_at = now
                try:
                    self.on_unclaimed()
                except Exception as e:
                    self.log('modules: asking for an update failed:', e)
        self.seen_ids = ids
        before = (json.dumps(self.tools(), sort_keys=True), json.dumps(self.streams(), sort_keys=True))
        for n, m in manifests.items():
            with self.lock:
                r = self.mods.get(n)
                if r and r.manifest != m:
                    r.manifest, r.hello, r.rev, r.setup = m, None, None, None  # a changed manifest: ask hello again
                if not r:
                    r = self.mods[n] = Running(m)
            if wanted(m, ids):
                r.gone_since = None
                self.keep(r, now)
            else:
                r.gone_since = r.gone_since or now
                if r.started_at:
                    self.refresh(r)  # still running: its busy and readings, until it stops
                if now - r.gone_since >= GONE_AFTER and r.started_at and not (r.state or {}).get('busy'):
                    self.stop(r)
        for n in [n for n in list(self.mods) if n not in manifests]:
            self.stop(self.mods[n])
            with self.lock:
                self.mods.pop(n, None)
        self.remember()
        self.scanned = True
        after = (json.dumps(self.tools(), sort_keys=True), json.dumps(self.streams(), sort_keys=True))
        if after != before:
            self.changes += 1
        return after != before

    def keep(self, r, now):
        try:
            st = self.call(r.socket, {'op': 'state'}, timeout=5)
            st = st.get('value') if st.get('ok') else None
        except dm.IPCError:
            st = None
        if not st:
            if r.up:
                self.log('modules:', r.name, 'stopped answering')
            r.up, r.state = False, None
            if now - r.started_at >= RETRY_START:
                r.started_at = now
                try:
                    v = self.ask('modules.start', {'name': r.name}) or {}
                    r.setup = v.get('state')
                    self.log('modules:', r.name, r.manifest['version'], v.get('state') or 'asked to start')
                except Exception as e:
                    self.log('modules:', r.name, 'start failed:', e)
            return
        r.state, r.setup = st, None
        if not r.up or st.get('rev') != r.rev or r.hello is None:
            try:
                h = self.call(r.socket, {'op': 'hello'}, timeout=10)
            except dm.IPCError:
                return
            if h.get('ok') and isinstance(h.get('value'), dict):
                r.hello, r.rev = h['value'], st.get('rev')
                if not r.up:
                    self.log('modules:', r.name, (r.hello or {}).get('version'), 'running')
                r.up = True
                r.started_at = r.started_at or now

    def refresh(self, r):
        try:
            st = self.call(r.socket, {'op': 'state'}, timeout=5)
            r.state = st.get('value') if st.get('ok') else None
        except dm.IPCError:
            r.state = None
        r.up = r.up and r.state is not None

    def stop(self, r):
        if r.up or r.started_at:
            try:
                self.call(r.socket, {'op': 'stop'}, timeout=15)
            except dm.IPCError:
                pass
            try:
                self.ask('modules.stop', {'name': r.name})
                self.log('modules:', r.name, 'stopped')
            except Exception as e:
                self.log('modules:', r.name, 'stop failed:', e)
        r.up, r.state, r.hello, r.rev, r.started_at, r.setup = False, None, None, None, 0.0, None

    def relay(self):
        """Each running module's notices into the helper's Inbox queue (kept until Kyle has them), then off its outbox."""
        if not self.notices:
            return
        with self.lock:
            mods = [r for r in self.mods.values() if r.up]
        for r in mods:
            try:
                a = self.call(r.socket, {'op': 'outbox'}, timeout=10)
                items = a.get('value') or [] if a.get('ok') else []
                taken = []
                for i in items[:20]:
                    if not isinstance(i, dict) or not isinstance(i.get('id'), str) or not isinstance(i.get('notice'), dict):
                        continue
                    n = i['notice']
                    event = str(i.get('event') or 'notice')[:40]
                    self.notices.add(f'{r.name}.{i["id"]}'[:120], f'{r.name}.{event}',
                                     {'title': str(n.get('title') or r.name)[:120], 'body': str(n.get('body') or '')[:1000],
                                      'urgency': n.get('urgency') if n.get('urgency') in ('now', 'normal', 'low') else 'normal'})
                    taken.append(i['id'])
                if taken:
                    self.call(r.socket, {'op': 'outbox.done', 'ids': taken}, timeout=10)
            except dm.IPCError as e:
                self.log('modules:', r.name, 'outbox:', e)

    def relay_rows(self, now=None):
        """Each running module's rows to Kyle, which saves them on the board the owner chose for it. The module keeps a row
        until Kyle has it (or refused it for good), so nothing is lost while offline."""
        if not self.save_rows:
            return
        now = now or time.time()
        with self.lock:
            mods = [r for r in self.mods.values() if r.up and (r.hello or {}).get('rows')]
        for r in mods:
            if now < self.rows_at.get(r.name, 0):
                continue
            try:
                a = self.call(r.socket, {'op': 'rows'}, timeout=10)
                rows = [x for x in (a.get('value') or [] if a.get('ok') else []) if isinstance(x, dict) and isinstance(x.get('key'), str)][:50]
                if not rows:
                    continue
                self.rows_at[r.name] = now + ROWS_EVERY
                status, o = self.save_rows(r.name, [{k: v for k, v in x.items() if k != 'rev'} for x in rows])
                if status != 200 or not isinstance(o, dict):
                    self.rows_at[r.name] = now + ROWS_WAIT
                    if status != 409:  # 409: no board chosen, which is fine
                        self.log('modules:', r.name, 'rows not saved, HTTP', status)
                    continue
                refused = {x.get('key'): x.get('error') for x in o.get('refused') or [] if isinstance(x, dict)}
                for k, why in refused.items():
                    self.log('modules:', r.name, 'row', k, 'refused:', str(why)[:160])
                taken = set(o.get('saved') or []) | set(refused)
                self.call(r.socket, {'op': 'rows.done', 'revs': {x['key']: x.get('rev') for x in rows if x['key'] in taken}}, timeout=10)
                if o.get('retry'):
                    self.rows_at[r.name] = now + ROWS_WAIT
            except dm.IPCError as e:
                self.log('modules:', r.name, 'rows:', e)

    def forever(self, every=5.0, on_change=None, reload_file=None):
        n = 0
        reload_file = reload_file or os.path.join(RUN_DIR, 'reload')
        while True:
            try:
                if self.tick() and on_change:
                    on_change()
                self.relay_shared()
                if n % 3 == 0:
                    self.relay()
                    self.relay_rows()
            except Exception as e:
                self.log('modules:', type(e).__name__, str(e)[:160])
            n += 1
            # device-module reload (root touches the file): rescan now and ask every module's hello again
            deadline = time.time() + every
            while time.time() < deadline:
                try:
                    stamp = os.stat(reload_file).st_mtime
                except OSError:
                    stamp = None
                if stamp != self.reloaded:
                    first = self.reloaded == 'unset'
                    self.reloaded = stamp
                    if not first:
                        with self.lock:
                            for r in self.mods.values():
                                r.hello, r.rev = None, None
                        break
                time.sleep(0.5)
