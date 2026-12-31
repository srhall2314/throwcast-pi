"""
The mic: the Pi's own service opens it and shares it (sense_mic.py on the Pi), whichever one its owner chose. The registry
says where to connect (tc.sense/mic). This keeps the latest few seconds, at the model's rate. Sound stays in this memory
and is overwritten; nothing here writes or sends it.
"""
import json, socket, struct, threading, time

import numpy as np

RATE = 48000
JSON, SOUND = 0, 1
# A mic with a broken cable sent one sample over and over (94% the same as the one before) while all else looked right.
STUCK, STUCK_S = 0.9, 60


def lowpass(taps=95, cut=1 / 6 * 0.94):
    """Windowed sinc for 48 kHz up by 2, down by 3 to 32 kHz: passes to about 15 kHz, scaled for the zeros put in."""
    n = np.arange(taps) - (taps - 1) / 2
    h = 2 * cut * np.sinc(2 * cut * n) * np.kaiser(taps, 7.0)
    return (2 * h / h.sum()).astype(np.float32)


LOWPASS = lowpass()


def to_32k(x):
    """48 kHz float32 to 32 kHz."""
    up = np.zeros(len(x) * 2, dtype=np.float32)
    up[::2] = x
    return np.convolve(up, LOWPASS, mode='same')[::3].astype(np.float32)


class Mic:
    """Keeps the last `seconds` of sound, from a thread. latest(n) gives the newest n samples at 48 kHz, once each.
    where(): the value of tc.sense/mic, or None."""

    def __init__(self, where=lambda: None, seconds=6, log=print):
        self.where, self.log = where, log
        self.buf = np.zeros(seconds * RATE, dtype=np.float32)
        self.total, self.lock = 0, threading.Lock()
        self.source, self.hz = None, None      # "pi" or "remote", and the most the mic itself records at, when known
        self.error, self.peak, self.clipped_at = 'starting', 0.0, 0
        self.stopping, self.news, self.sock = False, threading.Event(), None
        self.fresh()

    def fresh(self):
        self.stuck, self.same, self.counted = False, 0, 0

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stopping = True
        self.news.set()
        s = self.sock
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def changed(self, v=None):
        """tc.sense/mic changed: there may be a mic now."""
        self.news.set()

    def run(self):
        while not self.stopping:
            self.news.clear()
            try:
                at = self.where()
            except Exception as e:   # the registry isn't up yet
                at = None
                self.log('mic: looking it up failed:', type(e).__name__)
            if not at or not at.get('ready') or not isinstance(at.get('socket'), str):
                self.source, self.error = None, 'no mic'
                self.news.wait(15)
                continue
            self.listen(at['socket'])
            if not self.stopping:
                self.log('mic:', self.error)
                time.sleep(2)

    def listen(self, path):
        """Until the Pi's mic service ends it, or restarts."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                self.sock = s
                s.connect(path)
                s.sendall(b'{"op": "listen"}\n')
                with s.makefile('rb') as f:
                    while not self.stopping:
                        head = f.read(5)
                        if len(head) < 5:
                            break
                        kind, n = struct.unpack('>BI', head)
                        if n > 1 << 20:
                            raise ValueError('that isn\'t the mic')
                        body = f.read(n)
                        if kind == SOUND:
                            self.add_bytes(body)
                        elif kind == JSON:
                            self.told(json.loads(body))
            self.error = 'the Pi\'s mic service stopped'
        except (OSError, ValueError, AttributeError) as e:
            self.error = f'the Pi\'s mic can\'t be reached ({type(e).__name__})'
        finally:
            self.sock = None

    def told(self, a):
        """The mic's state: another mic, or what's wrong with this one."""
        if a.get('mic') != self.source:
            self.fresh()
        self.source, self.hz = a.get('mic'), a.get('hz') if isinstance(a.get('hz'), int) else None
        self.error = str(a.get('ended') or a.get('error') or '')[:160] or None

    def add_bytes(self, b):
        x = np.frombuffer(b[:len(b) // 2 * 2], dtype=np.int16)
        self.same += int(np.count_nonzero(x[1:] == x[:-1]))
        self.counted += max(len(x) - 1, 0)
        if self.counted >= STUCK_S * RATE:
            self.stuck = self.same > STUCK * self.counted
            self.same = self.counted = 0
        self.add(x.astype(np.float32) / 32768)

    def add(self, x):
        with self.lock:
            n = len(self.buf)
            x = x[-n:]
            self.buf = np.concatenate((self.buf[len(x):], x))
            self.total += len(x)
            self.peak, self.error = float(np.abs(x).max()), None
            if self.peak > 0.99:
                self.clipped_at = time.time()

    def latest(self, n, after=0):
        """(the newest n samples, the count so far) when that is at least n and past `after`; else (None, count)."""
        with self.lock:
            if self.total < n or self.total < after:
                return None, self.total
            return self.buf[-n:].copy(), self.total
