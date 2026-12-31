package ai.instantcontext.kyle.frame;

import android.app.PendingIntent;
import android.app.admin.DevicePolicyManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import org.json.JSONObject;

/**
 * The app updating itself (0.8), as the Pi's kyle-update does.
 *
 * It reads /screen/clients/android.json on Kyle ({ versionCode, versionName, apk, sha256 }),
 * and when versionCode is newer than ours it downloads the APK, checks its sha256 and
 * installs it with PackageInstaller. Android itself refuses an APK not signed with our key,
 * so a release is only ever ours.
 *
 * - Device owner (a frame, set once over ADB: README.md): the install is silent, and the frame's
 *   Home comes back on the new version.
 * - Otherwise (a tablet someone uses for other things): Android asks on screen, and
 *   someone presses Install once. BootReceiver opens the screen again after the update.
 *
 * A TV reads android-tv.json instead, for its own build: the frames' build can be Home, and some
 * TV sticks uninstall any app that can (README.md, Android TV).
 *
 * Runs a few minutes after start, every 6 hours, and on client.update. Logs: adb logcat -s KyleUpdate.
 */
public class Updater {
    static final String TAG = "KyleUpdate";
    static final String CLIENTS = Server.ORIGIN + "/screen/clients/";
    static final long FIRST_MS = 3 * 60 * 1000L, EVERY_MS = 6 * 60 * 60 * 1000L;

    private final Context ctx;
    private final ExecutorService one = Executors.newSingleThreadExecutor();
    private volatile boolean busy;

    Updater(Context context) { ctx = context.getApplicationContext(); }

    /** Check now, in the background; a check already running covers this one. */
    void check(final String why) {
        if (busy) return;
        busy = true;
        one.execute(new Runnable() { @Override public void run() {
            try { checkNow(why); }
            catch (Exception e) { Log.w(TAG, why + ": " + e); }
            finally { busy = false; }
        } });
    }

    boolean deviceOwner() {
        DevicePolicyManager dpm = (DevicePolicyManager) ctx.getSystemService(Context.DEVICE_POLICY_SERVICE);
        return dpm != null && dpm.isDeviceOwnerApp(ctx.getPackageName());
    }

    /** Android TV: it gets the TV build. */
    boolean tv() { return ctx.getPackageManager().hasSystemFeature(PackageManager.FEATURE_LEANBACK); }

    private void checkNow(String why) throws Exception {
        JSONObject m = new JSONObject(new String(get(CLIENTS + (tv() ? "android-tv.json" : "android.json")), "UTF-8"));
        int code = m.getInt("versionCode");
        String apk = m.getString("apk"), sha = m.getString("sha256");
        if (!apk.matches((tv() ? "kyle-tv" : "kyle-frame") + "-[0-9.]+\\.apk") || !sha.matches("[0-9a-f]{64}")) throw new Exception("the manifest is malformed");
        int mine = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0).versionCode;
        if (code <= mine) { Log.i(TAG, why + ": up to date (" + mine + ")"); return; }

        Log.i(TAG, why + ": " + mine + " -> " + code + " (" + m.optString("versionName") + ")");
        File f = new File(ctx.getCacheDir(), "update.apk");
        byte[] body = get(CLIENTS + apk);
        if (!hex(MessageDigest.getInstance("SHA-256").digest(body)).equals(sha)) throw new Exception("the download's sha256 doesn't match");
        FileOutputStream w = new FileOutputStream(f);
        try { w.write(body); } finally { w.close(); }
        install(f);
    }

    private void install(File f) throws Exception {
        PackageInstaller pi = ctx.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams p = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        p.setAppPackageName(ctx.getPackageName());
        int id = pi.createSession(p);
        PackageInstaller.Session s = pi.openSession(id);
        try {
            OutputStream out = s.openWrite("kyle-frame.apk", 0, f.length());
            InputStream in = new FileInputStream(f);
            try {
                byte[] buf = new byte[65536];
                for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
                s.fsync(out);
            } finally { in.close(); out.close(); }
            Intent done = new Intent(ctx, UpdateReceiver.class);
            PendingIntent pend = PendingIntent.getBroadcast(ctx, id, done, PendingIntent.FLAG_UPDATE_CURRENT);
            Log.i(TAG, "installing" + (deviceOwner() ? " (device owner: silent)" : " (Android will ask on screen)"));
            s.commit(pend.getIntentSender());
        } finally { s.close(); }
    }

    private static byte[] get(String url) throws Exception {
        HttpURLConnection http = (HttpURLConnection) new URL(url).openConnection();
        http.setConnectTimeout(15000);
        http.setReadTimeout(60000);
        http.setUseCaches(false);
        try {
            if (http.getResponseCode() != 200) throw new Exception(url + ": HTTP " + http.getResponseCode());
            InputStream in = http.getInputStream();
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            byte[] buf = new byte[65536];
            for (int n; (n = in.read(buf)) > 0; ) {
                b.write(buf, 0, n);
                if (b.size() > 50 * 1024 * 1024) throw new Exception(url + ": too big");
            }
            return b.toByteArray();
        } finally { http.disconnect(); }
    }

    private static String hex(byte[] b) {
        StringBuilder s = new StringBuilder();
        for (byte x : b) s.append(String.format("%02x", x & 0xff));
        return s.toString();
    }
}
