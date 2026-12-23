"""A demo server for the live and browser tests: the app with every device simulated, on a
socket the tests opened (so no other process can take its port) with throwaway state files.

``DemoServer`` starts one in its own process and returns once the simulated desk has been
read. conftest.py starts a shared one per run (``read_only``: it refuses anything but GET, so
no test can change what another is looking at, and tells every page nobody else is there) and one per test that uses ``own_server``.
The simulated desk's random fader drift is off: nothing moves unless the test moves it.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _server_env() -> dict[str, str]:
    """This environment, with the compiled modules kept for the next server (outside the repo, where
    the dev container writes none)."""
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONPYCACHEPREFIX": f"{tempfile.gettempdir()}/tf-test-pycache"}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    return env


class DemoServer:
    def __init__(self, read_only: bool = False, start_s: float = 30.0) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="tf-test-server-"))
        cfg = (ROOT / "config.dev.toml").read_text(encoding="utf-8").replace('".dev/', f'"{self.dir.as_posix()}/')
        (self.dir / "config.toml").write_text(cfg, encoding="utf-8")
        with socket.create_server(("127.0.0.1", 0), backlog=64) as s, open(self.dir / "server.log", "w") as log:
            self.url = f"http://127.0.0.1:{s.getsockname()[1]}"
            args = [str(self.dir / "config.toml"), str(s.fileno()), "read-only" if read_only else "own"]
            self._proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), *args],
                cwd=ROOT,
                stdin=subprocess.PIPE,  # closes when the tests end, however they end: the server stops
                stdout=subprocess.DEVNULL,
                stderr=log,
                pass_fds=[s.fileno()],
                env=_server_env(),
            )
        try:
            self._wait_ready(time.monotonic() + start_s)
        except BaseException:
            self.stop()
            raise

    def _get(self, path: str):
        with urllib.request.urlopen(self.url + path, timeout=5) as r:
            return json.loads(r.read())

    def _ready(self) -> bool:
        m = self._get("/api/status")["modules"]
        if not (m["audio"]["frames"] and m["tf5"]["connected"] and m["rf"]["connected"]):
            return False
        # The initial read of the desk is over: its EQ, and the mix names (read last). Until then
        # the pages' strip is still being filled in.
        return self._get("/api/tf5/eq/0").get("synced") and None not in self._get("/api/tf5/channels")["mixes"]

    def _wait_ready(self, deadline: float) -> None:
        error: object = "not ready"
        while time.monotonic() < deadline and self._proc.poll() is None:
            try:
                if self._ready():
                    return
            except OSError as e:
                error = e
            time.sleep(0.05)  # poll: the server is still starting
        log = (self.dir / "server.log").read_text(encoding="utf-8")[-2000:]
        raise RuntimeError(f"the demo server didn't start ({error}):\n{log}")

    def stop(self) -> None:
        self._proc.kill()
        self._proc.wait()
        if self._proc.stdin:
            self._proc.stdin.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def main(config: str, fd: int, read_only: bool) -> None:
    """The server process."""
    from flask import jsonify, request
    from werkzeug.serving import make_server

    import tf_daemon.app as app_module
    from tf_daemon.__main__ import setup_logging, source_overrides
    from tf_daemon.config import load_config

    def stop_with_the_tests() -> None:
        sys.stdin.buffer.read()
        os._exit(0)

    threading.Thread(target=stop_with_the_tests, daemon=True).start()
    setup_logging("WARNING")
    app_module.SimConsole = partial(app_module.SimConsole, drift_s=0)  # type: ignore[assignment,misc]
    cfg = load_config(config, source_overrides(demo=True))

    def source_already_running(*args, **kw):  # the first spectrum needs 0.7 s of audio: don't wait for it
        source = build_source(*args, **kw)
        source.head_start_s = cfg.dsp.fft_size / cfg.audio.samplerate + 0.1
        return source

    build_source = app_module.build_source
    app_module.build_source = source_already_running  # type: ignore[assignment]
    app = app_module.create_app(cfg, app_module.build_modules(cfg), config_path=config)

    @app.before_request
    def refuse_changes():
        if read_only and request.path.startswith("/api/people/"):  # each page is alone here, whoever else tests
            pin = {"available": False, "set": False, "unlocked": True}
            return jsonify({"name": "Test", "people": [], "changes": [], "sweep": None, "pin": pin})
        if read_only and request.method not in ("GET", "HEAD", "OPTIONS"):
            return jsonify({"ok": False, "error": "shared by every test: use the own_server fixture to change it"}), 403

    make_server("127.0.0.1", 0, app, threaded=True, fd=fd).serve_forever()


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), sys.argv[3] == "read-only")
