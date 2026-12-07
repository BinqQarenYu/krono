"""
src/quant/darwin/habitat_router.py — Multi-Species Habitat Router & Non-NEON Bot Adapters.

Coordinates the shared Darwin Natural Selection & Dual-Plane 2D Regime Core across
all non-NEON Kronos specialist bots while keeping live NEON strictly air-gapped:
- CELL_A_TREND       -> MACRO_STORM (Macro Plane), APEX_SCALPER (Micro Plane)
- CELL_B_RANGE       -> HVN_ABSORPTION (Micro Plane, via DarwinCellBRegimeFilter)
- CELL_D_VOL_IMPULSE -> STALKING_TIGER (Micro Plane), selective APEX_SCALPER
- CELL_C_TOXIC_CHOP  -> Global Shield (zero new entries; >=K_chop flat -> Cooldown Bench)
- NEON               -> Air-gapped / hard-rejected if mistakenly routed here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.config import DarwinMasterConfig, load_darwin_config
from src.quant.darwin.genome_archive import GenomeArchive
from src.quant.darwin.hysteresis_sm import RegimeHysteresisStateMachine
from src.quant.darwin.models import (
    BotSpecies,
    HabitatDecision,
    HysteresisTransition,
    MarketMicroSnapshot,
    RegimeCell,
    RegimePlane,
    RegimePoint,
)
from src.quant.darwin.regime_features import (
    compute_friction_damped_kelly,
    compute_regime_point,
)
from src.quant.darwin.stream_guard import BinanceStreamGuard, WSControlFrame
from src.quant.darwin.universe_rotator import DarwinUniverseRotator, SwapEvent


ZERO = Decimal("0")

BOT_HABITAT_MAP: Dict[BotSpecies, Tuple[RegimePlane, FrozenSet[RegimeCell]]] = {
    BotSpecies.MACRO_STORM: (
        RegimePlane.MACRO,
        frozenset({RegimeCell.CELL_A_TREND}),
    ),
    BotSpecies.APEX_SCALPER: (
        RegimePlane.MICRO,
        frozenset({RegimeCell.CELL_A_TREND, RegimeCell.CELL_D_VOL_IMPULSE}),
    ),
    BotSpecies.HVN_ABSORPTION: (
        RegimePlane.MICRO,
        frozenset({RegimeCell.CELL_B_RANGE}),
    ),
    BotSpecies.STALKING_TIGER: (
        RegimePlane.MICRO,
        frozenset({RegimeCell.CELL_D_VOL_IMPULSE, RegimeCell.CELL_A_TREND}),
    ),
}


class DarwinHabitatRouter:
    """
    Unified non-NEON Natural Selection & Regime Habitat Coordinator.
    """

    def __init__(
        self,
        config: Optional[DarwinMasterConfig] = None,
        archive: Optional[GenomeArchive] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
        max_sequence_gap: int = 1,
    ):
        self.cfg = config or load_darwin_config()
        self.audit = audit_logger or DarwinAuditLogger()
        self.archive = archive or GenomeArchive(audit_logger=self.audit)
        self.rotator = DarwinUniverseRotator(
            config=self.cfg.arena,
            audit_logger=self.audit,
            max_sequence_gap=max_sequence_gap,
        )
        self.state_machine = RegimeHysteresisStateMachine(
            config=self.cfg.regime,
            audit_logger=self.audit,
        )
        self.stream_guard = BinanceStreamGuard(
            config=self.cfg.stream_guard,
            audit_logger=self.audit,
        )
        self._latest_points: Dict[Tuple[str, RegimePlane], RegimePoint] = {}
        self._latest_transitions: Dict[Tuple[str, RegimePlane], HysteresisTransition] = {}
        self.btc_1m_return_pct: Decimal = ZERO

    def update_btc_macro_tide(self, btc_1m_return_pct: Decimal) -> None:
        """Lesson #29: Sovereign BTC 1m macro tide feed."""
        self.btc_1m_return_pct = btc_1m_return_pct

    def set_open_position(self, symbol: str, has_open: bool) -> None:
        self.rotator.set_open_position(symbol, has_open)

    def ingest_tick(
        self,
        snapshot: MarketMicroSnapshot,
        plane: RegimePlane,
        now_ms: int,
        open_position_side: Optional[str] = None,
        real_bars_micro: Optional[int] = None,
        real_bars_macro: Optional[int] = None,
    ) -> Tuple[bool, Optional[RegimePoint], Optional[HysteresisTransition], str]:
        """
        Full pipeline step for one (symbol, plane) snapshot:
          1. Compute 2D RegimePoint (x_t, y_t, EV_net, R_drag, jump_ratio).
          2. Advance Asymmetric Hysteresis State Machine.
          3. Feed Anti-GIGO Two-Tier Arena Rotator.
        """
        sym = snapshot.symbol.upper()
        # Pre-check Anti-GIGO before mutating state machine so corrupt ticks cannot pollute hysteresis latches
        valid, reject_reason = self.rotator.validate_snapshot(snapshot, now_ms, plane=plane)
        if not valid:
            self.rotator.ingest_observation(
                snapshot=snapshot,
                point=compute_regime_point(snapshot, plane, self.cfg.regime, self.cfg.arena),
                cell=RegimeCell.CELL_C_TOXIC_CHOP,
                plane=plane,
                now_ms=now_ms,
                real_bars_micro=real_bars_micro,
                real_bars_macro=real_bars_macro,
            )
            return False, None, None, reject_reason

        point = compute_regime_point(snapshot, plane, self.cfg.regime, self.cfg.arena)
        transition = self.state_machine.step(point, open_position_side=open_position_side)
        accepted, stage_msg = self.rotator.ingest_observation(
            snapshot=snapshot,
            point=point,
            cell=transition.curr_cell,
            plane=plane,
            now_ms=now_ms,
            real_bars_micro=real_bars_micro,
            real_bars_macro=real_bars_macro,
        )

        self._latest_points[(sym, plane)] = point
        self._latest_transitions[(sym, plane)] = transition
        return accepted, point, transition, stage_msg

    def advance_bar_and_sync_streams(
        self,
        now_sec: Optional[float] = None,
        force_flush: bool = False,
    ) -> Tuple[List[SwapEvent], List[WSControlFrame]]:
        """Ticks cooldowns, refreshes Top 12 Ring, queues WS diffs, and flushes on batch timer."""
        swaps = self.rotator.advance_bar()
        for sw in swaps:
            if sw.action == "EVICT_ARENA":
                self.stream_guard.queue_evict(sw.symbol)
                self.state_machine.reset_symbol(sw.symbol)
            elif sw.action == "ADMIT_ARENA":
                self.stream_guard.queue_admit(sw.symbol, deep_execution_ring=False)
            elif sw.action == "PROMOTE_RING":
                self.stream_guard.queue_admit(sw.symbol, deep_execution_ring=True)
            elif sw.action == "DEMOTE_RING":
                self.stream_guard.queue_demote_ring(sw.symbol)

        frames = self.stream_guard.flush_swap_batch(now_sec=now_sec, force=force_flush)
        return swaps, frames

    def evaluate_habitat(
        self,
        symbol: str,
        bot_species: BotSpecies,
        proposed_side: Optional[str] = None,
        account_equity_usd: Decimal = Decimal("1000.00"),
    ) -> HabitatDecision:
        """
        Determines whether `bot_species` is permitted to trade `symbol` right now,
        enforcing NEON isolation, WARMING_UP locks, Top-12 Ring, Cell exclusivity,
        BTC Macro Tide Gate, Corner-Jump cooldowns, and Friction-Damped Kelly sizing.
        """
        if str(bot_species).upper() in self.cfg.excluded_bots:
            raise ValueError("NEON bot is live and strictly air-gapped from Darwin Habitat routing.")

        sym = symbol.upper()
        plane, allowed_cells = BOT_HABITAT_MAP[bot_species]
        point = self._latest_points.get((sym, plane))
        transition = self._latest_transitions.get((sym, plane))

        if point is None or transition is None:
            return HabitatDecision(
                symbol=sym,
                bot_species=bot_species,
                plane=plane,
                cell=RegimeCell.CELL_C_TOXIC_CHOP,
                approved=False,
                reason="NO_REGIME_OBSERVATION",
                x_t=ZERO,
                y_t=Decimal("1"),
                ev_net_pct=Decimal("-1"),
                r_drag=Decimal("10"),
                kelly_weight=ZERO,
            )

        # 1. Arena Warmup & Two-Tier Execution Ring Lock
        require_ring = bot_species in (
            BotSpecies.STALKING_TIGER,
            BotSpecies.HVN_ABSORPTION,
            BotSpecies.APEX_SCALPER,
        )
        eligible, elig_reason = self.rotator.can_trade(sym, plane, require_execution_ring=require_ring)
        if not eligible:
            return HabitatDecision(
                symbol=sym,
                bot_species=bot_species,
                plane=plane,
                cell=transition.curr_cell,
                approved=False,
                reason=f"ARENA_LOCK:{elig_reason}",
                x_t=point.x_t,
                y_t=point.y_t,
                ev_net_pct=point.ev_net_pct,
                r_drag=point.r_drag,
                kelly_weight=ZERO,
                zero_flow_exit_triggered=transition.zero_flow_inversion,
            )

        # 2. Hard Cell-C Shield & Corner-Jump Cooldown
        if not transition.entries_allowed or transition.curr_cell == RegimeCell.CELL_C_TOXIC_CHOP:
            return HabitatDecision(
                symbol=sym,
                bot_species=bot_species,
                plane=plane,
                cell=transition.curr_cell,
                approved=False,
                reason=f"CELL_OR_COOLDOWN_BLOCK:{transition.reason}",
                x_t=point.x_t,
                y_t=point.y_t,
                ev_net_pct=point.ev_net_pct,
                r_drag=point.r_drag,
                kelly_weight=ZERO,
                zero_flow_exit_triggered=transition.zero_flow_inversion,
            )

        # 3. Multi-Species Habitat Exclusivity
        if transition.curr_cell not in allowed_cells:
            return HabitatDecision(
                symbol=sym,
                bot_species=bot_species,
                plane=plane,
                cell=transition.curr_cell,
                approved=False,
                reason=f"HABITAT_MISMATCH:{bot_species.value}_EXCLUDES_{transition.curr_cell.value}",
                x_t=point.x_t,
                y_t=point.y_t,
                ev_net_pct=point.ev_net_pct,
                r_drag=point.r_drag,
                kelly_weight=ZERO,
                zero_flow_exit_triggered=transition.zero_flow_inversion,
            )

        # 4. Directional alignment for trend/impulse cells (Cell A & Cell D)
        side_u = proposed_side.upper() if proposed_side else None
        if side_u in ("BUY", "LONG") and transition.curr_cell in (RegimeCell.CELL_A_TREND, RegimeCell.CELL_D_VOL_IMPULSE):
            if point.x_t <= ZERO:
                return HabitatDecision(
                    symbol=sym,
                    bot_species=bot_species,
                    plane=plane,
                    cell=transition.curr_cell,
                    approved=False,
                    reason=f"FLOW_DIRECTION_CONFLICT:BUY_WITH_x_t={point.x_t}",
                    x_t=point.x_t,
                    y_t=point.y_t,
                    ev_net_pct=point.ev_net_pct,
                    r_drag=point.r_drag,
                    kelly_weight=ZERO,
                    zero_flow_exit_triggered=transition.zero_flow_inversion,
                )
        elif side_u in ("SELL", "SHORT") and transition.curr_cell in (RegimeCell.CELL_A_TREND, RegimeCell.CELL_D_VOL_IMPULSE):
            if point.x_t >= ZERO:
                return HabitatDecision(
                    symbol=sym,
                    bot_species=bot_species,
                    plane=plane,
                    cell=transition.curr_cell,
                    approved=False,
                    reason=f"FLOW_DIRECTION_CONFLICT:SELL_WITH_x_t={point.x_t}",
                    x_t=point.x_t,
                    y_t=point.y_t,
                    ev_net_pct=point.ev_net_pct,
                    r_drag=point.r_drag,
                    kelly_weight=ZERO,
                    zero_flow_exit_triggered=transition.zero_flow_inversion,
                )

        # 5. Lesson #29: Sovereign BTC Macro Tide Gate for altcoin LONGs on Micro Plane
        if (
            plane == RegimePlane.MICRO
            and sym != "BTCUSDT"
            and side_u in ("BUY", "LONG")
            and self.btc_1m_return_pct <= Decimal("-0.0035")
        ):
            return HabitatDecision(
                symbol=sym,
                bot_species=bot_species,
                plane=plane,
                cell=transition.curr_cell,
                approved=False,
                reason=f"BTC_MACRO_TIDE_VETO:{self.btc_1m_return_pct}",
                x_t=point.x_t,
                y_t=point.y_t,
                ev_net_pct=point.ev_net_pct,
                r_drag=point.r_drag,
                kelly_weight=ZERO,
                zero_flow_exit_triggered=transition.zero_flow_inversion,
            )

        # 6. Compute Friction-Damped Fractional Kelly from Niche Champion Genome
        champion = self.archive.get_champion(bot_species, transition.curr_cell)
        base_kelly = champion.kelly_fraction if champion else Decimal("0.10")
        kelly_w, _ = compute_friction_damped_kelly(
            base_kelly=base_kelly,
            y_t=point.y_t,
            jump_ratio=point.jump_ratio,
            account_equity_usd=account_equity_usd,
            regime_cfg=self.cfg.regime,
        )

        return HabitatDecision(
            symbol=sym,
            bot_species=bot_species,
            plane=plane,
            cell=transition.curr_cell,
            approved=True,
            reason="DARWIN_HABITAT_APPROVED",
            x_t=point.x_t,
            y_t=point.y_t,
            ev_net_pct=point.ev_net_pct,
            r_drag=point.r_drag,
            kelly_weight=kelly_w,
            zero_flow_exit_triggered=transition.zero_flow_inversion,
        )

    def get_candidates_for_bot(
        self,
        bot_species: BotSpecies,
        limit: int = 5,
    ) -> List[str]:
        """Returns top opportunity-scored Arena symbols currently inhabiting `bot_species`'s Cell(s)."""
        plane, allowed_cells = BOT_HABITAT_MAP[bot_species]
        candidates: List[Tuple[Decimal, str]] = []
        for sym, slot in self.rotator.slots.items():
            dec = self.evaluate_habitat(sym, bot_species)
            if dec.approved and dec.cell in allowed_cells:
                candidates.append((slot.opportunity_score, sym))
        candidates.sort(key=lambda item: item[0], reverse=True)
        return [sym for _, sym in candidates[:limit]]


class DarwinCellBRegimeFilter:
    """
    Drop-in RegimeFilterHook adapter for HvnAbsorptionEngine.
    Enables HVN-DOM-Absorption strictly when `symbol` inhabits CELL_B_RANGE
    inside the Top-12 Execution Ring, and auto-disarms outside Cell B.
    """

    def __init__(self, router: DarwinHabitatRouter, symbol: str):
        self.router = router
        self.symbol = symbol.upper()

    def allow_mean_reversion(
        self,
        price: Decimal,
        atr_1m: Decimal,
        short_return_pct: Decimal,
    ) -> Tuple[bool, str]:
        decision = self.router.evaluate_habitat(self.symbol, BotSpecies.HVN_ABSORPTION)
        if decision.approved:
            return True, f"DARWIN_CELL_B_OK(x={decision.x_t},y={decision.y_t})"
        return False, decision.reason
