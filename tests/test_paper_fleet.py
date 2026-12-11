"""Tests for 24/7 Always-On Paper Trading Fleet Manager."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from runtime.paper_fleet import PaperBotSpec, PaperFleetManager


def test_fleet_auto_restart_and_persistent_manual_pause(tmp_path: Path) -> None:
    state_path = tmp_path / "paper_fleet_state.json"
    log_dir = tmp_path / "logs"

    # A tiny bot that sleeps for 30s unless terminated
    spec = PaperBotSpec(
        bot_id="test_bot_1",
        display_name="Test Paper Bot",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
    )

    mgr = PaperFleetManager(
        specs=[spec],
        state_path=state_path,
        log_dir=log_dir,
        watchdog_interval_sec=0.2,
    )
    try:
        mgr.start()
        time.sleep(0.3)
        st = mgr.status()
        assert st["running_count"] == 1
        assert st["bots"][0]["paused"] is False
        orig_pid = st["bots"][0]["pid"]
        assert orig_pid is not None

        # Simulate unexpected crash -> watchdog must auto-restart it
        rt = mgr._bots["test_bot_1"]
        rt.backoff_sec = 0.1
        assert rt.proc is not None
        rt.proc.kill()
        rt.proc.wait(timeout=5)

        deadline = time.time() + 5.0
        restarted_pid = None
        while time.time() < deadline:
            cur = mgr.status()["bots"][0]
            if cur["running"] and cur["pid"] != orig_pid:
                restarted_pid = cur["pid"]
                break
            time.sleep(0.15)
        assert restarted_pid is not None and restarted_pid != orig_pid
        assert mgr.status()["bots"][0]["restarts"] >= 1

        # Manual pause -> stops and persists to disk
        assert mgr.pause_bot("test_bot_1") is True
        time.sleep(0.25)
        st_paused = mgr.status()["bots"][0]
        assert st_paused["running"] is False
        assert st_paused["paused"] is True
        assert state_path.exists()
    finally:
        mgr.stop_all()

    # Fresh manager instance must respect persisted manual pause
    mgr2 = PaperFleetManager(
        specs=[spec],
        state_path=state_path,
        log_dir=log_dir,
        watchdog_interval_sec=0.2,
    )
    try:
        mgr2.start()
        time.sleep(0.3)
        st2 = mgr2.status()["bots"][0]
        assert st2["paused"] is True
        assert st2["running"] is False

        # Manual resume -> starts immediately
        assert mgr2.resume_bot("test_bot_1") is True
        time.sleep(0.3)
        st3 = mgr2.status()["bots"][0]
        assert st3["paused"] is False
        assert st3["running"] is True
    finally:
        mgr2.stop_all()
