"""Several devices on the pages at once, in the headless browser: each device is a browser context
of its own. On a demo server of the test's own: the shared one tells every page it is alone.
"""

from __future__ import annotations

import uuid

import pytest
from helpers import live_url, open_page

pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")
pytestmark = [pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"), pytest.mark.slow]

PHONES, IPAD, IPAD_UP = [(390, 844), (375, 667)], (1180, 745), (820, 1180)


@pytest.fixture
def join(browser):
    """``join(path, name, size, touch)``: a page on a new device called ``name``."""
    contexts = []

    def make(path="/", name="", size=(1280, 800), touch=False):
        ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=touch, is_mobile=touch)
        contexts.append(ctx)
        if name:
            ctx.add_init_script(
                f"localStorage.getItem('tf.deviceName') || localStorage.setItem('tf.deviceName', '{name}')"
            )
        pg = ctx.new_page()
        with pg.expect_response("**/api/people/here", timeout=20000):  # the server knows it from here on
            open_page(pg, path)
        return pg

    yield make
    for ctx in contexts:
        ctx.close()


def unique(name: str) -> str:
    return f"{name} {uuid.uuid4().hex[:6]}"


def test_two_devices_see_each_other_and_a_rename(own_server, join):
    first, second = unique("One"), unique("Two")
    a = join("/rf", first)
    b = join("/config", second)
    b.locator(".people-btn").wait_for(state="visible", timeout=20000)
    b.locator(".people-btn").click()
    row = b.locator(".people-list li", has_text=first)
    row.wait_for(timeout=20000)
    assert "RF" in row.inner_text()
    renamed = "<b>" + uuid.uuid4().hex[:6]  # shown as text, not markup
    a.keyboard.press("/")
    a.keyboard.type("connected dev")
    a.keyboard.press("Enter")
    a.locator(".people-me input").fill(renamed)
    a.keyboard.press("Enter")
    b.locator(".people-list li", has_text=renamed).wait_for(timeout=20000)
    b.keyboard.press("Escape")
    assert b.locator(".people").count() == 0


HEADER = "document.querySelector('header').getBoundingClientRect().height"
SHOW = "document.querySelector('.people-btn').hidden = {}"


@pytest.mark.parametrize("path", ["/", "/rf", "/qlxd", "/record", "/mix", "/desk", "/config"])
@pytest.mark.parametrize("size", [*PHONES, IPAD, IPAD_UP], ids=["phone", "small-phone", "ipad", "ipad-upright"])
def test_the_count_fits_the_top_bar(join, path, size):
    pg = join(path, unique("Me"), size, touch=True)
    here = {
        "name": "Me",
        "people": [{"name": "Me", "pages": [], "you": True}, {"name": "Other", "pages": ["RF"], "you": False}],
        "changes": [],
        "sweep": None,
        "pin": {"available": True, "set": False, "unlocked": True},
    }
    pg.route("**/api/people/here", lambda r: r.fulfill(json=here))
    pg.evaluate("import('/static/people.js').then((m) => m.refreshPeople())")
    btn = pg.locator(".people-btn")
    btn.wait_for(state="visible", timeout=20000)
    pg.wait_for_function("document.getElementById('conn').classList.contains('ok')", timeout=20000)
    if path == "/":  # the crowded one: with a ring alert
        pg.locator("#ring-alert").wait_for(state="visible", timeout=20000)
    # Measured in one go, as the bar's texts change: no taller, no wider, over nothing.
    with_it, without, fits = pg.evaluate(
        f"""() => {{ const b = document.querySelector('.people-btn').getBoundingClientRect();
        const w = {HEADER};
        const over = [...document.querySelectorAll('header .tabs, header #conn, header .menus, header #menus-btn, header .ring-alert')]
          .some(e => {{ const r = e.getBoundingClientRect();
            return r.width && r.left < b.right - 1 && b.left < r.right - 1 && r.top < b.bottom - 1 && b.top < r.bottom - 1; }});
        {SHOW.format("true")}; const wo = {HEADER}; {SHOW.format("false")};
        return [w, wo, document.documentElement.scrollWidth <= innerWidth && b.right <= innerWidth && !over]; }}"""
    )
    assert with_it == without and fits
    btn.click()
    pg.locator(".people-list li", has_text="Other").first.wait_for(timeout=20000)
    assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_change_shows_who_made_it_on_the_other_device(own_server, join):
    first = unique("Ring")
    a, b = join("/rf", first), join("/rf", unique("Booth"))
    with a.expect_response("**/api/rf/reset-peak"):
        a.locator("#reset-peak:enabled").click(timeout=20000)
    b.locator(".people-btn").click()
    line = b.locator(".people-changes li", has_text=first)
    line.wait_for(timeout=20000)
    assert line.inner_text().startswith(f"{first} · RF peak hold reset")


def test_the_audio_pages_peak_reset_is_a_request_too(own_server, join):
    pg = join("/", unique("Peak"))
    pg.locator("#trace-menu summary").click()
    with pg.expect_response("**/api/audio/reset-peak", timeout=20000) as res:
        pg.locator("#reset-peak").click()
    assert res.value.ok


def test_the_rf_page_says_who_changed_the_sweep(join):
    """The server's answer stood in for: no change needed."""
    pg = join("/rf")
    sweep = {"name": "<i>iPad 2", "what": "RF sweep stopped", "age_s": 130, "you": False}
    pg.route(
        "**/api/people/here", lambda r: r.fulfill(json={"name": "Me", "people": [], "changes": [], "sweep": sweep})
    )
    pg.evaluate("import('/static/people.js').then((m) => m.refreshPeople())")
    pg.locator("#info", has_text="<i>iPad 2: RF sweep stopped, 2 min ago").wait_for(timeout=20000)
