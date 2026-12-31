#!/usr/bin/env python3
"""
The alarm device module: an alarm clock that lives on the Pi. Its schedule, its wake-up routines, the USB speaker and
the owner's Hue lights, with no AI and no internet needed for an alarm to go off. An AI sets it up and tunes it with
the tools here; the alarm clock app shows it on the screen and changes a day by touch.

Everything it knows is in /var/lib/device-modules/alarm: schedule.json, routines.json, settings.json, state.json and
sounds/. Only the Hue pairing isn't: it's in the Pi's registry, shared with our other modules (hue.Pairing), and its key
is never in an answer, a log or Kyle.
"""
import datetime, json, os, re, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')
import device_module as dm, engine as E, hue as H, lamps as L, routine as R, schedule as SC, sound as S

SOUND_NAME = re.compile(r'^[a-z0-9][a-z0-9 _-]{0,39}$')
MAX_SOUNDS = 20
MAX_SECONDS = 600
LIKE = {'soft': 'Two gentle, low notes every few seconds.', 'chime': 'A clear two-note bell.', 'alert': 'Loud, harsh beeps.'}
CREDITS = {
    'yellowstone dawn': ('birdsong-yellowstone.wav', 'Birds at dawn near Mammoth Hot Springs, Yellowstone. National Park Service / Jennifer Jerrett, public domain.'),
    'english dawn': ('birdsong-english.wav', 'Robin, goldfinch and song thrush at 4 am in England. squashy555 on Freesound, Creative Commons 0.'),
}


class Sounds:
    """The sounds there are: built in, the birdsong the Pi fetched (module.json files), and the owner's own."""

    def __init__(self, folder, file, log=dm.log):
        self.folder, self.file, self.log = folder, file, log
        self.cache = {}
        os.makedirs(folder, mode=0o700, exist_ok=True)

    def own(self):
        return {f[:-4] for f in os.listdir(self.folder) if f.endswith('.wav')}

    def names(self):
        return set(S.BUILT_IN) | set(CREDITS) | self.own()

    def path(self, name):
        if name in CREDITS:
            try:
                return self.file(CREDITS[name][0])
            except KeyError:
                return None
        return os.path.join(self.folder, name + '.wav')

    def missing(self, name):
        return name not in S.BUILT_IN and not os.path.exists(self.path(name) or '')

    def load(self, name):
        """Its samples. A file that's gone or broken is the built-in chime: an alarm always has a sound."""
        if name in self.cache:
            return self.cache[name]
        if name in S.BUILT_IN:
            x = S.notes(name)
        else:
            try:
                x = S.read_wav(self.path(name) or '')
                x = S.loop_ends(S.evened(x))
            except ValueError as e:
                self.log(f'sound "{name}":', e, 'The chime plays instead.')
                return self.load('chime')
        if len(self.cache) > 4:
            self.cache.clear()
        self.cache[name] = x
        return x

    def add(self, name, path):
        x = S.evened(S.read_wav(path, MAX_SECONDS))
        S.write_wav(os.path.join(self.folder, name + '.wav'), x)
        self.cache.pop(name, None)
        return round(len(x) / S.RATE)

    def delete(self, name):
        os.remove(os.path.join(self.folder, name + '.wav'))
        self.cache.pop(name, None)


def load_settings(path):
    try:
        with open(path) as f:
            return {**E.SETTINGS, **json.load(f)}
    except (OSError, ValueError):
        return dict(E.SETTINGS)


def answers(fn):
    """A tool whose refusals (this module's own words) reach the AI."""
    def run(a):
        try:
            return fn(a)
        except (SC.Bad, R.Bad) as e:
            raise dm.ToolError('bad_args', str(e))
        except H.HueError as e:
            raise dm.ToolError(e.code, str(e))
    return run


class Clock:
    def __init__(self, m, bridge=None, player=None, find=S.speaker, now=time.time, ready=E.clock_ok):
        self.m, self.find, self.now = m, find, now
        at = lambda f: os.path.join(m.state_dir, f)
        self.settings_path = at('settings.json')
        self.settings = load_settings(self.settings_path)
        self.sounds = Sounds(at('sounds'), m.file)
        self.routines = self.readable(R.Routines, at('routines.json'))
        self.schedule = self.readable(lambda p, w: SC.Schedule(p, w, R.DEFAULT_NAME), at('schedule.json'))
        self.bridge = bridge or H.Bridge(H.Pairing(m.shared, at('bridge.json')), 'alarm')
        self.lamps = L.Lamps(self.bridge, log=dm.log, now=now)
        self.player = player or S.Player(self.sounds.load, find=find, log=dm.log)
        self.player.level = self.settings['speaker_level']
        self.engine = E.Engine(self.schedule, self.routines, self.lamps, self.player, at('state.json'), dm.private_write, self.settings,
                               notice=m.notice, find=find, now=now, ready=ready, log=dm.log)
        self.failed = None  # why the last test sound wasn't heard
        self.told = False   # the other modules know which lights are the alarm's
        self.tell_lights()
        self.tools()

    def readable(self, make, path):
        """A saved file that can't be read is set aside and the owner is told: a clock that quietly forgot its alarms
        would let them sleep in."""
        try:
            return make(path, dm.private_write)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            dm.log(path, 'can\'t be read:', type(e).__name__)
            os.replace(path, path + '.bad')
            what = 'schedule' if 'schedule' in path else 'routines'
            self.m.notice(f'lost.{what}.{int(self.now())}', 'problem', f'The alarm clock lost its {what}',
                          f'The {what} saved on the clock couldn\'t be read. Ask your AI to set {"them" if what == "routines" else "it"} again.', 'now')
            return make(path, dm.private_write)

    def tell_lights(self):
        """tc.alarm/lights: which lights the sunrise uses, for the Hue module to mark. The alarm itself never reads it."""
        def check(v):
            raise ValueError('alarm.use_lights chooses the lights.')
        try:
            self.m.shared.define('lights', level='signed', about='The lights the alarm clock uses for its sunrise. alarm.use_lights changes them.', check=check)
            self.m.shared.set('lights', {'ids': self.settings['lights']})
            self.told = True
        except (dm.IPCError, OSError) as e:
            self.told = False
            dm.log('alarm: the chosen lights aren\'t shared:', type(e).__name__, str(e)[:120])

    def today(self):
        return datetime.datetime.fromtimestamp(self.now()).date()

    def save_settings(self):
        dm.private_write(self.settings_path, json.dumps(self.settings, indent=1))

    def days(self, n=7, start=None):
        out = self.schedule.upcoming(start or self.today(), n)
        if not start and out[0]['time'] and out[0]['time'] <= datetime.datetime.fromtimestamp(self.now()).strftime('%H:%M'):
            out[0]['passed'] = True
        return out

    def sound_problem(self):
        why = self.player.error or self.failed
        return why and f'{why} Alarms may be silent: unplug the speaker, plug it back in, then alarm.test_sound.'

    def said(self):
        """What the screen gets, with its times also in words, for an AI."""
        f = self.engine.face()
        words = {k: f'{datetime.datetime.fromtimestamp(f[at]):%A %H:%M}' for k, at in (('next_alarm', 'next_at'), ('rings_again', 'snooze_until')) if f.get(at)}
        return {**f, **words}

    def status(self):
        f = self.engine.face()
        sp = self.find()
        problems = []
        if not any(self.schedule.week.values()) and not self.schedule.dates:
            problems.append('No alarm is set: alarm.week.')
        if self.schedule.paused:
            problems.append('All alarms are off: alarm.pause {"paused": false} turns them on.')
        if not sp:
            problems.append('No speaker: plug a USB speaker into the clock. Without one an alarm is silent.')
        elif self.sound_problem():
            problems.append(self.sound_problem())
        elif not self.player.heard_at:
            problems.append('No sound has been tried on the speaker since the clock started: alarm.test_sound.')
        if not self.told:
            self.tell_lights()
        if not self.bridge.paired:
            problems.append(str(self.bridge.trouble) if self.bridge.trouble else self.bridge.pair_error if self.bridge.pair_error and not self.bridge.pairing() else 'No Hue bridge is paired (only needed for a light): alarm.pair.')
        elif not self.settings['lights']:
            problems.append('No light is chosen: alarm.lights, let the owner pick, then alarm.use_lights.')
        elif self.lamps.error:
            problems.append(self.lamps.error)
        lost = sorted(n for n in CREDITS if self.sounds.missing(n))
        if lost:
            problems.append(f'Still downloading: {", ".join(lost)}. The Pi fetches them by itself when it\'s online and tries again each hour; the chime plays instead until then.')
        nxt = f['next_at'] and datetime.datetime.fromtimestamp(f['next_at']).strftime('%A %Y-%m-%d %H:%M')
        return {'now': datetime.datetime.fromtimestamp(self.now()).strftime('%A %Y-%m-%d %H:%M'), 'state': f['mode'], 'next_alarm': nxt,
                'speaker': sp and {'usb': 'USB speaker', 'hdmi': 'the monitor'}[sp['kind']],
                'hue_bridge': 'paired' if self.bridge.paired else 'waiting for its button' if self.bridge.pairing() else 'not paired',
                'lights_chosen': len(self.settings['lights']), 'lights_left_alone': list(self.lamps.left().values()),
                'skips_holidays': self.schedule.holidays['on'],
                **({'on_now': {**{k: f.get(k) for k in ('routine', 'progress')}, **self.engine.now_on()}} if f['mode'] != 'idle' else {}),
                'settings': {k: self.settings[k] for k in ('volume', 'speaker_level', 'snooze_minutes', 'light_after_minutes', 'inbox')},
                **({'to_do': problems} if problems else {})}

    def tools(self):
        m, eng, sched = self.m, self.engine, self.schedule

        def tool(action, about, args=None, ttl=30):
            return lambda fn: m.tool(action, about, args, ttl)(answers(fn))

        @tool('status', 'What\'s set up, what\'s missing, the next alarm and what\'s on now. Start here.', ttl=15)
        def status(a):
            return self.status()

        # the schedule

        @tool('days', 'What will really happen on each of the next days, and why: weekly, changed for this date, skipped, or a holiday. '
              'Read it back to the person after a change.',
              {'days': {'type': 'number', 'description': 'How many, today included: 1-60 (default 7).', 'min': 1, 'max': 60},
               'from': {'type': 'string', 'description': 'Start at this date instead of today, YYYY-MM-DD: with days 1, what happens on that date.', 'maxLength': 10}}, 15)
        def days(a):
            n = R.number(a.get('days') or 7, 1, 60, 'days')
            return {'days': self.days(int(n), SC.parse_date(a['from']) if a.get('from') else None), 'week': sched.week, 'holidays': sched.holidays}

        @tool('week', f'Set the alarm for days of the week; they repeat every week. Give only the days that change. A time alone keeps that day\'s routine; a day that had none gets "{R.DEFAULT_NAME}".',
              {'days': {'type': 'object', 'required': True, 'description': 'By day, mon to sun: a time ("06:30" or "6:30 am"), {"time", "routine"}, '
                        'or null for no alarm. Like {"mon": "06:30", "sat": {"time": "08:00", "routine": "Slow"}, "sun": null}.'}})
        def week(a):
            d = a.get('days')
            if isinstance(d, str):
                try:
                    d = json.loads(d)
                except ValueError:
                    pass
            sched.set_week(d, self.routines.names())
            eng.changed()
            return {'days': self.days()}

        @tool('date', 'Change one date only: skip it, give it another time or routine, or put it back. It wins over the week and holidays, then expires.',
              {'date': {'type': 'string', 'description': 'YYYY-MM-DD.', 'required': True, 'maxLength': 10},
               'alarm': {'type': 'string', 'description': 'off (no alarm that day), on (an alarm that day), or back (as the week and holidays say).',
                         'enum': ['off', 'on', 'back'], 'required': True},
               'time': {'type': 'string', 'description': 'With on: "05:45". Left out: that weekday\'s own time.', 'maxLength': 10},
               'routine': {'type': 'string', 'description': 'With on: another routine that day. Left out: that weekday\'s own.', 'maxLength': 40}})
        def date(a):
            what, day = a.get('alarm'), a.get('date')
            if what == 'back':
                sched.clear_date(day)
            elif what == 'off':
                sched.set_date(day, None, self.routines.names(), self.today())
            elif what == 'on':
                sched.set_date(day, {k: a[k] for k in ('time', 'routine') if a.get(k)}, self.routines.names(), self.today())
            else:
                raise SC.Bad('alarm is off, on or back.')
            eng.changed()
            n = (SC.parse_date(day) - self.today()).days + 1
            return {'changed': sched.upcoming(SC.parse_date(day), 1)[0], 'days': self.days(max(7, min(n, 14)))}

        @tool('holidays', 'No alarm on holidays: on or off, and which. Starts with New Year\'s Day, Memorial Day, Independence Day, Labor Day, '
              'Thanksgiving and Christmas Day; one on a weekend also takes the weekday it\'s observed on.',
              {'on': {'type': 'boolean', 'description': 'true: no alarm on the holidays in the list.'},
               'add': {'type': 'string', 'description': 'More days without an alarm, separated by commas: ' + ', '.join(SC.MORE_HOLIDAYS) + '.', 'maxLength': 300},
               'remove': {'type': 'string', 'description': 'Holidays it should ring on after all, separated by commas. on, add and remove can go in one call.', 'maxLength': 300}})
        def holidays(a):
            split = lambda v: [x for x in (p.strip() for p in str(v or '').split(',')) if x]
            sched.set_holidays(a.get('on'), split(a.get('add')), split(a.get('remove')))
            eng.changed()
            names, today = sched.holidays['names'], self.today()
            return {'on': sched.holidays['on'], 'no_alarm_on': sorted((sched.off_next(n, today) for n in names), key=lambda x: x['date']),
                    'rings_as_usual_on': [n for n in SC.HOLIDAYS + SC.MORE_HOLIDAYS if n not in names]}

        @tool('pause', 'Turn every alarm off, or on again. The schedule stays.',
              {'paused': {'type': 'boolean', 'description': 'true: no alarms until it\'s false again.', 'required': True}})
        def pause(a):
            if not isinstance(a.get('paused'), bool):
                raise SC.Bad('paused is true or false.')
            sched.paused = a['paused']
            sched.save()
            eng.changed()
            return {'paused': sched.paused, 'days': self.days()}

        # routines

        @tool('guide', 'How to write a routine: the format, limits, plain advice for tuning and two examples. Read it before alarm.save_routine.', ttl=15)
        def guide(a):
            return R.GUIDE

        @tool('routines', 'The saved routines and the days that use each; with a name, that one in full.',
              {'name': {'type': 'string', 'description': 'A routine\'s name.', 'maxLength': 40}}, 15)
        def routines(a):
            if a.get('name'):
                return {'name': a['name'], 'routine': self.routines.get(a['name']), 'used_on': sched.uses(a['name'])}
            return [{'name': n, 'minutes': r['minutes'], 'used_on': sched.uses(n)} for n, r in sorted(self.routines.all.items())]

        @tool('save_routine', 'Save a routine by name, new or changed. A broken one is refused, with what\'s wrong, and the old one stays. alarm.guide has the format.',
              {'name': {'type': 'string', 'description': 'Its name, like "Slow Saturday".', 'required': True, 'maxLength': 40},
               'routine': {'type': 'object', 'description': 'minutes, light, sound and if_not_stopped, whole (alarm.guide).', 'required': True}})
        def save_routine(a):
            r = self.routines.put(a.get('name'), a.get('routine'), self.sounds.names())
            late = sorted({p['sound'] for p in [*r['sound'], r['if_not_stopped']] if self.sounds.missing(p['sound'])})
            return {'saved': a['name'], 'routine': r, 'used_on': sched.uses(a['name']),
                    **({'note': f'{", ".join(late)}: still downloading, so the chime plays instead until it\'s here.'} if late else {})}

        @tool('delete_routine', 'Delete a routine no day uses.', {'name': {'type': 'string', 'description': 'Its name.', 'required': True, 'maxLength': 40}})
        def delete_routine(a):
            self.routines.get(a.get('name'))
            used = sched.uses(a['name'])
            if used:
                raise R.Bad(f'"{a["name"]}" is used on {", ".join(used)}: give those days another routine first.')
            self.routines.delete(a['name'])
            return {'deleted': a['name']}

        @tool('preview', 'Play a routine up to the alarm time, sped up, on the chosen lights and the speaker (not its if_not_stopped sound: alarm.test_sound plays that). It makes light and noise there: ask the person first. alarm.status says how it goes; alarm.stop ends it, and the lights go back to how they were.',
              {'name': {'type': 'string', 'description': 'The routine.', 'required': True, 'maxLength': 40},
               'seconds': {'type': 'number', 'description': '20-300 (default 60).', 'min': 20, 'max': 300},
               'light': {'type': 'boolean', 'description': 'false: leave the lights alone.'},
               'sound': {'type': 'boolean', 'description': 'false: silent.'}})
        def preview(a):
            self.routines.get(a.get('name'))
            if not eng.preview(a['name'], float(a.get('seconds') or 60), a.get('light') is not False, a.get('sound') is not False):
                raise dm.ToolError('busy', 'An alarm is on now.')
            notes = [] if self.settings['lights'] or a.get('light') is False else ['No light is chosen, so only the sound and the screen play.']
            if a.get('sound') is not False and not self.find():
                notes.append('No speaker is plugged in, so it\'s silent.')
            return {'playing': a['name'], 'seconds': a.get('seconds') or 60, **({'notes': notes} if notes else {})}

        # sound

        @tool('sounds', 'The sounds a routine can use.', ttl=15)
        def sounds(a):
            own = self.sounds.own()
            return [{'name': n, 'kind': 'the owner\'s' if n in own else 'birdsong' if n in CREDITS else 'built in',
                     **({'about': LIKE.get(n) or CREDITS[n][1]} if n in LIKE or n in CREDITS else {}), **({'missing': True} if self.sounds.missing(n) else {})}
                    for n in sorted(self.sounds.names())]

        @tool('add_sound', 'Keep a sound file of the owner\'s on the clock, for routines: a WAV or MP3, up to 10 minutes of it. Its loudness is evened out and it loops.',
              {'name': {'type': 'string', 'description': 'A short name, lowercase.', 'required': True, 'maxLength': 40},
               'file': {'type': 'file', 'description': 'The file, from send_file.', 'required': True}}, 120)
        def add_sound(a):
            name = str(a.get('name') or '').strip().lower()
            if not SOUND_NAME.match(name) or name in S.BUILT_IN or name in CREDITS:
                raise R.Bad('name is a new one: lowercase letters, digits, spaces, _ and -, up to 40.')
            if name not in self.sounds.own() and len(self.sounds.own()) >= MAX_SOUNDS:
                raise R.Bad(f'There are already {MAX_SOUNDS} sounds: delete one first.')
            f = a.get('file')
            if not isinstance(f, dm.File):
                raise R.Bad('file is an id from send_file.')
            return {'added': name, 'seconds': self.take(name, f)}

        @tool('delete_sound', 'Delete one of the owner\'s sounds that no routine uses.', {'name': {'type': 'string', 'description': 'Its name.', 'required': True, 'maxLength': 40}})
        def delete_sound(a):
            name = a.get('name')
            if name not in self.sounds.own():
                raise R.Bad(f'"{name}" isn\'t one of the owner\'s sounds.')
            used = self.routines.using(name)
            if used:
                raise R.Bad(f'"{name}" is used by {", ".join(used)}.')
            self.sounds.delete(name)
            return {'deleted': name}

        @tool('test_sound', 'Play a sound on the clock\'s speaker for a few seconds, at the clock\'s volume or another. Ask first; then ask if they heard it and if it was loud enough.',
              {'sound': {'type': 'string', 'description': 'A name from alarm.sounds (default: yellowstone dawn).', 'maxLength': 40},
               'volume': {'type': 'number', 'description': '1-100 (default: the clock\'s volume).', 'min': 1, 'max': 100},
               'seconds': {'type': 'number', 'description': '3-30 (default 8).', 'min': 3, 'max': 30}}, 40)
        def test_sound(a):
            name = a.get('sound') or 'yellowstone dawn'
            if name not in self.sounds.names():
                raise R.Bad(f'There\'s no sound "{name}": alarm.sounds lists them.')
            if not self.find():
                raise dm.ToolError('no_speaker', 'No speaker is plugged into the clock. Any USB speaker works that takes sound over USB.')
            v, secs = a.get('volume') or self.settings['volume'], float(a.get('seconds') or 8)
            t0 = time.time()
            if not eng.test_sound(name, v, secs):
                raise dm.ToolError('busy', 'An alarm or a preview is on now.')
            while time.time() - t0 < min(secs, 6) and not (self.player.heard_at > t0):
                time.sleep(0.2)
            self.failed = None if self.player.heard_at > t0 else self.player.error or 'The speaker is plugged in but didn\'t take the sound.'
            if self.failed:
                raise dm.ToolError('failed', self.sound_problem())
            return {'playing': name, 'volume': v, 'note': 'The speaker is playing it. The clock can\'t hear, so ask the person.'}

        # the light

        @tool('pair', 'Pair with the owner\'s Hue bridge. If this Pi is paired with it already, by this module or the Hue one, that\'s used and nobody presses anything. If the answer is waiting, have someone press the round button on the bridge within 5 minutes; alarm.status says when it\'s paired.',
              {'address': {'type': 'string', 'description': 'The bridge\'s address on the home network, only if it isn\'t found by itself.', 'maxLength': 15}}, 30)
        def pair(a):
            if self.bridge.paired and not a.get('address'):
                try:
                    self.bridge.call('GET', '/clip/v2/resource/bridge')
                    return {'state': 'already paired'}
                except H.HueError as e:
                    if e.code != 'unpaired':
                        raise
            self.bridge.pair(a.get('address'))
            return {'state': 'waiting', 'seconds': 300, 'next': 'Ask them to press the round button on the Hue bridge, then call alarm.status.'}

        @tool('lights', 'The lights on the Hue bridge, with their rooms, and which are chosen. Let the person pick.', ttl=30)
        def lights(a):
            return [{**{k: v for k, v in l.items() if v is not None}, 'chosen': l['id'] in self.settings['lights']} for l in self.bridge.lights()]

        @tool('use_lights', 'Choose the lights for the sunrise, saved on the clock. It never touches any other light. Only ones the person picked.',
              {'ids': {'type': 'string', 'description': 'Their ids from alarm.lights, separated by commas; empty for none.', 'required': True, 'maxLength': 400}})
        def use_lights(a):
            ids = [x.strip() for x in str(a.get('ids') or '').split(',') if x.strip()]
            there = {l['id']: l for l in self.bridge.lights()} if ids else {}
            for i in ids:
                if i not in there:
                    raise R.Bad(f'"{i}" isn\'t a light on this bridge: use the id from alarm.lights.')
                if not there[i]['dims']:
                    raise R.Bad(f'"{there[i]["name"]}" can\'t be dimmed, so it can\'t do a sunrise.')
            self.settings['lights'] = ids[:8]
            self.save_settings()
            self.tell_lights()
            plain = [there[i]['name'] for i in ids if not there[i]['color']]
            return {'chosen': [{'name': there[i]['name'], 'room': there[i]['room']} for i in ids[:8]],
                    **({'note': f'{", ".join(plain)} can\'t show color: the sunrise there is only brightness and white.'} if plain else {})}

        # the rest

        @tool('settings', 'The clock\'s own settings; give the ones that change.',
              {'volume': {'type': 'number', 'description': '10-100: how loud 100 in a routine is.', 'min': 10, 'max': 100},
               'speaker_level': {'type': 'number', 'description': '10-100: the speaker\'s own volume (default 50). Lower it if the speaker hisses or crackles, then raise volume to make up.', 'min': 10, 'max': 100},
               'snooze_minutes': {'type': 'number', 'description': '1-30.', 'min': 1, 'max': 30},
               'light_after_minutes': {'type': 'number', 'description': '0-240: how long the light stays on after Stop, before a slow fade off.', 'min': 0, 'max': 240},
               'inbox': {'type': 'boolean', 'description': 'false: no Inbox notices when something is wrong.'}})
        def settings(a):
            for k, lo, hi in (('volume', 10, 100), ('speaker_level', 10, 100), ('snooze_minutes', 1, 30), ('light_after_minutes', 0, 240)):
                if a.get(k) is not None:
                    self.settings[k] = R.number(a[k], lo, hi, k)
            if a.get('speaker_level') is not None:
                self.player.level = self.settings['speaker_level']
                sp = self.find()
                if sp:
                    S.speaker_level(sp['card'], self.player.level)
            if isinstance(a.get('inbox'), bool):
                self.settings['inbox'] = a['inbox']
            self.save_settings()
            return {k: self.settings[k] for k in ('volume', 'speaker_level', 'snooze_minutes', 'light_after_minutes', 'inbox')}

        @tool('report', 'Check it all (schedule, speaker, light, sounds) without light or noise, and put the result in the owner\'s Inbox. Once, at the end of setting up; after a fix, alarm.status is enough.', ttl=40)
        def report(a):
            good, bad = self.checked()
            title = 'Your alarm clock is ready' if not bad else 'Your alarm clock needs something'
            body = ('Works: ' + ' '.join(good) if good else '') + ('\n\nTo fix: ' + ' '.join(bad) if bad else '')
            m.notice(f'report.{int(self.now())}', 'report', title, body.strip())
            return {'works': good, 'to_fix': bad, 'sent': 'to the owner\'s Inbox'}

        @tool('snooze', 'Snooze the alarm that\'s ringing now. Only when a person asks.', ttl=10)
        def snooze(a):
            if not eng.snooze():
                raise dm.ToolError('nothing_on', 'No alarm is ringing.')
            return self.said()

        @tool('stop', 'Stop the alarm, the sunrise or the preview that\'s on now. After an alarm or a sunrise the light goes to full and stays on a while, for getting up. Only when a person asks.',
              {'light_off': {'type': 'boolean', 'description': 'true: they\'re staying in bed, so the light fades off instead.'}}, 10)
        def stop(a):
            if not eng.stop(dark=a.get('light_off') is True):
                raise dm.ToolError('nothing_on', 'Nothing is on.')
            return self.said()

        m.handlers['face'] = lambda a: {**eng.face(), 'pairing': self.bridge.pairing()}  # for the clock's own screen; no tool of an AI's

    def take(self, name, f):
        """A sent file into sounds/: a WAV as it is; anything else through mpg123, as a throwaway user with no network."""
        with tempfile.TemporaryDirectory(dir=self.m.state_dir) as tmp:
            src, wav = os.path.join(tmp, 'in'), os.path.join(tmp, 'out.wav')
            with f.open() as i, open(src, 'wb') as o:
                head = i.read(12)
                o.write(head)
                while chunk := i.read(1 << 20):
                    o.write(chunk)
            if head[:4] == b'RIFF' and head[8:] == b'WAVE':
                wav = src
            else:
                with open(src, 'rb') as i, open(wav, 'w+b') as o:
                    try:
                        r = self.m.sandbox('mp3', ['-q', '-m', '-r', str(S.RATE), '-e', 's16', '-n', str(int(MAX_SECONDS / 0.026)), '-w', '/work/out.wav', '/work/in.mp3'],
                                           [(i.fileno(), 'in.mp3', 'r'), (o.fileno(), 'out.wav', 'w')])
                    except dm.IPCError as e:
                        raise dm.ToolError('failed', f'The Pi couldn\'t open that file ({e}).')
                if r.get('rc') != 0:
                    raise R.Bad('That isn\'t a WAV or MP3 this clock can play.')
            try:
                return self.sounds.add(name, wav)
            except ValueError as e:
                raise R.Bad(str(e))

    def checked(self):
        """(what works, what doesn't), in sentences for the owner."""
        good, bad = [], []
        nxt = self.engine.face()['next_at']
        if nxt:
            t = datetime.datetime.fromtimestamp(nxt)
            good.append(f'The next alarm is {t.strftime("%A, %B %-d at %-I:%M %p")}.')
        else:
            bad.append('All alarms are off.' if self.schedule.paused else 'No alarm is set.')
        sp = self.find()
        if sp and self.player.heard_at and not self.sound_problem():
            good.append('The speaker plays.')
        elif sp:
            bad.append(self.player.error or self.failed or 'The speaker is plugged in, but no sound has been tried on it: ask your AI to play one.')
        else:
            bad.append('No speaker is plugged in, so alarms are silent.')
        lost = [n for n in CREDITS if self.sounds.missing(n)]
        if lost:
            bad.append('The birdsong hasn\'t downloaded yet, so a chime plays instead.')
        if not self.bridge.paired:
            bad.append(str(self.bridge.trouble or 'No Hue bridge is paired, so there is no sunrise light.'))
        elif not self.settings['lights']:
            bad.append('No light is chosen for the sunrise.')
        else:
            why = self.engine.light_problem()
            if why:
                bad.append(why)
            else:
                good.append(f'The Hue bridge and {"the chosen light answer" if len(self.settings["lights"]) == 1 else "the chosen lights answer"}.')
        return good, bad

    def card(self):
        if self.bridge.pairing() and self.engine.face()['mode'] == 'idle':
            return {'job': f'pair.{int(self.bridge.pairing_until)}', 'phase': 'running', 'title': 'Hue bridge', 'state': 'Press the round button',
                    'note': 'It\'s on top of your Hue bridge. This clock pairs with it within a few seconds.', 'brightness': 100}
        return self.engine.card()


STREAM = {'name': 'alarm', 'kind': 'telemetry', 'about': 'The alarm clock: mode (idle, sunrise, ringing, snoozed, preview), progress 0-1 and the next alarm (Unix seconds)',
          'rate_hz': 0.2, 'chart': ['progress']}


def main(m=None, **parts):
    m = m or dm.Module(folder=HERE)
    c = Clock(m, **parts)
    m.stream(STREAM)
    m.reading = lambda: {'stream': 'alarm', 'data': c.engine.face()}
    m.status = c.card
    m.busy = c.engine.busy
    m.on_dismiss = lambda job: c.engine.dismissed()
    m.on_stop = c.player.stop
    return m, c


if __name__ == '__main__':
    m, c = main()
    threading.Thread(target=c.engine.run, daemon=True).start()
    threading.Thread(target=c.lamps.run, daemon=True).start()
    m.serve()
