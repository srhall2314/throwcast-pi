package ai.instantcontext.kyle.frame.feeds;

/** The mic's loudness for the screen's bars, as on the Pi and the Mac: RMS to dBFS, -60..-20 to 0..1, quick up and slow down, 12 a second. */
final class Level {
    private double smooth = 0, last = -1;

    /** A level for these samples, or -1 when it's too soon for the next one. */
    double measure(float[] a, int n, double nowSeconds) {
        if (n <= 0) return -1;
        double sum = 0;
        for (int i = 0; i < n; i++) sum += a[i] * a[i];
        double rms = Math.sqrt(sum / n);
        double db = 20 * Math.log10(Math.max(rms, 1e-7));
        double v = Math.min(1, Math.max(0, (db + 60) / 40));
        smooth = v > smooth ? smooth * 0.4 + v * 0.6 : smooth * 0.75 + v * 0.25;
        if (last >= 0 && nowSeconds - last < 1.0 / 12) return -1;
        last = nowSeconds;
        return Math.round(smooth * 1000) / 1000.0;
    }
}
