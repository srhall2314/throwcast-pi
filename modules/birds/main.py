#!/usr/bin/env python3
"""
The birds device module: the Pi's shared mic (its own, or a remote one; mic.py), the BirdNET 3.0 models (Cornell Lab of Ornithology and Chemnitz University of
Technology, Apache 2.0, not ours and no endorsement) and the screen's status view. It hears a bird, names it and shows
it over the board, with no AI and no internet in between.

The models aren't in this folder: module.json's files name them, and the Pi fetches them before the module starts.
Settings, the owner's: /var/lib/device-modules/birds/config.json (birds.py, DEFAULTS). birds.place writes the place there.
"""
import datetime, os, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')
import device_module as dm, birds as B

MIC = 'tc.sense/mic'
FULL_HZ = 44100   # a mic that records at less can't hear most birdsong
HOP_S = 1.5   # a new window every 1.5 s, half over the last, so a call cut by one window's edge is whole in the next


class Place:
    """Where the mic is. config.json has it; tc.birds/place is the same for this Pi's other modules, and the owner's AI
    may change it there too. Birds never waits for the registry."""

    def __init__(self, m, birds, engine, config):
        self.shared = getattr(m, 'shared', None)   # a Pi before 0.25 has no registry
        self.birds, self.engine, self.config, self.told = birds, engine, config, False

    def use(self, lat, lon):
        self.birds.c.update(lat=lat, lon=lon)
        self.engine.place(lat, lon)

    def set(self, lat, lon):
        """From birds.place. ValueError or OSError: nothing was saved."""
        lat, lon = B.save_place(self.config, lat, lon)
        self.use(lat, lon)
        self.tell()
        return lat, lon

    def tell(self):
        if not self.shared:
            return
        try:
            self.shared.define('place', level='all', about='Where the bird mic is, to 0.1 of a degree: {lat, lon}.', check=B.shared_place)
            if self.birds.c['lat'] is None:
                self.shared.delete('place')
            else:
                self.shared.set('place', {'lat': round(self.birds.c['lat'], 1), 'lon': round(self.birds.c['lon'], 1)})
            self.shared.on_change('place', self.changed)
            self.told = True
        except (dm.IPCError, OSError) as e:
            self.told = False
            dm.log('birds: the place isn\'t shared:', type(e).__name__, str(e)[:120])

    def changed(self, v):
        """The owner's AI changed the shared one, or deleted it (None)."""
        if v is None:
            B.forget_place(self.config)
            self.use(None, None)
        else:
            self.use(*B.save_place(self.config, *B.shared_place(v)))


class Listener:
    """The loop: newest window, model, birds."""

    def __init__(self, birds, mic, engine):
        self.birds, self.mic, self.engine = birds, mic, engine
        self.state, self.took, self.stopping = 'starting', None, False

    def step(self, after=0):
        from mic import RATE, to_32k
        x, total = self.mic.latest(int(self.engine.WINDOW_S * RATE), after)
        if x is None:
            self.birds.close_old()
            return after
        t = time.monotonic()
        self.birds.window(self.engine.scores(to_32k(x)))
        self.took = time.monotonic() - t
        return total + int(HOP_S * RATE)

    def run(self):
        after = 0
        while not self.stopping:
            try:
                self.engine.load()
                self.state = 'listening'
                after = self.step(after)
            except FileNotFoundError:
                self.state = 'no models'
                time.sleep(30)
            except Exception as e:
                self.state = 'failed'
                dm.log('listener:', type(e).__name__, str(e)[:200])
                time.sleep(10)
            time.sleep(0.1)


def tools(m, birds, mic, listener, where, wrong=(), config=None):
    @m.tool('status', 'Whether it is listening, its mic, the last bird heard and how many today.', ttl=15)
    def status(a):
        if not where.told:
            where.tell()   # the registry wasn't answering before
        state = listener.state if listener.state != 'listening' or not mic.error else mic.error
        last = birds.last()
        out = {'state': state, 'mic': {'pi': 'this Pi\'s', 'remote': 'the remote mic'}.get(mic.source), 'species_today': len(birds.species()),
               'last': last and {'name': last['name'], 'scientific': last['sci'], 'at': stamp(last['last']), 'best_score': last['best']},
               'species_considered': listener.engine.considered(), 'location_set': birds.c['lat'] is not None,
               'interrupts_again_after_min': birds.c['quiet_min']}
        notes = [f'config.json: {w}.' for w in wrong]
        if state == 'no models':
            notes.append('The bird models aren\'t on this Pi. The Pi fetches them when it starts the module.')
        if birds.c['lat'] is None:
            notes.append('No location is set, so it considers birds of the whole world and is wrong more often. birds.place sets it.')
        if state == 'no mic':
            notes.append('This Pi has no mic now. Plug one in, or ask the owner if they have a remote mic (a small Pi with a USB mic): sense.mic, in this device\'s sense module, finds and pairs one.')
        if mic.hz and mic.hz < FULL_HZ:
            notes.append('This mic records only low sounds, so it misses most birdsong. A USB mic that records at 44.1 kHz or more is needed.')
        if mic.clipped_at and time.time() - mic.clipped_at < 600:
            notes.append('The mic was too loud and distorted in the last 10 minutes: its gain may be too high.')
        if mic.stuck:
            notes.append('The mic sends the same value over and over, which isn\'t sound: its cable or the mic is probably broken.')
        if notes:
            out['notes'] = notes
        return out

    @m.tool('heard', 'The birds heard on a day: each with its visits, up to 10 times (this Pi\'s local time) and best score.',
            args={'day': {'type': 'string', 'description': 'YYYY-MM-DD (default: today).', 'maxLength': 10}}, ttl=15)
    def heard(a):
        day = a.get('day') or datetime.date.today().isoformat()
        if not isinstance(day, str) or not B.DAY.match(day):
            raise dm.ToolError('bad_args', 'day is YYYY-MM-DD.')
        got = birds.heard_on(day)
        return {'day': day, 'species': len(got), 'birds': got[:60]}

    @m.tool('place', 'Set where the mic is, so only birds likely there this week are considered. Kept to 0.1 of a degree; no address. This Pi\'s other modules can read it.',
            args={'lat': {'type': 'number', 'description': 'Latitude, rounded to 0.1.', 'required': True, 'min': -90, 'max': 90},
                  'lon': {'type': 'number', 'description': 'Longitude, rounded to 0.1 (west is negative).', 'required': True, 'min': -180, 'max': 180}})
    def place(a):
        for k in ('lat', 'lon'):
            v, (low, high) = a.get(k), B.LIMITS[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
                raise dm.ToolError('bad_args', f'{k} is a number, {low} to {high}.')
        try:
            lat, lon = where.set(a['lat'], a['lon'])
        except (OSError, ValueError):
            raise dm.ToolError('failed', 'config.json on the Pi can\'t be read or written, so the place wasn\'t saved. The owner fixes or deletes it.')
        return {'lat': lat, 'lon': lon, 'note': 'Saved. birds.status shows how many species it considers there, in a few seconds.'}

    def values():
        return {'show_s': birds.c['show_s'], 'quiet_min': birds.c['quiet_min'], 'how_sure': B.how_sure(birds.c)}

    @m.tool('settings', 'How long a bird is shown, how soon the same one shows again, and how sure it has to be. Give the ones that change; with none, it answers them all.',
            args={'show_s': {'type': 'number', 'description': 'Seconds a bird stays on the screen after it was last heard, 10-3600.', 'min': 10, 'max': 3600},
                  'quiet_min': {'type': 'number', 'description': 'Minutes before the same bird takes the screen again, 0-1440.', 'min': 0, 'max': 1440},
                  'how_sure': {'type': 'string', 'description': 'relaxed (more birds, more wrong ones), normal or strict (fewer of both).', 'enum': list(B.SURE)}})
    def settings(a):
        new = {}
        for k in ('show_s', 'quiet_min'):
            v, (low, high) = a.get(k), B.LIMITS[k]
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
                raise dm.ToolError('bad_args', f'{k} is a number, {low} to {high}.')
            new[k] = v
        level = a.get('how_sure')
        if level is not None:
            if not isinstance(level, str) or level not in B.SURE:
                raise dm.ToolError('bad_args', f'how_sure is {", ".join(B.SURE)}.')
            new['min_score'], new['sure_score'] = B.SURE[level]
        if new:
            try:
                B.save(config, new)
            except (OSError, ValueError):
                raise dm.ToolError('failed', 'config.json on the Pi can\'t be read or written, so nothing was saved. The owner fixes or deletes it.')
            birds.c.update(new)
        return values()


def stamp(t):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(t))


STREAM = {'name': 'birds', 'kind': 'telemetry', 'about': 'The birds heard: the one on screen now, the last one, and today\'s with visits and last time (Unix seconds)',
          'rate_hz': 0.2, 'chart': ['species_today', 'visits_today']}


def watch_mic(m, mic, wait=time.sleep):
    """Hear when the Pi gets a mic, or loses it. The registry may still be starting."""
    while not mic.stopping:
        try:
            m.shared.on_change(MIC, mic.changed)
            old = os.path.join(m.state_dir, 'outdoor.json')
            if m.shared.get(MIC) and os.path.exists(old):   # the remote's pairing: the Pi's mic service has it now
                os.unlink(old)
            return
        except (dm.IPCError, OSError):
            wait(10)


def main(m=None, mic=None, engine=None):
    m = m or dm.Module(folder=HERE)
    config = os.path.join(m.state_dir, 'config.json')
    c, wrong = B.settings(config)
    for w in wrong:
        dm.log('config.json:', w)
    birds = B.Birds(B.Log(os.path.join(m.state_dir, 'heard'), c['keep_days']), c, row=getattr(m, 'row', None))  # a Pi before 0.19 has no rows
    if hasattr(m, 'keeps_rows'):
        m.keeps_rows(*B.ROWS)
    if mic is None:
        from mic import Mic
        shared = getattr(m, 'shared', None)
        mic = Mic(lambda: shared.get(MIC) if shared else None, log=dm.log)
    if engine is None:
        from engine import Engine
        import runtime
        runtime.use(getattr(m, 'files_dir', None), os.path.join(m.state_dir, 'cache'), log=dm.log)
        # models/ is where 0.3 and before kept them; a Pi before 0.20 doesn't fetch files/.
        folders = [getattr(m, 'files_dir', None) or os.path.join(m.state_dir, 'files'), os.path.join(m.state_dir, 'models')]
        engine = Engine(folders, c['lat'], c['lon'])
    listener = Listener(birds, mic, engine)
    where = Place(m, birds, engine, config)
    where.tell()
    tools(m, birds, mic, listener, where, wrong, config)
    m.stream(STREAM)
    m.reading = lambda: {'stream': 'birds', 'data': birds.reading()}
    m.status = birds.status_card

    def stop():
        listener.stopping = True
        mic.stop()
        birds.close_old(every=True)
    m.on_stop = stop
    return m, birds, mic, listener


if __name__ == '__main__':
    m, birds, mic, listener = main()
    mic.start()
    threading.Thread(target=watch_mic, args=(m, mic), daemon=True).start()
    threading.Thread(target=listener.run, daemon=True).start()
    m.serve()
