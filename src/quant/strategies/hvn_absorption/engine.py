"""
src/quant/strategies/hvn_absorption/engine.py — Isolated HVN-DOM-Absorption Engine.

Consumes standardized @aggTrade and @depth streams from AlgoTrade-Navigator,
enforces the strict 3-gate mean-reversion architecture (HVN + Passive DOM Wall +
Executed Footprint Absorption) with zero LLM calls in the hot tick path, and
emits standardized TradeSignal / TradeTicket intents for the global Risk & Execution Manager.
"""

from collections import deque
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Deque, Dict, List, Optional, Tuple

from src.quant.config import ALL_SUPPORTED_SYMBOLS, FuturesSymbolConfig
from src.quant.kev_risk_arbiter import TradeTicket
from src.quant.tiger_orderflow import AggTradeEvent
from src.quant.volume_profile import VolumeProfileSnapshot

from src.quant.strategies.hvn_absorption.absorption_trigger import FootprintAbsorptionTrigger
from src.quant.strategies.hvn_absorption.config import HvnAbsorptionConfig
from src.quant.strategies.hvn_absorption.dom_guard import DomAntiSpoofGuard
from src.quant.strategies.hvn_absorption.hooks import (
    NanoMicroscopeOnnxScorer,
    OnnxScorerHook,
    ParabolicBreakoutRegimeFilter,
    RegimeFilterHook,
)
from src.quant.strategies.hvn_absorption.hvn_detector import DynamicHvnDetector
from src.quant.strategies.hvn_absorption.models import (
    AbsorptionEvent,
    AuditLogEntry,
    DomWallStatus,
    GateReadiness,
    HvnZone,
    MicrostructureFeatures,
    StrategyState,
    TradeSignal,
)


ZERO = Decimal("0")
ONE = Decimal("1")


class HvnAbsorptionEngine:
    """Deterministic 3-gate Order Flow Mean-Reversion Strategy Engine."""

    def __init__(
        self,
        config: Optional[HvnAbsorptionConfig] = None,
        regime_filter: Optional[RegimeFilterHook] = None,
        onnx_scorer: Optional[OnnxScorerHook] = None,
        symbol_config: Optional[FuturesSymbolConfig] = None,
    ):
        self.cfg = config or HvnAbsorptionConfig()
        self.symbol_cfg = symbol_config or ALL_SUPPORTED_SYMBOLS.get(self.cfg.symbol)
        self.hvn_detector = DynamicHvnDetector(self.cfg)
        self.dom_guard = DomAntiSpoofGuard(self.cfg)
        self.absorption_trigger = FootprintAbsorptionTrigger(self.cfg)

        self.regime_filter: RegimeFilterHook = regime_filter or ParabolicBreakoutRegimeFilter()
        self.onnx_scorer: OnnxScorerHook = onnx_scorer or NanoMicroscopeOnnxScorer(self.cfg.onnx_model_path)

        self.state: StrategyState = StrategyState.SCANNING if self.cfg.enabled else StrategyState.DISABLED
        self.in_position: bool = False
        self.last_price: Decimal = ZERO
        self.last_timestamp_ms: int = 0
        self.last_signal: Optional[TradeSignal] = None
        self.last_hvns: List[HvnZone] = []
        self.last_dom_wall: Optional[DomWallStatus] = None
        self.last_absorption: Optional[AbsorptionEvent] = None
        self.last_readiness: GateReadiness = GateReadiness(0.0, 0.0, 0.0)
        self.audit_log: Deque[AuditLogEntry] = deque(maxlen=100)
        self._recent_prices: Deque[Tuple[int, Decimal]] = deque(maxlen=600)
        self._last_spoof_logged_msg: str = ""
        self._cooldown_until_ms: int = 0
        self._trend_ema: Optional[Decimal] = None

    def update_config(self, config: HvnAbsorptionConfig) -> None:
        """Apply updated config dynamically across all 3 gates."""
        old_contra = bool(getattr(self.cfg, "contra_mode", False))
        new_contra = bool(getattr(config, "contra_mode", False))
        self.cfg = config
        self.symbol_cfg = ALL_SUPPORTED_SYMBOLS.get(config.symbol)
        self.hvn_detector.update_config(config)
        self.dom_guard.update_config(config)
        self.absorption_trigger.update_config(config)
        if not config.enabled:
            self.state = StrategyState.DISABLED
        elif self.state == StrategyState.DISABLED:
            self.state = StrategyState.IN_POSITION if self.in_position else StrategyState.SCANNING
        if old_contra != new_contra:
            import time
            mode_msg = (
                "HVN CONTRA MODE ACTIVATED: same 3-gate guardrails, inverting bet SHORT <-> LONG"
                if new_contra
                else "HVN CONTRA MODE DISABLED: standard mean-reversion direction restored"
            )
            self._log_audit(int(time.time() * 1000), "INFO", mode_msg, {"contra_mode": new_contra})

    def set_in_position(self, active: bool) -> None:
        self.in_position = active
        if not self.cfg.enabled:
            self.state = StrategyState.DISABLED
        elif active:
            self.state = StrategyState.IN_POSITION
        else:
            self.state = StrategyState.SCANNING

    def _log_audit(self, timestamp_ms: int, outcome: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        self.audit_log.appendleft(AuditLogEntry(
            timestamp_ms=timestamp_ms,
            symbol=self.cfg.symbol,
            outcome=outcome,
            message=message,
            details=details or {},
        ))

    def on_depth(
        self,
        top_bids: List[Tuple[Decimal, Decimal]],
        top_asks: List[Tuple[Decimal, Decimal]],
        timestamp_ms: int,
    ) -> None:
        """Ingest L2 depth update into Gate 2 DOM & anti-spoofing guard."""
        self.dom_guard.ingest_depth(top_bids, top_asks, timestamp_ms)
        if top_bids and top_asks and self.last_price <= ZERO:
            self.last_price = (Decimal(str(top_bids[0][0])) + Decimal(str(top_asks[0][0]))) / Decimal("2")
        self.last_timestamp_ms = timestamp_ms

    def on_trade(
        self,
        trade: AggTradeEvent,
        prior_profile: Optional[VolumeProfileSnapshot] = None,
    ) -> Optional[TradeSignal]:
        """
        Process a single executed trade tick deterministically through Gates 1 -> 2 -> 3.
        Returns a TradeSignal if all gates and filters fire, else None.
        """
        self.last_price = trade.price
        self.last_timestamp_ms = trade.timestamp_ms
        self._recent_prices.append((trade.timestamp_ms, trade.price))
        if self._trend_ema is None:
            self._trend_ema = trade.price
        else:
            alpha = Decimal("0.002")
            self._trend_ema = (alpha * trade.price) + ((ONE - alpha) * self._trend_ema)

        # Feed all 3 gate trackers even when paused so rolling profiles stay warm
        self.hvn_detector.ingest_trade(trade)
        self.dom_guard.record_trade(trade)
        self.absorption_trigger.ingest_trade(trade)

        if not self.cfg.enabled:
            self.state = StrategyState.DISABLED
            return None

        if self.in_position:
            self.state = StrategyState.IN_POSITION
            return None

        atr_1m = self.hvn_detector.compute_atr_1m()

        # Optional Regime Filter Hook
        if self.cfg.enable_regime_filter:
            ret_pct = self._short_window_return_pct(trade.timestamp_ms, lookback_ms=60000)
            allowed, regime_reason = self.regime_filter.allow_mean_reversion(trade.price, atr_1m, ret_pct)
            if not allowed:
                if self.state != StrategyState.PAUSED_REGIME_FILTER:
                    self._log_audit(trade.timestamp_ms, "PAUSED", f"Regime filter paused entries: {regime_reason}")
                self.state = StrategyState.PAUSED_REGIME_FILTER
                return None

        # Gate 1: Structural Location (HVN)
        hvns = self.hvn_detector.detect_hvns(
            trade.price,
            prior_profile=prior_profile,
            now_ms=trade.timestamp_ms,
        )
        self.last_hvns = hvns
        nearest_res, nearest_sup = self.hvn_detector.find_nearest_zones(trade.price, hvns)
        hvn_pct, active_zone, dist_atr = self.hvn_detector.compute_gate_readiness(
            trade.price, nearest_res, nearest_sup, atr_1m
        )

        # Gate 2: Passive Liquidity & Anti-Spoofing
        dom_wall = self.dom_guard.evaluate_zone_wall(active_zone, trade.price, trade.timestamp_ms)
        self.last_dom_wall = dom_wall
        if dom_wall is not None and dom_wall.is_spoofed and dom_wall.reason != self._last_spoof_logged_msg:
            self._last_spoof_logged_msg = dom_wall.reason
            self._log_audit(trade.timestamp_ms, "SKIPPED", dom_wall.reason, dom_wall.to_dict())

        dom_pct = (dom_wall.dom_score * 100.0) if dom_wall else 0.0

        # Gate 3: Executed Footprint Absorption
        absorption = self.absorption_trigger.evaluate(active_zone, dom_wall, atr_1m, trade.price)
        self.last_absorption = absorption
        abs_pct = min(100.0, (absorption.absorption_efficiency / max(0.1, self.cfg.absorption_efficiency_min)) * 100.0)

        self.last_readiness = GateReadiness(
            hvn_proximity_pct=hvn_pct,
            dom_wall_score_pct=dom_pct,
            footprint_absorption_pct=abs_pct,
        )

        if active_zone is None:
            self.state = StrategyState.SCANNING
            return None

        if not absorption.is_triggered:
            self.state = StrategyState.AT_HVN_ZONE
            return None

        self.state = StrategyState.ABSORPTION_DETECTED

        if trade.timestamp_ms < self._cooldown_until_ms:
            return None

        # Microstructure vector + Optional ONNX Quality Scorer
        total_vol_f = max(float(absorption.total_volume), 1e-6)
        features = MicrostructureFeatures(
            hvn_distance_atr=dist_atr,
            dom_persistence_score=dom_wall.dom_score if dom_wall else 0.0,
            delta_imbalance=float(absorption.cumulative_delta) / total_vol_f,
            queue_depletion_rate=self.dom_guard.queue_depletion_rate(dom_wall),
            absorption_efficiency=absorption.absorption_efficiency,
        )

        confidence_val = min(0.95, 0.55 + 0.15 * features.dom_persistence_score + 0.05 * min(features.absorption_efficiency, 4.0))
        if self.cfg.enable_onnx_scorer:
            onnx_conf = self.onnx_scorer.score(features)
            if onnx_conf < self.cfg.min_onnx_confidence:
                self._log_audit(
                    trade.timestamp_ms,
                    "SKIPPED",
                    f"Signal skipped: ONNX confidence {onnx_conf:.2f} below {self.cfg.min_onnx_confidence:.2f}",
                )
                return None
            confidence_val = onnx_conf

        signal = self._build_trade_signal(
            direction=absorption.side,
            entry_price=trade.price,
            active_zone=active_zone,
            dom_wall=dom_wall,  # type: ignore[arg-type]
            absorption=absorption,
            hvns=hvns,
            atr_1m=atr_1m,
            confidence=Decimal(str(round(confidence_val, 4))),
            timestamp_ms=trade.timestamp_ms,
        )
        if signal is None:
            return None

        self.last_signal = signal
        self._cooldown_until_ms = trade.timestamp_ms + self.cfg.footprint_window_ms
        self._log_audit(trade.timestamp_ms, "TRIGGERED", signal.rationale, signal.to_dict())
        return signal

    def _short_window_return_pct(self, now_ms: int, lookback_ms: int = 60000) -> float:
        cutoff = now_ms - lookback_ms
        baseline = None
        for ts, p in self._recent_prices:
            if ts >= cutoff:
                baseline = p
                break
        if baseline is None or baseline <= ZERO or self.last_price <= ZERO:
            return 0.0
        return float((self.last_price - baseline) / baseline)

    def _quantize_price(self, price: Decimal) -> Decimal:
        if self.symbol_cfg is not None:
            return self.symbol_cfg.quantize_price(price)
        return price.quantize(self.cfg.tick_size, rounding=ROUND_HALF_UP)

    def _build_trade_signal(
        self,
        direction: str,
        entry_price: Decimal,
        active_zone: HvnZone,
        dom_wall: DomWallStatus,
        absorption: AbsorptionEvent,
        hvns: List[HvnZone],
        atr_1m: Decimal,
        confidence: Decimal,
        timestamp_ms: int,
    ) -> Optional[TradeSignal]:
        """Compute structural SL beyond HVN + DOM wall and opposing-HVN TP with R:R floor."""
        buffer = max(self.cfg.tick_size, (atr_1m * self.cfg.atr_buffer_factor))
        entry_q = self._quantize_price(entry_price)
        min_stop_pct = getattr(self.cfg, "min_stop_pct", ZERO)
        min_stop_dist = self._quantize_price(entry_q * min_stop_pct) if min_stop_pct > ZERO else ZERO

        eff_target_rr = max(self.cfg.target_rr_ratio, self.cfg.min_rr_ratio)

        if direction == "SHORT":
            wall_extreme = max(active_zone.price_high, dom_wall.price)
            stop_loss = self._quantize_price(wall_extreme + buffer)
            raw_risk = stop_loss - entry_q
            if raw_risk <= ZERO:
                return None
            if min_stop_dist > raw_risk:
                stop_loss = self._quantize_price(entry_q + min_stop_dist)
            risk = stop_loss - entry_q

            opposing = self.hvn_detector.find_opposing_hvn_target("SHORT", entry_q, hvns)
            min_tp = self._quantize_price(entry_q - (risk * self.cfg.min_rr_ratio))
            default_tp = self._quantize_price(entry_q - (risk * eff_target_rr))
            if opposing is not None and min_tp >= opposing.center_price >= default_tp:
                take_profit = self._quantize_price(opposing.center_price)
            else:
                take_profit = default_tp
            reward = entry_q - take_profit
        else:
            wall_extreme = min(active_zone.price_low, dom_wall.price)
            stop_loss = self._quantize_price(wall_extreme - buffer)
            raw_risk = entry_q - stop_loss
            if raw_risk <= ZERO:
                return None
            if min_stop_dist > raw_risk:
                stop_loss = self._quantize_price(entry_q - min_stop_dist)
            risk = entry_q - stop_loss

            opposing = self.hvn_detector.find_opposing_hvn_target("LONG", entry_q, hvns)
            min_tp = self._quantize_price(entry_q + (risk * self.cfg.min_rr_ratio))
            default_tp = self._quantize_price(entry_q + (risk * eff_target_rr))
            if opposing is not None and min_tp <= opposing.center_price <= default_tp:
                take_profit = self._quantize_price(opposing.center_price)
            else:
                take_profit = default_tp
            reward = take_profit - entry_q

        rr_ratio = (reward / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rr_ratio < self.cfg.min_rr_ratio:
            self._log_audit(
                timestamp_ms,
                "SKIPPED",
                f"Signal skipped: R:R {rr_ratio}x below floor {self.cfg.min_rr_ratio}x",
            )
            return None

        raw_direction = direction
        is_contra = bool(getattr(self.cfg, "contra_mode", False))
        if is_contra:
            # Same guardrails & R:R magnitudes; invert only the bet direction and mirror SL/TP
            direction = "LONG" if raw_direction == "SHORT" else "SHORT"
            if direction == "LONG":
                stop_loss = self._quantize_price(entry_q - risk)
                take_profit = self._quantize_price(entry_q + reward)
                if not (stop_loss < entry_q < take_profit):
                    return None
            else:
                stop_loss = self._quantize_price(entry_q + risk)
                take_profit = self._quantize_price(entry_q - reward)
                if not (take_profit < entry_q < stop_loss):
                    return None
            rr_ratio = (abs(take_profit - entry_q) / abs(entry_q - stop_loss)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if rr_ratio < self.cfg.min_rr_ratio:
                self._log_audit(
                    timestamp_ms,
                    "SKIPPED",
                    f"Contra signal skipped: mirrored R:R {rr_ratio}x below floor {self.cfg.min_rr_ratio}x",
                )
                return None

        if getattr(self.cfg, "enable_trend_gate", False) and self._trend_ema is not None:
            if direction == "LONG" and entry_q < self._trend_ema:
                self._log_audit(timestamp_ms, "SKIPPED", f"Trend gate skipped LONG @ ${entry_q} below EMA ${self._trend_ema:.1f}")
                return None
            if direction == "SHORT" and entry_q > self._trend_ema:
                self._log_audit(timestamp_ms, "SKIPPED", f"Trend gate skipped SHORT @ ${entry_q} above EMA ${self._trend_ema:.1f}")
                return None

        disp_pct = (
            (absorption.price_displacement / entry_q) * Decimal("100")
            if entry_q > ZERO
            else ZERO
        ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

        raw_word = "Short" if raw_direction == "SHORT" else "Long"
        side_word = f"[CONTRA] {'Long' if direction == 'LONG' else 'Short'} (from {raw_word})" if is_contra else raw_word
        wall_word = "Ask" if raw_direction == "SHORT" else "Bid"
        rationale = (
            f"{side_word} triggered at ${entry_q} HVN: "
            f"{dom_wall.wall_multiplier:.1f}x {wall_word} wall absorbed "
            f"{absorption.cumulative_delta:+} delta with {disp_pct}% price displacement "
            f"(R:R {rr_ratio}x)"
        )

        return TradeSignal(
            symbol=self.cfg.symbol,
            direction=direction,
            entry_price=entry_q,
            stop_loss=stop_loss,
            take_profit=take_profit,
            reward_risk_ratio=rr_ratio,
            confidence=confidence,
            hvn_zone=active_zone,
            dom_wall=dom_wall,
            absorption=absorption,
            timestamp_ms=timestamp_ms,
            rationale=rationale,
        )

    def to_trade_ticket(
        self,
        signal: TradeSignal,
        account_equity: Decimal,
        leverage: int = 5,
    ) -> TradeTicket:
        """
        Convert a TradeSignal into a KEV.ai / BinanceAtomicExecutor compatible TradeTicket.
        Uses strict Decimal risk budgeting based on stop distance.
        """
        risk_budget = (account_equity * self.cfg.max_risk_per_trade_pct).quantize(
            Decimal("0.0001"), rounding=ROUND_DOWN
        )
        stop_dist = abs(signal.entry_price - signal.stop_loss)
        if stop_dist <= ZERO:
            stop_dist = self.cfg.tick_size

        raw_qty = risk_budget / stop_dist
        if self.symbol_cfg is not None:
            qty = self.symbol_cfg.quantize_quantity(raw_qty)
            qty = max(qty, self.symbol_cfg.min_quantity)
            friction = self.symbol_cfg.round_trip_taker_friction()
        else:
            qty = raw_qty.quantize(Decimal("0.001"), rounding=ROUND_DOWN)
            friction = Decimal("0.0016")

        notional = (qty * signal.entry_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        raw_gain_pct = abs(signal.take_profit - signal.entry_price) / max(signal.entry_price, ONE)
        net_expected_gain_pct = (raw_gain_pct - friction).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        return TradeTicket(
            symbol=signal.symbol,
            side="SELL" if signal.direction == "SHORT" else "BUY",
            entry_price=signal.entry_price,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            quantity=qty,
            notional_usd=notional,
            effective_leverage=leverage,
            risk_budget_usd=risk_budget,
            reward_risk_ratio=signal.reward_risk_ratio,
            net_expected_gain_pct=net_expected_gain_pct,
            is_scalp=True,
            forecast_confidence=signal.confidence,
            bot_source="HVN_ABSORPTION",
        )

    def get_telemetry_snapshot(self) -> Dict[str, Any]:
        """Return full JSON-serializable state for the mother-app WebUI dashboard."""
        nearest_res, nearest_sup = (None, None)
        if self.last_price > ZERO and self.last_hvns:
            nearest_res, nearest_sup = self.hvn_detector.find_nearest_zones(self.last_price, self.last_hvns)

        return {
            "state": self.state.value,
            "symbol": self.cfg.symbol,
            "enabled": self.cfg.enabled,
            "in_position": self.in_position,
            "last_price": str(self.last_price),
            "last_timestamp_ms": self.last_timestamp_ms,
            "readiness": self.last_readiness.to_dict(),
            "ladder": {
                "nearest_resistance_hvn": nearest_res.to_dict() if nearest_res else None,
                "nearest_support_hvn": nearest_sup.to_dict() if nearest_sup else None,
                "active_dom_wall": self.last_dom_wall.to_dict() if self.last_dom_wall else None,
                "all_hvns": [z.to_dict() for z in self.last_hvns[-8:]],
                "last_signal": self.last_signal.to_dict() if self.last_signal else None,
            },
            "last_absorption": self.last_absorption.to_dict() if self.last_absorption else None,
            "config": self.cfg.to_dict(),
            "audit_log": [entry.to_dict() for entry in list(self.audit_log)[:30]],
        }
