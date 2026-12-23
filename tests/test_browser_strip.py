"""A channel's gain / gate / comp / sends panel (audio/strip.js) in a real (headless) browser,
against the demo server: opened from the sidebar's tool row (IN, EQ, GATE, COMP, SEND, lit when
that part is on), each tab changes what it shows. On a server of its own (``own_server``).
Fixtures in conftest.py, like tests/test_browser.py.
"""

from __future__ import annotations

import pytest
from helpers import get_json, live_url, open_page, wait_page

pytestmark = [pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"), pytest.mark.slow]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

USB = 3  # "BGV 2" in the demo


def strip():
    return get_json(f"/api/tf5/strip/{USB}")


def test_strip_panel_tabs_change_the_channel(own_server, page):
    before = strip()
    send = before["sends"]["mixes"][0]
    open_page(page, "/")
    page.wait_for_function("document.querySelectorAll('#channels button').length >= 1", timeout=8000)
    page.locator("#channels button", has_text="BGV 2").click()
    side = page.locator("#console-panel")
    tools = side.get_by_role("toolbar", name="Channel settings")
    tools.wait_for(timeout=8000)
    assert tools.locator("button").all_inner_texts() == ["IN", "EQ", "GATE", "COMP", "SEND"]
    tools.get_by_role("button", name="IN").click()
    panel = page.locator("#strip-panel")
    panel.get_by_role("tab", name="Input").wait_for(timeout=4000)
    assert panel.get_by_role("tab", name="Input").get_attribute("aria-selected") == "true"
    panel.get_by_label("Gain", exact=True).wait_for(timeout=4000)

    panel.get_by_role("tab", name="Gate").click()
    gate_on = before["gate"]["values"]["on"]
    panel.get_by_role("button", name="GATE").click()
    wait_page(page, lambda: strip()["gate"]["values"]["on"] != gate_on, "the gate switched")
    page.wait_for_function(  # the GATE tool's light follows
        f"document.querySelector('#console-panel .cp-tools button:nth-child(3)').classList.contains('lit') === {str(not gate_on).lower()}",
        timeout=6000,
    )

    panel.get_by_role("tab", name="Comp").click()
    panel.locator(".dyn-graph").wait_for(timeout=2000)
    panel.get_by_role("button", name="Hard").click()
    wait_page(page, lambda: strip()["comp"]["values"]["knee"] == "hard", "a hard knee")

    page.keyboard.press("Escape")
    panel.wait_for(state="hidden", timeout=2000)
    tools.get_by_role("button", name="SEND").click()
    assert panel.get_by_role("tab", name="Sends").get_attribute("aria-selected") == "true"
    level = panel.get_by_label(f"{send['name']} level")
    level.evaluate("(e) => { e.value = '500'; e.dispatchEvent(new Event('input', {bubbles: true})); }")
    wait_page(page, lambda: strip()["sends"]["mixes"][0]["level"] == -25, f"{send['name']} at -25 dB")
