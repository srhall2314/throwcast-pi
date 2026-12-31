"""
ipp: speak to a printer in its own language, the Internet Printing Protocol (RFC 8010, 8011), which every AirPrint
printer has. Standard library only. Just what a print queue needs: what the printer is and has, print a file, follow
the job, cancel it.
"""
import http.client, ipaddress, os, socket, ssl, struct

PRINT_JOB, CANCEL_JOB, GET_JOB, GET_JOBS, GET_PRINTER = 0x02, 0x08, 0x09, 0x0A, 0x0B
INTEGER, BOOLEAN, ENUM, TEXT, NAME, KEYWORD, URI, CHARSET, LANGUAGE, MIME = 0x21, 0x22, 0x23, 0x41, 0x42, 0x44, 0x45, 0x47, 0x48, 0x49
OPERATION, JOB, END, PRINTER = 1, 2, 3, 4
MAX_ANSWER = 1024 * 1024
USER = 'throwcast'
# What about() asks for, by name: asked for everything, a Canon MF731C sends an attribute with no name.
WANTED = ('printer-name', 'printer-make-and-model', 'printer-uuid', 'printer-state', 'printer-state-reasons', 'printer-is-accepting-jobs',
          'operations-supported', 'document-format-supported', 'pdf-k-octets-supported', 'urf-supported', 'pwg-raster-document-resolution-supported',
          'pwg-raster-document-type-supported', 'pwg-raster-document-sheet-back', 'print-color-mode-supported', 'color-supported',
          'sides-supported', 'copies-supported', 'media-supported', 'media-ready', 'marker-names', 'marker-levels')
# Job states (RFC 8011).
PENDING, HELD, PROCESSING, STOPPED, CANCELED, ABORTED, COMPLETED = range(3, 10)


class PrinterError(Exception):
    """code: offline (nothing was sent), lost (it broke off after the job began to go out), busy, gone (no such job),
    refused (the printer's own no)."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def home_address(v):
    """An address on the home network, or PrinterError: this module talks to nothing else."""
    try:
        a = ipaddress.ip_address(str(v).strip())
        if a.version == 4 and a.is_private and not a.is_loopback and not a.is_unspecified:
            return str(a)
    except ValueError:
        pass
    raise PrinterError('refused', 'address is the printer\'s own on the home network, like 192.168.1.20.')


def attr(tag, name, *values):
    out = b''
    for i, v in enumerate(values):
        n = name.encode() if i == 0 else b''   # more values of the same attribute carry no name
        if tag in (INTEGER, ENUM):
            v = struct.pack('>i', v)
        elif tag == BOOLEAN:
            v = bytes([bool(v)])
        else:
            v = str(v).encode()
        out += bytes([tag]) + struct.pack('>H', len(n)) + n + struct.pack('>H', len(v)) + v
    return out


def message(op, uri, operation=b'', job=b'', rid=1):
    return b'\x02\x00' + struct.pack('>HI', op, rid) + bytes([OPERATION]) + attr(CHARSET, 'attributes-charset', 'utf-8') \
        + attr(LANGUAGE, 'attributes-natural-language', 'en') + attr(URI, 'printer-uri', uri) + operation \
        + (bytes([JOB]) + job if job else b'') + bytes([END])


def value(tag, v):
    if tag in (INTEGER, ENUM) and len(v) == 4:
        return struct.unpack('>i', v)[0]
    if tag == BOOLEAN:
        return v == b'\x01'
    if tag == 0x33 and len(v) == 8:
        return struct.unpack('>2i', v)              # a range
    if tag == 0x32 and len(v) == 9:
        return struct.unpack('>2ib', v)[:2]         # a resolution
    if tag in (0x35, 0x36) and len(v) > 4:          # text with its language
        n = struct.unpack('>H', v[:2])[0]
        v = v[4 + n:]
    return v.decode('utf-8', 'replace')


def parse(d):
    """(status, [(group, {name: [values]})]). Collections are skipped: nothing here needs one."""
    if len(d) < 9:
        raise PrinterError('refused', 'The printer\'s answer isn\'t one.')
    status, groups, i, last, deep = struct.unpack('>H', d[2:4])[0], [], 8, None, 0
    try:
        while d[i] != END:
            tag = d[i]
            i += 1
            if tag < 0x10:
                groups.append((tag, {}))
                last = None
                continue
            n = struct.unpack('>H', d[i:i + 2])[0]
            name = d[i + 2:i + 2 + n].decode('utf-8', 'replace')
            i += 2 + n
            n = struct.unpack('>H', d[i:i + 2])[0]
            v = d[i + 2:i + 2 + n]
            if len(v) != n:
                raise IndexError
            i += 2 + n
            if tag == 0x34:
                deep += 1
            elif tag == 0x37:
                deep -= 1
            elif deep == 0 and groups:
                last = name or last
                if last:
                    groups[-1][1].setdefault(last, []).append(value(tag, v))
    except (IndexError, struct.error):
        raise PrinterError('refused', 'The printer\'s answer was cut short.')
    return status, groups


def merged(groups, tag):
    out = {}
    for g, attrs in groups:
        if g == tag:
            out.update(attrs)
    return out


class Printer:
    """One printer at one address."""

    def __init__(self, address, port=631, path='/ipp/print', tls=False):
        self.address, self.port, self.path, self.tls = home_address(address), int(port), path, bool(tls)
        if not path.startswith('/') or len(path) > 200 or not path.isprintable() or ' ' in path:
            raise PrinterError('refused', 'The printer\'s path isn\'t one.')
        self.uri = f'{"ipps" if tls else "ipp"}://{self.address}:{self.port}{path}'

    def _connect(self, timeout):
        if self.tls:
            # A printer's certificate is its own, signed by nobody. This keeps the page from being read off the Wi-Fi; it
            # doesn't prove who the printer is. (Queue checks its UUID.)
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            return http.client.HTTPSConnection(self.address, self.port, timeout=timeout, context=ctx)
        return http.client.HTTPConnection(self.address, self.port, timeout=timeout)

    def ask(self, op, operation=b'', job=b'', body=None, timeout=5):
        """(status, groups), or PrinterError. body: an open file, sent after the request."""
        head = message(op, self.uri, operation, job)
        c = self._connect(timeout)
        sent = False
        try:
            c.connect()
            c.putrequest('POST', self.path, skip_accept_encoding=True)
            c.putheader('Content-Type', 'application/ipp')
            c.putheader('Content-Length', str(len(head) + (os.fstat(body.fileno()).st_size if body else 0)))
            c.endheaders()
            sent = body is not None
            c.send(head)
            if body:
                c.sock.settimeout(120)   # a printer takes the pages as fast as it can print them
                body.seek(0)
                while True:
                    part = body.read(65536)
                    if not part:
                        break
                    c.send(part)
            r = c.getresponse()
            data = r.read(MAX_ANSWER)
            if r.status != 200:
                raise PrinterError('refused', f'The printer answered with an error (HTTP {r.status}).')
        except (OSError, http.client.HTTPException) as e:
            why = 'took too long' if isinstance(e, socket.timeout) else type(e).__name__
            if sent:
                raise PrinterError('lost', f'The printer broke off while the job was going out ({why}).')
            raise PrinterError('offline', f'The printer isn\'t answering ({why}).')
        finally:
            c.close()
        return parse(data)

    def _checked(self, *a, **k):
        status, groups = self.ask(*a, **k)
        if status < 0x100:
            return groups
        said = merged(groups, OPERATION).get('status-message', [''])[0][:160]
        if status in (0x0506, 0x0507, 0x0505, 0x0502):  # not accepting, busy, temporary error, unavailable
            raise PrinterError('busy', f'The printer is busy. {said}'.strip())
        if status in (0x0406, 0x0407):
            raise PrinterError('gone', 'The printer doesn\'t know that job.')
        raise PrinterError('refused', f'The printer refused (IPP 0x{status:04x}). {said}'.strip())

    def about(self, timeout=5):
        """What it says about itself: {name: [values]}."""
        a = merged(self._checked(GET_PRINTER, attr(NAME, 'requesting-user-name', USER) + attr(KEYWORD, 'requested-attributes', *WANTED),
                                 timeout=timeout), PRINTER)
        return {k: v for k, v in a.items() if k in WANTED}

    def print(self, f, mime, title, options, color_modes=()):
        """Send an open file as a job: the printer's job id."""
        job = attr(INTEGER, 'copies', options['copies']) if options['copies'] > 1 else b''
        job += attr(KEYWORD, 'media', options['media']) + attr(KEYWORD, 'sides', options['sides'])
        if color_modes and ('color' if options['color'] else 'monochrome') in color_modes:
            job += attr(KEYWORD, 'print-color-mode', 'color' if options['color'] else 'monochrome')
        g = self._checked(PRINT_JOB, attr(NAME, 'requesting-user-name', USER) + attr(NAME, 'job-name', title)
                          + attr(MIME, 'document-format', mime), job, body=f, timeout=15)
        got = merged(g, JOB).get('job-id')
        if not got:
            raise PrinterError('lost', 'The printer took the job without saying its number.')
        return got[0]

    def job(self, n, timeout=5):
        return merged(self._checked(GET_JOB, attr(INTEGER, 'job-id', n) + attr(NAME, 'requesting-user-name', USER),
                                    timeout=timeout), JOB)

    def find_job(self, title):
        """The number of the job by this name, or None: whether one that broke off arrived after all."""
        for which in ('not-completed', 'completed'):
            g = self._checked(GET_JOBS, attr(NAME, 'requesting-user-name', USER) + attr(INTEGER, 'limit', 50)
                              + attr(KEYWORD, 'which-jobs', which)
                              + attr(KEYWORD, 'requested-attributes', 'job-id', 'job-name', 'job-state'))
            for tag, a in g:
                if tag == JOB and a.get('job-name') == [title] and a.get('job-id'):
                    return a['job-id'][0]
        return None

    def cancel(self, n):
        self._checked(CANCEL_JOB, attr(INTEGER, 'job-id', n) + attr(NAME, 'requesting-user-name', USER))
