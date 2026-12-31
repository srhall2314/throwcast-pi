# Pi client

Chromium in kiosk mode under `cage` (a one-app Wayland compositor), started by systemd at boot, plus a small helper of ours beside it.

- 0.16 (Kyle device protocol, section 15): the helper declares `chime.play`, `screen.wake` and `screen.sleep` as tools (by name alone; Kyle's contract applies) instead of the chime and screen user-agent tokens, and a `transcript` stream (kind transcript) when it has a mic. Mic lines go up as that stream's items, read as "room: …".
- `kyle-kiosk` starts Chromium. It adds our client token to the user agent (`KyleClient/0.28.1 (pi; touch; mic; sense; capture; client; restart; wifi; rotate; settings; apps; clock)`: `touch` when a touchscreen is attached as it starts, else `remote`; with our version from `/usr/local/share/kyle-pi/VERSION` and Chromium's real version read at each start) and opens the debugging port on 127.0.0.1 only.
- `kyle-pi-helper` (Python, standard library only) talks to Chromium over that port:
  - a watchdog that restarts `kyle-screen` when the page hasn't answered for 20 s (an agent's live drawing stuck in a loop);
  - the page's native bridge (`window.KyleNative`), with what the Android app 0.6 has:
    - `live.look`: Chromium's own screenshot, posted to `/screen/capture` as the screen;
    - `chime.play`: the Android app's three sounds (chime, alert, soft), made by the helper and played with `aplay` on the HDMI port the monitor is on (`KYLE_AUDIO_DEVICE` in `kyle-screen.conf` overrides it);
    - `screen.sleep` and `screen.wake`: a black cover over the page, and the monitor's brightness to 0 over DDC/CI (`ddcutil`) when the monitor answers. A ribbon-cable (DSI) panel's own backlight is used instead where there is one (`/sys/class/backlight`, set by `kyle-pi-root`). The brightness before is kept in `/var/lib/kyle-pi/brightness`. Cage can't switch off its only output (`wlr-randr --off` is accepted and ignored; it has no output power protocol). A restarted helper leaves a dimmed or dark screen so until the page says how bright (0.22.2), and wakes it after a minute if the page stays silent;
  - `client.update`: starts `kyle-update.service` (below);
  - a boot retry: while Kyle can't load (Wi-Fi not up yet, or the server down), the Pi's own "Starting" page shows (`starting.html`, 0.28.1), not Chromium's offline one. The helper opens the screen once Kyle answers, or the Wi-Fi page after 45 s (8 s on a new Pi with no network).

Where `install.sh` puts the files:
- `kyle-screen.service`, `kyle-pi-helper.service`, `kyle-update.service` and `kyle-update.timer` go in `/etc/systemd/system/`.
- `kyle-kiosk`, `kyle-pi-helper.py` and `kyle-update` go in `/usr/local/bin/` (the helper without `.py`).
- `VERSION` and `allowed_signers` go in `/usr/local/share/kyle-pi/`.
- `kyle-screen.conf` goes in `/etc/` and holds the URL: the one place the server's address is written down (the helper reads the release's copy, `/usr/local/share/kyle-pi/kyle-screen.conf`, if `/etc` has none). A Pi's own copy is kept on update, unless it still holds the previous release's default and the new release changes it: then it moves to the new server (and pairs again there).

## Device modules (0.17)

The core knows no device. Each device driver is a module: a folder in `/opt/device-modules/<name>/` with a `module.json` and a program in any language, which core updates never touch. See `../modules/README.md` for how to write one.

- The helper's loader (`module_host.py`) reads every `module.json` every 5 s and looks at the USB devices plugged in. A module whose hardware is there is started as `device-module@<name>` (user `dm-<name>`, the groups and network its manifest asks for; `kyle-pi-root` makes the user, installs its `packages` and writes the unit's drop-in). Unplugged for 30 s and not busy: stopped.
- The Pi sends Kyle one `modules` message (protocol 1.6, 0.25): `base`, `screens` and `sense`, which are its own, then each module with its tools, streams, settings, who signed it and what it shares. `device_action` calls reach it by its name, its readings go up as its streams in a live session, and its notices go to the owner's Inbox.
- Ours are signed with the module key (`module_signers`, not the core key) and listed in a catalog, `modules.json`, in the public repo's latest release. `device-module update` (run by `kyle-update`, and when new USB hardware appears that no module claims) installs ours for the hardware plugged in, and updates installed ones when the catalog has newer versions, never while busy. A module someone put in the folder themselves, or one of ours that was changed by hand, is local: never updated or replaced.
- At install and before each start, `device-module verify <name>` (as root) checks the folder against the checksum taken at install, and writes who signed it to `/run/device-signed/<name>.json` (0.25). A module installed before 0.25 counts as not signed until `device-module update` installs it again.
- `device-registry` keeps the values modules share (0.25, `device_registry.py`; `../modules/README.md`, Shared items), in `/var/lib/device-registry`. A reset erases them.
- On the Pi: `device-module list`, `device-module check <folder>`, `sudo device-module reload`, `device-module logs <name>`.
- 0.17 removes the 0.15 printer service (`kyle-pi-printer`, user `kyle-printer`) and its state; the printer is the `printer` module now.

## Its own connection to Kyle (0.25)

The helper keeps its own copy of the screen's cookie (`/var/lib/kyle-pi/screen/login`, 0600) and its own event stream (`/screen/events?part=base`). Commands that need no screen come that way: modules, settings, shared items, updates, restart. So a paired Pi works with no monitor plugged in, and tells Kyle that it has no screen. Commands that need the screen still go to the page. Pairing still needs a screen, to show the code.

## Users and services (0.15)

Since 0.15 nothing of the screen runs as root but one small service, and nothing runs as `pi`, which stays the admin login (SSH, sudo):

| Service | User | Does |
|---|---|---|
| `kyle-screen` | `kyle` (no sudo, no password, no shell, `DenyUsers` in SSH) | Chromium under cage |
| `kyle-pi-helper` | `kyle-helper` (audio, video, input, i2c) | the bridge, source proxy and keys, speech to text, camera, publisher, watchdog |
| `device-registry` | `kyle-registry` (no network) | the values device modules share |
| `sense-mic` | `sense-mic` (audio; the home network only) | opens the mic once and shares it; pairs a remote mic |
| `kyle-pi-root` | root | Wi-Fi, time zone, restart and reset, starting an update, restarting the kiosk, the slicer sandbox |

- They talk over Unix sockets (`kyle_ipc.py`): one JSON line each way. Each service checks who called with `SO_PEERCRED` and answers only its own callers: the root service takes screen actions from `kyle-helper` and `sandbox` alone from a device module's user (`dm-<name>`); a module answers `kyle-helper` and root alone.
- State is one folder per service: `/var/lib/kyle-pi/screen` (`kyle-helper`, 0700: `keys.json`, stores, caches, notices) and `/var/lib/device-modules/<name>` (each module's, 0700). `install.sh` moved a Pi's old files there once (0.15), and moved the Chromium profile (the screen's cookie) from `pi` to `kyle`, so the screen stays paired.
- Sandbox jobs (decision 4, general since 0.17): `kyle-pi-root` runs a program a module's `module.json` names (the printer's slicer) with `systemd-run` as a throwaway `DynamicUser`, with no network (`PrivateNetwork`, `IPAddressDeny=any`), `/var/lib` empty, homes hidden, the system read-only and only its own work folder writable, one job at a time. The module passes open files, never paths; outputs come back only as plain files the program wrote.
- Updates: `install.sh` restarts the root and screen services and the kiosk, never a device module (a print goes on).

## Updates (0.7)

Pis update themselves. `kyle-update.timer` runs `kyle-update` 10 minutes after boot, then every 6 hours; the `client.update` action (`device_action`) runs it at once.

- It reads `pi.json` in the latest release of [the public repo](https://github.com/srhall2314/throwcast-pi/releases/latest) (0.28.1; before, on Kyle's server). `KYLE_UPDATE_URL` in `kyle-screen.conf` overrides the folder, for modules too. If the version there is newer than `/usr/local/share/kyle-pi/VERSION`, it downloads the tarball and its signature.
- It installs only a release signed with our Pi release key, checked against `allowed_signers` (installed in `/usr/local/share/kyle-pi/`), and only if the version inside matches. Then it runs the release's own `install.sh`, which restarts the helper and the kiosk. The screen keeps its cookie, so it comes back as the same screen.
- `KYLE_UPDATES=off` in `/etc/kyle-screen.conf` stops the timer's checks, for the client and its modules (0.28.1). `client.update` and `sudo kyle-update` still update.
- Logs: `journalctl -u kyle-update`.

### Wi-Fi country (0.24)

The Wi-Fi page has a country, first set to the United States on the card image. A change counts at once (`iw reg set`) and after every restart (`cfg80211.ieee80211_regdom` in `cmdline.txt`), as `raspi-config` does it. `kyle-pi-root` does it (`wifi.country`).

### Modules and the screen (0.23)

- An app on the screen can call a device module on the same Pi (`use('module')`, [the app guide](https://artifact.instantcontext.ai/apps)): only the actions the module's `module.json` lists as `screen`, only the owner's apps, never a guest's.
- A module's status card may carry `brightness`: a screen dimmed for the night is lifted to it while the card shows, never lowered. Off hours still win.
- A module is told when its card is tapped away (`dismissed`).
- Sounds go to a USB speaker when one is plugged in, else to the monitor on HDMI (found on either card number: a Pi 4's is card1). `KYLE_AUDIO_DEVICE` still wins.

### System and browser (0.22)

`kyle-os-update.timer` runs `kyle-os-update` once a day (1 to 2 PM by the Pi's clock): Debian's and Raspberry Pi's package updates, Chromium and the kernel among them, with unattended-upgrades (`/etc/apt/apt.conf.d/52kyle-os-update` says which). It waits while a device module is busy. When Chromium changed it restarts the kiosk, and when the kernel did, or something still runs with the old copy of a replaced library (libc, OpenSSL), it reboots: only from 1 to 4 PM, when the screen wasn't in use for 30 minutes and no module is busy. `KYLE_OS_UPDATES=off` in `/etc/kyle-screen.conf` turns it off. Logs: `journalctl -u kyle-os-update`.

Releases are signed with Throwcast's key, and Pis install only those. A Pi set up before 0.7 has no updater: run `./setup.sh` on it once.



## Screen apps (0.8)

The Pi runs layer 2 apps ([the app guide](https://artifact.instantcontext.ai/apps)). The `/screen` page is the Player: it frames the app (`sandbox="allow-scripts"`, an opaque origin with no cookie) and hosts its bridge. What needs the Pi, it asks the helper over `KyleNative` (module `app`):

- `app.report`: what the Pi can do for apps. The page adds it to its `Kyle-Report` (version 2), so Kyle knows this screen runs apps.
- `app.source`: the proxy. Keys come from `/screen/keys` (the screen's cookie) into `/var/lib/kyle-pi/keys.json`, mode 0600, refreshed when the app changes, hourly, and when a keyed call gets 401/403 (at most once a minute). It uses the key's pinned hosts and auth, never the app's; caches GETs on disk (`/var/lib/kyle-pi/cache`, served stale when the network is down); rate-limits per app and source; follows no redirects; logs URLs without keys.
- `app.store`: `/var/lib/kyle-pi/store/<app>.json`, with the manifest's quota.
- `app.tts`: Piper (`/usr/local/share/kyle-pi/piper`, downloaded by `install.sh` when it can) or espeak-ng.
- Only the page's own frame may call `KyleNative`: the helper refuses a call from any other frame (an app's), and the bridge script isn't put in frames.
- Only the Kyle screen page itself (0.14.1): the document at the screen's address (`KYLE_SCREEN_URL`), on that origin. The Pi's own Wi-Fi page gets `wifi.*` and nothing else. Any other page that ends up in the tab (a link followed, an address typed with a keyboard, an app's address opened on its own) gets no answer, and after 10 s the helper opens the screen again.
- The TV remote: the helper tells the TV it's a playback device named Kyle (`cec-ctl`), grabs the kernel's CEC input device and types its keys into the page (arrows, OK, back, play/pause, digits, colors). USB keyboards and air mice work as before.
- Offline: an app's files are cached for a year (a new push has a new address), and a running app keeps running, with its store and cached sources, while the deck calls fail.
- Tests: `python3 -m unittest discover -s pi/test` (proxy, key file, store, CEC keys).
- Not yet: an app survives a reboot with no network only if Chromium can load `/screen` (it can't from cache today).

## Mic, camera and readings (0.9)

In a live session the Pi listens, looks and reports, as Kyle Screens on a Mac 0.6 does, through the same modules and the same buttons on the screen: the page starts them with the session over `KyleNative` (modules `mic`, `camera`, `sense`), and the helper sends what they find to Kyle as live input (`speech`, `mic`, `camera`, `sense`), as the screen. Any USB webcam or mic works (a Logitech C270 is both); plugging a camera in or out restarts the kiosk between sessions so Kyle hears what the Pi has (`camera` in the user agent only when it's there). A mic that comes or goes restarts nothing (0.26): the `modules` message says whether there is one, by its `transcript` stream.

- **Mic:** on with every live session; the Listening/Muted button mutes it, and muting stops it (nothing records). Speech becomes text on the Pi: Silero VAD cuts utterances and Moonshine tiny (English, int8) writes each, through sherpa-onnx. Only lines go up, with the session (so `live.listen` from another screen works too), plus the level bars on the button. The sound comes from `sense-mic`, below.
- **One mic, shared (0.26, `sense_mic.py`):** the service opens the mic only while someone listens, and gives everyone the same 48 kHz sound over a socket. Live listening and signed modules (birds) may listen at once; an unsigned module can't. It's the best USB mic plugged in (`KYLE_MIC_DEVICE` overrides), or a [remote mic](../remote) on the home network, which one Pi pairs with. The owner picks it on the Settings page (Mic), on the Kyle account page, or through their AI (`sense.mic`). A remote mic is heard in a live session only while **Live listening** is on for it; the service itself refuses otherwise. Modules find the socket in the registry, at `tc.sense/mic`. A reset lets the remote mic go.
- **Camera:** on with every live session; the Camera button turns it off (the camera closes, its light goes out). `live.look` with `source: "camera"` takes a still (≤1280 px) and the button flashes. Every 10 s OpenCV counts faces and people and reads the light, on the Pi; frames never leave it otherwise. `screen.look` never uses it. The camera is the first USB video node (`KYLE_CAMERA_DEVICE` overrides).
- **Sense:** room (sound level in dBFS, talking, people, faces, light, mic and camera state) and the Pi (temperature and a thermal state, undervoltage and throttling from the firmware, CPU, memory, display asleep, network and Wi-Fi signal, uptime), every 5 s, sent when something changes and at least every minute.
- `kyle-pi-feeds` does the listening and looking, one process per feed, in its own venv (`/usr/local/share/kyle-pi/feeds`: sherpa-onnx from pip over Debian's numpy and OpenCV, and the models, about 120 MB, which `install.sh` fetches once). The helper stays standard library only.
- Testing without the hardware: `KYLE_MIC_FILE=/path/speech.wav` and `KYLE_CAMERA_FILE=/path/photo.jpg` in `/etc/kyle-screen.conf` stand in for them. Tests: `KYLE_FEEDS_MODELS=… KYLE_TEST_SPEECH=… KYLE_TEST_PHOTO=… python3 -m unittest discover -s pi/test` (without those, the device-free tests run and the rest are skipped).

## Live routes (0.10)

The owner's AI, holding live sessions on this Pi and another screen, can send the Pi's camera or one of its streams there (`live.route`). The page passes Kyle's `live.publish` to the helper over `KyleNative`; `kyle-pi-feeds publish` sends it through Cloudflare Realtime by way of the media Worker, with the pass Kyle sent, and the helper tells Kyle it's up (with the Worker's receipt). Video and readings never pass through Kyle or the helper.

- **Camera:** 1280×720 at 30 fps from the webcam, through the Pi 4's hardware H.264 encoder (V4L2 M2M via PyAV): about 10% of the Pi's CPU, under 50 °C. While the camera is routed, the camera feed (stills, people counts) pauses: one process holds a webcam. A keyframe every second.
- **Streams:** `machine` (the Pi itself, 5 a second) and `room` (the room's readings, once a second), declared to Kyle at the first session. A control channel, when the AI gives one, comes back to the agent as live input (`event` named `control`); pings are answered on the Pi.
- A route stops when Kyle says (`live.unpublish`: unroute, or either session ended) or at its time (`until`, moved by `live.extend` when a session is renewed).
- `install.sh` adds aiortc and PyAV to the feeds venv; the user agent says `publish` once they're there.
- Testing: with `KYLE_CAMERA_FILE` set, a routed camera sends a test pattern. `KYLE_TEST_ROUTE` (a `live.publish` as JSON, as Kyle sends it) runs the real publisher in `test_publish.py` on a Pi.

## No mouse pointer

The screen never shows a mouse pointer: `install.sh` writes a cursor theme of transparent pixels (`kyle-blank-cursors.py`, into `/usr/local/share/kyle-pi/cursors/default`) and `kyle-kiosk` points cage and Chromium at it. A touch monitor counts as a mouse, so without this cage drew an arrow in the middle of the screen. For a Pi driven with an air mouse, put `KYLE_CURSOR=show` in `/etc/kyle-screen.conf` and restart `kyle-screen`.

## Set up a new Pi

Raspberry Pi OS Lite (Debian 13, 64-bit), user `pi`, Wi-Fi and SSH set in the imager. Then:

```bash
./setup.sh pi@<host>
```

The script copies this folder to the Pi and runs `install.sh` there, the same install each update runs: it installs the packages that are missing (`cage chromium fonts-inter grim seatd alsa-utils ddcutil wlr-randr espeak-ng v4l-utils python3-opencv` and a few more), loads `i2c-dev` at boot, installs the files, and enables the services and the update timer. Every screen shows landscape: a ribbon-cable panel built upright (Raspberry Pi's Touch Displays 2) is turned a quarter by itself, picture and touch, for a stand with its USB-C edge down. For one that stands another way: ⋯ › Settings › Rotate, or Rotate on the Wi-Fi page a new Pi starts with (a quarter turn at a time, and it goes back after 20 s unless someone keeps it), or the owner's AI (`display.rotate`). It's saved as `KYLE_ROTATE`, which can be set by hand too (0, 90, 180 or 270: clockwise from upright) in `/etc/kyle-screen.conf`; then restart `kyle-screen`. After a reboot, the screen shows a pairing code. A Pi whose card was erased comes back as the device it was when the same person pairs it again, with its name, board and history: the helper tells Kyle which Pi it is, by a hash of the board's serial number. Reset in the screen's menu, or disconnecting it in Kyle, still starts it afresh.

## Day to day

- Restart: `sudo systemctl restart kyle-screen`
- Logs: `journalctl -u kyle-screen -f`, and the helper's: `journalctl -u kyle-pi-helper -f`
- Screenshot:
  ```bash
  ssh pi 'sudo XDG_RUNTIME_DIR=/run/user/1000 grim /tmp/s.png' && scp pi:/tmp/s.png .
  ```
