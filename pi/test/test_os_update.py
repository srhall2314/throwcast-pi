"""kyle-os-update with stand-ins for apt, dpkg, systemctl and the clock: what it installs when, and what it restarts."""
import os, shutil, subprocess, tempfile, time, unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'kyle-os-update')


class OsUpdate(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t, True)
        os.mkdir(self.p('bin')), os.mkdir(self.p('run')), os.makedirs(self.p('proc/42'))
        self.log = self.p('log')
        open(self.p('version'), 'w').write('156.1')
        self.stub('dpkg-query', f'cat {self.p("version")}')
        self.stub('dpkg', 'true')
        self.stub('apt-get', f'echo apt-get >> {self.log}')
        self.stub('unattended-upgrade', f'echo upgrade >> {self.log}')
        self.stub('systemctl', f'echo "systemctl $*" >> {self.log}')
        self.stub('device-module', 'true')
        self.hour(14)

    def p(self, name):
        return os.path.join(self.t, name)

    def stub(self, name, body):
        with open(self.p('bin/' + name), 'w') as f:
            f.write('#!/bin/sh\n' + body + '\n')
        os.chmod(self.p('bin/' + name), 0o755)

    def hour(self, h):
        self.stub('date', f'echo {h}')

    def new_chromium(self, rc=0):
        self.stub('unattended-upgrade', f'echo upgrade >> {self.log}; printf 156.2 > {self.p("version")}; exit {rc}')

    def go(self):
        open(self.log, 'w').close()
        env = {**os.environ, 'PATH': self.p('bin') + ':' + os.environ['PATH'], 'KYLE_CONF': self.p('conf'), 'KYLE_RUN': self.p('run'), 'KYLE_PROC': self.p('proc'),
               'KYLE_IN_USE': self.p('in-use'), 'KYLE_DEVICE_MODULE': self.p('bin/device-module')}
        r = subprocess.run(['bash', SCRIPT], capture_output=True, text=True, env=env)
        self.out = r.stdout + r.stderr
        self.rc = r.returncode
        return open(self.log).read().split('\n')[:-1]

    def test_nothing_new_restarts_nothing(self):
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])
        self.assertEqual(self.rc, 0)

    def test_a_new_chromium_restarts_the_kiosk_once(self):
        self.new_chromium()
        self.assertEqual(self.go()[-1], 'systemctl try-restart kyle-screen')
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])

    def test_a_new_kernel_restarts_the_pi(self):
        open(self.p('run/reboot-required'), 'w').close()
        self.assertEqual(self.go()[-1], 'systemctl reboot')

    def maps(self, *paths):
        with open(self.p('proc/42/maps'), 'w') as f:
            f.writelines(f'7f8a000000-7f8a100000 r-xp 00000000 b3:02 {i}                          {x}\n' for i, x in enumerate(paths, 1))

    def test_a_library_replaced_under_a_running_service_restarts_the_pi(self):
        self.maps('/usr/lib/aarch64-linux-gnu/libc.so.6 (deleted)', '/usr/bin/python3.13')
        self.assertEqual(self.go()[-1], 'systemctl reboot')
        self.assertIn('libc.so.6', self.out)
        self.hour(9)
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])

    def test_deleted_files_that_are_no_packages_and_chromiums_dont(self):
        self.maps('/usr/lib/aarch64-linux-gnu/libc.so.6', '/usr/lib/chromium/chromium (deleted)', '/tmp/x.so (deleted)', '/memfd:a (deleted)', '/usr/local/lib/y.so (deleted)')
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])
        self.new_chromium()
        self.assertEqual(self.go()[-1], 'systemctl try-restart kyle-screen')

    def test_outside_the_afternoon_the_restart_waits_for_the_next(self):
        self.new_chromium()
        for h in (0, 7, 12, 16, 23):
            self.hour(h)
            self.assertEqual(self.go(), ['apt-get', 'upgrade'], h)
        self.hour(13)
        self.assertEqual(self.go()[-1], 'systemctl try-restart kyle-screen')

    def test_a_screen_in_use_isnt_restarted(self):
        self.new_chromium()
        open(self.p('in-use'), 'w').close()
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])
        old = time.time() - 31 * 60
        os.utime(self.p('in-use'), (old, old))
        self.assertEqual(self.go()[-1], 'systemctl try-restart kyle-screen')

    def test_a_busy_module_stops_it_before_apt(self):
        self.stub('device-module', 'echo printer')
        self.assertEqual(self.go(), [])
        self.assertIn('printer is busy', self.out)

    def test_a_module_that_became_busy_stops_the_restart(self):
        open(self.p('run/reboot-required'), 'w').close()
        self.stub('device-module', f'[ -s {self.log} ] && echo printer; true')
        self.assertEqual(self.go(), ['apt-get', 'upgrade'])

    def test_a_failed_package_still_takes_the_rest_into_use(self):
        self.new_chromium(rc=1)
        self.assertEqual(self.go()[-1], 'systemctl try-restart kyle-screen')
        self.assertEqual(self.rc, 1)

    def test_turned_off(self):
        open(self.p('conf'), 'w').write('KYLE_SCREEN_URL=x\nKYLE_OS_UPDATES=off\n')
        self.assertEqual(self.go(), [])


if __name__ == '__main__':
    unittest.main()
