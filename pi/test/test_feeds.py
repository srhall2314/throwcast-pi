"""Tests for the Pi's feeds (0.9): mic, camera and sense in a live session. Run: python3 -m unittest discover -s pi/test

The device scans and readings run anywhere. The mic and camera tests run the real kyle-pi-feeds (numpy, OpenCV and
sherpa-onnx installed, and KYLE_FEEDS_MODELS naming the speech models, as install.sh puts them on a Pi) with a
speech file and a photo standing in for the hardware: KYLE_TEST_SPEECH (a WAV) and KYLE_TEST_PHOTO (a photo with a
face). Without them, those tests are skipped.
"""
import importlib.machinery, importlib.util, json, os, sys, tempfile, threading, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
os.environ['KYLE_FEEDS_PYTHON'] = sys.executable
os.environ['KYLE_FEEDS'] = os.path.join(HERE, '..', 'kyle-pi-feeds.py')
loader = importlib.machinery.SourceFileLoader('helper_feeds', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
spec = importlib.util.spec_from_loader('helper_feeds', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
LOGS = []
h.log = lambda *a: LOGS.append(' '.join(map(str, a)))

SPEECH = os.environ.get('KYLE_TEST_SPEECH')
PHOTO = os.environ.get('KYLE_TEST_PHOTO')


def have(*mods):
    try:
        for m in mods:
            __import__(m)
        return True
    except ImportError:
        return False


def write(root, path, text=''):
    p = os.path.join(root, path.lstrip('/'))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w') as f:
        f.write(text)
    return p


class Page:
    """What the page hears (window.__kyleMic and friends) and the live input posted to Kyle."""

    def __init__(self, over=False):
        self.evals, self.posts, self.over = [], [], over
        h.page_eval = self.evals.append
        h.post_input = self.post

    def post(self, input):
        self.posts.append(input)
        return True, self.over

    def pushed(self, name):
        return [json.loads(e.split(f'{name}(', 1)[1][:-1]) for e in self.evals if f'{name}(' in e and not e.endswith('(0)')]


def wait(cond, secs=60):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


class Devices(unittest.TestCase):
    def setUp(self):
        os.environ.pop('KYLE_CAMERA_DEVICE', None)

    def test_camera_is_the_usb_capture_node(self):
        root = tempfile.mkdtemp()
        devs = tempfile.mkdtemp()
        for name, where, index in (('video10', 'platform/codec', '0'), ('video0', 'usb1/1-1.3/video4linux', '0'), ('video1', 'usb1/1-1.3/video4linux', '1')):
            target = os.path.join(devs, where, name)
            os.makedirs(target)
            write(target, 'index', index)
            os.symlink(target, os.path.join(root, name))
        self.assertEqual(h.camera_device(root), '/dev/video0')
        os.remove(os.path.join(root, 'video0'))
        self.assertIsNone(h.camera_device(root))

    def test_a_touchscreen_is_told_from_a_mouse(self):
        def inputs(*devices):
            d = tempfile.mkdtemp()
            for i, (props, axes) in enumerate(devices):
                os.makedirs(f'{d}/input{i}/capabilities')
                for name, v in (('properties', props), ('capabilities/abs', axes)):
                    with open(f'{d}/input{i}/{name}', 'w') as f:
                        f.write(v + '\n')
            return h.touchscreen(d)
        self.assertFalse(inputs())
        self.assertFalse(inputs(('0', '0'), ('5', '260800000000003')))  # a remote or a mouse, a laptop's touchpad
        self.assertTrue(inputs(('0', '0'), ('2', '265800000000003')))   # a touchscreen
        self.assertTrue(inputs(('2', '2658000 3')))                     # on a 32-bit kernel

    def test_tokens(self):
        real = h.feeds_installed
        try:
            h.feeds_installed = lambda: True
            self.assertEqual(h.feed_tokens(True), ['mic', 'camera', 'sense'])
            self.assertEqual(h.feed_tokens(False), ['mic', 'sense'])   # a mic may come later, with no reload
            h.feeds_installed = lambda: False
            self.assertEqual(h.feed_tokens(True), ['sense'])
        finally:
            h.feeds_installed = real


class MachineTest(unittest.TestCase):
    def test_reading_from_proc_and_sys(self):
        root = tempfile.mkdtemp()
        write(root, '/sys/class/thermal/thermal_zone0/temp', '72500\n')
        write(root, '/proc/stat', 'cpu  100 0 100 800 0 0 0 0 0 0\n')
        write(root, '/proc/meminfo', 'MemTotal:  4000000 kB\nMemFree: 100 kB\nMemAvailable:  3000000 kB\n')
        write(root, '/proc/net/route', 'Iface\tDestination\tGateway\nwlan0\t00000000\t0101A8C0\nwlan0\t0001A8C0\t00000000\n')
        write(root, '/proc/net/wireless', 'Inter-| sta-|   Quality        |\n face | tus | link level noise |\n wlan0: 0000   52.  -58.  -256 0 0\n')
        write(root, '/proc/uptime', '3600.5 1000.0\n')
        m = h.Machine(root)
        first = m.read()
        self.assertNotIn('cpu', first)  # needs two looks
        write(root, '/proc/stat', 'cpu  200 0 200 1400 0 0 0 0 0 0\n')
        d = m.read()
        self.assertEqual(d['cpu'], 25)
        self.assertEqual(d['memory'], 25)
        self.assertEqual(d['temp_c'], 72.5)
        self.assertEqual(d['thermal'], 'fair')
        self.assertEqual((d['network'], d['wifi_rssi']), ('wifi', -58))
        self.assertEqual(d['uptime_s'], 3600)
        self.assertEqual(d['power'], 'ac')

    def test_thermal_bands(self):
        self.assertEqual([h.Machine.thermal(c) for c in (50, 75, 82, 90)], ['nominal', 'fair', 'serious', 'critical'])

    def test_no_route(self):
        root = tempfile.mkdtemp()
        write(root, '/proc/net/route', 'Iface\tDestination\n')
        self.assertEqual(h.Machine(root).network(), ('none', None))


class FakeMic:
    state, level, last_heard = 'listening', 0.0, None

    def __init__(self):
        self.levels = []


class FakeCamera:
    def __init__(self):
        self.state, self.room = 'on', {'people': 2, 'faces': 2, 'light': 0.4}

    def status(self):
        return {'state': self.state}


class FakeMachine:
    def read(self):
        return {'thermal': 'nominal', 'power': 'ac', 'network': 'wifi'}


class SenseTest(unittest.TestCase):
    def test_reading(self):
        mic, cam = FakeMic(), FakeCamera()
        s = h.Sense(mic, cam, FakeMachine())
        r = s.reading([0.7, 0.7, 0.2])  # loud 2 of 3: talking
        self.assertEqual(r['room']['sound_dbfs'], -39)  # mean 0.53 of -60..-20
        self.assertTrue(r['room']['talking'])
        self.assertEqual(r['room']['people'], 2)
        mic.state, cam.state = 'muted', 'off'
        r = s.reading([])
        self.assertEqual(r['room'], {'mic': 'muted', 'camera': 'off'})

    def test_watch_posts_on_change_and_stops_when_the_session_is_over(self):
        mic, cam = FakeMic(), FakeCamera()
        s = h.Sense(mic, cam, FakeMachine())
        posts = []
        s.session, s.gen = 'S1', 1

        def post(r):
            posts.append(r)
            return True, len(posts) >= 2
        t = threading.Thread(target=s.watch, args=('S1', 1, 0.01, post))
        t.start()
        time.sleep(0.12)
        cam.room = {'people': 3, 'faces': 3, 'light': 0.4}  # a change: a second reading before the minute
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual([p['room']['people'] for p in posts], [2, 3])
        self.assertEqual(posts[0]['session'], 'S1')
        self.assertIsNone(s.session)

    def test_a_session_kyle_ended_stops_its_camera_and_mic_too(self):
        # Review C7: after a page reload nobody sends the camera's stop; sense's "over" does.
        mic, cam = FakeMic(), FakeCamera()
        stopped = []
        mic.session, cam.session = 'S1', 'S1'
        mic.stop, cam.stop = (lambda: stopped.append('mic')), (lambda: stopped.append('camera'))
        s = h.Sense(mic, cam, FakeMachine())
        s.session, s.gen = 'S1', 1
        t = threading.Thread(target=s.watch, args=('S1', 1, 0.01, lambda r: (True, True)))
        t.start()
        t.join(2)
        self.assertEqual(sorted(stopped), ['camera', 'mic'])

    def test_another_sessions_mic_keeps_listening(self):
        mic, cam = FakeMic(), FakeCamera()
        stopped = []
        mic.session, cam.session = 'S2', None
        mic.stop = lambda: stopped.append('mic')
        s = h.Sense(mic, cam, FakeMachine())
        s.session, s.gen = 'S1', 1
        t = threading.Thread(target=s.watch, args=('S1', 1, 0.01, lambda r: (True, True)))
        t.start()
        t.join(2)
        self.assertEqual(stopped, [])

    def test_module_calls(self):
        s = h.Sense(FakeMic(), FakeCamera(), FakeMachine())
        with self.assertRaises(h.AppError):
            s.run('start', {})
        self.assertEqual(s.run('status', {}), {'on': False})
        self.assertEqual(s.run('now', {})['kind'], 'sense')


@unittest.skipUnless(SPEECH and have('numpy', 'sherpa_onnx'), 'set KYLE_TEST_SPEECH and install numpy + sherpa-onnx')
class MicTest(unittest.TestCase):
    def setUp(self):
        h.MIC_FILE = SPEECH
        self.page = Page()

    def test_lines_go_up_with_the_session(self):
        m = h.Mic()
        self.assertEqual(m.run('start', {'session': 'S1'})['state'], 'listening')
        self.assertEqual(self.page.pushed('__kyleMic'), [{'state': 'listening'}])
        self.assertTrue(wait(lambda: len(self.page.posts) >= 2))
        line = self.page.posts[0]
        # 0.16: a line of the transcript stream (Kyle device protocol, section 15).
        self.assertEqual((line['kind'], line['stream'], line['data']['who'], line['session']), ('stream', 'transcript', 'room', 'S1'))
        self.assertIn('nightfall', line['data']['text'].lower())
        self.assertLess(line['data']['start_ms'], line['data']['end_ms'])
        self.assertTrue(any('__kyleMicLevel(0.' in e for e in self.page.evals))
        m.run('stop', {})
        self.assertEqual(m.state, 'off')

    def test_mute_stops_the_mic_and_unmute_brings_it_back(self):
        m = h.Mic()
        m.run('start', {'session': 'S2'})
        proc = m.proc.p
        self.assertEqual(m.run('mute', {})['state'], 'muted')
        self.assertIsNotNone(proc.poll())  # the process ended: nothing hears the room
        n = len(self.page.posts)
        time.sleep(1)
        self.assertEqual(len(self.page.posts), n)
        self.assertEqual(m.run('unmute', {})['state'], 'listening')
        m.run('stop', {})

    def test_the_session_is_over(self):
        self.page.over = True
        m = h.Mic()
        m.run('start', {'session': 'S3'})
        self.assertTrue(wait(lambda: m.state == 'off'))
        self.assertIsNone(m.session)

    def test_same_session_again_keeps_mute(self):
        m = h.Mic()
        m.run('start', {'session': 'S4'})
        m.run('mute', {})
        self.assertEqual(m.run('start', {'session': 'S4'})['state'], 'muted')
        m.run('stop', {})


class MicWithout(unittest.TestCase):
    """A session on a Pi with no mic, or with a remote one it may not listen to."""

    def setUp(self):
        h.MIC_FILE, self.page, self.ok, self.opened = None, Page(), False, []
        test = self

        class Side:
            def __init__(self, args, msg, ended):
                self.args, self.msg, self.ended = args, msg, ended
                test.opened.append(self)
                threading.Timer(.05, msg, [{'ready': True}]).start()

            def stop(self):
                pass
        for name, v in (('Sidecar', Side), ('feeds_installed', lambda: True)):
            p = mock.patch.object(h, name, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(h.shared_mic, 'usable', lambda: self.ok)
        p.start()
        self.addCleanup(p.stop)

    def test_says_none_and_listens_once_there_is_one(self):
        m = h.Mic()
        self.assertEqual(m.run('start', {'session': 'S'}), {'state': 'none'})
        m.look()
        self.assertEqual((m.state, self.opened), ('none', []))
        self.ok = True
        m.look()
        self.assertEqual(m.state, 'listening')
        self.assertEqual(self.opened[0].args, ['mic', '--socket', h.shared_mic.path])
        self.assertEqual([x['state'] for x in self.page.pushed('__kyleMic')], ['none', 'listening'])

    def test_a_session_that_ended_doesnt_start_listening(self):
        m = h.Mic()
        m.run('start', {'session': 'S'})
        m.run('stop', {})
        self.ok = True
        m.look()
        self.assertEqual((m.state, self.opened), ('off', []))


@unittest.skipUnless(PHOTO and have('cv2'), 'set KYLE_TEST_PHOTO and install OpenCV')
class CameraTest(unittest.TestCase):
    def setUp(self):
        h.CAMERA_FILE = PHOTO
        self.page = Page()

    def test_still_counts_and_off(self):
        c = h.Camera()
        self.assertEqual(c.run('start', {'session': 'S1'})['state'], 'on')
        data = c.still()
        self.assertEqual(data[:2], b'\xff\xd8')
        self.assertTrue(any('__kyleCameraStill' in e for e in self.page.evals))
        self.assertTrue(wait(lambda: c.room is not None, 20))
        self.assertGreaterEqual(c.room['faces'], 1)
        self.assertEqual(c.run('mute', {})['state'], 'off')
        with self.assertRaises(h.AppError) as e:
            c.still()
        self.assertIn('turned off', str(e.exception))
        self.assertEqual(c.run('unmute', {})['state'], 'on')
        c.run('stop', {})
        self.assertEqual(c.status()['state'], 'off')
        self.assertEqual([p['state'] for p in self.page.pushed('__kyleCamera')], ['on', 'off', 'on', 'off'])

    def test_live_look_camera_uploads_the_still(self):
        c = h.Camera()
        h.camera, real = c, h.camera
        try:
            c.run('start', {'session': 'S1'})
            page = object.__new__(h.Page)
            sent = []
            page.upload = lambda cid, data, what: sent.append((cid, data, what)) or {'status': 'done'}
            replies = []
            page.reply = lambda rid, r: replies.append(r)
            cmd = {'id': 'C1', 'module': 'live', 'action': 'look', 'args': {'source': 'camera', 'session': 'S1'}}
            page.command(json.dumps({'id': 'r1', 'command': json.dumps(cmd)}))
            self.assertEqual(replies, [{'status': 'done'}])
            self.assertEqual(sent[0][0], 'C1')
            self.assertEqual(sent[0][2], 'live.look: camera still')
            c.run('mute', {})
            page.command(json.dumps({'id': 'r2', 'command': json.dumps(cmd)}))
            self.assertEqual(replies[1]['status'], 'failed')
            c.run('stop', {})
        finally:
            h.camera = real


class CameraWithout(unittest.TestCase):
    def test_no_camera_is_quiet_and_unavailable(self):
        h.CAMERA_FILE = None
        page = Page()
        real = h.camera_device
        try:
            h.camera_device = lambda: None
            c = h.Camera()
            self.assertEqual(c.run('start', {'session': 'S'})['state'], 'unavailable')
            with self.assertRaises(h.AppError):
                c.still()
        finally:
            h.camera_device = real


class Routing(unittest.TestCase):
    def test_feed_modules_answer_through_the_bridge(self):
        Page()
        page = object.__new__(h.Page)
        replies = []
        page.reply = lambda rid, r: replies.append(r)
        page.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'app', 'module': 'sense', 'action': 'status', 'args': {}})}))
        page.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'app', 'module': 'mic', 'action': 'start', 'args': {}})}))
        page.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'app', 'module': 'camera', 'action': 'zoom', 'args': {}})}))
        self.assertEqual(replies[0], {'status': 'done', 'value': {'on': False}})
        self.assertEqual((replies[1]['status'], replies[1]['code']), ('failed', 'bad_args'))
        self.assertEqual((replies[2]['status'], replies[2]['code']), ('failed', 'unavailable'))


if __name__ == '__main__':
    unittest.main()


class RingTest(unittest.TestCase):
    """Review C22: the mic's 30 s of history as a ring, read by absolute sample position."""

    def test_spans_match_a_plain_array(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy is on the Pi only')
        import random
        f = importlib.util.module_from_spec(importlib.util.spec_from_loader('feeds_ring', importlib.machinery.SourceFileLoader('feeds_ring', os.path.join(HERE, '..', 'kyle-pi-feeds.py'))))
        f.__spec__.loader.exec_module(f)
        r, ref = f.Ring(10, np), np.zeros(0, dtype=np.float32)
        for _ in range(300):
            a = np.arange(random.randint(1, 13), dtype=np.float32) + len(ref)
            r.add(a)
            ref = np.concatenate([ref, a])
            lo = random.randint(max(0, len(ref) - 14), len(ref))
            hi = random.randint(lo, len(ref))
            keep = max(lo, len(ref) - 10)
            self.assertTrue(np.array_equal(r.span(lo, hi), ref[keep:hi] if hi > keep else np.zeros(0)), (lo, hi, len(ref)))

