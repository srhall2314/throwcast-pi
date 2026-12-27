package ai.instantcontext.kyle.speech;

import java.io.BufferedInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;

import org.apache.commons.compress.compressors.bzip2.BZip2CompressorInputStream;

/** The speech model's .tar.bz2, unpacked on the device (no Android or sherpa-onnx here: test.sh runs it on a desktop JVM). */
final class Unpack {
    /** A .tar.bz2 into dir: commons-compress for bzip2, a plain tar reader here (files and folders; its newer tar classes need Android 8). */
    static void tarBz2(String tarBz2, String dir) throws Exception {
        File root = new File(dir).getCanonicalFile();
        InputStream tar = new BZip2CompressorInputStream(new BufferedInputStream(new FileInputStream(tarBz2), 1 << 16));
        try {
            byte[] h = new byte[512], buf = new byte[1 << 16];
            String longName = null;
            while (readFully(tar, h, 512)) {
                if (h[0] == 0) break; // the end
                String name = longName != null ? longName : field(h, 345, 155).isEmpty() ? field(h, 0, 100) : field(h, 345, 155) + "/" + field(h, 0, 100);
                longName = null;
                long size = Long.parseLong(("0" + field(h, 124, 12).trim()).replaceAll("[^0-7]", ""), 8);
                char type = (char) h[156];
                if (type == 'L') { // GNU long name: the next entry's name is this entry's body
                    byte[] n = new byte[(int) size];
                    readFully(tar, n, n.length);
                    skip(tar, pad(size));
                    longName = new String(n, "UTF-8").replace("\0", "");
                    continue;
                }
                File f = new File(root, name).getCanonicalFile();
                if (!f.getPath().startsWith(root.getPath() + File.separator) && !f.equals(root)) throw new Exception("a path outside the folder in the archive.");
                if (type == '5') { f.mkdirs(); skip(tar, size + pad(size)); continue; }
                if (type != '0' && type != 0) { skip(tar, size + pad(size)); continue; } // links and the rest: not in our models
                f.getParentFile().mkdirs();
                OutputStream out = new FileOutputStream(f);
                try {
                    long left = size;
                    while (left > 0) {
                        int n = tar.read(buf, 0, (int) Math.min(buf.length, left));
                        if (n < 0) throw new Exception("the archive ended early.");
                        out.write(buf, 0, n);
                        left -= n;
                    }
                } finally {
                    out.close();
                }
                skip(tar, pad(size));
            }
        } finally {
            tar.close();
        }
    }

    private static long pad(long size) { return (512 - size % 512) % 512; }

    private static String field(byte[] h, int at, int len) throws Exception {
        int end = at;
        while (end < at + len && h[end] != 0) end++;
        return new String(h, at, end - at, "UTF-8");
    }

    private static boolean readFully(InputStream in, byte[] b, int len) throws Exception {
        int got = 0;
        while (got < len) {
            int n = in.read(b, got, len - got);
            if (n < 0) return false;
            got += n;
        }
        return true;
    }

    private static void skip(InputStream in, long n) throws Exception {
        byte[] b = new byte[8192];
        while (n > 0) {
            int r = in.read(b, 0, (int) Math.min(b.length, n));
            if (r < 0) return;
            n -= r;
        }
    }

}
