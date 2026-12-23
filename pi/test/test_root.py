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
