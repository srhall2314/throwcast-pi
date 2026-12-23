"""Tests for kyle-pi-helper's screen-app half: the proxy, the key file, the store. Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, io, json, os, stat, sys, tempfile, unittest, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = tempfile.mkdtemp()
os.environ['KYLE_PI_STATE'] = STATE
loader = importlib.machinery.SourceFileLoader('helper', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
spec = importlib.util.spec_from_loader('helper', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
h.log = lambda *a: LOGS.append(' '.join(map(str, a)))
LOGS = []

KEY = 'sk-secret-123'
PINNED = {'hosts': ['api.example.com'], 'auth': {'in': 'query', 'name': 'appid'}, 'key': KEY, 'ttl': 600, 'rate': '3/hour', 'methods': ['GET']}
DECLARED = {'hosts': ['api.example.com'], 'auth': {'in': 'query', 'name': 'appid'}, 'ttl': 600, 'rate': '3/hour'}


class Resp(io.BytesIO):
    def __init__(self, status, body, ctype='application/json'):
        super().__init__(body.encode())
        self.status = status
        self.headers = {'Content-Type': ctype}
    def __enter__(self): return self
    def __exit__(self, *a): pass


class Opener:
    def __init__(self):
        self.calls, self.fail = [], False
    def open(self, req, timeout=None):
        self.calls.append(req)
        if self.fail:
            raise urllib.error.URLError('offline')
        return Resp(200, json.dumps({'temp': 21}))


class FakeKeys:
    def __init__(self, keys): self.keys, self.refreshed = keys, 0
    def get(self, name): return self.keys.get(name)
    def refresh(self, force=False): self.refreshed += 1


def proxy(keys=None, clock=None):
    o = Opener()
    p = h.Proxy(FakeKeys({'weather': PINNED} if keys is None else keys), opener=o, clock=clock or (lambda: 1000.0), public=lambda host: host != 'printer.lan.example')
    return p, o


def args(**k):
    a = {'source': 'weather', 'method': 'GET', 'path': '/data/2.5/weather', 'query': {'q': 'Paris'}, 'declared': DECLARED}
    a.update(k)
    return a


class ProxyTest(unittest.TestCase):
    def setUp(self):
        LOGS.clear()
        import shutil
        shutil.rmtree(h.CACHE_DIR, ignore_errors=True)

    def test_adds_the_pinned_key_and_logs_without_it(self):
        p, o = proxy()
        r = p.request('weather', args())
        self.assertEqual(r, {'ok': True, 'status': 200, 'data': {'temp': 21}, 'cached': False})
        self.assertEqual(o.calls[0].full_url, 'https://api.example.com/data/2.5/weather?q=Paris&appid=sk-secret-123')
        self.assertFalse(any(KEY in l for l in LOGS), LOGS)

    def test_header_auth(self):
        p, o = proxy({'weather': {**PINNED, 'auth': {'in': 'header', 'name': 'Authorization', 'prefix': 'Bearer '}}})
        p.request('weather', args())
        self.assertEqual(o.calls[0].get_header('Authorization'), 'Bearer ' + KEY)
        self.assertNotIn(KEY, o.calls[0].full_url)

    def test_uses_pinned_hosts_not_the_apps(self):
        p, o = proxy()
        with self.assertRaises(h.AppError) as e:
            p.request('weather', args(host='evil.example.net', declared={**DECLARED, 'hosts': ['evil.example.net']}))
        self.assertEqual(e.exception.code, 'host_not_allowed')
        self.assertEqual(o.calls, [])

    def test_paths_that_leave_the_host(self):
        p, _ = proxy()
        for bad in ['//evil.com/x', 'x', '/a@evil.com', '/a?b=1', '/a\\b', '/a#x']:
            with self.assertRaises(h.AppError, msg=bad):
                p.request('weather', args(path=bad))

    def test_app_cant_set_the_key_param(self):
        p, _ = proxy()
        with self.assertRaises(h.AppError):
            p.request('weather', args(query={'appid': 'mine'}))

    def test_method_not_allowed(self):
        p, _ = proxy()
        with self.assertRaises(h.AppError) as e:
            p.request('weather', args(method='POST'))
        self.assertEqual(e.exception.code, 'method_not_allowed')

    def test_no_key_yet(self):
        p, _ = proxy({})
        with self.assertRaises(h.AppError) as e:
            p.request('weather', args())
        self.assertEqual(e.exception.code, 'unavailable')

    def test_a_key_signs_only_the_apps_it_came_with(self):
        # Review S1: Kyle lists the owner's apps that declare the source; another app with a source of that name gets no key.
        p, o = proxy({'weather': {**PINNED, 'apps': ['weather-board']}})
        self.assertTrue(p.request('weather-board', args())['ok'])
        with self.assertRaises(h.AppError) as e:
            p.request('other-app', args())
        self.assertEqual(e.exception.code, 'unavailable')
        self.assertEqual(len(o.calls), 1)

    def test_a_guests_app_gets_no_key(self):
        # Review S1: the page marks a lease guest's app; even with the owner's app id it gets no keyed source.
        p, o = proxy({'weather': {**PINNED, 'apps': ['weather-board']}})
        with self.assertRaises(h.AppError) as e:
            p.request('weather-board', args(guest=True))
        self.assertEqual(e.exception.code, 'unavailable')
        self.assertEqual(o.calls, [])

    def test_a_host_on_the_lan_is_refused(self):
        # Review C10: hosts are checked by address, not only by name.
        p, o = proxy({})
        lan = {'hosts': ['printer.lan.example'], 'auth': None}
        with self.assertRaises(h.AppError) as e:
            p.request('app-x', {'source': 'lan', 'method': 'GET', 'path': '/', 'declared': lan})
        self.assertEqual(e.exception.code, 'host_not_allowed')
        self.assertEqual(o.calls, [])

    def test_a_keyless_rate_is_capped(self):
        p, _ = proxy({})
        d = p.definition({'source': 'free', 'declared': {'hosts': ['api.example.com'], 'auth': None, 'rate': '999999/second'}})
        self.assertEqual(d['rate'], '60/minute')
        d = p.definition({'source': 'free', 'declared': {'hosts': ['api.example.com'], 'auth': None, 'rate': '30/minute'}})
        self.assertEqual(d['rate'], '30/minute')

    def test_the_cache_is_pruned_oldest_first(self):
        p, _ = proxy()
        folder = os.path.join(h.CACHE_DIR, 'prune-test')
        os.makedirs(folder, exist_ok=True)
        for i in range(h.CACHE_FILES + 5):
            path = os.path.join(folder, f'{i:04d}.json')
            open(path, 'w').write('{}')
            os.utime(path, (1000 + i, 1000 + i))
        p.prune(folder)
        left = sorted(os.listdir(folder))
        self.assertEqual(len(left), h.CACHE_FILES)
        self.assertEqual(left[0], '0005.json')

    def test_undeclared(self):
        p, _ = proxy()
        with self.assertRaises(h.AppError) as e:
            p.request('weather', args(declared=None))
        self.assertEqual(e.exception.code, 'not_declared')

    def test_cache_rate_and_offline(self):
        now = [1000.0]
        p, o = proxy(clock=lambda: now[0])
        p.request('weather', args())
        self.assertTrue(p.request('weather', args())['cached'])
        self.assertEqual(len(o.calls), 1)
        now[0] += 700  # past the ttl
        o.fail = True
        r = p.request('weather', args())
        self.assertTrue(r['cached'] and r['stale'] and r['data'] == {'temp': 21})
        o.fail = False
        p.request('weather', args(query={'q': 'Rome'}))
        with self.assertRaises(h.AppError) as e:  # 3/hour: the 4th call (offline counted, as it was attempted)
            p.request('weather', args(query={'q': 'Oslo'}))
        self.assertEqual(e.exception.code, 'rate_limited')

    def test_no_key_source_uses_the_manifest(self):
        p, o = proxy({})
        p.request('weather', args(declared={'hosts': ['open.example.org'], 'auth': None}))
        self.assertEqual(o.calls[0].full_url, 'https://open.example.org/data/2.5/weather?q=Paris')

    def test_cache_files_are_private(self):
        p, _ = proxy()
        p.request('weather', args())
        f = p.cache_path('weather', 'https://api.example.com/data/2.5/weather?q=Paris')
        self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        self.assertNotIn(KEY, open(f).read())


class KeysTest(unittest.TestCase):
    def test_key_file_is_root_only_and_kept_offline(self):
        got = [{'applet': 'a1', 'keys': {'weather': PINNED}}]
        k = h.Keys(lambda: got[0])
        self.assertTrue(k.refresh(force=True))
        self.assertEqual(stat.S_IMODE(os.stat(h.KEYS_FILE).st_mode), 0o600)
        got[0] = None  # offline
        self.assertFalse(k.refresh(force=True))
        self.assertEqual(h.Keys(lambda: None).get('weather')['key'], KEY)  # from the file after a restart


class KeysRaceTest(unittest.TestCase):
    def test_a_key_brought_by_a_refresh_just_before_is_found(self):
        got = [{'applet': 'a1', 'keys': {}}]
        k = h.Keys(lambda: got[0])
        k.refresh(force=True)               # the page's app.keys, as the app starts: no key yet
        got[0] = {'applet': 'a1', 'keys': {'weather': PINNED}}
        k.data = {'applet': 'a1', 'keys': {'weather': PINNED}}  # another refresh brought it while this call waited
        self.assertEqual(k.get('weather')['key'], KEY)   # within the minute: no new fetch, but found


class StoreTest(unittest.TestCase):
    def test_store(self):
        s = h.Store()
        s.call('board', 'set', {'key': 'a', 'value': {'n': 1}}, 4)
        self.assertEqual(s.call('board', 'get', {'key': 'a'}, 4), {'n': 1})
        self.assertEqual(s.call('board', 'keys', {}, 4), ['a'])
        with self.assertRaises(h.AppError) as e:
            s.call('board', 'set', {'key': 'b', 'value': 'x' * 5000}, 4)
        self.assertEqual(e.exception.code, 'quota')
        s.call('board', 'clear', {}, 4)
        self.assertEqual(s.call('board', 'keys', {}, 4), [])
        with self.assertRaises(h.AppError):
            s.call('../etc', 'get', {'key': 'a'}, 4)


class CecTest(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(h.CEC_KEYS[103][0], 'ArrowUp')
        self.assertEqual(h.CEC_KEYS[352][0], 'Enter')
        self.assertEqual(h.CEC_KEYS[11][0], '0')
        self.assertEqual(h.CEC_KEYS[2][0], '1')


if __name__ == '__main__':
    unittest.main()
