"""Nothing of an order prints before its Print is confirmed (fork).

Print on an order from Base is two steps: the order is accepted at once, so
the plan places its plates and the dialog shows where and when each prints
(and takes a preferred printer), but its new product orders wait for the
confirmation (``ProductOrder.awaiting_confirm``, services/base_sync.py
``hold``). Cancelled, or left alone for ``base_sync.CONFIRM_MINUTES``, the order
goes back to what it was.

A waiting job of the plan printing for such an order waits too
(``ProductJob.awaiting_confirm``, set by every plan, services/products.py):

1. its queue job waits for Start (``manual_start``), with ``WAITING_REASON``:
   the queue, the timeline and the printer card show it held, not as the job a
   printer takes next, and the scheduler's own manual-start branch skips it;
2. the scheduler holds it before anything else (``check_queue``), so neither
   Start pressed in the queue nor a filament hold lifted sends it;
3. the dispatch refuses it once more after claiming it (``_dispatch_one``), in
   case a plan made it wait while a pass that had picked it was running.

The forecast places such a job where the plan has it, as if confirmed, but
never as what a printer starts once its plate is cleared. Confirming plans
again: the jobs that print for nothing waiting any more go back to the queue
as the Base settings say (waiting for Start or not).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductJob

# The queue job's waiting reason (translated in the frontend, utils/serverMessages.ts).
WAITING_REASON = "Waiting for its order's print to be confirmed on the Orders page"


def _same_item(job: ProductJob, item_created_at: datetime | None) -> bool:
    """SQLite gives a freed id to the next row: a queue job created at another moment is not the job's."""
    if job.item_created_at is None or item_created_at is None:
        return True
    gap = job.item_created_at.replace(tzinfo=None) - item_created_at.replace(tzinfo=None)
    return abs(gap.total_seconds()) < 2


async def awaiting_item_ids(db: AsyncSession) -> set[int]:
    """The queue jobs that wait for an order's Print to be confirmed."""
    rows = await db.execute(
        select(ProductJob, PrintQueueItem.created_at)
        .join(PrintQueueItem, PrintQueueItem.id == ProductJob.queue_item_id)
        .where(ProductJob.awaiting_confirm.is_(True), ProductJob.status == "planned")
    )
    result = set()
    for job, created_at in rows.all():
        if job.queue_item_id is not None and _same_item(job, created_at):
            result.add(job.queue_item_id)
    return result


async def awaits(db: AsyncSession, item: PrintQueueItem) -> bool:
    """Whether this queue job waits for an order's Print to be confirmed."""
    rows = await db.execute(
        select(ProductJob).where(
            ProductJob.queue_item_id == item.id,
            ProductJob.awaiting_confirm.is_(True),
            ProductJob.status == "planned",
        )
    )
    return any(_same_item(job, item.created_at) for job in rows.scalars())


def mark(job: ProductJob, item: PrintQueueItem | None, waits: bool, manual_start: bool) -> None:
    """Make a waiting job of the plan wait for a confirmation, or stop waiting for one.

    ``manual_start`` is what the plan gives its jobs otherwise (the Base settings'
    "wait for Start"): a job that stops waiting goes back to it.
    """
    if waits:
        job.awaiting_confirm = True
        if item is not None:
            item.manual_start = True
            item.waiting_reason = WAITING_REASON
    elif job.awaiting_confirm:
        job.awaiting_confirm = False
        if item is not None:
            item.manual_start = manual_start
            if item.waiting_reason == WAITING_REASON:
                item.waiting_reason = None
