# Birds

A mic on the Pi, or a remote one on the home network, and the screen shows each bird it hears: name, how sure, how often today. No AI and no internet in between.

1. Copy this folder to `/opt/device-modules/birds` (owned by root) and run `sudo device-module reload`. The first time, the Pi fetches the model runtime (onnxruntime's official wheel; Debian's crashes on a Pi 4) and the models named in `module.json` (about 113 MB), each checked against its SHA-256.
2. Tell your AI roughly where the mic is. It calls `birds.place` with a latitude and longitude, kept to 0.1°. Only birds likely there this week are considered. On Pi 0.25 or later the Pi's other modules can read the place too, as `tc.birds/place`: `{"lat": 44.5, "lon": -110.8}`. An AI can change it there or delete it, and birds follows.
3. Ask your AI for `birds.status`.

How long a bird shows, how soon the same one shows again and how sure it has to be are on the screen's Settings page (Pi 0.23) and in `birds.settings`. All the settings are in `/var/lib/device-modules/birds/config.json` (names and defaults: `birds.py`, `DEFAULTS`); restart with `sudo systemctl restart device-module@birds`. The heard birds are kept there too, a file a day. Sound is never saved. The module has no network.

The mic is the Pi's (Pi 0.26 or later): one plugged into it, or a remote one, a Pi Zero with a USB mic ([`../../remote`](../../remote)). Choose it on the Pi's Settings page, on your account page, or through your AI (`sense.mic`).

`clock/` is a screen app, "Bird clock": the last 24 hours as a dial with sunrise, sunset and when birds were heard. It rolls: ahead of the hand is yesterday, until the hand passes it. It reads the module's rows from the board you chose for them (sources `bird_log` and `bird_pictures`, board read keys). Put your latitude and longitude in its `config.json` before you push it; without them it leaves out sunrise and sunset.

`day/` is a test slide for a wider screen: the same 24 hours as a timeline, midnight to midnight, each bird at the time it was heard most.

`tryfile.py` runs a recording through the same steps on any computer. Tests: `python3 -m unittest discover -s modules/birds/test`.

## The drawings

The 15 in `pictures/` are from John James Audubon's *The Birds of America* (1827 to 1838), which is in the public domain. The images are courtesy National Gallery of Art, Washington, which [releases them under CC0](https://www.nga.gov/open-access-images.html): free to use, change and share, commercially too. They don't come from the National Audubon Society, and neither it nor the Gallery endorses this module. [`PICTURES.md`](PICTURES.md) tells your AI how to add more.

## The models

[BirdNET 3.0](https://zenodo.org/records/24162518) and its [geo model 4.0](https://github.com/birdnet-team/geomodel), by the BirdNET team (Cornell Lab of Ornithology and Chemnitz University of Technology), under Apache 2.0. They aren't part of this repo. The BirdNET team doesn't endorse this module. Their use policy asks to respect local recording and privacy rules.
