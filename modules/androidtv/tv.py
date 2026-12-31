"""
tv: what this module does on an Android TV, each as a fixed command over adb.Connection, and the TVs this Pi is paired
with (their address and serial number, in the module's own folder).
"""
import io, ipaddress, json, os, re, socket, struct, threading, time

import adb
import device_module as dm

KYLE = 'ai.instantcontext.kyle.frame'
# Names people say, for the apps most TVs have. Any other app goes by its package, as androidtv.apps lists them.
APPS = {'kyle': KYLE, 'youtube': 'com.google.android.youtube.tv', 'youtube tv': 'com.google.android.youtube.tvunplugged',
        'pluto': 'tv.pluto.android', 'pluto tv': 'tv.pluto.android', 'netflix': 'com.netflix.ninja', 'hulu': 'com.hulu.livingroomplus',
        'prime video': 'com.amazon.amazonvideo.livingroom', 'disney+': 'com.disney.disneyplus', 'tubi': 'com.tubitv',
        'plex': 'com.plexapp.android', 'spotify': 'com.spotify.tv.android', 'max': 'com.wbd.stream', 'peacock': 'com.peacocktv.peacockandroid',
        'paramount+': 'com.cbs.ott', 'apple tv': 'com.apple.atve.androidtv.appletv', 'play store': 'com.android.vending', 'settings': 'com.android.tv.settings'}
NAMES = {p: n for n, p in reversed(APPS.items())}
PACKAGE = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$')
# Only the web and a few players' own links: intent:, file: and content: links can reach inside the TV.
LINK = re.compile(r'^(https?://|(vnd\.youtube|spotify|plex|nflx):)[^\s\x00-\x1f]+$', re.I)
KEYS = {'up': 19, 'down': 20, 'left': 21, 'right': 22, 'ok': 23, 'back': 4, 'home': 3, 'menu': 82, 'play': 126, 'pause': 127,
        'play_pause': 85, 'stop': 86, 'next': 87, 'previous': 88, 'rewind': 89, 'fast_forward': 90, 'volume_up': 24, 'volume_down': 25,
        'mute': 164, 'channel_up': 166, 'channel_down': 167, 'guide': 172, 'info': 165, 'captions': 175, 'search': 84, 'delete': 67,
        'enter': 66, 'sleep': 223, 'wake': 224, **{str(n): 7 + n for n in range(10)}}
MAX_KEYS = 20
PLAYING = {2: 'paused', 3: 'playing', 6: 'loading'}   # Android's numbers; the rest (stopped, none, error) is nothing on
WIDTH = 1280             # a picture's: enough to read a TV's menus


class Bad(Exception):
    """What was asked for isn't right: the words are for the AI."""


def home_address(v):
    try:
        a = ipaddress.ip_address(str(v).strip())
        if a.version == 4 and a.is_private and not a.is_loopback and not a.is_link_local:
            return str(a)
    except ValueError:
        pass
    raise Bad('address is the TV\'s own on the home network, like 192.168.1.20.')


# ---- finding TVs: one mDNS question for what Android TVs announce

SERVICES = ('_androidtvremote2._tcp.local', '_adb._tcp.local')


def question(name):
    q = b''.join(bytes([len(p)]) + p.encode() for p in name.split('.')) + b'\0'
    return struct.pack('>6H', 0, 0, 1, 0, 0, 0) + q + struct.pack('>2H', 12, 0x8001)   # PTR, "answer me directly"


def find(wait=2.5):
    """[{address, debugging}] of the Android TVs that answer on this network."""
    ips = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.4)
            end, asked = time.monotonic() + wait, -9
            while time.monotonic() < end:
                if time.monotonic() - asked > 1:
                    asked = time.monotonic()
                    for name in SERVICES:
                        s.sendto(question(name), ('224.0.0.251', 5353))
                try:
                    data, (ip, _) = s.recvfrom(9000)
                except socket.timeout:
                    continue
                if len(data) > 2 and data[2] & 0x80 and (b'_androidtvremote2' in data or b'_adb' in data):
                    ips.add(ip)
    except OSError as e:
        dm.log('androidtv: looking for TVs failed:', type(e).__name__)
    return [{'address': ip, 'debugging': port_open(ip)} for ip in sorted(ips)]


def port_open(ip):
    try:
        socket.create_connection((ip, adb.PORT), timeout=1).close()
        return True
    except OSError:
        return False


# ---- one TV

def connected(c):
    """Who it is: {id, model, name}."""
    lines = c.script('getprop ro.serialno; getprop ro.product.model; settings get global device_name').decode('utf-8', 'replace').split('\n')
    serial, model, name = [x.strip()[:60] for x in (lines + ['', '', ''])[:3]]
    if not serial:
        raise adb.ADBError('failed', 'The TV didn\'t say which one it is.')
    return {'id': serial, 'model': model, 'name': model if name in ('', 'null') else name}


def called(package):
    return NAMES.get(package, package)


def state(c):
    """{app, awake, playing: [{app, state, title}]}"""
    t = c.script('dumpsys power | grep -m1 mWakefulness=; dumpsys window | grep mCurrentFocus=; echo ----; dumpsys media_session').decode('utf-8', 'replace')
    top, _, media = t.partition('----')
    focus = re.search(r'mCurrentFocus=Window\{\S+ \S+ ([\w.]+)', top)
    playing = []
    for block in re.split(r'\n(?=\s+package=)', media)[1:]:
        p, s = re.match(r'\s+package=([\w.]+)', block), re.search(r'state=PlaybackState \{state=(?:[A-Z_]+\()?(\d+)', block)
        if not p or not s or int(s[1]) not in PLAYING:
            continue
        title = re.search(r'metadata:.*?description=([^\n]{1,160})', block)
        title = title and re.sub(r'(, null)+$', '', title[1].strip())
        playing.append({'app': called(p[1]), 'state': PLAYING[int(s[1])], **({'title': title} if title and title != 'null' else {})})
    return {'app': called(focus[1]) if focus else None, 'awake': 'Awake' in top, 'playing': playing[:4]}


def picture(c, most):
    """The TV's screen as a JPEG of up to `most` bytes: (bytes, True when it's all black)."""
    from PIL import Image
    png = c.run('screencap', '-p', timeout=9)
    try:
        im = Image.open(io.BytesIO(png), formats=['PNG']).convert('RGB')
    except Exception:
        raise adb.ADBError('failed', 'The TV gave no picture. It may be asleep.')
    black = max(hi for _, hi in im.getextrema()) < 16
    im.thumbnail((WIDTH, WIDTH))
    for q in (82, 70, 55, 40, 25):
        out = io.BytesIO()
        im.save(out, 'JPEG', quality=q)
        if out.tell() <= most:
            return out.getvalue(), black
    raise adb.ADBError('failed', 'The picture is too big to send.')


def apps(c):
    """The packages with a place on the TV's home screen."""
    out = c.script('cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LEANBACK_LAUNCHER').decode('utf-8', 'replace')
    return sorted({m[1] for m in re.finditer(r'^\s*([\w.]+)/\S+\s*$', out, re.M)})


def package_for(name):
    n = str(name).strip()
    if n.lower() in APPS:
        return APPS[n.lower()]
    if PACKAGE.match(n):
        return n
    raise Bad(f'No app called "{n[:60]}" is known here. Give its package, from androidtv.apps.')


def started(out):
    t = out.decode('utf-8', 'replace')
    if 'unable to resolve Intent' in t or 'does not exist' in t or 'No activity found' in t:
        raise Bad('No app on the TV opens that.')
    if re.search(r'^(Error|Exception|java\.)', t, re.M):
        raise adb.ADBError('failed', 'The TV couldn\'t open that.')


def open_app(c, package):
    for category in ('LEANBACK_LAUNCHER', 'LAUNCHER'):
        out = c.run('cmd', 'package', 'resolve-activity', '--brief', '-a', 'android.intent.action.MAIN',
                    '-c', f'android.intent.category.{category}', package).decode('utf-8', 'replace')
        m = re.search(r'^(' + re.escape(package) + r'/\S+)\s*$', out, re.M)
        if m:
            return started(c.run('am', 'start', '-a', 'android.intent.action.MAIN', '-c', f'android.intent.category.{category}', '-n', m[1]))
    raise Bad(f'{called(package)} isn\'t on the TV.')


def open_link(c, url, package=None):
    if not LINK.match(url):
        raise Bad('link starts with https:// (or vnd.youtube:, spotify:, plex: or nflx:).')
    started(c.run('am', 'start', '-a', 'android.intent.action.VIEW', '-d', url, *(['-p', package] if package else [])))


def press(c, names):
    codes = [k for k in re.split(r'[\s,]+', str(names).strip().lower()) if k]
    if not 1 <= len(codes) <= MAX_KEYS:
        raise Bad(f'keys is 1 to {MAX_KEYS} buttons, like "down down ok".')
    unknown = [k for k in codes if k not in KEYS]
    if unknown:
        raise Bad(f'No button "{unknown[0][:30]}". There are: {", ".join(KEYS)}.')
    c.run('input', 'keyevent', *(str(KEYS[k]) for k in codes), timeout=9)
    return codes


def type_text(c, text):
    text = str(text)
    if not text or len(text) > 200 or not all(' ' <= ch <= '~' for ch in text):
        raise Bad('text is up to 200 plain letters, digits and signs.')
    if '%s' in text:
        raise Bad('The TV can\'t be sent the two characters %s together.')
    c.run('input', 'text', text.replace(' ', '%s'), timeout=9)


# ---- the TVs this Pi is paired with

class TVs:
    ASK = 300    # s for someone to allow this Pi on the TV

    def __init__(self, folder, connect=None, look=None):
        self.path, self.key_path = os.path.join(folder, 'tvs.json'), os.path.join(folder, 'adbkey')
        self.connect, self.look = connect or adb.Connection, look or find
        self.lock, self.key, self.open = threading.RLock(), None, {}
        self.waiting, self.error = None, None      # {address, until} while a TV is asking its owner
        try:
            with open(self.path) as f:
                self.tvs = [t for t in json.load(f) if isinstance(t, dict) and {'id', 'name', 'address'} <= t.keys()]
        except (OSError, ValueError, TypeError):
            self.tvs = []

    def save(self):
        dm.private_write(self.path, json.dumps(self.tvs))

    def mykey(self):
        with self.lock:
            self.key = self.key or adb.Key(self.key_path)
            return self.key

    def pick(self, name=None):
        with self.lock:
            tvs = list(self.tvs)
        if not tvs:
            raise adb.ADBError('unpaired', 'No TV is paired. androidtv.pair, then someone allows this Pi on the TV.')
        if name is None or not str(name).strip():
            if len(tvs) > 1:
                raise Bad(f'tv is one of: {", ".join(t["name"] for t in tvs)}.')
            return tvs[0]
        hits = [t for t in tvs if str(name).strip().lower() in (t['name'].lower(), t['id'].lower())]
        if len(hits) != 1:
            raise Bad(f'No one TV is called "{str(name)[:60]}". There are: {", ".join(t["name"] for t in tvs)}.')
        return hits[0]

    def on(self, tv):
        """A connection to it. The kept one when it still answers; else a new one, found again if its address changed."""
        with self.lock:
            c = self.open.get(tv['id'])
            if c:
                try:
                    c.run('true', timeout=2)
                    return c
                except adb.ADBError:
                    self.open.pop(tv['id']).close()
            try:
                c = self.known(tv, tv['address'])
            except adb.ADBError as e:
                if e.code != 'offline':
                    raise
                c = next((x for x in (self.moved(tv, t['address']) for t in self.look() if t['debugging'] and t['address'] != tv['address']) if x), None)
                if not c:
                    raise e
            self.open[tv['id']] = c
            return c

    def known(self, tv, address):
        """Connect there, and be sure it's this TV: another may have its address now."""
        c = self.connect(address, self.mykey())
        try:
            if connected(c)['id'] != tv['id']:
                raise adb.ADBError('offline', f'Another device has {tv["name"]}\'s address now.')
        except BaseException:
            c.close()
            raise
        return c

    def moved(self, tv, address):
        try:
            c = self.known(tv, address)
        except adb.ADBError:
            return None
        tv['address'] = address
        self.save()
        return c

    def pairing(self):
        w = self.waiting
        return w if w and time.time() < w['until'] else None

    def pair(self, address, name=None):
        """Offer this Pi's key to the TV there and wait for its owner, in the background."""
        with self.lock:
            if self.pairing():
                raise Bad(f'The TV at {self.waiting["address"]} is still asking. Allow or refuse it there first.')
            self.error, self.waiting = None, {'address': address, 'until': time.time() + self.ASK}
        t = threading.Thread(target=self._pair, args=(address, name), daemon=True)
        t.start()
        return t

    def _pair(self, address, name):
        try:
            c = self.connect(address, self.mykey(), ask=self.ASK)
            who = connected(c)
            with self.lock:
                others = [t for t in self.tvs if t['id'] != who['id']]
                want = (name or who['name']).strip()[:60] or 'TV'
                taken, n, label = {t['name'].lower() for t in others}, 2, want
                while label.lower() in taken:
                    label, n = f'{want} {n}', n + 1
                self.tvs = others + [{**who, 'name': label, 'address': address}]
                self.save()
                old = self.open.pop(who['id'], None)
                self.open[who['id']] = c
            if old:
                old.close()
            dm.log('androidtv: paired with', who['model'])
        except adb.ADBError as e:
            self.error = str(e)
        except Exception as e:
            dm.log('androidtv: pairing failed:', type(e).__name__, str(e)[:120])
            self.error = 'Pairing failed on the Pi.'
        finally:
            self.waiting = None

    def forget(self, tv):
        with self.lock:
            self.tvs = [t for t in self.tvs if t['id'] != tv['id']]
            self.save()
            c = self.open.pop(tv['id'], None)
        if c:
            c.close()
