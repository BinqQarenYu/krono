"""
webui/darwin_blueprint.py — Dedicated Flask Blueprint for /darwin-arena Natural Selection UI.

Exposes live Darwin 50 -> 12 Funnel, Dual-Plane 2D (x_t, y_t) Regime Grid, Bot-to-Habitat
Alignment Matrix (Macro, Apex, Tiger, HVN + ALPHA Brain; NEON Air-Gapped), Stream Guard,
and MAP-Elites Champion Genomes.
"""

from __future__ import annotations

from typing import Optional
from flask import Blueprint, jsonify, render_template, request

from src.quant.darwin.live_arena_daemon import DarwinLiveArenaDaemon


def create_darwin_blueprint(
    daemon: Optional[DarwinLiveArenaDaemon] = None,
    auto_start_ws: bool = True,
) -> Blueprint:
    """Factory creating the isolated Flask Blueprint for /darwin-arena and /api/darwin/*."""
    dm = daemon or DarwinLiveArenaDaemon()
    if auto_start_ws:
        dm.start()

    bp = Blueprint("darwin_arena", __name__)
    bp.darwin_daemon = dm  # type: ignore[attr-defined]

    @bp.route("/darwin-arena")
    def darwin_arena_page():
        return render_template("darwin_arena.html")

    @bp.route("/api/darwin/state", methods=["GET"])
    def api_darwin_state():
        return jsonify(dm.build_dashboard_payload())

    @bp.route("/api/darwin/control/mode", methods=["POST"])
    def api_darwin_mode():
        payload = request.get_json(silent=True) or {}
        mode = str(payload.get("mode") or ("ENFORCE" if dm.enforcement_mode == "ADVISORY" else "ADVISORY")).upper()
        try:
            updated = dm.set_enforcement_mode(mode)
            dm.persist_snapshot()
            return jsonify({"ok": True, "enforcement_mode": updated, "enforcement_active": dm.should_enforce()})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/api/darwin/control/advance", methods=["POST"])
    def api_darwin_advance():
        res = dm.advance_bar_now()
        return jsonify({"ok": True, **res})

    return bp
