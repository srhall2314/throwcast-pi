"""Tests for device_buffer (the Pi's job buffer), the printer's jobs on it, and the printer's Inbox notices. A fake
clock throughout. Run: python3 -m unittest discover -s modules/printer/test"""
import json, os, re, shutil, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..'), os.path.join(HERE, '..', '..', '..', 'pi')]
import device_buffer as kb, printer as kp, main as pm
kp.log = lambda *a: None


def printer_notice(outcome, s):
    title, body, urgency = pm.notice(outcome, s)
    return {'title': title, 'body': body, 'urgency': urgency}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t
    def __call__(self):
        return self.t
    def tick(self, s):
        self.t += s


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.clock = Clock()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def buf(self, progress='sd.pct', **k):
        return kb.Buffer(self.root, 'printer', fields=['nozzle.c', 'bed.c'], progress=progress, clock=self.clock, **k)


class TestBuffer(Base):
    def test_job_lifecycle_and_summary(self):
        b = self.buf()
        jid = b.open_job('print', by='claude', meta={'file': 'cube.gco'})
        b.event('started')
        for i in range(11):  # 10 minutes, a sample a minute, 0..50 %
            if i:
                self.clock.tick(60)
            b.sample({'nozzle': {'c': 200 + i}, 'bed': {'c': 60}, 'sd': {'pct': i * 5}})
        b.sample({'nozzle': {'c': 999}}, force=False)  # too soon after the last: not kept
        self.clock.tick(1)
        s = b.summary(b.current())
        self.assertEqual(s['id'], jid)
        self.assertEqual(s['by'], 'claude')
        self.assertEqual(s['pct'], 50)
        self.assertEqual(s['ranges']['nozzle.c'], {'min': 200, 'max': 210})
        self.assertEqual(s['ranges']['bed.c'], {'min': 60, 'max': 60})
        # 50 % in 600 s from 0 %: 50 % more is about 600 s (from the last sample; it's now 61 s later).
        self.assertAlmostEqual(s['eta_s'], 600, delta=5)
        self.assertEqual([e['name'] for e in s['events']], ['started'])
        b.close_job('finished')
        self.assertIsNone(b.current())
        self.assertEqual(b.summary(b.last_closed())['outcome'], 'finished')
        self.assertNotIn('eta_s', b.summary(b.last_closed()))

    def test_samples_are_rate_limited_in_and_out_of_jobs(self):
        b = self.buf(sample_every=60, idle_every=600)
        self.assertTrue(b.sample({'x': 1}))
        self.clock.tick(300)
        self.assertFalse(b.sample({'x': 2}))  # idle: one per 10 min
        self.clock.tick(301)
        self.assertTrue(b.sample({'x': 3}))
        b.open_job('print')
        self.assertTrue(b.sample({'x': 4}))
        self.clock.tick(30)
        self.assertFalse(b.sample({'x': 5}))
        self.assertTrue(b.sample({'x': 6}, force=True))

    def test_survives_a_restart_with_the_job_still_open(self):
        b = self.buf()
        jid = b.open_job('print')
        b.event('started')
        b.sample({'sd': {'pct': 10}})
        cur = b.cursor()
        b2 = self.buf()
        self.assertEqual(b2.current()['id'], jid)
        self.assertEqual(b2.cursor(), cur)
        b2.event('paused')
        self.assertEqual([e['name'] for e in b2.summary(b2.current())['events']], ['started', 'paused'])
        b2.close_job('stopped')
        self.assertIsNone(self.buf().current())

    def test_a_line_cut_off_by_power_loss_is_skipped(self):
        b = self.buf()
        jid = b.open_job('print')
        b.event('started')
        with open(os.path.join(self.root, 'printer', f'job-{jid}.jsonl'), 'a') as f:
            f.write('{"n": 99, "k": "e", "t": 1')
        b2 = self.buf()
        self.assertEqual(len(b2.current()['rows']), 1)

    def test_rows_of_the_wrong_shape_are_skipped(self):
        # Review C11: valid JSON that isn't a row the buffer can read is skipped; the buffer still loads.
        b = self.buf()
        jid = b.open_job('print')
        b.event('started')
        with open(os.path.join(self.root, 'printer', f'job-{jid}.jsonl'), 'a') as f:
            f.write('[1, 2]\n"text"\n{"n": 5, "k": "s", "t": "x", "d": {}}\n{"n": 6, "k": "e", "t": 2}\n{"k": "s", "t": 3, "d": 7}\n')
        b2 = self.buf()
        self.assertEqual(len(b2.current()['rows']), 1)

    def test_since_cursor_and_time(self):
        b = self.buf(sample_every=0)
        b.open_job('print')
        b.event('started')
        b.sample({'sd': {'pct': 1}})
        c1 = b.cursor()
        self.clock.tick(60)
        b.sample({'sd': {'pct': 2}})
        b.event('paused')
        r = b.since(c1)
        self.assertEqual([s['sd']['pct'] for s in r['samples']], [2])
        self.assertEqual([e['name'] for e in r['events']], ['paused'])
        self.assertEqual(r['cursor'], b.cursor())
        self.assertEqual(b.since(r['cursor']), {'samples': [], 'events': [], 'cursor': r['cursor'], 'thinned': False})
        t = kb.iso(self.clock() - 30)
        self.assertEqual([s['sd']['pct'] for s in b.since(t)['samples']], [2])
        with self.assertRaises(ValueError):
            b.since('yesterday')

    def test_since_is_capped_and_thinned(self):
        b = self.buf(sample_every=0)
        b.open_job('print')
        for i in range(1000):
            b.sample({'nozzle': {'c': 200.5, 'target': 210}, 'bed': {'c': 60.1, 'target': 60}, 'sd': {'pct': i / 10}})
            self.clock.tick(60)
        r = b.since('0')
        self.assertTrue(r['thinned'])
        self.assertLess(len(json.dumps(r)), 12_000)
        self.assertEqual(r['samples'][0]['sd']['pct'], 0)
        self.assertEqual(r['samples'][-1]['sd']['pct'], 99.9)  # the whole stretch, thinner

    def test_job_cap_thins_samples_keeps_events(self):
        b = self.buf(sample_every=0, job_bytes=5_000)
        b.open_job('print')
        b.event('started')
        for i in range(400):
            b.sample({'i': i})
        b.event('finished')
        j = b.current()
        self.assertLess(j['bytes'], 10_000)
        self.assertEqual([r['name'] for r in j['rows'] if r['k'] == 'e'], ['started', 'finished'])
        self.assertEqual(len(self.buf().current()['rows']), len(j['rows']))  # the file matches

    def test_oldest_closed_jobs_are_pruned(self):
        b = self.buf(sample_every=0, total_bytes=3_000)
        ids = []
        for n in range(6):
            ids.append(b.open_job('print'))
            for i in range(10):
                b.sample({'n': n, 'i': i})
            b.close_job('finished')
            self.clock.tick(3600)
        self.assertNotIn(ids[0], b.jobs)
        self.assertIn(ids[-1], b.jobs)
        on_disk = {re.match(r'job-(.*)\.jsonl', f).group(1) for f in os.listdir(os.path.join(self.root, 'printer')) if f.startswith('job-')}
        self.assertEqual(on_disk, set(b.jobs))

    def test_idle_history_is_capped(self):
        b = self.buf(idle_every=0, idle_bytes=2_000)
        for i in range(500):
            b.sample({'i': i})
        self.assertLess(os.path.getsize(os.path.join(self.root, 'printer', 'idle.jsonl')), 4_000)
        self.assertEqual(b.idle[-1]['d'], {'i': 499})


class TestPrinterJobs(Base):
    def printer(self, notices=None):
        b = self.buf(sample_every=60, progress='pct')
        p = kp.Printer(find=lambda: None, buffer=b, on_notice=(lambda *a: notices.append(a)) if notices is not None else None)
        p.state, p.firmware, p.found = 'idle', 'Robin_nano_v2.1.6.b', True
        p.nozzle, p.bed = {'c': 20.0, 'target': 0.0}, {'c': 19.0, 'target': 0.0}
        return p, b

    def run_print(self, p, upto=100, step=10):
        for pct in range(0, upto + 1, step):
            p.progress(pct * 100, 10_000)
            p.nozzle = {'c': 205.0 + pct / 10, 'target': 210.0}
            p.tick()
            self.clock.tick(60)

    def test_a_print_that_finishes(self):
        notices = []
        p, b = self.printer(notices)
        p.tick()
        self.assertIsNone(p.status()['job'])
        self.run_print(p)
        p.line('Done printing file')
        p.progress(None, None)
        p.tick()
        s = p.status()
        self.assertIsNone(s['job'])
        last = s['last_job']
        self.assertEqual(last['outcome'], 'finished')
        self.assertEqual([e['name'] for e in last['events']], ['started', 'progress', 'progress', 'progress', 'finished'])
        self.assertEqual([e['data']['pct'] for e in last['events'] if e['name'] == 'progress'], [25, 50, 75])
        self.assertEqual(last['ranges']['nozzle.c']['max'], 215.0)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][1], 'finished')

    def test_a_print_cancelled_on_the_printer_is_stopped(self):
        notices = []
        p, b = self.printer(notices)
        self.run_print(p, upto=40)
        p.progress(None, None)
        p.tick()
        self.assertEqual(p.status()['last_job']['outcome'], 'stopped')
        self.assertEqual([n[1] for n in notices], ['stopped'])
        self.assertEqual(printer_notice('stopped', notices[0][2])['title'], 'Print stopped')

    def test_an_error_fails_the_print(self):
        notices = []
        p, b = self.printer(notices)
        self.run_print(p, upto=30)
        p.line('Error:Thermal Runaway, system stopped! Heater_ID: 0')
        p.line('Error:Printer halted. kill() called!')
        p.tick()
        last = p.status()['last_job']
        self.assertEqual(last['outcome'], 'failed')
        self.assertEqual(notices[0][1], 'failed')
        n = printer_notice('failed', notices[0][2])
        self.assertEqual(n['title'], 'Print failed')
        self.assertEqual(n['urgency'], 'now')
        self.assertIn('Printer halted', n['body'])

    def test_unplugged_mid_print_keeps_the_job(self):
        p, b = self.printer()
        self.run_print(p, upto=30)
        p.set_offline(None)
        p.tick()
        self.assertIsNotNone(b.current())
        p.found, p.state = True, 'idle'
        p.progress(5000, 10_000)  # back, still printing from the SD card
        p.tick()
        names = [e['name'] for e in p.status()['job']['events']]
        self.assertEqual(names[names.index('offline'):][:2], ['offline', 'online'])
        self.assertEqual(names.count('started'), 1)

    def test_it_ended_while_unseen(self):
        p, b = self.printer()
        self.run_print(p, upto=30)
        p.set_offline(None)
        p.tick()
        p.found, p.state = True, 'idle'  # back, not printing, at 30 %
        p.tick()
        self.assertEqual(p.status()['last_job']['outcome'], 'unknown')

    def test_heating_is_not_a_pause(self):
        p, b = self.printer()
        p.nozzle = {'c': 120.0, 'target': 210.0}
        p.progress(10, 10_000)
        p.sd_moved_at -= 120
        p.progress(10, 10_000)
        self.assertEqual(p.state, 'printing')
        p.nozzle = {'c': 210.0, 'target': 210.0}
        p.progress(10, 10_000)
        self.assertEqual(p.state, 'paused')

    def test_status_since_and_bad_since(self):
        p, b = self.printer()
        p.tick()
        c = p.status()['cursor']
        self.run_print(p, upto=20)
        r = p.run('status', {'since': c})
        self.assertEqual(r['history']['events'][0]['name'], 'started')
        self.assertTrue(r['history']['samples'])
        self.assertEqual(r['cursor'], r['history']['cursor'])
        self.assertLess(len(json.dumps(r)), 16_384)  # Kyle's cap on a device's answer
        with self.assertRaises(kp.PrinterError):
            p.run('status', {'since': 'last week'})
        with self.assertRaises(kp.PrinterError):
            p.run('status', {'since': 5})

    def test_restart_mid_print_continues_the_job(self):
        p, b = self.printer()
        self.run_print(p, upto=30)
        jid = b.current()['id']
        p2 = kp.Printer(find=lambda: None, buffer=self.buf(progress='pct'))
        p2.state, p2.found = 'offline', False
        p2.tick()
        p2.state = 'printing'
        p2.progress(4000, 10_000)
        p2.tick()
        self.assertEqual(p2.status()['job']['id'], jid)


class TestNoticeText(unittest.TestCase):
    def test_notice_text(self):
        s = {'elapsed_s': 3 * 3600 + 12 * 60, 'ranges': {'nozzle.c': {'min': 20, 'max': 215.2}}, 'events': []}
        n = printer_notice('finished', s)
        self.assertEqual(n['body'], 'The 3D printer finished after 3 h 12 min. Nozzle up to 215.2 °C.')
        self.assertLessEqual(len(n['title']), 120)


class TestToolDeclaration(unittest.TestCase):
    def test_since_arg_fits_the_server(self):
        t = kp.TOOLS[0]
        self.assertEqual(set(t['args']), {'since'})
        a = t['args']['since']
        self.assertEqual(a['type'], 'string')
        self.assertTrue(a['description'].strip())
        self.assertLessEqual(len(t['about']), 500)


if __name__ == '__main__':
    unittest.main()
