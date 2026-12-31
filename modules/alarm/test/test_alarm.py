"""Tests for the alarm clock: the schedule, routines, what the engine does over a night, the lights on a made-up bridge,
the sound, and the tools as an AI calls them. No light, speaker or network. Run: python3 -m unittest discover -s modules/alarm/test"""
import array, datetime, json, os, shutil, sys, tempfile, threading, time, types, unittest, wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
os.environ['TZ'] = 'America/New_York'
time.tzset()
import device_module as dm, device_registry as dr, engine as E, hue as H, lamps as L, main as M, routine as R, schedule as SC, sound as S

dm.log = lambda *a: None
SOUNDS = {'soft', 'chime', 'alert', 'yellowstone dawn', 'english dawn'}
A, B = '00000000-0000-4000-8000-00000000000a', '00000000-0000-4000-8000-00000000000b'
at = lambda s: datetime.datetime.strptime(s, '%Y-%m-%d %H:%M').timestamp()
MONDAY = '2027-03-01'  # an ordinary week
quiet = lambda *a: None


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Search(unittest.TestCase):
    """Finding the bridge: answers only, and only from something that says it's a bridge."""
    def test_only_a_bridge_that_answers(self):
        name = b'\x04_hue\x04_tcp\x05local\0'
        ask, answer = b'\0\0\0\0' + b'\0' * 8 + name, b'\0\0\x84\0' + b'\0' * 8 + name

        class Net:
            heard = [(ask, '192.168.1.9'), (answer, '192.168.1.35'), (b'\0', '192.168.1.36'), (answer, '192.168.1.35'), (answer, '192.168.1.20')]
            sent, closed = [], False
            def settimeout(self, s): pass
            def sendto(self, data, to): self.sent.append(to)
            def recvfrom(self, n):
                if not self.heard:
                    raise H.socket.timeout()
                d, ip = self.heard.pop(0)
                return d, (ip, 5353)
            def close(self): self.closed = True
        net, asked = Net(), []
        self.assertEqual(H.discover(1, lambda: net, lambda ip: asked.append(ip) or ip == '192.168.1.20'), ['192.168.1.20'])
        self.assertEqual(asked, ['192.168.1.35', '192.168.1.20'])
        self.assertEqual((net.sent, net.closed), ([H.MDNS], True))
        self.assertEqual(H.discover(0.01, Net, lambda ip: False), [])


class FakeBridge:
    """Two color lights, off. What was sent is kept; a fade ends at once."""
    def __init__(self):
        self.saved, self.paired, self.pair_error, self.warning, self.pairing_until = {}, True, None, None, 0
        self.state = {i: {'on': False, 'brightness': 0.0, 'color': True, 'xy': None, 'white': True, 'low': 0.2} for i in (A, B)}
        self.sent, self.down = [], False

    def pairing(self):
        return False

    def call(self, *a):
        return []

    def lights(self):
        if self.down:
            raise H.HueError('offline', 'The Hue bridge isn\'t answering.')
        return [{'id': i, 'name': n, 'room': 'Den', 'color': True, 'white': True, 'on': self.state[i]['on'], 'brightness': 0, 'dims': True, 'reachable': True}
                for i, n in ((A, 'Lamp A'), (B, 'Lamp B'))]

    def light(self, i):
        if self.down:
            raise H.HueError('offline', 'The Hue bridge isn\'t answering.')
        return dict(self.state[i])

    def set(self, i, on=True, brightness=None, xy=None, mirek=None, ms=0):
        if self.down:
            raise H.HueError('offline', 'The Hue bridge isn\'t answering.')
        self.sent.append((i, on, brightness, ms))
        self.state[i].update(on=on, brightness=brightness if on and brightness is not None else self.state[i]['brightness'])


class FakePlayer:
    def __init__(self):
        self.want, self.error, self.heard_at = {}, None, 0

    def play(self, slot, sound, volume):
        self.want[slot] = (sound, volume)

    def stop(self, slot=None):
        self.want.clear() if slot is None else self.want.pop(slot, None)

    @property
    def playing(self):
        return bool(self.want)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = lambda f: os.path.join(self.dir, f)

    def schedule(self, **week):
        s = SC.Schedule(self.path('schedule.json'), dm.private_write, R.DEFAULT_NAME)
        if week:
            s.set_week(week, {R.DEFAULT_NAME, 'Slow'})
        return s


class Schedule(Base):
    def times(self, s, day=MONDAY, n=7):
        return [(d['time'], d['why']) for d in s.upcoming(SC.parse_date(day), n)]

    def test_seven_separate_days(self):
        s = self.schedule(mon='06:30', tue='6:30 am', wed='7:15 AM', sat={'time': '09:00', 'routine': 'Slow'})
        self.assertEqual([t for t, _ in self.times(s)], ['06:30', '06:30', '07:15', None, None, '09:00', None])
        s.set_week({'wed': None}, {R.DEFAULT_NAME, 'Slow'})
        self.assertEqual([t for t, _ in self.times(s)], ['06:30', '06:30', None, None, None, '09:00', None])
        self.assertEqual(s.week['sat']['routine'], 'Slow')

    def test_one_date_wins_then_is_over(self):
        s = self.schedule(**{d: '06:30' for d in SC.DAYS})
        today = SC.parse_date(MONDAY)
        s.set_date('2027-03-03', None, {R.DEFAULT_NAME}, today)
        s.set_date('2027-03-04', {'time': '05:45'}, {R.DEFAULT_NAME}, today)
        self.assertEqual(self.times(s)[1:5], [('06:30', 'weekly'), (None, 'skipped for this date'), ('05:45', 'changed for this date'), ('06:30', 'weekly')])
        self.assertEqual(self.times(s, '2027-03-08'), [('06:30', 'weekly')] * 7)
        s.clear_date('2027-03-03')
        self.assertEqual(self.times(s)[2], ('06:30', 'weekly'))

    def test_holidays_and_ringing_on_one_anyway(self):
        s = self.schedule(**{d: '06:30' for d in SC.DAYS})
        self.assertEqual(self.times(s, '2027-09-06', 1)[0][0], '06:30')
        s.set_holidays(on=True)
        self.assertEqual(self.times(s, '2027-09-06', 1)[0], (None, 'holiday: Labor Day'))
        s.set_date('2027-09-06', {}, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.assertEqual(self.times(s, '2027-09-06', 1)[0][0], '06:30')
        s.set_holidays(add=['day after thanksgiving'], remove=['Christmas Day'])
        self.assertEqual(self.times(s, '2027-11-25', 2), [(None, 'holiday: Thanksgiving'), (None, 'holiday: Day after Thanksgiving')])
        self.assertEqual(self.times(s, '2027-12-24', 1)[0][0], '06:30')

    def test_the_dates_of_holidays(self):
        d = lambda n, y: [x.isoformat() for x in SC.holiday_dates(n, y)]
        self.assertEqual(d('Memorial Day', 2027), ['2027-05-31'])
        self.assertEqual(d('Independence Day', 2027), ['2027-07-04', '2027-07-05'])
        self.assertEqual(d('Thanksgiving', 2026), ['2026-11-26'])
        self.assertEqual(d("New Year's Day", 2028), ['2028-01-01', '2027-12-31'])
        s = self.schedule(fri='06:30')
        s.set_holidays(on=True)
        self.assertEqual(self.times(s, '2027-12-31', 1)[0], (None, "holiday: New Year's Day"))

    def test_a_bad_change_changes_nothing(self):
        s = self.schedule(mon='06:30')
        for bad in ({'mon': '07:00', 'tue': '25:00'}, {'mon': '07:00', 'someday': '06:00'}, {'mon': {'time': '07:00', 'routine': 'None such'}}, {}, 'mon', {'tue': '6'}, {'tue': {}}):
            with self.assertRaises(SC.Bad, msg=repr(bad)):
                s.set_week(bad, {R.DEFAULT_NAME})
        self.assertEqual(s.week['mon']['time'], '06:30')
        for bad in ('2027-02-30', '3/3/2027', '2027-02-01'):
            with self.assertRaises(SC.Bad):
                s.set_date(bad, None, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))

    def test_kept_over_a_restart(self):
        s = self.schedule(mon='06:30')
        s.set_date('2027-03-08', None, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        s.set_holidays(on=True)
        t = self.schedule()
        self.assertEqual((t.week, t.dates, t.holidays), (s.week, s.dates, s.holidays))

    def test_the_night_the_clocks_change(self):
        s = self.schedule(sun='06:30')
        self.assertEqual(datetime.datetime.fromtimestamp(s.near(at('2027-03-13 20:00'), ahead=2)[-1][0]).strftime('%d %H:%M'), '14 06:30')


class Routine(unittest.TestCase):
    def test_the_guides_examples_are_right(self):
        n = 0
        for line in R.GUIDE.split('\n'):
            if line.startswith('Example'):
                R.check(json.loads(line[line.index('{'):]), SOUNDS)
                n += 1
        R.check(json.loads(R.GUIDE[R.GUIDE.index('{'):R.GUIDE.index('\n}\n') + 2]), SOUNDS)
        self.assertEqual(n, 2)
        self.assertEqual(R.check(R.DEFAULT, SOUNDS), R.DEFAULT)
        self.assertLess(len(R.GUIDE), 12000)

    def test_refused(self):
        ok = json.loads(json.dumps(R.DEFAULT))
        def bad(**over):
            with self.assertRaises(R.Bad, msg=repr(over)):
                R.check({**ok, **over}, SOUNDS)
        bad(sound=[])
        bad(sound=[{'minute': 20, 'sound': 'chime', 'volume': 10}])
        bad(sound=[{'minute': 20, 'sound': 'rooster', 'volume': 100}])
        bad(minutes=500)
        bad(minutes=10)  # its points now lie outside
        bad(light=[{'minute': 5, 'brightness': 1, 'color': 'red'}, {'minute': 5, 'brightness': 2, 'color': 'red'}])
        bad(light=[{'minute': 0, 'brightness': 1, 'color': 'mauve'}])
        bad(light=[{'minute': 0, 'brightness': float('nan'), 'color': 'red'}])
        bad(extra=1)
        bad(if_not_stopped={'after_minutes': 60})

    def test_the_default_rises_for_20_minutes_and_the_birds_come_at_10(self):
        self.assertEqual(R.DEFAULT['minutes'], 20)
        self.assertEqual(R.light_at(R.DEFAULT, 0)[0], 1)
        self.assertLess(R.light_at(R.DEFAULT, 4)[0], 3)
        self.assertEqual(R.light_at(R.DEFAULT, 20)[0], 80)
        self.assertIsNone(R.sound_at(R.DEFAULT, 9.9))
        self.assertEqual(R.sound_at(R.DEFAULT, 10), ('yellowstone dawn', 3))
        self.assertEqual(R.sound_at(R.DEFAULT, 20)[1], 60)
        vols = [R.sound_at(R.DEFAULT, 10 + m / 4)[1] for m in range(41)]
        self.assertEqual(vols, sorted(vols))
        self.assertLess(max(b - a for a, b in zip(vols, vols[1:])), 2)  # a slow, even rise
        self.assertEqual(R.DEFAULT['if_not_stopped']['sound'], 'soft')
        levels = [R.light_at(R.DEFAULT, m / 4)[0] for m in range(81)]
        self.assertEqual(levels, sorted(levels))
        self.assertLess(max(b / a for a, b in zip(levels, levels[1:])), 1.2)  # no jump between two fades


class Night(Base):
    """The engine over a night, second by second where it matters."""
    def setUp(self):
        super().setUp()
        self.clock = Clock(at('2027-03-01 22:00'))
        self.bridge, self.player, self.notices, self.plugged = FakeBridge(), FakePlayer(), [], True
        self.settings = {**E.SETTINGS, 'lights': [A]}
        self.sched = self.schedule(tue='06:30')
        self.routines = R.Routines(self.path('routines.json'), dm.private_write)
        self.start()

    def start(self):
        """As after a restart: everything from its files."""
        self.sched = SC.Schedule(self.path('schedule.json'), dm.private_write, R.DEFAULT_NAME)
        self.player.want.clear()
        self.lamps = L.Lamps(self.bridge, log=quiet, now=self.clock)
        self.e = E.Engine(self.sched, self.routines, self.lamps, self.player, self.path('state.json'), dm.private_write, self.settings,
                          notice=lambda *a: self.notices.append(a), find=lambda: {'kind': 'usb'} if self.plugged else None,
                          now=self.clock, ready=lambda: True, log=quiet)
        self.e.lights_off = self.lights_off

    def lights_off(self, seconds, back=False):  # no thread: in order
        self.lamps.fade(self.lamps.take(), int(seconds * 1000), back)

    def run_to(self, when, step=5):
        t = at('2027-03-02 ' + when) if len(when) == 5 else at(when)
        while self.clock.t < t:
            self.clock.t = min(t, self.clock.t + step)
            self.e.tick()
            self.lamps.step()

    def test_a_normal_morning(self):
        self.run_to('06:09', 60)
        self.assertEqual((self.bridge.sent, self.player.want, self.e.card()), ([], {}, None))
        self.run_to('06:11')
        self.assertEqual(self.e.face()['mode'], 'sunrise')
        self.assertLess(self.bridge.state[A]['brightness'], 1.6)
        self.assertEqual(self.player.want, {})
        self.run_to('06:21')
        self.assertLess(self.player.want['main'][1], 10)
        self.run_to('06:30')
        self.assertEqual(self.e.face()['mode'], 'ringing')
        self.assertEqual(self.player.want['main'], ('yellowstone dawn', 42))
        self.assertNotIn('late', self.player.want)
        self.assertAlmostEqual(self.bridge.state[A]['brightness'], 80, delta=1)
        self.run_to('06:34')
        self.assertNotIn('late', self.player.want)
        self.run_to('06:36')
        self.assertEqual(self.player.want['late'][0], 'soft')
        self.assertTrue(self.e.stop())
        self.assertEqual((self.player.want, self.e.face()['mode']), ({}, 'idle'))
        self.run_to('07:05')
        self.assertTrue(self.bridge.state[A]['on'])
        self.run_to('07:07')
        self.assertFalse(self.bridge.state[A]['on'])
        self.assertEqual(self.bridge.sent[-1][3], 300000)
        self.assertEqual({i for i, *_ in self.bridge.sent}, {A})
        self.assertEqual(self.notices, [])
        self.run_to('2027-03-08 22:00', 600)
        self.assertEqual(self.e.face()['next_at'], int(at('2027-03-09 06:30')))

    def test_no_step_ever_jumps(self):
        self.run_to('06:30')
        levels = [b for _, _, b, _ in self.bridge.sent]
        self.assertLess(levels[0], 2)
        self.assertTrue(all(b - a < 5 for a, b in zip(levels, levels[1:])))

    def test_snooze_again_and_again(self):
        self.run_to('06:31')
        for _ in range(5):
            self.assertTrue(self.e.snooze())
            self.assertEqual((self.player.want, self.e.face()['mode']), ({}, 'snoozed'))
            self.assertFalse(self.e.snooze())
            self.run_to(datetime.datetime.fromtimestamp(self.clock.t + 600).strftime('%H:%M'))
            self.assertEqual(self.e.face()['mode'], 'ringing')
            self.assertIn('main', self.player.want)
        self.assertTrue(self.bridge.state[A]['on'])

    def test_nobody_there(self):
        self.run_to('06:59')
        self.assertEqual(self.e.face()['mode'], 'ringing')
        self.run_to('07:01')
        self.assertEqual((self.e.face()['mode'], self.player.want), ('idle', {}))

    def test_up_early_and_staying_in_bed(self):
        self.run_to('06:10')
        self.assertTrue(self.e.stop())
        self.run_to('06:13')
        self.assertAlmostEqual(self.bridge.state[A]['brightness'], 80, delta=1)
        self.assertEqual(self.player.want, {})
        self.run_to('06:32')
        self.assertEqual(self.e.face()['mode'], 'idle')

    def test_staying_in_bed(self):
        self.run_to('06:10')
        self.assertTrue(self.e.stop(dark=True))
        self.assertFalse(self.bridge.state[A]['on'])
        self.assertEqual(self.e.face()['stopped_at'], 0)
        self.run_to('07:00')
        self.assertFalse(self.bridge.state[A]['on'])

    def test_skipped_paused_and_holiday(self):
        self.sched.set_date('2027-03-02', None, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.run_to('07:30', 20)
        self.assertEqual((self.bridge.sent, self.player.want), ([], {}))

    def test_changed_in_the_middle(self):
        self.run_to('06:20')
        was = self.bridge.state[A]['brightness']
        self.sched.set_date('2027-03-02', {'time': '06:40'}, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.e.changed()
        self.run_to('06:21')
        self.assertTrue(self.bridge.state[A]['on'])
        self.assertLess(self.bridge.state[A]['brightness'], was)
        self.sched.set_date('2027-03-02', None, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.e.changed()
        self.run_to('06:23')
        self.assertFalse(self.bridge.state[A]['on'])
        self.assertEqual(self.e.face()['mode'], 'idle')

    def test_set_for_a_time_just_passed(self):
        self.sched.set_date('2027-03-02', {'time': '08:00'}, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.run_to('07:00', 60)
        self.sched.set_date('2027-03-02', {'time': '06:55'}, {R.DEFAULT_NAME}, SC.parse_date(MONDAY))
        self.e.changed()
        self.run_to('07:02')
        self.assertEqual(self.e.face()['mode'], 'idle')

    def test_a_restart_in_the_sunrise(self):
        self.run_to('06:15')
        before = self.bridge.state[A]['brightness']
        n = len(self.bridge.sent)
        self.clock.t += 60
        self.start()
        self.run_to('06:17')
        self.assertGreater(len(self.bridge.sent), n)
        self.assertGreaterEqual(self.bridge.sent[n][3], 10000)
        self.assertLess(self.bridge.sent[n][2] - before, 4)
        self.run_to('06:30')
        self.assertEqual(self.e.face()['mode'], 'ringing')

    def test_a_restart_while_snoozed_and_after_stop(self):
        self.run_to('06:31')
        self.e.snooze()
        self.start()
        self.run_to('06:32')
        self.assertEqual((self.e.face()['mode'], self.player.want), ('snoozed', {}))
        self.run_to('06:41')
        self.assertEqual(self.e.face()['mode'], 'ringing')
        self.e.stop()
        self.start()
        self.run_to('06:50')
        self.assertEqual(self.e.face()['mode'], 'idle')
        self.assertTrue(self.bridge.state[A]['on'])
        self.run_to('07:12')
        self.assertFalse(self.bridge.state[A]['on'])

    def test_a_person_wins(self):
        self.run_to('06:15')
        self.bridge.state[A]['on'] = False
        n = len(self.bridge.sent)
        self.run_to('06:31')
        self.e.stop()
        self.run_to('07:10')
        self.assertEqual(len(self.bridge.sent), n)

    def test_a_light_thats_already_on_is_left(self):
        self.bridge.state[A].update(on=True, brightness=60.0)
        self.run_to('06:31')
        self.e.stop()
        self.run_to('07:10')
        self.assertEqual((self.bridge.sent, self.bridge.state[A]['on']), ([], True))

    def test_the_bridge_is_away_then_back(self):
        self.run_to('06:10')
        self.bridge.down = True
        self.run_to('06:20')
        self.assertIn('main', self.player.want)
        self.assertEqual([n[2] for n in self.notices], ['The sunrise light isn\'t working'])
        self.bridge.down = False
        n = len(self.bridge.sent)
        self.run_to('06:21')
        self.assertGreaterEqual(self.bridge.sent[n][3], 10000)
        self.run_to('06:31')
        self.assertEqual((len(self.notices), self.e.face()['mode']), (1, 'ringing'))

    def test_no_speaker_is_told_the_night_before_and_once(self):
        self.plugged = False
        checks = []
        self.e.check = lambda a, real=self.e.check: (checks.append(1), real(a))
        self.run_to('06:00', 30)
        for _ in range(100):
            if self.notices:
                break
            time.sleep(0.01)
        self.assertEqual([(n[2], n[4]) for n in self.notices], [('The alarm clock has no speaker', 'now')])
        self.assertEqual(len(checks), 2)
        self.player.error = 'No speaker is plugged in.'
        self.run_to('06:40')
        self.assertEqual([n[2] for n in self.notices], ['The alarm clock has no speaker', 'The alarm has no sound'])

    def test_preview(self):
        self.assertTrue(self.e.preview(R.DEFAULT_NAME, 60, True, True))
        t = self.clock.t
        self.lamps.step()
        self.assertLess(self.bridge.sent[0][2], 2)
        while self.clock.t < t + 59:
            self.clock.t += 0.5
            self.e.tick()
            self.lamps.step()
        self.assertEqual(self.e.face()['mode'], 'preview')
        self.assertGreater(self.bridge.state[A]['brightness'], 70)
        self.assertGreater(self.player.want['main'][1], 40)
        self.clock.t += 10
        self.e.tick()
        self.assertEqual((self.e.face()['mode'], self.player.want, self.bridge.state[A]['on']), ('idle', {}, False))
        self.assertEqual({i for i, *_ in self.bridge.sent}, {A})

    def test_two_previews_in_a_row_keep_the_light(self):
        self.e.preview(R.DEFAULT_NAME, 60, True, True)
        self.lamps.step()
        del self.e.lights_off  # the real one, with its thread
        self.e.preview(R.DEFAULT_NAME, 60, True, True)
        time.sleep(0.1)
        self.assertTrue(self.lamps.job)

    def test_the_card(self):
        self.run_to('06:11')
        self.assertLess(self.e.card()['brightness'], 10)
        self.run_to('06:30')
        self.assertEqual((self.e.card()['brightness'], self.e.card()['note']), (100, 'Tap to snooze'))
        self.assertIsNotNone(dm.clean_status(self.e.card()))
        ringing = self.e.card()['job']
        self.e.dismissed()
        self.assertEqual(self.e.face()['mode'], 'snoozed')
        self.assertNotEqual(self.e.card()['job'], ringing)
        self.e.dismissed()
        self.assertEqual(self.e.face()['mode'], 'idle')


CERT, KEY = 'c' * 64, 'KEY-0123456789'
PAIRING = {'v': 1, 'ip': '192.168.1.5', 'key': KEY, 'cert': CERT, 'id': 'abc'}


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


class Hue(Base):
    def setUp(self):
        super().setUp()
        self.by = {'alarm': 'kyle', 'hue': 'kyle'}
        self.reg = dr.Registry(self.path('registry'), signed=lambda n: {'by': self.by.get(n, 'none')}, log=quiet)
        self.shared = Shared(self.reg, 'alarm')

    def test_a_light_is_only_named_by_its_id(self):
        for bad in ('../room/1', A + '/x', '', None, A.upper()[:-1] + 'G'):
            with self.assertRaises(H.HueError):
                H.light_id(bad)

    def bridge(self, answers, find=lambda: ['192.168.1.9'], **saved):
        calls = []
        def ask(ip, method, path, body=None, key=None, pin=None, timeout=5):
            calls.append((ip, method, path, key, pin))
            a = answers(ip, method, path)
            if isinstance(a, Exception):
                raise a
            return a
        if saved:
            self.shared.set(H.ITEM, {**PAIRING, **saved})
        return self.open(ask, find), calls

    def open(self, ask=None, find=lambda: ['192.168.1.9'], shared=None, module='alarm'):
        store = H.Pairing(shared or self.shared, self.path('bridge.json'), log=quiet)
        return H.Bridge(store, module, ask=ask, find=find, sleep=lambda s: time.sleep(0.001))

    def wait(self, done):
        for _ in range(400):
            if done():
                return
            time.sleep(0.005)
        self.fail('It never happened.')

    def test_pairs_when_the_button_is_pressed(self):
        tries = []
        def answers(ip, method, path):
            if path == '/api':
                tries.append(1)
                return (200, [{'error': {'type': 101}}], CERT) if len(tries) < 3 else (200, [{'success': {'username': KEY}}], CERT)
            return 200, {'bridgeid': 'ABC'}, CERT
        b, _ = self.bridge(answers)
        b.pair()
        self.wait(lambda: b.paired)
        self.assertEqual(b.saved, {**PAIRING, 'ip': '192.168.1.9'})
        self.assertEqual(self.shared.get(H.ITEM), b.saved)
        self.assertFalse(os.path.exists(self.path('bridge.json')))

    def test_the_pairing_moves_to_the_registry_once(self):
        old = {k: v for k, v in PAIRING.items() if k != 'v'}   # as alarm 0.1 kept it
        dm.private_write(self.path('bridge.json'), json.dumps(old))
        self.shared.down = True          # not yet: the file goes on working
        self.assertEqual(self.open().saved, PAIRING)
        self.assertTrue(os.path.exists(self.path('bridge.json')))
        self.shared.down = False
        b = self.open()
        self.assertEqual((b.saved, self.shared.get(H.ITEM)), (PAIRING, PAIRING))
        self.assertFalse(os.path.exists(self.path('bridge.json')))
        self.assertEqual(self.open(shared=Shared(self.reg, 'hue'), module='hue').saved, PAIRING)
        item = self.reg.handle({'op': 'ai.read', 'name': H.ITEM}, [], 'kyle-helper')['value']
        self.assertTrue(item['secret'])
        self.assertNotIn(KEY, json.dumps(item))

    def test_a_pairing_with_another_bridge_stays_its_own(self):
        self.shared.set(H.ITEM, {**PAIRING, 'id': 'other', 'key': 'OTHER-0123456789'})
        dm.private_write(self.path('bridge.json'), json.dumps(PAIRING))
        self.assertEqual(self.open().saved, PAIRING)
        self.assertTrue(os.path.exists(self.path('bridge.json')))
        self.assertEqual(self.shared.get(H.ITEM)['id'], 'other')

    def test_a_copy_that_isnt_signed_keeps_its_own(self):
        self.open()
        self.shared.set(H.ITEM, PAIRING)
        self.by['alarm'] = 'none'
        b = self.open(lambda ip, method, path, *a, **k: (200, [{'success': {'username': 'MINE-0123456789'}}] if path == '/api' else {'bridgeid': 'abc'}, CERT))
        self.assertFalse(b.paired)
        self.assertTrue(b.try_pair('192.168.1.9'))
        self.assertEqual(json.load(open(self.path('bridge.json')))['key'], 'MINE-0123456789')
        self.assertEqual(os.stat(self.path('bridge.json')).st_mode & 0o777, 0o600)
        self.by['alarm'] = 'kyle'
        self.assertEqual(self.shared.get(H.ITEM)['key'], KEY)

    def test_the_registry_comes_up_late(self):
        self.open()
        self.shared.set(H.ITEM, PAIRING)
        self.shared.down = True
        b = self.open(lambda *a, **k: (200, {'data': [1]}, CERT))
        self.assertFalse(b.paired)
        with self.assertRaises(H.HueError) as e:
            b.call('GET', '/x')
        self.assertIn('shared items', str(e.exception))
        with self.assertRaises(H.HueError):
            b.pair()                      # nobody is sent to the button for a key it couldn't keep
        self.shared.down = False
        self.assertEqual(b.call('GET', '/x'), [1])
        self.shared.down = True           # read once, it goes on without
        self.assertEqual(b.call('GET', '/x'), [1])

    def test_another_module_paired_again(self):
        new = 'NEWER-0123456789'
        def ask(ip, method, path, body=None, key=None, pin=None, timeout=5):
            return (200, {'data': [key]}, CERT) if key == new else (403, None, CERT)
        self.open()
        self.shared.set(H.ITEM, PAIRING)
        b = self.open(ask)
        hue = Shared(self.reg, 'hue')
        hue.set(H.ITEM, {**PAIRING, 'key': new})
        self.assertEqual(b.call('GET', '/x'), [new])      # before the news of it came
        hue.set(H.ITEM, {**PAIRING, 'ip': '192.168.1.77', 'key': new})
        self.shared.changed([H.ITEM])
        self.assertEqual(b.saved['ip'], '192.168.1.77')
        hue.delete(H.ITEM)
        self.shared.changed([H.ITEM])
        self.assertFalse(b.paired)

    def test_a_new_address_never_undoes_a_newer_pairing(self):
        self.open()
        self.shared.set(H.ITEM, PAIRING)
        b = self.open()
        Shared(self.reg, 'hue').set(H.ITEM, {**PAIRING, 'key': 'NEWER-0123456789'})
        self.assertEqual(b.store.moved({**PAIRING, 'ip': '192.168.1.9'})['key'], 'NEWER-0123456789')
        self.assertEqual(self.shared.get(H.ITEM)['ip'], '192.168.1.5')

    def test_what_a_pairing_may_be(self):
        self.assertEqual(H.checked(PAIRING), PAIRING)
        for bad in ({'v': 2}, {'ip': '8.8.8.8'}, {'ip': None}, {'key': 'a\r\nX: y'}, {'key': None}, {'cert': 'x'}):
            with self.assertRaises(ValueError):
                H.checked({**PAIRING, **bad})
        for bad in (None, [], {}):
            with self.assertRaises(ValueError):
                H.checked(bad)

    def test_the_same_file_as_the_hue_module(self):
        here, there = (os.path.join(HERE, '..', '..', m, 'hue.py') for m in ('alarm', 'hue'))
        self.assertEqual(open(here).read(), open(there).read(), 'Change both.')

    def test_only_a_home_address(self):
        for bad in ('8.8.8.8', '127.0.0.1', 'example.com', '169.254.1.1'):
            with self.assertRaises(H.HueError):
                H.home_address(bad)

    def test_found_again_at_a_new_address(self):
        def answers(ip, method, path):
            return H.HueError('offline', 'x') if ip == '192.168.1.5' else (200, {'data': [1]}, CERT)
        b, calls = self.bridge(answers, ip='192.168.1.5')
        self.assertEqual(b.call('GET', '/x'), [1])
        self.assertEqual((b.saved['ip'], self.shared.get(H.ITEM)['ip']), ('192.168.1.9', '192.168.1.9'))
        self.assertTrue(all(c[4] == CERT for c in calls))
        self.assertIsNone(calls[1][3])  # no key until its certificate is known to be the right one

    def test_a_preview_puts_a_colored_light_back(self):
        lamp = {'id': A, 'on': {'on': True}, 'dimming': {'brightness': 60.0, 'min_dim_level': 0.2},
                'color': {'xy': {'x': 0.5, 'y': 0.4}}, 'color_temperature': {}}
        sent = []

        class Lamp(H.Bridge):  # the real one, but for the network
            def call(self, method, path, body=None):
                if method == 'PUT':
                    sent.append(body)
                    lamp['on'] = body['on']
                    lamp['dimming'] = {**lamp['dimming'], **body.get('dimming', {})}
                    lamp['color'] = body.get('color', lamp['color'])
                return [json.loads(json.dumps(lamp))]
        bridge = Lamp(H.Pairing(self.shared, self.path('bridge.json')), 'alarm')
        was = bridge.light(A)
        bridge.set(A, True, 3, (0.69, 0.3))
        now = {'began': True, 'left': None, 'from': 1, 'to': 3, 'was': was}
        L.Lamps(bridge, log=quiet).fade({A: now}, 5000, back=True)
        self.assertEqual(sent[-1], {'on': {'on': True}, 'dimming': {'brightness': 60.0}, 'color': {'xy': {'x': 0.5, 'y': 0.4}},
                                    'dynamics': {'duration': 20000}})

    def test_no_key_left_is_said(self):
        b, _ = self.bridge(lambda *a: (403, None, CERT), ip='192.168.1.5')
        with self.assertRaises(H.HueError) as e:
            b.call('GET', '/x')
        self.assertEqual(e.exception.code, 'unpaired')


class Sound(Base):
    def test_a_usb_speaker_first(self):
        root, drm = self.path('asound'), self.path('drm')
        def put(p, v=''):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, 'w').write(v)
        self.assertIsNone(S.speaker(root, drm))
        put(f'{root}/card0/id', 'vc4hdmi0\n'); put(f'{root}/card0/pcm0p/info')
        self.assertIsNone(S.speaker(root, drm))
        put(f'{drm}/card1-HDMI-A-1/status', 'connected\n')
        self.assertEqual(S.speaker(root, drm)['kind'], 'hdmi')
        put(f'{root}/card2/id', 'Mic\n'); put(f'{root}/card2/usbid', '1:1'); put(f'{root}/card2/pcm0c/info')
        self.assertEqual(S.speaker(root, drm)['kind'], 'hdmi')  # a USB microphone is no speaker
        put(f'{root}/card3/id', 'UACDemo\n'); put(f'{root}/card3/usbid', '1:2'); put(f'{root}/card3/pcm0p/info')
        self.assertEqual(S.speaker(root, drm), {'device': 'plughw:CARD=UACDemo,DEV=0', 'card': 'UACDemo', 'kind': 'usb'})

    def test_the_speakers_own_volume(self):
        calls = []
        class Out:
            stdout = "Simple mixer control 'PCM',0\nSimple mixer control 'Mic',0\n"
        S.speaker_level('UACDemo', 40, run=lambda cmd, **k: calls.append(cmd) or Out())
        self.assertEqual(calls[1:], [['amixer', '-q', '-c', 'UACDemo', 'sset', 'PCM', '40%', 'unmute']])  # never the mic
        self.assertEqual(S.Player(lambda n: None, find=lambda: None, log=quiet).level, 50)

    def test_volume(self):
        self.assertEqual(S.gain(0), 0)
        self.assertEqual(S.gain(100), 1)
        self.assertAlmostEqual(S.gain(50) / S.gain(25), S.gain(100) / S.gain(75))

    def test_mixes_and_glides(self):
        flat = array.array('h', [10000] * S.RATE)
        p = S.Player(lambda n: flat, find=lambda: None, log=quiet)
        p.want = {'main': ('x', 100)}
        first, second = p.block(), p.block()
        self.assertEqual((first[0], second[0]), (0, 10000))
        self.assertLess(max(abs(b - a) for a, b in zip(first, first[1:])), 10)
        p.want['late'] = ('y', 100)
        p.block()
        self.assertEqual(p.block()[0], 20000)
        p.want = {}
        p.block()
        self.assertIsNone(p.block())

    def test_plays_goes_quiet_and_finds_a_speaker_plugged_in_late(self):
        out, where = [], [None]
        class Aplay:
            def __init__(self, *a, **k):
                self.stdin, self.stderr = self, self
            def write(self, b):
                out.append(b); time.sleep(0.0005)
            def flush(self): pass
            def close(self): pass
            def wait(self, timeout=None): return 0
        p = S.Player(lambda n: array.array('h', [5000] * S.RATE), find=lambda: where[0], popen=Aplay, log=quiet, sleep=lambda s: time.sleep(0.002))
        p.play('main', 'x', 100)
        time.sleep(0.05)
        self.assertEqual((p.error, out), ('No speaker is plugged in.', []))
        where[0] = {'device': 'd', 'card': 'nosuchcard', 'kind': 'usb'}
        for _ in range(300):
            if p.heard_at:
                break
            time.sleep(0.01)
        self.assertTrue(p.heard_at)
        self.assertIsNone(p.error)
        p.stop()
        for _ in range(300):
            if not p.thread:
                break
            time.sleep(0.01)
        self.assertIsNone(p.thread)

    def test_files(self):
        def wav(name, x, rate=S.RATE, ch=1, width=2):
            with wave.open(self.path(name), 'wb') as w:
                w.setnchannels(ch); w.setsampwidth(width); w.setframerate(rate); w.writeframes(x)
            return self.path(name)
        tone = array.array('h', [((i // 40) % 2 * 2 - 1) * 900 for i in range(48000 * 2)]).tobytes()
        x = S.evened(S.read_wav(wav('a.wav', tone, 48000, 2)))
        self.assertAlmostEqual(len(x) / S.RATE, 1, delta=0.01)
        self.assertGreater(max(x), 5000)
        for bad in (wav('b.wav', bytes(1000)), wav('c.wav', bytes(S.RATE * 2), width=1), self.path('none.wav')):
            with self.assertRaises(ValueError):
                S.read_wav(bad)
        with self.assertRaises(ValueError):
            S.evened(array.array('h', [0] * S.RATE))


class Tools(Base):
    """As the Pi asks for an AI, through the module's own handler."""
    def setUp(self):
        super().setUp()
        self.clock = Clock(at('2027-03-01 12:00'))
        self.bridge, self.player = FakeBridge(), FakePlayer()
        self.m = dm.Module(folder=os.path.join(HERE, '..'), state=self.dir)
        self.reg = dr.Registry(self.path('registry'), signed=lambda n: {'by': 'kyle'}, log=quiet)
        self.m.shared = Shared(self.reg, 'alarm')
        self.m, self.c = M.main(self.m, bridge=self.bridge, player=self.player, find=lambda: {'kind': 'usb', 'card': 'x', 'device': 'y'},
                                now=self.clock, ready=lambda: True)

    def call(self, action, **args):
        return self.m.handle({'op': 'run', 'action': action, 'args': args}, [], 'kyle-helper')

    def ok(self, action, **args):
        a = self.call(action, **args)
        self.assertTrue(a['ok'], a)
        json.dumps(a['value'])
        return a['value']

    def test_what_kyle_takes(self):
        tools = self.m.handle({'op': 'hello'}, [], 'kyle-helper')['value']['tools']
        self.assertLessEqual(len(tools), 24)
        for t in tools:
            self.assertLessEqual(len(t['about']), 500, t['name'])
            self.assertTrue(5 <= t.get('ttl', 30) <= 120, t['name'])
            for k, a in (t.get('args') or {}).items():
                self.assertLessEqual(len(a['description']), 300, f'{t["name"]} {k}')
        self.assertNotIn('alarm.face', [t['name'] for t in tools])
        man = dm.read_manifest(os.path.join(HERE, '..'))
        self.assertTrue(set(man['screen']) <= set(self.m.handlers))

    def test_speaker_level(self):
        set_to = []
        old, S.speaker_level = S.speaker_level, lambda card, level: set_to.append((card, level))
        try:
            self.assertEqual(self.ok('settings')['speaker_level'], 50)
            self.assertEqual(self.ok('settings', speaker_level=30)['speaker_level'], 30)
        finally:
            S.speaker_level = old
        self.assertEqual((self.player.level, set_to), (30, [('x', 30)]))
        self.assertFalse(self.call('settings', speaker_level=5)['ok'])
        self.assertEqual(json.load(open(os.path.join(self.dir, 'settings.json')))['speaker_level'], 30)

    def test_a_whole_setting_up(self):
        self.assertTrue(self.ok('status')['to_do'])
        d = self.ok('week', days={'mon': '06:30', 'tue': '06:30', 'wed': '06:30', 'thu': '06:30', 'fri': '06:30', 'sat': None, 'sun': None})['days']
        self.assertEqual([x['time'] for x in d], ['06:30'] * 5 + [None] * 2)
        self.assertEqual([x.get('passed') for x in d[:2]], [True, None])  # it's noon
        self.assertEqual(self.ok('date', date='2027-03-03', alarm='off')['changed']['why'], 'skipped for this date')
        self.assertEqual(self.ok('holidays', on=True)['no_alarm_on'][0], {'holiday': 'Memorial Day', 'date': '2027-05-31'})
        self.assertIn('Memorial Day', self.ok('holidays', remove='memorial day')['rings_as_usual_on'])
        self.assertEqual(self.ok('days', days=1, **{'from': '2027-05-31'})['days'][0]['time'], '06:30')
        self.assertEqual(self.c.schedule.off_next('Independence Day', self.c.today())['also_off'], '2027-07-05 (observed)')
        self.assertEqual(self.ok('use_lights', ids=A)['chosen'], [{'name': 'Lamp A', 'room': 'Den'}])
        self.assertEqual([l['chosen'] for l in self.ok('lights')], [True, False])
        r = self.ok('routines', name=R.DEFAULT_NAME)['routine']
        r['sound'][0]['volume'] = 2
        self.assertEqual(self.ok('save_routine', name='Quieter birds', routine=json.dumps(r))['routine']['sound'][0]['volume'], 2)
        self.ok('week', days={'mon': {'routine': 'Quieter birds'}})
        self.assertFalse(self.call('delete_routine', name='Quieter birds')['ok'])
        rep = self.ok('report')
        self.assertIn('The next alarm is Tuesday, March 2 at 6:30 AM.', rep['works'])
        self.assertIn('no sound has been tried', ' '.join(rep['to_fix']))
        self.player.heard_at = 1
        self.assertIn('The speaker plays.', self.ok('report')['works'])
        self.c.failed = 'The speaker is plugged in but didn\'t take the sound.'
        self.assertNotIn('The speaker plays.', self.ok('report')['works'])
        self.assertIn('Alarms may be silent', ' '.join(self.ok('status')['to_do']))
        self.assertEqual(self.m.outbox.list()[0]['event'], 'report')
        self.assertEqual(self.bridge.sent, [])

    def test_the_hue_module_knows_the_alarms_lights(self):
        hue = Shared(self.reg, 'hue')
        self.assertEqual(hue.get('tc.alarm/lights'), {'ids': []})
        self.ok('use_lights', ids=A)
        self.assertEqual(hue.get('tc.alarm/lights'), {'ids': [A]})
        with self.assertRaises(ValueError):
            self.m.shared.check('tc.alarm/lights', {'ids': [B]})
        self.m.shared.down = True            # and choosing works without the registry
        self.assertEqual(self.ok('use_lights', ids=B)['chosen'][0]['name'], 'Lamp B')
        self.m.shared.down = False
        self.ok('status')
        self.assertEqual(hue.get('tc.alarm/lights'), {'ids': [B]})

    def test_wrong_things_are_said_in_words(self):
        for action, args in (('week', {'days': {'mon': '26:00'}}), ('date', {'date': 'tomorrow', 'alarm': 'off'}), ('save_routine', {'name': 'x', 'routine': {}}),
                             ('use_lights', {'ids': 'the bedroom one'}), ('settings', {'volume': 0}), ('snooze', {}), ('stop', {}), ('preview', {'name': 'none'}),
                             ('delete_sound', {'name': 'chime'}), ('add_sound', {'name': '../x', 'file': 'f'}), ('pause', {})):
            a = self.call(action, **args)
            self.assertFalse(a['ok'], action)
            self.assertGreater(len(a['error']), 10, action)
            self.assertNotIn('Traceback', a['error'])

    def test_a_lost_schedule_is_said_loudly(self):
        self.ok('week', days={'mon': '06:30'})
        with open(self.path('schedule.json'), 'w') as f:
            f.write('{"week"')
        self.c.readable(lambda p, w: SC.Schedule(p, w, R.DEFAULT_NAME), self.path('schedule.json'))
        self.assertEqual(self.m.outbox.list()[-1]['notice']['title'], 'The alarm clock lost its schedule')
        self.assertTrue(os.path.exists(self.path('schedule.json.bad')))

    def test_the_owners_own_sound(self):
        with wave.open(self.path('rooster.wav'), 'wb') as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(S.RATE)
            w.writeframes(array.array('h', [((i // 40) % 2 * 2 - 1) * 9000 for i in range(S.RATE)]).tobytes())
        fd = os.open(self.path('rooster.wav'), os.O_RDONLY)
        self.assertEqual(self.c.take('rooster', dm.File({'id': 'f', 'name': 'rooster.wav'}, fd)), 1)
        os.close(fd)
        self.assertIn('rooster', [s['name'] for s in self.ok('sounds')])
        self.ok('delete_sound', name='rooster')

    def test_birdsong_thats_missing_is_the_chime(self):
        self.assertEqual(self.c.sounds.load('yellowstone dawn'), self.c.sounds.load('chime'))

    def test_the_key_is_never_in_an_answer(self):
        self.bridge.saved = {'key': 'SECRETKEY'}
        self.ok('preview', name=R.DEFAULT_NAME)
        self.assertEqual(self.ok('status')['on_now']['routine'], R.DEFAULT_NAME)
        for a in ('status', 'lights', 'report', 'days', 'face'):
            self.assertNotIn('SECRETKEY', json.dumps(self.ok(a)))


if __name__ == '__main__':
    unittest.main()
