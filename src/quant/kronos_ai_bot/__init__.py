"""
src/quant/kronos_ai_bot — Independent Pure Kronos-AI Foundation Model Trading Core.

Strictly adheres to AGENTS.md Invariants:
1. Zero Float Financial Math: all monetary values, prices, fees, funding, returns,
   probabilities, and brackets use decimal.Decimal.
2. Context Slicing Contract: tail-slices closed candles (<=512 for small/base, <=2048 for mini).
3. Base Checkpoint Immutability: HuggingFace checkpoints are strictly read-only.
4. Fail-Closed Neural Purity: ZERO synthetic momentum fallback.
"""

from src.quant.kronos_ai_bot.models import (
    DEFAULT_BOT_WATCHLIST,
    ConePoint,
    FirstPassageStats,
    GateCheck,
    HygieneStatus,
    KronosAssetEvaluation,
    KronosBotConfig,
    KronosSignalPacket,
)
from src.quant.kronos_ai_bot.distribution_engine import (
    KronosModelRegistry,
    PureKronosEngine,
    evaluate_paths_to_signal,
    simulate_first_passage,
)

__all__ = [
    "DEFAULT_BOT_WATCHLIST",
    "ConePoint",
    "FirstPassageStats",
    "GateCheck",
    "HygieneStatus",
    "KronosAssetEvaluation",
    "KronosBotConfig",
    "KronosSignalPacket",
    "KronosModelRegistry",
    "PureKronosEngine",
    "evaluate_paths_to_signal",
    "simulate_first_passage",
]
