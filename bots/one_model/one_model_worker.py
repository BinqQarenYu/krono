"""
bots/one_model/one_model_worker.py — Krono Worker Loop for "One Model For Life" (MTF FVG Chain).

Integrates `fvg_detector`, `mtf_chain_fsm`, and `risk_sizer` with:
- Krono SQLite WAL `unified_trade_ledger` (`UnifiedLedgerWriter`) with structured attribution tags.
- APHA policy gating (`AphaPolicyGate`) for regime vetoes and `weight_multiplier` sizing.
- Fail-closed AWS-only live execution guard (AGENTS.md Invariant #8).
"""

from __future__ import annotations

import datetime
from decimal import Decimal
import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional, Sequence
import uuid

import pandas as pd

from bots.kronos_signal_worker import AphaPolicyGate
from bots.one_model.fvg_detector import (
    Candle,
    FairValueGap,
    ZERO,
    detect_fvgs,
    detect_swings,
    df_to_candles,
    find_nearest_erl,
    to_decimal,
)
from bots.one_model.mtf_chain_fsm import (
    ActiveSetup,
    MTFChainFSM,
    SetupStatus,
    StateEvent,
)
from bots.one_model.risk_sizer import RiskSizer, StrategyConfig
from ledger.writer import UnifiedLedgerWriter
from src.quant.darwin.live_arena_daemon import DarwinFileSnapshotRouter
from src.quant.darwin.models import AssetStage, BotSpecies

logger = logging.getLogger("kronos.bots.one_model_worker")
DEFAULT_FALLBACK_ASSETS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

ATTRIBUTION_TAGS = frozenset(
    {
        "ENTRY_PATH_A_DAILY",
        "ENTRY_PATH_B_4H_CHAIN",
        "SL_ADJUSTED_DAILY_FVG",
        "CANCELLED_PREFILL_2R",
        "CANCELLED_SL_TOO_WIDE",
        "EXPIRED_HTF_INVALID",
    }
)


class OneModelWorker:
    """
    Standalone Krono strategy worker implementing the MTF FVG Chain ("One Model For Life") bot.
    Compatible with both PAPER and LIVE modes (fail-closed AWS-only for LIVE).
    """

    def __init__(
        self,
        ledger: UnifiedLedgerWriter,
        config: Optional[StrategyConfig] = None,
        policy_gate: Optional[AphaPolicyGate] = None,
        darwin_router: Optional[DarwinFileSnapshotRouter] = None,
        bot_id: str = "one_model_mtf_fvg",
        mode: str = "PAPER",
        account_equity: Decimal = Decimal("10000"),
        live_executor: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        jsonl_ledger_path: Optional[str] = None,
    ):
        self.mode = mode.upper()
        if self.mode not in ("PAPER", "LIVE"):
            raise ValueError(f"Unsupported mode '{mode}'. Must be PAPER or LIVE.")
        if self.mode == "LIVE":
            instance_tag = os.getenv("KRONOS_INSTANCE_TAG", "PC").upper()
            if instance_tag != "AWS":
                raise PermissionError(
                    f"Fail-closed: LIVE execution forbidden on KRONOS_INSTANCE_TAG={instance_tag} (requires AWS)."
                )

        self.ledger = ledger
        self.config = config or StrategyConfig(strict_video_mode=True)
        self.sizer = RiskSizer(self.config)
        self.policy_gate = policy_gate or AphaPolicyGate()
        self.darwin_router = darwin_router or DarwinFileSnapshotRouter("data/darwin_arena_state.json")
        self.bot_id = bot_id
        self.account_equity = to_decimal(account_equity)
        self.live_executor = live_executor
        self.jsonl_ledger_path = jsonl_ledger_path or os.path.join("data", "unified_trades_ledger.jsonl")

        self._fsms: Dict[str, MTFChainFSM] = {}
        self.event_log: List[StateEvent] = []

    def get_darwin_assets(self, fallback_symbols: Sequence[str] = DEFAULT_FALLBACK_ASSETS) -> List[str]:
        """Pull active EXECUTION_RING symbols from Darwin snapshot; fall back safely if offline."""
        snap = self.darwin_router._load() if self.darwin_router is not None else None
        if snap and isinstance(snap.get("slots"), list):
            ring = [
                str(r["symbol"]).upper()
                for r in snap["slots"]
                if r.get("symbol") and r.get("stage") == AssetStage.EXECUTION_RING.value
            ]
            if ring:
                return ring
        return [s.upper() for s in fallback_symbols]

    def _darwin_habitat_ok(self, symbol: str, proposed_side: Optional[str] = None) -> bool:
        """Check Darwin habitat gate (fails open when Darwin snapshot is offline/advisory)."""
        if self.darwin_router is None:
            return True
        decision = self.darwin_router.evaluate_habitat(symbol, BotSpecies.MACRO_STORM, proposed_side=proposed_side)
        return bool(decision.approved)

    def get_fsm(self, symbol: str) -> MTFChainFSM:
        """Return or initialize the per-symbol MTFChainFSM."""
        sym = symbol.upper()
        if sym not in self._fsms:
            self._fsms[sym] = MTFChainFSM(sym, self.config, self.sizer)
        return self._fsms[sym]

    def _apha_check(self, symbol: str, strategy_tag: str, regime: str) -> tuple[bool, Decimal, str]:
        allowed, weight_mult, _, reason = self.policy_gate.evaluate(
            bot_id=self.bot_id,
            strategy_tag=strategy_tag,
            regime=regime,
            symbol=symbol,
        )
        return (allowed, weight_mult, reason)

    def _record_events(
        self,
        fsm: MTFChainFSM,
        events: Sequence[StateEvent],
        regime: str = "TRENDING",
    ) -> List[StateEvent]:
        """Log state transitions, emit ledger rows for closed/cancelled setups, and dispatch live hooks."""
        for ev in events:
            self.event_log.append(ev)

            if ev.event_type in ("ENTRY_PATH_A_DAILY", "ENTRY_PATH_B_4H_CHAIN") and self.mode == "LIVE":
                if self.live_executor is not None and fsm.active_setup is not None:
                    self.live_executor(
                        {
                            "action": "PLACE_LIMIT",
                            "symbol": fsm.symbol,
                            "side": fsm.active_setup.bias.side,
                            "entry_price": str(fsm.active_setup.plan.entry_price),
                            "stop_loss": str(fsm.active_setup.plan.stop_loss),
                            "take_profit": str(fsm.active_setup.plan.take_profit),
                            "position_size": str(fsm.active_setup.plan.position_size),
                            "setup_id": fsm.active_setup.setup_id,
                            "tag": ev.event_type,
                        }
                    )

            elif ev.event_type in ("CLOSED_TP", "CLOSED_SL") and fsm.completed_setups:
                setup = fsm.completed_setups[-1]
                if setup.setup_id == ev.setup_id:
                    self._emit_closed_trade(setup, ev.event_type, regime)

            elif ev.event_type in (
                "CANCELLED_PREFILL_2R",
                "CANCELLED_SL_TOO_WIDE",
                "EXPIRED_HTF_INVALID",
                "CANCELLED_ENTRY_FVG_INVALID",
                "CANCELLED_PENDING_EXPIRY",
            ) and fsm.completed_setups:
                setup = fsm.completed_setups[-1]
                if setup.setup_id == ev.setup_id:
                    self._emit_cancelled_setup(setup, ev.event_type, regime)

        return list(events)

    def _emit_closed_trade(self, setup: ActiveSetup, exit_event: str, regime: str) -> str:
        """Write a closed trade outcome to `unified_trade_ledger` with full attribution tags."""
        assert setup.exit_price is not None
        fees, net_pnl, net_pnl_pct = self.sizer.compute_trade_pnl(
            entry_price=setup.plan.entry_price,
            exit_price=setup.exit_price,
            position_size=setup.plan.position_size,
            bias=setup.bias,
            account_equity=self.account_equity,
        )
        self.account_equity = (self.account_equity + net_pnl).quantize(Decimal("0.000001"))
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        trade_rec = {
            "trade_id": setup.setup_id or str(uuid.uuid4()),
            "timestamp_open": setup.filled_at or setup.created_at or now_iso,
            "timestamp_close": setup.closed_at or now_iso,
            "bot_id": self.bot_id,
            "mode": self.mode,
            "strategy_tag": setup.entry_path,
            "symbol": setup.symbol,
            "side": setup.bias.side,
            "entry_price": str(setup.plan.entry_price),
            "exit_price": str(setup.exit_price),
            "position_size": str(setup.plan.position_size),
            "fees_paid": str(fees),
            "slippage_bps": str(self.config.slippage_bps),
            "net_pnl": str(net_pnl),
            "net_pnl_pct": str(net_pnl_pct),
            "exit_reason": exit_event,
            "market_regime_snapshot": {
                "regime": regime,
                "htf_fvg_id": setup.htf_fvg.fvg_id,
                "entry_fvg_id": setup.entry_fvg.fvg_id,
                "attribution_tags": list(setup.tags),
                "strict_video_mode": self.config.strict_video_mode,
                "erl_price": str(setup.erl_price) if setup.erl_price is not None else None,
            },
        }
        trade_id = self.ledger.enqueue_trade(trade_rec)
        self._mirror_to_paper_table_jsonl(setup, trade_rec, fees, net_pnl, net_pnl_pct)
        return trade_id

    def _mirror_to_paper_table_jsonl(
        self,
        setup: ActiveSetup,
        trade_rec: Dict[str, Any],
        fees: Decimal,
        net_pnl: Decimal,
        net_pnl_pct: Decimal,
    ) -> None:
        """Mirror closed trade to `data/unified_trades_ledger.jsonl` for the main app Paper Trade Table."""
        if not self.jsonl_ledger_path:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.jsonl_ledger_path)), exist_ok=True)
            notional = (setup.plan.entry_price * setup.plan.position_size).quantize(Decimal("0.0001"))
            outcome = "WIN" if net_pnl > ZERO else ("LOSS" if net_pnl < ZERO else "EVEN")
            record = {
                "trade_id": trade_rec["trade_id"],
                "bot_id": "ONE_MODEL",
                "bot_label": "BOT-11 ONE-MODEL",
                "execution_mode": self.mode,
                "provenance": "LIVE" if self.mode == "LIVE" else "REALISTIC_PAPER",
                "symbol": setup.symbol,
                "side": "BUY" if setup.bias.side == "LONG" else "SELL",
                "direction": setup.bias.side,
                "entry_price": str(setup.plan.entry_price),
                "exit_price": str(setup.exit_price),
                "quantity": str(setup.plan.position_size),
                "notional_usd": str(notional),
                "fee_usd": str(fees),
                "slippage_usd": "0",
                "gross_pnl_usd": str((net_pnl + fees).quantize(Decimal("0.000001"))),
                "realized_pnl_usd": str(net_pnl),
                "return_pct": str((net_pnl_pct * Decimal("100")).quantize(Decimal("0.0001"))),
                "outcome": outcome,
                "exit_reason": trade_rec["exit_reason"],
                "entry_time": trade_rec["timestamp_open"],
                "close_time": trade_rec["timestamp_close"],
                "timestamp_ms": int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000),
                "strategy_archetype": setup.entry_path,
                "meta": {"attribution_tags": list(setup.tags)},
            }
            with open(self.jsonl_ledger_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as exc:
            logger.debug("JSONL paper table mirror skipped: %s", exc)

    def _emit_cancelled_setup(self, setup: ActiveSetup, cancel_code: str, regime: str) -> str:
        """Emit a BREAKEVEN/0-PnL telemetry record for cancelled setups so APHA tracks cancellations."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        rec = {
            "trade_id": setup.setup_id or str(uuid.uuid4()),
            "timestamp_open": setup.created_at or now_iso,
            "timestamp_close": setup.closed_at or now_iso,
            "bot_id": self.bot_id,
            "mode": self.mode,
            "strategy_tag": cancel_code,
            "symbol": setup.symbol,
            "side": setup.bias.side,
            "entry_price": str(setup.plan.entry_price),
            "exit_price": str(setup.plan.entry_price),
            "position_size": "0",
            "fees_paid": "0",
            "slippage_bps": "0",
            "net_pnl": "0",
            "net_pnl_pct": "0",
            "exit_reason": cancel_code,
            "market_regime_snapshot": {
                "regime": regime,
                "entry_path": setup.entry_path,
                "attribution_tags": list(setup.tags),
                "cancel_reason": setup.cancel_reason or cancel_code,
                "strict_video_mode": self.config.strict_video_mode,
            },
        }
        return self.ledger.enqueue_trade(rec)

    def step_htf(
        self,
        symbol: str,
        candle: Candle,
        candidate_htf_fvg: Optional[FairValueGap] = None,
        erl_price: Optional[Decimal] = None,
        regime: str = "TRENDING",
    ) -> List[StateEvent]:
        """Advance the symbol FSM on a new HTF bar."""
        fsm = self.get_fsm(symbol)
        events = fsm.on_htf_bar(candle, candidate_htf_fvg=candidate_htf_fvg, erl_price=erl_price)
        return self._record_events(fsm, events, regime=regime)

    def step_mtf(
        self,
        symbol: str,
        candle: Candle,
        new_mtf_fvg: Optional[FairValueGap] = None,
        regime: str = "TRENDING",
    ) -> List[StateEvent]:
        """Advance the symbol FSM on a new MTF bar (APHA & Darwin gated for Path A)."""
        fsm = self.get_fsm(symbol)
        allowed, weight_mult, reason = self._apha_check(symbol, "ENTRY_PATH_A_DAILY", regime)
        if not fsm.has_active_setup:
            if not allowed:
                logger.info("APHA vetoed Path A on %s: %s", symbol, reason)
                return []
            if new_mtf_fvg is not None and not self._darwin_habitat_ok(symbol, new_mtf_fvg.bias.side):
                logger.info("Darwin habitat vetoed Path A on %s", symbol)
                return []
        events = fsm.on_mtf_bar(
            candle,
            new_mtf_fvg=new_mtf_fvg,
            account_equity=self.account_equity,
            weight_multiplier=weight_mult if allowed else Decimal("1.0"),
        )
        return self._record_events(fsm, events, regime=regime)

    def step_ltf(
        self,
        symbol: str,
        candle: Candle,
        new_ltf_fvg: Optional[FairValueGap] = None,
        regime: str = "TRENDING",
    ) -> List[StateEvent]:
        """Advance the symbol FSM on a new LTF bar (APHA & Darwin gated for Path B)."""
        fsm = self.get_fsm(symbol)
        if not fsm.has_active_setup:
            allowed, weight_mult, reason = self._apha_check(symbol, "ENTRY_PATH_B_4H_CHAIN", regime)
            if not allowed:
                logger.info("APHA vetoed Path B on %s: %s", symbol, reason)
                return []
            if new_ltf_fvg is not None and not self._darwin_habitat_ok(symbol, new_ltf_fvg.bias.side):
                logger.info("Darwin habitat vetoed Path B on %s", symbol)
                return []
        else:
            weight_mult = Decimal("1.0")
        events = fsm.on_ltf_bar(
            candle,
            new_ltf_fvg=new_ltf_fvg,
            account_equity=self.account_equity,
            weight_multiplier=weight_mult,
        )
        return self._record_events(fsm, events, regime=regime)

    def replay_frames(
        self,
        symbol: str,
        htf_df: pd.DataFrame,
        mtf_df: pd.DataFrame,
        ltf_df: pd.DataFrame,
        regime: str = "TRENDING",
    ) -> List[StateEvent]:
        """
        Zero-lookahead chronological batch runner across HTF/MTF/LTF DataFrames.
        Interleaves bars strictly by `(timestamp, priority)` so future HTF/MTF bars
        never leak ahead of LTF execution.
        """
        htf_fvgs = detect_fvgs(htf_df, self.config.htf)
        htf_swings = detect_swings(htf_df, left=1, right=1)
        mtf_fvgs = {f.formed_index: f for f in detect_fvgs(mtf_df, self.config.mtf)}
        ltf_fvgs = {f.formed_index: f for f in detect_fvgs(ltf_df, self.config.ltf)}

        timeline: List[tuple[str, int, str, Candle]] = []
        for c in df_to_candles(htf_df):
            timeline.append((c.timestamp, 0, "HTF", c))
        for c in df_to_candles(mtf_df):
            timeline.append((c.timestamp, 1, "MTF", c))
        for c in df_to_candles(ltf_df):
            timeline.append((c.timestamp, 2, "LTF", c))
        timeline.sort(key=lambda item: (item[0], item[1]))

        all_events: List[StateEvent] = []
        for _, _, tf_kind, c in timeline:
            if tf_kind == "HTF":
                cand_fvg = next((f for f in reversed(htf_fvgs) if f.formed_index < c.index), None)
                past_swings = [s for s in htf_swings if s.index < c.index]
                erl = find_nearest_erl(past_swings, cand_fvg.bias, c.close) if cand_fvg else None
                all_events.extend(self.step_htf(symbol, c, cand_fvg, erl, regime=regime))
            elif tf_kind == "MTF":
                all_events.extend(self.step_mtf(symbol, c, mtf_fvgs.get(c.index), regime=regime))
            else:
                all_events.extend(self.step_ltf(symbol, c, ltf_fvgs.get(c.index), regime=regime))
        return all_events
