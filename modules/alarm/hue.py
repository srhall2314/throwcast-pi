"""
hue: the owner's Philips Hue bridge over the home network (its local API, v2). Finds it, pairs by its button, lists its
lights and sets the chosen ones, each by its own id: never a room, a group or a scene, so nothing else changes.

The bridge's certificate is its own, signed by nobody a Pi knows. The one it shows while its button is pressed is kept,
and nothing else is talked to after that. The key and the certificate's fingerprint stay in this module's folder.
"""
import hashlib, http.client, ipaddress, json, re, socket, ssl, struct, threading, time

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


class Bridge:
    def __init__(self, path, write, ask=request, find=discover, sleep=time.sleep, now=time.monotonic):
        self.path, self.write, self.ask, self.find, self.sleep, self.now = path, write, ask, find, sleep, now
        self.lock = threading.Lock()
        self.looked = -1e9
        self.pairing_until = 0
        self.pair_error = None
        self.warning = None
        try:
            with open(path) as f:
                self.saved = json.load(f)
        except (OSError, ValueError):
            self.saved = {}

    @property
    def paired(self):
        return bool(self.saved.get('key'))

    # pairing: its round button lets us in for about 30 s after it's pressed, so we ask again and again meanwhile

    def pair(self, address=None, seconds=300):
        """Look for the bridge now, then ask for a key for a while in the background."""
        ips = [home_address(address)] if address else self.find()
        if not ips:
            raise HueError('offline', 'No Hue bridge answered on this network. Check that it has power and is on the same '
                           'network as this clock, or give its address (the Hue app: Settings, My Hue system).')
        with self.lock:
            busy = self.pairing_until > self.now()
            self.pairing_until, self.pair_error = self.now() + seconds, None
        if not busy:
            threading.Thread(target=self._pair, args=(ips,), daemon=True).start()
        return ips

    def pairing(self):
        return self.pairing_until > self.now()

    def _pair(self, ips):
        while self.pairing():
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
        _, a, fp = self.ask(ip, 'POST', '/api', {'devicetype': 'kyle#alarm-clock', 'generateclientkey': True})
        a = a[0] if isinstance(a, list) and a and isinstance(a[0], dict) else {}
        key = (a.get('success') or {}).get('username')
        if not key:
            return False  # error 101: the button hasn't been pressed
        _, c, _ = self.ask(ip, 'GET', '/api/config', None, None, fp)
        self.saved = {'ip': ip, 'key': key, 'cert': fp, 'id': str((c or {}).get('bridgeid') or '').lower()}
        self.write(self.path, json.dumps(self.saved))
        return True

    def forget(self):
        self.saved = {}
        self.write(self.path, '{}')

    # its lights

    def call(self, method, path, body=None):
        """An API call. A bridge that moved to another address is found again, at most once a minute."""
        if not self.paired:
            raise HueError('unpaired', 'No Hue bridge is paired: alarm.pair, then someone presses its button.')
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
            raise HueError('unpaired', 'The bridge no longer knows this clock: pair again (alarm.pair).')
        if code == 429 or code == 503:
            raise HueError('offline', 'The Hue bridge is busy.')
        errors = (a or {}).get('errors') if isinstance(a, dict) else None
        self.warning = str(errors[0].get('description'))[:160] if errors else None  # 207: the light may not have heard it
        if code >= 400 or a is None:
            raise HueError('refused', f'The bridge refused it (HTTP {code}{": " + str(errors[0].get("description"))[:120] if errors else ""}).')
        return a.get('data') or []

    def _moved(self):
        for ip in self.find():
            try:
                self.ask(ip, 'GET', '/api/config', None, None, self.saved['cert'])
            except HueError:
                continue
            if ip != self.saved['ip']:
                self.saved = {**self.saved, 'ip': ip}
                self.write(self.path, json.dumps(self.saved))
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
        raise HueError('refused', 'That isn\'t a light\'s id: alarm.lights lists them.')
    return v


def shown(level):
    """The nearest brightness a light can show, never dark for a level above 0."""
    return max(1, round(level / STEP)) * STEP if level > 0 else 0.0


def mirek(xy):
    """The nearest white for a light with no color (McCamy's approximation), within what Hue whites do."""
    n = (xy[0] - 0.3320) / (0.1858 - xy[1])
    k = 449 * n ** 3 + 3525 * n ** 2 + 6823.3 * n + 5520.33
    return int(max(153, min(454, 1e6 / k))) if k > 0 else 454
