package ai.instantcontext.kyle.frame.feeds;

import android.content.Context;
import android.os.Build;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

import dalvik.system.DexClassLoader;

import ai.instantcontext.kyle.frame.apps.AppError;

/**
 * The speech engine, fetched the first time a screen with a mic listens, so the APK stays small and frames
 * without a mic never carry it (about 166 MB to download, 140 MB on disk):
 * - sherpa-onnx's Android libraries (its .aar, 58 MB; only this device's two .so files are kept),
 * - Silero VAD and Moonshine tiny English int8, the Pi's models (install.sh), from sherpa-onnx's releases.
 * Each is pinned by sha256. The engine's Java half (assets/kyle-speech.jar: our SherpaEngine, sherpa-onnx's
 * Kotlin API, Kotlin's runtime and bzip2) loads with a class loader that finds those libraries.
 * Everything lives in files/speech/; a new SHERPA version downloads again.
 */
final class SpeechPack {
    static final String SHERPA = "2.0.4";
    static final String RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/";
    static final String AAR = RELEASES + "v" + SHERPA + "/sherpa-onnx-" + SHERPA + ".aar";
    static final String AAR_SHA = "1a0408dd0b315e20c2f7a340476c56e5581e923f44e0dc38e9f7750640905efc";
    static final String MOONSHINE = "sherpa-onnx-moonshine-tiny-en-int8";
    static final String MODEL = RELEASES + "asr-models/" + MOONSHINE + ".tar.bz2";
    static final String MODEL_SHA = "d5fe6ec4334fef36255b2a4010412cad4c007e33103fec62fb5d17cad88086f2";
    static final String VAD = RELEASES + "asr-models/silero_vad.onnx";
    static final String VAD_SHA = "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6";
    static final String[] LIBS = { "libonnxruntime.so", "libsherpa-onnx-jni.so" };
    static final long RETRY_MS = 10 * 60 * 1000;

    private final Context context;
    private final File root, lib, models, dl;
    private volatile Thread fetching;
    private volatile String progress = "";
    private volatile String failed;
    private volatile long failedAt;
    private ClassLoader loader;
    /** Run once the engine is here (the mic waiting for it). */
    private final java.util.List<Runnable> waiting = new java.util.ArrayList<Runnable>();

    SpeechPack(Context context) {
        this.context = context;
        root = new File(context.getFilesDir(), "speech");
        lib = new File(root, "lib-" + SHERPA);
        models = new File(root, "models");
        dl = new File(root, "download");
    }

    File vad() { return new File(models, "silero_vad.onnx"); }
    File moonshine() { return new File(models, MOONSHINE); }

    /** This device's ABI among the .aar's, or null. */
    static String abi() {
        for (String a : Build.SUPPORTED_ABIS) {
            if (a.equals("arm64-v8a") || a.equals("armeabi-v7a") || a.equals("x86_64") || a.equals("x86")) return a;
        }
        return null;
    }

    boolean ready() {
        for (String l : LIBS) if (!new File(lib, l).isFile()) return false;
        return vad().isFile() && new File(moonshine(), "tokens.txt").isFile() && new File(moonshine(), "cached_decode.int8.onnx").isFile();
    }

    /** A new engine, when it's here. Otherwise it starts fetching it and says how far along it is. */
    /** When the engine is here: then (on the fetching thread). Dropped if the fetch fails. */
    synchronized void whenReady(Runnable then) {
        if (fetching != null) waiting.add(then);
    }

    synchronized SpeechEngine engine() throws AppError {
        if (abi() == null) throw new AppError("unavailable", "The speech engine doesn't run on this device's processor.");
        if (!ready()) {
            fetch();
            throw new AppError("unavailable", failed != null ? "The speech engine didn't download: " + failed
                    : "The speech engine is downloading" + (progress.isEmpty() ? "" : " (" + progress + ")") + ". The mic works once it's here.");
        }
        try {
            return (SpeechEngine) classes().loadClass("ai.instantcontext.kyle.speech.SherpaEngine").newInstance();
        } catch (Throwable e) {
            Feeds.log("speech: engine didn't load: " + e);
            throw new AppError("unavailable", "The speech engine didn't load (" + e.getClass().getSimpleName() + ").");
        }
    }

    /** Starts fetching in the background, unless it's already fetching or failed in the last 10 minutes. */
    synchronized void fetch() {
        if (fetching != null || ready() && jar().isFile()) return;
        if (failed != null && System.currentTimeMillis() - failedAt < RETRY_MS) return;
        failed = null;
        fetching = new Thread(new Runnable() { @Override public void run() {
            try {
                install();
                Feeds.log("speech: engine ready (sherpa-onnx " + SHERPA + ", " + abi() + ")");
                java.util.List<Runnable> then;
                synchronized (SpeechPack.this) { then = new java.util.ArrayList<Runnable>(waiting); waiting.clear(); }
                for (Runnable r : then) r.run();
            } catch (Exception e) {
                failed = String.valueOf(e.getMessage());
                failedAt = System.currentTimeMillis();
                synchronized (SpeechPack.this) { waiting.clear(); }
                Feeds.log("speech: fetch failed: " + e);
            } finally {
                progress = "";
                synchronized (SpeechPack.this) { fetching = null; }
            }
        } }, "kyle-speech-fetch");
        fetching.start();
    }

    private void install() throws Exception {
        dl.mkdirs();
        models.mkdirs();
        jar();
        boolean libs = true;
        for (String l : LIBS) libs &= new File(lib, l).isFile();
        if (!libs) {
            File aar = new File(dl, "sherpa.aar");
            download(AAR, AAR_SHA, aar, "libraries");
            File tmp = new File(root, "lib-tmp");
            delete(tmp);
            tmp.mkdirs();
            String abi = abi();
            ZipInputStream z = new ZipInputStream(new java.io.FileInputStream(aar));
            try {
                for (ZipEntry e; (e = z.getNextEntry()) != null; ) {
                    for (String l : LIBS) if (e.getName().equals("jni/" + abi + "/" + l)) copy(z, new File(tmp, l));
                }
            } finally {
                z.close();
            }
            for (String l : LIBS) if (!new File(tmp, l).isFile()) throw new Exception("the .aar has no " + abi + "/" + l + ".");
            for (File old : root.listFiles()) if (old.getName().startsWith("lib-") && !old.equals(tmp)) delete(old);
            if (!tmp.renameTo(lib)) throw new Exception("couldn't keep the libraries.");
            aar.delete();
        }
        if (!vad().isFile()) {
            File f = new File(dl, "silero_vad.onnx");
            download(VAD, VAD_SHA, f, "voice detector");
            if (!f.renameTo(vad())) throw new Exception("couldn't keep the voice detector.");
        }
        if (!new File(moonshine(), "tokens.txt").isFile()) {
            File tbz = new File(dl, MOONSHINE + ".tar.bz2");
            download(MODEL, MODEL_SHA, tbz, "speech model");
            progress = "unpacking";
            File tmp = new File(dl, "unpack");
            delete(tmp);
            tmp.mkdirs();
            ((SpeechEngine) classes().loadClass("ai.instantcontext.kyle.speech.SherpaEngine").newInstance()).unpack(tbz.getPath(), tmp.getPath());
            File m = new File(tmp, MOONSHINE);
            delete(new File(m, "test_wavs"));
            if (!new File(m, "tokens.txt").isFile()) throw new Exception("the speech model had no tokens.txt.");
            delete(moonshine());
            if (!m.renameTo(moonshine())) throw new Exception("couldn't keep the speech model.");
            delete(tmp);
            tbz.delete();
        }
        delete(dl);
    }

    /** assets/kyle-speech.jar, copied out once per app version (a class loader needs a file). */
    private File jar() {
        int version = 0;
        try { version = context.getPackageManager().getPackageInfo(context.getPackageName(), 0).versionCode; } catch (Exception e) { }
        File f = new File(root, "kyle-speech-" + version + ".jar");
        if (f.isFile()) return f;
        try {
            root.mkdirs();
            for (File old : root.listFiles()) if (old.getName().startsWith("kyle-speech-")) old.delete();
            File tmp = new File(root, "kyle-speech.tmp");
            InputStream in = context.getAssets().open("kyle-speech.jar");
            try { copy(in, tmp); } finally { in.close(); }
            tmp.setReadOnly();
            tmp.renameTo(f);
        } catch (Exception e) {
            Feeds.log("speech: no engine jar in the app: " + e);
        }
        return f;
    }

    private synchronized ClassLoader classes() {
        if (loader == null) {
            File opt = context.getDir("speech-dex", Context.MODE_PRIVATE);
            loader = new DexClassLoader(jar().getPath(), opt.getPath(), lib.getPath(), getClass().getClassLoader());
        }
        return loader;
    }

    private void download(String url, String sha, File to, String what) throws Exception {
        if (to.isFile() && sha.equals(sha256(to))) return;
        HttpURLConnection http = null;
        File part = new File(to.getPath() + ".part");
        try {
            http = (HttpURLConnection) new URL(url).openConnection();
            http.setConnectTimeout(20000);
            http.setReadTimeout(60000);
            http.setInstanceFollowRedirects(true);
            int status = http.getResponseCode();
            if (status != 200) throw new Exception(what + ": HTTP " + status + ".");
            long total = http.getContentLength();
            InputStream in = http.getInputStream();
            OutputStream out = new FileOutputStream(part);
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            try {
                byte[] buf = new byte[65536];
                long got = 0;
                for (int n; (n = in.read(buf)) > 0; ) {
                    out.write(buf, 0, n);
                    md.update(buf, 0, n);
                    got += n;
                    progress = what + " " + (total > 0 ? (100 * got / total) + "%" : (got >> 20) + " MB");
                }
            } finally {
                out.close();
                in.close();
            }
            if (!sha.equals(hex(md.digest()))) throw new Exception(what + ": the download didn't match its checksum.");
            if (!part.renameTo(to)) throw new Exception("couldn't keep the " + what + ".");
            Feeds.log("speech: downloaded the " + what + " (" + (to.length() >> 20) + " MB)");
        } finally {
            if (http != null) http.disconnect();
            part.delete();
        }
    }

    static String sha256(File f) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        InputStream in = new java.io.FileInputStream(f);
        try {
            byte[] buf = new byte[65536];
            for (int n; (n = in.read(buf)) > 0; ) md.update(buf, 0, n);
        } finally {
            in.close();
        }
        return hex(md.digest());
    }

    private static String hex(byte[] b) {
        StringBuilder s = new StringBuilder();
        for (byte x : b) s.append(String.format("%02x", x & 0xff));
        return s.toString();
    }

    private static void copy(InputStream in, File to) throws Exception {
        OutputStream out = new FileOutputStream(to);
        try {
            byte[] buf = new byte[65536];
            for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
        } finally {
            out.close();
        }
    }

    static void delete(File f) {
        if (f == null || !f.exists()) return;
        File[] kids = f.listFiles();
        if (kids != null) for (File k : kids) delete(k);
        f.delete();
    }
}
