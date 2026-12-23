"""Websocket clients that vanish are dropped (tf_daemon/sockets.py), on real sockets."""

from __future__ import annotations

import base64
import os
import socket
import threading

import pytest
from flask import Flask
from flask_sock import ConnectionClosed, Sock
from helpers import make_config, wait_until
from simple_websocket import Client
from werkzeug.serving import make_server

from tf_daemon.app import create_app
from tf_daemon.sockets import PING_S, drop_dead_clients


@pytest.fixture
def server():
    """A small app with an idle and a busy websocket; ``open`` is how many clients each serves."""
    app = Flask(__name__)
    sock = Sock(app)
    drop_dead_clients(app, ping_s=0.2, unacked_ms=400)
    app.open = {"idle": 0, "busy": 0}  # type: ignore[attr-defined]

    @sock.route("/idle")
    def idle(ws):
        app.open["idle"] += 1
        try:
            while True:
                ws.receive()
        except ConnectionClosed:
            pass
        finally:
            app.open["idle"] -= 1

    @sock.route("/busy")
    def busy(ws):
        app.open["busy"] += 1
        try:
            while True:
                ws.send(os.urandom(60_000))
        except (ConnectionClosed, OSError):
            pass
        finally:
            app.open["busy"] -= 1

    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, srv.server_port
    srv.shutdown()


def silent_client(port: int, path: str) -> socket.socket:
    """A websocket client that shakes hands and is never heard from again (nor reads)."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", port))
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    assert s.recv(12) == b"HTTP/1.1 101"
    return s


@pytest.mark.parametrize("path", ["idle", "busy"])
def test_a_client_that_stops_answering_is_dropped(server, path):
    app, port = server
    s = silent_client(port, f"/{path}")
    try:
        wait_until(lambda: app.open[path] == 1, timeout=20)
        wait_until(lambda: app.open[path] == 0, timeout=20)  # its thread is free again
    finally:
        s.close()


def test_messages_still_go_both_ways():
    app = Flask(__name__)
    sock = Sock(app)
    drop_dead_clients(app)

    @sock.route("/echo")
    def echo(ws):
        while True:
            ws.send(ws.receive())

    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ws = Client.connect(f"ws://127.0.0.1:{srv.server_port}/echo")
    try:
        ws.send("hello")
        assert ws.receive(timeout=10) == "hello"
        ws.send(b"x" * 200_000)
        assert ws.receive(timeout=10) == b"x" * 200_000
    finally:
        ws.close()
        srv.shutdown()


def test_the_app_pings_its_websockets():
    app = create_app(make_config(), [], start=False)
    assert app.config["SOCK_SERVER_OPTIONS"]["ping_interval"] == PING_S == 25
