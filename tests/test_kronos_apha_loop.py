"""
tests/test_kronos_apha_loop.py — Acceptance tests for:
1. 24/7 Kronos Signal Worker + APHA Policy Gate + Unified Trade Ledger attribution.
2. Self-Healing Async Runtime Supervisor (<5s stall restart + state reconciliation).
3. Hybrid APHA Loop: Tier 1 Ollama clustering (0 -> 1), Tier 2 Gemini synthesis (1 -> 2),
   HTTP 429 quota fallback to Ollama Qwen, and live sizing/veto impact on kronos_fm.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import io
import json
import os
import time
import urllib.error

import pandas as pd
import pytest

from bots.kronos_signal_worker import AphaPolicyGate, KronosSignalWorker
from learning.apha_gemini_synthesizer import AphaGeminiSynthesizer
from learning.apha_ollama_worker import AphaOllamaWorker
from learning.apha_trainer import AphaTrainer, atomic_write_json, load_apha_knowledge_state
from ledger.writer import UnifiedLedgerWriter
from runtime.supervisor import AsyncRuntimeSupervisor


class _MockKronosPredictor:
    """Deterministic KronosPredictor stub returning controlled bullish/bearish K-lines."""

    def __init__(self, target_return: float = 0.015, vol_spread: float = 0.012):
        self.target_return = target_return
        self.vol_spread = vol_spread
        self.last_df_len = 0

    def predict(self, df, x_timestamp, y_timestamp, pred_len=12, **kwargs):
        self.last_df_len = len(df)
        last_close = float(df["close"].iloc[-1])
        end_close = last_close * (1.0 + self.target_return)
        rows = []
        for i in range(pred_len):
            frac = (i + 1) / pred_len
            c = last_close + (end_close - last_close) * frac
            rows.append({
                "open": c * 0.999,
                "high": c * (1.0 + self.vol_spread * 0.5),
                "low": c * (1.0 - self.vol_spread * 0.5),
                "close": c,
                "volume": 1000.0,
            })
        return pd.DataFrame(rows)


def _sample_ohlcv(n: int = 60, start_price: float = 50000.0) -> pd.DataFrame:
    ts = pd.date_range("2026-12-01", periods=n, freq="1h")
    prices = [start_price + i * 10.0 for i in range(n)]
    return pd.DataFrame({
        "timestamps": ts,
        "open": prices,
        "high": [p * 1.003 for p in prices],
        "low": [p * 0.997 for p in prices],
        "close": prices,
        "volume": [500.0] * n,
    })


def test_kronos_worker_policy_gate_and_ledger_emission(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    state_path = str(tmp_path / "apha_state.json")
    worker_state = str(tmp_path / "kronos_state.json")

    ledger = UnifiedLedgerWriter(db_path=db_path, start_async_worker=True)
    gate = AphaPolicyGate(state_path=state_path)
    predictor = _MockKronosPredictor(target_return=0.012, vol_spread=0.008)

    worker = KronosSignalWorker(
        ledger=ledger,
        policy_gate=gate,
        predictor=predictor,
        bot_id="kronos_fm",
        mode="PAPER",
        base_position_usd=Decimal("100.00"),
        state_file=worker_state,
    )

    df = _sample_ohlcv(600, start_price=50000.0)

    # 1. APHA regime veto blocks entry cleanly
    atomic_write_json(state_path, {
        "policies": {},
        "vetoed_regimes": {"kronos_fm|KRONOS_TREND_FORECAST": ["CHOP"]},
        "lessons": [],
    })
    sig_veto = worker.evaluate_signal("BTCUSDT", df, regime_snapshot={"regime": "CHOP"})
    assert sig_veto["action"] == "VETOED"
    assert "APHA_VETO" in sig_veto["reason"]
    assert predictor.last_df_len == worker.max_context  # Tail-slicing invariant

    # 2. APHA weight_multiplier = 1.4 scales position size to $140.00
    atomic_write_json(state_path, {
        "policies": {
            "kronos_fm|KRONOS_TREND_FORECAST|TREND": {
                "weight_multiplier": 1.4,
                "min_expected_return_bps": 10.0,
            }
        },
        "vetoed_regimes": {},
        "lessons": [],
    })
    sig_ok = worker.evaluate_signal("BTCUSDT", df, regime_snapshot={"regime": "TREND", "cvd_delta": "0.5"})
    assert sig_ok["action"] == "ENTER"
    assert sig_ok["position_size_usd"] == Decimal("140.00")

    pos = worker.open_position(sig_ok)
    assert pos is not None
    tid = worker.check_and_close_position("BTCUSDT", mark_price=sig_ok["take_profit"])
    assert tid is not None
    ledger.flush()

    rows = ledger.query_trades(bot_id="kronos_fm", mode="PAPER", outcome="WIN")
    assert len(rows) == 1
    assert rows[0]["trade_id"] == tid
    assert rows[0]["win_reason"] is not None
    assert rows[0]["apha_processed"] == 0
    ledger.close()


def test_supervisor_restarts_stalled_worker_under_5s():
    async def _run():
        reconcile_hits = 0
        flush_hits = 0
        run_attempts = 0
        restarted_evt = asyncio.Event()

        def on_reconcile():
            nonlocal reconcile_hits
            reconcile_hits += 1

        def on_flush():
            nonlocal flush_hits
            flush_hits += 1

        async def flaky_worker(beat):
            nonlocal run_attempts
            run_attempts += 1
            beat()
            if run_attempts == 1:
                # Simulate stall: stop beating
                await asyncio.sleep(10.0)
            else:
                restarted_evt.set()
                while True:
                    beat()
                    await asyncio.sleep(0.05)

        sup = AsyncRuntimeSupervisor(watchdog_poll_sec=0.1, ledger_flush_fn=on_flush)
        sup.register_worker(
            name="kronos_fm",
            coro_factory=flaky_worker,
            on_reconcile=on_reconcile,
            stall_timeout_sec=0.35,
        )

        t0 = time.monotonic()
        sup_task = asyncio.create_task(sup.run(install_signals=False))
        await asyncio.wait_for(restarted_evt.wait(), timeout=4.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0
        assert sup.workers["kronos_fm"].restart_count >= 1
        assert reconcile_hits >= 2  # initial boot + restart reconciliation

        sup.request_shutdown()
        await asyncio.wait_for(sup_task, timeout=2.0)
        assert flush_hits == 1

    asyncio.run(_run())


def test_hybrid_apha_ollama_gemini_429_fallback_and_sizing_update(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    state_path = str(tmp_path / "apha_state.json")
    cluster_buf = str(tmp_path / "clusters.jsonl")

    ledger = UnifiedLedgerWriter(db_path=db_path, start_async_worker=False)
    for i in range(6):
        ledger.write_trade({
            "bot_id": "kronos_fm",
            "mode": "PAPER",
            "strategy_tag": "KRONOS_TREND_FORECAST",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry_price": 50000.0,
            "exit_price": 49500.0,
            "position_size": 100.0,
            "fees_paid": 0.10,
            "slippage_bps": 2.0,
            "net_pnl": -1.10,
            "net_pnl_pct": -0.011,
            "exit_reason": "SL",
            "market_regime_snapshot": {"regime": "CHOP", "trend_score": 0.1},
        })

    # Tier 1: Mock Ollama Qwen clustering (0 -> 1)
    def mock_ollama_cluster(url, payload, timeout):
        return {
            "response": json.dumps({
                "assignments": {},
                "clusters": [{"cluster_id": "CLU_LOSS_FALSE_BREAKOUT_STOP", "outcome_bias": "LOSS", "count": 6}],
            })
        }

    ollama_worker = AphaOllamaWorker(
        ledger=ledger,
        cluster_buffer_path=cluster_buf,
        min_batch_trigger=5,
        http_post_fn=mock_ollama_cluster,
    )
    res1 = ollama_worker.run_once(force=False)
    assert res1["status"] == "OK"
    assert res1["clustered"] == 6
    assert len(ledger.fetch_by_stage(1, limit=20)) == 6

    # Tier 2: Mock Gemini HTTP 429 -> falls back automatically to Ollama Qwen!
    def mock_gemini_429(url, payload, timeout):
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs={}, fp=io.BytesIO(b"quota"))

    def mock_ollama_synth(url, payload, timeout):
        return {
            "response": json.dumps({
                "policies": {
                    "kronos_fm|KRONOS_TREND_FORECAST|CHOP": {
                        "weight_multiplier": 0.4,
                        "min_expected_return_bps": 30.0,
                    }
                },
                "vetoed_regimes": {"kronos_fm|KRONOS_TREND_FORECAST": ["CHOP"]},
                "lessons": ["Veto KRONOS_TREND_FORECAST during CHOP regime after 6 consecutive stops."],
            })
        }

    synth = AphaGeminiSynthesizer(
        api_key="test-key",
        cluster_buffer_path=cluster_buf,
        gemini_post_fn=mock_gemini_429,
        ollama_post_fn=mock_ollama_synth,
    )
    trainer = AphaTrainer(
        ledger=ledger,
        ollama_worker=ollama_worker,
        gemini_synthesizer=synth,
        knowledge_state_path=state_path,
        min_synthesis_rows=5,
    )
    res2 = trainer.run_tier2_synthesis(force=False)
    assert res2["status"] == "OK"
    assert res2["synthesized"] == 6
    assert "OLLAMA_FALLBACK" in res2["synthesizer_source"]
    assert len(ledger.fetch_by_stage(2, limit=20)) == 6

    # Verify atomic knowledge state now vetoes kronos_fm in CHOP
    loaded = load_apha_knowledge_state(state_path)
    assert "CHOP" in loaded["vetoed_regimes"]["kronos_fm|KRONOS_TREND_FORECAST"]

    gate = AphaPolicyGate(state_path=state_path)
    allowed, mult, min_bps, reason = gate.evaluate("kronos_fm", "KRONOS_TREND_FORECAST", "CHOP")
    assert allowed is False
    assert "APHA_VETO" in reason
    ledger.close()
