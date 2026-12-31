"""
adb: the little of Android's debugging protocol (ADB) this module needs, over the home network: connect with this Pi's
own key, and run one command at a time. Google's adb program isn't used: it needs a server on this Pi's loopback, which
a module isn't given.

The TV asks its owner to allow this Pi's key once. The key is made here and never leaves the module's folder.
"""
import base64, os, shlex, socket, struct, threading, time

PORT = 5555
VERSION, MAX_DATA = 0x01000001, 256 * 1024
MAX_OUTPUT = 24 * 1024 * 1024    # a screen's PNG at its largest
HEADER = struct.Struct('<6I')
word = lambda s: struct.unpack('<I', s)[0]
CNXN, AUTH, OPEN, OKAY, WRTE, CLSE, STLS = (word(x) for x in (b'CNXN', b'AUTH', b'OPEN', b'OKAY', b'WRTE', b'CLSE', b'STLS'))
TOKEN, SIGNATURE, PUBLIC_KEY = 1, 2, 3


class ADBError(Exception):
    """code: offline, not_allowed, unsupported, failed."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Key:
    """This Pi's key, made the first time."""

    def __init__(self, path):
        from cryptography.hazmat.primitives import serialization as s
        from cryptography.hazmat.primitives.asymmetric import rsa
        try:
            with open(path, 'rb') as f:
                self.key = s.load_pem_private_key(f.read(), None)
        except FileNotFoundError:
            self.key = rsa.generate_private_key(65537, 2048)
            pem = self.key.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())
            tmp = path + '.part'
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as f:
                f.write(pem)
            os.replace(tmp, path)

    def sign(self, token):
        """The TV's 20 random bytes, signed as if they were a SHA-1."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, utils
        return self.key.sign(token, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))

    def public(self, name='kyle-pi'):
        """The public half as Android keeps it: the modulus with two numbers worked out ahead for it, in base64."""
        n = self.key.public_key().public_numbers()
        inverse = (-pow(n.n, -1, 1 << 32)) % (1 << 32)
        raw = struct.pack('<2I', 64, inverse) + n.n.to_bytes(256, 'little') + pow(2, 4096, n.n).to_bytes(256, 'little') + struct.pack('<I', n.e)
        return base64.b64encode(raw) + b' ' + name.encode() + b'\0'


class Connection:
    """One TV. ask: offer our key when the TV doesn't know it, and wait that many seconds for someone to allow it there."""

    def __init__(self, ip, key, port=PORT, timeout=4, ask=0, stop=None):
        self.lock, self.next = threading.Lock(), 0
        try:
            self.sock = socket.create_connection((ip, port), timeout=timeout)
        except ConnectionRefusedError:
            raise ADBError('offline', 'The TV is there, but its debugging is off.')
        except OSError as e:
            raise ADBError('offline', f'The TV isn\'t answering ({type(e).__name__}). It may be off or asleep.')
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._hello(key, ask, stop)
        except BaseException:
            self.close()
            raise

    def _hello(self, key, ask, stop):
        self._send(CNXN, VERSION, MAX_DATA, b'host::\0')
        signed = offered = False
        until = time.monotonic() + 8
        while True:
            try:
                cmd, a, _, data = self._recv(until, stop)
            except ADBError:
                if offered:
                    raise ADBError('not_allowed', 'Nobody allowed this Pi on the TV in time.')
                raise
            if cmd == CNXN:
                return
            if cmd == STLS:
                raise ADBError('unsupported', 'This TV only takes Android\'s newer wireless debugging, which this module can\'t do yet. Turn on USB or network debugging instead.')
            if cmd != AUTH or a != TOKEN:
                continue
            if not signed:
                signed = True
                self._send(AUTH, SIGNATURE, 0, key.sign(data))
            elif not ask:
                raise ADBError('not_allowed', 'The TV no longer allows this Pi.')
            elif not offered:
                offered, until = True, time.monotonic() + ask
                self._send(AUTH, PUBLIC_KEY, 0, key.public())

    def _send(self, cmd, a, b, data=b''):
        try:
            self.sock.settimeout(8)
            self.sock.sendall(HEADER.pack(cmd, a, b, len(data), sum(data) & 0xffffffff, cmd ^ 0xffffffff) + data)
        except OSError as e:
            raise ADBError('offline', f'The TV closed the connection ({type(e).__name__}).')

    def _read(self, n, until, stop=None):
        out = b''
        while len(out) < n:
            left = until - time.monotonic()
            if left <= 0 or (stop and stop()):
                raise ADBError('offline', 'The TV didn\'t answer in time.')
            self.sock.settimeout(min(left, 1))
            try:
                got = self.sock.recv(min(n - len(out), 1 << 16))
            except socket.timeout:
                continue
            except OSError as e:
                raise ADBError('offline', f'The TV closed the connection ({type(e).__name__}).')
            if not got:
                raise ADBError('offline', 'The TV closed the connection.')
            out += got
        return out

    def _recv(self, until, stop=None):
        cmd, a, b, n, _, magic = HEADER.unpack(self._read(HEADER.size, until, stop))
        if magic != cmd ^ 0xffffffff or n > 1024 * 1024:
            raise ADBError('failed', 'What answers there doesn\'t speak ADB.')
        return cmd, a, b, self._read(n, until) if n else b''

    def run(self, *argv, timeout=8):
        """One command's output, as bytes. Every word is quoted: nothing in one is ever read as shell."""
        return self.script(shlex.join(argv), timeout)

    def script(self, line, timeout=8):
        """As run, for this module's own fixed lines with pipes in them."""
        with self.lock:
            self.next += 1
            me, until, out = self.next, time.monotonic() + timeout, []
            size, opened = 0, False
            self._send(OPEN, me, 0, b'exec:' + line.encode() + b'\0')
            while True:
                cmd, theirs, mine, data = self._recv(until)
                if mine != me:
                    continue    # the end of an earlier command
                if cmd == OKAY:
                    opened = True
                elif cmd == WRTE:
                    size += len(data)
                    if size > MAX_OUTPUT:
                        raise ADBError('failed', 'The TV sent more than it should.')
                    out.append(data)
                    self._send(OKAY, me, theirs)
                elif cmd == CLSE:
                    if not opened:
                        raise ADBError('failed', 'The TV refused the command.')
                    self._send(CLSE, me, theirs)
                    return b''.join(out)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
