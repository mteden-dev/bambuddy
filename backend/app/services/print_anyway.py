"""Print Anyway holds for the spools it was given for (fork).

"Print Anyway" (``PrintQueueItem.skip_filament_check``) answers the filament
check for one state of the printer: the spools that were in the trays then. It
used to hold for good, so a job queued with it ran whenever its turn came,
whatever the trays held by then. 12.12.2026 on 004: two FDE plates were queued
at 09:19 with Print Anyway for a spool with 60 g in A3. The first ran out
halfway; the spool was gone, A3 stood empty, and when the plate was cleared at
20:30 the second went out to the empty tray all the same.

So the queue notes, the first time it sees the answer, which spool is in each
tray the plate prints (``print_anyway_spools``), and takes the answer back when
one of those trays is empty or holds another spool. The job is then judged as
any other: held for the filament it has no tray for, staged for a spool too
light, sent when the new spool is enough. A tray empty when the answer was
given is not in the note: loading it is what that answer waited for.

The note is cleared whenever the answer, the mapping or the printer changes
(``install_hooks``), and taken again on the next pass, so it never speaks for
another mapping than the one it was taken for.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.utils.tray_ids import TrayLayout

# The columns whose change makes the note speak for something else.
_NOTE_INPUTS = ("skip_filament_check", "ams_mapping", "printer_id")


def printed_trays(required: Iterable[Mapping], mapping: list) -> list[int]:
    """The trays ``mapping`` gives the slots the plate prints, in slot order, each once."""
    trays: list[int] = []
    for req in required:
        slot_id = req.get("slot_id") or 0
        if not isinstance(slot_id, int) or slot_id <= 0 or slot_id > len(mapping):
            continue
        tray = mapping[slot_id - 1]
        if isinstance(tray, int) and not isinstance(tray, bool) and tray >= 0 and tray not in trays:
            trays.append(tray)
    return trays


async def spools_in_trays(
    db: AsyncSession, printer_id: int, trays: Iterable[int], layout: TrayLayout, *, spoolman: bool
) -> dict[int, int | None]:
    """The spool assigned to each of ``trays`` now: its inventory id (Spoolman's in Spoolman mode), or None."""
    wanted = {layout.slot_key(tray): tray for tray in trays}
    found: dict[int, int | None] = dict.fromkeys(wanted.values())
    if not wanted:
        return found
    if spoolman:
        rows = await db.execute(
            select(
                SpoolmanSlotAssignment.ams_id, SpoolmanSlotAssignment.tray_id, SpoolmanSlotAssignment.spoolman_spool_id
            ).where(SpoolmanSlotAssignment.printer_id == printer_id)
        )
    else:
        rows = await db.execute(
            select(SpoolAssignment.ams_id, SpoolAssignment.tray_id, SpoolAssignment.spool_id).where(
                SpoolAssignment.printer_id == printer_id
            )
        )
    for ams_id, tray_id, spool_id in rows.all():
        tray = wanted.get((ams_id, tray_id))
        if tray is not None:
            found[tray] = spool_id
    return found


def dump_note(printer_id: int, spools: Mapping[int, int | None]) -> str:
    """The ``print_anyway_spools`` value for ``spools`` on ``printer_id``."""
    return json.dumps({"printer_id": printer_id, "trays": {str(tray): spool for tray, spool in spools.items()}})


def load_note(raw: str | None, printer_id: int | None) -> dict[int, int | None] | None:
    """The trays and spools noted for ``printer_id``, or None when there is no usable note for it."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if data.get("printer_id") != printer_id:
            return None
        return {int(tray): (int(spool) if spool is not None else None) for tray, spool in data["trays"].items()}
    except (json.JSONDecodeError, TypeError, ValueError, KeyError, AttributeError):
        return None


def taken_back(
    noted: Mapping[int, int | None],
    loaded: set[int],
    spools_now: Mapping[int, int | None],
    layout: TrayLayout,
    label: Callable[[int], str],
) -> list[str]:
    """Why the answer no longer holds: each noted tray now empty or holding another spool.

    ``loaded`` are the trays the printer reports a filament in. An external
    spool is not judged empty by that: it can be loaded without its filament
    set. Empty when every noted tray still holds the spool it held.
    """
    reasons: list[str] = []
    for tray, spool in noted.items():
        if tray not in loaded and not layout.is_external(tray):
            reasons.append(f"{label(tray)} is empty")
        elif spools_now.get(tray) != spool:
            reasons.append(f"{label(tray)} holds another spool")
    return reasons


def _forget_note(target: PrintQueueItem, value, oldvalue, _initiator) -> None:
    if value != oldvalue:
        target.print_anyway_spools = None


def install_hooks() -> None:
    """Clear the note whenever what it was taken for changes (idempotent)."""
    for name in _NOTE_INPUTS:
        attribute = getattr(PrintQueueItem, name)
        if not event.contains(attribute, "set", _forget_note):
            event.listen(attribute, "set", _forget_note)


install_hooks()
