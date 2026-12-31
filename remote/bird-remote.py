#!/usr/bin/env python3
"""
The remote mic: a Pi Zero 2 W or Zero W with a USB mic, sending its sound over the home network to the Pi it's paired with
(../pi/mic_remote.py has the other end, and what goes over the line). Standard library, arecord and openssl.

- The first Pi to claim it is its owner. Only that Pi gets sound, over TLS. Writing the card again frees it.
- The mic is open only while the owner listens. Sound is kept for a few seconds, for a gap in the Wi-Fi, never on the card.
"""
import collections, hashlib, hmac, ipaddress, json, os, re, socket, ssl, struct, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mic_cards import arecord, find

VERSION = '0.2.0'
PORT = 47811
RATE = 48000
JSON, SOUND = 0, 1
CHUNK = RATE // 5 * 2       # 0.2 s
OFFERS = ['sound']         # what a Pi can get from it
KEEP = 50                   # chunks waiting for the network: 10 s
SAY_S = 10
HOME = [ipaddress.ip_network(n) for n in ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
KEY = re.compile(r'^[0-9a-f]{64}$')


def at_home(address):
    """The service file says the same to the kernel, but a Zero W's kernel may not manage it."""
    return any(ipaddress.ip_address(address) in n for n in HOME)


def log(*a):
    print(*a, flush=True)


class Home:
    """What it keeps on the card: its own certificate, and a hash of its owner's key."""

    def __init__(self, folder):
        self.cert, self.key, self.owner = (os.path.join(folder, n) for n in ('cert.pem', 'key.pem', 'owner'))
        self.lock = threading.Lock()
        if not (os.path.exists(self.cert) and os.path.exists(self.key)):
            # Each part to its own file and then renamed: a power cut in between leaves nothing half made.
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
                            '-days', '36500', '-subj', '/CN=bird-remote', '-keyout', self.key + '.part', '-out', self.cert + '.part'],
                           check=True, capture_output=True)
            for p in (self.key, self.cert):
                write(p, None)

    def claimed(self):
        try:
            with open(self.owner) as f:
                return f.read().strip()
        except FileNotFoundError:
            return ''

    def is_owner(self, key):
        return hmac.compare_digest(self.claimed() or '-', digest(key))

    def claim(self, key):
        """True when the one with this key is the owner, now or already."""
        with self.lock:
            if not self.claimed():
                write(self.owner, digest(key))
            return self.is_owner(key)

    def release(self):
        with self.lock:
            os.unlink(self.owner)


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def write(path, text):
    """Whole or not at all, through a power cut. With no text, what is in path.part already."""
    with open(path + '.part', 'a' if text is None else 'w') as f:
        f.write(text or '')
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + '.part', path)
    d = os.open(os.path.dirname(path), os.O_RDONLY)
    os.fsync(d)
    os.close(d)


def frame(kind, body):
    return struct.pack('>BI', kind, len(body)) + body


def first_number(path, pattern):
    try:
        with open(path) as f:
            m = re.search(pattern, f.read(), re.M)
        return float(m.group(1)) if m else None
    except OSError:
        return None


class Talk:
    """One owner listening: the mic's thread puts sound in, the line's thread sends it."""

    def __init__(self, sock, command=arecord, card=find):
        self.sock, self.command, self.card = sock, command, card
        self.waiting, self.more = collections.deque(), threading.Condition()
        self.lost, self.error, self.proc, self.over = 0, None, None, False

    def about(self):
        a = {'version': VERSION, 'name': socket.gethostname(), 'mic_error': self.error, 'lost_s': round(self.lost * CHUNK / RATE / 2, 1),
             'load': round(os.getloadavg()[0], 2), 'up_s': int(time.monotonic())}
        t = first_number('/sys/class/thermal/thermal_zone0/temp', r'^(\d+)')
        a['temp_c'] = t and round(t / 1000)
        a['wifi_dbm'] = first_number('/proc/net/wireless', r'^\s*wl\w*:\s+\S+\s+\S+\s+(-\d+)')
        return a

    def put(self, chunk):
        with self.more:
            if len(self.waiting) >= KEEP:
                self.waiting.popleft()
                self.lost += 1
            self.waiting.append(chunk)
            self.more.notify()

    def mic(self):
        while not self.over:
            card = self.card()
            if not card:
                self.error = 'no USB mic'
                time.sleep(2)
                continue
            p = self.proc = subprocess.Popen(self.command(card, RATE), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if self.over:
                p.terminate()
            while True:
                b = p.stdout.read(CHUNK)
                if len(b) < CHUNK:
                    break
                self.error = None
                self.put(b)
            why = p.stderr.read().decode(errors='replace').strip().splitlines()
            p.wait()
            if not self.over:
                self.error = why[-1][:160] if why else 'the mic stopped'
                log('mic:', self.error)
                time.sleep(2)

    def run(self):
        t = threading.Thread(target=self.mic, daemon=True)
        t.start()
        try:
            self.sock.sendall(frame(JSON, json.dumps(self.about()).encode()))
            said = time.monotonic()
            while not self.over:
                with self.more:
                    self.more.wait_for(lambda: self.waiting or self.over, timeout=1)
                    chunk = self.waiting.popleft() if self.waiting else None
                if chunk:
                    self.sock.sendall(frame(SOUND, chunk))
                if time.monotonic() - said >= SAY_S:
                    said = time.monotonic()
                    self.sock.sendall(frame(JSON, json.dumps(self.about()).encode()))
        except OSError as e:
            log('line ended:', type(e).__name__)
        finally:
            self.stop()
            t.join(5)

    def stop(self):
        self.over = True
        if self.proc:
            self.proc.terminate()
        with self.more:
            self.more.notify_all()


class Remote:
    def __init__(self, folder, talk=Talk):
        self.home, self.talk = Home(folder), talk
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self.ctx.load_cert_chain(self.home.cert, self.home.key)
        self.places = threading.Semaphore(6)   # callers at once
        self.lock, self.talking = threading.Lock(), None

    def serve(self, port=PORT, ready=lambda port: None):
        s = socket.create_server(('0.0.0.0', port))
        ready(s.getsockname()[1])
        while True:
            c, (address, _) = s.accept()
            if at_home(address) and self.places.acquire(blocking=False):
                threading.Thread(target=self.caller, args=(c,), daemon=True).start()
            else:
                c.close()

    def caller(self, raw):
        try:
            with raw:
                raw.settimeout(10)
                with self.ctx.wrap_socket(raw, server_side=True) as sock:
                    self.answer(sock)
        except (OSError, ValueError):
            pass
        finally:
            self.places.release()

    def answer(self, sock):
        line = b''
        end = time.monotonic() + 10
        while not line.endswith(b'\n'):
            b = sock.recv(1024)
            line += b
            if not b or len(line) > 1024 or time.monotonic() > end:
                return
        a = json.loads(line)
        op, key = (a.get('op'), a.get('key')) if isinstance(a, dict) else (None, None)
        say = lambda **x: sock.sendall(frame(JSON, json.dumps(x).encode()))
        about = {'name': socket.gethostname(), 'version': VERSION, 'offers': OFFERS}
        if op == 'who':
            return say(**about, claimed=bool(self.home.claimed()))
        if op not in ('claim', 'listen', 'release') or not isinstance(key, str) or not KEY.match(key):
            return say(error='bad_request')
        if op == 'claim':
            if not self.home.claim(key):
                return say(error='taken')
            log('claimed')
            return say(**about, claimed=True)
        if not self.home.is_owner(key):
            return say(error='taken' if self.home.claimed() else 'not_claimed')
        if op == 'release':
            self.home.release()
            self.hang_up()
            log('released')
            return say(**about, claimed=False)
        # The owner's newest line is the one that counts: after a break the old one may look alive for a while.
        sock.settimeout(15)
        t = self.talk(sock)
        with self.lock:
            old, self.talking = self.talking, t
        if old:
            old.stop()
        log('listening')
        t.run()

    def hang_up(self):
        with self.lock:
            if self.talking:
                self.talking.stop()


if __name__ == '__main__':
    Remote(os.environ.get('STATE_DIRECTORY') or sys.exit('STATE_DIRECTORY is not set')).serve()
