#!/bin/bash
# Installs Kyle's Pi client into a Raspberry Pi OS image, as root on a throwaway arm64 Linux: build-image.sh's VM, or build-image-linux.sh's machine.
#   install-kyle.sh <image disk, e.g. /dev/vdb> <pi.tar: `git archive <ref> pi`>
# The image must already be bigger than stock (build-image.sh makes it 9 GB). It ends with nobody's Wi-Fi, keys or pairing in it.
set -euxo pipefail
DISK=$1 TAR=$2 R=/mnt/pi
case $DISK in *[0-9]) P=${DISK}p ;; *) P=$DISK ;; esac   # its partitions: /dev/vdb2, /dev/loop0p2
export DEBIAN_FRONTEND=noninteractive

echo ', +' | sfdisk --no-reread -N2 "$DISK"; partprobe "$DISK" || partx -u "$DISK"; udevadm settle
e2fsck -fy "${P}2" || [ $? -le 1 ]; resize2fs "${P}2"
mkdir -p $R; mount "${P}2" $R; mount "${P}1" $R/boot/firmware
for d in dev dev/pts proc sys; do mount --bind /$d $R/$d; done
mount -t tmpfs tmpfs $R/tmp
[ -e $R/etc/resolv.conf ] || [ -L $R/etc/resolv.conf ] && mv $R/etc/resolv.conf $R/etc/resolv.conf.stock
cat /etc/resolv.conf > $R/etc/resolv.conf
printf '#!/bin/sh\nexit 101\n' > $R/usr/sbin/policy-rc.d; chmod +x $R/usr/sbin/policy-rc.d

mkdir $R/tmp/src; tar -xf "$TAR" -C $R/tmp/src
chroot $R /bin/bash -c 'cd /tmp/src/pi && ./install.sh'

# What the client needs must be there: install.sh carries on when a download fails.
S=$R/usr/local/share/kyle-pi
for f in $S/piper/piper $S/piper/en_US-kristin-medium.onnx $S/feeds/models/silero_vad.onnx \
         $S/feeds/models/sherpa-onnx-moonshine-tiny-en-int8/tokens.txt $R/usr/bin/chromium $R/usr/bin/cage; do [ -s "$f" ]; done
chroot $R /usr/local/share/kyle-pi/feeds/venv/bin/python3 -c 'import sherpa_onnx, aiortc, av, cv2; print("feeds ok")'

# First start with a touchscreen and no network:
# - Pi OS keeps Wi-Fi off until a country is set. Kyle's Wi-Fi page needs it on. Country: US.
sed -i 's/^WirelessEnabled=.*/WirelessEnabled=true/' $R/var/lib/NetworkManager/NetworkManager.state
grep -q '^WirelessEnabled=true' $R/var/lib/NetworkManager/NetworkManager.state
grep -q ieee80211_regdom $R/boot/firmware/cmdline.txt || sed -i '1 s/$/ cfg80211.ieee80211_regdom=US/' $R/boot/firmware/cmdline.txt
# - Pi OS asks for a user name on another console and switches the screen to it. Masked, so first boot's presets can't
#   turn it back on. User pi stays locked: no password and no key, so nobody can log in.
ln -sf /dev/null $R/etc/systemd/system/userconfig.service
rm -f $R/etc/systemd/system/multi-user.target.wants/userconfig.service

# - SSH is off (Dec 24 review, finding 2). Not masked: a maker turns it on with a file on the boot partition before the
#   first start (Pi OS's own `ssh`, or cloud-init's user-data). The first boot applies systemd's presets, which turn
#   every service on, so it's off there too. Passwords don't work either, unless that user-data says so (ssh_pwauth;
#   cloud-init's 50-cloud-init.conf is read first).
chroot $R systemctl disable ssh.service ssh.socket
mkdir -p $R/etc/systemd/system-preset
printf 'disable ssh.service\ndisable ssh.socket\n' > $R/etc/systemd/system-preset/00-kyle.preset
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' > $R/etc/ssh/sshd_config.d/90-kyle-image.conf

# - The kiosk waits for the network, and systemd-networkd's wait gives up only after 2 minutes. NetworkManager runs the
#   network here, with its own wait, so networkd's is masked: the Wi-Fi page comes 2 minutes sooner.
ln -sf /dev/null $R/etc/systemd/system/systemd-networkd-wait-online.service

# - The text login on tty1 conflicts with the kiosk (kyle-screen.service: Conflicts=getty@tty1). On a first start,
#   cloud-init sets up the user and that ends in cancel-rename, which starts that login: systemd then drops the kiosk,
#   and there's a login prompt and no Kyle. The login is masked, and cancel-rename (it only ends the user name
#   question, already gone) does nothing; diverted, so a package update doesn't bring it back.
ln -sf /dev/null $R/etc/systemd/system/getty@tty1.service
chroot $R dpkg-divert --local --rename --divert /usr/bin/cancel-rename.distrib --add /usr/bin/cancel-rename
printf '#!/bin/sh\nexit 0\n' > $R/usr/bin/cancel-rename; chmod 755 $R/usr/bin/cancel-rename
rm -f $R/etc/ssh/sshd_config.d/rename_user.conf

# Clean: nothing of this build, and nobody's identity.
chroot $R apt-get clean
rm -rf $R/var/lib/apt/lists/* $R/root/.cache $R/usr/sbin/policy-rc.d $R/etc/ssh/ssh_host_* $R/var/lib/systemd/random-seed \
       $R/var/lib/systemd/credential.secret $R/var/lib/cloud/* $R/etc/NetworkManager/system-connections/* $R/home/kyle/.config $R/root/.bash_history
find $R/var/log -type f -delete
rm -f $R/etc/resolv.conf; [ -L $R/etc/resolv.conf.stock ] || [ -e $R/etc/resolv.conf.stock ] && mv $R/etc/resolv.conf.stock $R/etc/resolv.conf
echo uninitialized > $R/etc/machine-id; rm -f $R/var/lib/dbus/machine-id
# A Pi has no clock of its own: it starts from here until the network sets it, so certificates aren't "not valid yet".
mkdir -p $R/var/lib/systemd/timesync; touch $R/var/lib/systemd/timesync/clock
chroot $R chown -R systemd-timesync:systemd-timesync /var/lib/systemd/timesync || true

chroot $R systemctl is-enabled seatd kyle-screen kyle-pi-root kyle-pi-helper kyle-update.timer kyle-os-update.timer systemd-timesyncd NetworkManager
cat $R/boot/firmware/cmdline.txt; cat $S/VERSION; df -h $R $R/boot/firmware
umount -R $R

# Small again: the Pi grows it to the card at first start.
e2fsck -fy "${P}2" || [ $? -le 1 ]; resize2fs -M "${P}2"
B=$(dumpe2fs -h "${P}2" 2>/dev/null | awk '/^Block count/{print $3}')
N=$((B * 8 + 1048576))   # 512 MB spare, in 512-byte sectors (4 KB blocks)
echo ", $N" | sfdisk --no-reread -N2 "$DISK"; partprobe "$DISK" || partx -u "$DISK"; udevadm settle
resize2fs "${P}2"; e2fsck -fn "${P}2"
START=$(sfdisk -d "$DISK" | awk -F'[ ,=]+' '/2 :/{for(i=1;i<=NF;i++) if($i=="start") print $(i+1)}')
echo "IMAGE_BYTES=$(( (START + N) * 512 ))"
sync; echo BUILD_OK
