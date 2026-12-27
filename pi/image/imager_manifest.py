"""The list file Raspberry Pi Imager opens (2.0 and later): python3 imager_manifest.py <image> <base url>

Reads the image and its .xz beside it. The format is Imager's own (doc/json-schema/os-list-schema.json in its repo).
"""
import datetime, hashlib, json, os, re, sys


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def manifest(image, base, today=None):
    name = os.path.basename(image)
    version = re.fullmatch(r'kyle-pi-([0-9.]+)\.img', name).group(1)
    boards = [('Raspberry Pi 5', 'pi5-64bit', 'Raspberry Pi 5 and 500'),
              ('Raspberry Pi 4', 'pi4-64bit', 'Raspberry Pi 4 Model B and 400')]
    return {
        'imager': {'devices': [{'name': n, 'tags': [tag], 'description': about, 'matching_type': 'exclusive',
                                'capabilities': []} for n, tag, about in boards]},
        'os_list': [{
            'name': 'Kyle Pi',
            'description': 'A screen your AI can use. Version %s, for a Pi with a screen' % version,
            'icon': 'https://trykyle.com/icon.png',
            'website': 'https://trykyle.com/screens',
            'url': '%s/%s.xz' % (base, name),
            'extract_size': os.path.getsize(image),
            'extract_sha256': digest(image),
            'image_download_size': os.path.getsize(image + '.xz'),
            'image_download_sha256': digest(image + '.xz'),
            'release_date': (today or datetime.date.today()).isoformat(),
            # Raspberry Pi OS's own first-start setup, so Imager can put in Wi-Fi, its country and a login.
            'init_format': 'cloudinit-rpi',
            'devices': [tag for _, tag, _ in boards],
        }],
    }


if __name__ == '__main__':
    print(json.dumps(manifest(sys.argv[1], sys.argv[2]), indent=2))
