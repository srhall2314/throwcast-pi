package ai.instantcontext.kyle.frame.apps;

import java.io.File;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Iterator;
import java.util.List;

import org.json.JSONArray;
import org.json.JSONObject;

/** Per-app JSON on the device (apps/SPEC.md §3 store), with the manifest's quota. */
public class AppStore {
    private final File dir;

    public AppStore(File dir) { this.dir = dir; }

    private File file(String app) throws AppError {
        if (app == null || !SourceProxy.APP_ID.matcher(app).matches()) throw new AppError("bad_args", "No app.");
        return new File(dir, app + ".json");
    }

    private static JSONObject load(File f) {
        String s = PrivateFiles.read(f);
        try { return s == null ? new JSONObject() : new JSONObject(s); } catch (Exception e) { return new JSONObject(); }
    }

    /** get, set, delete, keys, clear. The value for get and keys; null for the rest. */
    public synchronized Object call(String app, String method, JSONObject args, int quotaKb) throws AppError {
        File f = file(app);
        JSONObject data = load(f);
        if (args == null) args = new JSONObject();
        Object k = args.opt("key");
        boolean needsKey = "get".equals(method) || "set".equals(method) || "delete".equals(method);
        if (needsKey && (!(k instanceof String) || ((String) k).isEmpty() || ((String) k).length() > 200))
            throw new AppError("bad_args", "key is a string of 1 to 200 characters.");
        String key = needsKey ? (String) k : null;
        if ("get".equals(method)) return data.has(key) ? data.opt(key) : JSONObject.NULL;
        if ("keys".equals(method)) {
            List<String> names = new ArrayList<String>();
            for (Iterator<String> it = data.keys(); it.hasNext(); ) names.add(it.next());
            Collections.sort(names);
            return new JSONArray(names);
        }
        if ("set".equals(method) || "delete".equals(method) || "clear".equals(method)) {
            try {
                if ("set".equals(method)) data.put(key, args.has("value") ? args.opt("value") : JSONObject.NULL);
                else if ("delete".equals(method)) data.remove(key);
                else data = new JSONObject();
                String out = data.toString();
                int quota = Math.max(1, Math.min(quotaKb <= 0 ? 256 : quotaKb, 1024)) * 1024;
                if (out.getBytes("UTF-8").length > quota) throw new AppError("quota", "Over the store's " + quota / 1024 + " KB.");
                PrivateFiles.write(f, out);
                return JSONObject.NULL;
            } catch (AppError e) {
                throw e;
            } catch (Exception e) {
                throw new AppError("failed", "The store couldn't be written.");
            }
        }
        throw new AppError("bad_args", "store has no " + method + ".");
    }
}
