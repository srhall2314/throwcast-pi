"""Tests for the printer module's driver (read only status), against a fake Marlin on a pty.
Run: python3 -m unittest discover -s modules/printer/test"""
import json, os, re, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import printer as kp
LOGS = []
kp.log = lambda *a: LOGS.append(' '.join(map(str, a)))

M115 = ['FIRMWARE_NAME:Marlin Robin_nano_v2.1.6.b (Github) SOURCE_CODE_URL:github.com/MarlinFirmware/Marlin PROTOCOL_VERSION:1.0 '
        'MACHINE_TYPE:Neptune-2S EXTRUDER_COUNT:1', 'Cap:AUTOREPORT_TEMP:1', 'Cap:EMERGENCY_PARSER:0', 'Cap:PRINT_JOB:1']


class FakeMarlin:
    """The board's side of a pty: answers M115, M105, M27, M155 and the rest of the allow-list; remembers every line."""

    def __init__(self, printing=None):
        self.master, slave = os.openpty()
        self.path = os.ttyname(slave)
        self.slave = slave  # kept open so the pty lives until unplug()
        self.got, self.printing, self.auto, self.alive = [], printing, 0, True
        self.skip_m27 = 0  # answers to M27 to leave out (review C13)
        self.nozzle, self.bed = 24.5, 23.9
        self.server = threading.Thread(target=self.serve, daemon=True)
        self.server.start()
        threading.Thread(target=self.report, daemon=True).start()

    def say(self, *lines):
        try:
            os.write(self.master, ''.join(l + '\n' for l in lines).encode())
        except OSError:
            pass

    def temps(self):
        return f'T:{self.nozzle:.2f} /0.00 B:{self.bed:.2f} /0.00 T0:{self.nozzle:.2f} /0.00 @:0 B@:0 @0:0'

    def serve(self):
        buf = b''
        import select
        while self.alive:
            try:
                if not select.select([self.master], [], [], 0.1)[0]:
                    continue
                chunk = os.read(self.master, 1024)
            except OSError:
                return
            buf += chunk
            while b'\n' in buf:
                raw, buf = buf.split(b'\n', 1)
                cmd = raw.decode().strip()
                self.got.append(cmd)
                code = cmd.split()[0] if cmd else ''
                if code == 'M115':
                    self.say(*M115, 'ok')
                elif code == 'M105':
                    self.say('ok ' + self.temps())
                elif code == 'M27' and self.skip_m27:
                    self.skip_m27 -= 1
                elif code == 'M27':
                    self.say(f'SD printing byte {self.printing[0]}/{self.printing[1]}' if self.printing else 'Not SD printing', 'ok')
                elif code == 'M155':
                    self.auto = int(cmd.split('S')[1])
                    self.say('ok')
                else:
                    self.say('ok')

    def report(self):
        while self.alive:
            time.sleep(0.2)
            if self.auto:
                self.say(' ' + self.temps())

    def unplug(self):
        self.alive = False
        self.server.join(2)  # macOS hangs closing a pty another thread is reading
        time.sleep(0.25)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


def wait(pred, secs=5):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


class TestAllowList(unittest.TestCase):
    def test_allowed(self):
        for c in ('M105', 'm115', 'M27', 'M114', 'M119', 'M31', 'M155 S5', 'M155 S0'):
            self.assertTrue(kp.command(c))

    def test_refused(self):
        for c in ('G28', 'G1 X10', 'M104 S200', 'M140 S60', 'M109 S200', 'M190 S60', 'M24', 'M25', 'M23 file.gco', 'M32 file',
                  'M112', 'M410', 'M500', 'M502', 'M997', 'M18', 'M84', 'M106 S255', 'M155 S5\nG28', 'M105;G28', 'N1 M105*12',
                  'M155 S500', 'M155 X1', 'M105 S1', '', None, 'M1050'):
            with self.assertRaises(kp.PrinterError, msg=repr(c)):
                kp.command(c)

    def test_send_refuses_before_the_port(self):
        fake = FakeMarlin()
        p = kp.Printer(find=lambda: fake.path, poll=0.5, autoreport=1).start()
        try:
            self.assertTrue(wait(lambda: p.state == 'idle'))
            n = len(fake.got)
            for c in ('G28', 'M104 S200', 'M24', 'M140 S60'):
                with self.assertRaises(kp.PrinterError):
                    p.send(c)
            time.sleep(0.3)
            self.assertFalse(any(re.match(r'(G28|M104|M24|M140)', g) for g in fake.got[n:]))
        finally:
            p.stop()
            fake.unplug()

    def test_module_imports_nothing_from_the_helper(self):
        src = open(kp.__file__).read()
        self.assertNotRegex(src, r'(?m)^\s*(import|from)\s+.*(helper|kyle_pi|device_module)')


class TestPrinter(unittest.TestCase):
    def test_firmware_names(self):
        self.assertEqual(kp.Printer.firmware_of(M115[0]), 'Marlin Robin_nano_v2.1.6.b (Github)')
        self.assertEqual(kp.Printer.firmware_of('Firmware: Robin_nano_v2.1.6.b'), 'Robin_nano_v2.1.6.b')  # the Neptune 2S says this
        self.assertIsNone(kp.Printer.firmware_of('Cap:EEPROM:1'))

    def test_elegoo_m115(self):
        fake = FakeMarlin()
        global M115
        old = M115
        M115 = ['Firmware: Robin_nano_v2.1.6.b', 'Cap:AUTOREPORT_TEMP:1', 'Cap:EMERGENCY_PARSER:0']
        p = kp.Printer(find=lambda: fake.path, poll=0.5, autoreport=1).start()
        try:
            self.assertTrue(wait(lambda: p.state == 'idle' and p.nozzle['c'] is not None))
            self.assertEqual(p.firmware, 'Robin_nano_v2.1.6.b')
        finally:
            M115 = old
            p.stop()
            fake.unplug()

    def test_connects_reads_firmware_and_autoreport(self):
        fake = FakeMarlin()
        p = kp.Printer(find=lambda: fake.path, poll=0.5, autoreport=1).start()
        try:
            self.assertTrue(wait(lambda: p.state == 'idle' and p.nozzle['c'] is not None))
            s = p.snapshot()
            self.assertTrue(s['firmware'].startswith('Marlin Robin_nano_v2.1.6.b'))
            self.assertTrue(s['caps']['AUTOREPORT_TEMP'])
            self.assertFalse(s['caps']['EMERGENCY_PARSER'])
            self.assertEqual(s['nozzle'], {'c': 24.5, 'target': 0.0})
            self.assertEqual(s['bed'], {'c': 23.9, 'target': 0.0})
            self.assertIsNone(s['printing'])
            self.assertIn('M115', fake.got)
            self.assertIn('M155 S1', fake.got)
            # Autoreport lines move the temperatures without asking.
            fake.nozzle = 31.0
            self.assertTrue(wait(lambda: p.nozzle['c'] == 31.0))
            self.assertTrue(wait(lambda: fake.got.count('M27') >= 2, 3))  # polled
            # Everything it sent is on the allow-list.
            for g in fake.got:
                kp.command(g)
        finally:
            p.stop()
            fake.unplug()
        self.assertEqual(fake.got[-1], 'M155 S0')

    def test_one_missed_m27_answer_keeps_the_link(self):
        # Review C13: the link drops after three misses in a row, not one.
        fake = FakeMarlin()
        p = kp.Printer(find=lambda: fake.path, poll=0.3, autoreport=1).start()
        offline = []
        try:
            self.assertTrue(wait(lambda: p.state == 'idle'))
            n = fake.got.count('M115')
            fake.skip_m27 = 1
            t0 = time.time()
            while time.time() - t0 < 7:
                if p.state == 'offline':
                    offline.append(time.time())
                time.sleep(0.1)
            self.assertEqual(offline, [])
            self.assertEqual(fake.got.count('M115'), n, 'no reconnect')
            self.assertEqual(fake.skip_m27, 0)
        finally:
            p.stop()
            fake.unplug()

    def test_a_failed_download_is_listed_an_hour_then_goes(self):
        # Review C24.
        files = kp.Files(tempfile.mkdtemp())
        files.pending['f1'] = {'state': 'failed', 'name': 'x.stl', 'kind': 'stl', 'error': 'HTTP 404', 'failed_at': time.time()}
        self.assertEqual([f['id'] for f in files.list()], ['f1'])
        self.assertNotIn('failed_at', files.list()[0])
        files.pending['f1']['failed_at'] -= kp.FAILED_KEPT + 1
        self.assertEqual(files.list(), [])

    def test_sd_progress(self):
        fake = FakeMarlin(printing=(2500, 10000))
        p = kp.Printer(find=lambda: fake.path, poll=0.3, autoreport=1).start()
        try:
            self.assertTrue(wait(lambda: p.state == 'printing'))
            self.assertEqual(p.snapshot()['printing'], {'from': 'sd', 'byte': 2500, 'total': 10000, 'pct': 25.0})
            fake.printing = None
            self.assertTrue(wait(lambda: p.state == 'idle'))
            self.assertIsNone(p.sd['pct'])
        finally:
            p.stop()
            fake.unplug()

    def test_paused_when_the_byte_stops_moving(self):
        p = kp.Printer(find=lambda: None)
        p.progress(100, 1000)
        self.assertEqual(p.state, 'printing')
        p.sd_moved_at -= 31
        p.progress(100, 1000)
        self.assertEqual(p.state, 'paused')
        p.progress(150, 1000)
        self.assertEqual(p.state, 'printing')

    def test_error_line(self):
        p = kp.Printer(find=lambda: None)
        p.state = 'idle'
        p.line('Error:Printer halted. kill() called!')
        self.assertEqual(p.state, 'error')

    def test_unplug_and_reconnect(self):
        fake = FakeMarlin()
        path = {'p': fake.path}
        p = kp.Printer(find=lambda: path['p'] if path['p'] and os.path.exists(path['p']) else None, poll=0.3, autoreport=1)
        p.start()
        try:
            self.assertTrue(wait(lambda: p.state == 'idle'))
            fake.unplug()
            path['p'] = None
            self.assertTrue(wait(lambda: p.state == 'offline' and not p.found, 8))
            self.assertIsNone(p.snapshot()['nozzle']['c'])
            fake2 = FakeMarlin()
            path['p'] = fake2.path
            self.assertTrue(wait(lambda: p.state == 'idle' and p.found, 12))
        finally:
            p.stop()
            if 'fake2' in locals():
                fake2.unplug()

    def test_not_a_printer(self):
        master, slave = os.openpty()  # answers nothing
        p = kp.Printer(find=lambda: os.ttyname(slave), poll=0.3)
        try:
            p.fd = None
            with self.assertRaises(ConnectionError):
                p.connect(os.ttyname(slave))
            self.assertFalse(p.found)
        finally:
            p.close()
            os.close(master)
            os.close(slave)


class TestDeclaration(unittest.TestCase):
    def test_declaration_fits_the_servers_shape(self):
        for t in kp.TOOLS:
            self.assertRegex(t['name'], r'^[a-z][a-z0-9_]{0,29}\.[a-z][a-z0-9_]{0,39}$')
            self.assertTrue(t['about'].strip())
            self.assertLessEqual(len(t['about']), 500)
            self.assertTrue(5 <= t.get('ttl', 30) <= 120)



if __name__ == '__main__':
    unittest.main()
