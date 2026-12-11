"""
bots/one_model/fvg_detector.py — Pure, vectorized Fair Value Gap (BISI/SIBI) & Swing Point detector.

Zero-float financial math invariant: all price levels emitted in structured records are
`decimal.Decimal` (cast via string from OHLCV frames). Vectorized numpy/pandas masks are
used strictly for fast boolean index discovery.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ZERO = Decimal("0")


def to_decimal(val: Any, default: str = "0") -> Decimal:
    """Safely convert any numeric/string value to Decimal via string."""
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


class Bias(str, Enum):
    """Directional bias for FVG and setup alignment."""

    BULLISH = "BULLISH"  # BISI / LONG
    BEARISH = "BEARISH"  # SIBI / SHORT

    @property
    def side(self) -> str:
        return "LONG" if self is Bias.BULLISH else "SHORT"


@dataclass(frozen=True)
class Candle:
    """Immutable Decimal OHLCV bar."""

    index: int
    timestamp: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = ZERO


@dataclass(frozen=True)
class FairValueGap:
    """
    3-candle Fair Value Gap zone.

    - BISI (Bullish): `candle[i-2].high < candle[i].low`
      zone = [bottom=high[i-2], top=low[i]]
      near_edge = top, far_edge (invalidation) = bottom
    - SIBI (Bearish): `candle[i-2].low > candle[i].high`
      zone = [bottom=high[i], top=low[i-2]]
      near_edge = bottom, far_edge (invalidation) = top
    """

    fvg_id: str
    timeframe: str
    bias: Bias
    formed_index: int
    timestamp: str
    bottom: Decimal
    top: Decimal

    @property
    def near_edge(self) -> Decimal:
        """Entry edge: top for BISI (LONG), bottom for SIBI (SHORT)."""
        return self.top if self.bias is Bias.BULLISH else self.bottom

    @property
    def far_edge(self) -> Decimal:
        """Invalidation edge: bottom for BISI (LONG), top for SIBI (SHORT)."""
        return self.bottom if self.bias is Bias.BULLISH else self.top

    @property
    def size(self) -> Decimal:
        return self.top - self.bottom

    def is_mitigated_by(self, candle: Candle) -> bool:
        """True if candle taps into the FVG without closing beyond its far edge."""
        if self.bias is Bias.BULLISH:
            return candle.low <= self.top and candle.close >= self.bottom
        return candle.high >= self.bottom and candle.close <= self.top

    def is_invalidated_by(self, candle: Candle) -> bool:
        """True if candle closes strictly beyond the far (invalidation) boundary."""
        if self.bias is Bias.BULLISH:
            return candle.close < self.bottom
        return candle.close > self.top


@dataclass(frozen=True)
class SwingPoint:
    """Confirmed fractal swing high or swing low."""

    index: int
    timestamp: str
    price: Decimal
    kind: str  # "HIGH" or "LOW"


def _normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure required OHLC columns exist and return a clean copy."""
    required = {"open", "high", "low", "close"}
    cols = {c.lower(): c for c in df.columns}
    missing = required - set(cols.keys())
    if missing:
        raise ValueError(f"OHLC DataFrame missing required columns: {sorted(missing)}")
    out = pd.DataFrame(
        {
            "open": df[cols["open"]].to_numpy(),
            "high": df[cols["high"]].to_numpy(),
            "low": df[cols["low"]].to_numpy(),
            "close": df[cols["close"]].to_numpy(),
        }
    )
    if "volume" in cols:
        out["volume"] = df[cols["volume"]].to_numpy()
    else:
        out["volume"] = 0
    if "timestamp" in cols:
        out["timestamp"] = df[cols["timestamp"]].astype(str).to_numpy()
    else:
        out["timestamp"] = [str(x) for x in df.index]
    return out


def df_to_candles(df: pd.DataFrame) -> List[Candle]:
    """Convert an OHLCV DataFrame into a list of Decimal Candle objects."""
    norm = _normalize_df(df)
    candles: List[Candle] = []
    for idx in range(len(norm)):
        candles.append(
            Candle(
                index=idx,
                timestamp=str(norm["timestamp"].iat[idx]),
                open=to_decimal(norm["open"].iat[idx]),
                high=to_decimal(norm["high"].iat[idx]),
                low=to_decimal(norm["low"].iat[idx]),
                close=to_decimal(norm["close"].iat[idx]),
                volume=to_decimal(norm["volume"].iat[idx]),
            )
        )
    return candles


def detect_fvgs(
    df: pd.DataFrame,
    timeframe: str,
    min_gap_pct: Decimal = ZERO,
    only_unmitigated: bool = False,
) -> List[FairValueGap]:
    """
    Vectorized BISI/SIBI Fair Value Gap detector.

    Uses numpy boolean masks on high/low arrays to locate 3-candle gaps, then
    constructs exact Decimal `FairValueGap` records.
    """
    norm = _normalize_df(df)
    n = len(norm)
    if n < 3:
        return []

    highs = norm["high"].astype(float).to_numpy()
    lows = norm["low"].astype(float).to_numpy()
    closes = norm["close"].astype(float).to_numpy()

    # Vectorized 3-candle gap masks for i in [2 .. n-1]
    bisi_mask = highs[:-2] < lows[2:]
    sibi_mask = lows[:-2] > highs[2:]

    bisi_indices = np.flatnonzero(bisi_mask) + 2
    sibi_indices = np.flatnonzero(sibi_mask) + 2

    raw_events: List[Tuple[int, Bias]] = [(int(i), Bias.BULLISH) for i in bisi_indices]
    raw_events.extend((int(i), Bias.BEARISH) for i in sibi_indices)
    raw_events.sort(key=lambda item: item[0])

    fvgs: List[FairValueGap] = []
    for idx, bias in raw_events:
        if bias is Bias.BULLISH:
            bottom = to_decimal(norm["high"].iat[idx - 2])
            top = to_decimal(norm["low"].iat[idx])
        else:
            bottom = to_decimal(norm["high"].iat[idx])
            top = to_decimal(norm["low"].iat[idx - 2])

        if top <= bottom:
            continue

        if min_gap_pct > ZERO and bottom > ZERO:
            if (top - bottom) / bottom < min_gap_pct:
                continue

        if only_unmitigated and idx + 1 < n:
            if bias is Bias.BULLISH:
                if np.any(closes[idx + 1 :] < float(bottom)):
                    continue
            else:
                if np.any(closes[idx + 1 :] > float(top)):
                    continue

        ts = str(norm["timestamp"].iat[idx])
        fvgs.append(
            FairValueGap(
                fvg_id=f"{timeframe}_{bias.value}_{idx}",
                timeframe=timeframe,
                bias=bias,
                formed_index=idx,
                timestamp=ts,
                bottom=bottom,
                top=top,
            )
        )
    return fvgs


def detect_swings(df: pd.DataFrame, left: int = 2, right: int = 2) -> List[SwingPoint]:
    """
    Vectorized fractal swing-high and swing-low detector.

    A bar `i` is a swing high if `high[i]` is strictly greater than the preceding `left`
    bars and greater than or equal to the following `right` bars (symmetrical for lows).
    """
    norm = _normalize_df(df)
    n = len(norm)
    if n < left + right + 1:
        return []

    highs = norm["high"].astype(float).to_numpy()
    lows = norm["low"].astype(float).to_numpy()
    swings: List[SwingPoint] = []

    for i in range(left, n - right):
        l_highs = highs[i - left : i]
        r_highs = highs[i + 1 : i + 1 + right]
        if highs[i] > np.max(l_highs) and highs[i] >= np.max(r_highs):
            swings.append(
                SwingPoint(
                    index=i,
                    timestamp=str(norm["timestamp"].iat[i]),
                    price=to_decimal(norm["high"].iat[i]),
                    kind="HIGH",
                )
            )
        l_lows = lows[i - left : i]
        r_lows = lows[i + 1 : i + 1 + right]
        if lows[i] < np.min(l_lows) and lows[i] <= np.min(r_lows):
            swings.append(
                SwingPoint(
                    index=i,
                    timestamp=str(norm["timestamp"].iat[i]),
                    price=to_decimal(norm["low"].iat[i]),
                    kind="LOW",
                )
            )
    return swings


def find_nearest_erl(
    swings: Sequence[SwingPoint],
    bias: Bias,
    reference_price: Decimal,
) -> Optional[Decimal]:
    """
    Identify the nearest opposing HTF External Range Liquidity (ERL) draw.
    - BULLISH: nearest swing HIGH strictly above `reference_price` (fallback: highest swing HIGH).
    - BEARISH: nearest swing LOW strictly below `reference_price` (fallback: lowest swing LOW).
    """
    if bias is Bias.BULLISH:
        highs = [s.price for s in swings if s.kind == "HIGH"]
        above = [p for p in highs if p > reference_price]
        if above:
            return min(above)
        return max(highs) if highs else None

    lows = [s.price for s in swings if s.kind == "LOW"]
    below = [p for p in lows if p < reference_price]
    if below:
        return max(below)
    return min(lows) if lows else None
