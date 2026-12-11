"""Flask Blueprint for the 24/7 Always-On Paper Trading Fleet Manager."""

from __future__ import annotations

from typing import Optional
from flask import Blueprint, jsonify

from runtime.paper_fleet import PaperFleetManager


def create_fleet_blueprint(fleet_manager: Optional[PaperFleetManager]) -> Blueprint:
    bp = Blueprint("paper_fleet", __name__)

    @bp.route("/api/fleet/status", methods=["GET"])
    def get_fleet_status():
        if fleet_manager is None:
            return jsonify({"ok": False, "error": "PaperFleetManager not initialized"}), 503
        return jsonify({"ok": True, **fleet_manager.status()})

    @bp.route("/api/fleet/bots/<bot_id>/pause", methods=["POST"])
    def pause_fleet_bot(bot_id: str):
        if fleet_manager is None:
            return jsonify({"ok": False, "error": "PaperFleetManager not initialized"}), 503
        ok = fleet_manager.pause_bot(bot_id)
        if not ok:
            return jsonify({"ok": False, "error": f"Unknown bot_id: {bot_id}"}), 404
        return jsonify({"ok": True, "bot_id": bot_id, "paused": True})

    @bp.route("/api/fleet/bots/<bot_id>/resume", methods=["POST"])
    def resume_fleet_bot(bot_id: str):
        if fleet_manager is None:
            return jsonify({"ok": False, "error": "PaperFleetManager not initialized"}), 503
        ok = fleet_manager.resume_bot(bot_id)
        if not ok:
            return jsonify({"ok": False, "error": f"Unknown bot_id: {bot_id}"}), 404
        return jsonify({"ok": True, "bot_id": bot_id, "paused": False})

    @bp.route("/api/fleet/bots/<bot_id>/restart", methods=["POST"])
    def restart_fleet_bot(bot_id: str):
        if fleet_manager is None:
            return jsonify({"ok": False, "error": "PaperFleetManager not initialized"}), 503
        ok = fleet_manager.restart_bot(bot_id)
        if not ok:
            return jsonify({"ok": False, "error": f"Unknown bot_id: {bot_id}"}), 404
        return jsonify({"ok": True, "bot_id": bot_id, "restarted": True})

    return bp
