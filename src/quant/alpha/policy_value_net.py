"""
src/quant/alpha/policy_value_net.py — ALPHA Brain A: AlphaZero-Style Policy + Value Network.

Pure neural decision learner with ZERO hardcoded trading rules:
- Consumes normalized 18-dim AlphaStateTensor.
- Outputs Policy(a|s) over 5 discrete actions [HOLD, ENTER_LONG, ENTER_SHORT, SCALE_OUT, EXIT_FLAT]
  and Value(s) = predicted friction-adjusted net return in [-0.10, +0.10].
- Trains offline on provenance- & cluster-weighted fleet experiences using advantage-weighted
  policy regression + value MSE + entropy regularization.
- Saves/loads checkpoints strictly under candidates/alpha_gens/ (AGENTS.md Invariant #3).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
import os
from typing import Dict, List, Optional, Sequence, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F

# Prevent catastrophic OpenMP thread-pool spinlock contention on tiny (B, 18) CPU tensors
if not torch.cuda.is_available():
    try:
        torch.set_num_threads(1)
    except Exception:
        pass

from src.quant.alpha.schemas import (
    ACTION_DIM,
    AlphaAction,
    AlphaStateTensor,
    FleetTradeRecord,
    STATE_DIM,
)


Q4 = Decimal("0.0001")
LOG_ACTION_DIM = math.log(ACTION_DIM)


@dataclass(frozen=True)
class PolicyValueInference:
    """Single-step neural inference output from ALPHA Brain A."""
    action: AlphaAction
    action_probs: Dict[str, Decimal]
    predicted_value_pct: Decimal        # Predicted friction-adjusted net return
    policy_entropy: Decimal             # Normalized entropy in [0.0, 1.0] (1=max explore, 0=mastery)


class AlphaPolicyValueNet(nn.Module):
    """Compact CPU-friendly Policy + Value MLP (no hardcoded signal rules)."""

    def __init__(self, state_dim: int = STATE_DIM, hidden_dim: int = 64, action_dim: int = ACTION_DIM):
        super().__init__()
        self.state_dim = state_dim
        self.hidden_dim = hidden_dim
        self.action_dim = action_dim

        self.trunk = nn.Sequential(
            nn.Linear(state_dim, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.SiLU(),
            nn.Linear(hidden_dim, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.SiLU(),
        )
        self.policy_head = nn.Linear(hidden_dim, action_dim)
        self.value_head = nn.Linear(hidden_dim, 1)

    def forward(self, x: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        """
        Args:
            x: float32 tensor of shape (B, STATE_DIM)
        Returns:
            (policy_logits [B, 5], value_pred [B, 1] in [-0.10, +0.10])
        """
        h = self.trunk(x)
        logits = self.policy_head(h)
        value = torch.tanh(self.value_head(h)) * 0.10
        return logits, value

    @torch.no_grad()
    def predict(self, state: AlphaStateTensor, deterministic: bool = True) -> PolicyValueInference:
        """Runs fast CPU inference on a single AlphaStateTensor."""
        self.eval()
        vec = state.to_vector()
        x = torch.tensor([vec], dtype=torch.float32)
        logits, val = self.forward(x)
        probs_t = F.softmax(logits, dim=-1)[0]
        probs_list = [float(p) for p in probs_t.tolist()]

        if deterministic:
            action_idx = int(torch.argmax(probs_t).item())
        else:
            action_idx = int(torch.multinomial(probs_t, num_samples=1).item())

        raw_ent = -sum(p * math.log(max(p, 1e-12)) for p in probs_list)
        norm_ent = max(0.0, min(1.0, raw_ent / LOG_ACTION_DIM))

        probs_map = {
            AlphaAction(i).name: Decimal(str(round(probs_list[i], 4))).quantize(Q4, rounding=ROUND_HALF_UP)
            for i in range(self.action_dim)
        }
        val_dec = Decimal(str(round(float(val[0, 0].item()), 6))).quantize(Q4, rounding=ROUND_HALF_UP)
        ent_dec = Decimal(str(round(norm_ent, 4))).quantize(Q4, rounding=ROUND_HALF_UP)

        return PolicyValueInference(
            action=AlphaAction(action_idx),
            action_probs=probs_map,
            predicted_value_pct=val_dec,
            policy_entropy=ent_dec,
        )

    @torch.no_grad()
    def evaluate_diagnostics(self, records: Sequence[FleetTradeRecord]) -> Tuple[Decimal, Decimal]:
        """
        Computes Neural Mastery Parametrics over a dataset:
          - Mean Normalized Policy Entropy in [0, 1]
          - Value Calibration RMSE between Value(s) and realized net_return_pct
        """
        if not records:
            return Decimal("1.0000"), Decimal("0.0000")
        self.eval()
        x = torch.tensor([r.state_vector for r in records], dtype=torch.float32)
        y_true = torch.tensor([float(r.net_return_pct) for r in records], dtype=torch.float32)
        logits, val = self.forward(x)
        probs = F.softmax(logits, dim=-1).clamp(min=1e-12)
        ent = -(probs * torch.log(probs)).sum(dim=-1) / LOG_ACTION_DIM
        mean_ent = float(ent.mean().item())
        rmse = float(torch.sqrt(torch.mean((val.squeeze(-1) - y_true) ** 2)).item())
        return (
            Decimal(str(round(max(0.0, min(1.0, mean_ent)), 4))).quantize(Q4, rounding=ROUND_HALF_UP),
            Decimal(str(round(max(0.0, rmse), 6))).quantize(Q4, rounding=ROUND_HALF_UP),
        )

    def train_on_records(
        self,
        records: Sequence[FleetTradeRecord],
        epochs: int = 8,
        lr: float = 1e-3,
        advantage_beta: float = 0.01,
        entropy_coef: float = 0.01,
        seed: Optional[int] = None,
    ) -> Dict[str, float]:
        """
        Offline advantage-weighted Policy + Value training on provenance/cluster-weighted records.
        """
        if not records:
            return {"loss": 0.0, "policy_loss": 0.0, "value_loss": 0.0}

        if seed is not None:
            torch.manual_seed(seed)

        self.train()
        params = [p for p in self.parameters() if p.requires_grad]
        # Exact decoupled AdamW update (avoids PyTorch 2.10/Py3.14 torch.optim._dynamo lazy stall)
        m_state = [torch.zeros_like(p) for p in params]
        v_state = [torch.zeros_like(p) for p in params]
        beta1, beta2, eps, weight_decay = 0.9, 0.999, 1e-8, 1e-4

        x = torch.tensor([r.state_vector for r in records], dtype=torch.float32)
        returns = torch.tensor([float(r.net_return_pct) for r in records], dtype=torch.float32)
        weights = torch.tensor([max(0.0, float(r.effective_weight)) for r in records], dtype=torch.float32)

        # AlphaZero Counterfactual Policy Targets:
        # - Net-profitable trades (return > 0) reinforce the taken action (ENTER_LONG / ENTER_SHORT / HOLD).
        # - Losing or fee-killed trades (return <= 0) teach counterfactual HOLD (0) so ALPHA learns
        #   explicitly when to VETO losing setups instead of blindly imitating losses!
        target_actions = torch.tensor(
            [
                int(r.action_taken) if float(r.net_return_pct) > 0.0 else int(AlphaAction.HOLD)
                for r in records
            ],
            dtype=torch.long,
        )

        w_sum = float(weights.sum().item())
        if w_sum <= 0.0:
            return {"loss": 0.0, "policy_loss": 0.0, "value_loss": 0.0}
        norm_w = weights / w_sum

        # Emphasize decisive real wins/losses over flat noise while preserving provenance weights
        mag_boost = 1.0 + torch.clamp(torch.abs(returns) / max(advantage_beta, 1e-4), min=0.0, max=3.0)
        pol_w = norm_w * mag_boost
        pol_w = pol_w / pol_w.sum().clamp(min=1e-8)

        last_loss = 0.0
        last_p_loss = 0.0
        last_v_loss = 0.0

        for step_idx in range(1, max(1, epochs) + 1):
            for p in params:
                if p.grad is not None:
                    p.grad.zero_()
            logits, val_pred = self.forward(x)
            val_s = val_pred.squeeze(-1)

            # Value Smooth-L1 loss in percentage-point units (fixes 10,000x gradient scale imbalance
            # vs raw fractional MSE so Value(s) calibrates strongly alongside Policy(a|s)).
            v_loss = torch.sum(
                norm_w * F.smooth_l1_loss(val_s * 100.0, returns * 100.0, reduction="none", beta=0.5)
            )

            ce = F.cross_entropy(logits, target_actions, reduction="none")
            p_loss = torch.sum(pol_w * ce)

            probs = F.softmax(logits, dim=-1).clamp(min=1e-12)
            entropy = -(probs * torch.log(probs)).sum(dim=-1).mean()

            loss = p_loss + v_loss - (entropy_coef * entropy)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, max_norm=1.0)

            with torch.no_grad():
                b1_corr = 1.0 - (beta1 ** step_idx)
                b2_corr = 1.0 - (beta2 ** step_idx)
                for p, m, v in zip(params, m_state, v_state):
                    if p.grad is None:
                        continue
                    g = p.grad
                    m.mul_(beta1).add_(g, alpha=1.0 - beta1)
                    v.mul_(beta2).addcmul_(g, g, value=1.0 - beta2)
                    p.mul_(1.0 - lr * weight_decay)
                    m_hat = m / b1_corr
                    v_hat = v / b2_corr
                    p.addcdiv_(m_hat, v_hat.sqrt().add_(eps), value=-lr)

            last_loss = float(loss.item())
            last_p_loss = float(p_loss.item())
            last_v_loss = float(v_loss.item())

        self.eval()
        return {"loss": last_loss, "policy_loss": last_p_loss, "value_loss": last_v_loss}

    def save_checkpoint(self, path: str) -> str:
        """Saves weights strictly outside immutable HuggingFace base checkpoints."""
        norm_path = os.path.normpath(path)
        if "NeoQuasar" in norm_path:
            raise ValueError("AGENTS.md Invariant #3 violation: cannot write inside NeoQuasar checkpoints.")
        parent = os.path.dirname(norm_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        torch.save(
            {
                "state_dim": self.state_dim,
                "hidden_dim": self.hidden_dim,
                "action_dim": self.action_dim,
                "state_dict": self.state_dict(),
            },
            norm_path,
        )
        return norm_path

    @classmethod
    def load_checkpoint(cls, path: str) -> "AlphaPolicyValueNet":
        payload = torch.load(path, map_location="cpu", weights_only=True)
        net = cls(
            state_dim=int(payload["state_dim"]),
            hidden_dim=int(payload["hidden_dim"]),
            action_dim=int(payload["action_dim"]),
        )
        net.load_state_dict(payload["state_dict"])
        net.eval()
        return net
