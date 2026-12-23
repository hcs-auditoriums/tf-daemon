"""EQ editing on the spectrum in a real (headless) browser, against the demo server's
simulated desk: drag, type, locks (in the settings), the toolbar (EQ / HPF on, undo, copy / paste / compare,
gain flat), double-tap and pinch. These change the desk's EQ, each on a server of its own
(``own_server``). Fixtures in conftest.py, like tests/test_browser.py.
"""

from __future__ import annotations

import pytest
from helpers import eq_settled, get_json, live_url, open_page, outlast_double_tap, put_json, steady_box, wait_page

pytestmark = [
    pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"),
    pytest.mark.slow,
    pytest.mark.usefixtures("own_server"),
]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

BAND_PATH = {"L": "BandL", "LM": "Band:0", "HM": "Band:1", "H": "BandH"}


def desk_eq(usb):
    return get_json(f"/api/tf5/eq/{usb}")["eq"]


def band(eq, label):
    return next(b for b in eq["bands"] if b["label"] == label)


def put_eq(usb, changes):
    put_json(f"/api/tf5/eq/{usb}", {"changes": changes})


def curve_states(page, ms=1500):
    """The EQ handles' heights each frame for ``ms``, as the distinct states they went through."""
    frames = page.evaluate(
        """ms => new Promise(done => { const out = [], t0 = performance.now();
            const f = () => { out.push(window.tfEqHandles().map(h => Math.round(h.y)).join(','));
                              if (performance.now() - t0 < ms) requestAnimationFrame(f); else done(out); };
            f(); })""",
        ms,
    )
    return [x for i, x in enumerate(frames) if not i or x != frames[i - 1]]


def assert_no_flash(states):
    """The curve moved straight to where it ended: it never went back to a state it had left."""
    assert len(states) == len(set(states)), f"the curve flashed back: {states}"


def wait_desk(page, usb, pred, what):
    wait_page(page, lambda: pred(desk_eq(usb)), what)


def handle(page, key):
    """A band's handle, once it is where the desk has it, in the window's coordinates."""
    eq_settled(page)
    h = page.evaluate("(k) => window.tfEqHandles().find(h => h.key === k)", key)
    box = steady_box(page, "#spectrum")
    return box["x"] + h["x"], box["y"] + h["y"]


HANDLE_YS = "Object.fromEntries(window.tfEqHandles().map(h => [h.key, h.y]))"


def put_eq_seen(page, usb, changes, keys):
    """Change the desk's EQ behind the page's back, and wait until the page shows it: each of the
    bands in ``keys`` has moved (their echoes arrive one by one)."""
    was = page.evaluate(HANDLE_YS)
    put_eq(usb, changes)
    page.wait_for_function(
        f"([was, keys]) => {{ const now = {HANDLE_YS}; return keys.every(k => Math.abs(now[k] - was[k]) > 1); }}",
        arg=[was, keys],
        timeout=4000,
    )
    eq_settled(page)


def show_eq(page, name):
    open_page(page, "/")
    page.wait_for_function("document.querySelectorAll('#channels button').length >= 1", timeout=8000)
    page.locator("#channels button", has_text=name).click()
    page.wait_for_function("!document.getElementById('eq-toggle').hidden", timeout=8000)
    page.click("#show-menu summary")
    page.check("#show-eq")
    page.click("#show-menu summary")
    page.wait_for_function("window.tfEqHandles && window.tfEqHandles().some(h => h.key === 'HM')", timeout=8000)


def double_tap(page, x, y):
    """Two quick taps, in one go in the page: sent one by one, a busy machine could put more
    than a double-tap's 350 ms between them."""
    page.mouse.move(x, y)
    page.evaluate(
        """([x, y]) => {
            const c = document.getElementById('spectrum');
            for (const type of ['pointerdown', 'pointerup', 'pointerdown', 'pointerup'])
                c.dispatchEvent(new PointerEvent(type, {pointerId: 1, pointerType: 'mouse', isPrimary: true, button: 0,
                    clientX: x, clientY: y, bubbles: true, cancelable: true}));
        }""",
        [x, y],
    )


def test_eq_bands_can_be_dragged_and_typed_on_the_spectrum(page):
    def desk_band(label):
        return band(desk_eq(0), label)

    open_page(page, "/")
    page.wait_for_function("document.querySelectorAll('#channels button').length >= 1", timeout=8000)
    page.locator("#channels button", has_text="Pastor").click()
    page.wait_for_function("!document.getElementById('eq-toggle').hidden", timeout=8000)
    page.click("#show-menu summary")
    page.check("#show-eq")
    page.click("#show-menu summary")
    page.wait_for_function("window.tfEqHandles && window.tfEqHandles().some(h => h.key === 'HM')", timeout=8000)
    assert page.evaluate("window.tfEqPreviewError()") < 0.05  # this page's maths = the desk's
    before = desk_band("HM")
    # The HPF has no gain: its handle sits on the 0 dB line (mid-plot), not on the curve.
    mid = page.evaluate(
        "(() => { const c = document.getElementById('spectrum'); return (12 + c.clientHeight - 26) / 2; })()"
    )
    assert abs(page.evaluate("window.tfEqHandles().find(h => h.key === 'HPF').y") - mid) < 0.5
    x, y = handle(page, "HM")
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 6):  # drag up and a little right
        page.mouse.move(x + 4 * i, y - 6 * i)
    # The dragged band's own curve is drawn under the total.
    page.wait_for_function("(window.tfEqBandShown() || {}).key === 'HM'", timeout=3000)
    assert page.evaluate("window.tfEqBandShown().peak") > 0
    readout = page.evaluate("window.tfEqReadout()")  # its values beside the handle
    assert "Hz" in readout and "dB" in readout and "Q " in readout
    page.mouse.up()
    wait_page(page, lambda: desk_band("HM")["gain"] > before["gain"], "more gain on the desk (dragged up)")
    page.mouse.click(*handle(page, "HM"))  # a click: its settings
    pop = page.get_by_role("dialog", name="EQ HM")
    pop.wait_for(timeout=3000)
    pop.get_by_label("Gain", exact=True).fill("-2.5")
    pop.get_by_label("Gain", exact=True).press("Enter")
    wait_page(page, lambda: desk_band("HM")["gain"] == -2.5, "the typed gain on the desk")
    at = handle(page, "HM")
    page.mouse.click(*at)  # clicked again: closed
    pop.wait_for(state="detached", timeout=3000)
    outlast_double_tap(page)
    page.mouse.click(*at)  # and again: open
    pop.wait_for(timeout=3000)
    page.keyboard.press("Escape")  # deselected: only the total curve
    page.wait_for_function("window.tfEqBandShown() === null", timeout=3000)
    assert page.evaluate("window.tfEqReadout()") is None  # only while dragging

    # A frequency lock (in the settings; there is none to tap on the plot) keeps the
    # frequency: a drag then changes only the gain.
    outlast_double_tap(page)
    page.mouse.click(*handle(page, "HM"))
    pop.wait_for(timeout=3000)
    pop.get_by_label("Lock Frequency").click()
    page.wait_for_function("window.tfEqHandles().find(h => h.key === 'HM').locked", timeout=3000)
    page.keyboard.press("Escape")
    pop.wait_for(state="detached", timeout=3000)
    outlast_double_tap(page)
    x, y = handle(page, "HM")
    locked = desk_band("HM")
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 6):  # up and well to the right
        page.mouse.move(x + 10 * i, y - 6 * i)
    assert "[locked]" in page.evaluate("window.tfEqReadout()")
    page.mouse.up()
    wait_page(page, lambda: desk_band("HM")["gain"] > locked["gain"], "more gain on the desk (locked drag)")
    at = handle(page, "HM")  # the drag's last write has landed
    moved = desk_band("HM")
    assert moved["gain"] > locked["gain"] and moved["freq"] == locked["freq"], moved

    # The settings: + steps the gain, and the locked frequency can't be typed in.
    page.mouse.click(*at)
    pop.wait_for(timeout=3000)
    assert pop.get_by_label("Frequency", exact=True).is_disabled()
    pop.get_by_label("Gain up").click()
    wait_page(page, lambda: desk_band("HM")["gain"] == moved["gain"] + 0.5, "the gain one step up")
    pop.get_by_label("Lock Frequency").click()  # unlocked again
    assert not pop.get_by_label("Frequency", exact=True).is_disabled()
    page.wait_for_function("!window.tfEqHandles().find(h => h.key === 'HM').locked", timeout=3000)

    # Dragged far past the plot's corner: the handle stays on the plot, the desk within its range.
    x, y = handle(page, "HM")
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 6):
        page.mouse.move(x + 400 * i, y - 200 * i)
    h = page.evaluate("window.tfEqHandles().find(h => h.key === 'HM')")
    page.mouse.up()
    box = page.locator("#spectrum").bounding_box()
    assert 0 <= h["x"] <= box["width"] and 0 <= h["y"] <= box["height"], h
    wait_page(page, lambda: desk_band("HM")["gain"] == 18, "the gain at its limit")
    assert desk_band("HM")["freq"] <= 20000


def test_eq_toolbar_double_tap_pinch_and_types(page):
    show_eq(page, "Lead Vox")
    bar = page.locator("#eq-bar")
    bar.wait_for(state="visible", timeout=4000)
    hm = "PEQ/Bank/Band:1"
    put_eq_seen(page, 1, [["PEQ/On", 1], [f"{hm}/Gain", 400], [f"{hm}/Q", 2000]], ["HM"])
    box = steady_box(page, "#spectrum")
    x, y = handle(page, "HM")
    double_tap(page, x, y)  # double-tap: gain back to 0
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 0, "HM at 0 dB")
    page.get_by_role("button", name="Undo").click()
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 4, "HM back at +4 dB (undo)")

    # Pinch around HM (below its handle): fingers apart widen it, a lower Q.
    x, y = x - box["x"], y - box["y"] + 80
    page.evaluate(
        """([x, y]) => {
            const c = document.getElementById('spectrum'), r = c.getBoundingClientRect();
            const ev = (type, id, dx) => c.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch',
                clientX: r.left + x + dx, clientY: r.top + y, bubbles: true, isPrimary: id === 21}));
            ev('pointerdown', 21, -20); ev('pointerdown', 22, 20);
            for (const d of [30, 45, 60]) { ev('pointermove', 21, -d); ev('pointermove', 22, d); }
            ev('pointerup', 22, 60); ev('pointerup', 21, -60);
        }""",
        [x, y],
    )
    wait_desk(page, 1, lambda e: band(e, "HM")["q"] < 1, "a lower HM Q after the pinch")

    # With a band selected (its settings open), a pinch is for it, wherever the fingers are:
    # here right over HM, while LM is the one selected.
    lm = "PEQ/Bank/Band:0"
    put_eq_seen(page, 1, [[f"{lm}/Gain", -400], [f"{lm}/Q", 2000]], ["LM"])  # a mid band: always a bell
    wait_desk(page, 1, lambda e: band(e, "LM")["gain"] == -4 and band(e, "LM")["q"] == 2, "LM a -4 dB bell")
    lmh = handle(page, "LM")  # the first pinch's last writes have landed
    hm_q = band(desk_eq(1), "HM")["q"]
    page.mouse.click(*lmh)
    page.get_by_role("dialog", name="EQ LM").wait_for(timeout=3000)
    page.evaluate(
        """([x, y]) => {
            const c = document.getElementById('spectrum'), r = c.getBoundingClientRect();
            const ev = (type, id, dx) => c.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch',
                clientX: r.left + x + dx, clientY: r.top + y, bubbles: true, isPrimary: id === 31}));
            ev('pointerdown', 31, -20); ev('pointerdown', 32, 20);
            for (const d of [30, 45, 60]) { ev('pointermove', 31, -d); ev('pointermove', 32, d); }
            ev('pointerup', 32, 60); ev('pointerup', 31, -60);
        }""",
        [x, y],
    )
    wait_desk(page, 1, lambda e: band(e, "LM")["q"] < 1, "a lower LM Q after the pinch")
    assert band(desk_eq(1), "HM")["q"] == hm_q  # the band under the fingers is untouched
    page.get_by_role("dialog", name="EQ LM").wait_for(timeout=1000)  # still selected, settings open
    page.keyboard.press("Escape")

    # EQ on / off from the toolbar.
    eq_btn = bar.get_by_role("button", name="EQ", exact=True)
    eq_btn.click()
    wait_desk(page, 1, lambda e: not e["on"], "the EQ off")
    eq_btn.click()
    wait_desk(page, 1, lambda e: e["on"], "the EQ on")

    # HPF on / off: the toolbar's button and the open settings' Off / On follow each other.
    hpf_btn = bar.get_by_role("button", name="HPF", exact=True)
    page.mouse.click(*handle(page, "HPF"))
    pop = page.get_by_role("dialog", name="EQ HPF")
    pop.wait_for(timeout=3000)
    was = hpf_btn.get_attribute("aria-pressed") == "true"
    checked = "document.querySelector('.eq-pop [role=radio][aria-checked=true]')?.textContent === '{}'"
    hpf_btn.click()
    wait_desk(page, 1, lambda e: e["hpf"]["on"] != was, "the HPF toggled from the toolbar")
    page.wait_for_function(checked.format("Off" if was else "On"), timeout=3000)
    pop.get_by_role("radio", name="On" if was else "Off").click()
    wait_desk(page, 1, lambda e: e["hpf"]["on"] == was, "the HPF back from its settings")
    page.wait_for_function(
        f"document.querySelector('#eq-bar [title^=High-pass]').ariaPressed === '{str(was).lower()}'", timeout=3000
    )
    page.keyboard.press("Escape")

    # Copy, gain flat, then A/B: the copied EQ (HM +4 dB) and back to flat.
    menu = bar.locator("summary")
    menu.click()
    bar.get_by_role("button", name="Copy").click()
    menu.click()
    bar.get_by_role("button", name="Gain flat").click()
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 0, "HM flat")
    ab = bar.get_by_role("button", name="A/B")
    ab.click()
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 4, "the copied EQ (A/B)")
    ab.click()
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 0, "back from A/B")

    # Compare with before: the EQ just before the first change made here (the double-tap,
    # HM at +4 dB). A change on the plot during it ends the comparison; "back" can't undo it.
    menu.click()
    bar.get_by_role("button", name="Compare with before").click()
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 4, "the EQ from before (HM +4 dB)")
    double_tap(page, *handle(page, "HM"))  # gain to 0 while comparing
    wait_desk(page, 1, lambda e: band(e, "HM")["gain"] == 0, "HM at 0 dB, changed while comparing")
    menu.click()
    item = bar.get_by_role("button", name="Compare with before")
    assert item.is_visible() and not bar.get_by_role("button", name="Back to your EQ").count()
    bar.get_by_role("button", name="Gain flat").click()  # the bands from before off again
    wait_desk(page, 1, lambda e: all(b["gain"] == 0 for b in e["bands"]), "every band flat")

    # A narrow bell (Q 10) is drawn to its real peak, not as a spike between the desk's points.
    # 1521.5 Hz is between two of the desk's 241 curve points: they peak at 11.67 dB.
    put_eq(1, [[f"{hm}/Gain", 1200], [f"{hm}/Q", 10000], [f"{hm}/Frequency", 15215]])
    wait_desk(page, 1, lambda e: band(e, "HM")["q"] == 10 and band(e, "HM")["freq"] == 1521.5, "HM at Q 10, 1521.5 Hz")
    # Gain, Q and frequency arrive one by one: wait for the page to have all three.
    page.wait_for_function("(p => p.desk > 5 && p.desk < 11.8)(window.tfEqPeaks())", timeout=4000)
    peaks = page.evaluate("window.tfEqPeaks()")
    assert abs(peaks["drawn"] - 12) < 0.05 and peaks["desk"] < 11.8, peaks

    # The high band's types, as on StageMix: bell, shelf, LPF.
    page.mouse.click(*handle(page, "H"))
    pick = page.get_by_role("dialog", name="EQ H").get_by_role("radiogroup", name="Type")
    assert pick.get_by_role("radio").all_inner_texts() == ["Bell", "Shelf", "LPF"]  # side by side, like the tabs
    pick.get_by_role("radio", name="LPF").click()
    wait_desk(page, 1, lambda e: band(e, "H")["type"] == "lpf" and band(e, "H")["on"], "H as an LPF")
    page.get_by_role("dialog", name="EQ H").get_by_role("radio", name="LPF", checked=True).wait_for(timeout=3000)


def test_whole_eq_changes_go_straight_to_the_new_curve(page):
    """Compare (and Undo, Paste, ...) write many values; the desk echoes them one at a time.
    The curve must not show the half-changed EQs in between (it flashed back and forth)."""
    show_eq(page, "BGV 1")
    bar = page.locator("#eq-bar")
    bar.wait_for(state="visible", timeout=4000)
    gains = {"L": 6, "LM": -5, "HM": 8, "H": -4}
    changes = [["PEQ/On", 1]] + [[f"PEQ/Bank/{BAND_PATH[k]}/Gain", g * 100] for k, g in gains.items()]
    put_eq_seen(page, 2, changes, list(gains))
    wait_desk(page, 2, lambda e: all(band(e, k)["gain"] == g for k, g in gains.items()), "four bands set")
    menu = bar.locator("summary")
    menu.click()
    bar.get_by_role("button", name="Gain flat").click()  # the first change here: "before" is the four gains
    wait_desk(page, 2, lambda e: all(band(e, k)["gain"] == 0 for k in gains), "every band flat")
    eq_settled(page)  # the desk's echoes of that are done
    menu.click()
    bar.get_by_role("button", name="Compare with before").click()
    assert_no_flash(curve_states(page))
    wait_desk(page, 2, lambda e: all(band(e, k)["gain"] == g for k, g in gains.items()), "the EQ from before")
    menu.click()
    bar.get_by_role("button", name="Back to your EQ").click()
    assert_no_flash(curve_states(page))
    wait_desk(page, 2, lambda e: all(band(e, k)["gain"] == 0 for k in gains), "back to flat")
