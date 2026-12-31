"""The services' sockets under a caller that opens connections and says nothing, and requests that carry the screen's
cookie when they're redirected. Run: python3 -m unittest discover -s pi/test"""
import http.server, importlib.machinery, importlib.util, os, pwd, resource, shutil, socket, sys, tempfile, threading, time, unittest, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import device_module, kyle_ipc

ME = pwd.getpwuid(os.getuid()).pw_name


@unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'the caller is known from the kernel only on Linux')
class Sockets(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix='ipc-')
        self.addCleanup(shutil.rmtree, self.t, True)

    def up(self, m, **k):
        path = os.path.join(self.t, m.__name__ + str(len(os.listdir(self.t))))
        threading.Thread(target=m.serve, args=(path, lambda msg, fds, user: {'ok': True, 'user': user}),
                         kwargs={'allow': {ME}, 'log': lambda *a: None, **k}, daemon=True).start()
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        time.sleep(0.05)
        return path

    def idle(self, path, n):
        out = []
        for _ in range(n):
            c = socket.socket(socket.AF_UNIX)
            c.settimeout(5)
            while True:
                try:
                    c.connect(path)
                    break
                except BlockingIOError:   # the queue's full for a moment
                    time.sleep(0.01)
            out.append(c)
        self.addCleanup(lambda: [c.close() for c in out])
        return out

    def test_one_caller_has_a_limit_and_gets_its_places_back(self):
        for m in (device_module, kyle_ipc):
            with self.subTest(m=m.__name__):
                path = self.up(m)
                idle = self.idle(path, m.MAX_OPEN)
                time.sleep(0.2)
                with self.assertRaises(m.IPCError):
                    m.call(path, {}, timeout=5)
                for c in idle:
                    c.close()
                time.sleep(0.3)
                self.assertTrue(m.call(path, {}, timeout=5)['ok'])

    def test_out_of_files_it_waits_and_goes_on(self):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        for m in (device_module, kyle_ipc):
            with self.subTest(m=m.__name__):
                path = self.up(m, allow=lambda u: True)
                first, c = socket.socket(socket.AF_UNIX), socket.socket(socket.AF_UNIX)
                c.settimeout(5)
                try:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (c.fileno() + 1, hard))   # not one more
                    held = []
                    while True:
                        try:
                            held.append(os.open(os.devnull, os.O_RDONLY))
                        except OSError:
                            break
                    first.connect(path)   # takes the place the waiting accept already has
                    c.connect(path)       # there's none for this one
                    time.sleep(0.5)
                    for f in held:
                        os.close(f)
                finally:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
                c.sendall(b'{}\n')
                self.assertIn(b'"ok": true', c.recv(1000))
                c.close()
                first.close()
                self.assertTrue(m.call(path, {}, timeout=5)['ok'])


class Cookie(unittest.TestCase):
    def test_the_screens_cookie_never_follows_a_redirect(self):
        loader = importlib.machinery.SourceFileLoader('helper_ipc', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
        h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_ipc', loader))
        loader.exec_module(h)
        got = []
        class Other(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(self.headers.get('Cookie'))
                self.send_response(200)
                self.end_headers()
            do_POST = do_GET
            def log_message(self, *a):
                pass
        other = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Other)
        class Kyle(Other):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', f'http://localhost:{other.server_port}/')
                self.end_headers()
            do_POST = do_GET
        kyle = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Kyle)
        for s in (other, kyle):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        h.SERVER = f'http://127.0.0.1:{kyle.server_port}'
        h.current_cookie, h.screen_cookie, h.login.get = (lambda: 'sekrit'), (lambda p: 'sekrit'), (lambda page=None: 'sekrit')
        self.assertEqual(h.as_screen('/screen/action', {})[0], 302)
        self.assertEqual(h.NoPage().upload('c1', 'QUJD', 'picture')['status'], 'failed')
        self.assertIsNone(h.apps.fetch_keys())
        with self.assertRaises(h.device_module.ToolError):
            h.fetch_file({'url': h.SERVER + '/screen/file/x', 'bytes': 1, 'sha256': '0' * 64})
        with self.assertRaises(urllib.error.HTTPError):
            h.Base(cookie=lambda: 'sekrit').listen('sekrit')
        self.assertEqual(got, [])


if __name__ == '__main__':
    unittest.main()
