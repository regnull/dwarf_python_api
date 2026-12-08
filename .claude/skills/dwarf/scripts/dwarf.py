#!/usr/bin/env python3
"""Non-interactive command line for DWARF telescopes (Dwarf II, Dwarf 3, Dwarf Mini).

Wraps stevejcl/dwarf_python_api so each telescope action is one shell command
that prints a single JSON object on stdout. Library logging goes to stderr.

Run it from the repo root with a venv that has the library installed
(python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -e .):

    .venv/bin/python .claude/skills/dwarf/scripts/dwarf.py <command> [options]

Settings (IP, model, location) live in ~/.dwarf-cli/settings.json; the
library's config.py / config.ini are regenerated from them in that folder on
every run, because the library reads both from the current directory.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import json
import math
import os
import socket
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ.get("DWARF_CLI_HOME", Path.home() / ".dwarf-cli"))
SETTINGS = STATE_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "ip": "192.168.88.1",          # the telescope's own hotspot address
    "model": "dwarf3",
    "latitude": None,
    "longitude": None,
    "timezone": "UTC",
    "ble_password": "DWARF_12345678",
    "timeout": 60,                 # seconds the library waits for a reply
}

# Model -> (DWARF_ID written to config.py, dwarf_id used by the exposure tables)
MODELS = {"dwarf2": ("1", "2"), "dwarf3": ("2", "3"), "mini": ("4", "5")}

SOLAR = {"mercury": 1, "venus": 2, "mars": 3, "jupiter": 4, "saturn": 5,
         "uranus": 6, "neptune": 7, "moon": 8, "sun": 9}

FILTERS = {"vis": 0, "astro": 1, "duo": 2, "duo-band": 2}

# deviceInfo returns these in clear text; never echo them.
SECRET_KEYS = {"devicePwd", "staWifiPwd", "wifiPwd", "password", "pwd"}


class CliError(Exception):
    pass


# --------------------------------------------------------------------------- settings

def load_settings() -> dict[str, Any]:
    data = dict(DEFAULTS)
    if SETTINGS.exists():
        data.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
    if os.environ.get("DWARF_IP"):
        data["ip"] = os.environ["DWARF_IP"]
    return data


def save_settings(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    SETTINGS.chmod(0o600)


def write_library_config(s: dict[str, Any]) -> None:
    """Same config.py / config.ini layout the library reads from the cwd."""
    dwarf_id, _ = MODELS[s["model"]]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "config.py").write_text("\n".join([
        f'DWARF_IP = "{s["ip"]}"',
        f'DWARF_ID = "{dwarf_id}"',
        'DWARF_UI = "True"',
        'CLIENT_ID = "0000DAF2-0000-1000-8000-00805F9B34FB"',
        f'TIMEOUT_CMD = "{int(s["timeout"])}"',
        'LOG_FILE = "False"',
        "DEBUG = False",
        "TRACE = False",
    ]) + "\n", encoding="utf-8")
    lines = ["[CONFIG]"]
    if s.get("latitude") is not None and s.get("longitude") is not None:
        lines += [f"LATITUDE = {s['latitude']}", f"LONGITUDE = {s['longitude']}"]
    lines += [f"TIMEZONE = {s.get('timezone') or 'UTC'}",
              f"BLE_PSD = {s.get('ble_password') or 'DWARF_12345678'}"]
    (STATE_DIR / "config.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- library access

_lib = None


def lib():
    """Import dwarf_utils from inside STATE_DIR (it reads config from the cwd)."""
    global _lib
    if _lib is None:
        write_library_config(SETTINGS_NOW)
        os.chdir(STATE_DIR)
        with contextlib.redirect_stdout(sys.stderr):
            try:
                from dwarf_python_api.lib import dwarf_utils
            except ImportError as exc:
                raise CliError(
                    "dwarf_python_api is not importable. Run this script with the "
                    "venv: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -e ."
                ) from exc
        _lib = dwarf_utils
    return _lib


def call(name: str, *args: Any, **kwargs: Any) -> Any:
    fn = getattr(lib(), name, None)
    if fn is None:
        raise CliError(f"dwarf_utils has no function {name!r}")
    with contextlib.redirect_stdout(sys.stderr):
        return fn(*args, **kwargs)


def need_control_port() -> None:
    ip = SETTINGS_NOW["ip"]
    try:
        socket.create_connection((ip, 9900), timeout=3).close()
    except OSError as exc:
        raise CliError(
            f"Telescope not reachable at {ip}:9900 ({exc}). Join its Wi-Fi hotspot "
            "or set the right IP with `setup --ip`. On macOS, the terminal app also "
            "needs Local Network permission."
        ) from exc


def http_post(path: str, body: dict | None = None, timeout: float = 8) -> Any:
    url = f"http://{SETTINGS_NOW['ip']}:8082{path}"
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if k in SECRET_KEYS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def ok_from(result: Any) -> bool:
    # The library returns True/False, 0 for success, negative codes for errors,
    # or None when it only logged the outcome.
    if result is False or result is None:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, int):
        return result == 0
    return True


def jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        return repr(value)


# --------------------------------------------------------------------------- commands

def cmd_setup(a) -> dict:
    s = load_settings()
    for key in ("ip", "model", "latitude", "longitude", "timezone", "ble_password", "timeout"):
        val = getattr(a, key, None)
        if val is not None:
            s[key] = val
    save_settings(s)
    shown = dict(s, ble_password="***" if s.get("ble_password") else "")
    return {"ok": True, "settings": shown, "file": str(SETTINGS)}


def cmd_show(a) -> dict:
    s = dict(SETTINGS_NOW, ble_password="***")
    return {"ok": True, "settings": s, "file": str(SETTINGS)}


def cmd_ping(a) -> dict:
    ip = SETTINGS_NOW["ip"]
    ports = {}
    for port in (9900, 8082, 8092, 80):
        try:
            socket.create_connection((ip, port), timeout=2).close()
            ports[port] = True
        except OSError:
            ports[port] = False
    return {"ok": ports[9900], "ip": ip, "open_ports": ports}


def stream_url(model: str, ip: str, kind: str, stacking: bool = False) -> str:
    """Live view URL. Dwarf 3 / Mini: RTSP (ch0 tele, ch1 wide); while stacking only
    the tele HTTP preview runs. Dwarf II: MJPEG on 8092."""
    if model in ("dwarf3", "mini"):
        if stacking:
            if kind == "wide":
                raise SystemExit("While stacking the Dwarf 3/Mini only streams the tele preview.")
            return f"http://{ip}:8092/mainstream"
        return f"rtsp://{ip}/{'ch1' if kind == 'wide' else 'ch0'}/stream0"
    return f"http://{ip}:8092/{'secondstream' if kind == 'wide' else 'mainstream'}"


def cmd_stream(a) -> dict:
    import shutil
    import subprocess
    # Launched from an app (Claude Desktop, cron) the PATH may lack Homebrew's bin.
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin"])
    ip, model = SETTINGS_NOW["ip"], SETTINGS_NOW.get("model", "dwarf2")
    url = stream_url(model, ip, a.type, a.stacking)
    if a.url_only:
        return {"ok": True, "url": url}
    port = 554 if url.startswith("rtsp") else 8092
    try:
        socket.create_connection((ip, port), timeout=3).close()
    except OSError:
        return {"ok": False, "url": url, "error": f"{ip}:{port} does not answer: is the telescope on "
                "and on this network? (try `dwarf ping`, then `dwarf connect`)"}
    started = False
    if url.startswith("rtsp"):
        # The RTSP server accepts connections even when the camera isn't encoding
        # (stream type "off"); the player then shows nothing. Entering photo mode
        # (mode, enter camera, tech, preview quality) starts both encoders.
        state = _get_state() or {}
        video = _stream_types(state)
        if video.get(a.type) != "rtsp":
            mode = state.get("shooting_mode")
            if mode not in (None, 0, 1) and not a.start:
                return {"ok": False, "url": url, "video": video,
                        "error": f"the {a.type} camera isn't streaming and the telescope is in "
                                 f"{SHOOTING_MODES.get(mode, mode)} mode. Pass --start to switch to photo "
                                 "mode (don't during a stack; use --stacking for its preview)."}
            call("perform_enter_photo_mode")
            started = True
            for _ in range(10):
                time.sleep(1)
                video = _stream_types(_get_state() or {})
                if video.get(a.type) == "rtsp":
                    break
            else:
                return {"ok": False, "url": url, "video": video,
                        "error": f"started photo mode but the {a.type} camera still isn't streaming"}
    title = f"DWARF {a.type}"
    players = []
    if shutil.which("ffplay"):
        cmd = ["ffplay", "-hide_banner", "-loglevel", "error", "-window_title", title,
               "-fflags", "nobuffer", "-flags", "low_delay", "-framedrop"]
        if url.startswith("rtsp"):
            cmd += ["-rtsp_transport", "tcp"]
        players.append(cmd + [url])
    if shutil.which("mpv"):
        players.append(["mpv", "--profile=low-latency", f"--title={title}", url])
    vlc = shutil.which("vlc") or ("/Applications/VLC.app/Contents/MacOS/VLC"
                                  if Path("/Applications/VLC.app").exists() else None)
    if vlc:
        players.append([vlc, url])
    if not url.startswith("rtsp"):
        players.append(["open" if sys.platform == "darwin" else "xdg-open", url])
    if not players:
        return {"ok": False, "url": url, "error": "No player for RTSP found: install ffmpeg "
                "(brew install ffmpeg) or VLC, or open the URL yourself."}
    cmd = players[0]
    if a.wait:
        code = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": code == 0, "url": url, "player": Path(cmd[0]).name, "exit_code": code}
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    return {"ok": True, "url": url, "player": Path(cmd[0]).name, "pid": proc.pid,
            "cameras_started": started,
            "note": "Close the window (or press q) to stop. The first second can be garbled "
                    "until the next keyframe."}


def cmd_info(a) -> dict:
    data = http_post("/deviceInfo")
    return {"ok": True, "device": redact(data.get("data", data))}


def cmd_connect(a) -> dict:
    need_control_port()
    steps = {}
    # 13004 master lock: upstream saw no reply on any model; non-blocking.
    steps["host_master"] = jsonable(call("set_HostMaster"))
    steps["time"] = jsonable(call("perform_time"))
    steps["timezone"] = jsonable(call("perform_timezone"))
    if SETTINGS_NOW.get("latitude") is not None:
        steps["location"] = jsonable(call("perform_set_location"))
    return {"ok": True, "steps": steps,
            "note": "Wait a few seconds before reading live parameters (firmware warm-up)."}




def cmd_params(a) -> dict:
    need_control_port()
    r = call("perform_read_camera_params_http_v3", a.mode)
    return {"ok": r is not None, "mode": a.mode, "params": jsonable(r)}


def cmd_mode(a) -> dict:
    need_control_port()
    fn = {"photo": "perform_enter_photo_mode", "astro": "perform_enter_astro_mode"}[a.which]
    r = call(fn)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_exposure(a) -> dict:
    need_control_port()
    _, table_id = MODELS[SETTINGS_NOW["model"]]
    fn = "perform_set_astro_exposure_by_name_v3" if a.astro else "perform_set_exposure_by_name_v3"
    r = call(fn, a.value, dwarf_id=table_id, camera=a.camera, mode=2 if a.astro else 1)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_gain(a) -> dict:
    need_control_port()
    _, table_id = MODELS[SETTINGS_NOW["model"]]
    if a.astro:
        r = call("perform_set_astro_gain_v3", a.value, camera=a.camera, mode=2)
    else:
        r = call("perform_set_gain_by_camera_v3", a.value, dwarf_id=table_id, camera=a.camera)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_filter(a) -> dict:
    need_control_port()
    key = a.value.lower()
    idx = FILTERS.get(key, int(key) if key.isdigit() else None)
    if idx is None:
        raise CliError(f"unknown filter {a.value!r}; use vis, astro, duo or 0/1/2")
    r = call("perform_set_astro_ir_filter_v3" if a.astro else "perform_set_ir_filter_v3", idx)
    return {"ok": ok_from(r), "filter": idx, "result": jsonable(r)}


def cmd_photo(a) -> dict:
    need_control_port()
    r = call("perform_takeWidePhoto" if a.wide else "perform_takePhoto")
    return {"ok": ok_from(r), "result": jsonable(r)}






def cmd_simple(fn_name: str):
    def run(a) -> dict:
        need_control_port()
        r = call(fn_name)
        return {"ok": ok_from(r), "result": jsonable(r)}
    return run






# --------------------------------------------------------------------------- observing
# Long operations (calibration, GOTO, astro autofocus, stacking) run on one
# websocket (dwarflink.Link) so the progress notifications the library drops
# can be followed until the operation finishes or fails.

sys.path.insert(0, str(Path(__file__).resolve().parent))

DEFAULT_PICTURES = Path.home() / "Pictures" / "DWARF"


def error_name(code: Any) -> str | None:
    if code in (None, 0):
        return None
    try:
        lib()
        from dwarf_python_api.proto import protocol_pb2
        return protocol_pb2.DwarfErrorCode.Name(int(code))
    except Exception:
        return None


def run_link(op, timeout_note: str = ""):
    """Open one websocket, run `op(link)` (async), return its result."""
    import asyncio
    need_control_port()
    lib()
    from dwarflink import Link

    async def go():
        async with Link(SETTINGS_NOW["ip"]) as link:
            return await op(link)
    try:
        return asyncio.run(go())
    finally:
        # Our socket uses the same client id as the library's, so the firmware
        # drops the library's cached connection when we connect. Forget it, so
        # the library's next call opens a fresh one instead of failing silently.
        with contextlib.suppress(Exception):
            from dwarf_python_api.lib import websockets_utils
            websockets_utils.client_instance = None


def _pb(name: str):
    lib()
    with contextlib.redirect_stdout(sys.stderr):
        import importlib
        return importlib.import_module(f"dwarf_python_api.proto.{name}")


def _code_result(code: Any, **extra) -> dict:
    out = {"ok": code == 0, "code": code, **extra}
    if code is None:
        out["error"] = "no reply from the telescope"
    elif code != 0:
        out["error"] = error_name(code) or f"error code {code}"
    return out


def _sky_state() -> dict:
    s = SETTINGS_NOW
    if s.get("latitude") is None or s.get("longitude") is None:
        raise CliError("No location saved: run `setup --lat ... --lon ... --tz ...` first")
    return {"lat": float(s["latitude"]), "lon": float(s["longitude"]), "tz": s.get("timezone") or "UTC"}


def cmd_lookup(a) -> dict:
    import sky
    hit = sky.resolve(" ".join(a.name), STATE_DIR / "catalog-cache.json")
    out = {"ok": True, **hit}
    if "ra_hours" in hit:
        out["ra_hours"] = round(hit["ra_hours"], 5)
        out["dec_deg"] = round(hit["dec_deg"], 5)
        try:
            loc = _sky_state()
            out["visibility"] = sky.visibility(hit["ra_hours"], hit["dec_deg"], loc["lat"], loc["lon"], loc["tz"])
        except CliError as exc:
            out["visibility"] = str(exc)
    return out


def _resolve_target(a) -> dict:
    """From --target NAME, or --ra/--dec (+ --name)."""
    import sky
    if getattr(a, "target", None):
        hit = sky.resolve(a.target, STATE_DIR / "catalog-cache.json")
    elif a.ra and a.dec:
        hit = {"name": a.name or "Target", "ra_hours": sky.parse_ra(a.ra), "dec_deg": sky.parse_dec(a.dec),
               "source": "coordinates"}
    else:
        raise CliError("give a target name, or --ra and --dec")
    if a.name:
        hit["name"] = a.name
    return hit


def _visible_or_refuse(hit: dict, force: bool, min_alt: float = 10.0) -> dict | None:
    import sky
    from datetime import datetime, timezone as tz
    try:
        loc = _sky_state()
    except CliError:
        return None
    now = datetime.now(tz.utc)
    if "ra_hours" in hit:
        alt, az = sky.alt_az(hit["ra_hours"], hit["dec_deg"], loc["lat"], loc["lon"], now)
    else:
        return None
    info = {"alt_deg": round(alt, 1), "az_deg": round(az, 1), "direction": sky.compass(az)}
    if alt < min_alt and not force:
        raise CliError(f"{hit['name']} is at {alt:.0f}° altitude ({sky.compass(az)}), below {min_alt:.0f}°. "
                       "Pick another target or time (see `lookup`), or pass --force.")
    return info


async def _goto_on(link, hit: dict, goto_only: bool, timeout: float, force_solar: bool = False) -> dict:
    astro = _pb("astro_pb2")
    from dwarflink import RUNNING, FINISHED
    start = len(link.events)
    if "solar_index" in hit:
        msg = astro.ReqGotoSolarSystem()
        msg.index = hit["solar_index"]
        loc = _sky_state()
        msg.lon, msg.lat = loc["lon"], loc["lat"]
        msg.target_name = hit["name"]
        cmd = 11003
    else:
        msg = astro.ReqGotoDSO()
        msg.ra, msg.dec = float(hit["ra_hours"]), float(hit["dec_deg"])
        msg.target_name = hit["name"][:40]
        msg.goto_only = goto_only
        cmd = 11002
    await link.send(cmd, MOD_ASTRO, msg)

    def done():
        r = link.reply_after(cmd)
        if r and r["code"] not in (0, None, -11500):
            return ("failed", r["code"])
        if not goto_only and link.seen("tracking", "RUNNING", since=start):
            return ("tracking", 0)
        ran = link.seen("goto", *RUNNING, since=start)
        if ran and link.seen("goto", *FINISHED, since=link.events.index(ran) + 1):
            if r and r["code"] == 0:
                return ("arrived", 0)
            if goto_only:
                return ("arrived", r["code"] if r else None)
        return None

    res = await link.wait(done, timeout)
    if not res:
        g = link.last("goto")
        return {"ok": False, "error": f"no GOTO result within {timeout:.0f}s",
                "last_goto_state": g and g.get("state")}
    status, code = res
    out = {"ok": status in ("tracking", "arrived"), "status": status, "target": hit["name"]}
    if status == "failed":
        out.update(code=code, error=error_name(code) or f"error code {code}")
        if code in (-11511, -11505):
            out["hint"] = "Needs calibration: run `home` then `calibrate` (clear sky), then GOTO again."
    return out


MOD_ASTRO, MOD_FOCUS, MOD_DEVICE_CONFIG = 3, 8, 14


def cmd_goto(a) -> dict:
    hit = _resolve_target(a)
    if hit.get("solar_index") == 9 and not a.solar_filter:
        raise CliError("Refusing to point at the Sun without --solar-filter (fit the solar filter first).")
    where = _visible_or_refuse(hit, a.force)
    res = run_link(lambda link: _goto_on(link, hit, a.goto_only, a.timeout))
    res.update({k: v for k, v in hit.items() if k in ("ra_hours", "dec_deg", "source")})
    if where:
        res["position_now"] = where
    return res


def cmd_calibrate(a) -> dict:
    async def op(link):
        astro = _pb("astro_pb2")
        from dwarflink import RUNNING, FINISHED
        start = len(link.events)
        await link.send(11000, MOD_ASTRO, astro.ReqStartCalibration())

        def done():
            r = link.reply_after(11000)
            if r and r["code"] not in (0, None):
                return ("failed", r["code"])
            result = [e for e in link.events[start:] if e["event"] == "calibration_result"]
            if result:
                return ("calibrated", result[-1])
            ran = link.seen("calibration", *RUNNING, since=start)
            if ran:
                end = link.seen("calibration", *FINISHED, since=link.events.index(ran) + 1)
                if end:
                    return ("ended", end)
            return None

        res = await link.wait(done, a.timeout)
        if res and res[0] == "ended":      # give the final reply a moment
            await link.wait(lambda: link.reply_after(11000), 5)
            r = link.reply_after(11000)
            res = ("failed", r["code"]) if r and r["code"] not in (0, None) else ("calibrated", res[1])
        solves = [e.get("plate_solving_times") for e in link.events if e["event"] == "calibration"]
        if not res:
            return {"ok": False, "error": f"no calibration result within {a.timeout:.0f}s",
                    "plate_solves_seen": max([s for s in solves if s] or [0])}
        status, detail = res
        out = {"ok": status == "calibrated", "status": status,
               "plate_solves": max([s for s in solves if s] or [0])}
        if status == "failed":
            out.update(code=detail, error=error_name(detail) or f"error code {detail}",
                       hint="Needs stars: clear sky, lens at infinity focus, start from `home`.")
        elif isinstance(detail, dict) and "azi" in detail:
            out["pointing"] = {"azimuth": detail.get("azi"), "altitude": detail.get("alt")}
        return out

    if a.no_wait:
        r = run_link(lambda link: link.request(11000, MOD_ASTRO, _pb("astro_pb2").ReqStartCalibration(), 10))
        return _code_result(r, note="Calibration runs on the telescope; follow it with `watch`.")
    return run_link(op)


def cmd_autofocus(a) -> dict:
    if not (a.astro or a.infinity):
        need_control_port()
        r = call("perform_auto_focus_v3")
        out = {"ok": ok_from(r), "result": jsonable(r)}
        if r == -15106:
            out["hint"] = "Exposure too long for autofocus: set `exposure 1/60` or shorter."
        return out

    async def op(link):
        focus = _pb("focus_pb2")
        msg = focus.ReqAstroAutoFocus()
        msg.mode = 1 if a.infinity else 0
        await link.send(15004, MOD_FOCUS, msg)
        # The reply to 15004 arrives when astro autofocus ends (Astro Dwarf relies on it).
        ok = await link.wait(lambda: link.reply_after(15004), a.timeout)
        if not ok:
            return {"ok": False, "error": f"autofocus did not finish within {a.timeout:.0f}s"}
        code = link.reply_after(15004)["code"]
        out = _code_result(code, mode="infinity" if a.infinity else "astro")
        pos = link.last("focus_position")
        if pos:
            out["focus_position"] = pos.get("pos")
        if code == -15101:
            out["hint"] = "Fast (infinity) focus needs one slow astro autofocus first: `autofocus --astro`."
        return out
    return run_link(op)


def _progress_summary(link) -> dict:
    p = link.last("stack_progress") or link.last("stack_progress_wide")
    s = link.last("stacking") or link.last("stacking_wide")
    out = {}
    if p:
        out.update(target=p.get("target_name"), taken=p.get("current_count"), stacked=p.get("stacked_count"),
                   total=p.get("total_count"))
        if p.get("shooting_time") is not None:
            out["shooting_seconds"] = p.get("shooting_time")
    if s:
        out["state"] = s.get("state")
    return out


async def _follow_stack(link, minutes: float, start: int) -> dict:
    from dwarflink import FINISHED
    deadline = minutes * 60

    def done():
        ran = link.seen("stacking", "RUNNING", since=start) or link.seen("stacking_wide", "RUNNING", since=start)
        if ran:
            name = ran["event"]
            if link.seen(name, *FINISHED, since=link.events.index(ran) + 1):
                return "finished"
        return None
    res = await link.wait(done, deadline)
    return {"finished": bool(res), **_progress_summary(link)}


def cmd_stack(a) -> dict:
    if a.action == "count":
        if a.n is None:
            raise CliError("stack count needs a number")
        need_control_port()
        r = call("perform_set_astro_stack_count_v3", a.n)
        return {"ok": ok_from(r), "count": a.n}
    if a.action == "stop":
        async def stop(link):
            astro = _pb("astro_pb2")
            code = await link.request(11006, MOD_ASTRO, astro.ReqStopCaptureRawLiveStacking(), 15)
            await link.wait(lambda: None, 3)
            return _code_result(code, **_progress_summary(link))
        return run_link(stop)

    async def start(link):
        astro = _pb("astro_pb2")
        msg = astro.ReqCaptureRawLiveStacking()
        msg.ir_index = a.ir
        msg.force_start = False
        begin = len(link.events)
        code = await link.request(11005, MOD_ASTRO, msg, 20)
        if code not in (0, None):
            out = _code_result(code)
            if code == -11513:
                out["hint"] = "Stacking needs a GOTO first (the firmware stacks on the GOTO target)."
            return out
        if a.minutes <= 0:
            await link.wait(lambda: None, 5)
            return {"ok": True, "started": True, **_progress_summary(link),
                    "note": "Stacking runs on the telescope; follow it with `watch`."}
        res = await _follow_stack(link, a.minutes, begin)
        res["ok"] = True
        if not res["finished"]:
            res["note"] = f"Still stacking after {a.minutes:g} min; `watch` follows it, `stack stop` ends it."
        return res
    return run_link(start)


def cmd_watch(a) -> dict:
    """Follow notifications for a while (or until a condition), then summarize."""
    async def op(link):
        start = len(link.events)
        conds = {
            "stack-done": lambda: _stack_done(link, start),
            "tracking": lambda: link.seen("tracking", "RUNNING", since=start),
            "calibrated": lambda: [e for e in link.events[start:] if e["event"] == "calibration_result"],
        }
        await link.wait(conds.get(a.until, lambda: None), a.seconds)
        latest = {}
        for e in link.events:
            latest[e["event"]] = {k: v for k, v in e.items() if k not in ("cmd",)}
        return {"ok": True, "seconds": a.seconds, "events": len(link.events),
                "latest": latest, "stacking": _progress_summary(link)}
    return run_link(op)


def _stack_done(link, start):
    from dwarflink import FINISHED
    for name in ("stacking", "stacking_wide"):
        if link.seen(name, *FINISHED, since=start):
            return True
    return False


def _get_state() -> dict | None:
    """Device state (16405) as a dict, or None if the telescope didn't reply."""
    async def op(link):
        tc = _pb("task_center_pb2")
        from dwarflink import to_dict
        before = len(link.replies.get(16405, []))
        await link.send(16405, MOD_DEVICE_CONFIG, tc.ReqGetDeviceStateInfo())
        got = await link.wait(lambda: len(link.replies.get(16405, [])) > before, 10)
        if not got:
            return None
        res = tc.ResGetDeviceStateInfo()
        res.ParseFromString(link.replies[16405][before]["data"])
        return to_dict(res)
    return run_link(op)


STREAM_TYPES = {0: "off", 1: "rtsp", 2: "jpeg"}


def _stream_types(state: dict) -> dict:
    return {cam: STREAM_TYPES.get(state.get(f"{cam}_camera_state_info", {}).get("stream_type", {})
                                  .get("stream_type", 0), "?") for cam in ("tele", "wide")}


def cmd_status(a) -> dict:
    """Full device state (16405), decoded: battery, mode, and what each camera / motor is doing."""
    def op_():
        state = _get_state()
        if state is None:
            return {"ok": False, "error": "no device state reply"}
        if a.full:
            return {"ok": True, "state": state}
        d = state.get("device_state_info", {})
        tele, wide = state.get("tele_camera_state_info", {}), state.get("wide_camera_state_info", {})
        mode = state.get("shooting_mode")
        summary = {
            "battery_pct": d.get("battery_info", {}).get("percentage"),
            "charging_state": d.get("charging_state", {}).get("state"),
            "storage_free_gb": d.get("storage_info", {}).get("available_size"),
            "storage_total_gb": d.get("storage_info", {}).get("total_size"),
            "body_temp_c": d.get("temperature", {}).get("temperature"),
            "tele_sensor_temp_c": tele.get("cmos_temperature", {}).get("temperature"),
            "wide_sensor_temp_c": wide.get("cmos_temperature", {}).get("temperature"),
            "shooting_mode": mode, "shooting_mode_name": SHOOTING_MODES.get(mode, f"mode {mode}"),
            "tele_focus_pos": state.get("focus_motor_state_info", {}).get("focus_position", {}).get("pos"),
            "wide_focus_pos": state.get("wide_focus_motor_state_info", {}).get("focus_position", {}).get("pos"),
            "we_hold_control": state.get("connection_state_info", {}).get("host_slave_mode", {}).get("lock"),
            "tele_fov_deg": [round(tele.get("h_fov", 0), 2), round(tele.get("v_fov", 0), 2)],
            "video": _stream_types(state),
        }
        motion = _compact(state.get("motion_motor_state_info") or {})
        if motion:
            summary["motors"] = motion
        return {"ok": True, "summary": summary}
    return op_()


# Shooting modes, per dwarf_utils' SHOOTING_MODE_* constants (field-checked on a Mini).
SHOOTING_MODES = {1: "photo", 2: "astro (deep sky)", 3: "solar system", 8: "sun", 9: "moon", 10: "planet"}


def _compact(d: Any) -> Any:
    """Drop empty/zero leaves so the state dump stays readable."""
    if isinstance(d, dict):
        out = {k: _compact(v) for k, v in d.items()}
        return {k: v for k, v in out.items() if v not in ({}, [], "", None, 0, 0.0, False)}
    if isinstance(d, list):
        return [x for x in (_compact(v) for v in d) if x not in ({}, [], "", None)]
    return d


def _album(media_type: int) -> list:
    data = http_post("/album/list/mediaInfos", {"mediaType": media_type, "pageIndex": 0, "pageSize": 0},
                     timeout=20)
    items = data.get("data") or []
    return sorted(items, key=lambda i: i.get("modificationTime", 0), reverse=True)


def cmd_sessions(a) -> dict:
    out = []
    for item in _album(4)[: a.limit]:
        d = item.get("astroImageDetails") or item.get("astroMultiImageDetails") or \
            item.get("astroMosaicImageDetails") or {}
        params = d.get("params") or {}
        out.append({
            "folder": item.get("fileName"), "target": d.get("target"),
            "camera": "wide" if "_WIDE_" in str(item.get("fileName")) else "tele",
            "restacked": item.get("astroSubType") == 2,
            "stacked": d.get("shotsStacked"), "taken": d.get("shotsToStack"),
            "total_exposure_s": d.get("totalExp"), "filter": params.get("filter"),
            "ra_hours": d.get("floatHourRa"), "dec_deg": d.get("floatDegreeDec"),
            "files": [f.get("path") for f in item.get("downloadInfos") or []],
        })
    return {"ok": True, "count": len(out), "sessions": out}


def _fetch(path: str, dest_dir: Path) -> Path:
    from urllib.parse import quote
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / Path(path).name
    if "stacked" in target.name and Path(path).parent.name:
        target = dest_dir / f"{Path(path).parent.name}_{Path(path).name}"
    url = f"http://{SETTINGS_NOW['ip']}{quote(path)}"
    with urllib.request.urlopen(url, timeout=120) as resp, open(target, "wb") as fh:
        while chunk := resp.read(1 << 20):
            fh.write(chunk)
    return target


def cmd_download(a) -> dict:
    dest = Path(a.to).expanduser() if a.to else DEFAULT_PICTURES
    paths: list[str] = []
    if a.latest_photo:
        photos = _album(1)
        if not photos:
            raise CliError("no photos on the SD card")
        paths = [photos[0]["downloadInfos"][0]["path"]]
    elif a.latest_stack:
        items = _album(4)
        if not items:
            raise CliError("no astro sessions on the SD card")
        files = [f.get("path") for f in items[0].get("downloadInfos") or []]
        paths = [p for p in files if a.all or p.endswith(".jpg")] or files[:1]
    elif a.path:
        paths = a.path
    else:
        raise CliError("give a PATH, --latest-photo or --latest-stack")
    saved = [str(_fetch(p, dest)) for p in paths]
    return {"ok": True, "saved": saved}


def cmd_end(a) -> dict:
    """End an observing session: stop stacking and tracking, optionally park."""
    async def op(link):
        astro = _pb("astro_pb2")
        stack = await link.request(11006, MOD_ASTRO, astro.ReqStopCaptureRawLiveStacking(), 10)
        goto = await link.request(11004, MOD_ASTRO, astro.ReqStopGoto(), 10)
        return {"stop_stacking": stack, "stop_tracking": goto}
    res = run_link(op)
    out = {"ok": True, **res}
    if a.park:
        out["park"] = cmd_motor_steps("park")(a)
    return out


def cmd_observe(a) -> dict:
    """Whole session: connect, astro mode, (home + focus + calibrate), GOTO, settings, stack."""
    steps: list[dict] = []

    def step(name: str, result: dict) -> dict:
        steps.append({"step": name, **{k: v for k, v in result.items() if k != "steps"}})
        print(f"== {name}: {'ok' if result.get('ok') else result.get('error', 'failed')}", file=sys.stderr,
              flush=True)
        return result

    def fail(msg: str) -> dict:
        return {"ok": False, "error": msg, "steps": steps}

    hit = _resolve_target(a)
    if hit.get("solar_index") == 9:
        raise CliError("Use `goto Sun --solar-filter` manually; observe won't point at the Sun.")
    where = _visible_or_refuse(hit, a.force)
    steps.append({"step": "target", "ok": True, **hit, **({"position_now": where} if where else {})})

    step("connect", cmd_connect(a))
    r = step("astro mode", cmd_mode(argparse.Namespace(which="astro")))
    if not r.get("ok"):
        return fail("could not enter astro mode")

    calibrate = a.calibrate
    if calibrate == "auto":
        # A GOTO tells us whether the mount is calibrated: try it first.
        g = step("goto (probe)", run_link(lambda link: _goto_on(link, hit, False, a.goto_timeout)))
        calibrate = "yes" if g.get("code") in (-11511, -11505) else "no"
        if not g.get("ok") and calibrate == "no":
            return fail(f"GOTO failed: {g.get('error')}")
    if calibrate == "yes":
        r = step("home", cmd_motor_steps("home")(a))
        if not r.get("ok"):
            return fail("homing failed")
        af = step("astro autofocus", cmd_autofocus(argparse.Namespace(astro=True, infinity=False, timeout=180)))
        if not af.get("ok"):
            step("infinity focus", cmd_autofocus(argparse.Namespace(astro=False, infinity=True, timeout=120)))
        # Astro Dwarf's calibration settings: 1 s, gain 80, Astro filter.
        step("calibration exposure", cmd_exposure(argparse.Namespace(value="1", camera="tele", astro=True)))
        step("calibration gain", cmd_gain(argparse.Namespace(value="80", camera="tele", astro=True)))
        step("calibration filter", cmd_filter(argparse.Namespace(value="astro", astro=True)))
        time.sleep(5)
        r = step("calibrate", cmd_calibrate(argparse.Namespace(timeout=a.calibrate_timeout, no_wait=False)))
        if not r.get("ok"):
            return fail(f"calibration failed: {r.get('error')}")
        g = step("goto", run_link(lambda link: _goto_on(link, hit, False, a.goto_timeout)))
        if not g.get("ok"):
            return fail(f"GOTO failed: {g.get('error')}")
    elif calibrate == "no" and a.calibrate == "no":
        g = step("goto", run_link(lambda link: _goto_on(link, hit, False, a.goto_timeout)))
        if not g.get("ok"):
            return fail(f"GOTO failed: {g.get('error')}" + (f" ({g['hint']})" if g.get("hint") else ""))

    if "solar_index" in hit:
        return {"ok": True, "steps": steps,
                "note": "Planet/Moon is centred and tracking; use `photo` (stacking is for deep-sky targets)."}

    step("exposure", cmd_exposure(argparse.Namespace(value=a.exposure, camera="tele", astro=True)))
    step("gain", cmd_gain(argparse.Namespace(value=str(a.gain), camera="tele", astro=True)))
    step("filter", cmd_filter(argparse.Namespace(value=a.filter, astro=True)))
    step("frame count", cmd_stack(argparse.Namespace(action="count", n=a.count)))
    time.sleep(a.settle)   # Astro Dwarf waits ~17 s after a GOTO before stacking
    r = step("stack", cmd_stack(argparse.Namespace(action="start", n=None, ir=FILTERS[a.filter] or 1,
                                                   minutes=a.minutes)))
    return {"ok": bool(r.get("ok")), "steps": steps,
            "stacking": {k: r.get(k) for k in ("finished", "taken", "stacked", "total", "state") if k in r},
            "next": "`watch --until stack-done` to follow, `download --latest-stack` when done, `end --park`."}


# --------------------------------------------------------------------------- open-sky finder
# Pitch moves are absolute (14001 RunTo on motor 2; 0 = lens straight down, 90 =
# horizon, 180 = straight up). The Mini's rotation has no home sensor, so turns
# are timed: 14000 run motor 1, sleep, 14002 stop. `measure-turn` learns the real
# rate and which way the wide image moves, and saves them in settings.

TURN_SPEED = 10.0          # ReqMotorRun speed (the firmware's gears: 0.1, 1, 5, 10, 30)
PITCH_LIMITS = (95.0, 178.0)        # sky-scan: sky only, clear of the horizon
POINT_LIMITS = (2.0, 182.0)         # point: the encoder's travel (0 folded shut, 183 home pose)


def _motor_code(reply: dict | None) -> int | None:
    if not reply:
        return None
    lib()
    from dwarf_python_api.proto import motor_control_pb2
    res = motor_control_pb2.ResMotor()
    with contextlib.suppress(Exception):
        res.ParseFromString(reply["data"])
        return res.code
    return reply.get("code")


async def _motor_req(link, cmd: int, msg, timeout: float = 10) -> int | None:
    before = len(link.replies.get(cmd, []))
    await link.send(cmd, 6, msg)
    got = await link.wait(lambda: len(link.replies.get(cmd, [])) > before, timeout)
    return _motor_code(link.replies[cmd][before]) if got else None


async def _motor_pos(link, mid: int) -> tuple[int | None, float | None]:
    lib()
    from dwarf_python_api.proto import motor_control_pb2
    req = motor_control_pb2.ReqMotorGetPosition()
    req.id = mid
    for _ in range(3):
        before = len(link.replies.get(14011, []))
        await link.send(14011, 6, req)
        if not await link.wait(lambda: len(link.replies.get(14011, [])) > before, 3):
            continue
        for rep in link.replies[14011][before:]:
            res = motor_control_pb2.ResMotorPosition()
            with contextlib.suppress(Exception):
                res.ParseFromString(rep["data"])
            if res.id == mid:
                return res.code, (res.position if res.code == 0 else None)
    return None, None


def pitch_to(target: float, timeout: float = 90) -> dict:
    """Absolute pitch move; resets pitch first if the motor is unhomed."""
    if not POINT_LIMITS[0] <= target <= POINT_LIMITS[1]:
        raise CliError(f"pitch {target} outside {POINT_LIMITS} (0 = down, 90 = horizon, 180 = up)")
    need_control_port()
    lib()
    from dwarf_python_api.proto import motor_control_pb2

    code, _ = run_link(lambda link: _motor_pos(link, 2))
    reset = False
    if code != 0:
        reset = True
        if call("motor_action", 6) is not True:
            return {"ok": False, "error": "pitch reset failed (see stderr log)"}

    async def op(link):
        msg = motor_control_pb2.ReqMotorRunTo()
        msg.id, msg.end_position, msg.speed = 2, float(target), 10.0
        msg.speed_ramping, msg.resolution_level = 100, 2
        rc = await _motor_req(link, 14001, msg, 15)
        deadline, last, still = time.monotonic() + timeout, None, 0
        while time.monotonic() < deadline:
            c, pos = await _motor_pos(link, 2)
            if pos is not None:
                if abs(pos - target) < 0.5:
                    return {"ok": True, "pitch": round(pos, 2), "reply": rc}
                still = still + 1 if last is not None and abs(pos - last) < 0.05 else 0
                if still >= 4:
                    return {"ok": abs(pos - target) < 2, "pitch": round(pos, 2), "reply": rc,
                            "note": "motor stopped short of the target"}
                last = pos
            await asyncio.sleep(0.5)
        return {"ok": False, "error": "pitch move timed out", "pitch": last, "reply": rc}

    import asyncio
    out = run_link(op)
    out["reset_first"] = reset
    return out


def turn_by(degrees: float, seconds: float | None = None) -> dict:
    """Timed relative rotation. Positive = the direction measure-turn calls positive."""
    if seconds is None and abs(degrees) < 0.3:
        return {"ok": True, "turned_deg": 0}
    need_control_port()
    lib()
    from dwarf_python_api.proto import motor_control_pb2
    rate = float(SETTINGS_NOW.get("turn_rate") or TURN_SPEED)
    lag = float(SETTINGS_NOW.get("turn_lag") or 0.0)
    fixed = seconds is not None
    if seconds is None:
        seconds = abs(degrees) / rate + lag
    if seconds > 60:
        raise CliError(f"turn of {degrees} deg would take {seconds:.0f}s; refusing (max 60 s)")

    async def op(link):
        import asyncio
        run = motor_control_pb2.ReqMotorRun()
        run.id, run.speed, run.direction = 1, TURN_SPEED, degrees > 0
        run.speed_ramping, run.resolution_level = 100, 3
        stop = motor_control_pb2.ReqMotorStop()
        stop.id = 1
        t0 = time.monotonic()
        rc = await _motor_req(link, 14000, run, 5)
        if rc not in (0, None):
            await _motor_req(link, 14002, stop, 5)
            return {"ok": False, "code": rc, "error": error_name(rc) or f"motor run refused ({rc})"}
        await asyncio.sleep(max(0.0, seconds - (time.monotonic() - t0)))
        sc = await _motor_req(link, 14002, stop, 5)
        await asyncio.sleep(0.8)          # let it coast to a stop
        return {"ok": sc in (0, None), "turned_deg": round(degrees, 1) if not fixed else None, "seconds": round(seconds, 2),
                "run_reply": rc, "stop_reply": sc,
                "rate_measured": bool(SETTINGS_NOW.get("turn_rate"))}
    return run_link(op)


def _wide_photo(dest: Path, name: str, timeout: float = 45) -> Path:
    """Take a wide photo and download it as dest/name.jpg."""
    photos = _album(1)
    before = photos[0]["downloadInfos"][0]["path"] if photos else None
    call("perform_takeWidePhoto")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.5)
        photos = _album(1)
        newest = photos[0]["downloadInfos"][0]["path"] if photos else None
        print(f"   waiting for photo: newest on card {Path(newest).name if newest else None}",
              file=sys.stderr, flush=True)
        if newest and newest != before and "WIDE" in newest.upper():
            got = _fetch(newest, dest)
            final = dest / f"{name}.jpg"
            got.replace(final)
            return final
    raise CliError("wide photo did not appear on the SD card")


def _wide_fov() -> tuple[float, float]:
    s = SETTINGS_NOW
    if s.get("wide_hfov") and s.get("wide_vfov"):
        return float(s["wide_hfov"]), float(s["wide_vfov"])
    return 42.65, 24.45            # Dwarf Mini wide camera, from `status`


def _refine_yaw(shots: list[dict], target_yaw: float, dest: Path, tries: int = 2) -> dict:
    """Photo-feedback correction after a timed turn (timed turns drift ~1% of travel).

    Matches a fresh wide photo against the sweep shot nearest the target, at the
    sweep pitch, to see where the head really points relative to the scene the
    patch was chosen from, then turns by the difference.
    """
    import skyfind
    hfov, _ = _wide_fov()
    deg_per_px = hfov / 640
    sign = 1 if SETTINGS_NOW.get("wide_flip_x") else -1    # scene dx per +1 deg yaw
    ref = min(shots, key=lambda s: abs(s["yaw"] - target_yaw))
    log = []
    for i in range(tries):
        photo = _wide_photo(dest, f"refine{i}")
        dx, dy, score = skyfind.measure_shift(ref["path"], photo)
        if score < 0.5:
            log.append({"match": score, "note": "no reliable match; kept dead-reckoned position"})
            break
        actual = ref["yaw"] + sign * dx * deg_per_px
        err = target_yaw - actual
        entry = {"match": score, "pointing_yaw": round(actual, 2), "error_deg": round(err, 2)}
        log.append(entry)
        if abs(err) < 1.0:
            break
        entry["correction"] = turn_by(err)
    return {"ok": True, "reference_shot": Path(ref["path"]).name, "iterations": log}


def cmd_point(a) -> dict:
    if a.pitch is None and a.turn is None:
        raise CliError("give --pitch DEG (0 down, 90 horizon, 180 up) and/or --turn DEG")
    out: dict = {"ok": True}
    if a.turn is not None:
        out["turn"] = turn_by(a.turn)
        out["ok"] &= out["turn"].get("ok", False)
    if a.pitch is not None:
        out["pitch"] = pitch_to(a.pitch)
        out["ok"] &= out["pitch"].get("ok", False)
    return out


def cmd_measure_turn(a) -> dict:
    """Learn the turn rate/lag and the wide camera's scale and orientation from photo shifts.

    Moves the head: pitch to --pitch, two timed turns (short, long), then +8 deg
    of pitch, with a wide photo before and after each. Pitch is encoder-exact,
    so the raise calibrates degrees per pixel; the two turns then give the rate
    and the start/stop lag of a timed turn. Point it at a scene with detail.
    """
    import skyfind
    dest = Path(a.out).expanduser() if a.out else STATE_DIR / "measure-turn"
    dest.mkdir(parents=True, exist_ok=True)
    p0 = pitch_to(a.pitch)
    if not p0.get("ok"):
        return {"ok": False, "error": "could not set pitch", "pitch": p0}
    T1, T2, RAISE = a.short, a.long, 8.0
    shots = [_wide_photo(dest, "a_start")]
    t1 = turn_by(1, seconds=T1)
    shots.append(_wide_photo(dest, "b_short_turn"))
    t2 = turn_by(1, seconds=T2)
    shots.append(_wide_photo(dest, "c_long_turn"))
    p1 = pitch_to(a.pitch + RAISE)
    shots.append(_wide_photo(dest, "d_raised"))
    width = 640
    s1 = skyfind.measure_shift(shots[0], shots[1], width)
    s2 = skyfind.measure_shift(shots[1], shots[2], width)
    s3 = skyfind.measure_shift(shots[2], shots[3], width)
    out = {"ok": True, "photos": [str(p) for p in shots],
           "matches": {"short_turn": s1[2], "long_turn": s2[2], "raise": s3[2]},
           "shifts_px": {"short_turn": s1[:2], "long_turn": s2[:2], "raise": s3[:2]},
           "turns": [t1, t2], "pitch_after": p1}
    if min(s1[2], s2[2], s3[2]) < 0.5 or abs(s3[1]) < 20:
        out.update(ok=False, error="shift measurement unreliable: point at something with detail "
                                   "(not blank sky or a plain wall) and run again")
        return out
    deg_per_px = RAISE / abs(s3[1])
    th1, th2 = abs(s1[0]) * deg_per_px, abs(s2[0]) * deg_per_px
    rate = (th2 - th1) / (T2 - T1)
    if rate <= 0:
        out.update(ok=False, error=f"inconsistent turns ({th1:.1f} deg in {T1}s, {th2:.1f} deg in {T2}s)")
        return out
    lag = T1 - th1 / rate
    flip_x = s1[0] > 0          # turning positive moved the scene right: image x runs against yaw
    flip_y = s3[1] < 0          # raising should move the scene down when the image is upright
    hfov = deg_per_px * width
    vfov = hfov * 9 / 16
    out.update(short_turn_deg=round(th1, 2), long_turn_deg=round(th2, 2),
               turn_rate_deg_per_s=round(rate, 3), turn_lag_s=round(lag, 3),
               wide_hfov=round(hfov, 2), wide_vfov=round(vfov, 2),
               wide_flip_x=flip_x, wide_flip_y=flip_y)
    if a.save:
        st = load_settings()
        st.update(turn_rate=round(rate, 3), turn_lag=round(lag, 3), wide_hfov=round(hfov, 2),
                  wide_vfov=round(vfov, 2), wide_flip_x=flip_x, wide_flip_y=flip_y)
        save_settings(st)
        SETTINGS_NOW.update(st)
    out["saved"] = bool(a.save)
    return out


def cmd_sky_scan(a) -> dict:
    """Start up, raise to --pitch, sweep wide photos, pick the largest open patch, go there, calibrate."""
    import skyfind
    import sky as skymod
    from datetime import datetime, timezone as tz
    steps: list[dict] = []

    def step(name, res):
        steps.append({"step": name, **res})
        print(f"== {name}: {'ok' if res.get('ok') else res.get('error', 'failed')}", file=sys.stderr, flush=True)
        return res

    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = (Path(a.out).expanduser() if a.out else DEFAULT_PICTURES / "sky-scan") / stamp
    dest.mkdir(parents=True, exist_ok=True)
    hfov, vfov = _wide_fov()
    flip_x = bool(SETTINGS_NOW.get("wide_flip_x", False))
    flip_y = bool(SETTINGS_NOW.get("wide_flip_y", False))

    sun_alt = None
    if SETTINGS_NOW.get("latitude") is not None:
        now = datetime.now(tz.utc)
        sun_alt = skymod.alt_az(*skymod.sun_radec(now), float(SETTINGS_NOW["latitude"]),
                                float(SETTINGS_NOW["longitude"]), now)[0]

    if not a.no_connect:
        step("connect", cmd_connect(a))
    step("photo mode", cmd_mode(argparse.Namespace(which="photo")))
    if a.wide_exposure:
        step("wide exposure", cmd_exposure(argparse.Namespace(value=a.wide_exposure, camera="wide", astro=False)))
    if a.wide_gain:
        step("wide gain", cmd_gain(argparse.Namespace(value=a.wide_gain, camera="wide", astro=False)))

    r = step(f"pitch to {a.pitch}", pitch_to(a.pitch))
    if not r.get("ok"):
        return {"ok": False, "error": "could not raise the scope", "steps": steps}

    n = a.shots or max(1, math.ceil(a.span / a.step))
    shots, yaw = [], 0.0
    for i in range(n):
        if i:
            r = step(f"turn {a.step:+g}", turn_by(a.step))
            if not r.get("ok"):
                break                       # rotation limit or refusal: analyse what we have
            yaw += a.step
        time.sleep(a.settle)
        path = _wide_photo(dest, f"shot{i:02d}_yaw{yaw:+04.0f}")
        shots.append({"path": str(path), "yaw": yaw, "pitch": a.pitch})
        print(f"   photo {i + 1}/{n} at yaw {yaw:+.0f}: {path.name}", file=sys.stderr, flush=True)

    day = (sun_alt > -6) if sun_alt is not None else None
    for s in shots:
        m = skyfind.sky_mask(s["path"], day=day)
        s.update(mask=m["mask"], sky_fraction=m["sky_fraction"], day=m["day"])
    target = skyfind.choose_target(shots, hfov, vfov, flip_x, flip_y, min_deg=a.min_patch)
    strip = skyfind.render(shots, target, dest / "sweep.jpg", hfov, flip_x, flip_y)
    summary = {k: v for k, v in target.items() if not k.startswith("_")}
    result = {"steps": steps, "photos": [s["path"] for s in shots], "sweep_image": str(strip),
              "per_shot_sky": [{"yaw": s["yaw"], "sky_fraction": s["sky_fraction"]} for s in shots],
              "target": summary, "sun_alt_deg": None if sun_alt is None else round(sun_alt, 1),
              "orientation_measured": "turn_rate" in SETTINGS_NOW}
    (dest / "scan.json").write_text(json.dumps(result, indent=1, default=str))

    if not target.get("found"):
        return {"ok": False, "error": f"no open patch of at least {a.min_patch} deg found; "
                                      "look at sweep_image", **result}
    goal_pitch = min(max(target["pitch"], PITCH_LIMITS[0]), PITCH_LIMITS[1])
    if a.no_move:
        return {"ok": True, **result, "note": "--no-move: scope left at the last shot"}
    r = step(f"turn to patch ({target['yaw'] - yaw:+.1f} deg)", turn_by(target["yaw"] - yaw))
    if not r.get("ok"):
        return {"ok": False, "error": "turn to the open patch failed", **result}
    if not a.no_refine:
        r = step("refine aim from photo", _refine_yaw(shots, target["yaw"], dest))
        result["refine"] = r
    r = step(f"pitch to {goal_pitch}", pitch_to(goal_pitch))
    if not r.get("ok"):
        return {"ok": False, "error": "pitch to the open patch failed", **result}

    if a.no_calibrate:
        return {"ok": True, **result}
    if sun_alt is not None and sun_alt > -12 and not a.force_calibrate:
        return {"ok": True, **result,
                "note": f"Sun at {sun_alt:.0f}°: too bright to plate-solve, skipped calibration "
                        "(--force-calibrate to try anyway)."}
    step("astro mode", cmd_mode(argparse.Namespace(which="astro")))
    step("calibration exposure", cmd_exposure(argparse.Namespace(value="1", camera="tele", astro=True)))
    step("calibration gain", cmd_gain(argparse.Namespace(value="80", camera="tele", astro=True)))
    step("calibration filter", cmd_filter(argparse.Namespace(value="astro", astro=True)))
    time.sleep(5)
    r = step("calibrate", cmd_calibrate(argparse.Namespace(timeout=a.calibrate_timeout, no_wait=False)))
    return {"ok": bool(r.get("ok")), **result, "calibration": r}


def cmd_move(a) -> dict:
    need_control_port()
    if not 0 < a.speed <= 1:
        raise CliError("--speed must be in (0, 1]")
    if not 0 < a.seconds <= 10:
        raise CliError("--seconds must be in (0, 10]")
    # The firmware treats the joystick like a held stick: it stops the motors
    # unless 14006 keeps arriving, and the library opens a fresh connection with
    # a 1 s wait per command. So hold one socket and repeat the vector every
    # 0.1 s, the way the official app holds its virtual joystick.
    import asyncio
    lib()  # makes the proto modules importable with config in place
    from dwarf_python_api.proto import base_pb2, motor_control_pb2
    import websockets.client

    def packet(cmd: int, body) -> bytes:
        pkt = base_pb2.WsPacket()
        pkt.major_version, pkt.minor_version, pkt.device_id = 1, 20, 4
        pkt.module_id, pkt.cmd, pkt.type = 6, cmd, 0
        pkt.client_id = "0000DAF2-0000-1000-8000-00805F9B34FB"
        pkt.data = body.SerializeToString()
        return pkt.SerializeToString()

    vec = motor_control_pb2.ReqMotorServiceJoystick()
    vec.vector_angle, vec.vector_length = float(a.angle), float(a.speed)
    stop = packet(14008, motor_control_pb2.ReqMotorServiceJoystickStop())

    async def hold() -> int:
        sent = 0
        uri = f"ws://{SETTINGS_NOW['ip']}:9900"
        async with websockets.client.connect(uri, ping_interval=None) as ws:
            try:
                deadline = time.monotonic() + a.seconds
                while time.monotonic() < deadline:
                    await ws.send(packet(14006, vec))
                    sent += 1
                    await asyncio.sleep(0.1)
            finally:
                await ws.send(stop)
                await asyncio.sleep(0.3)
        return sent

    sent = asyncio.run(hold())
    return {"ok": sent > 0, "angle": a.angle, "speed": a.speed, "seconds": a.seconds,
            "vectors_sent": sent, "stopped": True,
            "note": "Joystick stop unhomes the mount: calibrate again before a GOTO."}


def cmd_position(a) -> dict:
    """Read both motor encoders (14011). Read-only; nothing moves."""
    need_control_port()
    import asyncio
    lib()
    from dwarf_python_api.proto import base_pb2, motor_control_pb2
    import websockets.client

    names = {1: "yaw (rotation)", 2: "pitch (tilt)"}

    async def read() -> dict:
        out: dict[int, dict] = {}
        async with websockets.client.connect(f"ws://{SETTINGS_NOW['ip']}:9900", ping_interval=None) as ws:
            for mid in (1, 2):
                req = motor_control_pb2.ReqMotorGetPosition()
                req.id = mid
                pkt = base_pb2.WsPacket()
                pkt.major_version, pkt.minor_version, pkt.device_id = 1, 20, 4
                pkt.module_id, pkt.cmd, pkt.type = 6, 14011, 0
                pkt.client_id = "0000DAF2-0000-1000-8000-00805F9B34FB"
                pkt.data = req.SerializeToString()
                await ws.send(pkt.SerializeToString())
            deadline = time.monotonic() + 3
            while len(out) < 2 and time.monotonic() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if isinstance(raw, str):
                    continue
                pkt = base_pb2.WsPacket()
                pkt.ParseFromString(raw)
                if pkt.cmd != 14011:
                    continue
                res = motor_control_pb2.ResMotorPosition()
                res.ParseFromString(pkt.data)
                entry = {"motor": names.get(res.id, res.id), "code": res.code}
                if res.code == 0:
                    entry["degrees"] = res.position
                elif res.code == -14520:
                    entry["status"] = "unhomed (CODE_STEP_MOTOR_NEED_RESET): position unknown"
                out[res.id] = entry
        return out

    motors = asyncio.run(read())
    if SETTINGS_NOW["model"] == "mini":
        # Mini rotation has no home sensor: it reports NEED_RESET even when
        # everything is fine, so only pitch decides.
        homed = motors.get(2, {}).get("code") == 0
        if 1 in motors and motors[1]["code"] == -14520:
            motors[1]["status"] = "no home sensor on the Mini: rotation angle is never reported"
    else:
        homed = bool(motors) and all(m["code"] == 0 for m in motors.values())
    result = {"ok": len(motors) == 2, "homed": homed, "motors": list(motors.values())}
    if motors and not homed:
        result["note"] = ("A joystick stop or power-on leaves the steppers unhomed. "
                          "`home` (or calibrate / a GOTO) re-homes them; that moves the head.")
    return result


# motor_action() step lists, per model (same steps as Astro Dwarf's polar_position).
# 5 = reset rotation, 6 = reset pitch (home switch); 2/9 rotation and 3/7/11 pitch
# to the home pose; 1/12 pitch to the closed-barrel (lens down) position.
# The Mini's rotation has no home sensor, so only its pitch is homed.
MOTOR_STEPS = {
    "home": {"mini": [(6, "reset pitch"), (11, "pitch to home pose (183 deg)")],
             "dwarf3": [(5, "reset rotation"), (6, "reset pitch"), (9, "rotation to home pose"),
                        (7, "pitch to home pose")],
             "dwarf2": [(5, "reset rotation"), (6, "reset pitch"), (2, "rotation to home pose"),
                        (3, "pitch to home pose")]},
    "park": {"mini": [(6, "reset pitch"), (1, "pitch to closed barrel (0 deg)")],
             "dwarf3": [(6, "reset pitch"), (1, "pitch to closed barrel (0 deg)")],
             "dwarf2": [(6, "reset pitch"), (12, "pitch to closed barrel (317 deg)")]},
}


def cmd_motor_steps(which: str):
    def run(a) -> dict:
        need_control_port()
        steps = []
        for action, label in MOTOR_STEPS[which][SETTINGS_NOW["model"]]:
            r = call("motor_action", action)
            steps.append({"action": action, "step": label, "ok": r is True})
            if r is not True:
                return {"ok": False, "steps": steps, "error": f"{label} failed (see stderr log)"}
        return {"ok": True, "steps": steps,
                "note": "Pitch is homed; `position` should now report it."}
    return run


def cmd_light(a) -> dict:
    need_control_port()
    fn = {("rgb", "on"): "perform_powerOpenRGB", ("rgb", "off"): "perform_powerCloseRGB",
          ("indicator", "on"): "perform_powerIndOn", ("indicator", "off"): "perform_powerIndOff"}
    r = call(fn[(a.which, a.state)])
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_album(a) -> dict:
    data = http_post("/album/list/mediaInfos",
                     {"mediaType": a.media_type, "pageIndex": 0, "pageSize": 0}, timeout=20)
    items = data.get("data") or []
    if a.limit:
        items = items[: a.limit]
    return {"ok": data.get("code", 0) == 0, "count": len(items), "items": items}


def cmd_power(a) -> dict:
    if not a.yes:
        raise CliError(f"{a.action} needs --yes (the telescope will drop the connection)")
    need_control_port()
    r = call("perform_reboot" if a.action == "reboot" else "perform_powerdown")
    return {"ok": ok_from(r) or r is None, "result": jsonable(r)}


def cmd_wifi(a) -> dict:
    """Bluetooth: tell the telescope to join a home Wi-Fi network (STA mode).

    Talks GATT directly with bleak, like Astro Dwarf's device worker, instead
    of dwarf_ble_connect.connect_direct_bluetooth: that module imports tkinter
    and Windows-only bleak code, so it fails on macOS and Linux.
    """
    import asyncio
    lib()  # makes the library importable with config in place
    with contextlib.redirect_stdout(sys.stderr):
        from bleak import BleakClient, BleakScanner
        from dwarf_ble_connect.lib.dwarf_lib_ble import DWARF_CHARACTERISTIC_UUID
        from dwarf_ble_connect.lib.dwarf_protocol_ble import (
            analyze_packet_ble, get_wifi_config_message, set_wifi_STA_message)
    psd = a.ble_password or SETTINGS_NOW.get("ble_password") or "DWARF_12345678"

    async def run() -> dict:
        devices = await BleakScanner.discover(timeout=10)
        dwarfs = [d for d in devices if d.name and d.name.startswith("DWARF")]
        if a.select:
            dwarfs = [d for d in dwarfs if d.name == a.select]
        if not dwarfs:
            raise CliError("No DWARF telescope found over Bluetooth. Is the Mac's Bluetooth on, "
                           "and does the terminal app have Bluetooth permission?")
        if len(dwarfs) > 1:
            raise CliError("Several telescopes nearby; pass --select with one of: "
                           + ", ".join(d.name for d in dwarfs))
        dev = dwarfs[0]
        replies: dict = {}
        wanted = {"cmd": 1}
        ready = asyncio.Event()

        def on_notify(_sender, data) -> None:
            with contextlib.redirect_stdout(sys.stderr):
                parsed = analyze_packet_ble(data)
            if parsed and parsed.get("cmd") == wanted["cmd"]:
                replies[parsed["cmd"]] = parsed
                ready.set()

        async def ask(payload: bytes, cmd: int, timeout: float) -> dict:
            wanted["cmd"] = cmd
            ready.clear()
            await client.write_gatt_char(DWARF_CHARACTERISTIC_UUID, payload)
            await asyncio.wait_for(ready.wait(), timeout)
            return replies.get(cmd) or {}

        client = BleakClient(dev, timeout=15)
        await client.connect()
        try:
            await client.start_notify(DWARF_CHARACTERISTIC_UUID, on_notify)
            with contextlib.redirect_stdout(sys.stderr):
                cfg_msg = get_wifi_config_message(psd)
                sta_msg = set_wifi_STA_message(1, psd, a.ssid, a.pwd)
            cfg = await ask(cfg_msg, 1, 8)
            if cfg.get("code") == -1:
                raise CliError("Bluetooth password rejected (factory default is DWARF_12345678).")
            try:
                sta = await ask(sta_msg, 3, 25)
            except asyncio.TimeoutError:
                sta = {}
        finally:
            await client.disconnect()
        return {"device": dev.name, "before": {"wifi_mode": cfg.get("wifi_mode"),
                "ssid": cfg.get("ssid"), "ip": cfg.get("ip")}, "sta": sta}

    res = asyncio.run(run())
    sta = res.pop("sta")
    new_ip = str(sta.get("ip") or "")
    ok = sta.get("code") == 0 and bool(new_ip)
    if ok and not a.keep_ip:
        s = load_settings()
        s["ip"] = new_ip
        save_settings(s)
    out = {"ok": ok, **res, "ssid": a.ssid, "ip": new_ip or None}
    if ok:
        out["note"] = (f"The telescope joined {a.ssid} at {new_ip}; settings updated. "
                       f"Put this computer on {a.ssid} too to reach it.")
    else:
        out["error"] = str(sta.get("error") or f"No join reply from the telescope (reply: {sta or 'none'})")
        if not sta:
            out["note"] = (f"The telescope often joins {a.ssid} and drops its hotspot and Bluetooth "
                           f"before replying. Put this computer on {a.ssid} and run `find`.")
    return out


def cmd_find(a) -> dict:
    """Scan this computer's /24 networks for a telescope (port 9900 + deviceInfo)."""
    import concurrent.futures as cf
    import subprocess
    nets = set()
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True).stdout
    except OSError:
        out = ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "inet" and not parts[1].startswith("127."):
            nets.add(parts[1].rsplit(".", 1)[0])
    if a.subnet:
        nets = {a.subnet.rsplit(".", 1)[0] if a.subnet.count(".") == 3 else a.subnet}
    if not nets:
        raise CliError("No IPv4 network found; pass --subnet 192.168.1")

    def probe(ip: str):
        try:
            socket.create_connection((ip, 9900), timeout=0.6).close()
        except OSError:
            return None
        try:
            req = urllib.request.Request(f"http://{ip}:8082/deviceInfo", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=4) as r:
                d = json.loads(r.read().decode("utf-8", "replace")).get("data", {})
        except Exception:
            d = {}
        return {"ip": ip, "deviceName": d.get("deviceName"), "staWifiName": d.get("staWifiName")}

    ips = [f"{n}.{i}" for n in sorted(nets) for i in range(1, 255)]
    with cf.ThreadPoolExecutor(128) as ex:
        found = [r for r in ex.map(probe, ips) if r]
    if len(found) == 1 and a.save:
        s = load_settings()
        s["ip"] = found[0]["ip"]
        save_settings(s)
    return {"ok": bool(found), "scanned": sorted(nets), "telescopes": found,
            "saved": bool(len(found) == 1 and a.save)}


def cmd_functions(a) -> dict:
    out = []
    for name, fn in inspect.getmembers(lib(), inspect.isfunction):
        if fn.__module__ != lib().__name__:
            continue
        if not name.startswith(("perform_", "start_", "stop_", "read_", "set_")):
            continue
        if a.grep and a.grep.lower() not in name.lower():
            continue
        doc = (inspect.getdoc(fn) or "").strip().splitlines()
        out.append({"name": name, "signature": str(inspect.signature(fn)),
                    "doc": doc[0] if doc else ""})
    return {"ok": True, "count": len(out), "functions": out}


def cmd_call(a) -> dict:
    need_control_port()
    args = [_literal(x) for x in a.args]
    kwargs = {}
    for kv in a.kw or []:
        k, _, v = kv.partition("=")
        kwargs[k] = _literal(v)
    r = call(a.function, *args, **kwargs)
    return {"ok": ok_from(r) or (r is not None and not isinstance(r, (bool, int))),
            "result": jsonable(r)}


def _is_float(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _literal(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


# --------------------------------------------------------------------------- argument parsing

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dwarf", description=__doc__.split("\n\n")[0])
    p.add_argument("--ip", dest="ip_override", help="override the saved telescope IP for this run")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("setup", help="save IP, model, location, Bluetooth password")
    s.add_argument("--ip")
    s.add_argument("--model", choices=sorted(MODELS))
    s.add_argument("--lat", dest="latitude", type=float)
    s.add_argument("--lon", dest="longitude", type=float)
    s.add_argument("--tz", dest="timezone", help="IANA name, e.g. America/New_York")
    s.add_argument("--ble-password", dest="ble_password")
    s.add_argument("--timeout", type=int, help="seconds to wait for a reply (default 60)")
    s.set_defaults(fn=cmd_setup)

    sub.add_parser("show", help="print saved settings").set_defaults(fn=cmd_show)
    sub.add_parser("ping", help="check which telescope ports answer").set_defaults(fn=cmd_ping)
    sub.add_parser("info", help="device identity over HTTP (passwords redacted)").set_defaults(fn=cmd_info)
    sub.add_parser("connect", help="host lock + sync time, timezone, location").set_defaults(fn=cmd_connect)
    s = sub.add_parser("status", help="decoded device state: mode, cameras, motors, battery")
    s.add_argument("--full", action="store_true", help="include empty/zero fields")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("lookup", help="resolve a target name; altitude now and best time tonight")
    s.add_argument("name", nargs="+")
    s.set_defaults(fn=cmd_lookup)
    sub.add_parser("position", help="motor angles from the encoders (read-only)").set_defaults(fn=cmd_position)
    sub.add_parser("home", help="home the motors and go to the home pose (do before calibrate)").set_defaults(fn=cmd_motor_steps("home"))
    sub.add_parser("park", help="home pitch and fold the barrel, lens straight down").set_defaults(fn=cmd_motor_steps("park"))

    s = sub.add_parser("params", help="live camera parameters for a shooting mode")
    s.add_argument("--mode", type=int, default=1, help="1 = normal photo, 2 = astro/DSO")
    s.set_defaults(fn=cmd_params)

    s = sub.add_parser("mode", help="enter a shooting mode")
    s.add_argument("which", choices=["photo", "astro"])
    s.set_defaults(fn=cmd_mode)

    for name, fn, helptext in (("exposure", cmd_exposure, "exposure by name, e.g. 15, 1/30"),
                               ("gain", cmd_gain, "gain as displayed, e.g. 60")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("value")
        s.add_argument("--camera", choices=["tele", "wide"], default="tele")
        s.add_argument("--astro", action="store_true", help="set the astro (DSO) value")
        s.set_defaults(fn=fn)

    s = sub.add_parser("filter", help="IR filter: vis, astro, duo (or 0/1/2)")
    s.add_argument("value")
    s.add_argument("--astro", action="store_true", help="astro-mode filter (only astro/duo apply)")
    s.set_defaults(fn=cmd_filter)

    s = sub.add_parser("photo", help="take one photo")
    s.add_argument("--wide", action="store_true")
    s.set_defaults(fn=cmd_photo)

    def target_args(s):
        s.add_argument("target", nargs="?", help="name: M42, Orion Nebula, NGC 7000, Jupiter, Moon...")
        s.add_argument("--ra", help="instead of a name: hours, decimal or hh:mm:ss")
        s.add_argument("--dec", help="degrees, decimal or +dd:mm:ss")
        s.add_argument("--name", help="label for the session (default: the resolved name)")
        s.add_argument("--force", action="store_true", help="allow targets below 10 deg altitude")

    s = sub.add_parser("goto", help="GOTO a target and wait until it is tracking (needs calibration)")
    target_args(s)
    s.add_argument("--goto-only", action="store_true", help="slew without starting tracking")
    s.add_argument("--solar-filter", action="store_true", help="required for the Sun")
    s.add_argument("--timeout", type=float, default=240)
    s.set_defaults(fn=cmd_goto)

    s = sub.add_parser("goto-solar", help="same as `goto <planet|moon|sun>`")
    target_args(s)
    s.add_argument("--goto-only", action="store_true")
    s.add_argument("--solar-filter", action="store_true")
    s.add_argument("--timeout", type=float, default=240)
    s.set_defaults(fn=cmd_goto)

    sub.add_parser("stop-goto", help="stop slewing / tracking").set_defaults(fn=cmd_simple("perform_stop_goto"))
    s = sub.add_parser("calibrate", help="plate-solve calibration from `home`; waits for the result")
    s.add_argument("--timeout", type=float, default=300)
    s.add_argument("--no-wait", action="store_true")
    s.set_defaults(fn=cmd_calibrate)
    sub.add_parser("stop-calibrate").set_defaults(fn=cmd_simple("perform_stop_calibration"))
    sub.add_parser("polar-align").set_defaults(fn=cmd_simple("start_polar_align"))
    sub.add_parser("stop-polar-align").set_defaults(fn=cmd_simple("stop_polar_align"))

    s = sub.add_parser("autofocus", help="photo autofocus, or --astro (on stars) / --infinity; waits")
    s.add_argument("--astro", action="store_true", help="slow astro autofocus on stars")
    s.add_argument("--infinity", action="store_true", help="fast focus to infinity (after one --astro)")
    s.add_argument("--timeout", type=float, default=180)
    s.set_defaults(fn=cmd_autofocus)
    sub.add_parser("stop-autofocus").set_defaults(fn=cmd_simple("perform_stop_autofocus"))

    s = sub.add_parser("stack", help="astro stacking: count N | start [--minutes M] | stop")
    s.add_argument("action", choices=["start", "stop", "count"])
    s.add_argument("n", nargs="?", type=int)
    s.add_argument("--ir", type=int, default=1, choices=[1, 2], help="1 astro, 2 duo-band")
    s.add_argument("--minutes", type=float, default=0, help="follow progress this long (0 = return at once)")
    s.set_defaults(fn=cmd_stack)

    s = sub.add_parser("watch", help="follow telescope notifications, then summarize")
    s.add_argument("--seconds", type=float, default=30)
    s.add_argument("--until", choices=["stack-done", "tracking", "calibrated"])
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("observe", help="whole session: astro mode, calibrate if needed, GOTO, stack")
    target_args(s)
    s.add_argument("--exposure", default="15", help="seconds per frame (default 15)")
    s.add_argument("--gain", type=int, default=80)
    s.add_argument("--filter", choices=["astro", "duo"], default="astro")
    s.add_argument("--count", type=int, default=100, help="frames to stack")
    s.add_argument("--calibrate", choices=["auto", "yes", "no"], default="auto")
    s.add_argument("--minutes", type=float, default=0, help="follow stacking this long")
    s.add_argument("--settle", type=float, default=15, help="seconds between GOTO and stacking")
    s.add_argument("--goto-timeout", type=float, default=240)
    s.add_argument("--calibrate-timeout", type=float, default=300)
    s.set_defaults(fn=cmd_observe)

    s = sub.add_parser("end", help="stop stacking and tracking; --park folds the scope")
    s.add_argument("--park", action="store_true")
    s.set_defaults(fn=cmd_end)

    s = sub.add_parser("point", help="absolute pitch (0 down, 90 horizon, 180 up) and/or timed turn")
    s.add_argument("--pitch", type=float)
    s.add_argument("--turn", type=float, help="relative rotation in degrees (+/-)")
    s.set_defaults(fn=cmd_point)

    s = sub.add_parser("measure-turn", help="learn turn rate + wide image orientation (moves the head)")
    s.add_argument("--pitch", type=float, default=120)
    s.add_argument("--short", type=float, default=1.2, help="seconds of the short turn")
    s.add_argument("--long", type=float, default=2.8, help="seconds of the long turn")
    s.add_argument("--no-save", dest="save", action="store_false")
    s.add_argument("--out")
    s.set_defaults(fn=cmd_measure_turn)

    s = sub.add_parser("sky-scan", help="raise, sweep wide photos, go to the largest open sky, calibrate")
    s.add_argument("--pitch", type=float, default=135, help="0 down, 90 horizon, 180 up (default 135)")
    s.add_argument("--span", type=float, default=360, help="degrees of rotation to cover")
    s.add_argument("--step", type=float, default=36, help="degrees between shots (wide FOV is ~43)")
    s.add_argument("--shots", type=int, help="override the shot count")
    s.add_argument("--settle", type=float, default=1.5)
    s.add_argument("--min-patch", type=float, default=8, help="smallest acceptable patch, degrees")
    s.add_argument("--wide-exposure", help="e.g. 1 at night (default: camera's current)")
    s.add_argument("--wide-gain")
    s.add_argument("--no-connect", action="store_true")
    s.add_argument("--no-move", action="store_true", help="only scan and report")
    s.add_argument("--no-refine", action="store_true", help="skip the photo-feedback aim correction")
    s.add_argument("--no-calibrate", action="store_true")
    s.add_argument("--force-calibrate", action="store_true", help="calibrate even if the Sun is up")
    s.add_argument("--calibrate-timeout", type=float, default=300)
    s.add_argument("--out", help="folder for the photos (default ~/Pictures/DWARF/sky-scan)")
    s.set_defaults(fn=cmd_sky_scan)

    s = sub.add_parser("move", help="nudge the mount with the joystick, then stop")
    s.add_argument("--angle", type=float, required=True, help="degrees 0-360")
    s.add_argument("--speed", type=float, default=0.5, help="0-1")
    s.add_argument("--seconds", type=float, default=1.0)
    s.set_defaults(fn=cmd_move)

    s = sub.add_parser("light", help="rgb|indicator on|off")
    s.add_argument("which", choices=["rgb", "indicator"])
    s.add_argument("state", choices=["on", "off"])
    s.set_defaults(fn=cmd_light)

    s = sub.add_parser("stream", help="live view from the tele or wide camera in a video window")
    s.add_argument("--type", choices=["tele", "wide"], default="tele")
    s.add_argument("--stacking", action="store_true",
                   help="Dwarf 3/Mini during stacking: the tele HTTP preview (RTSP stops then)")
    s.add_argument("--url-only", action="store_true", help="print the URL, don't open a player")
    s.add_argument("--wait", action="store_true", help="block until the player window closes")
    s.add_argument("--start", action="store_true",
                   help="switch to photo mode to start video even from another mode")
    s.set_defaults(fn=cmd_stream)

    s = sub.add_parser("album", help="list media on the telescope (HTTP)")
    s.add_argument("--media-type", type=int, default=1,
                   help="1 photos, 4 astro sessions, 6 tele astro, 7 restacked")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_album)

    s = sub.add_parser("sessions", help="astro sessions on the SD card, newest first")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_sessions)

    s = sub.add_parser("download", help="copy files from the telescope (default ~/Pictures/DWARF)")
    s.add_argument("path", nargs="*", help="paths as shown by `album` / `sessions`")
    s.add_argument("--latest-photo", action="store_true")
    s.add_argument("--latest-stack", action="store_true", help="newest astro session's stacked JPG")
    s.add_argument("--all", action="store_true", help="with --latest-stack: every file (incl. 16-bit)")
    s.add_argument("--to", help="destination folder")
    s.set_defaults(fn=cmd_download)

    for action in ("reboot", "poweroff"):
        s = sub.add_parser(action)
        s.add_argument("--yes", action="store_true")
        s.set_defaults(fn=cmd_power, action=action)

    s = sub.add_parser("wifi", help="Bluetooth: join the telescope to a home Wi-Fi network")
    s.add_argument("--ssid", required=True)
    s.add_argument("--pwd", required=True)
    s.add_argument("--ble-password", dest="ble_password")
    s.add_argument("--select", help="exact device name if several are nearby")
    s.add_argument("--keep-ip", action="store_true", help="do not save the new IP")
    s.set_defaults(fn=cmd_wifi)

    s = sub.add_parser("find", help="scan the local network for telescopes")
    s.add_argument("--subnet", help="e.g. 192.168.1 (default: this computer's networks)")
    s.add_argument("--save", action="store_true", help="save the IP if exactly one is found")
    s.set_defaults(fn=cmd_find)

    s = sub.add_parser("functions", help="list dwarf_utils functions (for `call`)")
    s.add_argument("--grep")
    s.set_defaults(fn=cmd_functions)

    s = sub.add_parser("call", help="call any dwarf_utils function by name")
    s.add_argument("function")
    s.add_argument("args", nargs="*", help="positional args, parsed as JSON when possible")
    s.add_argument("--kw", action="append", help="keyword arg name=value (repeatable)")
    s.set_defaults(fn=cmd_call)
    return p


SETTINGS_NOW: dict[str, Any] = {}


def main(argv: list[str] | None = None) -> int:
    global SETTINGS_NOW
    args = build_parser().parse_args(argv)
    SETTINGS_NOW = load_settings()
    if args.ip_override:
        SETTINGS_NOW["ip"] = args.ip_override
    try:
        out = args.fn(args)
    except CliError as exc:
        out = {"ok": False, "error": str(exc)}
    except Exception as exc:  # report library failures as JSON too
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    out = {"command": args.command, **out}
    sys.stdout.write(json.dumps(out, indent=2, default=repr, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    # The library leaves websocket threads running; don't hang on exit.
    os._exit(0 if out.get("ok") else 1)


if __name__ == "__main__":
    main()
