"""
src/quant/darwin/stream_guard.py — Binance Rate-Limit Circuit Breaker & Batched WS Controller.

Protects Binance USD-M Futures accounts from 429 / 418 bans (Lesson #27):
1. X-MBX-USED-WEIGHT-1M Header Circuit Breaker:
   - GREEN  (<50%): normal operation
   - YELLOW (>=50%): throttle non-order discovery/history REST calls
   - RED    (>=75%): freeze all non-order REST calls; orders/cancels retain priority
2. Combined WebSocket Stream Budget Guard (<= 1024 streams; Two-Tier 50->12 <= 125 streams).
3. Batched Swap Frame Dispatcher (300s timer, <= 5 swaps/batch, UNSUBSCRIBE before SUBSCRIBE).
4. WebSocket Control-Frame Rate Limiter (<= 4 frames/sec).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal
import time
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.config import StreamGuardConfig
from src.quant.darwin.models import RateLimitZone


@dataclass(frozen=True)
class WSControlFrame:
    """Serialized Binance combined-stream SUBSCRIBE / UNSUBSCRIBE control frame."""
    method: str         # "UNSUBSCRIBE" or "SUBSCRIBE"
    params: List[str]
    frame_id: int

    def to_payload(self) -> Dict[str, Any]:
        return {"method": self.method, "params": list(self.params), "id": self.frame_id}


class BinanceStreamGuard:
    """
    Sovereign Binance API rate-limit and WebSocket stream controller for all non-NEON bots.
    """

    def __init__(
        self,
        config: Optional[StreamGuardConfig] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
        initial_time_sec: Optional[float] = None,
    ):
        self.cfg = config or StreamGuardConfig()
        self.audit = audit_logger or DarwinAuditLogger()
        self.used_weight_1m: int = 0
        self.zone: RateLimitZone = RateLimitZone.GREEN

        # Active WebSocket stream registry (always includes zero-weight !ticker@arr)
        self.active_streams: Set[str] = {"!ticker@arr"}
        self._pending_evicts: Deque[str] = deque()
        self._pending_demotes: Deque[str] = deque()
        self._pending_admits: Deque[Tuple[str, bool]] = deque()  # (symbol, deep_ring)
        self._last_batch_flush_ts: float = (
            initial_time_sec if initial_time_sec is not None else time.time()
        )
        self._control_frame_timestamps: Deque[float] = deque()
        self._next_frame_id: int = 1
        self._non_order_call_counter: int = 0

    @staticmethod
    def streams_for_symbol(symbol: str, deep_execution_ring: bool = False) -> List[str]:
        """
        Two-Tier stream allocation:
          - Observation Pool (50 slots): @bookTicker + @kline_15m (2 streams/symbol)
          - Execution Ring (Top 12): adds @depth5@100ms + @aggTrade (4 streams/symbol total)
        """
        sym = symbol.lower()
        base = [f"{sym}@bookTicker", f"{sym}@kline_15m"]
        if deep_execution_ring:
            base.extend([f"{sym}@depth5@100ms", f"{sym}@aggTrade"])
        return base

    def update_weight_from_headers(self, headers: Dict[str, str]) -> RateLimitZone:
        """Parse X-MBX-USED-WEIGHT-1M header and update circuit breaker zone."""
        for k, v in headers.items():
            if k.lower() == "x-mbx-used-weight-1m":
                try:
                    self.used_weight_1m = max(0, int(v))
                except (TypeError, ValueError):
                    pass
                break

        ratio = Decimal(self.used_weight_1m) / Decimal(self.cfg.weight_cap_1m)
        prev_zone = self.zone
        if ratio >= self.cfg.red_ratio:
            self.zone = RateLimitZone.RED
        elif ratio >= self.cfg.yellow_ratio:
            self.zone = RateLimitZone.YELLOW
        else:
            self.zone = RateLimitZone.GREEN

        if self.zone != prev_zone:
            self.audit.emit(
                "RATE_LIMIT_ZONE_CHANGE",
                {
                    "prev_zone": prev_zone.value,
                    "curr_zone": self.zone.value,
                    "used_weight_1m": self.used_weight_1m,
                    "weight_cap_1m": self.cfg.weight_cap_1m,
                },
            )
        return self.zone

    def allow_rest_request(
        self,
        weight_cost: int,
        is_order_critical: bool = False,
    ) -> Tuple[bool, str]:
        """
        Gate REST calls against the 1-minute weight circuit breaker.
        - Order-critical calls (place/cancel/stop) remain allowed unless >= 95% hard cap.
        - Non-order discovery/history calls are throttled 1-in-2 in YELLOW and frozen in RED.
        """
        projected = self.used_weight_1m + max(0, weight_cost)
        hard_ceiling = int(Decimal(self.cfg.weight_cap_1m) * Decimal("0.95"))
        if projected >= hard_ceiling:
            return False, f"HARD_WEIGHT_CEILING:{projected}/{self.cfg.weight_cap_1m}"

        if is_order_critical:
            return True, "ORDER_CRITICAL_ALLOWED"

        if self.zone == RateLimitZone.RED:
            return False, f"RED_ZONE_FREEZE:{self.used_weight_1m}/{self.cfg.weight_cap_1m}"

        if self.zone == RateLimitZone.YELLOW:
            self._non_order_call_counter += 1
            if self._non_order_call_counter % 2 == 1:
                return False, f"YELLOW_ZONE_THROTTLE:{self.used_weight_1m}/{self.cfg.weight_cap_1m}"
            return True, "YELLOW_ZONE_ADMITTED"

        return True, "GREEN_ZONE_ALLOWED"

    def queue_evict(self, symbol: str) -> None:
        sym = symbol.upper()
        self._pending_admits = deque(
            (s, d) for (s, d) in self._pending_admits if s != sym
        )
        self._pending_demotes = deque(s for s in self._pending_demotes if s != sym)
        if sym not in self._pending_evicts:
            self._pending_evicts.append(sym)

    def queue_demote_ring(self, symbol: str) -> None:
        """Unsubscribe only deep Execution Ring streams (@depth5@100ms, @aggTrade), keeping Arena base streams."""
        sym = symbol.upper()
        self._pending_admits = deque(
            (s, d) for (s, d) in self._pending_admits if s != sym
        )
        if sym not in self._pending_evicts and sym not in self._pending_demotes:
            self._pending_demotes.append(sym)

    def queue_admit(self, symbol: str, deep_execution_ring: bool = False) -> None:
        sym = symbol.upper()
        self._pending_evicts = deque(s for s in self._pending_evicts if s != sym)
        self._pending_demotes = deque(s for s in self._pending_demotes if s != sym)
        # Replace existing queued admission for the same symbol so latest tier wins
        self._pending_admits = deque(
            (s, d) for (s, d) in self._pending_admits if s != sym
        )
        self._pending_admits.append((sym, deep_execution_ring))

    def _can_send_control_frame(self, now_sec: float) -> bool:
        while self._control_frame_timestamps and (now_sec - self._control_frame_timestamps[0]) >= 1.0:
            self._control_frame_timestamps.popleft()
        return len(self._control_frame_timestamps) < self.cfg.max_ws_control_frames_per_sec

    def flush_swap_batch(
        self,
        now_sec: Optional[float] = None,
        force: bool = False,
    ) -> List[WSControlFrame]:
        """
        Dispatches queued UNSUBSCRIBE and SUBSCRIBE frames respecting:
          - 300-second batch cadence (unless force=True)
          - max_swaps_per_batch (default 5 swaps)
          - UNSUBSCRIBE strictly ordered BEFORE SUBSCRIBE
          - Total active streams strictly <= max_ws_streams (1024)
          - Control frames/sec <= max_ws_control_frames_per_sec (4)
        """
        now = now_sec if now_sec is not None else time.time()
        if not force and (now - self._last_batch_flush_ts) < self.cfg.swap_batch_interval_seconds:
            return []

        if not self._pending_evicts and not self._pending_demotes and not self._pending_admits:
            return []

        frames: List[WSControlFrame] = []
        swaps_processed = 0

        # 1. Process UNSUBSCRIBE first (full evictions + deep-ring demotions) to free stream budget
        unsub_params: List[str] = []
        popped_evicts: List[str] = []
        popped_demotes: List[str] = []
        while self._pending_evicts and swaps_processed < self.cfg.max_swaps_per_batch:
            sym = self._pending_evicts.popleft()
            popped_evicts.append(sym)
            sym_streams = self.streams_for_symbol(sym, deep_execution_ring=True)
            present = [st for st in sym_streams if st in self.active_streams]
            for st in present:
                self.active_streams.discard(st)
                unsub_params.append(st)
            swaps_processed += 1

        while self._pending_demotes and swaps_processed < self.cfg.max_swaps_per_batch:
            sym = self._pending_demotes.popleft()
            popped_demotes.append(sym)
            deep_only = [f"{sym.lower()}@depth5@100ms", f"{sym.lower()}@aggTrade"]
            present = [st for st in deep_only if st in self.active_streams]
            for st in present:
                self.active_streams.discard(st)
                unsub_params.append(st)
            swaps_processed += 1

        if unsub_params:
            if not self._can_send_control_frame(now):
                # Atomic rollback: restore active_streams and pending queues
                for st in unsub_params:
                    self.active_streams.add(st)
                for sym in reversed(popped_evicts):
                    self._pending_evicts.appendleft(sym)
                for sym in reversed(popped_demotes):
                    self._pending_demotes.appendleft(sym)
                return []
            self._control_frame_timestamps.append(now)
            frames.append(WSControlFrame("UNSUBSCRIBE", unsub_params, self._next_frame_id))
            self._next_frame_id += 1

        # 2. Process SUBSCRIBE up to swap budget and stream ceiling
        sub_params: List[str] = []
        popped_admits: List[Tuple[str, bool]] = []
        admit_budget = self.cfg.max_swaps_per_batch
        admits_processed = 0
        while self._pending_admits and admits_processed < admit_budget:
            sym, deep = self._pending_admits[0]
            needed = [
                st
                for st in self.streams_for_symbol(sym, deep_execution_ring=deep)
                if st not in self.active_streams
            ]
            if len(self.active_streams) + len(sub_params) + len(needed) > self.cfg.max_ws_streams:
                self.audit.emit(
                    "WS_STREAM_CAP_BLOCK",
                    {
                        "active": len(self.active_streams),
                        "pending_sub": len(sub_params),
                        "needed": len(needed),
                        "cap": self.cfg.max_ws_streams,
                    },
                    symbol=sym,
                )
                break
            popped_admits.append(self._pending_admits.popleft())
            sub_params.extend(needed)
            admits_processed += 1

        if sub_params:
            if self._can_send_control_frame(now):
                self._control_frame_timestamps.append(now)
                for st in sub_params:
                    self.active_streams.add(st)
                frames.append(WSControlFrame("SUBSCRIBE", sub_params, self._next_frame_id))
                self._next_frame_id += 1
            else:
                # Atomic rollback: restore pending admissions if control frame rate cap hit
                for item in reversed(popped_admits):
                    self._pending_admits.appendleft(item)

        if frames:
            self._last_batch_flush_ts = now
            self.audit.emit(
                "WS_SWAP_BATCH_FLUSHED",
                {
                    "frame_count": len(frames),
                    "unsub_count": len(unsub_params),
                    "sub_count": len(sub_params),
                    "total_active_streams": len(self.active_streams),
                },
            )

        return frames
