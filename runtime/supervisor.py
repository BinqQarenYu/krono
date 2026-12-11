"""
runtime/supervisor.py — 24/7 Non-Stop Self-Healing Async Runtime Supervisor.

Features:
- Heartbeat Watchdog: workers emit heartbeats every 5s; stalled workers (>15s default,
  configurable for fast tests) are cancelled and restarted cleanly without killing supervisor.
- Exponential Backoff + Jitter: 1s -> 2s -> 4s -> max 60s + jitter on errors / HTTP 429/418.
- State Reconciliation: calls worker `on_reconcile()` on startup and every restart.
- Graceful Shutdown: flushes queued ledger records and persists worker state on SIGINT/SIGTERM.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import random
import signal
import time
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger("kronos.runtime.supervisor")


@dataclass
class ManagedWorker:
    name: str
    coro_factory: Callable[[Callable[[], None]], Awaitable[None]]
    on_reconcile: Optional[Callable[[], Any]] = None
    on_shutdown: Optional[Callable[[], Any]] = None
    heartbeat_interval_sec: float = 5.0
    stall_timeout_sec: float = 15.0
    last_heartbeat: float = field(default_factory=time.monotonic)
    restart_count: int = 0
    reconcile_count: int = 0
    backoff_sec: float = 1.0
    task: Optional[asyncio.Task] = None


class AsyncRuntimeSupervisor:
    def __init__(
        self,
        watchdog_poll_sec: float = 1.0,
        max_backoff_sec: float = 60.0,
        ledger_flush_fn: Optional[Callable[[], Any]] = None,
    ):
        self.watchdog_poll_sec = max(0.05, float(watchdog_poll_sec))
        self.max_backoff_sec = float(max_backoff_sec)
        self.ledger_flush_fn = ledger_flush_fn
        self.workers: Dict[str, ManagedWorker] = {}
        self._stop_event = asyncio.Event()

    def register_worker(
        self,
        name: str,
        coro_factory: Callable[[Callable[[], None]], Awaitable[None]],
        on_reconcile: Optional[Callable[[], Any]] = None,
        on_shutdown: Optional[Callable[[], Any]] = None,
        heartbeat_interval_sec: float = 5.0,
        stall_timeout_sec: float = 15.0,
    ) -> ManagedWorker:
        w = ManagedWorker(
            name=name,
            coro_factory=coro_factory,
            on_reconcile=on_reconcile,
            on_shutdown=on_shutdown,
            heartbeat_interval_sec=heartbeat_interval_sec,
            stall_timeout_sec=stall_timeout_sec,
        )
        self.workers[name] = w
        return w

    def _spawn_worker(self, w: ManagedWorker) -> None:
        if w.on_reconcile is not None:
            try:
                w.on_reconcile()
                w.reconcile_count += 1
            except Exception as exc:
                logger.warning("[%s] reconcile error: %s", w.name, exc)

        w.last_heartbeat = time.monotonic()

        def _beat() -> None:
            w.last_heartbeat = time.monotonic()

        async def _runner() -> None:
            while not self._stop_event.is_set():
                try:
                    w.last_heartbeat = time.monotonic()
                    await w.coro_factory(_beat)
                    w.backoff_sec = 1.0
                    if self._stop_event.is_set():
                        break
                    await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = min(self.max_backoff_sec, w.backoff_sec) + random.uniform(0.0, 0.5)
                    logger.warning("[%s] worker error (%s) — backing off %.2fs", w.name, exc, delay)
                    w.backoff_sec = min(self.max_backoff_sec, w.backoff_sec * 2.0)
                    w.restart_count += 1
                    await asyncio.sleep(delay)
                    if w.on_reconcile is not None:
                        w.on_reconcile()
                        w.reconcile_count += 1

        w.task = asyncio.create_task(_runner(), name=f"worker:{w.name}")

    async def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            for w in self.workers.values():
                if w.task is None or w.task.done():
                    if not self._stop_event.is_set():
                        w.restart_count += 1
                        self._spawn_worker(w)
                    continue
                if (now - w.last_heartbeat) > w.stall_timeout_sec:
                    logger.warning(
                        "[%s] stalled for %.2fs (>%.2fs) — cancelling & restarting cleanly",
                        w.name, now - w.last_heartbeat, w.stall_timeout_sec,
                    )
                    w.task.cancel()
                    try:
                        await w.task
                    except asyncio.CancelledError:
                        pass
                    w.restart_count += 1
                    self._spawn_worker(w)
            await asyncio.sleep(self.watchdog_poll_sec)

    async def run(self, install_signals: bool = False) -> None:
        self._stop_event.clear()
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, self.request_shutdown)
                except NotImplementedError:
                    pass

        for w in self.workers.values():
            self._spawn_worker(w)

        watchdog_task = asyncio.create_task(self._watchdog_loop(), name="supervisor:watchdog")
        try:
            await self._stop_event.wait()
        finally:
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass
            await self.shutdown()

    def request_shutdown(self) -> None:
        self._stop_event.set()

    async def shutdown(self) -> None:
        self._stop_event.set()
        for w in self.workers.values():
            if w.task and not w.task.done():
                w.task.cancel()
                try:
                    await w.task
                except asyncio.CancelledError:
                    pass
            if w.on_shutdown is not None:
                try:
                    w.on_shutdown()
                except Exception as exc:
                    logger.warning("[%s] shutdown hook error: %s", w.name, exc)
        if self.ledger_flush_fn is not None:
            try:
                self.ledger_flush_fn()
            except Exception as exc:
                logger.warning("Supervisor ledger flush error: %s", exc)
