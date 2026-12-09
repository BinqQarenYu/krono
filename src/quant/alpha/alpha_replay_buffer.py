"""
src/quant/alpha/alpha_replay_buffer.py — Fleet-Wide Provenance-Weighted Experience Replay Buffer.

Pools settled trades and counterfactual blocked 'Ghost Trades' across the Kronos fleet:
1. Sovereign Live Gold-Mine Authority: LIVE = 10x (12.5x on fee-killed wins & >=2% tail
   live residuals), REALISTIC_PAPER = 1x (auxiliary L2 exploration), GHOST_BLOCKED = 0.5x,
   LEGACY_PAPER = 0x (strictly quarantined & excluded from training).
2. Correlated Event Clustering: Groups simultaneous fleet losses in the same
   (15m time bucket, basket) into a single MarketEpisodeCluster, normalizing each
   member's effective weight by 1/m so one market shock counts as one lesson, not 30.
3. Niche Scoping: Queries strictly by (strategy_archetype, regime_cell, liquidity_tier)
   so trend and mean-reversion bots never contaminate each other.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.quant.darwin.models import RegimeCell
from src.quant.alpha.schemas import (
    FleetTradeRecord,
    MarketEpisodeCluster,
    PROVENANCE_WEIGHTS,
    TradeProvenance,
)


ZERO = Decimal("0")
Q6 = Decimal("0.000001")
Q2 = Decimal("0.01")


class AlphaReplayBuffer:
    """
    Fleet-wide experience replay buffer with provenance authority,
    correlated-loss clustering, and strict niche isolation.
    """

    def __init__(
        self,
        cluster_bucket_ms: int = 900_000,  # 15-minute episode window
        max_capacity: int = 50_000,
    ):
        if cluster_bucket_ms <= 0:
            raise ValueError("cluster_bucket_ms must be > 0.")
        self.cluster_bucket_ms = cluster_bucket_ms
        self.max_capacity = max_capacity

        self._records: Dict[str, FleetTradeRecord] = {}
        self._ordered_ids: List[str] = []
        self._quarantined_legacy: Dict[str, FleetTradeRecord] = {}
        self._clusters: Dict[str, MarketEpisodeCluster] = {}

    def ingest(self, record: FleetTradeRecord) -> Tuple[bool, str]:
        """
        Ingests a FleetTradeRecord (or blocked Ghost Trade).
        LEGACY_PAPER records are quarantined immediately and excluded from training.
        Correlated simultaneous losses are grouped into MarketEpisodeClusters.
        """
        if record.provenance == TradeProvenance.LEGACY_PAPER:
            record.base_weight = ZERO
            record.effective_weight = ZERO
            self._quarantined_legacy[record.record_id] = record
            return False, "QUARANTINED_LEGACY_PAPER"

        if record.record_id in self._records:
            return False, "DUPLICATE_RECORD_ID"

        base_w = PROVENANCE_WEIGHTS[record.provenance]
        # Sovereign Live Residual Emphasis: real exchange-settled LIVE fee-killed wins or
        # decisive >=2% live tail outcomes teach sharpest why real capital wins or loses.
        if record.provenance == TradeProvenance.LIVE and (
            record.fee_killed_win or abs(record.net_return_pct) >= Decimal("0.0200")
        ):
            base_w = (base_w * Decimal("1.25")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        record.base_weight = base_w
        self._records[record.record_id] = record
        self._ordered_ids.append(record.record_id)

        # Correlated loss clustering (same 15m bucket + correlated basket)
        if record.net_return_pct < ZERO:
            bucket_ms = (record.entry_ts_ms // self.cluster_bucket_ms) * self.cluster_bucket_ms
            basket_u = record.basket.upper()
            cluster_id = f"EP_{bucket_ms}_{basket_u}_LOSS"
            cluster = self._clusters.get(cluster_id)
            if cluster is None:
                cluster = MarketEpisodeCluster(
                    cluster_id=cluster_id,
                    time_bucket_ms=bucket_ms,
                    basket=basket_u,
                    direction_sign="LOSS",
                )
                self._clusters[cluster_id] = cluster

            cluster.member_record_ids.append(record.record_id)
            if record.symbol not in cluster.symbols:
                cluster.symbols.append(record.symbol)
            record.episode_cluster_id = cluster_id
            self._rebalance_cluster_weights(cluster)
        else:
            record.effective_weight = record.base_weight.quantize(Q6, rounding=ROUND_HALF_UP)

        # Bounded ring capacity eviction (oldest first)
        while len(self._ordered_ids) > self.max_capacity:
            oldest_id = self._ordered_ids.pop(0)
            old_rec = self._records.pop(oldest_id, None)
            if old_rec and old_rec.episode_cluster_id:
                cl = self._clusters.get(old_rec.episode_cluster_id)
                if cl and oldest_id in cl.member_record_ids:
                    cl.member_record_ids.remove(oldest_id)
                    if not cl.member_record_ids:
                        del self._clusters[old_rec.episode_cluster_id]
                    else:
                        self._rebalance_cluster_weights(cl)

        return True, "INGESTED"

    def _rebalance_cluster_weights(self, cluster: MarketEpisodeCluster) -> None:
        """Normalize every member in a correlated loss cluster by 1/m so one shock = one lesson."""
        m = Decimal(cluster.cluster_size)
        ret_sum = ZERO
        for rid in cluster.member_record_ids:
            rec = self._records.get(rid)
            if rec is None:
                continue
            rec.effective_weight = (rec.base_weight / m).quantize(Q6, rounding=ROUND_HALF_UP)
            ret_sum += rec.net_return_pct
        cluster.mean_net_return_pct = (ret_sum / m).quantize(Q6, rounding=ROUND_HALF_UP)

    def get_clusters(self) -> List[MarketEpisodeCluster]:
        return list(self._clusters.values())

    def get_records(
        self,
        strategy_archetype: Optional[str] = None,
        regime_cell: Optional[RegimeCell] = None,
        liquidity_tier: Optional[str] = None,
        include_ghosts: bool = True,
    ) -> List[FleetTradeRecord]:
        """Returns trainable (non-quarantined) records strictly scoped to the requested niche."""
        out: List[FleetTradeRecord] = []
        arch_u = strategy_archetype.upper() if strategy_archetype else None
        tier_u = liquidity_tier.upper() if liquidity_tier else None

        for rid in self._ordered_ids:
            rec = self._records[rid]
            if not include_ghosts and rec.provenance == TradeProvenance.GHOST_BLOCKED:
                continue
            if arch_u and rec.strategy_archetype.upper() != arch_u:
                continue
            if regime_cell is not None and rec.regime_cell != regime_cell:
                continue
            if tier_u and rec.liquidity_tier.upper() != tier_u:
                continue
            out.append(rec)
        return out

    def sample_weighted_batch(
        self,
        batch_size: int,
        strategy_archetype: Optional[str] = None,
        regime_cell: Optional[RegimeCell] = None,
        liquidity_tier: Optional[str] = None,
        seed: Optional[int] = None,
    ) -> List[FleetTradeRecord]:
        """Samples a provenance- & cluster-weighted training minibatch within a strict niche."""
        pool = self.get_records(
            strategy_archetype=strategy_archetype,
            regime_cell=regime_cell,
            liquidity_tier=liquidity_tier,
        )
        if not pool or batch_size <= 0:
            return []
        weights = [max(1e-9, float(r.effective_weight)) for r in pool]
        rng = random.Random(seed)
        return rng.choices(pool, weights=weights, k=batch_size)

    def provenance_summary(self) -> Dict[str, Any]:
        """Dashboard Quadrant-2 telemetry: provenance counts, weights, and cluster compression."""
        counts: Dict[str, int] = {p.value: 0 for p in TradeProvenance}
        eff_weights: Dict[str, Decimal] = {p.value: ZERO for p in TradeProvenance}
        for rec in self._records.values():
            counts[rec.provenance.value] += 1
            eff_weights[rec.provenance.value] += rec.effective_weight
        counts[TradeProvenance.LEGACY_PAPER.value] = len(self._quarantined_legacy)

        total_trainable = len(self._records)
        live_pct = (
            (Decimal(counts["LIVE"]) * Decimal("100") / Decimal(total_trainable)).quantize(Q2, rounding=ROUND_HALF_UP)
            if total_trainable > 0
            else ZERO
        )
        return {
            "total_trainable": total_trainable,
            "quarantined_legacy_count": len(self._quarantined_legacy),
            "episode_cluster_count": len(self._clusters),
            "counts": counts,
            "effective_weights": {k: str(v.quantize(Q2, rounding=ROUND_HALF_UP)) for k, v in eff_weights.items()},
            "live_share_pct": str(live_pct),
        }
