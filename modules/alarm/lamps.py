"""
lamps: walks the chosen lights along a routine, each in small fades the light can really show, from the Pi's own clock.
The person always wins: a light somebody switches or changes is left alone until the next alarm. Stopping sends nothing
by itself, so a light never jumps.
"""
import threading, time

import hue as H, routine as R

STEP_S = 15          # a new fade at most this often in a real alarm
JOIN_MS = 10000      # joining late (after a restart, or a bridge that was away): a fade, not a jump
RETRY_S = 10
OFF_S = 300          # the slow fade off after a morning


class Lamps:
    def __init__(self, bridge, log=print, now=time.time):
        self.bridge, self.log, self.now = bridge, log, now
        self.lock = threading.Lock()
        self.job = None      # {'at': fn(now) -> (level, xy) or None, 'step_s', 'ids', 'adopt'}
        self.lamps = {}      # id: what we last did with it
        self.error = None

    # -- what the engine asks for

    def follow(self, ids, at, step_s=STEP_S, resume=False):
        """Follow at(now) with these lights. resume: they were ours before a restart, so one that's on is still ours."""
        with self.lock:
            self.job = {'at': at, 'step_s': step_s}
            self.lamps = {i: {'began': resume, 'join': resume, 'left': None, 'from': None, 'to': None, 'xy': None, 'next': 0, 'was': None}
                          for i in ids}
            self.error = None

    def change(self, at, step_s=STEP_S):
        """Another course for the same lights, from where they are."""
        with self.lock:
            if self.job:
                self.job = {'at': at, 'step_s': step_s}
                for l in self.lamps.values():
                    l['next'] = 0

    def take(self):
        """Let go of the lights as they are, and hand them over for fade()."""
        with self.lock:
            lamps, self.lamps, self.job = self.lamps, {}, None
        return lamps

    def fade(self, lamps, ms, back=False):
        """Fade the lights that are still ours off or, after a preview, back to how they were."""
        for i, l in lamps.items():
            if not l['began'] or l['left']:
                continue
            try:
                if self.touched(l, self.bridge.light(i)):
                    continue
                was = l['was']
                if back and was and was['on']:
                    self.bridge.set(i, True, was['brightness'], was['xy'], ms=max(ms, 20000))
                else:
                    self.bridge.set(i, False, ms=ms)
            except H.HueError as e:
                self.error = str(e)

    def began(self):
        with self.lock:
            return any(l['began'] for l in self.lamps.values())

    def left(self):
        with self.lock:
            return {i: l['left'] for i, l in self.lamps.items() if l['left']}

    # -- the walk

    @staticmethod
    def touched(l, cur):
        """Somebody else changed it: it's off, or its brightness isn't between where it was and where we sent it."""
        if l['to'] is None:
            return False
        if not cur['on']:
            return l['to'] > 0
        lo, hi = sorted((l['from'] if l['from'] is not None else l['to'], l['to']))
        slack = max(4, hi * 0.2)  # a light reads a little off, more so while it fades
        return not lo - slack <= cur['brightness'] <= hi + slack

    def step(self):
        """One round: each light that's due gets its next fade. Seconds until the next is due."""
        with self.lock:
            job, lamps = self.job, dict(self.lamps)
        if not job:
            return 1.0
        now = self.now()
        for i, l in lamps.items():
            if l['left'] or now < l['next']:
                continue
            want = job['at'](now + job['step_s'])
            if want is None:
                l['next'] = now + 1
                continue
            try:
                self.one(i, l, want, job, now)
            except H.HueError as e:
                if self.error != str(e):
                    self.log('light:', e)
                self.error = str(e)
                l['join'], l['next'] = True, now + RETRY_S
        with self.lock:
            due = [l['next'] for l in self.lamps.values() if not l['left']]
        return max(0.1, min([1.0] + [d - self.now() for d in due]))

    def one(self, i, l, want, job, now):
        level, xy = H.shown(want[0]), want[1]
        l['next'] = now + job['step_s']
        cur = self.bridge.light(i)
        if not l['began']:
            l['was'] = cur
            if cur['on'] and not job.get('adopt'):
                l['left'] = 'It was already on, so it was left as it was.'
                return
        elif not l['join'] and self.touched(l, cur):
            l['left'] = 'Somebody changed it, so it was left alone.'
            self.log('light:', l['left'])
            return
        same = l['to'] is not None and abs(level - l['to']) < H.STEP / 2 and l['xy'] and \
            abs(xy[0] - l['xy'][0]) + abs(xy[1] - l['xy'][1]) < 0.004
        if same and not l['join'] and abs(cur['brightness'] - l['to']) <= 2:
            return  # nothing it could show; a last fade that fell short is sent once more
        if level <= 0 and not l['began']:
            return
        with self.lock:
            if self.job is not job:
                return  # stopped or changed while we asked the bridge
        ms = max(job['step_s'] * 1000, JOIN_MS) if l['join'] else job['step_s'] * 1000 if l['began'] else 1000
        self.bridge.set(i, level > 0, level, xy if cur['color'] else None, H.mirek(xy) if cur['white'] and not cur['color'] else None, ms)
        self.error = self.bridge.warning
        l.update({'from': l['to'] if l['began'] and l['to'] is not None and not l['join'] else min(level, cur['brightness'] if cur['on'] else 0),
                  'to': level, 'xy': xy, 'began': True, 'join': False})
        if l['from'] is not None and cur['on'] and cur['brightness'] > level:
            l['from'] = max(l['from'], cur['brightness'])

    def run(self):
        while True:
            try:
                wait = self.step()
            except Exception as e:
                self.log('light:', type(e).__name__, str(e)[:200])
                wait = 5
            time.sleep(wait)


def along(routine, minute):
    """at(now) for a routine: minute(now) says where in it we are."""
    return lambda now: R.light_at(routine, minute(now))
