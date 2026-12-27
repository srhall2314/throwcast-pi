package ai.instantcontext.kyle.frame.feeds;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;
import java.util.UUID;

import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;

/**
 * Module sense: start {session}, stop, status, now. Readings of the room (from the mic's levels and the camera's
 * counts) and the device: it looks every second, works out a reading every 5 s, and sends one when something that
 * matters changed and at least every 60 s, as the Mac and the Pi do.
 *
 * Device streams (0.10), as Kyle Screens 0.6.1: at the session's start the screen
 * declares its streams (room, machine and, with a mic, waveform), then sends each reading as two stream items,
 * room and machine, in this device's own structure (live input kind "stream"). A Kyle that refuses the
 * declaration gets the old kind "sense" reading instead.
 * No Android here, so test.sh runs it on a desktop JVM.
 */
final class Sense {
    interface Room {
        String micState();
        /** The mic's levels since the last call, and clears them. */
        List<Double> takeLevels();
        double level();
        /** Milliseconds since the mic last heard a line; -1 for never. */
        long heardAgoMs();
        String cameraState();
        /** {people, faces, light} from the camera's last look, or null. */
        JSONObject cameraRoom();
    }
    interface Device { JSONObject read(); }
    interface Post { int post(JSONObject input); }
    /** Tells Kyle which streams this screen sends; false when Kyle won't take them (an older Kyle). */
    interface Declare { boolean declare(); }
    interface Log { void line(String text); }
    interface Clock { long millis(); void sleep(long ms) throws InterruptedException; }

    static final Clock REAL = new Clock() {
        @Override public long millis() { return System.currentTimeMillis(); }
        @Override public void sleep(long ms) throws InterruptedException { Thread.sleep(ms); }
    };

    private final Room room;
    private final Device device;
    private final Post post;
    Clock clock = REAL;
    Log log = new Log() { @Override public void line(String text) { System.out.println(text); } };
    private volatile String session;
    private int gen = 0;
    /** Null: readings go up as kind sense. */
    Declare declare;
    /** Whether this session's readings go up as stream items. */
    volatile boolean streams = false;
    /** The session Kyle said is a lease (it refused this screen's streams): room readings only, as kind sense. */
    private volatile String leased;
    private int seq = 0;

    Sense(Room room, Device device, Post post) { this.room = room; this.device = device; this.post = post; }

    Object run(String action, JSONObject a) throws AppError {
        if ("start".equals(action)) {
            String s = a.optString("session", "");
            if (s.isEmpty()) throw new AppError("bad_args", "sense.start needs the session.");
            start(s);
        } else if ("stop".equals(action)) stop();
        else if ("now".equals(action)) {
            // As the streams carry it: the page sends sense.now's room and device on a live route's channel.
            JSONObject r = reading(null);
            try { return r.put("device", machine(r.optJSONObject("device"))); } catch (Exception e) { throw new IllegalStateException(e); }
        }
        else if (!"status".equals(action)) throw new AppError("unavailable", "This screen has no sense." + action + ".");
        try { return new JSONObject().put("on", session != null); } catch (Exception e) { throw new IllegalStateException(e); }
    }

    synchronized void start(final String s) {
        if (s.equals(session)) return;
        final int g = ++gen;
        session = s;
        leased = null; // a lease's telemetry may have been turned on since (the page restarts sense): try streams again
        Thread t = new Thread(new Runnable() { @Override public void run() { watch(s, g, 1000); } }, "kyle-sense");
        t.setDaemon(true);
        t.start();
        log.line("sense: on");
    }

    synchronized void stop() {
        if (session != null) log.line("sense: off");
        gen++;
        session = null;
    }

    private synchronized boolean current(int g) { return g == gen; }

    JSONObject reading(List<Double> levels) {
        try {
            JSONObject r = new JSONObject();
            String mic = room.micState(), cam = room.cameraState();
            r.put("mic", mic).put("camera", cam);
            if ("listening".equals(mic)) {
                double sum = 0;
                int loud = 0, n = 0;
                if (levels == null || levels.isEmpty()) { sum = room.level(); n = 1; loud = sum >= 0.6 ? 1 : 0; }
                else for (double v : levels) { sum += v; n++; if (v >= 0.6) loud++; }
                // The level maps -60..-20 dBFS to 0..1: back to dBFS.
                r.put("sound_dbfs", (int) Math.round(sum / n * 40 - 60));
                long ago = room.heardAgoMs();
                r.put("talking", (ago >= 0 && ago < 10000) || (double) loud / n >= 0.4);
            }
            JSONObject c = room.cameraRoom();
            if ("on".equals(cam) && c != null) {
                for (Iterator<String> k = c.keys(); k.hasNext(); ) { String key = k.next(); if (key.equals("people") || key.equals("faces") || key.equals("light")) r.put(key, c.get(key)); }
            }
            return new JSONObject().put("kind", "sense").put("room", r).put("device", device.read());
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    /** What has to change for a reading to go up before the minute is out. */
    static String key(JSONObject r) {
        JSONObject room = r.optJSONObject("room"), d = r.optJSONObject("device");
        if (room == null) room = new JSONObject();
        if (d == null) d = new JSONObject();
        String band = room.has("sound_dbfs") ? String.valueOf((int) Math.floor((room.optInt("sound_dbfs") + 60) / 10.0)) : "-";
        return room.opt("mic") + "|" + room.opt("camera") + "|" + room.opt("people") + "|" + room.opt("talking") + "|" + band
                + "|" + d.opt("thermal") + "|" + d.opt("power") + "|" + d.opt("charging") + "|" + d.opt("display_asleep") + "|" + d.opt("network");
    }

    /** The device's reading as stream "machine" names it (the Mac's names: cpu_pct, memory_pct, battery_pct). */
    static JSONObject machine(JSONObject d) {
        JSONObject m = new JSONObject();
        if (d == null) return m;
        try {
            for (Iterator<String> k = d.keys(); k.hasNext(); ) {
                String key = k.next();
                String to = key.equals("cpu") ? "cpu_pct" : key.equals("memory") ? "memory_pct" : key.equals("battery") ? "battery_pct" : key;
                m.put(to, d.get(key));
            }
        } catch (Exception e) { throw new IllegalStateException(e); }
        return m;
    }

    private static String now(long ms) {
        SimpleDateFormat f = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US);
        f.setTimeZone(TimeZone.getTimeZone("UTC"));
        return f.format(new Date(ms));
    }

    /** A reading for a guest: the room only (kind sense), never the device's own state. */
    static JSONObject roomOnly(JSONObject r) {
        try {
            JSONObject room = r.optJSONObject("room");
            return new JSONObject().put("kind", "sense").put("room", room == null ? new JSONObject() : new JSONObject(room.toString()));
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    /** A reading as live input kind stream: two items, room and machine. */
    JSONObject items(JSONObject r) {
        try {
            String t = now(clock.millis());
            int s = ++seq;
            JSONObject room = r.optJSONObject("room"), m = machine(r.optJSONObject("device"));
            if (room == null) room = new JSONObject();
            org.json.JSONArray out = new org.json.JSONArray();
            out.put(new JSONObject().put("v", 1).put("id", UUID.randomUUID().toString()).put("stream", "room").put("t", t).put("seq", s).put("data", room).put("summary", summary("room", room)));
            out.put(new JSONObject().put("v", 1).put("id", UUID.randomUUID().toString()).put("stream", "machine").put("t", t).put("seq", s).put("data", m).put("summary", summary("machine", m)));
            return new JSONObject().put("kind", "stream").put("items", out);
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    static String summary(String stream, JSONObject d) {
        StringBuilder b = new StringBuilder();
        if ("room".equals(stream)) {
            if (d.has("sound_dbfs")) add(b, d.optInt("sound_dbfs") + " dBFS");
            if (d.has("talking")) add(b, d.optBoolean("talking") ? "talking" : "quiet");
            if (d.has("people")) add(b, d.optInt("people") + " people");
            if (d.has("light")) add(b, "light " + Math.round(d.optDouble("light") * 100) + "%");
            if (b.length() == 0) add(b, "mic " + d.optString("mic", "off") + ", camera " + d.optString("camera", "off"));
        } else {
            if (d.has("thermal")) add(b, d.optString("thermal"));
            if (d.has("temp_c")) add(b, Math.round(d.optDouble("temp_c")) + " °C");
            if (d.has("cpu_pct")) add(b, "CPU " + d.optInt("cpu_pct") + "%");
            if (d.has("memory_pct")) add(b, "memory " + d.optInt("memory_pct") + "%");
            if (d.has("battery_pct")) add(b, "battery " + d.optInt("battery_pct") + "%");
            if (d.has("wifi_rssi")) add(b, "Wi-Fi " + d.optInt("wifi_rssi") + " dBm");
        }
        return b.toString();
    }

    private static void add(StringBuilder b, String s) { if (b.length() > 0) b.append(", "); b.append(s); }

    void watch(String s, int g, long everyMs) {
        Declare d = declare;
        streams = false;
        if (d != null) {
            try { streams = d.declare(); } catch (Exception e) { streams = false; }
            if (!streams) log.line("sense: this Kyle doesn't take streams; readings go up as kind sense");
        }
        String lastKey = null;
        long lastSent = 0;
        int tick = 0;
        room.takeLevels();
        while (current(g)) {
            tick++;
            if (tick % 5 == 0) {
                JSONObject r = reading(room.takeLevels());
                String k = key(r);
                long now = clock.millis();
                if (!k.equals(lastKey) || now - lastSent >= 60000) {
                    lastKey = k;
                    lastSent = now;
                    int res;
                    boolean lease = s.equals(leased);
                    try { res = post.post((lease ? roomOnly(r) : streams ? items(r) : r).put("session", s)); } catch (Exception e) { res = 0; }
                    // A leased screen : its streams never go to a guest. The room's readings still do, for
                    // the sensors the guest's AI turned on (Kyle keeps only those), as kind sense without the device.
                    if (res == 3 && !lease && streams) {
                        leased = s;
                        log.line("sense: this screen is leased; only the room's readings go to the guest");
                        try { res = post.post(roomOnly(r).put("session", s)); } catch (Exception e) { res = 0; }
                    }
                    if (res == 3) { log.line("sense: leased with the mic and camera off for the guest; stopped"); stop(); return; }
                    if (res == 0) log.line("sense: a reading wasn't taken");
                    else if (res == 2 && current(g)) { log.line("sense: the session ended; stopped"); stop(); return; }
                }
            }
            try { clock.sleep(everyMs); } catch (InterruptedException e) { return; }
        }
    }
}
