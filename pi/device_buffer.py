#!/usr/bin/env python3
"""
device_buffer: what a device module saw while nobody was watching, kept on the Pi until someone asks. Standard library only.

Part of the device module kit (device_module.py beside it): any device module can use it for an
unattended process (a print, a charge, a long job on anything). Kyle isn't sent this as it happens: an AI checks in
(the module's status tool with `since`) and gets what came after its last look, in one answer.

- A job: open_job(kind, by?, meta?) ... close_job(outcome). One open at a time per module.
- Samples: sample(data), the module's own JSON, at most one per `sample_every` s in a job (and per `idle_every` s
  between jobs, so the last hours are there too).
- Events: event(name, data?), always kept (started, paused, error, finished: the module names them).
- since(cursor or ISO time): what came after, capped in size, with the cursor to ask from next time.
- summary(job): elapsed, % done, ETA, min and max of the numeric fields given, its events.

On disk, under dir/<module>/: one JSON-lines file per job and idle.jsonl. It survives restarts and reboots (an open job
is picked up again) and stays small: each job and the idle file have a cap, and the oldest closed jobs go first.
"""
import json, os, re, threading, time

ISO = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$')


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + f'.{int(round(t * 1000)) % 1000:03d}Z'


def parse_iso(s):
    import calendar
    base, _, frac = s.rstrip('Z').partition('.')
    return calendar.timegm(time.strptime(base, '%Y-%m-%dT%H:%M:%S')) + (float('0.' + frac) if frac else 0.0)


def path_get(d, path):
    for k in path.split('.'):
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def row_ok(r):
    """A row with the fields the buffer reads (review C11). Anything else in a file is skipped."""
    if not isinstance(r, dict) or not isinstance(r.get('n', 0), int) or isinstance(r.get('n', 0), bool):
        return False
    if not isinstance(r.get('t'), (int, float)) or isinstance(r.get('t'), bool):
        return False
    k = r.get('k')
    if k == 's':
        return isinstance(r.get('d'), dict)
    if k == 'e':
        return isinstance(r.get('name'), str) and (r.get('d') is None or isinstance(r.get('d'), dict))
    if k == 'open':
        return r.get('meta') is None or isinstance(r.get('meta'), dict)
    return k == 'close'


class Buffer:
    def __init__(self, root, module, sample_every=60, idle_every=600, fields=(), progress=None,
                 job_bytes=1_000_000, idle_bytes=300_000, total_bytes=4_000_000, clock=time.time):
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,29}', module):
            raise ValueError('module is a short lowercase name')
        self.dir = os.path.join(root, module)
        self.module, self.clock = module, clock
        self.sample_every, self.idle_every = sample_every, idle_every
        self.fields, self.progress = list(fields), progress
        self.job_bytes, self.idle_bytes, self.total_bytes = job_bytes, idle_bytes, total_bytes
        self.lock = threading.RLock()
        self.jobs = {}        # id -> {'id', 'kind', 'by', 'meta', 'started', 'ended', 'outcome', 'rows', 'bytes'}
        self.idle = []        # rows
        self.open = None      # the open job's id
        self.n = 0            # the cursor: counts up across everything kept
        self.last_sample = 0.0
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.load()

    # -- disk

    def _file(self, job_id):
        return os.path.join(self.dir, 'idle.jsonl' if job_id is None else f'job-{job_id}.jsonl')

    def load(self):
        for name in sorted(os.listdir(self.dir)):
            m = re.fullmatch(r'job-([A-Za-z0-9_-]+)\.jsonl', name)
            if not m and name != 'idle.jsonl':
                continue
            rows = []
            try:
                with open(os.path.join(self.dir, name)) as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue  # a line cut off by a power loss
                        # A row of the wrong shape is skipped, not fatal (review C11): the service must still start.
                        if row_ok(row):
                            rows.append(row)
            except OSError:
                continue
            for r in rows:
                self.n = max(self.n, r.get('n', 0))
            if not m:
                self.idle = [r for r in rows if r.get('k') in ('s', 'e')]
                continue
            head = next((r for r in rows if r.get('k') == 'open'), None)
            if not head:
                continue
            end = next((r for r in rows if r.get('k') == 'close'), None)
            self.jobs[m.group(1)] = {'id': m.group(1), 'kind': head.get('kind'), 'by': head.get('by'), 'meta': head.get('meta') or {},
                                     'started': head['t'], 'ended': end and end['t'], 'outcome': end and end.get('outcome'),
                                     'rows': [r for r in rows if r.get('k') in ('s', 'e')], 'bytes': os.path.getsize(os.path.join(self.dir, name))}
            if not end:
                self.open = m.group(1)  # picked up again after a restart

    def _append(self, job_id, row):
        line = json.dumps(row, separators=(',', ':')) + '\n'
        with open(self._file(job_id), 'a') as f:
            f.write(line)
            f.flush()
        return len(line)

    def _rewrite(self, job_id, rows):
        p = self._file(job_id)
        with open(p + '.part', 'w') as f:
            for r in rows:
                f.write(json.dumps(r, separators=(',', ':')) + '\n')
        os.replace(p + '.part', p)
        return os.path.getsize(p)

    # -- writing

    def _row(self, k, **x):
        self.n += 1
        return {'n': self.n, 'k': k, 't': round(self.clock(), 3), **x}

    def open_job(self, kind, by=None, meta=None):
        with self.lock:
            if self.open:
                self.close_job('replaced')
            t = self.clock()
            jid = f'{int(t * 1000):x}{os.urandom(3).hex()}'
            head = self._row('open', kind=str(kind)[:40], by=by, meta=meta or {})
            size = self._append(jid, head)
            self.jobs[jid] = {'id': jid, 'kind': head['kind'], 'by': by, 'meta': meta or {}, 'started': head['t'], 'ended': None,
                              'outcome': None, 'rows': [], 'bytes': size}
            self.open, self.last_sample = jid, 0.0
            self.prune()
            return jid

    def close_job(self, outcome):
        with self.lock:
            j = self.jobs.get(self.open)
            if not j:
                return None
            row = self._row('close', outcome=str(outcome)[:40])
            self._append(j['id'], row)
            j['ended'], j['outcome'] = row['t'], row['outcome']
            self.open = None
            self.prune()
            return j['id']

    def _add(self, row):
        j = self.jobs.get(self.open)
        if j:
            if j['bytes'] > self.job_bytes:
                # Over the job's cap: keep every event, thin the samples to every other one.
                keep = [r for i, r in enumerate(j['rows']) if r['k'] == 'e' or i % 2 == 0]
                head = {'n': 0, 'k': 'open', 't': j['started'], 'kind': j['kind'], 'by': j['by'], 'meta': j['meta']}
                j['rows'] = keep
                j['bytes'] = self._rewrite(j['id'], [head] + keep)
            j['rows'].append(row)
            j['bytes'] += self._append(j['id'], row)
        else:
            self.idle.append(row)
            self._append(None, row)
            if os.path.getsize(self._file(None)) > self.idle_bytes:  # over its cap: the older half goes
                self.idle = self.idle[len(self.idle) // 2:]
                self._rewrite(None, self.idle)

    def sample(self, data, force=False):
        """Kept if it's time (sample_every in a job, idle_every between jobs) or force. True when kept."""
        with self.lock:
            every = self.sample_every if self.open else self.idle_every
            if not force and self.clock() - self.last_sample < every:
                return False
            self.last_sample = self.clock()
            self._add(self._row('s', d=data))
            return True

    def event(self, name, data=None):
        with self.lock:
            self._add(self._row('e', name=str(name)[:40], **({'d': data} if data else {})))

    def prune(self):
        """The oldest closed jobs go while the whole module is over its cap."""
        total = sum(j['bytes'] for j in self.jobs.values())
        for j in sorted((j for j in self.jobs.values() if j['ended']), key=lambda j: j['started']):
            if total <= self.total_bytes:
                break
            try:
                os.remove(self._file(j['id']))
            except OSError:
                pass
            total -= j['bytes']
            del self.jobs[j['id']]

    # -- reading

    def current(self):
        return self.jobs.get(self.open)

    def last_closed(self):
        done = [j for j in self.jobs.values() if j['ended']]
        return max(done, key=lambda j: j['ended']) if done else None

    def summary(self, j):
        if not j:
            return None
        now = j['ended'] or self.clock()
        samples = [r['d'] for r in j['rows'] if r['k'] == 's']
        out = {'id': j['id'], 'kind': j['kind'], 'by': j['by'], 'started_at': iso(j['started']),
               'ended_at': iso(j['ended']) if j['ended'] else None, 'outcome': j['outcome'],
               'elapsed_s': int(now - j['started'])}
        if self.progress:
            pct = next((path_get(d, self.progress) for d in reversed(samples) if isinstance(path_get(d, self.progress), (int, float))), None)
            out['pct'] = pct
            # From the first sample with progress: a job's warm-up (heating) doesn't count toward the rate.
            first = next(((r['t'], path_get(r['d'], self.progress)) for r in j['rows'] if r['k'] == 's'
                          and isinstance(path_get(r['d'], self.progress), (int, float))), None)
            if not j['ended'] and pct is not None and first and pct > first[1] and pct < 100:
                rate = (pct - first[1]) / max(1e-6, now - first[0])
                out['eta_s'] = int((100 - pct) / rate)
                out['eta_at'] = iso(now + out['eta_s'])
        ranges = {}
        for f in self.fields:
            vals = [v for v in (path_get(d, f) for d in samples) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if vals:
                ranges[f] = {'min': min(vals), 'max': max(vals)}
        if ranges:
            out['ranges'] = ranges
        out['events'] = [{'name': r['name'], 'at': iso(r['t']), **({'data': r['d']} if r.get('d') else {})} for r in j['rows'] if r['k'] == 'e'][-50:]
        return out

    def cursor(self):
        return str(self.n)

    def since(self, since, max_bytes=9000):
        """What was kept after `since` (a cursor from an earlier answer, or an ISO time): samples and events, oldest
        first, up to about max_bytes, events first. {'samples', 'events', 'cursor', 'more'}."""
        with self.lock:
            if isinstance(since, str) and since.isdigit():
                after = lambda r: r['n'] > int(since)
            elif isinstance(since, str) and ISO.match(since):
                t0 = parse_iso(since)
                after = lambda r: r['t'] > t0
            else:
                raise ValueError('since is a cursor from an earlier answer, or an ISO time like 2026-12-17T16:00:00Z.')
            rows = sorted((r for j in self.jobs.values() for r in j['rows']), key=lambda r: r['n']) + list(self.idle)
            rows = sorted((r for r in rows if after(r)), key=lambda r: r['n'])
            events = [{'name': r['name'], 'at': iso(r['t']), **({'data': r['d']} if r.get('d') else {})} for r in rows if r['k'] == 'e']
            samples = [r for r in rows if r['k'] == 's']
            size = len(json.dumps(events))
            while events and size > max_bytes // 2:  # newest events win
                size -= len(json.dumps(events.pop(0))) + 2
            budget = max_bytes - size
            per = max(1, len(json.dumps(samples[0]['d'])) + 40) if samples else 1
            more = False
            if len(samples) * per > budget:
                # Too many to send: every k-th sample, so the whole stretch is there, thinner.
                k = -(-len(samples) * per // max(1, budget))
                samples = samples[::k] + ([samples[-1]] if (len(samples) - 1) % k else [])
                more = True
            return {'samples': [{'at': iso(r['t']), **r['d']} for r in samples], 'events': events,
                    'cursor': str(rows[-1]['n']) if rows else (since if since.isdigit() else self.cursor()), 'thinned': more}
