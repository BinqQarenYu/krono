"""
src/quant/darwin/genome_archive.py — MAP-Elites Niche Champion & Shadow Genome Archive.

Maintains isolated specialist genomes per (BotSpecies, RegimeCell) for active niches
(CELL_A_TREND, CELL_B_RANGE, CELL_D_VOL_IMPULSE). Cell C is a hard no-trade shield;
NEON is strictly excluded. Persists atomically to JSON for PC->AWS read-only sync (Lesson #23).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from src.quant.darwin.audit_logger import DarwinAuditLogger
from src.quant.darwin.models import BotSpecies, NicheGenome, RegimeCell


ACTIVE_EVOLVABLE_CELLS = frozenset({
    RegimeCell.CELL_A_TREND,
    RegimeCell.CELL_B_RANGE,
    RegimeCell.CELL_D_VOL_IMPULSE,
})


@dataclass
class NicheSlot:
    """Holds the live champion and active shadow candidates for one (bot, cell) niche."""
    bot_species: BotSpecies
    niche_cell: RegimeCell
    champion: NicheGenome
    champion_oos_fitness: Decimal
    shadows: List[NicheGenome]
    promotion_count: int = 0


def default_champion_genome(bot: BotSpecies, cell: RegimeCell) -> NicheGenome:
    """Conservative, Lesson-#10-compliant seed genome for a (bot, cell) niche."""
    if cell == RegimeCell.CELL_A_TREND:
        return NicheGenome(
            genome_id=f"seed_{bot.value}_{cell.value}",
            bot_species=bot,
            niche_cell=cell,
            tau_x=Decimal("0.35"),
            tau_y=Decimal("0.55"),
            delta_x_in=Decimal("0.08"),
            delta_x_out=Decimal("0.06"),
            delta_y_in=Decimal("0.07"),
            delta_y_out=Decimal("0.05"),
            cooldown_bars=3,
            atr_stop_mult=Decimal("1.50"),
            atr_tp_mult=Decimal("2.50"),
            kelly_fraction=Decimal("0.15"),
        )
    if cell == RegimeCell.CELL_B_RANGE:
        return NicheGenome(
            genome_id=f"seed_{bot.value}_{cell.value}",
            bot_species=bot,
            niche_cell=cell,
            tau_x=Decimal("0.30"),
            tau_y=Decimal("0.50"),
            delta_x_in=Decimal("0.07"),
            delta_x_out=Decimal("0.05"),
            delta_y_in=Decimal("0.06"),
            delta_y_out=Decimal("0.05"),
            cooldown_bars=3,
            atr_stop_mult=Decimal("1.20"),
            atr_tp_mult=Decimal("2.00"),
            kelly_fraction=Decimal("0.12"),
        )
    return NicheGenome(
        genome_id=f"seed_{bot.value}_{cell.value}",
        bot_species=bot,
        niche_cell=RegimeCell.CELL_D_VOL_IMPULSE,
        tau_x=Decimal("0.42"),
        tau_y=Decimal("0.58"),
        delta_x_in=Decimal("0.08"),
        delta_x_out=Decimal("0.06"),
        delta_y_in=Decimal("0.07"),
        delta_y_out=Decimal("0.05"),
        cooldown_bars=4,
        atr_stop_mult=Decimal("1.60"),
        atr_tp_mult=Decimal("2.60"),
        kelly_fraction=Decimal("0.10"),
    )


class GenomeArchive:
    """MAP-Elites archive keyed by (BotSpecies, RegimeCell)."""

    def __init__(
        self,
        archive_path: Optional[str] = None,
        audit_logger: Optional[DarwinAuditLogger] = None,
    ):
        self.archive_path = archive_path
        self.audit = audit_logger or DarwinAuditLogger()
        self._slots: Dict[Tuple[BotSpecies, RegimeCell], NicheSlot] = {}
        self._init_default_niches()

    def _init_default_niches(self) -> None:
        habitat_map = {
            BotSpecies.MACRO_STORM: [RegimeCell.CELL_A_TREND],
            BotSpecies.APEX_SCALPER: [RegimeCell.CELL_A_TREND, RegimeCell.CELL_D_VOL_IMPULSE],
            BotSpecies.HVN_ABSORPTION: [RegimeCell.CELL_B_RANGE],
            BotSpecies.STALKING_TIGER: [RegimeCell.CELL_D_VOL_IMPULSE, RegimeCell.CELL_A_TREND],
        }
        for bot, cells in habitat_map.items():
            for cell in cells:
                seed = default_champion_genome(bot, cell)
                self._slots[(bot, cell)] = NicheSlot(
                    bot_species=bot,
                    niche_cell=cell,
                    champion=seed,
                    champion_oos_fitness=Decimal("0"),
                    shadows=[],
                )

    def get_champion(self, bot: BotSpecies, cell: RegimeCell) -> Optional[NicheGenome]:
        slot = self._slots.get((bot, cell))
        return slot.champion if slot else None

    def get_slot(self, bot: BotSpecies, cell: RegimeCell) -> Optional[NicheSlot]:
        return self._slots.get((bot, cell))

    def register_shadow(self, genome: NicheGenome) -> None:
        if genome.niche_cell not in ACTIVE_EVOLVABLE_CELLS:
            raise ValueError(f"Cannot register shadow genome for non-evolvable cell {genome.niche_cell}.")
        key = (genome.bot_species, genome.niche_cell)
        slot = self._slots.get(key)
        if slot is None:
            slot = NicheSlot(
                bot_species=genome.bot_species,
                niche_cell=genome.niche_cell,
                champion=default_champion_genome(genome.bot_species, genome.niche_cell),
                champion_oos_fitness=Decimal("0"),
                shadows=[],
            )
            self._slots[key] = slot
        slot.shadows = [s for s in slot.shadows if s.genome_id != genome.genome_id]
        slot.shadows.append(genome)

    def promote_shadow(
        self,
        shadow: NicheGenome,
        oos_fitness: Decimal,
        consecutive_fold_beats: int,
        reason: str = "WALK_FORWARD_PROMOTION",
    ) -> NicheSlot:
        """Promotes a verified shadow genome to live champion for its niche."""
        key = (shadow.bot_species, shadow.niche_cell)
        slot = self._slots.get(key)
        if slot is None:
            raise KeyError(f"Niche slot {key} does not exist.")

        old_id = slot.champion.genome_id
        old_fit = slot.champion_oos_fitness
        slot.champion = shadow
        slot.champion_oos_fitness = oos_fitness
        slot.promotion_count += 1
        slot.shadows = [s for s in slot.shadows if s.genome_id != shadow.genome_id]

        self.audit.emit(
            "GENOME_PROMOTED",
            {
                "bot_species": shadow.bot_species.value,
                "niche_cell": shadow.niche_cell.value,
                "old_champion_id": old_id,
                "old_fitness": old_fit,
                "new_champion_id": shadow.genome_id,
                "new_fitness": oos_fitness,
                "consecutive_fold_beats": consecutive_fold_beats,
                "reason": reason,
            },
        )
        if self.archive_path:
            self.save()
        return slot

    def save(self, path: Optional[str] = None) -> str:
        target = path or self.archive_path
        if not target:
            raise ValueError("No archive_path configured for GenomeArchive.save().")
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload: Dict[str, Any] = {"niches": {}}
        for (bot, cell), slot in self._slots.items():
            k = f"{bot.value}:{cell.value}"
            payload["niches"][k] = {
                "champion": slot.champion.to_dict(),
                "champion_oos_fitness": str(slot.champion_oos_fitness),
                "promotion_count": slot.promotion_count,
                "shadows": [s.to_dict() for s in slot.shadows],
            }
        tmp = f"{target}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        os.replace(tmp, target)
        return target

    @classmethod
    def load(cls, path: str, audit_logger: Optional[DarwinAuditLogger] = None) -> "GenomeArchive":
        archive = cls(archive_path=path, audit_logger=audit_logger)
        if not os.path.exists(path):
            return archive
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for key_str, entry in raw.get("niches", {}).items():
            bot_s, cell_s = key_str.split(":")
            bot = BotSpecies(bot_s)
            cell = RegimeCell(cell_s)
            champ = cls._genome_from_dict(entry["champion"])
            shadows = [cls._genome_from_dict(sd) for sd in entry.get("shadows", [])]
            archive._slots[(bot, cell)] = NicheSlot(
                bot_species=bot,
                niche_cell=cell,
                champion=champ,
                champion_oos_fitness=Decimal(str(entry.get("champion_oos_fitness", "0"))),
                shadows=shadows,
                promotion_count=int(entry.get("promotion_count", 0)),
            )
        return archive

    @staticmethod
    def _genome_from_dict(d: Dict[str, Any]) -> NicheGenome:
        return NicheGenome(
            genome_id=str(d["genome_id"]),
            bot_species=BotSpecies(d["bot_species"]),
            niche_cell=RegimeCell(d["niche_cell"]),
            tau_x=Decimal(str(d["tau_x"])),
            tau_y=Decimal(str(d["tau_y"])),
            delta_x_in=Decimal(str(d["delta_x_in"])),
            delta_x_out=Decimal(str(d["delta_x_out"])),
            delta_y_in=Decimal(str(d["delta_y_in"])),
            delta_y_out=Decimal(str(d["delta_y_out"])),
            cooldown_bars=int(d["cooldown_bars"]),
            atr_stop_mult=Decimal(str(d["atr_stop_mult"])),
            atr_tp_mult=Decimal(str(d["atr_tp_mult"])),
            kelly_fraction=Decimal(str(d["kelly_fraction"])),
        )
