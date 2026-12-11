"""
tests/test_one_model_fvg.py — Exact Video Replay & Edge-Case Tests for "One Model For Life" Bot.
"""

from __future__ import annotations

from decimal import Decimal
import json
import os
import pandas as pd
import pytest

from bots.one_model import (
    Bias,
    Candle,
    ChainStage,
    ContextState,
    FairValueGap,
    MTFChainFSM,
    OneModelWorker,
    SetupStatus,
    StrategyConfig,
    detect_fvgs,
    detect_swings,
    find_nearest_erl,
)
from ledger.writer import UnifiedLedgerWriter


def _c(idx: int, o: str, h: str, l: str, c: str, ts: str = "") -> Candle:
    return Candle(
        index=idx,
        timestamp=ts or f"2026-01-01T{idx:02d}:00:00Z",
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
    )


def _fvg(fid: str, tf: str, bias: Bias, idx: int, bottom: str, top: str) -> FairValueGap:
    return FairValueGap(
        fvg_id=fid,
        timeframe=tf,
        bias=bias,
        formed_index=idx,
        timestamp=f"2026-01-01T{idx:02d}:00:00Z",
        bottom=Decimal(bottom),
        top=Decimal(top),
    )


def test_exact_video_replay_bullish_chain_with_daily_sl_adjustment(tmp_path):
    """
    Exact Video Replay Test:
    1M BISI tap -> 1st 4H BISI skipped -> 2nd 4H BISI (same leg, becomes latest_anchor_fvg) skipped
    -> pullback mitigates 2nd 4H BISI -> displacement prints 3rd 4H BISI (chain_fvg)
    -> 1D BISI forms pre-fill -> SL shifts below 1D BISI + TP recalculates to 2R + size resizes
    -> entry tagged -> 2R hit -> logged to unified_trade_ledger with attribution tags.
    """
    db_path = str(tmp_path / "utl_video_replay.db")
    ledger = UnifiedLedgerWriter(db_path=db_path, start_async_worker=False)
    cfg = StrategyConfig(strict_video_mode=True, risk_pct=Decimal("0.01"), sl_buffer=Decimal("0"))
    worker = OneModelWorker(ledger=ledger, config=cfg, account_equity=Decimal("10000"))

    # Step 1: 1M BISI [90, 100] mitigated by 1M candle tapping 95 and closing 102
    htf_fvg = _fvg("1M_BISI_1", "1M", Bias.BULLISH, 1, "90", "100")
    ev = worker.step_htf("BTCUSDT", _c(2, "101", "103", "95", "102"), candidate_htf_fvg=htf_fvg, erl_price=Decimal("160"))
    assert [e.event_type for e in ev] == ["CONTEXT_ACTIVE"]
    fsm = worker.get_fsm("BTCUSDT")
    assert fsm.context_state is ContextState.CONTEXT_ACTIVE

    # Step 2a: 1st 4H BISI [100, 104] -> skipped (anchor leg)
    fvg_4h_1 = _fvg("4H_BISI_1", "4H", Bias.BULLISH, 1, "100", "104")
    ev = worker.step_ltf("BTCUSDT", _c(1, "102", "106", "101", "105"), new_ltf_fvg=fvg_4h_1)
    assert [e.event_type for e in ev] == ["ANCHOR_FVG_SKIPPED"]
    assert fsm.latest_anchor_fvg == fvg_4h_1
    assert not fsm.has_active_setup

    # Step 2b: 2nd 4H BISI [106, 110] without intervening pullback -> same leg -> skipped, becomes latest_anchor_fvg
    fvg_4h_2 = _fvg("4H_BISI_2", "4H", Bias.BULLISH, 2, "106", "110")
    ev = worker.step_ltf("BTCUSDT", _c(2, "106", "114", "106", "113"), new_ltf_fvg=fvg_4h_2)
    assert [e.event_type for e in ev] == ["ANCHOR_FVG_SKIPPED"]
    assert fsm.latest_anchor_fvg == fvg_4h_2
    assert fsm.micro_swing == Decimal("114")

    # Step 2c: Pullback mitigates 2nd 4H BISI [106, 110] (low=108, close=111 >= 106)
    ev = worker.step_ltf("BTCUSDT", _c(3, "113", "113", "108", "111"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["ANCHOR_MITIGATED"]
    assert fsm.chain_stage is ChainStage.STAGE_2_MITIGATION
    assert fsm.mitigation_extreme == Decimal("108")

    # Step 2d: Displacement breaks micro_swing (114) and prints 3rd 4H BISI [114, 120] (chain_fvg)
    fvg_4h_3 = _fvg("4H_BISI_3", "4H", Bias.BULLISH, 4, "114", "120")
    ev = worker.step_ltf("BTCUSDT", _c(4, "111", "124", "111", "123"), new_ltf_fvg=fvg_4h_3)
    assert [e.event_type for e in ev] == ["ENTRY_PATH_B_4H_CHAIN"]
    assert fsm.active_setup is not None
    # Initial plan: entry=120, sl=min(114, 108)=108 -> sl_dist=12 -> tp=120+24=144, risk=$100 -> size=100/12
    assert fsm.active_setup.plan.entry_price == Decimal("120")
    assert fsm.active_setup.plan.stop_loss == Decimal("108")
    assert fsm.active_setup.plan.take_profit == Decimal("144")
    initial_size = fsm.active_setup.plan.position_size

    # Step 3a: Dynamic Pre-Fill Daily Breakout Gap [104, 115] forms below entry (120) -> SL shifts to 104
    fvg_1d = _fvg("1D_BISI_1", "1D", Bias.BULLISH, 5, "104", "115")
    ev = worker.step_mtf("BTCUSDT", _c(5, "110", "124", "110", "123"), new_mtf_fvg=fvg_1d)
    assert [e.event_type for e in ev] == ["SL_ADJUSTED_DAILY_FVG"]
    # New plan: entry=120, sl=104 -> sl_dist=16 -> tp=120+32=152, risk=$100 -> size=100/16=6.25
    assert fsm.active_setup.plan.stop_loss == Decimal("104")
    assert fsm.active_setup.plan.take_profit == Decimal("152")
    assert fsm.active_setup.plan.position_size == Decimal("6.25")
    assert fsm.active_setup.plan.position_size < initial_size
    assert "SL_ADJUSTED_DAILY_FVG" in fsm.active_setup.tags

    # Step 3b: Entry tagged at 120
    ev = worker.step_ltf("BTCUSDT", _c(6, "123", "123", "119", "122"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["ORDER_FILLED"]
    assert fsm.active_setup.status is SetupStatus.OPEN

    # Step 3c: 2.0R TP hit at 152
    ev = worker.step_ltf("BTCUSDT", _c(7, "122", "153", "121", "152"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["CLOSED_TP"]
    assert not fsm.has_active_setup

    # Verify unified_trade_ledger record & attribution tags
    ledger.flush()
    rows = ledger.query_trades(bot_id="one_model_mtf_fvg")
    assert len(rows) == 1
    row = rows[0]
    assert row["strategy_tag"] == "ENTRY_PATH_B_4H_CHAIN"
    assert row["outcome"] == "WIN"
    snap = json.loads(row["market_regime_snapshot"])
    assert "ENTRY_PATH_B_4H_CHAIN" in snap["attribution_tags"]
    assert "SL_ADJUSTED_DAILY_FVG" in snap["attribution_tags"]
    ledger.close()


def test_path_a_direct_entry_and_single_setup_lock(tmp_path):
    """Path A (1D FVG) triggers immediately and locks out Path B until closed."""
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_path_a.db"), start_async_worker=False)
    worker = OneModelWorker(ledger=ledger, config=StrategyConfig(strict_video_mode=True))

    htf_fvg = _fvg("1M_BISI_1", "1M", Bias.BULLISH, 1, "90", "100")
    worker.step_htf("ETHUSDT", _c(2, "101", "103", "95", "102"), candidate_htf_fvg=htf_fvg)

    # Path A triggers on 1D FVG [102, 108]
    fvg_1d = _fvg("1D_BISI_1", "1D", Bias.BULLISH, 3, "102", "108")
    ev = worker.step_mtf("ETHUSDT", _c(3, "103", "112", "103", "111"), new_mtf_fvg=fvg_1d)
    assert [e.event_type for e in ev] == ["ENTRY_PATH_A_DAILY"]
    fsm = worker.get_fsm("ETHUSDT")
    assert fsm.has_active_setup

    # Subsequent 4H FVG must NOT stack or start a Path B setup while Path A is locked
    fvg_4h = _fvg("4H_BISI_1", "4H", Bias.BULLISH, 4, "109", "111")
    ev = worker.step_ltf("ETHUSDT", _c(4, "111", "113", "110", "112"), new_ltf_fvg=fvg_4h)
    assert ev == []
    assert fsm.active_setup.entry_path == "ENTRY_PATH_A_DAILY"
    ledger.close()


def test_prefill_2r_cancellation(tmp_path):
    """Cancel pending limit order immediately if price reaches 2R TP before filling."""
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_prefill.db"), start_async_worker=False)
    worker = OneModelWorker(ledger=ledger, config=StrategyConfig(strict_video_mode=True))

    htf_fvg = _fvg("1M_BISI_1", "1M", Bias.BULLISH, 1, "90", "100")
    worker.step_htf("SOLUSDT", _c(2, "101", "103", "95", "102"), candidate_htf_fvg=htf_fvg)

    # Path A: entry=110, sl=100 -> tp=130
    fvg_1d = _fvg("1D_BISI_1", "1D", Bias.BULLISH, 3, "100", "110")
    worker.step_mtf("SOLUSDT", _c(3, "111", "115", "111", "114"), new_mtf_fvg=fvg_1d)

    # Price rallies straight to 132 without dipping to 110 -> CANCELLED_PREFILL_2R
    ev = worker.step_ltf("SOLUSDT", _c(4, "114", "132", "113", "131"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["CANCELLED_PREFILL_2R"]
    assert not worker.get_fsm("SOLUSDT").has_active_setup
    ledger.close()


def test_bearish_sibi_full_symmetry(tmp_path):
    """100% symmetrical SHORT (SIBI) chain with pre-fill Daily SIBI SL adjustment."""
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_sibi.db"), start_async_worker=False)
    worker = OneModelWorker(ledger=ledger, config=StrategyConfig(strict_video_mode=True))

    # 1M SIBI [100, 110] mitigated by wick to 105, close 98 <= 110
    htf_sibi = _fvg("1M_SIBI_1", "1M", Bias.BEARISH, 1, "100", "110")
    ev = worker.step_htf("BTCUSDT", _c(2, "99", "105", "97", "98"), candidate_htf_fvg=htf_sibi, erl_price=Decimal("40"))
    assert [e.event_type for e in ev] == ["CONTEXT_ACTIVE"]

    # 1st 4H SIBI [90, 95] -> skipped
    sibi_1 = _fvg("4H_SIBI_1", "4H", Bias.BEARISH, 1, "90", "95")
    worker.step_ltf("BTCUSDT", _c(1, "94", "95", "88", "89"), new_ltf_fvg=sibi_1)
    # Pullback mitigates 4H SIBI [90, 95] (high=92, close=91 <= 95)
    ev = worker.step_ltf("BTCUSDT", _c(2, "89", "92", "89", "91"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["ANCHOR_MITIGATED"]
    # Displacement breaks micro_swing (88) and prints 2nd 4H SIBI [80, 86] -> entry=80, sl=max(86, 92)=92, tp=56
    sibi_2 = _fvg("4H_SIBI_2", "4H", Bias.BEARISH, 3, "80", "86")
    ev = worker.step_ltf("BTCUSDT", _c(3, "91", "91", "78", "79"), new_ltf_fvg=sibi_2)
    assert [e.event_type for e in ev] == ["ENTRY_PATH_B_4H_CHAIN"]
    fsm = worker.get_fsm("BTCUSDT")
    assert fsm.active_setup.plan.entry_price == Decimal("80")
    assert fsm.active_setup.plan.stop_loss == Decimal("92")
    assert fsm.active_setup.plan.take_profit == Decimal("56")

    # Pre-fill 1D SIBI [84, 96] forms above entry (80) -> SL shifts to 96, TP recalculates to 80 - 32 = 48
    sibi_1d = _fvg("1D_SIBI_1", "1D", Bias.BEARISH, 4, "84", "96")
    ev = worker.step_mtf("BTCUSDT", _c(4, "90", "91", "78", "79"), new_mtf_fvg=sibi_1d)
    assert [e.event_type for e in ev] == ["SL_ADJUSTED_DAILY_FVG"]
    assert fsm.active_setup.plan.stop_loss == Decimal("96")
    assert fsm.active_setup.plan.take_profit == Decimal("48")

    # Fill at 80 then hit 2R TP at 48
    worker.step_ltf("BTCUSDT", _c(5, "79", "81", "78", "79"), new_ltf_fvg=None)
    ev = worker.step_ltf("BTCUSDT", _c(6, "79", "79", "47", "48"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["CLOSED_TP"]
    ledger.close()


def test_htf_invalidation_and_production_guardrails(tmp_path):
    """Verify HTF invalidation (`EXPIRED_HTF_INVALID`), strict mode vs guardrails, and AWS-only LIVE."""
    # Strict video mode rejects non-default fractal presets
    with pytest.raises(ValueError):
        StrategyConfig(strict_video_mode=True, htf="1W", mtf="4H", ltf="1H")

    # Production guardrails reject SL > max_sl_pct (8%) with CANCELLED_SL_TOO_WIDE
    prod_cfg = StrategyConfig.from_preset("SWING_FRACTAL", max_sl_pct=Decimal("0.08"))
    fsm = MTFChainFSM("BTCUSDT", prod_cfg)
    htf_fvg = _fvg("1W_BISI_1", "1W", Bias.BULLISH, 1, "80", "100")
    fsm.on_htf_bar(_c(2, "101", "102", "90", "101"), candidate_htf_fvg=htf_fvg, erl_price=Decimal("150"))

    # 15% SL distance -> blocked by max_sl_pct=8%
    wide_fvg = _fvg("4H_BISI_WIDE", "4H", Bias.BULLISH, 3, "85", "100")
    ev = fsm.on_mtf_bar(_c(3, "101", "105", "100", "104"), new_mtf_fvg=wide_fvg, account_equity=Decimal("10000"))
    assert [e.event_type for e in ev] == ["CANCELLED_SL_TOO_WIDE"]

    # Valid 4% SL -> pending, then HTF closes below 80 -> EXPIRED_HTF_INVALID
    ok_fvg = _fvg("4H_BISI_OK", "4H", Bias.BULLISH, 4, "96", "100")
    fsm.on_mtf_bar(_c(4, "101", "105", "100", "104"), new_mtf_fvg=ok_fvg, account_equity=Decimal("10000"))
    assert fsm.has_active_setup
    ev = fsm.on_htf_bar(_c(5, "95", "96", "75", "78"))
    assert [e.event_type for e in ev] == ["EXPIRED_HTF_INVALID"]
    assert fsm.context_state is ContextState.IDLE

    # Fail-closed AWS-only LIVE execution guard
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_live.db"), start_async_worker=False)
    old_tag = os.environ.pop("KRONOS_INSTANCE_TAG", None)
    try:
        with pytest.raises(PermissionError):
            OneModelWorker(ledger=ledger, mode="LIVE")
    finally:
        if old_tag is not None:
            os.environ["KRONOS_INSTANCE_TAG"] = old_tag
        ledger.close()


def test_vectorized_fvg_and_swing_detector():
    """Verify vectorized BISI/SIBI FVG detection and opposing ERL swing lookup."""
    df = pd.DataFrame(
        {
            "open": [100, 102, 112, 118, 115, 105],
            "high": [102, 112, 120, 125, 117, 106],
            "low": [99, 101, 110, 114, 108, 95],
            "close": [101, 111, 119, 116, 109, 96],
        }
    )
    fvgs = detect_fvgs(df, timeframe="4H")
    # Bar 2: high[0]=102 < low[2]=110 -> BISI [102, 110]
    # Bar 3: high[1]=112 < low[3]=114 -> BISI [112, 114]
    # Bar 5: low[3]=114 > high[5]=106 -> SIBI [106, 114]
    assert len(fvgs) == 3
    assert fvgs[0].bias is Bias.BULLISH and fvgs[0].bottom == Decimal("102") and fvgs[0].top == Decimal("110")
    assert fvgs[2].bias is Bias.BEARISH and fvgs[2].bottom == Decimal("106") and fvgs[2].top == Decimal("114")

    swings = detect_swings(df, left=1, right=1)
    erl = find_nearest_erl(swings, Bias.BULLISH, Decimal("115"))
    assert erl == Decimal("125")


def test_same_bar_fill_and_sl_stop_out_conservative(tmp_path):
    """Flaw fix: if a single bar fills a limit entry AND crashes through SL, close at SL immediately."""
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_samebar.db"), start_async_worker=False)
    worker = OneModelWorker(ledger=ledger, config=StrategyConfig(strict_video_mode=True))

    htf_fvg = _fvg("1M_BISI_1", "1M", Bias.BULLISH, 1, "90", "100")
    worker.step_htf("BTCUSDT", _c(2, "101", "103", "95", "102"), candidate_htf_fvg=htf_fvg)
    fvg_1d = _fvg("1D_BISI_1", "1D", Bias.BULLISH, 3, "100", "110")
    worker.step_mtf("BTCUSDT", _c(3, "111", "115", "111", "114"), new_mtf_fvg=fvg_1d)

    # Bar crashes from 112 through entry (110) AND SL (100) down to 95
    ev = worker.step_ltf("BTCUSDT", _c(4, "112", "112", "95", "96"), new_ltf_fvg=None)
    assert [e.event_type for e in ev] == ["ORDER_FILLED", "CLOSED_SL"]
    assert not worker.get_fsm("BTCUSDT").has_active_setup
    ledger.flush()
    rows = ledger.query_trades(bot_id="one_model_mtf_fvg")
    assert len(rows) == 1 and rows[0]["outcome"] == "LOSS"
    ledger.close()


def test_darwin_asset_routing_and_daemon_cycle(tmp_path):
    """Verify OneModelWorker pulls EXECUTION_RING assets from Darwin and daemon runs cleanly."""
    from scripts.one_model_worker_daemon import run_cycle, write_status_heartbeat
    from src.quant.darwin.live_arena_daemon import DarwinFileSnapshotRouter

    darwin_file = tmp_path / "darwin_arena_state.json"
    darwin_file.write_text(
        json.dumps(
            {
                "enforcement_active": True,
                "slots": [
                    {"symbol": "AVAXUSDT", "stage": "EXECUTION_RING", "cell_micro": "CELL_A_TREND"},
                    {"symbol": "DOGEUSDT", "stage": "PROBATION", "cell_micro": "CELL_C_TOXIC_CHOP"},
                ],
            }
        ),
        encoding="utf-8",
    )
    ledger = UnifiedLedgerWriter(db_path=str(tmp_path / "utl_darwin.db"), start_async_worker=False)
    router = DarwinFileSnapshotRouter(state_path=str(darwin_file), max_age_sec=3600.0)
    worker = OneModelWorker(ledger=ledger, darwin_router=router)

    # Pulls only EXECUTION_RING assets from Darwin
    assert worker.get_darwin_assets() == ["AVAXUSDT"]

    # Daemon cycle + status heartbeat
    dummy_df = pd.DataFrame(
        {
            "timestamp": ["2026-01-01T00:00:00Z", "2026-01-01T04:00:00Z", "2026-01-01T08:00:00Z"],
            "open": ["10", "11", "13"],
            "high": ["11", "13", "15"],
            "low": ["9", "10", "12"],
            "close": ["10.5", "12.5", "14.5"],
        }
    )
    res = run_cycle(worker, fetcher=lambda sym, tf, limit: dummy_df)
    assert res["symbols"] == ["AVAXUSDT"]
    assert res["errors"] == {}
    status_path = str(tmp_path / "one_model_status.json")
    write_status_heartbeat(status_path, worker, res["symbols"], 1, res["events"])
    status = json.loads((tmp_path / "one_model_status.json").read_text(encoding="utf-8"))
    assert status["bot_id"] == "one_model_mtf_fvg"
    assert status["darwin_symbols"] == ["AVAXUSDT"]
    ledger.close()
