"""
src/quant/kronos_ai_bot/models.py — Strict Decimal Domain Models & Signed Signal Packet.

All financial prices, rates, probabilities, and EV metrics are stored as decimal.Decimal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple


ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
Q4 = Decimal("0.0001")
Q6 = Decimal("0.000001")

# Default 9 liquid non-excluded USD-M Perpetuals (DOGEUSDT excluded per Lesson #40)
DEFAULT_BOT_WATCHLIST: Tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "ADAUSDT",
    "AVAXUSDT",
    "LINKUSDT",
    "SUIUSDT",
)

MODEL_CATALOG: Dict[str, Dict[str, Any]] = {
    "kronos-mini": {
        "name": "Kronos-mini",
        "model_id": "NeoQuasar/Kronos-mini",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-2k",
        "context_length": 2048,
        "params": "4.1M",
    },
    "kronos-small": {
        "name": "Kronos-small",
        "model_id": "NeoQuasar/Kronos-small",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-base",
        "context_length": 512,
        "params": "24.7M",
    },
    "kronos-base": {
        "name": "Kronos-base",
        "model_id": "NeoQuasar/Kronos-base",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-base",
        "context_length": 512,
        "params": "102.3M",
    },
}


def d(val: Any) -> Decimal:
    """Safe float/int/str -> Decimal conversion without IEEE-754 binary noise."""
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def q_dec(val: Decimal, quant: Decimal = Q6) -> Decimal:
    return val.quantize(quant, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class KronosBotConfig:
    """Locked configuration for the Independent Pure Kronos-AI Bot."""

    watchlist: Tuple[str, ...] = DEFAULT_BOT_WATCHLIST
    timeframe: str = "1h"
    horizon_bars: int = 12

    # Model execution mode: "two_stage" (mini screen -> small confirm), "mini", or "small"
    model_mode: str = "two_stage"
    mini_context_bars: int = 256      # Up to 2048 for mini; 256 fits <45s on 8-core CPU
    small_context_bars: int = 256     # Up to 512 for Kronos-small / base
    stage_a_samples: int = 16
    stage_b_samples: int = 16
    stage_b_top_k: int = 1
    temperature: float = 0.85
    top_p: float = 0.90

    # Pure Kronos signal & cone thresholds (Decimal — empirically calibrated for 12h crypto futures)
    min_consensus: Decimal = Decimal("0.65")
    min_net_ev_pct: Decimal = Decimal("0.0040")        # +0.40% net expected return after all costs
    min_rr_ratio: Decimal = Decimal("1.50")            # >= 1.50:1 Reward/Risk
    sl_quantile: float = 0.18                          # Wider adverse path quantile to clear 12h wicks
    tp_quantile: float = 0.60                          # Core favorable path excursion
    min_sl_pct: Decimal = Decimal("0.0110")            # 1.10% 12h crypto noise floor (calibrated from Phase 2)
    max_sl_pct: Decimal = Decimal("0.0220")            # 2.20% hard max SL (risk sized strictly to 1.5% equity)
    max_dispersion_ratio: Decimal = Decimal("4.50")    # (p90-p10)/spot divided by |median_drift|
    min_forecast_range_pct: Decimal = Decimal("0.0100")  # Reject dead chop cones (<1.00% 12h range)

    # Pure-Kronos BTC cross-check (optional; model-to-model, no external indicators)
    enable_btc_crosscheck: bool = False
    btc_oppose_veto_consensus: Decimal = Decimal("0.65")

    # Execution & exogenous cost assumptions (Binance USD-M VIP0)
    maker_fee_rate: Decimal = Decimal("0.0002")        # 0.02% Maker entry & Limit TP
    taker_fee_rate: Decimal = Decimal("0.0005")        # 0.05% Taker Stop-Loss
    est_slippage_rate: Decimal = Decimal("0.0002")     # 0.02% conservative slippage per side
    max_funding_rate_8h: Decimal = Decimal("0.00075")  # 0.075% 8h funding ceiling

    # Tradability hygiene only (no Darwin regime/opportunity scoring)
    max_spread_bps: Decimal = Decimal("5.0")
    min_24h_turnover_usd: Decimal = Decimal("10000000")  # $10M 24h liquidity floor
    max_24h_abs_change_pct: Decimal = Decimal("35.0")

    # Risk & Lifecycle
    signal_ttl_sec: int = 180
    max_concurrent_slots: int = 1
    risk_per_trade_ratio: Decimal = Decimal("0.015")
    max_leverage: int = 5
    daily_drawdown_limit: Decimal = Decimal("0.03")
    breakeven_trigger_r: Decimal = Decimal("1.35")     # Delay BE trail to +1.35R (avoids premature wick-outs)
    flip_exit_consensus: Decimal = Decimal("0.65")
    maker_entry_timeout_sec: int = 90
    news_blackout_minutes: int = 30


@dataclass(frozen=True)
class HygieneStatus:
    """Pure tradability hygiene check (non-alpha data plumbing)."""
    symbol: str
    passed: bool
    reason: str
    spread_bps: Decimal = ZERO
    turnover_24h_usd: Decimal = ZERO
    price_change_24h_pct: Decimal = ZERO
    funding_rate_8h: Decimal = ZERO
    best_bid: Decimal = ZERO
    best_ask: Decimal = ZERO


@dataclass(frozen=True)
class ConePoint:
    """Single horizon bar of the real multi-path Kronos quantile cone."""
    step: int
    timestamp_iso: str
    p10: Decimal
    p25: Decimal
    p50: Decimal
    p75: Decimal
    p90: Decimal
    median_volume: Decimal = ZERO

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "timestamp": self.timestamp_iso,
            "p10": str(self.p10),
            "p25": str(self.p25),
            "p50": str(self.p50),
            "p75": str(self.p75),
            "p90": str(self.p90),
            "median_volume": str(self.median_volume),
        }


@dataclass(frozen=True)
class GateCheck:
    """Transparent pass/fail record for one of the 6 entry gates."""
    name: str
    passed: bool
    detail: str
    source: str = "KRONOS"  # "KRONOS" | "EXOGENOUS"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "source": self.source,
        }


@dataclass(frozen=True)
class FirstPassageStats:
    """Path-wise barrier hit probabilities & fee-adjusted EV across all N sampled paths."""
    sample_count: int
    p_tp: Decimal
    p_sl: Decimal
    p_timeout: Decimal
    avg_timeout_return_pct: Decimal
    expected_gross_return_pct: Decimal
    roundtrip_cost_pct: Decimal
    ev_net_pct: Decimal
    path_return_std_pct: Decimal
    median_bars_to_tp: Optional[int] = None
    median_bars_to_sl: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "p_tp": str(self.p_tp),
            "p_sl": str(self.p_sl),
            "p_timeout": str(self.p_timeout),
            "avg_timeout_return_pct": str(self.avg_timeout_return_pct),
            "expected_gross_return_pct": str(self.expected_gross_return_pct),
            "roundtrip_cost_pct": str(self.roundtrip_cost_pct),
            "ev_net_pct": str(self.ev_net_pct),
            "path_return_std_pct": str(self.path_return_std_pct),
            "median_bars_to_tp": self.median_bars_to_tp,
            "median_bars_to_sl": self.median_bars_to_sl,
        }


@dataclass(frozen=True)
class KronosAssetEvaluation:
    """Full Pure-Kronos multi-path evaluation for a single asset."""
    symbol: str
    generated_at_ms: int
    ttl_sec: int
    provenance: str  # "NEURAL" | "UNLOADED" | "ERROR" | "HYGIENE_REJECTED"
    model_ids: Tuple[str, ...]
    spot_price: Decimal
    direction: str   # "LONG" | "SHORT" | "FLAT"
    p_up: Decimal
    p_down: Decimal
    p_dir: Decimal
    median_terminal_price: Decimal
    median_drift_pct: Decimal
    dispersion_ratio: Decimal
    forecast_range_pct: Decimal
    cone: Tuple[ConePoint, ...]
    sample_close_paths: Tuple[Tuple[Decimal, ...], ...]
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    risk_pct: Decimal
    reward_pct: Decimal
    rr_ratio: Decimal
    first_passage: Optional[FirstPassageStats]
    gates: Tuple[GateCheck, ...]
    qualified: bool
    veto_reason: str
    rank_score: Decimal
    funding_rate_8h: Decimal = ZERO
    stage_a_direction: str = "FLAT"
    stage_b_direction: str = "FLAT"
    latency_ms: int = 0
    error_message: str = ""

    def is_stale(self, now_ms: Optional[int] = None) -> bool:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        return (now - self.generated_at_ms) > (self.ttl_sec * 1000)

    def to_summary_dict(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        age_sec = max(0, (now - self.generated_at_ms) // 1000)
        return {
            "symbol": self.symbol,
            "provenance": self.provenance,
            "model_ids": list(self.model_ids),
            "spot_price": str(self.spot_price),
            "direction": self.direction,
            "p_up": str(self.p_up),
            "p_down": str(self.p_down),
            "p_dir": str(self.p_dir),
            "p_tp": str(self.first_passage.p_tp) if self.first_passage else "0",
            "p_sl": str(self.first_passage.p_sl) if self.first_passage else "0",
            "ev_net_pct": str(self.first_passage.ev_net_pct) if self.first_passage else "0",
            "rr_ratio": str(self.rr_ratio),
            "median_drift_pct": str(self.median_drift_pct),
            "dispersion_ratio": str(self.dispersion_ratio),
            "qualified": self.qualified,
            "veto_reason": self.veto_reason,
            "rank_score": str(self.rank_score),
            "age_sec": age_sec,
            "stale": self.is_stale(now),
            "latency_ms": self.latency_ms,
        }

    def to_detail_dict(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
        base = self.to_summary_dict(now_ms=now_ms)
        base.update({
            "generated_at_ms": self.generated_at_ms,
            "ttl_sec": self.ttl_sec,
            "median_terminal_price": str(self.median_terminal_price),
            "forecast_range_pct": str(self.forecast_range_pct),
            "entry_price": str(self.entry_price),
            "stop_loss": str(self.stop_loss),
            "take_profit": str(self.take_profit),
            "risk_pct": str(self.risk_pct),
            "reward_pct": str(self.reward_pct),
            "funding_rate_8h": str(self.funding_rate_8h),
            "stage_a_direction": self.stage_a_direction,
            "stage_b_direction": self.stage_b_direction,
            "error_message": self.error_message,
            "first_passage": self.first_passage.to_dict() if self.first_passage else None,
            "gates": [g.to_dict() for g in self.gates],
            "cone": [c.to_dict() for c in self.cone],
            "sample_close_paths": [[str(p) for p in path] for path in self.sample_close_paths],
        })
        return base


@dataclass(frozen=True)
class KronosSignalPacket:
    """Signed, immutable trade intent for PC Brain -> AWS Exclusive Executor."""
    packet_id: str
    symbol: str
    side: str                   # "BUY" (Long) | "SELL" (Short)
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    horizon_hours: int
    p_dir: Decimal
    p_tp: Decimal
    ev_net_pct: Decimal
    rr_ratio: Decimal
    model_ids: Tuple[str, ...]
    provenance: str
    generated_at_ms: int
    ttl_sec: int
    signature: str = ""

    def canonical_payload(self) -> str:
        obj = {
            "packet_id": self.packet_id,
            "symbol": self.symbol,
            "side": self.side,
            "entry_price": str(self.entry_price),
            "stop_loss": str(self.stop_loss),
            "take_profit": str(self.take_profit),
            "horizon_hours": self.horizon_hours,
            "p_dir": str(self.p_dir),
            "p_tp": str(self.p_tp),
            "ev_net_pct": str(self.ev_net_pct),
            "rr_ratio": str(self.rr_ratio),
            "model_ids": list(self.model_ids),
            "provenance": self.provenance,
            "generated_at_ms": self.generated_at_ms,
            "ttl_sec": self.ttl_sec,
        }
        return json.dumps(obj, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_evaluation(
        cls,
        ev: KronosAssetEvaluation,
        horizon_hours: int,
        secret: Optional[str] = None,
    ) -> "KronosSignalPacket":
        if not ev.qualified or ev.provenance != "NEURAL" or ev.direction not in ("LONG", "SHORT"):
            raise ValueError(f"Cannot build KronosSignalPacket from unqualified/non-neural eval: {ev.veto_reason}")
        if ev.first_passage is None:
            raise ValueError("Missing first_passage stats on qualified evaluation.")
        side = "BUY" if ev.direction == "LONG" else "SELL"
        unsigned = cls(
            packet_id=f"KRN-{uuid.uuid4().hex[:12].upper()}",
            symbol=ev.symbol,
            side=side,
            entry_price=ev.entry_price,
            stop_loss=ev.stop_loss,
            take_profit=ev.take_profit,
            horizon_hours=horizon_hours,
            p_dir=ev.p_dir,
            p_tp=ev.first_passage.p_tp,
            ev_net_pct=ev.first_passage.ev_net_pct,
            rr_ratio=ev.rr_ratio,
            model_ids=ev.model_ids,
            provenance=ev.provenance,
            generated_at_ms=ev.generated_at_ms,
            ttl_sec=ev.ttl_sec,
            signature="",
        )
        key = (secret if secret is not None else os.getenv("KRONOS_SIGNAL_SECRET", "kronos-local-dev-secret")).encode("utf-8")
        sig = hmac.new(key, unsigned.canonical_payload().encode("utf-8"), hashlib.sha256).hexdigest()
        return cls(**{**unsigned.__dict__, "signature": sig})

    def verify(self, secret: Optional[str] = None, now_ms: Optional[int] = None) -> Tuple[bool, str]:
        if self.provenance != "NEURAL":
            return False, "NON_NEURAL_PROVENANCE"
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if (now - self.generated_at_ms) > (self.ttl_sec * 1000):
            return False, "PACKET_EXPIRED"
        if self.generated_at_ms > now + 5000:
            return False, "FUTURE_TIMESTAMP"
        key = (secret if secret is not None else os.getenv("KRONOS_SIGNAL_SECRET", "kronos-local-dev-secret")).encode("utf-8")
        expected = hmac.new(key, self.canonical_payload().encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, self.signature):
            return False, "INVALID_SIGNATURE"
        return True, "OK"

    def to_dict(self) -> Dict[str, Any]:
        data = json.loads(self.canonical_payload())
        data["signature"] = self.signature
        return data
