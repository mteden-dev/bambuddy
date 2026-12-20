"""Orders from Base (base.com) for products: settings, the sync, orders, SKUs (fork).

How it works is in services/base_sync.py. Read-only towards Base.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.api.routes.products import (
    AlsoReplanned,
    OrderPlateOut,
    ProductProgress,
    TakenFromOut,
    also_replanned,
    order_plates_out,
    order_progress,
    taken_from_out,
)
from backend.app.core.auth import RequirePermissionIfAuthEnabled, require_ownership_permission
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.base_sync import BaseOrder, ProductSku
from backend.app.models.library import LibraryFile
from backend.app.models.printer import Printer
from backend.app.models.products import Product, ProductOrder, ProductPlate, ProductPlatePart
from backend.app.models.user import User
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.print_queue import NaiveUTCDatetime, UTCDatetime
from backend.app.services import base_sync as svc, products as product_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/base-sync", tags=["base-sync"])

ReadAccess = Depends(require_ownership_permission(Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN))


def _utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


# --- settings ------------------------------------------------------------------------------


class BaseSettingsIn(IgnoresNullForRequiredColumns):
    # One settings row; a null counts as not sent.
    __orm_table__ = "settings"

    enabled: bool | None = None
    # Statuses orders are taken from, e.g. "accepted" and the "ship today / tomorrow" ones.
    status_ids: list[int] | None = Field(None, max_length=50)
    cancel_status_id: int | None = None
    clear_cancel_status: bool = False
    sources: list[str] | None = Field(None, max_length=100)
    poll_minutes: int | None = Field(None, ge=svc.MIN_POLL_MINUTES, le=svc.MAX_POLL_MINUTES)
    auto_accept: bool | None = None
    manual_start: bool | None = None
    handling_days: int | None = Field(None, ge=0, le=60)
    # Only orders confirmed from then on; clear_since takes every order (3 months).
    since: NaiveUTCDatetime = None
    clear_since: bool = False
    # Write-only: omitted keeps it, "" clears it.
    api_token: str | None = Field(None, max_length=200)


class BaseSettingsOut(BaseModel):
    enabled: bool
    status_ids: list[int]
    cancel_status_id: int | None
    sources: list[str]
    poll_minutes: int
    auto_accept: bool
    manual_start: bool
    handling_days: int
    since: UTCDatetime = None
    token_set: bool
    last_run_at: UTCDatetime = None
    last_ok_at: UTCDatetime = None
    last_error: str | None = None


async def _settings_out(db: AsyncSession) -> BaseSettingsOut:
    config = await svc.read_config(db)
    return BaseSettingsOut(
        **{**config.to_json(), "since": config.since},
        token_set=bool(await svc.read_token(db)),
        last_run_at=_utc(svc.state.last_run_at),
        last_ok_at=_utc(svc.state.last_ok_at),
        last_error=svc.state.last_error,
    )


@router.get("/settings", response_model=BaseSettingsOut)
async def get_settings(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    return await _settings_out(db)


@router.put("/settings", response_model=BaseSettingsOut)
async def put_settings(
    data: BaseSettingsIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Change the sync's settings; the token is write-only (``token_set`` says if one is stored).

    Choosing statuses for the first time without a date sets ``since`` to now:
    orders already in them before are not taken. ``clear_since`` takes every
    order Base returns instead (its last 3 months). A change to
    ``handling_days`` sets the due dates of accepted orders without a ship-by
    deadline again.
    """
    config = await svc.read_config(db)
    first_setup = not config.status_ids
    handling_days = config.handling_days
    sent = data.model_fields_set
    for name in ("enabled", "poll_minutes", "auto_accept", "manual_start", "handling_days"):
        value = getattr(data, name)
        if name in sent and value is not None:
            setattr(config, name, value)
    if "status_ids" in sent and data.status_ids is not None:
        config.status_ids = list(dict.fromkeys(data.status_ids))
    if data.clear_cancel_status:
        config.cancel_status_id = None
    elif "cancel_status_id" in sent and data.cancel_status_id is not None:
        config.cancel_status_id = data.cancel_status_id
    if "sources" in sent and data.sources is not None:
        config.sources = [s.strip() for s in data.sources if s.strip()]
    if data.clear_since:
        config.since = None
    elif "since" in sent and data.since is not None:
        config.since = data.since
    elif first_setup and config.status_ids and config.since is None:
        config.since = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    await svc.write_config(db, config)
    if "api_token" in sent and data.api_token is not None:
        await svc.write_token(db, data.api_token)
    done = None
    if config.handling_days != handling_days:
        await db.flush()
        done = await _replan(db, await svc.refresh_accepted(db, refresh_due=True))
    await db.commit()
    await _announce(done)
    return await _settings_out(db)


class BaseTokenTest(BaseModel):
    # A token to try before saving it; without one, the stored token.
    api_token: str | None = Field(None, max_length=200)


@router.post("/test")
async def test_connection(
    data: BaseTokenTest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
) -> dict:
    """Read Base's order statuses and order sources with the token (for the settings' choices)."""
    token = (data.api_token or "").strip() or await svc.read_token(db)
    if not token:
        raise HTTPException(400, "Enter the Base API token")
    client = svc.BaseClient(token)
    try:
        statuses = await svc.fetch_statuses(client)
        sources = await svc.fetch_sources(client)
    except svc.BaseApiError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {
        "statuses": statuses,
        "sources": [{"key": key, "name": name} for key, name in sorted(sources.items(), key=lambda kv: kv[1].lower())],
    }


@router.post("/sync")
async def sync_now(_: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE)) -> dict:
    """Run the sync now (whether or not it is switched on)."""
    try:
        result = await svc.run_once()
    except svc.BaseApiError as exc:
        raise HTTPException(502, str(exc)) from exc
    assert result is not None
    return {
        "seen": result.seen,
        "new": result.new,
        "updated": result.updated,
        "cancelled": result.cancelled,
        "packed": result.packed,
        "replanned": result.replanned,
        "unmapped": result.unmapped,
    }


# --- orders --------------------------------------------------------------------------------


class OrderLineOut(BaseModel):
    sku: str
    name: str
    quantity: int
    attributes: str = ""
    # "product" (product_id, units), "not_printed", or "unmapped".
    mapping: str
    product_id: int | None = None
    product_name: str | None = None
    units: int = 1
    # The product's picture: GET /products/{id}/thumbnail?v=<version>.
    has_thumbnail: bool = False
    thumbnail_version: str | None = None
    # What tells it apart in ``accept``/``draft`` ``lines``: its SKU, its name without one.
    key: str = ""
    # Units of it someone has for the order in production (lines with the same key together):
    # nothing is printed for them; a waiting order's are in ``draft.lines``.
    have: int = 0
    # Sent to print: the order is in production with this line (all of it, or this line
    # among the ones sent with their own Print). False on a waiting order.
    started: bool = False
    # A line of a product: every part of it is on a plate of a file in the library, so the
    # planner can print it. False: not sliced yet (sent, it prints once it has plates).
    sliced: bool | None = None


class ProductOrderRef(BaseModel):
    id: int
    product_id: int
    quantity: int
    status: str


class DraftOut(BaseModel):
    # product id -> products held back; part id -> pieces on hand; line key -> units had
    # (saved, not applied yet).
    held: dict[int, int]
    on_hand: dict[int, int]
    lines: dict[str, int] = Field(default_factory=dict)
    # The choice leaves nothing to print: every product held back or all its parts on hand,
    # and every line that is no product had already.
    nothing_to_print: bool = False


class ProductStageOut(BaseModel):
    """Where one product of an order in production stands, as the plan has it."""

    product_id: int
    # "done" (printed, its order closed), "printing" (a plate of it prints now),
    # "planned" (plates wait in the queue), "unsliced" (sent, but a part of it is on no
    # plate yet) or "waiting" (nothing in the queue for it: progress says why).
    stage: str
    # The printer printing it now, else the one its next plate is planned on.
    printer_name: str | None = None
    # A printing plate's end; a planned one's start (from the queue forecast).
    until: UTCDatetime = None
    starts_at: UTCDatetime = None
    plates_printing: int = 0
    plates_planned: int = 0


class BaseOrderOut(AlsoReplanned):
    order_id: int
    number: str | None
    # What its prints are labelled with: an Allegro nick, else the shop's number.
    label: str
    buyer_login: str | None = None
    # The buyer's first and last name: the order's heading on the list.
    buyer_name: str | None = None
    source: str | None
    # "allegro" for every Allegro account, "shop" for the rest.
    source_kind: str
    source_name: str | None
    date_confirmed: UTCDatetime = None
    # The marketplace's ship-by deadline: the product orders' due date.
    ship_by: UTCDatetime = None
    state: str
    in_status: bool
    # Gone from the statuses, not cancelled: packed in Base (to send, or sent).
    packed: bool = False
    lines: list[OrderLineOut]
    product_orders: list[ProductOrderRef]
    # product id -> products held back from printing for this order.
    held: dict[int, int] = Field(default_factory=dict)
    # part id -> pieces marked as had for this order (off the shelf, or from elsewhere).
    on_hand: dict[int, int] = Field(default_factory=dict)
    # part id -> pieces of its products' parts on the shelf now: no order counts
    # them, this one only once they are marked as had for it.
    shelf: dict[int, int] = Field(default_factory=dict)
    # A waiting order's saved choice, applied when it is sent.
    draft: DraftOut | None = None
    # An order in production: its products' parts there of the ones needed, and when it is expected.
    progress: list[ProductProgress] = Field(default_factory=list)
    # An order in production: where each product sent to print stands (printing, planned, ...).
    stages: list[ProductStageOut] = Field(default_factory=list)
    # Accepted with only some lines sent to print (each with its own Print), others still
    # waiting for theirs: listed with the waiting orders (``state=new``), never ready.
    partial: bool = False
    # Every product order is done: the order can be packed.
    ready: bool = False
    # Marked priority: its plates go to the front of the print queue, ahead of every other
    # order's whatever its source or due date (kept on a waiting order, applied when sent).
    priority: bool = False
    # Its Print waits for confirmation (``POST .../confirm``; ``.../cancel-print`` takes it
    # back): nothing it added prints until then. Listed as it was before the Print (with
    # the waiting ones), and back to that by itself at ``confirm_by``.
    awaiting_confirm: bool = False
    confirm_by: UTCDatetime = None


async def _sliced_parts(db: AsyncSession) -> set[int]:
    """The parts on a plate of a file still in the library (their own product's plate or a shared one)."""
    rows = await db.execute(
        select(ProductPlatePart.part_id)
        .join(ProductPlate, ProductPlate.id == ProductPlatePart.plate_id)
        .join(LibraryFile, LibraryFile.id == ProductPlate.library_file_id)
        .where(LibraryFile.deleted_at.is_(None))
        .distinct()
    )
    return set(rows.scalars())


async def _stages(
    db: AsyncSession, product_orders: list[ProductOrder], sliced: dict[int, bool], forecast
) -> dict[int, ProductStageOut]:
    """Product order id -> where it stands: printed, printing (where, until when), planned (where, from
    when), not sliced yet or waiting with nothing in the queue."""
    live = [po for po in product_orders if po.status in ("open", "done")]
    open_ids = {po.id for po in live if po.status == "open"}
    plates = await product_service.order_plates(db, open_ids, forecast) if open_ids else []
    names = dict((await db.execute(select(Printer.id, Printer.name))).all()) if plates else {}
    serving: dict[int, list] = {}
    for plate in plates:  # the printing ones first, then by forecast start
        for tag in plate.orders:
            if tag.product_order_id in open_ids:
                serving.setdefault(tag.product_order_id, []).append(plate)
    result = {}
    for po in live:
        stage = ProductStageOut(product_id=po.product_id, stage="done")
        if po.status == "open":
            found = serving.get(po.id, [])
            printing = [p for p in found if p.status == "printing"]
            planned = [p for p in found if p.status != "printing"]
            stage.plates_printing, stage.plates_planned = len(printing), len(planned)
            first = printing[0] if printing else planned[0] if planned else None
            if first is not None:
                stage.stage = "printing" if printing else "planned"
                stage.printer_name = names.get(first.printer_id) if first.printer_id is not None else None
                if printing:
                    stage.until = _utc(first.end)
                else:
                    stage.starts_at = _utc(first.start)
            else:
                stage.stage = "waiting" if sliced.get(po.product_id, True) else "unsliced"
        result[po.id] = stage
    return result


async def _orders_out(db: AsyncSession, rows: list[BaseOrder]) -> list[BaseOrderOut]:
    from backend.app.services.queue_forecast import build_queue_forecast

    skus = await svc.sku_map(db)
    wanted_ids = {t.product_id for t in skus.values() if t.product_id is not None}
    products = {
        p.id: p
        for p in (
            await db.execute(
                select(Product)
                .where(Product.id.in_(wanted_ids))
                .options(
                    selectinload(Product.plates).selectinload(ProductPlate.library_file),
                    selectinload(Product.parts),
                )
            )
        ).scalars()
    }
    names = {pid: p.name for pid, p in products.items()}
    # An order whose Print waits for its confirmation shows as it was before it.
    rows = [svc.listed(row) for row in rows]
    listed_rows = {row.order_id: row for row in rows}
    product_orders = {
        order_id: svc.listed_product_orders(listed_rows[order_id], found)
        for order_id, found in (await _product_orders_by_order(db, set(listed_rows))).items()
    }
    refs = {
        order_id: [
            ProductOrderRef(id=po.id, product_id=po.product_id, quantity=po.quantity, status=po.status) for po in found
        ]
        for order_id, found in product_orders.items()
    }
    # Sliced: every part is on a plate, so the planner can print it.
    on_plates = await _sliced_parts(db)
    sliced = {pid: bool(p.parts) and all(part.id in on_plates for part in p.parts) for pid, p in products.items()}
    in_production = [po for row in rows if row.state == "accepted" for po in product_orders.get(row.order_id, [])]
    # One forecast for the estimates and the stages.
    forecast = await build_queue_forecast(db) if any(po.status == "open" for po in in_production) else None
    progress = await order_progress(db, in_production, forecast)
    stages = await _stages(db, in_production, sliced, forecast)
    # The shelf of the products the waiting and producing orders want: theirs to mark as had.
    shelves: dict[int, int] = {}
    for product_id in sorted(
        {
            target.product_id
            for row in rows
            if row.state in ("new", "accepted", "skipped") and not svc.is_packed(row)
            for line in row.items or []
            if (target := skus.get(str(line.get("sku") or "").casefold())) is not None and target.product_id in products
        }
    ):
        for part_id, by_printer in (await product_service.shelf_now(db, products[product_id])).items():
            total = sum(n for n in by_printer.values() if n > 0)
            if total > 0:
                shelves[part_id] = total
    result = []
    for row in rows:
        lines = []
        had = svc.had_lines(row)
        sent = svc.started_keys(row)
        for line in row.items or []:
            target = skus.get(str(line.get("sku") or "").casefold())
            if target is None:
                mapping, product_id, units = "unmapped", None, 1
            elif target.product_id is None:
                mapping, product_id, units = "not_printed", None, target.units
            else:
                mapping, product_id, units = "product", target.product_id, target.units
            lines.append(
                OrderLineOut(
                    sku=str(line.get("sku") or ""),
                    name=str(line.get("name") or ""),
                    quantity=int(line.get("quantity") or 0),
                    attributes=str(line.get("attributes") or ""),
                    mapping=mapping,
                    product_id=product_id,
                    product_name=names.get(product_id) if product_id else None,
                    units=units,
                    has_thumbnail=bool(product_id in products and product_service.has_thumbnail(products[product_id])),
                    thumbnail_version=(
                        product_service.thumbnail_version(products[product_id]) if product_id in products else None
                    ),
                    key=svc.line_key(line),
                    have=had.get(svc.line_key(line), 0),
                    started=row.state == "accepted" and (sent is None or svc.line_key(line) in sent),
                    sliced=sliced.get(product_id) if product_id in products else None,
                )
            )
        own = refs.get(row.order_id, [])
        live = [r for r in own if r.status != "cancelled"]
        on_hand = svc.on_hand_parts(row)
        draft_held, draft_on_hand = svc.draft_parts(row)
        wanted = {pid: n for pid, n in svc.wanted_products(svc.lines_to_make(row), skus).items() if pid in products}
        row_progress = []
        row_stages = []
        for po in product_orders.get(row.order_id, []):
            entry = progress.get(po.id)
            if entry is not None:
                for part in entry.parts:
                    part.on_hand = min(part.needed, on_hand.get(part.part_id, 0))
                row_progress.append(entry)
            if po.id in stages and row.state == "accepted":
                row_stages.append(stages[po.id])
        result.append(
            BaseOrderOut(
                order_id=row.order_id,
                number=row.number,
                label=svc.order_label(row),
                buyer_login=row.buyer_login,
                buyer_name=row.buyer_name,
                source_kind="allegro" if row.source == "allegro" else "shop",
                draft=(
                    DraftOut(
                        held=draft_held,
                        on_hand=draft_on_hand,
                        lines=svc.draft_lines(row),
                        nothing_to_print=_nothing_to_print(row, skus, wanted, draft_held, draft_on_hand, products),
                    )
                    if row.draft or (row.state != "accepted" and svc.draft_lines(row))
                    else None
                ),
                progress=row_progress,
                stages=row_stages,
                partial=svc.is_partial(row, skus),
                source=row.source,
                source_name=row.source_name,
                date_confirmed=row.date_confirmed,
                ship_by=row.ship_by,
                state=row.state,
                in_status=row.in_status,
                packed=svc.is_packed(row),
                lines=lines,
                product_orders=own,
                held=svc.held_products(row),
                on_hand=svc.on_hand_parts(row),
                shelf={
                    part.id: shelves[part.id]
                    for product_id in wanted
                    for part in products[product_id].parts
                    if part.id in shelves
                },
                ready=_ready(row, skus, wanted, live),
                priority=bool(row.priority),
                awaiting_confirm=row.confirm_by is not None,
                confirm_by=row.confirm_by,
            )
        )
    return result


def _nothing_to_print(
    row: BaseOrder,
    skus: dict[str, svc.SkuTarget],
    wanted: dict[int, int],
    held: dict[int, int],
    on_hand: dict[int, int],
    products: dict[int, Product],
) -> bool:
    """A waiting order's choice leaves nothing to do: each product is held back or has every part on
    hand, and all of every line that is no product is had."""
    if svc.open_lines(row, skus):
        return False
    if not wanted:
        return bool(svc.draft_lines(row))
    for product_id, units in wanted.items():
        units -= held.get(product_id, 0)
        if units <= 0:
            continue
        for spec in product_service.part_specs(products[product_id]):
            if on_hand.get(spec.id, 0) < units * spec.per_unit:
                return False
    return True


async def _product_orders_by_order(db: AsyncSession, order_ids: set[int]) -> dict[int, list[ProductOrder]]:
    """Base order id -> its product orders (every status)."""
    result: dict[int, list[ProductOrder]] = {}
    if not order_ids:
        return result
    found = (
        await db.execute(select(ProductOrder).where(ProductOrder.external_source == svc.EXTERNAL_SOURCE))
    ).scalars()
    for po in found:
        try:
            order_id = int((po.external_ref or "").split("/", 1)[0])
        except ValueError:
            continue
        if order_id in order_ids:
            result.setdefault(order_id, []).append(po)
    return result


async def _ready_orders(db: AsyncSession, rows: list[BaseOrder]) -> set[int]:
    """The ids of the accepted orders among ``rows`` that are ready (see ``_ready``)."""
    accepted = [row for row in rows if row.state == "accepted"]
    if not accepted:
        return set()
    skus = await svc.sku_map(db)
    wanted_ids = {t.product_id for t in skus.values() if t.product_id is not None}
    existing = set((await db.execute(select(Product.id).where(Product.id.in_(wanted_ids)))).scalars())
    product_orders = await _product_orders_by_order(db, {row.order_id for row in accepted})
    ready = set()
    for row in accepted:
        wanted = {pid: n for pid, n in svc.wanted_products(svc.lines_to_make(row), skus).items() if pid in existing}
        live = [po for po in product_orders.get(row.order_id, []) if po.status != "cancelled"]
        if _ready(row, skus, wanted, live):
            ready.add(row.order_id)
    return ready


def _ready(row: BaseOrder, skus: dict[str, svc.SkuTarget], wanted: dict[int, int], live: list) -> bool:
    """An accepted order is ready: every product printed for it is done, the rest held back, and
    all of every line that maps to no product is had.

    Holding back every product (or line) leaves it no product order, and it is ready all the
    same. A line no product is mapped to keeps it from ready until all of it is had, or its SKU
    is mapped (to a product, or as not printed); so does a line not sent to print yet on an
    order sent in part. Ready orders are listed apart from the ones in production
    (``state=ready``).
    """
    if row.state != "accepted" or svc.open_lines(row, skus) or svc.is_partial(row, skus):
        return False
    if not (live or wanted or svc.had_lines(row)):
        return False
    if any(r.status != "done" for r in live):
        return False
    held = svc.held_products(row)
    done = {r.product_id for r in live}
    return all(product_id in done for product_id, n in wanted.items() if n - held.get(product_id, 0) > 0)


@router.get("/orders/counts")
async def order_counts(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess) -> dict:
    """How many orders each state has, from Allegro and from the rest (for the filters).

    Accepted orders that are ready count under ``ready``, not ``accepted``; so
    do waiting and accepted ones packed in Base (gone from the statuses).
    Accepted ones sent to print only in part count under ``new``, where they
    are listed, and so do the ones whose Print waits for its confirmation.
    ``open`` is ``new`` and ``accepted`` together: the list of what is still to
    be made (``state=open``).
    """
    counts = {state: {"allegro": 0, "shop": 0} for state in ("new", "accepted", "ready", "skipped", "cancelled")}
    rows = await db.execute(
        select(BaseOrder.state, BaseOrder.source, BaseOrder.in_status, func.count())
        .where(BaseOrder.confirm_by.is_(None))
        .group_by(BaseOrder.state, BaseOrder.source, BaseOrder.in_status)
    )
    for state, source, in_status, n in rows.all():
        if state in ("new", "accepted") and not in_status:
            state = "ready"
        counts.setdefault(state, {"allegro": 0, "shop": 0})["allegro" if source == "allegro" else "shop"] += n
    held = await db.execute(
        select(BaseOrder.source, func.count()).where(BaseOrder.confirm_by.is_not(None)).group_by(BaseOrder.source)
    )
    for source, n in held.all():
        counts["new"]["allegro" if source == "allegro" else "shop"] += n
    accepted = list(
        (
            await db.execute(
                select(BaseOrder).where(
                    BaseOrder.state == "accepted", BaseOrder.in_status.is_(True), BaseOrder.confirm_by.is_(None)
                )
            )
        ).scalars()
    )
    ready = await _ready_orders(db, accepted)
    skus = await svc.sku_map(db)
    for row in accepted:
        kind = "allegro" if row.source == "allegro" else "shop"
        if row.order_id in ready:
            counts["accepted"][kind] -= 1
            counts["ready"][kind] += 1
        elif svc.is_partial(row, skus):
            counts["accepted"][kind] -= 1
            counts["new"][kind] += 1
    counts["open"] = {kind: counts["new"][kind] + counts["accepted"][kind] for kind in ("allegro", "shop")}
    return counts


# The states listed in the order of making (``open``: waiting and in production on one list).
_MAKING = ("new", "accepted", "open")


@router.get("/orders", response_model=list[BaseOrderOut])
async def list_orders(
    state: str | None = None,
    source: Literal["allegro", "shop"] | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=ReadAccess,
):
    """Orders the sync found; ``state`` filters (open, new, accepted, ready, skipped, cancelled),
    ``source`` too (``allegro``: every Allegro account; ``shop``: every other source).

    ``open`` is what is still to be made: the waiting orders and the ones in
    production on one list (the Orders page lists these; ``accepted`` ones say
    on their row where their prints stand), without the ready and packed ones.
    ``accepted`` is the orders in production; ``ready`` the accepted ones that
    are ready (printed, or held back in full), which ``open`` and ``accepted``
    leave out, and after them the waiting and accepted ones packed in Base
    (gone from the statuses; ``packed``), which ``open``, ``new`` and
    ``accepted`` leave out. ``new`` lists with the waiting ones the accepted
    ones sent to print only in part (``partial``), which ``accepted`` leaves
    out: some of their lines still wait for their Print. So are the ones whose
    Print waits for its confirmation (``awaiting_confirm``), as they were
    before it.

    Open, waiting and accepted ones come in the order they are to be made: the
    ones marked priority first, then by ship-by deadline (today and tomorrow
    first, then the day after, then later), then the ones without one (a
    shop's) oldest first (the priority ones among themselves the same way).
    Ready ones by ship-by deadline the same, then the packed ones, newest
    first. The rest newest first.
    """
    if state == "ready":
        return await _ready_list(db, source)
    if state in _MAKING:
        query = select(BaseOrder).order_by(
            BaseOrder.priority.desc(),
            BaseOrder.ship_by.asc().nulls_last(),
            BaseOrder.date_confirmed.asc().nulls_last(),
            BaseOrder.order_id.asc(),
        )
    else:
        query = select(BaseOrder).order_by(BaseOrder.date_confirmed.desc().nulls_last(), BaseOrder.order_id.desc())
    if state == "new":
        # With the ones sent in part (``started`` is NULL on every other accepted one, or JSON null),
        # and the ones whose Print waits for its confirmation.
        query = query.where(
            or_(
                BaseOrder.state == "new",
                and_(BaseOrder.state == "accepted", BaseOrder.started.is_not(None)),
                BaseOrder.confirm_by.is_not(None),
            )
        )
    elif state == "open":
        query = query.where(BaseOrder.state.in_(("new", "accepted")))
    elif state:
        query = query.where(BaseOrder.state == state)
    if state in _MAKING:
        query = query.where(BaseOrder.in_status.is_(True))
    query = _of_source(query, source)
    if state not in _MAKING:
        rows = list((await db.execute(query.limit(300))).scalars())
        return await _orders_out(db, rows)
    # Which accepted ones are ready, or sent only in part, is worked out here, so the limit comes after.
    rows = list((await db.execute(query)).scalars())
    skus = await svc.sku_map(db)
    if state == "new":
        rows = [row for row in rows if row.state == "new" or row.confirm_by is not None or svc.is_partial(row, skus)]
        return await _orders_out(db, rows[:300])
    # One whose Print waits for its confirmation lists as it was before it: never ready.
    ready = await _ready_orders(db, [row for row in rows if row.confirm_by is None])
    if state == "open":
        # One sent in part is never ready (``_ready``): it stays here with the rest, and so
        # does one whose Print waits for its confirmation.
        return await _orders_out(
            db, [row for row in rows if row.confirm_by is not None or row.order_id not in ready][:300]
        )
    rows = [row for row in rows if row.confirm_by is None]
    return await _orders_out(
        db, [row for row in rows if row.order_id not in ready and not svc.is_partial(row, skus)][:300]
    )


def _of_source(query, source: str | None):
    if source == "allegro":
        return query.where(BaseOrder.source == "allegro")
    if source == "shop":
        return query.where(or_(BaseOrder.source.is_(None), BaseOrder.source != "allegro"))
    return query


async def _ready_list(db: AsyncSession, source: str | None) -> list[BaseOrderOut]:
    """The ready orders in the statuses in the order of making, then the packed ones newest first."""
    in_status = _of_source(
        select(BaseOrder)
        .where(BaseOrder.state == "accepted", BaseOrder.in_status.is_(True), BaseOrder.confirm_by.is_(None))
        .order_by(
            BaseOrder.ship_by.asc().nulls_last(),
            BaseOrder.date_confirmed.asc().nulls_last(),
            BaseOrder.order_id.asc(),
        ),
        source,
    )
    rows = list((await db.execute(in_status)).scalars())
    ready = await _ready_orders(db, rows)
    rows = [row for row in rows if row.order_id in ready][:300]
    packed = _of_source(
        select(BaseOrder)
        .where(BaseOrder.state.in_(("new", "accepted")), BaseOrder.in_status.is_(False))
        .order_by(BaseOrder.date_confirmed.desc().nulls_last(), BaseOrder.order_id.desc()),
        source,
    )
    rows += list((await db.execute(packed.limit(300 - len(rows)))).scalars()) if len(rows) < 300 else []
    return await _orders_out(db, rows)


async def _get_order(db: AsyncSession, order_id: int) -> BaseOrder:
    row = await db.get(BaseOrder, order_id)
    if row is None:
        raise HTTPException(404, "Order not found")
    return row


async def _replan(
    db: AsyncSession, product_ids: set[int], *, reposition: bool = False
) -> product_service.PassOutcome | None:
    if not product_ids:
        return None
    return await svc.replan_products(db, product_ids, await svc.read_config(db), reposition=reposition)


async def _announce(done: product_service.PassOutcome | None) -> None:
    """After the commit: tell every client which products were planned again."""
    if done is not None:
        await product_service.announce_replanned(done.changed_ids)


async def _order_answer(db: AsyncSession, order_id: int, done: product_service.PassOutcome | None) -> BaseOrderOut:
    """The order as it is now, with what the plan did to products nobody asked about."""
    out = (await _orders_out(db, [await _get_order(db, order_id)]))[0]
    report = await also_replanned(db, done)
    out.also_replanned, out.plan_failed = report["also_replanned"], report["plan_failed"]
    return out


class AcceptPart(BaseModel):
    part_id: int
    pieces: int = Field(ge=0, le=10000)


class AcceptProduct(BaseModel):
    product_id: int
    # Products to print; the rest of what the order's lines want is held back.
    units: int = Field(ge=0, le=10000)
    # Pieces the order has: a waiting order's marks as had (off the shelf first, the rest
    # go into stock); an order in production's everything that counts for it.
    have: list[AcceptPart] = Field(default_factory=list, max_length=20)
    # An order in production: what ``have`` was on screen when it was changed. Only the
    # difference is applied then, so pieces printed meanwhile are not given up.
    had: list[AcceptPart] | None = Field(None, max_length=20)


class AcceptLine(BaseModel):
    # The line's ``key`` (lines[].key).
    key: str = Field(max_length=500)
    # Units of it someone has already (made by hand, a product not in Bambuddy yet).
    have: int = Field(ge=0, le=10000)


class AcceptIn(BaseModel):
    # Without products every mapped line is printed in full.
    products: list[AcceptProduct] | None = Field(None, max_length=100)
    # Lines no product is mapped to yet, held like products; without them the draft's (or what was set).
    lines: list[AcceptLine] | None = Field(None, max_length=100)
    # Send only these lines to print (lines[].key), sliced or not: the rest waits for its own
    # Print, and the order stays with the waiting ones (``partial``) until every line is sent.
    start: list[str] | None = Field(None, min_length=1, max_length=100)
    # Send every line (an order sent in part: the rest of it).
    start_rest: bool = False
    # Mark it priority (or not) as it is sent: its plates go to the front of the print queue.
    # Without it the mark stays as it is (``PUT /orders/{id}/priority``).
    priority: bool | None = None
    # Print waits for its confirmation (``POST .../confirm``): what it adds is planned but
    # prints nothing until then; ``POST .../cancel-print`` puts the order back as it was.
    hold: bool = False


def _choices(products: list[AcceptProduct] | None) -> list[svc.ProductChoice] | None:
    if products is None:
        return None
    return [
        svc.ProductChoice(
            p.product_id,
            p.units,
            {h.part_id: h.pieces for h in p.have if h.pieces > 0},
            None if p.had is None else {h.part_id: h.pieces for h in p.had if h.pieces > 0},
        )
        for p in products
    ]


def _line_choices(lines: list[AcceptLine] | None) -> list[svc.LineChoice] | None:
    return None if lines is None else [svc.LineChoice(line.key, line.have) for line in lines]


@router.post("/orders/{order_id}/accept", response_model=BaseOrderOut)
async def accept_order(
    order_id: int,
    data: AcceptIn | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Send an order to production, or change what an accepted one prints, then replan.

    Without a body (or without ``products``) every mapped line is printed in
    full. Per product, ``units`` says how many to print (the rest is held back
    and stays so when Base changes the line) and ``have`` the pieces of parts
    the order has. Marked as had, they come off the product's shelf first
    (nothing else of the shelf counts for an order), the rest go into stock as
    pieces of no known printer, which pair with any printer's, so only the
    rest is printed. On an order in production ``have`` is all that counts
    for it (printed for it too): less gives marks back, then pieces it counted
    to the shelf, and the plan prints them; with ``had`` (what was on screen)
    only the difference is applied. ``lines``
    hold lines no product is mapped to yet the same way (``have`` units of
    the line ``key``): nothing is printed for them, and the order is ready
    once all of each is had. Saves on one order run one after the other
    (``base_sync.order_lock``).

    ``start`` sends only the lines with these keys to print (a waiting order
    goes into production with them alone; an order sent in part adds them),
    whether their product is sliced yet or not: a product with no plates gets
    its order and prints once it has plates, a line no product is mapped to
    once its SKU is mapped. ``start_rest`` sends every line. Without either,
    what was sent stays as it was (all of a waiting order). ``priority`` marks
    it priority (or not) as it is sent, as ``PUT /orders/{id}/priority`` does.

    ``hold`` makes it a Print that waits for its confirmation: the order is
    accepted and planned the same way (``GET .../plates`` shows its plates and
    takes a preferred printer each), but the product orders it opens, reopens
    or enlarges print nothing until ``POST .../confirm``; ``POST
    .../cancel-print``, or nobody confirming within 15 minutes, puts the order
    back exactly as it was. The answer says ``awaiting_confirm`` (it lists as it
    was before); a Print that adds nothing to print (all of it on hand or held
    back) holds nothing and is accepted as it is. A held order is changed by
    confirming or cancelling first (409).
    """
    choices = _choices(data.products) if data is not None else None
    lines = _line_choices(data.lines) if data is not None else None
    start = data.start if data is not None else None
    start_rest = bool(data and data.start_rest)
    if start is not None and start_rest:
        raise HTTPException(400, "Send some lines or the rest, not both")
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        if row.state == "cancelled":
            raise HTTPException(409, "The order was cancelled in Base")
        if svc.is_packed(row):
            raise HTTPException(409, "The order is packed in Base: nothing to print for it")
        _not_held(row)
        # Taken off as it is sent again: its plates leave their places up front.
        unmarked = bool(data is not None and data.priority is False and row.priority and row.state == "accepted")
        if data is not None and data.priority is not None:
            # Before the product orders are made or matched: they follow it.
            row.priority = data.priority
        try:
            if data is not None and data.hold:
                changed = await svc.hold(db, row, choices, lines, start=start, start_rest=start_rest)
            else:
                changed = await svc.accept(db, row, choices, lines, start=start, start_rest=start_rest)
        except ValueError as exc:
            # Undone before the next save on the order goes ahead.
            await db.rollback()
            raise HTTPException(400, str(exc)) from exc
        done = await _replan(db, changed, reposition=unmarked)
        await svc.settle_hold(db, row)
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


def _not_held(row: BaseOrder) -> None:
    if row.confirm_by is not None:
        raise HTTPException(409, "The order's print waits for confirmation: confirm or cancel it first")


@router.post("/orders/{order_id}/confirm", response_model=BaseOrderOut)
async def confirm_print(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Confirm a Print that waits for it (``accept`` with ``hold``): what it added prints now, then replan.

    409 when nothing of the order waits (cancelled, or back by itself after 15 minutes).
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        if row.confirm_by is None:
            raise HTTPException(409, "Nothing of the order waits for confirmation")
        done = await _replan(db, await svc.confirm(db, row))
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


@router.post("/orders/{order_id}/cancel-print", response_model=BaseOrderOut)
async def cancel_print(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Cancel a Print that waits for its confirmation: the order is exactly as it was before it, then replan.

    Its draft, what was held back and on hand and the lines sent before are
    back; the product orders the Print opened are cancelled and its plates
    leave the queue. Nothing to do (the order as it is) when nothing waits.
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        done = await _replan(db, await svc.drop_hold(db, row))
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


class PriorityIn(BaseModel):
    priority: bool


@router.put("/orders/{order_id}/priority", response_model=BaseOrderOut)
async def set_order_priority(
    order_id: int,
    data: PriorityIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Mark an order priority ("this one first"), or not: its plates go to the front of the print
    queue, ahead of every other order's whatever its source (Allegro, the shop) or due date.

    A waiting (or skipped) order keeps the mark and is planned so once it is sent; an order in
    production is planned again at once, its plates moved up the queue (a print under way is
    never stopped), or, taken off, back where its due date puts them. Several priority orders
    are made in the usual order among themselves: the soonest ship-by first, then the oldest.
    Jobs queued or moved by hand keep their places.
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        if row.state == "cancelled":
            raise HTTPException(409, "The order was cancelled in Base")
        if svc.is_packed(row):
            raise HTTPException(409, "The order is packed in Base: nothing to print for it")
        done = None
        if bool(row.priority) != data.priority:
            changed = await svc.set_priority(db, row, data.priority)
            done = await _replan(db, changed, reposition=not data.priority)
            await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


class StopIn(BaseModel):
    # The lines (lines[].key) to take back from the ones sent to print.
    keys: list[str] = Field(min_length=1, max_length=100)


@router.post("/orders/{order_id}/stop", response_model=BaseOrderOut)
async def stop_lines(
    order_id: int,
    data: StopIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Take lines back from the ones an order in production prints (the undo of sending them alone),
    then replan: their open product orders are cancelled and they wait for their Print again.
    A print of them under way finishes, its pieces into stock.
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        if svc.is_packed(row):
            raise HTTPException(409, "The order is packed in Base: nothing to print for it")
        if row.state != "accepted":
            raise HTTPException(409, "Only an order in production prints lines")
        _not_held(row)
        try:
            changed = await svc.stop_lines(db, row, data.keys)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(400, str(exc)) from exc
        done = await _replan(db, changed)
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


@router.post("/orders/{order_id}/draft", response_model=BaseOrderOut)
async def save_draft(
    order_id: int,
    data: AcceptIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Save a choice on a waiting order without sending it ("I have the base already"): nothing goes
    into stock or the queue. Per product, ``units`` to print and ``have`` the parts on hand, and per
    line ``have`` units, as for ``accept``; they replace the saved ones for those products and
    lines. Sending the order applies them.
    """
    if data.products is None and data.lines is None:
        raise HTTPException(400, "Say what to keep: products")
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        _not_held(row)
        if row.state not in ("new", "skipped"):
            raise HTTPException(409, "Only a waiting order keeps a draft; change an accepted one with accept")
        try:
            await svc.save_draft(db, row, _choices(data.products) or [], _line_choices(data.lines))
        except ValueError as exc:
            # Undone before the next save on the order goes ahead.
            await db.rollback()
            raise HTTPException(400, str(exc)) from exc
        await db.commit()
    return (await _orders_out(db, [await _get_order(db, order_id)]))[0]


@router.post("/orders/{order_id}/reset", response_model=BaseOrderOut)
async def reset_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Take back sending (or skipping) an order: it waits again; its product orders are cancelled.

    What was held back is forgotten and the parts put into stock as on hand
    for it are taken out again (a Print waiting for its confirmation is
    cancelled first). Then replan.
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        if row.state == "cancelled":
            raise HTTPException(409, "The order was cancelled in Base")
        done = await _replan(db, await svc.reset(db, row))
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


@router.post("/orders/{order_id}/requeue", response_model=BaseOrderOut)
async def requeue_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Send an order in production to print again: plan its products' open orders again.

    For pieces it is missing (``progress[].parts[].missing``) because its print
    left the queue: deleted, cancelled, or a print the printer never started.
    Waiting jobs that still fit stay; the plan only adds what is missing.
    """
    row = await _get_order(db, order_id)
    _not_held(row)
    if row.state != "accepted":
        raise HTTPException(409, "Only an order in production can be sent again")
    products = {po.product_id for po in await svc.product_orders_of(db, order_id) if po.status == "open"}
    if not products:
        raise HTTPException(409, "Nothing of the order is left to print")
    done = await _replan(db, products)
    await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


@router.get("/orders/{order_id}/plates", response_model=list[OrderPlateOut])
async def order_plates(order_id: int, db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """The plates the plan prints for an order, the printing ones first, then by forecast start.

    Each says where and when it prints, the filament it takes and what is left
    after it, and the printers it may be preferred on
    (``PUT /products/jobs/{job_id}/preference``).
    """
    await _get_order(db, order_id)
    product_orders = {po.id for po in await svc.product_orders_of(db, order_id) if po.status == "open"}
    return await order_plates_out(db, product_orders)


@router.get("/orders/{order_id}/taken", response_model=list[TakenFromOut])
async def order_taken(order_id: int, db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """What an order took of what other open orders had, and what prints for them now instead.

    Normally an order never takes what another has already (pieces printed or
    printing for it, or marked as had): a later order gets new plates. One
    that would miss its ship-by date without them, and is ready sooner with
    them, takes them, and so does a priority order; the plan prints them again
    for the orders they came from. Each entry is such an order: what was taken
    from it, and the plates (``GET .../plates`` form) printing for it now.
    The Print's confirmation shows it beside the order's own plates.
    """
    await _get_order(db, order_id)
    product_orders = {po.id for po in await svc.product_orders_of(db, order_id) if po.status == "open"}
    return await taken_from_out(db, product_orders)


class SkipIn(BaseModel):
    # Its done product orders too: what was printed for it goes back to stock
    # (the boxes are on the shelf), for the next orders of the product.
    return_done: bool = False


@router.post("/orders/{order_id}/skip", response_model=BaseOrderOut)
async def skip_order(
    order_id: int,
    data: SkipIn | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Leave an order out, or withdraw one in production: its open product orders are cancelled.

    ``return_done`` cancels its done ones too, their pieces back in stock.
    Sending it again (``accept``) undoes it, with what was held back and on
    hand as before.
    """
    async with svc.order_lock(order_id):
        row = await _get_order(db, order_id)
        done = await _replan(db, await svc.skip(db, row, return_done=bool(data and data.return_done)))
        await db.commit()
    await _announce(done)
    return await _order_answer(db, order_id, done)


class PieceRef(BaseModel):
    part_id: int
    name: str
    pieces: int


class PrintRef(BaseModel):
    queue_item_id: int | None = None
    filename: str | None = None
    printer_name: str | None = None
    pieces: list[PieceRef] = Field(default_factory=list)


class DoneRef(BaseModel):
    product_id: int
    name: str
    units: int


class WithdrawPreviewOut(BaseModel):
    # Waiting prints that leave the queue.
    removed: list[PrintRef]
    # Plates the plan queues instead, for the orders that shared a plate with it.
    added: list[PrintRef]
    # Printing for it now: they finish, and their pieces go to stock.
    printing: list[PrintRef]
    # Pieces that end up in stock for no order because of it: printed for it,
    # printing for it, or made beyond the other orders by a plate they share.
    to_stock: list[PieceRef]
    # Products done for it (boxes on the shelf): back in stock with return_done.
    done: list[DoneRef]


@router.post("/orders/{order_id}/skip/preview", response_model=WithdrawPreviewOut)
async def preview_skip(
    order_id: int,
    data: SkipIn | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """What withdrawing an order would do to the queue and the stock; nothing is saved.

    The withdrawal and the plans it causes are worked out in this request's
    transaction and rolled back, so the answer is what ``skip`` with the same
    body would do now.
    """
    row = await _get_order(db, order_id)
    try:
        return await _withdraw_preview(db, row, bool(data and data.return_done))
    finally:
        await db.rollback()


async def _withdraw_preview(db: AsyncSession, row: BaseOrder, return_done: bool) -> WithdrawPreviewOut:
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.models.printer import Printer
    from backend.app.models.products import ProductJob
    from backend.app.services import product_planner as planner

    orders = await svc.product_orders_of(db, row.order_id)
    open_ids = {po.id for po in orders if po.status == "open"}
    products = {}
    for product_id in sorted({po.product_id for po in orders}):
        product = await product_service.load_product(db, product_id)
        if product is not None:
            products[product_id] = product
    part_names = {part.id: part.name for product in products.values() for part in product.parts}
    files = {
        plate.id: plate.library_file.filename if plate.library_file is not None else None
        for product in products.values()
        for plate in await product_service.all_plates(db, product)
    }
    printer_names = dict((await db.execute(select(Printer.id, Printer.name))).all())

    def pieces_of(counts: dict[int, int]) -> list[PieceRef]:
        return [
            PieceRef(part_id=part_id, name=part_names.get(part_id, f"#{part_id}"), pieces=n)
            for part_id, n in sorted(counts.items())
            if n > 0
        ]

    def print_ref(job) -> PrintRef:
        return PrintRef(
            queue_item_id=job.queue_item_id,
            filename=files.get(job.product_plate_id or -1),
            printer_name=printer_names.get(job.printer_id),
            pieces=pieces_of(dict(product_service.job_pieces(job, set(part_names)))),
        )

    async def surplus() -> dict[int, int]:
        """Pieces in stock or coming from the queue that no open order takes, per part: the shelf too."""
        result: dict[int, int] = {}
        for product in products.values():
            specs = product_service.part_specs(product)
            ids = {spec.id for spec in specs}
            split = await product_service.stock_split(db, product)
            coming = {part_id: dict(by_printer) for part_id, by_printer in split.orders.items()}
            queued = await product_service.queued_jobs(db, product.id)
            for job in queued:
                planner.pool_add(coming, product_service.piece_printer(job), product_service.counted_pieces(job, ids))
            open_rows = await product_service.open_orders(db, product.id)
            needs = product_service.needs_of(open_rows)
            reserved = product_service.merge_reservations(
                await product_service.stock_reservations(db, open_rows),
                product_service.job_reservations(queued, open_rows),
            )
            taken = planner.allocate(specs, coming, needs, reserved)
            for spec in specs:
                total = sum((coming.get(spec.id) or {}).values())
                used = sum(by_part.get(spec.id, 0) for by_part in taken.pieces.values())
                shelf = product_service.pool_total(split.shelf, spec.id)
                result[spec.id] = result.get(spec.id, 0) + max(0, total - used) + shelf
        return result

    # Before: what prints for it, and what no order takes yet.
    by_item, _ = await product_service.order_tags(db)
    # A job of a plate shared by two of its products is listed once.
    queued = list(
        {job.id: job for product_id in products for job in await product_service.queued_jobs(db, product_id)}.values()
    )
    # Started or being sent: the queue job says so before the planner's job follows it.
    started = set(
        (
            await db.execute(
                select(PrintQueueItem.id).where(
                    PrintQueueItem.id.in_([job.queue_item_id for job in queued if job.queue_item_id is not None]),
                    or_(PrintQueueItem.status == "printing", PrintQueueItem.dispatching_at.is_not(None)),
                )
            )
        ).scalars()
    )
    waiting = {}
    printing = []
    for job in queued:
        if job.status == "printing" or job.queue_item_id in started:
            served = by_item.get(job.queue_item_id) if job.queue_item_id is not None else None
            if served is not None and any(tag.product_order_id in open_ids for tag in served.orders):
                printing.append(print_ref(job))
        elif job.queue_item_id is not None:
            waiting[job.queue_item_id] = print_ref(job)
    before = await surplus()
    done = [
        DoneRef(product_id=po.product_id, name=products[po.product_id].name, units=po.quantity)
        for po in orders
        if po.status == "done" and po.product_id in products
    ]

    # Withdraw and plan, then compare.
    config = await svc.read_config(db)
    skipped = await svc.skip(db, row, return_done=return_done)
    added_ids: list[int] = []
    if skipped:
        planned = await product_service.replan_pass(
            db, skipped, actor_id=None, manual_start=config.manual_start, printer_ids=None
        )
        added_ids = planned.item_ids
    after_jobs = list(
        (
            await db.execute(
                select(ProductJob).where(
                    product_service.jobs_of(products), ProductJob.status.in_(product_service.JOB_ACTIVE)
                )
            )
        ).scalars()
    )
    still = {job.queue_item_id for job in after_jobs}
    after = await surplus()
    return WithdrawPreviewOut(
        removed=[ref for item_id, ref in waiting.items() if item_id not in still],
        added=[print_ref(job) for job in after_jobs if job.queue_item_id in set(added_ids)],
        printing=printing,
        to_stock=pieces_of({part_id: after.get(part_id, 0) - before.get(part_id, 0) for part_id in after}),
        done=done,
    )


# --- SKUs ------------------------------------------------------------------------------------


class SkuOut(BaseModel):
    sku: str
    # None: not printed.
    product_id: int | None
    product_name: str | None = None
    units: int


class UnmappedSku(BaseModel):
    sku: str
    name: str
    orders: int


class SkusOut(BaseModel):
    mapped: list[SkuOut]
    unmapped: list[UnmappedSku]


class SkuIn(IgnoresNullForRequiredColumns):
    # A null product_id is meaningful (not printed): that column may be null,
    # so the mixin keeps it; a null units counts as not sent.
    __orm_table__ = "custom_product_skus"

    product_id: int | None = None
    units: int = Field(1, ge=1, le=1000)


@router.get("/skus", response_model=SkusOut)
async def list_skus(db: AsyncSession = Depends(get_db, scope="function"), _=ReadAccess):
    """The SKU map, and the SKUs of waiting or accepted orders that map to nothing yet."""
    names = dict((await db.execute(select(Product.id, Product.name))).all())
    mapped = [
        SkuOut(sku=row.sku, product_id=row.product_id, product_name=names.get(row.product_id or -1), units=row.units)
        for row in (await db.execute(select(ProductSku).order_by(ProductSku.sku))).scalars()
    ]
    skus = await svc.sku_map(db)
    rows = list((await db.execute(select(BaseOrder))).scalars())
    unmapped = [
        UnmappedSku(sku=sku, name=entry["name"], orders=entry["orders"])
        for sku, entry in sorted(svc.unmapped_lines(rows, skus).items())
    ]
    return SkusOut(mapped=mapped, unmapped=unmapped)


@router.put("/skus/{sku:path}", response_model=SkuOut)
async def put_sku(
    sku: str,
    data: SkuIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Map a SKU to a product (``units`` of it), or mark it not printed; accepted orders follow, then replan."""
    sku = sku.strip()
    if not sku or len(sku) > 100:
        raise HTTPException(400, "A SKU is 1 to 100 characters")
    product_name = None
    if data.product_id is not None:
        product = await db.get(Product, data.product_id)
        if product is None:
            raise HTTPException(404, "Product not found")
        product_name = product.name
    row = (await db.execute(select(ProductSku).where(ProductSku.sku == sku))).scalar_one_or_none()
    if row is None:
        row = ProductSku(sku=sku)
        db.add(row)
    row.product_id = data.product_id
    row.units = data.units
    await db.flush()
    done = await _replan(db, await svc.refresh_accepted(db, sku))
    await db.commit()
    await _announce(done)
    return SkuOut(sku=row.sku, product_id=row.product_id, product_name=product_name, units=row.units)


@router.delete("/skus/{sku:path}")
async def delete_sku(
    sku: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Forget a SKU's mapping; accepted orders drop its lines, then replan."""
    row = (await db.execute(select(ProductSku).where(ProductSku.sku == sku.strip()))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "SKU not mapped")
    await db.delete(row)
    await db.flush()
    done = await _replan(db, await svc.refresh_accepted(db, sku))
    await db.commit()
    await _announce(done)
    return {"deleted": sku}
