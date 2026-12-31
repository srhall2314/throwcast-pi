#!/usr/bin/env python3
"""
printer: a 3D printer on USB serial running Marlin (an Elegoo Neptune 2S), the printer device module's driver. Standard
library only (the slicer is PrusaSlicer's CLI, in the module's sandbox).

main.py serves it to the Pi (device_module); this file knows nothing of the Pi. It finds the port, keeps it open,
reads temperatures (autoreport, M155) and SD progress (M27 every 10 s), and reconnects when the printer is unplugged.
Status polling sends only the commands in ALLOWED. Everything that heats or moves comes from the control tools: a file
the Pi checked and streams itself (line numbers, checksums, resends), or the fixed pause, resume, cancel, preheat and
cooldown sequences. An AI never sends its own G-code. The module's own safety runs without any AI: heat caps, a stall
watchdog, heaters off when nothing has printed for a while.

Testing without the hardware: PRINTER_PORT=<a pty> (test/test_printer.py). On a Pi, without the kiosk:
  python3 printer.py [seconds]    status every 5 s, then autoreport off and the port closed.
"""
import fcntl, json, os, re, select, struct, sys, termios, threading, time


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


class PrinterError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


PORT = os.environ.get('PRINTER_PORT') or None
BY_ID = '/dev/serial/by-id'
# USB serial chips printer boards use: CH340 (1a86), FTDI, CP210x, and boards that name themselves.
USB_IDS = re.compile(r'1a86|ch340|ftdi|cp210|marlin|prusa|creality|elegoo|bigtreetech|btt|stmicroelectronics|arduino', re.I)
BAUD = int(os.environ.get('PRINTER_BAUD') or 115200)
# The commands step 1 may send, and the arguments each may carry (a full match of what follows the code).
ALLOWED = {'M105': r'', 'M115': r'', 'M27': r'', 'M114': r'', 'M119': r'', 'M31': r'', 'M155': r'S[0-9]{1,2}'}
TEMP_RE = re.compile(r'\b([TB])(\d?):\s*(-?[\d.]+)\s*/\s*(-?[\d.]+)')
STREAM = {'name': 'printer', 'kind': 'telemetry', 'about': 'The 3D printer on this Pi: state (offline, idle, heating, printing, paused, cancelling, error), nozzle and bed temperatures and '
                  'targets (°C), and print progress (pct)', 'rate_hz': 0.2, 'chart': ['nozzle.c', 'bed.c', 'pct']}
# Events the module writes to its buffer: started, first_layer, resumed, paused, progress (25, 50, 75 %), error,
# offline, online, heaters_off, finished, failed, cancelled, stopped. A job closes as finished, failed (an error, a
# stall, the printer lost), cancelled (printer.cancel), stopped (cancelled on the printer) or unknown (it ended while
# the Pi couldn't see the printer).


def find_port():
    """PRINTER_PORT, else the first known USB serial device in /dev/serial/by-id. None when there's none."""
    if PORT:
        return PORT if os.path.exists(PORT) else None
    try:
        names = sorted(os.listdir(BY_ID))
    except OSError:
        return None
    return next((os.path.join(BY_ID, n) for n in names if USB_IDS.search(n)), None)


def command(line):
    """The command as it goes to the printer, or PrinterError when step 1 doesn't allow it."""
    if not isinstance(line, str) or len(line) > 40 or any(c in line for c in '\r\n;*'):
        raise PrinterError('not_allowed', 'One printer command, with no line number, checksum or comment.')
    parts = line.strip().upper().split(None, 1)
    if not parts or parts[0] not in ALLOWED or not re.fullmatch(ALLOWED[parts[0]], parts[1] if len(parts) > 1 else ''):
        raise PrinterError('not_allowed', f'The printer only takes {", ".join(ALLOWED)} for now (read only).')
    return ' '.join(parts)


def open_serial(path, baud=BAUD):
    """The port, raw, with no hang-up on close (-hupcl) and DTR and RTS off, so opening it doesn't reset the board."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        a = termios.tcgetattr(fd)
        a[0] = 0                                                           # iflag: raw
        a[1] = 0                                                           # oflag
        a[2] = (a[2] & ~(termios.CSIZE | termios.PARENB | termios.CSTOPB | termios.HUPCL | getattr(termios, 'CRTSCTS', 0))) \
            | termios.CS8 | termios.CREAD | termios.CLOCAL
        a[3] = 0                                                           # lflag: no echo, no canonical
        speed = getattr(termios, f'B{baud}', termios.B115200)
        a[4] = a[5] = speed
        a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        try:
            fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack('I', termios.TIOCM_DTR | termios.TIOCM_RTS))
        except OSError:
            pass  # a pty (the tests) has no modem lines
        termios.tcflush(fd, termios.TCIFLUSH)
    except Exception:
        os.close(fd)
        raise
    return fd


# ---- control (step 2): the tools that run a whole print. Everything that heats or moves goes through here, and only
# from a file this Pi checked (prepare) or one of the fixed sequences below (pause, resume, cancel, preheat, cooldown).
# An AI never sends its own G-code.

MAX_FILE = 200 * 1024 * 1024
MIN_FREE = 500 * 1024 * 1024
FOUND_MARK = os.environ.get('PRINTER_FOUND_MARK', '')  # a file left once a printer answered ('' none)
FAILED_KEPT = 3600  # seconds a failed download or slice stays in printer.files
BED = {'x': 220.0, 'y': 220.0, 'z': 250.0}          # the Neptune 2S build volume (mm)
SLACK = 15.0                                         # moves this far outside the bed (purge lines, park) are fine
HEAT_CAPS = {'nozzle': 260, 'bed': 100}              # °C: a file or a tool asking for more is refused
IDLE_HEAT_S = 20 * 60                                # heaters on with no print for this long: turned off
STALL_S = 90                                         # nothing at all from the printer for this long mid-print: failed
MAX_DWELL_S = 600                                    # the longest pause (G4) a file may ask for
PARK = {'x': 0.0, 'y': 200.0, 'lift': 10.0}          # where pause and cancel put the head (and how far up)
# What a file may never contain: firmware and settings changes, SD writes, the host's own line numbering. A file may
# hold only the commands in FILE_CODES (below); these are named so the refusal says why.
REFUSED = {'M500', 'M501', 'M502', 'M504', 'M997', 'M999', 'M303', 'M28', 'M29', 'M30', 'M32', 'M928', 'M110', 'M111',
           'M112', 'M540', 'M92', 'M201', 'M203', 'M206', 'M851', 'M907', 'M909', 'M910', 'M913', 'M914', 'M915', 'M916'}
SLICER = os.environ.get('PRINTER_SLICER', '/usr/bin/prusa-slicer')
MATERIALS = {'pla': {'temperature': 205, 'first_layer_temperature': 210, 'bed_temperature': 60, 'first_layer_bed_temperature': 60},
             'petg': {'temperature': 235, 'first_layer_temperature': 240, 'bed_temperature': 80, 'first_layer_bed_temperature': 80}}
# PrusaSlicer's printer settings for the Neptune 2S (Marlin 2, 0.4 mm nozzle, 1.75 mm filament, Bowden). The start code is
# Elegoo's stock one: heat while homing, wait for both temperatures, E zeroed, a purge line up and back along X10 at
# Z0.28, E zeroed again, Z lifted. The waits are in it on purpose: without them PrusaSlicer puts M104 (no wait) before
# the start code and M109 after it, so the purge ran cold and Marlin refused to extrude it.
NEPTUNE_INI = '''bed_shape = 0x0,220x0,220x220,0x220
max_print_height = 250
nozzle_diameter = 0.4
gcode_flavor = marlin2
filament_diameter = 1.75
retract_length = 5
retract_speed = 40
first_layer_height = 0.2
perimeters = 2
top_solid_layers = 4
bottom_solid_layers = 3
skirts = 1
skirt_distance = 6
start_gcode = M140 S[first_layer_bed_temperature]\\nM104 S[first_layer_temperature]\\nG28\\nM190 S[first_layer_bed_temperature]\\nM109 S[first_layer_temperature]\\nG92 E0\\nG1 Z2 F3000\\nG1 X10.1 Y20 Z0.28 F5000\\nG1 X10.1 Y200 Z0.28 E15 F1500\\nG1 X10.4 Y200 Z0.28 F5000\\nG1 X10.4 Y20 Z0.28 E30 F1500\\nG92 E0\\nG1 Z2 F3000
end_gcode = M104 S0\\nM140 S0\\nM107\\nG91\\nG1 E-2 F2400\\nG1 Z10 F600\\nG90\\nG1 X0 Y200 F6000\\nM84
'''


# The printer this module drives (0.?: makers' printers). The defaults are the Neptune 2S above. A profile.json
# changes them for another Marlin printer: in /etc/device-modules/printer/ (the owner's, with sudo; kept through our
# updates) or beside main.py (a maker's own copy of the module). Hard limits a profile can't pass: CEILING.
#   {"name": "Creality Ender 3 V2", "bed": {"x": 220, "y": 220, "z": 250}, "nozzle_mm": 0.4,
#    "heat_caps": {"nozzle": 260, "bed": 100}, "park": {"x": 0, "y": 200, "lift": 10},
#    "slicer_ini": "...PrusaSlicer printer settings..."}        slicer_ini optional: the Neptune's, fitted to the bed
CEILING = {'bed': (50.0, 1000.0), 'nozzle_c': 300, 'bed_c': 120, 'nozzle_mm': (0.1, 1.2)}
PROFILE = {'name': 'Elegoo Neptune 2S', 'nozzle_mm': 0.4, 'ini': NEPTUNE_INI, 'from': None}


def fitted_ini(bed, nozzle_mm):
    """The Neptune's slicer settings, fitted to another bed and nozzle: bed shape, height, purge line and park inside it."""
    y = min(200.0, bed['y'] - 20)
    ini = NEPTUNE_INI.replace('Y200', f'Y{y:g}')
    ini = re.sub(r'^bed_shape = .*$', f'bed_shape = 0x0,{bed["x"]:g}x0,{bed["x"]:g}x{bed["y"]:g},0x{bed["y"]:g}', ini, flags=re.M)
    ini = re.sub(r'^max_print_height = .*$', f'max_print_height = {bed["z"]:g}', ini, flags=re.M)
    return re.sub(r'^nozzle_diameter = .*$', f'nozzle_diameter = {nozzle_mm:g}', ini, flags=re.M)


def load_profile(paths):
    """The first profile.json found in paths, checked and applied (BED, HEAT_CAPS, PARK, PROFILE, TOOLS). The path used,
    or None (the Neptune 2S). A bad profile raises PrinterError: better no printer than one with the wrong limits."""
    global TOOLS
    path = next((p for p in paths if p and os.path.isfile(p)), None)
    if not path:
        return None
    try:
        with open(path) as f:
            p = json.load(f)
    except (OSError, ValueError) as e:
        raise PrinterError('bad_profile', f'{path}: {e}')
    if not isinstance(p, dict):
        raise PrinterError('bad_profile', f'{path} is an object.')
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    name = p.get('name')
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 60:
        raise PrinterError('bad_profile', 'name is the printer\'s make and model, up to 60 characters.')
    bed = {**BED, **(p.get('bed') or {})}
    lo, hi = CEILING['bed']
    if set(bed) != {'x', 'y', 'z'} or not all(num(v) and lo <= v <= hi for v in bed.values()):
        raise PrinterError('bad_profile', f'bed is {{x, y, z}} in mm, {lo:g} to {hi:g}.')
    caps = {**HEAT_CAPS, **(p.get('heat_caps') or {})}
    if set(caps) != {'nozzle', 'bed'} or not (num(caps['nozzle']) and 0 < caps['nozzle'] <= CEILING['nozzle_c']) \
            or not (num(caps['bed']) and 0 <= caps['bed'] <= CEILING['bed_c']):
        raise PrinterError('bad_profile', f'heat_caps: nozzle up to {CEILING["nozzle_c"]} °C, bed up to {CEILING["bed_c"]} °C.')
    nozzle = p.get('nozzle_mm', 0.4)
    if not num(nozzle) or not CEILING['nozzle_mm'][0] <= nozzle <= CEILING['nozzle_mm'][1]:
        raise PrinterError('bad_profile', 'nozzle_mm is 0.1 to 1.2.')
    park = {'x': 0.0, 'y': min(200.0, bed['y'] - 20), 'lift': 10.0, **(p.get('park') or {})}
    if set(park) != {'x', 'y', 'lift'} or not all(num(v) for v in park.values()) or not 0 <= park['x'] <= bed['x'] \
            or not 0 <= park['y'] <= bed['y'] or not 0 <= park['lift'] <= 50:
        raise PrinterError('bad_profile', 'park is {x, y, lift} inside the bed, lift up to 50 mm.')
    ini = p.get('slicer_ini')
    if ini is not None and (not isinstance(ini, str) or len(ini) > 64 * 1024 or 'start_gcode' not in ini):
        raise PrinterError('bad_profile', 'slicer_ini is PrusaSlicer printer settings text with a start_gcode, up to 64 KB.')
    BED.update({k: float(v) for k, v in bed.items()})
    HEAT_CAPS.update({k: int(v) for k, v in caps.items()})
    PARK.update({k: float(v) for k, v in park.items()})
    PROFILE.update(name=name.strip(), nozzle_mm=float(nozzle), ini=(ini if ini.endswith('\n') else ini + '\n') if ini else fitted_ini(BED, nozzle), **{'from': path})
    TOOLS = tools()
    return path


# The firmware lines kept as printer_messages (anything else is an ok, a temperature report or an answer to a status
# command): echo:, Error:, warnings, //action, busy:, Resend, rs, "Unknown command".
MESSAGE_RE = re.compile(r'^(echo:|error|warning|//action|busy:|resend|rs\s*n?\d)|unknown command', re.I)
SD_CHATTER = re.compile(r'(echo:)?(SD printing byte|Not SD printing)', re.I)  # M27's answers: progress, not messages
MESSAGES, MSG_RATE, MSG_WINDOW = 20, 10, 10.0


def checksum(s):
    c = 0
    for ch in s.encode():
        c ^= ch
    return c


# ---- reading a line the way the printer does (0.14.1). Marlin skips spaces, takes "M104S300" and "M0104 S300" and
# "M104 S 300" all as M104 S300, and stops a number at the next letter. A check that reads a line any other way can
# be walked around, so one reader serves every check here, and what's sent is what it read, written out plainly.

LINE_RE = re.compile(r'^([GMT])(\d{1,5})((?:[A-Z][-+]?(?:\d+\.?\d*|\.\d+)?)*)$')
PARAM_RE = re.compile(r'([A-Z])([-+]?(?:\d+\.?\d*|\.\d+))?')
M117_RE = re.compile(r'^M0*117(?!\d)\s*(.*)$', re.I)


def parse(cmd):
    """(code, [(letter, text, number)]) for one command with no comment, or None when it isn't one. code is "G1",
    "M104", "T0": no leading zeros. A letter with no number has text '' and number None."""
    if not isinstance(cmd, str):
        return None
    m = M117_RE.match(cmd.strip())
    if m:
        return 'M117', [('', m.group(1).strip(), None)]
    m = LINE_RE.match(re.sub(r'\s+', '', cmd).upper())
    if not m:
        return None
    try:
        params = [(l, v.lstrip('+'), float(v) if v else None) for l, v in PARAM_RE.findall(m.group(3))]
    except ValueError:
        return None
    return f'{m.group(1)}{int(m.group(2))}', params


def code_of(cmd):
    p = parse(cmd)
    return p[0] if p else (cmd.split(None, 1)[0].upper() if cmd and cmd.split() else '')


def param(cmd, letter):
    p = parse(cmd)
    if not p or p[0] == 'M117':
        return None
    return next((n for l, _, n in p[1] if l == letter.upper() and n is not None), None)


def heat_ok(cmd):
    """None if a heat command is within the caps, else why not."""
    c = code_of(cmd)
    s = param(cmd, 'S')
    r = param(cmd, 'R')
    for want in (s, r):
        if want is None:
            continue
        if c in ('M104', 'M109') and want > HEAT_CAPS['nozzle']:
            return f'{c} asks for {want:g} °C; the nozzle cap is {HEAT_CAPS["nozzle"]} °C'
        if c in ('M140', 'M190') and want > HEAT_CAPS['bed']:
            return f'{c} asks for {want:g} °C; the bed cap is {HEAT_CAPS["bed"]} °C'
    return None


# What a print file may hold: these commands, with these letters. Anything else is refused by name, so a command
# nobody thought about never reaches the printer. Letters in FLAGS may come without a number (G28 X).
FILE_CODES = {
    'G0': 'XYZEF', 'G1': 'XYZEF', 'G2': 'XYZEFIJR', 'G3': 'XYZEFIJR',        # moves and arcs
    'G4': 'PS',                                                              # a pause of its own (capped below)
    'G10': '', 'G11': '',                                                    # firmware retract and back
    'G21': '', 'G90': '', 'G91': '', 'M82': '', 'M83': '',                   # millimetres; absolute and relative
    'G28': 'XYZO', 'G29': '',                                                # home; level the bed
    'G92': 'E',                                                              # zero the extruder (never the axes)
    'M17': 'XYZE', 'M18': 'XYZES', 'M84': 'XYZES',                           # motors on and off
    'M73': 'PRQS',                                                           # progress for the printer's own screen
    'M104': 'SRT', 'M109': 'SRT', 'M140': 'SR', 'M190': 'SR',                # heat (capped)
    'M105': '', 'M114': '', 'M400': '',                                      # ask, and wait for moves to end
    'M106': 'SP', 'M107': 'P',                                               # the part fan
    'M117': None,                                                            # a message on the printer's screen
    'M204': 'PRTS', 'M205': 'XYZEJSTB', 'M900': 'KT',                        # acceleration, jerk, linear advance: for this print, not saved
    'M220': 'S', 'M221': 'ST',                                               # speed and flow, %
    'M300': 'SP',                                                            # a beep
    'T0': '',                                                                # the one extruder
}
FLAGS = {'G28': 'XYZO', 'M17': 'XYZE', 'M18': 'XYZE', 'M84': 'XYZE'}
# Limits on a letter's number: (lowest, highest).
LIMITS_OF = {
    ('M106', 'S'): (0, 255), ('M106', 'P'): (0, 0), ('M107', 'P'): (0, 0), ('M104', 'T'): (0, 0), ('M109', 'T'): (0, 0),
    ('M220', 'S'): (10, 300), ('M221', 'S'): (10, 300), ('M221', 'T'): (0, 0), ('M900', 'K'): (0, 2), ('M900', 'T'): (0, 0),
    ('M204', 'P'): (1, 10000), ('M204', 'R'): (1, 10000), ('M204', 'T'): (1, 10000), ('M204', 'S'): (1, 10000),
    ('M300', 'S'): (0, 10000), ('M300', 'P'): (0, 5000), ('M73', 'P'): (0, 100), ('M73', 'Q'): (0, 100),
    ('G4', 'P'): (0, MAX_DWELL_S * 1000), ('G4', 'S'): (0, MAX_DWELL_S),
    ('M18', 'S'): (0, 86400), ('M84', 'S'): (0, 86400),
}
# Why the ones people ask about are refused.
WAITS = {'M0', 'M1', 'M25', 'M125', 'M226', 'M600', 'M601'}


def check_line(cmd, state):
    """One command of a print file, checked, as the Pi will send it ("G1 X10 Y20"). state = {'abs': True} follows G90
    and G91 across lines. Raises PrinterError (bad_file, too_hot, out_of_bounds) with what's wrong, without a line number.
    Returns (line, code, {letter: number})."""
    if len(cmd) > 96 or '*' in cmd:
        raise PrinterError('bad_file', 'It isn\'t a plain G-code command.')
    p = parse(cmd)
    if not p:
        if re.match(r'\s*N\s*\d', cmd, re.I):
            raise PrinterError('bad_file', 'It has a line number: the Pi numbers the lines itself.')
        raise PrinterError('bad_file', f'"{cmd[:40]}" isn\'t a plain G-code command.')
    code, params = p
    if code in REFUSED or code in ('M42', 'M43', 'M211', 'M301', 'M302', 'M304', 'M306', 'M149', 'M510', 'M511', 'M512', 'M800', 'M810'):
        raise PrinterError('bad_file', f'{code} changes the printer\'s settings or firmware; a print file can\'t.')
    if code in WAITS:
        raise PrinterError('bad_file', f'{code} waits for someone at the printer, with the heaters on; a print the Pi runs can\'t. Take it out (a filament change is a pause: printer.pause).')
    if code == 'G20':
        raise PrinterError('bad_file', 'G20 switches to inches; this printer\'s files are in millimetres.')
    if code not in FILE_CODES:
        raise PrinterError('bad_file', f'{code} isn\'t a command this printer\'s files may use. They may use: {", ".join(sorted(FILE_CODES, key=lambda c: (c[0], int(c[1:]))))}.')
    if code == 'M117':
        text = re.sub(r'[^\x20-\x7e]', ' ', params[0][1])[:60].strip()
        return (f'M117 {text}' if text else 'M117'), code, {}
    letters = FILE_CODES[code]
    seen = {}
    for l, text, n in params:
        if l not in letters:
            if code == 'G92':
                raise PrinterError('bad_file', f'G92 {l} moves the printer\'s origin, so nothing after it can be checked against the bed; only G92 E (the extruder) is allowed.')
            raise PrinterError('bad_file', f'{code} doesn\'t take {l} here (it takes {", ".join(letters) or "nothing"}).')
        if l in seen:
            raise PrinterError('bad_file', f'{code} gives {l} twice.')
        if n is None and l not in FLAGS.get(code, ''):
            raise PrinterError('bad_file', f'{code} {l} needs a number.')
        lim = LIMITS_OF.get((code, l))
        if lim and n is not None and not lim[0] <= n <= lim[1]:
            raise PrinterError('bad_file', f'{code} {l}{n:g} is outside {lim[0]:g} to {lim[1]:g}.')
        seen[l] = n
    line = ' '.join([code] + [l + text for l, text, _ in params])
    why = heat_ok(line)
    if why:
        raise PrinterError('too_hot', why)
    if code in ('M104', 'M109', 'M140', 'M190') and any(n is not None and n < 0 for n in seen.values()):
        raise PrinterError('bad_file', f'{code} asks for a temperature below zero.')
    if code == 'G90':
        state['abs'] = True
    elif code == 'G91':
        state['abs'] = False
    elif code in ('G0', 'G1', 'G2', 'G3') and state.get('abs', True):
        for ax in 'xyz':
            v = seen.get(ax.upper())
            if v is None:
                continue
            lo, hi = (-SLACK, BED[ax] + SLACK) if ax != 'z' else (-2.0, BED['z'])
            if not lo <= v <= hi:
                raise PrinterError('out_of_bounds', f'It moves {ax.upper()} to {v:g} mm, outside this printer ({BED["x"]:g} × {BED["y"]:g} × {BED["z"]:g} mm).')
    return line, code, seen


def prepare(src, dst):
    """Check a G-code file and write the lines the Pi will send (no comments, one command each, written out as the
    printer reads them) to dst. Refuses a file that's over the heat caps, leaves the build volume, changes the
    firmware, waits for a person, or uses a command that isn't in FILE_CODES. Returns what it learned."""
    meta = {'lines': 0, 'layers': [], 'est_s': None, 'filament_mm': None, 'max_nozzle': 0, 'max_bed': 0,
            'bounds': {'x': [None, None], 'y': [None, None], 'z': [None, None]}}
    state, n = {'abs': True}, 0
    try:
        with open(src, 'r', errors='replace') as f, open(dst + '.part', 'w') as out:
            for i, raw in enumerate(f, 1):
                comment = raw.split(';', 1)[1].strip() if ';' in raw else ''
                if comment:
                    if comment.startswith('LAYER_CHANGE') or re.match(r'LAYER:\d+', comment):
                        meta['layers'].append(n)
                    m = re.match(r'estimated printing time \(normal mode\) = (.+)', comment) or re.match(r'TIME:(\d+)', comment)
                    if m and meta['est_s'] is None:
                        v = m.group(1)
                        meta['est_s'] = int(v) if v.isdigit() else sum(int(x) * {'d': 86400, 'h': 3600, 'm': 60, 's': 1}[u] for x, u in re.findall(r'(\d+)([dhms])', v))
                    m = re.match(r'filament used \[mm\] = ([\d.]+)', comment) or re.match(r'Filament used: ([\d.]+)m', comment)
                    if m and meta['filament_mm'] is None:
                        meta['filament_mm'] = float(m.group(1)) * (1000 if 'Filament used:' in comment else 1)
                cmd = raw.split(';', 1)[0].strip()
                if not cmd:
                    continue
                was_abs = state['abs']
                try:
                    line, c, got = check_line(cmd, state)
                except PrinterError as e:
                    raise PrinterError(e.code, f'Line {i}: {e}')
                if c in ('M104', 'M109'):
                    meta['max_nozzle'] = max(meta['max_nozzle'], got.get('S') or 0, got.get('R') or 0)
                if c in ('M140', 'M190'):
                    meta['max_bed'] = max(meta['max_bed'], got.get('S') or 0, got.get('R') or 0)
                if c in ('G0', 'G1', 'G2', 'G3') and was_abs:
                    for ax in 'xyz':
                        v = got.get(ax.upper())
                        if v is None:
                            continue
                        b = meta['bounds'][ax]
                        b[0] = v if b[0] is None else min(b[0], v)
                        b[1] = v if b[1] is None else max(b[1], v)
                out.write(line + '\n')
                n += 1
    except PrinterError:
        try:
            os.remove(dst + '.part')
        except OSError:
            pass
        raise
    if not n:
        os.remove(dst + '.part')
        raise PrinterError('bad_file', 'The file has no G-code in it.')
    os.replace(dst + '.part', dst)
    meta['lines'] = n
    meta['layer_count'] = len(meta['layers'])
    return meta


def public_host(host):
    """True when every address the host resolves to is on the public internet (not this Pi, the LAN or link-local)."""
    import ipaddress, socket
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a.split('%')[0]).is_global for a in addrs)


class Files:
    """The printer's files on the Pi: G-code ready to print, and STL/3MF models to slice. Each has an id and a meta file."""

    KINDS = ('gcode', 'stl', '3mf')

    def __init__(self, root, fetch=None, resolve=public_host, clock=time.time):
        self.dir = root
        self.fetch = fetch or self._fetch
        self.resolve, self.clock = resolve, clock
        self.lock = threading.Lock()
        self.pending = {}  # id -> {'state', 'got', 'error'?} while downloading or slicing
        # sandbox(model, kind, ini, out, center) -> (exit code, last line): how a slice runs on a Pi (0.15). None: here.
        self.sandbox = None
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def _p(self, fid, ext):
        if not re.fullmatch(r'f[0-9a-f]{8,24}', str(fid)):
            raise PrinterError('bad_args', 'file is a file id from printer.files or printer.upload.')
        return os.path.join(self.dir, f'{fid}.{ext}')

    def expire(self):
        """A failed download or slice stays listed an hour, so its error can be read, then goes (review C24)."""
        now = time.time()
        for k, v in list(self.pending.items()):
            if v.get('state') == 'failed' and now - v.get('failed_at', now) > FAILED_KEPT:
                self.pending.pop(k, None)

    def get(self, fid):
        self.expire()
        try:
            with open(self._p(fid, 'json')) as f:
                return json.load(f)
        except OSError:
            if fid in self.pending:
                return {'id': fid, **{x: y for x, y in self.pending[fid].items() if x != 'failed_at'}}
            raise PrinterError('not_found', f'There\'s no file {fid} on this printer\'s Pi.')

    def list(self):
        self.expire()
        out = []
        for name in sorted(os.listdir(self.dir)):
            if name.endswith('.json'):
                try:
                    with open(os.path.join(self.dir, name)) as f:
                        m = json.load(f)
                    out.append({k: m.get(k) for k in ('id', 'name', 'kind', 'size', 'added_at', 'from', 'gcode') if m.get(k) is not None})
                except (OSError, ValueError):
                    pass
        out += [{'id': k, **{x: y for x, y in v.items() if x != 'failed_at'}} for k, v in self.pending.items()]
        return out

    def delete(self, fid):
        self.get(fid)
        for ext in ('json', 'gcode', 'stl', '3mf', 'run'):
            try:
                os.remove(self._p(fid, ext))
            except OSError:
                pass

    def new_id(self):
        return 'f' + os.urandom(6).hex()

    def save(self, fid, src, name, kind, origin):
        """Take a file in (moved from src): check G-code and keep its meta. Returns the meta."""
        meta = {'id': fid, 'name': name[:120], 'kind': kind, 'size': os.path.getsize(src),
                'added_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.clock())), 'from': origin}
        os.replace(src, self._p(fid, kind))
        if kind == 'gcode':
            try:
                meta['gcode'] = prepare(self._p(fid, 'gcode'), self._p(fid, 'run'))
            except PrinterError:
                os.remove(self._p(fid, 'gcode'))
                raise
            layers = meta['gcode'].pop('layers')
            meta['layers'] = layers  # kept for first_layer; not shown in lists
        with open(self._p(fid, 'json') + '.part', 'w') as f:
            json.dump(meta, f)
        os.replace(self._p(fid, 'json') + '.part', self._p(fid, 'json'))
        return {k: v for k, v in meta.items() if k != 'layers'}

    def _fetch(self, url, dst, cap):
        """Download url to dst, at most cap bytes. Raises PrinterError."""
        import urllib.request, urllib.error
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            with urllib.request.build_opener(NoRedirect).open(urllib.request.Request(url, headers={'User-Agent': 'device-module-printer/1'}), timeout=30) as r:
                size = int(r.headers.get('Content-Length') or 0)
                if size > cap:
                    raise PrinterError('too_big', f'The file is {size // 1048576} MB; the most is {cap // 1048576} MB.')
                got = 0
                with open(dst, 'wb') as f:
                    while True:
                        chunk = r.read(1 << 16)
                        if not chunk:
                            break
                        got += len(chunk)
                        if got > cap:
                            raise PrinterError('too_big', f'The file is over {cap // 1048576} MB.')
                        f.write(chunk)
                        yield got
        except urllib.error.HTTPError as e:
            raise PrinterError('download_failed', f'The download failed: HTTP {e.code}.')
        except PrinterError:
            raise
        except Exception as e:
            raise PrinterError('download_failed', f'The download failed: {type(e).__name__}.')

    def take(self, file, name=None, kind=None, wait=90):
        """A file an AI sent through Kyle (a "file" argument): the module SDK's File, already fetched and checked.
        Copied here at once (it's closed when the call returns), then checked like an upload."""
        import shutil
        name = (name if isinstance(name, str) and name.strip() else file.name or 'file')[:120]
        kind = (kind or os.path.splitext(name)[1].lstrip('.') or os.path.splitext(file.name or '')[1].lstrip('.')).lower()
        kind = {'gco': 'gcode', 'g': 'gcode'}.get(kind, kind)
        if kind not in self.KINDS:
            raise PrinterError('bad_args', 'kind is gcode, stl or 3mf (or the file\'s name ends in one).')
        if not isinstance(file.bytes, int) or file.bytes > MAX_FILE:
            raise PrinterError('too_big', 'The file is too big for this printer.')
        if shutil.disk_usage(self.dir).free < file.bytes + MIN_FREE:
            raise PrinterError('no_space', 'This Pi is short of disk space: delete old files (printer.files with delete).')
        fid = self.new_id()
        part = self._p(fid, 'part')
        with file.open() as src, open(part, 'wb') as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        self.pending[fid] = {'state': 'checking', 'name': name, 'kind': kind}
        done, result = threading.Event(), {}

        def run():
            try:
                result['meta'] = self.save(fid, part, name, kind, 'sent through Kyle')
            except PrinterError as e:
                result['error'] = e
            except Exception as e:
                result['error'] = PrinterError('failed', f'Taking the file in failed: {type(e).__name__}.')
            finally:
                try:
                    os.remove(part)
                except OSError:
                    pass
                if 'error' in result:
                    self.pending[fid] = {'state': 'failed', 'name': name, 'kind': kind, 'error': str(result['error']), 'failed_at': time.time()}
                else:
                    self.pending.pop(fid, None)
                done.set()
        threading.Thread(target=run, daemon=True).start()
        if not done.wait(wait):
            return {'id': fid, 'state': 'checking', 'name': name, 'kind': kind, 'note': 'Still checking: printer.files shows when it\'s ready.'}
        if 'error' in result:
            self.pending.pop(fid, None)
            raise result['error']
        return result['meta']

    def upload(self, url, name=None, kind=None, wait=90):
        import shutil, urllib.parse
        u = urllib.parse.urlsplit(url if isinstance(url, str) else '')
        if u.scheme != 'https' or not u.hostname or len(url) > 2000:
            raise PrinterError('bad_args', 'url is an https link to the file.')
        if not self.resolve(u.hostname):
            raise PrinterError('bad_args', 'url has to be on the public internet, not this network.')
        base = urllib.parse.unquote(os.path.basename(u.path)) or 'file'
        name = (name if isinstance(name, str) and name.strip() else base)[:120]
        kind = (kind or os.path.splitext(name)[1].lstrip('.') or os.path.splitext(base)[1].lstrip('.')).lower()
        kind = {'gco': 'gcode', 'g': 'gcode'}.get(kind, kind)
        if kind not in self.KINDS:
            raise PrinterError('bad_args', 'kind is gcode, stl or 3mf (or the url\'s name ends in one).')
        if shutil.disk_usage(self.dir).free < MAX_FILE + MIN_FREE:
            raise PrinterError('no_space', 'This Pi is short of disk space: delete old files (printer.files with delete).')
        fid = self.new_id()
        part = self._p(fid, 'part')
        self.pending[fid] = {'state': 'downloading', 'name': name, 'kind': kind, 'got': 0}
        done = threading.Event()
        result = {}

        def run():
            try:
                for got in self.fetch(url, part, MAX_FILE):
                    self.pending[fid]['got'] = got
                result['meta'] = self.save(fid, part, name, kind, u.hostname)
            except PrinterError as e:
                result['error'] = e
            except Exception as e:
                result['error'] = PrinterError('failed', f'Taking the file in failed: {type(e).__name__}.')
            finally:
                try:
                    os.remove(part)
                except OSError:
                    pass
                if 'error' in result:
                    self.pending[fid] = {'state': 'failed', 'name': name, 'kind': kind, 'error': str(result['error']), 'failed_at': time.time()}
                else:
                    self.pending.pop(fid, None)
                done.set()
        threading.Thread(target=run, daemon=True).start()
        if not done.wait(wait):
            return {'id': fid, **{x: y for x, y in self.pending[fid].items() if x != 'failed_at'}, 'note': 'Still downloading: printer.files shows when it\'s ready.'}
        if 'error' in result:
            self.pending.pop(fid, None)
            raise result['error']
        return result['meta']

    def slice(self, fid, layer_height=None, infill=None, supports=False, material=None, wait=90, run=None):
        """Slice an STL or 3MF with PrusaSlicer for this printer (its profile): a new G-code file. Returns its meta."""
        src = self.get(fid)
        if src.get('kind') not in ('stl', '3mf'):
            raise PrinterError('bad_args', 'Slice an STL or 3MF; a G-code file is ready to print.')
        if not os.access(SLICER, os.X_OK):
            raise PrinterError('unavailable', 'The slicer isn\'t installed on this Pi yet (it comes with the printer update). Upload G-code instead.')
        lh = 0.2 if layer_height is None else layer_height
        if not isinstance(lh, (int, float)) or not 0.08 <= lh <= 0.32:
            raise PrinterError('bad_args', 'layer_height is 0.08 to 0.32 mm.')
        fill = 20 if infill is None else infill
        if not isinstance(fill, (int, float)) or not 0 <= fill <= 100:
            raise PrinterError('bad_args', 'infill is 0 to 100 (%).')
        mat = (material or 'pla').lower()
        if mat not in MATERIALS:
            raise PrinterError('bad_args', f'material is {" or ".join(MATERIALS)}.')
        out = self.new_id()
        ini = self._p(out, 'ini')
        with open(ini, 'w') as f:
            f.write(PROFILE['ini'] + f'layer_height = {lh:g}\nfill_density = {fill:g}%\nsupport_material = {1 if supports else 0}\n'
                    + ''.join(f'{k} = {v}\n' for k, v in MATERIALS[mat].items()))
        gpart = self._p(out, 'gpart')
        cmd = ['nice', '-n', '10', SLICER, '--export-gcode', '--load', ini, '--center', f'{BED["x"] / 2:g},{BED["y"] / 2:g}', '-o', gpart, self._p(fid, src['kind'])]
        name = f'{os.path.splitext(src["name"])[0]} ({lh:g} mm, {fill:g}%, {mat.upper()}{", supports" if supports else ""}).gcode'
        self.pending[out] = {'state': 'slicing', 'name': name, 'kind': 'gcode', 'from_file': fid}
        done, result = threading.Event(), {}

        def work():
            import subprocess
            try:
                if self.sandbox and not run:
                    # On a Pi the slicer runs as a throwaway user with no network (the module's sandbox job "slice").
                    rc, tail = self.sandbox(self._p(fid, src['kind']), src['kind'], ini, gpart, f'{BED["x"] / 2:g},{BED["y"] / 2:g}')
                else:
                    r = (run or subprocess.run)(cmd, capture_output=True, text=True, timeout=900)
                    rc, tail = r.returncode, ((r.stderr or r.stdout or '').strip().splitlines()[-1:] or [''])[0]
                if rc != 0 or not os.path.exists(gpart) or not os.path.getsize(gpart):
                    raise PrinterError('slice_failed', f'The slicer couldn\'t slice it: {tail[:200]}')
                result['meta'] = self.save(out, gpart, name, 'gcode', f'sliced from {fid}')
            except PrinterError as e:
                result['error'] = e
            except Exception as e:
                result['error'] = PrinterError('slice_failed', f'Slicing failed: {type(e).__name__}.')
            finally:
                for p in (ini, gpart):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                if 'error' in result:
                    self.pending[out] = {'state': 'failed', 'name': name, 'kind': 'gcode', 'error': str(result['error']), 'failed_at': time.time()}
                else:
                    self.pending.pop(out, None)
                done.set()
        threading.Thread(target=work, daemon=True).start()
        if not done.wait(wait):
            return {'id': out, **self.pending[out], 'note': 'Still slicing: printer.files shows when it\'s ready.'}
        if 'error' in result:
            self.pending.pop(out, None)
            raise result['error']
        return result['meta']

    def run_lines(self, fid):
        meta = self.get(fid)
        if meta.get('kind') != 'gcode' or 'gcode' not in meta:
            raise PrinterError('bad_args', 'Print a G-code file (slice an STL or 3MF first).')
        return meta, self._p(fid, 'run')


# Kyle waits about 4 s for a device's answer: a longer upload or slice answers "downloading"/"slicing" and goes on.
TOOL_WAIT = 3


# The fixed sequences the control tools send (besides a file's own lines). Each line is checked against these patterns.
CONTROL = {'M104': r'S\d{1,3}', 'M140': r'S\d{1,3}', 'M106': r'S\d{1,3}', 'M107': r'', 'M84': r'', 'M400': r'', 'M114': r'',
           'G90': r'', 'G91': r'', 'M82': r'', 'M83': r'', 'G1': r'([XYZEF]-?[\d.]+ ?){1,5}', 'M105': r''}


def control(cmd):
    parts = cmd.strip().upper().split(None, 1)
    if not parts or parts[0] not in CONTROL or not re.fullmatch(CONTROL[parts[0]], parts[1].strip() if len(parts) > 1 else ''):
        raise PrinterError('not_allowed', f'{cmd} isn\'t one of the control commands.')
    why = heat_ok(cmd)
    if why:
        raise PrinterError('too_hot', why)
    return ' '.join(parts)


class Stall(Exception):
    pass


def tools():
    """The tools this module declares (Kyle's device tools v1)."""
    s = lambda d, **k: {'type': 'string', 'description': d, **k}
    n = lambda d, **k: {'type': 'number', 'description': d, **k}
    return [
        {'name': 'printer.status', 'about': 'The 3D printer on this screen\'s Pi. now: state (offline, idle, heating, printing, paused, cancelling, error), '
         'firmware, nozzle and bed temperatures and targets (°C), the print running (file, line of lines, pct), and printer_messages '
         '(firmware lines lately). job: the print (elapsed, pct, ETA once heated, ranges, events), or last_job. The Pi keeps what happened while nobody asked: give since '
         '(the cursor from your last answer, or an ISO time) for the samples (one a minute) and events after it.',
         'args': {'since': s('The cursor from an earlier printer.status answer, or an ISO time like 2026-12-17T16:00:00Z.', maxLength=40)}, 'ttl': 15},
        {'name': 'printer.files', 'about': 'The files on this printer\'s Pi: G-code ready to print (lines, estimated time, filament, '
         'max temperatures, bounds) and STL/3MF models to slice, with their ids. With delete: remove that file.',
         'args': {'delete': s('A file id to delete.', maxLength=30)}, 'ttl': 15},
        {'name': 'printer.upload', 'about': 'Put a file to print on the Pi: one you sent with send_file (file, up to 50 MB), or one '
         'the Pi downloads from an https link on the public internet (url, up to 200 MB). G-code (checked: heat caps, build '
         f'volume {BED["x"]:g} × {BED["y"]:g} × {BED["z"]:g} mm, no firmware changes) or an STL/3MF model to slice. Answers with the file (id, size, and '
         'for G-code its lines, estimated time and filament), or "downloading"/"checking" for a big one.',
         'args': {'file': {'type': 'file', 'description': 'The G-code, STL or 3MF, as a file id from send_file.'},
                  'url': s('Or a public https link to the file.', maxLength=2000), 'name': s('A name for it.', maxLength=120),
                  'kind': s('What it is, if the link\'s name doesn\'t say.', enum=['gcode', 'stl', '3mf'])}, 'ttl': 120},
        {'name': 'printer.slice', 'about': f'Slice an uploaded STL or 3MF on the Pi with PrusaSlicer, for this printer ({PROFILE["name"]}, '
         f'{PROFILE["nozzle_mm"]:g} mm nozzle). Answers with the new G-code file (id, estimated time, filament). Seconds for a small model; a bigger one answers "slicing" and printer.files shows it when ready.',
         'args': {'file': s('The model\'s file id.', required=True, maxLength=30), 'layer_height': n('mm, 0.08 to 0.32 (default 0.2).', min=0.08, max=0.32),
                  'infill': n('%, 0 to 100 (default 20).', min=0, max=100), 'supports': {'type': 'boolean', 'description': 'Add supports for overhangs.'},
                  'material': s('Sets the temperatures (default pla).', enum=list(MATERIALS))}, 'ttl': 120},
        {'name': 'printer.print', 'about': 'Start printing a G-code file. The printer heats and moves on its own from here until it '
         'finishes; check in with printer.status. Only when a person at the printer has said the bed is clear and filament is '
         'loaded: confirm_bed_clear must be true, and that has to come from them, not you. Refused while something is printing.',
         'args': {'file': s('The G-code file id.', required=True, maxLength=30),
                  'confirm_bed_clear': {'type': 'boolean', 'required': True, 'description': 'A person at the printer said the bed is clear and filament is loaded.'},
                  'note': s('Who asked for this print and why, kept with the job.', maxLength=200)}, 'ttl': 30},
        {'name': 'printer.pause', 'about': 'Pause the print this Pi is running: it finishes the current move, pulls the filament back, '
         'lifts the nozzle and parks the head. The nozzle stays hot.', 'ttl': 60},
        {'name': 'printer.resume', 'about': 'Resume a paused print where it stopped.', 'ttl': 60},
        {'name': 'printer.cancel', 'about': 'Cancel the print this Pi is running: answers "cancelling" at once, then heaters off, head '
         'lifted and parked, motors off (printer.status shows idle when done). It can\'t be resumed.', 'ttl': 15},
        {'name': 'printer.preheat', 'about': f'Heat the nozzle and bed, to load filament or get ready. Up to {HEAT_CAPS["nozzle"]} °C '
         f'and {HEAT_CAPS["bed"]} °C. Turned off by itself after {IDLE_HEAT_S // 60} minutes or less with no print (printer.settings). Not while printing.',
         'args': {'nozzle': n('°C (0 leaves it off).', min=0, max=HEAT_CAPS['nozzle']), 'bed': n('°C (0 leaves it off).', min=0, max=HEAT_CAPS['bed'])}, 'ttl': 15},
        {'name': 'printer.cooldown', 'about': 'Turn the heaters and the part fan off. Not while printing (cancel stops a print).', 'ttl': 15},
    ]


TOOLS = tools()


class Printer:
    """Module printer: status. One command in flight, waiting for its ok; temperatures from autoreport lines and replies."""

    def __init__(self, find=find_port, opener=open_serial, poll=10.0, autoreport=5, buffer=None, on_notice=None, files=None,
                 stall=STALL_S, idle_heat=IDLE_HEAT_S):
        self.find, self.opener, self.poll, self.autoreport = find, opener, poll, autoreport
        self.files, self.stall, self.idle_heat = files, stall, idle_heat
        self.host = None              # the print this Pi is streaming: {'file', 'name', 'line', 'lines', ...}
        self.host_outcome = None
        self.lineno, self.history = 0, {}
        self.cool_on_connect = False  # a print was lost mid-way: heaters off as soon as the printer is back
        # marker: a file that's there while this Pi runs a print (touched as it goes), so a helper that starts again
        # mid-print (an update, a crash, a power cut) knows to turn the heaters off and say the print failed, and
        # kyle-update knows to wait. None: no marker (the tests, the status-only run).
        # How long something has taken is counted on time.monotonic(): the Pi's clock jumps when it's set from the network.
        self.marker, self.marker_at = None, 0.0
        self.heat_since = None
        self.last_rx = 0.0
        # buffer: a device_buffer.Buffer (or anything with its methods) for the jobs; on_notice(job, outcome, summary)
        # when a print finishes or fails. Both optional: without them it's the status alone.
        self.buffer, self.on_notice = buffer, on_notice
        self.seen, self.done_line, self.milestone = None, False, 0
        self.fd, self.port, self.found = None, None, False
        self.state, self.error = 'offline', None
        self.firmware, self.caps = None, {}
        self.nozzle, self.bed = {'c': None, 'target': None}, {'c': None, 'target': None}
        self.sd = {'printing': False, 'byte': None, 'total': None, 'pct': None}
        self.updated_at, self.temps_at = None, 0.0
        self.sd_moved_at = 0.0
        self.lock = threading.Lock()          # one command in flight
        self.start_lock = threading.Lock()    # one print starting
        self.cv = threading.Condition()
        self.reply, self.done, self.busy_at = None, None, float('-inf')
        self.running, self.gen = False, 0
        self.connections = 0  # counts up each time it connects, so what depends on it (the tools declared) can redo it
        self.buf = b''
        self.messages = []            # the firmware's own words lately (echo:, Error:, //action, busy:, resends): the last MESSAGES
        self.msg_times = []           # when each recent one came in, for the rate limit
        self.msg_dropped = 0

    # -- the connection

    def start(self):
        if not self.running:
            self.running = True
            threading.Thread(target=self.keep, daemon=True).start()
        return self

    def stop(self):
        """Autoreport off (it lasts until the board's power cycles) and the port closed."""
        self.running = False
        if self.fd is not None:
            try:
                self.send('M155 S0', timeout=3)
            except Exception:
                pass
        self.close()

    def keep(self):
        while self.running:
            port = self.find()
            if not port:
                self.set_offline(None)
                self.tick()
                time.sleep(5)
                continue
            try:
                self.connect(port)
                self.watch()
            except Exception as e:
                if self.running:
                    log('printer:', type(e).__name__, str(e)[:120])
            self.close()
            if self.running:
                self.set_offline(port)
                self.tick()
                time.sleep(5 if self.firmware else 30)  # a port that never answered M115 may not be a printer: look less often

    def connect(self, port):
        self.fd, self.port, self.buf = self.opener(port), port, b''
        self.gen += 1
        threading.Thread(target=self.read, args=(self.gen,), daemon=True).start()
        time.sleep(0.5)
        info = None
        for _ in range(3):
            lines = self.send('M115', timeout=5)
            if lines is not None and any(self.firmware_of(l) or l.startswith('Cap:') for l in lines):
                info = lines
                break
        if not info:
            self.found = False
            raise ConnectionError(f'{port} answered no M115; not a printer')
        self.firmware = next((f for f in map(self.firmware_of, info) if f), None)
        self.caps = {m.group(1): m.group(2) == '1' for l in info for m in [re.match(r'\s*Cap:([A-Z0-9_]+):([01])', l)] if m}
        was = self.found
        self.found, self.error = True, None
        if self.state in ('offline', 'error'):
            self.state = 'idle'
        self.connections += 1
        if not was:
            log('printer: found', self.firmware or 'a printer', 'on', port)
            # A mark that a real printer answered M115 here: the next update installs the slicer only then (review C26).
            if FOUND_MARK:
                try:
                    with open(FOUND_MARK, 'w') as f:
                        f.write((self.firmware or 'printer')[:80] + '\n')
                except OSError:
                    pass
        # A print's marker with no print running here: the helper stopped mid-print and this is its next start.
        lost = self._marker_read() if not self.host else None
        if self.cool_on_connect or lost is not None:
            # A print this Pi ran was lost (unplugged, stalled, the helper restarted): the heaters can't stay on with
            # nobody feeding them.
            got = [self._transact(control(c), 5) for c in ('M104 S0', 'M140 S0', 'M107')]
            self.cool_on_connect = any(g is None for g in got)  # not taken: again at the next connect
            if not self.cool_on_connect:
                self._marker_clear()
                log('printer: heaters off after the lost print')
        if lost is not None:
            self._close_lost(lost)
        if self.autoreport and self.caps.get('AUTOREPORT_TEMP', True):
            self.send(f'M155 S{self.autoreport}')
        self.send('M105')
        self.send('M27')

    # -- the marker: a print this Pi is running, on disk

    def _marker_write(self, data):
        if not self.marker:
            return
        try:
            with open(self.marker + '.part', 'w') as f:
                json.dump(data, f)
            os.replace(self.marker + '.part', self.marker)
            self.marker_at = time.monotonic()
        except OSError as e:
            log('printer: no print marker:', e)

    def _marker_touch(self):
        """While the print runs: kyle-update reads the marker's age, so one left behind doesn't hold updates for good."""
        if self.marker and self.host and time.monotonic() - self.marker_at > 30:
            self.marker_at = time.monotonic()
            try:
                os.utime(self.marker)
            except OSError:
                pass

    def _marker_read(self):
        if not self.marker:
            return None
        try:
            with open(self.marker) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {}

    def _marker_clear(self):
        if self.marker:
            try:
                os.remove(self.marker)
            except OSError:
                pass

    def _close_lost(self, lost):
        """The print the marker names stopped with the helper: its job closes as failed, which leaves the owner a notice."""
        log('printer: the print', lost.get('name') or '', 'was cut off when the helper stopped; closed as failed')
        b = self.buffer
        try:
            j = b.current() if b else None
            if j and (j.get('meta') or {}).get('source') == 'pi':
                b.event('failed', {'why': 'The Pi stopped running the print part-way (its helper restarted, or the Pi lost power). '
                                          'The heaters were turned off when it came back; the part is still on the bed.'})
                self.end(b, 'failed')
                self.seen = self.state
        except Exception as e:
            log('printer: closing the lost print:', type(e).__name__, str(e)[:120])

    @staticmethod
    def firmware_of(line):
        """The firmware an M115 line names: Marlin's "FIRMWARE_NAME:Marlin 2.1 SOURCE_CODE_URL:...", or Elegoo's "Firmware: Robin_nano_v2.1.6.b"."""
        m = re.search(r'FIRMWARE_NAME:(.*?)(?=\s+[A-Z_]{4,}:|$)', line) or re.match(r'Firmware:\s*(.+)', line)
        return m.group(1).strip() if m else None

    def watch(self):
        g = self.gen
        last_poll = time.monotonic()
        misses, started = 0, time.monotonic()
        while self.running and self.gen == g and self.fd is not None:
            time.sleep(0.5)
            self.tick()
            if not self.port or not os.path.exists(self.port):
                raise ConnectionError('unplugged')
            if self.host:
                continue  # the print's own lines are going out: no polling (temperatures come by autoreport)
            self.idle_heat_check()
            if time.monotonic() - last_poll >= self.poll:
                last_poll = time.monotonic()
                # One missed answer isn't a lost link (a Pi 4 dropped 7 times in 2 days, mostly seconds
                # after connecting). Three in a row, or nothing at all heard for 30 s, is.
                if self.send('M27') is None and self.fd is not None and not self.busy():
                    misses += 1
                    if misses >= 3 or time.monotonic() - max(self.last_rx, started) > 30:
                        raise ConnectionError(f'no answer to M27 ({misses} in a row)')
                    log('printer: no answer to M27; asking again')
                else:
                    misses = 0
                if time.monotonic() - self.temps_at > max(15, 3 * (self.autoreport or 5)):
                    self.send('M105')  # autoreport went quiet (a reset turns it off): ask, and turn it on again
                    if self.autoreport:
                        self.send(f'M155 S{self.autoreport}')

    def close(self):
        self.gen += 1
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        with self.cv:
            self.cv.notify_all()

    def set_offline(self, port):
        if self.state != 'offline' or self.found:
            log('printer: offline' + (f' ({port})' if port else ''))
        self.state, self.found, self.port = 'offline', False, port
        self.nozzle, self.bed = {'c': None, 'target': None}, {'c': None, 'target': None}
        self.sd = {'printing': False, 'byte': None, 'total': None, 'pct': None}
        self.updated_at = time.time()

    def busy(self):
        return time.monotonic() - self.busy_at < 5

    # -- lines in and out

    def read(self, g):
        while self.gen == g and self.fd is not None:
            fd = self.fd
            try:
                r, _, _ = select.select([fd], [], [], 0.5)
                if not r:
                    continue
                chunk = os.read(fd, 4096)
            except (OSError, ValueError, TypeError):
                break
            if not chunk:
                break  # the other end went away (a pty's master closed, a USB unplug)
            self.buf += chunk
            self.last_rx = time.monotonic()
            while b'\n' in self.buf:
                raw, self.buf = self.buf.split(b'\n', 1)
                self.line(raw.decode('ascii', 'replace').strip())
        if self.gen == g:
            self.close()

    def line(self, l):
        if not l:
            return
        self.message(l)
        if TEMP_RE.search(l):
            self.temps(l)
        m = re.match(r'(?:echo:)?SD printing byte (\d+)/(\d+)', l)
        if m:
            self.progress(int(m.group(1)), int(m.group(2)))
        elif re.match(r'(?:echo:)?Not SD printing', l):
            self.progress(None, None)
        if 'done printing file' in l.lower():
            self.done_line = True
        if l.startswith('echo:busy') or l.startswith('busy:'):
            self.busy_at = time.monotonic()
        low = l.lower()
        if low.startswith('error:'):
            self.error = l[6:].strip()[:200]
            if 'halted' in low or 'kill' in low or 'thermal runaway' in low or 'mintemp' in low or 'maxtemp' in low:
                self.state = 'error'
                log('printer: error:', self.error)
        if '//action:paused' in low or '//action:pause' in low:
            self.state = 'paused'
        elif '//action:resumed' in low and self.state == 'paused':
            self.state = 'printing'
        with self.cv:
            if self.reply is not None:
                if l.startswith('ok'):
                    self.reply.append(l)
                    done, self.reply = self.reply, None
                    self.done = done
                    self.cv.notify_all()
                else:
                    self.reply.append(l)

    def message(self, l):
        """Keep what the firmware says that isn't an ok or a temperature report, so a failed print shows why ("Unknown
        command", a resend, a halt). A repeat of the last one counts up; past MSG_RATE in MSG_WINDOW s, the rest are counted."""
        if not MESSAGE_RE.search(l) or SD_CHATTER.match(l):
            return
        text = l[:200]
        now = time.time()
        last = self.messages[-1] if self.messages else None
        if last and last['text'] == text:
            last['n'] = last.get('n', 1) + 1
            last['last_at'] = iso_time(now)
            return
        self.msg_times = [t for t in self.msg_times if now - t < MSG_WINDOW]
        if len(self.msg_times) >= MSG_RATE:
            self.msg_dropped += 1
            return
        self.msg_times.append(now)
        if self.msg_dropped:
            self.messages.append({'at': iso_time(now), 'text': f'({self.msg_dropped} more lines not kept: too many at once)'})
            self.msg_dropped = 0
        self.messages.append({'at': iso_time(now), 'text': text})
        del self.messages[:-MESSAGES]
        log('printer said:', text)

    def temps(self, l):
        for kind, idx, c, target in TEMP_RE.findall(l):
            if kind == 'T' and idx not in ('', '0'):
                continue  # extra hotends: the first one is "nozzle"
            d = self.nozzle if kind == 'T' else self.bed
            d['c'], d['target'] = round(float(c), 1), round(float(target), 1)
        self.temps_at, self.updated_at = time.monotonic(), time.time()

    def progress(self, byte, total):
        if self.host:
            return  # the Pi's own print: progress is its lines, not the SD card's
        if byte is None or not total:
            self.sd = {'printing': False, 'byte': None, 'total': None, 'pct': None}
            if self.state in ('printing', 'paused'):
                self.state = 'idle'
        else:
            moved = byte != self.sd.get('byte')
            self.sd = {'printing': True, 'byte': byte, 'total': total, 'pct': round(byte * 100 / total, 1)}
            if moved or self.state not in ('printing', 'paused'):
                self.sd_moved_at = time.monotonic()
            if self.state != 'error':
                # Marlin goes on saying "SD printing byte" while paused: a print whose byte hasn't moved in 30 s is paused.
                # Not while it's heating (an M109/M190 wait holds the byte too).
                heating = any(d['target'] and d['c'] is not None and d['c'] < d['target'] - 3 for d in (self.nozzle, self.bed))
                self.state = 'paused' if time.monotonic() - self.sd_moved_at > 30 and not heating else 'printing'
        self.updated_at = time.time()

    def send(self, line, timeout=5):
        """Send one allowed command and wait for its ok: the lines it answered with (the ok last), or None."""
        return self._transact(command(line), timeout)

    def _transact(self, cmd, timeout=5, stall=None):
        """One line out (already checked by its caller), and its ok. With stall: wait as long as the printer keeps
        talking (an M109 wait sends temperatures every second), and give up after stall s of silence."""
        with self.lock:
            fd = self.fd
            if fd is None:
                raise PrinterError('unavailable', 'The printer isn\'t connected.')
            with self.cv:
                self.reply, self.done = [], None
            try:
                os.write(fd, (cmd + '\n').encode())
            except OSError as e:
                raise ConnectionError(f'writing failed: {e}')
            end = time.monotonic() + timeout
            sent_at = time.monotonic()
            with self.cv:
                while self.done is None and self.fd is not None:
                    if stall:
                        left = max(sent_at, self.last_rx) + stall - time.monotonic()
                    else:
                        left = max(end, self.busy_at + timeout) - time.monotonic()
                    if left <= 0:
                        break
                    self.cv.wait(min(left, 0.5))
                done, self.reply, self.done = self.done, None, None
            return done

    # -- the job buffer: what happened while nobody was asking

    def tick(self):
        """Note what changed since the last look: a print starting, pausing, ending; a sample when it's time."""
        self._marker_touch()
        b = self.buffer
        if not b:
            return
        try:
            self._tick(b)
        except Exception as e:
            log('printer: buffer:', type(e).__name__, str(e)[:120])

    def _tick(self, b):
        if self.host:
            # The Pi's own print writes its own events (_stream); here only the samples and the milestones.
            pct = self.host_pct()
            if b.current() and self.state == 'printing' and pct is not None:
                while self.milestone + 25 <= min(75, pct):
                    self.milestone += 25
                    b.event('progress', {'pct': self.milestone})
            if b.current():
                b.sample(self.reading())
            return
        now, was = self.state, self.seen
        self.seen = now
        job = b.current()
        if now in ('printing', 'paused') and not job:
            b.open_job('print', meta={'total': self.sd.get('total'), 'firmware': self.firmware})
            b.event('started', {'pct': self.sd.get('pct')})
            self.done_line, self.milestone = False, int((self.sd.get('pct') or 0) // 25) * 25
            job = b.current()
        elif job and now != was:
            if was == 'offline' and now in ('printing', 'paused'):
                b.event('online')
            elif now == 'paused':
                b.event('paused', {'pct': self.sd.get('pct')})
            elif now == 'printing' and was == 'paused':
                b.event('resumed')
            elif now == 'offline':
                b.event('offline')  # the printer may go on printing from its SD card: the job stays open
            elif now == 'error':
                b.event('error', {'error': self.error})
                self.end(b, 'failed')
                return
            elif now == 'idle':
                last = self.last_pct(b)
                if self.done_line or (last is not None and last >= 99.5):
                    b.event('finished')
                    self.end(b, 'finished')
                elif was == 'offline' or was is None:
                    b.event('ended', {'note': 'It ended while the Pi couldn\'t see the printer.'})
                    self.end(b, 'unknown')
                else:
                    b.event('stopped', {'pct': last})
                    self.end(b, 'stopped')
                return
        if job:
            pct = self.sd.get('pct')
            if now == 'printing' and pct is not None:
                while self.milestone + 25 <= min(75, pct):
                    self.milestone += 25
                    b.event('progress', {'pct': self.milestone})
            if now != 'offline':
                b.sample(self.reading())
        elif now != 'offline':
            b.sample(self.reading())

    def last_pct(self, b):
        j = b.current()
        rows = j['rows'] if j else []
        return next((r['d']['pct'] for r in reversed(rows) if r['k'] == 's' and r['d'].get('pct') is not None),
                    self.sd.get('pct'))

    def end(self, b, outcome):  # noqa: the job's last sample, closed, and a notice when it matters
        jid = b.current()['id']
        b.sample(self.reading(), force=True)
        b.close_job(outcome)
        log('printer: print', outcome)
        if outcome in ('finished', 'failed', 'stopped') and self.on_notice:
            try:
                self.on_notice(jid, outcome, b.summary(b.jobs.get(jid)))
            except Exception as e:
                log('printer: notice:', e)

    def reading(self):
        pct = self.host_pct() if self.host else self.sd.get('pct')
        return {'state': self.state, 'nozzle': dict(self.nozzle), 'bed': dict(self.bed), 'pct': pct,
                **({'line': self.host['line']} if self.host else {'sd_byte': self.sd.get('byte')})}

    # -- printing from the Pi (step 2): line numbers, checksums, one line in flight, resends

    def _numbered(self, cmd):
        """Send one line of the print as N<n> cmd*<checksum> and wait for its ok, resending what the printer asks for."""
        self.lineno += 1
        n = self.lineno
        self.history[n] = cmd
        self.history.pop(n - 200, None)
        want, tries = n, 0
        while True:
            body = f'N{want} {self.history[want]}'
            lines = self._transact(f'{body}*{checksum(body)}', stall=self.stall)
            if lines is None:
                raise Stall('the printer stopped answering' if self.fd is not None else 'the printer was lost')
            rs = next((int(m.group(1)) for l in lines for m in [re.match(r'(?:Resend:|rs)\s*N?(\d+)', l, re.I)] if m), None)
            if rs is None:
                if want == n:
                    if self.error and ('line number' in self.error.lower() or 'checksum' in self.error.lower()):
                        self.error = None  # a resend the printer asked for, done: not an error any more
                    return lines
                want += 1
                continue
            tries += 1
            if tries > 10 or rs not in self.history:
                raise Stall(f'the printer asked for line {rs} again {tries} times')
            want = rs

    def print_file(self, fid, confirm=False, note=None):
        if not self.files:
            raise PrinterError('unavailable', 'This Pi has no place for print files.')
        if confirm is not True:
            raise PrinterError('confirm', 'A person at the printer has to say the bed is clear and filament is loaded: ask them, '
                               'then call again with confirm_bed_clear true.')
        with self.start_lock:  # two asks at once: one print
            return self._print_file(fid, note)

    def _print_file(self, fid, note):
        if self.host or self.state in ('printing', 'paused'):
            raise PrinterError('busy', 'The printer is printing. Cancel that print first (or wait for it).')
        if self.fd is None or not self.found or self.state != 'idle':
            raise PrinterError('unavailable', f'The printer isn\'t ready: it\'s {self.state}.')
        if self.nozzle['c'] is None or self.bed['c'] is None:
            raise PrinterError('unavailable', 'The Pi doesn\'t know the printer\'s temperatures yet; try again in a few seconds.')
        meta, run_path = self.files.run_lines(fid)
        note = note[:200] if isinstance(note, str) and note.strip() else None
        self.host = {'file': fid, 'name': meta['name'], 'line': 0, 'lines': meta['gcode']['lines'], 'layers': meta.get('layers') or [],
                     'est_s': meta['gcode'].get('est_s'), 'pause': False, 'resume': False, 'cancel': False, 'note': note,
                     'started': time.monotonic(), 'mode': {'abs': True, 'e_abs': True, 'f': None, 'e': 0.0},
                     'clock': None, 'waits': 0}
        self.host_outcome = None
        self.state, self.error = 'printing', None
        self._marker_write({'file': fid, 'name': meta['name'], 'started': iso_time(time.time())})
        b = self.buffer
        if b:
            b.open_job('print', by=note, meta={'file': fid, 'name': meta['name'], 'lines': meta['gcode']['lines'],
                                               'est_s': meta['gcode'].get('est_s'), 'source': 'pi'})
            b.event('started', {'file': meta['name']})
            self.milestone, self.seen = 0, 'printing'
        threading.Thread(target=self._stream, args=(run_path,), daemon=True).start()
        log('printer: printing', meta['name'])
        return {'printing': meta['name'], 'lines': meta['gcode']['lines'], 'est_s': meta['gcode'].get('est_s')}

    def _stream(self, path):
        h = self.host
        b = self.buffer
        outcome, why = 'finished', None
        try:
            self._transact('M110 N0', 10)  # line numbers from here
            self.lineno, self.history = 0, {}
            first_layer = h['layers'][1] if len(h['layers']) > 1 else None
            checked = {'abs': True}
            with open(path) as f:
                for cmd in f:
                    cmd = cmd.strip()
                    if h['cancel']:
                        outcome = 'cancelled'
                        break
                    if h['pause']:
                        self._pause(h)
                        if h['cancel']:
                            outcome = 'cancelled'
                            break
                    # Checked when the file came in; checked again on the way out, by today's rules (a file kept
                    # from before them included), and sent as the check read it.
                    cmd = check_line(cmd, checked)[0]
                    extrudes = self._extrudes(h['mode'], cmd)
                    self._numbered(cmd)
                    self._track(h['mode'], cmd)
                    h['line'] += 1
                    if code_of(cmd) in ('M109', 'M190'):
                        h['waits'] += 1  # its ok came back: that heater reached its target
                    if h['clock'] is None and ((extrudes and self._heated(h)) or (first_layer is not None and h['line'] >= first_layer)):
                        self._start_clock(h)
                    if b and first_layer is not None and h['line'] == first_layer:
                        b.event('first_layer', {'done_s': int(time.monotonic() - h['started'])})
            if outcome == 'finished':
                self._transact(control('M400'), stall=self.stall)
        except (Stall, PrinterError, ConnectionError, OSError) as e:
            outcome, why = 'failed', str(e)
        if outcome == 'failed':
            self.cool_on_connect = True
            try:
                if self.fd is not None:
                    got = [self._transact(control(c), 2) for c in ('M104 S0', 'M140 S0', 'M107')]
                    self.cool_on_connect = any(g is None for g in got)  # not taken: again when it's back
            except Exception:
                pass
            log('printer: print failed:', why)
        elif outcome == 'cancelled':
            try:
                self._park(h, cool=True)
            except Exception as e:
                log('printer: cancel sequence:', e)
        self.state = 'error' if self.state == 'error' else ('idle' if self.fd is not None else 'offline')
        self.seen = self.state
        if b and b.current():
            if outcome == 'failed':
                b.event('failed', {'why': why or self.error})
            else:
                b.event(outcome)
            self.end(b, outcome)
        self.host_outcome = outcome
        if not self.cool_on_connect:
            self._marker_clear()  # kept while the heaters may still be on: the next connect turns them off
        self.host = None  # last: until here, the buffer's ticks leave the job to this

    def _heated(self, h):
        """The heat-up is over: an M109/M190 wait in the file has come back, or (a file with no waits) the heaters are
        within 5 °C of their targets."""
        if h['waits']:
            return True
        return all(not d['target'] or (d['c'] is not None and d['c'] >= d['target'] - 5) for d in (self.nozzle, self.bed))

    @staticmethod
    def _extrudes(mode, cmd):
        """A G1 that pushes filament out (E forward, absolute or relative). Keeps the absolute E as it goes."""
        c = code_of(cmd)
        if c == 'G92':
            e = param(cmd, 'E')
            if e is not None:
                mode['e'] = e
            return False
        if c == 'M82':
            mode['e_abs'] = True
        elif c == 'M83':
            mode['e_abs'] = False
        if c not in ('G0', 'G1'):
            return False
        e = param(cmd, 'E')
        if e is None:
            return False
        out = e > mode['e'] if mode['e_abs'] else e > 0
        if mode['e_abs']:
            mode['e'] = e
        return out

    def _start_clock(self, h):
        """The print proper starts: the ETA counts from here, not from the heat-up."""
        h['clock'] = {'t': time.monotonic(), 'line': h['line']}
        heat_s = int(h['clock']['t'] - h['started'])
        if self.buffer and self.buffer.current():
            self.buffer.event('heated', {'heat_s': heat_s, 'line': h['line']})
        log('printer: heated after', heat_s, 's; the ETA counts from here')

    def eta(self, h=None):
        """(eta_s, phase) for the Pi's own print: None while it heats, then from the rate since the heat-up ended."""
        h = h or self.host
        if not h:
            return None, None
        if h['cancel']:
            return None, 'cancelling'
        c = h['clock']
        if not c:
            return None, 'heating'
        done, left, dt = h['line'] - c['line'], h['lines'] - h['line'], time.monotonic() - c['t']
        if done <= 0 or dt < 5:
            # Too soon to measure: the slicer's estimate for what's left, if it gave one.
            return (int(h['est_s'] * left / max(1, h['lines'] - c['line'])) if h.get('est_s') else None), 'printing'
        return int(left * dt / done), 'printing'

    @staticmethod
    def _track(mode, cmd):
        c = code_of(cmd)
        if c == 'G90':
            mode['abs'] = True
        elif c == 'G91':
            mode['abs'] = False
        elif c == 'M82':
            mode['e_abs'] = True
        elif c == 'M83':
            mode['e_abs'] = False
        elif c in ('G0', 'G1'):
            f = param(cmd, 'F')
            if f:
                mode['f'] = f

    def _ctl(self, cmd):
        """A control line while the Pi prints (numbered) or not (plain)."""
        c = control(cmd)
        return self._numbered(c) if self.host else self._transact(c, stall=self.stall)

    def _position(self):
        self._ctl('M400')
        lines = self._ctl('M114') or []
        for l in lines:
            m = re.search(r'X:(-?[\d.]+)\s*Y:(-?[\d.]+)\s*Z:(-?[\d.]+)\s*E:(-?[\d.]+)', l)
            if m:
                return dict(zip('xyze', map(float, m.groups())))
        return None

    def _park(self, h, cool=False):
        """Lift and park the head. cool: heaters and fan off, motors off (cancel)."""
        pos = self._position() or {'z': 0.0}
        if cool:
            for c in ('M104 S0', 'M140 S0', 'M107'):
                self._ctl(c)
        lift = min(PARK['lift'], max(0.0, BED['z'] - pos['z'] - 1))
        self._ctl('G91')
        if not cool:
            self._ctl('G1 E-5 F2400')
        self._ctl(f'G1 Z{lift:g} F600')
        self._ctl('G90')
        self._ctl(f'G1 X{PARK["x"]:g} Y{PARK["y"]:g} F6000')
        if cool:
            self._ctl('M84')
        return pos

    def _pause(self, h):
        b = self.buffer
        pos = self._park(h)
        self.state = 'paused'
        self.seen = 'paused'
        if b:
            b.event('paused', {'line': h['line'], 'pct': self.host_pct()})
        log('printer: paused at line', h['line'])
        h['pause'] = False
        while not (h['resume'] or h['cancel']):
            if self.fd is None:
                raise Stall('the printer was lost while paused')
            time.sleep(0.2)
        if h['cancel']:
            return
        h['resume'] = False
        self._ctl('G90')
        self._ctl(f'G1 X{pos["x"]:g} Y{pos["y"]:g} F6000')
        self._ctl(f'G1 Z{pos["z"]:g} F600')
        self._ctl('G91')
        self._ctl('G1 E5 F2400')
        self._ctl('G90' if h['mode']['abs'] else 'G91')
        self._ctl('M82' if h['mode']['e_abs'] else 'M83')
        if h['mode']['f']:
            self._ctl(f'G1 F{h["mode"]["f"]:g}')
        self.state = self.seen = 'printing'
        if b:
            b.event('resumed')
        log('printer: resumed')

    def host_pct(self):
        h = self.host
        return round(h['line'] * 100 / h['lines'], 1) if h and h['lines'] else None

    def pause(self):
        h = self.host
        if not h:
            raise PrinterError('not_printing', 'This Pi isn\'t running a print. One started from the printer\'s SD card is paused on the printer.')
        if self.state == 'paused':
            return {'state': 'paused'}
        h['pause'] = True
        return self._wait_for(lambda: self.state == 'paused' or not self.host, 50, 'pausing')

    def resume(self):
        h = self.host
        if not h or self.state != 'paused':
            raise PrinterError('not_paused', 'There\'s no paused print to resume.')
        h['resume'] = True
        return self._wait_for(lambda: self.state == 'printing' or not self.host, 50, 'resuming')

    def cancel(self):
        h = self.host
        if not h:
            raise PrinterError('not_printing', 'This Pi isn\'t running a print. One started from the printer\'s SD card is stopped on the printer.')
        h['cancel'] = True
        # A heat-up wait (M109, M190) holds every line after it (review C25). Firmware with the emergency parser takes M108
        # at once and ends the wait; without it, the cancel lands when the heating is done, and the answer says so.
        heating = time.monotonic() - self.busy_at < 5 or any(t.get('target') and (t.get('c') or 0) < t['target'] - 3 for t in (self.nozzle, self.bed))
        ended_wait = False
        if self.caps.get('EMERGENCY_PARSER') and self.fd is not None:
            try:
                os.write(self.fd, b'M108\n')
                ended_wait = True
            except OSError:
                pass
        # Answer at once: the park and heaters-off take a while (the move in flight, then the head lifted and parked),
        # longer than a device_action ack waits. printer.status shows cancelling, then idle with the cancelled event.
        log('printer: cancelling' + (' (M108 sent)' if ended_wait else ''))
        note = 'The Pi stops the print, turns the heaters off and parks the head: printer.status shows idle when it\'s done.'
        if heating and not ended_wait:
            note += ' It\'s heating up now, and this printer can\'t cut a heat-up short: the stop comes once it reaches temperature.'
        return {'state': 'cancelling', 'note': note}

    def _wait_for(self, done, secs, doing):
        end = time.monotonic() + secs
        while time.monotonic() < end and not done():
            time.sleep(0.1)
        return {'state': self.state, **({} if done() else {'note': f'Still {doing}: the printer finishes the move it\'s on first.'})}

    def preheat(self, nozzle=None, bed=None):
        if self.host or self.state in ('printing', 'paused'):
            raise PrinterError('busy', 'Not while printing.')
        if self.fd is None or not self.found:
            raise PrinterError('unavailable', 'The printer isn\'t connected.')
        for name, v in (('nozzle', nozzle), ('bed', bed)):
            if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= HEAT_CAPS[name]):
                raise PrinterError('bad_args', f'{name} is 0 to {HEAT_CAPS[name]} °C.')
        if not nozzle and not bed:
            raise PrinterError('bad_args', 'Give nozzle, bed or both (°C).')
        if nozzle:
            self._ctl(f'M104 S{int(nozzle)}')
        if bed:
            self._ctl(f'M140 S{int(bed)}')
        self.heat_since = time.monotonic()
        if self.buffer:
            self.buffer.event('preheat', {'nozzle': nozzle, 'bed': bed})
        return {'nozzle_target': nozzle or self.nozzle['target'], 'bed_target': bed or self.bed['target'],
                'off_after_s': self.idle_heat}

    def cooldown(self):
        if self.host or self.state in ('printing', 'paused'):
            raise PrinterError('busy', 'Not while printing: printer.cancel stops a print.')
        if self.fd is None or not self.found:
            raise PrinterError('unavailable', 'The printer isn\'t connected.')
        for c in ('M104 S0', 'M140 S0', 'M107'):
            self._ctl(c)
        self.heat_since = None
        return {'heaters': 'off'}

    def idle_heat_check(self):
        """Heaters left on with nothing printing (a preheat nobody followed up): off after idle_heat s."""
        on = any(d['target'] for d in (self.nozzle, self.bed))
        if not on or self.state in ('printing', 'paused') or self.host:
            self.heat_since = None if not on else self.heat_since
            return
        self.heat_since = self.heat_since or time.monotonic()
        if time.monotonic() - self.heat_since > self.idle_heat:
            for c in ('M104 S0', 'M140 S0'):
                self._transact(control(c), 5)
            self.heat_since = None
            log('printer: heaters off, nothing printed for', self.idle_heat // 60, 'min')
            if self.buffer:
                self.buffer.event('heaters_off', {'after_s': self.idle_heat})

    # -- what the page and the agent see

    def status(self, since=None):
        """printer.status: {now, job, last_job?, history?, cursor}. history only with since."""
        out = {'now': self.snapshot(), 'job': None}
        b = self.buffer
        if b:
            out['job'] = b.summary(b.current())
            if out['job'] and self.host:
                # The Pi's own print: the ETA counts from the end of the heat-up, not from the start.
                eta, phase = self.eta()
                out['job'].pop('eta_at', None)
                out['job']['eta_s'] = eta
                if eta is not None:
                    out['job']['eta_at'] = iso_time(time.time() + eta)
                out['job']['phase'] = phase
                if self.host.get('clock'):
                    out['job']['heat_s'] = int(self.host['clock']['t'] - self.host['started'])
            if not out['job']:
                out['last_job'] = b.summary(b.last_closed())
            if since:
                try:
                    out['history'] = b.since(since)
                except ValueError as e:
                    raise PrinterError('bad_args', str(e))
                out['cursor'] = out['history']['cursor']
            else:
                out['cursor'] = b.cursor()
        return out

    def screen_status(self):
        """The status card for the Pi's screen (device_module.clean_status): the print running, or the last one for
        30 min after it ended (the Pi shows finished 10 min, failed until tapped). None otherwise."""
        def temp(x):
            c, t = x.get('c'), x.get('target')
            return (f'{c:.0f}' if isinstance(c, (int, float)) else '–') + (f' / {t:.0f} °C' if t else ' °C')
        b, h = self.buffer, self.host
        if h:
            snap = self.snapshot()
            eta, _ = self.eta()
            j = b.current() if b else None
            st = snap['state']
            return {'job': (j or {}).get('id') or h['file'], 'title': h['name'], 'phase': 'paused' if st == 'paused' else 'running',
                    'state': {'printing': 'Printing', 'heating': 'Heating', 'paused': 'Paused', 'cancelling': 'Cancelling'}.get(st, st.title()),
                    'pct': self.host_pct(), 'eta_s': eta,
                    'lines': [{'label': 'Nozzle', 'value': temp(snap['nozzle'])}, {'label': 'Bed', 'value': temp(snap['bed'])},
                              {'label': 'Elapsed', 'value': f'{int((time.monotonic() - h["started"]) // 60)} min'}]}
        j = b.last_closed() if b else None
        if not j or j.get('outcome') not in ('finished', 'failed', 'cancelled') or time.time() - j['ended'] > 1800:
            return None
        out = j['outcome']
        sm = b.summary(j)
        return {'job': j['id'], 'title': (j.get('meta') or {}).get('name') or 'Print', 'phase': 'failed' if out == 'failed' else 'finished',
                'state': {'finished': 'Finished', 'failed': 'Failed', 'cancelled': 'Cancelled'}[out],
                'pct': 100 if out == 'finished' else sm.get('pct'),
                'lines': [{'label': 'Took', 'value': f'{sm["elapsed_s"] // 60} min'}],
                'note': 'Tap to dismiss.' if out == 'failed' else None}

    def snapshot(self):
        h = self.host
        printing = {'file': h['file'], 'name': h['name'], 'line': h['line'], 'lines': h['lines'], 'pct': self.host_pct(),
                    'from': 'pi'} if h else ({'from': 'sd', 'byte': self.sd['byte'], 'total': self.sd['total'], 'pct': self.sd['pct']}
                                             if self.sd.get('printing') else None)
        state = self.state
        if h and state == 'printing':
            state = self.eta(h)[1] or state  # heating until the heat-up ends; cancelling once asked
        elif h and h['cancel']:
            state = 'cancelling'
        return {'state': state, 'port': self.port, 'firmware': self.firmware, 'caps': self.caps,
                'nozzle': dict(self.nozzle), 'bed': dict(self.bed), 'printing': printing,
                'printer_messages': list(self.messages),
                **({'error': self.error} if self.error else {}),
                'updated_at': iso_time(self.updated_at) if self.updated_at else None}

    def run(self, action, a):
        if action == 'status':
            since = (a or {}).get('since')
            if since is not None and (not isinstance(since, str) or len(since) > 40):
                raise PrinterError('bad_args', 'since is the cursor from an earlier answer, or an ISO time.')
            return self.status(since)
        a = a or {}
        if action == 'files':
            if not self.files:
                raise PrinterError('unavailable', 'This Pi has no place for print files.')
            if a.get('delete'):
                if self.host and self.host['file'] == a['delete']:
                    raise PrinterError('busy', 'That file is printing.')
                self.files.delete(a['delete'])
            return {'files': self.files.list()}
        if action == 'upload':
            if not self.files:
                raise PrinterError('unavailable', 'This Pi has no place for print files.')
            f = a.get('file')
            if f is not None:
                if not hasattr(f, 'open'):
                    raise PrinterError('bad_args', 'file is a file id from send_file.')
                return self.files.take(f, a.get('name'), a.get('kind'), wait=TOOL_WAIT)
            if not a.get('url'):
                raise PrinterError('bad_args', 'Give file (a file id from send_file) or url (a public https link).')
            return self.files.upload(a.get('url'), a.get('name'), a.get('kind'), wait=TOOL_WAIT)
        if action == 'slice':
            if not self.files:
                raise PrinterError('unavailable', 'This Pi has no place for print files.')
            return self.files.slice(a.get('file'), a.get('layer_height'), a.get('infill'), bool(a.get('supports')), a.get('material'), wait=TOOL_WAIT)
        if action == 'print':
            return self.print_file(a.get('file'), a.get('confirm_bed_clear'), a.get('note'))
        if action == 'pause':
            return self.pause()
        if action == 'resume':
            return self.resume()
        if action == 'cancel':
            return self.cancel()
        if action == 'preheat':
            return self.preheat(a.get('nozzle'), a.get('bed'))
        if action == 'cooldown':
            return self.cooldown()
        raise PrinterError('unavailable', f'This Pi has no printer.{action}.')


def iso_time(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + f'.{int(t * 1000) % 1000:03d}Z'


if __name__ == '__main__':
    p = Printer().start()
    end = time.time() + (float(sys.argv[1]) if len(sys.argv) > 1 else 30)
    try:
        while time.time() < end:
            time.sleep(5)
            print(json.dumps(p.snapshot()), flush=True)
    finally:
        p.stop()
