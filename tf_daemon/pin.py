"""The optional PIN: looking stays open to everyone, changing anything asks for it once per device.

Routes:
  POST /api/pin/unlock   {"pin": "1234"}: this device may make changes from here on (a cookie).
                         403 when it is wrong, 429 with Retry-After after too many wrong tries
  PUT  /api/pin          {"pin": "1234"} sets or changes it, {"pin": ""} removes it. Every other
                         device has to enter the new one

Off until somebody sets one. While one is set, ``refuse_changes`` answers every request but a
GET / HEAD / OPTIONS with 401 {"pin": true} unless the device entered it: a route added later is
covered without a word, one that must stay open is named in ``OPEN``. The websockets carry
nothing that changes anything (audio/module.py), so they stay open.

The PIN itself is never kept, logged or sent: ``server.pin_file`` holds a salted scrypt hash, in a
file of its own because /api/system/config shows config.toml to everyone. A few digits are quickly
tried against even that hash, so the file must stay private too. Entering the PIN gives the
device a random session token (HttpOnly, SameSite=Strict cookie); the server keeps only its hash,
in memory, so a restart asks everyone again.

Over plain HTTP anyone on the network can read the PIN or the cookie as it passes. This keeps
people from changing things by mistake; it is not protection from someone determined.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

from flask import Flask, Response, jsonify, request

from .files import write_atomic

log = logging.getLogger(__name__)

COOKIE = "tf_session"
READS = ("GET", "HEAD", "OPTIONS")
SESSION_S = 30 * 24 * 3600.0
MAX_SESSIONS = 200  # the oldest dropped first

# Wrong tries within WINDOW_S before more are refused: from one address, and from all together.
WINDOW_S = 300.0
TRIES_EACH = 5
TRIES_ALL = 50

# Changes that never need the PIN: saying who is here, entering it, asking whether there is an
# update, and a page saying it is still watching the ring-out.
OPEN = {
    "/api/people/here",
    "/api/people/bye",
    "/api/pin/unlock",
    "/api/system/check",
    "/api/vocal/ringout/watch",
}
MUTE_AND_CANCEL = "/api/vocal/ringout/abort"  # open too, while a ring-out runs

_FORMAT = re.compile(r"[0-9]{4,12}")


class WrongPin(ValueError):
    pass


class TooManyTries(ValueError):
    def __init__(self, wait_s: float) -> None:
        super().__init__(f"too many wrong tries: wait {max(1, round(wait_s / 60))} min")
        self.wait_s = wait_s


def _hash(pin: str, salt: bytes) -> bytes:
    return hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class Pin:
    """The PIN (its hash, in ``path``) and the devices that entered it."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()  # setting and trying, one at a time
        self._stored: tuple[bytes, bytes] | None = None  # (salt, hash); None: no PIN
        self._sessions: dict[bytes, float] = {}  # a token's digest -> until when
        self._wrong: list[tuple[float, str]] = []  # (when, from which address)
        if path is not None and path.exists():
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                self._stored = (bytes.fromhex(d["salt"]), bytes.fromhex(d["hash"]))
            except (OSError, ValueError, KeyError, TypeError):
                self._stored = (b"", b"")  # matches nothing: a damaged file must not open the door
                log.error("Can't read %s: changes are locked. Delete it and restart to go without a PIN", path)

    @property
    def is_set(self) -> bool:
        return self._stored is not None

    def unlocked(self, token: str | None) -> bool:
        """Whether a device with this session may make changes."""
        if self._stored is None:
            return True
        return token is not None and self._sessions.get(_digest(token), 0.0) > self._clock()

    def unlock(self, pin: object, address: str) -> str:
        """A session token for the right PIN; WrongPin or TooManyTries."""
        with self._lock:
            now = self._clock()
            self._wrong = [w for w in self._wrong if now - w[0] < WINDOW_S]
            mine = [at for at, a in self._wrong if a == address]
            for tries, limit in ((mine, TRIES_EACH), ([at for at, _ in self._wrong], TRIES_ALL)):
                if len(tries) >= limit:
                    raise TooManyTries(tries[-limit] + WINDOW_S - now)
            if self._stored is None:
                raise WrongPin("no PIN is set")
            salt, stored = self._stored
            given = pin if isinstance(pin, str) and _FORMAT.fullmatch(pin) else ""
            if not hmac.compare_digest(_hash(given, salt), stored) or not given:
                self._wrong.append((now, address))
                log.warning("Wrong PIN from %s", address)
                raise WrongPin("wrong PIN")
            self._wrong = [w for w in self._wrong if w[1] != address]
            return self._new_session()

    def set(self, pin: object, token: str | None) -> str | None:
        """Set, change or (``""``) remove the PIN. Returns the caller's new session."""
        if self.path is None:
            raise ValueError("PINs are off (server.pin_file)")
        if pin != "" and not (isinstance(pin, str) and _FORMAT.fullmatch(pin)):
            raise ValueError("a PIN is 4 to 12 digits")
        with self._lock:
            if not self.unlocked(token):  # somebody else set one a moment ago
                raise PermissionError("enter the PIN first")
            if pin == "":
                self.path.unlink(missing_ok=True)
                self._stored = None
                self._sessions = {}
                log.info("PIN removed")
                return None
            salt = secrets.token_bytes(16)
            hashed = _hash(pin, salt)
            write_atomic(self.path, json.dumps({"salt": salt.hex(), "hash": hashed.hex()}) + "\n", parents=True)
            self.path.chmod(0o600)
            self._stored = (salt, hashed)
            self._sessions = {}
            log.info("PIN set")
            return self._new_session()

    def _new_session(self) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = self._clock() + SESSION_S
        while len(self._sessions) > MAX_SESSIONS:
            del self._sessions[next(iter(self._sessions))]
        return token


def register_pin(app: Flask, pin_file: str, ringing_out: Callable[[], bool]) -> Callable[[], dict[str, bool]]:
    """Guard ``app``'s changes. Returns what a page may know, for the device asking:
    {"available", "set", "unlocked"}."""
    pin = Pin(Path(pin_file) if pin_file else None)

    def session() -> str | None:
        return request.cookies.get(COOKIE)

    def with_session(token: str | None) -> Response:
        response = jsonify({"ok": True})
        if token is None:
            response.delete_cookie(COOKIE)
        else:
            response.set_cookie(
                COOKIE, token, max_age=int(SESSION_S), httponly=True, samesite="Strict", secure=request.is_secure
            )
        return response

    @app.before_request
    def refuse_changes():
        if request.method in READS or pin.unlocked(session()):
            return None
        rule = request.url_rule.rule if request.url_rule is not None else ""
        if rule in OPEN or (rule == MUTE_AND_CANCEL and ringing_out()):
            return None
        return jsonify({"ok": False, "pin": True, "error": "enter the PIN first"}), 401

    @app.post("/api/pin/unlock")
    def unlock():
        body = request.get_json(silent=True)
        try:
            token = pin.unlock(body.get("pin") if isinstance(body, dict) else None, request.remote_addr or "")
        except TooManyTries as e:
            return jsonify({"ok": False, "error": str(e)}), 429, {"Retry-After": str(int(e.wait_s) + 1)}
        except WrongPin as e:
            return jsonify({"ok": False, "error": str(e)}), 403
        return with_session(token)

    @app.put("/api/pin")
    def set_pin():
        body = request.get_json(silent=True)
        try:
            token = pin.set(body.get("pin") if isinstance(body, dict) else None, session())
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except PermissionError as e:
            return jsonify({"ok": False, "pin": True, "error": str(e)}), 401
        except OSError as e:
            log.exception("Could not write %s", pin.path)
            return jsonify({"ok": False, "error": f"not saved: {e.strerror}"}), 500
        return with_session(token)

    return lambda: {"available": pin.path is not None, "set": pin.is_set, "unlocked": pin.unlocked(session())}
