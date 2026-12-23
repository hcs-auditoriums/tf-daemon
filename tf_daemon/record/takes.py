"""Takes on disk: one folder per take, holding a WAV per track and ``take.json``.

``Take`` is the one being recorded (used by the recorder thread only); ``TakeStore`` lists,
finds, deletes and zips the finished ones, and repairs a take the server didn't get to finish.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np

from ..dsp.db import amp_db
from ..files import write_atomic
from .wav import WavWriter, repair

log = logging.getLogger(__name__)

INFO = "take.json"
SILENCE_DB = -120.0
_ID = re.compile(r"[\w-]+")


class RecordError(RuntimeError):
    """A request that can't be done now; the message is for the person who asked."""


def peaks_dbfs(amplitudes: np.ndarray) -> list[float]:
    """Sample peaks in dBFS, never below SILENCE_DB."""
    return [round(float(db), 1) for db in np.maximum(SILENCE_DB, amp_db(amplitudes))]


def slug(text: str) -> str:
    """``text`` as part of a file name: letters, digits, ``-`` and ``_`` only."""
    return re.sub(r"[^\w-]+", "_", text).strip("_")[:40]


class Take:
    """The take being recorded: every track gets the same samples of time, so they line up."""

    def __init__(self, folder: Path, name: str, tracks: list[tuple[int, str]], samplerate: int) -> None:
        self.folder = folder
        self.inputs = [i for i, _ in tracks]
        self.frames = 0
        self.lost_frames = 0
        self._peaks = np.zeros(len(tracks))
        self._writers: list[WavWriter] = []
        self.info: dict[str, Any] = {
            "id": folder.name,
            "name": name,
            "started": time.time(),
            "samplerate": samplerate,
            "complete": False,
            "tracks": [
                {"input": i, "label": label, "file": f"{i + 1:02d}_{slug(label) or 'input'}.wav"} for i, label in tracks
            ],
        }
        folder.mkdir(parents=True)
        try:
            for t in self.info["tracks"]:
                self._writers.append(WavWriter(folder / t["file"], samplerate))
            self._save()
        except OSError:
            self._close_files()
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def write(self, block: np.ndarray) -> None:
        """Append ``block`` (every input x frames)."""
        for k, (i, w) in enumerate(zip(self.inputs, self._writers, strict=True)):
            w.write(block[i])
            self._peaks[k] = max(self._peaks[k], float(np.abs(block[i]).max()))
        self.frames += block.shape[1]

    def skip(self, frames: int) -> None:
        """Audio that was lost: silence in its place keeps the rest of the take in time."""
        for w in self._writers:
            w.skip(frames)
        self.frames += frames
        self.lost_frames += frames

    def sync(self) -> None:
        for w in self._writers:
            w.sync()

    def finish(self) -> None:
        """Close the files; the take is complete unless one of them can't be (OSError)."""
        self._close_files()
        self.info["complete"] = True
        self._save()

    def _close_files(self) -> None:
        error: OSError | None = None
        for w in self._writers:
            try:
                w.close()
            except OSError as e:
                error = e
        if error is not None:
            raise error

    def _save(self) -> None:
        for t, peak in zip(self.info["tracks"], peaks_dbfs(self._peaks), strict=True):
            t["peak_db"] = peak
        self.info |= {"frames": self.frames, "lost_frames": self.lost_frames}
        write_atomic(self.folder / INFO, json.dumps(self.info, indent=1))


class TakeStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._lock = threading.Lock()  # between starting a download and deleting
        self._downloads: Counter[str] = Counter()  # take id -> downloads open now

    def new_folder(self, name: str) -> Path:
        """A folder name not in use: the time, then ``name``."""
        base = "-".join(p for p in (time.strftime("%Y-%m-%d_%H-%M-%S"), slug(name)) if p)
        folder, n = self.root / base, 2
        while folder.exists():
            folder, n = self.root / f"{base}-{n}", n + 1
        return folder

    def free_bytes(self) -> int:
        """Free space where the takes go (the folder itself may not exist yet)."""
        at = next(p for p in (self.root, *self.root.parents) if p.exists())
        return shutil.disk_usage(at).free

    def list(self) -> list[dict[str, Any]]:
        """Every take, newest first."""
        takes = [info for p in self.root.glob(f"*/{INFO}") if (info := self._read(p)) is not None]
        return sorted(takes, key=lambda t: t["started"], reverse=True)

    def get(self, take_id: str) -> dict[str, Any]:
        """One take's info; KeyError if there is none by that id."""
        info = self._read(self.root / take_id / INFO) if _ID.fullmatch(take_id) else None
        if info is None:
            raise KeyError(take_id)
        return info

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            return {**info, "id": path.parent.name, "bytes": sum(p.stat().st_size for p in path.parent.glob("*.wav"))}
        except (OSError, ValueError, TypeError):
            return None

    def track(self, take_id: str, index: int) -> Path:
        """A track's file by its place in the take; KeyError if there is no such track."""
        tracks = self.get(take_id)["tracks"]
        if not 0 <= index < len(tracks):
            raise KeyError(index)
        return self.root / take_id / Path(tracks[index]["file"]).name

    def hold(self, take_id: str) -> Callable[[], None]:
        """Keep a take from being deleted while it is downloaded, until the returned function
        is called (again does nothing). KeyError if there is no such take."""
        with self._lock:
            self.get(take_id)
            self._downloads[take_id] += 1
        held = [take_id]

        def release() -> None:
            with self._lock:
                if held:
                    self._downloads[held.pop()] -= 1

        return release

    def delete(self, take_id: str) -> None:
        with self._lock:
            self.get(take_id)
            if self._downloads[take_id] > 0:
                raise RecordError("someone is downloading that take: delete it when they are done")
            del self._downloads[take_id]
            shutil.rmtree(self.root / take_id)

    def recover(self) -> None:
        """Repair takes the server didn't finish (power cut, crash): called before recording starts."""
        for info in self.list():
            if info["complete"] or "recovered" in info:
                continue
            folder = self.root / info["id"]
            try:
                lengths = [repair(folder / Path(t["file"]).name, info["samplerate"]) for t in info["tracks"]]
                info |= {"frames": min(lengths, default=0), "recovered": True}
                write_atomic(folder / INFO, json.dumps(info, indent=1))
                log.warning("Recovered the unfinished take %s", info["id"])
            except OSError as e:
                log.warning("Could not recover the take %s: %s", info["id"], e)

    def zip(self, take_id: str) -> Iterator[bytes]:
        """The take's folder as a ZIP, streamed (uncompressed; nothing is written to disk)."""
        self.get(take_id)
        return _zip(self.root / take_id)


class _Chunks:
    """A write-only file that hands over what was written to it."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None: ...

    def take(self) -> bytes:
        out, self._parts = b"".join(self._parts), []
        return out


def _zip(folder: Path) -> Iterator[bytes]:
    out = _Chunks()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:  # type: ignore[call-overload]
        for path in sorted(folder.iterdir()):
            entry = zipfile.ZipInfo.from_file(path, f"{folder.name}/{path.name}")
            with path.open("rb") as src, z.open(entry, "w", force_zip64=True) as dst:
                while data := src.read(1 << 18):
                    dst.write(data)
                    yield out.take()
    yield out.take()
