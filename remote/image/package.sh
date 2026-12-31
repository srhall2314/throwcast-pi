#!/bin/bash
# Makes a built image ready to download: compressed, with its SHA-256 and the small file Raspberry Pi Imager opens.
#   ./package.sh <bird-remote-VERSION.img> <web address of the folder it will be served from>
set -euo pipefail
IMG=${1:?usage: package.sh <image> <web address>} BASE=${2:?usage: package.sh <image> <web address>}
case $BASE in https://*|file://*) ;; *) echo "the address must start with https:// (or file://, to try it)" >&2; exit 2 ;; esac
cd "$(dirname "$IMG")"; IMG=$(basename "$IMG")
[ -f "$IMG.xz" ] || xz -T0 -6 -k "$IMG"
python3 - "$IMG" "${BASE%/}" > bird-remote.rpi-imager-manifest <<'PY'
import datetime, hashlib, json, os, re, sys
image, base = sys.argv[1:]
def digest(p):
    with open(p, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()
# Imager's own tags for them (its list of boards)
tag, board = ('pi1-32bit', 'Raspberry Pi Zero W') if 'zerow' in image else ('pi3-64bit', 'Raspberry Pi Zero 2 W')
print(json.dumps({
    'imager': {'devices': [{'name': board, 'tags': [tag], 'description': 'The outdoor mic', 'matching_type': 'exclusive', 'capabilities': []}]},
    'os_list': [{
        'name': 'Bird remote',
        'description': 'An outdoor mic for the bird listener. Version ' + re.search(r'-(\d[0-9.]*\d)[.-]', image).group(1),
        'icon': 'https://trykyle.com/icon.png', 'website': 'https://trykyle.com/screens',
        'url': f'{base}/{image}.xz',
        'extract_size': os.path.getsize(image), 'extract_sha256': digest(image),
        'image_download_size': os.path.getsize(image + '.xz'), 'image_download_sha256': digest(image + '.xz'),
        'release_date': datetime.date.today().isoformat(),
        'init_format': 'cloudinit-rpi',   # so Imager can put in Wi-Fi, its country and a name
        'devices': [tag]}]}, indent=2))
PY
sha256sum "$IMG.xz" 2>/dev/null > "$IMG.xz.sha256" || shasum -a 256 "$IMG.xz" > "$IMG.xz.sha256"
