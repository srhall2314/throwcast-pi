package ai.instantcontext.kyle.frame.feeds;

import android.app.ActivityManager;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.net.ConnectivityManager;
import android.net.NetworkInfo;
import android.net.wifi.WifiManager;
import android.os.BatteryManager;
import android.os.PowerManager;
import android.os.SystemClock;

import java.io.BufferedReader;
import java.io.FileReader;

import org.json.JSONObject;

/**
 * The device's own state for sense: heat (Android's thermal status where it has one, Android 10+, else the SoC's
 * temperature where Android lets us read it), power and battery, load (where /proc/stat is readable: Android 8+
 * hides it), memory, idle (since the last touch or key), the display (screen.sleep), network and uptime.
 * Fields Android won't give are left out, as on the Mac and the Pi.
 */
final class Machine implements Sense.Device {
    private final Context context;
    private final Feeds.Host host;
    private long[] lastCpu;

    Machine(Context context, Feeds.Host host) { this.context = context; this.host = host; }

    @Override public JSONObject read() {
        JSONObject d = new JSONObject();
        try {
            Double t = tempC();
            String thermal = thermalStatus();
            if (thermal == null && t != null) thermal = t < 70 ? "nominal" : t < 80 ? "fair" : t < 85 ? "serious" : "critical";
            if (thermal != null) d.put("thermal", thermal);
            if (t != null) d.put("temp_c", t);
            Intent b = context.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
            boolean hasBattery = b != null && b.getBooleanExtra(BatteryManager.EXTRA_PRESENT, false) && b.getIntExtra(BatteryManager.EXTRA_SCALE, 0) > 0;
            if (hasBattery) {
                int plugged = b.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
                int status = b.getIntExtra(BatteryManager.EXTRA_STATUS, 0);
                d.put("battery", Math.round(100f * b.getIntExtra(BatteryManager.EXTRA_LEVEL, 0) / b.getIntExtra(BatteryManager.EXTRA_SCALE, 100)));
                d.put("charging", status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL);
                d.put("power", plugged != 0 ? "ac" : "battery");
            } else {
                d.put("power", "ac"); // a frame or a TV box: always on mains
            }
            Integer cpu = cpu();
            if (cpu != null) d.put("cpu", cpu);
            ActivityManager.MemoryInfo m = new ActivityManager.MemoryInfo();
            ((ActivityManager) context.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(m);
            if (m.totalMem > 0) d.put("memory", Math.round(100 * (1 - (double) m.availMem / m.totalMem)));
            d.put("idle_s", host.idleSeconds());
            d.put("display_asleep", host.displayAsleep());
            ConnectivityManager cm = (ConnectivityManager) context.getSystemService(Context.CONNECTIVITY_SERVICE);
            NetworkInfo n = cm == null ? null : cm.getActiveNetworkInfo();
            String net = n == null || !n.isConnected() ? "none" : n.getType() == ConnectivityManager.TYPE_WIFI ? "wifi"
                    : n.getType() == ConnectivityManager.TYPE_ETHERNET ? "ethernet" : n.getType() == ConnectivityManager.TYPE_MOBILE ? "cellular" : "other";
            d.put("network", net);
            if ("wifi".equals(net)) {
                try {
                    int rssi = ((WifiManager) context.getApplicationContext().getSystemService(Context.WIFI_SERVICE)).getConnectionInfo().getRssi();
                    if (rssi < 0 && rssi > -120) d.put("wifi_rssi", rssi);
                } catch (Exception e) { /* none */ }
            }
            d.put("uptime_s", SystemClock.elapsedRealtime() / 1000);
        } catch (Exception e) {
            Feeds.log("sense: device reading: " + e);
        }
        return d;
    }

    /** PowerManager.getCurrentThermalStatus (Android 10+), as the Mac's thermal states. */
    private String thermalStatus() {
        try {
            PowerManager pm = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
            int s = (Integer) PowerManager.class.getMethod("getCurrentThermalStatus").invoke(pm);
            return s <= 0 ? "nominal" : s <= 2 ? "fair" : s == 3 ? "serious" : "critical";
        } catch (Exception e) {
            return null;
        }
    }

    /** The first thermal zone, where Android lets an app read it (older devices do). */
    private static Double tempC() {
        String t = line("/sys/class/thermal/thermal_zone0/temp");
        if (t == null) return null;
        try {
            double v = Double.parseDouble(t.trim());
            if (v > 1000) v /= 1000; // millidegrees
            return v > -40 && v < 150 ? Math.round(v * 10) / 10.0 : null;
        } catch (NumberFormatException e) {
            return null;
        }
    }

    private Integer cpu() {
        String s = line("/proc/stat");
        if (s == null || !s.startsWith("cpu ")) return null;
        String[] p = s.trim().split("\\s+");
        if (p.length < 8) return null;
        long idle = Long.parseLong(p[4]) + Long.parseLong(p[5]), total = 0;
        for (int i = 1; i <= Math.min(8, p.length - 1); i++) total += Long.parseLong(p[i]);
        long[] last = lastCpu;
        lastCpu = new long[] { idle, total };
        if (last == null || total <= last[1]) return null;
        return (int) Math.round((1 - (double) (idle - last[0]) / (total - last[1])) * 100);
    }

    private static String line(String path) {
        try {
            BufferedReader r = new BufferedReader(new FileReader(path));
            try { return r.readLine(); } finally { r.close(); }
        } catch (Exception e) {
            return null;
        }
    }
}
