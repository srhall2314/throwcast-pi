#!/bin/bash
# build.sh's inner half: installs the bird remote into a Raspberry Pi OS image, and leaves nobody's Wi-Fi, keys or claim
# in it. The same first-start choices as ../../pi/image/vm/install-kyle.sh, which says why for each.
#   install-in-image.sh <loop device> <remote.tar> <mount folder>
set -euxo pipefail
DISK=$1 TAR=$2 R=$3 P=${1}p
echo ', +' | sfdisk --no-reread -N2 "$DISK"; partprobe "$DISK" || partx -u "$DISK"; udevadm settle
e2fsck -fy "${P}2" || [ $? -le 1 ]; resize2fs "${P}2"
mkdir -p $R; mount "${P}2" $R; mount "${P}1" $R/boot/firmware
for d in dev dev/pts proc sys; do mount --bind /$d $R/$d; done
mount -t tmpfs tmpfs $R/tmp
{ [ -e $R/etc/resolv.conf ] || [ -L $R/etc/resolv.conf ]; } && mv $R/etc/resolv.conf $R/etc/resolv.conf.stock
cat /etc/resolv.conf > $R/etc/resolv.conf
printf '#!/bin/sh\nexit 101\n' > $R/usr/sbin/policy-rc.d; chmod +x $R/usr/sbin/policy-rc.d

tar -xf "$TAR" -C $R/tmp
chroot $R /tmp/remote/install.sh
echo bird-remote > $R/etc/hostname; sed -i 's/\braspberrypi\b/bird-remote/g' $R/etc/hosts

# Wi-Fi on, with a country. Raspberry Pi Imager's own Wi-Fi settings change both.
sed -i 's/^WirelessEnabled=.*/WirelessEnabled=true/' $R/var/lib/NetworkManager/NetworkManager.state
grep -q '^WirelessEnabled=true' $R/var/lib/NetworkManager/NetworkManager.state
grep -q ieee80211_regdom $R/boot/firmware/cmdline.txt || sed -i '1 s/$/ cfg80211.ieee80211_regdom=US/' $R/boot/firmware/cmdline.txt
# No question for a user name, which nobody could answer. SSH is off unless Imager's settings turn it on.
ln -sf /dev/null $R/etc/systemd/system/userconfig.service
rm -f $R/etc/systemd/system/multi-user.target.wants/userconfig.service $R/etc/ssh/sshd_config.d/rename_user.conf
chroot $R systemctl disable ssh.service ssh.socket
mkdir -p $R/etc/systemd/system-preset
printf 'disable ssh.service\ndisable ssh.socket\n' > $R/etc/systemd/system-preset/00-bird-remote.preset
ln -sf /dev/null $R/etc/systemd/system/systemd-networkd-wait-online.service

chroot $R apt-get clean
rm -rf $R/var/lib/apt/lists/* $R/root/.cache $R/usr/sbin/policy-rc.d $R/etc/ssh/ssh_host_* $R/var/lib/systemd/random-seed \
       $R/var/lib/systemd/credential.secret $R/var/lib/cloud/* $R/etc/NetworkManager/system-connections/* $R/root/.bash_history \
       $R/var/lib/private/bird-remote $R/var/lib/bird-remote
find $R/var/log -type f -delete
rm -f $R/etc/resolv.conf; if [ -L $R/etc/resolv.conf.stock ] || [ -e $R/etc/resolv.conf.stock ]; then mv $R/etc/resolv.conf.stock $R/etc/resolv.conf; fi
echo uninitialized > $R/etc/machine-id; rm -f $R/var/lib/dbus/machine-id
mkdir -p $R/var/lib/systemd/timesync; touch $R/var/lib/systemd/timesync/clock
chroot $R chown -R systemd-timesync:systemd-timesync /var/lib/systemd/timesync || true
cat $R/boot/firmware/cmdline.txt; df -h $R
umount -R $R

# Small again: the Pi grows it to the card at first start.
e2fsck -fy "${P}2" || [ $? -le 1 ]; resize2fs -M "${P}2"
B=$(dumpe2fs -h "${P}2" 2>/dev/null | awk '/^Block count/{print $3}')
N=$((B * 8 + 524288))   # 256 MB spare, in 512-byte sectors (4 KB blocks)
echo ", $N" | sfdisk --no-reread -N2 "$DISK"; partprobe "$DISK" || partx -u "$DISK"; udevadm settle
resize2fs "${P}2"; e2fsck -fn "${P}2"
START=$(sfdisk -d "$DISK" | awk -F'[ ,=]+' '/2 :/{for(i=1;i<=NF;i++) if($i=="start") print $(i+1)}')
echo "IMAGE_BYTES=$(( (START + N) * 512 ))"
sync
