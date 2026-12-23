"""Recorder: every captured block -> its own ring buffer -> one thread that meters and writes.

The capture thread only copies into the ring, which holds BUFFER_S of audio: a disk that
stalls for less than that loses nothing. If it stalls for longer, what was lost becomes
silence in every track (so they stay in time) and the take says how much.

State (``snapshot``, sent over /ws/record about 10 times a second):
    inputs       [{"index", "label", "peak_db"}]: every input's peak since the last message
    recording    null, or {"id", "name", "inputs", "seconds", "lost_s", "stalled"};
                 stalled: no audio is arriving (the desk's USB is unplugged)
    free_bytes   what a take may still use (min_free_gb is kept free)
    track_rate   bytes per second and track
    error        why the last take ended by itself or couldn't be written, else null
    takes        changes whenever the list of takes does
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from ..audio.ringbuffer import RingBuffer
from ..config import Channel, RecordingConfig
from ..hub import FrameHub
from .takes import SILENCE_DB, RecordError, Take, TakeStore, peaks_dbfs
from .wav import MAX_FRAMES, SAMPLE_BYTES

log = logging.getLogger(__name__)


class InputFeed(Protocol):
    """The captured inputs (audio.engine.AudioEngine)."""

    @property
    def inputs(self) -> Sequence[Channel]: ...

    def add_block_tap(self, fn: Callable[[np.ndarray], None]) -> None: ...


class RecordEngine:
    BUFFER_S = 10.0
    CHUNK_S = 0.1  # written and metered at a time
    SYNC_S = 5.0  # how often the files' headers are brought up to date
    STALL_S = 1.0  # no audio for this long: say so

    def __init__(self, cfg: RecordingConfig, feed: InputFeed, samplerate: int) -> None:
        self.feed = feed
        self.samplerate = samplerate
        self.store = TakeStore(Path(cfg.dir))
        self.hub = FrameHub()
        self._min_free = int(cfg.min_free_gb * 1e9)
        n = len(feed.inputs)
        self._chunk = int(self.CHUNK_S * samplerate)
        self._ring = RingBuffer(range(n), int(self.BUFFER_S * samplerate))
        self._block = np.zeros((n, self._chunk), dtype=np.float32)
        self._peaks = [SILENCE_DB] * n
        self._pos = 0  # frames of the ring handled so far
        self._last_audio = time.monotonic()
        self._last_sync = 0.0
        self._free = 0
        self._error: str | None = None
        self._takes_version = 0
        # The take being recorded and the ring positions it spans (end None: until stopped).
        self._lock = threading.Lock()
        self._take: Take | None = None
        self._from = 0
        self._to: int | None = None
        self._idle = threading.Event()  # set while no take is open
        self._idle.set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        feed.add_block_tap(self._ring.write_device_block)

    # ------------------------------------------------------------------ control

    def start(self) -> None:
        self.store.recover()
        self._free = self.store.free_bytes()
        self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Finish the take being recorded, if any, then end the thread."""
        if self._take is not None:
            self.finish_take()
        self._stop.set()
        self._ring.close()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self.hub.close()

    def start_take(self, inputs: Sequence[int], name: str = "") -> dict[str, Any]:
        """Record ``inputs`` (0-based), from now until ``finish_take``."""
        feed = self.feed.inputs
        chosen = sorted(set(inputs))
        if not chosen:
            raise RecordError("choose at least one input to record")
        if chosen[0] < 0 or chosen[-1] >= len(feed):
            raise RecordError(f"inputs go from 0 to {len(feed) - 1}")
        with self._lock:
            if self._take is not None:
                raise RecordError("already recording")
            try:
                self._free = self.store.free_bytes()
                if self._usable() <= 0:
                    raise RecordError("the disk is full: delete some takes first")
                folder = self.store.new_folder(name)
                take = Take(folder, name, [(i, feed[i].name) for i in chosen], self.samplerate)
            except OSError as e:
                raise RecordError(f"can't write to {self.store.root}: {e.strerror or e}") from e
            self._from, self._to, self._error = self._ring.written, None, None
            self._last_sync = time.monotonic()
            self._idle.clear()
            self._take = take
        log.info("Recording %d track(s) to %s", len(chosen), folder)
        return take.info

    def finish_take(self, take_id: str | None = None, timeout: float = 15.0) -> None:
        """Stop recording; returns once the files are closed. ``take_id``: only if that is the
        take being recorded (someone may have stopped it and started another since)."""
        with self._lock:
            if self._take is None:
                raise RecordError("not recording")
            if take_id is not None and take_id != self._take.folder.name:
                raise RecordError("that take has already ended; the one recording now is another")
            if self._to is None:
                self._to = self._ring.written
        if not self._idle.wait(timeout):
            raise RecordError("the disk is slow: still writing the end of the take")

    def delete_take(self, take_id: str) -> None:
        """KeyError if there is no such take."""
        self.check_finished(take_id)
        try:
            self.store.delete(take_id)
        except OSError as e:
            raise RecordError(f"couldn't delete it: {e.strerror or e}") from e
        finally:
            self._takes_version += 1
        self._free = self.store.free_bytes()

    def check_finished(self, take_id: str) -> None:
        take = self._take
        if take is not None and take.folder.name == take_id:
            raise RecordError("that take is still being recorded")

    # ------------------------------------------------------------------ info

    def takes(self) -> list[dict[str, Any]]:
        """The finished takes, newest first."""
        take = self._take
        return [t for t in self.store.list() if take is None or t["id"] != take.folder.name]

    def snapshot(self) -> dict[str, Any]:
        take = self._take
        return {
            "inputs": [
                {"index": c.index, "label": c.name, "peak_db": p}
                for c, p in zip(self.feed.inputs, self._peaks, strict=True)
            ],
            "recording": take
            and {
                "id": take.folder.name,
                "name": take.info["name"],
                "inputs": take.inputs,
                "seconds": round(take.frames / self.samplerate, 1),
                "lost_s": round(take.lost_frames / self.samplerate, 1),
                "stalled": time.monotonic() - self._last_audio > self.STALL_S,
            },
            "free_bytes": max(0, self._usable()),
            "track_rate": self.samplerate * SAMPLE_BYTES,
            "error": self._error,
            "takes": self._takes_version,
        }

    def status(self) -> dict[str, Any]:
        s = self.snapshot()
        return {k: s[k] for k in ("recording", "free_bytes", "error")}

    def _usable(self) -> int:
        return self._free - self._min_free

    # ------------------------------------------------------------------ recorder thread

    def _run(self) -> None:
        while not self._stop.is_set():
            written = self._ring.wait_for(self._pos + self._chunk, timeout=0.5)
            try:
                self._step(written)
            except OSError as e:
                self._end_take(f"recording stopped: {e.strerror or e}")
            except Exception:
                log.exception("Recorder error")
                self._end_take("recording stopped: internal error (see the server log)")
            self.hub.publish(json.dumps(self.snapshot()))

    def _step(self, written: int) -> None:
        """Handle the next chunk of audio, if any, and whatever the take needs."""
        n = min(self._chunk, written - self._pos)
        if n > 0:
            self._last_audio = time.monotonic()
            block: np.ndarray | None = self._block[:, :n]
            if not self._ring.read_from(self._pos, self._block[:, :n]):
                # Too far behind: the ring has overwritten this. Go on from its middle.
                block, n = None, written - self._pos - self._ring.capacity // 2
            else:
                self._peaks = peaks_dbfs(np.abs(self._block[:, :n]).max(axis=1))
            self._record(self._pos, n, block)
            self._pos += n
        elif time.monotonic() - self._last_audio > self.STALL_S:
            self._peaks = [SILENCE_DB] * len(self._peaks)
        take = self._take
        if take is None:
            return
        if self._to is not None and self._pos >= self._to:
            self._end_take()
        elif take.frames + self.samplerate > MAX_FRAMES:
            self._end_take("recording stopped: the longest a WAV file can be (8 h); start another take")
        elif time.monotonic() - self._last_sync > self.SYNC_S:
            self._last_sync = time.monotonic()
            take.sync()
            self._free = self.store.free_bytes()
            if self._usable() <= 0:
                self._end_take("recording stopped: the disk is full")

    def _record(self, pos: int, n: int, block: np.ndarray | None) -> None:
        """Give the take its part of the ring's frames ``pos .. pos + n`` (None: they were lost)."""
        with self._lock:
            take, first, last = self._take, self._from, self._to
        if take is None:
            return
        a = max(first, pos)
        b = pos + n if last is None else min(last, pos + n)
        if b <= a:
            return
        if block is None:
            take.skip(b - a)
            log.warning("Recording lost %.1f s: the disk is too slow", (b - a) / self.samplerate)
        else:
            take.write(block[:, a - pos : b - pos])

    def _end_take(self, error: str | None = None) -> None:
        take = self._take
        if take is None:
            return
        try:
            take.finish()
        except OSError as e:
            error = error or f"couldn't finish the take: {e.strerror or e}"
        if error:
            log.error("%s: %s", take.folder.name, error)
        with self._lock:
            self._error = error
            self._take = None
            self._takes_version += 1
        self._free = self.store.free_bytes()
        self._idle.set()
        log.info("Recorded %s (%.1f s)", take.folder.name, take.frames / self.samplerate)
