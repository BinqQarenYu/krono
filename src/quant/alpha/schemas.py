"""
src/quant/alpha/schemas.py — Strict Decimal & Tensor Schemas for Autonomous Agent ALPHA.

Enforces AGENTS.md Invariant 1 (Zero Float Financial Math):
- PyTorch neural inputs (AlphaStateTensor) use finite float32 normalized features.
- All monetary fills, slippage, fees, weights, ELO ratings, and parity metrics use Decimal.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from decimal import Decimal
from enum import Enum, IntEnum
import math
from typing import Any, Dict, List, Optional, Tuple

from src.quant.darwin.models import RegimeCell, RegimePlane


STATE_DIM = 18
ACTION_DIM = 5


class AlphaAction(IntEnum):
    """Discrete 5-action policy space for ALPHA."""
    HOLD = 0
    ENTER_LONG = 1
    ENTER_SHORT = 2
    SCALE_OUT = 3
    EXIT_FLAT = 4


class TradeProvenance(str, Enum):
    """Experience replay source classification with Sovereign Live Gold-Mine authority."""
    LIVE = "LIVE"                        # 10.0x Sovereign Ground Truth (12.5x on fee-killed/tail residuals)
    REALISTIC_PAPER = "REALISTIC_PAPER"  # 1.0x Auxiliary L2 Exploration Simulator
    GHOST_BLOCKED = "GHOST_BLOCKED"      # 0.5x Verified Counterfactuals Only
    LEGACY_PAPER = "LEGACY_PAPER"        # 0.0x Quarantined / Excluded


PROVENANCE_WEIGHTS: Dict[TradeProvenance, Decimal] = {
    TradeProvenance.LIVE: Decimal("10.0000"),
    TradeProvenance.REALISTIC_PAPER: Decimal("1.0000"),
    TradeProvenance.GHOST_BLOCKED: Decimal("0.5000"),
    TradeProvenance.LEGACY_PAPER: Decimal("0.0000"),
}


class GenerationStatus(str, Enum):
    """Lifecycle status of an ALPHA policy-value generation."""
    CHAMPION = "CHAMPION"
    CHALLENGER = "CHALLENGER"
    QUARANTINED = "QUARANTINED"
    ROLLED_BACK = "ROLLED_BACK"


class MessageSeverity(str, Enum):
    MILESTONE = "MILESTONE"
    ALERT = "ALERT"
    RECOMMENDATION = "RECOMMENDATION"
    REPLY = "REPLY"


class MessageCategory(str, Enum):
    LEVEL_UP = "LEVEL_UP"
    ELO_HIGH = "ELO_HIGH"
    PARITY_DRIFT = "PARITY_DRIFT"
    REGIME_ACTION = "REGIME_ACTION"
    ASK_ALPHA = "ASK_ALPHA"


@dataclass(frozen=True)
class OrderBookLevel:
    """Single Level-2 order book price/quantity level in strict Decimal."""
    price: Decimal
    quantity: Decimal

    def __post_init__(self) -> None:
        if self.price <= Decimal("0") or self.quantity <= Decimal("0"):
            raise ValueError("OrderBookLevel price and quantity must be strictly positive.")


@dataclass(frozen=True)
class AlphaStateTensor:
    """
    Normalized 18-dimensional state observation consumed by ALPHA Brain A (Policy+Value net).
    No hardcoded trading rules; pure numerical market + Darwin regime + position state.
    """
    symbol: str
    timestamp_ms: int
    plane: RegimePlane
    liquidity_tier: str                 # "TIER1_MAJOR", "TIER2_MID", "TIER3_ALT"
    # Order flow (3)
    obi: float                          # [-1, 1]
    cvd_z_tanh: float                   # [-1, 1]
    stoikov_skew_tanh: float            # [-1, 1]
    # Volatility & friction (4)
    atr_ratio_norm: float               # [0, 1]
    jump_ratio: float                   # [0, 1]
    spread_bps_norm: float              # [0, 1]
    depth_thinness: float               # [0, 1]
    # Darwin 2D regime grid (6)
    x_t: float                          # [-1, 1]
    y_t: float                          # [0, 1]
    cell: RegimeCell
    # Position & economics (5)
    pos_direction: float                # -1.0, 0.0, +1.0
    unrealized_pnl_atr: float           # [-3.0, 3.0]
    bars_held_norm: float               # [0, 1]
    r_drag_norm: float                  # [0, 1]
    btc_tide_1m_tanh: float             # [-1, 1]

    def to_vector(self) -> Tuple[float, ...]:
        cell_vec = (
            1.0 if self.cell == RegimeCell.CELL_A_TREND else 0.0,
            1.0 if self.cell == RegimeCell.CELL_B_RANGE else 0.0,
            1.0 if self.cell == RegimeCell.CELL_C_TOXIC_CHOP else 0.0,
            1.0 if self.cell == RegimeCell.CELL_D_VOL_IMPULSE else 0.0,
        )
        vec = (
            max(-1.0, min(1.0, float(self.obi))),
            max(-1.0, min(1.0, float(self.cvd_z_tanh))),
            max(-1.0, min(1.0, float(self.stoikov_skew_tanh))),
            max(0.0, min(1.0, float(self.atr_ratio_norm))),
            max(0.0, min(1.0, float(self.jump_ratio))),
            max(0.0, min(1.0, float(self.spread_bps_norm))),
            max(0.0, min(1.0, float(self.depth_thinness))),
            max(-1.0, min(1.0, float(self.x_t))),
            max(0.0, min(1.0, float(self.y_t))),
            cell_vec[0],
            cell_vec[1],
            cell_vec[2],
            cell_vec[3],
            max(-1.0, min(1.0, float(self.pos_direction))),
            max(-3.0, min(3.0, float(self.unrealized_pnl_atr))),
            max(0.0, min(1.0, float(self.bars_held_norm))),
            max(0.0, min(1.0, float(self.r_drag_norm))),
            max(-1.0, min(1.0, float(self.btc_tide_1m_tanh))),
        )
        if len(vec) != STATE_DIM or not all(math.isfinite(v) for v in vec):
            raise ValueError("AlphaStateTensor contains non-finite values or invalid dimension.")
        return vec


@dataclass
class FleetTradeRecord:
    """
    Canonical fleet trade or blocked Ghost Trade ingested into ALPHA's Experience Replay Buffer.
    Enforces causal timestamps, niche scoping, and provenance weighting.
    """
    record_id: str
    bot_id: str
    symbol: str
    basket: str                         # Correlated basket tag (e.g. "BTC_BETA", "L1_ALT", "MEME")
    provenance: TradeProvenance
    strategy_archetype: str             # "TREND", "MEAN_REVERSION", "IMPULSE"
    regime_cell: RegimeCell
    liquidity_tier: str                 # "TIER1_MAJOR", "TIER2_MID", "TIER3_ALT"
    entry_bar_idx: int
    exit_bar_idx: int
    entry_ts_ms: int
    exit_ts_ms: int
    side: str                           # "BUY" or "SELL"
    action_taken: AlphaAction
    entry_price: Decimal
    exit_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    notional_usd: Decimal
    expected_slippage_pct: Decimal
    realized_slippage_pct: Decimal
    fee_pct: Decimal
    net_return_pct: Decimal
    state_vector: Tuple[float, ...]
    base_weight: Decimal = Decimal("0")
    effective_weight: Decimal = Decimal("0")
    episode_cluster_id: Optional[str] = None
    has_real_telemetry: bool = True
    # Post-trade residual forensics (strictly outcome metadata; NEVER injected into entry state_vector)
    gross_return_pct: Optional[Decimal] = None
    exit_reason: str = ""
    hold_duration_seconds: int = 0

    @property
    def fee_killed_win(self) -> bool:
        """True when real gross trade move was profitable but exchange fees flipped net PnL <= 0."""
        return (
            self.gross_return_pct is not None
            and self.gross_return_pct > Decimal("0")
            and self.net_return_pct <= Decimal("0")
        )

    @property
    def realized_friction_pct(self) -> Decimal:
        """Total realized exchange execution tax (fees + slippage)."""
        return abs(self.fee_pct) + abs(self.realized_slippage_pct)

    def __post_init__(self) -> None:
        if self.exit_bar_idx < self.entry_bar_idx:
            raise ValueError(
                f"LOOKAHEAD_BIAS in FleetTradeRecord {self.record_id}: "
                f"exit_bar_idx ({self.exit_bar_idx}) < entry_bar_idx ({self.entry_bar_idx})."
            )
        if self.exit_ts_ms < self.entry_ts_ms:
            raise ValueError(f"LOOKAHEAD_TS in FleetTradeRecord {self.record_id}: exit_ts < entry_ts.")
        if self.entry_price <= Decimal("0") or self.exit_price <= Decimal("0"):
            raise ValueError("Trade entry_price and exit_price must be > 0.")
        if len(self.state_vector) != STATE_DIM or not all(math.isfinite(v) for v in self.state_vector):
            raise ValueError(f"state_vector must have {STATE_DIM} finite floats.")
        if self.base_weight == Decimal("0") and self.provenance != TradeProvenance.LEGACY_PAPER:
            self.base_weight = PROVENANCE_WEIGHTS[self.provenance]
        if self.provenance == TradeProvenance.LEGACY_PAPER:
            self.base_weight = Decimal("0.0000")
            self.effective_weight = Decimal("0.0000")
        elif self.effective_weight == Decimal("0"):
            self.effective_weight = self.base_weight

    @property
    def niche_key(self) -> Tuple[str, str, str]:
        return (self.strategy_archetype.upper(), self.regime_cell.value, self.liquidity_tier.upper())


@dataclass
class MarketEpisodeCluster:
    """Groups simultaneous correlated fleet losses into one normalized market lesson."""
    cluster_id: str
    time_bucket_ms: int
    basket: str
    direction_sign: str                 # "LOSS" or "WIN"
    member_record_ids: List[str] = field(default_factory=list)
    symbols: List[str] = field(default_factory=list)
    mean_net_return_pct: Decimal = Decimal("0")
    summary_tag: str = ""

    @property
    def cluster_size(self) -> int:
        return max(1, len(self.member_record_ids))


@dataclass(frozen=True)
class PaperFillResult:
    """Outcome of a pessimistic paper execution simulation."""
    filled: bool
    order_type: str                     # "MARKET" or "LIMIT"
    side: str
    requested_qty: Decimal
    filled_qty: Decimal
    walk_vwap_price: Decimal
    fill_price: Decimal
    latency_ms: int
    latency_drift_pct: Decimal
    vol_slippage_pct: Decimal
    total_slippage_pct: Decimal
    fee_pct: Decimal
    reason: str


@dataclass(frozen=True)
class ParitySnapshot:
    """Continuous Paper-vs-Live execution parity audit record."""
    cohort_key: str
    matched_live_count: int
    matched_paper_count: int
    mean_live_return_pct: Decimal
    mean_paper_return_pct: Decimal
    optimism_bias_pct: Decimal          # paper - live (positive = dangerous optimism)
    slippage_gap_pct: Decimal           # live_slip - paper_slip
    parity_pct: Decimal                 # [0.00, 100.00]
    drift_flagged: bool
    reason: str


@dataclass(frozen=True)
class AlphaGenerationManifest:
    """Immutable metadata manifest for an ALPHA Policy+Value generation."""
    generation_id: str                  # e.g. "ALPHA_Gen_1"
    parent_id: Optional[str]
    created_at_utc: str
    checkpoint_path: str
    status: GenerationStatus
    elo_rating: Decimal
    matches_played: int
    oos_expectancy_pct: Decimal
    oos_sortino: Decimal
    oos_max_drawdown: Decimal
    oos_trade_count: int
    stress_1_5x_expectancy_pct: Decimal
    judge_score: Decimal
    policy_entropy: Decimal
    value_calibration_rmse: Decimal
    live_paper_parity_pct: Decimal
    auditor_certified: bool

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        for k, v in list(d.items()):
            if isinstance(v, Decimal):
                d[k] = str(v)
        return d


@dataclass(frozen=True)
class AlphaMessage:
    """Proactive milestone alert, recommendation, or 'Ask ALPHA' reply."""
    message_id: str
    timestamp_utc: str
    severity: MessageSeverity
    category: MessageCategory
    provider_used: str                  # "GEMINI", "OLLAMA", "LOCAL_FALLBACK"
    model_used: str
    title: str
    body: str
    metrics_snapshot: Dict[str, str] = field(default_factory=dict)
    recommended_action: Optional[str] = None
    acknowledged: bool = False

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["severity"] = self.severity.value
        d["category"] = self.category.value
        return d
