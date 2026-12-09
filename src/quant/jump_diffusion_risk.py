"""
Barndorff-Nielsen & Shephard Jump-Diffusion Risk Metrics.

Separates continuous diffusive quadratic variation (Bipower Variation) from
discontinuous jump shocks (Realized Variance - Bipower Variation) using exact
Decimal arithmetic per AGENTS.md financial invariants.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Sequence

ZERO = Decimal("0")
ONE = Decimal("1")
# mu_1^(-2) = pi / 2 = 1.5707963267948966192313216916397514420985846996876
PI_OVER_TWO = Decimal("1.570796326794896619231321692")
Q6 = Decimal("0.000001")


@dataclass(frozen=True)
class JumpDiffusionMetrics:
    jump_ratio: float
    realized_variance: float
    bipower_variation: float
    jump_component: float
    sample_size: int


def _to_decimal_price(val: object) -> Decimal | None:
    try:
        d = Decimal(str(val))
        if not d.is_finite() or d <= ZERO:
            return None
        return d
    except (InvalidOperation, ValueError, TypeError):
        return None


def compute_jump_diffusion_metrics(closes: Sequence[float | Decimal | int | str]) -> JumpDiffusionMetrics:
    """
    Computes discrete log-return Realized Variance (RV) vs. Bipower Variation (BV)
    across the trailing tail (capped at 512 bars) of strictly positive prices.

    Returns JumpDiffusionMetrics with jump_ratio in [0.0, 1.0].
    """
    if not closes:
        return JumpDiffusionMetrics(
            jump_ratio=0.0,
            realized_variance=0.0,
            bipower_variation=0.0,
            jump_component=0.0,
            sample_size=0,
        )

    tail = list(closes)[-512:]
    prices: list[Decimal] = []
    for raw in tail:
        p = _to_decimal_price(raw)
        if p is not None:
            prices.append(p)

    if len(prices) < 4:
        return JumpDiffusionMetrics(
            jump_ratio=0.0,
            realized_variance=0.0,
            bipower_variation=0.0,
            jump_component=0.0,
            sample_size=len(prices),
        )

    log_returns: list[Decimal] = []
    for i in range(1, len(prices)):
        ratio = prices[i] / prices[i - 1]
        if ratio <= ZERO:
            continue
        log_returns.append(ratio.ln())

    if len(log_returns) < 3:
        return JumpDiffusionMetrics(
            jump_ratio=0.0,
            realized_variance=0.0,
            bipower_variation=0.0,
            jump_component=0.0,
            sample_size=len(prices),
        )

    rv = ZERO
    for r in log_returns:
        rv += r * r

    bv_pairs = ZERO
    for i in range(1, len(log_returns)):
        bv_pairs += abs(log_returns[i]) * abs(log_returns[i - 1])
    bv = PI_OVER_TWO * bv_pairs

    jump_comp = max(ZERO, rv - bv)
    if rv > ZERO:
        jr = min(ONE, max(ZERO, jump_comp / rv)).quantize(Q6, rounding=ROUND_HALF_UP)
    else:
        jr = ZERO

    return JumpDiffusionMetrics(
        jump_ratio=float(jr),
        realized_variance=float(rv),
        bipower_variation=float(bv),
        jump_component=float(jump_comp),
        sample_size=len(prices),
    )
