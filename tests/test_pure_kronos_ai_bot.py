"""
tests/test_pure_kronos_ai_bot.py — Phase 1 Verification Suite for Pure Kronos-AI Bot Core.

Verifies:
1. Fail-closed behavior when model is unloaded (zero synthetic momentum fallback).
2. Strict Decimal financial math across cone, brackets, probabilities, and Net EV.
3. Conservative first-passage replay (same-bar SL & TP touch counts as SL-first).
4. 6-gate qualification & rejection (consensus, fee hurdle, R:R, dispersion, news/funding).
5. Signed KronosSignalPacket HMAC integrity & TTL expiry checks.
6. Real cached NeoQuasar/Kronos-mini raw multi-path rollout (shape & non-collapsed trajectories).
"""

from decimal import Decimal
import time

import numpy as np
import pandas as pd
import pytest

from src.quant.kronos_ai_bot.distribution_engine import (
    KronosModelRegistry,
    PureKronosEngine,
    evaluate_paths_to_signal,
    simulate_first_passage,
)
from src.quant.kronos_ai_bot.models import (
    HygieneStatus,
    KronosBotConfig,
    KronosSignalPacket,
    ZERO,
)


def _make_closed_df(n: int = 120, base: float = 90000.0) -> pd.DataFrame:
    ts = pd.date_range("2026-01-01 00:00:00", periods=n, freq="1h")
    rng = np.random.default_rng(42)
    rets = rng.normal(0.0002, 0.004, size=n)
    closes = base * np.cumprod(1.0 + rets)
    opens = np.concatenate([[base], closes[:-1]])
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.001, 0.004, size=n))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.001, 0.004, size=n))
    vols = rng.uniform(500.0, 2000.0, size=n)
    amts = vols * closes
    return pd.DataFrame({
        "timestamps": ts,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
        "amount": amts,
    })


def _make_directional_paths(
    n_paths: int = 32,
    horizon: int = 12,
    spot: float = 100.0,
    drift_per_bar: float = 0.0025,
    noise_scale: float = 0.002,
    seed: int = 7,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    paths = np.zeros((n_paths, horizon, 6), dtype=np.float64)
    for s in range(n_paths):
        p = spot
        for t in range(horizon):
            r = drift_per_bar + rng.normal(0.0, noise_scale)
            o = p
            c = p * (1.0 + r)
            h = max(o, c) * (1.0 + abs(rng.normal(0.0, noise_scale * 0.5)))
            l = min(o, c) * (1.0 - abs(rng.normal(0.0, noise_scale * 0.5)))
            paths[s, t, 0] = o
            paths[s, t, 1] = h
            paths[s, t, 2] = l
            paths[s, t, 3] = c
            paths[s, t, 4] = 1000.0
            paths[s, t, 5] = 1000.0 * c
            p = c
    return paths


def test_fail_closed_when_model_unloaded():
    registry = KronosModelRegistry(device="cpu")
    engine = PureKronosEngine(registry=registry, config=KronosBotConfig(model_mode="mini"))
    df = _make_closed_df(100)
    results = engine.evaluate_watchlist({"BTCUSDT": df})
    assert len(results) == 1
    ev = results[0]
    assert ev.provenance == "UNLOADED"
    assert ev.direction == "FLAT"
    assert ev.qualified is False
    assert ev.veto_reason == "MODEL_UNLOADED"
    assert isinstance(ev.spot_price, Decimal)


def test_first_passage_same_bar_tie_is_conservative_sl():
    # Single path whose bar 0 touches BOTH SL (98) and TP (104) around entry 100
    paths = np.zeros((1, 4, 6), dtype=np.float64)
    paths[0, 0] = [100.0, 105.0, 97.0, 103.0, 100.0, 10000.0]
    paths[0, 1:] = [103.0, 104.0, 102.0, 103.5, 100.0, 10000.0]

    fp = simulate_first_passage(
        sample_paths=paths,
        direction="LONG",
        entry_price=Decimal("100.00"),
        stop_loss=Decimal("98.00"),
        take_profit=Decimal("104.00"),
        cfg=KronosBotConfig(),
    )
    assert fp.p_sl == Decimal("1.0000")
    assert fp.p_tp == Decimal("0.0000")
    assert fp.ev_net_pct < ZERO


def test_strong_bullish_cone_qualifies_and_signs_packet():
    cfg = KronosBotConfig()
    paths = _make_directional_paths(n_paths=32, horizon=12, spot=100.0, drift_per_bar=0.0028, noise_scale=0.0022)
    f_ts = pd.date_range("2026-01-10 01:00:00", periods=12, freq="1h")

    ev = evaluate_paths_to_signal(
        symbol="SOLUSDT",
        spot_price=Decimal("100.00"),
        sample_paths=paths,
        future_timestamps=f_ts,
        cfg=cfg,
        model_ids=("kronos-mini", "kronos-small"),
        funding_rate_8h=Decimal("0.0001"),
    )
    assert ev.qualified is True
    assert ev.direction == "LONG"
    assert ev.p_dir >= cfg.min_consensus
    assert ev.rr_ratio >= cfg.min_rr_ratio
    assert ev.first_passage is not None
    assert ev.first_passage.ev_net_pct >= cfg.min_net_ev_pct
    assert isinstance(ev.entry_price, Decimal)
    assert isinstance(ev.stop_loss, Decimal)
    assert isinstance(ev.take_profit, Decimal)
    assert len(ev.cone) == 12
    assert all(isinstance(pt.p50, Decimal) for pt in ev.cone)

    # Signed packet verification
    pkt = KronosSignalPacket.from_evaluation(ev, horizon_hours=12, secret="test-key")
    ok, reason = pkt.verify(secret="test-key")
    assert ok is True and reason == "OK"

    # Tampered signature fails closed
    bad_pkt = KronosSignalPacket(**{**pkt.__dict__, "take_profit": pkt.take_profit + Decimal("1.00")})
    ok_bad, reason_bad = bad_pkt.verify(secret="test-key")
    assert ok_bad is False and reason_bad == "INVALID_SIGNATURE"

    # Expired TTL fails closed
    ok_exp, reason_exp = pkt.verify(secret="test-key", now_ms=pkt.generated_at_ms + (cfg.signal_ttl_sec + 10) * 1000)
    assert ok_exp is False and reason_exp == "PACKET_EXPIRED"


def test_split_cone_and_exogenous_shields_veto():
    cfg = KronosBotConfig()
    f_ts = pd.date_range("2026-01-10 01:00:00", periods=12, freq="1h")

    # 1. Split 50/50 ambiguous cone -> vetoed by DIRECTIONAL_CONSENSUS
    flat_paths = _make_directional_paths(n_paths=32, horizon=12, spot=100.0, drift_per_bar=0.0, noise_scale=0.005)
    ev_flat = evaluate_paths_to_signal(
        symbol="ETHUSDT",
        spot_price=Decimal("100.00"),
        sample_paths=flat_paths,
        future_timestamps=f_ts,
        cfg=cfg,
        model_ids=("kronos-mini",),
    )
    assert ev_flat.qualified is False
    assert ev_flat.veto_reason == "DIRECTIONAL_CONSENSUS"

    # 2. Strong cone during FOMC blackout -> vetoed by EXOGENOUS_SHIELD
    bull_paths = _make_directional_paths(n_paths=32, horizon=12, spot=100.0, drift_per_bar=0.0028, noise_scale=0.0022)
    ev_news = evaluate_paths_to_signal(
        symbol="ETHUSDT",
        spot_price=Decimal("100.00"),
        sample_paths=bull_paths,
        future_timestamps=f_ts,
        cfg=cfg,
        model_ids=("kronos-mini",),
        is_news_blackout=True,
        news_reason="FOMC blackout active",
    )
    assert ev_news.qualified is False
    assert ev_news.veto_reason == "EXOGENOUS_SHIELD"

    # 3. Prohibitive funding rate against LONG -> vetoed by EXOGENOUS_SHIELD
    ev_fund = evaluate_paths_to_signal(
        symbol="ETHUSDT",
        spot_price=Decimal("100.00"),
        sample_paths=bull_paths,
        future_timestamps=f_ts,
        cfg=cfg,
        model_ids=("kronos-mini",),
        funding_rate_8h=Decimal("0.0012"),
    )
    assert ev_fund.qualified is False
    assert ev_fund.veto_reason == "EXOGENOUS_SHIELD"


def test_real_cached_kronos_mini_raw_multipath_rollout():
    """Empirical check against real cached NeoQuasar/Kronos-mini checkpoint (read-only)."""
    registry = KronosModelRegistry(device="cpu")
    predictor = registry.load_model("kronos-mini", local_files_only=True)

    df = _make_closed_df(n=128, base=90000.0)
    x_ts = pd.to_datetime(df["timestamps"])
    y_ts = pd.Series(pd.date_range(start=x_ts.iloc[-1] + pd.Timedelta(hours=1), periods=4, freq="1h"))

    samples = predictor.predict_samples(
        df=df,
        x_timestamp=x_ts,
        y_timestamp=y_ts,
        pred_len=4,
        T=0.9,
        top_p=0.9,
        sample_count=4,
        verbose=False,
    )
    assert samples.shape == (4, 4, 6)
    assert np.isfinite(samples).all()
    # Stochastic sampling must preserve distinct paths (not collapsed to identical copies)
    assert float(np.std(samples[:, -1, 3])) > 0.0


def test_blueprint_api_fail_closed_and_aws_ingest_guard(tmp_path, monkeypatch):
    from flask import Flask
    from src.quant.kronos_ai_bot.bot_runner import PureKronosBotRunner
    from webui.kronos_bot_blueprint import create_kronos_bot_blueprint

    app = Flask(__name__)
    runner = PureKronosBotRunner(data_dir=str(tmp_path))
    app.register_blueprint(create_kronos_bot_blueprint(runner=runner))
    client = app.test_client()

    # 1. State starts UNLOADED_FLAT (fail-closed)
    r = client.get("/api/kronos-bot/state")
    assert r.status_code == 200
    st = r.get_json()["state"]
    assert st["bot_state"] == "UNLOADED_FLAT"
    assert st["execution_mode"] == "PC_PAPER"
    assert 0 <= st["next_candle_close_sec"] <= 3600

    # 2. Paper order strictly rejected without qualified live NEURAL signal
    r_ord = client.post("/api/kronos-bot/paper-order", json={"symbol": "BTCUSDT"})
    assert r_ord.status_code == 400
    assert r_ord.get_json()["success"] is False

    # 3. Knobs update persists cleanly
    r_knob = client.post("/api/kronos-bot/control", json={"action": "knobs", "knobs": {"horizon_bars": 16, "min_rr_ratio": "1.75"}})
    assert r_knob.status_code == 200
    assert r_knob.get_json()["state"]["config"]["horizon_bars"] == 16
    assert r_knob.get_json()["state"]["config"]["min_rr_ratio"] == "1.75"

    # 4. AWS live signal ingest hard-blocked on PC (AGENTS.md Invariant #8)
    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "PC")
    r_pc = client.post("/api/kronos-bot/aws-ingest", json={})
    assert r_pc.status_code == 403
    assert "AWS_EXCLUSIVE_LOCK" in r_pc.get_json()["error"]

    # 5. AWS ingest accepts valid signed NEURAL packet on AWS and rejects tampered one
    monkeypatch.setenv("KRONOS_INSTANCE_TAG", "AWS")
    monkeypatch.setenv("KRONOS_SIGNAL_SECRET", "unit-test-secret")
    paths = _make_directional_paths(n_paths=32, horizon=12, spot=100.0, drift_per_bar=0.0028, noise_scale=0.0022)
    f_ts = pd.date_range("2026-01-10 01:00:00", periods=12, freq="1h")
    ev = evaluate_paths_to_signal(
        symbol="SOLUSDT",
        spot_price=Decimal("100.00"),
        sample_paths=paths,
        future_timestamps=f_ts,
        cfg=KronosBotConfig(),
        model_ids=("kronos-mini", "kronos-small"),
    )
    pkt = KronosSignalPacket.from_evaluation(ev, horizon_hours=12, secret="unit-test-secret")
    r_ok = client.post("/api/kronos-bot/aws-ingest", json=pkt.to_dict())
    assert r_ok.status_code == 200
    assert r_ok.get_json()["accepted"] is True

    tampered = pkt.to_dict()
    tampered["side"] = "SELL"
    r_bad = client.post("/api/kronos-bot/aws-ingest", json=tampered)
    assert r_bad.status_code == 400
    assert "INVALID_SIGNATURE" in r_bad.get_json()["error"]


def test_rebuilt_neural_forecaster_template_has_zero_demo_artifacts():
    with open("webui/templates/index.html", "r", encoding="utf-8") as f:
        html = f.read()
    # New 5-zone Pure Kronos Dashboard elements present
    for expected_id in [
        'id="kb-state-pill"',
        'id="kb-watchlist-body"',
        'id="kb-hero-verdict"',
        'id="kb-canvas-static"',
        'id="kb-btn-paper-ticket"',
        'kronos_bot_dash.js',
        'kronos_bot_dash.css',
    ]:
        assert expected_id in html, f"Missing rebuilt dashboard element: {expected_id}"

    # Legacy fake/demo/HVN pollution removed from Neural Forecaster
    for banned in [
        "INDEX 83,280.2",
        "WALK-FORWARD 2/5",
        "replay 60.0",
        "opus 5.5 · SIM log",
        "ws-hvn-stream-btn",
        "agent-sim-log-stream",
    ]:
        assert banned not in html, f"Legacy demo/HVN artifact still present: {banned}"
