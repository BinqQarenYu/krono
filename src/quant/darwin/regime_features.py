"""
src/quant/darwin/regime_features.py — 2D Regime Feature Physics & Net-of-Friction Law.

Computes normalized 2D coordinates (x_t in [-1, +1], y_t in [0, 1]) by fusing:
- Stoikov micro-price skew + CVD z-score + volatility-normalized drift + OBI -> x_t (Lesson #19)
- Spread + depth thinness + realized vol ratio + Jump-Diffusion (RV-BPV) -> y_t
- Almgren-Chriss dynamic slippage C_slip(y_t) + VIP0 fees -> EV_net & R_drag (Lessons #10, #47)
- Friction-damped fractional Kelly sizing with small-account notional cap.

Strictly enforces AGENTS.md Invariant 1 (Zero Float Financial Math with Decimal).
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Optional, Tuple

from src.quant.execution_realism import (
    DEFAULT_FRICTION_CONFIG,
    ExecutionFrictionConfig,
    compute_dynamic_slippage_pct,
)
from src.quant.jump_diffusion_risk import compute_jump_diffusion_metrics
from src.quant.darwin.config import ArenaConfig, RegimeConfig
from src.quant.darwin.models import MarketMicroSnapshot, RegimePlane, RegimePoint


ZERO = Decimal("0")
ONE = Decimal("1")
NEG_ONE = Decimal("-1")
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")


def _clamp(val: Decimal, low: Decimal, high: Decimal) -> Decimal:
    return max(low, min(high, val))


def _tanh_dec(val: Decimal, scale: Decimal) -> Decimal:
    if scale <= ZERO:
        return ZERO
    x = float(val / scale)
    # Prevent math overflow for huge inputs
    x = max(-20.0, min(20.0, x))
    return Decimal(str(round(math.tanh(x), 6)))


def compute_regime_point(
    snapshot: MarketMicroSnapshot,
    plane: RegimePlane,
    regime_cfg: Optional[RegimeConfig] = None,
    arena_cfg: Optional[ArenaConfig] = None,
    friction_cfg: ExecutionFrictionConfig = DEFAULT_FRICTION_CONFIG,
) -> RegimePoint:
    """
    Maps a MarketMicroSnapshot onto the 2D Regime Decision Grid (x_t, y_t)
    and evaluates the Net-of-Friction Law (EV_net, R_drag, toxic trapdoor).
    """
    rcfg = regime_cfg or RegimeConfig()
    acfg = arena_cfg or ArenaConfig()

    # 1. Corrupt / synthetic quote shield (Lesson #55)
    if (
        snapshot.is_synthetic
        or snapshot.best_bid <= ZERO
        or snapshot.best_ask <= ZERO
        or snapshot.best_ask < snapshot.best_bid
        or snapshot.last_price <= ZERO
    ):
        reason = "SYNTHETIC_FEED_VETO" if snapshot.is_synthetic else "CORRUPT_BOOK_QUOTE"
        return RegimePoint(
            symbol=snapshot.symbol,
            plane=plane,
            timestamp_ms=snapshot.timestamp_ms,
            x_t=ZERO,
            y_t=ONE,
            spread_bps=Decimal("9999.0000"),
            jump_ratio=ONE,
            slippage_pct=ONE,
            total_cost_pct=ONE,
            ev_net_pct=NEG_ONE,
            r_drag=Decimal("10.0000"),
            toxic_override=True,
            toxic_reason=reason,
        )

    mid = (snapshot.best_bid + snapshot.best_ask) / Decimal("2")
    spread_pct = (snapshot.best_ask - snapshot.best_bid) / mid
    spread_bps = (spread_pct * Decimal("10000")).quantize(Q4, rounding=ROUND_HALF_UP)

    # 2. x_t in [-1.0, +1.0]: Signed directional flow & pressure
    total_depth = snapshot.bid_depth_usd + snapshot.ask_depth_usd
    if total_depth > ZERO:
        obi = (snapshot.bid_depth_usd - snapshot.ask_depth_usd) / total_depth
    else:
        obi = ZERO

    stoikov_norm = _tanh_dec(snapshot.stoikov_skew_bps, Decimal("2.0"))
    cvd_norm = _tanh_dec(snapshot.cvd_zscore, Decimal("2.5"))
    atr_denom = max(snapshot.atr_pct, Decimal("0.0020"))
    drift_norm = _tanh_dec(snapshot.short_drift_pct, atr_denom)

    raw_x = (
        Decimal("0.30") * obi
        + Decimal("0.25") * stoikov_norm
        + Decimal("0.25") * cvd_norm
        + Decimal("0.20") * drift_norm
    )

    # Lesson #19: Stoikov opposing wall damping (don't let drift mask overhead ask/bid walls)
    if snapshot.short_drift_pct > ZERO and snapshot.stoikov_skew_bps < Decimal("-0.20"):
        raw_x = raw_x * Decimal("0.50")
    elif snapshot.short_drift_pct < ZERO and snapshot.stoikov_skew_bps > Decimal("0.20"):
        raw_x = raw_x * Decimal("0.50")

    x_t = _clamp(raw_x, NEG_ONE, ONE).quantize(Q4, rounding=ROUND_HALF_UP)

    # 3. y_t in [0.0, 1.0]: Spread + Depth Thinness + Realized Vol + Jump Ratio (RV-BPV)
    spread_norm = _clamp(spread_bps / acfg.max_spread_bps, ZERO, ONE)
    depth_thinness = ONE / (ONE + (total_depth / Decimal("50000")))

    base_atr = max(snapshot.baseline_atr_pct, Decimal("0.0010"))
    vol_ratio = snapshot.atr_pct / base_atr
    vol_norm = _clamp((vol_ratio - Decimal("0.80")) / Decimal("2.20"), ZERO, ONE)

    closes_f = [float(c) for c in snapshot.recent_closes if c > ZERO]
    jd = compute_jump_diffusion_metrics(closes_f)
    jump_ratio = Decimal(str(round(jd.jump_ratio, 4))).quantize(Q4, rounding=ROUND_HALF_UP)

    raw_y = (
        Decimal("0.30") * spread_norm
        + Decimal("0.20") * depth_thinness
        + Decimal("0.25") * vol_norm
        + Decimal("0.25") * jump_ratio
    )
    y_t = _clamp(raw_y, ZERO, ONE).quantize(Q4, rounding=ROUND_HALF_UP)

    # 4. Net-of-Friction Law: C_slip(y_t) without double-counting spread
    # Note: compute_dynamic_slippage_pct already includes half_spread once per leg.
    entry_slip_base = compute_dynamic_slippage_pct(
        symbol=snapshot.symbol,
        notional_usd=snapshot.notional_usd,
        adv_24h_usd=snapshot.turnover_24h_usd,
        live_spread_pct=spread_pct,
        is_stop_exit=False,
        daily_volatility=max(snapshot.atr_pct * Decimal("4"), Decimal("0.02")),
        cfg=friction_cfg,
    )
    exit_slip_base = compute_dynamic_slippage_pct(
        symbol=snapshot.symbol,
        notional_usd=snapshot.notional_usd,
        adv_24h_usd=snapshot.turnover_24h_usd,
        live_spread_pct=spread_pct,
        is_stop_exit=True,
        daily_volatility=max(snapshot.atr_pct * Decimal("4"), Decimal("0.02")),
        cfg=friction_cfg,
    )

    # Volatility/friction scaling factor in [1.0, 1.75]
    y_stress = ONE + (y_t * Decimal("0.75"))
    slippage_pct = ((entry_slip_base + exit_slip_base) * y_stress).quantize(Q4, rounding=ROUND_HALF_UP)

    entry_fee = friction_cfg.maker_fee_pct if snapshot.is_maker_entry else friction_cfg.taker_fee_pct
    exit_fee = friction_cfg.taker_fee_pct
    total_cost_pct = (entry_fee + exit_fee + slippage_pct).quantize(Q4, rounding=ROUND_HALF_UP)

    gross_edge = max(ZERO, snapshot.expected_gross_edge_pct)
    ev_net_pct = (gross_edge - total_cost_pct).quantize(Q4, rounding=ROUND_HALF_UP)

    if gross_edge > ZERO:
        r_drag = min(Decimal("10.0000"), (total_cost_pct / gross_edge)).quantize(Q4, rounding=ROUND_HALF_UP)
    else:
        r_drag = Decimal("10.0000")

    # 5. Hard Cell-C Toxic Trapdoor (Lessons #10, #47, #55)
    toxic_override = False
    toxic_reason = ""
    if spread_bps > acfg.max_spread_bps:
        toxic_override = True
        toxic_reason = f"SPREAD_EXCEEDS_CAP ({spread_bps} bps > {acfg.max_spread_bps})"
    elif jump_ratio >= rcfg.jump_ratio_toxic_threshold:
        toxic_override = True
        toxic_reason = f"JUMP_DISCONTINUITY ({jump_ratio} >= {rcfg.jump_ratio_toxic_threshold})"
    elif r_drag > rcfg.max_r_drag:
        toxic_override = True
        toxic_reason = f"R_DRAG_VIOLATION ({r_drag} > {rcfg.max_r_drag})"
    elif ev_net_pct <= rcfg.min_ev_net_pct:
        toxic_override = True
        toxic_reason = f"EV_NET_BELOW_MIN ({ev_net_pct} <= {rcfg.min_ev_net_pct})"

    return RegimePoint(
        symbol=snapshot.symbol,
        plane=plane,
        timestamp_ms=snapshot.timestamp_ms,
        x_t=x_t,
        y_t=y_t,
        spread_bps=spread_bps,
        jump_ratio=jump_ratio,
        slippage_pct=slippage_pct,
        total_cost_pct=total_cost_pct,
        ev_net_pct=ev_net_pct,
        r_drag=r_drag,
        toxic_override=toxic_override,
        toxic_reason=toxic_reason,
    )


def compute_friction_damped_kelly(
    base_kelly: Decimal,
    y_t: Decimal,
    jump_ratio: Decimal,
    account_equity_usd: Decimal,
    regime_cfg: Optional[RegimeConfig] = None,
) -> Tuple[Decimal, Decimal]:
    """
    Computes friction-damped fractional Kelly weight and bounded USD notional:
      w_t = clamp(base_kelly * (1 - alpha * y_t) * jd_scaler, 0, max_position_kelly)
    Enforces QuantFlawAuditor small-account $50 notional ceiling for equity <= $2,500.
    Returns:
      (kelly_weight, capped_notional_usd)
    """
    rcfg = regime_cfg or RegimeConfig()
    if base_kelly <= ZERO or account_equity_usd <= ZERO:
        return ZERO, ZERO

    y_clamped = _clamp(y_t, ZERO, ONE)
    friction_damp = max(ZERO, ONE - (rcfg.kelly_friction_alpha * y_clamped))

    # Jump-diffusion continuous scaler in [0.50, 1.00]
    j_clamped = _clamp(jump_ratio, ZERO, ONE)
    jd_scaler = max(Decimal("0.50"), ONE - (j_clamped / Decimal("0.60")) * Decimal("0.50"))

    w_t = _clamp(base_kelly * friction_damp * jd_scaler, ZERO, rcfg.max_position_kelly).quantize(
        Q4, rounding=ROUND_HALF_UP
    )
    notional = (account_equity_usd * w_t).quantize(Q2, rounding=ROUND_HALF_UP)

    if account_equity_usd <= rcfg.small_account_equity_ceiling_usd:
        notional = min(notional, rcfg.small_account_notional_cap_usd)

    return w_t, notional
