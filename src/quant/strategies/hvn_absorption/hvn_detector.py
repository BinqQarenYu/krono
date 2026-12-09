"""
src/quant/strategies/hvn_absorption/hvn_detector.py — Gate 1: Structural Location (HVN).

Computes rolling Volume-at-Price histograms from executed trades and classifies
High Volume Nodes (HVNs) via dynamic Z-score thresholds:
    Z_i = (V_i - mu_V) / (sigma_V + eps)

Strictly uses Decimal for prices, bin bounds, and volume sums.
"""

from collections import deque
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any, Deque, Dict, List, Optional, Tuple

from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.volume_profile import VolumeProfileSnapshot
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.models import HvnZone


ZERO = Decimal("0")
TWO = Decimal("2")


class DynamicHvnDetector:
    """Rolling Volume Profile HVN detector & 1-minute ATR tracker (1s compressed buckets)."""

    def __init__(self, config: HvnAbsorptionConfig):
        self.cfg = config
        # 1-second compressed volume-at-price ring buffer: (sec_idx, {price: volume})
        self._sec_buckets: Deque[Tuple[int, Dict[Decimal, Decimal]]] = deque(
            maxlen=max(60, self.cfg.rolling_profile_window_sec)
        )
        self._price_vols: Dict[Decimal, Decimal] = {}
        self._total_trades: int = 0
        self._dirty_ticks: int = 0
        self._minute_bars: Deque[Tuple[int, Decimal, Decimal, Decimal]] = deque(maxlen=120)
        self._current_minute_bucket: Optional[int] = None
        self._bar_high: Decimal = ZERO
        self._bar_low: Decimal = ZERO
        self._bar_close: Decimal = ZERO
        self._cached_hvns: List[HvnZone] = []
        self._last_eval_ms: int = 0
        self._ema_price: Optional[Decimal] = None

    def update_config(self, config: HvnAbsorptionConfig) -> None:
        self.cfg = config
        self._dirty_ticks = 999

    def ingest_trade(self, trade: AggTradeEvent) -> None:
        """Ingest an executed trade tick into 1s compressed buckets and 1m ATR bars."""
        if trade.price <= ZERO or trade.quantity <= ZERO:
            return
        sec_idx = trade.timestamp_ms // 1000
        if self._sec_buckets and self._sec_buckets[-1][0] == sec_idx:
            bucket_map = self._sec_buckets[-1][1]
            bucket_map[trade.price] = bucket_map.get(trade.price, ZERO) + trade.quantity
        else:
            if len(self._sec_buckets) == self._sec_buckets.maxlen:
                _, evicted_map = self._sec_buckets[0]
                self._subtract_bucket_from_totals(evicted_map)
            self._sec_buckets.append((sec_idx, {trade.price: trade.quantity}))

        self._price_vols[trade.price] = self._price_vols.get(trade.price, ZERO) + trade.quantity
        self._total_trades += 1
        self._dirty_ticks += 1
        if self._ema_price is None:
            self._ema_price = trade.price
        else:
            alpha = Decimal("0.05")
            self._ema_price = (alpha * trade.price) + ((Decimal("1") - alpha) * self._ema_price)
        self._prune_expired_trades(trade.timestamp_ms)
        self._update_minute_bar(trade)

    def _subtract_bucket_from_totals(self, bucket_map: Dict[Decimal, Decimal]) -> None:
        for p, q in bucket_map.items():
            rem = self._price_vols.get(p, ZERO) - q
            if rem <= ZERO:
                self._price_vols.pop(p, None)
            else:
                self._price_vols[p] = rem

    def _prune_expired_trades(self, now_ms: int) -> None:
        cutoff_sec = (now_ms // 1000) - self.cfg.rolling_profile_window_sec
        while self._sec_buckets and self._sec_buckets[0][0] < cutoff_sec:
            _, expired_map = self._sec_buckets.popleft()
            self._subtract_bucket_from_totals(expired_map)

    def _update_minute_bar(self, trade: AggTradeEvent) -> None:
        minute_idx = trade.timestamp_ms // 60000
        if self._current_minute_bucket is None:
            self._current_minute_bucket = minute_idx
            self._bar_high = trade.price
            self._bar_low = trade.price
            self._bar_close = trade.price
            return

        if minute_idx == self._current_minute_bucket:
            if trade.price > self._bar_high:
                self._bar_high = trade.price
            if trade.price < self._bar_low:
                self._bar_low = trade.price
            self._bar_close = trade.price
        else:
            self._minute_bars.append((
                self._current_minute_bucket,
                self._bar_high,
                self._bar_low,
                self._bar_close,
            ))
            self._current_minute_bucket = minute_idx
            self._bar_high = trade.price
            self._bar_low = trade.price
            self._bar_close = trade.price

    def compute_atr_1m(self, period: int = 14) -> Decimal:
        """Compute 1-minute Average True Range in Decimal."""
        bars = list(self._minute_bars)
        if self._current_minute_bucket is not None and self._bar_high > ZERO:
            bars.append((self._current_minute_bucket, self._bar_high, self._bar_low, self._bar_close))

        if len(bars) < 2:
            if len(bars) == 1:
                span = bars[0][1] - bars[0][2]
                return max(span, self.cfg.tick_size)
            return self.cfg.tick_size * Decimal("10")

        trs: List[Decimal] = []
        recent = bars[-(period + 1):]
        for idx in range(1, len(recent)):
            _, hi, lo, _ = recent[idx]
            prev_close = recent[idx - 1][3]
            tr = max(hi - lo, abs(hi - prev_close), abs(lo - prev_close))
            trs.append(tr)

        if not trs:
            return self.cfg.tick_size * Decimal("10")
        atr = sum(trs, ZERO) / Decimal(len(trs))
        return max(atr, self.cfg.tick_size)

    def _effective_z_threshold(self) -> float:
        """Auto-scale HVN Z-score sensitivity when mode == AUTO_ADAPTIVE."""
        base_z = self.cfg.hvn_z_score
        if self.cfg.mode != "AUTO_ADAPTIVE":
            return base_z
        # Slightly tighten threshold in thin samples, loosen slightly in deep sessions
        n_trades = self._total_trades
        if n_trades < 100:
            return max(1.1, base_z - 0.15)
        if n_trades > 5000:
            return min(2.5, base_z + 0.15)
        return base_z

    def detect_hvns(
        self,
        current_price: Decimal,
        prior_profile: Optional[VolumeProfileSnapshot] = None,
        now_ms: int = 0,
    ) -> List[HvnZone]:
        """
        Detect active Supply (Resistance) and Demand (Support) HVNs relative to `current_price`.
        Rebuilds full profile histogram at most every 500ms or 25 ticks for O(1) amortized hot path.
        """
        if (
            self._cached_hvns
            and now_ms > 0
            and (now_ms - self._last_eval_ms) < 500
            and self._dirty_ticks < 25
        ):
            # Re-classify cached zone sides in O(zones) without rescanning buckets
            reclassified: List[HvnZone] = []
            for z in self._cached_hvns:
                side = self._classify_zone_side(z.price_low, z.price_high, z.center_price, current_price)
                if side != z.side:
                    reclassified.append(HvnZone(
                        price_low=z.price_low,
                        price_high=z.price_high,
                        center_price=z.center_price,
                        volume=z.volume,
                        z_score=z.z_score,
                        side=side,
                    ))
                else:
                    reclassified.append(z)
            self._cached_hvns = reclassified
            return self._cached_hvns

        zones: List[HvnZone] = []
        if self._total_trades >= 10 and self._sec_buckets:
            zones.extend(self._build_rolling_hvns(current_price))

        if prior_profile is not None and prior_profile.avg_bin_volume > ZERO:
            zones.extend(self._extract_prior_profile_hvns(current_price, prior_profile))

        # Deduplicate close HVN centers within 2 ticks
        deduped: List[HvnZone] = []
        min_gap = self.cfg.tick_size * TWO
        for z in sorted(zones, key=lambda x: x.z_score, reverse=True):
            if not any(abs(z.center_price - ex.center_price) <= min_gap for ex in deduped):
                deduped.append(z)

        self._cached_hvns = sorted(deduped, key=lambda x: x.center_price)
        self._last_eval_ms = now_ms
        self._dirty_ticks = 0
        return self._cached_hvns

    def _build_rolling_hvns(self, current_price: Decimal) -> List[HvnZone]:
        price_vols = self._price_vols
        if len(price_vols) < 2:
            return []

        p_min = min(price_vols.keys())
        p_max = max(price_vols.keys())
        span = p_max - p_min
        if span <= ZERO:
            return []

        n_bins = max(10, self.cfg.rolling_profile_bins)
        bin_size = max(span / Decimal(n_bins), self.cfg.tick_size)
        bins: List[Decimal] = [ZERO] * n_bins

        for price, qty in price_vols.items():
            idx = int((price - p_min) / bin_size)
            idx = max(0, min(n_bins - 1, idx))
            bins[idx] += qty

        vols_f = [float(v) for v in bins]
        mean_v = sum(vols_f) / len(vols_f)
        var_v = sum((v - mean_v) ** 2 for v in vols_f) / len(vols_f)
        std_v = math.sqrt(var_v)
        eps = 1e-9

        z_thresh = self._effective_z_threshold()
        hvns: List[HvnZone] = []
        for idx, vol in enumerate(bins):
            z_score = (float(vol) - mean_v) / (std_v + eps)
            if z_score < z_thresh or vol <= ZERO:
                continue
            low = (p_min + bin_size * Decimal(idx)).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            high = (low + bin_size).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            center = ((low + high) / TWO).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            side = self._classify_zone_side(low, high, center, current_price)
            hvns.append(HvnZone(
                price_low=low,
                price_high=high,
                center_price=center,
                volume=vol,
                z_score=z_score,
                side=side,
            ))
        return hvns

    def _extract_prior_profile_hvns(
        self,
        current_price: Decimal,
        snap: VolumeProfileSnapshot,
    ) -> List[HvnZone]:
        vols_f = [float(v) for v in snap.bin_volumes]
        if not vols_f:
            return []
        mean_v = sum(vols_f) / len(vols_f)
        std_v = math.sqrt(sum((v - mean_v) ** 2 for v in vols_f) / len(vols_f))
        z_thresh = self._effective_z_threshold()
        hvns: List[HvnZone] = []
        for idx, vol in enumerate(snap.bin_volumes):
            z_score = (float(vol) - mean_v) / (std_v + 1e-9)
            if z_score < z_thresh or vol <= ZERO:
                continue
            low = (snap.session_low + snap.bin_size * Decimal(idx)).quantize(
                self.cfg.tick_size, rounding=ROUND_HALF_UP
            )
            high = (low + snap.bin_size).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            center = ((low + high) / TWO).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            side = self._classify_zone_side(low, high, center, current_price)
            hvns.append(HvnZone(
                price_low=low,
                price_high=high,
                center_price=center,
                volume=vol,
                z_score=z_score,
                side=side,
            ))
        return hvns

    def _classify_zone_side(
        self,
        low: Decimal,
        high: Decimal,
        center: Decimal,
        current_price: Decimal,
    ) -> str:
        """Classify HVN as RESISTANCE or SUPPORT using strict bounds + EMA approach direction when inside."""
        if current_price < low:
            return "RESISTANCE"
        if current_price > high:
            return "SUPPORT"
        if self._ema_price is not None and self._ema_price != current_price:
            return "SUPPORT" if self._ema_price > current_price else "RESISTANCE"
        return "RESISTANCE" if center >= current_price else "SUPPORT"

    def find_nearest_zones(
        self,
        current_price: Decimal,
        hvns: List[HvnZone],
    ) -> Tuple[Optional[HvnZone], Optional[HvnZone]]:
        """Return (nearest_resistance, nearest_support)."""
        res = [z for z in hvns if z.side == "RESISTANCE"]
        sup = [z for z in hvns if z.side == "SUPPORT"]
        nearest_res = min(res, key=lambda z: abs(z.center_price - current_price)) if res else None
        nearest_sup = min(sup, key=lambda z: abs(current_price - z.center_price)) if sup else None
        return nearest_res, nearest_sup

    def compute_gate_readiness(
        self,
        current_price: Decimal,
        nearest_res: Optional[HvnZone],
        nearest_sup: Optional[HvnZone],
        atr_1m: Decimal,
    ) -> Tuple[float, Optional[HvnZone], float]:
        """
        Compute Gate 1 readiness (0..100%), active zone if within proximity, and distance in ATR.
        """
        candidates: List[Tuple[Decimal, HvnZone]] = []
        for z in (nearest_res, nearest_sup):
            if z is not None:
                if z.price_low <= current_price <= z.price_high:
                    dist = ZERO
                else:
                    dist = min(abs(current_price - z.price_low), abs(current_price - z.price_high))
                candidates.append((dist, z))

        if not candidates or atr_1m <= ZERO:
            return 0.0, None, 99.0

        min_dist, closest_zone = min(candidates, key=lambda item: item[0])
        dist_atr = float(min_dist / atr_1m)
        prox_limit = max(0.1, self.cfg.min_zone_proximity_atr)

        if dist_atr <= prox_limit:
            readiness = 100.0 - (dist_atr / prox_limit) * 20.0
            return readiness, closest_zone, dist_atr

        # Decay smoothly outside proximity zone
        readiness = max(0.0, 80.0 * math.exp(-(dist_atr - prox_limit)))
        return readiness, None, dist_atr

    def find_opposing_hvn_target(
        self,
        direction: str,
        entry_price: Decimal,
        hvns: List[HvnZone],
    ) -> Optional[HvnZone]:
        """Target nearest opposing HVN liquidity shelf for Take-Profit."""
        if direction == "SHORT":
            targets = [z for z in hvns if z.center_price < entry_price]
            return max(targets, key=lambda z: z.center_price) if targets else None
        targets = [z for z in hvns if z.center_price > entry_price]
        return min(targets, key=lambda z: z.center_price) if targets else None

    def compute_profile_overlay(self) -> Dict[str, Any]:
        """
        Compute Volume-at-Price bins, Point of Control (POC), and 70% Value Area (VAH/VAL)
        for live Neural Forecaster chart rendering.
        """
        price_vols = self._price_vols
        if len(price_vols) < 2:
            return {"poc_price": None, "vah_price": None, "val_price": None, "bins": []}

        p_min = min(price_vols.keys())
        p_max = max(price_vols.keys())
        span = p_max - p_min
        if span <= ZERO:
            return {"poc_price": None, "vah_price": None, "val_price": None, "bins": []}

        n_bins = max(10, min(50, self.cfg.rolling_profile_bins))
        bin_size = max(span / Decimal(n_bins), self.cfg.tick_size)
        bins: List[Decimal] = [ZERO] * n_bins

        for price, qty in price_vols.items():
            idx = int((price - p_min) / bin_size)
            idx = max(0, min(n_bins - 1, idx))
            bins[idx] += qty

        total_vol = sum(bins, ZERO)
        if total_vol <= ZERO:
            return {"poc_price": None, "vah_price": None, "val_price": None, "bins": []}

        poc_idx = max(range(n_bins), key=lambda i: bins[i])
        va_target = total_vol * Decimal("0.70")
        va_vol = bins[poc_idx]
        lo_idx, hi_idx = poc_idx, poc_idx
        while va_vol < va_target and (lo_idx > 0 or hi_idx < n_bins - 1):
            next_lo = bins[lo_idx - 1] if lo_idx > 0 else Decimal("-1")
            next_hi = bins[hi_idx + 1] if hi_idx < n_bins - 1 else Decimal("-1")
            if next_hi >= next_lo and hi_idx < n_bins - 1:
                hi_idx += 1
                va_vol += bins[hi_idx]
            elif lo_idx > 0:
                lo_idx -= 1
                va_vol += bins[lo_idx]
            else:
                break

        vols_f = [float(v) for v in bins]
        mean_v = sum(vols_f) / len(vols_f)
        std_v = math.sqrt(sum((v - mean_v) ** 2 for v in vols_f) / len(vols_f))
        z_thresh = self._effective_z_threshold()

        def _bounds(i: int) -> Tuple[Decimal, Decimal, Decimal]:
            low = (p_min + bin_size * Decimal(i)).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            high = (low + bin_size).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            center = ((low + high) / TWO).quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)
            return low, high, center

        _, _, poc_price = _bounds(poc_idx)
        _, vah_price, _ = _bounds(hi_idx)
        val_price, _, _ = _bounds(lo_idx)

        out_bins: List[Dict[str, Any]] = []
        for i, vol in enumerate(bins):
            if vol <= ZERO:
                continue
            low, high, center = _bounds(i)
            z_score = (float(vol) - mean_v) / (std_v + 1e-9)
            out_bins.append({
                "price_low": str(low),
                "price_high": str(high),
                "center_price": str(center),
                "volume": str(vol),
                "z_score": round(z_score, 2),
                "in_value_area": lo_idx <= i <= hi_idx,
                "is_hvn": z_score >= z_thresh,
                "is_poc": i == poc_idx,
            })

        return {
            "poc_price": str(poc_price),
            "vah_price": str(vah_price),
            "val_price": str(val_price),
            "bins": out_bins,
        }
