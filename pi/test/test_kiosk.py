"""Tests for kyle-kiosk's --screen (a DSI panel's touch) and --turn, on a fake /sys. Run: python3 -m unittest discover -s pi/test"""
import os, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
KIOSK = os.path.join(HERE, '..', 'kyle-kiosk')


class Kiosk(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sys, self.run_, self.bin = (os.path.join(self.d, x) for x in ('sys', 'run', 'bin'))
        os.makedirs(self.bin)
        for name, body in (('udevadm', ''), ('sleep', ''), ('wlr-randr', 'if [ $# = 0 ]; then echo 'r"'DSI-1 \"panel\"'; echo '  Enabled: yes'"'; else echo "$@" >> "$LOG"; fi')):
            self.write(os.path.join(self.bin, name), '#!/bin/sh\n' + body + '\n', 0o755)

    def write(self, path, text, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)
        os.chmod(path, mode)

    def kiosk(self, *args, **env):
        log = os.path.join(self.d, 'log')
        if os.path.exists(log):
            os.remove(log)
        r = subprocess.run(['sh', KIOSK, *args], capture_output=True, text=True, timeout=20,
                           env={'PATH': self.bin + ':' + os.environ['PATH'], 'KYLE_SYS': self.sys, 'KYLE_RUN': self.run_, 'LOG': log, **env})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, open(log).read() if os.path.exists(log) else ''

    def panel(self, status='connected'):
        self.write(self.sys + '/class/drm/card1-DSI-1/status', status + '\n')
        self.write(self.sys + '/bus/i2c/devices/10-005d/name', 'gt911\n')
        self.write(self.sys + '/bus/i2c/drivers/Goodix-TS/bind', '')

    def test_touch_is_tied_to_the_panel_and_started_again(self):
        self.panel()
        self.write(self.sys + '/class/drm/card1-DSI-1/modes', '720x1280\n')
        out, _ = self.kiosk('--screen')
        self.assertIn('ENV{LIBINPUT_CALIBRATION_MATRIX}="0 -1 1 1 0 0"', self.rule())
        self.assertEqual(out.count('starting it again'), 5)
        self.assertEqual(open(self.sys + '/bus/i2c/drivers/Goodix-TS/bind').read(), '10-005d\n')

    def test_working_touch_is_left_alone(self):
        self.panel()
        os.makedirs(self.sys + '/bus/i2c/devices/10-005d/driver')
        self.assertEqual(self.kiosk('--screen')[0], '')

    def rule(self):
        with open(self.run_ + '/udev/rules.d/90-kyle-touch.rules') as f:
            return f.read()

    def test_touch_turns_with_the_picture(self):
        self.panel()
        os.makedirs(self.sys + '/bus/i2c/devices/10-005d/driver')
        self.write(self.sys + '/bus/i2c/drivers/Goodix-TS/unbind', '')
        for deg, m in (('180', '-1 0 1 0 -1 1'), ('270', '0 1 0 -1 0 1'), ('0', '1 0 0 0 1 0')):
            self.kiosk('--touch', deg)
            self.assertIn(f'MATRIX}}="{m}"', self.rule())
        self.assertEqual((open(self.sys + '/bus/i2c/drivers/Goodix-TS/unbind').read(), open(self.sys + '/bus/i2c/drivers/Goodix-TS/bind').read()), ('10-005d\n', '10-005d\n'))
        self.write(self.sys + '/class/drm/card1-DSI-1/modes', '720x1280\n')
        self.kiosk('--screen', KYLE_ROTATE='180')
        self.assertIn('"-1 0 1 0 -1 1"', self.rule())
        # A chip that doesn't come back after a turn is started again, up to 5 times.
        os.rmdir(self.sys + '/bus/i2c/devices/10-005d/driver')
        self.assertEqual(self.kiosk('--touch', '90')[0].count('starting it again'), 5)
        r = subprocess.run(['sh', KIOSK, '--touch', '45'], capture_output=True, text=True, env={'PATH': self.bin + ':' + os.environ['PATH'], 'KYLE_SYS': self.sys, 'KYLE_RUN': self.run_})
        self.assertEqual(r.returncode, 2)

    def test_no_panel_keeps_touch_as_it_is(self):
        self.write(self.sys + '/class/drm/card1-HDMI-A-1/status', 'connected\n')
        self.assertEqual(self.kiosk('--screen')[0], '')
        self.assertIn('"1 0 0 0 1 0"', self.rule())

    def test_turn_then_the_program(self):
        out, log = self.kiosk('--turn', 'echo', 'a b', KYLE_ROTATE='90')
        self.assertEqual((out, log), ('a b\n', '--output DSI-1 --transform 90\n'))

    def test_a_panel_built_upright_shows_landscape_by_itself(self):
        self.panel()
        for modes, want in (('720x1280\n', '--output DSI-1 --transform 90\n'), ('800x480\n800x480i\n', ''), ('', '')):
            self.write(self.sys + '/class/drm/card1-DSI-1/modes', modes)
            self.assertEqual(self.kiosk('--turn', 'true')[1], want, modes)

    def test_when_the_kiosk_turns(self):
        # The whole start, with cage only saying what it was given.
        kiosk = os.path.join(self.d, 'kiosk')
        self.write(kiosk, open(KIOSK).read().replace('/usr/bin/cage', 'echo cage'))
        self.panel()
        turns = lambda **env: '--turn' in subprocess.run(['sh', kiosk], capture_output=True, text=True, timeout=20, env={
            'PATH': self.bin + ':' + os.environ['PATH'], 'KYLE_SYS': self.sys, 'KYLE_SCREEN_URL': 'https://x', **env}).stdout
        self.write(self.sys + '/class/drm/card1-DSI-1/modes', '720x1280\n')
        self.assertEqual([turns(), turns(KYLE_ROTATE='0'), turns(KYLE_ROTATE='270')], [True, False, True])
        self.write(self.sys + '/class/drm/card1-DSI-1/status', 'disconnected\n')
        self.write(self.sys + '/class/drm/card1-HDMI-A-1/modes', '1080x1920\n')
        self.write(self.sys + '/class/drm/card1-HDMI-A-1/status', 'connected\n')
        self.assertFalse(turns())


if __name__ == '__main__':
    unittest.main()
