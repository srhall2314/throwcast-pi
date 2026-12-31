#!/usr/bin/env python3
"""
kyle-pi-helper: the Pi's native half, beside Chromium (kyle-kiosk). Standard library only.

Since 0.15 (review A1) it runs as kyle-helper, not root, and Chromium as kyle, not pi. What needs root (Wi-Fi, the time
zone, restart and reset, updates, restarting the kiosk) it asks kyle-pi-root for over a socket; each device module is its
own service (device-module@<name>, as dm-<name>). The source keys are in its own state folder, /var/lib/kyle-pi/screen, which
only kyle-helper can read.

It talks to the kiosk's Chromium over its local debugging port (CDP, 127.0.0.1:9222):

- Watchdog. Every 5 s it asks the page for nothing. If the page doesn't answer for
  20 s (an agent's drawing stuck in a loop, say), it restarts the kiosk service. The
  screen's cookie is in Chromium's profile on disk, so it comes back as the same
  screen, in its live session.
- Native bridge. It gives the page window.KyleNative, as the Android app and Kyle
  Player do. What it runs, as the Android app 0.6 does:
  - live.look (live sessions): Chromium's own screenshot,
    posted to /screen/capture as the screen.
  - chime.play: the Android app's three sounds, made here and played over HDMI (aplay).
  - screen.sleep and screen.wake: a black cover over the page (on an OLED that's the
    pixels off), and the monitor's brightness to 0 over DDC/CI (ddcutil), when it
    answers. Cage can't switch its only output off. A reboot or a restarted helper
    wakes the screen, as a restarted Android app does.
  - client.update: starts kyle-update.service, which installs a newer signed release
    if Kyle has one (and then restarts this helper and the kiosk).
  - wifi.* (0.13.0): scan, join (a password goes into a root-only NetworkManager keyfile, never a command line or Kyle), status, and open/done
    to show the Pi's own Wi-Fi page (wifi.html, a file here: it works with no network). When the screen can't load
    Kyle for a while, the helper shows that page itself, and it goes back to the screen once Kyle answers.
  - client.restart and client.reset (0.13.0): reboot the Pi; a reset first forgets the screen (Chromium's profile and
    /var/lib/kyle-pi), so it comes back with a new code. Wi-Fi and the release stay.
  - clock.zone (0.8.1): the screen's time zone, set on the Kyle web or by the owner's agent;
    the page sends it when it changes. The system clock follows it (timedatectl), so
    the page and the apps it runs tell local time.
  - mic.*, camera.*, sense.* (0.9): in a live session, the screen's mic (speech to text on the Pi), camera
    (stills for live.look source "camera", people counts) and readings of the room and the Pi. Below, "feeds".
  - <module>.* (0.17): device modules (/opt/device-modules, module_host.py): each module's tools, by its name. Declared
    to Kyle, so an AI calls them with device_action; while its hardware is off it's declared as not running and a call
    says it's offline (0.28). The answer goes back as the ack's
    result, and a picture with it to /screen/capture (0.27). Their readings go as their streams in a live session, their notices to the owner's Inbox.
  - shared.* (0.25): what the modules keep and share (device_registry.py), for the owner's AI. Secrets never come here.
  - app.* (0.8): screen apps, layer 2 (apps/SPEC.md): the source proxy with
    the owner's keys, the app store, tts and the report. Below, "screen apps".
  Anything else, it says it doesn't have. Only the screen page's own frame may call it:
  an app's sandboxed frame inside it is refused. And only the Kyle screen page itself (the screen's address, on
  its own origin) or, for wifi.* alone, the Pi's Wi-Fi file: any other page that ends up in the tab gets no
  bridge, and the tab is sent back to the screen (0.14.1).
- Its own connection to Kyle (0.25, class Base), with a copy of the screen's cookie: commands reach the Pi with no page,
  and the settings on the device's page on the Kyle website are read and changed over it.
- CEC remote (0.8). The TV's remote, over HDMI-CEC, typed into the page as keys.
- Boot retry. If the page is Chromium's error page (Wi-Fi not up yet at boot, or the
  server down), it opens the screen again every 15 s.
"""
from concurrent.futures import ThreadPoolExecutor
import base64, json, math, os, random, re, socket, struct, subprocess, sys, threading, time, urllib.request, wave

sys.path[:0] = [os.path.dirname(os.path.realpath(__file__)), '/usr/local/share/kyle-pi']
import device_module, kyle_ipc, module_host

CDP = ('127.0.0.1', 9222)


def release_screen_url():
    """The release's own KYLE_SCREEN_URL, from its kyle-screen.conf (installed as /usr/local/share/kyle-pi/kyle-screen.conf,
    next to this file in a checkout): the one place the server's address is written down. /etc/kyle-screen.conf, which
    systemd passes in as the environment, wins."""
    for d in (os.path.dirname(os.path.realpath(__file__)), '/usr/local/share/kyle-pi'):
        try:
            with open(os.path.join(d, 'kyle-screen.conf')) as f:
                for line in f:
                    if line.startswith('KYLE_SCREEN_URL='):
                        return line.split('=', 1)[1].strip()
        except OSError:
            pass
    return ''


SCREEN_URL = os.environ.get('KYLE_SCREEN_URL') or release_screen_url()
SERVER = SCREEN_URL.rsplit('/screen', 1)[0]
COOKIE = 'kyle_screen'
WIFI_PAGE = os.environ.get('KYLE_WIFI_PAGE', '/usr/local/share/kyle-pi/wifi.html')
STARTING_PAGE = os.environ.get('KYLE_STARTING_PAGE', '/usr/local/share/kyle-pi/starting.html')
SETTINGS_PAGE = os.environ.get('KYLE_SETTINGS_PAGE', '/usr/local/share/kyle-pi/settings.html')
VERSION_FILE = os.environ.get('KYLE_VERSION_FILE', '/usr/local/share/kyle-pi/VERSION')


def origin_of(url):
    """scheme://host[:port] of an http(s) address, lowercased; None for anything else."""
    import urllib.parse
    try:
        u = urllib.parse.urlsplit(url if isinstance(url, str) else '')
    except ValueError:
        return None
    return f'{u.scheme}://{u.netloc.lower()}' if u.scheme in ('http', 'https') and u.hostname else None


def path_of(url):
    import urllib.parse
    try:
        return urllib.parse.urlsplit(url if isinstance(url, str) else '').path.rstrip('/')
    except ValueError:
        return None


SCREEN_ORIGIN, SCREEN_PATH = origin_of(SCREEN_URL), path_of(SCREEN_URL)


def page_kind(url, origin=None):
    """Which of our two pages a document is, by its address: 'screen' (the Kyle screen page, at the screen's own
    address and nowhere else on that server, which also serves apps and previews), 'wifi' (the Pi's own Wi-Fi file),
    'settings' or 'starting' (its other files; starting may ask for nothing),
    or None: any other page, which never gets the native bridge. origin, when given, is the document's own origin as
    Chromium reports it: it must agree, so a sandboxed or framed copy of an address doesn't count."""
    if not isinstance(url, str):
        return None
    if SCREEN_ORIGIN and origin_of(url) == SCREEN_ORIGIN and path_of(url) == SCREEN_PATH:
        return 'screen' if origin is None or origin == SCREEN_ORIGIN else None
    bare = url.split('#', 1)[0].split('?', 1)[0]
    for kind, path in (('wifi', WIFI_PAGE), ('settings', SETTINGS_PAGE), ('starting', STARTING_PAGE)):
        if bare == 'file://' + path:
            return kind if origin is None or origin.startswith('file:') else None
    return None


# What each of the Pi's own pages may ask for. Settings › Wi-Fi and Rotate open the Wi-Fi page from the settings page.
# The screen page may only open Settings: the page's actions change the screen, so only a person at it reaches them.
LOCAL_PAGE_MODULES = {'wifi': ('wifi',), 'settings': ('settings', 'wifi')}
SCREEN_MAY = {'settings': ('open',)}


# What Kyle may ask over the Pi's own connection (0.25), beside its device modules' tools. The rest is the screen page's.
BASE_ONLY = {'sense.mic'}   # the owner's AI and website choose the mic; a page never does
BASE_MODULES = ('chime', 'client', 'display', 'modules', 'settings', 'shared', 'status')


def allowed(kind, module, action):
    if kind == 'base':
        return f'{module}.{action}' in BASE_ONLY or (module in BASE_MODULES and (module, action) != ('status', 'dismiss')) or modules.has(module)
    if f'{module}.{action}' in BASE_ONLY:
        return False
    if kind == 'screen':
        return module not in SCREEN_MAY or action in SCREEN_MAY[module]
    return module in LOCAL_PAGE_MODULES.get(kind, ())


CHECK_EVERY, HUNG_AFTER, RETRY_EVERY = 5, 20, 15
STRAY_AFTER = 10  # seconds on a page that isn't ours before the tab is sent back to the screen
# The monitor's brightness before screen.sleep, so wake (or the next start) puts it back.
BRIGHTNESS_FILE = os.path.join(os.environ.get('KYLE_PI_STATE', '/var/lib/kyle-pi/screen'), 'brightness')

COVER = r"""(function () {
  function add() {
    if (document.getElementById('kyle-pi-sleep')) return;
    var d = document.createElement('div');
    d.id = 'kyle-pi-sleep';
    d.style.cssText = 'position:fixed;inset:0;background:#000;z-index:2147483647;cursor:none';
    document.documentElement.appendChild(d);
  }
  if (document.documentElement) add(); else document.addEventListener('DOMContentLoaded', add);
})();"""
UNCOVER = "(function () { var d = document.getElementById('kyle-pi-sleep'); if (d) d.remove(); })();"

BRIDGE = r"""(function () {
  // The screen page only: an app's sandboxed frame never gets the native bridge (the helper also
  // refuses any call that doesn't come from the page's own frame).
  if (window.KyleNative || window.top !== window) return;
  var wait = {};
  window.__kylePiReply = function (id, r) { var f = wait[id]; delete wait[id]; if (f) f(r); };
  window.KyleNative = { run: function (json) {
    return new Promise(function (res) {
      var id = Math.random().toString(36).slice(2);
      wait[id] = res;
      kylePiSend(JSON.stringify({ id: id, command: json }));
    });
  } };
})();"""


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ---- chime: the Android app's sounds (KyleNative.java), as notes {Hz, seconds, loudness 0–1}

RATE = 48000
SOUNDS = {
    'chime': [(1318.5, 0.45, 0.8), (1046.5, 0.9, 0.8)],  # E6 then C6, like a doorbell
    'alert': [(880, 0.16, 0.9), (0, 0.08, 0), (880, 0.16, 0.9), (0, 0.08, 0), (880, 0.16, 0.9)],
    'soft': [(659.3, 0.7, 0.45)],
}


def sound_file(sound):
    path = f'/tmp/kyle-pi-{sound}.wav'
    if os.path.exists(path):
        return path
    frames = bytearray()
    for hz, secs, loud in SOUNDS[sound]:
        for i in range(int(secs * RATE)):
            t = i / RATE
            v = 0 if hz == 0 else math.sin(2 * math.pi * hz * t) * min(1.0, t / 0.008) * math.exp(-3.2 * t / secs) * loud
            s = int(v * 0.7 * 32767)
            frames += struct.pack('<hh', s, s)
    with wave.open(path + '.part', 'wb') as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))
    os.replace(path + '.part', path)
    return path


def usb_speaker(asound='/proc/asound'):
    """The first USB sound card with an output (0.23), by name: a speaker somebody plugged in is there to be used."""
    for card in sorted(glob.glob(os.path.join(asound, 'card[0-9]*'))):
        if os.path.exists(os.path.join(card, 'usbid')) and glob.glob(os.path.join(card, 'pcm*p')):
            try:
                with open(os.path.join(card, 'id')) as f:
                    return f.read().strip()
            except OSError:
                pass
    return None


def audio_device(drm='/sys/class/drm'):
    """KYLE_AUDIO_DEVICE if it's set, else a USB speaker, else the HDMI port the monitor is on (vc4hdmi0 is HDMI-A-1)."""
    if os.environ.get('KYLE_AUDIO_DEVICE'):
        return os.environ['KYLE_AUDIO_DEVICE']
    usb = usb_speaker()
    if usb:
        return f'plughw:CARD={usb},DEV=0'
    def connected(port):
        # card0 on a Pi 5, card1 on a Pi 4.
        for path in glob.glob(os.path.join(drm, f'card*-HDMI-A-{port}', 'status')):
            try:
                with open(path) as f:
                    if f.read().strip() == 'connected':
                        return True
            except OSError:
                pass
        return False
    return 'hdmi:CARD=vc4hdmi1,DEV=0' if connected(2) and not connected(1) else 'hdmi:CARD=vc4hdmi0,DEV=0'


PLAY_LOCK = threading.Lock()  # one sound at a time on the HDMI device (review C19: two at once, "device busy")


# When the screen was last in use: a sound (an alarm, a timer) or a live session. kyle-os-update restarts nothing within
# 30 minutes of it.
IN_USE = os.environ.get('KYLE_IN_USE', '/var/cache/kyle-pi-helper/in-use')


def in_use():
    try:
        with open(IN_USE, 'a'):
            os.utime(IN_USE)
    except OSError:
        pass


def play(sound):
    in_use()
    if not PLAY_LOCK.acquire(timeout=10):
        log('chime.play:', sound, 'skipped: another sound is still playing')
        return
    try:
        r = subprocess.run(['aplay', '-q', '-D', audio_device(), sound_file(sound)], capture_output=True, timeout=10)
        log('chime.play:', sound, 'played' if r.returncode == 0 else f'aplay failed: {r.stderr.decode().strip()}')
    except Exception as e:
        log('chime.play:', sound, 'failed:', e)
    finally:
        PLAY_LOCK.release()


# ---- screen power: the DSI panel's backlight, or brightness over DDC/CI when the monitor answers

def ddc(*args):
    try:
        r = subprocess.run(['ddcutil', *args], capture_output=True, text=True, timeout=15)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


BACKLIGHTS = '/sys/class/backlight'  # a ribbon-cable (DSI) panel's own backlight, like the Touch Display 2's


def panel():
    """The DSI panel's backlight as (level, max), or None when this Pi has none (an HDMI monitor)."""
    try:
        for name in sorted(os.listdir(BACKLIGHTS)):
            with open(os.path.join(BACKLIGHTS, name, 'brightness')) as f, open(os.path.join(BACKLIGHTS, name, 'max_brightness')) as g:
                level, top = int(f.read()), int(g.read())
            if top > 0:
                return level, top
    except (OSError, ValueError):
        pass
    return None


def get_level():
    """The screen's brightness now: the panel's backlight step, else the monitor's over DDC/CI. None: it has neither."""
    p = panel()
    if p:
        return p[0]
    out = ddc('getvcp', '10', '--brief')  # "VCP 10 C 50 100", after any warnings it prints first
    line = next((l for l in (out or '').splitlines() if l.startswith('VCP 10 C ')), '')
    parts = line.split()
    return int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else None


def set_level(level):
    """True when the screen took it. The panel's file is only writable by root, so kyle-pi-root sets it."""
    if panel():
        try:
            root('backlight.set', {'level': level}, timeout=10)
            return True
        except AppError as e:
            log('backlight:', e)
            return False
    return ddc('setvcp', '10', str(level)) is not None


def dim():
    if saved_level() is None:
        log('screen.sleep: this screen has no brightness control; the cover only')
        return
    ok = set_level(0)
    log('screen.sleep: brightness 0' if ok else 'screen.sleep: setting the brightness failed; the cover only')


def undim():
    try:
        with open(BRIGHTNESS_FILE) as f:
            level = f.read().strip()
    except OSError:
        return
    if level.isdigit() and set_level(int(level)):
        log('screen.wake: brightness', level)
        os.remove(BRIGHTNESS_FILE)
    else:
        log('screen.wake: putting the brightness back failed; trying again at the next wake')


def saved_level():
    """The screen's own brightness, saved the first time we change it, so wake (or full) puts it back. None: no control."""
    try:
        with open(BRIGHTNESS_FILE) as f:
            v = f.read().strip()
        if v.isdigit():
            return int(v)
    except OSError:
        pass
    level = get_level()
    if level is None:
        return None
    os.makedirs(os.path.dirname(BRIGHTNESS_FILE), exist_ok=True)
    with open(BRIGHTNESS_FILE, 'w') as f:
        f.write(str(level))
    return level


def set_brightness(level):
    """A schedule's brightness (display.schedule, 0-100), or None for the screen's own level. True when the screen did it.
    Percent of the monitor's own level over DDC/CI, where a person sets that; of the panel's most on a DSI panel, which
    has no buttons. A panel stays lit above 0: its lowest step, not off."""
    if level is None:
        if os.path.exists(BRIGHTNESS_FILE):
            undim()
        return True
    base = saved_level()
    if base is None:
        log('screen.brightness: this screen has no brightness control; the page dims instead')
        return False
    p = panel()
    if p:
        target = max(1, round(p[1] * level / 100)) if level else 0
    else:
        target = max(0, min(base, round(base * level / 100)))
    ok = set_level(target)
    log('screen.brightness:', level, '->', target if ok else 'failed')
    return ok


class Power:
    """Asleep or not, across the pages the helper connects to."""

    def __init__(self):
        self.asleep = False
        self.lock = threading.Lock()  # one brightness change at a time, in order
        self.waiting = False  # started dimmed, and the page hasn't said yet how bright
        self.level, self.lift = None, None  # what the page's schedule wants (None: full), and what a status card needs

    def start(self, wait=60):
        """A run that starts dimmed or asleep (an update at night) leaves the screen so until the page, which knows the
        schedule, says how bright. One that stays silent (a pairing code, no Kyle) gets the screen's own brightness."""
        if not os.path.exists(BRIGHTNESS_FILE):
            return
        self.waiting = True
        t = threading.Timer(wait, self.give_up)
        t.daemon = True
        t.start()

    def give_up(self):
        with self.lock:
            if self.waiting:
                self.waiting = False
                undim()

    def sleep(self, page):
        self.asleep = True
        page.cover(True)
        with self.lock:
            self.waiting = False
            if self.asleep:
                dim()

    def wake(self, page):
        self.asleep = False
        page.cover(False)
        with self.lock:
            self.waiting = False
            if not self.asleep:
                undim()

    def brightness(self, level):
        with self.lock:
            self.waiting = False
            self.level = level
            if self.asleep:
                return True  # off hours win; the page sends its brightness again after wake
            return set_brightness(self.wanted())

    def wanted(self):
        return self.level if self.level is None or self.lift is None else max(self.level, self.lift)

    def lifted(self, level):
        """A status card that needs light (a sunrise, an alarm at night) lifts a dimmed screen while it shows; None ends it."""
        with self.lock:
            before, self.lift = self.wanted(), level
            if not self.asleep and not self.waiting and self.wanted() != before:
                set_brightness(self.wanted())


power = Power()


class WS:
    """Just enough of a WebSocket client for CDP: text frames, masked as a client must."""

    def __init__(self, url):
        host, rest = url.split('://', 1)[1].split('/', 1)
        h, p = host.split(':')
        self.s = socket.create_connection((h, int(p)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(f'GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                       f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'.encode())
        head = b''
        while b'\r\n\r\n' not in head:
            c = self.s.recv(1)
            if not c:
                raise ConnectionError('closed during handshake')
            head += c
        if b' 101 ' not in head.split(b'\r\n')[0]:
            raise ConnectionError(head.split(b'\r\n')[0].decode())
        self.lock = threading.Lock()

    def send(self, obj):
        data = json.dumps(obj).encode()
        n = len(data)
        hdr = bytes([0x81])
        hdr += bytes([0x80 | n]) if n < 126 else (bytes([0x80 | 126]) + struct.pack('>H', n) if n < 65536 else bytes([0x80 | 127]) + struct.pack('>Q', n))
        mask = os.urandom(4)
        with self.lock:
            self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _exact(self, n):
        out = b''
        while len(out) < n:
            c = self.s.recv(n - len(out))
            if not c:
                raise ConnectionError('closed')
            out += c
        return out

    def recv(self):
        msg = b''
        while True:
            b0, b1 = self._exact(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack('>H', self._exact(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._exact(8))[0]
            data = self._exact(n)
            op = b0 & 0x0F
            if op == 8:
                raise ConnectionError('closed by Chromium')
            if op in (9, 10):
                continue
            msg += data
            if b0 & 0x80:
                return json.loads(msg)


class Page:
    def __init__(self, ws_url):
        self.ws = WS(ws_url)
        self.cover_script = None
        self.next = 0
        self.waiting = {}
        self.cv = threading.Condition()
        self.contexts = {}  # execution context id: (frame id, is the frame's main world, its origin)
        self.main_frame = None
        self.url = None  # the address of the document in the tab's main frame now
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while True:
                m = self.ws.recv()
                if 'id' in m:
                    with self.cv:
                        self.waiting[m['id']] = m
                        self.cv.notify_all()
                elif m.get('method') == 'Runtime.executionContextCreated':
                    c = m['params']['context']
                    aux = c.get('auxData') or {}
                    self.contexts[c['id']] = (aux.get('frameId'), aux.get('isDefault') is True, c.get('origin'))
                elif m.get('method') == 'Runtime.executionContextsCleared':
                    self.contexts.clear()
                elif m.get('method') == 'Page.frameNavigated':
                    f = m['params'].get('frame') or {}
                    if not f.get('parentId'):  # the tab's own document moved: what it is decides what it may ask
                        self.main_frame, self.url = f.get('id') or self.main_frame, f.get('url')
                elif m.get('method') == 'Runtime.bindingCalled' and m['params'].get('name') == 'kylePiSend':
                    # Only the screen page's own frame may use the bridge, never an app's frame inside it.
                    ctx = self.contexts.get(m['params'].get('executionContextId'))
                    if not ctx or not ctx[1] or ctx[0] != self.main_frame:
                        log('Refused a bridge call from a frame that isn\'t the screen page')
                        continue
                    # And only our own pages: the Kyle screen page, or the Pi's Wi-Fi file (Wi-Fi calls only).
                    # Whatever else ends up in the tab (a link followed, an address typed with a keyboard) gets nothing.
                    kind = page_kind(self.url, ctx[2])
                    if not kind:
                        log('Refused a bridge call from a page that isn\'t the Kyle screen:', str(origin_of(self.url) or self.url)[:80])
                        continue
                    threading.Thread(target=self.command, args=(m['params']['payload'], kind), daemon=True).start()
        except Exception as e:
            log('CDP connection ended:', e)
            with self.cv:
                self.dead = True
                self.cv.notify_all()

    dead = False

    def call(self, method, params=None, timeout=10):
        with self.cv:
            self.next += 1
            i = self.next
        self.ws.send({'id': i, 'method': method, 'params': params or {}})
        end = time.time() + timeout
        with self.cv:
            while i not in self.waiting and not self.dead:
                left = end - time.time()
                if left <= 0:
                    return None
                self.cv.wait(left)
            return self.waiting.pop(i, None)

    def setup(self):
        self.call('Runtime.enable')
        self.call('Page.enable')  # without it, the scripts below never run on a reloaded page
        tree = self.call('Page.getFrameTree')
        frame = (tree or {}).get('result', {}).get('frameTree', {}).get('frame', {})
        self.main_frame, self.url = frame.get('id'), self.url or frame.get('url')
        self.call('Runtime.addBinding', {'name': 'kylePiSend'})
        self.call('Page.addScriptToEvaluateOnNewDocument', {'source': BRIDGE})
        self.call('Runtime.evaluate', {'expression': BRIDGE})
        # Asleep: cover this page too. Awake: clear a cover an earlier run of the helper left.
        self.cover(power.asleep)

    def cover(self, on):
        """The sleep cover, on this document and any it reloads into."""
        if on:
            if self.cover_script is None:
                r = self.call('Page.addScriptToEvaluateOnNewDocument', {'source': COVER})
                self.cover_script = r and r.get('result', {}).get('identifier')
            self.call('Runtime.evaluate', {'expression': COVER})
        else:
            if self.cover_script is not None:
                self.call('Page.removeScriptToEvaluateOnNewDocument', {'identifier': self.cover_script})
                self.cover_script = None
            self.call('Runtime.evaluate', {'expression': UNCOVER})

    def reply(self, rid, r):
        self.call('Runtime.evaluate', {'expression': f'window.__kylePiReply({json.dumps(rid)}, {json.dumps(r)})'})

    def command(self, payload, kind='screen'):
        try:
            p = json.loads(payload)
            c = json.loads(p['command'])
        except Exception:
            return
        self.run(c, kind, lambda r: self.reply(p['id'], r))

    def run(self, c, kind, reply):
        """One command, from a page in the tab or from Kyle by the Pi's own connection (kind "base"). reply takes its answer."""
        name = f"{c.get('module')}.{c.get('action')}"
        if not allowed(kind, c.get('module'), c.get('action')):
            # The Wi-Fi page joins networks; the settings page changes this screen's and its modules' settings. Each
            # goes back to the screen. Nothing else is theirs to ask.
            log('Refused', name, 'from the', kind, 'page' if kind != 'base' else 'connection')
            reply({'status': 'failed', 'code': 'not_allowed', 'error': f'The {kind} page can\'t ask for {name}.' if kind != 'base'
                   else f'This Pi has no {name}.'})
            return
        if name == 'live.look' and (c.get('args') or {}).get('source') == 'camera':
            reply(self.camera_look(c['id']))
        elif name == 'live.look':
            reply(self.look(c['id']))
        elif name in ('live.publish', 'live.unpublish', 'live.extend'):
            # Live routes (0.10): this Pi sends its camera or a stream; {status, value} or {status, error, code}.
            try:
                reply({'status': 'done', 'value': publisher.run(c.get('action'), c.get('args') or {})})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif c.get('module') == 'status':
            # The status view (0.18): status.view from the owner's AI; status.dismiss from a tap on the view itself.
            a = c.get('args') or {}
            try:
                if c.get('action') == 'view':
                    v = status_view.set_mode(a.get('module'), a.get('mode'), a.get('app'))
                elif c.get('action') == 'dismiss':
                    v = status_view.dismiss(a.get('module'), a.get('job'))
                    modules.dismissed(a.get('module'), a.get('job'))
                else:
                    raise AppError('unknown', f'There\'s no {name}.')
                reply({'status': 'done', 'result': v})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
        elif name == 'display.rotate':
            try:
                reply({'status': 'done', 'result': rotate.set((c.get('args') or {}).get('degrees'))})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
        elif name == 'sense.mic':
            try:
                reply({'status': 'done', 'result': shared_mic.tool(c.get('args') or {})})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
        elif c.get('module') == 'shared' or (kind == 'base' and c.get('module') == 'settings'):
            # The registry's items, for the owner's AI (0.25); and the settings on this device's page on the Kyle website.
            try:
                run = modules.shared if c['module'] == 'shared' else settings.remote
                reply({'status': 'done', 'result': run(c.get('action'), c.get('args') or {})})
            except (AppError, device_module.ToolError) as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', type(e).__name__)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif c.get('module') == 'modules':
            a = c.get('args') or {}
            try:
                if c.get('action') not in ('add', 'remove'):
                    raise AppError('unknown', f'There\'s no {name}.')
                reply({'status': 'done', 'result': root(f'modules.{c["action"]}', {'name': a.get('name')}, timeout=90)})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
        elif modules.has(c.get('module')):
            # A device module's tool (0.17): the answer is the ack's result, which the AI gets from device_action.
            try:
                reply({'status': 'done', 'result': modules.run(c['module'], c.get('action'), c.get('args') or {},
                                                                              fetch=fetch_file, picture=lambda image: self.module_picture(c['id'], image))})
            except device_module.ToolError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif c.get('module') in FEED_MODULES:
            # The page's mic, camera and sense calls (in a live session): {status, value} or {status, error, code}.
            try:
                reply({'status': 'done', 'value': FEED_MODULES[c['module']].run(c.get('action'), c.get('args') or {})})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif name == 'chime.play':
            sound = (c.get('args') or {}).get('sound') or 'chime'
            if sound not in SOUNDS:
                reply({'status': 'failed', 'error': f'This Pi has no sound "{sound}".'})
                return
            reply({'status': 'done'})  # as the Android app: the ack, then the sound
            play(sound)
        elif name == 'screen.sleep':
            reply({'status': 'done'})
            power.sleep(self)
        elif name == 'screen.wake':
            reply({'status': 'done'})
            power.wake(self)
        elif name == 'screen.brightness':
            # The page's schedule brightness (0.14): {level: 0-100} or {level: null} for full. failed/no_ddc: the page dims with a cover.
            level = (c.get('args') or {}).get('level')
            if level is not None and (not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 100):
                reply({'status': 'failed', 'code': 'bad_args', 'error': 'level is 0-100, or null for full.'})
                return
            if power.brightness(level):
                reply({'status': 'done', 'value': {'ddc': True}})
            else:
                reply({'status': 'failed', 'code': 'no_ddc', 'error': 'This screen has no brightness control.'})
        elif name == 'clock.zone':
            r = set_zone((c.get('args') or {}).get('zone'))
            reply(r)
            if r.get('changed'):
                threading.Thread(target=self.zone_check, args=(r['zone'],), daemon=True).start()
        elif c.get('module') == 'app':
            # The page's app host (SPEC §4): the answer is {status, value} or {status, error, code}.
            try:
                reply({'status': 'done', 'value': apps.run(c.get('action'), c.get('args') or {})})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log('app.' + str(c.get('action')), 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif name == 'client.update':
            # kyle-update (root) restarts this service and the kiosk; device modules are their own services and keep
            # running (a print goes on). It logs to the journal.
            try:
                root('update.start', timeout=30)
                log('client.update: kyle-update started')
                reply({'status': 'done'})
            except AppError as e:
                reply({'status': 'failed', 'error': str(e)})
        elif c.get('module') == 'wifi':
            # Wi-Fi (0.13): the menu's Settings › Wi-Fi, and the page the Pi shows when it can't reach Kyle. Local only:
            # Kyle never sees a network or a password. open and done move this tab between the screen and the Wi-Fi page.
            act = c.get('action')
            try:
                if act == 'open':
                    reply({'status': 'done'})
                    self.go(wifi_page_url(rotate=(c.get('args') or {}).get('view') == 'rotate'))
                elif act in ('turn', 'keep', 'back'):
                    reply({'status': 'done', 'value': rotate.run(act)})
                elif act == 'done':
                    reply({'status': 'done'})
                    self.go(settings_page_url() if (c.get('args') or {}).get('to') == 'settings' else SCREEN_URL)
                else:
                    reply({'status': 'done', 'value': wifi.run(act, c.get('args') or {})})
            except AppError as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif c.get('module') == 'settings':
            # Settings (0.23): the Pi's own page for this screen and its modules. Local, like Wi-Fi: it works offline.
            act, a = c.get('action'), c.get('args') or {}
            try:
                if act == 'open':
                    reply({'status': 'done'})
                    self.go(settings_page_url())
                elif act == 'done':
                    reply({'status': 'done'})
                    self.go(SCREEN_URL)
                elif act == 'wifi':
                    reply({'status': 'done'})
                    self.go(wifi_page_url(rotate=a.get('view') == 'rotate', back=True))
                else:
                    reply({'status': 'done', 'value': settings.run(act, a)})
            except (AppError, device_module.ToolError) as e:
                reply({'status': 'failed', 'code': e.code, 'error': str(e)})
            except Exception as e:
                log(name, 'failed:', e)
                reply({'status': 'failed', 'code': 'failed', 'error': 'It failed on the Pi.'})
        elif name in ('client.restart', 'client.reset'):
            # Restart and reset (0.12.2): from the screen's menu (⋯ › Settings) or the owner's AI. The ack first, then
            # a moment for it to reach Kyle, then the reboot. A reset forgets this screen first: Kyle has already
            # unpaired it, and the Pi comes back with a new code.
            reply({'status': 'done'})
            threading.Thread(target=restart_pi, args=(name == 'client.reset',), daemon=True).start()
        else:
            reply({'status': 'failed', 'error': f'This Pi has no {name}.'})

    def go(self, url):
        """Move the tab between the screen and the Wi-Fi page with no history: a Back key mustn't land on a stale page."""
        self.call('Page.navigate', {'url': url})
        time.sleep(1)
        self.call('Page.resetNavigationHistory')

    def zone_check(self, zone):
        # Chromium follows /etc/localtime as it changes; where it doesn't, a restart picks the zone up.
        time.sleep(3)
        r = self.call('Runtime.evaluate', {'expression': 'Intl.DateTimeFormat().resolvedOptions().timeZone', 'returnByValue': True})
        seen = r and r.get('result', {}).get('result', {}).get('value')
        if seen and seen != zone:
            restart_kiosk(f'the page still tells time in {seen}, not {zone}')

    def look(self, command_id):
        shot = self.call('Page.captureScreenshot', {'format': 'jpeg', 'quality': 80}, timeout=15)
        data = shot and shot.get('result', {}).get('data')
        if not data:
            return {'status': 'failed', 'error': "The Pi couldn't take the screenshot."}
        return self.upload(command_id, data, 'live.look: screenshot')

    def camera_look(self, command_id):
        """live.look source "camera": a still from the camera (wherever it points), only while the camera is on in a session."""
        try:
            jpeg = camera.still()
        except AppError as e:
            return {'status': 'failed', 'error': str(e)}
        return self.upload(command_id, base64.b64encode(jpeg).decode(), 'live.look: camera still')

    def module_picture(self, command_id, data):
        """A device module's picture for the AI that called its tool (0.27): None once Kyle has it, else why not."""
        r = self.upload(command_id, data, 'module picture')
        return None if r['status'] == 'done' else r['error']

    def upload(self, command_id, data, what):
        secret = screen_cookie(self) or current_cookie()   # with no page, the Pi's own copy
        if not secret:
            return {'status': 'failed', 'error': "The Pi doesn't have this screen's cookie."}
        req = urllib.request.Request(SERVER + '/screen/capture', method='POST',
                                     data=json.dumps({'v': 1, 'command': command_id, 'image': data}).encode(),
                                     headers={'Content-Type': 'application/json', 'Cookie': f'{COOKIE}={secret}'})
        try:
            with OPENER.open(req, timeout=20) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        except Exception as e:
            return {'status': 'failed', 'error': f'Sending the picture failed: {e}'}
        log(what, len(data) * 3 // 4 // 1024, 'KB, HTTP', status)
        return {'status': 'done'} if status == 200 else {'status': 'failed', 'error': f'Sending the picture failed: HTTP {status}.'}


# ---- screen apps, layer 2 (apps/SPEC.md): the Player's native half for the /screen page's
# app host. The page asks over KyleNative (module "app"); the app's own frame can't reach KyleNative at all.
#
# - source: the local proxy (SPEC §5). Keys come from Kyle (/screen/keys, by the screen's cookie) into a
#   file only root reads. The proxy uses the key's pinned hosts and auth, never the app's; it caches GETs on
#   disk (an old answer is served when the network is down), rate-limits per app and source, follows no
#   redirects and never logs a key.
# - store: per-app JSON on disk, with the manifest's quota.
# - tts: Piper when its voice is installed, else espeak-ng, played on the monitor's HDMI port.
# - input: an HDMI-CEC remote (the TV's own), read from the kernel's CEC input device and typed into the
#   page as keys. USB keyboards and air mice already reach Chromium.

import hashlib, re, urllib.parse, urllib.error, fcntl, glob, shutil

STATE = os.environ.get('KYLE_PI_STATE', '/var/lib/kyle-pi/screen')  # 0.15: kyle-helper's own; each device module has its own
KEYS_FILE = os.path.join(STATE, 'keys.json')
STORE_DIR = os.path.join(STATE, 'store')
CACHE_DIR = os.path.join(STATE, 'cache')
PIPER = os.environ.get('KYLE_PIPER', '/usr/local/share/kyle-pi/piper')
APP_ID = re.compile(r'^[a-z][a-z0-9-]{1,39}$')
SOURCE_NAME = re.compile(r'^[a-z][a-z0-9_-]{0,39}$')
HOST = re.compile(r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$')
MAX_BODY = 2 * 1024 * 1024
RATE_UNITS = {'second': 1, 'minute': 60, 'hour': 3600, 'day': 86400}
CACHE_FILES, CACHE_BYTES = 200, 20 * 1024 * 1024  # per app (review C10)
KEYLESS_MAX = (60, 60)  # a keyless source: at most 60 calls a minute, whatever its manifest says
KEYS_EVERY = 3600  # refresh the key file at least hourly; also when the app changes or a key is missing


class AppError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def private_write(path, data):
    """Write a file only root can read, replacing it whole."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + '.part'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def parse_rate(rate):
    m = re.match(r'^(\d{1,6})/(second|minute|hour|day)$', str(rate or '60/hour'))
    return (int(m.group(1)), RATE_UNITS[m.group(2)]) if m else (60, 3600)


class Keys:
    """The owner's keys for the app this screen runs, as Kyle gave them (pinned hosts and auth)."""

    def __init__(self, fetch):
        self.fetch = fetch  # () -> {'applet', 'keys'} from /screen/keys, or None
        self.lock = threading.Lock()
        self.data, self.at = self._load(), 0.0

    def _load(self):
        try:
            with open(KEYS_FILE) as f:
                return json.load(f)
        except Exception:
            return {'applet': None, 'keys': {}}

    def refresh(self, force=False):
        with self.lock:
            if not force and time.time() - self.at < 60:
                return False
            self.at = time.time()
            got = self.fetch()
            if got is None:
                return False  # offline or refused: keep the file we have
            self.data = {'applet': got.get('applet'), 'keys': got.get('keys') or {}, 'fetched': int(time.time())}
            private_write(KEYS_FILE, json.dumps(self.data))
            log('keys: refreshed,', len(self.data['keys']), 'source(s)')
            return True

    def get(self, name):
        k = (self.data.get('keys') or {}).get(name)
        if k is None:
            # Missing: fetch (at most once a minute), then look again either way, since a refresh
            # running at the same time (the page's app.keys when the app starts) may have just brought it.
            self.refresh()
            k = (self.data.get('keys') or {}).get(name)
        return k

    def stale(self):
        return time.time() - self.at > KEYS_EVERY


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """For a request with this screen's cookie or a source's key: urllib would send both on to wherever it's redirected."""

    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Proxy:
    """SPEC §5: check, build, cache, rate-limit, add the key, fetch, log without the key."""

    def __init__(self, keys, opener=None, clock=time.time, public=None):
        self.keys = keys
        self.public = public or (lambda host: public_host(host))
        self.open = (opener or OPENER).open
        self.clock = clock
        self.hits = {}  # (app, source): [times]
        self.lock = threading.Lock()

    def definition(self, args, app=None):
        """The source's definition: the pinned one from Kyle for a keyed source, the manifest's for one with no key.

        A key signs only the calls of the owner's apps that declare its source (Kyle's 'apps', review S1), and never
        a guest's app on a leased screen (the page marks it and gives it an id of its own)."""
        name, declared = args.get('source'), args.get('declared')
        if not isinstance(name, str) or not SOURCE_NAME.match(name):
            raise AppError('bad_args', 'source is a source name.')
        if not isinstance(declared, dict):
            raise AppError('not_declared', f'The app doesn\'t declare the source "{name}".')
        if declared.get('auth') is None:
            hosts = [h for h in declared.get('hosts') or [] if isinstance(h, str) and HOST.match(h)]
            # A keyless source's rate is the app's own say, capped here (review C10).
            n, per = parse_rate(declared.get('rate', '60/hour'))
            rate = declared.get('rate', '60/hour') if n / per <= KEYLESS_MAX[0] / KEYLESS_MAX[1] else f'{KEYLESS_MAX[0]}/minute'
            return {'hosts': hosts, 'auth': None, 'key': None, 'ttl': declared.get('ttl', 300),
                    'rate': rate, 'methods': declared.get('methods') or ['GET']}
        if args.get('guest'):
            raise AppError('unavailable', f'"{name}" needs a key, and this screen\'s keys are its owner\'s: a guest\'s app gets none.')
        k = self.keys.get(name)
        if not k or not k.get('key'):
            raise AppError('unavailable', f'There\'s no key for "{name}" on this screen yet. The owner adds it in Kyle.')
        apps = k.get('apps')
        if isinstance(apps, list) and app not in apps:  # a key from a Kyle before 19 Dec has no list: as before
            raise AppError('unavailable', f'The key for "{name}" on this screen is for another app.')
        return k

    def build(self, d, args):
        method = str(args.get('method') or 'GET').upper()
        if method not in [m.upper() for m in d.get('methods') or ['GET']]:
            raise AppError('method_not_allowed', f'{method} isn\'t allowed for this source.')
        hosts = d.get('hosts') or []
        host = args.get('host') or (hosts[0] if hosts else None)
        if host not in hosts:
            raise AppError('host_not_allowed', f'{host} isn\'t one of this source\'s hosts.')
        path = args.get('path') or '/'
        if not isinstance(path, str) or not path.startswith('/') or path.startswith('//') or any(c in path for c in '\\@#?\r\n\t ') or len(path) > 2000:
            raise AppError('bad_args', 'path is an absolute path, with the query in query.')
        q = args.get('query') or {}
        if not isinstance(q, dict) or len(q) > 50:
            raise AppError('bad_args', 'query is an object of names and values.')
        pairs = []
        for k, v in sorted(q.items()):
            if not isinstance(k, str) or not isinstance(v, (str, int, float, bool)):
                raise AppError('bad_args', 'query values are strings or numbers.')
            pairs.append((k, str(v).lower() if isinstance(v, bool) else str(v)))
        auth = d.get('auth')
        if auth and auth.get('in') == 'query' and any(k == auth.get('name') for k, _ in pairs):
            raise AppError('bad_args', f'The app can\'t set {auth.get("name")}: the proxy adds the key.')
        public = f'https://{host}{path}' + ('?' + urllib.parse.urlencode(pairs) if pairs else '')
        if urllib.parse.urlsplit(public).hostname != host:
            raise AppError('host_not_allowed', 'That path would leave the source\'s host.')
        headers = {'Accept': 'application/json, text/plain;q=0.9, */*;q=0.5', 'User-Agent': 'KylePi-proxy/1'}
        url = public
        if auth and d.get('key'):
            value = (auth.get('prefix') or '') + d['key']
            if auth.get('in') == 'header':
                headers[auth['name']] = value
            else:
                url = public + ('&' if pairs else '?') + urllib.parse.urlencode([(auth['name'], value)])
        body = None
        if method == 'POST':
            body = json.dumps(args.get('body')).encode()
            if len(body) > 256 * 1024:
                raise AppError('bad_args', 'The body is over 256 KB.')
            headers['Content-Type'] = 'application/json'
        return method, public, url, headers, body

    def limit(self, app, source, rate):
        n, per = parse_rate(rate)
        now = self.clock()
        with self.lock:
            times = [t for t in self.hits.get((app, source), []) if now - t < per]
            if len(times) >= n:
                self.hits[(app, source)] = times
                raise AppError('rate_limited', f'Over {rate} for {source}. Try again later.')
            times.append(now)
            self.hits[(app, source)] = times

    def prune(self, folder):
        """An app's cache stays under CACHE_FILES files and CACHE_BYTES, oldest out (review C10)."""
        try:
            files = [(e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(folder) if e.is_file()]
        except OSError:
            return
        files.sort(reverse=True)
        total = 0
        for i, (_, size, path) in enumerate(files):
            total += size
            if i >= CACHE_FILES or total > CACHE_BYTES:
                try:
                    os.remove(path)
                except OSError:
                    pass

    def cache_path(self, app, public):
        return os.path.join(CACHE_DIR, app, hashlib.sha256(public.encode()).hexdigest()[:32] + '.json')

    def cached(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return None

    def request(self, app, args):
        if not isinstance(app, str) or not APP_ID.match(app):
            raise AppError('bad_args', 'No app.')
        d = self.definition(args, app)
        method, public, url, headers, body = self.build(d, args)
        # Only hosts on the public internet (review C10): a name that resolves to this Pi or the LAN is refused.
        if not self.public(urllib.parse.urlsplit(public).hostname):
            raise AppError('host_not_allowed', 'That host isn\'t on the public internet.')
        cpath = self.cache_path(app, public)
        hit = self.cached(cpath) if method == 'GET' else None
        ttl = int(d.get('ttl') or 300)
        if hit and self.clock() - hit['at'] < ttl:
            return {**hit['r'], 'cached': True}
        self.limit(app, args['source'], d.get('rate'))
        try:
            with self.open(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=15) as r:
                status, ctype, raw = r.status, r.headers.get('Content-Type', ''), r.read(MAX_BODY + 1)
        except urllib.error.HTTPError as e:
            status, ctype, raw = e.code, e.headers.get('Content-Type', '') if e.headers else '', (e.read(MAX_BODY + 1) if e.fp else b'')
        except Exception as e:
            if hit:  # offline: the last answer, marked
                log('source:', app, args['source'], method, public, '-> offline, served the cache')
                return {**hit['r'], 'cached': True, 'stale': True}
            log('source:', app, args['source'], method, public, '-> failed:', type(e).__name__)
            raise AppError('failed', f'The request failed: {type(e).__name__}.')
        if len(raw) > MAX_BODY:
            raise AppError('failed', 'The answer is over 2 MB.')
        text = raw.decode('utf-8', 'replace')
        data = text
        if 'json' in ctype:
            try:
                data = json.loads(text)
            except ValueError:
                pass
        r = {'ok': 200 <= status < 300, 'status': status, 'data': data}
        if method == 'GET' and r['ok']:
            try:
                private_write(cpath, json.dumps({'at': self.clock(), 'r': r}))
                self.prune(os.path.dirname(cpath))
            except OSError:
                pass
        if status in (401, 403) and d.get('key'):
            threading.Thread(target=self.keys.refresh, daemon=True).start()  # at most once a minute
        log('source:', app, args['source'], method, public, '->', status)  # the public URL: never the key
        return {**r, 'cached': False}


class Store:
    """Per-app JSON on disk (SPEC §3 store)."""

    def __init__(self):
        self.lock = threading.Lock()

    def path(self, app):
        if not isinstance(app, str) or not APP_ID.match(app):
            raise AppError('bad_args', 'No app.')
        return os.path.join(STORE_DIR, app + '.json')

    def load(self, app):
        try:
            with open(self.path(app)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def call(self, app, method, args, quota_kb):
        with self.lock:
            data = self.load(app)
            key = args.get('key')
            if method in ('get', 'set', 'delete') and (not isinstance(key, str) or not 0 < len(key) <= 200):
                raise AppError('bad_args', 'key is a string of 1 to 200 characters.')
            if method == 'get':
                return data.get(key)
            if method == 'keys':
                return sorted(data)
            if method in ('set', 'delete', 'clear'):
                if method == 'set':
                    data[key] = args.get('value')
                elif method == 'delete':
                    data.pop(key, None)
                else:
                    data = {}
                out = json.dumps(data)
                quota = max(1, min(int(quota_kb or 256), 1024)) * 1024
                if len(out.encode()) > quota:
                    raise AppError('quota', f'Over the store\'s {quota // 1024} KB.')
                private_write(self.path(app), out)
                return None
            raise AppError('bad_args', f'store has no {method}.')


class Speech:
    """tts: Piper if its voice is installed, else espeak-ng. One at a time; stop() ends it."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()

    @staticmethod
    def engine():
        voice = next(iter(sorted(glob.glob(os.path.join(PIPER, '*.onnx')))), None)
        if voice and os.access(os.path.join(PIPER, 'piper'), os.X_OK):
            return 'piper', voice
        if shutil.which('espeak-ng'):
            return 'espeak-ng', None
        return None, None

    def stop(self):
        with self.lock:
            p, self.proc = self.proc, None
        if p and p.poll() is None:
            os.killpg(p.pid, 15)

    def speak(self, text, rate=None):
        if not isinstance(text, str) or not text.strip():
            raise AppError('bad_args', 'text is the words to say.')
        text = text.strip()[:1000]
        rate = rate if isinstance(rate, (int, float)) and 0.5 <= rate <= 2 else 1
        name, voice = self.engine()
        if not name:
            raise AppError('unavailable', 'This Pi has no voice installed.')
        self.stop()
        dev = audio_device()
        if name == 'piper':
            cmd = f'{shlex_q(os.path.join(PIPER, "piper"))} --model {shlex_q(voice)} --length_scale {1 / rate:.2f} --output_raw 2>/dev/null | aplay -q -D {shlex_q(dev)} -r 22050 -f S16_LE -t raw -c 1'
        else:
            cmd = f'espeak-ng -s {int(175 * rate)} --stdout 2>/dev/null | aplay -q -D {shlex_q(dev)}'
        p = subprocess.Popen(['/bin/sh', '-c', cmd], stdin=subprocess.PIPE, start_new_session=True)
        with self.lock:
            self.proc = p
        try:
            p.communicate(text.encode(), timeout=120)
        except subprocess.TimeoutExpired:
            self.stop()
        log('tts:', name, len(text), 'characters')


def shlex_q(s):
    import shlex
    return shlex.quote(s)


# ---- the CEC remote: the kernel's CEC input device, grabbed and typed into the page

EVIOCGRAB = 0x40044590
CEC_KEYS = {  # Linux key code: (DOM key, code, Windows key code)
    103: ('ArrowUp', 'ArrowUp', 38), 108: ('ArrowDown', 'ArrowDown', 40), 105: ('ArrowLeft', 'ArrowLeft', 37), 106: ('ArrowRight', 'ArrowRight', 39),
    352: ('Enter', 'Enter', 13), 28: ('Enter', 'Enter', 13), 353: ('Enter', 'Enter', 13),
    158: ('Escape', 'Escape', 27), 174: ('Escape', 'Escape', 27), 1: ('Escape', 'Escape', 27),
    164: ('MediaPlayPause', 'MediaPlayPause', 179), 207: ('MediaPlayPause', 'MediaPlayPause', 179), 119: ('MediaPlayPause', 'MediaPlayPause', 179),
    201: ('MediaPlayPause', 'MediaPlayPause', 179), 128: ('MediaStop', 'MediaStop', 178),
    163: ('MediaTrackNext', 'MediaTrackNext', 176), 165: ('MediaTrackPrevious', 'MediaTrackPrevious', 177),
    208: ('MediaTrackNext', 'MediaTrackNext', 176), 168: ('MediaTrackPrevious', 'MediaTrackPrevious', 177),
    398: ('ColorF0Red', '', 0), 399: ('ColorF1Green', '', 0), 400: ('ColorF2Yellow', '', 0), 401: ('ColorF3Blue', '', 0),
    **{c: (str((c - 1) % 10), f'Digit{(c - 1) % 10}', 48 + (c - 1) % 10) for c in range(2, 12)},
}


def cec_device():
    for path in sorted(glob.glob('/sys/class/input/event*/device/name')):
        try:
            with open(path) as f:
                name = f.read().strip()
        except OSError:
            continue
        if re.search(r'cec|vc4-hdmi|hdmi', name, re.I):
            return '/dev/input/' + path.split('/')[4], name
    return None, None


def touchscreen(root='/sys/class/input'):
    """Whether a touchscreen is attached: an input that points straight at what it shows (INPUT_PROP_DIRECT, bit 1) and has
    a position (ABS_X, bit 0). A mouse, a touchpad and a TV's remote don't."""
    def bits(path):
        try:
            with open(path) as f:
                return int(f.read().split()[-1], 16)  # the lowest word is last
        except (OSError, ValueError, IndexError):
            return 0
    return any(bits(d + '/properties') & 2 and bits(d + '/capabilities/abs') & 1 for d in glob.glob(root + '/input*'))


def cec_setup():
    """Tell the TV we're a playback device, so its remote's keys come to us. Best effort."""
    if not shutil.which('cec-ctl') or not glob.glob('/dev/cec*'):
        return
    for dev in sorted(glob.glob('/dev/cec*')):
        r = subprocess.run(['cec-ctl', '-d', dev, '--playback', '--osd-name', 'Kyle'], capture_output=True, text=True, timeout=20)
        log('cec:', dev, 'playback device "Kyle"' if r.returncode == 0 else 'setup failed: ' + (r.stderr.strip() or r.stdout.strip())[:120])


def cec_keys(current_page):
    """Read the CEC remote's keys and type them into the page (current_page() -> Page or None)."""
    try:
        cec_setup()
    except Exception as e:
        log('cec: setup failed:', e)
    while True:
        dev, name = cec_device()
        if not dev:
            time.sleep(60)
            continue
        try:
            with open(dev, 'rb', buffering=0) as f:
                try:
                    fcntl.ioctl(f, EVIOCGRAB, 1)  # ours alone, so a key doesn't also reach Chromium untranslated
                except OSError:
                    pass
                log('cec: reading', name, dev)
                size = struct.calcsize('llHHi')
                while True:
                    ev = f.read(size)
                    if len(ev) < size:
                        break
                    _, _, typ, code, value = struct.unpack('llHHi', ev)
                    if typ != 1 or value not in (1, 2) or code not in CEC_KEYS:
                        continue
                    page = current_page()
                    if page and not page.dead:
                        key, kcode, vk = CEC_KEYS[code]
                        for t in ('keyDown', 'keyUp'):
                            page.call('Input.dispatchKeyEvent', {'type': t, 'key': key, 'code': kcode, 'windowsVirtualKeyCode': vk,
                                                                 'nativeVirtualKeyCode': vk, 'autoRepeat': value == 2}, timeout=2)
        except OSError as e:
            log('cec: lost the device:', e)
        time.sleep(5)


def report():
    """What this Pi's Player can do for apps (SPEC §7), for the page's Kyle-Report."""
    caps = ['user', 'chime', 'input', 'store', 'source', 'module']
    if Speech.engine()[0]:
        caps.insert(1, 'tts')
    inputs = (['touch'] if touchscreen() else []) + ['keyboard'] + (['remote'] if cec_device()[0] or glob.glob('/dev/cec*') else [])
    hw = hardware()
    return {'layer': 2, 'capabilities': caps, 'inputs': inputs, 'hardware': {'speaker': True, 'camera': hw['camera'], 'mic': hw['mic']}, 'owner': {}}


def screen_cookie(page):
    cookies = page.call('Network.getCookies', {'urls': [SERVER + '/screen']})
    return next((k['value'] for k in (cookies or {}).get('result', {}).get('cookies', []) if k['name'] == COOKIE), None)


LOGIN_FILE = os.path.join(os.environ.get('KYLE_PI_STATE', '/var/lib/kyle-pi/screen'), 'login')


class Login:
    """This Pi's cookie: who it is to Kyle. The browser has it; the helper keeps a copy in its own state (0.25), so what
    it does with Kyle goes on with no page, or no screen at all. The browser's is right whenever there is one: a Pi
    that's paired again has a new one. A reset erases both."""

    def __init__(self, path=LOGIN_FILE):
        self.path, self.lock, self.kept = path, threading.Lock(), None

    def get(self, page=None):
        page = page or apps.page
        secret = page and not page.dead and screen_cookie(page)
        with self.lock:
            if self.kept is None:
                try:
                    with open(self.path) as f:
                        self.kept = f.read().strip()
                except OSError:
                    self.kept = ''
            if secret and secret != self.kept:
                self.kept = secret
                try:
                    device_module.private_write(self.path, secret)
                except OSError as e:
                    log('login: not kept:', type(e).__name__)
            return self.kept or None


login = Login()


class Apps:
    """The page's app calls (module "app"), with the state they share."""

    def __init__(self):
        self.page = None
        self.keys = Keys(self.fetch_keys)
        self.proxy = Proxy(self.keys)
        self.store = Store()
        self.speech = Speech()

    def fetch_keys(self):
        secret = login.get(self.page)
        if not secret:
            return None
        req = urllib.request.Request(SERVER + '/screen/keys', headers={'Cookie': f'{COOKIE}={secret}', 'Cache-Control': 'no-store'})
        try:
            with OPENER.open(req, timeout=15) as r:
                return json.load(r)
        except Exception as e:
            log('keys: fetch failed:', type(e).__name__)
            return None

    def run(self, action, a):
        if action == 'report':
            return report()
        if action == 'keys':  # the page ran a new app: fetch its keys now
            self.keys.refresh(force=True)
            return None
        if self.keys.stale():
            threading.Thread(target=self.keys.refresh, daemon=True).start()
        if action == 'source':
            return self.proxy.request(a.get('app'), a)
        if action == 'store':
            return self.store.call(a.get('app'), a.get('method'), a.get('args') or {}, a.get('quota_kb'))
        if action == 'module':  # an app's `module` capability (0.23): the actions the module itself opens to the screen
            if a.get('guest'):
                raise AppError('not_allowed', 'A guest\'s app can\'t use this screen\'s devices.')
            args = a.get('args') or {}
            if not isinstance(args, dict) or any(isinstance(v, (dict, list)) for v in args.values()):
                raise AppError('bad_args', 'args is an object of plain values.')
            try:
                return modules.screen_run(a.get('module'), a.get('action'), args)
            except device_module.ToolError as e:
                raise AppError(e.code, str(e))
        if action == 'tts':
            if a.get('method') == 'stop':
                self.speech.stop()
                return None
            if a.get('method') == 'speak':
                self.speech.speak(a.get('text'), a.get('rate'))
                return None
            raise AppError('bad_args', f'tts has no {a.get("method")}.')
        raise AppError('unavailable', f'This Pi has no app.{action}.')


apps = Apps()


# ---- feeds (0.9): the screen's mic, camera and readings in a live session, the same contract as Kyle Screens on a
# Mac (Kyle Screens 0.6). The page starts them with the session over
# KyleNative (modules mic, camera, sense) and shows a button for each; the helper sends what they find to Kyle as
# live input, as the screen (its cookie). Speech becomes text on the Pi and frames are looked at on the Pi
# (kyle-pi-feeds, in its own venv): only text, levels and counts leave it, and a still when the agent asks for one.
#
# Testing without the hardware: KYLE_MIC_FILE=speech.wav and KYLE_CAMERA_FILE=photo.jpg stand in for them.

FEEDS_PY = os.environ.get('KYLE_FEEDS_PYTHON', '/usr/local/share/kyle-pi/feeds/venv/bin/python3')
FEEDS = os.environ.get('KYLE_FEEDS', '/usr/local/bin/kyle-pi-feeds')
MIC_FILE = os.environ.get('KYLE_MIC_FILE') or None
CAMERA_FILE = os.environ.get('KYLE_CAMERA_FILE') or None


class SharedMic:
    """The Pi's mic, which sense_mic.py opens and shares with the modules (0.26): its state, and what the owner chooses
    about it, for the AI (sense.mic), the Settings page and the website. The helper itself only listens in a session."""

    FRESH = 2      # s an answer stands for
    TOOL = {'name': 'sense.mic', 'about': 'Which mic this Pi listens with, for live sessions and for modules like birds: its own (plugged in), or a '
            'remote mic (a small Pi with a USB mic) on its network. With no arguments it looks for remote mics and says what is in use. Pairing takes a '
            'remote mic for this Pi alone. Change things only when your human asks.', 'ttl': 40,
            'args': {'use': {'type': 'string', 'enum': ['pi', 'remote'], 'description': 'pi: the mic plugged into it. remote: the remote mic it is paired with.'},
                     'pair': {'type': 'string', 'description': 'Pair with this remote mic: its id, as this action lists it.', 'maxLength': 64},
                     'unpair': {'type': 'boolean', 'description': 'true: let the remote mic go, so another device can pair with it.'},
                     'live_listening': {'type': 'boolean', 'description': 'Whether you may hear, as text, what people near the remote mic say, in a live session. They can\'t '
                                        'see this screen, so it is off until your human turns it on or asks you to. Modules hear it either way.'}}}
    SAYS = {'connected': 'connected', 'mic_failed': 'its mic isn\'t working', 'connecting': 'connecting', 'ready': 'not in use', 'silent': 'not answering'}

    def __init__(self, path=None, call=None):
        self.path = path or os.environ.get('SENSE_MIC_SOCKET', '/run/sense-mic/mic.sock')
        self.call = call or device_module.call
        self.last, self.at, self.lock, self.ever = None, 0.0, threading.Lock(), None

    def ask(self, op, timeout=10, **a):
        try:
            r = self.call(self.path, {'op': op, **a}, timeout=timeout)
        except device_module.IPCError:
            raise AppError('unavailable', 'The Pi\'s mic service isn\'t answering. Try again in a moment.')
        if not r.get('ok'):
            raise AppError(r.get('code') or 'failed', r.get('error') or 'It failed on the Pi.')
        with self.lock:
            self.last, self.at = r['value'], time.monotonic()
            self.ever = r['value']
        return r['value']

    def status(self):
        """The last answer, or a new one; None when nobody answers."""
        with self.lock:
            if self.last and time.monotonic() - self.at < self.FRESH:
                return self.last
        try:
            return self.ask('status', timeout=3)
        except AppError:
            with self.lock:
                self.last = None
            return None

    def known(self):
        """The same, or what it last said: a restart of the mic's service isn't news for Kyle."""
        return self.status() or self.ever

    def usable(self):
        """Whether a live session may listen now."""
        return (self.known() or {}).get('live_ok') is True

    # -- the settings, the same on the Pi's page and the website

    def settings(self, v=None):
        v = v or self.known()
        if not v or not (v['plugged_in'] or v['remote'] or v['remotes']):
            return []
        r = v['remote']
        return [{'type': 'choice', 'key': 'mic', 'label': 'Mic', 'about': 'One at a time, for everything that listens.', 'choices': [{'value': 'pi', 'label': 'This Pi'}, {'value': 'remote', 'label': 'Remote'}]},
                {'type': 'info', 'key': 'remote', 'label': 'Remote'}] + ([
                {'type': 'switch', 'key': 'live', 'label': 'Live listening', 'about': 'Lets your AI hear what people near the remote mic say, during a live session.'},
                {'type': 'button', 'action': 'unpair', 'label': 'Unpair the remote', 'about': 'Another device can pair with it then.'}] if r else [])

    def values(self, v=None):
        v = v or self.ask('status', timeout=3)
        r = v['remote']
        return {'mic': v['use'] if v['there'] else '', 'remote': f'{r["name"]}, {self.SAYS[r["state"]]}' if r else 'None paired', **({'live': v['live']} if r else {})}

    def choose(self, key, value):
        """One of the settings. On a Pi with no remote, "Remote" pairs the free one it finds, when there's just one."""
        if key == 'live':
            return self.values(self.ask('set', live=value))
        if value == 'remote' and not self.ask('status')['remote']:
            found = self.ask('scan', wait=True, timeout=40)['remotes']
            free = [x for x in found if x['state'] == 'free']
            if len(free) > 1:
                raise AppError('failed', 'Several remote mics answered. Ask your AI to pick one.')
            if not free:
                raise AppError('failed', 'The remote mic found is paired with another device.' if found else
                               'No remote mic found. It has to be on, and on the same network as this Pi.')
            return self.values(self.ask('pair', id=free[0]['id'], timeout=40))
        return self.values(self.ask('set', use=value))

    def unpair(self):
        v = self.ask('unpair', timeout=30)
        return {**self.values(v), **({'note': v['note']} if v.get('note') else {})}

    def seen(self):
        """The remote mics this Pi hears, for Kyle: its own, then the others."""
        v = self.known()
        if not v:
            return []
        r = v['remote']
        return ([{'id': r['id'], 'name': r['name'], 'state': 'yours', 'answers': r['state'] != 'silent'}] if r else []) + \
            [{k: x[k] for k in ('id', 'name', 'state')} for x in v['remotes']]

    # -- the owner's AI

    def tool(self, a):
        """sense.mic."""
        given = {k: v for k, v in a.items() if v is not None}
        if a.get('unpair') is False:
            del given['unpair']
        if len(given) > 1 and set(given) != {'use', 'live_listening'}:
            raise AppError('bad_args', 'pair and unpair go by themselves.')
        note = None
        if 'pair' in given:
            v = self.ask('scan', wait=True, timeout=40)
            hits = [x for x in v['remotes'] if x['id'].startswith(given['pair']) or x['name'] == given['pair']] if given['pair'] else []
            if len(hits) != 1:
                raise AppError('failed', 'Several remote mics have that name: give the id.' if hits else 'This Pi doesn\'t hear that remote mic. With no arguments, sense.mic lists the ones it hears.')
            v = self.ask('pair', id=hits[0]['id'], timeout=40)
            note = 'Paired and in use. Live listening is off for it until your human wants it.'
        elif 'unpair' in given:
            v = self.ask('unpair', timeout=30)
            note = v.get('note') or 'Unpaired.'
        elif given:
            v = self.ask('set', **{k2: given[k] for k, k2 in (('use', 'use'), ('live_listening', 'live')) if k in given})
        else:
            v = self.ask('scan', wait=True, timeout=40)
        r = v['remote']
        out = {'in_use': 'remote' if v['use'] == 'remote' else 'pi' if v['plugged_in'] else None, 'plugged_in': bool(v['plugged_in']), 'listening_now': v['listeners']}
        if v['error']:
            out['problem'] = v['error']
        if r:
            out['remote'] = {**{k: x for k, x in r.items() if k != 'id'}, 'id': r['id'][:16], 'state': self.SAYS[r['state']], 'live_listening': v['live']}
        out['nearby'] = [{'id': x['id'][:16], 'name': x['name'], 'state': 'free' if x['state'] == 'free' else 'paired with another device'} for x in v['remotes']]
        if not note and not given and not out['nearby'] and not r:
            note = 'No remote mic answered. It has to be on, on this same network, and it only joins 2.4 GHz Wi-Fi. It needs a minute or two after its first start.'
        return {**out, **({'note': note} if note else {})}


shared_mic = SharedMic()


def camera_device(sysfs='/sys/class/video4linux'):
    """The camera: KYLE_CAMERA_DEVICE, else the first USB video node that captures (index 0; a UVC webcam's second
    node is metadata). The Pi's own codec nodes (/dev/video10 and up) aren't on USB, so they're never picked."""
    if os.environ.get('KYLE_CAMERA_DEVICE'):
        return os.environ['KYLE_CAMERA_DEVICE']
    for node in sorted(glob.glob(os.path.join(sysfs, 'video[0-9]*')), key=lambda p: int(re.sub(r'\D', '', os.path.basename(p)))):
        try:
            real = os.path.realpath(node)
            with open(os.path.join(node, 'index')) as f:
                index = f.read().strip()
        except OSError:
            continue
        if '/usb' in real and index == '0':
            return '/dev/' + os.path.basename(node)
    return None


def hardware():
    """What this Pi has now, for the report and the user agent (kyle-kiosk asks with --hardware)."""
    return {'mic': bool(MIC_FILE) or shared_mic.usable(), 'camera': bool(CAMERA_FILE or camera_device())}


def feeds_installed():
    return os.access(FEEDS_PY, os.X_OK) and os.path.exists(FEEDS)


def post_input(input, timeout=15):
    """Live input to Kyle as this screen. (taken, the session is over)."""
    body = {'v': 1, 'type': 'live', 'name': 'input', 'input': input}
    for attempt in range(3):
        status, o = as_screen('/screen/action', body, timeout)
        if 200 <= status < 300:
            return True, (o or {}).get('session') is False
        if status == 429:
            time.sleep(2)
        elif status:
            log('feeds: input refused, HTTP', status)
            return False, False
        elif not (apps.page and not apps.page.dead):
            return False, False
        else:
            time.sleep(1 + attempt)
    return False, False


def page_eval(expr):
    """Tell the page something (window.__kyleMic and friends). Quietly nothing when there's no page."""
    page = apps.page
    if page and not page.dead:
        page.ws.send({'id': 0, 'method': 'Runtime.evaluate', 'params': {'expression': expr}})


class Sidecar:
    """One kyle-pi-feeds process: its JSON lines to on_msg, its end (not one we asked for) to on_exit."""

    def __init__(self, args, on_msg, on_exit):
        self.on_msg, self.on_exit, self.stopping = on_msg, on_exit, False
        self.p = subprocess.Popen([FEEDS_PY, FEEDS] + args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        last_error = None
        for line in self.p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if 'error' in m:
                last_error = m
            try:
                self.on_msg(m)
            except Exception as e:
                log('feeds:', e)
        self.p.wait()
        tail = self.p.stderr.read()[-300:].strip()
        for f in (self.p.stdout, self.p.stderr, self.p.stdin):
            try:
                f.close()
            except Exception:
                pass
        if not self.stopping:
            self.on_exit(last_error or {'error': f'It stopped ({tail or self.p.returncode}).', 'state': 'unavailable'})

    def send(self, line):
        try:
            self.p.stdin.write(line + '\n')
            self.p.stdin.flush()
        except Exception:
            pass

    def stop(self):
        self.stopping = True
        try:
            self.p.terminate()
            self.p.wait(3)
        except subprocess.TimeoutExpired:
            self.p.kill()
        except Exception:
            pass


class Mic:
    """Module mic: start {session}, stop, mute, unmute, status. Each answers {state, error?}. Muting stops the
    mic itself (the process ends), as on the Mac. Lines go up with their session, so listening for another
    screen's session (live.listen) works the same."""

    def __init__(self):
        self.state, self.error, self.session = 'off', None, None
        self.proc, self.gen, self.waiting = None, 0, False
        self.lock = threading.RLock()
        self.level, self.last_heard, self.started = 0.0, None, 0.0
        self.levels = []  # for sense: the levels since its last reading
        self.sending = threading.Lock()

    def status(self):
        return {'state': self.state, **({'error': self.error} if self.error else {})}

    def run(self, action, a):
        if action == 'start':
            if not isinstance(a.get('session'), str) or not a['session']:
                raise AppError('bad_args', 'mic.start needs the session.')
            self.start(a['session'])
        elif action == 'stop':
            self.stop()
        elif action == 'mute':
            self.mute()
        elif action == 'unmute':
            self.unmute()
        elif action != 'status':
            raise AppError('unavailable', f'This Pi has no mic.{action}.')
        return self.status()

    def start(self, session):
        with self.lock:
            if self.session == session and self.state in ('listening', 'muted'):
                return
            self.close()
            self.session = session
            self.open()

    def stop(self):
        with self.lock:
            if self.session is None and self.state == 'off':
                return
            self.session = None
            self.close()
            self.set('off')

    def mute(self):
        with self.lock:
            if self.session and self.state == 'listening':
                self.close()
                self.set('muted')
                log('mic: muted on the screen')

    def unmute(self):
        with self.lock:
            if self.session and self.state in ('muted', 'unavailable'):
                self.open()

    def open(self):
        self.gen += 1
        g = self.gen
        if not feeds_installed():
            return self.fail('The speech engine isn\'t installed on this Pi yet.')
        if not MIC_FILE and not shared_mic.usable():
            return self.gone()
        args = ['mic', '--file', MIC_FILE] if MIC_FILE else ['mic', '--socket', shared_mic.path]
        self.error = None
        self.proc = Sidecar(args, lambda m: self.msg(m, g), lambda m: self.ended(m, g))
        # It's listening once the model has loaded ({"ready"}); a second or two on a Pi 4.
        deadline = time.time() + 30
        while self.gen == g and self.proc and self.state not in ('listening', 'unavailable') and time.time() < deadline:
            self.lock.release()
            time.sleep(0.1)
            self.lock.acquire()
        if self.gen == g and self.proc and self.state not in ('listening', 'unavailable'):
            self.fail('The speech engine didn\'t start in 30 s.')

    def close(self):
        self.gen += 1
        self.waiting = False
        if self.proc:
            self.proc.stop()
            self.proc = None
        self.level = 0.0
        page_eval('window.__kyleMicLevel && window.__kyleMicLevel(0)')

    def gone(self):
        """No mic to listen with, or live listening is off for the remote one. The session is kept: watch() listens once there is."""
        self.close()
        # The page has no button for "none", and says nothing to the agent. One that was listening goes off.
        self.set('none' if self.state in ('off', 'none') else 'off')
        self.waiting = True

    def watch(self, every=5.0):
        while True:
            time.sleep(every)
            self.look()

    def look(self):
        if self.waiting and self.session and shared_mic.usable():
            with self.lock:
                if self.waiting and self.session:
                    self.open()

    def fail(self, message, state='unavailable'):
        self.close()
        self.error = message
        log('mic:', message)
        self.set(state, force=True)

    def set(self, state, force=False):
        if state not in ('denied', 'unavailable'):
            self.error = None
        if state == self.state and not force:
            return
        self.state = state
        # Changes the mic makes by itself reach the page here; the page tells the agent.
        page_eval(f'window.__kyleMic && window.__kyleMic({json.dumps(self.status())})')

    def msg(self, m, g):
        if g != self.gen:
            return
        if 'level' in m:
            self.level = float(m['level'])
            self.levels.append(self.level)
            del self.levels[:-200]
            page_eval(f'window.__kyleMicLevel && window.__kyleMicLevel({self.level})')
        elif 'ready' in m:
            self.started = time.time()
            with self.lock:
                if g == self.gen:
                    self.set('listening')
            log('mic: listening with', m['ready'], f'(from {os.path.basename(MIC_FILE)})' if MIC_FILE else '')
        elif 'line' in m:
            self.heard(m)
        elif m.get('done'):
            log('mic: the test file ended')
        elif isinstance(m.get('log'), str):
            log(m['log'][:200])

    def ended(self, m, g):
        with self.lock:
            if g == self.gen and self.session:
                if not MIC_FILE and not shared_mic.usable():   # unplugged, or Live listening was switched off
                    log('mic:', m.get('error'))
                    return self.gone()
                self.fail(m.get('error') or 'The mic stopped.')

    def heard(self, m):
        s = self.session
        if not s:
            return
        self.last_heard = time.time()
        text = str(m['line'])[:2000]
        # A line of the transcript stream (0.16, section 15), in order by seq.
        self.seq = getattr(self, 'seq', 0) + 1
        input = {'kind': 'stream', 'v': 1, 'id': os.urandom(12).hex(), 'stream': 'transcript', 't': iso_time(time.time()), 'seq': self.seq,
                 'session': s, 'data': {'text': text, 'who': 'room', 'lang': 'en-US',
                                        'start_ms': int((self.started + float(m.get('start', 0))) * 1000),
                                        'end_ms': int((self.started + float(m.get('end', 0))) * 1000)}}

        def send():
            with self.sending:  # in order
                ok, over = post_input(input)
            if not ok:
                log('mic: a line wasn\'t sent')
            elif over and self.session == s:
                log('mic: the session ended; stopped listening')
                self.stop()
        threading.Thread(target=send, daemon=True).start()


class Camera:
    """Module camera: start {session}, stop, mute (the person turned it off: the camera closes, its light goes out),
    unmute, status. Each answers {state, error?}: on, off, denied or unavailable. Stills only in a session, for
    live.look source "camera"; screen.look never uses it."""

    def __init__(self):
        self.state, self.error, self.session = 'stopped', None, None
        self.proc, self.gen, self.room = None, 0, None
        self.lock = threading.RLock()
        self.still_cv = threading.Condition()
        self.still_reply = None

    def status(self):
        s = 'off' if self.state == 'stopped' else self.state
        return {'state': s, **({'error': self.error} if self.error else {})}

    def run(self, action, a):
        if action == 'start':
            if not isinstance(a.get('session'), str) or not a['session']:
                raise AppError('bad_args', 'camera.start needs the session.')
            self.start(a['session'])
        elif action == 'stop':
            self.stop()
        elif action == 'mute':
            self.mute()
        elif action == 'unmute':
            self.unmute()
        elif action != 'status':
            raise AppError('unavailable', f'This Pi has no camera.{action}.')
        return self.status()

    def start(self, session):
        with self.lock:
            if self.session == session and self.state in ('on', 'off'):
                return
            self.close()
            self.session, self.room = session, None
            self.open()

    def stop(self):
        with self.lock:
            if self.session is None and self.state == 'stopped':
                return
            self.session, self.room = None, None
            self.close()
            self.set('stopped')

    def mute(self):
        with self.lock:
            if self.session and self.state == 'on':
                self.close()
                self.room = None
                self.set('off')
                log('camera: turned off on the screen')

    def unmute(self):
        with self.lock:
            if self.session and self.state in ('off', 'unavailable'):
                self.open()

    def open(self):
        self.gen += 1
        g = self.gen
        device = None if CAMERA_FILE else camera_device()
        if not CAMERA_FILE and not device:
            # No camera is no one's fault: the page shows nothing for "unavailable".
            return self.fail('This Pi has no camera.', quiet=True)
        if not feeds_installed():
            return self.fail('The camera feed isn\'t installed on this Pi yet.')
        args = ['camera', '--file', CAMERA_FILE] if CAMERA_FILE else ['camera', '--device', device]
        self.error = None
        self.proc = Sidecar(args, lambda m: self.msg(m, g), lambda m: self.ended(m, g))
        deadline = time.time() + 15
        while self.gen == g and self.state not in ('on', 'unavailable') and time.time() < deadline:
            self.lock.release()
            time.sleep(0.1)
            self.lock.acquire()
        if self.gen == g and self.state not in ('on', 'unavailable'):
            self.fail('The camera didn\'t start in 15 s.')

    def close(self):
        self.gen += 1
        if self.proc:
            self.proc.stop()
            self.proc = None

    def fail(self, message, quiet=False):
        self.close()
        self.error = message
        if not quiet:
            log('camera:', message)
        self.set('unavailable', force=True)

    def set(self, state, force=False):
        if state != 'unavailable':
            self.error = None
        if state == self.state and not force:
            return
        self.state = state
        page_eval(f'window.__kyleCamera && window.__kyleCamera({json.dumps(self.status())})')

    def msg(self, m, g):
        if g != self.gen:
            return
        if 'ready' in m:
            with self.lock:
                if g == self.gen:
                    self.set('on')
            log('camera: on,', m['ready'])
        elif 'room' in m:
            self.room = m['room']
        elif 'still' in m or 'still_error' in m:
            with self.still_cv:
                self.still_reply = m
                self.still_cv.notify_all()

    def ended(self, m, g):
        with self.lock:
            if g == self.gen and self.session:
                self.fail(m.get('error') or 'The camera stopped.')

    def still(self):
        """A JPEG from the camera now (bytes), or raises AppError with why not."""
        with self.lock:
            if self.state != 'on' or not self.proc:
                why = {'off': 'The camera is turned off on the screen.', 'unavailable': self.error or 'This Pi has no camera.'}
                raise AppError('unavailable', why.get(self.state, 'This screen\'s camera isn\'t on.'))
            proc = self.proc
        path = os.path.join(STATE, f'still-{os.getpid()}.jpg')
        with self.still_cv:
            self.still_reply = None
            proc.send(f'still {path}')
            self.still_cv.wait_for(lambda: self.still_reply is not None, timeout=6)
            r = self.still_reply
        if not r or 'still' not in r:
            raise AppError('failed', (r or {}).get('still_error') or 'The camera gave no picture.')
        try:
            with open(path, 'rb') as f:
                data = f.read()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        page_eval('window.__kyleCameraStill && window.__kyleCameraStill()')
        log('camera: took a still for the agent,', len(data) // 1024, 'KB')
        return data


class Machine:
    """The Pi's own state, from /proc and /sys: heat (a state like the Mac's, and degrees), throttling, load,
    memory, network, uptime. A Pi is always on mains power."""

    def __init__(self, root=''):
        self.root, self.last_cpu = root, None

    def _read(self, path):
        try:
            with open(self.root + path) as f:
                return f.read()
        except OSError:
            return None

    def temp_c(self):
        t = self._read('/sys/class/thermal/thermal_zone0/temp')
        return round(int(t) / 1000, 1) if t and t.strip().lstrip('-').isdigit() else None

    @staticmethod
    def thermal(c):
        # A Pi 4 slows itself at 80 °C (85 °C hard): fair from 70, serious from 80, critical from 85.
        return None if c is None else 'nominal' if c < 70 else 'fair' if c < 80 else 'serious' if c < 85 else 'critical'

    def throttled(self):
        """Undervoltage (now) and throttling (now), from the firmware; None where vcgencmd isn't there."""
        if self.root or not shutil.which('vcgencmd'):
            return None
        try:
            r = subprocess.run(['vcgencmd', 'get_throttled'], capture_output=True, text=True, timeout=3)
            v = int(r.stdout.strip().split('=')[1], 16)
            return {'undervolt': bool(v & 0x1), 'throttled': bool(v & 0x6)}
        except Exception:
            return None

    def cpu(self):
        s = self._read('/proc/stat')
        if not s:
            return None
        f = [int(x) for x in s.split('\n', 1)[0].split()[1:]]
        idle, total = f[3] + (f[4] if len(f) > 4 else 0), sum(f[:8])
        last, self.last_cpu = self.last_cpu, (idle, total)
        if not last or total <= last[1]:
            return None
        return round((1 - (idle - last[0]) / (total - last[1])) * 100)

    def memory(self):
        s = self._read('/proc/meminfo')
        if not s:
            return None
        m = {l.split(':')[0]: int(l.split()[1]) for l in s.splitlines() if len(l.split()) >= 2 and l.split()[1].isdigit()}
        if not m.get('MemTotal') or 'MemAvailable' not in m:
            return None
        return round((1 - m['MemAvailable'] / m['MemTotal']) * 100)

    def network(self):
        """(wifi|ethernet|other|none, Wi-Fi signal in dBm or None), from the default route."""
        s = self._read('/proc/net/route') or ''
        iface = next((l.split()[0] for l in s.splitlines()[1:] if len(l.split()) > 2 and l.split()[1] == '00000000'), None)
        if not iface:
            return 'none', None
        kind = 'wifi' if iface.startswith('wl') else 'ethernet' if iface.startswith(('eth', 'en')) else 'other'
        rssi = None
        if kind == 'wifi':
            for l in (self._read('/proc/net/wireless') or '').splitlines()[2:]:
                p = l.split()
                if p and p[0].rstrip(':') == iface and len(p) > 3:
                    try:
                        rssi = int(float(p[3].rstrip('.')))
                    except ValueError:
                        pass
        return kind, rssi

    def read(self):
        c = self.temp_c()
        net, rssi = self.network()
        up = self._read('/proc/uptime')
        d = {'thermal': self.thermal(c), 'temp_c': c, 'power': 'ac', 'cpu': self.cpu(), 'memory': self.memory(),
             'display_asleep': power.asleep, 'network': net, 'wifi_rssi': rssi,
             'uptime_s': int(float(up.split()[0])) if up else None}
        t = self.throttled()
        if t:
            d.update(t)
        return {k: v for k, v in d.items() if v is not None}


class Sense:
    """Module sense: start {session}, stop, status, now. Readings of the room (from the mic's levels and the camera's
    counts) and the Pi, as live input kind "sense": it looks every second, works out a reading every 5 s, and sends
    one when something that matters changed and at least every 60 s, as the Mac does."""

    def __init__(self, mic, camera, machine=None):
        self.mic, self.camera, self.machine = mic, camera, machine or Machine()
        self.session, self.gen = None, 0

    def run(self, action, a):
        if action == 'start':
            if not isinstance(a.get('session'), str) or not a['session']:
                raise AppError('bad_args', 'sense.start needs the session.')
            self.start(a['session'])
        elif action == 'stop':
            self.stop()
        elif action == 'now':
            return self.reading()
        elif action != 'status':
            raise AppError('unavailable', f'This Pi has no sense.{action}.')
        return {'on': self.session is not None}

    def start(self, session):
        if self.session == session:
            return
        self.gen += 1
        self.session = session
        threading.Thread(target=self.watch, args=(session, self.gen), daemon=True).start()
        # The streams an agent can route live (0.10): declared to Kyle once a run, with the session's first reading.
        declare_streams()
        log('sense: on')

    def stop(self):
        if self.session:
            log('sense: off')
        self.gen += 1
        self.session = None

    def reading(self, levels=None):
        mic, cam = self.mic, self.camera
        room = {'mic': mic.state, 'camera': cam.status()['state']}
        if mic.state == 'listening':
            ls = levels if levels else [mic.level]
            avg = sum(ls) / len(ls)
            room['sound_dbfs'] = int(round(avg * 40 - 60))  # the level maps -60..-20 dBFS to 0..1: back to dBFS
            loud = sum(1 for v in ls if v >= 0.6) / len(ls)
            room['talking'] = bool(mic.last_heard and time.time() - mic.last_heard < 10) or loud >= 0.4
        if cam.state == 'on' and cam.room:
            room.update({k: cam.room[k] for k in ('people', 'faces', 'light') if k in cam.room})
        return {'kind': 'sense', 'room': room, 'device': self.machine.read()}

    @staticmethod
    def key(r):
        """What has to change for a reading to go up before the minute is out."""
        room, d = r.get('room', {}), r.get('device', {})
        band = str((room['sound_dbfs'] + 60) // 10) if 'sound_dbfs' in room else '-'
        return '|'.join(str(x) for x in (room.get('mic'), room.get('camera'), room.get('people'), room.get('talking'), band,
                                           d.get('thermal'), d.get('undervolt'), d.get('throttled'), d.get('display_asleep'), d.get('network')))

    def watch(self, session, g, every=1.0, post=None):
        post = post or post_input
        last_key, last_sent, tick = None, 0.0, 0
        self.mic.levels.clear()
        while self.gen == g:
            tick += 1
            if tick % 5 == 0:
                levels = list(self.mic.levels)
                self.mic.levels.clear()
                in_use()
                r = self.reading(levels)
                k = self.key(r)
                if k != last_key or time.time() - last_sent >= 60:
                    last_key, last_sent = k, time.time()
                    ok, over = post({**r, 'session': session})
                    if not ok:
                        log('sense: a reading wasn\'t taken')
                    elif over and self.gen == g:
                        log('sense: the session ended; stopped')
                        self.stop()
                        # The camera and mic of that session too (review C7): a page that reloaded mid-session never
                        # sends their stop, and the camera would stay open, light on, until the next session.
                        if getattr(self.camera, 'session', None) == session:
                            log('camera: the session ended; stopped')
                            self.camera.stop()
                        if getattr(self.mic, 'session', None) == session:
                            self.mic.stop()
                        return
            time.sleep(every)


# ---- publish (0.10): live routes (by way of Cloudflare). The owner's AI routes this Pi's
# camera, or one of its streams (machine: the Pi itself; room: its mic and camera readings), to another screen. Kyle sends
# live.publish with a pass; a kyle-pi-feeds publish process sends it through Cloudflare (hardware H.264 for video),
# and this tells Kyle it's up (live route published, with the media Worker's receipt). Media never passes through
# Kyle or this helper. The camera is lent to the route while it runs: the camera feed (stills, counts) pauses.

STREAM_RATE = {'machine': 0.2, 'room': 1.0}  # seconds between readings sent on a data route
STREAMS = [
    {'name': 'machine', 'about': 'This Pi: SoC temperature (temp_c) and heat state, CPU and memory use (%), Wi-Fi signal (wifi_rssi dBm), undervoltage and throttling, uptime',
     'rate_hz': 5, 'chart': ['cpu', 'temp_c', 'memory', 'wifi_rssi']},
    {'name': 'room', 'about': 'What this Pi\'s mic and camera pick up: their state, sound level (sound_dbfs), talking, people and faces the camera sees (wherever it points), light 0-1',
     'rate_hz': 1, 'chart': ['sound_dbfs', 'people', 'light']},
]


def publish_installed():
    """aiortc and PyAV in the feeds venv (install.sh, 0.10)."""
    if not feeds_installed():
        return False
    lib = os.path.join(os.path.dirname(os.path.dirname(FEEDS_PY)), 'lib')
    try:
        return any(os.path.isdir(os.path.join(lib, d, 'site-packages', 'aiortc')) for d in os.listdir(lib))
    except OSError:
        return False


def post_screen(body, timeout=15):
    """Anything to /screen/action as this screen; the JSON answer, or None."""
    status, o = as_screen('/screen/action', body, timeout)
    if 200 <= status < 300:
        return o
    log('publish: Kyle refused', body.get('type'), body.get('name'), 'HTTP', status) if status else log('publish: Kyle wasn\'t reached')
    return None

class Publisher:
    """Module live: publish {route, worker, pass, kind, stream, track?, channel?, control?, until}, unpublish {route},
    extend {route, until}. One kyle-pi-feeds publish process per route."""

    def __init__(self, camera, sense, machine=None):
        self.camera, self.sense, self.machine = camera, sense, machine or Machine()
        self.routes = {}  # route id -> {proc, args, gen}
        self.lock = threading.RLock()
        self.lent = False

    def run(self, action, a):
        rid = a.get('route')
        if not isinstance(rid, str) or not rid:
            raise AppError('bad_args', f'live.{action} needs the route.')
        if action == 'publish':
            self.publish(a)
        elif action == 'unpublish':
            self.stop(rid)
        elif action == 'extend':
            r = self.routes.get(rid)
            if r and a.get('until'):
                r['args']['until'] = a['until']
                r['proc'].send(json.dumps({'until': a['until']}))
        else:
            raise AppError('unavailable', f'This Pi has no live.{action}.')
        return {'routes': sorted(self.routes)}

    def publish(self, a):
        if not publish_installed():
            raise AppError('unavailable', 'Publishing isn\'t installed on this Pi yet (it comes with the 0.10 update).')
        kind, stream = a.get('kind'), a.get('stream')
        # The pass goes only to an https Worker on the public internet (review C23), never this Pi's LAN.
        w = urllib.parse.urlsplit(str(a.get('worker') or ''))
        if w.scheme != 'https' or not w.hostname or w.username or w.password or not public_host(w.hostname):
            raise AppError('bad_args', 'The media Worker must be an https address on the internet.')
        if kind == 'video':
            device = None if CAMERA_FILE else camera_device()
            if not device and not CAMERA_FILE:
                raise AppError('unavailable', 'This Pi has no camera.')
            args = ['--pattern'] if CAMERA_FILE else ['--device', device]
        elif kind == 'data' and stream in STREAM_RATE:
            args = []
        else:
            raise AppError('unavailable', f'This Pi has no stream "{stream}" to publish.')
        with self.lock:
            self.stop(a['route'])
            if kind == 'video':
                self.lend()
            gen = random.random()
            # The route (with its pass) on stdin, not the command line, where any local user could read it (review C17).
            proc = Sidecar(['publish', '--route', '-'] + args, lambda m: self.msg(a['route'], gen, m), lambda m: self.ended(a['route'], gen, m))
            proc.send(json.dumps(a))
            self.routes[a['route']] = {'proc': proc, 'args': a, 'gen': gen}
        if kind == 'data':
            threading.Thread(target=self.feed, args=(a['route'], gen, stream), daemon=True).start()
        log('publish:', kind, stream, 'route', a['route'][:8], 'to', a.get('to'))

    def lend(self):
        """The webcam goes to the route: the camera feed lets go of it (one process can hold a V4L2 camera)."""
        if not self.lent and self.camera.session:
            self.camera.close()
            self.camera.error = 'The camera is being sent live to another screen.'
            self.camera.set('unavailable', force=True)
        self.lent = True

    def reclaim(self):
        if self.lent and not any(r['args'].get('kind') == 'video' for r in self.routes.values()):
            self.lent = False
            if self.camera.session:
                with self.camera.lock:
                    self.camera.open()

    def stop(self, rid):
        with self.lock:
            r = self.routes.pop(rid, None)
            if r:
                r['proc'].stop()
                log('publish: stopped route', rid[:8])
                self.reclaim()

    def stop_all(self):
        for rid in list(self.routes):
            self.stop(rid)

    def feed(self, rid, gen, stream):
        """A data route's readings, from the Pi itself or the room, into the publisher."""
        while True:
            # The route taken once a turn (review C14): one replaced or ended between a check and a send ends this loop.
            with self.lock:
                r = self.routes.get(rid)
            if not r or r.get('gen') != gen:
                return
            data = self.machine.read() if stream == 'machine' else self.sense.reading()['room']
            r['proc'].send(json.dumps({'data': data}))
            time.sleep(STREAM_RATE[stream])

    def msg(self, rid, gen, m):
        r = self.routes.get(rid)
        if not r or r['gen'] != gen:
            return
        if 'published' in m:
            o = post_screen({'v': 1, 'type': 'live', 'name': 'route', 'route': rid, 'state': 'published', 'receipt': m['published']})
            log('publish: route', rid[:8], 'is up;', 'Kyle has it' if o else 'Kyle didn\'t take it')
        elif 'control' in m:
            # What the target sent back (a person driving): to the agent, as live input.
            post_input({'kind': 'event', 'name': 'control', 'data': m['control']})
        elif 'ended' in m:
            self.stop(rid)

    def ended(self, rid, gen, m):
        r = self.routes.get(rid)
        if not r or r['gen'] != gen:
            return
        with self.lock:
            self.routes.pop(rid, None)
            self.reclaim()
        log('publish: route', rid[:8], 'failed:', m.get('error'))
        post_screen({'v': 1, 'type': 'live', 'name': 'route', 'route': rid, 'state': 'failed', 'error': str(m.get('error') or 'It stopped.')[:200]})


def public_host(host):
    """True when every address the host resolves to is on the public internet (not this Pi, the LAN or link-local)."""
    import ipaddress
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a.split('%')[0]).is_global for a in addrs)


def as_screen(path, body, timeout=15, page=None):
    """POST JSON to Kyle as this screen (its cookie, from Login): (HTTP status, answer or None). Status 0 when there's
    no cookie or Kyle wasn't reached. The one way the helper talks to Kyle as the screen (review C21)."""
    secret = login.get(page)
    if not secret:
        return 0, None
    req = urllib.request.Request(SERVER + path, method='POST', data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json', 'Cookie': f'{COOKIE}={secret}'})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else None
            except ValueError:
                return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def fetch_file(h, page=None):
    """A file Kyle sent this Pi for a device tool (protocol section 17): GET its link as this screen (its cookie), only
    from this Pi's own Kyle, up to its stated size, checked against its sha256. An fd open on the bytes (an unnamed
    temp file), for the module; raises device_module.ToolError."""
    import hashlib, tempfile
    url = h.get('url') or ''
    if not url.startswith(SERVER + '/screen/file/'):
        raise device_module.ToolError('bad_args', 'That file link isn\'t from this screen\'s Kyle.')
    secret = login.get(page)
    if not secret:
        raise device_module.ToolError('unavailable', 'The Pi doesn\'t have this screen\'s cookie.')
    want, digest, got = h['bytes'], hashlib.sha256(), 0
    f = tempfile.TemporaryFile()
    try:
        req = urllib.request.Request(url, headers={'Cookie': f'{COOKIE}={secret}'})
        with OPENER.open(req, timeout=60) as r:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                got += len(chunk)
                if got > want:
                    raise device_module.ToolError('failed', 'The file from Kyle is bigger than it said.')
                digest.update(chunk)
                f.write(chunk)
        if got != want or digest.hexdigest() != h['sha256']:
            raise device_module.ToolError('failed', 'The file from Kyle didn\'t arrive whole (size or checksum).')
        f.flush()
        return os.dup(f.fileno())
    except urllib.error.HTTPError as e:
        raise device_module.ToolError('failed', f'Kyle refused the file ({e.code}): it may have expired; send it again.')
    except (OSError, ValueError) as e:
        raise device_module.ToolError('failed', f'Getting the file from Kyle failed: {type(e).__name__}.')
    finally:
        f.close()


def post_action(body, timeout=15):
    """A screen action (/screen/action, as this screen). (HTTP status, answer); status 0 when Kyle wasn't reached."""
    return as_screen('/screen/action', body, timeout)

class Notices:
    """Inbox notices from device modules (a print finished or failed): an event with a notice, sent once (its id), kept
    on disk and tried again every minute until Kyle has it, so one that happens while the Pi is offline still arrives."""

    def __init__(self, path, post=None):
        self.path, self.post = path, post or post_action
        self.lock = threading.Lock()
        self.flushing = threading.Lock()  # one flush at a time; add() never waits on the network (review C20)
        try:
            with open(path) as f:
                self.queue = json.load(f)
        except (OSError, ValueError):
            self.queue = []

    def save(self):
        private_write(self.path, json.dumps(self.queue))

    def add(self, nid, event, notice):
        with self.lock:
            if any(q['id'] == nid for q in self.queue):
                return
            self.queue.append({'id': nid, 'event': event, 'notice': {**notice, 'id': nid}})
            self.save()
        threading.Thread(target=self.flush, daemon=True).start()

    def flush(self):
        if not self.flushing.acquire(blocking=False):
            return  # one is running: it takes what was added, or the next minute's does
        try:
            while True:
                with self.lock:
                    q = self.queue[0] if self.queue else None
                if q is None:
                    return
                # Posted outside the lock: add() doesn't wait on the network.
                status, _ = self.post({'v': 1, 'type': 'action', 'name': 'event', 'args': {'name': q['event'], 'notice': q['notice']}})
                if 200 <= status < 300 or (400 <= status < 500 and status != 429):
                    # Sent (or Kyle will never take it: logged, not tried forever).
                    log('notice:', q['event'], 'sent' if status < 300 else f'refused, HTTP {status}')
                    with self.lock:
                        if q in self.queue:
                            self.queue.remove(q)
                        self.save()
                else:
                    return  # offline or busy: the rest wait, in order
        finally:
            self.flushing.release()

    def run(self, every=60):
        while True:
            time.sleep(every)
            if self.queue:
                self.flush()


def iso_time(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + f'.{int(t * 1000) % 1000:03d}Z'


# Device abilities with Kyle's contract (Kyle device protocol, section 15): declared by name alone, and Kyle's
# description, args and wait apply. 0.16: the Pi declares them instead of the chime and screen user-agent tokens.
CHIME = {'name': 'chime.play'}
SCREEN_POWER = [{'name': 'screen.wake'}, {'name': 'screen.sleep'}]


PROTOCOL = '1.9'  # the device protocol this Pi speaks (section 9; 1.9: why a module isn't running; 1.8: a module's picture with its answer; 1.7: its mic comes and goes in the modules message, with the remote mics it hears)


SERIAL_FILES = ('/proc/device-tree/serial-number', '/sys/firmware/devicetree/base/serial-number')


def hardware_id(files=SERIAL_FILES):
    """Which Pi this is, for Kyle: a hash of the board's serial number, which stays when the card is erased. So a Pi that
    is set up again comes back as the device it was in its owner's Kyle. None when the board has no serial."""
    import hashlib
    for f in files:
        try:
            with open(f) as x:
                serial = x.read().strip('\0 \n').lower()
        except (OSError, ValueError):
            continue
        if re.fullmatch(r'[0-9a-f]{8,32}', serial) and serial.strip('0'):
            return hashlib.sha256(f'kyle-hardware:pi:{serial}'.encode()).hexdigest()
    return None


def send_hardware(hw, state, cookie=None, post=None, now=time.monotonic):
    """Tell Kyle which Pi this is, once for each cookie: a new cookie is a new screen to Kyle, until it's paired. Sent
    before pairing, while the code shows. True when there's nothing left to send."""
    secret = (cookie or login.get)()
    if not secret:
        return False
    if state.get('sent') == secret:
        return True
    if state.get('refused') == secret and now() < state['again']:
        return False
    status, _ = (post or post_action)({'v': 1, 'type': 'hardware', 'id': hw})
    if status == 200:
        state['sent'] = secret
        log('hardware: Kyle knows which Pi this is')
    # Refused: asked again in a minute, but a new cookie at once. A card that was paired before starts with its old
    # cookie, and the code for the new one can be typed within seconds: Kyle must know which Pi it is by then.
    if status not in (0, 200):
        state.update(refused=secret, again=now() + 60)
    return status == 200


def watch_hardware_id(every=2.0):
    hw, state = hardware_id(), {}
    if not hw:
        log('hardware: this board has no serial number; set up again, it will be a new device')
        return
    while True:
        try:
            send_hardware(hw, state)
        except Exception as e:
            log('hardware:', type(e).__name__)
        time.sleep(every)


def current_cookie():
    """This Pi's cookie now, or None. A new one is a new screen to Kyle (paired again), which knows nothing it was told
    under the last."""
    return login.get()


def has_screen(drm='/sys/class/drm', since=time.monotonic()):
    """False when nothing is plugged in to show a picture and the browser has had no page for 2 minutes since the start. A
    screen that's only switched off can look unplugged, so a page that answers settles it."""
    if apps.page and not apps.page.dead:
        has_screen.seen = time.monotonic()
        return True
    if time.monotonic() - max(since, getattr(has_screen, 'seen', 0)) < 120:
        return True
    states = []
    for f in glob.glob(os.path.join(drm, 'card*-*', 'status')):
        try:
            with open(f) as x:
                states.append(x.read().strip())
        except OSError:
            pass
    return not states or any(x != 'disconnected' for x in states)


def screen_settings():
    """The screen's own settings, for its page on the Kyle website: the ones the Pi's Settings page has. Wi-Fi isn't one:
    a mistake from far away would cut the Pi off."""
    now = time.monotonic()
    if panel():
        has = True
    else:  # asking a monitor is slow (DDC/CI): once, and again every 10 minutes while it says no
        asked, has = getattr(screen_settings, 'ddc', (None, False))
        if not has and (asked is None or now - asked > 600):
            has = os.path.exists(BRIGHTNESS_FILE) or get_level() is not None
            screen_settings.ddc = (now, has)
    return ([{'type': 'number', 'key': 'brightness', 'label': 'Brightness', 'min': 1, 'max': 100, 'step': 1, 'unit': '%'}] if has else []) + \
        [{'type': 'choice', 'key': 'rotation', 'label': 'Rotation', 'about': 'Clockwise from how the screen is built.',
          'choices': [{'value': d, 'label': f'{d}°' if d else 'None'} for d in (0, 90, 180, 270)]}]


def modules_message():
    """Everything on this Pi, in one message (protocol 1.6): its own parts (base, screens, sense), then each device module.
    None until the modules folder has been read once: a message without them says there are none."""
    if not modules.scanned:
        return None
    entries, screen = modules.entries(modules.shared_items()), has_screen()
    own = [{'name': 'base', 'tools': MODULES_TOOLS + SHARED_TOOLS},
           {'name': 'screens', 'tools': [CHIME] + (SCREEN_POWER + [ROTATE_TOOL] + ([STATUS_TOOL] if any(m['tools'] and m['running'] for m in entries) else [])
                                                   if screen else []), 'settings': screen_settings() if screen else []},
           {'name': 'sense', 'tools': [shared_mic.TOOL], 'streams': own_streams(), 'settings': shared_mic.settings(), 'remotes': shared_mic.seen()}]
    version = pi_version()
    return {'v': 1, 'type': 'modules', 'protocol': PROTOCOL, 'client': 'kyle-pi', **({'client_version': version} if version else {}),
            'can': ['client', 'restart'], **({} if screen else {'screen': False}), 'modules': own + entries}


def tell_modules(post=None, state={}, cookie=current_cookie, message=None):
    """Tell Kyle what's on this Pi when it changes (a module came, went, or changed its tools or what it shares), and once
    for each run and each cookie, so a Pi paired again says it all again. It replaces what Kyle had. True when Kyle has it."""
    m = (message or modules_message)()
    if m is None:
        return False
    key = (cookie(), json.dumps(m, sort_keys=True))
    if state.get('sent') == key:
        return True
    a = (post or post_screen)(m)
    if not a:
        return False
    state['sent'] = key
    log('modules: Kyle has', ', '.join(x['name'] for x in m['modules']))
    for x in a.get('refused') or []:
        log('modules: Kyle refused', x.get('name'), '-', x.get('error'))
    return True


def watch_tools(every=5.0):
    began, had = time.monotonic(), False
    while True:
        try:
            ok = tell_modules()
        except Exception as e:
            log('modules:', type(e).__name__, e)
            ok = False
        had = had or ok
        # Refused or out of reach: not every 5 s for long. A Pi that just started has its network and pairing still to come.
        time.sleep(every if ok or (not had and time.monotonic() - began < 300) else 60)


# What the mic hears, as text (0.16, section 15): lines go up as items of this stream, read as "room: …".
TRANSCRIPT_STREAM = {'name': 'transcript', 'kind': 'transcript', 'about': 'What this Pi\'s mic hears, as text, transcribed on this Pi (no sound leaves it)'}


def own_streams():
    """The Pi's own streams: transcript when it has a mic, machine and room when it can publish them."""
    has_mic = feeds_installed() and hardware()['mic']
    return ([TRANSCRIPT_STREAM] if has_mic else []) + (STREAMS if publish_installed() else [])


def module_items(post=None, every=5.0):
    """The device modules' readings as stream items, in a live session (as sense readings go), every 5 s."""
    post = post or post_input
    seq = 0
    while True:
        time.sleep(every)
        s = sense.session
        if not s:
            continue
        for stream, data in modules.readings():
            seq += 1
            item = {'kind': 'stream', 'v': 1, 'id': os.urandom(12).hex(), 'stream': stream, 't': iso_time(time.time()), 'seq': seq,
                    'session': s, 'data': data}
            ok, over = post(item)
            if not ok:
                log('modules:', stream, 'reading wasn\'t taken')


mic = Mic()
camera = Camera()
sense = Sense(mic, camera)
publisher = Publisher(camera, sense)
notices = Notices(os.path.join(STATE, 'notices.json'))
modules = module_host.Host(lambda op, args: root(op, args, timeout=60), log=log, notices=notices, known=os.path.join(STATE, 'module-actions.json'),
                           save_rows=lambda module, rows: as_screen('/screen/action', {'v': 1, 'type': 'rows', 'module': module, 'rows': rows}, 30))
modules.on_unclaimed = lambda: (log('modules: new hardware; checking for our module'), root('update.start', timeout=30))


FEED_MODULES = {'mic': mic, 'camera': camera, 'sense': sense}


# ---- status view (0.18): a device module's long job (a print) over the board. The module reports a plain status card
# (device_module.clean_status); the Pi draws it with this one template (no module HTML on the kiosk). Modes per module,
# set by the owner's AI with status.view: takeover (default: over the board while the job runs), rotation (20 s every
# 3 min), off. A live session or lease outranks it (the page's #live). Finished: 10 min, then the board. Failed: until
# a tap. A tap hides it for the rest of that job.
STATUS_JS = r"""(function () {
  if (window.__kylePiStatus || window.top !== window) return;
  var el = null, data = null;
  function fmt(s) { if (s == null) return ''; s = Math.round(s); var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
    return h ? h + ' h ' + m + ' min left' : m + ' min left'; }
  function txt(tag, cls, t) { var e = document.createElement(tag); if (cls) e.className = cls; e.textContent = t == null ? '' : String(t); return e; }
  function draw() {
    var live = document.getElementById('live');
    if (!data || live) { if (el) { el.remove(); el = null; } return; }
    if (!el) {
      el = document.createElement('div'); el.id = 'kyle-pi-status';
      el.style.cssText = 'position:fixed;inset:0;z-index:2147483646;background:#0b0d10;color:#f2f2f2;display:flex;' +
        'flex-direction:column;justify-content:center;padding:6vh 7vw;box-sizing:border-box;font-family:system-ui,sans-serif;cursor:none';
      el.addEventListener('click', function () {
        var d = data; data = null; draw();
        if (d && window.KyleNative) window.KyleNative.run(JSON.stringify({ module: 'status', action: 'dismiss', args: { module: d.module, job: d.job } }));
      });
      document.documentElement.appendChild(el);
    }
    var col = data.phase === 'failed' ? '#ff6b5e' : data.phase === 'finished' ? '#5edc8a' : data.phase === 'paused' ? '#f5c451' : '#6cb6ff';
    el.textContent = '';
    var t = txt('div', '', data.title); t.style.cssText = 'font-size:4.2vh;opacity:.75;margin-bottom:1vh;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
    var st = txt('div', '', data.state || data.phase); st.style.cssText = 'font-size:9vh;font-weight:700;color:' + col + ';line-height:1.1';
    el.appendChild(t); el.appendChild(st);
    if (data.pct != null) {
      var bar = document.createElement('div'); bar.style.cssText = 'height:2.4vh;background:#22262c;border-radius:1.2vh;margin:4vh 0 1.5vh;overflow:hidden';
      var fill = document.createElement('div'); fill.style.cssText = 'height:100%;background:' + col + ';width:' + data.pct + '%'; bar.appendChild(fill);
      el.appendChild(bar);
      var row = document.createElement('div'); row.style.cssText = 'display:flex;justify-content:space-between;font-size:4.5vh';
      row.appendChild(txt('span', '', data.pct + '%')); row.appendChild(txt('span', '', fmt(data.eta_s))); el.appendChild(row);
    }
    if (data.lines && data.lines.length) {
      var g = document.createElement('div'); g.style.cssText = 'display:grid;grid-template-columns:repeat(' + Math.min(3, data.lines.length) + ',1fr);gap:3vh 4vw;margin-top:5vh';
      data.lines.forEach(function (x) { var c = document.createElement('div');
        var l = txt('div', '', x.label); l.style.cssText = 'font-size:3vh;opacity:.6';
        var v = txt('div', '', x.value); v.style.cssText = 'font-size:5.5vh;font-weight:600';
        c.appendChild(l); c.appendChild(v); g.appendChild(c); });
      el.appendChild(g);
    }
    if (data.note) { var n = txt('div', '', data.note); n.style.cssText = 'font-size:3.4vh;opacity:.8;margin-top:5vh'; el.appendChild(n); }
  }
  window.__kylePiStatus = function (d) { data = d; draw(); };
  setInterval(draw, 1000);  // a live session starting or ending
})();"""


class StatusView:
    ROTATE_EVERY, ROTATE_FOR, FINISHED_FOR = 180, 20, 600
    MODES = ('takeover', 'rotation', 'off')

    PAIRING = "document.querySelector('.pair-card')"  # Kyle's page shows a pairing code: only a card that needs the screen lit (an alarm) covers it (0.28.1)
    APP_EVERY = 300  # s: a custom view's app is looked up again (a new push changes its address)

    def __init__(self, path, statuses, now=time.time, reading=lambda name: None, find_app=None, lift=lambda level: None):
        self.lift = lift
        self.path, self.statuses, self.now, self.reading = path, statuses, now, reading
        self.find_app = find_app or self.ask_kyle
        self.dismissed, self.ended_at, self.shown, self.sent_at = set(), {}, None, 0
        self.applets = {}  # module: (applet or None, looked up at)
        try:
            with open(path) as f:
                saved = json.load(f)
            if 'modes' not in saved:  # 0.18.0 kept only the modes
                saved = {'modes': saved, 'apps': {}}
            self.modes = {k: v for k, v in saved['modes'].items() if v in self.MODES}
            self.apps = {k: v for k, v in saved.get('apps', {}).items() if isinstance(v, str)}
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            self.modes, self.apps = {}, {}

    @staticmethod
    def ask_kyle(ref):
        """The owner's app by id or name, as the screen page runs it: (applet, None) or (None, why)."""
        code, a = as_screen('/screen/action', {'v': 1, 'type': 'status_app', 'app': ref})
        if code == 200 and isinstance(a, dict) and isinstance(a.get('applet'), dict):
            return a['applet'], None
        return None, (a or {}).get('error') if isinstance(a, dict) else ('Kyle wasn\'t reached.' if not code else f'Kyle said {code}.')

    def set_mode(self, module, mode, app=None):
        if mode not in self.MODES:
            raise AppError('bad_args', 'mode is takeover, rotation or off.')
        if not isinstance(module, str) or module not in modules.names():
            raise AppError('bad_args', f'module is one of this Pi\'s device modules: {", ".join(sorted(modules.names())) or "none running"}.')
        out = {'module': module, 'mode': mode}
        if app is not None:
            if not isinstance(app, str) or len(app) > 200:
                raise AppError('bad_args', 'app is one of your pushed apps (its id or name), or "" for the Pi\'s own view.')
            if app.strip():
                applet, why = self.find_app(app.strip())
                if not applet:
                    raise AppError('bad_args', f'That app isn\'t one this screen can show: {why}')
                self.apps[module] = app.strip()
                self.applets[module] = (applet, self.now())
                out['app'] = applet.get('name') or app.strip()
                if not applet.get('runs'):
                    out['note'] = 'This screen can\'t run that app as it is; the Pi\'s own view shows instead.'
            else:
                self.apps.pop(module, None)
                self.applets.pop(module, None)
        elif module in self.apps:
            out['app'] = self.apps[module]
        self.modes[module] = mode
        device_module.private_write(self.path, json.dumps({'modes': self.modes, 'apps': self.apps}))
        return out

    def applet(self, module):
        ref = self.apps.get(module)
        if not ref:
            return None
        got = self.applets.get(module)
        if not got or self.now() - got[1] > self.APP_EVERY:
            a, _ = self.find_app(ref)
            got = self.applets[module] = (a or (got[0] if got else None), self.now())
        return got[0]

    def dismiss(self, module, job):
        self.dismissed.add((str(module), str(job)))
        return None

    def pick(self):
        """The card to show now ({module, ...status}) or None."""
        t = self.now()
        for name, st in self.statuses():
            mode = self.modes.get(name, 'takeover')
            key = (name, st.get('job') or '')
            if mode == 'off' or key in self.dismissed:
                continue
            if st['phase'] in ('finished', 'failed'):
                first = self.ended_at.setdefault(key, t)
                if st['phase'] == 'finished' and t - first > self.FINISHED_FOR:
                    continue
            if mode == 'rotation' and int(t) % self.ROTATE_EVERY >= self.ROTATE_FOR:
                continue
            return dict(st, module=name)
        return None

    def tick(self, page):
        card = self.pick()
        self.lift((card or {}).get('brightness'))
        if not page or page.dead:
            return
        app = None
        if card:
            applet = self.applet(card['module'])
            if applet:
                status = {k: v for k, v in card.items() if k != 'module'}
                app = {'module': card['module'], 'status': status, 'reading': self.reading(card['module']), 'applet': applet}
        want = (card, app and {k: app[k] for k in ('status', 'reading')}, app and app['applet'].get('base'))
        if want == self.shown and self.now() - self.sent_at < 10:
            return
        hide = 'false' if 'brightness' in (card or {}) else self.PAIRING
        # The owner's app, where the page has it (Kyle's screen page runs it); else, or if it can't, the Pi's own view.
        r = page.call('Runtime.evaluate', {'expression': f'(window.KyleStatusApp ? window.KyleStatusApp({hide} ? null : {json.dumps(app)}) : false)',
                                           'returnByValue': True}, timeout=5)
        shown = bool(app) and (r or {}).get('result', {}).get('result', {}).get('value') is True
        page.call('Runtime.evaluate', {'expression': STATUS_JS + f';window.__kylePiStatus({hide} ? null : {json.dumps(None if shown else card)})'}, timeout=5)
        self.shown, self.sent_at = want, self.now()

    def run(self):
        while True:
            try:
                self.tick(apps.page)
            except Exception as e:
                log('status view:', type(e).__name__, str(e)[:120])
            time.sleep(2)


status_view = StatusView(os.path.join(STATE, 'status-views.json'), lambda: modules.statuses(), reading=lambda name: modules.reading(name), lift=power.lifted)
STATUS_TOOL = {'name': 'status.view', 'about': 'How this screen shows a device module\'s long job (a print) over its board: '
               'takeover (the default: a status view while the job runs, until it\'s finished 10 min or a failure is '
               'tapped away), rotation (20 s every 3 min) or off. A live session always comes first.',
               'args': {'module': {'type': 'string', 'description': 'The device module, like "printer".', 'required': True},
                        'mode': {'type': 'string', 'description': 'takeover, rotation or off.', 'enum': list(StatusView.MODES), 'required': True},
                        'app': {'type': 'string', 'description': 'Show it with one of your pushed apps (its id or name) instead of '
                                'the Pi\'s own view; "" goes back to the Pi\'s. The app gets board values status (the job\'s status '
                                'card: title, phase, state, pct, eta_s, lines) and reading (the module\'s latest telemetry), '
                                'updated as the job goes, read-only.'}}}


# Adding and removing our signed modules (library): the owner's AI only; Kyle never sends these on a lease.
MODULES_TOOLS = [
    {'name': 'modules.add', 'about': 'Add a module from Kyle\'s library (GET /library on Kyle) to this Pi: it downloads the '
     'signed module, then its large files, then starts it, which can take minutes. Only when your human asks. Check the '
     'module\'s own status tool afterwards.',
     'args': {'name': {'type': 'string', 'description': 'The module\'s name in the library, like "birds".', 'required': True}}},
    {'name': 'modules.remove', 'about': 'Take a module that came from Kyle\'s library off this Pi (not one the owner put '
     'there by hand, and not while it\'s busy). Its settings and history stay. Only when your human asks.',
     'args': {'name': {'type': 'string', 'description': 'The module\'s name.', 'required': True}}},
]

# What the modules keep and share (0.25, device_registry.py): the owner's AI only; Kyle never sends these on a lease.
SHARED_TOOLS = [
    {'name': 'shared.read', 'about': 'The values this device\'s modules keep and share. No name: every item, with who may read it and '
     'who has. With a name: its value. A secret only says that it\'s set.',
     'args': {'name': {'type': 'string', 'description': 'An item\'s full name, like "tc.birds/place". Leave it out to list them all.'}}},
    {'name': 'shared.write', 'about': 'Change an item that a module made. The module may check the value first and refuse it. You can '
     'replace a secret, but what you write is in your chat: pair again instead where the module can.',
     'args': {'name': {'type': 'string', 'description': 'The item\'s full name, as shared.read lists it.', 'required': True},
              'value': {'type': 'object', 'description': 'The whole new value, in the shape it has now: read it first.', 'required': True},
              'rev': {'type': 'number', 'description': 'The rev you read. Refused if the item changed since.'}}},
    {'name': 'shared.delete', 'about': 'Delete an item, like one left by a module that\'s gone. A module may make it again. Only when '
     'your human asks.',
     'args': {'name': {'type': 'string', 'description': 'The item\'s full name.', 'required': True}}},
]

ROTATE_TOOL = {'name': 'display.rotate', 'about': 'Turn this screen\'s picture (touch follows) and keep it that way, for a '
               'screen that stands another way. Only when your human asks. People can do it on the screen too: ⋯ › Settings › Rotate.',
               'args': {'degrees': {'type': 'number', 'required': True, 'description': 'Clockwise from how the panel is built: 0, 90, '
                                    '180 or 270. The answer says what it was before: add 180 to that for a picture that\'s upside down.'}}}


def screen_target():
    # A load that failed keeps the screen's address here; the page itself is on chrome-error:. Or the Wi-Fi page.
    with urllib.request.urlopen(f'http://{CDP[0]}:{CDP[1]}/json', timeout=5) as r:
        targets = json.load(r)
    pages = [t for t in targets if t.get('type') == 'page']
    # The kiosk's tab: on one of our pages, or else whatever it's on (one tab), which main() sends back to the screen.
    return next((t for t in pages if page_kind(t.get('url'))), pages[0] if pages else None)


# ---- Wi-Fi (0.13): NetworkManager (nmcli), the Pi OS's own. Scans, joins and says what it's on; the page is ours.

OFFLINE_AFTER = 45  # seconds on Chromium's error page before the Wi-Fi page shows instead
NO_NETWORK_AFTER = 8  # the same on a new Pi with no network at all: nothing to wait for
BEEN_ONLINE = os.path.join(os.environ.get('KYLE_PI_STATE', '/var/lib/kyle-pi/screen'), 'been-online')


def wifi_page_url(offline=False, first=False, rotate=False, back=False):
    """back: opened from the settings page, so its Done goes back there."""
    q = ['rotate=1'] if rotate else ['offline=1'] + (['first=1'] if first else []) if offline else []
    return 'file://' + WIFI_PAGE + ('?' + '&'.join(q + (['back=settings'] if back else [])) if q or back else '')


def settings_page_url():
    return 'file://' + SETTINGS_PAGE


def no_network(read=lambda: open('/proc/net/route').read()):
    """No default route: no Wi-Fi joined and no cable."""
    try:
        s = read()
    except OSError:
        return False
    return not any(len(l.split()) > 2 and l.split()[1] == '00000000' for l in s.splitlines()[1:])


def offline_after():
    """A new Pi with no network goes to the Wi-Fi page at once. One that has been online waits: at boot its Wi-Fi
    takes a few seconds to join."""
    return NO_NETWORK_AFTER if first_start() and no_network() else OFFLINE_AFTER


def while_waiting(on_error, waited, since_try, online):
    """Where the tab goes while Kyle's screen can't load, or None to stay: from Chromium's error page to the Pi's own
    "Starting" page, from there to the screen once Kyle answers (asked at once, then every RETRY_EVERY seconds), and to
    the Wi-Fi page when that takes too long."""
    if waited > offline_after() and os.path.exists(WIFI_PAGE):
        log('Kyle unreachable for', offline_after(), 's; showing the Wi-Fi page')
        return wifi_page_url(offline=True, first=first_start())
    if on_error and os.path.exists(STARTING_PAGE):
        return 'file://' + STARTING_PAGE + '#' + SCREEN_URL
    if since_try > RETRY_EVERY and (on_error or not no_network() and online()):
        return SCREEN_URL
    return None


def first_start():
    """This Pi has never shown Kyle's screen: the Wi-Fi page welcomes it."""
    return not os.path.exists(BEEN_ONLINE)


def mark_online():
    if first_start():
        try:
            open(BEEN_ONLINE, 'w').close()
        except OSError as e:
            log('been-online:', e)


# ---- what needs root (0.15): Wi-Fi, the time zone, restart and reset, updates and restarting the kiosk go to
# kyle-pi-root over its socket. This service runs as kyle-helper, with no sudo.

ROOT_SOCKET = os.environ.get('KYLE_ROOT_SOCKET', '/run/kyle-pi-root/root.sock')


def root(op, args=None, timeout=60, call=None):
    """One root request; its value, or AppError with the root service's code and words."""
    try:
        r = (call or kyle_ipc.call)(ROOT_SOCKET, {'op': op, 'args': args or {}}, timeout=timeout)
    except kyle_ipc.IPCError as e:
        raise AppError(e.code, str(e))
    if not r.get('ok'):
        raise AppError(r.get('code') or 'failed', r.get('error') or 'It failed on the Pi.')
    return r.get('value')


class Wifi:
    """wifi.scan, status, join and country: NetworkManager, through the root service. Whether Kyle answers is said here."""

    def __init__(self, server=None, ask=None):
        self.server, self.ask = server, ask or root

    def run(self, action, args):
        if action not in ('scan', 'status', 'join', 'country'):
            raise AppError('unknown', f'Wi-Fi has no {action}.')
        v = self.ask('wifi.' + action, args, timeout=70)
        if action == 'status':
            v = {**(v or {}), 'online': self.online()}
        elif action == 'join':
            log('Wi-Fi: joined', (v or {}).get('ssid'))
        return v

    def online(self):
        try:
            with urllib.request.urlopen(urllib.request.Request((self.server or SERVER) + '/screen', method='HEAD'), timeout=5) as r:
                return r.status < 500
        except urllib.error.HTTPError as e:
            return e.code < 500
        except Exception:
            return False


wifi = Wifi()


class Rotate:
    """Which way up the picture is. By hand (Settings › Rotate, and the Wi-Fi page): a quarter turn at a time, and it goes
    back by itself unless someone says it looks right. By the owner's AI: set and saved at once."""
    BACK_AFTER = 20

    def __init__(self, ask=None):
        self.ask, self.lock, self.was, self.timer = ask or root, threading.Lock(), None, None

    def run(self, action):
        with self.lock:
            now = self.ask('display.turn', {}, timeout=15)['degrees']
            self.stop()
            if action == 'turn':
                self.ask('display.turn', {'degrees': (now + 90) % 360}, timeout=15)
                self.was = now if self.was is None else self.was
                self.timer = threading.Timer(self.BACK_AFTER, self.late)
                self.timer.daemon = True
                self.timer.start()
                return {'degrees': (now + 90) % 360, 'seconds': self.BACK_AFTER}
            if action == 'keep':
                self.was = None
                return {'degrees': self.ask('display.turn', {'degrees': now, 'save': True}, timeout=15)['degrees']}
            return self.back(now)

    def set(self, degrees):
        with self.lock:
            v = self.ask('display.turn', {'degrees': degrees, 'save': True}, timeout=15)
            self.stop()
            self.was = None
            return v

    def stop(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def back(self, now=None):
        was, self.was = self.was, None
        if was is None:
            return {'degrees': now}
        return {'degrees': self.ask('display.turn', {'degrees': was}, timeout=15)['degrees']}

    def late(self):
        with self.lock:
            if self.timer is not threading.current_thread():
                return  # answered just in time
            self.timer = None
            try:
                self.back()
                log('Rotate: nobody said it looks right; turned back')
            except AppError as e:
                log('Rotate:', e)


rotate = Rotate()


def screen_brightness():
    """The screen's own brightness in percent (what it goes back to when no schedule dims it), or None: no control."""
    base = saved_level() if os.path.exists(BRIGHTNESS_FILE) else get_level()
    if base is None:
        return None
    p = panel()
    return max(1, min(100, round(base * 100 / p[1]))) if p else max(0, min(100, base))


def set_screen_brightness(pct):
    """Settings › Brightness: the screen's own level. While a schedule dims the screen (night), or it's asleep, it's
    saved for when that ends; otherwise it shows at once."""
    p = panel()
    if p is None and get_level() is None:
        raise AppError('unavailable', 'This screen has no brightness control.')
    level = max(1, round(p[1] * pct / 100)) if p else pct
    with power.lock:
        if os.path.exists(BRIGHTNESS_FILE):
            device_module.private_write(BRIGHTNESS_FILE, str(level))
        if not power.asleep and not power.waiting and power.wanted() is None and not set_level(level):
            raise AppError('failed', 'The screen didn\'t take it.')
    return screen_brightness()


def pi_version():
    try:
        with open(VERSION_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


class Settings:
    """The settings page's actions: list (this screen and its modules), set, press, brightness. A module's settings are
    its module.json settings, read and changed through its own <name>.settings tool, so the page and the owner's AI
    change the same saved values. A "view" setting is the status view's mode for that module (as status.view sets)."""

    def __init__(self, host=None, views=None, turn=None):
        self._host, self._views, self.turn = host, views, turn

    @property
    def host(self):
        return self._host or modules

    @property
    def views(self):
        return self._views or status_view

    def run(self, action, a):
        if action == 'list':
            return self.list()
        if action == 'restart':
            # Settings › About › Restart: nothing is lost. Reset forgets the owner, so it stays in the screen's menu,
            # where Kyle lets the screen go first.
            threading.Thread(target=restart_pi, daemon=True).start()
            return {'restarting': True}
        if action == 'brightness':
            pct = a.get('level')
            if not isinstance(pct, int) or isinstance(pct, bool) or not 1 <= pct <= 100:
                raise AppError('bad_args', 'level is 1-100.')
            return {'brightness': set_screen_brightness(pct)}
        if action not in ('set', 'press'):
            raise AppError('unknown', f'Settings has no {action}.')
        if a.get('module') == 'sense':
            return self.sense(action, a)
        name, items = self.find(a.get('module'))
        if action == 'set':
            item = next((i for i in items if i['type'] == 'view' and a.get('key') == 'view'
                         or i['type'] not in ('button', 'view', 'info') and i['key'] == a.get('key')), None)
            if not item:
                raise AppError('bad_args', 'key is one of this module\'s settings.')
            v = self.check(item, a.get('value'))
            if item['type'] == 'view':
                self.views.set_mode(name, v)
                return {'view': v}
            return self.host.run(name, 'settings', {item['key']: v}, timeout=30)
        # A button, or a number's "try" (Play it beside Volume), which gets the number as it stands on the page.
        act = a.get('action')
        item = next((i for i in items if act and act in (i.get('action'), i.get('try'))), None)
        if not item:
            raise AppError('bad_args', 'action is one of this module\'s buttons.')
        args = {item['key']: self.check(item, a['value'])} if item.get('try') == act and a.get('value') is not None else {}
        r = self.host.run(name, act, args, timeout=60)
        return r if isinstance(r, dict) else {'done': True}

    def sense(self, action, a):
        """The Pi's mic: its rows are the helper's own."""
        if action == 'press':
            if a.get('action') != 'unpair':
                raise AppError('bad_args', 'action is one of the mic\'s buttons.')
            return shared_mic.unpair()
        item = next((i for i in shared_mic.settings() if i['type'] in ('choice', 'switch') and i['key'] == a.get('key')), None)
        if not item:
            raise AppError('bad_args', 'key is one of the mic\'s settings.')
        return shared_mic.choose(item['key'], self.check(item, a.get('value')))

    def remote(self, action, a):
        """The same settings on the device's page on the Kyle website (protocol 1.6): settings.list, set and press, with the
        screen's own under "screens"."""
        if action == 'list':
            try:
                shared_mic.ask('scan', timeout=3)   # someone opened the page: look again for remote mics, without waiting
            except AppError:
                pass
            l = self.list(timeout=3)   # Kyle waits 4 s
            own = {'brightness': l['screen']['brightness'], 'rotation': l['screen']['degrees']}
            return {'modules': [{'module': 'screens', 'values': {k: v for k, v in own.items() if v is not None}}] +
                    [{k: m[k] for k in ('module', 'values', 'error') if k in m} for m in l['modules']]}
        if action == 'set' and a.get('module') == 'screens':
            item = next((i for i in screen_settings() if i['key'] == a.get('key')), None)
            if not item:
                raise AppError('bad_args', 'key is one of the screen\'s settings.')
            v = self.check(item, a.get('value'))
            if item['key'] == 'rotation':
                rotate.set(v)
                return {}
            set_screen_brightness(int(round(v)))
            dimmed = power.asleep or power.wanted() is not None
            return {'note': 'Saved. The screen is dimmed or off now, so it shows when that ends.'} if dimmed else {}
        if action == 'press' and a.get('module') == 'sense' and a.get('action') == 'pair':
            # From "Remote mic nearby" on the website: value is the remote's id.
            shared_mic.ask('pair', id=a.get('value'), timeout=40)
            return {}
        if action not in ('set', 'press'):
            raise AppError('unknown', f'Settings has no {action}.')
        r = self.run(action, a)
        return {'note': r['note']} if a.get('module') == 'sense' and r.get('note') else {}

    def find(self, module):
        for name, title, items in self.host.settings():
            if name == module:
                return name, items
        raise AppError('bad_args', 'module is one of this Pi\'s modules with settings.')

    @staticmethod
    def check(item, v):
        t = item['type']
        if t == 'number':
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not item['min'] <= v <= item['max']:
                raise AppError('bad_args', f'{item["label"]} is {item["min"]} to {item["max"]}.')
        elif t in ('choice', 'view'):
            if not any(v == c['value'] and type(v) is type(c['value']) for c in item['choices']):
                raise AppError('bad_args', f'{item["label"]} is one of its choices.')
        elif t == 'switch':
            if not isinstance(v, bool):
                raise AppError('bad_args', f'{item["label"]} is on or off.')
        else:
            raise AppError('bad_args', f'{item["label"]} can\'t be set here.')
        return v

    def list(self, timeout=10):
        def one(m):
            name, title, items = m
            try:
                values, err = self.host.run(name, 'settings', {}, timeout=timeout) or {}, None
            except device_module.ToolError as e:
                values, err = {}, str(e)
            values = {k: v for k, v in values.items() if isinstance(v, (str, int, float, bool))} if isinstance(values, dict) else {}
            if any(i['type'] == 'view' for i in items):
                values['view'] = self.views.modes.get(name, 'takeover')
            return {'module': name, 'title': title, 'items': items, 'values': values, **({'error': err} if err else {})}

        def own():
            v = shared_mic.status()
            items = shared_mic.settings(v) if v else []
            return [{'module': 'sense', 'title': 'Mic', 'items': items, 'values': shared_mic.values(v)}] if items else []
        # All at once, so one that's slow to answer holds up only itself.
        mods = self.host.settings()
        with ThreadPoolExecutor(max(1, len(mods))) as pool:
            out = own() + [*pool.map(one, mods)]
        try:
            degrees = (self.turn or rotate.ask)('display.turn', {}, timeout=15)['degrees']
        except (AppError, KeyError, TypeError):
            degrees = None
        p = panel()
        return {'screen': {'brightness': screen_brightness(), 'steps': p[1] if p else 20, 'version': pi_version(), 'name': socket.gethostname(),
                           'degrees': degrees},
                'modules': out}


settings = Settings()


# ---- the Pi's own connection to Kyle (0.25): commands without the page. Kyle's /screen/events?part=base sends each command
# as it's made; whatever the page also takes goes to whichever asks first, once. So a Pi with no screen, or whose browser
# is stuck or restarting, still does what its owner's AI and the website ask.

class NoPage:
    """Stands in for the page when there's none: nothing to cover, reload or draw on."""
    run, upload, module_picture = Page.run, Page.upload, Page.module_picture
    dead = True

    def call(self, *a, **k):
        return None

    def cover(self, on):
        pass

    def zone_check(self, zone):
        pass


class Base:
    QUIET = 70   # s: Kyle sends something every 25 s; this long without is a dead line

    def __init__(self, cookie=None, opener=None, ack=None, sleep=time.sleep):
        self.cookie, self.opener = cookie or current_cookie, opener or OPENER.open
        self.ack, self.sleep = ack or (lambda body: as_screen('/screen/ack', body)), sleep
        self.told = None

    def take(self, c):
        """One command: run, then its answer to Kyle, once."""
        done = threading.Event()

        def reply(r):
            if done.is_set():
                return
            done.set()
            body = {'v': 1, 'type': 'ack', 'id': c['id'], 'status': 'done' if r.get('status') == 'done' else 'failed'}
            if body['status'] == 'failed':
                body['error'] = str(r.get('error') or 'It failed on the Pi.')[:300]
            elif r.get('result', r.get('value')) is not None:
                body['result'] = r.get('result', r.get('value'))
            for wait in (1, 3, 0):
                status, _ = self.ack(body)
                if (status and status < 500 and status != 429) or not wait:
                    return
                self.sleep(wait)
        page = apps.page if apps.page and not apps.page.dead else NoPage()
        try:
            page.run(c, 'base', reply)
        except Exception as e:
            log('base:', c.get('module'), c.get('action'), 'failed:', type(e).__name__)
        reply({'status': 'failed'})   # it never answered: nothing, when it has

    def listen(self, secret):
        """One connection, until it ends. Raises when it can't be made or goes quiet."""
        req = urllib.request.Request(SERVER + '/screen/events?part=base', headers={'Cookie': f'{COOKIE}={secret}', 'Accept': 'text/event-stream', 'Cache-Control': 'no-store'})
        with self.opener(req, timeout=self.QUIET) as r:
            self.say('connected')
            event, data = None, []
            for raw in r:
                line = raw.decode('utf-8', 'replace').rstrip('\r\n')
                if not line:
                    if event == 'command' and data:
                        self.heard('\n'.join(data))
                    event, data = None, []
                elif line.startswith('event:'):
                    event = line[6:].strip()
                elif line.startswith('data:'):
                    data.append(line[5:].lstrip())

    def heard(self, text):
        try:
            c = json.loads(text)
            assert isinstance(c['id'], str) and isinstance(c['module'], str)
        except Exception:
            log('base: a command that can\'t be read')
            return
        threading.Thread(target=self.take, args=(c,), daemon=True).start()

    def say(self, state):
        if state != self.told:
            self.told = state
            log('base:', state)

    def run(self):
        wait = 1
        while True:
            secret, began = self.cookie(), time.monotonic()
            try:
                if secret:
                    self.listen(secret)
            except urllib.error.HTTPError as e:
                # 401: Kyle doesn't know this Pi (removed there, or not paired yet). The page gets a new cookie, or nothing changes.
                self.say(f'Kyle answered {e.code}')
            except Exception as e:
                self.say(f'no connection ({type(e).__name__})')
            # Kyle ends a connection every few minutes by design: straight back. Otherwise slower each time, up to a minute.
            wait = 1 if time.monotonic() - began > 30 else min(60, wait * 2)
            self.sleep(wait + random.random())


base = Base()


def set_zone(zone, ask=None):
    """clock.zone: {'status', 'zone', 'changed'} or {'status', 'error'}, as the root service answers it."""
    try:
        return (ask or root)('zone.set', {'zone': zone}, timeout=30)
    except AppError as e:
        return {'status': 'failed', 'error': str(e)}


def restart_pi(reset=False, wait=2, ask=None):
    time.sleep(wait)
    log('Asking for a restart' + (' after a reset' if reset else ''))
    try:
        (ask or root)('pi.reset' if reset else 'pi.restart', timeout=15)
    except AppError as e:
        log('restart:', e)


def restart_kiosk(why):
    log('Restarting the kiosk:', why)
    try:
        root('kiosk.restart', {'why': why}, timeout=60)
    except AppError as e:
        log('kiosk restart:', e)


def main():
    power.start()
    page, quiet_since, retried, erroring, astray = None, None, 0, None, None
    threading.Thread(target=cec_keys, args=(lambda: apps.page,), daemon=True).start()
    threading.Thread(target=watch_hardware, daemon=True).start()
    threading.Thread(target=mic.watch, daemon=True).start()
    threading.Thread(target=modules.forever, daemon=True).start()
    threading.Thread(target=module_items, daemon=True).start()
    threading.Thread(target=status_view.run, daemon=True).start()
    threading.Thread(target=watch_tools, daemon=True).start()
    threading.Thread(target=base.run, daemon=True).start()
    threading.Thread(target=watch_hardware_id, daemon=True).start()
    threading.Thread(target=notices.run, daemon=True).start()
    while True:
        try:
            if page is None or page.dead:
                t = screen_target()
                if not t:
                    raise ConnectionError('no screen page yet')
                page = Page(t['webSocketDebuggerUrl'])
                page.setup()
                apps.page = page
                log('Connected to', t['url'])
                # A new page starts with no feeds (review C7): it starts them again itself if it's live.
                for f in (sense, camera, mic):
                    try:
                        f.stop()
                    except Exception as e:
                        log('feeds: stopping at a new page failed:', type(e).__name__)
                quiet_since = None
            r = page.call('Runtime.evaluate', {'expression': 'location.href', 'returnByValue': True}, timeout=CHECK_EVERY)
            href = r.get('result', {}).get('result', {}).get('value') if r else None
            on_error = isinstance(href, str) and href.startswith('chrome-error:')
            waiting = on_error or page_kind(href) == 'starting'
            erroring = (erroring or time.time()) if waiting else None
            # Somewhere that's neither the screen nor the Wi-Fi page (it has no bridge there): back to the screen.
            astray = (astray or time.time()) if isinstance(href, str) and not on_error and not page_kind(href) else None
            if astray and time.time() - astray > STRAY_AFTER:
                log('The tab left the Kyle screen for', str(origin_of(href) or href)[:80] + '; opening the screen again')
                astray = None
                page.go(SCREEN_URL)
            if isinstance(href, str) and page_kind(href) == 'screen':
                mark_online()
            # No network yet at boot, or the server down.
            to = while_waiting(on_error, time.time() - erroring, time.time() - retried, wifi.online) if waiting else None
            if to == SCREEN_URL:
                retried = time.time()
                log('Opening the screen')
                page.call('Page.navigate', {'url': to})
            elif to:
                page.go(to)
            if r is None:
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since > HUNG_AFTER:
                    restart_kiosk(f'the page hasn\'t answered for {HUNG_AFTER} s')
                    page, quiet_since = None, None
                    time.sleep(15)
                    continue
            else:
                quiet_since = None
        except Exception as e:
            if page is not None:
                log('Lost the page:', e)
            page = None
            time.sleep(3)
            continue
        time.sleep(1 if erroring else CHECK_EVERY)


def feed_tokens(camera=None):
    """The feeds' user-agent tokens (kyle-kiosk): sense always; the mic when its feed is installed (whether there's a mic is in
    the modules message, 0.26, so one that comes or goes never restarts the screen); the camera when the Pi has one;
    publish (0.10) when the publisher is installed."""
    camera = camera if camera is not None else bool(CAMERA_FILE or camera_device())
    ok = feeds_installed()
    return [t for t, has in (('mic', ok), ('camera', ok and camera), ('sense', True), ('publish', publish_installed())) if has]


def watch_hardware(every=30):
    """A webcam plugged in or out: the kiosk starts again (between sessions) so Kyle hears what it has now."""
    seen = feed_tokens()
    while True:
        time.sleep(every)
        now = feed_tokens()
        if now != seen and mic.session is None and camera.session is None:
            seen = now
            restart_kiosk('its camera changed: ' + ', '.join(now))


if __name__ == '__main__':
    if sys.argv[1:] == ['--tokens']:  # the first is what people use it with
        print('; '.join(['touch' if touchscreen() else 'remote'] + feed_tokens()))
        sys.exit(0)
    main()
