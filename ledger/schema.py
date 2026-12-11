"""
ledger/schema.py — SQLite WAL schema for `unified_trade_ledger` & deterministic post-trade attribution.

Strict Decimal financial math for outcome classification; SQLite WAL mode for concurrent
multi-bot writes without blocking hot order/signal loops.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import os
import sqlite3
from typing import Any, Dict, Optional, Tuple

WIN_CODES = (
    "TREND_CONTINUATION",
    "FLOW_SURGE_CAPTURED",
    "MEAN_REVERSION_SNAP",
    "TRAILING_TP_LOCKED",
    "VOLATILITY_EXPANSION",
)

LOSS_CODES = (
    "FALSE_BREAKOUT_STOP",
    "REGIME_FLIP_MID_TRADE",
    "FRICTION_SLIPPAGE_DRAG",
    "CVD_DIVERGENCE_TRAP",
    "MAX_HOLD_TIMEOUT",
    "STOP_HUNT_WICK",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS unified_trade_ledger (
    trade_id TEXT PRIMARY KEY,
    timestamp_open TEXT NOT NULL,
    timestamp_close TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('PAPER', 'LIVE')),
    strategy_tag TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    position_size REAL NOT NULL,
    fees_paid REAL NOT NULL,
    slippage_bps REAL NOT NULL,
    net_pnl REAL NOT NULL,
    net_pnl_pct REAL NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('WIN', 'LOSS', 'BREAKEVEN')),
    win_reason TEXT,
    loss_reason TEXT,
    market_regime_snapshot TEXT NOT NULL,
    ollama_cluster_id TEXT,
    apha_processed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_utl_ts_close ON unified_trade_ledger(timestamp_close);
CREATE INDEX IF NOT EXISTS idx_utl_bot_mode ON unified_trade_ledger(bot_id, mode);
CREATE INDEX IF NOT EXISTS idx_utl_apha_proc ON unified_trade_ledger(apha_processed);
CREATE INDEX IF NOT EXISTS idx_utl_cluster ON unified_trade_ledger(ollama_cluster_id);
"""


def _d(val: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def init_ledger_db(db_path: str) -> sqlite3.Connection:
    """Initialize SQLite WAL database and return a configured connection."""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def classify_trade_outcome(trade: Dict[str, Any]) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Deterministic post-trade attribution using standardized taxonomy codes + quantitative context.

    Returns: (outcome, win_reason, loss_reason)
    """
    net_pnl = _d(trade.get("net_pnl", "0"))
    net_pnl_pct = _d(trade.get("net_pnl_pct", "0"))
    fees_paid = _d(trade.get("fees_paid", "0"))
    slippage_bps = _d(trade.get("slippage_bps", "0"))
    exit_reason = str(trade.get("exit_reason", "")).upper()
    strategy_tag = str(trade.get("strategy_tag", "")).upper()

    snap_raw = trade.get("market_regime_snapshot", {})
    if isinstance(snap_raw, str):
        try:
            snap = json.loads(snap_raw)
        except Exception:
            snap = {}
    elif isinstance(snap_raw, dict):
        snap = snap_raw
    else:
        snap = {}

    vol_ratio = _d(snap.get("volatility_expansion", snap.get("volatility", "0")))
    trend_score = _d(snap.get("trend_score", "0"))
    cvd_delta = _d(snap.get("cvd_delta", "0"))
    entry_regime = str(snap.get("entry_regime", snap.get("regime", ""))).upper()
    exit_regime = str(snap.get("exit_regime", entry_regime)).upper()
    side = str(trade.get("side", "LONG")).upper()

    if abs(net_pnl) <= Decimal("0.005") or abs(net_pnl_pct) < Decimal("0.0002"):
        return ("BREAKEVEN", None, None)

    if net_pnl > Decimal("0"):
        if "TRAIL" in exit_reason or "BREAKEVEN" in exit_reason:
            code = "TRAILING_TP_LOCKED"
        elif "VOL" in strategy_tag or vol_ratio >= Decimal("1.5"):
            code = "VOLATILITY_EXPANSION"
        elif "MEAN" in strategy_tag or "HVN" in strategy_tag or "REVERSION" in strategy_tag:
            code = "MEAN_REVERSION_SNAP"
        elif (side == "LONG" and cvd_delta > Decimal("0")) or (side == "SHORT" and cvd_delta < Decimal("0")):
            code = "FLOW_SURGE_CAPTURED"
        else:
            code = "TREND_CONTINUATION"
        reason = (
            f"{code}: net_pnl={net_pnl:+.4f} ({net_pnl_pct * Decimal('100'):+.2f}%), "
            f"trend={trend_score:.2f}, vol={vol_ratio:.2f}, exit={exit_reason or 'TP'}"
        )
        return ("WIN", reason, None)

    # Loss attribution
    gross_est = net_pnl + fees_paid
    if "TIMEOUT" in exit_reason or "HORIZON" in exit_reason:
        code = "MAX_HOLD_TIMEOUT"
    elif gross_est > Decimal("0") or slippage_bps >= Decimal("12"):
        code = "FRICTION_SLIPPAGE_DRAG"
    elif entry_regime and exit_regime and entry_regime != exit_regime:
        code = "REGIME_FLIP_MID_TRADE"
    elif (side == "LONG" and cvd_delta < Decimal("-0.25")) or (side == "SHORT" and cvd_delta > Decimal("0.25")):
        code = "CVD_DIVERGENCE_TRAP"
    elif "WICK" in exit_reason or bool(snap.get("stop_hunt_wick")):
        code = "STOP_HUNT_WICK"
    else:
        code = "FALSE_BREAKOUT_STOP"

    reason = (
        f"{code}: net_pnl={net_pnl:+.4f} ({net_pnl_pct * Decimal('100'):+.2f}%), "
        f"fees={fees_paid:.4f}, slip={slippage_bps:.1f}bps, exit={exit_reason or 'SL'}"
    )
    return ("LOSS", None, reason)
