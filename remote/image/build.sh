#!/bin/bash
# Builds the bird remote's card image on 64-bit Arm Linux (GitHub's Arm runners do), as root, on a machine you can throw
# away:
#   sudo ./build.sh --out DIR [--board zero2w|zerow] [--test-ssh-key KEY.pub]
# zero2w (64-bit) is the one for a Zero 2 W, 3, 4 or 5. zerow (32-bit) is for the older Zero W, which can't start the
# other; it's installed under emulation (qemu-user-static), and its start isn't tested, only its program.
# With a key it also makes *-TEST-LOGIN.img, which lets that key log in as root. For our own tests; never give it away.
# It installs remote/ as committed, starts a copy with no network, and writes no image if a check fails.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
OUT= KEY= BOARD=zero2w
while [ $# -gt 0 ]; do case $1 in
  --out) OUT=${2:?}; shift 2 ;;
  --board) BOARD=${2:?}; shift 2 ;;
  --test-ssh-key) KEY=$(realpath "${2:?}"); shift 2 ;;
  *) sed -n '2,9s/^# \{0,1\}//p' "$0" >&2; exit 2 ;;
esac; done
die() { echo "build: $*" >&2; exit 1; }
say() { echo "$(date +%H:%M:%S) $*"; }
[ -n "$OUT" ] || die "say where with --out"
. "$HERE/../../pi/image/os.sh"   # Raspberry Pi OS, the same as the Kyle Pi image's
case $BOARD in
  zero2w) NAME=bird-remote ;;
  zerow) NAME=bird-remote-zerow; . "$HERE/os-32bit.sh"; [ -e /proc/sys/fs/binfmt_misc/qemu-arm ] || die "needs 32-bit Arm emulation (apt install qemu-user-static)" ;;
  *) die "--board is zero2w or zerow" ;;
esac
[ "$(uname -sm)" = "Linux aarch64" ] || die "needs 64-bit Arm Linux"
[ "$(id -u)" = 0 ] || die "run it with sudo"
for t in xz sfdisk partprobe resize2fs losetup systemd-nspawn curl git; do command -v $t >/dev/null || die "$t is missing"; done
if [ -n "$KEY" ]; then
  [ "$(grep -c . "$KEY")" = 1 ] && grep -qE '^(ssh-(ed25519|rsa)|ecdsa-sha2-[a-z0-9]+) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$' "$KEY" \
    || die "$KEY isn't a single SSH public key"
fi
REPO=$(git -c safe.directory='*' -C "$HERE" rev-parse --show-toplevel)
g() { git -c safe.directory='*' -C "$REPO" "$@"; }
[ -z "$(g status --porcelain -- remote pi/mic_cards.py)" ] || die "uncommitted changes; commit them first"
V=$(sed -n "s/^VERSION = '\(.*\)'$/\1/p" "$HERE/../bird-remote.py") COMMIT=$(g rev-parse --short HEAD)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd); IMG=$OUT/$NAME-$V.img
[ ! -e "$IMG" ] || die "$IMG is already there; move it away first"

W=$(mktemp -d "$OUT/build.XXXXXX") LOOP= R=/mnt/bird
drop() { umount -R $R 2>/dev/null || true; [ -z "$LOOP" ] || losetup -d "$LOOP" 2>/dev/null || true; LOOP=; }
trap 'machinectl terminate birdtest 2>/dev/null || true; umount -R /mnt/birdrun 2>/dev/null || true; umount -R /mnt/birdlo 2>/dev/null || true; drop; rm -rf "${W:?}"' EXIT

say "Bird remote $V ($COMMIT) into $OS_NAME"
if [ -f "${OS_CACHE:-/none}/${OS_URL##*/}" ]; then cp "$OS_CACHE/${OS_URL##*/}" "$W/os.img.xz"; else curl -fsSL --retry 3 -o "$W/os.img.xz" "$OS_URL"; fi
echo "$OS_SHA  $W/os.img.xz" | sha256sum -c --status - || die "$OS_NAME doesn't match its SHA-256"
xz -dc "$W/os.img.xz" > "$W/bird.img"; rm "$W/os.img.xz"; truncate -s +1G "$W/bird.img"
g archive -o "$W/remote.tar" HEAD remote pi/mic_cards.py

say "Installing (log: $OUT/install.log)"
LOOP=$(losetup -fP --show "$W/bird.img")
bash "$HERE/install-in-image.sh" "$LOOP" "$W/remote.tar" $R > "$OUT/install.log" 2>&1 || { tail -40 "$OUT/install.log" >&2; die "the install failed"; }
N=$(sed -n 's/^IMAGE_BYTES=\([0-9]*\)$/\1/p' "$OUT/install.log"); [ -n "$N" ] || die "no image size in $OUT/install.log"
drop; truncate -s "$N" "$W/bird.img"

say "Checking a copy"
LOOP=$(losetup -rfP --show "$W/bird.img")   # read only: the test can't change what ships
bash "$HERE/boot-test.sh" "$LOOP" "$OUT" $BOARD > "$OUT/test.log" 2>&1 || true
grep '^CHECK ' "$OUT/test.log" || true
grep -q '^TEST_DONE$' "$OUT/test.log" && ! grep -q '^CHECK FAIL' "$OUT/test.log" || { tail -60 "$OUT/test.log" >&2; die "a check failed; no image was written"; }
drop

if [ -n "$KEY" ]; then
  cp --sparse=always "$W/bird.img" "$W/test.img"
  LOOP=$(losetup -fP --show "$W/test.img"); mkdir -p $R; mount "${LOOP}p2" $R
  install -d -m 700 $R/root/.ssh; install -m 600 "$KEY" $R/root/.ssh/authorized_keys
  rm $R/etc/systemd/system-preset/00-bird-remote.preset; chroot $R systemctl enable ssh.service
  drop; mv "$W/test.img" "$OUT/$NAME-$V-TEST-LOGIN.img"
fi
mv "$W/bird.img" "$IMG"
printf 'Bird remote %s, commit %s\n%s\nBuilt %s, tested\n' "$V" "$COMMIT" "$OS_NAME" "$(date -u +%FT%TZ)" > "$IMG.txt"
say "Done: $IMG ($(stat -c %s "$IMG") bytes)"
