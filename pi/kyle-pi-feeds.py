#!/usr/bin/env python3
"""
kyle-pi-feeds: the Pi's mic and camera feeds (0.9), run by kyle-pi-helper in a live session, one process per feed.

The helper is standard library only; this runs in its own venv (/usr/local/share/kyle-pi/feeds/venv, made by
install.sh) because it needs numpy, OpenCV and sherpa-onnx. The helper starts it, reads JSON lines from its stdout,
and stops it (SIGTERM) for mute or the session's end. Audio and frames never leave this process: only text, levels
and counts come out.

  kyle-pi-feeds mic [--socket PATH | --file speech.wav] [--models DIR]
    {"ready": "<engine>"}                       once the model is loaded and the mic is open
                                                (sense_mic.py has it, and shares it with the Pi's modules)
    {"level": 0.42}                             about 12 times a second, 0..1 (-60..-20 dBFS, as Kyle Screens on a Mac)
    {"line": "text", "start": s, "end": s}      a finished line; seconds since {"ready"}
    {"error": "...", "state": "unavailable"}    and it exits

  Speech to text on the Pi itself: Silero VAD cuts the audio into utterances, Moonshine tiny (English, int8)
  writes each one, both through sherpa-onnx. A Pi 4 can't keep up with Whisper base in real time; Moonshine
  tiny is built for this (it costs time in proportion to the utterance, not a fixed 30 s window).

  kyle-pi-feeds camera [--device /dev/videoN | --file photo.jpg]
    {"ready": "<camera>"}
    {"room": {"people": n, "faces": n, "light": 0..1}}   every 10 s (OpenCV on the Pi; frames stay here)
    stdin "still <path>" -> {"still": "<path>", "bytes": n}  a JPEG from the camera now, at most 1280 px
    {"error": "...", "state": "unavailable"}

  kyle-pi-feeds publish --route JSON [--device /dev/videoN | --pattern]   (0.10, a live route's source; below)

  --file stands in for the device in tests (a WAV played at its own pace, a photo as every frame).
"""
import argparse, json, os, signal, socket, struct, subprocess, sys, threading, time, wave

MODELS = os.environ.get('KYLE_FEEDS_MODELS', '/usr/local/share/kyle-pi/feeds/models')
RATE = 16000
out_lock = threading.Lock()


def emit(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + '\n')
        sys.stdout.flush()


def fail(message, state='unavailable'):
    emit({'error': message, 'state': state})
    os._exit(1)  # from any thread


# ---- mic

class Level:
    """The mic's loudness for the screen's bars: RMS to dBFS, -60..-20 to 0..1, quick up and slow down, 12 a second."""

    def __init__(self):
        self.smooth, self.last = 0.0, 0.0

    def measure(self, samples, np, now=None):
        if not len(samples):
            return None
        rms = float(np.sqrt(np.mean(np.square(samples))))
        db = 20 * np.log10(max(rms, 1e-7))
        v = min(1.0, max(0.0, (db + 60) / 40))
        self.smooth = self.smooth * 0.4 + v * 0.6 if v > self.smooth else self.smooth * 0.75 + v * 0.25
        now = time.monotonic() if now is None else now
        if now - self.last < 1 / 12:
            return None
        self.last = now
        return round(self.smooth, 3)


def wav_chunks(path, np, chunk):
    """A WAV file as float32 mono 16 kHz chunks, at the pace it would be spoken, then a second of quiet."""
    with wave.open(path, 'rb') as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        fail(f'{os.path.basename(path)}: only 16-bit WAV files.')
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if rate != RATE:
        a = np.interp(np.arange(0, len(a), rate / RATE), np.arange(len(a)), a).astype(np.float32)
    a = np.concatenate([a, np.zeros(RATE, dtype=np.float32)])
    start = time.monotonic()
    for i in range(0, len(a), chunk):
        yield a[i:i + chunk]
        # Real time, so levels and lines come out as they would from a mic.
        wait = start + (i + chunk) / RATE - time.monotonic()
        if wait > 0:
            time.sleep(wait)


def lowpass(np, taps=63, cut=1 / 6 * 0.9):
    n = np.arange(taps) - (taps - 1) / 2
    h = 2 * cut * np.sinc(2 * cut * n) * np.kaiser(taps, 6.0)
    return (h / h.sum()).astype(np.float32)


class Third:
    """48 kHz to 16 kHz, a piece at a time: what's too high for 16 kHz goes, then every third sample."""

    def __init__(self, np):
        self.np, self.h = np, lowpass(np)
        self.tail = np.zeros(len(self.h) - 1, dtype=np.float32)
        self.skip = 0

    def take(self, x):
        x = self.np.concatenate((self.tail, x))
        self.tail = x[-(len(self.h) - 1):]
        y = self.np.convolve(x, self.h, mode='valid')
        out = y[self.skip::3]
        self.skip = (self.skip - len(y)) % 3
        return out.astype(self.np.float32)


NO_MIC = 15   # s without a working mic before it's said


def shared_chunks(path, np, restarts=5):
    """The Pi's shared mic (sense_mic.py): 48 kHz there, 16 kHz float32 here. Ends with fail() when there's no mic, or
    live listening isn't allowed on it."""
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    tries = 0
    while True:
        third, began, wrong = Third(np), time.time(), 'The Pi\'s mic service isn\'t answering.'
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(NO_MIC)
                s.connect(path)
                s.sendall(b'{"op": "listen"}\n')
                with s.makefile('rb') as f:
                    heard = time.time()
                    while True:
                        kind, n = struct.unpack('>BI', f.read(5))
                        body = f.read(n)
                        if kind == 1:
                            heard = time.time()
                            yield third.take(np.frombuffer(body, dtype=np.int16).astype(np.float32) / 32768)
                            continue
                        said = json.loads(body)
                        if said.get('ended'):
                            fail(said['ended'])
                        if said.get('error'):
                            wrong = f'The mic isn\'t working: {said["error"]}.'
                            if said['error'] == 'no mic':
                                fail('This Pi has no mic now.')
                        if time.time() - heard > NO_MIC:
                            raise OSError
        except (OSError, struct.error, ValueError):
            pass
        tries = 1 if time.time() - began > 60 else tries + 1
        if tries > restarts:
            fail(wrong)
        emit({'log': f'mic: {wrong} Trying again'})
        time.sleep(0.5)


def recognizer(models):
    import sherpa_onnx
    m = os.path.join(models, 'sherpa-onnx-moonshine-tiny-en-int8')
    vad_model = os.path.join(models, 'silero_vad.onnx')
    for f in (m, vad_model):
        if not os.path.exists(f):
            fail(f'The speech model isn\'t installed ({f}).')
    threads = max(1, min(4, os.cpu_count() or 1))
    asr = sherpa_onnx.OfflineRecognizer.from_moonshine(
        preprocessor=f'{m}/preprocess.onnx', encoder=f'{m}/encode.int8.onnx',
        uncached_decoder=f'{m}/uncached_decode.int8.onnx', cached_decoder=f'{m}/cached_decode.int8.onnx',
        tokens=f'{m}/tokens.txt', num_threads=threads)
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = vad_model
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = 0.5
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = 20
    cfg.sample_rate = RATE
    cfg.num_threads = 1
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
    return asr, vad, 'Moonshine tiny (sherpa-onnx)'


class Ring:
    """The last `size` samples, by absolute position (samples since the start)."""

    def __init__(self, size, np):
        self.np, self.size, self.buf, self.end = np, size, np.zeros(size, dtype=np.float32), 0

    def add(self, a):
        self.end += max(0, len(a) - self.size)  # more than the ring holds: only its last part is kept
        a = a[-self.size:]
        i = self.end % self.size
        first = min(len(a), self.size - i)
        self.buf[i:i + first] = a[:first]
        self.buf[:len(a) - first] = a[first:]
        self.end += len(a)

    def start(self):
        return max(0, self.end - self.size)

    def span(self, a, b):
        """Samples [a, b), clipped to what's kept."""
        a, b = max(a, self.start()), min(b, self.end)
        if b <= a:
            return self.np.zeros(0, dtype=self.np.float32)
        i, j = a % self.size, b % self.size
        return self.buf[i:j].copy() if i < j else self.np.concatenate([self.buf[i:], self.buf[:j]])


def mic(args):
    import numpy as np
    asr, vad, engine = recognizer(args.models)
    window = 512  # what Silero takes at 16 kHz
    chunk = RATE // 20  # 50 ms reads
    source = wav_chunks(args.file, np, chunk) if args.file else shared_chunks(args.socket, np)
    level = Level()
    pending = np.zeros(0, dtype=np.float32)
    heard = 0  # samples so far, for line times
    # The last 30 s of audio, so each line starts 0.3 s before the VAD said speech began: Silero clips first words.
    # A ring, written in place (review C22: a 30 s array copied 20 times a second was about 38 MB/s).
    PRE = int(0.3 * RATE)
    history = Ring(30 * RATE, np)

    def with_onset(seg):
        samples = np.array(seg.samples, dtype=np.float32)
        a = max(seg.start - PRE, history.start())
        pre = history.span(a, seg.start) if seg.start > a else np.zeros(0, dtype=np.float32)
        return a, np.concatenate([pre, samples])
    emit({'ready': engine})
    lines = []
    busy = [0]  # lines queued or being written
    lock = threading.Condition()

    # Writing a line takes a while on a Pi; a thread does it, so levels and the VAD keep up with the mic.
    def write():
        while True:
            with lock:
                while not lines:
                    lock.wait()
                start, samples = lines.pop(0)
            s = asr.create_stream()
            s.accept_waveform(RATE, samples)
            asr.decode_stream(s)
            text = s.result.text.strip()
            if text:
                emit({'line': text, 'start': round(start / RATE, 2), 'end': round((start + len(samples)) / RATE, 2)})
            with lock:
                busy[0] -= 1
    threading.Thread(target=write, daemon=True).start()

    for a in source:
        v = level.measure(a, np)
        if v is not None:
            emit({'level': v})
        pending = np.concatenate([pending, a])
        while len(pending) >= window:
            vad.accept_waveform(pending[:window])
            pending = pending[window:]
        heard += len(a)
        history.add(a)
        while not vad.empty():
            seg = vad.front
            with lock:
                lines.append(with_onset(seg))
                busy[0] += 1
                lock.notify()
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        with lock:
            lines.append(with_onset(seg))
            busy[0] += 1
            lock.notify()
        vad.pop()
    # A file: wait for its last lines, then end.
    while True:
        with lock:
            if not busy[0]:
                break
        time.sleep(0.1)
    emit({'done': True})


# ---- camera

def cascades(cv2):
    for d in [getattr(getattr(cv2, 'data', None), 'haarcascades', None), '/usr/share/opencv4/haarcascades', '/usr/share/opencv/haarcascades']:
        if d and os.path.exists(os.path.join(d, 'haarcascade_frontalface_default.xml')):
            return d
    return None


class Vision:
    """People, faces and light in a frame, on the Pi. Faces: Haar (frontal); people: HOG bodies or the face count."""

    def __init__(self, cv2):
        self.cv2 = cv2
        d = cascades(cv2) if hasattr(cv2, 'CascadeClassifier') else None
        self.faces = cv2.CascadeClassifier(os.path.join(d, 'haarcascade_frontalface_default.xml')) if d else None
        self.upper = cv2.CascadeClassifier(os.path.join(d, 'haarcascade_upperbody.xml')) if d and os.path.exists(os.path.join(d, 'haarcascade_upperbody.xml')) else None
        self.hog = None
        if hasattr(cv2, 'HOGDescriptor'):  # OpenCV 4 (Debian's); OpenCV 5 dropped it
            self.hog = cv2.HOGDescriptor()
            self.hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())

    def look(self, frame):
        cv2 = self.cv2
        h, w = frame.shape[:2]
        scale = 640 / w if w > 640 else 1
        small = cv2.resize(frame, (int(w * scale), int(h * scale))) if scale != 1 else frame
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        light = round(float(gray.mean()) / 255, 2)
        eq = cv2.equalizeHist(gray)
        faces = len(self.faces.detectMultiScale(eq, 1.1, 5, minSize=(24, 24))) if self.faces else 0
        uppers = len(self.upper.detectMultiScale(eq, 1.1, 4, minSize=(60, 60))) if self.upper else 0
        bodies = len(self.hog.detectMultiScale(small, winStride=(8, 8), padding=(8, 8), scale=1.05)[0]) if self.hog else 0
        return {'people': max(faces, uppers, bodies), 'faces': faces, 'light': light}


def jpeg(cv2, frame):
    h, w = frame.shape[:2]
    if max(h, w) > 1280:
        s = 1280 / max(h, w)
        frame = cv2.resize(frame, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, b = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 82])
    return b.tobytes() if ok else None


def camera(args):
    import cv2
    # One core: a look takes longer (about 1 s on a Pi 4, every 10 s) but never takes the cores Chromium needs.
    cv2.setNumThreads(1)
    vision = Vision(cv2)
    latest = {'frame': None}
    lock = threading.Lock()
    if args.file:
        frame = cv2.imread(args.file)
        if frame is None:
            fail(f'{args.file}: not a picture OpenCV can read.')
        latest['frame'] = frame
        name = os.path.basename(args.file)
    else:
        cap = cv2.VideoCapture(args.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            fail(f'The camera {args.device} didn\'t open (another program may hold it).')
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap.set(cv2.CAP_PROP_FPS, 5)
        ok, frame = cap.read()
        if not ok:
            fail('The camera gave no picture.')
        latest['frame'] = frame
        name = args.device

        # grab() keeps the camera's queue fresh without decoding; a frame is decoded only when it's wanted.
        def run():
            misses = 0
            while True:
                with lock:
                    ok = cap.grab()
                misses = 0 if ok else misses + 1
                if misses > 50:
                    fail('The camera went away.')
                time.sleep(0.05 if ok else 0.1)
        threading.Thread(target=run, daemon=True).start()

    def frame_now():
        if args.file:
            return latest['frame']
        with lock:
            ok, f = cap.retrieve()
        if ok:
            latest['frame'] = f
        return latest['frame']

    emit({'ready': name})

    def watch():
        while True:
            try:
                emit({'room': vision.look(frame_now())})
            except Exception as e:
                emit({'warn': f'vision: {e}'})
            time.sleep(args.every)
    threading.Thread(target=watch, daemon=True).start()

    for line in sys.stdin:
        parts = line.strip().split(' ', 1)
        if parts[0] == 'still' and len(parts) == 2:
            b = jpeg(cv2, frame_now())
            if not b:
                emit({'still_error': 'The camera gave no picture.'})
                continue
            with open(parts[1], 'wb') as f:
                f.write(b)
            emit({'still': parts[1], 'bytes': len(b)})
    # stdin closed: the helper went away.


# ---- publish (0.10): a live route's source (by way of Cloudflare). The owner's AI routed
# this Pi's camera or one of its data streams to another screen; Kyle sent a pass, and this sends it through
# Cloudflare Realtime by way of the media Worker. Video goes through the Pi's hardware H.264 encoder (V4L2 M2M,
# via PyAV), so a Pi 4 sends 720p30 on about a tenth of its CPU. Nothing of it passes through Kyle.
#
#   kyle-pi-feeds publish --route '<the live.publish args as JSON>' [--device /dev/videoN | --pattern]
#     stdin  {"data": {...}}            a reading to send on the data channel (the helper reads the stream)
#     stdin  {"until": "<iso>"}         the route lasts longer (the session was renewed)
#     {"published": "<receipt>"}       set up: the helper tells Kyle, which sends the target its pass
#     {"control": <data>}              the target sent this on the control channel (pings are answered here)
#     {"ended": "until"}               the route's time ran out
#     {"error": "...", "state": "unavailable"}

GOP = 30  # a keyframe a second: a new viewer or a lost packet recovers in at most a second (the encoder ignores PLI)


def iso_ts(s):
    import datetime
    return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def publish(args):
    import asyncio, fractions, urllib.request, urllib.error
    import av
    from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
    from aiortc.rtcrtpsender import RTCRtpSender
    from concurrent.futures import ThreadPoolExecutor

    # The helper sends the route (with its pass) as the first stdin line (review C17); --route JSON still works by hand.
    a = json.loads(sys.stdin.readline() if args.route == '-' else args.route)
    worker, auth = a['worker'].rstrip('/'), {'Authorization': 'Pass ' + a['pass'], 'Content-Type': 'application/json', 'User-Agent': 'kyle-pi-feeds'}  # urllib's own agent is refused by Cloudflare
    state = {'until': iso_ts(a['until']) if a.get('until') else None}

    def media(method, path, body):
        req = urllib.request.Request(worker + path, method=method, data=json.dumps(body).encode(), headers=auth)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                detail = json.load(e).get('error')
            except Exception:
                detail = None
            raise RuntimeError(f'{path}: {e.code} {detail or ""}'.strip())

    class Pattern(VideoStreamTrack):
        """A test picture when there's no camera (tests): blocky noise below, so the encoder works as on a room."""
        def __init__(self, w=1280, h=720):
            super().__init__()
            import numpy as np
            rng = np.random.default_rng(1)
            self.frames = []
            for _ in range(8):
                y = np.tile(np.linspace(40, 200, w, dtype=np.uint8), (h, 1))
                lo = rng.integers(16, 236, (h // 32, w // 16), dtype=np.uint8)
                y[h // 2:h // 2 + lo.shape[0] * 16] = np.kron(lo, np.ones((16, 16), dtype=np.uint8))
                self.frames.append(np.vstack([y, np.full((h // 2, w), 128, dtype=np.uint8)]))
            self.n = 0

        async def recv(self):
            pts, tb = await self.next_timestamp()
            f = av.VideoFrame.from_ndarray(self.frames[self.n % 8], format='yuv420p')
            f.pts, f.time_base = pts, tb
            self.n += 1
            return f

    class Camera(VideoStreamTrack):
        """The webcam, 1280x720 MJPEG where it has it, decoded on a thread."""
        def __init__(self, device):
            super().__init__()
            try:
                self.c = av.open(device, format='v4l2', options={'video_size': '1280x720', 'framerate': '30', 'input_format': 'mjpeg'})
            except av.error.FFmpegError:
                self.c = av.open(device, format='v4l2')
            self.frames = self.c.decode(video=0)
            self.pool = ThreadPoolExecutor(1)

        async def recv(self):
            pts, tb = await self.next_timestamp()
            try:
                f = await asyncio.get_running_loop().run_in_executor(self.pool, lambda: next(self.frames))
            except (StopIteration, av.error.FFmpegError, OSError) as e:
                # An unplugged camera (review C14): the route fails, rather than staying "published" with no picture.
                state['camera_error'] = f'The camera stopped ({type(e).__name__}).'
                raise
            f = f.reformat(format='yuv420p')
            f.pts, f.time_base = pts, tb
            return f

    class Hw(VideoStreamTrack):
        """Another track's frames through the hardware encoder; aiortc only packetizes what comes out.
        A Pi 5 has no H.264 encoder in hardware: there it falls back to x264 in software (ultrafast, zero latency),
        which sends 720p30 on about one of its four cores."""
        def __init__(self, source, w, h):
            super().__init__()
            self.source = source
            ctx = None
            for name in ('h264_v4l2m2m', 'libx264'):
                try:
                    ctx = av.CodecContext.create(name, 'w')
                    ctx.width, ctx.height, ctx.pix_fmt = w, h, 'yuv420p'
                    ctx.time_base, ctx.framerate = fractions.Fraction(1, 90000), fractions.Fraction(30, 1)
                    ctx.bit_rate, ctx.gop_size = 1_500_000, GOP
                    if name == 'libx264':
                        # Constrained baseline, as aiortc offers; headers on every keyframe, no B-frames.
                        ctx.options = {'preset': 'ultrafast', 'tune': 'zerolatency', 'profile': 'baseline',
                                       'x264-params': f'repeat-headers=1:keyint={GOP}:min-keyint={GOP}:scenecut=0'}
                    ctx.open()
                    break
                except Exception as e:
                    print(json.dumps({'log': f'encoder {name}: {e}'}), file=sys.stderr, flush=True)
                    ctx = None
            if ctx is None:
                raise RuntimeError('No H.264 encoder (neither the hardware one nor x264).')
            self.encoder = name
            self.ctx, self.headers, self.queue, self.pool = ctx, b'', [], ThreadPoolExecutor(1)

        def encode(self, frame):
            if frame.width != self.ctx.width or frame.height != self.ctx.height:
                frame = frame.reformat(width=self.ctx.width, height=self.ctx.height, format='yuv420p')
            out = []
            for p in self.ctx.encode(frame):
                b = bytes(p)
                nal = b[4] & 0x1F if b[:4] == b'\0\0\0\1' else b[3] & 0x1F
                if nal in (7, 8) and len(b) < 200:
                    self.headers = b  # SPS/PPS come once; each keyframe gets them again
                    continue
                if p.is_keyframe and self.headers and not b.startswith(self.headers):
                    b = self.headers + b
                out.append(b)
            return out

        async def recv(self):
            while not self.queue:
                f = await self.source.recv()
                for b in await asyncio.get_running_loop().run_in_executor(self.pool, self.encode, f):
                    pkt = av.Packet(b)
                    pkt.pts, pkt.time_base = int(f.pts * f.time_base * 90000), fractions.Fraction(1, 90000)
                    self.queue.append(pkt)
            return self.queue.pop(0)

    async def run():
        loop = asyncio.get_running_loop()
        pc = RTCPeerConnection()

        async def connected():
            for _ in range(300):
                if pc.connectionState == 'connected':
                    return
                if pc.connectionState in ('failed', 'closed'):
                    break
                await asyncio.sleep(0.05)
            raise RuntimeError('The connection to Cloudflare didn\'t come up.')

        if a['kind'] == 'video':
            src = Pattern() if args.pattern else Camera(args.device)
            pc.createDataChannel('server-events', negotiated=True, id=0)  # SCTP in the first offer, for control
            tx = pc.addTransceiver(Hw(src, 1280, 720), direction='sendonly')
            tx.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs if c.mimeType == 'video/H264'])
            await pc.setLocalDescription(await pc.createOffer())
            r = await loop.run_in_executor(None, media, 'POST', '/v1/publish', {'offer': pc.localDescription.sdp, 'tracks': [{'mid': tx.mid, 'name': a['track']}]})
            await pc.setRemoteDescription(RTCSessionDescription(r['answer'], 'answer'))
        else:
            r = await loop.run_in_executor(None, media, 'POST', '/v1/publish', {})
            est = await loop.run_in_executor(None, media, 'POST', '/v1/establish', {'receipt': r['receipt']})
            await pc.setRemoteDescription(RTCSessionDescription(est['offer'], 'offer'))
            await pc.setLocalDescription(await pc.createAnswer())
            await loop.run_in_executor(None, media, 'PUT', '/v1/renegotiate', {'receipt': r['receipt'], 'answer': pc.localDescription.sdp})
        await connected()
        chans = {}
        if a.get('channel') or a.get('control'):
            ch = await loop.run_in_executor(None, media, 'POST', '/v1/publish/channels', {'receipt': r['receipt']})
            for c in ch['channels']:
                chans[c['name']] = pc.createDataChannel(c['name'], negotiated=True, id=c['id'], ordered=c.get('ordered', True), maxRetransmits=c.get('maxRetransmits'))
        control, data = chans.get(a.get('control')), chans.get(a.get('channel'))
        if control:
            @control.on('message')
            def on_control(msg):
                try:
                    m = json.loads(msg)
                except ValueError:
                    m = msg
                if isinstance(m, dict) and m.get('type') == 'ping':
                    control.send(json.dumps({'type': 'pong', 'id': m.get('id'), 't0': m.get('t0'), 'pi_t': int(time.time() * 1000)}))
                else:
                    emit({'control': m})
        emit({'published': r['receipt']})

        q = asyncio.Queue()
        def stdin():
            for line in sys.stdin:
                try:
                    loop.call_soon_threadsafe(q.put_nowait, json.loads(line))
                except ValueError:
                    pass
            loop.call_soon_threadsafe(q.put_nowait, None)  # the helper went away
        threading.Thread(target=stdin, daemon=True).start()
        seq = 0
        while True:
            left = state['until'] - time.time() if state['until'] else 3600
            if left <= 0:
                emit({'ended': 'until'})
                break
            try:
                m = await asyncio.wait_for(q.get(), timeout=min(left, 1.0))
            except asyncio.TimeoutError:
                m = {}
            if m is None:
                break
            if pc.connectionState in ('failed', 'closed'):
                raise RuntimeError('The connection to Cloudflare closed.')
            if state.get('camera_error'):
                raise RuntimeError(state['camera_error'])
            if 'until' in m:
                state['until'] = iso_ts(m['until'])
            if 'data' in m and data and data.readyState == 'open':
                seq += 1
                data.send(json.dumps({'seq': seq, 't': int(time.time() * 1000), **m['data']}))
        await pc.close()

    try:
        asyncio.run(run())
    except Exception as e:
        fail(str(e)[:300])


def main():
    ap = argparse.ArgumentParser(prog='kyle-pi-feeds')
    sub = ap.add_subparsers(dest='feed', required=True)
    m = sub.add_parser('mic')
    m.add_argument('--socket', default='/run/sense-mic/mic.sock')
    m.add_argument('--file')
    m.add_argument('--models', default=MODELS)
    c = sub.add_parser('camera')
    c.add_argument('--device', default='/dev/video0')
    c.add_argument('--file')
    c.add_argument('--every', type=float, default=10)
    p = sub.add_parser('publish')
    p.add_argument('--route', required=True)
    p.add_argument('--device', default='/dev/video0')
    p.add_argument('--pattern', action='store_true')
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    try:
        {'mic': mic, 'camera': camera, 'publish': publish}[args.feed](args)
    except ImportError as e:
        fail(f'The {args.feed} feed isn\'t installed on this Pi ({e.name}).')


if __name__ == '__main__':
    main()
