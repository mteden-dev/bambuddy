"""Printers the queue cannot send to (fork): the card's frame and banner, the
dashboard's count and "Retry now".

On 8.12.2026 006 BigBoy's file service took connections and never answered.
The scheduler put each upload back and retried for hours (#3210's backoff),
but only the queue row said so, in words that named no cause, and nothing
offered to retry. The printer card looked like any finished printer.

One kind of block today: a run of refused uploads, which the scheduler keeps
in memory (``PrintScheduler.upload_refusal_runs``). This joins it with the
jobs that wait on it. A run lasts until an upload to the printer succeeds; one
with no window left and no job waiting says nothing new, so it is left out.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.bambu_ftp import FtpFailureKind

KIND_UPLOAD_REFUSED = "upload_refused"

# Refusals that need someone whatever their age: the card, the access code, a
# printer out of FTP sessions (which stays until it restarts, #3474).
_NEEDS_SOMEONE = frozenset({FtpFailureKind.STORAGE, FtpFailureKind.AUTH, FtpFailureKind.SESSIONS})


@dataclass(frozen=True)
class PrinterQueueBlock:
    printer_id: int
    kind: str
    # FtpFailureKind value of the last refusal (timeout, storage, auth, ...).
    failure: str | None
    refusals: int
    since: datetime | None
    # When the next upload is tried; None when it is due or under way.
    retry_at: datetime | None
    # An upload to the printer is under way now.
    retrying: bool
    # Red, not amber: the kind needs someone, or the run has lasted long enough
    # for the scheduler's reminder (UPLOAD_REFUSAL_REMINDER_SECONDS).
    needs_action: bool
    # Pending jobs held by it, in queue order: pinned ones, then "Any" jobs whose
    # only remaining printer it is (their reason names it).
    item_ids: list[int] = field(default_factory=list)


def _utc(epoch: float | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, tz=timezone.utc) if epoch is not None else None


async def printer_queue_blocks(
    db: AsyncSession, runs: dict[int, dict[str, Any]], *, now: float | None = None
) -> list[PrinterQueueBlock]:
    """Every printer in a run of refused uploads that still holds something up."""
    if not runs:
        return []
    from backend.app.services.print_scheduler import (
        UPLOAD_REFUSAL_REMINDER_SECONDS,
        _refused_upload_hold_reason,
    )

    now = time.time() if now is None else now
    names = dict((await db.execute(select(Printer.id, Printer.name).where(Printer.id.in_(runs)))).tuples().all())
    pending = (
        await db.execute(
            select(PrintQueueItem.id, PrintQueueItem.printer_id, PrintQueueItem.waiting_reason)
            .where(PrintQueueItem.status == "pending")
            .order_by(PrintQueueItem.position, PrintQueueItem.id)
        )
    ).all()

    blocks: list[PrinterQueueBlock] = []
    for printer_id, run in sorted(runs.items()):
        if printer_id not in names:
            continue  # deleted meanwhile
        kind: FtpFailureKind | None = run.get("kind")
        # The words the scheduler writes on an "Any" job this printer holds up.
        hold_reason = _refused_upload_hold_reason(names[printer_id] or f"printer {printer_id}", kind)
        item_ids = [
            item_id
            for item_id, item_printer_id, reason in pending
            if item_printer_id == printer_id
            or (item_printer_id is None and reason and hold_reason in (part.strip() for part in reason.split(" | ")))
        ]
        retry_at = run.get("retry_at")
        retrying = bool(run.get("inflight"))
        if retry_at is None and not retrying and not item_ids:
            continue
        since = run.get("since")
        blocks.append(
            PrinterQueueBlock(
                printer_id=printer_id,
                kind=KIND_UPLOAD_REFUSED,
                failure=kind.value if kind is not None else None,
                refusals=int(run.get("refusals") or 0),
                since=_utc(since),
                retry_at=_utc(retry_at),
                retrying=retrying,
                needs_action=kind in _NEEDS_SOMEONE
                or (since is not None and now - since >= UPLOAD_REFUSAL_REMINDER_SECONDS),
                item_ids=item_ids,
            )
        )
    return blocks
