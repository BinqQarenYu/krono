"""
src/quant/darwin/config.py — Type-Strict Decimal Configuration Loader for Darwin Core.

Loads config/darwin_spec.json with strict Decimal casting and mathematical
invariant checks (no silent float drift, NEON hard-excluded).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import json
import os
from typing import Dict, FrozenSet, List, Optional, Tuple


DEFAULT_EXCLUDED_SYMBOLS: FrozenSet[str] = frozenset({
    "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "EURUSDT", "BUSDUSDT",
    "DAIUSDT", "USDPUSDT", "AEURUSDT", "USTCUSDT", "NVDAUSDT", "TQQQUSDT",
})


@dataclass(frozen=True)
class ArenaConfig:
    """Two-Tier Natural Selection Arena parameters (Lessons #18, #28, #55)."""
    observation_pool_size: int = 50
    execution_ring_size: int = 12
    min_24h_turnover_usd: Decimal = Decimal("15000000")
    max_spread_bps: Decimal = Decimal("25.0")
    max_24h_abs_change_pct: Decimal = Decimal("35.0")
    max_tick_age_ms: int = 5000
    min_persistence_bars: int = 3
    warmup_bars_micro: int = 55
    warmup_bars_macro: int = 120
    k_chop_evict_bars: int = 6
    ev_eval_window: int = 5
    cooldown_bench_bars: int = 20
    swap_hysteresis_delta: Decimal = Decimal("0.12")
    quote_asset: str = "USDT"
    excluded_symbols: FrozenSet[str] = DEFAULT_EXCLUDED_SYMBOLS
    enforce_verified_crypto_allowlist: bool = False
    verified_crypto_allowlist: FrozenSet[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if self.execution_ring_size <= 0 or self.execution_ring_size > self.observation_pool_size:
            raise ValueError("execution_ring_size must be in (0, observation_pool_size].")
        if self.min_persistence_bars < 2:
            raise ValueError("Anti-GIGO requires min_persistence_bars >= 2.")
        if self.cooldown_bench_bars < 1:
            raise ValueError("cooldown_bench_bars must be >= 1.")
        if self.swap_hysteresis_delta < Decimal("0"):
            raise ValueError("swap_hysteresis_delta must be >= 0.")


@dataclass(frozen=True)
class RegimeConfig:
    """2D Regime Grid & Friction Law parameters (Lessons #10, #19, #47)."""
    tau_x: Decimal = Decimal("0.35")
    tau_y: Decimal = Decimal("0.55")
    delta_x_in: Decimal = Decimal("0.08")
    delta_x_out: Decimal = Decimal("0.06")
    delta_y_in: Decimal = Decimal("0.07")
    delta_y_out: Decimal = Decimal("0.05")
    cooldown_bars_corner_jump: int = 3
    max_r_drag: Decimal = Decimal("0.30")
    min_ev_net_pct: Decimal = Decimal("0.0050")
    jump_ratio_toxic_threshold: Decimal = Decimal("0.55")
    kelly_friction_alpha: Decimal = Decimal("0.65")
    max_position_kelly: Decimal = Decimal("0.25")
    small_account_equity_ceiling_usd: Decimal = Decimal("2500.00")
    small_account_notional_cap_usd: Decimal = Decimal("50.00")

    def __post_init__(self) -> None:
        if (self.tau_x - self.delta_x_out) <= Decimal("0") or (self.tau_x + self.delta_x_in) >= Decimal("1"):
            raise ValueError("tau_x +/- delta_x must stay strictly inside (0, 1).")
        if (self.tau_y - self.delta_y_out) <= Decimal("0") or (self.tau_y + self.delta_y_in) >= Decimal("1"):
            raise ValueError("tau_y +/- delta_y must stay strictly inside (0, 1).")
        if self.delta_x_in <= Decimal("0") or self.delta_x_out <= Decimal("0"):
            raise ValueError("Hysteresis x margins must be > 0.")
        if self.delta_y_in <= Decimal("0") or self.delta_y_out <= Decimal("0"):
            raise ValueError("Hysteresis y margins must be > 0.")
        if self.max_r_drag <= Decimal("0") or self.max_r_drag > Decimal("0.50"):
            raise ValueError("max_r_drag must be in (0, 0.50].")


@dataclass(frozen=True)
class StreamGuardConfig:
    """Binance Rate-Limit & Batched WebSocket Control Guard (Lesson #27)."""
    weight_cap_1m: int = 2400
    yellow_ratio: Decimal = Decimal("0.50")
    red_ratio: Decimal = Decimal("0.75")
    max_ws_streams: int = 1024
    swap_batch_interval_seconds: int = 300
    max_swaps_per_batch: int = 5
    max_ws_control_frames_per_sec: int = 4

    def __post_init__(self) -> None:
        if not (Decimal("0") < self.yellow_ratio < self.red_ratio < Decimal("1")):
            raise ValueError("Require 0 < yellow_ratio < red_ratio < 1.")
        if self.max_ws_streams > 1024:
            raise ValueError("Binance combined stream ceiling is 1024.")
        if self.max_swaps_per_batch < 1:
            raise ValueError("max_swaps_per_batch must be >= 1.")


@dataclass(frozen=True)
class EvolutionConfig:
    """PC-Only MAP-Elites & Purged Walk-Forward Promotion Gate (Lesson #23)."""
    pc_only_enforcement: bool = True
    purge_bars: int = 6
    embargo_bars: int = 6
    min_trades_per_fold: int = 15
    min_oos_improvement_ratio: Decimal = Decimal("0.10")
    min_consecutive_folds: int = 2
    drawdown_penalty_weight: Decimal = Decimal("1.50")
    flip_rate_penalty_weight: Decimal = Decimal("0.50")
    min_reward_risk_ratio: Decimal = Decimal("1.50")

    def __post_init__(self) -> None:
        if self.purge_bars < 1 or self.embargo_bars < 1:
            raise ValueError("Purged Walk-Forward requires purge_bars >= 1 and embargo_bars >= 1.")
        if self.min_consecutive_folds < 2:
            raise ValueError("Promotion requires at least 2 consecutive walk-forward folds.")


@dataclass(frozen=True)
class DarwinMasterConfig:
    """Unified master specification for Kronos Darwin Core."""
    arena: ArenaConfig = field(default_factory=ArenaConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)
    stream_guard: StreamGuardConfig = field(default_factory=StreamGuardConfig)
    evolution: EvolutionConfig = field(default_factory=EvolutionConfig)
    excluded_bots: FrozenSet[str] = frozenset({"NEON"})


def load_darwin_config(spec_path: Optional[str] = None) -> DarwinMasterConfig:
    """Load config/darwin_spec.json into validated Decimal dataclasses."""
    if spec_path is None:
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        spec_path = os.path.join(root, "config", "darwin_spec.json")

    if not os.path.exists(spec_path):
        return DarwinMasterConfig()

    with open(spec_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    scope = raw.get("scope", {})
    a = raw.get("arena", {})
    r = raw.get("regime", {})
    s = raw.get("stream_guard", {})
    e = raw.get("evolution", {})

    excluded_syms = frozenset(scope.get("excluded_symbols", list(DEFAULT_EXCLUDED_SYMBOLS)))
    excluded_bots = frozenset(scope.get("excluded_bots", ["NEON"]))
    verified_crypto = frozenset(
        str(sym).upper() for sym in scope.get("verified_crypto_allowlist", []) if str(sym).strip()
    )
    enforce_allowlist = bool(scope.get("enforce_verified_crypto_allowlist", False)) and len(verified_crypto) > 0

    arena_cfg = ArenaConfig(
        observation_pool_size=int(a.get("observation_pool_size", 50)),
        execution_ring_size=int(a.get("execution_ring_size", 12)),
        min_24h_turnover_usd=Decimal(str(a.get("min_24h_turnover_usd", "15000000"))),
        max_spread_bps=Decimal(str(a.get("max_spread_bps", "25.0"))),
        max_24h_abs_change_pct=Decimal(str(scope.get("max_24h_abs_change_pct", "35.0"))),
        max_tick_age_ms=int(a.get("max_tick_age_ms", 5000)),
        min_persistence_bars=int(a.get("min_persistence_bars", 3)),
        warmup_bars_micro=int(a.get("warmup_bars_micro", 55)),
        warmup_bars_macro=int(a.get("warmup_bars_macro", 120)),
        k_chop_evict_bars=int(a.get("k_chop_evict_bars", 6)),
        ev_eval_window=int(a.get("ev_eval_window", 5)),
        cooldown_bench_bars=int(a.get("cooldown_bench_bars", 20)),
        swap_hysteresis_delta=Decimal(str(a.get("swap_hysteresis_delta", "0.12"))),
        quote_asset=str(scope.get("quote_asset", "USDT")),
        excluded_symbols=excluded_syms,
        enforce_verified_crypto_allowlist=enforce_allowlist,
        verified_crypto_allowlist=verified_crypto,
    )

    regime_cfg = RegimeConfig(
        tau_x=Decimal(str(r.get("tau_x", "0.35"))),
        tau_y=Decimal(str(r.get("tau_y", "0.55"))),
        delta_x_in=Decimal(str(r.get("delta_x_in", "0.08"))),
        delta_x_out=Decimal(str(r.get("delta_x_out", "0.06"))),
        delta_y_in=Decimal(str(r.get("delta_y_in", "0.07"))),
        delta_y_out=Decimal(str(r.get("delta_y_out", "0.05"))),
        cooldown_bars_corner_jump=int(r.get("cooldown_bars_corner_jump", 3)),
        max_r_drag=Decimal(str(r.get("max_r_drag", "0.30"))),
        min_ev_net_pct=Decimal(str(r.get("min_ev_net_pct", "0.0050"))),
        jump_ratio_toxic_threshold=Decimal(str(r.get("jump_ratio_toxic_threshold", "0.55"))),
        kelly_friction_alpha=Decimal(str(r.get("kelly_friction_alpha", "0.65"))),
        max_position_kelly=Decimal(str(r.get("max_position_kelly", "0.25"))),
        small_account_equity_ceiling_usd=Decimal(str(r.get("small_account_equity_ceiling_usd", "2500.00"))),
        small_account_notional_cap_usd=Decimal(str(r.get("small_account_notional_cap_usd", "50.00"))),
    )

    stream_cfg = StreamGuardConfig(
        weight_cap_1m=int(s.get("weight_cap_1m", 2400)),
        yellow_ratio=Decimal(str(s.get("yellow_ratio", "0.50"))),
        red_ratio=Decimal(str(s.get("red_ratio", "0.75"))),
        max_ws_streams=int(s.get("max_ws_streams", 1024)),
        swap_batch_interval_seconds=int(s.get("swap_batch_interval_seconds", 300)),
        max_swaps_per_batch=int(s.get("max_swaps_per_batch", 5)),
        max_ws_control_frames_per_sec=int(s.get("max_ws_control_frames_per_sec", 4)),
    )

    evo_cfg = EvolutionConfig(
        pc_only_enforcement=bool(e.get("pc_only_enforcement", True)),
        purge_bars=int(e.get("purge_bars", 6)),
        embargo_bars=int(e.get("embargo_bars", 6)),
        min_trades_per_fold=int(e.get("min_trades_per_fold", 15)),
        min_oos_improvement_ratio=Decimal(str(e.get("min_oos_improvement_ratio", "0.10"))),
        min_consecutive_folds=int(e.get("min_consecutive_folds", 2)),
        drawdown_penalty_weight=Decimal(str(e.get("drawdown_penalty_weight", "1.50"))),
        flip_rate_penalty_weight=Decimal(str(e.get("flip_rate_penalty_weight", "0.50"))),
        min_reward_risk_ratio=Decimal(str(e.get("min_reward_risk_ratio", "1.50"))),
    )

    return DarwinMasterConfig(
        arena=arena_cfg,
        regime=regime_cfg,
        stream_guard=stream_cfg,
        evolution=evo_cfg,
        excluded_bots=excluded_bots,
    )
