"""
tests/test_alpha_agent.py — Acceptance & Adversarial Math/Logic Test Suite for Agent ALPHA.

Covers:
1. Pessimistic Paper Broker: L2 depth walking + tail penalty, 50-250ms adverse latency drift,
   strict limit fill-through, and continuous Paper-vs-Live Parity drift detection.
2. Fleet Experience Replay Buffer: 30 simultaneous correlated losses -> 1 MarketEpisodeCluster,
   provenance weighting (LIVE=4x, REALISTIC_PAPER=1x, GHOST=0.5x, LEGACY=0 quarantined), niche isolation.
3. Immutable Safety Wrapper: drawdown kill-switch, spread/R_drag/Cell-C/RED-rate-limit vetoes,
   defensive exits always allowed, $50 small-account cap, NEON air-gap, AWS live guard.
4. Brain A Policy+Value Net & PC-Only Self-Play ELO Arena: training, checkpoint hygiene,
   purged OOS Challenger rejection (overfit, 1.5x stress fail, anti-paralysis, QuantFlawAuditor),
   anti-ELO-farming guard, valid promotion -> ALPHA_Gen_2, Quarantine, Rollback, AWS training block.
5. Brain B Hybrid AI Router: Ollama qwen3:4b 24/7 telemetry, Gemini 429 -> fallback -> Ollama failover,
   RPM/RPD quota budget, proactive milestone & parity drift messaging, Ask ALPHA.
6. Dedicated #alpha-brain Flask Blueprint 4-Quadrant Dashboard endpoints.
"""

from __future__ import annotations

from decimal import Decimal
from flask import Flask
import os
import pytest

from src.quant.darwin.evolution_engine import build_purged_walk_forward_folds
from src.quant.darwin.models import RateLimitZone, RegimeCell, RegimePlane
from src.quant.darwin.stream_guard import BinanceStreamGuard
from src.quant.alpha import (
    AIRouterConfig,
    AlphaAIRouter,
    AlphaAction,
    AlphaImmutableSafetyWrapper,
    AlphaPolicyValueNet,
    AlphaReplayBuffer,
    AlphaSelfPlayArena,
    AlphaStateTensor,
    ArenaJudgeConfig,
    FleetTradeRecord,
    GenerationStatus,
    MessageCategory,
    OrderBookLevel,
    PaperBrokerConfig,
    ProviderRateLimitError,
    RealisticPaperBroker,
    TradeProvenance,
)
from webui.alpha_blueprint import AlphaDashboardRuntime, create_alpha_blueprint


def _sample_state(symbol: str = "SOLUSDT", cell: RegimeCell = RegimeCell.CELL_A_TREND) -> AlphaStateTensor:
    return AlphaStateTensor(
        symbol=symbol,
        timestamp_ms=1_700_000_000_000,
        plane=RegimePlane.MICRO,
        liquidity_tier="TIER1_MAJOR",
        obi=0.45,
        cvd_z_tanh=0.60,
        stoikov_skew_tanh=0.35,
        atr_ratio_norm=0.40,
        jump_ratio=0.10,
        spread_bps_norm=0.12,
        depth_thinness=0.15,
        x_t=0.58,
        y_t=0.22,
        cell=cell,
        pos_direction=0.0,
        unrealized_pnl_atr=0.0,
        bars_held_norm=0.0,
        r_drag_norm=0.14,
        btc_tide_1m_tanh=0.20,
    )


def _make_fleet_record(
    record_id: str,
    symbol: str = "SOLUSDT",
    basket: str = "BTC_BETA",
    provenance: TradeProvenance = TradeProvenance.REALISTIC_PAPER,
    archetype: str = "TREND",
    cell: RegimeCell = RegimeCell.CELL_A_TREND,
    tier: str = "TIER1_MAJOR",
    entry_bar: int = 10,
    exit_bar: int = 12,
    entry_ts_ms: int = 1_700_000_000_000,
    net_ret: str = "0.0150",
    slip: str = "0.0008",
    fee: str = "0.0010",
    action: AlphaAction = AlphaAction.ENTER_LONG,
) -> FleetTradeRecord:
    entry = Decimal("100.00")
    ret_d = Decimal(net_ret)
    exit_px = (entry * (Decimal("1") + ret_d)).quantize(Decimal("0.01"))
    return FleetTradeRecord(
        record_id=record_id,
        bot_id="MACRO_STORM",
        symbol=symbol,
        basket=basket,
        provenance=provenance,
        strategy_archetype=archetype,
        regime_cell=cell,
        liquidity_tier=tier,
        entry_bar_idx=entry_bar,
        exit_bar_idx=exit_bar,
        entry_ts_ms=entry_ts_ms,
        exit_ts_ms=entry_ts_ms + 120_000,
        side="BUY",
        action_taken=action,
        entry_price=entry,
        exit_price=exit_px,
        stop_loss=Decimal("98.00"),
        take_profit=Decimal("104.00"),
        notional_usd=Decimal("50.00"),
        expected_slippage_pct=Decimal("0.0008"),
        realized_slippage_pct=Decimal(slip),
        fee_pct=Decimal(fee),
        net_return_pct=ret_d,
        state_vector=_sample_state(symbol=symbol, cell=cell).to_vector(),
    )


# ==============================================================================
# 1. Pessimistic Paper Broker & Paper-vs-Live Parity
# ==============================================================================

def test_pessimistic_paper_broker_depth_walk_latency_limit_and_parity():
    broker = RealisticPaperBroker(PaperBrokerConfig(default_latency_ms=150))
    asks = [
        OrderBookLevel(Decimal("100.01"), Decimal("10")),
        OrderBookLevel(Decimal("100.05"), Decimal("10")),
    ]
    # Order qty=30 exceeds L2 depth (20) -> must walk levels + penalize tail + adverse latency/slippage
    fill = broker.simulate_market_fill(
        symbol="SOLUSDT",
        side="BUY",
        quantity=Decimal("30"),
        book_levels=asks,
        best_bid=Decimal("99.99"),
        best_ask=Decimal("100.01"),
        adv_24h_usd=Decimal("80000000"),
        sigma_1m=Decimal("0.0025"),
        momentum_rate_per_sec=Decimal("0.0020"),
        y_t=Decimal("0.35"),
        latency_ms=200,
    )
    assert fill.filled is True
    assert fill.walk_vwap_price > Decimal("100.01")
    assert fill.fill_price > fill.walk_vwap_price
    assert fill.latency_drift_pct > Decimal("0")

    # Even with opposing momentum (-0.005/s), latency drift is NEVER favorable (<0)
    fill_opp = broker.simulate_market_fill(
        symbol="SOLUSDT", side="BUY", quantity=Decimal("5"), book_levels=asks,
        best_bid=Decimal("99.99"), best_ask=Decimal("100.01"),
        adv_24h_usd=Decimal("80000000"), sigma_1m=Decimal("0.0025"),
        momentum_rate_per_sec=Decimal("-0.0050"), latency_ms=150,
    )
    assert fill_opp.latency_drift_pct >= Decimal("0")
    assert fill_opp.fill_price > Decimal("100.01")

    # Strict Limit Order Fill-Through: exact touch (low == limit) without queue volume MUST NOT fill
    no_fill_touch = broker.simulate_limit_fill(
        side="BUY", limit_price=Decimal("100.00"), order_qty=Decimal("5"),
        order_ts_ms=1000, next_bar_ts_ms=2000, next_bar_low=Decimal("100.00"),
        next_bar_high=Decimal("101.00"), tick_size=Decimal("0.01"),
    )
    assert no_fill_touch.filled is False

    # Same-bar timestamp MUST be rejected (causality)
    no_fill_causal = broker.simulate_limit_fill(
        side="BUY", limit_price=Decimal("100.00"), order_qty=Decimal("5"),
        order_ts_ms=2000, next_bar_ts_ms=2000, next_bar_low=Decimal("99.50"),
        next_bar_high=Decimal("101.00"), tick_size=Decimal("0.01"),
    )
    assert no_fill_causal.filled is False

    # Strict fill-through (low <= limit - tick) fills strictly capped at limit_price
    yes_fill = broker.simulate_limit_fill(
        side="BUY", limit_price=Decimal("100.00"), order_qty=Decimal("5"),
        order_ts_ms=1000, next_bar_ts_ms=2000, next_bar_low=Decimal("99.98"),
        next_bar_high=Decimal("101.00"), tick_size=Decimal("0.01"),
    )
    assert yes_fill.filled is True
    assert yes_fill.fill_price == Decimal("100.00")

    # Parity Drift Detection: paper returns 0.0180 while live returns 0.0110 (+70 bps optimism bias)
    broker.record_outcome_for_parity(_make_fleet_record("l1", provenance=TradeProvenance.LIVE, net_ret="0.0110", slip="0.0018"))
    broker.record_outcome_for_parity(_make_fleet_record("p1", provenance=TradeProvenance.REALISTIC_PAPER, net_ret="0.0180", slip="0.0005"))
    parity = broker.compute_parity()
    assert parity.drift_flagged is True
    assert parity.optimism_bias_pct > Decimal("0.0015")
    assert parity.parity_pct < Decimal("85.00")


# ==============================================================================
# 2. Correlated-Loss Clustering, Provenance Weighting & Niche Scoping
# ==============================================================================

def test_replay_buffer_correlated_loss_clustering_provenance_and_niche_isolation():
    buf = AlphaReplayBuffer(cluster_bucket_ms=900_000)

    # 30 simultaneous REALISTIC_PAPER losses in the same 15m bucket & BTC_BETA basket
    # MUST collapse into 1 MarketEpisodeCluster with total effective weight == ~1.00 (not 30!)
    shock_ts = 1_700_000_100_000
    for i in range(30):
        rec = _make_fleet_record(
            record_id=f"shock_{i}",
            symbol=f"ALT{i}USDT",
            basket="BTC_BETA",
            provenance=TradeProvenance.REALISTIC_PAPER,
            entry_ts_ms=shock_ts + i * 1000,
            net_ret="-0.0120",
        )
        ok, _ = buf.ingest(rec)
        assert ok is True

    clusters = buf.get_clusters()
    assert len(clusters) == 1
    assert clusters[0].cluster_size == 30
    total_shock_weight = sum((r.effective_weight for r in buf.get_records()), Decimal("0"))
    assert Decimal("0.999") <= total_shock_weight <= Decimal("1.001")

    # Provenance authority: LIVE = 10x Sovereign Gold Mine (12.5x on >=2% tail/fee-killed), GHOST = 0.5x, LEGACY = 0
    live_std = _make_fleet_record("live_std", provenance=TradeProvenance.LIVE, net_ret="0.0150")
    live_win = _make_fleet_record("live_1", provenance=TradeProvenance.LIVE, net_ret="0.0200")
    live_win.gross_return_pct = Decimal("0.0210")
    live_win.exit_reason = "TAKE_PROFIT"
    live_win.hold_duration_seconds = 5400
    live_fk = _make_fleet_record("live_fk", provenance=TradeProvenance.LIVE, net_ret="-0.0004", entry_ts_ms=2_500_000)
    live_fk.gross_return_pct = Decimal("0.0008")
    live_fk.exit_reason = "STOP_LOSS"
    live_fk.hold_duration_seconds = 1800
    ghost_rec = _make_fleet_record("ghost_1", provenance=TradeProvenance.GHOST_BLOCKED, net_ret="0.0100")
    legacy_rec = _make_fleet_record("legacy_1", provenance=TradeProvenance.LEGACY_PAPER, net_ret="0.0500")
    mr_rec = _make_fleet_record(
        "mr_1", archetype="MEAN_REVERSION", cell=RegimeCell.CELL_B_RANGE,
        provenance=TradeProvenance.REALISTIC_PAPER, net_ret="0.0140",
    )

    assert buf.ingest(live_std)[0] is True
    assert buf.ingest(live_win)[0] is True
    assert buf.ingest(live_fk)[0] is True
    assert buf.ingest(ghost_rec)[0] is True
    assert buf.ingest(legacy_rec) == (False, "QUARANTINED_LEGACY_PAPER")
    assert buf.ingest(mr_rec)[0] is True

    assert live_std.effective_weight == Decimal("10.000000")
    assert live_win.effective_weight == Decimal("12.500000")  # >=2% live tail residual emphasis
    assert live_fk.fee_killed_win is True and live_fk.effective_weight == Decimal("12.500000")
    assert ghost_rec.effective_weight == Decimal("0.500000")
    assert legacy_rec.effective_weight == Decimal("0")

    from src.quant.alpha.alpha_runtime_worker import compute_live_gold_mine_forensics
    gm = compute_live_gold_mine_forensics(buf)
    assert gm["available"] is True
    assert gm["live_trades_count"] == 3
    assert gm["fee_killed_wins_count"] == 1
    assert gm["avg_win_hold_min"] == 90.0
    assert gm["avg_loss_hold_min"] == 30.0

    # Niche isolation: MEAN_REVERSION query returns ONLY mr_1, zero TREND contamination
    mr_only = buf.get_records(strategy_archetype="MEAN_REVERSION", regime_cell=RegimeCell.CELL_B_RANGE)
    assert [r.record_id for r in mr_only] == ["mr_1"]

    summary = buf.provenance_summary()
    assert summary["quarantined_legacy_count"] == 1
    assert summary["episode_cluster_count"] == 2  # 30-trade shock cluster + live_fk isolated loss

    # Lookahead record fails loudly
    with pytest.raises(ValueError, match="LOOKAHEAD_BIAS"):
        _make_fleet_record("bad_la", entry_bar=20, exit_bar=18)


# ==============================================================================
# 3. Immutable Safety Wrapper
# ==============================================================================

def test_immutable_safety_wrapper_guards_entries_never_blocks_exits_and_airgaps_neon(monkeypatch):
    guard = BinanceStreamGuard()
    wrapper = AlphaImmutableSafetyWrapper(stream_guard=guard)

    # 1. NEON hard air-gap
    v_neon = wrapper.enforce(
        AlphaAction.ENTER_LONG, "NEON", Decimal("0"), Decimal("2"), Decimal("0.10"),
        RegimeCell.CELL_A_TREND, Decimal("1000"), Decimal("40"),
    )
    assert v_neon.approved is False and v_neon.veto_code == "NEON_LIVE_AIRGAP"

    # 2. Drawdown kill-switch blocks ENTER_LONG, NEVER blocks EXIT_FLAT
    v_dd = wrapper.enforce(
        AlphaAction.ENTER_LONG, "APEX_SCALPER", Decimal("0.09"), Decimal("2"), Decimal("0.10"),
        RegimeCell.CELL_A_TREND, Decimal("1000"), Decimal("40"),
    )
    assert v_dd.approved is False and v_dd.veto_code == "MAX_DRAWDOWN_KILL_SWITCH"

    v_exit = wrapper.enforce(
        AlphaAction.EXIT_FLAT, "APEX_SCALPER", Decimal("0.12"), Decimal("60"), Decimal("0.90"),
        RegimeCell.CELL_C_TOXIC_CHOP, Decimal("1000"), Decimal("40"),
    )
    assert v_exit.approved is True and v_exit.permitted_action == AlphaAction.EXIT_FLAT

    # 3. Binance RED rate-limit blocks new entries
    guard.update_weight_from_headers({"X-MBX-USED-WEIGHT-1M": "1900"})
    v_red = wrapper.enforce(
        AlphaAction.ENTER_SHORT, "STALKING_TIGER", Decimal("0.01"), Decimal("2"), Decimal("0.10"),
        RegimeCell.CELL_D_VOL_IMPULSE, Decimal("1000"), Decimal("40"),
    )
    assert v_red.approved is False and v_red.veto_code == "BINANCE_RATE_LIMIT_RED_SHIELD"

    # 4. Small account notional cap ($50 ceiling for equity <= $2,500) & PC live order block
    guard.update_weight_from_headers({"X-MBX-USED-WEIGHT-1M": "200"})
    v_cap = wrapper.enforce(
        AlphaAction.ENTER_LONG, "MACRO_STORM", Decimal("0.01"), Decimal("2"), Decimal("0.10"),
        RegimeCell.CELL_A_TREND, Decimal("1000"), Decimal("250"), is_live_order=False,
    )
    assert v_cap.approved is True and v_cap.capped_notional_usd == Decimal("50.00")

    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "PC")
    v_live_pc = wrapper.enforce(
        AlphaAction.ENTER_LONG, "MACRO_STORM", Decimal("0.01"), Decimal("2"), Decimal("0.10"),
        RegimeCell.CELL_A_TREND, Decimal("1000"), Decimal("40"), is_live_order=True,
    )
    assert v_live_pc.approved is False and v_live_pc.veto_code == "AWS_EXCLUSIVE_LIVE_GUARD"


# ==============================================================================
# 4. Brain A Policy+Value Net & Out-of-Sample ELO Arena (Rejection + Promotion + Rollback)
# ==============================================================================

def _build_fold_records(
    gen_tag: str,
    val_start: int,
    val_end: int,
    win_ret: str,
    loss_ret: str,
    slip: str = "0.0008",
    fee: str = "0.0010",
    count: int = 20,
    win_pattern=(1, 1, 0, 1, 0),  # 60% WR -> passes QuantFlawAuditor
) -> list:
    recs = []
    idx = val_start
    k = 0
    while idx + 2 <= val_end and len(recs) < count:
        is_win = win_pattern[k % len(win_pattern)] == 1
        ret = win_ret if is_win else loss_ret
        recs.append(
            _make_fleet_record(
                record_id=f"{gen_tag}_{val_start}_{k}",
                entry_bar=idx,
                exit_bar=idx + 2,
                entry_ts_ms=1_700_000_000_000 + idx * 60_000,
                net_ret=ret,
                slip=slip,
                fee=fee,
            )
        )
        idx += 3
        k += 1
    return recs


def test_alpha_arena_rejects_overfit_and_stress_fail_promotes_valid_and_supports_rollback(tmp_path, monkeypatch):
    # Policy+Value checkpoint save/load + NeoQuasar immutability guard
    net = AlphaPolicyValueNet()
    inf = net.predict(_sample_state())
    assert Decimal("0.99") <= sum(inf.action_probs.values()) <= Decimal("1.01")
    assert Decimal("-0.10") <= inf.predicted_value_pct <= Decimal("0.10")
    ckpt = net.save_checkpoint(str(tmp_path / "candidates" / "alpha_gens" / "test_gen.pt"))
    reloaded = AlphaPolicyValueNet.load_checkpoint(ckpt)
    assert reloaded.predict(_sample_state()).action == inf.action
    with pytest.raises(ValueError, match="NeoQuasar"):
        net.save_checkpoint(str(tmp_path / "NeoQuasar" / "bad.pt"))

    # Arena setup
    buf = AlphaReplayBuffer()
    for r in _build_fold_records("train", 10, 80, "0.0200", "-0.0090", count=20):
        buf.ingest(r)

    arena = AlphaSelfPlayArena(
        checkpoint_dir=str(tmp_path / "alpha_gens"),
        config=ArenaJudgeConfig(min_trades_per_fold=15),
    )
    folds = build_purged_walk_forward_folds(total_bars=320, n_folds=3, purge_bars=6, embargo_bars=6)

    # Case A: Overfit Challenger (worse OOS than Champion) -> REJECTED, ELO zero-sum conserved
    ch_overfit_id, ch_overfit_net = arena.spawn_and_train_challenger(buf, epochs=3, seed=1)
    start_elo = arena.manifests["ALPHA_Gen_1"].elo_rating

    def eval_overfit(gid, _net, fold):
        if gid == ch_overfit_id:
            return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0110", "-0.0120")
        return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0200", "-0.0090")

    res_rej = arena.pit_challenger_vs_champion(ch_overfit_id, ch_overfit_net, folds, eval_overfit)
    assert res_rej.promoted is False
    assert arena.active_champion_id == "ALPHA_Gen_1"
    assert res_rej.challenger_new_elo < start_elo
    assert (res_rej.challenger_new_elo + res_rej.champion_new_elo) == (start_elo * Decimal("2"))

    # Case B: Disqualified Challenger (95% impossible WR caught by QuantFlawAuditor) -> REJECTED & NO free Champion ELO farming!
    ch_cheat_id, ch_cheat_net = arena.spawn_and_train_challenger(buf, epochs=2, seed=2)
    champ_elo_before_cheat = arena.manifests["ALPHA_Gen_1"].elo_rating

    def eval_cheater(gid, _net, fold):
        if gid == ch_cheat_id:
            return _build_fold_records(
                gid, fold.val_bar_start, fold.val_bar_end, "0.0200", "-0.0100", win_pattern=(1,) * 19 + (0,)
            )
        return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0180", "-0.0090")

    res_cheat = arena.pit_challenger_vs_champion(ch_cheat_id, ch_cheat_net, folds, eval_cheater)
    assert res_cheat.promoted is False
    assert "AUDITOR" in res_cheat.reason
    assert res_cheat.champion_new_elo == champ_elo_before_cheat  # Anti-ELO-farming check!

    # Case C: Challenger that collapses under 1.5x adversarial friction stress -> REJECTED!
    ch_fragile_id, ch_fragile_net = arena.spawn_and_train_challenger(buf, epochs=2, seed=3)

    def eval_fragile(gid, _net, fold):
        if gid == ch_fragile_id:
            # Tiny net return (+0.0020) with huge cost (0.0120) -> 1.5x stress subtracts 0.0060 -> negative!
            return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0050", "-0.0030", slip="0.0100", fee="0.0020")
        return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0140", "-0.0090")

    res_fragile = arena.pit_challenger_vs_champion(ch_fragile_id, ch_fragile_net, folds, eval_fragile)
    assert res_fragile.promoted is False

    # Case D: Valid strong Challenger beats Champion >10% across 3 purged folds & survives 1.5x stress -> PROMOTED!
    ch_good_id, ch_good_net = arena.spawn_and_train_challenger(buf, epochs=4, seed=4)

    def eval_strong(gid, _net, fold):
        if gid == ch_good_id:
            return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0280", "-0.0080")
        return _build_fold_records(gid, fold.val_bar_start, fold.val_bar_end, "0.0160", "-0.0100")

    res_win = arena.pit_challenger_vs_champion(ch_good_id, ch_good_net, folds, eval_strong, save_checkpoints=True)
    assert res_win.promoted is True
    assert arena.active_champion_id == ch_good_id
    assert res_win.is_new_elo_high is True
    assert os.path.exists(res_win.challenger_manifest.checkpoint_path)

    # One-click Quarantine auto-rolls back to prior certified Champion (ALPHA_Gen_1)
    q_m = arena.quarantine_generation(ch_good_id)
    assert q_m.status == GenerationStatus.QUARANTINED
    assert arena.active_champion_id == "ALPHA_Gen_1"

    # AWS EC2 training lock (Lesson #23)
    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "AWS")
    with pytest.raises(RuntimeError, match="AWS EC2"):
        arena.spawn_and_train_challenger(buf)


# ==============================================================================
# 5. Brain B: Ollama qwen3:4b + Gemini HTTP 429 Failover + Proactive Messaging
# ==============================================================================

def test_hybrid_ai_router_ollama_background_and_gemini_429_failover(tmp_path):
    gemini_calls = []
    ollama_calls = []

    def mock_gemini_429(prompt: str, model: str) -> str:
        gemini_calls.append(model)
        raise ProviderRateLimitError(f"429 RESOURCE_EXHAUSTED on {model}")

    def mock_ollama(prompt: str, model: str) -> str:
        ollama_calls.append(model)
        return f"[Ollama:{model}] Verified summary and recommendation."

    router = AlphaAIRouter(
        config=AIRouterConfig(
            gemini_api_key="test-key-redacted",
            gemini_model="gemini-3.8-flash",
            gemini_fallback_model="gemini-3.5-flash-lite",
            ollama_model="qwen3:4b",
            gemini_rpm_limit=10,
            gemini_rpd_limit=200,
        ),
        gemini_caller=mock_gemini_429,
        ollama_caller=mock_ollama,
        messages_log_path=str(tmp_path / "alpha_messages.jsonl"),
    )

    # 1. Background 24/7 episode tagging MUST go straight to Ollama qwen3:4b (0 Gemini calls!)
    buf = AlphaReplayBuffer()
    buf.ingest(_make_fleet_record("c1", net_ret="-0.0150"))
    buf.ingest(_make_fleet_record("c2", net_ret="-0.0180"))
    tag, prov = router.tag_episode_cluster(buf.get_clusters()[0])
    assert prov == "OLLAMA"
    assert ollama_calls == ["qwen3:4b"]
    assert gemini_calls == []
    assert "qwen3:4b" in tag

    # 2. Proactive Milestone synthesis tries gemini-3.8-flash -> 429 -> gemini-3.5-flash-lite -> 429 -> Ollama qwen3:4b!
    arena = AlphaSelfPlayArena()
    champ, _ = arena.get_active_champion()
    msg = router.emit_milestone_level_up(champ, is_new_elo_high=True)
    assert gemini_calls == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert msg.provider_used == "OLLAMA"
    assert msg.model_used == "qwen3:4b"
    assert msg.category == MessageCategory.ELO_HIGH

    health = router.get_provider_health()
    assert health["gemini"]["http_429_count"] == 2
    assert health["ollama"]["failovers_handled"] == 1
    assert os.path.exists(str(tmp_path / "alpha_messages.jsonl"))

    # 3. Proactive Parity Drift alert (blocked by active 429 backoff -> straight to Ollama!) + Ask ALPHA (Ollama-first!)
    broker = RealisticPaperBroker()
    broker.record_outcome_for_parity(_make_fleet_record("lv1", provenance=TradeProvenance.LIVE, net_ret="0.0080", slip="0.0020"))
    broker.record_outcome_for_parity(_make_fleet_record("pp1", provenance=TradeProvenance.REALISTIC_PAPER, net_ret="0.0160", slip="0.0005"))
    gem_calls_before = len(gemini_calls)
    drift_msg = router.emit_parity_drift_alert(broker.compute_parity())
    assert drift_msg.category == MessageCategory.PARITY_DRIFT
    assert drift_msg.provider_used == "OLLAMA"
    assert len(gemini_calls) == gem_calls_before  # 429 backoff circuit breaker protected Gemini!

    reply = router.ask_alpha("Why did slippage drift?", {"active_champion": "ALPHA_Gen_1", "parity_pct": "55.00"})
    assert reply.category == MessageCategory.ASK_ALPHA
    assert reply.provider_used == "OLLAMA"        # Default Ask ALPHA uses Ollama (zero Gemini quota!)
    assert len(gemini_calls) == gem_calls_before
    assert len(router.list_messages()) == 3


# ==============================================================================
# 6. Dedicated #alpha-brain 4-Quadrant Dashboard Blueprint
# ==============================================================================

def test_alpha_brain_dashboard_blueprint_endpoints():
    router = AlphaAIRouter(
        config=AIRouterConfig(gemini_api_key="", ollama_model="qwen3:4b"),
        ollama_caller=lambda _p, m: f"Local reply via {m}",
    )
    rt = AlphaDashboardRuntime(ai_router=router)
    app = Flask(
        __name__,
        template_folder=os.path.abspath("webui/templates"),
        static_folder=os.path.abspath("webui/static"),
    )
    app.register_blueprint(create_alpha_blueprint(rt))
    client = app.test_client()

    # HTML page renders North Star banner + all 4 quadrants + NEON air-gap badge
    r_html = client.get("/alpha-brain")
    assert r_html.status_code == 200
    html = r_html.get_data(as_text=True)
    assert "NEON AIR-GAPPED" in html
    assert "north-star-banner" in html
    assert "q1-elo" in html and "q2-mastery" in html and "q3-messenger" in html and "q4-controls" in html

    # State JSON includes Single North-Star Scoreboard & Stage 1->3 graduation gates
    r_state = client.get("/api/alpha/state")
    assert r_state.status_code == 200
    st = r_state.get_json()
    assert st["active_champion"]["generation_id"] == "ALPHA_Gen_1"
    assert st["north_star"]["north_star_goal"] == "NET_PROFITABLE_WINNING_TRADER"
    assert st["north_star"]["stage_number"] == 1
    assert "provider_health" in st and "neural_mastery" in st

    # Ask ALPHA endpoint
    r_ask = client.post("/api/alpha/ask", json={"question": "What is your current ELO?"})
    assert r_ask.status_code == 200
    assert r_ask.get_json()["message"]["provider_used"] == "OLLAMA"

    # Controls: Pause -> Resume -> Rollback
    r_pause = client.post("/api/alpha/control/pause", json={"paused": True})
    assert r_pause.status_code == 200 and r_pause.get_json()["training_paused"] is True
    r_resume = client.post("/api/alpha/control/pause", json={"paused": False})
    assert r_resume.status_code == 200 and r_resume.get_json()["training_paused"] is False
    r_rb = client.post("/api/alpha/control/rollback", json={})
    assert r_rb.status_code == 200


def test_alpha_anti_gigo_experience_recorder_and_pre_l2_quarantine(tmp_path):
    """Anti-GIGO: Real 18D entry-time capture, zero backfill, verified ghost rewards, and Stage-2 hygiene gate."""
    from src.quant.darwin.live_arena_daemon import DarwinLiveArenaDaemon
    from src.quant.alpha.experience_recorder import AlphaExperienceRecorder
    from src.quant.alpha.alpha_runtime_worker import (
        compute_north_star_scoreboard,
        hydrate_fleet_ledgers,
    )

    daemon = DarwinLiveArenaDaemon(state_path=str(tmp_path / "dw.json"), enforcement_mode="ADVISORY")
    now_ms = 1_796_680_000_000
    daemon.ingest_book_ticker_batch(
        {"ETHUSDT": {"s": "ETHUSDT", "b": "3100.0", "B": "60.0", "a": "3100.1", "A": "40.0", "u": 1}},
        now_ms=now_ms,
    )

    ledger = str(tmp_path / "alpha_experiences.jsonl")
    rec = AlphaExperienceRecorder(ledger_path=ledger, darwin_daemon=daemon)

    # NEON is strictly rejected
    assert rec.capture_entry_state("n1", "NEON", "ETHUSDT", "LONG", now_ms) is None
    # Closing without an entry-time snapshot refuses to backfill (zero lookahead!)
    assert rec.seal_closed_trade(
        trade_key="untracked", bot_id="HVN_ABSORPTION", symbol="ETHUSDT", side="LONG",
        provenance=TradeProvenance.REALISTIC_PAPER, strategy_archetype="MEAN_REVERSION",
        entry_price=Decimal("3100"), exit_price=Decimal("3130"), stop_loss=Decimal("3070"),
        take_profit=Decimal("3150"), notional_usd=Decimal("100"),
        expected_slippage_pct=Decimal("0.0005"), realized_slippage_pct=Decimal("0.0005"),
        fee_pct=Decimal("0.0008"), net_return_pct=Decimal("0.0089"),
        entry_ts_ms=now_ms, exit_ts_ms=now_ms + 60_000,
    ) is False

    # Valid entry capture + exit seal persists exact 18D real telemetry record
    snap = rec.capture_entry_state("hvn_1", "HVN_ABSORPTION", "ETHUSDT", "LONG", now_ms)
    assert snap is not None and len(snap["state_vector"]) == 18
    assert rec.seal_closed_trade(
        trade_key="hvn_1", bot_id="HVN_ABSORPTION", symbol="ETHUSDT", side="LONG",
        provenance=TradeProvenance.REALISTIC_PAPER, strategy_archetype="MEAN_REVERSION",
        entry_price=Decimal("3100"), exit_price=Decimal("3130"), stop_loss=Decimal("3070"),
        take_profit=Decimal("3150"), notional_usd=Decimal("100"),
        expected_slippage_pct=Decimal("0.0005"), realized_slippage_pct=Decimal("0.0005"),
        fee_pct=Decimal("0.0008"), net_return_pct=Decimal("0.0089"),
        entry_ts_ms=now_ms, exit_ts_ms=now_ms + 60_000,
    ) is True

    # Verified Ghost reward reflects real forward mark price (price dropped -> HOLD avoided loss -> positive reward!)
    assert rec.record_verified_ghost_outcome(
        record_id="g1", bot_id="STALKING_TIGER", symbol="ETHUSDT", intended_side="LONG",
        strategy_archetype="IMPULSE", entry_price=Decimal("3100"), forward_mark_price=Decimal("3038"),
        fee_and_slip_pct=Decimal("0.0015"), entry_ts_ms=now_ms, eval_ts_ms=now_ms + 300_000,
        entry_state_vector=snap["state_vector"], regime_cell="CELL_C_TOXIC_CHOP",
    ) is True

    buf = AlphaReplayBuffer()
    broker = RealisticPaperBroker()
    hstats = hydrate_fleet_ledgers(buf, broker, data_dir=str(tmp_path))
    assert hstats["real_18d"] == 2
    assert hstats["ghosts"] == 1
    recs = buf.get_records(include_ghosts=True)
    assert all(r.has_real_telemetry for r in recs)
    ghost_r = [r for r in recs if r.provenance == TradeProvenance.GHOST_BLOCKED][0]
    assert ghost_r.net_return_pct > Decimal("0.0150")  # ~+2.15% avoided loss, NOT a hardcoded +0.0020!

    # Graduation scoreboard enforces real_telemetry_ge_50 hard gate
    arena = AlphaSelfPlayArena(checkpoint_dir=str(tmp_path / "ckpts"))
    sb = compute_north_star_scoreboard(arena, buf, broker)
    assert sb["data_hygiene"]["real_telemetry_count"] == 1
    assert sb["gates"]["real_telemetry_ge_50"] is False
    assert sb["stage_number"] == 1


def test_alpha_learns_from_all_fleet_and_neon_readonly_without_gigo(tmp_path):
    """ALPHA hydrates live_audit_summary, HVN L2 paper, read-only NEON live trades, and fleet knowledge digest."""
    import json
    from src.quant.alpha.alpha_runtime_worker import hydrate_fleet_ledgers
    from src.quant.alpha.fleet_knowledge_loader import (
        compact_knowledge_for_prompt,
        load_fleet_knowledge_digest,
    )

    # Write mock live_audit_summary.json + neon_ai_assessments.json + hvn_paper_ledger.json
    (tmp_path / "live_audit_summary.json").write_text(json.dumps({
        "macro_trades": [
            {
                "order_id": "1001", "symbol": "ETHUSDT", "side": "BUY",
                "entry_price": "3000", "exit_price": "3060", "notional": "100",
                "gross_pnl": "2.00", "fee": "0.08", "net_pnl": "1.92",
                "entry_time": "2026-12-01T10:00:00+00:00", "exit_time": "2026-12-01T11:00:00+00:00",
                "client_order_id": "NEON_ETH_1",
            },
            # $0 placeholder row must be rejected by Anti-GIGO
            {
                "order_id": "1002", "symbol": "BTCUSDT", "side": "BUY",
                "entry_price": "68000", "exit_price": "68000", "notional": "100",
                "gross_pnl": "0", "fee": "0", "net_pnl": "0",
                "entry_time": "2026-12-01T12:00:00+00:00", "exit_time": "2026-12-01T12:05:00+00:00",
            },
        ],
        "scalp_trades": [],
    }), encoding="utf-8")

    (tmp_path / "neon_ai_assessments.json").write_text(json.dumps([{
        "timestamp_utc": "2026-12-04T10:46:13+00:00",
        "diagnosis_headline": "NEON Telemetry Nominal — 67.8% WR",
        "bleed_severity": "LOW",
        "confidence_pct": 92,
        "root_causes": [{"category": "FEE_EFFICIENCY", "evidence": "WR 67.8% with 13.8% fee drag", "impact": "Positive"}],
        "symbols_to_quarantine": [],
    }]), encoding="utf-8")

    neon_aws_trades = [
        {
            "order_id": "N99", "symbol": "NVDAUSDT", "side": "BUY",
            "entry_price": "140.0", "exit_price": "143.5", "notional_usd": "100",
            "net_pnl_usd": "2.40", "commission_usd": "0.05",
            "entry_time": "2026-12-05T14:00:00+00:00", "exit_time": "2026-12-05T15:00:00+00:00",
        },
        # Empty $0 AWS row -> skipped cleanly
        {"order_id": "N00", "symbol": "SOLUSDT", "side": "BUY", "entry_price": "150", "net_pnl_usd": "0", "commission_usd": "0"},
    ]

    buf = AlphaReplayBuffer()
    broker = RealisticPaperBroker()
    hstats = hydrate_fleet_ledgers(buf, broker, data_dir=str(tmp_path), neon_live_trades=neon_aws_trades)
    assert hstats["live_audit"] == 1
    assert hstats["neon_readonly"] == 2  # NEON_ETH_1 + NVDAUSDT (both $0 rows rejected!)

    recs = buf.get_records()
    nvda = [r for r in recs if r.symbol == "NVDAUSDT"][0]
    assert nvda.bot_id == "NEON_READONLY"
    assert nvda.basket == "TRADFI_NEON"
    assert nvda.strategy_archetype == "NEON_SWING"
    assert nvda.provenance == TradeProvenance.LIVE

    digest = load_fleet_knowledge_digest(str(tmp_path))
    assert digest["neon_learnings"]["available"] is True
    assert digest["neon_learnings"]["read_only_airgapped"] is True
    compact = compact_knowledge_for_prompt(digest)
    assert "neon_readonly" in compact


def test_policy_value_net_learns_counterfactual_hold_on_losses_and_value_calibration():
    """Verifies Brain A learns HOLD on losing setups, ENTER_LONG on winning setups, and calibrates Value(s)."""
    win_vec = (0.8, 0.9, 0.7, 0.2, 0.1, 0.1, 0.1, 0.85, 0.2, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.1, 0.5)
    loss_vec = (-0.8, -0.9, -0.7, 0.8, 0.7, 0.8, 0.8, -0.1, 0.85, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.4, -0.5)

    recs = []
    for i in range(25):
        rw = _make_fleet_record(f"w_{i}", provenance=TradeProvenance.LIVE, net_ret="0.0250", entry_ts_ms=10_000 + i * 1000)
        rw.state_vector = win_vec
        rw.effective_weight = Decimal("12.500000")
        recs.append(rw)
        rl = _make_fleet_record(f"l_{i}", provenance=TradeProvenance.LIVE, net_ret="-0.0250", entry_ts_ms=50_000 + i * 1000)
        rl.state_vector = loss_vec
        rl.effective_weight = Decimal("12.500000")
        recs.append(rl)

    net = AlphaPolicyValueNet()
    net.train_on_records(recs, epochs=45, lr=5e-3, seed=42)

    st_win = AlphaStateTensor(
        symbol="BTCUSDT", timestamp_ms=1, plane=RegimePlane.MICRO, liquidity_tier="TIER1_MAJOR",
        obi=0.8, cvd_z_tanh=0.9, stoikov_skew_tanh=0.7, atr_ratio_norm=0.2, jump_ratio=0.1,
        spread_bps_norm=0.1, depth_thinness=0.1, x_t=0.85, y_t=0.2, cell=RegimeCell.CELL_A_TREND,
        pos_direction=0.0, unrealized_pnl_atr=0.0, bars_held_norm=0.0, r_drag_norm=0.1, btc_tide_1m_tanh=0.5,
    )
    st_loss = AlphaStateTensor(
        symbol="BTCUSDT", timestamp_ms=2, plane=RegimePlane.MICRO, liquidity_tier="TIER1_MAJOR",
        obi=-0.8, cvd_z_tanh=-0.9, stoikov_skew_tanh=-0.7, atr_ratio_norm=0.8, jump_ratio=0.7,
        spread_bps_norm=0.8, depth_thinness=0.8, x_t=-0.1, y_t=0.85, cell=RegimeCell.CELL_C_TOXIC_CHOP,
        pos_direction=0.0, unrealized_pnl_atr=0.0, bars_held_norm=0.0, r_drag_norm=0.4, btc_tide_1m_tanh=-0.5,
    )
    inf_w = net.predict(st_win, deterministic=True)
    inf_l = net.predict(st_loss, deterministic=True)
    assert inf_w.action == AlphaAction.ENTER_LONG
    assert inf_l.action == AlphaAction.HOLD
    assert inf_w.predicted_value_pct > Decimal("0.0100")
    assert inf_l.predicted_value_pct < Decimal("-0.0100")


def test_alphazero_multi_bar_self_play_gym_on_real_candles(tmp_path, monkeypatch):
    """Verifies AlphaZero multi-bar gym: tail-slicing, purge gap, PC-only guard, legal masking, and OOS Decimal eval."""
    import datetime
    from src.quant.alpha.self_play_gym import AlphaZeroSelfPlayGym

    # Write a clean 120-bar real-format OHLCV CSV (strictly chronological)
    csv_path = tmp_path / "binance_BTCUSDT_1h.csv"
    lines = ["timestamps,open,high,low,close,volume,amount"]
    px = Decimal("50000")
    base_dt = datetime.datetime(2026, 11, 1, 0, 0, tzinfo=datetime.timezone.utc)
    for i in range(120):
        dt = base_dt + datetime.timedelta(hours=i)
        drift = Decimal("180") if (i % 18) < 10 else Decimal("-140")
        o = px
        c = max(Decimal("1000"), o + drift)
        h = max(o, c) + Decimal("90")
        l = min(o, c) - Decimal("90")
        px = c
        lines.append(f"{dt.strftime('%Y-%m-%d %H:%M:%S')},{o},{h},{l},{c},1200,60000000")
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    gym = AlphaZeroSelfPlayGym(data_dir=str(tmp_path), allowed_symbols=["BTCUSDT"])
    assert "BTCUSDT" in gym.datasets and len(gym.datasets["BTCUSDT"]) == 120
    warmup, train_end, oos_start = gym._split_bounds(120)
    assert oos_start - train_end >= 6  # Strict purge gap enforced

    # PC-Only Enforcement (Lesson #23)
    net = AlphaPolicyValueNet()
    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "AWS")
    with pytest.raises(RuntimeError, match="PC_ONLY_ENFORCEMENT"):
        gym.generate_self_play_samples(net)

    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "PC")
    samples = gym.generate_self_play_samples(net)
    assert len(samples) >= 30
    assert all(len(s.state_vector) == 18 and len(s.target_probs) == 5 and len(s.legal_mask) == 5 for s in samples)

    loss_info = gym.train_net_on_self_play(net, samples, epochs=6, seed=7)
    assert loss_info["loss"] > 0.0
    oos = gym.evaluate_policy_oos(net)
    assert oos.symbols_evaluated == 1
    assert oos.total_oos_bars >= 20
    assert isinstance(oos.net_calmar, Decimal) and isinstance(oos.max_drawdown_pct, Decimal)
