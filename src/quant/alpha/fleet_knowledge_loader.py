"""
src/quant/alpha/fleet_knowledge_loader.py — Read-Only Unified Fleet & NEON Knowledge Loader for ALPHA Brain.

Consolidates institutional learnings across ALL Kronos bots (including read-only NEON telemetry):
  1. `data/lessons.db` -> `lessons` (verified institutional lessons) & `scalper_distillation_audits`
  2. `data/neon_ai_assessments.json` (NEON forensic AI assessments — strictly read-only)
  3. `data/tiger_distilled_rules.json` & `data/tiger_counterfactuals.jsonl` (Stalking Tiger)
  4. `data/scalper_distilled_rules.json` (Apex Scalper)
  5. `data/trade_autopsies.db` -> `sentinel_autopsies` (Capital Recycler MFE/MAE autopsies)
  6. `data/live_audit_summary.json` (exchange-settled live macro/scalp summary metrics)

Strict Invariants:
- 100% READ-ONLY (`?mode=ro` SQLite, read-only JSON/JSONL). NEVER writes or modifies NEON or bot configs.
- Strict Anti-GIGO: ignores corrupt/empty records and summarizes strictly verified empirical facts.
"""

from __future__ import annotations

from collections import Counter
import json
import os
import sqlite3
from typing import Any, Dict, List


def load_fleet_knowledge_digest(data_dir: str = "data") -> Dict[str, Any]:
    """
    Loads a compact, empirically grounded read-only digest of learnings across all Kronos bots
    (including NEON, Macro Storm, Apex Scalper, Stalking Tiger, HVN-DOM, and Capital Recycler).
    """
    digest: Dict[str, Any] = {
        "sources_loaded": [],
        "institutional_lessons": {"total": 0, "critical_top": []},
        "neon_learnings": {"available": False},
        "tiger_learnings": {"available": False},
        "scalper_learnings": {"available": False},
        "autopsy_learnings": {"available": False},
        "live_audit_summary": {"available": False},
    }

    # 1. Verified Institutional Lessons DB (data/lessons.db -> lessons)
    lessons_db = os.path.join(data_dir, "lessons.db")
    if os.path.exists(lessons_db):
        try:
            conn = sqlite3.connect(f"file:{lessons_db}?mode=ro", uri=True)
            total_l = conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
            crit_rows = conn.execute(
                "SELECT id, category, trigger_keyword, mandatory_fix, severity "
                "FROM lessons ORDER BY id DESC LIMIT 12"
            ).fetchall()
            conn.close()
            digest["institutional_lessons"] = {
                "total": int(total_l or 0),
                "critical_top": [
                    {
                        "id": r[0],
                        "category": r[1],
                        "keyword": str(r[2] or "")[:40],
                        "fix": str(r[3] or "")[:140],
                        "severity": r[4],
                    }
                    for r in crit_rows
                ],
            }
            digest["sources_loaded"].append("lessons.db")
        except Exception:
            pass

    # 2. NEON AI Assessments & Forensic Learnings (STRICTLY READ-ONLY)
    neon_ai_path = os.path.join(data_dir, "neon_ai_assessments.json")
    if os.path.exists(neon_ai_path):
        try:
            with open(neon_ai_path, "r", encoding="utf-8") as f:
                arr = json.load(f)
            if isinstance(arr, list) and arr:
                latest = arr[-1]
                root_causes = [
                    {
                        "category": str(rc.get("category", "")),
                        "evidence": str(rc.get("evidence", ""))[:120],
                        "impact": str(rc.get("impact", ""))[:120],
                    }
                    for rc in (latest.get("root_causes") or [])[:4]
                    if isinstance(rc, dict)
                ]
                digest["neon_learnings"] = {
                    "available": True,
                    "read_only_airgapped": True,
                    "assessments_count": len(arr),
                    "latest_timestamp_utc": latest.get("timestamp_utc"),
                    "headline": str(latest.get("diagnosis_headline", ""))[:140],
                    "bleed_severity": latest.get("bleed_severity"),
                    "confidence_pct": latest.get("confidence_pct"),
                    "root_causes": root_causes,
                    "quarantined_symbols": list(latest.get("symbols_to_quarantine") or [])[:10],
                }
                digest["sources_loaded"].append("neon_ai_assessments.json")
        except Exception:
            pass

    # 3. Stalking Tiger Distilled Rules & Counterfactual Block Reasons
    tiger_rules_path = os.path.join(data_dir, "tiger_distilled_rules.json")
    tiger_cf_path = os.path.join(data_dir, "tiger_counterfactuals.jsonl")
    tiger_info: Dict[str, Any] = {"available": False}
    if os.path.exists(tiger_rules_path):
        try:
            with open(tiger_rules_path, "r", encoding="utf-8") as f:
                tr = json.load(f)
            tiger_info.update({
                "available": True,
                "sample_size": tr.get("sample_size"),
                "win_rate_pct": tr.get("win_rate_pct"),
                "profit_factor": tr.get("profit_factor"),
                "avg_mfe_pct": tr.get("avg_mfe_pct"),
                "avg_mae_pct": tr.get("avg_mae_pct"),
                "calibrated_min_cvd_zscore": tr.get("calibrated_min_cvd_zscore"),
                "calibrated_min_wick_ratio": tr.get("calibrated_min_wick_ratio"),
            })
            digest["sources_loaded"].append("tiger_distilled_rules.json")
        except Exception:
            pass
    if os.path.exists(tiger_cf_path):
        try:
            reasons: Counter[str] = Counter()
            cf_total = 0
            with open(tiger_cf_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    cf_total += 1
                    for rc in (row.get("reason_codes") or []):
                        reasons[str(rc)] += 1
            tiger_info["available"] = True
            tiger_info["counterfactual_blocks"] = cf_total
            tiger_info["top_veto_reasons"] = reasons.most_common(5)
            digest["sources_loaded"].append("tiger_counterfactuals.jsonl")
        except Exception:
            pass
    digest["tiger_learnings"] = tiger_info

    # 4. Apex Scalper Distilled Rules
    scalper_rules_path = os.path.join(data_dir, "scalper_distilled_rules.json")
    if os.path.exists(scalper_rules_path):
        try:
            with open(scalper_rules_path, "r", encoding="utf-8") as f:
                sr = json.load(f)
            digest["scalper_learnings"] = {
                "available": True,
                "sample_size": sr.get("sample_size"),
                "win_rate_pct": sr.get("win_rate_pct"),
                "profit_factor": sr.get("profit_factor"),
                "realization_tax_drag_bps": sr.get("realization_tax_drag_bps"),
                "dominant_root_cause": str(sr.get("dominant_root_cause", ""))[:120],
                "quarantined_symbols": list(sr.get("quarantined_symbols") or [])[:10],
            }
            digest["sources_loaded"].append("scalper_distilled_rules.json")
        except Exception:
            pass

    # 5. Capital Recycler Trade Autopsies (data/trade_autopsies.db)
    autopsy_db = os.path.join(data_dir, "trade_autopsies.db")
    if os.path.exists(autopsy_db):
        try:
            conn = sqlite3.connect(f"file:{autopsy_db}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT decision, COUNT(*), AVG(pnl_pct), AVG(mfe_pct), AVG(mae_pct), AVG(health_score) "
                "FROM sentinel_autopsies GROUP BY decision"
            ).fetchall()
            conn.close()
            if rows:
                digest["autopsy_learnings"] = {
                    "available": True,
                    "total_autopsies": sum(int(r[1]) for r in rows),
                    "by_decision": {
                        str(r[0]): {
                            "count": int(r[1]),
                            "avg_pnl_pct": round(float(r[2] or 0.0) * 100.0, 3),
                            "avg_mfe_pct": round(float(r[3] or 0.0) * 100.0, 3),
                            "avg_mae_pct": round(float(r[4] or 0.0) * 100.0, 3),
                            "avg_health": round(float(r[5] or 0.0), 1),
                        }
                        for r in rows
                    },
                }
                digest["sources_loaded"].append("trade_autopsies.db")
        except Exception:
            pass

    # 6. Live Exchange-Settled Audit Summary (Macro + Scalp + NEON baseline)
    live_audit_path = os.path.join(data_dir, "live_audit_summary.json")
    if os.path.exists(live_audit_path):
        try:
            with open(live_audit_path, "r", encoding="utf-8") as f:
                la = json.load(f)
            digest["live_audit_summary"] = {
                "available": True,
                "macro_trades_count": len(la.get("macro_trades") or []),
                "scalp_trades_count": len(la.get("scalp_trades") or []),
                "macro_summary": la.get("macro_summary") or {},
                "scalp_summary": la.get("scalp_summary") or {},
            }
            digest["sources_loaded"].append("live_audit_summary.json")
        except Exception:
            pass

    return digest


def compact_knowledge_for_prompt(digest: Dict[str, Any]) -> Dict[str, Any]:
    """Token-lean summary of fleet + NEON learnings for Ollama/Gemini Ask ALPHA prompts."""
    out: Dict[str, Any] = {
        "sources": digest.get("sources_loaded", []),
        "institutional_lessons_count": digest.get("institutional_lessons", {}).get("total", 0),
    }
    neon = digest.get("neon_learnings") or {}
    if neon.get("available"):
        out["neon_readonly"] = {
            "headline": neon.get("headline"),
            "root_causes": [rc.get("evidence") for rc in (neon.get("root_causes") or [])[:2]],
        }
    tiger = digest.get("tiger_learnings") or {}
    if tiger.get("available"):
        out["tiger_distilled"] = {
            "wr_pct": tiger.get("win_rate_pct"),
            "pf": tiger.get("profit_factor"),
            "top_vetoes": tiger.get("top_veto_reasons", [])[:3],
        }
    scalp = digest.get("scalper_learnings") or {}
    if scalp.get("available"):
        out["scalper_distilled"] = {
            "wr_pct": scalp.get("win_rate_pct"),
            "pf": scalp.get("profit_factor"),
            "tax_drag_bps": scalp.get("realization_tax_drag_bps"),
            "root_cause": scalp.get("dominant_root_cause"),
        }
    la = digest.get("live_audit_summary") or {}
    if la.get("available"):
        out["exchange_live_audit"] = {
            "macro_trades": la.get("macro_trades_count"),
            "scalp_trades": la.get("scalp_trades_count"),
        }
    return out
