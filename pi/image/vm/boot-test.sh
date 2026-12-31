#!/bin/bash
# Checks a finished image, then starts a throwaway copy of it with no network. The image itself is only read.
# Run as root on a throwaway arm64 Linux: build-image.sh's VM, or build-image-linux.sh's machine.
#   boot-test.sh <image disk> <customer|test-login> <version> <results folder>
# Prints "CHECK ok|FAIL <what>" for each check, then TEST_DONE.
set -u
DISK=$1 KIND=$2 V=$3 O=$4 L=/mnt/lo FW=/mnt/fw R=/mnt/run
case $DISK in *[0-9]) P=${DISK}p ;; *) P=$DISK ;; esac   # its partitions
mkdir -p "$O" $L $FW $R /ov/u /ov/w
mount -o ro "${P}2" $L && mount -o ro "${P}1" $FW || { echo "CHECK FAIL image doesn't mount"; exit 1; }
check() { local what=$1; shift; if "$@" >/dev/null 2>&1; then echo "CHECK ok $what"; else echo "CHECK FAIL $what"; fi; }
none() { [ -z "$("$@" 2>/dev/null)" ]; }
has() { grep -qE -- "$1" "$2"; }

# Nobody's identity in it, on the disk as it ships
check "Kyle client is $V" has "^${V//./\\.}\$" $L/usr/local/share/kyle-pi/VERSION
check "no saved Wi-Fi" none find $L/etc/NetworkManager/system-connections $L/etc/netplan -type f
check "no Wi-Fi password on the boot partition" none grep -rlIiE '^[^#]*(password|psk)[^#]*[:=]' $FW --include=network-config --include=wpa_supplicant.conf --include=user-data
check "no SSH login keys" none find $L/root $L/home $L/etc/ssh -name 'authorized_keys*'
check "no SSH host keys (made at first start)" none find $L/etc/ssh -name 'ssh_host_*'
check "no machine id (made at first start)" has '^uninitialized$' $L/etc/machine-id
check "no user has a password" none awk -F: '$2 !~ /^[!*]/' $L/etc/shadow
check "no Kyle pairing or saved state" none find $L/home/kyle/.config $L/var/lib/kyle-pi/screen -type f
check "no shell history or logs" none find $L/root $L/home $L/var/log -type f \( -name '.*_history' -o -path '*/var/log/*' \)
check "stock host name" has '^raspberrypi$' $L/etc/hostname
check "Wi-Fi radio on, country set" bash -c "grep -q '^WirelessEnabled=true' $L/var/lib/NetworkManager/NetworkManager.state && grep -q ieee80211_regdom= $FW/cmdline.txt"
check "memory limits on from the first start" has 'cgroup_enable=memory' $FW/cmdline.txt
if [ "$KIND" = customer ]; then
  check "no login set up on the boot partition" none grep -vhE '^[[:space:]]*(#|$)' $FW/user-data
else
  check "test login on the boot partition" has 'ssh_authorized_keys' $FW/user-data
fi

# First start: no network, a virtual screen (the VM has none for it)
mount -t overlay overlay -o lowerdir=$L,upperdir=/ov/u,workdir=/ov/w $R; cp -r $FW/. $R/boot/firmware/
D=$R/etc/systemd/system/kyle-screen.service.d; mkdir -p $D
printf '[Service]\nTTYPath=\nStandardInput=null\nTTYReset=no\nTTYVHangup=no\nTTYVTDisallocate=no\nEnvironment=WLR_BACKENDS=headless WLR_RENDERER=pixman WLR_LIBINPUT_NO_DEVICES=1 LIBGL_ALWAYS_SOFTWARE=1\n' > $D/test.conf
systemd-run --unit=pi-test systemd-nspawn -q -b -D $R -M pi --private-network --capability=all --system-call-filter='@keyring bpf' --console=pipe
run() { systemd-run -q -M pi --collect --pipe --wait /bin/bash -c "$1"; }
WELCOME='wifi.html?offline=1&first=1'
for _ in $(seq 60); do sleep 2; run 'curl -s -m 3 http://127.0.0.1:9222/json' 2>/dev/null | grep -qF "$WELCOME" && break; done
check "Chromium's own offline page never shows first" run '! journalctl -b -u kyle-pi-helper | grep -q "Connected to $(sed -n s/^KYLE_SCREEN_URL=//p /etc/kyle-screen.conf)"'
sleep 8  # let it draw, and see that it stays
run 'curl -s -m 3 http://127.0.0.1:9222/json' > "$O/page.json" 2>&1
check "welcome page with Wi-Fi shows by itself" grep -qF "$WELCOME" "$O/page.json"
for u in kyle-screen kyle-pi-helper kyle-pi-root seatd NetworkManager; do check "$u runs" run "systemctl is-active $u"; done
check "daily system updates are on" run 'systemctl is-enabled kyle-os-update.timer && systemctl is-active kyle-os-update.timer'
check "updates cover Debian security, Debian and Raspberry Pi" run '[ "$(apt-config dump | grep -c "^Unattended-Upgrade::Origins-Pattern:: ")" = 3 ]'
check "the voice speaks" run 'cd /usr/local/share/kyle-pi/piper && [ "$(ls *.onnx)" = en_US-kristin-medium.onnx ] && [ "$(echo Good morning. | ./piper --model en_US-kristin-medium.onnx --output_raw 2>/dev/null | wc -c)" -gt 20000 ]'
check "the Wi-Fi country can be read and set" run 'command -v iw && grep -q "^US" /usr/share/zoneinfo/iso3166.tab'
for u in getty@tty1 userconfig systemd-networkd-wait-online; do check "$u is off" run "[ \"\$(systemctl is-enabled $u)\" = masked ]"; done
check "first-boot setup finished" run 'cloud-init status --wait | grep -q done'
check "its own SSH host keys were made" run 'ls /etc/ssh/ssh_host_ed25519_key'
if [ "$KIND" = customer ]; then
  check "SSH is off" run '! systemctl is-active ssh.service && ! systemctl is-active ssh.socket && [ "$(systemctl is-enabled ssh.service)" = disabled ]'
  check "nothing listens on port 22" run 'command -v ss && [ -z "$(ss -Hltn "sport = :22")" ]'
  check "nobody can log in" run '[ ! -s /home/pi/.ssh/authorized_keys ] && grep -qE "^pi:[!*]+:" /etc/shadow'
else
  check "the test key is set up for pi" run '[ -s /home/pi/.ssh/authorized_keys ] && systemctl is-active ssh'
fi
# These four fail only because a container has no Pi hardware, disk or first-boot wizard of its own.
run 'systemctl --failed --no-legend --plain --no-pager' 2>/dev/null | awk '{print $1}' \
  | grep -vE '^(rpi-eeprom-update|systemd-firstboot|systemd-growfs-root|systemd-remount-fs)\.service$' > "$O/failed.txt"
check "no other service failed" [ ! -s "$O/failed.txt" ]
run 'U=$(id -u kyle); XDG_RUNTIME_DIR=/run/user/$U WAYLAND_DISPLAY=wayland-0 grim /root/s.png'
cp $R/root/s.png "$O/screen.png"
check "screenshot taken" [ -s "$O/screen.png" ]
run 'journalctl -b --no-pager -o short-monotonic' > "$O/journal.txt" 2>&1
grep -m1 'Kyle unreachable' "$O/journal.txt" | cut -c1-200
systemctl stop pi-test
echo TEST_DONE
