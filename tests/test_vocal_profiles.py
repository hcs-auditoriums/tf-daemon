"""EQ profiles (vocal/profiles.py) against the simulated TF5: save, recall, copy, undo."""

import pytest
from helpers import make_config, wait_until

from tf_daemon.app import build_modules, create_app
from tf_daemon.vocal.auto import PATHS
from tf_daemon.vocal.profiles import ProfileStore, changes_to, clean_name, summary


@pytest.fixture
def app_for(tmp_path):
    apps = []

    def make():
        cfg = make_config(
            tf5={"source": "demo"},
            vocal={"enabled": True, "profiles_file": str(tmp_path / "p.json")},
            channels=[{"index": 0, "label": "Pastor"}, {"index": 1, "label": "Lead Vox"}],
        )
        modules = build_modules(cfg)
        app = create_app(cfg, modules)
        apps.append(app)
        tf5 = next(m for m in modules if m.name == "tf5")
        wait_until(lambda: tf5.eq_client.synced)
        return app.test_client(), tf5

    yield make
    for a in apps:
        a.extensions["tf_stop"]()


def raw(tf5, ch):
    return tf5.eq_raw(ch, PATHS)


def test_save_recall_onto_another_channel_and_undo(app_for):
    c, tf5 = app_for()
    before = raw(tf5, 1)
    assert raw(tf5, 0) != before  # the demo desk: ch1 has a real EQ, ch2 is flat
    assert c.post("/api/vocal/profiles/save", json={"channel": 0, "name": "  Pastor  Smith "}).get_json()["ok"]
    listed = c.get("/api/vocal/profiles").get_json()["profiles"]
    assert [p["name"] for p in listed] == ["Pastor Smith"] and listed[0]["from"] == "Pastor"
    no_confirm = c.post("/api/vocal/profiles/recall", json={"channel": 1, "name": "Pastor Smith"})
    assert no_confirm.status_code == 400
    r = c.post("/api/vocal/profiles/recall", json={"channel": 1, "name": "Pastor Smith", "confirm": True}).get_json()
    assert r["ok"] and r["confirmed"] == r["sent"] > 0
    wait_until(lambda: raw(tf5, 1) == raw(tf5, 0))
    assert c.post("/api/vocal/undo", json={"channel": 1, "confirm": True}).get_json()["ok"]
    wait_until(lambda: raw(tf5, 1) == before)


def test_copy_eq_between_channels(app_for):
    c, tf5 = app_for()
    r = c.post("/api/vocal/profiles/copy", json={"channel": 1, "from": 0, "confirm": True}).get_json()
    assert r["ok"] and "from Pastor" in r["changes"][0]
    wait_until(lambda: raw(tf5, 1) == raw(tf5, 0))
    assert c.post("/api/vocal/profiles/copy", json={"channel": 1, "from": 1, "confirm": True}).status_code == 400


def set_eq(c, ch, *changes):
    """An edit from another page (PUT /api/tf5/eq/<n>)."""
    r = c.put(f"/api/tf5/eq/{ch}", json={"changes": [list(x) for x in changes], "confirm": True}).get_json()
    assert r["ok"] and all(x["confirmed"] for x in r["results"])


def test_undo_leaves_a_band_someone_else_changed_since_wholly_theirs(app_for):
    a, tf5 = app_for()
    b = a.application.test_client()  # a second person
    lm, hm = "PEQ/Bank/Band:0/", "PEQ/Bank/Band:1/"
    for name, freq, gain in (("Mine", 7000, -400), ("Before", 5000, 200)):  # both bands, both values
        set_eq(b, 1, *((x + p, v) for x in (lm, hm) for p, v in (("Frequency", freq), ("Gain", gain))))
        a.post("/api/vocal/profiles/save", json={"channel": 1, "name": name})
    before = raw(tf5, 1)
    a.post("/api/vocal/profiles/recall", json={"channel": 1, "name": "Mine", "confirm": True})
    set_eq(b, 1, (hm + "Gain", -730))  # one value of one band
    d = a.post("/api/vocal/undo", json={"channel": 1, "confirm": True}).get_json()
    assert d["ok"] and d["kept"] == 1 and d["sent"] == 2
    assert raw(tf5, 1) == {**before, hm + "Frequency": 7000, hm + "Gain": -730}


def test_undo_sees_a_change_to_a_value_of_the_band_it_did_not_write(app_for):
    a, tf5 = app_for()
    b = a.application.test_client()
    band = "PEQ/Bank/BandL/"
    a.post("/api/vocal/profiles/save", json={"channel": 1, "name": "Mine"})
    set_eq(b, 1, (band + "Gain", -300))
    a.post("/api/vocal/profiles/recall", json={"channel": 1, "name": "Mine", "confirm": True})  # the gain only
    set_eq(b, 1, (band + "Frequency", 3210))
    now = raw(tf5, 1)
    assert a.post("/api/vocal/undo", json={"channel": 1, "confirm": True}).status_code == 400
    assert raw(tf5, 1) == now


def test_undo_changes_nothing_once_someone_else_changed_it_all(app_for):
    a, tf5 = app_for()
    b = a.application.test_client()
    gain = "PEQ/Bank/BandL/Gain"
    a.post("/api/vocal/profiles/save", json={"channel": 1, "name": "Mine"})
    set_eq(b, 1, (gain, -300))
    r = a.post("/api/vocal/profiles/recall", json={"channel": 1, "name": "Mine", "confirm": True}).get_json()
    assert [x["path"] for x in r["results"]] == [gain]
    assert a.get("/api/vocal/status").get_json()["undo"] == {"1": True}
    set_eq(b, 1, (gain, 500))
    assert a.get("/api/vocal/status").get_json()["undo"] == {}  # not offered any more
    for error in ("nothing undone: the EQ was changed since", "nothing to undo"):
        r = b.post("/api/vocal/undo", json={"channel": 1, "confirm": True})
        assert r.status_code == 400 and r.get_json()["error"] == error
        assert raw(tf5, 1)[gain] == 500


def test_undo_after_two_recalls_stops_at_someone_elses_change(app_for):
    a, tf5 = app_for()
    b = a.application.test_client()
    gain = "PEQ/Bank/BandL/Gain"
    recall = {"channel": 1, "name": "Mine", "confirm": True}
    a.post("/api/vocal/profiles/save", json={"channel": 1, "name": "Mine"})
    set_eq(b, 1, (gain, -300))
    a.post("/api/vocal/profiles/recall", json=recall)
    set_eq(b, 1, (gain, 500))
    a.post("/api/vocal/profiles/recall", json=recall)
    assert a.post("/api/vocal/undo", json={"channel": 1, "confirm": True}).get_json()["ok"]
    assert raw(tf5, 1)[gain] == 500  # what the last recall replaced, not -3 dB


def test_saving_over_a_profile_needs_replace(app_for):
    a, tf5 = app_for()
    b = a.application.test_client()
    assert a.post("/api/vocal/profiles/save", json={"channel": 0, "name": "Narrator"}).get_json()["ok"]
    saved = a.get("/api/vocal/profiles").get_json()["profiles"]
    r = b.post("/api/vocal/profiles/save", json={"channel": 1, "name": " Narrator "})
    assert r.status_code == 409 and r.get_json()["exists"] and r.get_json()["name"] == "Narrator"
    assert a.get("/api/vocal/profiles").get_json()["profiles"] == saved
    r = b.post("/api/vocal/profiles/save", json={"channel": 1, "name": "Narrator", "replace": True})
    assert r.get_json()["ok"]
    now = a.get("/api/vocal/profiles").get_json()["profiles"]
    assert [p["name"] for p in now] == ["Narrator"] and now[0]["from"] == "Lead Vox"


def test_profiles_survive_a_restart_and_can_be_deleted(app_for):
    c, _ = app_for()
    c.post("/api/vocal/profiles/save", json={"channel": 0, "name": "Narrator"})
    c2, _ = app_for()  # a new process reading the same file
    assert [p["name"] for p in c2.get("/api/vocal/profiles").get_json()["profiles"]] == ["Narrator"]
    assert c2.post("/api/vocal/profiles/delete", json={"name": "Narrator"}).get_json()["ok"]
    assert c2.get("/api/vocal/profiles").get_json()["profiles"] == []
    assert c2.post("/api/vocal/profiles/delete", json={"name": "Narrator"}).status_code == 400


def test_names_and_helpers():
    assert clean_name("  Lady  Macbeth ") == "Lady Macbeth"
    for bad in ("", "   ", None, "x" * 41):
        with pytest.raises(ValueError):
            clean_name(bad)
    flat = {p: 0 for p in PATHS} | {"PEQ/On": 1}
    assert summary(flat) == "flat"
    cut = flat | {"PEQ/Bank/BandL/Gain": -400, "PEQ/Bank/BandL/Frequency": 2300}
    assert summary(cut) == "L -4.0 @ 230"
    assert changes_to(flat, cut) == [("PEQ/Bank/BandL/Frequency", 2300), ("PEQ/Bank/BandL/Gain", -400)]


def test_a_corrupt_profiles_file_is_ignored(tmp_path):
    p = tmp_path / "p.json"
    p.write_text("{not json")
    assert ProfileStore(p).list() == []
