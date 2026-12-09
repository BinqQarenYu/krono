"""
src/quant/strategies/hvn_absorption/hooks.py — Extensibility Hooks.

1. RegimeFilterHook: Pluggable pre-filter pausing mean-reversion during parabolic breakouts.
2. OnnxScorerHook: Optional microstructure confidence scorer (nano_microscope.onnx compatible).
"""

from decimal import Decimal
import os
from typing import Optional, Protocol, Tuple

from src.quant.strategies.hvn_absorption.models import MicrostructureFeatures


class RegimeFilterHook(Protocol):
    """Pluggable pre-filter interface for macro trend / volatility / session gates."""

    def allow_mean_reversion(
        self,
        current_price: Decimal,
        atr_1m: Decimal,
        short_window_return_pct: float,
    ) -> Tuple[bool, str]:
        """Return (allowed, reason)."""
        ...


class OnnxScorerHook(Protocol):
    """Optional secondary ML quality filter / position-size scaler."""

    def score(self, features: MicrostructureFeatures) -> float:
        """Return probability/confidence in [0.0, 1.0]."""
        ...


class ParabolicBreakoutRegimeFilter:
    """
    Default Regime Filter: pauses counter-trend mean-reversion if price is in a
    parabolic directional impulse exceeding `max_impulse_atr_mult` * ATR_1m.
    """

    def __init__(self, max_impulse_atr_mult: float = 3.5):
        self.max_impulse_atr_mult = max_impulse_atr_mult

    def allow_mean_reversion(
        self,
        current_price: Decimal,
        atr_1m: Decimal,
        short_window_return_pct: float,
    ) -> Tuple[bool, str]:
        if current_price <= Decimal("0") or atr_1m <= Decimal("0"):
            return True, "Regime OK"
        atr_pct = float(atr_1m / current_price)
        impulse_in_atrs = abs(short_window_return_pct) / max(atr_pct, 1e-6)
        if impulse_in_atrs > self.max_impulse_atr_mult:
            return (
                False,
                f"Parabolic impulse ({impulse_in_atrs:.1f}x ATR > {self.max_impulse_atr_mult:.1f}x)",
            )
        return True, "Mean-reversion regime favorable"


class NanoMicroscopeOnnxScorer:
    """
    Optional ONNX confidence scorer compatible with `nano_microscope.onnx`.
    Falls back cleanly to a deterministic microstructure logistic score when
    onnxruntime or the ONNX artifact is absent so standalone rule execution never breaks.
    """

    def __init__(self, model_path: str):
        self.model_path = model_path
        self._session: Optional[object] = None
        self._input_name: Optional[str] = None
        if model_path and os.path.exists(model_path):
            try:
                import onnxruntime as ort  # type: ignore
                self._session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
                self._input_name = self._session.get_inputs()[0].name
            except Exception:
                self._session = None

    def score(self, features: MicrostructureFeatures) -> float:
        vec = features.to_vector()
        if self._session is not None and self._input_name is not None:
            try:
                import numpy as np
                arr = np.array([vec], dtype=np.float32)
                out = self._session.run(None, {self._input_name: arr})
                val = float(out[0].ravel()[-1])
                return max(0.0, min(1.0, val))
            except Exception:
                pass

        # Deterministic fallback logistic calibration over the 5 microstructure features
        import math
        raw = (
            -0.6 * min(features.hvn_distance_atr, 2.0)
            + 1.4 * features.dom_persistence_score
            + 0.8 * min(abs(features.delta_imbalance), 1.0)
            + 0.5 * features.queue_depletion_rate
            + 0.45 * min(features.absorption_efficiency, 4.0)
            - 1.1
        )
        return 1.0 / (1.0 + math.exp(-raw))
