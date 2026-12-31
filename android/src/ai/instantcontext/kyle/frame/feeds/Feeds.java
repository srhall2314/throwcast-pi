package ai.instantcontext.kyle.frame.feeds;

import android.content.Context;
import android.content.pm.PackageManager;
import android.hardware.Camera;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.os.SystemClock;
import android.util.Log;

import java.io.File;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.List;

import org.json.JSONArray;
import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;

/**
 * Feeds (0.9): the screen's mic, camera and readings in a live session, the same contract as Kyle Screens on a
 * Mac and the Pi 0.9 (live sessions; the page, "the screen's mic" and "camera and
 * readings"). The page starts them with the session over KyleNative (modules mic, camera, sense) and shows a
 * button for each; this sends what they find to Kyle as live input, as the screen (its cookie). Speech becomes
 * text on the device and frames are looked at on the device: only text, levels and counts leave it, and a still
 * when the agent asks for one (live.look source "camera").
 *
 * Testing without the hardware: put mic.wav (16-bit) and camera.jpg in the app's external files folder,
 * /sdcard/Android/data/ai.instantcontext.kyle.frame/files/test/ (adb push; no root), and they stand in for them.
 * Logs: adb logcat -s KyleFeeds
 */
public final class Feeds {
    static final String TAG = "KyleFeeds";

    /** What the feeds need from the activity. */
    public interface Host {
        /** Runs a script in the screen page's main frame (window.__kyleMic and friends). */
        void eval(String js);
        /** The screen's cookie header for Kyle, or null before pairing. */
        String cookie();
        /** Asks Android for a runtime permission (a device owner grants it to itself); true when granted. Blocks. */
        boolean permission(String name);
        /** screen.sleep has the display dark. */
        boolean displayAsleep();
        /** Seconds since someone last touched the screen or pressed a key. */
        long idleSeconds();
    }

    final Context context;
    final String origin;
    final Host host;
    final Mic mic;
    final CameraFeed camera;
    final Sense sense;
    final SpeechPack pack;
    final ModulesMessage modules;
    /** What the user agent said at start (tokens): Android's input list can change its answer later on some frames. */
    final boolean micListed, cameraListed;

    public Feeds(Context context, String origin, Host host) {
        this.context = context.getApplicationContext();
        this.origin = origin;
        this.host = host;
        List<String> listed = tokens(this.context);
        micListed = listed.contains("mic");
        cameraListed = listed.contains("camera");
        pack = new SpeechPack(this.context);
        mic = new Mic(this);
        camera = new CameraFeed(this);
        sense = new Sense(new Sense.Room() {
            @Override public String micState() { return mic.state; }
            @Override public List<Double> takeLevels() {
                synchronized (mic.levels) { List<Double> l = new ArrayList<Double>(mic.levels); mic.levels.clear(); return l; }
            }
            @Override public double level() { return mic.level; }
            @Override public long heardAgoMs() { return mic.lastHeard == 0 ? -1 : SystemClock.elapsedRealtime() - mic.lastHeard; }
            @Override public String cameraState() { return camera.state(); }
            @Override public JSONObject cameraRoom() { return camera.room; }
        }, new Machine(this.context, host), new Sense.Post() {
            @Override public int post(JSONObject input) { return Feeds.this.post(input); }
        });
        sense.log = new Sense.Log() { @Override public void line(String text) { Log.i(TAG, text); } };
        final Machine machineProbe = new Machine(this.context, host);
        // What Kyle knows of this screen, module by module: at start, when it's connected again, and at each session's start.
        modules = new ModulesMessage(new ModulesMessage.Screen() {
            private JSONObject message;
            @Override public String cookie() { return Feeds.this.host.cookie(); }
            @Override public JSONObject message() throws Exception {
                // Once a run: a reading that comes and goes (the network's name) isn't a change to tell.
                if (message == null) message = ModulesMessage.of(version(Feeds.this.context), micListed, declared(machineProbe.read()));
                return message;
            }
            @Override public JSONObject send(JSONObject m) { return Feeds.this.send(m); }
        }, sense.log);
        sense.declare = new Sense.Declare() { @Override public boolean declare() { return modules.tell(); } };
        modules.watch();
    }

    private static String version(Context c) {
        try { return c.getPackageManager().getPackageInfo(c.getPackageName(), 0).versionName; } catch (PackageManager.NameNotFoundException e) { return "0"; }
    }

    /**
     * The streams this screen has (device streams, 0.10; sent in ModulesMessage): what each holds in plain words, and the numbers worth
     * charting, from what this device has. Fields are this device's own, as Kyle Screens and the Pi declare theirs.
     */
    JSONArray declared(JSONObject sample) throws Exception {
        boolean micOk = micListed, camOk = cameraListed;
        String roomAbout = "What this screen's mic and camera pick up: their state";
        JSONArray roomChart = new JSONArray();
        if (micOk) { roomAbout += ", sound level (sound_dbfs, not calibrated), talking"; roomChart.put("sound_dbfs"); }
        if (camOk) { roomAbout += ", people and faces the camera sees (wherever it points), light 0-1"; roomChart.put("people").put("light"); }
        String about = "This Android screen: heat (thermal" + (sample.has("temp_c") ? ", SoC temperature temp_c" : "") + ")";
        JSONArray chart = new JSONArray();
        if (sample.has("cpu")) { about += ", CPU use (cpu_pct)"; chart.put("cpu_pct"); }
        about += ", memory use (memory_pct)";
        chart.put("memory_pct");
        if (sample.has("temp_c")) chart.put("temp_c");
        if (sample.has("battery")) { about += ", power and battery (battery_pct, charging)"; chart.put("battery_pct"); } else about += ", power";
        about += ", idle seconds, display asleep, network";
        if (sample.has("wifi_rssi") || "wifi".equals(sample.optString("network"))) { about += ", Wi-Fi signal (wifi_rssi dBm)"; chart.put("wifi_rssi"); }
        about += ", uptime";
        JSONArray out = new JSONArray()
                .put(new JSONObject().put("name", "room").put("about", roomAbout).put("rate_hz", 0.2).put("chart", roomChart))
                .put(new JSONObject().put("name", "machine").put("about", about).put("rate_hz", 0.2).put("chart", chart));
        // The mic as a waveform, for live.route only (levels, never audio): 30 frames a second of 64 peaks, 0-100.
        if (micOk) out.put(new JSONObject().put("name", "waveform").put("about", "The mic's waveform while it listens: 30 frames a second of 64 peaks (0-100, dBFS -54...0) and rms. Levels only, no audio. For live.route to a screen.").put("rate_hz", 30).put("chart", new JSONArray().put("rms")));
        return out;
    }

    /** One page call for module mic, camera or sense: {status:"done", value} or {status:"failed", code, error}. */
    public String run(String module, String action, JSONObject args) {
        if (args == null) args = new JSONObject();
        try {
            Object v;
            if ("mic".equals(module)) v = mic.run(action, args);
            else if ("camera".equals(module)) v = camera.run(action, args);
            else if ("sense".equals(module)) v = sense.run(action, args);
            else throw new AppError("unavailable", "This screen has no " + module + "." + action + ".");
            return new JSONObject().put("status", "done").put("value", v == null ? JSONObject.NULL : v).toString();
        } catch (AppError e) {
            return failed(e.code, e.getMessage());
        } catch (Exception e) {
            Log.w(TAG, module + "." + action + " failed", e);
            return failed("failed", "It failed on the screen.");
        }
    }

    /** The page is about to send the camera live (getUserMedia): the camera feed lets go of it. */
    public void lendCamera() { camera.lend(); }
    /** Whether the camera is lent to the page. */
    public boolean cameraLent() { return camera.lent(); }
    /** The page stopped sending the camera: the camera feed takes it back. */
    public void reclaimCamera() { camera.reclaim(); }

    /** live.look source "camera": a JPEG from the camera now. */
    public byte[] still() throws AppError { return camera.still(); }

    /** The page went away (a reload, another page): everything stops, as at a session's end. */
    public void stopAll() {
        sense.stop();
        mic.stop();
        camera.stop();
    }

    static String failed(String code, String error) {
        try { return new JSONObject().put("status", "failed").put("code", code).put("error", error).toString(); }
        catch (Exception e) { return "{\"status\":\"failed\"}"; }
    }

    // ---- what this device has

    /** An input Android lists that a person could talk into (not a TV tuner or the telephony line). */
    public static boolean hasMic(Context c) {
        try {
            AudioManager am = (AudioManager) c.getSystemService(Context.AUDIO_SERVICE);
            for (AudioDeviceInfo d : am.getDevices(AudioManager.GET_DEVICES_INPUTS)) {
                int t = d.getType();
                if (t == AudioDeviceInfo.TYPE_BUILTIN_MIC || t == AudioDeviceInfo.TYPE_USB_DEVICE || t == AudioDeviceInfo.TYPE_USB_ACCESSORY
                        || t == AudioDeviceInfo.TYPE_WIRED_HEADSET || t == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || t == 22 /* TYPE_USB_HEADSET, API 26 */) return true;
            }
        } catch (Exception e) { /* no list: say no */ }
        return false;
    }

    /** Any camera Android can open (a tablet's own, or a USB webcam where the device supports one). */
    public static boolean hasCamera(Context c) {
        try { return Camera.getNumberOfCameras() > 0; } catch (Exception e) { return false; }
    }

    /** A test file (mic.wav, camera.jpg) standing in for the hardware, or null. */
    File testFile(String name) {
        File dir = context.getExternalFilesDir(null);
        File f = dir == null ? null : new File(new File(dir, "test"), name);
        return f != null && f.isFile() ? f : null;
    }

    /** The user agent's feed tokens: sense always; mic and camera when the device has them (or their test files). */
    public static List<String> tokens(Context c) {
        List<String> t = new ArrayList<String>();
        File dir = c.getExternalFilesDir(null);
        File test = dir == null ? null : new File(dir, "test");
        if (hasMic(c) || (test != null && new File(test, "mic.wav").isFile())) t.add("mic");
        if (hasCamera(c) || (test != null && new File(test, "camera.jpg").isFile())) t.add("camera");
        t.add("sense");
        return t;
    }

    // ---- to Kyle

    /** The HTTP status of this thread's last send (0 offline): a leased screen's refusals are 403. */
    private static final ThreadLocal<Integer> lastStatus = new ThreadLocal<Integer>();

    /**
     * Live input as this screen: 0 not taken, 1 taken, 2 taken and the session is over, 3 refused because the screen
     * is leased and that input doesn't go to the guest (its mic or camera is off for guests, or streams).
     */
    int post(JSONObject input) {
        JSONObject o;
        lastStatus.set(0);
        try { o = send(new JSONObject().put("v", 1).put("type", "live").put("name", "input").put("input", input)); }
        catch (Exception e) { return 0; }
        if (o == null) { Integer st = lastStatus.get(); return st != null && st == 403 ? 3 : 0; }
        return Boolean.FALSE.equals(o.opt("session")) ? 2 : 1;
    }

    /** Anything to /screen/action as this screen: Kyle's JSON answer, or null when it wasn't taken. */
    JSONObject send(JSONObject bodyJson) {
        String cookie = host.cookie();
        if (cookie == null || cookie.isEmpty()) return null;
        byte[] body;
        try { body = bodyJson.toString().getBytes("UTF-8"); } catch (Exception e) { return null; }
        for (int attempt = 0; attempt < 3; attempt++) {
            HttpURLConnection http = null;
            try {
                http = (HttpURLConnection) new URL(origin + "/screen/action").openConnection();
                http.setRequestMethod("POST");
                http.setDoOutput(true);
                http.setConnectTimeout(10000);
                http.setReadTimeout(15000);
                http.setRequestProperty("Content-Type", "application/json");
                http.setRequestProperty("Cookie", cookie);
                OutputStream out = http.getOutputStream();
                out.write(body);
                out.close();
                int status = http.getResponseCode();
                lastStatus.set(status);
                if (status == 429) { Thread.sleep(2000); continue; }
                if (status != 200) {
                    // Until it's connected, Kyle answers 403 to its modules, every 30 seconds: not worth a line each time.
                    if (status != 403 || !"modules".equals(bodyJson.optString("type"))) Log.w(TAG, bodyJson.optString("type") + " refused, HTTP " + status);
                    return null;
                }
                InputStream in = http.getInputStream();
                StringBuilder s = new StringBuilder();
                byte[] buf = new byte[4096];
                for (int n; (n = in.read(buf)) > 0; ) s.append(new String(buf, 0, n, "UTF-8"));
                in.close();
                return new JSONObject(s.toString());
            } catch (InterruptedException e) {
                return null;
            } catch (Exception e) {
                try { Thread.sleep(1000L * (1 + attempt)); } catch (InterruptedException x) { return null; }
            } finally {
                if (http != null) http.disconnect();
            }
        }
        return null;
    }

    /** window.<fn>(json) in the page; quietly nothing when there's no page. */
    void tell(String fn, Object arg) {
        host.eval("window." + fn + "&&window." + fn + "(" + (arg == null ? "" : arg.toString()) + ")");
    }

    static void log(String s) { Log.i(TAG, s); }
}
