# Pure Kronos-AI Bot & Neural Forecaster Dashboard

## 1. Overview & Design Invariants
The **Pure Kronos-AI Bot** is an independent, single-purpose Binance USD-M Perpetual Futures trading engine driven exclusively by real multi-path candlestick rollouts of the **Kronos Foundation Model** (`model/kronos.py`).

- **Zero Synthetic Fallback (Fail-Closed):** If real Kronos weights are unloaded, errored, or stale past TTL (`180s`), the bot outputs `FLAT / NO_TRADE`. It never falls back to momentum heuristics or synthetic candles.
- **Strict Isolation:** Runs independently from Macro (`QuantBotOrchestrator`), Tiger, Lightning (Scalper), HVN/BOT-07, Neon, and Darwin. Its closed-candle cache and paper state live in `data/kronos_ai_bot/`.
- **Strict `Decimal` Math (`AGENTS.md` #1):** All prices, brackets, fees, funding drag, probabilities, and PnL are computed in `decimal.Decimal`.
- **AWS Exclusive Live Execution (`AGENTS.md` #8):** Local PC (`KRONOS_INSTANCE_TAG=PC`) runs model inference, paper simulation, and the dashboard only. Live order ingestion (`/api/kronos-bot/aws-ingest`) hard-fails closed (`HTTP 403`) unless `KRONOS_INSTANCE_TAG=AWS`.

---

## 2. Two-Stage Multi-Path Strategy Pipeline
1. **Closed-Candle Ingestion (`market_data.py`):** Fetches strictly closed `1h` Binance USD-M Futures candles (drops any still-forming bar) across 9 liquid pairs (`BTC, ETH, SOL, BNB, XRP, ADA, AVAX, LINK, SUI`), filtered only by basic liquidity/spread/shock hygiene.
2. **Multi-Path Rollouts (`model/kronos.py`):** Uses `predict_samples` / `predict_batch_samples` (`return_samples=True`) to preserve all $N$ stochastic future OHLCV trajectories instead of collapsing to `np.mean`.
   - **Stage A (`Kronos-mini`, 4.1M):** Screens the watchlist.
   - **Stage B (`Kronos-small`, 24.7M):** Confirms the top candidate.
3. **Cone & First-Passage Evaluation (`distribution_engine.py`):**
   - Extracts bar-by-bar `p10/p25/p50/p75/p90` quantiles, directional consensus $P_{\text{dir}}$, and cone-derived `SL` (`1.10%–2.20%`) / `TP`.
   - Replays `[Entry, SL, TP]` bar-by-bar across all $N$ paths (conservative same-bar SL-first tie-break) to compute $P_{\text{TP}}$, $P_{\text{SL}}$, and fee/slippage/funding-adjusted $EV_{\text{net}}$.
4. **6 Entry Gates (All Required):**
   - `NEURAL_PROVENANCE` · `DIRECTIONAL_CONSENSUS` ($\ge 0.65$) · `FIRST_PASSAGE_NET_EV` ($\ge +0.40\%$) · `RISK_REWARD_FLOOR` ($\ge 1.50:1$) · `CONE_CLARITY_ACTIVITY` · `EXOGENOUS_SHIELD` (FOMC/CPI/NFP blackout & 8h funding ceiling).
5. **Position & Exit Lifecycle (`bot_runner.py`):**
   - **1-slot concurrency cap**, `1.5%` equity risk per trade, `-3.0%` daily drawdown halt.
   - **15-second live Mark-Price monitor** (`/fapi/v1/premiumIndex`) for `SL`, `TP`, `+1.35R` breakeven trail, `12h` horizon time-stop, and hourly **Model-Flip** early exit.

---

## 3. Live Paper Trading vs. Offline Historical Replay
- **Live Paper Trading (`bot_runner.py`):** Real-time `ACTIVE_PAPER` loop scanning at each UTC hour close and monitoring open positions every 15s against live Binance Mark Prices. Persists to `data/kronos_ai_bot/bot_state.json` and `audit_log.jsonl`.
- **Offline Historical Replay (`scripts/benchmark_pure_kronos_bot.py` & `run_historical_replay`):** Read-only causal backtesting (`walkforward_benchmark.json` and Tab 3 `Run Causal Replay`) that never modifies live paper equity or positions.

---

## 4. Neural Forecaster Dashboard & API (`webui/kronos_bot_blueprint.py`)
The **Neural Forecaster** tab (`#view-forecaster` in `webui/templates/index.html`, `kronos_bot_dash.js`, `kronos_bot_dash.css`) is wired 1:1 to `/api/kronos-bot/*`:
- `GET  /api/kronos-bot/state` — Bot state, loaded models, next 1h close timer, ranked watchlist, equity, positions, and calibration.
- `GET  /api/kronos-bot/symbol/<sym>` — Closed `1h` candles, `p10–p90` cone, sample paths, bracket, and 6-gate breakdown.
- `POST /api/kronos-bot/load-model` · `/cycle` · `/control` · `/paper-order` · `/replay` · `/aws-ingest`.

---

## 5. Verification
- **Unit & Contract Suite:** `python -m pytest tests/test_smoke.py tests/test_pure_kronos_ai_bot.py -q` (**11/11 passed**).
- **Walk-Forward Benchmark:** `python scripts/benchmark_pure_kronos_bot.py` (outputs to `data/kronos_ai_bot/walkforward_benchmark.json`).
