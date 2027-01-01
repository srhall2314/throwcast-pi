#!/bin/bash
# Makes built images ready to download: each compressed, with its SHA-256, and one small file for Raspberry Pi Imager that
# offers them all. Imager shows each only for its own board.
#   ./package.sh <web address of the folder they will be served from> <bird-remote-VERSION.img> [<bird-remote-zerow-VERSION.img>]
# The images must be in one folder, where the results go too.
set -euo pipefail
USAGE='usage: package.sh <web address> <image>...'
BASE=${1:?$USAGE}; shift; [ $# -gt 0 ] || { echo "$USAGE" >&2; exit 2; }
case $BASE in https://*|file://*) ;; *) echo "the address must start with https:// (or file://, to try it)" >&2; exit 2 ;; esac
DIR=$(cd "$(dirname "$1")" && pwd) NAMES=()
for i in "$@"; do
  [ -f "$i" ] || { echo "no $i" >&2; exit 1; }
  [ "$(cd "$(dirname "$i")" && pwd)" = "$DIR" ] || { echo "the images must be in one folder" >&2; exit 2; }
  case $i in *TEST-LOGIN*) echo "$i lets us log in: never give it away" >&2; exit 2 ;; esac
  NAMES+=("$(basename "$i")")
done
cd "$DIR"
for i in "${NAMES[@]}"; do
  [ -f "$i.xz" ] || xz -T0 -6 -k "$i"
  sha256sum "$i.xz" 2>/dev/null > "$i.xz.sha256" || shasum -a 256 "$i.xz" > "$i.xz.sha256"
done
python3 - "${BASE%/}" "${NAMES[@]}" > bird-remote.rpi-imager-manifest.part <<'PY'
import datetime, hashlib, json, os, re, sys
base, images = sys.argv[1], sys.argv[2:]
# Imager's own tags for the boards (its list of boards), and what to say about each image.
ZERO2W = ('pi3-64bit', 'Raspberry Pi Zero 2 W', ' Not tried on a real Zero 2 W yet.')
ZEROW = ('pi1-32bit', 'Raspberry Pi Zero W', '')
def digest(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()
devices, systems = [], []
for image in images:
    tag, board, note = ZEROW if 'zerow' in image else ZERO2W
    version = re.search(r'-(\d[0-9.]*\d)[.-]', image).group(1)
    devices.append({'name': board, 'tags': [tag], 'description': 'The remote mic.' + note, 'matching_type': 'exclusive', 'capabilities': []})
    systems.append({
        'name': f'Bird remote ({board.removeprefix("Raspberry Pi ")})',
        'description': f'A remote mic for a Kyle Pi, for the bird listener, say. Version {version}.{note}',
        'icon': 'https://trykyle.com/icon.png', 'website': 'https://trykyle.com/screens',
        'url': f'{base}/{image}.xz',
        'extract_size': os.path.getsize(image), 'extract_sha256': digest(image),
        'image_download_size': os.path.getsize(image + '.xz'), 'image_download_sha256': digest(image + '.xz'),
        'release_date': datetime.date.today().isoformat(),
        'init_format': 'cloudinit-rpi',   # so Imager can put in Wi-Fi, its country and a name
        'devices': [tag]})
if len({d['tags'][0] for d in devices}) != len(devices):
    sys.exit('two images for the same board')
print(json.dumps({'imager': {'devices': devices}, 'os_list': systems}, indent=2))
PY
mv bird-remote.rpi-imager-manifest.part bird-remote.rpi-imager-manifest
