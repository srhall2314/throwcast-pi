"""device-module add, remove and update against a signed catalog served locally: what installs on request, what
installs by itself, and what is never touched. Needs ssh-keygen. Run: python3 -m unittest discover -s pi/test"""
import functools, http.server, importlib.machinery, importlib.util, io, json, os, shutil, subprocess, sys, tarfile, \
    tempfile, threading, unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))


@unittest.skipUnless(shutil.which('ssh-keygen'), 'needs ssh-keygen')
class Catalog(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.mods, self.serve, self.state = (os.path.join(self.t, x) for x in ('mods', 'serve', 'state'))
        for d in (self.mods, self.serve, self.state):
            os.makedirs(d)
        key = os.path.join(self.t, 'key')
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key], check=True)
        signers = os.path.join(self.t, 'signers')
        open(signers, 'w').write('device-module-release namespaces="device-module" ' + open(key + '.pub').read())
        self.key = key
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=self.serve))
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        env = {'DEVICE_MODULES_DIR': self.mods, 'DEVICE_MODULES_OFFICIAL': os.path.join(self.state, 'official.json'),
               'DEVICE_MODULES_REMOVED': os.path.join(self.state, 'removed.json'), 'DEVICE_MODULE_SIGNERS': signers,
               'DEVICE_MODULES_URL': f'http://127.0.0.1:{httpd.server_port}', 'DEVICE_MODULES_STATE': self.state,
               'DEVICE_USB_SYSFS': os.path.join(self.t, 'nousb')}
        self.old_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        for m in ('device_module', 'module_host'):
            sys.modules.pop(m, None)
        loader = importlib.machinery.SourceFileLoader('dmcli', os.path.join(HERE, '..', 'device-module'))
        self.cli = importlib.util.module_from_spec(importlib.util.spec_from_loader('dmcli', loader))
        loader.exec_module(self.cli)
        real = subprocess.run
        self.systemctl = []
        def run(cmd, *a, **k):
            if cmd[0] == 'systemctl':
                self.systemctl.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '', '')
            return real(cmd, *a, **k)
        self.cli.subprocess = type('S', (), {'run': staticmethod(run), 'CompletedProcess': subprocess.CompletedProcess})

    def tearDown(self):
        for k, v in self.old_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        for m in ('device_module', 'module_host'):
            sys.modules.pop(m, None)
        shutil.rmtree(self.t, ignore_errors=True)

    def publish(self, *mods):
        entries = []
        for name, version, detect in mods:
            src = os.path.join(self.t, 'src', name)
            os.makedirs(src, exist_ok=True)
            json.dump({'contract': 1, 'name': name, 'version': version, 'run': ['python3', 'main.py'], 'detect': detect},
                      open(os.path.join(src, 'module.json'), 'w'))
            tb = f'{name}-{version}.tar.gz'
            with tarfile.open(os.path.join(self.serve, tb), 'w:gz') as t:
                t.add(os.path.join(src, 'module.json'), arcname='./module.json')
            entries.append({'name': name, 'version': version, 'tarball': tb, 'detect': detect,
                            'sha256': self.cli.sha256(os.path.join(self.serve, tb))})
        cat = os.path.join(self.serve, 'modules.json')
        json.dump({'contract': 1, 'modules': entries}, open(cat, 'w'))
        if os.path.exists(cat + '.sig'):
            os.unlink(cat + '.sig')
        subprocess.run(['ssh-keygen', '-q', '-Y', 'sign', '-f', self.key, '-n', 'device-module', cat], check=True, capture_output=True)

    def quiet(self, f, *a):
        with redirect_stdout(io.StringIO()) as out:
            rc = f(*a)
        return rc, out.getvalue()

    def here(self, name):
        return os.path.exists(os.path.join(self.mods, name, 'module.json'))

    def test_always_modules_install_only_when_asked(self):
        self.publish(('birds', '0.4.0', 'always'), ('printer', '1.3.0', {'usb': ['1a86:7523']}))
        self.quiet(self.cli.update)
        self.assertFalse(self.here('birds'))      # no hardware to detect: never by itself
        self.assertFalse(self.here('printer'))    # its hardware isn't plugged in
        rc, out = self.quiet(self.cli.add, 'birds')
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.here('birds'))
        self.assertEqual(self.cli.read_official(), {'birds': '0.4.0'})
        self.publish(('birds', '0.4.1', 'always'))
        self.quiet(self.cli.update)               # once it's here, it's updated like the rest
        self.assertEqual(self.cli.read_official(), {'birds': '0.4.1'})

    def test_removed_stays_removed_until_added(self):
        self.publish(('birds', '0.4.0', 'always'))
        self.quiet(self.cli.add, 'birds')
        files = os.path.join(self.state, 'birds', 'files')
        os.makedirs(files)
        cache = os.path.join(self.state, 'birds', 'cache')
        os.makedirs(cache)
        open(os.path.join(self.state, 'birds', 'config.json'), 'w').write('{}')
        rc, out = self.quiet(self.cli.remove, 'birds')
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.here('birds'))
        self.assertFalse(os.path.exists(files))                                               # downloads go
        self.assertFalse(os.path.exists(cache))                                               # and what was unpacked
        self.assertTrue(os.path.exists(os.path.join(self.state, 'birds', 'config.json')))     # settings stay
        self.assertIn(['systemctl', 'stop', 'device-module@birds'], self.systemctl)
        self.publish(('birds', '0.5.0', 'always'))
        self.quiet(self.cli.update)
        self.assertFalse(self.here('birds'))
        self.quiet(self.cli.add, 'birds')
        self.assertTrue(self.here('birds'))
        self.assertEqual(self.cli.read_removed(), set())

    def test_the_owners_own_module_is_never_touched(self):
        os.makedirs(os.path.join(self.mods, 'birds'))
        open(os.path.join(self.mods, 'birds', 'mine'), 'w').write('x')
        self.publish(('birds', '0.4.0', 'always'))
        rc, out = self.quiet(self.cli.add, 'birds')
        self.assertEqual(rc, 1)
        self.assertIn('own', out)
        rc, out = self.quiet(self.cli.remove, 'birds')
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.exists(os.path.join(self.mods, 'birds', 'mine')))

    def test_not_in_the_library_or_badly_signed(self):
        self.publish(('birds', '0.4.0', 'always'))
        rc, out = self.quiet(self.cli.add, 'coffee')
        self.assertEqual(rc, 1)
        self.assertIn('isn\'t in Kyle\'s library', out)
        open(os.path.join(self.serve, 'modules.json'), 'a').write(' ')
        rc, out = self.quiet(self.cli.add, 'birds')
        self.assertEqual(rc, 1)
        self.assertIn('signature', out)
        self.assertFalse(self.here('birds'))


if __name__ == '__main__':
    unittest.main()
