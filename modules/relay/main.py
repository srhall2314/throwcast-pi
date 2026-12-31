#!/usr/bin/env python3
"""
relay: one relay on a GPIO pin, switched by an AI through Kyle. A template: copy this folder, rename it (the folder's
name and module.json's "name" match, and every tool starts with it), and replace Relay with your device.

Run it on your computer first, with no Pi: `device-module-dev shell modules/relay` (it pretends to be the relay when
there's no GPIO). On a Pi: copy the folder to /opt/device-modules/relay/ and run `sudo device-module reload`.

Settings, from the environment or a settings.json beside this file: RELAY_PIN (BCM number, default 17), RELAY_MAX_MIN
(the longest an AI may switch it on, default 30), RELAY_ACTIVE_LOW (1 for boards that switch on a low pin).
"""
import json, os, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')  # device_module, from the Pi's core
import device_module as dm


def settings():
    s = {'RELAY_PIN': 17, 'RELAY_MAX_MIN': 30, 'RELAY_ACTIVE_LOW': 0}
    try:
        with open(os.path.join(HERE, 'settings.json')) as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    for k in s:
        if os.environ.get(k):
            s[k] = os.environ[k]
    return {k: int(v) for k, v in s.items()}


class Relay:
    """The hardware. Replace this class with your device: open it, switch it, read it, make it safe."""

    def __init__(self, pin, active_low=False):
        self.pin = pin
        try:
            from gpiozero import OutputDevice  # on a Pi (python3-gpiozero, installed from module.json's packages)
            self.out = OutputDevice(pin, active_high=not active_low, initial_value=False)
            self.simulated = False
        except Exception as e:  # no GPIO here (a laptop, or the pin is taken): pretend, and say so
            dm.log(f'relay: no GPIO {pin} ({type(e).__name__}), simulating')
            self.out, self.simulated = None, True
        self.on = False

    def set(self, on):
        if self.out:
            self.out.on() if on else self.out.off()
        self.on = on


def main():
    cfg = settings()
    m = dm.Module(folder=HERE)
    relay = Relay(cfg['RELAY_PIN'], bool(cfg['RELAY_ACTIVE_LOW']))
    lock = threading.Lock()
    # Counted on time.monotonic(), not the clock: the Pi's clock jumps when it's set from the network.
    run = {'since': None, 'until': None, 'by': None, 'n': 0}

    def switch_off(why):
        with lock:
            if why == 'timer' and not (run['until'] and time.monotonic() >= run['until']):
                return   # switched on again just now
            was, started = relay.on, run['since']
            relay.set(False)
            run.update(since=None, until=None, by=None)
        if was and why == 'timer':
            mins = round((time.monotonic() - started) / 60)
            m.notice(f'run{run["n"]}.finished', 'finished', 'Relay switched off', f'It was on for {mins} min, as asked.')

    # The watchdog: the time limit is enforced here, on the Pi, whatever the AI does or if it disappears.
    def watchdog():
        while True:
            time.sleep(1)
            switch_off('timer')
    threading.Thread(target=watchdog, daemon=True).start()

    def iso(t):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + t - time.monotonic())) if t else None

    @m.tool('status', 'On or off, since when, and when it turns itself off.', ttl=10)
    def status(args):
        return {'state': 'on' if relay.on else 'off', 'since': iso(run['since']), 'off_at': iso(run['until']),
                'max_minutes': cfg['RELAY_MAX_MIN'], 'simulated': relay.simulated}

    @m.tool('on', 'Switch it on for a number of minutes; it turns itself off after.', args={
        'minutes': {'type': 'number', 'description': 'How long to stay on.', 'required': True, 'min': 1, 'max': cfg['RELAY_MAX_MIN']},
        'note': {'type': 'string', 'description': 'Why, for the log.', 'maxLength': 200}}, ttl=15)
    def on(args):
        mins = args.get('minutes')
        if isinstance(mins, bool) or not isinstance(mins, (int, float)) or not 1 <= mins <= cfg['RELAY_MAX_MIN']:
            # Caps are checked here even though Kyle checks min and max: the module is the last word on safety.
            raise dm.ToolError('bad_args', f'minutes is 1 to {cfg["RELAY_MAX_MIN"]}.')
        with lock:
            now = time.monotonic()
            if not relay.on:
                run.update(since=now, n=run['n'] + 1)
            relay.set(True)
            run.update(until=now + mins * 60, by=str(args.get('note') or '')[:200] or None)
        dm.log(f'relay: on for {mins} min', run['by'] or '')
        return status({})

    @m.tool('off', 'Switch it off now.', ttl=10)
    def off(args):
        switch_off('asked')
        return status({})

    m.stream({'name': 'relay', 'kind': 'telemetry', 'about': 'On or off, and seconds left on the timer'})
    m.reading = lambda: {'stream': 'relay', 'data': {'on': relay.on,
                                                    'left_s': max(0, round(run['until'] - time.monotonic())) if run['until'] else 0}}
    m.on_stop = lambda: switch_off('stop')   # the Pi stops the module: make it safe first
    m.serve()


if __name__ == '__main__':
    main()
