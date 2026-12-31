"""
kyle_ipc: how the Pi's three services talk (0.15). Standard library only.

One request per connection on a Unix socket: a JSON line in, a JSON line out. A request may carry open files
(SCM_RIGHTS), which is how the printer hands the slicer its model and its output without the root service ever
opening a path the printer chose. The server knows who is calling from the kernel (SO_PEERCRED), not from the
message, and each service answers only the users it names.

  serve(path, handle, allow={'kyle-helper'}, group='kyle-helper')   # handle(msg, fds, user) -> dict
  call(path, {'op': 'wifi.scan'}, timeout=60)                         # -> dict, or raises IPCError
"""
import errno, grp, json, os, pwd, socket, struct, threading, time

MAX_MSG = 256 * 1024
MAX_FDS = 4
MAX_OPEN = 32   # connections one user may have open to a service at once


class IPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _read_line(sock, fds=None):
    buf = b''
    while b'\n' not in buf:
        if fds is not None and not buf:
            data, got, _, _ = socket.recv_fds(sock, 65536, MAX_FDS)
            fds.extend(got)
        else:
            data = sock.recv(65536)
        if not data:
            break
        buf += data
        if len(buf) > MAX_MSG:
            raise IPCError('too_big', 'The message is too big.')
    line = buf.split(b'\n', 1)[0]
    if not line:
        raise IPCError('closed', 'The other side closed without an answer.')
    return json.loads(line)


def peer_user(conn):
    """The calling process's user name, from the kernel."""
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    _, uid, _ = struct.unpack('3i', creds)
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def serve(path, handle, allow, group=None, mode=0o660, log=print):
    """Answer requests on path forever (each in its own thread). allow: user names, or a function of the user name.
    Users it doesn't allow get nothing."""
    ok = allow if callable(allow) else (lambda u: u in allow)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    if group:
        os.chown(path, -1, grp.getgrnam(group).gr_gid)
    os.chmod(path, mode)
    s.listen(16)

    open_, lock = {}, threading.Lock()   # user -> connections being answered

    def one(conn, user):
        fds = []
        try:
            conn.settimeout(30)
            msg = _read_line(conn, fds)
            conn.settimeout(None)  # the answer may take a while (a Wi-Fi join, a slice)
            try:
                out = handle(msg, fds, user)
            except IPCError as e:
                out = {'ok': False, 'code': e.code, 'error': str(e)}
            except Exception as e:
                log('ipc:', msg.get('op') if isinstance(msg, dict) else '?', 'failed:', type(e).__name__, str(e)[:200])
                out = {'ok': False, 'code': 'failed', 'error': 'It failed on the Pi.'}
            conn.settimeout(30)
            conn.sendall(json.dumps(out).encode() + b'\n')
        except Exception as e:
            log('ipc:', type(e).__name__, str(e)[:120])
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            conn.close()
            with lock:
                open_[user] -= 1

    while True:
        try:
            conn, _ = s.accept()
        except OSError as e:
            if e.errno not in (errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ENOBUFS, errno.ECONNABORTED):
                raise
            log('ipc: no more connections for now:', e.strerror)
            time.sleep(0.2)
            continue
        try:
            user = peer_user(conn)
            if not ok(user):
                log('ipc: refused a caller:', user)
                conn.close()
                continue
            with lock:
                full = open_.get(user, 0) >= MAX_OPEN
                if not full:
                    open_[user] = open_.get(user, 0) + 1
            if full:   # one caller never uses up the service for the rest
                conn.close()
                continue
        except Exception:   # gone already, or a caller that can't be named
            conn.close()
            continue
        try:
            threading.Thread(target=one, args=(conn, user), daemon=True).start()
        except RuntimeError as e:
            log('ipc: no thread for a caller:', str(e)[:80])
            conn.close()
            with lock:
                open_[user] -= 1


def call(path, msg, fds=(), timeout=60):
    """One request. The answer's dict; IPCError when the service isn't there or didn't answer."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(path)
        except OSError as e:
            raise IPCError('unavailable', f'The Pi\'s {os.path.basename(path)} service can\'t be reached ({e.strerror}).')
        data = json.dumps(msg).encode() + b'\n'
        if fds:
            socket.send_fds(s, [data], list(fds))
        else:
            s.sendall(data)
        try:
            return _read_line(s)
        except socket.timeout:
            raise IPCError('timeout', 'The Pi didn\'t answer in time.')
        except (OSError, ValueError) as e:
            raise IPCError('refused', f'The Pi\'s {os.path.basename(path)} service gave no answer ({type(e).__name__}).')
    finally:
        s.close()
