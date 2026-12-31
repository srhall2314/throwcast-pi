# Android client

`ai.instantcontext.kyle.frame` 0.11.1, about 300 KB: one activity, a full-screen WebView on `/screen`. For photo frames, where it's their Home, Android tablets, and Android TV (its own build: [Android TV](#android-tv)).
- The server is `Server.ORIGIN` (`src/.../frame/Server.java`), the one place its address is written down; the page and updates (`/screen/clients`) both use it. A frame keeps its pairing secret apart from the cookie, so it moves as the same screen when a release changes it.
- It keeps the screen on and hides the system bars. Menu (on a remote) or R (on a keyboard) reloads.
- Back and the D-pad don't move anything on the page. In a live session (an agent holding the screen) Back ends it, and the D-pad's presses go to the agent.
- A watchdog asks the page for nothing every 3 s. No answer for 12 s (an agent's drawing stuck in a loop) and the app schedules itself to open again and ends itself.
- The screen's identity (the page's cookie) is also kept in the app's own storage and put back before loading, so a cleared or crashed WebView comes back as the same screen.
- `live.look`: the WebView drawn to a JPEG and posted to `/screen/capture` as the screen (module `capture`).
- It reloads every 15 s while the first load fails (Wi-Fi not up yet at boot, or the clock wrong so TLS fails).
- Screen apps (0.7, layer 2, [the app guide](https://artifact.instantcontext.ai/apps)): the page runs the app in a sandboxed frame and asks the app here (`AppHost.java`, module `app`) for what needs the device:
  - `app.report`: layer 2, with `user`, `tts` (only when a voice engine binds: some frames have none), `chime`, `input`, `store`, `source`.
  - `app.source`: the proxy (`apps/SourceProxy.java`), as the Pi's: the manifest's methods and hosts, the owner's pinned key added, no redirects, a cache for GETs (the last answer when offline), the manifest's rate limit, logged (`adb logcat -s KyleApps`) without the key.
  - Trust (0.7.1): the proxy trusts the system CAs plus ISRG Root X1 and X2, bundled in `res/raw` (`apps/ExtraRoots.java`; hostnames still verified). Android 6 frames lack ISRG Root X1, so Let's Encrypt sites (ESPN's API) failed the handshake, and API 23 has no `network_security_config`. The WebView's own `fetch` can't be fixed this way: apps on old frames should reach Let's Encrypt APIs through a source (`auth: null` is fine).
  - Keys: from `/screen/keys` with the screen's cookie, at app start and hourly, into `files/apps/keys.json` (beta: the app's own storage, owner-only; Android Keystore later). The app holds no configuration: that's on the Kyle web.
  - `app.store`: per-app JSON in `files/apps/store/`, with the manifest's quota. `app.tts`: Android's text-to-speech.
  - Android puts `KyleNative` in every frame, the app's too, and can't say which called. So the main frame gets a token and a wrapper (`evaluateJavascript` runs only there), and app calls need the token. Answers come back to the main frame only, as a Promise, so a slow source call never holds up the page.
- It runs on Android 6 (API 23) and later, for the oldest frames, and on any CPU (no native code). It targets API 28, because Android 15 and later refuse to install an app that targets less than 24, and show a warning on opening one below 28. Targeting 28 turns plain http off by default, so the manifest keeps it on.

## Mic, camera and readings (0.9)

In a live session (an agent holding the screen) the screen listens, looks and reports, as Kyle Screens on a Mac (0.6) and the Pi (0.9): the same KyleNative modules `mic`, `camera` and `sense`, the same buttons on the page, the same live input. Code: `src/.../feeds/`. Logs: `adb logcat -s KyleFeeds`.

- **mic:** speech to text on the device, nothing to the cloud: Silero VAD cuts utterances and Moonshine tiny (English, int8) writes them, through sherpa-onnx 2.0.4, the Pi's engine and models. Lines go up as live input kind `speech` (who `room`), levels to the page's bars. Muting ends the recording and lets the engine go.
  - The engine isn't in the APK. The first time a screen with a mic listens it downloads sherpa-onnx's `.aar` (58 MB; it keeps only this device's two `.so` files, about 20 MB), Silero (0.6 MB) and Moonshine tiny (108 MB `.tar.bz2`, 120 MB unpacked), each pinned by sha256, into `files/speech/`. Until then the mic says "unavailable: the speech engine is downloading (…)". Frames without a mic never download it.
  - The engine's Java half is `assets/kyle-speech.jar` (`speech/`: our `SherpaEngine`, sherpa-onnx's Kotlin API, Kotlin's runtime, commons-compress's bzip2; R8 shrinks it). `SpeechPack` loads it with a class loader whose library path is the downloaded `.so` folder; `feeds/SpeechEngine.java` is the only thing the two halves share. `build.sh` fetches those jars into `.deps/` (pinned).
  - A device that lists a mic but gives exact zeros for 2 s (some frames do) says it has no working mic and doesn't download anything.
- **camera:** Android's old camera API (Android 6 runs it), the front camera first. Every 10 s, on the device: faces (Android's `FaceDetector`), people (the face count: Android has no body detector, so someone turned away isn't counted) and light. A still (≤1280 px) only for `live.look` source `camera`.
- **sense:** readings of the room (sound level, talking, people, faces, light) and the device (thermal state on Android 10+, else the SoC temperature where readable; battery, charging, power; CPU where `/proc/stat` is readable; memory; idle since the last touch or key; display asleep; network, Wi-Fi signal; uptime) as live input kind `sense`, on change and every minute.
- **Permissions:** the mic and camera are runtime permissions. A frame that's device owner grants them to itself; anything else shows Android's dialog once, at the first session.
- **User agent:** `sense` always; `mic` and `camera` when Android lists one (read at start: a webcam plugged in later shows after a restart).
- **Tests without the hardware:** push `mic.wav` (16-bit WAV, any rate) and `camera.jpg` to `/sdcard/Android/data/ai.instantcontext.kyle.frame/files/test/` and restart the app; they stand in for the mic and camera (the WAV plays once, at speaking pace, per start). `test.sh` runs the level meter, the WAV reader and sense on a desktop JVM.

## Live routes and device streams (0.10)

As the Pi 0.10 and Kyle Screens 0.7.1: the owner's AI, holding live sessions on this screen and another, can route a stream between them (`live.route`). On Android the screen page does the WebRTC itself, in the WebView, as Kyle Screens' page does; the app gives it what it needs. Logs: `adb logcat -s KyleLive KyleFeeds`.

- **Showing a route:** routed video plays in the page over the live stage, and data streams in its telemetry panel. WebView 91 and 106 both play the Pi's H.264. `live.look` draws the WebView in software, which leaves a playing video black, so each video's current frame goes over it as a picture for the shot (`SNAP_VIDEOS` in `HomeActivity`); the log line says what each video was doing.
- **What Kyle knows of the screen (0.11):** its parts and their streams, in one message, as the Pi sends (POST `/screen/action` type `modules`, protocol 1.7, `feeds/ModulesMessage.java`): `machine` in base; `room` and, with a mic, `transcript` and `waveform` in sense. It goes up at start, when the screen is connected again, and at a session's start. Fields are chosen from what this device can read.
- **Device streams:** in a session the screen sends each reading as two stream items, room and machine (live input kind `stream`), with the Mac's names (`cpu_pct`, `memory_pct`, `battery_pct`). If Kyle doesn't take the message, the readings go up as the old kind `sense`.
- **Sending a route:** the user agent says `publish`; `KyleNative` answers `live.publish` with `unavailable`, so the page uses its own path:
  - `machine` and `room`: from `sense.now` twice a second (any device: a frame with no mic or camera sends `machine`).
  - `waveform`: `mic.wave { on }` pushes 30 frames a second of 64 peaks (0–100) and rms to `window.__kyleWave` while the mic listens (`feeds/Wave.java`, as the Mac's WaveTap). Levels only, never audio.
  - `camera`: the page asks with `getUserMedia`. The app grants the camera only (never the mic) and only to Kyle's screen page (its origin; an app's sandboxed frame has an opaque one). The camera feed lends it: stills and counts pause (the page shows it unavailable) and come back once the page holds no camera track (a hook counts getUserMedia's video tracks).
- **Mic and camera** go by what the user agent said at start: some frames give another answer about their mic later. `mic.wave` is refused while the mic is unavailable.

## Updates (0.8)

The app updates itself (`Updater.java`), as the Pi does. A few minutes after it starts, then every 6 hours, and at once on the `client.update` action, it reads `/screen/clients/android.json` on Kyle. If its `versionCode` is newer, it downloads the APK, checks its sha256 and installs it with PackageInstaller. Android refuses an APK not signed with our key. Logs: `adb logcat -s KyleUpdate`.

- **Silent, on a device used only as a screen.** Make the app the device owner once, over ADB, after installing it (the frame must have no accounts):
  ```bash
  adb shell dpm set-device-owner ai.instantcontext.kyle.frame/.OwnerReceiver
  ```
  It asks for no admin policies; it only lets updates install without a tap. A device owner app can't be uninstalled until that's undone:
  ```bash
  adb shell am start -n ai.instantcontext.kyle.frame/.HomeActivity --ez clear_device_owner true
  ```
- **One press, on any other.** Android asks on the screen, and someone taps Install.


## Android TV

`./build.sh tv` makes `build/tv/kyle-tv.apk`: the same app, without `CATEGORY_HOME` in its manifest. Some TV sticks don't allow another Home: the TiVo Stream 4K (Android 12) uninstalls any app that can be one, about a second after `adb install` says Success. Never put the frames' build on a TV.

- **Updates:** on a TV (`android.software.leanback`) the app reads `/screen/clients/android-tv.json`, which `release.sh` writes next to `android.json`, with the same version. A TV has a Google account on it, so it can't be device owner: someone presses Install.
- **Google Play Protect** may stop the install with "Unsafe app blocked", because the app targets an older Android. More details, then Install anyway.
- **Opening:** from the TV's apps row, or at start with the permission under [Starting by itself](#starting-by-itself).

## Build

```bash
./build.sh
```

This needs a JDK (17) and the Android command-line tools, with `platforms;android-23` and `build-tools;34.0.0`. Set `ANDROID_HOME` to their folder. There's no Gradle. The first build downloads the speech engine's jars into `.deps/` (about 60 MB, the `.aar` for its `classes.jar`). Output: `build/kyle-frame.apk`, or `build/tv/kyle-tv.apk` with `./build.sh tv`.

**Signing:** without our release key, `build.sh` makes a key of your own the first time (`~/.android/throwcast-dev.keystore`) and signs with it. Android won't put your build over ours, or ours over yours: uninstall one first. Your build keeps looking for our updates, which Android then refuses, so raise `versionCode` in `AndroidManifest.xml` above ours.


## Tests

```bash
./test.sh
```

The proxy, keys and store on a desktop JVM (`test/AppsTest.java`), as the Mac's and the Pi's tests. It fetches `org.json` once into `build/`.

## Install on a device

```bash
adb -s <device> install -r build/kyle-frame.apk
```

Then press Home on the device, pick **Kyle**, and tap **Always**. To press Home over ADB: `adb shell input keyevent KEYCODE_HOME`.

## Starting by itself

As the device's Home it opens when the device starts. On a device where it isn't Home, Android 10 and later need "display over other apps" for that, granted once over ADB:

```bash
adb shell appops set ai.instantcontext.kyle.frame SYSTEM_ALERT_WINDOW allow
```
