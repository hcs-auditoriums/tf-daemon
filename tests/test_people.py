"""Who is connected (tf_daemon/people.py), at the routes with two or more devices."""

from __future__ import annotations

import pytest
from helpers import make_config

from tf_daemon.app import create_app
from tf_daemon.people import COOKIE, GONE_S, MAX_DEVICES, MAX_NAME, People, clean_name


@pytest.fixture
def app():
    return create_app(make_config(), [], start=False)


def device(app, n: int):
    """A browser: its own cookies, the device id ``n``."""
    c = app.test_client()
    c.set_cookie(COOKIE, f"{n:032x}")
    return c


def here(client, tab="a", path="/", **body):
    r = client.post("/api/people/here", json={"tab": tab, "path": path, **body})
    assert r.status_code == 200
    return r.get_json()


def test_devices_see_each_other_and_their_pages(app):
    a, b = device(app, 1), device(app, 2)
    assert here(a, kind="iPad")["people"] == [{"name": "iPad", "pages": ["Audio"], "you": True}]
    got = here(b, path="/rf", kind="iPad")
    assert got["name"] == "iPad 2"
    assert got["people"] == [
        {"name": "iPad 2", "pages": ["RF"], "you": True},
        {"name": "iPad", "pages": ["Audio"], "you": False},
    ]
    assert f"{1:032x}" not in str(got)  # another device's id would let a page pass for it


def test_two_tabs_are_one_device_and_closing_the_last_one_leaves(app):
    a, b = device(app, 1), device(app, 2)
    here(a, tab="one", kind="Mac")
    here(a, tab="two", path="/rf")
    assert [p["pages"] for p in here(b)["people"] if not p["you"]] == [["Audio", "RF"]]
    a.post("/api/people/bye", json={"tab": "one"})
    assert [p["pages"] for p in here(b)["people"] if not p["you"]] == [["RF"]]
    a.post("/api/people/bye", json={"tab": "two"})
    assert [p for p in here(b)["people"] if not p["you"]] == []


def test_a_device_that_goes_quiet_drops_off_within_a_minute():
    now = [0.0]
    people = People(clock=lambda: now[0])
    people.here("a", "t", "/", "iPad")
    now[0] = 20
    people.here("b", "t", "/rf", "iPhone")
    assert len(people.present("b")) == 2
    now[0] = GONE_S + 1
    assert [p["name"] for p in people.present("b")] == ["iPhone"]
    assert GONE_S < 60
    assert people.here("a", "t", "/", "iPad") == "iPad"  # back, still called the same


def test_renaming_shows_to_the_others_and_names_are_cleaned(app):
    a, b = device(app, 1), device(app, 2)
    assert here(a, name="  Sound\n desk\u202e ")["name"] == "Sound desk"
    assert "Sound desk" in [p["name"] for p in here(b)["people"]]
    assert here(a, name="x" * 500)["name"] == "x" * MAX_NAME
    assert here(a, name=" \x00 ")["name"] == "x" * MAX_NAME  # nothing left: keeps the old one
    assert clean_name(["no"]) == ""


def test_a_page_that_does_not_say_who_it_is_is_refused(app):
    assert app.test_client().post("/api/people/here", json={"tab": "a"}).status_code == 400
    bad = app.test_client()
    bad.set_cookie(COOKIE, "<script>")
    assert bad.post("/api/people/here", json={"tab": "a"}).status_code == 400
    assert device(app, 1).post("/api/people/here", json=["a"]).status_code == 400


def test_the_list_is_bounded():
    people = People()
    for i in range(MAX_DEVICES + 50):
        people.here(str(i), "t", "/", "iPad")
    assert len(people.present(None)) == MAX_DEVICES
    for i in range(100):
        people.here("one", str(i), "/")
    assert len(people._devices["one"].tabs) <= 20
