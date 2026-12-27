#!/usr/bin/env python3
"""
The printer device module: an Elegoo Neptune 2S (Marlin over USB serial) on a Throwcast Pi. Built the way anyone's
module is (device_module, module.json); ours is only signed.

The Pi starts it when the printer's USB serial chip is plugged in, as dm-printer in dialout, with no network but what
printer.upload needs (internet, public hosts only: printer.public_host). Its state is its own folder: print files, the
job buffer, the "printing" marker, finished prints for the Inbox. The slicer runs in the module's sandbox job.
"""
import json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')  # device_module and device_buffer, from the Pi's core
import device_buffer, device_module as dm, printer as P

PROFILE_ETC = os.environ.get('PRINTER_PROFILE', '/etc/device-modules/printer/profile.json')


def notice(outcome, s):
    """The Inbox notice for a print that finished or failed: (title, body, urgency), plain words, short."""
    s = s or {}
    mins = int(s.get('elapsed_s') or 0) // 60
    took = f'{mins // 60} h {mins % 60} min' if mins >= 60 else f'{mins} min'
    r = s.get('ranges') or {}
    peak = ', '.join(f'{k.split(".")[0]} up to {v["max"]} °C' for k, v in r.items())
    if outcome == 'stopped':
        return 'Print stopped', f'The 3D printer\'s print was stopped on the printer after {took}.', 'normal'
    if outcome == 'finished':
        return 'Print finished', f'The 3D printer finished after {took}.' + (f' {peak[0].upper() + peak[1:]}.' if peak else ''), 'normal'
    err = next((e.get('data', {}).get('error') or e.get('data', {}).get('why') for e in reversed(s.get('events') or [])
                if e.get('name') in ('error', 'failed') and (e.get('data', {}).get('error') or e.get('data', {}).get('why'))), None)
    pct = s.get('pct')
    return 'Print failed', (f'The 3D printer stopped with an error after {took}' + (f', at {pct:.0f} %' if isinstance(pct, (int, float)) else '')
                            + '.' + (f' It said: {err}'[:300] if err else '')), 'now'


def slicer_in_sandbox(m):
    """Files.sandbox: the manifest's "slice" job, on the model, settings and output open here. (exit code, last line)."""
    def run(model, kind, ini, out, center):
        fds = []
        try:
            fds.append(os.open(model, os.O_RDONLY | os.O_NOFOLLOW))
            fds.append(os.open(ini, os.O_RDONLY | os.O_NOFOLLOW))
            fds.append(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600))
            v = m.sandbox('slice', ['--datadir', '/work/data', '--export-gcode', '--load', '/work/slice.ini', '--center', center,
                                    '-o', '/work/out.gcode', f'/work/model.{kind}'],
                          [(fds[0], f'model.{kind}', 'r'), (fds[1], 'slice.ini', 'r'), (fds[2], 'out.gcode', 'w')])
        except dm.IPCError as e:
            return 1, str(e)
        finally:
            for fd in fds:
                os.close(fd)
        return int(v.get('rc', 1)), str(v.get('tail') or '')
    return run


IDLE_CHOICES = (5, 10, 20)  # minutes; never longer than printer.IDLE_HEAT_S


def add_settings(m, p):
    """printer.settings: what the screen's Settings page shows (module.json settings) and the owner's AI can set. Saved
    on the Pi. How the screen shows a print is the Pi's status view (status.view), not this."""
    path = os.path.join(m.state_dir, 'settings.json')
    try:
        with open(path) as f:
            saved = json.load(f)
        if saved.get('idle_heat_minutes') in IDLE_CHOICES:
            p.idle_heat = min(P.IDLE_HEAT_S, saved['idle_heat_minutes'] * 60)
    except (OSError, ValueError, AttributeError):
        pass

    def values():
        return {'idle_heat_minutes': p.idle_heat // 60,
                'printer': f'{P.PROFILE["name"]}, {"connected" if p.found else "not connected"}'}

    @m.tool('settings', 'The printer\'s own settings; give the ones that change. idle_heat_minutes: how long the heaters stay '
            'on with nothing printing (a preheat nobody followed up) before they turn off by themselves.',
            {'idle_heat_minutes': {'type': 'number', 'description': '5, 10 or 20.', 'enum': list(IDLE_CHOICES)}}, 10)
    def settings(a):
        v = a.get('idle_heat_minutes')
        if v is not None:
            if v not in IDLE_CHOICES or isinstance(v, bool):
                raise dm.ToolError('bad_args', 'idle_heat_minutes is 5, 10 or 20.')
            p.idle_heat = min(P.IDLE_HEAT_S, int(v) * 60)
            dm.private_write(path, json.dumps({'idle_heat_minutes': int(v)}))
        return values()


def main(m=None):
    m = m or dm.Module(folder=HERE)
    P.log = dm.log
    # Another Marlin printer than the Neptune 2S: a profile.json (printer.load_profile). A bad one: no tools, and why.
    try:
        used = P.load_profile([PROFILE_ETC, os.path.join(HERE, 'profile.json')])
        dm.log('printer: profile', PROFILE_ETC if used == PROFILE_ETC else used or 'Neptune 2S (built in)', '-', P.PROFILE['name'])
    except P.PrinterError as e:
        dm.log('printer: the profile is not right, so no printer:', e)
        m.available = lambda: False
        m.serve()
        return
    try:
        buffer = device_buffer.Buffer(os.path.join(m.state_dir, 'buffer'), 'printer', sample_every=60, idle_every=600,
                                      fields=['nozzle.c', 'bed.c'], progress='pct')
    except Exception as e:  # a bad buffer file: run without one rather than not at all
        dm.log('printer: no buffer:', type(e).__name__, e)
        buffer = None

    def on_notice(job, outcome, summary):
        title, body, urgency = notice(outcome, summary)
        m.notice(f'{job}.{outcome}', outcome, title, body, urgency)

    p = P.Printer(buffer=buffer, on_notice=on_notice)
    # While it runs a print: a start mid-print (a crash, a power cut) turns the heaters off and says it failed.
    p.marker = os.path.join(m.state_dir, 'printing')
    try:
        p.files = P.Files(os.path.join(m.state_dir, 'files'))
        if m.manifest['sandbox'].get('slice') and os.environ.get('DEVICE_MODULE_SOCKET'):
            p.files.sandbox = slicer_in_sandbox(m)
    except OSError as e:
        dm.log('printer: no files folder:', e)

    def tool(name):
        def run(args):
            try:
                return p.run(name, args)
            except P.PrinterError as e:
                raise dm.ToolError(e.code, str(e))
        return run
    for t in P.TOOLS:
        m.add_tool(t, tool(t['name'].split('.', 1)[1]))
    add_settings(m, p)
    m.stream(P.STREAM)
    m.available = lambda: p.found
    m.busy = lambda: bool(p.host)

    def reading():
        if not p.found:
            return None
        st = p.snapshot()
        return {'stream': 'printer', 'data': {'state': st['state'], 'nozzle': st['nozzle'], 'bed': st['bed'],
                                              'pct': (st.get('printing') or {}).get('pct')}}
    m.reading = reading
    m.status = p.screen_status
    m.on_stop = p.stop
    p.start()
    m.serve()


if __name__ == '__main__':
    main()
