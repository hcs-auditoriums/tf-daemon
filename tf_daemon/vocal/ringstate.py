"""What a ring-out (ringout.py) keeps track of: each mic (``Mic``), and which pages are
watching (``Watchers``).

Faders rise only while someone who chose to look after the ring-out is watching: the page
that started it, or a page where a person pressed **Keep watching**. Every audio page polls
the ring-out to show it, so a poll from any other page counts for nothing.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

NEG_INF = -32768


class Watchers:
    """The pages (by the id each page makes up) whose polls keep the ring-out going."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.starter: str | None = None
        self.pages: set[str] = set()
        self.last_seen = clock()

    def begin(self, page: str) -> None:
        self.starter = page
        self.pages = {page}
        self.last_seen = self.clock()

    def add(self, page: str) -> None:
        self.pages.add(page)
        self.last_seen = self.clock()

    def seen(self, page: str | None) -> None:
        if page in self.pages:
            self.last_seen = self.clock()

    def away_s(self) -> float:
        """How long since any of them was last seen."""
        return self.clock() - self.last_seen


@dataclass
class Mic:
    """One mic in a ring-out: how it was before, and where it has got to."""

    index: int
    label: str
    mic: str
    style: str
    base_level: int  # raw fader level before the session
    base_on: int
    base_eq: dict[str, int]
    level: int = NEG_INF  # what we last set
    on: int = 0
    known_eq: dict[str, int] = field(default_factory=dict)
    state: str = "waiting"  # waiting | ringing out | done | stopped | cancelled
    note: str = ""
    rings: list[dict[str, Any]] = field(default_factory=list)  # confirmed: freq, at_db, band, gain
    ignored: list[float] = field(default_factory=list)  # steady tones, not feedback
    notches: dict[str, dict[str, Any]] = field(default_factory=dict)  # band path -> freq, gain, q
    first_ring_db: float | None = None
    limit_db: float | None = None  # alone: where it last rang
    final: int | None = None  # raw level it ends at
    hpf_floor: float = 0.0  # Hz: the high-pass may not go below this (the mic type, a low ring)
    shaped: list[str] = field(default_factory=list)  # the vocal curve it set, a line per band

    def summary(self) -> dict[str, Any]:
        db = lambda raw: None if raw is None or raw <= NEG_INF else round(raw / 100, 1)  # noqa: E731
        return {
            "index": self.index,
            "label": self.label,
            "mic": self.mic,
            "style": self.style,
            "state": self.state,
            "note": self.note,
            "level_db": db(self.level),
            "on": bool(self.on),
            "baseline_db": db(self.base_level),
            "first_ring_db": self.first_ring_db,
            "limit_db": self.limit_db,
            "final_db": db(self.final),
            "gained_db": None
            if self.first_ring_db is None or self.limit_db is None
            else round(self.limit_db - self.first_ring_db, 1),
            "rings": list(self.rings),
            "hpf_hz": (self.known_eq.get("PEQ/Bank/HPF/Frequency", 0) / 10)
            if self.known_eq.get("PEQ/Bank/HPF/On")
            else None,
            "shaped": list(self.shaped),
            "notches": [
                {"band": band_label(b), "freq": n["freq"], "gain": n["gain"], "q": n["q"]}
                for b, n in self.notches.items()
            ],
        }


def band_label(path: str) -> str:
    return {"PEQ/Bank/BandL": "L", "PEQ/Bank/Band:0": "LM", "PEQ/Bank/Band:1": "HM", "PEQ/Bank/BandH": "H"}[path]


def shared_rings(mics: list[Mic]) -> list[dict[str, Any]]:
    """Frequencies that rang on two or more mics: the system rings there (PA, room, the mics'
    shared capsule peak), so a notch on the stereo bus would serve them all."""
    rings = sorted((r["freq"], m.label) for m in mics for r in m.rings)
    out: list[dict[str, Any]] = []
    for f, label in rings:
        if out and abs(math.log2(f / out[-1]["freq"])) < 1 / 12:
            if label not in out[-1]["mics"]:
                out[-1]["mics"].append(label)
        else:
            out.append({"freq": f, "mics": [label]})
    return [s for s in out if len(s["mics"]) >= 2]
