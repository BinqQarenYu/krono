"""
src/quant/strategies/hvn_absorption/paper_runner.py — PC-First Live-Stream Paper Trader.

Connects to Binance USD-M Futures public WebSockets (<sym>@aggTrade + <sym>@depth20@100ms)
on the local PC (strictly paper-only; zero real exchange orders per AGENTS.md Invariant 8)
and simulates execution with realistic latency delay, L2 book-walk slippage, and VIP0 fees.
"""

import asyncio
from collections import deque
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import json
import logging
import math
import os
import shutil
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

try:
    import websockets
except ImportError:
    websockets = None  # type: ignore

from src.quant.config import ALL_SUPPORTED_SYMBOLS, FuturesSymbolConfig
from src.quant.shared_market_cache import get_binance_backoff_status
from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.strategies.hvn_absorption.config import (
    DATA_DIR,
    DEFAULT_TRI_LENS_BASKET,
    SHADOW_WATCHLIST,
    get_symbol_cluster,
)
from src.quant.strategies.hvn_absorption.engine import HvnAbsorptionEngine
from src.quant.strategies.hvn_absorption.models import TradeSignal
from src.quant.strategies.hvn_absorption.smc_rebel import (
    CachedHourlyBarProvider,
    SmcAsymmetricRebelEvaluator,
)


logger = logging.getLogger("kronos.hvn_paper")

ZERO = Decimal("0")
ONE = Decimal("1")
DEFAULT_LEDGER_PATH = os.path.join(DATA_DIR, "hvn_paper_ledger.json")


def _extract_setup_tag(rationale: str) -> str:
    txt = str(rationale or "")
    for tag in ("BULL_REBEL_SWEEP", "BEAR_VAL_BREAKDOWN", "BEAR_BOUNCE_TRAP"):
        if tag in txt:
            return tag
    return "MICRO_HVN" if txt else ""


@dataclass
class PendingPaperOrder:
    """Signal waiting in simulated network/execution latency queue."""

    signal: TradeSignal
    submit_ts_ms: int
    ready_ts_ms: int
    quantity: Decimal
    fee_mode: str
    contra_mode: bool = False
    cluster: str = "CRYPTO"
    setup_tag: str = ""
    nano_tag: str = "SHADOW_NONE"
    nano_dom_score: float = 0.0
    nano_spoof_flag: bool = False
    nano_absorption_aligned: bool = False


@dataclass
class PaperPosition:
    """Active paper position with strict Decimal bracket bounds."""

    position_id: str
    symbol: str
    direction: str          # "LONG" | "SHORT"
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    quantity: Decimal
    entry_fee_usd: Decimal
    entry_slippage_usd: Decimal
    opened_ts_ms: int
    signal_ts_ms: int
    latency_ms: int
    rationale: str
    contra_mode: bool = False
    cluster: str = "CRYPTO"
    setup_tag: str = ""
    nano_tag: str = "SHADOW_NONE"
    nano_dom_score: float = 0.0
    nano_spoof_flag: bool = False
    nano_absorption_aligned: bool = False

    def unrealized_pnl(self, mark_price: Decimal) -> Decimal:
        if mark_price <= ZERO:
            return ZERO
        if self.direction == "LONG":
            return (mark_price - self.entry_price) * self.quantity
        return (self.entry_price - mark_price) * self.quantity


@dataclass(frozen=True)
class ClosedPaperTrade:
    """Completed paper trade record in strict Decimal serialized as strings."""

    position_id: str
    symbol: str
    direction: str
    entry_price: str
    exit_price: str
    quantity: str
    gross_pnl_usd: str
    fees_usd: str
    slippage_usd: str
    net_pnl_usd: str
    exit_reason: str
    opened_ts_ms: int
    closed_ts_ms: int
    latency_ms: int
    contra_mode: bool = False
    cluster: str = "CRYPTO"
    setup_tag: str = ""
    nano_tag: str = "SHADOW_NONE"
    nano_dom_score: float = 0.0
    nano_spoof_flag: bool = False
    nano_absorption_aligned: bool = False


class NearRealityPaperBroker:
    """
    Zero-false-promises paper broker:
    - Enforces configurable fill latency (`latency_ms`)
    - Walks live L2 depth (`top_bids` / `top_asks`) for entry fill price
    - Charges Binance VIP0 taker/maker fees + adverse stop-loss slippage
    """

    def __init__(
        self,
        initial_equity: Decimal = Decimal("1000.00"),
        latency_ms: int = 25,
        fee_mode: str = "TAKER",          # "TAKER" | "MAKER_ENTRY"
        ledger_path: Optional[str] = None,
        experience_recorder: Optional[Any] = None,
    ):
        self.initial_equity = Decimal(str(initial_equity))
        self.equity = Decimal(str(initial_equity))
        self.peak_equity = Decimal(str(initial_equity))
        self.max_drawdown_usd = ZERO
        self.latency_ms = max(0, int(latency_ms))
        self.fee_mode = fee_mode.upper()
        self.ledger_path = ledger_path or DEFAULT_LEDGER_PATH
        self.experience_recorder = experience_recorder

        self.pending_orders: Dict[str, PendingPaperOrder] = {}
        self.open_positions: Dict[str, PaperPosition] = {}
        self.closed_trades: Deque[ClosedPaperTrade] = deque(maxlen=200)
        self.total_fees_usd = ZERO
        self.total_slippage_usd = ZERO
        self.last_mark_price = ZERO
        self.last_mark_prices: Dict[str, Decimal] = {}

    @property
    def open_position(self) -> Optional[PaperPosition]:
        """Backward-compatible accessor returning the first active open position."""
        if not self.open_positions:
            return None
        return next(iter(self.open_positions.values()))

    @open_position.setter
    def open_position(self, pos: Optional[PaperPosition]) -> None:
        if pos is None:
            self.open_positions.clear()
        else:
            self.open_positions[pos.symbol.upper()] = pos

    @property
    def pending_order(self) -> Optional[PendingPaperOrder]:
        """Backward-compatible accessor returning the first pending order."""
        if not self.pending_orders:
            return None
        return next(iter(self.pending_orders.values()))

    @pending_order.setter
    def pending_order(self, order: Optional[PendingPaperOrder]) -> None:
        if order is None:
            self.pending_orders.clear()
        else:
            self.pending_orders[order.signal.symbol.upper()] = order

    def _get_sym_cfg(self, symbol: str) -> FuturesSymbolConfig:
        return ALL_SUPPORTED_SYMBOLS.get(symbol.upper(), ALL_SUPPORTED_SYMBOLS["BTCUSDT"])

    def _active_cluster_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        seen_syms = set()
        for sym, pos in self.open_positions.items():
            seen_syms.add(sym)
            counts[pos.cluster] = counts.get(pos.cluster, 0) + 1
        for sym, ord_p in self.pending_orders.items():
            if sym not in seen_syms:
                counts[ord_p.cluster] = counts.get(ord_p.cluster, 0) + 1
        return counts

    def submit_signal(
        self,
        signal: TradeSignal,
        risk_pct: Decimal,
        contra_mode: Optional[bool] = None,
        max_leverage_cap: Decimal = Decimal("5"),
        max_concurrent_positions: int = 1,
        max_per_cluster_positions: int = 1,
        nano_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[PendingPaperOrder]:
        """Queue a TradeSignal with cluster-isolated concurrency & strict Decimal sizing."""
        sym = signal.symbol.upper()
        if sym in self.open_positions or sym in self.pending_orders:
            return None

        total_active = len(set(self.open_positions.keys()) | set(self.pending_orders.keys()))
        if total_active >= max(1, int(max_concurrent_positions)):
            return None

        cluster = get_symbol_cluster(sym)
        cluster_counts = self._active_cluster_counts()
        if cluster_counts.get(cluster, 0) >= max(1, int(max_per_cluster_positions)):
            return None

        sym_cfg = self._get_sym_cfg(sym)
        stop_dist = abs(signal.entry_price - signal.stop_loss)
        if stop_dist <= ZERO:
            return None

        risk_usd = (self.equity * risk_pct).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
        raw_qty = risk_usd / stop_dist
        qty = max(sym_cfg.min_quantity, sym_cfg.quantize_quantity(raw_qty))

        # Cap notional at configured leverage ceiling (3x for Tri-Lens SMC, 5x default)
        max_notional = self.equity * max_leverage_cap
        if qty * signal.entry_price > max_notional and signal.entry_price > ZERO:
            qty = max(sym_cfg.min_quantity, sym_cfg.quantize_quantity(max_notional / signal.entry_price))

        is_contra = bool(contra_mode) if contra_mode is not None else ("[CONTRA]" in (signal.rationale or ""))
        nm = nano_meta or {}
        order = PendingPaperOrder(
            signal=signal,
            submit_ts_ms=signal.timestamp_ms,
            ready_ts_ms=signal.timestamp_ms + self.latency_ms,
            quantity=qty,
            fee_mode=self.fee_mode,
            contra_mode=is_contra,
            cluster=cluster,
            setup_tag=_extract_setup_tag(signal.rationale),
            nano_tag=str(nm.get("nano_tag", "SHADOW_NONE")),
            nano_dom_score=float(nm.get("dom_score", 0.0)),
            nano_spoof_flag=bool(nm.get("is_spoofed", False)),
            nano_absorption_aligned=bool(nm.get("absorption_aligned", False)),
        )
        self.pending_orders[sym] = order
        return order

    def on_market_update(
        self,
        price: Decimal,
        timestamp_ms: int,
        top_bids: List[Tuple[Decimal, Decimal]],
        top_asks: List[Tuple[Decimal, Decimal]],
        symbol: Optional[str] = None,
    ) -> Optional[ClosedPaperTrade]:
        """Process latency-delayed fills and bracket exits on every live tick (per-symbol)."""
        if symbol:
            sym = symbol.upper()
        elif self.pending_orders:
            sym = next(iter(self.pending_orders.keys()))
        elif self.open_positions:
            sym = next(iter(self.open_positions.keys()))
        else:
            sym = "BTCUSDT"

        self.last_mark_price = price
        self.last_mark_prices[sym] = price

        # 1. Fill pending order for this symbol once simulated network latency has elapsed
        pending = self.pending_orders.get(sym)
        if pending is not None and timestamp_ms >= pending.ready_ts_ms:
            self._fill_pending(pending, price, timestamp_ms, top_bids, top_asks)
            self.pending_orders.pop(sym, None)

        # 2. Check open position SL / TP conservatively (SL checked first on adverse gap)
        pos = self.open_positions.get(sym)
        if pos is not None:
            if pos.direction == "LONG":
                if price <= pos.stop_loss:
                    return self._close_position(pos.stop_loss, timestamp_ms, "STOP_LOSS", is_adverse=True, symbol=sym)
                if price >= pos.take_profit:
                    return self._close_position(pos.take_profit, timestamp_ms, "TAKE_PROFIT", is_adverse=False, symbol=sym)
            else:
                if price >= pos.stop_loss:
                    return self._close_position(pos.stop_loss, timestamp_ms, "STOP_LOSS", is_adverse=True, symbol=sym)
                if price <= pos.take_profit:
                    return self._close_position(pos.take_profit, timestamp_ms, "TAKE_PROFIT", is_adverse=False, symbol=sym)
        return None

    def _walk_book_fill(
        self,
        direction: str,
        qty: Decimal,
        fallback_price: Decimal,
        top_bids: List[Tuple[Decimal, Decimal]],
        top_asks: List[Tuple[Decimal, Decimal]],
        sym_cfg: FuturesSymbolConfig,
    ) -> Decimal:
        """Compute volume-weighted fill price walking live L2 depth."""
        levels = top_asks if direction == "LONG" else top_bids
        if not levels:
            slip = sym_cfg.est_slippage_rate
            raw = fallback_price * (ONE + slip if direction == "LONG" else ONE - slip)
            return sym_cfg.quantize_price(raw)

        remaining = qty
        cost = ZERO
        filled = ZERO
        for lvl_px, lvl_qty in levels:
            if remaining <= ZERO:
                break
            take = min(remaining, lvl_qty)
            cost += take * lvl_px
            filled += take
            remaining -= take

        if remaining > ZERO:
            # Book exhausted past top levels -> penalize remainder with adverse slippage
            worst_px = levels[-1][0]
            penalized = worst_px * (ONE + sym_cfg.est_slippage_rate if direction == "LONG" else ONE - sym_cfg.est_slippage_rate)
            cost += remaining * penalized
            filled += remaining

        avg_px = cost / max(filled, Decimal("1e-8"))
        return sym_cfg.quantize_price(avg_px)

    def _fill_pending(
        self,
        order: PendingPaperOrder,
        market_price: Decimal,
        timestamp_ms: int,
        top_bids: List[Tuple[Decimal, Decimal]],
        top_asks: List[Tuple[Decimal, Decimal]],
    ) -> None:
        sig = order.signal
        sym_cfg = self._get_sym_cfg(sig.symbol)
        if order.fee_mode == "MAKER_EDGE":
            # Post-only BBO edge fill: rest at Best Bid (LONG) or Best Ask (SHORT)
            if sig.direction == "LONG" and top_bids:
                fill_px = sym_cfg.quantize_price(top_bids[0][0])
            elif sig.direction == "SHORT" and top_asks:
                fill_px = sym_cfg.quantize_price(top_asks[0][0])
            else:
                fill_px = sym_cfg.quantize_price(market_price)
            fee_rate = sym_cfg.maker_fee_rate
        else:
            fill_px = self._walk_book_fill(sig.direction, order.quantity, market_price, top_bids, top_asks, sym_cfg)
            fee_rate = sym_cfg.maker_fee_rate if order.fee_mode == "MAKER_ENTRY" else sym_cfg.taker_fee_rate
        entry_fee = (fill_px * order.quantity * fee_rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        slip_usd = (abs(fill_px - sig.entry_price) * order.quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        self.equity -= entry_fee
        self.total_fees_usd += entry_fee
        self.total_slippage_usd += slip_usd

        pos = PaperPosition(
            position_id=f"HVN-{sig.symbol}-{timestamp_ms}",
            symbol=sig.symbol.upper(),
            direction=sig.direction,
            entry_price=fill_px,
            stop_loss=sig.stop_loss,
            take_profit=sig.take_profit,
            quantity=order.quantity,
            entry_fee_usd=entry_fee,
            entry_slippage_usd=slip_usd,
            opened_ts_ms=timestamp_ms,
            signal_ts_ms=sig.timestamp_ms,
            latency_ms=max(0, timestamp_ms - sig.timestamp_ms),
            rationale=sig.rationale,
            contra_mode=order.contra_mode,
            cluster=order.cluster,
            setup_tag=order.setup_tag,
            nano_tag=order.nano_tag,
            nano_dom_score=order.nano_dom_score,
            nano_spoof_flag=order.nano_spoof_flag,
            nano_absorption_aligned=order.nano_absorption_aligned,
        )
        self.open_positions[pos.symbol] = pos
        if self.experience_recorder is not None:
            try:
                self.experience_recorder.capture_entry_state(
                    trade_key=pos.position_id,
                    bot_id="HVN_ABSORPTION",
                    symbol=pos.symbol,
                    side=pos.direction,
                    entry_ts_ms=pos.opened_ts_ms,
                )
            except Exception:
                pass

    def emergency_flatten(
        self,
        timestamp_ms: int,
        reason: str = "EMERGENCY_FLATTEN",
        symbol: Optional[str] = None,
    ) -> Optional[ClosedPaperTrade]:
        """Cancel pending order(s) and market-close active paper position(s) immediately."""
        if symbol:
            sym = symbol.upper()
            self.pending_orders.pop(sym, None)
            pos = self.open_positions.get(sym)
            if pos is None:
                return None
            exit_px = self.last_mark_prices.get(sym, ZERO)
            if exit_px <= ZERO:
                exit_px = self.last_mark_price if self.last_mark_price > ZERO else pos.entry_price
            return self._close_position(exit_px, timestamp_ms, reason, is_adverse=True, symbol=sym)

        self.pending_orders.clear()
        last_closed: Optional[ClosedPaperTrade] = None
        for sym in list(self.open_positions.keys()):
            pos = self.open_positions[sym]
            exit_px = self.last_mark_prices.get(sym, ZERO)
            if exit_px <= ZERO:
                exit_px = self.last_mark_price if self.last_mark_price > ZERO else pos.entry_price
            last_closed = self._close_position(exit_px, timestamp_ms, reason, is_adverse=True, symbol=sym)
        return last_closed

    def _close_position(
        self,
        trigger_price: Decimal,
        timestamp_ms: int,
        reason: str,
        is_adverse: bool,
        symbol: Optional[str] = None,
    ) -> ClosedPaperTrade:
        sym = symbol.upper() if symbol else next(iter(self.open_positions.keys()))
        pos = self.open_positions.get(sym)
        assert pos is not None
        sym_cfg = self._get_sym_cfg(pos.symbol)

        if is_adverse:
            slip = sym_cfg.est_slippage_rate
            raw_exit = trigger_price * (ONE - slip if pos.direction == "LONG" else ONE + slip)
            exit_px = sym_cfg.quantize_price(raw_exit)
        else:
            exit_px = sym_cfg.quantize_price(trigger_price)

        if pos.direction == "LONG":
            gross = (exit_px - pos.entry_price) * pos.quantity
        else:
            gross = (pos.entry_price - exit_px) * pos.quantity

        exit_fee_rate = (
            sym_cfg.maker_fee_rate
            if (self.fee_mode == "MAKER_EDGE" and reason == "TAKE_PROFIT")
            else sym_cfg.taker_fee_rate
        )
        exit_fee = (exit_px * pos.quantity * exit_fee_rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        exit_slip = (abs(exit_px - trigger_price) * pos.quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        self.equity += gross - exit_fee
        self.total_fees_usd += exit_fee
        self.total_slippage_usd += exit_slip

        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        dd = self.peak_equity - self.equity
        if dd > self.max_drawdown_usd:
            self.max_drawdown_usd = dd

        total_trade_fees = pos.entry_fee_usd + exit_fee
        total_trade_slip = pos.entry_slippage_usd + exit_slip
        net_pnl = gross - total_trade_fees

        record = ClosedPaperTrade(
            position_id=pos.position_id,
            symbol=pos.symbol,
            direction=pos.direction,
            entry_price=str(pos.entry_price),
            exit_price=str(exit_px),
            quantity=str(pos.quantity),
            gross_pnl_usd=str(gross.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            fees_usd=str(total_trade_fees.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            slippage_usd=str(total_trade_slip.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            net_pnl_usd=str(net_pnl.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            exit_reason=reason,
            opened_ts_ms=pos.opened_ts_ms,
            closed_ts_ms=timestamp_ms,
            latency_ms=pos.latency_ms,
            contra_mode=pos.contra_mode,
            cluster=pos.cluster,
            setup_tag=pos.setup_tag,
            nano_tag=pos.nano_tag,
            nano_dom_score=pos.nano_dom_score,
            nano_spoof_flag=pos.nano_spoof_flag,
            nano_absorption_aligned=pos.nano_absorption_aligned,
        )
        self.closed_trades.appendleft(record)
        self.open_positions.pop(sym, None)
        if self.experience_recorder is not None:
            try:
                from src.quant.alpha.schemas import TradeProvenance
                notional = max(Decimal("1"), pos.entry_price * pos.quantity)
                net_ret = (net_pnl / notional).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                slip_pct = (total_trade_slip / notional).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                fee_pct = (total_trade_fees / notional).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                self.experience_recorder.seal_closed_trade(
                    trade_key=pos.position_id,
                    bot_id="HVN_ABSORPTION",
                    symbol=pos.symbol,
                    side=pos.direction,
                    provenance=TradeProvenance.REALISTIC_PAPER,
                    strategy_archetype="MEAN_REVERSION",
                    entry_price=pos.entry_price,
                    exit_price=exit_px,
                    stop_loss=pos.stop_loss,
                    take_profit=pos.take_profit,
                    notional_usd=notional.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                    expected_slippage_pct=slip_pct,
                    realized_slippage_pct=slip_pct,
                    fee_pct=fee_pct,
                    net_return_pct=net_ret,
                    entry_ts_ms=pos.opened_ts_ms,
                    exit_ts_ms=timestamp_ms,
                )
            except Exception:
                pass
        self.save_ledger()
        return record

    def reset_session(self, archive_legacy: bool = True) -> None:
        """Archive stale disk ledger (if any) and persist a clean $1000 paper session."""
        if archive_legacy and os.path.exists(self.ledger_path):
            try:
                with open(self.ledger_path, "r", encoding="utf-8") as fh:
                    old = json.load(fh)
                if int(old.get("trades_count", 0)) > 0:
                    arch_dir = os.path.join(os.path.dirname(self.ledger_path), "archive")
                    os.makedirs(arch_dir, exist_ok=True)
                    arch_path = os.path.join(arch_dir, f"hvn_paper_ledger_legacy_{int(time.time())}.json")
                    shutil.copy2(self.ledger_path, arch_path)
            except Exception as err:
                logger.debug("Legacy ledger archive skipped: %s", err)

        self.equity = Decimal(str(self.initial_equity))
        self.peak_equity = Decimal(str(self.initial_equity))
        self.max_drawdown_usd = ZERO
        self.pending_orders.clear()
        self.open_positions.clear()
        self.closed_trades.clear()
        self.total_fees_usd = ZERO
        self.total_slippage_usd = ZERO
        self.save_ledger()

    def save_ledger(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.ledger_path), exist_ok=True)
            tmp = f"{self.ledger_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.get_summary(), fh, indent=2)
            os.replace(tmp, self.ledger_path)
        except Exception as err:
            logger.warning("Failed saving HVN paper ledger: %s", err)

    def assess_live_paper_reality(
        self,
        min_trades: int = 20,
        contra_filter: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Zero-false-hope quantitative assessment of live paper trading performance.
        Applies Wilson 95% lower-bound win-rate, friction tax ratio, net breakeven WR,
        and an adverse live-execution stress test (extra slippage + TP queue/SL gap haircut).
        When `contra_filter` is True/False, isolates CONTRA: ON vs CONTRA: OFF trades strictly
        so the two cohorts are NEVER merged.
        """
        all_trades = list(self.closed_trades)
        if contra_filter is None:
            trades = all_trades
            scope = "ALL"
            scope_label = "ALL TRADES"
        elif contra_filter is True:
            trades = [t for t in all_trades if bool(getattr(t, "contra_mode", False))]
            scope = "CONTRA_ON"
            scope_label = "CONTRA: ON ONLY"
        else:
            trades = [t for t in all_trades if not bool(getattr(t, "contra_mode", False))]
            scope = "CONTRA_OFF"
            scope_label = "CONTRA: OFF ONLY"

        n = len(trades)
        warnings: List[str] = []
        hard_blockers: List[str] = []

        if n == 0:
            return {
                "scope": scope,
                "scope_label": scope_label,
                "verdict": "AWAITING_TRADES",
                "headline": f"NO CLOSED {scope_label} PAPER TRADES YET — Edge completely unproven",
                "ready_for_live": False,
                "min_trades_required": min_trades,
                "trades_count": 0,
                "raw_win_rate_pct": 0.0,
                "wilson_wr_lower_pct": 0.0,
                "breakeven_wr_pct": None,
                "edge_margin_pct": None,
                "gross_pnl_usd": "0.00",
                "net_pnl_usd": "0.00",
                "total_friction_usd": "0.00",
                "friction_tax_pct": 0.0,
                "expectancy_per_trade_usd": "0.00",
                "stressed_net_pnl_usd": "0.00",
                "stressed_profit_factor": 0.0,
                "max_drawdown_pct": 0.0,
                "max_consecutive_losses": 0,
                "worst_trade_usd": "0.00",
                "hard_blockers": [f"Zero closed {scope_label} paper trades observed in current session."],
                "warnings": [f"Collect >= {min_trades} real WS {scope_label} paper trades before trusting win rate or PnL."],
            }

        # Chronological order (closed_trades stores newest at left)
        chrono = list(reversed(trades))
        gross_sum = ZERO
        net_sum = ZERO
        closed_friction_sum = ZERO
        stressed_net_sum = ZERO
        stressed_wins = ZERO
        stressed_losses = ZERO
        win_nets: List[Decimal] = []
        loss_nets: List[Decimal] = []
        worst_trade = Decimal("999999")
        cur_streak = 0
        max_streak = 0

        for t in chrono:
            g = Decimal(t.gross_pnl_usd)
            net_v = Decimal(t.net_pnl_usd)
            fee_v = Decimal(t.fees_usd)
            slip_v = Decimal(t.slippage_usd)
            notional = Decimal(t.entry_price) * Decimal(t.quantity)
            gross_sum += g
            net_sum += net_v
            closed_friction_sum += fee_v + slip_v
            if net_v < worst_trade:
                worst_trade = net_v

            if net_v > ZERO:
                win_nets.append(net_v)
                cur_streak = 0
            elif net_v < ZERO:
                loss_nets.append(abs(net_v))
                cur_streak += 1
                if cur_streak > max_streak:
                    max_streak = cur_streak

            # Live stress haircut: +50% slippage + 2bps TP queue miss / 3bps SL gap extra drag
            exit_drag_bps = Decimal("0.0003") if t.exit_reason == "STOP_LOSS" else Decimal("0.0002")
            stress_drag = (slip_v * Decimal("0.5")) + (notional * exit_drag_bps)
            s_net = net_v - stress_drag
            stressed_net_sum += s_net
            if s_net > ZERO:
                stressed_wins += s_net
            elif s_net < ZERO:
                stressed_losses += abs(s_net)

        raw_wr = len(win_nets) / n
        raw_wr_pct = raw_wr * 100.0

        # Wilson score 95% lower confidence bound (z = 1.96) destroys naive 1/1 = 100% illusions
        z = 1.96
        z2 = z * z
        denom = 1.0 + (z2 / n)
        center = raw_wr + (z2 / (2.0 * n))
        margin = z * math.sqrt((raw_wr * (1.0 - raw_wr) + z2 / (4.0 * n)) / n)
        wilson_lower_pct = max(0.0, ((center - margin) / denom) * 100.0)

        total_friction = closed_friction_sum
        if gross_sum > ZERO:
            friction_tax_pct = min(999.0, float((total_friction / gross_sum) * Decimal("100")))
        else:
            friction_tax_pct = 100.0 if total_friction > ZERO else 0.0

        avg_win = (sum(win_nets, ZERO) / Decimal(len(win_nets))) if win_nets else ZERO
        avg_loss = (sum(loss_nets, ZERO) / Decimal(len(loss_nets))) if loss_nets else ZERO
        if win_nets and loss_nets and (avg_win + avg_loss) > ZERO:
            be_wr_pct: Optional[float] = round(float(avg_loss / (avg_win + avg_loss) * Decimal("100")), 1)
            edge_margin_pct: Optional[float] = round(wilson_lower_pct - be_wr_pct, 1)
        else:
            be_wr_pct = None
            edge_margin_pct = None

        stressed_pf = (
            float(stressed_wins / stressed_losses)
            if stressed_losses > ZERO
            else (min(10.0, float(stressed_wins)) if stressed_wins > ZERO else 0.0)
        )
        # Compute cohort-isolated drawdown from initial_equity so CONTRA ON & OFF never contaminate each other
        cohort_eq = self.initial_equity
        cohort_peak = self.initial_equity
        cohort_max_dd = ZERO
        for t in chrono:
            cohort_eq += Decimal(t.net_pnl_usd)
            if cohort_eq > cohort_peak:
                cohort_peak = cohort_eq
            dd_val = cohort_peak - cohort_eq
            if dd_val > cohort_max_dd:
                cohort_max_dd = dd_val
        dd_base = cohort_peak if cohort_peak > ZERO else self.initial_equity
        max_dd_pct = float((cohort_max_dd / dd_base) * Decimal("100")) if dd_base > ZERO else 0.0
        expectancy = net_sum / Decimal(n)

        # Build zero-false-hope blockers & warnings
        if n < min_trades:
            hard_blockers.append(
                f"Sample too small ({n}/{min_trades} closed trades): {raw_wr_pct:.1f}% raw WR collapses to {wilson_lower_pct:.1f}% at 95% confidence."
            )
        if not loss_nets:
            warnings.append("Zero losing trades recorded yet — system has NOT survived real stop-out pressure.")
        if friction_tax_pct >= 35.0:
            warnings.append(f"Heavy fee+slippage tax: friction consumed {friction_tax_pct:.1f}% of gross profits.")
        if net_sum <= ZERO:
            hard_blockers.append(f"Net realized PnL is negative/flat (${net_sum:.2f} after ${total_friction:.2f} friction).")
        if stressed_net_sum <= ZERO:
            hard_blockers.append(f"Fails live-fill stress test: extra slippage + TP queue haircut flips PnL to ${stressed_net_sum:.2f}.")
        elif n >= min_trades and stressed_pf < 1.25:
            hard_blockers.append(f"Stressed Profit Factor {stressed_pf:.2f}x < 1.25x live survival minimum.")
        if be_wr_pct is not None and wilson_lower_pct <= be_wr_pct:
            hard_blockers.append(
                f"95% lower-bound WR ({wilson_lower_pct:.1f}%) does not clear net breakeven WR ({be_wr_pct:.1f}%)."
            )
        if max_dd_pct > 8.0:
            hard_blockers.append(f"Max drawdown {max_dd_pct:.2f}% exceeds 8.0% institutional cap.")

        if net_sum <= ZERO:
            verdict = "FAIL_BLEEDING"
            headline = f"BLEEDING NET CAPITAL (${net_sum:+.2f}) — Do NOT deploy live"
            ready_for_live = False
        elif n < min_trades:
            verdict = "UNPROVEN_SAMPLE"
            headline = f"DO NOT TRUST EARLY GREEN — Only {n}/{min_trades} trades (95% LCB WR: {wilson_lower_pct:.1f}%)"
            ready_for_live = False
        elif hard_blockers:
            verdict = "FAIL_FRICTION_FRAGILE"
            headline = f"FRAGILE PAPER EDGE — Fails live stress/confidence gate (${stressed_net_sum:+.2f} stressed)"
            ready_for_live = False
        else:
            verdict = "LIVE_CANDIDATE_MICRO_ONLY"
            headline = f"PAPER GATE PASSED ({n} trades, ${stressed_net_sum:+.2f} stressed) — Micro-size soak only"
            ready_for_live = True

        return {
            "scope": scope,
            "scope_label": scope_label,
            "verdict": verdict,
            "headline": headline,
            "ready_for_live": ready_for_live,
            "min_trades_required": min_trades,
            "trades_count": n,
            "raw_win_rate_pct": round(raw_wr_pct, 1),
            "wilson_wr_lower_pct": round(wilson_lower_pct, 1),
            "breakeven_wr_pct": be_wr_pct,
            "edge_margin_pct": edge_margin_pct,
            "gross_pnl_usd": str(gross_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "net_pnl_usd": str(net_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "total_friction_usd": str(total_friction.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "friction_tax_pct": round(friction_tax_pct, 1),
            "expectancy_per_trade_usd": str(expectancy.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "stressed_net_pnl_usd": str(stressed_net_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "stressed_profit_factor": round(stressed_pf, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "max_consecutive_losses": max_streak,
            "worst_trade_usd": str((worst_trade if worst_trade < Decimal("999999") else ZERO).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "hard_blockers": hard_blockers,
            "warnings": warnings,
        }

    def get_summary(self, active_contra_mode: Optional[bool] = None) -> Dict[str, Any]:
        trades = list(self.closed_trades)
        wins = [Decimal(t.net_pnl_usd) for t in trades if Decimal(t.net_pnl_usd) > ZERO]
        losses = [abs(Decimal(t.net_pnl_usd)) for t in trades if Decimal(t.net_pnl_usd) < ZERO]
        gross_win = sum(wins, ZERO)
        gross_loss = sum(losses, ZERO)
        pf = float(gross_win / gross_loss) if gross_loss > ZERO else (min(10.0, float(gross_win)) if gross_win > ZERO else 0.0)
        wr = (len(wins) / len(trades) * 100.0) if trades else 0.0
        net_realized = self.equity - self.initial_equity
        reality_contra_on = self.assess_live_paper_reality(contra_filter=True)
        reality_contra_off = self.assess_live_paper_reality(contra_filter=False)
        if active_contra_mode is True:
            reality = reality_contra_on
        elif active_contra_mode is False:
            reality = reality_contra_off
        else:
            reality = self.assess_live_paper_reality()

        open_positions_list: List[Dict[str, Any]] = []
        unrealized = ZERO
        for sym_k, p in self.open_positions.items():
            mark_p = self.last_mark_prices.get(sym_k, self.last_mark_price)
            u_pnl = p.unrealized_pnl(mark_p)
            unrealized += u_pnl
            open_positions_list.append({
                "position_id": p.position_id,
                "symbol": p.symbol,
                "cluster": p.cluster,
                "direction": p.direction,
                "setup_tag": p.setup_tag,
                "nano_tag": p.nano_tag,
                "nano_dom_score": round(p.nano_dom_score, 2),
                "nano_spoof_flag": p.nano_spoof_flag,
                "nano_absorption_aligned": p.nano_absorption_aligned,
                "entry_price": str(p.entry_price),
                "mark_price": str(mark_p) if mark_p > ZERO else str(p.entry_price),
                "stop_loss": str(p.stop_loss),
                "take_profit": str(p.take_profit),
                "quantity": str(p.quantity),
                "unrealized_pnl_usd": str(u_pnl.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
                "latency_ms": p.latency_ms,
                "contra_mode": p.contra_mode,
            })
        open_pos_dict = open_positions_list[0] if open_positions_list else None

        return {
            "initial_equity_usd": str(self.initial_equity),
            "equity_usd": str(self.equity.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "realized_net_pnl_usd": str(net_realized.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "unrealized_pnl_usd": str(unrealized.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "max_drawdown_usd": str(self.max_drawdown_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "total_fees_usd": str(self.total_fees_usd.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            "total_slippage_usd": str(self.total_slippage_usd.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            "latency_ms": self.latency_ms,
            "fee_mode": self.fee_mode,
            "trades_count": len(trades),
            "win_rate_pct": round(wr, 2),
            "profit_factor": round(pf, 2),
            "open_position": open_pos_dict,
            "open_positions": open_positions_list,
            "pending_order": len(self.pending_orders) > 0,
            "pending_orders_count": len(self.pending_orders),
            "cluster_exposure": self._active_cluster_counts(),
            "reality_assessment": reality,
            "reality_assessment_contra_on": reality_contra_on,
            "reality_assessment_contra_off": reality_contra_off,
            "recent_trades": [asdict(t) for t in trades[:25]],
        }


class HvnLivePaperRunner:
    """
    Background Binance USD-M Futures public WebSocket feeder for PC paper trading.
    Subscribes to `<symbol>@aggTrade` and `<symbol>@depth20@100ms` (zero API keys, zero real orders).
    """

    WS_BASE = "wss://fstream.binance.com/stream"

    def __init__(
        self,
        engine: HvnAbsorptionEngine,
        broker: Optional[NearRealityPaperBroker] = None,
        record_capture: bool = False,
        max_capture_lines: int = 100000,
    ):
        self.engine = engine
        self.broker = broker or NearRealityPaperBroker()
        self.record_capture = record_capture
        self.max_capture_lines = max_capture_lines

        self._lock = threading.Lock()
        self._running = False
        self._connected = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ticks_received = 0
        self._depth_updates = 0
        self._last_tick_epoch = 0.0
        self._last_bids: List[Tuple[Decimal, Decimal]] = []
        self._last_asks: List[Tuple[Decimal, Decimal]] = []
        self._capture_lines_written = 0
        self._last_error: Optional[str] = None
        self._depth_heatmap_history: Deque[Dict[str, Any]] = deque(maxlen=48)
        self._last_heatmap_ms: int = 0
        self._last_capture_depth_ms: int = 0
        self._max_capture_bytes: int = 8 * 1024 * 1024  # 8 MB hard disk cap per symbol capture
        self._flow_buckets: Deque[Dict[str, Any]] = deque(maxlen=60)
        self._cum_delta_session: Decimal = ZERO
        self._size_tiers: Dict[str, Dict[str, Decimal]] = {
            "5+": {"buy": ZERO, "sell": ZERO},
            "1-5": {"buy": ZERO, "sell": ZERO},
            "0.25-1": {"buy": ZERO, "sell": ZERO},
            "0.05-0.25": {"buy": ZERO, "sell": ZERO},
            "<0.05": {"buy": ZERO, "sell": ZERO},
        }
        self.smc_evaluators: Dict[str, SmcAsymmetricRebelEvaluator] = {
            self.engine.cfg.symbol.upper(): SmcAsymmetricRebelEvaluator(symbol=self.engine.cfg.symbol.upper())
        }
        self.bar_provider = CachedHourlyBarProvider(ttl_sec=900, target_bars=950)
        self._last_smc_poll_epoch: float = 0.0
        self._miniticker_updates: int = 0

    @property
    def smc_evaluator(self) -> SmcAsymmetricRebelEvaluator:
        sym = self.engine.cfg.symbol.upper()
        ev = self.smc_evaluators.get(sym)
        if ev is None:
            ev = SmcAsymmetricRebelEvaluator(symbol=sym)
            self.smc_evaluators[sym] = ev
        return ev

    @smc_evaluator.setter
    def smc_evaluator(self, ev: SmcAsymmetricRebelEvaluator) -> None:
        self.smc_evaluators[ev.symbol.upper()] = ev

    def _active_basket_symbols(self) -> List[str]:
        focus = self.engine.cfg.symbol.upper()
        if not bool(getattr(self.engine.cfg, "use_smc_rebel_1h", False)):
            return [focus]
        raw = list(getattr(self.engine.cfg, "basket_symbols", DEFAULT_TRI_LENS_BASKET) or DEFAULT_TRI_LENS_BASKET)
        out: List[str] = []
        seen = set()
        for s in [focus] + raw:
            u = str(s).upper().strip()
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return out

    def _collect_nanoscope_meta(self, sym: str, direction: str) -> Dict[str, Any]:
        """Snapshot live Nanoscope L2 DOM + 15s absorption telemetry for empirical shadow tagging."""
        if sym.upper() != self.engine.cfg.symbol.upper():
            return {
                "nano_tag": "MINITICKER_BASKET",
                "dom_score": 0.0,
                "is_spoofed": False,
                "absorption_aligned": False,
            }
        snap = self.engine.get_telemetry_snapshot()
        wall = (snap.get("ladder") or {}).get("active_dom_wall") or {}
        abs_ev = snap.get("last_absorption") or {}
        dom_score = float(wall.get("dom_score", 0.0) or 0.0)
        is_spoofed = bool(wall.get("is_spoofed", False))
        abs_side = str(abs_ev.get("side", "") or "").upper()
        abs_aligned = bool(abs_ev.get("is_triggered", False)) and abs_side == direction.upper()
        if is_spoofed:
            tag = "NANO_SPOOF_SEEN"
        elif abs_aligned and dom_score >= 0.60:
            tag = "NANO_CONFIRMED"
        elif dom_score >= 0.60:
            tag = "NANO_WALL_OK"
        else:
            tag = "NANO_NEUTRAL"
        return {
            "nano_tag": tag,
            "dom_score": round(dom_score, 3),
            "is_spoofed": is_spoofed,
            "absorption_aligned": abs_aligned,
        }

    def process_miniticker_payload(self, symbol: str, price: Decimal, timestamp_ms: int) -> Optional[ClosedPaperTrade]:
        """Process lightweight 1s @miniTicker mark update for non-chart basket symbols (real-time SL/TP)."""
        if price <= ZERO:
            return None
        sym = symbol.upper()
        with self._lock:
            prev_px = self.broker.last_mark_prices.get(sym, ZERO)
            if prev_px > ZERO and abs(price - prev_px) / prev_px > Decimal("0.20"):
                return None
            self._miniticker_updates += 1
            closed = self.broker.on_market_update(
                price=price,
                timestamp_ms=timestamp_ms,
                top_bids=[],
                top_asks=[],
                symbol=sym,
            )
            if closed is not None:
                self.engine._log_audit(
                    timestamp_ms,
                    "INFO",
                    f"[{sym}] Paper {closed.exit_reason} ({closed.direction}/{closed.setup_tag}): "
                    f"net ${closed.net_pnl_usd} (fees ${closed.fees_usd})",
                )
            return closed

    @property
    def capture_path(self) -> str:
        return os.path.join(DATA_DIR, f"hvn_capture_{self.engine.cfg.symbol.upper()}.jsonl")

    def process_depth_payload(self, bids_raw: List[Any], asks_raw: List[Any], timestamp_ms: int) -> None:
        bids = [(Decimal(str(p)), Decimal(str(q))) for p, q in bids_raw[:20]]
        asks = [(Decimal(str(p)), Decimal(str(q))) for p, q in asks_raw[:20]]
        with self._lock:
            self._last_bids = bids
            self._last_asks = asks
            self._depth_updates += 1
            self.engine.on_depth(bids, asks, timestamp_ms)
            if bids and asks and (timestamp_ms - self._last_heatmap_ms >= 400 or not self._depth_heatmap_history):
                mid = (bids[0][0] + asks[0][0]) / Decimal("2")
                self._depth_heatmap_history.append({
                    "ts_ms": timestamp_ms,
                    "mid_price": str(mid),
                    "bids": [[str(p), str(q)] for p, q in bids[:20]],
                    "asks": [[str(p), str(q)] for p, q in asks[:20]],
                })
                self._last_heatmap_ms = timestamp_ms
            if self.record_capture and self._capture_lines_written < self.max_capture_lines:
                if timestamp_ms - self._last_capture_depth_ms >= 500:
                    self._last_capture_depth_ms = timestamp_ms
                    self._append_capture({
                        "type": "depth",
                        "ts": timestamp_ms,
                        "bids": [[str(p), str(q)] for p, q in bids[:10]],
                        "asks": [[str(p), str(q)] for p, q in asks[:10]],
                    })

    def _record_flow_tick(self, trade: AggTradeEvent) -> None:
        sec_bucket = (trade.timestamp_ms // 5000) * 5000  # 5-second footprint buckets
        buy_q = ZERO if trade.is_buyer_maker else trade.quantity
        sell_q = trade.quantity if trade.is_buyer_maker else ZERO
        self._cum_delta_session += buy_q - sell_q

        if self._flow_buckets and self._flow_buckets[-1]["ts_ms"] == sec_bucket:
            b = self._flow_buckets[-1]
            b["buy_vol"] = str(Decimal(b["buy_vol"]) + buy_q)
            b["sell_vol"] = str(Decimal(b["sell_vol"]) + sell_q)
            b["delta"] = str(Decimal(b["delta"]) + (buy_q - sell_q))
            b["cum_delta"] = str(self._cum_delta_session)
            b["close_price"] = str(trade.price)
            b["trades"] += 1
        else:
            self._flow_buckets.append({
                "ts_ms": sec_bucket,
                "buy_vol": str(buy_q),
                "sell_vol": str(sell_q),
                "delta": str(buy_q - sell_q),
                "cum_delta": str(self._cum_delta_session),
                "close_price": str(trade.price),
                "trades": 1,
            })

        q = trade.quantity
        tier = (
            "5+" if q >= Decimal("5")
            else "1-5" if q >= Decimal("1")
            else "0.25-1" if q >= Decimal("0.25")
            else "0.05-0.25" if q >= Decimal("0.05")
            else "<0.05"
        )
        side_key = "sell" if trade.is_buyer_maker else "buy"
        self._size_tiers[tier][side_key] += q

    def process_trade_payload(self, trade: AggTradeEvent) -> Optional[TradeSignal]:
        if trade.price <= ZERO or trade.quantity <= ZERO:
            return None
        with self._lock:
            sym = self.engine.cfg.symbol.upper()
            prev_px = self.broker.last_mark_prices.get(sym, ZERO)
            if prev_px > ZERO:
                pct_jump = abs(trade.price - prev_px) / prev_px
                if pct_jump > Decimal("0.20"):
                    return None
            self._ticks_received += 1
            self._last_tick_epoch = time.time()
            self._record_flow_tick(trade)

            closed = self.broker.on_market_update(
                price=trade.price,
                timestamp_ms=trade.timestamp_ms,
                top_bids=self._last_bids,
                top_asks=self._last_asks,
                symbol=sym,
            )
            if closed is not None:
                self.engine.set_in_position(sym in self.broker.open_positions)
                self.engine._log_audit(
                    trade.timestamp_ms,
                    "INFO",
                    f"[{sym}] Paper {closed.exit_reason} ({closed.direction}): net ${closed.net_pnl_usd} (fees ${closed.fees_usd})",
                )

            self.engine.set_in_position(sym in self.broker.open_positions)
            # Tri-Lens v3.0: short-circuit wasteful tick-level 50-bin HVN rebuild & phantom 15s scalps.
            # Keep only lightweight Nanoscope footprint/DOM tracking alive for execution shadow tagging.
            if bool(getattr(self.engine.cfg, "use_smc_rebel_1h", False)):
                self.engine.last_price = trade.price
                self.engine.last_timestamp_ms = trade.timestamp_ms
                self.engine.absorption_trigger.ingest_trade(trade)
                sig = None
            else:
                sig = self.engine.on_trade(trade)
                if sig is not None:
                    self.broker.submit_signal(
                        sig,
                        self.engine.cfg.max_risk_per_trade_pct,
                        contra_mode=bool(getattr(self.engine.cfg, "contra_mode", False)),
                    )

            if self.record_capture and self._capture_lines_written < self.max_capture_lines:
                self._append_capture({
                    "type": "trade",
                    "id": trade.trade_id,
                    "ts": trade.timestamp_ms,
                    "p": str(trade.price),
                    "q": str(trade.quantity),
                    "m": trade.is_buyer_maker,
                })
            return sig

    def _append_capture(self, obj: Dict[str, Any]) -> None:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            if os.path.exists(self.capture_path) and os.path.getsize(self.capture_path) >= self._max_capture_bytes:
                return
            with open(self.capture_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(obj) + "\n")
            self._capture_lines_written += 1
        except Exception as err:
            logger.debug("Capture write skipped: %s", err)

    def refresh_and_evaluate_smc(self) -> Optional[TradeSignal]:
        """
        Refresh 15m-cached 1h bars across the active cluster-safe basket via shared_market_cache
        and evaluate Tri-Lens Macro+Micro signals with Nanoscope shadow tagging.
        """
        symbols = self._active_basket_symbols()
        bars_by_sym: Dict[str, List[Any]] = {}
        for sym in symbols:
            bars = self.bar_provider.get_closed_bars(sym)
            if bars:
                bars_by_sym[sym] = bars

        if not bars_by_sym:
            return None

        now_ms = int(time.time() * 1000)
        cutoff_24h = now_ms - 86_400_000
        triggered_sig: Optional[TradeSignal] = None

        with self._lock:
            daily_net = sum(
                (Decimal(t.net_pnl_usd) for t in self.broker.closed_trades if t.closed_ts_ms >= cutoff_24h),
                ZERO,
            )
            init_eq = self.broker.initial_equity if self.broker.initial_equity > ZERO else Decimal("1000")
            daily_pnl_pct = (daily_net / init_eq) * Decimal("100")
            peak_eq = self.broker.peak_equity if self.broker.peak_equity > ZERO else init_eq
            max_dd_pct = (self.broker.max_drawdown_usd / peak_eq) * Decimal("100")
            is_enabled = bool(self.engine.cfg.enabled)
            use_smc = bool(getattr(self.engine.cfg, "use_smc_rebel_1h", False))
            is_contra = bool(getattr(self.engine.cfg, "contra_mode", False))
            max_conc = int(getattr(self.engine.cfg, "max_concurrent_positions", 2) or 2)
            max_cluster = int(getattr(self.engine.cfg, "max_per_cluster_positions", 1) or 1)

            for sym in symbols:
                bars = bars_by_sym.get(sym)
                if not bars:
                    continue
                ev = self.smc_evaluators.get(sym)
                if ev is None:
                    ev = SmcAsymmetricRebelEvaluator(symbol=sym)
                    self.smc_evaluators[sym] = ev

                mark_px = self.broker.last_mark_prices.get(sym, ZERO)
                if mark_px <= ZERO:
                    mark_px = bars[-1].close
                sig, snap = ev.evaluate_closed_bars(
                    bars=bars,
                    entry_price_override=mark_px,
                    contra_mode=is_contra,
                    daily_pnl_pct=daily_pnl_pct,
                    max_drawdown_pct=max_dd_pct,
                )
                if snap.circuit_breaker_tripped:
                    if sym == self.engine.cfg.symbol.upper():
                        self.engine._log_audit(now_ms, "PAUSED", f"[TRI_LENS] {snap.circuit_breaker_reason}")
                    continue

                if sig is not None and is_enabled and use_smc:
                    nano_meta = self._collect_nanoscope_meta(sym, sig.direction)
                    submitted = self.broker.submit_signal(
                        sig,
                        self.engine.cfg.max_risk_per_trade_pct,
                        contra_mode=is_contra,
                        max_leverage_cap=Decimal("3"),
                        max_concurrent_positions=max_conc,
                        max_per_cluster_positions=max_cluster,
                        nano_meta=nano_meta,
                    )
                    if submitted is not None:
                        self.engine.last_signal = sig
                        self.engine._log_audit(
                            now_ms,
                            "TRIGGERED",
                            f"[{sym}/{submitted.cluster}] {sig.rationale} | Nano={nano_meta['nano_tag']}",
                            sig.to_dict(),
                        )
                        if triggered_sig is None:
                            triggered_sig = sig
                    else:
                        self.engine._log_audit(
                            now_ms,
                            "SKIPPED",
                            f"[{sym}] Signal gated by cluster/concurrency cap ({get_symbol_cluster(sym)} active)",
                        )
        return triggered_sig

    async def _ws_loop(self) -> None:
        assert websockets is not None
        delay = 1.0
        while self._running:
            sym_low = self.engine.cfg.symbol.lower()
            basket = self._active_basket_symbols()
            streams = [f"{sym_low}@trade", f"{sym_low}@depth20@100ms"]
            for b_sym in basket:
                b_low = b_sym.lower()
                if b_low != sym_low:
                    streams.append(f"{b_low}@trade")
            stream_sig = (sym_low, tuple(basket))
            url = f"{self.WS_BASE}?streams={'/'.join(streams)}"
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=10) as ws:
                    self._connected = True
                    self._last_error = None
                    delay = 1.0
                    logger.info(
                        "[HVN PAPER] Connected to Binance public WS: focus=%s basket=%s",
                        sym_low.upper(),
                        ",".join(basket),
                    )
                    self._last_smc_poll_epoch = 0.0
                    while self._running:
                        if (self.engine.cfg.symbol.lower(), tuple(self._active_basket_symbols())) != stream_sig:
                            break
                        now_ep = time.time()
                        if now_ep - self._last_smc_poll_epoch >= 60.0:
                            self._last_smc_poll_epoch = now_ep
                            try:
                                await asyncio.to_thread(self.refresh_and_evaluate_smc)
                            except Exception as smc_err:
                                logger.debug("[SMC_REBEL] eval notice: %s", smc_err)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        stream = msg.get("stream", "")
                        data = msg.get("data", {})
                        if stream.endswith("@trade") or stream.endswith("@aggTrade"):
                            st_sym = str(data.get("s") or stream.split("@")[0]).upper()
                            px_val = Decimal(str(data.get("p", "0")))
                            ts_val = int(data.get("T", int(time.time() * 1000)))
                            if st_sym == sym_low.upper():
                                trade = AggTradeEvent(
                                    trade_id=int(data.get("t", data.get("a", 0))),
                                    price=px_val,
                                    quantity=Decimal(str(data.get("q", "0"))),
                                    is_buyer_maker=bool(data.get("m", False)),
                                    timestamp_ms=ts_val,
                                )
                                self.process_trade_payload(trade)
                            else:
                                self.process_miniticker_payload(st_sym, px_val, ts_val)
                        elif "@depth" in stream:
                            self.process_depth_payload(
                                data.get("b", []),
                                data.get("a", []),
                                int(data.get("E", int(time.time() * 1000))),
                            )
                        elif stream.endswith("@miniTicker"):
                            mt_sym = str(data.get("s") or stream.split("@")[0]).upper()
                            mt_px = Decimal(str(data.get("c", "0")))
                            mt_ts = int(data.get("E", int(time.time() * 1000)))
                            self.process_miniticker_payload(mt_sym, mt_px, mt_ts)
            except Exception as err:
                self._connected = False
                self._last_error = str(err)
                logger.warning("[HVN PAPER] WS loop notice (reconnecting in %.1fs): %s", delay, err)
                if not self._running:
                    break
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 1.5)

    def start(self, latency_ms: Optional[int] = None, fee_mode: Optional[str] = None, record_capture: Optional[bool] = None) -> None:
        if latency_ms is not None:
            self.broker.latency_ms = max(0, int(latency_ms))
        if fee_mode is not None:
            self.broker.fee_mode = fee_mode.upper()
        if record_capture is not None:
            self.record_capture = bool(record_capture)

        if websockets is None:
            self._last_error = "websockets library not installed"
            return
        if self._running:
            return
        self._running = True

        def _run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._ws_loop())

        self._thread = threading.Thread(target=_run, name="HvnLivePaperThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._connected = False
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def emergency_flatten(self, symbol: Optional[str] = None) -> Optional[ClosedPaperTrade]:
        with self._lock:
            closed = self.broker.emergency_flatten(int(time.time() * 1000), symbol=symbol)
            self.engine.set_in_position(self.engine.cfg.symbol.upper() in self.broker.open_positions)
            return closed

    def reset_paper_session(self, archive_legacy: bool = True) -> None:
        with self._lock:
            self.broker.reset_session(archive_legacy=archive_legacy)
            self.engine.set_in_position(False)
            self.engine._log_audit(int(time.time() * 1000), "INFO", "[TRI_LENS] Paper session reset to clean $1000.00 ledger")

    def get_chart_overlay(self) -> Dict[str, Any]:
        """Return live POC/VAH/VAL profile, L2 heatmap frames, footprint flow & active bracket."""
        with self._lock:
            snap = self.engine.get_telemetry_snapshot()
            use_smc = bool(getattr(self.engine.cfg, "use_smc_rebel_1h", False))
            focus_sym = self.engine.cfg.symbol.upper()
            smc_snap = self.smc_evaluator.last_snapshot
            if use_smc and smc_snap.bars_loaded >= 805:
                profile = {
                    "poc": smc_snap.poc_72h,
                    "vah": smc_snap.vah_72h,
                    "val": smc_snap.val_72h,
                    "source": "TRI_LENS_72H_VA",
                    "bins": [],
                }
            else:
                profile = self.engine.hvn_detector.compute_profile_overlay()
            broker_summary = self.broker.get_summary()
            focus_pos = next((p for p in broker_summary.get("open_positions", []) if p.get("symbol") == focus_sym), None)

            total_buy = sum((v["buy"] for v in self._size_tiers.values()), ZERO)
            total_sell = sum((v["sell"] for v in self._size_tiers.values()), ZERO)
            tier_rows: List[Dict[str, Any]] = []
            for label in ("5+", "1-5", "0.25-1", "0.05-0.25", "<0.05"):
                b_val = self._size_tiers[label]["buy"]
                s_val = self._size_tiers[label]["sell"]
                tier_rows.append({
                    "tier": label,
                    "buy_pct": round(float(b_val / total_buy * Decimal("100")), 1) if total_buy > ZERO else 0.0,
                    "sell_pct": round(float(s_val / total_sell * Decimal("100")), 1) if total_sell > ZERO else 0.0,
                })

            return {
                "running": self._running,
                "connected": self._connected,
                "symbol": focus_sym,
                "contra_mode": bool(getattr(self.engine.cfg, "contra_mode", False)),
                "tri_lens_mode": use_smc,
                "state": (smc_snap.regime if use_smc else snap["state"]),
                "last_price": str(self.broker.last_mark_prices.get(focus_sym, ZERO) or snap["last_price"]),
                "timestamp_ms": snap["last_timestamp_ms"],
                "ticks_received": self._ticks_received,
                "depth_updates": self._depth_updates,
                "readiness": snap["readiness"],
                "profile": profile,
                "hvns": snap["ladder"]["all_hvns"] if not use_smc else [],
                "dom": {
                    "median_depth": str(self.engine.dom_guard.current_median_depth()),
                    "top_bids": [[str(p), str(q)] for p, q in self._last_bids[:20]],
                    "top_asks": [[str(p), str(q)] for p, q in self._last_asks[:20]],
                    "active_wall": snap["ladder"]["active_dom_wall"],
                },
                "last_absorption": snap["last_absorption"],
                # Never display phantom 15s micro-plans when Tri-Lens 1h engine is active
                "active_bracket": focus_pos if use_smc else (broker_summary.get("open_position") or snap["ladder"]["last_signal"]),
                "heatmap_history": list(self._depth_heatmap_history),
                "flow_history": list(self._flow_buckets),
                "flow_totals": {
                    "total_buy": str(total_buy.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                    "total_sell": str(total_sell.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                    "cum_delta": str(self._cum_delta_session.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                    "tiers": tier_rows,
                },
            }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            use_smc = bool(getattr(self.engine.cfg, "use_smc_rebel_1h", False))
            focus_sym = self.engine.cfg.symbol.upper()
            basket = self._active_basket_symbols()
            radar: List[Dict[str, Any]] = []
            for sym in basket:
                ev = self.smc_evaluators.get(sym)
                sd = ev.last_snapshot.to_dict() if ev is not None else SmcAsymmetricRebelEvaluator(symbol=sym).last_snapshot.to_dict()
                live_px = self.broker.last_mark_prices.get(sym, ZERO)
                if live_px > ZERO:
                    sd["last_price"] = str(live_px)
                pos = self.broker.open_positions.get(sym)
                if pos is not None:
                    u_pnl = pos.unrealized_pnl(live_px if live_px > ZERO else pos.entry_price)
                    sd["position_state"] = f"OPEN {pos.direction} (${u_pnl:+.2f})"
                elif sym in self.broker.pending_orders:
                    sd["position_state"] = "PENDING_BBO"
                else:
                    sd["position_state"] = "FLAT"
                sd["is_focused"] = (sym == focus_sym)
                radar.append(sd)

            eng_snap = self.engine.get_telemetry_snapshot()
            wall = (eng_snap.get("ladder") or {}).get("active_dom_wall") or {}
            abs_ev = eng_snap.get("last_absorption") or {}
            dom_score = float(wall.get("dom_score", 0.0) or 0.0)
            is_spoofed = bool(wall.get("is_spoofed", False))
            nanoscope = {
                "mode": "SHADOW_TAGGER_BBO" if use_smc else "LEGACY_STANDALONE",
                "status_label": (
                    "SPOOF ALERT" if is_spoofed
                    else "WALL CONFIRMED" if dom_score >= 0.60
                    else "STANDBY (SHADOW BBO)"
                ),
                "dom_score": round(dom_score, 2),
                "is_spoofed": is_spoofed,
                "active_wall_side": wall.get("side", "NONE"),
                "active_wall_price": wall.get("price", "0"),
                "cum_delta_15s": str(abs_ev.get("cumulative_delta", "0")),
                "absorption_triggered": bool(abs_ev.get("is_triggered", False)),
                "absorption_side": abs_ev.get("side", "NONE"),
            }

            return {
                "running": self._running,
                "connected": self._connected,
                "pc_paper_only": True,
                "tri_lens_mode": use_smc,
                "stream_depth": "@depth20@100ms + 5-Sym @trade",
                "ticks_received": self._ticks_received,
                "depth_updates": self._depth_updates,
                "miniticker_updates": self._miniticker_updates,
                "record_capture": self.record_capture,
                "capture_lines": self._capture_lines_written,
                "capture_exists": os.path.exists(self.capture_path),
                "last_error": self._last_error,
                "smc_rebel": self.smc_evaluator.last_snapshot.to_dict(),
                "basket_radar": radar,
                "shadow_watchlist": list(SHADOW_WATCHLIST),
                "nanoscope_status": nanoscope,
                "api_backoff": get_binance_backoff_status(),
                "broker": self.broker.get_summary(active_contra_mode=bool(getattr(self.engine.cfg, "contra_mode", False))),
            }
