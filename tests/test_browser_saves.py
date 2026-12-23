"""Two people on the Config, Record and Wireless pages at once, in the headless browser: neither
undoes what the other did.

These save settings and restart, so they run against a server of their own in this process (the
restart command replaced, files in ``tmp_path``), not the shared demo server.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from helpers import make_config, serving, wait_until

from tf_daemon import system
from tf_daemon.app import build_modules, create_app

pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")
pytestmark = pytest.mark.slow


@pytest.fixture
def server(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text("[server]\nport = 8080\n")
    restarts: list[str] = []
    monkeypatch.setattr(system, "RESTART_CHECK_CMD", ["true"])
    monkeypatch.setattr(system, "RESTART_DELAY_S", 0.0)
    monkeypatch.setattr(system, "_restart_now", lambda: restarts.append("restart"))
    monkeypatch.setattr(system, "_git", lambda *a, **k: "b" * 40 + "\trefs/heads/main")
    monkeypatch.setattr(system.Updater, "start", lambda self, ref=None: restarts.append(ref or "update") or True)
    cfg = make_config(
        recording={"dir": str(tmp_path / "rec"), "min_free_gb": 0.1},
        qlxd={"source": "demo", "state_file": str(tmp_path / "qlxd.json")},
    )
    modules = build_modules(cfg)
    app = create_app(cfg, modules, config_path=path)
    engines = {m.name: getattr(m, "engine", None) for m in modules}
    try:
        with serving(app) as port:
            url = f"http://127.0.0.1:{port}"
            yield SimpleNamespace(url=url, path=path, restarts=restarts, client=app.test_client(), **engines)
    finally:
        app.extensions["tf_stop"]()


@pytest.fixture
def people(browser):
    """Two pages in separate browsers; each fails the test on a script error."""
    contexts = [browser.new_context(viewport={"width": 1280, "height": 800}) for _ in range(2)]
    pages, errors = [c.new_page() for c in contexts], []
    for p in pages:
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.set_default_timeout(8000)
    yield pages
    for c in contexts:
        c.close()
    assert errors == []


def _text_editor(page, url):
    page.goto(f"{url}/config")
    page.wait_for_function("document.getElementById('config').value.includes('[server]')")
    page.locator("#raw > summary").click()


def test_config_text_changed_by_someone_else(server, people):
    a, b = people
    for p in people:
        _text_editor(p, server.url)
    a.fill("#config", "[server]\nport = 9090\n")
    b.fill("#find", "sensitivity")
    b.locator("[data-key='ring.sensitivity']:visible").get_by_role("radio", name="high").click()
    wait_until(lambda: "high" in server.path.read_text())
    theirs = server.path.read_text()

    a.click("#save")
    ask = a.locator("#ask")
    ask.wait_for()
    assert "has changed" in ask.inner_text()
    assert a.input_value("#config") == "[server]\nport = 9090\n" and server.path.read_text() == theirs
    ask.get_by_role("button", name="Cancel").click()
    assert a.input_value("#config") == "[server]\nport = 9090\n"
    a.click("#save")
    ask.get_by_role("button", name="Load the new one").click()
    a.wait_for_function("document.getElementById('config').value.includes('high')")
    a.fill("#config", theirs + "# a\n")
    a.click("#save")
    wait_until(lambda: server.path.read_text() == theirs + "# a\n")  # from the new one: no question

    b.fill("#config", theirs + "# b\n")
    b.click("#save")
    b.locator("#ask").get_by_role("button", name="Overwrite it").click()
    wait_until(lambda: server.path.read_text() == theirs + "# b\n")


def test_restart_and_stop_know_about_the_other_persons_take(server, people):
    a, b = people
    dialogs = []
    a.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    take = server.record.start_take([0])["id"]
    _text_editor(a, server.url)
    a.fill("#config", "[server]\nport = 9090\n")
    a.click("#save-restart")
    ask = a.locator("#ask")
    ask.wait_for()
    assert "Recording 0:" in ask.inner_text() and "port = 9090" in server.path.read_text()
    ask.get_by_role("button", name="Cancel").click()
    a.click("#update")
    ask.get_by_role("button", name="Cancel").click()
    a.wait_for_function("!document.getElementById('update').disabled")
    assert server.restarts == []
    a.click("#restart")
    ask.get_by_role("button", name="Restart anyway").click()
    wait_until(lambda: server.restarts == ["restart"])
    # The palette's restart, from any page: asks the same.
    a.goto(f"{server.url}/qlxd")
    a.locator(".card").first.wait_for()
    a.keyboard.press("/")
    a.keyboard.type("restart server")
    dialogs.clear()
    with a.expect_response(lambda r: r.url.endswith("/api/system/restart") and r.ok):
        a.keyboard.press("Enter")
    wait_until(lambda: server.restarts == ["restart"] * 2)
    assert len(dialogs) == 2 and "Recording 0:" in dialogs[1]

    # B's "Stop recording?" stays open while the take ends and another starts.
    newer = []

    def swap_takes_then_accept(dialog):
        server.record.finish_take()
        newer.append(server.record.start_take([1])["id"])
        dialog.accept()

    b.on("dialog", swap_takes_then_accept)
    b.goto(f"{server.url}/record")
    b.wait_for_function("document.getElementById('rec').textContent === 'Stop'")
    b.click("#rec")
    b.wait_for_function("document.getElementById('error').textContent.includes('already ended')")
    assert server.record.snapshot()["recording"]["id"] == newer[0] != take


def test_wireless_hosts_follow_and_keep_each_others_changes(server, people):
    a, b = people
    sockets = []
    b.on("websocket", lambda ws: sockets.append(ws))  # not the bound method: some Playwright versions refuse it
    for p in people:
        p.goto(f"{server.url}/qlxd")
        p.locator(".card").first.wait_for()
        p.click("#toggle-net")
    hosts = lambda: server.qlxd.settings["hosts"]  # noqa: E731
    a.fill("#hosts", "127.0.0.1:1")
    a.click("#save-net")
    b.wait_for_function("document.getElementById('hosts').value === '127.0.0.1:1'")  # shown without a reload
    b.fill("#hosts", "127.0.0.1:1\n127.0.0.1:2")  # being edited: left alone
    a.fill("#hosts", "127.0.0.1:3")
    with sockets[0].expect_event("framereceived", lambda f: '"hosts":["127.0.0.1:3"]' in f):
        a.click("#save-net")  # B's page is told
    assert hosts() == ["127.0.0.1:3"]
    assert b.input_value("#hosts") == "127.0.0.1:1\n127.0.0.1:2"
    b.click("#save-net")
    wait_until(lambda: hosts() == ["127.0.0.1:3", "127.0.0.1:2"])  # A's change and B's
    for p in people:
        p.wait_for_function("document.getElementById('hosts').value === '127.0.0.1:3\\n127.0.0.1:2'")
