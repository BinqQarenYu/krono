"""
tests/test_darwin_engine.py — Adversarial Math, Logic & Integration Test Suite for Kronos Darwin Core.

Covers:
1. Decimal Zero-Float & Genome Invariants (Lesson #10, AGENTS.md #1).
2. 2D Regime Physics (Stoikov damping, Jump-Diffusion y_t, R_drag <= 0.30 trapdoor, friction-damped Kelly).
3. Asymmetric Hysteresis, Corner-Jump Cooldowns, Zero-Flow Inversion Override & CapitalRecycler hook.
4. Anti-GIGO Two-Tier 50->12 Arena (stale/corrupt/synthetic/seq-gap/35%-outlier, 3-bar persistence,
   WARMING_UP lock, flat-only eviction, +delta_swap hysteresis, 20-bar Cooldown Bench).
5. Binance Stream Guard (Yellow/Red header circuit breaker, 300s batched WS swaps, UNSUB-before-SUB,
   DEMOTE_RING deep-only unsubscribe, atomic rollback on control-frame rate cap).
6. PC-Only MAP-Elites Purged & Embargoed Walk-Forward Evolution (zero leakage proof, sign-safe >10%
   over >=2 folds, QuantFlawAuditor rejection of lookahead/inverted brackets/impossible WR, AWS guard).
7. Multi-Species Habitat Exclusivity & Surgical Hooks across Macro, Apex, Tiger, HVN (NEON air-gapped).
"""

from __future__ import annotations

import datetime
from decimal import Decimal
import os
import pytest

from src.quant.apex_scalper import ApexScalperEngine
from src.quant.capital_recycler import CapitalRecycler, RecyclerDecision
from src.quant.darwin import (
    ArenaConfig,
    AssetStage,
    BinanceStreamGuard,
    BotSpecies,
    DarwinAuditLogger,
    DarwinCellBRegimeFilter,
    DarwinEvolutionEngine,
    DarwinHabitatRouter,
    DarwinMasterConfig,
    DarwinUniverseRotator,
    EvolutionConfig,
    GenomeArchive,
    MarketMicroSnapshot,
    NicheGenome,
    RateLimitZone,
    RegimeCell,
    RegimeConfig,
    RegimeHysteresisStateMachine,
    RegimePlane,
    SimulatedTradeSample,
    StreamGuardConfig,
    build_purged_walk_forward_folds,
    compute_friction_damped_kelly,
    compute_regime_point,
    evaluate_fold_fitness,
    load_darwin_config,
    split_samples_purged,
    verify_zero_leakage,
)
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.engine import HvnAbsorptionEngine
from src.quant.tiger_scanner import TigerUniverseScanner


def _make_snapshot(
    symbol: str = "SOLUSDT",
    ts_ms: int = 10_000,
    price: str = "100.00",
    bid: str = "99.99",
    ask: str = "100.01",
    bid_depth: str = "250000",
    ask_depth: str = "50000",
    turnover: str = "120000000",
    chg_24h: str = "4.5",
    drift: str = "0.015",
    cvd_z: str = "2.6",
    stoikov_bps: str = "1.4",
    atr_pct: str = "0.006",
    base_atr_pct: str = "0.006",
    gross_edge: str = "0.025",
    closes=None,
    seq_id=None,
    is_synthetic: bool = False,
) -> MarketMicroSnapshot:
    return MarketMicroSnapshot(
        symbol=symbol,
        timestamp_ms=ts_ms,
        last_price=Decimal(price),
        best_bid=Decimal(bid),
        best_ask=Decimal(ask),
        bid_depth_usd=Decimal(bid_depth),
        ask_depth_usd=Decimal(ask_depth),
        turnover_24h_usd=Decimal(turnover),
        price_change_24h_pct=Decimal(chg_24h),
        short_drift_pct=Decimal(drift),
        cvd_zscore=Decimal(cvd_z),
        stoikov_skew_bps=Decimal(stoikov_bps),
        atr_pct=Decimal(atr_pct),
        baseline_atr_pct=Decimal(base_atr_pct),
        expected_gross_edge_pct=Decimal(gross_edge),
        recent_closes=[Decimal(str(c)) for c in (closes or [100, 100.2, 100.4, 100.6, 100.8, 101.0])],
        sequence_id=seq_id,
        is_synthetic=is_synthetic,
    )


def _warm_symbol_in_router(
    router: DarwinHabitatRouter,
    symbol: str,
    snap_kwargs: dict,
    plane: RegimePlane = RegimePlane.MICRO,
    base_ts: int = 100_000,
) -> None:
    """Drives a symbol through 3-bar Anti-GIGO persistence -> WARMING_UP -> ACTIVE -> TOP-12 RING."""
    for i in range(4):
        ts = base_ts + i * 1000
        kw = dict(snap_kwargs)
        kw["symbol"] = symbol
        kw["ts_ms"] = ts
        kw["seq_id"] = i + 1
        snap = _make_snapshot(**kw)
        router.ingest_tick(
            snap,
            plane=plane,
            now_ms=ts + 100,
            real_bars_micro=60 if i >= 3 else 10,
            real_bars_macro=130 if i >= 3 else 10,
        )
    router.advance_bar_and_sync_streams(now_sec=400.0, force_flush=True)


# ==============================================================================
# 1. Config & Genome Mathematical Invariants
# ==============================================================================

def test_darwin_spec_loads_strict_decimal_and_excludes_neon():
    cfg = load_darwin_config()
    assert cfg.arena.observation_pool_size == 50
    assert cfg.arena.execution_ring_size == 12
    assert isinstance(cfg.regime.max_r_drag, Decimal)
    assert cfg.regime.max_r_drag == Decimal("0.30")
    assert "NEON" in cfg.excluded_bots
    assert "NVDAUSDT" in cfg.arena.excluded_symbols


def test_genome_rejects_cell_c_bad_hysteresis_and_low_rr():
    with pytest.raises(ValueError):
        NicheGenome("bad_c", BotSpecies.MACRO_STORM, RegimeCell.CELL_C_TOXIC_CHOP)

    with pytest.raises(ValueError):
        # Violates Lesson #10: R:R = 1.2 / 1.0 < 1.50
        NicheGenome(
            "bad_rr",
            BotSpecies.APEX_SCALPER,
            RegimeCell.CELL_A_TREND,
            atr_stop_mult=Decimal("1.00"),
            atr_tp_mult=Decimal("1.20"),
        )

    with pytest.raises(ValueError):
        # tau_x + delta_x_in >= 1.0
        NicheGenome(
            "bad_hyst",
            BotSpecies.STALKING_TIGER,
            RegimeCell.CELL_D_VOL_IMPULSE,
            tau_x=Decimal("0.92"),
            delta_x_in=Decimal("0.10"),
        )


# ==============================================================================
# 2. 2D Regime Physics, Net-of-Friction Law & Friction-Damped Kelly
# ==============================================================================

def test_regime_physics_r_drag_trapdoor_and_synthetic_veto():
    # Thin gross edge (0.40%) -> fees + slippage make R_drag > 0.30 -> hard Cell C trapdoor
    thin_edge = _make_snapshot(gross_edge="0.0040")
    pt = compute_regime_point(thin_edge, RegimePlane.MICRO)
    assert pt.toxic_override is True
    assert "R_DRAG_VIOLATION" in pt.toxic_reason or "EV_NET_BELOW_MIN" in pt.toxic_reason

    # Synthetic feed hard veto (Lesson #55)
    synth = _make_snapshot(is_synthetic=True)
    pt_s = compute_regime_point(synth, RegimePlane.MICRO)
    assert pt_s.toxic_override is True
    assert pt_s.toxic_reason == "SYNTHETIC_FEED_VETO"


def test_stoikov_ask_wall_damping_and_jump_discontinuity_shield():
    clean = _make_snapshot(drift="0.015", stoikov_bps="1.4")
    walled = _make_snapshot(drift="0.015", stoikov_bps="-0.60")
    p_clean = compute_regime_point(clean, RegimePlane.MICRO)
    p_walled = compute_regime_point(walled, RegimePlane.MICRO)
    assert p_walled.x_t < p_clean.x_t

    # Single massive price discontinuity -> Jump Ratio (RV-BPV)/RV spikes -> toxic Cell C
    jump_closes = [100, 100.01, 100.00, 100.01, 100.00, 118.0, 118.01, 118.00]
    jumpy = _make_snapshot(closes=jump_closes)
    p_jump = compute_regime_point(jumpy, RegimePlane.MICRO)
    assert p_jump.jump_ratio >= Decimal("0.55")
    assert p_jump.toxic_override is True
    assert "JUMP_DISCONTINUITY" in p_jump.toxic_reason


def test_friction_damped_kelly_scales_down_and_caps_small_accounts():
    w_calm, not_calm = compute_friction_damped_kelly(
        base_kelly=Decimal("0.20"),
        y_t=Decimal("0.10"),
        jump_ratio=Decimal("0.00"),
        account_equity_usd=Decimal("1000.00"),
    )
    w_high_fric, _ = compute_friction_damped_kelly(
        base_kelly=Decimal("0.20"),
        y_t=Decimal("0.85"),
        jump_ratio=Decimal("0.40"),
        account_equity_usd=Decimal("1000.00"),
    )
    assert w_high_fric < w_calm
    # Small account (<= $2,500) notional strictly capped at $50.00 (QuantFlawAuditor Check #5)
    assert not_calm <= Decimal("50.00")


# ==============================================================================
# 3. Asymmetric Hysteresis, Corner-Jump Cooldown & Zero-Flow Inversion
# ==============================================================================

def test_asymmetric_hysteresis_prevents_boundary_chattering():
    sm = RegimeHysteresisStateMachine(RegimeConfig())
    # tau_x=0.35, dx_in=0.08 (enter high at >=0.43), dx_out=0.06 (release high at <=0.29)
    # tau_y=0.55, dy_in=0.07 (enter high at >=0.62), dy_out=0.05 (release high at <=0.50)

    def mk_pt(x: str, y: str, ts: int, toxic: bool = False):
        from src.quant.darwin.models import RegimePoint
        return RegimePoint(
            symbol="SOLUSDT",
            plane=RegimePlane.MICRO,
            timestamp_ms=ts,
            x_t=Decimal(x),
            y_t=Decimal(y),
            spread_bps=Decimal("2.0"),
            jump_ratio=Decimal("0.05"),
            slippage_pct=Decimal("0.001"),
            total_cost_pct=Decimal("0.002"),
            ev_net_pct=Decimal("0.020"),
            r_drag=Decimal("0.10"),
            toxic_override=toxic,
        )

    # First enter Cell A cleanly (|x|=0.55 >= 0.43, y=0.20 <= 0.50)
    t1 = sm.step(mk_pt("0.55", "0.20", 1000))
    assert t1.curr_cell == RegimeCell.CELL_A_TREND

    # Oscillate inside dead-zone (0.31..0.41) -> MUST STAY in Cell A with zero flips!
    for idx, x_val in enumerate(["0.36", "0.31", "0.40", "0.30", "0.38"], start=2):
        tr = sm.step(mk_pt(x_val, "0.40", idx * 1000))
        assert tr.curr_cell == RegimeCell.CELL_A_TREND
        assert tr.cell_changed is False

    # Cross below release threshold (0.28 <= 0.29) -> transitions cleanly to Cell B
    t_exit = sm.step(mk_pt("0.28", "0.40", 9000))
    assert t_exit.curr_cell == RegimeCell.CELL_B_RANGE
    assert t_exit.cell_changed is True


def test_corner_jump_cooldown_and_zero_flow_inversion_with_capital_recycler():
    sm = RegimeHysteresisStateMachine(RegimeConfig(cooldown_bars_corner_jump=3))
    from src.quant.darwin.models import RegimePoint

    def mk_pt(x: str, y: str, ts: int, toxic: bool = False):
        return RegimePoint(
            symbol="ETHUSDT",
            plane=RegimePlane.MICRO,
            timestamp_ms=ts,
            x_t=Decimal(x),
            y_t=Decimal(y),
            spread_bps=Decimal("2.0"),
            jump_ratio=Decimal("0.05"),
            slippage_pct=Decimal("0.001"),
            total_cost_pct=Decimal("0.002"),
            ev_net_pct=Decimal("0.020"),
            r_drag=Decimal("0.10"),
            toxic_override=toxic,
        )

    # Start in Cell A
    t1 = sm.step(mk_pt("0.60", "0.20", 1000), open_position_side="BUY")
    assert t1.curr_cell == RegimeCell.CELL_A_TREND
    assert t1.zero_flow_inversion is False

    # Diagonal corner jump A -> C while flow flips across 0 (x_t = -0.10)
    t2 = sm.step(mk_pt("-0.10", "0.75", 2000), open_position_side="BUY")
    assert t2.curr_cell == RegimeCell.CELL_C_TOXIC_CHOP
    assert t2.is_corner_jump is True
    assert t2.cooldown_remaining_bars == 3
    assert t2.entries_allowed is False
    assert t2.zero_flow_inversion is True

    # Subsequent adverse tick MUST keep zero_flow_inversion=True while BUY remains open!
    t3 = sm.step(mk_pt("-0.25", "0.20", 3000), open_position_side="BUY")
    assert t3.zero_flow_inversion is True
    # Flat position must NOT trigger zero_flow_inversion
    t4 = sm.step(mk_pt("-0.25", "0.20", 4000), open_position_side=None)
    assert t4.zero_flow_inversion is False

    # Verify CapitalRecycler surgical hook fires MOVE_ON_CVD_INVERSION on zero-flow cross
    recycler = CapitalRecycler()
    now = datetime.datetime(2026, 12, 7, 12, 0, tzinfo=datetime.timezone.utc)
    pos = {
        "position_id": "p1",
        "symbol": "ETHUSDT",
        "side": "BUY",
        "entry_price": "2000.00",
        "stop_loss": "1960.00",
        "take_profit": "2080.00",
        "quantity": "0.02",
        "entry_time_utc": now - datetime.timedelta(minutes=5),
        "strategy_tag": "STRATEGY_3_TIGER",
    }
    res = recycler.evaluate(
        raw_position=pos,
        current_price=Decimal("1998.00"),
        current_time_utc=now,
        darwin_prev_x_t=Decimal("0.40"),
        darwin_x_t=Decimal("-0.05"),
    )
    assert res.decision == RecyclerDecision.MOVE_ON_CVD_INVERSION
    assert res.should_exit is True


# ==============================================================================
# 4. Anti-GIGO Two-Tier Arena, Warmup Lock, Flat-Only Eviction & +delta_swap
# ==============================================================================

def test_anti_gigo_rejections_persistence_warmup_and_flat_only_eviction():
    cfg = ArenaConfig(
        observation_pool_size=2,
        execution_ring_size=1,
        min_persistence_bars=3,
        warmup_bars_micro=5,
        warmup_bars_macro=10,
        k_chop_evict_bars=2,
        cooldown_bench_bars=3,
        swap_hysteresis_delta=Decimal("0.15"),
    )
    rot = DarwinUniverseRotator(cfg, max_sequence_gap=1)

    # Rejections: stale, outlier >35%, sequence gap, excluded NEON TradFi symbol
    ok_stale, r_stale = rot.validate_snapshot(_make_snapshot(ts_ms=1000), now_ms=10_000)
    assert not ok_stale and r_stale == "STALE_TIMESTAMP"

    ok_out, r_out = rot.validate_snapshot(_make_snapshot(chg_24h="42.0", ts_ms=9900), now_ms=10_000)
    assert not ok_out and "OUTLIER_24H_SHOCK" in r_out

    ok_tradfi, r_tf = rot.validate_snapshot(_make_snapshot(symbol="NVDAUSDT", ts_ms=9900), now_ms=10_000)
    assert not ok_tradfi and r_tf == "EXCLUDED_SYMBOL"

    # 3-bar persistence required (1-bar spike does NOT admit)
    for i in range(1, 3):
        snap = _make_snapshot(symbol="SOLUSDT", ts_ms=10_000 + i * 1000, seq_id=i)
        pt = compute_regime_point(snap, RegimePlane.MICRO)
        rot.ingest_observation(snap, pt, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=10_100 + i * 1000)
    assert rot.get_slot("SOLUSDT").stage == AssetStage.PROBATION

    # Sequence gap (seq 2 -> seq 5) resets persistence!
    bad_seq = _make_snapshot(symbol="SOLUSDT", ts_ms=13_000, seq_id=5)
    pt_bad = compute_regime_point(bad_seq, RegimePlane.MICRO)
    ok_seq, r_seq = rot.ingest_observation(bad_seq, pt_bad, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=13_100)
    assert not ok_seq and "ORDERBOOK_SEQUENCE_GAP" in r_seq
    assert rot.get_slot("SOLUSDT").valid_persistence_bars == 0

    # 3 clean sequential ticks -> enters WARMING_UP (trading strictly blocked!)
    for i in range(3, 6):
        snap = _make_snapshot(symbol="SOLUSDT", ts_ms=14_000 + i * 1000, seq_id=i)
        pt = compute_regime_point(snap, RegimePlane.MICRO)
        rot.ingest_observation(snap, pt, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=14_100 + i * 1000, real_bars_micro=2)
    assert rot.get_slot("SOLUSDT").stage == AssetStage.WARMING_UP
    can_t, lock_r = rot.can_trade("SOLUSDT", RegimePlane.MICRO)
    assert not can_t and lock_r == "WARMING_UP_LOCK"

    # Complete warmup -> ACTIVE_ARENA -> advance_bar promotes to EXECUTION_RING
    snap_w = _make_snapshot(symbol="SOLUSDT", ts_ms=25_000, seq_id=6)
    pt_w = compute_regime_point(snap_w, RegimePlane.MICRO)
    rot.ingest_observation(snap_w, pt_w, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=25_100, real_bars_micro=6)
    rot.advance_bar()
    assert rot.get_slot("SOLUSDT").stage == AssetStage.EXECUTION_RING
    assert rot.can_trade("SOLUSDT", RegimePlane.MICRO)[0] is True
    # Macro warmup still incomplete (0 < 10) -> Macro blocked!
    assert rot.can_trade("SOLUSDT", RegimePlane.MACRO, require_execution_ring=False)[0] is False

    # Flat-only eviction protection: open position blocks Cell-C chop eviction!
    rot.set_open_position("SOLUSDT", True)
    for step in range(3):
        s_chop = _make_snapshot(symbol="SOLUSDT", ts_ms=30_000 + step * 1000, seq_id=7 + step, gross_edge="0.002")
        p_chop = compute_regime_point(s_chop, RegimePlane.MICRO)
        rot.ingest_observation(s_chop, p_chop, RegimeCell.CELL_C_TOXIC_CHOP, RegimePlane.MICRO, now_ms=30_100 + step * 1000)
    assert rot.get_slot("SOLUSDT").stage == AssetStage.EXECUTION_RING

    # Close position -> next chop bar evicts immediately to COOLDOWN_BENCH
    rot.set_open_position("SOLUSDT", False)
    s_chop2 = _make_snapshot(symbol="SOLUSDT", ts_ms=35_000, seq_id=10, gross_edge="0.002")
    p_chop2 = compute_regime_point(s_chop2, RegimePlane.MICRO)
    rot.ingest_observation(s_chop2, p_chop2, RegimeCell.CELL_C_TOXIC_CHOP, RegimePlane.MICRO, now_ms=35_100)
    assert rot.get_slot("SOLUSDT").stage == AssetStage.COOLDOWN_BENCH
    assert rot.get_slot("SOLUSDT").cooldown_remaining_bars == 3

    # Advance 3 bars -> returns to PROBATION and cleanly accepts a reconnected fresh sequence (seq_id=1)
    for _ in range(3):
        rot.advance_bar()
    assert rot.get_slot("SOLUSDT").stage == AssetStage.PROBATION
    reconn_snap = _make_snapshot(symbol="SOLUSDT", ts_ms=50_000, seq_id=1)
    ok_reconn, r_reconn = rot.validate_snapshot(reconn_snap, now_ms=50_100, plane=RegimePlane.MICRO)
    assert ok_reconn, f"Post-cooldown re-admission should accept fresh seq_id, got {r_reconn}"


def test_swap_hysteresis_margin_prevents_slot_thrashing():
    cfg = ArenaConfig(
        observation_pool_size=2,
        execution_ring_size=1,
        min_persistence_bars=2,
        warmup_bars_micro=2,
        swap_hysteresis_delta=Decimal("0.30"),
    )
    rot = DarwinUniverseRotator(cfg)

    # Fill 2 slots with moderate-edge assets (gross_edge=0.020)
    for sym in ("BTCUSDT", "ETHUSDT"):
        for i in range(1, 4):
            s = _make_snapshot(symbol=sym, ts_ms=10_000 + i * 1000, seq_id=i, gross_edge="0.020")
            p = compute_regime_point(s, RegimePlane.MICRO)
            rot.ingest_observation(s, p, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=10_100 + i * 1000, real_bars_micro=5)

    assert len(rot.active_arena_symbols()) == 2

    # Weak challenger (barely better, < +0.30 margin) MUST NOT evict incumbents
    for i in range(1, 4):
        s = _make_snapshot(symbol="ADAUSDT", ts_ms=20_000 + i * 1000, seq_id=i, gross_edge="0.021")
        p = compute_regime_point(s, RegimePlane.MICRO)
        rot.ingest_observation(s, p, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=20_100 + i * 1000)
    assert rot.get_slot("ADAUSDT").stage == AssetStage.PROBATION

    # Dominant challenger (much higher edge, beats weakest by >= +0.30) swaps in cleanly!
    for i in range(1, 4):
        s = _make_snapshot(symbol="SOLUSDT", ts_ms=30_000 + i * 1000, seq_id=i, gross_edge="0.055")
        p = compute_regime_point(s, RegimePlane.MICRO)
        rot.ingest_observation(s, p, RegimeCell.CELL_A_TREND, RegimePlane.MICRO, now_ms=30_100 + i * 1000)
    assert rot.get_slot("SOLUSDT").stage == AssetStage.WARMING_UP


# ==============================================================================
# 5. Binance Stream Guard: Rate-Limit Breaker & Batched WS Frames
# ==============================================================================

def test_stream_guard_yellow_red_zones_and_batched_ws_ordering():
    guard = BinanceStreamGuard(
        StreamGuardConfig(
            weight_cap_1m=2400,
            swap_batch_interval_seconds=300,
            max_swaps_per_batch=5,
            max_ws_control_frames_per_sec=4,
        ),
        initial_time_sec=0.0,
    )

    # GREEN -> YELLOW (>=1200) -> RED (>=1800)
    assert guard.update_weight_from_headers({"X-MBX-USED-WEIGHT-1M": "1200"}) == RateLimitZone.YELLOW
    r1, _ = guard.allow_rest_request(40, is_order_critical=False)
    r2, _ = guard.allow_rest_request(40, is_order_critical=False)
    assert (r1, r2) == (False, True)  # 1-in-2 throttle in YELLOW
    assert guard.allow_rest_request(5, is_order_critical=True)[0] is True

    assert guard.update_weight_from_headers({"X-MBX-USED-WEIGHT-1M": "1850"}) == RateLimitZone.RED
    assert guard.allow_rest_request(40, is_order_critical=False)[0] is False  # Frozen!
    assert guard.allow_rest_request(5, is_order_critical=True)[0] is True     # Orders still pass!

    # Batched WS swaps: timer blocks early flush (<300s)
    guard.queue_admit("SOLUSDT", deep_execution_ring=True)
    assert guard.flush_swap_batch(now_sec=100.0) == []
    frames_1 = guard.flush_swap_batch(now_sec=301.0)
    assert len(frames_1) == 1 and frames_1[0].method == "SUBSCRIBE"
    assert len(guard.active_streams) == 5  # !ticker@arr + 4 deep streams

    # DEMOTE_RING must unsubscribe ONLY @depth5@100ms & @aggTrade, keeping base 2 streams
    guard.queue_demote_ring("SOLUSDT")
    guard.queue_admit("ETHUSDT", deep_execution_ring=True)
    frames_2 = guard.flush_swap_batch(now_sec=602.0)
    assert [f.method for f in frames_2] == ["UNSUBSCRIBE", "SUBSCRIBE"]  # UNSUB strictly before SUB
    assert "solusdt@depth5@100ms" in frames_2[0].params
    assert "solusdt@bookTicker" in guard.active_streams
    assert "solusdt@depth5@100ms" not in guard.active_streams
    assert "ethusdt@depth5@100ms" in guard.active_streams


# ==============================================================================
# 6. MAP-Elites Purged & Embargoed Walk-Forward Evolution & Flaw Audits
# ==============================================================================

def _build_realistic_trades(
    val_start: int,
    val_end: int,
    win_ret: str,
    loss_ret: str,
    win_pattern=(1, 1, 0, 1, 0),  # 60% WR -> realistic, passes QuantFlawAuditor <=78%
) -> list:
    trades = []
    idx = val_start
    k = 0
    while idx + 2 <= val_end and len(trades) < 20:
        is_win = win_pattern[k % len(win_pattern)] == 1
        ret = Decimal(win_ret) if is_win else Decimal(loss_ret)
        entry = Decimal("100.00")
        exit_px = (entry * (Decimal("1") + ret)).quantize(Decimal("0.01"))
        trades.append(
            SimulatedTradeSample(
                symbol="SOLUSDT",
                side="BUY",
                entry_bar_idx=idx,
                exit_bar_idx=idx + 2,
                entry_price=entry,
                stop_loss=Decimal("98.00"),
                take_profit=Decimal("104.00"),
                exit_price=exit_px,
                net_return_pct=ret,
                notional_usd=Decimal("50.00"),
            )
        )
        idx += 3
        k += 1
    return trades


def test_purged_walk_forward_zero_leakage_and_promotion_gate(tmp_path):
    folds = build_purged_walk_forward_folds(total_bars=320, n_folds=3, purge_bars=6, embargo_bars=6)
    assert len(folds) == 3

    # Verify overlapping trade inside purge gap is stripped
    f0 = folds[0]
    leaky_train = SimulatedTradeSample(
        "SOLUSDT", "BUY", f0.train_bar_end - 2, f0.val_bar_start - 2,
        Decimal("100"), Decimal("98"), Decimal("104"), Decimal("102"), Decimal("0.015"),
    )
    clean_train = SimulatedTradeSample(
        "SOLUSDT", "BUY", 10, 15,
        Decimal("100"), Decimal("98"), Decimal("104"), Decimal("102"), Decimal("0.015"),
    )
    val_trades = _build_realistic_trades(f0.val_bar_start, f0.val_bar_end, "0.022", "-0.010")
    tr, va = split_samples_purged([clean_train, leaky_train] + val_trades, f0)
    assert leaky_train not in tr
    assert clean_train in tr
    assert verify_zero_leakage(tr, va, f0.purge_bars, f0.embargo_bars) is True
    # Explicitly prove verify_zero_leakage catches raw unpurged overlap!
    assert verify_zero_leakage([leaky_train], va, f0.purge_bars, f0.embargo_bars) is False

    # Promotion gate: shadow beats incumbent by >10% across >=2 consecutive folds -> PROMOTED
    archive_file = str(tmp_path / "darwin_genomes.json")
    archive = GenomeArchive(archive_path=archive_file)
    evo = DarwinEvolutionEngine(archive, EvolutionConfig(min_trades_per_fold=15))
    parent = archive.get_champion(BotSpecies.MACRO_STORM, RegimeCell.CELL_A_TREND)
    shadow = evo.mutate_genome(parent, "mutant_alpha_1", seed=42)

    def eval_fn(genome, fold):
        if genome.genome_id == shadow.genome_id:
            return _build_realistic_trades(fold.val_bar_start, fold.val_bar_end, "0.026", "-0.009"), Decimal("0.05")
        return _build_realistic_trades(fold.val_bar_start, fold.val_bar_end, "0.016", "-0.010"), Decimal("0.10")

    decision = evo.evaluate_and_promote(shadow, folds, eval_fn)
    assert decision.promoted is True
    assert decision.consecutive_beats >= 2
    assert archive.get_champion(BotSpecies.MACRO_STORM, RegimeCell.CELL_A_TREND).genome_id == "mutant_alpha_1"

    # Verify atomic persistence reload
    reloaded = GenomeArchive.load(archive_file)
    assert reloaded.get_champion(BotSpecies.MACRO_STORM, RegimeCell.CELL_A_TREND).genome_id == "mutant_alpha_1"


def test_evolution_blocks_impossible_wr_inverted_brackets_negative_sign_bug_and_aws(monkeypatch):
    archive = GenomeArchive()
    evo = DarwinEvolutionEngine(archive, EvolutionConfig(min_trades_per_fold=15))
    folds = build_purged_walk_forward_folds(total_bars=320, n_folds=2, purge_bars=6, embargo_bars=6)
    parent = archive.get_champion(BotSpecies.APEX_SCALPER, RegimeCell.CELL_A_TREND)
    shadow = evo.mutate_genome(parent, "cheater_mutant", seed=7)

    # 1. Impossible 95% Win Rate over 20 trades -> MUST be rejected by QuantFlawAuditor!
    def eval_impossible_wr(genome, fold):
        if genome.genome_id == shadow.genome_id:
            return _build_realistic_trades(
                fold.val_bar_start, fold.val_bar_end, "0.020", "-0.010", win_pattern=(1,) * 19 + (0,)
            ), Decimal("0.02")
        return _build_realistic_trades(fold.val_bar_start, fold.val_bar_end, "0.014", "-0.010"), Decimal("0.05")

    dec_wr = evo.evaluate_and_promote(shadow, folds, eval_impossible_wr)
    assert dec_wr.promoted is False
    assert "AUDITOR" in dec_wr.reason

    # 2. Inverted bracket geometry -> MUST be disqualified!
    bad_bracket = _build_realistic_trades(folds[0].val_bar_start, folds[0].val_bar_end, "0.020", "-0.010")
    bad_bracket[0] = SimulatedTradeSample(
        "SOLUSDT", "BUY", folds[0].val_bar_start, folds[0].val_bar_start + 2,
        Decimal("100"), Decimal("105"), Decimal("95"), Decimal("102"), Decimal("0.02"),  # Inverted!
    )
    rep_inv = evaluate_fold_fitness("inv", bad_bracket, Decimal("0.05"), EvolutionConfig(min_trades_per_fold=15))
    assert rep_inv.auditor_valid is False
    assert "FLAW_INVERTED_BRACKET" in rep_inv.disqualified_reason

    # 3. Negative incumbent sign-bug test: losing shadow (-0.012) MUST NEVER beat worse incumbent (-0.020)!
    def eval_both_losing(genome, fold):
        if genome.genome_id == shadow.genome_id:
            return _build_realistic_trades(fold.val_bar_start, fold.val_bar_end, "0.005", "-0.018"), Decimal("0.05")
        return _build_realistic_trades(fold.val_bar_start, fold.val_bar_end, "0.003", "-0.025"), Decimal("0.05")

    dec_neg = evo.evaluate_and_promote(shadow, folds, eval_both_losing)
    assert dec_neg.promoted is False

    # 4. Lookahead bias (exit_bar_idx < entry_bar_idx) fails loudly in split_samples_purged!
    lookahead_trade = SimulatedTradeSample(
        "SOLUSDT", "BUY", folds[0].val_bar_start + 5, folds[0].val_bar_start + 2,
        Decimal("100"), Decimal("98"), Decimal("104"), Decimal("102"), Decimal("0.02"),
    )
    with pytest.raises(ValueError, match="LOOKAHEAD_BIAS"):
        split_samples_purged([lookahead_trade], folds[0])

    # 5. AWS EC2 guard (Lesson #23)
    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "AWS")
    with pytest.raises(RuntimeError, match="AWS EC2"):
        evo.evaluate_and_promote(shadow, folds, eval_both_losing)


# ==============================================================================
# 7. Multi-Species Habitat Exclusivity & Non-NEON Bot Hooks (NEON Air-Gapped)
# ==============================================================================

def test_multi_species_habitat_exclusivity_and_neon_isolation():
    router = DarwinHabitatRouter()

    # Cell B (Clean Range): low |x_t|, low y_t, clean EV_net -> ONLY HVN_ABSORPTION approved!
    _warm_symbol_in_router(
        router,
        "ADAUSDT",
        dict(
            bid_depth="120000", ask_depth="110000", drift="0.001", cvd_z="0.2",
            stoikov_bps="0.05", atr_pct="0.004", base_atr_pct="0.006", gross_edge="0.020",
        ),
        plane=RegimePlane.MICRO,
    )
    assert router.evaluate_habitat("ADAUSDT", BotSpecies.HVN_ABSORPTION).approved is True
    assert router.evaluate_habitat("ADAUSDT", BotSpecies.STALKING_TIGER).approved is False
    assert router.evaluate_habitat("ADAUSDT", BotSpecies.APEX_SCALPER).approved is False

    # Wire DarwinCellBRegimeFilter into HvnAbsorptionEngine
    hvn_filter = DarwinCellBRegimeFilter(router, "ADAUSDT")
    hvn_engine = HvnAbsorptionEngine(
        config=HvnAbsorptionConfig(symbol="ADAUSDT", enable_regime_filter=True),
        regime_filter=hvn_filter,
    )
    allowed_b, _ = hvn_engine.regime_filter.allow_mean_reversion(Decimal("0.5"), Decimal("0.002"), Decimal("0.001"))
    assert allowed_b is True

    # Cell A (Clean Trend): high |x_t|, low y_t -> Macro & Apex APPROVED; HVN AUTO-DISARMED!
    _warm_symbol_in_router(
        router,
        "SOLUSDT",
        dict(
            bid_depth="300000", ask_depth="40000", drift="0.015", cvd_z="2.8",
            stoikov_bps="1.5", atr_pct="0.006", base_atr_pct="0.006", gross_edge="0.025",
        ),
        plane=RegimePlane.MICRO,
    )
    _warm_symbol_in_router(
        router,
        "SOLUSDT",
        dict(
            bid_depth="300000", ask_depth="40000", drift="0.015", cvd_z="2.8",
            stoikov_bps="1.5", atr_pct="0.006", base_atr_pct="0.006", gross_edge="0.025",
        ),
        plane=RegimePlane.MACRO,
        base_ts=200_000,
    )
    assert router.evaluate_habitat("SOLUSDT", BotSpecies.MACRO_STORM, proposed_side="BUY").approved is True
    assert router.evaluate_habitat("SOLUSDT", BotSpecies.APEX_SCALPER, proposed_side="BUY").approved is True
    assert router.evaluate_habitat("SOLUSDT", BotSpecies.HVN_ABSORPTION).approved is False

    # Direction conflict: SELL inside bullish Cell A (x_t > 0) is BLOCKED!
    assert router.evaluate_habitat("SOLUSDT", BotSpecies.MACRO_STORM, proposed_side="SELL").approved is False

    # BTC Macro Tide dump (-0.50% 1m) vetoes altcoin BUY on Micro Plane (Lesson #29)
    router.update_btc_macro_tide(Decimal("-0.0050"))
    tide_dec = router.evaluate_habitat("SOLUSDT", BotSpecies.APEX_SCALPER, proposed_side="BUY")
    assert tide_dec.approved is False
    assert "BTC_MACRO_TIDE_VETO" in tide_dec.reason
    router.update_btc_macro_tide(Decimal("0.0010"))

    # NEON hard air-gap check
    with pytest.raises(ValueError, match="NEON"):
        router.evaluate_habitat("BTCUSDT", "NEON")  # type: ignore[arg-type]

    # Surgical hooks on ApexScalperEngine & TigerUniverseScanner block non-habitat/unwarmed symbols
    apex = ApexScalperEngine(darwin_router=router)
    klines = [
        {"open": Decimal("100"), "high": Decimal("101"), "low": Decimal("99"), "close": Decimal("100.5"), "volume": Decimal("100"), "quote_volume": Decimal("10000")}
        for _ in range(15)
    ]
    assert apex.evaluate_microstructure_candidate(
        symbol="ADAUSDT",  # Cell B -> Apex must veto!
        current_price=Decimal("100"),
        best_bid=Decimal("99.99"),
        best_ask=Decimal("100.01"),
        order_book_imbalance=Decimal("0.60"),
        recent_klines=klines,
    ) is None

    def mock_tiger_fetch():
        return (
            [
                {"symbol": "SOLUSDT", "quoteVolume": "200000000", "highPrice": "105", "lowPrice": "95", "lastPrice": "100", "priceChangePercent": "5.0"},
                {"symbol": "ADAUSDT", "quoteVolume": "200000000", "highPrice": "1.10", "lowPrice": "0.90", "lastPrice": "1.00", "priceChangePercent": "5.0"},
            ],
            {"x-mbx-used-weight-1m": "40"},
        )

    scanner = TigerUniverseScanner(fetcher_func=mock_tiger_fetch, darwin_router=router)
    _, top_prey = scanner.run_sieve()
    prey_syms = [p.symbol for p in top_prey]
    assert "SOLUSDT" in prey_syms
    assert "ADAUSDT" not in prey_syms  # Cell B excluded from Tiger!


# ==============================================================================
# 8. Live Darwin Daemon, /darwin-arena Blueprint & ALPHA Brain Alignment
# ==============================================================================

def test_live_darwin_daemon_blueprint_file_router_and_alpha_alignment(tmp_path):
    from flask import Flask
    import os
    from src.quant.darwin import (
        DarwinFileSnapshotRouter,
        DarwinLiveArenaDaemon,
    )
    from webui.darwin_blueprint import create_darwin_blueprint
    from webui.alpha_blueprint import AlphaDashboardRuntime, create_alpha_blueprint
    from src.quant.alpha import AIRouterConfig, AlphaAIRouter

    snap_file = str(tmp_path / "darwin_arena_state.json")
    daemon = DarwinLiveArenaDaemon(state_path=snap_file, enforcement_mode="ADVISORY")

    # Simulate 60 consecutive !ticker@arr WS frames for BTCUSDT & SOLUSDT
    base_ms = 1_700_000_000_000
    for i in range(60):
        ts = base_ms + i * 2000
        tickers = [
            {"s": "BTCUSDT", "c": str(60000 + i * 5), "h": "61500", "l": "59000", "P": "3.2", "q": "15000000000"},
            {"s": "SOLUSDT", "c": str(100 + i * 0.08), "h": "106", "l": "96", "P": "6.5", "q": "4000000000"},
            {"s": "NVDAUSDT", "c": "130", "h": "132", "l": "128", "P": "1.5", "q": "900000000"},  # NEON TradFi excluded
        ]
        ing = daemon.ingest_ticker_array(tickers, now_ms=ts)
        assert ing >= 2

    # BTCUSDT must have exact 60 points (no double-append bug!)
    assert len(daemon._price_history["BTCUSDT"]) == 60
    assert "NVDAUSDT" not in daemon.router.rotator.slots

    daemon.advance_bar_now()
    assert len(daemon.router.rotator.execution_ring_symbols()) >= 1

    # Flask test client for BOTH /darwin-arena and aligned /alpha-brain
    ai_router = AlphaAIRouter(
        config=AIRouterConfig(gemini_api_key="", ollama_model="qwen3:4b"),
        ollama_caller=lambda p, _m: f"Aligned reply (has darwin={('darwin_cells' in p)})",
    )
    alpha_rt = AlphaDashboardRuntime(ai_router=ai_router, darwin_daemon=daemon, auto_start_worker=False)
    app = Flask(
        __name__,
        template_folder=os.path.abspath("webui/templates"),
        static_folder=os.path.abspath("webui/static"),
    )
    app.register_blueprint(create_darwin_blueprint(daemon=daemon, auto_start_ws=False))
    app.register_blueprint(create_alpha_blueprint(runtime=alpha_rt, auto_start_worker=False))
    client = app.test_client()

    r_dw_html = client.get("/darwin-arena")
    assert r_dw_html.status_code == 200
    assert "NEON LIVE AIR-GAPPED" in r_dw_html.get_data(as_text=True)

    r_dw_state = client.get("/api/darwin/state")
    assert r_dw_state.status_code == 200
    dw_json = r_dw_state.get_json()
    assert dw_json["funnel"]["execution_ring_count"] >= 1
    assert dw_json["bot_routing"]["NEON_LIVE"]["isolated"] is True

    # Switch to ENFORCE mode -> cross-process DarwinFileSnapshotRouter reflects enforcement!
    r_mode = client.post("/api/darwin/control/mode", json={"mode": "ENFORCE"})
    assert r_mode.status_code == 200 and r_mode.get_json()["enforcement_active"] is True
    file_router = DarwinFileSnapshotRouter(snap_file)
    assert file_router.evaluate_habitat("UNKNOWNCOINUSDT", BotSpecies.STALKING_TIGER).approved is False

    # ALPHA Brain receives live Darwin alignment in /api/alpha/state and Ask ALPHA
    r_al_state = client.get("/api/alpha/state")
    assert r_al_state.status_code == 200
    al_json = r_al_state.get_json()
    assert al_json["darwin_alignment"]["execution_ring_count"] >= 1
    assert al_json["darwin_alignment"]["enforcement_mode"] == "ENFORCE"

    r_ask = client.post("/api/alpha/ask", json={"question": "What is Darwin seeing?", "provider": "OLLAMA"})
    assert r_ask.status_code == 200
    assert "has darwin=True" in r_ask.get_json()["message"]["body"]


def test_darwin_live_book_ticker_batch_ingestion(tmp_path):
    """Verifies zero-REST-weight !bookTicker batch ingestion, TradFi exclusion (Lesson #56), and BTC 1m tide."""
    from src.quant.darwin.live_arena_daemon import DarwinLiveArenaDaemon

    snap_file = str(tmp_path / "darwin_book_state.json")
    daemon = DarwinLiveArenaDaemon(state_path=snap_file, enforcement_mode="ADVISORY")

    base_ms = 1_796_675_000_000
    for i in range(60):
        btc_b = Decimal("68000.0") + Decimal(i) * Decimal("5.0")
        eth_b = Decimal("3100.0") + Decimal(i) * Decimal("1.2")
        batch = {
            "BTCUSDT": {"s": "BTCUSDT", "b": str(btc_b), "B": "8.0", "a": str(btc_b + Decimal("0.1")), "A": "2.0", "u": 100 + i},
            "ETHUSDT": {"s": "ETHUSDT", "b": str(eth_b), "B": "40.0", "a": str(eth_b + Decimal("0.1")), "A": "10.0", "u": 200 + i},
            "SOXLUSDT": {"s": "SOXLUSDT", "b": "30.00", "B": "5000", "a": "30.01", "A": "5000", "u": 300 + i},
            "XAUUSDT": {"s": "XAUUSDT", "b": "2700.0", "B": "100", "a": "2700.1", "A": "100", "u": 400 + i},
            "DUSTUSDT": {"s": "DUSTUSDT", "b": "0.10", "B": "100", "a": "0.101", "A": "100", "u": 500 + i},
        }
        ing = daemon.ingest_book_ticker_batch(batch, now_ms=base_ms + i * 2000)
        assert ing == 2  # Only BTCUSDT & ETHUSDT qualify; TradFi & low-depth dust rejected

    assert "SOXLUSDT" not in daemon.router.rotator.slots
    assert "XAUUSDT" not in daemon.router.rotator.slots
    assert "DUSTUSDT" not in daemon.router.rotator.slots
    assert daemon.router.btc_1m_return_pct > Decimal("0")
    daemon.advance_bar_now()
    assert len(daemon.router.rotator.execution_ring_symbols()) >= 1
    assert os.path.exists(snap_file)


def test_darwin_verified_crypto_allowlist_blocks_all_tradfi_and_unknown_tickers(tmp_path):
    """Anti-GIGO: Unknown or TradFi/ETF perps (KORU, CRCL, SOXS, NEWSTOCK) are hard-rejected by allowlist."""
    from src.quant.darwin.live_arena_daemon import DarwinLiveArenaDaemon

    daemon = DarwinLiveArenaDaemon(state_path=str(tmp_path / "allowlist.json"), enforcement_mode="ADVISORY")
    assert daemon.cfg.arena.enforce_verified_crypto_allowlist is True
    base_ms = 1_796_676_000_000
    batch = {
        "BTCUSDT": {"s": "BTCUSDT", "b": "68000.0", "B": "10.0", "a": "68000.1", "A": "10.0", "u": 1},
        "KORUUSDT": {"s": "KORUUSDT", "b": "50.0", "B": "5000", "a": "50.01", "A": "5000", "u": 2},
        "CRCLUSDT": {"s": "CRCLUSDT", "b": "80.0", "B": "5000", "a": "80.01", "A": "5000", "u": 3},
        "SOXSUSDT": {"s": "SOXSUSDT", "b": "20.0", "B": "5000", "a": "20.01", "A": "5000", "u": 4},
        "NEWSTOCKUSDT": {"s": "NEWSTOCKUSDT", "b": "100.0", "B": "5000", "a": "100.01", "A": "5000", "u": 5},
    }
    ing = daemon.ingest_book_ticker_batch(batch, now_ms=base_ms)
    assert ing == 1
    assert "BTCUSDT" in daemon.router.rotator.slots
    for bad in ("KORUUSDT", "CRCLUSDT", "SOXSUSDT", "NEWSTOCKUSDT"):
        assert bad not in daemon.router.rotator.slots
    # Live 18D state snapshot works for BTCUSDT and returns None for missing/rejected symbols
    st = daemon.get_live_state_vector("BTCUSDT")
    assert st is not None and len(st["state_vector"]) == 18
    assert daemon.get_live_state_vector("KORUUSDT") is None
