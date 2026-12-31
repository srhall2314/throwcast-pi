#!/bin/bash
# build.sh on a Mac with Apple silicon, in a throwaway Linux VM (the one ../../pi/image/build-image.sh uses):
#   ./build-on-mac.sh DIR [build.sh's options but --out]
# The images, logs and checks end up in DIR. It never writes to a card.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(git -C "$HERE" rev-parse --show-toplevel)
OUT=${1:?usage: build-on-mac.sh DIR [options]}; shift; ARGS=() KEY=
while [ $# -gt 0 ]; do case $1 in
  --test-ssh-key) KEY=${2:?}; ARGS+=(--test-ssh-key /root/key.pub); shift 2 ;;
  --board) [[ $2 =~ ^zero2?w$ ]]; ARGS+=(--board "$2"); shift 2 ;;
  *) echo "what is $1?" >&2; exit 2 ;;
esac; done
[ "$(uname -sm)" = "Darwin arm64" ] || { echo "needs a Mac with Apple silicon" >&2; exit 1; }
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
CACHE=${KYLE_IMAGE_CACHE:-$HOME/Library/Caches/kyle-pi-image}; mkdir -p "$CACHE"
eval "$(grep -E '^VM_(NAME|URL|SHA)=' "$REPO/pi/image/build-image.sh")"
W=$(mktemp -d "${TMPDIR:-/tmp}/bird-remote.XXXXXX"); trap 'rm -rf "${W:?}"' EXIT
F=$CACHE/$VM_NAME.tar.xz
[ -f "$F" ] || { curl -fsSL --retry 3 -o "$F.part" "$VM_URL"; mv "$F.part" "$F"; }
echo "$VM_SHA  $F" | shasum -a 256 -c --status - || { echo "$F doesn't match its SHA-256" >&2; exit 1; }

xcrun swiftc -O -suppress-warnings -o "$W/runner" "$REPO/pi/image/vm/runner.swift"
printf '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>com.apple.security.virtualization</key><true/></dict></plist>' > "$W/ent.plist"
codesign -s - --entitlements "$W/ent.plist" -f "$W/runner" 2>/dev/null
mkdir "$W/deb" "$W/seed"; tar -xJf "$F" -C "$W/deb"; mv "$W/deb/disk.raw" "$W/vm.raw"; truncate -s 24G "$W/vm.raw"
truncate -s 12G "$W/results.raw"

git -C "$REPO" bundle create -q "$W/seed/repo.bundle" HEAD
[ -z "$KEY" ] || cp "$KEY" "$W/seed/key.pub"
printf 'instance-id: bird-%s\nlocal-hostname: builder\n' $$ > "$W/seed/meta-data"
cat > "$W/seed/job.sh" <<JOB
set -ex
export DEBIAN_FRONTEND=noninteractive
RESULTS=/dev/\$(lsblk -bdnro NAME,SIZE | awk '\$2==12884901888 {print \$1}')
apt-get update; apt-get install -y fdisk e2fsprogs parted systemd-container xz-utils curl git qemu-user-static iproute2 procps file
# Debian doesn't register the 32-bit Arm emulator on 64-bit Arm, as some of those can run it themselves. Apple silicon can't.
printf '%s\n' ':qemu-arm:M::\x7fELF\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x28\x00:\xff\xff\xff\xff\xff\xff\xff\x00\xff\xff\xff\xff\xff\xff\xff\xff\xfe\xff\xff\xff:/usr/bin/qemu-arm:OCPF' > /etc/binfmt.d/qemu-arm.conf
systemctl restart systemd-binfmt; cat /proc/sys/fs/binfmt_misc/qemu-arm; file -L /usr/bin/qemu-arm
[ ! -f /seed/key.pub ] || cp /seed/key.pub /root/key.pub
git clone -q /seed/repo.bundle /root/repo
/root/repo/remote/image/build.sh --out /root/out ${ARGS[@]+"${ARGS[*]}"} && echo BUILD_OK || true
rm -rf /root/out/build.*; tar -cSf "\$RESULTS" -C /root/out .
JOB
cat > "$W/seed/user-data" <<'UD'
#cloud-config
runcmd:
  - [ bash, -c, "systemctl stop serial-getty@hvc0; mkdir -p /seed; mount -o ro /dev/disk/by-label/cidata /seed; bash /seed/job.sh >/dev/hvc0 2>&1; echo VM_EXIT $? >/dev/hvc0; sync; poweroff" ]
UD
hdiutil makehybrid -quiet -iso -joliet -default-volume-name cidata -o "$W/seed.iso" "$W/seed" 2>/dev/null
"$W/runner" "$OUT/vm.log" 6 "$W/vm.raw" "$W/results.raw" "$W/seed.iso"
tar -xf "$W/results.raw" -C "$OUT" || true
grep -a '^CHECK ' "$OUT/vm.log" | tr -d '\r' || true
grep -aq '^BUILD_OK' "$OUT/vm.log" || { echo "The build failed; see $OUT/vm.log" >&2; exit 1; }
ls -l "$OUT"
