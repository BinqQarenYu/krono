"""
src/quant/strategies/hvn_absorption/validator.py — Scientific Validation & Ablation Engine.

Implements:
- 70% In-Sample / 15% Out-of-Sample / 15% Walk-Forward chronological split
- 3-way ablation matrix:
    (a) Pure Rules
    (b) Rules + Anti-Spoofing
    (c) Rules + Anti-Spoofing + Regime/ONNX Filter
- Realistic maker/taker fee drag + 5ms / 25ms / 50ms latency slippage penalties
- Acceptance gate: Out-of-Sample Sharpe >= 1.2 and Profit Factor >= 1.3
"""

from dataclasses import dataclass, replace
from decimal import Decimal
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.engine import HvnAbsorptionEngine
from src.quant.strategies.hvn_absorption.models import TradeSignal


@dataclass(frozen=True)
class TickBarEvent:
    """Chronological market microstructure event for backtest replay."""

    trade: AggTradeEvent
    top_bids: List[Tuple[Decimal, Decimal]]
    top_asks: List[Tuple[Decimal, Decimal]]


@dataclass(frozen=True)
class BacktestMetrics:
    """Empirical performance metrics for a split & ablation configuration."""

    label: str
    split_name: str
    latency_ms: int
    trades: int
    win_rate_pct: float
    profit_factor: float
    sharpe_ratio: float
    net_pnl_pct: float
    max_drawdown_pct: float
    accepted: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "split_name": self.split_name,
            "latency_ms": self.latency_ms,
            "trades": self.trades,
            "win_rate_pct": round(self.win_rate_pct, 2),
            "profit_factor": round(self.profit_factor, 2),
            "sharpe_ratio": round(self.sharpe_ratio, 2),
            "net_pnl_pct": round(self.net_pnl_pct, 3),
            "max_drawdown_pct": round(self.max_drawdown_pct, 3),
            "accepted": self.accepted,
        }


def split_events_chronologically(
    events: Sequence[TickBarEvent],
) -> Tuple[List[TickBarEvent], List[TickBarEvent], List[TickBarEvent]]:
    """Split chronological event stream into 70% In-Sample, 15% Out-of-Sample, 15% Walk-Forward."""
    n = len(events)
    if n < 20:
        raise ValueError(f"Need at least 20 events for 70/15/15 split; got {n}")
    is_end = int(n * 0.70)
    oos_end = int(n * 0.85)
    return list(events[:is_end]), list(events[is_end:oos_end]), list(events[oos_end:])


def _simulate_signal_outcome(
    signal: TradeSignal,
    future_events: Sequence[TickBarEvent],
    latency_ms: int,
    round_trip_fee_pct: float,
) -> float:
    """
    Simulate trade outcome starting after `latency_ms` delay using strict future prices
    (zero lookahead). Returns net percentage return after fees & latency slippage.
    """
    exec_start_ms = signal.timestamp_ms + latency_ms
    entry_price: Optional[Decimal] = None
    for ev in future_events:
        if ev.trade.timestamp_ms >= exec_start_ms:
            entry_price = ev.trade.price
            break

    if entry_price is None or entry_price <= Decimal("0"):
        return 0.0

    # Latency slippage penalty proportional to fill delay
    latency_slip = Decimal(str(latency_ms)) * Decimal("0.000002")
    if signal.direction == "LONG":
        fill_price = entry_price * (Decimal("1") + latency_slip)
    else:
        fill_price = entry_price * (Decimal("1") - latency_slip)

    exit_price = future_events[-1].trade.price
    for ev in future_events:
        if ev.trade.timestamp_ms < exec_start_ms:
            continue
        px = ev.trade.price
        if signal.direction == "LONG":
            if px <= signal.stop_loss:
                exit_price = signal.stop_loss
                break
            if px >= signal.take_profit:
                exit_price = signal.take_profit
                break
        else:
            if px >= signal.stop_loss:
                exit_price = signal.stop_loss
                break
            if px <= signal.take_profit:
                exit_price = signal.take_profit
                break

    if signal.direction == "LONG":
        gross_ret = float((exit_price - fill_price) / fill_price)
    else:
        gross_ret = float((fill_price - exit_price) / fill_price)

    return gross_ret - round_trip_fee_pct


def evaluate_ablation_slice(
    events: Sequence[TickBarEvent],
    config: HvnAbsorptionConfig,
    label: str,
    split_name: str,
    latency_ms: int = 25,
    round_trip_fee_pct: float = 0.0007,
) -> BacktestMetrics:
    """Replay events through a fresh engine instance and compute Sharpe, PF, WR, and DD."""
    engine = HvnAbsorptionEngine(config=config)
    returns: List[float] = []
    cooldown_idx = -1

    for idx, ev in enumerate(events):
        engine.on_depth(ev.top_bids, ev.top_asks, ev.trade.timestamp_ms)
        sig = engine.on_trade(ev.trade)
        if sig is not None and idx > cooldown_idx and idx + 1 < len(events):
            net_ret = _simulate_signal_outcome(
                sig,
                events[idx + 1:],
                latency_ms=latency_ms,
                round_trip_fee_pct=round_trip_fee_pct,
            )
            returns.append(net_ret)
            cooldown_idx = idx + 10

    n_trades = len(returns)
    if n_trades == 0:
        return BacktestMetrics(
            label=label,
            split_name=split_name,
            latency_ms=latency_ms,
            trades=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            sharpe_ratio=0.0,
            net_pnl_pct=0.0,
            max_drawdown_pct=0.0,
            accepted=False,
        )

    wins = [r for r in returns if r > 0]
    losses = [abs(r) for r in returns if r < 0]
    win_rate = (len(wins) / n_trades) * 100.0
    gross_win = sum(wins)
    gross_loss = sum(losses)
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (10.0 if gross_win > 0 else 0.0)

    mean_r = sum(returns) / n_trades
    var_r = sum((r - mean_r) ** 2 for r in returns) / max(1, n_trades - 1) if n_trades > 1 else 0.0
    std_r = math.sqrt(var_r)
    sharpe = (mean_r / (std_r + 1e-9)) * math.sqrt(max(n_trades, 1)) if std_r > 0 else (2.0 if mean_r > 0 else 0.0)

    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        equity *= (1.0 + r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > max_dd:
            max_dd = dd

    accepted = sharpe >= 1.2 and pf >= 1.3
    return BacktestMetrics(
        label=label,
        split_name=split_name,
        latency_ms=latency_ms,
        trades=n_trades,
        win_rate_pct=win_rate,
        profit_factor=pf,
        sharpe_ratio=sharpe,
        net_pnl_pct=(equity - 1.0) * 100.0,
        max_drawdown_pct=max_dd * 100.0,
        accepted=accepted,
    )


def run_ablation_suite(
    events: Sequence[TickBarEvent],
    base_config: HvnAbsorptionConfig,
    latencies_ms: Sequence[int] = (5, 25, 50),
) -> Dict[str, Any]:
    """
    Execute the complete 70/15/15 split & 3-way ablation benchmark across latency penalties.
    """
    in_sample, oos, walk_forward = split_events_chronologically(events)
    variants = [
        (
            "Pure Rules",
            replace(base_config, enable_anti_spoofing=False, enable_regime_filter=False, enable_onnx_scorer=False),
        ),
        (
            "Rules + Anti-Spoofing",
            replace(base_config, enable_anti_spoofing=True, enable_regime_filter=False, enable_onnx_scorer=False),
        ),
        (
            "Rules + Anti-Spoof + Regime/ONNX",
            replace(base_config, enable_anti_spoofing=True, enable_regime_filter=True, enable_onnx_scorer=True),
        ),
    ]

    results: List[Dict[str, Any]] = []
    for label, cfg in variants:
        for split_name, slice_events in (("In-Sample (70%)", in_sample), ("Out-of-Sample (15%)", oos), ("Walk-Forward (15%)", walk_forward)):
            for lat in latencies_ms:
                metrics = evaluate_ablation_slice(
                    slice_events,
                    cfg,
                    label=label,
                    split_name=split_name,
                    latency_ms=lat,
                )
                results.append(metrics.to_dict())

    oos_final = [
        r for r in results
        if r["label"] == "Rules + Anti-Spoof + Regime/ONNX" and r["split_name"] == "Out-of-Sample (15%)" and r["latency_ms"] == 25
    ]
    passed_gate = bool(oos_final and oos_final[0]["accepted"])
    return {
        "split_sizes": {
            "in_sample": len(in_sample),
            "out_of_sample": len(oos),
            "walk_forward": len(walk_forward),
        },
        "acceptance_criteria": {"min_oos_sharpe": 1.2, "min_oos_profit_factor": 1.3},
        "passed_gate": passed_gate,
        "matrix": results,
    }
