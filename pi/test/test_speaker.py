"""Tests for where the Pi's own sounds play (0.23). Run: python3 -m unittest discover -s pi/test"""
import importlib.machinery, importlib.util, os, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault('KYLE_PI_STATE', tempfile.mkdtemp())
loader = importlib.machinery.SourceFileLoader('helper_speaker', os.path.join(HERE, '..', 'kyle-pi-helper.py'))
h = importlib.util.module_from_spec(importlib.util.spec_from_loader('helper_speaker', loader))
loader.exec_module(h)


def put(root, files):
    for p, v in files.items():
        os.makedirs(os.path.dirname(os.path.join(root, p)), exist_ok=True)
        with open(os.path.join(root, p), 'w') as f:
            f.write(v)
    return root


class Speaker(unittest.TestCase):
    def setUp(self):
        self.usb, self.was = None, h.usb_speaker
        self.addCleanup(setattr, h, 'usb_speaker', self.was)

    def test_usb(self):
        r = put(tempfile.mkdtemp(), {'card0/id': 'vc4hdmi0', 'card0/pcm0p/info': '', 'card1/id': 'Mic', 'card1/usbid': 'x', 'card1/pcm0c/info': ''})
        self.assertIsNone(self.was(r))
        put(r, {'card2/id': 'UACDemo\n', 'card2/usbid': 'x', 'card2/pcm0p/info': ''})
        self.assertEqual(self.was(r), 'UACDemo')
        h.usb_speaker = lambda: 'UACDemo'
        self.assertEqual(h.audio_device(), 'plughw:CARD=UACDemo,DEV=0')

    def test_hdmi_on_either_card_number(self):
        h.usb_speaker = lambda: None
        for card in ('card0', 'card1'):
            d = put(tempfile.mkdtemp(), {f'{card}-HDMI-A-1/status': 'disconnected\n', f'{card}-HDMI-A-2/status': 'connected\n'})
            self.assertEqual(h.audio_device(d), 'hdmi:CARD=vc4hdmi1,DEV=0')
        self.assertEqual(h.audio_device(tempfile.mkdtemp()), 'hdmi:CARD=vc4hdmi0,DEV=0')


if __name__ == '__main__':
    unittest.main()
