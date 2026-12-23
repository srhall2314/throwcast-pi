"""Tests for kyle-pi-root (0.15; before, kyle-pi-helper)'s restart, reset and Wi-Fi (0.13). Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, os, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_rw', os.path.join(HERE, '..', 'kyle-pi-root.py'))
spec = importlib.util.spec_from_loader('helper_rw', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
h.log = lambda *a: None


class Run:
    """subprocess.run, faked: answers by the command's first words; records commands and stdin."""
    def __init__(self, answers=None):
        self.answers, self.calls = answers or {}, []
    def __call__(self, cmd, **k):
        self.calls.append((cmd, k.get('input')))
        for key, (code, out, err) in self.answers.items():
            if ' '.join(cmd).startswith(key):
                return subprocess.CompletedProcess(cmd, code, out, err)
        return subprocess.CompletedProcess(cmd, 0, '', '')


class Reset(unittest.TestCase):
    def test_forgets_profile_and_state_keeps_nothing_else(self):
        state, profile, other = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in ('store/app1', 'cache', 'buffer', 'printer/files'):
            os.makedirs(os.path.join(state, d))
        open(os.path.join(state, 'keys.json'), 'w').write('{}')
        open(os.path.join(profile, 'Cookies'), 'w').write('x')
        open(os.path.join(other, 'keep'), 'w').write('x')
        run = Run()
        gone = h.forget_screen(state, profile, run)
        self.assertFalse(os.path.exists(profile))
        self.assertEqual(os.listdir(state), [])
        self.assertTrue(os.path.exists(os.path.join(other, 'keep')))
        self.assertIn(os.path.join(state, 'keys.json'), gone)
        cmds = [c for c, _ in run.calls]
        self.assertEqual(cmds[0], ['systemctl', 'stop', 'kyle-screen', 'kyle-pi-helper', 'device-module@*'])
        self.assertIn(['timedatectl', 'set-timezone', 'Etc/UTC'], cmds)

    def test_reset_keeps_the_monitors_saved_brightness(self):
        # Review C8: a reset while dimmed keeps the saved level, so the helper's start puts the monitor back.
        state, profile = tempfile.mkdtemp(), tempfile.mkdtemp()
        os.makedirs(os.path.join(state, 'screen', 'store'))
        open(os.path.join(state, 'screen', 'brightness'), 'w').write('80')
        open(os.path.join(state, 'screen', 'keys.json'), 'w').write('{}')
        h.forget_screen(state, profile, Run())
        self.assertEqual(os.listdir(os.path.join(state, 'screen')), ['brightness'])
        self.assertEqual(open(os.path.join(state, 'screen', 'brightness')).read(), '80')

    def test_restart_reboots_and_reset_forgets_first(self):
        run = Run()
        h.restart_pi(False, 0, run)
        self.assertEqual([c for c, _ in run.calls], [['systemctl', 'reboot']])
        run, seen = Run(), []
        old = h.forget_screen
        h.forget_screen = lambda run=None: seen.append('forgot') or []
        try:
            h.restart_pi(True, 0, run)
        finally:
            h.forget_screen = old
        self.assertEqual(seen, ['forgot'])
        self.assertEqual(run.calls[-1][0], ['systemctl', 'reboot'])


SCAN = '\n'.join([
    '*:Home\\:Net:82:WPA2',
    ' :Home\\:Net:40:WPA2',
    ' :Cafe:65:',
    ' ::30:WPA2',
    ' :Neighbor:90:WPA1 WPA2',
]) + '\n'


class Wifi(unittest.TestCase):
    def test_nm_fields_unescapes(self):
        self.assertEqual(h.nm_fields('*:a\\:b:7:WPA\\\\x'), ['*', 'a:b', '7', 'WPA\\x'])

    def test_scan_dedupes_sorts_and_marks(self):
        run = Run({'nmcli -t -f IN-USE': (0, SCAN, ''), 'nmcli -t -f NAME,TYPE': (0, 'netplan-wlan0-Home:802-11-wireless\nWired:802-3-ethernet\n', ''),
                   'nmcli -t -g 802-11-wireless.ssid connection show id netplan-wlan0-Home': (0, 'Home:Net\n', '')})
        nets = h.Wifi(run).scan()['networks']
        self.assertEqual([n['ssid'] for n in nets], ['Home:Net', 'Neighbor', 'Cafe'])
        self.assertTrue(nets[0]['current'] and nets[0]['saved'] and nets[0]['secure'] and nets[0]['signal'] == 82)
        self.assertFalse(nets[2]['secure'])
        self.assertFalse(nets[1]['saved'])

    def wifi(self, run):
        self.conns = tempfile.mkdtemp()
        return h.Wifi(run, connections=self.conns)

    def test_join_with_a_password_writes_a_root_only_keyfile(self):
        run = Run()
        r = self.wifi(run).join({'ssid': 'Home', 'password': ' hunter22\\!'})
        self.assertEqual(r, {'ssid': 'Home', 'joined': True})
        for cmd, stdin in run.calls:
            self.assertNotIn('hunter22', ' '.join(cmd))
        [f] = os.listdir(self.conns)
        path = os.path.join(self.conns, f)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        body = open(path).read()
        self.assertIn('ssid=Home\n', body)
        self.assertIn('psk=\\shunter22\\\\!\n', body)
        name = f[:-len('.nmconnection')]
        cmds = [c for c, _ in run.calls]
        self.assertEqual(cmds[0], ['nmcli', 'connection', 'load', path])
        self.assertEqual(cmds[1], ['nmcli', '--wait', '40', 'connection', 'up', 'id', name])

    def test_odd_ssid_is_written_as_bytes(self):
        w = self.wifi(Run())
        w.join({'ssid': 'a;b#', 'password': 'goodpass1'})
        body = open(os.path.join(self.conns, os.listdir(self.conns)[0])).read()
        self.assertIn('ssid=97;59;98;35;\n', body)

    def test_a_wrong_password_removes_the_keyfile(self):
        run = Run({'nmcli --wait 40 connection up': (4, '', 'Error: Connection activation failed: Secrets were required, but not provided.')})
        w = self.wifi(run)
        with self.assertRaises(h.AppError) as e:
            w.join({'ssid': 'Home', 'password': 'wrongpass'})
        self.assertEqual(e.exception.code, 'bad_password')
        self.assertEqual(os.listdir(self.conns), [])
        self.assertTrue(any(c[1:3] == ['connection', 'delete'] for c, _ in run.calls))

    def test_a_wrong_password_keeps_the_saved_good_one(self):
        # Review C9: the network's working keyfile stays when a new password fails; a new one that works replaces it.
        w = self.wifi(Run())
        w.join({'ssid': 'Home', 'password': 'goodpass1'})
        [good] = os.listdir(self.conns)
        bad = h.Wifi(Run({'nmcli --wait 40 connection up': (4, '', 'Error: Secrets were required, but not provided.')}), connections=self.conns)
        with self.assertRaises(h.AppError):
            bad.join({'ssid': 'Home', 'password': 'wrongpass'})
        self.assertEqual(os.listdir(self.conns), [good])
        self.assertIn('psk=goodpass1\n', open(os.path.join(self.conns, good)).read())
        h.Wifi(Run(), connections=self.conns).join({'ssid': 'Home', 'password': 'newpass12'})
        [now] = os.listdir(self.conns)
        self.assertNotEqual(now, good)
        self.assertIn('psk=newpass12\n', open(os.path.join(self.conns, now)).read())

    def test_saved_network_comes_up_by_its_connection(self):
        run = Run({'nmcli -t -f NAME,TYPE': (0, 'netplan-wlan0-Home:802-11-wireless\n', ''),
                   'nmcli -t -g 802-11-wireless.ssid': (0, 'Home\n', '')})
        self.wifi(run).join({'ssid': 'Home'})
        self.assertEqual(run.calls[-1][0], ['nmcli', '--wait', '40', 'connection', 'up', 'id', 'netplan-wlan0-Home'])

    def test_join_open_and_hidden(self):
        run = Run()
        self.wifi(run).join({'ssid': 'Lab', 'hidden': True})
        self.assertEqual(run.calls[-1][0][-2:], ['hidden', 'yes'])
        self.assertEqual(os.listdir(self.conns), [])

    def test_join_errors(self):
        w = self.wifi(Run({'nmcli --wait 40 device': (10, '', 'Error: No network with SSID \'Gone\' found.')}))
        with self.assertRaises(h.AppError) as e:
            w.join({'ssid': 'Gone'})
        self.assertEqual(e.exception.code, 'not_found')
        for bad in ({'ssid': ''}, {'ssid': 'x' * 33}, {'ssid': 'a', 'password': 'short'}, {'ssid': 'a', 'password': 'a\nb' * 4}, {'ssid': 'a\nb'}):
            with self.assertRaises(h.AppError):
                self.wifi(Run()).join(bad)

    def test_status(self):
        run = Run({'nmcli -t -f ACTIVE': (0, 'no:Cafe:65\nyes:Home\\:Net:82\n', '')})
        w = h.Wifi(run)
        self.assertEqual(w.status(), {'ssid': 'Home:Net', 'signal': 82})

    def test_no_nmcli(self):
        def missing(cmd, **k):
            raise FileNotFoundError
        with self.assertRaises(h.AppError) as e:
            h.Wifi(missing).scan()
        self.assertEqual(e.exception.code, 'unavailable')



# The screen side (kyle-pi-helper, as kyle-helper): the same actions, asked of the root service.
hl = importlib.machinery.SourceFileLoader('helper_rw', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
hs = importlib.util.spec_from_loader('helper_rw', hl)
helper = importlib.util.module_from_spec(hs)
hl.exec_module(helper)
helper.log = lambda *a: None


class ScreenSide(unittest.TestCase):
    def test_page_url(self):
        self.assertTrue(helper.wifi_page_url().startswith('file:///'))
        self.assertTrue(helper.wifi_page_url(True).endswith('?offline=1'))

    def test_wifi_goes_to_root_and_adds_online(self):
        asked = []
        w = helper.Wifi(server='http://127.0.0.1:9', ask=lambda op, a, timeout=0: asked.append((op, a)) or {'ssid': 'Home', 'signal': 70})
        self.assertEqual(w.run('status', {}), {'ssid': 'Home', 'signal': 70, 'online': False})
        w.run('join', {'ssid': 'Home', 'password': 'secret123'})
        self.assertEqual(asked[1], ('wifi.join', {'ssid': 'Home', 'password': 'secret123'}))
        with self.assertRaises(helper.AppError):
            w.run('forget', {})

    def test_root_errors_keep_their_code(self):
        def call(path, msg, timeout=0):
            return {'ok': False, 'code': 'bad_password', 'error': 'That password didn\'t work.'}
        with self.assertRaises(helper.AppError) as e:
            helper.root('wifi.join', {'ssid': 'x'}, call=call)
        self.assertEqual(e.exception.code, 'bad_password')
        def down(path, msg, timeout=0):
            raise helper.kyle_ipc.IPCError('unavailable', 'no socket')
        with self.assertRaises(helper.AppError) as e:
            helper.root('zone.set', call=down)
        self.assertEqual(e.exception.code, 'unavailable')

    def test_zone_failure_is_an_answer(self):
        def ask(op, a, timeout=0):
            raise helper.AppError('unavailable', 'The root service isn\'t running.')
        self.assertEqual(helper.set_zone('Europe/Paris', ask)['status'], 'failed')

    def test_restart_asks_root(self):
        asked = []
        helper.restart_pi(True, 0, ask=lambda op, timeout=0: asked.append(op))
        self.assertEqual(asked, ['pi.reset'])


if __name__ == '__main__':
    unittest.main()
