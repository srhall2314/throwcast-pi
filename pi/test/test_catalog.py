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
               'DEVICE_SIGNED_DIR': os.path.join(self.t, 'signed'), 'DEVICE_USB_SYSFS': os.path.join(self.t, 'nousb')}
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

    def publish(self, *mods, **more):
        entries = []
        for name, version, detect in mods:
            src = os.path.join(self.t, 'src', name)
            os.makedirs(src, exist_ok=True)
            json.dump({'contract': 1, 'name': name, 'version': version, 'run': ['python3', 'main.py'], 'detect': detect},
                      open(os.path.join(src, 'module.json'), 'w'))
            tb = f'{name}-{version}.tar.gz'
            with tarfile.open(os.path.join(self.serve, tb), 'w:gz') as t:
                t.add(os.path.join(src, 'module.json'), arcname='./module.json')
            entries.append({'name': name, 'version': version, 'tarball': tb, 'detect': detect, **more,
                            'sha256': self.cli.sha256(os.path.join(self.serve, tb))})
        cat = os.path.join(self.serve, 'modules.json')
        json.dump({'contract': 1, 'modules': entries}, open(cat, 'w'))
        if os.path.exists(cat + '.sig'):
            os.unlink(cat + '.sig')
        subprocess.run(['ssh-keygen', '-q', '-Y', 'sign', '-f', self.key, '-n', 'device-module', cat], check=True, capture_output=True)

    def versions(self):
        return {n: r['version'] for n, r in self.cli.read_official().items()}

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
        self.assertEqual(self.versions(), {'birds': '0.4.0'})
        self.publish(('birds', '0.4.1', 'always'))
        self.systemctl.clear()
        self.quiet(self.cli.update)               # once it's here, it's updated like the rest
        self.assertEqual(self.versions(), {'birds': '0.4.1'})
        self.assertEqual(self.systemctl, [['systemctl', 'stop', 'device-module@birds']])   # the helper starts it, with this version's needs

    def by(self, name):
        self.quiet(self.cli.main, ['verify', name])
        return self.cli.dm.signed_as(name)['by']

    def test_signed_only_while_its_folder_is_as_it_was_signed(self):
        self.publish(('birds', '0.4.0', 'always'), by='kyle')
        self.assertIsNone(self.cli.dm.signed_as('birds'))
        self.quiet(self.cli.add, 'birds')
        self.assertEqual(self.by('birds'), 'kyle')
        folder = os.path.join(self.mods, 'birds')
        extra = os.path.join(folder, 'extra.py')
        open(extra, 'w').write('x')                              # a file more
        self.assertEqual(self.by('birds'), 'none')
        os.unlink(extra)
        self.assertEqual(self.by('birds'), 'kyle')
        os.symlink('/etc/passwd', extra)                          # a link more
        self.assertEqual(self.by('birds'), 'none')
        os.unlink(extra)
        os.chmod(os.path.join(folder, 'module.json'), 0o755)      # what runs, changed
        self.assertEqual(self.by('birds'), 'none')
        # Changed by hand, it's its owner's: no update, no add, no remove takes it.
        self.publish(('birds', '0.5.0', 'always'), by='kyle')
        self.quiet(self.cli.update)
        self.assertEqual(self.quiet(self.cli.add, 'birds')[0], 1)
        self.assertEqual(self.quiet(self.cli.remove, 'birds')[0], 1)
        self.assertEqual(self.cli.dm.read_manifest(folder)['version'], '0.4.0')

    def test_an_install_says_who_signed_it_without_a_start(self):
        # A Pi from before 0.25: the helper found no checksum, and the module's hardware is off, so nothing starts it.
        import module_host
        folder = os.path.join(self.mods, 'birds')
        self.publish(('birds', '0.4.0', 'always'), by='kyle')
        self.quiet(self.cli.add, 'birds')
        with open(self.cli.OFFICIAL, 'w') as f:
            json.dump({'birds': '0.4.0'}, f)
        shutil.rmtree(self.cli.dm.SIGNED_DIR, ignore_errors=True)
        host = module_host.Host(lambda *a: {}, log=lambda *a: None, modules_dir=self.mods)
        manifest = self.cli.dm.read_manifest(folder)
        self.assertEqual(host.signed('birds', manifest)['by'], 'none')
        self.quiet(self.cli.update)                               # the same version, now with a checksum
        self.assertEqual(host.signed('birds', manifest)['by'], 'kyle')

    def test_another_makers_module_is_signed_as_theirs(self):
        self.publish(('fan', '1.0.0', 'always'), by='reviewed')
        self.quiet(self.cli.add, 'fan')
        self.assertEqual(self.by('fan'), 'reviewed')
        self.publish(('odd', '1.0.0', 'always'), by='someone')
        self.quiet(self.cli.add, 'odd')
        self.assertEqual(self.by('odd'), 'none')

    def test_a_folder_by_a_signed_name_isnt_signed(self):
        os.makedirs(os.path.join(self.mods, 'birds'))
        self.assertEqual(self.by('birds'), 'none')
        # Not even with the record of the one that was there.
        json.dump({'birds': {'version': '0.4.0', 'by': 'kyle', 'sum': 'f' * 64}}, open(self.cli.OFFICIAL, 'w'))
        self.assertEqual(self.by('birds'), 'none')

    def test_from_before_checksums_its_put_in_again_once(self):
        self.publish(('birds', '0.4.0', 'always'), ('printer', '1.0.0', 'always'))
        self.quiet(self.cli.add, 'birds')
        self.quiet(self.cli.add, 'printer')
        json.dump({'birds': '0.4.0', 'printer': '1.0.0'}, open(self.cli.OFFICIAL, 'w'))   # as 0.24 wrote it
        p = os.path.join(self.mods, 'printer', 'module.json')
        m = json.load(open(p))
        json.dump({**m, 'version': '1.1.0'}, open(p, 'w'))        # a newer one, put in by hand
        self.assertEqual(self.by('birds'), 'none')
        self.quiet(self.cli.update)
        self.assertEqual(self.by('birds'), 'kyle')
        self.assertEqual(self.by('printer'), 'none')
        self.assertEqual(json.load(open(p))['version'], '1.1.0')  # never put back to an older one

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

    def cut(self, at):
        """Update birds to 0.5.0, with the power going at the rename `at` (1: the old folder's, 2: the new one's), or (3) before the record."""
        self.publish(('birds', '0.4.0', 'always'), by='kyle')
        self.quiet(self.cli.add, 'birds')
        self.publish(('birds', '0.5.0', 'always'), by='kyle')
        class Cut(BaseException):
            pass
        real, settle, n = os.rename, self.cli.settle_swap, [0]
        def rename(a, b):
            n[0] += 1
            if n[0] == at:
                raise Cut
            real(a, b)
        def off():   # no code runs once the power is gone
            if n[0]:
                raise Cut
        try:
            os.rename, self.cli.settle_swap = rename, off
            with self.assertRaises(Cut):
                self.quiet(self.cli.update)
        finally:
            os.rename, self.cli.settle_swap = real, settle

    def test_power_cut_while_a_module_goes_in(self):
        for at, version in ((1, '0.4.0'), (2, '0.4.0'), (3, '0.5.0')):
            with self.subTest(at=at):
                self.cut(at)
                self.assertEqual(self.by('birds'), 'kyle')          # its next start already puts it right
                self.assertEqual(self.versions(), {'birds': version})
                self.assertEqual(json.load(open(os.path.join(self.mods, 'birds', 'module.json')))['version'], version)
                self.assertFalse(os.path.exists(self.cli.SWAP))
                self.quiet(self.cli.update)
                self.assertEqual(self.versions(), {'birds': '0.5.0'})
                self.assertEqual(self.quiet(self.cli.remove, 'birds')[0], 0)

    def test_a_folder_that_wont_go_in_leaves_the_old_one(self):
        self.publish(('birds', '0.4.0', 'always'), by='kyle')
        self.quiet(self.cli.add, 'birds')
        self.publish(('birds', '0.5.0', 'always'), by='kyle')
        real = os.rename
        def rename(a, b):
            if a.endswith('.new'):
                raise OSError('no')
            real(a, b)
        try:
            os.rename = rename
            self.quiet(self.cli.update)
        finally:
            os.rename = real
        self.assertEqual((self.by('birds'), self.versions()), ('kyle', {'birds': '0.4.0'}))

    def test_only_plain_files_go_in(self):
        for kind in (tarfile.LNKTYPE, tarfile.SYMTYPE, tarfile.FIFOTYPE):
            self.publish(('birds', '0.4.0', 'always'))
            path = os.path.join(self.serve, 'birds-0.4.0.tar.gz')
            with tarfile.open(path, 'w:gz') as t:
                t.add(os.path.join(self.t, 'src', 'birds', 'module.json'), arcname='./module.json')
                i = tarfile.TarInfo('./x')
                i.type, i.linkname = kind, './module.json'
                t.addfile(i)
            e = {'name': 'birds', 'version': '0.4.0', 'tarball': 'birds-0.4.0.tar.gz', 'sha256': self.cli.sha256(path)}
            tmp = tempfile.mkdtemp(dir=self.t)
            with self.assertRaisesRegex(ValueError, 'plain file'):
                self.cli.install(e, os.environ['DEVICE_MODULES_URL'], tmp, {})
            self.assertFalse(self.here('birds'))

    def test_a_download_stays_on_https(self):
        import urllib.request
        go = lambda a, b: self.cli.HttpsStays().redirect_request(urllib.request.Request(a), None, 302, '', {}, b)
        self.assertEqual(go('https://a.example/x', 'https://b.example/y').full_url, 'https://b.example/y')
        with self.assertRaises(ValueError):
            go('https://a.example/x', 'http://b.example/y')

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


class Address(unittest.TestCase):
    def test_client_and_modules_update_from_one_place(self):
        import re
        pi = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
        a = re.search(r'^RELEASES=(\S+)$', open(os.path.join(pi, 'kyle-update')).read(), re.M).group(1)
        b = re.search(r"^RELEASES = '(\S+)'$", open(os.path.join(pi, 'device-module')).read(), re.M).group(1)
        self.assertEqual(a, b)

if __name__ == '__main__':
    unittest.main()
