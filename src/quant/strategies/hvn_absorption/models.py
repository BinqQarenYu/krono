"""
src/quant/strategies/hvn_absorption/models.py — Standardized Domain Models.

Strict Decimal types for prices, quantities, SL/TP, and R:R ratios.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional


class StrategyState(str, Enum):
    """Live strategy health badge states for the WebUI dashboard."""

    SCANNING = "SCANNING"
    AT_HVN_ZONE = "AT_HVN_ZONE"
    ABSORPTION_DETECTED = "ABSORPTION_DETECTED"
    IN_POSITION = "IN_POSITION"
    PAUSED_REGIME_FILTER = "PAUSED - REGIME FILTER"
    DISABLED = "DISABLED"


@dataclass(frozen=True)
class HvnZone:
    """Detected High Volume Node liquidity shelf."""

    price_low: Decimal
    price_high: Decimal
    center_price: Decimal
    volume: Decimal
    z_score: float
    side: str  # "RESISTANCE" (above price) | "SUPPORT" (below price)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "price_low": str(self.price_low),
            "price_high": str(self.price_high),
            "center_price": str(self.center_price),
            "volume": str(self.volume),
            "z_score": round(self.z_score, 3),
            "side": self.side,
        }


@dataclass(frozen=True)
class DomWallStatus:
    """Passive DOM wall & anti-spoofing persistence evaluation."""

    side: str                  # "ASK" | "BID"
    price: Decimal
    size: Decimal
    median_depth: Decimal
    wall_multiplier: float
    lifetime_ms: int
    cancel_to_fill_ratio: float
    dom_score: float
    is_valid: bool
    is_spoofed: bool
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "side": self.side,
            "price": str(self.price),
            "size": str(self.size),
            "median_depth": str(self.median_depth),
            "wall_multiplier": round(self.wall_multiplier, 2),
            "lifetime_ms": self.lifetime_ms,
            "cancel_to_fill_ratio": round(self.cancel_to_fill_ratio, 3),
            "dom_score": round(self.dom_score, 3),
            "is_valid": self.is_valid,
            "is_spoofed": self.is_spoofed,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AbsorptionEvent:
    """Gate 3 executed footprint absorption trigger evaluation."""

    side: str                       # "SHORT" | "LONG" | "NONE"
    cumulative_delta: Decimal
    total_volume: Decimal
    price_displacement: Decimal
    absorption_efficiency: float
    wick_concentration: float
    is_triggered: bool
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "side": self.side,
            "cumulative_delta": str(self.cumulative_delta),
            "total_volume": str(self.total_volume),
            "price_displacement": str(self.price_displacement),
            "absorption_efficiency": round(self.absorption_efficiency, 3),
            "wick_concentration": round(self.wick_concentration, 3),
            "is_triggered": self.is_triggered,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class MicrostructureFeatures:
    """Feature vector passed to optional ONNX scorer hook."""

    hvn_distance_atr: float
    dom_persistence_score: float
    delta_imbalance: float
    queue_depletion_rate: float
    absorption_efficiency: float

    def to_vector(self) -> List[float]:
        return [
            self.hvn_distance_atr,
            self.dom_persistence_score,
            self.delta_imbalance,
            self.queue_depletion_rate,
            self.absorption_efficiency,
        ]


@dataclass(frozen=True)
class GateReadiness:
    """Normalized 0-100 readiness meters for the 3-gate WebUI visualizer."""

    hvn_proximity_pct: float
    dom_wall_score_pct: float
    footprint_absorption_pct: float

    def to_dict(self) -> Dict[str, float]:
        return {
            "hvn_proximity_pct": round(max(0.0, min(100.0, self.hvn_proximity_pct)), 1),
            "dom_wall_score_pct": round(max(0.0, min(100.0, self.dom_wall_score_pct)), 1),
            "footprint_absorption_pct": round(max(0.0, min(100.0, self.footprint_absorption_pct)), 1),
        }


@dataclass(frozen=True)
class TradeSignal:
    """Standardized strategy intent emitted by HvnAbsorptionEngine."""

    symbol: str
    direction: str             # "LONG" | "SHORT"
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    reward_risk_ratio: Decimal
    confidence: Decimal
    hvn_zone: HvnZone
    dom_wall: DomWallStatus
    absorption: AbsorptionEvent
    timestamp_ms: int
    rationale: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "entry_price": str(self.entry_price),
            "stop_loss": str(self.stop_loss),
            "take_profit": str(self.take_profit),
            "reward_risk_ratio": str(self.reward_risk_ratio),
            "confidence": str(self.confidence),
            "timestamp_ms": self.timestamp_ms,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class AuditLogEntry:
    """Human-readable decision feed entry explaining signal triggers or rejections."""

    timestamp_ms: int
    symbol: str
    outcome: str               # "TRIGGERED" | "SKIPPED" | "PAUSED" | "INFO"
    message: str
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_ms": self.timestamp_ms,
            "symbol": self.symbol,
            "outcome": self.outcome,
            "message": self.message,
            "details": self.details,
        }
