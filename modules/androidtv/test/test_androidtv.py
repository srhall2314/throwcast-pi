"""Tests for the Android TV module against a pretend TV that speaks ADB. Run: python3 -m unittest discover -s modules/androidtv/test"""
import base64, hashlib, io, json, os, socket, struct, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import adb, device_module as dm, main, tv as T
from PIL import Image

dm.log = lambda *a: None
KEY = adb.Key(os.path.join(tempfile.mkdtemp(), 'adbkey'))   # one for all: making one takes a moment


def png(color=(200, 90, 20), size=(1920, 1080)):
    b = io.BytesIO()
    Image.new('RGB', size, color).save(b, 'PNG')
    return b.getvalue()


MEDIA = '''Sessions Stack - have 2 sessions:
    MediaSessionImpl com.google.android.youtube.tv/yt (userId=0)
      package=com.google.android.youtube.tv
      active=true
      state=PlaybackState {state=3, position=1200, buffered position=0, speed=1.0}
      metadata: size=5, description=Baby Shark, Pinkfong, null
    MediaSessionImpl tv.pluto.android/p (userId=0)
      package=tv.pluto.android
      state=PlaybackState {state=1, position=0}
'''


class PretendTV:
    """adbd on a port of its own: checks signatures as Android does, and answers the commands it's given."""

    def __init__(self, allow=True, serial='TV1', trusts=False, tls=False):
        self.allow, self.serial, self.trusts, self.tls = allow, serial, trusts, tls
        self.ran, self.offered, self.answers = [], 0, {}
        self.s = socket.create_server(('127.0.0.1', 0))
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def send(self, c, cmd, a, b, data=b''):
        c.sendall(adb.HEADER.pack(cmd, a, b, len(data), 0, cmd ^ 0xffffffff) + data)

    def recv(self, c):
        def read(n):
            out = b''
            while len(out) < n:
                x = c.recv(n - len(out))
                if not x:
                    raise EOFError
                out += x
            return out
        cmd, a, b, n, _, _ = adb.HEADER.unpack(read(24))
        return cmd, a, b, read(n)

    def serve(self, c):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, utils
        try:
            self.recv(c)
            if self.tls:
                return self.send(c, adb.STLS, 0x01000000, 0)
            token = os.urandom(20)
            self.send(c, adb.AUTH, adb.TOKEN, 0, token)
            _, kind, _, sig = self.recv(c)
            assert kind == adb.SIGNATURE
            KEY.key.public_key().verify(sig, token, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))
            if not self.trusts:
                self.send(c, adb.AUTH, adb.TOKEN, 0, os.urandom(20))
                _, kind, _, _ = self.recv(c)
                assert kind == adb.PUBLIC_KEY
                self.offered += 1
                if not self.allow:
                    return c.close()
                self.trusts = True
            self.send(c, adb.CNXN, adb.VERSION, 4096, b'device::')
            while True:
                cmd, theirs, _, data = self.recv(c)
                if cmd != adb.OPEN:
                    continue
                line = data.rstrip(b'\0').decode()
                assert line.startswith('exec:')
                self.ran.append(line[5:])
                self.send(c, adb.OKAY, 7, theirs)
                out = self.answer(line[5:])
                for i in range(0, len(out), 4096):
                    self.send(c, adb.WRTE, 7, theirs, out[i:i + 4096])
                    assert self.recv(c)[0] == adb.OKAY
                self.send(c, adb.CLSE, 7, theirs)
        except (EOFError, OSError):
            pass
        finally:
            c.close()

    def answer(self, line):
        for k, v in self.answers.items():
            if k in line:
                return v
        if 'ro.serialno' in line:
            return f'{self.serial}\nTiVo Stream 4K\nDen\n'.encode()
        if 'mWakefulness' in line:
            return ('  mWakefulness=Awake\n  mCurrentFocus=Window{c99 u0 com.google.android.youtube.tv/com.google.Main}\n----\n' + MEDIA).encode()
        if line == 'screencap -p':
            return png()
        if 'resolve-activity' in line:
            p = line.split()[-1]
            return f'priority=0 preferredOrder=0\n{p}/.Main\n'.encode() if 'LEANBACK' in line and p != 'com.not.there' else b'No activity found\n'
        if 'query-activities' in line:
            return b'2 activities found:\n  Activity #0:\n    com.netflix.ninja/.Main\n  Activity #1:\n    com.some.app/com.some.app.Home\n'
        return b''


class Base(unittest.TestCase):
    def setUp(self):
        self.tvs, self.found = [], []
        self.ports = {}
        self.addCleanup(lambda: [t.s.close() for t in self.tvs])
        T.port_open, self.port_open = (lambda ip: ip in self.ports), T.port_open
        self.addCleanup(lambda: setattr(T, 'port_open', self.port_open))

    def tv(self, ip='192.168.1.20', **k):
        t = PretendTV(**k)
        self.tvs.append(t)
        self.ports[ip] = t.port
        self.found.append({'address': ip, 'debugging': True})
        return t

    def connect(self, ip, key, **k):
        if ip not in self.ports:
            raise adb.ADBError('offline', 'The TV isn\'t answering.')
        return adb.Connection('127.0.0.1', key, port=self.ports[ip], **k)

    def module(self, state=None):
        m = dm.Module(folder=os.path.join(HERE, '..'), state=state or tempfile.mkdtemp())
        tvs = T.TVs(m.state_dir, connect=self.connect, look=lambda: list(self.found))
        tvs.key = KEY
        _, t = main.main(m, tvs)
        t.SETTLE = t.OPENING = 0
        return m, t

    def kept(self, a):
        with open(a.tvs.path) as f:
            return json.load(f)

    def run_tool(self, m, action, **args):
        return m.handle({'op': 'run', 'action': action, 'args': args}, [], 'kyle-helper')

    def paired(self, **k):
        t = self.tv(**k)
        m, a = self.module()
        a.tvs.pair('192.168.1.20').join(5)
        self.assertEqual(len(a.tvs.tvs), 1, a.tvs.error)
        t.ran.clear()
        return t, m, a


class Protocol(Base):
    def test_the_public_key_is_as_android_reads_it(self):
        raw = base64.b64decode(KEY.public().split(b' ')[0])
        n = KEY.key.public_key().public_numbers().n
        words, inv = struct.unpack('<2I', raw[:8])
        self.assertEqual((len(raw), words), (524, 64))
        self.assertEqual(int.from_bytes(raw[8:264], 'little'), n)
        self.assertEqual((inv * n) % 2 ** 32, 2 ** 32 - 1)
        self.assertEqual(int.from_bytes(raw[264:520], 'little'), 2 ** 4096 % n)

    def test_the_key_is_kept_and_only_ours_to_read(self):
        p = os.path.join(tempfile.mkdtemp(), 'k')
        a, b = adb.Key(p), adb.Key(p)
        self.assertEqual(a.public(), b.public())
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_a_key_is_offered_only_when_pairing(self):
        t = self.tv()
        with self.assertRaises(adb.ADBError) as e:
            self.connect('192.168.1.20', KEY)
        self.assertEqual((e.exception.code, t.offered), ('not_allowed', 0))
        self.connect('192.168.1.20', KEY, ask=5).close()
        self.assertEqual(t.offered, 1)
        self.connect('192.168.1.20', KEY).close()   # known now: not asked again
        self.assertEqual(t.offered, 1)

    def test_newer_wireless_debugging_says_so(self):
        self.tv(tls=True)
        with self.assertRaises(adb.ADBError) as e:
            self.connect('192.168.1.20', KEY)
        self.assertEqual(e.exception.code, 'unsupported')

    def test_words_are_never_read_as_shell(self):
        t, m, a = self.paired()
        link = 'https://x.test/?a=1&b=$(reboot);`id`\'"'
        self.assertTrue(self.run_tool(m, 'open', link=link)['ok'])
        import shlex
        self.assertEqual(shlex.split(t.ran[-1])[-1], link)
        self.run_tool(m, 'type', text='a b; reboot $HOME')
        self.assertEqual(shlex.split(t.ran[-1]), ['input', 'text', 'a%sb;%sreboot%s$HOME'])


class Pairing(Base):
    def test_pair_finds_it_and_waits_for_its_owner(self):
        self.tv()
        m, a = self.module()
        self.assertEqual(self.run_tool(m, 'status')['value'], {'tvs': [], 'next': 'androidtv.pair'})
        r = self.run_tool(m, 'pair', name='Den TV')
        self.assertEqual(r['value']['state'], 'waiting')
        for _ in range(100):
            if a.tvs.tvs:
                break
            time.sleep(0.02)
        s = self.run_tool(m, 'status')['value']['tvs'][0]
        self.assertEqual((s['tv'], s['model'], s['app'], s['awake']), ('Den TV', 'TiVo Stream 4K', 'youtube', True))
        self.assertEqual(s['playing'], [{'app': 'youtube', 'state': 'playing', 'title': 'Baby Shark, Pinkfong'}])

    def test_refused_on_the_tv(self):
        self.tv(allow=False)
        m, a = self.module()
        a.tvs.pair('192.168.1.20').join(5)
        self.assertEqual(a.tvs.tvs, [])
        self.assertIn('Nobody allowed', self.run_tool(m, 'status')['value']['pairing_problem'])

    def test_debugging_off_several_and_none(self):
        m, a = self.module()
        self.assertEqual(self.run_tool(m, 'pair')['code'], 'offline')
        self.found = [{'address': '192.168.1.30', 'debugging': False}]
        self.assertEqual(self.run_tool(m, 'pair')['value']['state'], 'debugging is off')
        self.found = [{'address': f'192.168.1.{n}', 'debugging': True} for n in (30, 31)]
        self.assertEqual(self.run_tool(m, 'pair')['value']['state'], 'several')
        self.assertEqual(self.run_tool(m, 'pair', address='8.8.8.8')['code'], 'bad_args')
        self.assertEqual(self.run_tool(m, 'pair', address='192.168.1.99')['code'], 'offline')

    def test_card_while_it_asks(self):
        m, a = self.module()
        self.assertIsNone(m.status())
        a.tvs.waiting = {'address': '192.168.1.20', 'until': time.time() + 60}
        self.assertEqual(dm.clean_status(m.status())['phase'], 'running')
        self.assertEqual(self.run_tool(m, 'pair', address='192.168.1.20')['code'], 'offline')

    def test_kept_and_forgotten(self):
        t, m, a = self.paired()
        m2, a2 = self.module(m.state_dir)
        self.assertTrue(self.run_tool(m2, 'keys', keys='ok')['ok'])
        self.assertEqual(self.run_tool(m2, 'forget', tv='Den')['value'], {'forgotten': 'Den'})
        self.assertEqual(self.run_tool(m2, 'look')['code'], 'unpaired')
        self.assertEqual(self.kept(a2), [])

    def test_a_new_address_is_found_and_another_tv_isnt_taken_for_it(self):
        t, m, a = self.paired()
        a.tvs.open.popitem()[1].close()
        self.ports.clear(), self.found.clear()
        other = self.tv('192.168.1.20', serial='TV2', trusts=True)   # another TV has its old address
        self.assertEqual(self.run_tool(m, 'keys', keys='ok')['code'], 'offline')
        self.assertFalse([l for l in other.ran if 'keyevent' in l])
        self.ports['192.168.1.44'] = t.port
        self.found.append({'address': '192.168.1.44', 'debugging': True})
        self.assertTrue(self.run_tool(m, 'keys', keys='ok')['ok'])
        self.assertEqual(self.kept(a)[0]['address'], '192.168.1.44')

    def test_two_tvs_need_a_name(self):
        t, m, a = self.paired()
        b = self.tv('192.168.1.21', serial='TV2')
        a.tvs.pair('192.168.1.21').join(5)
        self.assertEqual([x['name'] for x in a.tvs.tvs], ['Den', 'Den 2'])
        self.assertEqual(self.run_tool(m, 'keys', keys='ok')['code'], 'bad_args')
        self.assertTrue(self.run_tool(m, 'keys', keys='ok', tv='den 2')['ok'])
        self.assertIn('input keyevent 23', b.ran)


class Using(Base):
    def test_look_is_a_small_jpeg(self):
        t, m, a = self.paired()
        r = self.run_tool(m, 'look')
        jpeg = base64.b64decode(r['image'])
        self.assertEqual(Image.open(io.BytesIO(jpeg)).size, (1280, 720))
        self.assertLessEqual(len(jpeg), dm.MAX_PICTURE)
        self.assertEqual(r['value']['app'], 'youtube')
        self.assertNotIn('note', r['value'])

    def test_a_busy_picture_still_fits(self):
        t, m, a = self.paired()
        b = io.BytesIO()
        Image.frombytes('RGB', (1920, 1080), os.urandom(1920 * 1080 * 3)).resize((960, 540)).resize((1920, 1080)).save(b, 'PNG', compress_level=1)
        t.answers['screencap'] = b.getvalue()
        r = self.run_tool(m, 'look')
        self.assertTrue(r['ok'], r.get('error'))
        self.assertLess(len(json.dumps(r)), dm.MAX_MSG)

    def test_black_and_broken_pictures(self):
        t, m, a = self.paired()
        t.answers['screencap'] = png((0, 0, 0))
        self.assertIn('all black', self.run_tool(m, 'look')['value']['note'])
        t.answers['screencap'] = b'Error: no display'
        self.assertEqual(self.run_tool(m, 'look')['code'], 'failed')

    def test_an_older_pi_says_so(self):
        t, m, a = self.paired()
        most = dm.MAX_PICTURE
        del dm.MAX_PICTURE
        try:
            self.assertEqual(self.run_tool(m, 'look')['code'], 'unavailable')
            self.assertTrue(self.run_tool(m, 'keys', keys='ok')['ok'])
        finally:
            dm.MAX_PICTURE = most

    def test_open(self):
        t, m, a = self.paired()
        self.assertEqual(self.run_tool(m, 'open', app='Kyle')['value'], {'opened': 'kyle'})
        self.assertIn('input keyevent 224', t.ran)
        self.assertTrue(t.ran[-1].endswith(f'-n {T.KYLE}/.Main'))
        r = self.run_tool(m, 'open', link='https://pluto.tv/live-tv', app='pluto', look=True)
        self.assertIn('image', r)
        self.assertTrue(any(l.endswith('-d https://pluto.tv/live-tv -p tv.pluto.android') for l in t.ran))
        for bad in ({}, {'app': 'no such thing'}, {'app': 'com.not.there'}, {'app': '-n x.y'}, {'link': 'intent://x#Intent;end'},
                    {'link': 'file:///sdcard/x'}, {'link': 'content://x/y'}, {'link': 'javascript:1'}, {'link': 'https://a b'}):
            self.assertEqual(self.run_tool(m, 'open', **bad)['code'], 'bad_args', bad)
        t.answers['am start'] = b'Error: Activity not started, unable to resolve Intent { }'
        self.assertEqual(self.run_tool(m, 'open', link='https://x.test')['code'], 'bad_args')

    def test_keys_and_typing(self):
        t, m, a = self.paired()
        self.assertEqual(self.run_tool(m, 'keys', keys='down, down ok 5')['value'], {'pressed': ['down', 'down', 'ok', '5']})
        self.assertEqual(t.ran[-1], 'input keyevent 20 20 23 12')
        for bad in ('', 'power', 'ok; reboot', 'up ' * 21):
            self.assertEqual(self.run_tool(m, 'keys', keys=bad)['code'], 'bad_args', bad)
        for bad in ('', 'é', 'a\nb', '100%s'):
            self.assertEqual(self.run_tool(m, 'type', text=bad)['code'], 'bad_args', bad)

    def test_apps(self):
        t, m, a = self.paired()
        self.assertEqual(self.run_tool(m, 'apps')['value'], {'apps': ['netflix', 'com.some.app']})

    def test_a_tv_thats_off_in_status(self):
        t, m, a = self.paired()
        a.tvs.open.popitem()[1].close()
        self.ports.clear(), self.found.clear()
        self.assertIn('problem', self.run_tool(m, 'status')['value']['tvs'][0])

    def test_no_tool_takes_a_command(self):
        m, a = self.module()
        self.assertEqual(sorted(t['name'] for t in m.tools), [f'androidtv.{x}' for x in ('apps', 'forget', 'keys', 'look', 'open', 'pair', 'status', 'type')])


if __name__ == '__main__':
    unittest.main()
