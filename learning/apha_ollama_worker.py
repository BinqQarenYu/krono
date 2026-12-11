"""
learning/apha_ollama_worker.py — Tier 1 Local Ollama (Qwen) Micro-Batch Clusterer.

Reads up to 25 rows with `apha_processed = 0` from `unified_trade_ledger`,
clusters recurring wins/losses via local Ollama (`num_ctx: 4096`, `format: "json"`),
appends compact summaries to `apha_cluster_buffer.jsonl`, and marks `apha_processed = 1`.
Skips cleanly without blocking if Ollama is offline or busy.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.request

from ledger.writer import UnifiedLedgerWriter

logger = logging.getLogger("kronos.apha.ollama")


def _extract_reason_code(row: Dict[str, Any]) -> str:
    raw = row.get("win_reason") or row.get("loss_reason") or row.get("outcome") or "UNKNOWN"
    return str(raw).split(":")[0].strip().upper()


class AphaOllamaWorker:
    def __init__(
        self,
        ledger: UnifiedLedgerWriter,
        ollama_base_url: Optional[str] = None,
        model: Optional[str] = None,
        cluster_buffer_path: Optional[str] = None,
        batch_size: int = 25,
        min_batch_trigger: int = 10,
        http_post_fn: Optional[Callable[[str, Dict[str, Any], float], Dict[str, Any]]] = None,
    ):
        self.ledger = ledger
        self.ollama_base_url = (ollama_base_url or os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")).rstrip("/")
        self.model = model or os.getenv("OLLAMA_QWEN_MODEL", "qwen2.5:7b")
        self.cluster_buffer_path = cluster_buffer_path or os.getenv(
            "APHA_CLUSTER_BUFFER_PATH", os.path.join("data", "apha_cluster_buffer.jsonl")
        )
        self.batch_size = max(1, min(25, int(batch_size)))
        self.min_batch_trigger = max(1, int(min_batch_trigger))
        self._http_post = http_post_fn or self._default_http_post

    @staticmethod
    def _default_http_post(url: str, payload: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _build_compact_batch(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        compact = []
        for r in rows:
            try:
                snap = json.loads(r.get("market_regime_snapshot") or "{}")
            except Exception:
                snap = {}
            compact.append({
                "trade_id": r["trade_id"],
                "bot_id": r["bot_id"],
                "mode": r["mode"],
                "strategy_tag": r["strategy_tag"],
                "symbol": r["symbol"],
                "side": r["side"],
                "net_pnl_pct": round(float(r.get("net_pnl_pct", 0.0)), 5),
                "outcome": r["outcome"],
                "reason_code": _extract_reason_code(r),
                "regime": snap.get("regime", "UNKNOWN"),
            })
        return compact

    def run_once(self, force: bool = False) -> Dict[str, Any]:
        """Process up to 25 unread trades (`apha_processed = 0 -> 1`)."""
        rows = self.ledger.fetch_by_stage(apha_processed=0, limit=self.batch_size)
        if not rows or (not force and len(rows) < self.min_batch_trigger):
            return {"status": "SKIPPED_INSUFFICIENT_ROWS", "pending": len(rows), "clustered": 0}

        compact = self._build_compact_batch(rows)
        prompt = (
            "You are APHA Tier-1 Quant Clusterer. Group these closed trades into concise recurring "
            "win/loss clusters. Return strict JSON with keys: "
            "`assignments` (map of trade_id -> cluster_id like 'CLU_FALSE_BREAKOUT_CHOP') and "
            "`clusters` (list of {cluster_id, outcome_bias, summary, count}).\n"
            f"TRADES:\n{json.dumps(compact)}"
        )
        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "options": {"num_ctx": 4096, "temperature": 0.1},
        }

        try:
            resp = self._http_post(f"{self.ollama_base_url}/api/generate", payload, 25.0)
            raw_text = resp.get("response", resp)
            parsed = json.loads(raw_text) if isinstance(raw_text, str) else dict(raw_text)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            logger.info("Ollama offline/busy (%s) — skipping Tier-1 clustering cleanly.", exc)
            return {"status": "OLLAMA_OFFLINE", "pending": len(rows), "clustered": 0}
        except Exception as exc:
            logger.warning("Ollama Tier-1 parse/call error: %s", exc)
            return {"status": "OLLAMA_ERROR", "error": str(exc), "clustered": 0}

        assignments_in = parsed.get("assignments") or {}
        trade_cluster_map: Dict[str, str] = {}
        for item in compact:
            tid = item["trade_id"]
            cid = str(assignments_in.get(tid) or f"CLU_{item['outcome']}_{item['reason_code']}")
            trade_cluster_map[tid] = cid[:64]

        updated = self.ledger.mark_clustered(trade_cluster_map)

        # Append cluster summary to apha_cluster_buffer.jsonl
        clusters = parsed.get("clusters") or []
        buf_entry = {
            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "model": self.model,
            "trades_clustered": updated,
            "clusters": clusters,
        }
        parent = os.path.dirname(os.path.abspath(self.cluster_buffer_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.cluster_buffer_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(buf_entry) + "\n")

        return {
            "status": "OK",
            "clustered": updated,
            "clusters_count": len(clusters),
            "assignments": trade_cluster_map,
        }
