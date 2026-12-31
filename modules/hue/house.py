"""
house: what's on the owner's Hue bridge, put together from its many small records, and changes to it. hue.py talks to the
bridge; this knows what a room, a scene or a motion sensor is.
"""
import re, threading, time

import hue as H

GAP_S = {'light': 0.1, 'group': 1.0}   # between two changes: what a bridge keeps up with before it drops some
WHITE = (2000, 6500)                   # kelvin
MAX_FADE_S = 3600


class Bad(Exception):
    """What was asked can't be done, in words for an AI."""


def xy_of(color):
    """A color as #rrggbb, to the bridge's own way of saying it (CIE xy, from sRGB)."""
    m = re.fullmatch(r'#?([0-9a-fA-F]{6})', str(color).strip())
    if not m:
        raise Bad('color is like "#ff8800".')
    r, g, b = (int(m[1][i:i + 2], 16) / 255 for i in (0, 2, 4))
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b))
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    if x + y + z == 0:
        raise Bad('Black isn\'t a color a light can show: use on: false.')
    return round(x / (x + y + z), 4), round(y / (x + y + z), 4)


def hex_of(xy):
    """Roughly how a light's color looks, as #rrggbb at full brightness."""
    x, y = xy['x'], xy['y'] or 0.0001
    X, Z = x / y, (1 - x - y) / y
    rgb = [3.2406 * X - 1.5372 - 0.4986 * Z, -0.9689 * X + 1.8758 + 0.0415 * Z, 0.0557 * X - 0.2040 + 1.0570 * Z]
    top = max(rgb)
    out = [max(0, c / top) for c in rgb]
    out = [12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in out]
    return '#' + ''.join(f'{round(c * 255):02x}' for c in out)


def drop(d):
    return {k: v for k, v in d.items() if v is not None}


class House:
    """One look at everything on the bridge."""

    def __init__(self, records):
        self.by = {}
        for r in records:
            self.by.setdefault(r.get('type'), {})[r.get('id')] = r
        self.devices = self.of('device')
        self.room_of = {c['rid']: r['metadata']['name'] for r in self.of('room').values() for c in r.get('children') or []}
        self.link = {z['owner']['rid']: z.get('status') for z in self.of('zigbee_connectivity').values()}

    def of(self, kind):
        return self.by.get(kind) or {}

    def device_name(self, r):
        d = self.devices.get((r.get('owner') or {}).get('rid')) or {}
        return (d.get('metadata') or {}).get('name') or (r.get('metadata') or {}).get('name') or 'no name'

    def lights(self):
        """Every light, by room and name."""
        out = []
        for l in self.of('light').values():
            dev = l['owner']['rid']
            on, dim = l['on']['on'], l.get('dimming')
            ct, eff = l.get('color_temperature') or {}, l.get('effects') or {}
            white = ct.get('mirek') if ct.get('mirek_valid', True) else None
            out.append({'id': l['id'], 'name': self.device_name(l), 'room': self.room_of.get(dev) or self.room_of.get(l['id']), 'on': on,
                        'brightness': round(dim['brightness'], 1) if dim and on else None,
                        'white': round(1e6 / white) if white and on else None,
                        'color': hex_of(l['color']['xy']) if l.get('color') and on and not white else None,
                        'effect': eff.get('status') if eff.get('status') not in (None, 'no_effect') else None,
                        'can': [n for n, k in (('brightness', 'dimming'), ('color', 'color'), ('white', 'color_temperature')) if k in l],
                        'effects': [e for e in eff.get('effect_values') or [] if e != 'no_effect'],
                        'unreachable': True if self.link.get(dev, 'connected') != 'connected' else None})
        return sorted(out, key=lambda x: (x['room'] or '~', x['name']))

    def members(self, g):
        """The ids of the lights in a room (it lists devices) or a zone (it lists lights)."""
        kids = {c['rid'] for c in g.get('children') or []}
        return [i for i, l in self.of('light').items() if i in kids or l['owner']['rid'] in kids]

    def groups(self):
        """Rooms, then zones: each with the ids of its lights and of the bridge's switch for all of them at once."""
        out = []
        for kind in ('room', 'zone'):
            for g in sorted(self.of(kind).values(), key=lambda g: g['metadata']['name']):
                s = next((x['rid'] for x in g.get('services') or [] if x.get('rtype') == 'grouped_light'), None)
                now = self.of('grouped_light').get(s) or {}
                on = (now.get('on') or {}).get('on')
                out.append({'id': g['id'], 'name': g['metadata']['name'], 'kind': kind, 'lights': self.members(g), 'all': s, 'on': on,
                            'brightness': round((now.get('dimming') or {}).get('brightness') or 0, 1) if on else None})
        return out

    def scenes(self):
        groups = {g['id']: g for g in self.groups()}
        out = []
        for s in self.of('scene').values():
            g = groups.get((s.get('group') or {}).get('rid')) or {}
            active = (s.get('status') or {}).get('active')
            out.append({'id': s['id'], 'name': s['metadata']['name'], 'room': g.get('name'), 'on': True if active not in (None, 'inactive') else None,
                        'lights': [a['target']['rid'] for a in s.get('actions') or [] if (a.get('target') or {}).get('rtype') == 'light']})
        return sorted(out, key=lambda x: (x['room'] or '~', x['name']))

    def _things(self, kinds, read):
        """Sensors or switches: one line for each device, from the several records it has."""
        out = {}
        for kind in kinds:
            for r in self.of(kind).values():
                dev = (r.get('owner') or {}).get('rid')
                t = out.setdefault(dev, {'name': self.device_name(r), 'room': self.room_of.get(dev)})
                read(kind, r, t)
        for p in self.of('device_power').values():
            t = out.get((p.get('owner') or {}).get('rid'))
            if t:
                t['battery'] = (p.get('power_state') or {}).get('battery_level')
        for dev, t in out.items():
            if self.link.get(dev, 'connected') != 'connected':
                t['unreachable'] = True
        return sorted((drop(t) for t in out.values()), key=lambda x: (x.get('room') or '~', x['name']))

    def sensors(self):
        def read(kind, r, t):
            if r.get('enabled') is False:
                t['off'] = True     # switched off in the Hue app
                return
            v = r.get(kind if kind != 'light_level' else 'light') or {}
            if kind == 'motion':
                rep = v.get('motion_report') or {}
                t['motion'], t['motion_changed'] = rep.get('motion', v.get('motion')), rep.get('changed')
            elif kind == 'temperature':
                c = (v.get('temperature_report') or {}).get('temperature', v.get('temperature'))
                t['temperature_c'] = round(c, 1) if c is not None else None
            elif kind == 'light_level':
                n = (v.get('light_level_report') or {}).get('light_level', v.get('light_level'))
                t['lux'] = round(10 ** ((n - 1) / 10000), 1) if n else None
            else:
                rep = r.get('contact_report') or {}
                t['open'] = rep.get('state') == 'no_contact' if rep.get('state') else None
                t['open_changed'] = rep.get('changed')
        return self._things(('motion', 'temperature', 'light_level', 'contact'), read)

    def switches(self):
        def read(kind, r, t):
            rep = ((r.get('button') or {}).get('button_report') or {}) if kind == 'button' else ((r.get('relative_rotary') or {}).get('rotary_report') or {})
            if kind == 'button':
                t['buttons'] = t.get('buttons', 0) + 1
            if rep.get('updated') and rep['updated'] > t.get('last_used', ''):
                t['last_used'] = rep['updated']
                t['last'] = f'button {(r.get("metadata") or {}).get("control_id")}: {rep.get("event")}' if kind == 'button' else 'dial'
        return self._things(('button', 'relative_rotary'), read)


def pick(items, name, what, room=None):
    """The one item a person or an AI means: by id, or by name in any case, or Bad with what to say instead."""
    want = str(name or '').strip().lower()
    got = [i for i in items if i['id'] == want] or [i for i in items if i['name'].strip().lower() == want]
    if room and len(got) > 1:
        got = [i for i in got if (i.get('room') or '').strip().lower() == str(room).strip().lower()] or got
    if len(got) == 1:
        return got[0]
    if got:
        raise Bad(f'There are {len(got)} called "{name}": ' + '; '.join(f'{i.get("kind") or i.get("room") or "no room"}: {i["id"]}' for i in got[:12]) + '. Use the id.')
    near = [i['name'] for i in items if want and (want in i['name'].lower() or i['name'].lower() in want)][:8]
    raise Bad(f'There\'s no {what} called "{name}".' + (f' Close: {", ".join(near)}.' if near else ' hue.list has the names.'))


class Changes:
    """Sends changes one at a time, no faster than the bridge takes them."""

    def __init__(self, bridge, sleep=time.sleep, now=time.monotonic):
        self.bridge, self.sleep, self.now = bridge, sleep, now
        self.lock, self.free = threading.Lock(), 0

    def send(self, kind, path, body):
        with self.lock:
            wait = self.free - self.now()
            if wait > 0:
                self.sleep(wait)
            try:
                self.bridge.call('PUT', path, body)
                return self.bridge.warning
            finally:
                self.free = self.now() + GAP_S[kind]


def body_for(a, lights):
    """hue.set's arguments as the bridge takes them, for the lights it will reach. (body, notes)"""
    keys = [k for k in ('brightness', 'color', 'white', 'effect') if a.get(k) is not None]
    if a.get('on') is not None and not isinstance(a['on'], bool):
        raise Bad('on is true or false.')
    if a.get('on') is None and not keys:
        raise Bad('Say what to change: on, brightness, color, white or effect.')
    if a.get('on') is False and keys:
        raise Bad('on: false goes alone: a light that\'s off shows nothing.')
    if a.get('color') is not None and a.get('white') is not None:
        raise Bad('Give color or white, not both.')
    body, notes = {'on': {'on': a.get('on') is not False}}, []

    def able(what, has):
        cant = [l['name'] for l in lights if not has(l)]
        if len(cant) == len(lights):
            raise Bad(f'It can\'t show {what}.' if len(lights) == 1 else f'None of its lights can show {what}.')
        if cant:
            notes.append(f'{", ".join(cant[:10])} can\'t show {what}.')

    if a.get('brightness') is not None:
        able('a brightness', lambda l: 'brightness' in l['can'])
        body['dimming'] = {'brightness': number(a['brightness'], 1, 100, 'brightness')}
    if a.get('color') is not None:
        x, y = xy_of(a['color'])
        able('color', lambda l: 'color' in l['can'])
        body['color'] = {'xy': {'x': x, 'y': y}}
    if a.get('white') is not None:
        able('whites', lambda l: 'white' in l['can'])
        body['color_temperature'] = {'mirek': int(max(153, min(500, round(1e6 / number(a['white'], *WHITE, 'white')))))}
    if a.get('seconds') is not None:
        body['dynamics'] = {'duration': int(number(a['seconds'], 0, MAX_FADE_S, 'seconds') * 1000)}
    return body, notes


def number(v, lo, hi, name):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise Bad(f'{name} is a number from {lo} to {hi}.')
    return v
