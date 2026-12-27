"""printer.settings (1.4): heat off when idle, saved on the Pi. Run: python3 -m unittest discover -s modules/printer/test"""
import json, os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, os.path.join(HERE, '..', '..', '..', 'pi'))
import device_module as dm, main, printer as P


class M:
    def __init__(self):
        self.state_dir, self.tools = tempfile.mkdtemp(), {}

    def tool(self, action, about, args=None, ttl=30):
        def add(fn):
            self.tools[action] = fn
            return fn
        return add


class Printer:
    idle_heat, found = P.IDLE_HEAT_S, True


class Settings(unittest.TestCase):
    def test_set_saved_and_read_back(self):
        m, p = M(), Printer()
        main.add_settings(m, p)
        self.assertEqual(m.tools['settings']({}), {'idle_heat_minutes': 20, 'printer': P.PROFILE['name'] + ', connected'})
        self.assertEqual(m.tools['settings']({'idle_heat_minutes': 5})['idle_heat_minutes'], 5)
        self.assertEqual(p.idle_heat, 300)
        p2 = Printer()
        main.add_settings(m, p2)  # a restart: the saved value
        self.assertEqual(p2.idle_heat, 300)

    def test_never_longer_than_20_minutes(self):
        m, p = M(), Printer()
        main.add_settings(m, p)
        for bad in (30, 0, 7, True, '10'):
            with self.assertRaises(dm.ToolError):
                m.tools['settings']({'idle_heat_minutes': bad})
        with open(os.path.join(m.state_dir, 'settings.json'), 'w') as f:
            json.dump({'idle_heat_minutes': 60}, f)
        p2 = Printer()
        main.add_settings(m, p2)
        self.assertEqual(p2.idle_heat, P.IDLE_HEAT_S)


if __name__ == '__main__':
    unittest.main()
