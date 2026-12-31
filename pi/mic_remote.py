"""
A remote mic: a Pi Zero with a USB mic somewhere else in or around the house (../remote). This finds the ones on the home
network, claims one, and reads its sound. sense_mic.py uses it.

The first Pi to claim a remote is its owner until that Pi lets it go or the remote's card is written again. Both ends
keep what they need for that: the remote a hash of our key, we the key and the fingerprint of the remote's own
certificate, which is also its id. The key is only ever sent to that certificate.

What goes over the line: TLS. We send one JSON line. The remote answers with frames: a byte for the kind, four for the
length, then that many bytes. JSON is about the remote; SOUND is 48 kHz, 16 bits, one channel.
"""
import hashlib, json, re, secrets, socket, ssl, struct, threading, time

MDNS = ('224.0.0.251', 5353)
SERVICES = ('_sense-mic._tcp.local', '_bird-mic._tcp.local')   # a remote's name on the network; the second is the first card's
PORT = 47811
JSON, SOUND = 0, 1
LIMIT = 1 << 20
QUIET_S = 25     # the remote says something every 10 s, sound or not


class RemoteError(Exception):
    """code: offline (nothing there, or not answering), taken (another Pi's), refused."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def label(name):
    return b''.join(bytes([len(p)]) + p.encode() for p in name.split('.')[:2])


def question(name):
    return struct.pack('>6H', 0, 0, 1, 0, 0, 0) + label(name) + b'\x05local\0' + struct.pack('>2H', 12, 1)


def discover(wait=3):
    """Addresses that answer to one of SERVICES. A question from a port of our own gets its answer sent straight back to it."""
    seen, s = [], socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.3)
        end, asked = time.monotonic() + wait, -1e9
        while time.monotonic() < end:
            if time.monotonic() - asked > 1:
                asked = time.monotonic()
                for name in SERVICES:
                    s.sendto(question(name), MDNS)
            try:
                data, (ip, _) = s.recvfrom(9000)
            except socket.timeout:
                continue
            if len(data) > 2 and data[2] & 0x80 and any(label(n) in data for n in SERVICES) and ip not in seen:
                seen.append(ip)
    except OSError as e:
        raise RemoteError('offline', f'This Pi\'s network isn\'t ready ({e.strerror or e}).')
    finally:
        s.close()
    return seen


class Line:
    """One connection to a remote. pin: the fingerprint its certificate must have."""

    def __init__(self, address, pin=None, timeout=6, port=None):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # checked by its fingerprint instead
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        raw = None
        try:
            raw = socket.create_connection((address, port or PORT), timeout=timeout)
            self.sock = ctx.wrap_socket(raw)
            self.id = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        except OSError as e:
            if raw:
                raw.close()
            raise RemoteError('offline', f'The remote mic isn\'t answering ({type(e).__name__}).')
        if pin and self.id != pin:
            self.close()
            raise RemoteError('refused', 'What answers there isn\'t the remote mic that was paired.')

    def ask(self, **what):
        try:
            self.sock.sendall(json.dumps(what).encode() + b'\n')
        except OSError as e:
            raise RemoteError('offline', f'The remote mic went away ({type(e).__name__}).')
        kind, body = self.frame()
        try:
            a = json.loads(body) if kind == JSON else None
        except ValueError:
            a = None
        if not isinstance(a, dict):
            raise RemoteError('refused', 'What answers there isn\'t a remote mic.')
        if a.get('error'):
            code = 'taken' if a['error'] == 'taken' else 'refused'
            raise RemoteError(code, 'Another Pi has it. Unpair it there first, or write its card again.' if code == 'taken'
                               else 'The remote mic refused.')
        return a

    def frame(self):
        kind, n = struct.unpack('>BI', self.read(5))
        if n > LIMIT:
            raise RemoteError('refused', 'What answers there isn\'t a remote mic.')
        return kind, self.read(n)

    def read(self, n):
        b = bytearray()
        try:
            while len(b) < n:
                got = self.sock.recv(n - len(b))
                if not got:
                    raise RemoteError('offline', 'The remote mic closed the line.')
                b += got
        except OSError as e:
            raise RemoteError('offline', f'The remote mic went quiet ({type(e).__name__}).')
        return bytes(b)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # wakes a read() in another thread
        except OSError:
            pass
        self.sock.close()


class Remote:
    """The paired remote and the line to it. kept: {id, key, address, name}, or {} with none; save(kept) keeps it."""

    def __init__(self, kept, save, find=discover, line=Line):
        self.kept, self.save, self.find, self.line = kept, save, find, line
        self.lock, self.now = threading.Lock(), None
        self.about, self.connected_at, self.breaks = {}, None, 0

    def keep(self, k):
        self.save(k)
        self.kept = k

    def nearby(self):
        """The remotes that answer on this network: [{id, address, name, offers, state: yours, free or taken}]."""
        out = []
        for ip in self.find():
            try:
                l = self.line(ip)
                try:
                    a = l.ask(op='who')
                finally:
                    l.close()
            except RemoteError:
                continue
            offers = a.get('offers')
            offers = [x for x in offers if isinstance(x, str)][:8] if isinstance(offers, list) else ['sound']
            out.append({'id': l.id, 'address': ip, 'name': name_of(a), 'offers': offers, 'state': 'yours' if l.id == self.kept.get('id')
                        else 'taken' if a.get('claimed') else 'free'})
        return out

    def claim(self, address, id):
        """Make the remote with that id, at that address, ours."""
        l = self.line(address, id)
        try:
            key = self.kept['key'] if l.id == self.kept.get('id') else secrets.token_hex(32)
            a = l.ask(op='claim', key=key)
        finally:
            l.close()
        self.keep({'id': l.id, 'key': key, 'address': address, 'name': name_of(a)})

    def release(self):
        """Give it back, so another Pi can claim it. RemoteError when it can't be reached: it's still ours then."""
        l = self.reach()
        try:
            l.ask(op='release', key=self.kept.get('key', ''))
        finally:
            l.close()
        self.keep({})

    def reach(self):
        """A line to the paired remote: where it was last, else wherever it is on the network now."""
        k = self.kept
        if not k:
            raise RemoteError('refused', 'No remote mic is paired.')
        try:
            return self.line(k['address'], k['id'])
        except RemoteError as e:
            why = e
        for ip in self.find():
            if ip == k['address']:
                continue
            try:
                l = self.line(ip, k['id'])
            except RemoteError:
                continue
            if self.kept is k:
                self.keep({**k, 'address': ip})
            return l
        raise why

    def listen(self, sound, failed, wanted=lambda: True):
        """Hand its sound to sound(bytes) until the line breaks, hang_up(), or nobody wants it. Why it ended."""
        l = None
        try:
            l = self.reach()
            with self.lock:
                self.now = l
            if not wanted():
                return 'not wanted'
            l.sock.settimeout(QUIET_S)
            self.told(l.ask(op='listen', key=self.kept.get('key', '')), failed)
            self.connected_at = time.time()
            while wanted():
                kind, body = l.frame()
                if kind == SOUND:
                    sound(body)
                elif kind == JSON:
                    try:
                        self.told(json.loads(body), failed)
                    except ValueError:
                        pass
            return 'not wanted'
        except RemoteError as e:
            if self.connected_at and wanted():
                self.breaks += 1
            return str(e)
        finally:
            with self.lock:
                self.now = None
            self.connected_at = None
            if l:
                l.close()

    def told(self, a, failed):
        if isinstance(a, dict):
            self.about = a
            if a.get('mic_error'):
                failed(f'the remote says: {str(a["mic_error"])[:160]}')

    def hang_up(self):
        with self.lock:
            if self.now:
                self.now.close()

    def health(self):
        """What the owner's AI may want to know about it."""
        out = {}
        for k, high in (('wifi_dbm', 0), ('temp_c', 150), ('load', 99), ('up_s', 1e10), ('lost_s', 1e9)):
            v = self.about.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v <= high:
                out[k] = v
        if self.connected_at:
            out['since'] = time.strftime('%Y-%m-%d %H:%M', time.localtime(self.connected_at))
        out['breaks'] = self.breaks
        return out


def name_of(a):
    return re.sub(r'[^A-Za-z0-9 _.-]', '', str(a.get('name') or ''))[:40].strip() or 'remote-mic'
