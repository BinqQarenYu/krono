"""
src/quant/darwin/evolution_engine.py — PC-Only MAP-Elites Purged & Embargoed Walk-Forward Engine.

Anti-overfitting evolutionary engine governed by Kronos Lessons #10, #23, and QuantFlawAuditor:
1. Purged & Embargoed Walk-Forward CV: drops all overlapping training trades within
   [val_start - purge_bars, val_end + embargo_bars] -> provably zero label leakage.
2. Institutional Fitness: net-of-cost Sortino (using full-N semi-deviation with floor)
   penalized by compounded max drawdown, insufficient trade count (N < N_min), and flip rate.
3. Strict Promotion Gate: shadow beats incumbent OOS fitness by >10% (sign-safe!) across
   >=2 consecutive walk-forward folds AND passes QuantFlawAuditor sanity ceilings.
4. PC-Only Compute Guard: refuses execution on AWS EC2 (Lesson #23).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
import os
import random
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from src.quant.quant_flaw_auditor import FlawSeverity, QuantFlawAuditor
from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.config import EvolutionConfig
from src.quant.darwin.genome_archive import GenomeArchive
from src.quant.darwin.models import BotSpecies, NicheGenome, RegimeCell


ZERO = Decimal("0")
ONE = Decimal("1")
Q4 = Decimal("0.0001")
DOWNSIDE_FLOOR = 0.0025  # 25 bps semi-deviation floor prevents +inf Sortino exploits


@dataclass(frozen=True)
class SimulatedTradeSample:
    """One causal, net-of-cost trade outcome produced during walk-forward evaluation."""
    symbol: str
    side: str                   # "BUY" or "SELL"
    entry_bar_idx: int
    exit_bar_idx: int
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    exit_price: Decimal
    net_return_pct: Decimal     # Net-of-fees-and-slippage fractional return (e.g. 0.012 = +1.2%)
    notional_usd: Decimal = Decimal("50.00")


@dataclass(frozen=True)
class WalkForwardFold:
    """One strictly purged & embargoed walk-forward fold."""
    fold_index: int
    train_bar_start: int
    train_bar_end: int
    val_bar_start: int
    val_bar_end: int
    purge_bars: int
    embargo_bars: int


@dataclass(frozen=True)
class FitnessReport:
    """OOS fold fitness evaluation for one genome."""
    genome_id: str
    trade_count: int
    net_sortino: Decimal
    max_drawdown: Decimal
    boundary_flip_rate: Decimal
    fitness: Decimal
    win_rate_pct: Decimal
    profit_factor: Decimal
    auditor_valid: bool
    disqualified_reason: str = ""


@dataclass(frozen=True)
class PromotionDecision:
    """Result of comparing a shadow genome against the niche incumbent across walk-forward folds."""
    promoted: bool
    shadow_genome_id: str
    incumbent_genome_id: str
    consecutive_beats: int
    mean_shadow_oos_fitness: Decimal
    mean_incumbent_oos_fitness: Decimal
    reason: str
    fold_reports: List[Tuple[FitnessReport, FitnessReport]]


def build_purged_walk_forward_folds(
    total_bars: int,
    n_folds: int,
    purge_bars: int = 6,
    embargo_bars: int = 6,
    min_train_bars: int = 60,
) -> List[WalkForwardFold]:
    """
    Constructs expanding-window Purged & Embargoed Walk-Forward folds.
    Guarantees every fold leaves a strict purge gap before validation and embargo buffer after.
    """
    if n_folds < 2:
        raise ValueError("Walk-forward validation requires n_folds >= 2.")
    usable_val_bars = total_bars - min_train_bars - (n_folds * (purge_bars + embargo_bars))
    if usable_val_bars < n_folds * 10:
        raise ValueError(f"Insufficient bars ({total_bars}) for {n_folds} purged/embargoed folds.")

    val_size = usable_val_bars // n_folds
    folds: List[WalkForwardFold] = []
    cursor = min_train_bars

    for k in range(n_folds):
        train_end = cursor - 1
        val_start = cursor + purge_bars
        val_end = val_start + val_size - 1
        if val_end >= total_bars:
            break
        folds.append(
            WalkForwardFold(
                fold_index=k,
                train_bar_start=0,
                train_bar_end=train_end,
                val_bar_start=val_start,
                val_bar_end=val_end,
                purge_bars=purge_bars,
                embargo_bars=embargo_bars,
            )
        )
        cursor = val_end + 1 + embargo_bars

    return folds


def split_samples_purged(
    samples: Sequence[SimulatedTradeSample],
    fold: WalkForwardFold,
) -> Tuple[List[SimulatedTradeSample], List[SimulatedTradeSample]]:
    """
    Partition trade samples into (train, val) with provable zero label leakage:
      - Train sample kept ONLY if exit_bar_idx <= fold.train_bar_end
        (strictly < fold.val_bar_start - fold.purge_bars + 1)
      - Val sample kept ONLY if entry_bar_idx >= fold.val_bar_start and exit_bar_idx <= fold.val_bar_end
    """
    purge_cutoff = fold.val_bar_start - fold.purge_bars
    train: List[SimulatedTradeSample] = []
    val: List[SimulatedTradeSample] = []

    for s in samples:
        if s.exit_bar_idx < s.entry_bar_idx:
            # Never silently swallow time-machine / lookahead samples: fail loudly!
            raise ValueError(
                f"LOOKAHEAD_BIAS detected in {s.symbol}: exit_bar_idx ({s.exit_bar_idx}) < entry_bar_idx ({s.entry_bar_idx})"
            )
        if s.exit_bar_idx < purge_cutoff:
            train.append(s)
        elif s.entry_bar_idx >= fold.val_bar_start and s.exit_bar_idx <= fold.val_bar_end:
            val.append(s)

    return train, val


def verify_zero_leakage(
    train: Sequence[SimulatedTradeSample],
    val: Sequence[SimulatedTradeSample],
    purge_bars: int,
    embargo_bars: int,
) -> bool:
    """Deterministic mathematical proof that no train sample overlaps val +/- purge/embargo."""
    if not train or not val:
        return True
    val_min_entry = min(s.entry_bar_idx for s in val)
    val_max_exit = max(s.exit_bar_idx for s in val)

    for s in train:
        if s.exit_bar_idx < s.entry_bar_idx:
            return False
        # Overlap with validation or pre-validation purge zone
        if s.exit_bar_idx >= (val_min_entry - purge_bars) and s.entry_bar_idx <= (val_max_exit + embargo_bars):
            return False
    return True


def evaluate_fold_fitness(
    genome_id: str,
    val_samples: Sequence[SimulatedTradeSample],
    boundary_flip_rate: Decimal,
    evo_cfg: EvolutionConfig,
    auditor: Optional[QuantFlawAuditor] = None,
) -> FitnessReport:
    """
    Computes penalized net-of-cost Sortino + QuantFlawAuditor sanity check.
    Uses full-N semi-deviation with floor (no div-by-zero, no +inf Sortino artifact)
    and true compounded equity curve drawdown.
    """
    n = len(val_samples)
    if n < evo_cfg.min_trades_per_fold:
        return FitnessReport(
            genome_id=genome_id,
            trade_count=n,
            net_sortino=Decimal("-99.0000"),
            max_drawdown=ONE,
            boundary_flip_rate=boundary_flip_rate,
            fitness=Decimal("-999.0000"),
            win_rate_pct=ZERO,
            profit_factor=ZERO,
            auditor_valid=False,
            disqualified_reason=f"INSUFFICIENT_TRADES({n}<{evo_cfg.min_trades_per_fold})",
        )

    # 1. Check for temporal lookahead, inverted bracket geometry, and trade-level QuantFlawAuditor anomalies
    flaw_auditor = auditor or QuantFlawAuditor()
    critical_codes: List[str] = []
    for s in val_samples:
        if s.exit_bar_idx < s.entry_bar_idx:
            return FitnessReport(
                genome_id=genome_id,
                trade_count=n,
                net_sortino=Decimal("-99.0000"),
                max_drawdown=ONE,
                boundary_flip_rate=boundary_flip_rate,
                fitness=Decimal("-999.0000"),
                win_rate_pct=ZERO,
                profit_factor=ZERO,
                auditor_valid=False,
                disqualified_reason="LOOKAHEAD_EXIT_BEFORE_ENTRY",
            )
        side_u = s.side.upper()
        if side_u in ("BUY", "LONG") and (s.take_profit <= s.entry_price or s.stop_loss >= s.entry_price):
            critical_codes.append("FLAW_INVERTED_BRACKET_LONG")
        elif side_u in ("SELL", "SHORT") and (s.take_profit >= s.entry_price or s.stop_loss <= s.entry_price):
            critical_codes.append("FLAW_INVERTED_BRACKET_SHORT")

        pnl_usd = (s.notional_usd * s.net_return_pct).quantize(Decimal("0.0001"))
        gross_move = (
            (s.exit_price - s.entry_price) / s.entry_price
            if side_u in ("BUY", "LONG") and s.entry_price > ZERO
            else ((s.entry_price - s.exit_price) / s.entry_price if s.entry_price > ZERO else ZERO)
        )
        gross_pnl_usd = (s.notional_usd * gross_move).quantize(Decimal("0.0001"))
        t_flaws = flaw_auditor.audit_trade_record(
            {
                "symbol": s.symbol,
                "side": side_u,
                "entry_price": s.entry_price,
                "stop_loss": s.stop_loss,
                "take_profit": s.take_profit,
                "exit_price": s.exit_price,
                "realized_pnl_usd": pnl_usd,
                "gross_pnl_usd": gross_pnl_usd,
                "notional_usd": s.notional_usd,
            }
        )
        for fl in t_flaws:
            if fl.severity == FlawSeverity.CRITICAL_HALLUCINATION:
                critical_codes.append(fl.code)

    # 2. Compounded equity curve, win rate, profit factor, and full-N semi-deviation
    returns_f = [float(s.net_return_pct) for s in val_samples]
    mean_ret = sum(returns_f) / n
    downside_sq_sum = sum(min(0.0, r) ** 2 for r in returns_f)
    downside_dev = max(DOWNSIDE_FLOOR, math.sqrt(downside_sq_sum / n))
    sortino_f = (mean_ret / downside_dev) * math.sqrt(float(n))

    equity = 1.0
    peak = 1.0
    max_dd_f = 0.0
    wins = 0
    gross_win = 0.0
    gross_loss = 0.0

    for r in returns_f:
        equity *= max(0.01, 1.0 + r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd_f:
            max_dd_f = dd
        if r > 0:
            wins += 1
            gross_win += r
        elif r < 0:
            gross_loss += abs(r)

    win_rate = Decimal(str(round((wins / n) * 100.0, 2)))
    pf = Decimal(str(round(gross_win / gross_loss, 4))) if gross_loss > 0 else Decimal("99.0000")

    # 3. Portfolio-level QuantFlawAuditor sanity check (impossible WR > 78%, PF > 10x, etc.)
    init_eq = Decimal("1000.00")
    curr_eq = (init_eq * Decimal(str(round(equity, 6)))).quantize(Decimal("0.01"))
    summary_verdict = flaw_auditor.audit_performance_summary(
        {
            "total_trades": n,
            "winning_trades": wins,
            "win_rate_pct": win_rate,
            "profit_factor": pf,
            "initial_equity": init_eq,
            "current_equity": curr_eq,
            "net_return_pct": Decimal(str(round((equity - 1.0) * 100.0, 2))),
        }
    )
    for fl in summary_verdict.flaws:
        if fl.severity == FlawSeverity.CRITICAL_HALLUCINATION:
            critical_codes.append(fl.code)

    sortino = Decimal(str(round(sortino_f, 4))).quantize(Q4, rounding=ROUND_HALF_UP)
    max_dd = Decimal(str(round(max_dd_f, 4))).quantize(Q4, rounding=ROUND_HALF_UP)
    flip_clamped = max(ZERO, min(ONE, boundary_flip_rate))

    fitness = (
        sortino
        - (evo_cfg.drawdown_penalty_weight * max_dd)
        - (evo_cfg.flip_rate_penalty_weight * flip_clamped)
    ).quantize(Q4, rounding=ROUND_HALF_UP)

    if critical_codes:
        unique_codes = ",".join(sorted(set(critical_codes)))
        return FitnessReport(
            genome_id=genome_id,
            trade_count=n,
            net_sortino=sortino,
            max_drawdown=max_dd,
            boundary_flip_rate=flip_clamped,
            fitness=Decimal("-999.0000"),
            win_rate_pct=win_rate,
            profit_factor=pf,
            auditor_valid=False,
            disqualified_reason=f"QUANT_FLAW_AUDITOR_REJECT:{unique_codes}",
        )

    return FitnessReport(
        genome_id=genome_id,
        trade_count=n,
        net_sortino=sortino,
        max_drawdown=max_dd,
        boundary_flip_rate=flip_clamped,
        fitness=fitness,
        win_rate_pct=win_rate,
        profit_factor=pf,
        auditor_valid=True,
    )


class DarwinEvolutionEngine:
    """
    PC-Only MAP-Elites evolution & walk-forward promotion gate.
    """

    def __init__(
        self,
        archive: GenomeArchive,
        config: Optional[EvolutionConfig] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
        auditor: Optional[QuantFlawAuditor] = None,
    ):
        self.archive = archive
        self.cfg = config or EvolutionConfig()
        self.audit = audit_logger or DarwinAuditLogger()
        self.auditor = auditor or QuantFlawAuditor()

    def _assert_pc_only(self) -> None:
        if not self.cfg.pc_only_enforcement:
            return
        tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if tag == "AWS":
            raise RuntimeError(
                "Darwin MAP-Elites evolution is strictly forbidden on AWS EC2 (Lesson #23). "
                "Run evolution on local PC and sync read-only champion JSON to AWS."
            )

    def mutate_genome(
        self,
        parent: NicheGenome,
        new_genome_id: str,
        seed: Optional[int] = None,
    ) -> NicheGenome:
        """Generates a mathematically feasible mutated shadow genome preserving all invariants."""
        rng = random.Random(seed)

        def jitter(val: Decimal, step: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
            delta = Decimal(str(round(rng.uniform(-float(step), float(step)), 4)))
            return max(lo, min(hi, val + delta)).quantize(Q4, rounding=ROUND_HALF_UP)

        tau_x = jitter(parent.tau_x, Decimal("0.04"), Decimal("0.20"), Decimal("0.70"))
        tau_y = jitter(parent.tau_y, Decimal("0.04"), Decimal("0.30"), Decimal("0.75"))
        dx_in = jitter(parent.delta_x_in, Decimal("0.02"), Decimal("0.03"), min(Decimal("0.18"), Decimal("0.95") - tau_x))
        dx_out = jitter(parent.delta_x_out, Decimal("0.02"), Decimal("0.03"), min(Decimal("0.15"), tau_x - Decimal("0.05")))
        dy_in = jitter(parent.delta_y_in, Decimal("0.02"), Decimal("0.03"), min(Decimal("0.18"), Decimal("0.95") - tau_y))
        dy_out = jitter(parent.delta_y_out, Decimal("0.02"), Decimal("0.03"), min(Decimal("0.15"), tau_y - Decimal("0.05")))

        stop_mult = jitter(parent.atr_stop_mult, Decimal("0.15"), Decimal("1.00"), Decimal("2.50"))
        min_tp = (stop_mult * self.cfg.min_reward_risk_ratio).quantize(Q4, rounding=ROUND_HALF_UP)
        tp_mult = jitter(max(parent.atr_tp_mult, min_tp), Decimal("0.25"), min_tp, Decimal("4.50"))
        kelly = jitter(parent.kelly_fraction, Decimal("0.03"), Decimal("0.04"), Decimal("0.25"))
        cd = max(1, min(10, parent.cooldown_bars + rng.choice([-1, 0, 1])))

        return NicheGenome(
            genome_id=new_genome_id,
            bot_species=parent.bot_species,
            niche_cell=parent.niche_cell,
            tau_x=tau_x,
            tau_y=tau_y,
            delta_x_in=dx_in,
            delta_x_out=dx_out,
            delta_y_in=dy_in,
            delta_y_out=dy_out,
            cooldown_bars=cd,
            atr_stop_mult=stop_mult,
            atr_tp_mult=tp_mult,
            kelly_fraction=kelly,
        )

    def evaluate_and_promote(
        self,
        shadow: NicheGenome,
        folds: Sequence[WalkForwardFold],
        evaluator: Callable[[NicheGenome, WalkForwardFold], Tuple[List[SimulatedTradeSample], Decimal]],
    ) -> PromotionDecision:
        """
        Runs Purged & Embargoed Walk-Forward head-to-head comparison between `shadow`
        and its niche incumbent champion.

        Promotion requires:
          1. Shadow is auditor-valid on every evaluated fold.
          2. Shadow has positive OOS fitness and beats incumbent by >10% (sign-safe!)
             across at least `min_consecutive_folds` (2) consecutive folds.
        """
        self._assert_pc_only()

        incumbent = self.archive.get_champion(shadow.bot_species, shadow.niche_cell)
        if incumbent is None:
            raise KeyError(f"No incumbent niche found for {(shadow.bot_species, shadow.niche_cell)}")

        fold_reports: List[Tuple[FitnessReport, FitnessReport]] = []
        max_consecutive_beats = 0
        current_streak = 0
        shadow_fits: List[Decimal] = []
        inc_fits: List[Decimal] = []

        for fold in folds:
            inc_samples, inc_flip = evaluator(incumbent, fold)
            sh_samples, sh_flip = evaluator(shadow, fold)

            # Enforce strict fold containment (zero out-of-fold leakage)
            inc_train, inc_val = split_samples_purged(inc_samples, fold)
            sh_train, sh_val = split_samples_purged(sh_samples, fold)
            if not verify_zero_leakage(inc_train, inc_val, fold.purge_bars, fold.embargo_bars):
                raise RuntimeError(f"Leakage detected in incumbent fold {fold.fold_index}.")
            if not verify_zero_leakage(sh_train, sh_val, fold.purge_bars, fold.embargo_bars):
                raise RuntimeError(f"Leakage detected in shadow fold {fold.fold_index}.")

            inc_rep = evaluate_fold_fitness(incumbent.genome_id, inc_val, inc_flip, self.cfg, self.auditor)
            sh_rep = evaluate_fold_fitness(shadow.genome_id, sh_val, sh_flip, self.cfg, self.auditor)
            fold_reports.append((inc_rep, sh_rep))
            inc_fits.append(inc_rep.fitness)
            shadow_fits.append(sh_rep.fitness)

            # Sign-safe >10% beat requirement (prevents negative-fitness sign flip bug)
            beat_fold = False
            if sh_rep.auditor_valid and sh_rep.fitness > ZERO:
                if inc_rep.fitness > ZERO:
                    required = inc_rep.fitness * (ONE + self.cfg.min_oos_improvement_ratio)
                    beat_fold = sh_rep.fitness > required
                else:
                    # Incumbent non-positive: shadow must still clear a positive margin (> 0.10)
                    beat_fold = sh_rep.fitness > self.cfg.min_oos_improvement_ratio

            if beat_fold:
                current_streak += 1
                max_consecutive_beats = max(max_consecutive_beats, current_streak)
            else:
                current_streak = 0

        n_folds = max(1, len(fold_reports))
        mean_sh = (sum(shadow_fits, ZERO) / Decimal(n_folds)).quantize(Q4, rounding=ROUND_HALF_UP)
        mean_inc = (sum(inc_fits, ZERO) / Decimal(n_folds)).quantize(Q4, rounding=ROUND_HALF_UP)

        all_shadow_valid = all(sh_r.auditor_valid for _, sh_r in fold_reports) and len(fold_reports) >= self.cfg.min_consecutive_folds
        promoted = all_shadow_valid and (max_consecutive_beats >= self.cfg.min_consecutive_folds)

        if promoted:
            reason = f"PROMOTED:beat_incumbent_gt_{self.cfg.min_oos_improvement_ratio*100:.0f}%_for_{max_consecutive_beats}_folds"
            self.archive.promote_shadow(shadow, mean_sh, max_consecutive_beats, reason=reason)
        else:
            reason = (
                "REJECTED:AUDITOR_OR_SAMPLE_FAILURE"
                if not all_shadow_valid
                else f"REJECTED:CONSECUTIVE_BEATS({max_consecutive_beats}<{self.cfg.min_consecutive_folds})"
            )
            self.audit.emit(
                "GENOME_REJECTED",
                {
                    "shadow_id": shadow.genome_id,
                    "incumbent_id": incumbent.genome_id,
                    "consecutive_beats": max_consecutive_beats,
                    "mean_shadow_fitness": mean_sh,
                    "mean_incumbent_fitness": mean_inc,
                    "reason": reason,
                },
            )

        return PromotionDecision(
            promoted=promoted,
            shadow_genome_id=shadow.genome_id,
            incumbent_genome_id=incumbent.genome_id,
            consecutive_beats=max_consecutive_beats,
            mean_shadow_oos_fitness=mean_sh,
            mean_incumbent_oos_fitness=mean_inc,
            reason=reason,
            fold_reports=fold_reports,
        )
