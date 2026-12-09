"""
src/quant/alpha/self_play_gym.py — True AlphaZero Multi-Bar Historical Self-Play Trading Gym.

Bridges the gap from 1-step offline behavioral cloning to genuine AlphaZero multi-step
decision discovery on 100% REAL Binance historical OHLCV bars (`data/binance_*_1h.csv`):
  1. Zero Synthetic Data (Lesson #55): Loads real Binance OHLCV CSVs, tail-sliced to 512 bars (AGENTS.md #2).
  2. Strict Zero Lookahead: Bar-t 18D AlphaStateTensor uses ONLY bars <= t; orders execute at bar t+1 open
     with pessimistic adverse slippage + Binance VIP0 fees (0.22% roundtrip baseline, 0.33% stressed).
  3. Strict Chronological Purged Split: Self-play search & training occur strictly on `bars[warmup : split_idx]`,
     followed by a `purge_bars=6` embargo gap; Champion vs. Challenger play head-to-head purely via neural
     inference on 100% UNSEEN future bars `bars[split_idx + purge : end]`.
  4. Full 5-Action Legal Move Masking:
       - Flat:        {HOLD, ENTER_LONG, ENTER_SHORT}
       - In-Position: {HOLD, SCALE_OUT (50%), EXIT_FLAT (100%)}
  5. AlphaZero Lookahead Policy Improvement (Lite-MCTS): Evaluates legal action rollouts inside the
     training window to produce improved search policy targets across ALL 5 actions (including HOLD,
     SCALE_OUT, and EXIT_FLAT) while keeping Sovereign LIVE trades at 10x authority in replay.
  6. PC-Only Compute Enforcement (Lesson #23): Hard-blocked if KRONOS_INSTANCE_TAG == "AWS".
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import glob
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

import torch
import torch.nn.functional as F

from src.quant.darwin.models import RegimeCell, RegimePlane
from src.quant.alpha.policy_value_net import AlphaPolicyValueNet
from src.quant.alpha.schemas import ACTION_DIM, AlphaAction, AlphaStateTensor, STATE_DIM


ZERO = Decimal("0")
ONE = Decimal("1")
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")

# Native crypto majors only (TradFi NVDAUSDT/TQQQUSDT excluded from crypto Gym per Lesson #56)
DEFAULT_GYM_CRYPTO_SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "LINKUSDT", "PEPEUSDT"})


def _dec(val: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


@dataclass(frozen=True)
class RealCandleBar:
    """Single real Binance OHLCV candle in strict Decimal."""
    timestamp_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class SelfPlaySample:
    """Single AlphaZero multi-bar search training sample (18D state, legal-masked search target, value)."""
    state_vector: Tuple[float, ...]
    target_probs: Tuple[float, ...]     # Length 5 improved search policy distribution
    target_value: float                 # Realized/discounted friction-adjusted net return in [-0.10, +0.10]
    weight: float = 1.0
    legal_mask: Tuple[float, ...] = (1.0, 1.0, 1.0, 1.0, 1.0)


@dataclass(frozen=True)
class OosGymEvalResult:
    """Unseen future OOS multi-bar trading performance for a single policy network."""
    symbols_evaluated: int
    total_oos_bars: int
    trades_executed: int
    wins: int
    losses: int
    net_return_pct: Decimal
    max_drawdown_pct: Decimal
    net_calmar: Decimal
    profit_factor: Decimal
    win_rate_pct: Decimal
    action_counts: Dict[str, int]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbols_evaluated": self.symbols_evaluated,
            "total_oos_bars": self.total_oos_bars,
            "trades_executed": self.trades_executed,
            "wins": self.wins,
            "losses": self.losses,
            "net_return_pct": str(self.net_return_pct),
            "max_drawdown_pct": str(self.max_drawdown_pct),
            "net_calmar": str(self.net_calmar),
            "profit_factor": str(self.profit_factor),
            "win_rate_pct": str(self.win_rate_pct),
            "action_counts": dict(self.action_counts),
        }


def load_real_binance_candles(
    data_dir: str = "data",
    allowed_symbols: Optional[Sequence[str]] = None,
    max_bars: int = 512,
) -> Dict[str, List[RealCandleBar]]:
    """
    Loads real Binance 1h OHLCV CSVs from `data/binance_<SYM>_1h.csv`.
    Strictly tail-slices to `[-max_bars:]` (AGENTS.md Invariant #2) and excludes TradFi perps.
    """
    allow = set(s.upper() for s in allowed_symbols) if allowed_symbols else set(DEFAULT_GYM_CRYPTO_SYMBOLS)
    datasets: Dict[str, List[RealCandleBar]] = {}
    pattern = os.path.join(data_dir, "binance_*_1h.csv")
    for path in sorted(glob.glob(pattern)):
        base = os.path.basename(path)
        parts = base.replace(".csv", "").split("_")
        if len(parts) < 3:
            continue
        sym = parts[1].upper()
        if sym not in allow:
            continue
        bars: List[RealCandleBar] = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ts_raw = str(row.get("timestamps") or row.get("timestamp") or "").strip()
                    try:
                        dt = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=datetime.timezone.utc)
                        ts_ms = int(dt.timestamp() * 1000)
                    except Exception:
                        continue
                    o = _dec(row.get("open"))
                    h = _dec(row.get("high"))
                    l = _dec(row.get("low"))
                    c = _dec(row.get("close"))
                    v = _dec(row.get("volume"))
                    if o <= ZERO or h <= ZERO or l <= ZERO or c <= ZERO or h < l:
                        continue
                    bars.append(RealCandleBar(timestamp_ms=ts_ms, open=o, high=h, low=l, close=c, volume=max(ZERO, v)))
        except Exception:
            continue
        if len(bars) >= 80:
            # AGENTS.md Invariant #2: Mandatory tail-slicing (never head-slice)
            datasets[sym] = bars[-max_bars:]
    return datasets


def precompute_causal_bar_features(
    symbol: str,
    bars: Sequence[RealCandleBar],
    btc_returns_by_ts: Optional[Dict[int, float]] = None,
) -> List[Tuple[float, ...]]:
    """
    Computes strictly causal 18D base feature vectors (position dims 13,14,15 = 0.0) for each bar `t`
    using ONLY bars `[0..t]`. Zero lookahead guaranteed.
    """
    n = len(bars)
    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    opens = [float(b.open) for b in bars]
    vols = [float(b.volume) for b in bars]

    is_tier1 = symbol.upper() in ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT")
    base_spread_norm = 0.08 if is_tier1 else 0.22
    base_depth_thin = 0.12 if is_tier1 else 0.35

    feats: List[Tuple[float, ...]] = []
    trs: List[float] = []
    rets: List[float] = []
    clvs: List[float] = []

    for t in range(n):
        c = closes[t]
        h = highs[t]
        l = lows[t]
        o = opens[t]
        prev_c = closes[t - 1] if t > 0 else o
        ret = (c - prev_c) / max(prev_c, 1e-12)
        rets.append(ret)

        tr = max(h - l, abs(h - prev_c), abs(l - prev_c)) / max(c, 1e-12)
        trs.append(tr)

        rng = max(h - l, 1e-12)
        # Close Location Value in [-1, +1] (causal intrabar buying/selling pressure)
        clv = ((c - l) - (h - c)) / rng
        body_dir = max(-1.0, min(1.0, (c - o) / rng))
        clvs.append(clv)

        atr14 = sum(trs[max(0, t - 13): t + 1]) / min(14, t + 1)
        atr30 = sum(trs[max(0, t - 29): t + 1]) / min(30, t + 1)
        atr_ratio_norm = max(0.0, min(1.0, (atr14 / max(atr30, 1e-6)) / 2.5))

        # Causal Barndorff-Nielsen Jump Ratio (RV - BPV) / RV over last 14 bars
        win_r = rets[max(1, t - 13): t + 1]
        if len(win_r) >= 4:
            rv = sum(r * r for r in win_r)
            bpv = (math.pi / 2.0) * sum(abs(win_r[i]) * abs(win_r[i - 1]) for i in range(1, len(win_r)))
            jump_ratio = max(0.0, min(1.0, (rv - bpv) / max(rv, 1e-12))) if rv > 1e-12 else 0.0
        else:
            jump_ratio = 0.0

        # Causal volume-weighted momentum Z-score over last 14 bars
        win_v = vols[max(0, t - 13): t + 1]
        avg_v = sum(win_v) / max(1, len(win_v))
        vol_rel = min(3.0, vols[t] / max(avg_v, 1e-12))
        mom3 = sum(rets[max(0, t - 2): t + 1])
        mom12 = sum(rets[max(0, t - 11): t + 1])
        cvd_proxy = math.tanh((clv * vol_rel * 0.8) + (mom3 * 40.0))
        obi_proxy = max(-1.0, min(1.0, 0.55 * clv + 0.45 * body_dir))
        stoikov_proxy = math.tanh((mom3 - mom12 * 0.25) * 45.0)

        # Darwin 2D (x_t, y_t) causal regime coordinates
        x_t = max(-1.0, min(1.0, 0.45 * cvd_proxy + 0.35 * math.tanh(mom12 * 25.0) + 0.20 * obi_proxy))
        spread_norm = min(1.0, base_spread_norm + (tr * 4.0))
        y_t = max(0.0, min(1.0, 0.35 * atr_ratio_norm + 0.30 * jump_ratio + 0.20 * spread_norm + 0.15 * base_depth_thin))

        # Causal R_drag (0.22% roundtrip friction vs expected 3-bar range)
        exp_move = max(0.0025, atr14 * 1.8)
        r_drag = max(0.0, min(1.0, 0.0022 / exp_move))

        if r_drag > 0.30 or (abs(x_t) < 0.35 and y_t >= 0.55):
            cell = RegimeCell.CELL_C_TOXIC_CHOP
        elif abs(x_t) >= 0.35 and y_t < 0.55:
            cell = RegimeCell.CELL_A_TREND
        elif abs(x_t) < 0.35 and y_t < 0.55:
            cell = RegimeCell.CELL_B_RANGE
        else:
            cell = RegimeCell.CELL_D_VOL_IMPULSE

        btc_r = (btc_returns_by_ts or {}).get(bars[t].timestamp_ms, ret if symbol.upper() == "BTCUSDT" else 0.0)
        btc_tanh = math.tanh(btc_r * 50.0)

        feats.append((
            obi_proxy,
            cvd_proxy,
            stoikov_proxy,
            atr_ratio_norm,
            jump_ratio,
            spread_norm,
            base_depth_thin,
            x_t,
            y_t,
            1.0 if cell == RegimeCell.CELL_A_TREND else 0.0,
            1.0 if cell == RegimeCell.CELL_B_RANGE else 0.0,
            1.0 if cell == RegimeCell.CELL_C_TOXIC_CHOP else 0.0,
            1.0 if cell == RegimeCell.CELL_D_VOL_IMPULSE else 0.0,
            0.0,  # pos_direction (filled dynamically per trajectory step)
            0.0,  # unrealized_pnl_atr (filled dynamically per trajectory step)
            0.0,  # bars_held_norm (filled dynamically per trajectory step)
            r_drag,
            btc_tanh,
        ))
    return feats


def _inject_position_state(
    base_vec: Tuple[float, ...],
    pos_dir: float,
    unrealized_pnl_atr: float,
    bars_held: int,
    max_hold_bars: int = 24,
) -> Tuple[float, ...]:
    lst = list(base_vec)
    lst[13] = max(-1.0, min(1.0, pos_dir))
    lst[14] = max(-3.0, min(3.0, unrealized_pnl_atr))
    lst[15] = max(0.0, min(1.0, bars_held / float(max(1, max_hold_bars))))
    return tuple(lst)


def _cell_from_vec(vec: Sequence[float]) -> RegimeCell:
    if vec[9] >= 0.5:
        return RegimeCell.CELL_A_TREND
    if vec[10] >= 0.5:
        return RegimeCell.CELL_B_RANGE
    if vec[12] >= 0.5:
        return RegimeCell.CELL_D_VOL_IMPULSE
    return RegimeCell.CELL_C_TOXIC_CHOP


class AlphaZeroSelfPlayGym:
    """
    Multi-Bar Historical AlphaZero Self-Play Trading Gym over real Binance OHLCV datasets.
    Runs strictly on PC (Lesson #23). Zero lookahead, strict Decimal pessimistic friction.
    """

    def __init__(
        self,
        data_dir: str = "data",
        allowed_symbols: Optional[Sequence[str]] = None,
        one_way_friction_pct: Decimal = Decimal("0.0011"),  # 0.05% VIP0 taker + 0.06% adverse slippage = 0.22% RT
        stop_loss_pct: Decimal = Decimal("0.0250"),         # -2.5% hard survival stop
        max_hold_bars: int = 24,
        train_ratio: float = 0.65,
        purge_bars: int = 6,
        lookahead_horizon: int = 6,
    ):
        self.data_dir = data_dir
        self.one_way_friction = one_way_friction_pct
        self.stop_loss_pct = stop_loss_pct
        self.max_hold_bars = max_hold_bars
        self.train_ratio = max(0.4, min(0.8, train_ratio))
        self.purge_bars = max(1, purge_bars)
        self.lookahead_horizon = max(2, min(12, lookahead_horizon))

        self.datasets = load_real_binance_candles(data_dir=data_dir, allowed_symbols=allowed_symbols, max_bars=512)
        self.btc_returns: Dict[int, float] = {}
        if "BTCUSDT" in self.datasets:
            btc_bars = self.datasets["BTCUSDT"]
            for i in range(1, len(btc_bars)):
                p0 = float(btc_bars[i - 1].close)
                p1 = float(btc_bars[i].close)
                if p0 > 0:
                    self.btc_returns[btc_bars[i].timestamp_ms] = (p1 - p0) / p0

        self.features: Dict[str, List[Tuple[float, ...]]] = {
            sym: precompute_causal_bar_features(sym, bars, self.btc_returns)
            for sym, bars in self.datasets.items()
        }

    def _split_bounds(self, n_bars: int) -> Tuple[int, int, int]:
        """Returns (warmup_start, train_end_exclusive, oos_start_inclusive)."""
        warmup = 30
        train_end = max(warmup + 30, int(n_bars * self.train_ratio))
        oos_start = min(n_bars - 10, train_end + self.purge_bars)
        return warmup, train_end, oos_start

    def _simulate_entry_rollout_value(
        self,
        bars: Sequence[RealCandleBar],
        entry_bar_idx: int,
        side: int,  # +1 LONG, -1 SHORT
        max_bar_idx: int,
    ) -> float:
        """
        Evaluates realistic expected friction-adjusted net return over `[entry_bar_idx+1 .. entry_bar_idx+H]`
        (mean discounted path return with worst-case stop-loss truncation, NOT optimistic hindsight max)
        strictly bounded by `max_bar_idx` (train_end — NEVER peeks into purge or OOS!).
        """
        fill_idx = entry_bar_idx + 1
        if fill_idx >= max_bar_idx:
            return 0.0
        entry_open = bars[fill_idx].open
        fric = self.one_way_friction
        entry_px = entry_open * (ONE + fric if side > 0 else ONE - fric)
        sl_px = entry_px * (ONE - self.stop_loss_pct if side > 0 else ONE + self.stop_loss_pct)

        end_idx = min(max_bar_idx - 1, fill_idx + self.lookahead_horizon)
        path_vals: List[float] = []
        for k in range(fill_idx, end_idx + 1):
            b = bars[k]
            # Conservative worst-case stop-loss check FIRST
            if side > 0 and b.low <= sl_px:
                exit_px = sl_px * (ONE - fric)
                net_r = float((exit_px - entry_px) / entry_px)
                return max(-0.10, min(0.10, net_r))
            if side < 0 and b.high >= sl_px:
                exit_px = sl_px * (ONE + fric)
                net_r = float((entry_px - exit_px) / entry_px)
                return max(-0.10, min(0.10, net_r))

            exit_px = b.close * (ONE - fric if side > 0 else ONE + fric)
            net_r = float((exit_px - entry_px) / entry_px) if side > 0 else float((entry_px - exit_px) / entry_px)
            path_vals.append(net_r * (0.96 ** (k - fill_idx)))
        if not path_vals:
            return 0.0
        mean_r = sum(path_vals) / len(path_vals)
        return max(-0.10, min(0.10, mean_r))

    def generate_self_play_samples(
        self,
        net: AlphaPolicyValueNet,
        temperature: float = 0.004,
    ) -> List[SelfPlaySample]:
        """
        Runs AlphaZero multi-bar self-play trajectories strictly inside the TRAIN segment of all
        real Binance crypto datasets, using bounded lookahead search to discover improved policy
        targets across ALL 5 actions (HOLD, ENTER_LONG, ENTER_SHORT, SCALE_OUT, EXIT_FLAT).
        """
        tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if tag == "AWS":
            raise RuntimeError("PC_ONLY_ENFORCEMENT: AlphaZero Self-Play Gym is strictly blocked on AWS (Lesson #23).")

        samples: List[SelfPlaySample] = []
        fric = self.one_way_friction

        for sym, bars in self.datasets.items():
            feats = self.features[sym]
            warmup, train_end, _ = self._split_bounds(len(bars))

            pos_dir = 0          # -1, 0, +1
            pos_size = Decimal("0")
            entry_px = ZERO
            bars_held = 0

            for t in range(warmup, train_end - 2):
                b_curr = bars[t]
                b_next = bars[t + 1]

                # Compute current unrealized PnL in ATR units (causal at bar t close)
                unr_atr = 0.0
                if pos_dir != 0 and entry_px > ZERO:
                    raw_unr = float((b_curr.close - entry_px) / entry_px) * pos_dir
                    atr_est = max(0.004, float((b_curr.high - b_curr.low) / max(b_curr.close, Decimal("1e-9"))))
                    unr_atr = max(-3.0, min(3.0, raw_unr / atr_est))

                state_vec = _inject_position_state(feats[t], float(pos_dir), unr_atr, bars_held, self.max_hold_bars)

                if pos_dir == 0:
                    # Legal actions when flat: {HOLD(0), ENTER_LONG(1), ENTER_SHORT(2)}
                    # Friction (0.22% RT) is already deducted inside q_long and q_short;
                    # cash HOLD earns exact 0.0 (no double-penalized bias).
                    q_long = self._simulate_entry_rollout_value(bars, t, +1, train_end)
                    q_short = self._simulate_entry_rollout_value(bars, t, -1, train_end)
                    q_hold = 0.0

                    logits_legal = [q_hold / temperature, q_long / temperature, q_short / temperature]
                    m_log = max(logits_legal)
                    exps = [math.exp(v - m_log) for v in logits_legal]
                    s_exp = sum(exps)
                    probs_5 = (exps[0] / s_exp, exps[1] / s_exp, exps[2] / s_exp, 0.0, 0.0)
                    best_q = max(0.0, q_long, q_short)
                    # Higher weight on decisive edge opportunities to prevent passive HOLD collapse
                    w = 2.0 if max(q_long, q_short) > 0.005 else 1.0
                    samples.append(
                        SelfPlaySample(
                            state_vector=state_vec,
                            target_probs=probs_5,
                            target_value=best_q,
                            weight=w,
                            legal_mask=(1.0, 1.0, 1.0, 0.0, 0.0),
                        )
                    )

                    # Advance trajectory following AlphaZero search-guided move so we also visit in-position states!
                    if q_long > 0.002 and q_long >= q_short:
                        pos_dir = 1
                        pos_size = ONE
                        entry_px = b_next.open * (ONE + fric)
                        bars_held = 1
                    elif q_short > 0.002 and q_short > q_long:
                        pos_dir = -1
                        pos_size = ONE
                        entry_px = b_next.open * (ONE - fric)
                        bars_held = 1
                else:
                    # Legal actions in position: {HOLD(0), SCALE_OUT(3), EXIT_FLAT(4)}
                    exit_now_px = b_next.open * (ONE - fric if pos_dir > 0 else ONE + fric)
                    q_exit = float((exit_now_px - entry_px) / entry_px) if pos_dir > 0 else float((entry_px - exit_now_px) / entry_px)
                    # Continuation value from holding through next H bars
                    q_cont = self._simulate_entry_rollout_value(bars, t, pos_dir, train_end)
                    q_hold_pos = q_exit + q_cont
                    q_scale = 0.5 * q_exit + 0.5 * q_hold_pos

                    logits_pos = [q_hold_pos / temperature, q_scale / temperature, q_exit / temperature]
                    m_log = max(logits_pos)
                    exps = [math.exp(v - m_log) for v in logits_pos]
                    s_exp = sum(exps)
                    probs_5 = (exps[0] / s_exp, 0.0, 0.0, exps[1] / s_exp, exps[2] / s_exp)
                    samples.append(
                        SelfPlaySample(
                            state_vector=state_vec,
                            target_probs=probs_5,
                            target_value=max(-0.10, min(0.10, max(q_exit, q_hold_pos))),
                            weight=1.5,
                            legal_mask=(1.0, 0.0, 0.0, 1.0, 1.0),
                        )
                    )

                    # Hard stop-loss or max hold check on bar t+1
                    sl_px = entry_px * (ONE - self.stop_loss_pct if pos_dir > 0 else ONE + self.stop_loss_pct)
                    hit_sl = (pos_dir > 0 and b_next.low <= sl_px) or (pos_dir < 0 and b_next.high >= sl_px)
                    if hit_sl or bars_held >= self.max_hold_bars or q_exit > q_hold_pos + 0.002:
                        pos_dir = 0
                        pos_size = ZERO
                        entry_px = ZERO
                        bars_held = 0
                    elif q_scale >= q_hold_pos and pos_size > Decimal("0.5"):
                        pos_size = Decimal("0.5")
                        bars_held += 1
                    else:
                        bars_held += 1

        return samples

    def train_net_on_self_play(
        self,
        net: AlphaPolicyValueNet,
        samples: Sequence[SelfPlaySample],
        epochs: int = 8,
        lr: float = 2e-3,
        entropy_coef: float = 0.01,
        seed: Optional[int] = None,
    ) -> Dict[str, float]:
        """
        Trains AlphaPolicyValueNet directly on AlphaZero soft search policy targets (KL/cross-entropy)
        + percentage-point Smooth-L1 value calibration across ALL 5 actions.
        """
        if not samples:
            return {"loss": 0.0, "policy_loss": 0.0, "value_loss": 0.0}
        if seed is not None:
            torch.manual_seed(seed)

        net.train()
        params = [p for p in net.parameters() if p.requires_grad]
        m_state = [torch.zeros_like(p) for p in params]
        v_state = [torch.zeros_like(p) for p in params]
        beta1, beta2, eps, weight_decay = 0.9, 0.999, 1e-8, 1e-4

        x = torch.tensor([s.state_vector for s in samples], dtype=torch.float32)
        t_probs = torch.tensor([s.target_probs for s in samples], dtype=torch.float32)
        t_vals = torch.tensor([s.target_value for s in samples], dtype=torch.float32)
        l_mask = torch.tensor([s.legal_mask for s in samples], dtype=torch.float32)
        sw = torch.tensor([max(0.1, float(s.weight)) for s in samples], dtype=torch.float32)
        sw = sw / sw.sum().clamp(min=1e-8)

        last_loss = last_p = last_v = 0.0
        for step_idx in range(1, max(1, epochs) + 1):
            for p in params:
                if p.grad is not None:
                    p.grad.zero_()
            logits, val_pred = net.forward(x)
            val_s = val_pred.squeeze(-1)

            # AlphaZero Legal-Action Masking: illegal moves NEVER get penalized in softmax!
            masked_logits = logits.masked_fill(l_mask < 0.5, -1e9)
            log_probs = F.log_softmax(masked_logits, dim=-1)
            safe_log_probs = log_probs.masked_fill(l_mask < 0.5, 0.0)
            p_loss = torch.sum(sw * (-torch.sum(t_probs * safe_log_probs, dim=-1)))
            v_loss = torch.sum(sw * F.smooth_l1_loss(val_s * 100.0, t_vals * 100.0, reduction="none", beta=0.5))
            probs = torch.exp(log_probs) * l_mask
            entropy = -(probs * safe_log_probs).sum(dim=-1).mean()

            loss = p_loss + v_loss - (entropy_coef * entropy)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, max_norm=1.0)

            with torch.no_grad():
                b1c = 1.0 - (beta1 ** step_idx)
                b2c = 1.0 - (beta2 ** step_idx)
                for p, m, v in zip(params, m_state, v_state):
                    if p.grad is None:
                        continue
                    g = p.grad
                    p.mul_(1.0 - lr * weight_decay)
                    m.mul_(beta1).add_(g, alpha=1.0 - beta1)
                    v.mul_(beta2).addcmul_(g, g, value=1.0 - beta2)
                    denom = (v / b2c).sqrt().add_(eps)
                    p.addcdiv_(m / b1c, denom, value=-lr)

            last_loss = float(loss.item())
            last_p = float(p_loss.item())
            last_v = float(v_loss.item())

        return {"loss": round(last_loss, 6), "policy_loss": round(last_p, 6), "value_loss": round(last_v, 6)}

    @torch.no_grad()
    def evaluate_policy_oos(
        self,
        net: AlphaPolicyValueNet,
        stress_multiplier: Decimal = ONE,
    ) -> OosGymEvalResult:
        """
        Evaluates a policy network deterministically bar-by-bar across 100% UNSEEN future OOS
        real Binance candlesticks (post-purge gap) with zero search and pessimistic Decimal friction.
        """
        net.eval()
        fric = (self.one_way_friction * stress_multiplier).quantize(Decimal("0.00001"))
        action_counts = {a.name: 0 for a in AlphaAction}

        equity = Decimal("1.000000")
        peak_equity = equity
        max_dd = ZERO
        gross_win = ZERO
        gross_loss = ZERO
        wins = 0
        losses = 0
        total_oos_bars = 0
        syms_eval = 0

        for sym, bars in self.datasets.items():
            feats = self.features[sym]
            _, _, oos_start = self._split_bounds(len(bars))
            if oos_start >= len(bars) - 3:
                continue
            syms_eval += 1
            pos_dir = 0
            pos_size = ZERO
            entry_px = ZERO
            bars_held = 0
            tier = "TIER1_MAJOR" if sym in ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT") else "TIER2_MID"

            for t in range(oos_start, len(bars) - 1):
                total_oos_bars += 1
                b_curr = bars[t]
                b_next = bars[t + 1]

                unr_atr = 0.0
                if pos_dir != 0 and entry_px > ZERO:
                    raw_unr = float((b_curr.close - entry_px) / entry_px) * pos_dir
                    atr_est = max(0.004, float((b_curr.high - b_curr.low) / max(b_curr.close, Decimal("1e-9"))))
                    unr_atr = max(-3.0, min(3.0, raw_unr / atr_est))

                vec = _inject_position_state(feats[t], float(pos_dir), unr_atr, bars_held, self.max_hold_bars)
                x_t_tensor = torch.tensor([vec], dtype=torch.float32)
                logits, val_t = net.forward(x_t_tensor)
                probs = F.softmax(logits, dim=-1)[0].tolist()
                pred_val = float(val_t[0, 0].item())

                # Legal action masking (AlphaGo rule enforcement)
                if pos_dir == 0:
                    legal = (AlphaAction.HOLD, AlphaAction.ENTER_LONG, AlphaAction.ENTER_SHORT)
                else:
                    legal = (AlphaAction.HOLD, AlphaAction.SCALE_OUT, AlphaAction.EXIT_FLAT)

                chosen = max(legal, key=lambda a: probs[int(a)])
                # Only veto fresh entries if Value head strongly predicts negative return
                if pos_dir == 0 and chosen in (AlphaAction.ENTER_LONG, AlphaAction.ENTER_SHORT) and pred_val < -0.002:
                    chosen = AlphaAction.HOLD
                action_counts[chosen.name] += 1

                if pos_dir == 0:
                    if chosen == AlphaAction.ENTER_LONG:
                        pos_dir = 1
                        pos_size = ONE
                        entry_px = b_next.open * (ONE + fric)
                        bars_held = 1
                    elif chosen == AlphaAction.ENTER_SHORT:
                        pos_dir = -1
                        pos_size = ONE
                        entry_px = b_next.open * (ONE - fric)
                        bars_held = 1
                else:
                    sl_px = entry_px * (ONE - self.stop_loss_pct if pos_dir > 0 else ONE + self.stop_loss_pct)
                    hit_sl = (pos_dir > 0 and b_next.low <= sl_px) or (pos_dir < 0 and b_next.high >= sl_px)

                    realized_leg_ret: Optional[Decimal] = None
                    if hit_sl:
                        ex_px = sl_px * (ONE - fric if pos_dir > 0 else ONE + fric)
                        raw_r = ((ex_px - entry_px) / entry_px) if pos_dir > 0 else ((entry_px - ex_px) / entry_px)
                        realized_leg_ret = raw_r * pos_size
                        pos_dir = 0
                        pos_size = ZERO
                        entry_px = ZERO
                        bars_held = 0
                    elif chosen == AlphaAction.EXIT_FLAT or bars_held >= self.max_hold_bars or t == len(bars) - 2:
                        ex_px = b_next.open * (ONE - fric if pos_dir > 0 else ONE + fric)
                        raw_r = ((ex_px - entry_px) / entry_px) if pos_dir > 0 else ((entry_px - ex_px) / entry_px)
                        realized_leg_ret = raw_r * pos_size
                        pos_dir = 0
                        pos_size = ZERO
                        entry_px = ZERO
                        bars_held = 0
                    elif chosen == AlphaAction.SCALE_OUT and pos_size > Decimal("0.5"):
                        ex_px = b_next.open * (ONE - fric if pos_dir > 0 else ONE + fric)
                        raw_r = ((ex_px - entry_px) / entry_px) if pos_dir > 0 else ((entry_px - ex_px) / entry_px)
                        realized_leg_ret = raw_r * Decimal("0.5")
                        pos_size = Decimal("0.5")
                        bars_held += 1
                    else:
                        bars_held += 1

                    if realized_leg_ret is not None:
                        clamped_r = max(Decimal("-0.10"), min(Decimal("0.10"), realized_leg_ret))
                        equity = max(Decimal("0.01"), equity * (ONE + clamped_r))
                        if equity > peak_equity:
                            peak_equity = equity
                        dd = (peak_equity - equity) / peak_equity if peak_equity > ZERO else ZERO
                        if dd > max_dd:
                            max_dd = dd
                        if clamped_r > ZERO:
                            wins += 1
                            gross_win += clamped_r
                        else:
                            losses += 1
                            gross_loss += abs(clamped_r)

        trades = wins + losses
        net_ret_pct = ((equity - ONE) * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_UP)
        max_dd_pct = (max_dd * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_UP)
        denom = max(max_dd, Decimal("0.01"))
        net_calmar = ((equity - ONE) / denom).quantize(Q4, rounding=ROUND_HALF_UP)
        pf = (gross_win / gross_loss).quantize(Q2, rounding=ROUND_HALF_UP) if gross_loss > ZERO else (Decimal("9.99") if wins > 0 else ZERO)
        wr = ((Decimal(wins) / Decimal(trades)) * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_UP) if trades > 0 else ZERO

        return OosGymEvalResult(
            symbols_evaluated=syms_eval,
            total_oos_bars=total_oos_bars,
            trades_executed=trades,
            wins=wins,
            losses=losses,
            net_return_pct=net_ret_pct,
            max_drawdown_pct=max_dd_pct,
            net_calmar=net_calmar,
            profit_factor=pf,
            win_rate_pct=wr,
            action_counts=action_counts,
        )
