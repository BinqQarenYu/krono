"""
ledger/writer.py — Non-blocking SQLite WAL writer & query interface for `unified_trade_ledger`.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import queue
import threading
from typing import Any, Dict, List, Optional
import uuid

from ledger.schema import classify_trade_outcome, init_ledger_db

logger = logging.getLogger("kronos.ledger.writer")

DEFAULT_LEDGER_DB = os.getenv("UNIFIED_LEDGER_DB_PATH", os.path.join("data", "unified_trade_ledger.db"))


class UnifiedLedgerWriter:
    """
    Append-only SQLite WAL ledger writer with a background flush thread so hot
    signal/order loops never block on disk I/O.
    """

    def __init__(self, db_path: Optional[str] = None, start_async_worker: bool = True):
        self.db_path = db_path or DEFAULT_LEDGER_DB
        self._conn = init_ledger_db(self.db_path)
        self._lock = threading.RLock()
        self._queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=4096)
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        if start_async_worker:
            self._worker_thread = threading.Thread(target=self._drain_loop, name="UnifiedLedgerWriter", daemon=True)
            self._worker_thread.start()

    def enqueue_trade(self, trade: Dict[str, Any]) -> str:
        """Non-blocking enqueue for hot signal/order loops. Returns trade_id."""
        rec = dict(trade)
        if not rec.get("trade_id"):
            rec["trade_id"] = str(uuid.uuid4())
        try:
            self._queue.put_nowait(rec)
        except queue.Full:
            logger.warning("Unified ledger queue full — falling back to direct write for %s", rec["trade_id"])
            self.write_trade(rec)
        return str(rec["trade_id"])

    def write_trade(self, trade: Dict[str, Any]) -> str:
        """Atomically insert a single closed trade with deterministic attribution."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        trade_id = str(trade.get("trade_id") or uuid.uuid4())
        outcome, win_reason, loss_reason = classify_trade_outcome(trade)
        if trade.get("win_reason"):
            win_reason = str(trade["win_reason"])
        if trade.get("loss_reason"):
            loss_reason = str(trade["loss_reason"])

        snap = trade.get("market_regime_snapshot", {})
        snap_json = snap if isinstance(snap, str) else json.dumps(snap, default=str)

        row = (
            trade_id,
            str(trade.get("timestamp_open") or now_iso),
            str(trade.get("timestamp_close") or now_iso),
            str(trade.get("bot_id") or "kronos_fm"),
            str(trade.get("mode") or "PAPER").upper(),
            str(trade.get("strategy_tag") or "KRONOS_TREND_FORECAST"),
            str(trade.get("symbol") or "BTCUSDT").upper(),
            str(trade.get("side") or "LONG").upper(),
            float(trade.get("entry_price", 0.0)),
            float(trade.get("exit_price", 0.0)),
            float(trade.get("position_size", 0.0)),
            float(trade.get("fees_paid", 0.0)),
            float(trade.get("slippage_bps", 0.0)),
            float(trade.get("net_pnl", 0.0)),
            float(trade.get("net_pnl_pct", 0.0)),
            outcome,
            win_reason,
            loss_reason,
            snap_json,
            trade.get("ollama_cluster_id"),
            int(trade.get("apha_processed", 0)),
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO unified_trade_ledger (
                    trade_id, timestamp_open, timestamp_close, bot_id, mode, strategy_tag,
                    symbol, side, entry_price, exit_price, position_size, fees_paid,
                    slippage_bps, net_pnl, net_pnl_pct, outcome, win_reason, loss_reason,
                    market_regime_snapshot, ollama_cluster_id, apha_processed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            self._conn.commit()
        return trade_id

    def _drain_loop(self) -> None:
        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                self._queue.task_done()
                break
            try:
                self.write_trade(item)
            except Exception as exc:
                logger.warning("Unified ledger write error: %s", exc)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> None:
        """Drain any queued trades synchronously (safe for graceful shutdown)."""
        deadline = threading.Event()
        if self._worker_thread and self._worker_thread.is_alive():
            end_t = datetime.datetime.now().timestamp() + timeout
            while not self._queue.empty() and datetime.datetime.now().timestamp() < end_t:
                deadline.wait(0.05)
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
                if item is not None:
                    self.write_trade(item)
                self._queue.task_done()
            except queue.Empty:
                break

    def close(self) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        self.flush()
        with self._lock:
            self._conn.close()

    def query_trades(
        self,
        bot_id: Optional[str] = None,
        mode: Optional[str] = None,
        strategy_tag: Optional[str] = None,
        outcome: Optional[str] = None,
        ollama_cluster_id: Optional[str] = None,
        apha_processed: Optional[int] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if bot_id:
            clauses.append("bot_id = ?")
            params.append(bot_id)
        if mode:
            clauses.append("mode = ?")
            params.append(mode.upper())
        if strategy_tag:
            clauses.append("strategy_tag = ?")
            params.append(strategy_tag)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome.upper())
        if ollama_cluster_id:
            clauses.append("ollama_cluster_id = ?")
            params.append(ollama_cluster_id)
        if apha_processed is not None:
            clauses.append("apha_processed = ?")
            params.append(int(apha_processed))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM unified_trade_ledger {where_sql} ORDER BY timestamp_close DESC LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def fetch_by_stage(self, apha_processed: int, limit: int = 25) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM unified_trade_ledger WHERE apha_processed = ? ORDER BY timestamp_close ASC LIMIT ?",
                (int(apha_processed), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_clustered(self, trade_cluster_map: Dict[str, str]) -> int:
        if not trade_cluster_map:
            return 0
        with self._lock:
            cur = self._conn.executemany(
                "UPDATE unified_trade_ledger SET ollama_cluster_id = ?, apha_processed = 1 WHERE trade_id = ?",
                [(cid, tid) for tid, cid in trade_cluster_map.items()],
            )
            self._conn.commit()
            return cur.rowcount

    def mark_synthesized(self, trade_ids: List[str]) -> int:
        if not trade_ids:
            return 0
        with self._lock:
            cur = self._conn.executemany(
                "UPDATE unified_trade_ledger SET apha_processed = 2 WHERE trade_id = ?",
                [(tid,) for tid in trade_ids],
            )
            self._conn.commit()
            return cur.rowcount
