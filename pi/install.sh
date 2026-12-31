#!/bin/bash
# Installs this Pi client from an unpacked release (or this folder). Run as root.
# setup.sh runs it on a new Pi; kyle-update runs it for each update.
set -euo pipefail
cd "$(dirname "$0")"

# Packages the client needs. Only installs what's missing, so an update without new ones stays offline from apt.
PKGS="cage wlr-randr chromium fonts-inter grim seatd alsa-utils ddcutil curl openssh-client python3 espeak-ng v4l-utils python3-venv python3-numpy python3-opencv opencv-data bzip2 unattended-upgrades iw tzdata"
missing=$(for p in $PKGS; do dpkg -s "$p" >/dev/null 2>&1 || echo "$p"; done)
if [ -n "$missing" ]; then
  apt-get update
  apt-get install -y $missing
fi
# ddcutil (screen.sleep dims the monitor over DDC/CI) needs the i2c-dev module at boot.
echo i2c-dev > /etc/modules-load.d/i2c-dev.conf
# Memory limits for sandbox jobs (the slicer's MemoryMax): Raspberry Pi kernels boot with the memory cgroup off, so
# systemd can't enforce a cap without these. Takes effect at the next reboot; this never reboots (a print may be running).
for CMDLINE in /boot/firmware/cmdline.txt /boot/cmdline.txt; do
  if [ -f "$CMDLINE" ]; then
    grep -qw cgroup_enable=memory "$CMDLINE" || sed -i '1 s/$/ cgroup_enable=memory cgroup_memory=1/' "$CMDLINE"
    break
  fi
done

# Users (0.15, review A1). Nothing of the screen runs as pi (the admin login, with sudo) or as root but kyle-pi-root:
# - kyle: the kiosk (Chromium under cage). No sudo, no password, no shell, no SSH.
# - kyle-helper: the screen's native half (kyle-pi-helper). Its own state, and the source keys only it reads.
# - dm-<name>: each device module (0.17), made by kyle-pi-root when the module first starts. Its own state.
# Group kyle-pi: those that may open kyle-pi-root's socket.
getent group kyle-pi >/dev/null || groupadd --system kyle-pi
getent group i2c >/dev/null || groupadd --system i2c
getent group render >/dev/null || groupadd --system render
id kyle >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/kyle --shell /usr/sbin/nologin --comment 'Kyle screen kiosk' kyle
usermod -a -G video,render,input,audio kyle
id kyle-helper >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --comment 'Kyle screen helper' kyle-helper
# kyle-registry (0.25): what device modules keep and share (device-registry), secrets included. No network.
id kyle-registry >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --comment 'Device registry' kyle-registry
# sense-mic (0.26): this Pi's mic, opened once and shared (sense_mic.py).
id sense-mic >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --comment 'Shared mic' sense-mic
passwd -l kyle >/dev/null
# SSH never lets them in, keys or not.
install -d /etc/ssh/sshd_config.d
printf 'DenyUsers kyle kyle-helper kyle-registry sense-mic dm-*\n' > /etc/ssh/sshd_config.d/kyle-screen.conf
systemctl reload ssh 2>/dev/null || true

FIRST=
# 0.17: the printer is a device module now (/opt/device-modules/printer, from our catalog). The 0.15 printer service,
# its user and its files go (pure test mode: no print history is kept across this).
if [ -f /etc/systemd/system/kyle-pi-printer.service ]; then
  systemctl disable --now kyle-pi-printer 2>/dev/null || true
  rm -f /etc/systemd/system/kyle-pi-printer.service /usr/local/bin/kyle-pi-printer
  rm -f /usr/local/share/kyle-pi/kyle_printer.py /usr/local/share/kyle-pi/kyle_buffer.py
  rm -rf /var/lib/kyle-pi/printer /var/lib/kyle-pi-slice
  userdel kyle-printer 2>/dev/null || true
fi

install -m 755 kyle-kiosk /usr/local/bin/kyle-kiosk
install -m 755 kyle-pi-helper.py /usr/local/bin/kyle-pi-helper
install -m 755 kyle-pi-root.py /usr/local/bin/kyle-pi-root
install -m 755 device-module /usr/local/bin/device-module
install -m 755 kyle-pi-feeds.py /usr/local/bin/kyle-pi-feeds
install -m 755 kyle-update kyle-os-update /usr/local/bin/
install -m 644 kyle-screen.service kyle-pi-helper.service kyle-pi-root.service device-module@.service device-registry.service sense-mic.service kyle-update.service kyle-update.timer kyle-os-update.service kyle-os-update.timer /etc/systemd/system/
install -d /usr/local/share/kyle-pi
install -m 644 VERSION allowed_signers /usr/local/share/kyle-pi/
# The module key's public half (our signed device modules); a build without it installs no catalog modules.
[ -f module_signers ] && install -m 644 module_signers /usr/local/share/kyle-pi/
# The helper's loader and what modules use (device_module: the socket and manifest; device_buffer: job history).
install -m 644 device_module.py device_buffer.py device_registry.py sense_mic.py mic_remote.py mic_cards.py module_host.py kyle_ipc.py wifi.html starting.html settings.html /usr/local/share/kyle-pi/
# No mouse pointer on the screen: a cursor theme of transparent pixels, which kyle-kiosk gives cage and Chromium
# (KYLE_CURSOR=show in /etc/kyle-screen.conf brings the pointer back, for a Pi driven with an air mouse).
python3 kyle-blank-cursors.py /usr/local/share/kyle-pi/cursors/default
# The URL is the Pi's own setting: a new Pi gets ours. When a release moves the default (a new server), a Pi still on
# the previous release's default moves with it; a URL someone set by hand is kept. The release's own conf is kept in
# /usr/local/share/kyle-pi, so the next install knows what the previous default was.
url_in() { sed -n 's/^KYLE_SCREEN_URL=//p' "$1" 2>/dev/null | head -n 1; }
if [ ! -f /etc/kyle-screen.conf ]; then
  install -m 644 kyle-screen.conf /etc/kyle-screen.conf
else
  was=$(url_in /usr/local/share/kyle-pi/kyle-screen.conf) now=$(url_in kyle-screen.conf) have=$(url_in /etc/kyle-screen.conf)
  if [ -n "$was" ] && [ -n "$now" ] && [ "$was" != "$now" ] && [ "$have" = "$was" ]; then
    NOW="$now" python3 -c 'import os, re, sys; p = "/etc/kyle-screen.conf"; s = open(p).read(); open(p, "w").write(re.sub(r"(?m)^KYLE_SCREEN_URL=.*$", lambda m: "KYLE_SCREEN_URL=" + os.environ["NOW"], s, count=1))'
    echo "The screen's server moved: $was -> $now (it pairs again there)."
  fi
fi
install -m 644 kyle-screen.conf /usr/local/share/kyle-pi/kyle-screen.conf

# System and browser updates (0.22): what kyle-os-update installs each day. A Pi whose owner turned that off
# (KYLE_OS_UPDATES=off) keeps its own apt settings.
if grep -qx 'KYLE_OS_UPDATES=off' /etc/kyle-screen.conf; then rm -f /etc/apt/apt.conf.d/52kyle-os-update
else install -m 644 kyle-os-update.apt.conf /etc/apt/apt.conf.d/52kyle-os-update; fi

# State (0.15): one folder per service, each its own user's alone (systemd's StateDirectory keeps the owners right).
#   screen/   kyle-helper: source keys (keys.json), app stores, caches, brightness, Inbox notices waiting to send
# A Pi from before 0.15 had them all at the top, root's: they move once.
install -d -m 755 /var/lib/kyle-pi
install -d -m 700 /var/lib/kyle-pi/screen
for f in keys.json store cache brightness notices.json; do
  if [ -e "/var/lib/kyle-pi/$f" ] && [ ! -e "/var/lib/kyle-pi/screen/$f" ]; then mv "/var/lib/kyle-pi/$f" /var/lib/kyle-pi/screen/; fi
done
chown -R kyle-helper:kyle-helper /var/lib/kyle-pi/screen
# Device modules (0.17): their folders (root's; ours from the catalog, yours by hand), and the sandbox jobs' work
# folders (root's alone; each job's own folder in it is the only place its throwaway user writes). Each module's
# state is /var/lib/device-modules/<name>, its own (systemd's StateDirectory).
install -d -m 755 /opt/device-modules
install -d -m 700 /var/lib/device-sandbox
# 0.26: the remote mic is the Pi's now, not the bird module's. Its pairing is copied once, before sense-mic first runs, so
# nobody pairs again; birds lets go of its own copy when it next updates.
OLD=/var/lib/device-modules/birds/outdoor.json
if [ -f "$OLD" ] && [ ! -L "$OLD" ] && [ ! -e /var/lib/sense-mic/mic.json ]; then
  install -d -o sense-mic -g sense-mic -m 700 /var/lib/sense-mic
  install -o sense-mic -g sense-mic -m 600 "$OLD" /var/lib/sense-mic/from-birds.json
fi

# The kiosk's Chromium profile holds the screen's cookie (who it is to Kyle): it moves from pi to kyle, so the screen
# stays paired. Chromium on Linux with --password-store=basic keeps cookies the same way under any user.
if [ ! -d /home/kyle/.config/chromium ] && [ -d /home/pi/.config/chromium ]; then
  if systemctl is-active --quiet kyle-screen; then FIRST=1; systemctl stop kyle-screen; fi
  install -d -o kyle -g kyle -m 700 /home/kyle/.config
  mv /home/pi/.config/chromium /home/kyle/.config/chromium
  chown -R kyle:kyle /home/kyle/.config/chromium
  echo "Moved the kiosk's Chromium profile from pi to kyle."
fi
# Every file fetched below is checked against its SHA-256 before it's used (review A10): the release is signed, and
# what it downloads is pinned here. A file that doesn't match is thrown away, and that part waits for the next update.
sha_ok() {  # sha_ok <file> <sha256>
  echo "$2  $1" | sha256sum -c --status - 2>/dev/null || { echo "$(basename "$1") didn't match its checksum; not used." >&2; return 1; }
}
PIPER_SHA=fea0fd2d87c54dbc7078d0f878289f404bd4d6eea6e7444a77835d1537ab88eb
VOICE_SHA=c2206f572df2956c50b1ae3367eebce3853c663e890cba8048cd62b1e4dbe6c7
MOONSHINE_SHA=d5fe6ec4334fef36255b2a4010412cad4c007e33103fec62fb5d17cad88086f2
SILERO_SHA=9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6
# tts: Piper and its voice Kristin (public domain) when they download (about 90 MB, once); espeak-ng until then, or if
# they can't. 0.24 replaced the voice lessac, whose recordings are for research only: it goes, with or without the new one.
PIPER=/usr/local/share/kyle-pi/piper
VOICE=en_US-kristin-medium
rm -f "$PIPER"/en_US-lessac-medium.onnx*
if [ "$(uname -m)" = aarch64 ]; then
  ( set +e
    t=$(mktemp -d)
    if [ ! -x "$PIPER/piper" ]; then
      curl -fsSL --max-time 300 -o "$t/p.tgz" https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_aarch64.tar.gz \
        && sha_ok "$t/p.tgz" $PIPER_SHA && tar -xzf "$t/p.tgz" -C "$t" && rm -rf "$PIPER" && mv "$t/piper" "$PIPER" \
        && echo "Piper installed." || echo "Piper didn't download; tts uses espeak-ng."
    fi
    if [ -x "$PIPER/piper" ] && [ ! -f "$PIPER/$VOICE.onnx" ]; then
      # The .onnx last: the helper speaks with it as soon as it's there.
      curl -fsSL --max-time 600 -o "$t/v.tbz" https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-$VOICE.tar.bz2 \
        && sha_ok "$t/v.tbz" $VOICE_SHA && tar -xjf "$t/v.tbz" -C "$t" && v="$t/vits-piper-$VOICE" \
        && mv "$v/$VOICE.onnx.json" "$PIPER/" && mv "$v/MODEL_CARD" "$PIPER/$VOICE.MODEL_CARD" && mv "$v/$VOICE.onnx" "$PIPER/" \
        && echo "The voice is installed." || echo "The voice didn't download; tts uses espeak-ng until the next update."
    fi
    rm -rf "$t" ) || true
fi

# Feeds (0.9): the mic's speech to text and the camera's counts, on the Pi, in a venv beside Debian's numpy and
# OpenCV: sherpa-onnx (pip), Silero VAD and Moonshine tiny English (int8, about 120 MB, once). Without them the
# screen still works; it just has no mic or camera feed (the helper says the engine isn't installed).
FEEDS=/usr/local/share/kyle-pi/feeds
SHERPA=2.0.4
AIORTC=1.17.2
AV=19.1.0
MODELS_URL=https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models
( set +e
  if [ ! -x "$FEEDS/venv/bin/python3" ] || ! "$FEEDS/venv/bin/python3" -c "import sherpa_onnx; assert sherpa_onnx.__version__ == '$SHERPA'" 2>/dev/null; then
    python3 -m venv --system-site-packages "$FEEDS/venv" \
      && "$FEEDS/venv/bin/pip" install -q --disable-pip-version-check --require-hashes --no-deps -r feeds-requirements.txt \
      && echo "Feeds: sherpa-onnx $SHERPA installed." || echo "Feeds: sherpa-onnx didn't install; no mic feed until the next update."
  fi
  # Live routes (0.10): the publisher (kyle-pi-feeds publish) sends the camera or a stream through Cloudflare with
  # WebRTC (aiortc) and the Pi's hardware H.264 encoder (PyAV's h264_v4l2m2m; x264 on a Pi 5).
  if [ -x "$FEEDS/venv/bin/python3" ] && ! "$FEEDS/venv/bin/python3" -c "import aiortc, av; assert aiortc.__version__ == '$AIORTC'" 2>/dev/null; then
    "$FEEDS/venv/bin/pip" install -q --disable-pip-version-check --require-hashes --no-deps -r feeds-requirements.txt \
      && echo "Feeds: publisher (aiortc $AIORTC) installed." || echo "Feeds: the publisher didn't install; no live routes from this Pi until the next update."
  fi
  install -d "$FEEDS/models"
  if [ ! -f "$FEEDS/models/sherpa-onnx-moonshine-tiny-en-int8/tokens.txt" ]; then
    t=$(mktemp -d)
    curl -fsSL --max-time 900 -o "$t/m.tbz" "$MODELS_URL/sherpa-onnx-moonshine-tiny-en-int8.tar.bz2" \
      && sha_ok "$t/m.tbz" $MOONSHINE_SHA && tar -xjf "$t/m.tbz" -C "$t" && rm -rf "$t/sherpa-onnx-moonshine-tiny-en-int8/test_wavs" \
      && mv "$t/sherpa-onnx-moonshine-tiny-en-int8" "$FEEDS/models/" && echo "Feeds: Moonshine tiny installed." \
      || echo "Feeds: the speech model didn't download; trying again at the next update."
    rm -rf "$t"
  fi
  [ -f "$FEEDS/models/silero_vad.onnx" ] || { curl -fsSL --max-time 120 -o "$FEEDS/models/silero_vad.onnx.part" "$MODELS_URL/silero_vad.onnx" \
    && sha_ok "$FEEDS/models/silero_vad.onnx.part" $SILERO_SHA && mv "$FEEDS/models/silero_vad.onnx.part" "$FEEDS/models/silero_vad.onnx"; } \
    || { rm -f "$FEEDS/models/silero_vad.onnx.part"; echo "Feeds: the VAD model didn't download."; }
) || true
# The webcam's mic and camera: kyle-helper reads them (groups audio and video, in its unit).

systemctl daemon-reload
systemctl enable seatd kyle-screen kyle-pi-root device-registry sense-mic kyle-pi-helper kyle-update.timer kyle-os-update.timer
systemctl start kyle-update.timer kyle-os-update.timer
# A running screen picks up the new version now; a new Pi starts at its reboot. Device modules keep running (a print
# goes on); each picks up a new device_module.py at its own next start.
if [ -n "$FIRST" ] || systemctl is-active --quiet kyle-screen; then
  systemctl restart kyle-pi-root device-registry sense-mic
  systemctl restart kyle-pi-helper kyle-screen
fi
echo "Kyle Pi client $(cat VERSION) installed."
