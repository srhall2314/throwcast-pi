#!/bin/bash
# build.sh's check: looks through the finished image, then starts a throwaway copy with no network and claims its mic.
#   boot-test.sh <loop device, read only> <results folder> <zero2w|zerow>
# zerow is 32-bit: its program runs under emulation, but not a whole start.
# Prints "CHECK ok|FAIL <what>", then TEST_DONE.
set -u
P=${1}p O=$2 BOARD=$3 L=/mnt/birdlo R=/mnt/birdrun
mkdir -p $L $R /ov/bu /ov/bw
mount -o ro "${P}2" $L && mount -o ro "${P}1" $L/boot/firmware || { echo "CHECK FAIL image doesn't mount"; exit 1; }
FW=$L/boot/firmware
check() { local what=$1; shift; if "$@" >/dev/null 2>&1; then echo "CHECK ok $what"; else echo "CHECK FAIL $what"; fi; }
none() { [ -z "$("$@" 2>/dev/null)" ]; }
check "no saved Wi-Fi" none find $L/etc/NetworkManager/system-connections $L/etc/netplan -type f
check "no Wi-Fi password on the boot partition" none grep -rlIiE '^[^#]*(password|psk)[^#]*[:=]' $FW --include=network-config --include=wpa_supplicant.conf --include=user-data
check "no login keys" none find $L/root $L/home $L/etc/ssh -name 'authorized_keys*'
check "no SSH host keys (made at first start)" none find $L/etc/ssh -name 'ssh_host_*'
check "no user has a password" none awk -F: '$2 !~ /^[!*]/' $L/etc/shadow
check "no machine id (made at first start)" grep -q '^uninitialized$' $L/etc/machine-id
check "no certificate or claim (made at first start)" none find $L/var/lib/private $L/var/lib/bird-remote -name '*.pem' -o -name owner
check "no logs or history" none find $L/root $L/home $L/var/log -type f \( -name '.*_history' -o -path '*/var/log/*' \)
check "no login set up on the boot partition" none grep -vhE '^[[:space:]]*(#|$)' $FW/user-data
check "Wi-Fi radio on, country set" bash -c "grep -q '^WirelessEnabled=true' $L/var/lib/NetworkManager/NetworkManager.state && grep -q ieee80211_regdom= $FW/cmdline.txt"

mount -t overlay overlay -o lowerdir=$L,upperdir=/ov/bu,workdir=/ov/bw $R; cp -r $FW/. $R/boot/firmware/
cat > $R/root/ask.py <<'PY'
import json, socket, ssl, struct
def ask(**what):
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE
    s = c.wrap_socket(socket.create_connection(('127.0.0.1', 47811), 10)); s.sendall(json.dumps(what).encode() + b'\n')
    f = s.makefile('rb'); n = struct.unpack('>BI', f.read(5))[1]; return json.loads(f.read(n))
a = ask(op='who'); print(a); assert a['claimed'] is False and a['name'] == 'bird-remote'
k = 'ab' * 32
assert ask(op='claim', key=k)['claimed'] and ask(op='claim', key='cd' * 32)['error'] == 'taken'
a = ask(op='listen', key=k); print(a); assert 'load' in a
PY
check "it starts by itself" test -L $L/etc/systemd/system/multi-user.target.wants/bird-remote.service
if [ $BOARD = zerow ]; then
  check "it has the Zero W's kernel and Wi-Fi firmware" bash -c "test -s $FW/kernel.img && test -s $FW/bcm2708-rpi-zero-w.dtb && ls $L/usr/lib/firmware/brcm/brcmfmac43430-sdio*"
  mount --bind /dev $R/dev; mount -t proc proc $R/proc; echo bird-remote > $R/etc/hostname
  mkdir -p $R/tmp/state
  # As the Zero W's own processor (ARMv6), which newer 32-bit programs won't run on.
  check "the mic can be claimed once, and answers its owner" timeout 300 env QEMU_CPU=arm1176 unshare --uts --net --pid --fork --kill-child bash -c "
    hostname bird-remote; ip link set lo up
    STATE_DIRECTORY=/tmp/state chroot $R /usr/bin/python3 /usr/local/share/bird-remote/bird-remote.py > $O/program.txt 2>&1 &
    for _ in \$(seq 60); do sleep 2; ss -Hltn 'sport = :47811' | grep -q . && break; done
    chroot $R /usr/bin/python3 /root/ask.py >> $O/program.txt 2>&1"
  check "arecord and avahi are there" chroot $R bash -c 'arecord --version && test -x /usr/sbin/avahi-daemon'
  check "daily system updates are on" chroot $R bash -c '[ "$(apt-config dump | grep -c "^Unattended-Upgrade::Origins-Pattern:: ")" = 4 ]'
  check "SSH is off" test ! -e $L/etc/systemd/system/multi-user.target.wants/ssh.service
  umount -R $R; umount -R $L
  echo TEST_DONE
  exit 0
fi

systemd-run --unit=bird-test systemd-nspawn -q -b -D $R -M birdtest --private-network --capability=all --system-call-filter='@keyring bpf' --console=pipe
run() { systemd-run -q -M birdtest --collect --pipe --wait /bin/bash -c "$1"; }
for _ in $(seq 60); do sleep 2; run 'systemctl is-active bird-remote' >/dev/null 2>&1 && break; done
sleep 5
check "the mic can be claimed once, and answers its owner" run 'python3 /root/ask.py'
check "it runs as no real user" run '[ "$(ps -o user= -C python3 | head -1)" != root ]'
check "it keeps its keys to itself" run '[ "$(stat -Lc %a /var/lib/private/bird-remote)" = 700 ]'
check "it is announced on the network" run 'systemctl is-active avahi-daemon && journalctl -b -u avahi-daemon | grep -q "bird-remote.service) successfully established"'
check "daily system updates are on" run 'systemctl is-enabled apt-daily-upgrade.timer && [ "$(apt-config dump | grep -c "^Unattended-Upgrade::Origins-Pattern:: ")" = 4 ]'
check "logs stay in memory" run '[ ! -d /var/log/journal ] || [ -z "$(find /var/log/journal -type f)" ]'
check "first-boot setup finished" run 'cloud-init status --wait | grep -q done'
check "SSH is off" run '! systemctl is-active ssh.service && ! systemctl is-active ssh.socket && [ -z "$(ss -Hltn "sport = :22")" ]'
run 'systemctl --failed --no-legend --plain --no-pager' 2>/dev/null | awk '{print $1}' \
  | grep -vE '^(rpi-eeprom-update|systemd-firstboot|systemd-growfs-root|systemd-remount-fs)\.service$' > "$O/failed.txt"
check "no other service failed" [ ! -s "$O/failed.txt" ]
cat "$O/failed.txt"
run 'free -m; systemd-cgtop -b -n1 --order=memory | head -20; systemctl status bird-remote --no-pager -l; python3 /root/ask.py' 2>&1
run 'journalctl -b --no-pager -o short-monotonic' > "$O/journal.txt" 2>&1
machinectl terminate birdtest; sleep 3
umount -R $R; umount -R $L
echo TEST_DONE
