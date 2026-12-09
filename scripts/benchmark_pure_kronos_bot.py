"""
scripts/benchmark_pure_kronos_bot.py — Phase 2 Causal Walk-Forward Profitability Benchmark.

Compares Pure Kronos-AI modes (kronos-mini, kronos-small, two_stage) on real historical
Binance USD-M Futures 1h closed candles with:
- Zero lookahead (strictly df.iloc[t-ctx : t+1] before decision bar t)
- Conservative same-bar SL-first tie-breaking
- Exact Decimal fees (Maker 0.02% / Taker 0.05%), slippage, and historical 8h funding drag
- Breakeven SL trail at +1.0R and explicit Horizon H time-stop
- Brier Calibration Score (predicted P_TP vs realized TP hit rate)
- Per-regime split (First Half vs Second Half) & real CPU latency telemetry
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, WORKSPACE_ROOT)

from src.quant.kronos_ai_bot.distribution_engine import KronosModelRegistry, PureKronosEngine
from src.quant.kronos_ai_bot.market_data import IsolatedBinanceFuturesFeed
from src.quant.kronos_ai_bot.models import (
    DEFAULT_BOT_WATCHLIST,
    HygieneStatus,
    KronosBotConfig,
    ONE,
    Q4,
    Q6,
    ZERO,
    d,
    q_dec,
)


@dataclass
class SimulatedTrade:
    symbol: str
    direction: str
    entry_time: str
    exit_time: str
    entry_price: str
    stop_loss: str
    take_profit: str
    exit_price: str
    exit_reason: str  # "TP" | "SL" | "BREAKEVEN_SL" | "HORIZON_TIMEOUT"
    bars_held: int
    p_dir: str
    p_tp_predicted: str
    ev_net_predicted_pct: str
    realized_gross_pct: str
    realized_cost_pct: str
    realized_net_pct: str
    pnl_usd: str
    equity_after_usd: str
    regime_half: int  # 1 or 2


def _nearest_funding(funding_map: Dict[int, Decimal], ts_ms: int) -> Decimal:
    if not funding_map:
        return Decimal("0.0001")
    keys = [k for k in funding_map.keys() if k <= ts_ms]
    if not keys:
        return Decimal("0.0001")
    return funding_map[max(keys)]


def simulate_real_trade(
    df: pd.DataFrame,
    entry_idx: int,
    direction: str,
    entry_price: Decimal,
    stop_loss: Decimal,
    take_profit: Decimal,
    horizon_bars: int,
    cfg: KronosBotConfig,
    funding_rate_8h: Decimal,
    equity_usd: Decimal,
) -> Tuple[str, Decimal, Decimal, Decimal, Decimal, Decimal, int]:
    """
    Replay a trade causally on real candles df.iloc[entry_idx + 1 : entry_idx + 1 + horizon_bars].
    Returns (exit_reason, exit_price, gross_pct, cost_pct, net_pct, pnl_usd, bars_held).
    """
    risk_dist = abs(entry_price - stop_loss) / entry_price
    if risk_dist <= ZERO:
        return "ERROR", entry_price, ZERO, ZERO, ZERO, ZERO, 0

    # Position sizing strictly in Decimal (AGENTS.md Invariant #1)
    risk_budget_usd = equity_usd * cfg.risk_per_trade_ratio
    notional_by_risk = risk_budget_usd / risk_dist
    max_notional_by_lev = equity_usd * Decimal(cfg.max_leverage)
    notional_usd = min(notional_by_risk, max_notional_by_lev)

    current_sl = stop_loss
    be_triggered = False
    r_distance = abs(entry_price - stop_loss)
    be_trigger_price = (
        entry_price + r_distance * cfg.breakeven_trigger_r
        if direction == "LONG"
        else entry_price - r_distance * cfg.breakeven_trigger_r
    )
    be_sl_price = (
        entry_price * (ONE + cfg.maker_fee_rate * Decimal("3"))
        if direction == "LONG"
        else entry_price * (ONE - cfg.maker_fee_rate * Decimal("3"))
    )

    exit_reason = "HORIZON_TIMEOUT"
    exit_price = d(str(df["close"].iloc[min(len(df) - 1, entry_idx + horizon_bars)]))
    bars_held = min(horizon_bars, len(df) - 1 - entry_idx)

    for step in range(1, bars_held + 1):
        row = df.iloc[entry_idx + step]
        hi = d(str(row["high"]))
        lo = d(str(row["low"]))

        if direction == "LONG":
            hit_sl = lo <= current_sl
            hit_tp = hi >= take_profit
        else:
            hit_sl = hi >= current_sl
            hit_tp = lo <= take_profit

        # Conservative same-bar tie-break: SL executes first
        if hit_sl:
            exit_reason = "BREAKEVEN_SL" if be_triggered else "SL"
            exit_price = current_sl
            bars_held = step
            break
        if hit_tp:
            exit_reason = "TP"
            exit_price = take_profit
            bars_held = step
            break

        # Check breakeven trigger after bar completes (causal for next bar)
        if not be_triggered:
            if (direction == "LONG" and hi >= be_trigger_price) or (direction == "SHORT" and lo <= be_trigger_price):
                be_triggered = True
                current_sl = be_sl_price

    gross_pct = (
        (exit_price - entry_price) / entry_price
        if direction == "LONG"
        else (entry_price - exit_price) / entry_price
    )

    # Exact fee + slippage + funding cost model
    funding_periods = Decimal(bars_held) / Decimal("8")
    signed_funding = funding_rate_8h * funding_periods if direction == "LONG" else (-funding_rate_8h * funding_periods)
    funding_cost = max(ZERO, signed_funding)

    if exit_reason == "TP":
        cost_pct = (cfg.maker_fee_rate * Decimal("2")) + cfg.est_slippage_rate + funding_cost
    else:
        cost_pct = cfg.maker_fee_rate + cfg.taker_fee_rate + (cfg.est_slippage_rate * Decimal("2")) + funding_cost

    net_pct = gross_pct - cost_pct
    pnl_usd = (notional_usd * net_pct).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return exit_reason, exit_price, q_dec(gross_pct, Q6), q_dec(cost_pct, Q6), q_dec(net_pct, Q6), pnl_usd, bars_held


def run_mode_benchmark(
    mode: str,
    candles_by_sym: Dict[str, pd.DataFrame],
    funding_by_sym: Dict[str, Dict[int, Decimal]],
    registry: KronosModelRegistry,
    cfg: KronosBotConfig,
    eval_bars: int = 720,
    stride_bars: int = 6,
    initial_equity: Decimal = Decimal("200.00"),
) -> Dict:
    """Run causal walk-forward replay for a single Pure Kronos model mode."""
    mode_cfg = KronosBotConfig(**{**cfg.__dict__, "model_mode": mode})
    engine = PureKronosEngine(registry=registry, config=mode_cfg)

    # Align common length across all symbols
    min_bars = min(len(df) for df in candles_by_sym.values())
    req_ctx = max(mode_cfg.mini_context_bars, mode_cfg.small_context_bars)
    start_idx = max(req_ctx, min_bars - eval_bars)
    end_idx = min_bars - mode_cfg.horizon_bars - 1
    midpoint = start_idx + (end_idx - start_idx) // 2

    equity = initial_equity
    peak_equity = initial_equity
    max_dd_pct = ZERO
    trades: List[SimulatedTrade] = []
    cycle_latencies_ms: List[int] = []
    cycles_run = 0
    veto_counts: Dict[str, int] = {}

    t = start_idx
    while t <= end_idx:
        cycles_run += 1
        slices: Dict[str, pd.DataFrame] = {}
        hyg_map: Dict[str, HygieneStatus] = {}

        for sym, df in candles_by_sym.items():
            # STRICT CAUSAL SLICE: only bars <= t
            sub = df.iloc[max(0, t - req_ctx + 1) : t + 1].copy()
            slices[sym] = sub
            ts_ms = int(sub["open_time_ms"].iloc[-1]) if "open_time_ms" in sub.columns else 0
            fund = _nearest_funding(funding_by_sym.get(sym, {}), ts_ms)
            hyg_map[sym] = HygieneStatus(
                symbol=sym,
                passed=True,
                reason="OK",
                spread_bps=Decimal("1.5"),
                turnover_24h_usd=Decimal("100000000"),
                funding_rate_8h=fund,
            )

        t0 = time.perf_counter()
        ranked = engine.evaluate_watchlist(slices, hygiene_by_symbol=hyg_map)
        cycle_ms = int((time.perf_counter() - t0) * 1000)
        cycle_latencies_ms.append(cycle_ms)

        winner = next((ev for ev in ranked if ev.qualified), None)
        if winner is None:
            top_reason = ranked[0].veto_reason if ranked else "NONE"
            veto_counts[top_reason] = veto_counts.get(top_reason, 0) + 1
            print(f"    [{mode}] step {cycles_run} (idx={t}/{end_idx}) FLAT ({top_reason}) in {cycle_ms/1000:.1f}s", flush=True)
            t += stride_bars
            continue

        # Execute simulated trade causally on future real bars
        sym_df = candles_by_sym[winner.symbol]
        reason, exit_px, gross_pct, cost_pct, net_pct, pnl_usd, bars_held = simulate_real_trade(
            df=sym_df,
            entry_idx=t,
            direction=winner.direction,
            entry_price=winner.entry_price,
            stop_loss=winner.stop_loss,
            take_profit=winner.take_profit,
            horizon_bars=mode_cfg.horizon_bars,
            cfg=mode_cfg,
            funding_rate_8h=winner.funding_rate_8h,
            equity_usd=equity,
        )
        equity = max(Decimal("1.00"), equity + pnl_usd)
        if equity > peak_equity:
            peak_equity = equity
        dd_pct = (peak_equity - equity) / peak_equity if peak_equity > ZERO else ZERO
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct

        entry_ts = str(sym_df["timestamps"].iloc[t])
        exit_ts = str(sym_df["timestamps"].iloc[min(len(sym_df) - 1, t + bars_held)])
        trades.append(SimulatedTrade(
            symbol=winner.symbol,
            direction=winner.direction,
            entry_time=entry_ts,
            exit_time=exit_ts,
            entry_price=str(winner.entry_price),
            stop_loss=str(winner.stop_loss),
            take_profit=str(winner.take_profit),
            exit_price=str(exit_px),
            exit_reason=reason,
            bars_held=bars_held,
            p_dir=str(winner.p_dir),
            p_tp_predicted=str(winner.first_passage.p_tp) if winner.first_passage else "0",
            ev_net_predicted_pct=str(winner.first_passage.ev_net_pct) if winner.first_passage else "0",
            realized_gross_pct=str(gross_pct),
            realized_cost_pct=str(cost_pct),
            realized_net_pct=str(net_pct),
            pnl_usd=str(pnl_usd),
            equity_after_usd=str(equity),
            regime_half=1 if t < midpoint else 2,
        ))
        # Strict 1-slot concurrency: jump past trade exit before scanning next entry
        print(f"    [{mode}] step {cycles_run} TRADE {winner.symbol} {winner.direction} -> {reason} net={net_pct*Decimal('100'):+.2f}% (${pnl_usd:+}) eq=${equity} ({cycle_ms/1000:.1f}s)", flush=True)
        t += max(stride_bars, bars_held)

    # Aggregate statistics strictly in Decimal
    n_trades = len(trades)
    wins = [tr for tr in trades if d(tr.pnl_usd) > ZERO]
    losses = [tr for tr in trades if d(tr.pnl_usd) < ZERO]
    gross_profit = sum((d(tr.pnl_usd) for tr in wins), ZERO)
    gross_loss = abs(sum((d(tr.pnl_usd) for tr in losses), ZERO))
    net_pnl = equity - initial_equity
    net_roi_pct = q_dec((net_pnl / initial_equity) * Decimal("100"), Decimal("0.01"))
    win_rate_pct = q_dec((Decimal(len(wins)) / Decimal(n_trades)) * Decimal("100"), Decimal("0.01")) if n_trades else ZERO
    profit_factor = q_dec(gross_profit / gross_loss, Decimal("0.01")) if gross_loss > ZERO else (Decimal("99.99") if gross_profit > ZERO else ZERO)

    half1_pnl = sum((d(tr.pnl_usd) for tr in trades if tr.regime_half == 1), ZERO)
    half2_pnl = sum((d(tr.pnl_usd) for tr in trades if tr.regime_half == 2), ZERO)

    # Brier Score: mean((p_tp_predicted - realized_tp_hit)^2)
    if n_trades > 0:
        brier_terms = []
        for tr in trades:
            p_pred = float(d(tr.p_tp_predicted))
            y_real = 1.0 if tr.exit_reason == "TP" else 0.0
            brier_terms.append((p_pred - y_real) ** 2)
        brier_score = round(sum(brier_terms) / len(brier_terms), 4)
        avg_pred_p_tp = round(sum(float(d(tr.p_tp_predicted)) for tr in trades) / n_trades, 4)
        realized_tp_rate = round(sum(1.0 for tr in trades if tr.exit_reason == "TP") / n_trades, 4)
    else:
        brier_score = None
        avg_pred_p_tp = 0.0
        realized_tp_rate = 0.0

    avg_cycle_sec = round(sum(cycle_latencies_ms) / max(1, len(cycle_latencies_ms)) / 1000.0, 2)

    go_live_checks = {
        "profit_factor_ge_1_35": profit_factor >= Decimal("1.35"),
        "positive_both_regimes": half1_pnl > ZERO and half2_pnl > ZERO,
        "max_dd_le_10_pct": max_dd_pct <= Decimal("0.10"),
        "cpu_cycle_lt_45s": avg_cycle_sec < 45.0,
        "min_sample_trades": n_trades >= 10,
    }

    return {
        "mode": mode,
        "cycles_run": cycles_run,
        "trades_count": n_trades,
        "win_rate_pct": str(win_rate_pct),
        "profit_factor": str(profit_factor),
        "net_pnl_usd": str(net_pnl),
        "net_roi_pct": str(net_roi_pct),
        "max_dd_pct": str(q_dec(max_dd_pct * Decimal("100"), Decimal("0.01"))),
        "half1_pnl_usd": str(half1_pnl),
        "half2_pnl_usd": str(half2_pnl),
        "brier_score": brier_score,
        "avg_pred_p_tp": avg_pred_p_tp,
        "realized_tp_rate": realized_tp_rate,
        "avg_cycle_sec": avg_cycle_sec,
        "top_veto_counts": veto_counts,
        "go_live_checks": go_live_checks,
        "all_go_live_passed": all(go_live_checks.values()),
        "trades": [asdict(tr) for tr in trades],
    }


def main():
    parser = argparse.ArgumentParser(description="Pure Kronos-AI Walk-Forward Profitability Benchmark")
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_BOT_WATCHLIST[:5]))
    parser.add_argument("--modes", nargs="+", default=["mini", "two_stage"])
    parser.add_argument("--bars", type=int, default=1200, help="Total closed 1h bars to fetch per symbol")
    parser.add_argument("--eval-bars", type=int, default=480, help="Out-of-sample hours to replay")
    parser.add_argument("--stride", type=int, default=12, help="Hours between scan cycles")
    parser.add_argument("--samples-a", type=int, default=16)
    parser.add_argument("--samples-b", type=int, default=16)
    parser.add_argument("--ctx", type=int, default=256, help="Context bars for CPU benchmark")
    parser.add_argument("--top-k", type=int, default=1, help="Stage-B confirmation top-K")
    parser.add_argument("--min-consensus", type=str, default="0.62")
    parser.add_argument("--min-ev", type=str, default="0.0040")
    parser.add_argument("--min-rr", type=str, default="1.50")
    parser.add_argument("--temperature", type=float, default=0.85)
    parser.add_argument("--use-cache", action="store_true")
    args = parser.parse_args()

    feed = IsolatedBinanceFuturesFeed()
    candles_by_sym: Dict[str, pd.DataFrame] = {}
    funding_by_sym: Dict[str, Dict[int, Decimal]] = {}

    print(f"[DATA] Preparing {args.bars} closed 1h bars for {len(args.symbols)} symbols...")
    for sym in args.symbols:
        df = feed.load_cached_klines(sym, "1h") if args.use_cache else None
        if df is None or len(df) < args.bars:
            df = feed.fetch_closed_klines(sym, interval="1h", total_bars=args.bars, save_cache=True)
        candles_by_sym[sym] = df.iloc[-args.bars:].reset_index(drop=True)
        start_ms = int(df["open_time_ms"].iloc[0]) if "open_time_ms" in df.columns else 0
        end_ms = int(df["open_time_ms"].iloc[-1]) if "open_time_ms" in df.columns else 0
        try:
            funding_by_sym[sym] = feed.fetch_historical_funding(sym, start_ms, end_ms) if start_ms else {}
        except Exception:
            funding_by_sym[sym] = {}
        print(f"  {sym}: {len(candles_by_sym[sym])} closed bars ({candles_by_sym[sym]['timestamps'].iloc[0]} -> {candles_by_sym[sym]['timestamps'].iloc[-1]})")

    registry = KronosModelRegistry(device="cpu")
    need_mini = any(m in ("mini", "two_stage") for m in args.modes)
    need_small = any(m in ("small", "two_stage") for m in args.modes)
    if need_mini:
        registry.load_model("kronos-mini", local_files_only=False)
    if need_small:
        registry.load_model("kronos-small", local_files_only=False)

    cfg = KronosBotConfig(
        watchlist=tuple(args.symbols),
        horizon_bars=12,
        mini_context_bars=args.ctx,
        small_context_bars=min(512, args.ctx),
        stage_a_samples=args.samples_a,
        stage_b_samples=args.samples_b,
        stage_b_top_k=args.top_k,
        temperature=args.temperature,
        min_consensus=Decimal(args.min_consensus),
        min_net_ev_pct=Decimal(args.min_ev),
        min_rr_ratio=Decimal(args.min_rr),
    )

    all_reports = {}
    for mode in args.modes:
        print(f"\n[BENCHMARK] Running causal walk-forward for mode='{mode}'...")
        rep = run_mode_benchmark(
            mode=mode,
            candles_by_sym=candles_by_sym,
            funding_by_sym=funding_by_sym,
            registry=registry,
            cfg=cfg,
            eval_bars=args.eval_bars,
            stride_bars=args.stride,
        )
        all_reports[mode] = rep
        print(
            f"  RESULT [{mode}]: Trades={rep['trades_count']} | WR={rep['win_rate_pct']}% | "
            f"PF={rep['profit_factor']} | NetPnL=${rep['net_pnl_usd']} ({rep['net_roi_pct']}%) | "
            f"MaxDD={rep['max_dd_pct']}% | H1=${rep['half1_pnl_usd']} H2=${rep['half2_pnl_usd']} | "
            f"Brier={rep['brier_score']} | AvgCycle={rep['avg_cycle_sec']}s | GO_LIVE={rep['all_go_live_passed']}"
        )

    out_path = os.path.join(feed.data_dir, "walkforward_benchmark.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(all_reports, f, indent=2)
    print(f"\n[SAVED] Full benchmark report -> {out_path}")


if __name__ == "__main__":
    main()
