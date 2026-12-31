"""
The bird listener's own logic: no audio, no model. Scores per window go in; heard birds, the day's list and the
screen's status card come out.
"""
import datetime, json, os, re, threading, time

DEFAULTS = {
    'lat': None, 'lon': None,   # where the mic is: only birds likely there this week are considered
    'min_score': 0.5,           # a window counts from here
    'sure_score': 0.8,          # one window is enough from here; under it, two within CONFIRM_S
    'show_s': 60,               # the screen shows a bird this long after it was last heard
    'quiet_min': 10,            # the same species doesn't interrupt the screen again for this long
    'keep_days': 365,
}
LIMITS = {'lat': (-90, 90), 'lon': (-180, 180), 'min_score': (0.05, 1), 'sure_score': (0.05, 1),
          'show_s': (10, 3600), 'quiet_min': (0, 1440), 'keep_days': (1, 3650)}
GONE = ('mic', 'gain')   # the Pi has the mic since 0.10.0; a config.json from before may still name these
# How sure it has to be, as a person picks it: (min_score, sure_score).
SURE = {'relaxed': (0.35, 0.65), 'normal': (0.5, 0.8), 'strict': (0.7, 0.9)}
CONFIRM_S = 15
SAME_CALL_S = 30      # windows of one species closer than this are one visit
DAY = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def settings(path):
    """config.json over the defaults; a value that isn't right keeps its default. (settings, [what was wrong])."""
    try:
        with open(path) as f:
            got = json.load(f)
        if not isinstance(got, dict):
            raise ValueError('not an object')
    except FileNotFoundError:
        got = {}
    except (OSError, ValueError) as e:
        return dict(DEFAULTS), [f'config.json can\'t be read: {e}']
    c, wrong = dict(DEFAULTS), []
    for k, v in got.items():
        if k in GONE:
            continue
        if k not in DEFAULTS:
            wrong.append(f'{k} isn\'t a setting')
        elif v is None:
            c[k] = DEFAULTS[k]
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or not LIMITS[k][0] <= v <= LIMITS[k][1]:
            wrong.append(f'{k} is {LIMITS[k][0]} to {LIMITS[k][1]}')
        else:
            c[k] = v
    if (c['lat'] is None) != (c['lon'] is None):
        c['lat'] = c['lon'] = None
        wrong.append('lat and lon go together')
    return c, wrong


def save(path, changes):
    """Changes into config.json, next to the owner's other settings. ValueError or OSError: nothing was saved."""
    try:
        with open(path) as f:
            c = json.load(f)
        if not isinstance(c, dict):
            raise ValueError('not an object')
    except FileNotFoundError:
        c = {}
    c.update(changes)
    with open(path + '.part', 'w') as f:
        json.dump(c, f, indent=2)
    os.replace(path + '.part', path)


def save_place(path, lat, lon):
    """The place, to 0.1 of a degree (about 11 km). (lat, lon)."""
    lat, lon = round(float(lat), 1), round(float(lon), 1)
    save(path, {'lat': lat, 'lon': lon})
    return lat, lon


def forget_place(path):
    """No place: birds of the whole world are considered."""
    save(path, {'lat': None, 'lon': None})


def shared_place(v):
    """(lat, lon) from the shared item, {lat, lon} to 0.1 of a degree. ValueError says what's wrong."""
    if not isinstance(v, dict) or set(v) != {'lat', 'lon'}:
        raise ValueError('It is {"lat": number, "lon": number} and nothing else.')
    for k, x in v.items():
        low, high = LIMITS[k]
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not low <= x <= high:
            raise ValueError(f'{k} is a number, {low} to {high}.')
        if round(x, 1) != x:
            raise ValueError(f'Round {k} to 0.1: the exact place isn\'t kept.')
    return v['lat'], v['lon']


def how_sure(c):
    """The level these scores are, or custom when config.json has its own."""
    return next((k for k, v in SURE.items() if v == (c['min_score'], c['sure_score'])), 'custom')


def week48(d):
    """BirdNET's week of the year: 4 a month, 1 to 48."""
    return (d.month - 1) * 4 + min(4, (d.day - 1) // 7 + 1)


class Log:
    """Visits kept on the Pi, one JSON-lines file a day: {t, end, name, sci, score, n}. A visit is written when it's
    over, so an SD card isn't written at every window."""

    def __init__(self, folder, keep_days=365):
        self.folder, self.keep_days = folder, keep_days
        os.makedirs(folder, mode=0o700, exist_ok=True)

    def path(self, day):
        return os.path.join(self.folder, day + '.jsonl')

    def add(self, visit):
        day = datetime.date.fromtimestamp(visit['t']).isoformat()
        with open(self.path(day), 'a') as f:
            f.write(json.dumps(visit) + '\n')

    def day(self, day):
        out = []
        try:
            with open(self.path(day)) as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass  # a line cut short by a power loss
        except OSError:
            pass
        return out

    def prune(self, today):
        oldest = (today - datetime.timedelta(days=self.keep_days)).isoformat()
        for f in os.listdir(self.folder):
            if DAY.match(f[:-6]) and f.endswith('.jsonl') and f[:-6] < oldest:
                os.unlink(os.path.join(self.folder, f))


def slot(t):
    """The 10 minutes of the day t falls in, 08:10."""
    d = time.localtime(t)
    return f'{d.tm_hour:02d}:{d.tm_min // 10}0'


def local(t):
    """Unix seconds as this Pi's local time with its offset, 2026-12-23T07:41:00-05:00."""
    return datetime.datetime.fromtimestamp(int(t)).astimezone().isoformat()


ROWS = ('One row per kind of bird per day: when it was first and last heard, its visits and how sure the best match was.',
        [{'key': 'bird', 'type': 'text', 'about': 'Common name'}, {'key': 'scientific', 'type': 'text'}, {'key': 'day', 'type': 'date'},
         {'key': 'visits', 'type': 'number', 'about': 'Times it was heard, calls less than 30 s apart counted as one'},
         {'key': 'best_score', 'type': 'number', 'about': '0 to 1'}, {'key': 'first_heard', 'type': 'datetime'},
         {'key': 'last_heard', 'type': 'datetime'},
         {'key': 'heard_at', 'type': 'text', 'about': 'When its visits began, by 10 minutes of the day where the mic is: "07:40 08:10x3" is one from 07:40 and three from 08:10'}])


class Birds:
    def __init__(self, log, settings=None, now=time.time, row=None):
        """row(key, at, fields): a bird's row for the day, whenever it changes (main.py gives it to the Pi)."""
        self.row = row
        self.log, self.c, self.now = log, settings or dict(DEFAULTS), now
        self.lock = threading.RLock()
        self.maybe = {}      # sci: when a window under sure_score last had it
        self.open = {}       # sci: the visit going on
        self.shown_at = {}   # sci: when it last took the screen
        self.card = None     # {job, sci, name, score, until, first}
        self.today, self.day = {}, None
        self._roll()

    def _roll(self):
        d = datetime.date.fromtimestamp(self.now()).isoformat()
        if d == self.day:
            return
        self.day, self.today = d, {}
        for v in self.log.day(d):
            self._count(v)
        for sci in self.today:
            self._row(sci)
        self.log.prune(datetime.date.fromisoformat(d))

    def _row(self, sci):
        b = self.today.get(sci)
        if self.row and b:
            self.row(f'{self.day}.{sci.lower().replace(" ", "-")}'[:120], b['last'],
                     {'bird': b['name'], 'scientific': sci, 'day': self.day, 'visits': b['visits'], 'best_score': b['best'],
                      'first_heard': local(b['first']), 'last_heard': local(b['last']),
                      'heard_at': ' '.join(s if n == 1 else f'{s}x{n}' for s, n in sorted(b['slots'].items()))})

    def _count(self, v):
        b = self.today.setdefault(v['sci'], {'name': v['name'], 'sci': v['sci'], 'visits': 0, 'best': 0, 'first': v['t'], 'last': 0, 'slots': {}})
        b['visits'] += 1
        s = slot(v['t'])
        b['slots'][s] = b['slots'].get(s, 0) + 1
        b['best'] = max(b['best'], v['score'])
        b['last'] = max(b['last'], v['end'])

    def window(self, scores):
        """One window's birds: [(scientific, common, score)]. The ones that counted as heard."""
        with self.lock:
            t = self.now()
            self.close_old()
            self._roll()
            heard = []
            for sci, name, score in scores:
                if score < self.c['min_score']:
                    continue
                going = self.open.get(sci)
                if not going and score < self.c['sure_score']:
                    before, self.maybe[sci] = self.maybe.get(sci), t
                    if before is None or t - before > CONFIRM_S:
                        continue
                self._heard(sci, name, round(float(score), 2), t)
                heard.append(sci)
            self.maybe = {k: v for k, v in self.maybe.items() if t - v <= CONFIRM_S}
            return heard

    def _heard(self, sci, name, score, t):
        v = self.open.get(sci)
        if v:
            v.update(end=t, score=max(v['score'], score), n=v['n'] + 1)
            b = self.today.get(sci)
            if b:
                b.update(best=max(b['best'], score), last=t)
        else:
            v = self.open[sci] = {'t': t, 'end': t, 'name': name, 'sci': sci, 'score': score, 'n': 1}
            first = sci not in self.today
            self._count(v)
            self._row(sci)
            if first or t - self.shown_at.get(sci, 0) >= self.c['quiet_min'] * 60:
                self.shown_at[sci] = t
                self.card = {'job': f'{int(t)}-{sci}'[:64], 'sci': sci, 'name': name, 'score': score, 'first': first, 'until': 0}
        if self.card and self.card['sci'] == sci and (not self.card['until'] or t < self.card['until']):
            self.card['score'] = max(self.card['score'], score)
            # A bird that sings on and on gives the board back after three times show_s.
            self.card['until'] = min(t + self.c['show_s'], self.shown_at[sci] + 3 * self.c['show_s'])

    def close_old(self, every=False):
        with self.lock:
            t = self.now()
            for sci, v in list(self.open.items()):
                if every or t - v['end'] > SAME_CALL_S:
                    del self.open[sci]
                    self.log.add(v)
                    self._row(sci)

    # what the Pi and an AI see

    def species(self):
        with self.lock:
            self._roll()
            return sorted((dict(b) for b in self.today.values()), key=lambda b: -b['last'])

    def last(self):
        s = self.species()
        return s[0] if s else None

    def status_card(self):
        with self.lock:
            c = self.card
            if not c or self.now() >= c['until']:
                return None
            n = len(self.today)
            b = self.today.get(c['sci']) or {'visits': 1}
            return {'job': c['job'], 'title': 'First today' if c['first'] else 'Singing now', 'phase': 'running', 'state': c['name'],
                    'lines': [{'label': 'Scientific name', 'value': c['sci']},
                              {'label': 'Sounds like it', 'value': f'{round(c["score"] * 100)}%'},
                              {'label': 'Today', 'value': f'{b["visits"]} visit{"s" if b["visits"] != 1 else ""}, {n} species'}]}

    def reading(self):
        """The birds stream, and what a custom view gets: the bird on screen now, the last one and up to 12 of today's."""
        with self.lock:
            s = self.species()
            c = self.card if self.card and self.now() < self.card['until'] else None
            return {'species_today': len(s), 'visits_today': sum(b['visits'] for b in s), 'last': s[0]['name'] if s else None,
                    'now': c and {'name': c['name'], 'scientific': c['sci'], 'score': c['score'], 'first_today': c['first'],
                                  'visits': self.today.get(c['sci'], {}).get('visits', 1)},
                    'today': [{'name': b['name'], 'scientific': b['sci'], 'visits': b['visits'], 'last': int(b['last'])} for b in s[:12]]}

    def heard_on(self, day):
        """A day's birds, each with its visits: from the log and, today, the visits still going on."""
        with self.lock:
            visits = self.log.day(day) + [v for v in self.open.values()
                                           if datetime.date.fromtimestamp(v['t']).isoformat() == day]
        out = {}
        for v in sorted(visits, key=lambda v: v['t']):
            b = out.setdefault(v['sci'], {'name': v['name'], 'scientific': v['sci'], 'visits': 0, 'best_score': 0, 'times': []})
            b['visits'] += 1
            b['best_score'] = max(b['best_score'], v['score'])
            b['times'].append(time.strftime('%H:%M', time.localtime(v['t'])))
        for b in out.values():
            b['times'] = b['times'][-10:]
        return sorted(out.values(), key=lambda b: -b['visits'])
