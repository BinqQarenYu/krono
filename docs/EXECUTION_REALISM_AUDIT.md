# Execution Realism & Anti-False-Hope Audit

**Date:** 2026-12-05  
**Scope:** Active PC Paper-Trading & Simulation Bots (`scripts/tiger_worker.py`, `scripts/continuous_universe_paper_search.py`, `webui/app.py`) against `src/quant/execution_realism.py`.

---

## 1. Reference Truth-Grade Engine: `src/quant/execution_realism.py`
The workspace provides a shared `Decimal`-strict execution realism module (`src/quant/execution_realism.py`) with:
- **VIP0 Fees:** `0.02%` maker / `0.05%` taker (`ExecutionFrictionConfig`).
- **Dynamic Slippage (`compute_dynamic_slippage_pct`):** Live half-spread + Almgren-Chriss square-root market impact + floors (`2.0 bps` majors, `5.0 bps` alt entries, `8.0 bps` alt stop-market flushes).
- **Pessimistic Bracket Exit (`evaluate_pessimistic_bracket_exit`):** Stop-loss always wins if both TP and SL touch in the same bar; hard TP limit cap prevents phantom positive overshoot.
- **Causal Entry Fills:** Zero same-candle retroactive entry fills.

---

## 2. Bot-by-Bot Audit

### A. Stalking Tiger (`scripts/tiger_worker.py --paper`)
- **Status:** Running continuously in auto-restart loop on PC (`KRONOS_INSTANCE_TAG=PC`).
- **Realism Enforced:**
  - Imports `src.quant.execution_realism` (line 58).
  - Uses `evaluate_pessimistic_bracket_exit` for SL/TP evaluation (lines 406, 481).
  - Uses causal breakout entry fills with dynamic slippage logging (lines 630, 825).
- **Remaining Gaps:**
  - **Funding Drag:** Funding rates are not deducted when a position crosses an 8h funding timestamp (low impact for <15m scalps, but non-zero at boundaries).
  - **Telemetry Constant Bug:** Phase 2 `BUY` trades in `data/tiger_trades.db` logged static `wick_ratio = 0.45` and `cvd_zscore = 2.2`, which should be wired to live entry values for accurate post-trade forensics.

### B. Continuous Universe Paper Search (`scripts/continuous_universe_paper_search.py --loop`)
- **Status:** Running continuously on PC.
- **Realism Enforced:**
  - Imports `DEFAULT_FRICTION_CONFIG`, `compute_dynamic_slippage_pct`, and `evaluate_pessimistic_bracket_exit` from `src.quant.execution_realism` (lines 22–26).
  - Uses Jump-Diffusion BPV/RV sizing (`src/quant/jump_diffusion_risk.py`).
- **Remaining Gaps:** None critical for short-horizon universe screening.

### C. Kronos Web UI / Orchestrator (`webui/app.py`)
- **Status:** Running continuously on PC (port `7070`).
- **Realism Enforced:**
  - Fetches live funding rates via `quant_bot.carry_specialist.fetch_funding_rates()` (line 1060) for carry evaluation.
- **Critical Gap ("False Hope" Risk):**
  - `webui/app.py` has **zero references** to `src.quant.execution_realism`, `compute_dynamic_slippage_pct`, or `evaluate_pessimistic_bracket_exit`.
  - Any paper-trade simulation executed directly through `webui/app.py` without routing through `execution_realism.py` risks optimistic fills (missing Almgren-Chriss slippage, missing 8 bps stop-flush floors, and missing pessimistic SL tie-breaking).

---

## 3. Recommended Remediation Priority
1. **Wire `webui/app.py` paper execution** to `src/quant/execution_realism.py` (`compute_dynamic_slippage_pct` + `evaluate_pessimistic_bracket_exit`).
2. **Fix `tiger_trades.db` entry telemetry** so `wick_ratio` and `cvd_zscore` record live per-trade values instead of static constants.
3. **Add 8h funding boundary deduction** to `tiger_worker.py` for complete accounting parity with live Binance USD(S)-M Futures.
