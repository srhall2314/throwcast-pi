package ai.instantcontext.kyle.frame.feeds;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;

/** A test file for the mic (mic.wav): 16-bit PCM, any rate and channels, as mono float at 16 kHz. */
final class Wav {
    static final int RATE = 16000;

    static float[] read(File f) throws IOException {
        InputStream in = new FileInputStream(f);
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        try {
            byte[] buf = new byte[65536];
            for (int n; (n = in.read(buf)) > 0; ) b.write(buf, 0, n);
        } finally {
            in.close();
        }
        return parse(b.toByteArray(), f.getName());
    }

    static float[] parse(byte[] d, String name) throws IOException {
        if (d.length < 12 || !tag(d, 0, "RIFF") || !tag(d, 8, "WAVE")) throw new IOException(name + ": not a WAV file.");
        int channels = 0, rate = 0, bits = 0, at = 12;
        while (at + 8 <= d.length) {
            int size = le32(d, at + 4), body = at + 8;
            if (tag(d, at, "fmt ")) {
                if (le16(d, body) != 1) throw new IOException(name + ": only PCM WAV files.");
                channels = le16(d, body + 2);
                rate = le32(d, body + 4);
                bits = le16(d, body + 14);
            } else if (tag(d, at, "data")) {
                if (bits != 16 || channels < 1 || rate < 1000) throw new IOException(name + ": only 16-bit WAV files.");
                int frames = Math.min(size, d.length - body) / (2 * channels);
                float[] mono = new float[frames];
                for (int i = 0; i < frames; i++) {
                    float s = 0;
                    for (int c = 0; c < channels; c++) s += (short) le16(d, body + (i * channels + c) * 2) / 32768f;
                    mono[i] = s / channels;
                }
                return resample(mono, rate);
            }
            at = body + size + (size & 1);
        }
        throw new IOException(name + ": no audio in it.");
    }

    /** Linear, as the Pi's np.interp. */
    static float[] resample(float[] a, int rate) {
        if (rate == RATE || a.length == 0) return a;
        double step = (double) rate / RATE;
        int n = (int) Math.ceil(a.length / step);
        float[] out = new float[n];
        for (int i = 0; i < n; i++) {
            double x = i * step;
            int j = (int) x;
            double f = x - j;
            out[i] = j + 1 < a.length ? (float) (a[j] * (1 - f) + a[j + 1] * f) : a[a.length - 1];
        }
        return out;
    }

    private static boolean tag(byte[] d, int at, String t) {
        for (int i = 0; i < 4; i++) if (d[at + i] != t.charAt(i)) return false;
        return true;
    }

    private static int le16(byte[] d, int at) { return (d[at] & 0xff) | (d[at + 1] & 0xff) << 8; }

    private static int le32(byte[] d, int at) { return le16(d, at) | le16(d, at + 2) << 16; }
}
