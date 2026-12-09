"""
src/quant/strategies/hvn_absorption — Isolated HVN-DOM-Absorption Order Flow Engine.
"""

from src.quant.strategies.hvn_absorption.config import (
    DEFAULT_TRI_LENS_BASKET,
    HvnAbsorptionConfig,
    PRESET_PROFILES,
    SHADOW_WATCHLIST,
    SYMBOL_CLUSTERS,
    get_symbol_cluster,
    load_hvn_config,
    save_hvn_config,
)
from src.quant.strategies.hvn_absorption.engine import HvnAbsorptionEngine
from src.quant.strategies.hvn_absorption.models import (
    AbsorptionEvent,
    AuditLogEntry,
    DomWallStatus,
    GateReadiness,
    HvnZone,
    MicrostructureFeatures,
    StrategyState,
    TradeSignal,
)
from src.quant.strategies.hvn_absorption.near_reality_test import (
    load_captured_events,
    run_near_reality_audit,
)
from src.quant.strategies.hvn_absorption.paper_runner import (
    ClosedPaperTrade,
    HvnLivePaperRunner,
    NearRealityPaperBroker,
    PaperPosition,
    PendingPaperOrder,
)
from src.quant.strategies.hvn_absorption.smc_rebel import (
    CachedHourlyBarProvider,
    HourlyBar,
    SmcAsymmetricRebelEvaluator,
    SmcRebelSnapshot,
    compute_volume_profile_72h,
    run_smc_1h_walkforward_validation,
)
from src.quant.strategies.hvn_absorption.validator import (
    BacktestMetrics,
    TickBarEvent,
    evaluate_ablation_slice,
    run_ablation_suite,
    split_events_chronologically,
)

__all__ = [
    "AbsorptionEvent",
    "AuditLogEntry",
    "BacktestMetrics",
    "CachedHourlyBarProvider",
    "ClosedPaperTrade",
    "DomWallStatus",
    "GateReadiness",
    "HourlyBar",
    "HvnAbsorptionConfig",
    "HvnAbsorptionEngine",
    "HvnLivePaperRunner",
    "HvnZone",
    "MicrostructureFeatures",
    "NearRealityPaperBroker",
    "PRESET_PROFILES",
    "PaperPosition",
    "PendingPaperOrder",
    "SmcAsymmetricRebelEvaluator",
    "SmcRebelSnapshot",
    "StrategyState",
    "TickBarEvent",
    "TradeSignal",
    "compute_volume_profile_72h",
    "evaluate_ablation_slice",
    "load_captured_events",
    "load_hvn_config",
    "run_ablation_suite",
    "run_near_reality_audit",
    "save_hvn_config",
    "split_events_chronologically",
]
