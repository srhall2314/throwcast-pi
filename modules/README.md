# Device modules

A device module drives one kind of hardware on a Throwcast Pi: a 3D printer, a light, a robot car. The Pi's core knows no device; a module plugs in.

## On the Pi

```
/opt/device-modules/<name>/        your module: module.json + your program. Core updates never touch it.
/var/lib/device-modules/<name>/    its state (its own user's)
/run/device-modules/<name>/module.sock
```

Put a folder there (ssh, scp, git clone), then `sudo device-module reload`. The Pi starts it when its hardware is plugged in, as user `dm-<name>`, with only the groups and network `module.json` asks for. No signature needed: whoever has the Pi's login already controls it. The AI sees it as not signed.

`device-module check <folder>` says whether a `module.json` is right. `device-module logs <name>` shows its journal.

Before the Pi, try it on your computer: `pi/device-module-dev check <folder>` starts the module as the Pi does, shows what an AI will see and what Kyle would refuse; `call` and `shell` call its tools. Start from `relay/`, the template. The maker's guide is [`../MAKERS.md`](../MAKERS.md).

## module.json

```json
{
  "contract": 1,
  "name": "printer",
  "version": "1.0.0",
  "title": "3D printer (Elegoo Neptune 2S)",
  "about": "A 3D printer on USB serial: status, files, upload, slice, print, pause, cancel, heat.",
  "instructions": "Start with printer.status. To print: send_file, then printer.upload, then printer.print once a person says the bed is clear.",
  "author": "you", "license": "MIT",
  "run": ["python3", "main.py"],
  "detect": { "usb": ["1a86:7523"] },
  "needs": { "groups": ["dialout"], "network": "none" },
  "packages": ["prusa-slicer"],
  "sandbox": { "slice": { "exec": "/usr/bin/prusa-slicer", "memory_mb": 1400, "timeout_s": 900 } }
}
```

- `name` is the folder's name and every tool's prefix (`printer.status`). Lowercase, up to 29 characters, not one of the Pi's own (`mic`, `screen`, `chime`, ...).
- `about` (up to 200 characters, one line) and `instructions` (up to 2,000): your words for the AI that uses the device. Kyle gets them with the Pi's declarations and shows them when an AI takes the device over (`live.start`, `connect_device`, `device_memory`), marked as the device's own text. `about` says what the module is; `instructions` say how its tools and streams fit together, in what order, and what is unsafe. Facts about the module only: never where the Pi, a camera or the hardware sits or points, which differs on every Pi (the owner writes that on the Kyle web).
- `detect`: USB `vid:pid` (or `vid:*`), or `"always"`.
- `needs.groups`: from dialout, gpio, i2c, spi, video, audio, plugdev, input. `needs.network`: none, lan or internet.
- `screen`: the actions apps on this Pi's own screen may call (`use('module')`, [the app guide](https://artifact.instantcontext.ai/apps)), like `["days", "stop"]`. Left out: none. Only the owner's apps get them, never a guest's. An action here needn't be a tool.
- `packages`: Debian packages the Pi installs the first time the module runs.
- `settings` (0.23): what the screen's own Settings page shows for the module, up to 6 rows. The Pi draws them all the same way; anything else stays with the owner's AI. Each is `{"type", "label"}` (label up to 24 characters) plus:
  - `number`: `key`, `min`, `max`, `step`, optional `unit`, and optional `try`: an action a "Play it" button beside it runs with `{key: the slider's value}`.
  - `choice`: `key` and 2 to 4 `choices`, each `{"value", "label"}` (labels up to 14 characters).
  - `switch`: `key`, on or off.
  - `button`: `action`, run with no arguments.
  - `info`: `key`, a value shown and never set (a connected line).
  - `view`: how the screen shows the module's long job (the status view: Full screen, Shared, Off). The Pi keeps it, so it needs no key.

  Any row may have an `about` (one line, 0.25). The same rows are on the device's page on the Kyle website (0.25).

  The module gives the values with its own `<name>.settings` tool: `{}` answers every value by key, and `{key: value}` sets one, saves it on the Pi and answers them all. The page and the owner's AI change the same saved values, so the tool checks what it's given. Example (the alarm):

  ```json
  "settings": [
    {"type": "number", "key": "volume", "label": "Volume", "min": 10, "max": 100, "step": 10, "try": "test_sound"},
    {"type": "choice", "key": "snooze_minutes", "label": "Snooze", "choices": [{"value": 5, "label": "5 min"}, {"value": 9, "label": "9 min"}, {"value": 15, "label": "15 min"}]}
  ]
  ```
- `files`: large downloads the module needs, such as models: up to 16, each `{"name", "url" (https), "bytes", "sha256", "license"}`. The Pi fetches them before the module starts, checks the size and SHA-256, and puts them in `$DEVICE_MODULE_FILES` (`Module.file(name)` in Python), readable by the module. A file that doesn't match is never used, and the module isn't started; the Pi tries again after 5, 15 and 45 minutes, then each hour (0.28.1). So a module with `network: none` can still have its models. `"optional": true` (0.23) on a file the module works without: it starts at once, and the file comes in the background, tried again each hour.
- With its hardware off or unplugged, the Pi still tells Kyle the module's tools as it last declared them, marked as not running (0.28): an AI can plan with them, and a call answers that it's offline. So the hardware has to have been on once.
- While its packages and files are being fetched, or after a file didn't download, the Pi tells Kyle that instead (0.28.1), and so does a call.
- Limits: 64 tools and 16 streams a module (0.25). Keep under 32: an AI reads them all when it opens the module.
- `sandbox`: programs that read untrusted input (a slicer on a downloaded model) run as a throwaway user with no network, on files the module hands over.

## The socket

The Pi calls; the module answers. One JSON line each way, any language.

| op | answer |
|---|---|
| `hello` | `{contract, name, version, title, about, instructions, tools, streams, rows}` |
| `run {action, args}` | `{ok: true, value, image}` or `{ok: false, code, error}`; `image` is optional, a picture for the AI (0.27) |
| `state` | `{busy, rev, reading}`: `rev` changes when tools or streams change; `busy` keeps it from being restarted or updated; `reading` is `{stream, data}`, sent in a live session |
| `outbox` / `outbox.done {ids}` | notices for the owner's Inbox: `[{id, event, notice: {title, body, urgency}}]` |
| `rows` / `rows.done {revs}` | the module's log, for a board in Kyle: `[{key, rev, at, fields}]`, kept by the module until the Pi has saved it |
| `dismissed {job}` | a person tapped the module's status card away (0.23); in Python, `module.on_dismiss` |
| `shared.changed {names}` | items this module watches changed: read them again; no names, any may have (0.25) |
| `shared.check {name, value}` | may the owner's AI save this value? `{ok: true}`, or `{ok: false, error}` with the reason (0.25) |
| `stop` | make the hardware safe; the Pi stops the process after |

Status view: a module with a long job (a print) reports `status` in its `state` answer: `{job, title, phase: running|paused|finished|failed, state, pct, eta_s, lines: [{label, value}], note, brightness}`, all plain text. `brightness` (0-100, 0.23) lifts a screen dimmed for the night while the card shows. The Pi shows it over the board with its own template. Takeover is the default; the owner's AI can switch it to rotation or off with `status.view`. A live session comes first. Finished shows for 10 min; failed stays until tapped. In Python, set `module.status` to a function that returns the card or None. The owner's AI can also give the view one of its pushed apps (`status.view` with `app`): Kyle's screen page runs it over the board, read-only, with board values `status` (the card) and `reading` (the module's latest telemetry).

Rows: a module can keep a log (a bird heard, a print finished) that the Pi saves on a records board in Kyle by itself, with no AI running. The module says what its rows hold (`hello`'s `rows`: `{about, fields: [{key, type, about}]}`), and the owner chooses the board (their AI: `devices` update, `row_boards`). With none chosen, nothing leaves the Pi. Sending a `key` again changes that row. In Python: `m.keeps_rows(about, fields)` once, then `m.row(key, at, fields)`.

Files: a tool argument declared `{"type": "file"}` takes a file the AI sent with `send_file`. The Pi fetches it from Kyle, checks it, and passes it to the module open, over the socket (SCM_RIGHTS). In `run` the argument is `{id, name, type, bytes, sha256, fd}`, where `fd` is its place among the passed files. The module never sees the link or the screen's cookie, and needs no network for it. In Python the tool gets a `device_module.File`: read it with `.open()` during the call.

Pictures (0.27): a tool may answer with one JPEG up to 180 KB, in base64 as `image`. The Pi sends it to Kyle, the AI gets it with the answer, and Kyle keeps it for an hour. In Python: `return dm.Picture(jpeg_bytes, {'state': 'idle'})`. If it can't be sent, the answer goes without it and says so in `picture_problem`.

In Python, `device_module.py` (on the Pi in `/usr/local/share/kyle-pi`, standard library only) does all of it: see its top for an example, and `printer/main.py` for a real one. `device_buffer.py` keeps an unattended job's history on the Pi for an AI to read later (`since`).

## Shared items (0.25)

The Pi keeps small named values for modules, so one can use what another knows: a Hue bridge's pairing, where the microphone is. A module never calls another module.

```python
m.shared.define('place', level='all', about='Where the microphone is, to 0.1 of a degree.')   # at every start
m.shared.set('place', {'lat': 40.7, 'lon': -74.0})
m.shared.get('tc.birds/place')                    # another module's; None when it isn't there or isn't yours to read
m.shared.on_change('tc.birds/place', use_place)   # called within about 5 s of a change, with None once it's deleted
```

- A value is a JSON object up to 12 KB. A module has up to 64 items, 256 KB in all.
- `level` says which modules may read it: `module` (only this one, the default), `signed`, or `all`.
- `secret=True` hides the value from the owner's AI, which can still replace it. A secret can't be `all`.
- The owner's AI reads and changes every other item (`shared.read`, `shared.write`, `shared.delete`). It can't make one. `check=fn` in `define` refuses a bad value: raise `ValueError` with the reason.
- If your module needs to know where it is, look for `tc.birds/place` before you ask the owner. Any module on the Pi may read it.
- Cope with an item that's missing: the module that makes it may not be on this Pi.
- Other languages send the same lines to `$DEVICE_REGISTRY_SOCKET` (`/run/device-registry/registry.sock`): see the top of `pi/device_registry.py`.

## Names and signing (0.25)

The Pi works out an item's prefix from who signed the module. A module can't choose it.

| Module | Prefix | An AI sees |
|---|---|---|
| Ours | `tc.alarm/lights` | by Kyle |
| Another maker's, reviewed and signed by us | `tcx.fan/speed` | signed by Kyle, made by the maker |
| Any other | `fan/speed` | not signed |

`tc.home/` belongs to all of ours together, for things like the Hue pairing. The Pi checks a signed module's files against their checksum each time it starts. One that was changed by hand counts as not signed: it loses the signed one's items, and updates leave it alone. When a module becomes signed its prefix changes, so it starts with no items.

### The mic (0.26)

The Pi opens its mic once and shares it, so a module never opens one itself (and needs no `audio` group). Only signed modules may listen. `tc.sense/mic` says whether there is a mic (`ready`), its format, and the socket. Connect, send `{"op": "listen"}` and a newline, and read frames: a byte for the kind, four for the length (big-endian), then the body. Kind 0 is JSON: which mic it is, or what's wrong with it. Kind 1 is sound, 48 kHz 16-bit mono. `modules/birds/mic.py` is a whole client. Which mic is used is the owner's choice, not a module's.

## Rules for physical things

- Caps are enforced in the module, not by the AI (heat, speed, travel).
- A watchdog makes the hardware safe when the module loses contact or a job stalls.
- Dangerous starts need an explicit confirm argument that a person gave (`confirm_bed_clear`).
- Heaters, lasers and motors off when idle.

## Ours

Each folder here is one of ours. Pis fetch the released ones (`CATALOG`; `<name> reviewed` for another maker's) from a signed catalog (`modules.json`): a Pi installs one when its hardware is plugged in and updates it when a newer version is released. A module with `"detect": "always"` (no hardware to detect, like birds) installs only when the owner's AI asks with `modules.add`; `modules.remove` takes one off, and it stays off until it's added again. Tests: `python3 -m unittest discover -s modules/<name>/test`.
