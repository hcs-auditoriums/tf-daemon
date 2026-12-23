"""System routes: the /config page, config.toml editing, and self-update.

Routes:
  GET  /config                  config / update page
  GET  /api/system/info         version, running revision, update source
  POST /api/system/check        compare the running revision with the remote branch
  POST /api/system/update       start deploy/update.sh (pull, reinstall, restart, roll back on failure);
                                body (optional): {ref}: a branch or commit id to run instead of
                                update.branch, to try something out (the next plain update goes back);
                                {force: true} as for restart
  GET  /api/system/refs         the remote's branches, for picking one
  GET  /api/system/update       update progress: {state, message, from, to, running, log}
  GET  /api/system/config       config.toml text, and every setting as the file sets it
                                (config_edit.settings: type, value, default, help, choices);
                                version: which text this is
  PUT  /api/system/config       body: {text, version: the one that was loaded}; validated before it
                                is written. 409 {changed, version} if the file is another version
                                by now, or no version is sent: nobody's changes are lost unseen
  PUT  /api/system/setting      body: {key, value}: one setting changed in the file (comments kept);
                                value null takes it out (back to its default). Validated first.
  POST /api/system/restart      restart the systemd service. 409 {busy: [...]} while something runs
                                that this would cut short (a recording, a ring-out), unless the
                                body is {force: true}

The update runs as the service user, preferably in its own systemd unit
(tf-daemon-update) so it survives our restart, can check the new version comes
up and roll back if not. Without that unit it runs as our child and the restart
ends it; the new process then finishes the bookkeeping (see Updater.status).
Starting the unit and restarting need root, so install-service.sh adds sudoers
rules for exactly the systemctl commands below.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from flask import Blueprint, Flask, jsonify, request

from . import __version__, config_edit
from .config import Config, UpdateConfig, load_config
from .files import write_atomic

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent.parent
UPDATE_SCRIPT = APP_DIR / "deploy" / "update.sh"
UPDATE_LOG = APP_DIR / ".update.log"
UPDATE_STATE = APP_DIR / ".update.json"  # written by update.sh
UPDATE_ENV = APP_DIR / ".update.env"  # read by the tf-daemon-update unit
RESTART_CMD = ["sudo", "-n", "systemctl", "restart", "--no-block", "tf-daemon"]
RESTART_CHECK_CMD = ["sudo", "-n", "-l", *RESTART_CMD[2:]]  # "may we?", without running it
RESTART_DELAY_S = 0.5
START_UPDATE_CMD = ["sudo", "-n", "systemctl", "start", "--no-block", "tf-daemon-update"]
FINAL_STATES = {"done", "up_to_date", "failed", "rolled_back"}
START_GRACE_S = 60  # time for update.sh to write its first state
RESTART_GRACE_S = 180  # time for the restarted service to pick up the update


def _git(*args: str, timeout: float = 15) -> str:
    out = subprocess.run(["git", *args], cwd=APP_DIR, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or f"git {args[0]} failed")
    return out.stdout.strip()


def current_revision() -> str | None:
    """HEAD of the checkout, or the REVISION file written by deploy.sh / update.sh."""
    if (APP_DIR / ".git").exists():
        try:
            return _git("rev-parse", "HEAD")
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
    rev = APP_DIR / "REVISION"
    return rev.read_text().strip() or None if rev.exists() else None


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_state() -> dict[str, Any] | None:
    try:
        return json.loads(UPDATE_STATE.read_text())
    except (OSError, ValueError):
        return None


def _write_state(**fields: Any) -> None:
    fields.setdefault("time", int(time.time()))
    write_atomic(UPDATE_STATE, json.dumps(fields))


def _start_update_unit() -> bool:
    try:
        return subprocess.run(START_UPDATE_CMD, capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# A branch name or a commit id: what git accepts, and nothing that could become an option or
# break the env file it is written to (no "-" first, no "..", no whitespace).
REF_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*/$)(?!.*\.lock$)[A-Za-z0-9._/-]{1,100}$")


class Updater:
    """Starts deploy/update.sh and reports on it from the state file it writes.

    The state file outlives both the script and this process, so whichever
    tf-daemon process is running when the page asks can answer.
    """

    def __init__(self, remote: str, branch: str, running_revision: str | None) -> None:
        self.remote, self.branch = remote, branch
        self.running_revision = running_revision
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def start(self, ref: str | None = None) -> bool:
        """Update to ``ref`` (a branch or commit id; default: the configured branch)."""
        ref = ref or self.branch
        if not REF_RE.match(ref):
            raise ValueError(f"not a branch or commit id: {ref!r}")
        with self._lock:
            if self.status()["running"]:
                return False
            UPDATE_ENV.write_text(f"UPDATE_REMOTE={self.remote}\nUPDATE_BRANCH={self.branch}\nUPDATE_REF={ref}\n")
            UPDATE_LOG.write_text("")
            _write_state(state="running", message="starting", pid=None, ref=ref, **{"from": self.running_revision})
            if _start_update_unit():
                log.info("Update started in the tf-daemon-update unit")
                return True
            # No unit (install-service.sh not rerun yet): run it as our child.
            env = {**os.environ, "UPDATE_REMOTE": self.remote, "UPDATE_BRANCH": self.branch, "UPDATE_REF": ref}
            env.pop("TF_UPDATE_DETACHED", None)
            with UPDATE_LOG.open("a") as logf:
                # Own session so it isn't tied to a request thread.
                self._proc = subprocess.Popen(
                    ["bash", str(UPDATE_SCRIPT)],
                    cwd=APP_DIR,
                    env=env,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            log.info("Update started in-process (pid %d); tf-daemon-update unit not available", self._proc.pid)
            return True

    def running_ref(self) -> str | None:
        """The branch or commit the last update switched to, when this process runs it."""
        st = _read_state() or {}
        to = st.get("to")
        if st.get("state") in ("done", "up_to_date", "restarting") and to and to == self.running_revision:
            return st.get("ref") or None
        return None

    def status(self) -> dict[str, Any]:
        if self._proc is not None:
            self._proc.poll()  # reap a finished child
        st = _read_state() or {"state": "idle", "message": ""}
        st = self._settle(st)
        text = UPDATE_LOG.read_text(errors="replace") if UPDATE_LOG.exists() else ""
        st["running"] = st["state"] not in FINAL_STATES and st["state"] != "idle"
        st["log"] = text[-20000:]
        return st

    def _settle(self, st: dict[str, Any]) -> dict[str, Any]:
        """Turn states whose writer is gone into a final state (and persist it)."""
        state, age = st.get("state"), time.time() - float(st.get("time", 0))
        if state == "restarting":
            # update.sh ran inside the old process and was stopped by the restart.
            if self.running_revision and self.running_revision == st.get("to"):
                return self._finish(st, "done", f"updated to {self.running_revision[:7]}")
            if age > RESTART_GRACE_S:
                return self._finish(
                    st,
                    "failed",
                    "the service was restarted but is not running the update; check journalctl -u tf-daemon",
                )
        elif state == "running" and not _pid_alive(st.get("pid")):
            if st.get("pid") is not None or age > START_GRACE_S:
                return self._finish(st, "failed", "the update stopped unexpectedly; see the log")
        return st

    def _finish(self, st: dict[str, Any], state: str, message: str) -> dict[str, Any]:
        st = {**st, "state": state, "message": message, "time": int(time.time())}
        try:
            _write_state(**st)
        except OSError:
            log.exception("Could not write %s", UPDATE_STATE)
        return st


def _validate_toml(text: str) -> Config:
    """The config ``text`` sets; ValueError (TOML syntax or ConfigError) if it isn't usable."""
    fd, tmp = tempfile.mkstemp(suffix=".toml")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return load_config(tmp)
    finally:
        os.unlink(tmp)


def _version(text: str) -> str:
    """Names one state of the config file's text."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _body() -> dict[str, Any]:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _restart_now() -> None:
    log.info("Restarting tf-daemon (requested from /config)")
    try:
        subprocess.run(RESTART_CMD, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        log.exception("Restart command failed")


def register_system(
    app: Flask, cfg: UpdateConfig, config_path: str | Path | None, busy: Callable[[], list[str]] = list
) -> None:
    """``busy``: what is running that a restart would cut short (``modules.busy``)."""
    config_lock = threading.Lock()  # held from reading the config file to writing it back
    cfg_file = Path(config_path).resolve() if config_path else None
    # The revision this process runs, fixed at startup: the checkout on disk
    # moves ahead of it while an update is in progress.
    running_revision = current_revision()
    updater = Updater(cfg.remote, cfg.branch, running_revision)
    bp = Blueprint("system", __name__, url_prefix="/api/system")

    def read_config() -> str:
        return cfg_file.read_text() if cfg_file is not None and cfg_file.exists() else ""

    def refuse_if_busy():
        """The 409 for a request that would restart the server now, or None to go ahead."""
        running = busy()
        if not running:
            return None
        if _body().get("force") is True:
            log.warning("Restart asked for in spite of: %s", ", ".join(running))
            return None
        return jsonify({"ok": False, "error": f"{', '.join(running)} in progress", "busy": running}), 409

    @app.get("/config")
    def config_page():
        return app.send_static_file("config.html")

    @bp.get("/info")
    def info():
        return jsonify(
            {
                "version": __version__,
                "revision": running_revision,
                "git_checkout": (APP_DIR / ".git").exists(),
                "remote": updater.remote,
                "branch": updater.branch,
                "ref": updater.running_ref(),  # a branch / commit switched to; None: as installed
                "config_path": str(cfg_file) if cfg_file else None,
            }
        )

    @bp.post("/check")
    def check():
        try:
            out = _git("ls-remote", updater.remote, f"refs/heads/{updater.branch}")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            return jsonify({"ok": False, "error": f"could not reach {updater.remote}: {e}"}), 502
        if not out:
            return jsonify({"ok": False, "error": f"branch {updater.branch!r} not found on the remote"}), 404
        latest = out.split()[0]
        current = running_revision
        return jsonify({"ok": True, "current": current, "latest": latest, "up_to_date": latest == current})

    @bp.post("/update")
    def update():
        if (refused := refuse_if_busy()) is not None:
            return refused
        ref = _body().get("ref") or None
        try:
            if ref is not None and not isinstance(ref, str):
                raise ValueError("ref must be a branch name or commit id")
            started = updater.start(ref)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        if not started:
            return jsonify({"ok": False, "error": "an update is already running"}), 409
        return jsonify({"ok": True}), 202

    @bp.get("/refs")
    def refs():
        try:
            out = _git("ls-remote", "--heads", updater.remote)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            return jsonify({"ok": False, "error": f"could not reach {updater.remote}: {e}"}), 502
        heads = [line.split("refs/heads/", 1)[1] for line in out.splitlines() if "refs/heads/" in line]
        return jsonify({"ok": True, "branches": sorted(heads, key=lambda b: (b != updater.branch, b))})

    @bp.get("/update")
    def update_status():
        return jsonify(updater.status())

    @bp.get("/config")
    def get_config():
        if cfg_file is None:
            return jsonify({"ok": False, "error": "no config file in use"}), 404
        text = read_config()
        try:
            settings = config_edit.settings(_validate_toml(text), text)
        except ValueError:
            settings = None  # the file doesn't load: edit it as text
        return jsonify(
            {
                "ok": True,
                "path": str(cfg_file),
                "text": text,
                "version": _version(text),
                "settings": settings,
                "common": config_edit.COMMON,
            }
        )

    @bp.put("/config")
    def put_config():
        if cfg_file is None:
            return jsonify({"ok": False, "error": "no config file in use"}), 404
        text, version = _body().get("text"), _body().get("version")
        if not isinstance(text, str):
            return jsonify({"ok": False, "error": 'body must be {"text": "...", "version": "..."}'}), 400
        try:
            _validate_toml(text)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        with config_lock:
            now = _version(read_config())
            if version != now:
                error = "config.toml has changed since you loaded it"
                if version is None:  # a page from before versions, or a script
                    error = "not saved: load config.toml again first (its version is needed to save it)"
                return jsonify({"ok": False, "error": error, "changed": True, "version": now}), 409
            write_atomic(cfg_file, text, keep_mode=True)
        log.info("Config written to %s", cfg_file)
        return jsonify({"ok": True, "version": _version(text)})

    @bp.put("/setting")
    def put_setting():
        if cfg_file is None:
            return jsonify({"ok": False, "error": "no config file in use"}), 404
        key, value = _body().get("key"), _body().get("value")
        try:
            if not isinstance(key, str):
                raise ValueError('body must be {"key": "table.name", "value": ...}')
            with config_lock:
                text = read_config()
                if value is None:
                    text = config_edit.unset_value(text, key)
                else:
                    text = config_edit.set_value(text, key, config_edit.parse_value(key, value))
                settings = config_edit.settings(_validate_toml(text), text)
                write_atomic(cfg_file, text, keep_mode=True)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        log.info("Config: %s = %r", key, value)
        return jsonify({"ok": True, "text": text, "version": _version(text), "settings": settings})

    @bp.post("/restart")
    def restart():
        if (refused := refuse_if_busy()) is not None:
            return refused
        # systemctl runs inside the service it restarts, so systemd may kill it
        # before it exits and its exit code says nothing. Check permission up
        # front, answer, then restart once the response is out.
        try:
            out = subprocess.run(RESTART_CHECK_CMD, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            return jsonify({"ok": False, "error": f"cannot restart: {e}"}), 500
        if out.returncode != 0:
            return jsonify(
                {
                    "ok": False,
                    "error": "not allowed to restart the service; "
                    "run  sudo bash deploy/install-service.sh  on the server",
                }
            ), 500
        threading.Timer(RESTART_DELAY_S, _restart_now).start()
        return jsonify({"ok": True})

    app.register_blueprint(bp)
