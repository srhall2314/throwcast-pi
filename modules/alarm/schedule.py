"""
schedule: when the alarm goes off. Seven days that repeat, holidays, and changes for one date; the last wins over the
first two. The Pi's local time, standard library only, no network. main.py serves it; engine.py rings by it, so what
upcoming() says is what happens.
"""
import datetime, json, re

DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DAY_WORDS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
TIME = re.compile(r'^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$', re.I)
HOLIDAYS = ("New Year's Day", 'Memorial Day', 'Independence Day', 'Labor Day', 'Thanksgiving', 'Christmas Day')
MORE_HOLIDAYS = ('Martin Luther King Jr. Day', "Presidents' Day", 'Juneteenth', 'Columbus Day', 'Veterans Day',
                 'Day after Thanksgiving', 'Christmas Eve', "New Year's Eve")
MAX_DATES = 200


class Bad(ValueError):
    """What's wrong, in words for an AI."""


def parse_time(v):
    """'06:30', '6:30 am' or '7 pm' as 'HH:MM'."""
    m = TIME.match(v) if isinstance(v, str) else None
    if not m:
        raise Bad(f'time is like "06:30" or "6:30 am", not {v!r}.')
    h, mins, ap = int(m[1]), int(m[2] or 0), (m[3] or '').lower()
    if not ap and m[2] is None:
        raise Bad(f'time needs minutes or am/pm: "06:30", not {v!r}.')
    if ap:
        if not 1 <= h <= 12:
            raise Bad(f'{v!r} isn\'t a time.')
        h = h % 12 + (12 if ap == 'pm' else 0)
    if h > 23 or mins > 59:
        raise Bad(f'{v!r} isn\'t a time.')
    return f'{h:02d}:{mins:02d}'


def parse_date(v):
    try:
        if isinstance(v, str) and DATE.match(v):
            return datetime.date.fromisoformat(v)
    except ValueError:
        pass
    raise Bad(f'date is YYYY-MM-DD, not {v!r}.')


def nth(year, month, weekday, n):
    """The nth weekday (0 = Monday) of a month; n = -1 is the last."""
    if n > 0:
        first = datetime.date(year, month, 1)
        return first + datetime.timedelta((weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = datetime.date(year + month // 12, month % 12 + 1, 1) - datetime.timedelta(1)
    return last - datetime.timedelta((last.weekday() - weekday) % 7)


def holiday_dates(name, year):
    """The dates a holiday takes: its day, and the weekday it's observed on when a fixed one falls on a weekend."""
    fixed = {"New Year's Day": (1, 1), 'Juneteenth': (6, 19), 'Independence Day': (7, 4), 'Veterans Day': (11, 11),
             'Christmas Day': (12, 25)}
    if name in fixed:
        d = datetime.date(year, *fixed[name])
        off = {5: -1, 6: 1}.get(d.weekday())
        return [d] + ([d + datetime.timedelta(off)] if off else [])
    if name in ('Christmas Eve', "New Year's Eve"):
        return [datetime.date(year, 12, 24 if name == 'Christmas Eve' else 31)]
    if name == 'Day after Thanksgiving':
        return [nth(year, 11, 3, 4) + datetime.timedelta(1)]
    return [nth(year, *{'Martin Luther King Jr. Day': (1, 0, 3), "Presidents' Day": (2, 0, 3), 'Memorial Day': (5, 0, -1),
                        'Labor Day': (9, 0, 1), 'Columbus Day': (10, 0, 2), 'Thanksgiving': (11, 3, 4)}[name])]


def holiday_name(v):
    for n in HOLIDAYS + MORE_HOLIDAYS:
        if isinstance(v, str) and v.strip().lower().replace('’', "'") == n.lower():
            return n
    raise Bad(f'"{v}" isn\'t a holiday it knows: {", ".join(HOLIDAYS + MORE_HOLIDAYS)}. For any other day off, change that date.')


class Schedule:
    """The owner's schedule, saved at each change. A day is {'time': 'HH:MM', 'routine': name} or None (no alarm)."""

    def __init__(self, path, write, default_routine):
        self.path, self.write, self.default_routine = path, write, default_routine
        self.week = {d: None for d in DAYS}
        self.dates = {}      # 'YYYY-MM-DD': a day, or None for no alarm
        self.holidays = {'on': False, 'names': list(HOLIDAYS)}
        self.paused = False
        try:
            with open(path) as f:
                s = json.load(f)
        except FileNotFoundError:
            return
        # A file that can't be read stops here, loudly: an alarm clock mustn't quietly start over with no alarms.
        self.week.update({d: s['week'].get(d) for d in DAYS})
        self.dates, self.holidays, self.paused = s['dates'], s['holidays'], bool(s.get('paused'))

    def save(self):
        self.write(self.path, json.dumps({'week': self.week, 'dates': self.dates, 'holidays': self.holidays, 'paused': self.paused}, indent=1))

    def day(self, v, known, base=None):
        """An alarm for a day as an AI writes it: a time, {time, routine}, or null/"off". known: the routines' names."""
        if v is None or (isinstance(v, str) and v.strip().lower() in ('off', 'none', '')):
            return None
        if isinstance(v, str):
            v = {'time': v}
        if not isinstance(v, dict) or set(v) - {'time', 'routine'}:
            raise Bad('A day is a time ("06:30"), {"time", "routine"}, or null for no alarm.')
        base = base or {}
        if 'time' not in v and not base:
            raise Bad('There\'s no alarm that day to change: give a time.')
        routine = v.get('routine') or base.get('routine') or self.default_routine
        if routine not in known:
            raise Bad(f'There\'s no routine "{routine}". There are: {", ".join(sorted(known))}.')
        return {'time': parse_time(v['time']) if 'time' in v else base['time'], 'routine': routine}

    def set_week(self, days, known):
        """Change the days given, leave the rest. All of it is checked before any of it is saved."""
        if not isinstance(days, dict) or not days:
            raise Bad('days is an object, like {"mon": "06:30", "sat": {"time": "08:00", "routine": "Slow"}, "sun": null}.')
        new = {}
        for k, v in days.items():
            d = str(k).strip().lower()[:3]
            if d not in DAYS or d in new:
                raise Bad(f'"{k}" isn\'t a day: use {", ".join(DAYS)}, each once.')
            new[d] = self.day(v, known, self.week[d])
        self.week.update(new)
        self.save()

    def set_date(self, date, v, known, today):
        d = parse_date(date)
        if d < today:
            raise Bad(f'{date} has passed.')
        self.dates = {k: x for k, x in self.dates.items() if k >= (today - datetime.timedelta(1)).isoformat()}
        if date not in self.dates and len(self.dates) >= MAX_DATES:
            raise Bad(f'There are already {MAX_DATES} changed dates.')
        self.dates[date] = self.day(v, known, self.dates.get(date) or self.week[DAYS[d.weekday()]])
        self.save()

    def clear_date(self, date):
        parse_date(date)
        gone = self.dates.pop(date, 'absent') != 'absent'
        self.save()
        return gone

    def set_holidays(self, on=None, add=(), remove=()):
        add, remove = [holiday_name(x) for x in add], [holiday_name(x) for x in remove]
        names = [n for n in self.holidays['names'] if n not in remove]
        self.holidays = {'on': self.holidays['on'] if on is None else bool(on), 'names': names + [n for n in add if n not in names]}
        self.save()

    def holiday(self, d):
        """The holiday whose day off d is, or None. A New Year's Day on a Saturday is observed the year before."""
        for n in self.holidays['names']:
            for y in (d.year, d.year + 1):
                if d in holiday_dates(n, y):
                    return n
        return None

    def on(self, d):
        """(the day's alarm or None, why) for a date: what the clock will do, paused aside."""
        key = d.isoformat()
        weekly = self.week[DAYS[d.weekday()]]
        if key in self.dates:
            a = self.dates[key]
            return a, 'changed for this date' if a else 'skipped for this date'
        h = self.holiday(d) if self.holidays['on'] else None
        if h and weekly:
            return None, f'holiday: {h}'
        return weekly, 'weekly' if weekly else 'no alarm on this day of the week'

    def at(self, d, a):
        """The alarm's moment, Unix seconds. A time the spring clock change skips comes an hour later on the clock."""
        h, m = map(int, a['time'].split(':'))
        return datetime.datetime(d.year, d.month, d.day, h, m).timestamp()

    def off_next(self, name, today):
        """A holiday's next days off: its day and, for one on a weekend, the weekday it's observed on."""
        for y in range(today.year, today.year + 3):
            ds = holiday_dates(name, y)
            if max(ds) >= today:
                return {'holiday': name, 'date': ds[0].isoformat(), **({'also_off': f'{ds[1].isoformat()} (observed)'} if len(ds) > 1 else {})}

    def upcoming(self, today, days=7):
        out = []
        for i in range(days):
            d = today + datetime.timedelta(i)
            a, why = self.on(d)
            if self.paused and a:
                a, why = None, 'all alarms are off'
            weekly = self.week[DAYS[d.weekday()]]
            out.append({'date': d.isoformat(), 'day': DAY_WORDS[d.weekday()], 'time': a and a['time'],
                        **({'routine': a['routine']} if a else {}), 'why': why,
                        **({'changed': True} if d.isoformat() in self.dates else {}),
                        **({'usual': weekly['time']} if weekly and weekly['time'] != (a and a['time']) else {})})
        return out

    def near(self, now, back=1, ahead=15):
        """[(at, date, alarm)] around now, soonest first; none while paused."""
        if self.paused:
            return []
        today = datetime.datetime.fromtimestamp(now).date()
        out = []
        for i in range(-back, ahead):
            d = today + datetime.timedelta(i)
            a, _ = self.on(d)
            if a:
                out.append((self.at(d, a), d.isoformat(), a))
        return sorted(out, key=lambda x: x[0])

    def uses(self, routine):
        return [d for d in DAYS if self.week[d] and self.week[d]['routine'] == routine] + \
            [k for k, a in sorted(self.dates.items()) if a and a['routine'] == routine]
