"""Shared test helpers."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from werkzeug.serving import make_server

from tf_daemon.config import Config, config_from

# Synthetic audio and no RF / wireless: what most tests need. The TF5 is off
# until a test gives it a host (or a demo source).
BASE: dict[str, Any] = {"audio": {"source": "synth"}, "rf": {"source": "off"}, "qlxd": {"source": "off"}}


def make_config(**sections: Any) -> Config:
    """A validated Config: BASE with ``sections`` merged in, TOML-shaped:
    ``make_config(tf5={"host": "127.0.0.1"}, channels=[{"index": 0}])``."""
    data: dict[str, Any] = {k: dict(v) for k, v in BASE.items()}
    for name, value in sections.items():
        data[name] = {**data.get(name, {}), **value} if isinstance(value, dict) else value
    return config_from(data)


def wait_until(pred: Callable[[], Any], timeout: float = 6.0) -> bool:
    """Poll ``pred`` until it is true (then True) or ``timeout`` s pass (AssertionError).
    Tests wait for a condition like this, never for a fixed time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)  # poll
    raise AssertionError("condition not reached in time")


def at_once(calls: list[Callable[[], Any]]) -> list[Any]:
    """Run every call in its own thread, all let go at the same moment; their results in order."""
    gate = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> Any:
        gate.wait(timeout=5)
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


@contextlib.contextmanager
def serving(app: Any) -> Iterator[int]:
    """``app`` on a real local HTTP server of its own, for the block; its port."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    server.daemon_threads = True  # type: ignore[attr-defined]
    server.block_on_close = False  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def live_url() -> str:
    """The server the live and browser tests run against, now: the shared read-only one, or the
    test's own (conftest.py's ``own_server``). Call it in the test, don't keep it in a constant."""
    return os.environ.get("TF_DAEMON_URL", "").rstrip("/")


def get_json(path: str) -> Any:
    with urllib.request.urlopen(live_url() + path, timeout=5) as r:
        return json.loads(r.read())


def put_json(path: str, body: dict[str, Any]) -> None:
    """Change something on the test's own server, as a person confirming it would."""
    data = json.dumps({**body, "confirm": True}).encode()
    headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(live_url() + path, method="PUT", headers=headers, data=data)
    urllib.request.urlopen(req, timeout=10).read()


# ---------------------------------------------------------------- browser tests: ``page`` is Playwright's


def open_page(page: Any, path: str) -> None:
    """Load one of the live server's pages in a Playwright page."""
    page.goto(live_url() + path)
    page.wait_for_load_state("domcontentloaded")


def wait_page(page: Any, pred: Callable[[], Any], what: str, timeout: float = 6.0) -> None:
    """wait_until for a browser test: the page keeps running meanwhile. For what only Python can
    see (the desk, the requests made); for the page itself use page.wait_for_function."""
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"never happened: {what}")
        page.wait_for_timeout(50)  # poll


class Errors(list):
    """The ``page`` fixture's, without what the browser notes itself: how the server
    ends a closed socket, a refused save (409)."""

    def append(self, error):
        if not any(known in error for known in ("Invalid frame header", "received after close", "409")):
            super().append(error)


def wait_frames(page: Any, n: int = 3) -> None:
    """Let the page draw ``n`` frames with the option just set."""
    page.evaluate(
        "(n) => new Promise((ok) => { const f = () => (n-- > 0 ? requestAnimationFrame(f) : ok()); f(); })", n
    )


def steady_box(page: Any, selector: str) -> dict[str, float]:
    """Where an element is once it has stayed put, and the same element, for 15 frames: before
    pressing the mouse at a position (a click by selector waits by itself)."""
    return page.evaluate(
        """(sel) => new Promise((ok) => {
            let el = null, at = "", n = 0;
            const f = () => {
                const e = document.querySelector(sel), r = e?.getBoundingClientRect(), now = JSON.stringify(r);
                n = e && e === el && now === at ? n + 1 : 0;
                [el, at] = [e, now];
                if (n >= 15) ok({x: r.x, y: r.y, width: r.width, height: r.height}); else requestAnimationFrame(f);
            };
            f(); })""",
        selector,
    )


def strip_ready(page: Any) -> None:
    """The console strip is whole and stays: it is built again as the desk's values and the
    channel's EQ arrive (its fader is writable from then on)."""
    page.locator("#console-panel .cp-track.writable").wait_for(timeout=10000)
    page.locator("#console-panel .cp-eq").wait_for(timeout=10000)
    steady_box(page, "#console-panel .cp-cap")


def eq_settled(page: Any) -> None:
    """The EQ on the plot shows what the desk has: the page's writes are answered and the handles
    have stopped moving (eqedit.js takes the desk's echoes 250 ms after the last answer)."""
    for _ in range(20):
        wait_page(page, lambda: not page.writes, "the page's writes answered")
        still = page.evaluate(
            """() => new Promise((ok) => {
                const at = () => JSON.stringify(window.tfEqHandles());
                const a = at(); setTimeout(() => ok(at() === a), 400);
            })"""
        )
        if still and not page.writes:
            return
    raise AssertionError("the EQ handles never settled")


def outlast_double_tap(page: Any) -> None:
    """Wait until another click can't make a double-tap with the last one (350 ms, eqedit.js)."""
    page.evaluate("() => new Promise((ok) => setTimeout(ok, 400))")


# Drawn pixels on a canvas: anything that isn't the page background. Sampled on a
# grid so it is cheap; a blank or failed canvas gives (close to) zero.
DRAWN = """(id) => {
  const c = document.getElementById(id);
  if (!c || !c.width || !c.height) return 0;
  const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
  const bg = [d[0], d[1], d[2]];
  let n = 0;
  for (let i = 0; i < d.length; i += 4 * 97) {
    if (Math.abs(d[i] - bg[0]) + Math.abs(d[i + 1] - bg[1]) + Math.abs(d[i + 2] - bg[2]) > 30) n++;
  }
  return n;
}"""
