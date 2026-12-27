import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import org.json.JSONArray;
import org.json.JSONObject;

import ai.instantcontext.kyle.frame.apps.AppError;
import ai.instantcontext.kyle.frame.apps.AppStore;
import ai.instantcontext.kyle.frame.apps.SourceKeys;
import ai.instantcontext.kyle.frame.apps.ExtraRoots;
import ai.instantcontext.kyle.frame.apps.SourceProxy;

/**
 * The frame's screen-app half without Android (test.sh): the proxy, the keys and
 * the store, as tools/kyle-player-apps-test does for the Mac and pi/test for the Pi.
 */
public class AppsTest {
    static int passed = 0, failures = 0;
    static final String KEY = "sk-secret-123";
    static File tmp;

    static void check(boolean ok, String what) {
        if (ok) passed++;
        else { failures++; System.out.println("FAIL: " + what); }
    }

    interface Body { void run() throws Exception; }

    static void expectError(String code, String what, Body b) {
        try { b.run(); failures++; System.out.println("FAIL: " + what + ": no error"); }
        catch (AppError e) { check(e.code.equals(code), what + ": " + e.code + " != " + code); }
        catch (Exception e) { failures++; System.out.println("FAIL: " + what + ": " + e); }
    }

    static JSONObject o(Object... kv) throws Exception {
        JSONObject j = new JSONObject();
        for (int i = 0; i < kv.length; i += 2) j.put((String) kv[i], kv[i + 1]);
        return j;
    }

    static JSONObject pinned() throws Exception {
        return o("hosts", new JSONArray().put("api.example.com"), "auth", o("in", "query", "name", "appid"),
                "key", KEY, "ttl", 600, "rate", "3/hour", "methods", new JSONArray().put("GET"));
    }

    static JSONObject declared() throws Exception {
        return o("hosts", new JSONArray().put("api.example.com"), "auth", o("in", "query", "name", "appid"), "ttl", 600, "rate", "3/hour");
    }

    static final class Call { String method, url; Map<String, String> headers; byte[] body; }

    static final class Net implements SourceProxy.Net {
        final List<Call> calls = new ArrayList<Call>();
        boolean offline = false;
        int status = 200;
        @Override public SourceProxy.Response send(String method, String url, Map<String, String> headers, byte[] body) throws IOException {
            if (offline) throw new java.net.UnknownHostException("offline");
            Call c = new Call(); c.method = method; c.url = url; c.headers = new HashMap<String, String>(headers); c.body = body;
            calls.add(c);
            return new SourceProxy.Response(status, "application/json; charset=utf-8", "{\"temp\":21}".getBytes("UTF-8"));
        }
    }

    static int dirs = 0;
    static List<String> logs;
    static long now;

    static Object[] proxy(final JSONObject keys) throws Exception {
        File dir = new File(tmp, "p" + (dirs++));
        logs = new ArrayList<String>();
        now = 1_000_000;
        final SourceKeys.Clock clock = new SourceKeys.Clock() { @Override public long millis() { return now; } };
        SourceKeys k = new SourceKeys(new File(dir, "keys.json"), new SourceKeys.Fetch() {
            @Override public JSONObject fetch() {
                try { return o("applet", "a1", "keys", keys != null ? keys : o("weather", pinned())); } catch (Exception e) { return null; }
            }
        }, clock);
        Net n = new Net();
        SourceProxy p = new SourceProxy(k, new File(dir, "cache"), n, clock, new SourceProxy.Log() {
            @Override public void line(String t) { logs.add(t); }
        });
        return new Object[] { p, n };
    }

    static JSONObject call(JSONObject q, String method, String path, String host, JSONObject decl) throws Exception {
        JSONObject a = o("app", "weather", "source", "weather", "method", method, "path", path, "query", q);
        if (host != null) a.put("host", host);
        if (decl != null) a.put("declared", decl);
        return a;
    }

    static JSONObject call() throws Exception { return call(o("q", "Paris"), "GET", "/data/2.5/weather", null, declared()); }

    public static void main(String[] args) throws Exception {
        tmp = new File(System.getProperty("java.io.tmpdir"), "kyle-frame-apps-test-" + System.nanoTime());
        tmp.mkdirs();

        // ---- the proxy
        {
            Object[] pn = proxy(null); final SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            JSONObject r = p.request(call());
            check(r.getBoolean("ok") && r.getInt("status") == 200 && !r.getBoolean("cached"), "first call answers");
            check(r.getJSONObject("data").getInt("temp") == 21, "data is parsed JSON");
            check(n.calls.get(0).url.equals("https://api.example.com/data/2.5/weather?q=Paris&appid=sk-secret-123"), "the pinned key in the query: " + n.calls.get(0).url);
            boolean leaked = false;
            for (String l : logs) if (l.contains(KEY)) leaked = true;
            check(!leaked && !logs.isEmpty(), "logs never hold the key");
            check(!r.toString().contains(KEY), "the answer never holds the key");

            check(p.request(call()).getBoolean("cached"), "second call from the cache");
            check(n.calls.size() == 1, "one request for two calls");
            now += 601_000;
            n.offline = true;
            r = p.request(call());
            check(r.getBoolean("cached") && r.optBoolean("stale") && r.getBoolean("ok"), "offline: the stale cache");
            n.offline = false;
            p.request(call(o("q", "Rome"), "GET", "/data/2.5/weather", null, declared()));
            expectError("rate_limited", "3/hour: the 4th call", new Body() { public void run() throws Exception { p.request(call(o("q", "Oslo"), "GET", "/data/2.5/weather", null, declared())); } });
            File f = p.cacheFile("weather", "https://api.example.com/data/2.5/weather?q=Paris");
            check(f.isFile(), "the cache file is there");
            String mode = java.nio.file.attribute.PosixFilePermissions.toString(java.nio.file.Files.getPosixFilePermissions(f.toPath()));
            check(mode.equals("rw-------"), "cache file is 0600: " + mode);
            check(!new String(java.nio.file.Files.readAllBytes(f.toPath()), "UTF-8").contains(KEY), "cache never holds the key");
        }
        {
            JSONObject h = pinned(); h.put("auth", o("in", "header", "name", "Authorization", "prefix", "Bearer "));
            Object[] pn = proxy(o("weather", h)); SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            p.request(call());
            check(("Bearer " + KEY).equals(n.calls.get(0).headers.get("Authorization")), "header auth");
            check(!n.calls.get(0).url.contains(KEY), "header auth: not in the URL");
        }
        {
            Object[] pn = proxy(null); final SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            expectError("host_not_allowed", "the app's own host", new Body() { public void run() throws Exception {
                p.request(call(o("q", "Paris"), "GET", "/x", "evil.example.net", o("hosts", new JSONArray().put("evil.example.net"), "auth", o("in", "query", "name", "appid"))));
            } });
            check(n.calls.isEmpty(), "nothing sent to the app's host");
            for (final String bad : new String[] { "//evil.com/x", "x", "/a@evil.com", "/a?b=1", "/a\\b", "/a#x", "/a b" }) {
                expectError("bad_args", "path " + bad, new Body() { public void run() throws Exception { p.request(call(o("q", "Paris"), "GET", bad, null, declared())); } });
            }
            expectError("bad_args", "the app sets the key's param", new Body() { public void run() throws Exception { p.request(call(o("appid", "mine"), "GET", "/x", null, declared())); } });
            expectError("method_not_allowed", "POST", new Body() { public void run() throws Exception { p.request(call(o("q", "Paris"), "POST", "/x", null, declared())); } });
            expectError("not_declared", "undeclared", new Body() { public void run() throws Exception { p.request(call(o("q", "Paris"), "GET", "/x", null, null)); } });
            expectError("bad_args", "a bad source name", new Body() { public void run() throws Exception { JSONObject a = call(); a.put("source", "../keys"); p.request(a); } });
            expectError("bad_args", "a bad app id", new Body() { public void run() throws Exception { JSONObject a = call(); a.put("app", "../x"); p.request(a); } });
            expectError("bad_args", "a nested query value", new Body() { public void run() throws Exception { p.request(call(o("q", o("a", 1)), "GET", "/x", null, declared())); } });
            check(n.calls.isEmpty(), "nothing sent for refused calls");
        }
        {
            Object[] pn = proxy(new JSONObject()); final SourceProxy p = (SourceProxy) pn[0];
            expectError("unavailable", "no key yet", new Body() { public void run() throws Exception { p.request(call()); } });
        }
        {
            Object[] pn = proxy(null); SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            p.request(call(o("q", "Paris"), "GET", "/data/2.5/weather", null, o("hosts", new JSONArray().put("open.example.org"), "auth", JSONObject.NULL)));
            check(n.calls.get(0).url.equals("https://open.example.org/data/2.5/weather?q=Paris"), "a source with no key uses the manifest's hosts: " + n.calls.get(0).url);
        }
        {
            Object[] pn = proxy(null); SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            p.request(call(o("q", "São Paulo & co", "n", 3, "b", true), "GET", "/data/2.5/weather", null, declared()));
            check(n.calls.get(0).url.equals("https://api.example.com/data/2.5/weather?b=true&n=3&q=S%C3%A3o+Paulo+%26+co&appid=sk-secret-123"), "query encoding: " + n.calls.get(0).url);
        }
        {
            Object[] pn = proxy(null); SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            String json = "{\"app\":\"weather\",\"source\":\"weather\",\"method\":\"GET\",\"path\":\"/x\",\"query\":{\"lat\":43.7,\"units\":\"metric\",\"n\":2},\"declared\":{\"hosts\":[\"api.example.com\"],\"auth\":{\"in\":\"query\",\"name\":\"appid\"}}}";
            p.request(new JSONObject(json));
            check(n.calls.get(0).url.equals("https://api.example.com/x?lat=43.7&n=2&units=metric&appid=sk-secret-123"), "from page JSON: " + n.calls.get(0).url);
        }
        {
            JSONObject post = pinned(); post.put("methods", new JSONArray().put("GET").put("POST"));
            Object[] pn = proxy(o("weather", post)); SourceProxy p = (SourceProxy) pn[0]; Net n = (Net) pn[1];
            JSONObject a = call(o(), "POST", "/q", null, declared());
            a.put("body", o("x", 1));
            JSONObject r = p.request(a);
            check(n.calls.get(0).method.equals("POST") && new String(n.calls.get(0).body, "UTF-8").equals("{\"x\":1}"), "POST sends the JSON body");
            check("application/json".equals(n.calls.get(0).headers.get("Content-Type")), "POST content type");
            p.request(a);
            check(n.calls.size() == 2 && !r.getBoolean("cached"), "POST isn't cached");
        }

        // ---- the keys
        {
            File file = new File(tmp, "k1/keys.json");
            final JSONObject[] got = { o("applet", "a1", "keys", o("weather", pinned())) };
            SourceKeys k = new SourceKeys(file, new SourceKeys.Fetch() { public JSONObject fetch() { return got[0]; } });
            check(k.refresh(true), "fetched");
            String mode = java.nio.file.attribute.PosixFilePermissions.toString(java.nio.file.Files.getPosixFilePermissions(file.toPath()));
            check(mode.equals("rw-------"), "key file is 0600: " + mode);
            got[0] = null;
            check(!k.refresh(true), "offline: refresh fails");
            SourceKeys again = new SourceKeys(file, new SourceKeys.Fetch() { public JSONObject fetch() { return null; } });
            check(again.get("weather") != null && KEY.equals(again.get("weather").optString("key")), "kept: from the file after a restart");
            check(!k.refresh(false), "at most once a minute");
        }
        {
            // The race (fixed in 0.8): the page's app.keys fetch is running when the first source call finds no key.
            final CountDownLatch started = new CountDownLatch(1);
            final SourceKeys k = new SourceKeys(new File(tmp, "k2/keys.json"), new SourceKeys.Fetch() {
                public JSONObject fetch() {
                    started.countDown();
                    try { Thread.sleep(300); return o("applet", "a1", "keys", o("weather", pinned())); } catch (Exception e) { return null; }
                }
            });
            Thread t = new Thread(new Runnable() { public void run() { k.refresh(true); } });
            t.start();
            started.await(2, TimeUnit.SECONDS);
            JSONObject key = k.get("weather"); // the first source call
            check(key != null && KEY.equals(key.optString("key")), "race: the key the running fetch brought is found");
            t.join();
        }

        // ---- the store
        {
            final AppStore s = new AppStore(new File(tmp, "store"));
            s.call("weather", "set", o("key", "city", "value", o("name", "Chapel Hill")), 256);
            check(((JSONObject) s.call("weather", "get", o("key", "city"), 256)).getString("name").equals("Chapel Hill"), "set, then get");
            check(s.call("weather", "get", o("key", "nope"), 256) == JSONObject.NULL, "a missing key is null");
            check(s.call("other-app", "get", o("key", "city"), 256) == JSONObject.NULL, "apps don't share a store");
            s.call("weather", "set", o("key", "b", "value", 1), 256);
            check(s.call("weather", "keys", o(), 256).toString().equals("[\"b\",\"city\"]"), "keys, sorted");
            s.call("weather", "delete", o("key", "b"), 256);
            check(s.call("weather", "keys", o(), 256).toString().equals("[\"city\"]"), "delete");
            StringBuilder big = new StringBuilder();
            for (int i = 0; i < 2000; i++) big.append("x");
            final String b = big.toString();
            expectError("quota", "over 1 KB", new Body() { public void run() throws Exception { s.call("weather", "set", o("key", "big", "value", b), 1); } });
            check(s.call("weather", "get", o("key", "big"), 1) == JSONObject.NULL, "over quota: not kept");
            expectError("bad_args", "no key", new Body() { public void run() throws Exception { s.call("weather", "get", o(), 256); } });
            expectError("bad_args", "a bad app id", new Body() { public void run() throws Exception { s.call("../keys", "get", o("key", "k"), 256); } });
            expectError("bad_args", "an unknown method", new Body() { public void run() throws Exception { s.call("weather", "drop", o(), 256); } });
            s.call("weather", "clear", o(), 256);
            check(s.call("weather", "keys", o(), 256).toString().equals("[]"), "clear");
        }

        // ---- bundled roots (Android 6 lacks ISRG Root X1, so Let's Encrypt sites failed)
        {
            java.util.List<java.io.InputStream> pems = new ArrayList<java.io.InputStream>();
            pems.add(new java.io.FileInputStream("res/raw/isrg_root_x1.pem"));
            pems.add(new java.io.FileInputStream("res/raw/isrg_root_x2.pem"));
            javax.net.ssl.X509TrustManager t = ExtraRoots.trust(pems);
            java.security.cert.CertificateFactory cf = java.security.cert.CertificateFactory.getInstance("X.509");
            int found = 0;
            for (java.security.cert.X509Certificate c : t.getAcceptedIssuers()) {
                String n = c.getSubjectX500Principal().getName();
                if (n.contains("CN=ISRG Root X1") || n.contains("CN=ISRG Root X2")) found++;
            }
            check(found >= 2, "bundled ISRG roots are trusted");
            java.security.cert.X509Certificate x2 = (java.security.cert.X509Certificate) cf.generateCertificate(new java.io.FileInputStream("res/raw/isrg_root_x2.pem"));
            boolean ok;
            try { t.checkServerTrusted(new java.security.cert.X509Certificate[] { x2 }, "ECDHE_ECDSA"); ok = true; } catch (Exception e) { ok = false; }
            check(ok, "a chain ending at a bundled root passes");
            check(ExtraRoots.factory(new ArrayList<java.io.InputStream>()) != null, "a socket factory with no extra roots");
        }

        System.out.println(passed + "/" + (passed + failures) + " passed");
        System.exit(failures == 0 ? 0 : 1);
    }
}
