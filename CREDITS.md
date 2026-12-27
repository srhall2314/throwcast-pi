# What others made

None of this is in the repo unless it says so. The install scripts download it, each file checked against a SHA-256.

## On the Pi and in the card image

| What | Used for | License |
|---|---|---|
| [Raspberry Pi OS](https://www.raspberrypi.com/software/) and Debian's packages, Chromium among them | the system | each package's own, in `/usr/share/doc` on the Pi |
| [Piper](https://github.com/rhasspy/piper) 2023.11.14-2, with espeak-ng inside | speaking | MIT; espeak-ng is GPL-3.0 |
| Piper's voice [en_US lessac, medium](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/lessac/medium) | speaking | made from recordings with [terms of their own](https://www.cstr.ed.ac.uk/projects/blizzard/2013/lessac_blizzard2013/license.html): read them before you sell something with it |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 2.0.4 | speech to text | Apache-2.0 |
| [Moonshine](https://github.com/moonshine-ai/moonshine) tiny, English | speech to text | MIT |
| [Silero VAD](https://github.com/snakers4/silero-vad) | hearing when someone speaks | MIT |
| [aiortc](https://github.com/aiortc/aiortc), [PyAV](https://github.com/PyAV-Org/PyAV) | live video | BSD-3-Clause |

The other Python packages are listed in [`pi/feeds-requirements.txt`](pi/feeds-requirements.txt).

## Bird listener

- [BirdNET 3.0](https://zenodo.org/records/24162518) and its [geo model 4.0](https://github.com/birdnet-team/geomodel), by the BirdNET team: Apache-2.0. They don't endorse this module.
- [onnxruntime](https://github.com/microsoft/onnxruntime): MIT.
- In the repo: 15 drawings by John James Audubon from Wikimedia Commons, public domain. [`pictures.json`](modules/birds/pictures/pictures.json) has the source of each.

## Alarm clock

- "yellowstone dawn": National Park Service / Jennifer Jerrett, public domain.
- "english dawn": "Dawn Chorus Birdsong" by squashy555 on Freesound (573080), CC0.

## Android

The speech engine is built from sherpa-onnx (Apache-2.0), Kotlin's standard library (Apache-2.0) and Apache Commons Compress (Apache-2.0).
