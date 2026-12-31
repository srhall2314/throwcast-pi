"""Tests for device modules on the Pi (0.17): the manifest check and the module side (device_module), the helper's
loader (module_host), and how the helper declares, routes and posts for them. Run: python3 -m unittest discover -s pi/test"""
import base64, hashlib
import getpass, importlib.machinery, importlib.util, json, os, re, shutil, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
sys.path.insert(0, os.path.join(HERE, '..'))
import device_module as dm, module_host as mh

loader = importlib.machinery.SourceFileLoader('helper_modules', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_modules', loader))
loader.exec_module(h)
h.log = lambda *a: None
dm.log = lambda *a: None


def write(root, folder, **over):
    d = os.path.join(root, folder)
    os.makedirs(d, exist_ok=True)
    m = {'contract': 1, 'name': folder, 'version': '1.2.0', 'run': ['python3', 'main.py'], 'detect': {'usb': ['1a86:7523']}, **over}
    with open(os.path.join(d, 'module.json'), 'w') as f:
        json.dump(m, f)
    return d


class Manifest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_a_good_one(self):
        m = dm.read_manifest(write(self.root, 'sunrise', detect='always', needs={'groups': ['spi', 'gpio'], 'network': 'none'}))
        self.assertEqual((m['name'], m['version'], m['detect']), ('sunrise', '1.2.0', 'always'))
        self.assertEqual(m['needs'], {'groups': ['gpio', 'spi'], 'network': 'none'})
        self.assertEqual(m['sandbox'], {})

    def test_what_is_refused(self):
        bad = [{'contract': 2}, {'version': '1.0'}, {'run': 'python3 main.py'}, {'run': []}, {'detect': {'usb': ['xyz']}},
               {'detect': 'sometimes'}, {'needs': {'groups': ['root']}}, {'needs': {'network': 'all'}},
               {'packages': ['rm -rf']}, {'sandbox': {'slice': {'exec': 'prusa'}}},
               {'sandbox': {'slice': {'exec': '/usr/bin/x', 'memory_mb': 99999}}},
               {'screen': 'stop'}, {'screen': ['No such!']}, {'about': 'x' * 201}, {'instructions': 'x' * 2001}, {'about': 5}, {'instructions': ['a']}]
        for b in bad:
            with self.assertRaises(dm.ManifestError, msg=repr(b)):
                dm.read_manifest(write(self.root, 'thing', **b))
        with self.assertRaises(dm.ManifestError):
            dm.read_manifest(write(self.root, 'thing', name='other'))  # the folder is its name
        with self.assertRaises(dm.ManifestError):
            dm.read_manifest(write(self.root, 'mic'))  # the Pi's own
        with self.assertRaises(dm.ManifestError):
            dm.read_manifest(os.path.join(self.root, 'none'))

    def test_the_printer_module_reads(self):
        m = dm.read_manifest(os.path.join(HERE, '..', '..', 'modules', 'printer'))
        self.assertEqual(m['name'], 'printer')
        self.assertIn('slice', m['sandbox'])
        self.assertTrue(m['about'] and m['instructions'])

    def test_about_and_instructions(self):
        m = dm.read_manifest(write(self.root, 'thing', about='  One\nline  ', instructions='  First.\n\nSecond.  '))
        self.assertEqual((m['about'], m['instructions']), ('One line', 'First.\n\nSecond.'))
        m = dm.read_manifest(write(self.root, 'other'))
        self.assertEqual((m['about'], m['instructions']), ('', ''))

    def test_our_modules_say_nothing_of_where_things_are(self):
        # Facts about the module only: where the Pi, a camera or the hardware sits or points differs on every Pi.
        root = os.path.join(HERE, '..', '..', 'modules')
        names = [n for n in sorted(os.listdir(root)) if os.path.isfile(os.path.join(root, n, 'module.json'))]
        self.assertIn('printer', names)
        for name in names:
            m = dm.read_manifest(os.path.join(root, name))
            words = (m['about'] + ' ' + m['instructions']).lower()
            for phrase in ('in front of', 'the room', 'facing', 'points at', 'on the desk', 'bedroom', 'kitchen'):
                self.assertNotIn(phrase, words, f'{name}: "{phrase}"')


class ModuleSide(unittest.TestCase):
    def module(self):
        d = write(tempfile.mkdtemp(), 'thing', detect='always')
        m = dm.Module(folder=d, state=tempfile.mkdtemp())

        @m.tool('status', 'What it does.', ttl=10)
        def status(a):
            return {'state': 'idle', 'a': a}

        @m.tool('fail', 'Fails.')
        def fail(a):
            raise dm.ToolError('busy', 'It is busy.')
        m.stream({'name': 'thing', 'kind': 'telemetry', 'about': 'Its readings'})
        return m

    def test_ops(self):
        m = self.module()
        hello = m.handle({'op': 'hello'}, [], 'kyle-helper')['value']
        self.assertEqual([t['name'] for t in hello['tools']], ['thing.status', 'thing.fail'])
        self.assertEqual(hello['version'], '1.2.0')
        self.assertEqual((hello['title'], hello['about'], hello['instructions']), ('thing', '', ''))
        self.assertEqual(m.handle({'op': 'run', 'action': 'status', 'args': {'x': 1}}, [], 'kyle-helper'), {'ok': True, 'value': {'state': 'idle', 'a': {'x': 1}}})
        self.assertEqual(m.handle({'op': 'run', 'action': 'fail'}, [], 'kyle-helper'), {'ok': False, 'code': 'busy', 'error': 'It is busy.'})
        self.assertEqual(m.handle({'op': 'run', 'action': 'nope'}, [], 'kyle-helper')['code'], 'unknown')
        st = m.handle({'op': 'state'}, [], 'kyle-helper')['value']
        self.assertEqual((st['busy'], st['reading']), (False, None))

    def test_unavailable_declares_nothing_and_changes_rev(self):
        m = self.module()
        up = {'v': True}
        m.available = lambda: up['v']
        rev = m.handle({'op': 'state'}, [], 'kyle-helper')['value']['rev']
        up['v'] = False
        self.assertNotEqual(m.handle({'op': 'state'}, [], 'kyle-helper')['value']['rev'], rev)
        self.assertEqual(m.handle({'op': 'hello'}, [], 'kyle-helper')['value']['tools'], [])

    def test_outbox_keeps_until_done(self):
        m = self.module()
        m.notice('j1.finished', 'finished', 'Done', 'It took 3 min.')
        m.notice('j1.finished', 'finished', 'Done', 'It took 3 min.')  # once
        items = m.handle({'op': 'outbox'}, [], 'kyle-helper')['value']
        self.assertEqual([i['id'] for i in items], ['j1.finished'])
        self.assertEqual(dm.Outbox(m.outbox.path).list()[0]['notice']['title'], 'Done')  # kept on disk
        m.handle({'op': 'outbox.done', 'ids': ['j1.finished']}, [], 'kyle-helper')
        self.assertEqual(m.handle({'op': 'outbox'}, [], 'kyle-helper')['value'], [])

    def test_rows_keep_their_newest_state_until_saved(self):
        m = self.module()
        self.assertNotIn('rows', m.handle({'op': 'hello'}, [], 'kyle-helper')['value'])
        m.keeps_rows('One per job.', [{'key': 'minutes', 'type': 'number'}])
        self.assertEqual(m.handle({'op': 'hello'}, [], 'kyle-helper')['value']['rows']['about'], 'One per job.')
        m.row('job1', 1766490000, {'minutes': 1})
        old = m.handle({'op': 'rows'}, [], 'kyle-helper')['value']
        self.assertEqual((old[0]['key'], old[0]['at'], old[0]['fields']), ('job1', '2025-12-23T11:40:00Z', {'minutes': 1}))
        m.row('job1', 1766490060, {'minutes': 2})
        m.handle({'op': 'rows.done', 'revs': {'job1': old[0]['rev']}}, [], 'kyle-helper')  # changed since: stays
        self.assertEqual([r['fields'] for r in dm.Rows(m.rows.path).list()], [{'minutes': 2}])  # kept on disk
        m.handle({'op': 'rows.done', 'revs': {'job1': m.rows.list()[0]['rev']}}, [], 'kyle-helper')
        self.assertEqual(m.handle({'op': 'rows'}, [], 'kyle-helper')['value'], [])
        with self.assertRaises(ValueError):
            m.row('no spaces', 0, {})
        for i in range(dm.Rows.KEEP + 2):
            m.rows.rows[f'k{i}'] = {'rev': 'r', 'at': 'x', 'fields': {}}
        m.row('new', 0, {})
        self.assertEqual((len(m.rows.rows), 'k0' in m.rows.rows, 'new' in m.rows.rows), (dm.Rows.KEEP, False, True))

    def test_tool_names_carry_the_module_name(self):
        m = self.module()
        with self.assertRaises(ValueError):
            m.add_tool({'name': 'other.x', 'about': 'x'}, lambda a: None)

    def test_too_big_an_answer(self):
        m = self.module()
        m.add_tool({'name': 'thing.big', 'about': 'x'}, lambda a: 'x' * 20000)
        self.assertEqual(m.handle({'op': 'run', 'action': 'big'}, [], 'kyle-helper')['code'], 'too_big')


class FakeModule:
    """What the helper sees of a module over its socket."""

    def __init__(self, name, tools=None, streams=None, reading=None):
        self.name, self.alive, self.busy, self.rev = name, True, False, '1.1'
        self.tools = tools if tools is not None else [{'name': f'{name}.status', 'about': 'Status.'}]
        self.streams = streams or []
        self.reading, self.outbox, self.ran, self.rows = reading, [], [], []


class Fakes:
    def __init__(self, root):
        self.mods, self.asked, self.ids = {}, [], {'1a86:7523'}
        self.root = root

    def call(self, path, msg, fds=(), timeout=0):
        name = os.path.basename(os.path.dirname(path))
        m = self.mods.get(name)
        if not m or not m.alive:
            raise dm.IPCError('unavailable', 'no socket')
        op = msg['op']
        if op == 'state':
            return {'ok': True, 'value': {'busy': m.busy, 'rev': m.rev, 'reading': m.reading}}
        if op == 'hello':
            return {'ok': True, 'value': {'contract': 1, 'name': name, 'version': '1.2.0', 'tools': m.tools, 'streams': m.streams, **({'rows': {'about': 'x', 'fields': []}} if m.rows else {})}}
        if op == 'run':
            m.ran.append(msg)
            return {'ok': False, 'code': 'idle', 'error': 'Nothing.'} if msg['action'] == 'cancel' else {'ok': True, 'value': {'ok': 1}}
        if op == 'outbox':
            return {'ok': True, 'value': m.outbox}
        if op == 'outbox.done':
            m.outbox = [i for i in m.outbox if i['id'] not in msg['ids']]
            return {'ok': True, 'value': None}
        if op == 'rows':
            return {'ok': True, 'value': m.rows}
        if op == 'rows.done':
            m.rows = [r for r in m.rows if msg['revs'].get(r['key']) != r['rev']]
            return {'ok': True, 'value': None}
        if op == 'stop':
            return {'ok': True, 'value': None}

    def ask(self, op, args):
        self.asked.append((op, args['name']))
        if op == 'modules.start' and args['name'] in self.mods:
            self.mods[args['name']].alive = True
        if op == 'modules.stop' and args['name'] in self.mods:
            self.mods[args['name']].alive = False
        return {'state': self.starts}


class Notes:
    def __init__(self):
        self.added = []

    def add(self, nid, event, notice):
        self.added.append((nid, event, notice))


class Loader(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        write(self.root, 'printer')
        self.f = Fakes(self.root)
        self.notes = Notes()
        self.host = mh.Host(self.f.ask, log=lambda *a: None, modules_dir=self.root, call=self.f.call, ids=lambda: self.f.ids, notices=self.notes)

    def said(self):
        return [{k: v for k, v in m.items() if k not in ('signed', 'tools', 'streams', 'settings', 'shares')} for m in self.host.entries()]

    def test_starts_on_detect_and_declares_its_tools(self):
        self.host.tick(now=1000)
        self.assertEqual(self.f.asked, [('modules.start', 'printer')])  # nothing answered: asked to start
        self.assertEqual(self.said(), [{'name': 'printer', 'version': '1.2.0', 'running': False}])
        self.f.mods['printer'] = FakeModule('printer', streams=[{'name': 'printer', 'kind': 'telemetry', 'about': 'x'}])
        self.assertTrue(self.host.tick(now=1005))
        self.assertEqual([t['name'] for t in self.host.tools()], ['printer.status'])
        self.assertEqual([s['name'] for s in self.host.streams()], ['printer'])
        self.assertEqual(self.said(), [{'name': 'printer', 'version': '1.2.0', 'running': True}])
        write(self.root, 'printer', title='3D printer', about='A printer.', instructions='Status first.')
        self.host.mods['printer'].manifest = dm.read_manifest(os.path.join(self.root, 'printer'))
        self.assertEqual(self.said(), [{'name': 'printer', 'version': '1.2.0', 'title': '3D printer', 'about': 'A printer.', 'instructions': 'Status first.', 'running': True}])
        self.assertEqual(self.host.names(), {'printer'})

    def test_not_started_without_its_hardware_and_stopped_when_gone(self):
        self.f.ids = set()
        self.host.tick(now=1000)
        self.assertEqual(self.f.asked, [])
        self.f.ids = {'1a86:7523'}
        self.f.mods['printer'] = FakeModule('printer')
        self.host.tick(now=1001)
        self.f.ids = set()
        self.host.tick(now=1010)
        self.assertEqual(self.host.names(), {'printer'})  # not yet: a moment unplugged
        self.f.mods['printer'].busy = True
        self.host.tick(now=1020)
        self.host.tick(now=1100)
        self.assertNotIn(('modules.stop', 'printer'), self.f.asked)  # busy: kept
        self.f.mods['printer'].busy = False
        self.host.tick(now=1101)
        self.host.tick(now=1102)
        self.assertIn(('modules.stop', 'printer'), self.f.asked)
        self.assertEqual(self.host.tools(), [])

    def test_says_why_it_isnt_running(self):
        why = lambda: self.host.entries()[0].get('why')
        def told():
            with self.assertRaises(dm.ToolError) as e:
                self.host.run('printer', 'status', {})
            return str(e.exception)
        self.f.ids = set()
        self.host.tick(now=1000)
        self.assertEqual(why(), 'off')
        self.f.ids, self.f.starts = {'1a86:7523'}, 'installing'
        self.host.tick(now=1001)
        self.assertEqual(why(), 'setting_up')
        self.assertIn('still downloading', told())
        self.f.starts = 'files_failed'
        self.host.tick(now=1010)   # asked again only after a minute
        self.assertEqual(why(), 'setting_up')
        self.host.tick(now=1062)
        self.assertEqual(why(), 'download_failed')
        self.assertIn("didn't download", told())
        self.f.starts = 'started'
        self.host.tick(now=1123)
        self.assertIsNone(why())   # just started: no guess
        self.f.mods['printer'] = FakeModule('printer')
        self.host.tick(now=1184)
        self.host.tick(now=1185)
        self.assertEqual((self.host.entries()[0]['running'], why()), (True, None))

    def test_its_actions_stay_known_while_its_hardware_is_off(self):
        path = os.path.join(tempfile.mkdtemp(), 'known.json')
        new = lambda: mh.Host(self.f.ask, log=lambda *a: None, modules_dir=self.root, call=self.f.call, ids=lambda: self.f.ids, known=path)
        tools = lambda host: [(m['running'], [t['name'] for t in m['tools']]) for m in host.entries()]
        host = new()
        self.f.ids = set()
        host.tick(now=1000)
        self.assertEqual(tools(host), [(False, [])])  # never on yet: nothing to show
        self.assertFalse(os.path.exists(path))
        self.f.ids, self.f.mods['printer'] = {'1a86:7523'}, FakeModule('printer')
        host.tick(now=1001)
        self.assertEqual(tools(host), [(True, ['printer.status'])])
        # Its program runs and the printer itself doesn't answer (available): declared, not running, and its own word on a call.
        m = self.f.mods['printer']
        had, m.tools, m.rev = m.tools, [], '1.0'
        host.tick(now=1002)
        self.assertEqual((tools(host), host.tools()), ([(False, ['printer.status'])], []))
        self.assertEqual(host.run('printer', 'status', {}), {'ok': 1})
        m.tools, m.rev = had, '1.1'
        host.tick(now=1003)
        self.assertEqual(tools(host), [(True, ['printer.status'])])
        # The Pi starts again with the printer off.
        self.f.ids, m.alive = set(), False
        host = new()
        host.tick(now=2000)
        self.assertEqual(tools(host), [(False, ['printer.status'])])
        fetched = []
        with self.assertRaises(dm.ToolError) as e:
            host.run('printer', 'status', {'file': {'id': 'f', 'url': 'x', 'sha256': 'x', 'bytes': 1}}, fetch=fetched.append)
        self.assertEqual((e.exception.code, fetched), ('offline', []))
        # Plugged in and still starting is another thing.
        self.f.ids = {'1a86:7523'}
        host.tick(now=2001)
        with self.assertRaises(dm.ToolError) as e:
            host.run('printer', 'status', {})
        self.assertEqual(e.exception.code, 'unavailable')
        # Taken off the Pi: forgotten.
        shutil.rmtree(os.path.join(self.root, 'printer'))
        host.tick(now=2002)
        self.assertEqual((host.entries(), mh.read_known(path)), ([], {}))
        with open(path, 'w') as f:
            f.write('not json')
        self.assertEqual(mh.read_known(path), {})

    def test_wildcard_and_always(self):
        self.assertTrue(mh.wanted({'detect': {'usb': ['2341:*']}}, {'2341:0043'}))
        self.assertFalse(mh.wanted({'detect': {'usb': ['2341:*']}}, {'2342:0043'}))
        self.assertTrue(mh.wanted({'detect': 'always'}, set()))

    def test_tools_must_carry_its_name(self):
        self.f.mods['printer'] = FakeModule('printer', tools=[{'name': 'printer.ok', 'about': 'x'}, {'name': 'chime.play', 'about': 'x'},
                                                              {'name': 'printerx.y', 'about': 'x'}, 'junk'])
        self.host.tick(now=1000)
        self.assertEqual([t['name'] for t in self.host.tools()], ['printer.ok'])

    def test_a_bad_manifest_is_left_out(self):
        write(self.root, 'broken', version='one')
        logs = []
        self.host.log = lambda *a: logs.append(' '.join(map(str, a)))
        self.host.tick(now=1000)
        self.host.tick(now=1001)
        self.assertEqual(sum('broken' in l for l in logs), 1)  # said once
        self.assertNotIn(('modules.start', 'broken'), self.f.asked)

    def test_run_routes_and_errors(self):
        self.f.mods['printer'] = FakeModule('printer')
        self.host.tick(now=1000)
        self.assertEqual(self.host.run('printer', 'files', {}), {'ok': 1})
        self.assertEqual(self.f.mods['printer'].ran[0], {'op': 'run', 'action': 'files', 'args': {}})
        with self.assertRaises(dm.ToolError) as e:
            self.host.run('printer', 'cancel', {})
        self.assertEqual(e.exception.code, 'idle')
        with self.assertRaises(dm.ToolError) as e:
            self.host.run('laser', 'fire', {})
        self.assertEqual(e.exception.code, 'unavailable')
        self.f.mods['printer'].alive = False
        with self.assertRaises(dm.ToolError):
            self.host.run('printer', 'files', {})

    def test_an_app_on_the_screen_gets_only_what_the_module_opens(self):
        write(self.root, 'printer', screen=['status'])
        self.host.tick(now=1000)
        self.f.mods['printer'] = FakeModule('printer')
        self.host.tick(now=1005)
        self.assertIsNotNone(self.host.screen_run('printer', 'status', {}))
        for name, action, code in (('printer', 'print', 'not_allowed'), ('printer', None, 'not_allowed'), ('nosuch', 'status', 'unavailable'), ({}, 'status', 'unavailable')):
            with self.assertRaises(dm.ToolError) as e:
                self.host.screen_run(name, action, {})
            self.assertEqual(e.exception.code, code)
        was, h.modules = h.modules, self.host
        try:
            ok = {'module': 'printer', 'action': 'status', 'args': {}, 'app': 'x'}
            a = h.Apps.__new__(h.Apps)
            a.keys = type('K', (), {'stale': staticmethod(lambda: False)})
            self.assertIsNotNone(a.run('module', ok))
            for bad, code in ((dict(ok, guest=True), 'not_allowed'), (dict(ok, args={'x': {'y': 1}}), 'bad_args'), (dict(ok, args='x'), 'bad_args'), (dict(ok, action='print'), 'not_allowed')):
                with self.assertRaises(h.AppError) as e:
                    a.run('module', bad)
                self.assertEqual(e.exception.code, code)
        finally:
            h.modules = was

    def test_a_new_rev_asks_hello_again(self):
        m = self.f.mods['printer'] = FakeModule('printer')
        self.host.tick(now=1000)
        m.tools, m.rev = [{'name': 'printer.status', 'about': 'x'}, {'name': 'printer.print', 'about': 'y'}], '2.1'
        self.assertTrue(self.host.tick(now=1005))
        self.assertEqual(len(self.host.tools()), 2)

    def test_readings_and_notices(self):
        m = self.f.mods['printer'] = FakeModule('printer', reading={'stream': 'printer', 'data': {'state': 'idle'}})
        m.outbox = [{'id': 'j1.finished', 'event': 'finished', 'notice': {'title': 'Print finished', 'body': '12 min', 'urgency': 'loud'}}]
        self.host.tick(now=1000)
        self.assertEqual(self.host.readings(), [('printer', {'state': 'idle'})])
        self.host.relay()
        self.assertEqual(self.notes.added, [('printer.j1.finished', 'printer.finished', {'title': 'Print finished', 'body': '12 min', 'urgency': 'normal'})])
        self.assertEqual(m.outbox, [])

    def test_rows_go_to_kyle_and_wait_when_it_cant_take_them(self):
        m = self.f.mods['printer'] = FakeModule('printer')
        m.rows = [{'key': k, 'rev': f'r{k}', 'at': 'x', 'fields': {'n': 1}} for k in 'abc']
        self.host.tick(now=1000)
        self.assertEqual(self.said()[0]['rows']['about'], 'x')
        sent, answer = [], [(409, None)]
        self.host.save_rows = lambda name, rows: (sent.append((name, rows)), answer[0])[1]
        self.host.relay_rows(now=1000)
        self.assertEqual((sent[0][0], sent[0][1][0], len(m.rows)), ('printer', {'key': 'a', 'at': 'x', 'fields': {'n': 1}}, 3))
        self.host.relay_rows(now=1000 + mh.ROWS_WAIT - 1)
        self.assertEqual(len(sent), 1)  # no board chosen: not asked again at once
        answer[0] = (200, {'ok': True, 'saved': ['a'], 'refused': [{'key': 'b', 'error': 'No.'}], 'retry': 'Tomorrow.'})
        self.host.relay_rows(now=1000 + mh.ROWS_WAIT)
        self.assertEqual([r['key'] for r in m.rows], ['c'])  # saved and refused are done; the rest wait


class HelperWithModules(unittest.TestCase):
    def setUp(self):
        self.real = h.modules
        root = tempfile.mkdtemp()
        write(root, 'printer')
        self.f = Fakes(root)
        self.f.mods['printer'] = FakeModule('printer')
        h.modules = mh.Host(self.f.ask, log=lambda *a: None, modules_dir=root, call=self.f.call, ids=lambda: self.f.ids)
        self.posts = []

    def tearDown(self):
        h.modules = self.real

    def post(self, body):
        self.posts.append(body)
        return {'ok': True}

    def sent(self, name):
        return next((m for m in self.posts[-1]['modules'] if m['name'] == name), None)

    def test_says_its_own_parts_then_modules_and_clears_when_gone(self):
        state = {}
        self.f.ids = set()
        self.assertFalse(h.tell_modules(self.post, state))   # the folder isn't read yet: nothing said
        self.assertEqual(self.posts, [])
        h.modules.tick(now=1000)
        self.assertTrue(h.tell_modules(self.post, state))
        m = self.posts[-1]
        self.assertEqual((m['v'], m['type'], m['protocol'], m['client'], m['can']), (1, 'modules', '1.9', 'kyle-pi', ['client', 'restart']))
        self.assertEqual([x['name'] for x in m['modules']], ['base', 'screens', 'sense', 'printer'])
        self.assertEqual([x['name'] for x in self.sent('base')['tools']], ['modules.add', 'modules.remove', 'shared.read', 'shared.write', 'shared.delete'])
        self.assertEqual([x['name'] for x in self.sent('screens')['tools']], ['chime.play', 'screen.wake', 'screen.sleep', 'display.rotate'])
        self.assertEqual(self.sent('printer')['running'], False)
        h.tell_modules(self.post, state)
        self.assertEqual(len(self.posts), 1)  # no change: not again
        self.f.ids = {'1a86:7523'}
        h.modules.tick(now=1001)
        h.tell_modules(self.post, state)
        self.assertEqual([x['name'] for x in self.sent('printer')['tools']], ['printer.status'])
        self.assertIn('status.view', [x['name'] for x in self.sent('screens')['tools']])
        self.assertEqual((self.sent('printer')['running'], self.sent('printer')['signed']), (True, 'none'))
        self.f.ids = set()
        h.modules.tick(now=1002)
        h.modules.tick(now=1100)
        h.tell_modules(self.post, state)
        self.assertEqual((self.sent('printer')['running'], [t['name'] for t in self.sent('printer')['tools']]), (False, ['printer.status']))  # unplugged: still here
        self.assertNotIn('status.view', [x['name'] for x in self.sent('screens')['tools']])
        with self.assertRaises(dm.ToolError) as e:
            h.modules.run('printer', 'status', {})
        self.assertEqual(e.exception.code, 'offline')
        self.assertTrue(h.allowed('base', 'printer', 'status') and not h.allowed('base', 'nothing', 'status'))
        shutil.rmtree(os.path.join(h.modules.dir, 'printer'))
        h.modules.tick(now=1105)
        h.tell_modules(self.post, state)
        self.assertIsNone(self.sent('printer'))  # taken off the Pi: gone

    def test_a_refused_message_is_tried_again(self):
        state = {}
        h.modules.tick(now=1000)
        self.assertFalse(h.tell_modules(lambda b: None, state))
        self.assertTrue(h.tell_modules(self.post, state))

    def test_with_no_screen_nothing_that_needs_one(self):
        real, h.has_screen = h.has_screen, lambda: False
        try:
            h.modules.tick(now=1000)
            h.tell_modules(self.post, {})
        finally:
            h.has_screen = real
        self.assertIs(self.posts[-1]['screen'], False)
        self.assertEqual(([x['name'] for x in self.sent('screens')['tools']], self.sent('screens')['settings']), (['chime.play'], []))

    def test_the_page_gets_a_tools_answer_as_the_result(self):
        h.modules.tick(now=1000)
        replies = []
        page = h.Page.__new__(h.Page)
        page.reply = lambda rid, r: replies.append(r)
        cmd = lambda module, action: json.dumps({'id': 'r1', 'command': json.dumps({'id': 'c1', 'module': module, 'action': action, 'args': {}})})
        page.command(cmd('printer', 'files'))
        self.assertEqual(replies[-1], {'status': 'done', 'result': {'ok': 1}})
        page.command(cmd('printer', 'cancel'))
        self.assertEqual(replies[-1], {'status': 'failed', 'code': 'idle', 'error': 'Nothing.'})
        page.command(cmd('laser', 'fire'))
        self.assertEqual(replies[-1]['status'], 'failed')

    def test_abilities_are_declared_by_name_alone(self):
        self.assertTrue(all(set(t) == {'name'} for t in [h.CHIME] + h.SCREEN_POWER))

    def test_streams(self):
        real_f, real_hw = h.feeds_installed, h.hardware
        try:
            h.feeds_installed = lambda: True
            h.hardware = lambda: {'mic': True, 'camera': False}
            self.f.mods['printer'].streams = [{'name': 'printer', 'kind': 'telemetry', 'about': 'x'}]
            h.modules.tick(now=1000)
            h.tell_modules(self.post, {})
            self.assertIn('transcript', [s['name'] for s in self.sent('sense')['streams']])
            self.assertEqual([s['name'] for s in self.sent('printer')['streams']], ['printer'])
            h.hardware = lambda: {'mic': False, 'camera': False}
            self.assertNotIn('transcript', [s['name'] for s in h.own_streams()])
        finally:
            h.feeds_installed, h.hardware = real_f, real_hw

    def test_core_knows_no_device(self):
        for f in ('kyle-pi-helper.py', 'module_host.py', 'kyle-pi-root.py', 'kyle-update', 'device-module'):
            with open(os.path.join(HERE, '..', f)) as fh:
                self.assertNotRegex(fh.read(), r'(?i)kyle_printer|prusa|neptune|marlin', f)


@unittest.skipUnless(sys.platform.startswith('linux'), 'SO_PEERCRED is Linux')
class OverTheSocket(unittest.TestCase):
    def test_a_real_module_and_the_loader(self):
        root = tempfile.mkdtemp()
        d = write(root, 'thing', detect='always')
        run = tempfile.mkdtemp()
        sock = os.path.join(run, 'thing', 'module.sock')
        os.makedirs(os.path.dirname(sock))
        m = dm.Module(folder=d, state=tempfile.mkdtemp(), socket_path=sock)
        m.callers = {getpass.getuser()}
        m.add_tool({'name': 'thing.ping', 'about': 'Ping.'}, lambda a: 'pong')
        threading.Thread(target=m.serve, daemon=True).start()
        for _ in range(100):
            if os.path.exists(sock):
                break
            time.sleep(0.02)
        old = mh.RUN_DIR
        mh.RUN_DIR = run
        try:
            host = mh.Host(lambda op, a: {}, log=lambda *x: None, modules_dir=root, ids=set)
            host.tick()
            self.assertEqual(host.names(), {'thing'})
            self.assertEqual(host.run('thing', 'ping', {}), 'pong')
            # A file Kyle sent: the helper fetches it, the module gets it open as a File, never the link.
            got = {}
            def eat(a):
                f = a['model']
                with f.open() as r:
                    got.update(name=f.name, body=r.read(), keys=sorted(a), other=a['n'])
                return f.bytes
            m.add_tool({'name': 'thing.eat', 'about': 'Eat a file.'}, eat)
            body = b'G28\nG1 X10\n'
            sha = hashlib.sha256(body).hexdigest()
            handle = {'id': 'f1', 'name': '../../cube.gcode', 'type': 'text/x-gcode', 'bytes': len(body), 'sha256': sha,
                      'url': 'https://kyle.example/screen/file/tok'}
            def fetch(hd):
                self.assertEqual(hd['url'], handle['url'])
                f = tempfile.TemporaryFile()
                f.write(body)
                f.flush()
                fd = os.dup(f.fileno())
                f.close()
                return fd
            self.assertEqual(host.run('thing', 'eat', {'model': handle, 'n': 3}, fetch=fetch), len(body))
            self.assertEqual(got, {'name': 'cube.gcode', 'body': body, 'keys': ['model', 'n'], 'other': 3})
            with self.assertRaises(dm.ToolError):
                host.run('thing', 'eat', {'model': handle})  # no fetch: refused, not passed on as a dict
            with self.assertRaises(dm.ToolError):
                host.run('thing', 'eat', {'model': dict(handle, sha256='nope')}, fetch=fetch)
            with self.assertRaises(dm.ToolError):
                host.run('thing', 'eat', {'model': dict(handle, bytes=mh.MAX_FILE + 1)}, fetch=fetch)
        finally:
            mh.RUN_DIR = old


class Pictures(unittest.TestCase):
    """A module's picture for the AI (0.27): from its tool, over its socket, to Kyle before the ack."""
    JPEG = b'\xff\xd8\xff' + b'x' * 500

    def setUp(self):
        self.d = write(tempfile.mkdtemp(), 'thing', detect='always')
        self.m = dm.Module(folder=self.d, state=tempfile.mkdtemp(prefix='dm', dir='/tmp'))
        self.answer = dm.Picture(self.JPEG, {'on': True})
        self.m.tool('look', 'A picture')(lambda a: self.answer)
        self.m.callers.add(getpass.getuser())
        self.host = mh.Host(lambda op, args: {}, log=lambda *a: None, modules_dir=os.path.dirname(self.d),
                            call=lambda path, msg, fds=(), timeout=0: self.m.handle(msg, [], 'kyle-helper'))
        self.host.mods['thing'] = r = mh.Running(self.m.manifest)
        r.up = True

    def test_it_goes_with_the_answer(self):
        sent = []
        v = self.host.run('thing', 'look', {}, picture=lambda b64: sent.append(b64))
        self.assertEqual((v, base64.b64decode(sent[0])), ({'on': True}, self.JPEG))
        self.assertEqual(self.host.run('thing', 'look', {}), {'on': True})   # an app on the screen: no picture

    def test_one_that_cant_go_is_a_note(self):
        self.assertEqual(self.host.run('thing', 'look', {}, picture=lambda b: 'No.'), {'on': True, 'picture_problem': 'No.'})
        self.answer = dm.Picture(self.JPEG)
        self.assertEqual(self.host.run('thing', 'look', {}, picture=lambda b: 'No.'), {'value': None, 'picture_problem': 'No.'})

    def test_only_a_jpeg_that_fits(self):
        for bad in (b'GIF89a', self.JPEG + b'x' * dm.MAX_PICTURE):
            self.answer = dm.Picture(bad)
            with self.assertRaises(dm.ToolError):
                self.host.run('thing', 'look', {})

    def test_the_biggest_fits_the_socket(self):
        self.answer = dm.Picture(self.JPEG.ljust(dm.MAX_PICTURE, b'x'), {'text': 'x' * (dm.MAX_ANSWER - 100)})
        path = os.path.join(self.m.state_dir, 'm.sock')
        threading.Thread(target=dm.serve, args=(path, self.m.handle, {getpass.getuser()}), kwargs={'log': lambda *a: None}, daemon=True).start()
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(len(base64.b64decode(dm.call(path, {'op': 'run', 'action': 'look'}, timeout=5)['image'])), dm.MAX_PICTURE)

    def test_the_helper_sends_it_before_the_ack_with_and_without_a_page(self):
        order, real, cookie, login = [], h.modules, h.screen_cookie, h.current_cookie
        class Answer:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
        def post(req, timeout=0):
            b = json.loads(req.data)
            order.append((req.full_url.rsplit('/', 1)[1], b['command'], req.headers['Cookie'].split('=', 1)[1]))
            return Answer()
        opener = h.urllib.request.urlopen
        try:
            h.modules, h.urllib.request.urlopen = self.host, post
            h.screen_cookie, h.current_cookie = (lambda p: None), (lambda: 'sekrit')
            h.NoPage().run({'id': 'c1', 'module': 'thing', 'action': 'look'}, 'base', lambda r: order.append(r))
        finally:
            h.modules, h.urllib.request.urlopen, h.screen_cookie, h.current_cookie = real, opener, cookie, login
        self.assertEqual(order, [('capture', 'c1', 'sekrit'), {'status': 'done', 'result': {'on': True}}])


class TestNotices(unittest.TestCase):
    def test_sent_once_and_retried(self):
        path = os.path.join(tempfile.mkdtemp(), 'notices.json')
        answers, sent = [0, 503, 200], []
        def post(body):
            sent.append(body)
            return answers.pop(0) if answers else 200, None
        n = h.Notices(path, post=post)
        n.add('abc.finished', 'printer.finished', {'title': 'Print finished', 'body': 'x', 'urgency': 'normal'})
        n.flush()  # the thread add() starts may have run it already
        n.add('abc.finished', 'printer.finished', {'title': 'Print finished', 'body': 'x', 'urgency': 'normal'})  # again: once
        self.assertTrue(n.queue or len(sent) >= 3)
        n2 = h.Notices(path, post=post)  # a restart keeps what wasn't sent
        n2.flush()
        n2.flush()
        self.assertEqual(n2.queue, [])
        body = sent[-1]
        self.assertEqual(body['type'], 'action')
        self.assertEqual(body['name'], 'event')
        self.assertEqual(body['args']['name'], 'printer.finished')
        self.assertEqual(body['args']['notice']['id'], 'abc.finished')
        self.assertTrue(re.fullmatch(r'[\w.:-]{1,100}', body['args']['notice']['id']))
        self.assertEqual({b['args']['notice']['id'] for b in sent}, {'abc.finished'})

    def test_add_doesnt_wait_on_a_slow_post(self):
        # Review C20: a post that hangs doesn't hold add().
        import threading
        path = os.path.join(tempfile.mkdtemp(), 'notices.json')
        gate = threading.Event()
        n = h.Notices(path, post=lambda b: (gate.wait(5), (200, None))[1])
        n.queue.append({'id': 'a', 'event': 'e', 'notice': {'id': 'a'}})
        threading.Thread(target=n.flush, daemon=True).start()
        time.sleep(0.1)
        t0 = time.time()
        n.add('b', 'e', {'title': 't'})
        self.assertLess(time.time() - t0, 0.5)
        gate.set()
        for _ in range(50):
            if not n.queue:
                break
            time.sleep(0.05)
            n.flush()
        self.assertEqual(n.queue, [])

    def test_a_refusal_is_not_retried_forever(self):
        path = os.path.join(tempfile.mkdtemp(), 'notices.json')
        n = h.Notices(path, post=lambda b: (403, None))
        n.queue.append({'id': 'x.failed', 'event': 'printer.failed', 'notice': {'title': 't', 'id': 'x.failed'}})
        n.flush()
        self.assertEqual(n.queue, [])


class FetchFile(unittest.TestCase):
    """The helper fetches a file Kyle sent, as the screen, only from its own Kyle, checked."""
    def setUp(self):
        import http.server
        body = self.body = b'solid cube\nendsolid\n'
        seen = self.seen = []
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get('Cookie')))
                if self.path.endswith('/gone'):
                    self.send_response(404); self.end_headers(); return
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a):
                pass
        self.srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.old = h.SERVER, h.screen_cookie
        h.SERVER = f'http://127.0.0.1:{self.srv.server_port}'
        h.screen_cookie = lambda page: 'sekrit'
        self.page = type('P', (), {'dead': False})()
        self.handle = {'id': 'f1', 'name': 'cube.stl', 'type': 'model/stl', 'bytes': len(body),
                       'sha256': hashlib.sha256(body).hexdigest(), 'url': h.SERVER + '/screen/file/tok'}

    def tearDown(self):
        h.SERVER, h.screen_cookie = self.old
        self.srv.shutdown()

    def test_fetched_with_the_cookie_and_checked(self):
        fd = h.fetch_file(self.handle, page=self.page)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            self.assertEqual(os.read(fd, 1000), self.body)
        finally:
            os.close(fd)
        self.assertEqual(self.seen, [('/screen/file/tok', 'kyle_screen=sekrit')])

    def test_refused(self):
        for bad in (dict(self.handle, url='https://elsewhere.example/screen/file/tok'),  # never the cookie elsewhere
                    dict(self.handle, sha256='0' * 64), dict(self.handle, bytes=3),
                    dict(self.handle, url=h.SERVER + '/screen/file/gone')):
            with self.assertRaises(dm.ToolError):
                h.fetch_file(bad, page=self.page)
        self.assertNotIn('elsewhere', ' '.join(p for p, _ in self.seen))


class StatusCards(unittest.TestCase):
    """0.18: a module's status card, and how the screen shows it."""
    def test_clean_status(self):
        self.assertIsNone(dm.clean_status({'phase': 'nope'}))
        self.assertIsNone(dm.clean_status('x'))
        c = dm.clean_status({'job': 'j', 'title': 'T' * 200, 'phase': 'running', 'pct': 150, 'eta_s': -1,
                             'lines': [{'label': 'Nozzle', 'value': 210}] * 9, '<script>': 1})
        self.assertEqual((len(c['title']), c['pct'], c['eta_s'], len(c['lines'])), (80, 100.0, None, 6))
        self.assertEqual(c['lines'][0], {'label': 'Nozzle', 'value': '210'})
        self.assertNotIn('<script>', c)

    def view(self, cards, t):
        clock = [t]
        v = h.StatusView(os.path.join(tempfile.mkdtemp(), 'sv.json'), lambda: cards, now=lambda: clock[0])
        return v, clock

    def test_takeover_rotation_off_and_endings(self):
        run = {'job': 'a', 'title': 'Cube', 'phase': 'running', 'pct': 40}
        v, clock = self.view([('printer', run)], 1000.0)
        self.assertEqual(v.pick()['module'], 'printer')  # takeover is the default
        v.modes['printer'] = 'rotation'
        clock[0] = 180 * 10 + 5
        self.assertIsNotNone(v.pick())
        clock[0] = 180 * 10 + 60
        self.assertIsNone(v.pick())
        v.modes['printer'] = 'off'
        self.assertIsNone(v.pick())
        v.modes.clear()
        v.dismiss('printer', 'a')  # a tap: gone for this job
        self.assertIsNone(v.pick())
        # Finished: 10 min, then the board. Failed: until tapped.
        done = dict(run, job='b', phase='finished')
        v, clock = self.view([('printer', done)], 0.0)
        self.assertIsNotNone(v.pick())
        clock[0] = 601
        self.assertIsNone(v.pick())
        bad = dict(run, job='c', phase='failed')
        v, clock = self.view([('printer', bad)], 0.0)
        clock[0] = 10 ** 6
        v.pick()
        self.assertIsNotNone(v.pick())
        v.dismiss('printer', 'c')
        self.assertIsNone(v.pick())

    def test_a_card_lifts_the_brightness_while_it_shows(self):
        self.assertEqual(dm.clean_status({'phase': 'running', 'brightness': 300})['brightness'], 100)
        self.assertNotIn('brightness', dm.clean_status({'phase': 'running', 'brightness': 'full'}))
        cards, lifts = [('alarm', {'job': 'a', 'phase': 'running', 'brightness': 40})], []
        v = h.StatusView(os.path.join(tempfile.mkdtemp(), 'sv.json'), lambda: cards, lift=lifts.append)
        v.tick(None)  # the page isn't needed for it
        cards.clear()
        v.tick(None)
        self.assertEqual(lifts, [40, None])

    def test_a_module_hears_its_card_was_tapped_away(self):
        m = dm.Module(folder=write(tempfile.mkdtemp(), 'thing'), state=tempfile.mkdtemp())
        heard = []
        m.on_dismiss = heard.append
        self.assertTrue(m.handle({'op': 'dismissed', 'job': 'j1'}, [], 'kyle-helper')['ok'])
        self.assertEqual(heard, ['j1'])

    def page(self, app_answer=False):
        sent = []
        def call(_, m, p, timeout=5):
            sent.append(p['expression'])
            return {'result': {'result': {'value': app_answer}}}
        return type('P', (), {'dead': False, 'call': call})(), sent

    def test_draws_with_its_own_template(self):
        page, sent = self.page()
        v, clock = self.view([('printer', {'job': 'a', 'title': '<b>x</b>', 'phase': 'running'})], 0.0)
        v.tick(page)
        v.tick(page)  # unchanged: not sent again until 10 s
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], f'(window.KyleStatusApp ? window.KyleStatusApp({v.PAIRING} ? null : null) : false)')
        self.assertIn(f'__kylePiStatus({v.PAIRING} ? null : {{', sent[1])  # never over a pairing code
        alarm = h.StatusView(os.path.join(tempfile.mkdtemp(), 'sv.json'), lambda: [('alarm', {'job': 'a', 'phase': 'running', 'brightness': 40})])
        rang, said = self.page()
        alarm.tick(rang)
        self.assertIn('__kylePiStatus(false ? null : {', said[1])  # an alarm still shows: its Stop is on it
        self.assertNotIn('innerHTML', h.STATUS_JS)  # text only: a module's words are never markup
        clock[0] = 11
        v.tick(page)
        self.assertEqual(len(sent), 4)

    def test_the_owners_app(self):
        applet = {'name': 'Print view', 'base': '/screen/app/tok/', 'runs': True}
        asked = []
        def find(ref):
            asked.append(ref)
            return (applet, None) if ref == 'print-view' else (None, 'No app called that.')
        cards = [('printer', {'job': 'a', 'title': 'Cube', 'phase': 'running', 'pct': 10})]
        clock = [0.0]
        old = h.modules.names
        h.modules.names = lambda: {'printer'}
        try:
            v = h.StatusView(os.path.join(tempfile.mkdtemp(), 'sv.json'), lambda: cards, now=lambda: clock[0],
                             reading=lambda n: {'nozzle': {'c': 200}}, find_app=find)
            with self.assertRaises(h.AppError):
                v.set_mode('printer', 'takeover', 'nope')
            self.assertEqual(v.set_mode('printer', 'takeover', 'print-view'), {'module': 'printer', 'mode': 'takeover', 'app': 'Print view'})
            page, sent = self.page(app_answer=True)
            v.tick(page)
            payload = json.loads(sent[0][len(f'(window.KyleStatusApp ? window.KyleStatusApp({v.PAIRING} ? null : '):-len(') : false)')])
            self.assertEqual((payload['module'], payload['status']['pct'], payload['reading'], payload['applet']['base']),
                             ('printer', 10, {'nozzle': {'c': 200}}, '/screen/app/tok/'))
            self.assertTrue(sent[1].endswith(f'window.__kylePiStatus({v.PAIRING} ? null : null)'))  # the app shows: the Pi's own view hides
            page, sent = self.page(app_answer=False)  # a page without it (or it can't run): the Pi's own view
            clock[0] = 20
            v.tick(page)
            self.assertIn('null : {', sent[1])
            clock[0] = 400  # looked up again after 5 min (a new push moves its address)
            v.tick(page)
            self.assertEqual(asked.count('print-view'), 2)
            self.assertEqual(v.set_mode('printer', 'takeover', ''), {'module': 'printer', 'mode': 'takeover'})
            self.assertIsNone(v.applet('printer'))
            v2 = h.StatusView(v.path, lambda: [])
            self.assertEqual((v2.modes, v2.apps), ({'printer': 'takeover'}, {}))
        finally:
            h.modules.names = old

    def test_mode_is_kept(self):
        path = os.path.join(tempfile.mkdtemp(), 'sv.json')
        old = h.modules.names
        h.modules.names = lambda: {'printer'}
        try:
            v = h.StatusView(path, lambda: [])
            self.assertEqual(v.set_mode('printer', 'rotation'), {'module': 'printer', 'mode': 'rotation'})
            with self.assertRaises(h.AppError):
                v.set_mode('printer', 'sideways')
            with self.assertRaises(h.AppError):
                v.set_mode('car', 'off')
            self.assertEqual(h.StatusView(path, lambda: []).modes, {'printer': 'rotation'})
        finally:
            h.modules.names = old


class HardwareId(unittest.TestCase):
    """Which Pi this is (protocol 1.5): sent before pairing, so an erased card doesn't make a second device."""

    def serial(self, text):
        f = os.path.join(tempfile.mkdtemp(), 'serial-number')
        with open(f, 'w') as x:
            x.write(text)
        return (f,)

    def test_the_same_board_gives_the_same_id_and_never_its_serial(self):
        a = h.hardware_id(self.serial('10000000abcdef01\0'))
        self.assertEqual(a, hashlib.sha256(b'kyle-hardware:pi:10000000abcdef01').hexdigest())
        self.assertEqual(a, h.hardware_id(self.serial('10000000ABCDEF01\n')))
        self.assertNotEqual(a, h.hardware_id(self.serial('10000000abcdef02\0')))
        self.assertNotIn('abcdef01', a)

    def test_paired_again_it_says_its_modules_again(self):
        posts, state, cookie = [], {}, ['one']
        tick = lambda: self.assertTrue(h.tell_modules(lambda b: posts.append(b) or {'ok': True}, state, cookie=lambda: cookie[0], message=lambda: {'modules': []}))
        tick(); tick()
        self.assertEqual(len(posts), 1)
        cookie[0] = 'two'  # the same run of the helper, a new screen to Kyle
        tick(); tick()
        self.assertEqual(len(posts), 2)

    def test_no_serial_no_id(self):
        for t in ('', '\0', '0000000000000000', 'to be filled in'):
            self.assertIsNone(h.hardware_id(self.serial(t)), repr(t))
        self.assertIsNone(h.hardware_id(('/nowhere/serial',)))

    def test_sent_once_for_each_cookie(self):
        posts, state, cookie, answer = [], {}, ['one'], [200]
        def send():
            return h.send_hardware('ab' * 32, state, cookie=lambda: cookie[0], post=lambda b: (posts.append(b), (answer[0], None))[1])
        self.assertTrue(send() and send())
        self.assertEqual(posts, [{'v': 1, 'type': 'hardware', 'id': 'ab' * 32}])
        cookie[0] = 'two'  # disconnected in Kyle: the page said hello again
        self.assertTrue(send())
        self.assertEqual(len(posts), 2)
        cookie[0] = None
        self.assertFalse(send())
        self.assertEqual(len(posts), 2)

    def test_tried_again_until_kyle_has_it(self):
        posts, state, answer, cookie, clock = [], {}, [0], ['old'], [100]
        send = lambda: h.send_hardware('ab' * 32, state, cookie=lambda: cookie[0], post=lambda b: (posts.append(b), (answer[0], None))[1],
                                       now=lambda: clock[0])
        self.assertFalse(send() or send())
        self.assertEqual(len(posts), 2)  # out of reach: soon
        answer[0] = 403
        self.assertFalse(send() or send())
        self.assertEqual(len(posts), 3)  # refused: not again for a minute
        clock[0] += 61
        self.assertFalse(send())
        self.assertEqual(len(posts), 4)
        answer[0], cookie[0] = 200, 'new'  # an old card's cookie was refused, the page has a new one: told at once
        self.assertTrue(send())
        self.assertEqual(len(posts), 5)


if __name__ == '__main__':
    unittest.main()
