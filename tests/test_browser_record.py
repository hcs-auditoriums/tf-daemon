"""The Record page in a real (headless) browser, against the demo server: choosing inputs, a
short take, its download and deletion (the server's takes go to a throwaway folder; fixtures in
conftest.py)."""

from __future__ import annotations

import wave

import pytest
from helpers import live_url, open_page

pytestmark = [pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"), pytest.mark.slow]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")


def test_record_a_take_and_download_it(page):
    page.on("dialog", lambda d: d.accept())
    open_page(page, "/record")
    pastor = page.locator('.rec-input[data-input="0"]')
    pastor.wait_for(timeout=8000)
    assert page.locator(".rec-input").count() == 34 and "Pastor" in pastor.inner_text()
    page.wait_for_function("parseFloat(document.querySelector('.rec-input .meter b').style.width) > 5", timeout=8000)

    page.click("#none")
    assert page.locator("#rec").is_disabled()
    pastor.locator("input").check()
    page.locator('.rec-input[data-input="32"] input').check()
    assert page.inner_text("#count") == "2 of 34"
    page.fill("#name", "Browser test")
    page.click("#rec")
    page.wait_for_function("document.getElementById('time').textContent >= '0:00:01'", timeout=8000)
    assert page.inner_text("#rec") == "Stop" and pastor.locator("input").is_disabled()
    page.reload()  # the take goes on, and a new page shows it
    page.wait_for_function("document.getElementById('rec').textContent === 'Stop'", timeout=8000)
    page.click("#rec")

    take = page.locator(".rec-take", has_text="Browser test")
    take.wait_for(timeout=8000)
    assert "2 tracks" in take.inner_text()
    take.locator("summary").click()
    with page.expect_download() as d:
        take.locator(".rec-tracks a").first.click()
    with wave.open(str(d.value.path())) as w:
        assert w.getnframes() > 48000
    take.get_by_text("Delete…").click()
    take.wait_for(state="detached", timeout=5000)
    assert page.inner_text("#error") == ""


def test_record_page_fits_a_phone(page):
    page.set_viewport_size({"width": 390, "height": 844})
    open_page(page, "/record")
    page.locator(".rec-input").first.wait_for(timeout=8000)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
