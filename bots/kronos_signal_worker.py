"""
bots/kronos_signal_worker.py — 24/7 Kronos Foundation Model Signal Worker.

Wraps `KronosTokenizer`, `Kronos`, and `KronosPredictor` with:
- Strict tail-slicing (`df.iloc[-max_context:].copy()`, AGENTS.md Invariant #2).
- Strict `Decimal` financial accounting (AGENTS.md Invariant #1).
- Fail-closed AWS-only live guard (AGENTS.md Invariant #8).
- `mtime`-cached APHA policy gate (`apha_knowledge_state.json`) for regime vetoes,
  `weight_multiplier` sizing, and `min_expected_return_bps` threshold overrides.
- Non-blocking closed-trade emission to `UnifiedLedgerWriter`.
"""

from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

import pandas as pd

from ledger.writer import UnifiedLedgerWriter

logger = logging.getLogger("kronos.bots.signal_worker")

ZERO = Decimal("0")
Q6 = Decimal("0.000001")
Q4 = Decimal("0.0001")


def _d(val: Any) -> Decimal:
    return Decimal(str(val))


class AphaPolicyGate:
    """`mtime`-cached reader for `apha_knowledge_state.json` (zero hot-loop disk thrash)."""

    def __init__(self, state_path: Optional[str] = None):
        self.state_path = state_path or os.getenv(
            "APHA_KNOWLEDGE_STATE_PATH", os.path.join("data", "apha_knowledge_state.json")
        )
        self._cached_mtime: float = -1.0
        self._cached_state: Dict[str, Any] = {"policies": {}, "vetoed_regimes": {}, "lessons": []}

    def get_state(self) -> Dict[str, Any]:
        if not os.path.exists(self.state_path):
            return self._cached_state
        try:
            mtime = os.path.getmtime(self.state_path)
            if mtime != self._cached_mtime:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    self._cached_state = json.load(f)
                self._cached_mtime = mtime
        except Exception as exc:
            logger.debug("APHA policy reload notice: %s", exc)
        return self._cached_state

    def evaluate(
        self,
        bot_id: str,
        strategy_tag: str,
        regime: str,
        symbol: str = "",
        default_min_bps: Decimal = Decimal("15"),
    ) -> Tuple[bool, Decimal, Decimal, str]:
        """
        Returns: (allowed, weight_multiplier, min_expected_return_bps, reason)
        """
        st = self.get_state()
        regime_u = str(regime or "UNKNOWN").upper()
        vetoes = st.get("vetoed_regimes") or {}
        for vkey in (f"{bot_id}|{strategy_tag}|{symbol}", f"{bot_id}|{strategy_tag}", bot_id):
            if regime_u in [str(x).upper() for x in (vetoes.get(vkey) or [])]:
                return (False, ZERO, default_min_bps, f"APHA_VETO:{vkey}@{regime_u}")

        policies = st.get("policies") or {}
        pol = policies.get(f"{bot_id}|{strategy_tag}|{regime_u}") or policies.get(f"{bot_id}|{strategy_tag}") or {}
        mult = _d(pol.get("weight_multiplier", "1.0"))
        mult = max(ZERO, min(Decimal("1.5"), mult))
        min_bps = _d(pol.get("min_expected_return_bps", str(default_min_bps)))
        if mult <= ZERO:
            return (False, ZERO, min_bps, f"APHA_ZERO_WEIGHT:{bot_id}|{strategy_tag}@{regime_u}")
        return (True, mult, min_bps, "APHA_ALLOWED")


class KronosSignalWorker:
    """24/7 Kronos Foundation Model signal & trade lifecycle worker."""

    def __init__(
        self,
        ledger: UnifiedLedgerWriter,
        policy_gate: Optional[AphaPolicyGate] = None,
        predictor: Optional[Any] = None,
        bot_id: str = "kronos_fm",
        mode: str = "PAPER",
        base_position_usd: Decimal = Decimal("100.00"),
        taker_fee_rate: Decimal = Decimal("0.0005"),
        slippage_bps: Decimal = Decimal("2.0"),
        state_file: Optional[str] = None,
        ohlcv_fetcher: Optional[Callable[[str, int], pd.DataFrame]] = None,
    ):
        self.bot_id = bot_id
        self.mode = str(mode or "PAPER").upper()
        instance_tag = os.getenv("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if self.mode == "LIVE" and instance_tag != "AWS":
            raise PermissionError("AGENTS.md Invariant #8: LIVE execution is strictly forbidden on non-AWS nodes.")

        self.ledger = ledger
        self.policy_gate = policy_gate or AphaPolicyGate()
        self.base_position_usd = _d(base_position_usd)
        self.taker_fee_rate = _d(taker_fee_rate)
        self.slippage_bps = _d(slippage_bps)
        self.state_file = state_file or os.path.join("data", f"{bot_id}_worker_state.json")
        self.ohlcv_fetcher = ohlcv_fetcher

        self.max_context = int(os.getenv("KRONOS_MAX_CONTEXT", "512"))
        self.device = os.getenv("KRONOS_DEVICE", "cpu")
        self.model_id = os.getenv("KRONOS_MODEL_ID", "NeoQuasar/Kronos-mini")
        self.tokenizer_id = os.getenv("KRONOS_TOKENIZER_ID", "NeoQuasar/Kronos-Tokenizer-2k")

        self.predictor = predictor
        self.open_positions: Dict[str, Dict[str, Any]] = {}
        self.veto_log: List[Dict[str, Any]] = []
        self.reconcile_state()

    def ensure_predictor(self) -> Any:
        if self.predictor is not None:
            return self.predictor
        repo_path = os.getenv("KRONOS_REPO_PATH", ".")
        abs_repo = os.path.abspath(repo_path)
        if abs_repo not in sys.path:
            sys.path.insert(0, abs_repo)
        from model import Kronos, KronosPredictor, KronosTokenizer

        tokenizer = KronosTokenizer.from_pretrained(self.tokenizer_id)
        model = Kronos.from_pretrained(self.model_id)
        self.predictor = KronosPredictor(
            model=model,
            tokenizer=tokenizer,
            device=self.device,
            max_context=self.max_context,
        )
        return self.predictor

    def reconcile_state(self) -> Dict[str, Any]:
        """Reconcile persisted open positions on startup/restart before new entries."""
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.open_positions = dict(saved.get("open_positions") or {})
            except Exception as exc:
                logger.warning("Worker state reconcile notice: %s", exc)
        return {"reconciled_open_positions": len(self.open_positions)}

    def persist_state(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.state_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.state_file}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"bot_id": self.bot_id, "open_positions": self.open_positions}, f, indent=2)
        os.replace(tmp, self.state_file)

    def evaluate_signal(
        self,
        symbol: str,
        raw_df: pd.DataFrame,
        regime_snapshot: Optional[Dict[str, Any]] = None,
        pred_len: int = 12,
    ) -> Dict[str, Any]:
        """Tail-slice OHLCV, run KronosPredictor, apply APHA policy gate, and return signal."""
        # AGENTS.md Invariant #2: Mandatory Tail-Slicing
        lookback_df = raw_df.iloc[-self.max_context:].copy()
        if "timestamps" in lookback_df.columns:
            x_ts = pd.to_datetime(lookback_df["timestamps"])
        else:
            x_ts = pd.Series(pd.date_range(end=pd.Timestamp.utcnow(), periods=len(lookback_df), freq="1h"))
        step = (x_ts.iloc[-1] - x_ts.iloc[-2]) if len(x_ts) >= 2 else pd.Timedelta(hours=1)
        y_ts = pd.Series([x_ts.iloc[-1] + step * (i + 1) for i in range(pred_len)])

        ohlcv = lookback_df[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
        predictor = self.ensure_predictor()
        pred_df = predictor.predict(df=ohlcv, x_timestamp=x_ts.reset_index(drop=True), y_timestamp=y_ts, pred_len=pred_len)

        spot = _d(ohlcv["close"].iloc[-1])
        pred_close = _d(pred_df["close"].iloc[-1])
        pred_high = _d(pred_df["high"].max())
        pred_low = _d(pred_df["low"].min())

        expected_ret = (pred_close - spot) / spot if spot > ZERO else ZERO
        expected_bps = abs(expected_ret) * Decimal("10000")
        vol_exp = ((pred_high - pred_low) / spot) if spot > ZERO else ZERO

        strategy_tag = "KRONOS_VOL_BREAKOUT" if vol_exp >= Decimal("0.025") else "KRONOS_TREND_FORECAST"
        side = "LONG" if expected_ret >= ZERO else "SHORT"
        snap = dict(regime_snapshot or {})
        regime = str(snap.get("regime", "TREND")).upper()
        snap.update({
            "regime": regime,
            "volatility_expansion": str(vol_exp.quantize(Q6)),
            "kronos_expected_bps": str(expected_bps.quantize(Q4)),
            "kronos_pred_close": str(pred_close.quantize(Q6)),
        })

        allowed, mult, min_bps, gate_reason = self.policy_gate.evaluate(
            bot_id=self.bot_id, strategy_tag=strategy_tag, regime=regime, symbol=symbol
        )
        if not allowed:
            self.veto_log.append({"ts": time.time(), "symbol": symbol, "strategy_tag": strategy_tag, "reason": gate_reason})
            return {"action": "VETOED", "reason": gate_reason, "strategy_tag": strategy_tag, "regime_snapshot": snap}

        if expected_bps < min_bps:
            return {"action": "SKIP_THRESHOLD", "reason": f"bps={expected_bps:.1f}<{min_bps:.1f}", "strategy_tag": strategy_tag}

        sized_usd = (self.base_position_usd * mult).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        sl_pct = max(Decimal("0.008"), min(Decimal("0.025"), vol_exp * Decimal("0.5")))
        tp_pct = max(sl_pct * Decimal("1.5"), abs(expected_ret))
        stop_loss = (spot * (Decimal("1") - sl_pct) if side == "LONG" else spot * (Decimal("1") + sl_pct)).quantize(Q6)
        take_profit = (spot * (Decimal("1") + tp_pct) if side == "LONG" else spot * (Decimal("1") - tp_pct)).quantize(Q6)

        return {
            "action": "ENTER",
            "symbol": symbol.upper(),
            "side": side,
            "strategy_tag": strategy_tag,
            "entry_price": spot,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "position_size_usd": sized_usd,
            "weight_multiplier": mult,
            "regime_snapshot": snap,
        }

    def open_position(self, sig: Dict[str, Any], max_hold_sec: int = 43200) -> Optional[Dict[str, Any]]:
        if sig.get("action") != "ENTER":
            return None
        sym = sig["symbol"]
        if sym in self.open_positions:
            return None
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        pos = {
            "position_id": str(uuid.uuid4()),
            "symbol": sym,
            "side": sig["side"],
            "strategy_tag": sig["strategy_tag"],
            "entry_price": str(sig["entry_price"]),
            "stop_loss": str(sig["stop_loss"]),
            "take_profit": str(sig["take_profit"]),
            "position_size_usd": str(sig["position_size_usd"]),
            "timestamp_open": now_iso,
            "expires_at": time.time() + max_hold_sec,
            "market_regime_snapshot": sig["regime_snapshot"],
        }
        self.open_positions[sym] = pos
        self.persist_state()
        return pos

    def check_and_close_position(
        self, symbol: str, mark_price: Decimal, exit_reason: Optional[str] = None
    ) -> Optional[str]:
        """Evaluate SL/TP/timeout and emit closed trade to `unified_trade_ledger`."""
        sym = symbol.upper()
        pos = self.open_positions.get(sym)
        if not pos:
            return None

        entry = _d(pos["entry_price"])
        sl = _d(pos["stop_loss"])
        tp = _d(pos["take_profit"])
        mark = _d(mark_price)
        side = pos["side"]

        reason = exit_reason
        if not reason:
            if side == "LONG":
                if mark <= sl:
                    reason = "SL"
                elif mark >= tp:
                    reason = "TP"
            else:
                if mark >= sl:
                    reason = "SL"
                elif mark <= tp:
                    reason = "TP"
            if not reason and time.time() >= float(pos.get("expires_at", 0)):
                reason = "MAX_HOLD_TIMEOUT"
        if not reason:
            return None

        size_usd = _d(pos["position_size_usd"])
        raw_ret = ((mark - entry) / entry) if side == "LONG" else ((entry - mark) / entry)
        gross_pnl = size_usd * raw_ret
        fees_paid = size_usd * self.taker_fee_rate * Decimal("2")
        slip_cost = size_usd * (self.slippage_bps / Decimal("10000"))
        net_pnl = (gross_pnl - fees_paid - slip_cost).quantize(Q6, rounding=ROUND_HALF_UP)
        net_pnl_pct = (net_pnl / size_usd).quantize(Q6, rounding=ROUND_HALF_UP) if size_usd > ZERO else ZERO

        trade = {
            "trade_id": pos["position_id"],
            "timestamp_open": pos["timestamp_open"],
            "timestamp_close": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "bot_id": self.bot_id,
            "mode": self.mode,
            "strategy_tag": pos["strategy_tag"],
            "symbol": sym,
            "side": side,
            "entry_price": float(entry),
            "exit_price": float(mark),
            "position_size": float(size_usd),
            "fees_paid": float(fees_paid.quantize(Q6)),
            "slippage_bps": float(self.slippage_bps),
            "net_pnl": float(net_pnl),
            "net_pnl_pct": float(net_pnl_pct),
            "exit_reason": reason,
            "market_regime_snapshot": pos["market_regime_snapshot"],
        }
        del self.open_positions[sym]
        self.persist_state()
        return self.ledger.enqueue_trade(trade)
