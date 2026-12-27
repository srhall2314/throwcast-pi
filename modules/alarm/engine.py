"""
engine: runs the alarms. Twice a second it asks the schedule what's on, and moves the sound, the lights and the screen's
card along the routine. Everything follows from the clock and a small saved state, so a Pi that restarts in the middle
picks up where it should be.
"""
import datetime, json, os, threading, time

import routine as R, sound as S
from lamps import JOIN_MS, OFF_S, along

RING_MAX = 30 * 60           # an alarm nobody stops goes quiet after this; each snooze starts it over
LONGEST = 3 * 3600           # snoozing and all
CHECKS = (10 * 3600, 1800)   # before the sunrise starts: the speaker and the lights, looked at in time to fix them
SYNCED = '/run/systemd/timesync/synchronized'

SETTINGS = {'volume': 70, 'speaker_level': 50, 'snooze_minutes': 9, 'light_after_minutes': 30, 'lights': [], 'inbox': True}


def clock_ok(path=SYNCED, uptime='/proc/uptime'):
    """A Pi has no clock of its own while it's off: right after a start its time is wrong until it has asked the
    network. Three minutes on, with no network, its own idea is the best there is."""
    if os.path.exists(path):
        return True
    try:
        with open(uptime) as f:
            return float(f.read().split()[0]) > 180
    except (OSError, ValueError):
        return True


class Engine:
    def __init__(self, schedule, routines, lamps, player, path, write, settings, notice=lambda *a: None, find=S.speaker,
                 now=time.time, ready=clock_ok, log=print):
        self.schedule, self.routines, self.lamps, self.player = schedule, routines, lamps, player
        self.path, self.write, self.settings, self.notice, self.find = path, write, settings, notice, find
        self.now, self.ready, self.log = now, ready, log
        self.lock = threading.RLock()
        self.run_now = None     # the alarm that's on: {key, at, start, routine, name, ...}
        self.preview_now = None
        self.after = None       # the light staying on after Stop: {until, routine}
        self.test_until = 0
        try:
            with open(path) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        for k, v in (('done', {}), ('told', {}), ('active', None), ('after', None)):
            self.state.setdefault(k, v)

    def save(self):
        cut = (datetime.datetime.fromtimestamp(self.now()) - datetime.timedelta(3)).date().isoformat()
        for k in ('done', 'told'):
            self.state[k] = {x: v for x, v in self.state[k].items() if x.split('|')[-1][:10] >= cut}
        self.write(self.path, json.dumps(self.state))

    # -- what's on

    def routine(self, name):
        return self.routines.all.get(name) or self.routines.all[R.DEFAULT_NAME]

    def ends(self, key, at):
        """When an alarm nobody stops goes quiet."""
        a = self.state['active'] or {}
        return min((a.get('rung_from') or at) if a.get('key') == key else at, at + LONGEST) + RING_MAX

    def alarms(self, now, ahead=15):
        """The alarms still to run or running, soonest first."""
        out = []
        for at, date, a in self.schedule.near(now, ahead=ahead):
            key = f'{date}T{a["time"]}'
            if key not in self.state['done'] and self.ends(key, at) > now:
                r = self.routine(a['routine'])
                out.append({'key': key, 'date': date, 'at': at, 'start': at - r['minutes'] * 60, 'name': a['routine'], 'routine': r})
        return out

    def tick(self):
        with self.lock:
            now = self.now()
            if self.test_until and now >= self.test_until:
                self.test_until = 0
                self.player.stop('test')
            if not self.ready():
                return
            self.missed(now)
            soon = self.alarms(now)
            due = next((a for a in soon if a['start'] <= now), None)
            if self.run_now and (not due or due['key'] != self.run_now['key']):
                self.end('its day was changed', keep_light=bool(due))
            if due and not self.run_now:
                self.begin(due, now)
            if self.run_now:
                self.sounds(now)
            elif self.preview_now:
                self.preview_tick(now)
            self.after_tick(now)
            for a in soon[:1]:
                self.check_ahead(a, now)

    def missed(self, now):
        for at, date, a in self.schedule.near(now, ahead=1):
            key = f'{date}T{a["time"]}'
            if self.ends(key, at) <= now < at + 86400 and key not in self.state['done']:
                on = self.run_now and self.run_now['key'] == key
                self.state['done'][key] = 'nobody stopped it' if on else 'the clock was off'
                if on:
                    self.finish_run(now)
                self.save()

    def changed(self):
        """The schedule was changed: an alarm set for a time that has just passed is for next time, not for now."""
        with self.lock:
            now = self.now()
            for a in self.alarms(now, ahead=1):
                if a['at'] <= now and not (self.run_now and self.run_now['key'] == a['key']):
                    self.state['done'][a['key']] = 'set after its time'
            self.save()

    def begin(self, a, now):
        if self.preview_now:
            self.stop_preview(keep_light=True)
        ours = self.lamps.began()  # lit by a preview, by yesterday's alarm or by this one at its old time
        saved = self.state['active'] if (self.state['active'] or {}).get('key') == a['key'] else None
        self.after = self.state['after'] = None
        self.run_now = {**a, 'snooze_until': (saved or {}).get('snooze_until') or 0, 'rung_from': (saved or {}).get('rung_from') or a['at']}
        self.log('alarm:', a['key'], a['name'], 'picked up again' if saved else 'starts')
        self.state['active'] = {'key': a['key'], 'snooze_until': self.run_now['snooze_until'], 'rung_from': self.run_now['rung_from'],
                                'lit': ours or bool((saved or {}).get('lit'))}
        self.save()
        if a['routine']['light'] and self.settings['lights']:
            start = a['start']
            late = now - start > 60  # the clock was off, or the alarm was set after its sunrise should have begun
            self.lamps.follow(self.settings['lights'], along(a['routine'], lambda t: (t - start) / 60), resume=self.state['active']['lit'])
            if late:
                for l in self.lamps.lamps.values():
                    l['join'] = True
        else:
            self.lights_off(60)

    def mode(self, now):
        a = self.run_now
        if not a:
            return 'idle'
        if now < a['snooze_until']:
            return 'snoozed'
        return 'sunrise' if now < a['at'] else 'ringing'

    def sounds(self, now):
        a = self.run_now
        m = self.mode(now)
        if self.lamps.began() and not self.state['active'].get('lit'):
            self.state['active']['lit'] = True
            self.save()
        if m == 'snoozed':
            self.player.stop('main')
            self.player.stop('late')
            return
        got = R.sound_at(a['routine'], min((now - a['start']) / 60, a['routine']['minutes']))
        if got:
            v = got[1]
            if m == 'ringing' and a['rung_from'] > a['at']:  # back after a snooze: up to full in half a minute
                v *= min(1.0, 0.6 + 0.4 * (now - a['rung_from']) / 30)
            self.player.play('main', got[0], v * self.settings['volume'] / 100)
        late = a['routine']['if_not_stopped']
        if m == 'ringing' and now >= a['rung_from'] + late['after_minutes'] * 60:
            self.player.play('late', late['sound'], late['volume'] * self.settings['volume'] / 100)
        else:
            self.player.stop('late')
        self.watch(a, now)

    def watch(self, a, now):
        """Tell the owner, once an alarm, that something it needed didn't work."""
        if not (self.player.playing and self.player.error):
            a['silent'] = None
        elif not a.get('silent'):
            a['silent'] = now
        elif now - a['silent'] > 20:
            self.tell('sound', a, 'The alarm has no sound', f'{self.player.error} The screen{" and light are" if self.settings["lights"] else " is"} still on.', 'now')
        if self.lamps.error and now - a['start'] > 60:
            self.tell('light', a, 'The sunrise light isn\'t working', f'{self.lamps.error} The alarm still goes off.')

    def tell(self, what, a, title, body, urgency='normal'):
        k = f'{what}|{a["key"]}'
        if k in self.state['told']:
            return
        self.state['told'][k] = True
        self.save()
        self.log('notice:', title, body)
        if self.settings['inbox']:
            self.notice(k.replace('|', '.'), 'problem', title, body, urgency)

    # -- Snooze and Stop

    def snooze(self):
        with self.lock:
            now = self.now()
            if self.preview_now or self.test_until:
                self.quiet()
                return True
            a = self.run_now
            if not a or self.mode(now) != 'ringing' or now - a['at'] > LONGEST:
                return False
            a['snooze_until'] = a['rung_from'] = now + self.settings['snooze_minutes'] * 60
            self.state['active'].update(snooze_until=a['snooze_until'], rung_from=a['rung_from'])
            self.save()
            self.sounds(now)
            return True

    def stop(self, dark=False):
        """Up: the sound stops, the light goes to its last point in a minute and stays a while. Also ends a sunrise early.
        dark: not getting up after all, so the light fades off instead."""
        with self.lock:
            now = self.now()
            if self.preview_now or self.test_until:
                self.quiet()
                return True
            if not self.run_now:
                return False
            self.state['done'][self.run_now['key']] = 'stopped'
            if not dark:
                self.state['stopped_at'] = now
            self.finish_run(now, dark)
            self.save()
            return True

    def quiet(self):
        if self.preview_now:
            self.stop_preview()
        self.test_until = 0
        self.player.stop()

    def finish_run(self, now, dark=False):
        a, self.run_now, self.state['active'] = self.run_now, None, None
        self.player.stop()
        if not self.lamps.job:
            return
        if dark:
            return self.lights_off(30)
        self.after = self.state['after'] = {'until': now + self.settings['light_after_minutes'] * 60, 'name': a['name']}
        last = R.light_at(a['routine'], a['routine']['minutes'])
        self.lamps.change(lambda t: last, step_s=60)

    def end(self, why, keep_light=False):
        self.log('alarm:', self.run_now['key'], 'ended:', why)
        self.run_now = self.state['active'] = None
        self.player.stop()
        self.save()
        if not keep_light:
            self.lights_off(60)

    def lights_off(self, seconds, back=False):
        """Taken from the walk at once, faded in the background: the bridge can take seconds to answer."""
        lamps = self.lamps.take()
        if lamps:
            threading.Thread(target=self.lamps.fade, args=(lamps, int(seconds * 1000), back), daemon=True).start()

    def after_tick(self, now):
        a = self.after or self.state['after']
        if not a or self.run_now:
            return
        if not self.after:  # a restart while the light was staying on: it's ours to turn off
            last = R.light_at(self.routine(a['name']), self.routine(a['name'])['minutes'])
            if last and self.settings['lights']:
                self.lamps.follow(self.settings['lights'], lambda t: last, step_s=60, resume=True)
            self.after = a
        if now >= a['until']:
            self.after = self.state['after'] = None
            self.save()
            self.lights_off(OFF_S)

    # -- trying things out

    def preview(self, name, seconds, light, sound):
        with self.lock:
            if self.run_now:
                return False
            self.quiet()
            r = self.routine(name)
            t0, mins = self.now(), max(r['minutes'], 0.001)
            self.preview_now = {'name': name, 'routine': r, 'start': t0, 'end': t0 + seconds + 5, 'seconds': seconds, 'sound': sound}
            if light and r['light'] and self.settings['lights']:
                self.after = self.state['after'] = None
                self.lamps.follow(self.settings['lights'], along(r, lambda t: (t - t0) / seconds * mins), step_s=max(1.0, seconds / 60))
                self.lamps.job['adopt'] = True
            return True

    def preview_tick(self, now):
        p = self.preview_now
        if now >= p['end']:
            self.stop_preview()
        elif p['sound']:
            got = R.sound_at(p['routine'], min((now - p['start']) / p['seconds'], 1) * p['routine']['minutes'])
            if got:
                self.player.play('main', got[0], got[1] * self.settings['volume'] / 100)

    def stop_preview(self, keep_light=False):
        self.preview_now = None
        self.player.stop()
        if not keep_light:
            self.lights_off(JOIN_MS / 1000, back=True)

    def test_sound(self, name, volume, seconds):
        with self.lock:
            if self.run_now or self.preview_now:
                return False
            self.test_until = self.now() + seconds
            self.player.play('test', name, volume)
            return True

    # -- looking ahead

    def check_ahead(self, a, now):
        for before in CHECKS:
            k = f'check{before}|{a["key"]}'
            if a['start'] - before <= now < a['start'] and k not in self.state['told']:
                self.state['told'][k] = True
                self.save()
                threading.Thread(target=self.check, args=(a,), daemon=True).start()
                return

    def check(self, a):
        when = datetime.datetime.fromtimestamp(a['at']).strftime('%A at %-I:%M %p')
        if not self.find():
            with self.lock:
                self.tell('nospeaker', a, 'The alarm clock has no speaker', f'No speaker is plugged in, so the alarm on {when} would be '
                          'silent. Plug a USB speaker into the clock.', 'now')
        if a['routine']['light'] and self.settings['lights']:
            why = self.light_problem()
            if why:
                with self.lock:
                    self.tell('nolight', a, 'The sunrise light can\'t be reached', f'{why} The alarm on {when} still goes off.')

    def light_problem(self):
        try:
            there = {l['id']: l for l in self.lamps.bridge.lights()}
        except Exception as e:
            return str(e)
        for i in self.settings['lights']:
            if i not in there:
                return 'A chosen light is no longer on the bridge.'
            if not there[i]['reachable']:
                return f'The bridge can\'t reach "{there[i]["name"]}": it may be unplugged or switched off at the wall.'
        return None

    # -- what the screen and the AI see

    def now_on(self):
        """What's playing and how bright, for an AI that wants to check."""
        with self.lock:
            sounds = [f'{s} at {round(v)}' for s, v in self.player.want.values()]
            return {'sound': ', '.join(sounds) or None,
                    'lights': [{'sent': f'{round(l["to"], 1)}%'} if l['to'] is not None and not l['left'] else {'left': l['left'] or 'not started'}
                               for l in self.lamps.lamps.values()]}

    def face(self):
        with self.lock:
            now = self.now()
            a, p = self.run_now, self.preview_now
            m = 'preview' if p and not a else self.mode(now)
            nxt = next((x for x in self.alarms(now, ahead=60) if not a or x['key'] != a['key']), None)
            out = {'mode': m, 'next_at': nxt and int(nxt['at']), 'paused': self.schedule.paused, 'stopped_at': int(self.state.get('stopped_at') or 0)}
            if a:
                mins = a['routine']['minutes']
                out.update(alarm_at=int(a['at']), routine=a['name'], progress=1.0 if m != 'sunrise' else round((now - a['start']) / 60 / mins, 4),
                           snooze_until=int(a['snooze_until']) if m == 'snoozed' else None)
            elif p:
                out.update(routine=p['name'], progress=round(min(1, (now - p['start']) / p['seconds']), 4))
            return out

    def card(self):
        """The screen's card while something is on, or None. brightness lifts a screen that's dimmed for the night."""
        f = self.face()
        clock = lambda t: datetime.datetime.fromtimestamp(t).strftime('%-I:%M')
        if f['mode'] == 'idle':
            return None
        b = {'sunrise': 3 + 97 * f['progress'], 'preview': 3 + 97 * f['progress'], 'ringing': 100, 'snoozed': 50}[f['mode']]
        card = {'job': f'{f["mode"]}.{f.get("alarm_at") or 0}.{f.get("snooze_until") or 0}', 'phase': 'running', 'brightness': round(b),
                'title': f.get('routine')}
        words = {'sunrise': ('Good morning', 'Tap if you\'re up'), 'preview': ('Preview', 'Tap to stop'), 'ringing': ('Good morning', 'Tap to snooze')}
        if f['mode'] == 'snoozed':
            return {**card, 'state': f'Snoozing until {clock(f["snooze_until"])}', 'note': 'Tap to stop the alarm'}
        return {**card, 'state': words[f['mode']][0], 'note': words[f['mode']][1]}

    def dismissed(self):
        """A tap on the Pi's plain card (no alarm app set): the first snoozes, one while snoozing stops."""
        return self.snooze() or self.stop()

    def busy(self):
        with self.lock:
            now = self.now()
            return bool(self.run_now or self.preview_now or any(a['start'] - 1200 <= now for a in self.alarms(now, ahead=2)))

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.log('engine:', type(e).__name__, str(e)[:200])
            time.sleep(0.5)
