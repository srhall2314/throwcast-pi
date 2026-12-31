"""What device modules keep and share (0.25): the registry's rules, a module's side of it, the helper's (the owner's AI),
over real sockets. Run: python3 -m unittest discover -s pi/test"""
import json, os, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import device_module as dm
import device_registry as dr
import module_host as mh

quiet = lambda *a: None
SIGNED = {'alarm': 'kyle', 'hue': 'kyle', 'birds': 'kyle', 'fan': 'reviewed'}


class Rules(unittest.TestCase):
    def setUp(self):
        self.dir, self.signed, self.t = tempfile.mkdtemp(), dict(SIGNED), 1000.0
        self.r = self.open()

    def open(self):
        return dr.Registry(self.dir, signed=lambda n: {'by': self.signed.get(n, 'none')}, now=lambda: self.t, log=quiet)

    def ask(self, user, op, **a):
        return self.r.handle({'op': op, **a}, [], user)['value']

    def refused(self, code, user, op, **a):
        with self.assertRaises(dm.IPCError) as e:
            self.ask(user, op, **a)
        self.assertEqual(e.exception.code, code)

    def get(self, user, name):
        return self.ask(user, 'get', name=name)['value']

    def test_the_prefix_comes_from_who_signed_it(self):
        for user, prefix in (('dm-alarm', 'tc.alarm'), ('dm-fan', 'tcx.fan'), ('dm-lamp', 'lamp')):
            self.assertEqual(self.ask(user, 'whoami')['prefix'], prefix)
            self.assertEqual(self.ask(user, 'set', name='x', value={'a': 1})['name'], prefix + '/x')
        for name in ('tc.lamp/x', 'tcx.lamp/x', 'tc.alarm/x', 'fan/x', 'tc.home/x'):
            self.refused('not_yours', 'dm-lamp', 'set', name=name, value={'a': 1})
        for name in ('', 'X', 'a b', '../x', 'tc./x', 'tc.alarm/', 'tc.alarm/x/y', 'tc.a.b/x', None, 3):
            self.refused('bad_args', 'dm-lamp', 'set', name=name, value={'a': 1})

    def test_who_reads_what(self):
        for level in dr.LEVELS:
            self.ask('dm-alarm', 'define', name=level, level=level)
            self.ask('dm-alarm', 'set', name=level, value={'v': level})
        reads = lambda user: [l for l in dr.LEVELS if self.get(user, 'tc.alarm/' + l)]
        self.assertEqual(reads('dm-alarm'), ['module', 'signed', 'all'])
        self.assertEqual(reads('dm-hue'), ['signed', 'all'])
        self.assertEqual(reads('dm-fan'), ['signed', 'all'])
        self.assertEqual(reads('dm-lamp'), ['all'])
        # What it can't read looks the same as what isn't there, and isn't listed.
        self.assertEqual(self.ask('dm-lamp', 'get', name='tc.alarm/signed'), self.ask('dm-lamp', 'get', name='tc.alarm/nothing'))
        self.assertEqual([i['name'] for i in self.ask('dm-lamp', 'list')], ['tc.alarm/all'])
        self.assertNotIn('value', json.dumps(self.ask('dm-hue', 'list')))

    def test_only_this_module_unless_it_says_more(self):
        self.ask('dm-alarm', 'set', name='x', value={'a': 1})
        self.assertIsNone(self.get('dm-hue', 'tc.alarm/x'))

    def test_changed_by_hand_it_loses_what_the_signed_one_had(self):
        self.ask('dm-alarm', 'set', name='x', value={'a': 1})
        self.ask('dm-hue', 'define', name='tc.home/key', level='signed', secret=True)
        self.ask('dm-hue', 'set', name='tc.home/key', value={'key': 'sesame'})
        self.assertEqual(self.get('dm-alarm', 'tc.home/key'), {'key': 'sesame'})
        self.signed['alarm'] = 'none'
        self.assertIsNone(self.get('dm-alarm', 'x'))
        self.assertIsNone(self.get('dm-alarm', 'tc.alarm/x'))
        self.assertIsNone(self.get('dm-alarm', 'tc.home/key'))

    def test_home_is_all_of_ours_and_the_first_one_wins(self):
        self.ask('dm-alarm', 'define', name='tc.home/hue.bridge', level='signed', secret=True)
        self.assertTrue(self.ask('dm-alarm', 'set', name='tc.home/hue.bridge', value={'key': 'a'}, only_if_new=True)['saved'])
        self.assertFalse(self.ask('dm-hue', 'set', name='tc.home/hue.bridge', value={'key': 'b'}, only_if_new=True)['saved'])
        self.assertEqual(self.get('dm-hue', 'tc.home/hue.bridge'), {'key': 'a'})
        self.assertEqual(self.get('dm-fan', 'tc.home/hue.bridge'), {'key': 'a'})   # signed for its maker: reads
        self.refused('not_yours', 'dm-fan', 'set', name='tc.home/hue.bridge', value={'key': 'c'})
        self.refused('not_yours', 'dm-fan', 'delete', name='tc.home/hue.bridge')

    def test_a_secret_never_reaches_the_ai(self):
        self.refused('bad_args', 'dm-alarm', 'define', name='k', level='all', secret=True)
        self.ask('dm-alarm', 'define', name='k', level='signed', secret=True, about='A key')
        self.ask('dm-alarm', 'set', name='k', value={'key': 'sesame'})
        for op, a in (('ai.list', {}), ('ai.read', {'name': 'tc.alarm/k'}), ('changes', {'since': 0, 'boot': self.r.boot}), ('ai.write', {'name': 'tc.alarm/k', 'value': {'key': 'new'}})):
            self.assertNotIn('sesame', json.dumps(self.ask('kyle-helper', op, **a)))
        self.assertEqual(self.get('dm-alarm', 'k'), {'key': 'new'})   # it can replace it
        # And it isn't opened up later while it has a value.
        self.refused('secret', 'dm-alarm', 'define', name='k', secret=False)
        self.refused('bad_args', 'dm-alarm', 'define', name='k', level='all')
        self.ask('dm-alarm', 'define', name='k')
        self.assertTrue(self.ask('kyle-helper', 'ai.read', name='tc.alarm/k')['secret'])

    def test_the_ai_changes_items_but_makes_none(self):
        self.refused('unknown', 'kyle-helper', 'ai.write', name='tc.alarm/new', value={'a': 1})
        self.ask('dm-alarm', 'set', name='x', value={'a': 1})
        rev = self.ask('kyle-helper', 'ai.read', name='tc.alarm/x')['rev']
        self.ask('kyle-helper', 'ai.write', name='tc.alarm/x', value={'a': 2}, rev=rev)
        self.refused('changed', 'kyle-helper', 'ai.write', name='tc.alarm/x', value={'a': 3}, rev=rev)
        i = self.ask('kyle-helper', 'ai.read', name='tc.alarm/x')
        self.assertEqual((i['value'], i['by']), ({'a': 2}, 'ai'))
        self.ask('dm-alarm', 'define', name='x', check=True)
        self.refused('check', 'kyle-helper', 'ai.write', name='tc.alarm/x', value={'a': 3})

    def test_each_caller_has_its_own_calls(self):
        for user, op in (('kyle-helper', 'get'), ('kyle-helper', 'set'), ('dm-alarm', 'ai.read'), ('dm-alarm', 'ai.list'), ('dm-alarm', 'changes'), ('kyle', 'ai.list'), ('pi', 'get')):
            self.refused('unknown', user, op, name='tc.alarm/x', value={})

    def test_limits(self):
        self.refused('bad_args', 'dm-lamp', 'set', name='x', value='text')
        self.refused('too_big', 'dm-lamp', 'set', name='x', value={'a': 'x' * dr.MAX_VALUE})
        for i in range(21):
            self.ask('dm-lamp', 'set', name=f'big{i}', value={'a': 'x' * (dr.MAX_VALUE - 20)})
        self.refused('full', 'dm-lamp', 'set', name='big99', value={'a': 'x' * (dr.MAX_VALUE - 20)})
        self.ask('dm-lamp', 'set', name='small', value={'a': 1})
        for i in range(64):
            self.ask('dm-fan', 'set', name=f'i{i}', value={'a': i})
        self.refused('full', 'dm-fan', 'set', name='more', value={'a': 1})
        self.ask('dm-fan', 'set', name='i3', value={'a': 9})      # the ones it has still change
        self.assertIsNone(self.get('dm-fan', 'more'))

    def test_kept_across_a_restart_and_a_broken_file_put_aside(self):
        self.ask('dm-alarm', 'define', name='x', level='all', about='Two  words')
        self.ask('dm-alarm', 'set', name='x', value={'a': 'é'})
        self.get('dm-lamp', 'tc.alarm/x')
        self.assertEqual(os.stat(os.path.join(self.dir, 'tc.alarm.json')).st_mode & 0o777, 0o600)
        with open(os.path.join(self.dir, 'tc.hue.json'), 'w') as f:
            f.write('{"x": ')
        self.r = self.open()
        i = self.ask('kyle-helper', 'ai.read', name='tc.alarm/x')
        self.assertEqual((i['value'], i['about'], list(i['read_by'])), ({'a': 'é'}, 'Two words', ['lamp']))
        self.assertTrue(os.path.exists(os.path.join(self.dir, 'tc.hue.json.bad')))
        self.ask('dm-hue', 'set', name='x', value={'a': 1})

    def test_a_full_card_changes_nothing(self):
        self.ask('dm-alarm', 'set', name='x', value={'a': 1})
        real, os.replace = os.replace, lambda *a: (_ for _ in ()).throw(OSError(28, 'No space'))
        try:
            with self.assertRaises(OSError):
                self.ask('dm-alarm', 'set', name='x', value={'a': 2})
        finally:
            os.replace = real
        self.assertEqual(self.get('dm-alarm', 'x'), {'a': 1})

    def test_who_hears_of_a_change(self):
        tell = lambda since: self.ask('kyle-helper', 'changes', since=since, boot=self.r.boot)
        self.assertTrue(self.ask('kyle-helper', 'changes', since=0, boot=None)['again'])
        self.get('dm-hue', 'tc.birds/place')                         # asked before it's there
        self.get('dm-lamp', 'tc.birds/place')
        self.ask('dm-birds', 'define', name='place', level='signed')
        self.ask('dm-birds', 'set', name='place', value={'lat': 1})
        c = tell(0)
        self.assertEqual(c['tell'].get('hue'), ['tc.birds/place'])
        self.assertNotIn('lamp', c['tell'])                          # not its to read, so it isn't told it's there
        self.assertEqual(tell(c['seq'])['tell'], {})
        self.ask('dm-birds', 'set', name='place', value={'lat': 1})   # the same again
        self.assertEqual(tell(c['seq'])['tell'], {})
        self.get('dm-hue', 'tc.birds/place')
        self.ask('kyle-helper', 'ai.delete', name='tc.birds/place')
        self.assertEqual(tell(c['seq'])['tell'].get('hue'), ['tc.birds/place'])


class OverSockets(unittest.TestCase):
    """A module, the registry and the helper, talking as they do on a Pi (all as one user here, so each socket says who)."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix='r')
        self.reg = dr.Registry(os.path.join(self.t, 'reg'), signed=lambda n: {'by': SIGNED.get(n, 'none')}, log=quiet)
        self.host = mh.Host(lambda *a: {}, log=quiet, modules_dir=self.t, call=self.call)
        self.at = {}
        self.old, mh.REGISTRY = mh.REGISTRY, self.serve('helper', lambda m, f, u: self.reg.handle(m, f, 'kyle-helper'))

    def tearDown(self):
        mh.REGISTRY = self.old

    def serve(self, name, handle):
        path = os.path.join(self.t, name + '.sock')
        threading.Thread(target=dm.serve, args=(path, handle, lambda u: True), kwargs={'log': quiet}, daemon=True).start()
        while not os.path.exists(path):
            time.sleep(0.01)
        return path

    def call(self, path, msg, fds=(), timeout=5):
        return dm.call(self.at.get(path, path), msg, timeout=timeout)

    def module(self, name):
        folder = os.path.join(self.t, name)
        os.makedirs(folder)
        with open(os.path.join(folder, 'module.json'), 'w') as f:
            json.dump({'contract': 1, 'name': name, 'version': '1.0.0', 'run': ['x']}, f)
        m = dm.Module(folder=folder, state=os.path.join(self.t, name + '-state'))
        m.shared.path = self.serve(name + '-reg', lambda msg, f, u: self.reg.handle(msg, f, 'dm-' + name))
        r = self.host.mods[name] = mh.Running(m.manifest)
        r.up, self.at[r.socket] = True, self.serve(name, m.handle)
        self.host.checked[name] = (json.dumps(m.manifest, sort_keys=True), {'by': SIGNED.get(name, 'none')})
        return m

    def test_a_change_reaches_the_module_that_reads_it(self):
        birds, alarm, heard = self.module('birds'), self.module('alarm'), []
        birds.shared.define('place', level='all', about='Where the mic is')
        birds.shared.set('place', {'lat': 1})
        self.assertEqual(alarm.shared.get('tc.birds/place'), {'lat': 1})
        alarm.shared.on_change('tc.birds/place', heard.append)
        self.host.relay_shared()          # the first time: everyone looks, and nothing's new
        birds.shared.set('place', {'lat': 2})
        self.host.relay_shared()
        self.wait(lambda: heard == [{'lat': 2}])
        self.host.relay_shared()
        birds.shared.delete('place')
        self.host.relay_shared()
        self.wait(lambda: heard == [{'lat': 2}, None])

    def wait(self, ok):
        end = time.time() + 5
        while not ok() and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(ok())

    def test_the_modules_check_stands_before_the_ais_change(self):
        alarm = self.module('alarm')

        def check(v):
            if not 0 <= v.get('pct', -1) <= 100:
                raise ValueError('pct is 0 to 100.')
        alarm.shared.define('volume', check=check)
        alarm.shared.set('volume', {'pct': 40})
        self.assertEqual(self.host.shared('write', {'name': 'tc.alarm/volume', 'value': {'pct': 50}}), {'saved': 'tc.alarm/volume'})
        with self.assertRaises(dm.ToolError) as e:
            self.host.shared('write', {'name': 'tc.alarm/volume', 'value': {'pct': 500}})
        self.assertEqual(str(e.exception), 'pct is 0 to 100.')
        self.host.mods['alarm'].up = False
        with self.assertRaises(dm.ToolError) as e:
            self.host.shared('write', {'name': 'tc.alarm/volume', 'value': {'pct': 60}})
        self.assertEqual(e.exception.code, 'unavailable')
        self.assertEqual(self.host.shared('read', {'name': 'tc.alarm/volume'})['value'], {'pct': 50})
        self.assertEqual(self.host.shared('delete', {'name': 'tc.alarm/volume'}), {'deleted': True})

    def test_what_kyle_is_told(self):
        alarm, lamp = self.module('alarm'), self.module('lamp')
        alarm.shared.define('tc.home/key', level='signed', secret=True, about='The bridge')
        alarm.shared.set('tc.home/key', {'key': 'sesame'})
        lamp.shared.set('x', {'a': 1})
        e = {m['name']: m for m in self.host.entries(self.host.shared_items())}
        self.assertEqual(e['alarm']['shares'], [{'name': 'tc.home/key', 'level': 'signed', 'about': 'The bridge', 'secret': True}])
        self.assertEqual((e['alarm']['signed'], e['lamp']['signed'], e['lamp']['shares']), ('kyle', 'none', [{'name': 'lamp/x', 'level': 'module'}]))
        self.assertNotIn('sesame', json.dumps(e))

    def test_a_long_list_still_fits_an_answer(self):
        lamp = self.module('lamp')
        for i in range(64):
            lamp.shared.define(f'an.item.with.a.long.name{i}', about='x' * 200)
        a = self.host.shared('read', {})
        self.assertEqual(len(a['items']), 64)
        self.assertLess(len(json.dumps(a)), dm.MAX_ANSWER)

    def test_no_registry_says_so(self):
        mh.REGISTRY = os.path.join(self.t, 'nothing.sock')
        with self.assertRaises(dm.ToolError) as e:
            self.host.shared('read', {})
        self.assertEqual(e.exception.code, 'unavailable')
        self.assertEqual(self.host.shared_items(), {})
        self.host.relay_shared()


if __name__ == '__main__':
    unittest.main()
