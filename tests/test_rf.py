import json
import time

import numpy as np
import pytest
from helpers import make_config, wait_until

from tf_daemon.app import build_modules, create_app
from tf_daemon.config import ConfigError, load_config
from tf_daemon.rf import engine as engine_mod
from tf_daemon.rf.devices import RFDeviceError, SimTinySA, TinySADevice, basic_input_for, parse_scan
from tf_daemon.rf.engine import RFEngine, SweepSettings, fit_span


def test_parse_scan_handles_firmware_bug_and_junk():
    raw = bytearray(b"-80.5\r\n-:.0\r\n  -42.25 extra\r\n\r\nscan\r\n-90\r\n")
    np.testing.assert_allclose(parse_scan(raw), [-80.5, -10.0, -42.25, -90.0])


def test_sweep_settings_validation():
    base = SweepSettings(88_000_000, 108_000_000, 290, "auto", 0.5)
    assert base.updated({"points": 450, "rbw": "100"}).points == 450
    assert base.updated({"start_hz": None}).start_hz == 88_000_000  # None keeps the current value
    for bad in ({"start_hz": 108_000_000}, {"points": 451}, {"rbw": "7"}, {"interval_s": 0}, {"points": "x"}):
        with pytest.raises(ValueError):
            base.updated(bad)


def test_config_rejects_bad_rf(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[rf]\nsource = "hackrf"\n')
    with pytest.raises(ConfigError, match="rf.source"):
        load_config(p)
    p.write_text("[rf]\npoints = 1000\n")
    with pytest.raises(ConfigError, match="points"):
        load_config(p)


def _wait_state(engine, pred, timeout=5.0):
    deadline, seq = time.time() + timeout, 0
    while time.time() < deadline:
        seq, payload = engine.hub.wait(seq, timeout=0.5)
        if payload is not None and pred(state := json.loads(payload)):
            return state
    raise AssertionError("state not reached in time")


def test_rf_module_end_to_end_with_demo():
    cfg = make_config(
        rf={"source": "demo", "interval_s": 0.1, "auto_connect": False}
    )  # manual: nothing happens until Connect
    modules = build_modules(cfg)
    app = create_app(cfg, modules)
    try:
        engine = next(m for m in modules if m.name == "rf").engine
        client = app.test_client()
        assert client.get("/rf").status_code == 200

        assert client.post("/api/rf/scan/start").status_code == 409  # not connected yet
        assert client.post("/api/rf/connect").get_json()["ok"]
        assert client.post("/api/rf/scan/start", json={"points": 2000}).status_code == 400

        assert client.get("/api/rf/history").get_json() == {"rows": []}  # nothing swept yet
        r = client.post("/api/rf/scan/start", json={"start_hz": 400_000_000, "stop_hz": 500_000_000, "points": 101})
        assert r.get_json()["settings"]["points"] == 101
        s = _wait_state(engine, lambda s: s["sweeps"] >= 3)
        assert s["scanning"] and s["sweep"]["start_hz"] == 400_000_000
        assert len(s["sweep"]["live"]) == len(s["sweep"]["peak"]) == 101
        assert all(p >= v for p, v in zip(s["sweep"]["peak"], s["sweep"]["live"], strict=True))

        h = client.get("/api/rf/history").get_json()  # the waterfall a page opens with
        assert h["start_hz"] == 400_000_000 and len(h["rows"]) >= 3 and all(len(r) == 101 for r in h["rows"])

        assert client.post("/api/rf/reset-peak").get_json()["ok"]
        assert client.get("/api/status").get_json()["modules"]["rf"]["sweeps"] >= 3

        client.post("/api/rf/scan/stop")
        assert not client.get("/api/rf/state").get_json()["scanning"]
        client.post("/api/rf/disconnect")
        assert not client.get("/api/rf/status").get_json()["connected"]
    finally:
        app.extensions["tf_stop"]()


def test_points_limited_to_device_maximum():
    cfg = load_config(None)
    dev = SimTinySA()
    dev.max_points = 290  # what an original (non-Ultra) tinySA reports
    engine = RFEngine(cfg.rf, dev)
    engine.connect()
    try:
        with pytest.raises(ValueError, match="at most 290"):
            engine.start_scan({"points": 450})
        assert engine.snapshot()["max_points"] == 290
        engine.start_scan({"points": 290})
    finally:
        engine.stop()


def test_demo_carriers_sit_on_the_transmitters():
    dev = SimTinySA(seed=1, carriers=lambda: [(584.125e6, -40.0)])
    levels = dev.sweep(576_000_000, 599_000_000, 461)  # 50 kHz steps
    freqs = np.linspace(576e6, 599e6, 461)
    assert abs(freqs[int(np.argmax(levels))] - 584.125e6) <= 50e3
    stray = 576e6 + 23e6 * SimTinySA.STRAY[0]  # and one carrier that belongs to no receiver
    assert levels[int(np.argmin(abs(freqs - stray)))] > -72


def test_parse_scan_none_is_empty():
    assert parse_scan(None).size == 0


def test_rf_off_and_sweep_failure():
    cfg = make_config()
    assert [m.name for m in build_modules(cfg)] == ["audio", "record"]

    class Flaky(SimTinySA):
        def sweep(self, *a):
            raise RFDeviceError("USB unplugged")

    engine = RFEngine(cfg.rf, Flaky())
    engine.connect()
    engine.start_scan()
    s = _wait_state(engine, lambda s: s["error"] is not None)
    assert "USB unplugged" in s["error"] and not s["scanning"]
    engine.stop()


def test_original_tinysa_input_follows_the_range():
    assert basic_input_for(88_000_000, 108_000_000) == "low"
    assert basic_input_for(480_000_000, 610_000_000) == "high"
    assert basic_input_for(300_000_000, 400_000_000) == "high"  # 240-350 MHz overlap: both work
    with pytest.raises(ValueError, match="spans both"):
        basic_input_for(100_000_000, 500_000_000)

    sent = []

    class FakeTSA:
        def mode(self, a, b):
            sent.append(f"mode {a} {b}")

    dev = TinySADevice()
    dev._tsa = FakeTSA()
    for start, stop in ((480_000_000, 610_000_000), (88_000_000, 108_000_000)):
        dev.set_input(dev.input_for(start, stop))
    assert sent == ["mode high input", "mode low input"]
    dev.ultra = True
    assert dev.input_for(100_000_000, 500_000_000) is None  # Ultra: one input, any range


def test_engine_selects_input_on_every_start():
    class TwoInput(SimTinySA):
        name = "tinysa"
        inputs: list = []

        def input_for(self, start_hz, stop_hz):
            return basic_input_for(start_hz, stop_hz)

        def set_input(self, which):
            self.inputs.append(which)

    cfg = load_config(None)
    dev = TwoInput()
    engine = RFEngine(cfg.rf, dev)
    engine.connect()
    try:
        engine.start_scan({"start_hz": 480_000_000, "stop_hz": 610_000_000})
        assert engine.snapshot()["input"] == "high"
        engine.start_scan({"start_hz": 88_000_000, "stop_hz": 108_000_000})
        assert engine.snapshot()["input"] == "low" and dev.inputs == ["high", "low"]
        with pytest.raises(ValueError, match="spans both"):
            engine.start_scan({"start_hz": 100_000_000, "stop_hz": 500_000_000})
        st = engine.status()  # the rejected range left the running sweep alone
        assert st["scanning"] and st["settings"]["start_hz"] == 88_000_000
    finally:
        engine.stop()


def test_fit_span():
    assert fit_span([]) is None
    assert fit_span([482.425, 607.7]) == (480_000_000, 610_000_000)
    assert fit_span([578.35]) == (573_000_000, 584_000_000)  # one receiver: at least 10 MHz wide
    assert fit_span([1.0])[0] == 0


@pytest.fixture
def auto_cfg(monkeypatch):
    monkeypatch.setattr(engine_mod, "SUPERVISE_INTERVAL_S", 0.05)
    return make_config(rf={"auto_connect": True, "interval_s": 0.1}).rf


def test_auto_mode_connects_and_sweeps_the_receiver_range(auto_cfg):
    hint = [(480_000_000, 610_000_000)]
    dev = SimTinySA()
    dev.max_points = 290
    engine = RFEngine(auto_cfg, dev, range_hint=lambda: hint[0])
    engine.start()
    try:
        wait_until(lambda: engine.status()["sweeps"] >= 2)
        st = engine.status()
        assert st["connected"] and st["scanning"] and st["auto"]
        assert (st["settings"]["start_hz"], st["settings"]["stop_hz"], st["settings"]["points"]) == (
            480_000_000,
            610_000_000,
            290,
        )

        hint[0] = (470_000_000, 610_000_000)  # a receiver was added: auto range follows
        wait_until(lambda: engine.status()["settings"]["start_hz"] == 470_000_000)

        engine.stop_scan(by_user=True)  # a user's Stop is respected...
        wait_until(lambda: not engine.status()["scanning"] and engine.status()["paused"])

        engine.start_scan({"start_hz": 500_000_000, "stop_hz": 520_000_000}, by_user=True)  # ...until Start
        hint[0] = (460_000_000, 610_000_000)
        time.sleep(0.3)  # time for auto range to (wrongly) follow the new hint
        st = engine.status()
        assert st["scanning"] and not st["paused"]
        assert st["settings"]["start_hz"] == 500_000_000  # a hand-picked range is kept

        engine.disconnect(by_user=True)
        wait_until(lambda: not engine.status()["connected"])
        engine.connect(by_user=True)
        wait_until(lambda: engine.status()["scanning"])
    finally:
        engine.stop()


def test_auto_mode_waits_for_and_recovers_the_device(auto_cfg):
    class Unpluggable(SimTinySA):
        present, fail_next = False, False

        def open(self):
            if not self.present:
                raise RFDeviceError("tinySA not found. Is it plugged in?")
            return super().open()

        def sweep(self, *a):
            if self.fail_next:
                self.fail_next = False
                raise RFDeviceError("USB unplugged")
            return super().sweep(*a)

    dev = Unpluggable()
    engine = RFEngine(auto_cfg, dev)  # no receivers: falls back to the configured range
    engine.start()
    try:
        wait_until(lambda: engine.status()["error"] is not None)
        assert not engine.status()["connected"]  # keeps retrying while absent

        dev.present = True
        wait_until(lambda: engine.status()["sweeps"] >= 1)
        assert engine.status()["settings"]["start_hz"] == auto_cfg.start_hz

        n = engine.status()["sweeps"]
        dev.fail_next = True  # yanked mid-sweep: closed, reopened, sweeping again
        wait_until(lambda: engine.status()["sweeps"] > n + 1 and engine.status()["error"] is None)
    finally:
        engine.stop()
