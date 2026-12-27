"""Tests for who may use the native bridge (0.14.1): only the Kyle screen page, at the screen's own address and origin,
and the Pi's Wi-Fi file for wifi.* alone. Run: python3 -m unittest discover -s pi/test

With a browser, the real thing: KYLE_TEST_CHROME=/path/to/chrome runs the helper's own Page against a headless Chrome
and a local server standing in for Kyle (the screen page, an app's address on the same server, another site)."""
import http.server, importlib.machinery, importlib.util, json, os, queue, shutil, socket, subprocess, sys, tempfile, threading, time, unittest, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
sys.path.insert(0, os.path.join(HERE, '..'))


def load(name, screen_url, wifi_page='/usr/local/share/kyle-pi/wifi.html'):
    old = {k: os.environ.get(k) for k in ('KYLE_SCREEN_URL', 'KYLE_WIFI_PAGE')}
    os.environ['KYLE_SCREEN_URL'], os.environ['KYLE_WIFI_PAGE'] = screen_url, wifi_page
    try:
        loader = importlib.machinery.SourceFileLoader(name, os.path.join(HERE, '..', 'kyle-pi-helper.py'))
        spec = importlib.util.spec_from_loader(name, loader)
        h = importlib.util.module_from_spec(spec)
        loader.exec_module(h)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    h.log = lambda *a: None
    return h


h = load('helper_bridge', 'https://artifact.instantcontext.ai/screen')
KYLE = 'https://artifact.instantcontext.ai'
WIFI = 'file:///usr/local/share/kyle-pi/wifi.html'


class PageKind(unittest.TestCase):
    def test_the_screen_page_and_only_it(self):
        self.assertEqual(h.page_kind(KYLE + '/screen'), 'screen')
        self.assertEqual(h.page_kind(KYLE + '/screen/'), 'screen')
        self.assertEqual(h.page_kind(KYLE + '/screen?x=1#y'), 'screen')
        self.assertEqual(h.page_kind('https://ARTIFACT.instantcontext.ai/screen'), 'screen')
        # The same server also serves apps and previews: other people's pages, never the screen.
        for url in (KYLE + '/screen/app/tok/index.html', KYLE + '/screen/live/doc', KYLE + '/dev/preview/abc', KYLE + '/', KYLE + '/account'):
            self.assertIsNone(h.page_kind(url), url)

    def test_other_sites_and_lookalikes(self):
        for url in ('https://evil.example/screen', 'http://artifact.instantcontext.ai/screen', 'https://artifact.instantcontext.ai:8443/screen',
                    'https://artifact.instantcontext.ai.evil.example/screen', 'https://evil.example/?https://artifact.instantcontext.ai/screen',
                    'https://user@evil.example/screen', 'chrome-error://chromewebdata/', 'about:blank', 'data:text/html,hi', '', None, 5):
            self.assertIsNone(h.page_kind(url), url)

    def test_the_wifi_file(self):
        self.assertEqual(h.page_kind(WIFI), 'wifi')
        self.assertEqual(h.page_kind(WIFI + '?offline=1'), 'wifi')
        for url in ('file:///tmp/wifi.html', WIFI + '/../x', 'file:///usr/local/share/kyle-pi/wifi.html.evil', 'file:///etc/passwd'):
            self.assertIsNone(h.page_kind(url), url)

    def test_the_settings_file(self):
        s = 'file:///usr/local/share/kyle-pi/settings.html'
        self.assertEqual(h.page_kind(s), 'settings')
        self.assertEqual(h.page_kind(s, 'file://'), 'settings')
        self.assertIsNone(h.page_kind(s, KYLE))
        for url in ('file:///tmp/settings.html', s + '.evil', s + '/../wifi.html'):
            self.assertIsNone(h.page_kind(url), url)

    def test_the_documents_own_origin_must_agree(self):
        self.assertEqual(h.page_kind(KYLE + '/screen', KYLE), 'screen')
        # A sandboxed copy of the address has an opaque origin.
        for origin in ('null', '', '://', 'https://evil.example'):
            self.assertIsNone(h.page_kind(KYLE + '/screen', origin), origin)
        self.assertEqual(h.page_kind(WIFI, 'file://'), 'wifi')
        self.assertIsNone(h.page_kind(WIFI, KYLE))


class FakeWS:
    def __init__(self):
        self.q, self.sent = queue.Queue(), []

    def send(self, obj):
        self.sent.append(obj)
        if 'id' in obj and obj['id']:
            self.q.put({'id': obj['id'], 'result': {}})  # every call answered, as Chromium does

    def recv(self):
        m = self.q.get()
        if m is None:
            raise ConnectionError('closed')
        return m


class Gate(unittest.TestCase):
    """Page.read: which bridge calls reach Page.command, and as what."""

    def page(self, url):
        p = h.Page.__new__(h.Page)
        p.ws, p.cover_script, p.next, p.waiting = FakeWS(), None, 0, {}
        p.cv, p.contexts, p.main_frame, p.url = threading.Condition(), {}, 'F1', url
        p.ran = []
        p.command = lambda payload, kind='screen': p.ran.append((json.loads(json.loads(payload)['command'])['module'], kind))
        threading.Thread(target=p.read, daemon=True).start()
        self.addCleanup(lambda: p.ws.q.put(None))
        return p

    def context(self, p, cid, frame='F1', default=True, origin=KYLE):
        p.ws.q.put({'method': 'Runtime.executionContextCreated', 'params': {'context': {'id': cid, 'origin': origin, 'auxData': {'frameId': frame, 'isDefault': default}}}})

    def call(self, p, cid, module='chime'):
        payload = json.dumps({'id': 'x', 'command': json.dumps({'id': 'c', 'module': module, 'action': 'play', 'args': {}})})
        p.ws.q.put({'method': 'Runtime.bindingCalled', 'params': {'name': 'kylePiSend', 'executionContextId': cid, 'payload': payload}})
        time.sleep(0.15)

    def test_the_screen_page_is_answered(self):
        p = self.page(KYLE + '/screen')
        self.context(p, 1)
        self.call(p, 1)
        self.assertEqual(p.ran, [('chime', 'screen')])

    def test_an_apps_frame_is_refused(self):
        p = self.page(KYLE + '/screen')
        self.context(p, 1)
        self.context(p, 2, frame='F2', origin='null')
        self.call(p, 2)
        self.assertEqual(p.ran, [])

    def test_another_site_in_the_tab_is_refused(self):
        p = self.page(KYLE + '/screen')
        self.context(p, 1)
        p.ws.q.put({'method': 'Runtime.executionContextsCleared', 'params': {}})
        p.ws.q.put({'method': 'Page.frameNavigated', 'params': {'frame': {'id': 'F1', 'url': 'https://evil.example/screen'}}})
        self.context(p, 5, origin='https://evil.example')
        for module in ('client', 'wifi', 'printer', 'app', 'mic'):
            self.call(p, 5, module)
        self.assertEqual(p.ran, [])

    def test_an_app_opened_on_its_own_is_refused(self):
        # The app's address on Kyle's server, as the tab's own page: sandboxed by its CSP (an opaque origin), and not /screen anyway.
        p = self.page(KYLE + '/screen')
        p.ws.q.put({'method': 'Page.frameNavigated', 'params': {'frame': {'id': 'F1', 'url': KYLE + '/screen/app/tok/index.html'}}})
        self.context(p, 7, origin='null')
        self.call(p, 7, 'client')
        self.assertEqual(p.ran, [])

    def test_a_subframe_navigating_changes_nothing(self):
        p = self.page(KYLE + '/screen')
        self.context(p, 1)
        p.ws.q.put({'method': 'Page.frameNavigated', 'params': {'frame': {'id': 'F2', 'parentId': 'F1', 'url': 'https://evil.example/'}}})
        self.call(p, 1)
        self.assertEqual(p.ran, [('chime', 'screen')])

    def test_the_wifi_page_is_marked_as_such(self):
        p = self.page(WIFI + '?offline=1')
        self.context(p, 3, origin='file://')
        self.call(p, 3, 'wifi')
        self.assertEqual(p.ran, [('wifi', 'wifi')])


class WifiPageScope(unittest.TestCase):
    """Page.command: from the Wi-Fi page, wifi.* only."""

    def test_only_wifi_from_the_wifi_page(self):
        p = h.Page.__new__(h.Page)
        replies = []
        p.reply = lambda rid, r: replies.append(r)
        went = []
        p.go = lambda url: went.append(url)
        for module, action in (('client', 'reset'), ('client', 'restart'), ('printer', 'print'), ('app', 'source'), ('mic', 'start'), ('screen', 'sleep'), ('client', 'update')):
            p.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'c', 'module': module, 'action': action, 'args': {}})}), 'wifi')
        self.assertEqual([r['status'] for r in replies], ['failed'] * 7)
        self.assertTrue(all(r.get('code') == 'not_allowed' for r in replies))
        replies.clear()
        p.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'c', 'module': 'wifi', 'action': 'done', 'args': {}})}), 'wifi')
        self.assertEqual(replies, [{'status': 'done'}])
        self.assertEqual(went, [h.SCREEN_URL])


class SettingsPageScope(unittest.TestCase):
    """Page.command: the settings page asks for settings.* and wifi.*; the screen page only opens it."""

    def page(self):
        p = h.Page.__new__(h.Page)
        p.replies, p.went = [], []
        p.reply = lambda rid, r: p.replies.append(r)
        p.go = lambda url: p.went.append(url)
        return p

    def ask(self, p, module, action, kind, args=None):
        p.command(json.dumps({'id': 'r', 'command': json.dumps({'id': 'c', 'module': module, 'action': action, 'args': args or {}})}), kind)
        return p.replies[-1]

    def test_settings_page(self):
        p = self.page()
        for module, action in (('client', 'reset'), ('client', 'restart'), ('printer', 'print'), ('app', 'source'), ('screen', 'sleep'), ('display', 'rotate')):
            self.assertEqual(self.ask(p, module, action, 'settings').get('code'), 'not_allowed', (module, action))
        self.assertEqual(self.ask(p, 'settings', 'done', 'settings'), {'status': 'done'})
        self.assertEqual(p.went[-1], h.SCREEN_URL)
        self.ask(p, 'settings', 'wifi', 'settings', {'view': 'rotate'})
        self.assertTrue(p.went[-1].endswith('wifi.html?rotate=1&back=settings'), p.went[-1])
        self.ask(p, 'settings', 'wifi', 'settings')
        self.assertTrue(p.went[-1].endswith('wifi.html?back=settings'), p.went[-1])
        self.assertEqual(self.ask(p, 'settings', 'nosuch', 'settings').get('code'), 'unknown')

    def test_wifi_page_goes_back_to_settings_only_when_asked(self):
        p = self.page()
        self.ask(p, 'wifi', 'done', 'wifi', {'to': 'settings'})
        self.assertEqual(p.went[-1], h.settings_page_url())
        self.ask(p, 'wifi', 'done', 'wifi')
        self.assertEqual(p.went[-1], h.SCREEN_URL)
        self.assertEqual(self.ask(p, 'settings', 'open', 'wifi').get('code'), 'not_allowed')

    def test_screen_page_only_opens_settings(self):
        p = self.page()
        for action in ('set', 'press', 'restart', 'brightness', 'list'):
            self.assertEqual(self.ask(p, 'settings', action, 'screen').get('code'), 'not_allowed', action)
        self.assertEqual(self.ask(p, 'settings', 'open', 'screen'), {'status': 'done'})
        self.assertEqual(p.went, [h.settings_page_url()])


CHROME = os.environ.get('KYLE_TEST_CHROME')


@unittest.skipUnless(CHROME and os.path.exists(CHROME or ''), 'KYLE_TEST_CHROME=<a Chrome or Chromium binary> runs the bridge against a real browser')
class RealBrowser(unittest.TestCase):
    """The helper's own Page and WS against headless Chrome: who gets an answer from KyleNative."""

    @classmethod
    def setUpClass(cls):
        pages = {
            '/screen': '<title>screen</title><iframe sandbox="allow-scripts" src="/screen/app/tok/index.html"></iframe>',
            '/screen/app/tok/index.html': '<title>app</title>',
            '/other': '<title>other</title>',
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = pages.get(self.path.split('?')[0])
                self.send_response(200 if body is not None else 404)
                self.send_header('Content-Type', 'text/html')
                if self.path.startswith('/screen/app/'):
                    self.send_header('Content-Security-Policy', "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'")
                self.end_headers()
                self.wfile.write((body or 'no').encode())

            def log_message(self, *a):
                pass

        cls.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]
        s = socket.socket(); s.bind(('127.0.0.1', 0)); cls.cdp = s.getsockname()[1]; s.close()
        cls.profile = tempfile.mkdtemp()
        cls.wifi = os.path.join(cls.profile, 'wifi.html')
        with open(cls.wifi, 'w') as f:
            f.write('<title>wifi</title>')
        cls.h = load('helper_bridge_real', f'http://127.0.0.1:{cls.port}/screen', cls.wifi)
        cls.h.CDP = ('127.0.0.1', cls.cdp)
        cls.chrome = subprocess.Popen([CHROME, '--headless=new', f'--remote-debugging-port={cls.cdp}', f'--user-data-dir={cls.profile}', '--no-first-run',
                                       f'http://127.0.0.1:{cls.port}/screen'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                if cls.h.page_kind((cls.h.screen_target() or {}).get('url')) == 'screen':
                    break
            except Exception:
                pass
            time.sleep(0.1)
        time.sleep(1)  # the page and its frame load
        cls.page = cls.h.Page(cls.h.screen_target()['webSocketDebuggerUrl'])
        cls.page.setup()
        cls.ran = []
        real = cls.page.command

        def command(payload, kind='screen'):
            cls.ran.append((json.loads(json.loads(payload)['command'])['module'], kind))
            return real(payload, kind)
        cls.page.command = command

    @classmethod
    def tearDownClass(cls):
        cls.chrome.terminate()
        cls.chrome.wait(10)
        cls.srv.shutdown()
        shutil.rmtree(cls.profile, ignore_errors=True)

    ASK = """(function () {
      if (!window.KyleNative) return Promise.resolve('no bridge');
      return Promise.race([
        window.KyleNative.run(JSON.stringify({ id: 'c', module: %s, action: 'nothing', args: {} })).then(function (r) { return 'answered: ' + (r.error || r.status); }),
        new Promise(function (res) { setTimeout(function () { res('no answer'); }, 1200); })
      ]);
    })()"""

    def ask(self, module='nosuch', context=None):
        params = {'expression': self.ASK % json.dumps(module), 'awaitPromise': True, 'returnByValue': True}
        if context:
            params['contextId'] = context
        r = self.page.call('Runtime.evaluate', params, timeout=5)
        return r['result']['result'].get('value')

    def go(self, url):
        self.page.call('Page.navigate', {'url': url})
        time.sleep(1.2)

    def test_1_the_screen_page_gets_the_bridge(self):
        self.assertEqual(self.ask(), 'answered: This Pi has no nosuch.nothing.')

    def test_2_an_app_frame_in_it_does_not(self):
        frame = next((cid for cid, (fid, default, origin) in list(self.page.contexts.items()) if fid != self.page.main_frame and default), None)
        if frame is None:
            return  # this Chrome runs the sandboxed frame in its own process: the tab's connection can't even see it
        self.assertEqual(self.ask(context=frame), 'no bridge')
        # Even calling the binding itself from the frame goes nowhere.
        n = len(self.ran)
        self.page.call('Runtime.evaluate', {'contextId': frame, 'expression': "kylePiSend(JSON.stringify({id:'z',command:JSON.stringify({id:'c',module:'nosuch',action:'nothing',args:{}})}))"})
        time.sleep(0.5)
        self.assertEqual(len(self.ran), n)

    def test_3_another_site_in_the_tab_does_not(self):
        n = len(self.ran)
        self.go(f'http://localhost:{self.port}/other')  # another origin (localhost is not 127.0.0.1)
        self.assertEqual(self.ask('client'), 'no answer')
        self.go(f'http://localhost:{self.port}/screen')  # the right path on the wrong origin
        self.assertEqual(self.ask('client'), 'no answer')
        self.assertEqual(len(self.ran), n)

    def test_4_an_app_opened_on_its_own_does_not(self):
        n = len(self.ran)
        self.go(f'http://127.0.0.1:{self.port}/screen/app/tok/index.html')
        self.assertEqual(self.ask('client'), 'no answer')
        self.assertEqual(len(self.ran), n)

    def test_5_the_wifi_file_gets_wifi_only(self):
        self.go('file://' + self.wifi)
        self.assertRegex(self.ask('client'), r'^answered: The wifi page can')
        self.assertEqual(self.ran[-1], ('client', 'wifi'))

    def test_6_back_on_the_screen_it_works_again(self):
        self.go(f'http://127.0.0.1:{self.port}/screen')
        self.assertEqual(self.ask(), 'answered: This Pi has no nosuch.nothing.')


if __name__ == '__main__':
    unittest.main()
