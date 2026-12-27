"""Tests for kyle-pi-helper's screen.brightness (0.14). Run: python3 -m unittest discover pi/test"""
import importlib.machinery, importlib.util, os, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_brightness', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
spec = importlib.util.spec_from_loader('helper_brightness', loader)
h = importlib.util.module_from_spec(spec)
loader.exec_module(h)
h.log = lambda *a: None
loader = importlib.machinery.SourceFileLoader('root_brightness', os.path.join(HERE, '..', 'kyle-pi-root.py'))
rootd = importlib.util.module_from_spec(importlib.util.spec_from_loader('root_brightness', loader))
loader.exec_module(rootd)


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
        h.BACKLIGHTS = os.path.join(tempfile.mkdtemp(), 'none')
        h.power.asleep = h.power.waiting = False

    def test_dims_from_the_monitors_own_level_and_puts_it_back(self):
        m = Monitor(80); h.ddc = m
        self.assertTrue(h.power.brightness(10))
        self.assertEqual(m.level, 8)
        self.assertTrue(h.power.brightness(50))
        self.assertEqual(m.level, 40)  # from the saved 80, not the dimmed 8
        self.assertTrue(h.power.brightness(None))
        self.assertEqual(m.level, 80)
        self.assertFalse(os.path.exists(h.BRIGHTNESS_FILE))

    def test_an_alarm_lifts_a_dimmed_screen_and_never_lowers_one(self):
        m = Monitor(80); h.ddc = m
        self.addCleanup(h.power.lifted, None)
        h.power.brightness(10)
        h.power.lifted(50)
        self.assertEqual(m.level, 40)
        h.power.brightness(5)  # the schedule goes on underneath
        self.assertEqual(m.level, 40)
        h.power.lifted(2)
        self.assertEqual(m.level, 4)
        h.power.lifted(None)
        self.assertEqual(m.level, 4)
        h.power.brightness(None)
        n = len(m.sets)
        h.power.lifted(30)
        self.assertEqual((m.level, len(m.sets)), (80, n))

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

    def panel(self, level=15, top=31):
        """A DSI panel in a fake /sys, set by the real root service's code."""
        d = os.path.join(tempfile.mkdtemp(), 'panel_backlight@1')
        os.makedirs(d)
        for f, v in (('brightness', level), ('max_brightness', top)):
            open(os.path.join(d, f), 'w').write(f'{v}\n')
        h.BACKLIGHTS = rootd.BACKLIGHTS = os.path.dirname(d)
        h.ddc = lambda *a: self.fail('a panel has no DDC/CI')
        def ask(op, args=None, timeout=60):
            try:
                return rootd.handle({'op': op, 'args': args}, [], 'kyle-helper')['value']
            except rootd.AppError as e:
                raise h.AppError(e.code, str(e))
        real, h.root = h.root, ask
        self.addCleanup(setattr, h, 'root', real)
        return lambda: int(open(os.path.join(d, 'brightness')).read())

    def test_panel_dims_in_its_own_steps_and_goes_back(self):
        now = self.panel()
        for level, step in ((35, 11), (3, 1), (1, 1), (100, 31), (0, 0)):
            self.assertTrue(h.power.brightness(level))
            self.assertEqual(now(), step)
        self.assertTrue(h.power.brightness(None))
        self.assertEqual(now(), 15)

    def test_panel_sleep_and_wake(self):
        now = self.panel()
        page = type('Page', (), {'cover': lambda self, on: None})()
        h.power.sleep(page)
        self.assertEqual(now(), 0)
        h.power.wake(page)
        self.assertEqual(now(), 15)

    def restarted(self, level):
        """A panel dimmed to `level` percent by a run that then ended, and the next run's Power, started."""
        now = self.panel()
        h.power.brightness(level)
        p = h.Power()
        p.start(wait=600)
        return now, p

    def test_a_restart_at_night_stays_dim_until_the_page_says(self):
        for level, step in ((3, 1), (0, 0)):
            now, p = self.restarted(level)
            self.assertEqual(now(), step)
            p.brightness(level)
            self.assertEqual(now(), step)
            p.give_up()  # the page has spoken: nothing left to do
            self.assertEqual(now(), step)
            p.brightness(None)
            self.assertEqual(now(), 15)

    def test_a_restart_while_asleep_stays_dark(self):
        now, p = self.restarted(0)
        p.sleep(type('Page', (), {'cover': lambda self, on: None})())
        p.give_up()
        self.assertEqual(now(), 0)

    def test_a_page_that_stays_silent_gets_the_screen_back(self):
        now, p = self.restarted(0)
        p.give_up()
        self.assertEqual(now(), 15)
        self.assertFalse(os.path.exists(h.BRIGHTNESS_FILE))

    def test_a_monitor_stays_dim_over_a_restart_too(self):
        m = Monitor(80); h.ddc = m
        h.power.brightness(10)
        p = h.Power()
        p.start(wait=600)
        self.assertEqual(m.level, 8)
        p.brightness(None)
        self.assertEqual(m.level, 80)

    def test_root_refuses_a_bad_level(self):
        self.panel()
        for bad in (None, -1, True, '5', 2.5):
            with self.assertRaises(rootd.AppError):
                rootd.set_backlight(bad)


if __name__ == '__main__':
    unittest.main()
