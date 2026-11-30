"""When a printer's print hours were last set by hand, and to what (fork).

Bambuddy counts a printer's hours itself: ``runtime_seconds`` grows while the
printer is connected and RUNNING, plus the baseline ``print_hours_offset``.
Prints from before the printer was added, and prints that ended while
Bambuddy was down or the printer offline, are missing from that count. The
printer keeps its own counter, which Bambuddy cannot read, so the user copies
it in: maintenance's ``set_printer_hours`` moves the offset so the total
matches, below Bambuddy's own count too.

This remembers when that was and the total it was set to, so the printer card
can say how old the number is and the queue's "Why?" can say the hours an
"Any model" job was ordered by came from the printer.

One settings row (``printer_hours_set``), which the official image ignores:
going back to it keeps the offset, and so the hours, as they were set.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.db_dialect import upsert_setting
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings

PRINTER_HOURS_SET_KEY = "printer_hours_set"


@dataclass(frozen=True)
class HoursSet:
    """The total a printer's hours were set to, and when (UTC)."""

    at: datetime
    total: float


def _parse(raw: str | None) -> dict[int, HoursSet]:
    if not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    parsed: dict[int, HoursSet] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        try:
            printer_id = int(key)
            at = datetime.fromisoformat(str(value["at"]))
            total = float(value["total"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(total):
            continue
        parsed[printer_id] = HoursSet(at if at.tzinfo else at.replace(tzinfo=timezone.utc), total)
    return parsed


async def read_hours_set(db: AsyncSession) -> dict[int, HoursSet]:
    """Every printer whose hours were set by hand, by printer id."""
    raw = (await db.execute(select(Settings.value).where(Settings.key == PRINTER_HOURS_SET_KEY))).scalar()
    return _parse(raw)


async def record_hours_set(db: AsyncSession, printer_id: int, total: float, at: datetime | None = None) -> HoursSet:
    """Remember that a printer's hours were just set to ``total``. The caller commits.

    Entries of printers deleted since are dropped on the way.
    """
    raw = (await db.execute(select(Settings.value).where(Settings.key == PRINTER_HOURS_SET_KEY))).scalar()
    existing = set((await db.execute(select(Printer.id))).scalars().all())
    stored = {pid: entry for pid, entry in _parse(raw).items() if pid in existing and pid != printer_id}
    entry = HoursSet(at or datetime.now(timezone.utc), float(total))
    stored[printer_id] = entry
    value = {
        str(pid): {"at": e.at.isoformat(timespec="seconds"), "total": round(e.total, 4)}
        for pid, e in sorted(stored.items())
    }
    await upsert_setting(db, Settings, PRINTER_HOURS_SET_KEY, json.dumps(value, separators=(",", ":")))
    return entry


def trace_detail(hours_set: dict[int, HoursSet], printer_id: int) -> dict[str, str]:
    """The decision trace's word on where a printer's hours came from: the day
    they were set from the printer, or nothing for Bambuddy's own count."""
    entry = hours_set.get(printer_id)
    return {"hours_set_at": entry.at.isoformat(timespec="seconds")} if entry else {}
