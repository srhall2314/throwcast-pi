# Kyle card image

A Raspberry Pi OS Lite image with Kyle already in it. Write it to a card, put the card in a Pi with a touchscreen, and the first thing on the screen is "Welcome to Kyle" with the Wi-Fi list. No Terminal, nothing to install.

```bash
./build-image.sh --out ~/kyle-images
```

That is on a Mac: it takes about five minutes, plus the first download, and needs a Mac with Apple silicon, Xcode's command line tools, `xz` and about 15 GB free. It installs the `pi/` folder as committed, in a throwaway Linux VM (macOS's own virtualization; no Docker). It never writes to a card.

You get `kyle-pi-<version>.img`, its `.sha256`, a `.txt` saying what it was built from, the logs, and a screenshot of the first start in `test-customer/`.

On 64-bit Arm Linux, as root, on a machine you can throw away:

```bash
sudo ./build-image-linux.sh --out ~/kyle-images
```

GitHub does this for a tag `image-<version>` (`.github/workflows/image.yml` at the top of the repo), then compresses the image and puts it on a draft release. Fork this repo and it builds yours.

To compress one yourself, and make the small file Raspberry Pi Imager (2.0 or later) opens:

```bash
./package-image.sh ~/kyle-images/kyle-pi-<version>.img https://where.it/will/be
```

Double-click `kyle-pi.rpi-imager-manifest`, and Imager offers Kyle Pi for the Pi 4 and 5, downloads it, checks it and writes the card.

## What it does

1. Downloads Raspberry Pi OS Lite 64-bit and the Debian image the VM runs. Both are pinned by version and SHA-256 in `os.sh` (the Debian image in `build-image.sh`); change the two together. Downloads are kept in `~/Library/Caches/kyle-pi-image`.
2. Runs `pi/install.sh` inside the image and checks that the voice and speech models downloaded (`vm/install-kyle.sh`).
3. Sets it up for a first start on a touchscreen:
   - Wi-Fi on, starting with country **US** (Pi OS keeps Wi-Fi off until a country is set). The Wi-Fi page on the screen changes it.
   - No user name question from Pi OS, and no text login in the way of Kyle.
   - No 2-minute wait for a network that isn't there yet.
4. Clears what a build leaves behind: machine id, SSH host keys, logs, caches. Each Pi makes its own ids at its first start.
5. Checks the image, then starts a copy of it with no network (`vm/boot-test.sh`). If any check fails, no image is written.

## What's in a customer image

No Wi-Fi network, no SSH key, no password and no Kyle pairing. The user `pi` is locked and SSH is off, so nobody can log in. It updates its own system and browser each day (`kyle-os-update`).

A maker who wants a login adds a `user-data` file to the card's boot partition before the first start, with a user, an SSH key and `systemctl enable --now ssh`, as `build-image.sh` does for the test image.

## A test image we can log in to

```bash
./build-image.sh --out ~/kyle-images --test-ssh-key ~/.ssh/id_ed25519.pub --test-hostname kyle-test
```

This also makes `kyle-pi-<version>-TEST-LOGIN.img`: a copy that lets that key log in as `pi`, with `sudo`. The customer image is the same with or without it. Never give the test image to anyone.

## Not covered

- The VM has no Pi hardware. The screen, touch, Wi-Fi radio and the card growing to its full size need a real Pi.
- Two builds of the same commit aren't byte for byte the same: Debian's packages are the newest on the day.
