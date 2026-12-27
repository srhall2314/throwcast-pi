"""
The model runtime: the official onnxruntime wheel, named in module.json's files (Debian's python3-onnxruntime 1.21
crashes on a Pi 4: it uses an instruction the Pi 4's CPU lacks). Unpacked once into the module's cache/, which
device-module remove deletes with files/. Without the wheel (a laptop, device-module-dev), the installed one is used.
"""
import hashlib, os, shutil, sys, zipfile

WHEEL = 'onnxruntime.whl'


def use(files_dir, cache_dir, log=print):
    """Put the wheel's onnxruntime first on sys.path, unpacking it if needed. The folder it's in, or None."""
    wheel = os.path.join(files_dir or '', WHEEL)
    if not files_dir or not os.path.exists(wheel):
        return None
    st = os.stat(wheel)
    tag = hashlib.sha256(f'{st.st_size}:{st.st_mtime_ns}'.encode()).hexdigest()[:12]
    here = os.path.join(cache_dir, 'onnxruntime-' + tag)
    if not os.path.exists(os.path.join(here, '.unpacked')):
        if os.path.isdir(cache_dir):
            for old in os.listdir(cache_dir):  # an older wheel's, or a half-unpacked one
                if old.startswith('onnxruntime-'):
                    shutil.rmtree(os.path.join(cache_dir, old), ignore_errors=True)
        part = here + '.part'
        os.makedirs(part, mode=0o700)
        with zipfile.ZipFile(wheel) as z:
            for info in z.infolist():
                target = os.path.realpath(os.path.join(part, info.filename))
                if not target.startswith(os.path.realpath(part) + os.sep):
                    raise ValueError(f'{WHEEL}: {info.filename} leaves its folder')
            z.extractall(part)
        open(os.path.join(part, '.unpacked'), 'w').close()
        os.rename(part, here)
        log('unpacked', WHEEL, 'into', here)
    if here not in sys.path:
        sys.path.insert(0, here)
    return here


def quiet(ort):
    """Its maker's usage data off: the module has no network anyway, and we say nothing is sent."""
    try:
        ort.disable_telemetry_events()
    except AttributeError:
        pass
