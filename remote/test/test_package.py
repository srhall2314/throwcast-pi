"""The file Raspberry Pi Imager opens: both boards in it, each with its own image."""
import hashlib, json, lzma, os, subprocess, tempfile, unittest

PACKAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'image', 'package.sh')
BASE = 'https://example.com/files'


class Package(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name

    def image(self, name):
        p = os.path.join(self.dir, name)
        with open(p, 'wb') as f:
            f.write(name.encode() * 500)
        return p

    def run_it(self, *a):
        return subprocess.run(['bash', PACKAGE, *a], capture_output=True, text=True)

    def test_both_boards(self):
        names = ['bird-remote-1.2.3.img', 'bird-remote-zerow-1.2.3.img']
        r = self.run_it(BASE + '/', *[self.image(n) for n in names])
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.dir, 'bird-remote.rpi-imager-manifest')) as f:
            m = json.load(f)
        self.assertEqual([d['tags'] for d in m['imager']['devices']], [['pi3-64bit'], ['pi1-32bit']])
        for name, o, tag, untried in zip(names, m['os_list'], ['pi3-64bit', 'pi1-32bit'], [True, False]):
            with open(os.path.join(self.dir, name), 'rb') as f:
                raw = f.read()
            with open(os.path.join(self.dir, name + '.xz'), 'rb') as f:
                xz = f.read()
            self.assertEqual(lzma.decompress(xz), raw)
            self.assertEqual(o['url'], f'{BASE}/{name}.xz')
            self.assertEqual(o['devices'], [tag])
            self.assertEqual((o['extract_size'], o['extract_sha256']), (len(raw), hashlib.sha256(raw).hexdigest()))
            self.assertEqual((o['image_download_size'], o['image_download_sha256']), (len(xz), hashlib.sha256(xz).hexdigest()))
            self.assertIn('1.2.3', o['description'])
            self.assertEqual('Not tried' in o['description'], untried)
            with open(os.path.join(self.dir, name + '.xz.sha256')) as f:
                self.assertEqual(f.read().split(), [hashlib.sha256(xz).hexdigest(), name + '.xz'])

    def test_refused(self):
        a = self.image('bird-remote-1.2.3.img')
        for args in ([BASE], ['http://example.com', a], [BASE, self.image('bird-remote-1.2.3-TEST-LOGIN.img')],
                     [BASE, a, self.image('bird-remote-1.2.4.img')], [BASE, a + '.gone']):
            self.assertNotEqual(self.run_it(*args).returncode, 0, args)
            self.assertFalse(os.path.exists(os.path.join(self.dir, 'bird-remote.rpi-imager-manifest')), args)


if __name__ == '__main__':
    unittest.main()
