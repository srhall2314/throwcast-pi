"""Tests for the printer's control tools (step 2): files, slicing, printing from the Pi with line numbers and checksums,
pause, resume, cancel, preheat and the Pi's own safety. Against a fake Marlin on a pty. Run: python3 -m unittest discover -s modules/printer/test"""
import os, re, select, shutil, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import device_buffer as kb, printer as kp

kp.log = lambda *a: None


class Marlin:
    """A fake Marlin that checks line numbers and checksums like the real one, asks for resends, waits on M109 while
    reporting temperatures, answers M114, and can go silent (a stall)."""

    def __init__(self):
        self.master, slave = os.openpty()
        self.path, self.slave = os.ttyname(slave), slave
        self.got, self.numbered, self.alive = [], [], True
        self.expect = 1
        self.resend_once = set()   # line numbers to ask for again, once
        self.silent = False
        self.pos = {'X': 10.0, 'Y': 20.0, 'Z': 0.3, 'E': 5.0}
        self.nozzle, self.bed, self.tn, self.tb = 21.0, 20.0, 0, 0
        self.delay = 0.0
        self.heat_hold = None      # an Event: M109 waits (reporting temperatures) until it's set
        self.server = threading.Thread(target=self.serve, daemon=True)
        self.server.start()

    def say(self, *lines):
        try:
            os.write(self.master, ''.join(l + '\n' for l in lines).encode())
        except OSError:
            pass

    def temps(self):
        return f'T:{self.nozzle:.2f} /{self.tn:.2f} B:{self.bed:.2f} /{self.tb:.2f} @:0 B@:0'

    def serve(self):
        buf = b''
        while self.alive:
            try:
                if not select.select([self.master], [], [], 0.05)[0]:
                    continue
                buf += os.read(self.master, 4096)
            except OSError:
                return
            while b'\n' in buf:
                raw, buf = buf.split(b'\n', 1)
                self.handle(raw.decode().strip())

    def handle(self, line):
        self.got.append(line)
        if self.silent:
            return
        m = re.fullmatch(r'N(\d+) (.*)\*(\d+)', line)
        cmd = line
        if m:
            n, cmd, cs = int(m.group(1)), m.group(2), int(m.group(3))
            if kp.checksum(f'N{n} {cmd}') != cs:
                self.say('Error:checksum mismatch, Last Line: %d' % (self.expect - 1), f'Resend: {self.expect}', 'ok')
                return
            if n != self.expect:
                self.say(f'Error:Line Number is not Last Line Number+1, Last Line: {self.expect - 1}', f'Resend: {self.expect}', 'ok')
                return
            if n in self.resend_once:
                self.resend_once.discard(n)
                self.say(f'Error:checksum mismatch, Last Line: {n - 1}', f'Resend: {n}', 'ok')
                return
            self.expect = n + 1
            self.numbered.append(cmd)
        code = cmd.split()[0].upper() if cmd else ''
        if self.delay:
            time.sleep(self.delay)
        if code == 'M110':
            self.expect = int(re.search(r'N(\d+)', cmd).group(1)) + 1
            self.say('ok')
        elif code == 'M115':
            self.say('Firmware: Robin_nano_v2.1.6.b', 'Cap:AUTOREPORT_TEMP:1', 'Cap:EMERGENCY_PARSER:0', 'ok')
        elif code == 'M105':
            self.say('ok ' + self.temps())
        elif code == 'M27':
            self.say('Not SD printing', 'ok')
        elif code == 'M114':
            p = self.pos
            self.say(f'X:{p["X"]:.2f} Y:{p["Y"]:.2f} Z:{p["Z"]:.2f} E:{p["E"]:.2f} Count X:0 Y:0 Z:0', 'ok')
        elif code in ('M104', 'M109'):
            self.tn = float(re.search(r'S(\d+)', cmd).group(1))
            if code == 'M109':
                for _ in range(3):
                    self.say(' ' + self.temps() + ' W:?')
                    time.sleep(0.1)
                while self.heat_hold is not None and not self.heat_hold.is_set() and self.alive:
                    self.say(' ' + self.temps() + ' W:?')
                    time.sleep(0.2)
                self.nozzle = self.tn or self.nozzle
            self.say('ok')
        elif code in ('M140', 'M190'):
            self.tb = float(re.search(r'S(\d+)', cmd).group(1))
            if code == 'M190':
                self.bed = self.tb or self.bed
            self.say('ok')
        elif code in ('G0', 'G1'):
            for ax in 'XYZE':
                v = re.search(ax + r'(-?[\d.]+)', cmd)
                if v:
                    self.pos[ax] = float(v.group(1))
            self.say('ok')
        else:
            self.say('ok')

    def unplug(self):
        self.alive = False
        self.server.join(2)
        time.sleep(0.2)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


def wait(pred, secs=8):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def gcode(layers=4, per=20, extra=''):
    out = ['; a test print', 'M140 S60', 'M104 S210', 'M190 S60', 'M109 S210', 'G28', 'G90', 'M82', 'G92 E0']
    e = 0.0
    for l in range(layers):
        out.append(';LAYER_CHANGE')
        out.append(f'G1 Z{0.2 * (l + 1):.2f} F600')
        for i in range(per):
            e += 0.05
            out.append(f'G1 X{50 + i} Y{50 + (i % 5)} E{e:.3f} F1800 ; move')
    out += [extra, 'M104 S0', 'M140 S0', 'M84', '; estimated printing time (normal mode) = 1h 2m 3s', '; filament used [mm] = 123.4']
    return '\n'.join(out) + '\n'


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)  # last: after the printer's threads are stopped
        self.files = kp.Files(os.path.join(self.root, 'files'), resolve=lambda host: True)
        self.notices = []

    def add(self, text, name='test.gcode'):
        p = os.path.join(self.root, 'in')
        with open(p, 'w') as f:
            f.write(text)
        return self.files.save(self.files.new_id(), p, name, 'gcode', 'test')

    def start(self, **k):
        self.m = Marlin()
        self.buf = kb.Buffer(os.path.join(self.root, 'buffer'), 'printer', sample_every=0, fields=['nozzle.c', 'bed.c'], progress='pct')
        self.p = kp.Printer(find=lambda: self.m.path, poll=0.5, autoreport=0, buffer=self.buf, files=self.files,
                            on_notice=lambda *a: self.notices.append(a), **k).start()
        self.addCleanup(self.stop)
        self.assertTrue(wait(lambda: self.p.state == 'idle' and self.p.nozzle['c'] is not None))

    def stop(self):
        self.p.running = False
        self.p.close()
        self.m.unplug()

    def outcome(self):
        return self.buf.summary(self.buf.last_closed())


class TestFiles(Base):
    def test_gcode_is_checked_and_described(self):
        m = self.add(gcode())
        g = m['gcode']
        self.assertEqual(g['est_s'], 3723)
        self.assertEqual(g['filament_mm'], 123.4)
        self.assertEqual(g['max_nozzle'], 210)
        self.assertEqual(g['max_bed'], 60)
        self.assertEqual(g['layer_count'], 4)
        self.assertEqual(g['bounds']['x'], [50, 69])
        with open(self.files._p(m['id'], 'run')) as f:
            run = f.read().splitlines()
        self.assertFalse(any(';' in l for l in run))
        self.assertEqual(len(run), g['lines'])
        self.assertEqual([x['id'] for x in self.files.list()], [m['id']])

    def test_refuses_too_hot_out_of_bounds_and_firmware_changes(self):
        for extra, code in (('M104 S300', 'too_hot'), ('M109 R270', 'too_hot'), ('M140 S120', 'too_hot'), ('M190 S110', 'too_hot'),
                            ('G1 X400 Y10', 'out_of_bounds'), ('G1 Z300', 'out_of_bounds'), ('M500', 'bad_file'), ('M502', 'bad_file'),
                            ('M997', 'bad_file'), ('M303 E0 S200', 'bad_file'), ('N5 G1 X1*33', 'bad_file'), ('M110 N0', 'bad_file')):
            with self.assertRaises(kp.PrinterError, msg=extra) as e:
                self.add(gcode(extra=extra))
            self.assertEqual(e.exception.code, code, extra)
        self.assertEqual(self.files.list(), [])  # nothing refused is kept

    def test_relative_moves_arent_bounds_checked(self):
        self.add(gcode(extra='G91\nG1 Z10\nG90'))

    def test_upload_checks_the_url(self):
        f = kp.Files(os.path.join(self.root, 'f2'), resolve=lambda host: host != 'printer.local')
        for url in ('http://example.com/a.gcode', 'ftp://example.com/a.gcode', 'https://printer.local/a.gcode', '', None):
            with self.assertRaises(kp.PrinterError):
                f.upload(url)
        with self.assertRaises(kp.PrinterError):
            f.upload('https://example.com/a.zip')  # not a kind it takes

    def test_a_file_sent_through_kyle(self):
        import io
        class F:  # what the module SDK hands a tool for a "file" argument
            def __init__(s, name, body):
                s.name, s.body, s.bytes = name, body, len(body)
            def open(s):
                return io.BytesIO(s.body)
        f = kp.Files(os.path.join(self.root, 'f5'), resolve=lambda host: True)
        m = f.take(F('cube.gcode', gcode().encode()))
        self.assertEqual((m['name'], m['kind'], m['from']), ('cube.gcode', 'gcode', 'sent through Kyle'))
        self.assertEqual(m['gcode']['est_s'], 3723)
        with self.assertRaises(kp.PrinterError):
            f.take(F('hot.gcode', gcode(extra='M104 S400').encode()))  # checked like an upload
        with self.assertRaises(kp.PrinterError):
            f.take(F('notes.txt', b'hi'))
        self.assertEqual(f.take(F('model', b'solid x\nendsolid x\n'), kind='stl')['kind'], 'stl')
        self.assertEqual(len([x for x in f.list() if x['from'] == 'sent through Kyle']), 2)

    def test_upload_downloads_and_checks(self):
        body = gcode().encode()
        def fetch(url, dst, cap):
            with open(dst, 'wb') as out:
                out.write(body)
            yield len(body)
        f = kp.Files(os.path.join(self.root, 'f3'), fetch=fetch, resolve=lambda host: True)
        m = f.upload('https://example.com/models/cube%20v2.gcode')
        self.assertEqual(m['name'], 'cube v2.gcode')
        self.assertEqual(m['kind'], 'gcode')
        self.assertEqual(m['from'], 'example.com')
        self.assertEqual(m['gcode']['est_s'], 3723)
        hot = gcode(extra='M104 S400').encode()
        def fetch_hot(url, dst, cap):
            with open(dst, 'wb') as out:
                out.write(hot)
            yield len(hot)
        f.fetch = fetch_hot
        with self.assertRaises(kp.PrinterError):
            f.upload('https://example.com/hot.gcode')
        self.assertEqual(len(f.list()), 1)

    def test_a_slow_download_answers_downloading(self):
        go = threading.Event()
        def fetch(url, dst, cap):
            go.wait(5)
            with open(dst, 'w') as out:
                out.write(gcode())
            yield 10
        f = kp.Files(os.path.join(self.root, 'f4'), fetch=fetch, resolve=lambda host: True)
        r = f.upload('https://example.com/big.gcode', wait=0.2)
        self.assertEqual(r['state'], 'downloading')
        self.assertEqual(f.list()[0]['state'], 'downloading')
        go.set()
        self.assertTrue(wait(lambda: f.list() and 'gcode' in f.list()[0]))

    def test_slice(self):
        model = os.path.join(self.root, 'm.stl')
        with open(model, 'wb') as out:
            out.write(b'solid x\nendsolid x\n')
        sm = self.files.save(self.files.new_id(), model, 'cube.stl', 'stl', 'test')
        seen = {}
        def run(cmd, **k):
            seen['cmd'] = cmd
            with open(cmd[cmd.index('--load') + 1]) as f:
                seen['ini'] = f.read()
            with open(cmd[cmd.index('-o') + 1], 'w') as f:
                f.write(gcode())
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        kp.SLICER = sys.executable  # something executable stands in for prusa-slicer
        g = self.files.slice(sm['id'], layer_height=0.16, infill=15, supports=True, material='petg', run=run)
        self.assertEqual(g['kind'], 'gcode')
        self.assertIn('0.16 mm, 15%, PETG, supports', g['name'])
        self.assertIn('layer_height = 0.16', seen['ini'])
        self.assertIn('fill_density = 15%', seen['ini'])
        self.assertIn('support_material = 1', seen['ini'])
        self.assertIn('temperature = 235', seen['ini'])
        self.assertIn('bed_shape = 0x0,220x0,220x220,0x220', seen['ini'])
        for bad in ({'layer_height': 0.5}, {'infill': 150}, {'material': 'abs'}):
            with self.assertRaises(kp.PrinterError):
                self.files.slice(sm['id'], run=run, **bad)
        with self.assertRaises(kp.PrinterError):
            self.files.slice(g['id'], run=run)  # G-code isn't sliced
        def fails(cmd, **k):
            return type('R', (), {'returncode': 1, 'stdout': '', 'stderr': 'Objects could not fit on the bed'})()
        with self.assertRaises(kp.PrinterError) as e:
            self.files.slice(sm['id'], run=fails)
        self.assertIn('fit on the bed', str(e.exception))

    def test_no_slicer(self):
        model = os.path.join(self.root, 'm.stl')
        open(model, 'wb').close()
        sm = self.files.save(self.files.new_id(), model, 'cube.stl', 'stl', 'test')
        kp.SLICER = '/nonexistent/prusa-slicer'
        with self.assertRaises(kp.PrinterError) as e:
            self.files.slice(sm['id'])
        self.assertEqual(e.exception.code, 'unavailable')

    def test_delete(self):
        m = self.add(gcode())
        self.files.delete(m['id'])
        self.assertEqual(self.files.list(), [])
        with self.assertRaises(kp.PrinterError):
            self.files.get('../../etc/passwd')


class TestPrinting(Base):
    def test_print_needs_a_person_to_confirm(self):
        self.start()
        m = self.add(gcode())
        for c in (None, False, 'yes', 1):
            with self.assertRaises(kp.PrinterError) as e:
                self.p.run('print', {'file': m['id'], 'confirm_bed_clear': c})
            self.assertEqual(e.exception.code, 'confirm')
        self.assertFalse(any(g.startswith('N') for g in self.m.got))

    def test_a_whole_print(self):
        self.start()
        m = self.add(gcode())
        r = self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True, 'note': 'Robin asked for a test cube'})
        self.assertEqual(r['lines'], m['gcode']['lines'])
        self.assertTrue(wait(lambda: self.p.host is None and self.buf.last_closed()))
        with open(self.files._p(m['id'], 'run')) as f:
            want = f.read().splitlines()
        sent_file = [c for c in self.m.numbered if c != 'M400']
        self.assertEqual(sent_file, want)  # every line, in order, once
        s = self.outcome()
        self.assertEqual(s['outcome'], 'finished')
        self.assertEqual(s['by'], 'Robin asked for a test cube')
        names = [e['name'] for e in s['events']]
        self.assertEqual(names[0], 'started')
        self.assertIn('first_layer', names)
        self.assertEqual(names[-1], 'finished')
        self.assertEqual([n[1] for n in self.notices], ['finished'])
        self.assertEqual(self.p.state, 'idle')
        card = self.p.screen_status()  # the screen's status view: finished, for a while
        self.assertEqual((card['phase'], card['state'], card['pct'], card['job']), ('finished', 'Finished', 100, s['id']))
        # Everything that wasn't the file's own line was a control or status command.
        for g in self.m.got:
            if not g.startswith('N'):
                try:
                    kp.command(g)
                except kp.PrinterError:
                    self.assertTrue(g == 'M110 N0' or kp.control(g), g)

    def test_resends(self):
        self.start()
        self.m.resend_once = {3, 7, 8}
        m = self.add(gcode())
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: self.p.host is None))
        with open(self.files._p(m['id'], 'run')) as f:
            want = f.read().splitlines()
        self.assertEqual([c for c in self.m.numbered if c != 'M400'], want)
        self.assertEqual(self.outcome()['outcome'], 'finished')

    def test_a_second_print_is_refused(self):
        self.start()
        self.m.delay = 0.05
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        with self.assertRaises(kp.PrinterError) as e:
            self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertEqual(e.exception.code, 'busy')
        with self.assertRaises(kp.PrinterError):
            self.p.run('preheat', {'nozzle': 200})
        with self.assertRaises(kp.PrinterError):
            self.p.run('cooldown', {})
        with self.assertRaises(kp.PrinterError):
            self.p.run('files', {'delete': m['id']})
        self.p.run('cancel', {})

    def test_pause_and_resume(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 30))
        r = self.p.run('pause', {})
        self.assertEqual(r['state'], 'paused')
        at = dict(self.m.pos)
        line = self.p.host['line']
        time.sleep(0.3)
        self.assertEqual(self.p.host['line'], line)  # nothing more of the file goes out
        self.assertEqual((self.m.pos['X'], self.m.pos['Y']), (0.0, 200.0))  # parked
        self.assertEqual(self.p.status()['now']['state'], 'paused')
        r = self.p.run('resume', {})
        self.assertEqual(r['state'], 'printing')
        self.assertTrue(wait(lambda: self.p.host is None))
        s = self.outcome()
        self.assertEqual(s['outcome'], 'finished')
        names = [e['name'] for e in s['events']]
        self.assertLess(names.index('paused'), names.index('resumed'))
        # It went back to where it stopped before going on.
        k = self.m.numbered.index('M114')
        last = next(c for c in reversed(self.m.numbered[:k]) if c.startswith('G1 X'))
        x, y = re.search(r'X([\d.]+) Y([\d.]+)', last).groups()
        i = self.m.numbered.index('G1 E5 F2400')
        self.assertIn(f'G1 X{float(x):g} Y{float(y):g} F6000', self.m.numbered[i - 4:i])
        with self.assertRaises(kp.PrinterError):
            self.p.run('resume', {})

    def test_cancel(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.p.run('cancel', {})
        self.assertTrue(wait(lambda: self.p.host is None))
        tail = self.m.numbered[-12:]
        for c in ('M104 S0', 'M140 S0', 'M107', 'M84'):
            self.assertIn(c, tail)
        self.assertEqual(self.outcome()['outcome'], 'cancelled')
        self.assertEqual(self.notices, [])  # the AI asked for it: no Inbox notice
        self.assertEqual(self.p.state, 'idle')

    def test_cancel_while_paused(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.p.run('pause', {})
        self.p.run('cancel', {})
        self.assertTrue(wait(lambda: self.p.host is None))
        self.assertEqual(self.outcome()['outcome'], 'cancelled')
        self.assertIn('M104 S0', self.m.numbered[-12:])

    def test_a_stall_fails_the_print_and_cools(self):
        self.start(stall=0.6)
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.m.silent = True
        self.assertTrue(wait(lambda: self.p.host is None, 15))
        s = self.outcome()
        self.assertEqual(s['outcome'], 'failed')
        self.assertIn('stopped answering', next(e for e in s['events'] if e['name'] == 'failed')['data']['why'])
        self.assertEqual([n[1] for n in self.notices], ['failed'])
        self.assertEqual(self.p.screen_status()['phase'], 'failed')
        self.assertTrue(self.p.cool_on_connect)  # the printer didn't take the heaters-off: again when it's back
        self.assertIn('M104 S0', self.m.got[-6:])

    def test_lost_printer_mid_print(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.m.unplug()
        self.assertTrue(wait(lambda: self.p.host is None, 10))
        self.assertEqual(self.outcome()['outcome'], 'failed')
        self.assertTrue(self.p.cool_on_connect)
        old = self.m
        self.m = Marlin()
        self.addCleanup(self.m.unplug)
        self.p.find = lambda: self.m.path
        self.assertTrue(wait(lambda: 'M104 S0' in self.m.got, 15))  # heaters off as soon as it's back
        self.assertFalse(self.p.cool_on_connect)

    def test_status_while_printing(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        s = self.p.run('status', {})
        self.assertEqual(s['now']['printing']['file'], m['id'])
        self.assertEqual(s['now']['printing']['from'], 'pi')
        self.assertGreater(s['now']['printing']['pct'], 0)
        self.assertEqual(s['job']['kind'], 'print')
        card = self.p.screen_status()
        self.assertEqual(card['phase'], 'running')
        self.assertEqual(card['job'], s['job']['id'])
        self.assertEqual([x['label'] for x in card['lines']], ['Nozzle', 'Bed', 'Elapsed'])
        import device_module as dm
        self.assertEqual(dm.clean_status(card)['phase'], 'running')  # what the SDK passes on
        self.p.run('cancel', {})
        self.assertTrue(wait(lambda: self.p.host is None))
        self.assertEqual(self.p.screen_status()['state'], 'Cancelled')


class TestFixes(Base):
    """0.12.1: the ETA leaves out the heat-up, the firmware's messages are kept, cancel answers at once, the purge line."""

    def test_eta_waits_for_the_heat_up(self):
        self.start()
        self.m.heat_hold = threading.Event()
        self.m.delay = 0.01
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: 'M109 S210' in self.m.numbered))
        time.sleep(0.5)
        s = self.p.run('status', {})
        self.assertEqual(s['now']['state'], 'heating')
        self.assertIsNone(s['job']['eta_s'])
        self.assertEqual(s['job']['phase'], 'heating')
        self.assertNotIn('eta_at', s['job'])
        self.m.heat_hold.set()
        self.assertTrue(wait(lambda: (self.p.host or {}).get('clock')))
        h = self.p.host
        # The clock started at the first move that pushes filament, after the wait came back.
        with open(self.files._p(m['id'], 'run')) as f:
            run = f.read().splitlines()
        first_e = next(i for i, c in enumerate(run) if c.startswith('G1') and ' E' in c)
        self.assertEqual(h['clock']['line'], first_e + 1)
        self.assertGreaterEqual(h['clock']['t'] - h['started'], 0.5)
        s = self.p.run('status', {})
        self.assertEqual(s['now']['state'], 'printing')
        self.assertEqual(s['job']['phase'], 'printing')
        self.assertIsInstance(s['job']['eta_s'], int)
        self.assertGreaterEqual(s['job']['heat_s'], 0)
        # Early on it's the slicer's estimate for what's left, not the 5.7 h a heat-up-included rate gave.
        self.assertLessEqual(s['job']['eta_s'], 3723)
        self.assertTrue(wait(lambda: self.p.host is None, 15))
        names = [e['name'] for e in self.outcome()['events']]
        self.assertLess(names.index('heated'), names.index('finished'))

    def test_eta_from_the_rate_after_heating(self):
        self.start()
        h = {'cancel': False, 'clock': {'t': time.monotonic() - 60, 'line': 100}, 'line': 400, 'lines': 1000, 'est_s': 99999}
        eta, phase = self.p.eta(h)
        self.assertEqual(phase, 'printing')
        self.assertAlmostEqual(eta, 120, delta=2)  # 300 lines a minute, 600 to go
        self.assertEqual(self.p.eta(dict(h, clock=None)), (None, 'heating'))
        self.assertEqual(self.p.eta(dict(h, cancel=True)), (None, 'cancelling'))

    def test_a_file_with_no_waits_starts_the_clock_when_hot(self):
        self.start()
        self.p.nozzle, self.p.bed = {'c': 100.0, 'target': 210.0}, {'c': 60.0, 'target': 60.0}
        h = {'waits': 0}
        self.assertFalse(self.p._heated(h))
        self.p.nozzle['c'] = 207.0
        self.assertTrue(self.p._heated(h))
        mode = {'e_abs': True, 'e': 0.0}
        self.assertFalse(kp.Printer._extrudes(mode, 'G1 X10 Y10 F3000'))
        self.assertTrue(kp.Printer._extrudes(mode, 'G1 X10 Y20 E2'))
        self.assertFalse(kp.Printer._extrudes(mode, 'G1 E1'))          # a retract
        self.assertFalse(kp.Printer._extrudes(mode, 'G92 E0'))
        self.assertTrue(kp.Printer._extrudes(mode, 'G1 X1 E0.5'))
        self.assertTrue(kp.Printer._extrudes({'e_abs': False, 'e': 0.0}, 'G1 X1 E0.1'))
        self.assertFalse(kp.Printer._extrudes({'e_abs': False, 'e': 0.0}, 'G1 E-2'))

    def test_printer_messages_are_kept(self):
        self.start()
        self.m.say('echo:Unknown command: "G29"', 'ok', 'T:200.00 /210.00 B:60.00 /60.00 @:0 B@:0', 'Error:Printer halted. kill() called!',
                   '//action:pause', 'Resend: 12', 'echo:SD printing byte 10/100', 'Not SD printing')
        for _ in range(4):
            self.m.say('echo:busy: processing')
        self.assertTrue(wait(lambda: any('busy' in x['text'] for x in self.p.messages) and
                             next(x for x in self.p.messages if 'busy' in x['text']).get('n') == 4))
        texts = [x['text'] for x in self.p.status()['now']['printer_messages']]
        self.assertEqual(texts, ['echo:Unknown command: "G29"', 'Error:Printer halted. kill() called!', '//action:pause', 'Resend: 12',
                                 'echo:busy: processing'])
        for x in self.p.messages:
            self.assertRegex(x['at'], r'^\d{4}-\d\d-\d\dT')

    def test_printer_messages_are_rate_limited_and_capped(self):
        self.start()
        self.m.say(*[f'echo:message {i}' for i in range(40)])
        self.assertTrue(wait(lambda: self.p.msg_dropped >= 30))
        self.assertEqual(len(self.p.messages), kp.MSG_RATE)
        self.p.msg_times = []  # the window has passed
        self.m.say(*[f'echo:later {i}' for i in range(15)])
        self.assertTrue(wait(lambda: any('not kept' in x['text'] for x in self.p.messages)))
        self.assertLessEqual(len(self.p.messages), kp.MESSAGES)
        self.assertEqual(self.p.messages[-1]['text'], 'echo:later 9')

    def test_status_has_printer_messages_when_idle(self):
        self.start()
        s = self.p.run('status', {})
        self.assertEqual(s['now']['state'], 'idle')
        self.assertEqual(s['now']['printer_messages'], [])

    def test_cancel_answers_at_once(self):
        self.start()
        self.m.delay = 0.02
        m = self.add(gcode(layers=6))
        self.p.run('print', {'file': m['id'], 'confirm_bed_clear': True})
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.m.delay = 0.4  # the park takes seconds now
        t = time.time()
        r = self.p.run('cancel', {})
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual(r['state'], 'cancelling')
        self.assertEqual(self.p.status()['now']['state'], 'cancelling')
        self.assertIsNone(self.p.status()['job']['eta_s'])
        self.assertTrue(wait(lambda: self.p.host is None, 20))
        self.assertEqual(self.p.status()['now']['state'], 'idle')
        self.assertEqual(self.outcome()['outcome'], 'cancelled')
        self.assertEqual([e['name'] for e in self.outcome()['events']][-1], 'cancelled')
        for c in ('M104 S0', 'M140 S0', 'M107', 'M84'):
            self.assertIn(c, self.m.numbered[-12:])

    def test_purge_line_like_elegoos(self):
        start = re.search(r'start_gcode = (.*)', kp.NEPTUNE_INI).group(1).split('\\n')
        # Hot before the purge: the waits come before G92 E0 and the purge, so PrusaSlicer adds no heat lines of its own.
        self.assertEqual(start[:6], ['M140 S[first_layer_bed_temperature]', 'M104 S[first_layer_temperature]', 'G28',
                                     'M190 S[first_layer_bed_temperature]', 'M109 S[first_layer_temperature]', 'G92 E0'])
        purge = [l for l in start if ' E' in l and l.startswith('G1')]
        self.assertEqual(len(purge), 2)
        for l in purge:
            self.assertEqual((kp.param(l, 'X') // 1, kp.param(l, 'Z')), (10, 0.28))
        self.assertEqual(sorted(kp.param(l, 'Y') for l in purge), [20, 200])  # up and back
        self.assertEqual(start[-2:], ['G92 E0', 'G1 Z2 F3000'])
        p = os.path.join(self.root, 'start.gcode')
        with open(p, 'w') as f:
            f.write('\n'.join(start).replace('[first_layer_bed_temperature]', '60').replace('[first_layer_temperature]', '210') + '\n')
        kp.prepare(p, p + '.run')  # within this printer's checks


class TestHeat(Base):
    def test_preheat_caps_and_cooldown(self):
        self.start()
        for bad in ({'nozzle': 300}, {'bed': 120}, {'nozzle': -1}, {}, {'nozzle': True}):
            with self.assertRaises(kp.PrinterError, msg=bad):
                self.p.run('preheat', bad)
        r = self.p.run('preheat', {'nozzle': 200, 'bed': 60})
        self.assertEqual((r['nozzle_target'], r['bed_target']), (200, 60))
        self.assertIn('M104 S200', self.m.got)
        self.assertIn('M140 S60', self.m.got)
        self.p.run('cooldown', {})
        self.assertEqual(self.m.got[-3:], ['M104 S0', 'M140 S0', 'M107'])

    def test_heaters_off_when_nothing_prints(self):
        self.start(idle_heat=0.5)
        self.p.run('preheat', {'nozzle': 180})
        self.m.say(' ' + self.m.temps())  # the printer reports its new target
        self.assertTrue(wait(lambda: self.p.nozzle['target'] == 180))
        n = len(self.m.got)
        self.assertTrue(wait(lambda: 'M104 S0' in self.m.got[n:] and 'M140 S0' in self.m.got[n:], 5))
        self.assertIn('heaters_off', [r['name'] for r in self.buf.idle if r['k'] == 'e'])

    def test_control_lines_are_checked(self):
        for ok in ('M104 S200', 'M140 S60', 'G1 X0 Y200 F6000', 'G1 Z10 F600', 'M84', 'G91', 'M107'):
            kp.control(ok)
        for bad in ('M104 S300', 'G28', 'M500', 'G1 X1 ; hi', 'M303', 'G29', 'M140 S150'):
            with self.assertRaises(kp.PrinterError, msg=bad):
                kp.control(bad)


class TestTools(unittest.TestCase):
    def test_declared_tools_fit_the_server(self):
        names = [t['name'] for t in kp.TOOLS]
        self.assertEqual(names, ['printer.status', 'printer.files', 'printer.upload', 'printer.slice', 'printer.print',
                                 'printer.pause', 'printer.resume', 'printer.cancel', 'printer.preheat', 'printer.cooldown'])
        for t in kp.TOOLS:
            self.assertRegex(t['name'], r'^[a-z][a-z0-9_]{0,29}\.[a-z][a-z0-9_]{0,39}$')
            self.assertLessEqual(len(t['about']), 500, t['name'])
            self.assertTrue(5 <= t['ttl'] <= 120)
            for n, a in (t.get('args') or {}).items():
                self.assertRegex(n, r'^[a-z][a-z0-9_]{0,39}$')
                self.assertIn(a['type'], ('string', 'number', 'boolean', 'object', 'file'))
                self.assertTrue(a['description'].strip())
        pr = next(t for t in kp.TOOLS if t['name'] == 'printer.print')
        self.assertTrue(pr['args']['confirm_bed_clear']['required'])



class TestReadsLikeThePrinter(Base):
    """0.14.1: a line is read the way Marlin reads it, so a check can't be walked around by how the line is written."""

    def test_spellings_marlin_takes_are_checked_too(self):
        for extra, code in (('M104S300', 'too_hot'), ('M0104 S300', 'too_hot'), ('M104 S 300', 'too_hot'), ('m109s300', 'too_hot'),
                            ('M104 T0 S261', 'too_hot'), ('M140S120', 'too_hot'), ('M190 R 110', 'too_hot'),
                            ('G1X400', 'out_of_bounds'), ('G01 X400', 'out_of_bounds'), ('G1 X 400', 'out_of_bounds'), ('G0Z300', 'out_of_bounds'),
                            ('M500S', 'bad_file'), ('M0500', 'bad_file'), ('M 500', 'bad_file'), ('M00997', 'bad_file')):
            with self.assertRaises(kp.PrinterError, msg=extra) as e:
                self.add(gcode(extra=extra))
            self.assertEqual(e.exception.code, code, extra)
        self.assertEqual(self.files.list(), [])

    def test_only_known_commands(self):
        # Settings and pins, the origin, units, waits for a person, and anything nobody listed.
        for extra in ('M42 P4 S255', 'M211 S0', 'M302 S0', 'M301 P20', 'M304 P10', 'G92 Z0', 'G92 X0 Y0', 'G20', 'M0', 'M1', 'M600', 'M25',
                      'M149 F', 'T1', 'M999', 'M7777', 'G5 X1', 'M106 S300', 'G4 S900', 'G4 P700000', 'G1 X10 X20', 'G1 X', 'M104 S-5', '(a comment)', 'G1 X1 ; ok\nM28 x.g'):
            with self.assertRaises(kp.PrinterError, msg=extra) as e:
                self.add(gcode(extra=extra))
            self.assertEqual(e.exception.code, 'bad_file', extra)
        self.assertEqual(self.files.list(), [])

    def test_what_slicers_write_is_taken_and_written_out_plainly(self):
        m = self.add(gcode(extra='g1x60y60\nG1 X61 Y61E9.1\nM0106 S127.5\nM117 Layer 3 of 4\nG4 P500\nM73 P50 R9\nM204 S1500\nM900 K0.05\nG2 X70 Y60 I5 J0 E9.4\nG28 X Y\nG92 E0\nT0\nM84 X Y E'))
        with open(self.files._p(m['id'], 'run')) as f:
            run = f.read().splitlines()
        for line in ('G1 X60 Y60', 'G1 X61 Y61 E9.1', 'M106 S127.5', 'M117 Layer 3 of 4', 'G4 P500', 'M73 P50 R9', 'M204 S1500', 'M900 K0.05',
                     'G2 X70 Y60 I5 J0 E9.4', 'G28 X Y', 'T0', 'M84 X Y E'):
            self.assertIn(line, run)
        self.assertEqual(m['gcode']['bounds']['x'], [50, 70])

    def test_a_number_stops_at_the_next_letter(self):
        self.assertEqual(kp.check_line('G1 X1E5', {'abs': True})[0], 'G1 X1 E5')  # not 100000: Marlin has no exponents
        self.assertEqual(kp.parse('M0104S200T0')[0], 'M104')
        self.assertEqual(kp.param('M104S200', 'S'), 200)
        self.assertEqual(kp.code_of('G01 X1'), 'G1')

    def test_a_file_kept_from_before_is_checked_again_as_it_prints(self):
        m = self.add(gcode(layers=1, per=3))
        with open(self.files._p(m['id'], 'run'), 'a') as f:
            f.write('M104S300\n')  # as an old check would have let through
        self.start()
        self.p.print_file(m['id'], confirm=True)
        self.assertTrue(wait(lambda: self.p.host is None, 20))
        self.assertEqual(self.outcome()['outcome'], 'failed')
        self.assertFalse(any('S300' in c for c in self.m.numbered))
        self.assertEqual(self.m.tn, 0)  # and the heaters were turned off


class TestLostPrint(Base):
    """0.14.1: a print cut off by the helper stopping (an update, a crash, a power cut)."""

    def marker(self):
        return os.path.join(self.root, 'printing')

    def test_the_marker_is_there_while_it_prints_and_gone_after(self):
        m = self.add(gcode(layers=2, per=10))
        self.start()
        self.p.marker = self.marker()
        self.p.print_file(m['id'], confirm=True)
        self.assertTrue(os.path.exists(self.marker()))
        self.assertTrue(wait(lambda: self.p.host is None, 30))
        self.assertEqual(self.outcome()['outcome'], 'finished')
        self.assertFalse(os.path.exists(self.marker()))

    def test_cancel_clears_it_too(self):
        m = self.add(gcode(layers=6))
        self.start()
        self.m.delay = 0.02
        self.p.marker = self.marker()
        self.p.print_file(m['id'], confirm=True)
        self.assertTrue(wait(lambda: (self.p.host or {}).get('line', 0) > 20))
        self.assertTrue(os.path.exists(self.marker()))
        self.p.cancel()
        self.assertTrue(wait(lambda: self.p.host is None, 20))
        self.assertFalse(os.path.exists(self.marker()))

    def test_a_helper_that_starts_again_mid_print_turns_the_heaters_off_and_says_it_failed(self):
        # What the stopped helper left: its marker, an open job in the buffer, and a printer still hot.
        import json
        with open(self.marker(), 'w') as f:
            json.dump({'file': 'f0123456789ab', 'name': 'cube.gcode', 'started': '2026-12-18T10:12:05.000Z'}, f)
        buf = kb.Buffer(os.path.join(self.root, 'buffer'), 'printer', sample_every=0, fields=['nozzle.c', 'bed.c'], progress='pct')
        job = buf.open_job('print', meta={'file': 'f0123456789ab', 'name': 'cube.gcode', 'lines': 5055, 'source': 'pi'})
        buf.event('started', {'file': 'cube.gcode'})
        self.m = Marlin()
        self.m.tn, self.m.tb = 210.0, 60.0
        self.buf = kb.Buffer(os.path.join(self.root, 'buffer'), 'printer', sample_every=0, fields=['nozzle.c', 'bed.c'], progress='pct')
        self.assertEqual(self.buf.current()['id'], job)  # picked up again, still open
        self.p = kp.Printer(find=lambda: self.m.path, poll=0.5, autoreport=0, buffer=self.buf, files=self.files, on_notice=lambda *a: self.notices.append(a))
        self.p.marker = self.marker()
        self.p.start()
        self.addCleanup(self.stop)
        self.assertTrue(wait(lambda: self.p.state == 'idle' and self.p.nozzle['c'] is not None))
        self.assertTrue(wait(lambda: not os.path.exists(self.marker())))
        self.assertEqual((self.m.tn, self.m.tb), (0, 0))
        out = self.outcome()
        self.assertEqual((out['id'], out['outcome']), (job, 'failed'))
        self.assertIn('helper restarted', [e for e in out['events'] if e['name'] == 'failed'][0]['data']['why'])
        self.assertEqual([(n[0], n[1]) for n in self.notices], [(job, 'failed')])
        self.assertIsNone(self.buf.current())

    def test_no_marker_no_cooling(self):
        self.m = Marlin()
        self.m.tn = 200.0  # someone heating it by hand at the printer
        self.buf = kb.Buffer(os.path.join(self.root, 'buffer'), 'printer', sample_every=0)
        self.p = kp.Printer(find=lambda: self.m.path, poll=0.5, autoreport=0, buffer=self.buf, files=self.files)
        self.p.marker = self.marker()
        self.p.start()
        self.addCleanup(self.stop)
        self.assertTrue(wait(lambda: self.p.state == 'idle' and self.p.nozzle['c'] is not None))
        time.sleep(0.5)
        self.assertEqual(self.m.tn, 200.0)

    def test_two_asks_at_once_start_one_print(self):
        m = self.add(gcode(layers=2, per=10))
        self.start()
        got = []

        def ask():
            try:
                got.append(self.p.print_file(m['id'], confirm=True))
            except kp.PrinterError as e:
                got.append(e.code)
        ts = [threading.Thread(target=ask) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(str(g) if isinstance(g, str) else 'started' for g in got), ['busy'] * 5 + ['started'])
        self.assertTrue(wait(lambda: self.p.host is None, 30))
        self.assertEqual(self.outcome()['outcome'], 'finished')

if __name__ == '__main__':
    unittest.main()
