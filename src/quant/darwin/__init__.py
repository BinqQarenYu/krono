"""
src/quant/darwin/__init__.py — Kronos Darwin Natural Selection & Regime Habitat Core.

Shared multi-species ecological selection & dual-plane 2D regime package
serving all non-NEON Kronos bots (Macro Storm, Apex Scalper, Stalking Tiger,
HVN-DOM-Absorption) while keeping live NEON strictly air-gapped.
"""

from src.quant.darwin.config import (
    ArenaConfig,
    DarwinMasterConfig,
    EvolutionConfig,
    RegimeConfig,
    StreamGuardConfig,
    load_darwin_config,
)
from src.quant.darwin.models import (
    ArenaSlot,
    AssetStage,
    BotSpecies,
    HabitatDecision,
    HysteresisTransition,
    MarketMicroSnapshot,
    NicheGenome,
    RateLimitZone,
    RegimeCell,
    RegimePlane,
    RegimePoint,
)
from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.regime_features import (
    compute_friction_damped_kelly,
    compute_regime_point,
)
from src.quant.darwin.hysteresis_sm import RegimeHysteresisStateMachine
from src.quant.darwin.universe_rotator import DarwinUniverseRotator, SwapEvent
from src.quant.darwin.stream_guard import BinanceStreamGuard, WSControlFrame
from src.quant.darwin.genome_archive import GenomeArchive, NicheSlot
from src.quant.darwin.evolution_engine import (
    DarwinEvolutionEngine,
    FitnessReport,
    PromotionDecision,
    SimulatedTradeSample,
    WalkForwardFold,
    build_purged_walk_forward_folds,
    evaluate_fold_fitness,
    split_samples_purged,
    verify_zero_leakage,
)
from src.quant.darwin.habitat_router import (
    BOT_HABITAT_MAP,
    DarwinCellBRegimeFilter,
    DarwinHabitatRouter,
)
from src.quant.darwin.live_arena_daemon import (
    DarwinCompositeRegimeFilter,
    DarwinFileSnapshotRouter,
    DarwinLiveArenaDaemon,
)

__all__ = [
    "ArenaConfig",
    "ArenaSlot",
    "AssetStage",
    "BOT_HABITAT_MAP",
    "BinanceStreamGuard",
    "BotSpecies",
    "DarwinAuditLogger",
    "DarwinCellBRegimeFilter",
    "DarwinCompositeRegimeFilter",
    "DarwinEvolutionEngine",
    "DarwinFileSnapshotRouter",
    "DarwinHabitatRouter",
    "DarwinLiveArenaDaemon",
    "DarwinMasterConfig",
    "DarwinUniverseRotator",
    "EvolutionConfig",
    "FitnessReport",
    "GenomeArchive",
    "HabitatDecision",
    "HysteresisTransition",
    "MarketMicroSnapshot",
    "NicheGenome",
    "NicheSlot",
    "PromotionDecision",
    "RateLimitZone",
    "RegimeCell",
    "RegimeConfig",
    "RegimeHysteresisStateMachine",
    "RegimePlane",
    "RegimePoint",
    "SimulatedTradeSample",
    "StreamGuardConfig",
    "SwapEvent",
    "WSControlFrame",
    "WalkForwardFold",
    "build_purged_walk_forward_folds",
    "compute_friction_damped_kelly",
    "compute_regime_point",
    "evaluate_fold_fitness",
    "load_darwin_config",
    "split_samples_purged",
    "verify_zero_leakage",
]
