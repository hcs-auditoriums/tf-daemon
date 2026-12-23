"""Who is using the pages: every open page says it is there, every page shows the others and
what was changed last (activity.py: every successful change is noted here, in one place).

Routes:
  POST /api/people/here   {"tab": <random hex>, "path": "/rf", "kind": "iPad", "name": "..."}: the
                          page is on a screen. Sent every 10 s by static/people.js. ``name`` is left
                          out until the device has one. Answers {"name": <this device's>, "people":
                          [{"name", "pages", "you"}], "changes": the last ones, newest first
                          [{"name", "what", "age_s", "you"}], "sweep": the last to the RF sweep,
                          "pin": {"available", "set", "unlocked"}}
  POST /api/people/bye    {"tab": ...}: the page was closed or hidden

A device is a browser: a random id it keeps (static/people.js) and sends as the cookie
``tf_device``, so every request it makes carries it. Its tabs count as one. A page that hasn't
said it is there for GONE_S (asleep, out of range) is gone. All in memory: after a restart the
pages say who they are again.

The id and the name are what the browser says they are: labels for people working together,
never a permission. Other devices' ids are never sent to a page.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from flask import Blueprint, Flask, Response, jsonify, request

from .activity import Activity, Change

log = logging.getLogger(__name__)

COOKIE = "tf_device"
GONE_S = 35.0  # three missed 10 s hellos
MAX_NAME = 24
MAX_DEVICES = 200  # remembered (for their names), the longest gone dropped first
MAX_TABS = 20  # per device

PAGES = {
    "/": "Audio",
    "/rf": "RF",
    "/qlxd": "Wireless",
    "/record": "Record",
    "/mix": "Mix",
    "/desk": "Desk",
    "/config": "Config",
}
KINDS = ("iPad", "iPhone", "Android", "Windows PC", "Mac", "Linux PC", "Chromebook")

READS = ("GET", "HEAD", "OPTIONS")

_ID = re.compile(r"[0-9a-f]{32}")


def clean_name(value: Any) -> str:
    """``value`` as a device name: one line, no control or direction characters, MAX_NAME at most."""
    if not isinstance(value, str):
        return ""
    printable = "".join(
        " " if c.isspace() else c for c in value[:200] if c.isspace() or unicodedata.category(c)[0] != "C"
    )
    return " ".join(printable.split())[:MAX_NAME].strip()


def device_id() -> str | None:
    """The id of the device making this request; None if it sent none."""
    value = request.cookies.get(COOKIE, "")
    return value if _ID.fullmatch(value) else None


@dataclass
class Device:
    name: str
    seen: float
    tabs: dict[str, tuple[str, float]] = field(default_factory=dict)  # tab -> (page, last heard)


class People:
    """The devices, by id."""

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._devices: dict[str, Device] = {}

    def here(self, device: str, tab: str, path: str, kind: str = "", name: str = "") -> str:
        """``device`` has ``path`` on its screen. Returns its name: ``name``, else the one it has,
        else a new one from its ``kind`` ("iPad", then "iPad 2")."""
        now = self._clock()
        with self._lock:
            d = self._devices.get(device)
            if d is None:
                d = self._devices[device] = Device(name or self._free_name(kind), now)
                if len(self._devices) > MAX_DEVICES:
                    del self._devices[min(self._devices, key=lambda i: self._devices[i].seen)]
            d.name, d.seen = name or d.name, now
            d.tabs.pop(tab, None)
            d.tabs[tab] = (PAGES.get(path, ""), now)
            if len(d.tabs) > MAX_TABS:
                del d.tabs[next(iter(d.tabs))]  # the longest unheard
            return d.name

    def _free_name(self, kind: str) -> str:
        base = kind if kind in KINDS else "Device"
        taken = {d.name for d in self._devices.values()}
        n = 1
        while (name := base if n == 1 else f"{base} {n}") in taken:
            n += 1
        return name

    def bye(self, device: str, tab: str) -> None:
        with self._lock:
            if device in self._devices:
                self._devices[device].tabs.pop(tab, None)

    def name(self, device: str | None) -> str | None:
        """What ``device`` is called; None if it isn't known (any more)."""
        with self._lock:
            d = self._devices.get(device or "")
            return d.name if d else None

    def present(self, me: str | None) -> list[dict[str, Any]]:
        """The devices with a page on screen now, ``me`` first, the others by name."""
        since = self._clock() - GONE_S
        out = []
        with self._lock:
            for i, d in self._devices.items():
                d.tabs = {t: v for t, v in d.tabs.items() if v[1] > since}
                if d.tabs:
                    pages = sorted({page for page, _ in d.tabs.values() if page})
                    out.append({"name": d.name, "pages": pages, "you": i == me})
        return sorted(out, key=lambda p: (not p["you"], p["name"].lower()))


def register_people(app: Flask, label: Callable[[int], str], pin_state: Callable[[], dict[str, bool]]) -> None:
    """``label`` names an input (IndexError: there is no such input). ``pin_state``: pin.py."""
    people = People()
    activity = Activity(label)
    bp = Blueprint("people", __name__, url_prefix="/api/people")

    def caller() -> tuple[str, str, dict[str, Any]] | None:
        """(device, tab, body) of a page's message; None if it doesn't say who it is."""
        body = request.get_json(silent=True)
        device = device_id()
        if device is None or not isinstance(body, dict) or not isinstance(body.get("tab"), str):
            return None
        return device, body["tab"][:32], body

    def shown(c: Change | None, me: str) -> dict[str, Any] | None:
        if c is None:
            return None
        return {
            "name": people.name(c.device) or c.name,
            "what": c.what,
            "age_s": activity.age(c),
            "you": c.device == me,
        }

    @app.after_request
    def note_change(response: Response) -> Response:
        if request.method not in READS and response.status_code < 300 and request.url_rule is not None:
            device = device_id()
            name = people.name(device) or "Unknown device"
            try:
                body = request.get_json(silent=True)
                activity.record(request.url_rule.rule, body, request.view_args, device, name)
            except Exception:  # the change is made: never fail its request over the note
                log.exception("Could not note a change")
        return response

    @bp.post("/here")
    def here():
        if (who := caller()) is None:
            return jsonify({"error": f"needs the {COOKIE} cookie and a tab"}), 400
        device, tab, body = who
        name = people.here(device, tab, str(body.get("path")), str(body.get("kind")), clean_name(body.get("name")))
        return jsonify(
            {
                "name": name,
                "people": people.present(device),
                "changes": [shown(c, device) for c in activity.recent()],
                "sweep": shown(activity.sweep(), device),
                "pin": pin_state(),
            }
        )

    @bp.post("/bye")
    def bye():
        if (who := caller()) is not None:
            people.bye(who[0], who[1])
        return jsonify({"ok": True})

    app.register_blueprint(bp)
