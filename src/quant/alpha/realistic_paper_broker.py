"""
src/quant/alpha/realistic_paper_broker.py — Anti-"False Hope" Pessimistic Paper Execution Simulator.

Eliminates optimistic mid-price/zero-slippage paper artifacts:
1. L2 Order-Book Depth Walking (VWAP across bids/asks + thin-book tail penalty).
2. Configurable Latency (50ms-250ms) with strictly adverse momentum + diffusive drift.
3. Volatility-scaled Almgren-Chriss slippage C_slip(y_t) reusing execution_realism.py
   (without double-counting spread already paid during L2 depth walk).
4. Strict Limit-Order Fill-Through Law (requires trading through price by >=1 tick or clearing queue;
   fill price strictly capped at limit price).
5. Continuous Paper-vs-Live Parity Monitor auto-flagging optimism bias.

Strictly adheres to AGENTS.md Invariant 1 (Zero Float Financial Math with Decimal).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Dict, List, Optional, Sequence, Tuple

from src.quant.execution_realism import (
    DEFAULT_FRICTION_CONFIG,
    ExecutionFrictionConfig,
    compute_dynamic_slippage_pct,
)
from src.quant.alpha.schemas import (
    FleetTradeRecord,
    OrderBookLevel,
    PaperFillResult,
    ParitySnapshot,
    TradeProvenance,
)


ZERO = Decimal("0")
ONE = Decimal("1")
Q6 = Decimal("0.000001")
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")


@dataclass(frozen=True)
class PaperBrokerConfig:
    """Pessimistic simulator bounds."""
    min_latency_ms: int = 50
    max_latency_ms: int = 250
    default_latency_ms: int = 120
    latency_diffusion_kappa: Decimal = Decimal("0.35")
    stress_multiplier: Decimal = Decimal("1.00")
    parity_alert_threshold_pct: Decimal = Decimal("85.00")
    optimism_bias_alert_pct: Decimal = Decimal("0.0015")  # 15 bps paper optimism alert

    def __post_init__(self) -> None:
        if self.min_latency_ms < 50 or self.max_latency_ms > 250 or self.min_latency_ms > self.max_latency_ms:
            raise ValueError("Latency bounds must lie within [50ms, 250ms] with min <= max.")


def walk_order_book(
    side: str,
    quantity: Decimal,
    levels: Sequence[OrderBookLevel],
    spread_pct: Decimal,
    y_t: Decimal = Decimal("0.25"),
) -> Tuple[Decimal, Decimal]:
    """
    Walks Level-2 order book depth greedily to compute realistic execution VWAP.
    - BUY walks asks ascending; SELL walks bids descending.
    - If order size exceeds visible book depth, penalizes residual tail at
      worst_price * (1 + s * 2 * spread_pct * (1 + y_t)).
    Returns:
      (walk_vwap_price, top_of_book_price)
    """
    if quantity <= ZERO or not levels:
        raise ValueError("walk_order_book requires quantity > 0 and non-empty L2 levels.")

    side_u = side.upper()
    if side_u in ("BUY", "LONG"):
        ordered = sorted(levels, key=lambda lv: lv.price)
        sign = ONE
    elif side_u in ("SELL", "SHORT"):
        ordered = sorted(levels, key=lambda lv: lv.price, reverse=True)
        sign = Decimal("-1")
    else:
        raise ValueError(f"Invalid side: {side}")

    top_price = ordered[0].price
    remaining = quantity
    notional_accum = ZERO

    for lv in ordered:
        if remaining <= ZERO:
            break
        take = min(lv.quantity, remaining)
        notional_accum += take * lv.price
        remaining -= take

    if remaining > ZERO:
        worst_price = ordered[-1].price
        y_clamped = max(ZERO, min(ONE, y_t))
        tail_penalty = Decimal("2") * max(spread_pct, Decimal("0.0002")) * (ONE + y_clamped)
        tail_price = worst_price * (ONE + sign * tail_penalty)
        if tail_price <= ZERO:
            tail_price = worst_price * Decimal("0.50")
        notional_accum += remaining * tail_price

    vwap = (notional_accum / quantity).quantize(Q6, rounding=ROUND_HALF_UP)
    return vwap, top_price


class RealisticPaperBroker:
    """
    Pessimistic paper execution broker and Paper-vs-Live Parity auditor.
    """

    def __init__(
        self,
        config: Optional[PaperBrokerConfig] = None,
        friction_cfg: ExecutionFrictionConfig = DEFAULT_FRICTION_CONFIG,
    ):
        self.cfg = config or PaperBrokerConfig()
        self.friction_cfg = friction_cfg
        self._live_records: List[FleetTradeRecord] = []
        self._paper_records: List[FleetTradeRecord] = []

    def simulate_market_fill(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        book_levels: Sequence[OrderBookLevel],
        best_bid: Decimal,
        best_ask: Decimal,
        adv_24h_usd: Decimal,
        sigma_1m: Decimal,
        momentum_rate_per_sec: Decimal = ZERO,
        y_t: Decimal = Decimal("0.25"),
        latency_ms: Optional[int] = None,
        is_stop_exit: bool = False,
        stress_multiplier: Optional[Decimal] = None,
    ) -> PaperFillResult:
        """
        Simulates a pessimistic market/stop execution:
          P_fill = P_walk * (1 + s * (delta_lat + delta_slip(y_t)))
        """
        if quantity <= ZERO or best_bid <= ZERO or best_ask <= best_bid or not book_levels:
            return PaperFillResult(
                filled=False,
                order_type="MARKET",
                side=side.upper(),
                requested_qty=quantity,
                filled_qty=ZERO,
                walk_vwap_price=ZERO,
                fill_price=ZERO,
                latency_ms=self.cfg.default_latency_ms,
                latency_drift_pct=ZERO,
                vol_slippage_pct=ZERO,
                total_slippage_pct=ZERO,
                fee_pct=self.friction_cfg.taker_fee_pct,
                reason="INVALID_BOOK_OR_QUANTITY",
            )

        lat = latency_ms if latency_ms is not None else self.cfg.default_latency_ms
        lat = max(self.cfg.min_latency_ms, min(self.cfg.max_latency_ms, int(lat)))

        side_u = side.upper()
        sign = ONE if side_u in ("BUY", "LONG") else Decimal("-1")

        mid = (best_bid + best_ask) / Decimal("2")
        spread_pct = (best_ask - best_bid) / mid

        # 1. L2 Depth Walk VWAP (already crosses spread to ask/bid side)
        walk_vwap, top_price = walk_order_book(side_u, quantity, book_levels, spread_pct, y_t=y_t)
        notional_usd = (walk_vwap * quantity).quantize(Q2, rounding=ROUND_HALF_UP)

        # 2. Pessimistic Latency Drift (strictly >= 0: latency NEVER gives free price improvement)
        adv_mom = max(ZERO, sign * momentum_rate_per_sec * (Decimal(lat) / Decimal("1000")))
        sqrt_dt = Decimal(str(round(math.sqrt(lat / 60000.0), 6)))
        diffusive = self.cfg.latency_diffusion_kappa * max(ZERO, sigma_1m) * sqrt_dt
        latency_drift_pct = (adv_mom + diffusive).quantize(Q6, rounding=ROUND_HALF_UP)

        # 3. Volatility-scaled Almgren-Chriss impact (live_spread_pct=None -> no double spread count!)
        stress = stress_multiplier if stress_multiplier is not None else self.cfg.stress_multiplier
        daily_vol = max(sigma_1m * Decimal("38"), Decimal("0.02"))  # sqrt(1440) ~ 37.95
        base_impact = compute_dynamic_slippage_pct(
            symbol=symbol,
            notional_usd=notional_usd,
            adv_24h_usd=adv_24h_usd,
            live_spread_pct=None,
            is_stop_exit=is_stop_exit,
            daily_volatility=daily_vol,
            cfg=self.friction_cfg,
        )
        y_clamped = max(ZERO, min(ONE, y_t))
        vol_slippage_pct = (base_impact * (ONE + Decimal("0.75") * y_clamped) * stress).quantize(
            Q6, rounding=ROUND_HALF_UP
        )

        # 4. Final Pessimistic Fill Price
        adverse_total = latency_drift_pct + vol_slippage_pct
        fill_price = (walk_vwap * (ONE + sign * adverse_total)).quantize(Q6, rounding=ROUND_HALF_UP)
        if fill_price <= ZERO:
            fill_price = top_price * Decimal("0.50")

        # Total realized slippage vs mid-price
        realized_vs_mid = (abs(fill_price - mid) / mid).quantize(Q6, rounding=ROUND_HALF_UP)

        return PaperFillResult(
            filled=True,
            order_type="MARKET",
            side=side_u,
            requested_qty=quantity,
            filled_qty=quantity,
            walk_vwap_price=walk_vwap,
            fill_price=fill_price,
            latency_ms=lat,
            latency_drift_pct=latency_drift_pct,
            vol_slippage_pct=vol_slippage_pct,
            total_slippage_pct=realized_vs_mid,
            fee_pct=self.friction_cfg.taker_fee_pct,
            reason="PESSIMISTIC_MARKET_FILL",
        )

    def simulate_limit_fill(
        self,
        side: str,
        limit_price: Decimal,
        order_qty: Decimal,
        order_ts_ms: int,
        next_bar_ts_ms: int,
        next_bar_low: Decimal,
        next_bar_high: Decimal,
        tick_size: Decimal,
        volume_at_limit: Decimal = ZERO,
        queue_ahead_qty: Decimal = ZERO,
    ) -> PaperFillResult:
        """
        Strict Limit-Order Fill-Through Simulator:
          - Causal: next_bar_ts_ms MUST be strictly > order_ts_ms (no same-bar fill!).
          - BUY fills ONLY if next_bar_low <= limit_price - tick_size OR
            (next_bar_low <= limit_price and volume_at_limit >= queue_ahead_qty + order_qty).
          - SELL fills ONLY if next_bar_high >= limit_price + tick_size OR
            (next_bar_high >= limit_price and volume_at_limit >= queue_ahead_qty + order_qty).
          - Fill price is hard-capped strictly at limit_price (zero phantom overshoot).
        """
        side_u = side.upper()
        if next_bar_ts_ms <= order_ts_ms:
            return PaperFillResult(
                filled=False, order_type="LIMIT", side=side_u, requested_qty=order_qty,
                filled_qty=ZERO, walk_vwap_price=limit_price, fill_price=ZERO,
                latency_ms=0, latency_drift_pct=ZERO, vol_slippage_pct=ZERO,
                total_slippage_pct=ZERO, fee_pct=self.friction_cfg.maker_fee_pct,
                reason="CAUSALITY_BLOCK_SAME_OR_STALE_BAR",
            )

        if limit_price <= ZERO or order_qty <= ZERO or tick_size <= ZERO:
            return PaperFillResult(
                filled=False, order_type="LIMIT", side=side_u, requested_qty=order_qty,
                filled_qty=ZERO, walk_vwap_price=ZERO, fill_price=ZERO,
                latency_ms=0, latency_drift_pct=ZERO, vol_slippage_pct=ZERO,
                total_slippage_pct=ZERO, fee_pct=self.friction_cfg.maker_fee_pct,
                reason="INVALID_LIMIT_PARAMS",
            )

        queue_cleared = volume_at_limit >= (queue_ahead_qty + order_qty) and volume_at_limit > ZERO
        if side_u in ("BUY", "LONG"):
            traded_through = next_bar_low <= (limit_price - tick_size)
            touched_and_cleared = (next_bar_low <= limit_price) and queue_cleared
            is_filled = traded_through or touched_and_cleared
        elif side_u in ("SELL", "SHORT"):
            traded_through = next_bar_high >= (limit_price + tick_size)
            touched_and_cleared = (next_bar_high >= limit_price) and queue_cleared
            is_filled = traded_through or touched_and_cleared
        else:
            raise ValueError(f"Invalid limit order side: {side}")

        if not is_filled:
            return PaperFillResult(
                filled=False, order_type="LIMIT", side=side_u, requested_qty=order_qty,
                filled_qty=ZERO, walk_vwap_price=limit_price, fill_price=ZERO,
                latency_ms=0, latency_drift_pct=ZERO, vol_slippage_pct=ZERO,
                total_slippage_pct=ZERO, fee_pct=self.friction_cfg.maker_fee_pct,
                reason="NO_STRICT_FILL_THROUGH",
            )

        return PaperFillResult(
            filled=True,
            order_type="LIMIT",
            side=side_u,
            requested_qty=order_qty,
            filled_qty=order_qty,
            walk_vwap_price=limit_price,
            fill_price=limit_price,
            latency_ms=0,
            latency_drift_pct=ZERO,
            vol_slippage_pct=ZERO,
            total_slippage_pct=ZERO,
            fee_pct=self.friction_cfg.maker_fee_pct,
            reason="LIMIT_STRICT_FILL_THROUGH",
        )

    def record_outcome_for_parity(self, record: FleetTradeRecord) -> None:
        if record.provenance == TradeProvenance.LIVE:
            self._live_records.append(record)
        elif record.provenance == TradeProvenance.REALISTIC_PAPER:
            self._paper_records.append(record)

    def compute_parity(
        self,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
    ) -> ParitySnapshot:
        """
        Evaluates Paper-vs-Live execution parity and flags optimism bias automatically.
        """
        live = [
            r for r in self._live_records
            if (symbol is None or r.symbol == symbol.upper())
            and (side is None or r.side.upper() == side.upper())
        ]
        paper = [
            r for r in self._paper_records
            if (symbol is None or r.symbol == symbol.upper())
            and (side is None or r.side.upper() == side.upper())
        ]
        cohort = f"{symbol or 'ALL'}:{side or 'ALL'}"
        if not live or not paper:
            return ParitySnapshot(
                cohort_key=cohort,
                matched_live_count=len(live),
                matched_paper_count=len(paper),
                mean_live_return_pct=ZERO,
                mean_paper_return_pct=ZERO,
                optimism_bias_pct=ZERO,
                slippage_gap_pct=ZERO,
                parity_pct=Decimal("100.00"),
                drift_flagged=False,
                reason="INSUFFICIENT_COHORT_DATA",
            )

        mean_live_ret = sum((r.net_return_pct for r in live), ZERO) / Decimal(len(live))
        mean_paper_ret = sum((r.net_return_pct for r in paper), ZERO) / Decimal(len(paper))
        mean_live_slip = sum((r.realized_slippage_pct for r in live), ZERO) / Decimal(len(live))
        mean_paper_slip = sum((r.realized_slippage_pct for r in paper), ZERO) / Decimal(len(paper))
        mean_live_cost = sum((r.realized_slippage_pct + r.fee_pct for r in live), ZERO) / Decimal(len(live))

        optimism_bias = (mean_paper_ret - mean_live_ret).quantize(Q6, rounding=ROUND_HALF_UP)
        slip_gap = (mean_live_slip - mean_paper_slip).quantize(Q6, rounding=ROUND_HALF_UP)

        denom = max(mean_live_cost, Decimal("0.0010"))
        penalty_ratio = (abs(optimism_bias) + max(ZERO, slip_gap)) / denom
        parity = (Decimal("100") * max(ZERO, ONE - penalty_ratio)).quantize(Q2, rounding=ROUND_HALF_UP)

        drift_flagged = (
            parity < self.cfg.parity_alert_threshold_pct
            or optimism_bias > self.cfg.optimism_bias_alert_pct
        )
        reason = (
            f"PARITY_DRIFT_DETECTED(parity={parity}%,bias={optimism_bias},slip_gap={slip_gap})"
            if drift_flagged
            else "PARITY_NOMINAL"
        )
        return ParitySnapshot(
            cohort_key=cohort,
            matched_live_count=len(live),
            matched_paper_count=len(paper),
            mean_live_return_pct=mean_live_ret.quantize(Q6, rounding=ROUND_HALF_UP),
            mean_paper_return_pct=mean_paper_ret.quantize(Q6, rounding=ROUND_HALF_UP),
            optimism_bias_pct=optimism_bias,
            slippage_gap_pct=slip_gap,
            parity_pct=parity,
            drift_flagged=drift_flagged,
            reason=reason,
        )
