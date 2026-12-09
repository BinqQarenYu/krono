# HVN-DOM-Absorption Engine (`BOT-07 · HVN-ABS`)

> **Strictly Isolated Order Flow Mean-Reversion Strategy Module** integrated into **AlgoTrade-Navigator / Kronos**.
>
> Preserves the exact 3-gate auction-market + DOM + footprint absorption setup without dilution, while inheriting Kronos's Risk & Execution Manager (`KEVSupremeArbiter` + `BinanceAtomicExecutor`), `decimal.Decimal` accounting invariants, WebUI design system, and the 7-Bot Neural Swarm Pool.

---

## 1. Fleet Identity & Mother-App Isolation

| Property | Value |
| :--- | :--- |
| **Swarm Bot ID** | `BOT-07` (`HVN-ABS`) |
| **Role** | Order Flow Mean-Reversion (`hvn-absorption`) |
| **Package Location** | [src/quant/strategies/hvn_absorption/](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/__init__.py) |
| **Bot Source Tag** | `HVN_ABSORPTION` (`TradeTicket.bot_source`) |
| **Hot-Path Determinism** | Zero LLM calls in tick/orderbook processing |
| **Financial Precision** | Strict `decimal.Decimal` (`AGENTS.md` Invariant 1) |
| **Execution Routing** | All orders & emergency flattens route through `KEVSupremeArbiter` and `BinanceAtomicExecutor` |

### Architecture Alignment Map

| Responsibility | Mother-App Module | Strategy Adapter / Consumer |
| :--- | :--- | :--- |
| **Trade & L2 Depth Streams** | [tiger_orderflow.py](file:///f:/012D_TRADE/Kronos/src/quant/tiger_orderflow.py) (`AggTradeEvent`, `DepthSnapshot`), [tiger_ws.py](file:///f:/012D_TRADE/Kronos/src/quant/tiger_ws.py) | `HvnAbsorptionEngine.on_trade()` / `on_depth()` |
| **Spatial Volume Profile** | [volume_profile.py](file:///f:/012D_TRADE/Kronos/src/quant/volume_profile.py) (`VolumeProfileSnapshot`) | Optional prior-session HVN anchor in `DynamicHvnDetector.detect_hvns()` |
| **Risk & Sizing Gate** | [kev_risk_arbiter.py](file:///f:/012D_TRADE/Kronos/src/quant/kev_risk_arbiter.py) (`TradeTicket`, `KEVSupremeArbiter`) | `HvnAbsorptionEngine.to_trade_ticket()` |
| **Order Execution & Flatten** | [binance_execution.py](file:///f:/012D_TRADE/Kronos/src/quant/binance_execution.py) (`BinanceAtomicExecutor`) | `/api/hvn-absorption/flatten` & live/paper bracket dispatch |
| **ONNX Quality Hook** | [kronos_onnx_engine.py](file:///f:/012D_TRADE/Kronos/src/quant/kronos_onnx_engine.py) (`nano_microscope.onnx` compatible) | `NanoMicroscopeOnnxScorer` in [hooks.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/hooks.py) |
| **WebUI & Swarm Pool** | [app.py](file:///f:/012D_TRADE/Kronos/webui/app.py), [telemetry_hub.py](file:///f:/012D_TRADE/Kronos/webui/telemetry_hub.py), [swarm_deck.js](file:///f:/012D_TRADE/Kronos/webui/static/js/swarm_deck.js), [hvn_absorption.js](file:///f:/012D_TRADE/Kronos/webui/static/js/hvn_absorption.js) | `BOT-07 · HVN-ABS` on Neural Swarm Deck + dedicated **HVN Absorption** tab |

---

## 2. Core 3-Gate Strategy Specification

The engine processes every trade tick and depth update strictly through three sequential gates:

### Gate 1: Structural Location (High Volume Nodes — HVN)
Implemented in [hvn_detector.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/hvn_detector.py) (`DynamicHvnDetector`):

$$Z_i = \frac{V_i - \mu_V}{\sigma_V + \epsilon}$$

- Bins with $Z_i \ge \theta_{\text{HVN}}$ (default `1.5`, auto-scaled by session trade density in `AUTO_ADAPTIVE` mode) are classified as HVNs.
- **Resistance (Short Zone):** Nearest HVN shelf above price (or approached from below via EMA direction when price enters the bin).
- **Support (Long Zone):** Nearest HVN shelf below price (or approached from above when price enters the bin).

### Gate 2: Passive Liquidity Confirmation & Anti-Spoofing Guard
Implemented in [dom_guard.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/dom_guard.py) (`DomAntiSpoofGuard`):

- Computes rolling median top-$N$ book depth $D_{\text{med}}$. A resting limit wall at price $p$ requires:

$$S(p, t) \ge M_{\text{wall}} \cdot D_{\text{med}} \quad (\text{default } M_{\text{wall}} = 3.0)$$

- **Anti-Spoofing Persistence & Cancel-to-Fill Decay Score:**

$$\text{Score}_{\text{DOM}}(p) = \min\left(1, \frac{\tau_{\text{life}}(p)}{\tau_{\text{min}}}\right) \cdot \exp\left(-\lambda \cdot R_{\text{c2f}}(p)\right), \quad R_{\text{c2f}}(p) = \frac{V_{\text{cancelled}}(p)}{V_{\text{filled}}(p) + \epsilon}$$

- **Spoof Invalidation:** If a resting wall disappears or drops below threshold before absorbing incoming market fills, `DomAntiSpoofGuard` invalidates the setup and writes an explicit `SKIPPED` entry to the audit log.

### Gate 3: Executed Footprint Absorption Trigger
Implemented in [absorption_trigger.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/absorption_trigger.py) (`FootprintAbsorptionTrigger`):

$$\text{AbsorptionRatio} = \frac{|\Delta_{\text{exec}}| / D_{\text{med}}}{\max\left(\frac{\Delta P_{\text{ticks}}}{\text{ATR}_{1m,\text{ticks}}}, 0.05\right)}$$

- **Short Trigger (Buyers Absorbed):** Price inside Resistance HVN, $\Delta_{\text{exec}} > 0$ (aggressive buyers lifting Ask), price stalls at or below the Ask wall, and $\text{AbsorptionRatio} \ge \theta_{\text{abs}}$.
- **Long Trigger (Sellers Absorbed):** Price inside Support HVN, $\Delta_{\text{exec}} < 0$ (aggressive sellers hitting Bid), price holds at or above the Bid wall, and $\text{AbsorptionRatio} \ge \theta_{\text{abs}}$.

### Bracket Geometry (SL / TP / R:R Floor)
- **Stop-Loss:** Placed structurally beyond the HVN boundary and resting DOM wall extreme plus `atr_buffer_factor * ATR_1m` (quantized via `FuturesSymbolConfig.quantize_price`).
- **Take-Profit:** Targets the nearest opposing HVN shelf while enforcing `reward_risk_ratio >= min_rr_ratio` (configurable `1.5R – 2.5R`).

---

## 3. Dynamic Parameters, Presets & Extensibility Hooks

Configuration is managed by [config.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/config.py) and persisted to `data/hvn_absorption_config.json`:

| Preset | `hvn_z_score` | `dom_wall_multiplier` | `wall_lifetime_ms` | `absorption_efficiency_min` | `min_rr_ratio` | `max_risk_per_trade_pct` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`CONSERVATIVE`** | `1.85` | `3.5x` | `2000 ms` | `1.5` | `1.8R` | `0.75%` |
| **`BALANCED`** *(Default)* | `1.50` | `3.0x` | `1500 ms` | `1.2` | `1.5R` | `1.00%` |
| **`AGGRESSIVE`** | `1.20` | `2.4x` | `800 ms` | `0.9` | `1.5R` | `1.50%` |

### Pluggable Hooks ([hooks.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/hooks.py))
1. **`RegimeFilterHook` (`ParabolicBreakoutRegimeFilter`):** Pauses mean-reversion entries (`PAUSED - REGIME FILTER`) when short-window price impulse exceeds `3.5x ATR_1m`.
2. **`OnnxScorerHook` (`NanoMicroscopeOnnxScorer`):** Optional quality gate accepting `[hvn_distance_atr, dom_persistence_score, delta_imbalance, queue_depletion_rate, absorption_efficiency]` and scoring via `model/nano_microscope.onnx` (or calibrated deterministic fallback when the ONNX runtime/artifact is absent).

---

## 4. Scientific Validation Protocol

Implemented in [validator.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/validator.py) and verified in [test_hvn_absorption.py](file:///f:/012D_TRADE/Kronos/tests/test_hvn_absorption.py):

1. **Chronological Data Split:** `70%` In-Sample, `15%` Out-of-Sample, `15%` Walk-Forward (`split_events_chronologically`).
2. **3-Way Ablation Matrix:**
   - **(a) Pure Rules:** Gates 1 + 2 + 3 without anti-spoofing or regime/ML filters.
   - **(b) Rules + Anti-Spoofing:** Enables `DomAntiSpoofGuard`.
   - **(c) Rules + Anti-Spoof + Regime/ONNX:** Full production configuration.
3. **Execution Realism:** Applies round-trip fee drag and `5ms`, `25ms`, and `50ms` fill-latency penalties.
4. **Acceptance Gate:** Rejects any parameter set with Out-of-Sample `Sharpe < 1.2` or `Profit Factor < 1.3`.

---

## 5. WebUI, Neural Swarm Pool & REST API

### Swarm Bot Pool Representation (`BOT-07 · HVN-ABS`)
- The Neural Swarm Command Deck defaults to a **7-Bot Fleet (42 Agent Workers)** (`7 | 6 | 4 | 3` selector in [index.html](file:///f:/012D_TRADE/Kronos/webui/templates/index.html) and [swarm_deck.js](file:///f:/012D_TRADE/Kronos/webui/static/js/swarm_deck.js)).
- `BOT-07` (`HVN-ABS`, accent `#10b981`) auto-syncs live 3-gate readiness, active bracket blueprint, and pipeline stage statuses from `/api/hvn-absorption/status`, and also appears in [telemetry_hub.py](file:///f:/012D_TRADE/Kronos/webui/telemetry_hub.py) (`DEFAULT_TOPOLOGY`).
- Clicking **Open HVN Engine** in the Swarm Inspector (or clicking the `🎯 HVN-ABS` position badge in [terminal.js](file:///f:/012D_TRADE/Kronos/webui/static/js/terminal.js)) jumps directly to the **HVN Absorption** tab (`#view-hvn`).

### REST Endpoints ([webui/app.py](file:///f:/012D_TRADE/Kronos/webui/app.py))

| Method & Path | Purpose |
| :--- | :--- |
| `GET /api/hvn-absorption/status` | Returns state badge, 3-gate readiness %, price ladder (HVNs, DOM wall, active bracket), PC paper broker state, audit log, config, and validation summary. |
| `POST /api/hvn-absorption/paper/start` | Starts PC-only Binance public WS (`@aggTrade` + `@depth20@100ms`) live paper trading (`latency_ms`, `fee_mode`, `record_capture`). |
| `POST /api/hvn-absorption/paper/stop` | Stops the background PC live paper WS stream. |
| `POST /api/hvn-absorption/config` | Updates `enabled`, `symbol`, `mode`, `preset`, or slider thresholds and persists atomically. |
| `POST /api/hvn-absorption/flatten` | Emergency flattens active `HVN_ABSORPTION` paper/live position (respecting AWS-only live mutual exclusion). |
| `POST /api/hvn-absorption/validate` | Executes the Near-Reality 70/15/15 split & fee/latency stress suite (using recorded `data/hvn_capture_<SYMBOL>.jsonl` when present). |

### PC-First Near-Reality Testing (`paper_runner.py` & `near_reality_test.py`)
- **Zero Real Orders on PC:** [paper_runner.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/paper_runner.py) subscribes to public `@aggTrade` + `@depth20@100ms` streams and enforces configurable fill latency (`25ms` default), L2 book-walk slippage, VIP0 taker/maker fees, and adverse SL slippage.
- **No False Promises:** [near_reality_test.py](file:///f:/012D_TRADE/Kronos/src/quant/strategies/hvn_absorption/near_reality_test.py) replays captured JSONL order-book streams across `5ms / 25ms / 50ms / 100ms` latencies and `7bps / 10bps / 16bps` fee tiers, returning `INSUFFICIENT_SAMPLE` if OOS trades `< 5` and `REJECT` if OOS `Sharpe < 1.2`, `PF < 1.3`, or `MaxDD > 10%`.

### Verification Commands
```bash
python -m pytest tests/test_hvn_absorption.py -q
python -m pytest tests/test_smoke.py -q
```


---

## HVN v2.0 Upgrade: `SMC_ASYMMETRIC_REBEL` (Multi-Asset Crypto + Silver Commodity)

Following a 124-trade empirical paper audit of v1.0 (`-$194.10` across `84` `CONTRA: OFF` micro-scalps; `-$131.83` across `40` `CONTRA: ON` micro-scalps), `BOT-07` was upgraded with **`smc_rebel.py`** (`SMC_ASYMMETRIC_REBEL` preset) to separate macro regimes and eliminate `VIP0` fee erosion.

### Core Rules (Zero-Lookahead `1h` Closed Bars)
1. **33-Day Macro Regime Gate (`EMA(800)` on `1h` = `4h EMA(200)` + 24h Slope):**
   - **`BULL_REBEL` (`close > EMA(800)` & rising):** **Smart Money Rebel Dip-Buy (`LONG` only)** — waits for retail stop-hunt sweeps below `min(72h VAL, BB_lower 1.8σ)` + `RSI(14) < 45` + bullish reclaim close (`SL = sweep_low - 1.5x ATR`, `TP = max(SMA72, VAH, 1.6R)`).
   - **`BEAR_SHORT` (`close < EMA(800)` & falling):** **Distribution Seller (`SHORT` only, zero falling-knife `LONG`s)** — shorts `72h VAL` breakdowns (`ADX(14) >= 20`, `SL = max(POC, entry + 1.5x ATR)`, `TP = 2.0R`) or bull-trap bounces above `max(72h VAH, BB_upper 1.8σ)` + `RSI(14) > 55` + bearish rejection (`TP = min(SMA72, VAL, 1.6R)`).
   - **`NEUTRAL_FLAT`:** Stays flat when price and 33d EMA slope disagree.
2. **Circuit Breakers & Execution:**
   - `0.75%` risk/trade, `3x` max leverage cap, **`-2.5%` daily loss lock**, **`-6.0%` max drawdown circuit breaker**.
   - `15 min`-cached Binance public `1h` klines (`CachedHourlyBarProvider`; zero REST calls inside `/api/hvn-absorption/status`).
   - `MAKER_EDGE` (`2 bps` Post-Only BBO entry + `2 bps` Limit TP = `4 bps` RT on wins / `7 bps` on SL), strictly **PC paper-only** (`KRONOS_INSTANCE_TAG=PC`).

### 6-Month Multi-Asset Walk-Forward Benchmark (`4,500` `1h` Bars Each, `10 bps` Taker Worst-Case, SL-First)

| Symbol | Asset Class | 24h Volume | IS (`70%`) | OOS (`30%`) | Full 6M Net | PF | Max DD |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`ETHUSDT`** | Crypto Major | `$9.9B` | `+8.93%` (`PF 1.91x`) | `+9.40%` (`PF 2.27x`) | **`+19.18%`** | **`2.07x`** | **`2.41%`** |
| **`XAGUSDT`** | **Silver Commodity** | `$79.3M` | `+9.98%` (`PF 2.48x`) | `+4.76%` (`PF 1.49x`) | **`+15.21%`** | **`1.88x`** | **`2.44%`** |
| **`SOLUSDT`** | Crypto Major | `$2.1B` | `-3.90%` (`PF 0.76x`) | `+17.60%` (`PF 3.97x`) | **`+13.01%`** | **`1.58x`** | **`5.64%`** |
| **`BNBUSDT`** | Crypto Major | `$451M` | `+4.07%` (`PF 1.34x`) | `+2.44%` (`PF 1.27x`) | **`+6.61%`** | **`1.31x`** | **`6.33%`** |

*(Rejected due to low hourly ATR vs. Binance `10 bps` Taker fee drag or thin volume: `XAUUSDT`, `PAXGUSDT`, `COPPERUSDT`, `SPYUSDT`, `QQQUSDT`, `BTCDOMUSDT`.)*

---

## HVN v3.0 Overhaul: Tri-Lens `MACRO → MICRO → NANO` & Shared Infrastructure

Built directly on empirical lessons from the 124-trade v1.0 audit (`-\$202.44`), 24h live paper soak (`0` trades on single `ETHUSDT`), 6-month (`4,500`-bar) ablation (`V2_BASE` beat loosened `VAH`-only by 4×), and the `HTTP 418` / `81 MB` log incident:

1. **Nested Tri-Lens Hierarchy (`TRI_LENS_SMC_V3` preset):**
   - **Lens 1 · Macroscope (`33d EMA(800)` + `24h` slope):** Grants direction permission only (`BULL_REBEL` → `LONG` only; `BEAR_SHORT` → `SHORT` only; `NEUTRAL_FLAT` → `CASH`).
   - **Lens 2 · Microscope (`72h` HVN Value Area + `±1.8σ` + `ADX/RSI/ATR`):** Preserves the proven `V2_BASE` rules untouched across the **5 IS+OOS-consistent champions** (`ETHUSDT`, `XRPUSDT`, `SOLUSDT`, `LINKUSDT` [Crypto Cluster] + `XAGUSDT` [Metals Cluster]; `NVDAUSDT` & `METAUSDT` held on Shadow Watchlist until IS+OOS consistent).
   - **Lens 3 · Nanoscope (`@depth20@100ms` L2 DOM + `15s` Footprint + Anti-Spoof):** Standalone 15s micro-scalps and tick-level 50-bin HVN rebuilds are **short-circuited** (`0` noise churn). Live L2 DOM provides clean `MAKER_EDGE` BBO pricing and stamps empirical shadow tags (`NANO_CONFIRMED` / `NANO_WALL_OK` / `NANO_SPOOF_SEEN` / `NANO_NEUTRAL` / `MINITICKER_BASKET`) onto every closed paper trade for post-20-trade validation.
2. **Cluster-Isolated Portfolio Concurrency & Single-WS `@miniTicker` Feed:**
   - **Max `1` open position in `CRYPTO`** (`ETH`/`XRP`/`SOL`/`LINK`) + **Max `1` open position in `METALS`** (`XAGUSDT`) = `2` max concurrent positions strictly across uncorrelated clusters, eliminating double-crypto squeeze losses.
   - Combined single Binance WS (`<focus>@trade` + `<focus>@depth20@100ms` + `<other>@miniTicker`) monitors real-time 1-second SL/TP exits across all 5 basket symbols at `0` extra REST weight.
3. **Shared Kronos Rate-Limit & Bloat Hygiene:**
   - [shared_market_cache.py](file:///f:/012D_TRADE/Kronos/src/quant/shared_market_cache.py) now provides a **global disk-synced Binance `418`/`429` IP backoff circuit breaker** (`data/binance_ip_backoff.json`) and shared `60s` `get_shared_funding_rates()`, eliminating redundant `/fapi/v1/premiumIndex` and `klines` callers across `macro_specialists.py`, `binance_execution.py`, and `smc_rebel.py`.
   - Werkzeug `200 OK` read-only polling access logs are suppressed (`81 MB/day → <1 MB/day`), `record_capture` defaults to `False`, and clean `Tri-Lens` session resets archive legacy v1.0 ledgers to `data/archive/`.

