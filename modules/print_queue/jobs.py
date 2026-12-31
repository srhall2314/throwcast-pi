"""
jobs: the queue. Each job is made into clean pages in the sandbox, held if it's longer than the owner's page limit, sent
to the printer in its turn, and followed until the paper is out. One at a time, in order, and kept on disk, so a
restart carries on. A job that may already have reached the printer is never sent again by itself.

States: preparing, needs_ok (over the page limit: a person says yes or no), waiting, sending, printing, and the ends:
done, failed, cancelled, uncertain (it may have printed).
"""
import json, os, re, shutil, threading, time

import ipp

ENDS = ('done', 'failed', 'cancelled', 'uncertain')
WAIT_MAX = 3600          # seconds a job waits for a printer that's off, or for the person's yes
TWICE = 120              # the same thing again within this many seconds is probably an AI that tried again
STUCK = 60               # seconds a printer has a problem before the owner hears of it
LOST_MAX = 900           # seconds without a word from the printer while it has a job
FOLLOW_MAX = 12 * 3600
KEEP = 50                # ended jobs remembered: name, pages and how it went, never the pages
MIN_FREE = 500 * 1024 * 1024
MAX_WAITING = 20
MEDIA = {'letter': ('na_letter_8.5x11in', 612, 792), 'legal': ('na_legal_8.5x14in', 612, 1008), 'a4': ('iso_a4_210x297mm', 595.276, 841.89)}
SIDES = {'no': 'one-sided', 'long_edge': 'two-sided-long-edge', 'short_edge': 'two-sided-short-edge'}
PROBLEMS = (('media-jam', 'Paper is jammed.'), ('media-empty', 'It\'s out of paper.'), ('media-needed', 'It needs paper, or the right size of it.'),
            ('door-open', 'A door is open.'), ('cover-open', 'A cover is open.'), ('toner-empty', 'It\'s out of toner.'),
            ('marker-supply-empty', 'It\'s out of ink.'), ('input-tray-missing', 'The paper tray is out.'),
            ('output-area-full', 'The output tray is full.'), ('paused', 'It\'s paused.'), ('stopped', 'It has stopped.'))


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def problem(about):
    """What a person must fix at the printer, in a sentence, or None. Warnings (toner low) aren't problems."""
    reasons = [r for r in about.get('printer-state-reasons', []) if isinstance(r, str) and not r.endswith(('-warning', '-report'))]
    for key, words in PROBLEMS:
        if any(r == key or r == key + '-error' for r in reasons):
            return words
    if about.get('printer-state', [3])[0] == 5:
        return 'It has stopped' + (f' ({", ".join(reasons)[:120]}).' if [r for r in reasons if r != 'none'] else '.')
    return None


def page_count(path):
    """How many pages are in the PDF Ghostscript just wrote: its page tree is plain text at PDF 1.4, and /Count on the
    root of the tree is the largest."""
    with open(path, 'rb') as f:
        d = f.read()
    return max((int(n) for n in re.findall(rb'/Type\s*/Pages\b[^>]*?/Count (\d{1,6})', d)), default=0)


class Queue:
    def __init__(self, folder, here, sandbox, printer, settings, notice, write, log=print, now=time.time, sleep=time.sleep):
        """printer(): the chosen printer {'name', 'send'} with its open ipp.Printer as 'at', or None; moved(): it stopped
        answering at its address, look for it again. sandbox(job, args, files) is Module.sandbox."""
        self.folder, self.here, self.sandbox, self.printer, self.settings = folder, here, sandbox, printer, settings
        self.notice, self.write, self.log, self.now, self.sleep = notice, write, log, now, sleep
        self.moved = lambda: None
        self.path = os.path.join(folder, 'jobs.json')
        self.files = os.path.join(folder, 'pages')
        os.makedirs(self.files, mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.jobs, self.last, self.trouble = [], None, None
        try:
            with open(self.path) as f:
                self.jobs = [j for j in json.load(f) if isinstance(j, dict) and j.get('id') and j.get('state')]
        except (OSError, ValueError, TypeError):
            pass
        for j in self.jobs:
            if j['state'] == 'preparing' and not os.path.exists(self._p(j, 'in')):
                self._end(j, 'failed', 'The Pi restarted before the file was saved.')
        self._save()

    # ---- what an AI asks for

    def _p(self, job, what):
        return os.path.join(self.files, f'{job["id"]}.{what}')

    def _save(self):
        with self.lock:
            ended = [j for j in self.jobs if j['state'] in ENDS]
            for j in ended[:-KEEP]:
                self.jobs.remove(j)
            self.write(self.path, json.dumps(self.jobs))
            keep = {j['id'] for j in self.jobs if j['state'] not in ENDS}
            for f in os.listdir(self.files):
                if f.split('.')[0] not in keep:
                    os.unlink(os.path.join(self.files, f))

    def get(self, jid):
        with self.lock:
            for j in self.jobs:
                if j['id'] == jid:
                    return j
        raise Refused('unknown', f'There\'s no job {str(jid)[:20]}.')

    def add(self, kind, source, title, digest, o, again=False):
        """A new job. kind: pdf, image, text or test; source: an open file."""
        with self.lock:
            if not again:
                for j in reversed(self.jobs):
                    if j['digest'] == digest and self.now() - j['at'] < TWICE and j['state'] not in ('failed', 'cancelled'):
                        raise Refused('twice', f'That was just sent, as job {j["id"]} ({j["state"]}). To print it a second time, say again: true.')
            if len([j for j in self.jobs if j['state'] not in ENDS]) >= MAX_WAITING:
                raise Refused('full', f'{MAX_WAITING} jobs are waiting already.')
            if shutil.disk_usage(self.files).free < MIN_FREE:
                raise Refused('full', 'The Pi is almost out of space.')
            job = {'id': 'p' + os.urandom(4).hex(), 'title': ' '.join(str(title).split())[:80] or 'Untitled', 'kind': kind, 'state': 'preparing',
                   'at': self.now(), 'since': self.now(), 'digest': digest, 'o': o}
            with open(self._p(job, 'in'), 'wb') as f:
                shutil.copyfileobj(source, f)
            self.jobs.append(job)
            self._save()
            self.wake.notify_all()
            return job

    def confirm(self, jid, pages):
        with self.lock:
            j = self.get(jid)
            if j['state'] != 'needs_ok':
                raise Refused('bad_args', f'That job isn\'t waiting for a yes: it\'s {j["state"]}.')
            if pages != self.total(j):
                raise Refused('bad_args', f'It\'s {self.total(j)} pages. confirm_pages is the number the person said yes to.')
            self._to(j, 'waiting')
            self.wake.notify_all()
            return j

    def cancel(self, jid):
        with self.lock:
            j = self.get(jid)
            if j['state'] in ENDS:
                raise Refused('bad_args', f'That job is over: {j["state"]}.')
            if j['state'] in ('needs_ok', 'waiting') or (j['state'] == 'preparing' and not j.get('busy')):
                self._end(j, 'cancelled')
            else:
                j['stop'] = True   # the worker has it: it cancels on the printer too
                self._save()
            self.wake.notify_all()
            return j

    @staticmethod
    def total(j):
        return j.get('pages', 0) * j['o']['copies']

    def show(self, j):
        out = {'job': j['id'], 'title': j['title'], 'state': j['state'], 'sent_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(j['at']))}
        if j.get('pages'):
            out['pages'] = j['pages']
            if j['o']['copies'] > 1:
                out.update(copies=j['o']['copies'], pages_in_all=self.total(j))
        if j.get('why'):
            out['why'] = j['why']
        if j.get('stop') and j['state'] not in ENDS:
            out['cancelling'] = True
        if j['state'] == 'needs_ok':
            out['why'] = f'{self.total(j)} pages is over the limit of {self.settings()["page_limit"]}. Ask the person, then print with job and confirm_pages.'
        return out

    def busy(self):
        with self.lock:
            return any(j['state'] in ('sending', 'printing') or j.get('busy') for j in self.jobs)

    # ---- the worker

    def _to(self, j, state, why=None):
        with self.lock:
            j.update(state=state, since=self.now())
            j.pop('why', None)
            if why:
                j['why'] = why
            self._save()

    def _end(self, j, state, why=None, tell=False):
        with self.lock:
            j.pop('stop', None)
            j.pop('busy', None)
            j.update(state=state, since=self.now())
            j.pop('why', None)
            if why:
                j['why'] = why
            self._save()
        self.log('job', j['id'], state, why or '')
        if tell:
            title = {'failed': 'didn\'t print', 'uncertain': 'may not have printed'}.get(state, state)
            self.notice(f'{j["id"]}.{state}', state, f'"{j["title"]}" {title}', why or '')

    def run(self):
        while True:
            try:
                if not self.step():
                    with self.lock:
                        self.wake.wait(5)
            except Exception as e:   # a job must not stop the ones behind it
                self.log('queue:', type(e).__name__, str(e)[:200])
                with self.lock:
                    bad = next((j for j in self.jobs if j.get('busy') or j['state'] in ('sending', 'printing')), None)
                if bad:
                    self._end(bad, 'uncertain' if bad['state'] != 'preparing' else 'failed', 'Something went wrong on the Pi.', tell=True)
                self.sleep(5)

    def step(self):
        """Do the next thing there is to do: True when something was done."""
        now = self.now()
        with self.lock:
            for j in [j for j in self.jobs if j['state'] in ('needs_ok', 'waiting') and now - j['since'] > WAIT_MAX]:
                if j['state'] == 'needs_ok':
                    self._end(j, 'cancelled', 'Nobody said yes within an hour.')
                else:
                    self._end(j, 'failed', f'The printer didn\'t take it within an hour, so it was dropped. {self.trouble or ""}'.strip(), tell=True)
            j = next((j for j in self.jobs if j['state'] in ('sending', 'printing')), None)
            if not j:
                j = next((j for j in self.jobs if j['state'] == 'preparing'), None)
                if j:
                    j['busy'] = True
            if not j:
                j = next((j for j in self.jobs if j['state'] == 'waiting'), None)
        if not j:
            return False
        if j['state'] == 'preparing':
            self.prepare(j)
            return True
        if j['state'] == 'waiting':
            return self.send(j)
        self.follow(j)               # it was going out or printing when the Pi restarted
        return True

    def _sandbox(self, job, args, src, dst, extra=None):
        """Run it with src as in and dst as out; Refused with its own words when it couldn't."""
        fds = []
        try:
            files = [(src, 'in.bin', 'r')] + ([(extra, os.path.basename(extra), 'r')] if extra else [])
            handed = []
            for path, name, mode in files:
                fds.append(os.open(path, os.O_RDONLY))
                handed.append((fds[-1], name, mode))
            fds.append(os.open(dst, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600))
            handed.append((fds[-1], 'out.bin', 'w'))
            r = self.sandbox(job, args, handed)
        finally:
            for fd in fds:
                os.close(fd)
        if r.get('rc') == 3 and job == 'page':
            raise Refused('bad_file', r.get('tail') or 'It can\'t be read.')
        if r.get('rc') != 0 or not os.path.getsize(dst):
            self.log('sandbox', job, r.get('rc'), r.get('tail'))
            raise Refused('bad_file', 'The file can\'t be read. It may be damaged, or locked with a password. If you asked for some pages, check it has them.')

    def prepare(self, j):
        o = j['o']
        try:
            src, clean = self._p(j, 'in'), self._p(j, 'pdf')
            if j['kind'] != 'pdf':
                self._sandbox('page', ['/work/pages.py', j['kind'], o['size'], '/work/in.bin', '/work/out.bin'] + ([] if o['fit'] else ['actual']) + ([] if o['color'] else ['gray']),
                              src, self._p(j, 'page'), os.path.join(self.here, 'pages.py'))
                src = self._p(j, 'page')
            # Written anew by Ghostscript, whatever it was: the printer never gets somebody else's file, and every page
            # is on the paper it will come out on.
            _, w, h = MEDIA[o['size']]
            # A damaged file stops here: left to itself Ghostscript prints blank or missing pages.
            args = ['-q', '-dSAFER', '-dBATCH', '-dNOPAUSE', '-dPDFSTOPONERROR', '-sDEVICE=pdfwrite', '-dCompatibilityLevel=1.4', '-dFIXEDMEDIA', '-dShowAnnots=true',
                    f'-dDEVICEWIDTHPOINTS={w}', f'-dDEVICEHEIGHTPOINTS={h}']
            if o['fit'] or j['kind'] != 'pdf':
                args.append('-dPDFFitPage')
            if o['pages']:
                args.append(f'-sPageList={o["pages"]}')
            self._sandbox('gs', args + ['-sOutputFile=/work/out.bin', '/work/in.bin'], src, clean)
            n = page_count(clean)
            if not n:
                raise Refused('bad_file', 'It has no pages.')
            with self.lock:
                j['pages'] = n
                j.pop('busy', None)
                if j.get('stop'):
                    return self._end(j, 'cancelled')
                over = self.total(j) > self.settings()['page_limit'] and j['kind'] != 'test'
                self._to(j, 'needs_ok' if over else 'waiting')
            for x in (self._p(j, 'in'), self._p(j, 'page')):
                if os.path.exists(x):
                    os.unlink(x)
        except Refused as e:
            self._end(j, 'cancelled' if j.get('stop') else 'failed', None if j.get('stop') else str(e))
        except Exception as e:       # the root service: no Ghostscript yet, or it timed out
            self.log('prepare:', type(e).__name__, str(e)[:200])
            self._end(j, 'failed', f'The Pi couldn\'t make the pages: {str(e)[:160]}')

    def document(self, j, about, how):
        """(the file to send, its type) as this printer wants it."""
        formats = about.get('document-format-supported', [])
        pdf = self._p(j, 'pdf')
        limit = about.get('pdf-k-octets-supported', [None])[0]
        # Black and white is the printer's own work: Ghostscript took 9 s a picture to do it on a Pi 4. A printer that can't
        # gets gray pictures of the pages instead.
        gray = j['o']['color'] or 'monochrome' in about.get('print-color-mode-supported', [])
        if how == 'pdf' and gray and 'application/pdf' in formats and not (isinstance(limit, tuple) and limit[1] and os.path.getsize(pdf) > limit[1] * 1024):
            return pdf, 'application/pdf'
        # Pictures of the pages, which every AirPrint printer takes.
        o, (_, w, h) = j['o'], MEDIA[j['o']['size']]
        if 'image/pwg-raster' in formats and about.get('pwg-raster-document-resolution-supported'):
            mime, device = 'image/pwg-raster', 'pwgraster'
            dpi = [r[0] for r in about['pwg-raster-document-resolution-supported'] if isinstance(r, tuple)]
            plain = 'sides-supported' not in about or about.get('pwg-raster-document-sheet-back', ['normal'])[0] == 'normal'
        elif 'image/urf' in formats:
            mime, device = 'image/urf', 'appleraster'
            urf = [str(x) for x in about.get('urf-supported', [])]
            dpi = [int(n) for x in urf if re.fullmatch(r'RS[0-9-]+', x) for n in x[2:].split('-') if n]
            plain = 'DM1' in urf or not any(x.startswith('DM') for x in urf)
        else:
            raise Refused('unsupported', 'The printer takes neither PDF nor pictures of pages.')
        if o['two_sided'] != 'no' and not plain:
            raise Refused('unsupported', 'Two-sided printing isn\'t supported on this printer yet.')
        res = 300 if 300 in dpi or not dpi else min(dpi)
        out = self._p(j, 'raster')
        self._sandbox('gs', ['-q', '-dSAFER', '-dBATCH', '-dNOPAUSE', f'-sDEVICE={device}', f'-r{res}', '-dFIXEDMEDIA', f'-dDEVICEWIDTHPOINTS={w}',
                             f'-dDEVICEHEIGHTPOINTS={h}', '-dcupsBitsPerColor=8', f'-dcupsColorSpace={19 if o["color"] else 18}',
                             f'-dDuplex={"false" if o["two_sided"] == "no" else "true"}', f'-dTumble={"true" if o["two_sided"] == "short_edge" else "false"}',
                             '-sOutputFile=/work/out.bin', '/work/in.bin'], pdf, out)
        if mime == 'image/urf':
            with open(out, 'r+b') as f:   # Ghostscript leaves the page count out
                f.seek(8)
                f.write(j['pages'].to_bytes(4, 'big'))
        return out, mime

    def send(self, j):
        """Send the job in front, or leave it waiting: True when it moved on."""
        p = self.printer()
        if not p:
            self.trouble = 'No printer is chosen.'
            return False
        try:
            about = p['at'].about()
            if about.get('printer-is-accepting-jobs', [True])[0] is False:
                raise ipp.PrinterError('busy', 'The printer isn\'t taking jobs now.')
            o = j['o']
            most = about.get('copies-supported', [(1, 1)])[0]
            if o['copies'] > 1 and isinstance(most, tuple) and o['copies'] > most[1]:
                raise Refused('unsupported', f'The printer makes up to {most[1]} copies at once.')
            if o['two_sided'] != 'no' and SIDES[o['two_sided']] not in about.get('sides-supported', []):
                raise Refused('unsupported', 'The printer can\'t print on both sides.')
            path, mime = self.document(j, about, p.get('send'))
        except ipp.PrinterError as e:
            if e.code in ('offline', 'busy'):
                return self._later(j, str(e), look=e.code == 'offline')
            self._end(j, 'failed', str(e), tell=True)
            return True
        except Refused as e:
            self._end(j, 'failed', str(e), tell=True)
            return True
        with self.lock:
            if j['state'] != 'waiting':      # cancelled meanwhile
                return True
            self._to(j, 'sending')
        self.trouble = None
        try:
            with open(path, 'rb') as f:
                n = p['at'].print(f, mime, self.name(j), {'copies': o['copies'], 'media': MEDIA[o['size']][0], 'sides': SIDES[o['two_sided']],
                                                          'color': o['color']}, about.get('print-color-mode-supported', []))
            j['number'] = n
            self._to(j, 'printing')
        except ipp.PrinterError as e:
            if e.code in ('offline', 'busy'):      # it never took it
                if j.get('stop'):
                    self._end(j, 'cancelled')
                    return True
                self._to(j, 'waiting')
                return self._later(j, str(e), look=e.code == 'offline')
            if e.code != 'lost':
                self._end(j, 'failed', str(e), tell=True)
                return True
        self.follow(j)
        return True

    @staticmethod
    def name(j):
        """What the printer's own list calls it: with the id, so it can be found again."""
        return f'{j["title"][:60]} ({j["id"]})'

    def _later(self, j, why, look=False):
        self.trouble = why
        with self.lock:
            if j['state'] == 'waiting':
                j['why'] = why
        if look:
            self.moved()
        return False

    def follow(self, j):
        """Watch a job the printer has, or may have, until it's over."""
        heard, began, bad, told = self.now(), self.now(), None, False
        while True:
            p = self.printer()
            try:
                if not p:
                    raise ipp.PrinterError('offline', 'No printer is chosen.')
                if not j.get('number'):
                    # It broke off while the job was going out, or the Pi restarted then: did it arrive?
                    n = p['at'].find_job(self.name(j))
                    if not n:
                        return self._end(j, 'uncertain', 'The connection to the printer broke while it was being sent. Look at the printer before sending it again.', tell=True)
                    j['number'] = n
                    self._to(j, 'printing')
                if j.get('stop') and not j.get('stopped'):
                    try:
                        p['at'].cancel(j['number'])
                        j['stopped'] = True
                    except ipp.PrinterError as e:
                        if e.code == 'offline':
                            raise
                        j['stopped'] = True   # too late: the state below says how it ended
                a = p['at'].job(j['number'])
                heard = self.now()
                state = a.get('job-state', [ipp.PROCESSING])[0]
                if state == ipp.COMPLETED:
                    return self._end(j, 'done')
                if state == ipp.CANCELED:
                    return self._end(j, 'cancelled', None if j.get('stop') else 'It was cancelled at the printer.')
                if state == ipp.ABORTED:
                    return self._end(j, 'failed', 'The printer gave up on it.', tell=True)
                about = p['at'].about()
                now_bad = problem(about)
                if now_bad and now_bad == bad and not told and self.now() - bad_since > STUCK:
                    told = True
                    self.notice(f'{j["id"]}.stuck', 'stuck', f'The printer needs you: {now_bad}', f'"{j["title"]}" is waiting in it.')
                if now_bad != bad:
                    bad, bad_since = now_bad, self.now()
                    with self.lock:
                        j.pop('why', None)
                        if bad:
                            j['why'] = bad
                        self._save()
            except ipp.PrinterError as e:
                if e.code == 'gone':
                    return self._end(j, 'done', 'The printer no longer lists it, so it should be out.')
                if self.now() - heard > LOST_MAX:
                    return self._end(j, 'uncertain', 'The printer stopped answering while it had this job. Look at the printer before sending it again.', tell=True)
                self.moved()
            if self.now() - began > FOLLOW_MAX:
                return self._end(j, 'uncertain', 'The printer had it for 12 hours without finishing.', tell=True)
            self.sleep(3)
