"""
mdns: the printers that announce themselves on the home network (AirPrint: _ipp._tcp and _ipps._tcp), asked with one
multicast question. Standard library only, and no avahi needed: the port is shared with the Pi's own.
"""
import socket, struct, time

MDNS = ('224.0.0.251', 5353)
SERVICES = ('_ipp._tcp.local', '_ipps._tcp.local')
A, PTR, TXT, SRV = 1, 12, 16, 33


def question(asks, to_us=True):
    """One packet asking for [(name labels, type)], answered to us, or to everybody."""
    q = b''.join(b''.join(bytes([len(p)]) + p for p in labels) + b'\0' + struct.pack('>2H', t, 0x8001 if to_us else 1) for labels, t in asks)
    return struct.pack('>6H', 0, 0, len(asks), 0, 0, 0) + q


def labels(name):
    return tuple(p.encode() for p in name.split('.'))


def read_name(d, i):
    """(labels, where the name ends). Compression pointers only go backwards, so a crafted packet can't loop."""
    out, end, last = [], None, len(d)
    while True:
        n = d[i]
        if n >= 0xC0:
            to = (n & 0x3F) << 8 | d[i + 1]
            if end is None:
                end = i + 2
            if to >= last:
                raise ValueError('a name that loops')
            i = last = to
        elif n == 0:
            return tuple(out), end if end is not None else i + 1
        elif n < 64 and len(out) < 128:
            if i + 1 + n > len(d):
                raise ValueError('cut short')
            out.append(d[i + 1:i + 1 + n])
            i += 1 + n
        else:
            raise ValueError('not a name')


def records(d):
    """The records of an answer: [(labels, type, value)]; an empty list for a question or anything broken."""
    out = []
    try:
        _, flags, qd, an, ns, ar = struct.unpack('>6H', d[:12])
        if not flags & 0x8000:
            return []
        i = 12
        for _ in range(qd):
            i = read_name(d, i)[1] + 4
        for _ in range(an + ns + ar):
            name, i = read_name(d, i)
            t, _, _, n = struct.unpack('>HHIH', d[i:i + 10])
            i += 10
            raw = d[i:i + n]
            if len(raw) < n:
                break
            if t == PTR:
                out.append((name, t, read_name(d, i)[0]))
            elif t == SRV:
                out.append((name, t, (struct.unpack('>H', raw[4:6])[0], read_name(d, i + 6)[0])))
            elif t == A and n == 4:
                out.append((name, t, socket.inet_ntoa(raw)))
            elif t == TXT:
                txt, j = {}, 0
                while j < len(raw):
                    k, eq, v = raw[j + 1:j + 1 + raw[j]].partition(b'=')
                    if eq:
                        txt.setdefault(k.decode('utf-8', 'replace').lower(), v.decode('utf-8', 'replace')[:200])
                    j += 1 + raw[j]
                out.append((name, t, txt))
            i += n
    except (struct.error, IndexError, ValueError):
        pass  # what was read before the broken part still counts
    return out


def mdns_socket():
    p = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        p.connect(MDNS)  # sends nothing: which of this Pi's addresses the question leaves from
        me = socket.inet_aton(p.getsockname()[0])
    finally:
        p.close()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('', MDNS[1]))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, me)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(MDNS[0]) + me)
    except OSError:
        s.close()
        raise
    return s


class Heard:
    """What has been announced so far."""

    def __init__(self):
        self.where, self.txt, self.addr, self.names = {}, {}, {}, []

    def add(self, packet, ip):
        for name, t, v in records(packet):
            low = tuple(x.lower() for x in name)
            if t == PTR and low in [labels(s) for s in SERVICES] and v not in self.names and len(self.names) < 64:
                self.names.append(v)
            elif t == SRV:
                self.where[low] = v
                # Its own address is in the packet itself: a printer that leaves out its A record is still found.
                self.addr.setdefault(tuple(x.lower() for x in v[1]), ip)
            elif t == TXT:
                self.txt[low] = v
            elif t == A:
                self.addr[low] = v

    def missing(self):
        """The questions left: a printer that was named without saying where it is."""
        asks = []
        for n in self.names:
            low = tuple(x.lower() for x in n)
            if low not in self.where:
                asks.append((n, SRV))
            if low not in self.txt:
                asks.append((n, TXT))
        return asks[:20]

    def printers(self):
        """[{name, address, port, path, tls, model, uuid}], one for each way to reach a printer."""
        out = []
        for n in self.names:
            low = tuple(x.lower() for x in n)
            if low not in self.where:
                continue
            port, host = self.where[low]
            ip = self.addr.get(tuple(x.lower() for x in host))
            txt = self.txt.get(low, {})
            if ip:
                out.append({'name': n[0].decode('utf-8', 'replace')[:80], 'address': ip, 'port': port,
                            'path': '/' + txt.get('rp', 'ipp/print').lstrip('/'), 'tls': low[1] == b'_ipps',
                            'model': txt.get('ty', ''), 'uuid': txt.get('uuid', '').lower().replace('urn:uuid:', '')})
        return out


def search(wait=20, make=mdns_socket, on_heard=lambda printers: None):
    """The printers that answer within wait seconds. on_heard gets the list so far each time it grows. OSError when the
    network isn't ready."""
    # Asked both ways in turn: on the first Pi a printer took 2 to 7 s to answer, and once didn't within 8.
    heard, s, to_us = Heard(), make(), True
    try:
        s.settimeout(0.3)
        end, asked, n = time.monotonic() + wait, -1e9, 0
        while time.monotonic() < end:
            if time.monotonic() - asked > 1:
                asked = time.monotonic()
                s.sendto(question([(labels(x), PTR) for x in SERVICES], to_us), MDNS)
                if heard.missing():
                    s.sendto(question(heard.missing(), to_us), MDNS)
                to_us = not to_us
            try:
                data, (ip, _) = s.recvfrom(9000)
            except socket.timeout:
                continue
            heard.add(data, ip)
            got = heard.printers()
            if len(got) > n:
                n = len(got)
                on_heard(got)
    finally:
        s.close()
    return heard.printers()
