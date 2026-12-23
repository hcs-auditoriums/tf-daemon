"""Two people on the audio page at once, in two (headless) browser contexts: a ring-out one of
them starts, and listening on the same input. A ring-out shows on every page of its server, so
this uses a demo server of its own, not the one the other browser tests share."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from helpers import wait_until

from tf_daemon.__main__ import source_overrides
from tf_daemon.app import build_modules, create_app
from tf_daemon.config import load_config
from tf_daemon.vocal import ringout as ro

pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")
pytestmark = pytest.mark.slow

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def demo(tmp_path):
    """(url, vocal module) of a private demo server."""
    from werkzeug.serving import make_server

    text = (ROOT / "config.dev.toml").read_text().replace('".dev/', f'"{tmp_path}/')
    (tmp_path / "config.toml").write_text(text)
    cfg = load_config(tmp_path / "config.toml", source_overrides(demo=True))
    modules = build_modules(cfg)
    app = create_app(cfg, modules)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", next(m for m in modules if m.name == "vocal")
    srv.shutdown()
    app.extensions["tf_stop"]()


@pytest.fixture
def two_pages(browser, demo):
    """Pages A and B on input 1 with the vocal panel open. A refused request (409) is part of
    these tests, so only script errors fail them."""
    contexts, pages, errors = [], [], []
    for _ in range(2):
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(demo[0] + "/")
        page.locator("#channels button", has_text="Pastor").click()
        page.locator("#mic-check").click()
        page.locator("#vocal-panel").wait_for(state="visible", timeout=8000)
        contexts.append(ctx)
        pages.append(page)
    yield pages
    for ctx in contexts:
        ctx.close()
    assert errors == []


def test_a_ring_out_belongs_to_the_page_that_started_it(demo, two_pages, monkeypatch):
    # It stays at its first step, whatever the demo's sound and the machine's speed: who may
    # end it is the point here (the time limits are tested in stream time, test_vocal_multiuser.py).
    monkeypatch.setattr(ro, "MAINS_LISTEN_S", 3600.0)
    monkeypatch.setattr(ro, "HEARTBEAT_S", 3600.0)
    a, b = two_pages
    ringout = demo[1].ringout
    wait_until(lambda: ringout.desk.fader(0)["rcp_level"] is not None, timeout=10)
    a.locator("#vocal-panel").get_by_role("button", name="Ring out…").click()
    a.get_by_role("checkbox", name="ring out Lead Vox").uncheck()
    a.get_by_role("button", name="Start ring-out").click()
    a.get_by_role("button", name="Mute & cancel (Esc)").wait_for(timeout=8000)
    b.get_by_role("button", name="Mute & cancel", exact=True).wait_for(timeout=8000)  # no Esc here

    sent = []
    b.on("request", lambda r: sent.append(r.url))
    b.keyboard.press("Escape")
    with b.expect_request("**/api/vocal/ringout?page=*"):
        pass  # a poll made since: a cancel would have been sent before it
    assert not any(url.endswith("/abort") for url in sent) and ringout.running

    a.reload()  # still A's
    a.get_by_role("button", name="Mute & cancel (Esc)").wait_for(timeout=8000)

    keep = b.get_by_role("button", name="Keep watching")
    keep.click()
    keep.wait_for(state="detached", timeout=4000)
    assert len(ringout.watchers.pages) == 2

    a.keyboard.press("Escape")
    for page in (a, b):
        page.locator("#ringout", has_text="Muted and cancelled").wait_for(timeout=8000)
    assert ringout.phase == "aborted"


def test_a_duplicated_tab_is_another_page(demo, two_pages):
    a, _ = two_pages
    poll = "**/api/vocal/ringout?page=*"
    with a.expect_request(poll) as mine:
        pass
    with a.context.expect_event("request", lambda r: "/ringout?page=" in r.url and r.frame.page != a) as copy:
        a.evaluate("void window.open(location.href)")  # copies the session storage, as duplicating does
    assert copy.value.url != mine.value.url


def test_clearing_someone_elses_listening_asks_first(demo, two_pages):
    a, b = two_pages
    checks = demo[1].checks
    a.locator("#vocal-panel").get_by_role("button", name="Listen live").click()
    a.locator("#vocal-panel .vp-live").wait_for(timeout=5000)
    session = dict(checks.sessions())[0]

    panel = b.locator("#vocal-panel")
    panel.get_by_role("button", name="Clear", exact=True).click()
    panel.get_by_text("Someone else is listening on Pastor.").wait_for(timeout=4000)
    panel.get_by_role("button", name="Leave it").click()
    assert dict(checks.sessions())[0] is session and session.running

    panel.get_by_role("button", name="Clear", exact=True).click()
    panel.get_by_role("button", name="Clear anyway").click()
    panel.get_by_role("button", name="Listen live").wait_for(timeout=5000)
    assert checks.sessions() == []
