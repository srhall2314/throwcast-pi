"""
Which mic plugged into this Pi to listen with. Standard library only: the remote mic (a Pi Zero with nothing else on it,
../remote) uses this file too.
"""
import glob, os, re

GOOD = 44100   # a TV remote's voice mic records at 16 kHz, which cuts off most birdsong: only when there's nothing better


def cards(asound='/proc/asound'):
    """[(name, usb, highest rate or None)] for each card that records. By name: numbers change between boots."""
    out = []
    for card in sorted(glob.glob(os.path.join(asound, 'card[0-9]*')), key=lambda p: int(p.rsplit('card', 1)[1])):
        try:
            with open(os.path.join(card, 'id')) as f:
                name = f.read().strip()
            if not glob.glob(os.path.join(card, 'pcm*c')):
                continue
            rates = []
            for s in glob.glob(os.path.join(card, 'stream*')):
                with open(s) as f:
                    capture = f.read().partition('Capture:')[2].partition('Playback:')[0]
                for line in re.findall(r'Rates:(.*)', capture):
                    rates += [int(x) for x in re.findall(r'\d+', line)]
        except OSError:   # unplugged while we looked
            continue
        out.append((name, os.path.exists(os.path.join(card, 'usbid')), max(rates) if rates else None))
    return out


def pick(asound='/proc/asound'):
    """(name, highest rate or None) of the best: a USB one with full sound, then any USB one, then any. Or None."""
    found = cards(asound)
    if not found:
        return None
    name, _, hz = min(found, key=lambda c: (not c[1], (c[2] or 0) < GOOD))
    return name, hz


def find(asound='/proc/asound'):
    best = pick(asound)
    return best and best[0]


def arecord(card, rate):
    """The command that reads a card (its name, or an ALSA device): one channel, 16 bits, raw, on its output."""
    device = card if ':' in card else f'plughw:CARD={card}'
    return ['arecord', '-q', '-D', device, '-f', 'S16_LE', '-r', str(rate), '-c', '1', '-t', 'raw', '--buffer-time=500000']
