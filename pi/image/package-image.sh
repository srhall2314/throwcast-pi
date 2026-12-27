#!/bin/bash
# Makes a built image ready to download: compressed, with its SHA-256 and the small file Raspberry Pi Imager opens.
#   ./package-image.sh <kyle-pi-VERSION.img> <web address of the folder it will be served from>
# Writes beside the image: <image>.xz, <image>.xz.sha256 and kyle-pi.rpi-imager-manifest. The image itself stays.
set -euo pipefail
IMG=${1:?usage: package-image.sh <image> <web address>} BASE=${2:?usage: package-image.sh <image> <web address>}
case $BASE in https://*) ;; *) echo "the address must start with https://" >&2; exit 2 ;; esac
[ -f "$IMG" ] || { echo "no $IMG" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
xz -T0 -6 -c "$IMG" > "$IMG.xz"
python3 "$HERE/imager_manifest.py" "$IMG" "${BASE%/}" > "$(dirname "$IMG")/kyle-pi.rpi-imager-manifest"
(cd "$(dirname "$IMG")"; { sha256sum "$(basename "$IMG").xz" 2>/dev/null || shasum -a 256 "$(basename "$IMG").xz"; } | tee "$(basename "$IMG").xz.sha256")
