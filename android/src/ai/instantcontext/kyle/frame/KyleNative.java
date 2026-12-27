package ai.instantcontext.kyle.frame;

import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.webkit.JavascriptInterface;

import java.security.SecureRandom;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;
import ai.instantcontext.kyle.frame.feeds.Feeds;

/**
 * The native bridge the screen page calls as window.KyleNative.run(json)
 * (the page Kyle serves). It takes one
 * command envelope and answers {"status":"done"} or {"status":"failed",
 * "error":…}; app calls (module "app", 0.7) answer {status, value} or
 * {status, code, error}.
 *
 * Android puts this object in every frame of the page, a screen app's
 * sandboxed frame too, and can't say which frame called. So:
 * - The page's main frame gets a token (evaluateJavascript runs only there) and a wrapper, window.KyleNative.run, that returns a Promise:
 *   it calls start(token, id, json), and the answer comes back to the main
 *   frame only, as window.__kyleNativeReply(id, json). A source call can take
 *   seconds, and this way the page never waits on it.
 * - app.* needs the token, except app.report (what the frame can do), which the
 *   page asks before the wrapper may be there. An app's frame has no token, so
 *   it can't reach the proxy, the keys or another app's store.
 * - chime, screen, live.look and client.update (0.8) answer the plain run(json), as in 0.6.
 * - mic, camera and sense (0.9, feeds/Feeds.java) come through start() only: they can take seconds.
 */
public class KyleNative {
    /** What this client implements, for its user agent (Kyle knows these names); mic, camera and sense follow where the device has them (Feeds.tokens). */
    public static final String MODULES = "chime; screen; capture; apps; client; publish";

    public interface Screen {
        /** Whether the page in the WebView is our screen page. */
        boolean onScreenPage();
        void sleep();
        void wake();
        /** live.look: a picture of the screen, posted to /screen/capture for this command. Null when it worked, else why not. */
        String capture(String commandId);
        /** An answer for start(): window.__kyleNativeReply(id, json) in the main frame. */
        void reply(String id, String json);
        /** Put the wrapper in the main frame now (it may not be there yet). */
        void installBridge();
        /** client.update: check for a newer version of this app now (Updater). */
        void update();
        /** live.look source "camera": a JPEG posted to /screen/capture for this command. Null when it worked, else why not. */
        String upload(String commandId, byte[] jpeg);
    }

    private final Screen screen;
    private final AppHost apps;
    private final Feeds feeds;
    private final ExecutorService pool = Executors.newCachedThreadPool();
    /** One per run of the app: only the main frame ever gets it, so it needn't change with each page. */
    private final String token = newToken();

    KyleNative(Screen screen, AppHost apps, Feeds feeds) { this.screen = screen; this.apps = apps; this.feeds = feeds; }

    String token() { return token; }

    private static String newToken() {
        byte[] b = new byte[24];
        new SecureRandom().nextBytes(b);
        StringBuilder s = new StringBuilder();
        for (byte x : b) s.append(String.format("%02x", x & 0xff));
        return s.toString();
    }

    /** The wrapper for the page's main frame (HomeActivity puts it there with evaluateJavascript). */
    static String bridgeScript(String token) {
        return "(function(){var j=window.KyleNative;if(!j||window.__kyleNativeToken===" + JSONObject.quote(token) + ")return 1;"
                + "if(typeof j.start!=='function'){j=window.__kyleNativeJava;if(!j)return 0;}"
                + "window.__kyleNativeJava=j;window.__kyleNativeToken=" + JSONObject.quote(token) + ";"
                + "var t=" + JSONObject.quote(token) + ",wait={},n=0;"
                + "window.__kyleNativeReply=function(id,r){var f=wait[id];delete wait[id];if(f)f(r);};"
                + "var w={run:function(json){return new Promise(function(res){var id='r'+(++n);wait[id]=res;j.start(t,id,json);});}};"
                + "try{Object.defineProperty(window,'KyleNative',{value:w,configurable:true,writable:true});}catch(e){window.KyleNative=w;}"
                + "return window.KyleNative===w?2:3;})()";
    }

    /** The plain call, answered at once: chime, screen, live.look and app.report. */
    @JavascriptInterface
    public String run(String json) {
        try {
            if (!screen.onScreenPage()) return failed("Not the Kyle screen page.");
            JSONObject c = new JSONObject(json);
            if ("app".equals(c.optString("module"))) {
                if ("report".equals(c.optString("action"))) {
                    screen.installBridge(); // the page is starting: the wrapper, for the calls after this one
                    return apps.run("report", null);
                }
                screen.installBridge();
                return AppHost.failed("unavailable", "Only the screen page can use the frame's app calls.");
            }
            return command(c);
        } catch (Exception e) {
            return failed(String.valueOf(e.getMessage()));
        }
    }

    /** The main frame's call (through the wrapper): any command, answered later with screen.reply(id, json). */
    @JavascriptInterface
    public void start(String t, final String id, final String json) {
        if (t == null || !t.equals(token) || id == null || id.length() > 40) return; // not the page's main frame
        if (!screen.onScreenPage()) { screen.reply(id, failed("Not the Kyle screen page.")); return; }
        pool.execute(new Runnable() { @Override public void run() {
            String r;
            try {
                JSONObject c = new JSONObject(json);
                String m = c.optString("module");
                if ("app".equals(m)) r = apps.run(c.optString("action"), c.optJSONObject("args"));
                else if ("mic".equals(m) || "camera".equals(m) || "sense".equals(m)) r = feeds.run(m, c.optString("action"), c.optJSONObject("args"));
                else r = command(c);
            } catch (Exception e) {
                r = failed(String.valueOf(e.getMessage()));
            }
            screen.reply(id, r);
        } });
    }

    private String command(JSONObject c) {
        String module = c.optString("module"), action = c.optString("action");
        JSONObject args = c.optJSONObject("args");
        if (module.equals("chime") && action.equals("play")) {
            final String sound = args != null ? args.optString("sound", "chime") : "chime";
            if (!sound.equals("chime") && !sound.equals("alert") && !sound.equals("soft")) return failed("This frame has no sound \"" + sound + "\".");
            new Thread(new Runnable() { @Override public void run() { play(sound); } }).start();
            return done();
        }
        if (module.equals("screen") && action.equals("sleep")) { screen.sleep(); return done(); }
        if (module.equals("screen") && action.equals("wake")) { screen.wake(); return done(); }
        if (module.equals("client") && action.equals("update")) { screen.update(); return done(); }
        // Live routes (0.10): the page publishes and shows them itself (WebRTC in the WebView, as Kyle Screens' page
        // does); "unavailable" tells it to use its own path. The frame only lends it the camera (HomeActivity).
        if (module.equals("live") && (action.equals("publish") || action.equals("unpublish") || action.equals("extend") || action.equals("unsubscribe")))
            return AppHost.failed("unavailable", "The page sends and shows live routes on Android.");
        if (module.equals("live") && action.equals("look") && args != null && "camera".equals(args.optString("source"))) {
            byte[] still;
            try { still = feeds.still(); } catch (AppError e) { return failed(e.getMessage()); }
            String err = screen.upload(c.optString("id"), still);
            return err == null ? done() : failed(err);
        }
        if (module.equals("live") && action.equals("look")) {
            String err = screen.capture(c.optString("id"));
            return err == null ? done() : failed(err);
        }
        return failed("This screen has no " + module + "." + action + ".");
    }

    private static String done() { return "{\"status\":\"done\"}"; }

    private static String failed(String error) {
        try { return new JSONObject().put("status", "failed").put("error", error).toString(); }
        catch (Exception e) { return "{\"status\":\"failed\"}"; }
    }

    // ---- chime: a short synthesized sound, so it needs no files and no default ringtone

    private static final int RATE = 22050;

    /** Notes as {frequency Hz, seconds, loudness 0–1}. */
    private static double[][] notesFor(String sound) {
        if ("alert".equals(sound)) return new double[][] { {880, 0.16, 0.9}, {0, 0.08, 0}, {880, 0.16, 0.9}, {0, 0.08, 0}, {880, 0.16, 0.9} };
        if ("soft".equals(sound)) return new double[][] { {659.3, 0.7, 0.45} };
        return new double[][] { {1318.5, 0.45, 0.8}, {1046.5, 0.9, 0.8} }; // chime: E6 then C6, like a doorbell
    }

    static void play(String sound) {
        double[][] notes = notesFor(sound);
        int total = 0;
        for (double[] n : notes) total += (int) (n[1] * RATE);
        short[] pcm = new short[total];
        int at = 0;
        for (double[] n : notes) {
            int len = (int) (n[1] * RATE);
            for (int i = 0; i < len; i++) {
                double t = (double) i / RATE;
                double attack = Math.min(1.0, t / 0.008);
                double decay = Math.exp(-3.2 * t / n[1]);
                double v = n[0] == 0 ? 0 : Math.sin(2 * Math.PI * n[0] * t) * attack * decay * n[2];
                pcm[at + i] = (short) (v * 0.7 * Short.MAX_VALUE);
            }
            at += len;
        }
        AudioTrack track = null;
        try {
            track = new AudioTrack(AudioManager.STREAM_MUSIC, RATE, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT, pcm.length * 2, AudioTrack.MODE_STATIC);
            track.write(pcm, 0, pcm.length);
            track.play();
            Thread.sleep((long) (1000.0 * total / RATE) + 200);
        } catch (Exception e) {
            // Nothing to tell: the ack already went.
        } finally {
            if (track != null) track.release();
        }
    }
}
