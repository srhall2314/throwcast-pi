#!/usr/bin/env python3
"""
device_module: write a device module for a Throwcast Pi. Standard library only; one file, copy it if you like.

A device module is a folder in /opt/device-modules/<name>/ with a module.json and a program in any language. The Pi
starts the program when its hardware is plugged in, as its own user (dm-<name>) with only the access the manifest asks
for, and talks to it over a Unix socket: one JSON line in, one JSON line out. Core updates never touch the folder.

This file is both halves' shared code: the manifest check (read_manifest, used by the Pi's core too) and, for a module
written in Python, everything the socket needs:

    import device_module as dm
    m = dm.Module()                                   # name, version and paths from module.json and the environment

    @m.tool('status', 'What the thing is doing now.', ttl=15)
    def status(args):
        return {'state': 'idle'}

    m.stream({'name': 'thing', 'kind': 'telemetry', 'about': 'Its readings'})
    m.reading = lambda: {'stream': 'thing', 'data': {'temp_c': 21.5}}   # a stream item every 5 s in a live session
    m.busy = lambda: False                            # True: the Pi won't restart or update it now
    m.keeps_rows('One row per job.', [{'key': 'minutes', 'type': 'number', 'about': 'How long it took'}])
    m.row('job7', time.time(), {'minutes': 12})       # its log: saved on a Kyle board, if the owner chose one
    m.notice('job7.finished', 'finished', 'Job finished', 'It took 12 min.')   # once, to the owner's Inbox
    m.shared.set('speed', {'pct': 40})                # a small value kept by the Pi; other modules can read it if
    m.shared.get('tc.birds/place')                    # its level lets them (0.25, class Shared)
    # A tool may answer with a picture for the AI: return dm.Picture(jpeg_bytes, {'state': 'idle'})   (0.27)
    m.serve()

The socket (any language can serve it; the Pi only ever calls, it never listens to the module):

    hello                 {contract, name, version, title, about, instructions, tools, streams, rows}
    run {action, args}    {ok: true, value, image?} or {ok: false, code, error}; image is a base64 JPEG for the AI (0.27)
    state                 {busy, rev, reading}; rev changes when tools or streams change (the Pi asks hello again)
    outbox                [{id, event, notice: {title, body, urgency}}], kept by the module until outbox.done
    outbox.done {ids}     the Pi has them (it keeps them until Kyle has them)
    rows                  [{key, rev, at, fields}], kept by the module until rows.done; the same key again replaces it
    rows.done {revs}      {key: rev} the Pi saved; a row changed since (another rev) stays
    dismissed {job}       a person tapped the module's status card away (0.23; a module without it answers an error)
    shared.changed {names}  items this module reads changed: read them again (0.25; no names: any of them may have)
    shared.check {name, value}  may the owner's AI save this value? {ok: true}, or {ok: false, error} saying why not
    stop                  make the thing safe (heaters off, motors off); the Pi stops the process after

Every tool a module declares is named "<name>.<action>". Its args use Kyle's device tool shape (type, description,
required, enum, min, max, maxLength). Answers are JSON, up to 16 KB.

module.json:

    {"contract": 1, "name": "printer", "version": "1.0.0", "title": "...", "author": "...", "license": "MIT",
     "about": "One line for an AI: what it is (up to 200 characters).",
     "instructions": "For an AI: how its tools and streams fit together, in what order, what is unsafe (up to 2,000).",
     "run": ["python3", "main.py"],
     "detect": {"usb": ["1a86:7523", "2341:*"]},          or "always"
     "needs": {"groups": ["dialout"], "network": "none"}, network: none, lan or internet
     "screen": ["days", "stop"],                           actions the owner's apps on this screen may call (0.23)
     "packages": ["prusa-slicer"],                         Debian packages the Pi installs when the module first runs
     "sandbox": {"slice": {"exec": "/usr/bin/prusa-slicer", "memory_mb": 1400, "timeout_s": 900}}}

about and instructions go to Kyle with the Pi's declarations (protocol 1.2), and an AI reads them when it takes the
device over. Write facts about the module only: never where the Pi, a camera or the thing itself sits or points, which
differs on every Pi.

A sandbox job runs a program from the manifest as a throwaway user with no network, on open files the module hands
over (Module.sandbox): for untrusted input to a big program (a slicer on a downloaded model).
"""
import base64, errno, grp, hashlib, json, os, pwd, re, socket, stat, struct, sys, threading, time

CONTRACT = 1
MODULES_DIR = os.environ.get('DEVICE_MODULES_DIR', '/opt/device-modules')
NAME = re.compile(r'^[a-z][a-z0-9_]{0,28}$')          # the tool prefix; the user is dm-<name> (32 characters at most)
SEMVER = re.compile(r'^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}([-+][0-9A-Za-z.-]{1,40})?$')
USB_ID = re.compile(r'^[0-9a-f]{4}:([0-9a-f]{4}|\*)$')
PACKAGE = re.compile(r'^[a-z0-9][a-z0-9+.-]{1,60}$')
ROW_KEY = re.compile(r'^[A-Za-z0-9_.:-]{1,120}$')
JOB = re.compile(r'^[a-z][a-z0-9_]{0,29}$')
FILE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')
SHA256 = re.compile(r'^[0-9a-f]{64}$')
MAX_FILES, MAX_FILE_BYTES, MAX_FILES_BYTES = 16, 1024 ** 3, 2 * 1024 ** 3   # large downloads a module names (files)
GROUPS = {'dialout', 'gpio', 'i2c', 'spi', 'video', 'audio', 'plugdev', 'input'}
NETWORK = ('none', 'lan', 'internet')
ABOUT_MAX, INSTRUCTIONS_MAX = 200, 2000     # a module's own words for an AI (protocol 1.2)
# Names the Pi's core and Kyle use for their own abilities: a module can't take them.
RESERVED = {'app', 'wifi', 'mic', 'camera', 'sense', 'chime', 'screen', 'clock', 'client', 'live', 'publish', 'deck',
            'capture', 'view', 'presenter', 'sous_chef', 'restart', 'modules', 'transcript', 'machine', 'room', 'status',
            'tc', 'tcx', 'home', 'shared', 'base', 'screens', 'all', 'display', 'code', 'settings', 'remote'}
TOOLS_WARN, TOOLS_MAX, STREAMS_MAX = 32, 64, 16   # one module's: many to read at 32, the rest refused past 64 (1.6)
MAX_ANSWER = 16 * 1024
MAX_MSG = 256 * 1024
MAX_PICTURE = 180 * 1024    # a tool's picture (a JPEG), which goes in one message as base64
MAX_FDS = 4
MAX_OPEN = 32   # connections one user may have open to a service at once


class ManifestError(Exception):
    pass


SETTING_TYPES = ('number', 'choice', 'switch', 'button', 'view', 'info')
MAX_SETTINGS = 6


def read_settings(v):
    """module.json's settings: what the screen's Settings page shows for this module, drawn by the Pi. The module's own
    tool <name>.settings answers {} with the values by key, and {key: value} sets one. Types: number (a slider: min, max,
    step, unit, and try: an action a "Play it" button runs with {key: the slider's value}), choice (2-4 buttons), switch
    (on or off), button (runs action), view (how the screen shows the module's long job: the status view), info (a
    value shown, never set). about: a line that explains it, where there's room (the website). Checked: a list, or ManifestError."""
    if not isinstance(v, list) or len(v) > MAX_SETTINGS:
        raise ManifestError(f'settings is a list of up to {MAX_SETTINGS}.')
    out, keys = [], set()
    for i, s in enumerate(v):
        at = f'settings[{i}]'
        if not isinstance(s, dict) or s.get('type') not in SETTING_TYPES:
            raise ManifestError(f'{at}.type is one of {", ".join(SETTING_TYPES)}.')
        t = s['type']
        label = s.get('label')
        if not isinstance(label, str) or not 0 < len(label.strip()) <= 24:
            raise ManifestError(f'{at}.label is a few words, up to 24 characters.')
        item = {'type': t, 'label': label.strip()}
        about = s.get('about')
        if about is not None:
            if not isinstance(about, str) or len(about.strip()) > ABOUT_MAX:
                raise ManifestError(f'{at}.about is a line of up to {ABOUT_MAX} characters.')
            if about.strip():
                item['about'] = ' '.join(about.split())
        if t == 'button':
            if not isinstance(s.get('action'), str) or not NAME.match(s['action']):
                raise ManifestError(f'{at}.action is one of this module\'s actions, which the button runs.')
            item['action'] = s['action']
        elif t != 'view':
            key = s.get('key')
            if not isinstance(key, str) or not NAME.match(key) or key in keys:
                raise ManifestError(f'{at}.key is the setting\'s name in the settings tool, different for each.')
            keys.add(key)
            item['key'] = key
        if t == 'number':
            lo, hi, step = s.get('min'), s.get('max'), s.get('step', 1)
            nums = (lo, hi, step)
            if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in nums) or not lo < hi or not 0 < step <= hi - lo:
                raise ManifestError(f'{at} is a number: min, max and step, min under max.')
            item.update(min=lo, max=hi, step=step)
            if s.get('unit') is not None:
                item['unit'] = str(s['unit'])[:8]
            if s.get('try') is not None:
                if not isinstance(s['try'], str) or not NAME.match(s['try']):
                    raise ManifestError(f'{at}.try is one of this module\'s actions, run by a button beside it.')
                item['try'] = s['try']
        elif t in ('choice', 'view'):
            ch = s.get('choices')
            if t == 'view' and ch is None:
                ch = [{'value': 'takeover', 'label': 'Full screen'}, {'value': 'rotation', 'label': 'Shared'}, {'value': 'off', 'label': 'Off'}]
            if not isinstance(ch, list) or not 2 <= len(ch) <= 4 or not all(
                    isinstance(c, dict) and isinstance(c.get('label'), str) and 0 < len(c['label']) <= 14
                    and isinstance(c.get('value'), (str, int, float, bool)) for c in ch):
                raise ManifestError(f'{at}.choices is 2 to 4 of {{"value", "label"}}, labels up to 14 characters.')
            if t == 'view' and {c['value'] for c in ch} - {'takeover', 'rotation', 'off'}:
                raise ManifestError(f'{at}: a view\'s choices are takeover, rotation and off.')
            item['choices'] = [{'value': c['value'], 'label': c['label']} for c in ch]
        out.append(item)
    return out


def read_manifest(folder):
    """The module.json in folder, checked: a dict, or ManifestError saying what's wrong. The folder's name is its name."""
    path = os.path.join(folder, 'module.json')
    try:
        if os.path.getsize(path) > 64 * 1024:
            raise ManifestError('module.json is over 64 KB.')
        with open(path) as f:
            m = json.load(f)
    except OSError as e:
        raise ManifestError(f'No module.json ({e.strerror}).')
    except ValueError as e:
        raise ManifestError(f'module.json isn\'t JSON: {e}')
    if not isinstance(m, dict):
        raise ManifestError('module.json is an object.')
    if m.get('contract') != CONTRACT:
        raise ManifestError(f'contract is {CONTRACT}.')
    name = m.get('name')
    if not isinstance(name, str) or not NAME.match(name):
        raise ManifestError('name is lowercase letters, digits and _, starting with a letter, up to 29.')
    if name in RESERVED:
        raise ManifestError(f'"{name}" is one of the Pi\'s own names; pick another.')
    if os.path.basename(os.path.normpath(folder)) != name:
        raise ManifestError(f'The folder is named "{name}", as the module is.')
    if not isinstance(m.get('version'), str) or not SEMVER.match(m['version']):
        raise ManifestError('version is semver, like 1.0.0.')
    run = m.get('run')
    if not isinstance(run, list) or not run or not all(isinstance(x, str) and x and '\n' not in x for x in run) or len(run) > 20:
        raise ManifestError('run is the command, as a list of strings, like ["python3", "main.py"].')
    detect = m.get('detect', 'always')
    if detect != 'always':
        usb = detect.get('usb') if isinstance(detect, dict) else None
        if not isinstance(usb, list) or not usb or len(usb) > 32 or not all(isinstance(u, str) and USB_ID.match(u.lower()) for u in usb):
            raise ManifestError('detect is "always" or {"usb": ["vid:pid", "vid:*"]} in hex.')
        detect = {'usb': [u.lower() for u in usb]}
    needs = m.get('needs') or {}
    if not isinstance(needs, dict):
        raise ManifestError('needs is an object.')
    groups = needs.get('groups') or []
    if not isinstance(groups, list) or not all(g in GROUPS for g in groups):
        raise ManifestError(f'needs.groups are from: {", ".join(sorted(GROUPS))}.')
    network = needs.get('network', 'none')
    if network not in NETWORK:
        raise ManifestError('needs.network is none, lan or internet.')
    packages = m.get('packages') or []
    if not isinstance(packages, list) or len(packages) > 20 or not all(isinstance(p, str) and PACKAGE.match(p) for p in packages):
        raise ManifestError('packages are Debian package names.')
    sandbox = m.get('sandbox') or {}
    if not isinstance(sandbox, dict) or len(sandbox) > 8:
        raise ManifestError('sandbox is an object of jobs.')
    jobs = {}
    for job, j in sandbox.items():
        if not JOB.match(job) or not isinstance(j, dict) or not isinstance(j.get('exec'), str) or not j['exec'].startswith('/') \
                or '..' in j['exec'].split('/'):
            raise ManifestError(f'sandbox.{job} has exec, an absolute path.')
        mem, secs = j.get('memory_mb', 512), j.get('timeout_s', 300)
        if not isinstance(mem, int) or not 16 <= mem <= 2048 or not isinstance(secs, int) or not 1 <= secs <= 3600:
            raise ManifestError(f'sandbox.{job}: memory_mb 16-2048, timeout_s 1-3600.')
        jobs[job] = {'exec': j['exec'], 'memory_mb': mem, 'timeout_s': secs}
    screen = m.get('screen') or []
    if not isinstance(screen, list) or len(screen) > 32 or not all(isinstance(x, str) and NAME.match(x) for x in screen):
        raise ManifestError('screen is a list of this module\'s actions, like ["status"], that apps on the screen may call.')
    files = m.get('files') or []
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise ManifestError(f'files is a list, up to {MAX_FILES}.')
    seen, total, clean = set(), 0, []
    for f in files:
        ok = isinstance(f, dict) and isinstance(f.get('name'), str) and FILE_NAME.match(f['name']) and f['name'] not in seen \
            and isinstance(f.get('url'), str) and f['url'].startswith('https://') and len(f['url']) <= 1000 \
            and not any(c.isspace() for c in f['url']) \
            and isinstance(f.get('bytes'), int) and not isinstance(f['bytes'], bool) and 0 < f['bytes'] <= MAX_FILE_BYTES \
            and isinstance(f.get('sha256'), str) and SHA256.match(f['sha256'].lower()) and isinstance(f.get('optional', False), bool)
        if not ok:
            raise ManifestError('Each of files is {"name", "url" (https), "bytes", "sha256"}, names different, up to 1 GB each.')
        seen.add(f['name'])
        total += f['bytes']
        clean.append({'name': f['name'], 'url': f['url'], 'bytes': f['bytes'], 'sha256': f['sha256'].lower(),
                      'license': str(f.get('license') or '')[:40], **({'optional': True} if f.get('optional') else {})})
    if total > MAX_FILES_BYTES:
        raise ManifestError('files come to over 2 GB.')
    for k, n in (('about', ABOUT_MAX), ('instructions', INSTRUCTIONS_MAX)):
        if m.get(k) is not None and (not isinstance(m[k], str) or len(m[k].strip()) > n):
            raise ManifestError(f'{k} is text, up to {n} characters.')
    text = lambda k, n: str(m.get(k) or '')[:n]
    return {'contract': CONTRACT, 'name': name, 'version': m['version'], 'title': text('title', 80) or name,
            'about': ' '.join(str(m.get('about') or '').split()), 'instructions': str(m.get('instructions') or '').strip(),
            'author': text('author', 80), 'license': text('license', 40), 'run': run, 'detect': detect,
            'needs': {'groups': sorted(set(groups)), 'network': network}, 'packages': packages, 'sandbox': jobs,
            'screen': sorted(set(screen)),
            'settings': read_settings(m['settings']) if m.get('settings') is not None else [],
            'files': clean}


# ---- signed or not (0.25). The installer keeps a checksum of each signed module's whole folder; every start compares it.
# Anything changed by hand makes the module unsigned, whatever its name. The Pi says who signed a module: it never does.

OFFICIAL = os.environ.get('DEVICE_MODULES_OFFICIAL', '/var/lib/kyle-pi/modules-official.json')   # the installer writes it
SIGNED_DIR = os.environ.get('DEVICE_SIGNED_DIR', '/run/device-signed')    # root's: <name>.json, as the module last started
SIGNERS_OF = ('kyle', 'reviewed')      # ours, or another maker's that we reviewed; else 'none'


def folder_sum(folder):
    """A SHA-256 over everything in a module's folder: each path, whether it runs, and its contents. A link or anything
    that isn't a plain file or folder has no place in a signed module, so it changes the sum."""
    h = hashlib.sha256()
    def add(*parts):
        for p in parts:
            b = p if isinstance(p, bytes) else str(p).encode('utf-8', 'surrogateescape')
            h.update(str(len(b)).encode() + b':' + b)
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(dirs + files):
            path = os.path.join(root, name)
            st = os.lstat(path)
            add(os.path.relpath(path, folder))
            if stat.S_ISREG(st.st_mode):
                f = hashlib.sha256()
                with open(path, 'rb') as x:
                    for chunk in iter(lambda: x.read(1 << 20), b''):
                        f.update(chunk)
                add('x' if st.st_mode & 0o100 else '-', f.digest())
            else:
                add('d' if stat.S_ISDIR(st.st_mode) else 'other')
    return h.hexdigest()


def read_official(path=None):
    """{name: {version, sum, by, maker}} for the signed modules the installer put here. One from before 0.25 has no sum:
    it counts as unsigned until it's installed again."""
    try:
        with open(path or OFFICIAL) as f:
            o = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for name, r in (o.items() if isinstance(o, dict) else ()):
        if isinstance(r, str):
            r = {'version': r}
        if isinstance(r, dict) and isinstance(r.get('version'), str):
            out[name] = r
    return out


def check_signed(name, modules_dir=None, official=None):
    """Who signed the module in this folder, as it is now: {by: kyle|reviewed|none, maker?}."""
    r = (read_official() if official is None else official).get(name) or {}
    if r.get('by') not in SIGNERS_OF or not r.get('sum'):
        return {'by': 'none'}
    try:
        if folder_sum(os.path.join(modules_dir or MODULES_DIR, name)) != r['sum']:
            return {'by': 'none'}
    except OSError:
        return {'by': 'none'}
    return {'by': r['by'], **({'maker': str(r['maker'])[:80]} if r.get('maker') else {})}


def signed_as(name):
    """Who signed a module as it last started (device-module verify, run by its unit as root), or None before that."""
    try:
        with open(os.path.join(SIGNED_DIR, name + '.json')) as f:
            r = json.load(f)
        return r if isinstance(r, dict) and r.get('by') in SIGNERS_OF else {'by': 'none'}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {'by': 'none'}


def shared_prefix(name, by):
    """What a module's shared items are named under: ours tc.<name>, one we signed for its maker tcx.<name>, else <name>."""
    return {'kyle': 'tc.', 'reviewed': 'tcx.'}.get(by, '') + name


# ---- the socket: one JSON line each way, the caller known from the kernel (SO_PEERCRED)

class IPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _read_line(sock, fds=None):
    buf = b''
    while b'\n' not in buf:
        if fds is not None and not buf:
            data, got, _, _ = socket.recv_fds(sock, 65536, MAX_FDS)
            fds.extend(got)
        else:
            data = sock.recv(65536)
        if not data:
            break
        buf += data
        if len(buf) > MAX_MSG:
            raise IPCError('too_big', 'The message is too big.')
    line = buf.split(b'\n', 1)[0]
    if not line:
        raise IPCError('closed', 'The other side closed without an answer.')
    return json.loads(line)


def peer_uid(conn):
    """The calling process's user id, from the kernel: SO_PEERCRED on Linux (the Pi), LOCAL_PEERCRED on a Mac (so
    device-module-dev runs a module on a maker's laptop). None where neither exists."""
    if hasattr(socket, 'SO_PEERCRED'):
        return struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[1]
    if sys.platform == 'darwin':
        # struct xucred: u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]. SOL_LOCAL 0, LOCAL_PEERCRED 1.
        return struct.unpack_from('2I', conn.getsockopt(0, 1, 76))[1]
    return None


def peer_user(conn):
    uid = peer_uid(conn)
    if uid is None:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def serve(path, handle, allow, group=None, mode=0o660, log=print):
    """Answer requests on path forever, each in its own thread. allow: user names, or a function of the user name."""
    ok = allow if callable(allow) else (lambda u: u in allow)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    if group:
        os.chown(path, -1, grp.getgrnam(group).gr_gid)
    os.chmod(path, mode)
    s.listen(16)

    open_, lock = {}, threading.Lock()   # user -> connections being answered

    def one(conn, user):
        fds = []
        try:
            conn.settimeout(30)
            msg = _read_line(conn, fds)
            conn.settimeout(None)
            try:
                out = handle(msg, fds, user)
            except IPCError as e:
                out = {'ok': False, 'code': e.code, 'error': str(e)}
            except Exception as e:
                log('ipc:', msg.get('op') if isinstance(msg, dict) else '?', 'failed:', type(e).__name__, str(e)[:200])
                out = {'ok': False, 'code': 'failed', 'error': 'It failed on the Pi.'}
            conn.settimeout(30)
            conn.sendall(json.dumps(out).encode() + b'\n')
        except Exception as e:
            log('ipc:', type(e).__name__, str(e)[:120])
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            conn.close()
            with lock:
                open_[user] -= 1

    while True:
        try:
            conn, _ = s.accept()
        except OSError as e:
            if e.errno not in (errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ENOBUFS, errno.ECONNABORTED):
                raise
            log('ipc: no more connections for now:', e.strerror)
            time.sleep(0.2)
            continue
        try:
            user = peer_user(conn)
            if not ok(user):
                log('ipc: refused a caller:', user)
                conn.close()
                continue
            with lock:
                full = open_.get(user, 0) >= MAX_OPEN
                if not full:
                    open_[user] = open_.get(user, 0) + 1
            if full:   # one caller never uses up the service for the rest
                conn.close()
                continue
        except Exception:   # gone already, or a caller that can't be named
            conn.close()
            continue
        try:
            threading.Thread(target=one, args=(conn, user), daemon=True).start()
        except RuntimeError as e:
            log('ipc: no thread for a caller:', str(e)[:80])
            conn.close()
            with lock:
                open_[user] -= 1


def call(path, msg, fds=(), timeout=60):
    """One request: the answer's dict, or IPCError when nobody answered."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(path)
        except OSError as e:
            raise IPCError('unavailable', f'{os.path.basename(path)} can\'t be reached ({e.strerror}).')
        data = json.dumps(msg).encode() + b'\n'
        if fds:
            socket.send_fds(s, [data], list(fds))
        else:
            s.sendall(data)
        try:
            return _read_line(s)
        except socket.timeout:
            raise IPCError('timeout', 'No answer in time.')
        except (OSError, ValueError) as e:
            raise IPCError('refused', f'{os.path.basename(path)} gave no answer ({type(e).__name__}).')
    finally:
        s.close()


# ---- a module, in Python

PHASES = ('running', 'paused', 'finished', 'failed')


def clean_status(st):
    """A module's status card, as the screen shows it over its board while a long job runs (0.18), or None.
    {job: id of this run, title, phase: running|paused|finished|failed, state: a word or two, pct: 0-100,
     lines: [{label, value}] (up to 6), eta_s, note, brightness: 0-100 the screen needs while it shows (a dimmed
     screen is lifted to it, never lowered)}. Plain text only: the Pi draws it with its own template."""
    if not isinstance(st, dict) or st.get('phase') not in PHASES:
        return None
    def text(v, n):
        return str(v)[:n] if v is not None and v != '' else None
    out = {'job': text(st.get('job'), 64) or '', 'title': text(st.get('title'), 80) or '', 'phase': st['phase'],
           'state': text(st.get('state'), 40), 'note': text(st.get('note'), 160)}
    pct = st.get('pct')
    out['pct'] = round(max(0.0, min(100.0, float(pct))), 1) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None
    eta = st.get('eta_s')
    out['eta_s'] = int(eta) if isinstance(eta, (int, float)) and not isinstance(eta, bool) and 0 <= eta < 10 ** 7 else None
    bright = st.get('brightness')
    if isinstance(bright, (int, float)) and not isinstance(bright, bool):
        out['brightness'] = int(max(0, min(100, bright)))
    lines = st.get('lines') if isinstance(st.get('lines'), list) else []
    out['lines'] = [{'label': text(x.get('label'), 30) or '', 'value': text(x.get('value'), 40) or ''}
                    for x in lines[:6] if isinstance(x, dict)]
    return out


class File:
    """A file an AI sent for a "file" argument (protocol section 17), already fetched and checked by the helper: its
    id, name (no folders), type, bytes and sha256, and open() for its bytes. Read it during the call: it's closed
    when the tool returns (keep a copy if you need it later)."""

    def __init__(self, meta, fd):
        self.id, self.name, self.type = meta.get('id'), meta.get('name') or 'file', meta.get('type') or ''
        self.bytes, self.sha256 = meta.get('bytes'), meta.get('sha256')
        self._fd = fd

    def open(self):
        os.lseek(self._fd, 0, os.SEEK_SET)
        return os.fdopen(os.dup(self._fd), 'rb')

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __repr__(self):
        return f'File({self.name!r}, {self.bytes} bytes)'


class Picture:
    """A tool's answer with a picture for the AI (0.27): Picture(jpeg, value). jpeg is the bytes of a JPEG up to
    MAX_PICTURE, value the rest of the answer. Kyle keeps the picture for an hour."""

    def __init__(self, jpeg, value=None):
        self.jpeg, self.value = jpeg, value


class ToolError(Exception):
    """Raise from a tool for an answer the AI reads: ToolError('busy', 'It is printing.')."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def private_write(path, data):
    tmp = path + '.part'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(data)
    os.replace(tmp, path)


class Outbox:
    """Notices for the owner's Inbox, kept on disk until the Pi has taken them."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path) as f:
                self.items = [i for i in json.load(f) if isinstance(i, dict) and isinstance(i.get('id'), str)]
        except (OSError, ValueError, TypeError):
            self.items = []

    def add(self, nid, event, title, body, urgency='normal'):
        with self.lock:
            if any(i['id'] == nid for i in self.items):
                return
            self.items.append({'id': nid, 'event': event, 'notice': {'title': str(title)[:120], 'body': str(body)[:1000],
                                                                       'urgency': urgency if urgency in ('now', 'normal', 'low') else 'normal'}})
            self._save()

    def list(self):
        with self.lock:
            return list(self.items)

    def done(self, ids):
        with self.lock:
            self.items = [i for i in self.items if i['id'] not in set(ids)]
            self._save()

    def _save(self):
        if self.path:
            private_write(self.path, json.dumps(self.items))


class Rows:
    """The module's log, on its way to a Kyle board: the newest state of each row, kept on disk until the Pi has saved
    it. Only the last KEEP wait: with no board chosen, the oldest go."""
    KEEP = 1000

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.rows = {}
        try:
            with open(path) as f:
                self.rows = {k: r for k, r in json.load(f).items() if isinstance(r, dict) and 'rev' in r and 'fields' in r}
        except (OSError, ValueError, AttributeError):
            pass

    def put(self, key, at, fields, kind=None):
        if not isinstance(key, str) or not ROW_KEY.match(key):
            raise ValueError('A row\'s key is letters, digits and . : _ -, up to 120.')
        with self.lock:
            self.rows.pop(key, None)
            self.rows[key] = {'rev': os.urandom(6).hex(), 'at': utc(at), **({'kind': kind} if kind else {}), 'fields': fields}
            while len(self.rows) > self.KEEP:
                del self.rows[next(iter(self.rows))]
            self._save()

    def list(self, most=50):
        with self.lock:
            return [{'key': k, **r} for k, r in list(self.rows.items())[:most]]

    def done(self, revs):
        with self.lock:
            for k, rev in revs.items():
                if k in self.rows and self.rows[k]['rev'] == rev:
                    del self.rows[k]
            self._save()

    def _save(self):
        if self.path:
            private_write(self.path, json.dumps(self.rows))


def utc(t):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))


class Shared:
    """This module's items in the Pi's registry (0.25, device_registry.py): small JSON objects, up to 12 KB each, that
    other modules may read. A name is the module's own ('speed') or another's in full ('tc.birds/place').

    level: 'module' (only this module, the default), 'signed' (also the modules Kyle signed) or 'all'. The owner's AI
    reads and changes items too, except a secret's value, which it can only replace."""

    def __init__(self, module, socket_path=None):
        self.module = module
        self.path = socket_path or os.environ.get('DEVICE_REGISTRY_SOCKET', '/run/device-registry/registry.sock')
        self.checks, self.watched, self.lock = {}, {}, threading.Lock()

    def _ask(self, op, **a):
        r = call(self.path, {'op': op, **a}, timeout=10)
        if not r.get('ok'):
            raise IPCError(r.get('code') or 'failed', r.get('error') or 'The registry didn\'t take it.')
        return r.get('value')

    def define(self, name, level=None, about=None, secret=None, check=None):
        """Say what an item is: its level, one line about it for an AI, whether it's a secret. check(value) runs before
        the owner's AI changes it: raise ToolError or ValueError with the reason to refuse. Say it at every start."""
        full = self._ask('define', name=name, level=level, about=about, secret=secret, check=check is not None)['name']
        if check:
            self.checks[full] = check
        else:
            self.checks.pop(full, None)

    def set(self, name, value, only_if_new=False, rev=None):
        """Save it. True when saved; False with only_if_new when it has a value already. rev: the revision it must still
        have (from read), else IPCError 'changed'."""
        r = self._ask('set', name=name, value=value, only_if_new=only_if_new, rev=rev)
        with self.lock:
            if r['saved'] and r['name'] in self.watched:
                self.watched[r['name']][1] = r['rev']   # its own change isn't news to it
        return r['saved']

    def read(self, name):
        """(value, rev), or (None, None) when it isn't there or isn't this module's to read."""
        r = self._ask('get', name=name)
        return r['value'], r['rev']

    def get(self, name):
        return self.read(name)[0]

    def delete(self, name):
        return self._ask('delete', name=name)['deleted']

    def list(self):
        """The items this module may read, without their values."""
        return self._ask('list')

    def on_change(self, name, fn):
        """fn(value) within about 5 s of someone else changing it; None once it's deleted. Not called for how it is now."""
        full = name if '/' in name else self._ask('whoami')['prefix'] + '/' + name
        with self.lock:
            self.watched[full] = [fn, self.read(full)[1]]

    def changed(self, names):
        """The Pi says these changed (none named: any may have)."""
        with self.lock:
            due = [(n, w) for n, w in self.watched.items() if not names or n in names]
        for n, w in due:
            try:
                value, rev = self.read(n)
                if rev == w[1]:
                    continue
                w[1] = rev
                w[0](value)
            except Exception as e:
                log(self.module.name + ': shared', n, type(e).__name__, str(e)[:160])

    def check(self, name, value):
        fn = self.checks.get(name)
        if fn:
            fn(value)


class Module:
    def __init__(self, folder=None, state=None, socket_path=None, root_socket=None):
        self.folder = folder or os.environ.get('DEVICE_MODULE_DIR') or os.getcwd()
        self.manifest = read_manifest(self.folder)
        self.name, self.version = self.manifest['name'], self.manifest['version']
        self.state_dir = state or os.environ.get('DEVICE_MODULE_STATE') or os.path.join(self.folder, '.state')
        self.socket_path = socket_path or os.environ.get('DEVICE_MODULE_SOCKET') or os.path.join(self.state_dir, 'module.sock')
        self.root_socket = root_socket or os.environ.get('DEVICE_ROOT_SOCKET', '/run/kyle-pi-root/root.sock')
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        # The manifest's files: the Pi fetches and checks them before the module starts (the module needs no network).
        self.files_dir = os.environ.get('DEVICE_MODULE_FILES') or os.path.join(self.state_dir, 'files')
        self.tools, self.handlers, self.streams = [], {}, []
        self.reading = lambda: None
        self.busy = lambda: False
        self.status = lambda: None      # a long job's status card for the screen (clean_status), or None
        self.available = lambda: True   # False: no tools declared (the thing isn't answering)
        self.on_stop = lambda: None
        self.on_dismiss = lambda job: None  # a person tapped the status card away
        self.rev = 0
        self.outbox = Outbox(os.path.join(self.state_dir, 'outbox.json'))
        self.rows = Rows(os.path.join(self.state_dir, 'rows.json'))
        self.rows_about = None
        self.callers = {'kyle-helper', 'root'}
        self.shared = Shared(self)
        # device-module-dev (a maker's tester, run as the maker): it names its own user so the module answers it.
        # The Pi's unit never sets this.
        if os.environ.get('DEVICE_MODULE_DEV_CALLER'):
            self.callers.add(os.environ['DEVICE_MODULE_DEV_CALLER'])

    def file(self, name):
        """The path of one of the manifest's files (the Pi checked its SHA-256 when it fetched it)."""
        if name not in {f['name'] for f in self.manifest['files']}:
            raise KeyError(f'{name} isn\'t one of module.json\'s files.')
        return os.path.join(self.files_dir, name)

    def tool(self, action, about, args=None, ttl=30, name=None):
        """Declare a tool "<name>.<action>" and its handler: fn(args) -> JSON-able value, or raise ToolError."""
        def add(fn):
            self.add_tool({'name': f'{self.name}.{action}', 'about': about, **({'args': args} if args else {}), 'ttl': ttl}, fn)
            return fn
        return add

    def add_tool(self, spec, fn):
        if not spec.get('name', '').startswith(self.name + '.'):
            raise ValueError(f'Tool names start with "{self.name}.".')
        self.tools = [t for t in self.tools if t['name'] != spec['name']] + [spec]
        self.handlers[spec['name'].split('.', 1)[1]] = fn
        self.changed()

    def stream(self, spec):
        self.streams = [s for s in self.streams if s['name'] != spec['name']] + [spec]
        self.changed()

    def changed(self):
        """Tools or streams changed: the Pi asks hello again."""
        self.rev += 1

    def notice(self, nid, event, title, body, urgency='normal'):
        self.outbox.add(nid, event, title, body, urgency)

    def keeps_rows(self, about, fields):
        """What this module's rows hold, for the AI that makes a board for them: fields [{key, type, about}], type text,
        number, boolean, date, datetime or list."""
        self.rows_about = {'about': about, 'fields': fields}
        self.changed()

    def row(self, key, at, fields, kind=None):
        """Log a row: key is its own id (the same key again changes it), at is Unix seconds. The Pi saves it on the board
        the owner chose for this module; until they choose one it waits here."""
        self.rows.put(key, at, fields, kind)

    def sandbox(self, job, args, files, timeout=None):
        """Run the manifest's sandbox job on files [(fd, name, 'r'|'w')]; args are strings (paths only under /work/).
        {rc, tail}, or IPCError."""
        spec = self.manifest['sandbox'].get(job)
        if not spec:
            raise IPCError('unknown', f'module.json has no sandbox job "{job}".')
        r = call(self.root_socket, {'op': 'sandbox', 'args': {'job': job, 'argv': list(args),
                                                               'files': [{'name': n, 'mode': m} for _, n, m in files]}},
                 fds=[fd for fd, _, _ in files], timeout=timeout or spec['timeout_s'] + 120)
        if not r.get('ok'):
            raise IPCError(r.get('code') or 'failed', r.get('error') or 'The sandbox couldn\'t run it.')
        return r.get('value') or {}

    # what the Pi calls

    def _rev(self):
        try:
            return f'{self.rev}.{1 if self.available() else 0}'
        except Exception:
            return f'{self.rev}.0'

    def handle(self, msg, fds, user):
        if not isinstance(msg, dict):
            raise IPCError('bad_args', 'A request is a JSON object.')
        op = msg.get('op')
        if op == 'hello':
            up = self._safe(self.available, False)
            return {'ok': True, 'value': {'contract': CONTRACT, 'name': self.name, 'version': self.version,
                                          'title': self.manifest['title'], 'about': self.manifest['about'],
                                          'instructions': self.manifest['instructions'],
                                          'tools': list(self.tools) if up else [], 'streams': list(self.streams) if up else [],
                                          **({'rows': self.rows_about} if self.rows_about else {}),
                                          'rev': self._rev()}}
        if op == 'run':
            fn = self.handlers.get(msg.get('action'))
            if not fn:
                return {'ok': False, 'code': 'unknown', 'error': f'{self.name} has no {msg.get("action")}.'}
            args = msg.get('args') or {}
            files = []
            try:
                args = {k: self._file(v, fds, files) for k, v in args.items()} if isinstance(args, dict) else {}
                value = fn(args)
            except ToolError as e:
                return {'ok': False, 'code': e.code, 'error': str(e)}
            finally:
                for f in files:
                    f.close()
            image = None
            if isinstance(value, Picture):
                image, value = value.jpeg, value.value
                if not image.startswith(b'\xff\xd8\xff') or len(image) > MAX_PICTURE:
                    return {'ok': False, 'code': 'too_big', 'error': f'A picture is a JPEG up to {MAX_PICTURE // 1024} KB.'}
            if len(json.dumps(value)) > MAX_ANSWER:
                return {'ok': False, 'code': 'too_big', 'error': 'The answer is over 16 KB.'}
            return {'ok': True, 'value': value, **({'image': base64.b64encode(image).decode()} if image else {})}
        if op == 'state':
            return {'ok': True, 'value': {'busy': bool(self._safe(self.busy, False)), 'rev': self._rev(),
                                          'reading': self._safe(self.reading, None),
                                          'status': clean_status(self._safe(self.status, None))}}
        if op == 'outbox':
            return {'ok': True, 'value': self.outbox.list()}
        if op == 'outbox.done':
            ids = msg.get('ids')
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise IPCError('bad_args', 'ids is a list of notice ids.')
            self.outbox.done(ids)
            return {'ok': True, 'value': None}
        if op == 'rows':
            return {'ok': True, 'value': self.rows.list()}
        if op == 'rows.done':
            if not isinstance(msg.get('revs'), dict):
                raise IPCError('bad_args', 'revs is {key: rev}.')
            self.rows.done(msg['revs'])
            return {'ok': True, 'value': None}
        if op == 'dismissed':
            self._safe(lambda: self.on_dismiss(str(msg.get('job') or '')), None)
            return {'ok': True, 'value': None}
        if op == 'shared.changed':
            names = [n for n in msg.get('names') or [] if isinstance(n, str)]
            threading.Thread(target=self.shared.changed, args=(names,), daemon=True).start()
            return {'ok': True, 'value': None}
        if op == 'shared.check':
            try:
                self.shared.check(str(msg.get('name')), msg.get('value'))
            except (ToolError, ValueError, TypeError, KeyError) as e:
                return {'ok': False, 'code': 'refused', 'error': str(e)[:300] or 'The module refused that value.'}
            return {'ok': True, 'value': None}
        if op == 'stop':
            self._safe(self.on_stop, None)
            return {'ok': True, 'value': None}
        raise IPCError('unknown', f'{self.name} has no op {op}.')

    @staticmethod
    def _file(v, fds, files):
        """A file argument (the helper fetched it from Kyle and passed it open): a File; anything else as it came."""
        if not (isinstance(v, dict) and isinstance(v.get('fd'), int) and 'sha256' in v):
            return v
        if not 0 <= v['fd'] < len(fds):
            raise ToolError('bad_args', 'A file argument came without its file.')
        f = File(v, os.dup(fds[v['fd']]))
        files.append(f)
        return f

    def _safe(self, fn, default):
        try:
            return fn()
        except Exception as e:
            log(self.name + ':', type(e).__name__, str(e)[:160])
            return default

    def serve(self):
        os.umask(0o077)
        log(f'{self.name} {self.version}: listening on', self.socket_path)
        serve(self.socket_path, self.handle, allow=self.callers, mode=0o666, log=log)
