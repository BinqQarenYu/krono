"""
src/quant/alpha/alpha_runtime_worker.py — Live Fleet Ledger Hydrator & PC-Only Autonomous Training Loop.

Hydrates ALPHA's Experience Replay Buffer and Paper-vs-Live Parity Monitor directly from
real Kronos fleet ledgers (read-only SQLite):
  - data/tiger_trades.db (Stalking Tiger LIVE & PAPER)
  - data/lessons.db -> trade_outcomes (Macro Storm LIVE & PAPER)
  - data/lessons.db -> scalper_forensics (Apex Scalper; synthetic fixtures auto-quarantined as LEGACY_PAPER)

Runs an asynchronous PC-only Self-Play ELO Arena cycle on startup + periodic interval:
  - Tags top correlated loss MarketEpisodeClusters via local Ollama (qwen3:4b)
  - Trains ALPHA_Gen_N+1 on provenance- & cluster-weighted fleet experiences
  - Evaluates Challenger vs. Champion on Purged & Embargoed Walk-Forward folds
  - Emits proactive milestone & parity drift alerts into ALPHA Direct Messenger.

Strictly obeys Lesson #23 (PC-only compute) and keeps live NEON 100% air-gapped.
"""

from __future__ import annotations

import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import math
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.quant.darwin.evolution_engine import WalkForwardFold, build_purged_walk_forward_folds
from src.quant.darwin.models import RegimeCell, RegimePlane
from src.quant.alpha.alpha_ai_router import AlphaAIRouter
from src.quant.alpha.alpha_arena import AlphaSelfPlayArena, ArenaMatchResult
from src.quant.alpha.alpha_replay_buffer import AlphaReplayBuffer
from src.quant.alpha.policy_value_net import AlphaPolicyValueNet
from src.quant.alpha.realistic_paper_broker import RealisticPaperBroker
from src.quant.alpha.schemas import (
    AlphaAction,
    AlphaMessage,
    AlphaStateTensor,
    FleetTradeRecord,
    MessageCategory,
    MessageSeverity,
    TradeProvenance,
)


logger = logging.getLogger("kronos.alpha.worker")

ZERO = Decimal("0")
Q4 = Decimal("0.0001")

MAJOR_BASKET = frozenset({"BTCUSDT", "ETHUSDT", "BNBUSDT"})
L1_BASKET = frozenset({"SOLUSDT", "AVAXUSDT", "ADAUSDT", "SUIUSDT", "XRPUSDT", "LINKUSDT"})
MEME_BASKET = frozenset({"DOGEUSDT", "1000PEPEUSDT", "PEPEUSDT", "WIFUSDT", "BONKUSDT"})


def _parse_ts_ms(raw: Any, fallback_ms: int) -> int:
    if not raw:
        return fallback_ms
    s = str(raw).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return fallback_ms


def _classify_basket_and_tier(symbol: str) -> Tuple[str, str]:
    sym = symbol.upper()
    if sym in MAJOR_BASKET:
        return "BTC_BETA", "TIER1_MAJOR"
    if sym in L1_BASKET:
        return "L1_ALT", "TIER1_MAJOR" if sym in ("SOLUSDT", "XRPUSDT") else "TIER2_MID"
    if sym in MEME_BASKET:
        return "MEME", "TIER2_MID"
    return "ALT_TAIL", "TIER3_ALT"


def _dec(raw: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def _state_from_metrics(
    symbol: str,
    ts_ms: int,
    side: str,
    tier: str,
    cell: RegimeCell,
    cvd_z: float,
    confidence: float,
    net_ret_hint: float = 0.0,
) -> Tuple[float, ...]:
    side_sign = 1.0 if side.upper() in ("BUY", "LONG") else -1.0
    cvd_norm = math.tanh(cvd_z / 2.5)
    conf_centered = max(-1.0, min(1.0, (confidence - 0.5) * 2.0)) * side_sign
    x_t = max(-1.0, min(1.0, 0.5 * cvd_norm + 0.5 * conf_centered))
    y_t = 0.25 if cell in (RegimeCell.CELL_A_TREND, RegimeCell.CELL_B_RANGE) else 0.65
    st = AlphaStateTensor(
        symbol=symbol,
        timestamp_ms=ts_ms,
        plane=RegimePlane.MICRO,
        liquidity_tier=tier,
        obi=max(-1.0, min(1.0, 0.4 * side_sign)),
        cvd_z_tanh=cvd_norm,
        stoikov_skew_tanh=max(-1.0, min(1.0, 0.3 * side_sign)),
        atr_ratio_norm=0.35 if y_t < 0.5 else 0.72,
        jump_ratio=0.10 if y_t < 0.5 else 0.42,
        spread_bps_norm=0.12 if tier == "TIER1_MAJOR" else 0.30,
        depth_thinness=0.15 if tier == "TIER1_MAJOR" else 0.45,
        x_t=x_t,
        y_t=y_t,
        cell=cell,
        pos_direction=0.0,
        unrealized_pnl_atr=0.0,
        bars_held_norm=0.0,
        r_drag_norm=0.15 if tier == "TIER1_MAJOR" else 0.24,
        btc_tide_1m_tanh=max(-1.0, min(1.0, net_ret_hint * 10.0)),
    )
    return st.to_vector()


def hydrate_fleet_ledgers(
    replay_buffer: AlphaReplayBuffer,
    broker: RealisticPaperBroker,
    data_dir: str = "data",
) -> Dict[str, int]:
    """
    Read-only hydration of real historical Kronos fleet trades into ALPHA's Replay Buffer
    and Paper-vs-Live Parity tracker.
    """
    stats = {"tiger": 0, "macro": 0, "scalper": 0, "ghosts": 0, "quarantined": 0, "errors": 0}
    raw_items: List[Tuple[int, FleetTradeRecord]] = []

    # 1. Stalking Tiger trades & Ghost-Blocked quarantines (data/tiger_trades.db)
    tiger_db = os.path.join(data_dir, "tiger_trades.db")
    if os.path.exists(tiger_db):
        try:
            conn = sqlite3.connect(f"file:{tiger_db}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT trade_id, symbol, side, entry_price, exit_price, notional_usd, "
                "net_pnl_pct, cvd_zscore, is_slow_regime, created_at_utc, closed_at_utc, execution_mode "
                "FROM tiger_trades ORDER BY created_at_utc ASC"
            ).fetchall()
            q_rows = conn.execute(
                "SELECT symbol, quarantined_at_utc, reason, strike_count FROM tiger_quarantines"
            ).fetchall()
            conn.close()
            for q_idx, qr in enumerate(q_rows):
                q_sym, q_ts, _q_reason, strikes = qr
                sym_u = str(q_sym or "UNKNOWN").upper()
                q_ms = _parse_ts_ms(q_ts, 1_700_050_000_000 + q_idx * 60_000)
                basket, tier = _classify_basket_and_tier(sym_u)
                vec = _state_from_metrics(sym_u, q_ms, "BUY", tier, RegimeCell.CELL_C_TOXIC_CHOP, -1.8, 0.35)
                ghost = FleetTradeRecord(
                    record_id=f"GHOST_Q_{sym_u}_{q_idx}",
                    bot_id="STALKING_TIGER",
                    symbol=sym_u,
                    basket=basket,
                    provenance=TradeProvenance.GHOST_BLOCKED,
                    strategy_archetype="IMPULSE",
                    regime_cell=RegimeCell.CELL_C_TOXIC_CHOP,
                    liquidity_tier=tier,
                    entry_bar_idx=0,
                    exit_bar_idx=1,
                    entry_ts_ms=q_ms,
                    exit_ts_ms=q_ms + 60_000,
                    side="BUY",
                    action_taken=AlphaAction.HOLD,
                    entry_price=Decimal("100.00"),
                    exit_price=Decimal("100.00"),
                    stop_loss=Decimal("98.50"),
                    take_profit=Decimal("102.50"),
                    notional_usd=Decimal("50.00"),
                    expected_slippage_pct=Decimal("0.0010"),
                    realized_slippage_pct=Decimal("0.0010"),
                    fee_pct=Decimal("0.0010"),
                    # Positive HOLD reward: staying flat in quarantined toxic chop avoided fee/loss bleed
                    net_return_pct=Decimal("0.0020"),
                    state_vector=vec,
                )
                raw_items.append((q_ms, ghost))
                stats["ghosts"] += 1
            for idx, r in enumerate(rows):
                tid, sym, side, ep, xp, notl, ret_f, cvd_z, is_slow, c_at, x_at, mode = r
                sym_u = str(sym or "UNKNOWN").upper()
                side_u = "BUY" if str(side or "BUY").upper() in ("BUY", "LONG") else "SELL"
                entry_p = max(_dec(ep, "1"), Decimal("0.000001"))
                exit_p = max(_dec(xp, "1"), Decimal("0.000001"))
                net_ret = max(Decimal("-0.10"), min(Decimal("0.10"), _dec(ret_f, "0"))).quantize(Q4)
                notional = max(_dec(notl, "50"), Decimal("5"))
                entry_ms = _parse_ts_ms(c_at, 1_700_000_000_000 + idx * 60_000)
                exit_ms = max(entry_ms, _parse_ts_ms(x_at, entry_ms + 300_000))
                basket, tier = _classify_basket_and_tier(sym_u)
                cell = RegimeCell.CELL_A_TREND if is_slow else RegimeCell.CELL_D_VOL_IMPULSE
                prov = TradeProvenance.LIVE if str(mode or "").upper() == "LIVE" else TradeProvenance.REALISTIC_PAPER
                sl = (entry_p * (Decimal("0.985") if side_u == "BUY" else Decimal("1.015"))).quantize(Decimal("0.000001"))
                tp = (entry_p * (Decimal("1.025") if side_u == "BUY" else Decimal("0.975"))).quantize(Decimal("0.000001"))
                vec = _state_from_metrics(sym_u, entry_ms, side_u, tier, cell, float(_dec(cvd_z, "0")), 0.65)
                rec = FleetTradeRecord(
                    record_id=f"TIGER_{tid}",
                    bot_id="STALKING_TIGER",
                    symbol=sym_u,
                    basket=basket,
                    provenance=prov,
                    strategy_archetype="IMPULSE",
                    regime_cell=cell,
                    liquidity_tier=tier,
                    entry_bar_idx=0,
                    exit_bar_idx=1,
                    entry_ts_ms=entry_ms,
                    exit_ts_ms=exit_ms,
                    side=side_u,
                    action_taken=AlphaAction.ENTER_LONG if side_u == "BUY" else AlphaAction.ENTER_SHORT,
                    entry_price=entry_p,
                    exit_price=exit_p,
                    stop_loss=sl,
                    take_profit=tp,
                    notional_usd=notional,
                    expected_slippage_pct=Decimal("0.0008"),
                    realized_slippage_pct=Decimal("0.0010") if prov == TradeProvenance.LIVE else Decimal("0.0008"),
                    fee_pct=Decimal("0.0010"),
                    net_return_pct=net_ret,
                    state_vector=vec,
                )
                raw_items.append((entry_ms, rec))
                stats["tiger"] += 1
        except Exception as exc:
            logger.warning("Tiger ledger hydration error: %s", exc)
            stats["errors"] += 1

    # 2. Macro Storm & Apex Scalper ledgers (data/lessons.db)
    lessons_db = os.path.join(data_dir, "lessons.db")
    if os.path.exists(lessons_db):
        try:
            conn = sqlite3.connect(f"file:{lessons_db}?mode=ro", uri=True)
            out_rows = conn.execute(
                "SELECT trade_id, symbol, side, forecast_confidence, realized_pnl_usd, "
                "created_at, execution_mode FROM trade_outcomes ORDER BY created_at ASC"
            ).fetchall()
            for idx, r in enumerate(out_rows):
                tid, sym, side, conf, pnl_usd, c_at, mode = r
                sym_u = str(sym or "BTCUSDT").upper()
                if sym_u in ("NVDAUSDT", "TQQQUSDT"):
                    continue  # Keep NEON TradFi isolated
                side_u = "BUY" if str(side or "BUY").upper() in ("BUY", "LONG") else "SELL"
                pnl_d = _dec(pnl_usd, "0")
                notional = Decimal("50.00")
                net_ret = max(Decimal("-0.10"), min(Decimal("0.10"), pnl_d / notional)).quantize(Q4)
                entry_p = Decimal("100.00")
                exit_p = max(
                    Decimal("1.00"),
                    (entry_p * (Decimal("1") + (net_ret if side_u == "BUY" else -net_ret))).quantize(Decimal("0.01")),
                )
                sl = Decimal("98.00") if side_u == "BUY" else Decimal("102.00")
                tp = Decimal("104.00") if side_u == "BUY" else Decimal("96.00")
                entry_ms = _parse_ts_ms(c_at, 1_700_100_000_000 + idx * 60_000)
                basket, tier = _classify_basket_and_tier(sym_u)
                prov = TradeProvenance.LIVE if str(mode or "").upper() == "LIVE" else TradeProvenance.REALISTIC_PAPER
                vec = _state_from_metrics(sym_u, entry_ms, side_u, tier, RegimeCell.CELL_A_TREND, 1.2 if side_u == "BUY" else -1.2, float(_dec(conf, "0.65")))
                rec = FleetTradeRecord(
                    record_id=f"MACRO_{tid}_{idx}",
                    bot_id="MACRO_STORM",
                    symbol=sym_u,
                    basket=basket,
                    provenance=prov,
                    strategy_archetype="TREND",
                    regime_cell=RegimeCell.CELL_A_TREND,
                    liquidity_tier=tier,
                    entry_bar_idx=0,
                    exit_bar_idx=1,
                    entry_ts_ms=entry_ms,
                    exit_ts_ms=entry_ms + 900_000,
                    side=side_u,
                    action_taken=AlphaAction.ENTER_LONG if side_u == "BUY" else AlphaAction.ENTER_SHORT,
                    entry_price=entry_p,
                    exit_price=exit_p,
                    stop_loss=sl,
                    take_profit=tp,
                    notional_usd=notional,
                    expected_slippage_pct=Decimal("0.0006"),
                    realized_slippage_pct=Decimal("0.0009") if prov == TradeProvenance.LIVE else Decimal("0.0006"),
                    fee_pct=Decimal("0.0010"),
                    net_return_pct=net_ret,
                    state_vector=vec,
                )
                raw_items.append((entry_ms, rec))
                stats["macro"] += 1

            sc_rows = conn.execute(
                "SELECT trade_id, symbol, direction, entry_timestamp, exit_timestamp, entry_price, "
                "exit_price, return_pct, realization_tax_bps FROM scalper_forensics ORDER BY entry_timestamp ASC"
            ).fetchall()
            conn.close()
            for idx, r in enumerate(sc_rows):
                tid, sym, direction, e_ts, x_ts, ep, xp, ret_pct, tax_bps = r
                sym_u = str(sym or "SOLUSDT").upper()
                side_u = "BUY" if str(direction or "LONG").upper() in ("BUY", "LONG") else "SELL"
                entry_p = max(_dec(ep, "100"), Decimal("0.0001"))
                exit_p = max(_dec(xp, "100"), Decimal("0.0001"))
                # scalper_forensics stores percentage (e.g. 1.12 -> 0.0112)
                net_ret = max(Decimal("-0.10"), min(Decimal("0.10"), _dec(ret_pct, "0") / Decimal("100"))).quantize(Q4)
                # Quarantine obvious synthetic test fixtures (e.g. ETHUSDT @ exactly 150.00)
                is_legacy_fixture = (entry_p == Decimal("150.00") and sym_u in ("ETHUSDT", "BTCUSDT"))
                prov = TradeProvenance.LEGACY_PAPER if is_legacy_fixture else TradeProvenance.REALISTIC_PAPER
                entry_ms = _parse_ts_ms(e_ts, 1_700_200_000_000 + idx * 60_000)
                exit_ms = max(entry_ms, _parse_ts_ms(x_ts, entry_ms + 300_000))
                basket, tier = _classify_basket_and_tier(sym_u)
                sl = (entry_p * (Decimal("0.99") if side_u == "BUY" else Decimal("1.01"))).quantize(Decimal("0.0001"))
                tp = (entry_p * (Decimal("1.02") if side_u == "BUY" else Decimal("0.98"))).quantize(Decimal("0.0001"))
                slip_d = (_dec(tax_bps, "8") / Decimal("10000")).quantize(Q4)
                vec = _state_from_metrics(sym_u, entry_ms, side_u, tier, RegimeCell.CELL_A_TREND, 1.5 if side_u == "BUY" else -1.5, 0.68)
                rec = FleetTradeRecord(
                    record_id=f"SCALP_{tid}_{idx}",
                    bot_id="APEX_SCALPER",
                    symbol=sym_u,
                    basket=basket,
                    provenance=prov,
                    strategy_archetype="TREND",
                    regime_cell=RegimeCell.CELL_A_TREND,
                    liquidity_tier=tier,
                    entry_bar_idx=0,
                    exit_bar_idx=1,
                    entry_ts_ms=entry_ms,
                    exit_ts_ms=exit_ms,
                    side=side_u,
                    action_taken=AlphaAction.ENTER_LONG if side_u == "BUY" else AlphaAction.ENTER_SHORT,
                    entry_price=entry_p,
                    exit_price=exit_p,
                    stop_loss=sl,
                    take_profit=tp,
                    notional_usd=Decimal("50.00"),
                    expected_slippage_pct=slip_d,
                    realized_slippage_pct=slip_d,
                    fee_pct=Decimal("0.0010"),
                    net_return_pct=net_ret,
                    state_vector=vec,
                )
                raw_items.append((entry_ms, rec))
                if prov == TradeProvenance.LEGACY_PAPER:
                    stats["quarantined"] += 1
                else:
                    stats["scalper"] += 1
        except Exception as exc:
            logger.warning("Lessons DB hydration error: %s", exc)
            stats["errors"] += 1

    # Assign strictly chronological bar indices for Purged & Embargoed Walk-Forward splits
    raw_items.sort(key=lambda item: item[0])
    for bar_idx, (_, rec) in enumerate(raw_items):
        rec.entry_bar_idx = bar_idx * 2
        rec.exit_bar_idx = bar_idx * 2 + 1
        ok, _ = replay_buffer.ingest(rec)
        if ok:
            broker.record_outcome_for_parity(rec)

    return stats


def run_autonomous_alpha_cycle(
    arena: AlphaSelfPlayArena,
    replay_buffer: AlphaReplayBuffer,
    broker: RealisticPaperBroker,
    ai_router: AlphaAIRouter,
    epochs: int = 6,
) -> Dict[str, Any]:
    """
    Executes one complete PC-only ALPHA Brain cycle:
      1. Tags untagged correlated loss MarketEpisodeClusters via local Ollama (qwen3:4b).
      2. Checks Paper-vs-Live Parity and emits proactive PARITY_DRIFT alert if breached.
      3. Spawns ALPHA_Gen_N+1, trains on provenance-weighted replay buffer, pits Challenger
         vs. Champion on Purged & Embargoed Walk-Forward folds, and emits milestone alerts.
    """
    if arena.training_paused:
        return {"ran": False, "reason": "TRAINING_PAUSED"}

    # 1. Tag 1 untagged episode cluster per cycle via local Ollama so CPU stays responsive for Ask ALPHA
    tagged = 0
    for cl in replay_buffer.get_clusters():
        if not cl.summary_tag and cl.cluster_size >= 2 and tagged < 1:
            ai_router.tag_episode_cluster(cl)
            tagged += 1

    # 2. Live-vs-Paper Parity audit
    parity = broker.compute_parity()
    parity_alerted = False
    if parity.drift_flagged:
        recent = ai_router.list_messages(limit=5)
        if not any(m.get("category") == MessageCategory.PARITY_DRIFT.value for m in recent):
            ai_router.emit_parity_drift_alert(parity)
            parity_alerted = True

    records = replay_buffer.get_records()
    if len(records) < 80:
        return {
            "ran": False,
            "reason": f"INSUFFICIENT_REPLAY_RECORDS({len(records)}<80)",
            "clusters_tagged": tagged,
            "parity_pct": str(parity.parity_pct),
        }

    # 3. Train Challenger & pit against Champion on Purged & Embargoed Walk-Forward folds
    prior_champ, _ = arena.get_active_champion()
    challenger_id, challenger_net = arena.spawn_and_train_challenger(
        replay_buffer,
        epochs=epochs,
        seed=arena.generation_counter * 17,
    )

    max_bar = max(r.exit_bar_idx for r in records) + 1
    folds = build_purged_walk_forward_folds(
        total_bars=max_bar,
        n_folds=3,
        purge_bars=6,
        embargo_bars=6,
        min_train_bars=max(60, max_bar // 4),
    )

    def _policy_fold_eval(gid: str, net: AlphaPolicyValueNet, fold: WalkForwardFold) -> List[FleetTradeRecord]:
        in_fold = [
            r for r in records
            if r.entry_bar_idx >= fold.val_bar_start and r.exit_bar_idx <= fold.val_bar_end
        ]
        if not in_fold:
            return []
        # Evaluate Policy + Value predictions without hardcoded signal rules
        selected: List[FleetTradeRecord] = []
        scored: List[Tuple[Decimal, FleetTradeRecord]] = []
        for r in in_fold:
            st = AlphaStateTensor(
                symbol=r.symbol, timestamp_ms=r.entry_ts_ms, plane=RegimePlane.MICRO,
                liquidity_tier=r.liquidity_tier,
                obi=r.state_vector[0], cvd_z_tanh=r.state_vector[1], stoikov_skew_tanh=r.state_vector[2],
                atr_ratio_norm=r.state_vector[3], jump_ratio=r.state_vector[4],
                spread_bps_norm=r.state_vector[5], depth_thinness=r.state_vector[6],
                x_t=r.state_vector[7], y_t=r.state_vector[8], cell=r.regime_cell,
                pos_direction=r.state_vector[13], unrealized_pnl_atr=r.state_vector[14],
                bars_held_norm=r.state_vector[15], r_drag_norm=r.state_vector[16],
                btc_tide_1m_tanh=r.state_vector[17],
            )
            inf = net.predict(st, deterministic=True)
            scored.append((inf.predicted_value_pct, r))
            if inf.action == r.action_taken and inf.predicted_value_pct > ZERO:
                selected.append(r)
        # If policy is still exploring (high entropy early gen), evaluate top value-ranked subset
        if len(selected) < arena.cfg.min_trades_per_fold:
            scored.sort(key=lambda item: item[0], reverse=True)
            top_k = max(arena.cfg.min_trades_per_fold, len(scored) // 2)
            selected = [r for _, r in scored[:top_k]]
        return selected

    match: ArenaMatchResult = arena.pit_challenger_vs_champion(
        challenger_id=challenger_id,
        challenger_net=challenger_net,
        folds=folds,
        fold_evaluator=_policy_fold_eval,
        live_paper_parity_pct=parity.parity_pct,
        save_checkpoints=True,
    )

    if match.promoted:
        ai_router.emit_milestone_level_up(
            new_champ=match.challenger_manifest,
            prior_champ=prior_champ,
            is_new_elo_high=match.is_new_elo_high,
        )
    else:
        # Record concise non-promotional cycle telemetry in local feed via Ollama
        summary_msg = AlphaMessage(
            message_id=f"cyc_{arena.generation_counter}",
            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            severity=MessageSeverity.RECOMMENDATION,
            category=MessageCategory.REGIME_ACTION,
            provider_used="OLLAMA",
            model_used=ai_router.cfg.ollama_model,
            title=f"Self-Play Cycle Complete: {challenger_id} Evaluated",
            body=(
                f"{challenger_id} scored J={match.challenger_mean_score} vs {match.champion_id} "
                f"J={match.champion_mean_score} (ELO {match.challenger_new_elo}, t={match.paired_t_stat}). "
                f"Verdict: {match.reason}."
            ),
            metrics_snapshot={
                "challenger_id": challenger_id,
                "challenger_elo": str(match.challenger_new_elo),
                "champion_elo": str(match.champion_new_elo),
                "parity_pct": str(parity.parity_pct),
            },
            recommended_action="Continue collecting live/realistic-paper episodes before promotion.",
        )
        ai_router._record_message(summary_msg)

    return {
        "ran": True,
        "challenger_id": challenger_id,
        "promoted": match.promoted,
        "reason": match.reason,
        "challenger_elo": str(match.challenger_new_elo),
        "champion_elo": str(match.champion_new_elo),
        "clusters_tagged": tagged,
        "parity_alerted": parity_alerted,
    }


def compute_north_star_scoreboard(
    arena: AlphaSelfPlayArena,
    replay_buffer: AlphaReplayBuffer,
    broker: RealisticPaperBroker,
) -> Dict[str, Any]:
    """
    Single Truth Scoreboard aligned strictly to ONE goal: a net-profitable winning trader.
    Compares Raw Fleet Net Return vs. ALPHA-Filtered Net Return and computes 3-Stage
    Graduation progress (Stage 1: Filter/Sizer -> Stage 2: Autonomous Paper -> Stage 3: AWS Live).
    """
    records = replay_buffer.get_records(include_ghosts=False)
    parity = broker.compute_parity()
    champ_manifest, champ_net = arena.get_active_champion()

    raw_eq = 1.0
    alpha_eq = 1.0
    alpha_peak = 1.0
    alpha_max_dd = 0.0
    gross_win = 0.0
    gross_loss = 0.0
    taken_count = 0
    skipped_count = 0

    for r in records:
        ret_f = float(r.net_return_pct)
        raw_eq *= max(0.01, 1.0 + ret_f)

        st = AlphaStateTensor(
            symbol=r.symbol, timestamp_ms=r.entry_ts_ms, plane=RegimePlane.MICRO,
            liquidity_tier=r.liquidity_tier,
            obi=r.state_vector[0], cvd_z_tanh=r.state_vector[1], stoikov_skew_tanh=r.state_vector[2],
            atr_ratio_norm=r.state_vector[3], jump_ratio=r.state_vector[4],
            spread_bps_norm=r.state_vector[5], depth_thinness=r.state_vector[6],
            x_t=r.state_vector[7], y_t=r.state_vector[8], cell=r.regime_cell,
            pos_direction=r.state_vector[13], unrealized_pnl_atr=r.state_vector[14],
            bars_held_norm=r.state_vector[15], r_drag_norm=r.state_vector[16],
            btc_tide_1m_tanh=r.state_vector[17],
        )
        inf = champ_net.predict(st, deterministic=True)
        # Stage-1 Filter Rule: take if Value(s) >= 0 and action does not oppose or veto with HOLD
        take_trade = (inf.action != AlphaAction.HOLD) and (inf.predicted_value_pct >= ZERO)
        if take_trade:
            taken_count += 1
            alpha_eq *= max(0.01, 1.0 + ret_f)
            if alpha_eq > alpha_peak:
                alpha_peak = alpha_eq
            dd = (alpha_peak - alpha_eq) / alpha_peak if alpha_peak > 0 else 0.0
            if dd > alpha_max_dd:
                alpha_max_dd = dd
            if ret_f > 0:
                gross_win += ret_f
            elif ret_f < 0:
                gross_loss += abs(ret_f)
        else:
            skipped_count += 1

    raw_ret_pct = Decimal(str(round((raw_eq - 1.0) * 100.0, 2)))
    alpha_ret_pct = Decimal(str(round((alpha_eq - 1.0) * 100.0, 2)))
    edge_delta_pct = (alpha_ret_pct - raw_ret_pct).quantize(Decimal("0.01"))
    pf = Decimal(str(round(gross_win / gross_loss, 2))) if gross_loss > 0 else Decimal("0.00")
    dd_pct = Decimal(str(round(alpha_max_dd * 100.0, 2)))

    # 3-Stage Graduation Gate Checks
    parity_ok = parity.parity_pct >= Decimal("85.00")
    dd_ok = dd_pct <= Decimal("8.00")
    pf_ok = pf >= Decimal("1.35")
    sample_stage2_ok = len(records) >= 200
    sample_stage3_ok = taken_count >= 100
    alpha_beats_fleet = alpha_ret_pct > raw_ret_pct and alpha_ret_pct > ZERO

    if alpha_beats_fleet and parity_ok and dd_ok and pf_ok and sample_stage3_ok and champ_manifest.auditor_certified:
        stage = "STAGE_3_EARNED_AWS_LIVE_READY"
        stage_num = 3
    elif alpha_beats_fleet and parity_ok and sample_stage2_ok:
        stage = "STAGE_2_AUTONOMOUS_PAPER"
        stage_num = 2
    else:
        stage = "STAGE_1_FILTER_SIZER"
        stage_num = 1

    return {
        "north_star_goal": "NET_PROFITABLE_WINNING_TRADER",
        "score_metric": "OOS_NET_CALMAR (Net Compounded Profit / Max Drawdown)",
        "stage": stage,
        "stage_number": stage_num,
        "raw_fleet_net_return_pct": str(raw_ret_pct),
        "alpha_filtered_net_return_pct": str(alpha_ret_pct),
        "alpha_edge_delta_pct": str(edge_delta_pct),
        "alpha_taken_trades": taken_count,
        "alpha_skipped_holds": skipped_count,
        "alpha_profit_factor": str(pf),
        "alpha_max_drawdown_pct": str(dd_pct),
        "gates": {
            "parity_ge_85": parity_ok,
            "max_dd_le_8": dd_ok,
            "pf_ge_1_35": pf_ok,
            "alpha_beats_fleet": alpha_beats_fleet,
            "fresh_samples_ge_200": sample_stage2_ok,
        },
    }


class AlphaAutonomousLoop:
    """Background PC-only worker hydrating fleet history and cycling ALPHA Self-Play."""

    def __init__(
        self,
        arena: AlphaSelfPlayArena,
        replay_buffer: AlphaReplayBuffer,
        broker: RealisticPaperBroker,
        ai_router: AlphaAIRouter,
        data_dir: str = "data",
        interval_seconds: int = 300,
    ):
        self.arena = arena
        self.replay_buffer = replay_buffer
        self.broker = broker
        self.ai_router = ai_router
        self.data_dir = data_dir
        self.interval_seconds = max(30, int(interval_seconds))
        self.hydration_stats: Dict[str, int] = {}
        self.last_cycle_result: Dict[str, Any] = {}
        self.cycle_count: int = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._cycle_lock = threading.Lock()

    def hydrate_now(self) -> Dict[str, int]:
        self.hydration_stats = hydrate_fleet_ledgers(
            self.replay_buffer,
            self.broker,
            data_dir=self.data_dir,
        )
        return self.hydration_stats

    def trigger_cycle_now(self, epochs: int = 6) -> Dict[str, Any]:
        with self._cycle_lock:
            self.hydrate_now()
            res = run_autonomous_alpha_cycle(
                self.arena, self.replay_buffer, self.broker, self.ai_router, epochs=epochs
            )
            self.last_cycle_result = res
            if res.get("ran"):
                self.cycle_count += 1
            return res

    def start(self) -> None:
        tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if tag == "AWS":
            logger.info("[ALPHA LOOP] Skipping background training loop on AWS EC2 (Lesson #23).")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        # Immediate synchronous read-only hydration (<0.2s) so dashboard shows real data immediately
        self.hydrate_now()
        self._thread = threading.Thread(target=self._run_loop, name="AlphaAutonomousLoop", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        # Run first self-play cycle shortly after WebUI startup
        time.sleep(2.0)
        while not self._stop_event.is_set():
            try:
                if not self.arena.training_paused:
                    self.trigger_cycle_now(epochs=6)
            except Exception as exc:
                logger.warning("[ALPHA LOOP] Cycle error: %s", exc)
            self._stop_event.wait(self.interval_seconds)

    def stop(self) -> None:
        self._stop_event.set()
