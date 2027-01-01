"""Assigning a product plate to an order by hand (fork).

A plate in the queue (the plan's, or a plate's file queued by hand) prints
for whichever open orders the pieces reach first (``products.order_tags``:
the stock first, then the plates in the order they print, the orders by
priority and due date). Someone may want it for one order instead: a plate
queued by hand for a customer, or a plate the plan printed for order A that
should go to order B. ``ProductJob.for_order_id`` says so; its pieces go to
that order first wherever pieces are shared out, also once printed (in
stock), and what it does not need goes on as usual (see "plates assigned to
orders by hand" in services/products.py).

A plate queued by hand that does not count (``hand_prints_count`` off)
counts once assigned; taken off the order it counts as hand prints do. The
next plans keep an assigned plate as it is (``products._kept_by_hand``), and
a split or a move takes the assignment along. A plate printing for stock
(services/stock_orders.py) leaves its stock order when assigned.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import Product, ProductJob, ProductOrder
from backend.app.services import decision_trace, products as svc
from backend.app.services.plate_move import NOT_PLANNED, MoveError, product_job

logger = logging.getLogger(__name__)

# Why a plate cannot be assigned: it finished, failed or left the queue.
NOT_ACTIVE = "not_active"
# Why an assignment is refused: the order is not one of its products' open orders.
NOT_AN_ORDER = "not_an_order"


@dataclass
class PlateOrderOptions:
    job: ProductJob
    item: PrintQueueItem
    # A waiting or printing plate.
    assignable: bool
    reason: str | None
    # The open orders of the products it prints for, in the order they share the stock.
    orders: list[ProductOrder] = field(default_factory=list)
    tags: dict[int, svc.OrderTag] = field(default_factory=dict)
    product_names: dict[int, str] = field(default_factory=dict)
    # The orders it prints for now (assigned or not).
    serving: list[svc.OrderTag] = field(default_factory=list)
    hand_prints_count: bool = False

    @property
    def assigned(self) -> int | None:
        """The open order it is assigned to; None when none (or that order closed)."""
        order_id = self.job.for_order_id
        return order_id if any(o.id == order_id for o in self.orders) else None


async def order_options(db: AsyncSession, item_id: int) -> PlateOrderOptions:
    """The open orders a queue job's product plate may be assigned to, and what it prints for now.

    Raises MoveError(404) when the queue job prints no product plate.
    """
    item = await db.get(PrintQueueItem, item_id)
    job = await product_job(db, item) if item is not None else None
    if item is None or job is None:
        raise MoveError(404, NOT_PLANNED, "The planner did not make this job for an order")
    options = PlateOrderOptions(job=job, item=item, assignable=job.status in svc.JOB_ACTIVE, reason=None)
    options.hand_prints_count = (await svc.read_plan_settings(db)).hand_prints_count
    if not options.assignable:
        options.reason = NOT_ACTIVE
        return options
    product_ids = (await svc.job_products(db, [job])).get(job.id, [job.product_id])
    orders: list[ProductOrder] = []
    for product_id in product_ids:
        product: Product | None = await svc.load_product(db, product_id)
        if product is not None:
            options.product_names[product.id] = product.name
            orders += await svc.open_orders(db, product.id)
    options.orders = sorted(orders, key=svc.order_sort_key)
    options.tags = await svc._order_tag_lookup(db, options.orders)
    by_item, _ = await svc.order_tags(db)
    entry = by_item.get(item.id)
    options.serving = list(entry.orders) if entry is not None else []
    return options


async def assign(db: AsyncSession, item_id: int, order_id: int | None) -> int:
    """Assign a queue job's product plate to an open order (None: back to sharing as usual).

    Returns the product id; the caller plans it again and commits. Raises
    MoveError when the plate cannot be assigned or the order is not one of its
    products' open orders.
    """
    options = await order_options(db, item_id)
    job = options.job
    if not options.assignable:
        raise MoveError(
            409, options.reason or NOT_ACTIVE, "Only a waiting or printing plate can be assigned to an order"
        )
    order = next((o for o in options.orders if o.id == order_id), None) if order_id is not None else None
    if order_id is not None and order is None:
        raise MoveError(400, NOT_AN_ORDER, "The order is not an open order of this plate's product")
    before = job.for_order_id
    job.for_order_id = order_id
    if order_id is not None and job.stock_order_id is not None:
        # Printed for stock until now: the order's from here on, and its stock order queues another.
        job.stock_order_id = None
        job.stock_moved_up = False
    if job.by_hand:
        # Queued by hand: it counts for the order it is assigned to; taken off it,
        # it counts as plates printed by hand do.
        job.counted = True if order_id is not None else options.hand_prints_count
    await db.flush()
    label = options.tags[order.id].label if order is not None else None
    plate = await svc.load_plate(db, job.product_plate_id) if job.product_plate_id is not None else None
    decision_trace.planner_assign(
        options.item,
        svc.plate_label(plate) if plate is not None else f"job {job.id}",
        order_label=label,
        product_id=job.product_id,
    )
    logger.info(
        "[PRODUCTS] Queue job %s (job %s, product %s): assigned to order %s (was %s)",
        item_id,
        job.id,
        job.product_id,
        order_id,
        before,
    )
    return job.product_id
