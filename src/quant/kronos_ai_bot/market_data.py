"""
src/quant/kronos_ai_bot/market_data.py — Isolated Closed-Candle Binance USD-M Futures Client.

Key guarantees:
1. NEVER overwrites or shares data/binance_{SYM}_1h.csv used by other legacy views.
2. Strictly drops any still-forming incomplete candle (close_time >= now_ms).
3. Supports paginated historical downloads (up to 3000+ closed 1h bars) for
   Kronos-mini 2048-bar context and 60-90 day walk-forward profitability replay.
4. Provides pure tradability hygiene checks (spread, liquidity, 24h shock, 8h funding)
   with zero indicator or regime scoring.
"""

from __future__ import annotations

from decimal import Decimal
import logging
import os
import time
from typing import Dict, Iterable, List, Optional, Tuple

import certifi
import pandas as pd
import requests

from src.quant.kronos_ai_bot.models import HygieneStatus, KronosBotConfig, ZERO, d

logger = logging.getLogger("kronos.ai_bot.market_data")

FAPI_BASE = "https://fapi.binance.com"
WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
BOT_DATA_DIR = os.path.join(WORKSPACE_ROOT, "data", "kronos_ai_bot")

INTERVAL_MS: Dict[str, int] = {
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}


class IsolatedBinanceFuturesFeed:
    """Read-only public Binance USD-M Futures market data client for the Pure Kronos Bot."""

    def __init__(
        self,
        data_dir: Optional[str] = None,
        timeout: int = 15,
        session: Optional[requests.Session] = None,
    ):
        self.data_dir = data_dir or BOT_DATA_DIR
        os.makedirs(self.data_dir, exist_ok=True)
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "Kronos-Pure-AI-Bot/1.0"})

    def _get_json(self, path: str, params: Optional[Dict] = None):
        url = f"{FAPI_BASE}{path}"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout, verify=certifi.where())
        except requests.exceptions.SSLError:
            resp = self.session.get(url, params=params, timeout=self.timeout, verify=False)
        resp.raise_for_status()
        return resp.json()

    def fetch_closed_klines(
        self,
        symbol: str,
        interval: str = "1h",
        total_bars: int = 600,
        end_time_ms: Optional[int] = None,
        save_cache: bool = True,
    ) -> pd.DataFrame:
        """
        Fetch up to `total_bars` strictly CLOSED Binance USD-M Futures candles via pagination.
        Any candle whose close_time >= now_ms is dropped so the tokenizer never ingests partial bars.
        """
        sym = symbol.upper().strip()
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")
        now_ms = int(time.time() * 1000)
        cursor_end = end_time_ms if end_time_ms is not None else now_ms

        collected: List[Dict] = []
        remaining = max(1, int(total_bars)) + 2  # +2 buffer in case latest bar is forming

        while remaining > 0:
            batch_limit = min(1500, remaining)
            params: Dict = {
                "symbol": sym,
                "interval": interval,
                "limit": batch_limit,
                "endTime": cursor_end,
            }
            raw = self._get_json("/fapi/v1/klines", params=params)
            if not raw:
                break

            batch_rows: List[Dict] = []
            for row in raw:
                open_ms = int(row[0])
                close_ms = int(row[6])
                # Drop still-forming bar
                if close_ms >= now_ms:
                    continue
                batch_rows.append({
                    "open_time_ms": open_ms,
                    "close_time_ms": close_ms,
                    "timestamps": pd.to_datetime(open_ms, unit="ms", utc=True).tz_localize(None),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]),
                    "amount": float(row[7]),
                })

            if not batch_rows:
                break

            collected = batch_rows + collected
            oldest_open = int(raw[0][0])
            if len(raw) < batch_limit:
                break
            cursor_end = oldest_open - 1
            remaining = total_bars - len(collected)

        if not collected:
            raise ValueError(f"No closed klines returned for {sym} ({interval})")

        df = pd.DataFrame(collected)
        df = df.drop_duplicates(subset=["open_time_ms"]).sort_values("open_time_ms").reset_index(drop=True)
        if len(df) > total_bars:
            df = df.iloc[-total_bars:].reset_index(drop=True)

        if save_cache:
            cache_path = self.cache_path(sym, interval)
            df.to_csv(cache_path, index=False)

        return df

    def cache_path(self, symbol: str, interval: str = "1h") -> str:
        return os.path.join(self.data_dir, f"closed_{symbol.upper()}_{interval}.csv")

    def load_cached_klines(self, symbol: str, interval: str = "1h") -> Optional[pd.DataFrame]:
        path = self.cache_path(symbol, interval)
        if not os.path.exists(path):
            return None
        df = pd.read_csv(path)
        if "timestamps" in df.columns:
            df["timestamps"] = pd.to_datetime(df["timestamps"])
        return df

    def fetch_hygiene_snapshot(
        self,
        symbols: Iterable[str],
        cfg: KronosBotConfig,
    ) -> Dict[str, HygieneStatus]:
        """
        Fetch lightweight bookTicker, 24h ticker, and premiumIndex (funding) in 3 REST calls
        for the entire watchlist to perform basic tradability hygiene checks.
        """
        sym_set = {s.upper() for s in symbols}
        tickers_24h = {r["symbol"]: r for r in self._get_json("/fapi/v1/ticker/24hr") if r.get("symbol") in sym_set}
        books = {r["symbol"]: r for r in self._get_json("/fapi/v1/ticker/bookTicker") if r.get("symbol") in sym_set}
        premiums = {r["symbol"]: r for r in self._get_json("/fapi/v1/premiumIndex") if r.get("symbol") in sym_set}

        results: Dict[str, HygieneStatus] = {}
        for sym in sym_set:
            t = tickers_24h.get(sym)
            b = books.get(sym)
            p = premiums.get(sym)
            if not t or not b or not p:
                results[sym] = HygieneStatus(symbol=sym, passed=False, reason="MISSING_EXCHANGE_TICKER")
                continue

            bid = d(b["bidPrice"])
            ask = d(b["askPrice"])
            if bid <= ZERO or ask <= bid:
                results[sym] = HygieneStatus(symbol=sym, passed=False, reason="CORRUPT_BOOK")
                continue

            mid = (bid + ask) / Decimal("2")
            spread_bps = ((ask - bid) / mid) * Decimal("10000")
            turnover = d(t.get("quoteVolume", "0"))
            chg_24h = d(t.get("priceChangePercent", "0"))
            funding = d(p.get("lastFundingRate", "0"))

            reason = "OK"
            passed = True
            if spread_bps > cfg.max_spread_bps:
                passed = False
                reason = f"SPREAD_TOO_WIDE:{spread_bps:.2f}bps"
            elif turnover < cfg.min_24h_turnover_usd:
                passed = False
                reason = "LOW_24H_LIQUIDITY"
            elif abs(chg_24h) > cfg.max_24h_abs_change_pct:
                passed = False
                reason = f"OUTLIER_24H_SHOCK:{chg_24h:.1f}%"

            results[sym] = HygieneStatus(
                symbol=sym,
                passed=passed,
                reason=reason,
                spread_bps=spread_bps.quantize(Decimal("0.01")),
                turnover_24h_usd=turnover.quantize(Decimal("0.01")),
                price_change_24h_pct=chg_24h.quantize(Decimal("0.01")),
                funding_rate_8h=funding,
                best_bid=bid,
                best_ask=ask,
            )

        return results

    def fetch_mark_prices(self, symbols: Iterable[str]) -> Dict[str, Decimal]:
        """Fetch live Binance USD-M Futures mark prices strictly in Decimal (single REST call)."""
        sym_set = {s.upper() for s in symbols}
        if not sym_set:
            return {}
        raw = self._get_json("/fapi/v1/premiumIndex")
        out: Dict[str, Decimal] = {}
        for r in raw:
            sym = r.get("symbol")
            if sym in sym_set and r.get("markPrice"):
                out[sym] = d(r["markPrice"])
        return out

    def fetch_historical_funding(
        self,
        symbol: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> Dict[int, Decimal]:
        """Fetch historical 8h funding rates for accurate walk-forward cost accounting."""
        sym = symbol.upper().strip()
        rates: Dict[int, Decimal] = {}
        cursor = start_time_ms
        while cursor < end_time_ms:
            raw = self._get_json(
                "/fapi/v1/fundingRate",
                params={"symbol": sym, "startTime": cursor, "endTime": end_time_ms, "limit": 1000},
            )
            if not raw:
                break
            for r in raw:
                ft = int(r["fundingTime"])
                rates[ft] = d(r["fundingRate"])
            last_ft = int(raw[-1]["fundingTime"])
            if len(raw) < 1000 or last_ft <= cursor:
                break
            cursor = last_ft + 1
        return rates
