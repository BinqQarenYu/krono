"""
scripts/continuous_universe_paper_search.py — Continuous Anti-False-Hope Universe Discovery
=========================================================================================
Continuously scans the broader Binance USD-M Futures universe (beyond fixed core pairs),
simulates recent setups using truth-grade execution realism (0.05% taker fees, dynamic
Almgren-Chriss slippage, pessimistic SL tie-breaker, and Jump-Diffusion BPV/RV sizing),
and outputs a ranked leaderboard of net-profitable assets to `data/viable_universe_leaderboard.json`.
"""

import json
import os
import sys
import time
import datetime
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from typing import Dict, List, Any, Set

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.quant.execution_realism import (
    DEFAULT_FRICTION_CONFIG,
    compute_dynamic_slippage_pct,
    evaluate_pessimistic_bracket_exit,
)
from src.quant.jump_diffusion_risk import compute_jump_diffusion_metrics
from src.quant.shared_market_cache import get_shared_24h_tickers, get_shared_klines


LEADERBOARD_PATH = os.path.join("data", "viable_universe_leaderboard.json")
MIN_24H_QUOTE_VOL_USD = 10_000_000.0  # $10M minimum 24h liquidity floor
TOP_CANDIDATES_TO_SCAN = 250          # Scan broad Binance USD-M universe (not limited to 25)


_CRYPTO_PERP_CACHE: Set[str] = set()
_CRYPTO_PERP_CACHE_TS: float = 0.0


def _fetch_json(url: str) -> Any:
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(url, headers={"User-Agent": "Kronos-Universe-Search/1.0"}, timeout=15)
            if resp.status_code in (418, 429):
                retry_after = resp.headers.get("Retry-After", "120")
                raise RuntimeError(f"HTTP {resp.status_code} rate-limited (Retry-After={retry_after}s)")
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            last_err = e
            if "HTTP 418" in str(e) or "HTTP 429" in str(e):
                raise
            time.sleep(1.0 * (attempt + 1))
    raise last_err


def _get_crypto_perpetual_symbols() -> Set[str]:
    """Return active crypto PERPETUAL symbols only (excludes TRADIFI_PERPETUAL equities/commodities)."""
    global _CRYPTO_PERP_CACHE, _CRYPTO_PERP_CACHE_TS
    if _CRYPTO_PERP_CACHE and (time.time() - _CRYPTO_PERP_CACHE_TS) < 21600:
        return _CRYPTO_PERP_CACHE
    info = _fetch_json("https://fapi.binance.com/fapi/v1/exchangeInfo")
    syms = {
        s["symbol"]
        for s in info.get("symbols", [])
        if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
    }
    if syms:
        _CRYPTO_PERP_CACHE = syms
        _CRYPTO_PERP_CACHE_TS = time.time()
    return _CRYPTO_PERP_CACHE


def _ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def evaluate_symbol_truth_grade(symbol: str, adv_24h_usd: float) -> Dict[str, Any]:
    """Runs causal, pessimistic, net-of-friction paper replay on last 120 1h bars."""
    time.sleep(0.15)  # Gentle REST pacing to prevent Binance IP 429/418 bans
    klines = get_shared_klines(symbol, interval="1h", limit=120, ttl_seconds=60)
    if not klines or len(klines) < 65:
        return {"symbol": symbol, "viable": False, "reason": "Insufficient klines"}

    closes = [float(k[4]) for k in klines]
    highs = [float(k[2]) for k in klines]
    lows = [float(k[3]) for k in klines]
    e9 = _ema(closes, 9)
    e21 = _ema(closes, 21)
    e55 = _ema(closes, 55)

    wins = 0
    losses = 0
    gross_pnl_pct = Decimal("0")
    net_pnl_pct = Decimal("0")
    total_fees_pct = Decimal("0")

    i = 56
    while i < len(klines) - 2:
        trend_up = e9[i] > e21[i] > e55[i]
        trend_dn = e9[i] < e21[i] < e55[i]
        if not (trend_up or trend_dn):
            i += 1
            continue

        side = "BUY" if trend_up else "SELL"
        entry_px = Decimal(str(closes[i]))
        if entry_px <= Decimal("0"):
            i += 1
            continue

        # 1.4% SL / 2.8% TP (2.0R)
        sl_dist = entry_px * Decimal("0.014")
        tp_dist = entry_px * Decimal("0.028")
        sl_px = (entry_px - sl_dist) if side == "BUY" else (entry_px + sl_dist)
        tp_px = (entry_px + tp_dist) if side == "BUY" else (entry_px - tp_dist)

        jd = compute_jump_diffusion_metrics(closes[max(0, i - 20):i + 1])
        entry_slip = compute_dynamic_slippage_pct(
            symbol=symbol,
            notional_usd=Decimal("100"),
            adv_24h_usd=Decimal(str(adv_24h_usd)),
            is_stop_exit=False,
            cfg=DEFAULT_FRICTION_CONFIG,
        )
        eff_entry = entry_px * (Decimal("1") + entry_slip) if side == "BUY" else entry_px * (Decimal("1") - entry_slip)

        # Walk forward up to 12 bars with pessimistic tie-breaker
        exit_res = None
        exit_bar = i + 1
        for j in range(i + 1, min(len(klines), i + 13)):
            res = evaluate_pessimistic_bracket_exit(
                side=side,
                take_profit=tp_px,
                stop_loss=sl_px,
                symbol=symbol,
                interval_high=Decimal(str(highs[j])),
                interval_low=Decimal(str(lows[j])),
                notional_usd=Decimal("100"),
                adv_24h_usd=Decimal(str(adv_24h_usd)),
                cfg=DEFAULT_FRICTION_CONFIG,
            )
            if res.triggered:
                exit_res = res
                exit_bar = j
                break

        if exit_res is None:
            exit_px = Decimal(str(closes[min(len(klines) - 1, i + 12)]))
            exit_fee = DEFAULT_FRICTION_CONFIG.taker_fee_pct
            exit_bar = min(len(klines) - 1, i + 12)
        else:
            exit_px = exit_res.exit_price
            exit_fee = exit_res.exit_fee_pct

        raw_ret = ((exit_px - eff_entry) / eff_entry) if side == "BUY" else ((eff_entry - exit_px) / eff_entry)
        rt_fee = (DEFAULT_FRICTION_CONFIG.taker_fee_pct + exit_fee) * jd.buffer_multiplier
        net_ret = (raw_ret - rt_fee) * jd.kelly_scaler

        gross_pnl_pct += raw_ret
        total_fees_pct += rt_fee
        net_pnl_pct += net_ret
        if net_ret > Decimal("0"):
            wins += 1
        else:
            losses += 1

        i = exit_bar + 1

    total_trades = wins + losses
    win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
    viable = total_trades >= 2 and net_pnl_pct > Decimal("0") and win_rate >= 40.0

    return {
        "symbol": symbol,
        "adv_24h_usd": round(adv_24h_usd, 0),
        "trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(win_rate, 1),
        "gross_pnl_pct": float(round(gross_pnl_pct * Decimal("100"), 3)),
        "fees_pct": float(round(total_fees_pct * Decimal("100"), 3)),
        "net_pnl_pct": float(round(net_pnl_pct * Decimal("100"), 3)),
        "viable": viable,
    }


def run_discovery_cycle() -> Dict[str, Any]:
    crypto_perps = _get_crypto_perpetual_symbols()
    tickers = _fetch_json("https://fapi.binance.com/fapi/v1/ticker/24hr")
    liquid = [
        t for t in tickers
        if t.get("symbol", "").endswith("USDT")
        and (not crypto_perps or t.get("symbol") in crypto_perps)
        and float(t.get("quoteVolume", 0)) >= MIN_24H_QUOTE_VOL_USD
    ]
    liquid.sort(key=lambda x: abs(float(x.get("priceChangePercent", 0))), reverse=True)
    candidates = liquid[:TOP_CANDIDATES_TO_SCAN]

    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            pool.submit(evaluate_symbol_truth_grade, c["symbol"], float(c["quoteVolume"])): c["symbol"]
            for c in candidates
        }
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                results.append({"symbol": sym, "viable": False, "error": str(e)})

    viable_list = sorted(
        [r for r in results if r.get("viable")],
        key=lambda x: x.get("net_pnl_pct", 0.0),
        reverse=True,
    )

    report = {
        "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "scanned_count": len(candidates),
        "viable_count": len(viable_list),
        "viable_leaderboard": viable_list,
    }
    os.makedirs("data", exist_ok=True)
    with open(LEADERBOARD_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true", help="Run continuously every 15 minutes")
    parser.add_argument("--interval-sec", type=int, default=900)
    args = parser.parse_args()

    while True:
        try:
            rep = run_discovery_cycle()
            print(f"[{rep['updated_at_utc']}] Scanned: {rep['scanned_count']} | Viable (Net-of-Friction > 0): {rep['viable_count']}", flush=True)
            for row in rep["viable_leaderboard"][:10]:
                print(f"  {row['symbol']:12s} | {row['trades']}T ({row['win_rate_pct']}% WR) | Gross: {row['gross_pnl_pct']:+.2f}% | Fees: {row['fees_pct']:.2f}% | Net: {row['net_pnl_pct']:+.2f}%", flush=True)
        except Exception as e:
            print(f"[ERROR] Discovery cycle failed: {e}", flush=True)
        if not args.loop:
            break
        time.sleep(args.interval_sec)
