# Throwcast

Software that lets your AI use a screen or a device of yours. It works with Kyle, which connects your AI (Claude, or another AI app that takes an MCP connector) to it.

Tech preview. Expect changes.

| Folder | What it is |
|---|---|
| [`pi/`](pi) | The Raspberry Pi screen: what runs on the Pi, and how it updates |
| [`pi/image/`](pi/image) | The card image: Raspberry Pi OS with all of this in it, and the scripts that build it |
| [`modules/`](modules) | Device modules for the Pi: a 3D printer, a relay (the template), a bird listener, an alarm clock, Hue lights, an Android TV, a paper printer |
| [`remote/`](remote) | The remote mic (bird remote): a Pi Zero with a USB mic, outdoors, say, for a Pi's modules. With its own small card image |
| [`android/`](android) | The Android screen, for tablets and photo frames |

## Start here

- **Make your own device work with your AI:** [`MAKERS.md`](MAKERS.md).
- **Set up a Pi from our card image:** for a Pi 4 or 5 with a screen. The newest `image-` [release](https://github.com/srhall2314/throwcast-pi/releases) has it. Open its `kyle-pi.rpi-imager-manifest` in [Raspberry Pi Imager](https://www.raspberrypi.com/software/) 2.0 or later and write it to a card of 16 GB or more. The Pi's screen then asks for your Wi-Fi.
- **Add a remote mic:** a Pi Zero W or Zero 2 W with a USB mic, for a Pi that already runs Kyle. Its card image and the steps are in [`remote/`](remote#make-one).
- **Or install it yourself:** a Pi 4 or 5 with Raspberry Pi OS Lite (64-bit) and a screen, then on the Pi:

  ```bash
  sudo apt install -y git
  git clone https://github.com/srhall2314/throwcast-pi
  cd throwcast-pi/pi && sudo ./install.sh && sudo reboot
  ```

- **Build the card image:** [`pi/image/README.md`](pi/image/README.md). On a Mac, on Arm Linux, or let GitHub do it in your fork.
- **Build the Android app:** [`android/README.md`](android/README.md).

The screen shows a code. Give it to your AI: "Connect my Kyle screen, the code is K7M-Q4P." You need a Kyle account, connected to your AI: [trykyle.com/connect](https://trykyle.com/connect).

## What runs on your Pi, and who can change it

- **The code is here.** Install it from source as above, or build the card image yourself.
- **It updates itself from us.** Ten minutes after it starts, then every 6 hours, the Pi looks at this repo's [latest release](https://github.com/srhall2314/throwcast-pi/releases/latest) for a newer version. It installs only releases signed with our key, and the public half of that key is in [`pi/allowed_signers`](pi/allowed_signers). A release holds the files in `pi/`, as they are here. [`pi/kyle-update`](pi/kyle-update) is all of it.
- **To update only when you ask:** put `KYLE_UPDATES=off` in `/etc/kyle-screen.conf`. Then `sudo kyle-update` updates it.
- **Raspberry Pi OS and the browser** update once a day from Debian and Raspberry Pi. `KYLE_OS_UPDATES=off` stops that.

GitHub builds the card image from this code and signs a record of which commit it came from. To check a download:

```bash
gh attestation verify kyle-pi-<version>.img.xz -R srhall2314/throwcast-pi
```

## Tests

```bash
python3 -m unittest discover -s pi/test
python3 -m unittest discover -s modules/relay/test     # and the other modules
android/test.sh
```

GitHub runs them all on every push, and builds the Android app.

## License

MIT, see [`LICENSE`](LICENSE). What others made, and its licenses: [`CREDITS.md`](CREDITS.md).
