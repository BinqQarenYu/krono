"""
src/quant/strategies/hvn_absorption/absorption_trigger.py — Gate 3: Executed Footprint Absorption.

Evaluates aggressive market delta inside the active HVN + DOM zone and triggers
only when heavy one-sided aggression stalls against the resting passive wall:
    AbsorptionRatio = |Delta_exec| / (max(|dP|, tick_size) * ATR_1m_ticks)
"""

from collections import deque
from decimal import Decimal
from typing import Deque, Optional

from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.models import AbsorptionEvent, DomWallStatus, HvnZone


ZERO = Decimal("0")


class FootprintAbsorptionTrigger:
    """Gate 3 executed footprint delta-to-displacement absorption detector."""

    def __init__(self, config: HvnAbsorptionConfig):
        self.cfg = config
        self._window_trades: Deque[AggTradeEvent] = deque(maxlen=5000)

    def update_config(self, config: HvnAbsorptionConfig) -> None:
        self.cfg = config

    def ingest_trade(self, trade: AggTradeEvent) -> None:
        self._window_trades.append(trade)
        cutoff = trade.timestamp_ms - self.cfg.footprint_window_ms
        while self._window_trades and self._window_trades[0].timestamp_ms < cutoff:
            self._window_trades.popleft()

    def evaluate(
        self,
        hvn_zone: Optional[HvnZone],
        dom_wall: Optional[DomWallStatus],
        atr_1m: Decimal,
        current_price: Decimal,
    ) -> AbsorptionEvent:
        """Evaluate Gate 3 absorption inside the active HVN + DOM wall zone."""
        if hvn_zone is None or dom_wall is None or not dom_wall.is_valid:
            return AbsorptionEvent(
                side="NONE",
                cumulative_delta=ZERO,
                total_volume=ZERO,
                price_displacement=ZERO,
                absorption_efficiency=0.0,
                wick_concentration=0.0,
                is_triggered=False,
                reason="Awaiting Gate 1 (HVN) & Gate 2 (DOM wall) alignment",
            )

        trades = list(self._window_trades)
        if len(trades) < self.cfg.min_trades_for_absorption:
            return AbsorptionEvent(
                side="NONE",
                cumulative_delta=ZERO,
                total_volume=ZERO,
                price_displacement=ZERO,
                absorption_efficiency=0.0,
                wick_concentration=0.0,
                is_triggered=False,
                reason=f"Insufficient footprint ticks ({len(trades)}/{self.cfg.min_trades_for_absorption})",
            )

        cum_delta = sum((t.signed_delta for t in trades), ZERO)
        total_vol = sum((t.quantity for t in trades), ZERO)
        open_p = trades[0].price
        close_p = trades[-1].price
        high_p = max(t.price for t in trades)
        low_p = min(t.price for t in trades)
        displacement = abs(close_p - open_p)
        bar_range = max(high_p - low_p, self.cfg.tick_size)

        # Normalize displacement in ticks and scale by 1m ATR in ticks
        tick = max(self.cfg.tick_size, Decimal("1e-8"))
        disp_ticks = max(float(displacement / tick), 1.0)
        atr_ticks = max(float(atr_1m / tick), 1.0)
        vol_unit = max(float(dom_wall.median_depth), 1e-6)

        # Dimensionless ratio: normalized aggressive delta per unit of normalized displacement
        norm_delta = abs(float(cum_delta)) / vol_unit
        norm_disp = disp_ticks / atr_ticks
        absorption_efficiency = norm_delta / max(norm_disp, 0.05)

        if hvn_zone.side == "RESISTANCE":
            # Short Trigger: buyers lift Ask (+delta) yet price stalls below Ask wall
            upper_wick = max(ZERO, high_p - max(open_p, close_p))
            wick_conc = float(upper_wick / bar_range)
            buyers_absorbed = cum_delta > ZERO
            stalled_below_wall = current_price <= dom_wall.price
            is_triggered = (
                buyers_absorbed
                and stalled_below_wall
                and absorption_efficiency >= self.cfg.absorption_efficiency_min
            )
            reason = (
                f"Buyers absorbed (+{cum_delta} delta, eff={absorption_efficiency:.2f}, "
                f"disp={displacement})"
                if is_triggered
                else f"No short absorption yet (delta={cum_delta}, eff={absorption_efficiency:.2f})"
            )
            return AbsorptionEvent(
                side="SHORT" if buyers_absorbed else "NONE",
                cumulative_delta=cum_delta,
                total_volume=total_vol,
                price_displacement=displacement,
                absorption_efficiency=absorption_efficiency,
                wick_concentration=wick_conc,
                is_triggered=is_triggered,
                reason=reason,
            )

        # Long Trigger: sellers hit Bid (-delta) yet price holds above Bid wall
        lower_wick = max(ZERO, min(open_p, close_p) - low_p)
        wick_conc = float(lower_wick / bar_range)
        sellers_absorbed = cum_delta < ZERO
        held_above_wall = current_price >= dom_wall.price
        is_triggered = (
            sellers_absorbed
            and held_above_wall
            and absorption_efficiency >= self.cfg.absorption_efficiency_min
        )
        reason = (
            f"Sellers absorbed ({cum_delta} delta, eff={absorption_efficiency:.2f}, "
            f"disp={displacement})"
            if is_triggered
            else f"No long absorption yet (delta={cum_delta}, eff={absorption_efficiency:.2f})"
        )
        return AbsorptionEvent(
            side="LONG" if sellers_absorbed else "NONE",
            cumulative_delta=cum_delta,
            total_volume=total_vol,
            price_displacement=displacement,
            absorption_efficiency=absorption_efficiency,
            wick_concentration=wick_conc,
            is_triggered=is_triggered,
            reason=reason,
        )
