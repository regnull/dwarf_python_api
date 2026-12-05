"""One websocket to the telescope: send commands, read replies, follow notifications.

The library opens a fresh connection per command and drops the notifications
that report progress (calibration, GOTO, tracking, stacking). Long operations
need them, so this module keeps a single socket open, sends raw WsPackets on
it (the way Astro Dwarf's device worker does) and decodes what comes back.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from typing import Any, Callable

CLIENT_ID = "0000DAF2-0000-1000-8000-00805F9B34FB"

# Module ids (protocol.proto)
MOD_CAMERA_TELE, MOD_CAMERA_WIDE, MOD_ASTRO, MOD_SYSTEM = 1, 2, 3, 4
MOD_MOTOR, MOD_FOCUS, MOD_DEVICE_CONFIG = 6, 8, 14

# notification cmd -> (proto module, message class, short name)
NOTIFY = {
    15201: ("base", "ComResWithInt", "battery"),
    15203: ("notify", "StorageInfo", "storage"),
    15208: ("notify", "CaptureRawState", "stacking"),
    15209: ("notify", "ProgressCaptureRawLiveStacking", "stack_progress"),
    15210: ("notify", "AstroCalibrationState", "calibration"),
    15211: ("notify", "AstroGotoState", "goto"),
    15212: ("notify", "AstroTrackingState", "tracking"),
    15236: ("notify", "CaptureRawState", "stacking_wide"),
    15237: ("notify", "ProgressCaptureRawLiveStacking", "stack_progress_wide"),
    15241: ("notify", "LongExpPhotoProgress", "exposure"),
    15243: ("notify", "Temperature", "temperature"),
    15256: ("notify", "CalibrationResult", "calibration_result"),
    15257: ("notify", "FocusPosition", "focus_position"),
    15273: ("notify", "PhotoState", "photo"),
    15278: ("notify", "AstroAutoFocusState", "autofocus"),
    15280: ("notify", "AstroAutoFocusFastState", "autofocus_fast"),
    15288: ("notify", "LongExpPhotoProgress", "exposure"),
}

# Firmware states. Notifications report enum names; these are the endings.
RUNNING = ("RUNNING", "PLATE_SOLVING")
FINISHED = ("IDLE", "STOPPED")


def _protos():
    with contextlib.redirect_stdout(sys.stderr):
        from dwarf_python_api.proto import base_pb2, notify_pb2
    return {"base": base_pb2, "notify": notify_pb2}


def to_dict(message) -> dict:
    from google.protobuf import json_format
    try:
        return json_format.MessageToDict(message, always_print_fields_with_no_presence=True,
                                         preserving_proto_field_name=True)
    except TypeError:  # protobuf < 5
        return json_format.MessageToDict(message, including_default_value_fields=True,
                                         preserving_proto_field_name=True)


def state_word(event: dict) -> str:
    """'ASTRO_STATE_PLATE_SOLVING' -> 'PLATE_SOLVING'."""
    raw = str(event.get("state", ""))
    for word in ("PLATE_SOLVING", "RUNNING", "STOPPING", "STOPPED", "IDLE"):
        if raw.endswith(word):
            return word
    return raw


class Link:
    """Async helper; use within `asyncio.run(...)` via `async with Link(ip) as link`."""

    def __init__(self, ip: str, log: Callable[[str], None] | None = None):
        self.ip = ip
        self.ws = None
        self.events: list[dict] = []      # decoded notifications, in order
        self.replies: dict[int, list[dict]] = {}
        self._reader = None
        self._new = asyncio.Event()
        self._pb = _protos()
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.t0 = time.monotonic()

    async def __aenter__(self):
        import websockets.client
        self.ws = await websockets.client.connect(f"ws://{self.ip}:9900", ping_interval=None)
        self._reader = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *exc):
        if self._reader:
            self._reader.cancel()
        with contextlib.suppress(Exception):
            await self.ws.close()

    async def _read(self):
        base = self._pb["base"]
        while True:
            raw = await self.ws.recv()
            if isinstance(raw, str):          # text ping
                with contextlib.suppress(Exception):
                    await self.ws.send("pong")
                continue
            pkt = base.WsPacket()
            pkt.ParseFromString(raw)
            stamp = round(time.monotonic() - self.t0, 1)
            if pkt.cmd in NOTIFY and pkt.type == 2:
                mod, cls, name = NOTIFY[pkt.cmd]
                msg = getattr(self._pb[mod], cls)()
                with contextlib.suppress(Exception):
                    msg.ParseFromString(pkt.data)
                event = {"t": stamp, "event": name, "cmd": pkt.cmd, **to_dict(msg)}
                self.events.append(event)
                self.log(f"[{stamp:7.1f}s] {name}: " + ", ".join(
                    f"{k}={v}" for k, v in event.items() if k not in ("t", "event", "cmd")))
            elif pkt.type != 0:
                code = None
                with contextlib.suppress(Exception):
                    res = base.ComResponse()
                    res.ParseFromString(pkt.data)
                    code = res.code
                self.replies.setdefault(pkt.cmd, []).append({"t": stamp, "code": code, "type": pkt.type,
                                                             "data": pkt.data})
            self._new.set()

    async def send(self, cmd: int, module: int, message) -> None:
        pkt = self._pb["base"].WsPacket()
        pkt.major_version, pkt.minor_version, pkt.device_id = 1, 20, 4
        pkt.module_id, pkt.cmd, pkt.type, pkt.client_id = module, cmd, 0, CLIENT_ID
        pkt.data = message.SerializeToString()
        await self.ws.send(pkt.SerializeToString())

    async def wait(self, done: Callable[[], Any], timeout: float) -> Any:
        """Wait until done() returns something truthy, or timeout (returns None)."""
        deadline = time.monotonic() + timeout
        while True:
            result = done()
            if result:
                return result
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self._new.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._new.wait(), min(left, 1.0))

    async def request(self, cmd: int, module: int, message, timeout: float = 10) -> int | None:
        """Send and wait for the reply to this cmd. Returns its code, or None on timeout."""
        before = len(self.replies.get(cmd, []))
        await self.send(cmd, module, message)
        got = await self.wait(lambda: len(self.replies.get(cmd, [])) > before, timeout)
        return self.replies[cmd][before]["code"] if got else None

    def reply_after(self, cmd: int, index: int = 0) -> dict | None:
        items = self.replies.get(cmd, [])
        return items[index] if len(items) > index else None

    def last(self, name: str) -> dict | None:
        for event in reversed(self.events):
            if event["event"] == name:
                return event
        return None

    def seen(self, name: str, *words: str, since: int = 0) -> dict | None:
        for event in self.events[since:]:
            if event["event"] == name and state_word(event) in words:
                return event
        return None
