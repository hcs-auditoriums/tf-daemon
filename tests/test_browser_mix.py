"""The Mix page (static/mix.html, mix.js, mix/geq.js, mix/peq.js) in a real (headless) browser,
against a demo server of its own: masters and DCAs from the desk, an ON click and a GEQ band set it
on the simulated desk, the PEQ draws its curve; a page that lost its connection (deskfeed.js, the
Desk page's too) leaves the desk alone. Fixtures in conftest.py.
"""

from __future__ import annotations

import pytest
from helpers import DRAWN, Errors, get_json, live_url, open_page, wait_page

pytestmark = [
    pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"),
    pytest.mark.slow,
    pytest.mark.usefixtures("own_server"),
]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

LOCKED = "document.querySelector('main').inert"


def master(key):
    return next(m for m in get_json("/api/tf5/mix")["masters"] if m["key"] == key)


def test_mix_page_shows_and_sets_the_desk(page):
    before_on = master("aux2")["on"]
    open_page(page, "/mix")
    page.wait_for_function("document.querySelectorAll('#mx-masters .mx-strip').length === 20", timeout=8000)
    assert page.locator("#mx-dcas .mx-strip").count() == 8
    assert page.locator("#mx-dcas .mx-strip").first.locator(".nm").inner_text() == "VOX"
    assert page.locator("#mx-assign input[type=checkbox]").count() == 48 * 12 + 8 * 2
    card = page.locator("#mx-masters .mx-strip[data-key=aux2]")
    card.get_by_role("button", name="ON", exact=True).click()
    wait_page(page, lambda: master("aux2")["on"] != before_on, "AUX 2 switched")

    card.get_by_role("button", name="GEQ", exact=True).click()
    panel = page.locator("#mx-proc")
    panel.locator(".geq-band input").nth(30).wait_for(timeout=4000)
    band = panel.get_by_label("500 Hz", exact=True)
    band.evaluate("(e) => { e.value = '-4'; e.dispatchEvent(new Event('change')); }")
    wait_page(page, lambda: get_json("/api/tf5/mix/geq/aux2")["bands"][14]["gain"] == -4, "the 500 Hz band at -4 dB")

    page.locator("#mx-masters .mx-strip[data-key=st]").get_by_role("button", name="EQ", exact=True).click()
    panel.get_by_label("ST EQ curve").wait_for(timeout=4000)
    page.wait_for_function(f"({DRAWN})('peq-curve') > 0", timeout=4000)
    assert panel.get_by_label("LM Gain").count() == 1


class Link:
    """The page's /ws/tf5 through the test: cut it, or swallow what the server says."""

    def __init__(self, page):
        self.opened, self.cut, self.mute, self.ws = 0, False, False, None
        page.errors = Errors()
        page.route_web_socket("**/ws/tf5", self._open)

    def _open(self, ws):
        if self.cut:
            ws.close()
            return
        self.opened, self.ws = self.opened + 1, ws
        server = ws.connect_to_server()
        ws.on_message(server.send)
        server.on_message(lambda m: None if self.mute else ws.send(m))


@pytest.mark.parametrize("path", ["/mix", "/desk"])
def test_a_page_that_lost_its_connection_leaves_the_desk_alone(page, path):
    link = Link(page)
    open_page(page, path)
    page.wait_for_function(f"!{LOCKED}", timeout=8000)
    was, sent = master("aux2")["on"], []
    page.on("request", lambda r: sent.append(r.url) if "/api/tf5/" in r.url and r.method != "GET" else None)
    write = (
        "import('/static/deskfeed.js').then(m => m.deskWrite('/api/tf5/mix/strip/aux2', {{on: {on}}})).then(d => d.ok)"
    )
    link.cut = True
    link.ws.close()
    page.wait_for_function(LOCKED, timeout=4000)
    assert page.evaluate(write.format(on=1 - was)) is False
    assert sent == [] and master("aux2")["on"] == was
    link.cut = False  # back: the desk's fresh data unlocks it
    page.wait_for_function(f"!{LOCKED}", timeout=12000)
    assert page.evaluate(write.format(on=1 - was)) is True
    assert master("aux2")["on"] == 1 - was


def test_a_silent_connection_is_replaced(page):
    link = Link(page)
    now = 1_800_000_000
    page.clock.set_fixed_time(now)  # the page's clock moves only when the test says so
    open_page(page, "/mix")
    page.wait_for_function(f"!{LOCKED}", timeout=8000)
    link.mute = True
    page.clock.set_fixed_time(now + 6)  # looks open, but dead (a phone that slept)
    page.wait_for_function(LOCKED, timeout=5000)
    wait_page(page, lambda: link.opened == 2, "a new connection")
