"""The optional PIN (tf_daemon/pin.py), at the routes with two or more devices. Each test has an app
and a PIN file of its own: never the demo server the live tests share.
"""

from __future__ import annotations

import json
import stat
import threading

import pytest
from helpers import make_config

from tf_daemon import pin as pin_module
from tf_daemon.app import build_modules, create_app
from tf_daemon.pin import MUTE_AND_CANCEL, OPEN, TRIES_ALL, TRIES_EACH, WINDOW_S, Pin, TooManyTries, WrongPin

PIN = "482913"
IGNORE = ("/api/audio/rings/ignore", {"freq": 2500})  # a change that needs no hardware


@pytest.fixture
def make(tmp_path):
    """``make()``: the app with everything simulated, on this test's PIN file (again: a restart)."""

    def build():
        cfg_file = tmp_path / "config.toml"
        if not cfg_file.exists():
            cfg_file.write_text(f'[server]\npin_file = "{tmp_path / "pin.json"}"\n')
        cfg = make_config(
            server={"pin_file": str(tmp_path / "pin.json")},
            rf={"source": "demo"},
            qlxd={"source": "demo", "state_file": str(tmp_path / "q.json")},
            tf5={"source": "demo"},
            vocal={"enabled": True, "auto_allowed": True, "profiles_file": str(tmp_path / "p.json")},
            recording={"dir": str(tmp_path / "rec")},
        )
        return create_app(cfg, build_modules(cfg), start=False, config_path=cfg_file)

    return build


@pytest.fixture
def app(make):
    return make()


def change(client) -> int:
    path, body = IGNORE
    return client.post(path, json=body).status_code


def set_pin(app, pin=PIN):
    """A device that has set the PIN, so is unlocked."""
    c = app.test_client()
    assert c.put("/api/pin", json={"pin": pin}).status_code == 200
    return c


def test_without_a_pin_nothing_is_asked(app, tmp_path):
    assert change(app.test_client()) == 200
    assert not (tmp_path / "pin.json").exists()


def test_a_device_looks_freely_and_changes_after_entering_it_once(app):
    owner, other = set_pin(app), app.test_client()
    assert change(owner) == 200
    for path in ("/", "/config", "/api/status", "/api/audio/rings", "/api/system/config", "/api/vocal/ringout"):
        assert other.get(path).status_code == 200, path
    r = other.post(IGNORE[0], json=IGNORE[1])
    assert r.status_code == 401 and r.get_json()["pin"] is True and r.get_json()["ok"] is False
    assert other.post("/api/pin/unlock", json={"pin": PIN}).status_code == 200
    assert change(other) == 200
    assert change(app.test_client()) == 401  # a third one isn't let in by that


def test_every_route_that_changes_something_is_refused(app):
    """Asked of the app itself, so a route added later is covered too."""
    set_pin(app)
    locked, asked = app.test_client(), 0
    adapter = app.url_map.bind("localhost")
    for rule in app.url_map.iter_rules():
        for method in rule.methods & {"POST", "PUT", "DELETE", "PATCH"}:
            if rule.rule in OPEN:
                continue
            path = adapter.build(rule.endpoint, {a: 0 if "int:" in rule.rule else "x" for a in rule.arguments}, method)
            r = locked.open(path, method=method, json={"confirm": True})
            assert r.status_code == 401, (method, rule.rule)
            asked += 1
    assert asked >= 35
    assert locked.post("/api/nothing/here", json={}).status_code == 401


def test_what_stays_open_changes_nothing(app):
    assert OPEN == {
        "/api/people/here",
        "/api/people/bye",
        "/api/pin/unlock",
        "/api/system/check",
        "/api/vocal/ringout/watch",
    }


def test_mute_and_cancel_of_a_running_ring_out_never_asks(app, monkeypatch):
    from tf_daemon.vocal.ringout import RingOut

    set_pin(app)
    locked = app.test_client()
    called = []
    monkeypatch.setattr(RingOut, "abort", lambda self, *a, **k: called.append(1) or {})
    assert locked.post(MUTE_AND_CANCEL).status_code == 401  # nothing runs: it would only mute people
    monkeypatch.setattr(RingOut, "running", property(lambda self: True))
    assert locked.post(MUTE_AND_CANCEL).status_code == 200 and called == [1]
    assert locked.post("/api/vocal/ringout/finish").status_code == 401
    assert locked.post("/api/vocal/ringout/unmute").status_code == 401


def test_the_pin_is_told_to_nobody(app, tmp_path, caplog):
    with caplog.at_level("DEBUG"):
        owner, other = set_pin(app), app.test_client()
        other.set_cookie("tf_device", "a" * 32)
        assert other.post("/api/pin/unlock", json={"pin": "111111"}).status_code == 403
        owner.post("/api/pin/unlock", json={"pin": PIN})
    stored = json.loads((tmp_path / "pin.json").read_text())
    secrets_ = [PIN, stored["hash"], stored["salt"]]
    seen = [caplog.text, (tmp_path / "pin.json").read_text().replace(stored["hash"], "").replace(stored["salt"], "")]
    for rule in app.url_map.iter_rules():  # everything a device that hasn't entered it can read
        if "GET" in rule.methods and not rule.arguments and not getattr(rule, "websocket", False):
            if rule.rule != "/api/system/refs":  # asks the update server
                seen.append(other.get(rule.rule).get_data(as_text=True))
    seen.append(other.post("/api/people/here", json={"tab": "a", "path": "/"}).get_data(as_text=True))
    assert len(seen) > 20
    for text in seen:
        assert not any(s in text for s in secrets_)
    assert stat.S_IMODE((tmp_path / "pin.json").stat().st_mode) == 0o600


def test_the_config_page_cannot_be_used_to_get_round_it(app):
    set_pin(app)
    locked = app.test_client()
    assert locked.put("/api/system/setting", json={"key": "server.pin_file", "value": ""}).status_code == 401
    assert locked.put("/api/system/config", json={"text": ""}).status_code == 401
    assert locked.put("/api/pin", json={"pin": ""}).status_code == 401
    assert change(locked) == 401


def test_the_session_cookie_is_random_and_out_of_reach_of_scripts(app):
    set_pin(app)
    cookies = set()
    for _ in range(3):
        r = app.test_client().post("/api/pin/unlock", json={"pin": PIN})
        header = r.headers["Set-Cookie"]
        assert "HttpOnly" in header and "SameSite=Strict" in header
        cookies.add(header.split(";")[0])
        assert len(header.split(";")[0]) > len("tf_session=") + 40
    assert len(cookies) == 3
    made_up = app.test_client()
    made_up.set_cookie("tf_session", "x" * 43)
    assert change(made_up) == 401


def test_changing_or_removing_the_pin_locks_or_frees_the_others(app):
    owner, other = set_pin(app), app.test_client()
    other.post("/api/pin/unlock", json={"pin": PIN})
    assert owner.put("/api/pin", json={"pin": "7777"}).status_code == 200
    assert change(owner) == 200 and change(other) == 401
    assert other.post("/api/pin/unlock", json={"pin": PIN}).status_code == 403  # the old one
    assert owner.put("/api/pin", json={"pin": ""}).status_code == 200
    assert change(other) == 200 and change(app.test_client()) == 200


def test_it_survives_a_restart_and_everyone_enters_it_again(make):
    owner = set_pin(make())
    again = make()
    c = again.test_client()
    c.set_cookie("tf_session", owner.get_cookie("tf_session").value)
    assert change(c) == 401
    assert c.post("/api/pin/unlock", json={"pin": PIN}).status_code == 200 and change(c) == 200


def test_a_damaged_file_locks_rather_than_opens(make, tmp_path):
    (tmp_path / "pin.json").write_text("{}")
    c = make().test_client()
    assert change(c) == 401
    for guess in ("", "0000", PIN):
        assert c.post("/api/pin/unlock", json={"pin": guess}).status_code == 403


@pytest.mark.parametrize("bad", ["123", "1" * 13, "12a4", "١٢٣٤", 1234, None, ["1234"], {"a": 1}, "1234\n"])
def test_only_digits_make_a_pin(app, bad):
    c = app.test_client()
    assert c.put("/api/pin", json={"pin": bad}).status_code == 400
    assert change(c) == 200


def test_no_pin_file_means_no_pins():
    app = create_app(make_config(server={"pin_file": ""}), [], start=False)
    c = app.test_client()
    assert c.put("/api/pin", json={"pin": PIN}).status_code == 400
    c.set_cookie("tf_device", "a" * 32)
    said = c.post("/api/people/here", json={"tab": "a", "path": "/"}).get_json()["pin"]
    assert said == {"available": False, "set": False, "unlocked": True}


def test_a_form_on_another_site_cannot_set_or_enter_it(app):
    """A page elsewhere can only send a plain form or text: neither is read."""
    c = app.test_client()
    body = json.dumps({"pin": PIN})
    assert c.put("/api/pin", data=body, content_type="text/plain").status_code == 400
    set_pin(app)
    assert c.post("/api/pin/unlock", data=body, content_type="text/plain").status_code == 403


@pytest.fixture
def quick_hash(monkeypatch):
    """The limits, without a real scrypt for each of many tries."""
    monkeypatch.setattr(pin_module, "_hash", lambda pin, salt: b"h" + pin.encode() + salt)


def test_wrong_tries_are_limited_per_address_and_in_all(tmp_path, quick_hash):
    now = [1000.0]
    pin = Pin(tmp_path / "pin.json", clock=lambda: now[0])
    pin.set(PIN, None)
    for _ in range(TRIES_EACH):
        with pytest.raises(WrongPin):
            pin.unlock("0000", "10.0.0.1")
    with pytest.raises(TooManyTries) as e:
        pin.unlock(PIN, "10.0.0.1")  # not even the right one
    assert e.value.wait_s == WINDOW_S
    assert pin.unlock(PIN, "10.0.0.2")  # somebody else isn't held up
    now[0] += WINDOW_S
    assert pin.unlock(PIN, "10.0.0.1")
    for i in range(TRIES_ALL):  # many addresses
        with pytest.raises(WrongPin):
            pin.unlock("0000", f"10.0.1.{i}")
    with pytest.raises(TooManyTries):
        pin.unlock("0000", "10.0.2.1")
    assert len(pin._wrong) == TRIES_ALL


def test_the_route_says_how_long_to_wait(app, quick_hash):
    set_pin(app)
    c = app.test_client()
    for _ in range(TRIES_EACH):
        assert c.post("/api/pin/unlock", json={"pin": "0000"}).status_code == 403
    r = c.post("/api/pin/unlock", json={"pin": PIN})
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= WINDOW_S + 1


def test_two_devices_setting_the_first_pin_at_once(tmp_path):
    """One wins; the other has to enter that one."""
    pin = Pin(tmp_path / "pin.json")
    won, lost = [], []

    def go(p):
        try:
            won.append((p, pin.set(p, None)))
        except PermissionError:
            lost.append(p)

    threads = [threading.Thread(target=go, args=(p,)) for p in ("1111", "2222")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == len(lost) == 1
    assert pin.unlocked(won[0][1])
    assert Pin(tmp_path / "pin.json").unlock(won[0][0], "a")


def test_a_session_ends_and_the_list_is_bounded(tmp_path, quick_hash):
    now = [0.0]
    pin = Pin(tmp_path / "pin.json", clock=lambda: now[0])
    token = pin.set(PIN, None)
    now[0] = pin_module.SESSION_S - 1
    assert pin.unlocked(token)
    now[0] += 2
    assert not pin.unlocked(token)
    for _ in range(pin_module.MAX_SESSIONS + 10):
        pin.unlock(PIN, "a")
    assert len(pin._sessions) == pin_module.MAX_SESSIONS
