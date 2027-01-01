# Remote mic (bird remote)

A Pi Zero W or Zero 2 W with a USB mic, placed where the birds are, say. It sends its sound over your Wi-Fi to the Pi it's paired with, which shares it with its modules, like [birds](../modules/birds). No screen, no account, and it names nothing itself.

## Make one

You need a Pi 4 or 5 already running Kyle on the same network, a Pi Zero W or Zero 2 W (each has its own image), a 5 V supply, a microSD card (8 GB or more), a micro-USB to USB-A adapter and a wired USB mic that records at 44.1 kHz or more. The mic goes in the socket marked USB, not PWR IN.

**We've run this on a Zero W. The Zero 2 W image has only had a virtual start, never a real board.** If you try it, tell us how it went in an issue.

1. Download [`bird-remote.rpi-imager-manifest`](https://github.com/srhall2314/throwcast-pi/releases/download/bird-remote-0.2.0/bird-remote.rpi-imager-manifest) and open it in Raspberry Pi Imager (2.0 or later) and pick your board, then Bird remote. In its settings, enter your Wi-Fi. The Zero only joins 2.4 GHz networks.
2. Write the card, put it in the Zero with the mic attached, and give it power. The first start takes a few minutes.
3. On your account page, open a Pi on the same network: under Mic it shows "Remote mic nearby". Press Pair. Or tell your AI to pair it (`sense.mic`). On the Pi's own Settings screen: Mic, Remote.

`sense.mic` then says whether it's connected, how strong its Wi-Fi is, and how much sound was lost.

Without the image: on Raspberry Pi OS Lite, `sudo ./install.sh`, then restart.

## What to know

- **One owner.** The first Pi that pairs with it is the only one that gets its sound. Unpair lets it go; so do resetting that Pi and writing the card again. Until it's claimed, anyone on your Wi-Fi could claim it.
- **Sound** goes over TLS, only on the home network, and only while something on that Pi listens. Nothing is recorded. It does hear people who talk near it, and they can't see that Pi's screen, so an AI's live session gets nothing from it until you turn on **Live listening** for it.
- **Shelter.** The board and the mic have to stay dry. Don't run the mic's cable through a door.
- **Updates.** Raspberry Pi OS updates itself each day, and restarts at 2 AM when it has to. A new version of this program means writing the card again, or `install.sh`.

## Build the image

On 64-bit Arm Linux you can throw away: `sudo image/build.sh --out ~/bird-remote`, with `--board zerow` for the Zero W. On a Mac with Apple silicon: `image/build-on-mac.sh ~/bird-remote`, with the same options. GitHub does it with the workflow Bird remote image. Tests: `python3 -m unittest discover -s remote/test`.
