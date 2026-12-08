"""Printers the queue cannot send to (fork), and "Retry now".

What a block is lives in services/queue_blocks.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.printer import Printer
from backend.app.models.user import User
from backend.app.services import decision_trace
from backend.app.services.queue_blocks import printer_queue_blocks

router = APIRouter(prefix="/queue-blocks", tags=["queue-blocks"])


class PrinterQueueBlockResponse(BaseModel):
    printer_id: int
    kind: str
    failure: str | None
    refusals: int
    since: datetime | None
    retry_at: datetime | None
    retrying: bool
    needs_action: bool
    item_ids: list[int]


class RetryResponse(BaseModel):
    printer_id: int
    # A backoff window was running and has ended; False: the retry was due anyway.
    backoff_ended: bool


@router.get("", response_model=list[PrinterQueueBlockResponse])
@router.get("/", response_model=list[PrinterQueueBlockResponse])
async def list_queue_blocks(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Every printer the queue cannot send files to right now, with the jobs it holds up."""
    from backend.app.services.print_scheduler import scheduler

    blocks = await printer_queue_blocks(db, scheduler.upload_refusal_runs())
    return [PrinterQueueBlockResponse(**block.__dict__) for block in blocks if printer_scope.allows(block.printer_id)]


@router.post("/{printer_id}/retry", response_model=RetryResponse)
async def retry_queue_block(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
):
    """Try the refused upload again on the next queue pass instead of waiting out the backoff."""
    from backend.app.services.print_scheduler import scheduler

    printer = await db.get(Printer, printer_id)
    if printer is None:
        raise HTTPException(404, "Printer not found")
    ended = scheduler.retry_uploads_now(printer_id, printer.ip_address)
    decision_trace.decide(decision_trace.KIND_DISPATCH, printer_id=printer_id).finish(
        "retry_asked",
        "user_retry",
        "Retry of refused uploads asked for from the app" + ("; backoff ended" if ended else ""),
    )
    return RetryResponse(printer_id=printer_id, backoff_ended=ended)
