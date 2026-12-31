"""Tests for the Hue module: what it makes of a bridge's records, the changes it sends, and the pairing it shares with the
alarm clock. A made-up bridge; no lights or network. Run: python3 -m unittest discover -s modules/hue/test"""
import copy, json, os, sys, tempfile, time, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import device_module as dm, device_registry as dr, house as B, hue as H, main as M

dm.log = quiet = lambda *a: None
CERT, KEY = 'c' * 64, 'KEY-0123456789'
PAIRING = {'v': 1, 'ip': '192.168.1.5', 'key': KEY, 'cert': CERT, 'id': 'abc'}
uid = lambda n: f'00000000-0000-4000-8000-{n:012x}'
LAMP, PLUG, SPOT, FAR = uid(1), uid(2), uid(3), uid(4)
ref = lambda t, i: {'rid': i, 'rtype': t}


def light(i, name, dev, on=False, **more):
    return [{'type': 'light', 'id': i, 'owner': ref('device', dev), 'metadata': {'name': name}, 'on': {'on': on}, **more},
            {'type': 'device', 'id': dev, 'metadata': {'name': name}}]


def group(kind, i, name, children, lit, on=False):
    return [{'type': kind, 'id': i, 'metadata': {'name': name}, 'children': children, 'services': [ref('grouped_light', lit)]},
            {'type': 'grouped_light', 'id': lit, 'on': {'on': on}, 'dimming': {'brightness': 40.0 if on else 0.0}}]


def home():
    color = {'dimming': {'brightness': 50.0}, 'color': {'xy': {'x': 0.5, 'y': 0.4}}, 'color_temperature': {'mirek': None, 'mirek_valid': False},
             'effects': {'status': 'no_effect', 'effect_values': ['no_effect', 'candle', 'fire']}}
    return [
        *light(LAMP, 'Lamp', uid(11), True, **copy.deepcopy(color)), *light(PLUG, 'Fan plug', uid(12)),
        *light(SPOT, 'Spot', uid(13), True, dimming={'brightness': 20.0}, color_temperature={'mirek': 370, 'mirek_valid': True}),
        *light(FAR, 'Porch', uid(14), dimming={'brightness': 0.0}),
        {'type': 'zigbee_connectivity', 'id': uid(24), 'owner': ref('device', uid(14)), 'status': 'connectivity_issue'},
        *group('room', uid(31), 'Den', [ref('device', uid(11)), ref('device', uid(12)), ref('device', uid(15))], uid(41), True),
        *group('room', uid(32), 'Hall', [ref('device', uid(13))], uid(42)),
        *group('room', uid(34), 'Outside', [ref('device', uid(14))], uid(44)),
        *group('zone', uid(33), 'Downstairs', [ref('light', LAMP), ref('light', SPOT), ref('light', FAR)], uid(43)),
        {'type': 'scene', 'id': uid(51), 'metadata': {'name': 'Relax'}, 'group': ref('room', uid(31)), 'status': {'active': 'static'},
         'actions': [{'target': ref('light', LAMP)}]},
        {'type': 'scene', 'id': uid(52), 'metadata': {'name': 'Relax'}, 'group': ref('room', uid(32)), 'status': {'active': 'inactive'},
         'actions': [{'target': ref('light', SPOT)}]},
        {'type': 'device', 'id': uid(15), 'metadata': {'name': 'Den motion'}},
        {'type': 'motion', 'id': uid(61), 'owner': ref('device', uid(15)), 'enabled': True, 'motion': {'motion': True, 'motion_report': {'changed': '2026-12-28T19:00:00Z', 'motion': True}}},
        {'type': 'temperature', 'id': uid(62), 'owner': ref('device', uid(15)), 'enabled': True, 'temperature': {'temperature': 20.46}},
        {'type': 'light_level', 'id': uid(63), 'owner': ref('device', uid(15)), 'enabled': True, 'light': {'light_level': 20001}},
        {'type': 'device_power', 'id': uid(64), 'owner': ref('device', uid(15)), 'power_state': {'battery_level': 88}},
        {'type': 'device', 'id': uid(16), 'metadata': {'name': 'Dimmer'}},
        *({'type': 'button', 'id': uid(70 + n), 'owner': ref('device', uid(16)), 'metadata': {'control_id': n},
           'button': {'button_report': {'updated': f'2026-12-28T1{n}:00:00Z', 'event': 'short_release'}}} for n in (1, 2)),
        {'type': 'something_new', 'id': uid(99)},
    ]


class Shared(dm.Shared):
    """A module's side of a real registry, without the sockets. down: nobody answers."""
    down = False

    def __init__(self, reg, name):
        super().__init__(types.SimpleNamespace(name=name))
        self.reg, self.user = reg, 'dm-' + name

    def _ask(self, op, **a):
        if self.down:
            raise dm.IPCError('unavailable', 'registry.sock can\'t be reached.')
        return self.reg.handle({'op': op, **a}, [], self.user)['value']


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.reg = dr.Registry(os.path.join(self.dir, 'registry'), signed=lambda n: {'by': 'kyle'}, log=quiet)
        self.alarm = Shared(self.reg, 'alarm')
        self.records, self.sent, self.button, self.errors = home(), [], False, []
        self.alarm.define(H.ITEM, level='signed', secret=True)
        self.start()

    def start(self, paired=True):
        if paired:
            self.alarm.set(H.ITEM, PAIRING)
        m = dm.Module(folder=os.path.join(HERE, '..'), state=self.dir)
        m.shared = Shared(self.reg, 'hue')
        bridge = H.Bridge(H.Pairing(m.shared, os.path.join(self.dir, 'bridge.json'), log=quiet), 'hue', ask=self.answer, find=lambda: ['192.168.1.5'],
                          sleep=lambda s: time.sleep(0.001))
        self.slept = []
        self.m, self.h = M.main(m, bridge=bridge, changes=B.Changes(bridge, sleep=self.slept.append, now=lambda: 0))

    def answer(self, ip, method, path, body=None, key=None, pin=None, timeout=5):
        if path == '/api':
            return 200, [{'success': {'username': KEY}} if self.button else {'error': {'type': 101}}], CERT
        if path == '/api/config':
            return 200, {'bridgeid': 'ABC'}, CERT
        if key != KEY:
            return 403, None, CERT
        if method == 'PUT':
            self.sent.append((path.replace('/clip/v2/resource/', ''), body))
            return 200, {'data': [], 'errors': self.errors}, CERT
        return 200, {'data': copy.deepcopy(self.records), 'errors': []}, CERT

    def call(self, action, **args):
        return self.m.handle({'op': 'run', 'action': action, 'args': args}, [], 'kyle-helper')

    def ok(self, action, **args):
        a = self.call(action, **args)
        self.assertTrue(a['ok'], a)
        self.assertLessEqual(len(json.dumps(a['value'], ensure_ascii=False).encode()), dm.MAX_ANSWER)
        self.assertNotIn(KEY, json.dumps(a))
        return a['value']

    def no(self, action, words, **args):
        n = len(self.sent)
        a = self.call(action, **args)
        self.assertFalse(a['ok'], a)
        self.assertIn(words, a['error'])
        self.assertEqual(len(self.sent), n)


class Pairing(Base):
    def test_the_alarms_pairing_is_used_with_no_button(self):
        self.assertEqual(self.ok('pair'), {'state': 'already paired'})
        s = self.ok('status')
        self.assertEqual((s['bridge'], s['lights'], s['lights_on'], s['rooms'], s['unreachable']), ('paired', 4, 2, ['Den', 'Hall', 'Outside'], ['Porch']))

    def test_paired_here_the_alarm_has_it_too(self):
        self.alarm.delete(H.ITEM)
        self.start(paired=False)
        self.assertEqual(self.ok('status')['bridge'], 'not paired')
        self.no('list', 'hue.pair')
        self.assertEqual(self.ok('pair')['state'], 'waiting')
        self.assertEqual(self.ok('status')['bridge'], 'waiting for its button')
        self.assertEqual(self.m.status()['title'], 'Hue bridge')
        self.button = True
        for _ in range(400):
            if self.h.bridge.paired:
                break
            time.sleep(0.005)
        self.assertEqual(self.ok('status')['bridge'], 'paired')
        self.assertEqual(self.alarm.get(H.ITEM), PAIRING)
        self.assertIsNone(self.m.status())

    def test_the_registry_is_away(self):
        self.m.shared.down = True
        self.ok('list')
        self.ok('set', target='Lamp', on=False)


class Reading(Base):
    def items(self, **a):
        return self.ok('list', **a)['items']

    def test_rooms_with_their_lights(self):
        got = self.items()
        self.assertEqual([(g['kind'], g['name']) for g in got], [('room', 'Den'), ('room', 'Hall'), ('room', 'Outside'), ('zone', 'Downstairs')])
        self.assertEqual(sorted(l['name'] for l in got[0]['lights']), ['Fan plug', 'Lamp'])
        self.assertEqual((got[0]['on'], got[0]['brightness'], got[1]['on']), (True, 40.0, False))
        self.assertEqual(sorted(l['name'] for l in got[3]['lights']), ['Lamp', 'Porch', 'Spot'])
        self.assertEqual(len(self.items(kind='zone')), 1)

    def test_lights(self):
        l = {x['name']: x for x in self.items(kind='light')}
        self.assertEqual((l['Lamp']['room'], l['Lamp']['brightness'], l['Lamp']['effects']), ('Den', 50.0, ['candle', 'fire']))
        self.assertTrue(l['Lamp']['color'].startswith('#ff'))
        self.assertEqual((l['Spot']['white'], 'color' in l['Spot'], l['Fan plug']['can'], l['Porch']['unreachable']), (2703, False, [], True))
        self.assertEqual([x['name'] for x in self.items(kind='light', room='hall')], ['Spot'])

    def test_sensors_switches_scenes(self):
        self.assertEqual(self.items(kind='sensor'), [{'name': 'Den motion', 'room': 'Den', 'motion': True, 'motion_changed': '2026-12-28T19:00:00Z',
                                                      'temperature_c': 20.5, 'lux': 100.0, 'battery': 88}])
        self.assertEqual(self.items(kind='switch'), [{'name': 'Dimmer', 'buttons': 2, 'last_used': '2026-12-28T12:00:00Z', 'last': 'button 2: short_release'}])
        self.assertEqual([(s['room'], s.get('on')) for s in self.items(kind='scene')], [('Den', True), ('Hall', None)])
        self.no('list', 'room or zone', room='Attic')
        self.no('list', 'kind is', kind='wall')

    def test_a_big_home_fits(self):
        for n in range(200):
            self.records += light(uid(1000 + n), f'Ceiling light number {n}', uid(3000 + n), True, dimming={'brightness': 50.0})
        self.assertGreater(self.ok('list', kind='light')['left_out'], 50)
        self.ok('list')
        self.ok('status')

    def test_a_bridge_with_nothing_on_it(self):
        self.records = []
        self.assertEqual(self.items(), [])
        for k in M.KINDS:
            self.assertEqual(self.items(kind=k), [])
        self.assertEqual(self.ok('status')['lights'], 0)


class Changing(Base):
    def test_a_light(self):
        self.ok('set', target='lamp', brightness=30, color='#ff0000', seconds=2)
        self.assertEqual(self.sent.pop(), ('light/' + LAMP, {'on': {'on': True}, 'dimming': {'brightness': 30}, 'color': {'xy': {'x': 0.6401, 'y': 0.33}}, 'dynamics': {'duration': 2000}}))
        self.ok('set', target=SPOT, white=2700)
        self.assertEqual(self.sent.pop(), ('light/' + SPOT, {'on': {'on': True}, 'color_temperature': {'mirek': 370}}))
        self.ok('set', target='Lamp', on=False)
        self.assertEqual(self.sent.pop(), ('light/' + LAMP, {'on': {'on': False}}))
        self.ok('set', target='Lamp', effect='candle')
        self.assertEqual(self.sent.pop()[1]['effects'], {'effect': 'candle'})
        self.ok('set', target='Lamp', effect='none')
        self.assertEqual(self.sent.pop()[1]['effects'], {'effect': 'no_effect'})

    def test_a_room_is_one_message(self):
        a = self.ok('set', target='Den', brightness=20)
        self.assertEqual(self.sent, [('grouped_light/' + uid(41), {'on': {'on': True}, 'dimming': {'brightness': 20}})])
        self.assertEqual((a['kind'], a['lights']), ('room', 2))
        self.assertIn('Fan plug can\'t show a brightness', a['notes'][0])
        self.assertIn('Not reached: Porch', self.ok('set', target='Downstairs', on=True)['notes'][0])

    def test_what_it_refuses(self):
        self.no('set', 'Say what', target='Lamp')
        self.no('set', 'Close: Lamp', target='Lam', on=True)
        self.no('set', 'no light, room or zone', target='', on=True)
        self.no('set', 'color or white', target='Lamp', color='#ffffff', white=3000)
        self.no('set', 'goes alone', target='Lamp', on=False, brightness=5)
        self.no('set', 'can\'t show color', target='Spot', color='#00ff00')
        self.no('set', 'It can\'t show color', target='Hall', color='#00ff00')
        self.records += light(uid(7), 'Second plug', uid(19)) + group('zone', uid(35), 'Plugs', [ref('light', PLUG), ref('light', uid(7))], uid(45))
        self.no('set', 'None of its lights', target='Plugs', color='#00ff00')
        self.no('set', 'like "#ff8800"', target='Lamp', color='red')
        self.no('set', 'isn\'t a color', target='Lamp', color='#000000')
        self.no('set', 'candle, fire', target='Lamp', effect='disco')
        self.no('set', 'one light at a time', target='Den', effect='candle')
        self.no('set', 'can\'t reach', target='Porch', on=True)
        for bad in ({'brightness': 0}, {'brightness': 'high'}, {'white': 900}, {'on': True, 'seconds': -1}, {'on': 'yes'}):
            self.no('set', '', target='Lamp', **bad)

    def test_the_same_name_twice(self):
        self.records += light(uid(5), 'Lamp', uid(17), dimming={'brightness': 0.0})
        self.no('set', 'Use the id', target='Lamp', on=True)
        self.ok('set', target=LAMP, on=True)
        self.records += light(uid(6), 'Den', uid(18))
        self.assertEqual(self.ok('set', target='Den', on=False)['kind'], 'room')
        self.assertEqual(self.ok('set', target=uid(6), on=False)['kind'], 'light')

    def test_scenes(self):
        self.no('scene', 'Use the id', scene='Relax')
        self.assertEqual(self.ok('scene', scene='relax', room='hall', seconds=3)['room'], 'Hall')
        self.assertEqual(self.sent.pop(), ('scene/' + uid(52), {'recall': {'action': 'active', 'duration': 3000}}))
        self.no('scene', 'no scene', scene='Party')
        self.no('scene', 'Use the id', scene='Relax', room='Attic')

    def test_the_alarms_lights_are_marked(self):
        self.alarm.define('lights', level='signed')
        self.alarm.set('lights', {'ids': [LAMP]})
        self.assertEqual([l['name'] for l in self.ok('list', kind='light')['items'] if l.get('alarm_clock')], ['Lamp'])
        self.assertIn('alarm clock uses Lamp', self.ok('set', target='Den', on=True)['notes'][-1])
        self.assertIn('alarm clock', self.ok('scene', scene=uid(51))['notes'][0])
        self.assertNotIn('notes', self.ok('set', target='Lamp', on=False))
        self.assertNotIn('notes', self.ok('set', target='Spot', on=True))

    def test_not_faster_than_the_bridge(self):
        for _ in range(3):
            self.ok('set', target='Lamp', on=True)
        self.ok('set', target='Den', on=True)
        self.ok('set', target='Lamp', on=True)
        self.assertEqual(self.slept, [0.1, 0.1, 0.1, 1.0])

    def test_what_the_bridge_says_is_passed_on(self):
        self.errors = [{'description': 'device (light) is "soft off"'}]
        self.assertIn('soft off', self.ok('set', target='Lamp', on=True)['notes'][0])

    def test_what_kyle_takes(self):
        v = self.m.handle({'op': 'hello'}, [], 'kyle-helper')['value']
        self.assertEqual([t['name'] for t in v['tools']], ['hue.status', 'hue.pair', 'hue.list', 'hue.set', 'hue.scene'])
        for t in v['tools']:
            self.assertLessEqual(len(t['about']), 500)
            for a in (t.get('args') or {}).values():
                self.assertLessEqual(len(a['description']), 300)

    def test_colors_there_and_back(self):
        for c in ('#ff0000', '#00ff00', '#ffff00', '#ffffff'):
            x, y = B.xy_of(c)
            back = B.hex_of({'x': x, 'y': y})
            self.assertTrue(all(abs(int(c[i:i + 2], 16) - int(back[i:i + 2], 16)) <= 6 for i in (1, 3, 5)), (c, back))


if __name__ == '__main__':
    unittest.main()
