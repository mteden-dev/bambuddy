"""Products, orders for them, and the plan that prints them (fork).

How orders become queue jobs is in services/products.py and
services/product_planner.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, inspect as sa_inspect, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    ApiKeyActor,
    QueueReviewRequired,
    RequestActor,
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    require_media_token_ownership,
    require_ownership_permission,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.library import LibraryFile
from backend.app.models.printer import Printer
from backend.app.models.products import (
    Product,
    ProductJob,
    ProductOrder,
    ProductPart,
    ProductPlate,
    ProductPlatePart,
)
from backend.app.models.user import User
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.print_queue import NaiveUTCDatetime, UTCDatetime
from backend.app.services import product_planner as planner, products as svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/products", tags=["products"])

ReadAccess = Depends(require_ownership_permission(Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN))
RECENT_ORDERS = 20


# --- request bodies ------------------------------------------------------------


class PartIn(BaseModel):
    # An existing part keeps its id (and its stock); a part without one is new.
    id: int | None = None
    name: str = Field(min_length=1, max_length=255)
    quantity: int = Field(1, ge=1, le=100)
    matched: bool = False
    # Work after printing before the product is done (a tray glued into the
    # base drying): the planner prints such parts earlier.
    finish_minutes: int = Field(0, ge=0, le=7 * 24 * 60)


class PlatePieceIn(BaseModel):
    # The part as the index into the product's ``parts`` as sent, or by name.
    part: int | None = Field(None, ge=0)
    part_name: str | None = Field(None, min_length=1, max_length=255)
    pieces: int = Field(ge=1, le=1000)

    @model_validator(mode="after")
    def _one_part(self) -> PlatePieceIn:
        if (self.part is None) == (self.part_name is None):
            raise ValueError("Name the part by part (its index) or part_name, not both")
        return self


class OtherPieceIn(BaseModel):
    # A part of another product the plate prints too (a mixed plate), by id.
    part_id: int
    pieces: int = Field(ge=1, le=1000)


class PlateIn(BaseModel):
    library_file_id: int
    plate_id: int | None = Field(None, ge=1)
    pieces: list[PlatePieceIn] = Field(min_length=1, max_length=20)
    # The pieces of other products' parts on it, exactly; left out (null) keeps
    # the ones it has. A plate of the file another of those products is on is
    # then the same plate, shared, and joining it keeps what else it prints
    # (services/products.py, "shared plates").
    others: list[OtherPieceIn] | None = Field(None, max_length=20)


class SkuRef(BaseModel):
    # A shop SKU (Base) that is this product; units: products one item is (a set of 3 -> 3).
    sku: str = Field(min_length=1, max_length=100)
    units: int = Field(1, ge=1, le=1000)


class ProductIn(IgnoresNullForRequiredColumns):
    # Replaces the product as a whole; a null name counts as not sent (a 422).
    __orm_table__ = "custom_products"

    name: str = Field(min_length=1, max_length=255)
    notes: str | None = Field(None, max_length=5000)
    parts: list[PartIn] = Field(min_length=1, max_length=20)
    plates: list[PlateIn] = Field(default_factory=list, max_length=100)
    # The product's shop SKUs; omitted leaves them as they are.
    skus: list[SkuRef] | None = Field(None, max_length=50)

    @model_validator(mode="after")
    def _pieces_name_parts(self) -> ProductIn:
        by_name = {part.name.strip().casefold(): index for index, part in enumerate(self.parts)}
        if len(by_name) < len(self.parts):
            raise ValueError("Two parts have the same name")
        for plate in self.plates:
            seen = set()
            for piece in plate.pieces:
                if piece.part_name is not None:
                    index = by_name.get(piece.part_name.strip().casefold())
                    if index is None:
                        raise ValueError(f"A plate names part {piece.part_name!r}, which the product does not have")
                    piece.part, piece.part_name = index, None
                assert piece.part is not None
                if piece.part >= len(self.parts):
                    raise ValueError(f"A plate names part {piece.part}, but there are {len(self.parts)} parts")
                if piece.part in seen:
                    raise ValueError("A plate names the same part twice")
                seen.add(piece.part)
        return self


class OrderIn(BaseModel):
    quantity: int = Field(ge=1, le=10000)
    due_date: NaiveUTCDatetime = None
    notes: str | None = Field(None, max_length=5000)
    # Its plates go to the front of the print queue, ahead of every other order's.
    priority: bool = False
    external_source: str | None = Field(None, min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$")
    external_ref: str | None = Field(None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def _external_pair(self) -> OrderIn:
        if (self.external_source is None) != (self.external_ref is None):
            raise ValueError("external_source and external_ref go together")
        return self


class OrderUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "custom_product_orders"

    quantity: int | None = Field(None, ge=1, le=10000)
    due_date: NaiveUTCDatetime = None
    clear_due_date: bool = False
    notes: str | None = Field(None, max_length=5000)


class StockIn(BaseModel):
    part_id: int
    printer_id: int | None = None
    delta: int = Field(ge=-10000, le=10000)
    note: str | None = Field(None, max_length=255)

    @model_validator(mode="after")
    def _not_zero(self) -> StockIn:
        if self.delta == 0:
            raise ValueError("delta must not be 0")
        return self


class PlatePieceRef(BaseModel):
    # The part by id, or by name (case does not matter). By id it may be a part
    # of another product: the plate is then shared with it (a mixed plate).
    part_id: int | None = None
    part_name: str | None = Field(None, min_length=1, max_length=255)
    pieces: int = Field(ge=1, le=1000)

    @model_validator(mode="after")
    def _one_part(self) -> PlatePieceRef:
        if (self.part_id is None) == (self.part_name is None):
            raise ValueError("Name the part by part_id or part_name, not both")
        return self


class PlateAdd(BaseModel):
    library_file_id: int
    plate_id: int | None = Field(None, ge=1)
    pieces: list[PlatePieceRef] = Field(min_length=1, max_length=20)


class PlatesAdd(BaseModel):
    # A file (and plate) the product already has gets these pieces instead.
    plates: list[PlateAdd] = Field(min_length=1, max_length=200)


class PlateSuggestIn(BaseModel):
    # Where to look: a folder (with its subfolders unless recursive is false),
    # or files by id; at least one.
    folder_id: int | None = None
    recursive: bool = True
    library_file_ids: list[int] | None = Field(None, max_length=1000)
    # Part name -> more words that name it in file names, e.g. {"Góra": ["top", "lid"]}.
    keywords: dict[str, list[str]] = Field(default_factory=dict)
    # Add the suggestions that found pieces, skipping files the product has.
    apply: bool = False

    @model_validator(mode="after")
    def _somewhere(self) -> PlateSuggestIn:
        if self.folder_id is None and not self.library_file_ids:
            raise ValueError("Give folder_id or library_file_ids")
        return self


class StockMoveIn(BaseModel):
    part_id: int
    # 0 or null: pieces whose printer is not known.
    from_printer_id: int | None = None
    to_printer_id: int | None = None
    pieces: int = Field(ge=1, le=10000)
    note: str | None = Field(None, max_length=255)


class ProductSettings(IgnoresNullForRequiredColumns):
    # Stored in one settings row, so no column says it can't be null; the field
    # is required, and a null is a 422.
    __orm_table__ = "settings"

    # What one more plate costs, as minutes of waiting: work, a plate change.
    plate_cost_minutes: int = Field(ge=0, le=svc.MAX_PLATE_COST_MINUTES)
    # A preferred printer loses only to one done this much sooner: the larger
    # of the minutes and the share of the plate's print time. Left out: unchanged.
    prefer_margin_minutes: int | None = Field(None, ge=0, le=svc.MAX_PREFER_MINUTES)
    prefer_margin_pct: int | None = Field(None, ge=0, le=100)
    # Loading a spool or changing one that runs out, once someone is there.
    filament_swap_minutes: int | None = Field(None, ge=0, le=svc.MAX_SWAP_MINUTES)
    # The planner's jobs ask for their files' colours ("force colour match").
    force_color: bool | None = None
    # Plates printed by hand count (stock, orders) from now on. Left out: unchanged.
    hand_prints_count: bool | None = None
    # The planner's holds on printers give way when the printer cannot take the job soon.
    reservation_yield: bool | None = None
    # Plates are planned with the time their history says they print, not the slicer's.
    learn_history: bool | None = None


# --- responses -------------------------------------------------------------------


class PartPieces(BaseModel):
    part_id: int
    pieces: int


class ProductSettingsOut(BaseModel):
    plate_cost_minutes: int
    prefer_margin_minutes: int = svc.DEFAULT_PREFER_MINUTES
    prefer_margin_pct: int = svc.DEFAULT_PREFER_PCT
    filament_swap_minutes: int = svc.DEFAULT_SWAP_MINUTES
    force_color: bool = True
    hand_prints_count: bool = False
    # "Shortest first" is on: the scheduler takes jobs by print time, not in
    # the order the plan put them (pinned and reserved jobs keep their printer).
    sjf_enabled: bool = False
    reservation_yield: bool = True
    learn_history: bool = True


class PlateSuggestion(BaseModel):
    file: PlateFile
    # Empty when the name says nothing usable.
    pieces: list[PartPieces]
    # "single_part" or "name"; None when nothing was found.
    found_by: str | None
    # The product has this file already.
    added: bool


class PlateFile(BaseModel):
    library_file_id: int
    filename: str | None = None
    print_name: str | None = None
    model: str | None = None
    print_time_seconds: int | None = None
    filament_grams: float | None = None
    # Objects on the file's plate, when the file has one plate.
    object_count: int | None = None
    has_thumbnail: bool = False
    # In the trash or gone: the planner skips the plate.
    missing: bool = False


class PartOut(BaseModel):
    id: int
    name: str
    quantity: int
    matched: bool
    finish_minutes: int = 0


class OtherPieces(BaseModel):
    # A part of another product a shared plate prints too.
    part_id: int
    pieces: int
    product_id: int
    product_name: str
    part_name: str


class PlateOut(BaseModel):
    id: int
    library_file_id: int
    plate_id: int | None
    # This product's parts.
    pieces: list[PartPieces]
    file: PlateFile
    # Other products' parts on it: a shared (mixed) plate.
    others: list[OtherPieces] = Field(default_factory=list)
    # The product holding the plate when it is another one (edited there too).
    holder_product_id: int | None = None


class ProductOut(BaseModel):
    id: int
    name: str
    notes: str | None
    parts: list[PartOut]
    plates: list[PlateOut]
    skus: list[SkuRef] = Field(default_factory=list)
    open_orders: int = 0
    open_units: int = 0
    # GET /products/{id}/thumbnail answers: the uploaded picture, else the
    # first plate's. thumbnail_version changes with it (for caches).
    has_thumbnail: bool = False
    custom_thumbnail: bool = False
    thumbnail_version: str | None = None
    created_at: UTCDatetime = None


class StockOut(BaseModel):
    part_id: int
    # 0 when the pieces' printer is not known.
    printer_id: int
    printer_name: str | None
    pieces: int
    # Of them, on the shelf: no order counts them, an order takes them only
    # once someone marks them as had for it (the rest the open orders count).
    shelf: int = 0


class OrderPart(BaseModel):
    part_id: int
    ready: int
    needed: int


class OrderOut(BaseModel):
    id: int
    quantity: int
    due_date: UTCDatetime = None
    notes: str | None
    status: str
    created_at: UTCDatetime = None
    completed_at: UTCDatetime = None
    units_ready: int = 0
    parts: list[OrderPart] = Field(default_factory=list)
    # From the queue forecast; None when nothing planned finishes it.
    estimated_ready_at: UTCDatetime = None
    # Why an open order has no estimate: "no_printer", "held" or "nothing_queued"
    # (services/products.order_forecast); None with an estimate.
    no_estimate_reason: str | None = None
    external_source: str | None = None
    external_ref: str | None = None
    # The Base order it came from: change it on the Orders page, not here.
    base_order_id: int | None = None
    # A priority order: its plates go to the front of the print queue.
    priority: bool = False


class JobOut(BaseModel):
    id: int
    queue_item_id: int | None
    status: str
    printer_id: int | None
    printer_name: str | None
    pinned: bool
    pieces: list[PartPieces]
    product_plate_id: int | None
    filename: str | None
    # The slicer's estimate.
    print_time_seconds: int | None
    # The time the plan used (its queue job's); learned: from the plate's history, not the slicer's.
    planned_seconds: int | None = None
    learned: bool = False
    # The user's, kept as it is by a plan: queued by hand (a plate's file
    # printed outside the planner), moved by hand to another printer, or split
    # by hand off a bigger plate.
    by_hand: bool = False
    moved: bool = False
    split: bool = False
    # The order it was assigned to by hand (a product order id): its pieces go there first.
    for_order_id: int | None = None
    # Prints for a stock order (/stock-orders), not for the product's orders.
    stock_order_id: int | None = None
    # Its pieces count (stock, orders); not for a plate printed by hand while such prints do not count.
    counted: bool = True


class ProductDetail(ProductOut):
    stock: list[StockOut] = Field(default_factory=list)
    orders: list[OrderOut] = Field(default_factory=list)
    jobs: list[JobOut] = Field(default_factory=list)
    # Pieces the open orders still need that no job in the queue will make
    # (a planner job someone deleted): replanning puts them back.
    unplanned: list[PartPieces] = Field(default_factory=list)


class ReplannedProduct(BaseModel):
    # A product planned again behind a more urgent one, whose plan changed the queue.
    product_id: int
    name: str
    created: int
    replaced: int


class FailedProduct(BaseModel):
    # A product planned again behind a more urgent one whose plan failed: left as it was.
    product_id: int
    name: str


class AlsoReplanned(BaseModel):
    # What the pass did to products nobody asked about (services/products.replan_pass).
    also_replanned: list[ReplannedProduct] = Field(default_factory=list)
    plan_failed: list[FailedProduct] = Field(default_factory=list)


async def also_replanned(db: AsyncSession, done: svc.PassOutcome | None) -> dict:
    """The ``AlsoReplanned`` fields for a pass."""
    report = await svc.pass_report(db, done)
    return {
        "also_replanned": [
            ReplannedProduct(product_id=p, name=name, created=created, replaced=replaced)
            for p, name, created, replaced in report.also_replanned
        ],
        "plan_failed": [FailedProduct(product_id=p, name=name) for p, name in report.plan_failed],
    }


class PlanOut(AlsoReplanned):
    product: ProductDetail
    # Plates in the queue for the plan: new jobs, waiting jobs it kept and ones kept as moved or queued by hand.
    planned_jobs: int
    created: int = 0
    kept: int = 0
    # Waiting jobs it took out of the queue.
    replaced: int
    # Waiting jobs queued or moved by hand that it kept as they are (counted in planned_jobs).
    held: int = 0
    # order id -> when the plan expects it ready
    ready_at: dict[int, UTCDatetime] = Field(default_factory=dict)
    finish_at: UTCDatetime = None
    short: list[PartPieces] = Field(default_factory=list)
    extra: list[PartPieces] = Field(default_factory=list)
    skipped_plates: list[dict] = Field(default_factory=list)


# --- building responses ------------------------------------------------------------


def _utc(value: datetime | None) -> datetime | None:
    """Naive UTC, the form UTCDatetime writes with a Z (the planner works in aware times)."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _plate_file(plate: ProductPlate) -> PlateFile:
    library_file = plate.library_file
    if library_file is None:
        return PlateFile(library_file_id=plate.library_file_id, missing=True)
    return _file_info(library_file, plate)


def _file_info(library_file: LibraryFile, plate: ProductPlate | None = None) -> PlateFile:
    meta = library_file.file_metadata or {}
    objects = meta.get("printable_objects")
    grams = meta.get("filament_used_grams")
    duration = svc.plate_duration(plate) if plate is not None else meta.get("print_time_seconds")
    return PlateFile(
        library_file_id=library_file.id,
        filename=library_file.filename,
        print_name=meta.get("print_name"),
        model=svc.plate_model(library_file),
        print_time_seconds=int(duration) if isinstance(duration, (int, float)) else None,
        filament_grams=float(grams) if isinstance(grams, (int, float)) else None,
        object_count=len(objects) if isinstance(objects, dict) and (plate is None or not plate.plate_id) else None,
        has_thumbnail=bool(library_file.thumbnail_path),
        missing=library_file.deleted_at is not None,
    )


async def _open_counts(db: AsyncSession, product_ids: list[int]) -> dict[int, tuple[int, int]]:
    if not product_ids:
        return {}
    rows = await db.execute(
        select(ProductOrder.product_id, func.count(ProductOrder.id), func.sum(ProductOrder.quantity))
        .where(ProductOrder.product_id.in_(product_ids), ProductOrder.status == "open")
        .group_by(ProductOrder.product_id)
    )
    return {pid: (count, int(units or 0)) for pid, count, units in rows.all()}


async def _plates_out(db: AsyncSession, product: Product) -> list[PlateOut]:
    """Its plates, then the ones it shares with other products; their parts as others."""
    plates = await svc.all_plates(db, product)
    own = {p.id for p in product.parts}
    foreign = {piece.part_id for plate in plates for piece in plate.pieces if piece.part_id not in own}
    names: dict[int, tuple[int, str, str]] = {}
    if foreign:
        rows = await db.execute(
            select(ProductPart.id, ProductPart.product_id, Product.name, ProductPart.name)
            .join(Product, Product.id == ProductPart.product_id)
            .where(ProductPart.id.in_(foreign))
        )
        names = {
            part_id: (product_id, product_name, part_name) for part_id, product_id, product_name, part_name in rows
        }
    return [
        PlateOut(
            id=plate.id,
            library_file_id=plate.library_file_id,
            plate_id=plate.plate_id,
            pieces=[PartPieces(part_id=p.part_id, pieces=p.pieces) for p in plate.pieces if p.part_id in own],
            file=_plate_file(plate),
            others=[
                OtherPieces(
                    part_id=p.part_id,
                    pieces=p.pieces,
                    product_id=names[p.part_id][0],
                    product_name=names[p.part_id][1],
                    part_name=names[p.part_id][2],
                )
                for p in plate.pieces
                if p.part_id not in own and p.part_id in names
            ],
            holder_product_id=plate.product_id if plate.product_id != product.id else None,
        )
        for plate in plates
    ]


async def _product_out(db: AsyncSession, product: Product, counts: tuple[int, int] = (0, 0)) -> dict:
    return {
        "id": product.id,
        "name": product.name,
        "notes": product.notes,
        "parts": [
            PartOut(id=p.id, name=p.name, quantity=p.quantity, matched=p.matched, finish_minutes=p.finish_minutes or 0)
            for p in product.parts
        ],
        "plates": await _plates_out(db, product),
        "skus": [SkuRef(sku=row.sku, units=row.units) for row in product.skus],
        "open_orders": counts[0],
        "open_units": counts[1],
        "has_thumbnail": svc.has_thumbnail(product),
        "custom_thumbnail": bool(product.thumbnail_path),
        "thumbnail_version": svc.thumbnail_version(product),
        "created_at": product.created_at,
    }


def _order_out(order: ProductOrder, **extra) -> OrderOut:
    return OrderOut(
        id=order.id,
        quantity=order.quantity,
        due_date=order.due_date,
        notes=order.notes,
        status=order.status,
        created_at=order.created_at,
        completed_at=order.completed_at,
        external_source=order.external_source,
        external_ref=order.external_ref,
        base_order_id=_base_order_id(order),
        priority=bool(order.priority),
        **extra,
    )


def _base_order_id(order: ProductOrder) -> int | None:
    from backend.app.services.base_sync import base_id_of

    return base_id_of(order)


async def _detail(db: AsyncSession, product: Product, *, estimates: bool = True) -> ProductDetail:
    split = await svc.stock_split(db, product)
    # What the open orders share; the shelf is not theirs until marked as had.
    pool = split.orders
    shelf = await svc.shelf_now(db, product, split)
    specs = svc.part_specs(product)
    part_ids = {p.id for p in product.parts}
    printer_names = dict((await db.execute(select(Printer.id, Printer.name))).all())

    stock = [
        StockOut(
            part_id=part_id,
            printer_id=printer_id,
            printer_name=printer_names.get(printer_id),
            pieces=n,
            shelf=min(max(0, n), max(0, shelf.get(part_id, {}).get(printer_id, 0))),
        )
        for part_id, by_printer in sorted(split.stock.items())
        for printer_id, n in sorted(by_printer.items())
        if n != 0
    ]

    open_rows = await svc.open_orders(db, product.id)
    needs = svc.needs_of(open_rows)
    # Pieces assigned to orders by hand go to them first (services/products.order_reservations).
    reserved = await svc.stock_reservations(db, open_rows)
    allocation = planner.allocate(specs, pool, needs, reserved)
    ready_at, no_estimate = await svc.order_forecast(db, product, pool, open_rows) if estimates else ({}, {})
    orders = [
        _order_out(
            order,
            units_ready=allocation.units.get(order.id, 0),
            parts=[
                OrderPart(
                    part_id=p.id,
                    ready=allocation.pieces.get(order.id, {}).get(p.id, 0),
                    needed=order.quantity * p.per_unit,
                )
                for p in specs
            ],
            estimated_ready_at=_utc(ready_at.get(order.id)),
            no_estimate_reason=no_estimate.get(order.id),
        )
        for order in open_rows
    ]
    closed = (
        await db.execute(
            select(ProductOrder)
            .where(ProductOrder.product_id == product.id, ProductOrder.status != "open")
            .order_by(ProductOrder.completed_at.desc().nulls_last(), ProductOrder.id.desc())
            .limit(RECENT_ORDERS)
        )
    ).scalars()
    orders += [_order_out(order) for order in closed]

    # The plates printing for stock are listed too, but their pieces are not the orders'.
    all_rows = await svc.active_jobs(db, product.id, stock=None)
    jobs_rows = [job for job in all_rows if job.stock_order_id is None]
    placed_on, moved = await svc.placed_by_hand(db, all_rows)
    times = await svc.planned_times(db, all_rows)
    plates = {plate.id: plate for plate in await svc.all_plates(db, product)}
    jobs = []
    coming = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
    for job in all_rows:
        pieces = svc.job_pieces(job, part_ids)
        if job.stock_order_id is None:
            planner.pool_add(coming, svc.piece_printer(job), svc.counted_pieces(job, part_ids))
        plate = plates.get(job.product_plate_id or -1)
        printer_id = placed_on.get(job.id, job.printer_id)
        jobs.append(
            JobOut(
                id=job.id,
                queue_item_id=job.queue_item_id,
                status=job.status,
                printer_id=printer_id,
                printer_name=printer_names.get(printer_id or -1),
                by_hand=bool(job.by_hand),
                moved=job.id in moved,
                split=bool(job.split_by_hand),
                for_order_id=job.for_order_id,
                stock_order_id=job.stock_order_id,
                counted=job.counted is not False,
                pinned=job.pinned,
                pieces=[PartPieces(part_id=pid, pieces=n) for pid, n in pieces],
                product_plate_id=job.product_plate_id,
                filename=plate.library_file.filename if plate is not None and plate.library_file else None,
                print_time_seconds=svc.plate_duration(plate) if plate is not None else None,
                planned_seconds=times.get(job.id, (None, False))[0],
                learned=times.get(job.id, (None, False))[1],
            )
        )
    with_jobs = planner.allocate(
        specs,
        coming,
        needs,
        svc.merge_reservations(reserved, svc.job_reservations(jobs_rows, open_rows)),
    )
    unplanned = []
    for p in specs:
        short = sum(o.units * p.per_unit - with_jobs.pieces.get(o.id, {}).get(p.id, 0) for o in needs)
        if short > 0:
            unplanned.append(PartPieces(part_id=p.id, pieces=short))

    counts = (len(open_rows), sum(o.quantity for o in open_rows))
    return ProductDetail(
        **await _product_out(db, product, counts),
        stock=stock,
        orders=orders,
        jobs=jobs,
        unplanned=unplanned,
    )


async def _get_product(db: AsyncSession, product_id: int) -> Product:
    product = await svc.load_product(db, product_id)
    if product is None:
        raise HTTPException(404, "Product not found")
    return product


async def _check_plate_files(db: AsyncSession, file_ids: set[int], actor: User | ApiKeyActor | None) -> None:
    """Every file exists, the caller may print it, and it says which printer it is for."""
    from backend.app.api.routes.print_queue import _assert_can_queue_library_file

    files = {}
    if file_ids:
        rows = (await db.execute(LibraryFile.active().where(LibraryFile.id.in_(file_ids)))).scalars()
        files = {f.id: f for f in rows}
    for file_id in sorted(file_ids):
        library_file = files.get(file_id)
        if library_file is None:
            raise HTTPException(404, f"Library file {file_id} not found")
        _assert_can_queue_library_file(library_file, actor)
        if not svc.plate_model(library_file):
            raise HTTPException(
                400,
                f"{library_file.filename} does not say which printer it was sliced for; "
                "slice it or set its printer in File Manager",
            )


async def _set_plate(
    db: AsyncSession,
    product: Product,
    library_file_id: int,
    plate_id: int | None,
    pieces: dict[int, int],
    others: dict[int, int] | None = None,
    *,
    exact: bool = False,
) -> ProductPlate:
    """The product's plate for this file (and plate), new or with these pieces of its parts now. The caller commits.

    A plate it shares with other products is that plate. ``others``: pieces of
    other products' parts on it (None leaves them as they are). With ``exact``
    (a whole product written, PUT) they replace the other products' pieces of
    a plate the product is on already; otherwise the ones named are set and
    the rest stay. With others named, a plate of the file those products are
    on (or hold) is joined rather than a second one made, so the file has one
    plate and prints once; joining one adds to it, whatever ``exact`` says,
    since the product did not know what else it prints.

    The same file as a plate of two products without others named stays two
    plates (a tray file serving two boxes prints trays for one box at a time).
    """
    own_ids = {p.id for p in product.parts}
    candidates = [p for p in await svc.all_plates(db, product) if not sa_inspect(p).was_deleted]
    row = next((p for p in candidates if p.library_file_id == library_file_id and p.plate_id == plate_id), None)
    joined = False
    if row is None and others:
        named = set((await svc.part_owners(db, others)).values())
        same_plate = ProductPlate.plate_id.is_(None) if plate_id is None else ProductPlate.plate_id == plate_id
        printing_theirs = (
            select(ProductPlatePart.plate_id)
            .join(ProductPart, ProductPart.id == ProductPlatePart.part_id)
            .where(ProductPart.product_id.in_(named))
        )
        row = (
            (
                await db.execute(
                    select(ProductPlate)
                    .where(
                        ProductPlate.library_file_id == library_file_id,
                        same_plate,
                        or_(ProductPlate.product_id.in_(named), ProductPlate.id.in_(printing_theirs)),
                    )
                    .order_by(ProductPlate.id)
                )
            )
            .scalars()
            .first()
        )
        joined = row is not None
    if row is None:
        row = ProductPlate(
            product_id=product.id,
            library_file_id=library_file_id,
            plate_id=plate_id,
            sort_order=max((p.sort_order for p in product.plates), default=-1) + 1,
        )
        db.add(row)
        await db.flush()
        product.plates.append(row)
    else:
        replace_others = others is not None and exact and not joined
        current = (await db.execute(select(ProductPlatePart).where(ProductPlatePart.plate_id == row.id))).scalars()
        for piece in list(current):
            if piece.part_id in own_ids or replace_others or piece.part_id in (others or {}):
                await db.delete(piece)
        await db.flush()
    for part_id, n in {**(others or {}), **pieces}.items():
        db.add(ProductPlatePart(plate_id=row.id, part_id=part_id, pieces=n))
    await db.flush()
    return row


async def _let_go(db: AsyncSession, product: Product, plate: ProductPlate) -> None:
    """Take the product's pieces off a plate: a plate printing nothing more goes, one shared passes on."""
    own_ids = {p.id for p in product.parts}
    pieces = list((await db.execute(select(ProductPlatePart).where(ProductPlatePart.plate_id == plate.id))).scalars())
    for piece in pieces:
        if piece.part_id in own_ids:
            await db.delete(piece)
    await db.flush()
    await _settle_holder(db, plate)


async def _settle_holder(db: AsyncSession, plate: ProductPlate) -> None:
    """A plate printing nothing goes; one its holder prints nothing on any more passes to another product on it.

    The new holder is the lowest product id among the ones it prints for. Set by
    id: the products' loaded plate lists are read again (``load_product``) before
    anything relies on them.
    """
    if sa_inspect(plate).was_deleted:
        return
    part_ids = (
        await db.execute(select(ProductPlatePart.part_id).where(ProductPlatePart.plate_id == plate.id))
    ).scalars()
    owners = set((await svc.part_owners(db, part_ids)).values())
    if not owners:
        await db.delete(plate)
    elif plate.product_id not in owners:
        heir = min(owners)
        last = await db.scalar(select(func.max(ProductPlate.sort_order)).where(ProductPlate.product_id == heir))
        plate.product_id = heir
        plate.sort_order = (last if last is not None else -1) + 1
    await db.flush()


async def _check_shared_plates(db: AsyncSession, product: Product) -> None:
    """A plate printing parts of several products: none of them may have matched parts (400).

    Products sharing plates are planned together, and matched parts (a lid and
    its base from one printer) are planned one product at a time.
    """
    for plate in await svc.all_plates(db, product):
        part_ids = (
            await db.execute(select(ProductPlatePart.part_id).where(ProductPlatePart.plate_id == plate.id))
        ).scalars()
        owners = set((await svc.part_owners(db, part_ids)).values())
        if len(owners) < 2:
            continue
        rows = await db.execute(
            select(Product.name)
            .join(ProductPart, ProductPart.product_id == Product.id)
            .where(Product.id.in_(owners), ProductPart.matched.is_(True))
            .distinct()
        )
        matched = sorted(rows.scalars())
        if matched:
            filename = plate.library_file.filename if plate.library_file is not None else f"plate {plate.id}"
            raise HTTPException(
                400,
                f"{filename} prints parts of several products, so none of them may have matched parts; "
                f"{', '.join(matched)} has some",
            )


async def _others_of(db: AsyncSession, product: Product, refs: list[OtherPieceIn] | None) -> dict[int, int] | None:
    """The pieces of other products' parts a plate names, checked: real parts, not this product's, once each."""
    if refs is None:
        return None
    own_ids = {p.id for p in product.parts}
    owners = await svc.part_owners(db, [ref.part_id for ref in refs])
    others: dict[int, int] = {}
    for ref in refs:
        if ref.part_id in own_ids:
            raise HTTPException(400, f"Part {ref.part_id} is this product's: name it in pieces")
        if ref.part_id not in owners:
            raise HTTPException(400, f"No part {ref.part_id}")
        if ref.part_id in others:
            raise HTTPException(400, f"A plate names part {ref.part_id} twice")
        others[ref.part_id] = ref.pieces
    return others


async def _write_skus(db: AsyncSession, product: Product, skus: list[SkuRef]) -> None:
    """Make ``skus`` the product's SKUs. A SKU another product has is refused (409);
    one marked "not printed" is taken over."""
    from backend.app.models.base_sync import ProductSku

    wanted = {ref.sku.strip(): ref.units for ref in skus}
    folded = {sku.casefold() for sku in wanted}
    if len(folded) < len(wanted):
        raise HTTPException(400, "The same SKU twice")
    rows = (await db.execute(select(ProductSku).where(func.lower(ProductSku.sku).in_(folded)))).scalars()
    taken = {row.sku.casefold(): row for row in rows}
    for sku in wanted:
        row = taken.get(sku.casefold())
        if row is not None and row.product_id not in (None, product.id):
            owner = await db.get(Product, row.product_id)
            raise HTTPException(409, f"SKU {sku} is product {owner.name if owner else row.product_id} already")
    for row in list(product.skus):
        if row.sku.casefold() not in folded:
            product.skus.remove(row)
            await db.delete(row)
    for sku, units in wanted.items():
        row = taken.get(sku.casefold())
        if row is None:
            row = ProductSku(sku=sku, product_id=product.id, units=units)
            db.add(row)
            product.skus.append(row)
        else:
            row.product_id = product.id
            row.units = units
    await db.flush()


async def _write_product(db: AsyncSession, product: Product, data: ProductIn, actor: User | ApiKeyActor | None) -> None:
    """Apply ``data`` to ``product``: parts by id, plates by file. The caller commits.

    A plate whose file (and plate) the product had keeps its row, so the
    planner's waiting jobs for it can stay in the queue.
    """
    existing = {p.id: p for p in product.parts}
    for part in data.parts:
        if part.id is not None and part.id not in existing:
            raise HTTPException(400, f"Part {part.id} is not a part of this product")
    await _check_plate_files(db, {plate.library_file_id for plate in data.plates}, actor)
    if data.skus is not None:
        await _write_skus(db, product, data.skus)

    product.name = data.name.strip()
    product.notes = data.notes
    kept_ids = {part.id for part in data.parts if part.id is not None}
    for part_id, part in existing.items():
        if part_id not in kept_ids:
            await db.delete(part)
    parts: list[ProductPart] = []
    for index, part in enumerate(data.parts):
        row = existing.get(part.id) if part.id is not None else None
        if row is None:
            row = ProductPart(product_id=product.id)
            db.add(row)
        row.name = part.name.strip()
        row.quantity = part.quantity
        row.matched = part.matched
        row.finish_minutes = part.finish_minutes
        row.sort_order = index
        parts.append(row)
    await db.flush()
    others = [await _others_of(db, product, plate.others) for plate in data.plates]
    wanted = {(plate.library_file_id, plate.plate_id) for plate in data.plates}
    # A plate left out: this product's pieces come off it (a plate shared with
    # other products stays theirs).
    for plate in await svc.all_plates(db, product):
        if (plate.library_file_id, plate.plate_id) not in wanted and not sa_inspect(plate).was_deleted:
            await _let_go(db, product, plate)
    for index, plate in enumerate(data.plates):
        pieces: dict[int, int] = {}
        for piece in plate.pieces:
            assert piece.part is not None  # names were turned into indexes
            pieces[parts[piece.part].id] = piece.pieces
        row = await _set_plate(db, product, plate.library_file_id, plate.plate_id, pieces, others[index], exact=True)
        if row.product_id == product.id:
            row.sort_order = index
    # Parts taken away may leave a plate it held printing only others' parts.
    for plate in list(product.plates):
        await _settle_holder(db, plate)
    await _check_shared_plates(db, product)
    await db.flush()


async def _follow_base_orders(
    db: AsyncSession, data: ProductIn, also: set[int] | None = None
) -> svc.PassOutcome | None:
    """New or changed SKUs: accepted Base orders still waiting get their product orders, then replan
    them and ``also`` (products just sliced: see ``_newly_sliced``)."""
    from backend.app.services import base_sync

    changed = set(also or ())
    if data.skus:
        changed |= await base_sync.refresh_accepted(db)
    if not changed:
        return None
    return await base_sync.replan_products(db, changed, await base_sync.read_config(db))


async def _newly_sliced(db: AsyncSession, product_id: int, was_unsliced: bool) -> set[int]:
    """The product, when it was not sliced before a change, is now and has open orders: they plan now.

    An order sent to print before its product had plates (a Base order's line
    sent on its own) waits for this; other plate changes leave the plan as it
    is until something replans (``POST /products/{id}/replan``).
    """
    if not was_unsliced:
        return set()
    product = await _get_product(db, product_id)
    if await svc.unsliced(db, product) or not await svc.open_orders(db, product_id):
        return set()
    return {product_id}


async def _plan_response(
    db: AsyncSession,
    product_id: int,
    actor: User | ApiKeyActor | None,
    review_required: bool,
    scope: PrinterScope,
    *,
    reposition: bool = False,
) -> PlanOut:
    # The products behind it in the queue are planned again too (see
    # replan_pass); the answer is about this one. ``reposition``: its kept
    # jobs go where new ones would (an order of it stopped being priority).
    done = await svc.replan_pass(
        db,
        [product_id],
        actor_id=actor.id if actor is not None else None,
        manual_start=review_required,
        printer_ids=scope.printer_ids,
        reposition=[product_id] if reposition else (),
    )
    outcome = done.of(product_id)
    await db.commit()
    await svc.announce_planned(done.item_ids)
    await svc.announce_replanned(done.changed_ids)
    product = await _get_product(db, product_id)
    plan = outcome.plan
    plates = plan.plates if plan is not None else []
    logger.info(
        "[PRODUCTS] Planned product %s: %s plates (%s kept), %s replaced",
        product_id,
        len(plates),
        outcome.kept,
        outcome.replaced,
    )
    return PlanOut(
        product=await _detail(db, product),
        planned_jobs=len(outcome.item_ids) + outcome.kept + outcome.held,
        created=len(outcome.item_ids),
        kept=outcome.kept,
        replaced=outcome.replaced,
        held=outcome.held,
        ready_at={k: _utc(v) for k, v in (plan.ready_at if plan else {}).items() if v is not None},
        finish_at=_utc(max((p.ready for p in plates), default=None)),
        short=[PartPieces(part_id=k, pieces=v) for k, v in sorted((plan.short if plan else {}).items())],
        extra=[PartPieces(part_id=k, pieces=v) for k, v in sorted((plan.extra if plan else {}).items())],
        skipped_plates=[{"plate_id": pid, "reason": why} for pid, why in outcome.skipped_plates],
        **await also_replanned(db, done),
    )


# --- an order's progress and its plates (the Orders page: Base and manual orders) --------------


class PartProgress(BaseModel):
    part_id: int
    name: str
    # Pieces there for the order now (stock, printed), of the ones it needs.
    ready: int
    needed: int
    # Of them, put in as on hand for this order (from the shelf).
    on_hand: int = 0
    # Pieces it needs that are neither there nor coming from a job in the queue
    # (its print was deleted, cancelled or stopped): sending it again plans them.
    missing: int = 0


class ProductProgress(BaseModel):
    product_id: int
    product_order_id: int
    status: str
    units: int
    units_ready: int
    estimated_ready_at: UTCDatetime = None
    # Why an open one has no estimate: "no_printer", "held" or "nothing_queued"; None with one.
    no_estimate_reason: str | None = None
    parts: list[PartProgress]


class PlatePieceOut(BaseModel):
    part_id: int
    name: str
    pieces: int


class PlateFilamentOut(BaseModel):
    type: str
    color: str
    grams: float
    # The tray it takes (global tray id); None when no spool on the printer holds it.
    tray: int | None = None
    # Grams left on the spool after the plate; None when not known.
    left: float | None = None
    # "load" (no spool holds it) or "change" (the spool runs out first) before the plate.
    swap: str | None = None


class PlatePrinterOut(BaseModel):
    id: int
    name: str
    # Can take work now (connected, or an Auto On plug wakes it).
    available: bool


class OrderPlateOut(BaseModel):
    job_id: int
    queue_item_id: int | None
    product_id: int
    product_name: str
    library_file_id: int | None = None
    filename: str | None = None
    plate_index: int | None = None
    has_thumbnail: bool = False
    pieces: list[PlatePieceOut]
    # "planned" (waiting in the queue) or "printing".
    status: str
    # Prints matched parts: pinned to its printer.
    pinned: bool = False
    by_hand: bool = False
    moved: bool = False
    # Split by hand off a bigger plate: the plans keep it as it is.
    split: bool = False
    # Assigned by hand to an order (a product order id): its pieces go there first.
    for_order_id: int | None = None
    printer_id: int | None = None
    printer_name: str | None = None
    # From the queue forecast (a printing plate: its end only).
    start: UTCDatetime = None
    end: UTCDatetime = None
    preferred_printer_id: int | None = None
    # Why it is not on the preferred printer: earlier, filament, unavailable, pieces.
    overruled: str | None = None
    overruled_by_s: int = 0
    swap: str | None = None
    filament: list[PlateFilamentOut] = Field(default_factory=list)
    # The printers it may be preferred on: enabled, of the file's model, allowed by its tags.
    printers: list[PlatePrinterOut] = Field(default_factory=list)
    # A preferred printer can be set: a waiting plate of the plan's, not queued, moved or split by hand.
    editable: bool = False
    # The orders it prints for (one plate may print for several).
    orders: list[str] = Field(default_factory=list)
    # The time the plan used (its queue job's); learned: from the plate's history, not the slicer's.
    planned_seconds: int | None = None
    learned: bool = False


async def order_progress(db: AsyncSession, orders: list[ProductOrder], forecast=None) -> dict[int, ProductProgress]:
    """Product order id -> its parts there of the ones it needs, and when it is expected (open ones).

    ``forecast``: the queue forecast to use (built when needed and not given).
    """
    from backend.app.services.queue_forecast import build_queue_forecast

    result: dict[int, ProductProgress] = {}
    live = [po for po in orders if po.status in ("open", "done")]
    for product_id in sorted({po.product_id for po in live}):
        product = await svc.load_product(db, product_id)
        if product is None:
            continue
        specs = svc.part_specs(product)
        names = {p.id: p.name for p in product.parts}
        open_rows = await svc.open_orders(db, product_id)
        pool = await svc.order_pool(db, product)
        needs = svc.needs_of(open_rows)
        reserved = await svc.stock_reservations(db, open_rows)
        allocation = planner.allocate(specs, pool, needs, reserved)
        # The same with the pieces still coming from the queue: what is left over is missing.
        coming = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
        part_ids = {spec.id for spec in specs}
        queued = await svc.queued_jobs(db, product_id)
        for job in queued:
            planner.pool_add(coming, svc.piece_printer(job), svc.counted_pieces(job, part_ids))
        with_queue = planner.allocate(
            specs,
            coming,
            needs,
            svc.merge_reservations(reserved, svc.job_reservations(queued, open_rows)),
        )
        estimates: dict = {}
        reasons: dict = {}
        if open_rows:
            if forecast is None:
                forecast = await build_queue_forecast(db)
            estimates, reasons = await svc.order_forecast(db, product, pool, open_rows, forecast)
        for po in (po for po in live if po.product_id == product_id):
            done = po.status == "done"
            parts = [
                PartProgress(
                    part_id=spec.id,
                    name=names.get(spec.id, ""),
                    ready=(
                        po.quantity * spec.per_unit
                        if done
                        else min(allocation.pieces.get(po.id, {}).get(spec.id, 0), po.quantity * spec.per_unit)
                    ),
                    needed=po.quantity * spec.per_unit,
                    missing=(
                        0
                        if done
                        else max(0, po.quantity * spec.per_unit - with_queue.pieces.get(po.id, {}).get(spec.id, 0))
                    ),
                )
                for spec in specs
            ]
            result[po.id] = ProductProgress(
                product_id=product_id,
                product_order_id=po.id,
                status=po.status,
                units=po.quantity,
                units_ready=po.quantity if done else allocation.units.get(po.id, 0),
                estimated_ready_at=None if done else _utc(estimates.get(po.id)),
                no_estimate_reason=None if done else reasons.get(po.id),
                parts=parts,
            )
    return result


async def order_plates_out(db: AsyncSession, product_order_ids: set[int]) -> list[OrderPlateOut]:
    """The plates the plan prints for these (open) product orders, the printing ones first, then by
    forecast start: where and when each prints, the filament it takes, the printers it may be preferred on.
    """
    plates = await svc.order_plates(db, product_order_ids)
    names = dict((await db.execute(select(Printer.id, Printer.name))).all())
    times = await svc.planned_times(db, [entry.job for entry in plates])
    result = []
    for entry in plates:
        job, plate, product = entry.job, entry.plate, entry.product
        info = job.plan_info or {}
        # A shared plate prints for several products: their pieces are named by product.
        part_names = svc.piece_names(entry.products)
        library_file = plate.library_file if plate is not None else None
        result.append(
            OrderPlateOut(
                job_id=job.id,
                queue_item_id=job.queue_item_id,
                product_id=product.id,
                product_name=" + ".join(p.name for p in entry.products),
                library_file_id=library_file.id if library_file is not None else None,
                filename=library_file.filename if library_file is not None else None,
                plate_index=plate.plate_id if plate is not None else None,
                has_thumbnail=bool(library_file is not None and library_file.thumbnail_path),
                pieces=[
                    PlatePieceOut(part_id=part_id, name=part_names.get(part_id, f"#{part_id}"), pieces=n)
                    for part_id, n in svc.job_pieces(job, set(part_names))
                ],
                status=entry.status,
                pinned=bool(job.pinned),
                by_hand=bool(job.by_hand),
                moved=entry.moved,
                split=bool(job.split_by_hand),
                for_order_id=job.for_order_id,
                printer_id=entry.printer_id,
                printer_name=names.get(entry.printer_id) if entry.printer_id is not None else None,
                start=_utc(entry.start),
                end=_utc(entry.end),
                preferred_printer_id=job.preferred_printer_id,
                overruled=info.get("overruled") if job.preferred_printer_id is not None else None,
                overruled_by_s=int(info.get("overruled_by_s") or 0),
                swap=info.get("swap"),
                filament=[PlateFilamentOut(**f) for f in info.get("filament") or [] if isinstance(f, dict)],
                printers=[PlatePrinterOut(id=c.printer_id, name=c.name, available=c.available) for c in entry.choices],
                editable=entry.status == "planned"
                and not job.by_hand
                and not entry.moved
                and not job.split_by_hand
                and job.for_order_id is None,
                orders=[tag.label for tag in entry.orders],
                planned_seconds=times.get(job.id, (None, False))[0],
                learned=times.get(job.id, (None, False))[1],
            )
        )
    return result


class TakenPartOut(BaseModel):
    part_id: int
    name: str
    pieces: int


class TakenFromOut(BaseModel):
    """An open order whose pieces an order took (services/products.py, "what an order has"), and what
    prints for it now instead."""

    product_order_id: int
    label: str
    title: str
    parts: list[TakenPartOut]
    plates: list[OrderPlateOut]


async def taken_from_out(db: AsyncSession, product_order_ids: set[int]) -> list[TakenFromOut]:
    """What these (open) product orders took of what other open orders had, to make their due date or as
    priority orders (``ProductOrder.kept``'s ``took``), with the plates printing for those orders now."""
    if not product_order_ids:
        return []
    takers = (
        await db.execute(
            select(ProductOrder).where(ProductOrder.id.in_(product_order_ids), ProductOrder.status == "open")
        )
    ).scalars()
    took: dict[int, dict[int, int]] = {}
    for taker in takers:
        for other, by_part in svc.took_of(taker).items():
            into = took.setdefault(other, {})
            for part_id, n in by_part.items():
                into[part_id] = into.get(part_id, 0) + n
    if not took:
        return []
    rows = list(
        (
            await db.execute(
                select(ProductOrder)
                .where(ProductOrder.id.in_(set(took)), ProductOrder.status == "open")
                .order_by(ProductOrder.id)
            )
        ).scalars()
    )
    tags = await svc._order_tag_lookup(db, rows)
    part_ids = {part_id for by_part in took.values() for part_id in by_part}
    names = dict((await db.execute(select(ProductPart.id, ProductPart.name).where(ProductPart.id.in_(part_ids)))).all())
    result = []
    for row in rows:
        tag = tags.get(row.id)
        result.append(
            TakenFromOut(
                product_order_id=row.id,
                label=tag.label if tag is not None else f"#{row.id}",
                title=tag.title if tag is not None else f"#{row.id}",
                parts=[
                    TakenPartOut(part_id=part_id, name=names.get(part_id, f"#{part_id}"), pieces=n)
                    for part_id, n in sorted(took[row.id].items())
                ],
                plates=await order_plates_out(db, {row.id}),
            )
        )
    return result


# --- routes --------------------------------------------------------------------------


@router.get("", response_model=list[ProductOut])
@router.get("/", response_model=list[ProductOut])
async def list_products(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    rows = list((await db.execute(select(Product.id).order_by(func.lower(Product.name), Product.id))).scalars())
    counts = await _open_counts(db, rows)
    result = []
    for product_id in rows:
        product = await svc.load_product(db, product_id)
        if product is not None:
            result.append(ProductOut(**await _product_out(db, product, counts.get(product_id, (0, 0)))))
    return result


async def _settings_out(db: AsyncSession) -> ProductSettingsOut:
    from backend.app.api.routes.settings import get_setting

    sjf = (await get_setting(db, "queue_shortest_first") or "").lower() == "true"
    plan = await svc.read_plan_settings(db)
    return ProductSettingsOut(
        plate_cost_minutes=await svc.read_plate_cost_minutes(db),
        prefer_margin_minutes=plan.prefer_minutes,
        prefer_margin_pct=plan.prefer_pct,
        filament_swap_minutes=plan.swap_minutes,
        force_color=plan.force_color,
        hand_prints_count=plan.hand_prints_count,
        sjf_enabled=sjf,
        reservation_yield=plan.reservation_yield,
        learn_history=plan.learn_history,
    )


@router.get("/settings", response_model=ProductSettingsOut)
async def get_product_settings(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    return await _settings_out(db)


@router.put("/settings", response_model=ProductSettingsOut)
async def put_product_settings(
    data: ProductSettings,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    await svc.write_plate_cost_minutes(db, data.plate_cost_minutes)
    await svc.write_plan_settings(
        db,
        prefer_minutes=data.prefer_margin_minutes,
        prefer_pct=data.prefer_margin_pct,
        swap_minutes=data.filament_swap_minutes,
        force_color=data.force_color,
        hand_prints_count=data.hand_prints_count,
        reservation_yield=data.reservation_yield,
        learn_history=data.learn_history,
    )
    await db.commit()
    return await _settings_out(db)


@router.get("/file-info/{library_file_id}", response_model=PlateFile)
async def plate_file_info(
    library_file_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """What a file would bring as a plate: model, time, objects (to prefill the pieces)."""
    from backend.app.api.routes.print_queue import _assert_can_queue_library_file

    library_file = (
        await db.execute(LibraryFile.active().where(LibraryFile.id == library_file_id))
    ).scalar_one_or_none()
    if library_file is None:
        raise HTTPException(404, "Library file not found")
    _assert_can_queue_library_file(library_file, actor)
    return _file_info(library_file)


# --- which orders a job prints for -----------------------------------------------------------


class OrderTagOut(BaseModel):
    product_order_id: int
    # An Allegro nick, else the shop's order number (or the order's notes).
    label: str
    # Shown on hover: the Base order id and where it came from.
    title: str
    base_order_id: int | None = None
    # "allegro" or "shop" for an order from Base; None for one entered by hand.
    source_kind: str | None = None
    ship_by: UTCDatetime = None
    due: UTCDatetime = None
    # A priority order: its plates go to the front of the queue.
    priority: bool = False


class JobOrdersOut(BaseModel):
    orders: list[OrderTagOut]
    # Its pieces go to no open order: it prints for stock.
    for_stock: bool = False
    # Made for a stock order (/stock-orders): its id and name.
    stock_order_id: int | None = None
    stock_name: str | None = None


class OrderTagsOut(BaseModel):
    # queue job id -> the orders it prints for (waiting and printing jobs).
    items: dict[int, JobOrdersOut]
    # printer id -> the orders of what it prints now.
    printers: dict[int, JobOrdersOut]


@router.get("/order-tags", response_model=OrderTagsOut)
async def order_tags(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """Which orders the planner's waiting and printing jobs print for, to label them in the queue,
    on the timeline and on the printer cards. Stock goes to the orders first, then the jobs in the
    order they print, soonest due first; one plate may serve several orders.
    """
    items, printers = await svc.order_tags(db)

    def out(entry) -> JobOrdersOut:
        return JobOrdersOut(
            orders=[
                OrderTagOut(**{**t.__dict__, "ship_by": _utc(t.ship_by), "due": _utc(t.due)}) for t in entry.orders
            ],
            for_stock=entry.for_stock,
            stock_order_id=entry.stock_order_id,
            stock_name=entry.stock_name,
        )

    return OrderTagsOut(
        items={k: out(v) for k, v in items.items()},
        printers={k: out(v) for k, v in printers.items()},
    )


# --- orders entered by hand (the Orders page's second tab) ----------------------------------------

MANUAL_CLOSED_LIMIT = 50


class ManualOrderOut(BaseModel):
    id: int
    # As the queue labels it: its notes (cut short), else "#<id>".
    label: str
    product_id: int
    product_name: str
    has_thumbnail: bool = False
    thumbnail_version: str | None = None
    quantity: int
    due_date: UTCDatetime = None
    notes: str | None
    status: str
    created_at: UTCDatetime = None
    completed_at: UTCDatetime = None
    units_ready: int = 0
    parts: list[PartProgress] = Field(default_factory=list)
    # From the queue forecast; None when nothing planned finishes it (no_estimate_reason says why).
    estimated_ready_at: UTCDatetime = None
    no_estimate_reason: str | None = None
    # The plan's waiting and printing plates that print for it, and the printers printing one now.
    plates: int = 0
    printing_on: list[str] = Field(default_factory=list)
    # A priority order: its plates go to the front of the print queue (PUT .../priority).
    priority: bool = False


def _entered_by_hand():
    """Product orders that are not a Base order's (entered on the Products page or through the API)."""
    from backend.app.services.base_sync import EXTERNAL_SOURCE

    return or_(ProductOrder.external_source.is_(None), ProductOrder.external_source != EXTERNAL_SOURCE)


@router.get("/orders", response_model=list[ManualOrderOut])
async def list_manual_orders(
    state: Literal["open", "closed"] = "open",
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
):
    """Orders entered by hand, of every product: the ones a queue chip labels "#<id>" (or by their notes).

    ``open`` (the default): every open one, in the order they share the stock
    (priority ones first, then soonest due, then arrival), with what is there of it, when it is
    expected and the plates printing for it. ``closed``: the last done and
    cancelled ones, newest first. A Base order's product orders are on the
    Base tab, not here.
    """
    query = select(ProductOrder).where(_entered_by_hand())
    if state == "open":
        rows = sorted((await db.execute(query.where(ProductOrder.status == "open"))).scalars(), key=svc.order_sort_key)
    else:
        rows = list(
            (
                await db.execute(
                    query.where(ProductOrder.status != "open")
                    .order_by(ProductOrder.completed_at.desc().nulls_last(), ProductOrder.id.desc())
                    .limit(MANUAL_CLOSED_LIMIT)
                )
            ).scalars()
        )
    if not rows:
        return []
    products = {pid: await svc.load_product(db, pid) for pid in sorted({o.product_id for o in rows})}
    labels = await svc._order_tag_lookup(db, rows)
    progress = await order_progress(db, rows)
    plates: dict[int, int] = {}
    printing_on: dict[int, list[str]] = {}
    if state == "open":
        by_item, by_printer = await svc.order_tags(db)
        for entry in by_item.values():
            for tag in entry.orders:
                plates[tag.product_order_id] = plates.get(tag.product_order_id, 0) + 1
        printer_names = dict((await db.execute(select(Printer.id, Printer.name))).all())
        for printer_id, entry in sorted(by_printer.items()):
            for tag in entry.orders:
                printing_on.setdefault(tag.product_order_id, []).append(printer_names.get(printer_id, f"#{printer_id}"))
    result = []
    for order in rows:
        product = products.get(order.product_id)
        if product is None:
            continue
        done = progress.get(order.id)
        result.append(
            ManualOrderOut(
                id=order.id,
                label=labels[order.id].label if order.id in labels else f"#{order.id}",
                product_id=product.id,
                product_name=product.name,
                has_thumbnail=svc.has_thumbnail(product),
                thumbnail_version=svc.thumbnail_version(product),
                quantity=order.quantity,
                due_date=order.due_date,
                notes=order.notes,
                status=order.status,
                created_at=order.created_at,
                completed_at=order.completed_at,
                units_ready=done.units_ready if done is not None else 0,
                parts=done.parts if done is not None else [],
                estimated_ready_at=done.estimated_ready_at if done is not None else None,
                no_estimate_reason=done.no_estimate_reason if done is not None else None,
                plates=plates.get(order.id, 0),
                printing_on=printing_on.get(order.id, []),
                priority=bool(order.priority),
            )
        )
    return result


@router.get("/orders/{order_id}/plates", response_model=list[OrderPlateOut])
async def manual_order_plates(order_id: int, db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """The plates the plan prints for an order entered by hand, as ``GET /base-sync/orders/{id}/plates``
    lists a Base order's: the printing ones first, then by forecast start."""
    order = await _get_order(db, order_id)
    if order.status != "open":
        return []
    return await order_plates_out(db, {order.id})


@router.get("/orders/{order_id}/taken", response_model=list[TakenFromOut])
async def manual_order_taken(order_id: int, db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """What an order entered by hand took of what other open orders had (it would be late without it, or
    it is a priority order), and what prints for them now, as ``GET /base-sync/orders/{id}/taken``."""
    order = await _get_order(db, order_id)
    return await taken_from_out(db, {order.id})


# --- cancelling an order's print in the queue ---------------------------------------------


class QueueJobCancelIn(BaseModel):
    # What becomes of the pieces the job was to print: "replan" plans them again
    # (the print comes back, maybe on another printer or plate), "stock" puts
    # them in stock as on hand, "withdraw" takes ``orders`` out of production.
    then: Literal["replan", "stock", "withdraw"]
    # withdraw: product order ids, as GET /products/order-tags lists them for
    # the job; a Base order is withdrawn whole.
    orders: list[int] = Field(default_factory=list, max_length=100)


class QueueJobCancelOut(AlsoReplanned):
    # Products planned again, and the queue jobs the plans made and kept.
    replanned: list[int]
    created: int = 0
    kept: int = 0
    # stock: the pieces put in stock.
    stocked: list[PartPieces] = Field(default_factory=list)
    # withdraw: the product orders taken out, and the Base orders among them.
    withdrawn: list[int] = Field(default_factory=list)
    withdrawn_base_orders: list[int] = Field(default_factory=list)
    # Pieces the open orders still need that no plate can make.
    short: list[PartPieces] = Field(default_factory=list)


@router.post("/queue-items/{item_id}/cancel", response_model=QueueJobCancelOut)
async def cancel_queue_job(
    item_id: int,
    data: QueueJobCancelIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(Permission.QUEUE_UPDATE_ALL, Permission.QUEUE_UPDATE_OWN)
    ),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Cancel a waiting queue job the planner made for orders, and say what becomes of its pieces.

    A plain cancel (POST /queue/{id}/cancel) leaves the orders short with
    nothing in the queue to make up for it, until something else replans the
    product. Here the job is cancelled and then, by ``then``: the product is
    planned again (``replan``), its pieces go into stock as pieces of no known
    printer first (``stock``: someone has them), or ``orders`` are withdrawn
    first (``withdraw``: a Base order whole, as its Withdraw does). Each product
    changed is planned again, which also shrinks or drops a plate other orders
    shared.
    """
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.finance_budget import release_budget_reservation
    from backend.app.services.print_scheduler import scheduler

    user, can_modify_all = auth_result
    item = await db.get(PrintQueueItem, item_id)
    if item is None or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if not can_modify_all and item.created_by_id != (user.id if user else None):
        raise HTTPException(403, "You can only cancel your own queue items")
    if item.status != "pending" or item.dispatching_at is not None:
        raise HTTPException(409, "Only a waiting job can be cancelled here; stop a printing one")
    job = await svc.job_of_item(db, item)
    if job is None:
        raise HTTPException(409, "The planner did not make this job for an order")
    if data.then == "withdraw" and not data.orders:
        raise HTTPException(400, "Say which orders to withdraw")
    if job.stock_order_id is not None and data.then != "replan":
        raise HTTPException(400, "The job prints for stock: plan it again, or cancel its stock order")
    # A job of a shared plate prints for several products: their pieces, their plans.
    part_ids = await svc.job_part_ids(db, job)
    printing_for = (await svc.job_products(db, [job]))[job.id]

    item.status = "cancelled"
    item.completed_at = datetime.now(timezone.utc)
    await release_budget_reservation(db, source_type="print_queue", source_id=item.id, status="released")
    await db.flush()
    # The job follows its queue job now, not at the next plan.
    await svc.after_queue_items_changed(db, [item.id])

    actor_id = actor.id if actor is not None else None
    changed = set(printing_for)
    out = QueueJobCancelOut(replanned=[])
    if data.then == "stock":
        stocked = svc.put_pieces_in_stock(db, job, part_ids, actor_id=actor_id, note=f"Queue job {item.id}: on hand")
        out.stocked = [PartPieces(part_id=k, pieces=n) for k, n in stocked]
    elif data.then == "withdraw":
        withdrawal = await svc.withdraw_orders(db, data.orders)
        changed |= withdrawal.products
        out.withdrawn = withdrawal.orders
        out.withdrawn_base_orders = withdrawal.base_orders
    await db.flush()

    created: list[int] = []
    short: dict[int, int] = {}
    done = await svc.replan_pass(
        db,
        changed,
        actor_id=actor_id,
        # Waiting for Start carries over by choice, not for the hold of the job taken out.
        manual_start=review_required or await svc.waits_for_start(db, [item], changed),
        printer_ids=printer_scope.printer_ids,
    )
    # What it says is about the products changed here; the ones planned
    # again behind them get their new jobs announced all the same.
    counted: set[int] = set()
    for product_id in sorted(changed):
        outcome = done.of(product_id)
        out.replanned.append(product_id)
        # Products planned together share one plan: counted once.
        if id(outcome) in counted:
            continue
        counted.add(id(outcome))
        created += outcome.item_ids
        out.kept += outcome.kept
        if outcome.plan is not None:
            for part_id, n in outcome.plan.short.items():
                short[part_id] = short.get(part_id, 0) + n
    await db.commit()
    await svc.announce_planned(done.item_ids)
    await svc.announce_replanned(done.changed_ids)
    scheduler.notify_dispatch_cancelled(item_id)
    out.created = len(created)
    out.short = [PartPieces(part_id=k, pieces=n) for k, n in sorted(short.items()) if n > 0]
    report = await also_replanned(db, done)
    out.also_replanned, out.plan_failed = report["also_replanned"], report["plan_failed"]
    logger.info(
        "[PRODUCTS] Cancelled queue job %s (%s): replanned %s, %s new, %s kept",
        item_id,
        data.then,
        out.replanned,
        out.created,
        out.kept,
    )
    return out


# --- moving a plate to another printer (services/plate_move.py) ------------------------------


class MovePlateOut(BaseModel):
    plate_id: int
    library_file_id: int | None = None
    filename: str | None = None
    plate_index: int | None = None
    product_name: str
    pieces: list[PlatePieceOut]
    # The time the plan counts for it (its history's, else the slicer's).
    duration_s: int


class MoveTargetOut(BaseModel):
    printer_id: int
    name: str
    model: str | None = None
    # Can take work now (connected, or an Auto On plug wakes it).
    available: bool = False
    allowed: bool
    # Why it cannot take the pieces: current, disabled, no_model, no_plate, tags, guard.
    reason: str | None = None
    # The model guard's words, for reason "guard".
    detail: str | None = None
    # The plates that would print the pieces there, and how long they take.
    plates: list[MovePlateOut] = Field(default_factory=list)
    duration_s: int = 0
    # Pieces printed beyond the ones moved (they go to stock).
    surplus: list[PlatePieceOut] = Field(default_factory=list)
    # More plates than the jobs moved.
    split: bool = False
    # Other files than now (another model, or other plates of it).
    swap: bool = False
    # Matched pieces: "here" (a set on that printer) or "elsewhere" (they pair with another printer's).
    pairs: Literal["here", "elsewhere"] | None = None
    # What the printer tags say: "missing" (reason "tags": it lacks a required tag; ``tag_printers``
    # carry it without priority), "exclusive" (reason "tags": it takes only jobs with ``tag_names``),
    # "prefers" (allowed, but the tags prefer ``tag_printers``: they give them priority).
    tag_note: Literal["missing", "exclusive", "prefers"] | None = None
    tag_names: list[str] = Field(default_factory=list)
    tag_printers: list[str] = Field(default_factory=list)


class MoveJobOut(BaseModel):
    queue_item_id: int | None
    filename: str | None = None
    plate_index: int | None = None
    pieces: list[PlatePieceOut]


class MoveOptionsOut(BaseModel):
    queue_item_id: int
    job_id: int
    # A waiting product plate (the plan's, or its file queued by hand), not started, not being sent.
    movable: bool
    # Why not: not_planned or being_sent.
    reason: str | None = None
    # Queued by hand: it moves alone and stays the user's (it can still be pinned or freed too).
    by_hand: bool = False
    printer_id: int | None = None
    printer_name: str | None = None
    # The products the moved plates print for (several: a shared plate).
    products: list[str]
    # Every piece that moves.
    pieces: list[PlatePieceOut]
    # The plate itself, then the waiting plates of its set that move with it (a lid's base).
    jobs: list[MoveJobOut]
    targets: list[MoveTargetOut]


class MovePlateIn(BaseModel):
    printer_id: int


class MoveResultOut(PlanOut):
    # The queue jobs made on the new printer, and the ones they replaced.
    moved: list[int] = Field(default_factory=list)
    removed: list[int] = Field(default_factory=list)


def _move_pieces(pieces, names: dict[int, str]) -> list[PlatePieceOut]:
    return [PlatePieceOut(part_id=p, name=names.get(p, f"#{p}"), pieces=n) for p, n in sorted(pieces)]


async def _move_options_out(db: AsyncSession, options, scope: PrinterScope) -> MoveOptionsOut:
    names = options.part_names
    product_names = {product.id: product.name for product in options.products}
    printer_names = {t.printer.id: t.printer.name for t in options.targets}
    if options.printer_id is not None and options.printer_id not in printer_names:
        printer = await db.get(Printer, options.printer_id)
        printer_names[options.printer_id] = printer.name if printer is not None else f"#{options.printer_id}"
    jobs = []
    for job in options.group:
        item = options.items.get(job.queue_item_id or -1)
        library_file = await db.get(LibraryFile, item.library_file_id) if item and item.library_file_id else None
        jobs.append(
            MoveJobOut(
                queue_item_id=job.queue_item_id,
                filename=library_file.filename if library_file is not None else None,
                plate_index=item.plate_id if item is not None else None,
                pieces=_move_pieces(svc.job_pieces(job, set(names)), names),
            )
        )
    targets = []
    for target in options.targets:
        if not scope.allows(target.printer.id):
            continue
        targets.append(
            MoveTargetOut(
                printer_id=target.printer.id,
                name=target.printer.name,
                model=target.printer.model,
                available=target.available,
                allowed=target.allowed,
                reason=target.reason,
                detail=target.detail,
                plates=[
                    MovePlateOut(
                        plate_id=option.plate.id,
                        library_file_id=option.plate.library_file_id,
                        filename=option.plate.library_file.filename if option.plate.library_file else None,
                        plate_index=option.plate.plate_id,
                        product_name=product_names.get(option.plate.product_id)
                        or next((p.name for p in options.products if p.id == option.plate.product_id), "")
                        or f"#{option.plate.product_id}",
                        pieces=_move_pieces(option.pieces, names),
                        duration_s=option.duration_s,
                    )
                    for option in target.plates
                ],
                duration_s=target.duration_s,
                surplus=_move_pieces(target.surplus.items(), names),
                split=target.split,
                swap=target.swap,
                pairs=target.pairs,  # type: ignore[arg-type]
                tag_note=target.tag_note,  # type: ignore[arg-type]
                tag_names=target.tag_names,
                tag_printers=target.tag_printers,
            )
        )
    return MoveOptionsOut(
        queue_item_id=options.item.id,
        job_id=options.job.id,
        movable=options.movable,
        reason=options.reason,
        by_hand=bool(options.job.by_hand),
        printer_id=options.printer_id,
        printer_name=printer_names.get(options.printer_id or -1),
        products=[product.name for product in options.products],
        pieces=_move_pieces(options.pieces.items(), names),
        jobs=jobs,
        targets=targets,
    )


@router.get("/queue-items/{item_id}/move-options", response_model=MoveOptionsOut)
async def queue_job_move_options(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Where a waiting product plate (the plan's, or its file queued by hand) may go: every printer,
    with the plates of its model that would print the same pieces there (or why it cannot), and what
    the move changes: other files, more plates than now (``split``), pieces nobody asked for
    (``surplus``), and for matched parts whether they still make a set on that printer (``pairs``).
    The plan's waiting plates of its set on the same printer (a lid's base) move with it and are
    listed in ``jobs``; one queued by hand moves alone and stays queued by hand (``by_hand``).
    """
    from backend.app.services import plate_move

    try:
        options = await plate_move.move_options(db, item_id)
    except plate_move.MoveError as e:
        raise HTTPException(e.status, e.detail or e.code) from e
    if not printer_scope.allows(options.item.printer_id):
        raise HTTPException(404, "Queue item not found")
    return await _move_options_out(db, options, printer_scope)


@router.post("/queue-items/{item_id}/move", response_model=MoveResultOut)
async def move_queue_job(
    item_id: int,
    data: MovePlateIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(Permission.QUEUE_UPDATE_ALL, Permission.QUEUE_UPDATE_OWN)
    ),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Move a waiting plate of the plan's (with the rest of its set on that printer) to another printer,
    of any model: the pieces go to that printer on its model's plates, pinned there and kept by the
    next plans as moved by hand; then the product is planned again. Never a file of another model:
    each plate is the printer's model and passes the model guard, or nothing changes (400).
    """
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services import base_sync, plate_move

    user, can_modify_all = auth_result
    item = await db.get(PrintQueueItem, item_id)
    if item is None or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if not printer_scope.allows(data.printer_id):
        raise HTTPException(400, "The printer is outside your printers")
    if not can_modify_all and item.created_by_id != (user.id if user else None):
        raise HTTPException(403, "You can only move your own queue items")
    try:
        result = await plate_move.move_job(
            db, item_id, data.printer_id, actor_id=actor.id if actor is not None else None
        )
    except plate_move.MoveError as e:
        await db.rollback()
        raise HTTPException(e.status, e.detail or e.code) from e
    # A plan for Base orders makes jobs that wait for Start when the Base settings say so.
    open_orders = await svc.open_orders(db, result.product_id)
    manual_start = review_required or (
        any(o.external_source == base_sync.EXTERNAL_SOURCE for o in open_orders)
        and (await base_sync.read_config(db)).manual_start
    )
    plan = await _plan_response(db, result.product_id, actor, manual_start, printer_scope)
    # The moved jobs are new queue jobs: the queue's listeners (other screens, devices) hear of them.
    await svc.announce_planned(result.created)
    await svc.announce_replanned([result.product_id])
    return MoveResultOut(**plan.model_dump(), moved=result.created, removed=result.removed)


# --- splitting a plate into smaller plates (services/plate_split.py) --------------------------


class SplitPlateOut(MovePlateOut):
    # The printers it may go on (enabled, of its model, its tags let it, the
    # model guard passes, within your printers), the default first.
    printers: list[int]


class SplitOut(BaseModel):
    plates: list[SplitPlateOut]
    duration_s: int
    # Pieces printed beyond the plate's (they go to stock).
    surplus: list[PlatePieceOut] = Field(default_factory=list)


class SplitPrinterOut(BaseModel):
    id: int
    name: str
    # Can take work now (connected, or an Auto On plug wakes it).
    available: bool = False


class SetPartOut(BaseModel):
    part_id: int
    per_unit: int


class MatchedSetOut(BaseModel):
    # A product's matched parts (a lid and its base): its pieces pair by printer.
    product: str
    parts: list[SetPartOut]


class SplitOptionsOut(BaseModel):
    queue_item_id: int
    job_id: int
    # A waiting plate of the plan's printing more than one piece, with smaller plates to print them.
    splittable: bool
    # Why not: not_planned, being_sent, one_piece, no_smaller.
    reason: str | None = None
    printer_id: int | None = None
    printer_name: str | None = None
    model: str | None = None
    filename: str | None = None
    plate_index: int | None = None
    # The products it prints for (several: a shared plate).
    products: list[str]
    pieces: list[PlatePieceOut]
    # The time the plan counts for it now.
    duration_s: int | None = None
    # The ways to split it: nothing extra first, then the fewest plates, then the shortest.
    splits: list[SplitOut] = Field(default_factory=list)
    # The printers the splits' plates name.
    printers: list[SplitPrinterOut] = Field(default_factory=list)
    sets: list[MatchedSetOut] = Field(default_factory=list)


class SplitPlateIn(BaseModel):
    plate_id: int
    printer_id: int


class SplitPlateRequest(BaseModel):
    plates: list[SplitPlateIn] = Field(min_length=2, max_length=50)


class SplitResultOut(PlanOut):
    # The queue jobs made, and the one they replaced.
    split: list[int] = Field(default_factory=list)
    removed: list[int] = Field(default_factory=list)


async def _split_options_out(db: AsyncSession, options, scope: PrinterScope) -> SplitOptionsOut:
    from backend.app.services import plate_split

    names = options.part_names
    product_names = options.product_names
    printer_name = None
    if options.printer_id is not None:
        printer = options.printers.get(options.printer_id) or await db.get(Printer, options.printer_id)
        printer_name = printer.name if printer is not None else f"#{options.printer_id}"
    library_file = (
        await db.get(LibraryFile, options.item.library_file_id) if options.item.library_file_id is not None else None
    )
    splits = []
    for split in options.splits:
        plates = []
        for split_plate in split.plates:
            option = split_plate.option
            plate = option.plate
            plates.append(
                SplitPlateOut(
                    plate_id=plate.id,
                    library_file_id=plate.library_file_id,
                    filename=plate.library_file.filename if plate.library_file else None,
                    plate_index=plate.plate_id,
                    product_name=product_names.get(plate.product_id, f"#{plate.product_id}"),
                    pieces=_move_pieces(option.pieces, names),
                    duration_s=option.duration_s,
                    printers=[pid for pid in split_plate.printers if scope.allows(pid)],
                )
            )
        # A plate with no printer of yours: not a way you can split it.
        if any(not p.printers for p in plates):
            continue
        splits.append(
            SplitOut(plates=plates, duration_s=split.duration_s, surplus=_move_pieces(split.surplus.items(), names))
        )
    named = sorted({pid for split in splits for plate in split.plates for pid in plate.printers})
    sets = []
    for product_id, parts in sorted(options.sets.items()):
        if len(parts) < 2 or not set(parts) & set(options.pieces):
            continue
        sets.append(
            MatchedSetOut(
                product=product_names.get(product_id, f"#{product_id}"),
                parts=[SetPartOut(part_id=p, per_unit=n) for p, n in sorted(parts.items())],
            )
        )
    # Splits whose plates fit none of your printers leave none: no smaller plates for you.
    reason = options.reason if not options.splittable else (None if splits else plate_split.NO_SMALLER)
    return SplitOptionsOut(
        queue_item_id=options.item.id,
        job_id=options.job.id,
        splittable=reason is None,
        reason=reason,
        printer_id=options.printer_id,
        printer_name=printer_name,
        model=options.model,
        filename=library_file.filename if library_file is not None else None,
        plate_index=options.item.plate_id,
        products=[product.name for product in options.products],
        pieces=_move_pieces(options.pieces.items(), names),
        duration_s=options.item.print_time_seconds,
        splits=splits,
        printers=[
            SplitPrinterOut(id=pid, name=options.printers[pid].name, available=options.available.get(pid, False))
            for pid in named
            if pid in options.printers
        ],
        sets=sets,
    )


@router.get("/queue-items/{item_id}/split-options", response_model=SplitOptionsOut)
async def queue_job_split_options(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """How a waiting product plate (the plan's, or its file queued by hand) printing more than one
    piece may print on smaller plates of its model instead: each way (``splits``) with its plates,
    the printers each may go on (its own printer first when it may) and the pieces printed beyond
    the plate's (``surplus``); ``sets`` says which parts pair by printer (a lid and its base), so
    splitting them over printers can warn. Split plates of one queued by hand stay queued by hand.
    """
    from backend.app.services import plate_move, plate_split

    try:
        options = await plate_split.split_options(db, item_id)
    except plate_move.MoveError as e:
        raise HTTPException(e.status, e.detail or e.code) from e
    if not printer_scope.allows(options.item.printer_id):
        raise HTTPException(404, "Queue item not found")
    return await _split_options_out(db, options, printer_scope)


@router.post("/queue-items/{item_id}/split", response_model=SplitResultOut)
async def split_queue_job(
    item_id: int,
    data: SplitPlateRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(Permission.QUEUE_UPDATE_ALL, Permission.QUEUE_UPDATE_OWN)
    ),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Split a waiting plate of the plan's into smaller plates of its model, each on the printer given
    for it: one of the ways ``split-options`` offers, or nothing changes (400). The new plates are
    pinned there and kept by the next plans as split by hand; then the product is planned again.
    Never a file of another model: each printer is the plate's model and passes the model guard.
    """
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services import base_sync, plate_move, plate_split

    user, can_modify_all = auth_result
    item = await db.get(PrintQueueItem, item_id)
    if item is None or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if not all(printer_scope.allows(p.printer_id) for p in data.plates):
        raise HTTPException(400, "The printer is outside your printers")
    if not can_modify_all and item.created_by_id != (user.id if user else None):
        raise HTTPException(403, "You can only split your own queue items")
    try:
        result = await plate_split.split_job(
            db,
            item_id,
            [(p.plate_id, p.printer_id) for p in data.plates],
            actor_id=actor.id if actor is not None else None,
        )
    except plate_move.MoveError as e:
        await db.rollback()
        raise HTTPException(e.status, e.detail or e.code) from e
    # A plan for Base orders makes jobs that wait for Start when the Base settings say so.
    open_orders = await svc.open_orders(db, result.product_id)
    manual_start = review_required or (
        any(o.external_source == base_sync.EXTERNAL_SOURCE for o in open_orders)
        and (await base_sync.read_config(db)).manual_start
    )
    plan = await _plan_response(db, result.product_id, actor, manual_start, printer_scope)
    # The split plates are new queue jobs: the queue's listeners (other screens, devices) hear of them.
    await svc.announce_planned(result.created)
    await svc.announce_replanned([result.product_id])
    return SplitResultOut(**plan.model_dump(), split=result.created, removed=result.removed)


# --- assigning a plate to an order (services/plate_order.py) ----------------------------


class PlateOrderChoiceOut(BaseModel):
    product_order_id: int
    label: str
    title: str
    product: str
    quantity: int
    due: UTCDatetime = None
    priority: bool = False


class PlateOrderTagOut(BaseModel):
    product_order_id: int
    label: str


class PlateOrderOptionsOut(BaseModel):
    queue_item_id: int
    job_id: int
    # A waiting or printing plate.
    assignable: bool
    # Why not: not_active (finished, failed, gone).
    reason: str | None = None
    # The open order it is assigned to by hand; None: its pieces are shared out as usual.
    for_order_id: int | None = None
    # Queued by hand, and whether its pieces count (they do once it is assigned).
    by_hand: bool = False
    counted: bool = True
    # The open orders of the products it prints for, in the order they share the stock.
    orders: list[PlateOrderChoiceOut] = Field(default_factory=list)
    # The orders it prints for now.
    serving: list[PlateOrderTagOut] = Field(default_factory=list)


class PlateOrderIn(BaseModel):
    # A product order id; null: back to sharing as usual.
    order_id: int | None = None


async def _plate_order_out(options) -> PlateOrderOptionsOut:
    return PlateOrderOptionsOut(
        queue_item_id=options.item.id,
        job_id=options.job.id,
        assignable=options.assignable,
        reason=options.reason,
        for_order_id=options.assigned,
        by_hand=bool(options.job.by_hand),
        counted=options.job.counted is not False,
        orders=[
            PlateOrderChoiceOut(
                product_order_id=order.id,
                label=options.tags[order.id].label,
                title=options.tags[order.id].title,
                product=options.product_names.get(order.product_id, f"#{order.product_id}"),
                quantity=order.quantity,
                due=_utc(order.due_date),
                priority=bool(order.priority),
            )
            for order in options.orders
            if order.id in options.tags
        ],
        serving=[PlateOrderTagOut(product_order_id=t.product_order_id, label=t.label) for t in options.serving],
    )


@router.get("/queue-items/{item_id}/order-options", response_model=PlateOrderOptionsOut)
async def queue_job_order_options(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """The open orders a product plate in the queue (the plan's, or its file queued by hand) may be
    assigned to, the one it is assigned to, and the orders it prints for now."""
    from backend.app.services import plate_move, plate_order

    try:
        options = await plate_order.order_options(db, item_id)
    except plate_move.MoveError as e:
        raise HTTPException(e.status, e.detail or e.code) from e
    if not printer_scope.allows(options.item.printer_id):
        raise HTTPException(404, "Queue item not found")
    return await _plate_order_out(options)


@router.put("/queue-items/{item_id}/order", response_model=PlanOut)
async def assign_queue_job_order(
    item_id: int,
    data: PlateOrderIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(Permission.QUEUE_UPDATE_ALL, Permission.QUEUE_UPDATE_OWN)
    ),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Assign a product plate in the queue to an open order of its product (``order_id`` null: back
    to sharing as usual), then plan the product again. Its pieces go to that order first, also once
    printed; a plate queued by hand counts while assigned. 400 for an order that is not one of its
    products' open orders, 409 for a plate that finished or left the queue.
    """
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services import base_sync, plate_move, plate_order

    user, can_modify_all = auth_result
    item = await db.get(PrintQueueItem, item_id)
    if item is None or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if not can_modify_all and item.created_by_id != (user.id if user else None):
        raise HTTPException(403, "You can only assign your own queue items")
    try:
        product_id = await plate_order.assign(db, item_id, data.order_id)
    except plate_move.MoveError as e:
        await db.rollback()
        raise HTTPException(e.status, e.detail or e.code) from e
    # A plan for Base orders makes jobs that wait for Start when the Base settings say so.
    open_orders = await svc.open_orders(db, product_id)
    manual_start = review_required or (
        any(o.external_source == base_sync.EXTERNAL_SOURCE for o in open_orders)
        and (await base_sync.read_config(db)).manual_start
    )
    plan = await _plan_response(db, product_id, actor, manual_start, printer_scope)
    await svc.announce_replanned([product_id])
    return plan


# --- checking finished pieces ------------------------------------------------------------


class QcPiece(BaseModel):
    part_id: int
    part_name: str
    pieces: int
    rejected: int = 0


class QcJobOut(BaseModel):
    id: int
    product_id: int
    product_name: str
    printer_id: int | None
    printer_name: str | None
    library_file_id: int | None = None
    filename: str | None = None
    archive_id: int | None = None
    finished_at: UTCDatetime = None
    checked_at: UTCDatetime = None
    pieces: list[QcPiece]
    # Queued by hand (no order brings its bad pieces back by itself).
    by_hand: bool = False
    # Its plate queued again from the check: how that print is doing.
    reprint: Literal["waiting", "printing", "done"] | None = None


class QcCheckIn(BaseModel):
    # Bad pieces per part; none (or an empty list) means all good.
    rejected: list[PartPieces] = Field(default_factory=list, max_length=20)
    # Where it was answered, kept with the verdict in the archive.
    source: Literal["dialog", "plate_clear"] = "dialog"
    # With bad pieces: print the plate again, first in the queue or last.
    # Ignored while a reprint from an earlier check still waits or prints.
    reprint: Literal["end", "asap"] | None = None


class QcCheckOut(AlsoReplanned):
    job: QcJobOut
    # Bad pieces or a reopened order: the product was planned again.
    replanned: bool
    reopened_orders: list[int] = Field(default_factory=list)
    # The queue job printing the plate again (``reprint`` asked for).
    reprint_item_id: int | None = None


async def _qc_out(db: AsyncSession, jobs: list[ProductJob]) -> list[QcJobOut]:
    # A job of a shared plate prints for several products: all their pieces are checked.
    printing_for = await svc.job_products(db, jobs)
    products: dict[int, Product] = {}
    for product_id in {pid for pids in printing_for.values() for pid in pids}:
        product = await svc.load_product(db, product_id)
        if product is not None:
            products[product_id] = product
    printer_names = dict((await db.execute(select(Printer.id, Printer.name))).all())
    reprints = await svc.reprints_of(db, [job.id for job in jobs])
    reprint_state: dict[str, Literal["waiting", "printing", "done"]] = {
        "planned": "waiting",
        "printing": "printing",
        "done": "done",
    }
    result = []
    for job in jobs:
        its = [products[pid] for pid in printing_for[job.id] if pid in products]
        if not its:
            continue
        product = its[0]
        reprint = reprints.get(job.id)
        names = svc.piece_names(its)
        plate = await svc.load_plate(db, job.product_plate_id)
        bad = svc.rejected_pieces(job)
        result.append(
            QcJobOut(
                id=job.id,
                product_id=product.id,
                product_name=" + ".join(p.name for p in its),
                printer_id=job.printer_id,
                printer_name=printer_names.get(job.printer_id or -1),
                library_file_id=plate.library_file_id if plate is not None else None,
                filename=plate.library_file.filename if plate is not None and plate.library_file else None,
                archive_id=job.archive_id,
                finished_at=job.finished_at,
                checked_at=job.checked_at,
                pieces=[
                    QcPiece(part_id=pid, part_name=names[pid], pieces=n, rejected=bad.get(pid, 0))
                    for pid, n in svc.job_pieces(job, set(names))
                ],
                by_hand=bool(job.by_hand),
                reprint=reprint_state.get(reprint.status) if reprint is not None else None,
            )
        )
    return result


@router.get("/qc", response_model=list[QcJobOut])
async def jobs_to_check(
    printer_id: int | None = None,
    checked: bool = False,
    on_plate: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
):
    """Finished product jobs nobody has checked yet (last 7 days), newest first; ``printer_id`` filters.

    Their pieces count as good until someone says otherwise. ``checked``: the
    ones checked in those 7 days instead (to correct an answer). ``on_plate``
    (with ``printer_id``): only the job on the printer's plate now, the one
    the question at plate clear is about.
    """
    return await _qc_out(db, await svc.jobs_to_check(db, printer_id, checked=checked, on_plate=on_plate))


@router.post("/jobs/{job_id}/check", response_model=QcCheckOut)
async def check_job(
    job_id: int,
    data: QcCheckIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Say a finished job's pieces were checked, and how many of each part were bad.

    Bad pieces leave stock and the product is planned again, so they are
    printed anew for the orders that need them; an order already closed with
    one of them opens again. Pieces no order needs (a plate printed by hand)
    come back only with ``reprint``: the plate is queued again, first or last.
    Checking again replaces the earlier answer; all good takes a reprint that
    has not started out of the queue.
    """
    job = await db.get(ProductJob, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    actor_id = actor.id if actor is not None else None
    try:
        reopened = await svc.check_job(db, job, {r.part_id: r.pieces for r in data.rejected}, source=data.source)
        bad = bool(svc.rejected_pieces(job))
        removed = 0
        reprint_item_id: int | None = None
        if not bad:
            removed = await svc.remove_waiting_reprints(db, job)
        elif data.reprint is not None and await svc.live_reprint(db, job) is None:
            reprint = await svc.reprint_job(
                db, job, asap=data.reprint == "asap", actor_id=actor_id, manual_start=review_required
            )
            printer_scope.ensure(reprint.printer_id)
            reprint_item_id = reprint.queue_item_id
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    replan = bool(reopened) or bad or bool(removed)
    item_ids: list[int] = [reprint_item_id] if reprint_item_id is not None else []
    done = None
    if replan:
        done = await svc.replan_pass(
            db,
            (await svc.job_products(db, [job]))[job.id],
            actor_id=actor_id,
            manual_start=review_required,
            printer_ids=printer_scope.printer_ids,
        )
        item_ids += done.item_ids
    await db.commit()
    if item_ids:
        await svc.announce_planned(item_ids)
    if done is not None:
        await svc.announce_replanned(done.changed_ids)
    # Read again after the commit; gone only if deleted meanwhile.
    fresh = await db.get(ProductJob, job_id)
    if fresh is None:
        raise HTTPException(404, "Job not found")
    [out] = await _qc_out(db, [fresh])
    return QcCheckOut(
        job=out,
        replanned=replan,
        reopened_orders=[o.id for o in reopened],
        reprint_item_id=reprint_item_id,
        **await also_replanned(db, done),
    )


@router.post("/jobs/{job_id}/uncheck", response_model=QcCheckOut)
async def uncheck_job(
    job_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Take a check back (undo): the job waits to be checked again; bad pieces it had count again.

    A reprint queued from the check that has not started leaves the queue.
    """
    job = await db.get(ProductJob, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    had_bad = await svc.uncheck_job(db, job)
    item_ids: list[int] = []
    done = None
    if had_bad:
        done = await svc.replan_pass(
            db,
            (await svc.job_products(db, [job]))[job.id],
            actor_id=actor.id if actor is not None else None,
            manual_start=review_required,
            printer_ids=printer_scope.printer_ids,
        )
        item_ids = done.item_ids
    await db.commit()
    if item_ids:
        await svc.announce_planned(item_ids)
    if done is not None:
        await svc.announce_replanned(done.changed_ids)
    # Read again after the commit; gone only if deleted meanwhile.
    fresh = await db.get(ProductJob, job_id)
    if fresh is None:
        raise HTTPException(404, "Job not found")
    [out] = await _qc_out(db, [fresh])
    return QcCheckOut(job=out, replanned=had_bad, **await also_replanned(db, done))


class PreferenceIn(BaseModel):
    # None leaves the choice to the plan ("Automatic").
    printer_id: int | None = None


@router.put("/jobs/{job_id}/preference", response_model=PlanOut)
async def set_job_preference(
    job_id: int,
    data: PreferenceIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Prefer a printer for a waiting plate of the plan's (or none: "Automatic"), then replan its product.

    A nudge, not a pin: the plan keeps the plate there unless another printer
    is done much sooner or needs no spool swapped for it where the preferred
    one does (services/product_planner.py). The plate printing it after the
    replan carries the preference, also through later replans.
    """
    from backend.app.services import base_sync

    job = await db.get(ProductJob, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if job.status != "planned" or job.by_hand or job.queue_item_id is None:
        raise HTTPException(409, "Only a waiting plate of the plan takes a preferred printer")
    if not await svc.waiting_jobs(db, [job]):
        raise HTTPException(409, "The plate is being sent to a printer already")
    moved = (await svc.placed_by_hand(db, [job]))[1]
    if job.id in moved:
        raise HTTPException(409, "The plate was moved by hand: it stays where it was put")
    if job.split_by_hand:
        raise HTTPException(409, "The plate was split by hand: it stays where it was put")
    if job.for_order_id is not None:
        raise HTTPException(409, "The plate is assigned to an order by hand: it stays where it was put")
    if job.stock_order_id is not None:
        raise HTTPException(409, "The plate prints for stock, not for an order: move it to another printer instead")
    if data.printer_id is not None:
        printer = await db.get(Printer, data.printer_id)
        if printer is None or not printer.is_active:
            raise HTTPException(400, "No such enabled printer")
        plate = await db.get(ProductPlate, job.product_plate_id) if job.product_plate_id is not None else None
        library_file = await db.get(LibraryFile, plate.library_file_id) if plate is not None else None
        model = svc.model_key(svc.plate_model(library_file)) if library_file is not None else ""
        if not model or svc.model_key(printer.model) != model:
            raise HTTPException(400, "The printer is not of the model the plate is sliced for")
    job.preferred_printer_id = data.printer_id
    await db.flush()
    # A plan for Base orders makes jobs that wait for Start when the Base settings say so.
    open_orders = await svc.open_orders(db, job.product_id)
    manual_start = review_required or (
        any(o.external_source == base_sync.EXTERNAL_SOURCE for o in open_orders)
        and (await base_sync.read_config(db)).manual_start
    )
    logger.info("[PRODUCTS] Job %s: preferred printer %s", job_id, data.printer_id)
    return await _plan_response(db, job.product_id, actor, manual_start, printer_scope)


@router.post("", response_model=ProductDetail)
@router.post("/", response_model=ProductDetail)
async def create_product(
    data: ProductIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    product = Product(name=data.name.strip(), created_by_id=actor.id if actor is not None else None)
    db.add(product)
    await db.flush()
    product = await svc.load_product(db, product.id)
    assert product is not None
    await _write_product(db, product, data, actor)
    done = await _follow_base_orders(db, data)
    await db.commit()
    if done is not None:
        await svc.announce_replanned(done.changed_ids)
    return await _detail(db, await _get_product(db, product.id), estimates=False)


@router.get("/{product_id}", response_model=ProductDetail)
async def get_product(product_id: int, db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    product = await _get_product(db, product_id)
    # Catch up with the queue first (a print ended while nobody looked).
    await svc.refresh_product(db, product)
    await db.commit()
    return await _detail(db, await _get_product(db, product_id))


@router.put("/{product_id}", response_model=ProductDetail)
async def update_product(
    product_id: int,
    data: ProductIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    product = await _get_product(db, product_id)
    was_unsliced = await svc.unsliced(db, product)
    await _write_product(db, product, data, actor)
    done = await _follow_base_orders(db, data, await _newly_sliced(db, product_id, was_unsliced))
    await db.commit()
    if done is not None:
        await svc.announce_replanned(done.changed_ids)
    return await _detail(db, await _get_product(db, product_id), estimates=False)


@router.delete("/{product_id}")
async def delete_product(
    product_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Delete a product with no open orders; its waiting jobs leave the queue.

    Plates it shares with other products stay theirs, and so do its finished
    jobs that printed for them (their stock); the products it shared plates
    with are planned again, their waiting jobs of those plates having left too.
    """
    product = await _get_product(db, product_id)
    if await svc.open_orders(db, product.id):
        raise HTTPException(409, "The product has open orders; cancel them first")
    from backend.app.services import stock_orders

    if await stock_orders.open_for_product(db, product.id):
        raise HTTPException(409, "An open stock order prints the product; take it off that order first")
    jobs = await svc.active_jobs(db, product.id, stock=None)
    await svc.sync_jobs(db, jobs)
    if any(j.status == "printing" for j in jobs):
        raise HTTPException(409, "A print of this product is running; delete it when it is done")
    family = [pid for pid in await svc.family_of(db, product.id) if pid != product.id]
    await svc._remove_waiting_jobs(db, jobs)
    await svc.hand_over(db, product)
    # Read again: the plates handed over are no longer its own, and go nowhere with it.
    product = await _get_product(db, product_id)
    svc.remove_thumbnail(product)
    await db.delete(product)
    await db.flush()
    done = None
    if family:
        done = await svc.replan_pass(
            db,
            family,
            actor_id=actor.id if actor is not None else None,
            manual_start=review_required,
            printer_ids=printer_scope.printer_ids,
        )
    await db.commit()
    if done is not None:
        await svc.announce_planned(done.item_ids)
        await svc.announce_replanned(done.changed_ids)
    return {"deleted": product_id}


@router.post("/{product_id}/orders", response_model=PlanOut)
async def create_order(
    product_id: int,
    data: OrderIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Add an order and plan the product's open orders again, this one with them.

    What no open order counts goes on the shelf first: the new order does not take it.
    """
    product = await _get_product(db, product_id)
    await svc.shelve_free(db, product, note="new order")
    db.add(
        ProductOrder(
            product_id=product_id,
            quantity=data.quantity,
            due_date=data.due_date,
            notes=data.notes,
            status="open",
            priority=data.priority,
            external_source=data.external_source,
            external_ref=data.external_ref,
            created_by_id=actor.id if actor is not None else None,
        )
    )
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "An order with this external reference already exists") from exc
    return await _plan_response(db, product_id, actor, review_required, printer_scope)


async def _get_order(db: AsyncSession, order_id: int) -> ProductOrder:
    order = await db.get(ProductOrder, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    return order


def _not_from_base(order: ProductOrder) -> None:
    """A Base order's product orders follow the Base order: the next sync would undo a change made here.

    Its quantity follows the order's lines and a cancelled one opens again
    (base_sync.reconcile); its due date and notes are left alone by the sync,
    so those may still be set here.
    """
    from backend.app.services.base_sync import EXTERNAL_SOURCE

    if order.external_source == EXTERNAL_SOURCE:
        raise HTTPException(409, "This order comes from Base: change it on the Orders page")


@router.patch("/orders/{order_id}", response_model=PlanOut)
async def update_order(
    order_id: int,
    data: OrderUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    order = await _get_order(db, order_id)
    if data.quantity is not None and data.quantity != order.quantity:
        _not_from_base(order)
    if order.status != "open":
        raise HTTPException(409, "Only an open order can be changed")
    fields = data.model_fields_set
    if data.quantity is not None:
        order.quantity = data.quantity
    if data.clear_due_date:
        order.due_date = None
    elif "due_date" in fields and data.due_date is not None:
        order.due_date = data.due_date
    if "notes" in fields:
        order.notes = data.notes
    await db.flush()
    return await _plan_response(db, order.product_id, actor, review_required, printer_scope)


class OrderPriorityIn(BaseModel):
    priority: bool


@router.put("/orders/{order_id}/priority", response_model=PlanOut)
async def set_order_priority(
    order_id: int,
    data: OrderPriorityIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Mark an open order priority ("this one first"), or not, and plan again: its plates go to the
    front of the print queue, ahead of every other order's whatever its due date (a print under
    way is never stopped; jobs queued or moved by hand keep their places); taken off, they go
    back where its due date puts them. A Base order's is set on the Orders page
    (``PUT /base-sync/orders/{id}/priority``).
    """
    order = await _get_order(db, order_id)
    _not_from_base(order)
    if order.status != "open":
        raise HTTPException(409, "Only an open order can be changed")
    # Taken off: its plates leave their places up front, back where a new plan puts them.
    unmarked = bool(order.priority) and not data.priority
    order.priority = data.priority
    await db.flush()
    return await _plan_response(db, order.product_id, actor, review_required, printer_scope, reposition=unmarked)


@router.post("/orders/{order_id}/cancel", response_model=PlanOut)
async def cancel_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Cancel an open order; the plan drops what only it needed (printed parts stay in stock)."""
    order = await _get_order(db, order_id)
    _not_from_base(order)
    if order.status != "open":
        raise HTTPException(409, "Only an open order can be cancelled")
    order.status = "cancelled"
    order.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.flush()
    return await _plan_response(db, order.product_id, actor, review_required, printer_scope)


class ReplanAllOut(BaseModel):
    # Products planned again (open orders, or waiting jobs to take out).
    products: int
    created: int = 0
    kept: int = 0
    replaced: int = 0
    held: int = 0
    # Products whose plan failed; the others are planned.
    failed: list[int] = Field(default_factory=list)


@router.post("/replan", response_model=ReplanAllOut)
async def replan_all(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Plan every product's open orders again, the soonest due first (the timeline's "replan the queue").

    One pass (see ``replan_pass``): each product is planned as ``POST
    /{id}/replan`` plans it, on lanes without the waiting jobs of the products
    after it, and committed on its own, so one that fails leaves the others
    planned.
    """
    out = ReplanAllOut(products=0)
    done = await svc.replan_pass(
        db,
        None,
        actor_id=actor.id if actor is not None else None,
        manual_start=review_required,
        printer_ids=printer_scope.printer_ids,
        commit_each=True,
    )
    out.failed = done.failed
    for outcome in done.outcomes.values():
        out.products += 1
        out.created += len(outcome.item_ids)
        out.kept += outcome.kept
        out.replaced += outcome.replaced
        out.held += outcome.held
    await svc.announce_planned(done.item_ids)
    await svc.announce_replanned(done.changed_ids)
    logger.info(
        "[PRODUCTS] Replanned the queue: %s products, %s new jobs, %s kept, %s replaced, failed %s",
        out.products,
        out.created,
        out.kept,
        out.replaced,
        out.failed,
    )
    return out


@router.post("/{product_id}/replan", response_model=PlanOut)
async def replan_product(
    product_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Plan the open orders again: the planner's waiting jobs are replaced."""
    await _get_product(db, product_id)
    return await _plan_response(db, product_id, actor, review_required, printer_scope)


@router.post("/{product_id}/stock", response_model=PlanOut)
async def adjust_stock(
    product_id: int,
    data: StockIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Correct the pieces of a part in stock (a bad piece thrown away, pieces found), then replan.

    The correction is the shelf's: pieces found go on it (an order takes them
    once someone marks them as had for it), pieces thrown away come off it
    first.
    """
    product = await _get_product(db, product_id)
    if data.part_id not in {p.id for p in product.parts}:
        raise HTTPException(400, "The part is not a part of this product")
    await svc.correct_stock(
        db,
        product,
        data.part_id,
        data.printer_id or None,
        data.delta,
        note=data.note,
        actor_id=actor.id if actor is not None else None,
    )
    return await _plan_response(db, product_id, actor, review_required, printer_scope)


# --- plates ---------------------------------------------------------------------------------


async def _resolve_pieces(
    db: AsyncSession, product: Product, refs: list[PlatePieceRef]
) -> tuple[dict[int, int], dict[int, int] | None]:
    """A plate's pieces: of this product's parts (by id or name), and of other products' parts (by id), or None."""
    by_id = {p.id: p for p in product.parts}
    by_name = {p.name.strip().casefold(): p for p in product.parts}
    owners = await svc.part_owners(db, [ref.part_id for ref in refs if ref.part_id is not None])
    pieces: dict[int, int] = {}
    others: dict[int, int] = {}
    for ref in refs:
        if ref.part_id is not None:
            part = by_id.get(ref.part_id)
            if part is None:
                if ref.part_id not in owners:
                    raise HTTPException(400, f"No part {ref.part_id}")
                if ref.part_id in others:
                    raise HTTPException(400, f"A plate names part {ref.part_id} twice")
                others[ref.part_id] = ref.pieces
                continue
        else:
            assert ref.part_name is not None
            part = by_name.get(ref.part_name.strip().casefold())
            if part is None:
                raise HTTPException(400, f"The product has no part named {ref.part_name!r}")
        if part.id in pieces:
            raise HTTPException(400, f"A plate names {part.name!r} twice")
        pieces[part.id] = ref.pieces
    if not pieces:
        raise HTTPException(400, "A plate of the product prints at least one of its parts")
    return pieces, others or None


@router.post("/{product_id}/plates", response_model=ProductDetail)
async def add_plates(
    product_id: int,
    data: PlatesAdd,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Add plates to a product (parts by id or name); a file it has gets the new pieces.

    A part of another product (by id) makes the plate shared with it: a mixed
    plate, joined to the plate of the file that product is on when there is
    one. The other products' pieces named are set, the rest stay (take them
    off with PUT /products/{id} and ``others``). Open orders are not
    replanned (POST /products/{id}/replan when they should use the new plates),
    except a product's that had a part on no plate before and now has every
    part on one: nothing could print them before (an order sent before the
    product was sliced).
    """
    product = await _get_product(db, product_id)
    await _check_plate_files(db, {plate.library_file_id for plate in data.plates}, actor)
    was_unsliced = await svc.unsliced(db, product)
    resolved = [(plate, await _resolve_pieces(db, product, plate.pieces)) for plate in data.plates]
    for plate, (pieces, others) in resolved:
        await _set_plate(db, product, plate.library_file_id, plate.plate_id, pieces, others)
    await _check_shared_plates(db, product)
    await db.flush()
    done = None
    sliced = await _newly_sliced(db, product_id, was_unsliced)
    if sliced:
        from backend.app.services import base_sync

        done = await base_sync.replan_products(db, sliced, await base_sync.read_config(db))
    await db.commit()
    if done is not None:
        await svc.announce_replanned(done.changed_ids)
    return await _detail(db, await _get_product(db, product_id), estimates=False)


@router.delete("/{product_id}/plates/{plate_id}", response_model=ProductDetail)
async def delete_plate(
    product_id: int,
    plate_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Take a plate off a product (by its id in the product's ``plates``).

    A plate shared with other products stays theirs: only this product's
    pieces come off it.
    """
    product = await _get_product(db, product_id)
    plate = next((p for p in await svc.all_plates(db, product) if p.id == plate_id), None)
    if plate is None:
        raise HTTPException(404, "The product has no such plate")
    await _let_go(db, product, plate)
    await db.commit()
    return await _detail(db, await _get_product(db, product_id), estimates=False)


@router.post("/{product_id}/plates/suggest")
async def suggest_plates(
    product_id: int,
    data: PlateSuggestIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
) -> dict:
    """Which sliced files in a folder (or by id) print which parts, from their names.

    Every sliced file that says which printer it is for is listed, with the
    pieces its name and objects suggest (see services/products.guess_plate),
    so this also lists a folder's plates for a script to assign itself. With
    ``apply`` the suggestions with pieces are added (files the product has
    are left alone).
    """
    from backend.app.core.permissions import Permission as P

    product = await _get_product(db, product_id)
    query = LibraryFile.active()
    if data.library_file_ids:
        query = query.where(LibraryFile.id.in_(data.library_file_ids))
    if data.folder_id is not None:
        folders = await svc.folder_and_below(db, data.folder_id) if data.recursive else {data.folder_id}
        query = query.where(LibraryFile.folder_id.in_(folders))
    files = list((await db.execute(query.order_by(LibraryFile.filename))).scalars())
    can_read_all = actor is None or actor.has_permission(P.LIBRARY_READ_ALL.value)
    files = [
        f
        for f in files
        if svc.is_sliced_file(f)
        and svc.plate_model(f)
        and (can_read_all or (actor is not None and f.created_by_id is not None and f.created_by_id == actor.id))
    ]
    have = {(p.library_file_id, p.plate_id) for p in await svc.all_plates(db, product)}
    suggestions = []
    applied = 0
    for library_file in files:
        guess = svc.guess_plate(list(product.parts), library_file, data.keywords)
        added = (library_file.id, None) in have
        if data.apply and guess.pieces and not added:
            await _set_plate(db, product, library_file.id, None, guess.pieces)
            applied += 1
            added = True
        suggestions.append(
            PlateSuggestion(
                file=_file_info(library_file),
                pieces=[PartPieces(part_id=k, pieces=v) for k, v in guess.pieces.items()],
                found_by=guess.found_by,
                added=added,
            )
        )
    if applied:
        await db.commit()
    return {"suggestions": [s.model_dump() for s in suggestions], "applied": applied}


# --- thumbnail ------------------------------------------------------------------------------


@router.get("/{product_id}/thumbnail")
async def get_thumbnail(
    product_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=Depends(require_media_token_ownership(Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN)),
):
    """The product's picture: the uploaded one, else its first plate's thumbnail.

    Accepts a media token in ``?token=`` because <img> cannot send headers.
    """
    path = svc.thumbnail_file(await _get_product(db, product_id))
    if path is None:
        raise HTTPException(404, "The product has no picture")
    media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    return FileResponse(path, media_type=media.get(path.suffix.lower(), "image/png"))


@router.post("/{product_id}/thumbnail", response_model=ProductDetail)
async def upload_thumbnail(
    product_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Upload the product's picture (PNG, JPEG, WebP…; stored as a PNG of at most 512 px)."""
    product = await _get_product(db, product_id)
    data = await file.read(svc.THUMBNAIL_MAX_BYTES + 1)
    try:
        svc.save_thumbnail(product, data)
    except svc.ThumbnailError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    return await _detail(db, await _get_product(db, product_id), estimates=False)


@router.post("/{product_id}/thumbnail/from-file/{library_file_id}", response_model=ProductDetail)
async def thumbnail_from_file(
    product_id: int,
    library_file_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Use a library file's thumbnail (any file, e.g. a photo uploaded to File Manager) as the picture."""
    from backend.app.api.routes.print_queue import _assert_can_queue_library_file

    product = await _get_product(db, product_id)
    library_file = (
        await db.execute(LibraryFile.active().where(LibraryFile.id == library_file_id))
    ).scalar_one_or_none()
    if library_file is None:
        raise HTTPException(404, "Library file not found")
    _assert_can_queue_library_file(library_file, actor)
    source = svc._absolute(library_file.thumbnail_path)
    if source is None or not source.is_file():
        raise HTTPException(404, "The file has no thumbnail")
    try:
        svc.save_thumbnail(product, source.read_bytes())
    except svc.ThumbnailError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    return await _detail(db, await _get_product(db, product_id), estimates=False)


@router.delete("/{product_id}/thumbnail", response_model=ProductDetail)
async def delete_thumbnail(
    product_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Drop the uploaded picture; the product shows its first plate's thumbnail again."""
    product = await _get_product(db, product_id)
    svc.remove_thumbnail(product)
    await db.commit()
    return await _detail(db, await _get_product(db, product_id), estimates=False)


# --- moving pieces between printers ------------------------------------------------------------


@router.post("/{product_id}/stock/move", response_model=PlanOut)
async def move_stock(
    product_id: int,
    data: StockMoveIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
    review_required: bool = QueueReviewRequired,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Count pieces of a part as made on another printer, then replan.

    For pairing on purpose what the planner keeps apart: a lid from one
    printer with a base from another makes a product once both count on
    one printer.
    """
    product = await _get_product(db, product_id)
    part = next((p for p in product.parts if p.id == data.part_id), None)
    if part is None:
        raise HTTPException(400, "The part is not a part of this product")
    source = data.from_printer_id or planner.UNKNOWN_PRINTER
    target = data.to_printer_id or planner.UNKNOWN_PRINTER
    if source == target:
        raise HTTPException(400, "The pieces are on that printer already")
    there = (await svc.stock_pool(db, product)).get(part.id, {}).get(source, 0)
    if there < data.pieces:
        raise HTTPException(400, f"Only {max(0, there)} pieces of {part.name} are counted on that printer")
    await svc.move_stock_pieces(
        db,
        product,
        part.id,
        source,
        target,
        data.pieces,
        note=data.note or "moved",
        actor_id=actor.id if actor is not None else None,
    )
    return await _plan_response(db, product_id, actor, review_required, printer_scope)
