# Alarm clock

An alarm clock that lives on the Pi: a schedule for each day, wake-up routines with sound on a USB speaker, and a sunrise on the owner's Philips Hue lights. The owner sets it up by talking to their AI. After that no AI and no internet is needed for an alarm to go off.

Needs Kyle Pi 0.25 for the shared Hue pairing, 0.23 for its screen (`screen/`), a USB speaker (any small one that takes sound and power over USB) and, for the light, a Hue bridge on the same network.

## Files

| File | What |
|---|---|
| `schedule.py` | Seven separate days that repeat, holidays, changes for one date. A date's change wins, then a holiday, then the week |
| `routine.py` | What an alarm is like: light and sound points on a timeline that ends at the alarm time. Checks them, and holds the guide an AI reads (`GUIDE`) |
| `hue.py` | Finds the bridge, pairs by its button, keeps the pairing in the Pi's registry, lists lights, sets one light by its own id. The same file as in `modules/hue`: change both |
| `lamps.py` | Walks the chosen lights along a routine |
| `sound.py` | Finds the speaker, plays sounds in a loop at a volume that changes as it goes |
| `engine.py` | Runs the alarms: sunrise, ringing, snooze, stop, previews, the checks the evening before |
| `main.py` | The tools, the settings, the report |
| `screen/` | The clock's screen app |

It keeps `schedule.json`, `routines.json`, `settings.json`, `state.json` and `sounds/` in `/var/lib/device-modules/alarm`. Resetting the Pi erases them, and the shared items below.

## What it shares

| Item | What | Who reads it |
|---|---|---|
| `tc.home/hue.bridge` | The Hue pairing: `{"v": 1, "ip", "key", "cert", "id"}`. A secret, never in an answer or a log | Signed modules |
| `tc.alarm/lights` | The lights chosen for the sunrise: `{"ids": [...]}` | Signed modules |

The pairing belongs to the home, not to the alarm: whichever of our modules pairs first, the others use it. A `bridge.json` from alarm 0.1 moves over at the first start. A copy of this module that isn't signed keeps its own `bridge.json` instead. If the registry doesn't answer, an alarm still goes off, without the light, and the owner is told.

## Rules it keeps

- An alarm always has something to hear: a routine must end at volume 30 or more, a missing or broken sound becomes the built-in chime, and a stronger sound joins after 3 minutes.
- Only the chosen lights are ever touched. A light somebody switches or changes is left alone until the next alarm, and so is one that was already on.
- Stopping never makes a light jump. Everything it sends is a fade.
- If the light or the bridge fails, the alarm goes off anyway and the owner gets one Inbox notice. The speaker and the light are checked about 10 hours and again 30 minutes before each sunrise.
- A schedule file that can't be read is set aside and the owner is told, never quietly replaced by an empty one.
- After a restart in the middle of a sunrise it picks up where it should be, with a 10-second fade.
- An alarm nobody stops goes quiet after 30 minutes. Each snooze starts that over, up to 3 hours.

## The screen

Push `screen/` (`make_app push`), then:

- a note with `app: alarm` in the board's night scene, for the clock face;
- `status.view {"module": "alarm", "mode": "takeover", "app": "alarm"}`, so a sunrise and an alarm come over whatever is on the screen, day or night. Without it the Pi's plain card shows: a tap snoozes, and a second tap stops.

A tap on the night face shows "Alarms": the next seven days, each to skip or change for that day only, and all alarms off or on. From the start of a sunrise the time itself is the Stop button, with a line around it, and it stays as big as at night. While it rings, Snooze is under it; a tap beside Stop during a sunrise offers "Stay in bed". Stop ends the board's night.

## Sounds

`soft`, `chime` and `alert` are built in. The two bird recordings are downloaded by the Pi (`files` in module.json):

- **yellowstone dawn**: birds at dawn near Mammoth Hot Springs, Yellowstone. National Park Service / Jennifer Jerrett, public domain.
- **english dawn**: robin, goldfinch and song thrush, "Dawn Chorus Birdsong" by squashy555 on Freesound (573080), Creative Commons 0.

Both are shortened and evened out. Owners add their own with `alarm.add_sound`; the rights to those are theirs to check.

Tests: `python3 -m unittest discover -s modules/alarm/test`. No light, speaker or network needed.
