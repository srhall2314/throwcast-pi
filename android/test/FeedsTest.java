package ai.instantcontext.kyle.frame.feeds;

import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

import org.json.JSONObject;

/**
 * The feeds' parts with no Android in them (feeds/Level, Wav, Sense), on a desktop JVM: the level meter, the test
 * WAV reader, and sense's readings, change key and posting. The mic and camera themselves need a device (README).
 */
public class FeedsTest {
    static int passed = 0, failed = 0;

    static void check(String name, boolean ok) {
        if (ok) passed++; else { failed++; System.out.println("FAIL " + name); }
    }

    public static void main(String[] a) throws Exception {
        level();
        wav();
        sense();
        streams();
        leased();
        wave();
        modules();
        System.out.println("feeds: " + passed + " passed, " + failed + " failed");
        if (failed > 0) System.exit(1);
    }

    static void level() {
        Level l = new Level();
        float[] quiet = new float[800], loud = new float[800];
        Arrays.fill(loud, 0.1f); // -20 dBFS: the top of the scale
        check("level: silence is 0", l.measure(quiet, 800, 0) == 0);
        check("level: too soon gives none", l.measure(loud, 800, 0.01) == -1);
        double up = l.measure(loud, 800, 0.2);
        check("level: quick up (0.6 of the way each time, also between levels it sends)", Math.abs(up - 0.84) < 0.01);
        double down = l.measure(quiet, 800, 0.4);
        check("level: slow down", down > 0.4 && down < up);
        Level m = new Level();
        Arrays.fill(loud, 0.001f); // -60 dBFS: the bottom
        check("level: -60 dBFS is 0", m.measure(loud, 800, 0) == 0);
    }

    static byte[] wavBytes(int rate, int channels, short[] samples) {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        int data = samples.length * 2;
        b.write('R'); b.write('I'); b.write('F'); b.write('F'); le32(b, 36 + data);
        b.write('W'); b.write('A'); b.write('V'); b.write('E');
        b.write('f'); b.write('m'); b.write('t'); b.write(' '); le32(b, 16);
        le16(b, 1); le16(b, channels); le32(b, rate); le32(b, rate * channels * 2); le16(b, channels * 2); le16(b, 16);
        b.write('d'); b.write('a'); b.write('t'); b.write('a'); le32(b, data);
        for (short s : samples) le16(b, s);
        return b.toByteArray();
    }

    static void le16(ByteArrayOutputStream b, int v) { b.write(v & 0xff); b.write((v >> 8) & 0xff); }
    static void le32(ByteArrayOutputStream b, int v) { le16(b, v & 0xffff); le16(b, (v >> 16) & 0xffff); }

    static void wav() throws Exception {
        short[] s = new short[16000];
        for (int i = 0; i < s.length; i++) s[i] = (short) (i % 2 == 0 ? 16384 : -16384);
        float[] f = Wav.parse(wavBytes(16000, 1, s), "t.wav");
        check("wav: 16 kHz mono as is", f.length == 16000 && Math.abs(f[0] - 0.5f) < 1e-6 && Math.abs(f[1] + 0.5f) < 1e-6);
        short[] st = new short[8000 * 2];
        for (int i = 0; i < 8000; i++) { st[2 * i] = 16384; st[2 * i + 1] = 0; }
        float[] g = Wav.parse(wavBytes(8000, 2, st), "s.wav");
        check("wav: 8 kHz stereo to 16 kHz mono", g.length == 16000 && Math.abs(g[100] - 0.25f) < 1e-6);
        boolean threw = false;
        try { Wav.parse("RIFF....WAVEjunk".getBytes("ASCII"), "x.wav"); } catch (java.io.IOException e) { threw = true; }
        check("wav: no audio is an error", threw);
        threw = false;
        try { Wav.parse("hello".getBytes("ASCII"), "x.wav"); } catch (java.io.IOException e) { threw = e.getMessage().contains("not a WAV"); }
        check("wav: not a WAV", threw);
    }

    static class FakeRoom implements Sense.Room {
        String mic = "listening", cam = "on";
        List<Double> levels = new ArrayList<Double>();
        long heard = -1;
        JSONObject camRoom;
        public String micState() { return mic; }
        public List<Double> takeLevels() { List<Double> l = levels; levels = new ArrayList<Double>(); return l; }
        public double level() { return 0.5; }
        public long heardAgoMs() { return heard; }
        public String cameraState() { return cam; }
        public JSONObject cameraRoom() { return camRoom; }
    }

    static void sense() throws Exception {
        final FakeRoom room = new FakeRoom();
        room.camRoom = new JSONObject().put("people", 2).put("faces", 2).put("light", 0.4);
        Sense.Device dev = new Sense.Device() { public JSONObject read() {
            try { return new JSONObject().put("power", "ac").put("network", "wifi").put("display_asleep", false); } catch (Exception e) { return null; }
        } };
        final List<JSONObject> posts = new ArrayList<JSONObject>();
        final int[] answer = { 1 };
        Sense s = new Sense(room, dev, new Sense.Post() { public int post(JSONObject i) { posts.add(i); return answer[0]; } });
        s.log = new Sense.Log() { public void line(String t) { } };

        JSONObject r = s.reading(Arrays.asList(0.0, 0.25, 0.5));
        JSONObject rr = r.getJSONObject("room");
        check("sense: kind", "sense".equals(r.getString("kind")));
        check("sense: dBFS from the levels' mean", rr.getInt("sound_dbfs") == -50);
        check("sense: quiet without loud levels or a line", !rr.getBoolean("talking"));
        check("sense: camera counts", rr.getInt("people") == 2 && rr.getDouble("light") == 0.4);
        check("sense: device fields as read", "wifi".equals(r.getJSONObject("device").getString("network")));
        room.heard = 3000;
        check("sense: a line 3 s ago is talking", s.reading(Arrays.asList(0.1)).getJSONObject("room").getBoolean("talking"));
        room.heard = -1;
        check("sense: mostly loud is talking", s.reading(Arrays.asList(0.7, 0.8, 0.1)).getJSONObject("room").getBoolean("talking"));
        room.mic = "muted"; room.cam = "off";
        JSONObject m = s.reading(null).getJSONObject("room");
        check("sense: muted has no level, camera off no counts", !m.has("sound_dbfs") && !m.has("people") && "muted".equals(m.getString("mic")) && "off".equals(m.getString("camera")));
        room.mic = "listening"; room.cam = "on";

        // Same band: same key. Another 10 dB band, or someone walks in: a new key.
        String k1 = Sense.key(s.reading(Arrays.asList(0.25))), k2 = Sense.key(s.reading(Arrays.asList(0.26)));
        check("sense: key ignores small changes", k1.equals(k2));
        check("sense: key sees a louder room", !k1.equals(Sense.key(s.reading(Arrays.asList(0.6)))));
        room.camRoom.put("people", 3);
        check("sense: key sees people", !k1.equals(Sense.key(s.reading(Arrays.asList(0.25)))));
        check("sense: band of -60 is 0, of -55 is 0, of -50 is 1",
                Sense.key(new JSONObject().put("room", new JSONObject().put("sound_dbfs", -60))).contains("|0|")
                && Sense.key(new JSONObject().put("room", new JSONObject().put("sound_dbfs", -55))).contains("|0|")
                && Sense.key(new JSONObject().put("room", new JSONObject().put("sound_dbfs", -50))).contains("|1|"));

        // The watch loop on a fake clock: a reading every 5 ticks, sent on change or after 60 s, stopped by the session's end.
        final long[] now = { 0 };
        s.clock = new Sense.Clock() {
            public long millis() { return now[0]; }
            public void sleep(long ms) { now[0] += ms; if (now[0] > 200000) throw new RuntimeException("ran too long"); }
        };
        room.levels.add(0.25);
        s.start("sess-1"); s.stop(); // a real thread, stopped at once; the loop below runs on this one
        Thread.sleep(50);
        posts.clear();
        final java.lang.reflect.Method watch = Sense.class.getDeclaredMethod("watch", String.class, int.class, long.class);
        watch.setAccessible(true);
        java.lang.reflect.Field gen = Sense.class.getDeclaredField("gen");
        gen.setAccessible(true);
        java.lang.reflect.Field sess = Sense.class.getDeclaredField("session");
        sess.setAccessible(true);
        sess.set(s, "sess-2");
        final int g = gen.getInt(s);
        // After 70 s of the same room, end the session on the next post.
        s.clock = new Sense.Clock() {
            public long millis() { return now[0]; }
            public void sleep(long ms) { now[0] += ms; if (now[0] >= 70000) answer[0] = 2; if (now[0] > 200000) throw new RuntimeException("ran too long"); }
        };
        now[0] = 0;
        watch.invoke(s, "sess-2", g, 1000L);
        check("sense: first reading at 5 s, then the minute's, then stopped", posts.size() == 3);
        check("sense: readings carry the session", "sess-2".equals(posts.get(0).getString("session")));
        check("sense: stopped when the session ended", sess.get(s) == null);
    }

    static void streams() throws Exception {
        final FakeRoom room = new FakeRoom();
        room.camRoom = new JSONObject().put("people", 1).put("faces", 1).put("light", 0.5);
        Sense.Device dev = new Sense.Device() { public JSONObject read() {
            try { return new JSONObject().put("cpu", 12).put("memory", 40).put("power", "ac").put("network", "wifi").put("wifi_rssi", -55); } catch (Exception e) { return null; }
        } };
        final List<JSONObject> posts = new ArrayList<JSONObject>();
        Sense s = new Sense(room, dev, new Sense.Post() { public int post(JSONObject i) { posts.add(i); return 1; } });
        s.log = new Sense.Log() { public void line(String t) { } };
        JSONObject in = s.items(s.reading(Arrays.asList(0.5)));
        org.json.JSONArray items = in.getJSONArray("items");
        check("streams: kind stream, two items", "stream".equals(in.getString("kind")) && items.length() == 2);
        JSONObject r = items.getJSONObject(0), m = items.getJSONObject(1);
        check("streams: room then machine", "room".equals(r.getString("stream")) && "machine".equals(m.getString("stream")));
        check("streams: v, id, seq, ISO time", r.getInt("v") == 1 && r.getString("id").matches("[A-Za-z0-9_-]{8,64}") && r.getInt("seq") == m.getInt("seq")
                && r.getString("t").matches("\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}\\.\\d{3}Z"));
        check("streams: machine names as the Mac's", m.getJSONObject("data").getInt("cpu_pct") == 12 && m.getJSONObject("data").getInt("memory_pct") == 40 && !m.getJSONObject("data").has("cpu"));
        check("streams: summaries", r.getString("summary").contains("1 people") && m.getString("summary").contains("CPU 12%"));
        JSONObject now = (JSONObject) s.run("now", new JSONObject());
        check("streams: sense.now gives machine as the stream names it", now.getJSONObject("device").getInt("cpu_pct") == 12);

        // A Kyle that takes the declaration gets items; one that refuses gets kind sense.
        final java.lang.reflect.Method watch = Sense.class.getDeclaredMethod("watch", String.class, int.class, long.class);
        watch.setAccessible(true);
        java.lang.reflect.Field gen = Sense.class.getDeclaredField("gen");
        gen.setAccessible(true);
        for (final boolean take : new boolean[] { true, false }) {
            posts.clear();
            s.declare = new Sense.Declare() { public boolean declare() { return take; } };
            final long[] t = { 0 };
            s.clock = new Sense.Clock() {
                public long millis() { return t[0]; }
                public void sleep(long ms) { t[0] += ms; if (t[0] > 6000) throw new RuntimeException("enough"); }
            };
            try { watch.invoke(s, "sess-s", gen.getInt(s), 1000L); } catch (java.lang.reflect.InvocationTargetException e) { }
            check("streams: declared " + take + " sends kind " + (take ? "stream" : "sense"), posts.size() == 1 && (take ? "stream" : "sense").equals(posts.get(0).getString("kind")) && "sess-s".equals(posts.get(0).getString("session")));
        }
    }

    /** A leased screen : streams refused (403), so room-only kind sense; all refused, sense stops. */
    static void leased() throws Exception {
        final FakeRoom room = new FakeRoom();
        room.camRoom = new JSONObject().put("people", 1).put("faces", 1).put("light", 0.5);
        Sense.Device dev = new Sense.Device() { public JSONObject read() {
            try { return new JSONObject().put("cpu", 12).put("power", "ac"); } catch (Exception e) { return null; }
        } };
        final List<JSONObject> posts = new ArrayList<JSONObject>();
        final boolean[] roomTaken = { true };
        Sense s = new Sense(room, dev, new Sense.Post() { public int post(JSONObject i) {
            posts.add(i);
            if ("stream".equals(i.optString("kind"))) return 3;
            return roomTaken[0] ? 1 : 3;
        } });
        s.log = new Sense.Log() { public void line(String t) { } };
        s.declare = new Sense.Declare() { public boolean declare() { return true; } };
        final java.lang.reflect.Method watch = Sense.class.getDeclaredMethod("watch", String.class, int.class, long.class);
        watch.setAccessible(true);
        java.lang.reflect.Field gen = Sense.class.getDeclaredField("gen");
        gen.setAccessible(true);
        java.lang.reflect.Field sess = Sense.class.getDeclaredField("session");
        sess.setAccessible(true);
        final long[] t = { 0 };
        s.clock = new Sense.Clock() {
            public long millis() { return t[0]; }
            public void sleep(long ms) { t[0] += ms; if (t[0] > 70000) throw new RuntimeException("enough"); }
        };
        sess.set(s, "lease-1");
        try { watch.invoke(s, "lease-1", gen.getInt(s), 1000L); } catch (java.lang.reflect.InvocationTargetException e) { }
        check("lease: streams refused once, then kind sense", posts.size() >= 3 && "stream".equals(posts.get(0).getString("kind")) && "sense".equals(posts.get(1).getString("kind")));
        JSONObject p1 = posts.get(1);
        check("lease: room only, no device state", p1.has("room") && !p1.has("device") && "lease-1".equals(p1.getString("session")));
        boolean noStream = true;
        for (int i = 1; i < posts.size(); i++) if (!"sense".equals(posts.get(i).getString("kind"))) noStream = false;
        check("lease: no more stream posts in that session", noStream);

        // Mic and camera both off for the guest: the room is refused too, and sense stops.
        posts.clear();
        roomTaken[0] = false;
        t[0] = 0;
        sess.set(s, "lease-2");
        try { watch.invoke(s, "lease-2", gen.getInt(s), 1000L); } catch (java.lang.reflect.InvocationTargetException e) { }
        check("lease: everything refused stops sense", posts.size() == 2 && sess.get(s) == null);
    }

    static void wave() {
        Wave w = new Wave(16000);
        final List<String> frames = new ArrayList<String>();
        w.sink = new Wave.Sink() { public void frame(int seq, int[] peaks, int rms) { frames.add(Wave.json(seq, peaks, rms)); } };
        float[] x = new float[16000];
        for (int i = 0; i < x.length; i++) x[i] = (float) (0.5 * Math.sin(i / 10.0));
        w.feed(x, x.length);
        check("wave: off sends nothing", frames.isEmpty());
        w.set(true);
        w.feed(x, 800);
        w.feed(x, x.length - 800);
        check("wave: about 30 frames a second", frames.size() >= 29 && frames.size() <= 31);
        check("wave: 64 peaks, seq from 1", frames.get(0).startsWith("{\"seq\":1,\"peaks\":[") && frames.get(0).split(",").length == 66);
        check("wave: half scale is about 89", Wave.scale(0.5) == 89 && Wave.scale(0) == 0 && Wave.scale(1) == 100);
    }

    static void modules() throws Exception {
        org.json.JSONArray streams = new org.json.JSONArray("[{\"name\":\"room\",\"about\":\"a\"},{\"name\":\"machine\",\"about\":\"b\"},{\"name\":\"waveform\",\"about\":\"c\"}]");
        final JSONObject m = ModulesMessage.of("0.11.0", true, streams);
        org.json.JSONArray parts = m.getJSONArray("modules");
        check("modules: protocol 1.7, base, screens and sense", "modules".equals(m.getString("type")) && "1.7".equals(m.getString("protocol")) && parts.length() == 3
                && "base".equals(parts.getJSONObject(0).getString("name")) && "screens".equals(parts.getJSONObject(1).getString("name")) && "sense".equals(parts.getJSONObject(2).getString("name")));
        check("modules: machine is the device's own", parts.getJSONObject(0).getJSONArray("streams").length() == 1 && "machine".equals(parts.getJSONObject(0).getJSONArray("streams").getJSONObject(0).getString("name")));
        org.json.JSONArray s = parts.getJSONObject(2).getJSONArray("streams");
        check("modules: a mic is a transcript stream, with room and waveform", s.length() == 3 && "transcript".equals(s.getJSONObject(0).getString("kind")) && "room".equals(s.getJSONObject(1).getString("name")));
        check("modules: no mic, no transcript", !ModulesMessage.of("0.11.0", false, streams).toString().contains("transcript"));

        final String[] cookie = { null };
        final boolean[] takes = { false };
        final int[] sent = { 0 };
        ModulesMessage t = new ModulesMessage(new ModulesMessage.Screen() {
            public String cookie() { return cookie[0]; }
            public JSONObject message() { return m; }
            public JSONObject send(JSONObject x) { sent[0]++; return takes[0] ? new JSONObject() : null; }
        }, new Sense.Log() { public void line(String l) { } });
        check("modules: nothing before there's a cookie", !t.tellOnce() && sent[0] == 0);
        cookie[0] = "a";
        check("modules: tried again until Kyle takes it", !t.tellOnce() && !t.tellOnce() && sent[0] == 2);
        takes[0] = true;
        check("modules: then once", t.tellOnce() && t.tellOnce() && sent[0] == 3);
        check("modules: again at a session's start", t.tell() && sent[0] == 4);
        cookie[0] = "b";
        check("modules: again when it's connected again", t.tellOnce() && t.tellOnce() && sent[0] == 5);
    }
}
