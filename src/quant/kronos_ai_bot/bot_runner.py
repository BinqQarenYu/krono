"""
src/quant/kronos_ai_bot/bot_runner.py — Independent Pure Kronos-AI Bot Runtime & Paper Broker.

Strictly enforces:
- AGENTS.md Invariant #1: Zero Float Financial Math (Decimal for all equity, size, fees, PnL).
- AGENTS.md Invariant #8: Local PC runs Brain + Paper Sim + Dashboard only; NEVER places live orders.
- Fail-Closed Neural Purity: never opens trades without a fresh, qualified NEURAL evaluation.
- Isolated persistence in data/kronos_ai_bot/ (zero overlap with Tiger, Apex, HVN, or Macro files).
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src.quant.config import ALL_SUPPORTED_SYMBOLS, DEFAULT_RISK_CONFIG
from src.quant.kronos_ai_bot.distribution_engine import (
    KronosModelRegistry,
    PureKronosEngine,
    evaluate_paths_to_signal,
)
from src.quant.kronos_ai_bot.market_data import BOT_DATA_DIR, IsolatedBinanceFuturesFeed
from src.quant.kronos_ai_bot.models import (
    KronosAssetEvaluation,
    KronosBotConfig,
    KronosSignalPacket,
    ONE,
    Q4,
    Q6,
    ZERO,
    d,
    q_dec,
)
from src.quant.macro_specialists import NewsCatalystSpecialist

logger = logging.getLogger("kronos.ai_bot.runner")


@dataclass
class ActivePaperPosition:
    position_id: str
    packet_id: str
    symbol: str
    direction: str          # "LONG" | "SHORT"
    side: str               # "BUY" | "SELL"
    entry_price: str
    stop_loss: str
    take_profit: str
    quantity: str
    notional_usd: str
    margin_used_usd: str
    leverage: int
    horizon_hours: int
    opened_at_ms: int
    expires_at_ms: int
    p_dir: str
    p_tp_predicted: str
    ev_net_predicted_pct: str
    model_ids: List[str]
    funding_rate_8h: str
    breakeven_armed: bool = False
    last_mark_price: str = "0"
    unrealized_pnl_usd: str = "0"
    last_alignment_note: str = "OPENED"


@dataclass
class ClosedPaperTrade:
    position_id: str
    packet_id: str
    symbol: str
    direction: str
    entry_price: str
    exit_price: str
    stop_loss: str
    take_profit: str
    quantity: str
    notional_usd: str
    opened_at_ms: int
    closed_at_ms: int
    exit_reason: str        # "TP" | "SL" | "BREAKEVEN_SL" | "MODEL_FLIP" | "HORIZON_TIMEOUT" | "MANUAL_FLATTEN"
    p_dir: str
    p_tp_predicted: str
    ev_net_predicted_pct: str
    gross_pnl_usd: str
    fees_and_funding_usd: str
    net_pnl_usd: str
    net_return_pct: str
    equity_after_usd: str


class PureKronosBotRunner:
    """
    Single-purpose Pure Kronos-AI trading bot runtime backing the Neural Forecaster Dashboard.
    """

    def __init__(
        self,
        config: Optional[KronosBotConfig] = None,
        registry: Optional[KronosModelRegistry] = None,
        feed: Optional[IsolatedBinanceFuturesFeed] = None,
        data_dir: Optional[str] = None,
        experience_recorder: Optional[Any] = None,
        bot_source: str = "PURE_KRONOS_AI",
    ):
        self.cfg = config or KronosBotConfig()
        self.bot_source = str(bot_source or "PURE_KRONOS_AI")
        self.data_dir = data_dir or BOT_DATA_DIR
        self.experience_recorder = experience_recorder
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_file = os.path.join(self.data_dir, "bot_state.json")
        self.audit_file = os.path.join(self.data_dir, "audit_log.jsonl")

        self.registry = registry or KronosModelRegistry(device="cpu")
        self.engine = PureKronosEngine(registry=self.registry, config=self.cfg)
        self.feed = feed or IsolatedBinanceFuturesFeed(data_dir=self.data_dir)
        self.news_specialist = NewsCatalystSpecialist(blackout_window_minutes=self.cfg.news_blackout_minutes)

        self._lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._cycle_running = False
        self._stop_event = threading.Event()
        self._daemon_thread: Optional[threading.Thread] = None
        self._warmup_thread: Optional[threading.Thread] = None
        self._warmup_in_progress: bool = False

        # Runtime state
        self.auto_trade: bool = False
        self.instance_tag: str = os.getenv("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        self.initial_equity: Decimal = DEFAULT_RISK_CONFIG.default_paper_equity
        self.equity_usd: Decimal = self.initial_equity
        self.peak_equity_usd: Decimal = self.initial_equity
        self.day_start_equity_usd: Decimal = self.initial_equity
        self.day_utc: str = time.strftime("%Y-%m-%d", time.gmtime())
        self.daily_halted: bool = False

        self.active_positions: Dict[str, ActivePaperPosition] = {}
        self.closed_trades: List[ClosedPaperTrade] = []
        self.audit_events: List[Dict[str, Any]] = []

        # Cached latest evaluations & closed candles per symbol
        self.latest_evaluations: Dict[str, KronosAssetEvaluation] = {}
        self.latest_ranked_symbols: List[str] = list(self.cfg.watchlist)
        self.latest_candles: Dict[str, pd.DataFrame] = {}
        self.latest_packet: Optional[KronosSignalPacket] = None
        self.last_cycle_at_ms: int = 0
        self.last_cycle_error: str = ""
        self.last_cycle_ms: int = 0

        self._load_state()

    # ------------------------------------------------------------------
    # Persistence & Audit Trail
    # ------------------------------------------------------------------
    def _record_event(self, event_type: str, message: str, meta: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "ts_ms": int(time.time() * 1000),
            "ts_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            "type": event_type,
            "message": message,
            "meta": meta or {},
        }
        with self._lock:
            self.audit_events.insert(0, entry)
            self.audit_events = self.audit_events[:150]
        try:
            with open(self.audit_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception as err:
            logger.debug("Audit log write skipped: %s", err)

    def _save_state(self) -> None:
        with self._lock:
            payload = {
                "auto_trade": self.auto_trade,
                "initial_equity": str(self.initial_equity),
                "equity_usd": str(self.equity_usd),
                "peak_equity_usd": str(self.peak_equity_usd),
                "day_start_equity_usd": str(self.day_start_equity_usd),
                "day_utc": self.day_utc,
                "daily_halted": self.daily_halted,
                "active_positions": {k: asdict(v) for k, v in self.active_positions.items()},
                "closed_trades": [asdict(t) for t in self.closed_trades[-200:]],
                "audit_events": self.audit_events[:100],
                "config": {
                    "model_mode": self.cfg.model_mode,
                    "horizon_bars": self.cfg.horizon_bars,
                    "stage_a_samples": self.cfg.stage_a_samples,
                    "stage_b_samples": self.cfg.stage_b_samples,
                    "temperature": self.cfg.temperature,
                    "top_p": self.cfg.top_p,
                    "min_consensus": str(self.cfg.min_consensus),
                    "min_net_ev_pct": str(self.cfg.min_net_ev_pct),
                    "min_rr_ratio": str(self.cfg.min_rr_ratio),
                },
            }
        tmp = self.state_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, self.state_file)
        except Exception as err:
            logger.warning("Failed to persist Pure Kronos bot state: %s", err)

    def _load_state(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.auto_trade = bool(data.get("auto_trade", False))
            self.initial_equity = d(data.get("initial_equity", str(DEFAULT_RISK_CONFIG.default_paper_equity)))
            self.equity_usd = d(data.get("equity_usd", str(self.initial_equity)))
            self.peak_equity_usd = d(data.get("peak_equity_usd", str(self.equity_usd)))
            self.day_start_equity_usd = d(data.get("day_start_equity_usd", str(self.equity_usd)))
            self.day_utc = str(data.get("day_utc", self.day_utc))
            self.daily_halted = bool(data.get("daily_halted", False))
            self.active_positions = {
                k: ActivePaperPosition(**v) for k, v in (data.get("active_positions") or {}).items()
            }
            self.closed_trades = [ClosedPaperTrade(**t) for t in (data.get("closed_trades") or [])]
            self.audit_events = list(data.get("audit_events") or [])
        except Exception as err:
            logger.warning("Could not load Pure Kronos bot state (starting clean): %s", err)

    # ------------------------------------------------------------------
    # Model & Config Controls
    # ------------------------------------------------------------------
    def load_required_models(self, model_mode: Optional[str] = None, local_files_only: bool = False) -> Dict[str, Any]:
        mode = model_mode or self.cfg.model_mode
        if mode not in ("mini", "small", "two_stage"):
            raise ValueError(f"Unsupported model_mode: {mode}")
        if mode != self.cfg.model_mode:
            self.cfg = KronosBotConfig(**{**self.cfg.__dict__, "model_mode": mode})
            self.engine.cfg = self.cfg

        keys = ["kronos-mini"] if mode == "mini" else (["kronos-small"] if mode == "small" else ["kronos-mini", "kronos-small"])
        for k in keys:
            self.registry.load_model(k, local_files_only=local_files_only)
        self._record_event("MODEL_LOADED", f"Loaded pure Kronos checkpoint(s): {', '.join(keys)} (mode={mode})")
        self._save_state()
        return self.registry.status()

    def update_knobs(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cfg_dict = dict(self.cfg.__dict__)
        if "model_mode" in updates and updates["model_mode"] in ("mini", "small", "two_stage"):
            cfg_dict["model_mode"] = str(updates["model_mode"])
        if "horizon_bars" in updates:
            cfg_dict["horizon_bars"] = max(4, min(48, int(updates["horizon_bars"])))
        if "stage_a_samples" in updates:
            cfg_dict["stage_a_samples"] = max(8, min(64, int(updates["stage_a_samples"])))
        if "stage_b_samples" in updates:
            cfg_dict["stage_b_samples"] = max(8, min(64, int(updates["stage_b_samples"])))
        if "temperature" in updates:
            cfg_dict["temperature"] = max(0.3, min(1.5, float(updates["temperature"])))
        if "top_p" in updates:
            cfg_dict["top_p"] = max(0.5, min(1.0, float(updates["top_p"])))
        if "min_consensus" in updates:
            cfg_dict["min_consensus"] = max(Decimal("0.55"), min(Decimal("0.90"), d(updates["min_consensus"])))
        if "min_net_ev_pct" in updates:
            cfg_dict["min_net_ev_pct"] = max(Decimal("0.0010"), min(Decimal("0.0500"), d(updates["min_net_ev_pct"])))
        if "min_rr_ratio" in updates:
            cfg_dict["min_rr_ratio"] = max(Decimal("1.10"), min(Decimal("4.00"), d(updates["min_rr_ratio"])))

        with self._lock:
            self.cfg = KronosBotConfig(**cfg_dict)
            self.engine.cfg = self.cfg
        self._record_event("CONFIG_UPDATED", f"Updated Kronos knobs (mode={self.cfg.model_mode}, H={self.cfg.horizon_bars}, T={self.cfg.temperature})")
        self._save_state()
        return self.get_state_snapshot()

    def set_auto_trade(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self.auto_trade = bool(enabled)
        if self.auto_trade:
            self.start_daemon()
            self._record_event("AUTOTRADE_ON", "Hourly Pure Kronos auto-trade loop ENABLED (PC Paper mode).")
        else:
            self._record_event("AUTOTRADE_OFF", "Hourly Pure Kronos auto-trade loop PAUSED.")
        self._save_state()
        return self.get_state_snapshot()

    def start_daemon(self) -> None:
        if self._daemon_thread and self._daemon_thread.is_alive():
            return
        self._stop_event.clear()
        self._daemon_thread = threading.Thread(target=self._hourly_loop, name="PureKronosHourlyLoop", daemon=True)
        self._daemon_thread.start()

    def stop_daemon(self) -> None:
        self._stop_event.set()

    def start_background_warmup(self, run_initial_scan: bool = True) -> None:
        """Load cached Pure Kronos checkpoints on boot in background so the dashboard starts ready."""
        if self._warmup_thread and self._warmup_thread.is_alive():
            return
        self._warmup_in_progress = True

        def _worker():
            try:
                self.load_required_models(model_mode=self.cfg.model_mode, local_files_only=False)
                self.start_daemon()
                if run_initial_scan and not self.latest_evaluations:
                    self.run_cycle_now(allow_auto_entry=self.auto_trade)
            except Exception as err:
                logger.warning("Background Pure Kronos warmup notice: %s", err)
            finally:
                self._warmup_in_progress = False

        self._warmup_thread = threading.Thread(target=_worker, name="PureKronosWarmup", daemon=True)
        self._warmup_thread.start()

    def start_live_paper_bot(self) -> Dict[str, Any]:
        """One-click launch: ensure models loaded, enable hourly auto-trade + 15s live mark monitor, run cycle now."""
        if not self.registry.status()["any_loaded"]:
            self.load_required_models(model_mode=self.cfg.model_mode, local_files_only=False)
        self.set_auto_trade(True)
        return self.run_cycle_now(allow_auto_entry=True)

    def reset_paper_account(self) -> Dict[str, Any]:
        """Reset PC paper ledger cleanly to $200.00 baseline (active positions flattened first)."""
        if self.active_positions:
            self.flatten_all_paper()
        with self._lock:
            self.equity_usd = self.initial_equity
            self.peak_equity_usd = self.initial_equity
            self.day_start_equity_usd = self.initial_equity
            self.daily_halted = False
            self.closed_trades = []
            self.audit_events = []
        self._record_event("PAPER_RESET", f"Reset Pure Kronos paper ledger cleanly to ${self.initial_equity} USD.")
        self._save_state()
        return {"success": True, "state": self.get_state_snapshot()}

    def _poll_live_marks_for_active_positions(self) -> None:
        """Realistic 15s live Binance Mark-Price monitor for open paper positions (SL/TP/BE/Horizon)."""
        if not self.active_positions:
            return
        try:
            marks = self.feed.fetch_mark_prices(list(self.active_positions.keys()))
        except Exception as err:
            logger.debug("Live mark poll notice: %s", err)
            return

        now_ms = int(time.time() * 1000)
        changed = False
        for sym in list(self.active_positions.keys()):
            pos = self.active_positions.get(sym)
            mark = marks.get(sym)
            if pos is None or mark is None or mark <= ZERO:
                continue

            entry = d(pos.entry_price)
            sl = d(pos.stop_loss)
            tp = d(pos.take_profit)
            notional = d(pos.notional_usd)
            upnl_pct = (mark - entry) / entry if pos.direction == "LONG" else (entry - mark) / entry
            new_upnl = str((notional * upnl_pct).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            if pos.last_mark_price != str(mark) or pos.unrealized_pnl_usd != new_upnl:
                pos.last_mark_price = str(mark)
                pos.unrealized_pnl_usd = new_upnl
                changed = True

            # Exchange-native MARK_PRICE SL & Limit TP triggers
            hit_sl = (mark <= sl) if pos.direction == "LONG" else (mark >= sl)
            hit_tp = (mark >= tp) if pos.direction == "LONG" else (mark <= tp)
            if hit_sl:
                self._close_paper_position(sym, sl, "BREAKEVEN_SL" if pos.breakeven_armed else "SL")
                continue
            if hit_tp:
                self._close_paper_position(sym, tp, "TP")
                continue

            # +1.35R Breakeven trail
            r_dist = abs(entry - sl)
            if not pos.breakeven_armed and r_dist > ZERO:
                be_trig = (
                    entry + r_dist * self.cfg.breakeven_trigger_r
                    if pos.direction == "LONG"
                    else entry - r_dist * self.cfg.breakeven_trigger_r
                )
                if (pos.direction == "LONG" and mark >= be_trig) or (pos.direction == "SHORT" and mark <= be_trig):
                    be_sl = (
                        entry * (ONE + self.cfg.maker_fee_rate * Decimal("3"))
                        if pos.direction == "LONG"
                        else entry * (ONE - self.cfg.maker_fee_rate * Decimal("3"))
                    )
                    pos.stop_loss = str(be_sl.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
                    pos.breakeven_armed = True
                    pos.last_alignment_note = "BREAKEVEN_ARMED"
                    self._record_event("BREAKEVEN_TRAIL", f"Live mark armed breakeven SL on {sym} @ {pos.stop_loss}")
                    changed = True

            # Horizon time-stop
            if now_ms >= pos.expires_at_ms:
                self._close_paper_position(sym, mark, "HORIZON_TIMEOUT")
                continue

        if changed:
            self._save_state()

    def _interval_seconds(self) -> int:
        iv = str(getattr(self.cfg, "timeframe", "1h") or "1h").strip().lower()
        return {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400}.get(iv, 3600)

    def _hourly_loop(self) -> None:
        last_bar_bucket = -1
        last_mark_poll = 0.0
        interval_sec = self._interval_seconds()
        while not self._stop_event.is_set():
            try:
                now_ts = time.time()
                # Live 15s Mark-to-Market monitoring whenever a paper position is open
                if self.active_positions and (now_ts - last_mark_poll) >= 15.0:
                    last_mark_poll = now_ts
                    self._poll_live_marks_for_active_positions()

                bar_bucket = int(now_ts) // interval_sec
                sec_into_bar = int(now_ts) % interval_sec
                # Run shortly after UTC candle close (12s+) when auto_trade is active
                if self.auto_trade and bar_bucket != last_bar_bucket and sec_into_bar >= 12:
                    last_bar_bucket = bar_bucket
                    self.run_cycle_now(allow_auto_entry=True)
            except Exception as err:
                logger.warning("Pure Kronos loop (%s) notice: %s", self.bot_source, err)
            self._stop_event.wait(3.0)

    # ------------------------------------------------------------------
    # Risk, Sizing & Paper Execution (Strict Decimal)
    # ------------------------------------------------------------------
    def _roll_daily_drawdown_window(self) -> None:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if today != self.day_utc:
            self.day_utc = today
            self.day_start_equity_usd = self.equity_usd
            self.daily_halted = False
        if self.day_start_equity_usd > ZERO:
            dd = (self.day_start_equity_usd - self.equity_usd) / self.day_start_equity_usd
            if dd >= self.cfg.daily_drawdown_limit:
                self.daily_halted = True

    def _open_paper_position(self, ev: KronosAssetEvaluation, source: str = "AUTO") -> Tuple[bool, str, Optional[ActivePaperPosition]]:
        with self._lock:
            self._roll_daily_drawdown_window()
            if self.daily_halted:
                return False, "DAILY_DRAWDOWN_HALTED", None
            if len(self.active_positions) >= self.cfg.max_concurrent_slots:
                return False, f"MAX_SLOTS_FULL ({len(self.active_positions)}/{self.cfg.max_concurrent_slots})", None
            if ev.symbol in self.active_positions:
                return False, f"ALREADY_IN_POSITION:{ev.symbol}", None
            if not ev.qualified or ev.provenance != "NEURAL" or ev.direction not in ("LONG", "SHORT"):
                return False, f"SIGNAL_NOT_QUALIFIED:{ev.veto_reason}", None
            if ev.is_stale():
                return False, "SIGNAL_STALE_PAST_TTL", None

            sym_cfg = ALL_SUPPORTED_SYMBOLS.get(ev.symbol)
            qty_prec = sym_cfg.quantity_precision if sym_cfg else 4
            qty_step = Decimal("10") ** -qty_prec
            min_qty = sym_cfg.min_quantity if sym_cfg else qty_step

            risk_dist = abs(ev.entry_price - ev.stop_loss) / ev.entry_price
            if risk_dist <= ZERO:
                return False, "ZERO_STOP_DISTANCE", None

            risk_budget = self.equity_usd * self.cfg.risk_per_trade_ratio
            notional_by_risk = risk_budget / risk_dist
            max_by_lev = self.equity_usd * Decimal(self.cfg.max_leverage)
            notional = min(notional_by_risk, max_by_lev)
            if self.equity_usd <= DEFAULT_RISK_CONFIG.small_account_threshold_usd:
                notional = min(notional, DEFAULT_RISK_CONFIG.max_micro_notional_usd)

            quantity = (notional / ev.entry_price).quantize(qty_step, rounding=ROUND_DOWN)
            if quantity < min_qty:
                quantity = min_qty
            notional = (quantity * ev.entry_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            margin_used = (notional / Decimal(self.cfg.max_leverage)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            pkt = KronosSignalPacket.from_evaluation(ev, horizon_hours=self.cfg.horizon_bars)
            self.latest_packet = pkt
            now_ms = int(time.time() * 1000)

            pos = ActivePaperPosition(
                position_id=f"POS-{uuid.uuid4().hex[:8].upper()}",
                packet_id=pkt.packet_id,
                symbol=ev.symbol,
                direction=ev.direction,
                side=pkt.side,
                entry_price=str(ev.entry_price),
                stop_loss=str(ev.stop_loss),
                take_profit=str(ev.take_profit),
                quantity=str(quantity),
                notional_usd=str(notional),
                margin_used_usd=str(margin_used),
                leverage=self.cfg.max_leverage,
                horizon_hours=self.cfg.horizon_bars,
                opened_at_ms=now_ms,
                expires_at_ms=now_ms + self.cfg.horizon_bars * self._interval_seconds() * 1000,
                p_dir=str(ev.p_dir),
                p_tp_predicted=str(ev.first_passage.p_tp if ev.first_passage else ZERO),
                ev_net_predicted_pct=str(ev.first_passage.ev_net_pct if ev.first_passage else ZERO),
                model_ids=list(ev.model_ids),
                funding_rate_8h=str(ev.funding_rate_8h),
                last_mark_price=str(ev.entry_price),
            )
            self.active_positions[ev.symbol] = pos
            if self.experience_recorder is not None:
                try:
                    self.experience_recorder.capture_entry_state(
                        trade_id=pos.position_id,
                        symbol=pos.symbol,
                        side=pos.side,
                        entry_price=ev.entry_price,
                        stop_loss=ev.stop_loss,
                        take_profit=ev.take_profit,
                        bot_source=self.bot_source,
                        extra_features={
                            "p_dir": str(ev.p_dir),
                            "p_tp_predicted": pos.p_tp_predicted,
                            "ev_net_predicted_pct": pos.ev_net_predicted_pct,
                            "rr_ratio": str(ev.rr_ratio),
                            "dispersion_ratio": str(ev.dispersion_ratio),
                            "model_ids": list(ev.model_ids),
                        },
                    )
                except Exception as rec_err:
                    logger.debug("Alpha experience entry capture skipped: %s", rec_err)
            self._record_event(
                "PAPER_ENTRY",
                f"[{source}] Opened {pos.direction} {pos.symbol} @ {pos.entry_price} | SL {pos.stop_loss} | TP {pos.take_profit} | Notional ${pos.notional_usd}",
                {"packet_id": pkt.packet_id, "p_dir": pos.p_dir, "ev_net_pct": pos.ev_net_predicted_pct},
            )
            self._save_state()
            return True, f"Opened {pos.direction} {pos.symbol} ({pos.position_id})", pos

    def _close_paper_position(self, symbol: str, exit_price: Decimal, exit_reason: str) -> Optional[ClosedPaperTrade]:
        with self._lock:
            pos = self.active_positions.pop(symbol, None)
            if pos is None:
                return None
            now_ms = int(time.time() * 1000)
            entry = d(pos.entry_price)
            qty = d(pos.quantity)
            notional = d(pos.notional_usd)
            hours_held = max(Decimal("0.1"), Decimal(str(max(1, (now_ms - pos.opened_at_ms) / 3600000.0))))

            gross_pct = (exit_price - entry) / entry if pos.direction == "LONG" else (entry - exit_price) / entry
            gross_pnl = (notional * gross_pct).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            fund_rate = d(pos.funding_rate_8h)
            signed_fund = fund_rate * (hours_held / Decimal("8")) if pos.direction == "LONG" else (-fund_rate * (hours_held / Decimal("8")))
            fund_cost = max(ZERO, signed_fund)
            if exit_reason == "TP":
                cost_pct = (self.cfg.maker_fee_rate * Decimal("2")) + self.cfg.est_slippage_rate + fund_cost
            else:
                cost_pct = self.cfg.maker_fee_rate + self.cfg.taker_fee_rate + (self.cfg.est_slippage_rate * Decimal("2")) + fund_cost

            cost_usd = (notional * cost_pct).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            net_pnl = (gross_pnl - cost_usd).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            net_ret_pct = q_dec(gross_pct - cost_pct, Q6)

            self.equity_usd = max(Decimal("1.00"), (self.equity_usd + net_pnl).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            if self.equity_usd > self.peak_equity_usd:
                self.peak_equity_usd = self.equity_usd
            self._roll_daily_drawdown_window()

            closed = ClosedPaperTrade(
                position_id=pos.position_id,
                packet_id=pos.packet_id,
                symbol=pos.symbol,
                direction=pos.direction,
                entry_price=pos.entry_price,
                exit_price=str(exit_price),
                stop_loss=pos.stop_loss,
                take_profit=pos.take_profit,
                quantity=pos.quantity,
                notional_usd=pos.notional_usd,
                opened_at_ms=pos.opened_at_ms,
                closed_at_ms=now_ms,
                exit_reason=exit_reason,
                p_dir=pos.p_dir,
                p_tp_predicted=pos.p_tp_predicted,
                ev_net_predicted_pct=pos.ev_net_predicted_pct,
                gross_pnl_usd=str(gross_pnl),
                fees_and_funding_usd=str(cost_usd),
                net_pnl_usd=str(net_pnl),
                net_return_pct=str(net_ret_pct),
                equity_after_usd=str(self.equity_usd),
            )
            self.closed_trades.append(closed)
            self._emit_to_unified_ledger(closed)
            if self.experience_recorder is not None:
                try:
                    self.experience_recorder.seal_closed_trade(
                        trade_id=pos.position_id,
                        exit_price=exit_price,
                        exit_reason=exit_reason,
                        net_pnl_usd=net_pnl,
                        net_return_pct=net_ret_pct,
                        fees_usd=cost_usd,
                    )
                except Exception as rec_err:
                    logger.debug("Alpha experience exit seal skipped: %s", rec_err)
            self._record_event(
                "PAPER_EXIT",
                f"Closed {pos.direction} {pos.symbol} [{exit_reason}] @ {exit_price} | Net PnL ${net_pnl:+} | Equity ${self.equity_usd}",
                {"position_id": pos.position_id, "exit_reason": exit_reason, "net_pnl_usd": str(net_pnl)},
            )
            self._save_state()
            return closed

    def _emit_to_unified_ledger(self, closed: ClosedPaperTrade) -> None:
        """Non-blocking bridge emitting closed paper trades to unified_trade_ledger.db for APHA."""
        try:
            from datetime import datetime, timezone
            from ledger.writer import UnifiedLedgerWriter

            if not hasattr(self, "_unified_ledger_writer") or self._unified_ledger_writer is None:
                self._unified_ledger_writer = UnifiedLedgerWriter(start_async_worker=True)

            ts_open = datetime.fromtimestamp(closed.opened_at_ms / 1000.0, tz=timezone.utc).isoformat()
            ts_close = datetime.fromtimestamp(closed.closed_at_ms / 1000.0, tz=timezone.utc).isoformat()
            tf_tag = str(getattr(self.config, "timeframe", "1h")).upper()
            self._unified_ledger_writer.enqueue_trade({
                "trade_id": closed.position_id,
                "timestamp_open": ts_open,
                "timestamp_close": ts_close,
                "bot_id": self.bot_source,
                "mode": "PAPER",
                "strategy_tag": f"KRONOS_PURE_{tf_tag}",
                "symbol": closed.symbol,
                "side": "LONG" if str(closed.direction).upper() in ("LONG", "BUY") else "SHORT",
                "entry_price": Decimal(str(closed.entry_price)),
                "exit_price": Decimal(str(closed.exit_price)),
                "position_size": Decimal(str(closed.quantity)),
                "fees_paid": Decimal(str(closed.fees_and_funding_usd)),
                "slippage_bps": Decimal("2.0"),
                "net_pnl": Decimal(str(closed.net_pnl_usd)),
                "net_pnl_pct": Decimal(str(closed.net_return_pct)),
                "exit_reason": closed.exit_reason,
                "market_regime_snapshot": {
                    "timeframe": tf_tag,
                    "exit_reason": closed.exit_reason,
                    "p_dir": closed.p_dir,
                    "p_tp_predicted": closed.p_tp_predicted,
                    "ev_net_predicted_pct": closed.ev_net_predicted_pct,
                    "regime": "UNKNOWN",
                },
            })
        except Exception as exc:
            logger.debug("Unified ledger bridge emit skipped: %s", exc)

    def _manage_active_positions(self, candles_by_sym: Dict[str, pd.DataFrame]) -> None:
        now_ms = int(time.time() * 1000)
        for sym in list(self.active_positions.keys()):
            pos = self.active_positions.get(sym)
            df = candles_by_sym.get(sym)
            if pos is None or df is None or len(df) == 0:
                continue

            last_row = df.iloc[-1]
            mark = d(str(last_row["close"]))
            hi = d(str(last_row["high"]))
            lo = d(str(last_row["low"]))
            entry = d(pos.entry_price)
            sl = d(pos.stop_loss)
            tp = d(pos.take_profit)
            notional = d(pos.notional_usd)

            # Update mark & unrealized PnL
            upnl_pct = (mark - entry) / entry if pos.direction == "LONG" else (entry - mark) / entry
            pos.last_mark_price = str(mark)
            pos.unrealized_pnl_usd = str((notional * upnl_pct).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

            # 1. SL / TP check (conservative SL-first)
            hit_sl = (lo <= sl) if pos.direction == "LONG" else (hi >= sl)
            hit_tp = (hi >= tp) if pos.direction == "LONG" else (lo <= tp)
            if hit_sl:
                self._close_paper_position(sym, sl, "BREAKEVEN_SL" if pos.breakeven_armed else "SL")
                continue
            if hit_tp:
                self._close_paper_position(sym, tp, "TP")
                continue

            # 2. Breakeven trail at +1.0R
            r_dist = abs(entry - sl)
            if not pos.breakeven_armed and r_dist > ZERO:
                be_trig = entry + r_dist * self.cfg.breakeven_trigger_r if pos.direction == "LONG" else entry - r_dist * self.cfg.breakeven_trigger_r
                if (pos.direction == "LONG" and hi >= be_trig) or (pos.direction == "SHORT" and lo <= be_trig):
                    be_sl = entry * (ONE + self.cfg.maker_fee_rate * Decimal("3")) if pos.direction == "LONG" else entry * (ONE - self.cfg.maker_fee_rate * Decimal("3"))
                    pos.stop_loss = str(be_sl.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
                    pos.breakeven_armed = True
                    pos.last_alignment_note = "BREAKEVEN_ARMED"
                    self._record_event("BREAKEVEN_TRAIL", f"Armed breakeven SL on {sym} @ {pos.stop_loss}")

            # 3. Horizon Time-Stop
            if now_ms >= pos.expires_at_ms:
                self._close_paper_position(sym, mark, "HORIZON_TIMEOUT")
                continue

            # 4. Pure-Kronos Model-Flip Re-Inference Exit
            should_flip, opp_p, note = self.engine.check_model_flip(sym, pos.direction, df)
            pos.last_alignment_note = note
            if should_flip:
                self._close_paper_position(sym, mark, "MODEL_FLIP")

    # ------------------------------------------------------------------
    # Main Scan Cycle, Manual Ticket & Historical Replay
    # ------------------------------------------------------------------
    def run_cycle_now(self, allow_auto_entry: Optional[bool] = None) -> Dict[str, Any]:
        """Single-flight scan cycle across the watchlist (fetches closed bars, runs real Kronos)."""
        if not self._cycle_lock.acquire(blocking=False):
            return {"success": False, "error": "A Pure Kronos scan cycle is already running."}

        self._cycle_running = True
        t0 = time.perf_counter()
        try:
            bars_needed = max(self.cfg.mini_context_bars, self.cfg.small_context_bars) + 8
            candles_by_sym: Dict[str, pd.DataFrame] = {}
            for sym in self.cfg.watchlist:
                try:
                    df = self.feed.fetch_closed_klines(sym, interval=self.cfg.timeframe, total_bars=bars_needed, save_cache=True)
                    candles_by_sym[sym] = df
                except Exception as err:
                    cached = self.feed.load_cached_klines(sym, interval=self.cfg.timeframe)
                    if cached is not None and len(cached) >= 64:
                        candles_by_sym[sym] = cached
                    else:
                        logger.warning("Failed to fetch closed klines for %s: %s", sym, err)

            hygiene_map = {}
            try:
                hygiene_map = self.feed.fetch_hygiene_snapshot(candles_by_sym.keys(), self.cfg)
            except Exception as err:
                logger.warning("Hygiene snapshot notice: %s", err)

            # Manage existing paper positions first (SL/TP/BE/Horizon/Flip)
            if self.active_positions:
                self._manage_active_positions(candles_by_sym)

            news_verdict = self.news_specialist.evaluate_blackout()
            ranked = self.engine.evaluate_watchlist(
                candles_by_symbol=candles_by_sym,
                hygiene_by_symbol=hygiene_map,
                is_news_blackout=news_verdict.is_blackout,
                news_reason=news_verdict.reason,
            )

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            with self._lock:
                self.latest_candles = candles_by_sym
                self.latest_evaluations = {ev.symbol: ev for ev in ranked}
                self.latest_ranked_symbols = [ev.symbol for ev in ranked]
                self.last_cycle_at_ms = int(time.time() * 1000)
                self.last_cycle_ms = elapsed_ms
                self.last_cycle_error = ""

            qualified_list = [ev for ev in ranked if ev.qualified]
            if qualified_list:
                top = qualified_list[0]
                self.latest_packet = KronosSignalPacket.from_evaluation(top, horizon_hours=self.cfg.horizon_bars)
                self._record_event(
                    "CYCLE_QUALIFIED",
                    f"Cycle ({elapsed_ms}ms): #1 {top.symbol} {top.direction} | P(dir)={top.p_dir} | EV={top.first_passage.ev_net_pct*Decimal('100'):+.2f}% | R:R={top.rr_ratio}:1",
                    {"symbol": top.symbol, "direction": top.direction, "packet_id": self.latest_packet.packet_id},
                )
                do_auto = self.auto_trade if allow_auto_entry is None else allow_auto_entry
                if do_auto:
                    self._open_paper_position(top, source="AUTO")
            else:
                top_note = f"{ranked[0].symbol}: {ranked[0].veto_reason}" if ranked else "NO_DATA"
                self._record_event("CYCLE_FLAT", f"Cycle ({elapsed_ms}ms): 0/{len(ranked)} qualified — FLAT ({top_note})")

            self._save_state()
            return {"success": True, "state": self.get_state_snapshot()}
        except Exception as err:
            self.last_cycle_error = str(err)
            self._record_event("CYCLE_ERROR", f"Cycle failed: {err}")
            return {"success": False, "error": str(err)}
        finally:
            self._cycle_running = False
            self._cycle_lock.release()

    def execute_manual_paper_order(self, symbol: str) -> Dict[str, Any]:
        sym = symbol.upper().strip()
        ev = self.latest_evaluations.get(sym)
        if ev is None:
            return {"success": False, "error": f"No live Kronos evaluation for {sym}. Run a scan cycle first."}
        ok, msg, pos = self._open_paper_position(ev, source="MANUAL_PAPER")
        if not ok:
            return {"success": False, "error": msg}
        return {"success": True, "message": msg, "position": asdict(pos), "state": self.get_state_snapshot()}

    def flatten_all_paper(self) -> Dict[str, Any]:
        closed_list = []
        for sym in list(self.active_positions.keys()):
            pos = self.active_positions[sym]
            df = self.latest_candles.get(sym)
            mark = d(str(df["close"].iloc[-1])) if df is not None and len(df) > 0 else d(pos.last_mark_price or pos.entry_price)
            tr = self._close_paper_position(sym, mark, "MANUAL_FLATTEN")
            if tr:
                closed_list.append(asdict(tr))
        return {"success": True, "closed_count": len(closed_list), "closed": closed_list, "state": self.get_state_snapshot()}

    def run_historical_replay(self, symbol: str, start_date_iso: str) -> Dict[str, Any]:
        """Causal historical replay: slice strictly BEFORE start_date, generate real cone, compare with actuals."""
        sym = symbol.upper().strip()
        key = "kronos-small" if self.registry.is_loaded("kronos-small") else ("kronos-mini" if self.registry.is_loaded("kronos-mini") else None)
        if key is None:
            return {"success": False, "error": "No Kronos model loaded. Load Kronos-mini or Kronos-small first."}

        df = self.latest_candles.get(sym) or self.feed.load_cached_klines(sym, self.cfg.timeframe)
        if df is None or len(df) < 200:
            df = self.feed.fetch_closed_klines(sym, interval=self.cfg.timeframe, total_bars=1000, save_cache=True)

        ts_col = pd.to_datetime(df["timestamps"])
        target_dt = pd.to_datetime(start_date_iso)
        idx_matches = df.index[ts_col <= target_dt].tolist()
        if not idx_matches:
            return {"success": False, "error": f"No historical candles at or before {start_date_iso}"}
        decision_idx = idx_matches[-1]
        ctx = self.cfg.small_context_bars if key != "kronos-mini" else self.cfg.mini_context_bars
        if decision_idx < 64:
            return {"success": False, "error": "Insufficient prior history before selected replay date."}

        hist_df = df.iloc[max(0, decision_idx - ctx + 1) : decision_idx + 1].copy()
        actual_df = df.iloc[decision_idx + 1 : decision_idx + 1 + self.cfg.horizon_bars].copy()
        predictor = self.registry.get_predictor(key)
        x_ts = pd.to_datetime(hist_df["timestamps"])
        step = (x_ts.iloc[-1] - x_ts.iloc[-2]) if len(x_ts) >= 2 else pd.Timedelta(hours=1)
        y_ts = pd.Series(pd.date_range(start=x_ts.iloc[-1] + step, periods=self.cfg.horizon_bars, freq=step))

        t0 = time.perf_counter()
        paths = predictor.predict_samples(
            hist_df, x_ts, y_ts,
            pred_len=self.cfg.horizon_bars,
            T=self.cfg.temperature,
            top_p=self.cfg.top_p,
            sample_count=self.cfg.stage_a_samples,
            verbose=False,
        )
        lat_ms = int((time.perf_counter() - t0) * 1000)
        spot = d(str(hist_df["close"].iloc[-1]))
        ev = evaluate_paths_to_signal(
            symbol=sym,
            spot_price=spot,
            sample_paths=paths,
            future_timestamps=y_ts,
            cfg=self.cfg,
            model_ids=(key,),
            latency_ms=lat_ms,
        )

        # Build actual comparison rows
        actual_bars = [
            {
                "time": int(pd.to_datetime(r["timestamps"]).timestamp()),
                "timestamp": str(r["timestamps"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"]),
            }
            for _, r in actual_df.iterrows()
        ]
        # Check whether realized actuals stayed inside p10-p90 and hit TP/SL
        inside_cone = 0
        for i, row in enumerate(actual_bars):
            if i < len(ev.cone):
                c = d(row["close"])
                if ev.cone[i].p10 <= c <= ev.cone[i].p90:
                    inside_cone += 1

        return {
            "success": True,
            "symbol": sym,
            "decision_timestamp": str(hist_df["timestamps"].iloc[-1]),
            "evaluation": ev.to_detail_dict(),
            "historical_candles": [
                {
                    "time": int(pd.to_datetime(r["timestamps"]).timestamp()),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r["volume"]),
                }
                for _, r in hist_df.iloc[-120:].iterrows()
            ],
            "actual_candles": actual_bars,
            "actual_inside_p10_p90_count": inside_cone,
            "actual_total_bars": len(actual_bars),
        }

    # ------------------------------------------------------------------
    # Dashboard API Payloads (/api/kronos-bot/state & /symbol/<sym>)
    # ------------------------------------------------------------------
    def _compute_calibration_metrics(self) -> Dict[str, Any]:
        trades = self.closed_trades
        n = len(trades)
        if n == 0:
            return {
                "trades_count": 0,
                "win_rate_pct": "0.00",
                "profit_factor": "0.00",
                "net_pnl_usd": "0.00",
                "brier_score": None,
                "avg_pred_p_tp": "0.000",
                "realized_tp_rate": "0.000",
            }
        wins = [t for t in trades if d(t.net_pnl_usd) > ZERO]
        losses = [t for t in trades if d(t.net_pnl_usd) < ZERO]
        gp = sum((d(t.net_pnl_usd) for t in wins), ZERO)
        gl = abs(sum((d(t.net_pnl_usd) for t in losses), ZERO))
        net = sum((d(t.net_pnl_usd) for t in trades), ZERO)
        wr = q_dec((Decimal(len(wins)) / Decimal(n)) * Decimal("100"), Decimal("0.01"))
        pf = q_dec(gp / gl, Decimal("0.01")) if gl > ZERO else (Decimal("99.99") if gp > ZERO else ZERO)

        brier_terms = []
        tp_hits = 0
        pred_sum = 0.0
        for t in trades:
            p = float(d(t.p_tp_predicted))
            y = 1.0 if t.exit_reason == "TP" else 0.0
            tp_hits += int(y)
            pred_sum += p
            brier_terms.append((p - y) ** 2)

        return {
            "trades_count": n,
            "win_rate_pct": str(wr),
            "profit_factor": str(pf),
            "net_pnl_usd": str(net.quantize(Decimal("0.01"))),
            "brier_score": round(sum(brier_terms) / n, 4),
            "avg_pred_p_tp": f"{pred_sum / n:.3f}",
            "realized_tp_rate": f"{tp_hits / n:.3f}",
        }

    def get_state_snapshot(self) -> Dict[str, Any]:
        now_ms = int(time.time() * 1000)
        # Next UTC hour close countdown (real clock math, never hard-coded 50:04)
        interval_sec = self._interval_seconds()
        sec_into_bar = int(time.time()) % interval_sec
        next_close_sec = interval_sec - sec_into_bar

        model_status = self.registry.status()
        if not model_status["any_loaded"]:
            bot_state = "UNLOADED_FLAT"
        elif self.daily_halted:
            bot_state = "DAILY_HALTED"
        elif self.auto_trade:
            bot_state = "ACTIVE_LIVE" if self.instance_tag == "AWS" else "ACTIVE_PAPER"
        else:
            bot_state = "READY_STANDBY"

        watchlist_rows = []
        ordered = self.latest_ranked_symbols or list(self.cfg.watchlist)
        for sym in ordered:
            ev = self.latest_evaluations.get(sym)
            if ev is not None:
                row = ev.to_summary_dict(now_ms=now_ms)
            else:
                row = {
                    "symbol": sym,
                    "provenance": "UNLOADED" if not model_status["any_loaded"] else "IDLE",
                    "model_ids": [],
                    "spot_price": "0",
                    "direction": "FLAT",
                    "p_up": "0",
                    "p_down": "0",
                    "p_dir": "0",
                    "p_tp": "0",
                    "p_sl": "0",
                    "ev_net_pct": "0",
                    "rr_ratio": "0",
                    "median_drift_pct": "0",
                    "dispersion_ratio": "0",
                    "qualified": False,
                    "veto_reason": "AWAITING_CYCLE",
                    "rank_score": "0",
                    "age_sec": 0,
                    "stale": True,
                    "latency_ms": 0,
                }
            row["in_position"] = sym in self.active_positions
            watchlist_rows.append(row)

        dd_pct = ZERO
        if self.peak_equity_usd > ZERO:
            dd_pct = q_dec(((self.peak_equity_usd - self.equity_usd) / self.peak_equity_usd) * Decimal("100"), Decimal("0.01"))

        return {
            "bot_state": bot_state,
            "instance_tag": self.instance_tag,
            "execution_mode": "AWS_LIVE" if self.instance_tag == "AWS" else "PC_PAPER",
            "auto_trade": self.auto_trade,
            "cycle_running": self._cycle_running,
            "warmup_in_progress": self._warmup_in_progress,
            "last_cycle_at_ms": self.last_cycle_at_ms,
            "last_cycle_ms": self.last_cycle_ms,
            "last_cycle_error": self.last_cycle_error,
            "next_candle_close_sec": next_close_sec,
            "server_utc_ms": now_ms,
            "model_status": model_status,
            "config": {
                "watchlist": list(self.cfg.watchlist),
                "timeframe": self.cfg.timeframe,
                "model_mode": self.cfg.model_mode,
                "horizon_bars": self.cfg.horizon_bars,
                "stage_a_samples": self.cfg.stage_a_samples,
                "stage_b_samples": self.cfg.stage_b_samples,
                "temperature": self.cfg.temperature,
                "top_p": self.cfg.top_p,
                "min_consensus": str(self.cfg.min_consensus),
                "min_net_ev_pct": str(self.cfg.min_net_ev_pct),
                "min_rr_ratio": str(self.cfg.min_rr_ratio),
                "max_concurrent_slots": self.cfg.max_concurrent_slots,
                "signal_ttl_sec": self.cfg.signal_ttl_sec,
            },
            "account": {
                "initial_equity_usd": str(self.initial_equity),
                "equity_usd": str(self.equity_usd),
                "peak_equity_usd": str(self.peak_equity_usd),
                "drawdown_pct": str(dd_pct),
                "daily_halted": self.daily_halted,
                "open_slots": len(self.active_positions),
                "max_slots": self.cfg.max_concurrent_slots,
            },
            "watchlist": watchlist_rows,
            "active_positions": [asdict(p) for p in self.active_positions.values()],
            "closed_trades": [asdict(t) for t in self.closed_trades[-50:][::-1]],
            "calibration": self._compute_calibration_metrics(),
            "latest_packet": self.latest_packet.to_dict() if self.latest_packet else None,
            "audit_log": self.audit_events[:60],
        }

    def get_symbol_detail(self, symbol: str) -> Dict[str, Any]:
        sym = symbol.upper().strip()
        now_ms = int(time.time() * 1000)
        ev = self.latest_evaluations.get(sym)
        df = self.latest_candles.get(sym)
        if df is None:
            df = self.feed.load_cached_klines(sym, interval=self.cfg.timeframe)
        if df is None:
            try:
                df = self.feed.fetch_closed_klines(sym, interval=self.cfg.timeframe, total_bars=240, save_cache=True)
                self.latest_candles[sym] = df
            except Exception as err:
                return {
                    "success": False,
                    "symbol": sym,
                    "error": f"Unable to load closed Binance Futures candles for {sym}: {err}",
                    "candles": [],
                    "evaluation": ev.to_detail_dict(now_ms=now_ms) if ev else None,
                }

        tail = df.iloc[-140:]
        candles = [
            {
                "time": int(pd.to_datetime(r["timestamps"]).timestamp()),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"]),
            }
            for _, r in tail.iterrows()
        ]
        last_bar_iso = str(tail["timestamps"].iloc[-1]) if len(tail) > 0 else ""

        return {
            "success": True,
            "symbol": sym,
            "timeframe": self.cfg.timeframe,
            "last_closed_bar_utc": last_bar_iso,
            "candles": candles,
            "evaluation": ev.to_detail_dict(now_ms=now_ms) if ev else None,
            "active_position": asdict(self.active_positions[sym]) if sym in self.active_positions else None,
        }
