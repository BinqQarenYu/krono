"""
src/quant/unified_trade_reporter.py — Single Canonical Trade Ledger Reporter for All Kronos Bots.

Every current bot (MACRO, LIGHTNING, STALKING_TIGER, NEON, CAPITAL_RECYCLER, ALPHA_BRAIN,
HVN_ABSORPTION, KRONOS_AI) and EVERY future bot appends completed PAPER and LIVE trades
to `data/unified_trades_ledger.jsonl` via `report_unified_trade(...)`.

ALPHA Brain reads `data/unified_trades_ledger.jsonl` directly so new/future bots work
with zero custom wiring.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import datetime
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional


LEDGER_REL_PATH = os.path.join("data", "unified_trades_ledger.jsonl")
_LOCK = threading.Lock()
ZERO = Decimal("0")
HUNDRED = Decimal("100")

_BOT_CATALOG_PATH = os.path.join("data", "bot_catalog.json")

_DEFAULT_KNOWN_BOT_META: Dict[str, Dict[str, str]] = {
    "MACRO": {"bot_id": "MACRO", "bot_label": "BOT-01 MACRO"},
    "MACRO_STORM": {"bot_id": "MACRO", "bot_label": "BOT-01 MACRO"},
    "PAPER_BOT": {"bot_id": "MACRO", "bot_label": "BOT-01 MACRO"},
    "LIGHTNING": {"bot_id": "LIGHTNING", "bot_label": "BOT-02 LIGHTNING"},
    "SCALP": {"bot_id": "LIGHTNING", "bot_label": "BOT-02 LIGHTNING"},
    "APEX_SCALPER": {"bot_id": "LIGHTNING", "bot_label": "BOT-02 LIGHTNING"},
    "STALKING_TIGER": {"bot_id": "STALKING_TIGER", "bot_label": "BOT-03 TIGER"},
    "TIGER": {"bot_id": "STALKING_TIGER", "bot_label": "BOT-03 TIGER"},
    "NEON": {"bot_id": "NEON", "bot_label": "BOT-04 NEON"},
    "NEON_READONLY": {"bot_id": "NEON", "bot_label": "BOT-04 NEON"},
    "CAPITAL_RECYCLER": {"bot_id": "CAPITAL_RECYCLER", "bot_label": "BOT-05 RECYCLER"},
    "RECYCLER": {"bot_id": "CAPITAL_RECYCLER", "bot_label": "BOT-05 RECYCLER"},
    "ALPHA_BRAIN": {"bot_id": "ALPHA_BRAIN", "bot_label": "BOT-06 ALPHA"},
    "ALPHA": {"bot_id": "ALPHA_BRAIN", "bot_label": "BOT-06 ALPHA"},
    "HVN_ABSORPTION": {"bot_id": "HVN_ABSORPTION", "bot_label": "BOT-07 HVN-ABS"},
    "HVN": {"bot_id": "HVN_ABSORPTION", "bot_label": "BOT-07 HVN-ABS"},
    "KRONOS_AI": {"bot_id": "KRONOS_AI", "bot_label": "BOT-08 KRONOS-AI"},
    "PURE_KRONOS": {"bot_id": "KRONOS_AI", "bot_label": "BOT-08 KRONOS-AI"},
    "KRONOS": {"bot_id": "KRONOS_AI", "bot_label": "BOT-08 KRONOS-AI"},
}


def _load_bot_catalog_meta() -> Dict[str, Dict[str, str]]:
    meta = dict(_DEFAULT_KNOWN_BOT_META)
    try:
        if os.path.exists(_BOT_CATALOG_PATH):
            with open(_BOT_CATALOG_PATH, "r", encoding="utf-8") as f:
                doc = json.load(f)
            for row in doc.get("bots") or []:
                canon = str(row.get("canonicalId") or "").strip().upper()
                label = str(row.get("label") or canon).strip()
                if not canon:
                    continue
                entry = {"bot_id": canon, "bot_label": label}
                meta[canon] = entry
                for alias in row.get("aliases") or []:
                    a = str(alias or "").strip().upper()
                    if a:
                        meta[a] = entry
    except Exception:
        pass
    return meta


_KNOWN_BOT_META: Dict[str, Dict[str, str]] = _load_bot_catalog_meta()


def _dec(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else Decimal(default)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def normalize_bot_identity(raw_bot_id: str, custom_label: Optional[str] = None) -> Dict[str, str]:
    cleaned = re.sub(r"[^A-Z0-9]+", "_", str(raw_bot_id or "MACRO").strip().upper()).strip("_")
    if cleaned in _KNOWN_BOT_META:
        base = _KNOWN_BOT_META[cleaned]
        return {
            "bot_id": base["bot_id"],
            "bot_label": custom_label.strip() if custom_label and custom_label.strip() else base["bot_label"],
        }
    safe_id = cleaned or "UNKNOWN_BOT"
    return {
        "bot_id": safe_id,
        "bot_label": custom_label.strip() if custom_label and custom_label.strip() else safe_id.replace("_", "-"),
    }


def _fmt_price(d: Decimal) -> str:
    ad = abs(d)
    if ad == ZERO:
        return "0.00"
    if ad < Decimal("0.01"):
        return f"{d.quantize(Decimal('0.0000001'), rounding=ROUND_HALF_UP)}"
    if ad < Decimal("1"):
        return f"{d.quantize(Decimal('0.00001'), rounding=ROUND_HALF_UP)}"
    if ad < Decimal("50"):
        return f"{d.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)}"
    return f"{d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def _parse_iso_ms(ts: Any, fallback_ms: int) -> int:
    if isinstance(ts, (int, float)) and ts > 0:
        return int(ts)
    if isinstance(ts, str) and ts.strip():
        try:
            iso = ts.strip().replace("Z", "+00:00")
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            pass
    return fallback_ms


def report_unified_trade(
    *,
    bot_id: str,
    symbol: str,
    side: str,
    execution_mode: str = "PAPER",
    entry_price: Any = "0",
    exit_price: Any = None,
    quantity: Any = "0",
    notional_usd: Any = None,
    fee_usd: Any = "0",
    slippage_usd: Any = "0",
    gross_pnl_usd: Any = None,
    realized_pnl_usd: Any = None,
    return_pct: Any = None,
    trade_id: Optional[str] = None,
    order_id: Optional[str] = None,
    exit_reason: Optional[str] = None,
    entry_time: Optional[str] = None,
    close_time: Optional[str] = None,
    timestamp_ms: Optional[int] = None,
    bot_label: Optional[str] = None,
    strategy_archetype: Optional[str] = None,
    provenance: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    ledger_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Append a normalized paper or live trade record to `data/unified_trades_ledger.jsonl`."""
    ident = normalize_bot_identity(bot_id, bot_label)
    mode_u = "LIVE" if str(execution_mode or "PAPER").strip().upper() == "LIVE" else "PAPER"
    prov_u = (
        "LIVE"
        if mode_u == "LIVE"
        else ("LEGACY_PAPER" if str(provenance or "").strip().upper() == "LEGACY_PAPER" else "REALISTIC_PAPER")
    )

    sym_u = str(symbol or "BTCUSDT").strip().upper()
    side_u = "BUY" if str(side or "BUY").strip().upper() in ("BUY", "LONG") else "SELL"
    direction_u = "LONG" if side_u == "BUY" else "SHORT"

    entry_d = _dec(entry_price, "0")
    exit_d = _dec(exit_price if exit_price is not None else entry_price, "0")
    qty_d = abs(_dec(quantity, "0"))
    notl_raw = _dec(notional_usd, "0")
    notl_d = notl_raw if notl_raw > ZERO else (entry_d if entry_d > ZERO else exit_d) * qty_d
    fee_d = abs(_dec(fee_usd, "0"))
    slip_d = abs(_dec(slippage_usd, "0"))

    if gross_pnl_usd is not None and gross_pnl_usd != "":
        gross_d = _dec(gross_pnl_usd, "0")
    elif entry_d > ZERO and exit_d > ZERO and qty_d > ZERO and entry_d != exit_d:
        diff = (exit_d - entry_d) if direction_u == "LONG" else (entry_d - exit_d)
        gross_d = diff * qty_d
    elif realized_pnl_usd is not None and realized_pnl_usd != "":
        gross_d = _dec(realized_pnl_usd, "0") + fee_d
    else:
        gross_d = ZERO

    net_d = (
        _dec(realized_pnl_usd, "0")
        if realized_pnl_usd is not None and realized_pnl_usd != ""
        else (gross_d - fee_d - slip_d)
    )
    ret_d = (
        _dec(return_pct, "0")
        if return_pct is not None and return_pct != ""
        else ((net_d / notl_d) * HUNDRED if notl_d > ZERO else ZERO)
    )

    if net_d > Decimal("0.0001"):
        outcome = "WIN"
    elif net_d < Decimal("-0.0001"):
        outcome = "LOSS"
    elif entry_d == exit_d and gross_d == ZERO:
        outcome = "OPEN"
    else:
        outcome = "EVEN"

    now_ms = int(time.time() * 1000)
    entry_ms = _parse_iso_ms(entry_time, timestamp_ms or now_ms)
    close_ms = _parse_iso_ms(close_time, timestamp_ms or entry_ms)
    ts_ms = int(timestamp_ms) if timestamp_ms and int(timestamp_ms) > 0 else max(entry_ms, close_ms)

    tid = str(trade_id or order_id or f"{ident['bot_id']}_{sym_u}_{ts_ms}").strip()
    record: Dict[str, Any] = {
        "trade_id": tid,
        "bot_id": ident["bot_id"],
        "bot_label": ident["bot_label"],
        "execution_mode": mode_u,
        "provenance": prov_u,
        "symbol": sym_u,
        "side": side_u,
        "direction": direction_u,
        "entry_price": _fmt_price(entry_d),
        "exit_price": _fmt_price(exit_d),
        "quantity": str(qty_d.normalize() if qty_d != ZERO else Decimal("0")),
        "notional_usd": f"{notl_d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}",
        "fee_usd": f"{fee_d.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)}",
        "slippage_usd": f"{slip_d.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)}",
        "gross_pnl_usd": f"{gross_d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}",
        "realized_pnl_usd": f"{net_d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}",
        "return_pct": f"{ret_d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}",
        "outcome": outcome,
        "exit_reason": str(exit_reason or ("EXCHANGE_SETTLED" if mode_u == "LIVE" else "PAPER_SETTLED")).upper(),
        "entry_time": datetime.datetime.fromtimestamp(entry_ms / 1000.0, tz=datetime.timezone.utc).isoformat(),
        "close_time": datetime.datetime.fromtimestamp(close_ms / 1000.0, tz=datetime.timezone.utc).isoformat(),
        "timestamp_ms": ts_ms,
    }
    if order_id:
        record["order_id"] = str(order_id)
    if strategy_archetype:
        record["strategy_archetype"] = str(strategy_archetype).upper()
    if meta:
        record["meta"] = meta

    target = ledger_path or LEDGER_REL_PATH
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _LOCK:
            with open(target, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
    except Exception:
        pass
    return record


def read_unified_trades(ledger_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read deduplicated unified trades ordered chronologically."""
    target = ledger_path or LEDGER_REL_PATH
    if not os.path.exists(target):
        return []
    dedup: Dict[str, Dict[str, Any]] = {}
    with open(target, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
                tid = str(row.get("trade_id") or "")
                bid = str(row.get("bot_id") or "")
                if tid and bid:
                    dedup[f"{bid}::{tid}"] = row
            except Exception:
                continue
    rows = list(dedup.values())
    rows.sort(key=lambda r: int(r.get("timestamp_ms") or 0))
    return rows
