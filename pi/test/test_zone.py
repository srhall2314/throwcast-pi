"""Tests for kyle-pi-root (0.15; before, kyle-pi-helper)'s clock.zone. Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, os, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_zone', os.path.join(HERE, '..', 'kyle-pi-root.py'))
spec = importlib.util.spec_from_loader('helper_zone', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
h.log = lambda *a: None


class Run:
    """timedatectl, faked: show answers the current zone; set-timezone changes it."""
    def __init__(self, zone='Etc/UTC', fail=False):
        self.zone, self.fail, self.calls = zone, fail, []
    def __call__(self, cmd, **k):
        self.calls.append(cmd)
        if cmd[1] == 'show':
            return subprocess.CompletedProcess(cmd, 0, self.zone + '\n', '')
        if self.fail:
            return subprocess.CompletedProcess(cmd, 1, '', 'Access denied')
        self.zone = cmd[2]
        return subprocess.CompletedProcess(cmd, 0, '', '')


class Zone(unittest.TestCase):
    def setUp(self):
        self.zi = tempfile.mkdtemp()
        for z in ('America/New_York', 'Europe/Paris', 'UTC', 'Etc/UTC'):
            os.makedirs(os.path.dirname(os.path.join(self.zi, z)), exist_ok=True)
            open(os.path.join(self.zi, z), 'w').close()

    def test_sets_a_new_zone(self):
        run = Run()
        r = h.set_zone('America/New_York', run, self.zi)
        self.assertEqual(r, {'status': 'done', 'zone': 'America/New_York', 'changed': True})
        self.assertIn(['timedatectl', 'set-timezone', 'America/New_York'], run.calls)

    def test_same_zone_changes_nothing(self):
        run = Run('Europe/Paris')
        self.assertEqual(h.set_zone('Europe/Paris', run, self.zi)['changed'], False)
        self.assertFalse(any(c[1] == 'set-timezone' for c in run.calls))

    def test_utc(self):
        self.assertEqual(h.set_zone('UTC', Run('America/New_York'), self.zi)['status'], 'done')

    def test_refuses_bad_names(self):
        for z in ('../../etc/passwd', '/etc/passwd', 'America/../../x', '', None, 5, 'a b', '-rf', 'America/Nowhere'):
            run = Run()
            self.assertEqual(h.set_zone(z, run, self.zi)['status'], 'failed', z)
            self.assertFalse(any(c[1] == 'set-timezone' for c in run.calls), z)

    def test_refuses_a_directory(self):
        self.assertEqual(h.set_zone('America', Run(), self.zi)['status'], 'failed')

    def test_says_when_timedatectl_fails(self):
        r = h.set_zone('Europe/Paris', Run(fail=True), self.zi)
        self.assertEqual(r['status'], 'failed')
        self.assertIn('Access denied', r['error'])


if __name__ == '__main__':
    unittest.main()
