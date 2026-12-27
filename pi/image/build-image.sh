#!/bin/bash
# Builds a card image: Raspberry Pi OS Lite with Kyle's Pi client already in it. Run on a Mac with Apple silicon.
#   ./build-image.sh [--out DIR]                     the customer image, boot-tested, with its SHA-256
#       [--test-ssh-key KEY.pub [--test-hostname N]] also a second image, *-TEST-LOGIN.img, that lets KEY log in as
#                                                    pi. For our own tests; never give it to a customer.
#       [--no-boot-test]
# It installs the pi/ folder this script is in, as committed (it stops if pi/ has uncommitted changes).
# Everything runs in a throwaway Linux VM. It writes only to DIR and to its cache, and never to a card. See README.md.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(git -C "$HERE" rev-parse --show-toplevel)

. "$HERE/os.sh"   # Raspberry Pi OS, pinned
# The VM, pinned too: change the name and the SHA-256 together.
VM_NAME=debian-13-genericcloud-arm64-20261217-2695
VM_URL=https://cloud.debian.org/images/cloud/trixie/20261217-2695/$VM_NAME.tar.xz
VM_SHA=72e8e0f339cedc4f154e72e2caa16a8b5cd794cb06fcaeadd20ef9d9ff2ea0f2
CACHE=${KYLE_IMAGE_CACHE:-$HOME/Library/Caches/kyle-pi-image}

OUT=$HERE/out KEY= HOST=kyle-test TEST=1
while [ $# -gt 0 ]; do case $1 in
  --out) OUT=${2:?}; shift 2 ;;
  --test-ssh-key) KEY=${2:?}; shift 2 ;;
  --test-hostname) HOST=${2:?}; shift 2 ;;
  --no-boot-test) TEST=; shift ;;
  *) sed -n '2,8s/^# \{0,1\}//p' "$0" >&2; exit 2 ;;
esac; done
die() { echo "build-image: $*" >&2; exit 1; }
say() { echo "$(date +%H:%M:%S) $*"; }
[ "$(uname -sm)" = "Darwin arm64" ] || die "needs a Mac with Apple silicon"
for t in xz hdiutil xcrun shasum; do command -v $t >/dev/null || die "$t is missing"; done
[[ $HOST =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "not a host name: $HOST"
if [ -n "$KEY" ]; then  # one public key, never a private one
  [ "$(grep -c . "$KEY")" = 1 ] && grep -qE '^(ssh-(ed25519|rsa)|ecdsa-sha2-[a-z0-9]+) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$' "$KEY" \
    || die "$KEY isn't a single SSH public key"
fi
[ -z "$(git -C "$REPO" status --porcelain -- pi)" ] || die "pi/ has uncommitted changes; commit them first"
V=$(git -C "$REPO" show HEAD:pi/VERSION); COMMIT=$(git -C "$REPO" rev-parse --short HEAD)
mkdir -p "$OUT" "$CACHE"; OUT=$(cd "$OUT" && pwd)
IMG=$OUT/kyle-pi-$V.img TIMG=$OUT/kyle-pi-$V-TEST-LOGIN.img
for f in "$IMG" ${KEY:+"$TIMG"}; do [ ! -e "$f" ] || die "$f is already there; move it away first"; done

W=$(mktemp -d "${TMPDIR:-/tmp}/kyle-image.XXXXXX"); MNT=
cleanup() { [ -z "$MNT" ] || hdiutil detach -quiet "$MNT" || true; rm -rf "${W:?}"; }
trap cleanup EXIT
trap 'exit 1' INT TERM

fetch() {  # fetch <url> <sha256>: into the cache, checked every time
  local f=$CACHE/${1##*/}
  [ -f "$f" ] || { say "Downloading ${1##*/}"; curl -fsSL --retry 3 -o "$f.part" "$1"; mv "$f.part" "$f"; }
  echo "$2  $f" | shasum -a 256 -c --status - || { mv "$f" "$f.bad"; die "${1##*/} doesn't match its SHA-256 (kept as $f.bad)"; }
}
iso() {  # iso <name> <command>: a cloud-init disk for the VM, from $W/<name>; the command runs once, as root
  printf 'instance-id: %s\nlocal-hostname: builder\n' "$1-$$" > "$W/$1/meta-data"
  # $DISK is the image: the disk that isn't the VM's own, the ISO or the 64 MB results disk.
  cat > "$W/$1/job.sh" <<JOB
export DEBIAN_FRONTEND=noninteractive
SELF=\$(lsblk -no PKNAME "\$(findmnt -no SOURCE /)")
DISK=/dev/\$(lsblk -bdnro NAME,SIZE,TYPE | awk -v me="\$SELF" '\$3=="disk" && \$1!=me && \$2>1e9 {print \$1}')
RESULTS=/dev/\$(lsblk -bdnro NAME,SIZE | awk '\$2==67108864 {print \$1}')
apt-get update && apt-get install -y fdisk e2fsprogs parted systemd-container || exit 1
$2
JOB
  cat > "$W/$1/user-data" <<'UD'
#cloud-config
runcmd:
  - [ bash, -c, "systemctl stop serial-getty@hvc0; mkdir -p /seed; mount -o ro /dev/disk/by-label/cidata /seed; bash /seed/job.sh >/dev/hvc0 2>&1; echo VM_EXIT $? >/dev/hvc0; sync; poweroff" ]
UD
  hdiutil makehybrid -quiet -iso -joliet -default-volume-name cidata -o "$W/$1.iso" "$W/$1" 2>/dev/null
}
vm() {  # vm <name> <memory GB> <disk>...: runs one VM from a fresh copy of its disk; its output is $OUT/<name>.log
  local n=$1 mem=$2; shift 2
  cp -c "$W/vm.raw" "$W/$n.raw"
  "$W/runner" "$W/$n.log" "$mem" "$W/$n.raw" "$@" "$W/$n.iso"
  tr -d '\r' < "$W/$n.log" > "$OUT/$n.log"
}

say "Kyle Pi client $V ($COMMIT) into $OS_NAME"
fetch "$OS_URL" $OS_SHA; fetch "$VM_URL" $VM_SHA
xcrun swiftc -O -suppress-warnings -o "$W/runner" "$HERE/vm/runner.swift"
printf '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>com.apple.security.virtualization</key><true/></dict></plist>' > "$W/ent.plist"
codesign -s - --entitlements "$W/ent.plist" -f "$W/runner" 2>/dev/null
mkdir "$W/deb" "$W/install"
tar -xJf "$CACHE/$VM_NAME.tar.xz" -C "$W/deb"; mv "$W/deb/disk.raw" "$W/vm.raw"; truncate -s 8G "$W/vm.raw"
xz -dc "$CACHE/$OS_NAME.img.xz" > "$W/kyle.img"; truncate -s $IMAGE_ROOM "$W/kyle.img"

say "Installing Kyle (a few minutes; log: $OUT/install.log)"
git -C "$REPO" archive -o "$W/install/pi.tar" HEAD pi
cp "$HERE/vm/install-kyle.sh" "$W/install/"
iso install 'bash /seed/install-kyle.sh "$DISK" /seed/pi.tar'
vm install 8 "$W/kyle.img"
grep -q '^BUILD_OK$' "$OUT/install.log" || die "the install failed; see $OUT/install.log"
N=$(sed -n 's/^IMAGE_BYTES=\([0-9]*\)$/\1/p' "$OUT/install.log"); [ -n "$N" ] || die "no image size in $OUT/install.log"
truncate -s "$N" "$W/kyle.img"

if [ -n "$KEY" ]; then  # a copy with a login; the customer image isn't touched
  cp -c "$W/kyle.img" "$W/test-login.img"; mkdir "$W/fw"
  hdiutil attach -quiet -nobrowse -mountpoint "$W/fw" "$W/test-login.img" 2>/dev/null || true
  [ -f "$W/fw/cmdline.txt" ] || die "the test image's boot partition didn't mount"
  MNT=$W/fw; ID=kyle-test-$(date +%s)
  cat > "$MNT/user-data" <<UD
#cloud-config
# A TEST image: it lets one SSH key log in as pi. Never for a customer.
hostname: "$HOST"
manage_etc_hosts: true
user:
  name: "pi"
  shell: /bin/bash
  lock_passwd: true
  ssh_authorized_keys:
    - "$(cat "$KEY")"
  sudo: ALL=(ALL) NOPASSWD:ALL
ssh_pwauth: false
runcmd:
  - [ systemctl, enable, --now, ssh ]
UD
  printf 'instance-id: %s\n' "$ID" > "$MNT/meta-data"
  C=$(cat "$MNT/cmdline.txt"); printf '%s ds=nocloud;i=%s\n' "$C" "$ID" > "$MNT/cmdline.txt"
  hdiutil detach -quiet "$MNT"; MNT=
fi

boot_test() {  # boot_test <name> <image> <kind>
  mkdir "$W/$1"; cp "$HERE/vm/boot-test.sh" "$W/$1/"; truncate -s 64M "$W/$1.results"; cp -c "$2" "$W/$1-copy.img"
  iso "$1" "bash /seed/boot-test.sh \"\$DISK\" $3 $V /root/results; tar -cf \"\$RESULTS\" -C /root results"
  vm "$1" 6 "$W/$1-copy.img" "$W/$1.results"
  mkdir -p "$OUT/$1"; tar -xf "$W/$1.results" -C "$OUT/$1" --strip-components 1
}
passed() {  # passed <name>: every check ran, and none failed
  echo "== $1"; grep -E '^CHECK |Kyle unreachable' "$OUT/$1.log" || true
  grep -q '^TEST_DONE$' "$OUT/$1.log" && ! grep -q '^CHECK FAIL' "$OUT/$1.log"
}
if [ -n "$TEST" ]; then
  say "Boot-testing with no network"
  boot_test test-customer "$W/kyle.img" customer & A=$!
  B=; [ -z "$KEY" ] || { boot_test test-login "$W/test-login.img" test-login & B=$!; }
  bad=; wait $A || bad=1; [ -z "$B" ] || wait $B || bad=1
  passed test-customer || bad=1; [ -z "$B" ] || passed test-login || bad=1
  [ -z "$bad" ] || die "a boot test failed; no image was written. See $OUT"
fi

finish() {  # finish <built image> <final name>
  mv "$1" "$2"; (cd "$OUT"; shasum -a 256 "${2##*/}" | tee "${2##*/}.sha256")
}
finish "$W/kyle.img" "$IMG"
[ -z "$KEY" ] || finish "$W/test-login.img" "$TIMG"
printf 'Kyle Pi client %s, commit %s\n%s\nBuilt %s%s\n' "$V" "$COMMIT" "$OS_NAME" "$(date -u +%FT%TZ)" "${TEST:+, boot-tested}" > "$IMG.txt"
say "Done: $IMG ($(stat -f %z "$IMG") bytes)"
