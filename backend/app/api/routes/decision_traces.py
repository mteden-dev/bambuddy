"""Why the queue did what it did, read back (fork; services/decision_trace).

Read-only. ``/decisions`` gives the rows as JSON; the ``explain`` routes give
the same rows as a timeline in plain text, which is what someone working out
"why did printer X take job Y and not Z" reads first.
"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.user import User
from backend.app.services import decision_trace

router = APIRouter(prefix="/decisions", tags=["decisions"])


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@router.get("")
async def list_decisions(
    queue_item_id: int | None = None,
    printer_id: int | None = None,
    kind: str | None = Query(None, description="queue.select, ams.mapping, filament.deficit, guard.model, ..."),
    pass_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(200, ge=1, le=2000),
    format: str = Query("json", pattern="^(json|text)$"),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Decisions, oldest first (the newest ``limit``). ``printer_id`` also finds jobs that weighed it."""
    rows = await decision_trace.query(
        db,
        queue_item_id=queue_item_id,
        printer_id=printer_id,
        kind=kind,
        pass_id=pass_id,
        since=_utc(since),
        until=_utc(until),
        limit=limit,
    )
    if format == "text":
        return PlainTextResponse(decision_trace.render(rows, await decision_trace.printer_names(db)))
    return {
        "code_version": decision_trace.recorder.code_version,
        "decisions": [decision_trace.row_to_dict(row) for row in rows],
    }


@router.get("/explain/queue-item/{item_id}", response_class=PlainTextResponse)
async def explain_queue_item(
    item_id: int,
    limit: int = Query(300, ge=1, le=2000),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Every decision about one job, as a timeline, and where it stands now."""
    return PlainTextResponse(await decision_trace.explain_queue_item(db, item_id, limit=limit))


@router.get("/explain/printer/{printer_id}", response_class=PlainTextResponse)
async def explain_printer(
    printer_id: int,
    hours: float = Query(24, gt=0, le=24 * 31),
    limit: int = Query(300, ge=1, le=2000),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """What one printer was given, and every job that weighed it, in the last ``hours``."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    return PlainTextResponse(await decision_trace.explain_printer(db, printer_id, since, limit=limit))
