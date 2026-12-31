#!/usr/bin/env python3
"""
The print_queue device module: prints a PDF, a picture or plain text on an ordinary paper printer on the home network.
It speaks IPP to the printer itself, so there's no CUPS and no driver; the printers it works with are in supported.json.

What it keeps, in /var/lib/device-modules/print_queue: settings.json, printer.json (the chosen one), jobs.json (names,
pages and how each went) and pages/, which holds a job's pages only until the job is over.
"""
import hashlib, io, json, os, re, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')
import device_module as dm, ipp, jobs as J, mdns

SETTINGS = {'paper': 'letter', 'color': True, 'two_sided': False, 'page_limit': 20}
LIMIT = (5, 200)
MAX_TEXT = 40000
PAGES = re.compile(r'^\d{1,4}(-\d{1,4})?(,\d{1,4}(-\d{1,4})?){0,30}$')
PICTURES = ((b'\xff\xd8\xff', 'JPEG'), (b'\x89PNG\r\n', 'PNG'), (b'GIF8', 'GIF'), (b'BM', 'BMP'), (b'II*\0', 'TIFF'), (b'MM\0*', 'TIFF'))
ANSWER_IN = 2.5   # seconds a tool waits for something slower: Kyle waits about 4


def kind_of(head):
    """pdf or image by its first bytes, never by its name."""
    if b'%PDF-' in head[:1024]:
        return 'pdf'
    if any(head.startswith(m) for m, _ in PICTURES) or (head[:4] == b'RIFF' and head[8:12] == b'WEBP'):
        return 'image'
    return None


def load(path, default):
    try:
        with open(path) as f:
            v = json.load(f)
        return {**default, **v} if isinstance(default, dict) else v
    except (OSError, ValueError, TypeError):
        return dict(default) if isinstance(default, dict) else default


class PrintQueue:
    def __init__(self, m, search=mdns.search, printer=ipp.Printer, sandbox=None, now=time.time, sleep=time.sleep):
        self.m, self.search, self.Printer, self.now = m, search, printer, now
        at = lambda f: os.path.join(m.state_dir, f)
        self.settings_path, self.printer_path = at('settings.json'), at('printer.json')
        self.settings = load(self.settings_path, SETTINGS)
        self.chosen = load(self.printer_path, None)
        self.supported = load(os.path.join(HERE, 'supported.json'), [])
        self.found, self.searching, self.searched, self.looked = {}, False, 0, 0
        self.trouble = None
        self.lock = threading.RLock()
        self.queue = J.Queue(m.state_dir, HERE, sandbox or m.sandbox, self.current, lambda: self.settings, m.notice, dm.private_write, dm.log, now, sleep)
        self.queue.moved = self.look_again
        m.busy = self.queue.busy
        self.tools()

    # ---- printers

    def entry(self, model):
        return next((s for s in self.supported if re.match(s['match'], model or '')), None)

    def current(self):
        c = self.chosen
        return c and {'name': c['name'], 'send': c.get('send'), 'at': self.Printer(c['address'], c['port'], c['path'], c['tls'])}

    @staticmethod
    def key(p):
        return 'c' + hashlib.sha256((p['uuid'] or p['name']).encode()).hexdigest()[:8]

    def heard(self, printers):
        with self.lock:
            for p in printers:
                k = self.key(p)
                # A printer that offers both is reached the encrypted way.
                if k not in self.found or p['tls'] or not self.found[k]['tls']:
                    self.found[k] = {**p, 'heard': self.now()}

    def _search(self, wait):
        try:
            got = self.search(wait, on_heard=self.heard)
            self.heard(got)
            self.trouble = None
            dm.log('search:', len(got), 'printers in', wait, 's')
        except OSError as e:
            self.trouble = f'This Pi\'s network isn\'t ready ({e.strerror or e}).'
        finally:
            self.searched, self.searching = self.now(), False

    def start_search(self, wait=20):
        with self.lock:
            if self.searching:
                return None
            self.searching = True
        t = threading.Thread(target=self._search, args=(wait,), daemon=True)
        t.start()
        return t

    def look_again(self):
        """The chosen printer isn't at its address: it may have a new one. Looked for by its UUID, once a minute."""
        c = self.chosen
        if not c or not c.get('uuid') or self.now() - self.looked < 60:
            return
        self.looked = self.now()
        t = self.start_search(15)
        if t:
            t.join(20)
        p = next((p for p in list(self.found.values()) if p['uuid'] == c['uuid']), None)
        if p and self.chosen is c and (p['address'], p['port'], p['path'], p['tls']) != (c['address'], c['port'], c['path'], c['tls']):
            try:
                self.check_same(p, c['uuid'])
            except ipp.PrinterError:
                return
            dm.log('the printer moved to', p['address'])
            self.choose({**c, **{k: p[k] for k in ('address', 'port', 'path', 'tls')}})

    def check_same(self, p, uuid):
        a = self.Printer(p['address'], p['port'], p['path'], p['tls']).about(ANSWER_IN)
        if a.get('printer-uuid', [''])[0].lower().replace('urn:uuid:', '') != uuid:
            raise ipp.PrinterError('refused', 'Another printer answers there.')

    def choose(self, c):
        self.chosen = c
        dm.private_write(self.printer_path, json.dumps(c))

    def listed(self):
        with self.lock:
            out = [{'id': k, 'name': p['name'], 'model': p['model'], 'address': p['address'], 'supported': bool(self.entry(p['model']))} for k, p in self.found.items()]
        return sorted(out, key=lambda p: (not p['supported'], p['name']))[:40]

    # ---- answers

    def printer_now(self):
        if not self.chosen:
            return {'chosen': False, 'what_next': 'No printer is chosen: print_queue.find, let the person pick, print_queue.use.'}
        out = {'name': self.chosen['name'], 'model': self.chosen['model']}
        try:
            a = self.current()['at'].about(ANSWER_IN)
        except ipp.PrinterError as e:
            return {**out, 'state': 'not answering', 'why': f'{e} It may be asleep or off. Jobs wait for it up to an hour.'}
        bad = J.problem(a)
        out['state'] = 'needs attention' if bad else {3: 'idle', 4: 'printing', 5: 'stopped'}.get(a.get('printer-state', [3])[0], 'idle')
        if bad:
            out['why'] = bad
        warn = [r for r in a.get('printer-state-reasons', []) if isinstance(r, str) and r != 'none']
        if warn:
            out['it_says'] = warn[:8]
        if a.get('media-ready'):
            out['paper_loaded'] = a['media-ready'][:6]
            if J.MEDIA[self.settings['paper']][0] not in a['media-ready']:
                out['paper_note'] = f'The setting is {self.settings["paper"]}, which the printer doesn\'t say it has.'
        levels = [{'name': n, 'percent': v} for n, v in zip(a.get('marker-names', []), a.get('marker-levels', [])) if isinstance(v, int) and v >= 0]
        if levels:
            out['ink'] = levels[:8]
        return out

    def settle(self, job):
        """The job as it is after a moment: long enough for a short one to be ready."""
        end = time.monotonic() + ANSWER_IN
        while job['state'] == 'preparing' and time.monotonic() < end:
            time.sleep(0.1)
        out = self.queue.show(job)
        if not self.chosen:
            out['note'] = 'No printer is chosen yet, so it waits.'
        return out

    def options(self, a):
        s = self.settings
        copies = a.get('copies', 1)
        if isinstance(copies, bool) or not isinstance(copies, (int, float)) or copies != int(copies) or not 1 <= copies <= 99:
            raise dm.ToolError('bad_args', 'copies is 1 to 99.')
        pages = str(a.get('pages') or '').replace(' ', '')
        if pages and not PAGES.match(pages):
            raise dm.ToolError('bad_args', 'pages is like "1-3,5".')
        size, sides = a.get('size') or s['paper'], a.get('two_sided') or ('long_edge' if s['two_sided'] else 'no')
        if size not in J.MEDIA or sides not in J.SIDES:
            raise dm.ToolError('bad_args', 'size is letter, legal or a4; two_sided is no, long_edge or short_edge.')
        return {'copies': int(copies), 'pages': pages, 'size': size, 'two_sided': sides, 'color': bool(a.get('color', s['color'])), 'fit': bool(a.get('fit', True))}

    def print(self, a):
        given = [k for k in ('file', 'text', 'job') if a.get(k)]
        if len(given) != 1:
            raise dm.ToolError('bad_args', 'Give one of file, text or job.')
        if a.get('job'):
            return self.queue.show(self.queue.confirm(a['job'], a.get('confirm_pages')))
        o = self.options(a)
        if a.get('text'):
            text = str(a['text'])
            if len(text) > MAX_TEXT or not text.strip():
                raise dm.ToolError('bad_args', f'text is up to {MAX_TEXT} characters. Send something longer as a PDF.')
            data = text.encode('utf-8', 'replace')
            kind, src, digest, title = 'text', io.BytesIO(data), hashlib.sha256(data).hexdigest(), a.get('title') or text.strip().split('\n')[0]
            return self.settle(self.queue.add(kind, src, title, digest, o, bool(a.get('again'))))
        f = a['file']
        if not isinstance(f, dm.File):
            raise dm.ToolError('bad_args', 'file is the id of a file you sent.')
        with f.open() as src:
            kind = kind_of(src.read(1024))
            if not kind:
                raise dm.ToolError('bad_file', 'It prints PDF, JPEG, PNG, WebP, GIF, BMP and TIFF. Make a PDF of anything else first.')
            src.seek(0)
            job = self.queue.add(kind, src, a.get('title') or f.name, f.sha256, o, bool(a.get('again')))
        return self.settle(job)

    def set(self, a):
        new = dict(self.settings)
        for k, v in a.items():
            if k == 'paper' and v in J.MEDIA or k in ('color', 'two_sided') and isinstance(v, bool):
                new[k] = v
            elif k == 'page_limit' and isinstance(v, (int, float)) and not isinstance(v, bool) and LIMIT[0] <= v <= LIMIT[1]:
                new[k] = int(v)
            else:
                raise dm.ToolError('bad_args', f'{k}: paper is letter, legal or a4; color and two_sided are true or false; page_limit is {LIMIT[0]} to {LIMIT[1]}.')
        if new != self.settings:
            dm.private_write(self.settings_path, json.dumps(new))
            self.settings = new
        return {'printer': self.chosen['name'][:40] if self.chosen else 'None yet: ask your AI', **self.settings}

    def tools(self):
        m, text = self.m, lambda d, n=80, **k: {'type': 'string', 'description': d, 'maxLength': n, **k}

        def tool(action, about, args=None, ttl=15):
            def add(fn):
                def run(a):
                    try:
                        return fn({k: v for k, v in a.items() if v is not None})
                    except (J.Refused, ipp.PrinterError) as e:
                        raise dm.ToolError(e.code, str(e))
                m.add_tool({'name': f'{m.name}.{action}', 'about': about, **({'args': args} if args else {}), 'ttl': ttl}, run)
            return add

        @tool('status', 'The chosen printer (state, what\'s wrong, paper loaded, ink), the jobs in the queue and the last ones. With job: just that one.',
              {'job': text('A job\'s id.', 20)})
        def status(a):
            q = self.queue
            if a.get('job'):
                return q.show(q.get(a['job']))
            with q.lock:
                open_, over = [q.show(j) for j in q.jobs if j['state'] not in J.ENDS], [q.show(j) for j in q.jobs if j['state'] in J.ENDS]
            return {'printer': self.printer_now(), 'queue': open_, 'recent': over[:-9:-1], 'settings': self.set({})}

        @tool('find', 'The printers on the home network and which of them this module supports. Searches for about 20 seconds: while it says searching, call it again. '
              'With address: look at one printer that isn\'t found by itself.', {'address': text('The printer\'s own address, like 192.168.1.20.', 40)})
        def find(a):
            if a.get('address'):
                at = self.Printer(a['address'])
                got = at.about(ANSWER_IN)
                model = got.get('printer-make-and-model', [''])[0]
                self.heard([{'name': model or at.address, 'address': at.address, 'port': at.port, 'path': at.path, 'tls': at.tls, 'model': model,
                             'uuid': got.get('printer-uuid', [''])[0].lower().replace('urn:uuid:', '')}])
            else:
                if not self.searching and self.now() - self.searched > 20:
                    with self.lock:   # one that answered a minute ago is still there, even if this search misses it
                        self.found = {k: p for k, p in self.found.items() if self.now() - p['heard'] < 600}
                    self.start_search()
                end = time.monotonic() + ANSWER_IN
                while self.searching and time.monotonic() < end:
                    time.sleep(0.1)
            out = {'printers': self.listed(), 'searching': self.searching, 'supported_models': [s['name'] for s in self.supported]}
            if self.trouble:
                out['why'] = self.trouble
            elif not out['printers'] and not self.searching:
                out['why'] = 'No printer answered. It may be off, asleep or on another network. If you know its address, give it.'
            return out

        @tool('use', 'Choose the printer, by its id from print_queue.find. The person picks which.', {'printer': text('Its id.', 20, required=True)})
        def use(a):
            p = self.found.get(a.get('printer'))
            if not p:
                raise dm.ToolError('unknown', 'No printer by that id: print_queue.find first.')
            got = self.Printer(p['address'], p['port'], p['path'], p['tls']).about(ANSWER_IN)
            model = got.get('printer-make-and-model', [p['model']])[0]
            s = self.entry(model) or self.entry(p['model'])
            if not s:
                raise dm.ToolError('unsupported', f'{p["model"] or p["name"]} isn\'t supported yet. Supported: {", ".join(x["name"] for x in self.supported)}.')
            if self.queue.busy() and self.chosen:
                raise dm.ToolError('busy', 'It\'s printing. Change the printer when that\'s done.')
            self.choose({**{k: p[k] for k in ('name', 'address', 'port', 'path', 'tls')}, 'model': p['model'] or model,
                         'uuid': got.get('printer-uuid', [p['uuid']])[0].lower().replace('urn:uuid:', ''), 'send': s.get('send')})
            return {'printer': self.printer_now(), 'what_next': 'print_queue.test_page, if the person wants to see it work.'}

        @tool('print', 'Print a PDF or picture (file), or plain text (text). Answers with the job; follow it with print_queue.status. A job over the page limit '
              'comes back as needs_ok: ask the person, then call this with job and confirm_pages.', {
                  'file': {'type': 'file', 'description': 'The PDF, JPEG, PNG, WebP, GIF, BMP or TIFF, as a file id.'},
                  'text': text('Plain text to print, with line breaks, instead of a file.', MAX_TEXT),
                  'title': text('What to call the job. Default: the file\'s name.'),
                  'copies': {'type': 'number', 'description': 'Default 1.', 'min': 1, 'max': 99},
                  'pages': text('Only these pages, like "1-3,5". Default all.', 100),
                  'color': {'type': 'boolean', 'description': 'false prints in black and white. Default: the setting.'},
                  'two_sided': {'type': 'string', 'enum': ['no', 'long_edge', 'short_edge'], 'description': 'long_edge turns like a book, short_edge like a notepad. Default: the setting.'},
                  'size': {'type': 'string', 'enum': ['letter', 'legal', 'a4'], 'description': 'The paper. Default: the setting.'},
                  'fit': {'type': 'boolean', 'description': 'Fit each page to the paper (default). false prints at its real size.'},
                  'again': {'type': 'boolean', 'description': 'Print the same thing a second time on purpose, within 2 minutes.'},
                  'job': text('A job that needs_ok.', 20),
                  'confirm_pages': {'type': 'number', 'description': 'With job: how many pages the person said yes to, pages times copies.'}})
        def print_(a):
            return self.print(a)

        @tool('cancel', 'Cancel a job, also one the printer has. Pages already printed stay printed.', {'job': text('The job\'s id.', 20, required=True)})
        def cancel(a):
            return self.queue.show(self.queue.cancel(a.get('job')))

        @tool('settings', 'The settings, or change them: paper, color, two_sided (long edge) and page_limit, the most pages printed without asking the person.', {
            'paper': {'type': 'string', 'enum': ['letter', 'legal', 'a4'], 'description': 'The paper in the printer.'},
            'color': {'type': 'boolean', 'description': 'Print in color.'},
            'two_sided': {'type': 'boolean', 'description': 'Print on both sides.'},
            'page_limit': {'type': 'number', 'description': 'Ask the person above this many pages. Change it only when they ask.', 'min': LIMIT[0], 'max': LIMIT[1]}})
        def settings(a):
            return self.set(a)

        @tool('test_page', 'Print one test page: a frame, colors and small text.')
        def test_page(a):
            if not self.chosen:
                raise dm.ToolError('no_printer', 'Choose a printer first: ask your AI to find it.')
            name = self.chosen['name'].encode()
            return self.settle(self.queue.add('test', io.BytesIO(name), 'Test page', 'test', {**self.options({}), 'two_sided': 'no'}))


def main():
    m = dm.Module(folder=HERE)
    q = PrintQueue(m)
    threading.Thread(target=q.queue.run, daemon=True).start()
    m.serve()


if __name__ == '__main__':
    main()
