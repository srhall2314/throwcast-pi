"""
sound: what the alarm plays and where. Finds a USB speaker by itself, plays WAV files in a loop at a volume that can
change as it goes, and mixes in a second sound. Uses aplay (alsa-utils); no numpy, no network.
"""
import array, glob, math, os, re, struct, subprocess, threading, time, wave

RATE = 44100
BLOCK = RATE // 10
BUILT_IN = {  # notes {Hz, seconds, loudness}, the Pi's own chimes, then a rest before they repeat
    'soft': ([(659.3, 0.7, 0.6), (523.3, 1.1, 0.6)], 4.0),
    'chime': ([(1318.5, 0.45, 0.8), (1046.5, 0.9, 0.8)], 2.0),
    'alert': ([(880, 0.16, 0.9), (0, 0.08, 0), (880, 0.16, 0.9), (0, 0.08, 0), (880, 0.16, 0.9)], 0.9),
}
QUIETEST_DB = 40      # volume 0-100 is this many dB, evenly: each step sounds like the same step


def gain(volume):
    return 0.0 if volume <= 0 else 10 ** (-(100 - min(100, volume)) / 100 * QUIETEST_DB / 20)


# ---- the speaker

def speaker(asound='/proc/asound', drm='/sys/class/drm'):
    """{device, card, kind} to play on: a USB speaker first (the first card with an output), then a monitor that's
    plugged in. None: nothing to play on. Cards go by name; their numbers change between starts."""
    cards = []
    for c in sorted(glob.glob(os.path.join(asound, 'card[0-9]*')), key=lambda p: int(re.sub(r'\D', '', os.path.basename(p)))):
        if not glob.glob(os.path.join(c, 'pcm*p')):
            continue
        try:
            with open(os.path.join(c, 'id')) as f:
                cards.append((f.read().strip(), os.path.exists(os.path.join(c, 'usbid'))))
        except OSError:
            continue
    for name, usb in cards:
        if usb:
            return {'device': f'plughw:CARD={name},DEV=0', 'card': name, 'kind': 'usb'}
    for name, _ in cards:
        m = re.fullmatch(r'vc4hdmi(\d)?', name)
        if not m:
            continue
        for st in glob.glob(os.path.join(drm, f'card*-HDMI-A-{int(m[1] or 0) + 1}', 'status')):
            try:
                with open(st) as f:
                    if f.read().strip() == 'connected':
                        return {'device': f'plughw:CARD={name},DEV=0', 'card': name, 'kind': 'hdmi'}
            except OSError:
                pass
    return None


SPEAKER_LEVEL = 50  # the speaker's own volume, %: cheap USB speakers hiss and crackle at the top of theirs


def speaker_level(card, level=SPEAKER_LEVEL, run=subprocess.run):
    """The speaker's own volume, set the same every time so the clock's volume means the same; the default leaves room
    below the top, where cheap USB speakers hiss and crackle. Speakers without a control: nothing."""
    try:
        out = run(['amixer', '-c', card, 'scontrols'], capture_output=True, text=True, timeout=5).stdout
        for name in re.findall(r"Simple mixer control '([^']+)',0", out):
            if re.search(r'mic|capture|input|gain', name, re.I):
                continue
            run(['amixer', '-q', '-c', card, 'sset', name, f'{int(level)}%', 'unmute'], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


# ---- the sounds

def notes(name):
    """A built-in sound with its rest, as mono 16-bit samples."""
    seq, rest = BUILT_IN[name]
    out = array.array('h')
    for hz, secs, loud in seq:
        for i in range(int(secs * RATE)):
            t = i / RATE
            v = 0 if hz == 0 else math.sin(2 * math.pi * hz * t) * min(1.0, t / 0.008) * math.exp(-3.2 * t / secs) * loud
            out.append(int(v * 0.9 * 32767))
    out.extend([0] * int(rest * RATE))
    return out


def read_wav(path, max_s=600):
    """A WAV as mono 16-bit at RATE, its loudness evened out. ValueError when it isn't one we can play."""
    try:
        with wave.open(path, 'rb') as w:
            ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            if width != 2 or ch not in (1, 2) or not 8000 <= rate <= 96000:
                raise ValueError('It must be a 16-bit WAV, mono or stereo, 8 to 96 kHz (or an MP3).')
            x = array.array('h', w.readframes(min(n, max_s * rate)))
    except (wave.Error, EOFError, struct.error) as e:
        raise ValueError(f'It isn\'t a WAV file this clock can read ({e}).')
    except OSError as e:
        raise ValueError(f'It can\'t be read ({e.strerror}).')
    if ch == 2:
        x = array.array('h', ((a + b) >> 1 for a, b in zip(x[::2], x[1::2])))
    if rate != RATE:
        step, last = rate / RATE, len(x) - 1
        x = array.array('h', (x[min(last, int(i * step))] for i in range(int(len(x) / step))))
    if len(x) < RATE // 2:
        raise ValueError('It\'s shorter than half a second.')
    return x


def evened(x):
    """Louder or softer to a common level: the loudest tenth of a second near the top, without clipping."""
    peak = max(max(x), -min(x)) or 1
    blocks = [math.sqrt(sum(v * v for v in x[i:i + BLOCK:8]) / (len(x[i:i + BLOCK:8]) or 1)) for i in range(0, len(x), BLOCK)]
    loud = max(blocks) or 1
    k = min(32000 / peak, 9000 / loud)
    if peak < 60:
        raise ValueError('It\'s silent.')
    return array.array('h', (int(v * k) for v in x))


def loop_ends(x, s=0.5):
    """The end faded into the start over s seconds, so a loop has no click."""
    n = min(int(s * RATE), len(x) // 4)
    head = array.array('h', (int(x[-n + i] * (1 - i / n) + x[i] * (i / n)) for i in range(n)))
    return head + x[n:-n]


def write_wav(path, x):
    with wave.open(path + '.part', 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(x.tobytes())
    os.replace(path + '.part', path)


class Player:
    """One stream to the speaker while anything sounds. play() sets what's wanted, as often as you like; a volume glides
    to its new value over a tenth of a second. A speaker that's busy or unplugged is tried again each second."""

    def __init__(self, load, find=speaker, popen=subprocess.Popen, log=print, sleep=time.sleep):
        """load(name): a sound's samples, or raises. The caller falls back to a built-in sound."""
        self.load, self.find, self.popen, self.log, self.sleep = load, find, popen, log, sleep
        self.lock = threading.Lock()
        self.want = {}          # slot: (sound, volume)
        self.voices = {}        # slot: [sound, samples, position, gain]
        self.thread = None
        self.error = None       # why nothing is heard now
        self.heard_at = 0       # when sound last went out
        self.level = SPEAKER_LEVEL  # the speaker's own volume, %

    def play(self, slot, sound, volume):
        with self.lock:
            self.want[slot] = (sound, volume)
            if not self.thread:
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def stop(self, slot=None):
        with self.lock:
            if slot is None:
                self.want.clear()
            else:
                self.want.pop(slot, None)

    @property
    def playing(self):
        return bool(self.want)

    def block(self):
        """The next tenth of a second, mixed; None when all is quiet and wanted to be."""
        with self.lock:
            want = dict(self.want)
        for slot, (sound, _) in want.items():
            v = self.voices.get(slot)
            if not v or v[0] != sound:
                self.voices[slot] = [sound, self.load(sound), 0, 0.0]
        out = None
        for slot, v in list(self.voices.items()):
            _, x, pos, g0 = v
            g1 = gain(want[slot][1]) if slot in want else 0.0
            if slot not in want and g0 == 0:
                del self.voices[slot]
                continue
            part = x[pos:pos + BLOCK]
            while len(part) < BLOCK:
                part.extend(x[:BLOCK - len(part)])
            v[2], v[3] = (pos + BLOCK) % len(x), g1
            step = (g1 - g0) / BLOCK
            mine = [s * (g0 + step * i) for i, s in enumerate(part)]
            out = mine if out is None else [a + b for a, b in zip(out, mine)]
        return None if out is None else array.array('h', (-32767 if s < -32767 else 32767 if s > 32767 else int(s) for s in out))

    def run(self):
        proc, sent = None, 0
        try:
            while True:
                with self.lock:
                    if not self.want and not any(v[3] for v in self.voices.values()):
                        self.voices.clear()
                        self.thread = None
                        return
                if proc is None:
                    where = self.find()
                    if not where:
                        self.failed('No speaker is plugged in.')
                        continue
                    speaker_level(where['card'], self.level)
                    proc = self.popen(['aplay', '-q', '-D', where['device'], '-t', 'raw', '-f', 'S16_LE', '-c', '1', '-r', str(RATE),
                                       '--buffer-time=400000'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    sent = 0
                data = self.block()
                if data is None:
                    continue
                try:
                    proc.stdin.write(data.tobytes())
                    proc.stdin.flush()
                    sent += 1
                    if sent > 10:  # more than its pipe and buffer hold: the speaker is really taking it
                        self.heard_at, self.error = time.time(), None
                except (BrokenPipeError, OSError):
                    why = (proc.stderr.read() or b'').decode(errors='replace').strip().splitlines()
                    proc.wait()
                    proc = None
                    self.failed(f'The speaker didn\'t play: {why[-1][:120] if why else "it stopped"}.')
        except Exception as e:
            self.log('player:', type(e).__name__, str(e)[:200])
            self.error = 'The sound stopped with an error.'
            with self.lock:
                self.thread = None
                self.voices.clear()
        finally:
            if proc:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=3)
                except (OSError, subprocess.SubprocessError):
                    proc.kill()

    def failed(self, why):
        if self.error != why:
            self.log('player:', why)
        self.error = why
        self.sleep(1)
