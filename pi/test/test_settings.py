"""Tests for the settings page (0.23): module.json's settings, the helper's settings actions, and the modules that
have some. Run: python3 -m unittest discover -s pi/test"""
import importlib.machinery, importlib.util, json, os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
sys.path.insert(0, os.path.join(HERE, '..'))
import device_module as dm

loader = importlib.machinery.SourceFileLoader('helper_settings', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_settings', loader))
loader.exec_module(h)
h.log = lambda *a: None
MODULES = os.path.join(HERE, '..', '..', 'modules')


class Format(unittest.TestCase):
    def test_the_alarm_and_the_printer(self):
        a = dm.read_manifest(os.path.join(MODULES, 'alarm'))['settings']
        self.assertEqual([(i['type'], i.get('key')) for i in a], [('number', 'volume'), ('number', 'speaker_level'), ('choice', 'snooze_minutes'), ('choice', 'light_after_minutes')])
        self.assertEqual(a[0]['try'], 'test_sound')
        p = dm.read_manifest(os.path.join(MODULES, 'printer'))['settings']
        self.assertEqual([i['type'] for i in p], ['view', 'choice', 'info'])
        self.assertEqual([c['value'] for c in p[0]['choices']], ['takeover', 'rotation', 'off'])  # filled in by the Pi

    def test_none_is_an_empty_list(self):
        self.assertEqual(dm.read_settings([]), [])

    def test_refused(self):
        ok = {'type': 'choice', 'key': 'k', 'label': 'K', 'choices': [{'value': 1, 'label': 'One'}, {'value': 2, 'label': 'Two'}]}
        for bad in ('x', {}, [ok] * 7, [dict(ok, type='slider')], [dict(ok, label='')], [dict(ok, label='x' * 25)],
                    [dict(ok, key='Bad Key')], [ok, ok],  # keys differ
                    [dict(ok, choices=ok['choices'][:1])], [dict(ok, choices=[{'value': 1}] * 2)],
                    [dict(ok, choices=[{'value': {}, 'label': 'x'}] * 2)],
                    [{'type': 'number', 'key': 'n', 'label': 'N', 'min': 5, 'max': 5}],
                    [{'type': 'number', 'key': 'n', 'label': 'N', 'min': 0, 'max': 10, 'step': 0}],
                    [{'type': 'number', 'key': 'n', 'label': 'N', 'min': True, 'max': 10}],
                    [{'type': 'number', 'key': 'n', 'label': 'N', 'min': 0, 'max': 10, 'try': 'no such'}],
                    [{'type': 'button', 'label': 'Go'}],
                    [{'type': 'view', 'label': 'V', 'choices': [{'value': 'big', 'label': 'Big'}, {'value': 'off', 'label': 'Off'}]}]):
            with self.assertRaises(dm.ManifestError, msg=bad):
                dm.read_settings(bad)

    def test_only_what_the_page_needs_is_kept(self):
        s = dm.read_settings([{'type': 'switch', 'key': 's', 'label': ' On ', 'extra': '<b>'}])
        self.assertEqual(s, [{'type': 'switch', 'label': 'On', 'key': 's'}])


class Host:
    """module_host.Host, faked: one module with the alarm's settings, and one with the printer's."""

    def __init__(self):
        self.ran = []
        self.items = {n: dm.read_manifest(os.path.join(MODULES, n))['settings'] for n in ('alarm', 'printer')}
        self.values = {'alarm': {'volume': 70, 'snooze_minutes': 9, 'light_after_minutes': 30, 'inbox': True},
                       'printer': {'idle_heat_minutes': 20, 'printer': 'Neptune 2S, connected'}}

    def settings(self):
        return [(n, n.title(), self.items[n]) for n in sorted(self.items)]

    def run(self, name, action, args, timeout=120):
        self.ran.append((name, action, args))
        if action == 'settings':
            self.values[name].update(args)
            return dict(self.values[name])
        if action == 'test_sound':
            return {'played': True}
        raise dm.ToolError('unknown', 'no')


class Views:
    def __init__(self):
        self.modes = {}

    def set_mode(self, module, mode, app=None):
        self.modes[module] = mode


class Actions(unittest.TestCase):
    def setUp(self):
        self.host, self.views = Host(), Views()
        self.s = h.Settings(self.host, self.views, turn=lambda op, a, timeout: {'degrees': 90})

    def test_list(self):
        v = self.s.run('list', {})
        self.assertEqual(v['screen']['degrees'], 90)
        self.assertEqual([m['module'] for m in v['modules']], ['alarm', 'printer'])
        self.assertEqual(v['modules'][1]['values'], {'idle_heat_minutes': 20, 'printer': 'Neptune 2S, connected', 'view': 'takeover'})
        self.assertEqual(self.host.ran, [('alarm', 'settings', {}), ('printer', 'settings', {})])

    def test_a_module_that_doesnt_answer_still_shows(self):
        def run(name, action, args, timeout=120):
            raise dm.ToolError('unavailable', 'alarm isn\'t answering on this Pi.')
        self.host.run = run
        v = self.s.run('list', {})
        self.assertEqual(v['modules'][0]['values'], {})
        self.assertIn('answering', v['modules'][0]['error'])

    def test_set_through_the_modules_own_tool(self):
        self.assertEqual(self.s.run('set', {'module': 'alarm', 'key': 'snooze_minutes', 'value': 15})['snooze_minutes'], 15)
        self.assertEqual(self.host.ran[-1], ('alarm', 'settings', {'snooze_minutes': 15}))
        self.s.run('set', {'module': 'alarm', 'key': 'volume', 'value': 40})
        self.assertEqual(self.host.ran[-1], ('alarm', 'settings', {'volume': 40}))

    def test_view_is_the_status_view(self):
        self.assertEqual(self.s.run('set', {'module': 'printer', 'key': 'view', 'value': 'off'}), {'view': 'off'})
        self.assertEqual(self.views.modes, {'printer': 'off'})
        self.assertEqual(self.host.ran, [])

    def test_refused(self):
        for a in ({'module': 'alarm', 'key': 'snooze_minutes', 'value': 7},     # not one of its choices
                  {'module': 'alarm', 'key': 'snooze_minutes', 'value': '9'},
                  {'module': 'alarm', 'key': 'snooze_minutes', 'value': True},
                  {'module': 'alarm', 'key': 'volume', 'value': 5},
                  {'module': 'alarm', 'key': 'volume', 'value': True},
                  {'module': 'alarm', 'key': 'inbox', 'value': False},          # not on the page
                  {'module': 'printer', 'key': 'printer', 'value': 'x'},       # info is shown, never set
                  {'module': 'printer', 'key': 'view', 'value': 'big'},
                  {'module': 'birds', 'key': 'x', 'value': 1}):
            with self.assertRaises(h.AppError, msg=a):
                self.s.run('set', a)
        self.assertEqual(self.host.ran, [])
        with self.assertRaises(h.AppError):
            self.s.run('nosuch', {})

    def test_play_it_runs_the_try_with_the_slider(self):
        self.assertEqual(self.s.run('press', {'module': 'alarm', 'action': 'test_sound', 'value': 50}), {'played': True})
        self.assertEqual(self.host.ran[-1], ('alarm', 'test_sound', {'volume': 50}))
        for a in ({'module': 'alarm', 'action': 'stop'}, {'module': 'alarm', 'action': 'test_sound', 'value': 500}, {'module': 'alarm'}):
            with self.assertRaises(h.AppError, msg=a):
                self.s.run('press', a)

    def test_brightness_is_checked(self):
        for v in (0, 101, '50', True, None):
            with self.assertRaises(h.AppError):
                self.s.run('brightness', {'level': v})


class Brightness(unittest.TestCase):
    """Settings › Brightness on a backlit panel (0-31, like the Touch Display 2)."""

    def setUp(self):
        self.level, self.file = [15], os.path.join(tempfile.mkdtemp(), 'brightness')
        self.old = h.panel, h.set_level, h.BRIGHTNESS_FILE, h.power
        h.panel = lambda: (self.level[0], 31)
        h.set_level = lambda v: self.level.__setitem__(0, v) or True
        h.BRIGHTNESS_FILE, h.power = self.file, h.Power()

    def tearDown(self):
        h.panel, h.set_level, h.BRIGHTNESS_FILE, h.power = self.old

    def test_by_day_it_shows_at_once(self):
        self.assertEqual(h.screen_brightness(), 48)
        self.assertEqual(h.set_screen_brightness(100), 100)
        self.assertEqual(self.level[0], 31)
        h.set_screen_brightness(5)
        self.assertEqual(self.level[0], 2)

    def test_at_night_it_waits_for_morning(self):
        h.power.brightness(10)  # the board's night: dimmed to 10%
        dimmed = self.level[0]
        self.assertEqual(h.set_screen_brightness(100), 100)
        self.assertEqual(self.level[0], dimmed)  # still dim
        with open(self.file) as f:
            self.assertEqual(f.read(), '31')  # what morning puts back
        h.power.brightness(None)
        self.assertEqual(self.level[0], 31)


if __name__ == '__main__':
    unittest.main()
