"""
src/quant/alpha/safety_wrapper.py — Immutable External Risk Envelope Around ALPHA.

Hardcoded risk guardrails that sit strictly OUTSIDE ALPHA's Policy+Value network:
- ALPHA learns freely inside these bounds and can NEVER override them.
- Never blocks defensive exits (EXIT_FLAT / SCALE_OUT); only vetoes unsafe new entries.
- Enforces: Max Drawdown kill-switch, Spread & R_drag <= 0.30 veto, Cell-C toxic shield,
  Binance StreamGuard rate-limit protection, small-account $50 notional cap,
  NEON air-gap, and AWS-exclusive live execution (AGENTS.md Invariant #8).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from typing import Optional

from src.quant.darwin.models import RateLimitZone, RegimeCell
from src.quant.darwin.stream_guard import BinanceStreamGuard
from src.quant.alpha.schemas import AlphaAction


ZERO = Decimal("0")


@dataclass(frozen=True)
class SafetyEnvelopeConfig:
    """Immutable institutional risk boundaries."""
    max_drawdown_kill_pct: Decimal = Decimal("0.0800")       # 8.0% equity drawdown kill-switch
    max_spread_bps: Decimal = Decimal("25.0")
    max_r_drag: Decimal = Decimal("0.3000")                  # Lesson #47
    small_account_equity_ceiling_usd: Decimal = Decimal("2500.00")
    small_account_notional_cap_usd: Decimal = Decimal("50.00")


@dataclass(frozen=True)
class SafetyGateVerdict:
    """Result of passing ALPHA's proposed action through the immutable safety wrapper."""
    requested_action: AlphaAction
    permitted_action: AlphaAction
    approved: bool
    veto_code: Optional[str]
    reason: str
    capped_notional_usd: Decimal


class AlphaImmutableSafetyWrapper:
    """
    External risk guardian wrapping ALPHA Brain A.
    """

    def __init__(
        self,
        config: Optional[SafetyEnvelopeConfig] = None,
        stream_guard: Optional[BinanceStreamGuard] = None,
    ):
        self.cfg = config or SafetyEnvelopeConfig()
        self.stream_guard = stream_guard

    def enforce(
        self,
        requested_action: AlphaAction,
        target_bot: str,
        current_drawdown_pct: Decimal,
        spread_bps: Decimal,
        r_drag: Decimal,
        regime_cell: RegimeCell,
        account_equity_usd: Decimal,
        proposed_notional_usd: Decimal,
        is_live_order: bool = False,
    ) -> SafetyGateVerdict:
        """
        Audits ALPHA's proposed action against immutable hard guardrails.
        Defensive actions (HOLD, SCALE_OUT, EXIT_FLAT) are never blocked from reducing risk.
        """
        if target_bot.strip().upper() == "NEON":
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="NEON_LIVE_AIRGAP",
                reason="Live NEON bot is strictly air-gapped from ALPHA control.",
                capped_notional_usd=ZERO,
            )

        # AGENTS.md Invariant #8: AWS-exclusive live capital execution
        if is_live_order:
            tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
            if tag != "AWS":
                return SafetyGateVerdict(
                    requested_action=requested_action,
                    permitted_action=AlphaAction.HOLD,
                    approved=False,
                    veto_code="AWS_EXCLUSIVE_LIVE_GUARD",
                    reason=f"Live execution forbidden on instance tag '{tag}' (AGENTS.md #8).",
                    capped_notional_usd=ZERO,
                )

        # Defensive / non-entry actions always permitted (never trap open risk!)
        if requested_action in (AlphaAction.HOLD, AlphaAction.SCALE_OUT, AlphaAction.EXIT_FLAT):
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=requested_action,
                approved=True,
                veto_code=None,
                reason="DEFENSIVE_OR_HOLD_PERMITTED",
                capped_notional_usd=max(ZERO, proposed_notional_usd),
            )

        # Entry actions (ENTER_LONG / ENTER_SHORT) must pass all hard shields
        if current_drawdown_pct >= self.cfg.max_drawdown_kill_pct:
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="MAX_DRAWDOWN_KILL_SWITCH",
                reason=f"Drawdown {current_drawdown_pct*100:.2f}% >= kill limit {self.cfg.max_drawdown_kill_pct*100:.2f}%.",
                capped_notional_usd=ZERO,
            )

        if regime_cell == RegimeCell.CELL_C_TOXIC_CHOP:
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="CELL_C_TOXIC_SHIELD",
                reason="Cell C (Toxic Chop) hard no-trade shield active.",
                capped_notional_usd=ZERO,
            )

        if spread_bps > self.cfg.max_spread_bps:
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="SPREAD_VETO",
                reason=f"Spread {spread_bps} bps > max {self.cfg.max_spread_bps} bps.",
                capped_notional_usd=ZERO,
            )

        if r_drag > self.cfg.max_r_drag:
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="R_DRAG_FRICTION_VETO",
                reason=f"Friction drag {r_drag} > {self.cfg.max_r_drag} (Lesson #47).",
                capped_notional_usd=ZERO,
            )

        if self.stream_guard is not None and self.stream_guard.zone == RateLimitZone.RED:
            return SafetyGateVerdict(
                requested_action=requested_action,
                permitted_action=AlphaAction.HOLD,
                approved=False,
                veto_code="BINANCE_RATE_LIMIT_RED_SHIELD",
                reason="Binance 1m API weight in RED zone (>=75%); new entries frozen.",
                capped_notional_usd=ZERO,
            )

        capped = max(ZERO, proposed_notional_usd)
        if account_equity_usd <= self.cfg.small_account_equity_ceiling_usd:
            capped = min(capped, self.cfg.small_account_notional_cap_usd)

        return SafetyGateVerdict(
            requested_action=requested_action,
            permitted_action=requested_action,
            approved=True,
            veto_code=None,
            reason="SAFETY_ENVELOPE_CLEARED",
            capped_notional_usd=capped,
        )
