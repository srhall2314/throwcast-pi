package ai.instantcontext.kyle.frame.apps;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;

/** Files only this app can read (the app's own storage, and owner-only on top), each written whole. */
public final class PrivateFiles {
    private PrivateFiles() {}

    public static void write(File file, String data) throws IOException {
        File dir = file.getParentFile();
        if (dir != null && !dir.isDirectory()) {
            if (!dir.mkdirs() && !dir.isDirectory()) throw new IOException("Can't make " + dir);
            ownerOnly(dir, true);
        }
        File tmp = new File(file.getPath() + ".part");
        FileOutputStream out = new FileOutputStream(tmp);
        try {
            ownerOnly(tmp, false);
            out.write(data.getBytes("UTF-8"));
            out.getFD().sync();
        } finally {
            out.close();
        }
        if (!tmp.renameTo(file)) throw new IOException("Can't replace " + file);
        ownerOnly(file, false);
    }

    /** The file's text, or null when it isn't there or can't be read. */
    public static String read(File file) {
        try {
            InputStream in = new FileInputStream(file);
            try {
                ByteArrayOutputStream b = new ByteArrayOutputStream();
                byte[] buf = new byte[8192];
                for (int n; (n = in.read(buf)) > 0; ) b.write(buf, 0, n);
                return b.toString("UTF-8");
            } finally {
                in.close();
            }
        } catch (IOException e) {
            return null;
        }
    }

    /** 0600 for a file, 0700 for a folder. */
    static void ownerOnly(File f, boolean dir) {
        f.setReadable(false, false);
        f.setWritable(false, false);
        f.setExecutable(false, false);
        f.setReadable(true, true);
        f.setWritable(true, true);
        if (dir) f.setExecutable(true, true);
    }
}
