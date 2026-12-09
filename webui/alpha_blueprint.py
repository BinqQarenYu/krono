"""
webui/alpha_blueprint.py — Isolated Flask Blueprint for Dedicated #alpha-brain Dashboard.

Keeps ALPHA's 4-Quadrant Learning, Neural Mastery, Direct Messenger, and Provider Health
dashboard completely decoupled from live execution routes so live telemetry stays fast
and uncluttered. Hydrates real fleet ledgers and runs PC-only autonomous self-play.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional
from flask import Blueprint, jsonify, render_template, request

from src.quant.alpha.alpha_ai_router import AlphaAIRouter
from src.quant.alpha.alpha_arena import AlphaSelfPlayArena
from src.quant.alpha.alpha_replay_buffer import AlphaReplayBuffer
from src.quant.alpha.alpha_runtime_worker import (
    AlphaAutonomousLoop,
    compute_live_gold_mine_forensics,
    compute_north_star_scoreboard,
)
from src.quant.alpha.experience_recorder import AlphaExperienceRecorder
from src.quant.alpha.fleet_knowledge_loader import (
    compact_knowledge_for_prompt,
    load_fleet_knowledge_digest,
)
from src.quant.alpha.realistic_paper_broker import RealisticPaperBroker


class AlphaDashboardRuntime:
    """Thread-safe container wiring Brain A (Arena/Buffer/Broker), Brain B (AI Router), and Autonomous Loop."""

    def __init__(
        self,
        arena: Optional[AlphaSelfPlayArena] = None,
        replay_buffer: Optional[AlphaReplayBuffer] = None,
        broker: Optional[RealisticPaperBroker] = None,
        ai_router: Optional[AlphaAIRouter] = None,
        data_dir: Optional[str] = None,
        auto_start_worker: bool = False,
        darwin_daemon: Optional[Any] = None,
    ):
        self.arena = arena or AlphaSelfPlayArena()
        self.replay_buffer = replay_buffer or AlphaReplayBuffer()
        self.broker = broker or RealisticPaperBroker()
        self.ai_router = ai_router or AlphaAIRouter(messages_log_path="data/alpha_messages.jsonl")
        self.darwin_daemon = darwin_daemon
        root_data = data_dir or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
        )
        self.data_dir = root_data
        self.experience_recorder = AlphaExperienceRecorder(
            ledger_path=os.path.join(root_data, "alpha_experiences.jsonl"),
            darwin_daemon=darwin_daemon,
        )
        self.worker = AlphaAutonomousLoop(
            arena=self.arena,
            replay_buffer=self.replay_buffer,
            broker=self.broker,
            ai_router=self.ai_router,
            data_dir=root_data,
            interval_seconds=300,
        )
        if auto_start_worker:
            self.ai_router.warm_ollama_async()
            self.worker.start()

    def build_state_payload(self) -> Dict[str, Any]:
        champ_manifest, _ = self.arena.get_active_champion()
        parity = self.broker.compute_parity()
        provenance = self.replay_buffer.provenance_summary()
        provider_health = self.ai_router.get_provider_health()

        prior_exp = "0"
        if champ_manifest.parent_id and champ_manifest.parent_id in self.arena.manifests:
            prior_m = self.arena.manifests[champ_manifest.parent_id]
            prior_exp = str(prior_m.oos_expectancy_pct)
            exp_delta = str(champ_manifest.oos_expectancy_pct - prior_m.oos_expectancy_pct)
        else:
            exp_delta = str(champ_manifest.oos_expectancy_pct)

        scoreboard = compute_north_star_scoreboard(self.arena, self.replay_buffer, self.broker)
        live_gold_mine = compute_live_gold_mine_forensics(self.replay_buffer)
        fleet_learnings = load_fleet_knowledge_digest(self.data_dir)
        darwin_summary = None
        if self.darwin_daemon is not None:
            dw = self.darwin_daemon.build_dashboard_payload()
            darwin_summary = {
                "ws_connected": dw["ws_connected"],
                "enforcement_mode": dw["enforcement_mode"],
                "enforcement_active": dw["enforcement_active"],
                "btc_tide_1m_pct": dw["btc_tide_1m_pct"],
                "active_arena_count": dw["funnel"]["active_arena_count"],
                "execution_ring_count": dw["funnel"]["execution_ring_count"],
                "execution_ring_symbols": dw["funnel"]["execution_ring_symbols"],
                "cell_counts": dw["funnel"]["cell_counts"],
                "stream_guard_zone": dw["stream_guard"]["zone"],
            }
        return {
            "training_paused": self.arena.training_paused,
            "worker_cycles": self.worker.cycle_count,
            "hydration_stats": self.worker.hydration_stats,
            "last_cycle_result": self.worker.last_cycle_result,
            "north_star": scoreboard,
            "live_gold_mine": live_gold_mine,
            "fleet_learnings": fleet_learnings,
            "darwin_alignment": darwin_summary,
            "active_champion": champ_manifest.to_dict(),
            "prior_expectancy_pct": prior_exp,
            "expectancy_delta_pct": exp_delta,
            "peak_elo": str(self.arena.peak_elo),
            "elo_history": list(self.arena.elo_history),
            "generations": [m.to_dict() for m in self.arena.manifests.values()],
            "neural_mastery": {
                "policy_entropy": str(champ_manifest.policy_entropy),
                "value_calibration_rmse": str(champ_manifest.value_calibration_rmse),
                "live_paper_parity_pct": str(parity.parity_pct),
                "parity_drift_flagged": parity.drift_flagged,
                "optimism_bias_pct": str(parity.optimism_bias_pct),
                "provenance": provenance,
            },
            "messages": self.ai_router.list_messages(limit=30),
            "provider_health": provider_health,
        }


def create_alpha_blueprint(
    runtime: Optional[AlphaDashboardRuntime] = None,
    auto_start_worker: bool = True,
    darwin_daemon: Optional[Any] = None,
) -> Blueprint:
    """Factory creating an isolated Flask Blueprint for /alpha-brain and /api/alpha/*."""
    rt = runtime or AlphaDashboardRuntime(auto_start_worker=auto_start_worker, darwin_daemon=darwin_daemon)
    bp = Blueprint("alpha_brain", __name__)
    bp.alpha_runtime = rt  # type: ignore[attr-defined]

    @bp.route("/alpha-brain")
    def alpha_brain_page():
        return render_template("alpha_brain.html")

    @bp.route("/api/alpha/state", methods=["GET"])
    def api_alpha_state():
        return jsonify(rt.build_state_payload())

    @bp.route("/api/alpha/ask", methods=["POST"])
    def api_alpha_ask():
        payload = request.get_json(silent=True) or {}
        question = str(payload.get("question", "")).strip()
        if not question:
            return jsonify({"error": "question is required"}), 400
        provider_pref = str(payload.get("provider", "OLLAMA")).upper()
        prefer_gemini = provider_pref in ("GEMINI", "GEMINI_VIP", "VIP")

        champ, _ = rt.arena.get_active_champion()
        parity = rt.broker.compute_parity()
        prov = rt.replay_buffer.provenance_summary()
        sb = compute_north_star_scoreboard(rt.arena, rt.replay_buffer, rt.broker)
        gm = compute_live_gold_mine_forensics(rt.replay_buffer)
        ctx: Dict[str, Any] = {
            "active_champion": champ.generation_id,
            "elo_rating": str(champ.elo_rating),
            "peak_elo": str(rt.arena.peak_elo),
            "graduation_stage": sb.get("stage"),
            "parity_pct": str(parity.parity_pct),
            "live_10x": prov["counts"].get("LIVE", 0),
            "paper_1x": prov["counts"].get("REALISTIC_PAPER", 0),
            "quarantined": prov["quarantined_legacy_count"],
            "real_18d": sb.get("data_hygiene", {}).get("real_telemetry_count", 0),
            "cycles": rt.worker.cycle_count,
        }
        if rt.darwin_daemon is not None:
            dw = rt.darwin_daemon.build_dashboard_payload()
            ctx["darwin_mode"] = dw["enforcement_mode"]
            ctx["darwin_ring"] = dw["funnel"]["execution_ring_symbols"][:6]
            ctx["darwin_cells"] = dw["funnel"]["cell_counts"]
            ctx["darwin_btc_tide_1m"] = dw["btc_tide_1m_pct"]
        if gm.get("available"):
            ctx["live_gold_mine"] = {
                "n": gm["live_trades_count"],
                "wr": gm["live_win_rate_pct"],
                "pf": gm["live_profit_factor"],
                "net_pct": gm["live_compounded_net_return_pct"],
                "fee_killed": gm["fee_killed_wins_count"],
                "top_win": [r["symbol"] for r in gm.get("top_live_winners", [])[:3]],
                "top_bleed": [r["symbol"] for r in gm.get("top_live_bleeders", [])[:3]],
            }
        sp_gym = rt.worker.last_cycle_result.get("self_play_gym") or {}
        if sp_gym.get("available"):
            ctx["gym_oos"] = {
                "chall_net": sp_gym.get("challenger_oos", {}).get("net_return_pct"),
                "chall_pf": sp_gym.get("challenger_oos", {}).get("profit_factor"),
                "trades": sp_gym.get("challenger_oos", {}).get("trades_executed"),
            }
        ctx["fleet"] = compact_knowledge_for_prompt(load_fleet_knowledge_digest(rt.data_dir))
        reply = rt.ai_router.ask_alpha(question, ctx, prefer_gemini=prefer_gemini)
        return jsonify({"message": reply.to_dict(), "provider_health": rt.ai_router.get_provider_health()})

    @bp.route("/api/alpha/control/train", methods=["POST"])
    def api_alpha_train_now():
        try:
            res = rt.worker.trigger_cycle_now(epochs=6)
            return jsonify({"ok": True, "cycle": res, "active_champion_id": rt.arena.active_champion_id})
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/api/alpha/control/pause", methods=["POST"])
    def api_alpha_pause():
        payload = request.get_json(silent=True) or {}
        paused = bool(payload.get("paused", not rt.arena.training_paused))
        if paused:
            rt.arena.pause_training()
        else:
            rt.arena.resume_training()
        return jsonify({"ok": True, "training_paused": rt.arena.training_paused})

    @bp.route("/api/alpha/control/quarantine", methods=["POST"])
    def api_alpha_quarantine():
        payload = request.get_json(silent=True) or {}
        gen_id = str(payload.get("generation_id") or rt.arena.active_champion_id)
        try:
            manifest = rt.arena.quarantine_generation(gen_id)
            return jsonify({
                "ok": True,
                "quarantined": manifest.to_dict(),
                "active_champion_id": rt.arena.active_champion_id,
            })
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404

    @bp.route("/api/alpha/control/rollback", methods=["POST"])
    def api_alpha_rollback():
        payload = request.get_json(silent=True) or {}
        target = payload.get("generation_id")
        try:
            restored = rt.arena.rollback_generation(target_gen_id=target)
            return jsonify({
                "ok": True,
                "active_champion": restored.to_dict(),
            })
        except (KeyError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400

    return bp
