"""Offline rigs for the vocal tests: the simulated stage run hop by hop, as fast as the
CPU allows (no real-time pacing), and a desk whose EQ the stage hears."""

import threading

import numpy as np

from tf_daemon.audio.stage import FlatDesk, StageSettings, StageSource
from tf_daemon.config import Channel
from tf_daemon.dsp.eq import eq_curve
from tf_daemon.dsp.ringlog import RingLog
from tf_daemon.vocal.auto import AutoEQ
from tf_daemon.vocal.ringout import RingOut
from tf_daemon.vocal.session import MicChecks

FS, BLOCK, HOP, FRAME = 48000, 1200, 2400, 32768


class OfflineEngine:
    """Just enough of the audio engine for MicChecks: frames from the stage, hop by hop."""

    def __init__(self, source, analyzed):
        self.source, self.analyzed = source, analyzed
        self.inputs = [Channel(i, f"In {i + 1}") for i in range(source.channels)]
        self.rings = RingLog()
        self.frame_taps = []
        # Column by column: each input contiguous, as it is read (interleaved, every read misses the cache).
        self._store = np.zeros((4 * FRAME, source.channels), np.float32, order="F")
        self._end = FRAME  # the newest FRAME samples end here
        self.t = 0.0
        self._running = threading.Lock()  # a ring-out's thread and the test may both run the stage

    def add_tap(self, tap):
        pass

    def add_frame_tap(self, tap):
        self.frame_taps.append(tap)

    def acquire(self, index):
        pass

    def release(self, index):
        pass

    def run(self, seconds):
        for _ in range(int(seconds * FS / HOP)):
            with self._running:
                self._hop()

    def _hop(self):
        if self._end + HOP > len(self._store):  # full: only now move the frame to the start, of a new
            # store: a tap may still hold the last frames.
            old, self._store = self._store, np.zeros_like(self._store)
            self._store[:FRAME] = old[self._end - FRAME : self._end]
            self._end = FRAME
        for j in range(self._end, self._end + HOP, BLOCK):
            self.source._fill(self._store[j : j + BLOCK])
        self._end += HOP
        buf = self._store[self._end - FRAME : self._end]
        self.t += HOP / FS
        frames = {i: buf[:, i] for i in self.analyzed}
        for tap in self.frame_taps:
            tap(frames, self.t)


class RawDesk(FlatDesk):
    """Channel 0's EQ as the TF5 holds it (raw values); readable and writable like
    TF5Module (DeskEQ), and heard by the stage (DeskMix)."""

    eq_available = True
    eq_writable = True

    def __init__(self):
        self.raw = {"PEQ/On": 1, "PEQ/Bank/HPF/On": 0, "PEQ/Bank/HPF/Frequency": 800}
        for b, t, f in (("BandL", 1, 1250), ("Band:0", 0, 8000), ("Band:1", 0, 25000), ("BandH", 1, 80000)):
            self.raw.update(
                {f"PEQ/Bank/{b}/Type": t, f"PEQ/Bank/{b}/Frequency": f, f"PEQ/Bank/{b}/Gain": 0, f"PEQ/Bank/{b}/Q": 700}
            )
        self.writes = []

    def _eq(self):
        r, bands = self.raw, []
        for b, label, low, high in (
            ("BandL", "L", True, False),
            ("Band:0", "LM", False, False),
            ("Band:1", "HM", False, False),
            ("BandH", "H", False, True),
        ):
            t = r[f"PEQ/Bank/{b}/Type"]
            kind = (
                "bell"
                if t == 0 or not (low or high)
                else ("low_shelf" if low else "high_shelf")
                if t == 1
                else ("hpf" if low else "lpf")
            )
            bands.append(
                {
                    "label": label,
                    "type": kind,
                    "on": True,
                    "freq": r[f"PEQ/Bank/{b}/Frequency"] / 10,
                    "gain": r[f"PEQ/Bank/{b}/Gain"] / 100,
                    "q": r[f"PEQ/Bank/{b}/Q"] / 1000,
                }
            )
        return {
            "on": bool(r["PEQ/On"]),
            "bank": "PRECISE",
            "one_knob": False,
            "bands": bands,
            "hpf": {"on": bool(r["PEQ/Bank/HPF/On"]), "freq": r["PEQ/Bank/HPF/Frequency"] / 10, "slope": 12},
        }

    # DeskMix (the stage)
    def channel_eq(self, x):
        return self._eq() if x == 0 else None

    # DeskEQ (the vocal assist)
    def eq(self, usb):
        return {"eq": self._eq() if usb == 0 else None}

    def eq_target(self, usb):
        return "InputChannel:0" if usb == 0 else None

    def eq_raw(self, usb, paths):
        return {p: self.raw.get(p) for p in paths}

    def write_eq(self, usb, changes):
        self.writes.append(list(changes))
        for p, v in changes:
            self.raw[p] = v
        return [{"path": p, "value": v, "confirmed": True, "actual": v} for p, v in changes]


class FaderDesk(RawDesk):
    """RawDesk (channel 0's EQ) with its fader, readable over "both protocols" and writable
    (DeskFaders), and heard by the stage (DeskMix)."""

    fader_writable = True

    def __init__(self, level=-1000, on=1):
        super().__init__()
        self.level, self.on = level, on
        self.fader_writes = []

    def fader_db(self, x):
        return None if x != 0 or not self.on or self.level <= -32768 else self.level / 100

    def fader(self, usb):
        return {"level": self.level, "on": self.on, "rcp_level": self.level, "rcp_on": self.on}

    def write_fader(self, usb, level=None, on=None):
        out = []
        if on == 0:
            self.on = 0
            out.append({"path": "Fader/On", "value": 0, "confirmed": True, "actual": 0})
        if level is not None:
            self.level = level
            out.append({"path": "Fader/Level", "value": level, "confirmed": True, "actual": level})
        if on is not None and on != 0:
            self.on = on
            out.append({"path": "Fader/On", "value": on, "confirmed": True, "actual": on})
        self.fader_writes.append((level, on))
        return out


PAGE = "page-a"  # the page that starts the ring-outs


def ringout_rig(pa_leak_db=-12.0, tone_db=-120.0, tone_hz=2500.0, level=-1000, colour=()):
    """A ring-out on input 0 of the stage, in stream time: (desk, engine, RingOut). The page
    PAGE watches it."""
    desk = FaderDesk(level=level)
    st = StageSettings(
        talkers=[0],
        mains=(32, 33),
        house_mic=None,
        pa_leak_db=pa_leak_db,
        turn_s=(600.0, 600.0),
        tone_db=tone_db,
        tone_hz=tone_hz,
        tone_fed=False,  # a steady tone on stage (an instrument): the fader doesn't change it
        speech_db=-30.0,
        colours=[list(colour)],
    )
    eng = OfflineEngine(StageSource(34, BLOCK, st, desk), analyzed=[0, 32, 33])
    checks = MicChecks(
        eng,
        FS,
        inputs=None,
        target_s=20.0,
        max_cut_db=6.0,
        max_boost_db=3.0,
        mains=(32, 33),
        eq_curve=lambda i, f: eq_curve(desk._eq(), f),
    )
    auto = AutoEQ(checks, desk, max_cut_db=6.0, max_boost_db=3.0)
    r = None

    def sleep(seconds):  # the loop's waits move the stage on by as much stream time
        second = int(eng.t)
        eng.run(max(seconds, 0.05))
        r.touch(PAGE)
        if int(eng.t) != second:
            auto.tick(eng.t)  # auto EQ's loop, on the same clock

    r = RingOut(
        eng,
        checks,
        desk,
        auto,
        mains=(32, 33),
        ceiling_db=10.0,
        margin_db=6.0,
        samplerate=FS,
        clock=lambda: eng.t,
        sleep=sleep,
    )
    return desk, eng, r
