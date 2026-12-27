package ai.instantcontext.kyle.frame.feeds;

import android.Manifest;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.SystemClock;

import java.io.File;
import java.util.ArrayList;
import java.util.List;

import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;

/**
 * Module mic: start {session}, stop, mute, unmute, status. Each answers {state, error?}: listening, muted, off,
 * denied or unavailable. Muting stops the mic itself (the recording ends and the engine is let go), as on the
 * Mac and the Pi. Lines go up with their session, so listening for another screen's session (live.listen) works
 * the same. Speech to text runs here (SpeechEngine); only the text leaves the device.
 */
final class Mic {
    static final int RATE = Wav.RATE, WINDOW = 512, CHUNK = RATE / 20; // Silero's window; 50 ms reads

    private final Feeds feeds;
    volatile String state = "off", error, session;
    private int gen = 0;
    private Thread worker;
    volatile double level = 0;
    volatile long lastHeard = 0; // elapsedRealtime of the last line
    /** Levels since sense's last reading. */
    final List<Double> levels = new ArrayList<Double>();
    private final Object sending = new Object();
    /** The waveform for a live route (0.10): levels only, to the page while a route asks. */
    final Wave wave = new Wave(RATE);

    Mic(final Feeds feeds) {
        this.feeds = feeds;
        wave.sink = new Wave.Sink() { @Override public void frame(int seq, int[] peaks, int rms) { feeds.tell("__kyleWave", Wave.json(seq, peaks, rms)); } };
    }

    synchronized JSONObject status() {
        try {
            JSONObject o = new JSONObject().put("state", state);
            if (error != null) o.put("error", error);
            return o;
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    JSONObject run(String action, JSONObject a) throws AppError {
        if ("start".equals(action)) {
            String s = a.optString("session", "");
            if (s.isEmpty()) throw new AppError("bad_args", "mic.start needs the session.");
            start(s);
        } else if ("stop".equals(action)) stop();
        else if ("mute".equals(action)) mute();
        else if ("unmute".equals(action)) unmute();
        else if ("wave".equals(action)) {
            // A live route sends the waveform (levels only, never audio): frames go to the page while it's on.
            boolean on = a.optBoolean("on", true);
            if (on && !feeds.micListed) throw new AppError("unavailable", "This screen has no mic.");
            if (on && ("unavailable".equals(state) || "denied".equals(state))) throw new AppError("unavailable", "The mic isn't listening on this screen" + (error != null ? ": " + error : "."));
            wave.set(on);
            Feeds.log("mic: waveform " + (on ? "on" : "off"));
            try { return status().put("wave", wave.isOn()); } catch (Exception e) { throw new IllegalStateException(e); }
        }
        else if (!"status".equals(action)) throw new AppError("unavailable", "This screen has no mic." + action + ".");
        return status();
    }

    void start(String s) {
        synchronized (this) {
            if (s.equals(session) && ("listening".equals(state) || "muted".equals(state))) return;
            close();
            session = s;
        }
        open();
    }

    synchronized void stop() {
        if (session == null && "off".equals(state)) return;
        session = null;
        wave.set(false);
        close();
        set("off", null);
    }

    synchronized void mute() {
        if (session != null && "listening".equals(state)) {
            close();
            set("muted", null);
            Feeds.log("mic: muted on the screen");
        }
    }

    void unmute() {
        synchronized (this) {
            if (session == null || !("muted".equals(state) || "unavailable".equals(state))) return;
        }
        open();
    }

    /** Starts listening; returns once it listens, or failed, or after 30 s (the engine loading). */
    private void open() {
        final int g;
        final File file = feeds.testFile("mic.wav");
        synchronized (this) {
            g = ++gen;
            error = null;
        }
        if (file == null) {
            if (!feeds.micListed) { fail(g, "This screen has no mic.", "unavailable"); return; }
            if (!feeds.host.permission(Manifest.permission.RECORD_AUDIO)) { fail(g, "Android didn't allow the mic. Allow it in Settings › Apps › Kyle Screens.", "denied"); return; }
        }
        final SpeechEngine engine;
        try {
            engine = feeds.pack.engine();
        } catch (AppError e) {
            fail(g, e.getMessage(), "unavailable");
            // Still downloading: listen as soon as it's here, if this session still wants the mic.
            feeds.pack.whenReady(new Runnable() { @Override public void run() {
                synchronized (Mic.this) { if (session == null || !"unavailable".equals(state)) return; }
                Feeds.log("mic: the engine is here; listening");
                open();
            } });
            return;
        }
        Thread t = new Thread(new Runnable() { @Override public void run() { listen(g, engine, file); } }, "kyle-mic");
        synchronized (this) {
            if (g != gen) return;
            worker = t;
        }
        t.start();
        long deadline = SystemClock.elapsedRealtime() + 30000;
        synchronized (this) {
            while (g == gen && !"listening".equals(state) && !"unavailable".equals(state) && SystemClock.elapsedRealtime() < deadline) {
                try { wait(200); } catch (InterruptedException e) { break; }
            }
        }
        synchronized (this) {
            if (g == gen && !"listening".equals(state) && !"unavailable".equals(state)) {
                close();
                error = "The speech engine didn't start in 30 s.";
                set("unavailable", error);
            }
        }
    }

    /** Stops what's running (the worker sees its generation change). */
    private synchronized void close() {
        gen++;
        if (worker != null) worker.interrupt();
        worker = null;
        level = 0;
        feeds.tell("__kyleMicLevel", 0);
    }

    private synchronized void fail(int g, String message, String st) {
        if (g != gen) return;
        close();
        error = message;
        Feeds.log("mic: " + message);
        set(st, message);
    }

    /** Changes the mic makes by itself reach the page here; the page tells the agent. */
    private synchronized void set(String st, String err) {
        boolean changed = !st.equals(state) || err != null;
        state = st;
        error = "denied".equals(st) || "unavailable".equals(st) ? err : null;
        notifyAll();
        if (changed) feeds.tell("__kyleMic", status());
    }

    private synchronized boolean current(int g) { return g == gen; }

    // ---- the worker: audio in, levels and the VAD as it comes, lines written on a second thread

    private void listen(final int g, final SpeechEngine engine, File file) {
        AudioRecord rec = null;
        final List<Object[]> lines = new ArrayList<Object[]>();
        final boolean[] done = { false };
        Thread writer = null;
        try {
            String name;
            try {
                name = engine.open(feeds.pack.vad().getPath(), feeds.pack.moonshine().getPath(), Math.max(1, Math.min(4, Runtime.getRuntime().availableProcessors())));
            } catch (Throwable e) {
                Feeds.log("mic: engine didn't load: " + e);
                fail(g, "The speech engine didn't load on this screen (" + e.getClass().getSimpleName() + ").", "unavailable");
                return;
            }
            float[] fileAudio = null;
            if (file != null) {
                try { fileAudio = Wav.read(file); } catch (Exception e) { fail(g, e.getMessage(), "unavailable"); return; }
            } else {
                int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                rec = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(min, RATE));
                if (rec.getState() != AudioRecord.STATE_INITIALIZED) { fail(g, "The mic didn't open (another app may hold it).", "unavailable"); return; }
                rec.startRecording();
            }
            final long started = System.currentTimeMillis();
            synchronized (this) {
                if (g != gen) return;
                set("listening", null);
            }
            Feeds.log("mic: listening with " + name + (file != null ? " (from " + file.getName() + ")" : ""));

            // Writing a line takes a while; a thread does it, so levels and the VAD keep up with the mic.
            writer = new Thread(new Runnable() { @Override public void run() {
                while (true) {
                    Object[] l;
                    synchronized (lines) {
                        while (lines.isEmpty() && !done[0]) {
                            try { lines.wait(); } catch (InterruptedException e) { return; }
                        }
                        if (lines.isEmpty()) return;
                        l = lines.remove(0);
                    }
                    long start = (Long) l[0];
                    float[] samples = (float[]) l[1];
                    String text = engine.decode(samples).trim();
                    if (!text.isEmpty() && current(g)) heard(text, started + start * 1000 / RATE, started + (start + samples.length) * 1000 / RATE);
                }
            } }, "kyle-mic-write");
            writer.start();

            Level meter = new Level();
            short[] pcm = new short[CHUNK];
            float[] chunk = new float[CHUNK];
            float[] pending = new float[WINDOW * 4];
            int pendingN = 0;
            // The last 30 s, so each line starts 0.3 s before the VAD said speech began: Silero clips first words.
            final int HIST = 30 * RATE, PRE = (int) (0.3 * RATE);
            float[] history = new float[HIST];
            long heardN = 0; // samples so far
            int at = 0; // in fileAudio
            long t0 = SystemClock.elapsedRealtime();
            boolean anySound = file != null;
            while (current(g)) {
                int n;
                if (file != null) {
                    // The file at the pace it would be spoken, then a second of quiet, then it ends.
                    int total = fileAudio.length + RATE;
                    if (at >= total) break;
                    n = Math.min(CHUNK, total - at);
                    for (int i = 0; i < n; i++) chunk[i] = at + i < fileAudio.length ? fileAudio[at + i] : 0f;
                    at += n;
                    long wait = t0 + (long) at * 1000 / RATE - SystemClock.elapsedRealtime();
                    if (wait > 0) try { Thread.sleep(wait); } catch (InterruptedException e) { break; }
                } else {
                    n = rec.read(pcm, 0, CHUNK);
                    if (n < 0) { fail(g, "The mic stopped (" + n + ").", "unavailable"); return; }
                    for (int i = 0; i < n; i++) { chunk[i] = pcm[i] / 32768f; if (pcm[i] != 0) anySound = true; }
                    // A device that lists a mic it hasn't got (some photo frames) gives exact zeros.
                    if (!anySound && heardN > 2 * RATE) { fail(g, "This screen's mic gives no sound; it may not have one.", "unavailable"); return; }
                }
                wave.feed(chunk, n);
                double v = meter.measure(chunk, n, SystemClock.elapsedRealtime() / 1000.0);
                if (v >= 0) {
                    level = v;
                    synchronized (levels) { levels.add(v); while (levels.size() > 200) levels.remove(0); }
                    feeds.tell("__kyleMicLevel", v);
                }
                for (int i = 0; i < n; i++) history[(int) ((heardN + i) % HIST)] = chunk[i]; // a ring: sample k is at k % HIST
                heardN += n;
                if (pendingN + n > pending.length) { float[] p = new float[pendingN + n]; System.arraycopy(pending, 0, p, 0, pendingN); pending = p; }
                System.arraycopy(chunk, 0, pending, pendingN, n);
                pendingN += n;
                int used = 0;
                while (pendingN - used >= WINDOW) {
                    float[] w = new float[WINDOW];
                    System.arraycopy(pending, used, w, 0, WINDOW);
                    engine.accept(w);
                    used += WINDOW;
                }
                System.arraycopy(pending, used, pending, 0, pendingN - used);
                pendingN -= used;
                queue(engine, lines, history, heardN, PRE);
            }
            if (file != null && current(g)) {
                engine.flush();
                queue(engine, lines, history, heardN, PRE);
                Feeds.log("mic: the test file ended");
            }
        } finally {
            if (rec != null) { try { rec.stop(); } catch (Exception e) { } rec.release(); }
            synchronized (lines) { done[0] = true; lines.notifyAll(); }
            if (writer != null) try { writer.join(file != null ? 60000 : 5000); } catch (InterruptedException e) { }
            engine.close();
        }
    }

    /** Finished utterances onto the writer's queue, each with up to 0.3 s before it from history. */
    private static void queue(SpeechEngine engine, List<Object[]> lines, float[] history, long heardN, int pre) {
        long start;
        while ((start = engine.nextStart()) >= 0) {
            float[] seg = engine.takeNext();
            long a = Math.max(start - pre, Math.max(heardN - history.length, 0));
            int preN = (int) Math.max(0, start - a);
            float[] s = new float[preN + seg.length];
            for (int i = 0; i < preN; i++) s[i] = history[(int) ((a + i) % history.length)];
            System.arraycopy(seg, 0, s, preN, seg.length);
            synchronized (lines) { lines.add(new Object[] { a, s }); lines.notifyAll(); }
        }
    }

    private void heard(String text, long startMs, long endMs) {
        final String s = session;
        if (s == null) return;
        lastHeard = SystemClock.elapsedRealtime();
        final JSONObject input;
        try {
            input = new JSONObject().put("kind", "speech").put("who", "room").put("text", text.length() > 2000 ? text.substring(0, 2000) : text)
                    .put("lang", "en-US").put("session", s).put("start_ms", startMs).put("end_ms", endMs);
        } catch (Exception e) { return; }
        new Thread(new Runnable() { @Override public void run() {
            int r;
            synchronized (sending) { r = feeds.post(input); } // in order
            if (r == 0) Feeds.log("mic: a line wasn't sent");
            else if (r == 2 && s.equals(session)) { Feeds.log("mic: the session ended; stopped listening"); stop(); }
            // A leased screen whose mic is off for the guest: Kyle refuses every line, so stop rather than show Listening.
            else if (r == 3 && s.equals(session)) { Feeds.log("mic: leased, and the mic is off for the guest; stopped listening"); stop(); }
        } }).start();
    }
}
