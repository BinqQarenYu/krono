"""
src/quant/strategies/hvn_absorption/dom_guard.py — Gate 2: Passive Liquidity & Anti-Spoofing Guard.

Detects resting limit order walls relative to rolling median top-N book depth
and invalidates spoofed walls whose size cancels/vanishes before absorbing trades.
"""

from collections import deque
from dataclasses import dataclass
from decimal import Decimal
import math
from statistics import median
from typing import Deque, Dict, List, Optional, Tuple

from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.models import DomWallStatus, HvnZone


ZERO = Decimal("0")


@dataclass
class _LevelLifecycle:
    side: str
    price: Decimal
    first_seen_ms: int
    last_seen_ms: int
    current_size: Decimal
    peak_size: Decimal
    filled_volume: Decimal = ZERO
    cancelled_volume: Decimal = ZERO


class DomAntiSpoofGuard:
    """Tracks top-N order-book walls, persistence lifetime, and cancel-to-fill ratios."""

    def __init__(self, config: HvnAbsorptionConfig):
        self.cfg = config
        self._median_depth_history: Deque[Decimal] = deque(maxlen=120)
        self._ask_levels: Dict[Decimal, _LevelLifecycle] = {}
        self._bid_levels: Dict[Decimal, _LevelLifecycle] = {}
        self._recent_spoof_event: Optional[Tuple[int, str]] = None

    def update_config(self, config: HvnAbsorptionConfig) -> None:
        self.cfg = config

    def record_trade(self, trade: AggTradeEvent) -> None:
        """Credit executed volume against resting Bid (market sell) or Ask (market buy)."""
        levels = self._bid_levels if trade.is_buyer_maker else self._ask_levels
        lvl = levels.get(trade.price)
        if lvl is not None:
            lvl.filled_volume += trade.quantity

    def ingest_depth(
        self,
        top_bids: List[Tuple[Decimal, Decimal]],
        top_asks: List[Tuple[Decimal, Decimal]],
        timestamp_ms: int,
    ) -> Decimal:
        """
        Update rolling median book depth and per-level lifecycle tracking.
        Returns current rolling median depth per level.
        """
        n = max(1, self.cfg.dom_top_levels)
        bids = [(Decimal(str(p)), Decimal(str(q))) for p, q in top_bids[:n]]
        asks = [(Decimal(str(p)), Decimal(str(q))) for p, q in top_asks[:n]]

        sizes = [float(q) for _, q in bids + asks if q > ZERO]
        if sizes:
            med = Decimal(str(round(median(sizes), 8)))
            self._median_depth_history.append(med)

        rolling_med = self.current_median_depth()
        self._update_side_lifecycle(self._bid_levels, bids, "BID", timestamp_ms, rolling_med)
        self._update_side_lifecycle(self._ask_levels, asks, "ASK", timestamp_ms, rolling_med)
        return rolling_med

    def current_median_depth(self) -> Decimal:
        if not self._median_depth_history:
            return Decimal("1")
        vals = sorted(self._median_depth_history)
        return vals[len(vals) // 2]

    def _update_side_lifecycle(
        self,
        book_map: Dict[Decimal, _LevelLifecycle],
        levels: List[Tuple[Decimal, Decimal]],
        side: str,
        timestamp_ms: int,
        rolling_med: Decimal,
    ) -> None:
        seen_prices = set()
        wall_threshold = rolling_med * Decimal(str(self.cfg.dom_wall_multiplier))

        for price, qty in levels:
            seen_prices.add(price)
            existing = book_map.get(price)
            if existing is None:
                book_map[price] = _LevelLifecycle(
                    side=side,
                    price=price,
                    first_seen_ms=timestamp_ms,
                    last_seen_ms=timestamp_ms,
                    current_size=qty,
                    peak_size=qty,
                )
            else:
                delta_qty = existing.current_size - qty
                if delta_qty > ZERO:
                    # Size reduction not matched by executed fills is cancellation
                    unexplained_drop = max(ZERO, delta_qty - existing.filled_volume)
                    existing.cancelled_volume += unexplained_drop
                    if (
                        existing.peak_size >= wall_threshold
                        and qty < wall_threshold
                        and existing.filled_volume < existing.peak_size * Decimal("0.25")
                    ):
                        age_ms = max(0, timestamp_ms - existing.first_seen_ms)
                        self._recent_spoof_event = (
                            timestamp_ms,
                            f"{side} wall at {price} pulled after {age_ms}ms with minimal fill",
                        )
                existing.current_size = qty
                existing.last_seen_ms = timestamp_ms
                if qty > existing.peak_size:
                    existing.peak_size = qty

        # Detect vanished walls (spoof pulls)
        to_delete: List[Decimal] = []
        for price, existing in book_map.items():
            if price not in seen_prices:
                if existing.peak_size >= wall_threshold and existing.filled_volume < existing.peak_size * Decimal("0.25"):
                    age_ms = max(0, timestamp_ms - existing.first_seen_ms)
                    self._recent_spoof_event = (
                        timestamp_ms,
                        f"{side} wall at {price} pulled after {age_ms}ms with minimal fill",
                    )
                to_delete.append(price)
        for price in to_delete:
            del book_map[price]

    def evaluate_zone_wall(
        self,
        hvn_zone: Optional[HvnZone],
        current_price: Decimal,
        timestamp_ms: int,
    ) -> Optional[DomWallStatus]:
        """
        Confirm whether a valid passive DOM wall aligns with the active HVN zone:
        - Resistance HVN -> stacked Ask wall at or immediately above HVN
        - Support HVN    -> stacked Bid wall at or immediately below HVN
        """
        if hvn_zone is None:
            return None

        rolling_med = self.current_median_depth()
        if rolling_med <= ZERO:
            return None

        tolerance = max(self.cfg.tick_size * Decimal("5"), (hvn_zone.price_high - hvn_zone.price_low))
        if hvn_zone.side == "RESISTANCE":
            target_side = "ASK"
            levels = [
                lvl for lvl in self._ask_levels.values()
                if (hvn_zone.price_low - tolerance) <= lvl.price <= (hvn_zone.price_high + tolerance * Decimal("2"))
            ]
        else:
            target_side = "BID"
            levels = [
                lvl for lvl in self._bid_levels.values()
                if (hvn_zone.price_low - tolerance * Decimal("2")) <= lvl.price <= (hvn_zone.price_high + tolerance)
            ]

        if not levels:
            # Check if a spoof pull happened recently
            if self._recent_spoof_event and (timestamp_ms - self._recent_spoof_event[0]) <= 5000:
                return DomWallStatus(
                    side=target_side,
                    price=hvn_zone.center_price,
                    size=ZERO,
                    median_depth=rolling_med,
                    wall_multiplier=0.0,
                    lifetime_ms=0,
                    cancel_to_fill_ratio=99.0,
                    dom_score=0.0,
                    is_valid=False,
                    is_spoofed=True,
                    reason=f"Signal skipped: {self._recent_spoof_event[1]}",
                )
            return None

        strongest = max(levels, key=lambda x: x.current_size)
        mult = float(strongest.current_size / rolling_med)
        lifetime_ms = max(0, timestamp_ms - strongest.first_seen_ms)
        c2f = float(strongest.cancelled_volume) / (float(strongest.filled_volume) + 1e-6)
        # Only penalize cancel-to-fill when meaningful cancellations occurred
        if strongest.cancelled_volume <= ZERO:
            c2f = 0.0

        life_factor = min(1.0, lifetime_ms / max(1, self.cfg.wall_lifetime_ms))
        decay_factor = math.exp(-self.cfg.spoof_decay_lambda * c2f)
        dom_score = life_factor * decay_factor

        has_size = mult >= self.cfg.dom_wall_multiplier
        if not self.cfg.enable_anti_spoofing:
            is_valid = has_size
            is_spoofed = False
            reason = (
                f"{mult:.1f}x {target_side} wall confirmed (anti-spoof disabled)"
                if is_valid
                else f"{target_side} depth {mult:.1f}x below {self.cfg.dom_wall_multiplier:.1f}x threshold"
            )
            return DomWallStatus(
                side=target_side,
                price=strongest.price,
                size=strongest.current_size,
                median_depth=rolling_med,
                wall_multiplier=mult,
                lifetime_ms=lifetime_ms,
                cancel_to_fill_ratio=c2f,
                dom_score=1.0 if has_size else mult / max(0.1, self.cfg.dom_wall_multiplier),
                is_valid=is_valid,
                is_spoofed=is_spoofed,
                reason=reason,
            )

        is_spoofed = c2f > self.cfg.max_cancel_to_fill_ratio or (
            has_size and dom_score < self.cfg.min_dom_score and lifetime_ms >= self.cfg.wall_lifetime_ms
        )
        is_valid = has_size and (not is_spoofed) and dom_score >= self.cfg.min_dom_score

        if is_valid:
            reason = (
                f"{mult:.1f}x {target_side} wall at {strongest.price} persisted {lifetime_ms}ms "
                f"(DOM score {dom_score:.2f})"
            )
        elif not has_size and self._recent_spoof_event and (timestamp_ms - self._recent_spoof_event[0]) <= 5000:
            is_spoofed = True
            reason = f"Signal skipped: {self._recent_spoof_event[1]}"
        elif is_spoofed:
            reason = (
                f"Signal skipped: {target_side} wall at {strongest.price} flagged as spoof "
                f"(c2f={c2f:.2f}, score={dom_score:.2f})"
            )
        else:
            reason = (
                f"Waiting on {target_side} wall: mult={mult:.1f}x, age={lifetime_ms}ms, score={dom_score:.2f}"
            )

        return DomWallStatus(
            side=target_side,
            price=strongest.price,
            size=strongest.current_size,
            median_depth=rolling_med,
            wall_multiplier=mult,
            lifetime_ms=lifetime_ms,
            cancel_to_fill_ratio=c2f,
            dom_score=dom_score,
            is_valid=is_valid,
            is_spoofed=is_spoofed,
            reason=reason,
        )

    def queue_depletion_rate(self, wall: Optional[DomWallStatus]) -> float:
        """Compute fraction of peak wall size already absorbed by fills."""
        if wall is None:
            return 0.0
        book_map = self._ask_levels if wall.side == "ASK" else self._bid_levels
        lvl = book_map.get(wall.price)
        if lvl is None or lvl.peak_size <= ZERO:
            return 0.0
        return float(min(Decimal("1"), lvl.filled_volume / lvl.peak_size))
