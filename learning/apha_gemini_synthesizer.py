"""
learning/apha_gemini_synthesizer.py — Tier 2 Gemini Free-Tier Rule Synthesizer.

Aggregates `apha_processed = 1` rows (LIVE weighted 1.0, PAPER weighted 0.7) plus top
Ollama Qwen clusters, synthesizes per-(bot_id, strategy_tag, regime) `weight_multiplier`
[0.0, 1.5], `vetoed_regimes`, `min_expected_return_bps` overrides, and human-readable
lessons. Automatically falls back to Ollama Qwen (or deterministic rollup) on HTTP 429
or missing API key.
"""

from __future__ import annotations

from collections import defaultdict
import datetime
import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.request

logger = logging.getLogger("kronos.apha.gemini")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


class AphaGeminiSynthesizer:
    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        ollama_base_url: Optional[str] = None,
        ollama_model: Optional[str] = None,
        cluster_buffer_path: Optional[str] = None,
        gemini_post_fn: Optional[Callable[[str, Dict[str, Any], float], Dict[str, Any]]] = None,
        ollama_post_fn: Optional[Callable[[str, Dict[str, Any], float], Dict[str, Any]]] = None,
    ):
        self.api_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "").strip()
        self.model = model or os.getenv("GEMINI_FREE_MODEL", "gemini-2.0-flash")
        self.ollama_base_url = (ollama_base_url or os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")).rstrip("/")
        self.ollama_model = ollama_model or os.getenv("OLLAMA_QWEN_MODEL", "qwen2.5:7b")
        self.cluster_buffer_path = cluster_buffer_path or os.getenv(
            "APHA_CLUSTER_BUFFER_PATH", os.path.join("data", "apha_cluster_buffer.jsonl")
        )
        self._gemini_post = gemini_post_fn or self._default_http_post
        self._ollama_post = ollama_post_fn or self._default_http_post

    @staticmethod
    def _default_http_post(url: str, payload: Dict[str, Any], timeout: float = 25.0) -> Dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def aggregate_rollups(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Weight LIVE=1.0, PAPER=0.7 and aggregate per-(bot_id, strategy_tag, regime)."""
        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"count": 0, "weighted_n": 0.0, "weighted_wins": 0.0, "weighted_pnl_pct": 0.0, "clusters": defaultdict(int)}
        )
        for r in rows:
            w = 1.0 if str(r.get("mode", "PAPER")).upper() == "LIVE" else 0.7
            try:
                snap = json.loads(r.get("market_regime_snapshot") or "{}")
            except Exception:
                snap = {}
            regime = str(snap.get("regime", "UNKNOWN")).upper()
            key = f"{r['bot_id']}|{r['strategy_tag']}|{regime}"
            b = buckets[key]
            b["count"] += 1
            b["weighted_n"] += w
            if str(r.get("outcome", "")).upper() == "WIN":
                b["weighted_wins"] += w
            b["weighted_pnl_pct"] += w * float(r.get("net_pnl_pct", 0.0))
            cid = str(r.get("ollama_cluster_id") or "UNCLUSTERED")
            b["clusters"][cid] += 1

        summary = {}
        for key, b in buckets.items():
            wn = max(1e-9, b["weighted_n"])
            summary[key] = {
                "count": b["count"],
                "weighted_win_rate": round(b["weighted_wins"] / wn, 4),
                "weighted_avg_pnl_pct": round(b["weighted_pnl_pct"] / wn, 6),
                "top_clusters": dict(sorted(b["clusters"].items(), key=lambda x: x[1], reverse=True)[:5]),
            }
        return summary

    def _deterministic_fallback(self, rollups: Dict[str, Any], source: str) -> Dict[str, Any]:
        policies: Dict[str, Dict[str, Any]] = {}
        vetoed_regimes: Dict[str, List[str]] = defaultdict(list)
        lessons: List[str] = []

        for key, stats in rollups.items():
            bot_id, strat, regime = key.split("|", 2)
            wr = float(stats["weighted_win_rate"])
            avg_pnl = float(stats["weighted_avg_pnl_pct"])
            cnt = int(stats["count"])

            if cnt >= 3 and wr < 0.30 and avg_pnl < 0.0:
                mult = 0.0
                min_bps = 35.0
                vetoed_regimes[f"{bot_id}|{strat}"].append(regime)
                lessons.append(f"VETO {bot_id}/{strat} in {regime}: WR={wr:.0%}, avg={avg_pnl*100:+.2f}% (n={cnt}).")
            elif avg_pnl > 0.002 and wr >= 0.55:
                mult = _clamp(1.0 + (wr - 0.50), 1.0, 1.5)
                min_bps = 12.0
                lessons.append(f"BOOST {bot_id}/{strat} in {regime}: mult={mult:.2f} (WR={wr:.0%}, n={cnt}).")
            elif avg_pnl < 0.0:
                mult = 0.5
                min_bps = 25.0
                lessons.append(f"REDUCE {bot_id}/{strat} in {regime}: mult=0.50 (avg={avg_pnl*100:+.2f}%).")
            else:
                mult = 1.0
                min_bps = 18.0

            policies[key] = {
                "bot_id": bot_id,
                "strategy_tag": strat,
                "regime": regime,
                "weight_multiplier": round(_clamp(mult, 0.0, 1.5), 3),
                "min_expected_return_bps": round(min_bps, 2),
                "sample_count": cnt,
            }

        return {
            "synthesizer_source": source,
            "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "policies": policies,
            "vetoed_regimes": dict(vetoed_regimes),
            "lessons": lessons[:20],
        }

    def synthesize(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        rollups = self.aggregate_rollups(rows)
        if not rollups:
            return self._deterministic_fallback({}, source="EMPTY")

        prompt = (
            "You are APHA Tier-2 Quant Policy Synthesizer. Given aggregated trade rollups "
            "(key='bot_id|strategy_tag|regime', LIVE=1.0, PAPER=0.7), return strict JSON with: "
            "`policies` (map of key -> {weight_multiplier (0.0..1.5), min_expected_return_bps}), "
            "`vetoed_regimes` (map of 'bot_id|strategy_tag' -> [regime]), and `lessons` (list of strings).\n"
            f"ROLLUPS:\n{json.dumps(rollups)}"
        )

        # Try Tier 2 Gemini first if API key is present
        if self.api_key:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={self.api_key}"
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
            }
            try:
                resp = self._gemini_post(url, payload, 25.0)
                text = resp["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text) if isinstance(text, str) else dict(text)
                return self._normalize_output(parsed, rollups, source=f"GEMINI:{self.model}")
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    logger.warning("Gemini HTTP 429 quota hit — falling back to Ollama Qwen.")
                else:
                    logger.warning("Gemini HTTP %s — falling back to Ollama Qwen.", exc.code)
            except Exception as exc:
                logger.warning("Gemini synthesis error (%s) — falling back to Ollama Qwen.", exc)

        # Fallback 1: Local Ollama Qwen
        try:
            o_payload = {
                "model": self.ollama_model,
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "options": {"num_ctx": 4096, "temperature": 0.1},
            }
            o_resp = self._ollama_post(f"{self.ollama_base_url}/api/generate", o_payload, 25.0)
            raw_text = o_resp.get("response", o_resp)
            parsed = json.loads(raw_text) if isinstance(raw_text, str) else dict(raw_text)
            return self._normalize_output(parsed, rollups, source=f"OLLAMA_FALLBACK:{self.ollama_model}")
        except Exception as exc:
            logger.info("Ollama fallback unavailable (%s) — using deterministic statistical rollup.", exc)

        # Fallback 2: Deterministic statistical synthesis
        return self._deterministic_fallback(rollups, source="DETERMINISTIC_FALLBACK")

    def _normalize_output(
        self, parsed: Dict[str, Any], rollups: Dict[str, Any], source: str
    ) -> Dict[str, Any]:
        policies_in = parsed.get("policies") or {}
        policies: Dict[str, Dict[str, Any]] = {}
        for key, stats in rollups.items():
            bot_id, strat, regime = key.split("|", 2)
            p = policies_in.get(key) or {}
            mult = _clamp(float(p.get("weight_multiplier", 1.0)), 0.0, 1.5)
            min_bps = max(0.0, float(p.get("min_expected_return_bps", 15.0)))
            policies[key] = {
                "bot_id": bot_id,
                "strategy_tag": strat,
                "regime": regime,
                "weight_multiplier": round(mult, 3),
                "min_expected_return_bps": round(min_bps, 2),
                "sample_count": int(stats["count"]),
            }
        vetoed = parsed.get("vetoed_regimes") or {}
        lessons = [str(x) for x in (parsed.get("lessons") or [])][:20]
        return {
            "synthesizer_source": source,
            "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "policies": policies,
            "vetoed_regimes": {str(k): [str(r).upper() for r in v] for k, v in vetoed.items() if isinstance(v, list)},
            "lessons": lessons,
        }
