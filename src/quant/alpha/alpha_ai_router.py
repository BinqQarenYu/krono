"""
src/quant/alpha/alpha_ai_router.py — ALPHA Brain B: Hybrid Gemini Free Tier + Local Ollama Coach.

Routes natural-language telemetry, episode tagging, proactive milestone messaging,
and 'Ask ALPHA' user queries across two complementary AI providers:
1. Local Ollama (qwen3:4b at OLLAMA_BASE_URL): 24/7 background telemetry tagging,
   episode summaries, and automatic offline/HTTP-429 fallback (zero API quota burn).
2. Google Gemini Free Tier (GEMINI_MODEL=gemini-3.8-flash, fallback GEMINI_FALLBACK_MODEL=gemini-3.5-flash-lite):
   high-signal milestone synthesis, ELO analysis, and proactive user recommendations,
   protected by strict RPM/RPD quota budgeting and automatic 429 failover to Ollama.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import datetime
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from src.quant.alpha.schemas import (
    AlphaGenerationManifest,
    AlphaMessage,
    MarketEpisodeCluster,
    MessageCategory,
    MessageSeverity,
    ParitySnapshot,
)


class ProviderRateLimitError(RuntimeError):
    """Raised when Gemini returns HTTP 429 / RESOURCE_EXHAUSTED."""


@dataclass(frozen=True)
class AIRouterConfig:
    """
    Environment-driven dual-provider configuration (Ollama-first, Gemini VIP-only).
    Enforces strict RPM/RPD caps, minimum call spacing, category deduplication cooldowns,
    and exponential HTTP 429 backoff. Never logs API keys.
    """
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.8-flash"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:4b"
    gemini_rpm_limit: int = 5
    gemini_rpd_limit: int = 50
    min_gemini_interval_sec: float = 15.0
    parity_alert_cooldown_sec: float = 21600.0   # Max 1 Gemini parity alert per 6 hours
    backoff_base_sec: float = 60.0               # HTTP 429 circuit-breaker base backoff
    request_timeout_sec: float = 90.0            # Allow cold mmap load for local Ollama
    ollama_keep_alive: str = "60m"
    ollama_num_ctx: int = 1024

    @classmethod
    def from_env(cls) -> "AIRouterConfig":
        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
            gemini_fallback_model=os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash",
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip().rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen3:4b").strip() or "qwen3:4b",
        )


class AlphaAIRouter:
    """
    Hybrid AI Coach & Proactive Messenger with strict RPM/RPD budgeting and
    automatic HTTP 429 failover from Gemini Free Tier -> local Ollama (qwen3:4b).
    """

    def __init__(
        self,
        config: Optional[AIRouterConfig] = None,
        gemini_caller: Optional[Callable[[str, str], str]] = None,
        ollama_caller: Optional[Callable[[str, str], str]] = None,
        messages_log_path: Optional[str] = None,
        max_messages: int = 200,
    ):
        self.cfg = config or AIRouterConfig.from_env()
        self._gemini_caller = gemini_caller
        self._ollama_caller = ollama_caller
        self.messages_log_path = messages_log_path

        self._lock = threading.Lock()
        self._ollama_lock = threading.Lock()
        self._rpm_timestamps: Deque[float] = deque()
        self._rpd_date_utc: str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        self._rpd_count: int = 0
        self._last_gemini_call_ts: float = 0.0
        self._gemini_backoff_until_ts: float = 0.0
        self._category_last_gemini_ts: Dict[str, float] = {}

        self.gemini_429_count: int = 0
        self.gemini_skipped_cooldown: int = 0
        self.failovers_to_ollama: int = 0
        self.gemini_last_status: str = "VIP_STANDBY" if self.cfg.gemini_api_key else "NO_API_KEY"
        self.ollama_last_status: str = "READY"
        self.ollama_last_latency_ms: float = 0.0
        self.messages: Deque[AlphaMessage] = deque(maxlen=max_messages)

    def warm_ollama_async(self) -> None:
        """One-time non-blocking preload of local Ollama model into RAM (keep_alive=60m)."""
        if self._ollama_caller is not None:
            return
        def _warm():
            try:
                self._call_ollama("Reply OK.", self.cfg.ollama_model, max_tokens=8)
            except Exception:
                pass
        threading.Thread(target=_warm, name="AlphaOllamaWarmup", daemon=True).start()

    def _consume_gemini_quota(
        self,
        now_sec: Optional[float] = None,
        category_key: Optional[str] = None,
        category_cooldown_sec: float = 0.0,
        enforce_spacing: bool = True,
    ) -> Tuple[bool, str]:
        now = now_sec if now_sec is not None else time.time()
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if today != self._rpd_date_utc:
                self._rpd_date_utc = today
                self._rpd_count = 0
            while self._rpm_timestamps and (now - self._rpm_timestamps[0]) >= 60.0:
                self._rpm_timestamps.popleft()

            if now < self._gemini_backoff_until_ts:
                rem = int(self._gemini_backoff_until_ts - now)
                self.gemini_skipped_cooldown += 1
                return False, f"GEMINI_429_BACKOFF({rem}s)"

            if (
                enforce_spacing
                and self._last_gemini_call_ts > 0
                and (now - self._last_gemini_call_ts) < self.cfg.min_gemini_interval_sec
            ):
                self.gemini_skipped_cooldown += 1
                return False, "GEMINI_SPACING_COOLDOWN"

            if category_key and category_cooldown_sec > 0:
                last_cat = self._category_last_gemini_ts.get(category_key, 0.0)
                if last_cat > 0 and (now - last_cat) < category_cooldown_sec:
                    self.gemini_skipped_cooldown += 1
                    return False, f"GEMINI_CATEGORY_COOLDOWN:{category_key}"

            if len(self._rpm_timestamps) >= self.cfg.gemini_rpm_limit:
                return False, "GEMINI_RPM_EXHAUSTED"
            if self._rpd_count >= self.cfg.gemini_rpd_limit:
                return False, "GEMINI_RPD_EXHAUSTED"

            self._rpm_timestamps.append(now)
            self._rpd_count += 1
            self._last_gemini_call_ts = now
            if category_key:
                self._category_last_gemini_ts[category_key] = now
            return True, "OK"

    def _call_gemini(self, prompt: str, model: str) -> str:
        if self._gemini_caller is not None:
            return self._gemini_caller(prompt, model)
        if not self.cfg.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY missing.")
        try:
            from google import genai
            client = genai.Client(api_key=self.cfg.gemini_api_key)
            resp = client.models.generate_content(model=model, contents=prompt)
            text = getattr(resp, "text", None)
            if not text:
                raise RuntimeError("Empty Gemini response.")
            return str(text).strip()
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg.upper() or "RATE" in msg.upper():
                raise ProviderRateLimitError(f"HTTP 429 from {model}: {msg}") from exc
            raise

    def _call_ollama(self, prompt: str, model: Optional[str] = None, max_tokens: int = 160) -> str:
        target_model = model or self.cfg.ollama_model
        with self._ollama_lock:
            t0 = time.perf_counter()
            try:
                if self._ollama_caller is not None:
                    out = self._ollama_caller(prompt, target_model)
                else:
                    url = f"{self.cfg.ollama_base_url}/api/generate"
                    clean_prompt = f"/no_think\n{prompt[:1500]}" if "qwen3" in target_model.lower() else prompt[:1600]
                    body = json.dumps({
                        "model": target_model,
                        "prompt": clean_prompt,
                        "stream": False,
                        "think": False,
                        "keep_alive": self.cfg.ollama_keep_alive,
                        "options": {
                            "num_gpu": 0,
                            "num_predict": max_tokens,
                            "num_ctx": self.cfg.ollama_num_ctx,
                            "temperature": 0.2,
                        },
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        url,
                        data=body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.cfg.request_timeout_sec) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        raw_resp = str(data.get("response", ""))
                        out = re.sub(r"<think>.*?</think>", "", raw_resp, flags=re.DOTALL).strip()
                self.ollama_last_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.ollama_last_status = "ONLINE"
                return out
            except Exception as exc:
                self.ollama_last_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.ollama_last_status = f"OFFLINE:{type(exc).__name__}"
                raise

    def route_prompt(
        self,
        prompt: str,
        prefer_gemini: bool,
        local_fallback_text: str,
        category_key: Optional[str] = None,
        category_cooldown_sec: float = 0.0,
    ) -> Tuple[str, str, str]:
        """
        Ollama-First Hybrid Routing with Effective Limit Management:
          - Routine / Ask ALPHA default (`prefer_gemini=False`): Local Ollama (qwen3:4b) directly
            (zero Gemini quota burn!).
          - Critical VIP milestones ONLY (`prefer_gemini=True`): Gemini primary -> fallback
            guarded by RPM/RPD caps, min spacing, category cooldown, and HTTP 429 exponential backoff,
            with automatic failover to local Ollama -> deterministic local fallback.
        Returns: (response_text, provider_used, model_used)
        """
        compact_prompt = prompt[:1600]
        if prefer_gemini and (self.cfg.gemini_api_key or self._gemini_caller is not None):
            models_to_try = [self.cfg.gemini_model]
            if self.cfg.gemini_fallback_model and self.cfg.gemini_fallback_model != self.cfg.gemini_model:
                models_to_try.append(self.cfg.gemini_fallback_model)

            hit_429_this_call = False
            for idx, m_name in enumerate(models_to_try):
                allowed, q_reason = self._consume_gemini_quota(
                    category_key=category_key if idx == 0 else None,
                    category_cooldown_sec=category_cooldown_sec if idx == 0 else 0.0,
                    enforce_spacing=(idx == 0),
                )
                if not allowed:
                    self.gemini_last_status = q_reason
                    break
                try:
                    text = self._call_gemini(compact_prompt, m_name)
                    self.gemini_last_status = f"ONLINE:{m_name}"
                    return text, "GEMINI", m_name
                except ProviderRateLimitError:
                    hit_429_this_call = True
                    self.gemini_429_count += 1
                    self.gemini_last_status = f"HTTP_429:{m_name}"
                    continue
                except Exception as exc:
                    self.gemini_last_status = f"ERROR:{type(exc).__name__}"
                    continue

            if hit_429_this_call:
                # Exponential HTTP 429 circuit-breaker backoff (60s -> 180s -> 540s max 600s)
                backoff = min(600.0, self.cfg.backoff_base_sec * (3 ** min(3, max(0, self.gemini_429_count - 1))))
                self._gemini_backoff_until_ts = time.time() + backoff

            # Fail over cleanly to local Ollama
            self.failovers_to_ollama += 1

        try:
            text = self._call_ollama(compact_prompt, self.cfg.ollama_model)
            if text:
                return text, "OLLAMA", self.cfg.ollama_model
        except Exception:
            pass

        return local_fallback_text, "LOCAL_FALLBACK", "deterministic-template"

    def tag_episode_cluster(self, cluster: MarketEpisodeCluster) -> Tuple[str, str]:
        """24/7 background telemetry tagging routed strictly to local Ollama (zero Gemini quota)."""
        prompt = (
            f"Summarize this correlated crypto market episode in <=15 words: "
            f"basket={cluster.basket}, symbols={cluster.symbols[:5]}, "
            f"count={cluster.cluster_size}, mean_ret={cluster.mean_net_return_pct}."
        )
        fallback = f"Correlated {cluster.basket} shock ({cluster.cluster_size} trades, mean {cluster.mean_net_return_pct})"
        tag, provider, _ = self.route_prompt(prompt, prefer_gemini=False, local_fallback_text=fallback)
        cluster.summary_tag = tag
        return tag, provider

    def _record_message(self, msg: AlphaMessage) -> AlphaMessage:
        with self._lock:
            self.messages.append(msg)
            if self.messages_log_path:
                parent = os.path.dirname(self.messages_log_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.messages_log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(msg.to_dict(), sort_keys=True) + "\n")
        return msg

    def emit_milestone_level_up(
        self,
        new_champ: AlphaGenerationManifest,
        prior_champ: Optional[AlphaGenerationManifest] = None,
        is_new_elo_high: bool = False,
    ) -> AlphaMessage:
        """Proactively notifies the user when ALPHA promotes a new generation or hits an ELO record."""
        category = MessageCategory.ELO_HIGH if is_new_elo_high else MessageCategory.LEVEL_UP
        prior_elo = prior_champ.elo_rating if prior_champ else new_champ.elo_rating
        prompt = (
            f"ALPHA promoted {new_champ.generation_id} (ELO {new_champ.elo_rating}, prior {prior_elo}). "
            f"OOS expectancy={new_champ.oos_expectancy_pct}, Sortino={new_champ.oos_sortino}, "
            f"MaxDD={new_champ.oos_max_drawdown}, Entropy={new_champ.policy_entropy}. "
            f"Write a concise 2-sentence institutional progress update and recommendation."
        )
        fallback = (
            f"{new_champ.generation_id} promoted with ELO {new_champ.elo_rating} "
            f"(OOS expectancy {new_champ.oos_expectancy_pct}, Sortino {new_champ.oos_sortino}, "
            f"MaxDD {new_champ.oos_max_drawdown}). All purged walk-forward & QuantFlawAuditor gates passed."
        )
        body, provider, model = self.route_prompt(
            prompt,
            prefer_gemini=True,  # Very Important: verified Champion promotion / ELO high
            local_fallback_text=fallback,
            category_key="LEVEL_UP",
            category_cooldown_sec=600.0,
        )
        title = (
            f"New All-Time ELO High ({new_champ.elo_rating}): {new_champ.generation_id}"
            if is_new_elo_high
            else f"ALPHA Leveled Up -> {new_champ.generation_id}"
        )
        msg = AlphaMessage(
            message_id=f"msg_{uuid.uuid4().hex[:10]}",
            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            severity=MessageSeverity.MILESTONE,
            category=category,
            provider_used=provider,
            model_used=model,
            title=title,
            body=body,
            metrics_snapshot={
                "generation_id": new_champ.generation_id,
                "elo_rating": str(new_champ.elo_rating),
                "oos_expectancy_pct": str(new_champ.oos_expectancy_pct),
                "oos_max_drawdown": str(new_champ.oos_max_drawdown),
                "policy_entropy": str(new_champ.policy_entropy),
            },
            recommended_action=f"Keep {new_champ.generation_id} active in shadow/paper monitoring.",
        )
        return self._record_message(msg)

    def emit_parity_drift_alert(self, parity: ParitySnapshot) -> AlphaMessage:
        """Proactively warns the user when paper execution shows optimism bias vs live fills."""
        prompt = (
            f"Paper-vs-Live Parity drifted to {parity.parity_pct}% on {parity.cohort_key} "
            f"(optimism_bias={parity.optimism_bias_pct}, slippage_gap={parity.slippage_gap_pct}). "
            f"Recommend immediate friction calibration in 2 sentences."
        )
        fallback = (
            f"Parity drift flagged on {parity.cohort_key}: parity {parity.parity_pct}% "
            f"(optimism bias {parity.optimism_bias_pct}, slippage gap {parity.slippage_gap_pct}). "
            f"Increase paper latency/stress multiplier before promoting new challengers."
        )
        body, provider, model = self.route_prompt(
            prompt,
            prefer_gemini=True,  # Very Important: severe live-vs-paper parity drift (max 1 per 6h)
            local_fallback_text=fallback,
            category_key="PARITY_DRIFT",
            category_cooldown_sec=self.cfg.parity_alert_cooldown_sec,
        )
        msg = AlphaMessage(
            message_id=f"msg_{uuid.uuid4().hex[:10]}",
            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            severity=MessageSeverity.ALERT,
            category=MessageCategory.PARITY_DRIFT,
            provider_used=provider,
            model_used=model,
            title=f"Live-vs-Paper Parity Drift ({parity.parity_pct}%)",
            body=body,
            metrics_snapshot={
                "cohort": parity.cohort_key,
                "parity_pct": str(parity.parity_pct),
                "optimism_bias_pct": str(parity.optimism_bias_pct),
                "slippage_gap_pct": str(parity.slippage_gap_pct),
            },
            recommended_action="Increase realistic_paper_broker stress_multiplier to 1.25x and re-audit.",
        )
        return self._record_message(msg)

    def ask_alpha(
        self,
        question: str,
        context_summary: Dict[str, Any],
        prefer_gemini: bool = False,  # Ollama-first by default; reserve Gemini for VIP / Critical only
    ) -> AlphaMessage:
        """Handles interactive 'Ask ALPHA' user queries from the #alpha-brain dashboard."""
        prompt = (
            f"You are ALPHA, Kronos's autonomous Policy+Value trading intelligence. "
            f"Current state: {json.dumps(context_summary, default=str)}. "
            f"User question: {question}. Answer concisely with concrete metrics."
        )
        fallback = (
            f"ALPHA status snapshot — Active Champion: {context_summary.get('active_champion', 'ALPHA_Gen_1')}, "
            f"ELO: {context_summary.get('elo_rating', '1200.00')}, "
            f"Parity: {context_summary.get('parity_pct', '100.00')}%. "
            f"Query received: '{question}'."
        )
        body, provider, model = self.route_prompt(
            prompt, prefer_gemini=prefer_gemini, local_fallback_text=fallback
        )
        msg = AlphaMessage(
            message_id=f"msg_{uuid.uuid4().hex[:10]}",
            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            severity=MessageSeverity.REPLY,
            category=MessageCategory.ASK_ALPHA,
            provider_used=provider,
            model_used=model,
            title=f"Ask ALPHA: {question[:60]}",
            body=body,
            metrics_snapshot={k: str(v) for k, v in context_summary.items() if isinstance(v, (str, int, float))},
        )
        return self._record_message(msg)

    def get_provider_health(self) -> Dict[str, Any]:
        """Quadrant-4 provider telemetry for the #alpha-brain dashboard."""
        now = time.time()
        with self._lock:
            while self._rpm_timestamps and (now - self._rpm_timestamps[0]) >= 60.0:
                self._rpm_timestamps.popleft()
            rpm_used = len(self._rpm_timestamps)
            rpd_used = self._rpd_count
        return {
            "gemini": {
                "model": self.cfg.gemini_model,
                "fallback_model": self.cfg.gemini_fallback_model,
                "status": self.gemini_last_status,
                "policy": "VIP_CRITICAL_ONLY",
                "rpm_used": rpm_used,
                "rpm_limit": self.cfg.gemini_rpm_limit,
                "rpd_used": rpd_used,
                "rpd_limit": self.cfg.gemini_rpd_limit,
                "http_429_count": self.gemini_429_count,
                "cooldown_skips": self.gemini_skipped_cooldown,
            },
            "ollama": {
                "base_url": self.cfg.ollama_base_url,
                "model": self.cfg.ollama_model,
                "status": self.ollama_last_status,
                "policy": "PRIMARY_DEFAULT",
                "last_latency_ms": self.ollama_last_latency_ms,
                "failovers_handled": self.failovers_to_ollama,
            },
        }

    def list_messages(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            return [m.to_dict() for m in list(self.messages)[-limit:]]
