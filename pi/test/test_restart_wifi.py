"""Tests for kyle-pi-root (0.15; before, kyle-pi-helper)'s restart, reset and Wi-Fi (0.13). Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, os, subprocess, tempfile, time, unittest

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
        self.assertEqual(cmds[0], ['systemctl', 'stop', 'kyle-screen', 'kyle-pi-helper', 'device-module@*', 'device-registry', 'sense-mic'])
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

    def country(self, line, run=None):
        d = tempfile.mkdtemp()
        self.cmdline = os.path.join(d, 'cmdline.txt')
        with open(self.cmdline, 'w') as f:
            f.write(line)
        with open(os.path.join(d, 'iso'), 'w') as f:
            f.write('# comment\nUS\tUnited States\nGB\tBritain (UK)\nDE\tGermany\n')
        return h.Wifi(run or Run(), countries=os.path.join(d, 'iso'), cmdlines=(os.path.join(d, 'none'), self.cmdline))

    def line(self):
        with open(self.cmdline) as f:
            return f.read()

    def test_country_reads_without_changing(self):
        run = Run()
        w = self.country('console=tty1 root=PARTUUID=1-02 cfg80211.ieee80211_regdom=US cfg80211.ieee80211_regdom=DE\n', run)
        before = self.line()
        v = w.run('country', {})
        self.assertEqual(v['country'], 'DE')  # the last one counts, as for the kernel
        self.assertEqual([c['code'] for c in v['countries']], ['GB', 'DE', 'US'])
        self.assertEqual((self.line(), run.calls), (before, []))

    def test_country_is_set_now_and_for_later_starts(self):
        run = Run()
        w = self.country('console=tty1 root=PARTUUID=1-02 cfg80211.ieee80211_regdom=US rootwait\n', run)
        self.assertEqual(w.country({'country': 'GB'})['country'], 'GB')
        self.assertEqual(self.line(), 'console=tty1 root=PARTUUID=1-02 rootwait cfg80211.ieee80211_regdom=GB\n')
        self.assertEqual(run.calls[0][0], ['iw', 'reg', 'set', 'GB'])
        self.assertEqual(os.listdir(os.path.dirname(self.cmdline)).count('cmdline.txt.tmp'), 0)

    def test_country_refuses_what_isnt_one(self):
        w = self.country('root=x\n')
        for bad in ('XX', 'gb', '', 'GB init=/bin/sh', 5, ['GB']):
            with self.assertRaises(h.AppError):
                w.country({'country': bad})
        self.assertEqual(self.line(), 'root=x\n')

    def test_country_leaves_an_odd_cmdline_alone(self):
        w = self.country('')
        with self.assertRaises(h.AppError):
            w.country({'country': 'GB'})
        self.assertEqual(self.line(), '')

    def test_country_is_kept_when_iw_fails(self):
        w = self.country('root=x\n', Run({'iw reg set': (1, '', 'no')}))
        self.assertEqual(w.country({'country': 'GB'})['country'], 'GB')
        self.assertIn('regdom=GB', self.line())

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
        self.assertTrue(helper.wifi_page_url(True, first=True).endswith('?offline=1&first=1'))
        self.assertNotIn('first', helper.wifi_page_url(False, first=True))
        self.assertTrue(helper.wifi_page_url(rotate=True, back=True).endswith('wifi.html?rotate=1&back=settings'))
        self.assertTrue(helper.wifi_page_url(back=True).endswith('wifi.html?back=settings'))
        self.assertTrue(helper.wifi_page_url().endswith('wifi.html'))

    def test_rotate_by_hand_goes_back_unless_kept(self):
        now, saved = [90], []
        def ask(op, a, timeout=0):
            self.assertEqual(op, 'display.turn')
            was = now[0]
            if a.get('degrees') is not None:
                now[0] = a['degrees']
            if a.get('save'):
                saved.append(now[0])
            return {'degrees': now[0], 'was': was}
        r = helper.Rotate(ask)
        self.assertEqual(r.run('turn'), {'degrees': 180, 'seconds': r.BACK_AFTER})
        r.run('turn')
        self.assertEqual((now[0], saved), (270, []))
        r.run('back')
        self.assertEqual((now[0], saved, r.timer), (90, [], None))
        r.run('turn'); r.run('turn'); r.run('turn')
        r.run('keep')
        self.assertEqual((now[0], saved, r.timer), (0, [0], None))
        r.BACK_AFTER = 0.05
        r.run('turn'); r.run('turn')
        time.sleep(0.4)
        self.assertEqual((now[0], saved), (0, [0]))
        r.BACK_AFTER = 20
        r.run('turn')
        self.assertEqual(r.set(270)['degrees'], 270)  # the owner's AI: saved at once, and nothing turns it back
        self.assertEqual((saved, r.timer, r.was), ([0, 270], None, None))
        self.assertTrue(helper.wifi_page_url(rotate=True).endswith('wifi.html?rotate=1'))

    def test_no_network_means_a_short_wait(self):
        route = 'Iface\tDestination\tGateway\nwlan0\t00000000\t0104A8C0\nwlan0\t0004A8C0\t00000000\n'
        self.assertFalse(helper.no_network(lambda: route))
        self.assertTrue(helper.no_network(lambda: 'Iface\tDestination\tGateway\n'))

    def test_our_own_page_shows_while_kyle_cant_load(self):
        import tempfile
        from unittest import mock
        d = tempfile.mkdtemp()
        pages = {k: os.path.join(d, k.lower()) for k in ('WIFI_PAGE', 'STARTING_PAGE')}
        for p in pages.values():
            open(p, 'w').close()
        with mock.patch.multiple(helper, BEEN_ONLINE=os.path.join(d, 'been-online'), **pages):
            def goes(error, waited, tried=99, route=True, online=True):
                with mock.patch.object(helper, 'no_network', lambda: not route):
                    return helper.while_waiting(error, waited, tried, lambda: online)
            starting = 'file://' + pages['STARTING_PAGE'] + '#' + helper.SCREEN_URL
            self.assertEqual(goes(True, 0), starting)                        # never left on Chromium's own page
            self.assertIsNone(goes(False, 1, route=False))                   # no network: stays, and doesn't try
            self.assertIsNone(goes(False, 1, online=False))
            self.assertEqual(goes(False, 1), helper.SCREEN_URL)              # Kyle answers
            self.assertIsNone(goes(False, 1, tried=3))                       # it just failed: not at once again
            self.assertIn('offline=1&first=1', goes(False, 9, route=False))  # a new Pi: Wi-Fi after 8 s
            helper.mark_online()
            self.assertIsNone(goes(False, 9, route=False))                   # one that has been online waits 45 s
            self.assertTrue(goes(False, 46, route=False).endswith('?offline=1'))
            os.unlink(pages['STARTING_PAGE'])
            self.assertEqual(goes(True, 1), helper.SCREEN_URL)               # without the page, as before

    def test_first_start_until_the_screen_has_shown(self):
        import tempfile
        d = tempfile.mkdtemp()
        old, helper.BEEN_ONLINE = helper.BEEN_ONLINE, os.path.join(d, 'been-online')
        self.addCleanup(setattr, helper, 'BEEN_ONLINE', old)
        self.assertTrue(helper.first_start())
        helper.mark_online()
        self.assertFalse(helper.first_start())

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
