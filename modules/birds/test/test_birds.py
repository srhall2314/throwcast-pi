"""Tests for the bird listener: what counts as heard, the screen's card, the log, the mic's choice and resampling, and
the module's socket answers. No mic and no model needed. Run: python3 -m unittest discover -s modules/birds/test"""
import datetime, json, os, shutil, socket, struct, sys, tempfile, time, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import numpy as np
import birds as B, device_module as dm, device_registry as dr, main as M, mic as K

dm.log = lambda *a: None
WREN = ('Thryothorus ludovicianus', 'Carolina Wren')
JAY = ('Cyanocitta cristata', 'Blue Jay')
NOON = time.mktime((2026, 12, 23, 12, 0, 0, 0, 0, -1))


class Clock:
    def __init__(self, t=NOON):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.clock = Clock()

    def birds(self, **c):
        return B.Birds(B.Log(os.path.join(self.dir, 'heard')), {**B.DEFAULTS, **c}, now=self.clock)


class Heard(Base):
    def test_one_sure_window_counts(self):
        self.assertEqual(self.birds().window([(*WREN, 0.9)]), [WREN[0]])

    def test_an_unsure_window_needs_a_second_soon(self):
        b = self.birds()
        self.assertEqual(b.window([(*WREN, 0.6)]), [])
        self.clock.t += 60
        self.assertEqual(b.window([(*WREN, 0.6)]), [])
        self.clock.t += 5
        self.assertEqual(b.window([(*WREN, 0.6)]), [WREN[0]])

    def test_under_min_score_is_nothing(self):
        b = self.birds()
        for _ in range(5):
            self.assertEqual(b.window([(*WREN, 0.4)]), [])
        self.assertIsNone(b.status_card())

    def test_windows_close_together_are_one_visit(self):
        b = self.birds()
        for _ in range(4):
            b.window([(*WREN, 0.9)])
            self.clock.t += 5
        self.assertEqual(b.species()[0]['visits'], 1)
        self.clock.t += 60
        b.window([(*WREN, 0.9)])
        self.assertEqual(b.species()[0]['visits'], 2)


class Card(Base):
    def test_shows_then_gives_the_board_back(self):
        b = self.birds()
        b.window([(*WREN, 0.9)])
        c = dm.clean_status(b.status_card())
        self.assertEqual((c['state'], c['title'], c['phase']), ('Carolina Wren', 'First today', 'running'))
        self.clock.t += 61
        self.assertIsNone(b.status_card())

    def test_same_species_stays_quiet_then_shows_again(self):
        b = self.birds()
        b.window([(*WREN, 0.9)])
        self.clock.t += 120
        b.window([(*WREN, 0.9)])
        self.assertIsNone(b.status_card())
        self.clock.t += 600
        b.window([(*WREN, 0.9)])
        self.assertEqual(b.status_card()['title'], 'Singing now')

    def test_another_species_interrupts_at_once(self):
        b = self.birds()
        b.window([(*WREN, 0.9)])
        self.clock.t += 5
        b.window([(*JAY, 0.9)])
        self.assertEqual(b.status_card()['state'], 'Blue Jay')

    def test_a_bird_that_never_stops_gives_the_board_back(self):
        b, shown = self.birds(), 0
        for _ in range(300):
            b.window([(*WREN, 0.9)])
            shown += b.status_card() is not None
            self.clock.t += 2
        self.assertLessEqual(shown * 2, 182)


class Kept(Base):
    def test_a_restart_keeps_todays_birds(self):
        b = self.birds()
        b.window([(*WREN, 0.9)])
        b.close_old(every=True)
        again = self.birds()
        self.assertEqual(again.species()[0]['name'], 'Carolina Wren')
        self.assertEqual(again.heard_on('2026-12-23')[0]['times'], ['12:00'])

    def test_midnight_starts_a_new_list(self):
        b = self.birds()
        b.window([(*WREN, 0.9)])
        self.clock.t += 86400
        self.assertEqual(b.species(), [])
        b.close_old()
        self.assertEqual(len(b.heard_on('2026-12-23')), 1)

    def test_old_days_go_and_a_cut_line_is_skipped(self):
        log = B.Log(self.dir, keep_days=10)
        for d in ('2026-12-01', '2026-12-20'):
            with open(log.path(d), 'w') as f:
                f.write('{"t": 1}\n{"t": ')
        log.prune(datetime.date(2026, 12, 23))
        self.assertEqual(os.listdir(self.dir), ['2026-12-20.jsonl'])
        self.assertEqual(log.day('2026-12-20'), [{'t': 1}])


class Settings(Base):
    def write(self, text):
        p = os.path.join(self.dir, 'config.json')
        with open(p, 'w') as f:
            f.write(text)
        return B.settings(p)

    def test_good_bad_and_missing(self):
        self.assertEqual(B.settings(os.path.join(self.dir, 'none')), (B.DEFAULTS, []))
        c, wrong = self.write('{"lat": 40.0, "lon": -75.2, "min_score": 7, "mic": "USB", "gain": 60, "x": 1}')
        self.assertEqual((c['lat'], c['min_score'], len(wrong)), (40.0, 0.5, 2))
        c, wrong = self.write('{"lat": 40.0}')
        self.assertEqual((c['lat'], len(wrong)), (None, 1))
        self.assertEqual(len(self.write('{')[1]), 1)

    def test_weeks(self):
        self.assertEqual([B.week48(datetime.date(2026, m, d)) for m, d in ((1, 1), (1, 31), (12, 23), (12, 31))], [1, 4, 48, 48])


class MicTest(Base):
    def test_resampling_keeps_song_and_drops_what_would_alias(self):
        t = np.arange(3 * K.RATE) / K.RATE
        for hz, lo, hi in ((1000, 0.68, 0.73), (8000, 0.68, 0.73), (13000, 0.65, 0.75), (19000, 0, 0.01)):
            y = K.to_32k(np.sin(2 * np.pi * hz * t).astype(np.float32))
            self.assertEqual(len(y), 96000)
            rms = float(np.sqrt(np.mean(y[1000:-1000] ** 2)))
            self.assertTrue(lo <= rms <= hi, (hz, rms))

    def test_latest_waits_for_new_sound_and_marks_clipping(self):
        m = K.Mic()
        self.assertIsNone(m.latest(100)[0])
        m.add(np.ones(200, dtype=np.float32))
        x, n = m.latest(100)
        self.assertEqual((len(x), n), (100, 200))
        self.assertIsNone(m.latest(100, after=300)[0])
        self.assertGreater(m.clipped_at, 0)


class SharedMicTest(unittest.TestCase):
    """The Pi's mic service, played by a socket here (the real one is in remote/test)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path, self.asked = os.path.join(self.dir, 'mic.sock'), []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(4)
        self.addCleanup(self.server.close)
        self.at = {'ready': True, 'socket': self.path}
        self.mic = K.Mic(lambda: self.at, log=lambda *a: None)
        self.addCleanup(self.mic.stop)

    def take(self):
        conn = self.server.accept()[0]
        self.addCleanup(conn.close)
        self.asked.append(conn.makefile('rb').readline())
        return conn

    def say(self, conn, kind, body):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.sendall(struct.pack('>BI', kind, len(body)) + body)

    def until(self, check):
        end = time.monotonic() + 5
        while not check() and time.monotonic() < end:
            time.sleep(.01)
        self.assertTrue(check())

    def test_listens_and_says_which_mic(self):
        self.mic.start()
        c = self.take()
        self.assertEqual(json.loads(self.asked[0]), {'op': 'listen'})
        self.say(c, K.JSON, {'mic': 'remote', 'name': 'porch', 'error': None, 'hz': 44100})
        self.say(c, K.SOUND, np.full(4800, 16384, dtype=np.int16).tobytes())
        self.until(lambda: self.mic.total == 4800)
        self.assertEqual((self.mic.source, self.mic.hz, self.mic.error, self.mic.peak), ('remote', 44100, None, .5))
        self.say(c, K.JSON, {'mic': 'remote', 'name': 'porch', 'error': 'not answering', 'hz': None})
        self.until(lambda: self.mic.error == 'not answering')

    def test_no_mic_then_the_registry_says_there_is(self):
        at, self.at = self.at, {'ready': False, 'socket': self.path}
        self.mic.start()
        self.until(lambda: self.mic.error == 'no mic')
        self.at = at
        self.mic.changed()
        self.server.settimeout(5)
        self.take()

    def test_a_restart_of_the_service_is_picked_up(self):
        self.mic.start()
        self.take().shutdown(socket.SHUT_RDWR)
        self.server.settimeout(5)
        self.take()


class RuntimeTest(unittest.TestCase):
    """The onnxruntime wheel from files/ is unpacked once into cache/ and put first on sys.path."""
    def test_unpacked_once_then_used(self):
        import runtime, zipfile
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        files, cache = os.path.join(d, 'files'), os.path.join(d, 'cache')
        os.makedirs(files)
        self.assertIsNone(runtime.use(files, cache, log=lambda *a: None))     # no wheel: the installed one
        with zipfile.ZipFile(os.path.join(files, runtime.WHEEL), 'w') as z:
            z.writestr('fakeort_xyz/__init__.py', 'X = 1\n')
        here = runtime.use(files, cache, log=lambda *a: None)
        self.addCleanup(lambda: here in sys.path and sys.path.remove(here))
        self.assertEqual(sys.path[0], here)
        import fakeort_xyz
        self.assertEqual(fakeort_xyz.X, 1)
        os.utime(os.path.join(files, runtime.WHEEL), ns=(1, 1))               # a new wheel replaces the old unpack
        again = runtime.use(files, cache, log=lambda *a: None)
        self.addCleanup(lambda: again in sys.path and sys.path.remove(again))
        self.assertNotEqual(again, here)
        self.assertEqual(os.listdir(cache), [os.path.basename(again)])

    def test_a_wheel_that_leaves_its_folder_is_refused(self):
        import runtime, zipfile
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with zipfile.ZipFile(os.path.join(d, runtime.WHEEL), 'w') as z:
            z.writestr('../evil.py', '')
        with self.assertRaises(ValueError):
            runtime.use(d, os.path.join(d, 'cache'), log=lambda *a: None)


class EngineTest(Base):
    """The two models' lists joined by id, on made-up models."""

    def engine(self, **k):
        import engine as E
        ids = [('0', 'BN1', *WREN, 'Aves'), ('1', 'BN2', 'Rana', 'Frog', 'Amphibia'), ('2', 'BN3', *JAY, 'Aves')]
        with open(os.path.join(self.dir, 'labels.csv'), 'w') as f:
            f.write('ix,birdnet_id,scientific_name,common_name,taxon_group\n' + ''.join(','.join(r) + '\n' for r in ids))
        with open(os.path.join(self.dir, 'geo-labels.txt'), 'w') as f:
            f.write('BN3\tx\ty\nBN2\tx\ty\nBN1\tx\ty\n')
        for n in ('geo.onnx', 'acoustic.onnx'):
            open(os.path.join(self.dir, n), 'w').close()

        class Fake:
            def __init__(self, path, threads):
                self.geo = path.endswith('geo.onnx')

            def get_inputs(self):
                return [type('I', (), {'name': 'input'})]

            def run(self, outs, feed):
                return [np.array([[0.01, 0.9, 0.9]] if self.geo else [[0.7, 0.99, 0.8]], dtype=np.float32)]
        old, E.session = E.session, Fake
        self.addCleanup(setattr, E, 'session', old)
        e = E.Engine(self.dir, **k)
        e.load()
        return e

    def test_only_birds_and_only_likely_ones(self):
        x = np.zeros(96000, dtype=np.float32)
        self.assertEqual([s[1] for s in self.engine().scores(x)], ['Blue Jay', 'Carolina Wren'])
        self.assertEqual([s[1] for s in self.engine(lat=40.0, lon=-75.2).scores(x)], ['Carolina Wren'])

    def test_a_new_place_picks_its_birds(self):
        x = np.zeros(96000, dtype=np.float32)
        e = self.engine()
        e.place(40.0, -75.2)
        e.load()
        self.assertEqual([s[1] for s in e.scores(x)], ['Carolina Wren'])

    def test_models_from_the_first_folder_that_has_them(self):
        import engine as E
        self.engine()
        e = E.Engine([os.path.join(self.dir, 'none'), self.dir])
        self.assertEqual(e.path('geo.onnx'), os.path.join(self.dir, 'geo.onnx'))

    def test_no_models(self):
        import engine as E
        with self.assertRaises(FileNotFoundError):
            E.Engine(os.path.join(self.dir, 'none')).load()


class FakeEngine:
    WINDOW_S = 3

    at = None

    def load(self):
        pass

    def place(self, lat, lon):
        self.at = (lat, lon)

    def considered(self):
        return 210

    def scores(self, x):
        return [(*WREN, 0.93)]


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


class ModuleTest(Base):
    def module(self, engine=None, shared=None):
        os.environ['DEVICE_MODULE_STATE'] = self.dir
        self.addCleanup(os.environ.pop, 'DEVICE_MODULE_STATE', None)
        m = dm.Module(folder=os.path.join(HERE, '..'))
        if shared:
            m.shared = shared
        return M.main(m=m, mic=K.Mic(), engine=engine or FakeEngine())

    def ask(self, m, **msg):
        return m.handle(msg, [], 'root')

    def test_from_sound_to_screen_and_ai(self):
        m, birds, mic, listener = self.module()
        self.assertIsNone(self.ask(m, op='state')['value']['status'])
        mic.add(np.zeros(3 * K.RATE, dtype=np.float32))
        after = listener.step()
        self.assertEqual(listener.step(after), after)  # no new sound: nothing scored twice
        st = self.ask(m, op='state')['value']
        self.assertEqual(st['status']['state'], 'Carolina Wren')
        self.assertEqual(st['reading']['data']['species_today'], 1)
        heard = self.ask(m, op='run', action='heard', args={})['value']
        self.assertEqual(heard['birds'][0]['name'], 'Carolina Wren')
        self.assertEqual(self.ask(m, op='run', action='heard', args={'day': '../x'})['code'], 'bad_args')
        s = self.ask(m, op='run', action='status')['value']
        self.assertIn('No location', ' '.join(s['notes']))

    def test_no_mic_points_to_a_remote(self):
        m, _, mic, listener = self.module()
        listener.state, mic.error = 'listening', 'no mic'
        s = self.ask(m, op='run', action='status')['value']
        self.assertEqual(s['state'], 'no mic')
        self.assertIn('sense.mic', ' '.join(s['notes']))

    def test_stop_writes_the_visit(self):
        m, birds, mic, listener = self.module()
        birds.window([(*WREN, 0.9)])
        self.ask(m, op='stop')
        self.assertEqual(len(os.listdir(os.path.join(self.dir, 'heard'))), 1)

    def test_a_birds_day_is_one_row(self):
        m, birds, mic, listener = self.module()
        birds.window([(*WREN, 0.9)])
        birds.window([(*WREN, 0.95), (*JAY, 0.85)])
        self.ask(m, op='stop')
        rows = {r['fields']['bird']: r for r in self.ask(m, op='rows')['value']}
        self.assertEqual(sorted(rows), ['Blue Jay', 'Carolina Wren'])
        w = rows['Carolina Wren']
        self.assertEqual((w['fields']['visits'], w['fields']['best_score'], w['key'][10:]), (1, 0.95, '.thryothorus-ludovicianus'))
        self.assertRegex(w['fields']['first_heard'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$')
        said = [f['key'] for f in self.ask(m, op='hello')['value']['rows']['fields']]
        self.assertEqual(sorted(said), sorted(w['fields']))

    def test_a_row_says_when_in_10_minute_steps(self):
        rows = {}
        clock = [time.mktime((2026, 12, 23, 7, 41, 0, 0, 0, -1))]
        b = B.Birds(B.Log(os.path.join(self.dir, 'slots')), now=lambda: clock[0], row=lambda key, at, fields: rows.update({key: fields}))
        for wait in (0, 60, 60, 1800):   # 07:41, 07:42, 07:43, 08:13
            clock[0] += wait
            b.window([(*WREN, 0.9)])
        self.assertEqual([r['heard_at'] for r in rows.values()], ['07:40x3 08:10'])
        b.close_old(every=True)
        rows.clear()   # a restart reads them back from the log
        B.Birds(B.Log(os.path.join(self.dir, 'slots')), now=lambda: clock[0], row=lambda key, at, fields: rows.update({key: fields}))
        self.assertEqual([r['heard_at'] for r in rows.values()], ['07:40x3 08:10'])

    def test_hello_declares_its_tools(self):
        m = self.module()[0]
        self.assertEqual([t['name'] for t in self.ask(m, op='hello')['value']['tools']], ['birds.status', 'birds.heard', 'birds.place', 'birds.settings'])

    def test_settings_answer_save_and_work_at_once(self):
        m, birds, _, _ = self.module()
        path = os.path.join(m.state_dir, 'config.json')
        with open(path, 'w') as f:
            json.dump({'gain': 60}, f)
        run = lambda **a: self.ask(m, op='run', action='settings', args=a)
        self.assertEqual(run()['value'], {'show_s': 60, 'quiet_min': 10, 'how_sure': 'normal'})
        self.assertEqual(run(show_s=300)['value']['show_s'], 300)
        self.assertEqual(run(how_sure='strict')['value'], {'show_s': 300, 'quiet_min': 10, 'how_sure': 'strict'})
        self.assertEqual(birds.window([(*WREN, 0.85)]), [])  # one window was enough at normal
        with open(path) as f:
            self.assertEqual(json.load(f), {'gain': 60, 'show_s': 300, 'min_score': 0.7, 'sure_score': 0.9})
        self.assertEqual(B.settings(path)[1], [])

    def test_bad_settings_change_nothing(self):
        m, birds, _, _ = self.module()
        before = dict(birds.c)
        for a in ({'show_s': 5}, {'quiet_min': True}, {'show_s': '60'}, {'how_sure': 'custom'}, {'how_sure': ['strict']}, {'show_s': 30, 'quiet_min': 9999}):
            self.assertEqual(self.ask(m, op='run', action='settings', args=a)['code'], 'bad_args', a)
        with open(os.path.join(m.state_dir, 'config.json'), 'w') as f:
            f.write('{')
        self.assertEqual(self.ask(m, op='run', action='settings', args={'show_s': 30})['code'], 'failed')
        self.assertEqual(birds.c, before)

    def test_scores_of_the_owners_own_are_custom(self):
        self.assertEqual(B.how_sure({**B.DEFAULTS, 'min_score': 0.6}), 'custom')

    def test_the_settings_page_offers_only_what_the_tool_takes(self):
        m, *_ = self.module()
        rows = dm.read_manifest(os.path.join(HERE, '..'))['settings']
        self.assertEqual([r['key'] for r in rows], ['show_s', 'quiet_min', 'how_sure'])
        for r in rows:
            for c in r['choices']:
                self.assertEqual(self.ask(m, op='run', action='settings', args={r['key']: c['value']})['value'][r['key']], c['value'])

    def test_place_is_rounded_and_keeps_the_other_settings(self):
        path = os.path.join(self.dir, 'config.json')
        with open(path, 'w') as f:
            json.dump({'gain': 40}, f)
        m, birds, mic, listener = self.module()
        got = self.ask(m, op='run', action='place', args={'lat': 40.04, 'lon': -75.16})['value']
        self.assertEqual((got['lat'], got['lon']), (40.0, -75.2))
        with open(path) as f:
            self.assertEqual(json.load(f), {'gain': 40, 'lat': 40.0, 'lon': -75.2})
        self.assertEqual(listener.engine.at, (40.0, -75.2))
        self.assertTrue(self.ask(m, op='run', action='status')['value']['location_set'])

    def test_a_bad_place_changes_nothing(self):
        path = os.path.join(self.dir, 'config.json')
        m, birds, mic, listener = self.module()
        for a in ({}, {'lat': 91, 'lon': 0}, {'lat': '40', 'lon': 0}, {'lat': True, 'lon': 0}, {'lat': float('nan'), 'lon': 0}):
            self.assertEqual(self.ask(m, op='run', action='place', args=a)['code'], 'bad_args')
        self.assertFalse(os.path.exists(path))
        with open(path, 'w') as f:
            f.write('{broken')
        self.assertEqual(self.ask(m, op='run', action='place', args={'lat': 40, 'lon': -75})['code'], 'failed')
        with open(path) as f:
            self.assertEqual(f.read(), '{broken')

    # the shared place, against a real registry

    def registry(self, birds='kyle'):
        by = {'birds': birds, 'hue': 'kyle'}
        reg = dr.Registry(os.path.join(self.dir, 'registry'), signed=lambda n: {'by': by.get(n, 'none')}, log=lambda *a: None)
        return reg, Shared(reg, 'birds')

    def kept(self):
        with open(os.path.join(self.dir, 'config.json')) as f:
            return json.load(f)

    def test_the_place_it_has_is_shared_at_its_start(self):
        with open(os.path.join(self.dir, 'config.json'), 'w') as f:
            json.dump({'lat': 40.0, 'lon': -75.2, 'gain': 40}, f)
        reg, shared = self.registry()
        self.module(shared=shared)
        self.assertEqual(Shared(reg, 'hue').get('tc.birds/place'), {'lat': 40.0, 'lon': -75.2})
        self.assertEqual(Shared(reg, 'lamp').get('tc.birds/place'), {'lat': 40.0, 'lon': -75.2})   # not a signed module

    def test_a_place_in_config_json_by_hand_is_shared_rounded(self):
        with open(os.path.join(self.dir, 'config.json'), 'w') as f:
            json.dump({'lat': 40.0412, 'lon': -75.1634}, f)
        _, shared = self.registry()
        self.module(shared=shared)
        self.assertEqual(shared.get('place'), {'lat': 40.0, 'lon': -75.2})

    def test_birds_place_changes_the_shared_one_too(self):
        reg, shared = self.registry()
        m, *_ = self.module(shared=shared)
        self.assertIsNone(shared.get('place'))
        self.ask(m, op='run', action='place', args={'lat': 40.04, 'lon': -75.16})
        self.assertEqual(Shared(reg, 'hue').get('tc.birds/place'), {'lat': 40.0, 'lon': -75.2})

    def test_an_ai_changes_or_deletes_the_shared_one_and_birds_follows(self):
        reg, shared = self.registry()
        m, birds, _, listener = self.module(shared=shared)
        self.ask(m, op='run', action='place', args={'lat': 40, 'lon': -75.2})
        ai = lambda op, **a: reg.handle({'op': op, 'name': 'tc.birds/place', **a}, [], 'kyle-helper')
        ai('ai.write', value={'lat': 51.5, 'lon': -0.1}, checked=True)
        shared.changed(['tc.birds/place'])
        self.assertEqual((listener.engine.at, birds.c['lat'], self.kept()['lat']), ((51.5, -0.1), 51.5, 51.5))
        ai('ai.delete')
        shared.changed(['tc.birds/place'])
        self.assertEqual((listener.engine.at, birds.c['lat'], self.kept()['lat']), ((None, None), None, None))
        self.assertFalse(self.ask(m, op='run', action='status')['value']['location_set'])
        self.module(shared=Shared(reg, 'birds'))   # a restart doesn't bring it back
        self.assertIsNone(shared.get('place'))

    def test_what_the_pi_asks_before_an_ai_changes_it(self):
        _, shared = self.registry()
        m, *_ = self.module(shared=shared)
        check = lambda v: self.ask(m, op='shared.check', name='tc.birds/place', value=v)
        self.assertTrue(check({'lat': 51.5, 'lon': -0.1})['ok'])
        for v in ({'lat': 51.5074, 'lon': -0.1}, {'lat': 91, 'lon': 0}, {'lat': 51.5}, {'lat': True, 'lon': 0}, {'lat': 51.5, 'lon': 0, 'street': 'x'},
                  {'lat': float('nan'), 'lon': 0}, 'here'):
            self.assertFalse(check(v)['ok'], v)

    def test_birds_works_with_the_registry_down_and_shares_later(self):
        reg, shared = self.registry()
        shared.down = True
        m, *_ = self.module(shared=shared)
        self.assertEqual(self.ask(m, op='run', action='place', args={'lat': 40, 'lon': -75.2})['value']['lat'], 40.0)
        self.assertEqual(self.kept()['lat'], 40.0)
        shared.down = False
        self.ask(m, op='run', action='status')
        self.assertEqual(shared.get('place'), {'lat': 40.0, 'lon': -75.2})

    def test_a_copy_that_isnt_signed_shares_under_its_own_name(self):
        reg, shared = self.registry(birds='none')
        m, *_ = self.module(shared=shared)
        self.ask(m, op='run', action='place', args={'lat': 40, 'lon': -75.2})
        self.assertIsNone(Shared(reg, 'hue').get('tc.birds/place'))
        self.assertEqual(Shared(reg, 'hue').get('birds/place'), {'lat': 40.0, 'lon': -75.2})


if __name__ == '__main__':
    unittest.main()
