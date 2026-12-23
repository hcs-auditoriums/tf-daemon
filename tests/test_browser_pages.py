"""Every page's layout at a phone's, a tablet's and a desktop's width, in the headless browser.

Read-only, against the demo server, like tests/test_browser.py.
"""

from __future__ import annotations

import pytest
from helpers import live_url, open_page

URL = live_url()
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

pytestmark = [pytest.mark.skipif(not URL, reason="TF_DAEMON_URL not set (no live server)"), pytest.mark.slow]

# Something each page shows once its data has arrived.
READY = {
    "/": "#channels .ch-chip",
    "/rf": "#conn.ok",
    "/qlxd": ".card",
    "/record": ".rec-input",
    "/mix": ".mx-strip",
    "/desk": "#scene-rows tr",
    "/config": ".set-row",
}


@pytest.mark.parametrize("path", READY)
def test_no_page_scrolls_sideways(page, path):
    for width, height in [(390, 844), (820, 1180), (1440, 900)]:
        page.set_viewport_size({"width": width, "height": height})
        open_page(page, path)
        page.locator(READY[path]).first.wait_for(timeout=8000)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width


@pytest.mark.parametrize("path", READY)
def test_the_current_tab_is_in_view_on_a_phone(page, path):
    page.set_viewport_size({"width": 390, "height": 844})
    open_page(page, path)
    page.wait_for_function(
        """() => { const bar = document.querySelector("nav.tabs").getBoundingClientRect(),
            tab = document.querySelector("nav.tabs [aria-current]").getBoundingClientRect();
            return tab.left >= bar.left - 1 && tab.right <= bar.right + 1; }""",
        timeout=3000,
    )


def test_blank_table_cells_keep_their_place(page):
    open_page(page, "/desk")
    page.locator("#scene-rows tr").first.wait_for(timeout=8000)
    page.wait_for_function(
        """() => [...document.querySelectorAll("#scene-rows td")].every(c => c.getClientRects().length)""", timeout=3000
    )


def test_rf_settings_fold_behind_a_button_on_a_phone_only(page):
    open_page(page, "/rf")
    more, settings = page.locator("#rf-more"), page.locator("#rf-settings")
    page.set_viewport_size({"width": 1440, "height": 900})
    assert settings.is_visible() and not more.is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    assert not settings.is_visible() and page.locator("#connect").is_visible()
    more.click()
    page.locator("#start").wait_for(state="visible", timeout=2000)
    assert more.get_attribute("aria-expanded") == "true"
    more.click()
    settings.wait_for(state="hidden", timeout=2000)


@pytest.mark.parametrize("up_to_date", [True, False])
def test_update_now_stands_out_only_when_there_is_an_update(page, up_to_date):
    page.route(
        "**/api/system/check",
        lambda route: route.fulfill(json={"ok": True, "latest": "0123456789abcdef", "up_to_date": up_to_date}),
    )
    open_page(page, "/config")
    shown = "up to date" if up_to_date else "update available"
    page.wait_for_function(f"document.getElementById('latest').textContent.includes('{shown}')", timeout=8000)
    assert page.locator("#update.primary").count() == (0 if up_to_date else 1)
