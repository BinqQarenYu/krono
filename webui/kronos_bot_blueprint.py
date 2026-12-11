"""
webui/kronos_bot_blueprint.py — Dedicated Flask Blueprint for the Independent Pure Kronos-AI Bot.

Exposes clean, single-purpose contracts powering the rebuilt Neural Forecaster Dashboard:
- GET  /api/kronos-bot/state
- GET  /api/kronos-bot/symbol/<symbol>
- POST /api/kronos-bot/load-model
- POST /api/kronos-bot/cycle
- POST /api/kronos-bot/control
- POST /api/kronos-bot/paper-order
- POST /api/kronos-bot/replay
- POST /api/kronos-bot/aws-ingest  (fail-closed AWS-only signed packet verifier)
"""

from __future__ import annotations

import os
from flask import Blueprint, jsonify, request

from src.quant.kronos_ai_bot.bot_runner import PureKronosBotRunner
from src.quant.kronos_ai_bot.models import KronosSignalPacket, d


def create_kronos_bot_blueprint(
    runner: PureKronosBotRunner | None = None,
    auto_warmup: bool = False,
    experience_recorder: object | None = None,
) -> Blueprint:
    bp = Blueprint("kronos_pure_ai_bot", __name__)
    bot = runner or PureKronosBotRunner(experience_recorder=experience_recorder)
    bp.kronos_bot_runner = bot  # type: ignore[attr-defined]
    if auto_warmup and "PYTEST_CURRENT_TEST" not in os.environ:
        bot.start_background_warmup(run_initial_scan=True)

    @bp.route("/api/kronos-bot/state", methods=["GET"])
    def get_state():
        return jsonify({"success": True, "state": bot.get_state_snapshot()})

    @bp.route("/api/kronos-bot/symbol/<symbol>", methods=["GET"])
    def get_symbol_detail(symbol: str):
        detail = bot.get_symbol_detail(symbol)
        status_code = 200 if detail.get("success") else 502
        return jsonify(detail), status_code

    @bp.route("/api/kronos-bot/load-model", methods=["POST"])
    def post_load_model():
        try:
            req = request.get_json(silent=True) or {}
            model_mode = req.get("model_mode", bot.cfg.model_mode)
            local_only = bool(req.get("local_files_only", False))
            status = bot.load_required_models(model_mode=model_mode, local_files_only=local_only)
            return jsonify({
                "success": True,
                "model_status": status,
                "state": bot.get_state_snapshot(),
                "message": f"Pure Kronos model(s) loaded for mode='{model_mode}'.",
            })
        except Exception as err:
            return jsonify({"success": False, "error": f"Model load failed: {err}"}), 400

    @bp.route("/api/kronos-bot/cycle", methods=["POST"])
    def post_run_cycle():
        req = request.get_json(silent=True) or {}
        allow_auto = req.get("allow_auto_entry", None)
        res = bot.run_cycle_now(allow_auto_entry=allow_auto)
        code = 200 if res.get("success") else 409
        return jsonify(res), code

    @bp.route("/api/kronos-bot/control", methods=["POST"])
    def post_control():
        try:
            req = request.get_json(silent=True) or {}
            action = str(req.get("action", "")).lower().strip()
            if action == "auto_trade":
                state = bot.set_auto_trade(bool(req.get("enabled", False)))
                return jsonify({"success": True, "state": state})
            if action == "start_live_paper":
                res = bot.start_live_paper_bot()
                return jsonify(res), (200 if res.get("success") else 409)
            if action == "reset_paper":
                return jsonify(bot.reset_paper_account())
            if action == "flatten":
                return jsonify(bot.flatten_all_paper())
            if action == "knobs":
                state = bot.update_knobs(req.get("knobs") or req)
                return jsonify({"success": True, "state": state})
            return jsonify({"success": False, "error": f"Unknown control action: {action}"}), 400
        except Exception as err:
            return jsonify({"success": False, "error": str(err)}), 400

    @bp.route("/api/kronos-bot/paper-order", methods=["POST"])
    def post_paper_order():
        req = request.get_json(silent=True) or {}
        sym = str(req.get("symbol", "")).upper().strip()
        if not sym:
            return jsonify({"success": False, "error": "Missing required field: symbol"}), 400
        res = bot.execute_manual_paper_order(sym)
        return jsonify(res), (200 if res.get("success") else 400)

    @bp.route("/api/kronos-bot/replay", methods=["POST"])
    def post_replay():
        try:
            req = request.get_json(silent=True) or {}
            sym = str(req.get("symbol", "BTCUSDT")).upper().strip()
            start_date = str(req.get("start_date", "")).strip()
            if not start_date:
                return jsonify({"success": False, "error": "start_date (ISO UTC) is required for causal replay."}), 400
            res = bot.run_historical_replay(sym, start_date)
            return jsonify(res), (200 if res.get("success") else 400)
        except Exception as err:
            return jsonify({"success": False, "error": f"Replay failed: {err}"}), 500

    @bp.route("/api/kronos-bot/aws-ingest", methods=["POST"])
    def post_aws_ingest():
        """
        Fail-closed AWS Exclusive Live Signal Receiver (AGENTS.md Invariant #8).
        Rejects any call when KRONOS_INSTANCE_TAG != 'AWS', or when signature/TTL/provenance fails.
        """
        instance_tag = os.getenv("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if instance_tag != "AWS":
            return jsonify({
                "success": False,
                "error": f"AWS_EXCLUSIVE_LOCK: live packet ingest forbidden on instance_tag={instance_tag}",
            }), 403
        try:
            req = request.get_json(silent=True) or {}
            pkt = KronosSignalPacket(
                packet_id=str(req["packet_id"]),
                symbol=str(req["symbol"]).upper(),
                side=str(req["side"]).upper(),
                entry_price=d(req["entry_price"]),
                stop_loss=d(req["stop_loss"]),
                take_profit=d(req["take_profit"]),
                horizon_hours=int(req["horizon_hours"]),
                p_dir=d(req["p_dir"]),
                p_tp=d(req["p_tp"]),
                ev_net_pct=d(req["ev_net_pct"]),
                rr_ratio=d(req["rr_ratio"]),
                model_ids=tuple(req.get("model_ids") or ()),
                provenance=str(req.get("provenance", "")),
                generated_at_ms=int(req["generated_at_ms"]),
                ttl_sec=int(req["ttl_sec"]),
                signature=str(req.get("signature", "")),
            )
            ok, reason = pkt.verify()
            if not ok:
                return jsonify({"success": False, "error": f"PACKET_REJECTED: {reason}"}), 400
            return jsonify({
                "success": True,
                "accepted": True,
                "packet_id": pkt.packet_id,
                "symbol": pkt.symbol,
                "side": pkt.side,
                "message": "Signed Pure Kronos Signal Packet verified on AWS.",
            })
        except Exception as err:
            return jsonify({"success": False, "error": f"Malformed packet: {err}"}), 400

    @bp.route("/api/kronos-bot/challengers", methods=["GET"])
    def api_kronos_bot_challengers():
        """Read-only live paper telemetry for BOT-09 (15m) & BOT-10 (5m) challengers."""
        import json
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        specs = [
            ("BOT-09", "KRONOS-15M", "15m", os.path.join(root_dir, "data", "kronos_ai_bot_15m", "bot_state.json")),
            ("BOT-10", "KRONOS-5M", "5m", os.path.join(root_dir, "data", "kronos_ai_bot_5m", "bot_state.json")),
        ]
        items = []
        for bot_id, name, tf, path in specs:
            info = {
                "bot_id": bot_id,
                "name": name,
                "timeframe": tf,
                "online": False,
                "equity_usd": "200.00",
                "net_pnl_usd": "0.00",
                "open_positions": 0,
                "active_symbol": "BTCUSDT",
                "closed_trades": 0,
            }
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        st = json.load(f)
                    eq = float(st.get("equity_usd", "200.00"))
                    init_eq = float(st.get("initial_equity_usd", "200.00"))
                    active = st.get("active_positions") or []
                    closed = st.get("closed_trades") or []
                    info["online"] = True
                    info["equity_usd"] = f"{eq:.2f}"
                    info["net_pnl_usd"] = f"{(eq - init_eq):.2f}"
                    info["open_positions"] = len(active)
                    if active and isinstance(active[0], dict) and active[0].get("symbol"):
                        info["active_symbol"] = str(active[0]["symbol"])
                    info["closed_trades"] = len(closed)
                except Exception:
                    pass
            items.append(info)
        return jsonify({"success": True, "challengers": items})

    return bp
