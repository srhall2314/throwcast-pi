"""
The mic: finds it, reads it with arecord, and hands over the latest few seconds at the model's rate. Sound stays in
this memory and is overwritten; nothing here writes or sends it.
"""
import glob, os, re, subprocess, threading, time

import numpy as np

RATE = 48000


def find(want=None, asound='/proc/asound'):
    """The ALSA card to listen with, by name (numbers change between boots): the one asked for, else the first USB card
    that records at 44.1 kHz or more. A remote control's 16 kHz voice mic can't hear most birdsong, so it's passed over."""
    for card in sorted(glob.glob(os.path.join(asound, 'card[0-9]*')), key=lambda p: int(p.rsplit('card', 1)[1])):
        try:
            with open(os.path.join(card, 'id')) as f:
                name = f.read().strip()
        except OSError:
            continue
        if not glob.glob(os.path.join(card, 'pcm*c')):
            continue
        if want:
            if name == want:
                return name
            continue
        if not os.path.exists(os.path.join(card, 'usbid')):
            continue
        rates = []
        for s in glob.glob(os.path.join(card, 'stream*')):
            with open(s) as f:
                capture = f.read().partition('Capture:')[2].partition('Playback:')[0]
            for line in re.findall(r'Rates:(.*)', capture):
                rates += [int(x) for x in re.findall(r'\d+', line)]
        if rates and max(rates) >= 44100:
            return name
    return None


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
    """Keeps the last `seconds` of sound, from a thread. latest(n) gives the newest n samples at 48 kHz, once each."""

    def __init__(self, want=None, gain=None, seconds=6, log=print):
        self.want, self.gain, self.log = want, gain, log
        self.buf = np.zeros(seconds * RATE, dtype=np.float32)
        self.total, self.lock = 0, threading.Lock()
        self.card, self.error, self.peak, self.clipped_at = None, 'starting', 0.0, 0
        self.proc, self.stopping = None, False

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stopping = True
        if self.proc:
            self.proc.terminate()

    def run(self):
        while not self.stopping:
            card = find(self.want)
            if not card:
                self.card, self.error = None, 'no mic'
                time.sleep(5)
                continue
            self.record(card)
            time.sleep(2)

    def record(self, card):
        if self.gain is not None:
            subprocess.run(['amixer', '-q', '-c', card, 'sset', 'Mic', f'{round(self.gain)}%', 'cap'], capture_output=True)
        p = self.proc = subprocess.Popen(['arecord', '-q', '-D', f'plughw:CARD={card},DEV=0', '-f', 'S16_LE', '-r', str(RATE), '-c', '1',
                                          '-t', 'raw', '--buffer-time=500000'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.card = card
        while True:
            b = p.stdout.read(RATE // 5 * 2)
            if len(b) < 2:
                break
            self.add(np.frombuffer(b[:len(b) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768)
        why = p.stderr.read().decode(errors='replace').strip().splitlines()
        p.wait()
        self.error = (why[-1][:160] if why else 'the mic stopped')
        if not self.stopping:
            self.log('mic:', self.error)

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
