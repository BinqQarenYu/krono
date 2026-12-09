# Kronos Autonomous Agent "ALPHA" — Policy+Value Learner, Hybrid AI Coach & `#alpha-brain` Dashboard

> **One True Goal:** Become a **real, net-of-friction, profitable winning trader** (maximizing Out-of-Sample Net Compounded Profit per unit of Max Drawdown — **OOS Net Calmar**).  
> **Live NEON Air-Gap & Read-Only Learning:** Live **NEON** execution on AWS EC2 remains 100% air-gapped and untouched (ALPHA never edits or gates live NEON). ALPHA learns **strictly read-only** from ALL settled fleet ledgers & institutional knowledge — including NEON (`data/live_audit_summary.json`, `data/neon_ai_assessments.json`, read-only AWS NEON trades isolated in `TRADFI_NEON`/`NEON_SWING`), Macro Storm, Apex Scalper, Stalking Tiger, HVN-DOM-Absorption, Capital Recycler autopsies, and all 59 verified lessons in `data/lessons.db`.

---

## 1. The AlphaGo Design Split: Fixed "Rules of the Game" vs. Zero Hardcoded Strategy Rules
| Layer | Implementation | Mutability |
|---|---|---|
| **Rules of the Game (Physics & Survival)** | `realistic_paper_broker.py` (L2 depth-walk VWAP, `50–250ms` adverse latency drift, VIP0 fees, strict limit fill-through), `safety_wrapper.py` (8% drawdown kill-switch, spread/`R_drag <= 0.30` veto, `$50` small-account cap, Binance `RED` rate-limit block, AWS live guard), `QuantFlawAuditor`, and Purged & Embargoed Walk-Forward splits. | **FIXED & IMMUTABLE** *(Sits outside ALPHA)* |
| **Strategy (How to Win)** | `policy_value_net.py` (`AlphaPolicyValueNet`): `D=18` normalized state vector (`AlphaStateTensor`) → `Policy(a|s)` over `[HOLD, ENTER_LONG, ENTER_SHORT, SCALE_OUT, EXIT_FLAT]` + friction-adjusted `Value(s)`. | **ZERO HARDCODED RULES** *(Discovered by ALPHA)* |

---

## 2. Single North-Star Judge & 3-Stage Graduation Curriculum
- **Single Score (`alpha_arena.py`):**
  $$\text{NetCalmar}(g) = \frac{\prod_i (1 + r_i) - 1}{\max(\text{MaxDD}_{\text{comp}}(g),\ 0.01)}$$
- **Pass/Fail Survival Walls:** `N ∈ [15, 120]` trades/fold, `MaxDD <= 10%`, `1.5x` stressed-friction expectancy `> 0`, `QuantFlawAuditor == CLEAN`, sign-safe `>10%` beat across `>=2` consecutive purged folds, paired `t >= 1.50`.
- **Anti-ELO-Farming Zero-Sum ELO:** Valid matches are strictly zero-sum; disqualified Challengers lose ELO (`S=0`) without inflating Champion ELO.
- **4-Stage Sovereign Fleet Commander Graduation Path:**
  1. **Stage 1 (`STAGE_1_FILTER_SIZER` — NOW):** Shadow learner & filter/sizer trained on **10x/12.5x LIVE gold-mine ground truth** + 18D entry-time telemetry from all 4 non-NEON paper bots (`Macro Storm`, `Apex Scalper`, `Stalking Tiger`, `HVN-DOM-Absorption`) + read-only NEON learnings. Zero live capital control.
  2. **Stage 2 (`STAGE_2_AUTONOMOUS_PAPER`):** Unlocked after `ALPHA > Raw Fleet` on unseen OOS folds, `real_telemetry_ge_50`, `>= 200` clean episodes, and `Live-vs-Paper Parity >= 85%`. ALPHA actively commands the 24/7 PC paper fleet (gating entries, sizing risk, benching bleeders).
  3. **Stage 3 (`STAGE_3_EARNED_AWS_LIVE_READY`):** Unlocked only after `>= 100` fresh Stage-2 OOS trades, `PF >= 1.35x`, `MaxDD <= 8%`, `Parity >= 85%`, `QuantFlawAuditor == CLEAN`, and explicit user sign-off. Commands a dedicated `$50` micro-lot AWS live lane (non-NEON first; NEON stays air-gapped as the live cash-flow anchor).
  4. **Stage 4 (`STAGE_4_SOVEREIGN_COMMANDER` — Future Crown):** Unlocked only after ALPHA outperforms NEON on sustained live AWS Net Calmar and receives explicit authorization to command the full fleet.
- **Training Rigor (`policy_value_net.py`, `self_play_gym.py`, `alpha_runtime_worker.py`):**
  - **True AlphaZero Multi-Bar Self-Play Gym (`self_play_gym.py`):** Loads real Binance 1h OHLCV CSVs (`data/binance_*_1h.csv`, tail-sliced to 512 bars, native crypto only), runs bounded lookahead self-play with **DeepMind-style Legal-Action Masking** (Flat `{HOLD, ENTER_LONG, ENTER_SHORT}` vs. In-Position `{HOLD, SCALE_OUT, EXIT_FLAT}`) strictly on the pre-purge train segment, re-anchors on **10x/12.5x LIVE gold-mine ground truth**, and evaluates Champion vs. Challenger deterministically on **100% unseen future OOS bars** (`0.22%` baseline + `0.33%` stressed `1.5x` friction).
  - **Counterfactual `HOLD` Learning:** Losing or fee-killed trades train `Policy(a|s)` toward counterfactual `HOLD (0)` while net-profitable trades reinforce the winning entry action; Value head trains via percentage-point Smooth-L1 loss (`val_s * 100` vs `returns * 100`) so Policy and Value gradients stay balanced.
  - **True Zero-Leakage Purged Walk-Forward:** Challenger weights train strictly on bars `<= folds[0].train_bar_end` (before the purge gap) and are judged exclusively on unseen future OOS folds `folds[0..2]`.
  - **Brain A vs. Brain B Compute Split:** Brain A (`AlphaPolicyValueNet`, ~6K PyTorch params) trains on PC CPU in `< 0.2s` and executes `< 1ms` inference without touching Ollama; Brain B (`qwen3:4b` via Ollama CPU RAM, `2.9 GB`) runs strictly off the execution hot path for `Ask ALPHA` and periodic loss-cluster tagging.

---

## 3. Fleet Replay Buffer & Hybrid AI Provider Limits
- **Anti-GIGO Data Hygiene Invariants (`experience_recorder.py`, `alpha_runtime_worker.py`):**
  - **Pre-L2 Paper Quarantine:** Historical `PAPER` rows logged before the L2 broker cutover (`2026-12-07T18:00Z`) are automatically quarantined as `LEGACY_PAPER (0x)` so optimistic pre-L2 paper fills never poison gradients.
  - **Real Entry-Time 18D Telemetry (`data/alpha_experiences.jsonl`):** `AlphaExperienceRecorder` snapshots the exact live 18D Darwin/microstructure vector at entry decision time `t` (zero exit-time backfill, zero `net_ret_hint` target leakage). Once `>= 60` real 18D episodes exist, ALPHA automatically switches to `PURE_REAL_18D` training (dropping legacy proxy-feature rows), and **Stage 2 / Stage 3 graduation hard-requires `real_telemetry_ge_50`**.
  - **Zero Hardcoded Ghost Rewards:** Unverified quarantine blocks are never assigned fabricated `+0.0020` rewards; counterfactual `GHOST_BLOCKED` records require real forward mark prices (`price(t + horizon)`).
- **Sovereign Live Gold-Mine Authority & Residual Forensics (`alpha_replay_buffer.py`, `alpha_runtime_worker.py`):**
  - **`LIVE = 10x`** Sovereign Ground Truth (**`12.5x`** on LIVE fee-killed wins & `>= 2%` tail live outcomes), **`REALISTIC_PAPER = 1x`** (auxiliary L2 exploration simulator), **`GHOST_BLOCKED = 0.5x`**, **`LEGACY_PAPER = 0x`** (quarantined).
  - Real exchange-settled LIVE trades are **never dropped** during `SOVEREIGN_LIVE_PLUS_REAL_18D` cutover, and post-trade residual forensics (`gross_return_pct`, fee-killed wins, `exit_reason`, hold-duration asymmetry, side asymmetry, symbol winners/bleeders) are exposed in `/api/alpha/state -> live_gold_mine` and `Ask ALPHA` strictly without lookahead leakage into entry `state_vector`.
  - Simultaneous fleet losses in the same `(15m bucket, basket)` collapse into one `MarketEpisodeCluster` with `1/m` weight normalization so one crash counts as one lesson, not 30.
  - Strict `(strategy_archetype, regime_cell, liquidity_tier)` niche isolation.
- **Ollama-First + Gemini VIP-Only Router (`alpha_ai_router.py`):**
  - **Local Ollama (`qwen3:4b`, `PRIMARY_DEFAULT`):** Handles Ask ALPHA default, 24/7 episode tagging (`1` cluster/cycle), and routine cycle updates with zero Gemini quota burn. Configured with `num_gpu=0` (prevents Vulkan0 VRAM crash), `num_ctx=1024`, `keep_alive=60m`, `/no_think`, and single-concurrency lock.
  - **Gemini Free Tier (`gemini-3.5-flash-lite` → `gemini-3.8-flash`, `VIP_CRITICAL_ONLY`):** Strictly reserved for verified Champion promotions (`10m` cooldown), severe `PARITY_DRIFT` alerts (`6h` cooldown), or explicit `Gemini VIP` user queries. Guarded by `5 RPM / 50 RPD` caps, `15s` spacing, and exponential HTTP `429` circuit-breaker backoff (`60s → 180s → 600s`) with automatic failover to Ollama.

---

## 4. Dedicated `#alpha-brain` Dashboard & Verification
- Mounted cleanly as an isolated Blueprint in `webui/app.py` at **`http://localhost:7070/alpha-brain`** (linked in the main terminal topbar):
  - **North-Star Scoreboard & Stage 1→2→3 Strip:** Raw Fleet Net vs. ALPHA Net, Edge Δ, PF, MaxDD.
  - **4 Quadrants:** (1) Learning Curve & ELO Arena, (2) Neural Mastery Parametrics & Provenance Split, (3) ALPHA Direct Messenger & Ask ALPHA, (4) Provider Health & 1-click Run Cycle / Pause / Quarantine / Rollback controls.

```bash
python -m pytest tests/test_alpha_agent.py tests/test_darwin_engine.py -q
python scripts/audit_quant_flaws.py
```
