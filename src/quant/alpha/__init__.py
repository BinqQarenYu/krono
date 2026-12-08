"""
src/quant/alpha/__init__.py — Kronos Autonomous Agent ALPHA Package.

Dual-Brain Architecture:
- Brain A: AlphaZero-style Policy+Value learner (policy_value_net.py), Pessimistic Paper Broker
  (realistic_paper_broker.py), Fleet Experience Replay Buffer (alpha_replay_buffer.py),
  PC-Only Purged Walk-Forward ELO Arena (alpha_arena.py), and Immutable Safety Wrapper (safety_wrapper.py).
- Brain B: Hybrid Gemini Free Tier + Local Ollama (qwen3:4b) AI Router & Proactive Coach (alpha_ai_router.py).

Strictly air-gapped from live NEON execution.
"""

from src.quant.alpha.schemas import (
    ACTION_DIM,
    AlphaAction,
    AlphaGenerationManifest,
    AlphaMessage,
    AlphaStateTensor,
    FleetTradeRecord,
    GenerationStatus,
    MarketEpisodeCluster,
    MessageCategory,
    MessageSeverity,
    OrderBookLevel,
    PROVENANCE_WEIGHTS,
    PaperFillResult,
    ParitySnapshot,
    STATE_DIM,
    TradeProvenance,
)
from src.quant.alpha.realistic_paper_broker import (
    PaperBrokerConfig,
    RealisticPaperBroker,
    walk_order_book,
)
from src.quant.alpha.alpha_replay_buffer import AlphaReplayBuffer
from src.quant.alpha.safety_wrapper import (
    AlphaImmutableSafetyWrapper,
    SafetyEnvelopeConfig,
    SafetyGateVerdict,
)
from src.quant.alpha.policy_value_net import (
    AlphaPolicyValueNet,
    PolicyValueInference,
)
from src.quant.alpha.alpha_arena import (
    AlphaSelfPlayArena,
    ArenaJudgeConfig,
    ArenaMatchResult,
    FoldJudgeScore,
    compute_elo_update,
    score_generation_on_fold,
)
from src.quant.alpha.alpha_ai_router import (
    AIRouterConfig,
    AlphaAIRouter,
    ProviderRateLimitError,
)
from src.quant.alpha.experience_recorder import AlphaExperienceRecorder
from src.quant.alpha.fleet_knowledge_loader import (
    compact_knowledge_for_prompt,
    load_fleet_knowledge_digest,
)
from src.quant.alpha.self_play_gym import (
    AlphaZeroSelfPlayGym,
    OosGymEvalResult,
    SelfPlaySample,
    load_real_binance_candles,
)

__all__ = [
    "ACTION_DIM",
    "AIRouterConfig",
    "AlphaAIRouter",
    "AlphaAction",
    "AlphaExperienceRecorder",
    "AlphaZeroSelfPlayGym",
    "OosGymEvalResult",
    "SelfPlaySample",
    "compact_knowledge_for_prompt",
    "load_fleet_knowledge_digest",
    "load_real_binance_candles",
    "AlphaGenerationManifest",
    "AlphaImmutableSafetyWrapper",
    "AlphaMessage",
    "AlphaPolicyValueNet",
    "AlphaReplayBuffer",
    "AlphaSelfPlayArena",
    "AlphaStateTensor",
    "ArenaJudgeConfig",
    "ArenaMatchResult",
    "FleetTradeRecord",
    "FoldJudgeScore",
    "GenerationStatus",
    "MarketEpisodeCluster",
    "MessageCategory",
    "MessageSeverity",
    "OrderBookLevel",
    "PROVENANCE_WEIGHTS",
    "PaperBrokerConfig",
    "PaperFillResult",
    "ParitySnapshot",
    "PolicyValueInference",
    "ProviderRateLimitError",
    "RealisticPaperBroker",
    "STATE_DIM",
    "SafetyEnvelopeConfig",
    "SafetyGateVerdict",
    "TradeProvenance",
    "compute_elo_update",
    "score_generation_on_fold",
    "walk_order_book",
]
