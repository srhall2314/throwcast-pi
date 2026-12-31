#!/usr/bin/env python3
"""
The Hue device module: the owner's Philips Hue lights, rooms, scenes and sensors, for their AI, over the home network
only. The pairing is the home's, shared with our other modules through the Pi's registry (hue.Pairing), and its key is
never in an answer, a log or Kyle.
"""
import json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')
import device_module as dm, house as B, hue as H

ROOM_FOR = 14 * 1024   # an answer is up to 16 KB
KINDS = ('light', 'room', 'zone', 'scene', 'sensor', 'switch')


def answers(fn):
    """A tool whose refusals (this module's own words) reach the AI."""
    def run(a):
        try:
            return fn(a)
        except B.Bad as e:
            raise dm.ToolError('bad_args', str(e))
        except H.HueError as e:
            raise dm.ToolError(e.code, str(e))
        except (KeyError, TypeError, AttributeError) as e:
            dm.log('hue: the bridge\'s answer wasn\'t as expected:', type(e).__name__, str(e)[:80])
            raise dm.ToolError('failed', 'The Hue bridge answered something this module doesn\'t know.')
    return run


def fit(items):
    """As many as an answer holds: (items, how many are left out)."""
    size, out = 0, []
    for i in items:
        size += len(json.dumps(i, ensure_ascii=False).encode()) + 2
        if size > ROOM_FOR:
            break
        out.append(i)
    return out, len(items) - len(out)


class Hue:
    def __init__(self, m, bridge=None, changes=None):
        self.m = m
        self.bridge = bridge or H.Bridge(H.Pairing(m.shared, os.path.join(m.state_dir, 'bridge.json')), 'hue')
        self.changes = changes or B.Changes(self.bridge)
        self.tools()

    def house(self):
        return B.House(self.bridge.call('GET', '/clip/v2/resource'))

    def alarms(self):
        """The lights the alarm clock uses for its sunrise, when that module is on this Pi and shares them."""
        try:
            ids = (self.m.shared.get('tc.alarm/lights') or {}).get('ids')
            return {i for i in ids if isinstance(i, str)} if isinstance(ids, list) else set()
        except (dm.IPCError, OSError):
            return set()

    def note(self, house, ids):
        """What to say when a change reaches the alarm's lights."""
        names = [l['name'] for l in house.lights() if l['id'] in set(ids) & self.alarms()]
        if not names:
            return []
        return [f'The alarm clock uses {", ".join(names)} for its sunrise. A light that\'s already on, or that somebody changes during the sunrise, is left alone, so turn it off again before the alarm.']

    def tools(self):
        def tool(action, about, args=None, ttl=30):
            return lambda fn: self.m.tool(action, about, args, ttl)(answers(fn))

        @tool('status', 'Whether a Hue bridge is paired and answering, and what\'s on it. Start here.', ttl=30)
        def status(a):
            b = self.bridge
            if not b.paired:
                if b.pairing():
                    return {'bridge': 'waiting for its button', 'next': 'Someone presses the round button on the Hue bridge.', **({'problem': b.pair_error} if b.pair_error else {})}
                return {'bridge': 'not paired', 'next': str(b.trouble or b.pair_error or 'hue.pair, then someone presses the round button on the Hue bridge.')}
            h = self.house()
            lights = h.lights()
            away = [l['name'] for l in lights if l['unreachable']]
            return {'bridge': 'paired', 'lights': len(lights), 'lights_on': sum(l['on'] for l in lights), 'rooms': [g['name'] for g in h.groups() if g['kind'] == 'room'][:60],
                    'scenes': len(h.scenes()), 'sensors': len(h.sensors()), 'switches': len(h.switches()),
                    **({'unreachable': away[:30], 'about_unreachable': 'Unplugged, or switched off at the wall.'} if away else {})}

        @tool('pair', 'Pair with the owner\'s Hue bridge. If this Pi is paired with it already, by this module or the alarm clock, that\'s used and nobody presses anything. If the answer is waiting, have someone press the round button on the bridge within 5 minutes; hue.status says when it\'s paired.',
              {'address': {'type': 'string', 'description': 'The bridge\'s address on the home network, only if it isn\'t found by itself.', 'maxLength': 15}})
        def pair(a):
            if self.bridge.paired and not a.get('address'):
                try:
                    self.bridge.call('GET', '/clip/v2/resource/bridge')
                    return {'state': 'already paired'}
                except H.HueError as e:
                    if e.code != 'unpaired':
                        raise
            self.bridge.pair(a.get('address'))
            return {'state': 'waiting', 'seconds': 300, 'next': 'Ask them to press the round button on the Hue bridge, then call hue.status.'}

        @tool('list', 'What\'s there and how it is now. Without a kind: the rooms and zones, each with its lights. With one: more about each.',
              {'kind': {'type': 'string', 'description': 'light (color, white in kelvin, effects), room, zone, scene, sensor (motion, temperature in Celsius, light in lux, doors) or switch.', 'enum': list(KINDS)},
               'room': {'type': 'string', 'description': 'Only what\'s in this room or zone, by name.', 'maxLength': 60}})
        def list_(a):
            kind = a.get('kind')
            if kind is not None and kind not in KINDS:
                raise B.Bad(f'kind is one of {", ".join(KINDS)}.')
            h, alarm = self.house(), self.alarms()
            lights = {l['id']: l for l in h.lights()}
            groups = h.groups()
            only = B.pick(groups, a['room'], 'room or zone') if a.get('room') else None
            brief = lambda l: B.drop({'name': l['name'], 'on': l['on'], 'brightness': l['brightness'], 'unreachable': l['unreachable'], 'alarm_clock': True if l['id'] in alarm else None})
            if kind in (None, 'room', 'zone'):
                items = [{'kind': g['kind'], **B.drop({k: g[k] for k in ('id', 'name', 'on', 'brightness')}), 'lights': [brief(lights[i]) for i in g['lights']]}
                         for g in groups if kind in (None, g['kind']) and (not only or g['id'] == only['id'])]
                if not only and kind is None:
                    alone = [brief(l) for l in lights.values() if not l['room']]
                    items += [{'kind': 'in no room', 'lights': alone}] if alone else []
            elif kind == 'light':
                items = [B.drop({**l, 'effects': l['effects'] or None, 'alarm_clock': True if l['id'] in alarm else None})
                         for l in lights.values() if not only or l['id'] in only['lights']]
            elif kind == 'scene':
                items = [B.drop({**s, 'lights': len(s['lights'])}) for s in h.scenes() if not only or s['room'] == only['name']]
            else:
                items = [t for t in (h.sensors() if kind == 'sensor' else h.switches()) if not only or t.get('room') == only['name']]
            items, more = fit(items)
            return {'items': items, **({'left_out': more, 'next': 'There\'s more than one answer holds: ask for one room, or one kind.'} if more else {})}

        @tool('set', 'Change a light, or a whole room or zone. Only what you give changes; brightness, color, white and effect also turn it on.',
              {'target': {'type': 'string', 'description': 'Its name or id from hue.list, like "Kitchen" or "Desk lamp".', 'required': True, 'maxLength': 80},
               'on': {'type': 'boolean', 'description': 'true or false.'},
               'brightness': {'type': 'number', 'description': '1-100.', 'min': 1, 'max': 100},
               'color': {'type': 'string', 'description': 'Like "#ff8800".', 'maxLength': 7},
               'white': {'type': 'number', 'description': 'A white, in kelvin: 2200 candle, 2700 warm, 4000 neutral, 6500 cool.', 'min': B.WHITE[0], 'max': B.WHITE[1]},
               'effect': {'type': 'string', 'description': 'One light only: an effect it has (hue.list kind light), like candle or fire. none ends it.', 'maxLength': 30},
               'seconds': {'type': 'number', 'description': 'How long the change takes, 0-3600. Left out: the usual quick fade.', 'min': 0, 'max': B.MAX_FADE_S}})
        def set_(a):
            h = self.house()
            lights = h.lights()
            groups = [g for g in h.groups() if g['lights'] and g['all']]
            named = {g['name'].strip().lower() for g in groups}
            want = str(a.get('target') or '').strip().lower()
            # A light called like its room: the room is meant, unless the id says otherwise.
            t = B.pick(groups + ([l for l in lights if l['name'].strip().lower() not in named or l['id'] == want]), a.get('target'), 'light, room or zone')
            group = 'kind' in t
            there = [l for l in lights if l['id'] in t['lights']] if group else [t]
            body, notes = B.body_for(a, there)
            if a.get('effect') is not None:
                if group:
                    raise B.Bad('An effect is for one light at a time.')
                e = str(a['effect']).strip().lower()
                if e != 'none' and e not in t['effects']:
                    raise B.Bad(f'"{t["name"]}" ' + (f'has these effects: {", ".join(t["effects"])}.' if t['effects'] else 'has no effects.'))
                body['effects'] = {'effect': 'no_effect' if e == 'none' else e}
            away = [l['name'] for l in there if l['unreachable']]
            if len(away) == len(there):
                raise dm.ToolError('unreachable', f'The bridge can\'t reach {"any light in " if group else ""}"{t["name"]}": unplugged, or switched off at the wall.')
            warned = self.changes.send('group' if group else 'light', f'/clip/v2/resource/{"grouped_light" if group else "light"}/{H.light_id(t["all"] if group else t["id"])}', body)
            if away:
                notes.append(f'Not reached: {", ".join(away[:10])} (unplugged, or switched off at the wall).')
            if warned:
                notes.append(f'The bridge says: {warned}')
            if a.get('on') is not False:   # off is how the alarm wants it
                notes += self.note(h, [l['id'] for l in there])
            return {'changed': t['name'], 'kind': t.get('kind', 'light'), **({'lights': len(there) - len(away)} if group else {}), **({'notes': notes} if notes else {})}

        @tool('scene', 'Turn on a scene saved in the Hue app. hue.list kind scene has them.',
              {'scene': {'type': 'string', 'description': 'Its name or id.', 'required': True, 'maxLength': 80},
               'room': {'type': 'string', 'description': 'The scene\'s room or zone, when several have one by that name.', 'maxLength': 60},
               'seconds': {'type': 'number', 'description': 'How long the change takes, 0-3600.', 'min': 0, 'max': B.MAX_FADE_S}})
        def scene(a):
            h = self.house()
            s = B.pick(h.scenes(), a.get('scene'), 'scene', a.get('room'))
            if a.get('room') and (s['room'] or '').strip().lower() != str(a['room']).strip().lower():
                raise B.Bad(f'"{s["name"]}" is in {s["room"] or "no room"}, not "{a["room"]}".')
            recall = {'action': 'active', **({'duration': int(B.number(a['seconds'], 0, B.MAX_FADE_S, 'seconds') * 1000)} if a.get('seconds') is not None else {})}
            warned = self.changes.send('group', f'/clip/v2/resource/scene/{H.light_id(s["id"])}', {'recall': recall})
            notes = ([f'The bridge says: {warned}'] if warned else []) + self.note(h, s['lights'])
            return {'scene': s['name'], 'room': s['room'], **({'notes': notes} if notes else {})}

    def card(self):
        if not self.bridge.pairing():
            return None
        return {'job': f'pair.{int(self.bridge.pairing_until)}', 'phase': 'running', 'title': 'Hue bridge', 'state': 'Press the round button',
                'note': 'It\'s on top of your Hue bridge. This Pi pairs with it within a few seconds.', 'brightness': 100}


def main(m=None, **parts):
    m = m or dm.Module(folder=HERE)
    h = Hue(m, **parts)
    m.status = h.card
    return m, h


if __name__ == '__main__':
    m, h = main()
    m.serve()
