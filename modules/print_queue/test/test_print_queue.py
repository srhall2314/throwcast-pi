"""Tests for the print queue: a made-up printer that speaks IPP on this computer, the queue, the pages and the tools as
an AI calls them. Nothing is printed. The tests that make real pages need Ghostscript and Pillow, and are skipped
without them. Run: python3 -m unittest discover -s modules/print_queue/test"""
import http.server, io, json, os, re, shutil, socket, struct, subprocess, sys, tempfile, threading, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE = os.path.join(HERE, '..')
sys.path[:0] = [MODULE, os.path.join(HERE, '..', '..', '..', 'pi')]
import device_module as dm, ipp, jobs as J, main as M, mdns

dm.log = lambda *a: None
try:
    import PIL
    REAL = bool(shutil.which('gs')) and os.path.exists('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
except ImportError:
    REAL = False
ARG = re.compile(r'^[A-Za-z0-9_.,:=%+@/-]{1,200}$')   # as pi/kyle-pi-root.py
UUID = '6d4ff0ce-6b11-11d8-8020-f80d60e49885'
A = ipp.attr


class Fake:
    """A printer like the Canon MF731C: PDF, 300 dpi pages, both sides. Knobs say what goes wrong."""
    def __init__(self):
        self.jobs, self.calls, self.lose, self.refuse, self.busy, self.reasons, self.finish = {}, [], None, 0, 0, ['none'], True
        self.modes = ['auto', 'color', 'monochrome']
        self.formats, self.model, self.uuid = ['image/urf', 'image/pwg-raster', 'image/jpeg', 'application/pdf'], 'CNMF731C/733C', UUID
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                d = self.rfile.read(int(self.headers['Content-Length']))
                out = fake.answer(d)
                if out is None:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.port = self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def answer(self, d):
        op = struct.unpack('>H', d[2:4])[0]
        _, groups = ipp.parse(d)
        o, j = ipp.merged(groups, 1), ipp.merged(groups, 2)
        self.calls.append(op)
        head = lambda st: b'\x02\x00' + struct.pack('>HI', st, 1) + b'\x01' + A(ipp.CHARSET, 'attributes-charset', 'utf-8')
        if op == ipp.GET_PRINTER:
            assert len(o['requested-attributes']) > 10
            return head(0) + b'\x04' + A(ipp.TEXT, 'printer-make-and-model', self.model) + A(ipp.URI, 'printer-uuid', 'urn:uuid:' + self.uuid) \
                + A(ipp.ENUM, 'printer-state', 3) + A(ipp.KEYWORD, 'printer-state-reasons', *self.reasons) + A(ipp.MIME, 'document-format-supported', *self.formats) \
                + b'\x33\0\x10copies-supported\0\x08' + struct.pack('>2i', 1, 99) + b'\x33\0\x16pdf-k-octets-supported\0\x08' + struct.pack('>2i', 0, 31250) \
                + b'\x32\0\x27pwg-raster-document-resolution-supported\0\x09'.replace(b'\x27', bytes([40])) + struct.pack('>2ib', 300, 300, 3) \
                + A(ipp.KEYWORD, 'pwg-raster-document-sheet-back', 'normal') + A(ipp.KEYWORD, 'urf-supported', 'DM1', 'RS300', 'SRGB24', 'W8-16') \
                + A(ipp.KEYWORD, 'sides-supported', *J.SIDES.values()) + A(ipp.KEYWORD, 'print-color-mode-supported', *self.modes) \
                + A(ipp.KEYWORD, 'media-ready', 'na_letter_8.5x11in') + A(ipp.NAME, 'marker-names', 'Black', 'Cyan') + A(ipp.INTEGER, 'marker-levels', 33, 40) + b'\x03'
        if op == ipp.PRINT_JOB:
            if self.busy:
                self.busy -= 1
                return head(0x0507) + b'\x03'
            if self.refuse:
                return head(self.refuse) + b'\x03'
            if self.lose == 'before':
                return None
            n = len(self.jobs) + 1
            # The document is what follows the end tag of the attributes.
            i = d.index(b'\x03', d.index(b'sides')) + 1
            self.jobs[n] = {'name': o['job-name'][0], 'mime': o['document-format'][0], 'o': j, 'body': d[i:], 'state': 9 if self.finish else 5}
            if self.lose == 'after':
                return None
            return head(0) + b'\x02' + A(ipp.INTEGER, 'job-id', n) + A(ipp.ENUM, 'job-state', 3) + b'\x03'
        if op == ipp.GET_JOB:
            job = self.jobs.get(o['job-id'][0])
            return head(0) + b'\x02' + A(ipp.ENUM, 'job-state', job['state']) + b'\x03' if job else head(0x0406) + b'\x03'
        if op == ipp.GET_JOBS:
            done = o['which-jobs'] == ['completed']
            return head(0) + b''.join(b'\x02' + A(ipp.INTEGER, 'job-id', n) + A(ipp.NAME, 'job-name', x['name'])
                                     for n, x in self.jobs.items() if (x['state'] >= 7) == done) + b'\x03'
        if op == ipp.CANCEL_JOB:
            self.jobs[o['job-id'][0]]['state'] = 7
            return head(0) + b'\x03'
        return head(0x0501) + b'\x03'


def local_sandbox(job, args, files):
    """The Pi's sandbox jobs, run here in a folder of their own, with the root service's own rules on arguments."""
    spec = dm.read_manifest_sandbox[job]
    for x in args:
        assert ARG.match(x) and '..' not in x, x
        assert '/' not in x.split('=', 1)[-1] or x.split('=', 1)[-1].startswith('/work/'), x
    assert len(files) <= dm.MAX_FDS
    d = tempfile.mkdtemp()
    try:
        for fd, name, mode in files:
            assert re.match(r'^[a-z0-9][a-z0-9_.-]{0,39}$', name), name
            if mode == 'r':
                with open(os.path.join(d, name), 'wb') as f, os.fdopen(os.dup(fd), 'rb') as src:
                    src.seek(0)
                    shutil.copyfileobj(src, f)
        r = subprocess.run([spec['exec'] if job == 'gs' else sys.executable] + [x.replace('/work/', d + '/') for x in args], capture_output=True, text=True)
        if r.returncode == 0:
            for fd, name, mode in files:
                if mode == 'w':
                    with open(os.path.join(d, name), 'rb') as f:
                        os.write(fd, f.read())
        return {'rc': r.returncode, 'tail': ((r.stderr or r.stdout).strip().splitlines()[-1:] or [''])[0][:200]}
    finally:
        shutil.rmtree(d)


def pretend_sandbox(pages=1):
    """A sandbox that makes a PDF of so many pages without making any."""
    def run(job, args, files):
        run.args.append((job, args))
        os.write(files[-1][0], b'%%PDF-1.4\n<< /Type /Pages /Kids [\n1 0 R\n]\n/Count %d\n>>' % run.pages)
        return {'rc': 0, 'tail': ''}
    run.args, run.pages = [], pages
    return run


class Clock:
    t = 1_800_000_000.0
    def __call__(self): return self.t


class Base(unittest.TestCase):
    pages = 1

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.fake = Fake()
        self.addCleanup(self.fake.close)
        self.clock, self.naps = Clock(), 0
        self.sandbox = pretend_sandbox(self.pages)
        self.home, ipp.home_address = ipp.home_address, lambda v: str(v)   # the made-up printer is on this computer
        self.addCleanup(setattr, ipp, 'home_address', self.home)
        M.ANSWER_IN, self.was = 0.3, M.ANSWER_IN
        self.addCleanup(setattr, M, 'ANSWER_IN', self.was)
        self.start()

    def on_sleep(self): pass

    def start(self):
        def nap(s):
            self.clock.t += s
            self.naps += 1
            self.on_sleep()
            if self.naps > 20000:
                raise SystemExit('it never ends')
        self.m = dm.Module(folder=os.path.normpath(MODULE), state=self.dir, socket_path=os.path.join(self.dir, 's'))
        self.q = M.PrintQueue(self.m, search=self.search, sandbox=self.sandbox, now=self.clock, sleep=nap)

    def search(self, wait, on_heard=None):
        return [{'name': 'Canon MF731C/733C', 'address': '127.0.0.1', 'port': self.fake.port, 'path': '/ipp/print', 'tls': False,
                 'model': 'Canon MF731C/733C', 'uuid': UUID},
                {'name': 'Other', 'address': '127.0.0.1', 'port': 1, 'path': '/ipp/print', 'tls': False, 'model': 'Brother X', 'uuid': 'b'}]

    def call(self, action, **a):
        r = self.m.handle({'op': 'run', 'action': action, 'args': a}, [], 'root')
        return r['value'] if r['ok'] else r

    def choose(self):
        found = self.call('find')['printers']
        self.call('use', printer=found[0]['id'])

    def file(self, data, name='a.pdf'):
        p = os.path.join(self.dir, 'sent')
        with open(p, 'wb') as f:
            f.write(data)
        fd = os.open(p, os.O_RDONLY)
        try:
            r = self.m.handle({'op': 'run', 'action': 'print', 'args': {**self.more, 'file': {'id': 'x', 'name': name, 'type': '', 'bytes': len(data),
                               'sha256': str(hash(data)), 'fd': 0}}}, [fd], 'root')
        finally:
            os.close(fd)
        return r['value'] if r['ok'] else r
    more = {}

    def work(self):
        while self.q.queue.step():
            pass


class Speaking(Base):
    def test_only_home_addresses(self):
        self.assertEqual(self.home('192.168.1.20'), '192.168.1.20')
        for bad in ('8.8.8.8', '127.0.0.1', 'printer.example.com', '0.0.0.0', '::1', ''):
            with self.assertRaises(ipp.PrinterError):
                self.home(bad)

    def test_an_answer_with_an_attribute_without_a_name_and_a_broken_one(self):
        d = b'\x02\0\0\0\0\0\0\1\4' + A(ipp.KEYWORD, 'sides-supported', 'one-sided') + b'\x33\0\0\0\x08' + bytes(8) \
            + b'\x34\0\x05media\0\0' + b'\x4a\0\0\0\x01x' + b'\x21\0\0\0\x04\0\0\0\1' + b'\x37\0\0\0\0' + A(ipp.INTEGER, 'n', -3) + b'\3'
        self.assertEqual(ipp.parse(d)[1][0][1], {'sides-supported': ['one-sided', (0, 0)], 'n': [-3]})
        for i in range(9, len(d) - 1):
            with self.assertRaises(ipp.PrinterError):
                ipp.parse(d[:i])

    def test_a_printer_that_is_off(self):
        s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        with self.assertRaises(ipp.PrinterError) as e:
            ipp.Printer('127.0.0.1', port).about()
        self.assertEqual(e.exception.code, 'offline')


class Finding(Base):
    def packet(self, flags=0x8400, with_a=True):
        n = lambda s: b''.join(bytes([len(p)]) + p.encode() for p in s) + b'\0'
        inst = ('Den Canon', '_ipp', '_tcp', 'local')
        rr = lambda name, t, v: n(name) + struct.pack('>HHIH', t, 1, 120, len(v)) + v
        txt = b''.join(bytes([len(x)]) + x for x in (b'ty=Canon MF731C/733C', b'rp=ipp/print', b'UUID=' + UUID.upper().encode()))
        rrs = [rr(('_ipp', '_tcp', 'local'), 12, n(inst)), rr(inst, 33, struct.pack('>3H', 0, 0, 631) + n(('canon', 'local'))), rr(inst, 16, txt)]
        if with_a:
            rrs.append(rr(('Canon', 'local'), 1, socket.inet_aton('192.168.1.32')))
        return struct.pack('>6H', 0, flags, 0, len(rrs), 0, 0) + b''.join(rrs)

    def test_where_it_is_with_and_without_its_address_record(self):
        for with_a, ip in ((True, '192.168.1.32'), (False, '192.168.1.99')):
            h = mdns.Heard()
            h.add(self.packet(with_a=with_a), '192.168.1.99')
            self.assertEqual(h.printers(), [{'name': 'Den Canon', 'address': ip, 'port': 631, 'path': '/ipp/print', 'tls': False,
                                             'model': 'Canon MF731C/733C', 'uuid': UUID}])
            self.assertEqual(h.missing(), [])

    def test_questions_cut_packets_and_loops_do_no_harm(self):
        self.assertEqual(mdns.records(self.packet(flags=0)), [])
        p = self.packet()
        for i in range(len(p)):
            mdns.records(p[:i])
        with self.assertRaises(ValueError):
            mdns.read_name(b'\xc0\x00', 0)

    def test_asks_again_for_what_is_missing(self):
        h = mdns.Heard()
        h.add(self.packet()[:75], '192.168.1.99')
        self.assertTrue(all(t in (mdns.SRV, mdns.TXT) for _, t in h.missing()))

    def test_a_search_that_misses_it_keeps_what_was_heard(self):
        self.call('find')
        real, self.q.search = self.q.search, lambda wait, on_heard=None: []
        self.clock.t += 30
        self.assertEqual(len(self.call('find')['printers']), 2)
        self.clock.t += 700
        self.assertEqual(self.call('find')['printers'], [])

    def test_it_asks_both_ways_and_reports_as_it_hears(self):
        packet, sent, heard = self.packet(), [], []

        class Net:
            n = 0
            def settimeout(self, s): pass
            def sendto(self, data, to): sent.append(data[-2:])
            def recvfrom(self, n):
                Net.n += 1
                if Net.n < 13:
                    mdns.time.sleep(0.1)
                    raise socket.timeout()
                return packet, ('192.168.1.32', 5353)
            def close(self): pass
        self.assertEqual(len(mdns.search(1.4, Net, heard.append)), 1)
        self.assertEqual((sent, len(heard)), ([b'\x80\x01', b'\x00\x01'], 1))

    def test_only_supported_printers_can_be_used(self):
        found = self.call('find')
        self.assertEqual([(p['name'], p['supported']) for p in found['printers']], [('Canon MF731C/733C', True), ('Other', False)])
        self.fake.model = 'Brother X'
        self.assertEqual(self.call('use', printer=found['printers'][1]['id'])['code'], 'offline')
        r = self.call('use', printer=found['printers'][0]['id'])
        self.assertEqual(r['printer']['state'], 'idle')
        self.assertEqual(r['printer']['ink'][0], {'name': 'Black', 'percent': 33})
        self.assertEqual(self.call('use', printer='nope')['code'], 'unknown')

    def test_an_unsupported_one_is_refused(self):
        self.fake.model = 'Brother X'
        self.search = lambda wait, on_heard=None: [{'name': 'B', 'address': '127.0.0.1', 'port': self.fake.port, 'path': '/ipp/print', 'tls': False, 'model': 'Brother X', 'uuid': 'b'}]
        self.start()
        self.assertEqual(self.call('use', printer=self.call('find')['printers'][0]['id'])['code'], 'unsupported')

    def test_a_new_address_is_found_by_its_uuid(self):
        self.choose()
        self.q.choose({**self.q.chosen, 'port': 1})
        self.call('print', text='Milk')
        self.work()
        self.assertEqual(self.q.chosen['port'], self.fake.port)
        self.work()
        self.assertEqual(len(self.fake.jobs), 1)

    def test_not_a_different_printer_at_the_new_address(self):
        self.choose()
        self.q.choose({**self.q.chosen, 'port': 1})
        self.fake.uuid = 'somebody-else'
        self.q.look_again()
        self.assertEqual(self.q.chosen['port'], 1)


class Printing(Base):
    def test_text_goes_out_and_is_forgotten(self):
        self.choose()
        j = self.call('print', text='Milk\nEggs', copies=2, two_sided='long_edge', color=False)
        self.work()
        got = self.fake.jobs[1]
        self.assertEqual((got['mime'], got['body'][:5]), ('application/pdf', b'%PDF-'))
        self.assertEqual(got['o'], {'copies': [2], 'media': ['na_letter_8.5x11in'], 'sides': ['two-sided-long-edge'], 'print-color-mode': ['monochrome']})
        self.assertEqual(self.call('status', job=j['job'])['state'], 'done')
        self.assertEqual(os.listdir(os.path.join(self.dir, 'pages')), [])
        with open(os.path.join(self.dir, 'jobs.json')) as f:
            self.assertNotIn('Eggs', f.read())
        self.assertEqual(self.m.outbox.list(), [])

    def test_a_file_is_known_by_its_bytes(self):
        self.choose()
        self.assertEqual(self.file(b'PK\x03\x04 a word file', 'x.pdf')['code'], 'bad_file')
        self.assertEqual(self.file(b'%PDF-1.7 ...', 'report.docx')['title'], 'report.docx')
        self.assertEqual(self.q.queue.jobs[0]['kind'], 'pdf')

    def test_twice_only_on_purpose(self):
        self.choose()
        self.call('print', text='Milk')
        self.assertEqual(self.call('print', text='Milk')['code'], 'twice')
        self.assertNotIn('code', self.call('print', text='Milk', again=True))
        self.clock.t += J.TWICE + 1
        self.assertNotIn('code', self.call('print', text='Milk'))

    def test_bad_arguments(self):
        self.choose()
        for a in ({}, {'text': 'a', 'job': 'b'}, {'text': 'a', 'copies': 0}, {'text': 'a', 'copies': 1.5}, {'text': 'a', 'copies': True},
                  {'text': 'a', 'pages': '1;rm'}, {'text': 'a', 'size': 'a3'}, {'text': 'a', 'two_sided': 'yes'}, {'text': '  '}, {'file': 'x'}):
            self.assertEqual(self.call('print', **a)['code'], 'bad_args', a)
        self.assertEqual(self.q.queue.jobs, [])

    def test_out_of_paper_tells_the_owner_once_then_finishes(self):
        self.choose()
        self.fake.finish, self.fake.reasons = False, ['media-empty-error', 'media-needed-error']
        self.call('print', text='Milk')
        def later():
            if self.naps == 60:
                self.fake.reasons, self.fake.jobs[1]['state'] = ['none'], 9
        self.on_sleep = later
        self.work()
        self.assertEqual([n['notice']['title'] for n in self.m.outbox.list()], ['The printer needs you: It\'s out of paper.'])
        self.assertEqual(self.q.queue.jobs[0]['state'], 'done')

    def test_low_toner_is_no_problem(self):
        self.assertIsNone(J.problem({'printer-state-reasons': ['toner-low-warning', 'marker-supply-low-report'], 'printer-state': [3]}))
        self.assertEqual(J.problem({'printer-state-reasons': ['media-jam'], 'printer-state': [5]}), 'Paper is jammed.')

    def test_a_busy_printer_gets_it_later(self):
        self.choose()
        self.fake.busy = 1
        self.call('print', text='Milk')
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], len(self.fake.jobs)), ('waiting', 0))
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], len(self.fake.jobs)), ('done', 1))

    def test_a_refused_job_does_not_stop_the_next(self):
        self.choose()
        self.fake.refuse = 0x040A
        self.call('print', text='Milk')
        self.q.queue.step(), self.q.queue.step()
        self.fake.refuse = 0
        self.call('print', text='Eggs')
        self.work()
        self.assertEqual([j['state'] for j in self.q.queue.jobs], ['failed', 'done'])
        self.assertEqual(len(self.m.outbox.list()), 1)

    def test_pictures_of_pages_for_a_printer_without_pdf(self):
        self.choose()
        self.fake.formats = ['image/urf']
        self.call('print', text='Milk', two_sided='short_edge')
        self.work()
        self.assertEqual(self.fake.jobs[1]['mime'], 'image/urf')
        args = self.sandbox.args[-1][1]
        self.assertTrue({'-sDEVICE=appleraster', '-r300', '-dTumble=true', '-dcupsColorSpace=19'} <= set(args), args)


class Lost(Base):
    """A job that broke off is found again or called uncertain; it's never sent twice."""
    def prints(self):
        return self.fake.calls.count(ipp.PRINT_JOB)

    def test_it_arrived_after_all(self):
        self.choose()
        self.fake.lose = 'after'
        self.call('print', text='Milk')
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], self.prints()), ('done', 1))

    def test_nobody_knows(self):
        self.choose()
        self.fake.lose = 'before'
        self.call('print', text='Milk')
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], self.prints()), ('uncertain', 1))
        self.assertEqual(len(self.m.outbox.list()), 1)

    def test_a_restart_while_sending(self):
        self.choose()
        self.call('print', text='Milk')
        self.q.queue.step()
        self.q.queue._to(self.q.queue.jobs[0], 'sending')
        self.start()
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], self.prints()), ('uncertain', 0))

    def test_a_restart_with_a_job_waiting(self):
        self.choose()
        self.call('print', text='Milk')
        self.q.queue.step()
        self.start()
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], self.prints()), ('done', 1))

    def test_off_for_an_hour(self):
        self.choose()
        self.q.choose({**self.q.chosen, 'port': 1, 'uuid': ''})
        self.call('print', text='Milk')
        self.work()
        self.assertEqual(self.q.queue.jobs[0]['state'], 'waiting')
        self.clock.t += J.WAIT_MAX + 1
        self.work()
        self.assertEqual(self.q.queue.jobs[0]['state'], 'failed')
        self.assertIn('isn\'t answering', self.m.outbox.list()[0]['notice']['body'])


class Cancelling(Base):
    def test_before_and_at_the_printer(self):
        self.choose()
        a = self.call('print', text='Milk')['job']
        self.assertEqual(self.call('cancel', job=a)['state'], 'cancelled')
        self.fake.finish = False
        b = self.call('print', text='Eggs')['job']
        self.on_sleep = lambda: self.naps == 5 and self.call('cancel', job=b)
        self.work()
        self.assertEqual((self.fake.jobs[1]['state'], self.q.queue.jobs[1]['state'], len(self.fake.jobs)), (7, 'cancelled', 1))
        self.assertEqual(self.call('cancel', job=b)['code'], 'bad_args')


class Limit(Base):
    pages = 11

    def test_copies_count_and_a_person_says_yes(self):
        self.choose()
        self.assertEqual(self.call('settings')['page_limit'], 20)
        self.call('print', text='Short')
        j = self.call('print', text='Long', copies=2)['job']
        self.work()
        self.assertEqual(len(self.fake.jobs), 1)
        s = self.call('status', job=j)
        self.assertEqual((s['state'], s['pages_in_all']), ('needs_ok', 22))
        self.assertEqual(self.call('print', job=j)['code'], 'bad_args')
        self.assertEqual(self.call('print', job=j, confirm_pages=11)['code'], 'bad_args')
        self.assertEqual(self.call('print', job=j, confirm_pages=22)['state'], 'waiting')
        self.work()
        self.assertEqual(self.fake.jobs[2]['o']['copies'], [2])

    def test_no_answer_is_no(self):
        self.choose()
        self.call('settings', page_limit=10)
        self.call('print', text='Long')
        self.work()
        self.clock.t += J.WAIT_MAX + 1
        self.work()
        self.assertEqual((self.q.queue.jobs[0]['state'], self.fake.jobs), ('cancelled', {}))

    def test_settings_are_checked_and_kept(self):
        for a in ({'page_limit': 1000}, {'page_limit': True}, {'paper': 'a3'}, {'color': 'no'}, {'printer': 'x'}):
            self.assertEqual(self.call('settings', **a)['code'], 'bad_args', a)
        self.call('settings', paper='a4', page_limit=50, two_sided=True)
        self.start()
        self.assertEqual(self.call('settings'), {'printer': 'None yet: ask your AI', 'paper': 'a4', 'color': True, 'two_sided': True, 'page_limit': 50})


@unittest.skipUnless(REAL, 'needs Ghostscript, Pillow and DejaVu')
class RealPages(Base):
    """The pages themselves, made by the programs the Pi uses."""
    def setUp(self):
        dm.read_manifest_sandbox = dm.read_manifest(os.path.normpath(MODULE))['sandbox']
        super().setUp()
        self.sandbox = local_sandbox
        self.start()
        self.choose()

    def look(self, n=1):
        """What the printer got, as pictures: [(width, height in points, picture)]."""
        from PIL import Image
        p = os.path.join(self.dir, 'got.pdf')
        with open(p, 'wb') as f:
            f.write(self.fake.jobs[n]['body'])
        out = subprocess.run(['gs', '-q', '-dSAFER', '-dBATCH', '-dNOPAUSE', '-sDEVICE=ppmraw', '-r72', f'-sOutputFile={p}.%d.ppm', p], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = []
        while os.path.exists(f'{p}.{len(got) + 1}.ppm'):
            got.append(Image.open(f'{p}.{len(got) + 1}.ppm').convert('RGB'))
        return got

    def picture(self, mode, size, color, fmt, **k):
        from PIL import Image
        b = io.BytesIO()
        Image.new(mode, size, color).save(b, fmt, **k)
        return b.getvalue()

    def pdf(self, pages, size=(612, 792)):
        from PIL import Image
        b = io.BytesIO()
        ims = [Image.new('RGB', size, (0, 0, 255)) for _ in range(pages)]
        ims[0].save(b, 'PDF', save_all=True, append_images=ims[1:])
        return b.getvalue()

    def test_text_wraps_and_breaks_into_pages(self):
        self.call('print', text='☐ Milk, crème fraîche\n' + 'word ' * 200 + '\n' + '\n'.join(f'line {i}' for i in range(60)))
        self.work()
        got = self.look()
        self.assertEqual((len(got), got[0].size), (2, (612, 792)))
        self.assertLess(got[0].convert('L').getextrema()[0], 128)
        self.assertEqual(got[0].crop((570, 0, 612, 792)).convert('L').getextrema(), (255, 255))   # nothing past the margin

    def test_text_it_has_no_letters_for(self):
        j = self.call('print', text='Party 🎉')['job']
        self.work()
        s = self.call('status', job=j)
        self.assertEqual(s['state'], 'failed')
        self.assertIn('🎉', s['why'])

    def test_a_see_through_png_is_on_white_and_a_wide_photo_turns(self):
        self.file(self.picture('RGBA', (400, 300), (255, 0, 0, 0), 'PNG'), 'a.png')
        self.file(self.picture('RGB', (1200, 600), (200, 0, 0), 'JPEG'), 'b.jpg')
        self.work()
        self.assertEqual(self.look(1)[0].convert('L').getextrema(), (255, 255))
        im = self.look(2)[0]
        self.assertEqual(im.size, (612, 792))
        box = im.convert('L').point(lambda v: 255 if v < 128 else 0).getbbox()
        self.assertGreater(box[3] - box[1], 1.8 * (box[2] - box[0]))   # its long side runs down the page
        self.assertGreater(box[3] - box[1], 720)                        # and fills it

    def test_only_these_pages_on_this_paper(self):
        self.more = {'pages': '2-3', 'size': 'legal'}
        j = self.file(self.pdf(5))
        self.work()
        self.assertEqual(self.call('status', job=j['job'])['pages'], 2)
        self.assertEqual([im.size for im in self.look()], [(612, 1008)] * 2)
        self.more = {'pages': '9', 'again': True}
        j = self.file(self.pdf(5))
        self.work()
        self.assertEqual(self.call('status', job=j['job'])['state'], 'failed')

    def test_many_pages_are_counted(self):
        j = self.file(self.pdf(45, (100, 130)))
        self.work()
        self.assertEqual(self.call('status', job=j['job'])['pages'], 45)

    def test_black_and_white_and_broken(self):
        gray = lambda n: all(r == g == b for _, (r, g, b) in self.look(n)[0].getcolors(99999))
        self.more = {'color': False}
        self.file(self.picture('RGB', (1200, 600), (200, 0, 0), 'JPEG'), 'b.jpg')
        self.file(self.pdf(1))                 # a PDF: the printer is told to
        self.work()
        self.assertTrue(gray(1))
        self.assertEqual([(j['mime'], j['o']['print-color-mode']) for j in self.fake.jobs.values()], [('application/pdf', ['monochrome'])] * 2)
        self.fake.modes = ['color']            # one that can't gets gray pictures of the pages
        self.more = {'color': False, 'again': True}
        self.file(self.pdf(1))
        self.work()
        body = self.fake.jobs[3]['body']
        self.assertEqual((self.fake.jobs[3]['mime'], struct.unpack('>I', body[4 + 400:4 + 404])[0]), ('image/pwg-raster', 18))
        j = self.file(b'%PDF-1.7\nnothing here')
        self.work()
        self.assertEqual(self.call('status', job=j['job'])['state'], 'failed')

    def test_the_test_page_and_pictures_of_pages(self):
        for formats, magic in ((['image/urf'], b'UNIRAST\0\0\0\0\x01'), (['image/pwg-raster'], b'RaS2PwgRaster'), (['application/pdf'], b'%PDF-1.4')):
            self.fake.formats = formats
            self.clock.t += 1000
            self.call('test_page')
            self.work()
            self.assertEqual(self.fake.jobs[len(self.fake.jobs)]['body'][:len(magic)], magic)
        self.look(3)[0].save(os.environ.get('TEST_PAGE_OUT') or os.path.join(self.dir, 'x.png'))


if __name__ == '__main__':
    unittest.main()
