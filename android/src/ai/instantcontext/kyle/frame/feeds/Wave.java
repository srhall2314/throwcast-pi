package ai.instantcontext.kyle.frame.feeds;

/**
 * The mic's waveform for a live route (stream "waveform", 0.10): only levels, never audio, as Kyle Screens 0.7.1's
 * WaveTap. Each ~33 ms of input becomes a frame of 64 peaks, 0...100 (|sample| in dBFS, -54...0 mapped to 0...100),
 * with the frame's RMS the same way. Off unless a route asks (mic.wave { on }); frames go to the page
 * (window.__kyleWave), which sends them on the route's data channel. No Android here, so test.sh runs it.
 */
final class Wave {
    interface Sink { void frame(int seq, int[] peaks, int rms); }

    static final int PEAKS = 64;
    private final int chunk;
    private final float[] pending;
    private int pendingN = 0, seq = 0;
    private volatile boolean on = false;
    Sink sink;

    Wave(int rate) {
        int c = Math.max(PEAKS, rate / 30);
        chunk = c - c % PEAKS;
        pending = new float[chunk];
    }

    boolean isOn() { return on; }

    synchronized void set(boolean v) { on = v; if (!v) pendingN = 0; }

    static int scale(double a) {
        double db = 20 * Math.log10(Math.max(a, 1e-6));
        return (int) Math.round(Math.min(1, Math.max(0, (db + 54) / 54)) * 100);
    }

    /** Samples from the mic (-1...1), as they come. */
    void feed(float[] x, int n) {
        if (!on) return;
        Sink s = sink;
        for (int i = 0; i < n; ) {
            int[] peaks = null;
            int rms = 0, f = 0;
            synchronized (this) {
                int take = Math.min(n - i, chunk - pendingN);
                System.arraycopy(x, i, pending, pendingN, take);
                pendingN += take;
                i += take;
                if (pendingN == chunk) {
                    int per = chunk / PEAKS;
                    peaks = new int[PEAKS];
                    double sum = 0;
                    for (int k = 0; k < PEAKS; k++) {
                        float m = 0;
                        for (int j = k * per; j < (k + 1) * per; j++) { float v = pending[j]; m = Math.max(m, Math.abs(v)); sum += v * v; }
                        peaks[k] = scale(m);
                    }
                    rms = scale(Math.sqrt(sum / chunk));
                    pendingN = 0;
                    f = ++seq;
                }
            }
            if (peaks != null && s != null) s.frame(f, peaks, rms);
        }
    }

    /** A frame as the page takes it: {seq, peaks, rms}. */
    static String json(int seq, int[] peaks, int rms) {
        StringBuilder b = new StringBuilder("{\"seq\":").append(seq).append(",\"peaks\":[");
        for (int k = 0; k < peaks.length; k++) { if (k > 0) b.append(','); b.append(peaks[k]); }
        return b.append("],\"rms\":").append(rms).append('}').toString();
    }
}
