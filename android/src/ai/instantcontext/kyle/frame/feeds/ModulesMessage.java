package ai.instantcontext.kyle.frame.feeds;

import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Everything on this screen in one message (protocol 1.7), as the Pi sends: its own parts, which Kyle calls base, screens
 * and sense, each with its streams. It replaces what Kyle had. Its actions (chime, sleep, a picture of the screen) still
 * come from the user agent's tokens. A screen that lists no transcript stream has no mic.
 *
 * Kyle gets it once for each run and each cookie, so a screen connected again says it again, and at each session's start.
 * No Android here, so test.sh runs it on a desktop JVM.
 */
final class ModulesMessage {
    static final String PROTOCOL = "1.7";
    /** How often it looks for a new cookie, or tries again when Kyle didn't take it. */
    static final long EVERY_MS = 30000;

    interface Screen {
        String cookie();
        JSONObject message() throws Exception;
        /** Kyle's answer, or null when it wasn't taken. */
        JSONObject send(JSONObject message);
    }

    private final Screen screen;
    private final Sense.Log log;
    private String sentFor;

    ModulesMessage(Screen screen, Sense.Log log) { this.screen = screen; this.log = log; }

    /** The message for these streams: this device's own ("machine") in base, what it hears and sees in sense. */
    static JSONObject of(String version, boolean mic, JSONArray streams) throws Exception {
        JSONArray own = new JSONArray(), sense = new JSONArray();
        if (mic) sense.put(new JSONObject().put("name", "transcript").put("kind", "transcript")
                .put("about", "What this screen's mic hears, as text, transcribed on this screen (no sound leaves it)"));
        for (int i = 0; i < streams.length(); i++) {
            JSONObject s = streams.getJSONObject(i);
            ("machine".equals(s.getString("name")) ? own : sense).put(s);
        }
        return new JSONObject().put("v", 1).put("type", "modules").put("protocol", PROTOCOL).put("client", "kyle-android").put("client_version", version)
                .put("modules", new JSONArray()
                        .put(new JSONObject().put("name", "base").put("streams", own))
                        .put(new JSONObject().put("name", "screens"))
                        .put(new JSONObject().put("name", "sense").put("streams", sense)));
    }

    /** Sends it now. True when Kyle has it. */
    synchronized boolean tell() {
        String cookie = screen.cookie();
        if (cookie == null || cookie.isEmpty()) return false;
        try {
            JSONObject a = screen.send(screen.message());
            if (a == null) return false;
            JSONArray refused = a.optJSONArray("refused");
            for (int i = 0; refused != null && i < refused.length(); i++) log.line("modules: Kyle refused " + refused.opt(i));
        } catch (Exception e) { return false; }
        if (!cookie.equals(sentFor)) log.line("modules: Kyle has them");
        sentFor = cookie;
        return true;
    }

    /** Sends it unless Kyle has it from this run already. */
    synchronized boolean tellOnce() {
        String cookie = screen.cookie();
        return cookie != null && cookie.equals(sentFor) || tell();
    }

    /** Keeps Kyle told, for as long as the app runs. */
    void watch() {
        Thread t = new Thread(new Runnable() { @Override public void run() {
            while (true) {
                tellOnce();
                try { Thread.sleep(EVERY_MS); } catch (InterruptedException e) { return; }
            }
        } }, "kyle-modules");
        t.setDaemon(true);
        t.start();
    }
}
