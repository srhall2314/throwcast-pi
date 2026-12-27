package ai.instantcontext.kyle.frame.apps;

import java.io.File;

import org.json.JSONObject;

/**
 * The owner's keys for the app this screen runs, as Kyle gave them (GET
 * /screen/keys: each keyed source's pinned hosts and auth). Beta storage: a
 * file in the app's own storage, owner-only (Android Keystore wrapping later).
 */
public class SourceKeys {
    /** GET /screen/keys as this screen: {applet, keys}, or null when offline or refused. */
    public interface Fetch { JSONObject fetch(); }

    public interface Clock { long millis(); }

    /** Refresh the file at least this often; also when the app changes or a key is missing. */
    static final long EVERY_MS = 3600_000, AT_MOST_MS = 60_000;

    private final File file;
    private final Fetch fetch;
    private final Clock clock;
    private volatile JSONObject data;
    private volatile long at = Long.MIN_VALUE / 2;

    public SourceKeys(File file, Fetch fetch, Clock clock) {
        this.file = file;
        this.fetch = fetch;
        this.clock = clock;
        this.data = load(file);
    }

    public SourceKeys(File file, Fetch fetch) {
        this(file, fetch, new Clock() { @Override public long millis() { return System.currentTimeMillis(); } });
    }

    private static JSONObject load(File file) {
        String s = PrivateFiles.read(file);
        try {
            if (s != null) return new JSONObject(s);
        } catch (Exception e) { /* unreadable: start empty */ }
        return new JSONObject();
    }

    /**
     * Fetch the keys (at most once a minute unless forced). False when it didn't
     * (too soon, offline, refused): the keys we have stay. Calls wait for one
     * running, so a call that finds a key missing sees what that fetch brought.
     */
    public synchronized boolean refresh(boolean force) {
        long now = clock.millis();
        if (!force && now - at < AT_MOST_MS) return false;
        at = now;
        JSONObject got = fetch.fetch();
        if (got == null) return false;
        try {
            JSONObject d = new JSONObject();
            d.put("applet", got.opt("applet"));
            JSONObject keys = got.optJSONObject("keys");
            d.put("keys", keys != null ? keys : new JSONObject());
            d.put("fetched", now / 1000);
            PrivateFiles.write(file, d.toString());
            data = d;
            return true;
        } catch (Exception e) {
            return false;
        }
    }

    /** The pinned key for a source, or null. */
    public JSONObject get(String name) {
        JSONObject k = keyIn(data, name);
        if (k == null) {
            // Missing: fetch (at most once a minute), then look again either way, since a refresh running
            // at the same time (the page's app.keys when the app starts) may have just brought it.
            refresh(false);
            k = keyIn(data, name);
        }
        return k;
    }

    public int count() {
        JSONObject keys = data.optJSONObject("keys");
        return keys == null ? 0 : keys.length();
    }

    public boolean stale() { return clock.millis() - at > EVERY_MS; }

    private static JSONObject keyIn(JSONObject d, String name) {
        JSONObject keys = d.optJSONObject("keys");
        return keys == null ? null : keys.optJSONObject(name);
    }
}
