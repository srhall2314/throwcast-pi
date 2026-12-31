"""The helper's side of the Pi's mic (sense.mic, the Mic settings, what Kyle is told) against the real mic service and the
real remote program. Run: python3 -m unittest discover -s remote/test"""
import importlib.machinery, importlib.util, json, os, tempfile, unittest
from unittest import mock

import test_remote as T

os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_mic', os.path.join(T.HERE, '..', '..', 'pi', 'kyle-pi-helper.py'))
h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_mic', loader))
loader.exec_module(h)
h.log = lambda *a: None


class HelperMic(T.Base):
    def setUp(self):
        super().setUp()
        self.pi()
        self.user = 'kyle-helper'
        self.mic = h.SharedMic(self.m.path)
        self.mic.FRESH = 0
        self.settings = h.Settings(host=mock.Mock(settings=lambda: [], names=lambda: []))
        for name, v in (('shared_mic', self.mic), ('feeds_installed', lambda: True), ('publish_installed', lambda: False)):
            p = mock.patch.object(h, name, v)
            p.start()
            self.addCleanup(p.stop)

    def refused(self, do, words, code=None):
        with self.assertRaises(h.AppError) as e:
            do()
        self.assertIn(words, str(e.exception))

    def test_the_ai_finds_pairs_and_unpairs(self):
        v = self.mic.tool({})
        self.assertEqual((v['in_use'], v['plugged_in'], v['nearby']), (None, False, [{'id': self.id()[:16], 'name': v['nearby'][0]['name'], 'state': 'free'}]))
        v = self.mic.tool({'pair': self.id()[:16]})
        self.assertEqual((v['in_use'], v['remote']['live_listening'], v['nearby']), ('remote', False, []))
        self.assertIn('Live listening is off', v['note'])
        self.assertFalse(self.mic.usable())
        self.assertEqual(h.own_streams(), [])      # Kyle isn't told it can hear
        self.assertTrue(self.mic.tool({'live_listening': True})['remote']['live_listening'])
        self.assertEqual([s['name'] for s in h.own_streams()], ['transcript'])
        self.refused(lambda: self.mic.tool({'unpair': True, 'use': 'pi'}), 'by themselves')
        self.assertNotIn('remote', self.mic.tool({'unpair': True}))
        self.refused(lambda: self.mic.tool({'pair': 'nope'}), 'doesn\'t hear')
        self.refused(lambda: self.mic.tool({'use': 'remote'}), 'isn\'t paired')

    def test_the_rows_grow_with_what_is_there(self):
        keys = lambda: [i.get('key') or i['action'] for i in self.mic.settings()]
        self.net.clear()
        self.assertTrue(T.wait(lambda: self.m.found) and not self.m.remote.kept)
        self.m.found.clear()
        self.assertEqual(keys(), [])
        self.net['192.168.1.20'] = self.port
        self.ok('scan', wait=True)
        self.assertEqual(keys(), ['mic', 'remote'])
        v = self.settings.run('set', {'module': 'sense', 'key': 'mic', 'value': 'remote'})   # the first tap pairs the one there is
        self.assertEqual((v['mic'], v['live'], keys()), ('remote', False, ['mic', 'remote', 'live', 'unpair']))
        self.assertTrue(self.settings.run('set', {'module': 'sense', 'key': 'live', 'value': True})['live'])
        self.refused(lambda: self.settings.run('set', {'module': 'sense', 'key': 'live', 'value': 1}), 'on or off')
        self.refused(lambda: self.settings.run('set', {'module': 'sense', 'key': 'remote', 'value': 'x'}), 'one of the mic\'s')
        self.assertEqual(self.settings.run('press', {'module': 'sense', 'action': 'unpair'})['remote'], 'None paired')

    def test_from_the_website(self):
        self.ok('scan', wait=True)
        self.assertEqual([x['state'] for x in self.mic.seen()], ['free'])
        self.assertEqual(self.settings.remote('press', {'module': 'sense', 'action': 'pair', 'value': self.id()}), {})
        self.assertEqual([(x['id'], x['state'], x['answers']) for x in self.mic.seen()], [(self.id(), 'yours', True)])
        self.net.clear()
        self.refused(lambda: self.settings.remote('press', {'module': 'sense', 'action': 'unpair'}), 'isn\'t answering')
        self.assertIn('written again', self.settings.remote('press', {'module': 'sense', 'action': 'unpair'})['note'])
        self.refused(lambda: self.settings.remote('press', {'module': 'sense', 'action': 'pair', 'value': None}), 'id is')

    def test_what_kyle_is_told_has_no_secret(self):
        self.ok('scan', wait=True)
        self.ok('pair', id=self.id())
        with mock.patch.object(h, 'modules', mock.Mock(scanned=True, entries=lambda x: [], shared_items=lambda: [])), mock.patch.object(h, 'has_screen', lambda: False):
            m = h.modules_message()
        sense = next(x for x in m['modules'] if x['name'] == 'sense')
        self.assertEqual(([t['name'] for t in sense['tools']], len(sense['remotes'])), (['sense.mic'], 1))
        self.assertNotIn(self.m.remote.kept['key'], json.dumps(m))
        self.assertNotIn('192.168.1.20', json.dumps(m))

    def test_a_page_never_chooses_the_mic(self):
        self.assertEqual([h.allowed(k, 'sense', 'mic') for k in ('base', 'screen', 'settings', None)], [True, False, False, False])

    def test_a_service_that_is_down(self):
        self.mic.path += '.gone'
        self.assertEqual((self.mic.usable(), self.mic.seen(), self.mic.settings()), (False, [], []))
        self.refused(lambda: self.mic.tool({}), 'isn\'t answering')


if __name__ == '__main__':
    unittest.main()
