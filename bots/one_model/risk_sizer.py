"""
bots/one_model/risk_sizer.py — Dynamic Decimal position sizing, 2.0R TP, and production guardrails.

Enforces AGENTS.md Invariant #1 (Zero Float Financial Math) across all sizing, TP, SL,
fee/slippage adjustments, and guardrail validations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Tuple

from bots.one_model.fvg_detector import Bias, ZERO, to_decimal

Q8 = Decimal("0.00000001")
Q6 = Decimal("0.000001")
Q4 = Decimal("0.0001")
BPS_DIVISOR = Decimal("10000")

FRACTAL_PRESETS = {
    "VIDEO_DEFAULT": ("1M", "1D", "4H"),
    "SWING_FRACTAL": ("1W", "4H", "1H"),
    "INTRADAY_FRACTAL": ("1D", "1H", "15m"),
}


@dataclass
class StrategyConfig:
    """
    Configuration for the "One Model For Life" (MTF FVG Chain) strategy.

    When `strict_video_mode = True`:
    - Timeframes are locked to `1M / 1D / 4H`.
    - Production guardrails (`enable_erl_cap`, `enable_max_sl_guard`, `enable_pending_expiry`)
      are forced disabled for 100% video fidelity.
    """

    strict_video_mode: bool = True
    htf: str = "1M"
    mtf: str = "1D"
    ltf: str = "4H"
    risk_pct: Decimal = field(default_factory=lambda: Decimal("0.01"))
    reward_multiple: Decimal = field(default_factory=lambda: Decimal("2.0"))
    fee_adjusted_rr: bool = False
    maker_fee_bps: Decimal = field(default_factory=lambda: Decimal("2"))
    taker_fee_bps: Decimal = field(default_factory=lambda: Decimal("4"))
    slippage_bps: Decimal = field(default_factory=lambda: Decimal("2"))
    sl_buffer: Decimal = field(default_factory=lambda: Decimal("0.0"))
    enable_erl_cap: bool = True
    erl_overshoot_tolerance: Decimal = field(default_factory=lambda: Decimal("0.15"))
    enable_max_sl_guard: bool = True
    max_sl_pct: Decimal = field(default_factory=lambda: Decimal("0.08"))
    enable_pending_expiry: bool = True
    max_pending_bars: int = 12

    def __post_init__(self) -> None:
        self.risk_pct = to_decimal(self.risk_pct)
        self.reward_multiple = to_decimal(self.reward_multiple)
        self.maker_fee_bps = to_decimal(self.maker_fee_bps)
        self.taker_fee_bps = to_decimal(self.taker_fee_bps)
        self.slippage_bps = to_decimal(self.slippage_bps)
        self.sl_buffer = to_decimal(self.sl_buffer)
        self.erl_overshoot_tolerance = to_decimal(self.erl_overshoot_tolerance)
        self.max_sl_pct = to_decimal(self.max_sl_pct)

        tf_tuple = (self.htf, self.mtf, self.ltf)
        if self.strict_video_mode:
            if tf_tuple != FRACTAL_PRESETS["VIDEO_DEFAULT"]:
                raise ValueError(
                    f"Non-default fractal preset {tf_tuple} is disabled when strict_video_mode=True."
                )
            self.enable_erl_cap = False
            self.enable_max_sl_guard = False
            self.enable_pending_expiry = False
        elif tf_tuple not in FRACTAL_PRESETS.values():
            raise ValueError(
                f"Unsupported timeframe preset {tf_tuple}. Allowed: {list(FRACTAL_PRESETS.values())}"
            )

    @classmethod
    def from_preset(cls, preset_name: str, **kwargs) -> "StrategyConfig":
        """Construct a StrategyConfig from a named fractal preset."""
        key = preset_name.upper()
        if key not in FRACTAL_PRESETS:
            raise ValueError(f"Unknown preset '{preset_name}'. Valid: {sorted(FRACTAL_PRESETS.keys())}")
        htf, mtf, ltf = FRACTAL_PRESETS[key]
        if key != "VIDEO_DEFAULT":
            kwargs.setdefault("strict_video_mode", False)
        return cls(htf=htf, mtf=mtf, ltf=ltf, **kwargs)


@dataclass(frozen=True)
class RiskPlan:
    """Computed order risk & reward parameters in exact Decimal."""

    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    position_size: Decimal
    risk_amount: Decimal
    sl_distance: Decimal
    sl_pct: Decimal
    reward_multiple: Decimal
    erl_overshoot_ratio: Optional[Decimal] = None


@dataclass(frozen=True)
class GuardrailResult:
    """Outcome of production guardrail validation."""

    passed: bool
    code: str
    reason: str


class RiskSizer:
    """Dynamic position sizer, static 2.0R calculator, and guardrail enforcer."""

    def __init__(self, config: StrategyConfig):
        self.config = config

    def round_trip_friction_rate(self) -> Decimal:
        """Combined maker entry + taker/maker exit fee + slippage rate."""
        total_bps = self.config.maker_fee_bps + self.config.taker_fee_bps + self.config.slippage_bps
        return total_bps / BPS_DIVISOR

    def compute_take_profit(self, entry_price: Decimal, stop_loss: Decimal, bias: Bias) -> Decimal:
        """
        Compute static 2.0R Take Profit from Entry and Stop Loss.
        If `fee_adjusted_rr = True`, adds round-trip friction compensation so net R == reward_multiple.
        """
        entry = to_decimal(entry_price)
        sl = to_decimal(stop_loss)
        sl_dist = abs(entry - sl)
        if sl_dist <= ZERO:
            raise ValueError("Stop loss distance must be strictly positive.")

        target_dist = sl_dist * self.config.reward_multiple
        if self.config.fee_adjusted_rr:
            friction_per_unit = entry * self.round_trip_friction_rate()
            target_dist = target_dist + friction_per_unit

        if bias is Bias.BULLISH:
            return (entry + target_dist).quantize(Q6, rounding=ROUND_HALF_UP)
        return (entry - target_dist).quantize(Q6, rounding=ROUND_HALF_UP)

    def compute_position_size(
        self,
        account_equity: Decimal,
        entry_price: Decimal,
        stop_loss: Decimal,
        weight_multiplier: Decimal = Decimal("1.0"),
    ) -> Tuple[Decimal, Decimal]:
        """
        Calculate `position_size = (account_equity * risk_pct * weight_multiplier) / abs(entry - sl)`.
        Returns `(position_size, risk_amount)`.
        """
        equity = to_decimal(account_equity)
        entry = to_decimal(entry_price)
        sl = to_decimal(stop_loss)
        mult = to_decimal(weight_multiplier)
        sl_dist = abs(entry - sl)
        if equity <= ZERO or sl_dist <= ZERO or mult <= ZERO:
            return (ZERO, ZERO)

        risk_amount = (equity * self.config.risk_pct * mult).quantize(Q6, rounding=ROUND_HALF_UP)
        qty = (risk_amount / sl_dist).quantize(Q8, rounding=ROUND_HALF_UP)
        return (qty, risk_amount)

    def evaluate_guardrails(
        self,
        entry_price: Decimal,
        stop_loss: Decimal,
        take_profit: Decimal,
        bias: Bias,
        erl_price: Optional[Decimal] = None,
    ) -> Tuple[GuardrailResult, Optional[Decimal]]:
        """
        Validate `max_sl_pct` and `erl_overshoot_tolerance` guardrails.
        Returns `(GuardrailResult, erl_overshoot_ratio)`.
        """
        entry = to_decimal(entry_price)
        sl = to_decimal(stop_loss)
        tp = to_decimal(take_profit)
        sl_dist = abs(entry - sl)
        sl_pct = (sl_dist / entry) if entry > ZERO else ZERO

        if self.config.enable_max_sl_guard and sl_pct > self.config.max_sl_pct:
            return (
                GuardrailResult(
                    passed=False,
                    code="CANCELLED_SL_TOO_WIDE",
                    reason=f"SL width {sl_pct:.4%} exceeds max_sl_pct {self.config.max_sl_pct:.4%}",
                ),
                None,
            )

        overshoot_ratio: Optional[Decimal] = None
        if erl_price is not None:
            erl = to_decimal(erl_price)
            if bias is Bias.BULLISH and erl > entry:
                draw_dist = erl - entry
                overshoot = max(ZERO, tp - erl)
                overshoot_ratio = (overshoot / draw_dist).quantize(Q6, rounding=ROUND_HALF_UP)
            elif bias is Bias.BEARISH and erl < entry:
                draw_dist = entry - erl
                overshoot = max(ZERO, erl - tp)
                overshoot_ratio = (overshoot / draw_dist).quantize(Q6, rounding=ROUND_HALF_UP)

            if (
                self.config.enable_erl_cap
                and overshoot_ratio is not None
                and overshoot_ratio > self.config.erl_overshoot_tolerance
            ):
                return (
                    GuardrailResult(
                        passed=False,
                        code="CANCELLED_SL_TOO_WIDE",
                        reason=(
                            f"TP {tp} overshoots ERL {erl} by {overshoot_ratio:.2%} "
                            f"(limit {self.config.erl_overshoot_tolerance:.2%})"
                        ),
                    ),
                    overshoot_ratio,
                )

        return (GuardrailResult(passed=True, code="OK", reason="Guardrails passed"), overshoot_ratio)

    def build_plan(
        self,
        account_equity: Decimal,
        entry_price: Decimal,
        stop_loss: Decimal,
        bias: Bias,
        erl_price: Optional[Decimal] = None,
        weight_multiplier: Decimal = Decimal("1.0"),
    ) -> Tuple[RiskPlan, GuardrailResult]:
        """Build a full Decimal `RiskPlan` and evaluate all configured guardrails."""
        entry = to_decimal(entry_price)
        sl = to_decimal(stop_loss)
        if bias is Bias.BULLISH and sl >= entry:
            raise ValueError(f"Bullish SL ({sl}) must be strictly below Entry ({entry}).")
        if bias is Bias.BEARISH and sl <= entry:
            raise ValueError(f"Bearish SL ({sl}) must be strictly above Entry ({entry}).")

        tp = self.compute_take_profit(entry, sl, bias)
        qty, risk_amt = self.compute_position_size(account_equity, entry, sl, weight_multiplier)
        sl_dist = abs(entry - sl)
        sl_pct = (sl_dist / entry).quantize(Q6, rounding=ROUND_HALF_UP) if entry > ZERO else ZERO
        guard, overshoot = self.evaluate_guardrails(entry, sl, tp, bias, erl_price)

        plan = RiskPlan(
            entry_price=entry,
            stop_loss=sl,
            take_profit=tp,
            position_size=qty,
            risk_amount=risk_amt,
            sl_distance=sl_dist,
            sl_pct=sl_pct,
            reward_multiple=self.config.reward_multiple,
            erl_overshoot_ratio=overshoot,
        )
        return (plan, guard)

    def compute_trade_pnl(
        self,
        entry_price: Decimal,
        exit_price: Decimal,
        position_size: Decimal,
        bias: Bias,
        account_equity: Decimal,
    ) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Compute `(fees_paid, net_pnl, net_pnl_pct)` in strict Decimal.
        """
        entry = to_decimal(entry_price)
        exit_p = to_decimal(exit_price)
        qty = to_decimal(position_size)
        equity = to_decimal(account_equity)

        gross = (exit_p - entry) * qty if bias is Bias.BULLISH else (entry - exit_p) * qty
        notional = (entry + exit_p) * qty
        fee_rate = (self.config.maker_fee_bps + self.config.taker_fee_bps) / (Decimal("2") * BPS_DIVISOR)
        fees = (notional * fee_rate).quantize(Q6, rounding=ROUND_HALF_UP)
        net_pnl = (gross - fees).quantize(Q6, rounding=ROUND_HALF_UP)
        net_pnl_pct = (net_pnl / equity).quantize(Q6, rounding=ROUND_HALF_UP) if equity > ZERO else ZERO
        return (fees, net_pnl, net_pnl_pct)
