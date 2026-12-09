"""
src/quant/darwin/audit_logger.py — Structured JSONL Audit Logger for Darwin Core.

Records deterministic structured events for every cell transition, hysteresis hold/flip,
EV_net veto, universe swap, and MAP-Elites genome promotion without float coercion loss.
"""

from __future__ import annotations

from collections import deque
import datetime
from decimal import Decimal
import json
import os
import threading
from typing import Any, Deque, Dict, List, Optional


def _serialize_value(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _serialize_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize_value(v) for v in obj]
    return obj


class DarwinAuditLogger:
    """Thread-safe JSONL event recorder with bounded in-memory ring buffer."""

    def __init__(
        self,
        log_path: Optional[str] = None,
        max_memory_events: int = 500,
    ):
        self.log_path = log_path
        self._lock = threading.Lock()
        self._events: Deque[Dict[str, Any]] = deque(maxlen=max_memory_events)

    def emit(
        self,
        event_type: str,
        payload: Dict[str, Any],
        symbol: Optional[str] = None,
        timestamp_utc: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        ts = timestamp_utc or datetime.datetime.now(datetime.timezone.utc)
        record: Dict[str, Any] = {
            "ts_utc": ts.isoformat(),
            "event_type": event_type,
            "symbol": symbol,
            "payload": _serialize_value(payload),
        }

        with self._lock:
            self._events.append(record)
            if self.log_path:
                parent = os.path.dirname(self.log_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, sort_keys=True) + "\n")

        return record

    def recent_events(self, event_type: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            if event_type is None:
                items = list(self._events)
            else:
                items = [e for e in self._events if e.get("event_type") == event_type]
            return items[-limit:]
