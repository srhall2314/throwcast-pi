"""Tests for live routes on the Pi (0.10): the helper's Publisher, with a stand-in for the publish process.

The publish process itself (kyle-pi-feeds publish: aiortc, PyAV's hardware H.264 encoder, Cloudflare) needs a Pi
and a pass from Kyle: test it there with KYLE_TEST_ROUTE (the live.publish args as JSON, from tools/mint.mjs in
as Kyle sends it). Without it, that test is skipped. Run: python3 -m unittest discover -s pi/test
"""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
os.environ['KYLE_FEEDS_PYTHON'] = sys.executable
os.environ['KYLE_FEEDS'] = os.path.join(HERE, '..', 'kyle-pi-feeds.py')
loader = importlib.machinery.SourceFileLoader('helper_publish', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
spec = importlib.util.spec_from_loader('helper_publish', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
LOGS = []
h.log = lambda *a: LOGS.append(' '.join(map(str, a)))


class FakeSidecar:
    made = []

    def __init__(self, args, on_msg, on_exit):
        self.args, self.on_msg, self.on_exit, self.sent, self.stopped = args, on_msg, on_exit, [], False
        FakeSidecar.made.append(self)

    def send(self, line):
        self.sent.append(json.loads(line))

    def stop(self):
        self.stopped = True


class FakeCamera:
    def __init__(self):
        self.session, self.state, self.error, self.opened, self.closed = 'S1', 'on', None, 0, 0
        self.lock = threading.RLock()

    def close(self):
        self.closed += 1

    def open(self):
        self.opened += 1
        self.state = 'on'

    def set(self, state, force=False):
        self.state = state


class FakeSense:
    def reading(self):
        return {'room': {'mic': 'listening', 'people': 2}}


class FakeMachine:
    def read(self):
        return {'cpu': 12, 'temp_c': 48.2}


ROUTE = {'route': 'r-1', 'worker': 'https://media.example', 'pass': 'P', 'kind': 'video', 'stream': 'camera',
         'track': 'v_x', 'to': 'Kitchen', 'until': '2026-12-16T15:00:00Z'}


class PublisherTest(unittest.TestCase):
    def setUp(self):
        FakeSidecar.made.clear()
        self.posts, self.inputs = [], []
        self.saved = (h.Sidecar, h.post_screen, h.post_input, h.publish_installed, h.CAMERA_FILE, h.camera_device)
        self.saved_public = h.public_host
        h.public_host = lambda host: host != 'printer.local'
        h.Sidecar = FakeSidecar
        h.post_screen = lambda body, timeout=15: self.posts.append(body) or {'ok': True}
        h.post_input = lambda inp, timeout=15: self.inputs.append(inp) or (True, False)
        h.publish_installed = lambda: True
        h.CAMERA_FILE = None
        h.camera_device = lambda sysfs='/sys/class/video4linux': '/dev/video0'
        self.cam = FakeCamera()
        self.p = h.Publisher(self.cam, FakeSense(), FakeMachine())

    def tearDown(self):
        h.Sidecar, h.post_screen, h.post_input, h.publish_installed, h.CAMERA_FILE, h.camera_device = self.saved
        h.public_host = self.saved_public

    def test_not_installed(self):
        h.publish_installed = lambda: False
        with self.assertRaises(h.AppError) as e:
            self.p.run('publish', dict(ROUTE))
        self.assertEqual(e.exception.code, 'unavailable')

    def test_video_lends_the_camera_and_reports_the_receipt(self):
        self.p.run('publish', dict(ROUTE))
        sc = FakeSidecar.made[-1]
        self.assertEqual(sc.args[0], 'publish')
        self.assertEqual(sc.args[1:3], ['--route', '-'])
        self.assertEqual(sc.sent[0]['track'], 'v_x', 'the route goes on stdin (review C17)')
        self.assertNotIn('P', sc.args, 'the pass is never on the command line')
        self.assertEqual(sc.args[3:], ['--device', '/dev/video0'])
        self.assertEqual((self.cam.closed, self.cam.state), (1, 'unavailable'), 'the camera feed lets go of the webcam')
        sc.on_msg({'published': 'RECEIPT'})
        self.assertEqual(self.posts[-1], {'v': 1, 'type': 'live', 'name': 'route', 'route': 'r-1', 'state': 'published', 'receipt': 'RECEIPT'})
        sc.on_msg({'control': {'steer': 0.2}})
        self.assertEqual(self.inputs[-1], {'kind': 'event', 'name': 'control', 'data': {'steer': 0.2}})
        self.p.run('extend', {'route': 'r-1', 'until': '2026-12-16T16:00:00Z'})
        self.assertEqual(sc.sent[-1], {'until': '2026-12-16T16:00:00Z'})
        self.p.run('unpublish', {'route': 'r-1'})
        self.assertTrue(sc.stopped)
        self.assertEqual(self.cam.opened, 1, 'the camera feed gets the webcam back')

    def test_no_camera(self):
        h.camera_device = lambda sysfs='/sys/class/video4linux': None
        with self.assertRaises(h.AppError):
            self.p.run('publish', dict(ROUTE))

    def test_test_mode_sends_a_pattern(self):
        h.CAMERA_FILE = '/tmp/photo.jpg'
        self.p.run('publish', dict(ROUTE))
        self.assertEqual(FakeSidecar.made[-1].args[3:], ['--pattern'])

    def test_data_route_feeds_readings(self):
        self.p.run('publish', {**ROUTE, 'route': 'r-2', 'kind': 'data', 'stream': 'machine', 'channel': 'd_x'})
        sc = FakeSidecar.made[-1]
        time.sleep(0.5)
        self.assertGreaterEqual(len(sc.sent), 3)
        self.assertEqual(sc.sent[0]['route'], 'r-2')
        self.assertEqual(sc.sent[1], {'data': {'cpu': 12, 'temp_c': 48.2}})
        self.assertEqual(self.cam.closed, 0, 'a data route leaves the camera alone')
        self.p.run('unpublish', {'route': 'r-2'})

    def test_the_pass_goes_only_to_a_public_https_worker(self):
        # Review C23.
        for w in ('http://media.example', 'https://printer.local', 'https://user:pw@media.example', 'media.example'):
            with self.assertRaises(h.AppError, msg=w):
                self.p.run('publish', {**ROUTE, 'worker': w})
        self.assertEqual(FakeSidecar.made, [])

    def test_unknown_stream(self):
        with self.assertRaises(h.AppError):
            self.p.run('publish', {**ROUTE, 'kind': 'data', 'stream': 'nope'})

    def test_a_failed_publisher_tells_kyle(self):
        self.p.run('publish', dict(ROUTE))
        FakeSidecar.made[-1].on_exit({'error': '/v1/publish: 403', 'state': 'unavailable'})
        self.assertEqual(self.posts[-1]['state'], 'failed')
        self.assertIn('403', self.posts[-1]['error'])
        self.assertEqual(self.cam.opened, 1)

    def test_tokens(self):
        self.assertIn('publish', h.feed_tokens({'mic': False, 'camera': False}))
        h.publish_installed = lambda: False
        self.assertNotIn('publish', h.feed_tokens({'mic': False, 'camera': False}))


@unittest.skipUnless(os.environ.get('KYLE_TEST_ROUTE'), 'needs KYLE_TEST_ROUTE (a live.publish from tools/mint.mjs) on a Pi')
class PublishProcessTest(unittest.TestCase):
    def test_publishes_the_pattern(self):
        p = subprocess.Popen([sys.executable, os.environ['KYLE_FEEDS'], 'publish', '--pattern', '--route', os.environ['KYLE_TEST_ROUTE']],
                             stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True)
        try:
            line = p.stdout.readline()
            self.assertIn('published', json.loads(line), line)
        finally:
            p.terminate()


if __name__ == '__main__':
    unittest.main()
