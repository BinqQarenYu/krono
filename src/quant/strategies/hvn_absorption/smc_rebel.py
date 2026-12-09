"""
src/quant/strategies/hvn_absorption/smc_rebel.py — SMC_ASYMMETRIC_REBEL (HVN v2.0).

Multi-Asset Smart Money Liquidity Sweep + 72h HVN Value Area + 33-Day Macro EMA(800) Engine.
- Strict Zero-Float Financial Math (decimal.Decimal for entry, SL, TP, R:R, and circuit breakers).
- Strictly causal evaluation on closed 1h candles (zero lookahead).
- Enforces -2.5% daily loss lock and -6.0% max drawdown circuit breakers.
- Uses a 15-minute cached Binance public REST kline provider (zero REST calls inside UI status polls).
"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import logging
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import requests
except ImportError:
    requests = None  # type: ignore

from src.quant.config import ALL_SUPPORTED_SYMBOLS
from src.quant.shared_market_cache import get_shared_klines, is_binance_ip_backed_off
from src.quant.strategies.hvn_absorption.config import get_symbol_cluster
from src.quant.strategies.hvn_absorption.models import (
    AbsorptionEvent,
    DomWallStatus,
    HvnZone,
    TradeSignal,
)


logger = logging.getLogger("kronos.hvn_smc_rebel")

ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True)
class HourlyBar:
    """Closed 1-hour OHLCV bar."""

    open_time_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class SmcRebelSnapshot:
    """JSON-serializable telemetry snapshot of the 33d Macro Regime, 72h HVN VA, & Trigger Proximity."""

    symbol: str
    regime: str                  # "BULL_REBEL" | "BEAR_SHORT" | "NEUTRAL_FLAT" | "WARMING_UP"
    ema800: str
    ema800_slope: str            # "RISING" | "FALLING" | "FLAT"
    poc_72h: str
    vah_72h: str
    val_72h: str
    adx14: float
    rsi14: float
    atr14: str
    bars_loaded: int
    last_bar_ts_ms: int
    circuit_breaker_tripped: bool
    circuit_breaker_reason: str
    cluster: str = "CRYPTO"
    last_price: str = "0"
    hi_band_18: str = "0"
    lo_band_18: str = "0"
    val_dist_pct: float = 0.0
    trap_level: str = "0"
    trap_dist_pct: float = 0.0
    sweep_level: str = "0"
    sweep_dist_pct: float = 0.0
    next_trigger_summary: str = "Warming up 1h bars..."
    active_setup_tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "cluster": self.cluster,
            "last_price": self.last_price,
            "regime": self.regime,
            "ema800": self.ema800,
            "ema800_slope": self.ema800_slope,
            "poc_72h": self.poc_72h,
            "vah_72h": self.vah_72h,
            "val_72h": self.val_72h,
            "hi_band_18": self.hi_band_18,
            "lo_band_18": self.lo_band_18,
            "adx14": round(self.adx14, 2),
            "rsi14": round(self.rsi14, 2),
            "atr14": self.atr14,
            "bars_loaded": self.bars_loaded,
            "last_bar_ts_ms": self.last_bar_ts_ms,
            "val_dist_pct": round(self.val_dist_pct, 2),
            "trap_level": self.trap_level,
            "trap_dist_pct": round(self.trap_dist_pct, 2),
            "sweep_level": self.sweep_level,
            "sweep_dist_pct": round(self.sweep_dist_pct, 2),
            "next_trigger_summary": self.next_trigger_summary,
            "active_setup_tag": self.active_setup_tag,
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "circuit_breaker_reason": self.circuit_breaker_reason,
        }


def compute_volume_profile_72h(window: Sequence[HourlyBar], n_bins: int = 30) -> Tuple[Decimal, Decimal, Decimal]:
    """Compute rolling 72h Volume Profile (POC, VAH, VAL) in strict Decimal."""
    if not window:
        return ZERO, ZERO, ZERO
    lo = min(b.low for b in window)
    hi = max(b.high for b in window)
    span = hi - lo
    if span <= ZERO:
        c = window[-1].close
        return c, c, c

    step = span / Decimal(n_bins)
    bins: List[Decimal] = [ZERO] * n_bins
    three = Decimal("3")
    for b in window:
        tp = (b.high + b.low + b.close) / three
        idx = int((tp - lo) / step)
        idx = max(0, min(n_bins - 1, idx))
        bins[idx] += b.volume

    poc_idx = max(range(n_bins), key=lambda x: bins[x])
    tot = sum(bins, ZERO)
    va_target = tot * Decimal("0.70")
    va = bins[poc_idx]
    li = hi_i = poc_idx
    while va < va_target and (li > 0 or hi_i < n_bins - 1):
        nl = bins[li - 1] if li > 0 else Decimal("-1")
        nh = bins[hi_i + 1] if hi_i < n_bins - 1 else Decimal("-1")
        if nh >= nl and hi_i < n_bins - 1:
            hi_i += 1
            va += bins[hi_i]
        elif li > 0:
            li -= 1
            va += bins[li]
        else:
            break

    poc = lo + (Decimal(poc_idx) + Decimal("0.5")) * step
    vah = lo + Decimal(hi_i + 1) * step
    val = lo + Decimal(li) * step
    return poc, vah, val


def _compute_series_indicators(bars: Sequence[HourlyBar]) -> Tuple[List[float], List[float], List[float], List[float], List[float], List[float]]:
    """Compute strictly causal EMA(800), ATR(14), ADX(14), RSI(14), SMA(72), STD(72)."""
    n = len(bars)
    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]

    ema800 = [closes[0]] * n
    k800 = 2.0 / 801.0
    trs = [highs[0] - lows[0]] + [0.0] * (n - 1)
    pdm = [0.0] * n
    mdm = [0.0] * n
    gains = [0.0] * n
    losses = [0.0] * n

    for i in range(1, n):
        c, h, l = closes[i], highs[i], lows[i]
        pc, ph, pl = closes[i - 1], highs[i - 1], lows[i - 1]
        ema800[i] = c * k800 + ema800[i - 1] * (1.0 - k800)
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - ph, pl - l
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0
        diff = c - pc
        gains[i] = max(0.0, diff)
        losses[i] = max(0.0, -diff)

    p = 14
    atr14 = [0.0] * n
    adx14 = [0.0] * n
    rsi14 = [50.0] * n
    if n > p:
        tr_s = sum(trs[1:p + 1])
        p_s = sum(pdm[1:p + 1])
        m_s = sum(mdm[1:p + 1])
        ag = sum(gains[1:p + 1]) / p
        al = sum(losses[1:p + 1]) / p
        dxs = [0.0] * n
        for i in range(p, n):
            if i > p:
                tr_s = tr_s - tr_s / p + trs[i]
                p_s = p_s - p_s / p + pdm[i]
                m_s = m_s - m_s / p + mdm[i]
                ag = (ag * (p - 1) + gains[i]) / p
                al = (al * (p - 1) + losses[i]) / p
            atr14[i] = tr_s / p
            rsi14[i] = 100.0 if al == 0.0 else (100.0 - 100.0 / (1.0 + ag / al))
            pdi = 100.0 * p_s / tr_s if tr_s > 0.0 else 0.0
            mdi = 100.0 * m_s / tr_s if tr_s > 0.0 else 0.0
            dxs[i] = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0.0 else 0.0
        if n > 2 * p:
            adx_v = sum(dxs[p:2 * p]) / p
            for i in range(2 * p, n):
                if i > 2 * p:
                    adx_v = (adx_v * (p - 1) + dxs[i]) / p
                adx14[i] = adx_v

    sma72 = [closes[0]] * n
    std72 = [0.0] * n
    for i in range(72, n):
        cs = closes[i - 72:i]
        m = sum(cs) / 72.0
        sma72[i] = m
        std72[i] = math.sqrt(sum((x - m) ** 2 for x in cs) / 72.0)

    return ema800, atr14, adx14, rsi14, sma72, std72


class SmcAsymmetricRebelEvaluator:
    """
    Causal 1h SMC_ASYMMETRIC_REBEL signal & macro-regime engine with built-in
    -2.5% daily loss lock and -6.0% max drawdown circuit breakers.
    """

    def __init__(
        self,
        symbol: str = "ETHUSDT",
        daily_loss_limit_pct: Decimal = Decimal("2.5"),
        max_drawdown_limit_pct: Decimal = Decimal("6.0"),
    ):
        self.symbol = symbol.upper()
        self.daily_loss_limit_pct = Decimal(str(daily_loss_limit_pct))
        self.max_drawdown_limit_pct = Decimal(str(max_drawdown_limit_pct))
        self._last_signaled_bar_ts: int = 0
        self.last_snapshot: SmcRebelSnapshot = SmcRebelSnapshot(
            symbol=self.symbol,
            regime="WARMING_UP",
            ema800="0",
            ema800_slope="FLAT",
            poc_72h="0",
            vah_72h="0",
            val_72h="0",
            adx14=0.0,
            rsi14=50.0,
            atr14="0",
            bars_loaded=0,
            last_bar_ts_ms=0,
            circuit_breaker_tripped=False,
            circuit_breaker_reason="",
        )

    def _quantize(self, price: Decimal) -> Decimal:
        sym_cfg = ALL_SUPPORTED_SYMBOLS.get(self.symbol)
        if sym_cfg is not None:
            return sym_cfg.quantize_price(price)
        return price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def check_circuit_breakers(
        self,
        daily_pnl_pct: Decimal = ZERO,
        max_drawdown_pct: Decimal = ZERO,
    ) -> Tuple[bool, str]:
        """Enforce institutional -2.5% daily loss lock and -6.0% max drawdown cap."""
        if daily_pnl_pct <= -self.daily_loss_limit_pct:
            return True, f"Daily loss lock active ({daily_pnl_pct:.2f}% <= -{self.daily_loss_limit_pct}%)"
        if max_drawdown_pct >= self.max_drawdown_limit_pct:
            return True, f"Max drawdown breaker active ({max_drawdown_pct:.2f}% >= {self.max_drawdown_limit_pct}%)"
        return False, ""

    def evaluate_closed_bars(
        self,
        bars: Sequence[HourlyBar],
        entry_price_override: Optional[Decimal] = None,
        contra_mode: bool = False,
        daily_pnl_pct: Decimal = ZERO,
        max_drawdown_pct: Decimal = ZERO,
        allow_repeat_bar: bool = False,
    ) -> Tuple[Optional[TradeSignal], SmcRebelSnapshot]:
        """
        Evaluate the latest CLOSED 1h bar `bars[-1]` strictly causally using `bars[:-1]`
        for the rolling 72h Value Area and full history for EMA(800).
        """
        n = len(bars)
        cb_tripped, cb_reason = self.check_circuit_breakers(daily_pnl_pct, max_drawdown_pct)
        if n < 805:
            snap = SmcRebelSnapshot(
                symbol=self.symbol,
                regime="WARMING_UP",
                ema800="0",
                ema800_slope="FLAT",
                poc_72h="0",
                vah_72h="0",
                val_72h="0",
                adx14=0.0,
                rsi14=50.0,
                atr14="0",
                bars_loaded=n,
                last_bar_ts_ms=bars[-1].open_time_ms if n else 0,
                circuit_breaker_tripped=cb_tripped,
                circuit_breaker_reason=cb_reason,
            )
            self.last_snapshot = snap
            return None, snap

        ema800, atr14, adx14, rsi14, sma72, std72 = _compute_series_indicators(bars)
        idx = n - 1
        b = bars[idx]
        bp = bars[idx - 1]

        e800 = Decimal(str(round(ema800[idx], 6)))
        e800_prev = Decimal(str(round(ema800[idx - 24], 6)))
        atr = Decimal(str(round(atr14[idx], 6)))
        adx = adx14[idx]
        rsi = rsi14[idx]
        m72 = Decimal(str(round(sma72[idx], 6)))
        s72 = Decimal(str(round(std72[idx], 6)))
        poc, vah, val = compute_volume_profile_72h(bars[idx - 72:idx])

        slope_lbl = "RISING" if e800 > e800_prev else ("FALLING" if e800 < e800_prev else "FLAT")
        if b.close > e800 and e800 > e800_prev:
            regime = "BULL_REBEL"
        elif b.close < e800 and e800 < e800_prev:
            regime = "BEAR_SHORT"
        else:
            regime = "NEUTRAL_FLAT"

        hi_band = m72 + Decimal("1.8") * s72
        lo_band = m72 - Decimal("1.8") * s72
        trap_lvl = max(hi_band, vah)
        sweep_lvl = min(lo_band, val)
        ref_px = entry_price_override if (entry_price_override is not None and entry_price_override > ZERO) else b.close
        ref_f = float(ref_px) if ref_px > ZERO else 1.0
        val_dist = ((float(val) - ref_f) / ref_f) * 100.0
        trap_dist = ((float(trap_lvl) - ref_f) / ref_f) * 100.0
        sweep_dist = ((float(sweep_lvl) - ref_f) / ref_f) * 100.0

        if cb_tripped:
            next_summary = f"HALTED: {cb_reason}"
        elif regime == "NEUTRAL_FLAT":
            next_summary = f"CASH: Close ${self._quantize(ref_px)} vs EMA800 ${self._quantize(e800)} ({slope_lbl}) disagree"
        elif regime == "BULL_REBEL":
            next_summary = (
                f"LONG Sweep < ${self._quantize(sweep_lvl)} ({sweep_dist:+.2f}%) + Green Reclaim + RSI<45 (now {rsi:.1f})"
            )
        else:
            adx_tag = f"ADX {adx:.1f}/20" + (" OK" if adx >= 20.0 else " LOW")
            next_summary = (
                f"SHORT Breakdown < VAL ${self._quantize(val)} ({val_dist:+.2f}%, {adx_tag}) "
                f"or Bounce Trap > ${self._quantize(trap_lvl)} ({trap_dist:+.2f}%, RSI>55)"
            )

        snap = SmcRebelSnapshot(
            symbol=self.symbol,
            cluster=get_symbol_cluster(self.symbol),
            last_price=str(self._quantize(ref_px)),
            regime=regime,
            ema800=str(self._quantize(e800)),
            ema800_slope=slope_lbl,
            poc_72h=str(self._quantize(poc)),
            vah_72h=str(self._quantize(vah)),
            val_72h=str(self._quantize(val)),
            hi_band_18=str(self._quantize(hi_band)),
            lo_band_18=str(self._quantize(lo_band)),
            adx14=adx,
            rsi14=rsi,
            atr14=str(self._quantize(atr)),
            bars_loaded=n,
            last_bar_ts_ms=b.open_time_ms,
            val_dist_pct=val_dist,
            trap_level=str(self._quantize(trap_lvl)),
            trap_dist_pct=trap_dist,
            sweep_level=str(self._quantize(sweep_lvl)),
            sweep_dist_pct=sweep_dist,
            next_trigger_summary=next_summary,
            active_setup_tag="",
            circuit_breaker_tripped=cb_tripped,
            circuit_breaker_reason=cb_reason,
        )
        self.last_snapshot = snap

        if cb_tripped or atr <= ZERO or s72 <= ZERO or regime == "NEUTRAL_FLAT":
            return None, snap
        if not allow_repeat_bar and b.open_time_ms <= self._last_signaled_bar_ts:
            return None, snap

        entry_q = self._quantize(entry_price_override if entry_price_override is not None else b.close)
        direction: Optional[str] = None
        stop_loss = ZERO
        take_profit = ZERO
        setup_tag = ""

        if regime == "BULL_REBEL":
            lo_band = m72 - Decimal("1.8") * s72
            if b.low < min(lo_band, val) and b.close > b.open and rsi < 45.0:
                stop_loss = self._quantize(b.low - Decimal("1.5") * atr)
                risk = entry_q - stop_loss
                if risk > ZERO:
                    take_profit = self._quantize(max(m72, vah, entry_q + Decimal("1.6") * risk))
                    direction = "LONG"
                    setup_tag = "BULL_REBEL_SWEEP"
        elif regime == "BEAR_SHORT":
            hi_band = m72 + Decimal("1.8") * s72
            if adx >= 20.0 and b.close < val and bp.close >= val:
                stop_loss = self._quantize(max(poc, entry_q + Decimal("1.5") * atr))
                risk = stop_loss - entry_q
                if risk > ZERO:
                    take_profit = self._quantize(entry_q - Decimal("2.0") * risk)
                    direction = "SHORT"
                    setup_tag = "BEAR_VAL_BREAKDOWN"
            elif b.high > max(hi_band, vah) and b.close < b.open and rsi > 55.0:
                stop_loss = self._quantize(b.high + Decimal("1.5") * atr)
                risk = stop_loss - entry_q
                if risk > ZERO:
                    take_profit = self._quantize(min(m72, val, entry_q - Decimal("1.6") * risk))
                    direction = "SHORT"
                    setup_tag = "BEAR_BOUNCE_TRAP"

        if direction is None:
            return None, snap

        risk_mag = abs(entry_q - stop_loss)
        reward_mag = abs(take_profit - entry_q)
        if risk_mag <= ZERO or reward_mag <= ZERO:
            return None, snap

        raw_direction = direction
        if contra_mode:
            direction = "LONG" if raw_direction == "SHORT" else "SHORT"
            if direction == "LONG":
                stop_loss = self._quantize(entry_q - risk_mag)
                take_profit = self._quantize(entry_q + reward_mag)
                if not (stop_loss < entry_q < take_profit):
                    return None, snap
            else:
                stop_loss = self._quantize(entry_q + risk_mag)
                take_profit = self._quantize(entry_q - reward_mag)
                if not (take_profit < entry_q < stop_loss):
                    return None, snap

        rr_ratio = (abs(take_profit - entry_q) / abs(entry_q - stop_loss)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        zone_side = "SUPPORT" if raw_direction == "LONG" else "RESISTANCE"
        hvn_zone = HvnZone(
            price_low=self._quantize(val),
            price_high=self._quantize(vah),
            center_price=self._quantize(poc),
            volume=b.volume,
            z_score=2.0,
            side=zone_side,
        )
        dom_wall = DomWallStatus(
            side="BID" if raw_direction == "LONG" else "ASK",
            price=self._quantize(val if raw_direction == "LONG" else vah),
            size=b.volume,
            median_depth=b.volume,
            wall_multiplier=3.0,
            lifetime_ms=3600000,
            cancel_to_fill_ratio=0.0,
            dom_score=0.85,
            is_valid=True,
            is_spoofed=False,
            reason=f"72h Value Area {setup_tag}",
        )
        absorption = AbsorptionEvent(
            side=raw_direction,
            cumulative_delta=b.volume if raw_direction == "LONG" else -b.volume,
            total_volume=b.volume,
            price_displacement=abs(b.close - b.open),
            absorption_efficiency=2.0,
            wick_concentration=0.5,
            is_triggered=True,
            reason=f"{setup_tag} (RSI={rsi:.1f}, ADX={adx:.1f})",
        )
        prefix = f"[CONTRA] {direction} (from {raw_direction}) " if contra_mode else ""
        rationale = (
            f"{prefix}[SMC_REBEL:{setup_tag}] {direction} @ ${entry_q} | "
            f"Macro {regime} (33d EMA ${snap.ema800}) | 72h POC ${snap.poc_72h} | R:R {rr_ratio}x"
        )
        self._last_signaled_bar_ts = b.open_time_ms
        snap = SmcRebelSnapshot(
            **{
                **snap.__dict__,
                "active_setup_tag": setup_tag,
                "next_trigger_summary": f"TRIGGERED {setup_tag} ({direction} @ ${entry_q}, R:R {rr_ratio}x)",
            }
        )
        self.last_snapshot = snap
        signal = TradeSignal(
            symbol=self.symbol,
            direction=direction,
            entry_price=entry_q,
            stop_loss=stop_loss,
            take_profit=take_profit,
            reward_risk_ratio=rr_ratio,
            confidence=Decimal("0.80"),
            hvn_zone=hvn_zone,
            dom_wall=dom_wall,
            absorption=absorption,
            timestamp_ms=int(time.time() * 1000) if entry_price_override is not None else b.open_time_ms,
            rationale=rationale,
        )
        return signal, snap


class CachedHourlyBarProvider:
    """
    15-minute cached Binance public USD-M Futures 1h kline provider routed through
    `shared_market_cache.get_shared_klines()` with global 418/429 IP backoff protection.
    Never called inside UI polling routes; refreshes only inside the background runner loop.
    """

    KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"

    def __init__(self, ttl_sec: int = 900, target_bars: int = 950):
        self.ttl_sec = max(60, int(ttl_sec))
        self.target_bars = max(820, int(target_bars))
        self._cache: Dict[str, Tuple[float, List[HourlyBar]]] = {}
        self._last_error_ts: Dict[str, float] = {}

    def get_closed_bars(self, symbol: str, force: bool = False) -> List[HourlyBar]:
        sym = symbol.upper()
        now = time.time()
        cached = self._cache.get(sym)
        if not force and cached and (now - cached[0]) < self.ttl_sec:
            return cached[1]
        # Obey global Binance 418/429 IP backoff and per-symbol error cooldown (180s)
        if is_binance_ip_backed_off():
            return cached[1] if cached else []
        if not force and (now - self._last_error_ts.get(sym, 0.0)) < 180.0:
            return cached[1] if cached else []

        try:
            limit = min(1000, self.target_bars + 1)
            raw = get_shared_klines(
                symbol=sym,
                interval="1h",
                limit=limit,
                ttl_seconds=0 if force else self.ttl_sec,
                timeout=15,
            )
            if not isinstance(raw, list) or len(raw) < 2:
                return cached[1] if cached else []
            closed_raw = raw[:-1]  # strictly closed 1h candles only (zero lookahead)
            bars = [
                HourlyBar(
                    open_time_ms=int(r[0]),
                    open=Decimal(str(r[1])),
                    high=Decimal(str(r[2])),
                    low=Decimal(str(r[3])),
                    close=Decimal(str(r[4])),
                    volume=Decimal(str(r[5])),
                )
                for r in closed_raw
            ]
            self._cache[sym] = (now, bars)
            return bars
        except Exception as err:
            self._last_error_ts[sym] = now
            logger.warning("[SMC_REBEL] 1h kline refresh skipped for %s (180s cooldown): %s", sym, err)
            return cached[1] if cached else []


def run_smc_1h_walkforward_validation(
    bars: Sequence[HourlyBar],
    symbol: str = "ETHUSDT",
    fee_mode: str = "MAKER_EDGE",
    risk_pct: Decimal = Decimal("0.0075"),
    max_leverage: Decimal = Decimal("3"),
) -> Dict[str, Any]:
    """
    Strictly causal 70/30 In-Sample / Out-of-Sample walk-forward validator for Tri-Lens v3.0
    using conservative SL-first exit tie-breaking and Decimal accounting.
    """
    n = len(bars)
    if n < 850:
        return {
            "symbol": symbol.upper(),
            "mode": "TRI_LENS_1H_WALKFORWARD",
            "verdict": "INSUFFICIENT_BARS",
            "bars_analyzed": n,
            "is_metrics": {},
            "oos_metrics": {},
            "full_metrics": {},
        }

    fee_win_rt = Decimal("0.0004") if fee_mode.upper() == "MAKER_EDGE" else Decimal("0.0010")
    fee_loss_rt = Decimal("0.0007") if fee_mode.upper() == "MAKER_EDGE" else Decimal("0.0010")
    ema800, atr14, adx14, rsi14, sma72, std72 = _compute_series_indicators(bars)
    split_idx = 805 + int((n - 805) * 0.70)

    def _run_slice(start_i: int, end_i: int) -> Dict[str, Any]:
        eq = Decimal("1000")
        peak = eq
        max_dd_pct = 0.0
        wins_usd = ZERO
        losses_usd = ZERO
        n_wins = 0
        n_trades = 0
        pos = None  # (direction, entry, sl, tp, qty)

        for i in range(start_i, end_i):
            b = bars[i]
            bp = bars[i - 1]
            if pos is not None:
                d, entry, sl, tp, qty = pos
                exit_px = None
                is_sl = False
                if d == "LONG":
                    if b.low <= sl:
                        exit_px, is_sl = sl, True
                    elif b.high >= tp:
                        exit_px = tp
                else:
                    if b.high >= sl:
                        exit_px, is_sl = sl, True
                    elif b.low <= tp:
                        exit_px = tp
                if exit_px is not None:
                    gross = (exit_px - entry) * qty if d == "LONG" else (entry - exit_px) * qty
                    fee_rate = fee_loss_rt if is_sl else fee_win_rt
                    net = gross - (entry * qty * fee_rate)
                    eq += net
                    if eq > peak:
                        peak = eq
                    dd_pct = float((peak - eq) / peak * Decimal("100")) if peak > ZERO else 0.0
                    if dd_pct > max_dd_pct:
                        max_dd_pct = dd_pct
                    n_trades += 1
                    if net > ZERO:
                        wins_usd += net
                        n_wins += 1
                    else:
                        losses_usd += abs(net)
                    pos = None
                continue

            atr_f, s72_f = atr14[i], std72[i]
            if atr_f <= 0 or s72_f <= 0:
                continue
            e800 = Decimal(str(round(ema800[i], 6)))
            e800_prev = Decimal(str(round(ema800[i - 24], 6)))
            if b.close > e800 and e800 > e800_prev:
                regime = "BULL_REBEL"
            elif b.close < e800 and e800 < e800_prev:
                regime = "BEAR_SHORT"
            else:
                continue

            poc, vah, val = compute_volume_profile_72h(bars[i - 72 : i])
            m72 = Decimal(str(round(sma72[i], 6)))
            s72 = Decimal(str(round(s72_f, 6)))
            atr = Decimal(str(round(atr_f, 6)))
            adx, rsi = adx14[i], rsi14[i]

            direction = None
            sl = ZERO
            tp = ZERO
            if regime == "BULL_REBEL":
                lo_band = m72 - Decimal("1.8") * s72
                if b.low < min(lo_band, val) and b.close > b.open and rsi < 45.0:
                    sl = b.low - Decimal("1.5") * atr
                    risk = b.close - sl
                    if risk > ZERO:
                        tp = max(m72, vah, b.close + Decimal("1.6") * risk)
                        direction = "LONG"
            else:
                hi_band = m72 + Decimal("1.8") * s72
                if adx >= 20.0 and b.close < val and bp.close >= val:
                    sl = max(poc, b.close + Decimal("1.5") * atr)
                    risk = sl - b.close
                    if risk > ZERO:
                        tp = b.close - Decimal("2.0") * risk
                        direction = "SHORT"
                elif b.high > max(hi_band, vah) and b.close < b.open and rsi > 55.0:
                    sl = b.high + Decimal("1.5") * atr
                    risk = sl - b.close
                    if risk > ZERO:
                        tp = min(m72, val, b.close - Decimal("1.6") * risk)
                        direction = "SHORT"

            if direction is not None:
                stop_dist = abs(b.close - sl)
                if stop_dist > ZERO and b.close > ZERO:
                    qty = min((eq * risk_pct) / stop_dist, (eq * max_leverage) / b.close)
                    pos = (direction, b.close, sl, tp, qty)

        ret_pct = float((eq - Decimal("1000")) / Decimal("10"))
        pf = float(wins_usd / losses_usd) if losses_usd > ZERO else (9.99 if wins_usd > ZERO else 0.0)
        wr = (n_wins / n_trades * 100.0) if n_trades else 0.0
        return {
            "trades": n_trades,
            "win_rate_pct": round(wr, 1),
            "return_pct": round(ret_pct, 2),
            "profit_factor": round(pf, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
        }

    is_m = _run_slice(805, split_idx)
    oos_m = _run_slice(split_idx, n)
    full_m = _run_slice(805, n)
    if full_m["trades"] < 3:
        verdict = "INSUFFICIENT_SAMPLE"
    elif full_m["return_pct"] > 0 and full_m["profit_factor"] >= 1.25 and full_m["max_drawdown_pct"] <= 8.0:
        verdict = "PASS"
    else:
        verdict = "REJECT"

    return {
        "symbol": symbol.upper(),
        "mode": "TRI_LENS_1H_WALKFORWARD",
        "fee_mode": fee_mode.upper(),
        "bars_analyzed": n,
        "verdict": verdict,
        "is_metrics": is_m,
        "oos_metrics": oos_m,
        "full_metrics": full_m,
    }
