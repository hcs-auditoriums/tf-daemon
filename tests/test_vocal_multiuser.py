"""Several people using the vocal assist at once: two clients on the routes, as two pages. The
ring-out runs on the simulated stage offline (offline.ringout_rig)."""

import threading

import pytest
from flask import Flask
from flask_sock import Sock
from helpers import make_config, wait_until
from offline import FS, PAGE, ringout_rig

from tf_daemon.vocal import ringout as ro
from tf_daemon.vocal.auto import AutoEQ
from tf_daemon.vocal.module import VocalModule

OTHER = "page-b"
MICS = {"mics": [{"channel": 0}], "confirm": True}


class Page:
    """One person's page: its own client, sending its id like the real one."""

    def __init__(self, app, page):
        self.client, self.page = app.test_client(), page

    def post(self, path, **body):
        r = self.client.post(f"/api/vocal/{path}", json={"page": self.page, **body})
        return r.status_code, r.get_json()

    def poll(self):
        return self.client.get(f"/api/vocal/ringout?page={self.page}").get_json()


@pytest.fixture
def rig():
    """(desk, engine, module, page A, page B); the ring-out's loop runs in stream time."""
    desk, eng, r = ringout_rig(pa_leak_db=-40.0)  # no feedback in reach: it just ramps
    cfg = make_config(vocal={"enabled": True, "auto_allowed": True}).vocal
    vm = VocalModule(cfg, eng, FS, desk, mains=(32, 33))
    vm.ringout, vm.checks = r, r.checks
    vm.auto = AutoEQ(vm.checks, desk, max_cut_db=6.0, max_boost_db=3.0)
    app = Flask(__name__)
    vm.register(app, Sock(app))
    yield desk, eng, vm, Page(app, PAGE), Page(app, OTHER)
    r.close()


def ramping(desk, vm):
    return lambda: vm.ringout.status()["mics"][0]["state"] == "ringing out" and desk.level > -2000


# ---------------------------------------------------------------- ring-out: ending it


def test_cancel_after_done_changes_nothing(rig):
    desk, _, vm, a, b = rig
    session = a.post("ringout/start", **MICS)[1]["id"]
    assert b.poll()["id"] == session
    assert a.post("ringout/finish", id=session)[0] == 200
    desk.level, desk.on, desk.raw["PEQ/Bank/Band:0/Gain"] = -300, 1, 100  # the show goes on
    n = len(desk.fader_writes)
    for body in ({"id": session}, {}):  # a stale page; a client that sends no id
        status, reply = b.post("ringout/abort", **body)
        assert status == 400 and "over" in reply["error"]
    assert (desk.level, desk.on, desk.raw["PEQ/Bank/Band:0/Gain"]) == (-300, 1, 100)
    assert len(desk.fader_writes) == n and vm.ringout.phase == "finished"


def test_a_stale_page_cannot_end_a_newer_ring_out(rig):
    desk, _, vm, a, b = rig
    old = a.post("ringout/start", **MICS)[1]["id"]
    a.post("ringout/finish", id=old)
    new = a.post("ringout/start", **MICS)[1]["id"]
    assert new != old
    for path in ("abort", "finish", "watch", "unmute"):
        assert b.post(f"ringout/{path}", id=old)[0] == 400
    assert vm.ringout.running
    assert b.post("ringout/abort")[0] == 200  # no id: whatever runs is muted
    assert vm.ringout.phase == "aborted" and desk.on == 0
    assert b.post("ringout/unmute", id=old)[0] == 400 and desk.on == 0
    assert b.post("ringout/unmute", id=new)[0] == 200 and desk.on == 1


def test_mute_and_cancel_wins_over_a_done_in_progress(rig):
    desk, _, vm, a, b = rig
    r = vm.ringout
    a.post("ringout/start", **MICS)
    wait_until(ramping(desk, vm), timeout=60)
    join, finishing, cancelled = r._join, threading.Event(), threading.Event()

    def held_join():  # Done has claimed the end, and hasn't put the faders back yet
        join()
        if threading.current_thread() is done:
            finishing.set()
            assert cancelled.wait(30)

    done = threading.Thread(target=lambda: a.post("ringout/finish"))
    r._join = held_join
    done.start()
    assert finishing.wait(30)
    assert b.post("ringout/abort")[0] == 200
    cancelled.set()
    done.join(30)
    assert r.phase == "aborted" and desk.on == 0 and desk.level == -1000  # and it stays muted


def test_of_two_overlapping_starts_one_wins(rig):
    desk, _, vm, a, b = rig
    eq, reading, answered, replies = desk.eq, threading.Event(), threading.Event(), []

    def slow_eq(usb):  # A's start is still reading the desk until B's has been answered
        if threading.current_thread() is first:
            reading.set()
            assert answered.wait(30)
        return eq(usb)

    desk.eq = slow_eq
    first = threading.Thread(target=lambda: replies.append(a.post("ringout/start", **MICS)))
    first.start()
    assert reading.wait(30)
    status, reply = b.post("ringout/start", **MICS)
    answered.set()
    first.join(30)
    assert status == 400 and "already running" in reply["error"]
    assert replies[0][0] == 200 and a.poll()["mine"] and not b.poll()["mine"]


# ---------------------------------------------------------------- ring-out: who is watching


def polled_by(eng, *pages):
    """The loop's sleep: the stage moves on, and only ``pages`` poll."""

    def sleep(seconds):
        eng.run(max(seconds, 0.05))
        for p in pages:
            p.poll()

    return sleep


def test_only_the_starting_page_keeps_it_running(rig, monkeypatch):
    monkeypatch.setattr(ro, "HEARTBEAT_S", 0.4)  # the same timeout, sooner (stream time)
    desk, eng, vm, a, b = rig
    r = vm.ringout
    r._sleep = polled_by(eng, b)  # A is gone; B's page still polls to show the popup
    a.post("ringout/start", **MICS)
    seen = b.poll()
    assert seen["mine"] is False and seen["watching"] is False
    wait_until(lambda: not r.running, timeout=60)
    assert r.phase == "stopped" and "stopped watching" in r.message
    assert desk.level == -1000 and desk.on == 1


def test_a_page_that_keeps_watching_takes_over(rig, monkeypatch):
    monkeypatch.setattr(ro, "HEARTBEAT_S", 0.4)
    desk, eng, vm, a, b = rig
    r = vm.ringout
    r._sleep = polled_by(eng, a)
    session = a.post("ringout/start", **MICS)[1]["id"]
    status, seen = b.post("ringout/watch", id=session)
    assert status == 200 and seen["watching"] and not seen["mine"]
    r._sleep = polled_by(eng, b)  # A leaves
    t0 = eng.t
    wait_until(lambda: eng.t > t0 + 1.0 or not r.running, timeout=60)
    assert r.running, r.message
    r._sleep = lambda s: eng.run(max(s, 0.05))  # B leaves too
    wait_until(lambda: not r.running, timeout=60)
    assert "stopped watching" in r.message and desk.level == -1000


def test_a_ring_out_needs_a_page_to_watch_it(rig):
    _, _, vm, a, _ = rig
    status, reply = a.post("ringout/start", **{**MICS, "page": None})
    assert status == 400 and "page" in reply["error"] and not vm.ringout.running


# ---------------------------------------------------------------- mic checks and auto EQ


def session_of(vm):
    return dict(vm.checks.sessions()).get(0)


def test_another_pages_session_is_replaced_only_when_told_to(rig):
    _, _, vm, a, b = rig
    assert a.post("start", channel=0, live=True)[0] == 200
    mine = session_of(vm)
    for path, body in (("start", {}), ("start", {"live": True}), ("clear", {}), ("clear", {"page": None})):
        status, reply = b.post(path, channel=0, **body)
        assert status == 409 and reply["taken"] and "listening" in reply["error"]
        assert session_of(vm) is mine and mine.running
    assert b.post("start", channel=0, replace=True)[0] == 200
    assert session_of(vm) is not mine and session_of(vm).page == OTHER
    assert b.post("start", channel=0)[0] == 200  # its own: no question
    assert b.post("clear", channel=0)[0] == 200 and session_of(vm) is None


def test_another_pages_suggestion_is_kept_but_a_failed_check_is_not(rig):
    _, _, vm, a, b = rig
    a.post("start", channel=0)
    s = session_of(vm)
    s.state, s.result = "done", {"ok": True}
    status, reply = b.post("clear", channel=0)
    assert status == 409 and "suggestion" in reply["error"] and session_of(vm) is s
    s.state, s.result = "error", {"ok": False, "error": "not enough speech"}
    assert b.post("start", channel=0)[0] == 200


def test_listening_is_left_alone_during_a_ring_out(rig):
    _, _, vm, a, b = rig
    a.post("ringout/start", **MICS)
    s = session_of(vm)
    for path in ("start", "stop", "clear"):
        status, reply = b.post(path, channel=0, replace=True)
        assert status == 400 and "ring-out" in reply["error"]
    assert session_of(vm) is s and s.running


def test_turning_auto_on_twice_keeps_the_undo_point(rig):
    desk, _, vm, a, b = rig
    gain = "PEQ/Bank/Band:1/Gain"
    assert a.post("auto", channel=0, on=True, confirm=True)[0] == 200
    desk.raw[gain] = vm.auto._channels[0].known[gain] = -300  # what auto EQ did since
    before = vm.auto.state(0)
    status, reply = b.post("auto", channel=0, on=True, confirm=True)
    assert status == 200 and reply["on"]
    assert vm.auto.state(0) == before
    assert b.post("auto/undo", channel=0, confirm=True)[0] == 200
    assert desk.raw[gain] == 0


def test_auto_undo_leaves_a_band_someone_else_changed(rig):
    desk, _, vm, a, b = rig
    before = dict(desk.raw)
    assert a.post("auto", channel=0, on=True, confirm=True)[0] == 200
    known = vm.auto._channels[0].known  # what auto EQ did:
    for path, value in {
        "PEQ/Bank/Band:0/Frequency": 8000,
        "PEQ/Bank/Band:0/Gain": -300,
        "PEQ/Bank/Band:1/Gain": -200,
    }.items():
        desk.raw[path] = known[path] = value
    desk.raw["PEQ/Bank/Band:0/Gain"] = -600  # someone deepens one of its notches
    status, reply = b.post("auto/undo", channel=0, confirm=True)
    assert status == 200 and reply["kept"] == 1
    theirs = {"PEQ/Bank/Band:0/Frequency": 8000, "PEQ/Bank/Band:0/Gain": -600}
    assert desk.raw == {**before, **theirs}  # their notch stays where it was; the rest is back
    desk.raw["PEQ/Bank/Band:1/Gain"] = 100  # and an edit after the undo survives a second one
    b.post("auto/undo", channel=0, confirm=True)
    assert desk.raw == {**before, **theirs, "PEQ/Bank/Band:1/Gain": 100}


def test_auto_asks_before_ending_another_pages_mic_check(rig):
    _, _, vm, a, b = rig
    a.post("start", channel=0)
    status, reply = b.post("auto", channel=0, on=True, confirm=True)
    assert status == 409 and reply["taken"] and not session_of(vm).live
    assert b.post("auto", channel=0, on=True, confirm=True, replace=True)[0] == 200
    assert session_of(vm).live and vm.auto.state(0)["on"]
    assert a.post("clear", channel=0)[0] == 409  # the listening it started is B's...
    assert b.post("clear", channel=0)[0] == 200  # ... and B isn't asked about it
