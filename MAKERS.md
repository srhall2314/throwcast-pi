# Make your own device work with your AI

Put this on a Raspberry Pi, plug in your hardware (a 3D printer, a laser, a relay on your coffee maker), and your AI can use it: check it, start it, stop it, watch it. You write a small module that says what the device can do. You don't need our approval or signature.

> Tech preview. Tested on a Raspberry Pi 4 and 5 with Raspberry Pi OS Lite (64-bit, Debian 13). The 3D printer module was tested on an Elegoo Neptune 2S.

## What you need

- A Raspberry Pi 4 or 5 with Raspberry Pi OS Lite (64-bit), SSH on, and a screen on its HDMI port. The screen shows a pairing code and, later, what your AI puts there.
- A Kyle account, and Kyle connected to your AI (Claude, or another AI app that takes an MCP connector): see trykyle.com/connect.
- Your hardware, plugged into the Pi (USB, GPIO, I2C, SPI).

## 1. Set up the Pi

On the Pi:

```
sudo apt install -y git
git clone https://github.com/srhall2314/throwcast-pi
cd throwcast-pi/pi && sudo ./install.sh && sudo reboot
```

Or from your computer: `./pi/setup.sh pi@<the Pi's address>`, then reboot it.

The Pi starts full screen and shows a code. Tell your AI: "Connect my Kyle screen, the code is K7M-Q4P." From then on, the Pi updates itself with releases we sign. Your modules are never touched.

## 2. Write a module

A module is a folder with a `module.json` and a program in any language. Start from the template:

```
cp -r modules/relay modules/coffee      # rename the folder, "name" in module.json, and nothing else
```

- [`modules/relay`](modules/relay): the template. A relay on a GPIO pin, with a time limit and a watchdog. About 100 lines of Python.
- [`modules/printer`](modules/printer): a full example. A Marlin 3D printer over USB serial, with upload, slice, print, pause, cancel and heat.
- [`modules/README.md`](modules/README.md): the contract. `module.json`, the socket, files from the AI, the status card on the screen.
- [`pi/device_module.py`](pi/device_module.py): the Python SDK. One file, standard library only. `@m.tool(...)` declares a tool, `m.stream(...)` a stream of readings, and `m.notice(...)` sends a note to your Inbox.

Name your tools for what your device does. The AI reads each tool's `about` and each argument's `description`, so write them for an AI. Put the order of use and anything unsafe in `instructions`.

### Another 3D printer

The printer module was built on an Elegoo Neptune 2S, but it speaks plain Marlin G-code. For another Marlin printer on a CH340 USB chip (most Creality, Elegoo and Anycubic printers), you don't need a new module, only a profile. Put it in `/etc/device-modules/printer/profile.json`, where our updates never touch it:

```json
{ "name": "Creality Ender 3 V2", "bed": { "x": 220, "y": 220, "z": 250 }, "nozzle_mm": 0.4,
  "heat_caps": { "nozzle": 260, "bed": 100 } }
```

The module fits its slicer settings, file checks and park position to that bed. Add `"slicer_ini"` (PrusaSlicer printer settings with your own `start_gcode`) to replace ours. Then restart it: `sudo systemctl restart device-module@printer`. If your printer uses another USB chip, copy `modules/printer` to `/opt/device-modules/printer/` and add its `vid:pid` to `detect` in `module.json` (`lsusb` shows it). A local copy is yours, and we never update it.

## 3. Try it without a Pi

```
pi/device-module-dev check modules/coffee        # what the AI will see, and anything Kyle would refuse
pi/device-module-dev call modules/coffee coffee.status
pi/device-module-dev shell modules/coffee        # keep it running and type calls
```

This runs on Linux or a Mac with Python 3.9 or later. It starts your module the way the Pi does and calls it the way the Pi does. Pass a file argument as `@path`.

## 4. Put it on your Pi

```
scp -r modules/coffee pi@<pi>:/tmp/ && ssh pi@<pi> 'sudo mv /tmp/coffee /opt/device-modules/ && sudo device-module reload'
```

`device-module list` shows whether it's running. `device-module logs coffee` shows what it printed. Ask your AI to list your devices: your Pi now shows `coffee.*` tools. The AI calls them with `device_action`.

The Pi runs your module as its own user, with only the groups (`dialout`, `gpio`, `i2c`...) and network that `module.json` asks for. No module reaches the Pi's own `127.0.0.1` (the screen's browser is there), whatever its network. It installs the Debian `packages` the module lists, and fetches the large `files` it names (models, data), each checked by SHA-256, before the first start. On your computer, `device-module-dev files <folder>` does the same.

To keep a small value that other modules may use, or to use one of theirs, see [Shared items](modules/README.md#shared-items-025). `device-module-dev shell` has a stand-in for the Pi's registry: type `shared`.

## Rules for things that heat, move or cut

Your module is the last word on safety, not the AI:

- Enforce caps in the module (temperature, speed, power, time on), even if Kyle checks `min` and `max` too.
- Add a watchdog: when a job stalls or the module is stopped, make the hardware safe.
- For a dangerous start, require a confirm argument that only a person can answer (the printer's `confirm_bed_clear`). Say so in `instructions`.
- Turn heaters, lasers and motors off when idle.
- Never describe where the device is or where a camera points. That differs on every Pi, and the owner writes it on the Kyle web.

## Let your AI write it

Your AI can write the module with you. Give it this file and `modules/README.md`, tell it what the device is and how it connects (USB serial, GPIO, a local web API), and have it test with `device-module-dev` before you copy the folder to the Pi.

## Share it

Coming soon: a gallery of makers' modules. Keep yours in your own repo for now.

## License

MIT (see LICENSE). Your modules are yours: license them as you like.
