"""
learning/apha_trainer.py — Orchestrator for Hybrid APHA (Ollama Tier-1 + Gemini Tier-2).

Atomically writes `apha_knowledge_state.json` (temp file + `os.replace`) and marks
synthesized rows `apha_processed = 2` so `kronos_signal_worker` and all other bots
immediately read updated weights and regime vetoes.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any, Dict, Optional

from learning.apha_gemini_synthesizer import AphaGeminiSynthesizer
from learning.apha_ollama_worker import AphaOllamaWorker
from ledger.writer import UnifiedLedgerWriter

logger = logging.getLogger("kronos.apha.trainer")

DEFAULT_KNOWLEDGE_STATE_PATH = os.getenv(
    "APHA_KNOWLEDGE_STATE_PATH", os.path.join("data", "apha_knowledge_state.json")
)


def load_apha_knowledge_state(path: Optional[str] = None) -> Dict[str, Any]:
    target = path or DEFAULT_KNOWLEDGE_STATE_PATH
    if not os.path.exists(target):
        return {
            "synthesizer_source": "DEFAULT",
            "updated_at_utc": None,
            "policies": {},
            "vetoed_regimes": {},
            "lessons": [],
        }
    try:
        with open(target, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "synthesizer_source": "ERROR_FALLBACK",
            "updated_at_utc": None,
            "policies": {},
            "vetoed_regimes": {},
            "lessons": [],
        }


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


class AphaTrainer:
    def __init__(
        self,
        ledger: UnifiedLedgerWriter,
        ollama_worker: Optional[AphaOllamaWorker] = None,
        gemini_synthesizer: Optional[AphaGeminiSynthesizer] = None,
        knowledge_state_path: Optional[str] = None,
        min_synthesis_rows: int = 50,
    ):
        self.ledger = ledger
        self.ollama_worker = ollama_worker or AphaOllamaWorker(ledger=ledger)
        self.gemini_synthesizer = gemini_synthesizer or AphaGeminiSynthesizer()
        self.knowledge_state_path = knowledge_state_path or DEFAULT_KNOWLEDGE_STATE_PATH
        self.min_synthesis_rows = max(1, int(min_synthesis_rows))

    def run_tier1_clustering(self, force: bool = False) -> Dict[str, Any]:
        return self.ollama_worker.run_once(force=force)

    def run_tier2_synthesis(self, force: bool = False, limit: int = 200) -> Dict[str, Any]:
        rows = self.ledger.fetch_by_stage(apha_processed=1, limit=limit)
        if not rows or (not force and len(rows) < self.min_synthesis_rows):
            return {"status": "SKIPPED_INSUFFICIENT_ROWS", "ready": len(rows), "synthesized": 0}

        new_state = self.gemini_synthesizer.synthesize(rows)
        prev_state = load_apha_knowledge_state(self.knowledge_state_path)

        # Merge policies & vetoes cleanly so untouched bots/strategies persist
        merged_policies = dict(prev_state.get("policies") or {})
        merged_policies.update(new_state.get("policies") or {})

        merged_vetoes = dict(prev_state.get("vetoed_regimes") or {})
        for k, v in (new_state.get("vetoed_regimes") or {}).items():
            merged_vetoes[k] = sorted(set(v))

        final_state = {
            "synthesizer_source": new_state.get("synthesizer_source", "UNKNOWN"),
            "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "synthesized_rows_last_run": len(rows),
            "policies": merged_policies,
            "vetoed_regimes": merged_vetoes,
            "lessons": new_state.get("lessons") or prev_state.get("lessons") or [],
        }

        atomic_write_json(self.knowledge_state_path, final_state)
        updated = self.ledger.mark_synthesized([r["trade_id"] for r in rows])

        return {
            "status": "OK",
            "synthesizer_source": final_state["synthesizer_source"],
            "synthesized": updated,
            "policies_count": len(merged_policies),
            "vetoed_regimes": merged_vetoes,
        }
