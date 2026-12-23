"""Audio engine: source -> ring buffer -> analysis thread -> frame hub.

Every input the source provides is captured into the ring buffer, but only
*active* inputs are analyzed: the ``[[channels]]`` listed in the config (always)
plus any input a client is currently viewing (see ``acquire`` / ``release``).
An input nobody views and the config doesn't list costs no FFT time.

Threads:
  * capture   - PortAudio callback (or synthetic generator); only copies into
                the ring buffer (and the recorder's, see add_block_tap).
  * analysis  - waits for a hop of new samples, runs one analyzer per active
                input, encodes a binary frame and publishes it to the hub. Hops are
                a fixed number of samples apart whenever the thread gets to run: one
                it reaches late is still analyzed as of its own time, so a busy CPU
                doesn't change what the ring detector sees.
  * websocket - one per connected client (gunicorn gthread workers); each waits
                on the hub for the latest frame. Slow clients skip frames.

Binary frame format (little-endian), sent over /ws/audio:
    char[4]  magic "TFS3"
    uint32   sequence number
    uint16   record count C (active inputs)
    uint16   display bin count B
    C records of:
        uint16  input index (0-based device channel)
        uint16  reserved (0)
        int16   data[3][B]   centi-dBFS; [0] = average, [1] = peak hold, [2] = real-time (this hop)
"""

from __future__ import annotations

import logging
import struct
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import numpy as np

from ..config import Channel, Config
from ..dsp.ring import RingDetector, RingSettings, narrowband_levels
from ..dsp.ringlog import RingLog
from ..dsp.spectrum import SpectrumAnalyzer, blackman_harris
from ..hub import FrameHub
from .ringbuffer import RingBuffer
from .sources import Source, SourceError

log = logging.getLogger(__name__)

MAGIC = b"TFS3"
TRACES = 3  # per record: average, peak hold, real-time
_HEADER = struct.Struct("<4sIHH")
_RECORD = struct.Struct("<HH")


class AudioEngine:
    def __init__(self, cfg: Config, source: Source) -> None:
        self.cfg = cfg
        self.source = source
        self.channels: list[Channel] = list(cfg.channels)  # the listed ("pinned") inputs
        dsp = cfg.dsp
        fs = cfg.audio.samplerate
        if source.samplerate != fs:
            raise SourceError(f"source runs at {source.samplerate} Hz, expected {fs}")

        bad = [c for c in self.channels if c.index >= source.channels]
        if bad:
            raise SourceError(
                f"{source.name} source provides {source.channels} channels (0..{source.channels - 1}) but config "
                f"asks for {', '.join(f'{c.index} ({c.name})' for c in bad)}"
            )
        self._pinned = frozenset(c.index for c in self.channels)
        # Label precedence: an explicit [[channels]] label, then the console's
        # channel name (set_console_names), then "Ch N".
        self._config_labels = {c.index: c.label for c in cfg.channels if c.label}
        self._console_names: dict[int, str] = {}
        self._meta_version = 0
        self.inputs = self._build_inputs(source.channels)

        self.n_fft = dsp.fft_size
        self.hop = dsp.hop
        capacity = int(cfg.audio.buffer_seconds * fs)
        self.ring = RingBuffer(range(source.channels), capacity)
        self._analyzer_args: dict[str, Any] = dict(
            channels=1,
            samplerate=fs,
            n_fft=self.n_fft,
            hop=self.hop,
            average_tau=dsp.average_tau,
            fmin=dsp.display_fmin,
            fmax=dsp.display_fmax,
            bands_per_octave=dsp.display_bands_per_octave,
            db_floor=dsp.db_floor,
        )
        # Reference analyzer for metadata (bins, update rate); not run.
        self.analyzer = SpectrumAnalyzer(**self._analyzer_args)
        self.hub = FrameHub()

        self._lock = threading.Lock()  # guards _analyzers and _viewers
        self._viewers: Counter[int] = Counter()
        self._analyzers: dict[int, SpectrumAnalyzer] = {
            i: SpectrumAnalyzer(**self._analyzer_args) for i in sorted(self._pinned)
        }
        # Ring detection runs on every analyzed input (see dsp/ring.py).
        self.rings = RingLog()
        self._ring_settings: RingSettings | None = None
        if cfg.ring.enabled:
            rs = RingSettings.from_config(cfg.ring)
            self._ring_settings = RingSettings(**{**rs.__dict__, "n_fft": min(rs.n_fft, self.n_fft)})
        self._detectors: dict[int, RingDetector] = {i: d for i in self._analyzers if (d := self._new_detector())}

        # Which input feeds a ring on a bus (Main L/R): see dsp/ring.py. Buses
        # are the pinned inputs until the TF5 patch says otherwise.
        self._bus_inputs: frozenset[int] = self._pinned
        self._taps: list[Any] = []  # add_tap(): optional modules that see each analyzed input's samples
        self._frame_taps: list[Any] = []  # add_frame_tap(): the same, all inputs of a hop at once
        self._block_taps: list[Callable[[np.ndarray], None]] = []  # add_block_tap(): every captured block
        self._console_gains: dict[int, float | None] = {}  # input -> fader dB, None = off / -inf
        self._usb_post_fader = cfg.tf5.usb_post_fader
        self._attr_n = self._ring_settings.n_fft if self._ring_settings else 0
        self._attr_window = blackman_harris(self._attr_n) if self._attr_n else None
        self._attr_buf = np.zeros((source.channels, self._attr_n), dtype=np.float32)

        n_bins = self.analyzer.bins.count
        self._frame = np.zeros((source.channels, self.n_fft), dtype=np.float32)
        self._scaled = np.zeros(n_bins, dtype=np.float32)

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._seq = 0
        self._frames = 0
        self._skipped_hops = 0
        self._target = self.n_fft  # the next hop to analyze ends here (counted like ring.written)
        source.behind = lambda: self.ring.written - self._target > self.n_fft // 2
        self._proc_time_ewma = 0.0
        self._started_at: float | None = None

    # ------------------------------------------------------------------ control

    def start(self) -> None:
        if self._thread is not None:
            return
        log.info(
            "%d input(s); always analyzing %s, others on demand",
            len(self.inputs),
            ", ".join(f"{c.index}={c.name}" for c in self.channels),
        )
        log.info(
            "FFT %d (%.2f Hz/bin), hop %d (%.1f updates/s), %d display bins",
            self.n_fft,
            self.analyzer.samplerate / self.n_fft,
            self.hop,
            self.analyzer.update_rate,
            self.analyzer.bins.count,
        )
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="analysis", daemon=True)
        self._thread.start()
        self.source.start(self._capture)
        self._started_at = time.time()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.source.stop()
        finally:
            self.ring.close()
            self.hub.close()
            if self._thread is not None:
                self._thread.join(timeout=2)
                self._thread = None

    def _build_inputs(self, count: int) -> list[Channel]:
        def label(i: int) -> str:
            return self._config_labels.get(i) or self._console_names.get(i) or f"Ch {i + 1}"

        return [Channel(i, label(i)) for i in range(count)]

    def set_console_names(self, names: dict[int, str]) -> None:
        """Channel names read from the mixer, keyed by input index (thread-safe)."""
        names = {i: n.strip() for i, n in names.items() if 0 <= i < len(self.inputs) and n.strip()}
        with self._lock:
            if names == self._console_names:
                return
            self._console_names = names
            self.inputs = self._build_inputs(len(self.inputs))
            self._meta_version += 1
        log.info("Console channel names updated (%d named)", len(names))

    def add_tap(self, fn: Any) -> None:
        """Call ``fn(index, samples, stream_t)`` every hop for each analyzed input.

        ``samples`` is the newest fft_size samples (float32, read-only; copy to
        keep). Runs on the analysis thread, so it must be quick.
        """
        self._taps.append(fn)

    def add_frame_tap(self, fn: Any) -> None:
        """Call ``fn(frames, stream_t)`` once per hop with ``{input: samples}`` for every
        analyzed input, all from the same moment (for comparing inputs, e.g. a mic with
        the mains). Same rules as add_tap."""
        self._frame_taps.append(fn)

    def add_block_tap(self, fn: Callable[[np.ndarray], None]) -> None:
        """Call ``fn(block)`` with every captured block (frames x all inputs), gapless. Add it
        before start(). Runs on the capture thread, so it may only copy."""
        self._block_taps.append(fn)

    def _capture(self, block: np.ndarray) -> None:
        self.ring.write_device_block(block)
        for tap in self._block_taps:
            tap(block)

    def set_console_gains(self, gains: dict[int, float | None]) -> None:
        """Fader level (dB) per input from the mixer; None = channel off or fader at -inf (thread-safe)."""
        with self._lock:
            self._console_gains = dict(gains)

    def set_bus_inputs(self, indices: list[int]) -> None:
        """Inputs that carry a mix (e.g. the TF's St L/R), not a source: rings there get attributed."""
        if indices:
            with self._lock:
                self._bus_inputs = frozenset(i for i in indices if 0 <= i < len(self.inputs))

    ATTRIBUTE_EVERY = 5  # hops (4 per second at the default hop)
    ATTRIBUTE_MIN_DB = -100.0  # an input quieter than this at the ring frequency isn't ranked

    def _attribute(self) -> None:
        """Rank the source inputs feeding each live ring on a bus."""
        with self._lock:
            bus, gains = self._bus_inputs, dict(self._console_gains)
        rings = self.rings.active_on(bus)
        if not rings or self._attr_window is None:
            return
        sources = [i for i in range(len(self.inputs)) if i not in bus]
        if not sources:
            return
        buf = self._attr_buf[: len(sources)]
        self.ring.read_latest(buf, sources)
        freqs = sorted({f for _, f in rings})
        levels = narrowband_levels(buf, freqs, self.analyzer.samplerate, self._attr_window)
        basis = "fader" if gains and not self._usb_post_fader else "level"
        for channel, f in rings:
            k = freqs.index(f)
            contributions = []
            for row, i in enumerate(sources):
                db = float(levels[row, k])
                if db < self.ATTRIBUTE_MIN_DB:
                    continue  # nothing at this frequency on this input (unused or silent)
                if gains:
                    if i not in gains:
                        continue  # not on the console patch
                    g = gains[i]
                    if g is None:
                        continue  # channel off: not in the loop
                    if not self._usb_post_fader:
                        db += g
                contributions.append((i, self.inputs[i].name, db))
            self.rings.set_sources(channel, f, contributions, basis)

    @property
    def meta_version(self) -> int:
        """Bumped whenever metadata() changes after startup (labels)."""
        return self._meta_version

    def _new_detector(self) -> RingDetector | None:
        if self._ring_settings is None:
            return None
        return RingDetector(self.analyzer.samplerate, self.hop, self._ring_settings)

    def _check_input(self, index: int) -> None:
        if not 0 <= index < len(self.inputs):
            raise ValueError(f"input {index} out of range (0..{len(self.inputs) - 1})")

    def acquire(self, index: int) -> None:
        """A client started viewing ``index``: analyze it until released."""
        self._check_input(index)
        with self._lock:
            self._viewers[index] += 1
            if index not in self._analyzers:
                self._analyzers[index] = SpectrumAnalyzer(**self._analyzer_args)
                if det := self._new_detector():
                    self._detectors[index] = det
                log.info("Analyzing input %d (%s) on demand", index, self.inputs[index].label)

    def release(self, index: int) -> None:
        with self._lock:
            if self._viewers[index] <= 0:
                return
            self._viewers[index] -= 1
            if self._viewers[index] == 0:
                del self._viewers[index]
                if index not in self._pinned:
                    self._analyzers.pop(index, None)
                    self._detectors.pop(index, None)
                    self.rings.end_channel(index)
                    log.info("Stopped analyzing input %d", index)

    def active_inputs(self) -> list[int]:
        with self._lock:
            return sorted(self._analyzers)

    def reset_peak(self, index: int | None = None) -> None:
        with self._lock:
            if index is None:
                targets = list(self._analyzers.values())
            elif index in self._analyzers:
                targets = [self._analyzers[index]]
            else:
                raise ValueError(f"input {index} is not being analyzed")
        for a in targets:
            a.reset_peak()

    # ------------------------------------------------------------------ info

    def metadata(self) -> dict[str, Any]:
        a = self.analyzer
        with self._lock:
            bus = self._bus_inputs
        return {
            "type": "meta",
            "samplerate": a.samplerate,
            "fft_size": self.n_fft,
            "hop": self.hop,
            "update_rate": a.update_rate,
            "average_tau": self.cfg.dsp.average_tau,
            "db_floor": self.cfg.dsp.db_floor,
            "source": self.source.name,
            # bus: carries a mix (Main L/R), so it hears every ring; the pages say so rather than list it.
            "channels": [
                {"index": c.index, "label": c.label, "pinned": c.index in self._pinned, "bus": c.index in bus}
                for c in self.inputs
            ],
            "freqs": [round(float(f), 2) for f in a.bins.centers],
        }

    def status(self) -> dict[str, Any]:
        return {
            "source": self.source.name,
            "source_channels": self.source.channels,
            "source_stats": self.source.stats(),
            "active_inputs": self.active_inputs(),
            "rings_active": sum(e["active"] for e in self.rings.snapshot()["events"]),
            "frames": self._frames,
            "skipped_hops": self._skipped_hops,
            "analysis_ms": round(self._proc_time_ewma * 1000, 3),
            "uptime_s": round(time.time() - self._started_at, 1) if self._started_at else 0,
        }

    # ------------------------------------------------------------------ analysis thread

    def _run(self) -> None:
        last_err = 0.0
        while not self._stop.is_set():
            try:
                written = self.ring.wait_for(self._target, timeout=0.5)
                if written < self._target:
                    continue
                t0 = time.perf_counter()
                with self._lock:
                    active = sorted(self._analyzers.items())
                    detectors = dict(self._detectors)
                frame = self._frame[: len(active)]
                if not self.ring.read_from(self._target - self.n_fft, frame, [i for i, _ in active]):
                    self._skipped_hops += (written - self._target) // self.hop  # already overwritten: to the newest
                    self._target = written
                    continue
                # When this hop was heard: now, less what has been captured since.
                fs = self.analyzer.samplerate
                stream_t, wall_t = self._target / fs, time.time() - (written - self._target) / fs
                for row, (index, an) in enumerate(active):
                    an.process(frame[row : row + 1])
                    det = detectors.get(index)
                    if det is not None:
                        rings = det.process(frame[row], stream_t)
                        self.rings.update(index, self.inputs[index].name, rings, wall_t)
                    for tap in self._taps:
                        tap(index, frame[row], stream_t)
                if self._frame_taps:
                    frames = {index: frame[row] for row, (index, _) in enumerate(active)}
                    for ftap in self._frame_taps:
                        ftap(frames, stream_t)
                self._publish(active)
                if detectors and self._frames % self.ATTRIBUTE_EVERY == 0:
                    self._attribute()
                dt = time.perf_counter() - t0
                self._proc_time_ewma += 0.05 * (dt - self._proc_time_ewma)
                self._frames += 1

                self._target += self.hop
                if written - self._target > self.n_fft:  # fell behind: drop to the newest data
                    self._skipped_hops += (written - self._target) // self.hop
                    self._target = written + self.hop
            except Exception:
                # Never let one bad hop stop the analysis; log at most every 10 s.
                if time.monotonic() - last_err > 10:
                    log.exception("Analysis error (continuing)")
                    last_err = time.monotonic()
                self._target = self.ring.written + self.hop  # skip past the frame that failed
                self._stop.wait(0.05)

    def _publish(self, active: list[tuple[int, SpectrumAnalyzer]]) -> None:
        n_bins = self.analyzer.bins.count
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        rec_size = _RECORD.size + TRACES * n_bins * 2
        payload = bytearray(_HEADER.size + len(active) * rec_size)
        _HEADER.pack_into(payload, 0, MAGIC, self._seq, len(active), n_bins)
        for k, (index, an) in enumerate(active):
            off = _HEADER.size + k * rec_size
            _RECORD.pack_into(payload, off, index, 0)
            data = np.frombuffer(payload, dtype="<i2", offset=off + _RECORD.size, count=TRACES * n_bins).reshape(
                TRACES, n_bins
            )
            for slot, src in ((0, an.avg_db[0]), (1, an.peak_db[0]), (2, an.live_db[0])):
                np.multiply(src, np.float32(100.0), out=self._scaled)
                np.rint(self._scaled, out=self._scaled)
                np.clip(self._scaled, -32768, 32767, out=self._scaled)
                data[slot] = self._scaled
        self.hub.publish(bytes(payload))
