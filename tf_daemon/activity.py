"""Who changed what: the last changes made from the pages, in plain words, for the people panel.

``CHANGES`` maps each route that changes something to what a person would call it. A handler's
own request is all it reads: names of controls and settings go in, values never do beyond
"on" / "off" and frequencies (no config text, no setting's value, no password). ``record`` is
called for every successful POST / PUT / DELETE (people.py); a route that isn't here is left out,
and tests/test_activity.py fails until it is added here or to ``NOT_CHANGES``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

KEEP = 50
SAME_S = 30.0  # the same control again by the same device within this: one change, still going on
MAX_TEXT = 80


@dataclass(frozen=True)
class Request:
    """What a description may use: the JSON body, the route's arguments, an input's name."""

    body: dict[str, Any]
    args: dict[str, Any]
    label: Callable[[Any], str]

    @property
    def usb(self) -> str:  # the input of /api/tf5/.../<usb>
        return self.label(self.args.get("usb"))

    @property
    def channel(self) -> str:  # the input of the vocal assist's requests
        return self.label(self.body.get("channel"))


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _fader(r: Request) -> str:
    if r.body.get("level") is None:
        return f"{r.usb} {'on' if r.body.get('on') else 'off'}"
    return f"{r.usb} fader"


def _strip(r: Request) -> str:
    names = {"input": "input settings", "eq": "EQ", "gate": "gate", "comp": "comp", "sends": "send"}
    return f"{r.usb} {names.get(str(r.body.get('section')), 'strip')}"


def _bus(what: str) -> Callable[[Request], str]:
    return lambda r: f"{str(r.args.get('key')).upper()} {what}"


def _master(r: Request) -> str:
    names = {"level": "fader", "on": "on" if r.body.get("on") else "off", "balance": "balance", "cue": "cue"}
    return _bus(next((text for key, text in names.items() if key in r.body), "settings"))(r)


def _param(r: Request) -> str:
    names = {"FX": "FX settings", "Mixing": "Desk settings (delay, buses)"}
    return names.get(str(r.body.get("func")), "Desk settings")


def _sweep(r: Request) -> str:
    start, stop = _number(r.body.get("start_hz")), _number(r.body.get("stop_hz"))
    if start is None or stop is None:
        return "RF sweep started"
    return f"RF sweep {start / 1e6:g}–{stop / 1e6:g} MHz"


def _ring(done: str) -> Callable[[Request], str]:
    def text(r: Request) -> str:
        hz = _number(r.body.get("freq"))
        return f"All rings {done}" if hz is None else f"Ring {hz:.0f} Hz {done}"

    return text


def _peak(r: Request) -> str:
    return "Peak hold reset" if r.body.get("channel") is None else f"{r.channel} peak hold reset"


def _on_channel(what: str) -> Callable[[Request], str]:
    return lambda r: f"{r.channel} {what}"


def _ringout(r: Request) -> str:
    mics = r.body.get("mics")
    names = [r.label(m.get("channel")) for m in mics if isinstance(m, dict)] if isinstance(mics, list) else []
    return f"Ring-out started: {', '.join(names)}"


CHANGES: dict[str, str | Callable[[Request], str]] = {
    "/api/audio/reset-peak": _peak,
    "/api/audio/rings/clear": "Past rings cleared",
    "/api/audio/rings/ignore": _ring("ignored"),
    "/api/audio/rings/unignore": _ring("no longer ignored"),
    "/api/rf/connect": "RF connected",
    "/api/rf/disconnect": "RF disconnected",
    "/api/rf/scan/start": _sweep,
    "/api/rf/scan/stop": "RF sweep stopped",
    "/api/rf/reset-peak": "RF peak hold reset",
    "/api/tf5/fader/<int:usb>": _fader,
    "/api/tf5/eq/<int:usb>": lambda r: f"{r.usb} EQ",
    "/api/tf5/strip/<int:usb>": _strip,
    "/api/tf5/param": _param,
    "/api/tf5/event/recall_scene": "Scene recalled",
    "/api/tf5/mix/strip/<key>": _master,
    "/api/tf5/mix/assign": "DCA / mute group assignment",
    "/api/tf5/mix/mute/<int:g>": lambda r: f"Mute master {r.args['g'] + 1} {'on' if r.body.get('on') else 'off'}",
    "/api/tf5/mix/geq/<key>": _bus("GEQ"),
    "/api/tf5/mix/eq/<key>": _bus("EQ"),
    "/api/vocal/start": _on_channel("mic check started"),
    "/api/vocal/stop": _on_channel("mic check stopped"),
    "/api/vocal/clear": _on_channel("mic check cleared"),
    "/api/vocal/apply": _on_channel("suggested EQ applied"),
    "/api/vocal/undo": _on_channel("EQ undone"),
    "/api/vocal/profiles/save": _on_channel("EQ profile saved"),
    "/api/vocal/profiles/recall": _on_channel("EQ profile recalled"),
    "/api/vocal/profiles/copy": lambda r: f"{r.channel} EQ copied from {r.label(r.body.get('from'))}",
    "/api/vocal/profiles/delete": "EQ profile deleted",
    "/api/vocal/auto": lambda r: f"{r.channel} auto EQ {'off' if r.body.get('on') is False else 'on'}",
    "/api/vocal/auto/undo": _on_channel("auto EQ undone"),
    "/api/vocal/ringout/start": _ringout,
    "/api/vocal/ringout/abort": "Ring-out muted and cancelled",
    "/api/vocal/ringout/unmute": "Ring-out channels unmuted",
    "/api/vocal/ringout/finish": "Ring-out finished",
    "/api/record/start": "Recording started",
    "/api/record/stop": "Recording stopped",
    "/api/record/takes/<take_id>/delete": "Take deleted",
    "/api/qlxd/settings": "Wireless network settings",
    "/api/qlxd/rescan": "Wireless rescan",
    "/api/qlxd/known/forget": "Wireless receiver forgotten",
    "/api/system/config": "config.toml edited",
    "/api/system/setting": lambda r: f"Setting {r.body.get('key')}",  # its name, never its value
    "/api/system/update": "Update started",
    "/api/system/restart": "Server restart",
    "/api/pin": lambda r: "PIN set" if r.body.get("pin") else "PIN removed",
}
# POSTs that change nothing for anyone else.
NOT_CHANGES = {
    "/api/people/here",
    "/api/people/bye",
    "/api/pin/unlock",
    "/api/system/check",
    "/api/vocal/ringout/watch",
}

# Whose sweep it is, for the RF page: the last of these.
SWEEP = {"/api/rf/connect", "/api/rf/disconnect", "/api/rf/scan/start", "/api/rf/scan/stop"}


@dataclass
class Change:
    device: str | None
    name: str  # what the device was called; its name now, if it is still known (people.py)
    what: str
    at: float


class Activity:
    """The last KEEP changes, newest last."""

    def __init__(self, label: Callable[[int], str], clock: Callable[[], float] = time.monotonic) -> None:
        self._label = label
        self._clock = clock
        self._lock = threading.Lock()
        self._changes: list[Change] = []
        self._sweep: Change | None = None

    def record(self, rule: str, body: Any, args: dict[str, Any] | None, device: str | None, name: str) -> None:
        """A request to ``rule`` (the route as registered) succeeded."""
        change = CHANGES.get(rule)
        if change is None:
            return
        if not isinstance(change, str):
            change = change(Request(body if isinstance(body, dict) else {}, args or {}, self.label))
        entry = Change(device, name, change[:MAX_TEXT], self._clock())
        with self._lock:
            # A drag sends many: one line, kept fresh.
            same = lambda c: (c.device, c.what) == (device, entry.what) and entry.at - c.at <= SAME_S  # noqa: E731
            self._changes = [*(c for c in self._changes if not same(c)), entry][-KEEP:]
            if rule in SWEEP:
                self._sweep = entry

    def label(self, index: Any) -> str:
        """The name of input ``index``, whatever the request sent as one."""
        if not isinstance(index, int) or isinstance(index, bool):
            return "Input ?"
        try:
            return self._label(index)
        except IndexError:
            return f"Input {index + 1}"

    def recent(self) -> list[Change]:
        """Newest first."""
        with self._lock:
            return self._changes[::-1]

    def sweep(self) -> Change | None:
        """The last change to the RF sweep: its settings, a start or a stop."""
        with self._lock:
            return self._sweep

    def age(self, change: Change) -> int:
        return round(self._clock() - change.at)
