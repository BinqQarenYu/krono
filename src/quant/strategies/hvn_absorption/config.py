"""
src/quant/strategies/hvn_absorption/config.py — Typed Configuration & Dynamic Presets.

Supports Auto-Adaptive (ATR / Z-Score / Rolling Depth) and Manual Override modes,
plus Conservative, Balanced (Reference Default), and Aggressive presets.
All financial thresholds and risk bounds use decimal.Decimal.
"""

from dataclasses import asdict, dataclass, field
from decimal import Decimal
import json
import os
from typing import Any, Dict, List, Optional


DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
    "data",
)
DEFAULT_CONFIG_PATH = os.path.join(DATA_DIR, "hvn_absorption_config.json")

# Verified IS+OOS Multi-Cluster Champions (Cluster-Isolated Concurrency: max 1 Crypto + max 1 Metals)
DEFAULT_TRI_LENS_BASKET: List[str] = ["ETHUSDT", "XRPUSDT", "SOLUSDT", "LINKUSDT", "XAGUSDT"]
SHADOW_WATCHLIST: List[str] = ["NVDAUSDT", "METAUSDT"]

SYMBOL_CLUSTERS: Dict[str, str] = {
    "ETHUSDT": "CRYPTO",
    "XRPUSDT": "CRYPTO",
    "SOLUSDT": "CRYPTO",
    "LINKUSDT": "CRYPTO",
    "BTCUSDT": "CRYPTO",
    "BNBUSDT": "CRYPTO",
    "ADAUSDT": "CRYPTO",
    "AVAXUSDT": "CRYPTO",
    "SUIUSDT": "CRYPTO",
    "XAGUSDT": "METALS",
    "XAUUSDT": "METALS",
    "PAXGUSDT": "METALS",
    "NVDAUSDT": "EQUITY",
    "METAUSDT": "EQUITY",
}


def get_symbol_cluster(symbol: str) -> str:
    """Return correlation cluster ('CRYPTO' | 'METALS' | 'EQUITY') for cluster-isolated risk caps."""
    sym = str(symbol or "ETHUSDT").upper()
    if sym in SYMBOL_CLUSTERS:
        return SYMBOL_CLUSTERS[sym]
    if sym.startswith(("XAG", "XAU", "PAXG", "COPPER", "NATGAS")):
        return "METALS"
    return "CRYPTO"


PRESET_PROFILES: Dict[str, Dict[str, Any]] = {
    "TRI_LENS_SMC_V3": {
        "hvn_z_score": 1.65,
        "dom_wall_multiplier": 3.0,
        "wall_lifetime_ms": 1500,
        "max_cancel_to_fill_ratio": 2.0,
        "min_dom_score": 0.60,
        "absorption_efficiency_min": 1.30,
        "min_rr_ratio": "1.6",
        "target_rr_ratio": "2.0",
        "atr_buffer_factor": "1.5",
        "min_stop_pct": "0.0050",
        "max_risk_per_trade_pct": "0.0075",
        "enable_trend_gate": True,
        "use_smc_rebel_1h": True,
        "max_concurrent_positions": 2,
        "max_per_cluster_positions": 1,
    },
    "SMC_ASYMMETRIC_REBEL": {
        "hvn_z_score": 1.65,
        "dom_wall_multiplier": 3.0,
        "wall_lifetime_ms": 1500,
        "max_cancel_to_fill_ratio": 2.0,
        "min_dom_score": 0.60,
        "absorption_efficiency_min": 1.30,
        "min_rr_ratio": "1.6",
        "target_rr_ratio": "2.0",
        "atr_buffer_factor": "1.5",
        "min_stop_pct": "0.0050",
        "max_risk_per_trade_pct": "0.0075",
        "enable_trend_gate": True,
        "use_smc_rebel_1h": True,
    },
    "SWING_MAKER": {
        "hvn_z_score": 1.65,
        "dom_wall_multiplier": 3.0,
        "wall_lifetime_ms": 1500,
        "max_cancel_to_fill_ratio": 2.0,
        "min_dom_score": 0.60,
        "absorption_efficiency_min": 1.30,
        "min_rr_ratio": "1.25",
        "target_rr_ratio": "1.45",
        "atr_buffer_factor": "1.1",
        "min_stop_pct": "0.0035",
        "max_risk_per_trade_pct": "0.005",
        "enable_trend_gate": True,
        "use_smc_rebel_1h": False,
    },
    "HIGH_WINRATE": {
        "hvn_z_score": 1.8,
        "dom_wall_multiplier": 3.5,
        "wall_lifetime_ms": 2000,
        "max_cancel_to_fill_ratio": 1.7,
        "min_dom_score": 0.68,
        "absorption_efficiency_min": 1.55,
        "min_rr_ratio": "1.05",
        "target_rr_ratio": "1.25",
        "atr_buffer_factor": "0.95",
        "min_stop_pct": "0.0018",
        "max_risk_per_trade_pct": "0.0075",
    },
    "CONSERVATIVE": {
        "hvn_z_score": 1.85,
        "dom_wall_multiplier": 3.5,
        "wall_lifetime_ms": 2000,
        "max_cancel_to_fill_ratio": 1.8,
        "min_dom_score": 0.65,
        "absorption_efficiency_min": 1.5,
        "min_rr_ratio": "1.4",
        "target_rr_ratio": "1.8",
        "atr_buffer_factor": "0.85",
        "min_stop_pct": "0.0015",
        "max_risk_per_trade_pct": "0.0075",
    },
    "BALANCED": {
        "hvn_z_score": 1.65,
        "dom_wall_multiplier": 3.25,
        "wall_lifetime_ms": 1800,
        "max_cancel_to_fill_ratio": 2.0,
        "min_dom_score": 0.62,
        "absorption_efficiency_min": 1.35,
        "min_rr_ratio": "1.2",
        "target_rr_ratio": "1.4",
        "atr_buffer_factor": "0.75",
        "min_stop_pct": "0.0012",
        "max_risk_per_trade_pct": "0.01",
    },
    "AGGRESSIVE": {
        "hvn_z_score": 1.2,
        "dom_wall_multiplier": 2.4,
        "wall_lifetime_ms": 800,
        "max_cancel_to_fill_ratio": 3.5,
        "min_dom_score": 0.45,
        "absorption_efficiency_min": 0.9,
        "min_rr_ratio": "1.3",
        "target_rr_ratio": "1.6",
        "atr_buffer_factor": "0.45",
        "min_stop_pct": "0.0008",
        "max_risk_per_trade_pct": "0.015",
    },
}


@dataclass
class HvnAbsorptionConfig:
    """Typed configuration for the isolated HVN-DOM-Absorption Engine."""

    enabled: bool = True
    symbol: str = "BTCUSDT"
    mode: str = "AUTO_ADAPTIVE"          # "AUTO_ADAPTIVE" | "MANUAL"
    preset: str = "BALANCED"             # "CONSERVATIVE" | "BALANCED" | "AGGRESSIVE"

    # Gate 1: HVN Structural Location
    hvn_z_score: float = 1.5
    rolling_profile_bins: int = 50
    rolling_profile_window_sec: int = 3600
    min_zone_proximity_atr: float = 0.75

    # Gate 2: Passive DOM Wall & Anti-Spoofing Guard
    dom_wall_multiplier: float = 3.0
    dom_top_levels: int = 10
    wall_lifetime_ms: int = 1500
    max_cancel_to_fill_ratio: float = 2.5
    spoof_decay_lambda: float = 0.5
    min_dom_score: float = 0.55

    # Gate 3: Executed Footprint Absorption
    absorption_efficiency_min: float = 1.2
    footprint_window_ms: int = 15000
    min_trades_for_absorption: int = 4

    # Exit & Risk Sizing (Strict Decimal)
    min_rr_ratio: Decimal = Decimal("1.2")
    target_rr_ratio: Decimal = Decimal("1.4")
    atr_buffer_factor: Decimal = Decimal("0.75")
    min_stop_pct: Decimal = Decimal("0.0012")
    max_risk_per_trade_pct: Decimal = Decimal("0.01")
    tick_size: Decimal = Decimal("0.1")

    # Extensibility Hooks & Decision Polarity
    contra_mode: bool = False
    enable_trend_gate: bool = False
    use_smc_rebel_1h: bool = False
    basket_symbols: List[str] = field(default_factory=lambda: list(DEFAULT_TRI_LENS_BASKET))
    max_concurrent_positions: int = 2
    max_per_cluster_positions: int = 1
    enable_anti_spoofing: bool = True
    enable_regime_filter: bool = True
    enable_onnx_scorer: bool = False
    min_onnx_confidence: float = 0.55
    onnx_model_path: str = os.path.join("model", "nano_microscope.onnx")

    def to_dict(self) -> Dict[str, Any]:
        """Serialize config with Decimal fields preserved as strings for JSON safety."""
        raw = asdict(self)
        for key in ("min_rr_ratio", "target_rr_ratio", "atr_buffer_factor", "min_stop_pct", "max_risk_per_trade_pct", "tick_size"):
            raw[key] = str(raw[key])
        raw["basket_symbols"] = [str(s).upper() for s in (raw.get("basket_symbols") or DEFAULT_TRI_LENS_BASKET)]
        return raw

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HvnAbsorptionConfig":
        """Rehydrate config from JSON dict, safely converting Decimal strings."""
        kwargs: Dict[str, Any] = {}
        decimal_fields = {"min_rr_ratio", "target_rr_ratio", "atr_buffer_factor", "min_stop_pct", "max_risk_per_trade_pct", "tick_size"}
        bool_fields = {"enabled", "contra_mode", "enable_trend_gate", "use_smc_rebel_1h", "enable_anti_spoofing", "enable_regime_filter", "enable_onnx_scorer"}
        valid_fields = set(cls.__dataclass_fields__.keys())
        for k, v in data.items():
            if k not in valid_fields:
                continue
            if k in decimal_fields:
                kwargs[k] = Decimal(str(v))
            elif k in bool_fields:
                kwargs[k] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
            elif k == "basket_symbols":
                if isinstance(v, list) and v:
                    seen = set()
                    clean = []
                    for item in v:
                        s = str(item).upper().strip()
                        if s and s not in seen:
                            seen.add(s)
                            clean.append(s)
                    kwargs[k] = clean or list(DEFAULT_TRI_LENS_BASKET)
            else:
                kwargs[k] = v
        return cls(**kwargs)

    def apply_preset(self, preset_name: str) -> "HvnAbsorptionConfig":
        """Apply a named preset profile while preserving symbol, enabled, and hook flags."""
        key = preset_name.upper()
        if key not in PRESET_PROFILES:
            raise ValueError(f"Unknown preset '{preset_name}'. Expected one of {list(PRESET_PROFILES.keys())}")
        merged = self.to_dict()
        merged["use_smc_rebel_1h"] = False
        merged.update(PRESET_PROFILES[key])
        merged["preset"] = key
        return HvnAbsorptionConfig.from_dict(merged)


def load_hvn_config(path: Optional[str] = None) -> HvnAbsorptionConfig:
    """Load persisted strategy config from disk, returning defaults if missing."""
    target = path or DEFAULT_CONFIG_PATH
    if not os.path.exists(target):
        return HvnAbsorptionConfig()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return HvnAbsorptionConfig.from_dict(data)
    except Exception:
        return HvnAbsorptionConfig()


def save_hvn_config(config: HvnAbsorptionConfig, path: Optional[str] = None) -> HvnAbsorptionConfig:
    """Persist strategy config to disk atomically."""
    target = path or DEFAULT_CONFIG_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp_path = f"{target}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(config.to_dict(), fh, indent=2)
    os.replace(tmp_path, target)
    return config
