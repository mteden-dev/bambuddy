"""Printing for stock, behind every customer's order (fork).

A stock order (models/products.py ``StockOrder``) is a list of products and
how many of each to have on the shelf: two hundred boxes printed whenever the
printers have nothing for a customer. It is kept apart from the customers'
orders (services/products.py) on purpose:

- **Its own ledger.** A plate made for it is a product job with
  ``stock_order_id``. The orders' plans, shares and estimates leave such jobs
  out (``products.ledger``), so a customer's order for the same box is planned
  as if the stock order were not there, and never waits in a stock plate's
  place. What the plates print goes on the **shelf** (``products.stored_shelf``
  counts it there): an order takes it only when someone marks it as had.
- **Last in the queue.** Its waiting plates go behind every other job, however
  that job got there (``settle_queue``, before each scheduler pass; a plan puts
  the orders' plates before them right away). One moved up by hand keeps its
  place (``ProductJob.stock_moved_up``). A print that started is not stopped.
- **A few plates at a time.** Two hundred boxes are hundreds of plates: only
  ``PER_PRINTER`` wait per printer, and ``top_up`` queues the next ones as they
  print. Each time the product planner picks plates and printers for the next
  ``CHUNK_UNITS`` products behind everything queued, as for an order without a
  due date, and only as many as there is room for are queued. Waiting plates
  are never replanned: the next ones go around them, a set begun on a printer
  first.

The products of an order print in its order; where a printer has no filament
loaded for the first one, the next ones it has filament for go there instead.
A plate that fails is made up for by the next top-up, unless they keep
failing (``FAIL_LIMIT``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.products import Product, ProductJob, ProductPlate, StockOrder, StockOrderLine
from backend.app.services import decision_trace, product_planner as planner, products as svc

logger = logging.getLogger(__name__)

# Plates of stock orders waiting per printer, and how few make a top-up worth planning.
PER_PRINTER = 3
REFILL_BELOW = 2
# Products planned at once: enough to keep every printer busy, few enough to plan in a second or two.
CHUNK_UNITS = 12
# This many failed plates of a product within the window: no more of it until someone looks.
FAIL_LIMIT = 3
FAIL_WINDOW = timedelta(hours=1)
# A top-up that found nothing to queue is tried again after this, or once something changed.
RETRY_S = 15 * 60
TICK_S = 60

# Why a line gets no plates now.
NO_PLATES = "no_plates"
FAILING = "failing"

# One at a time: a top-up, a change and a cancel would trip over each other's plates.
_lock = asyncio.Lock()
# What the last top-up left behind, and when: the same again is not planned again (``RETRY_S``).
_settled: tuple[tuple, float] | None = None
# (stock order, products) whose plan raised, and when: left out until ``RETRY_S`` later, so one
# that cannot be planned does not keep the others from printing.
_broken: dict[tuple[int, tuple[int, ...]], float] = {}


class StockOrderError(ValueError):
    """The change cannot be made; the message says why."""


# --- reading ---------------------------------------------------------------------------


@dataclass
class LineState:
    """How far one line of a stock order is."""

    line: StockOrderLine
    product: Product
    # Whole products printed (good pieces only), of the line's quantity.
    units: int
    # Part id -> good pieces printed, no more than the line needs.
    pieces: dict[int, int]
    # Plates of it printing and waiting now.
    printing: int = 0
    waiting: int = 0
    blocked: str | None = None

    @property
    def done(self) -> bool:
        return self.units >= self.line.quantity


async def read_orders(db: AsyncSession, *, status: Sequence[str] = ("open",), limit: int | None = None):
    query = select(StockOrder).where(StockOrder.status.in_(status)).options(selectinload(StockOrder.lines))
    if tuple(status) == ("open",):
        query = query.order_by(StockOrder.id)
    else:
        query = query.order_by(StockOrder.completed_at.desc().nulls_last(), StockOrder.id.desc())
    if limit is not None:
        query = query.limit(limit)
    return list((await db.execute(query)).scalars())


async def get_order(db: AsyncSession, order_id: int) -> StockOrder | None:
    query = (
        select(StockOrder)
        .where(StockOrder.id == order_id)
        .options(selectinload(StockOrder.lines))
        .execution_options(populate_existing=True)
    )
    return (await db.execute(query)).scalar_one_or_none()


async def _jobs(db: AsyncSession, order_ids: Iterable[int], *status: str) -> list[ProductJob]:
    query = select(ProductJob).where(ProductJob.stock_order_id.in_(list(order_ids)))
    if status:
        query = query.where(ProductJob.status.in_(status))
    return list((await db.execute(query.order_by(ProductJob.id))).scalars())


def _printed(jobs: Iterable[ProductJob], part_ids: set[int]) -> planner.Pool:
    """The good pieces of finished jobs, by the printer they pair on."""
    pool: planner.Pool = {}
    for job in jobs:
        if job.status == "done":
            planner.pool_add(pool, svc.piece_printer(job), svc.good_pieces(job, part_ids))
    return pool


async def printed(db: AsyncSession, order_id: int, part_ids: set[int]) -> planner.Pool:
    """What a stock order's plates have printed: the pieces its other plates pair with."""
    return _printed(await _jobs(db, [order_id], "done"), part_ids)


def _units(product: Product, line: StockOrderLine, pool: planner.Pool) -> planner.Allocation:
    need = planner.OrderNeed(line.id, line.quantity, product_id=product.id)
    return planner.allocate(svc.part_specs(product), pool, [need])


async def _failing(db: AsyncSession, order_id: int, product_ids: Iterable[int]) -> bool:
    since = datetime.now(timezone.utc).replace(tzinfo=None) - FAIL_WINDOW
    failed = await db.scalar(
        select(func.count(ProductJob.id)).where(
            ProductJob.stock_order_id == order_id,
            ProductJob.status == "failed",
            ProductJob.finished_at >= since,
            svc.jobs_of(product_ids),
        )
    )
    return (failed or 0) >= FAIL_LIMIT


async def line_states(db: AsyncSession, order: StockOrder) -> list[LineState]:
    """Each line's progress, in the order they print; lines whose product is gone are left out."""
    jobs = await _jobs(db, [order.id], "done", *svc.JOB_ACTIVE)
    printing_for = await svc.job_products(db, jobs)
    result = []
    for line in order.lines:
        product = await svc.load_product(db, line.product_id)
        if product is None:
            continue
        part_ids = {part.id for part in product.parts}
        allocation = _units(product, line, _printed(jobs, part_ids))
        mine = [job for job in jobs if product.id in printing_for[job.id]]
        state = LineState(
            line=line,
            product=product,
            units=allocation.units.get(line.id, 0),
            pieces={
                part.id: min(allocation.pieces.get(line.id, {}).get(part.id, 0), line.quantity * part.quantity)
                for part in product.parts
            },
            printing=sum(job.status == "printing" for job in mine),
            waiting=sum(job.status == "planned" for job in mine),
        )
        if order.status == "open" and not state.done:
            if await svc.unsliced(db, product):
                state.blocked = NO_PLATES
            elif await _failing(db, order.id, [product.id]):
                state.blocked = FAILING
        result.append(state)
    return result


async def printing_on(db: AsyncSession, order_id: int) -> list[int]:
    """The printers printing for a stock order now."""
    jobs = await _jobs(db, [order_id], "printing")
    return sorted({job.printer_id for job in jobs if job.printer_id is not None})


# --- the queue's order -----------------------------------------------------------------


def behind(items: Sequence[PrintQueueItem], for_stock: frozenset[int]) -> list[PrintQueueItem]:
    """``items`` with the plates waiting for stock after all the others, each group in the order it has."""
    if not for_stock:
        return list(items)
    return [i for i in items if i.id not in for_stock] + [i for i in items if i.id in for_stock]


async def settle_queue(db: AsyncSession) -> frozenset[int]:
    """Put the plates waiting for stock behind every other waiting job; returns their queue job ids.

    A job added at the end of the queue (by hand, from a slicer, a webhook)
    lands behind them: here they step back again. The caller commits.
    """
    from backend.app.services.queue_position import lock_queue_positions

    for_stock = await svc.waiting_for_stock(db)
    if not for_stock:
        return for_stock
    pending = list(
        (
            await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.status == "pending")
                .order_by(PrintQueueItem.position, PrintQueueItem.id)
            )
        ).scalars()
    )
    if [i.id for i in behind(pending, for_stock)] == [i.id for i in pending]:
        return for_stock
    await lock_queue_positions(db)
    last = max((i.position or 0 for i in pending if i.id not in for_stock), default=0)
    for offset, item in enumerate((i for i in pending if i.id in for_stock), start=1):
        item.position = last + offset
    await db.flush()
    return for_stock


async def _places(db: AsyncSession) -> tuple[dict[int, int], list[ProductJob]]:
    """Per queue job waiting for stock: how many other waiting jobs are behind it. And the product jobs."""
    for_stock = await svc.waiting_for_stock(db, moved_up=True)
    if not for_stock:
        return {}, []
    rows = (
        await db.execute(
            select(PrintQueueItem.id)
            .where(PrintQueueItem.status == "pending")
            .order_by(PrintQueueItem.position, PrintQueueItem.id)
        )
    ).scalars()
    others_behind: dict[int, int] = {}
    others = 0
    for item_id in reversed(list(rows)):
        if item_id in for_stock:
            others_behind[item_id] = others
        else:
            others += 1
    jobs = list(
        (
            await db.execute(
                select(ProductJob).where(ProductJob.queue_item_id.in_(for_stock), ProductJob.status == "planned")
            )
        ).scalars()
    )
    return others_behind, jobs


async def places_before_reorder(db: AsyncSession) -> dict[int, int]:
    """To hand to ``keep_hand_order`` once someone has reordered the queue."""
    return (await _places(db))[0]


async def keep_hand_order(db: AsyncSession, before: dict[int, int]) -> None:
    """After the queue was reordered by hand: a stock plate moved ahead of other jobs keeps that place,
    one moved back behind them all goes with the rest again. The caller commits."""
    await db.flush()
    after, jobs = await _places(db)
    for job in jobs:
        now = after.get(job.queue_item_id or -1)
        if now is None:
            continue
        if now == 0:
            job.stock_moved_up = False
        elif now > before.get(job.queue_item_id or -1, 0):
            job.stock_moved_up = True
    await db.flush()


# --- queueing the next plates ------------------------------------------------------------


@dataclass
class TopUp:
    # Queue jobs made, and the products they print.
    item_ids: list[int] = field(default_factory=list)
    product_ids: set[int] = field(default_factory=set)
    # Stock orders found printed in full.
    closed: list[int] = field(default_factory=list)


async def _waiting_per_printer(db: AsyncSession, jobs: list[ProductJob]) -> Counter[int]:
    waiting = await svc.waiting_jobs(db, jobs)
    if not waiting:
        return Counter()
    rows = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_([j.queue_item_id for j in waiting])))
    placed = await svc._placed_on(db, waiting, {item.id: item for item in rows.scalars()})
    return Counter(placed[job.id] for job in waiting if job.id in placed)


async def _close(db: AsyncSession, order: StockOrder, status: str) -> None:
    """Done or cancelled: its waiting plates leave the queue; what prints now still goes on the shelf."""
    order.status = status
    order.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await svc._remove_waiting_jobs(db, await _jobs(db, [order.id], "planned"))
    await db.flush()


async def reopen_if_short(db: AsyncSession, order_id: int) -> bool:
    """A piece of a finished stock order was found bad: open again, so the next top-up prints it. The caller commits."""
    order = await get_order(db, order_id)
    if order is None or order.status != "done":
        return False
    if all(state.done for state in await line_states(db, order)):
        return False
    order.status = "open"
    order.completed_at = None
    await db.flush()
    return True


async def top_up(db: AsyncSession, *, only_when_low: bool = False) -> TopUp:
    """Close the stock orders printed in full and queue the next plates of the others. Commits.

    ``only_when_low`` (the timer): only once a printer has fewer than
    ``REFILL_BELOW`` plates waiting, and not again while nothing changed.
    """
    async with _lock:
        result = await _top_up(db, only_when_low)
    if result.item_ids or result.closed:
        await announce(result.product_ids)
    return result


async def _top_up(db: AsyncSession, only_when_low: bool) -> TopUp:
    global _settled

    result = TopUp()
    orders = await read_orders(db)
    if not orders:
        return result
    await svc.sync_jobs(db, await _jobs(db, [o.id for o in orders], *svc.JOB_ACTIVE))
    await db.flush()
    left: list[tuple[StockOrder, list[LineState]]] = []
    for order in orders:
        states = await line_states(db, order)
        if all(state.done for state in states):
            await _close(db, order, "done")
            result.closed.append(order.id)
            result.product_ids |= {state.product.id for state in states}
            logger.info("[STOCK] Stock order %s is printed in full", order.id)
        else:
            left.append((order, states))
    # Nothing is held open in the database while the planner works.
    await db.commit()
    if not left:
        return result

    async def waiting_now() -> Counter[int]:
        return await _waiting_per_printer(db, await _jobs(db, [order.id for order, _ in left], "planned"))

    active = list(
        (await db.execute(select(Printer.id).where(Printer.is_active.is_(True)).order_by(Printer.id))).scalars()
    )
    waiting = await waiting_now()

    def signature(counts: Counter[int]) -> tuple:
        from backend.app.services.printer_manager import printer_manager

        return (
            tuple((s.line.id, s.line.quantity, s.units, s.printing, s.blocked) for _, states in left for s in states),
            tuple(sorted(counts.items())),
            tuple(pid for pid in active if printer_manager.is_connected(pid)),
        )

    if only_when_low:
        if all(waiting[pid] >= REFILL_BELOW for pid in active):
            return result
        if _settled is not None and _settled[0] == signature(waiting) and time.monotonic() - _settled[1] < RETRY_S:
            return result

    room = {pid: PER_PRINTER - waiting[pid] for pid in active}
    # Plates whose filament nobody has loaded: only for a printer left with nothing else to print for stock.
    to_load: dict[int, list[_Chosen]] = {}
    trace_run = decision_trace.begin_planner_run()
    try:
        families = await svc.families(db)
        for order, states in left:
            units = dict.fromkeys(families.get(s.product.id, (s.product.id,)) for s in states)
            for family in units:
                if not any(n > 0 for n in room.values()):
                    break
                mine = [s for s in states if s.product.id in family and not s.done and s.blocked is None]
                key = (order.id, family)
                if not mine or time.monotonic() - _broken.get(key, -RETRY_S) < RETRY_S:
                    continue
                try:
                    await _queue_next(db, order, family, mine, room, to_load, result)
                except Exception:
                    # What was read is stale after the rollback: this pass ends here, the next
                    # one (the timer's) goes on without these products.
                    _broken[key] = time.monotonic()
                    await db.rollback()
                    logger.exception("[STOCK] Could not queue plates of products %s", list(family))
                    return result
        for printer_id, chosen in to_load.items():
            if waiting[printer_id] or room.get(printer_id, 0) < PER_PRINTER:
                continue
            # One line's plates, the first's: each asks for its own spool.
            of_one = [c for c in chosen if c.family == chosen[0].family][: room[printer_id]]
            await _insert(db, of_one, result)
            room[printer_id] -= len(of_one)
    finally:
        decision_trace.end_planner_run(trace_run)
    await db.commit()
    _settled = (signature(await waiting_now()), time.monotonic())
    if result.item_ids:
        logger.info("[STOCK] Queued %s plates for stock: %s", len(result.item_ids), result.item_ids)
    return result


@dataclass
class _Chosen:
    """A plate the planner chose for a stock order, not queued yet."""

    order: StockOrder
    family: tuple[int, ...]
    plate: ProductPlate
    planned: planner.PlannedPlate
    info: dict


async def _queue_next(
    db: AsyncSession,
    order: StockOrder,
    family: tuple[int, ...],
    states: list[LineState],
    room: dict[int, int],
    to_load: dict[int, list[_Chosen]],
    result: TopUp,
) -> None:
    """Plan the next products of some lines (one product's, or a family's) and queue the plates there is room for."""
    from backend.app.core.printer_scope import resolve_user_id_printer_scope

    products = [p for pid in family if (p := await svc.load_product(db, pid)) is not None]
    specs = [spec for product in products for spec in svc.part_specs(product)]
    part_ids = {spec.id for spec in specs}
    jobs = [job for job in await _jobs(db, [order.id], "done", *svc.JOB_ACTIVE) if set(svc._piece_ids(job)) & part_ids]
    stock = _printed(jobs, part_ids)
    printing = [job for job in jobs if job.status == "printing"]
    waiting = [job for job in jobs if job.status == "planned"]
    svc.settle_moved_pairs(specs, stock, printing + waiting, part_ids)
    coming: planner.Pool = {part_id: dict(by_printer) for part_id, by_printer in stock.items()}
    for job in printing + waiting:
        planner.pool_add(coming, svc.piece_printer(job), svc.job_pieces(job, part_ids))

    # The next products not printed, printing or waiting yet, in the lines' order.
    needs = []
    to_plan = CHUNK_UNITS
    for state in states:
        covered = _units(state.product, state.line, coming).units.get(state.line.id, 0)
        more = min(state.line.quantity - covered, to_plan)
        to_plan -= more
        if covered + more > 0:
            needs.append(planner.OrderNeed(state.line.id, covered + more, product_id=state.product.id))
    if to_plan == CHUNK_UNITS:
        return

    settings = await svc.read_plan_settings(db)
    scope = await resolve_user_id_printer_scope(db, order.created_by_id)
    # Behind everything that waits, the stock plates queued already too.
    lanes = await svc.read_lanes(db, settings)
    printers = lanes.planner_printers(scope.printer_ids, bool(order.manual_start))
    choice = await svc.plate_options(db, products, printers, part_ids, settings, lanes.now)
    if not any(option.runs_on(p) for option in choice.options for p in printers if room.get(p.id, 0) > 0):
        return
    placed = {placement.item_id: placement for placement in lanes.placements}
    arriving = [
        planner.Arrival(
            lanes.printer_free.get(job.printer_id or 0, lanes.now),
            svc.piece_printer(job),
            svc.job_pieces(job, part_ids),
        )
        for job in printing
    ]
    for job in waiting:
        placement = placed.get(job.queue_item_id or -1)
        if placement is None:
            at = lanes.end.get(job.printer_id or 0, lanes.now)
        else:
            at = lanes.ready_after(placement.end) if lanes.ready_after is not None else placement.end
        arriving.append(planner.Arrival(at, svc.piece_printer(job), svc.job_pieces(job, part_ids)))
    inputs = await svc.build_plan_inputs(
        db,
        lanes,
        choice,
        printers,
        settings,
        specs=specs,
        needs=needs,
        stock=stock,
        arriving=arriving,
    )
    await db.commit()
    plan = await svc._run_planner(inputs)
    rank = {p.id: i for i, p in enumerate(lanes.inputs.printers)}
    planned = sorted(plan.plates, key=lambda p: (p.start, rank.get(p.printer_id, 0)))
    svc._log_plan(family, plan, planned, choice.plates_by_id, choice.skipped)

    chosen = []
    for plate in planned:
        pick = _Chosen(
            order, family, choice.plates_by_id[plate.option.id], plate, svc.job_info(plate, choice.estimates)
        )
        if plate.swap == planner.SWAP_LOAD:
            to_load.setdefault(plate.printer_id, []).append(pick)
        elif room.get(plate.printer_id, 0) > 0:
            room[plate.printer_id] -= 1
            chosen.append(pick)
    await _insert(db, chosen, result)
    await db.commit()


async def _insert(db: AsyncSession, chosen: list[_Chosen], result: TopUp) -> None:
    """Queue plates at the end of the queue, pinned or held for their printers as the orders' plates are."""
    from backend.app.services.print_defaults import default_print_options
    from backend.app.services.queue_position import next_queue_position
    from backend.app.services.queue_reservations import SOURCE_PLAN, reserve

    if not chosen:
        return
    settings = await svc.read_plan_settings(db)
    defaults = await default_print_options(db)
    printer_models = dict((await db.execute(select(Printer.id, Printer.model))).all())
    position = await next_queue_position(db)
    created = []
    for pick in chosen:
        planned = pick.planned
        item = await svc.new_plate_item(
            db,
            pick.plate,
            printer_id=planned.printer_id,
            pinned=planned.pinned,
            duration_s=planned.option.duration_s,
            position=position,
            manual_start=bool(pick.order.manual_start),
            waits=False,
            actor_id=pick.order.created_by_id,
            defaults=defaults,
            force_color=settings.force_color,
            printer_models=printer_models,
        )
        position += 1
        if not planned.pinned:
            await reserve(db, item, planned.printer_id, source=SOURCE_PLAN)
        job = ProductJob(
            product_id=pick.plate.product_id,
            product_plate_id=pick.plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=planned.printer_id,
            planned_printer_id=planned.printer_id,
            pinned=planned.pinned,
            status="planned",
            pieces={str(part_id): n for part_id, n in planned.option.pieces},
            plan_info=pick.info,
            stock_order_id=pick.order.id,
        )
        db.add(job)
        created.append(job)
        result.item_ids.append(item.id)
        result.product_ids |= set(pick.family)
        decision_trace.planner_job(
            item,
            planned,
            "planned",
            svc.plate_label(pick.plate),
            pick.plate.product_id,
            stock_order=pick.order.id,
        )
    await db.flush()
    await svc.link_job_products(db, created)
    await db.flush()


async def announce(product_ids: Iterable[int]) -> None:
    """Other screens read the queue and the products again. No "job added" notification: the plates
    come a few at a time, all day, and nobody asked for each."""
    await svc.announce_replanned(product_ids)


# --- making, changing and cancelling one ---------------------------------------------------


async def _check_products(db: AsyncSession, wanted: Sequence[tuple[int, int]], known: set[int] | None = None) -> None:
    if not wanted:
        raise StockOrderError("A stock order needs at least one product")
    if len({product_id for product_id, _ in wanted}) < len(wanted):
        raise StockOrderError("A product is listed twice")
    for product_id, _ in wanted:
        if known and product_id in known:
            continue
        product = await svc.load_product(db, product_id)
        if product is None:
            raise StockOrderError("Product not found")
        if await svc.unsliced(db, product):
            raise StockOrderError(f"{product.name} has no sliced plates for all its parts")


async def create(
    db: AsyncSession,
    wanted: Sequence[tuple[int, int]],
    *,
    name: str | None,
    actor_id: int | None,
    manual_start: bool = False,
) -> StockOrder:
    """A new stock order of (product id, quantity) lines, its first plates queued. Commits."""
    await _check_products(db, wanted)
    order = StockOrder(
        name=name,
        status="open",
        manual_start=manual_start,
        created_by_id=actor_id,
        lines=[StockOrderLine(product_id=pid, quantity=n, sort_order=i) for i, (pid, n) in enumerate(wanted)],
    )
    db.add(order)
    await db.commit()
    logger.info("[STOCK] New stock order %s: %s", order.id, list(wanted))
    await top_up(db)
    return order


async def update(db: AsyncSession, order_id: int, wanted: Sequence[tuple[int, int]], *, name: str | None) -> None:
    """Give an open stock order these lines instead. Commits.

    A product taken off it, or wanted less, loses its waiting plates; the
    ones still needed are queued again. What is printed stays on the shelf.
    """
    async with _lock:
        order = await get_order(db, order_id)
        if order is None or order.status != "open":
            raise StockOrderError("Only an open stock order can be changed")
        known = {line.product_id: line for line in order.lines}
        # A product on it already may have lost its plates since: that is no reason to refuse the change.
        await _check_products(db, wanted, known=set(known))
        quantities = dict(wanted)
        less = {pid for pid, line in known.items() if quantities.get(pid, 0) < line.quantity}
        for product_id, line in known.items():
            if product_id not in quantities:
                order.lines.remove(line)
        for index, (product_id, quantity) in enumerate(wanted):
            line = known.get(product_id)
            if line is None:
                order.lines.append(StockOrderLine(product_id=product_id, quantity=quantity, sort_order=index))
            else:
                line.quantity, line.sort_order = quantity, index
        order.name = name
        if less:
            jobs = await _jobs(db, [order.id], "planned")
            printing_for = await svc.job_products(db, jobs)
            await svc._remove_waiting_jobs(db, [job for job in jobs if set(printing_for[job.id]) & less])
        await db.commit()
    await top_up(db)


async def cancel(db: AsyncSession, order_id: int) -> set[int]:
    """Print no more of it: its waiting plates leave the queue, what is printed stays on the shelf. Commits."""
    async with _lock:
        order = await get_order(db, order_id)
        if order is None or order.status != "open":
            raise StockOrderError("Only an open stock order can be cancelled")
        products = {line.product_id for line in order.lines}
        await _close(db, order, "cancelled")
        await db.commit()
    logger.info("[STOCK] Stock order %s cancelled", order_id)
    await announce(products)
    return products


async def open_for_product(db: AsyncSession, product_id: int) -> bool:
    """Whether an open stock order prints this product."""
    found = await db.scalar(
        select(StockOrderLine.id)
        .join(StockOrder, StockOrder.id == StockOrderLine.order_id)
        .where(StockOrderLine.product_id == product_id, StockOrder.status == "open")
        .limit(1)
    )
    return found is not None


# --- the timer -----------------------------------------------------------------------------

_task: asyncio.Task | None = None


async def _loop() -> None:
    from backend.app.core import database

    while True:
        await asyncio.sleep(TICK_S)
        try:
            async with database.async_session() as db:
                await top_up(db, only_when_low=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[STOCK] Topping up the stock plates failed")


def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop())


def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
