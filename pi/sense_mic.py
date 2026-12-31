#!/usr/bin/env python3
"""
sense_mic: this Pi's mic, opened once and shared (0.26). Standard library only.

It runs as its own user (sense-mic) and reaches the home network only. The mic is one plugged into the Pi, or a remote
one (mic_remote.py) that this Pi is paired with: one at a time. It's open only while somebody listens. Sound goes from
the mic to the listeners in memory; nothing here writes it, and it leaves the Pi only as they allow: a module has its
own network rules, and live listening sends text.

Its socket takes one JSON line. The kernel says who is calling:

- a module that Kyle signed: {"op": "listen"}. It then gets frames until either side closes: a byte for the kind, four
  for the length (big-endian), then that many bytes. Kind 0 is JSON, the mic's state when it changes: {mic: "pi",
  "remote" or null, name, error (null while it works), hz (the most the mic itself records at, when known)}. Kind 1 is
  sound: 48 kHz, 16 bits, one channel. Modules find the socket's path in the registry, as tc.sense/mic.
- the screen helper: listen too, for live listening. With a remote mic only while its Live listening switch is on: people
  near it can't see this Pi's screen. And status, scan, set, pair, unpair.
- root: reset, which lets the remote go and forgets everything.
"""
import collections, json, os, socket, struct, subprocess, sys, threading, time

sys.path[:0] = [os.path.dirname(os.path.realpath(__file__)), '/usr/local/share/kyle-pi']
import device_module as dm, mic_cards, mic_remote
from mic_remote import JSON, SOUND, RemoteError

DIR = os.environ.get('SENSE_MIC_DIR', '/var/lib/sense-mic')
SOCKET = os.environ.get('SENSE_MIC_SOCKET', '/run/sense-mic/mic.sock')
REGISTRY = os.environ.get('DEVICE_REGISTRY_SOCKET', '/run/device-registry/registry.sock')
DEVICE = os.environ.get('KYLE_MIC_DEVICE') or None    # an ALSA device to use whatever else is plugged in
HELPER = 'kyle-helper'
RATE = 48000
CHUNK = RATE // 5 * 2     # 0.2 s
KEEP = 50                 # frames waiting for a listener that's slow: 10 s
LINGER = 5                # s the mic stays open after the last listener left
MAX_LISTENERS = 16
SCAN_EVERY = 600
FORGET_FREE = 3600        # s: a remote not heard this long leaves the list
HEARD = 1500              # s: the paired one counts as there this long after a scan heard it
SETTLE = 15               # s: "connecting" before "not answering"
ANYWAY = 120              # s: a second unpair within this drops a remote that isn't answering

log = dm.log


def frame(kind, body):
    return struct.pack('>BI', kind, len(body)) + body


class Kept:
    """What outlives a restart: {use: "pi" or "remote", live: bool, remote: {id, key, address, name} or {}}."""

    def __init__(self, folder):
        self.path = os.path.join(folder, 'mic.json')
        self.v = {'use': 'pi', 'live': False, 'remote': {}}
        got = self.read(self.path)
        if got is None:
            # Birds held the pairing before 0.26 (install.sh copies its file here, once): the same key, so the remote
            # notices nothing.
            old = self.read(os.path.join(folder, 'from-birds.json'))
            if old and self.good(old):
                self.v.update(use='remote' if old.get('on') else 'pi', remote={k: old[k] for k in ('id', 'key', 'address')} | {'name': str(old.get('name') or 'remote-mic')[:40]})
                log('sense-mic: took over the remote mic that birds was paired with')
            self.save()
            try:
                os.unlink(os.path.join(folder, 'from-birds.json'))
            except FileNotFoundError:
                pass
        else:
            remote = got.get('remote') if self.good(got.get('remote')) else {}
            self.v = {'use': 'remote' if remote and got.get('use') == 'remote' else 'pi', 'live': bool(remote) and got.get('live') is True, 'remote': remote}

    @staticmethod
    def read(path):
        try:
            with open(path) as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log('sense-mic:', os.path.basename(path), 'can\'t be read:', type(e).__name__)
            return {}

    @staticmethod
    def good(r):
        return isinstance(r, dict) and all(isinstance(r.get(k), str) and r[k] for k in ('id', 'key', 'address'))

    def save(self, **new):
        """Written before it counts."""
        v = {**self.v, **new}
        fd = os.open(self.path + '.part', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(v, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path + '.part', self.path)
        self.v = v


class Listener:
    """One that listens: what it's still to be sent. live: for an AI's live session."""

    def __init__(self, who, live):
        self.who, self.live = who, live
        self.waiting, self.more, self.over = collections.deque(), threading.Condition(), False

    def put(self, f):
        with self.more:
            if len(self.waiting) >= KEEP:   # the oldest sound goes; what's said about the mic stays
                i = next((i for i, x in enumerate(self.waiting) if x[0] == SOUND), 0)
                del self.waiting[i]
            self.waiting.append(f)
            self.more.notify()

    def end(self):
        with self.more:
            self.over = True
            self.more.notify()

    def send(self, conn):
        """Until it's over or the other side goes."""
        while True:
            with self.more:
                self.more.wait_for(lambda: self.waiting or self.over)
                f = self.waiting.popleft() if self.waiting else None
            if f is None:
                return
            conn.sendall(f)


class Mic:
    def __init__(self, folder=DIR, pick=mic_cards.pick, arecord=mic_cards.arecord, remote=mic_remote.Remote, ask=dm.call, signed=dm.signed_as, now=time.monotonic):
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.kept, self.pick, self.arecord, self.ask, self.signed, self.now = Kept(folder), pick, arecord, ask, signed, now
        self.remote = remote(self.kept.v['remote'], lambda r: self.kept.save(remote=r))
        self.lock = threading.RLock()         # what's chosen, and who listens
        self.changed = threading.Condition(self.lock)
        self.listeners = set()
        self.left_at = None                   # when the last listener left
        self.proc, self.stopping = None, False
        self.card = None                      # (name, hz) of the one plugged in
        self.said = {'mic': None, 'error': 'starting'}
        self.picked_at = now()
        self.found, self.scanning, self.scan_due = {}, threading.Lock(), threading.Event()
        self.failed_unpair = None
        self.published = None

    # -- which mic

    @property
    def on_remote(self):
        return self.kept.v['use'] == 'remote' and bool(self.remote.kept)

    def may_live(self):
        return not self.on_remote or self.kept.v['live']

    def there(self):
        """Whether there's a mic to listen with."""
        return self.on_remote or self.card is not None

    def look(self):
        """What's plugged in now."""
        card = (DEVICE, None) if DEVICE else self.pick()
        if card != self.card:
            log('sense-mic: this Pi\'s mic:', card[0] if card else 'none')
            self.card = card

    def publish(self):
        """tc.sense/mic, for the modules. Written only when it changes."""
        v = {'kind': 'sound', 'rate': RATE, 'bits': 16, 'channels': 1, 'socket': SOCKET, 'mic': 'remote' if self.on_remote else 'pi' if self.card else None, 'ready': self.there()}
        if v == self.published:
            return
        try:
            for a in ({'op': 'define', 'name': 'mic', 'level': 'signed', 'about': 'This Pi\'s mic, for modules that listen: where to connect for its sound, and whether there is one.'},
                      {'op': 'set', 'name': 'mic', 'value': v}):
                r = self.ask(REGISTRY, a, timeout=10)
                if not r.get('ok'):
                    raise dm.IPCError(r.get('code'), r.get('error'))
            self.published = v
        except dm.IPCError as e:
            log('sense-mic: the registry didn\'t take the mic\'s address:', e)

    # -- the sound: one source, handed to everyone who listens

    def sound(self, b):
        f = frame(SOUND, b)
        self.say(error=None)
        with self.lock:
            for l in self.listeners:
                l.put(f)

    def say(self, **what):
        """The mic's state, to everyone who listens, when it changes."""
        with self.lock:
            new = {**self.said, **what}
            if new == self.said:
                return
            self.said = new
            f = frame(JSON, json.dumps(new).encode())
            for l in self.listeners:
                l.put(f)

    def wanted(self):
        """Someone listens, or did a moment ago."""
        with self.lock:
            return not self.stopping and (bool(self.listeners) or (self.left_at is not None and self.now() - self.left_at < LINGER))

    def run(self):
        while not self.stopping:
            with self.changed:
                if not self.wanted():
                    self.said = {'mic': None, 'error': 'starting'}   # for the next who listens: the mic is closed now
                    self.changed.wait(1)
                    continue
                remote, card = self.on_remote, self.card
            began = self.now()
            if remote:
                self.say(mic='remote', name=self.remote.kept.get('name'), hz=None, error='connecting to the remote mic')
                why = self.remote.listen(self.sound, lambda e: self.say(error=e), wanted=lambda: self.wanted() and self.on_remote)
            elif card:
                self.say(mic='pi', name=card[0], hz=card[1], error='starting')
                why = self.record(card[0])
            else:
                self.say(mic=None, name=None, hz=None, error='no mic')
                why = None
            with self.changed:
                if remote == self.on_remote and self.wanted():
                    if why:
                        self.say(error=why)
                        log('sense-mic:', why)
                    self.changed.wait(1 if not why else 3 if self.now() - began < 60 else 0.5)

    def record(self, card):
        """The mic plugged in here, until it stops or is stopped. Why."""
        try:
            p = subprocess.Popen(self.arecord(card, RATE), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            return f'arecord won\'t start ({e.strerror})'
        with self.lock:
            self.proc = p
            if self.on_remote:    # chosen while it was starting
                p.terminate()
        while self.wanted():
            b = p.stdout.read(CHUNK)
            if len(b) < CHUNK:
                break
            self.sound(b)
        with self.lock:
            self.proc = None
        p.terminate()
        why = p.stderr.read().decode(errors='replace').strip().splitlines()
        p.stdout.close()
        p.stderr.close()
        p.wait()
        return why[-1][:160] if why else 'the mic stopped'

    def switch(self):
        """What's chosen changed: let go of what's open now, and end live listening where it isn't allowed any more."""
        with self.changed:
            self.picked_at = self.now()
            self.end_live()
            if self.proc:
                self.proc.terminate()
            self.changed.notify_all()
        if not self.on_remote or not self.remote.connected_at:
            self.remote.hang_up()

    def tend(self):
        """Every few seconds: what's plugged in, and where the modules find it."""
        while not self.stopping:
            try:
                self.look()
                self.publish()
            except Exception as e:
                log('sense-mic:', type(e).__name__, str(e)[:160])
            with self.changed:
                self.changed.notify_all()   # a mic plugged in: run() tries it
            time.sleep(3)

    # -- remotes on the network

    def scan(self):
        with self.scanning:
            try:
                near = self.remote.nearby()
            except RemoteError as e:
                log('sense-mic: looking for remote mics:', e)
                near = []
            t = self.now()
            with self.lock:
                self.found.update({x['id']: {**x, 'heard': t} for x in near})
                self.found = {k: x for k, x in self.found.items() if t - x['heard'] < FORGET_FREE}

    def scans(self):
        while not self.stopping:
            self.scan()
            self.scan_due.wait(SCAN_EVERY)
            self.scan_due.clear()

    def remotes(self):
        """The remotes heard, without the paired one: [{id, name, offers, state: free or taken}]."""
        mine = self.remote.kept.get('id')
        return [{'id': i, 'name': x['name'], 'offers': x['offers'], 'state': 'free' if x['state'] != 'taken' else 'taken'}
                for i, x in sorted(self.found.items()) if i != mine]

    def remote_state(self):
        """The paired one's: connected, mic_failed, connecting, ready (not in use) or silent."""
        if self.remote.connected_at:
            return 'mic_failed' if self.remote.about.get('mic_error') else 'connected'
        if self.on_remote and self.listeners:
            return 'connecting' if self.now() - self.picked_at < SETTLE else 'silent'
        heard = self.found.get(self.remote.kept.get('id'), {}).get('heard')
        return 'ready' if heard is not None and self.now() - heard < HEARD else 'connecting' if self.now() - self.picked_at < SETTLE else 'silent'

    # -- what the helper asks

    def status(self, a=None):
        with self.lock:
            r = self.remote.kept
            active = bool(self.listeners)
            return {'use': 'remote' if self.on_remote else 'pi', 'there': self.there(), 'live_ok': self.there() and self.may_live(), 'live': self.kept.v['live'],
                    'plugged_in': self.card and self.card[0], 'error': self.said.get('error') if active else None,
                    'remote': {'id': r['id'], 'name': r.get('name') or 'remote-mic', 'state': self.remote_state(), **self.remote.health()} if r else None,
                    'remotes': self.remotes(), 'listeners': sorted(l.who for l in self.listeners)}

    def op_scan(self, a):
        if a.get('wait'):
            self.scan()
        else:
            self.scan_due.set()
        return self.status()

    def op_set(self, a):
        """use: "pi" or "remote"; live: whether live listening may use the remote."""
        with self.lock:
            use, live = a.get('use'), a.get('live')
            if use not in (None, 'pi', 'remote') or not (live is None or isinstance(live, bool)) or (use is None and live is None):
                raise dm.IPCError('bad_args', 'use is pi or remote; live is true or false.')
            if (use == 'remote' or live is not None) and not self.remote.kept:
                raise dm.IPCError('not_paired', 'This Pi isn\'t paired with a remote mic.')
            if use == 'pi' and self.on_remote and not self.card:
                raise dm.IPCError('failed', 'No mic is plugged into this Pi, so it stays on the remote.')
            new = {**({'use': use} if use else {}), **({'live': live} if live is not None else {})}
            if any(self.kept.v[k] != v for k, v in new.items()):
                moved = use is not None and self.kept.v['use'] != use
                self.kept.save(**new)
                if moved or live is False:
                    self.switch() if moved else self.end_live()
        self.publish()
        return self.status()

    def end_live(self):
        """Live listening ends where it isn't allowed; the modules hear on."""
        with self.lock:
            if self.may_live():
                return
            for l in [l for l in self.listeners if l.live]:
                l.put(frame(JSON, json.dumps({'ended': 'Live listening is off for the remote mic.'}).encode()))
                l.end()

    def op_pair(self, a):
        want = a.get('id')
        if not isinstance(want, str) or not want:
            raise dm.IPCError('bad_args', 'id is the remote mic\'s.')
        if self.remote.kept and self.remote.kept['id'] != want:
            raise dm.IPCError('failed', 'This Pi is already paired with a remote mic. Unpair that one first.')
        x = self.found.get(want)
        for again in (False, True):
            if not x or again:
                self.scan()
                x = self.found.get(want)
            if not x:
                raise dm.IPCError('failed', 'That remote mic isn\'t answering. It has to be on, and on the same network as this Pi.')
            try:
                self.remote.claim(x['address'], want)
                break
            except RemoteError as e:
                if again or e.code == 'taken':
                    if e.code == 'taken':
                        x['state'] = 'taken'
                    raise dm.IPCError('failed', str(e))
        with self.lock:
            x['state'] = 'yours'
            self.kept.save(use='remote', live=False)
        log('sense-mic: paired with', self.remote.kept['name'])
        self.switch()
        self.publish()
        return self.status()

    def op_unpair(self, a):
        """Give it back. One that isn't answering is dropped at the second asking: it still thinks it's ours then."""
        k = self.remote.kept
        if not k:
            raise dm.IPCError('not_paired', 'This Pi isn\'t paired with a remote mic.')
        note = None
        try:
            self.remote.release()
        except RemoteError as e:
            last, self.failed_unpair = self.failed_unpair, (k['id'], self.now())
            if not last or last[0] != k['id'] or self.now() - last[1] > ANYWAY:
                raise dm.IPCError('failed', 'It isn\'t answering, so it can\'t be freed for another Pi. Turn it on and try again. Or unpair it again now to forget it here: '
                                  'its card then has to be written again before anything can pair with it.')
            log('sense-mic: forgot the remote without reaching it:', e)
            self.remote.keep({})
            note = 'Forgotten here. Its card has to be written again before it can be paired.'
        with self.lock:
            self.failed_unpair = None
            self.kept.save(use='pi', live=False)
            if k['id'] in self.found:
                if note:
                    del self.found[k['id']]
                else:
                    self.found[k['id']]['state'] = 'free'
        log('sense-mic: unpaired')
        self.switch()
        self.publish()
        return {**self.status(), **({'note': note} if note else {})}

    def op_reset(self, a):
        if self.remote.kept:
            try:
                self.remote.release()
                freed = True
            except RemoteError as e:
                log('sense-mic: the remote couldn\'t be freed:', e)
                self.remote.keep({})
                freed = False
        else:
            freed = None
        self.kept.save(use='pi', live=False, remote={})
        self.switch()
        return {'freed': freed}

    # -- the socket

    OPS = {'status': status, 'scan': op_scan, 'set': op_set, 'pair': op_pair, 'unpair': op_unpair}

    def may(self, user, op):
        if user == 'root':
            return op in ('reset', 'status')
        if user == HELPER:
            return op == 'listen' or op in self.OPS
        if (user or '').startswith('dm-') and op == 'listen':
            return (self.signed(user[3:]) or {}).get('by') in dm.SIGNERS_OF
        return False

    def caller(self, conn):
        with conn:
            try:
                conn.settimeout(10)
                user = dm.peer_user(conn)
                msg = dm._read_line(conn)
                op = msg.get('op') if isinstance(msg, dict) else None
                if not self.may(user, op):
                    log('sense-mic: refused', user, str(op)[:20])
                    return conn.sendall(json.dumps({'ok': False, 'code': 'not_allowed', 'error': 'The mic is for modules that Kyle signed.'}).encode() + b'\n')
                if op == 'listen':
                    return self.listen(conn, user)
                conn.settimeout(None)
                try:
                    out = {'ok': True, 'value': self.op_reset(msg) if op == 'reset' else self.OPS[op](self, msg)}
                except dm.IPCError as e:
                    out = {'ok': False, 'code': e.code, 'error': str(e)}
                conn.sendall(json.dumps(out).encode() + b'\n')
            except (dm.IPCError, OSError, ValueError):
                pass
            except Exception as e:
                log('sense-mic:', type(e).__name__, str(e)[:160])

    def listen(self, conn, user):
        l = Listener('live' if user == HELPER else user[3:], user == HELPER)
        with self.changed:
            why = 'Live listening is off for the remote mic.' if l.live and not self.may_live() else 'Too many are listening.' if len(self.listeners) >= MAX_LISTENERS else None
            if why:
                return conn.sendall(frame(JSON, json.dumps({'ended': why}).encode()))
            l.put(frame(JSON, json.dumps(self.said).encode()))
            self.listeners.add(l)
            self.changed.notify_all()
        log('sense-mic:', l.who, 'listens')

        def gone():
            # It sends nothing more: this returns when it leaves, sound or not.
            try:
                conn.recv(1)
            except OSError:
                pass
            l.end()
        conn.settimeout(None)
        threading.Thread(target=gone, daemon=True).start()
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack('ll', 15, 0))   # one that stopped reading
            l.send(conn)
        finally:
            with self.changed:
                self.listeners.discard(l)
                if not self.listeners:
                    self.left_at = self.now()
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            log('sense-mic:', l.who, 'left')

    def serve(self, path=SOCKET):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        os.chmod(path, 0o666)   # anyone may ask; the kernel says who they are
        s.listen(16)
        for target in (self.run, self.tend, self.scans):
            threading.Thread(target=target, daemon=True).start()
        while True:
            conn, _ = s.accept()
            threading.Thread(target=self.caller, args=(conn,), daemon=True).start()

    def stop(self):
        self.stopping = True
        self.switch()


if __name__ == '__main__':
    os.umask(0o077)
    m = Mic()
    log('sense-mic: using', 'the remote mic' if m.on_remote else 'this Pi\'s mic')
    m.serve()
