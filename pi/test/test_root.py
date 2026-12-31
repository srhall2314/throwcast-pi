"""Tests for kyle-pi-root: who may ask what, device modules (start, stop, their sandbox jobs).
Run: python3 -m unittest discover -s pi/test"""
import importlib.machinery, importlib.util, json, os, socket, subprocess, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(HERE, '..', file))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(m)
    m.log = lambda *a: None
    return m


MODULES = tempfile.mkdtemp()
os.environ['DEVICE_MODULES_DIR'] = MODULES
os.environ['DEVICE_SANDBOX_DIR'] = tempfile.mkdtemp()
os.environ['DEVICE_UNIT_DIR'] = tempfile.mkdtemp()
os.environ['DEVICE_MODULES_STATE'] = tempfile.mkdtemp()
r = load('root_modules', 'kyle-pi-root.py')
SLICER = os.path.join(tempfile.mkdtemp(), 'prusa-slicer')
open(SLICER, 'w').write('#!/bin/sh\n')
os.chmod(SLICER, 0o755)


def module(name='printer', **extra):
    d = os.path.join(MODULES, name)
    os.makedirs(d, exist_ok=True)
    m = {'contract': 1, 'name': name, 'version': '1.0.0', 'run': ['python3', 'main.py'], 'detect': {'usb': ['1a86:7523']},
         'needs': {'groups': ['dialout'], 'network': 'none'},
         'sandbox': {'slice': {'exec': SLICER, 'memory_mb': 1400, 'timeout_s': 900}}, **extra}
    json.dump(m, open(os.path.join(d, 'module.json'), 'w'))
    return d


module()
ARGS = ['--datadir', '/work/data', '--export-gcode', '--load', '/work/slice.ini', '--center', '110,110', '-o', '/work/out.gcode', '/work/model.stl']
FILES = [{'name': 'model.stl', 'mode': 'r'}, {'name': 'slice.ini', 'mode': 'r'}, {'name': 'out.gcode', 'mode': 'w'}]


class WhoMayAsk(unittest.TestCase):
    def test_a_module_may_only_ask_for_its_sandbox(self):
        for op in ('wifi.join', 'pi.reset', 'update.start', 'kiosk.restart', 'zone.set', 'modules.start'):
            with self.assertRaises(r.AppError) as e:
                r.handle({'op': op, 'args': {}}, [], 'dm-printer')
            self.assertEqual(e.exception.code, 'not_allowed', op)

    def test_others_get_nothing_and_the_screen_no_sandbox(self):
        with self.assertRaises(r.AppError) as e:
            r.handle({'op': 'sandbox'}, [], 'kyle-helper')
        self.assertEqual(e.exception.code, 'unknown')
        with self.assertRaises(r.AppError) as e:
            r.handle({'op': 'zone.set', 'args': {}}, [], 'pi')
        self.assertEqual(e.exception.code, 'not_allowed')
        with self.assertRaises(r.AppError):
            r.handle(['not', 'an', 'object'], [], 'kyle-helper')
        with self.assertRaises(r.AppError):
            r.handle({'op': 'zone.set', 'args': 'Europe/Paris'}, [], 'kyle-helper')

    def test_module_of(self):
        self.assertEqual(r.module_of('dm-printer'), 'printer')
        self.assertIsNone(r.module_of('kyle-helper'))
        self.assertIsNone(r.module_of('dm-../x'))


class Turn(unittest.TestCase):
    LIST = 'DSI-1 "Pi panel"\n  Enabled: yes\n  Modes:\n    720x1280 px, 60.0 Hz (preferred, current)\n  Transform: 90\nHDMI-A-1 "TV"\n  Enabled: no\n'

    def turn(self, *a, **k):
        sent = []
        v = r.turn_display(*a, wlr=lambda args: sent.append(args) or self.LIST, touch=lambda d: sent.append(['touch', d]), **k)
        return v, sent[1:]

    def test_turns_only_whats_on_and_saves_when_asked(self):
        self.assertEqual(self.turn(), ({'degrees': 90}, []))
        self.assertEqual(self.turn(270.0), ({'degrees': 270, 'was': 90}, [['--output', 'DSI-1', '--transform', '270'], ['touch', 270]]))
        self.assertEqual(self.turn(90)[1], [])
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, 'conf')
            with open(conf, 'w') as f:
                f.write('KYLE_SCREEN_URL=https://x\n# KYLE_ROTATE=90, 180 or 270\nKYLE_ROTATE=90\nKYLE_CURSOR=show\n')
            self.assertEqual(self.turn(0, save=True, conf=conf)[1], [['--output', 'DSI-1', '--transform', 'normal'], ['touch', 0]])
            with open(conf) as f:
                self.assertEqual(f.read(), 'KYLE_SCREEN_URL=https://x\n# KYLE_ROTATE=90, 180 or 270\nKYLE_CURSOR=show\nKYLE_ROTATE=0\n')
            self.assertEqual((os.stat(conf).st_mode & 0o777, os.listdir(d)), (0o644, ['conf']))

    def test_refused(self):
        for bad in (45, True, '90', -90):
            with self.assertRaises(r.AppError):
                self.turn(bad)
        with self.assertRaises(r.AppError):
            r.turn_display(90, wlr=lambda a: 'DSI-1 "x"\n  Enabled: no\n', touch=lambda d: None)
        with self.assertRaises(r.AppError):
            r.handle({'op': 'display.turn', 'args': {'degrees': 0}}, [], 'dm-printer')


class StartStop(unittest.TestCase):
    def run_(self, missing=()):
        calls = []
        def run(cmd, **k):
            calls.append(cmd)
            if cmd[:2] == ['id', 'dm-printer']:
                return subprocess.CompletedProcess(cmd, 1, b'', b'')
            if cmd[:2] == ['dpkg', '-s']:
                return subprocess.CompletedProcess(cmd, 1 if cmd[2] in missing else 0, b'', b'')
            return subprocess.CompletedProcess(cmd, 0, '', '')
        return run, calls

    def test_start_makes_its_user_dropin_and_starts_it(self):
        run, calls = self.run_()
        self.assertEqual(r.module_start('printer', run=run), {'state': 'started'})
        self.assertIn('useradd', calls[1])
        self.assertIn('dm-printer', calls[1])
        conf = open(os.path.join(os.environ['DEVICE_UNIT_DIR'], 'device-module@printer.service.d', 'needs.conf')).read()
        self.assertIn('SupplementaryGroups=kyle-pi', conf)
        self.assertIn('PrivateNetwork=yes', conf)
        self.assertEqual(calls[-1], ['systemctl', 'start', 'device-module@printer'])

    def test_no_network_lets_a_module_reach_this_pi_itself(self):
        # Finding 5 of the Dec 24 review: the kiosk's debugging port is on 127.0.0.1.
        import ipaddress
        for net in ('lan', 'internet'):
            conf = r.unit_dropin({'needs': {'groups': [], 'network': net}})
            rules = {k: v.split() for k, _, v in (l.partition('=') for l in conf.splitlines()) if k.startswith('IPAddress')}
            allow = [x for x in rules.get('IPAddressAllow', []) if x[0].isdigit()]
            self.assertNotIn('localhost', rules.get('IPAddressAllow', []))
            self.assertFalse(any(ipaddress.ip_address('127.0.0.1') in ipaddress.ip_network(x) for x in allow), net)
            self.assertTrue({'any', '127.0.0.0/8'} & set(rules['IPAddressDeny']), net)
            self.assertTrue({'any', '::1'} & set(rules['IPAddressDeny']), net)

    def test_missing_packages_install_first(self):
        module('slicey', packages=['prusa-slicer'])
        run, calls = self.run_(missing={'prusa-slicer'})
        self.assertEqual(r.module_start('slicey', run=run), {'state': 'installing'})
        for _ in range(50):
            if ['systemctl', 'start', 'device-module@slicey'] in calls:
                break
            time.sleep(0.02)
        apt = [c for c in calls if c[0] == 'systemd-run']
        self.assertIn('apt-get install -y --no-install-recommends prusa-slicer', apt[0][-1])
        self.assertIn(['systemctl', 'start', 'device-module@slicey'], calls)

    def test_bad_names_and_manifests_are_refused(self):
        run, _ = self.run_()
        for n in ('../etc', 'Printer', '', None, 'nothere'):
            with self.assertRaises(r.AppError):
                r.module_start(n, run=run)
        with self.assertRaises(r.AppError):
            r.module_stop('a/b', run=run)


class AddRemove(unittest.TestCase):
    def test_add_runs_as_its_own_unit_remove_says_why_not(self):
        calls = []
        def run(cmd, **k):
            calls.append(cmd)
            if cmd[-2:] == ['remove', 'printer']:
                return subprocess.CompletedProcess(cmd, 1, 'device-module: printer is busy; try again when it\'s done\n', '')
            return subprocess.CompletedProcess(cmd, 0, '', '')
        self.assertEqual(r.module_add('birds', run=run), {'state': 'adding'})
        self.assertEqual(calls[-1][0], 'systemd-run')
        self.assertEqual(calls[-1][-2:], ['add', 'birds'])
        self.assertEqual(r.module_remove('birds', run=run), {'state': 'removed'})
        with self.assertRaises(r.AppError) as e:
            r.module_remove('printer', run=run)
        self.assertIn('busy', str(e.exception))
        for bad in ('../x', '', None, 'a b'):
            with self.assertRaises(r.AppError):
                r.module_add(bad, run=run)

    def test_only_the_screen_helper_may_ask(self):
        with self.assertRaises(r.AppError) as e:
            r.handle({'op': 'modules.add', 'args': {'name': 'birds'}}, [], 'dm-printer')
        self.assertEqual(e.exception.code, 'not_allowed')


class Files(unittest.TestCase):
    """A module's files (module.json "files"): fetched by a curl unit, checked by size and SHA-256, then started."""
    GOOD = b'model weights\n'

    def setUp(self):
        import hashlib
        self.name = 'filey' + str(len(r.FILES_FAILED)) + str(int(time.time() * 1000) % 100000)
        self.sha = hashlib.sha256(self.GOOD).hexdigest()
        module(self.name, files=[{'name': 'm.onnx', 'url': 'https://example.org/m.onnx', 'bytes': len(self.GOOD), 'sha256': self.sha}])

    def fake(self, body):
        calls = []
        def run(cmd, **k):
            calls.append(cmd)
            if cmd[0] == 'systemd-run' and '/usr/bin/curl' in cmd:
                open(cmd[cmd.index('-o') + 1], 'wb').write(body)
            return subprocess.CompletedProcess(cmd, 0, '', '')
        return run, calls

    def wait_for(self, calls, cmd):
        for _ in range(100):
            if cmd in calls or not self.name in r.INSTALLING:
                break
            time.sleep(0.02)
        time.sleep(0.05)

    def test_first_module_makes_a_shared_folder_modules_can_enter(self):
        # A new Pi: no /var/lib/device-modules yet, and the service's umask is 0077.
        import shutil
        shutil.rmtree(r.MODULES_STATE, ignore_errors=True)
        old = os.umask(0o077)
        try:
            r.fetch_files(self.name, [], run=self.fake(self.GOOD)[0])
        finally:
            os.umask(old)
        self.assertEqual(os.stat(r.MODULES_STATE).st_mode & 0o777, 0o755)
        self.assertEqual(os.stat(os.path.join(r.MODULES_STATE, self.name)).st_mode & 0o777, 0o700)

    def test_fetched_checked_then_started(self):
        run, calls = self.fake(self.GOOD)
        self.assertEqual(r.module_start(self.name, run=run), {'state': 'installing'})
        start = ['systemctl', 'start', f'device-module@{self.name}']
        self.wait_for(calls, start)
        self.assertIn(start, calls)
        path = os.path.join(r.files_dir(self.name), 'm.onnx')
        self.assertEqual(open(path, 'rb').read(), self.GOOD)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)
        curl = next(c for c in calls if '/usr/bin/curl' in c)
        self.assertEqual(curl[-2:], ['--', 'https://example.org/m.onnx'])
        self.assertIn(f'ReadWritePaths={r.files_dir(self.name)}', curl)
        # Here at its size: started at once, nothing fetched.
        run2, calls2 = self.fake(b'')
        self.assertEqual(r.module_start(self.name, run=run2), {'state': 'started'})
        self.assertFalse(any('/usr/bin/curl' in c for c in calls2))
        # Damaged at the same size: fetched again.
        open(path, 'wb').write(b'model weightz\n')
        run3, calls3 = self.fake(self.GOOD)
        self.assertEqual(r.module_start(self.name, run=run3), {'state': 'installing'})
        self.wait_for(calls3, start)
        self.assertEqual(open(path, 'rb').read(), self.GOOD)

    def test_a_wrong_file_is_never_used_or_started(self):
        run, calls = self.fake(b'model weightz\n')   # same size, other bytes
        self.assertEqual(r.module_start(self.name, run=run), {'state': 'installing'})
        start = ['systemctl', 'start', f'device-module@{self.name}']
        self.wait_for(calls, start)
        self.assertNotIn(start, calls)
        self.assertEqual(os.listdir(r.files_dir(self.name)), [])
        # Not fetched again for 5 minutes at first.
        run2, calls2 = self.fake(self.GOOD)
        self.assertEqual(r.module_start(self.name, run=run2), {'state': 'files_failed'})
        self.assertFalse(any('/usr/bin/curl' in c for c in calls2))

    def test_failed_files_wait_longer_each_time(self):
        for times, wait in ((1, 300), (2, 900), (3, 2700), (4, 3600), (9, 3600)):
            for since, state in ((wait - 5, 'files_failed'), (wait + 5, 'installing')):
                r.FILES_FAILED[self.name] = (time.time() - since, times)
                run, calls = self.fake(b'model weightz\n')
                self.assertEqual(r.module_start(self.name, run=run), {'state': state}, (times, since))
                for _ in range(200):
                    if self.name not in r.INSTALLING:
                        break
                    time.sleep(0.01)
            self.assertEqual(r.FILES_FAILED[self.name][1], times + 1)

    def test_an_optional_file_never_holds_the_module_up(self):
        module(self.name, files=[{'name': 'birds.wav', 'url': 'https://example.org/b', 'bytes': len(self.GOOD), 'sha256': self.sha, 'optional': True}])
        bodies = [b'nothing', self.GOOD]
        calls = []
        def run(cmd, **k):
            calls.append(cmd)
            if '/usr/bin/curl' in cmd:
                open(cmd[cmd.index('-o') + 1], 'wb').write(bodies.pop(0))
            return subprocess.CompletedProcess(cmd, 0, '', '')
        was = r.fetch_optional.__defaults__
        self.addCleanup(setattr, r.fetch_optional, '__defaults__', was)
        r.fetch_optional.__defaults__ = (was[0], lambda s: None, was[2])
        self.assertEqual(r.module_start(self.name, run=run), {'state': 'started'})
        path = os.path.join(r.files_dir(self.name), 'birds.wav')
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        self.assertEqual(open(path, 'rb').read(), self.GOOD)
        self.assertEqual(len([c for c in calls if '/usr/bin/curl' in c]), 2)  # the first was wrong, so once more

    def test_bad_files_are_refused_in_the_manifest(self):
        dm = r.device_module
        for files in ([{'name': '../x', 'url': 'https://a/b', 'bytes': 1, 'sha256': self.sha}],
                      [{'name': 'x', 'url': 'http://a/b', 'bytes': 1, 'sha256': self.sha}],
                      [{'name': 'x', 'url': 'https://a/b', 'bytes': 0, 'sha256': self.sha}],
                      [{'name': 'x', 'url': 'https://a/b', 'bytes': 1, 'sha256': 'nope'}],
                      [{'name': 'x', 'url': 'https://a/b c', 'bytes': 1, 'sha256': self.sha}],
                      [{'name': 'x', 'url': 'https://a/b', 'bytes': 1, 'sha256': self.sha}] * 2,
                      {'name': 'x'}):
            d = module('badfiles', files=files)
            with self.assertRaises(dm.ManifestError, msg=str(files)):
                dm.read_manifest(d)


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def files(self, model=b'solid cube\nendsolid\n'):
        paths = []
        for name, data in (('m.stl', model), ('s.ini', b'layer_height = 0.2\n'), ('o.gcode', b'')):
            p = os.path.join(self.d, name)
            open(p, 'wb').write(data)
            paths.append(p)
        return paths, [os.open(paths[0], os.O_RDONLY), os.open(paths[1], os.O_RDONLY), os.open(paths[2], os.O_WRONLY)]

    def fake(self, out=b'G28\nG1 X10\n', rc=0, link=None):
        seen = {}
        def run(cmd, **k):
            seen['cmd'] = cmd
            work = next(p.split('=', 1)[1].split(':')[0] for p in cmd if p.startswith('BindPaths='))
            seen['work'] = work
            seen['model'] = open(os.path.join(work, 'model.stl'), 'rb').read()
            seen['mode'] = os.stat(os.path.join(work, 'model.stl')).st_mode & 0o777
            if link:
                os.symlink(link, os.path.join(work, 'out.gcode'))
            elif out is not None:
                open(os.path.join(work, 'out.gcode'), 'wb').write(out)
                if os.getuid() == 0:
                    os.chown(os.path.join(work, 'out.gcode'), 65534, 65534)  # as the throwaway user would leave it
            return subprocess.CompletedProcess(cmd, rc, '', 'Slicing done\n' if rc == 0 else 'Error: bad model\n')
        return run, seen

    def close(self, fds):
        for fd in fds:
            os.close(fd)

    def job(self, fds, run, **over):
        a = {'job': 'slice', 'argv': ARGS, 'files': FILES, **over}
        return r.sandbox_job('printer', a, fds, run=run)

    def test_copies_in_runs_sandboxed_copies_out(self):
        paths, fds = self.files()
        run, seen = self.fake()
        try:
            v = self.job(fds, run)
        finally:
            self.close(fds)
        self.assertEqual(v['rc'], 0)
        self.assertEqual(open(paths[2], 'rb').read(), b'G28\nG1 X10\n')
        self.assertEqual(seen['model'], b'solid cube\nendsolid\n')
        self.assertEqual(seen['mode'], 0o644)
        cmd = ' '.join(seen['cmd'])
        for want in ('DynamicUser=yes', 'PrivateNetwork=yes', 'IPAddressDeny=any', 'ProtectHome=yes', 'TemporaryFileSystem=/var/lib',
                     'NoNewPrivileges=yes', 'MemoryMax=1400M', 'RuntimeMaxSec=900', '--wait', f'{SLICER} --datadir /work/data'):
            self.assertIn(want, cmd)
        self.assertFalse(os.path.exists(seen['work']), 'the job folder is removed')

    def test_a_link_out_is_not_followed(self):
        secret = os.path.join(self.d, 'secret')
        open(secret, 'w').write('keys')
        paths, fds = self.files()
        run, _ = self.fake(link=secret)
        try:
            v = self.job(fds, run)
        finally:
            self.close(fds)
        self.assertNotEqual(v['rc'], 0)
        self.assertEqual(open(paths[2], 'rb').read(), b'')

    def test_failure_says_why_and_bad_args(self):
        paths, fds = self.files()
        run, _ = self.fake(out=None, rc=1)
        try:
            self.assertEqual(self.job(fds, run), {'rc': 1, 'tail': 'Error: bad model'})
            for bad in ({'job': 'mine'}, {'argv': ['/etc/passwd']}, {'argv': ['--x=/etc/shadow']}, {'argv': ['/work/../etc']},
                        {'argv': ['a;rm -rf /']}, {'files': FILES[:2]}, {'files': [FILES[0], FILES[0], FILES[2]]},
                        {'files': [{'name': '../x', 'mode': 'r'}, FILES[1], FILES[2]]},
                        {'files': [FILES[0], FILES[1], {'name': 'out.gcode', 'mode': 'x'}]}):
                with self.assertRaises(r.AppError, msg=repr(bad)):
                    self.job(fds, run, **bad)
            with self.assertRaises(r.AppError):  # the output's file is open read only
                self.job([fds[0], fds[1], fds[0]], run)
        finally:
            self.close(fds)

    def test_one_job_at_a_time(self):
        live, most = [0], [0]
        def run(cmd, **k):
            live[0] += 1
            most[0] = max(most[0], live[0])
            time.sleep(0.05)
            work = next(p.split('=', 1)[1].split(':')[0] for p in cmd if p.startswith('BindPaths='))
            open(os.path.join(work, 'out.gcode'), 'w').write('G28\n')
            live[0] -= 1
            return subprocess.CompletedProcess(cmd, 0, '', '')
        def one():
            _, fds = self.files()
            try:
                self.job(fds, run)
            finally:
                self.close(fds)
        ts = [threading.Thread(target=one) for _ in range(3)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(most[0], 1)


@unittest.skipUnless(sys.platform.startswith('linux'), 'SO_PEERCRED is Linux')
class Socket(unittest.TestCase):
    def test_round_trip_with_files(self):
        path = os.path.join(tempfile.mkdtemp(), 's.sock')
        import getpass
        me = getpass.getuser()
        def handle(msg, fds, user):
            return {'ok': True, 'value': {'user': user, 'fds': len(fds), 'op': msg['op']}}
        threading.Thread(target=r.kyle_ipc.serve, args=(path, handle, {me}), daemon=True).start()
        for _ in range(50):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        fd = os.open(__file__, os.O_RDONLY)
        try:
            v = r.kyle_ipc.call(path, {'op': 'x'}, fds=[fd])['value']
        finally:
            os.close(fd)
        self.assertEqual(v, {'user': me, 'fds': 1, 'op': 'x'})

    def test_allow_may_be_a_function(self):
        # 0.17: kyle-pi-root lets in kyle-helper and any dm-<name>, by a function.
        path = os.path.join(tempfile.mkdtemp(), 's.sock')
        import getpass
        me = getpass.getuser()
        threading.Thread(target=r.kyle_ipc.serve, args=(path, lambda m, f, u: {'ok': True, 'value': u}, lambda u: u == me), daemon=True).start()
        for _ in range(50):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        self.assertEqual(r.kyle_ipc.call(path, {'op': 'x'})['value'], me)
        path2 = os.path.join(tempfile.mkdtemp(), 's.sock')
        threading.Thread(target=r.kyle_ipc.serve, args=(path2, lambda m, f, u: {'ok': True}, lambda u: False), daemon=True).start()
        for _ in range(50):
            if os.path.exists(path2):
                break
            time.sleep(0.02)
        with self.assertRaises(r.kyle_ipc.IPCError):
            r.kyle_ipc.call(path2, {'op': 'x'}, timeout=2)


if __name__ == '__main__':
    unittest.main()
