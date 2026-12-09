# Kronos Darwin Natural Selection & Dual-Plane 2D Regime Core

> **Scope:** Shared ecological asset selection and regime-routing layer across all **non-NEON** Kronos specialist bots (`Macro Storm`, `Apex Scalper`, `Stalking Tiger`, `HVN-DOM-Absorption`).  
> **Live Isolation Invariant:** Live **NEON** (`src/quant/neon_strategy.py`, `data/neon_config.json`, `src/server/neon*`) is **100% air-gapped** and excluded from Darwin routing.

---

## 1. Architectural Purpose
Instead of adding a redundant standalone bot, **Darwin Core** (`src/quant/darwin/`) acts as the shared habitat filter beneath the non-NEON fleet, reconciling broad natural selection with verified Kronos empirical lessons (`data/lessons.db`):

| Kronos Empirical Lesson | How Darwin Core Enforces It |
|---|---|
| **Lesson #10 & #47** *(Fee hurdle & `R_drag <= 0.30`)* | Hard Cell-C toxic trapdoor whenever `R_drag > 0.30` or `EV_net <= 0.0050`. |
| **Lesson #13 & #18** *(Slot discipline & Top-50 slippage explosion)* | **Two-Tier 50 → 12 Funnel**: 50 lightweight observation slots; only Top 10–12 warmed hyper-liquid survivors enter the Execution Ring. |
| **Lesson #19** *(Stoikov ask-wall traps)* | `x_t` fuses Stoikov micro-price skew + CVD Z-score + drift, damping directional scores into opposing walls. |
| **Lesson #23** *(AWS RAM/CPU protection)* | MAP-Elites Purged Walk-Forward evolution is strictly **PC-only** (raises `RuntimeError` if `KRONOS_INSTANCE_TAG == "AWS"`). |
| **Lesson #27 & #29** *(Binance 418 rate-limit & BTC tide)* | `BinanceStreamGuard` monitors `X-MBX-USED-WEIGHT-1M` (`YELLOW >= 50%`, `RED >= 75%`), batches WS `UNSUBSCRIBE` before `SUBSCRIBE` (`<= 5` swaps / `300s`), and enforces the sovereign BTC 1m Macro Tide Gate. |
| **Lesson #28, #55 & #56** *(Outliers, warmup & TradFi scope)* | Rejects `|24h Chg| > 35%`, synthetic feeds, and sequence gaps; enforces `WARMING_UP` locks (`>= 55` Micro / `>= 120` Macro real bars); enforces a **strict Verified Native Crypto-Only Allowlist** (`enforce_verified_crypto_allowlist: true` in `config/darwin_spec.json`) so Binance TradFi stocks/ETFs/indices (`KORU`, `CRCL`, `SOXL/SOXS`, `NVDL`, `XAU`, `BZ`, etc.) can never leak into crypto natural selection. |

---

## 2. Dual-Plane 2D Regime Grid & Multi-Species Habitat Routing
Every Arena asset is mapped onto two synchronized planes (**Micro `1m/5m`** and **Macro `15m/1h`**) across `x_t ∈ [-1, +1]` (directional flow) and `y_t ∈ [0, 1]` (spread + depth thinness + realized vol + Jump-Diffusion `RV - BPV`), stabilized by asymmetric hysteresis (`tau + delta_in` entry, `tau - delta_out` release):

| Regime Cell | Physics | Routed Non-NEON Bot(s) |
|---|---|---|
| **Cell A (`CELL_A_TREND`)** | High `|x_t|`, low `y_t` | **Macro Storm** (Macro Plane), **Apex Scalper** (`N=1`, Micro Plane) |
| **Cell B (`CELL_B_RANGE`)** | Low `|x_t|`, low `y_t` | **HVN-DOM-Absorption** via `DarwinCellBRegimeFilter` (`RegimeFilterHook`) |
| **Cell D (`CELL_D_VOL_IMPULSE`)** | High `|x_t|`, high `y_t` | **Stalking Tiger** (Micro Plane, `y_t`-damped Kelly), selective Apex |
| **Cell C (`CELL_C_TOXIC_CHOP`)** | Toxic chop / `R_drag > 0.30` / jump shock | **Global Shield (Zero Bots)**; `>= K_chop` flat bars evicts to 20-bar Cooldown Bench |

- **Zero-Flow Inversion Override:** Wired directly into `CapitalRecycler.evaluate(..., darwin_x_t=..., darwin_prev_x_t=...)` to trigger `MOVE_ON_CVD_INVERSION` when flow flips across `x_t = 0`.
- **Corner-Jump Cooldown:** Diagonal jumps (`A <-> C`, `B <-> D`) arm a mandatory entry pause (`cooldown_bars`).

---

## 3. Module Map & Verification
- Config & Schemas: `config/darwin_spec.json`, `src/quant/darwin/config.py`, `src/quant/darwin/models.py`, `src/quant/darwin/audit_logger.py`
- Physics & State Machine: `src/quant/darwin/regime_features.py`, `src/quant/darwin/hysteresis_sm.py`
- Two-Tier Arena & Stream Guard: `src/quant/darwin/universe_rotator.py`, `src/quant/darwin/stream_guard.py`
- PC-Only MAP-Elites Evolution: `src/quant/darwin/genome_archive.py`, `src/quant/darwin/evolution_engine.py`
- Multi-Species Router & Surgical Hooks: `src/quant/darwin/habitat_router.py`, `src/quant/darwin/live_arena_daemon.py` (zero-REST-weight `!bookTicker` L1 WS daemon + `DarwinFileSnapshotRouter` for `tiger_worker.py` + `DarwinCompositeRegimeFilter` for HVN), wired live into `webui/app.py` (`quant_bot`, `apex_scalper`, `_get_hvn_engine`, and `AlphaDashboardRuntime`).
- Dedicated WebUI Frontend (`/darwin-arena`): `webui/darwin_blueprint.py`, `webui/templates/darwin_arena.html`, `webui/static/css/darwin_arena.css`, `webui/static/js/darwin_arena.js` — live 2D `(x_t, y_t)` 4-Cell Grid Canvas, 50 → 12 Funnel Table, Non-NEON Bot Alignment & ALPHA Sync panel, Stream Guard, MAP-Elites Champions, and 1-click `ENFORCE` / `ADVISORY` mode switch (linked in `webui/templates/index.html` and `/alpha-brain`).

```bash
python -m pytest tests/test_darwin_engine.py tests/test_alpha_agent.py -q
```
