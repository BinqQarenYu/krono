"""
tests/test_hvn_absorption.py — Unit, Invariant & Scientific Ablation Tests
for the isolated HVN-DOM-Absorption Engine.
"""

from decimal import Decimal
import pytest

from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.strategies.hvn_absorption import (
    HvnAbsorptionConfig,
    HvnAbsorptionEngine,
    StrategyState,
    TickBarEvent,
    run_ablation_suite,
    split_events_chronologically,
)


def _make_trade(ts_ms: int, price: str, qty: str, is_sell: bool, tid: int = 1) -> AggTradeEvent:
    return AggTradeEvent(
        trade_id=tid,
        price=Decimal(price),
        quantity=Decimal(qty),
        is_buyer_maker=is_sell,
        timestamp_ms=ts_ms,
    )


def _seed_profile_and_book(engine: HvnAbsorptionEngine, base_ts: int) -> None:
    """Seed rolling profile with clear Demand HVN (~68000) and Supply HVN (~68420)."""
    # Build broad baseline trades across 67900..68500 so Z-score concentrates at 68000 & 68420
    tid = 1
    for step in range(25):
        px = Decimal("67900") + Decimal(step * 25)
        engine.on_trade(_make_trade(base_ts + step * 1000, str(px), "0.2", False, tid))
        tid += 1

    # Heavy Demand HVN around 68000
    for i in range(15):
        engine.on_trade(_make_trade(base_ts + 30000 + i * 500, "68000.0", "4.0", True, tid))
        tid += 1

    # Heavy Supply HVN around 68420
    for i in range(15):
        engine.on_trade(_make_trade(base_ts + 45000 + i * 500, "68420.0", "4.0", False, tid))
        tid += 1


def test_full_three_gate_short_signal_and_decimal_ticket():
    """Verify Gate 1 (HVN) + Gate 2 (DOM Wall) + Gate 3 (Buyer Absorption) fires SHORT TradeTicket."""
    cfg = HvnAbsorptionConfig(
        symbol="BTCUSDT",
        wall_lifetime_ms=1000,
        absorption_efficiency_min=0.8,
        min_rr_ratio=Decimal("1.5"),
        enable_regime_filter=False,
    )
    engine = HvnAbsorptionEngine(config=cfg)
    t0 = 1_700_000_000_000
    _seed_profile_and_book(engine, t0)

    # Persistent 5x Ask wall at 68425 (median depth ~2.0, wall=12.0)
    bids = [(Decimal(str(68418 - i)), Decimal("2.0")) for i in range(10)]
    asks = [(Decimal("68420.0"), Decimal("2.0")), (Decimal("68425.0"), Decimal("12.0"))] + [
        (Decimal(str(68426 + i)), Decimal("2.0")) for i in range(8)
    ]

    wall_start = t0 + 100_000
    engine.on_depth(bids, asks, wall_start)
    # Persist wall past wall_lifetime_ms
    engine.on_depth(bids, asks, wall_start + 1500)

    # Aggressive market buyers lift Ask near 68420..68422 with minimal upward displacement
    signals = []
    for k in range(6):
        px = "68420.0" if k % 2 == 0 else "68421.0"
        s = engine.on_trade(_make_trade(wall_start + 1600 + k * 200, px, "6.0", is_sell=False, tid=200 + k))
        if s is not None:
            signals.append(s)

    assert len(signals) == 1
    sig = signals[0]
    assert sig.direction == "SHORT"
    assert isinstance(sig.entry_price, Decimal)
    assert isinstance(sig.stop_loss, Decimal)
    assert isinstance(sig.take_profit, Decimal)
    assert sig.stop_loss > sig.entry_price
    assert sig.take_profit < sig.entry_price
    assert sig.reward_risk_ratio >= cfg.min_rr_ratio

    ticket = engine.to_trade_ticket(sig, account_equity=Decimal("10000.00"))
    assert ticket.bot_source == "HVN_ABSORPTION"
    assert ticket.side == "SELL"
    assert isinstance(ticket.quantity, Decimal)
    assert ticket.quantity > Decimal("0")


def test_full_three_gate_long_signal_and_decimal_ticket():
    """Verify Gate 1 (HVN) + Gate 2 (Bid Wall) + Gate 3 (Seller Absorption) fires LONG TradeTicket."""
    cfg = HvnAbsorptionConfig(
        symbol="BTCUSDT",
        wall_lifetime_ms=1000,
        absorption_efficiency_min=0.8,
        min_rr_ratio=Decimal("1.5"),
        enable_regime_filter=False,
    )
    engine = HvnAbsorptionEngine(config=cfg)
    t0 = 1_700_000_000_000
    _seed_profile_and_book(engine, t0)

    # Persistent 6x Bid wall at 67995 (median depth ~2.0, wall=12.0)
    bids = [(Decimal("68000.0"), Decimal("2.0")), (Decimal("67995.0"), Decimal("12.0"))] + [
        (Decimal(str(67994 - i)), Decimal("2.0")) for i in range(8)
    ]
    asks = [(Decimal(str(68002 + i)), Decimal("2.0")) for i in range(10)]

    wall_start = t0 + 100_000
    engine.on_depth(bids, asks, wall_start)
    engine.on_depth(bids, asks, wall_start + 1500)

    signals = []
    for k in range(6):
        px = "68000.0" if k % 2 == 0 else "67999.0"
        s = engine.on_trade(_make_trade(wall_start + 1600 + k * 200, px, "6.0", is_sell=True, tid=400 + k))
        if s is not None:
            signals.append(s)

    assert len(signals) == 1
    sig = signals[0]
    assert sig.direction == "LONG"
    assert sig.stop_loss < sig.entry_price
    assert sig.take_profit > sig.entry_price
    assert sig.reward_risk_ratio >= cfg.min_rr_ratio

    ticket = engine.to_trade_ticket(sig, account_equity=Decimal("10000.00"))
    assert ticket.bot_source == "HVN_ABSORPTION"
    assert ticket.side == "BUY"


def test_anti_spoofing_rejects_pulled_wall():
    """Verify Gate 2 invalidates a spoofed Ask wall that vanishes right before price touch."""
    cfg = HvnAbsorptionConfig(
        symbol="BTCUSDT",
        wall_lifetime_ms=1000,
        enable_anti_spoofing=True,
        enable_regime_filter=False,
    )
    engine = HvnAbsorptionEngine(config=cfg)
    t0 = 1_700_000_000_000
    _seed_profile_and_book(engine, t0)

    bids = [(Decimal(str(68415 - i)), Decimal("2.0")) for i in range(10)]
    asks_with_spoof = [(Decimal("68420.0"), Decimal("2.0")), (Decimal("68425.0"), Decimal("14.0"))] + [
        (Decimal(str(68426 + i)), Decimal("2.0")) for i in range(8)
    ]
    asks_pulled = [(Decimal(str(68420 + i)), Decimal("2.0")) for i in range(10)]

    t_wall = t0 + 100_000
    engine.on_depth(bids, asks_with_spoof, t_wall)
    # Spoof wall pulled 200ms later without fills
    engine.on_depth(bids, asks_pulled, t_wall + 200)

    signals = []
    for k in range(5):
        s = engine.on_trade(_make_trade(t_wall + 400 + k * 100, "68420.0", "5.0", is_sell=False, tid=300 + k))
        if s is not None:
            signals.append(s)

    assert len(signals) == 0
    assert any(entry.outcome == "SKIPPED" and "pulled" in entry.message for entry in engine.audit_log)


def test_regime_filter_pauses_parabolic_breakout():
    """Verify parabolic breakout impulse pauses mean-reversion entries cleanly."""
    cfg = HvnAbsorptionConfig(symbol="BTCUSDT", enable_regime_filter=True)
    engine = HvnAbsorptionEngine(config=cfg)
    t0 = 1_700_000_000_000

    # Seed tight ATR (~1.0), then spike price +1.5% inside 30s
    for i in range(15):
        engine.on_trade(_make_trade(t0 + i * 60_000, "68000.0", "1.0", False, i + 1))
        engine.on_trade(_make_trade(t0 + i * 60_000 + 1000, "68002.0", "1.0", True, i + 100))

    t_spike = t0 + 16 * 60_000
    engine.on_trade(_make_trade(t_spike, "68000.0", "1.0", False, 500))
    sig = engine.on_trade(_make_trade(t_spike + 5000, "69200.0", "2.0", False, 501))

    assert sig is None
    assert engine.state == StrategyState.PAUSED_REGIME_FILTER


def test_scientific_validation_split_and_ablation_matrix():
    """Verify 70/15/15 chronological split and 3-way ablation across 5/25/50ms latencies."""
    events = []
    t0 = 1_700_000_000_000
    # Synthesize oscillating mean-reversion cycles around 68000..68200
    for i in range(120):
        ts = t0 + i * 1000
        cycle = i % 20
        px = Decimal("68000") + Decimal(cycle * 10 if cycle <= 10 else (20 - cycle) * 10)
        is_sell = cycle > 10
        bids = [(px - Decimal("1") - Decimal(j), Decimal("2.0")) for j in range(5)]
        asks = [(px + Decimal("1") + Decimal(j), Decimal("2.0")) for j in range(5)]
        events.append(TickBarEvent(
            trade=_make_trade(ts, str(px), "3.0", is_sell=is_sell, tid=i + 1),
            top_bids=bids,
            top_asks=asks,
        ))

    is_slice, oos_slice, wf_slice = split_events_chronologically(events)
    assert len(is_slice) == 84
    assert len(oos_slice) == 18
    assert len(wf_slice) == 18

    report = run_ablation_suite(events, HvnAbsorptionConfig(wall_lifetime_ms=500))
    assert len(report["matrix"]) == 27  # 3 variants * 3 splits * 3 latencies
    assert report["acceptance_criteria"]["min_oos_sharpe"] == 1.2
    assert report["acceptance_criteria"]["min_oos_profit_factor"] == 1.3


def test_webui_hvn_absorption_endpoints(tmp_path, monkeypatch):
    """Verify Flask endpoints and dashboard tab integration without starting external servers."""
    import webui.app as webui_app
    from src.quant.strategies.hvn_absorption import config as hvn_cfg_mod

    tmp_cfg = tmp_path / "hvn_cfg.json"
    monkeypatch.setattr(hvn_cfg_mod, "DEFAULT_CONFIG_PATH", str(tmp_cfg))
    monkeypatch.setattr(webui_app, "_hvn_engine_instance", None)
    monkeypatch.setattr(webui_app, "_hvn_paper_runner", None)

    client = webui_app.app.test_client()

    r_page = client.get("/")
    assert r_page.status_code == 200
    assert b"tab-hvn" in r_page.data
    assert b"view-hvn" in r_page.data
    assert b"btnFleet7" in r_page.data
    assert b"7 BOTS" in r_page.data
    assert b"chip-hvnpoc" in r_page.data
    assert b"chip-domwalls" in r_page.data
    assert b"ws-hvn-stream-btn" in r_page.data

    r_overlay = client.get("/api/hvn-absorption/chart-overlay")
    assert r_overlay.status_code == 200
    ov_json = r_overlay.get_json()
    assert ov_json["success"] is True
    assert "profile" in ov_json["overlay"]
    assert "heatmap_history" in ov_json["overlay"]
    assert "flow_history" in ov_json["overlay"]
    assert "forecast" in ov_json
    assert "confluence" in ov_json["forecast"]

    from webui.telemetry_hub import DEFAULT_TOPOLOGY
    bot_ids = [b["id"] for b in DEFAULT_TOPOLOGY["bots"]]
    assert "BOT-07" in bot_ids

    r_status = client.get("/api/hvn-absorption/status")
    assert r_status.status_code == 200
    payload = r_status.get_json()
    assert payload["success"] is True
    assert payload["telemetry"]["state"] == "SCANNING"
    assert payload["paper"]["pc_paper_only"] is True
    assert payload["paper"]["broker"]["reality_assessment"]["verdict"] == "AWAITING_TRADES"
    assert payload["paper"]["broker"]["reality_assessment"]["ready_for_live"] is False
    assert "smc_rebel" in payload["paper"]
    assert b"hvn-reality-card" in r_page.data
    assert b"hvn-smc-strip" in r_page.data
    assert b"XAGUSDT" in r_page.data

    r_cfg = client.post("/api/hvn-absorption/config", json={"preset": "CONSERVATIVE", "apply_preset": True})
    assert r_cfg.status_code == 200
    assert r_cfg.get_json()["telemetry"]["config"]["preset"] == "CONSERVATIVE"

    assert b"hvn-contra-btn" in r_page.data
    assert b"toggleHvnContraMode" in r_page.data
    r_contra_on = client.post("/api/hvn-absorption/config", json={"contra_mode": True})
    assert r_contra_on.status_code == 200
    assert r_contra_on.get_json()["telemetry"]["config"]["contra_mode"] is True
    r_contra_off = client.post("/api/hvn-absorption/config", json={"contra_mode": False})
    assert r_contra_off.status_code == 200
    assert r_contra_off.get_json()["telemetry"]["config"]["contra_mode"] is False

    r_val = client.post("/api/hvn-absorption/validate")
    assert r_val.status_code == 200
    val_body = r_val.get_json()["validation"]
    assert "verdict" in val_body
    assert len(val_body["matrix"]) > 0

    r_flat = client.post("/api/hvn-absorption/flatten")
    assert r_flat.status_code == 200
    assert r_flat.get_json()["success"] is True

    # Verify Neon AI Bleed Audit & Apply Patch endpoints in isolated tmp_path
    import src.quant.neon_strategy as neon_strat
    monkeypatch.setattr(webui_app, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(neon_strat, "NEON_CONFIG_PATH", str(tmp_path / "neon_config.json"))

    r_audit = client.post(
        "/api/neon/ai-bleed-audit",
        json={"simulate_bleed": True, "simulate_win": False, "focus_note": "pytest bleed audit"},
    )
    assert r_audit.status_code == 200
    audit_body = r_audit.get_json()
    assert audit_body["success"] is True
    assessment = audit_body["assessment"]
    assert "diagnosis_headline" in assessment
    assert "recommended_config_patch" in assessment
    assert isinstance(assessment["root_causes"], list) and len(assessment["root_causes"]) > 0
    assert (tmp_path / "neon_ai_assessments.json").exists()

    r_dyn = client.get("/api/neon/dynamic-state?simulate_bleed=true")
    assert r_dyn.status_code == 200
    dyn_body = r_dyn.get_json()
    assert dyn_body["success"] is True
    dyn_state = dyn_body["dynamic_state"]
    assert dyn_state["latest_ai_assessment"] is not None
    assert dyn_state["ai_history_count"] >= 1
    assert dyn_state["bleed_telemetry"]["circuit_tier"] == "CRITICAL_BLEED_LOCK"

    r_apply = client.post(
        "/api/neon/ai-apply-patch",
        json={
            "patch": assessment["recommended_config_patch"],
            "simulate_bleed": True,
            "simulate_win": False,
        },
    )
    assert r_apply.status_code == 200
    apply_body = r_apply.get_json()
    assert apply_body["success"] is True
    assert "config" in apply_body
    assert (tmp_path / "neon_config.json").exists()


def test_near_reality_paper_broker_latency_bookwalk_and_fees(tmp_path):
    """Verify PC paper broker enforces latency delay, L2 book-walk slippage, and VIP0 fees."""
    from src.quant.strategies.hvn_absorption import (
        HvnLivePaperRunner,
        NearRealityPaperBroker,
        load_captured_events,
        run_near_reality_audit,
    )
    from src.quant.strategies.hvn_absorption.models import AbsorptionEvent, DomWallStatus, HvnZone, TradeSignal

    ledger_file = tmp_path / "paper_ledger.json"
    broker = NearRealityPaperBroker(
        initial_equity=Decimal("1000.00"),
        latency_ms=50,
        fee_mode="TAKER",
        ledger_path=str(ledger_file),
    )

    t0 = 1_700_000_000_000
    sig = TradeSignal(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=Decimal("68000.0"),
        stop_loss=Decimal("67900.0"),
        take_profit=Decimal("68200.0"),
        reward_risk_ratio=Decimal("2.0"),
        confidence=Decimal("0.80"),
        hvn_zone=HvnZone(Decimal("67995"), Decimal("68005"), Decimal("68000"), Decimal("50"), 2.0, "SUPPORT"),
        dom_wall=DomWallStatus("BID", Decimal("67995"), Decimal("10"), Decimal("2"), 5.0, 2000, 0.0, 1.0, True, False, "ok"),
        absorption=AbsorptionEvent("LONG", Decimal("-20"), Decimal("25"), Decimal("1"), 2.0, 0.5, True, "ok"),
        timestamp_ms=t0,
        rationale="Test Long",
    )

    pending = broker.submit_signal(sig, Decimal("0.01"))
    assert pending is not None
    assert pending.ready_ts_ms == t0 + 50

    bids = [(Decimal("68001.0"), Decimal("1.0"))]
    asks = [(Decimal("68002.0"), Decimal("0.05")), (Decimal("68010.0"), Decimal("5.0"))]

    # Before 50ms latency: must NOT fill
    broker.on_market_update(Decimal("68001.0"), t0 + 25, bids, asks)
    assert broker.open_position is None
    assert broker.pending_order is not None

    # At +50ms: walks L2 asks (0.05 @ 68002 + remainder @ 68010 -> > 68002)
    broker.on_market_update(Decimal("68001.0"), t0 + 50, bids, asks)
    assert broker.open_position is not None
    assert broker.open_position.entry_price > Decimal("68002.0")
    assert broker.total_fees_usd > Decimal("0")

    # Take-profit hit closes with realistic exit fee
    closed = broker.on_market_update(Decimal("68200.0"), t0 + 5000, bids, asks)
    assert closed is not None
    assert closed.exit_reason == "TAKE_PROFIT"
    assert ledger_file.exists()

    # Verify capture JSONL round-trip & strict insufficient-sample rejection
    runner = HvnLivePaperRunner(
        engine=HvnAbsorptionEngine(HvnAbsorptionConfig(symbol="BTCUSDT")),
        broker=broker,
        record_capture=True,
    )
    # Redirect capture to tmp_path by monkeypatching DATA_DIR not needed; test load_captured_events directly
    cap = tmp_path / "cap.jsonl"
    cap.write_text(
        '{"type":"depth","ts":1700000000000,"bids":[["68000","2"]],"asks":[["68001","2"]]}\n'
        '{"type":"trade","id":1,"ts":1700000000100,"p":"68000.5","q":"1.0","m":false}\n',
        encoding="utf-8",
    )
    loaded = load_captured_events(str(cap))
    assert len(loaded) == 1
    assert loaded[0].top_bids[0][0] == Decimal("68000")

    sparse_audit = run_near_reality_audit(loaded, HvnAbsorptionConfig(), data_source_label="TINY_SAMPLE")
    assert sparse_audit["passed_gate"] is False
    assert sparse_audit["verdict"] == "INSUFFICIENT_SAMPLE"
    assert runner.get_status()["pc_paper_only"] is True

    # Verify live chart overlay (POC, VAH/VAL, L2 heatmap & footprint flow history)
    runner.process_depth_payload([["68000", "3.0"], ["67999", "2.0"]], [["68001", "2.0"], ["68005", "10.0"]], t0 + 1000)
    # Zero-price / zero-qty malformed WS events must be ignored cleanly without corrupting ATR or triggering SL
    runner.process_trade_payload(_make_trade(t0 + 1200, "0", "0", is_sell=False, tid=899))
    for k in range(12):
        px = "68000.0" if k < 8 else "68004.0"
        runner.process_trade_payload(_make_trade(t0 + 1500 + k * 200, px, "2.5" if k < 8 else "0.5", is_sell=(k % 2 == 1), tid=900 + k))
    ov = runner.get_chart_overlay()
    assert ov["profile"]["poc_price"] is not None
    assert Decimal(ov["profile"]["val_price"]) <= Decimal(ov["profile"]["poc_price"]) <= Decimal(ov["profile"]["vah_price"])
    assert len(ov["heatmap_history"]) >= 1
    assert len(ov["flow_history"]) >= 1
    assert len(ov["flow_totals"]["tiers"]) == 5


def test_hvn_contra_mode_flips_direction_with_identical_guardrails():
    """Verify HVN Contra Mode keeps all 3-gate guardrails & R:R geometry, flipping only SHORT <-> LONG."""
    t0 = 1_700_000_000_000
    base_kwargs = dict(
        symbol="BTCUSDT",
        wall_lifetime_ms=1000,
        absorption_efficiency_min=0.8,
        min_rr_ratio=Decimal("1.5"),
        enable_regime_filter=False,
    )

    # Case 1: Ask wall + buyer absorption (standard SHORT -> contra LONG)
    eng_std = HvnAbsorptionEngine(config=HvnAbsorptionConfig(**base_kwargs, contra_mode=False))
    eng_con = HvnAbsorptionEngine(config=HvnAbsorptionConfig(**base_kwargs, contra_mode=True))
    bids = [(Decimal(str(68418 - i)), Decimal("2.0")) for i in range(10)]
    asks = [(Decimal("68420.0"), Decimal("2.0")), (Decimal("68425.0"), Decimal("12.0"))] + [
        (Decimal(str(68426 + i)), Decimal("2.0")) for i in range(8)
    ]
    for eng in (eng_std, eng_con):
        _seed_profile_and_book(eng, t0)
        eng.on_depth(bids, asks, t0 + 100_000)
        eng.on_depth(bids, asks, t0 + 101_500)

    sig_std = sig_con = None
    for k in range(6):
        tr = _make_trade(t0 + 101_600 + k * 200, "68420.0" if k % 2 == 0 else "68421.0", "6.0", is_sell=False, tid=500 + k)
        sig_std = sig_std or eng_std.on_trade(tr)
        sig_con = sig_con or eng_con.on_trade(tr)

    assert sig_std is not None and sig_con is not None
    assert sig_std.direction == "SHORT"
    assert sig_con.direction == "LONG"
    assert sig_con.entry_price == sig_std.entry_price
    assert sig_con.timestamp_ms == sig_std.timestamp_ms
    assert abs(sig_con.entry_price - sig_con.stop_loss) == abs(sig_std.stop_loss - sig_std.entry_price)
    assert abs(sig_con.take_profit - sig_con.entry_price) == abs(sig_std.entry_price - sig_std.take_profit)
    assert sig_con.reward_risk_ratio == sig_std.reward_risk_ratio
    assert sig_con.stop_loss < sig_con.entry_price < sig_con.take_profit
    assert "[CONTRA]" in sig_con.rationale
    assert eng_con.to_trade_ticket(sig_con, Decimal("10000.00")).side == "BUY"

    # Case 2: Bid wall + seller absorption (standard LONG -> contra SHORT)
    eng_std2 = HvnAbsorptionEngine(config=HvnAbsorptionConfig(**base_kwargs, contra_mode=False))
    eng_con2 = HvnAbsorptionEngine(config=HvnAbsorptionConfig(**base_kwargs, contra_mode=True))
    bids2 = [(Decimal("68000.0"), Decimal("2.0")), (Decimal("67995.0"), Decimal("12.0"))] + [
        (Decimal(str(67994 - i)), Decimal("2.0")) for i in range(8)
    ]
    asks2 = [(Decimal(str(68002 + i)), Decimal("2.0")) for i in range(10)]
    for eng in (eng_std2, eng_con2):
        _seed_profile_and_book(eng, t0)
        eng.on_depth(bids2, asks2, t0 + 100_000)
        eng.on_depth(bids2, asks2, t0 + 101_500)

    sig_std2 = sig_con2 = None
    for k in range(6):
        tr = _make_trade(t0 + 101_600 + k * 200, "68000.0" if k % 2 == 0 else "67999.0", "6.0", is_sell=True, tid=600 + k)
        sig_std2 = sig_std2 or eng_std2.on_trade(tr)
        sig_con2 = sig_con2 or eng_con2.on_trade(tr)

    assert sig_std2 is not None and sig_con2 is not None
    assert sig_std2.direction == "LONG"
    assert sig_con2.direction == "SHORT"
    assert sig_con2.entry_price == sig_std2.entry_price
    assert abs(sig_con2.stop_loss - sig_con2.entry_price) == abs(sig_std2.entry_price - sig_std2.stop_loss)
    assert abs(sig_con2.entry_price - sig_con2.take_profit) == abs(sig_std2.take_profit - sig_std2.entry_price)
    assert sig_con2.reward_risk_ratio == sig_std2.reward_risk_ratio
    assert sig_con2.take_profit < sig_con2.entry_price < sig_con2.stop_loss
    assert eng_con2.to_trade_ticket(sig_con2, Decimal("10000.00")).side == "SELL"


def test_high_winrate_preset_widens_micro_stops_and_caps_tp():
    """Verify HIGH_WINRATE preset enforces min_stop_pct floor and harvests near target_rr_ratio."""
    cfg = HvnAbsorptionConfig(symbol="BTCUSDT", enable_regime_filter=False).apply_preset("HIGH_WINRATE")
    assert cfg.preset == "HIGH_WINRATE"
    assert cfg.target_rr_ratio == Decimal("1.25")
    assert cfg.min_stop_pct == Decimal("0.0018")

    engine = HvnAbsorptionEngine(config=cfg)
    t0 = 1_700_000_000_000
    _seed_profile_and_book(engine, t0)

    bids = [(Decimal(str(68418 - i)), Decimal("2.0")) for i in range(10)]
    asks = [(Decimal("68420.0"), Decimal("2.0")), (Decimal("68425.0"), Decimal("14.0"))] + [
        (Decimal(str(68426 + i)), Decimal("2.0")) for i in range(8)
    ]
    engine.on_depth(bids, asks, t0 + 100_000)
    engine.on_depth(bids, asks, t0 + 102_500)

    sig = None
    for k in range(6):
        s = engine.on_trade(_make_trade(t0 + 102_600 + k * 200, "68420.0" if k % 2 == 0 else "68421.0", "6.0", is_sell=False, tid=700 + k))
        if s is not None:
            sig = s
            break

    assert sig is not None
    min_expected_stop = sig.entry_price * Decimal("0.0018")
    assert (sig.stop_loss - sig.entry_price) >= min_expected_stop.quantize(Decimal("0.1"))
    assert sig.reward_risk_ratio == Decimal("1.25")


def test_paper_reality_assessment_zero_false_hope(tmp_path):
    """Verify paper reality assessment rejects small samples, bleeding, and stress-fragile edges."""
    from src.quant.strategies.hvn_absorption.paper_runner import ClosedPaperTrade, NearRealityPaperBroker

    broker = NearRealityPaperBroker(initial_equity=Decimal("1000.00"), ledger_path=str(tmp_path / "l.json"))
    ra0 = broker.assess_live_paper_reality()
    assert ra0["verdict"] == "AWAITING_TRADES"
    assert ra0["ready_for_live"] is False

    # 1 winning trade (100% naive WR) MUST NOT give false hope
    broker.closed_trades.appendleft(ClosedPaperTrade(
        position_id="T1", symbol="BTCUSDT", direction="SHORT",
        entry_price="68000.0", exit_price="67850.0", quantity="0.08",
        gross_pnl_usd="12.0000", fees_usd="5.4400", slippage_usd="0.5000",
        net_pnl_usd="6.5600", exit_reason="TAKE_PROFIT",
        opened_ts_ms=1000, closed_ts_ms=2000, latency_ms=25,
    ))
    broker.equity = Decimal("1006.56")
    ra1 = broker.assess_live_paper_reality()
    assert ra1["verdict"] == "UNPROVEN_SAMPLE"
    assert ra1["ready_for_live"] is False
    assert ra1["wilson_wr_lower_pct"] < 30.0
    assert any("too small" in b.lower() for b in ra1["hard_blockers"])

    # 25 tiny wins (0.50 net each on 5000 notional) must FAIL stress test (2bps drag = $1.00/trade -> negative)
    broker_fragile = NearRealityPaperBroker(initial_equity=Decimal("1000.00"), ledger_path=str(tmp_path / "l2.json"))
    for i in range(25):
        broker_fragile.closed_trades.appendleft(ClosedPaperTrade(
            position_id=f"F{i}", symbol="BTCUSDT", direction="LONG",
            entry_price="50000.0", exit_price="50050.0", quantity="0.1",
            gross_pnl_usd="5.0000", fees_usd="4.5000", slippage_usd="0.2000",
            net_pnl_usd="0.5000", exit_reason="TAKE_PROFIT",
            opened_ts_ms=1000 + i * 1000, closed_ts_ms=1500 + i * 1000, latency_ms=25,
        ))
    broker_fragile.equity = Decimal("1012.50")
    ra_fragile = broker_fragile.assess_live_paper_reality()
    assert ra_fragile["verdict"] == "FAIL_FRICTION_FRAGILE"
    assert ra_fragile["ready_for_live"] is False
    assert Decimal(ra_fragile["stressed_net_pnl_usd"]) < Decimal("0")

    # 25 strong trades (19 wins +$10 net, 6 losses -$6 net) passes all gates cleanly
    broker_pass = NearRealityPaperBroker(initial_equity=Decimal("1000.00"), ledger_path=str(tmp_path / "l3.json"))
    for i in range(25):
        is_loss = (i % 4 == 3) and i < 24  # 6 losses, 19 wins -> 76% WR
        net = "-6.0000" if is_loss else "10.0000"
        gross = "-2.0000" if is_loss else "14.0000"
        reason = "STOP_LOSS" if is_loss else "TAKE_PROFIT"
        broker_pass.closed_trades.appendleft(ClosedPaperTrade(
            position_id=f"P{i}", symbol="BTCUSDT", direction="SHORT",
            entry_price="50000.0", exit_price="49860.0", quantity="0.06",
            gross_pnl_usd=gross, fees_usd="3.0000", slippage_usd="0.1000",
            net_pnl_usd=net, exit_reason=reason,
            opened_ts_ms=1000 + i * 1000, closed_ts_ms=1500 + i * 1000, latency_ms=25,
        ))
    broker_pass.equity = Decimal("1154.00")
    broker_pass.max_drawdown_usd = Decimal("6.00")
    ra_pass = broker_pass.assess_live_paper_reality()
    assert ra_pass["verdict"] == "LIVE_CANDIDATE_MICRO_ONLY"
    assert ra_pass["ready_for_live"] is True
    assert Decimal(ra_pass["stressed_net_pnl_usd"]) > Decimal("0")
    assert ra_pass["wilson_wr_lower_pct"] > ra_pass["breakeven_wr_pct"]

    # Strict isolation: CONTRA: ON and CONTRA: OFF assessments must NEVER be merged
    broker_mix = NearRealityPaperBroker(initial_equity=Decimal("1000.00"), ledger_path=str(tmp_path / "l4.json"))
    broker_mix.closed_trades.appendleft(ClosedPaperTrade(
        position_id="OFF-1", symbol="BTCUSDT", direction="SHORT",
        entry_price="50000.0", exit_price="50100.0", quantity="0.06",
        gross_pnl_usd="-6.0000", fees_usd="3.0000", slippage_usd="0.1000",
        net_pnl_usd="-9.0000", exit_reason="STOP_LOSS",
        opened_ts_ms=1000, closed_ts_ms=2000, latency_ms=25, contra_mode=False,
    ))
    broker_mix.closed_trades.appendleft(ClosedPaperTrade(
        position_id="ON-1", symbol="BTCUSDT", direction="LONG",
        entry_price="50000.0", exit_price="50200.0", quantity="0.06",
        gross_pnl_usd="12.0000", fees_usd="3.0000", slippage_usd="0.1000",
        net_pnl_usd="9.0000", exit_reason="TAKE_PROFIT",
        opened_ts_ms=3000, closed_ts_ms=4000, latency_ms=25, contra_mode=True,
    ))
    summary_on = broker_mix.get_summary(active_contra_mode=True)
    assert summary_on["reality_assessment_contra_on"]["scope"] == "CONTRA_ON"
    assert summary_on["reality_assessment_contra_on"]["trades_count"] == 1
    assert summary_on["reality_assessment_contra_on"]["net_pnl_usd"] == "9.00"
    assert summary_on["reality_assessment_contra_off"]["scope"] == "CONTRA_OFF"
    assert summary_on["reality_assessment_contra_off"]["trades_count"] == 1
    assert summary_on["reality_assessment_contra_off"]["net_pnl_usd"] == "-9.00"
    assert summary_on["reality_assessment"]["scope"] == "CONTRA_ON"


def test_xagusdt_commodity_registry_and_smc_asymmetric_rebel():
    """Verify XAGUSDT symbol precision, SMC_ASYMMETRIC_REBEL Bull/Bear signals, and circuit breakers."""
    from src.quant.config import ALL_SUPPORTED_SYMBOLS
    from src.quant.strategies.hvn_absorption import (
        HourlyBar,
        SmcAsymmetricRebelEvaluator,
    )

    assert "XAGUSDT" in ALL_SUPPORTED_SYMBOLS
    xag = ALL_SUPPORTED_SYMBOLS["XAGUSDT"]
    assert xag.price_precision == 2
    assert xag.quantity_precision == 3
    assert xag.min_quantity == Decimal("0.001")
    assert xag.quantize_price(Decimal("46.456")) == Decimal("46.46")

    cfg = HvnAbsorptionConfig(symbol="XAGUSDT").apply_preset("SMC_ASYMMETRIC_REBEL")
    assert cfg.use_smc_rebel_1h is True
    assert cfg.max_risk_per_trade_pct == Decimal("0.0075")

    ev = SmcAsymmetricRebelEvaluator(symbol="ETHUSDT")
    # Warm-up guard (< 805 bars)
    sig_warm, snap_warm = ev.evaluate_closed_bars([])
    assert sig_warm is None
    assert snap_warm.regime == "WARMING_UP"

    # Build 860 rising hourly bars for BULL_REBEL, then a panic sweep bar below VAL & -1.8sigma with bullish reclaim
    bars = []
    t0 = 1_700_000_000_000
    px = Decimal("1000.00")
    for i in range(850):
        px = Decimal("1000.00") + Decimal(i) * Decimal("0.50")
        bars.append(HourlyBar(t0 + i * 3600_000, px - Decimal("1"), px + Decimal("2"), px - Decimal("2"), px, Decimal("100")))
    # Pull back steadily for 10 bars so RSI drops < 45 while staying well above rising EMA800
    for k in range(10):
        c = px - Decimal((k + 1) * 4)
        bars.append(HourlyBar(t0 + (850 + k) * 3600_000, c + Decimal("2"), c + Decimal("3"), c - Decimal("2"), c, Decimal("120")))
    # Final bar: deep panic sweep wick below VAL & -1.8sigma, bullish reclaim close > open
    sweep_close = c + Decimal("3")
    bars.append(HourlyBar(t0 + 860 * 3600_000, sweep_close - Decimal("4"), sweep_close + Decimal("1"), c - Decimal("45"), sweep_close, Decimal("300")))

    sig_bull, snap_bull = ev.evaluate_closed_bars(bars, allow_repeat_bar=True)
    assert snap_bull.regime == "BULL_REBEL"
    assert sig_bull is not None
    assert sig_bull.direction == "LONG"
    assert sig_bull.stop_loss < sig_bull.entry_price < sig_bull.take_profit
    assert isinstance(sig_bull.entry_price, Decimal)

    # Circuit breaker test: -2.5% daily loss MUST block entries
    sig_cb, snap_cb = ev.evaluate_closed_bars(bars, daily_pnl_pct=Decimal("-2.6"), allow_repeat_bar=True)
    assert sig_cb is None
    assert snap_cb.circuit_breaker_tripped is True

    # Build 860 falling hourly bars for BEAR_SHORT -> breakdown below VAL with ADX >= 20
    ev_bear = SmcAsymmetricRebelEvaluator(symbol="XAGUSDT")
    b_bars = []
    for i in range(860):
        p = Decimal("80.00") - Decimal(i) * Decimal("0.04")
        b_bars.append(HourlyBar(t0 + i * 3600_000, p + Decimal("0.1"), p + Decimal("0.2"), p - Decimal("0.2"), p, Decimal("500")))
    # Prior bar inside VA, final bar breaks cleanly below VAL
    last_p = b_bars[-1].close
    b_bars.append(HourlyBar(t0 + 860 * 3600_000, last_p + Decimal("0.5"), last_p + Decimal("0.6"), last_p + Decimal("0.2"), last_p + Decimal("0.4"), Decimal("500")))
    b_bars.append(HourlyBar(t0 + 861 * 3600_000, last_p + Decimal("0.2"), last_p + Decimal("0.3"), last_p - Decimal("3.0"), last_p - Decimal("2.8"), Decimal("900")))
    sig_bear, snap_bear = ev_bear.evaluate_closed_bars(b_bars, allow_repeat_bar=True)
    assert snap_bear.regime == "BEAR_SHORT"
    assert sig_bear is not None
    assert sig_bear.direction == "SHORT"
    assert sig_bear.take_profit < sig_bear.entry_price < sig_bear.stop_loss


def test_tri_lens_v3_cluster_cap_miniticker_and_418_backoff(tmp_path):
    """Verify HVN v3.0 cluster-isolated concurrency, @miniTicker SL/TP exits, shadow nano tags, and shared 418 backoff."""
    from src.quant.shared_market_cache import (
        get_binance_backoff_status,
        is_binance_ip_backed_off,
        record_binance_rate_limit_ban,
        reset_binance_backoff,
    )
    from src.quant.strategies.hvn_absorption import (
        HvnAbsorptionConfig,
        HvnAbsorptionEngine,
        HvnLivePaperRunner,
        NearRealityPaperBroker,
        TradeSignal,
        HvnZone,
        DomWallStatus,
        AbsorptionEvent,
    )

    # 1. Shared 418 backoff circuit breaker
    reset_binance_backoff()
    assert is_binance_ip_backed_off() is False
    record_binance_rate_limit_ban(status_code=418, retry_after_sec=90)
    st = get_binance_backoff_status()
    assert st["active"] is True
    assert st["remaining_sec"] > 0
    reset_binance_backoff()
    assert is_binance_ip_backed_off() is False

    # 2. Cluster-isolated concurrency: max 1 CRYPTO + max 1 METALS (2 total)
    cfg = HvnAbsorptionConfig(symbol="ETHUSDT").apply_preset("TRI_LENS_SMC_V3")
    assert cfg.use_smc_rebel_1h is True
    assert cfg.max_concurrent_positions == 2
    assert cfg.max_per_cluster_positions == 1

    broker = NearRealityPaperBroker(
        initial_equity=Decimal("1000.00"),
        latency_ms=0,
        fee_mode="MAKER_EDGE",
        ledger_path=str(tmp_path / "v3_ledger.json"),
    )
    runner = HvnLivePaperRunner(engine=HvnAbsorptionEngine(config=cfg), broker=broker, record_capture=False)

    def _sig(sym: str, direction: str, entry: str, sl: str, tp: str, tag: str) -> TradeSignal:
        e, s, t = Decimal(entry), Decimal(sl), Decimal(tp)
        z = HvnZone(e, e, e, Decimal("10"), 2.0, "RESISTANCE")
        w = DomWallStatus("ASK", e, Decimal("10"), Decimal("2"), 5.0, 2000, 0.0, 0.85, True, False, "ok")
        a = AbsorptionEvent(direction, Decimal("-10"), Decimal("10"), Decimal("1"), 2.0, 0.5, True, tag)
        return TradeSignal(sym, direction, e, s, t, Decimal("2.00"), Decimal("0.8"), z, w, a, 1_700_000_000_000, f"[SMC_REBEL:{tag}]")

    # Open 1st CRYPTO position (ETHUSDT)
    o_eth = broker.submit_signal(
        _sig("ETHUSDT", "SHORT", "1500.00", "1550.00", "1400.00", "BEAR_VAL_BREAKDOWN"),
        Decimal("0.0075"),
        max_leverage_cap=Decimal("3"),
        max_concurrent_positions=2,
        max_per_cluster_positions=1,
        nano_meta={"nano_tag": "NANO_CONFIRMED", "dom_score": 0.82, "is_spoofed": False, "absorption_aligned": True},
    )
    assert o_eth is not None

    # 2nd CRYPTO position (SOLUSDT) MUST be blocked by cluster cap
    o_sol = broker.submit_signal(
        _sig("SOLUSDT", "SHORT", "60.00", "63.00", "54.00", "BEAR_VAL_BREAKDOWN"),
        Decimal("0.0075"),
        max_leverage_cap=Decimal("3"),
        max_concurrent_positions=2,
        max_per_cluster_positions=1,
    )
    assert o_sol is None

    # 1st METALS position (XAGUSDT) MUST be allowed concurrently (uncorrelated cluster)
    o_xag = broker.submit_signal(
        _sig("XAGUSDT", "SHORT", "46.00", "47.00", "44.00", "BEAR_BOUNCE_TRAP"),
        Decimal("0.0075"),
        max_leverage_cap=Decimal("3"),
        max_concurrent_positions=2,
        max_per_cluster_positions=1,
        nano_meta={"nano_tag": "MINITICKER_BASKET", "dom_score": 0.0, "is_spoofed": False, "absorption_aligned": False},
    )
    assert o_xag is not None

    # Fill XAGUSDT & close at Take-Profit via lightweight @miniTicker stream (without changing focused chart symbol ETHUSDT)
    assert runner.process_miniticker_payload("XAGUSDT", Decimal("46.00"), 1_700_000_000_100) is None
    assert "XAGUSDT" in broker.open_positions
    closed_xag = runner.process_miniticker_payload("XAGUSDT", Decimal("43.95"), 1_700_000_005_000)
    assert closed_xag is not None
    assert closed_xag.symbol == "XAGUSDT"
    assert closed_xag.cluster == "METALS"
    assert closed_xag.setup_tag == "BEAR_BOUNCE_TRAP"
    assert closed_xag.nano_tag == "MINITICKER_BASKET"
    assert closed_xag.exit_reason == "TAKE_PROFIT"
    assert Decimal(closed_xag.net_pnl_usd) > Decimal("0")
    assert "XAGUSDT" not in broker.open_positions
    assert "ETHUSDT" in broker.pending_orders

    # Verify Tri-Lens process_trade_payload runs cleanly (ingest_trade, zero AttributeError, zero phantom 15s signals)
    assert runner.process_trade_payload(_make_trade(1_700_000_006_000, "1500.00", "2.5", is_sell=True, tid=901)) is None
    assert runner._ticks_received == 1
    assert "ETHUSDT" in broker.open_positions






