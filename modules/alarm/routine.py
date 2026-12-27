"""
routine: what an alarm is like. A routine is light points and sound points along a timeline that ends at the alarm
time, written by the owner's AI and kept on the Pi. This file checks one, says what the light and the sound are at any
minute, and holds the guide an AI reads (GUIDE). Standard library only.
"""
import json, math, re

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '_-]{0,39}$")
HEX = re.compile(r'^#[0-9a-fA-F]{6}$')
MAX_MIN, MAX_POINTS, MAX_ROUTINES = 120, 40, 30
AUDIBLE = 30          # the least volume at the alarm time: an alarm nobody hears isn't one
COLORS = {'deep red': (0.6900, 0.3080), 'red': (0.6700, 0.3200), 'orange': (0.6000, 0.3800), 'amber': (0.5550, 0.4100)}
WHITES = {'warm': 2700, 'white': 4000, 'daylight': 5000}

DEFAULT_NAME = 'Birdsong sunrise'
DEFAULT = {
    'minutes': 25,
    'light': [{'minute': 0, 'brightness': 1, 'color': 'deep red'}, {'minute': 8, 'brightness': 4, 'color': 'orange'},
              {'minute': 15, 'brightness': 14, 'color': 'amber'}, {'minute': 20, 'brightness': 33, 'color': 'warm'},
              {'minute': 25, 'brightness': 80, 'color': 'daylight'}],
    'sound': [{'minute': 15, 'sound': 'yellowstone dawn', 'volume': 5}, {'minute': 20, 'sound': 'yellowstone dawn', 'volume': 35},
              {'minute': 25, 'sound': 'yellowstone dawn', 'volume': 100}],
    'if_not_stopped': {'after_minutes': 3, 'sound': 'alert', 'volume': 100},
}

GUIDE = '''A routine is what one alarm is like. It's a timeline that ENDS at the alarm time: with "minutes": 25 and an alarm at 6:30, minute 0 is 6:05 and minute 25 is 6:30. Days name a routine (alarm.week, alarm.date), so changing it changes every day that uses it.

{
  "minutes": 25,
  "light": [{"minute": 0, "brightness": 1, "color": "deep red"},
            {"minute": 25, "brightness": 80, "color": "daylight"}],
  "sound": [{"minute": 15, "sound": "yellowstone dawn", "volume": 5},
            {"minute": 25, "sound": "yellowstone dawn", "volume": 100}],
  "if_not_stopped": {"after_minutes": 3, "sound": "alert", "volume": 100}
}

minutes: 0-120. 0 is an alarm with no build-up: one point each, at minute 0.
light: up to 40 points in order of minute, or [] for no light. Between points it fades by itself, evenly to the eye. Before the first point the light isn't touched.
  brightness 0-100. 1 is the lowest most lamps can do and already lights a dark room; each doubling looks like one even step, so 1, 2, 4, 8, 16, 33, 66 is a steady rise. A jump early on (1 to 10 in a minute) wakes people like a switch.
  color: "deep red", "red", "orange", "amber", "warm" (2700 K), "white" (4000 K), "daylight" (5000 K), a number of kelvin 2000-6500, or "#rrggbb". Red to amber to white feels like a dawn. Blue-white early feels harsh.
sound: up to 40 points, in order. Between two points with the same sound the volume moves evenly; a point with another sound switches to it. Silent before the first point. The last point holds from then until Snooze or Stop.
  volume 0-100 of the clock's own volume (alarm.settings), in even steps to the ear: 5 is barely there, 35 soft, 100 the owner's full volume.
  sound: a name from alarm.sounds, which says what each is like. One that hasn't downloaded yet plays as the chime, at the same volumes, until it's there. The owner's own files: send_file, then alarm.add_sound.
if_not_stopped: a second sound that joins the first when nobody has stopped the alarm, 1-15 minutes after it (counted again after a snooze), volume 30 or more. It can't be turned off, and leaving it out means "alert", harsh beeps, after 3 minutes. For something kinder, set it to "soft" or "chime".

Rules it checks, keeping the old routine when one fails: points in order and inside 0-minutes; sounds that exist; a sound of volume 30 or more at the alarm time, so there is always something to hear.

Tuning, as people say it:
- "The birds come in too loud": lower the first sound volume, or add a point so it rises later. If they mean the loudest part, lower the last point (30 at least) or the clock's volume. Ask when it isn't clear.
- "Start the birds later": move the first sound point toward the end.
- "Slower": more minutes, and move every light point's minute by the same factor. Move the sound points too only if the sound should be slower as well.
- "Dimmer": lower the last light point and scale the ones before it.
- "No harsh beeping": if_not_stopped with "soft", up to 15 minutes after.
- "Too bright too soon": lower the middle light points; keep the first at 1.
- "I sleep through it": raise the volume at the end, or shorten if_not_stopped.
- "Just light, then a chime": light points as you like, one sound point at the last minute.

Read the routine first (alarm.routines with its name), change only what they asked, save it, and say in a sentence what's different. A wish about one routine is about that one: ask before you change another. Offer alarm.preview: it plays the routine up to the alarm time in about a minute on the chosen light and speaker, so ask first (someone may be asleep there).

Example, a gentle weekend: {"minutes": 40, "light": [{"minute": 0, "brightness": 1, "color": "deep red"}, {"minute": 25, "brightness": 6, "color": "orange"}, {"minute": 40, "brightness": 35, "color": "warm"}], "sound": [{"minute": 32, "sound": "english dawn", "volume": 5}, {"minute": 40, "sound": "english dawn", "volume": 60}]}

Example, an early flight: {"minutes": 5, "light": [{"minute": 0, "brightness": 5, "color": "amber"}, {"minute": 5, "brightness": 100, "color": "daylight"}], "sound": [{"minute": 5, "sound": "chime", "volume": 100}], "if_not_stopped": {"after_minutes": 1, "sound": "alert", "volume": 100}}'''


class Bad(ValueError):
    """What's wrong, in words for an AI."""


def number(v, lo, hi, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise Bad(f'{what} is a number, {lo} to {hi}, not {v!r}.')
    return v


def only(d, keys, what):
    if not isinstance(d, dict):
        raise Bad(f'{what} is an object.')
    extra = set(d) - set(keys)
    if extra:
        raise Bad(f'{what} has no "{sorted(extra)[0]}": it has {", ".join(keys)}.')


def points(v, minutes, keys, what):
    if not isinstance(v, list) or len(v) > MAX_POINTS:
        raise Bad(f'{what} is a list of up to {MAX_POINTS} points.')
    last = -1
    for i, p in enumerate(v):
        only(p, keys, f'{what}[{i}]')
        if number(p.get('minute'), 0, minutes, f'{what}[{i}].minute') <= last:
            raise Bad(f'{what}[{i}].minute comes after the point before it.')
        last = p['minute']
    return v


def color(v):
    """A color as CIE (x, y)."""
    if isinstance(v, str):
        k = v.strip().lower()
        if k in COLORS:
            return COLORS[k]
        if k in WHITES:
            return kelvin(WHITES[k])
        if HEX.match(k):
            return hex_xy(k)
    elif isinstance(v, (int, float)) and not isinstance(v, bool) and 2000 <= v <= 6500:
        return kelvin(v)
    raise Bad(f'color is one of {", ".join([*COLORS, *WHITES])}, kelvin 2000-6500, or "#rrggbb", not {v!r}.')


def kelvin(t):
    """The white of t kelvin on the Planckian locus (Kim et al.'s cubic fit)."""
    if t <= 4000:
        x = -0.2661239e9 / t ** 3 - 0.2343589e6 / t ** 2 + 0.8776956e3 / t + 0.179910
    else:
        x = -3.0258469e9 / t ** 3 + 2.1070379e6 / t ** 2 + 0.2226347e3 / t + 0.240390
    if t <= 2222:
        y = -1.1063814 * x ** 3 - 1.34811020 * x ** 2 + 2.18555832 * x - 0.20219683
    elif t <= 4000:
        y = -0.9549476 * x ** 3 - 1.37418593 * x ** 2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x ** 3 - 5.87338670 * x ** 2 + 3.75112997 * x - 0.37001483
    return x, y


def hex_xy(h):
    r, g, b = (((c / 255 + 0.055) / 1.055) ** 2.4 if c > 10 else c / 255 / 12.92 for c in bytes.fromhex(h[1:]))
    x, y, z = 0.4124 * r + 0.3576 * g + 0.1805 * b, 0.2126 * r + 0.7152 * g + 0.0722 * b, 0.0193 * r + 0.1192 * g + 0.9505 * b
    s = x + y + z
    if s <= 0:
        raise Bad('"#000000" is no color: use brightness 0 for dark.')
    return x / s, y / s


def check(r, sounds):
    """A routine as it's saved, or Bad. sounds: the names there are."""
    if isinstance(r, str):  # some AIs send an object argument as its text
        try:
            r = json.loads(r)
        except ValueError:
            raise Bad('routine is an object, not text.')
    only(r, ('minutes', 'light', 'sound', 'if_not_stopped'), 'A routine')
    mins = number(r.get('minutes'), 0, MAX_MIN, 'minutes')
    light = points(r.get('light') or [], mins, ('minute', 'brightness', 'color'), 'light')
    for i, p in enumerate(light):
        number(p.get('brightness'), 0, 100, f'light[{i}].brightness')
        color(p.get('color'))
    sound = points(r.get('sound') or [], mins, ('minute', 'sound', 'volume'), 'sound')
    for i, p in enumerate(sound):
        number(p.get('volume'), 0, 100, f'sound[{i}].volume')
        known(p.get('sound'), sounds, f'sound[{i}].sound')
    if not sound or sound[-1]['volume'] < AUDIBLE:
        raise Bad(f'The last sound point needs a volume of {AUDIBLE} or more: there has to be something to hear at the alarm time.')
    late = r.get('if_not_stopped')
    late = dict(DEFAULT['if_not_stopped']) if late is None else late
    only(late, ('after_minutes', 'sound', 'volume'), 'if_not_stopped')
    late = {**DEFAULT['if_not_stopped'], **late}
    number(late['after_minutes'], 1, 15, 'if_not_stopped.after_minutes')
    number(late['volume'], AUDIBLE, 100, 'if_not_stopped.volume')
    known(late['sound'], sounds, 'if_not_stopped.sound')
    return {'minutes': mins, 'light': light, 'sound': sound, 'if_not_stopped': late}


def known(s, sounds, what):
    if s not in sounds:
        raise Bad(f'{what} "{s}" isn\'t a sound on this clock: {", ".join(sorted(sounds))}.')


def between(pts, minute):
    """(the point at or before minute, the next one, how far between 0-1), or None before the first."""
    if not pts or minute < pts[0]['minute']:
        return None
    for a, b in zip(pts, pts[1:]):
        if minute < b['minute']:
            return a, b, (minute - a['minute']) / (b['minute'] - a['minute'])
    return pts[-1], pts[-1], 0.0


def light_at(r, minute):
    """(brightness 0-100, (x, y)) at a minute, or None before the light starts. Brightness moves by ratio, as eyes do."""
    got = between(r['light'], minute)
    if not got:
        return None
    a, b, f = got
    lo, hi = a['brightness'], b['brightness']
    level = lo * (hi / lo) ** f if lo > 0 and hi > 0 else lo + (hi - lo) * f
    (x0, y0), (x1, y1) = color(a['color']), color(b['color'])
    return level, (x0 + (x1 - x0) * f, y0 + (y1 - y0) * f)


def sound_at(r, minute):
    """(sound, volume 0-100) at a minute, or None before the sound starts."""
    got = between(r['sound'], minute)
    if not got:
        return None
    a, b, f = got
    return a['sound'], a['volume'] + (b['volume'] - a['volume']) * f if a['sound'] == b['sound'] else a['volume']


class Routines:
    """The saved routines, by name. The default is always there, and can be changed but not deleted."""

    def __init__(self, path, write):
        self.path, self.write = path, write
        try:
            with open(path) as f:
                self.all = json.load(f)
        except FileNotFoundError:
            self.all = {}
        self.all.setdefault(DEFAULT_NAME, json.loads(json.dumps(DEFAULT)))

    def names(self):
        return set(self.all)

    def get(self, name):
        if name not in self.all:
            raise Bad(f'There\'s no routine "{name}". There are: {", ".join(sorted(self.all))}.')
        return self.all[name]

    def put(self, name, r, sounds):
        if not isinstance(name, str) or not NAME.match(name):
            raise Bad('A routine\'s name is letters, digits, spaces, \' _ and -, up to 40.')
        if name not in self.all and len(self.all) >= MAX_ROUTINES:
            raise Bad(f'There are already {MAX_ROUTINES} routines: delete one first.')
        self.all[name] = check(r, sounds)
        self.write(self.path, json.dumps(self.all, indent=1))
        return self.all[name]

    def delete(self, name):
        self.get(name)
        if name == DEFAULT_NAME:
            raise Bad(f'"{DEFAULT_NAME}" stays; change it, or use another for your days.')
        del self.all[name]
        self.write(self.path, json.dumps(self.all, indent=1))

    def using(self, sound):
        return sorted(n for n, r in self.all.items() if sound in [p['sound'] for p in r['sound']] + [r['if_not_stopped']['sound']])
