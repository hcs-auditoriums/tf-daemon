"""Two people on the audio page at once, in a real (headless) browser against the demo server's
simulated desk: a page that lost its connection can't set the desk from old values, undo and
compare leave the other person's changes, and a change reaches the input it was made on. Each
test has a server (so a desk) of its own. Fixtures in conftest.py, like tests/test_browser.py.
"""

from __future__ import annotations

import json
import urllib.request

import pytest
from helpers import live_url, open_page, steady_box, wait_page

pytestmark = [
    pytest.mark.skipif(not live_url(), reason="TF_DAEMON_URL not set (no live server)"),
    pytest.mark.slow,
    pytest.mark.usefixtures("own_server"),
]
pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")

HM_GAIN, LM_GAIN = "PEQ/Bank/Band:1/Gain", "PEQ/Bank/Band:0/Gain"
HM_FREQ, LM_FREQ = "PEQ/Bank/Band:1/Frequency", "PEQ/Bank/Band:0/Frequency"
LIVE = "() => !document.getElementById('console-panel').inert && document.querySelector('.cp-track.writable')"


def call(path, body=None):
    req = urllib.request.Request(
        live_url() + path,
        method="PUT" if body else "GET",
        headers={"Content-Type": "application/json"},
        data=json.dumps({**body, "confirm": True}).encode() if body else None,
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def level(usb):
    return call("/api/tf5/channels")["channels"][usb]["params"]["Fader/Level"]["value"]


def gains(usb):
    return {b["label"]: b["gain"] for b in call(f"/api/tf5/eq/{usb}")["eq"]["bands"]}


def bands(usb):
    return {b["label"]: (b["freq"], b["gain"]) for b in call(f"/api/tf5/eq/{usb}")["eq"]["bands"]}


def wait_for(page, pred):
    """Until ``pred`` holds, with the page running meanwhile."""
    wait_page(page, pred, "the desk or the page got there", timeout=10)


class Errors(list):
    """The ``page`` fixture's, without what the browser notes itself: how the server
    ends a closed socket, a refused save (409)."""

    def append(self, error):
        if not any(known in error for known in ("Invalid frame header", "received after close", "409")):
            super().append(error)


class Link:
    """The page's /ws/audio through the test: cut it, or let only some messages through."""

    def __init__(self, page):
        self.opened, self.cut, self.passes, self.ws = 0, False, lambda m: True, None
        page.errors = Errors()
        page.route_web_socket("**/ws/audio", self._open)

    def _open(self, ws):
        if self.cut:
            ws.close()
            return
        self.opened, self.ws = self.opened + 1, ws
        server = ws.connect_to_server()
        ws.on_message(server.send)
        server.on_message(lambda m: self.passes(m) and ws.send(m))

    def close(self):
        self.cut = True
        self.ws.close()


def show(page, usb, eq=False):
    """The page on input ``usb``; ``page.puts`` collects the desk changes it asks for,
    ``page.answered`` those done."""
    url = live_url()
    page.puts, page.answered = [], []
    page.on("request", lambda r: r.method == "PUT" and page.puts.append(r.url.removeprefix(url)))
    page.on("requestfinished", lambda r: r.method == "PUT" and page.answered.append(r.url.removeprefix(url)))
    open_page(page, "/")
    # A condition waited for must not be a promise (it counts as true): the state is at hand.
    page.evaluate("import('/static/audio/shared.js').then(m => { window.pageState = m.state; })")
    page.locator(f'#channels [data-input="{usb}"]').click(timeout=10000)
    page.wait_for_function(LIVE, timeout=10000)
    if eq:
        page.evaluate("(e => { if (!e.checked) e.click(); })(document.getElementById('show-eq'))")
        page.locator("#eq-bar").wait_for(state="visible", timeout=8000)


def asked_for(page):
    """The desk changes asked for by now: a request made after them has been seen."""
    with page.expect_request("**/api/status"):
        page.evaluate("fetch('/api/status').then(r => r.text())")
    return page.puts


def settled(page):
    """The page's own EQ changes are answered and it shows the desk's state."""
    page.wait_for_function("!window.pageState.eqSettling", timeout=5000)


@pytest.fixture
def other(browser):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    yield ctx.new_page()
    ctx.close()


def cap(page):
    box = steady_box(page, ".cp-cap")
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def test_a_page_that_lost_its_connection_leaves_the_desk_alone(page):
    usb, link = 4, Link(page)
    was, on = level(usb), call("/api/tf5/channels")["channels"][usb]["params"]["Fader/On"]["value"]
    try:
        call(f"/api/tf5/fader/{usb}", {"level": 0, "on": 1})
        show(page, usb, eq=True)
        page.wait_for_function("document.querySelector('.cp-fadersec .cp-value').textContent === '0.0 dB'")
        x, y = cap(page)
        page.mouse.move(x, y)
        page.mouse.down()  # a drag is under way when the connection goes
        page.mouse.move(x, y + 5)
        wait_for(page, lambda: page.puts and len(page.answered) == len(page.puts))
        link.close()
        page.wait_for_function("document.getElementById('console-panel').inert")
        assert page.locator("#conn").text_content() == "Reconnecting…"
        call(f"/api/tf5/fader/{usb}", {"level": -3000})  # someone else, meanwhile
        page.puts.clear()
        page.mouse.move(x, y + 20)
        page.mouse.up()
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y + 2)
        # Not only out of the mouse's reach: the controls themselves do nothing.
        page.evaluate("""() => {
            document.querySelector('.cp-track').dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowUp'}));
            document.querySelector('button.cp-on').click();
            for (const b of document.querySelectorAll('#eq-bar .eqb-btn')) if (b.tagName === 'BUTTON') b.click();
        }""")
        assert asked_for(page) == [] and level(usb) == -30
        link.cut = False
        page.wait_for_function(LIVE, timeout=10000)
        page.mouse.move(x, y + 30)  # still held from before: not a drag any more
        page.mouse.up()
        page.wait_for_function("document.querySelector('.cp-fadersec .cp-value').textContent === '-30.0 dB'")
        assert asked_for(page) == []
        page.locator(".cp-track").press("ArrowUp")
        wait_for(page, lambda: level(usb) == -29)
        page.wait_for_function("!document.getElementById('eq-bar').inert", timeout=5000)
    finally:
        call(f"/api/tf5/fader/{usb}", {"level": -32768 if was is None else round(was * 100), "on": on})


def test_a_silent_connection_is_replaced_but_no_audio_is_not_silence(page):
    usb, link, now, rings = 4, Link(page), 1_800_000_000, []
    page.clock.set_fixed_time(now)  # the page's clock moves only when the test says so
    show(page, usb)

    def text_only(m):  # the desk connected, audio stopped: the server still sends the rings
        if isinstance(m, str) and json.loads(m)["type"] == "rings":
            rings.append(m)
        return False

    link.passes = text_only
    for n in range(3):  # 9 s with a word every 3 s, none of it audio
        now += 3
        page.clock.set_fixed_time(now)
        name = {"i": usb, "p": "Label/Name", "y": None, "v": f"Name {n}", "u": ""}
        link.ws.send(json.dumps({"type": "tf5-changes", "connected": True, "mixes": {}, "changes": [name]}))
        page.wait_for_function(f"document.querySelector('.cp-name')?.textContent === 'Name {n}'", timeout=5000)
    wait_for(page, lambda: len(rings) >= 2)
    assert link.opened == 1 and page.evaluate("!document.getElementById('console-panel').inert")

    dropped = []
    link.passes = lambda m: dropped.append(m)
    page.clock.set_fixed_time(now + 6)  # looks open, but dead (a phone that slept)
    page.wait_for_function("document.getElementById('console-panel').inert", timeout=5000)
    wait_for(page, lambda: any(isinstance(m, str) and json.loads(m)["type"] == "tf5" for m in dropped))
    assert link.opened == 2  # a new one, whose first words are lost as well
    link.passes = lambda m: True
    page.clock.set_fixed_time(now + 12)  # that one was dead too
    page.wait_for_function(LIVE, timeout=15000)
    assert link.opened == 3


def test_undo_redo_and_compare_leave_the_other_persons_bands(page, other):
    usb = 5
    was = call(f"/api/tf5/eq/{usb}")["eq"]
    raw = {b["label"]: (round(b["gain"] * 100), round(b["freq"] * 10)) for b in was["bands"]}

    def edit(who, key, gain):
        who.evaluate(f"import('/static/audio/eqedit.js').then(m => m.editEq('{key}', {{gain: {gain}}}))")
        wait_for(who, lambda: gains(usb)[key] == gain)
        for p in (page, other):  # both pages show it, their own changes settled
            settled(p)
            p.wait_for_function(
                f"window.pageState.eq.eq.bands.find(b => b.label === '{key}').gain === {gain}", timeout=5000
            )

    try:
        call(f"/api/tf5/eq/{usb}", {"changes": [[HM_GAIN, 0], [LM_GAIN, 0]]})
        show(page, usb, eq=True)
        show(other, usb, eq=True)
        bar = page.locator("#eq-bar")
        edit(page, "HM", 4)
        edit(other, "LM", -5)
        bar.get_by_role("button", name="Undo").click()
        wait_for(page, lambda: gains(usb)["HM"] == 0)
        settled(page)
        assert gains(usb)["LM"] == -5
        edit(other, "LM", -6)
        bar.get_by_role("button", name="Redo").click()
        wait_for(page, lambda: gains(usb)["HM"] == 4)
        settled(page)
        assert gains(usb)["LM"] == -6

        # Compare with before, and back: only what was changed here goes and comes.
        bar.locator("summary").click()
        bar.get_by_role("button", name="Compare with before").click()
        wait_for(page, lambda: gains(usb)["HM"] == 0)
        settled(page)
        assert gains(usb)["LM"] == -6
        edit(other, "LM", -7)
        bar.locator("summary").click()
        bar.get_by_role("button", name="Back to your EQ").click()
        wait_for(page, lambda: gains(usb)["HM"] == 4)
        settled(page)
        assert gains(usb)["LM"] == -7

        # Even while this page's own change of that setting is still settling: both at once.
        page.evaluate("""() => {
            const { eq } = window.pageState, theirs = structuredClone(eq);
            theirs.eq.bands.find(b => b.label === 'HM').gain = -3;
            window.whenBoth = Promise.all(['eqedit', 'eqhistory'].map(m => import(`/static/audio/${m}.js`)))
                .then(([edit, history]) => {
                    edit.editEq('HM', {gain: 5});
                    window.pageState.eqPushed = theirs;   // the desk: someone set -3 after that
                    return history.undoEq();
                });
        }""")
        assert page.evaluate("window.whenBoth") == ["HM"]
        edit(page, "HM", 3)  # not 4 again: the server sends an EQ only when it differs

        # The other person changed the same setting since: theirs stays, and the toolbar says so.
        edit(other, "HM", 2)
        page.puts.clear()
        page.evaluate("""() => {  // the note goes after a few seconds: keep what it said
            const note = document.querySelector('.eqb-note');
            new MutationObserver(() => { window.said ??= note.textContent; }).observe(note, {childList: true});
        }""")
        bar.get_by_role("button", name="Undo").click()
        page.wait_for_function("window.said === 'Changed since, kept: HM'", timeout=5000)
        assert asked_for(page) == [] and gains(usb)["HM"] == 2 and gains(usb)["LM"] == -7

        # One step over two settings of two bands (a paste): the band the other person then
        # changed, in one of them, stays wholly theirs; the other goes back.
        before = bands(usb)
        page.evaluate("""async () => {
            const E = await import('/static/audio/eqedit.js'), H = await import('/static/audio/eqhistory.js');
            const eq = E.eqSnapshot();
            for (const b of eq.bands) if (b.label === 'LM' || b.label === 'HM') Object.assign(b, {freq: 777, gain: 6});
            H.commit(window.pageState.input, H.collect(() => E.setEq(eq)));
        }""")
        wait_for(page, lambda: [bands(usb)[k] for k in ("LM", "HM")] == [(777, 6)] * 2)
        edit(other, "HM", 1)
        page.evaluate("window.said = null")
        bar.get_by_role("button", name="Undo").click()
        page.wait_for_function("window.said === 'Changed since, kept: HM'", timeout=5000)
        wait_for(page, lambda: bands(usb)["LM"] == before["LM"])
        settled(page)
        assert bands(usb)["HM"] == (777, 1)
    finally:
        call(
            f"/api/tf5/eq/{usb}",
            {
                "changes": [
                    [p, v]
                    for k, b in (("HM", (HM_GAIN, HM_FREQ)), ("LM", (LM_GAIN, LM_FREQ)))
                    for p, v in zip(b, raw[k], strict=True)
                ]
            },
        )


def test_a_change_waiting_to_go_out_reaches_the_input_it_was_made_on(page):
    a, b = 6, 7
    strips = {n: call(f"/api/tf5/strip/{n}")["gate"]["values"] for n in (a, b)}
    eqs, levels = {n: gains(n) for n in (a, b)}, {n: level(n) for n in (a, b)}
    try:
        for n in (a, b):
            call(f"/api/tf5/fader/{n}", {"level": -1000})
            call(f"/api/tf5/eq/{n}", {"changes": [[HM_GAIN, 0]]})
        held, holding = [], True  # a slow network: the first change of each kind is still out
        page.route(
            "**/api/tf5/*/*",
            lambda r: held.append(r) if holding and r.request.method == "PUT" else r.continue_(),
        )
        show(page, a, eq=True)
        page.locator(".cp-tools button", has_text="GATE").click()
        gate = page.locator("#strip-panel").get_by_label("Threshold", exact=True)
        gate.wait_for(timeout=8000)
        # On each input in turn: two quick changes of each kind (the second waits), then on.
        page.evaluate(
            """async ([a, b]) => {
                const { editEq } = await import('/static/audio/eqedit.js');
                const { selectInput } = await import('/static/audio/controls.js');
                const key = (k) => document.querySelector('.cp-track').dispatchEvent(new KeyboardEvent('keydown', {key: k}));
                const slide = (v) => { const e = document.querySelector('#strip-panel [aria-label=Threshold]');
                                       e.value = v; e.dispatchEvent(new Event('input')); };
                slide(200); slide(500);
                key('ArrowUp'); key('ArrowUp');
                editEq('HM', {gain: 1}); editEq('HM', {gain: 3});
                selectInput(b);
                await new Promise(done => { const t = setInterval(() => {
                    if (document.querySelector('.cp-track.writable')) { clearInterval(t); done(); } }, 5); });
                key('ArrowDown'); key('ArrowDown');
                editEq('HM', {gain: -1}); editEq('HM', {gain: -3});
                selectInput(a);
            }""",
            [a, b],
        )
        wait_for(page, lambda: len(held) == 3)
        holding = False
        for route in held:
            route.continue_()
        wait_for(page, lambda: gains(a)["HM"] == 3 and gains(b)["HM"] == -3)
        wait_for(page, lambda: level(a) == -8 and level(b) == -12)
        wait_for(page, lambda: call(f"/api/tf5/strip/{a}")["gate"]["values"]["threshold"] == -36)
        assert call(f"/api/tf5/strip/{b}")["gate"]["values"] == strips[b]
    finally:
        page.unroute_all(behavior="ignoreErrors")
        call(f"/api/tf5/strip/{a}", {"section": "gate", "changes": {"threshold": strips[a]["threshold"]}})
        for n in (a, b):
            call(f"/api/tf5/fader/{n}", {"level": -32768 if levels[n] is None else round(levels[n] * 100)})
            call(f"/api/tf5/eq/{n}", {"changes": [[HM_GAIN, round(eqs[n]["HM"] * 100)]]})


def test_a_fader_drag_survives_the_sidebar_being_rebuilt(page):
    usb = 8
    was = level(usb)
    try:
        call(f"/api/tf5/fader/{usb}", {"level": 0})
        show(page, usb)
        page.wait_for_function("document.querySelector('.cp-fadersec .cp-value').textContent === '0.0 dB'")
        x, y = cap(page)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y + 8)
        page.evaluate("""async () => {  // e.g. a channel renamed; rendered on the next frame
            (await import('/static/audio/console.js')).rebuildPanel();
            for (const _ of [1, 2]) await new Promise(requestAnimationFrame);
        }""")
        page.mouse.move(x, y + 60)
        page.mouse.up()
        wait_for(page, lambda: level(usb) is not None and level(usb) < -5)
    finally:
        call(f"/api/tf5/fader/{usb}", {"level": -32768 if was is None else round(was * 100)})


def test_saving_over_someone_elses_profile_asks_first(page, other):
    name = "Two people"

    def profiles():
        return {p["name"]: p["from"] for p in call("/api/vocal/profiles")["profiles"]}

    def save(who, usb):
        show(who, usb)
        who.locator(".cp-profmenu > summary").click()
        who.once("dialog", lambda d: d.accept(name))  # the "Save as" prompt
        who.locator(".cp-profiles").get_by_role("button", name="Save as…").click()

    page.errors = Errors()
    try:
        save(other, 0)
        wait_for(other, lambda: profiles().get(name) == "Pastor")
        save(page, 1)
        bar = page.locator(".cp-profiles")
        bar.get_by_text(f'"{name}" already exists.').wait_for(timeout=5000)
        bar.get_by_role("button", name="Cancel").click()
        assert bar.get_by_role("button", name="Replace").count() == 0 and profiles()[name] == "Pastor"
        page.once("dialog", lambda d: d.accept(name))
        bar.get_by_role("button", name="Save as…").click()
        bar.get_by_role("button", name="Replace").click(timeout=5000)
        wait_for(page, lambda: profiles()[name] == "Lead Vox")
        assert bar.get_by_role("button", name="Replace").count() == 0
    finally:
        page.request.post(live_url() + "/api/vocal/profiles/delete", data={"name": name})
