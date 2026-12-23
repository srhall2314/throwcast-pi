#!/bin/bash
# Sets up a fresh Raspberry Pi as a screen, from a computer with this repo. Usage: ./setup.sh pi@<host>
# Copies this folder's client to the Pi and runs install.sh there, as kyle-update does for each update.
# On the Pi itself, with this repo cloned there, run `sudo ./install.sh` in this folder instead.
set -euo pipefail
HOST=${1:?usage: ./setup.sh pi@<host>}
cd "$(dirname "$0")"
# The files a release ships, from release.sh, so the two never drift apart.
FILES=$(sed -n 's/^FILES="\(.*\)"$/\1/p' release.sh)
[ -n "$FILES" ] || { echo "No FILES line in release.sh" >&2; exit 1; }
for f in $FILES; do [ -e "$f" ] || { echo "Missing $f" >&2; exit 1; }; done
ssh "$HOST" 'rm -rf /tmp/kyle-pi && mkdir /tmp/kyle-pi'
scp $FILES "$HOST:/tmp/kyle-pi/"
ssh "$HOST" 'sudo /tmp/kyle-pi/install.sh && echo "Set up. Reboot to start: sudo reboot"'
