package ai.instantcontext.kyle.frame;

import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Locale;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import org.json.JSONArray;
import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;
import ai.instantcontext.kyle.frame.apps.AppStore;
import ai.instantcontext.kyle.frame.apps.SourceKeys;
import ai.instantcontext.kyle.frame.apps.SourceProxy;

/**
 * The frame's native half of a screen app (apps/SPEC.md), what
 * kyle-pi-helper does on the Pi. Kyle's /screen page is the Player: it frames
 * the app (sandbox="allow-scripts", an opaque origin) and runs the bridge host.
 * What needs the device it asks here over KyleNative, module "app":
 *
 * - app.report: what this screen can do for apps; the page puts it in its
 *   version 2 Kyle-Report, so Kyle knows the screen runs apps.
 * - app.keys: the page started an app; fetch its keys now.
 * - app.source: the proxy, with the owner's pinned keys.
 * - app.store: per-app JSON, with the manifest's quota.
 * - app.tts: Android's text-to-speech, when the frame has a voice.
 *
 * Keys come from /screen/keys with the screen's cookie: Kyle holds the screen's
 * configuration, never this app. Beta storage: a file in the app's own storage.
 */
final class AppHost {
    static final String TAG = "KyleApps";

    interface Cookie { String forScreen(); }

    private final Context context;
    private final Cookie cookie;
    final SourceKeys keys;
    final SourceProxy proxy;
    final AppStore store;
    private final Speech speech;

    AppHost(Context context, final String origin, Cookie cookie) {
        this.context = context;
        this.cookie = cookie;
        File root = new File(context.getFilesDir(), "apps");
        keys = new SourceKeys(new File(root, "keys.json"), new SourceKeys.Fetch() {
            @Override public JSONObject fetch() { return fetchKeys(origin + "/screen/keys"); }
        });
        SourceKeys.Clock clock = new SourceKeys.Clock() { @Override public long millis() { return System.currentTimeMillis(); } };
        proxy = new SourceProxy(keys, new File(context.getCacheDir(), "apps"), net(context), clock, new SourceProxy.Log() {
            @Override public void line(String text) { Log.i(TAG, text); }
        });
        store = new AppStore(new File(root, "store"));
        speech = new Speech(context);
    }

    /** HTTPS for sources, also trusting the bundled ISRG roots (Android 6 lacks them, so Let's Encrypt sites fail). */
    static SourceProxy.Net net(Context context) {
        try {
            java.util.List<java.io.InputStream> pems = new java.util.ArrayList<java.io.InputStream>();
            pems.add(context.getResources().openRawResource(raw(context, "isrg_root_x1")));
            pems.add(context.getResources().openRawResource(raw(context, "isrg_root_x2")));
            return SourceProxy.https(ai.instantcontext.kyle.frame.apps.ExtraRoots.factory(pems));
        } catch (Exception e) {
            Log.w(TAG, "source: bundled roots not loaded, system CAs only: " + e);
            return SourceProxy.HTTPS;
        }
    }

    /** A res/raw id by name (the build makes no R class). */
    static int raw(Context context, String name) {
        int id = context.getResources().getIdentifier(name, "raw", context.getPackageName());
        if (id == 0) throw new IllegalStateException("No res/raw/" + name + ".");
        return id;
    }

    /** What this frame can do for apps (SPEC §7). */
    JSONObject report() {
        try {
            JSONArray caps = new JSONArray().put("user");
            if (speech.ready(2000)) caps.put("tts");
            caps.put("chime").put("input").put("store").put("source");
            PackageManager pm = context.getPackageManager();
            String input = pm.hasSystemFeature(PackageManager.FEATURE_TOUCHSCREEN) ? "touch"
                    : pm.hasSystemFeature(PackageManager.FEATURE_LEANBACK) ? "remote" : "none";
            JSONArray inputs = new JSONArray();
            if (!input.equals("none")) inputs.put(input);
            return new JSONObject().put("layer", 2).put("capabilities", caps).put("inputs", inputs)
                    .put("hardware", new JSONObject().put("speaker", true)
                            .put("camera", ai.instantcontext.kyle.frame.feeds.Feeds.hasCamera(context)).put("mic", ai.instantcontext.kyle.frame.feeds.Feeds.hasMic(context)))
                    .put("owner", new JSONObject());
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** One app call: {status:"done", value} or {status:"failed", code, error}, the shape the page's nativeRun reads. */
    String run(String action, JSONObject a) {
        try {
            Object v = perform(action, a == null ? new JSONObject() : a);
            return new JSONObject().put("status", "done").put("value", v == null ? JSONObject.NULL : v).toString();
        } catch (AppError e) {
            return failed(e.code, e.getMessage());
        } catch (Exception e) {
            Log.w(TAG, "app." + action + " failed: " + e.getClass().getSimpleName());
            return failed("failed", "It failed on the frame.");
        }
    }

    static String failed(String code, String error) {
        try { return new JSONObject().put("status", "failed").put("code", code).put("error", error).toString(); }
        catch (Exception e) { return "{\"status\":\"failed\"}"; }
    }

    private Object perform(String action, JSONObject a) throws Exception {
        if ("report".equals(action)) return report();
        if ("keys".equals(action)) { // the page ran a new app: fetch its keys now
            boolean ok = keys.refresh(true);
            Log.i(TAG, ok ? "keys: refreshed, " + keys.count() + " source(s)" : "keys: couldn't fetch them; kept the ones we had");
            return null;
        }
        if (keys.stale()) new Thread(new Runnable() { @Override public void run() { keys.refresh(false); } }).start();
        if ("source".equals(action)) return proxy.request(a);
        if ("store".equals(action))
            return store.call(a.optString("app", null), a.optString("method"), a.optJSONObject("args"), a.optInt("quota_kb", 256));
        if ("tts".equals(action)) {
            String m = a.optString("method");
            if ("stop".equals(m)) { speech.stop(); return null; }
            if ("speak".equals(m)) { speech.speak(a.opt("text"), a.opt("rate")); return null; }
            throw new AppError("bad_args", "tts has no " + m + ".");
        }
        throw new AppError("unavailable", "This frame has no app." + action + ".");
    }

    /** Stop what's running: the page left the app. */
    void stop() { speech.stop(); }

    /** GET /screen/keys as this screen. Null when offline or refused: the file we have stays. */
    private JSONObject fetchKeys(String url) {
        String c = cookie.forScreen();
        if (c == null || c.isEmpty()) { Log.w(TAG, "keys: no screen identity yet"); return null; }
        HttpURLConnection http = null;
        try {
            http = (HttpURLConnection) new URL(url).openConnection();
            http.setInstanceFollowRedirects(false);
            http.setUseCaches(false);
            http.setConnectTimeout(15000);
            http.setReadTimeout(15000);
            http.setRequestProperty("Cookie", c);
            http.setRequestProperty("Cache-Control", "no-store");
            int status = http.getResponseCode();
            if (status != 200) { Log.w(TAG, "keys: HTTP " + status); return null; }
            InputStream in = http.getInputStream();
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            for (int n; (n = in.read(buf)) > 0; ) b.write(buf, 0, n);
            in.close();
            return new JSONObject(b.toString("UTF-8"));
        } catch (Exception e) {
            Log.w(TAG, "keys: fetch failed: " + e.getClass().getSimpleName());
            return null;
        } finally {
            if (http != null) http.disconnect();
        }
    }

    /** tts: Android's engine. One at a time; speak returns when it's said (or stopped), as on the Pi. */
    static final class Speech {
        private final CountDownLatch init = new CountDownLatch(1);
        private volatile boolean ok = false;
        private volatile TextToSpeech tts;
        private volatile CountDownLatch saying;
        private final Context context;

        Speech(Context context) {
            this.context = context.getApplicationContext();
            open(null);
        }

        /**
         * The default engine; a frame with no default set (the ZC002 has Pico but no
         * tts_default_synth) gets its first installed engine by name instead.
         */
        private void open(final String engine) {
            TextToSpeech.OnInitListener done = new TextToSpeech.OnInitListener() {
                @Override public void onInit(int status) {
                    boolean good = status == TextToSpeech.SUCCESS && speaks(tts);
                    Log.i(TAG, "tts: " + (engine == null ? "default engine" : engine) + (good ? " ready" : " not ready (" + status + ")"));
                    if (!good && engine == null) {
                        String other = null;
                        try { for (TextToSpeech.EngineInfo e : tts.getEngines()) { other = e.name; break; } } catch (Exception x) { }
                        if (other != null) { tts.shutdown(); open(other); return; }
                    }
                    ok = good;
                    init.countDown();
                }
            };
            tts = engine == null ? new TextToSpeech(context, done) : new TextToSpeech(context, done, engine);
            tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                @Override public void onStart(String id) { }
                @Override public void onDone(String id) { done(); }
                @SuppressWarnings("deprecation") @Override public void onError(String id) { done(); }
                @Override public void onStop(String id, boolean interrupted) { done(); }
            });
        }

        private static boolean speaks(TextToSpeech t) {
            try {
                Locale l = Locale.getDefault();
                if (t.isLanguageAvailable(l) >= TextToSpeech.LANG_AVAILABLE) { t.setLanguage(l); return true; }
                if (t.isLanguageAvailable(Locale.US) >= TextToSpeech.LANG_AVAILABLE) { t.setLanguage(Locale.US); return true; }
            } catch (Exception e) { /* no */ }
            return false;
        }

        boolean ready(long waitMs) {
            try { init.await(waitMs, TimeUnit.MILLISECONDS); } catch (InterruptedException e) { return false; }
            return ok;
        }

        private void done() { CountDownLatch s = saying; if (s != null) s.countDown(); }

        void stop() {
            if (ok) tts.stop();
            done();
        }

        void speak(Object text, Object rate) throws AppError {
            if (!(text instanceof String) || ((String) text).trim().isEmpty()) throw new AppError("bad_args", "text is the words to say.");
            if (!ready(2000)) throw new AppError("unavailable", "This frame has no voice installed.");
            String t = ((String) text).trim();
            if (t.length() > 1000) t = t.substring(0, 1000);
            float r = rate instanceof Number ? ((Number) rate).floatValue() : 1f;
            if (!(r >= 0.5f && r <= 2f)) r = 1f;
            stop();
            CountDownLatch s = new CountDownLatch(1);
            saying = s;
            tts.setSpeechRate(r);
            Bundle params = new Bundle();
            if (tts.speak(t, TextToSpeech.QUEUE_FLUSH, params, "kyle-app") != TextToSpeech.SUCCESS) {
                throw new AppError("failed", "The frame's voice didn't start.");
            }
            try { s.await(120, TimeUnit.SECONDS); } catch (InterruptedException e) { /* stopped */ }
            Log.i(TAG, "tts: " + t.length() + " characters");
        }
    }
}
