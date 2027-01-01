"""Printing for stock, behind every customer's order (fork); see services/stock_orders.py."""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    ApiKeyActor,
    QueueReviewRequired,
    RequestActor,
    RequirePermissionIfAuthEnabled,
    require_ownership_permission,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.printer import Printer
from backend.app.models.products import StockOrder
from backend.app.models.user import User
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.print_queue import UTCDatetime
from backend.app.services import products as product_service, stock_orders as svc

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/stock-orders", tags=["products"])

ReadAccess = Depends(require_ownership_permission(Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN))
CLOSED_LIMIT = 30


class StockLineIn(BaseModel):
    product_id: int
    quantity: int = Field(ge=1, le=10000)


class StockOrderIn(IgnoresNullForRequiredColumns):
    __orm_table__ = "custom_stock_orders"

    # Shown in the queue next to "for stock"; none: just its number.
    name: str | None = Field(None, max_length=255)
    # In the order they print.
    lines: list[StockLineIn] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _each_once(self) -> StockOrderIn:
        if len({line.product_id for line in self.lines}) < len(self.lines):
            raise ValueError("A product is listed twice")
        return self

    def wanted(self) -> list[tuple[int, int]]:
        return [(line.product_id, line.quantity) for line in self.lines]

    def clean_name(self) -> str | None:
        return (self.name or "").strip() or None


class StockPartOut(BaseModel):
    part_id: int
    name: str
    # Good pieces printed for it, of the ones the line needs.
    ready: int
    needed: int


class StockLineOut(BaseModel):
    product_id: int
    product_name: str
    has_thumbnail: bool = False
    thumbnail_version: str | None = None
    quantity: int
    # Whole products printed.
    units_ready: int
    parts: list[StockPartOut]
    # Its plates printing and waiting in the queue now (the next ones are queued as these print).
    printing: int = 0
    waiting: int = 0
    # Why nothing more of it is queued: a part has no sliced plate, or its plates keep failing.
    blocked: Literal["no_plates", "failing"] | None = None


class StockOrderOut(BaseModel):
    id: int
    name: str | None
    status: str
    created_at: UTCDatetime = None
    completed_at: UTCDatetime = None
    quantity: int
    units_ready: int
    lines: list[StockLineOut]
    # Printers printing for it now.
    printing_on: list[str] = Field(default_factory=list)


async def _out(db: AsyncSession, order: StockOrder, printer_names: dict[int, str]) -> StockOrderOut:
    lines = []
    for state in await svc.line_states(db, order):
        product = state.product
        lines.append(
            StockLineOut(
                product_id=product.id,
                product_name=product.name,
                has_thumbnail=product_service.has_thumbnail(product),
                thumbnail_version=product_service.thumbnail_version(product),
                quantity=state.line.quantity,
                units_ready=state.units,
                parts=[
                    StockPartOut(
                        part_id=part.id,
                        name=part.name,
                        ready=state.pieces.get(part.id, 0),
                        needed=state.line.quantity * part.quantity,
                    )
                    for part in product.parts
                ],
                printing=state.printing,
                waiting=state.waiting,
                blocked=state.blocked,  # type: ignore[arg-type]
            )
        )
    return StockOrderOut(
        id=order.id,
        name=order.name,
        status=order.status,
        created_at=order.created_at,
        completed_at=order.completed_at,
        quantity=sum(line.quantity for line in lines),
        units_ready=sum(line.units_ready for line in lines),
        lines=lines,
        printing_on=[
            printer_names.get(printer_id, f"#{printer_id}") for printer_id in await svc.printing_on(db, order.id)
        ],
    )


async def _printer_names(db: AsyncSession) -> dict[int, str]:
    return dict((await db.execute(select(Printer.id, Printer.name))).all())


async def _one(db: AsyncSession, order_id: int) -> StockOrderOut:
    order = await svc.get_order(db, order_id)
    if order is None:
        raise HTTPException(404, "Stock order not found")
    return await _out(db, order, await _printer_names(db))


@router.get("", response_model=list[StockOrderOut])
@router.get("/", response_model=list[StockOrderOut])
async def list_stock_orders(
    state: Literal["open", "closed"] = "open",
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
):
    """The stock orders being printed, oldest first (they print in that order), or the last closed ones."""
    if state == "open":
        orders = await svc.read_orders(db)
    else:
        orders = await svc.read_orders(db, status=("done", "cancelled"), limit=CLOSED_LIMIT)
    names = await _printer_names(db)
    return [await _out(db, order, names) for order in orders]


@router.post("", response_model=StockOrderOut)
@router.post("/", response_model=StockOrderOut)
async def create_stock_order(
    data: StockOrderIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
):
    """Print products for stock: behind every order, a few plates per printer at a time.

    What they print goes on the shelf; an order takes it only when someone
    marks it as had.
    """
    try:
        order = await svc.create(
            db,
            data.wanted(),
            name=data.clean_name(),
            actor_id=actor.id if actor is not None else None,
            manual_start=review_required,
        )
    except svc.StockOrderError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await _one(db, order.id)


async def _open(db: AsyncSession, order_id: int) -> None:
    order = await svc.get_order(db, order_id)
    if order is None:
        raise HTTPException(404, "Stock order not found")
    if order.status != "open":
        raise HTTPException(409, "Only an open stock order can be changed")


@router.put("/{order_id}", response_model=StockOrderOut)
async def update_stock_order(
    order_id: int,
    data: StockOrderIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Replace an open stock order's name and lines. What it printed stays on the shelf."""
    await _open(db, order_id)
    try:
        await svc.update(db, order_id, data.wanted(), name=data.clean_name())
    except svc.StockOrderError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await _one(db, order_id)


@router.post("/{order_id}/cancel", response_model=StockOrderOut)
async def cancel_stock_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Print no more of it: its waiting plates leave the queue, what it printed stays on the shelf."""
    await _open(db, order_id)
    try:
        await svc.cancel(db, order_id)
    except svc.StockOrderError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _one(db, order_id)
