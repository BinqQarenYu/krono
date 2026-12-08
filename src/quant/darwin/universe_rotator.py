"""
src/quant/darwin/universe_rotator.py — Anti-GIGO Two-Tier Natural Selection Arena.

Implements the 50 -> 12 Natural Selection Funnel reconciling the Darwin Arena with
Kronos Lessons #18, #28, and #55:
- Outer Observation Pool (50 slots): lightweight discovery & regime scoring.
- Inner Execution Ring (Top 10-12 hyper-liquid survivors): deep orderflow streams.
- Anti-GIGO Hygiene: rejects stale timestamps, synthetic ticks, sequence gaps,
  wide spreads, and >35% 24h outlier shocks; mandates >=3-bar persistence & WARMING_UP lock.
- Flat-Only Evictions: Cell-C chop streak (>=K_chop), rolling EV_net <= 0 over M evals,
  or challenger beating weakest flat active slot by +delta_swap -> Cooldown Bench (20 bars).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Dict, List, Optional, Set, Tuple

from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.config import ArenaConfig
from src.quant.darwin.models import (
    ArenaSlot,
    AssetStage,
    MarketMicroSnapshot,
    RegimeCell,
    RegimePlane,
    RegimePoint,
)


ZERO = Decimal("0")
ONE = Decimal("1")
Q4 = Decimal("0.0001")


@dataclass(frozen=True)
class SwapEvent:
    """Recorded admission or eviction event for batched WS synchronization."""
    action: str          # "ADMIT_ARENA", "EVICT_ARENA", "PROMOTE_RING", "DEMOTE_RING"
    symbol: str
    reason: str
    opportunity_score: Decimal


class DarwinUniverseRotator:
    """
    Three-stage Anti-GIGO natural selection rotator:
      DISCOVERY -> PROBATION (>=3 bars) -> WARMING_UP -> ACTIVE_ARENA (<=50) -> EXECUTION_RING (<=12)
      Evicted flat slots -> COOLDOWN_BENCH (20 bars) -> PROBATION
    """

    def __init__(
        self,
        config: Optional[ArenaConfig] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
        max_sequence_gap: int = 1,
    ):
        self.cfg = config or ArenaConfig()
        self.audit = audit_logger or DarwinAuditLogger()
        self.max_sequence_gap = max(1, int(max_sequence_gap))
        self.slots: Dict[str, ArenaSlot] = {}
        self.pending_swaps: List[SwapEvent] = []

    def get_slot(self, symbol: str) -> Optional[ArenaSlot]:
        return self.slots.get(symbol.upper())

    def set_open_position(self, symbol: str, has_open: bool) -> None:
        """Mark whether any non-NEON bot holds an active position on symbol (blocks eviction)."""
        sym = symbol.upper()
        if sym in self.slots:
            self.slots[sym].has_open_position = bool(has_open)

    def validate_snapshot(
        self,
        snapshot: MarketMicroSnapshot,
        now_ms: int,
        plane: RegimePlane = RegimePlane.MICRO,
    ) -> Tuple[bool, str]:
        """Anti-GIGO filter: rejects corrupt, stale, synthetic, or gapped market ticks (per-plane monotonic)."""
        sym = snapshot.symbol.upper()
        if not sym.isascii() or not sym.isalnum():
            return False, "INVALID_SYMBOL_CHARS"
        if not sym.endswith(self.cfg.quote_asset):
            return False, "NON_QUOTE_ASSET"
        if sym in self.cfg.excluded_symbols:
            return False, "EXCLUDED_SYMBOL"
        if self.cfg.enforce_verified_crypto_allowlist and sym not in self.cfg.verified_crypto_allowlist:
            return False, "UNVERIFIED_OR_NON_CRYPTO_SYMBOL"
        if snapshot.is_synthetic:
            return False, "SYNTHETIC_TICK_REJECTED"
        if snapshot.timestamp_ms <= 0 or (now_ms - snapshot.timestamp_ms) > self.cfg.max_tick_age_ms:
            return False, "STALE_TIMESTAMP"
        if snapshot.timestamp_ms > now_ms + 2000:
            return False, "FUTURE_TIMESTAMP_ANOMALY"
        if snapshot.last_price <= ZERO or snapshot.best_bid <= ZERO or snapshot.best_ask <= snapshot.best_bid:
            return False, "CORRUPT_PRICE_OR_BOOK"

        mid = (snapshot.best_bid + snapshot.best_ask) / Decimal("2")
        spread_bps = ((snapshot.best_ask - snapshot.best_bid) / mid) * Decimal("10000")
        if spread_bps > self.cfg.max_spread_bps:
            return False, f"SPREAD_TOO_WIDE:{spread_bps:.2f}bps"
        if snapshot.turnover_24h_usd < self.cfg.min_24h_turnover_usd:
            return False, "LOW_LIQUIDITY_TURNOVER"
        # Lesson #28: Macro Outlier Shield (reject >35% 24h shock coins)
        if abs(snapshot.price_change_24h_pct) > self.cfg.max_24h_abs_change_pct:
            return False, f"OUTLIER_24H_SHOCK:{snapshot.price_change_24h_pct}%"

        existing = self.slots.get(sym)
        if existing is not None:
            prev_ts = existing.last_timestamp_by_plane.get(plane, 0)
            if prev_ts > 0 and snapshot.timestamp_ms <= prev_ts:
                return False, "NON_MONOTONIC_TIMESTAMP"
            prev_seq = existing.last_sequence_by_plane.get(plane)
            if snapshot.sequence_id is not None and prev_seq is not None:
                delta_seq = snapshot.sequence_id - prev_seq
                if delta_seq <= 0:
                    return False, "STALE_OR_DUPLICATE_SEQUENCE"
                if delta_seq > self.max_sequence_gap:
                    return False, f"ORDERBOOK_SEQUENCE_GAP:{delta_seq}"

        return True, "OK"

    def compute_opportunity_score(
        self,
        snapshot: MarketMicroSnapshot,
        point: RegimePoint,
        cell: RegimeCell,
    ) -> Decimal:
        """
        Computes Opportunity Score S_i in Decimal:
          S_i = (EV_net_scaled * (1 - y_t) * liq_factor) - r_drag_penalty
        Cell C assets are clamped to -1.0000 so toxic chop never outranks healthy habitats.
        """
        if cell == RegimeCell.CELL_C_TOXIC_CHOP or point.toxic_override:
            return Decimal("-1.0000")

        ev_component = max(ZERO, point.ev_net_pct * Decimal("40"))  # 2.5% EV_net -> 1.00
        clean_friction = max(Decimal("0.05"), ONE - point.y_t)
        flow_strength = Decimal("0.50") + (abs(point.x_t) * Decimal("0.50"))

        turnover_ratio = float(max(ONE, snapshot.turnover_24h_usd / Decimal("10000000")))
        liq_factor = Decimal(str(round(1.0 + math.log10(turnover_ratio), 4)))

        raw_score = (ev_component * clean_friction * flow_strength * liq_factor) - (point.r_drag * Decimal("0.50"))
        return raw_score.quantize(Q4, rounding=ROUND_HALF_UP)

    def active_arena_symbols(self) -> List[str]:
        return [
            sym
            for sym, slot in self.slots.items()
            if slot.stage in (AssetStage.WARMING_UP, AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING)
        ]

    def execution_ring_symbols(self) -> List[str]:
        return [
            sym
            for sym, slot in self.slots.items()
            if slot.stage == AssetStage.EXECUTION_RING
        ]

    def can_trade(
        self,
        symbol: str,
        plane: RegimePlane,
        require_execution_ring: bool = True,
    ) -> Tuple[bool, str]:
        """Strict trading eligibility check enforcing WARMING_UP and Execution Ring locks."""
        slot = self.slots.get(symbol.upper())
        if slot is None:
            return False, "SYMBOL_NOT_IN_ARENA"
        if slot.stage == AssetStage.WARMING_UP:
            return False, "WARMING_UP_LOCK"
        if slot.stage == AssetStage.COOLDOWN_BENCH:
            return False, f"COOLDOWN_BENCH({slot.cooldown_remaining_bars}b)"
        if slot.stage in (AssetStage.DISCOVERY, AssetStage.PROBATION):
            return False, f"NOT_ADMITTED:{slot.stage.value}"
        if require_execution_ring and slot.stage != AssetStage.EXECUTION_RING:
            return False, "OUTSIDE_TOP_12_EXECUTION_RING"
        if plane == RegimePlane.MICRO and slot.warmup_bars_micro < self.cfg.warmup_bars_micro:
            return False, f"MICRO_WARMUP_INCOMPLETE({slot.warmup_bars_micro}/{self.cfg.warmup_bars_micro})"
        if plane == RegimePlane.MACRO and slot.warmup_bars_macro < self.cfg.warmup_bars_macro:
            return False, f"MACRO_WARMUP_INCOMPLETE({slot.warmup_bars_macro}/{self.cfg.warmup_bars_macro})"
        return True, "ELIGIBLE"

    def ingest_observation(
        self,
        snapshot: MarketMicroSnapshot,
        point: RegimePoint,
        cell: RegimeCell,
        plane: RegimePlane,
        now_ms: int,
        real_bars_micro: Optional[int] = None,
        real_bars_macro: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """
        Ingests one market observation for a symbol, enforcing Anti-GIGO validation,
        persistence counting, warmup progression, chop/EV tracking, and flat-only eviction.
        """
        sym = snapshot.symbol.upper()
        valid, reason = self.validate_snapshot(snapshot, now_ms, plane=plane)
        slot = self.slots.get(sym)

        if not valid:
            if slot is not None and slot.stage == AssetStage.PROBATION:
                slot.valid_persistence_bars = 0
            self.audit.emit(
                event_type="ANTI_GIGO_REJECT",
                symbol=sym,
                payload={"reason": reason, "plane": plane.value},
            )
            return False, reason

        if slot is None:
            slot = ArenaSlot(symbol=sym, stage=AssetStage.PROBATION)
            self.slots[sym] = slot

        slot.last_timestamp_ms = snapshot.timestamp_ms
        slot.last_timestamp_by_plane[plane] = snapshot.timestamp_ms
        if snapshot.sequence_id is not None:
            slot.last_sequence_id = snapshot.sequence_id
            slot.last_sequence_by_plane[plane] = snapshot.sequence_id

        # Cooldown bench assets cannot progress until cooldown expires
        if slot.stage == AssetStage.COOLDOWN_BENCH:
            return False, f"ON_COOLDOWN_BENCH({slot.cooldown_remaining_bars}b)"

        # Update cell & rolling EV_net telemetry (only accumulate warmup bars after admission!)
        if plane == RegimePlane.MICRO:
            slot.current_cell_micro = cell
            if slot.stage in (AssetStage.WARMING_UP, AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING):
                slot.warmup_bars_micro = (
                    max(slot.warmup_bars_micro, real_bars_micro)
                    if real_bars_micro is not None
                    else slot.warmup_bars_micro + 1
                )
        else:
            slot.current_cell_macro = cell
            if slot.stage in (AssetStage.WARMING_UP, AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING):
                slot.warmup_bars_macro = (
                    max(slot.warmup_bars_macro, real_bars_macro)
                    if real_bars_macro is not None
                    else slot.warmup_bars_macro + 1
                )

        slot.opportunity_score = self.compute_opportunity_score(snapshot, point, cell)
        slot.recent_ev_net.append(point.ev_net_pct)
        if len(slot.recent_ev_net) > max(self.cfg.ev_eval_window * 2, 10):
            slot.recent_ev_net = slot.recent_ev_net[-self.cfg.ev_eval_window:]

        if cell == RegimeCell.CELL_C_TOXIC_CHOP:
            slot.consecutive_chop_bars += 1
        else:
            slot.consecutive_chop_bars = 0

        # Stage progression
        if slot.stage in (AssetStage.DISCOVERY, AssetStage.PROBATION):
            slot.stage = AssetStage.PROBATION
            if cell != RegimeCell.CELL_C_TOXIC_CHOP and not point.toxic_override:
                slot.valid_persistence_bars += 1
            else:
                slot.valid_persistence_bars = 0

            if slot.valid_persistence_bars >= self.cfg.min_persistence_bars:
                self._try_admit_candidate(slot)

        elif slot.stage == AssetStage.WARMING_UP:
            if slot.warmup_bars_micro >= self.cfg.warmup_bars_micro:
                slot.stage = AssetStage.ACTIVE_ARENA

        elif slot.stage in (AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING):
            self._check_eviction_triggers(slot)

        return True, slot.stage.value

    def advance_bar(self) -> List[SwapEvent]:
        """
        Advances cooldown timers by 1 bar, refreshes Top 12 Execution Ring promotion/demotion,
        and returns SwapEvents generated since the last advance_bar() call.
        """
        # 1. Tick cooldown bench
        for slot in self.slots.values():
            if slot.stage == AssetStage.COOLDOWN_BENCH:
                slot.cooldown_remaining_bars = max(0, slot.cooldown_remaining_bars - 1)
                if slot.cooldown_remaining_bars == 0:
                    slot.stage = AssetStage.PROBATION
                    slot.valid_persistence_bars = 0
                    slot.consecutive_chop_bars = 0
                    slot.recent_ev_net.clear()
                    slot.last_sequence_id = None
                    slot.last_sequence_by_plane.clear()

        # 2. Refresh Inner Execution Ring (Top 12 warmed-up non-Cell-C survivors)
        warmed = [
            s
            for s in self.slots.values()
            if s.stage in (AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING)
            and s.warmup_bars_micro >= self.cfg.warmup_bars_micro
        ]
        # Keep open-position symbols pinned in Execution Ring, rank remaining by opportunity_score
        pinned = [s for s in warmed if s.has_open_position]
        unpinned = [
            s for s in warmed
            if not s.has_open_position and s.current_cell_micro != RegimeCell.CELL_C_TOXIC_CHOP
        ]
        unpinned.sort(key=lambda s: s.opportunity_score, reverse=True)

        remaining_slots = max(0, self.cfg.execution_ring_size - len(pinned))
        desired_ring: Set[str] = {s.symbol for s in pinned} | {
            s.symbol for s in unpinned[:remaining_slots]
        }

        for s in warmed:
            if s.symbol in desired_ring and s.stage != AssetStage.EXECUTION_RING:
                s.stage = AssetStage.EXECUTION_RING
                ev = SwapEvent("PROMOTE_RING", s.symbol, "TOP_12_SURVIVOR", s.opportunity_score)
                self.pending_swaps.append(ev)
                self.audit.emit("RING_PROMOTION", {"score": s.opportunity_score}, symbol=s.symbol)
            elif s.symbol not in desired_ring and s.stage == AssetStage.EXECUTION_RING and not s.has_open_position:
                s.stage = AssetStage.ACTIVE_ARENA
                ev = SwapEvent("DEMOTE_RING", s.symbol, "OUTRANKED_IN_RING", s.opportunity_score)
                self.pending_swaps.append(ev)
                self.audit.emit("RING_DEMOTION", {"score": s.opportunity_score}, symbol=s.symbol)

        swaps = list(self.pending_swaps)
        self.pending_swaps.clear()
        return swaps

    def _try_admit_candidate(self, challenger: ArenaSlot) -> bool:
        """Admit a persisted candidate into WARMING_UP if capacity exists or it beats weakest flat slot by +delta_swap."""
        active = [
            s
            for s in self.slots.values()
            if s.stage in (AssetStage.WARMING_UP, AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING)
        ]
        if len(active) < self.cfg.observation_pool_size:
            challenger.stage = AssetStage.WARMING_UP
            self.pending_swaps.append(
                SwapEvent("ADMIT_ARENA", challenger.symbol, "OPEN_SLOT_ADMIT", challenger.opportunity_score)
            )
            self.audit.emit(
                "UNIVERSE_ADMIT",
                {"score": challenger.opportunity_score, "persistence": challenger.valid_persistence_bars},
                symbol=challenger.symbol,
            )
            return True

        # Arena full: compare against weakest FLAT active slot with +delta_swap hysteresis margin
        flat_active = [s for s in active if not s.has_open_position]
        if not flat_active:
            return False

        weakest = min(flat_active, key=lambda s: s.opportunity_score)
        required_score = weakest.opportunity_score + self.cfg.swap_hysteresis_delta
        if challenger.opportunity_score >= required_score:
            self._evict_to_bench(
                weakest,
                f"OUTRANKED_BY:{challenger.symbol}({challenger.opportunity_score}>={required_score})",
            )
            challenger.stage = AssetStage.WARMING_UP
            self.pending_swaps.append(
                SwapEvent("ADMIT_ARENA", challenger.symbol, f"SWAP_IN_FOR:{weakest.symbol}", challenger.opportunity_score)
            )
            self.audit.emit(
                "UNIVERSE_SWAP",
                {
                    "evicted": weakest.symbol,
                    "admitted": challenger.symbol,
                    "weakest_score": weakest.opportunity_score,
                    "challenger_score": challenger.opportunity_score,
                    "delta_swap": self.cfg.swap_hysteresis_delta,
                },
                symbol=challenger.symbol,
            )
            return True

        return False

    def _check_eviction_triggers(self, slot: ArenaSlot) -> bool:
        """Flat-only eviction checks: Cell-C chop streak or rolling EV_net <= 0."""
        if slot.has_open_position:
            return False

        if slot.consecutive_chop_bars >= self.cfg.k_chop_evict_bars:
            self._evict_to_bench(slot, f"CELL_C_CHOP_STREAK({slot.consecutive_chop_bars}>={self.cfg.k_chop_evict_bars})")
            return True

        window = self.cfg.ev_eval_window
        if len(slot.recent_ev_net) >= window:
            tail = slot.recent_ev_net[-window:]
            avg_ev = sum(tail, ZERO) / Decimal(window)
            if avg_ev <= ZERO:
                self._evict_to_bench(slot, f"ROLLING_EV_NET_NON_POSITIVE({avg_ev:.4f})")
                return True

        return False

    def _evict_to_bench(self, slot: ArenaSlot, reason: str) -> None:
        slot.stage = AssetStage.COOLDOWN_BENCH
        slot.cooldown_remaining_bars = self.cfg.cooldown_bench_bars
        slot.valid_persistence_bars = 0
        slot.warmup_bars_micro = 0
        slot.warmup_bars_macro = 0
        slot.consecutive_chop_bars = 0
        slot.last_sequence_id = None
        slot.last_sequence_by_plane.clear()
        slot.last_eviction_reason = reason
        self.pending_swaps.append(SwapEvent("EVICT_ARENA", slot.symbol, reason, slot.opportunity_score))
        self.audit.emit(
            "UNIVERSE_EVICT",
            {
                "reason": reason,
                "cooldown_bars": self.cfg.cooldown_bench_bars,
                "score": slot.opportunity_score,
            },
            symbol=slot.symbol,
        )
