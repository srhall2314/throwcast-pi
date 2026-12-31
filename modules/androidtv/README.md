# Android TV

An Android TV or Google TV on the home network, for its owner's AI: open an app or a link, press the remote's buttons, type, and see the TV's screen. It drives the TV over ADB, Android's debugging connection, with a key of this Pi's own.

Tried on a TiVo Stream 4K (Android 12).

## Set up

1. On the TV: Settings, Device Preferences, About: click Build seven times. Then Developer options: USB debugging (or Network debugging) on.
2. The owner's AI: `modules.add` androidtv, then `androidtv.pair`.
3. On the TV: tick "Always allow from this computer" and choose Allow.

## Tools

| Tool | What it does |
|---|---|
| `status` | the paired TVs, the app open on each and what's playing |
| `pair`, `forget` | add or remove a TV |
| `look` | a picture of the TV's screen (needs Pi 0.27) |
| `apps` | the apps on it |
| `open` | an app, a link, or `kyle` to go back to its board |
| `keys` | remote buttons, up to 20 in order |
| `type` | text into the selected box |

`open`, `keys` and `type` take `look: true` for a picture just after.

## Limits

- Many apps don't let a playing video be copied, so it's black in the picture. `status` still says what's playing.
- ADB on port 5555 only. Android's newer wireless debugging (a pairing code and TLS) isn't done yet, so some Google TVs may not work.
- ADB can do anything on the TV. So the module has no tool that runs a command: only the fixed ones in `tv.py`, with every word quoted, and only web links and a few players' own. The key stays in the module's folder on the Pi.
- Turning ADB off, or revoking its authorizations in Developer options, ends the Pi's access.

Tests: `python3 -m unittest discover -s modules/androidtv/test` (needs Pillow and cryptography).
