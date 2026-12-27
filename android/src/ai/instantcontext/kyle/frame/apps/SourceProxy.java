package ai.instantcontext.kyle.frame.apps;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URI;
import java.net.URL;
import java.net.URLEncoder;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.json.JSONArray;
import org.json.JSONObject;
import org.json.JSONTokener;

/**
 * The source proxy (apps/SPEC.md §5), as kyle-pi-helper's on the Pi: check,
 * build, cache, rate-limit, add the key, fetch (no redirects), log without
 * the key. Reached only through the bridge, never on the network.
 */
public class SourceProxy {
    public static final class Response {
        public final int status;
        public final String contentType;
        public final byte[] body;
        public Response(int status, String contentType, byte[] body) { this.status = status; this.contentType = contentType; this.body = body; }
    }

    /** One HTTPS request, redirects not followed. */
    public interface Net { Response send(String method, String url, Map<String, String> headers, byte[] body) throws IOException; }

    public interface Log { void line(String text); }

    static final Pattern SOURCE_NAME = Pattern.compile("^[a-z][a-z0-9_-]{0,39}$");
    static final Pattern HOST = Pattern.compile("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$");
    public static final Pattern APP_ID = Pattern.compile("^[a-z][a-z0-9-]{1,39}$");
    static final Pattern RATE = Pattern.compile("^(\\d{1,6})/(second|minute|hour|day)$");
    static final int MAX_BODY = 2 * 1024 * 1024, MAX_POST = 256 * 1024;

    private final SourceKeys keys;
    private final File cacheDir;
    private final Net net;
    private final SourceKeys.Clock clock;
    private final Log log;
    private final Map<String, List<Long>> hits = new HashMap<String, List<Long>>();

    public SourceProxy(SourceKeys keys, File cacheDir, Net net, SourceKeys.Clock clock, Log log) {
        this.keys = keys;
        this.cacheDir = cacheDir;
        this.net = net;
        this.clock = clock;
        this.log = log;
    }

    /** The page's app.source args: {app, source, method, path, query, host, body, declared}. */
    public JSONObject request(JSONObject a) throws AppError {
        String app = a.optString("app", null);
        if (app == null || !APP_ID.matcher(app).matches()) throw new AppError("bad_args", "No app.");
        JSONObject d = definition(a);
        Built b = build(d, a);
        String source = a.optString("source");
        File cpath = cacheFile(app, b.publicUrl);
        JSONObject hit = b.method.equals("GET") ? cached(cpath) : null;
        long ttl = d.optLong("ttl", 300);
        if (hit != null && clock.millis() - hit.optLong("at") < ttl * 1000) return with(hit.optJSONObject("r"), true, false);
        limit(app, source, d.optString("rate", "60/hour"));
        Response r;
        try {
            r = net.send(b.method, b.url, b.headers, b.body);
        } catch (IOException e) {
            String why = e.getClass().getSimpleName();
            if (hit != null) { // offline: the last answer, marked
                log.line("source: " + app + " " + source + " " + b.method + " " + b.publicUrl + " -> offline, served the cache");
                return with(hit.optJSONObject("r"), true, true);
            }
            log.line("source: " + app + " " + source + " " + b.method + " " + b.publicUrl + " -> failed: " + why);
            throw new AppError("failed", "The request failed: " + why + ".");
        }
        if (r.body.length > MAX_BODY) throw new AppError("failed", "The answer is over 2 MB.");
        String text;
        try { text = new String(r.body, "UTF-8"); } catch (Exception e) { text = ""; }
        Object data = text;
        if (r.contentType != null && r.contentType.toLowerCase(Locale.ROOT).contains("json")) {
            try { data = new JSONTokener(text).nextValue(); } catch (Exception e) { data = text; }
        }
        JSONObject out = new JSONObject();
        try {
            out.put("ok", r.status >= 200 && r.status < 300).put("status", r.status).put("data", data);
        } catch (Exception e) { throw new AppError("failed", "The answer couldn't be read."); }
        if (b.method.equals("GET") && out.optBoolean("ok")) {
            try { PrivateFiles.write(cpath, new JSONObject().put("at", clock.millis()).put("r", out).toString()); }
            catch (Exception e) { /* no cache this time */ }
        }
        if ((r.status == 401 || r.status == 403) && d.optString("key", null) != null) {
            new Thread(new Runnable() { @Override public void run() { keys.refresh(false); } }).start(); // at most once a minute
        }
        log.line("source: " + app + " " + source + " " + b.method + " " + b.publicUrl + " -> " + r.status); // the public URL: never the key
        return with(out, false, false);
    }

    private static JSONObject with(JSONObject r, boolean cached, boolean stale) throws AppError {
        try {
            JSONObject o = new JSONObject(r.toString());
            o.put("cached", cached);
            if (stale) o.put("stale", true);
            return o;
        } catch (Exception e) { throw new AppError("failed", "The cache couldn't be read."); }
    }

    /** The source's definition: the pinned one from Kyle for a keyed source, the manifest's for one with no key. */
    JSONObject definition(JSONObject a) throws AppError {
        Object n = a.opt("source");
        if (!(n instanceof String) || !SOURCE_NAME.matcher((String) n).matches()) throw new AppError("bad_args", "source is a source name.");
        String name = (String) n;
        JSONObject declared = a.optJSONObject("declared");
        if (declared == null) throw new AppError("not_declared", "The app doesn't declare the source \"" + name + "\".");
        if (declared.isNull("auth")) {
            try {
                JSONArray hosts = new JSONArray();
                JSONArray h = declared.optJSONArray("hosts");
                for (int i = 0; h != null && i < h.length(); i++) {
                    Object x = h.opt(i);
                    if (x instanceof String && HOST.matcher((String) x).matches()) hosts.put(x);
                }
                JSONObject d = new JSONObject().put("hosts", hosts).put("auth", JSONObject.NULL)
                        .put("ttl", declared.optLong("ttl", 300)).put("rate", declared.optString("rate", "60/hour"));
                d.put("methods", declared.has("methods") ? declared.optJSONArray("methods") : new JSONArray().put("GET"));
                return d;
            } catch (Exception e) { throw new AppError("bad_args", "The source's declaration couldn't be read."); }
        }
        JSONObject k = keys.get(name);
        if (k == null || k.optString("key", "").isEmpty())
            throw new AppError("unavailable", "There's no key for \"" + name + "\" on this screen yet. The owner adds it in Kyle.");
        return k;
    }

    static final class Built {
        String method, publicUrl, url;
        Map<String, String> headers = new LinkedHashMap<String, String>();
        byte[] body;
    }

    Built build(JSONObject d, JSONObject a) throws AppError {
        Built b = new Built();
        b.method = a.optString("method", "GET").toUpperCase(Locale.ROOT);
        if (b.method.isEmpty()) b.method = "GET";
        JSONArray methods = d.optJSONArray("methods");
        boolean allowed = methods == null && b.method.equals("GET");
        for (int i = 0; methods != null && i < methods.length(); i++) if (methods.optString(i).toUpperCase(Locale.ROOT).equals(b.method)) allowed = true;
        if (!allowed) throw new AppError("method_not_allowed", b.method + " isn't allowed for this source.");

        JSONArray hosts = d.optJSONArray("hosts");
        String host = a.isNull("host") ? (hosts != null && hosts.length() > 0 ? hosts.optString(0) : null) : a.optString("host");
        boolean known = false;
        for (int i = 0; hosts != null && i < hosts.length(); i++) if (hosts.optString(i).equals(host)) known = true;
        if (!known) throw new AppError("host_not_allowed", host + " isn't one of this source's hosts.");

        Object p = a.isNull("path") ? "/" : a.opt("path");
        if (!(p instanceof String)) throw new AppError("bad_args", "path is an absolute path, with the query in query.");
        String path = (String) p;
        if (path.isEmpty()) path = "/";
        if (!path.startsWith("/") || path.startsWith("//") || path.length() > 2000 || hasAny(path, "\\@#?\r\n\t "))
            throw new AppError("bad_args", "path is an absolute path, with the query in query.");

        Object qo = a.isNull("query") ? new JSONObject() : a.opt("query");
        if (!(qo instanceof JSONObject) || ((JSONObject) qo).length() > 50) throw new AppError("bad_args", "query is an object of names and values.");
        JSONObject q = (JSONObject) qo;
        List<String> names = new ArrayList<String>();
        for (Iterator<String> it = q.keys(); it.hasNext(); ) names.add(it.next());
        String[] sorted = names.toArray(new String[0]);
        Arrays.sort(sorted);
        JSONObject auth = d.optJSONObject("auth");
        String authName = auth != null ? auth.optString("name") : null;
        StringBuilder qs = new StringBuilder();
        for (String k : sorted) {
            Object v = q.opt(k);
            String sv;
            if (v instanceof Boolean) sv = v.toString();
            else if (v instanceof String || v instanceof Number) sv = v.toString();
            else throw new AppError("bad_args", "query values are strings or numbers.");
            if (auth != null && "query".equals(auth.optString("in")) && k.equals(authName))
                throw new AppError("bad_args", "The app can't set " + authName + ": the proxy adds the key.");
            if (qs.length() > 0) qs.append('&');
            qs.append(enc(k)).append('=').append(enc(sv));
        }
        b.publicUrl = "https://" + host + encodePath(path) + (qs.length() > 0 ? "?" + qs : "");
        try {
            if (!host.equals(new URI(b.publicUrl).getHost())) throw new AppError("host_not_allowed", "That path would leave the source's host.");
        } catch (java.net.URISyntaxException e) {
            throw new AppError("bad_args", "path is an absolute path, with the query in query.");
        }
        b.headers.put("Accept", "application/json, text/plain;q=0.9, */*;q=0.5");
        b.headers.put("User-Agent", "KyleFrame-proxy/1");
        b.url = b.publicUrl;
        String key = d.optString("key", null);
        if (auth != null && key != null && !key.isEmpty()) {
            String value = auth.optString("prefix", "") + key;
            if ("header".equals(auth.optString("in"))) b.headers.put(authName, value);
            else b.url = b.publicUrl + (qs.length() > 0 ? "&" : "?") + enc(authName) + "=" + enc(value);
        }
        if (b.method.equals("POST")) {
            try {
                Object body = a.opt("body");
                String json = body == null || body == JSONObject.NULL ? "null" : body instanceof String ? JSONObject.quote((String) body) : body.toString();
                b.body = json.getBytes("UTF-8");
            } catch (Exception e) { throw new AppError("bad_args", "The body isn't JSON."); }
            if (b.body.length > MAX_POST) throw new AppError("bad_args", "The body is over 256 KB.");
            b.headers.put("Content-Type", "application/json");
        }
        return b;
    }

    private static boolean hasAny(String s, String chars) {
        for (int i = 0; i < chars.length(); i++) if (s.indexOf(chars.charAt(i)) >= 0) return true;
        return false;
    }

    /** As Python's urlencode (quote_plus): unreserved characters stay, a space is "+". */
    static String enc(String s) {
        try { return URLEncoder.encode(s, "UTF-8").replace("*", "%2A").replace("%7E", "~"); }
        catch (Exception e) { throw new IllegalStateException(e); }
    }

    /** A path's characters that a URL can't hold as they are, percent-encoded (a % the app wrote stays). */
    static String encodePath(String path) {
        StringBuilder out = new StringBuilder();
        try {
            for (byte x : path.getBytes("UTF-8")) {
                int c = x & 0xff;
                if (c > 0x20 && c < 0x7f && "\"<>^`{|}".indexOf(c) < 0) out.append((char) c);
                else out.append('%').append(String.format(Locale.ROOT, "%02X", c));
            }
        } catch (Exception e) { throw new IllegalStateException(e); }
        return out.toString();
    }

    void limit(String app, String source, String rate) throws AppError {
        Matcher m = RATE.matcher(rate == null ? "" : rate);
        long n = 60, per = 3600_000;
        if (m.matches()) {
            n = Long.parseLong(m.group(1));
            String u = m.group(2);
            per = u.equals("second") ? 1000 : u.equals("minute") ? 60_000 : u.equals("hour") ? 3600_000 : 86400_000L;
        }
        long now = clock.millis();
        synchronized (hits) {
            List<Long> times = new ArrayList<Long>();
            List<Long> was = hits.get(app + "\n" + source);
            if (was != null) for (Long t : was) if (now - t < per) times.add(t);
            hits.put(app + "\n" + source, times);
            if (times.size() >= n) throw new AppError("rate_limited", "Over " + rate + " for " + source + ". Try again later.");
            times.add(now);
        }
    }

    public File cacheFile(String app, String publicUrl) {
        try {
            byte[] h = MessageDigest.getInstance("SHA-256").digest(publicUrl.getBytes("UTF-8"));
            StringBuilder s = new StringBuilder();
            for (int i = 0; i < 16; i++) s.append(String.format(Locale.ROOT, "%02x", h[i] & 0xff));
            return new File(new File(cacheDir, app), s + ".json");
        } catch (Exception e) { throw new IllegalStateException(e); }
    }

    private static JSONObject cached(File f) {
        String s = PrivateFiles.read(f);
        try { return s == null ? null : new JSONObject(s); } catch (Exception e) { return null; }
    }

    /** The real network: HttpURLConnection with no redirects, no caches, no cookies. */
    public static final Net HTTPS = https(null);

    /** The real network, trusting what tls trusts (ExtraRoots.factory) when given; hostnames still verified. */
    public static Net https(final javax.net.ssl.SSLSocketFactory tls) {
      return new Net() {
        @Override public Response send(String method, String url, Map<String, String> headers, byte[] body) throws IOException {
            HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
            if (tls != null && c instanceof javax.net.ssl.HttpsURLConnection) ((javax.net.ssl.HttpsURLConnection) c).setSSLSocketFactory(tls);
            try {
                c.setInstanceFollowRedirects(false);
                c.setUseCaches(false);
                c.setConnectTimeout(15000);
                c.setReadTimeout(15000);
                c.setRequestMethod(method);
                for (Map.Entry<String, String> h : headers.entrySet()) c.setRequestProperty(h.getKey(), h.getValue());
                if (body != null) {
                    c.setDoOutput(true);
                    OutputStream out = c.getOutputStream();
                    out.write(body);
                    out.close();
                }
                int status = c.getResponseCode();
                InputStream in = status >= 400 ? c.getErrorStream() : c.getInputStream();
                ByteArrayOutputStream b = new ByteArrayOutputStream();
                if (in != null) {
                    byte[] buf = new byte[16384];
                    for (int n; (n = in.read(buf)) > 0 && b.size() <= MAX_BODY; ) b.write(buf, 0, n);
                    in.close();
                }
                return new Response(status, c.getContentType(), b.toByteArray());
            } finally {
                c.disconnect();
            }
        }
      };
    }
}
