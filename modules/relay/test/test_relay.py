"""The relay template, through its socket as the Pi calls it. Run: python3 -m unittest discover -s modules/relay/test"""
import getpass, os, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.dirname(HERE)
PI = os.path.join(FOLDER, '..', '..', 'pi')
sys.path.insert(0, PI)
import device_module as dm


class Relay(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='dm-')
        self.sock = os.path.join(self.tmp, 'm.sock')
        env = {**os.environ, 'DEVICE_MODULE_STATE': self.tmp, 'DEVICE_MODULE_SOCKET': self.sock, 'RELAY_MAX_MIN': '5',
               'DEVICE_MODULE_DEV_CALLER': getpass.getuser(), 'PYTHONPATH': PI}
        self.p = subprocess.Popen([sys.executable, 'main.py'], cwd=FOLDER, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if os.path.exists(self.sock):
                break
            time.sleep(0.05)

    def tearDown(self):
        self.p.terminate()
        self.p.wait(5)

    def ask(self, **msg):
        return dm.call(self.sock, msg)

    def test_declares_its_tools(self):
        h = self.ask(op='hello')['value']
        self.assertEqual([t['name'] for t in h['tools']], ['relay.status', 'relay.on', 'relay.off'])
        self.assertEqual(h['tools'][1]['args']['minutes']['max'], 5)

    def test_on_off_and_caps(self):
        r = self.ask(op='run', action='on', args={'minutes': 2})
        self.assertTrue(r['ok'])
        self.assertEqual(r['value']['state'], 'on')
        self.assertEqual(self.ask(op='state')['value']['reading']['data']['on'], True)
        self.assertEqual(self.ask(op='run', action='on', args={'minutes': 99})['code'], 'bad_args')
        self.assertEqual(self.ask(op='run', action='off', args={})['value']['state'], 'off')

    def test_stop_makes_it_safe(self):
        self.ask(op='run', action='on', args={'minutes': 2})
        self.ask(op='stop')
        self.assertEqual(self.ask(op='run', action='status', args={})['value']['state'], 'off')


    def test_the_time_limit_holds_when_the_clock_is_set_back(self):
        self.tearDown()
        os.unlink(self.sock)
        # Minutes go by in seconds, and the clock goes back an hour once the relay is on.
        back = os.path.join(self.tmp, 'back')
        fast = ('import os, runpy, sys, threading, time\nm, t = time.monotonic, time.time\ntime.monotonic = lambda: m() * 60\n'
                f'time.time = lambda: t() - (3600 if os.path.exists({back!r}) else 0)\n'
                'sys.path.insert(0, os.getcwd())\nrunpy.run_path("main.py", run_name="__main__")\n')
        env = {**os.environ, 'DEVICE_MODULE_STATE': self.tmp, 'DEVICE_MODULE_SOCKET': self.sock,
               'DEVICE_MODULE_DEV_CALLER': getpass.getuser(), 'PYTHONPATH': PI}
        self.p = subprocess.Popen([sys.executable, '-c', fast], cwd=FOLDER, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if os.path.exists(self.sock):
                break
            time.sleep(0.05)
        self.assertEqual(self.ask(op='run', action='on', args={'minutes': 2})['value']['state'], 'on')
        open(back, 'w').close()
        time.sleep(4)
        self.assertEqual(self.ask(op='run', action='status', args={})['value']['state'], 'off')


if __name__ == '__main__':
    unittest.main()
