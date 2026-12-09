"""
src/quant/kronos_ai_bot/distribution_engine.py — Pure Multi-Path Kronos Distribution & 6-Gate Engine.

Core laws enforced:
1. ZERO synthetic momentum fallback: fails closed to FLAT when real Kronos weights are absent.
2. Strict Decimal financial math on all prices, brackets, fees, funding, probabilities, and EV.
3. Conservative first-passage barrier replay across all N simulated OHLC paths
   (same-bar SL & TP touch is conservatively counted as SL-first to prevent optimistic bias).
4. Read-only base checkpoints (AGENTS.md Invariant #3) and strict tail-slicing (Invariant #2).
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import logging
import statistics
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from src.quant.config import ALL_SUPPORTED_SYMBOLS, FuturesSymbolConfig
from src.quant.kronos_ai_bot.models import (
    ConePoint,
    FirstPassageStats,
    GateCheck,
    HygieneStatus,
    KronosAssetEvaluation,
    KronosBotConfig,
    MODEL_CATALOG,
    ONE,
    Q4,
    Q6,
    ZERO,
    d,
    q_dec,
)

logger = logging.getLogger("kronos.ai_bot.engine")


class KronosModelRegistry:
    """Thread-safe, strictly read-only registry for cached HuggingFace Kronos checkpoints."""

    def __init__(self, device: str = "cpu"):
        self.device = device
        self._lock = threading.Lock()
        self._predictors: Dict[str, object] = {}
        self._loaded_meta: Dict[str, Dict] = {}

    def is_loaded(self, model_key: str) -> bool:
        return model_key in self._predictors

    def get_predictor(self, model_key: str):
        return self._predictors.get(model_key)

    def load_model(self, model_key: str, device: Optional[str] = None, local_files_only: bool = False):
        if model_key not in MODEL_CATALOG:
            raise ValueError(f"Unsupported Kronos model key: {model_key}")
        target_device = device or self.device
        with self._lock:
            if model_key in self._predictors:
                return self._predictors[model_key]
            from model import Kronos, KronosPredictor, KronosTokenizer

            spec = MODEL_CATALOG[model_key]
            t0 = time.perf_counter()
            tokenizer = KronosTokenizer.from_pretrained(spec["tokenizer_id"], local_files_only=local_files_only)
            model = Kronos.from_pretrained(spec["model_id"], local_files_only=local_files_only)
            predictor = KronosPredictor(
                model=model,
                tokenizer=tokenizer,
                device=target_device,
                max_context=spec["context_length"],
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            self._predictors[model_key] = predictor
            self._loaded_meta[model_key] = {
                **spec,
                "device": str(predictor.device),
                "load_ms": elapsed_ms,
                "loaded_at_ms": int(time.time() * 1000),
            }
            logger.info("Loaded read-only %s (%s) on %s in %dms", spec["name"], spec["params"], predictor.device, elapsed_ms)
            return predictor

    def status(self) -> Dict:
        return {
            "device": self.device,
            "loaded_models": list(self._loaded_meta.values()),
            "any_loaded": len(self._predictors) > 0,
        }


def _quantize_price(price: Decimal, sym_cfg: Optional[FuturesSymbolConfig]) -> Decimal:
    if sym_cfg is not None:
        return sym_cfg.quantize_price(price)
    return price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def simulate_first_passage(
    sample_paths: np.ndarray,
    direction: str,
    entry_price: Decimal,
    stop_loss: Decimal,
    take_profit: Decimal,
    cfg: KronosBotConfig,
    funding_rate_8h: Decimal = ZERO,
    horizon_hours: int = 12,
) -> FirstPassageStats:
    """
    Chronologically replay [entry, SL, TP] across all N simulated OHLC trajectories.
    sample_paths shape: (N, H, 6) with columns [open, high, low, close, volume, amount].

    Conservative rule: if a single candle's [low, high] touches BOTH SL and TP,
    count it as SL-first so we never inflate win probability.
    """
    n_paths, horizon, _ = sample_paths.shape
    if n_paths == 0 or horizon == 0 or entry_price <= ZERO:
        return FirstPassageStats(
            sample_count=0,
            p_tp=ZERO,
            p_sl=ZERO,
            p_timeout=ZERO,
            avg_timeout_return_pct=ZERO,
            expected_gross_return_pct=ZERO,
            roundtrip_cost_pct=ZERO,
            ev_net_pct=ZERO,
            path_return_std_pct=ZERO,
        )

    # Cost model (Maker entry + Limit TP on wins; Maker entry + Taker SL on losses/timeouts)
    # Plus expected funding carry across horizon_hours (8h intervals)
    funding_periods = Decimal(str(horizon_hours)) / Decimal("8")
    # Positive funding hurts LONG, helps SHORT; negative funding hurts SHORT, helps LONG
    signed_funding_cost = funding_rate_8h * funding_periods if direction == "LONG" else (-funding_rate_8h * funding_periods)
    # Only count funding drag conservatively (cap funding rebate benefit at 0 so we never trade solely for rebates)
    funding_drag = max(ZERO, signed_funding_cost)

    cost_tp = (cfg.maker_fee_rate * Decimal("2")) + cfg.est_slippage_rate + funding_drag
    cost_sl = cfg.maker_fee_rate + cfg.taker_fee_rate + (cfg.est_slippage_rate * Decimal("2")) + funding_drag
    cost_to = cfg.maker_fee_rate + cfg.taker_fee_rate + (cfg.est_slippage_rate * Decimal("2")) + funding_drag

    tp_hits = 0
    sl_hits = 0
    timeouts = 0
    tp_bars: List[int] = []
    sl_bars: List[int] = []
    timeout_returns: List[Decimal] = []
    path_gross_returns: List[Decimal] = []
    path_net_returns: List[Decimal] = []

    tp_ret = (take_profit - entry_price) / entry_price if direction == "LONG" else (entry_price - take_profit) / entry_price
    sl_ret = -((entry_price - stop_loss) / entry_price) if direction == "LONG" else -((stop_loss - entry_price) / entry_price)

    for s in range(n_paths):
        outcome = "TIMEOUT"
        for t in range(horizon):
            hi = d(round(float(sample_paths[s, t, 1]), 10))
            lo = d(round(float(sample_paths[s, t, 2]), 10))
            if direction == "LONG":
                hit_sl = lo <= stop_loss
                hit_tp = hi >= take_profit
            else:
                hit_sl = hi >= stop_loss
                hit_tp = lo <= take_profit

            # Conservative tie-break: SL wins if both touched on same bar
            if hit_sl:
                outcome = "SL"
                sl_hits += 1
                sl_bars.append(t + 1)
                path_gross_returns.append(sl_ret)
                path_net_returns.append(sl_ret - cost_sl)
                break
            if hit_tp:
                outcome = "TP"
                tp_hits += 1
                tp_bars.append(t + 1)
                path_gross_returns.append(tp_ret)
                path_net_returns.append(tp_ret - cost_tp)
                break

        if outcome == "TIMEOUT":
            timeouts += 1
            term_close = d(round(float(sample_paths[s, -1, 3]), 10))
            t_ret = (term_close - entry_price) / entry_price if direction == "LONG" else (entry_price - term_close) / entry_price
            timeout_returns.append(t_ret)
            path_gross_returns.append(t_ret)
            path_net_returns.append(t_ret - cost_to)

    n_dec = Decimal(n_paths)
    p_tp = q_dec(Decimal(tp_hits) / n_dec, Q4)
    p_sl = q_dec(Decimal(sl_hits) / n_dec, Q4)
    p_to = q_dec(Decimal(timeouts) / n_dec, Q4)

    avg_to_ret = q_dec(sum(timeout_returns, ZERO) / Decimal(len(timeout_returns)), Q6) if timeout_returns else ZERO
    exp_gross = q_dec(sum(path_gross_returns, ZERO) / n_dec, Q6)
    ev_net = q_dec(sum(path_net_returns, ZERO) / n_dec, Q6)
    avg_cost = q_dec(exp_gross - ev_net, Q6)

    if len(path_net_returns) >= 2:
        mean_r = ev_net
        var_r = sum((r - mean_r) ** 2 for r in path_net_returns) / Decimal(len(path_net_returns) - 1)
        std_r = q_dec(d(float(var_r) ** 0.5), Q6)
    else:
        std_r = ZERO

    return FirstPassageStats(
        sample_count=n_paths,
        p_tp=p_tp,
        p_sl=p_sl,
        p_timeout=p_to,
        avg_timeout_return_pct=avg_to_ret,
        expected_gross_return_pct=exp_gross,
        roundtrip_cost_pct=avg_cost,
        ev_net_pct=ev_net,
        path_return_std_pct=std_r,
        median_bars_to_tp=int(statistics.median(tp_bars)) if tp_bars else None,
        median_bars_to_sl=int(statistics.median(sl_bars)) if sl_bars else None,
    )


def evaluate_paths_to_signal(
    symbol: str,
    spot_price: Decimal,
    sample_paths: np.ndarray,
    future_timestamps: Sequence[pd.Timestamp],
    cfg: KronosBotConfig,
    model_ids: Tuple[str, ...],
    sym_cfg: Optional[FuturesSymbolConfig] = None,
    funding_rate_8h: Decimal = ZERO,
    is_news_blackout: bool = False,
    news_reason: str = "",
    stage_a_direction: str = "FLAT",
    stage_b_direction: str = "FLAT",
    require_dual_agreement: bool = False,
    btc_opposing_veto: bool = False,
    generated_at_ms: Optional[int] = None,
    latency_ms: int = 0,
) -> KronosAssetEvaluation:
    """
    Pure mathematical translation from raw Kronos N x H x 6 trajectories into:
    - Real quantile price cone (p10/p25/p50/p75/p90)
    - Cone-derived Decimal bracket (Entry / SL / TP)
    - First-passage barrier probabilities & Net EV
    - Transparent 6-gate verdict & cross-sectional rank score
    """
    now_ms = int(time.time() * 1000) if generated_at_ms is None else generated_at_ms
    sym_cfg = sym_cfg or ALL_SUPPORTED_SYMBOLS.get(symbol)
    spot = _quantize_price(spot_price, sym_cfg)

    n_paths, horizon, _ = sample_paths.shape
    closes = sample_paths[:, :, 3]
    highs = sample_paths[:, :, 1]
    lows = sample_paths[:, :, 2]
    vols = sample_paths[:, :, 4]

    # 1. Build bar-by-bar quantile cone strictly in Decimal
    cone_points: List[ConePoint] = []
    for t in range(horizon):
        c_t = closes[:, t]
        v_t = vols[:, t]
        q10, q25, q50, q75, q90 = np.quantile(c_t, [0.10, 0.25, 0.50, 0.75, 0.90])
        ts_val = future_timestamps[t] if t < len(future_timestamps) else None
        ts_iso = ts_val.isoformat() if hasattr(ts_val, "isoformat") else f"T+{t+1}"
        cone_points.append(ConePoint(
            step=t + 1,
            timestamp_iso=ts_iso,
            p10=_quantize_price(d(round(float(q10), 10)), sym_cfg),
            p25=_quantize_price(d(round(float(q25), 10)), sym_cfg),
            p50=_quantize_price(d(round(float(q50), 10)), sym_cfg),
            p75=_quantize_price(d(round(float(q75), 10)), sym_cfg),
            p90=_quantize_price(d(round(float(q90), 10)), sym_cfg),
            median_volume=q_dec(d(round(float(np.median(v_t)), 4)), Decimal("0.01")),
        ))

    # Store up to 16 sampled close paths for dashboard visualization
    max_viz = min(16, n_paths)
    viz_paths = tuple(
        tuple(_quantize_price(d(round(float(closes[s, t]), 10)), sym_cfg) for t in range(horizon))
        for s in range(max_viz)
    )

    # 2. Directional consensus across all N sampled terminal closes
    term_closes = closes[:, -1]
    spot_f = float(spot)
    up_count = int(np.sum(term_closes > spot_f))
    down_count = int(np.sum(term_closes < spot_f))
    p_up = q_dec(Decimal(up_count) / Decimal(n_paths), Q4)
    p_down = q_dec(Decimal(down_count) / Decimal(n_paths), Q4)

    med_term = cone_points[-1].p50
    med_drift_pct = q_dec((med_term - spot) / spot, Q6) if spot > ZERO else ZERO

    if p_up > p_down and med_drift_pct > ZERO:
        direction = "LONG"
        p_dir = p_up
    elif p_down > p_up and med_drift_pct < ZERO:
        direction = "SHORT"
        p_dir = p_down
    else:
        direction = "FLAT"
        p_dir = max(p_up, p_down)

    # 3. Dispersion & forecasted range (pure Kronos clarity & activity metrics)
    cone_width_pct = (cone_points[-1].p90 - cone_points[-1].p10) / spot if spot > ZERO else ZERO
    abs_drift = abs(med_drift_pct)
    dispersion_ratio = q_dec(cone_width_pct / abs_drift, Q4) if abs_drift > Decimal("0.0001") else Decimal("99.0000")

    path_ranges = (np.max(highs, axis=1) - np.min(lows, axis=1)) / max(spot_f, 1e-9)
    forecast_range_pct = q_dec(d(round(float(np.median(path_ranges)), 8)), Q6)

    # 4. Cone-derived Decimal bracket
    entry = spot
    if direction == "LONG":
        path_min_lows = np.min(lows, axis=1)
        path_max_highs = np.max(highs, axis=1)
        raw_sl = d(round(float(np.quantile(path_min_lows, cfg.sl_quantile)), 10))
        raw_tp = d(round(float(np.quantile(path_max_highs, cfg.tp_quantile)), 10))

        sl_dist_pct = (entry - raw_sl) / entry
        clamped_sl_pct = max(cfg.min_sl_pct, min(cfg.max_sl_pct, sl_dist_pct))
        stop_loss = _quantize_price(entry * (ONE - clamped_sl_pct), sym_cfg)

        tp_candidate = max(raw_tp, med_term)
        min_tp_by_rr = entry * (ONE + clamped_sl_pct * cfg.min_rr_ratio)
        # Keep TP realistic: never stretch TP beyond the p85 favorable excursion just to fake R:R
        p85_high = _quantize_price(d(round(float(np.quantile(path_max_highs, 0.85)), 10)), sym_cfg)
        take_profit = _quantize_price(min(max(tp_candidate, min_tp_by_rr), p85_high) if tp_candidate < min_tp_by_rr and p85_high >= min_tp_by_rr else tp_candidate, sym_cfg)

        risk_pct = q_dec((entry - stop_loss) / entry, Q6)
        reward_pct = q_dec((take_profit - entry) / entry, Q6)
    elif direction == "SHORT":
        path_min_lows = np.min(lows, axis=1)
        path_max_highs = np.max(highs, axis=1)
        raw_sl = d(round(float(np.quantile(path_max_highs, 1.0 - cfg.sl_quantile)), 10))
        raw_tp = d(round(float(np.quantile(path_min_lows, 1.0 - cfg.tp_quantile)), 10))

        sl_dist_pct = (raw_sl - entry) / entry
        clamped_sl_pct = max(cfg.min_sl_pct, min(cfg.max_sl_pct, sl_dist_pct))
        stop_loss = _quantize_price(entry * (ONE + clamped_sl_pct), sym_cfg)

        tp_candidate = min(raw_tp, med_term)
        min_tp_by_rr = entry * (ONE - clamped_sl_pct * cfg.min_rr_ratio)
        p15_low = _quantize_price(d(round(float(np.quantile(path_min_lows, 0.15)), 10)), sym_cfg)
        take_profit = _quantize_price(max(min(tp_candidate, min_tp_by_rr), p15_low) if tp_candidate > min_tp_by_rr and p15_low <= min_tp_by_rr else tp_candidate, sym_cfg)

        risk_pct = q_dec((stop_loss - entry) / entry, Q6)
        reward_pct = q_dec((entry - take_profit) / entry, Q6)
    else:
        stop_loss = entry
        take_profit = entry
        risk_pct = ZERO
        reward_pct = ZERO

    rr_ratio = q_dec(reward_pct / risk_pct, Q4) if risk_pct > ZERO and reward_pct > ZERO else ZERO

    # 5. First-passage barrier replay across all N paths
    fp: Optional[FirstPassageStats] = None
    if direction in ("LONG", "SHORT") and risk_pct > ZERO and reward_pct > ZERO:
        fp = simulate_first_passage(
            sample_paths=sample_paths,
            direction=direction,
            entry_price=entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            cfg=cfg,
            funding_rate_8h=funding_rate_8h,
            horizon_hours=horizon,
        )

    # 6. The 6 Hard Entry Gates
    gates: List[GateCheck] = []

    # Gate 1: Neural Provenance
    gates.append(GateCheck(
        name="NEURAL_PROVENANCE",
        passed=len(model_ids) > 0,
        detail=f"Models: {', '.join(model_ids)} (N={n_paths})",
        source="KRONOS",
    ))

    # Gate 2: Directional Consensus (+ optional Dual-Stage Agreement & BTC cross-check)
    dual_ok = (not require_dual_agreement) or (stage_a_direction == direction and stage_b_direction == direction and direction in ("LONG", "SHORT"))
    consensus_ok = direction in ("LONG", "SHORT") and p_dir >= cfg.min_consensus and dual_ok and not btc_opposing_veto
    c_detail = f"P(dir)={p_dir:.3f} vs min {cfg.min_consensus:.2f}"
    if require_dual_agreement and not dual_ok:
        c_detail += f" | Dual mismatch (A={stage_a_direction}, B={stage_b_direction})"
    if btc_opposing_veto:
        c_detail += " | BTC Kronos cone opposes"
    gates.append(GateCheck(name="DIRECTIONAL_CONSENSUS", passed=consensus_ok, detail=c_detail, source="KRONOS"))

    # Gate 3: First-Passage Net EV Hurdle
    ev_val = fp.ev_net_pct if fp else ZERO
    ev_ok = fp is not None and ev_val >= cfg.min_net_ev_pct
    gates.append(GateCheck(
        name="FIRST_PASSAGE_NET_EV",
        passed=ev_ok,
        detail=f"EV_net={ev_val*Decimal('100'):+.2f}% vs min +{cfg.min_net_ev_pct*Decimal('100'):.2f}% (P_TP={fp.p_tp if fp else ZERO:.2f})",
        source="KRONOS",
    ))

    # Gate 4: Risk/Reward Floor
    rr_ok = rr_ratio >= cfg.min_rr_ratio
    gates.append(GateCheck(
        name="RISK_REWARD_FLOOR",
        passed=rr_ok,
        detail=f"R:R={rr_ratio:.2f}:1 vs min {cfg.min_rr_ratio:.2f}:1 (SL {risk_pct*Decimal('100'):.2f}%, TP {reward_pct*Decimal('100'):.2f}%)",
        source="KRONOS",
    ))

    # Gate 5: Cone Clarity & Activity
    clarity_ok = dispersion_ratio <= cfg.max_dispersion_ratio and forecast_range_pct >= cfg.min_forecast_range_pct
    gates.append(GateCheck(
        name="CONE_CLARITY_ACTIVITY",
        passed=clarity_ok,
        detail=f"Dispersion={dispersion_ratio:.2f} (max {cfg.max_dispersion_ratio:.1f}), Range={forecast_range_pct*Decimal('100'):.2f}% (min {cfg.min_forecast_range_pct*Decimal('100'):.2f}%)",
        source="KRONOS",
    ))

    # Gate 6: Exogenous Non-K-Line Shield (News Blackout + Extreme Funding)
    adverse_funding = funding_rate_8h if direction == "LONG" else (-funding_rate_8h if direction == "SHORT" else ZERO)
    funding_ok = adverse_funding <= cfg.max_funding_rate_8h
    exo_ok = (not is_news_blackout) and funding_ok
    exo_detail = news_reason if is_news_blackout else (
        f"Funding adverse {adverse_funding*Decimal('100'):+.4f}% <= {cfg.max_funding_rate_8h*Decimal('100'):.3f}% max"
    )
    gates.append(GateCheck(name="EXOGENOUS_SHIELD", passed=exo_ok, detail=exo_detail, source="EXOGENOUS"))

    failed_gates = [g for g in gates if not g.passed]
    qualified = len(failed_gates) == 0
    veto_reason = "QUALIFIED" if qualified else failed_gates[0].name

    # Cross-sectional Risk-Adjusted EV ranking score
    if fp is not None and fp.ev_net_pct > ZERO:
        denom = max(fp.path_return_std_pct, Decimal("0.0025"))
        rank_score = q_dec((fp.ev_net_pct / denom) * p_dir, Q4)
    else:
        rank_score = ZERO

    return KronosAssetEvaluation(
        symbol=symbol,
        generated_at_ms=now_ms,
        ttl_sec=cfg.signal_ttl_sec,
        provenance="NEURAL",
        model_ids=model_ids,
        spot_price=spot,
        direction=direction if qualified or direction in ("LONG", "SHORT") else "FLAT",
        p_up=p_up,
        p_down=p_down,
        p_dir=p_dir,
        median_terminal_price=med_term,
        median_drift_pct=med_drift_pct,
        dispersion_ratio=dispersion_ratio,
        forecast_range_pct=forecast_range_pct,
        cone=tuple(cone_points),
        sample_close_paths=viz_paths,
        entry_price=entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        risk_pct=risk_pct,
        reward_pct=reward_pct,
        rr_ratio=rr_ratio,
        first_passage=fp,
        gates=tuple(gates),
        qualified=qualified,
        veto_reason=veto_reason,
        rank_score=rank_score,
        funding_rate_8h=funding_rate_8h,
        stage_a_direction=stage_a_direction or direction,
        stage_b_direction=stage_b_direction,
        latency_ms=latency_ms,
    )


def build_fail_closed_evaluation(
    symbol: str,
    provenance: str,
    veto_reason: str,
    error_message: str,
    spot_price: Decimal = ZERO,
    ttl_sec: int = 180,
) -> KronosAssetEvaluation:
    """Fail-closed FLAT evaluation when model is unloaded, hygiene fails, or inference errors."""
    return KronosAssetEvaluation(
        symbol=symbol,
        generated_at_ms=int(time.time() * 1000),
        ttl_sec=ttl_sec,
        provenance=provenance,
        model_ids=(),
        spot_price=spot_price,
        direction="FLAT",
        p_up=ZERO,
        p_down=ZERO,
        p_dir=ZERO,
        median_terminal_price=spot_price,
        median_drift_pct=ZERO,
        dispersion_ratio=ZERO,
        forecast_range_pct=ZERO,
        cone=(),
        sample_close_paths=(),
        entry_price=spot_price,
        stop_loss=spot_price,
        take_profit=spot_price,
        risk_pct=ZERO,
        reward_pct=ZERO,
        rr_ratio=ZERO,
        first_passage=None,
        gates=(GateCheck(name="NEURAL_PROVENANCE", passed=False, detail=error_message, source="KRONOS"),),
        qualified=False,
        veto_reason=veto_reason,
        rank_score=ZERO,
        error_message=error_message,
    )


def _future_ts_from_df(df: pd.DataFrame, horizon: int) -> pd.Series:
    ts = pd.to_datetime(df["timestamps"])
    step = (ts.iloc[-1] - ts.iloc[-2]) if len(ts) >= 2 else pd.Timedelta(hours=1)
    future = pd.date_range(start=ts.iloc[-1] + step, periods=horizon, freq=step)
    return pd.Series(future, name="timestamps")


class PureKronosEngine:
    """
    Two-stage (or single-model) Pure Kronos-AI Multi-Path Evaluation Engine.
    Strictly fail-closed: ZERO synthetic momentum fallback.
    """

    def __init__(
        self,
        registry: Optional[KronosModelRegistry] = None,
        config: Optional[KronosBotConfig] = None,
    ):
        self.registry = registry or KronosModelRegistry(device="cpu")
        self.cfg = config or KronosBotConfig()

    def evaluate_watchlist(
        self,
        candles_by_symbol: Dict[str, pd.DataFrame],
        hygiene_by_symbol: Optional[Dict[str, HygieneStatus]] = None,
        is_news_blackout: bool = False,
        news_reason: str = "",
        now_ms: Optional[int] = None,
    ) -> List[KronosAssetEvaluation]:
        """
        Evaluate all symbols in `candles_by_symbol` using configured pure-Kronos model mode:
        - "mini": Kronos-mini batch rollout across all symbols
        - "small": Kronos-small batch rollout across all symbols
        - "two_stage": Kronos-mini batch screen -> Kronos-small confirmation on Top K
        Returns evaluations sorted descending by (qualified, rank_score, p_dir).
        """
        mode = self.cfg.model_mode
        req_models = ["kronos-mini"] if mode == "mini" else (["kronos-small"] if mode == "small" else ["kronos-mini", "kronos-small"])

        missing = [m for m in req_models if not self.registry.is_loaded(m)]
        if missing:
            return [
                build_fail_closed_evaluation(
                    symbol=sym,
                    provenance="UNLOADED",
                    veto_reason="MODEL_UNLOADED",
                    error_message=f"Required Kronos checkpoint(s) not loaded: {', '.join(missing)}. Fail-closed FLAT.",
                    spot_price=d(str(df["close"].iloc[-1])) if len(df) > 0 else ZERO,
                    ttl_sec=self.cfg.signal_ttl_sec,
                )
                for sym, df in candles_by_symbol.items()
            ]

        hygiene_by_symbol = hygiene_by_symbol or {}
        evals: Dict[str, KronosAssetEvaluation] = {}
        eligible_syms: List[str] = []

        for sym, df in candles_by_symbol.items():
            hyg = hygiene_by_symbol.get(sym)
            spot = d(str(df["close"].iloc[-1])) if len(df) > 0 else ZERO
            if hyg is not None and not hyg.passed:
                evals[sym] = build_fail_closed_evaluation(
                    symbol=sym,
                    provenance="HYGIENE_REJECTED",
                    veto_reason=hyg.reason,
                    error_message=f"Hygiene rejected: {hyg.reason}",
                    spot_price=spot,
                    ttl_sec=self.cfg.signal_ttl_sec,
                )
                continue
            if len(df) < 64:
                evals[sym] = build_fail_closed_evaluation(
                    symbol=sym,
                    provenance="ERROR",
                    veto_reason="INSUFFICIENT_HISTORY",
                    error_message=f"Only {len(df)} closed bars available; need >= 64.",
                    spot_price=spot,
                    ttl_sec=self.cfg.signal_ttl_sec,
                )
                continue
            eligible_syms.append(sym)

        if not eligible_syms:
            return list(evals.values())

        stage_a_key = "kronos-small" if mode == "small" else "kronos-mini"
        stage_a_ctx = self.cfg.small_context_bars if stage_a_key == "kronos-small" else self.cfg.mini_context_bars
        stage_a_samples = self.cfg.stage_b_samples if mode == "small" else self.cfg.stage_a_samples
        predictor_a = self.registry.get_predictor(stage_a_key)

        # Normalize common sequence length across batch for predict_batch_samples
        min_len_a = min(min(len(candles_by_symbol[s]), stage_a_ctx) for s in eligible_syms)
        df_list_a, xts_list_a, yts_list_a = [], [], []
        for sym in eligible_syms:
            tail = candles_by_symbol[sym].iloc[-min_len_a:].copy()
            df_list_a.append(tail)
            xts_list_a.append(pd.to_datetime(tail["timestamps"]))
            yts_list_a.append(_future_ts_from_df(tail, self.cfg.horizon_bars))

        t0 = time.perf_counter()
        paths_a = predictor_a.predict_batch_samples(
            df_list_a, xts_list_a, yts_list_a,
            pred_len=self.cfg.horizon_bars,
            T=self.cfg.temperature,
            top_p=self.cfg.top_p,
            sample_count=stage_a_samples,
            verbose=False,
        )
        lat_a_ms = int((time.perf_counter() - t0) * 1000)

        stage_a_evals: Dict[str, KronosAssetEvaluation] = {}
        for idx, sym in enumerate(eligible_syms):
            hyg = hygiene_by_symbol.get(sym)
            spot = d(str(df_list_a[idx]["close"].iloc[-1]))
            funding = hyg.funding_rate_8h if hyg else ZERO
            ev_a = evaluate_paths_to_signal(
                symbol=sym,
                spot_price=spot,
                sample_paths=paths_a[idx],
                future_timestamps=yts_list_a[idx],
                cfg=self.cfg,
                model_ids=(stage_a_key,),
                funding_rate_8h=funding,
                is_news_blackout=is_news_blackout,
                news_reason=news_reason,
                generated_at_ms=now_ms,
                latency_ms=lat_a_ms,
            )
            stage_a_evals[sym] = ev_a

        # Optional Pure-Kronos BTC Cross-Check (model-to-model)
        btc_ev = stage_a_evals.get("BTCUSDT")

        if mode in ("mini", "small"):
            for sym, ev in stage_a_evals.items():
                if self.cfg.enable_btc_crosscheck and sym != "BTCUSDT" and btc_ev is not None:
                    opposes = (
                        btc_ev.direction in ("LONG", "SHORT")
                        and ev.direction in ("LONG", "SHORT")
                        and btc_ev.direction != ev.direction
                        and btc_ev.p_dir >= self.cfg.btc_oppose_veto_consensus
                    )
                    if opposes:
                        hyg = hygiene_by_symbol.get(sym)
                        idx = eligible_syms.index(sym)
                        ev = evaluate_paths_to_signal(
                            symbol=sym,
                            spot_price=ev.spot_price,
                            sample_paths=paths_a[idx],
                            future_timestamps=yts_list_a[idx],
                            cfg=self.cfg,
                            model_ids=(stage_a_key,),
                            funding_rate_8h=hyg.funding_rate_8h if hyg else ZERO,
                            is_news_blackout=is_news_blackout,
                            news_reason=news_reason,
                            btc_opposing_veto=True,
                            generated_at_ms=now_ms,
                            latency_ms=lat_a_ms,
                        )
                evals[sym] = ev
        else:
            # Two-Stage Funnel: confirm Top K Stage-A candidates with Kronos-small
            candidates = sorted(
                [ev for ev in stage_a_evals.values() if ev.direction in ("LONG", "SHORT") and ev.p_dir >= self.cfg.min_consensus],
                key=lambda e: (e.qualified, e.rank_score, e.p_dir),
                reverse=True,
            )[: self.cfg.stage_b_top_k]

            for sym, ev in stage_a_evals.items():
                if ev.qualified:
                    # In two_stage mode, Stage-A alone cannot qualify without Stage-B confirmation
                    evals[sym] = build_fail_closed_evaluation(
                        symbol=sym,
                        provenance="NEURAL",
                        veto_reason="STAGE_B_NOT_SELECTED",
                        error_message="Passed Stage A screen but outside Top-K for Stage B confirmation.",
                        spot_price=ev.spot_price,
                        ttl_sec=self.cfg.signal_ttl_sec,
                    )
                else:
                    evals[sym] = ev

            if candidates:
                predictor_b = self.registry.get_predictor("kronos-small")
                cand_syms = [c.symbol for c in candidates]
                min_len_b = min(min(len(candles_by_symbol[s]), self.cfg.small_context_bars) for s in cand_syms)
                df_list_b, xts_list_b, yts_list_b = [], [], []
                for sym in cand_syms:
                    tail = candles_by_symbol[sym].iloc[-min_len_b:].copy()
                    df_list_b.append(tail)
                    xts_list_b.append(pd.to_datetime(tail["timestamps"]))
                    yts_list_b.append(_future_ts_from_df(tail, self.cfg.horizon_bars))

                t1 = time.perf_counter()
                paths_b = predictor_b.predict_batch_samples(
                    df_list_b, xts_list_b, yts_list_b,
                    pred_len=self.cfg.horizon_bars,
                    T=self.cfg.temperature,
                    top_p=self.cfg.top_p,
                    sample_count=self.cfg.stage_b_samples,
                    verbose=False,
                )
                lat_b_ms = int((time.perf_counter() - t1) * 1000)

                for idx, sym in enumerate(cand_syms):
                    ev_a = stage_a_evals[sym]
                    hyg = hygiene_by_symbol.get(sym)
                    spot = d(str(df_list_b[idx]["close"].iloc[-1]))
                    btc_opposes = False
                    if self.cfg.enable_btc_crosscheck and sym != "BTCUSDT" and btc_ev is not None:
                        btc_opposes = (
                            btc_ev.direction in ("LONG", "SHORT")
                            and btc_ev.direction != ev_a.direction
                            and btc_ev.p_dir >= self.cfg.btc_oppose_veto_consensus
                        )
                    # Determine stage_b_direction first from paths_b
                    term_b = paths_b[idx][:, -1, 3]
                    spot_f = float(spot)
                    b_up = float(np.mean(term_b > spot_f))
                    b_down = float(np.mean(term_b < spot_f))
                    b_dir = "LONG" if b_up > b_down else ("SHORT" if b_down > b_up else "FLAT")

                    evals[sym] = evaluate_paths_to_signal(
                        symbol=sym,
                        spot_price=spot,
                        sample_paths=paths_b[idx],
                        future_timestamps=yts_list_b[idx],
                        cfg=self.cfg,
                        model_ids=("kronos-mini", "kronos-small"),
                        funding_rate_8h=hyg.funding_rate_8h if hyg else ZERO,
                        is_news_blackout=is_news_blackout,
                        news_reason=news_reason,
                        stage_a_direction=ev_a.direction,
                        stage_b_direction=b_dir,
                        require_dual_agreement=True,
                        btc_opposing_veto=btc_opposes,
                        generated_at_ms=now_ms,
                        latency_ms=lat_a_ms + lat_b_ms,
                    )

        ranked = sorted(
            evals.values(),
            key=lambda e: (e.qualified, e.rank_score, e.p_dir),
            reverse=True,
        )
        return ranked

    def check_model_flip(
        self,
        symbol: str,
        open_side: str,
        df: pd.DataFrame,
        model_key: Optional[str] = None,
    ) -> Tuple[bool, Decimal, str]:
        """
        Re-inference Model-Flip Exit Check for an active position at a new 1h close.
        Returns (should_exit, opposing_consensus, reason).
        """
        key = model_key or ("kronos-small" if self.registry.is_loaded("kronos-small") else "kronos-mini")
        if not self.registry.is_loaded(key):
            return False, ZERO, "MODEL_UNLOADED_HOLD_EXCHANGE_BRACKET"

        predictor = self.registry.get_predictor(key)
        ctx = self.cfg.small_context_bars if key != "kronos-mini" else self.cfg.mini_context_bars
        tail = df.iloc[-ctx:].copy()
        xts = pd.to_datetime(tail["timestamps"])
        yts = _future_ts_from_df(tail, self.cfg.horizon_bars)
        paths = predictor.predict_samples(
            tail, xts, yts,
            pred_len=self.cfg.horizon_bars,
            T=self.cfg.temperature,
            top_p=self.cfg.top_p,
            sample_count=self.cfg.stage_a_samples,
            verbose=False,
        )
        spot_f = float(tail["close"].iloc[-1])
        term = paths[:, -1, 3]
        p_up = q_dec(d(float(np.mean(term > spot_f))), Q4)
        p_down = q_dec(d(float(np.mean(term < spot_f))), Q4)

        opposing = p_down if open_side.upper() in ("BUY", "LONG") else p_up
        if opposing >= self.cfg.flip_exit_consensus:
            return True, opposing, f"MODEL_FLIP_EXIT: opposing P={opposing:.3f} >= {self.cfg.flip_exit_consensus:.2f}"
        return False, opposing, f"ALIGNED_HOLD: opposing P={opposing:.3f}"
