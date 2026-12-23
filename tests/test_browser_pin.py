"""The PIN's dialogs in the headless browser, on a server of this file's own (an app in this
process, everything but the audio source off): the demo server is shared, so no test may lock it.
"""

from __future__ import annotations

import threading

import pytest
from helpers import make_config
from werkzeug.serving import make_server

from tf_daemon.app import build_modules, create_app

pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")
pytestmark = pytest.mark.slow

PIN = "4829"
IGNORE = """fetch('/api/audio/rings/ignore', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: '{"freq": 2500}'}).then(r => r.status)"""


@pytest.fixture
def url(tmp_path):
    cfg = make_config(
        server={"pin_file": str(tmp_path / "pin.json")},
        rf={"source": "demo", "auto_connect": False},
        recording={"dir": str(tmp_path / "rec")},
    )
    app = create_app(cfg, build_modules(cfg))
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    app.extensions["tf_stop"]()


@pytest.fixture
def join(browser, url):
    contexts = []

    def make(path, size=(1280, 800)):
        ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
        contexts.append(ctx)
        ctx.set_default_timeout(20000)
        pg = ctx.new_page()
        with pg.expect_response("**/api/people/here"):  # the server knows it from here on
            pg.goto(url + path)
        return pg

    yield make
    for ctx in contexts:
        ctx.close()


def palette(pg, text: str) -> None:
    pg.wait_for_function(f"window.tfPaletteFind({text!r}).length > 0")
    pg.keyboard.press("/")
    pg.keyboard.type(text)
    pg.keyboard.press("Enter")


@pytest.mark.parametrize("size", [(390, 844), (1180, 745)], ids=["phone", "ipad"])
def test_a_locked_device_is_asked_once_and_then_works(join, size):
    owner = join("/config")
    palette(owner, "set a pin")
    owner.locator(".pin input").fill("12")
    owner.keyboard.press("Enter")
    owner.locator(".pin .error", has_text="4 to 12 digits").wait_for()
    owner.locator(".pin input").fill(PIN)
    owner.keyboard.press("Enter")
    owner.locator(".pin").wait_for(state="detached")
    assert owner.evaluate(IGNORE) == 200

    pg = join("/rf", size)  # opening pages asks nothing
    pg.locator("#connect.primary").click()  # a real control of the page
    pg.locator(".pin").wait_for()
    pg.locator("#error", has_text="enter the PIN first").wait_for()
    box = pg.locator(".pin").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= size[0] and box["y"] + box["height"] <= size[1]
    assert pg.locator(".pin input").get_attribute("type") == "password"
    pg.locator(".pin input").fill("0000")
    pg.keyboard.press("Enter")
    pg.locator(".pin .error", has_text="wrong PIN").wait_for()
    pg.locator(".pin input").fill(PIN)
    pg.keyboard.press("Enter")
    pg.locator(".pin h2", has_text="Unlocked").wait_for()
    assert not pg.locator("#scan").is_enabled()  # the refused Connect was not sent again by itself
    pg.locator(".pin button").click()
    pg.locator(".pin").wait_for(state="detached")
    pg.locator("#connect.primary").click()
    pg.locator("#scan:enabled").wait_for()
    assert pg.locator(".pin").count() == 0


def test_the_config_page_opens_without_asking_and_the_pin_can_be_removed(join):
    owner = join("/record")
    owner.evaluate(
        f"fetch('/api/pin', {{method: 'PUT', headers: {{'Content-Type': 'application/json'}}, body: '{{\"pin\": \"{PIN}\"}}'}})"
    )
    other = join("/config")
    other.wait_for_function("document.getElementById('latest').textContent !== 'checking…'")
    assert other.locator(".pin").count() == 0
    assert other.evaluate(IGNORE) == 401
    other.locator(".pin").wait_for()
    other.keyboard.press("Escape")
    other.locator(".pin").wait_for(state="detached")
    owner.reload()
    palette(owner, "change pin")
    owner.locator(".pin button", has_text="Remove PIN").click()
    owner.locator(".pin").wait_for(state="detached")
    assert other.evaluate(IGNORE) == 200


def test_a_ring_outs_popup_lies_over_the_connected_panel(join):
    """So Mute & cancel is never covered by it. An empty popup stands in: this server has no desk."""
    pg = join("/rf")
    palette(pg, "connected dev")
    pg.locator(".people").wait_for()
    top = pg.evaluate(
        """() => { const o = document.createElement('div'); o.className = 'ro-overlay'; o.id = 'fake';
        document.body.prepend(o); const r = document.elementFromPoint(innerWidth / 2, 150); o.remove(); return r.id; }"""
    )
    assert top == "fake"
