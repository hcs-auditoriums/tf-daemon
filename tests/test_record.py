"""Multitrack recording: the WAV files, takes on disk, the recorder thread and the routes.
Audio is fed block by block, so nothing here waits for real time."""

import io
import json
import socket
import wave
import zipfile

import numpy as np
import pytest
from helpers import at_once, make_config, serving, wait_until

from tf_daemon.app import create_app
from tf_daemon.config import Channel, ConfigError, RecordingConfig
from tf_daemon.record.engine import RecordEngine, RecordError
from tf_daemon.record.module import RecordModule
from tf_daemon.record.takes import Take, TakeStore
from tf_daemon.record.wav import WavWriter, repair

FS = 48000


class Feed:
    """Captured inputs: ``send`` plays what the capture thread would deliver."""

    inputs = [Channel(0, "Pastor"), Channel(1, "Lead / Vox"), Channel(2)]

    def __init__(self):
        self.taps = []

    def add_block_tap(self, fn):
        self.taps.append(fn)

    def send(self, block):
        for tap in self.taps:
            tap(block.astype(np.float32))


def ramp(start, n):
    """Each input a different, exactly representable 24-bit value per frame."""
    return (np.arange(start, start + n)[:, None] + np.array([0, 100_000, 200_000])) / (1 << 23)


def read(path_or_file):
    with wave.open(path_or_file) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 3, FS)
        raw = np.frombuffer(w.readframes(w.getnframes()), np.uint8).reshape(-1, 3)
    return (np.pad(raw, ((0, 0), (1, 0))).copy().view("<i4")[:, 0]) >> 8


@pytest.fixture
def feed():
    return Feed()


@pytest.fixture
def engine(feed, tmp_path):
    e = RecordEngine(RecordingConfig(dir=str(tmp_path / "rec"), min_free_gb=0.1), feed, FS)
    e.start()
    yield e
    e.stop()


def test_wav_is_exact_and_clips_instead_of_wrapping(tmp_path):
    w = WavWriter(tmp_path / "a.wav", FS)
    w.write(np.array([0.0, 1 / (1 << 23), -1.0, 1.0, 2.0, -2.0, 0.5], np.float32))
    w.skip(2)
    w.close()
    top = (1 << 23) - 1
    assert read(str(tmp_path / "a.wav")).tolist() == [0, 1, -top - 1, top, top, -top - 1, 1 << 22, 0, 0]


def test_wav_is_readable_while_written_and_after_a_cut(tmp_path):
    p = tmp_path / "a.wav"
    w = WavWriter(p, FS)
    w.write(np.zeros(1000, np.float32))
    w.sync()
    assert len(read(str(p))) == 1000
    w.write(np.full(500, 0.25, np.float32))
    w._f.flush()  # on disk, but the header doesn't know yet
    with p.open("ab") as f:
        f.write(b"\1")  # half a sample
    assert repair(p, FS) == 1500
    assert read(str(p))[-1] == 1 << 21


def test_take_holds_exactly_what_was_captured(engine, feed, tmp_path):
    feed.send(ramp(0, 5000))  # before Record: not in the take
    info = engine.start_take([2, 0, 0], "Act 1: dress/run")
    for k in range(20):
        feed.send(ramp(5000 + k * 1200, 1200))
    engine.finish_take()
    feed.send(ramp(0, 5000))
    (take,) = engine.takes()
    assert take["id"] == info["id"] and take["id"].endswith("-Act_1_dress_run") and take["name"] == "Act 1: dress/run"
    assert take["complete"] and take["frames"] == 24000 and take["lost_frames"] == 0
    assert [t["file"] for t in take["tracks"]] == ["01_Pastor.wav", "03_Ch_3.wav"]
    folder = tmp_path / "rec" / take["id"]
    for t in take["tracks"]:
        want = np.arange(5000, 29000) + 100_000 * t["input"]
        np.testing.assert_array_equal(read(str(folder / t["file"])), want)
    assert take["tracks"][0]["peak_db"] == pytest.approx(20 * np.log10(28999 / (1 << 23)), abs=0.1)


def test_a_disk_too_slow_leaves_silence_and_keeps_time(engine, feed, monkeypatch, tmp_path):
    engine.start_take([0])
    write, frames = Take.write, FS * 12  # more than the buffer holds

    def stalled(self, block):
        monkeypatch.setattr(Take, "write", write)
        for at in range(1200, frames, 1200):
            feed.send(ramp(at, 1200))
        write(self, block)

    monkeypatch.setattr(Take, "write", stalled)
    feed.send(ramp(0, 1200))
    wait_until(lambda: engine._ring.written == frames)
    engine.finish_take()
    (take,) = engine.takes()
    assert take["frames"] == frames and FS < take["lost_frames"] < frames
    got = read(str(tmp_path / "rec" / take["id"] / "01_Pastor.wav"))
    assert set(np.unique(got - np.arange(frames) * (got != 0))) == {0}  # each sample is in its place, or silence
    assert np.count_nonzero(got == 0) == pytest.approx(take["lost_frames"], abs=1)


def test_refusals(engine, feed):
    with pytest.raises(RecordError, match="at least one"):
        engine.start_take([])
    with pytest.raises(RecordError, match="0 to 2"):
        engine.start_take([3])
    with pytest.raises(RecordError, match="not recording"):
        engine.finish_take()
    take = engine.start_take([0])
    with pytest.raises(RecordError, match="already"):
        engine.start_take([1])
    with pytest.raises(RecordError, match="still being recorded"):
        engine.delete_take(take["id"])
    assert engine.takes() == []


def test_full_disk(engine, feed, monkeypatch):
    engine.SYNC_S = 0.0
    engine.start_take([0])
    monkeypatch.setattr(engine.store, "free_bytes", lambda: int(1e8))
    feed.send(ramp(0, 1200))
    wait_until(lambda: engine.snapshot()["recording"] is None)
    assert "disk is full" in engine.snapshot()["error"]
    assert engine.takes()[0]["complete"]
    with pytest.raises(RecordError, match="full"):
        engine.start_take([0])


def test_write_error_ends_the_take(engine, feed, monkeypatch):
    def fail(self, block):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(Take, "write", fail)
    engine.start_take([0])
    feed.send(ramp(0, 1200))
    wait_until(lambda: engine.snapshot()["recording"] is None)
    assert engine.snapshot()["error"] == "recording stopped: Input/output error"


def test_stopping_the_server_finishes_the_take(feed, tmp_path):
    e = RecordEngine(RecordingConfig(dir=str(tmp_path)), feed, FS)
    e.start()
    e.start_take([1])
    feed.send(ramp(0, 1200))
    e.stop()
    assert TakeStore(tmp_path).list()[0]["frames"] == 1200


def test_unfinished_take_is_recovered(tmp_path):
    take = Take(tmp_path / "2026-01-01_19-00-00", "", [(0, "A"), (1, "B")], FS)
    take.write(np.full((2, 4800), 0.5, np.float32))
    for w in take._writers:
        w._f.flush()  # then the power goes
    store = TakeStore(tmp_path)
    assert store.list()[0]["frames"] == 0
    store.recover()
    (info,) = store.list()
    assert info["frames"] == 4800 and info["recovered"] and not info["complete"]
    assert len(read(str(store.track(info["id"], 1)))) == 4800


def test_levels_and_labels(engine, feed):
    feed.send(np.tile([0.5, 0.0, 1.0], (4800, 1)))
    wait_until(lambda: engine.snapshot()["inputs"][2]["peak_db"] == 0.0)
    assert [(i["label"], i["peak_db"]) for i in engine.snapshot()["inputs"][:2]] == [
        ("Pastor", -6.0),
        ("Lead / Vox", -120.0),
    ]


def test_config():
    with pytest.raises(ConfigError, match="recording.dir"):
        make_config(recording={"dir": " "})
    with pytest.raises(ConfigError, match="min_free_gb"):
        make_config(recording={"min_free_gb": 0})


def test_routes(engine, feed):
    c = create_app(make_config(), [RecordModule(engine)], start=False).test_client()
    assert c.get("/record").status_code == 200
    for bad in ({}, {"inputs": "all"}, {"inputs": [True]}, {"inputs": [0], "name": 3}, []):
        assert c.post("/api/record/start", json=bad).status_code == 400
    assert c.post("/api/record/stop").status_code == 409
    take = c.post("/api/record/start", json={"inputs": [0, 1], "name": "Run"}).json["take"]
    url = f"/api/record/takes/{take['id']}"
    feed.send(ramp(0, 9600))
    assert c.get(f"{url}/zip").status_code == 409  # still recording
    assert c.get("/api/record/state").json["recording"]["name"] == "Run"
    assert c.post("/api/record/stop").json == {"ok": True}

    assert [t["id"] for t in c.get("/api/record/takes").json["takes"]] == [take["id"]]
    track = c.get(f"{url}/tracks/1")
    assert len(read(io.BytesIO(track.data))) == 9600 and "02_Lead_Vox.wav" in track.headers["Content-Disposition"]
    track.close()  # as a server does once it is sent: the take can be deleted again
    with zipfile.ZipFile(io.BytesIO(c.get(f"{url}/zip").data)) as z:
        assert z.testzip() is None
        names = {n.split("/")[1] for n in z.namelist()}
        assert names == {"01_Pastor.wav", "02_Lead_Vox.wav", "take.json"}
        assert json.loads(z.read(f"{take['id']}/take.json"))["frames"] == 9600

    for missing in (f"{url}/tracks/2", "/api/record/takes/nope/zip", "/api/record/takes/../zip"):
        assert c.get(missing).status_code == 404
    assert c.post("/api/record/takes/%2e%2e/delete", json={"confirm": True}).status_code == 404
    assert c.post(f"{url}/delete", json={}).status_code == 400
    assert c.post(f"{url}/delete", json={"confirm": True}).json == {"ok": True}
    assert c.get("/api/record/takes").json["takes"] == []


def test_stop_ends_only_the_take_it_names(engine, feed):
    app = create_app(make_config(), [RecordModule(engine)], start=False)
    a, b = app.test_client(), app.test_client()
    start = lambda c: c.post("/api/record/start", json={"inputs": [0]}).json["take"]["id"]  # noqa: E731
    first = start(a)
    assert b.post("/api/record/stop", json={"id": first}).status_code == 200  # someone else stops it
    second = start(b)
    r = a.post("/api/record/stop", json={"id": first})  # the confirm that was left open
    assert r.status_code == 409 and "already ended" in r.json["error"]
    assert engine.snapshot()["recording"]["id"] == second and engine._to is None
    assert a.post("/api/record/stop", json={"id": 5}).status_code == 400
    # Several people stopping the same take: it ends once, and nothing else does.
    stop = lambda: app.test_client().post("/api/record/stop", json={"id": second}).status_code  # noqa: E731
    codes = at_once([stop] * 4)
    assert 200 in codes and set(codes) <= {200, 409}
    assert engine.snapshot()["recording"] is None and len(engine.takes()) == 2
    start(a)
    assert a.post("/api/record/stop").json == {"ok": True}  # no id: whatever is recording


def _big_take(engine):
    """A finished take far larger than the sockets' buffers (holes: no disk used)."""
    take = Take(engine.store.new_folder("Big"), "Big", [(0, "A"), (1, "B")], FS)
    take.skip(FS * 400)
    take.finish()
    return take.folder.name


@pytest.mark.parametrize("what", ["zip", "tracks/0"])
def test_a_take_being_downloaded_is_not_deleted(engine, what):
    app = create_app(make_config(), [RecordModule(engine)], start=False)
    url = f"/api/record/takes/{_big_take(engine)}"
    client = app.test_client()
    delete = lambda: client.post(f"{url}/delete", json={"confirm": True})  # noqa: E731
    count = lambda: sum(engine.store._downloads.values())  # noqa: E731
    with serving(app) as port:
        for _ in range(2):  # a client that goes away mid-download, twice
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(f"GET {url}/{what} HTTP/1.0\r\n\r\n".encode())
                assert s.recv(1000).startswith(b"HTTP/1.")
                assert count() == 1
                r = delete()
                assert r.status_code == 409 and "downloading" in r.json["error"]
                assert engine.takes()
            wait_until(lambda: count() == 0)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(f"HEAD {url}/{what} HTTP/1.0\r\n\r\n".encode())  # a body never started
            while s.recv(1000):
                pass
        wait_until(lambda: count() == 0)
    assert delete().json == {"ok": True}
    assert engine.takes() == [] and delete().status_code == 404


def test_a_download_that_fails_lets_go_of_the_take(engine, monkeypatch):
    client = create_app(make_config(), [RecordModule(engine)], start=False).test_client()
    take = _big_take(engine)
    url = f"/api/record/takes/{take}"

    def fail(folder):
        yield b"PK"
        raise OSError(5, "Input/output error")

    monkeypatch.setattr("tf_daemon.record.takes._zip", fail)
    with pytest.raises(OSError):
        client.get(f"{url}/zip").get_data()
    assert client.get(f"{url}/tracks/7").status_code == 404
    (engine.store.root / take / "02_B.wav").unlink()
    assert client.get(f"{url}/tracks/1").status_code == 404
    assert sum(engine.store._downloads.values()) == 0
    assert client.post(f"{url}/delete", json={"confirm": True}).status_code == 200


def test_downloads_and_deletes_at_once_never_break_a_zip(engine, feed):
    app = create_app(make_config(), [RecordModule(engine)], start=False)
    for _ in range(5):
        take = Take(engine.store.new_folder("x"), "x", [(0, "A")], FS)
        take.write(np.full((1, 48000), 0.5, np.float32))
        take.finish()
        url = f"/api/record/takes/{take.folder.name}"

        def download(url=url):
            with app.test_client().get(f"{url}/zip") as r:
                if r.status_code == 404:
                    return True
                with zipfile.ZipFile(io.BytesIO(r.data)) as z:
                    return z.testzip() is None and len(z.namelist()) == 2

        delete = lambda url=url: app.test_client().post(f"{url}/delete", json={"confirm": True}).status_code  # noqa: E731
        results = at_once([download, delete, download, delete])
        assert results[0] and results[2] and {results[1], results[3]} <= {200, 404, 409}
