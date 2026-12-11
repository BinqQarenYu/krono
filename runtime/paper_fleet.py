"""
24/7 Always-On Paper Trading Fleet Manager.

Embedded directly inside Kronos (`webui/app.py`) so every registered paper bot
runs 24/7 automatically, self-heals on crash, and ONLY stops when manually paused.
Adding a new bot to `DEFAULT_PAPER_FLEET` (or via `register_bot`) automatically
brings it into the 24/7 paper-trading fleet.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("kronos.paper_fleet")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = REPO_ROOT / "data" / "paper_fleet_state.json"
DEFAULT_LOG_DIR = REPO_ROOT / "logs"


@dataclass
class PaperBotSpec:
    bot_id: str
    display_name: str
    command: List[str]
    cwd: Path = field(default_factory=lambda: REPO_ROOT)
    env_overrides: Dict[str, str] = field(default_factory=dict)
    auto_restart: bool = True


@dataclass
class _BotRuntime:
    spec: PaperBotSpec
    proc: Optional[subprocess.Popen] = None
    log_handle: Optional[Any] = None
    started_at: float = 0.0
    restarts: int = 0
    last_exit_code: Optional[int] = None
    next_restart_at: float = 0.0
    backoff_sec: float = 2.0


def build_default_paper_fleet() -> List[PaperBotSpec]:
    """Declarative registry of all 24/7 paper-trading bots managed by the app."""
    py = sys.executable
    return [
        PaperBotSpec(
            bot_id="bot_tiger_paper",
            display_name="BOT-02 TIGER (24/7 Paper Scalper)",
            command=[py, str(REPO_ROOT / "scripts" / "tiger_worker.py"), "--paper"],
        ),
        PaperBotSpec(
            bot_id="bot_kronos_challengers",
            display_name="BOT-09 (15m) & BOT-10 (5m) Pure Kronos-AI Challengers",
            command=[py, str(REPO_ROOT / "scripts" / "run_kronos_ai_challengers.py")],
        ),
    ]


class PaperFleetManager:
    """Supervises all registered paper-trading bots 24/7 with persistent manual pause."""

    def __init__(
        self,
        specs: Optional[List[PaperBotSpec]] = None,
        state_path: Path = DEFAULT_STATE_PATH,
        log_dir: Path = DEFAULT_LOG_DIR,
        watchdog_interval_sec: float = 5.0,
    ) -> None:
        self.state_path = Path(state_path)
        self.log_dir = Path(log_dir)
        self.watchdog_interval_sec = watchdog_interval_sec
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._bots: Dict[str, _BotRuntime] = {}
        self._paused_bots: Set[str] = self._load_paused_state()

        for spec in (specs if specs is not None else build_default_paper_fleet()):
            self.register_bot(spec)

    def _load_paused_state(self) -> Set[str]:
        if not self.state_path.exists():
            return set()
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return set(data.get("paused_bots", []))
        except Exception as exc:
            logger.warning("Failed to load paper fleet state: %s", exc)
            return set()

    def _save_paused_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "paused_bots": sorted(self._paused_bots),
            "updated_at": time.time(),
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def register_bot(self, spec: PaperBotSpec) -> None:
        with self._lock:
            self._bots[spec.bot_id] = _BotRuntime(spec=spec)

    def _spawn(self, rt: _BotRuntime) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"fleet_{rt.spec.bot_id}.log"
        if rt.log_handle is not None:
            try:
                rt.log_handle.close()
            except Exception:
                pass
        rt.log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
        env = os.environ.copy()
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("KRONOS_INSTANCE_TAG", "PC")
        env.update(rt.spec.env_overrides)

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        rt.proc = subprocess.Popen(
            rt.spec.command,
            cwd=str(rt.spec.cwd),
            env=env,
            stdout=rt.log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        rt.started_at = time.time()
        logger.info("Fleet started %s (pid=%s)", rt.spec.bot_id, rt.proc.pid)

    def _terminate(self, rt: _BotRuntime) -> None:
        proc = rt.proc
        rt.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            rt.last_exit_code = proc.poll()
        if rt.log_handle is not None:
            try:
                rt.log_handle.close()
            except Exception:
                pass
            rt.log_handle = None

    def start(self) -> None:
        """Start all non-paused bots and launch the 24/7 self-healing watchdog."""
        with self._lock:
            self._stop_event.clear()
            for bot_id, rt in self._bots.items():
                if bot_id not in self._paused_bots:
                    if rt.proc is None or rt.proc.poll() is not None:
                        self._spawn(rt)
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._watchdog_thread = threading.Thread(
                    target=self._watchdog_loop,
                    name="PaperFleetWatchdog",
                    daemon=True,
                )
                self._watchdog_thread.start()
        atexit.register(self.stop_all)

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            self._reconcile_once()
            self._stop_event.wait(self.watchdog_interval_sec)

    def _reconcile_once(self) -> None:
        now = time.time()
        with self._lock:
            for bot_id, rt in self._bots.items():
                if bot_id in self._paused_bots:
                    if rt.proc is not None and rt.proc.poll() is None:
                        self._terminate(rt)
                    continue

                if rt.proc is not None:
                    rc = rt.proc.poll()
                    if rc is None:
                        # Healthy: reset backoff after 60s uptime
                        if now - rt.started_at >= 60.0:
                            rt.backoff_sec = 2.0
                        continue
                    # Process exited unexpectedly
                    rt.last_exit_code = rc
                    rt.proc = None
                    if not rt.spec.auto_restart:
                        continue
                    rt.next_restart_at = now + rt.backoff_sec
                    rt.backoff_sec = min(rt.backoff_sec * 2.0, 60.0)
                    logger.warning(
                        "Fleet bot %s exited (rc=%s). Auto-restarting in %.1fs",
                        bot_id,
                        rc,
                        rt.next_restart_at - now,
                    )

                if rt.proc is None and rt.spec.auto_restart and now >= rt.next_restart_at:
                    rt.restarts += 1
                    self._spawn(rt)

    def pause_bot(self, bot_id: str) -> bool:
        """Manually pause a bot. It stays stopped until manually resumed."""
        with self._lock:
            if bot_id not in self._bots:
                return False
            self._paused_bots.add(bot_id)
            self._save_paused_state()
            self._terminate(self._bots[bot_id])
            logger.info("Fleet bot %s manually PAUSED", bot_id)
            return True

    def resume_bot(self, bot_id: str) -> bool:
        """Resume a manually paused bot and start it immediately."""
        with self._lock:
            if bot_id not in self._bots:
                return False
            self._paused_bots.discard(bot_id)
            self._save_paused_state()
            rt = self._bots[bot_id]
            rt.backoff_sec = 2.0
            rt.next_restart_at = 0.0
            if rt.proc is None or rt.proc.poll() is not None:
                self._spawn(rt)
            logger.info("Fleet bot %s RESUMED", bot_id)
            return True

    def restart_bot(self, bot_id: str) -> bool:
        with self._lock:
            if bot_id not in self._bots:
                return False
            rt = self._bots[bot_id]
            self._terminate(rt)
            if bot_id not in self._paused_bots:
                rt.restarts += 1
                self._spawn(rt)
            return True

    def status(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            bots_out = []
            for bot_id, rt in self._bots.items():
                running = rt.proc is not None and rt.proc.poll() is None
                bots_out.append(
                    {
                        "bot_id": bot_id,
                        "display_name": rt.spec.display_name,
                        "running": running,
                        "paused": bot_id in self._paused_bots,
                        "pid": rt.proc.pid if running and rt.proc else None,
                        "restarts": rt.restarts,
                        "uptime_sec": round(now - rt.started_at, 1) if running else 0.0,
                        "last_exit_code": rt.last_exit_code,
                        "log_file": str(self.log_dir / f"fleet_{bot_id}.log"),
                    }
                )
            return {
                "always_on_paper_fleet": True,
                "total_managed_bots": len(bots_out),
                "running_count": sum(1 for b in bots_out if b["running"]),
                "paused_count": sum(1 for b in bots_out if b["paused"]),
                "bots": bots_out,
            }

    def stop_all(self) -> None:
        self._stop_event.set()
        with self._lock:
            for rt in self._bots.values():
                self._terminate(rt)
