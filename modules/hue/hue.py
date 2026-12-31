"""
hue: the owner's Philips Hue bridge over the home network (its local API, v2). Finds it, pairs by its button, lists its
lights and sets the chosen ones, each by its own id: never a room, a group or a scene, so nothing else changes.

The bridge's certificate is its own, signed by nobody a Pi knows. The one it shows while its button is pressed is kept,
and nothing else is talked to after that. The pairing (address, key, the certificate's fingerprint) is an item in the
Pi's registry that all of our modules share, so the button is pressed once for the home: class Pairing.

The alarm and hue modules each carry this file, and a test checks the two are the same. Change both.
"""
import hashlib, http.client, ipaddress, json, os, re, socket, ssl, struct, threading, time

import device_module as dm

MDNS = ('224.0.0.251', 5353)
SERVICE = '_hue._tcp.local'
STEP = 100 / 254   # a light's brightness moves in these


class HueError(Exception):
    """code: offline, unpaired, button, refused."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---- finding the bridge: one mDNS question. A Hue bridge only answers one that comes from port 5353, so we share that
# port with the Pi's own avahi.

def question(name):
    q = b''.join(bytes([len(p)]) + p.encode() for p in name.split('.')) + b'\0'
    return struct.pack('>6H', 0, 0, 1, 0, 0, 0) + q + struct.pack('>2H', 12, 0x8001)  # PTR, IN, "answer me directly"


def mdns_socket():
    p = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        p.connect(MDNS)  # sends nothing: which of this Pi's addresses the question leaves from
        me = socket.inet_aton(p.getsockname()[0])
    finally:
        p.close()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('', MDNS[1]))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, me)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(MDNS[0]) + me)
    except OSError:
        s.close()
        raise
    return s


def is_bridge(ip):
    """Other devices mention _hue too; only a bridge tells its id, to anyone."""
    try:
        _, a, _ = request(ip, 'GET', '/api/config', timeout=3)
        return isinstance(a, dict) and bool(a.get('bridgeid'))
    except HueError:
        return False


def discover(wait=6, make=mdns_socket, check=is_bridge):
    """The address of the Hue bridge that answers on this network, in a list; an empty one when none does."""
    s, seen = None, set()
    try:
        s = make()
        s.settimeout(0.5)
        end, asked = time.monotonic() + wait, -1e9
        while time.monotonic() < end:
            if time.monotonic() - asked > 1:
                asked = time.monotonic()
                s.sendto(question(SERVICE), MDNS)
            try:
                data, (ip, _) = s.recvfrom(9000)
            except socket.timeout:
                continue
            answer = len(data) > 2 and data[2] & 0x80  # on this port we hear everybody's questions too
            if answer and b'\x04_hue\x04_tcp' in data and ip not in seen:
                seen.add(ip)
                if check(ip):
                    return [ip]
    except OSError as e:
        raise HueError('offline', f'This Pi\'s network isn\'t ready ({e.strerror or e}).')
    finally:
        if s:
            s.close()
    return []


def home_address(v):
    """An address on the home network, as an AI may give one, or HueError."""
    try:
        a = ipaddress.ip_address(str(v).strip())
        if a.version == 4 and a.is_private and not a.is_loopback and not a.is_link_local:
            return str(a)
    except ValueError:
        pass
    raise HueError('refused', 'address is the bridge\'s own on the home network, like 192.168.1.20.')


# ---- talking to it

def request(ip, method, path, body=None, key=None, pin=None, timeout=5):
    """(HTTP status, the answer's JSON, the certificate's fingerprint). With pin, any other certificate is refused
    before the key is sent."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # checked by its fingerprint below instead
    c = http.client.HTTPSConnection(ip, 443, timeout=timeout, context=ctx)
    try:
        c.connect()
        fp = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest()
        if pin and fp != pin:
            raise HueError('refused', 'What answers at the bridge\'s address isn\'t the bridge it was paired with.')
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={'Content-Type': 'application/json', **({'hue-application-key': key} if key else {})})
        r = c.getresponse()
        raw = r.read(4 * 1024 * 1024)
        try:
            return r.status, json.loads(raw), fp
        except ValueError:
            return r.status, None, fp
    except (OSError, http.client.HTTPException) as e:
        raise HueError('offline', f'The Hue bridge isn\'t answering ({type(e).__name__}).')
    finally:
        c.close()


ITEM = 'tc.home/hue.bridge'
FORMAT = 1   # {v, ip, key, cert, id}: the version of what's in ITEM. A module that finds another one leaves it alone


def checked(v):
    """A pairing as it's kept, or ValueError with what's wrong. The owner's AI may replace it, so it's checked each time."""
    if not isinstance(v, dict) or v.get('v') != FORMAT:
        raise ValueError(f'A Hue pairing is {{"v": {FORMAT}, "ip", "key", "cert", "id"}}. Pairing with the bridge\'s button makes it.')
    try:
        ip = home_address(v.get('ip'))
    except HueError as e:
        raise ValueError(str(e))
    if not isinstance(v.get('key'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{10,200}', v['key']):
        raise ValueError('key is the one the bridge gave when its button was pressed.')
    if not isinstance(v.get('cert'), str) or not re.fullmatch(r'[0-9a-f]{64}', v['cert']):
        raise ValueError('cert is the SHA-256 of the bridge\'s certificate, in hex.')
    return {'v': FORMAT, 'ip': ip, 'key': v['key'], 'cert': v['cert'], 'id': str(v.get('id') or '').lower()[:40]}


class Pairing:
    """Where the pairing is kept: ITEM, for a copy of this module that Kyle signed. One that isn't signed can't have it,
    and keeps its own in a file. A file from before the registry (alarm 0.1) moves over by itself."""

    def __init__(self, shared, path, write=dm.private_write, log=dm.log):
        self.shared, self.path, self.write, self.log = shared, path, write, log
        self.own = False            # in the file, not shared
        self.on_change = None       # fn(pairing or {}) when another module or the owner's AI changed it

    def _file(self):
        try:
            with open(self.path) as f:
                return checked({'v': FORMAT, **json.load(f)})
        except (OSError, ValueError, TypeError):
            return {}

    def load(self):
        """The pairing, {} when there's none, or HueError when the registry can't say."""
        old = self._file()
        try:
            try:
                self.shared.define(ITEM, level='signed', secret=True, check=checked,
                                   about='The home\'s Hue bridge: its address and the key to its lights. Pairing with its button makes it.')
            except dm.IPCError as e:
                if e.code != 'not_yours':
                    raise
                self.own = True     # this copy isn't signed
                return old
            if old:
                self.shared.set(ITEM, old, only_if_new=True)
            got = self.read(self.shared.get(ITEM))
            if old and old['id'] != got.get('id'):
                self.own = True     # another bridge is the shared one: this module's lights are on its own
                return old
            if old:
                os.remove(self.path)
                self.log('hue: the pairing is shared with this Pi\'s other modules now')
            self.shared.on_change(ITEM, lambda v: self.on_change and self.on_change(self.read(v)))
            self.own = False
            return got
        except (dm.IPCError, OSError) as e:
            if old:
                self.log('hue: the pairing stays in its file for now:', type(e).__name__, str(e)[:120])
                return old
            raise HueError('offline', 'This Pi\'s shared items aren\'t answering, so the Hue pairing can\'t be read. Restarting the Pi may help.')

    def read(self, v):
        if v is None:
            return {}
        try:
            return checked(v)
        except ValueError as e:
            self.log('hue: the shared pairing isn\'t one this module knows:', e)
            return {}

    def save(self, v):
        """A new pairing."""
        try:
            if self.own:
                self.write(self.path, json.dumps(v))
            else:
                self.shared.set(ITEM, v)
        except (dm.IPCError, OSError):
            raise HueError('offline', 'This Pi couldn\'t save the pairing. Try again.')

    def moved(self, v):
        """The bridge has a new address. The pairing to go on with: another module may have saved a newer one meanwhile."""
        if self.own:
            self.save(v)
            return v
        try:
            now, rev = self.shared.read(ITEM)
            now = self.read(now)
            if now.get('key') != v['key']:
                return now
            self.shared.set(ITEM, v, rev=rev)
        except (dm.IPCError, OSError) as e:
            self.log('hue: the bridge\'s new address isn\'t saved:', type(e).__name__, str(e)[:120])
        return v


class Bridge:
    def __init__(self, store, module, ask=request, find=discover, sleep=time.sleep, now=time.monotonic):
        self.store, self.module, self.ask, self.find, self.sleep, self.now = store, module, ask, find, sleep, now
        self.lock = threading.Lock()
        self.looked = -1e9
        self.pairing_until = 0
        self.pair_error = None
        self.warning = None
        self.trouble = None     # why the pairing couldn't be read
        self.settled = False    # read once; changes come by themselves from then on
        self.saved = {}
        store.on_change = self._changed
        self.refresh()

    def _changed(self, v):
        self.saved = v

    def refresh(self):
        try:
            self.saved, self.trouble, self.settled = self.store.load(), None, True
        except HueError as e:
            self.trouble = e

    @property
    def paired(self):
        if not self.settled:
            self.refresh()
        return bool(self.saved.get('key'))

    # pairing: its round button lets us in for about 30 s after it's pressed, so we ask again and again meanwhile

    def pair(self, address=None, seconds=300):
        """Look for the bridge now, then ask for a key for a while in the background."""
        if not self.paired and self.trouble:
            raise self.trouble   # nowhere to keep it: don't send anyone to the button
        ips = [home_address(address)] if address else self.find()
        if not ips:
            raise HueError('offline', 'No Hue bridge answered on this network. Check that it has power and is on the same '
                           'network as this Pi, or give its address (the Hue app: Settings, My Hue system).')
        with self.lock:
            busy = self.pairing_until > self.now()
            self.pairing_until, self.pair_error = self.now() + seconds, None
        if not busy:
            threading.Thread(target=self._pair, args=(ips,), daemon=True).start()
        return ips

    def pairing(self):
        return self.pairing_until > self.now()

    def _pair(self, ips):
        had = self.saved.get('key')
        while self.pairing():
            if self.saved.get('key') not in (None, had):   # another module got there first: one key does for all
                self.pairing_until = 0
                return
            for ip in ips:
                try:
                    if self.try_pair(ip):
                        self.pairing_until = 0
                        return
                except HueError as e:
                    self.pair_error = str(e)
            self.sleep(1.5)
        self.pair_error = self.pair_error or 'Nobody pressed the bridge\'s button in time.'

    def try_pair(self, ip):
        _, a, fp = self.ask(ip, 'POST', '/api', {'devicetype': f'kyle#{self.module}', 'generateclientkey': True})
        a = a[0] if isinstance(a, list) and a and isinstance(a[0], dict) else {}
        key = (a.get('success') or {}).get('username')
        if not key:
            return False  # error 101: the button hasn't been pressed
        _, c, _ = self.ask(ip, 'GET', '/api/config', None, None, fp)
        new = {'v': FORMAT, 'ip': ip, 'key': key, 'cert': fp, 'id': str((c or {}).get('bridgeid') or '').lower()}
        self.store.save(new)
        self.saved = new
        return True

    # its lights

    def call(self, method, path, body=None, again=False):
        """An API call. A bridge that moved to another address is found again, at most once a minute."""
        if not self.paired:
            raise self.trouble or HueError('unpaired', f'No Hue bridge is paired: {self.module}.pair, then someone presses its button.')
        s = self.saved
        try:
            code, a, _ = self.ask(s['ip'], method, path, body, s['key'], s['cert'])
        except HueError:
            if self.now() - self.looked < 60:
                raise
            self.looked = self.now()
            moved = self._moved()
            if not moved:
                raise
            code, a, _ = self.ask(moved, method, path, body, s['key'], s['cert'])
        if code in (401, 403):
            self.refresh()   # another module may have paired again a moment ago
            if not again and self.saved.get('key') not in (None, s['key']):
                return self.call(method, path, body, again=True)
            raise HueError('unpaired', f'The bridge no longer knows this Pi: pair again ({self.module}.pair).')
        if code == 429 or code == 503:
            raise HueError('offline', 'The Hue bridge is busy.')
        errors = (a or {}).get('errors') if isinstance(a, dict) else None
        self.warning = str(errors[0].get('description'))[:160] if errors else None  # 207: the light may not have heard it
        if code >= 400 or a is None:
            raise HueError('refused', f'The bridge refused it (HTTP {code}{": " + str(errors[0].get("description"))[:120] if errors else ""}).')
        return a.get('data') or []

    def _moved(self):
        s = self.saved
        for ip in self.find():
            try:
                self.ask(ip, 'GET', '/api/config', None, None, s['cert'])
            except HueError:
                continue
            if ip != s['ip']:
                self.saved = self.store.moved({**s, 'ip': ip})
            return ip
        return None

    def lights(self):
        """[{id, name, room, color, white, on, brightness, reachable}] by room and name."""
        lights, devices, rooms, links = (self.call('GET', f'/clip/v2/resource/{r}') for r in ('light', 'device', 'room', 'zigbee_connectivity'))
        room = {c['rid']: r['metadata']['name'] for r in rooms for c in r.get('children') or []}
        link = {z['owner']['rid']: z.get('status') for z in links}
        name = {d['id']: d['metadata']['name'] for d in devices}
        out = []
        for l in lights:
            dev = l['owner']['rid']
            out.append({'id': l['id'], 'name': name.get(dev) or l['metadata']['name'], 'room': room.get(dev) or room.get(l['id']),
                        'color': 'color' in l, 'white': 'color_temperature' in l, 'on': l['on']['on'],
                        'brightness': round((l.get('dimming') or {}).get('brightness') or 0, 1), 'dims': 'dimming' in l,
                        'reachable': link.get(dev, 'connected') == 'connected'})
        return sorted(out, key=lambda x: (x['room'] or '~', x['name']))

    def light(self, lid):
        got = self.call('GET', f'/clip/v2/resource/light/{light_id(lid)}')
        if not got:
            raise HueError('refused', 'The bridge has no such light any more.')
        l = got[0]
        xy = (l.get('color') or {}).get('xy')
        return {'on': l['on']['on'], 'brightness': (l.get('dimming') or {}).get('brightness') or 0.0, 'color': 'color' in l,
                'xy': (xy['x'], xy['y']) if xy else None, 'white': 'color_temperature' in l,
                'low': (l.get('dimming') or {}).get('min_dim_level') or STEP}

    def set(self, lid, on=True, brightness=None, xy=None, mirek=None, ms=0):
        body = {'on': {'on': on}}
        if on and brightness is not None:
            body['dimming'] = {'brightness': round(brightness, 2)}
        if on and xy:
            body['color'] = {'xy': {'x': round(xy[0], 4), 'y': round(xy[1], 4)}}
        elif on and mirek:
            body['color_temperature'] = {'mirek': int(mirek)}
        body['dynamics'] = {'duration': int(max(0, min(ms, 6000000)))}
        self.call('PUT', f'/clip/v2/resource/light/{light_id(lid)}', body)


def light_id(v):
    """A light's own id and nothing else, since it goes into the address."""
    if not isinstance(v, str) or not re.fullmatch(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}', v):
        raise HueError('refused', 'That isn\'t a light\'s id: use one from the list of lights.')
    return v


def shown(level):
    """The nearest brightness a light can show, never dark for a level above 0."""
    return max(1, round(level / STEP)) * STEP if level > 0 else 0.0


def mirek(xy):
    """The nearest white for a light with no color (McCamy's approximation), within what Hue whites do."""
    n = (xy[0] - 0.3320) / (0.1858 - xy[1])
    k = 449 * n ** 3 + 3525 * n ** 2 + 6823.3 * n + 5520.33
    return int(max(153, min(454, 1e6 / k))) if k > 0 else 454
