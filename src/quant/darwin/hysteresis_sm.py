"""
src/quant/darwin/hysteresis_sm.py — Asymmetric Hysteresis 2D Regime State Machine.

Prevents boundary whipsaws and late exits across both Micro and Macro planes:
1. Asymmetric Hysteresis (tau + delta_in to enter, tau - delta_out to release).
2. Hard Cell-C Toxic Override (R_drag > 0.30 / jump shock / EV_net <= epsilon_min).
3. Zero-Flow Inversion Override (sign(x_t) crosses 0 during an open directional trade).
4. Corner-Jump Cooldown (diagonal transitions A <-> C or B <-> D arm cooldown_bars).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Optional, Tuple

from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.config import RegimeConfig
from src.quant.darwin.models import (
    HysteresisTransition,
    NicheGenome,
    RegimeCell,
    RegimePlane,
    RegimePoint,
)


ZERO = Decimal("0")

_DIAGONAL_PAIRS = frozenset({
    frozenset({RegimeCell.CELL_A_TREND, RegimeCell.CELL_C_TOXIC_CHOP}),
    frozenset({RegimeCell.CELL_B_RANGE, RegimeCell.CELL_D_VOL_IMPULSE}),
})


@dataclass
class _AxisState:
    """Per-(symbol, plane) latched hysteresis memory."""
    x_high: bool = False
    y_high: bool = True  # Fail-closed start in Cell C until verified clean
    cell: RegimeCell = RegimeCell.CELL_C_TOXIC_CHOP
    last_x_t: Optional[Decimal] = None
    cooldown_remaining_bars: int = 0
    transition_count: int = 0
    eval_count: int = 0


def _cell_from_axes(x_high: bool, y_high: bool) -> RegimeCell:
    if x_high and not y_high:
        return RegimeCell.CELL_A_TREND
    if not x_high and not y_high:
        return RegimeCell.CELL_B_RANGE
    if not x_high and y_high:
        return RegimeCell.CELL_C_TOXIC_CHOP
    return RegimeCell.CELL_D_VOL_IMPULSE


class RegimeHysteresisStateMachine:
    """
    Deterministic dual-plane 2D regime state machine with asymmetric hysteresis,
    zero-flow inversion detection, and diagonal corner-jump cooldowns.
    """

    def __init__(
        self,
        config: Optional[RegimeConfig] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
    ):
        self.cfg = config or RegimeConfig()
        self.audit = audit_logger or DarwinAuditLogger()
        self._states: Dict[Tuple[str, RegimePlane], _AxisState] = {}

    def get_cell(self, symbol: str, plane: RegimePlane) -> RegimeCell:
        state = self._states.get((symbol.upper(), plane))
        return state.cell if state else RegimeCell.CELL_C_TOXIC_CHOP

    def get_flip_rate(self, symbol: str, plane: RegimePlane) -> Decimal:
        state = self._states.get((symbol.upper(), plane))
        if not state or state.eval_count <= 1:
            return ZERO
        return (Decimal(state.transition_count) / Decimal(state.eval_count)).quantize(Decimal("0.0001"))

    def reset_symbol(self, symbol: str) -> None:
        sym = symbol.upper()
        for plane in (RegimePlane.MICRO, RegimePlane.MACRO):
            self._states.pop((sym, plane), None)

    def step(
        self,
        point: RegimePoint,
        open_position_side: Optional[str] = None,
        genome_override: Optional[NicheGenome] = None,
    ) -> HysteresisTransition:
        """
        Advance the state machine by one RegimePoint observation.
        Optionally accepts a promoted NicheGenome to use evolved hysteresis thresholds.
        """
        sym = point.symbol.upper()
        key = (sym, point.plane)
        state = self._states.get(key)
        is_first_tick = state is None
        if state is None:
            state = _AxisState()
            self._states[key] = state

        prev_cell = state.cell
        prev_x = state.last_x_t

        tau_x = genome_override.tau_x if genome_override else self.cfg.tau_x
        tau_y = genome_override.tau_y if genome_override else self.cfg.tau_y
        dx_in = genome_override.delta_x_in if genome_override else self.cfg.delta_x_in
        dx_out = genome_override.delta_x_out if genome_override else self.cfg.delta_x_out
        dy_in = genome_override.delta_y_in if genome_override else self.cfg.delta_y_in
        dy_out = genome_override.delta_y_out if genome_override else self.cfg.delta_y_out
        cd_bars = genome_override.cooldown_bars if genome_override else self.cfg.cooldown_bars_corner_jump

        abs_x = abs(point.x_t)

        # 1. Zero-Flow Inversion Override (check before mutating last_x_t)
        # Triggers both on the exact zero-crossing bar AND persistently while flow remains adverse.
        zero_flow_inversion = False
        if open_position_side is not None:
            side = open_position_side.upper()
            if side == "BUY":
                if point.x_t < ZERO or (prev_x is not None and prev_x > ZERO and point.x_t <= ZERO):
                    zero_flow_inversion = True
            elif side == "SELL":
                if point.x_t > ZERO or (prev_x is not None and prev_x < ZERO and point.x_t >= ZERO):
                    zero_flow_inversion = True

        # 2. Asymmetric Hysteresis Latch Evaluation
        reason = "HYSTERESIS_HOLD"
        if point.toxic_override:
            # Hard trapdoor to Cell C: force y_high=True, x_high=False so exit requires full release
            state.x_high = False
            state.y_high = True
            curr_cell = RegimeCell.CELL_C_TOXIC_CHOP
            reason = f"TOXIC_OVERRIDE:{point.toxic_reason}"
        else:
            if not state.x_high:
                if abs_x >= (tau_x + dx_in):
                    state.x_high = True
            else:
                if abs_x <= (tau_x - dx_out):
                    state.x_high = False

            if not state.y_high:
                if point.y_t >= (tau_y + dy_in):
                    state.y_high = True
            else:
                if point.y_t <= (tau_y - dy_out):
                    state.y_high = False

            curr_cell = _cell_from_axes(state.x_high, state.y_high)
            if curr_cell != prev_cell:
                reason = f"TRANSITION:{prev_cell.value}->{curr_cell.value}"

        # 3. Diagonal Corner-Jump Cooldown (A <-> C or B <-> D)
        cell_changed = curr_cell != prev_cell
        is_corner_jump = (
            not is_first_tick
            and cell_changed
            and frozenset({prev_cell, curr_cell}) in _DIAGONAL_PAIRS
        )

        if is_corner_jump:
            state.cooldown_remaining_bars = cd_bars
            reason = f"CORNER_JUMP_COOLDOWN:{prev_cell.value}->{curr_cell.value}({cd_bars}b)"
        elif state.cooldown_remaining_bars > 0:
            state.cooldown_remaining_bars -= 1

        # 4. Update state counters
        state.cell = curr_cell
        state.last_x_t = point.x_t
        state.eval_count += 1
        if cell_changed and not is_first_tick:
            state.transition_count += 1

        entries_allowed = (
            curr_cell != RegimeCell.CELL_C_TOXIC_CHOP
            and state.cooldown_remaining_bars == 0
            and not point.toxic_override
        )

        transition = HysteresisTransition(
            symbol=sym,
            plane=point.plane,
            timestamp_ms=point.timestamp_ms,
            prev_cell=prev_cell,
            curr_cell=curr_cell,
            x_t=point.x_t,
            y_t=point.y_t,
            cell_changed=cell_changed,
            is_corner_jump=is_corner_jump,
            cooldown_remaining_bars=state.cooldown_remaining_bars,
            zero_flow_inversion=zero_flow_inversion,
            entries_allowed=entries_allowed,
            reason=reason,
        )

        if cell_changed or zero_flow_inversion or point.toxic_override:
            self.audit.emit(
                event_type="REGIME_TRANSITION" if cell_changed else ("ZERO_FLOW_INVERSION" if zero_flow_inversion else "EV_NET_VETO"),
                symbol=sym,
                payload={
                    "plane": point.plane.value,
                    "prev_cell": prev_cell.value,
                    "curr_cell": curr_cell.value,
                    "x_t": point.x_t,
                    "y_t": point.y_t,
                    "ev_net_pct": point.ev_net_pct,
                    "r_drag": point.r_drag,
                    "is_corner_jump": is_corner_jump,
                    "cooldown_remaining_bars": state.cooldown_remaining_bars,
                    "zero_flow_inversion": zero_flow_inversion,
                    "reason": reason,
                },
            )

        return transition
