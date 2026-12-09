"""
src/quant/darwin/models.py — Strict Decimal Domain Models for the Darwin Core.

Enforces AGENTS.md Invariant 1 (Zero Float Financial Math):
all monetary metrics, fees, slippage, EV_net, R_drag, Kelly weights,
and normalized thresholds are represented as decimal.Decimal.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional


class RegimeCell(str, Enum):
    """Four-cell 2D Regime Decision Grid."""
    CELL_A_TREND = "CELL_A_TREND"              # |x_t| high, y_t low -> Trend continuation
    CELL_B_RANGE = "CELL_B_RANGE"              # |x_t| low, y_t low  -> Range / mean-reversion
    CELL_C_TOXIC_CHOP = "CELL_C_TOXIC_CHOP"    # |x_t| low, y_t high -> Hard No-Trade shield
    CELL_D_VOL_IMPULSE = "CELL_D_VOL_IMPULSE"  # |x_t| high, y_t high -> Conditional impulse


class RegimePlane(str, Enum):
    """Dual-plane synchronized horizon."""
    MICRO = "MICRO"  # 1m/5m (Stalking Tiger, Apex Scalper, HVN-DOM-Absorption)
    MACRO = "MACRO"  # 15m/1h (Macro Storm Orchestrator)


class AssetStage(str, Enum):
    """Three-stage Anti-GIGO lifecycle plus probation/warmup locks."""
    DISCOVERY = "DISCOVERY"
    PROBATION = "PROBATION"
    WARMING_UP = "WARMING_UP"
    ACTIVE_ARENA = "ACTIVE_ARENA"
    EXECUTION_RING = "EXECUTION_RING"
    COOLDOWN_BENCH = "COOLDOWN_BENCH"


class BotSpecies(str, Enum):
    """Non-NEON Kronos specialist bots eligible for Darwin Habitat routing."""
    MACRO_STORM = "MACRO_STORM"
    APEX_SCALPER = "APEX_SCALPER"
    STALKING_TIGER = "STALKING_TIGER"
    HVN_ABSORPTION = "HVN_ABSORPTION"


class RateLimitZone(str, Enum):
    """Binance 1-minute weight circuit breaker state."""
    GREEN = "GREEN"
    YELLOW = "YELLOW"  # >= 50% cap: throttle non-order discovery/history
    RED = "RED"        # >= 75% cap: freeze all non-order REST calls


@dataclass(frozen=True)
class MarketMicroSnapshot:
    """Normalized market snapshot for computing 2D (x_t, y_t) physics."""
    symbol: str
    timestamp_ms: int
    last_price: Decimal
    best_bid: Decimal
    best_ask: Decimal
    bid_depth_usd: Decimal
    ask_depth_usd: Decimal
    turnover_24h_usd: Decimal
    price_change_24h_pct: Decimal
    short_drift_pct: Decimal              # Signed short-horizon drift fraction (e.g. 0.008 = +0.8%)
    cvd_zscore: Decimal                   # Signed CVD z-score
    stoikov_skew_bps: Decimal             # Stoikov micro-price skew in bps (Lesson #19)
    atr_pct: Decimal                      # ATR / price as decimal fraction
    baseline_atr_pct: Decimal             # Baseline ATR / price as decimal fraction
    expected_gross_edge_pct: Decimal      # Expected directional gross gain fraction
    recent_closes: List[Decimal] = field(default_factory=list)
    sequence_id: Optional[int] = None
    is_synthetic: bool = False
    is_maker_entry: bool = False
    notional_usd: Decimal = Decimal("50.00")


@dataclass(frozen=True)
class RegimePoint:
    """2D Regime state coordinates & friction economics for an asset."""
    symbol: str
    plane: RegimePlane
    timestamp_ms: int
    x_t: Decimal                # Directional flow & pressure in [-1.0, +1.0]
    y_t: Decimal                # Friction, spread, jump & vol toxicity in [0.0, 1.0]
    spread_bps: Decimal
    jump_ratio: Decimal         # (RV - BPV) / RV in [0.0, 1.0]
    slippage_pct: Decimal       # Dynamic C_slip(y_t)
    total_cost_pct: Decimal     # Round-trip fees + spread + C_slip(y_t)
    ev_net_pct: Decimal         # Net-of-friction expected return
    r_drag: Decimal             # Friction drag ratio = total_cost / gross_edge (Lesson #47)
    toxic_override: bool        # True when R_drag > 0.30, jump spike, or EV_net <= epsilon_min
    toxic_reason: str = ""


@dataclass(frozen=True)
class HysteresisTransition:
    """Result of one state-machine step on a (symbol, plane) pair."""
    symbol: str
    plane: RegimePlane
    timestamp_ms: int
    prev_cell: RegimeCell
    curr_cell: RegimeCell
    x_t: Decimal
    y_t: Decimal
    cell_changed: bool
    is_corner_jump: bool
    cooldown_remaining_bars: int
    zero_flow_inversion: bool
    entries_allowed: bool
    reason: str


@dataclass
class ArenaSlot:
    """Mutable lifecycle record for a symbol in the Two-Tier Darwin Arena."""
    symbol: str
    stage: AssetStage = AssetStage.DISCOVERY
    opportunity_score: Decimal = Decimal("0")
    valid_persistence_bars: int = 0
    warmup_bars_micro: int = 0
    warmup_bars_macro: int = 0
    consecutive_chop_bars: int = 0
    recent_ev_net: List[Decimal] = field(default_factory=list)
    cooldown_remaining_bars: int = 0
    last_sequence_id: Optional[int] = None
    last_timestamp_ms: int = 0
    last_sequence_by_plane: Dict[RegimePlane, int] = field(default_factory=dict)
    last_timestamp_by_plane: Dict[RegimePlane, int] = field(default_factory=dict)
    current_cell_micro: RegimeCell = RegimeCell.CELL_C_TOXIC_CHOP
    current_cell_macro: RegimeCell = RegimeCell.CELL_C_TOXIC_CHOP
    has_open_position: bool = False
    last_eviction_reason: str = ""

    @property
    def is_warmed_micro(self) -> bool:
        return self.stage in (AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING)

    def to_summary(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "stage": self.stage.value,
            "opportunity_score": str(self.opportunity_score),
            "valid_persistence_bars": self.valid_persistence_bars,
            "warmup_bars_micro": self.warmup_bars_micro,
            "warmup_bars_macro": self.warmup_bars_macro,
            "consecutive_chop_bars": self.consecutive_chop_bars,
            "cooldown_remaining_bars": self.cooldown_remaining_bars,
            "current_cell_micro": self.current_cell_micro.value,
            "current_cell_macro": self.current_cell_macro.value,
            "has_open_position": self.has_open_position,
        }


@dataclass(frozen=True)
class NicheGenome:
    """Evolvable MAP-Elites genome for a specific (bot_species, niche_cell)."""
    genome_id: str
    bot_species: BotSpecies
    niche_cell: RegimeCell
    tau_x: Decimal = Decimal("0.35")
    tau_y: Decimal = Decimal("0.55")
    delta_x_in: Decimal = Decimal("0.08")
    delta_x_out: Decimal = Decimal("0.06")
    delta_y_in: Decimal = Decimal("0.07")
    delta_y_out: Decimal = Decimal("0.05")
    cooldown_bars: int = 3
    atr_stop_mult: Decimal = Decimal("1.50")
    atr_tp_mult: Decimal = Decimal("2.40")
    kelly_fraction: Decimal = Decimal("0.15")

    def __post_init__(self) -> None:
        if self.niche_cell == RegimeCell.CELL_C_TOXIC_CHOP:
            raise ValueError("Cell C is a capital-preservation shield and cannot hold a trading genome.")
        if self.delta_x_in <= Decimal("0") or self.delta_x_out <= Decimal("0"):
            raise ValueError("Hysteresis margins delta_x_in/delta_x_out must be strictly positive.")
        if self.delta_y_in <= Decimal("0") or self.delta_y_out <= Decimal("0"):
            raise ValueError("Hysteresis margins delta_y_in/delta_y_out must be strictly positive.")
        if (self.tau_x - self.delta_x_out) <= Decimal("0") or (self.tau_x + self.delta_x_in) >= Decimal("1"):
            raise ValueError("tau_x +/- delta_x must stay strictly inside (0, 1).")
        if (self.tau_y - self.delta_y_out) <= Decimal("0") or (self.tau_y + self.delta_y_in) >= Decimal("1"):
            raise ValueError("tau_y +/- delta_y must stay strictly inside (0, 1).")
        if self.cooldown_bars < 1:
            raise ValueError("cooldown_bars must be >= 1.")
        if self.atr_stop_mult <= Decimal("0") or self.atr_tp_mult <= Decimal("0"):
            raise ValueError("ATR stop/TP multipliers must be > 0.")
        # Lesson #10: enforce R:R >= 1.50
        if (self.atr_tp_mult / self.atr_stop_mult) < Decimal("1.50"):
            raise ValueError("Genome violates Lesson #10: atr_tp_mult / atr_stop_mult must be >= 1.50.")
        if self.kelly_fraction <= Decimal("0") or self.kelly_fraction > Decimal("0.25"):
            raise ValueError("kelly_fraction must be in (0, 0.25].")

    def to_dict(self) -> Dict[str, Any]:
        raw = asdict(self)
        raw["bot_species"] = self.bot_species.value
        raw["niche_cell"] = self.niche_cell.value
        for k, v in list(raw.items()):
            if isinstance(v, Decimal):
                raw[k] = str(v)
        return raw


@dataclass(frozen=True)
class HabitatDecision:
    """Routing decision emitted by the Darwin Habitat Router for a non-NEON bot."""
    symbol: str
    bot_species: BotSpecies
    plane: RegimePlane
    cell: RegimeCell
    approved: bool
    reason: str
    x_t: Decimal
    y_t: Decimal
    ev_net_pct: Decimal
    r_drag: Decimal
    kelly_weight: Decimal
    zero_flow_exit_triggered: bool = False
