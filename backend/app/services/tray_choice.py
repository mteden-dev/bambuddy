"""Which of several matching trays a print takes, printer by printer (fork).

Upstream's matcher takes the first matching tray in slot order, or, with the
global "Prefer lowest remaining filament" setting, the emptiest one everywhere.
The farm wants a different rule on each kind of printer:

* ``EMPTIEST`` on a printer whose spools are pooled (the ``Tray`` printer tag,
  services/slot_spools) with AMS Filament Backup on: the emptiest matching spool
  first. Trays tolerate the backup switching to the next spool mid-print, so
  the remnants get printed instead of piling up.
* ``SMALLEST_FIT`` everywhere else: the smallest spool that holds the whole
  slot (its grams with the filament check's margin), so remnants still get used
  but a print never runs out and switches mid-way, which leaves a mark. Spools
  of unknown amount come next, in slot order, and spools that are too small
  last, the largest first: when nothing fits, the filament check holds the job.

In both orders an external spool without a spool on record goes after every
AMS tray. A P1S keeps reporting the last filament set for its external holder
whether anything hangs there or not (no presence bit), and no amount means no
check: on 2026-12-13 a 9x19 box on 003 went to that phantom black instead of
the 14 g left in A3 and failed with "External filament is missing". An AMS
tray of unknown amount is still a spool the AMS sees; this one may be nothing.
Where a bucket takes the nearest colour (a similar colour, and since #3917 the
fallbacks too), the matcher ranks it after every AMS tray of the bucket however
near its colour (``unproven_external``): the order alone only breaks ties there.

The amounts are the inventory's (``filament_deficit.build_slot_materials``), the
same the filament check weighs, so the tray picked here is the tray it checks.
Only the order among trays of one match bucket changes: a tray the file names
by its filament id, or an exact colour, still beats a closer amount.

The global setting keeps upstream's meaning: on, every printer with backup on
takes the emptiest spool (the scheduler's own sort runs instead of this one).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

EMPTIEST = "emptiest"
SMALLEST_FIT = "smallest_fit"


def mode_for(
    printer_id: int | None,
    pooled_printers: frozenset[int],
    backup: bool | None,
    *,
    prefer_lowest: bool = False,
) -> str:
    """The order a printer's matching trays are taken in.

    ``backup`` is the printer's AMS Filament Backup (None: not reported yet,
    taken as on, like upstream's gate). Without it the printer cannot move on to
    the next spool, so no printer drains its spools then.
    """
    if backup is False:
        return SMALLEST_FIT
    if prefer_lowest or printer_id in pooled_printers:
        return EMPTIEST
    return SMALLEST_FIT


@dataclass(frozen=True)
class TrayChoice:
    """How one printer orders the trays a filament slot could take."""

    mode: str
    # Global tray id -> grams left, where the inventory knows it.
    left: Mapping[int, float] = field(default_factory=dict)
    margin_pct: float = 0.0

    def need(self, req: dict) -> float | None:
        """The grams a slot needs on one spool, with the check's margin; None when the file has none."""
        grams = req.get("used_grams")
        if isinstance(grams, bool) or not isinstance(grams, (int, float)) or grams <= 0:
            return None
        return float(grams) * (1 + self.margin_pct / 100)

    def order(self, req: dict, available: list[dict]) -> list[dict]:
        """``available`` (in slot order) in the order this printer takes them for ``req``.

        A stable sort: trays that rank the same keep their slot order.
        """
        if self.mode == EMPTIEST:
            return sorted(available, key=self._emptiest_key)
        need = self.need(req)
        if need is None:
            return sorted(available, key=self.unproven_external)
        return sorted(available, key=lambda tray: self._fit_key(tray, need))

    def left_of(self, tray: dict) -> float | None:
        gtid = tray.get("global_tray_id")
        return self.left.get(gtid) if isinstance(gtid, int) else None

    def unproven_external(self, tray: dict) -> bool:
        """An external spool the inventory has no spool on: maybe only the filament last set for it."""
        return bool(tray.get("is_external")) and self.left_of(tray) is None

    def _emptiest_key(self, tray: dict) -> tuple[int, float]:
        # As upstream's prefer-lowest sort: known grams first, then the
        # printer's own per-cent for an RFID spool, then the unknown; an
        # external holder's per-cent is no reading (a P1S says 0), so it is last.
        if self.unproven_external(tray):
            return (3, 0.0)
        grams = self.left_of(tray)
        if grams is not None:
            return (0, grams)
        remain = tray.get("remain")
        if isinstance(remain, (int, float)) and not isinstance(remain, bool) and remain >= 0:
            return (1, float(remain))
        return (2, 0.0)

    def _fit_key(self, tray: dict, need: float) -> tuple[int, float]:
        if self.unproven_external(tray):
            return (3, 0.0)
        grams = self.left_of(tray)
        if grams is None:
            return (1, 0.0)
        if grams >= need:
            return (0, grams)
        return (2, -grams)

    def describe(self) -> dict[str, Any]:
        """For the decision trace."""
        return {"mode": self.mode, "margin_pct": self.margin_pct or None}


async def load(db: AsyncSession, printer_id: int, status: Any) -> TrayChoice | None:
    """The printer's tray order and the amounts on its trays; None when they cannot be read.

    None leaves upstream's slot order, which is what the matcher did before.
    """
    from backend.app.services.filament_deficit import build_slot_materials
    from backend.app.services.slot_spools import load_check_settings, pooled_printer_ids

    try:
        check = await load_check_settings(db)
        pooled = await pooled_printer_ids(db)
        left = {slot.global_tray_id: slot.remaining_grams for slot in await build_slot_materials(db, printer_id)}
    except Exception as exc:  # noqa: BLE001 - an order is a preference; the match goes on without it
        logger.debug("Could not read the tray order for printer %s: %s", printer_id, exc)
        return None
    backup = getattr(status, "ams_filament_backup", None)
    return TrayChoice(mode=mode_for(printer_id, pooled, backup), left=left, margin_pct=check.margin_pct)


async def describe_for(db: AsyncSession, printer_id: int, status: Any) -> dict[str, Any]:
    """What the print dialog needs to order trays as the scheduler will: the mode and the margin.

    Without the global setting: with it on, the dialog sorts as upstream does,
    as the scheduler then does too.
    """
    from backend.app.services.slot_spools import load_check_settings, pooled_printer_ids

    check = await load_check_settings(db)
    try:
        pooled = await pooled_printer_ids(db)
    except Exception as exc:  # noqa: BLE001 - not knowing the tag, the printer weighs one spool
        logger.debug("Could not read the printers that pool their spools: %s", exc)
        pooled = frozenset()
    backup = getattr(status, "ams_filament_backup", None) if status is not None else None
    mode = mode_for(printer_id, pooled, backup)
    return {"mode": mode, "margin_pct": check.margin_pct}
