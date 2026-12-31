"""The remote mic's program and the Pi's mic service (pi/sense_mic.py) against each other, over a real TLS line and real
sockets on this machine: pairing, sound to several listeners, who may listen, a broken line, a stranger. No mic, no avahi.
Run: python3 -m unittest discover -s remote/test"""
import array, importlib.util, json, math, os, shutil, socket, stat, struct, sys, tempfile, threading, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..', '..', 'pi')]
import device_module as dm, device_registry, mic_cards, mic_remote as O, sense_mic as S

spec = importlib.util.spec_from_file_location('bird_remote', os.path.join(HERE, '..', 'bird-remote.py'))
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)
R.log = dm.log = S.log = lambda *a: None
def tone(step):
    return [sys.executable, '-c', f'''
import sys, time, array, math
n = 0
while True:
    sys.stdout.buffer.write(array.array("h", (int(9000 * math.sin(k * {step})) for k in range(n, n + 4800))).tobytes()); sys.stdout.flush()
    n += 4800; time.sleep(.02)
''']
FAR, NEAR = tone(.3), tone(.05)     # the remote's sound, and the plugged-in mic's


def crossings(b):
    x = array.array('h', b)
    return sum(1 for i in range(1, len(x)) if (x[i - 1] < 0) != (x[i] < 0)) / len(x) * math.pi


def wait(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class Ear:
    """One that listens to the service, as `user`."""

    def __init__(self, test, user):
        self.said, self.sound, self.closed, self.user = [], b'', False, user
        self.s = test.connect(user)
        self.s.sendall(b'{"op": "listen"}\n')
        threading.Thread(target=self.run, daemon=True).start()
        test.addCleanup(self.leave)

    def run(self):
        f = self.s.makefile('rb')
        while True:
            try:
                h = f.read(5)
            except OSError:
                h = b''
            if len(h) < 5 or h[:1] == b'{':
                self.closed = True
                return
            kind, n = struct.unpack('>BI', h)
            b = f.read(n)
            if kind == S.SOUND:
                self.sound = (self.sound + b)[-19200:]
            else:
                self.said.append(json.loads(b))

    def hears(self, step):
        self.sound = b''
        return wait(lambda: len(self.sound) >= 9600 and abs(crossings(self.sound[-9600:]) - step) < .02)

    def leave(self):
        try:
            self.s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.card, self.command = 'Mic', FAR
        self.plugged, self.opened = None, []
        self.remote, self.port = self.start('remote')
        self.net = {'192.168.1.20': self.port}
        self.by = {'birds': 'kyle', 'theirs': 'reviewed', 'homemade': 'none'}
        self.registry = device_registry.Registry(os.path.join(self.dir, 'reg'), signed=lambda n: {'by': self.by.get(n, 'none')}, log=lambda *a: None)
        self.user, self.gate = None, threading.Lock()
        p = mock.patch.object(dm, 'peer_user', lambda conn: self.user)
        p.start()
        self.addCleanup(p.stop)

    def start(self, name):
        folder = os.path.join(self.dir, name)
        os.makedirs(folder, exist_ok=True)
        r = R.Remote(folder, talk=lambda s: R.Talk(s, command=lambda c, rate: self.command, card=lambda: self.card))
        got = []
        threading.Thread(target=r.serve, args=(0, got.append), daemon=True).start()
        self.assertTrue(wait(lambda: got))
        self.addCleanup(r.hang_up)
        return r, got[0]

    def link(self, kept=None, saved=None):
        """A Pi's end of the line, without the service. Its network: address -> port."""
        def line(address, pin=None):
            if address not in self.net:
                raise O.RemoteError('offline', 'nothing there')
            return O.Line('127.0.0.1', pin, port=self.net[address])
        return O.Remote(kept or {}, saved or (lambda k: None), find=lambda: list(self.net), line=line)

    def arecord(self, card, rate):
        self.opened.append(card)
        return NEAR

    def pi(self, name='pi'):
        """A Pi's mic service, on a socket."""
        folder = os.path.join(self.dir, name)
        def ask(path, msg, timeout=0):
            return self.registry.handle(msg, [], 'sense-mic')
        m = S.Mic(folder, pick=lambda: self.plugged, arecord=self.arecord, remote=self.link, ask=ask, signed=lambda n: {'by': self.by.get(n, 'none')})
        m.path = os.path.join(self.dir, name + '.sock')
        threading.Thread(target=m.serve, args=(m.path,), daemon=True).start()
        self.addCleanup(m.stop)
        self.assertTrue(wait(lambda: os.path.exists(m.path) and m.published and m.found.keys() | {1}))
        self.m = m
        return m

    def connect(self, user):
        with self.gate:
            self.user = user
            real, seen = dm._read_line, threading.Event()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self.m.path)
            time.sleep(.05)    # the service has asked who it is
            return s

    def ask(self, op, user='kyle-helper', **a):
        s = self.connect(user)
        with s:
            s.sendall(json.dumps({'op': op, **a}).encode() + b'\n')
            return json.loads(s.makefile('rb').readline())

    def ok(self, op, **a):
        r = self.ask(op, **a)
        self.assertTrue(r['ok'], r)
        return r['value']

    def id(self, port=None):
        l = O.Line('127.0.0.1', port=port or self.port)
        l.close()
        return l.id


class Line(Base):
    def test_first_come_and_kept_through_a_restart(self):
        a, b = self.link(), self.link()
        self.assertEqual([(x['state'], x['offers']) for x in a.nearby()], [('free', ['sound'])])
        a.claim('192.168.1.20', self.id())
        self.assertEqual([x['state'] for x in a.nearby()], ['yours'])
        self.assertEqual([x['state'] for x in b.nearby()], ['taken'])
        with self.assertRaises(O.RemoteError) as e:
            b.claim('192.168.1.20', self.id())
        self.assertEqual((e.exception.code, b.kept), ('taken', {}))
        r, port = self.start('remote')   # the same card, started again
        self.assertEqual(r.home.claimed(), self.remote.home.claimed())
        a.release()
        b.claim('192.168.1.20', self.id())

    def test_one_that_lists_nothing_offers_sound(self):
        with mock.patch.object(R, 'OFFERS', None):
            self.assertEqual(self.link().nearby()[0]['offers'], ['sound'])

    def test_only_hashes_and_private_files_on_the_card(self):
        a = self.link()
        a.claim('192.168.1.20', self.id())
        self.assertEqual(stat.S_IMODE(os.stat(self.remote.home.key).st_mode), 0o600)
        self.assertNotIn(a.kept['key'], self.remote.home.claimed())

    def test_the_key_never_goes_to_another_certificate(self):
        a = self.link()
        a.claim('192.168.1.20', self.id())
        other, port = self.start('other')
        heard = []
        other.answer = lambda sock: heard.append(sock.recv(1024))
        self.net['192.168.1.20'] = port
        for do in (a.reach, lambda: self.link().claim('192.168.1.20', self.id())):
            with self.assertRaises(O.RemoteError) as e:
                do()
            self.assertEqual(e.exception.code, 'refused')
        time.sleep(0.2)
        self.assertEqual([h for h in heard if h], [])

    def test_only_the_home_network(self):
        for a, ok in (('192.168.1.60', True), ('10.1.2.3', True), ('172.20.0.9', True), ('127.0.0.1', True),
                      ('172.32.0.1', False), ('203.0.113.1', False), ('8.8.8.8', False)):
            self.assertEqual(R.at_home(a), ok, a)

    def test_no_sound_without_the_key(self):
        a = self.link()
        for want in ('refused', 'taken'):
            l = O.Line('127.0.0.1', port=self.port)
            with self.assertRaises(O.RemoteError) as e:
                l.ask(op='listen', key='0' * 64)
            l.close()
            self.assertEqual(e.exception.code, want)
            a.claim('192.168.1.20', self.id())
        self.assertIsNone(self.remote.talking)

    def test_nonsense_and_plain_connections_do_no_harm(self):
        for junk in (b'GET / HTTP/1.1\r\n\r\n', b'\x00' * 2000):
            with socket.create_connection(('127.0.0.1', self.port)) as s:
                s.sendall(junk)
        for junk in (b'[]\n', b'nope\n', b'{"op":"claim","key":5}\n', b'{"op":"claim","key":"../x"}\n', b'x' * 3000):
            l = O.Line('127.0.0.1', port=self.port)
            l.sock.sendall(junk)
            l.close()
        self.assertEqual([x['state'] for x in self.link().nearby()], ['free'])

    def test_a_newer_line_replaces_an_older_one(self):
        o = self.link()
        o.claim('192.168.1.20', self.id())
        first, second = o.reach(), None
        first.ask(op='listen', key=o.kept['key'])
        second = o.reach()
        second.ask(op='listen', key=o.kept['key'])
        with self.assertRaises(O.RemoteError):
            while True:
                first.frame()
        self.assertIn(second.frame()[0], (O.JSON, O.SOUND))
        second.close()

    def test_a_stalled_network_keeps_the_newest(self):
        t = R.Talk(None)
        for i in range(R.KEEP + 5):
            t.put(i)
        self.assertEqual((t.lost, t.waiting[0], t.waiting[-1]), (5, 5, R.KEEP + 4))
        self.assertEqual(t.about()['lost_s'], 1.0)

    def test_both_names_are_asked_for_and_known(self):
        for n in O.SERVICES:
            self.assertIn(O.label(n), O.question(n))
        self.assertEqual(O.label('_bird-mic._tcp.local'), b'\x09_bird-mic\x04_tcp')


class Listening(Base):
    def test_one_mic_opened_once_for_all_who_listen(self):
        self.plugged = ('USB', 48000)
        self.pi()
        birds, live = Ear(self, 'dm-birds'), Ear(self, 'kyle-helper')
        self.assertTrue(birds.hears(.05) and live.hears(.05))
        self.assertEqual(self.opened, ['USB'])
        self.assertEqual(birds.said[-1], {'mic': 'pi', 'name': 'USB', 'hz': 48000, 'error': None})
        self.assertEqual(self.ok('status')['listeners'], ['birds', 'live'])
        live.leave()   # muted, say: birds hears on
        self.assertTrue(wait(lambda: self.ok('status')['listeners'] == ['birds']))
        self.assertTrue(birds.hears(.05))
        with mock.patch.object(S, 'LINGER', .2):
            birds.leave()
            self.assertTrue(wait(lambda: self.m.proc is None and not self.m.wanted()))   # nobody listens: the mic is closed
        self.assertEqual(self.opened, ['USB'])

    def test_one_that_comes_back_at_once_is_told_which_mic_it_is(self):
        self.plugged = ('USB', 48000)
        self.pi()
        birds = Ear(self, 'dm-birds')
        self.assertTrue(birds.hears(.05))
        birds.leave()   # it restarts, within LINGER: the mic stays open
        self.assertTrue(wait(lambda: self.ok('status')['listeners'] == []))
        birds = Ear(self, 'dm-birds')
        self.assertTrue(birds.hears(.05))
        self.assertEqual(self.opened, ['USB'])
        self.assertEqual(birds.said[-1], {'mic': 'pi', 'name': 'USB', 'hz': 48000, 'error': None})

    def test_only_modules_kyle_signed_and_the_helper(self):
        self.plugged = ('USB', 48000)
        self.pi()
        self.assertTrue(Ear(self, 'dm-theirs').hears(.05))
        for user in ('dm-homemade', 'pi', 'kyle', None, 'dm-', 'root'):
            e = Ear(self, user)
            self.assertTrue(wait(lambda: e.closed), user)
            self.assertEqual((e.said, e.sound), ([], b''), user)
        for user, op in (('dm-birds', 'status'), ('dm-birds', 'unpair'), ('kyle-helper', 'reset'), ('root', 'pair'), ('kyle-helper', 'serve')):
            self.assertEqual(self.ask(op, user=user)['code'], 'not_allowed', (user, op))

    def test_no_mic_then_one_is_plugged_in(self):
        self.pi()
        self.assertEqual(self.registry.handle({'op': 'get', 'name': 'tc.sense/mic'}, [], 'dm-birds')['value']['value']['ready'], False)
        e = Ear(self, 'dm-birds')
        self.assertTrue(wait(lambda: e.said and e.said[-1].get('error') == 'no mic'))
        self.plugged = ('USB', 16000)
        self.assertTrue(e.hears(.05))
        self.assertEqual(e.said[-1]['hz'], 16000)
        got = self.registry.handle({'op': 'get', 'name': 'tc.sense/mic'}, [], 'dm-birds')['value']['value']
        self.assertEqual((got['ready'], got['mic'], got['rate']), (True, 'pi', 48000))
        self.assertIsNone(self.registry.handle({'op': 'get', 'name': 'tc.sense/mic'}, [], 'dm-homemade')['value']['value'])

    def test_the_address_is_the_pis_own(self):
        self.pi()
        for op in ('ai.write', 'ai.delete'):
            with self.assertRaises(dm.IPCError):
                self.registry.handle({'op': op, 'name': 'tc.sense/mic', 'value': {}}, [], 'kyle-helper')
        with self.assertRaises(dm.IPCError):
            self.registry.handle({'op': 'set', 'name': 'tc.sense/mic', 'value': {}}, [], 'dm-birds')

    def test_a_slow_listener_loses_the_oldest_sound_only(self):
        l = S.Listener('birds', False)
        l.put(S.frame(S.JSON, b'{}'))
        for i in range(S.KEEP + 5):
            l.put(S.frame(S.SOUND, bytes([i])))
        self.assertEqual((len(l.waiting), l.waiting[0][0], l.waiting[1][-1], l.waiting[-1][-1]), (S.KEEP, S.JSON, 6, S.KEEP + 4))


class Pairing(Base):
    def pair(self):
        self.pi()
        self.ok('scan', wait=True)
        return self.ok('pair', id=self.id())

    def test_pair_listen_switch_and_unpair(self):
        self.pi()
        v = self.ok('scan', wait=True)
        self.assertEqual(([(x['id'], x['state']) for x in v['remotes']], v['there']), ([(self.id(), 'free')], False))
        v = self.ok('pair', id=self.id())
        self.assertEqual((v['use'], v['live'], v['live_ok'], v['there'], v['remotes']), ('remote', False, False, True, []))
        self.assertEqual(stat.S_IMODE(os.stat(self.m.kept.path).st_mode), 0o600)
        self.assertNotIn(self.m.remote.kept['key'], json.dumps(self.ok('status')))
        birds = Ear(self, 'dm-birds')
        self.assertTrue(birds.hears(.3))
        self.assertEqual(self.ok('status')['remote']['state'], 'connected')
        self.assertIn('stays on the remote', self.ask('set', use='pi')['error'])   # a stray tap mustn't leave it deaf
        self.plugged = ('USB', 48000)
        self.assertTrue(wait(lambda: self.m.card))
        self.ok('set', use='pi')
        self.assertTrue(birds.hears(.05))
        self.assertTrue(wait(lambda: self.remote.talking.over))   # the remote's mic is closed
        self.assertEqual(self.ok('status')['remote']['state'], 'ready')
        self.ok('set', use='remote')
        self.assertTrue(birds.hears(.3))
        v = self.ok('unpair')
        self.assertEqual((v['use'], v['remote'], [x['state'] for x in v['remotes']]), ('pi', None, ['free']))
        self.assertEqual(self.remote.home.claimed(), '')
        self.assertTrue(birds.hears(.05))

    def test_live_listening_is_off_until_its_switched_on(self):
        self.pair()
        birds, live = Ear(self, 'dm-birds'), Ear(self, 'kyle-helper')
        self.assertTrue(wait(lambda: live.closed))
        self.assertEqual((live.sound, live.said), (b'', [{'ended': 'Live listening is off for the remote mic.'}]))
        self.assertTrue(birds.hears(.3))
        self.assertTrue(self.ok('set', live=True)['live_ok'])
        live = Ear(self, 'kyle-helper')
        self.assertTrue(live.hears(.3))
        self.ok('set', live=False)      # in the middle of a session
        self.assertTrue(wait(lambda: live.closed))
        self.assertEqual(self.remote.talking.over, False)
        self.assertTrue(birds.hears(.3))
        self.ok('set', live=True)       # another pairing starts with it off
        self.ok('unpair')
        self.assertFalse(self.ok('pair', id=self.id())['live'])

    def test_choosing_the_remote_ends_live_listening(self):
        self.plugged = ('USB', 48000)
        self.pair()
        self.assertTrue(wait(lambda: self.m.card))
        self.ok('set', use='pi')
        live = Ear(self, 'kyle-helper')
        self.assertTrue(live.hears(.05))
        self.ok('set', use='remote')
        self.assertTrue(wait(lambda: live.closed))
        self.assertFalse(abs(crossings(live.sound[-9600:]) - .3) < .02)

    def test_the_pairing_birds_had_moves_by_itself(self):
        old = self.link()
        old.claim('192.168.1.20', self.id())
        os.makedirs(os.path.join(self.dir, 'pi'))
        with open(os.path.join(self.dir, 'pi', 'from-birds.json'), 'w') as f:
            json.dump({**old.kept, 'on': True}, f)
        self.pi()
        self.assertEqual(os.listdir(os.path.join(self.dir, 'pi')), ['mic.json'])
        v = self.ok('status')
        self.assertEqual((v['use'], v['remote']['id'], v['live']), ('remote', self.id(), False))
        self.assertTrue(Ear(self, 'dm-birds').hears(.3))
        again = S.Kept(os.path.join(self.dir, 'pi'))
        self.assertEqual((again.v['use'], again.v['remote']['key']), ('remote', old.kept['key']))

    def test_two_pis_and_one_remote(self):
        one = self.pi('one')
        two = self.pi('two')
        two.scan()
        self.m = one
        self.ok('pair', id=self.id())
        self.m = two
        self.assertIn('Another Pi has it', self.ask('pair', id=self.id())['error'])
        self.assertEqual([x['state'] for x in self.ok('scan', wait=True)['remotes']], ['taken'])
        self.m = one
        self.ok('unpair')
        self.m = two
        self.assertEqual(self.ok('pair', id=self.id())['use'], 'remote')

    def test_one_at_a_time(self):
        self.pair()
        self.net['192.168.1.21'] = self.start('second')[1]
        self.assertEqual([x['state'] for x in self.ok('scan', wait=True)['remotes']], ['free'])
        self.assertIn('Unpair that one first', self.ask('pair', id=self.id(self.net['192.168.1.21']))['error'])

    def test_a_remote_that_is_gone_can_be_forgotten(self):
        self.pair()
        self.net.clear()
        self.assertIn('isn\'t answering', self.ask('unpair')['error'])
        self.assertIsNotNone(self.ok('status')['remote'])
        v = self.ok('unpair')
        self.assertIsNone(v['remote'])
        self.assertIn('written again', v['note'])

    def test_a_reset_frees_it(self):
        self.pair()
        self.assertEqual(self.ask('reset', user='root')['value'], {'freed': True})
        self.assertEqual(self.remote.home.claimed(), '')
        self.assertEqual(self.m.kept.v, {'use': 'pi', 'live': False, 'remote': {}})

    def test_comes_back_at_a_new_address(self):
        self.pair()
        e = Ear(self, 'dm-birds')
        self.assertTrue(e.hears(.3))
        self.net.clear()
        self.net['192.168.1.33'] = self.port
        self.m.remote.hang_up()
        self.assertTrue(wait(lambda: self.m.remote.kept['address'] == '192.168.1.33'))
        self.assertTrue(e.hears(.3))
        self.assertEqual(self.ok('status')['remote']['breaks'], 1)

    def test_no_mic_on_the_unit_is_said(self):
        self.card = None
        self.pair()
        say, R.SAY_S = R.SAY_S, 0.2
        self.addCleanup(setattr, R, 'SAY_S', say)
        e = Ear(self, 'dm-birds')
        self.assertTrue(wait(lambda: any('no USB mic' in str(x.get('error')) for x in e.said)))
        self.assertEqual(self.ok('status')['remote']['state'], 'mic_failed')

    def test_free_ones_leave_the_list_after_an_hour(self):
        self.pi()
        self.ok('scan', wait=True)
        self.net.clear()
        self.assertEqual(len(self.ok('scan', wait=True)['remotes']), 1)
        for x in self.m.found.values():
            x['heard'] -= S.FORGET_FREE
        self.assertEqual(self.ok('scan', wait=True)['remotes'], [])

    def test_what_it_refuses(self):
        self.pi()
        for op, a, code in (('set', {'use': 'car'}, 'bad_args'), ('set', {}, 'bad_args'), ('set', {'live': 1}, 'bad_args'), ('set', {'use': 'remote'}, 'not_paired'),
                            ('set', {'live': True}, 'not_paired'), ('unpair', {}, 'not_paired'), ('pair', {'id': 5}, 'bad_args'), ('pair', {'id': 'f' * 64}, 'failed')):
            self.assertEqual(self.ask(op, **a)['code'], code, (op, a))


class Cards(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def card_(self, n, name, rates=None, usb=True, records=True):
        d = os.path.join(self.dir, f'card{n}')
        os.makedirs(os.path.join(d, 'pcm0c' if records else 'pcm0p'))
        for f, text in (('id', name + '\n'),) + ((('stream0', f'Capture:\n    Rates: {rates}\n'),) if rates else ()) + ((('usbid', 'x'),) if usb else ()):
            with open(os.path.join(d, f), 'w') as h:
                h.write(text)

    def test_the_best_one(self):
        self.card_(0, 'HDMI', usb=False, records=False)
        self.assertIsNone(mic_cards.pick(self.dir))
        self.card_(1, 'HAT', usb=False)
        self.assertEqual(mic_cards.pick(self.dir), ('HAT', None))
        self.card_(2, 'Voice', '16000')      # a TV remote's
        self.assertEqual(mic_cards.pick(self.dir), ('Voice', 16000))
        self.card_(10, 'HIDMediak', '44100, 48000')
        self.assertEqual(mic_cards.pick(self.dir), ('HIDMediak', 48000))

    def test_an_alsa_device_by_hand(self):
        self.assertIn('plughw:2,0', mic_cards.arecord('plughw:2,0', 48000))
        self.assertIn('plughw:CARD=USB', mic_cards.arecord('USB', 48000))


if __name__ == '__main__':
    unittest.main()
