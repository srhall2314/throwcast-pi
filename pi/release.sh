#!/bin/bash
# Builds and signs a Pi client release, for Pis to fetch with kyle-update. Run on the Mac.
# Usage: ./release.sh [out-dir]  (default: AiBBS's public/screen/clients, served at /screen/clients/)
# Bump VERSION first. Then commit and deploy AiBBS: Pis pick it up within about 6 hours,
# or at once with the client.update action.
#
# The signing key is ~/.ssh/kyle-pi-release (KYLE_PI_RELEASE_KEY overrides it).
# Its public half is allowed_signers here, installed on
# every Pi. Keep the key: a Pi only installs releases it signed.
set -euo pipefail
cd "$(dirname "$0")"
KEY=${KYLE_PI_RELEASE_KEY:-$HOME/.ssh/kyle-pi-release}
OUT=${1:-../../AiBBS/public/screen/clients}
V=$(cat VERSION)
FILES="VERSION install.sh allowed_signers module_signers kyle-kiosk kyle-pi-helper.py kyle-pi-root.py kyle-pi-feeds.py device-module device_module.py device_buffer.py module_host.py kyle_ipc.py kyle-blank-cursors.py wifi.html kyle-pi-helper.service kyle-pi-root.service device-module@.service kyle-screen.conf kyle-screen.service kyle-update kyle-update.service kyle-update.timer feeds-requirements.txt"

[ -f "$KEY" ] || { echo "No signing key at $KEY" >&2; exit 1; }
# The key must be the one Pis trust, or every Pi refuses the release.
[ "$(awk '{print $3, $4}' allowed_signers)" = "$(ssh-keygen -y -f "$KEY" | awk '{print $1, $2}')" ] \
  || { echo "$KEY isn't the key in allowed_signers" >&2; exit 1; }
if [ -f "$OUT/pi.json" ] && grep -q "\"version\": \"$V\"" "$OUT/pi.json"; then
  echo "$V is already released: bump VERSION" >&2; exit 1
fi

mkdir -p "$OUT"
T="pi-$V.tar.gz"
rm -f "$OUT"/pi-*.tar.gz "$OUT"/pi-*.tar.gz.sig
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -czf "$OUT/$T" $FILES
ssh-keygen -Y sign -q -f "$KEY" -n kyle-pi-update "$OUT/$T"
ssh-keygen -Y verify -f allowed_signers -I kyle-pi-release -n kyle-pi-update -s "$OUT/$T.sig" < "$OUT/$T"
printf '{ "version": "%s", "tarball": "%s" }\n' "$V" "$T" > "$OUT/pi.json"
echo "Released Pi client $V to $OUT. Commit and deploy AiBBS to ship it."
