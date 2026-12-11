"""
webui/apha_ledger_blueprint.py — API Blueprint for Unified Trade Ledger & Hybrid APHA Panel.

Exposes:
- GET /api/unified-ledger/trades (filterable by bot_id, mode, strategy_tag, outcome, ollama_cluster_id)
- GET /api/apha/knowledge-state (kronos_fm weight_multiplier, vetoed_regimes, Ollama clusters, Gemini rules)
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

from flask import Blueprint, jsonify, request

from learning.apha_trainer import DEFAULT_KNOWLEDGE_STATE_PATH, load_apha_knowledge_state
from ledger.writer import UnifiedLedgerWriter


def create_apha_ledger_blueprint(
    ledger: UnifiedLedgerWriter | None = None,
    knowledge_state_path: str | None = None,
    cluster_buffer_path: str | None = None,
) -> Blueprint:
    bp = Blueprint("apha_ledger_bp", __name__)
    _ledger = ledger or UnifiedLedgerWriter(start_async_worker=False)
    _state_path = knowledge_state_path or DEFAULT_KNOWLEDGE_STATE_PATH
    _cluster_path = cluster_buffer_path or os.getenv(
        "APHA_CLUSTER_BUFFER_PATH", os.path.join("data", "apha_cluster_buffer.jsonl")
    )

    @bp.route("/api/unified-ledger/trades", methods=["GET"])
    def api_unified_ledger_trades():
        rows = _ledger.query_trades(
            bot_id=request.args.get("bot_id") or None,
            mode=request.args.get("mode") or None,
            strategy_tag=request.args.get("strategy_tag") or None,
            outcome=request.args.get("outcome") or None,
            ollama_cluster_id=request.args.get("ollama_cluster_id") or None,
            limit=int(request.args.get("limit", "100")),
        )
        return jsonify({"success": True, "count": len(rows), "trades": rows})

    @bp.route("/api/apha/knowledge-state", methods=["GET"])
    def api_apha_knowledge_state():
        state = load_apha_knowledge_state(_state_path)
        clusters: List[Dict[str, Any]] = []
        if os.path.exists(_cluster_path):
            try:
                with open(_cluster_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()[-20:]
                for ln in reversed(lines):
                    ln = ln.strip()
                    if ln:
                        clusters.append(json.loads(ln))
            except Exception:
                pass

        policies = state.get("policies") or {}
        kronos_policies = {k: v for k, v in policies.items() if k.startswith("kronos_fm|")}
        return jsonify({
            "success": True,
            "knowledge_state": state,
            "kronos_fm_policies": kronos_policies,
            "recent_ollama_clusters": clusters,
        })

    return bp
