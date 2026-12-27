package ai.instantcontext.kyle.frame.feeds;

import android.Manifest;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.graphics.Rect;
import android.graphics.SurfaceTexture;
import android.graphics.YuvImage;
import android.hardware.Camera;
import android.media.FaceDetector;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.util.List;

import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;

/**
 * Module camera: start {session}, stop, mute (the person turned it off: the camera closes, its light goes out),
 * unmute, status. Each answers {state, error?}: on, off, denied or unavailable. Stills only in a session, for
 * live.look source "camera"; screen.look never uses it.
 *
 * Every 10 s it looks at a frame here: faces (Android's own FaceDetector), people (the face count: Android has
 * no body detector, so someone turned away isn't counted) and light (the frame's mean brightness). Frames never
 * leave the device otherwise. The old camera API, so Android 6 runs it; the camera that faces the room (the
 * front one on a tablet) first.
 */
final class CameraFeed {
    static final long EVERY_MS = 10000;

    private final Feeds feeds;
    /** stopped (no session), on, off (turned off on the screen), denied, unavailable. */
    private volatile String state = "stopped", error, session;
    private int gen = 0;
    volatile JSONObject room;
    private HandlerThread thread;
    private Handler handler;
    private Camera cam;
    private SurfaceTexture texture;
    private int rotation = 0, width, height;
    /** The newest preview frame (NV21), or the test photo. */
    private volatile byte[] frame;
    private volatile Bitmap photo;

    CameraFeed(Feeds feeds) { this.feeds = feeds; }

    synchronized JSONObject status() {
        try {
            // The page has no label for "stopped" and hides its Camera button. Up to 0.10.0 it said "off", so a lease
            // with the camera off for its guest showed "Camera off · tap to turn on", which could never turn it on.
            JSONObject o = new JSONObject().put("state", state);
            if (error != null) o.put("error", error);
            return o;
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    String state() { return "stopped".equals(state) ? "off" : state; }

    JSONObject run(String action, JSONObject a) throws AppError {
        if ("start".equals(action)) {
            String s = a.optString("session", "");
            if (s.isEmpty()) throw new AppError("bad_args", "camera.start needs the session.");
            start(s);
        } else if ("stop".equals(action)) stop();
        else if ("mute".equals(action)) mute();
        else if ("unmute".equals(action)) unmute();
        else if (!"status".equals(action)) throw new AppError("unavailable", "This screen has no camera." + action + ".");
        return status();
    }

    void start(String s) {
        synchronized (this) {
            if (s.equals(session) && ("on".equals(state) || "off".equals(state))) return;
            close();
            session = s;
            room = null;
        }
        open();
    }

    synchronized void stop() {
        lent = false; // a new page asks again
        if (session == null && "stopped".equals(state)) return;
        session = null;
        room = null;
        close();
        set("stopped", null);
    }

    synchronized void mute() {
        if (session != null && "on".equals(state)) {
            close();
            room = null;
            set("off", null);
            Feeds.log("camera: turned off on the screen");
        }
    }

    void unmute() {
        synchronized (this) {
            if (session == null || !("off".equals(state) || "unavailable".equals(state))) return;
        }
        open();
    }

    // ---- lent to a live route (0.10): the screen page sends the camera through Cloudflare with the WebView's own
    // camera path (getUserMedia). Android's old camera API lets one holder have it, so the feed lets go (stills and
    // counts pause, the page shows it as unavailable) and takes it back once the page has stopped sending.
    private volatile boolean lent = false;

    boolean lent() { return lent; }

    /** Lets go of the camera for the page; returns once it's released. */
    void lend() {
        boolean held;
        synchronized (this) {
            if (lent) { set("unavailable", "The camera is being sent live to another screen."); return; }
            lent = true;
            held = cam != null || thread != null;
            if (session != null && ("on".equals(state) || held)) {
                close();
                room = null;
                set("unavailable", "The camera is being sent live to another screen.");
            }
        }
        Feeds.log("camera: lent to a live route");
        if (held) try { Thread.sleep(700); } catch (InterruptedException e) { } // close() releases it on the camera's thread
    }

    /** The page stopped sending: the feed takes the camera back if its session still wants it. */
    void reclaim() {
        boolean again;
        synchronized (this) {
            if (!lent) return;
            lent = false;
            again = session != null && "unavailable".equals(state);
        }
        Feeds.log("camera: back from the live route");
        if (again) open();
    }

    private void open() {
        final int g;
        if (lent) return;
        synchronized (this) { g = ++gen; error = null; }
        File test = feeds.testFile("camera.jpg");
        if (test != null) {
            Bitmap b = BitmapFactory.decodeFile(test.getPath());
            if (b == null) { fail(g, test.getName() + ": not a picture Android can read."); return; }
            synchronized (this) {
                if (g != gen) return;
                photo = b;
                startThread(g);
                set("on", null);
            }
            Feeds.log("camera: on, " + test.getName());
            return;
        }
        // No camera is no one's fault: the page shows nothing for "unavailable".
        if (!Feeds.hasCamera(feeds.context)) { fail(g, "This screen has no camera."); return; }
        if (!feeds.host.permission(Manifest.permission.CAMERA)) {
            synchronized (this) { if (g == gen) { close(); set("denied", "Android didn't allow the camera. Allow it in Settings › Apps › Kyle Screens."); } }
            return;
        }
        synchronized (this) {
            if (g != gen) return;
            startThread(g);
            handler.post(new Runnable() { @Override public void run() { openCamera(g); } });
        }
        long deadline = SystemClock.elapsedRealtime() + 15000;
        synchronized (this) {
            while (g == gen && !"on".equals(state) && !"unavailable".equals(state) && SystemClock.elapsedRealtime() < deadline) {
                try { wait(200); } catch (InterruptedException e) { break; }
            }
        }
        synchronized (this) {
            if (g == gen && !"on".equals(state) && !"unavailable".equals(state)) fail(g, "The camera didn't start in 15 s.");
        }
    }

    private void startThread(final int g) {
        thread = new HandlerThread("kyle-camera");
        thread.start();
        handler = new Handler(thread.getLooper());
        handler.postDelayed(new Runnable() { @Override public void run() {
            if (!current(g)) return;
            look();
            handler.postDelayed(this, EVERY_MS);
        } }, 1500);
    }

    /** On the camera's thread. */
    @SuppressWarnings("deprecation")
    private void openCamera(int g) {
        try {
            int pick = 0;
            Camera.CameraInfo info = new Camera.CameraInfo();
            for (int i = 0; i < Camera.getNumberOfCameras(); i++) {
                Camera.getCameraInfo(i, info);
                if (info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT) { pick = i; break; }
            }
            Camera.getCameraInfo(pick, info);
            Camera c = Camera.open(pick);
            Camera.Parameters p = c.getParameters();
            Camera.Size best = null;
            for (Camera.Size s : p.getSupportedPreviewSizes()) {
                // The largest up to 1280 wide: enough for a still, small enough for the device.
                if (s.width <= 1280 && (best == null || s.width * s.height > best.width * best.height)) best = s;
            }
            if (best != null) p.setPreviewSize(best.width, best.height);
            p.setPreviewFormat(ImageFormat.NV21);
            List<String> focus = p.getSupportedFocusModes();
            if (focus != null && focus.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO)) p.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO);
            c.setParameters(p);
            Camera.Size size = c.getParameters().getPreviewSize();
            texture = new SurfaceTexture(10); // no view: the preview goes nowhere, frames come to the callback
            c.setPreviewTexture(texture);
            final int bytes = size.width * size.height * 3 / 2;
            c.addCallbackBuffer(new byte[bytes]);
            c.addCallbackBuffer(new byte[bytes]);
            c.setPreviewCallbackWithBuffer(new Camera.PreviewCallback() {
                private long lastKept = 0;
                @Override public void onPreviewFrame(byte[] data, Camera camera) {
                    long now = SystemClock.elapsedRealtime();
                    // Keep about 2 a second; the rest go straight back.
                    if (now - lastKept > 500) { lastKept = now; frame = data.clone(); } // a copy: the buffer goes straight back
                    camera.addCallbackBuffer(data);
                }
            });
            c.setErrorCallback(new Camera.ErrorCallback() {
                @Override public void onError(int err, Camera camera) { failFrom(camera, "The camera stopped (" + err + ")."); }
            });
            c.startPreview();
            synchronized (this) {
                if (g != gen) { c.release(); return; }
                cam = c;
                width = size.width;
                height = size.height;
                rotation = info.orientation;
                set("on", null);
            }
            Feeds.log("camera: on, camera " + pick + " " + size.width + "x" + size.height + (info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT ? " front" : " back"));
        } catch (Exception e) {
            fail(g, "The camera didn't open (another app may hold it): " + e.getMessage());
        }
    }

    private void failFrom(Camera c, String message) {
        int g;
        synchronized (this) { if (c != cam) return; g = gen; }
        fail(g, message);
    }

    private synchronized void close() {
        gen++;
        final Camera c = cam;
        final SurfaceTexture t = texture;
        final HandlerThread th = thread;
        cam = null; texture = null; thread = null; handler = null; frame = null; photo = null;
        if (th != null) {
            new Handler(th.getLooper()).post(new Runnable() { @Override public void run() {
                if (c != null) { try { c.setPreviewCallbackWithBuffer(null); c.stopPreview(); } catch (Exception e) { } c.release(); }
                if (t != null) t.release();
                th.quitSafely();
            } });
        }
    }

    private synchronized void fail(int g, String message) {
        if (g != gen) return;
        close();
        Feeds.log("camera: " + message);
        set("unavailable", message);
    }

    private synchronized void set(String st, String err) {
        boolean changed = !st.equals(state) || err != null;
        state = st;
        error = "denied".equals(st) || "unavailable".equals(st) ? err : null;
        notifyAll();
        if (changed) feeds.tell("__kyleCamera", status());
    }

    private synchronized boolean current(int g) { return g == gen; }

    // ---- looking, here

    /** The current picture, upright, at most maxSide on its longer side. Null when there's none yet. */
    private Bitmap picture(int maxSide) {
        Bitmap src;
        int rot;
        Bitmap p = photo;
        if (p != null) { src = p; rot = 0; }
        else {
            byte[] f = frame;
            int w = width, h = height;
            if (f == null || w == 0) return null;
            ByteArrayOutputStream j = new ByteArrayOutputStream();
            if (!new YuvImage(f, ImageFormat.NV21, w, h, null).compressToJpeg(new Rect(0, 0, w, h), 90, j)) return null;
            src = BitmapFactory.decodeByteArray(j.toByteArray(), 0, j.size());
            if (src == null) return null;
            rot = rotation;
        }
        float s = Math.min(1f, (float) maxSide / Math.max(src.getWidth(), src.getHeight()));
        Matrix m = new Matrix();
        m.postScale(s, s);
        if (rot != 0) m.postRotate(rot);
        Bitmap out = Bitmap.createBitmap(src, 0, 0, src.getWidth(), src.getHeight(), m, true);
        // createBitmap gives back its source when there's nothing to do; callers recycle what they get, never the test photo.
        if (out == p) out = p.copy(p.getConfig(), false);
        if (src != p && src != out) src.recycle();
        return out;
    }

    /** People, faces and light, every 10 s. */
    private void look() {
        Bitmap b = picture(640);
        if (b == null) return;
        try {
            // FaceDetector wants RGB_565 and an even width.
            int w = b.getWidth() & ~1, h = b.getHeight();
            Bitmap rgb = b.copy(Bitmap.Config.RGB_565, false);
            if (rgb.getWidth() != w) { Bitmap c = Bitmap.createBitmap(rgb, 0, 0, w, h); rgb.recycle(); rgb = c; }
            FaceDetector.Face[] found = new FaceDetector.Face[20];
            int faces = new FaceDetector(w, h, found.length).findFaces(rgb, found);
            int sure = 0;
            for (int i = 0; i < faces; i++) if (found[i] != null && found[i].confidence() >= 0.4f) sure++;
            rgb.recycle();
            room = new JSONObject().put("people", sure).put("faces", sure).put("light", Math.round(brightness(b) * 100) / 100.0);
        } catch (Exception e) {
            Feeds.log("camera: look failed: " + e);
        } finally {
            b.recycle();
        }
    }

    static double brightness(Bitmap b) {
        int w = b.getWidth(), h = b.getHeight(), step = Math.max(1, Math.max(w, h) / 160);
        long sum = 0, n = 0;
        for (int y = 0; y < h; y += step) for (int x = 0; x < w; x += step) {
            int c = b.getPixel(x, y);
            sum += (299 * ((c >> 16) & 0xff) + 587 * ((c >> 8) & 0xff) + 114 * (c & 0xff)) / 1000;
            n++;
        }
        return n == 0 ? 0 : sum / (255.0 * n);
    }

    /** A JPEG from the camera now, at most 1280 px, or why not. */
    byte[] still() throws AppError {
        synchronized (this) {
            if (!"on".equals(state)) {
                String why = "off".equals(state) ? "The camera is turned off on the screen."
                        : "unavailable".equals(state) || "denied".equals(state) ? (error != null ? error : "This screen has no camera.")
                        : "This screen's camera isn't on.";
                throw new AppError("unavailable", why);
            }
        }
        long deadline = SystemClock.elapsedRealtime() + 3000;
        Bitmap b;
        while ((b = picture(1280)) == null && SystemClock.elapsedRealtime() < deadline) {
            try { Thread.sleep(100); } catch (InterruptedException e) { break; }
        }
        if (b == null) throw new AppError("failed", "The camera gave no picture.");
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        b.compress(Bitmap.CompressFormat.JPEG, 82, out);
        b.recycle();
        feeds.tell("__kyleCameraStill", null);
        Feeds.log("camera: took a still for the agent, " + out.size() / 1024 + " KB");
        return out.toByteArray();
    }
}
