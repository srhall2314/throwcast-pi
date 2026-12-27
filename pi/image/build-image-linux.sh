#!/bin/bash
# Builds the customer card image on 64-bit Arm Linux (GitHub's Arm runners, or a Pi 5 with room), as root:
#   sudo ./build-image-linux.sh [--out DIR] [--no-boot-test]
# The same install and the same checks as build-image.sh (the Mac's), without its VM: the image is a loop device here.
# So use a machine you can throw away. It installs pi/ as committed. See README.md.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/os.sh"
OUT=$HERE/out TEST=1
while [ $# -gt 0 ]; do case $1 in
  --out) OUT=${2:?}; shift 2 ;;
  --no-boot-test) TEST=; shift ;;
  *) sed -n '2,5s/^# \{0,1\}//p' "$0" >&2; exit 2 ;;
esac; done
die() { echo "build-image: $*" >&2; exit 1; }
say() { echo "$(date +%H:%M:%S) $*"; }
[ "$(uname -sm)" = "Linux aarch64" ] || die "needs 64-bit Arm Linux"
[ "$(id -u)" = 0 ] || die "run it with sudo"
for t in xz sfdisk partprobe resize2fs losetup systemd-nspawn curl git; do
  command -v $t >/dev/null || die "$t is missing (apt install xz-utils fdisk parted e2fsprogs systemd-container curl git)"
done
g() { git -c safe.directory='*' -C "$HERE" "$@"; }
REPO=$(g rev-parse --show-toplevel)
[ -z "$(git -c safe.directory='*' -C "$REPO" status --porcelain -- pi)" ] || die "pi/ has uncommitted changes; commit them first"
V=$(g show HEAD:pi/VERSION) COMMIT=$(g rev-parse --short HEAD)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd); IMG=$OUT/kyle-pi-$V.img
[ ! -e "$IMG" ] || die "$IMG is already there; move it away first"

W=$(mktemp -d "$OUT/build.XXXXXX") LOOP= USERNS=/proc/sys/kernel/apparmor_restrict_unprivileged_userns NS_WAS=
cleanup() {
  [ -z "$NS_WAS" ] || echo "$NS_WAS" > $USERNS
  machinectl terminate pi 2>/dev/null || true
  for m in /mnt/pi /mnt/run /mnt/fw /mnt/lo; do umount -R $m 2>/dev/null || true; done
  [ -z "$LOOP" ] || losetup -d "$LOOP" 2>/dev/null || true
  rm -rf "${W:?}"
}
trap cleanup EXIT

say "Kyle Pi client $V ($COMMIT) into $OS_NAME"
curl -fsSL --retry 3 -o "$W/os.img.xz" "$OS_URL"
echo "$OS_SHA  $W/os.img.xz" | sha256sum -c --status - || die "$OS_NAME doesn't match its SHA-256"
xz -dc "$W/os.img.xz" > "$W/kyle.img"; rm "$W/os.img.xz"; truncate -s $IMAGE_ROOM "$W/kyle.img"
git -c safe.directory='*' -C "$REPO" archive -o "$W/pi.tar" HEAD pi

say "Installing Kyle (log: $OUT/install.log)"
LOOP=$(losetup -fP --show "$W/kyle.img")
bash "$HERE/vm/install-kyle.sh" "$LOOP" "$W/pi.tar" > "$OUT/install.log" 2>&1 || { tail -40 "$OUT/install.log" >&2; die "the install failed"; }
grep -q '^BUILD_OK$' "$OUT/install.log" || die "the install didn't finish; see $OUT/install.log"
N=$(sed -n 's/^IMAGE_BYTES=\([0-9]*\)$/\1/p' "$OUT/install.log"); [ -n "$N" ] || die "no image size in $OUT/install.log"
losetup -d "$LOOP"; LOOP=
truncate -s "$N" "$W/kyle.img"

if [ -n "$TEST" ]; then
  say "Boot-testing with no network"
  LOOP=$(losetup -rfP --show "$W/kyle.img")   # read only: the test can't change what ships
  mkdir -p "$OUT/test-customer"
  # Ubuntu keeps programs without a profile of its own from making user namespaces, and Chromium's sandbox is made of
  # them. The Pi has no such rule, so this machine doesn't either while the copy runs.
  [ ! -e $USERNS ] || { NS_WAS=$(cat $USERNS); echo 0 > $USERNS; }
  bash "$HERE/vm/boot-test.sh" "$LOOP" customer "$V" "$OUT/test-customer" > "$OUT/test-customer.log" 2>&1 || true
  grep '^CHECK ' "$OUT/test-customer.log" || true
  grep -q '^TEST_DONE$' "$OUT/test-customer.log" && ! grep -q '^CHECK FAIL' "$OUT/test-customer.log" \
    || { tail -40 "$OUT/test-customer.log" >&2; grep -aE 'kyle-(screen|kiosk)|cage|chrom' "$OUT/test-customer/journal.txt" | cut -c1-240 | head -60 >&2; die "the boot test failed; no image was written"; }
fi

machinectl terminate pi 2>/dev/null || true; sleep 2
for m in /mnt/run /mnt/fw /mnt/lo; do umount -R $m 2>/dev/null || true; done
[ -z "$LOOP" ] || { losetup -d "$LOOP"; LOOP=; }
mv "$W/kyle.img" "$IMG"
printf 'Kyle Pi client %s, commit %s\n%s\nBuilt %s%s\n' "$V" "$COMMIT" "$OS_NAME" "$(date -u +%FT%TZ)" "${TEST:+, boot-tested}" > "$IMG.txt"
say "Done: $IMG ($(stat -c %s "$IMG") bytes)"
