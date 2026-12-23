"""Ignored rings in a real (headless) browser, two people at once: what one ignores the other
sees and can restore. The ring is added to the page's own messages, at a frequency nothing in
the demo rings at, so the other tests on the shared demo server keep their 2.5 kHz ring
(fixtures in conftest.py).
"""

from __future__ import annotations

import json
import urllib.request

import pytest
from helpers import live_url, open_page

URL = live_url()
pytestmark = [pytest.mark.skipif(not URL, reason="TF_DAEMON_URL not set (no live server)"), pytest.mark.slow]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

HZ = 7000.0
T = 15000  # ms: how long a condition may take on a busy machine
RING = {
    "id": 9999, "channel": 0, "label": "In 1", "freq": HZ, "kind": "sustained", "level": -30.0, "prominence": 20.0,
    "first_seen": 0, "last_seen": 0, "count": 2, "active": True, "geq": 6300, "sources": [], "sources_basis": "",
}  # fmt: skip


def change_rings(page, change):
    """Pass the page's /ws/audio through, its ring messages edited by ``change``."""

    def connect(ws):
        server = ws.connect_to_server()

        def forward(message):
            if isinstance(message, str) and (msg := json.loads(message)).get("type") == "rings":
                change(msg)
                message = json.dumps(msg)
            ws.send(message)

        server.on_message(forward)

    page.route_web_socket("**/ws/audio", connect)


def ring_unless_ignored(msg):
    msg["events"] = [] if HZ in msg["ignored"] else [RING]


def restore():
    body = json.dumps({"freq": HZ}).encode()
    req = urllib.request.Request(
        URL + "/api/audio/rings/unignore", data=body, headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=5).read()


def test_one_person_ignores_and_another_restores(page, browser):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    try:
        other = ctx.new_page()
        change_rings(page, ring_unless_ignored)
        open_page(page, "/")
        open_page(other, "/")
        ignore = page.locator("#ring-list .rl-ignore")
        ignore.wait_for(timeout=T)
        assert "everyone" in ignore.get_attribute("title")
        ignore.click()
        item = "#ring-list .rl-ign:has-text('7 kHz')"
        page.locator(item).wait_for(timeout=T)  # though this page has no ring left to list
        assert page.locator("#ring-list .rl-row").count() == 0
        other.locator(item).wait_for(timeout=T)  # live
        other.reload()
        other.locator(item).wait_for(timeout=T)  # and for someone who joins later
        x = other.locator(item).locator(".rl-x")
        box = x.bounding_box()
        assert box["width"] >= 44 and box["height"] >= 44
        x.tap()
        for p in (page, other):
            p.locator(item).wait_for(state="detached", timeout=T)
        ignore.wait_for(timeout=T)  # the ring is reported again
    finally:
        ctx.close()
        restore()


def test_ignored_line_stays_when_the_list_is_folded(page):
    def change(msg):
        msg.update(events=[RING], ignored=[HZ, 820.0])

    change_rings(page, change)
    open_page(page, "/")
    line = page.locator("#ring-list .rl-ignored")
    line.wait_for(timeout=T)
    page.locator("#ring-list .rl-toggle").click()
    page.locator("#ring-list .rl-row").wait_for(state="detached", timeout=T)
    assert line.is_visible() and line.locator(".rl-x").count() == 2
    page.evaluate("window.wasIgnoredX = document.querySelector('.rl-x')")
    page.locator("#ring-list .rl-toggle").click()  # a redraw keeps the × in the page
    page.locator("#ring-list .rl-row").wait_for(timeout=T)
    assert page.evaluate("window.wasIgnoredX === document.querySelector('.rl-x')")


def test_a_press_survives_a_message_from_the_server(page):
    """Messages rebuild the rows: a button must not be replaced between press and release."""
    sockets = []
    rings = {"type": "rings", "events": [RING], "ignored": []}

    def connect(ws):
        server = ws.connect_to_server()
        sockets.append(ws)
        server.on_message(lambda m: None if isinstance(m, str) and json.loads(m).get("type") == "rings" else ws.send(m))

    page.route_web_socket("**/ws/audio", connect)
    asked = []
    page.route("**/api/audio/rings/ignore", lambda r: (asked.append(r.request.post_data_json), r.fulfill(json={}))[1])
    open_page(page, "/")
    sockets[-1].send(json.dumps(rings))
    ignore = page.locator("#ring-list .rl-ignore")
    ignore.hover()
    page.evaluate("window.pressed = document.querySelector('#ring-list .rl-ignore')")
    page.mouse.down()
    sockets[-1].send(json.dumps({**rings, "events": [{**RING, "count": 5}]}))
    alert = "document.querySelector('#ring-alert').textContent.includes('+1')"
    sockets[-1].send(json.dumps({**rings, "events": [{**RING, "count": 5}, {**RING, "id": 9998, "freq": 900.0}]}))
    page.wait_for_function(alert, timeout=T)  # the page has handled the messages
    assert page.evaluate("window.pressed.isConnected")
    with page.expect_response("**/api/audio/rings/ignore", timeout=T):
        page.mouse.up()
    assert asked == [{"freq": HZ}]
    page.locator("#ring-list .rl-row").nth(1).wait_for(timeout=T)  # what waited is drawn now
