from decimal import Decimal
from src.quant.neon_strategy import (
    compute_live_forensic_audit,
    build_neon_equity_curve,
    load_neon_config,
)
from src.quant.neon_telemetry_metrics import (
    build_real_dynamic_state,
    build_real_reality_gap,
)


def test_forensic_audit_flat_schema_and_live_trades():
    sample_trades = [
        {"symbol": "SOLUSDT", "side": "BUY", "realized_pnl_usd": 4.50, "commission_usd": 0.12, "entry_time": "2026-12-06T16:00:00Z"},
        {"symbol": "NVDAUSDT", "side": "BUY", "realized_pnl_usd": 3.20, "commission_usd": 0.10, "entry_time": "2026-12-07T10:30:00Z"},
        {"symbol": "LINKUSDT", "side": "SELL", "realized_pnl_usd": -1.80, "commission_usd": 0.09, "entry_time": "2026-12-07T18:00:00Z"},
    ]
    audit = compute_live_forensic_audit(live_trades=sample_trades)
    for k in ("baseline", "neon_counterfactual", "neon_anti_noise", "progression", "session_alpha", "duration_alpha", "symbol_rankings", "symbol_breakdown", "key_findings"):
        assert k in audit, f"Missing key {k}"
    assert audit["baseline"]["trades"] == 3
    assert len(audit["symbol_rankings"]) == 3
    tiers = {r["symbol"]: r["tier"] for r in audit["symbol_rankings"]}
    assert tiers["SOLUSDT"] == "CORE_TIER_1"
    assert tiers["NVDAUSDT"] == "TRADFI_EQUITY"


def test_dynamic_state_and_reality_gap_real_metrics():
    cfg = load_neon_config()
    trades = [
        {"symbol": "SOLUSDT", "side": "BUY", "realized_pnl_usd": 3.0, "commission_usd": 0.1, "notional_usd": 50.0, "exit_time": "2026-12-06T10:00:00Z"},
        {"symbol": "ETHUSDT", "side": "SELL", "realized_pnl_usd": -1.2, "commission_usd": 0.1, "notional_usd": 50.0, "exit_time": "2026-12-06T14:00:00Z"},
        {"symbol": "NVDAUSDT", "side": "BUY", "realized_pnl_usd": 2.4, "commission_usd": 0.08, "notional_usd": 49.0, "exit_time": "2026-12-07T16:00:00Z"},
    ]
    dyn = build_real_dynamic_state(cfg=cfg, live_trades=trades, current_equity_usd=Decimal("196.34"), aws_synced=True)
    assert dyn["aws_synced"] is True
    assert dyn["bleed_telemetry"]["total_trades_observed"] == 3
    assert dyn["bleed_telemetry"]["consecutive_losses"] == 0
    assert len(dyn["bleed_telemetry"]["symbol_health"]) == 3
    assert "tradfi_watch" in dyn["active_defenses"]

    rg = build_real_reality_gap(cfg=cfg, live_trades=trades, aws_synced=True)
    assert rg["has_live_data"] is True
    assert rg["observed"]["trades"] == 3
    assert rg["observed"]["wins"] == 2
    assert len(rg["rows"]) == 4


def test_equity_curve_real_bar_by_bar_not_hardcoded_12pct():
    eq = build_neon_equity_curve(scope="BTCUSDT", initial_equity=200.0, mirror_bull=False)
    assert eq["bars_plotted"] >= 100
    assert eq["summary"]["bh_final_return_pct"] != -12.0
    times = [p["time_ms"] for p in eq["series"]]
    assert times == sorted(times) and len(set(times)) == len(times)
