"""Multitrack recording: the /record page.

Routes (besides EngineModule's /record, /api/record/status, /state and WS /ws/record;
the state is described in engine.py):
  POST /api/record/start                    {"inputs": [0-based, ...], "name": "optional"}
  POST /api/record/stop                     finish the take; {"id": <take>}: 409 if another is recording
  GET  /api/record/takes                    {"takes": [...]}: the finished takes, newest first
  GET  /api/record/takes/<id>/zip           the whole take
  GET  /api/record/takes/<id>/tracks/<n>    one track's WAV (n: its place in "tracks")
  POST /api/record/takes/<id>/delete        {"confirm": true}; 409 while it is being downloaded
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from flask import Blueprint, Response, jsonify, request, send_file

from ..modules import EngineModule
from .engine import RecordEngine, RecordError

MAX_NAME = 60


def _when_sent(response: Response, done: Callable[[], None]) -> Response:
    """Call ``done`` when the server closes ``response``: sent, failed or the client gone.
    (``call_on_close`` misses files: the server is handed the file itself, see send_file.)"""
    body: Any = response.response
    close = body.close

    def close_both() -> None:
        try:
            close()
        finally:
            done()

    body.close = close_both
    return response


class RecordModule(EngineModule):
    name = "record"
    engine: RecordEngine

    def busy(self) -> str | None:
        take = self.engine.snapshot()["recording"]
        if take is None:
            return None
        minutes, seconds = divmod(int(take["seconds"]), 60)
        hours, minutes = divmod(minutes, 60)
        return f"Recording {hours}:{minutes:02d}:{seconds:02d}" if hours else f"Recording {minutes}:{seconds:02d}"

    def routes(self, bp: Blueprint) -> None:
        engine = self.engine

        @bp.errorhandler(RecordError)
        def refused(e: RecordError):
            return jsonify({"error": str(e)}), 409

        @bp.errorhandler(KeyError)
        def missing(e: KeyError):
            return jsonify({"error": "no such take or track"}), 404

        @bp.post("/start")
        def start():
            body = request.get_json(silent=True)
            body = body if isinstance(body, dict) else {}
            inputs, name = body.get("inputs"), body.get("name", "")
            if not isinstance(inputs, list) or not all(type(i) is int for i in inputs) or not isinstance(name, str):
                return jsonify({"error": 'body must be {"inputs": [<input>, ...], "name": "..."}'}), 400
            return jsonify({"ok": True, "take": engine.start_take(inputs, name.strip()[:MAX_NAME])})

        @bp.post("/stop")
        def stop():
            body = request.get_json(silent=True)
            take_id = body.get("id") if isinstance(body, dict) else None
            if take_id is not None and not isinstance(take_id, str):
                return jsonify({"error": "id must be a take's id"}), 400
            engine.finish_take(take_id)
            return jsonify({"ok": True})

        @bp.get("/takes")
        def takes():
            return jsonify({"takes": engine.takes()})

        @bp.get("/takes/<take_id>/zip")
        def take_zip(take_id: str):
            engine.check_finished(take_id)
            release = engine.store.hold(take_id)

            def body() -> Iterator[bytes]:
                try:
                    yield from engine.store.zip(take_id)
                finally:
                    release()

            headers = {"Content-Disposition": f'attachment; filename="{take_id}.zip"'}
            response = Response(body(), mimetype="application/zip", headers=headers)
            response.call_on_close(release)  # a body never started doesn't reach its finally
            return response

        @bp.get("/takes/<take_id>/tracks/<int:n>")
        def track(take_id: str, n: int):
            engine.check_finished(take_id)
            release = engine.store.hold(take_id)
            try:
                path = engine.store.track(take_id, n)
                if not path.is_file():
                    raise KeyError(n)
                name = f"{take_id}_{path.name}"
                return _when_sent(
                    send_file(path, mimetype="audio/wav", as_attachment=True, download_name=name), release
                )
            except BaseException:
                release()
                raise

        @bp.post("/takes/<take_id>/delete")
        def delete(take_id: str):
            if (request.get_json(silent=True) or {}).get("confirm") is not True:
                return jsonify({"error": 'deleting a take needs {"confirm": true}'}), 400
            engine.delete_take(take_id)
            return jsonify({"ok": True})
