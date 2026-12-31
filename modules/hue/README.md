# Philips Hue lights

The owner's Philips Hue lights, rooms, zones, scenes and sensors, for their AI. It talks to the Hue bridge over the home network only, never Philips' cloud.

Needs Kyle Pi 0.25 and a Hue bridge on the same network.

| Tool | What it does |
|---|---|
| `hue.status` | Paired or not, what's on the bridge, lights it can't reach |
| `hue.pair` | Uses the pairing this Pi has; otherwise asks for the bridge's button |
| `hue.list` | Rooms and zones with their lights; or lights, scenes, sensors or switches; or one room |
| `hue.set` | A light, room or zone: on or off, brightness, color, white, an effect, how long the change takes |
| `hue.scene` | Turns on a scene saved in the Hue app |

Sensors and switches can only be read. Making scenes, automations and renaming stay in the Hue app.

## Files

| File | What |
|---|---|
| `hue.py` | Finds the bridge, pairs, keeps the pairing. The same file as in `modules/alarm`: change both |
| `house.py` | Puts the bridge's records together into rooms, lights, scenes and sensors, and paces the changes |
| `main.py` | The tools |

## The pairing

It belongs to the home: the item `tc.home/hue.bridge` in the Pi's registry, a secret that signed modules share. Whichever of our modules pairs first, the others use it. A copy that isn't signed keeps its own in `bridge.json`.

The alarm clock shares the lights its sunrise uses (`tc.alarm/lights`). They're marked in `hue.list`, and a change that reaches one says so: the alarm leaves a light alone that's already on.

## Pace

A bridge drops messages that come too fast. Changes go out one at a time, 0.1 s apart for a light and 1 s for a room, zone or scene. A room is one message, however many lights it has.

Tests: `python3 -m unittest discover -s modules/hue/test`. No lights or network needed.
