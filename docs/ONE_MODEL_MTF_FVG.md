# One Model For Life (MTF FVG Chain) Bot — Kronos Integration Guide

## Overview
The **One Model For Life (`ONE_MODEL` / `BOT-11`)** strategy bot implements the deterministic Multi-Timeframe Fair Value Gap (`BISI` / `SIBI`) Chain model inside Kronos with strict `Decimal` financial math, single-setup-per-symbol locking, Darwin natural-selection asset routing, APHA policy gating, and dual ledger reporting (SQLite WAL + JSONL Paper Trade Table).

## Architecture & Modules
| Module | Lines | Responsibility |
| :--- | :--- | :--- |
| `bots/one_model/fvg_detector.py` | ~293 | Vectorized `BISI`/`SIBI` FVG detection, fractal swing points, and opposing HTF ERL draw lookup (`Decimal` levels). |
| `bots/one_model/risk_sizer.py` | ~288 | `StrategyConfig` (`strict_video_mode=True` default `1M/1D/4H` + optional `1W/4H/1H` & `1D/1H/15m` fractal presets), dynamic position sizing, static/fee-adjusted `2.0R` TP, and `ERL` / `max_sl_pct` guardrails. |
| `bots/one_model/mtf_chain_fsm.py` | ~399 | Bidirectional `HTF -> MTF/LTF` state machine: Path A (`ENTRY_PATH_A_DAILY`), Path B (`ENTRY_PATH_B_4H_CHAIN` 3-stage anchor/mitigation/displacement chain), single-setup lock, pre-fill `1D` FVG SL adjustment (`SL_ADJUSTED_DAILY_FVG`), pre-fill `2R` / `HTF` / expiry cancellation, and conservative same-bar SL + OCO management. |
| `bots/one_model/one_model_worker.py` | ~398 | Kronos worker integrating `DarwinFileSnapshotRouter`, `AphaPolicyGate`, fail-closed AWS-only `LIVE` guard, SQLite WAL `unified_trade_ledger`, and `unified_trades_ledger.jsonl` paper trade table mirroring. |
| `scripts/one_model_worker_daemon.py` | ~192 | 24/7 polling daemon using `shared_market_cache` + Binance Vision fallback and writing `logs/one_model_status.json` heartbeats. |
| `deploy/kronos-one-model.service` | 18 | 24/7 `systemd` unit (`Restart=always`, `KRONOS_INSTANCE_TAG=AWS`). |

## Main App Wirings
1. **Darwin Asset Routing**: Reads `data/darwin_arena_state.json` via `DarwinFileSnapshotRouter` to trade active `EXECUTION_RING` assets (fallback: `BTCUSDT`, `ETHUSDT`, `SOLUSDT`) and validates `BotSpecies.MACRO_STORM` habitat.
2. **Swarm Deck (`webui/static/js/swarm_deck.js`)**: Registered as `BOT-11` (`ONE-MODEL`, `strategyKey: 'one-model-fvg'`).
3. **Paper Trade Table (`src/server/unifiedTradeLedger.ts`)**:
   - Registered in `DEFAULT_BOT_CATALOG_ENTRIES` as `ONE_MODEL` (`BOT-11 ONE-MODEL`, aliases `ONE_MODEL_MTF_FVG`, `MTF_FVG`).
   - Every closed paper/live trade is mirrored to `data/unified_trades_ledger.jsonl` (`UnifiedTradeRecord` schema) **and** written to SQLite WAL `data/unified_trade_ledger.db` with structured attribution tags (`ENTRY_PATH_A_DAILY`, `ENTRY_PATH_B_4H_CHAIN`, `SL_ADJUSTED_DAILY_FVG`, `CANCELLED_PREFILL_2R`, `CANCELLED_SL_TOO_WIDE`, `EXPIRED_HTF_INVALID`) for APHA weighting.

## Running 24/7
- **Paper Mode (Local PC / Safe Default)**:
  ```bash
  python scripts/one_model_worker_daemon.py --preset VIDEO_DEFAULT --poll-sec 60
  ```
- **Single-Cycle Smoke Check**:
  ```bash
  python scripts/one_model_worker_daemon.py --once --poll-sec 5
  ```
- **Live Mode (AWS EC2 Only — Fail-Closed)**:
  Requires `KRONOS_INSTANCE_TAG=AWS`. Deploy via `deploy/kronos-one-model.service`.

## Verification
```bash
python -m pytest tests/test_one_model_fvg.py tests/test_smoke.py -q
```
