"""The servers and fixtures the tests share.

A run that includes the live or browser tests starts one demo server (demo_server.py) before
the parallel workers, which share it: TF_DAEMON_URL (or set that yourself, to a server started
with ``--demo``). It is read-only: a request that would change it is refused. A test that
changes anything (the desk, a profile, a recording, a mic check, the config) uses
``own_server``: a server of its own, for that test alone. So no test sees another's changes,
in whatever order and however many at once they run.

The simulations run in real time, so they go first: the workers (and their browsers) run at
a lower priority than the servers, and on fewer processes than there are cores.

A test not marked ``slow`` fails if it takes longer than SLOW_LIMIT_S, so the quick loop
(``-m "not slow"``) stays quick. Mark a test that takes a second or more. The time a test
spent waiting for a free core isn't counted: that is the machine's, not the test's.

Also the fixtures several test files share: ``console`` (a simulated TF Editor
endpoint), ``client_for`` (TF Editor clients on it, stopped after the test), ``closed_port``,
and for the browser tests ``browser`` (headless Chromium) and ``page`` (a page that fails the
test on any script or console error).
"""

from __future__ import annotations

import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from demo_server import DemoServer
from editor_fakes import SimEditor

from tf_daemon.console.editor.client import TFEditorClient

LIVE_TESTS = ("test_live", "test_browser")
WORKER_NICE = 5
_shared: DemoServer | None = None
_launcher = ThreadPoolExecutor(1, "launcher")  # starts servers: see _make_way_for_the_servers


def _wanted(config) -> bool:
    args = [a for a in config.args if not a.startswith("-")]
    if not args:
        return True
    return any(any(t in a for t in LIVE_TESTS) or Path(a).is_dir() for a in args)


def pytest_xdist_auto_num_workers(config):
    """``-n auto``: leave a quarter of the cores to the servers and the browsers' own processes."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    return max(1, cores - max(1, cores // 4))


def pytest_collection_modifyitems(config, items):
    """Slow tests first, dealt out so each worker gets its share: xdist starts every worker on a
    contiguous part of the list, and by file the simulations and browsers all came last, at once."""
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    if workers > 1:
        items.sort(key=lambda i: i.get_closest_marker("slow") is None)  # stable: by file otherwise
        items[:] = [item for w in range(workers) for item in items[w::workers]]


def _make_way_for_the_servers() -> None:
    """Lower this worker's priority. Linux keeps it per thread, and what a thread starts inherits
    it: the launcher thread, started first, keeps the normal one for the servers it starts."""
    _launcher.submit(int).result()
    os.nice(WORKER_NICE)


def pytest_configure(config):
    global _shared
    if hasattr(config, "workerinput"):
        _make_way_for_the_servers()
    elif _wanted(config) and not os.environ.get("TF_DAEMON_URL"):
        _shared = DemoServer(read_only=True)  # an error here ends the run: nothing is skipped quietly
        os.environ["TF_DAEMON_URL"] = _shared.url  # workers start after this and inherit it


@pytest.fixture
def own_server(monkeypatch):
    """A demo server for this test alone, to change as it likes; helpers.live_url() is its address."""
    server = _launcher.submit(DemoServer).result()
    monkeypatch.setenv("TF_DAEMON_URL", server.url)
    yield server
    server.stop()


# Generous against the 1 s rule: neighbours on the same CPU still slow a test down a little.
SLOW_LIMIT_S = float(os.environ.get("TF_SLOW_LIMIT_S", "2.0"))


def _queued_s() -> float:
    """How long this thread has been ready to run but waiting for a core (Linux; 0 elsewhere)."""
    try:
        return int(Path("/proc/thread-self/schedstat").read_text().split()[1]) / 1e9
    except (OSError, IndexError):
        return 0.0


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    t0, queued0 = time.perf_counter(), _queued_s()
    yield
    item.own_time_s = time.perf_counter() - t0 - (_queued_s() - queued0)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if (
        rep.when == "call"
        and rep.passed
        and item.own_time_s > SLOW_LIMIT_S
        and item.get_closest_marker("slow") is None
        and not item.config.getoption("usepdb", False)
    ):
        rep.outcome = "failed"
        rep.longrepr = (
            f"{item.nodeid} took {item.own_time_s:.1f} s: speed it up (wait on a condition, shorter "
            f"simulation) or mark it @pytest.mark.slow (limit {SLOW_LIMIT_S} s, TF_SLOW_LIMIT_S)"
        )


def pytest_unconfigure(config):
    global _shared
    if _shared is not None:
        _shared.stop()
        _shared = None


@pytest.fixture
def closed_port():
    """A port nothing listens on: held until the test ends, so no other process can take it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        yield s.getsockname()[1]


@pytest.fixture
def console():
    fake = SimEditor()
    yield fake
    fake.close()


@pytest.fixture
def client_for():
    clients = []

    def make(fake, **kw):
        c = TFEditorClient("127.0.0.1", fake.port, **kw)
        clients.append(c)
        c.start()
        return c

    yield make
    for c in clients:
        c.stop()


@pytest.fixture(scope="session")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright not installed (the dev image has it)")
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    """A fresh page that records every script error and console error. ``page.writes``: its
    requests that change something, still unanswered (helpers.eq_settled)."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    # The Config page asks GitHub for the newest version as it opens, and for the branches when
    # "Try another" does: not from a test.
    ctx.route("**/api/system/check", lambda route: route.fulfill(json={"ok": True, "up_to_date": True, "latest": ""}))
    ctx.route("**/api/system/refs", lambda route: route.fulfill(json={"ok": True, "branches": ["main"]}))
    pg = ctx.new_page()
    pg.errors = []  # type: ignore[attr-defined]
    pg.on("pageerror", lambda e: pg.errors.append(f"pageerror: {e}"))
    pg.on("console", lambda m: m.type == "error" and pg.errors.append(f"console: {m.text}"))
    pg.writes = set()  # type: ignore[attr-defined]
    pg.on("request", lambda r: r.method != "GET" and pg.writes.add(r))
    pg.on("requestfinished", lambda r: pg.writes.discard(r))
    pg.on("requestfailed", lambda r: pg.writes.discard(r))
    yield pg
    errors = pg.errors
    ctx.close()
    assert errors == [], errors
