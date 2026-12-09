#!/usr/bin/env python3
"""
scripts/fetch_alpha_history.py — PC-Only Multi-Regime Binance 1h History Fetcher for ALPHA Self-Play Gym.

Fetches 6 months (~4,320 real 1h OHLCV candles) for verified native crypto majors
(BTCUSDT, ETHUSDT, BNBUSDT, SOLUSDT, LINKUSDT) from Binance public klines API into
`data/alpha_history/binance_<SYM>_1h.csv`.

Strictly enforces:
  - Lesson #23: PC-Only execution (hard-blocked if KRONOS_INSTANCE_TAG == "AWS").
  - Lesson #27: Polite rate-limit pacing & X-MBX-USED-WEIGHT-1M backoff.
  - Lesson #55 & #56: 100% real exchange candles, native crypto majors only (zero TradFi/synthetic).
  - AGENTS.md Invariant #2: Keeps `data/binance_<SYM>_1h.csv` (512-bar KronosPredictor files) untouched.
"""

from __future__ import annotations

import argparse
import csv
import datetime
from decimal import Decimal, InvalidOperation
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT_DIR = os.path.join(PROJECT_ROOT, "data", "alpha_history")
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "LINKUSDT")
VISION_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
FAPI_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"


def _assert_pc_only() -> None:
    tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
    if tag == "AWS":
        raise RuntimeError(
            "PC_ONLY_ENFORCEMENT: Historical ALPHA history fetcher is blocked on AWS EC2 (Lesson #23)."
        )


def _safe_dec_str(val: Any) -> str:
    try:
        d = Decimal(str(val))
        if d < Decimal("0"):
            return "0"
        return str(d)
    except (InvalidOperation, ValueError, TypeError):
        return "0"


def _http_get_klines(
    session: requests.Session,
    base_url: str,
    symbol: str,
    interval: str,
    end_time_ms: int,
    limit: int = 500,
    timeout_sec: float = 20.0,
) -> Tuple[List[List[Any]], int]:
    params = {
        "symbol": symbol,
        "interval": interval,
        "limit": min(500, max(1, int(limit))),
        "endTime": int(end_time_ms),
    }
    last_exc: Exception = RuntimeError("No attempts executed")
    for attempt in range(3):
        try:
            resp = session.get(base_url, params=params, timeout=timeout_sec)
            resp.raise_for_status()
            used_weight = 0
            for hk, hv in resp.headers.items():
                if hk.lower() == "x-mbx-used-weight-1m":
                    try:
                        used_weight = int(hv)
                    except ValueError:
                        used_weight = 0
                    break
            data = resp.json()
            if not isinstance(data, list):
                raise ValueError(f"Unexpected Binance klines response for {symbol}")
            return data, used_weight
        except Exception as exc:
            last_exc = exc
            time.sleep(0.6 * (attempt + 1))
    raise last_exc


def fetch_symbol_history(
    symbol: str,
    target_bars: int = 4320,
    interval: str = "1h",
    out_dir: str = DEFAULT_OUT_DIR,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Paginates backwards from current UTC time to collect `target_bars` closed 1h Binance candles."""
    _assert_pc_only()
    sym = symbol.upper().strip()
    os.makedirs(out_dir, exist_ok=True)
    sess = session or requests.Session()
    sess.headers.update({"User-Agent": "Kronos-AlphaHistory/1.0"})

    # Start slightly before current open candle so only settled closed candles are saved
    now_ms = int(time.time() * 1000)
    end_cursor = now_ms - 3_600_000
    rows_by_ts: Dict[int, Tuple[str, str, str, str, str, str, str]] = {}
    max_pages = (target_bars // 400) + 5
    source_used = "BINANCE_VISION"

    for _page in range(max_pages):
        if len(rows_by_ts) >= target_bars:
            break
        batch_limit = min(500, (target_bars - len(rows_by_ts)) + 20)
        try:
            klines, weight = _http_get_klines(sess, VISION_KLINES_URL, sym, interval, end_cursor, limit=batch_limit)
            source_used = "BINANCE_VISION"
        except Exception:
            klines, weight = _http_get_klines(sess, FAPI_KLINES_URL, sym, interval, end_cursor, limit=min(200, batch_limit))
            source_used = "FAPI"

        if not klines:
            break

        earliest_ts = end_cursor
        added_this_page = 0
        for k in klines:
            if not isinstance(k, list) or len(k) < 8:
                continue
            open_ms = int(k[0])
            if open_ms < earliest_ts:
                earliest_ts = open_ms
            o_s = _safe_dec_str(k[1])
            h_s = _safe_dec_str(k[2])
            l_s = _safe_dec_str(k[3])
            c_s = _safe_dec_str(k[4])
            v_s = _safe_dec_str(k[5])
            amt_s = _safe_dec_str(k[7])
            if Decimal(o_s) <= 0 or Decimal(c_s) <= 0 or Decimal(h_s) < Decimal(l_s):
                continue
            dt_str = datetime.datetime.fromtimestamp(open_ms / 1000.0, tz=datetime.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            if open_ms not in rows_by_ts:
                added_this_page += 1
            rows_by_ts[open_ms] = (dt_str, o_s, h_s, l_s, c_s, v_s, amt_s)

        if added_this_page == 0 or earliest_ts >= end_cursor:
            break
        end_cursor = earliest_ts - 1

        # Lesson #27: polite pacing & automatic weight backoff
        if weight >= 1200:
            time.sleep(3.0)
        elif weight >= 800:
            time.sleep(1.0)
        else:
            time.sleep(0.25)

    sorted_ts = sorted(rows_by_ts.keys())[-target_bars:]
    out_path = os.path.join(out_dir, f"binance_{sym}_{interval}.csv")
    tmp_path = f"{out_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamps", "open", "high", "low", "close", "volume", "amount"])
        for ts in sorted_ts:
            writer.writerow(rows_by_ts[ts])
    os.replace(tmp_path, out_path)

    first_dt = rows_by_ts[sorted_ts[0]][0] if sorted_ts else ""
    last_dt = rows_by_ts[sorted_ts[-1]][0] if sorted_ts else ""
    return {
        "symbol": sym,
        "bars": len(sorted_ts),
        "source": source_used,
        "start_utc": first_dt,
        "end_utc": last_dt,
        "path": out_path,
    }


def fetch_all_alpha_history(
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    target_bars: int = 4320,
    interval: str = "1h",
    out_dir: str = DEFAULT_OUT_DIR,
) -> List[Dict[str, Any]]:
    _assert_pc_only()
    results: List[Dict[str, Any]] = []
    for sym in symbols:
        info = fetch_symbol_history(sym, target_bars=target_bars, interval=interval, out_dir=out_dir)
        results.append(info)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch multi-regime Binance 1h history for ALPHA Self-Play Gym (PC-only).")
    parser.add_argument("--bars", type=int, default=4320, help="Target 1h candles per symbol (default 4320 = ~6 months).")
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS), help="Crypto USDT symbols.")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="Output directory (default data/alpha_history).")
    args = parser.parse_args()

    res = fetch_all_alpha_history(symbols=args.symbols, target_bars=args.bars, out_dir=args.out_dir)
    for row in res:
        print(f"[ALPHA HISTORY] {row['symbol']}: {row['bars']} bars ({row['start_utc']} -> {row['end_utc']}) via {row['source']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
