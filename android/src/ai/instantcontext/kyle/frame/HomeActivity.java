package ai.instantcontext.kyle.frame;

import android.app.Activity;
import android.app.AlarmManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.os.SystemClock;
import android.util.Base64;
import java.io.ByteArrayOutputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;

import ai.instantcontext.kyle.frame.feeds.Feeds;
import android.net.http.SslError;
import android.os.Bundle;
import android.os.Handler;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.webkit.CookieManager;
import android.webkit.SslErrorHandler;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/**
 * The frame's Home: one full-screen WebView on Kyle's screen page. The page
 * does the rest (pairing code, deck, crossfade, clock, off hours, reloading
 * itself on a deploy). This only keeps it up: screen on, no system bars, and
 * a reload when the first load fails (Wi-Fi not up yet at boot).
 */
public class HomeActivity extends Activity {
    static final String ORIGIN = Server.ORIGIN;
    static final String SCREEN = ORIGIN + "/screen";
    static final String COOKIE = "kyle_screen";
    static final long RETRY_MS = 15000;
    /** The watchdog asks the page every WATCH_MS; no answer for HUNG_MS and the app starts over. */
    static final long WATCH_MS = 3000, HUNG_MS = 12000;

    private WebView web;
    /** The bridge and the app half behind it (0.7: screen apps). */
    private KyleNative bridge;
    private AppHost apps;
    /** The mic, camera and readings in a live session (0.9). */
    private Feeds feeds;
    private volatile boolean asleep = false;
    private volatile long lastInput = SystemClock.elapsedRealtime();
    /** A permission request on screen, answered in onRequestPermissionsResult. */
    private volatile CountDownLatch asking;
    private final java.util.concurrent.Semaphore askOne = new java.util.concurrent.Semaphore(1);
    /** Black over everything while the screen sleeps (screen.sleep); a tap or screen.wake lifts it. */
    private View cover;
    /** The page's URL, kept from the UI thread, for the bridge's check. */
    private volatile String pageUrl = "";
    private final Handler handler = new Handler();
    private Updater updater;
    private final Runnable updateCheck = new Runnable() {
        @Override public void run() { updater.check("scheduled"); handler.postDelayed(this, Updater.EVERY_MS); }
    };
    private final Runnable reload = new Runnable() {
        @Override public void run() { web.loadUrl(SCREEN); }
    };

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                | WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
                | WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD);

        web = new WebView(this);
        web.setBackgroundColor(Color.BLACK);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        // The report (DEV_DISPLAY.md, "Device protocol"): our client, its input and modules, after the WebView's own user agent.
        s.setUserAgentString(s.getUserAgentString() + " " + clientToken());
        // The device's identity is the page's cookie: keep it across reboots.
        CookieManager.getInstance().setAcceptCookie(true);

        // Commands (phase 2) and screen apps (0.7): the page hands native ones to this bridge.
        apps = new AppHost(this, ORIGIN, new AppHost.Cookie() {
            @Override public String forScreen() { return CookieManager.getInstance().getCookie(SCREEN); }
        });
        feeds = new Feeds(this, ORIGIN, new Feeds.Host() {
            @Override public void eval(final String js) {
                runOnUiThread(new Runnable() { @Override public void run() { if (pageUrl.startsWith(SCREEN)) web.evaluateJavascript(js, null); } });
            }
            @Override public String cookie() { return CookieManager.getInstance().getCookie(SCREEN); }
            @Override public boolean permission(String name) { return askPermission(name); }
            @Override public boolean displayAsleep() { return asleep; }
            @Override public long idleSeconds() { return (SystemClock.elapsedRealtime() - lastInput) / 1000; }
        });
        bridge = new KyleNative(new KyleNative.Screen() {
            @Override public boolean onScreenPage() { return pageUrl.startsWith(SCREEN); }
            @Override public void sleep() { runOnUiThread(new Runnable() { @Override public void run() { setAsleep(true); } }); }
            @Override public void wake() { runOnUiThread(new Runnable() { @Override public void run() { setAsleep(false); } }); }
            @Override public String capture(String commandId) { return captureAndSend(commandId); }
            @Override public void reply(final String id, final String json) {
                final String js = "window.__kyleNativeReply&&window.__kyleNativeReply(" + JSONObject.quote(id) + "," + JSONObject.quote(json) + ")";
                runOnUiThread(new Runnable() { @Override public void run() { web.evaluateJavascript(js, null); } });
            }
            @Override public void installBridge() { runOnUiThread(new Runnable() { @Override public void run() { installBridgeNow(); } }); }
            @Override public void update() { updater.check("client.update"); }
            @Override public String upload(String commandId, byte[] jpeg) { return sendPicture(commandId, jpeg); }
        }, apps, feeds);
        web.addJavascriptInterface(bridge, "KyleNative");
        web.setWebChromeClient(new WebChromeClient() {
            @Override public void onPermissionRequest(final PermissionRequest r) { mediaRequest(r); }
            // A routed video's poster before its first frame: nothing, rather than WebView's grey play button.
            @Override public Bitmap getDefaultVideoPoster() { return Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888); }
        });

        web.setWebViewClient(new WebViewClient() {
            @Override public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) {
                pageUrl = url == null ? "" : url;
                apps.stop();
                feeds.stopAll(); // a new page starts them again if its session is still open
                installBridgeNow();
            }
            @Override public boolean shouldOverrideUrlLoading(WebView v, String url) {
                return !url.startsWith(SCREEN); // stay on the screen page
            }
            @SuppressWarnings("deprecation")
            @Override public void onReceivedError(WebView v, int code, String desc, String url) {
                retry();
            }
            @Override public void onReceivedError(WebView v, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) retry();
            }
            @Override public void onReceivedSslError(WebView v, SslErrorHandler h, SslError e) {
                h.cancel(); // a wrong clock at boot shows as an SSL error: try again later
                // Only our own page: a third-party image or font the frame can't trust just stays blank.
                String u = e == null ? null : e.getUrl();
                if (u == null || u.startsWith(ORIGIN)) retry();
            }
            @Override public void onPageFinished(WebView v, String url) {
                CookieManager.getInstance().flush();
                saveSecret();
                installBridgeNow();
            }
        });

        FrameLayout root = new FrameLayout(this);
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        cover = new View(this);
        cover.setBackgroundColor(Color.BLACK);
        cover.setVisibility(View.GONE);
        cover.setOnTouchListener(new View.OnTouchListener() {
            @Override public boolean onTouch(View v, MotionEvent e) {
                if (e.getAction() == MotionEvent.ACTION_UP) setAsleep(false);
                return true;
            }
        });
        root.addView(cover, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        restoreSecret();
        web.loadUrl(SCREEN);
        handler.postDelayed(watchdog, WATCH_MS);
        // Self-update (0.8): a few minutes after start, then every 6 hours.
        updater = new Updater(this);
        handler.postDelayed(updateCheck, Updater.FIRST_MS);
        clearDeviceOwnerIfAsked(getIntent());
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        clearDeviceOwnerIfAsked(intent);
    }

    /** Undoes the device owner set for silent updates (README.md): am start ... --ez clear_device_owner true. */
    @SuppressWarnings("deprecation")
    private void clearDeviceOwnerIfAsked(Intent intent) {
        if (intent == null || !intent.getBooleanExtra("clear_device_owner", false) || !updater.deviceOwner()) return;
        ((android.app.admin.DevicePolicyManager) getSystemService(Context.DEVICE_POLICY_SERVICE)).clearDeviceOwnerApp(getPackageName());
        android.util.Log.i(Updater.TAG, "device owner cleared");
    }

    // ---- the screen's identity: the page keeps it as a cookie, which a WebView can lose (its data cleared, a
    // crash). The app keeps its own copy and puts it back before loading, so the screen comes back as itself.
    private SharedPreferences prefs() { return getSharedPreferences("kyle", Context.MODE_PRIVATE); }

    private static String secretIn(String cookies) {
        if (cookies == null) return null;
        for (String part : cookies.split(";")) {
            String p = part.trim();
            if (p.startsWith(COOKIE + "=")) return p.substring(COOKIE.length() + 1);
        }
        return null;
    }

    private void saveSecret() {
        String s = secretIn(CookieManager.getInstance().getCookie(SCREEN));
        if (s != null && !s.isEmpty() && !s.equals(prefs().getString("secret", null))) prefs().edit().putString("secret", s).commit();
    }

    private void restoreSecret() {
        String kept = prefs().getString("secret", null);
        if (kept == null || kept.equals(secretIn(CookieManager.getInstance().getCookie(SCREEN)))) return;
        CookieManager.getInstance().setCookie(ORIGIN, COOKIE + "=" + kept + "; Path=/screen; Max-Age=315360000; Secure; HttpOnly; SameSite=Strict");
        CookieManager.getInstance().flush();
    }

    // ---- the watchdog (live sessions): an agent's drawing runs with the page, so a script
    // stuck in a loop stops the page. The UI thread is free: it asks the page for nothing every few seconds,
    // and with no answer it schedules the app to open again and ends itself. A frame's Home comes back anyway.
    private volatile boolean asked = false;
    private long askedAt = 0;
    private final Runnable watchdog = new Runnable() {
        @Override public void run() {
            if (asked && SystemClock.elapsedRealtime() - askedAt > HUNG_MS && pageUrl.startsWith(SCREEN)) { startOver(); return; }
            if (!asked && pageUrl.startsWith(SCREEN)) {
                asked = true;
                askedAt = SystemClock.elapsedRealtime();
                // The question is the bridge's wrapper: it puts it in if a new page doesn't have it yet.
                web.evaluateJavascript(KyleNative.bridgeScript(bridge.token()), new android.webkit.ValueCallback<String>() {
                    @Override public void onReceiveValue(String v) { asked = false; }
                });
            }
            handler.postDelayed(this, WATCH_MS);
        }
    };

    private void startOver() {
        saveSecret();
        CookieManager.getInstance().flush();
        Intent i = new Intent(this, HomeActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
        PendingIntent p = PendingIntent.getActivity(this, 0, i, PendingIntent.FLAG_CANCEL_CURRENT);
        ((AlarmManager) getSystemService(Context.ALARM_SERVICE)).set(AlarmManager.ELAPSED_REALTIME, SystemClock.elapsedRealtime() + 1500, p);
        android.os.Process.killProcess(android.os.Process.myPid());
    }

    /** The bridge's wrapper and token, in the screen page's main frame only (evaluateJavascript runs nowhere else). */
    private void installBridgeNow() {
        if (pageUrl.startsWith(SCREEN)) {
            web.evaluateJavascript(KyleNative.bridgeScript(bridge.token()), null);
            web.evaluateJavascript(CAMERA_TRACKS, null);
        }
    }

    /**
     * Counts the camera tracks the page holds (live routes, 0.10): getUserMedia's video tracks, until stopped or ended.
     * The camera feed takes the camera back when none are left. In the main frame only, put in with the bridge.
     */
    static final String CAMERA_TRACKS = "(function(){if(window.__kyleCam)return;var c=window.__kyleCam={live:0};"
            + "var md=navigator.mediaDevices;if(!md||!md.getUserMedia)return;var g=md.getUserMedia.bind(md);"
            + "md.getUserMedia=function(k){return g(k).then(function(s){s.getVideoTracks().forEach(function(t){c.live++;var done=false,st=t.stop.bind(t);"
            + "function end(){if(!done){done=true;c.live--;}}t.stop=function(){end();st();};t.addEventListener('ended',end);});return s;});};})()";

    // ---- live.look: the WebView drawn into a picture and posted to /screen/capture as this screen.
    // Called on the bridge's thread; the drawing happens on the UI thread.
    private String captureAndSend(String commandId) {
        final Bitmap[] shot = new Bitmap[1];
        final CountDownLatch snapped = new CountDownLatch(1);
        // A routed video (live.route) plays on a GPU layer a software draw leaves black: each one's current frame goes
        // over it as a picture first, and comes off after.
        runOnUiThread(new Runnable() { @Override public void run() {
            web.evaluateJavascript(SNAP_VIDEOS, new android.webkit.ValueCallback<String>() {
                @Override public void onReceiveValue(String v) {
                    if (v != null && !"null".equals(v) && !"\"\"".equals(v)) android.util.Log.i("KyleLive", "live.look videos: " + v);
                    snapped.countDown();
                }
            });
        } });
        try { snapped.await(3, TimeUnit.SECONDS); Thread.sleep(250); } catch (InterruptedException e) { }
        final CountDownLatch done = new CountDownLatch(1);
        runOnUiThread(new Runnable() { @Override public void run() {
            try {
                if (web.getWidth() > 0 && web.getHeight() > 0) {
                    Bitmap b = Bitmap.createBitmap(web.getWidth(), web.getHeight(), Bitmap.Config.RGB_565);
                    web.draw(new Canvas(b));
                    shot[0] = b;
                }
            } finally { done.countDown(); }
        } });
        try {
            boolean took = done.await(5, TimeUnit.SECONDS);
            runOnUiThread(new Runnable() { @Override public void run() { web.evaluateJavascript(UNSNAP_VIDEOS, null); } });
            if (!took || shot[0] == null) return "The frame couldn't take the picture.";
            ByteArrayOutputStream jpeg = new ByteArrayOutputStream();
            shot[0].compress(Bitmap.CompressFormat.JPEG, 80, jpeg);
            shot[0].recycle();
            return sendPicture(commandId, jpeg.toByteArray());
        } catch (Exception e) {
            return "Sending the picture failed: " + e.getMessage();
        }
    }

    /** Each playing video's frame as an <img> over it, for the software draw; answers what each video was doing. */
    static final String SNAP_VIDEOS = "(function(){var out=[];document.querySelectorAll('video').forEach(function(v){"
            + "var o={w:v.videoWidth,h:v.videoHeight,ready:v.readyState,paused:v.paused,t:Math.round(v.currentTime*10)/10};"
            + "try{if(v.videoWidth>0&&v.offsetWidth>0&&v.offsetHeight>0&&v.parentNode){var c=document.createElement('canvas');"
            + "c.width=Math.min(v.videoWidth,1280);c.height=Math.round(c.width*v.videoHeight/v.videoWidth);c.getContext('2d').drawImage(v,0,0,c.width,c.height);"
            + "var i=document.createElement('img');i.className='kyle-snap';i.src=c.toDataURL('image/jpeg',0.85);"
            + "var fit=getComputedStyle(v).objectFit||'cover';"
            // In the video's own place, just after it: what the page draws over the video (its label) stays over it.
            + "i.style.cssText='position:absolute;left:'+v.offsetLeft+'px;top:'+v.offsetTop+'px;width:'+v.offsetWidth+'px;height:'+v.offsetHeight+'px;object-fit:'+fit+';pointer-events:none;margin:0';"
            + "v.parentNode.insertBefore(i,v.nextSibling);o.snap=true;}}catch(e){o.error=String(e);}out.push(o);});return out.length?JSON.stringify(out):'';})()";
    static final String UNSNAP_VIDEOS = "document.querySelectorAll('img.kyle-snap').forEach(function(i){i.remove();})";

    // ---- the camera for a live route (0.10): the screen page sends it through Cloudflare with getUserMedia, as
    // Kyle Screens' page does. Granted only to Kyle's own screen page (its origin; an app's sandboxed frame has an
    // opaque one) and only the camera: the session that asked is one the owner's AI holds, the page shows
    // "Camera live" while it sends, and a person there can end the session. The mic stays native (Mic.java).
    private void mediaRequest(final PermissionRequest r) {
        String o = r.getOrigin() == null ? "" : r.getOrigin().toString();
        boolean ours = (o.equals(ORIGIN) || o.equals(ORIGIN + "/")) && pageUrl.startsWith(SCREEN);
        boolean camOnly = true;
        for (String res : r.getResources()) if (!PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(res)) camOnly = false;
        if (!ours || !camOnly) {
            android.util.Log.w("KyleLive", "refused " + java.util.Arrays.toString(r.getResources()) + " to " + o);
            r.deny();
            return;
        }
        new Thread(new Runnable() { @Override public void run() {
            final boolean ok = askPermission(android.Manifest.permission.CAMERA);
            if (ok) feeds.lendCamera();
            runOnUiThread(new Runnable() { @Override public void run() {
                if (ok) { r.grant(new String[] { PermissionRequest.RESOURCE_VIDEO_CAPTURE }); handler.postDelayed(cameraBack, 10000); } // the page has its track a moment after the grant
                else r.deny();
                android.util.Log.i("KyleLive", ok ? "camera granted to the page for a live route" : "camera refused: Android didn't allow it");
            } });
        } }, "kyle-camera-grant").start();
    }

    static final long CAMERA_BACK_MS = 5000;
    /** While the camera is lent, the page's camera tracks say it still sends; once none are left, the feed takes it back. */
    private final Runnable cameraBack = new Runnable() {
        @Override public void run() {
            if (!feeds.cameraLent()) return;
            web.evaluateJavascript("window.__kyleCam?window.__kyleCam.live>0:false", new android.webkit.ValueCallback<String>() {
                @Override public void onReceiveValue(String v) {
                    if ("true".equals(v)) handler.postDelayed(cameraBack, CAMERA_BACK_MS);
                    else new Thread(new Runnable() { @Override public void run() { feeds.reclaimCamera(); } }, "kyle-camera-back").start();
                }
            });
        }
    };

    /** A JPEG to /screen/capture for a live.look, as this screen. Null when it worked, else why not. */
    private String sendPicture(String commandId, byte[] jpeg) {
        try {
            String body = new JSONObject().put("v", 1).put("command", commandId).put("image", Base64.encodeToString(jpeg, Base64.NO_WRAP)).toString();
            HttpURLConnection http = (HttpURLConnection) new URL(ORIGIN + "/screen/capture").openConnection();
            http.setRequestMethod("POST");
            http.setDoOutput(true);
            http.setConnectTimeout(10000);
            http.setReadTimeout(20000);
            http.setRequestProperty("Content-Type", "application/json");
            String cookie = CookieManager.getInstance().getCookie(SCREEN);
            if (cookie != null) http.setRequestProperty("Cookie", cookie);
            OutputStream out = http.getOutputStream();
            out.write(body.getBytes("UTF-8"));
            out.close();
            int status = http.getResponseCode();
            http.disconnect();
            return status == 200 ? null : "Sending the picture failed: HTTP " + status + ".";
        } catch (Exception e) {
            return "Sending the picture failed: " + e.getMessage();
        }
    }

    /** A key for the page: during a live session it goes to the agent (live_events); otherwise the page ignores it. */
    private void keyToPage(String key) {
        web.evaluateJavascript("window.dispatchEvent(new KeyboardEvent('keydown', { key: '" + key + "' }))", null);
    }

    /**
     * "KyleClient/0.10.0 (android; touch; chime; screen; capture; apps; client; publish; sense)": a frame has a touchscreen, a TV stick
     * a remote; mic and camera where the device has them (0.9); publish (0.10): its page sends live routes. Read at start, so a webcam plugged in later shows after a restart.
     */
    private String clientToken() {
        String version = "0";
        try { version = getPackageManager().getPackageInfo(getPackageName(), 0).versionName; } catch (PackageManager.NameNotFoundException e) { }
        PackageManager pm = getPackageManager();
        String input = pm.hasSystemFeature(PackageManager.FEATURE_TOUCHSCREEN) ? "touch"
                : pm.hasSystemFeature(PackageManager.FEATURE_LEANBACK) ? "remote" : "none";
        StringBuilder feedTokens = new StringBuilder();
        for (String t : Feeds.tokens(this)) feedTokens.append("; ").append(t);
        return "KyleClient/" + version + " (android; " + input + "; " + KyleNative.MODULES + feedTokens + ")";
    }

    /**
     * screen.sleep: Android 6 without root can't switch the panel off, so the
     * backlight goes to its minimum behind a black cover. The page keeps
     * running, so screen.wake (or a tap) brings it straight back.
     */
    private void setAsleep(boolean asleep) {
        this.asleep = asleep;
        WindowManager.LayoutParams lp = getWindow().getAttributes();
        lp.screenBrightness = asleep ? 0.0f : WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE;
        getWindow().setAttributes(lp);
        cover.setVisibility(asleep ? View.VISIBLE : View.GONE);
    }

    private void retry() {
        handler.removeCallbacks(reload);
        handler.postDelayed(reload, RETRY_MS);
    }

    @Override
    public void onWindowFocusChanged(boolean focus) {
        super.onWindowFocusChanged(focus);
        if (focus) hideBars();
    }

    private void hideBars() {
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                | View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN);
    }

    // Back stays on the screen; in a live session it ends it (the page's GoBack). On a TV stick the remote's Home button still leaves; that's the system's.
    @Override public void onBackPressed() { keyToPage("GoBack"); }

    @Override
    public boolean dispatchTouchEvent(MotionEvent e) {
        lastInput = SystemClock.elapsedRealtime();
        return super.dispatchTouchEvent(e);
    }

    // ---- runtime permissions for the mic and camera (Android 6+). A frame that's device owner (for silent
    // updates) grants them to itself; anything else asks once on screen, and a "no" stays "denied".
    private boolean askPermission(final String name) {
        if (checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED) return true;
        if (updater.deviceOwner()) {
            try {
                android.app.admin.DevicePolicyManager dpm = (android.app.admin.DevicePolicyManager) getSystemService(Context.DEVICE_POLICY_SERVICE);
                dpm.setPermissionGrantState(new android.content.ComponentName(this, OwnerReceiver.class), getPackageName(), name,
                        android.app.admin.DevicePolicyManager.PERMISSION_GRANT_STATE_GRANTED);
                android.util.Log.i(Updater.TAG, "granted ourselves " + name + " (device owner)");
            } catch (Exception e) {
                android.util.Log.w(Updater.TAG, "couldn't grant " + name + ": " + e);
            }
            if (checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED) return true;
        }
        try { askOne.acquire(); } catch (InterruptedException e) { return false; } // one dialog at a time: the camera's waits for the mic's
        try {
            if (checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED) return true;
            CountDownLatch answered = new CountDownLatch(1);
            asking = answered;
            runOnUiThread(new Runnable() { @Override public void run() { requestPermissions(new String[] { name }, 7); } });
            try { answered.await(60, TimeUnit.SECONDS); } catch (InterruptedException e) { }
            asking = null;
        } finally {
            askOne.release();
        }
        return checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED;
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] names, int[] results) {
        CountDownLatch a = asking;
        if (a != null) a.countDown();
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        lastInput = SystemClock.elapsedRealtime();
        int k = e.getKeyCode();
        // Reload: R on a keyboard, Menu on a remote.
        if (k == KeyEvent.KEYCODE_R || k == KeyEvent.KEYCODE_MENU) {
            if (e.getAction() == KeyEvent.ACTION_UP) web.loadUrl(SCREEN);
            return true;
        }
        // The page has nothing to select or scroll: keep the remote's D-pad from moving a focus ring around.
        // Its presses go to the page as keys instead, which pass them to an agent in a live session.
        if (k == KeyEvent.KEYCODE_DPAD_UP || k == KeyEvent.KEYCODE_DPAD_DOWN || k == KeyEvent.KEYCODE_DPAD_LEFT
                || k == KeyEvent.KEYCODE_DPAD_RIGHT || k == KeyEvent.KEYCODE_DPAD_CENTER || k == KeyEvent.KEYCODE_ENTER) {
            if (e.getAction() == KeyEvent.ACTION_UP) {
                keyToPage(k == KeyEvent.KEYCODE_DPAD_UP ? "ArrowUp" : k == KeyEvent.KEYCODE_DPAD_DOWN ? "ArrowDown"
                        : k == KeyEvent.KEYCODE_DPAD_LEFT ? "ArrowLeft" : k == KeyEvent.KEYCODE_DPAD_RIGHT ? "ArrowRight" : "Enter");
            }
            return true;
        }
        return super.dispatchKeyEvent(e);
    }

    @Override protected void onResume() { super.onResume(); web.onResume(); }
    @Override protected void onPause() { CookieManager.getInstance().flush(); web.onPause(); super.onPause(); }
}
