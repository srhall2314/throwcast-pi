# Throwcast

Software that lets your AI use a screen or a device of yours. It works with Kyle, which connects your AI (Claude, or another AI app that takes an MCP connector) to it.

Tech preview. Expect changes.

| Folder | What it is |
|---|---|
| [`pi/`](pi) | The Raspberry Pi screen: what runs on the Pi, and how it updates |
| [`pi/image/`](pi/image) | The card image: Raspberry Pi OS with all of this in it, and the scripts that build it |
| [`modules/`](modules) | Device modules for the Pi: a 3D printer, a relay (the template), a bird listener, an alarm clock |
| [`android/`](android) | The Android screen, for tablets and photo frames |

## Start here

- **Make your own device work with your AI:** [`MAKERS.md`](MAKERS.md).
- **Set up a Pi:** a Pi 4 or 5 with Raspberry Pi OS Lite (64-bit) and a screen, then on the Pi:

  ```bash
  sudo apt install -y git
  git clone https://github.com/srhall2314/throwcast-pi
  cd throwcast-pi/pi && sudo ./install.sh && sudo reboot
  ```

- **Build the card image:** [`pi/image/README.md`](pi/image/README.md). On a Mac, on Arm Linux, or let GitHub do it in your fork.
- **Build the Android app:** [`android/README.md`](android/README.md).

The screen shows a code. Give it to your AI: "Connect my Kyle screen, the code is K7M-Q4P." You need a Kyle account, connected to your AI: [trykyle.com/connect](https://trykyle.com/connect).

## Tests

```bash
python3 -m unittest discover -s pi/test
python3 -m unittest discover -s modules/relay/test     # and printer, birds, alarm
android/test.sh
```

GitHub runs them all on every push, and builds the Android app.

## License

MIT, see [`LICENSE`](LICENSE). What others made, and its licenses: [`CREDITS.md`](CREDITS.md).
