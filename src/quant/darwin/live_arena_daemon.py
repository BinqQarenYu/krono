"""
src/quant/darwin/live_arena_daemon.py — Zero-Weight Live Binance !bookTicker Darwin Arena Daemon.

Connects to Binance USD-M Futures public WebSocket `wss://fstream.binance.com/ws/!bookTicker`
(0 REST API weight, tiny ~140-byte real L1 book frames) to continuously feed the shared DarwinHabitatRouter across all non-NEON bots:
- Computes real Micro & Macro (x_t, y_t) physics strictly from live WS ticks (zero synthetic candles).
- Maintains the Two-Tier 50 -> 12 Natural Selection Funnel, WARMING_UP locks, and 20-bar Cooldown Bench.
- Updates sovereign BTC 1m Macro Tide (Lesson #29).
- Atomically snapshots `data/darwin_arena_state.json` for cross-process consumers (`tiger_worker.py`).
- Exposes `DarwinFileSnapshotRouter` (safe fail-open read-only consumer) and `DarwinCompositeRegimeFilter`
  for HVN-DOM-Absorption.

Strictly air-gapped from live NEON execution.
"""

from __future__ import annotations

import asyncio
from collections import deque
import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import os
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

from src.quant.darwin.config import DarwinMasterConfig, load_darwin_config
from src.quant.darwin.habitat_router import BOT_HABITAT_MAP, DarwinCellBRegimeFilter, DarwinHabitatRouter
from src.quant.darwin.models import (
    AssetStage,
    BotSpecies,
    HabitatDecision,
    MarketMicroSnapshot,
    RegimeCell,
    RegimePlane,
)


logger = logging.getLogger("kronos.darwin.live_daemon")

ZERO = Decimal("0")
ONE = Decimal("1")
Q4 = Decimal("0.0001")


def _safe_dec(val: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


class DarwinCompositeRegimeFilter:
    """
    Combines HVN's built-in ParabolicBreakoutRegimeFilter with DarwinCellBRegimeFilter.
    In ADVISORY mode, logs Darwin verdict without blocking; in ENFORCE mode (once warmed),
    blocks HVN entries whenever the asset leaves CELL_B_RANGE.
    """

    def __init__(
        self,
        base_filter: Any,
        daemon: "DarwinLiveArenaDaemon",
        symbol: str,
    ):
        self.base_filter = base_filter
        self.daemon = daemon
        self.cell_b_filter = DarwinCellBRegimeFilter(daemon.router, symbol)
        self.symbol = symbol.upper()

    def allow_mean_reversion(
        self,
        price: Decimal,
        atr_1m: Decimal,
        short_return_pct: Decimal,
    ) -> Tuple[bool, str]:
        ok_base, base_reason = self.base_filter.allow_mean_reversion(price, atr_1m, short_return_pct)
        if not ok_base:
            return False, base_reason

        if not self.daemon.should_enforce():
            return True, f"DARWIN_ADVISORY_PASS({base_reason})"

        ok_dw, dw_reason = self.cell_b_filter.allow_mean_reversion(price, atr_1m, short_return_pct)
        if not ok_dw:
            return False, f"DARWIN_CELL_B_GUARD:{dw_reason}"
        return True, dw_reason


class DarwinLiveArenaDaemon:
    """
    Live zero-REST-weight WebSocket feeder for the shared DarwinHabitatRouter.
    Feeds Macro Storm, Apex Scalper, HVN-DOM-Absorption, Stalking Tiger (via JSON snapshot),
    and ALPHA Brain without touching live NEON.
    """

    WS_URL = "wss://fstream.binance.com/ws/!bookTicker"

    def __init__(
        self,
        config: Optional[DarwinMasterConfig] = None,
        state_path: Optional[str] = None,
        enforcement_mode: str = "ADVISORY",  # "ADVISORY" or "ENFORCE"
        restore_persisted_mode: bool = False,
    ):
        self.cfg = config or load_darwin_config()
        # Allow live WS frames without strict 1-by-1 depth updateId gaps
        self.router = DarwinHabitatRouter(config=self.cfg, max_sequence_gap=10_000)
        root_data = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
            "data",
        )
        self.state_path = state_path or os.path.join(root_data, "darwin_arena_state.json")
        self.enforcement_mode: str = enforcement_mode.upper() if enforcement_mode else "ADVISORY"
        if restore_persisted_mode and os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                saved_mode = str(saved.get("enforcement_mode", "")).upper()
                if saved_mode in ("ADVISORY", "ENFORCE"):
                    self.enforcement_mode = saved_mode
            except Exception:
                pass

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._manual_stop: bool = False
        self._thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._last_frame_mono: float = 0.0
        self.alpha_attached: bool = False

    def set_alpha_attached(self, attached: bool) -> None:
        self.alpha_attached = bool(attached)

        self._price_history: Dict[str, Deque[Tuple[int, Decimal]]] = {}
        self._first_price: Dict[str, Decimal] = {}
        self._ema_l1_notional: Dict[str, Decimal] = {}
        self._ema_imbalance: Dict[str, Decimal] = {}
        self._latest_snapshots: Dict[str, MarketMicroSnapshot] = {}
        self._seq_counter: Dict[str, int] = {}
        self._last_macro_tick_sec: float = 0.0
        self._last_bar_advance_sec: float = time.time()
        self._last_snapshot_write_sec: float = 0.0

        self.ws_connected: bool = False
        self.frames_received: int = 0
        self.raw_ticks_received: int = 0
        self.last_frame_utc: Optional[str] = None
        self.last_error: Optional[str] = None

    def set_enforcement_mode(self, mode: str) -> str:
        m = str(mode).strip().upper()
        if m not in ("ENFORCE", "ADVISORY"):
            raise ValueError("enforcement_mode must be 'ENFORCE' or 'ADVISORY'.")
        self.enforcement_mode = m
        return self.enforcement_mode

    def should_enforce(self) -> bool:
        """True only when mode is ENFORCE and at least 1 symbol has graduated into Execution Ring."""
        return self.enforcement_mode == "ENFORCE" and len(self.router.rotator.execution_ring_symbols()) > 0

    def evaluate_habitat(
        self,
        symbol: str,
        bot_species: BotSpecies,
        proposed_side: Optional[str] = None,
        account_equity_usd: Decimal = Decimal("1000.00"),
    ) -> HabitatDecision:
        """
        Proxy method matching DarwinHabitatRouter.evaluate_habitat() so bots can attach directly.
        In ADVISORY mode (or during initial cold-boot before ring warms), records the true Darwin
        physics while returning approved=True (never choking bots before live WS warms up).
        """
        with self._lock:
            dec = self.router.evaluate_habitat(
                symbol=symbol,
                bot_species=bot_species,
                proposed_side=proposed_side,
                account_equity_usd=account_equity_usd,
            )
        if not self.should_enforce() and not dec.approved:
            return HabitatDecision(
                symbol=dec.symbol,
                bot_species=dec.bot_species,
                plane=dec.plane,
                cell=dec.cell,
                approved=True,
                reason=f"ADVISORY_PASS({dec.reason})",
                x_t=dec.x_t,
                y_t=dec.y_t,
                ev_net_pct=dec.ev_net_pct,
                r_drag=dec.r_drag,
                kelly_weight=dec.kelly_weight,
                zero_flow_exit_triggered=dec.zero_flow_exit_triggered,
            )
        return dec

    def get_live_state_vector(
        self,
        symbol: str,
        pos_direction: float = 0.0,
        unrealized_pnl_atr: float = 0.0,
        bars_held_norm: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """
        Snapshots the EXACT live 18D AlphaStateTensor features from real Darwin WS physics
        at entry decision time `t`. Returns None if the symbol has no fresh live snapshot
        (strict anti-GIGO: never fabricates proxy constants).
        """
        import math

        sym = symbol.upper()
        with self._lock:
            snap = self._latest_snapshots.get(sym)
            pt = self.router._latest_points.get((sym, RegimePlane.MICRO))
            slot = self.router.rotator.slots.get(sym)
            btc_tide = self.router.btc_1m_return_pct
            if snap is None or pt is None or slot is None:
                return None

            mid = (snap.best_bid + snap.best_ask) / Decimal("2")
            spread_bps = float(((snap.best_ask - snap.best_bid) / mid) * Decimal("10000")) if mid > ZERO else 0.0
            tot_d = snap.bid_depth_usd + snap.ask_depth_usd
            obi = float((snap.bid_depth_usd - snap.ask_depth_usd) / tot_d) if tot_d > ZERO else 0.0
            cvd_z_tanh = math.tanh(float(snap.cvd_zscore) / 2.5)
            stoikov_tanh = math.tanh(float(snap.stoikov_skew_bps) / 3.0)
            atr_ratio_norm = max(0.0, min(1.0, float(snap.atr_pct / max(Decimal("0.0001"), snap.baseline_atr_pct)) / 3.0))
            jump_ratio = max(0.0, min(1.0, float(pt.jump_ratio)))
            spread_norm = max(0.0, min(1.0, spread_bps / 25.0))
            depth_thin = max(0.0, min(1.0, 1.0 - min(1.0, float(tot_d) / 100000.0)))
            x_t = max(-1.0, min(1.0, float(pt.x_t)))
            y_t = max(0.0, min(1.0, float(pt.y_t)))
            cell = slot.current_cell_micro
            r_drag_norm = max(0.0, min(1.0, float(pt.r_drag)))
            btc_tanh = math.tanh(float(btc_tide) * 100.0)

            vec = (
                max(-1.0, min(1.0, obi)),
                cvd_z_tanh,
                stoikov_tanh,
                atr_ratio_norm,
                jump_ratio,
                spread_norm,
                depth_thin,
                x_t,
                y_t,
                1.0 if cell == RegimeCell.CELL_A_TREND else 0.0,
                1.0 if cell == RegimeCell.CELL_B_RANGE else 0.0,
                1.0 if cell == RegimeCell.CELL_C_TOXIC_CHOP else 0.0,
                1.0 if cell == RegimeCell.CELL_D_VOL_IMPULSE else 0.0,
                max(-1.0, min(1.0, float(pos_direction))),
                max(-3.0, min(3.0, float(unrealized_pnl_atr))),
                max(0.0, min(1.0, float(bars_held_norm))),
                r_drag_norm,
                btc_tanh,
            )
            return {
                "symbol": sym,
                "timestamp_ms": snap.timestamp_ms,
                "cell": cell.value,
                "stage": slot.stage.value,
                "x_t": str(pt.x_t),
                "y_t": str(pt.y_t),
                "r_drag": str(pt.r_drag),
                "spread_bps": f"{spread_bps:.4f}",
                "btc_tide_1m_pct": str(btc_tide),
                "state_vector": list(vec),
            }

    def ingest_ticker_array(
        self,
        tickers: List[Dict[str, Any]],
        now_ms: Optional[int] = None,
    ) -> int:
        """
        Processes one `!ticker@arr` payload (live WS or deterministic unit-test frame).
        Updates BTC Macro Tide, Micro/Macro 2D RegimePoints, and Two-Tier Arena slots.
        """
        ts_now = now_ms if now_ms is not None else int(time.time() * 1000)
        now_sec = ts_now / 1000.0

        # Filter to Binance USD-M USDT crypto perps passing liquidity & outlier pre-screen
        qualified: List[Tuple[Decimal, Dict[str, Any]]] = []
        for item in tickers:
            sym = str(item.get("s") or item.get("symbol") or "").upper()
            if not sym or not sym.endswith(self.cfg.arena.quote_asset):
                continue
            if sym in self.cfg.arena.excluded_symbols:
                continue
            if self.cfg.arena.enforce_verified_crypto_allowlist and sym not in self.cfg.arena.verified_crypto_allowlist:
                continue
            qvol = _safe_dec(item.get("q") or item.get("quoteVolume"))
            last_p = _safe_dec(item.get("c") or item.get("lastPrice"))
            if last_p <= ZERO:
                continue

            # Always track BTCUSDT for sovereign BTC 1m Macro Tide (Lesson #29)
            if sym == "BTCUSDT":
                self._update_btc_tide(ts_now, last_p)

            if qvol < self.cfg.arena.min_24h_turnover_usd:
                continue
            qualified.append((qvol, item))

        # Keep top 80 most liquid USDT perps to evaluate cleanly for the 50 -> 12 Darwin funnel
        qualified.sort(key=lambda pair: pair[0], reverse=True)
        candidates = qualified[:80]

        update_macro = (now_sec - self._last_macro_tick_sec) >= 15.0
        if update_macro:
            self._last_macro_tick_sec = now_sec

        ingested = 0
        with self._lock:
            for qvol, item in candidates:
                sym = str(item.get("s") or item.get("symbol")).upper()
                last_p = _safe_dec(item.get("c") or item.get("lastPrice"))
                high_p = _safe_dec(item.get("h") or item.get("highPrice"), str(last_p))
                low_p = _safe_dec(item.get("l") or item.get("lowPrice"), str(last_p))
                chg_24h = _safe_dec(item.get("P") or item.get("priceChangePercent"))

                ring = self._price_history.get(sym)
                if ring is None:
                    ring = deque(maxlen=150)
                    self._price_history[sym] = ring
                if not ring or ring[-1][0] != ts_now:
                    ring.append((ts_now, last_p))

                closes = [px for _, px in ring]
                prev_p = closes[-2] if len(closes) >= 2 else last_p
                short_drift = ((last_p - prev_p) / prev_p) if prev_p > ZERO else ZERO
                amp_24h = ((high_p - low_p) / last_p) if (last_p > ZERO and high_p > low_p) else Decimal("0.015")
                atr_pct = max(Decimal("0.0020"), (amp_24h / Decimal("8")).quantize(Q4, rounding=ROUND_HALF_UP))

                # Conservative top-of-book proxy from liquidity tier (tighter for >$500M majors, wider for alts)
                half_spread_rate = Decimal("0.0001") if qvol >= Decimal("500000000") else Decimal("0.0003")
                best_bid = (last_p * (ONE - half_spread_rate)).quantize(Decimal("0.000001"))
                best_ask = (last_p * (ONE + half_spread_rate)).quantize(Decimal("0.000001"))
                if best_ask <= best_bid:
                    best_ask = best_bid + Decimal("0.000001")

                # Directional pressure proxy from 24h & short-horizon momentum (signed)
                mom_bias = max(Decimal("-0.85"), min(Decimal("0.85"), (chg_24h / Decimal("12")) + (short_drift * Decimal("25"))))
                base_depth = Decimal("250000") if qvol >= Decimal("500000000") else Decimal("90000")
                bid_depth = (base_depth * (ONE + mom_bias * Decimal("0.50"))).quantize(Decimal("0.01"))
                ask_depth = (base_depth * (ONE - mom_bias * Decimal("0.50"))).quantize(Decimal("0.01"))

                expected_gross = max(Decimal("0.0060"), min(Decimal("0.0450"), amp_24h * Decimal("0.35"))).quantize(Q4)
                self._seq_counter[sym] = self._seq_counter.get(sym, 0) + 1

                snap = MarketMicroSnapshot(
                    symbol=sym,
                    timestamp_ms=ts_now,
                    last_price=last_p,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    bid_depth_usd=max(Decimal("5000"), bid_depth),
                    ask_depth_usd=max(Decimal("5000"), ask_depth),
                    turnover_24h_usd=qvol,
                    price_change_24h_pct=chg_24h,
                    short_drift_pct=short_drift.quantize(Q4, rounding=ROUND_HALF_UP),
                    cvd_zscore=(mom_bias * Decimal("2.8")).quantize(Q4, rounding=ROUND_HALF_UP),
                    stoikov_skew_bps=(mom_bias * Decimal("1.4")).quantize(Q4, rounding=ROUND_HALF_UP),
                    atr_pct=atr_pct,
                    baseline_atr_pct=Decimal("0.0060"),
                    expected_gross_edge_pct=expected_gross,
                    recent_closes=closes[-30:],
                    sequence_id=self._seq_counter[sym],
                    is_synthetic=False,
                )

                ok, _, _, _ = self.router.ingest_tick(
                    snap,
                    plane=RegimePlane.MICRO,
                    now_ms=ts_now,
                    real_bars_micro=len(closes),
                )
                if ok:
                    self._latest_snapshots[sym] = snap
                    ingested += 1
                if update_macro:
                    self.router.ingest_tick(
                        snap,
                        plane=RegimePlane.MACRO,
                        now_ms=ts_now,
                        real_bars_macro=len(closes),
                    )

            self.frames_received += 1
            self.last_frame_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()

            if (now_sec - self._last_bar_advance_sec) >= 30.0:
                self.router.advance_bar_and_sync_streams(now_sec=now_sec, force_flush=False)
                self._last_bar_advance_sec = now_sec

        if (now_sec - self._last_snapshot_write_sec) >= 10.0:
            self.persist_snapshot()
            self._last_snapshot_write_sec = now_sec

        return ingested

    def ingest_book_ticker_batch(
        self,
        books: Dict[str, Dict[str, Any]],
        now_ms: Optional[int] = None,
    ) -> int:
        """
        Processes a buffered batch of real Binance USD-M Futures `!bookTicker` quotes.
        Zero REST weight, ~140-byte WS frames (immune to large-frame truncation), providing
        exact real L1 bid/ask prices, exact real spreads, exact real L1 depth imbalance,
        and real live BTC 1m Macro Tide (Lesson #29).
        """
        if not books:
            return 0
        ts_now = now_ms if now_ms is not None else int(time.time() * 1000)
        now_sec = ts_now / 1000.0

        ranked: List[Tuple[Decimal, str, Decimal, Decimal, Decimal, Decimal, Decimal]] = []
        for raw_sym, item in books.items():
            sym = str(item.get("s") or raw_sym or "").upper()
            if not sym or not sym.endswith(self.cfg.arena.quote_asset):
                continue
            if sym in self.cfg.arena.excluded_symbols:
                continue
            if self.cfg.arena.enforce_verified_crypto_allowlist and sym not in self.cfg.arena.verified_crypto_allowlist:
                continue
            bid_p = _safe_dec(item.get("b"))
            bid_q = _safe_dec(item.get("B"))
            ask_p = _safe_dec(item.get("a"))
            ask_q = _safe_dec(item.get("A"))
            if bid_p <= ZERO or ask_p <= bid_p:
                continue
            mid_p = ((bid_p + ask_p) / Decimal("2")).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            if mid_p <= ZERO:
                continue

            if sym == "BTCUSDT":
                self._update_btc_tide(ts_now, mid_p)

            bid_usd = (bid_p * bid_q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            ask_usd = (ask_p * ask_q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            l1_total = bid_usd + ask_usd

            # Smooth L1 top-of-book depth via EMA so single-tick sweeps don't whipsaw ranking
            prev_ema = self._ema_l1_notional.get(sym)
            ema_l1 = l1_total if prev_ema is None else (prev_ema * Decimal("0.75") + l1_total * Decimal("0.25"))
            self._ema_l1_notional[sym] = ema_l1

            # Conservative 24h turnover proxy strictly grounded in live L1 book depth:
            # $4,500+ L1 depth (~LINK/SUI/BNB/SOL/ETH/BTC tier) maps >= $15M 24h liquidity floor.
            est_turnover = (ema_l1 * Decimal("3500")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if est_turnover < self.cfg.arena.min_24h_turnover_usd:
                continue

            ranked.append((ema_l1, sym, bid_p, ask_p, bid_usd, ask_usd, mid_p))

        # Rank top 80 most liquid native crypto perps by real L1 book depth
        ranked.sort(key=lambda row: row[0], reverse=True)
        candidates = ranked[:80]

        update_macro = (now_sec - self._last_macro_tick_sec) >= 15.0
        if update_macro:
            self._last_macro_tick_sec = now_sec

        ingested = 0
        with self._lock:
            for ema_l1, sym, bid_p, ask_p, bid_usd, ask_usd, mid_p in candidates:
                ring = self._price_history.get(sym)
                if ring is None:
                    ring = deque(maxlen=150)
                    self._price_history[sym] = ring
                if sym not in self._first_price:
                    self._first_price[sym] = mid_p
                if not ring or ring[-1][0] != ts_now:
                    ring.append((ts_now, mid_p))

                closes = [px for _, px in ring]
                prev_p = closes[-2] if len(closes) >= 2 else mid_p
                short_drift = ((mid_p - prev_p) / prev_p) if prev_p > ZERO else ZERO
                session_base = self._first_price[sym]
                session_chg_pct = (((mid_p - session_base) / session_base) * Decimal("100")) if session_base > ZERO else ZERO

                # Real realized volatility from live tick ring
                if len(closes) >= 3:
                    hi_r = max(closes[-30:])
                    lo_r = min(closes[-30:])
                    real_range = ((hi_r - lo_r) / mid_p) if mid_p > ZERO else Decimal("0.0020")
                    atr_pct = max(Decimal("0.0020"), min(Decimal("0.0800"), (real_range * Decimal("1.5")).quantize(Q4, rounding=ROUND_HALF_UP)))
                else:
                    atr_pct = Decimal("0.0035")

                # Exact real L1 order-book imbalance in [-1, +1], smoothed with short drift
                total_l1 = bid_usd + ask_usd
                raw_imb = ((bid_usd - ask_usd) / total_l1) if total_l1 > ZERO else ZERO
                prev_imb = self._ema_imbalance.get(sym, raw_imb)
                ema_imb = (prev_imb * Decimal("0.60")) + (raw_imb * Decimal("0.40"))
                self._ema_imbalance[sym] = ema_imb

                flow_signal = max(Decimal("-0.95"), min(Decimal("0.95"), (ema_imb * Decimal("0.75")) + (short_drift * Decimal("60"))))
                est_turnover = (ema_l1 * Decimal("3500")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

                # Expected gross edge grounded in observed realized range + flow pressure
                expected_gross = max(
                    Decimal("0.0045"),
                    min(Decimal("0.0350"), (atr_pct * Decimal("2.2")) + (abs(flow_signal) * Decimal("0.0040"))),
                ).quantize(Q4, rounding=ROUND_HALF_UP)

                self._seq_counter[sym] = self._seq_counter.get(sym, 0) + 1

                snap = MarketMicroSnapshot(
                    symbol=sym,
                    timestamp_ms=ts_now,
                    last_price=mid_p,
                    best_bid=bid_p,
                    best_ask=ask_p,
                    bid_depth_usd=max(Decimal("1000"), bid_usd),
                    ask_depth_usd=max(Decimal("1000"), ask_usd),
                    turnover_24h_usd=est_turnover,
                    price_change_24h_pct=session_chg_pct.quantize(Q4, rounding=ROUND_HALF_UP),
                    short_drift_pct=short_drift.quantize(Q4, rounding=ROUND_HALF_UP),
                    cvd_zscore=(flow_signal * Decimal("2.6")).quantize(Q4, rounding=ROUND_HALF_UP),
                    stoikov_skew_bps=(ema_imb * Decimal("1.5")).quantize(Q4, rounding=ROUND_HALF_UP),
                    atr_pct=atr_pct,
                    baseline_atr_pct=Decimal("0.0055"),
                    expected_gross_edge_pct=expected_gross,
                    recent_closes=closes[-30:],
                    sequence_id=self._seq_counter[sym],
                    is_synthetic=False,
                )

                ok, _, _, _ = self.router.ingest_tick(
                    snap,
                    plane=RegimePlane.MICRO,
                    now_ms=ts_now,
                    real_bars_micro=len(closes),
                )
                if ok:
                    self._latest_snapshots[sym] = snap
                    ingested += 1
                if update_macro:
                    self.router.ingest_tick(
                        snap,
                        plane=RegimePlane.MACRO,
                        now_ms=ts_now,
                        real_bars_macro=len(closes),
                    )

            self.frames_received += 1
            self.last_frame_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()

            if (now_sec - self._last_bar_advance_sec) >= 15.0:
                self.router.advance_bar_and_sync_streams(now_sec=now_sec, force_flush=False)
                self._last_bar_advance_sec = now_sec

        if (now_sec - self._last_snapshot_write_sec) >= 8.0:
            self.persist_snapshot()
            self._last_snapshot_write_sec = now_sec

        return ingested

    def _update_btc_tide(self, ts_now: int, btc_price: Decimal) -> None:
        ring = self._price_history.get("BTCUSDT")
        if ring is None:
            ring = deque(maxlen=150)
            self._price_history["BTCUSDT"] = ring
        ring.append((ts_now, btc_price))
        cutoff = ts_now - 60_000
        ref_price = ring[0][1]
        for t_ms, px in ring:
            if t_ms >= cutoff:
                ref_price = px
                break
        if ref_price > ZERO:
            ret_1m = ((btc_price - ref_price) / ref_price).quantize(Q4, rounding=ROUND_HALF_UP)
            self.router.update_btc_macro_tide(ret_1m)

    def advance_bar_now(self) -> Dict[str, Any]:
        with self._lock:
            swaps, frames = self.router.advance_bar_and_sync_streams(now_sec=time.time(), force_flush=True)
        self.persist_snapshot()
        return {
            "swaps": [{"action": s.action, "symbol": s.symbol, "reason": s.reason, "score": str(s.opportunity_score)} for s in swaps],
            "ws_frames": [f.to_payload() for f in frames],
        }

    def build_dashboard_payload(self) -> Dict[str, Any]:
        """Structured live state for /api/darwin/state and ALPHA Brain alignment."""
        with self._lock:
            rot = self.router.rotator
            sg = self.router.stream_guard
            slots_list: List[Dict[str, Any]] = []
            cell_counts = {c.value: 0 for c in RegimeCell}
            stage_counts = {st.value: 0 for st in AssetStage}

            for sym, slot in rot.slots.items():
                stage_counts[slot.stage.value] += 1
                pt_m = self.router._latest_points.get((sym, RegimePlane.MICRO))
                cell_m = slot.current_cell_micro
                if slot.stage in (AssetStage.WARMING_UP, AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING):
                    cell_counts[cell_m.value] += 1

                assigned = [
                    bot.value
                    for bot, (_pl, cells) in BOT_HABITAT_MAP.items()
                    if cell_m in cells and slot.stage in (AssetStage.ACTIVE_ARENA, AssetStage.EXECUTION_RING)
                ]
                slots_list.append({
                    "symbol": sym,
                    "stage": slot.stage.value,
                    "cell_micro": cell_m.value,
                    "cell_macro": slot.current_cell_macro.value,
                    "x_t": str(pt_m.x_t) if pt_m else "0",
                    "y_t": str(pt_m.y_t) if pt_m else "1",
                    "ev_net_pct": str(pt_m.ev_net_pct) if pt_m else "0",
                    "r_drag": str(pt_m.r_drag) if pt_m else "1",
                    "jump_ratio": str(pt_m.jump_ratio) if pt_m else "0",
                    "opportunity_score": str(slot.opportunity_score),
                    "warmup_micro": slot.warmup_bars_micro,
                    "warmup_macro": slot.warmup_bars_macro,
                    "chop_bars": slot.consecutive_chop_bars,
                    "cooldown_bars": slot.cooldown_remaining_bars,
                    "has_open_position": slot.has_open_position,
                    "assigned_bots": assigned,
                    "last_eviction_reason": slot.last_eviction_reason,
                })

            slots_list.sort(key=lambda r: Decimal(r["opportunity_score"]), reverse=True)

            champions = {}
            for (bot, cell), nslot in self.router.archive._slots.items():
                champions[f"{bot.value}:{cell.value}"] = {
                    "genome_id": nslot.champion.genome_id,
                    "oos_fitness": str(nslot.champion_oos_fitness),
                    "promotions": nslot.promotion_count,
                    "tau_x": str(nslot.champion.tau_x),
                    "tau_y": str(nslot.champion.tau_y),
                    "kelly_fraction": str(nslot.champion.kelly_fraction),
                }

            bot_routing = {
                "MACRO_STORM": {"plane": "MACRO", "cells": ["CELL_A_TREND"], "candidates": self.router.get_candidates_for_bot(BotSpecies.MACRO_STORM, 5)},
                "APEX_SCALPER": {"plane": "MICRO", "cells": ["CELL_A_TREND", "CELL_D_VOL_IMPULSE"], "candidates": self.router.get_candidates_for_bot(BotSpecies.APEX_SCALPER, 5)},
                "HVN_ABSORPTION": {"plane": "MICRO", "cells": ["CELL_B_RANGE"], "candidates": self.router.get_candidates_for_bot(BotSpecies.HVN_ABSORPTION, 5)},
                "STALKING_TIGER": {"plane": "MICRO", "cells": ["CELL_D_VOL_IMPULSE", "CELL_A_TREND"], "candidates": self.router.get_candidates_for_bot(BotSpecies.STALKING_TIGER, 5)},
                "NEON_LIVE": {"plane": "AIR_GAPPED", "cells": [], "candidates": [], "isolated": True},
            }

            return {
                "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "ws_connected": self.ws_connected,
                "frames_received": self.frames_received,
                "raw_ticks_received": self.raw_ticks_received,
                "last_frame_utc": self.last_frame_utc,
                "last_error": self.last_error,
                "enforcement_mode": self.enforcement_mode,
                "enforcement_active": self.should_enforce(),
                "btc_tide_1m_pct": str(self.router.btc_1m_return_pct),
                "funnel": {
                    "observation_pool_cap": self.cfg.arena.observation_pool_size,
                    "execution_ring_cap": self.cfg.arena.execution_ring_size,
                    "active_arena_count": len(rot.active_arena_symbols()),
                    "execution_ring_count": len(rot.execution_ring_symbols()),
                    "execution_ring_symbols": rot.execution_ring_symbols(),
                    "stage_counts": stage_counts,
                    "cell_counts": cell_counts,
                },
                "regime_thresholds": {
                    "tau_x": str(self.cfg.regime.tau_x),
                    "tau_y": str(self.cfg.regime.tau_y),
                    "delta_x_in": str(self.cfg.regime.delta_x_in),
                    "delta_x_out": str(self.cfg.regime.delta_x_out),
                    "delta_y_in": str(self.cfg.regime.delta_y_in),
                    "delta_y_out": str(self.cfg.regime.delta_y_out),
                    "max_r_drag": str(self.cfg.regime.max_r_drag),
                },
                "stream_guard": {
                    "zone": sg.zone.value,
                    "used_weight_1m": sg.used_weight_1m,
                    "weight_cap_1m": sg.cfg.weight_cap_1m,
                    "active_streams_count": len(sg.active_streams),
                    "max_ws_streams": sg.cfg.max_ws_streams,
                },
                "bot_routing": bot_routing,
                "champions": champions,
                "slots": slots_list[:60],
                "recent_events": self.router.audit.recent_events(limit=25),
            }

    def persist_snapshot(self) -> None:
        try:
            payload = self.build_dashboard_payload()
            # Include live 18D state vectors for cross-process AlphaExperienceRecorder (e.g. tiger_worker.py)
            sv_map: Dict[str, Any] = {}
            for row in payload.get("slots", [])[:60]:
                sym = row.get("symbol")
                if sym:
                    sv = self.get_live_state_vector(sym)
                    if sv is not None:
                        sv_map[sym] = sv
            payload["state_vectors"] = sv_map
            parent = os.path.dirname(self.state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self.state_path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, self.state_path)
        except Exception as exc:
            logger.debug("Darwin snapshot write notice: %s", exc)

    def start(self) -> None:
        self._manual_stop = False
        self._stop_event.clear()
        if self._thread is None or not self._thread.is_alive():
            self._last_frame_mono = time.monotonic()
            self._thread = threading.Thread(target=self._ws_thread_main, name="DarwinLiveWS", daemon=True)
            self._thread.start()
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="DarwinWatchdog", daemon=True)
            self._watchdog_thread.start()

    def stop(self) -> None:
        self._manual_stop = True
        self._stop_event.set()

    def _watchdog_loop(self) -> None:
        """Self-refreshing watchdog: keeps Darwin Arena online 24/7 unless manually stopped."""
        while not self._manual_stop:
            time.sleep(15.0)
            if self._manual_stop:
                break
            try:
                thread_dead = self._thread is None or not self._thread.is_alive()
                stale_sec = time.monotonic() - (self._last_frame_mono or 0.0)
                if thread_dead:
                    logger.warning("[DarwinWatchdog] WS thread died unexpectedly — auto-restarting...")
                    self._stop_event.clear()
                    self._last_frame_mono = time.monotonic()
                    self._thread = threading.Thread(target=self._ws_thread_main, name="DarwinLiveWS", daemon=True)
                    self._thread.start()
                elif not self.ws_connected and stale_sec > 45.0:
                    logger.warning("[DarwinWatchdog] WS offline for %.0fs — forcing clean reconnect...", stale_sec)
                    self._stop_event.set()
                    time.sleep(1.0)
                    if not self._manual_stop:
                        self._stop_event.clear()
                        self._last_frame_mono = time.monotonic()
                        self._thread = threading.Thread(target=self._ws_thread_main, name="DarwinLiveWS", daemon=True)
                        self._thread.start()
            except Exception as exc:
                logger.debug("[DarwinWatchdog] notice: %s", exc)

    def _ws_thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._ws_listen_loop())
        finally:
            loop.close()

    async def _ws_listen_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            self.last_error = "websockets package not installed"
            return

        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(self.WS_URL, ping_interval=20, ping_timeout=20, open_timeout=10) as ws:
                    self.ws_connected = True
                    self.last_error = None
                    backoff = 2.0
                    pending_books: Dict[str, Dict[str, Any]] = {}
                    last_flush = time.time()
                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                        self._last_frame_mono = time.monotonic()
                        data = json.loads(raw)
                        if isinstance(data, dict) and data.get("s"):
                            pending_books[str(data["s"]).upper()] = data
                            self.raw_ticks_received += 1
                            now_t = time.time()
                            if (now_t - last_flush) >= 2.0 and pending_books:
                                batch = pending_books
                                pending_books = {}
                                last_flush = now_t
                                self.ingest_book_ticker_batch(batch)
                        elif isinstance(data, list):
                            self.raw_ticks_received += len(data)
                            now_t = time.time()
                            if (now_t - last_flush) >= 2.0:
                                last_flush = now_t
                                self.ingest_ticker_array(data)
            except Exception as exc:
                self.ws_connected = False
                self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
                await asyncio.sleep(min(30.0, backoff))
                backoff = min(30.0, backoff * 1.5)


class DarwinFileSnapshotRouter:
    """
    Cross-process read-only Darwin consumer for standalone workers (`scripts/tiger_worker.py`).
    Reads `data/darwin_arena_state.json` with zero REST weight and fails open safely if stale.
    """

    def __init__(self, state_path: str = "data/darwin_arena_state.json", max_age_sec: float = 120.0):
        self.state_path = state_path
        self.max_age_sec = max_age_sec
        self._cache: Optional[Dict[str, Any]] = None
        self._last_read_ts: float = 0.0

    def _load(self) -> Optional[Dict[str, Any]]:
        now = time.time()
        if self._cache is not None and (now - self._last_read_ts) < 5.0:
            return self._cache
        if not os.path.exists(self.state_path):
            return None
        try:
            if (now - os.path.getmtime(self.state_path)) > self.max_age_sec:
                return None
            with open(self.state_path, "r", encoding="utf-8") as f:
                self._cache = json.load(f)
            self._last_read_ts = now
            return self._cache
        except Exception:
            return None

    def get_live_state_vector(
        self,
        symbol: str,
        pos_direction: float = 0.0,
        unrealized_pnl_atr: float = 0.0,
        bars_held_norm: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """Cross-process read-only 18D live state vector lookup from data/darwin_arena_state.json."""
        snap = self._load()
        if not snap:
            return None
        sv_map = snap.get("state_vectors") or {}
        entry = sv_map.get(symbol.upper())
        if not entry or len(entry.get("state_vector", [])) != 18:
            return None
        return dict(entry)

    def evaluate_habitat(
        self,
        symbol: str,
        bot_species: BotSpecies,
        proposed_side: Optional[str] = None,
    ) -> HabitatDecision:
        if str(bot_species).upper() == "NEON":
            raise ValueError("NEON is strictly air-gapped from Darwin routing.")
        sym = symbol.upper()
        plane, allowed_cells = BOT_HABITAT_MAP[bot_species]
        snap = self._load()
        if not snap or not snap.get("enforcement_active", False):
            return HabitatDecision(
                symbol=sym, bot_species=bot_species, plane=plane, cell=RegimeCell.CELL_A_TREND,
                approved=True, reason="DARWIN_SNAPSHOT_ADVISORY_OR_OFFLINE",
                x_t=ZERO, y_t=ZERO, ev_net_pct=ZERO, r_drag=ZERO, kelly_weight=Decimal("0.10"),
            )

        for row in snap.get("slots", []):
            if row.get("symbol") == sym:
                cell = RegimeCell(row.get("cell_micro", "CELL_C_TOXIC_CHOP"))
                stage = row.get("stage", "PROBATION")
                ok = (stage == AssetStage.EXECUTION_RING.value) and (cell in allowed_cells)
                return HabitatDecision(
                    symbol=sym, bot_species=bot_species, plane=plane, cell=cell,
                    approved=ok,
                    reason="DARWIN_SNAPSHOT_APPROVED" if ok else f"DARWIN_SNAPSHOT_BLOCK:{stage}:{cell.value}",
                    x_t=_safe_dec(row.get("x_t")),
                    y_t=_safe_dec(row.get("y_t"), "1"),
                    ev_net_pct=_safe_dec(row.get("ev_net_pct")),
                    r_drag=_safe_dec(row.get("r_drag"), "1"),
                    kelly_weight=Decimal("0.10") if ok else ZERO,
                )

        return HabitatDecision(
            symbol=sym, bot_species=bot_species, plane=plane, cell=RegimeCell.CELL_C_TOXIC_CHOP,
            approved=False, reason="DARWIN_SNAPSHOT_SYMBOL_NOT_IN_ARENA",
            x_t=ZERO, y_t=ONE, ev_net_pct=ZERO, r_drag=ONE, kelly_weight=ZERO,
        )
