"""Multitrack recording: the /record page.

Routes (besides EngineModule's /record, /api/record/status, /state and WS /ws/record;
the state is described in engine.py):
  POST /api/record/start                    {"inputs": [0-based, ...], "name": "optional"}
  POST /api/record/stop                     finish the take
  GET  /api/record/takes                    {"takes": [...]}: the finished takes, newest first
  GET  /api/record/takes/<id>/zip           the whole take
  GET  /api/record/takes/<id>/tracks/<n>    one track's WAV (n: its place in "tracks")
  POST /api/record/takes/<id>/delete        {"confirm": true}
"""

from __future__ import annotations

from flask import Blueprint, Response, jsonify, request, send_file

from ..modules import EngineModule
from .engine import RecordEngine, RecordError

MAX_NAME = 60


class RecordModule(EngineModule):
    name = "record"
    engine: RecordEngine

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
            engine.finish_take()
            return jsonify({"ok": True})

        @bp.get("/takes")
        def takes():
            return jsonify({"takes": engine.takes()})

        @bp.get("/takes/<take_id>/zip")
        def take_zip(take_id: str):
            engine.check_finished(take_id)
            headers = {"Content-Disposition": f'attachment; filename="{take_id}.zip"'}
            return Response(engine.store.zip(take_id), mimetype="application/zip", headers=headers)

        @bp.get("/takes/<take_id>/tracks/<int:n>")
        def track(take_id: str, n: int):
            engine.check_finished(take_id)
            path = engine.store.track(take_id, n)
            if not path.is_file():
                raise KeyError(n)
            return send_file(path, mimetype="audio/wav", as_attachment=True, download_name=f"{take_id}_{path.name}")

        @bp.post("/takes/<take_id>/delete")
        def delete(take_id: str):
            if (request.get_json(silent=True) or {}).get("confirm") is not True:
                return jsonify({"error": 'deleting a take needs {"confirm": true}'}), 400
            engine.delete_take(take_id)
            return jsonify({"ok": True})
