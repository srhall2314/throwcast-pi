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
OFFICIAL = os.environ.get('DEVICE_MODULES_OFFICIAL', '/var/lib/kyle-pi/modules-official.json')  # kyle-update writes it
USB_SYSFS = os.environ.get('DEVICE_USB_SYSFS', '/sys/bus/usb/devices')
GONE_AFTER = 30      # s: hardware gone this long (and the module not busy): stopped
RETRY_START = 60     # s: a module that didn't come up is asked again after this
MAX_TOOLS = 32
UNCLAIMED_EVERY = 600  # s: new hardware asks kyle-update (our signed modules) at most this often
MAX_STREAMS = 16
MAX_FILE = 50 * 1024 * 1024  # what Kyle sends a device (protocol section 17)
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

    @property
    def socket(self):
        return os.path.join(RUN_DIR, self.name, 'module.sock')


class Host:
    def __init__(self, ask, log=print, modules_dir=None, call=None, ids=None, notices=None):
        """ask(op, args): the root service (kyle-pi-root). notices: the helper's Inbox queue (add(id, event, notice))."""
        self.ask, self.log = ask, log
        self.dir = modules_dir or dm.MODULES_DIR
        self.call = call or dm.call
        self.ids = ids or usb_ids
        self.notices = notices
        self.mods = {}          # name -> Running
        self.bad = {}           # name -> why its manifest isn't loaded (logged once)
        self.lock = threading.Lock()
        self.changes = 0        # counts up when tools or streams change
        self.reloaded = 'unset'
        self.on_unclaimed = None  # fn(): new USB hardware no module here claims (the helper starts kyle-update)
        self.seen_ids, self.unclaimed_at = None, 0.0

    # -- what the helper asks

    def names(self):
        with self.lock:
            return {n for n, r in self.mods.items() if r.up}

    def tools(self):
        out = []
        with self.lock:
            for n in sorted(self.mods):
                r = self.mods[n]
                if r.up and r.hello:
                    out += [t for t in r.hello.get('tools') or [] if tool_ok(n, t)]
        return out[:MAX_TOOLS]

    def streams(self):
        out = []
        with self.lock:
            for n in sorted(self.mods):
                r = self.mods[n]
                if r.up and r.hello:
                    out += [s for s in r.hello.get('streams') or [] if stream_ok(n, s)]
        return out[:MAX_STREAMS]

    def versions(self):
        """The modules running, for the declarations: [{name, version}] (protocol 1.1), with each one's own title, about
        and instructions where its manifest has them (1.2), from the manifest on this Pi."""
        def entry(n, m):
            # A title that only repeats the name (none in the manifest) isn't sent.
            words = {k: m[k] for k in ('title', 'about', 'instructions') if m.get(k) and not (k == 'title' and m[k] == n)}
            return {'name': n, 'version': m['version'], **words}
        with self.lock:
            return [entry(n, r.manifest) for n, r in sorted(self.mods.items()) if r.up]

    def official(self):
        try:
            with open(OFFICIAL) as f:
                o = json.load(f)
            return o if isinstance(o, dict) else {}
        except (OSError, ValueError):
            return {}

    def busy(self, name):
        with self.lock:
            r = self.mods.get(name)
            return bool(r and r.state and r.state.get('busy'))

    def run(self, name, action, args, timeout=120, fetch=None):
        """A device tool: its value, or dm.ToolError with the module's code and words. fetch gets the files Kyle sent
        (take_files); without one a file argument is refused."""
        with self.lock:
            r = self.mods.get(name)
        if not r or not r.up:
            raise dm.ToolError('unavailable', f'{name} isn\'t running on this Pi.')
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
        return a.get('value')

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
                    r.manifest, r.hello, r.rev = m, None, None  # a changed manifest: ask hello again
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
                    self.log('modules:', r.name, r.manifest['version'], v.get('state') or 'asked to start')
                except Exception as e:
                    self.log('modules:', r.name, 'start failed:', e)
            return
        r.state = st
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
        r.up, r.state, r.hello, r.rev, r.started_at = False, None, None, None, 0.0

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

    def forever(self, every=5.0, on_change=None, reload_file=None):
        n = 0
        reload_file = reload_file or os.path.join(RUN_DIR, 'reload')
        while True:
            try:
                if self.tick() and on_change:
                    on_change()
                if n % 3 == 0:
                    self.relay()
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
