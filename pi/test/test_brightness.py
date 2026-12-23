"""Tests for kyle-pi-helper's screen.brightness (0.14). Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, os, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_brightness', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
spec = importlib.util.spec_from_loader('helper_brightness', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
h.log = lambda *a: None


class Monitor:
    """ddcutil, faked: a monitor at `level` of 100, or none (no DDC/CI)."""
    def __init__(self, level=80, present=True):
        self.level, self.present, self.sets = level, present, []
    def __call__(self, *args):
        if not self.present:
            return None
        if args[0] == 'getvcp':
            return f'VCP 10 C {self.level} 100\n'
        if args[0] == 'setvcp':
            self.level = int(args[2]); self.sets.append(self.level)
            return ''


class Brightness(unittest.TestCase):
    def setUp(self):
        h.BRIGHTNESS_FILE = os.path.join(tempfile.mkdtemp(), 'brightness')
        h.power.asleep = False

    def test_dims_from_the_monitors_own_level_and_puts_it_back(self):
        m = Monitor(80); h.ddc = m
        self.assertTrue(h.power.brightness(10))
        self.assertEqual(m.level, 8)
        self.assertTrue(h.power.brightness(50))
        self.assertEqual(m.level, 40)  # from the saved 80, not the dimmed 8
        self.assertTrue(h.power.brightness(None))
        self.assertEqual(m.level, 80)
        self.assertFalse(os.path.exists(h.BRIGHTNESS_FILE))

    def test_no_ddc(self):
        h.ddc = Monitor(present=False)
        self.assertFalse(h.power.brightness(10))

    def test_asleep_waits(self):
        m = Monitor(80); h.ddc = m
        h.power.asleep = True
        self.assertTrue(h.power.brightness(10))
        self.assertEqual(m.sets, [])

    def test_full_without_a_dim_changes_nothing(self):
        m = Monitor(80); h.ddc = m
        self.assertTrue(h.power.brightness(None))
        self.assertEqual(m.sets, [])


if __name__ == '__main__':
    unittest.main()
