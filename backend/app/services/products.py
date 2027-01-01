"""Products, their orders and the queue jobs that print them (fork).

A product is parts; its plates are sliced files that print pieces of them
(models/products.py). An order wants some products. The planner
(services/product_planner.py) turns the open orders into queue jobs:

- **Stock** is what finished jobs printed, per part and per printer, plus
  corrections, minus what done orders took. Open orders share it in order
  (priority orders first, then due date, then when they came in), less what
  is on the **shelf** (see "the shelf" below: what no order counted when a new
  one came in, corrected by hand, given back), which an order counts only once
  someone marks it as had for it; an order is done the moment its parts
  are all there, and takes them out of stock. What an order has already (its
  pieces in stock and its prints under way) stays its own: an order that comes
  in later does not take it, unless it would be late without it (see "what an
  order has" below). A plate printed by hand counts
  only when the settings say so (``ProductJob.counted``): otherwise it shows,
  but its pieces are neither stock nor coming, and the orders print in full.
- **Jobs** the planner made are ordinary queue jobs with a row here. A job
  still waiting belongs to the planner, which replaces it on the next plan; a
  job that started is left alone and its pieces count as coming. Parts marked
  matched (a lid and its base) are pinned to one printer; the others are
  "Any <model>" jobs reserved on the printer the plan put them on
  (services/queue_reservations.py), a hold that yields when that printer
  cannot take the job soon. A plate is planned with how long it really
  prints and how often it fails (services/plate_history.py).
- **Replanning** happens when an order is added, changed or cancelled, when
  stock is corrected, on request, when one of its prints fails or is stopped,
  and when one of its waiting jobs is cancelled in the queue through
  ``POST /products/queue-items/{id}/cancel`` (print again, the pieces are on
  hand, or withdraw its orders). Nothing else rewrites the planner's jobs.
  Each of these is one pass (``replan_pass``): the products asked for and
  every less urgent product behind them, the most urgent planned first, so
  each plan is made for the hours its place in the queue gives it.

**Priority orders** (``ProductOrder.priority``, "this one first", whatever
its source or due date) come first everywhere the orders have an order: they
take the stock and the first pieces printed, their products are the most
urgent of a pass (among them the soonest due, then the oldest), and their
plates go into the queue before the planner's waiting jobs of every other
order: a new plate before them, a kept one moved up before them (only up,
never down). A plate of another order never goes before one of a priority
order. The user's own jobs (queued by hand, or moved by hand to a printer)
keep their places and are planned around, as at any plan; a print that started
is never stopped. The decision trace says so (``priority_order``). An order
taken off priority has its kept jobs placed again as new ones would be
(``replan``'s ``reposition``), so they leave the front for their due date's place.

``after_queue_items_changed`` is called where print batches are refreshed
(services/print_batch.py), so a job's row follows its queue job there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.db_dialect import upsert_setting
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile, LibraryFileTag
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import (
    Product,
    ProductJob,
    ProductJobProduct,
    ProductOrder,
    ProductPart,
    ProductPlate,
    ProductPlatePart,
    ProductShelfMove,
    ProductStockAdjustment,
    StockOrder,
)
from backend.app.models.settings import Settings
from backend.app.services import (
    decision_trace,  # fork: why the planner chose what it did
    print_confirm,
    product_filament,
    product_planner as planner,
)
from backend.app.services.queue_reservations import YIELD_SETTING_KEY, model_key

if TYPE_CHECKING:
    from backend.app.services.print_defaults import DefaultPrintOptions

logger = logging.getLogger(__name__)

PLATE_COST_KEY = "product_plate_cost_minutes"
DEFAULT_PLATE_COST_MINUTES = 15
MAX_PLATE_COST_MINUTES = 24 * 60
DEFAULT_DURATION_S = 3600

JOB_TERMINAL = ("done", "failed", "cancelled")
REPLAN_DELAY_S = 2.0
# Plans of a product made again when a waiting job it was planned around
# started meanwhile (the planner runs off the event loop, the scheduler on it).
PLAN_TRIES = 3
JOB_ACTIVE = ("planned", "printing")


# --- settings ----------------------------------------------------------------


async def read_plate_cost_minutes(db: AsyncSession) -> int:
    raw = (await db.execute(select(Settings.value).where(Settings.key == PLATE_COST_KEY))).scalar()
    try:
        return max(0, min(MAX_PLATE_COST_MINUTES, int(raw))) if raw is not None else DEFAULT_PLATE_COST_MINUTES
    except (TypeError, ValueError):
        return DEFAULT_PLATE_COST_MINUTES


async def write_plate_cost_minutes(db: AsyncSession, minutes: int) -> None:
    """Store it. The caller commits."""
    await upsert_setting(db, Settings, PLATE_COST_KEY, str(max(0, min(MAX_PLATE_COST_MINUTES, minutes))))


# A preferred printer loses to another only when that one is done this much
# sooner: the larger of the minutes and the share of the plate's print time.
PREFER_MINUTES_KEY = "product_prefer_margin_minutes"
PREFER_PCT_KEY = "product_prefer_margin_pct"
DEFAULT_PREFER_MINUTES = 30
DEFAULT_PREFER_PCT = 25
MAX_PREFER_MINUTES = 24 * 60
# Loading a spool or changing one that runs out, once someone is there.
SWAP_MINUTES_KEY = "product_filament_swap_minutes"
DEFAULT_SWAP_MINUTES = 10
MAX_SWAP_MINUTES = 4 * 60
# The planner's jobs ask for their files' colours ("force colour match").
FORCE_COLOR_KEY = "product_force_color"
# Plates printed by hand (a plate's file queued outside the planner) count:
# their pieces are stock and serve the orders. Off unless set: prints made
# beside the plan usually went into boxes the plan knows nothing about.
HAND_PRINTS_KEY = "product_hand_prints_count"
# Plates are planned with how long they really print and how often they fail
# (services/plate_history.py). On unless set to "false": then the slicer's
# times, and no plate counts as risky.
LEARN_HISTORY_KEY = "product_learn_history"
# The planner's holds on printers yield when the printer cannot take the job
# soon (services/queue_reservations.py); "false" makes them firm.
RESERVATION_YIELD_KEY = YIELD_SETTING_KEY


@dataclass(frozen=True)
class PlanSettings:
    prefer_minutes: int = DEFAULT_PREFER_MINUTES
    prefer_pct: int = DEFAULT_PREFER_PCT
    swap_minutes: int = DEFAULT_SWAP_MINUTES
    force_color: bool = True
    hand_prints_count: bool = False
    learn_history: bool = True
    reservation_yield: bool = True


def _bounded(raw: str | None, default: int, top: int) -> int:
    try:
        return max(0, min(top, int(raw))) if raw is not None else default
    except (TypeError, ValueError):
        return default


async def read_plan_settings(db: AsyncSession) -> PlanSettings:
    rows = dict(
        (
            await db.execute(
                select(Settings.key, Settings.value).where(
                    Settings.key.in_(
                        (
                            PREFER_MINUTES_KEY,
                            PREFER_PCT_KEY,
                            SWAP_MINUTES_KEY,
                            FORCE_COLOR_KEY,
                            HAND_PRINTS_KEY,
                            LEARN_HISTORY_KEY,
                            RESERVATION_YIELD_KEY,
                        )
                    )
                )
            )
        ).all()
    )
    force = rows.get(FORCE_COLOR_KEY)
    hand = rows.get(HAND_PRINTS_KEY)
    learn = rows.get(LEARN_HISTORY_KEY)
    yields = rows.get(RESERVATION_YIELD_KEY)
    return PlanSettings(
        prefer_minutes=_bounded(rows.get(PREFER_MINUTES_KEY), DEFAULT_PREFER_MINUTES, MAX_PREFER_MINUTES),
        prefer_pct=_bounded(rows.get(PREFER_PCT_KEY), DEFAULT_PREFER_PCT, 100),
        swap_minutes=_bounded(rows.get(SWAP_MINUTES_KEY), DEFAULT_SWAP_MINUTES, MAX_SWAP_MINUTES),
        force_color=True if force is None else force.strip().lower() == "true",
        hand_prints_count=hand is not None and hand.strip().lower() == "true",
        learn_history=learn is None or learn.strip().lower() != "false",
        reservation_yield=yields is None or yields.strip().lower() != "false",
    )


async def write_plan_settings(
    db: AsyncSession,
    *,
    prefer_minutes: int | None = None,
    prefer_pct: int | None = None,
    swap_minutes: int | None = None,
    force_color: bool | None = None,
    hand_prints_count: bool | None = None,
    learn_history: bool | None = None,
    reservation_yield: bool | None = None,
) -> None:
    """Store the ones given. The caller commits."""
    if prefer_minutes is not None:
        await upsert_setting(db, Settings, PREFER_MINUTES_KEY, str(max(0, min(MAX_PREFER_MINUTES, prefer_minutes))))
    if prefer_pct is not None:
        await upsert_setting(db, Settings, PREFER_PCT_KEY, str(max(0, min(100, prefer_pct))))
    if swap_minutes is not None:
        await upsert_setting(db, Settings, SWAP_MINUTES_KEY, str(max(0, min(MAX_SWAP_MINUTES, swap_minutes))))
    if force_color is not None:
        await upsert_setting(db, Settings, FORCE_COLOR_KEY, "true" if force_color else "false")
    if hand_prints_count is not None:
        await upsert_setting(db, Settings, HAND_PRINTS_KEY, "true" if hand_prints_count else "false")
    if learn_history is not None:
        await upsert_setting(db, Settings, LEARN_HISTORY_KEY, "true" if learn_history else "false")
    if reservation_yield is not None:
        await upsert_setting(db, Settings, RESERVATION_YIELD_KEY, "true" if reservation_yield else "false")


# --- reading -----------------------------------------------------------------


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


async def load_product(db: AsyncSession, product_id: int) -> Product | None:
    return (
        await db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(
                selectinload(Product.parts),
                selectinload(Product.skus),
                selectinload(Product.plates).selectinload(ProductPlate.pieces),
                selectinload(Product.plates).selectinload(ProductPlate.library_file),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# --- shared plates and families ----------------------------------------------------
#
# A plate may print parts of several products (a mixed plate: single and double
# magazine holders together). It is held by one of them (``ProductPlate.product_id``)
# and shows on each. A job printing it is the holder's, with a ProductJobProduct
# row per other product, so it counts for each. Products joined by shared plates
# (directly or through others) form a *family* and are planned together; a
# product sharing no plate is a family of one, planned as before.


def _plate_query():
    return (
        select(ProductPlate)
        .options(selectinload(ProductPlate.pieces), selectinload(ProductPlate.library_file))
        .execution_options(populate_existing=True)
    )


async def load_plate(db: AsyncSession, plate_id: int | None) -> ProductPlate | None:
    """A plate with its pieces and file, whichever product holds it."""
    if plate_id is None:
        return None
    return (await db.execute(_plate_query().where(ProductPlate.id == plate_id))).scalar_one_or_none()


async def shared_plates(db: AsyncSession, product: Product) -> list[ProductPlate]:
    """Plates held by other products that print some of this product's parts too."""
    part_ids = [p.id for p in product.parts]
    if not part_ids:
        return []
    ids = select(ProductPlatePart.plate_id).where(ProductPlatePart.part_id.in_(part_ids))
    rows = await db.execute(
        _plate_query()
        .where(ProductPlate.id.in_(ids), ProductPlate.product_id != product.id)
        .order_by(ProductPlate.product_id, ProductPlate.sort_order, ProductPlate.id)
    )
    return list(rows.scalars())


async def all_plates(db: AsyncSession, product: Product) -> list[ProductPlate]:
    """The product's plates, then the ones it shares with other products."""
    return [*product.plates, *await shared_plates(db, product)]


async def unsliced(db: AsyncSession, product: Product) -> bool:
    """Not sliced yet: a part of it is on no plate of a file still in the library (or it has no parts),
    so the planner cannot print it whole."""
    if not product.parts:
        return True
    on_plates = {
        piece.part_id for plate in await all_plates(db, product) if plate_usable(plate) for piece in plate.pieces
    }
    return any(part.id not in on_plates for part in product.parts)


async def families(db: AsyncSession) -> dict[int, tuple[int, ...]]:
    """Product id -> its family (itself included, sorted), for every product that shares a plate.

    A product missing from it shares none: its family is itself.
    """
    rows = await db.execute(
        select(ProductPlate.product_id, ProductPart.product_id)
        .join(ProductPlatePart, ProductPlatePart.plate_id == ProductPlate.id)
        .join(ProductPart, ProductPart.id == ProductPlatePart.part_id)
        .where(ProductPart.product_id != ProductPlate.product_id)
        .distinct()
    )
    parent: dict[int, int] = {}

    def root(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for holder, other in rows.all():
        a, b = root(holder), root(other)
        if a != b:
            parent[max(a, b)] = min(a, b)
    members: dict[int, list[int]] = {}
    for product_id in list(parent):
        members.setdefault(root(product_id), []).append(product_id)
    return {pid: tuple(sorted(group)) for group in members.values() for pid in group}


async def family_of(db: AsyncSession, product_id: int) -> tuple[int, ...]:
    return (await families(db)).get(product_id, (product_id,))


def jobs_of(product_ids: Iterable[int]) -> ColumnElement[bool]:
    """Jobs that print for any of these products: their own, and other products' jobs of plates they share."""
    ids = list(product_ids)
    linked = select(ProductJobProduct.job_id).where(ProductJobProduct.product_id.in_(ids))
    return or_(ProductJob.product_id.in_(ids), ProductJob.id.in_(linked))


async def job_products(db: AsyncSession, jobs: Iterable[ProductJob]) -> dict[int, list[int]]:
    """Job id -> the products it prints for: its own first, then the others of a shared plate."""
    jobs = list(jobs)
    result = {job.id: [job.product_id] for job in jobs}
    if jobs:
        rows = await db.execute(
            select(ProductJobProduct.job_id, ProductJobProduct.product_id)
            .where(ProductJobProduct.job_id.in_(list(result)))
            .order_by(ProductJobProduct.product_id)
        )
        for job_id, product_id in rows.all():
            if product_id not in result[job_id]:
                result[job_id].append(product_id)
    return result


async def part_owners(db: AsyncSession, part_ids: Iterable[int]) -> dict[int, int]:
    """Part id -> its product, for the parts that still exist."""
    ids = list(set(part_ids))
    if not ids:
        return {}
    return dict((await db.execute(select(ProductPart.id, ProductPart.product_id).where(ProductPart.id.in_(ids)))).all())


def _piece_ids(job: ProductJob) -> set[int]:
    ids = set()
    for key in job.pieces or {}:
        try:
            ids.add(int(key))
        except (TypeError, ValueError):
            continue
    return ids


async def link_job_products(db: AsyncSession, jobs: Iterable[ProductJob]) -> None:
    """Record the other products whose parts each job prints (a shared plate). The jobs have ids."""
    jobs = [job for job in jobs if job.id is not None]
    owners = await part_owners(db, {pid for job in jobs for pid in _piece_ids(job)})
    known = await job_products(db, jobs)
    for job in jobs:
        for product_id in sorted({owners[pid] for pid in _piece_ids(job) if pid in owners}):
            if product_id not in known[job.id]:
                db.add(ProductJobProduct(job_id=job.id, product_id=product_id))
                known[job.id].append(product_id)


async def job_part_ids(db: AsyncSession, job: ProductJob) -> set[int]:
    """The parts a job's pieces are of that still exist, whichever products they belong to."""
    return set(await part_owners(db, _piece_ids(job)))


def piece_names(products: Iterable[Product]) -> dict[int, str]:
    """Part id -> how to name its pieces: the part's name, or with several products the product's
    (its part's too when it has more than one), so two holders' "Holder" parts are told apart."""
    products = list(products)
    if len(products) <= 1:
        return {part.id: part.name for product in products for part in product.parts}
    return {
        part.id: product.name if len(product.parts) == 1 else f"{product.name} · {part.name}"
        for product in products
        for part in product.parts
    }


async def hand_over(db: AsyncSession, product: Product) -> None:
    """Before a product is deleted: what it shares goes to another product, so their plates and stock stay.

    A plate it holds that prints other products' parts passes to the lowest of
    them; so does each of its jobs that printed for others (that product's row
    becomes the job's own). The caller reads the product again before deleting
    it: its loaded plates still list the ones handed over.
    """
    own = {p.id for p in product.parts}
    for plate in product.plates:
        owners = set((await part_owners(db, [p.part_id for p in plate.pieces if p.part_id not in own])).values())
        owners.discard(product.id)
        if owners:
            heir = min(owners)
            last = await db.scalar(select(func.max(ProductPlate.sort_order)).where(ProductPlate.product_id == heir))
            plate.product_id = heir
            plate.sort_order = (last if last is not None else -1) + 1
    shared = list(
        (
            await db.execute(
                select(ProductJob).where(
                    ProductJob.product_id == product.id,
                    ProductJob.id.in_(select(ProductJobProduct.job_id)),
                )
            )
        ).scalars()
    )
    printing_for = await job_products(db, shared)
    for job in shared:
        others = [pid for pid in printing_for[job.id] if pid != product.id]
        if not others:
            continue
        heir = min(others)
        job.product_id = heir
        await db.execute(
            delete(ProductJobProduct).where(ProductJobProduct.job_id == job.id, ProductJobProduct.product_id == heir)
        )
    await db.flush()


def part_specs(product: Product) -> list[planner.PartSpec]:
    return [
        planner.PartSpec(
            p.id, max(1, p.quantity or 1), bool(p.matched), max(0, p.finish_minutes or 0) * 60, product_id=product.id
        )
        for p in product.parts
    ]


def job_pieces(job: ProductJob, part_ids: set[int]) -> planner.Pieces:
    """A job's pieces as (part id, pieces), for the parts the product still has."""
    result = []
    for key, n in (job.pieces or {}).items():
        try:
            part_id, count = int(key), int(n)
        except (TypeError, ValueError):
            continue
        if part_id in part_ids and count > 0:
            result.append((part_id, count))
    return tuple(sorted(result))


def counted_pieces(job: ProductJob, part_ids: set[int]) -> planner.Pieces:
    """A job's pieces as they count for stock and orders: none for a job that does not count."""
    return job_pieces(job, part_ids) if job.counted is not False else ()


def rejected_pieces(job: ProductJob) -> dict[int, int]:
    """part id -> pieces of a finished job found bad when someone checked them."""
    result = {}
    for key, n in (job.rejected or {}).items():
        try:
            part_id, count = int(key), int(n)
        except (TypeError, ValueError):
            continue
        if count > 0:
            result[part_id] = count
    return result


def good_pieces(job: ProductJob, part_ids: set[int]) -> planner.Pieces:
    """A finished job's pieces less the bad ones (unchecked pieces count as good)."""
    bad = rejected_pieces(job)
    return tuple((part_id, n - min(n, bad.get(part_id, 0))) for part_id, n in job_pieces(job, part_ids))


def plate_pieces(plate: ProductPlate, part_ids: set[int]) -> planner.Pieces:
    return tuple(sorted((p.part_id, p.pieces) for p in plate.pieces if p.part_id in part_ids and p.pieces > 0))


def plate_model(library_file: LibraryFile | None) -> str | None:
    """The model the plate's file was sliced for, in display form ("P1S")."""
    if library_file is None:
        return None
    from backend.app.utils.printer_models import normalize_printer_model

    raw = (library_file.file_metadata or {}).get("sliced_for_model") or library_file.variant_target_model
    return normalize_printer_model(raw) or raw


def plate_duration(plate: ProductPlate) -> int | None:
    """The slicer's print time for the plate: its own in a multi-plate file, else the file's."""
    library_file = plate.library_file
    if library_file is None:
        return None
    duration = (library_file.file_metadata or {}).get("print_time_seconds")
    if plate.plate_id:
        from backend.app.api.routes.print_queue import library_file_disk_path
        from backend.app.utils.threemf_tools import extract_print_time_from_3mf

        path = library_file_disk_path(library_file)
        if path.exists():
            plate_time = extract_print_time_from_3mf(path, plate.plate_id)
            if plate_time is not None:
                duration = plate_time
    return int(duration) if isinstance(duration, (int, float)) and duration > 0 else None


def plate_usable(plate: ProductPlate) -> bool:
    return plate.library_file is not None and plate.library_file.deleted_at is None


def order_sort_key(order: ProductOrder):
    """The order open orders share the stock in: priority orders first, then due date, then arrival."""
    due = _aware(order.due_date)
    return (
        not order.priority,
        due is None,
        due or datetime.min.replace(tzinfo=timezone.utc),
        order.created_at or datetime.min,
        order.id,
    )


async def open_orders(db: AsyncSession, product_id: int) -> list[ProductOrder]:
    rows = (
        await db.execute(
            select(ProductOrder).where(ProductOrder.product_id == product_id, ProductOrder.status == "open")
        )
    ).scalars()
    return sorted(rows, key=order_sort_key)


async def products_to_replan(db: AsyncSession) -> list[int]:
    """Products the planner has work for: open orders, or waiting jobs to take out again.

    The soonest due open order first (undated after dated), so the most urgent
    product takes its places in the queue first; then by id. A product with a
    priority order goes before every other: among them the soonest due
    priority order first, then the oldest.
    """
    due: dict[int, datetime | None] = {}
    # Product id -> (due, came in) of its most urgent priority order.
    first: dict[int, tuple[datetime, datetime]] = {}
    never = datetime.max.replace(tzinfo=timezone.utc)
    rows = (
        await db.execute(
            select(
                ProductOrder.product_id, ProductOrder.due_date, ProductOrder.priority, ProductOrder.created_at
            ).where(ProductOrder.status == "open")
        )
    ).all()
    for product_id, due_date, priority, created_at in rows:
        when = _aware(due_date)
        current = due.get(product_id)
        if product_id not in due or (when is not None and (current is None or when < current)):
            due[product_id] = when
        if priority:
            key = (when or never, created_at or datetime.min)
            first[product_id] = min(first.get(product_id, key), key)
    waiting = await db.execute(
        select(ProductJob.product_id).where(ProductJob.status == "planned", *ledger(False)).distinct()
    )
    linked = await db.execute(
        select(ProductJobProduct.product_id)
        .join(ProductJob, ProductJob.id == ProductJobProduct.job_id)
        .where(ProductJob.status == "planned", *ledger(False))
        .distinct()
    )
    for product_id in [*waiting.scalars(), *linked.scalars()]:
        due.setdefault(product_id, None)
    return sorted(
        due, key=lambda pid: (pid not in first, *first.get(pid, (never, datetime.min)), due[pid] or never, pid)
    )


def ledger(stock: bool | None) -> tuple[ColumnElement[bool], ...]:
    """Which jobs, as conditions: the customers' orders' (False), the ones printing for stock (True), all (None).

    A plate printed for stock (services/stock_orders.py) is none of the orders'
    business: no plan, share or estimate of theirs counts it.
    """
    if stock is None:
        return ()
    return (ProductJob.stock_order_id.is_not(None) if stock else ProductJob.stock_order_id.is_(None),)


async def active_jobs(db: AsyncSession, product_id: int, *, stock: bool | None = False) -> list[ProductJob]:
    """The product's waiting and printing jobs, those of plates it shares with other products too.

    Without the plates printing for stock, unless ``stock`` asks for them (``ledger``).
    """
    return await active_jobs_of(db, [product_id], stock=stock)


async def active_jobs_of(
    db: AsyncSession, product_ids: Iterable[int], *, stock: bool | None = False
) -> list[ProductJob]:
    return list(
        (
            await db.execute(
                select(ProductJob)
                .where(jobs_of(product_ids), ProductJob.status.in_(JOB_ACTIVE), *ledger(stock))
                .order_by(ProductJob.id)
            )
        ).scalars()
    )


# --- following the queue -------------------------------------------------------


def _same_item(job: ProductJob, item: PrintQueueItem) -> bool:
    if job.item_created_at is None or item.created_at is None:
        return True
    return abs((_naive(item.created_at) - _naive(job.item_created_at)).total_seconds()) < 2


async def sync_jobs(db: AsyncSession, jobs: list[ProductJob]) -> list[ProductJob]:
    """Bring each job's status up to its queue job's; returns the jobs that just failed.

    A job whose queue job is gone was cancelled if it never started; one that
    had started takes its print's outcome from the archive.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    active = [j for j in jobs if j.status in JOB_ACTIVE]
    item_ids = [j.queue_item_id for j in active if j.queue_item_id is not None]
    items: dict[int, PrintQueueItem] = {}
    if item_ids:
        rows = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_(item_ids)))).scalars()
        items = {i.id: i for i in rows}
    archive_ids = [j.archive_id for j in active if j.archive_id is not None]
    archive_status: dict[int, str] = {}
    if archive_ids:
        rows = await db.execute(select(PrintArchive.id, PrintArchive.status).where(PrintArchive.id.in_(archive_ids)))
        archive_status = dict(rows.all())

    failed: list[ProductJob] = []
    for job in active:
        item = items.get(job.queue_item_id) if job.queue_item_id is not None else None
        if item is not None and not _same_item(job, item):
            item = None
        if item is None:
            job.queue_item_id = None
            if job.status == "planned":
                job.status = "cancelled"
            elif archive_status.get(job.archive_id or -1) == "completed":
                job.status = "done"
            else:
                job.status = "failed"
                failed.append(job)
            job.finished_at = job.finished_at or now
            continue
        if item.archive_id:
            job.archive_id = item.archive_id
        if item.status == "pending":
            # Being sent; or back to waiting after a start the printer refused.
            job.status = "printing" if item.dispatching_at is not None else "planned"
            if item.printer_id is not None:
                job.printer_id = item.printer_id
        elif item.status == "printing":
            job.status = "printing"
            job.printer_id = item.printer_id or job.printer_id
        elif item.status == "completed":
            job.status = "done"
            job.printer_id = item.printer_id or job.printer_id
            job.finished_at = item.completed_at or now
        elif item.status in ("cancelled", "skipped"):
            job.status = "cancelled"
            job.finished_at = item.completed_at or now
        else:
            job.status = "failed"
            job.printer_id = item.printer_id or job.printer_id
            job.finished_at = item.completed_at or now
            failed.append(job)
    return failed


async def job_of_item(db: AsyncSession, item: PrintQueueItem) -> ProductJob | None:
    """The planner's job behind a waiting or printing queue job; None for one queued by hand."""
    job = (
        await db.execute(
            select(ProductJob)
            .where(ProductJob.queue_item_id == item.id, ProductJob.status.in_(JOB_ACTIVE))
            .order_by(ProductJob.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return job if job is not None and _same_item(job, item) else None


async def queued_jobs(db: AsyncSession, product_id: int) -> list[ProductJob]:
    """The product's jobs whose pieces are still coming: waiting or printing behind their queue job.

    Read only, unlike ``sync_jobs``: a job whose queue job was deleted or
    cancelled (and not followed yet) is left out, so the pieces it was to
    print show as missing at once. A printing job whose row went counts until
    it is followed: its outcome is in the archive.
    """
    jobs = await active_jobs(db, product_id)
    ids = [j.queue_item_id for j in jobs if j.queue_item_id is not None]
    items: dict[int, PrintQueueItem] = {}
    if ids:
        rows = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_(ids)))).scalars()
        items = {i.id: i for i in rows}
    live = []
    for job in jobs:
        item = items.get(job.queue_item_id) if job.queue_item_id is not None else None
        if item is not None and not _same_item(job, item):
            item = None
        if item is None:
            if job.status == "printing":
                live.append(job)
        elif item.status in ("pending", "printing", "completed"):
            live.append(job)
    return live


def put_pieces_in_stock(
    db: AsyncSession, job: ProductJob, part_ids: set[int], *, actor_id: int | None, note: str
) -> planner.Pieces:
    """Put the pieces a job was to print in stock, of no known printer: someone has them already.

    Returns them. The caller replans and commits.
    """
    pieces = job_pieces(job, part_ids)
    for part_id, n in pieces:
        db.add(
            ProductStockAdjustment(part_id=part_id, printer_id=None, delta=n, note=note[:255], created_by_id=actor_id)
        )
    return pieces


@dataclass
class Withdrawal:
    """What withdrawing orders changed."""

    products: set[int] = field(default_factory=set)
    # Product orders taken out of production.
    orders: list[int] = field(default_factory=list)
    # Base orders withdrawn whole (as their Withdraw does).
    base_orders: list[int] = field(default_factory=list)


async def withdraw_orders(db: AsyncSession, product_order_ids: list[int]) -> Withdrawal:
    """Take orders out of production: a Base order goes whole, as its Withdraw does; one entered here is cancelled.

    Orders no longer open are passed over. The caller replans and commits.
    """
    from backend.app.models.base_sync import BaseOrder
    from backend.app.services import base_sync

    result = Withdrawal()
    if not product_order_ids:
        return result
    rows = list((await db.execute(select(ProductOrder).where(ProductOrder.id.in_(product_order_ids)))).scalars())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for order in sorted(rows, key=lambda o: o.id):
        if order.status != "open":
            continue
        base = None
        if order.external_source == base_sync.EXTERNAL_SOURCE and order.external_ref:
            try:
                base = await db.get(BaseOrder, int(order.external_ref.split("/", 1)[0]))
            except ValueError:
                base = None
        if base is not None and base.state in ("new", "accepted"):
            # Its other products' orders go too; they are not open any more when
            # their turn comes. What is done for it is on the shelf: back to stock.
            result.products |= await base_sync.skip(db, base, return_done=True)
            result.base_orders.append(base.order_id)
        else:
            order.status = "cancelled"
            order.completed_at = now
            result.products.add(order.product_id)
        result.orders.append(order.id)
    await db.flush()
    return result


# --- stock and orders ------------------------------------------------------------


def moved_matched(job: ProductJob) -> bool:
    """A job printing matched parts (pinned) that someone moved to another printer than the plan's."""
    return bool(
        job.pinned
        and job.planned_printer_id is not None
        and job.printer_id is not None
        and job.printer_id != job.planned_printer_id
    )


def piece_printer(job: ProductJob) -> int:
    """The printer a job's pieces count on: the one that prints them, or none known.

    Matched parts pair by printer. A pinned job someone moved to another
    printer than the plan's pairs with the matched pieces on the printer it was
    moved to when it can (``pairs_here``, see ``settle_moved_pairs``: its set
    moved with it, or that printer has the other half); otherwise it was moved
    knowingly away from its set, as a stock move is, and its pieces pair with
    any printer's.
    """
    if moved_matched(job) and not job.pairs_here:
        return planner.UNKNOWN_PRINTER
    return job.printer_id or planner.UNKNOWN_PRINTER


def settle_moved_pairs(
    specs: list[planner.PartSpec], stock: planner.Pool, jobs: list[ProductJob], part_ids: set[int]
) -> None:
    """Decide where the matched pieces of the moved jobs among ``jobs`` pair (``ProductJob.pairs_here``).

    ``jobs`` are the ones that count as coming (printing, and waiting ones the
    plan keeps); ``stock`` is the pool (finished pieces, as ``stock_pool``
    counts them). On each printer, the moved jobs' pieces pair there as far as
    they make more whole sets with what else is there (stock, and the jobs
    not moved); the moved jobs whose pieces made none pair with any printer's.
    So a lid and base moved together to another printer stay a set there, a
    lid moved to the printer printing its base pairs with that base, and a lid
    moved alone away from its base still pairs with that base (no reprint).
    Printing jobs are settled first, then the waiting ones in the given order.
    """
    by_product: dict[int, list[planner.PartSpec]] = {}
    for spec in specs:
        if spec.matched:
            by_product.setdefault(spec.product_id, []).append(spec)
    for job in jobs:
        if not moved_matched(job):
            job.pairs_here = None
    for matched in by_product.values():
        ids = {m.id for m in matched}

        def matched_of(job: ProductJob, ids=ids) -> dict[int, int]:
            return {part_id: n for part_id, n in counted_pieces(job, part_ids) if part_id in ids}

        moved = [j for j in jobs if moved_matched(j) and matched_of(j)]
        printers = {j.printer_id for j in moved if j.printer_id is not None}
        for printer_id in sorted(printers):
            base = {m.id: max(0, stock.get(m.id, {}).get(printer_id, 0)) for m in matched}
            for job in jobs:
                if job.printer_id == printer_id and not moved_matched(job):
                    for part_id, n in matched_of(job).items():
                        base[part_id] += n
            here = sorted((j for j in moved if j.printer_id == printer_id), key=lambda j: j.status != "printing")
            combined = dict(base)
            for job in here:
                for part_id, n in matched_of(job).items():
                    combined[part_id] += n

            def sets(pool: dict[int, int], matched=matched) -> int:
                return min(pool[m.id] // m.per_unit for m in matched)

            made = sets(combined)
            # The moved pieces those sets take, beyond what the printer had.
            wanted = {m.id: max(0, made * m.per_unit - base[m.id]) for m in matched} if made > sets(base) else {}
            for job in here:
                own = matched_of(job)
                pairs = any(wanted.get(part_id, 0) > 0 for part_id in own)
                job.pairs_here = pairs
                if pairs:
                    for part_id, n in own.items():
                        wanted[part_id] = max(0, wanted.get(part_id, 0) - n)


async def stock_pool(db: AsyncSession, product: Product) -> planner.Pool:
    """Pieces in stock now: printed (less the ones found bad), corrected, minus what done orders took.

    Of the product's parts only, printed by its own jobs or by other products'
    jobs of plates they share.

    Pieces of jobs that do not count (plates printed by hand, see
    ``ProductJob.counted``) are left out. Done orders may have taken some of
    them already, so what is left of a part on a printer is taken to be
    theirs first: leaving them out takes stock down to zero at most. A
    counted piece found bad is not made up for by them: it is taken off
    after, so the shortfall it leaves goes below zero (and reopens the done
    order that took it, ``reopen_short_orders``) even with a hand print of
    the part on that printer.
    """
    part_ids = {p.id for p in product.parts}
    pool: planner.Pool = {}
    uncounted: planner.Pool = {}
    found_bad: planner.Pool = {}
    done = (await db.execute(select(ProductJob).where(jobs_of([product.id]), ProductJob.status == "done"))).scalars()
    for job in done:
        if job.counted is False:
            good = good_pieces(job, part_ids)
            planner.pool_add(pool, piece_printer(job), good)
            planner.pool_add(uncounted, piece_printer(job), good)
            continue
        printed = job_pieces(job, part_ids)
        planner.pool_add(pool, piece_printer(job), printed)
        bad = rejected_pieces(job)
        planner.pool_add(
            found_bad,
            piece_printer(job),
            tuple((part_id, min(n, bad[part_id])) for part_id, n in printed if bad.get(part_id, 0) > 0),
        )
    if part_ids:
        rows = await db.execute(
            select(
                ProductStockAdjustment.part_id, ProductStockAdjustment.printer_id, ProductStockAdjustment.delta
            ).where(ProductStockAdjustment.part_id.in_(part_ids))
        )
        for part_id, printer_id, delta in rows.all():
            planner.pool_add(pool, printer_id or planner.UNKNOWN_PRINTER, ((part_id, delta),))
    consumed = (
        await db.execute(
            select(ProductOrder.consumed).where(ProductOrder.product_id == product.id, ProductOrder.status == "done")
        )
    ).scalars()
    for taken in consumed:
        for part_key, by_printer in (taken or {}).items():
            for printer_key, n in (by_printer or {}).items():
                try:
                    part_id, printer_id, count = int(part_key), int(printer_key), int(n)
                except (TypeError, ValueError):
                    continue
                if part_id in part_ids:
                    planner.pool_add(pool, printer_id, ((part_id, -count),))
    for part_id, by_printer in uncounted.items():
        for printer_id, n in by_printer.items():
            left = pool.get(part_id, {}).get(printer_id, 0)
            theirs = min(n, max(0, left))
            if theirs:
                planner.pool_add(pool, printer_id, ((part_id, -theirs),))
    for part_id, by_printer in found_bad.items():
        for printer_id, n in by_printer.items():
            planner.pool_add(pool, printer_id, ((part_id, -n),))
    return pool


def needs_of(orders: list[ProductOrder], takers: frozenset[int] = frozenset()) -> list[planner.OrderNeed]:
    """The planner's view of the orders; ``takers`` may take what later orders keep (``kept_takers``)."""
    return [
        planner.OrderNeed(
            o.id,
            max(1, o.quantity),
            _aware(o.due_date),
            product_id=o.product_id,
            priority=bool(o.priority),
            takes_kept=o.id in takers,
        )
        for o in orders
    ]


# --- plates assigned to orders by hand ------------------------------------------------
#
# Someone may assign a plate to an open order (``ProductJob.for_order_id``): a
# plate queued by hand for a customer, or one the plan printed for order A that
# should go to order B. Its pieces go to that order first wherever pieces are
# shared out (``planner.allocate``'s ``reserved``, ``serve_in_order``'s
# ``pins``): the labels, the orders that close, what each order counts of the
# stock; once printed they stay kept for it in stock while it is open. What it
# does not need goes on as usual, and the other plates share the rest. The plan
# prints as much as before (the totals do not change), only for other orders;
# its timing estimates share the pieces without the assignment.


def pinned_jobs(jobs: Iterable[ProductJob], order_ids: set[int]) -> dict[int, planner.Pool]:
    """Order id -> the counted pieces of ``jobs`` assigned to it by hand (of ``order_ids``), by printer."""
    result: dict[int, planner.Pool] = {}
    for job in jobs:
        order_id = job.for_order_id
        if order_id is not None and order_id in order_ids:
            ids = {int(k) for k in (job.pieces or {})}
            planner.pool_add(result.setdefault(order_id, {}), piece_printer(job), counted_pieces(job, ids))
    return result


def job_reservations(jobs: Iterable[ProductJob], orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the counted pieces of ``jobs`` kept for an open order of ``orders``, by printer:
    assigned to it by hand, and the prints under way it has (``kept_coming``)."""
    jobs, orders = list(jobs), list(orders)
    ids = {o.id for o in orders if o.status == "open"}
    return merge_reservations(pinned_jobs(jobs, ids), kept_coming(jobs, orders))


async def pinned_stock(db: AsyncSession, orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the good pieces in stock of finished jobs assigned to it by hand, of the open ``orders``."""
    ids = {o.id for o in orders if o.status == "open"}
    if not ids:
        return {}
    done = (
        await db.execute(select(ProductJob).where(ProductJob.for_order_id.in_(ids), ProductJob.status == "done"))
    ).scalars()
    result: dict[int, planner.Pool] = {}
    for job in done:
        order_id = job.for_order_id
        if order_id is None or job.counted is False:
            continue
        ids_of = {int(k) for k in (job.pieces or {})}
        planner.pool_add(result.setdefault(order_id, {}), piece_printer(job), good_pieces(job, ids_of))
    return result


async def stock_reservations(db: AsyncSession, orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the good pieces in stock kept for an open order of ``orders``: of finished jobs
    assigned to it by hand, and what it has (``kept_stock``)."""
    orders = list(orders)
    return merge_reservations(await pinned_stock(db, orders), await kept_stock(db, orders))


def merge_reservations(*parts: dict[int, planner.Pool]) -> dict[int, planner.Pool]:
    result: dict[int, planner.Pool] = {}
    for part in parts:
        for order_id, pool in part.items():
            result[order_id] = pool_plus(result.get(order_id, {}), pool)
    return result


# --- what an order has ------------------------------------------------------------
#
# Open orders share the stock and the prints in order (priority, due date, when
# they came in), but an order that comes in later never takes what an earlier
# one has already: the pieces counted for it in stock (printed for it, or marked
# as had for it) and the prints under way for it. Without this a new order due
# sooner took the nearly finished box of an older one (a shop order with no due
# date): the old one waited for new plates, and the new one gained nothing it
# needed, while the Print's dialog showed it only the print under way it took.
#
# ``ProductOrder.kept`` holds what each order has: written before a new order of
# the product comes in (``shelve_free``) and at each plan (``replan``), from the
# sharing as it stands (``holdings``) with what was kept before, so pieces change
# hands only as the exceptions below say. Everywhere pieces are shared it counts
# as pieces kept for the order (``stock_reservations`` for the stock,
# ``job_reservations`` for prints under way, ``kept_by_job`` for labels): no order
# before it takes them, and an order short of whole products holds on to them.
# New plates still go to the orders in order, the soonest due first.
#
# Two exceptions, decided at each plan: a priority order takes what later orders
# have (it comes first), and so does an order that would be late without it and
# is ready sooner with it (``kept_takers``). What it takes is written into its
# ``kept`` (``took`` names the orders it came from) and the plan prints it again
# for them.


def kept_of(order: ProductOrder) -> tuple[planner.Pool, dict[int, dict[int, int]]]:
    """An order's kept pieces: (in stock, job id -> part id -> pieces of a print under way or done)."""
    raw = order.kept or {}
    stock: planner.Pool = {}
    for part_key, by_printer in (raw.get("stock") or {}).items():
        for printer_key, n in (by_printer or {}).items():
            try:
                part_id, printer_id, count = int(part_key), int(printer_key), int(n)
            except (TypeError, ValueError):
                continue
            if count > 0:
                planner.pool_add(stock, printer_id, ((part_id, count),))
    jobs: dict[int, dict[int, int]] = {}
    for job_key, by_part in (raw.get("jobs") or {}).items():
        pieces: dict[int, int] = {}
        for part_key, n in (by_part or {}).items():
            try:
                job_id, part_id, count = int(job_key), int(part_key), int(n)
            except (TypeError, ValueError):
                continue
            if count > 0:
                pieces[part_id] = count
                jobs[job_id] = pieces
    return stock, jobs


def took_of(order: ProductOrder) -> dict[int, dict[int, int]]:
    """Order id -> part id -> pieces this order took of what that order had (``kept``'s ``took``)."""
    result: dict[int, dict[int, int]] = {}
    for order_key, by_part in ((order.kept or {}).get("took") or {}).items():
        for part_key, n in (by_part or {}).items():
            try:
                other, part_id, count = int(order_key), int(part_key), int(n)
            except (TypeError, ValueError):
                continue
            if count > 0:
                result.setdefault(other, {})[part_id] = count
    return result


def _kept_json(stock: planner.Pool, jobs: dict[int, dict[int, int]], took: dict[int, dict[int, int]]) -> dict | None:
    result = {
        "stock": {
            str(part_id): {str(r): n for r, n in by_printer.items() if n > 0}
            for part_id, by_printer in stock.items()
            if any(n > 0 for n in by_printer.values())
        },
        "jobs": {
            str(job_id): {str(part_id): n for part_id, n in pieces.items() if n > 0}
            for job_id, pieces in jobs.items()
            if any(n > 0 for n in pieces.values())
        },
        "took": {
            str(other): {str(part_id): n for part_id, n in by_part.items() if n > 0}
            for other, by_part in took.items()
            if any(n > 0 for n in by_part.values())
        },
    }
    result = {key: value for key, value in result.items() if value}
    return result or None


async def kept_stock(db: AsyncSession, orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the pieces in stock an open order keeps: its stock, and its prints that finished since."""
    parsed = {o.id: kept_of(o) for o in orders if o.status == "open" and o.kept}
    job_ids = {job_id for _, jobs in parsed.values() for job_id in jobs}
    done: dict[int, ProductJob] = {}
    if job_ids:
        rows = await db.execute(select(ProductJob).where(ProductJob.id.in_(job_ids), ProductJob.status == "done"))
        done = {job.id: job for job in rows.scalars()}
    result: dict[int, planner.Pool] = {}
    for order_id, (stock, jobs) in parsed.items():
        pool = {part_id: dict(by_printer) for part_id, by_printer in stock.items()}
        for job_id, pieces in jobs.items():
            job = done.get(job_id)
            if job is None or job.counted is False:
                continue
            good = dict(good_pieces(job, set(pieces)))
            planner.pool_add(
                pool, piece_printer(job), tuple((pid, min(n, good.get(pid, 0))) for pid, n in pieces.items())
            )
        if pool:
            result[order_id] = pool
    return result


def kept_coming(jobs: Iterable[ProductJob], orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the pieces of ``jobs`` under way (printing, or waiting again) an open order keeps, by printer."""
    by_id = {job.id: job for job in jobs if job.status in JOB_ACTIVE and job.counted is not False}
    result: dict[int, planner.Pool] = {}
    for order in orders:
        if order.status != "open" or not order.kept:
            continue
        for job_id, pieces in kept_of(order)[1].items():
            job = by_id.get(job_id)
            if job is None:
                continue
            counted = dict(counted_pieces(job, set(pieces)))
            planner.pool_add(
                result.setdefault(order.id, {}),
                piece_printer(job),
                tuple((pid, min(n, counted.get(pid, 0))) for pid, n in pieces.items()),
            )
    return result


def kept_by_job(jobs: Sequence[ProductJob], orders: Iterable[ProductOrder]) -> list[dict[int, dict[int, int]]]:
    """For each of ``jobs``: order id -> part id -> its pieces an open order keeps (``serve_in_order``'s ``held``)."""
    index = {job.id: i for i, job in enumerate(jobs)}
    result: list[dict[int, dict[int, int]]] = [{} for _ in jobs]
    for order in orders:
        if order.status != "open" or not order.kept:
            continue
        for job_id, pieces in kept_of(order)[1].items():
            i = index.get(job_id)
            if i is not None:
                result[i][order.id] = dict(pieces)
    return result


def kept_arrivals(pool: planner.Pool, kept: dict[int, planner.Pool], now: datetime) -> list[planner.Arrival]:
    """The stock as arrivals at ``now`` (``planner.stock_arrivals``), what orders keep of it marked as theirs."""
    rest = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
    arrivals = []
    for order_id, mine in kept.items():
        for part_id, by_printer in mine.items():
            for printer_id, n in by_printer.items():
                k = min(n, max(0, rest.get(part_id, {}).get(printer_id, 0)))
                if k > 0:
                    rest[part_id][printer_id] -= k
                    arrivals.append(planner.Arrival(now, printer_id, ((part_id, k),), finished=True, kept_for=order_id))
    return arrivals + planner.stock_arrivals(rest, now)


def job_arrivals(
    at: datetime, printer_id: int, pieces: planner.Pieces, kept: dict[int, dict[int, int]]
) -> list[planner.Arrival]:
    """A job's pieces arriving at ``at``: the ones orders keep (``kept_by_job``) as theirs, the rest as usual."""
    left = dict(pieces)
    arrivals = []
    for order_id, by_part in kept.items():
        mine = []
        for part_id, n in by_part.items():
            k = min(n, left.get(part_id, 0))
            if k > 0:
                mine.append((part_id, k))
                left[part_id] -= k
        if mine:
            arrivals.append(planner.Arrival(at, printer_id, tuple(mine), kept_for=order_id))
    rest = tuple((part_id, n) for part_id, n in left.items() if n > 0)
    if rest:
        arrivals.append(planner.Arrival(at, printer_id, rest))
    return arrivals


async def marked_pools(db: AsyncSession, product: Product, orders: Iterable[ProductOrder]) -> dict[int, planner.Pool]:
    """Order id -> the pieces marked as had ("I have it") for an open Base product order of ``product``:
    what the marks took off the shelf, by printer, the rest as pieces of no known printer."""
    from backend.app.models.base_sync import BaseOrder
    from backend.app.services import base_sync

    part_ids = {p.id for p in product.parts}
    result: dict[int, planner.Pool] = {}
    for order in orders:
        if order.status != "open" or order.product_id != product.id:
            continue
        base_id = base_sync.base_id_of(order)
        row = await db.get(BaseOrder, base_id) if base_id is not None else None
        if base_id is None or row is None:
            continue
        marks = {part_id: n for part_id, n in base_sync.on_hand_parts(row).items() if part_id in part_ids}
        if not marks:
            continue
        from_shelf = await taken_for(db, base_id)
        pool: planner.Pool = {}
        for part_id, n in marks.items():
            for printer_id, k in sorted(from_shelf.get(part_id, {}).items()):
                k = min(k, n)
                if k > 0:
                    planner.pool_add(pool, printer_id, ((part_id, k),))
                    n -= k
            if n > 0:
                planner.pool_add(pool, planner.UNKNOWN_PRINTER, ((part_id, n),))
        result[order.id] = pool
    return result


def _split_kept(
    orders: list[ProductOrder],
    want: dict[int, planner.Pool],
    before_stock: dict[int, planner.Pool],
    stock_left: planner.Pool,
    jobs_left: dict[int, dict[int, int]],
    job_printer: dict[int, int],
) -> tuple[dict[int, planner.Pool], dict[int, dict[int, dict[int, int]]]]:
    """``settle_kept``: what each order has (``want``, by part and printer) as stock and prints under way.

    First what each order kept before, where it still is (``before_stock``,
    its jobs in ``kept``); then the rest, the orders in order: the stock first,
    then the prints. ``stock_left`` and ``jobs_left`` are what is there to
    give, taken down as it goes.
    """
    new_stock: dict[int, planner.Pool] = {o.id: {} for o in orders}
    new_jobs: dict[int, dict[int, dict[int, int]]] = {o.id: {} for o in orders}

    def give(order_id: int, part_id: int, printer_id: int, n: int, job_id: int | None) -> None:
        want[order_id][part_id][printer_id] -= n
        if job_id is None:
            stock_left[part_id][printer_id] -= n
            planner.pool_add(new_stock[order_id], printer_id, ((part_id, n),))
        else:
            jobs_left[job_id][part_id] -= n
            pieces = new_jobs[order_id].setdefault(job_id, {})
            pieces[part_id] = pieces.get(part_id, 0) + n

    for order in orders:
        old_jobs = kept_of(order)[1]
        old_stock = before_stock.get(order.id, {})
        for part_id, by_printer in want[order.id].items():
            for printer_id in list(by_printer):
                for job_id, pieces in old_jobs.items():
                    if job_printer.get(job_id) == printer_id and job_id in jobs_left:
                        n = min(by_printer[printer_id], pieces.get(part_id, 0), jobs_left[job_id].get(part_id, 0))
                        if n > 0:
                            give(order.id, part_id, printer_id, n, job_id)
                n = min(
                    by_printer[printer_id],
                    old_stock.get(part_id, {}).get(printer_id, 0),
                    max(0, stock_left.get(part_id, {}).get(printer_id, 0)),
                )
                if n > 0:
                    give(order.id, part_id, printer_id, n, None)
    for order in orders:
        for part_id, by_printer in want[order.id].items():
            for printer_id in list(by_printer):
                n = min(by_printer[printer_id], max(0, stock_left.get(part_id, {}).get(printer_id, 0)))
                if n > 0:
                    give(order.id, part_id, printer_id, n, None)
                for job_id in sorted(jobs_left):
                    if by_printer[printer_id] <= 0:
                        break
                    if job_printer[job_id] == printer_id:
                        n = min(by_printer[printer_id], jobs_left[job_id].get(part_id, 0))
                        if n > 0:
                            give(order.id, part_id, printer_id, n, job_id)
    return new_stock, new_jobs


async def settle_kept(
    db: AsyncSession, products: Iterable[Product], takers: frozenset[int] = frozenset()
) -> dict[int, dict[int, dict[int, int]]]:
    """Write what each open order of ``products`` has now (``ProductOrder.kept``, "what an order has").

    The stock the open orders share and the prints under way are given out as
    everywhere (``holdings``), with the pieces assigned by hand and marked as
    had going to their orders and what the orders kept before staying theirs,
    except what ``takers`` and priority orders take of what later orders kept.
    Pieces assigned by hand are left out of ``kept`` (they count as such).
    Returns order id -> order id -> part id -> pieces: what each order took
    now of what another had. The caller commits.
    """
    took_now: dict[int, dict[int, dict[int, int]]] = {}
    for product in products:
        orders = await open_orders(db, product.id)
        if not orders:
            continue
        specs = part_specs(product)
        part_ids = {p.id for p in specs}
        open_ids = {o.id for o in orders}
        stock = await order_pool(db, product)
        printing = [
            job for job in await active_jobs(db, product.id) if job.status == "printing" and job.counted is not False
        ]
        coming = {part_id: dict(by_printer) for part_id, by_printer in stock.items()}
        for job in printing:
            planner.pool_add(coming, piece_printer(job), counted_pieces(job, part_ids))
        pins_stock = await pinned_stock(db, orders)
        pinned = merge_reservations(pins_stock, pinned_jobs(printing, open_ids))
        reserved = merge_reservations(pinned, await marked_pools(db, product, orders))
        before_stock = await kept_stock(db, orders)
        before = merge_reservations(before_stock, kept_coming(printing, orders))
        made: list[planner.Allocation] = []
        held, _ = holdings(
            specs,
            coming,
            orders,
            await plan_printers(db, product),
            reserved,
            kept=before,
            takers=takers,
            allocation_out=made,
        )
        for taker, lenders in made[0].took.items():
            for lender, by_part in lenders.items():
                into = took_now.setdefault(taker, {}).setdefault(lender, {})
                for part_id, n in by_part.items():
                    into[part_id] = into.get(part_id, 0) + n
        # What is free to split into stock and prints: the pinned pieces are their orders' as such.
        stock_left = {part_id: dict(by_printer) for part_id, by_printer in stock.items()}
        for pool in pins_stock.values():
            for part_id, by_printer in pool.items():
                for printer_id, n in by_printer.items():
                    there = stock_left.get(part_id, {})
                    if printer_id in there:
                        there[printer_id] -= min(n, max(0, there[printer_id]))
        pinned_ids = {job.id for job in printing if job.for_order_id in open_ids}
        jobs_left = {job.id: dict(counted_pieces(job, part_ids)) for job in printing if job.id not in pinned_ids}
        job_printer = {job.id: piece_printer(job) for job in printing}
        # What each order has, less its pinned pieces, by part and printer.
        want: dict[int, planner.Pool] = {}
        for order in orders:
            mine = {part_id: dict(by_printer) for part_id, by_printer in held.get(order.id, {}).items()}
            for part_id, by_printer in pinned.get(order.id, {}).items():
                for printer_id, n in by_printer.items():
                    if printer_id in mine.get(part_id, {}):
                        mine[part_id][printer_id] -= min(n, mine[part_id][printer_id])
            want[order.id] = mine
        new_stock, new_jobs = _split_kept(orders, want, before_stock, stock_left, jobs_left, job_printer)
        for order in orders:
            took = {other: dict(by_part) for other, by_part in took_of(order).items() if other in open_ids}
            for lender, by_part in took_now.get(order.id, {}).items():
                into = took.setdefault(lender, {})
                for part_id, n in by_part.items():
                    into[part_id] = into.get(part_id, 0) + n
            kept = _kept_json(new_stock[order.id], new_jobs[order.id], took)
            if kept != order.kept:
                order.kept = kept
    await db.flush()
    return took_now


async def complete_ready_orders(db: AsyncSession, product: Product, pool: planner.Pool) -> list[ProductOrder]:
    """Mark open orders whose parts are all there done; their pieces leave stock."""
    orders = await open_orders(db, product.id)
    if not orders:
        return []
    reserved = await stock_reservations(db, orders)
    allocation = planner.allocate(part_specs(product), pool, needs_of(orders), reserved)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    completed = []
    for order in orders:
        if allocation.units.get(order.id, 0) >= order.quantity:
            order.status = "done"
            order.completed_at = now
            order.consumed = {
                str(part_id): {str(printer_id): n for printer_id, n in by_printer.items() if n}
                for part_id, by_printer in allocation.taken[order.id].items()
            }
            completed.append(order)
    if completed:
        # Stock as it is after them.
        for order in completed:
            for part_id, by_printer in allocation.taken[order.id].items():
                for printer_id, n in by_printer.items():
                    planner.pool_add(pool, printer_id, ((part_id, -n),))
        await db.flush()
    return completed


# --- the shelf ---------------------------------------------------------------------
#
# What open orders take from stock by themselves is only what the plan made for
# them (a part printed before the rest of its box, a plate that printed for
# several orders) and what was marked as had for one. Everything else in stock
# is on the shelf (ProductShelfMove): pieces no order counted when a new one
# came in, the product's stock corrected by hand, boxes a withdrawn order gave
# back. An order counts shelf pieces only when someone marks them as had for it
# (a Base order's "I have it"); a mark takes them off the shelf before it counts
# pieces from elsewhere, so nothing is counted twice.

SHELF_SURPLUS = "surplus"  # no open order counted them when a new order came in
SHELF_CORRECTION = "correction"  # the product's stock corrected or moved by hand
SHELF_RETURNED = "returned"  # a withdrawn or cancelled order's done boxes
SHELF_RECLAIM = "reclaim"  # taken back by the order that returned them, sent again
SHELF_TAKE = "take"  # marked as had for an order, off the shelf
SHELF_GIVE_BACK = "give_back"  # such a mark taken back
SHELF_RELEASE = "release"  # an order's "I have it" lowered below what it counted
SHELF_LOST = "lost"  # the shelf held more than the stock (pieces found bad)


def pool_minus(pool: planner.Pool, less: planner.Pool) -> planner.Pool:
    result = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
    for part_id, by_printer in less.items():
        for printer_id, n in by_printer.items():
            planner.pool_add(result, printer_id, ((part_id, -n),))
    return result


def pool_plus(pool: planner.Pool, more: planner.Pool) -> planner.Pool:
    result = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
    for part_id, by_printer in more.items():
        for printer_id, n in by_printer.items():
            planner.pool_add(result, printer_id, ((part_id, n),))
    return result


def pool_total(pool: planner.Pool, part_id: int) -> int:
    return sum(n for n in pool.get(part_id, {}).values() if n > 0)


async def stored_shelf(db: AsyncSession, product: Product) -> planner.Pool:
    """The sum of the product's shelf moves, per part and printer (may be off the stock: see ``stock_split``).

    What the plates of stock orders printed is there too, without a move: the
    good pieces of their finished jobs, as the stock counts them, so one found
    bad later leaves the stock and the shelf together.
    """
    part_ids = {p.id for p in product.parts}
    pool: planner.Pool = {}
    if not part_ids:
        return pool
    rows = await db.execute(
        select(ProductShelfMove.part_id, ProductShelfMove.printer_id, func.sum(ProductShelfMove.delta))
        .where(ProductShelfMove.part_id.in_(part_ids))
        .group_by(ProductShelfMove.part_id, ProductShelfMove.printer_id)
    )
    for part_id, printer_id, n in rows.all():
        planner.pool_add(pool, printer_id or planner.UNKNOWN_PRINTER, ((part_id, int(n or 0)),))
    for_stock = await db.execute(
        select(ProductJob).where(jobs_of([product.id]), ProductJob.status == "done", *ledger(True))
    )
    for job in for_stock.scalars():
        planner.pool_add(pool, piece_printer(job), good_pieces(job, part_ids))
    return pool


@dataclass
class StockSplit:
    """A product's stock, and how it splits between the shelf and the open orders."""

    stock: planner.Pool
    # On the shelf: the moves' sum, never below zero nor above the stock there.
    shelf: planner.Pool
    # The rest, which the open orders share.
    orders: planner.Pool
    # The stock less every piece the moves put on the shelf: below zero where the
    # shelf holds more than the stock (a piece found bad), which reopens a done order.
    raw: planner.Pool


async def stock_split(db: AsyncSession, product: Product) -> StockSplit:
    stock = await stock_pool(db, product)
    stored = await stored_shelf(db, product)
    shelf: planner.Pool = {}
    over: planner.Pool = {}
    for part_id, by_printer in stored.items():
        for printer_id, n in by_printer.items():
            there = max(0, stock.get(part_id, {}).get(printer_id, 0))
            planner.pool_add(shelf, printer_id, ((part_id, min(max(0, n), there)),))
            planner.pool_add(over, printer_id, ((part_id, max(0, n)),))
    return StockSplit(stock=stock, shelf=shelf, orders=pool_minus(stock, shelf), raw=pool_minus(stock, over))


async def order_pool(db: AsyncSession, product: Product) -> planner.Pool:
    """The pieces in stock the open orders share (as ``stock_pool`` has them): the stock less the shelf."""
    return (await stock_split(db, product)).orders


async def plan_printers(db: AsyncSession, product: Product) -> set[int]:
    """The printers a product's waiting or printing jobs are on: the pieces there are the ones its plan pairs with."""
    return {job.printer_id for job in await active_jobs(db, product.id) if job.printer_id is not None}


def holdings(
    specs: list[planner.PartSpec],
    pool: planner.Pool,
    orders: list[ProductOrder],
    prefer: set[int] | None = None,
    reserved: dict[int, planner.Pool] | None = None,
    *,
    kept: dict[int, planner.Pool] | None = None,
    takers: frozenset[int] = frozenset(),
    allocation_out: list[planner.Allocation] | None = None,
) -> tuple[dict[int, planner.Pool], planner.Pool]:
    """What each open order counts of ``pool``, by printer, and what none counts.

    An order counts its whole products (as ``planner.allocate`` hands them out)
    and the pieces of the parts it is still short of: the reserved or kept
    pieces it holds first, then from printers in ``prefer`` (the plan pairs
    with them), then where most are, pieces of no known printer last.
    ``orders`` in the order they share the stock. ``reserved``: pieces kept
    for orders (``planner.allocate``); ``kept`` the same, but ``takers`` (and
    priority orders) may take them from later orders (``settle_kept``).
    ``allocation_out`` receives the allocation made.
    """
    prefer = prefer or set()
    allocation = planner.allocate(specs, pool, needs_of(orders, takers), reserved, kept)
    if allocation_out is not None:
        allocation_out.append(allocation)
    free = {part_id: dict(by_printer) for part_id, by_printer in allocation.left.items()}
    held: dict[int, planner.Pool] = {
        o.id: {part_id: dict(by_printer) for part_id, by_printer in allocation.taken.get(o.id, {}).items()}
        for o in orders
    }
    for order in orders:
        own = allocation.held.get(order.id, {})
        for spec in specs:
            more = allocation.pieces[order.id][spec.id] - allocation.units[order.id] * spec.per_unit
            for printer_id, n in sorted(own.get(spec.id, {}).items()):
                k = min(max(0, n), more)
                if k > 0:
                    planner.pool_add(held[order.id], printer_id, ((spec.id, k),))
                    more -= k
            holding = free.get(spec.id, {})
            ranked = sorted(
                holding,
                key=lambda r: (r == planner.UNKNOWN_PRINTER, r not in prefer, -holding[r], r),  # noqa: B023
            )
            for printer_id in ranked:
                if more <= 0:
                    break
                n = min(max(0, holding[printer_id]), more)
                if n > 0:
                    holding[printer_id] -= n
                    planner.pool_add(held[order.id], printer_id, ((spec.id, n),))
                    more -= n
    left = {
        part_id: {r: n for r, n in by_printer.items() if n > 0}
        for part_id, by_printer in free.items()
        if any(n > 0 for n in by_printer.values())
    }
    return held, left


def _less_reserved(free: planner.Pool, reserved: dict[int, int]) -> planner.Pool:
    """``free`` less pieces marked as had for orders that have no product order to count them yet."""
    result = {part_id: dict(by_printer) for part_id, by_printer in free.items()}
    for part_id, n in reserved.items():
        holding = result.get(part_id, {})
        for printer_id in sorted(holding, key=lambda r: (r != planner.UNKNOWN_PRINTER, holding[r], r)):
            k = min(holding[printer_id], n)
            holding[printer_id] -= k
            n -= k
    return {part_id: {r: n for r, n in by.items() if n > 0} for part_id, by in result.items() if any(by.values())}


async def _free(db: AsyncSession, product: Product, split: StockSplit) -> planner.Pool:
    """What of the open orders' share no order counts, nor is marked for a Base order waiting to count it."""
    from backend.app.services.base_sync import marks_without_order

    orders = await open_orders(db, product.id)
    _, free = holdings(
        part_specs(product),
        split.orders,
        orders,
        await plan_printers(db, product),
        await stock_reservations(db, orders),
    )
    return _less_reserved(free, await marks_without_order(db, product))


async def shelf_now(db: AsyncSession, product: Product, split: StockSplit | None = None) -> planner.Pool:
    """The product's shelf as it stands: the shelf, and what no open order counts (set aside when the next one comes)."""
    split = split or await stock_split(db, product)
    return pool_plus(split.shelf, await _free(db, product, split))


def _shelf_move(
    db: AsyncSession,
    part_id: int,
    printer_id: int,
    delta: int,
    kind: str,
    *,
    base_order_id: int | None = None,
    note: str | None = None,
    actor_id: int | None = None,
) -> None:
    if delta:
        db.add(
            ProductShelfMove(
                part_id=part_id,
                printer_id=printer_id or None,
                delta=delta,
                kind=kind,
                base_order_id=base_order_id,
                note=(note or "")[:255] or None,
                created_by_id=actor_id,
            )
        )


async def shelve_free(db: AsyncSession, product: Product, note: str | None = None) -> planner.Pool:
    """Put on the shelf what no open order counts, before a new order comes in: it is not that order's.

    What each open order has is written first (``settle_kept``): the new order
    does not take it either. Returns what went on the shelf. The caller commits.
    """
    await db.flush()
    await settle_kept(db, [product])
    await settle_shelf(db, product)
    free = await _free(db, product, await stock_split(db, product))
    for part_id, by_printer in free.items():
        for printer_id, n in by_printer.items():
            _shelf_move(db, part_id, printer_id, n, SHELF_SURPLUS, note=note)
    await db.flush()
    if free:
        logger.info("[PRODUCTS] Product %s: on the shelf before a new order: %s", product.id, free)
    return free


async def settle_shelf(db: AsyncSession, product: Product) -> None:
    """Moves that bring the shelf of each part and printer back between zero and the stock there."""
    stock = await stock_pool(db, product)
    for part_id, by_printer in (await stored_shelf(db, product)).items():
        for printer_id, n in by_printer.items():
            target = min(max(0, n), max(0, stock.get(part_id, {}).get(printer_id, 0)))
            _shelf_move(db, part_id, printer_id, target - n, SHELF_LOST)
    await db.flush()


async def take_from_shelf(
    db: AsyncSession, product: Product, part_id: int, n: int, *, base_order_id: int | None, note: str | None
) -> int:
    """Take up to ``n`` pieces of a part off the shelf for a Base order (marked as had); returns how many there were.

    Pieces of no known printer first (they pair with any), then where most are.
    """
    if n <= 0:
        return 0
    holding = (await stock_split(db, product)).shelf.get(part_id, {})
    taken = 0
    for printer_id in sorted(holding, key=lambda r: (r != planner.UNKNOWN_PRINTER, -holding[r], r)):
        k = min(max(0, holding[printer_id]), n - taken)
        if k > 0:
            _shelf_move(db, part_id, printer_id, -k, SHELF_TAKE, base_order_id=base_order_id, note=note)
            taken += k
    await db.flush()
    return taken


async def _order_moves(db: AsyncSession, base_order_id: int, kinds: tuple[str, ...]) -> planner.Pool:
    rows = await db.execute(
        select(ProductShelfMove.part_id, ProductShelfMove.printer_id, func.sum(ProductShelfMove.delta))
        .where(ProductShelfMove.base_order_id == base_order_id, ProductShelfMove.kind.in_(kinds))
        .group_by(ProductShelfMove.part_id, ProductShelfMove.printer_id)
    )
    pool: planner.Pool = {}
    for part_id, printer_id, n in rows.all():
        planner.pool_add(pool, printer_id or planner.UNKNOWN_PRINTER, ((part_id, int(n or 0)),))
    return pool


async def taken_for(db: AsyncSession, base_order_id: int) -> planner.Pool:
    """The pieces a Base order's marks took off the shelf and still has, by part and printer."""
    moves = await _order_moves(db, base_order_id, (SHELF_TAKE, SHELF_GIVE_BACK))
    return {part_id: {r: -n for r, n in by.items() if n < 0} for part_id, by in moves.items()}


async def give_back(db: AsyncSession, part_id: int, n: int, *, base_order_id: int, note: str | None) -> int:
    """Put back on the shelf up to ``n`` pieces of a part a Base order's marks took from it; returns how many."""
    if n <= 0:
        return 0
    held = (await taken_for(db, base_order_id)).get(part_id, {})
    back = 0
    for printer_id in sorted(held, key=lambda r: (-held[r], r)):
        k = min(held[printer_id], n - back)
        if k > 0:
            _shelf_move(db, part_id, printer_id, k, SHELF_GIVE_BACK, base_order_id=base_order_id, note=note)
            back += k
    await db.flush()
    return back


async def release_to_shelf(
    db: AsyncSession,
    product: Product,
    product_order: ProductOrder,
    part_id: int,
    n: int,
    *,
    base_order_id: int | None,
    note: str | None,
) -> int:
    """Put on the shelf up to ``n`` pieces of a part an open order counts: it no longer has them; returns how many.

    The plan prints them for it again. Pieces the plan pairs with go last.
    """
    if n <= 0:
        return 0
    split = await stock_split(db, product)
    prefer = await plan_printers(db, product)
    orders = await open_orders(db, product.id)
    held, _ = holdings(part_specs(product), split.orders, orders, prefer, await stock_reservations(db, orders))
    mine = held.get(product_order.id, {}).get(part_id, {})
    released = 0
    for printer_id in sorted(mine, key=lambda r: (r in prefer, r != planner.UNKNOWN_PRINTER, mine[r], r)):
        k = min(max(0, mine[printer_id]), n - released)
        if k > 0:
            _shelf_move(db, part_id, printer_id, k, SHELF_RELEASE, base_order_id=base_order_id, note=note)
            released += k
    await db.flush()
    return released


def shelve_returned(db: AsyncSession, order: ProductOrder, *, base_order_id: int | None, note: str | None) -> None:
    """A done order cancelled before it left: the pieces it took (its boxes) go on the shelf."""
    for part_key, by_printer in (order.consumed or {}).items():
        for printer_key, n in (by_printer or {}).items():
            try:
                part_id, printer_id, count = int(part_key), int(printer_key), int(n)
            except (TypeError, ValueError):
                continue
            if count > 0:
                _shelf_move(db, part_id, printer_id, count, SHELF_RETURNED, base_order_id=base_order_id, note=note)


async def reclaim_returned(db: AsyncSession, product: Product, base_order_id: int, note: str | None) -> int:
    """Take back off the shelf the boxes a Base order returned there, as far as they still are; returns the pieces."""
    returned = await _order_moves(db, base_order_id, (SHELF_RETURNED, SHELF_RECLAIM))
    part_ids = {p.id for p in product.parts}
    shelf = (await stock_split(db, product)).shelf
    taken = 0
    for part_id, by_printer in returned.items():
        if part_id not in part_ids:
            continue
        for printer_id, n in by_printer.items():
            k = min(n, max(0, shelf.get(part_id, {}).get(printer_id, 0)))
            if k > 0:
                _shelf_move(db, part_id, printer_id, -k, SHELF_RECLAIM, base_order_id=base_order_id, note=note)
                taken += k
    await db.flush()
    return taken


async def correct_stock(
    db: AsyncSession,
    product: Product,
    part_id: int,
    printer_id: int | None,
    delta: int,
    *,
    note: str | None,
    actor_id: int | None,
) -> None:
    """A correction of the product's stock, made on the product: it is the shelf's.

    Pieces found go on the shelf (an order takes them only once marked for it);
    pieces thrown away come off the shelf first, then off what the orders count.
    The caller replans and commits.
    """
    cell = printer_id or planner.UNKNOWN_PRINTER
    on_shelf = max(0, (await stock_split(db, product)).shelf.get(part_id, {}).get(cell, 0))
    db.add(
        ProductStockAdjustment(
            part_id=part_id, printer_id=printer_id or None, delta=delta, note=note, created_by_id=actor_id
        )
    )
    shelf_delta = delta if delta > 0 else -min(-delta, on_shelf)
    _shelf_move(db, part_id, cell, shelf_delta, SHELF_CORRECTION, note=note, actor_id=actor_id)
    await db.flush()


async def move_stock_pieces(
    db: AsyncSession,
    product: Product,
    part_id: int,
    source: int,
    target: int,
    pieces: int,
    *,
    note: str,
    actor_id: int | None,
) -> None:
    """Count pieces of a part as made on another printer: what the orders count there first, then shelf pieces.

    The caller checks there are as many and replans.
    """
    split = await stock_split(db, product)
    for_orders = max(0, split.orders.get(part_id, {}).get(source, 0))
    from_shelf = min(max(0, pieces - for_orders), max(0, split.shelf.get(part_id, {}).get(source, 0)))
    db.add(
        ProductStockAdjustment(
            part_id=part_id, printer_id=source or None, delta=-pieces, note=note, created_by_id=actor_id
        )
    )
    db.add(
        ProductStockAdjustment(
            part_id=part_id, printer_id=target or None, delta=pieces, note=note, created_by_id=actor_id
        )
    )
    _shelf_move(db, part_id, source, -from_shelf, SHELF_CORRECTION, note=note, actor_id=actor_id)
    _shelf_move(db, part_id, target, from_shelf, SHELF_CORRECTION, note=note, actor_id=actor_id)
    await db.flush()


# --- which orders a job prints for ---------------------------------------------------


@dataclass(frozen=True)
class OrderTag:
    """An order a job prints for, as a label: an Allegro nick or a shop number, the Base id on hover."""

    product_order_id: int
    label: str
    title: str
    base_order_id: int | None = None
    # "allegro" or "shop" for a Base order, None for one entered by hand.
    source_kind: str | None = None
    ship_by: datetime | None = None
    due: datetime | None = None
    # A priority order: its plates go to the front of the queue.
    priority: bool = False


async def _order_tag_lookup(db: AsyncSession, orders: list[ProductOrder]) -> dict[int, OrderTag]:
    from backend.app.models.base_sync import BaseOrder
    from backend.app.services.base_sync import EXTERNAL_SOURCE, order_label

    base_ids = {}
    for order in orders:
        if order.external_source == EXTERNAL_SOURCE and order.external_ref:
            try:
                base_ids[order.id] = int(order.external_ref.split("/", 1)[0])
            except ValueError:
                pass
    rows = {}
    if base_ids:
        found = await db.execute(select(BaseOrder).where(BaseOrder.order_id.in_(set(base_ids.values()))))
        rows = {row.order_id: row for row in found.scalars()}
    # An order entered by hand says what it is for by its product, on hover and in the chip's list.
    product_names = {}
    if orders:
        found = await db.execute(
            select(Product.id, Product.name).where(Product.id.in_({order.product_id for order in orders}))
        )
        product_names = dict(found.all())
    tags = {}
    for order in orders:
        base = rows.get(base_ids.get(order.id, -1))
        if base is not None:
            where = base.source_name or base.source or "Base"
            title = f"Base {base.order_id} · {where}"
            if base.number and order_label(base) != f"#{base.number}":
                title += f" · #{base.number}"
            tags[order.id] = OrderTag(
                order.id,
                order_label(base),
                title,
                base.order_id,
                "allegro" if base.source == "allegro" else "shop",
                base.ship_by,
                order.due_date,
                bool(order.priority),
            )
        else:
            text = (order.notes or "").strip()
            label = text[:24] or f"#{order.id}"
            # Its number (the Orders page lists it by it), what it is, and the notes the label cut;
            # nothing that only repeats the label (the chip would read "#1 · #1").
            title = [f"#{order.id}"] if label != f"#{order.id}" else []
            name = product_names.get(order.product_id)
            if name:
                title.append(f"{name} ×{order.quantity}")
            if text and text != label:
                title.append(text)
            tags[order.id] = OrderTag(
                order.id, label, " · ".join(title), due=order.due_date, priority=bool(order.priority)
            )
    return tags


@dataclass
class JobOrders:
    """The orders a job prints for; ``for_stock`` when its pieces go to none."""

    orders: list[OrderTag] = field(default_factory=list)
    for_stock: bool = False
    # Made for a stock order (services/stock_orders.py): its id and name.
    stock_order_id: int | None = None
    stock_name: str | None = None


def serve_in_order(
    specs: list[planner.PartSpec],
    pool: planner.Pool,
    orders: list[ProductOrder],
    jobs: list[planner.Pieces],
    pins: list[int | None] | None = None,
    reserved: dict[int, planner.Pool] | None = None,
    held: list[dict[int, dict[int, int]]] | None = None,
) -> list[list[ProductOrder]]:
    """Which orders each job's pieces go to, the jobs in the order they print.

    The pieces in ``pool`` go to the orders first (as when orders close), then
    each job's pieces to the orders still short of that part, in ``orders``'
    order (soonest due first). A job serving none prints for stock. ``pins``
    (one per job): the order a job was assigned to by hand; its pieces go to
    that order first, before any other job's, and what it does not need goes
    on as usual. ``held`` (one per job): order id -> part id -> pieces of a
    print under way an order keeps (``kept_by_job``), the same way after the
    pins. ``reserved``: pieces of ``pool`` kept for orders.
    """
    allocation = planner.allocate(specs, pool, needs_of(orders), reserved)
    short = {
        o.id: {p.id: o.quantity * p.per_unit - allocation.pieces.get(o.id, {}).get(p.id, 0) for p in specs}
        for o in orders
    }
    by_id = {o.id: o for o in orders}
    result: list[list[ProductOrder]] = [[] for _ in jobs]
    rest: list[list[tuple[int, int]]] = []
    for index, pieces in enumerate(jobs):
        pin_id = pins[index] if pins is not None else None
        pin = by_id.get(pin_id) if pin_id is not None else None
        keeping = held[index] if held is not None else {}
        remaining = []
        for part_id, n in pieces:
            if pin is not None:
                take = min(n, short[pin.id].get(part_id, 0))
                if take > 0:
                    short[pin.id][part_id] -= take
                    n -= take
                    if pin not in result[index]:
                        result[index].append(pin)
            for order_id, by_part in keeping.items():
                keeper = by_id.get(order_id)
                if keeper is None or n <= 0:
                    continue
                take = min(n, by_part.get(part_id, 0), short[keeper.id].get(part_id, 0))
                if take > 0:
                    short[keeper.id][part_id] -= take
                    n -= take
                    if keeper not in result[index]:
                        result[index].append(keeper)
            remaining.append((part_id, n))
        rest.append(remaining)
    for index, pieces in enumerate(rest):
        served = result[index]
        for part_id, n in pieces:
            left = n
            for order in orders:
                if left <= 0:
                    break
                take = min(left, short[order.id].get(part_id, 0))
                if take > 0:
                    short[order.id][part_id] -= take
                    left -= take
                    if order not in served:
                        served.append(order)
    return result


def serve_family(
    products: list[Product],
    pool: planner.Pool,
    orders: list[ProductOrder],
    jobs: list[planner.Pieces],
    pins: list[int | None] | None = None,
    reserved: dict[int, planner.Pool] | None = None,
    held: list[dict[int, dict[int, int]]] | None = None,
) -> list[list[ProductOrder]]:
    """``serve_in_order`` for products planned together: each product's orders take its own parts' pieces.

    ``orders`` are all of theirs, in the order they share the stock; each job's
    orders come in that order.
    """
    if len(products) == 1:
        return serve_in_order(part_specs(products[0]), pool, orders, jobs, pins, reserved, held)
    result: list[list[ProductOrder]] = [[] for _ in jobs]
    for product in products:
        specs = part_specs(product)
        ids = {p.id for p in specs}
        mine = [o for o in orders if o.product_id == product.id]
        served = serve_in_order(
            specs, pool, mine, [tuple(p for p in pieces if p[0] in ids) for pieces in jobs], pins, reserved, held
        )
        for entry, more in zip(result, served, strict=True):
            entry.extend(more)
    rank = {o.id: i for i, o in enumerate(orders)}
    return [sorted(entry, key=lambda o: rank[o.id]) for entry in result]


def earliest_due(orders: list[ProductOrder]) -> datetime | None:
    """The soonest due date among orders (aware); None when none has one."""
    dues = [due for due in (_aware(o.due_date) for o in orders) if due is not None]
    return min(dues) if dues else None


def earliest_due_tags(tags: list[OrderTag]) -> datetime | None:
    dues = [due for due in (_aware(t.due) for t in tags) if due is not None]
    return min(dues) if dues else None


async def order_tags(db: AsyncSession) -> tuple[dict[int, JobOrders], dict[int, JobOrders]]:
    """Which open orders each waiting or printing job prints for: by queue job, and by printer printing.

    The pieces in stock go to the orders first (as when orders close), then
    the jobs' pieces in the order they print (the one printing, then the
    queue), each to the orders still short of that part, soonest due first.
    One plate may print for several orders; a job printing only for stock is
    ``for_stock``. A job that does not count (``ProductJob.counted``) has no
    entry. One made for a stock order is ``for_stock`` and names it.
    """
    active = list((await db.execute(select(ProductJob).where(ProductJob.status.in_(JOB_ACTIVE)))).scalars())
    by_item: dict[int, JobOrders] = {}
    by_printer: dict[int, JobOrders] = {}
    stock_ids = {job.stock_order_id for job in active if job.stock_order_id is not None}
    if stock_ids:
        names = dict(
            (await db.execute(select(StockOrder.id, StockOrder.name).where(StockOrder.id.in_(stock_ids)))).all()
        )
        for job in active:
            if job.stock_order_id is None:
                continue
            entry = JobOrders(
                for_stock=True, stock_order_id=job.stock_order_id, stock_name=names.get(job.stock_order_id)
            )
            if job.queue_item_id is not None:
                by_item[job.queue_item_id] = entry
            if job.status == "printing" and job.printer_id is not None:
                by_printer[job.printer_id] = entry
    jobs = [job for job in active if job.stock_order_id is None]
    if not jobs:
        return by_item, by_printer
    item_ids = [j.queue_item_id for j in jobs if j.queue_item_id is not None]
    positions = {}
    if item_ids:
        rows = await db.execute(
            select(PrintQueueItem.id, PrintQueueItem.position).where(PrintQueueItem.id.in_(item_ids))
        )
        positions = dict(rows.all())
    # A job of a shared plate prints for several products: its orders are theirs together.
    printing_for = await job_products(db, jobs)
    for product_id in sorted({pid for pids in printing_for.values() for pid in pids}):
        product = await load_product(db, product_id)
        orders = await open_orders(db, product_id)
        if product is None:
            continue
        specs = part_specs(product)
        part_ids = {p.id for p in specs}
        tags = await _order_tag_lookup(db, orders)
        # A job that does not count prints for nothing the plan knows of: no label.
        own = sorted(
            (j for j in jobs if product_id in printing_for[j.id] and j.counted is not False),
            key=lambda j: (j.status != "printing", positions.get(j.queue_item_id or -1, 10**9), j.id),
        )
        serving = serve_in_order(
            specs,
            await order_pool(db, product),
            orders,
            [job_pieces(job, part_ids) for job in own],
            [job.for_order_id for job in own],
            await stock_reservations(db, orders),
            kept_by_job(own, orders),
        )
        for job, served_orders in zip(own, serving, strict=True):
            served = [tags[order.id] for order in served_orders]
            if job.queue_item_id is not None:
                entry = by_item.setdefault(job.queue_item_id, JobOrders())
                entry.orders.extend(t for t in served if t not in entry.orders)
                entry.for_stock = not entry.orders
            if job.status == "printing" and job.printer_id is not None:
                printing = by_printer.setdefault(job.printer_id, JobOrders())
                printing.orders.extend(t for t in served if t not in printing.orders)
                printing.for_stock = not printing.orders
    return by_item, by_printer


# --- checking finished pieces -------------------------------------------------------

# A finished job waits this long on the list to be checked; after it, its
# pieces simply count as good (they do from the start, until someone says no).
QC_WINDOW = timedelta(days=7)


async def jobs_to_check(
    db: AsyncSession, printer_id: int | None = None, *, checked: bool = False, on_plate: bool = False
) -> list[ProductJob]:
    """Finished jobs nobody has checked yet (of the last ``QC_WINDOW``), newest first.

    ``checked``: the ones checked in that time instead, last checked first.
    ``on_plate`` (with a printer): only the job on its plate now -- the newest,
    finished after the plate was last cleared -- so the question at plate
    clear never answers for prints set aside earlier.
    """
    from backend.app.models.plate_clears import PlateClear

    since = datetime.now(timezone.utc).replace(tzinfo=None) - QC_WINDOW
    if checked:
        query = select(ProductJob).where(
            ProductJob.status == "done", ProductJob.checked_at.is_not(None), ProductJob.checked_at >= since
        )
        order = (ProductJob.checked_at.desc(), ProductJob.id.desc())
    else:
        query = select(ProductJob).where(
            ProductJob.status == "done",
            ProductJob.checked_at.is_(None),
            ProductJob.finished_at.is_not(None),
            ProductJob.finished_at >= since,
        )
        order = (ProductJob.finished_at.desc(), ProductJob.id.desc())
    if printer_id is not None:
        query = query.where(ProductJob.printer_id == printer_id)
        if on_plate and not checked:
            cleared = await db.scalar(
                select(func.max(PlateClear.cleared_at)).where(
                    PlateClear.printer_id == printer_id, PlateClear.cleared_at.is_not(None)
                )
            )
            if cleared is not None:
                query = query.where(ProductJob.finished_at > cleared)
            query = query.limit(1)
    return list((await db.execute(query.order_by(*order))).scalars())


async def reopen_short_orders(db: AsyncSession, product: Product, pool: planner.Pool) -> list[ProductOrder]:
    """Reopen done orders whose pieces turned out bad afterwards (stock below zero), newest first.

    A box closed the moment its last plate finished, then a piece of it was
    found bad at the check: the order is open again and its pieces go back to
    stock, so the planner prints what is missing. Not an order from Base that
    is packed already: it is gone, nothing is printed for it again.
    """
    from backend.app.services.base_sync import packed_product_orders

    def short() -> set[tuple[int, int]]:
        return {(part_id, r) for part_id, by in pool.items() for r, n in by.items() if n < 0}

    missing = short()
    if not missing:
        return []
    rows = list(
        (
            await db.execute(
                select(ProductOrder)
                .where(ProductOrder.product_id == product.id, ProductOrder.status == "done")
                .order_by(ProductOrder.completed_at.desc().nulls_last(), ProductOrder.id.desc())
            )
        ).scalars()
    )
    packed = await packed_product_orders(db, rows)
    reopened = []
    for order in rows:
        if not missing:
            break
        if order.id in packed:
            continue
        taken = []
        for part_key, by_printer in (order.consumed or {}).items():
            for printer_key, n in (by_printer or {}).items():
                try:
                    taken.append((int(part_key), int(printer_key), int(n)))
                except (TypeError, ValueError):
                    continue
        if not any((part_id, r) in missing for part_id, r, _ in taken):
            continue
        order.status = "open"
        order.completed_at = None
        order.consumed = None
        for part_id, r, n in taken:
            planner.pool_add(pool, r, ((part_id, n),))
        reopened.append(order)
        missing = short()
    if reopened:
        await db.flush()
    return reopened


async def _job_run(db: AsyncSession, job: ProductJob):
    """The print run (print log entry) of a finished job, when it can be told apart from others."""
    from backend.app.models.print_log import PrintLogEntry

    if job.archive_id is None:
        return None
    if job.queue_item_id is not None:
        run = await db.scalar(
            select(PrintLogEntry)
            .where(PrintLogEntry.archive_id == job.archive_id, PrintLogEntry.queue_item_id == job.queue_item_id)
            .order_by(PrintLogEntry.id.desc())
            .limit(1)
        )
        if run is not None:
            return run
    if job.printer_id is None or job.finished_at is None:
        return None
    candidates = (
        await db.execute(
            select(PrintLogEntry).where(
                PrintLogEntry.archive_id == job.archive_id,
                PrintLogEntry.printer_id == job.printer_id,
                PrintLogEntry.completed_at.is_not(None),
            )
        )
    ).scalars()
    near = [
        r
        for r in candidates
        if r.completed_at is not None and abs((r.completed_at - job.finished_at).total_seconds()) <= 600
    ]
    return near[0] if len(near) == 1 else None


async def record_check_verdict(db: AsyncSession, job: ProductJob, source: str | None) -> None:
    """The check as the print's verdict in the archive (good, or reject when every piece was bad).

    Upstream's "ask for the outcome" is off for the planner's jobs, so this is
    the one question; its answer still reaches the archive's statistics. A
    None ``source`` clears it (the check was taken back). Only a run that can
    be told apart is written; a verdict problem never stops the check.
    """
    from backend.app.models.archive import PrintArchive
    from backend.app.services import print_confirmation

    try:
        run = await _job_run(db, job)
        archive = await db.get(PrintArchive, job.archive_id) if job.archive_id is not None else None
        if archive is None or run is None:
            return
        verdict = None
        if source is not None:
            printed = dict(job_pieces(job, {int(k) for k in (job.pieces or {}) if str(k).isdigit()}))
            bad = rejected_pieces(job)
            all_bad = bool(printed) and all(bad.get(part_id, 0) >= n for part_id, n in printed.items())
            verdict = "reject" if all_bad else "good"
        await print_confirmation.record_verdict(db, archive, verdict, source=source, run=run)
    except Exception:
        logger.exception("[PRODUCTS] Could not record the check of job %s in the archive", job.id)


async def uncheck_job(db: AsyncSession, job: ProductJob) -> bool:
    """Take a check back: the job waits to be checked again. Returns whether a plan may change.

    It had bad pieces, or a reprint queued from the check that had not started
    (it leaves the queue). The caller replans (when so) and commits.
    """
    had_bad = bool(rejected_pieces(job))
    job.checked_at = None
    job.rejected = None
    await record_check_verdict(db, job, None)
    await db.flush()
    # A plate queued again from that check has no reason to print any more.
    removed = await remove_waiting_reprints(db, job)
    return had_bad or bool(removed)


async def check_job(
    db: AsyncSession, job: ProductJob, rejected: dict[int, int], *, source: str = "dialog"
) -> list[ProductOrder]:
    """Record that a finished job was checked and which pieces were bad; returns the orders reopened.

    Checking again replaces the earlier answer. The caller replans and commits.
    """
    if job.status != "done":
        raise ValueError("Only a finished job can be checked")
    products = [p for pid in (await job_products(db, [job]))[job.id] if (p := await load_product(db, pid)) is not None]
    if not products:
        raise ValueError("The job's product is gone")
    printed = dict(job_pieces(job, {part.id for product in products for part in product.parts}))
    bad = {}
    for part_id, n in rejected.items():
        if part_id not in printed:
            raise ValueError(f"The job printed no pieces of part {part_id}")
        if n > 0:
            bad[part_id] = min(n, printed[part_id])
    job.checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    job.rejected = {str(part_id): n for part_id, n in bad.items()} or None
    await record_check_verdict(db, job, source)
    await db.flush()
    reopened = []
    for product in products:
        # Below zero where a bad piece leaves the shelf holding more than the stock:
        # a done order gives the piece up first, the shelf keeps what it holds.
        reopened += await reopen_short_orders(db, product, (await stock_split(db, product)).raw)
        await settle_shelf(db, product)
    if job.stock_order_id is not None and bad:
        # Printed for stock: no customer waits for the piece, the stock order prints it again.
        from backend.app.services import stock_orders

        await stock_orders.reopen_if_short(db, job.stock_order_id)
    return reopened


# --- printing a checked plate again ---------------------------------------------

# What a reprint takes from the queue job that printed the plate: where it went
# and how it printed, not its place in the queue, its state or how it ran.
REPRINT_FIELDS = (
    "printer_id",
    "target_model",
    "target_location",
    "required_filament_types",
    "archive_id",
    "library_file_id",
    "plate_id",
    "cost_center_id",
    "project_id",
    "print_time_seconds",
    "estimated_cost",
    "ams_mapping",
    "filament_overrides",
    "nozzle_mapping",
    "nozzle_rack_choice",
    "auto_off_after",
    "gcode_injection",
    "bed_levelling",
    "flow_cali",
    "vibration_cali",
    "layer_inspect",
    "timelapse",
    "use_ams",
    "nozzle_offset_cali",
    "confirm_outcome",
    "preheat_override",
    "preheat_chamber_target_override",
)


async def reprints_of(db: AsyncSession, job_ids: list[int]) -> dict[int, ProductJob]:
    """Job id -> the newest job queued from its check to print it again (for the ones that have one)."""
    if not job_ids:
        return {}
    rows = (
        await db.execute(select(ProductJob).where(ProductJob.reprint_of_id.in_(job_ids)).order_by(ProductJob.id))
    ).scalars()
    return {job.reprint_of_id: job for job in rows if job.reprint_of_id is not None}


async def live_reprint(db: AsyncSession, job: ProductJob) -> ProductJob | None:
    """The reprint of ``job`` still waiting or printing, if any."""
    reprint = (await reprints_of(db, [job.id])).get(job.id)
    return reprint if reprint is not None and reprint.status in JOB_ACTIVE else None


async def remove_waiting_reprints(db: AsyncSession, job: ProductJob) -> int:
    """Take the reprints of ``job`` that have not started out of the queue; returns how many."""
    rows = (
        await db.execute(select(ProductJob).where(ProductJob.reprint_of_id == job.id, ProductJob.status == "planned"))
    ).scalars()
    return await _remove_waiting_jobs(db, list(rows))


async def reprint_job(
    db: AsyncSession, job: ProductJob, *, asap: bool, actor_id: int | None, manual_start: bool
) -> ProductJob:
    """Queue a finished job's plate again, first in the queue (``asap``) or last; returns the new job.

    For pieces found bad that no order brings back (a plate printed by hand).
    It goes where the queue job that printed it went (that printer, or any of
    the model), with its slots and print options; when that queue job is gone,
    to the printer that printed it. The new job counts as queued by hand, so
    plans keep it, and its pieces count when the job's did. The caller
    replans and commits.
    """
    from backend.app.api.routes.library_variants import normalize_model_name
    from backend.app.api.routes.print_queue import library_file_disk_path, printed_plate_of_multi_plate_file
    from backend.app.services.print_defaults import default_print_options
    from backend.app.services.queue_position import lock_queue_positions

    if job.status != "done":
        raise ValueError("Only a finished job can be printed again")
    plate = await load_plate(db, job.product_plate_id)
    if plate is None or not plate_usable(plate):
        raise ValueError("The job's plate is gone")
    # All of a shared plate's pieces, whichever product they are for.
    pieces = plate_pieces(plate, set(await part_owners(db, [p.part_id for p in plate.pieces])))
    if not pieces:
        raise ValueError("The job's plate prints no pieces")

    original = await db.get(PrintQueueItem, job.queue_item_id) if job.queue_item_id is not None else None
    if original is not None and (not _same_item(job, original) or not original.library_file_id):
        original = None
    if original is not None:
        fields = {name: getattr(original, name) for name in REPRINT_FIELDS}
        # The plate's file, as the planner prints it, not the archive of that run.
        fields["archive_id"] = None
        if original.target_model:
            # It went to any printer of the model: so does this one. The slots
            # were the ones of the printer that took it.
            fields.update(printer_id=None, ams_mapping=None, nozzle_mapping=None)
    else:
        library_file = plate.library_file
        target_model = None if job.printer_id is not None else normalize_model_name(plate_model(library_file))
        if job.printer_id is None and not target_model:
            raise ValueError("No printer to print the plate on")
        fields = {
            "printer_id": job.printer_id,
            "target_model": target_model,
            "library_file_id": library_file.id,
            "plate_id": plate.plate_id or printed_plate_of_multi_plate_file(library_file_disk_path(library_file)),
            "print_time_seconds": plate_duration(plate),
            **(await default_print_options(db)),
        }

    await lock_queue_positions(db)
    pending = list((await db.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
    if asap and pending:
        position = min(item.position or 0 for item in pending)
        for other in pending:
            if (other.position or 0) >= position:
                other.position = (other.position or 0) + 1
    else:
        position = max((item.position or 0 for item in pending), default=0) + 1
    item = PrintQueueItem(
        **fields,
        position=position,
        status="pending",
        manual_start=manual_start,
        created_by_id=actor_id,
    )
    db.add(item)
    await db.flush()
    await db.refresh(item, ["created_at"])
    reprint = ProductJob(
        product_id=plate.product_id,
        product_plate_id=plate.id,
        queue_item_id=item.id,
        item_created_at=item.created_at,
        printer_id=item.printer_id,
        planned_printer_id=item.printer_id,
        pinned=item.printer_id is not None,
        by_hand=True,
        counted=job.counted is not False,
        status="planned",
        pieces={str(part_id): n for part_id, n in pieces},
        reprint_of_id=job.id,
        # Printed again for the order the job was assigned to, or for stock as the job was.
        for_order_id=job.for_order_id,
        stock_order_id=job.stock_order_id,
    )
    db.add(reprint)
    await db.flush()
    await link_job_products(db, [reprint])
    await db.flush()
    logger.info("[PRODUCTS] Job %s printed again as queue job %s (%s)", job.id, item.id, "first" if asap else "last")
    return reprint


async def refresh_product(db: AsyncSession, product: Product) -> tuple[planner.Pool, list[ProductJob]]:
    """Follow the queue and close finished orders; returns the open orders' stock and the jobs that just failed.

    A job of a plate shared with other products may have finished their orders too.
    """
    await link_hand_jobs(db, product=product)
    jobs = await active_jobs(db, product.id, stock=None)
    failed = await sync_jobs(db, jobs)
    await db.flush()
    pool = await order_pool(db, product)
    await complete_ready_orders(db, product, pool)
    others = {pid for pids in (await job_products(db, jobs)).values() for pid in pids} - {product.id}
    for other_id in sorted(others):
        other = await load_product(db, other_id)
        if other is not None:
            await complete_ready_orders(db, other, await order_pool(db, other))
    return pool, failed


# --- planning -------------------------------------------------------------------


@dataclass
class PlanOutcome:
    plan: planner.Plan | None
    # Queue jobs made by this plan, in start order.
    item_ids: list[int] = field(default_factory=list)
    # Waiting jobs the plan kept as they were (same plate, same printer).
    kept: int = 0
    # Waiting jobs it took out of the queue.
    replaced: int = 0
    # Waiting jobs queued or moved by hand that it kept as they are.
    held: int = 0
    # Plates it could not use: (plate id, why).
    skipped_plates: list[tuple[int, str]] = field(default_factory=list)


def _plate_label(plates_by_id: dict[int, ProductPlate], plate_id: int) -> str:
    """A plate as the log and the decision trace name it: its id and file."""
    plate = plates_by_id.get(plate_id)
    return plate_label(plate) if plate is not None else str(plate_id)


def plate_label(plate: ProductPlate) -> str:
    """A plate as the log and the decision trace name it: its id and file."""
    filename = plate.library_file.filename if plate.library_file is not None else ""
    return f"{plate.id}:{filename}" if filename else str(plate.id)


def _log_plan(
    family: tuple[int, ...],
    result: planner.Plan,
    planned: list[planner.PlannedPlate],
    plates_by_id: dict[int, ProductPlate],
    skipped: list[tuple[int, str]],
) -> None:
    """One line on what the planner chose and what the other ways of packing would have cost.

    The answer to "why did it split this product over three plates": the
    packings are compared by the same cost (minutes until each order can be
    picked up, lateness, a cost per plate), see services/product_planner.
    """

    def name(plate_id: int) -> str:
        plate = plates_by_id.get(plate_id)
        filename = plate.library_file.filename if plate is not None and plate.library_file is not None else ""
        return f"{plate_id}:{filename}" if filename else str(plate_id)

    def notes(p: planner.PlannedPlate) -> str:
        text = " pinned" if p.pinned else ""
        if p.swap:
            text += f" spool {p.swap}"
        if p.preferred is not None:
            text += f" prefers {p.preferred}"
            if p.overruled:
                text += f" ({p.overruled}" + (f" {p.overruled_by_s // 60} min" if p.overruled_by_s else "") + ")"
        return text

    plates = ", ".join(
        f"{name(p.option.id)}@{p.printer_id} {p.start:%d %H:%M}-{p.end:%H:%M}{notes(p)}" for p in planned
    )
    others = ", ".join(f"{packing} {cost / 60:.0f}" for packing, cost in sorted(result.alternatives.items()))
    logger.info(
        "[PRODUCTS] Planned product %s: %s plan, cost %.0f min (by packing: %s); plates: %s%s%s",
        family[0] if len(family) == 1 else "s " + ", ".join(map(str, family)) + " together",
        result.packing,
        result.cost / 60,
        others or "-",
        plates or "none",
        f"; short {result.short}" if result.short else "",
        f"; skipped plates {skipped}" if skipped else "",
    )


def plate_source(plate: ProductPlate) -> tuple[Path, int | None]:
    """The plate's file on disk and the plate in it a print takes."""
    from backend.app.api.routes.print_queue import library_file_disk_path, printed_plate_of_multi_plate_file

    path = library_file_disk_path(plate.library_file)
    return path, plate.plate_id or printed_plate_of_multi_plate_file(path)


async def plate_printers(
    db: AsyncSession, plates: list[ProductPlate], printer_ids: list[int]
) -> dict[int, frozenset[int] | None]:
    """Plate id -> the printers of ``printer_ids`` its file's printer tags let it go on; None for any."""
    return {plate_id: allowed for plate_id, (allowed, _) in (await plate_tag_routing(db, plates, printer_ids)).items()}


async def plate_tag_routing(
    db: AsyncSession, plates: list[ProductPlate], printer_ids: list[int]
) -> dict[int, tuple[frozenset[int] | None, frozenset[int]]]:
    """Plate id -> (the printers of ``printer_ids`` its file's printer tags let it go
    on, None for any; the printers among them its tags give priority, as the
    queue does: services/printer_tags)."""
    from backend.app.services.printer_tags import NO_TAGS, preferred_printers, read_printer_tags, soft_tags

    tags = await read_printer_tags(db)
    used_tags = frozenset().union(*(t.tag_ids for t in tags.values())) if tags else frozenset()
    soft = soft_tags(tags)
    file_tags = await _file_tag_ids(db, {plate.library_file_id for plate in plates})
    exclusive = any(t.exclusive and t.tag_ids for t in tags.values())
    candidates = frozenset(printer_ids)
    result: dict[int, tuple[frozenset[int] | None, frozenset[int]]] = {}
    for plate in plates:
        wanted = file_tags.get(plate.library_file_id, frozenset()) & used_tags
        allowed = (
            frozenset(pid for pid in printer_ids if tags.get(pid, NO_TAGS).accepts(wanted, soft))
            if wanted or exclusive
            else None
        )
        result[plate.id] = (allowed, preferred_printers(tags, wanted, soft) & candidates)
    return result


@dataclass
class FilamentInputs:
    # plate id -> printer id -> what the plate takes there
    use: dict[int, dict[int, tuple[planner.FilamentUse, ...]]] = field(default_factory=dict)
    # printer id -> tray -> grams left after the queued work
    left: dict[int, dict[int, float]] = field(default_factory=dict)
    margin_pct: float = 0.0
    # printer id -> tray -> pool, for printers whose backup draws on a pool (product_filament)
    pools: dict[int, dict[int, str]] = field(default_factory=dict)


async def _filament_inputs(
    db: AsyncSession,
    inputs,
    placements: list,
    printers: list[planner.PlannerPrinter],
    options: list[planner.PlateOption],
    plates_by_id: dict[int, ProductPlate],
    settings: PlanSettings,
) -> FilamentInputs:
    """What each printer's spools hold once its queued work is done, and what each plate takes there.

    ``inputs`` is the queue forecast's inputs and ``placements`` the queue
    without this product's waiting jobs, as the plan lays it out
    (services/product_filament.py). Never fails a plan: without it the
    planner simply checks no filament.
    """
    from backend.app.services.slot_spools import load_check_settings

    try:
        spools = await product_filament.load_spools(db, [p.id for p in printers])
        if not spools:
            return FilamentInputs()
        check = await load_check_settings(db)
        left = {pid: dict(s.left) for pid, s in spools.items()}
        running = (
            await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.status == "printing", PrintQueueItem.printer_id.in_(list(spools)))
                .options(selectinload(PrintQueueItem.archive), selectinload(PrintQueueItem.library_file))
            )
        ).scalars()
        for item in running:
            if item.printer_id is None:  # never: the query picks them by printer
                continue
            product_filament.take(
                left[item.printer_id],
                product_filament.item_uses(item, item.printer_id, spools[item.printer_id]),
                spools[item.printer_id].pools,
            )
        pending = {item.id: item for item in inputs.pending}
        for placement in sorted(placements, key=lambda p: p.start):
            item = pending.get(placement.item_id)
            if item is not None and placement.printer_id in spools:
                product_filament.take(
                    left[placement.printer_id],
                    product_filament.item_uses(item, placement.printer_id, spools[placement.printer_id]),
                    spools[placement.printer_id].pools,
                )
        use: dict[int, dict[int, tuple[planner.FilamentUse, ...]]] = {}
        for option in options:
            reqs = product_filament.requirements(*plate_source(plates_by_id[option.id]))
            if not reqs:
                continue
            for printer in printers:
                if printer.id in spools and option.runs_on(printer):
                    found = product_filament.match(reqs, spools[printer.id], force=settings.force_color)
                    if found:
                        use.setdefault(option.id, {})[printer.id] = found
        pools = {pid: dict(s.pools) for pid, s in spools.items() if s.pools}
        return FilamentInputs(use=use, left=left, margin_pct=check.margin_pct, pools=pools)
    except Exception as e:  # the plan goes on without filament rather than not at all
        logger.warning("[PRODUCTS] Could not weigh the filament for a plan: %s", e)
        return FilamentInputs()


async def _file_tag_ids(db: AsyncSession, file_ids: set[int]) -> dict[int, frozenset[int]]:
    if not file_ids:
        return {}
    rows = await db.execute(
        select(LibraryFileTag.file_id, LibraryFileTag.tag_id).where(LibraryFileTag.file_id.in_(file_ids))
    )
    tags: dict[int, set[int]] = {}
    for file_id, tag_id in rows.all():
        tags.setdefault(file_id, set()).add(tag_id)
    return {file_id: frozenset(ids) for file_id, ids in tags.items()}


async def waiting_jobs(db: AsyncSession, jobs: list[ProductJob]) -> list[ProductJob]:
    """The planner's jobs still waiting in the queue and not being sent."""
    planned = [j for j in jobs if j.status == "planned" and j.queue_item_id is not None]
    if not planned:
        return []
    waiting = set(
        (
            await db.execute(
                select(PrintQueueItem.id).where(
                    PrintQueueItem.id.in_([j.queue_item_id for j in planned]),
                    PrintQueueItem.status == "pending",
                    PrintQueueItem.dispatching_at.is_(None),
                )
            )
        ).scalars()
    )
    return [j for j in planned if j.queue_item_id in waiting]


async def _remove_waiting_jobs(db: AsyncSession, jobs: list[ProductJob]) -> int:
    """Delete the planner's queue jobs that have not started; their rows go too."""
    planned = [j for j in jobs if j.status == "planned" and j.queue_item_id is not None]
    if not planned:
        return 0
    ids = [j.queue_item_id for j in planned]
    # Only what is still waiting and not being sent: the scheduler may have
    # claimed one since the jobs were read.
    deletable = set(
        (
            await db.execute(
                select(PrintQueueItem.id).where(
                    PrintQueueItem.id.in_(ids),
                    PrintQueueItem.status == "pending",
                    PrintQueueItem.dispatching_at.is_(None),
                )
            )
        ).scalars()
    )
    if deletable:
        await db.execute(
            delete(PrintQueueItem).where(
                PrintQueueItem.id.in_(deletable),
                PrintQueueItem.status == "pending",
                PrintQueueItem.dispatching_at.is_(None),
            )
        )
    removed = 0
    for job in planned:
        if job.queue_item_id in deletable:
            await db.delete(job)
            removed += 1
    await db.flush()
    return removed


async def link_hand_jobs(
    db: AsyncSession, *, product: Product | None = None, item_ids: list[int] | None = None
) -> list[ProductJob]:
    """Link queue jobs someone queued by hand that print a product plate's file, so their pieces count.

    A plate's file printed from the library, the history or a printer card is
    an ordinary queue job: without this its pieces would not reach the stock,
    its orders would not close, and the next plan would print them again. A
    job is linked when exactly one product plate is its file and plate (from
    the job, or the archive it reprints). With ``product`` its plates' waiting
    and printing jobs are looked at; with ``item_ids`` those queue jobs, in any
    state (one that just finished). Its pieces count only when the settings
    say plates printed by hand count (``ProductJob.counted``). The caller
    commits.
    """
    if product is not None:
        plates = [plate for plate in await all_plates(db, product) if plate_usable(plate)]
    else:
        plates = list((await db.execute(select(ProductPlate).options(selectinload(ProductPlate.pieces)))).scalars())
    by_file: dict[int, list[ProductPlate]] = {}
    for plate in plates:
        by_file.setdefault(plate.library_file_id, []).append(plate)
    if not by_file or (item_ids is not None and not item_ids):
        return []
    query = select(PrintQueueItem, PrintArchive.library_file_id, PrintArchive.plate_id).outerjoin(
        PrintArchive, PrintArchive.id == PrintQueueItem.archive_id
    )
    if item_ids is not None:
        query = query.where(PrintQueueItem.id.in_(item_ids))
    else:
        files = list(by_file)
        query = query.where(
            PrintQueueItem.status.in_(("pending", "printing")),
            or_(PrintQueueItem.library_file_id.in_(files), PrintArchive.library_file_id.in_(files)),
        )
    rows = (await db.execute(query)).all()
    if not rows:
        return []
    known = (
        await db.execute(
            select(ProductJob.queue_item_id, ProductJob.item_created_at).where(
                ProductJob.queue_item_id.in_([item.id for item, _, _ in rows])
            )
        )
    ).all()
    linked: list[ProductJob] = []
    counts: bool | None = None
    for item, archive_file, archive_plate in rows:
        if any(
            item_id == item.id and _same_item(ProductJob(item_created_at=created), item) for item_id, created in known
        ):
            continue
        file_id = item.library_file_id or archive_file
        if file_id is None:
            continue
        plate_no = item.plate_id or archive_plate
        matches = [p for p in by_file.get(file_id, []) if p.plate_id is None or p.plate_id == plate_no]
        if len(matches) != 1:
            continue
        plate = matches[0]
        pieces: list[ProductPlatePart] = [piece for piece in plate.pieces if piece.pieces > 0]
        if not pieces:
            continue
        if counts is None:
            counts = (await read_plan_settings(db)).hand_prints_count
        job = ProductJob(
            product_id=plate.product_id,
            product_plate_id=plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=item.printer_id,
            planned_printer_id=item.printer_id,
            pinned=item.printer_id is not None,
            by_hand=True,
            counted=counts,
            status="printing" if item.status == "printing" else "planned",
            pieces={str(piece.part_id): piece.pieces for piece in pieces},
        )
        db.add(job)
        linked.append(job)
    if linked:
        await db.flush()
        await link_job_products(db, linked)
        await db.flush()
        logger.info(
            "[PRODUCTS] Linked queue jobs %s queued by hand to product plates", [j.queue_item_id for j in linked]
        )
    return linked


async def _placed_on(db: AsyncSession, jobs: list[ProductJob], items: dict[int, PrintQueueItem]) -> dict[int, int]:
    """Job id -> the printer a waiting job is on now: pinned to, else held for on the timeline, else the plan's."""
    from backend.app.models.queue_reservations import QueueReservation

    reserved: dict[int, int] = {}
    ids = [j.queue_item_id for j in jobs if j.queue_item_id is not None]
    if ids:
        rows = (await db.execute(select(QueueReservation).where(QueueReservation.queue_item_id.in_(ids)))).scalars()
        for row in rows:
            # A hold the user released stays only so the planner does not hold the job again: no hold.
            if row.source == "released":
                continue
            item = items.get(row.queue_item_id)
            if item is not None and _same_item(ProductJob(item_created_at=row.item_created_at), item):
                reserved[row.queue_item_id] = row.printer_id
    result = {}
    for job in jobs:
        item = items.get(job.queue_item_id or -1)
        planned = job.planned_printer_id if job.planned_printer_id is not None else job.printer_id
        if item is not None and item.printer_id is not None:
            result[job.id] = item.printer_id
        elif job.queue_item_id in reserved:
            result[job.id] = reserved[job.queue_item_id]
        elif planned is not None:
            result[job.id] = planned
    return result


async def placed_by_hand(db: AsyncSession, jobs: list[ProductJob]) -> tuple[dict[int, int], set[int]]:
    """For the waiting ones of ``jobs``: job id -> the printer it is on now, and the ids moved by hand."""
    waiting = await waiting_jobs(db, jobs)
    if not waiting:
        return {}, set()
    items = {
        item.id: item
        for item in (
            await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_([j.queue_item_id for j in waiting])))
        ).scalars()
    }
    placed_on = await _placed_on(db, waiting, items)
    return placed_on, {j.id for j in waiting if _moved_by_hand(j, placed_on.get(j.id))}


def _moved_by_hand(job: ProductJob, placed_on: int | None) -> bool:
    planned = job.planned_printer_id if job.planned_printer_id is not None else job.printer_id
    return placed_on is not None and planned is not None and placed_on != planned


def _kept_by_hand(job: ProductJob, placed_on: int | None) -> bool:
    """A waiting job of the planner's the plans keep as the user left it: moved to
    another printer, split off a bigger plate (services/plate_split.py), or
    assigned to an order (``ProductJob.for_order_id``)."""
    return bool(job.split_by_hand) or job.for_order_id is not None or _moved_by_hand(job, placed_on)


async def _misfit_moves(db: AsyncSession, jobs: list[ProductJob], items: dict[int, PrintQueueItem]) -> set[int]:
    """The ids of ``jobs`` pinned to a printer their file was not sliced for (fork, printer_model_guard)."""
    from backend.app.services.printer_model_guard import queue_job_refusal_async

    misfits = set()
    for job in jobs:
        item = items.get(job.queue_item_id or -1)
        if item is None or item.printer_id is None:
            continue
        refusal = await queue_job_refusal_async(
            db, printer_id=item.printer_id, archive_id=item.archive_id, library_file_id=item.library_file_id
        )
        if refusal:
            logger.warning("[PRODUCTS] Job %s (queue job %s) planned again: %s", job.id, item.id, refusal)
            misfits.add(job.id)
    return misfits


async def new_plate_item(
    db: AsyncSession,
    plate: ProductPlate,
    *,
    printer_id: int,
    pinned: bool,
    duration_s: int,
    position: int,
    manual_start: bool,
    waits: bool,
    actor_id: int | None,
    defaults: DefaultPrintOptions,
    force_color: bool,
    printer_models: dict[int, str | None],
    filament_types: dict[tuple[int, int | None], list[str]] | None = None,
) -> PrintQueueItem:
    """A queue job printing ``plate`` on ``printer_id``, added and flushed: pinned to the printer,
    else for any printer of its model (the caller reserves it).

    ``duration_s`` is the time the plan counts for it; ``waits``: it prints for an
    order whose Print is not confirmed yet (services/print_confirm). The
    before_flush model guard refuses a pinned job whose file was not sliced for
    the printer's model (services/printer_model_guard). ``filament_types``
    caches the file's filament types between calls.
    """
    from backend.app.api.routes.library_variants import normalize_model_name
    from backend.app.api.routes.print_queue import _extract_filament_types_from_3mf
    from backend.app.services.print_cost_estimate import estimate_queue_source_cost

    library_file = plate.library_file
    path, plate_id = plate_source(plate)
    target_model = None if pinned else normalize_model_name(printer_models.get(printer_id))
    required_types = None
    if target_model:
        cache = filament_types if filament_types is not None else {}
        key = (library_file.id, plate_id)
        if key not in cache:
            cache[key] = _extract_filament_types_from_3mf(path, plate_id) if path.exists() else []
        if cache[key]:
            required_types = json.dumps(cache[key])
    try:
        cost = await estimate_queue_source_cost(db, library_file=library_file, plate_id=plate_id, printer_id=printer_id)
    except Exception:  # an estimate is a nicety; never block the plan on it
        cost = None
    # Asks for the file's colours: the plan counted on them, so the
    # scheduler holds the job for them rather than print another colour.
    overrides = (
        product_filament.force_color_overrides(product_filament.requirements(path, plate_id)) if force_color else None
    )
    item = PrintQueueItem(
        printer_id=printer_id if pinned else None,
        target_model=target_model,
        required_filament_types=required_types,
        filament_overrides=overrides,
        library_file_id=library_file.id,
        plate_id=plate_id,
        print_time_seconds=duration_s,
        estimated_cost=cost,
        # Fork (services/print_confirm): it prints for an order whose Print is not confirmed yet.
        manual_start=manual_start or waits,
        waiting_reason=print_confirm.WAITING_REASON if waits else None,
        position=position,
        status="pending",
        created_by_id=actor_id,
        **defaults,
    )
    db.add(item)
    await db.flush()
    await db.refresh(item, ["created_at"])
    return item


def job_info(planned_plate: planner.PlannedPlate, estimates: dict[int, int]) -> dict:
    """What the plan worked out for a job (``ProductJob.plan_info``).

    With the slicer's estimate the plan started from: the queue job carries
    the learned time, and the plate's history needs to know which slicing a
    run was (plate_history.recorded_estimate).
    """
    info = product_filament.plan_info(planned_plate)
    estimate = estimates.get(planned_plate.option.id)
    if estimate is not None:
        info["estimate_s"] = estimate
    return info


async def _run_planner(inputs: planner.PlanInputs) -> planner.Plan:
    """The planner, in a worker thread: it takes seconds on a small computer,
    and MQTT and the print scheduler must not stand still meanwhile. The inputs
    are plain values (and the turnaround's functions); no database in there."""
    return await asyncio.to_thread(planner.plan, inputs)


async def replan(
    db: AsyncSession,
    product_id: int,
    *,
    actor_id: int | None,
    manual_start: bool = False,
    printer_ids: frozenset[int] | None = None,
    ignore_items: frozenset[int] = frozenset(),
    reposition: bool = False,
) -> PlanOutcome:
    """Plan the product's open orders again and put the plates in the queue.

    With its family: the products sharing plates with it are planned with it,
    as one plan (see "shared plates and families" above). Started jobs stay and count as coming. So do the waiting jobs that are the
    user's: one queued by hand (linked here first, see ``link_hand_jobs``), one
    moved by hand to another printer (pinned, or held for it on the timeline)
    and one split by hand off a bigger plate (``ProductJob.split_by_hand``); a
    moved or split one the orders no longer need leaves the queue. A
    waiting job the new plan has too (the same plate on the same printer) is
    kept where it is in the queue, with whatever was changed on it (filament
    mapping, options); the other waiting jobs leave the queue. New jobs go in
    before the first waiting job of another product due later than the orders
    they print for (after the plan's earlier plates), else at the end. A plate
    of a priority order goes before the waiting jobs of the products behind
    this one (a kept one is moved up there), and a plate of no priority order
    never before another product's job of one (see "priority orders" above).
    ``printer_ids`` limits the printers (the user's printer scope);
    ``manual_start`` makes new jobs wait for someone to press Start, so the
    plan has no printer start before someone is expected there.
    The lanes include the jobs held for filament someone has to load
    (``ForecastInputs.planning_jobs``). Each plate takes the time its
    history says it really prints, and counts its chance of failing
    (services/plate_history.py; the slicer's time and no risk with
    ``PlanSettings.learn_history`` off); its queue job carries that time,
    and ``plan_info["estimate_s"]`` the slicer's. The plan's holds on
    printers are the planner's (``SOURCE_PLAN``): they yield when the
    printer cannot take the job soon (services/queue_reservations.py).
    ``ignore_items`` are queue jobs left out of the lanes the plan is made on:
    the waiting jobs of products that go behind this one (see
    ``replan_pass``), so the plan is made for the hours its place in the
    queue gives it. The planner runs in a worker thread; when one of the
    waiting jobs it was planned around started meanwhile, the plan is made
    again from the state then (up to PLAN_TRIES times; after that the started
    jobs are left alone). ``reposition``: a waiting job the new plan has too
    keeps its queue job but goes where a new one would, not where it is (its
    order just stopped being priority, so its place up front is no longer its
    own). The caller commits.
    """
    for attempt in range(PLAN_TRIES):
        outcome = await _replan_once(
            db,
            product_id,
            actor_id=actor_id,
            manual_start=manual_start,
            printer_ids=printer_ids,
            ignore_items=ignore_items,
            reposition=reposition,
            last_try=attempt == PLAN_TRIES - 1,
        )
        if outcome is not None:
            return outcome
        logger.info("[PRODUCTS] Product %s: a waiting job started while it was planned, planning again", product_id)
    raise AssertionError("the last try always returns")


def kept_takers(
    specs: list[planner.PartSpec], orders: list[ProductOrder], arrivals: list[planner.Arrival], now: datetime
) -> frozenset[int]:
    """The orders that take what later orders have ("what an order has"): due, not ready by then
    with what they have, and ready sooner taking it. One at a time, in the orders' order, each
    tried with the ones before it taking already. ``arrivals`` mark what orders keep."""
    if not any(a.kept_for is not None for a in arrivals):
        return frozenset()
    ready = planner.ready_times(specs, needs_of(orders), arrivals, now)
    takers: set[int] = set()
    for order in orders:
        due = _aware(order.due_date)
        if order.priority or due is None:
            continue
        at = ready.get(order.id)
        if at is not None and at <= due:
            continue
        trial = planner.ready_times(specs, needs_of(orders, frozenset(takers | {order.id})), arrivals, now)
        sooner = trial.get(order.id)
        if sooner is not None and (at is None or sooner < at):
            takers.add(order.id)
            ready = trial
    return frozenset(takers)


async def _kept_arrivals(
    db: AsyncSession,
    pool: planner.Pool,
    orders: list[ProductOrder],
    printing: list[ProductJob],
    printer_free: dict[int, datetime],
    held_arrivals: list[planner.Arrival],
    plan: planner.Plan,
    now: datetime,
    part_ids: set[int],
) -> list[planner.Arrival]:
    """The stock, the prints under way, the jobs kept and a plan's plates as arrivals, what orders keep marked."""
    arrivals = kept_arrivals(pool, await kept_stock(db, orders), now)
    for job, kept in zip(printing, kept_by_job(printing, orders), strict=True):
        at = printer_free.get(job.printer_id or 0, now)
        arrivals += job_arrivals(at, piece_printer(job), counted_pieces(job, part_ids), kept)
    arrivals += held_arrivals
    arrivals += [planner.Arrival(p.ready, p.printer_id, p.option.pieces) for p in plan.plates]
    return arrivals


@dataclass
class Lanes:
    """The printers' queues a plan is made behind, from the queue forecast's inputs."""

    inputs: Any
    now: datetime
    ready_after: Callable[[datetime], datetime] | None
    placements: list
    # Printer id -> when its queue (less what was left out) is done and cleared.
    end: dict[int, datetime]
    # Printer id -> when it is done with what it prints now.
    printer_free: dict[int, datetime]

    def planner_printers(self, printer_ids: frozenset[int] | None, manual_start: bool) -> list[planner.PlannerPrinter]:
        """The printers to plan on: the ones that can take work now; when none can (all switched off
        for the night, no Auto On plug), every enabled one, so an order still gets planned."""
        usable = [p for p in self.inputs.printers if p.is_active and (printer_ids is None or p.id in printer_ids)]
        online = [p for p in usable if p.available]
        # New jobs that wait for someone to press Start start no sooner than
        # someone is expected there, as the forecast places them.
        starts_from = _aware(self.inputs.turnaround.someone_there()[0]) if manual_start else None
        return [
            planner.PlannerPrinter(
                p.id,
                model_key(p.model),
                max(self.end[p.id], starts_from) if starts_from is not None else self.end[p.id],
            )
            for p in (online or usable)
        ]


async def read_lanes(db: AsyncSession, settings: PlanSettings, *, leave_out: Iterable[int] = ()) -> Lanes:
    """The printers' queues as they are, without the queue jobs ``leave_out``.

    Jobs held for filament someone has to load are on them too: once it is
    loaded they print, and take their lane's time from then.
    """
    from backend.app.services.queue_forecast import load_forecast_inputs, place_jobs

    inputs = await load_forecast_inputs(db)
    now = inputs.now
    ready_after = inputs.ready_after
    left_out = set(leave_out)
    others = [job for job in inputs.planning_jobs(settings.swap_minutes * 60) if job.id not in left_out]
    placements, _ = place_jobs(others, inputs.printers, now, ready_after)
    lane_end = {p.id: max(_aware(p.free_at) or now, now) for p in inputs.printers}
    for placement in placements:
        end = ready_after(placement.end) if ready_after is not None else placement.end
        lane_end[placement.printer_id] = max(lane_end[placement.printer_id], end)
    printer_free = {p.id: max(_aware(p.free_at) or now, now) for p in inputs.printers}
    return Lanes(inputs, now, ready_after, placements, lane_end, printer_free)


@dataclass
class PlateOptions:
    """The plates a plan may use, with the time and risk their history gives them."""

    options: list[planner.PlateOption]
    plates_by_id: dict[int, ProductPlate]
    # (plate id, why): file_missing, no_pieces, no_model.
    skipped: list[tuple[int, str]]
    # Plate id -> the slicer's time.
    estimates: dict[int, int]


async def plate_options(
    db: AsyncSession,
    products: list[Product],
    printers: list[planner.PlannerPrinter],
    part_ids: set[int],
    settings: PlanSettings,
    now: datetime,
) -> PlateOptions:
    """Every usable plate of products planned together (a shared plate is held by one of them)."""
    from backend.app.services.plate_history import load_plate_history

    family_plates = [plate for product in products for plate in product.plates]
    tag_routing_by_plate = await plate_tag_routing(db, family_plates, [p.id for p in printers])
    usable_plates = [plate for plate in family_plates if plate_usable(plate)]
    # The slicer's time per plate, and what the plate's history makes of it.
    estimates = {plate.id: est for plate in usable_plates if (est := plate_duration(plate)) is not None}
    history = await load_plate_history(db, usable_plates, estimates, now) if settings.learn_history else {}
    options: list[planner.PlateOption] = []
    plates_by_id: dict[int, ProductPlate] = {}
    skipped: list[tuple[int, str]] = []
    for plate in family_plates:
        if not plate_usable(plate):
            skipped.append((plate.id, "file_missing"))
            continue
        pieces = plate_pieces(plate, part_ids)
        model = plate_model(plate.library_file)
        if not pieces:
            skipped.append((plate.id, "no_pieces"))
            continue
        if not model:
            skipped.append((plate.id, "no_model"))
            continue
        learned = history.get(plate.id)
        options.append(
            planner.PlateOption(
                id=plate.id,
                model=model_key(model),
                duration_s=(learned.duration_s if learned else None) or estimates.get(plate.id) or DEFAULT_DURATION_S,
                pieces=pieces,
                printers=tag_routing_by_plate.get(plate.id, (None, frozenset()))[0],
                prefer=tag_routing_by_plate.get(plate.id, (None, frozenset()))[1],
                risk=learned.risk if learned else 0.0,
            )
        )
        plates_by_id[plate.id] = plate
    return PlateOptions(options, plates_by_id, skipped, estimates)


async def build_plan_inputs(
    db: AsyncSession,
    lanes: Lanes,
    choice: PlateOptions,
    printers: list[planner.PlannerPrinter],
    settings: PlanSettings,
    *,
    specs: list[planner.PartSpec],
    needs: list[planner.OrderNeed],
    stock: planner.Pool,
    arriving: list[planner.Arrival],
    preferences: list[planner.Preference] | None = None,
) -> planner.PlanInputs:
    """What the planner works from: the lanes, the plates, the filament on the printers and what is wanted."""
    inputs = lanes.inputs
    # The jobs held for filament take none from the spools there now: they
    # wait for a spool someone loads.
    held_for_filament = {job.id for job in inputs.held}
    filament = await _filament_inputs(
        db,
        inputs,
        [p for p in lanes.placements if p.item_id not in held_for_filament],
        printers,
        choice.options,
        choice.plates_by_id,
        settings,
    )
    return planner.PlanInputs(
        now=lanes.now,
        parts=specs,
        options=choice.options,
        printers=printers,
        orders=needs,
        stock=stock,
        arriving=arriving,
        plate_cost_s=await read_plate_cost_minutes(db) * 60,
        ready_after=lanes.ready_after,
        filament_use=filament.use,
        filament_left=filament.left,
        filament_margin_pct=filament.margin_pct,
        filament_pools=filament.pools,
        swap_s=settings.swap_minutes * 60,
        staffed_at=inputs.turnaround.next_staffed,
        preferences=preferences or [],
        prefer_min_s=settings.prefer_minutes * 60,
        prefer_pct=float(settings.prefer_pct),
    )


async def waiting_for_stock(db: AsyncSession, *, moved_up: bool = False) -> frozenset[int]:
    """The queue jobs waiting to print for stock, behind every other job.

    Without the ones someone moved up by hand (``ProductJob.stock_moved_up``),
    which keep their places like any job placed by hand, unless ``moved_up``.
    """
    query = (
        select(ProductJob.queue_item_id, ProductJob.item_created_at, PrintQueueItem.created_at)
        .join(PrintQueueItem, PrintQueueItem.id == ProductJob.queue_item_id)
        .where(ProductJob.status == "planned", PrintQueueItem.status == "pending", *ledger(True))
    )
    if not moved_up:
        query = query.where(ProductJob.stock_moved_up.is_(False))
    rows = (await db.execute(query)).all()
    return frozenset(
        item_id
        for item_id, planned_for, created in rows
        if item_id is not None
        and _same_item(ProductJob(item_created_at=planned_for), PrintQueueItem(created_at=created))
    )


async def _replan_once(
    db: AsyncSession,
    product_id: int,
    *,
    actor_id: int | None,
    manual_start: bool,
    printer_ids: frozenset[int] | None,
    ignore_items: frozenset[int],
    last_try: bool,
    reposition: bool = False,
) -> PlanOutcome | None:
    """One try of ``replan``; None when a waiting job started during the plan and it is not the last try."""
    from backend.app.services.print_defaults import default_print_options
    from backend.app.services.queue_position import lock_queue_positions
    from backend.app.services.queue_reservations import SOURCE_PLAN, reserve

    family = await family_of(db, product_id)
    products = [p for pid in family if (p := await load_product(db, pid)) is not None]
    if not products:
        return PlanOutcome(plan=None)
    family = tuple(p.id for p in products)
    for product in products:
        await link_hand_jobs(db, product=product)
    jobs = await active_jobs_of(db, family)
    await sync_jobs(db, jobs)
    await db.flush()
    # Each product's stock is of its own parts: one pool holds them all.
    pool: planner.Pool = {}
    orders: list[ProductOrder] = []
    for product in products:
        own_pool = await order_pool(db, product)
        await complete_ready_orders(db, product, own_pool)
        pool |= own_pool
        orders += await open_orders(db, product.id)
    orders.sort(key=order_sort_key)
    jobs = await active_jobs_of(db, family)
    waiting = await waiting_jobs(db, jobs)
    # What the plan counts as still waiting, checked again once it is made.
    planned_around = {j.queue_item_id for j in waiting if j.queue_item_id is not None}
    items = {
        item.id: item
        for item in (
            await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_([j.queue_item_id for j in waiting])))
        ).scalars()
    }
    # The user's waiting jobs: queued, moved or split by hand. They stay as they
    # are while the orders need them; the plan goes around them.
    placed_on = await _placed_on(db, waiting, items)
    # Fork (services/printer_model_guard): a job moved onto a printer its file
    # was not sliced for can never print there (the scheduler holds it), so it
    # is not the user's to keep: the plan replaces it with a plate for a printer
    # it fits. One queued by hand stays theirs; its hold says what to do.
    misfits = await _misfit_moves(
        db, [j for j in waiting if not j.by_hand and _kept_by_hand(j, placed_on.get(j.id))], items
    )
    held = sorted(
        (j for j in waiting if j.by_hand or (_kept_by_hand(j, placed_on.get(j.id)) and j.id not in misfits)),
        key=lambda j: (items[j.queue_item_id or -1].position or 0, j.id),
    )
    for job in held:
        if job.planned_printer_id is None:
            # A job from before the plan's printer was kept: remember it, so the
            # move is still a move at the next plan.
            job.planned_printer_id = job.printer_id
        job.printer_id = placed_on.get(job.id, job.printer_id)
    specs = [spec for product in products for spec in part_specs(product)]
    part_ids = {p.id for p in specs}
    printing = [job for job in jobs if job.status == "printing"]
    # Where the matched pieces moved by hand pair: on their printer, with the
    # set they moved with or the other half there, else with any printer's.
    settle_moved_pairs(specs, pool, printing + held, part_ids)
    # What each order has before the plan ("what an order has"), from the stock and prints as they stand.
    await settle_kept(db, products)
    coming = {part_id: dict(by_printer) for part_id, by_printer in pool.items()}
    for job in printing:
        planner.pool_add(coming, piece_printer(job), counted_pieces(job, part_ids))
    # Pieces assigned to orders by hand, and what orders have, go there first: the stock's, and the printing jobs'.
    reserved = merge_reservations(await stock_reservations(db, orders), job_reservations(printing, orders))
    needed = serve_family(
        products,
        coming,
        orders,
        [counted_pieces(job, part_ids) for job in held],
        [job.for_order_id for job in held],
        reserved,
    )
    # Orders whose Print waits for its confirmation: a waiting job printing for
    # any of them waits too (services/print_confirm.py), whoever's job it is.
    awaiting_orders = {o.id for o in orders if o.awaiting_confirm}
    held_waits = {
        job.id: any(o.id in awaiting_orders for o in served) for job, served in zip(held, needed, strict=True)
    }
    unneeded = [job for job, served in zip(held, needed, strict=True) if not served and not job.by_hand]
    held = [job for job in held if job not in unneeded]
    for job in held:
        if not job.by_hand:
            print_confirm.mark(job, items.get(job.queue_item_id or -1), held_waits[job.id], manual_start)
    waiting = [job for job in waiting if job not in held and job not in unneeded]
    waiting_items = {job.queue_item_id for job in waiting} | {job.queue_item_id for job in unneeded}
    # The printers someone prefers for the waiting jobs the plan replaces: the
    # plates that print them next carry the preference on.
    preferences = [
        planner.Preference(
            job.preferred_printer_id, job.product_plate_id, frozenset(pid for pid, _ in job_pieces(job, part_ids))
        )
        for job in waiting
        if job.preferred_printer_id is not None and job.product_plate_id is not None
    ]

    settings = await read_plan_settings(db)
    # The lanes as they are without this product's waiting jobs (the plan
    # places them again), without the jobs that go behind it and without the
    # plates waiting to print for stock, which go behind every order.
    for_stock = await waiting_for_stock(db)
    left_out = {item_id for item_id in waiting_items if item_id is not None} | ignore_items | for_stock
    lanes = await read_lanes(db, settings, leave_out=left_out)
    inputs, now, ready_after = lanes.inputs, lanes.now, lanes.ready_after
    placements, lane_end, printer_free = lanes.placements, lanes.end, lanes.printer_free

    arriving = [
        planner.Arrival(printer_free.get(job.printer_id or 0, now), piece_printer(job), counted_pieces(job, part_ids))
        for job in printing
    ]
    placed = {placement.item_id: placement for placement in placements}
    for job in held:
        placement = placed.get(job.queue_item_id or -1)
        if placement is not None:
            at = ready_after(placement.end) if ready_after is not None else placement.end
        else:
            at = lane_end.get(job.printer_id or 0, now)
        arriving.append(planner.Arrival(at, piece_printer(job), counted_pieces(job, part_ids)))

    printers = lanes.planner_printers(printer_ids, manual_start)

    choice = await plate_options(db, products, printers, part_ids, settings, now)
    plates_by_id, skipped, estimates = choice.plates_by_id, choice.skipped, choice.estimates

    plan_inputs = await build_plan_inputs(
        db,
        lanes,
        choice,
        printers,
        settings,
        specs=specs,
        needs=needs_of(orders),
        stock=pool,
        arriving=arriving,
        preferences=preferences,
    )
    result = await _run_planner(plan_inputs)
    # The scheduler may have started a waiting job while the plan was made:
    # the plan counted it as waiting (to replace, or held as coming).
    still = {j.queue_item_id for j in await waiting_jobs(db, jobs)}
    if planned_around - still:
        if not last_try:
            return None
        logger.warning(
            "[PRODUCTS] Product %s: queue jobs %s started while it was planned; planned without them",
            product_id,
            sorted(planned_around - still),
        )
        # Never touched: neither kept (reserved, changed) nor taken out.
        waiting = [job for job in waiting if job.queue_item_id in still]
        unneeded = [job for job in unneeded if job.queue_item_id in still]

    # An order late without what later orders have, and ready sooner with it, takes it; the
    # plan prints it again for them. When each order is ready is timed with what they have.
    held_arrivals = arriving[len(printing) :]
    kept_view = await _kept_arrivals(db, pool, orders, printing, printer_free, held_arrivals, result, now, part_ids)
    takers = kept_takers(specs, orders, kept_view, now)
    took: dict[int, dict[int, dict[int, int]]] = {}
    if takers:
        took = await settle_kept(db, products, takers)
        reserved = merge_reservations(await stock_reservations(db, orders), job_reservations(printing, orders))
        kept_view = await _kept_arrivals(db, pool, orders, printing, printer_free, held_arrivals, result, now, part_ids)
        logger.info("[PRODUCTS] Product %s: orders %s take what later orders had: %s", product_id, sorted(takers), took)
    result.ready_at = planner.ready_times(specs, needs_of(orders), kept_view, now)

    rank = {p.id: i for i, p in enumerate(inputs.printers)}
    planned = sorted(result.plates, key=lambda p: (p.start, rank.get(p.printer_id, 0)))
    _log_plan(family, result, planned, plates_by_id, skipped)
    decision_trace.planner_plan(
        family,
        result,
        planned,
        lambda pid: _plate_label(plates_by_id, pid),
        skipped,
        plan_inputs,
        order_facts={
            o.id: {"takes_kept": True if o.id in takers else None, "took": took.get(o.id) or None} for o in orders
        },
    )
    outcome = PlanOutcome(plan=result, skipped_plates=skipped, held=len(held))
    if not planned:
        outcome.replaced = await _remove_waiting_jobs(db, waiting + unneeded)
        return outcome

    from backend.app.models.printer import Printer

    printer_models = dict((await db.execute(select(Printer.id, Printer.model))).all())
    defaults = await default_print_options(db)
    await lock_queue_positions(db)
    filament_types: dict[tuple[int, int | None], list[str]] = {}
    reusable: dict[tuple[int | None, int | None, bool], list[ProductJob]] = {}
    for job in waiting:
        reusable.setdefault((job.product_plate_id, job.printer_id, bool(job.pinned)), []).append(job)
    for queue in reusable.values():
        queue.sort(key=lambda j: (items[j.queue_item_id or -1].position or 0, j.id))

    # Where new jobs go: by the soonest due order each plate prints for, and
    # whether it prints for a priority order, against the other products'
    # waiting jobs (the stock, the prints running and the held jobs serve the
    # orders first).
    for job in held:
        planner.pool_add(coming, piece_printer(job), counted_pieces(job, part_ids))
    plate_served = serve_family(
        products,
        coming,
        orders,
        [p.option.pieces for p in planned],
        reserved=merge_reservations(reserved, job_reservations(held, orders)),
    )
    plate_dues = [earliest_due(served) for served in plate_served]
    plate_priority = [[o.id for o in served if o.priority] for served in plate_served]
    own_items = {job.queue_item_id for job in jobs}
    other_dues: dict[int, datetime] = {}
    # The other products' waiting jobs that print for a priority order.
    other_priority: set[int] = set()
    for item_id, entry in (await order_tags(db))[0].items():
        if item_id in own_items:
            continue
        due = earliest_due_tags(entry.orders)
        if due is not None:
            other_dues[item_id] = due
        if any(tag.priority for tag in entry.orders):
            other_priority.add(item_id)
    queue = list(
        (
            await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.status == "pending")
                .order_by(PrintQueueItem.position, PrintQueueItem.id)
            )
        ).scalars()
    )

    def goes_before(other: PrintQueueItem, due: datetime | None, priority: bool) -> bool:
        """Whether a plate (its soonest due order; whether it prints for a priority order) goes before
        this waiting job: one left out of the plan's lanes (``ignore_items``: it goes behind this
        product), or one of another product due later. Never before a job of a priority order
        unless it prints for one too (then the soonest due first). Always before one that prints
        for stock, due or not.
        """
        if other.id in for_stock:
            return True
        if other.id in other_priority and not priority:
            return False
        if other.id in ignore_items:
            return True
        return due is not None and other.id in other_dues and other_dues[other.id] > due

    def place(due: datetime | None, priority: bool, after: int) -> int:
        """A position for a new job, making room for it; never at or before ``after``.

        Before the first job it goes before (``goes_before``), else at the end.
        """
        for other in sorted(queue, key=lambda i: (i.position or 0, i.id)):
            at = other.position or 0
            if at > after and goes_before(other, due, priority):
                for moved in queue:
                    if (moved.position or 0) >= at:
                        moved.position = (moved.position or 0) + 1
                return at
        return max([after, *(i.position or 0 for i in queue)]) + 1

    def move_up(item: PrintQueueItem, due: datetime | None, after: int) -> None:
        """A kept job of a priority order: moved up before the first waiting job ahead of it that it
        goes before (``goes_before``), never at or before ``after``, never down. Only its place in the
        queue changes: its printer (and what may print it) stays as it is.
        """
        current = item.position or 0
        for other in sorted(queue, key=lambda i: (i.position or 0, i.id)):
            at = other.position or 0
            if at >= current:
                return
            if other.id != item.id and at > after and goes_before(other, due, True):
                for moved in queue:
                    if moved.id != item.id and at <= (moved.position or 0) < current:
                        moved.position = (moved.position or 0) + 1
                item.position = at
                return

    after = 0
    created: list[ProductJob] = []
    for planned_plate, due, served, priority_ids in zip(planned, plate_dues, plate_served, plate_priority, strict=True):
        plate = plates_by_id[planned_plate.option.id]
        pinned = planned_plate.pinned
        waits = any(o.id in awaiting_orders for o in served)
        kept_jobs = reusable.get((plate.id, planned_plate.printer_id, pinned))
        if kept_jobs:
            # Kept where it is in the queue; one of a priority order moved up ahead of the others.
            job = kept_jobs.pop(0)
            item = items[job.queue_item_id or -1]
            if reposition:
                # Where a new job would go, keeping the queue job (and what was changed on it).
                queue[:] = [other for other in queue if other.id != item.id]
                item.position = place(due, bool(priority_ids), after)
                queue.append(item)
            elif priority_ids:
                move_up(item, due, after)
            after = max(after, item.position or 0)
            job.pieces = {str(part_id): n for part_id, n in planned_plate.option.pieces}
            job.preferred_printer_id = planned_plate.preferred
            job.plan_info = job_info(planned_plate, estimates)
            # The time the plan used, so the queue's forecast agrees with it.
            if item.print_time_seconds != planned_plate.option.duration_s:
                item.print_time_seconds = planned_plate.option.duration_s
            if not pinned:
                await reserve(db, item, planned_plate.printer_id, source=SOURCE_PLAN)
            print_confirm.mark(job, item, waits, manual_start)
            decision_trace.planner_job(
                item,
                planned_plate,
                "kept",
                _plate_label(plates_by_id, plate.id),
                plate.product_id,
                priority_orders=priority_ids,
                waits_for_confirm=waits,
            )
            waiting.remove(job)
            outcome.kept += 1
            continue
        item = await new_plate_item(
            db,
            plate,
            printer_id=planned_plate.printer_id,
            pinned=pinned,
            duration_s=planned_plate.option.duration_s,
            position=place(due, bool(priority_ids), after),
            manual_start=manual_start,
            waits=waits,
            actor_id=actor_id,
            defaults=defaults,
            force_color=settings.force_color,
            printer_models=printer_models,
            filament_types=filament_types,
        )
        after = item.position
        queue.append(item)
        if not pinned:
            await reserve(db, item, planned_plate.printer_id, source=SOURCE_PLAN)
        new_job = ProductJob(
            product_id=plate.product_id,
            product_plate_id=plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=planned_plate.printer_id,
            planned_printer_id=planned_plate.printer_id,
            pinned=pinned,
            status="planned",
            pieces={str(part_id): n for part_id, n in planned_plate.option.pieces},
            preferred_printer_id=planned_plate.preferred,
            plan_info=job_info(planned_plate, estimates),
            awaiting_confirm=waits,
        )
        db.add(new_job)
        created.append(new_job)
        outcome.item_ids.append(item.id)
        decision_trace.planner_job(
            item,
            planned_plate,
            "planned",
            _plate_label(plates_by_id, plate.id),
            plate.product_id,
            priority_orders=priority_ids,
            waits_for_confirm=waits,
        )
    await db.flush()
    await link_job_products(db, created)
    await db.flush()
    outcome.replaced = await _remove_waiting_jobs(db, waiting + unneeded)
    return outcome


@dataclass
class PassOutcome:
    """What ``replan_pass`` did."""

    # Product id -> its plan, in the order they were planned.
    outcomes: dict[int, PlanOutcome] = field(default_factory=dict)
    # Planned again though nobody asked: a more urgent product went ahead of them.
    displaced: list[int] = field(default_factory=list)
    # Products whose plan failed; they are left as they were.
    failed: list[int] = field(default_factory=list)

    @property
    def item_ids(self) -> list[int]:
        """Every queue job the pass made, for ``announce_planned``.

        Products planned together (a family) share one outcome, listed under each.
        """
        distinct = {id(outcome): outcome for outcome in self.outcomes.values()}
        return [item_id for outcome in distinct.values() for item_id in outcome.item_ids]

    def of(self, product_id: int) -> PlanOutcome:
        return self.outcomes.get(product_id) or PlanOutcome(plan=None)

    def displaced_changed(self) -> list[int]:
        """The displaced products whose plan changed the queue (new jobs, or jobs taken out)."""
        return [
            product_id
            for product_id in self.displaced
            if (outcome := self.outcomes.get(product_id)) is not None and (outcome.item_ids or outcome.replaced)
        ]

    @property
    def changed_ids(self) -> list[int]:
        """Products other screens should read again: every one planned. The asked-for ones changed
        (orders, stock), and a displaced one prints later even where it kept its jobs."""
        return sorted(self.outcomes)


@dataclass(frozen=True)
class PassReport:
    """What a pass did to products nobody asked about, for the answer to the request."""

    # (product id, name, queue jobs made, queue jobs taken out)
    also_replanned: list[tuple[int, str, int, int]]
    # (product id, name): planned again behind a more urgent one, and that plan failed.
    plan_failed: list[tuple[int, str]]


async def pass_report(db: AsyncSession, done: PassOutcome | None) -> PassReport:
    """The displaced products of ``done`` whose plan changed, and the ones whose plan failed."""
    if done is None:
        return PassReport([], [])
    changed = done.displaced_changed()
    displaced = set(done.displaced)
    failed = [p for p in done.failed if p in displaced]
    names: dict[int, str] = {}
    if changed or failed:
        rows = await db.execute(select(Product.id, Product.name).where(Product.id.in_([*changed, *failed])))
        names = dict(rows.all())
    return PassReport(
        also_replanned=[
            (p, names.get(p, f"#{p}"), len(done.outcomes[p].item_ids), done.outcomes[p].replaced) for p in changed
        ],
        plan_failed=[(p, names.get(p, f"#{p}")) for p in failed],
    )


async def replaceable_items(db: AsyncSession, product_ids: Iterable[int]) -> dict[int, frozenset[int]]:
    """Product id -> the queue jobs a replan of it is free to replace.

    Its planner's waiting jobs (planned, pending, not being sent) that were not
    queued, moved or split by hand: the same test ``replan`` applies to its own.
    """
    ids = list(product_ids)
    if not ids:
        return {}
    jobs = list(
        (
            await db.execute(select(ProductJob).where(jobs_of(ids), ProductJob.status == "planned", *ledger(False)))
        ).scalars()
    )
    waiting = await waiting_jobs(db, jobs)
    if not waiting:
        return {}
    items = {
        item.id: item
        for item in (
            await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_([j.queue_item_id for j in waiting])))
        ).scalars()
    }
    placed_on = await _placed_on(db, waiting, items)
    printing_for = await job_products(db, waiting)
    result: dict[int, set[int]] = {}
    for job in waiting:
        item = items.get(job.queue_item_id or -1)
        if item is None or not _same_item(job, item) or job.by_hand or _kept_by_hand(job, placed_on.get(job.id)):
            continue
        for product_id in printing_for[job.id]:
            result.setdefault(product_id, set()).add(item.id)
    return {product_id: frozenset(item_ids) for product_id, item_ids in result.items()}


def waits_for_start_by_choice(item: PrintQueueItem) -> bool:
    """Whether a waiting job waits for Start because it was planned or staged so.

    The Base settings' "wait for Start", a review (#1620) or someone staging it
    by hand. A hold is not that: a filament hold (print_scheduler
    ``staged_for_filament``) or an order whose Print is not confirmed
    (print_confirm) belongs to that job on its printer and is found again for
    a new job if it still stands.
    """
    from backend.app.services.print_scheduler import staged_for_filament

    return (
        bool(item.manual_start)
        and item.waiting_reason != print_confirm.WAITING_REASON
        and not staged_for_filament(item)
    )


async def waits_for_start(db: AsyncSession, items: Iterable[PrintQueueItem], product_ids: Iterable[int]) -> bool:
    """Whether new jobs taking the place of ``items`` (jobs of ``product_ids``) wait for Start.

    As the old ones did by choice (``waits_for_start_by_choice``), never for a
    hold: 5.12.2026 a job held on 005 for PETG it lacked made its product's new
    plan for the H2S wait for Start, and its card asked for Start while it
    printed. Old jobs that were only held say nothing of the choice: then the
    Base settings answer, as for a plate moved or split.
    """
    items = list(items)
    if any(waits_for_start_by_choice(item) for item in items):
        return True
    if not any(item.manual_start for item in items):
        return False
    return await base_wants_start(db, product_ids)


async def base_wants_start(db: AsyncSession, product_ids: Iterable[int]) -> bool:
    """Whether the Base settings make the plan of these products wait for Start (open Base orders)."""
    from backend.app.services import base_sync

    if not (await base_sync.read_config(db)).manual_start:
        return False
    for product_id in product_ids:
        if any(order.external_source == base_sync.EXTERNAL_SOURCE for order in await open_orders(db, product_id)):
            return True
    return False


async def _standing_owner(
    db: AsyncSession, product_ids: Iterable[int]
) -> tuple[int | None, bool, frozenset[int] | None]:
    """Whom products' waiting jobs were planned for: (actor id, manual start, printer scope).

    For products planned again that nobody asked about (one, or a family): their
    new jobs belong to whoever their waiting jobs belong to. The actor is the
    most common ``created_by_id`` of the planner's waiting jobs (None without
    any, or when the system queued them), manual start when any of them waits
    for it by choice (``waits_for_start``).
    """
    from backend.app.core.printer_scope import resolve_user_id_printer_scope

    product_ids = tuple(product_ids)
    waiting = [job for job in await waiting_jobs(db, await active_jobs_of(db, product_ids)) if not job.by_hand]
    items = []
    if waiting:
        items = list(
            (
                await db.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.id.in_([j.queue_item_id for j in waiting]))
                    .order_by(PrintQueueItem.position, PrintQueueItem.id)
                )
            ).scalars()
        )
    owners = Counter(item.created_by_id for item in items)
    actor_id = owners.most_common(1)[0][0] if owners else None
    scope = await resolve_user_id_printer_scope(db, actor_id)
    return actor_id, await waits_for_start(db, items, product_ids), scope.printer_ids


async def replan_pass(
    db: AsyncSession,
    product_ids: Iterable[int] | None,
    *,
    actor_id: int | None,
    manual_start: bool = False,
    printer_ids: frozenset[int] | None = None,
    commit_each: bool = False,
    reposition: Iterable[int] = (),
) -> PassOutcome:
    """Plan ``product_ids`` again (None: every product with work) and the products behind them.

    Urgency is ``products_to_replan``'s order, priority orders first, then
    the soonest due. A new plan goes into the queue before the waiting jobs
    of products due later (or of no priority order), so it must be made on
    lanes without them, and those products must be
    planned again behind it. So the pass takes the asked-for products and
    every product after the most urgent of them in that order, and plans
    them in that order, each with ``ignore_items`` = the waiting jobs of the
    pass's later products that their own replan is free to replace
    (``replaceable_items``). The most urgent product is planned on lanes
    free of the later ones' plates, the next on top of it, and so on. A
    product planned again whose plan comes out the same keeps its jobs as
    they are (``replan`` keeps a waiting job the new plan has too).

    Products sharing plates (a family) are planned as one, at the place of
    the most urgent of them, and listed each with that one plan.

    Asked-for products are planned for the caller (``actor_id``,
    ``manual_start``, ``printer_ids``); one that fails raises. The others
    (``PassOutcome.displaced``) are planned for whoever their waiting jobs
    belong to (``_standing_owner``), each in a savepoint: one that fails is
    logged, left as it was and listed in ``PassOutcome.failed``. With
    ``commit_each`` every product is committed on its own, and any that
    fails is rolled back and listed instead of raising. Otherwise the
    caller commits.

    ``reposition``: products whose kept jobs go where new ones would
    (``replan``'s ``reposition``): an order of theirs is no longer priority.
    """
    moved_back = set(reposition)
    order = await products_to_replan(db)
    asked = set(order) if product_ids is None else set(product_ids)
    if not asked:
        return PassOutcome()
    # Fork: one id for this pass's plans and jobs in the decision trace.
    trace_run = decision_trace.begin_planner_run()
    # Asked-for products with nothing to plan still get their replan (it
    # closes ready orders, takes leftover jobs out); last, they wait for nothing.
    order += sorted(asked - set(order))
    # Products sharing plates are planned together, at their most urgent one's place.
    family = await families(db)
    units = list(dict.fromkeys(family.get(product_id, (product_id,)) for product_id in order))
    first = next(index for index, unit in enumerate(units) if asked & set(unit))
    in_pass = units[first:]
    replaceable = await replaceable_items(db, [product_id for unit in in_pass for product_id in unit])
    result = PassOutcome()
    for index, unit in enumerate(in_pass):
        behind = frozenset().union(
            *(replaceable.get(later, frozenset()) for others in in_pass[index + 1 :] for later in others)
        )
        mine = bool(asked & set(unit))
        if not mine:
            result.displaced.extend(unit)
        lead = unit[0]

        async def plan_it(
            unit: tuple[int, ...] = unit, lead: int = lead, mine: bool = mine, behind: frozenset[int] = behind
        ):
            owner = (actor_id, manual_start, printer_ids) if mine else await _standing_owner(db, unit)
            return await replan(
                db,
                lead,
                actor_id=owner[0],
                manual_start=owner[1],
                printer_ids=owner[2],
                ignore_items=behind,
                reposition=bool(moved_back & set(unit)),
            )

        if commit_each:
            try:
                outcome = await plan_it()
                await db.commit()
            except Exception as e:
                await db.rollback()
                logger.exception("[PRODUCTS] Could not replan product(s) %s", list(unit))
                decision_trace.planner_failed(unit, e)
                result.failed.extend(unit)
                continue
        elif mine:
            outcome = await plan_it()
        else:
            try:
                async with db.begin_nested():
                    outcome = await plan_it()
            except Exception as e:
                logger.exception("[PRODUCTS] Could not replan product(s) %s behind a more urgent one", list(unit))
                decision_trace.planner_failed(unit, e)
                result.failed.extend(unit)
                continue
        for product_id in unit:
            result.outcomes[product_id] = outcome
    if result.displaced:
        logger.info(
            "[PRODUCTS] Replanned products %s behind %s, the more urgent",
            result.displaced,
            sorted(p for unit in in_pass for p in unit if p in asked),
        )
    decision_trace.end_planner_run(trace_run)
    return result


async def announce_replanned(product_ids: Iterable[int]) -> None:
    """Tell every client which products were planned again, after the caller's commit.

    One ``products_replanned`` message, so other screens read them again now
    instead of at their next poll. Never raises: a request must not fail for it.
    """
    ids = sorted(set(product_ids))
    if not ids:
        return
    try:
        from backend.app.core.websocket import ws_manager

        await ws_manager.broadcast({"type": "products_replanned", "product_ids": ids})
    except Exception as e:
        logger.warning("[PRODUCTS] Could not announce replanned products %s: %s", ids, e)


async def announce_planned(item_ids: list[int]) -> None:
    """Tell the queue's listeners about the new jobs, after the caller's commit."""
    if not item_ids:
        return
    from backend.app.core import database
    from backend.app.services.queue_announcements import announce_queue_jobs_added

    try:
        async with database.async_session() as db:
            await announce_queue_jobs_added(db, item_ids)
    except Exception as e:
        logger.warning("[PRODUCTS] Could not announce planned jobs %s: %s", item_ids, e)


# --- what the page shows ------------------------------------------------------------


@dataclass
class PlateChoice:
    """A printer a job's plate may be preferred on: enabled, of the file's model, allowed by its tags."""

    printer_id: int
    name: str
    # Can take work now (connected, or an Auto On plug wakes it).
    available: bool


@dataclass
class OrderPlate:
    """A plate the plan prints for an order: where and when, and the printers it may be preferred on."""

    job: ProductJob
    product: Product
    plate: ProductPlate | None
    # The products it prints for: ``product`` (the plate's holder), then the
    # others of a shared plate.
    products: list[Product]
    status: str
    printer_id: int | None
    start: datetime | None
    end: datetime | None
    moved: bool
    choices: list[PlateChoice]
    orders: list[OrderTag]


async def order_plates(db: AsyncSession, product_order_ids: set[int], forecast=None) -> list[OrderPlate]:
    """The planner's waiting and printing jobs that print for these product orders, the printing first.

    Where a waiting job prints and when is the queue forecast's, as the
    planner sees it (a job held for filament starts once someone has loaded
    it), so it agrees with ``order_estimates``; a printing one's end is its
    printer's. ``forecast``: the one to use (built when not given).
    """
    from backend.app.models.printer import Printer
    from backend.app.services.queue_forecast import build_queue_forecast

    if not product_order_ids:
        return []
    by_item, _ = await order_tags(db)
    item_ids = [
        item_id
        for item_id, entry in by_item.items()
        if any(tag.product_order_id in product_order_ids for tag in entry.orders)
    ]
    if not item_ids:
        return []
    jobs = list(
        (
            await db.execute(
                select(ProductJob).where(ProductJob.queue_item_id.in_(item_ids), ProductJob.status.in_(JOB_ACTIVE))
            )
        ).scalars()
    )
    if forecast is None:
        forecast = await build_queue_forecast(db)
    placed = {p.item_id: p for p in forecast.planning_placements}
    free_at = {p.printer_id: p.free_at for p in forecast.printers}
    available = {p.printer_id: p.available for p in forecast.printers}
    printers = list((await db.execute(select(Printer).order_by(Printer.id))).scalars())
    placed_on, moved = await placed_by_hand(db, jobs)
    printing_for = await job_products(db, jobs)
    products: dict[int, Product | None] = {}
    result = []
    for job in jobs:
        for pid in printing_for[job.id]:
            if pid not in products:
                products[pid] = await load_product(db, pid)
        its = [p for pid in printing_for[job.id] if (p := products[pid]) is not None]
        if not its:
            continue
        product = its[0]
        plate = await load_plate(db, job.product_plate_id)
        choices: list[PlateChoice] = []
        if plate is not None and plate.library_file is not None:
            model = model_key(plate_model(plate.library_file))
            allowed = (await plate_printers(db, [plate], [p.id for p in printers])).get(plate.id)
            choices = [
                PlateChoice(p.id, p.name, bool(available.get(p.id)))
                for p in printers
                if p.is_active and model and model_key(p.model) == model and (allowed is None or p.id in allowed)
            ]
        if job.status == "printing":
            printer_id, start, end = job.printer_id, None, free_at.get(job.printer_id or 0)
        else:
            placement = placed.get(job.queue_item_id or -1)
            if placement is not None:
                printer_id, start, end = placement.printer_id, placement.start, placement.end
            else:
                printer_id, start, end = placed_on.get(job.id, job.printer_id), None, None
        result.append(
            OrderPlate(
                job=job,
                product=product,
                plate=plate,
                products=its,
                status=job.status,
                printer_id=printer_id,
                start=start,
                end=end,
                moved=job.id in moved,
                choices=choices,
                orders=by_item[job.queue_item_id or -1].orders,
            )
        )
    far = datetime.max.replace(tzinfo=timezone.utc)
    result.sort(key=lambda p: (p.status != "printing", _aware(p.start) or far, p.job.id))
    return result


async def planned_times(db: AsyncSession, jobs: list[ProductJob]) -> dict[int, tuple[int | None, bool]]:
    """Job id -> (the time the plan used for it, whether that time was learned).

    The plan's time is its queue job's ``print_time_seconds``. Learned: it came
    from the plate's history (the planner recorded the slicer's estimate with
    the job, ``plan_info["estimate_s"]``) and differs from that estimate.
    """
    from backend.app.services.plate_history import recorded_estimate

    ids = [job.queue_item_id for job in jobs if job.queue_item_id is not None]
    times: dict[int, int | None] = {}
    if ids:
        rows = await db.execute(
            select(PrintQueueItem.id, PrintQueueItem.print_time_seconds).where(PrintQueueItem.id.in_(ids))
        )
        times = dict(rows.all())
    result = {}
    for job in jobs:
        planned = times.get(job.queue_item_id or -1)
        estimate = recorded_estimate(job.plan_info)
        learned = planned is not None and estimate is not None and not job.by_hand and planned != estimate
        result[job.id] = (planned, learned)
    return result


# Why an open order has no estimate (see ``order_forecast``).
NO_PRINTER = "no_printer"
HELD = "held"
NOTHING_QUEUED = "nothing_queued"


async def order_estimates(
    db: AsyncSession, product: Product, pool: planner.Pool, orders: list[ProductOrder], forecast=None
) -> dict[int, datetime | None]:
    """When each open order is expected to be ready, from the queue forecast (built when not given).

    The forecast as the planner sees it: a job held for filament prints once
    someone has loaded it (``QueueForecast.planning_placements``).
    """
    return (await order_forecast(db, product, pool, orders, forecast))[0]


async def order_forecast(
    db: AsyncSession, product: Product, pool: planner.Pool, orders: list[ProductOrder], forecast=None
) -> tuple[dict[int, datetime | None], dict[int, str | None]]:
    """``order_estimates``, and for each open order why it has none (None when it has one).

    ``nothing_queued``: no waiting or printing job serves it, or the ones that
    do are all placed and it still lacks pieces; ``no_printer``: a waiting job
    serving it is one the forecast places on no printer (none can take it
    now); ``held``: a waiting job serving it is held for something else (its
    waiting reason, not started yet, no model). Which jobs serve which order is
    ``serve_in_order``'s answer, the jobs in the order they print. ``orders``
    are in ``open_orders``' order.
    """
    if not orders:
        return {}, {}
    from backend.app.services.queue_forecast import build_queue_forecast

    if forecast is None:
        forecast = await build_queue_forecast(db)
    now = forecast.generated_at
    ready_after = forecast.turnaround.as_function() if forecast.turnaround is not None else None
    placed = {p.item_id: p for p in forecast.planning_placements}
    free_at = {p.printer_id: _aware(p.free_at) or now for p in forecast.printers}
    part_ids = {p.id for p in product.parts}
    specs = part_specs(product)
    # What the orders have is theirs (``kept``): the timing gives it to them as the sharing does.
    arrivals = kept_arrivals(pool, await kept_stock(db, orders), now)
    jobs = await active_jobs(db, product.id)
    keeping = kept_by_job(jobs, orders)
    for job, kept in zip(jobs, keeping, strict=True):
        pieces = counted_pieces(job, part_ids)
        if job.status == "printing":
            at = max(free_at.get(job.printer_id or 0, now), now)
            arrivals += job_arrivals(at, piece_printer(job), pieces, kept)
        elif job.queue_item_id in placed:
            p = placed[job.queue_item_id]
            ready = ready_after(p.end) if ready_after is not None else p.end
            arrivals += job_arrivals(max(ready, p.end), p.printer_id, pieces, kept)
    ready_at = planner.ready_times(specs, needs_of(orders), arrivals, now)
    reasons: dict[int, str | None] = {order.id: None for order in orders}
    if all(ready_at.get(order.id) is not None for order in orders):
        return ready_at, reasons

    # The jobs in the queue (printing, or a pending queue job the forecast read), in the order they print.
    off = {entry.item_id: entry.reason for entry in forecast.off_timeline}
    positions = {item_id: item.position or 0 for item_id, item in forecast.items.items()}
    queued = sorted(
        (
            job
            for job in jobs
            if job.counted is not False and (job.status == "printing" or job.queue_item_id in forecast.items)
        ),
        key=lambda j: (
            j.status != "printing",
            positions.get(j.queue_item_id or -1, 0),
            j.id,
        ),
    )
    serving = serve_in_order(
        specs,
        pool,
        orders,
        [job_pieces(job, part_ids) for job in queued],
        [job.for_order_id for job in queued],
        await stock_reservations(db, orders),
        kept_by_job(queued, orders),
    )
    for order in orders:
        if ready_at.get(order.id) is not None:
            continue
        unplaced = [
            job
            for job, served in zip(queued, serving, strict=True)
            if order in served and job.status != "printing" and job.queue_item_id not in placed
        ]
        if not unplaced:
            reasons[order.id] = NOTHING_QUEUED
        elif any(off.get(job.queue_item_id or -1, "no_printer") == "no_printer" for job in unplaced):
            reasons[order.id] = NO_PRINTER
        else:
            reasons[order.id] = HELD
    return ready_at, reasons


# --- the queue's hook -----------------------------------------------------------------


_background: set[asyncio.Task] = set()
# At most this many replans after failed prints per product within the window:
# a printer failing everything it is given must not loop the planner.
AUTO_REPLAN_LIMIT = 3
AUTO_REPLAN_WINDOW_S = 3600
_auto_replans: dict[int, list[float]] = {}


def _may_auto_replan(product_id: int, now: float) -> bool:
    recent = [t for t in _auto_replans.get(product_id, []) if now - t < AUTO_REPLAN_WINDOW_S]
    if len(recent) >= AUTO_REPLAN_LIMIT:
        _auto_replans[product_id] = recent
        return False
    _auto_replans[product_id] = [*recent, now]
    return True


async def after_queue_items_changed(db: AsyncSession, queue_item_ids: list[int]) -> None:
    """Follow queue jobs the planner made; replan a product whose print failed or was stopped.

    Called where print batches are refreshed, in the caller's session; changes
    are left for the caller to commit. The replan runs afterwards, in its own
    session, acting for whoever queued the failed job. Only a print that
    started counts: a job the printer never started (the scheduler gives up
    after its retries) is left for someone to look at, as is a product whose
    prints keep failing (AUTO_REPLAN_LIMIT). A print stopped part way counts
    as failed: someone who no longer wants it withdraws its order instead.
    """
    if not queue_item_ids:
        return
    # A plate's file queued by hand that just finished (or failed) counts too.
    await link_hand_jobs(db, item_ids=queue_item_ids)
    jobs = list(
        (
            await db.execute(
                select(ProductJob).where(
                    ProductJob.queue_item_id.in_(queue_item_ids), ProductJob.status.in_(JOB_ACTIVE)
                )
            )
        ).scalars()
    )
    if not jobs:
        return
    items = {
        i.id: i
        for i in (
            await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_([j.queue_item_id for j in jobs])))
        ).scalars()
    }
    # One printed for stock that failed is not the orders' to replan: its stock
    # order queues another (services/stock_orders.py).
    failed = [job for job in await sync_jobs(db, jobs) if job.stock_order_id is None]
    await db.flush()
    # A job of a shared plate finishes orders of every product it prints for.
    printing_for = await job_products(db, jobs)
    for product_id in sorted({pid for pids in printing_for.values() for pid in pids}):
        product = await load_product(db, product_id)
        if product is not None:
            await complete_ready_orders(db, product, await order_pool(db, product))
    # A print stopped part way (Stop in the queue, cancelled on the printer)
    # made no pieces either: its orders are short just the same.
    stopped = [
        j
        for j in jobs
        if j.status == "cancelled"
        and j.stock_order_id is None
        and (item := items.get(j.queue_item_id or -1)) is not None
        and item.status == "cancelled"
        and item.started_at
    ]
    started = [
        j for j in failed if (item := items.get(j.queue_item_id or -1)) is not None and item.started_at
    ] + stopped
    # Products sharing plates are planned together: one replan (and one count of them) per family,
    # under its lowest product id.
    family = await families(db) if started else {}
    lead = {j.id: family.get(j.product_id, (j.product_id,))[0] for j in started}
    for product_id in sorted(set(lead.values())):
        if not _may_auto_replan(product_id, time.monotonic()):
            logger.warning("[PRODUCTS] Product %s: prints keep failing, not replanning it again for now", product_id)
            continue
        source = next(items[j.queue_item_id or -1] for j in started if lead[j.id] == product_id)
        task = asyncio.get_running_loop().create_task(
            _replan_later(product_id, source.created_by_id, waits_for_start_by_choice(source))
        )
        _background.add(task)
        task.add_done_callback(_background.discard)


async def _replan_later(product_id: int, actor_id: int | None, manual_start: bool) -> None:
    # Let the caller's commit land first; the queue job's own status is
    # committed already, and the replan reads it again.
    await asyncio.sleep(REPLAN_DELAY_S)
    from backend.app.core import database
    from backend.app.core.printer_scope import resolve_user_id_printer_scope

    try:
        async with database.async_session() as db:
            scope = await resolve_user_id_printer_scope(db, actor_id)
            done = await replan_pass(
                db, [product_id], actor_id=actor_id, manual_start=manual_start, printer_ids=scope.printer_ids
            )
            await db.commit()
        await announce_planned(done.item_ids)
        await announce_replanned(done.changed_ids)
        logger.info("[PRODUCTS] Replanned product %s after a print failed or was stopped", product_id)
    except Exception as e:
        logger.warning("[PRODUCTS] Could not replan product %s after a print failed or was stopped: %s", product_id, e)


# --- thumbnails -------------------------------------------------------------------------

THUMBNAIL_DIR = Path("products") / "thumbnails"
THUMBNAIL_MAX_BYTES = 10 * 1024 * 1024
THUMBNAIL_SIZE = 512


class ThumbnailError(ValueError):
    """The image can't be read."""


def _thumbnails_dir() -> Path:
    from backend.app.core.config import settings

    directory = settings.base_dir / THUMBNAIL_DIR  # SEC-PATH-OK: THUMBNAIL_DIR is a module constant
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _absolute(relative: str | None) -> Path | None:
    if not relative:
        return None
    from backend.app.core.config import settings

    path = Path(relative)
    if path.is_absolute():
        return path
    return settings.base_dir / path  # SEC-PATH-OK: thumbnail_path is DB-stored, internally generated


def remove_thumbnail(product: Product) -> None:
    """Forget the uploaded picture and delete its file. The caller commits."""
    path = _absolute(product.thumbnail_path)
    product.thumbnail_path = None
    if path is not None and path.is_file() and path.parent == _thumbnails_dir():
        path.unlink(missing_ok=True)


def save_thumbnail(product: Product, data: bytes) -> None:
    """Store ``data`` (any image Pillow reads) as the product's picture, as a PNG of at most 512 px.

    The caller commits. Raises ThumbnailError for something that is not an image.
    """
    import io
    import uuid

    from PIL import Image, UnidentifiedImageError

    if len(data) > THUMBNAIL_MAX_BYTES:
        raise ThumbnailError(f"The image is larger than {THUMBNAIL_MAX_BYTES // (1024 * 1024)} MB")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            picture = image.convert("RGBA") if image.mode not in ("RGB", "RGBA") else image.copy()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ThumbnailError("The file is not an image") from exc
    picture.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE))
    name = f"{product.id}_{uuid.uuid4().hex}.png"
    picture.save(_thumbnails_dir() / name, format="PNG")
    remove_thumbnail(product)
    product.thumbnail_path = str(THUMBNAIL_DIR / name)


def thumbnail_file(product: Product) -> Path | None:
    """The picture to show: the uploaded one, else the first plate's file thumbnail."""
    uploaded = _absolute(product.thumbnail_path)
    if uploaded is not None and uploaded.is_file():
        return uploaded
    for plate in product.plates:
        if plate_usable(plate) and plate.library_file.thumbnail_path:
            path = _absolute(plate.library_file.thumbnail_path)
            if path is not None and path.is_file():
                return path
    return None


def thumbnail_version(product: Product) -> str | None:
    """Changes with the picture a product shows (for caches); None without one."""
    if product.thumbnail_path:
        return product.thumbnail_path.rsplit("/", 1)[-1].removesuffix(".png")
    first = next((p for p in product.plates if plate_usable(p) and p.library_file.thumbnail_path), None)
    return f"plate-{first.library_file_id}" if first is not None else None


def has_thumbnail(product: Product) -> bool:
    return bool(product.thumbnail_path) or any(
        plate_usable(plate) and plate.library_file.thumbnail_path for plate in product.plates
    )


# --- suggesting plates from file names ------------------------------------------------------

_COUNT_PATTERNS = (
    re.compile(r"(?:^| )x ?(\d{1,3})(?: |$)"),
    re.compile(r"(?:^| )(\d{1,3}) ?(?:x|szt|pcs|pc|st|stk)(?: |$)"),
)


def fold(text: str) -> str:
    """Lower case, no diacritics, words split on anything else: "Góra_x2" -> "gora x2"."""
    import unicodedata

    text = text.lower().replace("ł", "l")
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    return " ".join(re.split(r"[^a-z0-9]+", text)).strip()


def _count_in_name(text: str) -> int | None:
    for pattern in _COUNT_PATTERNS:
        match = pattern.search(text)
        if match:
            count = int(match.group(1))
            if count > 0:
                return count
    return None


@dataclass
class PlateGuess:
    library_file: LibraryFile
    # part id -> pieces; empty when the name says nothing usable
    pieces: dict[int, int]
    # How the pieces were found: "single_part", "name", or None.
    found_by: str | None


def guess_plate(
    parts: list[ProductPart], library_file: LibraryFile, keywords: dict[str, list[str]] | None = None
) -> PlateGuess:
    """Which parts a sliced file prints, from its name and objects.

    A part is named in the file when its name, or one of ``keywords[part
    name]``, is a word (or words) of the file name or print name. The pieces
    are the plate's objects (one plate in the file), else a count in the name
    ("x3", "3szt", "3pcs"), else 1; a file naming several parts splits its
    objects evenly between them when they divide, else takes the count in the
    name for each.
    """
    meta = library_file.file_metadata or {}
    objects_raw = meta.get("printable_objects")
    objects = len(objects_raw) if isinstance(objects_raw, dict) and objects_raw else None
    text = f" {fold(str(meta.get('print_name') or ''))} {fold(library_file.filename or '')} "
    named_count = _count_in_name(text.strip())
    if len(parts) == 1:
        return PlateGuess(library_file, {parts[0].id: objects or named_count or 1}, "single_part")
    keywords = {fold(k): v for k, v in (keywords or {}).items()}
    named = []
    for part in parts:
        words = [fold(part.name), *(fold(w) for w in keywords.get(fold(part.name), []))]
        if any(len(w) >= 2 and f" {w} " in text for w in words):
            named.append(part)
    if not named:
        return PlateGuess(library_file, {}, None)
    if len(named) == 1:
        return PlateGuess(library_file, {named[0].id: objects or named_count or 1}, "name")
    if objects is not None and objects % len(named) == 0:
        return PlateGuess(library_file, {p.id: objects // len(named) for p in named}, "name")
    return PlateGuess(library_file, {p.id: named_count or 1 for p in named}, "name")


async def folder_and_below(db: AsyncSession, folder_id: int) -> set[int]:
    from backend.app.models.library import LibraryFolder

    found = {folder_id}
    frontier = [folder_id]
    while frontier:
        children = (await db.execute(select(LibraryFolder.id).where(LibraryFolder.parent_id.in_(frontier)))).scalars()
        frontier = [c for c in children if c not in found]
        found.update(frontier)
    return found


def is_sliced_file(library_file: LibraryFile) -> bool:
    name = (library_file.filename or "").lower()
    return name.endswith((".gcode.3mf", ".gcode")) or bool((library_file.file_metadata or {}).get("sliced_for_model"))
