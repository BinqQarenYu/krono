"""
scripts/run_kronos_ai_challengers.py — 24/7 Realistic Live Paper Challengers for BOT-08.

Runs TWO isolated Pure Kronos-AI challengers sharing one read-only Kronos-mini (4.1M)
model in RAM to generate high-volume, 100% realistic live paper trades for Alpha Brain:
  1. BOT-08B (PURE_KRONOS_AI_15M): 15m closed candles -> 12-bar (3h) horizon, max 2 slots.
  2. BOT-08C (PURE_KRONOS_AI_5M):  5m closed candles  -> 12-bar (1h) horizon, max 2 slots.

Strict Realism (Zero False Hope):
- Real Binance USD-M Futures closed klines only (drops forming bar).
- Real live Binance Mark-Price exits (/fapi/v1/premiumIndex every 15s).
- Full taker fees + 3 bps slippage + 8h funding charged in strict Decimal math.
- Feeds AlphaExperienceRecorder directly so Alpha Brain learns from honest outcomes.
- Strictly PC paper-only (never touches real capital; AWS-only live invariant preserved).
"""

from __future__ import annotations

from decimal import Decimal
import logging
import os
import signal
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.quant.alpha.experience_recorder import AlphaExperienceRecorder
from src.quant.kronos_ai_bot.bot_runner import PureKronosBotRunner
from src.quant.kronos_ai_bot.distribution_engine import KronosModelRegistry
from src.quant.kronos_ai_bot.models import KronosBotConfig

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s UTC] [%(levelname)s] [%(name)s] %(message)s",
)
logger = logging.getLogger("kronos.ai_challengers")


def build_15m_config() -> KronosBotConfig:
    return KronosBotConfig(
        timeframe="15m",
        horizon_bars=12,                        # 3h forward
        model_mode="mini",                      # Fast ~15s on CPU, zero contention
        stage_a_samples=16,
        min_sl_pct=Decimal("0.0045"),           # 0.45% min SL (clears 0.10% RT fees + slippage)
        max_sl_pct=Decimal("0.0125"),           # 1.25% max SL
        min_forecast_range_pct=Decimal("0.0050"),
        min_rr_ratio=Decimal("1.35"),
        min_consensus=Decimal("0.60"),
        min_net_ev_pct=Decimal("0.0018"),       # +0.18% net EV after real fees & slippage
    )


def build_5m_config() -> KronosBotConfig:
    return KronosBotConfig(
        timeframe="5m",
        horizon_bars=12,                        # 1h forward
        model_mode="mini",                      # Fast ~15s on CPU
        stage_a_samples=16,
        min_sl_pct=Decimal("0.0030"),           # 0.30% min SL
        max_sl_pct=Decimal("0.0090"),           # 0.90% max SL
        min_forecast_range_pct=Decimal("0.0035"),
        min_rr_ratio=Decimal("1.30"),
        min_consensus=Decimal("0.58"),
        min_net_ev_pct=Decimal("0.0015"),       # +0.15% net EV after real fees & slippage
    )


def main() -> None:
    logger.info("Booting BOT-08B (15m) & BOT-08C (5m) Pure Kronos-AI Paper Challengers...")
    shared_registry = KronosModelRegistry(device="cpu")
    shared_registry.load_model("kronos-mini")
    logger.info("Shared read-only Kronos-mini (4.1M) loaded in RAM.")

    recorder = AlphaExperienceRecorder()

    bot_15m = PureKronosBotRunner(
        config=build_15m_config(),
        registry=shared_registry,
        data_dir=os.path.join(ROOT, "data", "kronos_ai_bot_15m"),
        experience_recorder=recorder,
        bot_source="PURE_KRONOS_AI_15M",
    )
    bot_5m = PureKronosBotRunner(
        config=build_5m_config(),
        registry=shared_registry,
        data_dir=os.path.join(ROOT, "data", "kronos_ai_bot_5m"),
        experience_recorder=recorder,
        bot_source="PURE_KRONOS_AI_5M",
    )

    # Start both in 24/7 live paper auto-trade mode (staggered initial cycle)
    bot_15m.auto_trade = True
    bot_15m.start_daemon()
    logger.info("[BOT-08B 15m] Live 24/7 paper daemon started -> data/kronos_ai_bot_15m")

    bot_5m.auto_trade = True
    bot_5m.start_daemon()
    logger.info("[BOT-08C 5m]  Live 24/7 paper daemon started -> data/kronos_ai_bot_5m")

    # Run immediate first cycle staggered so they don't collide on CPU
    try:
        bot_15m.run_cycle_now(allow_auto_entry=True)
    except Exception as exc:
        logger.warning("[BOT-08B 15m] initial cycle notice: %s", exc)
    try:
        bot_5m.run_cycle_now(allow_auto_entry=True)
    except Exception as exc:
        logger.warning("[BOT-08C 5m] initial cycle notice: %s", exc)

    stop_flag = False

    def _handle_sig(_sig, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    while not stop_flag:
        time.sleep(5.0)

    logger.info("Shutting down BOT-08B & BOT-08C challengers...")
    bot_15m.stop_daemon()
    bot_5m.stop_daemon()


if __name__ == "__main__":
    main()
