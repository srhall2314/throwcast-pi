"""device-module-dev, the maker's tester: Kyle's declaration checks, and a call with a file, through a real module.
Run: python3 -m unittest discover -s pi/test"""
import importlib.machinery, importlib.util, io, json, os, sys, tempfile, unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader('dmdev', os.path.join(HERE, '..', 'device-module-dev'))
dev = importlib.util.module_from_spec(importlib.util.spec_from_loader('dmdev', loader))
loader.exec_module(dev)

MAIN = '''import hashlib, os, sys
import device_module as dm
m = dm.Module()
@m.tool('sum', 'The SHA-256 of a file.', args={'file': {'type': 'file', 'description': 'Any file.', 'required': True}})
def s(args):
    with args['file'].open() as f:
        return {'sha256': hashlib.sha256(f.read()).hexdigest()}
m.serve()
'''


class Declarations(unittest.TestCase):
    def errors(self, tools=(), streams=()):
        return [w for l, w in dev.kyle_problems('toy', {'tools': list(tools), 'streams': list(streams)}) if l == 'error']

    def test_a_good_one(self):
        self.assertEqual(self.errors([{'name': 'toy.go', 'about': 'Go.', 'args': {'n': {'type': 'number', 'description': 'How far.', 'min': 1}}, 'ttl': 30}],
                                     [{'name': 'toy', 'kind': 'telemetry'}]), [])

    def test_what_kyle_refuses(self):
        bad = [{'name': 'other.go', 'about': 'x'}, {'name': 'toy.Go', 'about': 'x'}, {'name': 'toy.go', 'about': ''},
               {'name': 'toy.go', 'about': 'x', 'ttl': 500}, {'name': 'toy.go', 'about': 'x', 'args': {'n': {'type': 'int', 'description': 'n'}}},
               {'name': 'toy.go', 'about': 'x', 'args': {'n': {'type': 'number'}}},
               {'name': 'toy.go', 'about': 'x', 'args': {'n': {'type': 'number', 'description': 'n', 'enum': ['a']}}}]
        for t in bad:
            self.assertTrue(self.errors([t]), t)
        self.assertTrue(self.errors([{'name': f'toy.t{i}', 'about': 'x'} for i in range(65)]))
        self.assertTrue(self.errors(streams=[{'name': 'Bad Name'}]))


class AFile(unittest.TestCase):
    def test_a_file_reaches_the_module_open(self):
        root = tempfile.mkdtemp()
        folder = os.path.join(root, 'toy')
        os.makedirs(folder)
        with open(os.path.join(folder, 'module.json'), 'w') as f:
            json.dump({'contract': 1, 'name': 'toy', 'version': '1.0.0', 'run': [sys.executable, 'main.py']}, f)
        with open(os.path.join(folder, 'main.py'), 'w') as f:
            f.write(MAIN)
        data = os.path.join(root, 'cube.stl')
        with open(data, 'wb') as f:
            f.write(b'solid cube')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dev.main(['call', folder, 'sum', json.dumps({'file': '@' + data})]), 0)
            self.assertEqual(dev.main(['check', folder]), 0)
        import hashlib
        self.assertIn(hashlib.sha256(b'solid cube').hexdigest(), out.getvalue())
        self.assertIn('toy.sum: The SHA-256 of a file.', out.getvalue())


class Files(unittest.TestCase):
    def test_files_are_fetched_checked_and_found(self):
        import hashlib, urllib.request
        from unittest import mock
        body = b'weights'
        folder = os.path.join(tempfile.mkdtemp(), 'toy')
        os.makedirs(folder)
        files = [{'name': 'w.bin', 'url': 'https://example.org/w.bin', 'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}]
        with open(os.path.join(folder, 'module.json'), 'w') as f:
            json.dump({'contract': 1, 'name': 'toy', 'version': '1.0.0', 'run': [sys.executable, 'main.py'], 'files': files}, f)
        with open(os.path.join(folder, 'main.py'), 'w') as f:
            f.write('import device_module as dm\nm = dm.Module()\n'
                    "@m.tool('size', 'Its file.')\ndef s(a):\n    return {'bytes': len(open(m.file('w.bin'), 'rb').read())}\nm.serve()\n")
        out = io.StringIO()
        with redirect_stdout(out):
            with mock.patch.object(urllib.request, 'urlopen', lambda *a, **k: io.BytesIO(b'wrong!!')):
                self.assertEqual(dev.main(['files', folder]), 1)
            self.assertFalse(os.path.exists(os.path.join(folder, '.dev-state', 'files', 'w.bin')))
            self.assertEqual(dev.main(['check', folder]), 0)
            self.assertIn('files not fetched here: w.bin', out.getvalue())
            with mock.patch.object(urllib.request, 'urlopen', lambda *a, **k: io.BytesIO(body)):
                self.assertEqual(dev.main(['files', folder]), 0)
            self.assertEqual(dev.main(['call', folder, 'size']), 0)
        self.assertIn('"bytes": 7', out.getvalue())


if __name__ == '__main__':
    unittest.main()
