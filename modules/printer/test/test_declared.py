"""Kyle takes every tool the printer declares: one bad arg and it refuses the Pi's whole list (1.4.0: an enum on a number).
Run: python3 -m unittest discover -s modules/printer/test"""
import importlib.machinery, importlib.util, os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE, PI = os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')
sys.path.insert(0, MODULE)
sys.path.insert(0, PI)
import device_module as dm, main, printer as P

loader = importlib.machinery.SourceFileLoader('dmdev', os.path.join(PI, 'device-module-dev'))
dev = importlib.util.module_from_spec(importlib.util.spec_from_loader('dmdev', loader))
loader.exec_module(dev)


class Printer:
    idle_heat, found = P.IDLE_HEAT_S, True


class Declared(unittest.TestCase):
    def setUp(self):
        m = dm.Module(os.path.abspath(MODULE), state=tempfile.mkdtemp())
        for t in P.TOOLS:
            m.add_tool(t, lambda a: None)
        main.add_settings(m, Printer())
        m.stream(P.STREAM)
        self.m = m

    def test_kyle_takes_them_all(self):
        self.assertIn('printer.settings', [t['name'] for t in self.m.tools])
        problems = dev.kyle_problems('printer', {'tools': self.m.tools, 'streams': self.m.streams})
        self.assertEqual([w for level, w in problems if level == 'error'], [])

    def test_number_args_have_no_enum(self):
        numbers = [(t['name'], k, a) for t in self.m.tools for k, a in (t.get('args') or {}).items() if a['type'] == 'number']
        self.assertIn(('printer.settings', 'idle_heat_minutes'), [n[:2] for n in numbers])
        for tool, k, a in numbers:
            self.assertNotIn('enum', a, f'{tool} {k}: Kyle takes an enum on a string arg only')


if __name__ == '__main__':
    unittest.main()
