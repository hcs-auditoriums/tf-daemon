"""Who changed what (tf_daemon/activity.py): the notes each successful change leaves."""

from __future__ import annotations

import threading

import pytest
from helpers import make_config, wait_until

from tf_daemon.activity import CHANGES, KEEP, NOT_CHANGES, SAME_S, Activity
from tf_daemon.app import build_modules, create_app
from tf_daemon.people import COOKIE


@pytest.fixture
def app(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("")
    cfg = make_config(
        rf={"source": "demo"},
        qlxd={"source": "demo", "state_file": str(tmp_path / "q.json")},
        tf5={"source": "demo"},
        vocal={"enabled": True, "auto_allowed": True, "profiles_file": str(tmp_path / "p.json")},
        recording={"dir": str(tmp_path / "rec")},
        channels=[{"index": 0, "label": "Pastor"}],
    )
    app = create_app(cfg, build_modules(cfg), start=False, config_path=cfg_file)
    yield app
    app.extensions.get("tf_stop", lambda: None)()


def device(app, n: int, name: str):
    c = app.test_client()
    c.set_cookie(COOKIE, f"{n:032x}")
    assert here(c, name=name)["name"] == name
    return c


def here(client, **body):
    return client.post("/api/people/here", json={"tab": "a", "path": "/", **body}).get_json()


def test_every_route_that_changes_something_is_described(app):
    """A new POST / PUT / DELETE route: say in activity.py what it changes, or that it doesn't."""
    rules = {r.rule for r in app.url_map.iter_rules() if r.methods & {"POST", "PUT", "DELETE", "PATCH"}}
    assert rules - set(CHANGES) - NOT_CHANGES == set()
    assert set(CHANGES) - rules == set()  # none left for a route that is gone


def test_one_device_sees_what_another_changed(app):
    a, b = device(app, 1, "iPad 2"), device(app, 2, "Booth")
    assert a.post("/api/audio/rings/ignore", json={"freq": 2500}).status_code == 200
    assert a.post("/api/audio/reset-peak", json={"channel": 0}).status_code == 200
    changes = here(b)["changes"]
    assert [(c["name"], c["what"], c["you"]) for c in changes] == [
        ("iPad 2", "Pastor peak hold reset", False),
        ("iPad 2", "Ring 2500 Hz ignored", False),
    ]
    assert changes[0]["age_s"] >= 0
    here(a, name="Stage left")  # a new name shows on its earlier changes too
    assert {c["name"] for c in here(b)["changes"]} == {"Stage left"}
    assert here(a)["changes"][0]["you"]


def test_refused_requests_and_reads_leave_no_note(app):
    a = device(app, 1, "iPad")
    assert a.post("/api/audio/rings/ignore", json={"freq": "x"}).status_code == 400
    assert a.put("/api/tf5/fader/0", json={"level": 0}).status_code == 400  # not confirmed
    assert a.get("/api/audio/rings").status_code == 200
    assert here(a)["changes"] == []


def test_the_config_and_settings_values_are_never_noted(app):
    a = device(app, 1, "iPad")
    assert a.put("/api/system/setting", json={"key": "tf5.password", "value": "hunter2"}).status_code == 200
    save = {"text": '[tf5]\npassword = "hunter2"\n', "version": a.get("/api/system/config").get_json()["version"]}
    assert a.put("/api/system/config", json=save).status_code == 200
    answer = here(a)
    assert [c["what"] for c in answer["changes"]] == ["config.toml edited", "Setting tf5.password"]
    assert "hunter2" not in str(answer)


def test_the_rf_page_learns_who_last_touched_the_sweep(app):
    a, b = device(app, 1, "iPad"), device(app, 2, "Booth")
    assert here(b)["sweep"] is None
    assert a.post("/api/rf/connect").status_code == 200
    assert a.post("/api/rf/scan/start", json={"start_hz": 470_000_000, "stop_hz": 608_000_000}).status_code == 200
    assert b.post("/api/rf/reset-peak").status_code == 200  # not the sweep's settings
    sweep = here(b)["sweep"]
    assert (sweep["name"], sweep["what"], sweep["you"]) == ("iPad", "RF sweep 470–608 MHz", False)
    assert b.post("/api/rf/scan/stop").status_code == 200
    assert here(b)["sweep"]["what"] == "RF sweep stopped" and here(b)["sweep"]["you"]
    a.post("/api/rf/disconnect")


def described(rule: str, body=None, **args) -> str:
    a = Activity(["Pastor", "Lead Vox"].__getitem__)
    a.record(rule, body, args, "d", "iPad")
    return a.recent()[0].what


@pytest.mark.parametrize(
    ("rule", "body", "args", "what"),
    [
        ("/api/tf5/fader/<int:usb>", {"level": -500}, {"usb": 0}, "Pastor fader"),
        ("/api/tf5/fader/<int:usb>", {"on": 0}, {"usb": 0}, "Pastor off"),
        ("/api/tf5/fader/<int:usb>", {"on": 1}, {"usb": 1}, "Lead Vox on"),
        ("/api/tf5/eq/<int:usb>", {"changes": []}, {"usb": 1}, "Lead Vox EQ"),
        ("/api/tf5/strip/<int:usb>", {"section": "gate"}, {"usb": 0}, "Pastor gate"),
        ("/api/vocal/auto", {"channel": 0, "on": False}, {}, "Pastor auto EQ off"),
        ("/api/vocal/auto", {"channel": 0, "confirm": True}, {}, "Pastor auto EQ on"),
        ("/api/vocal/profiles/copy", {"channel": 0, "from": 1}, {}, "Pastor EQ copied from Lead Vox"),
        (
            "/api/vocal/ringout/start",
            {"mics": [{"channel": 0}, {"channel": 1}]},
            {},
            "Ring-out started: Pastor, Lead Vox",
        ),
        ("/api/audio/rings/unignore", None, {}, "All rings no longer ignored"),
        ("/api/vocal/stop", {"channel": "nonsense"}, {}, "Input ? mic check stopped"),
        ("/api/tf5/eq/<int:usb>", {}, {"usb": 7}, "Input 8 EQ"),
    ],
)
def test_changes_read_as_a_person_would_say_them(rule, body, args, what):
    assert described(rule, body, **args) == what


def test_a_drag_is_one_line_per_device_and_the_list_is_bounded():
    now = [0.0]
    a = Activity(["Pastor"].__getitem__, clock=lambda: now[0])
    fader = "/api/tf5/fader/<int:usb>"
    for i in range(100):
        now[0] = i / 10
        a.record(fader, {"level": i}, {"usb": 0}, "one", "iPad")
        a.record(fader, {"level": i}, {"usb": 0}, "two", "Booth")
    assert [(c.name, a.age(c)) for c in a.recent()] == [("Booth", 0), ("iPad", 0)]
    now[0] += SAME_S + 1  # later: a new change
    a.record(fader, {"level": 0}, {"usb": 0}, "one", "iPad")
    assert len(a.recent()) == 3
    for i in range(KEEP * 2):
        a.record("/api/audio/rings/ignore", {"freq": 100 + i}, {}, "one", "iPad")
    assert len(a.recent()) == KEEP


def test_two_requests_at_once_are_both_noted(app):
    clients = [device(app, i, f"Device {i}") for i in range(1, 9)]
    threads = [threading.Thread(target=c.post, args=("/api/audio/rings/clear",)) for c in clients]
    for t in threads:
        t.start()
    wait_until(lambda: len(here(clients[0])["changes"]) == 8)
    for t in threads:
        t.join()


@pytest.mark.parametrize(
    ("rule", "body", "args", "what"),
    [
        ("/api/tf5/mix/strip/<key>", {"level": -500}, {"key": "aux2"}, "AUX2 fader"),
        ("/api/tf5/mix/strip/<key>", {"on": 0}, {"key": "st"}, "ST off"),
        ("/api/tf5/mix/mute/<int:g>", {"on": 1}, {"g": 0}, "Mute master 1 on"),
        ("/api/tf5/mix/geq/<key>", {"gains": {"14": -400}}, {"key": "aux2"}, "AUX2 GEQ"),
        ("/api/tf5/param", {"func": "FX"}, {}, "FX settings"),
        ("/api/tf5/param", {"func": ["odd"]}, {}, "Desk settings"),
    ],
)
def test_the_mix_and_desk_pages_changes_in_words(rule, body, args, what):
    log = Activity(lambda i: f"In {i}")
    log.record(rule, body, args, "a", "iPad")
    assert [c.what for c in log.recent()] == [what]
