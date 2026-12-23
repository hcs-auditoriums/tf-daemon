"""Putting a suggestion on the desk, and taking it back: ONLY on a person's confirmed request.

Nothing here writes on its own. ``apply_suggestion``, ``write_values`` (profile
recall, copy between channels) and ``undo`` are called from routes that require
``"confirm": true`` (the page sends it after a confirmation dialog).
tests/editor/test_guard.py pins the ways the desk's EQ gets written.

Others change the same EQ (on the desk, on another page), so Undo decides band by
band: one still as it was left here goes back, one changed since in any value stays as it is
(half of each would be an EQ nobody chose).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .auto import PATHS
from .plan import eq_plan
from .ports import DeskEQ

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Band:
    """A band written here, whole ({path: raw value}): before (Undo's), and as it was left."""

    before: dict[str, Any]
    after: dict[str, Any]


def band_of(path: str) -> str:
    """What an undo decides on together: a band, the high-pass, or EQ on by itself."""
    return path.rsplit("/", 1)[0]


def bands_of(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p, v in raw.items():
        out.setdefault(band_of(p), {})[p] = v
    return out


class DeskWriter:
    """Applies the suggestion for an input to its desk channel's EQ, and undoes that.

    ``suggestion(index)`` returns the finished suggestion for an input (or None).
    ``desk`` None: no console, or its EQ isn't readable: suggestions only.
    """

    def __init__(self, desk: DeskEQ | None, suggestion: Callable[[int], dict[str, Any] | None]) -> None:
        self.desk = desk
        self._suggestion = suggestion
        self._apply_lock = threading.Lock()  # one desk write at a time
        self._undo: dict[int, dict[str, Band]] = {}  # input -> the bands written since the last undo
        self._applied: dict[int, dict[str, Any]] = {}  # input -> outcome of the last apply / undo

    def writable(self) -> DeskEQ | None:
        return self.desk if self.desk is not None and self.desk.eq_writable else None

    def current_eq(self, index: int) -> dict[str, Any] | None:
        console = self.desk
        if console is None or not console.eq_available:
            return None
        try:
            return console.eq(index).get("eq")
        except Exception:
            return None

    def apply_blocker(self, index: int) -> str | None:
        """Why the suggestion can't be applied to the desk now; None if it can."""
        console = self.writable()
        if console is None:
            return "writing to the desk is off (tf5.eq_write)"
        if self._suggestion(index) is None:
            return "no suggestion yet"
        if console.eq_target(index) is None:
            return "this input isn't an input channel on the desk"
        cur = self.current_eq(index)
        if cur is None:
            return "the desk's EQ for this channel hasn't been read yet"
        if cur.get("one_knob"):
            return "1-knob EQ is on for this channel; turn it off on the desk first"
        return None

    def plan(self, index: int) -> tuple[list[tuple[str, int]], list[str]]:
        reason = self.apply_blocker(index)
        if reason:
            raise ValueError(reason)
        result, cur = self._suggestion(index), self.current_eq(index)
        assert result is not None and cur is not None
        return eq_plan(result, cur)

    def apply_state(self, index: int) -> dict[str, Any]:
        reason = self.apply_blocker(index)
        state: dict[str, Any] = {"possible": reason is None, "reason": reason, "changes": []}
        if reason is None:
            try:
                state["changes"] = self.plan(index)[1]
            except ValueError as e:
                state.update(possible=False, reason=str(e))
        return state

    def apply_suggestion(self, index: int) -> dict[str, Any]:
        """SET THE DESK EQ to the suggestion. Only from a person's confirmed request."""
        with self._apply_lock:
            changes, lines = self.plan(index)  # raises unless the desk is writable
            out = self._write_locked(index, changes, "apply", lines)
        log.info(
            "Vocal assist: applied the suggested EQ to input %d on request (%d/%d confirmed by the desk)",
            index + 1,
            out["confirmed"],
            out["sent"],
        )
        return out

    def write_values(self, index: int, changes: list[tuple[str, int]], action: str, lines: list[str]) -> dict[str, Any]:
        """SET channel EQ values (raw, paths relative to the channel), keeping what they replace
        for Undo. Only from a person's confirmed request (a profile recall, a copy)."""
        with self._apply_lock:
            out = self._write_locked(index, changes, action, lines)
        log.info(
            "Vocal assist: %s on input %d on request (%d/%d confirmed by the desk)",
            action,
            index + 1,
            out["confirmed"],
            out["sent"],
        )
        return out

    def _write_locked(
        self, index: int, changes: list[tuple[str, int]], action: str, lines: list[str]
    ) -> dict[str, Any]:
        console = self.writable()
        if console is None:
            raise PermissionError("writing to the desk is off (tf5.eq_write)")
        if console.eq_target(index) is None:
            raise ValueError("this input isn't an input channel on the desk")
        if not changes:
            return self._record(index, action, [], lines)
        setting = dict(changes)
        touched = {band_of(p) for p in setting}
        raw = console.eq_raw(index, [p for p in {**dict.fromkeys(PATHS), **setting} if band_of(p) in touched])
        if any(not isinstance(raw[p], int) for p in setting):
            raise ValueError("couldn't read the current desk values to keep for Undo")
        results = console.write_eq(index, changes)
        # Undo goes back to before the first change since the last undo, for every band touched;
        # but not past what someone else did to it in between.
        written = dict(self._undo.get(index, {}))
        for name, now in bands_of(raw).items():
            last = written.get(name)
            ours = last is not None and all(last.after.get(p, v) == v for p, v in now.items())
            before = {**now, **last.before} if last is not None and ours else now
            written[name] = Band(before, {p: setting.get(p, v) for p, v in now.items()})
        self._undo[index] = written
        return self._record(index, action, results, lines)

    def undo(self, index: int) -> dict[str, Any]:
        """Put back the desk values the first apply replaced, in the bands still as they were
        left here; ``kept`` counts the others, changed since. Only on a person's request."""
        with self._apply_lock:
            written = self._undo.get(index)
            if not written:
                raise ValueError("nothing to undo")
            console = self.writable()
            if console is None:
                raise PermissionError("writing to the desk is off (tf5.eq_write)")
            now = self._now(console, index, written)
            if any(v is None and w.after[p] is not None for n, w in written.items() for p, v in now[n].items()):
                raise ValueError("the desk's EQ for this channel hasn't been read yet")
            changes = [
                (p, v) for n, w in written.items() if now[n] == w.after for p, v in w.before.items() if v != w.after[p]
            ]
            kept = sum(1 for n, w in written.items() if now[n] not in (w.after, w.before))
            if not changes:
                del self._undo[index]
                raise ValueError("nothing undone: the EQ was changed since")
            results = console.write_eq(index, changes)
            del self._undo[index]
            out = self._record(index, "undo", results, [f"{p.removeprefix('PEQ/')} = {v}" for p, v in changes])
            out["kept"] = kept
        log.info(
            "Vocal assist: undid the applied EQ on input %d on request (%d/%d confirmed by the desk)",
            index + 1,
            out["confirmed"],
            out["sent"],
        )
        return out

    def history(self) -> dict[str, Any]:
        undo = {str(i): True for i in list(self._undo) if self._undoable(i)}
        return {"undo": undo, "applied": {str(i): a for i, a in self._applied.items()}}

    def _undoable(self, index: int) -> bool:
        """Whether an undo would still change something: not once others changed it all."""
        written = self._undo.get(index)
        if not written or self.desk is None:
            return False
        now = self._now(self.desk, index, written)
        return any(now[n] == w.after != w.before for n, w in written.items())

    @staticmethod
    def _now(console: DeskEQ, index: int, written: dict[str, Band]) -> dict[str, dict[str, Any]]:
        """The bands in ``written`` as the desk has them."""
        return bands_of(console.eq_raw(index, [p for w in written.values() for p in w.after]))

    def _record(self, index: int, action: str, results: list[dict[str, Any]], lines: list[str]) -> dict[str, Any]:
        out = {
            "action": action,
            "at": time.time(),
            "sent": len(results),
            "confirmed": sum(1 for r in results if r["confirmed"]),
            "results": results,
            "changes": lines,
        }
        self._applied[index] = out
        return out
