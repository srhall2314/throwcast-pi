#!/bin/bash
# Makes a Raspberry Pi OS Lite Pi a remote mic: a USB mic whose sound goes to another Pi (the one that names the birds, say).
# For a Pi Zero 2 W or Zero W; any newer Pi works too. Run as root on the Pi (`sudo ./install.sh`, then reboot), or in an image
# (image/build.sh). Running it again updates it; the claim stays.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run it with sudo" >&2; exit 1; }
cd "$(dirname "$0")"
CARDS=mic_cards.py; [ -f $CARDS ] || CARDS=../pi/mic_cards.py   # the Pi's own mic service uses it too
export DEBIAN_FRONTEND=noninteractive
need=$(for p in alsa-utils avahi-daemon openssl python3 unattended-upgrades; do dpkg -s $p >/dev/null 2>&1 || echo $p; done)
[ -z "$need" ] || { apt-get update; apt-get install -y --no-install-recommends $need; }

D=/usr/local/share/bird-remote
install -d $D
install -m 755 bird-remote.py $D/
install -m 644 $CARDS $D/mic_cards.py
install -m 644 bird-remote.service /etc/systemd/system/
install -d /etc/avahi/services
install -m 644 avahi.service /etc/avahi/services/bird-remote.service

# Wi-Fi's power saving drops the line for seconds at a time.
install -d /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave=2\n' > /etc/NetworkManager/conf.d/90-bird-remote.conf

# Nobody looks after it: logs stay in memory (cards wear out, and the power gets pulled), a hang restarts it, and it
# updates its system by itself, restarting at 2 AM when an update needs that. An update can keep a Zero W's one core busy
# for a long time: at 15 s the watchdog restarted it in the middle of one. So 2 minutes, and updates give way to the rest.
install -d /etc/systemd/journald.conf.d /etc/systemd/system.conf.d
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=16M\n' > /etc/systemd/journald.conf.d/90-bird-remote.conf
printf '[Manager]\nRuntimeWatchdogSec=2min\n' > /etc/systemd/system.conf.d/90-bird-remote.conf
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades
install -d /etc/systemd/system/apt-daily-upgrade.service.d /etc/systemd/system/apt-daily.service.d
for u in apt-daily apt-daily-upgrade; do
  printf '[Service]\nNice=19\nCPUWeight=10\nIOSchedulingClass=idle\n' > /etc/systemd/system/$u.service.d/90-bird-remote.conf
done
cat > /etc/apt/apt.conf.d/52bird-remote <<'APT'
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Origins-Pattern { "origin=Debian,codename=${distro_codename},label=Debian"; "origin=Debian,codename=${distro_codename}-security,label=Debian-Security"; "origin=Raspbian,codename=${distro_codename},label=Raspbian"; "origin=Raspberry Pi Foundation,codename=${distro_codename}"; };
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "02:00";
Dpkg::Options { "--force-confdef"; "--force-confold"; };
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
APT

systemctl daemon-reload 2>/dev/null || true
systemctl enable bird-remote avahi-daemon
[ ! -d /run/systemd/system ] || systemctl restart bird-remote avahi-daemon
