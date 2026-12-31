#!/usr/bin/env python3
"""
kyle-pi-root: the small root part of a Kyle Pi (0.15, review A1). Standard library only.

Everything else runs as its own user with no sudo: Chromium as kyle (kyle-screen.service), the screen's native half as
kyle-helper (kyle-pi-helper.service: the bridge, the source proxy and keys, mic, camera, publisher, the device module
loader), and each device module as dm-<name> (device-module@<name>.service, 0.17). This service does only what needs
root, asked over a Unix socket that only those users can open, and it checks who asked (SO_PEERCRED) against what each
may ask:

  kyle-helper:   wifi.scan, wifi.status, wifi.join      NetworkManager; a password goes into a root-only keyfile
                 wifi.country {country}                 the Wi-Fi country (iw, and cmdline.txt for later starts)
                 zone.set                               the system time zone (timedatectl)
                 display.turn {degrees, save}           turns the picture (wlr-randr); save keeps it (/etc/kyle-screen.conf)
                 backlight.set {level}                  a DSI panel's backlight (/sys/class/backlight)
                 pi.restart, pi.reset                   reboot; a reset first forgets the screen (profile and state)
                 update.start                           starts kyle-update.service (a signed release, if newer)
                 kiosk.restart                          restarts kyle-screen (the watchdog, a webcam plugged in)
                 modules.start, modules.stop {name}     a device module: its user, packages, unit drop-in, unit
  dm-<name>:     sandbox {job, argv, files}             a program its module.json names, as a throwaway user (below)

It makes no network calls of its own, keeps no secrets and parses only the JSON it is sent (and module.json files).

Sandbox jobs (review decision 4, made general in 0.17). A downloaded model is untrusted input to a large C++ program
(the printer's slicer), so a module's sandbox job runs as a throwaway user (systemd's DynamicUser) with no network, no
devices, nothing of the Pi's state in view and only its own work folder writable, one job at a time. The module hands
over open files, never a path: this service copies the inputs in, runs the program, and copies the outputs back.
"""
import fcntl, hashlib, json, os, re, shutil, stat, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, '/usr/local/share/kyle-pi')
import device_module, kyle_ipc

SOCKET = os.environ.get('KYLE_ROOT_SOCKET', '/run/kyle-pi-root/root.sock')
STATE = os.environ.get('KYLE_PI_STATE', '/var/lib/kyle-pi')
SCREEN_USER = 'kyle-helper'


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


class AppError(kyle_ipc.IPCError):
    pass


def nm_fields(line):
    """nmcli -t: fields split on ':', with '\\:' and '\\\\' escaped."""
    out, cur, i = [], '', 0
    while i < len(line):
        ch = line[i]
        if ch == '\\' and i + 1 < len(line):
            cur += line[i + 1]; i += 2; continue
        if ch == ':':
            out.append(cur); cur = ''
        else:
            cur += ch
        i += 1
    out.append(cur)
    return out


COUNTRIES = '/usr/share/zoneinfo/iso3166.tab'  # Debian's tzdata: code, tab, name
CMDLINES = ('/boot/firmware/cmdline.txt', '/boot/cmdline.txt')
REGDOM = 'cfg80211.ieee80211_regdom='


class Wifi:
    def __init__(self, run=subprocess.run, connections='/etc/NetworkManager/system-connections', countries=COUNTRIES, cmdlines=CMDLINES):
        self.run_cmd, self.connections = run, connections
        self.countries_file, self.cmdlines = countries, cmdlines

    def nm(self, args, timeout=40, stdin=None):
        try:
            r = self.run_cmd(['nmcli'] + args, capture_output=True, text=True, timeout=timeout, input=stdin)
        except FileNotFoundError:
            raise AppError('unavailable', 'This Pi has no NetworkManager (nmcli).')
        except subprocess.TimeoutExpired:
            raise AppError('timeout', 'Wi-Fi didn\'t answer in time.')
        return r

    def run(self, action, args):
        if action == 'scan':
            return self.scan()
        if action == 'status':
            return self.status()
        if action == 'join':
            return self.join(args)
        if action == 'country':
            return self.country(args)
        raise AppError('unknown', f'Wi-Fi has no {action}.')

    def countries(self):
        try:
            with open(self.countries_file, encoding='utf-8') as f:
                rows = [l.rstrip('\n').split('\t') for l in f if not l.startswith('#')]
        except OSError:
            raise AppError('unavailable', 'This Pi has no list of countries.')
        return {r[0]: r[1] for r in rows if len(r) == 2 and re.fullmatch('[A-Z]{2}', r[0])}

    def country(self, args):
        """The Wi-Fi country (which channels and power are allowed), and the ones there are. With `country`, sets it: at
        once (iw) and for every start after (the kernel's command line), as raspi-config does."""
        names, new = self.countries(), args.get('country')
        if new is not None and (not isinstance(new, str) or new not in names):
            raise AppError('bad_args', 'country is a two-letter code from the list.')
        path = next((p for p in self.cmdlines if os.path.isfile(p)), None)
        if not path:
            raise AppError('unavailable', 'This Pi has no cmdline.txt.')
        with open(path) as f:
            words = f.read().split()
        now = next((w[len(REGDOM):] for w in reversed(words) if w.startswith(REGDOM)), None)
        if new and new != now:
            # Without its root= the Pi wouldn't start: never write a line that hasn't one.
            if not any(w.startswith('root=') for w in words):
                raise AppError('failed', 'cmdline.txt doesn\'t look right, so it was left alone.')
            line = ' '.join([w for w in words if not w.startswith(REGDOM)] + [REGDOM + new]) + '\n'
            with open(path + '.tmp', 'w') as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + '.tmp', path)
            now = new
        if new:
            try:
                r = self.run_cmd(['iw', 'reg', 'set', new], capture_output=True, text=True, timeout=10)
                failed = r.returncode != 0 and (r.stderr or r.stdout).strip()
            except (OSError, subprocess.TimeoutExpired) as e:
                failed = str(e)
            if failed:
                log('Wi-Fi country: iw:', failed[:200], '(it counts from the next start)')
            log('Wi-Fi country:', new)
        return {'country': now, 'countries': [{'code': c, 'name': n} for c, n in sorted(names.items(), key=lambda x: x[1])]}

    def scan(self):
        r = self.nm(['-t', '-f', 'IN-USE,SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list', '--rescan', 'yes'])
        if r.returncode != 0:
            raise AppError('failed', (r.stderr or r.stdout).strip()[:200] or 'The scan failed.')
        nets = {}
        for line in r.stdout.splitlines():
            f = nm_fields(line)
            if len(f) < 4 or not f[1]:
                continue
            ssid, signal = f[1], int(f[2]) if f[2].isdigit() else 0
            sec = f[3].strip() not in ('', '--')
            n = nets.get(ssid)
            if not n or signal > n['signal']:
                nets[ssid] = {'ssid': ssid, 'signal': signal, 'secure': sec, 'current': f[0].strip() == '*' or bool(n and n['current'])}
            elif f[0].strip() == '*':
                n['current'] = True
        saved = self.saved()
        for n in nets.values():
            n['saved'] = n['ssid'] in saved
        return {'networks': sorted(nets.values(), key=lambda n: (not n['current'], -n['signal'], n['ssid'].lower()))[:40]}

    def saved(self):
        """Saved Wi-Fi connections by network name (SSID) → connection name. Imager names its own "netplan-wlan0-<ssid>",
        so the SSID is read from each one, not guessed from its name."""
        r = self.nm(['-t', '-f', 'NAME,TYPE', 'connection', 'show'], timeout=10)
        out = {}
        for line in (r.stdout.splitlines() if r.returncode == 0 else []):
            f = nm_fields(line)
            if len(f) < 2 or 'wireless' not in f[1]:
                continue
            q = self.nm(['-t', '-g', '802-11-wireless.ssid', 'connection', 'show', 'id', f[0]], timeout=10)
            ssid = q.stdout.strip() if q.returncode == 0 else ''
            if ssid:
                out.setdefault(ssid, f[0])
        return out

    def status(self):
        """What it's on. Whether Kyle answers is the screen service's to say (it has the network; this has no need)."""
        # --rescan no: the last scan's list. A plain "device wifi" scans again when that's 30 s old, about 4 s on a Pi 4.
        r = self.nm(['-t', '-f', 'ACTIVE,SSID,SIGNAL', 'device', 'wifi', 'list', '--rescan', 'no'], timeout=10)
        ssid, signal = None, None
        for line in (r.stdout.splitlines() if r.returncode == 0 else []):
            f = nm_fields(line)
            if len(f) >= 3 and f[0] == 'yes':
                ssid, signal = f[1], int(f[2]) if f[2].isdigit() else None
        return {'ssid': ssid, 'signal': signal}

    def join(self, args):
        ssid = args.get('ssid')
        if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32 or any(ord(ch) < 32 for ch in ssid):
            raise AppError('bad_args', 'ssid is the network\'s name, up to 32 bytes.')
        pw = args.get('password')
        if pw is not None and (not isinstance(pw, str) or len(pw) > 63 or any(ord(ch) < 32 for ch in pw)):
            raise AppError('bad_args', 'The password is up to 63 characters.')
        if pw and len(pw) < 8:
            raise AppError('bad_password', 'A Wi-Fi password has at least 8 characters.')
        hidden = args.get('hidden') is True
        if pw:
            # A new password: a keyfile only root reads, loaded and brought up by name. The password never goes on a
            # command line (nmcli's --ask is for people, not scripts), and it's kept for the next boot.
            # Under a name of its own (review C9): a wrong password drops only this try, and the network's saved good
            # keyfile stays until this one has joined.
            name = self.write_keyfile(ssid, pw, hidden)
            r = self.nm(['--wait', '40', 'connection', 'up', 'id', name], timeout=50)
            if r.returncode != 0:
                self.drop_keyfile(name)
            else:
                for old in self.keyfiles_for(ssid):
                    if old != name:
                        self.drop_keyfile(old)
        else:
            known = self.saved().get(ssid)
            cmd = ['connection', 'up', 'id', known] if known else ['device', 'wifi', 'connect', ssid] + (['hidden', 'yes'] if hidden else [])
            r = self.nm(['--wait', '40'] + cmd, timeout=50)
        out = (r.stdout + r.stderr).strip()
        if r.returncode == 0:
            log('Wi-Fi: joined', ssid)
            return {'ssid': ssid, 'joined': True}
        log('Wi-Fi: joining', ssid, 'failed:', out[:200])
        if re.search(r'[Ss]ecrets were required|password|802-11-wireless-security|psk|key-mgmt', out):
            raise AppError('bad_password', 'That password didn\'t work.' if pw else 'This network needs a password.')
        if re.search(r'No network with SSID|not found|No suitable device', out):
            raise AppError('not_found', 'That network isn\'t in range.')
        raise AppError('failed', 'Couldn\'t join that network.')

    def keyfile_path(self, name):
        return os.path.join(self.connections, name + '.nmconnection')

    @staticmethod
    def keyfile_base(ssid):
        return 'kyle-' + hashlib.sha1(ssid.encode()).hexdigest()[:10]

    def keyfiles_for(self, ssid):
        """The names of the keyfiles this Pi wrote for a network: the one from before 0.15.2, and tries since."""
        base = self.keyfile_base(ssid)
        try:
            files = os.listdir(self.connections)
        except OSError:
            return []
        return sorted(f[:-len('.nmconnection')] for f in files
                      if f.endswith('.nmconnection') and re.fullmatch(re.escape(base) + r'(-[0-9a-f]{6})?', f[:-len('.nmconnection')]))

    def write_keyfile(self, ssid, pw, hidden=False):
        import uuid
        name = self.keyfile_base(ssid) + '-' + uuid.uuid4().hex[:6]
        # An SSID as NetworkManager's keyfile reads it: as is when plain, else as its bytes (65;66;...).
        plain = re.fullmatch(r"[A-Za-z0-9 _.@+:/()!?'-]+", ssid) and ssid == ssid.strip()
        ssid_line = ssid if plain else ''.join(f'{b};' for b in ssid.encode())
        psk = pw.replace('\\', '\\\\')
        # GKeyFile drops spaces at either end of a value: escaped, they stay.
        lead, trail = len(psk) - len(psk.lstrip(' ')), len(psk) - len(psk.rstrip(' '))
        if lead or trail:
            core = psk.strip(' ')
            psk = ('\\s' * lead + core + '\\s' * trail) if core else '\\s' * len(psk)
        body = (f'[connection]\nid={name}\nuuid={uuid.uuid4()}\ntype=wifi\nautoconnect=true\n\n'
                f'[wifi]\nmode=infrastructure\nssid={ssid_line}\n' + ('hidden=true\n' if hidden else '') +
                f'\n[wifi-security]\nkey-mgmt=wpa-psk\npsk={psk}\n\n[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto\n')
        path = self.keyfile_path(name)
        fd = os.open(path + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(body)
        os.replace(path + '.tmp', path)
        self.nm(['connection', 'load', path], timeout=15)
        return name

    def drop_keyfile(self, name):
        self.nm(['connection', 'delete', 'id', name], timeout=15)
        try:
            os.remove(self.keyfile_path(name))
        except OSError:
            pass

wifi = Wifi()


ZONEINFO = '/usr/share/zoneinfo'
ZONE_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$')


def current_zone(run=subprocess.run):
    r = run(['timedatectl', 'show', '-p', 'Timezone', '--value'], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    try:
        return os.path.relpath(os.path.realpath('/etc/localtime'), ZONEINFO)
    except Exception:
        return None


def set_zone(zone, run=subprocess.run, zoneinfo=ZONEINFO):
    """clock.zone: the system time zone, by its IANA name. {'status', 'zone', 'changed'} or {'status', 'error'}."""
    if not isinstance(zone, str) or not ZONE_NAME.match(zone):
        return {'status': 'failed', 'error': 'zone is an IANA time zone, like "America/New_York".'}
    path = os.path.realpath(os.path.join(zoneinfo, zone))
    if not path.startswith(os.path.realpath(zoneinfo) + os.sep) or not os.path.isfile(path):
        return {'status': 'failed', 'error': f'This Pi doesn\'t know the time zone "{zone}".'}
    if current_zone(run) == zone:
        return {'status': 'done', 'zone': zone, 'changed': False}
    r = run(['timedatectl', 'set-timezone', zone], capture_output=True, text=True)
    if r.returncode != 0:
        log('clock.zone', zone, 'failed:', (r.stderr or '').strip()[:200])
        return {'status': 'failed', 'error': f'Setting the time zone failed: {(r.stderr or "").strip()[:200]}'}
    log('clock.zone: now', zone)
    return {'status': 'done', 'zone': zone, 'changed': True}


KIOSK_USER = 'kyle'  # 0.15: the kiosk's own user (no sudo, no SSH); 'pi' stays the admin login
DEFAULT_ZONE = 'Etc/UTC'


def kiosk_profile(user=KIOSK_USER):
    """Chromium's profile for the kiosk's user (kyle-kiosk sets no --user-data-dir): the screen's cookie lives here."""
    import pwd
    try:
        home = pwd.getpwnam(user).pw_dir
    except KeyError:
        return None
    return os.path.join(home, '.config', 'chromium')


def free_remote_mic(call=None):
    """Before a reset: the remote mic this Pi is paired with is let go, so another can pair with it (sense_mic.py reaches it;
    this service has no network). One that isn't answering keeps its claim until its card is written again."""
    try:
        r = (call or kyle_ipc.call)(os.environ.get('SENSE_MIC_SOCKET', '/run/sense-mic/mic.sock'), {'op': 'reset'}, timeout=30)
        freed = (r.get('value') or {}).get('freed')
        if freed is not None:
            log('Reset: the remote mic', 'is free again' if freed else 'didn\'t answer, so its card has to be written again')
    except kyle_ipc.IPCError as e:
        log('Reset: the mic service didn\'t answer:', e)


def forget_screen(state=None, profile=None, run=subprocess.run):
    """A reset: what this Pi knows of its owner goes. Chromium's profile (the screen's cookie: a new code next start), and
    everything in the state folder (source keys, app stores, caches, the job buffer, printer files, notices). Wi-Fi, the
    installed release and the setup stay. Returns what it removed, for the log."""
    state = state or STATE
    gone = []
    # Nothing writes the state back while it goes: the kiosk, the screen service and the device modules stop first.
    run(['systemctl', 'stop', 'kyle-screen', 'kyle-pi-helper', 'device-module@*', 'device-registry', 'sense-mic'], check=False)
    # Each device module's own state (print files, job buffers, notices) goes too; the modules themselves stay.
    mstate = os.environ.get('DEVICE_MODULES_STATE', '/var/lib/device-modules')
    if state is STATE and os.path.isdir(mstate):
        for name in os.listdir(mstate):
            shutil.rmtree(os.path.join(mstate, name), ignore_errors=True)
            gone.append(os.path.join(mstate, name))
    # What the modules kept and shared (0.25), a light bridge's key among it.
    registry = os.environ.get('DEVICE_REGISTRY_DIR', '/var/lib/device-registry')
    if state is STATE and os.path.isdir(registry):
        for name in os.listdir(registry):
            os.remove(os.path.join(registry, name))
            gone.append(os.path.join(registry, name))
    mics = os.environ.get('SENSE_MIC_DIR', '/var/lib/sense-mic')
    if state is STATE and os.path.isdir(mics):
        for name in os.listdir(mics):
            os.remove(os.path.join(mics, name))
            gone.append(os.path.join(mics, name))
    # The kiosk's profile, and the one a Pi from before 0.15 kept under pi (install.sh moves it; this is in case).
    for p in ([profile] if profile is not None else [kiosk_profile(), kiosk_profile('pi')]):
        if p and os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            gone.append(p)
    if os.path.isdir(state):
        for name in os.listdir(state):
            path = os.path.join(state, name)
            # The monitor's own brightness, saved while dimmed, stays: the helper puts it back soon after its start (review C8), so
            # a reset while asleep or dimmed doesn't leave the new pairing code on a black screen.
            if name == 'screen' and os.path.isdir(path):
                kept = os.path.join(path, 'brightness')
                for sub in os.listdir(path):
                    p = os.path.join(path, sub)
                    if p == kept:
                        continue
                    if os.path.isdir(p) and not os.path.islink(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                    gone.append(p)
                continue
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
            gone.append(path)
    run(['timedatectl', 'set-timezone', DEFAULT_ZONE], check=False)
    return gone


def restart_pi(reset=False, wait=2, run=subprocess.run):
    time.sleep(wait)
    if reset:
        free_remote_mic()
        log('Reset: forgot', ', '.join(forget_screen(run=run)) or 'nothing')
    log('Restarting the Pi' + (' after a reset' if reset else ''))
    run(['systemctl', 'reboot'], check=False)




def restart_kiosk(why):
    log('Restarting the kiosk:', why)
    subprocess.run(['systemctl', 'restart', 'kyle-screen'], check=False)


def start_update(run=subprocess.run):
    r = run(['systemctl', 'start', '--no-block', 'kyle-update.service'], capture_output=True, text=True)
    if r.returncode != 0:
        raise AppError('failed', f'kyle-update would not start: {(r.stderr or "").strip()[:200]}')
    log('update: kyle-update started')
    return {}


# ---- device modules: start and stop them as their own users, and their sandbox jobs

MODULES_DIR = os.environ.get('DEVICE_MODULES_DIR', '/opt/device-modules')
UNIT_DIR = os.environ.get('DEVICE_UNIT_DIR', '/etc/systemd/system')
SANDBOX_DIR = os.environ.get('DEVICE_SANDBOX_DIR', '/var/lib/device-sandbox')  # root 0700; each job's folder in it
SANDBOX_LOCK = threading.Lock()  # one job at a time: a slicer can take a GB of memory
INSTALLING = set()
MODULES_STATE = os.environ.get('DEVICE_MODULES_STATE', '/var/lib/device-modules')
FILES_FAILED = {}         # module -> (when its files last failed, how many times in a row)
FILES_RETRY = 3600        # the longest wait before failed files are fetched again: 5, 15, 45 min, then this
ARG = re.compile(r'^[A-Za-z0-9_.,:=%+@/-]{1,200}$')
FILE_NAME = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,39}$')
MAX_IN = 200 * 1024 * 1024
MAX_OUT = 200 * 1024 * 1024


def module_of(user):
    """The module a dm-<name> user runs, or None."""
    return user[3:] if user.startswith('dm-') and device_module.NAME.match(user[3:]) else None


def manifest(name):
    if not isinstance(name, str) or not device_module.NAME.match(name):
        raise AppError('bad_args', 'name is a module name.')
    try:
        return device_module.read_manifest(os.path.join(MODULES_DIR, name))
    except device_module.ManifestError as e:
        raise AppError('bad_module', f'{name}: {e}')


def unit_dropin(m):
    """What the manifest asks for, as the module unit's drop-in: its groups, and no network when it needs none. With a
    network, never this Pi itself on 127.* (Dec 24 review, finding 5): the kiosk's Chromium has its debugging port
    there, and whoever reaches it has the screen's cookie. 127.0.0.53 is a local DNS resolver's, where there is one."""
    groups = ' '.join(['kyle-pi'] + [g for g in m['needs']['groups'] if group_exists(g)])
    lines = ['[Service]', f'SupplementaryGroups={groups}']
    if m['needs']['network'] == 'none':
        lines += ['PrivateNetwork=yes', 'IPAddressDeny=any', 'RestrictAddressFamilies=AF_UNIX']
    elif m['needs']['network'] == 'lan':
        lines += ['IPAddressAllow=127.0.0.53 link-local multicast 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7',
                  'IPAddressDeny=any']
    else:
        lines += ['IPAddressAllow=127.0.0.53', 'IPAddressDeny=127.0.0.0/8 ::1']
    return '\n'.join(lines) + '\n'


def group_exists(g):
    import grp
    try:
        grp.getgrnam(g)
        return True
    except KeyError:
        return False


def files_dir(name):
    return os.path.join(MODULES_STATE, name, 'files')


def files_missing(name, m):
    """The manifest's files not here as checked: a file's SHA-256 is checked again whenever its size or time changed
    since it was last checked (kept in files/.checked), so a damaged file is fetched again, and an unchanged one isn't
    read on every start."""
    d = files_dir(name)
    stamps_path = os.path.join(d, '.checked')
    try:
        with open(stamps_path) as fh:
            stamps = json.load(fh)
    except (OSError, ValueError):
        stamps = {}
    out, changed = [], False
    for f in m['files']:
        path = os.path.join(d, f['name'])
        try:
            st = os.stat(path)
        except OSError:
            out.append(f)
            continue
        stamp = [f['sha256'], st.st_size, st.st_mtime_ns]
        if stamps.get(f['name']) == stamp:
            continue
        if st.st_size == f['bytes'] and sha256_of(path) == f['sha256']:
            stamps[f['name']], changed = stamp, True
            continue
        out.append(f)
    if changed:
        try:
            with open(stamps_path, 'w') as fh:
                json.dump(stamps, fh)
        except OSError:
            pass
    return out


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def fetch_files(name, files, run=subprocess.run):
    """Fetch a module's files into its files folder (root's, readable by the module), each checked by size and SHA-256
    before it gets its name. This service has no network, so curl runs as its own unit, writing only that folder.
    The names of the files that failed."""
    state, d = os.path.join(MODULES_STATE, name), files_dir(name)
    if not os.path.isdir(MODULES_STATE):
        # Made as systemd would (0755): this service's umask is 0077, and each module must reach its own folder in it.
        os.makedirs(MODULES_STATE, exist_ok=True)
        os.chmod(MODULES_STATE, 0o755)
    if not os.path.isdir(state):
        # The module's StateDirectory, made as systemd would (its user, 0700), so systemd never re-owns what's in it.
        import pwd
        os.makedirs(state, mode=0o700, exist_ok=True)
        try:
            u = pwd.getpwnam(f'dm-{name}')
            os.chown(state, u.pw_uid, u.pw_gid)
        except KeyError:
            pass
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o755)  # this service's umask is 0077; the module reads its files
    failed = []
    for f in files:
        path = os.path.join(d, f['name'])
        part = path + '.part'
        try:
            os.unlink(part)
        except OSError:
            pass
        log('modules:', name, 'fetching', f['name'], f'({f["bytes"] // 1024} KB)')
        r = run(['systemd-run', '--quiet', '--wait', '--collect', '--pipe', f'--unit=device-module-files-{name}',
                 '-p', 'ProtectSystem=strict', '-p', f'ReadWritePaths={d}', '-p', 'ProtectHome=yes', '-p', 'PrivateTmp=yes',
                 # --retry: a busy host (429, 5xx) is asked again when it says, or after 1 s, 2 s, 4 s and so on.
                 '/usr/bin/curl', '-fsSL', '--proto', '=https', '--retry', '6', '--max-time', '1800',
                 '--max-filesize', str(f['bytes']), '-o', part, '--', f['url']],
                capture_output=True, text=True, timeout=2000)
        try:
            ok = r.returncode == 0 and os.path.getsize(part) == f['bytes'] and sha256_of(part) == f['sha256']
        except OSError:
            ok = False
        if not ok:
            log('modules:', name, f['name'], 'not the file module.json names, so it isn\'t used:',
                (r.stderr or '').strip()[-200:] or f'curl {r.returncode}')
            try:
                os.unlink(part)
            except OSError:
                pass
            failed.append(f['name'])
            continue
        os.chmod(part, 0o644)
        os.replace(part, path)
    return failed


def fetch_optional(name, run=subprocess.run, sleep=time.sleep, tries=48):
    """The files a module works without (`optional`), while it runs already: tried again each hour for two days, and
    from the next start."""
    if ('optional', name) in INSTALLING:
        return
    INSTALLING.add(('optional', name))

    def go():
        try:
            for _ in range(tries):
                files = [f for f in files_missing(name, manifest(name)) if f.get('optional')]
                if not files or not fetch_files(name, files, run=run):
                    return
                sleep(FILES_RETRY)
        except Exception as e:  # taken off meanwhile
            log('modules:', name, 'optional files:', type(e).__name__)
        finally:
            INSTALLING.discard(('optional', name))
    threading.Thread(target=go, daemon=True).start()


def module_start(name, run=subprocess.run):
    """Its user, its packages and its files (the first time: apt and downloads, which can take minutes, so in the
    background), its unit's drop-in, then the unit. {state: started|installing|files_failed}."""
    m = manifest(name)
    user = f'dm-{name}'
    if run(['id', user], capture_output=True).returncode != 0:
        run(['useradd', '--system', '--no-create-home', '--home-dir', '/nonexistent', '--shell', '/usr/sbin/nologin',
             '--comment', f'Device module {name}', user], check=True, capture_output=True)
    d = os.path.join(UNIT_DIR, f'device-module@{name}.service.d')
    os.makedirs(d, mode=0o755, exist_ok=True)
    path = os.path.join(d, 'needs.conf')
    want = unit_dropin(m)
    try:
        with open(path) as f:
            same = f.read() == want
    except OSError:
        same = False
    if not same:
        with open(path, 'w') as f:
            f.write(want)
        run(['systemctl', 'daemon-reload'], capture_output=True)
    missing = [p for p in m['packages'] if run(['dpkg', '-s', p], capture_output=True).returncode != 0]
    gone = files_missing(name, m)
    files = [f for f in gone if not f.get('optional')]
    if len(gone) > len(files):
        fetch_optional(name, run=run)
    failed_at, times = FILES_FAILED.get(name, (0, 1))
    if files and time.time() - failed_at < min(FILES_RETRY, 300 * 3 ** (times - 1)):
        return {'state': 'files_failed'}
    if missing or files:
        if name in INSTALLING:
            return {'state': 'installing'}
        INSTALLING.add(name)

        def install():
            try:
                if files and fetch_files(name, files, run=run):
                    FILES_FAILED[name] = (time.time(), FILES_FAILED.get(name, (0, 0))[1] + 1)
                    return
                FILES_FAILED.pop(name, None)
                if not missing:
                    run(['systemctl', 'start', f'device-module@{name}'], capture_output=True)
                    return
                log('modules:', name, 'needs', ' '.join(missing))
                # apt needs the network, which this service hasn't: it runs as its own unit (names checked by read_manifest).
                pk = ' '.join(missing)
                r = run(['systemd-run', '--quiet', '--wait', '--collect', '--pipe', f'--unit=device-module-packages-{name}',
                         '-p', 'Environment=DEBIAN_FRONTEND=noninteractive', '/bin/sh', '-c',
                         f'apt-get install -y --no-install-recommends {pk} || {{ apt-get update && apt-get install -y --no-install-recommends {pk}; }}'],
                        capture_output=True, text=True, timeout=1800)
                if r.returncode != 0:
                    log('modules:', name, 'packages failed:', (r.stderr or '').strip()[-200:])
                run(['systemctl', 'start', f'device-module@{name}'], capture_output=True)
            finally:
                INSTALLING.discard(name)
        threading.Thread(target=install, daemon=True).start()
        return {'state': 'installing'}
    run(['systemctl', 'start', f'device-module@{name}'], capture_output=True)
    return {'state': 'started'}


def module_stop(name, run=subprocess.run):
    if not isinstance(name, str) or not device_module.NAME.match(name):
        raise AppError('bad_args', 'name is a module name.')
    run(['systemctl', 'stop', f'device-module@{name}'], capture_output=True)
    return {'state': 'stopped'}


DEVICE_MODULE_CLI = os.environ.get('DEVICE_MODULE_CLI', '/usr/local/bin/device-module')


def module_add(name, run=subprocess.run):
    """modules.add from the owner's AI: device-module add, which fetches Kyle's signed catalog and the module, so it
    runs as its own unit (this service has no network), in the background. {state: adding}; the module's own status
    and list_devices say when it's there. Its files come when it first starts."""
    if not isinstance(name, str) or not device_module.NAME.match(name):
        raise AppError('bad_args', 'name is a module name from Kyle\'s library.')
    r = run(['systemd-run', '--quiet', '--collect', f'--unit=device-module-add-{name}', DEVICE_MODULE_CLI, 'add', name],
            capture_output=True, text=True)
    if r.returncode != 0:
        if 'already' in (r.stderr or '') or 'exists' in (r.stderr or ''):
            return {'state': 'adding'}
        raise AppError('failed', 'The Pi couldn\'t start adding it.')
    log('modules: adding', name)
    return {'state': 'adding'}


def module_remove(name, run=subprocess.run):
    """modules.remove from the owner's AI: device-module remove (one of Kyle's signed modules, not while it's busy)."""
    if not isinstance(name, str) or not device_module.NAME.match(name):
        raise AppError('bad_args', 'name is a module name.')
    r = run([DEVICE_MODULE_CLI, 'remove', name], capture_output=True, text=True, timeout=60)
    words = ((r.stdout or '') + (r.stderr or '')).strip().splitlines()
    if r.returncode != 0:
        raise AppError('refused', (words[-1] if words else 'It wasn\'t removed.').replace('device-module: ', ''))
    log('modules: removed', name)
    return {'state': 'removed'}


def sandbox_cmd(unit, work, memory_mb, timeout_s):
    """systemd-run for one job: a throwaway user (DynamicUser), no network, only /work (its own folder) writable."""
    props = [
        'DynamicUser=yes',            # a user made for this run and gone after it; also ProtectSystem=strict, PrivateTmp
        'PrivateNetwork=yes', 'IPAddressDeny=any', 'RestrictAddressFamilies=AF_UNIX',
        'PrivateDevices=yes', 'ProtectHome=yes', 'ProtectProc=invisible', 'ProcSubset=pid',
        'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectKernelLogs=yes', 'ProtectControlGroups=yes',
        'ProtectClock=yes', 'ProtectHostname=yes', 'RestrictNamespaces=yes', 'RestrictRealtime=yes', 'LockPersonality=yes',
        'NoNewPrivileges=yes', 'CapabilityBoundingSet=', 'SystemCallArchitectures=native',
        'SystemCallFilter=@system-service', 'SystemCallFilter=~@privileged',
        # Nothing of the Pi's own state, or anyone's keys, in view: /var/lib is an empty folder in there.
        'TemporaryFileSystem=/var/lib /run /srv /mnt /media /opt',
        f'BindPaths={work}:/work', 'WorkingDirectory=/work', 'Environment=HOME=/work',
        f'MemoryMax={memory_mb}M', 'MemorySwapMax=0', f'RuntimeMaxSec={timeout_s}', 'Nice=10', 'CPUWeight=20',
        'LimitFSIZE=250M', 'LimitNOFILE=256', 'TasksMax=64', 'UMask=0022',
    ]
    return ['systemd-run', '--quiet', '--wait', '--collect', '--pipe', f'--unit={unit}', '--service-type=exec'] + \
        [x for p in props for x in ('-p', p)]


def copy_fd(src_fd, dst_fd, limit):
    n = 0
    while True:
        chunk = os.read(src_fd, 1 << 20)
        if not chunk:
            return n
        n += len(chunk)
        if n > limit:
            raise AppError('too_big', 'The file is too big.')
        os.write(dst_fd, chunk)


def sandbox_job(module, a, fds, run=subprocess.run):
    """sandbox {job, argv, files: [{name, mode: r|w}]} with one open file per entry, from module dm-<module>.
    Runs the manifest's exec for that job with argv in a throwaway sandbox: the r files copied in, the w files copied
    back out if the program left plain files by those names. {rc, tail}: its exit code and its last line."""
    job, argv, files = a.get('job'), a.get('argv'), a.get('files')
    spec = manifest(module)['sandbox'].get(job) if isinstance(job, str) else None
    if not spec:
        raise AppError('bad_args', f'{module}\'s module.json has no sandbox job "{job}".')
    if not isinstance(argv, list) or len(argv) > 64 or not all(isinstance(x, str) and ARG.match(x) for x in argv):
        raise AppError('bad_args', 'argv is a list of plain arguments.')
    for x in argv:
        if '/' in x.split('=', 1)[-1] and not x.split('=', 1)[-1].startswith('/work/'):
            raise AppError('bad_args', 'A path in argv is under /work/.')
        if '..' in x:
            raise AppError('bad_args', 'No .. in argv.')
    if not isinstance(files, list) or len(files) != len(fds) or not 1 <= len(fds) <= device_module.MAX_FDS:
        raise AppError('bad_args', 'files names each open file handed over.')
    names = set()
    for f, fd in zip(files, fds):
        if not isinstance(f, dict) or not isinstance(f.get('name'), str) or not FILE_NAME.match(f['name']) or f['name'] in names \
                or f.get('mode') not in ('r', 'w'):
            raise AppError('bad_args', 'Each file has a plain name and mode r or w.')
        names.add(f['name'])
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AppError('bad_args', 'Each file is a plain file.')
        if f['mode'] == 'w' and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise AppError('bad_args', f'{f["name"]} is open for writing.')
    if not os.access(spec['exec'], os.X_OK):
        raise AppError('unavailable', f'{spec["exec"]} isn\'t installed on this Pi.')
    with SANDBOX_LOCK:
        os.makedirs(SANDBOX_DIR, mode=0o700, exist_ok=True)
        os.chmod(SANDBOX_DIR, 0o700)
        jid = 'j' + os.urandom(8).hex()
        work = os.path.join(SANDBOX_DIR, jid)
        os.mkdir(work, 0o700)
        try:
            for f, src in zip(files, fds):
                if f['mode'] != 'r':
                    continue
                fd = os.open(os.path.join(work, f['name']), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                try:
                    os.fchmod(fd, 0o644)  # the throwaway user reads it
                    os.lseek(src, 0, os.SEEK_SET)
                    copy_fd(src, fd, MAX_IN)
                finally:
                    os.close(fd)
            # The throwaway user writes here; nobody else can reach it (SANDBOX_DIR is root's alone).
            os.chmod(work, 0o1777)
            cmd = sandbox_cmd(f'device-sandbox-{module}-{jid}', work, spec['memory_mb'], spec['timeout_s']) + [spec['exec'], *argv]
            t0 = time.time()
            r = run(cmd, capture_output=True, text=True, timeout=spec['timeout_s'] + 60)
            tail = ((r.stderr or r.stdout or '').strip().splitlines()[-1:] or [''])[0][:200]
            if r.returncode == 0:
                for f, dst in zip(files, fds):
                    if f['mode'] != 'w':
                        continue
                    # What the throwaway user left, as a plain file of its own and nothing it could point elsewhere.
                    try:
                        fd = os.open(os.path.join(work, f['name']), os.O_RDONLY | os.O_NOFOLLOW)
                    except OSError:
                        return {'rc': 1, 'tail': f'It left no {f["name"]}.'}
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid == 0:
                            return {'rc': 1, 'tail': f'{f["name"]} isn\'t a plain file.'}
                        os.ftruncate(dst, 0)
                        os.lseek(dst, 0, os.SEEK_SET)
                        copy_fd(fd, dst, MAX_OUT)
                    finally:
                        os.close(fd)
            log('sandbox:', module, job, 'rc', r.returncode, f'{time.time() - t0:.0f} s', tail[:80] if r.returncode else '')
            return {'rc': r.returncode, 'tail': tail}
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ---- a DSI panel's backlight

BACKLIGHTS = '/sys/class/backlight'


def set_backlight(level):
    """Every panel's backlight to `level`, in its own steps (the Touch Display 2: 0 to 31)."""
    if not isinstance(level, int) or isinstance(level, bool) or level < 0:
        raise AppError('bad_args', 'level is a whole number from 0.')
    names = sorted(os.listdir(BACKLIGHTS)) if os.path.isdir(BACKLIGHTS) else []
    if not names:
        raise AppError('unavailable', 'This Pi has no panel with a backlight.')
    try:
        for name in names:
            with open(os.path.join(BACKLIGHTS, name, 'max_brightness')) as f:
                top = int(f.read())
            with open(os.path.join(BACKLIGHTS, name, 'brightness'), 'w') as f:
                f.write(str(min(level, top)))
    except (OSError, ValueError) as e:
        raise AppError('failed', f'The backlight didn\'t take it: {e}')
    return {'level': level}


# ---- which way up the picture is

CONF = os.environ.get('KYLE_SCREEN_CONF', '/etc/kyle-screen.conf')
KIOSK_USER = 'kyle'


def wlr(args, run=subprocess.run):
    """wlr-randr in the kiosk's own session, as the kiosk's user."""
    import pwd
    try:
        uid = pwd.getpwnam(KIOSK_USER).pw_uid
        r = run(['runuser', '-u', KIOSK_USER, '--', 'env', f'XDG_RUNTIME_DIR=/run/user/{uid}', 'WAYLAND_DISPLAY=wayland-0', 'wlr-randr'] + args,
                capture_output=True, text=True, timeout=10)
    except (KeyError, OSError, subprocess.TimeoutExpired):
        raise AppError('unavailable', 'The screen isn\'t running, so it can\'t be turned now.')
    if r.returncode != 0:
        log('wlr-randr:', (r.stderr or '').strip()[:200])
        raise AppError('unavailable', 'The screen didn\'t take the turn.')
    return r.stdout


def outputs(text):
    """wlr-randr's list as [(output, degrees)], only those that are on."""
    out = []
    for line in text.splitlines():
        if line and not line[0].isspace():
            out.append([line.split()[0], True, 0])
        elif out and line.strip().startswith('Enabled:'):
            out[-1][1] = line.split()[-1] == 'yes'
        elif out and line.strip().startswith('Transform:'):
            t = line.split()[-1]
            out[-1][2] = int(t) if t.isdigit() else 0
    return [(name, deg) for name, on, deg in out if on]


def turn_touch(degrees, run=subprocess.run):
    """The touch chip turned with the picture (kyle-kiosk --touch): cage 0.3 doesn't do it itself."""
    r = run(['/usr/local/bin/kyle-kiosk', '--touch', str(degrees)], capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        log('touch:', (r.stderr or '').strip()[:200])


def turn_display(degrees=None, save=False, wlr=wlr, conf=None, touch=turn_touch):
    """Turn the picture to this many degrees clockwise from how the panel is built (None: only say how it is now). Touch
    follows. save: it stays after a restart, an update and a reset."""
    if degrees is not None and (isinstance(degrees, bool) or degrees not in (0, 90, 180, 270)):
        raise AppError('bad_args', 'degrees is 0, 90, 180 or 270.')
    degrees = None if degrees is None else int(degrees)
    on = outputs(wlr([]))
    if not on:
        raise AppError('unavailable', 'No screen is on, so there\'s nothing to turn.')
    was = on[0][1]
    if degrees is None:
        return {'degrees': was}
    for name, now in on:
        if now != degrees:
            wlr(['--output', name, '--transform', str(degrees) if degrees else 'normal'])
    if degrees != was:
        touch(degrees)
    if save:
        conf = conf or CONF
        with open(conf) as f:
            lines = [l for l in f.read().splitlines() if not re.match(r'\s*KYLE_ROTATE=', l)]
        with open(conf + '.tmp', 'w') as f:
            f.write('\n'.join(lines + [f'KYLE_ROTATE={degrees}']) + '\n')
        os.chmod(conf + '.tmp', 0o644)
        os.replace(conf + '.tmp', conf)
        log('The picture is turned', degrees, 'degrees, saved')
    return {'degrees': degrees, 'was': was}


# ---- the socket

def handle(msg, fds, user):
    if not isinstance(msg, dict):
        raise AppError('bad_args', 'A request is a JSON object.')
    op, a = msg.get('op'), msg.get('args') or {}
    if not isinstance(a, dict):
        raise AppError('bad_args', 'args is an object.')
    if module_of(user):
        if op == 'sandbox':
            return {'ok': True, 'value': sandbox_job(module_of(user), a, fds)}
        raise AppError('not_allowed', f'A device module can\'t ask for {op}.')
    if user != SCREEN_USER:
        raise AppError('not_allowed', 'Not yours to ask.')
    if op == 'modules.start':
        return {'ok': True, 'value': module_start(a.get('name'))}
    if op == 'modules.stop':
        return {'ok': True, 'value': module_stop(a.get('name'))}
    if op == 'modules.add':
        return {'ok': True, 'value': module_add(a.get('name'))}
    if op == 'modules.remove':
        return {'ok': True, 'value': module_remove(a.get('name'))}
    if op in ('wifi.scan', 'wifi.status', 'wifi.join', 'wifi.country'):
        return {'ok': True, 'value': wifi.run(op.split('.')[1], a)}
    if op == 'zone.set':
        r = set_zone(a.get('zone'))
        return {'ok': True, 'value': r}
    if op == 'display.turn':
        return {'ok': True, 'value': turn_display(a.get('degrees'), a.get('save') is True)}
    if op == 'backlight.set':
        return {'ok': True, 'value': set_backlight(a.get('level'))}
    if op in ('pi.restart', 'pi.reset'):
        # The screen has its answer already; a moment for it to reach Kyle, then the reboot.
        threading.Thread(target=restart_pi, args=(op == 'pi.reset',), daemon=True).start()
        return {'ok': True, 'value': {}}
    if op == 'update.start':
        return {'ok': True, 'value': start_update()}
    if op == 'kiosk.restart':
        restart_kiosk(str(a.get('why') or 'the screen asked')[:200])
        return {'ok': True, 'value': {}}
    raise AppError('unknown', f'The root service has no {op}.')


def main():
    os.umask(0o077)
    log('kyle-pi-root: listening on', SOCKET)
    # Group kyle-pi holds the two users that may call; the check above says what each may ask.
    kyle_ipc.serve(SOCKET, handle, allow=lambda u: u == SCREEN_USER or bool(module_of(u)), group='kyle-pi', mode=0o660, log=log)


if __name__ == '__main__':
    main()
