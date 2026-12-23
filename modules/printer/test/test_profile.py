"""Printer profiles: another Marlin printer than the Neptune 2S. Run: python3 -m unittest discover -s modules/printer/test"""
import copy, json, os, re, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import printer as kp

kp.log = lambda *a: None


class Profile(unittest.TestCase):
    def setUp(self):
        self.saved = copy.deepcopy((kp.BED, kp.HEAT_CAPS, kp.PARK, kp.PROFILE))
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        for live, old in zip((kp.BED, kp.HEAT_CAPS, kp.PARK, kp.PROFILE), self.saved):
            live.clear()
            live.update(old)
        kp.TOOLS = kp.tools()

    def load(self, p):
        path = os.path.join(self.dir, 'profile.json')
        with open(path, 'w') as f:
            json.dump(p, f)
        return kp.load_profile(['/nonexistent/profile.json', path])

    def test_none_is_the_neptune(self):
        self.assertIsNone(kp.load_profile(['/nonexistent/profile.json']))
        self.assertEqual(kp.BED, {'x': 220.0, 'y': 220.0, 'z': 250.0})
        self.assertIs(kp.PROFILE['ini'], kp.NEPTUNE_INI)

    def test_a_smaller_printer(self):
        self.load({'name': 'Tiny Marlin', 'bed': {'x': 180, 'y': 180, 'z': 180}, 'heat_caps': {'nozzle': 240, 'bed': 90}})
        self.assertEqual(kp.BED, {'x': 180.0, 'y': 180.0, 'z': 180.0})
        self.assertEqual(kp.PARK['y'], 160.0)
        ini = kp.PROFILE['ini']
        self.assertIn('bed_shape = 0x0,180x0,180x180,0x180', ini)
        self.assertIn('max_print_height = 180', ini)
        self.assertNotIn('Y200', ini)                      # the purge line and park fit the bed
        self.assertIn('Y160', ini)
        tools = {t['name']: t for t in kp.TOOLS}
        self.assertIn('180 × 180 × 180 mm', tools['printer.upload']['about'])
        self.assertIn('Tiny Marlin', tools['printer.slice']['about'])
        self.assertEqual(tools['printer.preheat']['args']['nozzle']['max'], 240)
        with self.assertRaises(kp.PrinterError) as e:   # the file check uses the new bed
            kp.check_line('G1 X200 Y10', {})
        self.assertEqual(e.exception.code, 'out_of_bounds')
        with self.assertRaises(kp.PrinterError) as e:
            kp.check_line('M104 S250', {})
        self.assertEqual(e.exception.code, 'too_hot')

    def test_its_own_slicer_settings(self):
        self.load({'name': 'Mine', 'slicer_ini': 'bed_shape = 0x0,235x0,235x235,0x235\nstart_gcode = G28', 'bed': {'x': 235, 'y': 235}})
        self.assertTrue(kp.PROFILE['ini'].startswith('bed_shape = 0x0,235x0'))
        self.assertTrue(kp.PROFILE['ini'].endswith('\n'))

    def test_what_is_refused(self):
        for bad in ({}, {'name': 'x', 'bed': {'x': 5}}, {'name': 'x', 'heat_caps': {'nozzle': 400}},
                    {'name': 'x', 'heat_caps': {'bed': 150}}, {'name': 'x', 'park': {'y': 999}},
                    {'name': 'x', 'nozzle_mm': 3}, {'name': 'x', 'slicer_ini': 'no start code'}, {'name': 'x', 'bed': {'w': 1}}):
            with self.assertRaises(kp.PrinterError, msg=bad):
                self.load(bad)
        self.assertEqual(kp.BED['x'], 220.0)               # nothing applied from a bad one


if __name__ == '__main__':
    unittest.main()
