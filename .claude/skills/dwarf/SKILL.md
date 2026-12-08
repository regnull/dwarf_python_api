---
name: dwarf
description: Control a DWARF smart telescope (Dwarf II, Dwarf 3, Dwarf Mini) from the command line through stevejcl/dwarf_python_api - check it's reachable, read device info and camera parameters, set exposure/gain/filter, take photos, look up sky objects by name and when they're visible, calibrate, GOTO and track a target, astro autofocus, find the largest open patch of sky from a sweep of wide photos and calibrate there (`sky-scan`), run and follow a stacking session end to end (`observe`), download stacked images, nudge the mount, home/park, join it to home Wi-Fi over Bluetooth, reboot. Use this whenever the user wants to observe, image, or plan a night with their telescope, or to talk to, test, poke, or script it directly ("find open sky and calibrate", "image the Orion Nebula tonight", "what's up right now", "goto M31", "how's the stack going", "download last night's picture", "is the telescope reachable", "try command 10037 on the hardware"), even if they don't say "CLI".
---

# DWARF telescope CLI

`scripts/dwarf.py` turns the library's functions into one-shot shell commands.
Each run prints exactly one JSON object on stdout (`{"command", "ok", ...}`)
and exits 0 when `ok` is true; the library's chatty logs go to stderr. The
upstream interactive menu (`main_v3.py`) waits on `input()` prompts, so use
this script instead.

## Running it

If `command -v dwarf` finds it, just run `dwarf …` from any folder. Otherwise,
from the root of this repo (a venv with the library installed in editable mode):

```bash
dwarf() { .venv/bin/python .claude/skills/dwarf/scripts/dwarf.py "$@"; }
dwarf ping 2>/dev/null
```

(Use a function, not `DWARF="..."; $DWARF`: zsh doesn't split variables into
words, so the variable form fails on macOS.) To install `dwarf` for every shell,
put a wrapper on the PATH, e.g. `~/.local/bin/dwarf`:
`#!/bin/sh` + `exec /abs/path/.venv/bin/python /abs/path/.claude/skills/dwarf/scripts/dwarf.py "$@"`.

To use the skill everywhere in Claude Code, link it:
`ln -s "$PWD/.claude/skills/dwarf" ~/.claude/skills/dwarf`. For Claude Desktop
chat (which runs commands through the Desktop Commander extension), build an
uploadable zip with `.venv/bin/python .claude/skills/dwarf/scripts/build_desktop_skill.py`
and add it under Settings → Capabilities → Skills; rebuild and re-upload after
changing this file.

If `.venv` is missing, create it:
`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -e . numpy pillow`
(the package declares no dependencies on purpose, so `requirements.txt` is needed;
numpy and Pillow are only for `sky-scan` / `measure-turn` image analysis).
Append `2>/dev/null` to keep output to the JSON; drop it when a command fails
and you need the library's log to see why.

Settings live in `~/.dwarf-cli/settings.json` (override with `DWARF_CLI_HOME`).
The first time, save the model and location; the IP defaults to the
telescope's own hotspot, `192.168.88.1`:

```bash
dwarf setup --model mini --lat 40.71 --lon -74.0 --tz America/New_York
dwarf setup --ip 192.168.1.42        # when it's on home Wi-Fi
dwarf --ip 192.168.1.42 info         # one-off override
```

Models: `dwarf2`, `dwarf3`, `mini`. The model picks the exposure table and the
`DWARF_ID` the library needs, so get it right (ask if unknown, or read
`deviceName` from `info`).

## Before anything that moves or shoots

1. `ping`: port 9900 must be open. If it isn't: the computer must be on the
   telescope's Wi-Fi (or the same LAN), and on macOS the terminal app needs
   Local Network permission (System Settings → Privacy & Security → Local
   Network).
2. Only one controller at a time. If another app (the phone app, Astro Dwarf, ...) is
   connected, commands can be refused or the other client kicked. Ask the user
   to disconnect the other app first.
3. `connect` once per power-on: it syncs time, timezone and location. Then
   give the firmware a few seconds before reading `params`.

The telescope is physical hardware outdoors. Motion (`sky-scan`, `measure-turn`, `point`, `observe`, `goto`, `goto-solar`,
`move`, `home`, `park`, `end --park`, `calibrate`, `polar-align`, `autofocus`), `reboot`,
`poweroff` and `wifi` act on the real device, so do them when the user asked for that
action, not as a side-effect of exploring. Read-only commands (`ping`, `info`, `status`,
`position`, `params`, `lookup`, `sessions`, `album`, `download`, `watch`, `find`,
`functions`, `show`) are always fine. Don't point at the Sun unless the user explicitly
asks and has a solar filter on (`goto sun` refuses without `--solar-filter`;
`observe` never does it).

## Commands

| Command | What it does |
|---|---|
| `ping` | Which ports answer (9900 control, 8082 HTTP, 8092 MJPEG, 80 files) |
| `info` | Identity over HTTP: name, serial, firmware, IPs, SD card. Passwords are redacted |
| `connect` | Host lock + time, timezone, location |
| `status [--full]` | Decoded device state: battery, storage, temperatures, shooting mode, focus positions, whether we hold control |
| `lookup NAME` | Resolve a target (Messier number or common name offline; NGC/IC/stars/anything else via CDS Sesame, cached) and say where it is now and its best dark-sky time tonight. Planets/Moon/Sun resolve to the firmware's solar-system GOTO (no altitude check) |
| `position` | Motor angles from the encoders (yaw, pitch). Read-only. Code -14520 = unhomed (after power-on or a joystick stop); `home`, `park`, calibrate or a GOTO re-home. The Mini never reports rotation (no home sensor), so it counts as homed when pitch is |
| `params [--mode 1\|2]` | Live camera parameters and current values (1 photo, 2 astro) |
| `mode photo\|astro` | Enter a shooting mode; needed before that mode's settings and captures |
| `exposure VALUE [--camera wide] [--astro]` | By displayed name: `15`, `1/30`, `0.5` |
| `gain VALUE [--camera wide] [--astro]` | Displayed gain value, e.g. `60` |
| `filter vis\|astro\|duo [--astro]` | IR filter. In astro mode only `astro`/`duo` apply |
| `photo [--wide]` | Take one photo |
| `stream [--type tele\|wide] [--start] [--stacking] [--url-only] [--wait]` | Live view in an ffplay window (falls back to mpv/VLC). Dwarf 3/Mini use RTSP (`rtsp://IP/ch0/stream0` tele, `ch1` wide). The RTSP port accepts connections even when a camera is off and then sends nothing, so `stream` reads the stream type (also in `status` → `video`) and enters photo mode to start the encoders; from another mode it needs `--start`. While stacking only the tele HTTP preview runs (`--stacking`). The tele (2° field) shows flat grey when aimed at a nearby wall: aim at something distant |
| `home` | Reset pitch against its end stop (and rotation on D2/D3), then go to the home pose calibration starts from. The Mini's rotation has no home sensor and stays put |
| `park` | Reset pitch, then fold the barrel: lens straight down. Rotation stays put |
| `autofocus [--astro \| --infinity] [--timeout 180]` | No flag: photo AF. `--astro`: slow AF on stars; `--infinity`: fast AF (needs one slow AF since power-on, else -15101). Astro modes wait for the result |
| `calibrate [--timeout 300] [--no-wait]` | Plate-solve calibration from `home`; waits for success/failure and reports how many plate solves it took. Needs clear sky with stars |
| `goto TARGET` or `goto --ra … --dec … [--name N]` | Resolves the name, refuses targets under 10° unless `--force`, sends the GOTO and waits until tracking starts (or fails, with the reason). `--goto-only` slews without tracking. -11511/-11505 → calibrate first |
| `goto-solar TARGET` | Same as `goto mercury…neptune\|moon\|sun` |
| `stop-goto` | Stop slewing/tracking |
| `stack count N` / `stack start [--ir 1\|2] [--minutes M]` / `stack stop` | Astro stacking on the current GOTO target (-11513 if there's none). With `--minutes` it follows progress (frames taken/stacked) that long; it keeps stacking on the telescope either way |
| `watch [--seconds 30] [--until stack-done\|tracking\|calibrated]` | Listen to the telescope's progress notifications and summarize: stack counts, GOTO/tracking/calibration state, temperatures. Use it to check on a running session |
| `observe TARGET [options]` | A whole session in one command (see below) |
| `end [--park]` | Stop stacking and tracking; `--park` then folds the scope |
| `point [--pitch DEG] [--turn DEG]` | Pitch is absolute and encoder-exact: 0 = lens straight down (parked), 90 = horizon, 180 = straight up (allowed 2–182; `sky-scan` stays within 95–178). Resets pitch first if it's unhomed. `--turn` is a timed relative rotation (the Mini has no rotation encoder), accurate to ~1% of travel once `measure-turn` has run |
| `measure-turn [--pitch 120]` | One-off, per telescope: two timed turns and an 8° raise with wide photos in between; learns the turn rate and lag, the wide camera's degrees per pixel, and which way its image is mirrored. Saved in settings; `sky-scan` needs it. Point it at a scene with detail (a room, trees in daylight), not blank sky |
| `sky-scan [--pitch 135] [--step 36] [--span 360]` | Start up → pitch to 135 → wide photo every 36° around the circle → find the largest open patch of sky → turn there, correct the aim from a fresh photo, tilt to the patch's centre → calibrate. Photos, an annotated `sweep.jpg` and `scan.json` go to `~/Pictures/DWARF/sky-scan/<time>/`. `--no-move` only scans; `--no-calibrate` stops after aiming; calibration is skipped while the Sun is above -12° unless `--force-calibrate`. At night add `--wide-exposure 1` (or longer) so the wide camera sees the sky |
| `move --angle 90 --speed 0.5 --seconds 1` | Joystick nudge: re-sends the stick every 0.1 s on one connection, then stops. Max 10 s. Angle 90 = up, 270 = down, 0/180 = sideways. Full speed for 3 s is roughly 45°. The stop unhomes the mount, so `home` + `calibrate` before the next `goto` |
| `light rgb\|indicator on\|off` | LEDs |
| `sessions [--limit 10]` | Astro sessions on the SD card, newest first: target, frames stacked, total exposure, filter, file paths |
| `download --latest-stack [--all]` / `--latest-photo` / `PATH…` `[--to DIR]` | Copy files off the telescope (default `~/Pictures/DWARF`). `--latest-stack` takes the newest session's `stacked.jpg`; `--all` adds the 16-bit FITS/PNG for processing |
| `album [--media-type 1] [--limit 20]` | Raw SD card listing: 1 photos, 4 astro sessions, 6 tele astro, 7 restacked |
| `wifi --ssid NAME --pwd PASS [--select NAME]` | Bluetooth: join home Wi-Fi; saves the new IP. The telescope often switches without replying (hotspot and Bluetooth drop): then join the computer to that network and run `find --save` |
| `find [--save] [--subnet 192.168.1]` | Scan the local /24 for telescopes (port 9900 + deviceInfo) |
| `reboot --yes` / `poweroff --yes` | |
| `functions [--grep word]` | List every library function with signature, for `call` |
| `call FUNC [args…] [--kw name=value]` | Run any library function; args parsed as JSON |

## Finding open sky first

When the zenith (where `home` points) is blocked by trees or the house,
calibrate where the sky is open instead:

```bash
dwarf measure-turn                    # once, ever (indoors is fine); re-run if turns look off
dwarf sky-scan --wide-exposure 1      # at night: sweep, pick, aim, calibrate there
dwarf observe M31 --calibrate no      # then GOTO + stack without re-homing
```

Look at `sweep_image` in the result (read the JPG): red is what the analysis
thinks is not sky, the green box is the patch it chose. Sky detection is a
heuristic (smooth, brighter than the foreground or starry, connected to the top
of the frame): indoors it takes ceilings for sky, and at night it hasn't been
checked against real skies yet, so glance at the strip before trusting the
choice; `--no-move` scans without moving, and `point --pitch/--turn` aims by
hand. Don't follow `sky-scan` with `observe --calibrate yes` or `home`: those
go back to the home pose and throw the aiming away.

## An observing night

```bash
dwarf lookup "Orion Nebula"          # is it up? when is it best?
dwarf connect && dwarf status         # battery, storage, mode
dwarf observe M42 --exposure 15 --gain 80 --count 120
dwarf watch --seconds 60              # later: how's the stack going?
dwarf end --park                      # done for the night
dwarf download --latest-stack         # stacked.jpg → ~/Pictures/DWARF
```

`observe` does, in order: resolve the target and check its altitude → `connect`
→ astro mode → calibration if needed → GOTO and wait for tracking → set
exposure, gain, filter and frame count → wait `--settle` s (15) → start stacking.
`--calibrate auto` (default) first tries the GOTO; if the firmware says it isn't
calibrated it runs `home`, astro autofocus (falling back to infinity focus),
the calibration settings Astro Dwarf uses (1 s, gain 80, Astro filter), then
`calibrate` and the GOTO again. `--calibrate yes` always recalibrates (do it
when the scope was moved or bumped); `no` never does. `--minutes M` keeps
following the stack; otherwise it returns once stacking has started and the
telescope carries on alone. Each step prints `== step: ok` to stderr and the
JSON lists every step's result, so a failure says where it stopped.

Doing it by hand, the same steps are:

```bash
dwarf connect && dwarf mode astro && dwarf home
dwarf autofocus --astro                  # or --infinity after the first one
dwarf exposure 1 --astro && dwarf gain 80 --astro && dwarf filter astro --astro
dwarf calibrate                          # waits; needs stars
dwarf goto M42                           # waits until tracking
dwarf exposure 15 --astro && dwarf gain 80 --astro
dwarf stack count 120 && dwarf stack start --minutes 5
```

Choosing settings: 15 s at gain 80 with the Astro filter is a good default for
nebulae and galaxies; use `--filter duo` for emission nebulae (M42, M8, M16,
M17, M20, NGC 7000) under light pollution. Bright clusters (M45, M13) are fine
with 10 s. More frames = smoother result: 120 × 15 s is 30 min. For planets
and the Moon, `goto jupiter` then `photo` (stacking is for deep-sky targets).

`lookup`'s positions are J2000, what the GOTO expects. Its altitude is good to
about half a degree (no precession or refraction), plenty for "is it up".
Planet positions aren't computed: the firmware answers -11531 if one isn't up.

## Reading results

- `ok: false` with `error` = the script refused or couldn't reach the device.
- `ok: false` with a negative `result` = the firmware answered with an error
  code. Common ones: -11511/-11505 needs calibration, -11513 needs a GOTO
  first, -11531 Sun/Moon not found, -15101 fast AF needs a slow AF first,
  -15106 exposure too long for autofocus (use 1/60 s or shorter in daylight),
  -14520 motor unhomed, -11504 calibration failed (no stars, clouds, bad focus),
  -5 timeout (also used for "not activated"). The waiting commands (`goto`,
  `calibrate`, `autofocus`, `stack`, `observe`) put the firmware's error name
  next to the code, and a `hint` when there's an obvious next step. For the full
  list see the `DwarfErrorCode` enum in `dwarf_python_api/proto/protocol.proto`.
- Many library functions return nothing and only log; `ok` is then false even
  if the command worked, so read the stderr log before concluding it failed.

## Experimenting with raw commands

For commands the table doesn't cover, find the function and call it:

```bash
dwarf functions --grep burst 2>/dev/null
dwarf call perform_set_burst_count_v3 5
dwarf call perform_goto 5.588 -5.391 M42 --kw goto_only=true
```

Use `call` for testing evidence gaps (e.g. whether 10037 sets the frame count)
and report what the stderr log shows, since that's where the replies appear.

The reply wait is 60 s by default (`setup --timeout N`); a command that never
gets a reply costs that long. (Tested on a Dwarf Mini: `connect` takes about
5 s, and the 13004 host lock was acknowledged via notification 15223, though
upstream reports no reply on some firmware.)

## How the waiting commands work

The library opens a new connection per command and ignores the progress
notifications, so `goto`, `calibrate`, `autofocus --astro/--infinity`, `stack`,
`watch`, `status` and `end` use `scripts/dwarflink.py` instead: one websocket,
raw protocol packets, and every notification decoded and logged to stderr
(`[  12.3s] goto: state=...`). Target lookup lives in `scripts/sky.py`, with the
Messier catalogue bundled in `scripts/messier.json`.

## Field notes (Dwarf Mini, firmware tested Dec 2026)

- A parked Mini points its lens straight down. `park` reproduces that pose.
- To see where the telescope points, take `photo --wide` and look at it: the
  tele camera's field is tiny, and indoors it often sees one blurred colour
  (a wall, blinds, a box in front of the lens) that tells you nothing.
- The tele camera can't focus on things a few metres away; for a sharp tele
  test shot, aim at something distant (out a window, outdoors).
- After a joystick `move`, `position` reports -14520 until `home` or `park`.
- `connect` takes about 5 s; the 13004 host lock was acknowledged via 15223.
- Timed turns: speed 10 runs at ~9.6°/s plus ~0.26 s of ramp/coast. Over a
  full sweep and back they drift ~1% of travel (6° after ~650°), which is why
  `sky-scan` corrects its final aim from a photo (7.6° error → 0.4° in one step).
  Turning the rotation motor doesn't unhome pitch.
- The wide image is mirrored left-right relative to the turn direction and
  upright vertically; its field is ~43.4° × 24.4°.
- The library and our raw socket share a client id, so the firmware drops one
  when the other connects; `run_link` clears the library's cached connection
  afterwards so its next call reconnects.
