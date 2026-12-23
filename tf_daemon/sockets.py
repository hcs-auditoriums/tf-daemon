"""Websocket clients that vanish are dropped, so they don't hold a server thread.

Each open websocket occupies one server thread. A phone that leaves the network says nothing,
so the server asks: a ping every PING_S; a client that hasn't answered by the next one is
closed (simple_websocket, 1008 "Ping/Pong timeout"), so within 2 x PING_S.

The ping alone isn't enough on a busy socket (/ws/audio): once the kernel's send buffer is
full, the ping blocks behind the data the client never took. UNACKED_MS has the kernel give up
on such a connection (Linux: TCP_USER_TIMEOUT), which ends both. Sends are also serialised,
as the ping comes from another thread than the data and mustn't land inside a frame.
"""

from __future__ import annotations

import socket
import threading
from typing import Any

from flask import Flask, request

PING_S = 25.0
UNACKED_MS = 40_000


class SerialSocket:
    """A socket whose ``sendall`` finishes one message before the next thread's starts."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._sending = threading.Lock()

    def sendall(self, data: bytes) -> None:
        with self._sending:
            self._sock.sendall(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def drop_dead_clients(app: Flask, ping_s: float = PING_S, unacked_ms: int = UNACKED_MS) -> None:
    """Ping every websocket of ``app`` and drop the clients that stop answering."""
    app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": ping_s}

    @app.before_request
    def prepare_socket() -> None:
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return
        for key in ("werkzeug.socket", "gunicorn.socket"):  # where simple_websocket looks for it
            sock = request.environ.get(key)
            if sock is None:
                continue
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, unacked_ms)
            request.environ[key] = SerialSocket(sock)
