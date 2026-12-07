"""
src/quant/alpha/alpha_arena.py — PC-Only Offline Self-Play, Multi-Objective Judge & ELO Arena.

Trains candidate generations (ALPHA_Gen_N+1) offline on the provenance-weighted Replay Buffer,
evaluates Challenger vs. Champion on Purged & Embargoed Walk-Forward OOS folds + 1.5x adversarial
friction stress scenarios, updates zero-sum continuous-margin ELO, and enforces atomic
Promote / Pause / Quarantine / Rollback controls.

Strictly enforces:
- Lesson #23: PC-Only offline training (hard-blocked if KRONOS_INSTANCE_TAG == "AWS").
- QuantFlawAuditor sanity ceilings (no lookahead, no inverted brackets, WR <= 78% for N>=20, PF <= 10x).
- Anti-paralysis trade frequency floor (no frozen zero-trade policies).
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
from decimal import Decimal, ROUND_HALF_UP
import math
import os
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from src.quant.darwin.evolution_engine import (
    EvolutionConfig,
    SimulatedTradeSample,
    WalkForwardFold,
    evaluate_fold_fitness,
    split_samples_purged,
    verify_zero_leakage,
)
from src.quant.quant_flaw_auditor import QuantFlawAuditor
from src.quant.alpha.alpha_replay_buffer import AlphaReplayBuffer
from src.quant.alpha.policy_value_net import AlphaPolicyValueNet
from src.quant.alpha.schemas import (
    AlphaGenerationManifest,
    FleetTradeRecord,
    GenerationStatus,
)


ZERO = Decimal("0")
ONE = Decimal("1")
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")


@dataclass(frozen=True)
class ArenaJudgeConfig:
    """
    Single North-Star Judge (OOS Net Compounded Profit / Max Drawdown = Net Calmar)
    guarded by immutable Rules-of-the-Game survival walls.
    """
    pc_only_enforcement: bool = True
    min_trades_per_fold: int = 15
    target_trades_per_fold: int = 25
    max_trades_per_fold: int = 120
    max_allowed_drawdown: Decimal = Decimal("0.1000")        # 10% fold survival wall
    calmar_dd_floor: Decimal = Decimal("0.0100")             # 1% DD floor prevents +inf Calmar
    min_oos_improvement_ratio: Decimal = Decimal("0.10")
    min_consecutive_folds: int = 2
    min_paired_t_stat: Decimal = Decimal("1.50")
    elo_tau: Decimal = Decimal("0.50")
    elo_k_new: Decimal = Decimal("32.00")
    elo_k_established: Decimal = Decimal("16.00")


@dataclass(frozen=True)
class FoldJudgeScore:
    """Per-fold Multi-Objective Judge evaluation."""
    fold_index: int
    trade_count: int
    net_expectancy_pct: Decimal
    stress_1_5x_expectancy_pct: Decimal
    net_sortino: Decimal
    max_drawdown: Decimal
    calib_rmse: Decimal
    judge_score: Decimal
    auditor_valid: bool
    reason: str = "OK"


@dataclass(frozen=True)
class ArenaMatchResult:
    """Head-to-head Purged Walk-Forward match between Challenger and Champion."""
    challenger_id: str
    champion_id: str
    promoted: bool
    consecutive_beats: int
    paired_t_stat: Decimal
    challenger_mean_score: Decimal
    champion_mean_score: Decimal
    challenger_new_elo: Decimal
    champion_new_elo: Decimal
    is_new_elo_high: bool
    reason: str
    challenger_manifest: AlphaGenerationManifest
    fold_scores: List[Tuple[FoldJudgeScore, FoldJudgeScore]]


def compute_elo_update(
    challenger_elo: Decimal,
    champion_elo: Decimal,
    challenger_score: Decimal,
    champion_score: Decimal,
    challenger_matches: int,
    challenger_disqualified: bool,
    cfg: ArenaJudgeConfig,
) -> Tuple[Decimal, Decimal, Decimal]:
    """
    Zero-sum continuous-margin ELO update:
      E_ch = 1 / (1 + 10^((R_champ - R_ch)/400))
      S_actual = 0 if disqualified else sigmoid((J_ch - J_champ) / tau)
      delta = K * (S_actual - E_ch)
      R_ch' = R_ch + delta, R_champ' = R_champ - delta
    Returns: (challenger_new_elo, champion_new_elo, delta)
    """
    exp_pow = max(-10.0, min(10.0, float(champion_elo - challenger_elo) / 400.0))
    expected_ch = Decimal(str(round(1.0 / (1.0 + (10.0 ** exp_pow)), 6)))

    if challenger_disqualified:
        s_actual = ZERO
    else:
        diff = float(challenger_score - champion_score) / max(float(cfg.elo_tau), 1e-4)
        diff = max(-20.0, min(20.0, diff))
        s_actual = Decimal(str(round(1.0 / (1.0 + math.exp(-diff)), 6)))

    k_val = cfg.elo_k_new if challenger_matches < 10 else cfg.elo_k_established
    delta = (k_val * (s_actual - expected_ch)).quantize(Q2, rounding=ROUND_HALF_UP)

    new_ch = (challenger_elo + delta).quantize(Q2, rounding=ROUND_HALF_UP)
    # Prevent Champion ELO farming from disqualified/buggy challengers while keeping valid matches strictly zero-sum
    if challenger_disqualified:
        new_champ = champion_elo.quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        new_champ = (champion_elo - delta).quantize(Q2, rounding=ROUND_HALF_UP)
    return new_ch, new_champ, delta


def score_generation_on_fold(
    gen_id: str,
    fold: WalkForwardFold,
    val_records: Sequence[FleetTradeRecord],
    calib_rmse: Decimal,
    cfg: ArenaJudgeConfig,
    auditor: Optional[QuantFlawAuditor] = None,
) -> FoldJudgeScore:
    """
    Evaluates one generation on one purged OOS fold with:
      - QuantFlawAuditor certification
      - Anti-paralysis frequency floor & churn penalty
      - Adversarial 1.5x friction stress test
      - Multi-Objective Judge score J(g)
    """
    n = len(val_records)
    if n < cfg.min_trades_per_fold:
        return FoldJudgeScore(
            fold_index=fold.fold_index,
            trade_count=n,
            net_expectancy_pct=Decimal("-1"),
            stress_1_5x_expectancy_pct=Decimal("-1"),
            net_sortino=Decimal("-99"),
            max_drawdown=ONE,
            calib_rmse=calib_rmse,
            judge_score=Decimal("-999.0000"),
            auditor_valid=False,
            reason=f"ANTI_PARALYSIS_FLOOR({n}<{cfg.min_trades_per_fold})",
        )

    # Convert to SimulatedTradeSample for Darwin's purged/QuantFlawAuditor verifier
    samples = [
        SimulatedTradeSample(
            symbol=r.symbol,
            side=r.side,
            entry_bar_idx=r.entry_bar_idx,
            exit_bar_idx=r.exit_bar_idx,
            entry_price=r.entry_price,
            stop_loss=r.stop_loss,
            take_profit=r.take_profit,
            exit_price=r.exit_price,
            net_return_pct=r.net_return_pct,
            notional_usd=r.notional_usd,
        )
        for r in val_records
    ]
    evo_cfg = EvolutionConfig(min_trades_per_fold=cfg.min_trades_per_fold)
    base_rep = evaluate_fold_fitness(gen_id, samples, ZERO, evo_cfg, auditor=auditor)

    # Episode-weighted mean net expectancy & 1.5x adversarial friction stress expectancy
    w_total = sum((r.effective_weight for r in val_records), ZERO)
    if w_total <= ZERO:
        w_total = Decimal(n)
        mean_exp = sum((r.net_return_pct for r in val_records), ZERO) / w_total
        stress_exp = sum(
            (r.net_return_pct - (Decimal("0.50") * (r.realized_slippage_pct + r.fee_pct)) for r in val_records),
            ZERO,
        ) / w_total
    else:
        mean_exp = sum((r.net_return_pct * r.effective_weight for r in val_records), ZERO) / w_total
        stress_exp = sum(
            (
                (r.net_return_pct - (Decimal("0.50") * (r.realized_slippage_pct + r.fee_pct))) * r.effective_weight
                for r in val_records
            ),
            ZERO,
        ) / w_total

    mean_exp = mean_exp.quantize(Q4, rounding=ROUND_HALF_UP)
    stress_exp = stress_exp.quantize(Q4, rounding=ROUND_HALF_UP)

    if not base_rep.auditor_valid:
        return FoldJudgeScore(
            fold_index=fold.fold_index,
            trade_count=n,
            net_expectancy_pct=mean_exp,
            stress_1_5x_expectancy_pct=stress_exp,
            net_sortino=base_rep.net_sortino,
            max_drawdown=base_rep.max_drawdown,
            calib_rmse=calib_rmse,
            judge_score=Decimal("-999.0000"),
            auditor_valid=False,
            reason=base_rep.disqualified_reason,
        )

    # Hard Rules-of-the-Game Survival Walls (not competing objectives)
    if n > cfg.max_trades_per_fold:
        return FoldJudgeScore(
            fold_index=fold.fold_index,
            trade_count=n,
            net_expectancy_pct=mean_exp,
            stress_1_5x_expectancy_pct=stress_exp,
            net_sortino=base_rep.net_sortino,
            max_drawdown=base_rep.max_drawdown,
            calib_rmse=calib_rmse,
            judge_score=Decimal("-999.0000"),
            auditor_valid=False,
            reason=f"OVERTRADING_CHURN_CAP({n}>{cfg.max_trades_per_fold})",
        )

    if base_rep.max_drawdown > cfg.max_allowed_drawdown:
        return FoldJudgeScore(
            fold_index=fold.fold_index,
            trade_count=n,
            net_expectancy_pct=mean_exp,
            stress_1_5x_expectancy_pct=stress_exp,
            net_sortino=base_rep.net_sortino,
            max_drawdown=base_rep.max_drawdown,
            calib_rmse=calib_rmse,
            judge_score=Decimal("-999.0000"),
            auditor_valid=False,
            reason=f"MAX_DRAWDOWN_WALL({base_rep.max_drawdown}>{cfg.max_allowed_drawdown})",
        )

    # Single True North Star: Out-of-Sample Net Compounded Profit / Max Drawdown (Net Calmar)
    comp_eq = 1.0
    for r in val_records:
        comp_eq *= max(0.01, 1.0 + float(r.net_return_pct))
    net_comp_return = Decimal(str(round(comp_eq - 1.0, 6)))
    dd_denom = max(base_rep.max_drawdown, cfg.calmar_dd_floor)
    net_calmar = (net_comp_return / dd_denom).quantize(Q4, rounding=ROUND_HALF_UP)

    return FoldJudgeScore(
        fold_index=fold.fold_index,
        trade_count=n,
        net_expectancy_pct=mean_exp,
        stress_1_5x_expectancy_pct=stress_exp,
        net_sortino=base_rep.net_sortino,
        max_drawdown=base_rep.max_drawdown,
        calib_rmse=calib_rmse,
        judge_score=net_calmar,
        auditor_valid=True,
        reason="OK",
    )


class AlphaSelfPlayArena:
    """
    PC-Only offline Self-Play trainer, ELO Arena, and Champion/Rollback lifecycle controller.
    """

    def __init__(
        self,
        checkpoint_dir: str = "candidates/alpha_gens",
        config: Optional[ArenaJudgeConfig] = None,
        auditor: Optional[QuantFlawAuditor] = None,
    ):
        self.checkpoint_dir = checkpoint_dir
        self.cfg = config or ArenaJudgeConfig()
        self.auditor = auditor or QuantFlawAuditor()
        self.training_paused: bool = False
        self.generation_counter: int = 1
        self.manifests: Dict[str, AlphaGenerationManifest] = {}
        self.elo_history: List[Dict[str, str]] = []
        self.champion_history: List[str] = []
        self.peak_elo: Decimal = Decimal("1200.00")

        # Seed ALPHA_Gen_1 Champion
        self._nets: Dict[str, AlphaPolicyValueNet] = {}
        seed_net = AlphaPolicyValueNet()
        seed_id = "ALPHA_Gen_1"
        self._nets[seed_id] = seed_net
        seed_manifest = AlphaGenerationManifest(
            generation_id=seed_id,
            parent_id=None,
            created_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            checkpoint_path=os.path.join(self.checkpoint_dir, f"{seed_id}.pt"),
            status=GenerationStatus.CHAMPION,
            elo_rating=Decimal("1200.00"),
            matches_played=0,
            oos_expectancy_pct=ZERO,
            oos_sortino=ZERO,
            oos_max_drawdown=ZERO,
            oos_trade_count=0,
            stress_1_5x_expectancy_pct=ZERO,
            judge_score=ZERO,
            policy_entropy=Decimal("1.0000"),
            value_calibration_rmse=ZERO,
            live_paper_parity_pct=Decimal("100.00"),
            auditor_certified=True,
        )
        self.manifests[seed_id] = seed_manifest
        self.active_champion_id: str = seed_id
        self.champion_history.append(seed_id)
        self.elo_history.append({"generation_id": seed_id, "elo": "1200.00", "judge_score": "0"})

    def _assert_pc_only(self) -> None:
        if not self.cfg.pc_only_enforcement:
            return
        tag = os.environ.get("KRONOS_INSTANCE_TAG", "PC").strip().upper()
        if tag == "AWS":
            raise RuntimeError(
                "ALPHA Self-Play training is strictly forbidden on AWS EC2 (Lesson #23). "
                "Train offline on PC and deploy certified checkpoints."
            )

    def pause_training(self) -> None:
        self.training_paused = True

    def resume_training(self) -> None:
        self.training_paused = False

    def get_active_champion(self) -> Tuple[AlphaGenerationManifest, AlphaPolicyValueNet]:
        return self.manifests[self.active_champion_id], self._nets[self.active_champion_id]

    def spawn_and_train_challenger(
        self,
        replay_buffer: AlphaReplayBuffer,
        epochs: int = 6,
        seed: Optional[int] = None,
    ) -> Tuple[str, AlphaPolicyValueNet]:
        """Clones current Champion weights and trains ALPHA_Gen_N+1 offline on replay buffer."""
        self._assert_pc_only()
        if self.training_paused:
            raise RuntimeError("ALPHA training is currently PAUSED via dashboard control.")

        self.generation_counter += 1
        challenger_id = f"ALPHA_Gen_{self.generation_counter}"
        _, champ_net = self.get_active_champion()

        challenger_net = AlphaPolicyValueNet(
            state_dim=champ_net.state_dim,
            hidden_dim=champ_net.hidden_dim,
            action_dim=champ_net.action_dim,
        )
        challenger_net.load_state_dict(champ_net.state_dict())

        records = replay_buffer.get_records()
        if records:
            challenger_net.train_on_records(records, epochs=epochs, seed=seed)

        self._nets[challenger_id] = challenger_net
        return challenger_id, challenger_net

    def pit_challenger_vs_champion(
        self,
        challenger_id: str,
        challenger_net: AlphaPolicyValueNet,
        folds: Sequence[WalkForwardFold],
        fold_evaluator: Callable[[str, AlphaPolicyValueNet, WalkForwardFold], List[FleetTradeRecord]],
        live_paper_parity_pct: Decimal = Decimal("100.00"),
        save_checkpoints: bool = False,
    ) -> ArenaMatchResult:
        """
        Runs head-to-head Purged & Embargoed Walk-Forward tournament between Challenger and Champion.
        """
        self._assert_pc_only()
        champ_manifest, champ_net = self.get_active_champion()
        champ_id = champ_manifest.generation_id

        fold_pairs: List[Tuple[FoldJudgeScore, FoldJudgeScore]] = []
        ch_scores: List[Decimal] = []
        cp_scores: List[Decimal] = []
        deltas: List[float] = []
        all_ch_val: List[FleetTradeRecord] = []

        max_streak = 0
        streak = 0

        for fold in folds:
            cp_raw = fold_evaluator(champ_id, champ_net, fold)
            ch_raw = fold_evaluator(challenger_id, challenger_net, fold)

            # Enforce zero label leakage strictly across every fold
            cp_samples = [
                SimulatedTradeSample(
                    r.symbol, r.side, r.entry_bar_idx, r.exit_bar_idx,
                    r.entry_price, r.stop_loss, r.take_profit, r.exit_price, r.net_return_pct, r.notional_usd,
                )
                for r in cp_raw
            ]
            ch_samples = [
                SimulatedTradeSample(
                    r.symbol, r.side, r.entry_bar_idx, r.exit_bar_idx,
                    r.entry_price, r.stop_loss, r.take_profit, r.exit_price, r.net_return_pct, r.notional_usd,
                )
                for r in ch_raw
            ]
            cp_tr, cp_va = split_samples_purged(cp_samples, fold)
            ch_tr, ch_va = split_samples_purged(ch_samples, fold)
            if not verify_zero_leakage(cp_tr, cp_va, fold.purge_bars, fold.embargo_bars):
                raise RuntimeError(f"Leakage detected in Champion fold {fold.fold_index}.")
            if not verify_zero_leakage(ch_tr, ch_va, fold.purge_bars, fold.embargo_bars):
                raise RuntimeError(f"Leakage detected in Challenger fold {fold.fold_index}.")

            # Keep strictly in-fold validation FleetTradeRecords
            cp_val_recs = [
                r for r in cp_raw if r.entry_bar_idx >= fold.val_bar_start and r.exit_bar_idx <= fold.val_bar_end
            ]
            ch_val_recs = [
                r for r in ch_raw if r.entry_bar_idx >= fold.val_bar_start and r.exit_bar_idx <= fold.val_bar_end
            ]
            all_ch_val.extend(ch_val_recs)

            _, cp_rmse = champ_net.evaluate_diagnostics(cp_val_recs)
            _, ch_rmse = challenger_net.evaluate_diagnostics(ch_val_recs)

            cp_fs = score_generation_on_fold(champ_id, fold, cp_val_recs, cp_rmse, self.cfg, self.auditor)
            ch_fs = score_generation_on_fold(challenger_id, fold, ch_val_recs, ch_rmse, self.cfg, self.auditor)
            fold_pairs.append((cp_fs, ch_fs))
            cp_scores.append(cp_fs.judge_score)
            ch_scores.append(ch_fs.judge_score)
            deltas.append(float(ch_fs.judge_score - cp_fs.judge_score))

            # Sign-safe >10% beat + positive stress expectancy check per fold
            beat = False
            if ch_fs.auditor_valid and ch_fs.judge_score > ZERO and ch_fs.stress_1_5x_expectancy_pct > ZERO:
                if cp_fs.judge_score > ZERO:
                    beat = ch_fs.judge_score > (cp_fs.judge_score * (ONE + self.cfg.min_oos_improvement_ratio))
                else:
                    beat = ch_fs.judge_score > self.cfg.min_oos_improvement_ratio

            if beat:
                streak += 1
                max_streak = max(max_streak, streak)
            else:
                streak = 0

        k = max(1, len(fold_pairs))
        ch_mean = (sum(ch_scores, ZERO) / Decimal(k)).quantize(Q4, rounding=ROUND_HALF_UP)
        cp_mean = (sum(cp_scores, ZERO) / Decimal(k)).quantize(Q4, rounding=ROUND_HALF_UP)

        # Paired fold significance (t-stat over fold deltas)
        mean_d = sum(deltas) / k
        if k >= 2:
            var_d = sum((d - mean_d) ** 2 for d in deltas) / (k - 1)
            se_d = math.sqrt(var_d / k)
            if se_d <= 1e-9:
                t_stat_f = 9.99 if mean_d > 0 else (-9.99 if mean_d < 0 else 0.0)
            else:
                t_stat_f = max(-9.99, min(9.99, mean_d / se_d))
        else:
            t_stat_f = 0.0
        paired_t = Decimal(str(round(t_stat_f, 4))).quantize(Q4, rounding=ROUND_HALF_UP)

        all_ch_valid = (
            len(fold_pairs) >= self.cfg.min_consecutive_folds
            and all(ch_f.auditor_valid for _, ch_f in fold_pairs)
            and all(ch_f.stress_1_5x_expectancy_pct > ZERO for _, ch_f in fold_pairs)
        )
        promoted = (
            all_ch_valid
            and max_streak >= self.cfg.min_consecutive_folds
            and paired_t >= self.cfg.min_paired_t_stat
        )

        # Zero-sum continuous-margin ELO update
        ch_start_elo = champ_manifest.elo_rating  # Challenger inherits parent ELO seed
        new_ch_elo, new_cp_elo, _ = compute_elo_update(
            challenger_elo=ch_start_elo,
            champion_elo=champ_manifest.elo_rating,
            challenger_score=ch_mean,
            champion_score=cp_mean,
            challenger_matches=0,
            challenger_disqualified=not all_ch_valid,
            cfg=self.cfg,
        )

        ch_ent, ch_rmse_all = challenger_net.evaluate_diagnostics(all_ch_val)
        mean_exp = (
            sum((ch_f.net_expectancy_pct for _, ch_f in fold_pairs), ZERO) / Decimal(k)
        ).quantize(Q4, rounding=ROUND_HALF_UP)
        mean_stress = (
            sum((ch_f.stress_1_5x_expectancy_pct for _, ch_f in fold_pairs), ZERO) / Decimal(k)
        ).quantize(Q4, rounding=ROUND_HALF_UP)
        mean_sortino = (
            sum((ch_f.net_sortino for _, ch_f in fold_pairs), ZERO) / Decimal(k)
        ).quantize(Q4, rounding=ROUND_HALF_UP)
        worst_dd = max((ch_f.max_drawdown for _, ch_f in fold_pairs), default=ZERO)
        total_trades = sum(ch_f.trade_count for _, ch_f in fold_pairs)

        ckpt_path = os.path.join(self.checkpoint_dir, f"{challenger_id}.pt")
        if save_checkpoints and promoted:
            challenger_net.save_checkpoint(ckpt_path)

        ch_manifest = AlphaGenerationManifest(
            generation_id=challenger_id,
            parent_id=champ_id,
            created_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            checkpoint_path=ckpt_path,
            status=GenerationStatus.CHAMPION if promoted else GenerationStatus.CHALLENGER,
            elo_rating=new_ch_elo,
            matches_played=1,
            oos_expectancy_pct=mean_exp,
            oos_sortino=mean_sortino,
            oos_max_drawdown=worst_dd,
            oos_trade_count=total_trades,
            stress_1_5x_expectancy_pct=mean_stress,
            judge_score=ch_mean,
            policy_entropy=ch_ent,
            value_calibration_rmse=ch_rmse_all,
            live_paper_parity_pct=live_paper_parity_pct,
            auditor_certified=all_ch_valid,
        )

        # Update Champion manifest ELO & status
        updated_champ = AlphaGenerationManifest(
            **{
                **champ_manifest.__dict__,
                "elo_rating": new_cp_elo,
                "matches_played": champ_manifest.matches_played + 1,
                "status": GenerationStatus.ROLLED_BACK if promoted else GenerationStatus.CHAMPION,
            }
        )
        self.manifests[champ_id] = updated_champ
        self.manifests[challenger_id] = ch_manifest
        self._nets[challenger_id] = challenger_net

        is_new_elo_high = False
        if promoted:
            self.active_champion_id = challenger_id
            self.champion_history.append(challenger_id)
            if new_ch_elo > self.peak_elo:
                self.peak_elo = new_ch_elo
                is_new_elo_high = True
            reason = f"PROMOTED:{challenger_id}_BEAT_{champ_id}(streak={max_streak},t={paired_t})"
        else:
            if not all_ch_valid:
                bad_reasons = [ch_f.reason for _, ch_f in fold_pairs if not ch_f.auditor_valid]
                reason = f"REJECTED:AUDITOR_OR_STRESS_FAIL({','.join(bad_reasons) or 'STRESS_1.5X<=0'})"
            else:
                reason = f"REJECTED:INSUFFICIENT_OOS_EDGE(streak={max_streak},t={paired_t})"

        self.elo_history.append(
            {"generation_id": challenger_id, "elo": str(new_ch_elo), "judge_score": str(ch_mean), "promoted": str(promoted)}
        )

        return ArenaMatchResult(
            challenger_id=challenger_id,
            champion_id=champ_id,
            promoted=promoted,
            consecutive_beats=max_streak,
            paired_t_stat=paired_t,
            challenger_mean_score=ch_mean,
            champion_mean_score=cp_mean,
            challenger_new_elo=new_ch_elo,
            champion_new_elo=new_cp_elo,
            is_new_elo_high=is_new_elo_high,
            reason=reason,
            challenger_manifest=ch_manifest,
            fold_scores=fold_pairs,
        )

    def quarantine_generation(self, gen_id: str) -> AlphaGenerationManifest:
        """One-click Quarantine control: isolates a generation and rolls back if it was Champion."""
        if gen_id not in self.manifests:
            raise KeyError(f"Unknown generation: {gen_id}")
        old = self.manifests[gen_id]
        quarantined = AlphaGenerationManifest(**{**old.__dict__, "status": GenerationStatus.QUARANTINED})
        self.manifests[gen_id] = quarantined
        if self.active_champion_id == gen_id:
            self.rollback_generation()
        return quarantined

    def rollback_generation(self, target_gen_id: Optional[str] = None) -> AlphaGenerationManifest:
        """One-click Rollback control: restores prior certified non-quarantined Champion."""
        if target_gen_id is not None:
            if target_gen_id not in self.manifests:
                raise KeyError(f"Unknown rollback target: {target_gen_id}")
            if self.manifests[target_gen_id].status == GenerationStatus.QUARANTINED:
                raise ValueError(f"Cannot rollback to quarantined generation {target_gen_id}.")
            chosen_id = target_gen_id
        else:
            candidates = [
                gid
                for gid in reversed(self.champion_history)
                if gid != self.active_champion_id
                and self.manifests[gid].status != GenerationStatus.QUARANTINED
            ]
            if not candidates:
                return self.manifests[self.active_champion_id]
            chosen_id = candidates[0]

        prev_id = self.active_champion_id
        if prev_id in self.manifests and self.manifests[prev_id].status == GenerationStatus.CHAMPION:
            self.manifests[prev_id] = AlphaGenerationManifest(
                **{**self.manifests[prev_id].__dict__, "status": GenerationStatus.ROLLED_BACK}
            )
        self.manifests[chosen_id] = AlphaGenerationManifest(
            **{**self.manifests[chosen_id].__dict__, "status": GenerationStatus.CHAMPION}
        )
        self.active_champion_id = chosen_id
        return self.manifests[chosen_id]
