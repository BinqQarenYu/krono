"""
One-shot idempotent backfill of existing Pure Kronos-AI paper trades (BOT-08 1h,
BOT-09 15m, BOT-10 5m) into `data/unified_trade_ledger.db`, followed by an APHA
clustering + synthesis cycle.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ledger.writer import UnifiedLedgerWriter
from learning.apha_trainer import AphaTrainer


SOURCES = [
    ("PURE_KRONOS_AI_1H", "1H", REPO_ROOT / "data" / "kronos_ai_bot" / "bot_state.json"),
    ("PURE_KRONOS_AI_15M", "15M", REPO_ROOT / "data" / "kronos_ai_bot_15m" / "bot_state.json"),
    ("PURE_KRONOS_AI_5M", "5M", REPO_ROOT / "data" / "kronos_ai_bot_5m" / "bot_state.json"),
]


def backfill() -> int:
    writer = UnifiedLedgerWriter(start_async_worker=False)
    inserted = 0
    for bot_id, tf, path in SOURCES:
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        for t in data.get("closed_trades", []):
            opened_ms = int(t.get("opened_at_ms", 0) or 0)
            closed_ms = int(t.get("closed_at_ms", 0) or 0)
            ts_open = datetime.fromtimestamp(opened_ms / 1000.0, tz=timezone.utc).isoformat()
            ts_close = datetime.fromtimestamp(closed_ms / 1000.0, tz=timezone.utc).isoformat()
            writer.write_trade({
                "trade_id": str(t["position_id"]),
                "timestamp_open": ts_open,
                "timestamp_close": ts_close,
                "bot_id": bot_id,
                "mode": "PAPER",
                "strategy_tag": f"KRONOS_PURE_{tf}",
                "symbol": str(t["symbol"]),
                "side": "LONG" if str(t.get("direction", "")).upper() in ("LONG", "BUY") else "SHORT",
                "entry_price": Decimal(str(t.get("entry_price", "0"))),
                "exit_price": Decimal(str(t.get("exit_price", "0"))),
                "position_size": Decimal(str(t.get("quantity", "0"))),
                "fees_paid": Decimal(str(t.get("fees_and_funding_usd", "0"))),
                "slippage_bps": Decimal("2.0"),
                "net_pnl": Decimal(str(t.get("net_pnl_usd", "0"))),
                "net_pnl_pct": Decimal(str(t.get("net_return_pct", "0"))),
                "exit_reason": t.get("exit_reason", "UNKNOWN"),
                "market_regime_snapshot": {
                    "timeframe": tf,
                    "exit_reason": t.get("exit_reason", "UNKNOWN"),
                    "p_dir": t.get("p_dir"),
                    "p_tp_predicted": t.get("p_tp_predicted"),
                    "ev_net_predicted_pct": t.get("ev_net_predicted_pct"),
                    "regime": "UNKNOWN",
                },
            })
            inserted += 1
    writer.close()
    return inserted


if __name__ == "__main__":
    n = backfill()
    print(f"Backfilled {n} closed paper trades into unified_trade_ledger.db")
    ledger = UnifiedLedgerWriter(start_async_worker=False)
    trainer = AphaTrainer(ledger=ledger)
    t1 = trainer.run_tier1_clustering(force=True)
    t2 = trainer.run_tier2_synthesis(force=True)
    ledger.close()
    print("APHA Tier 1:", json.dumps(t1, indent=2, default=str))
    print("APHA Tier 2:", json.dumps(t2, indent=2, default=str))
