"""Mono 24-bit WAV files written live: playable at any moment, even after a power cut.

``WavWriter.sync`` rewrites the header to the length so far, so a file that is never closed
only loses what came after the last sync; ``repair`` gets that back from the file's size.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

SAMPLE_BYTES = 3
HEADER_BYTES = 44
_FULL_SCALE = 1 << 23
MAX_FRAMES = (0xFFFFFFFF - HEADER_BYTES) // SAMPLE_BYTES  # RIFF sizes are 32-bit: 8.3 h at 48 kHz


def _header(samplerate: int, frames: int) -> bytes:
    data = frames * SAMPLE_BYTES
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, samplerate, samplerate * SAMPLE_BYTES, SAMPLE_BYTES, 24)
    riff = struct.pack("<4sI4s", b"RIFF", HEADER_BYTES - 8 + data + (data & 1), b"WAVE")
    return riff + fmt + struct.pack("<4sI", b"data", data)


def to_int24(x: np.ndarray) -> bytes:
    """Float samples (full scale 1.0) as packed little-endian 24-bit. Exact for audio that
    was 24-bit to begin with, as the TF5's is."""
    scaled = np.clip(np.rint(x.astype(np.float64) * _FULL_SCALE), -_FULL_SCALE, _FULL_SCALE - 1)
    return scaled.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :SAMPLE_BYTES].tobytes()


class WavWriter:
    def __init__(self, path: Path, samplerate: int) -> None:
        self.samplerate = samplerate
        self.frames = 0
        self._f = path.open("wb")
        self._f.write(_header(samplerate, 0))

    def write(self, x: np.ndarray) -> None:
        self._f.write(to_int24(x))
        self.frames += len(x)

    def skip(self, frames: int) -> None:
        """Leave ``frames`` of silence (a hole in the file: costs no disk writes)."""
        self._f.seek(frames * SAMPLE_BYTES, 1)
        self.frames += frames

    def sync(self) -> None:
        end = HEADER_BYTES + self.frames * SAMPLE_BYTES
        self._f.truncate(end)  # also makes a trailing skip() part of the file
        self._f.seek(0)
        self._f.write(_header(self.samplerate, self.frames))
        self._f.seek(end)
        self._f.flush()

    def close(self) -> None:
        try:
            self.sync()
            if self.frames & 1:
                self._f.write(b"\0")  # RIFF chunks have an even length
        finally:
            self._f.close()


def repair(path: Path, samplerate: int) -> int:
    """Make the header match the file's size (a recording that was cut off); its length in frames."""
    frames = min(MAX_FRAMES, max(0, path.stat().st_size - HEADER_BYTES) // SAMPLE_BYTES)
    with path.open("r+b") as f:
        f.write(_header(samplerate, frames))
        f.truncate(HEADER_BYTES + frames * SAMPLE_BYTES)
        if frames & 1:
            f.seek(0, 2)
            f.write(b"\0")
    return frames
