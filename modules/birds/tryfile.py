#!/usr/bin/env python3
"""
Try the listener on a recording, without a mic or the Pi: python3 tryfile.py <models folder> <song.wav> [lat lon]
Goes through the same steps as the mic does (3 s windows every 1.5 s) and prints what the screen would show, and when.
The recording is a 48 kHz 16-bit WAV.
"""
import os, sys, tempfile, time, wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import numpy as np
import birds as B, engine as E, mic as K


def main(models, path, lat=None, lon=None):
    with wave.open(path) as w:
        if w.getframerate() != K.RATE or w.getsampwidth() != 2:
            sys.exit('A 48 kHz 16-bit WAV, please.')
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).reshape(-1, w.getnchannels())[:, 0].astype(np.float32) / 32768
    e = E.Engine(models, lat, lon)
    e.load()
    print(f'{e.considered()} birds considered')
    clock = [time.time()]
    start, took, card = clock[0], [], None
    with tempfile.TemporaryDirectory() as d:
        b = B.Birds(B.Log(d), now=lambda: clock[0])
        n = e.WINDOW_S * K.RATE
        for i in range(0, max(1, len(x) - n + 1), int(1.5 * K.RATE)):
            clock[0] = start + (i + n) / K.RATE
            t = time.monotonic()
            b.window(e.scores(K.to_32k(x[i:i + n])))
            took.append(time.monotonic() - t)
            now = b.status_card()
            if (now or {}).get('job') != card:
                card = (now or {}).get('job')
                print(f'{clock[0] - start:6.1f} s  screen:', f'{now["title"]}: {now["state"]} ({now["lines"][1]["value"]})' if now else 'the board')
        b.close_old(every=True)
        for s in b.species():
            print(f'  {s["name"]:28} {s["visits"]} visits, best {s["best"]:.2f}')
    print(f'{sorted(took)[len(took) // 2] * 1000:.0f} ms a window (median), {max(took) * 1000:.0f} ms at most')


if __name__ == '__main__':
    if len(sys.argv) not in (3, 5):
        sys.exit(__doc__.strip())
    main(sys.argv[1], sys.argv[2], *map(float, sys.argv[3:]))
