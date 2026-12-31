"""The Pi's own connection to Kyle (0.25): its copy of the cookie, commands with no page, and settings for the website.
Run: python3 -m unittest discover -s pi/test"""
import http.server, importlib.machinery, importlib.util, json, os, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
sys.path.insert(0, os.path.join(HERE, '..'))
import device_module as dm

loader = importlib.machinery.SourceFileLoader('helper_base', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_base', loader))
loader.exec_module(h)
h.log = lambda *a: None


class Page:
    dead = False


class Login(unittest.TestCase):
    def test_the_browsers_is_kept_and_wins(self):
        path = os.path.join(tempfile.mkdtemp(), 'login')
        now, page = ['one'], Page()
        real, h.screen_cookie = h.screen_cookie, lambda p: now[0]
        try:
            l = h.Login(path)
            self.assertIsNone(l.get())                       # never paired, no page
            self.assertEqual(l.get(page), 'one')
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(h.Login(path).get(), 'one')     # after a restart, with no page
            now[0] = 'two'                                   # paired again
            self.assertEqual(l.get(page), 'two')
            self.assertEqual(h.Login(path).get(), 'two')
            now[0] = None                                    # the page is still loading
            self.assertEqual(l.get(page), 'two')
        finally:
            h.screen_cookie = real


class Kyle(http.server.BaseHTTPRequestHandler):
    """Kyle's end: an event stream, and acks."""
    commands, acks, asked, protocol_version = [], [], [], 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.asked.append((self.path, self.headers.get('Cookie')))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(b': hello\n\n')
        for c in self.commands:
            self.wfile.write(f'event: command\ndata: {json.dumps(c)}\n\n'.encode())
        self.wfile.write(b'event: refresh\ndata: {"board": "x"}\n\nevent: command\ndata: {broken\n\n')
        self.close_connection = True

    def do_POST(self):
        self.acks.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'{}')


class Commands(unittest.TestCase):
    def setUp(self):
        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Kyle)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.old = h.SERVER, h.login, h.root, h.play, h.modules.shared
        h.SERVER = f'http://127.0.0.1:{self.httpd.server_port}'
        h.login = type('L', (), {'get': staticmethod(lambda page=None: 'sekrit')})
        h.modules.shared = lambda action, a: {'items': []}
        self.rooted, self.played = [], []
        h.root = lambda op, a=None, **k: self.rooted.append((op, a)) or {}
        h.play = self.played.append
        Kyle.commands, Kyle.acks, Kyle.asked = [], [], []

    def tearDown(self):
        h.SERVER, h.login, h.root, h.play, h.modules.shared = self.old
        self.httpd.shutdown()
        self.httpd.server_close()

    def send(self, *commands):
        Kyle.commands = [{'v': 1, 'type': 'command', 'id': f'c{i}', 'module': m, 'action': a, 'args': args} for i, (m, a, args) in enumerate(commands)]
        h.Base(cookie=lambda: 'sekrit').listen('sekrit')
        end = time.time() + 5
        while len(Kyle.acks) < len(commands) and time.time() < end:
            time.sleep(0.02)
        return {a['id']: a for a in Kyle.acks}

    def test_commands_run_and_are_answered_with_no_page(self):
        self.assertIsNone(h.apps.page)
        a = self.send(('chime', 'play', {'sound': 'chime'}), ('shared', 'read', {}), ('client', 'update', {}), ('modules', 'add', {'name': 'birds'}))
        self.assertEqual(Kyle.asked, [('/screen/events?part=base', 'kyle_screen=sekrit')])
        self.assertEqual({x['status'] for x in a.values()}, {'done'})
        self.assertEqual(a['c1'], {'v': 1, 'type': 'ack', 'id': 'c1', 'status': 'done', 'result': {'items': []}})
        self.assertIn('update.start', [o for o, _ in self.rooted])
        self.assertIn(('modules.add', {'name': 'birds'}), self.rooted)
        self.assertEqual(self.played, ['chime'])

    def test_only_what_is_the_pis_own(self):
        asked = [('live', 'look', {}), ('wifi', 'scan', {}), ('app', 'keys', {}), ('screen', 'sleep', {}), ('mic', 'start', {}), ('status', 'dismiss', {}), ('nothing', 'here', {})]
        a = self.send(*asked)
        self.assertEqual([x['status'] for x in a.values()], ['failed'] * len(asked))
        self.assertEqual(self.rooted, [])

    def test_one_answer_even_when_it_breaks(self):
        h.modules.shared = lambda action, a: 1 / 0
        a = self.send(('shared', 'read', {}))
        self.assertEqual((a['c0']['status'], len(Kyle.acks)), ('failed', 1))

    def test_the_answer_is_tried_again(self):
        got, slept = [0, 503, 200], []
        b = h.Base(cookie=lambda: 'x', ack=lambda body: (got.pop(0), None), sleep=slept.append)
        b.take({'id': 'c', 'module': 'shared', 'action': 'read', 'args': {}})
        self.assertEqual((got, slept), ([], [1, 3]))


class Website(unittest.TestCase):
    """settings.list, set and press as the device's page on the website sends them."""

    def setUp(self):
        self.old = h.panel, h.set_screen_brightness, h.rotate, h.power
        h.panel = lambda: (16, 31)
        self.set = []
        h.set_screen_brightness = self.set.append
        h.rotate = type('R', (), {'set': lambda s, d: self.set.append(('turn', d))})()
        h.power = h.Power()
        items = [{'type': 'number', 'key': 'volume', 'label': 'Volume', 'min': 0, 'max': 100, 'step': 10, 'try': 'test'}]
        self.ran = []

        def run(name, action, args, timeout=0):
            self.ran.append((name, action, args))
            if name == 'stuck':
                raise dm.ToolError('unavailable', 'stuck isn\'t answering.')
            return {'volume': 40}
        host = type('H', (), {'settings': lambda s: [('alarm', 'Alarm', items), ('stuck', 'Stuck', items)], 'run': lambda s, *a, **k: run(*a, **k)})()
        self.s = h.Settings(host, type('V', (), {'modes': {}})(), lambda *a, **k: {'degrees': 90})

    def tearDown(self):
        h.panel, h.set_screen_brightness, h.rotate, h.power = self.old

    def test_list(self):
        l = {m['module']: m for m in self.s.remote('list', {})['modules']}
        self.assertEqual(l['screens']['values'], {'brightness': 52, 'rotation': 90})
        self.assertEqual(l['alarm'], {'module': 'alarm', 'values': {'volume': 40}})
        self.assertEqual((l['stuck']['values'], l['stuck']['error']), ({}, 'stuck isn\'t answering.'))

    def test_set_and_press(self):
        self.assertEqual(self.s.remote('set', {'module': 'alarm', 'key': 'volume', 'value': 50}), {})
        self.assertEqual(self.s.remote('press', {'module': 'alarm', 'action': 'test', 'value': 60}), {})
        self.assertEqual(self.ran, [('alarm', 'settings', {'volume': 50}), ('alarm', 'test', {'volume': 60})])
        self.assertEqual(self.s.remote('set', {'module': 'screens', 'key': 'brightness', 'value': 30}), {})
        h.power.level = 5   # the night's dimming
        self.assertIn('Saved', self.s.remote('set', {'module': 'screens', 'key': 'brightness', 'value': 40})['note'])
        self.s.remote('set', {'module': 'screens', 'key': 'rotation', 'value': 180})
        self.assertEqual(self.set, [30, 40, ('turn', 180)])

    def test_refused(self):
        for a in ({'module': 'screens', 'key': 'wifi', 'value': 'x'}, {'module': 'screens', 'key': 'brightness', 'value': 0}, {'module': 'screens', 'key': 'rotation', 'value': 45},
                  {'module': 'alarm', 'key': 'volume', 'value': 500}, {'module': 'nope', 'key': 'volume', 'value': 5}):
            with self.assertRaises(h.AppError):
                self.s.remote('set', a)
        with self.assertRaises(h.AppError):
            self.s.remote('restart', {})
        self.assertEqual((self.set, self.ran), ([], []))


class NoScreen(unittest.TestCase):
    def test_unplugged_and_no_page_for_a_while(self):
        d = tempfile.mkdtemp()
        for card, state in (('card1-HDMI-A-1', 'disconnected'), ('card1-HDMI-A-2', 'disconnected')):
            os.makedirs(os.path.join(d, card))
            with open(os.path.join(d, card, 'status'), 'w') as f:
                f.write(state + '\n')
        long_ago = time.monotonic() - 1000
        h.has_screen.seen = long_ago
        self.assertFalse(h.has_screen(d, since=long_ago))
        self.assertTrue(h.has_screen(d, since=time.monotonic()))   # just started
        self.assertTrue(h.has_screen('/nowhere', since=long_ago))  # it can't tell
        h.apps.page = Page()
        try:
            self.assertTrue(h.has_screen(d, since=long_ago))
        finally:
            h.apps.page = None
        with open(os.path.join(d, 'card1-HDMI-A-1', 'status'), 'w') as f:
            f.write('connected\n')
        h.has_screen.seen = long_ago
        self.assertTrue(h.has_screen(d, since=long_ago))


if __name__ == '__main__':
    unittest.main()
