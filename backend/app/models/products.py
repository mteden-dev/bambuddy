"""Products made of printed parts, orders for them, and the jobs that print them (fork).

Fork-only tables, created by ``create_all`` like any model: the official image
has no model for them and never reads them, so going back to that image leaves
them behind untouched, and the queue jobs the planner made stay ordinary jobs.
See services/products.py and services/product_planner.py.
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, false, func, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base


class Product(Base):
    """Something made of several printed parts, such as a box: lid, base and tray."""

    __tablename__ = "custom_products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # An uploaded picture, relative to the data dir; without one the product
    # shows its first plate's thumbnail.
    thumbnail_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    parts: Mapped[list["ProductPart"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductPart.sort_order",
    )
    plates: Mapped[list["ProductPlate"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductPlate.sort_order",
    )
    # Shop SKUs that are this product (models/base_sync.py). Deleting the
    # product deletes them, never turns them into "not printed".
    skus: Mapped[list["ProductSku"]] = relationship(
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ProductSku.sku",
    )


class ProductPart(Base):
    """One part of a product and how many of it one product takes.

    Parts marked ``matched`` should all come from the same printer for one
    product: every printer prints walls a little differently, so a lid and a
    base printed on two machines may not fit as well.
    """

    __tablename__ = "custom_product_parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("custom_products.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    matched: Mapped[bool] = mapped_column(Boolean, default=False)
    # Work on the piece after it is printed before the product is done, such
    # as a tray glued into the base drying for an hour: the planner prints
    # such parts earlier.
    finish_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    product: Mapped["Product"] = relationship(back_populates="parts")


class ProductPlate(Base):
    """A sliced file (one plate of it) that prints pieces of a product's parts.

    The printer model is the file's own (``sliced_for_model``), so the same part
    usually has a plate per model, and per number of pieces: 1, 2, 3 on a P1S,
    more on an H2S. A plate may hold pieces of several parts.

    A plate may also print parts of other products (a mixed plate: two single
    and two double magazine holders, each a product of its own): it is then
    *shared*, and shows on every product whose parts it prints. ``product_id``
    is the product that holds it, always one whose parts it prints; when that
    product lets go of it (takes its pieces off, or is deleted) another of them
    takes it over. Products sharing plates are planned together
    (services/products.py, "families"), and none of them has matched parts.
    """

    __tablename__ = "custom_product_plates"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("custom_products.id", ondelete="CASCADE"), index=True)
    library_file_id: Mapped[int] = mapped_column(ForeignKey("library_files.id", ondelete="CASCADE"))
    # Plate index in a multi-plate file; None for a single-plate file.
    plate_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    product: Mapped["Product"] = relationship(back_populates="plates")
    library_file: Mapped["LibraryFile"] = relationship()
    pieces: Mapped[list["ProductPlatePart"]] = relationship(
        back_populates="plate",
        cascade="all, delete-orphan",
    )


class ProductPlatePart(Base):
    """How many pieces of one part a plate prints."""

    __tablename__ = "custom_product_plate_parts"

    plate_id: Mapped[int] = mapped_column(ForeignKey("custom_product_plates.id", ondelete="CASCADE"), primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("custom_product_parts.id", ondelete="CASCADE"), primary_key=True)
    pieces: Mapped[int] = mapped_column(Integer, default=1)

    plate: Mapped["ProductPlate"] = relationship(back_populates="pieces")


class ProductOrder(Base):
    """An order for some of a product.

    Open orders share the parts in stock in order (priority orders first, then
    due date, then when they came in), except what an order has already
    (``kept``), which no order that came in later takes. An order is done once
    its parts are all there; ``consumed``
    then records which pieces it took (part id -> printer id -> pieces, both
    as strings, printer "0" for pieces of unknown origin), and they leave the
    stock.
    """

    __tablename__ = "custom_product_orders"
    __table_args__ = (Index("uq_custom_product_orders_external", "external_source", "external_ref", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("custom_products.id", ondelete="CASCADE"), index=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    due_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # open, done, cancelled
    status: Mapped[str] = mapped_column(String(20), default="open")
    consumed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # A priority order: it takes the stock and its plates go to the front of
    # the print queue ahead of every other order, whatever their due dates
    # (services/products.py, "priority orders"). A Base order's follow it.
    priority: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # The record in another system (a shop) this order came from; both or neither.
    external_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Sent to print by a Print that waits for its confirmation (services/base_sync.py
    # ``hold``): planned like any other, but no job printing for it may start
    # (``ProductJob.awaiting_confirm``) until the Print is confirmed.
    awaiting_confirm: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # What an open order has (services/products.py, "what an order has"), so an
    # order that comes in later does not take it: ``stock`` (part id -> printer
    # id -> pieces) and ``jobs`` (job id -> part id -> pieces of a print under
    # way, in stock once it finishes), all keys strings. ``took`` (order id ->
    # part id -> pieces) says what it took of what other orders had, to make
    # its due date or as a priority order. None: nothing yet.
    kept: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ProductJob(Base):
    """A queue job the planner made for a product, and what it printed.

    ``pieces`` is a copy of the plate's pieces when the job was planned (part id
    as a string -> pieces), so editing the plate later does not change what a
    finished job counted. ``status`` follows the queue job: planned (waiting,
    the planner may replace it), printing, done, failed or cancelled. A done
    job's pieces are in stock on ``printer_id``, the printer that printed them,
    less the ones found bad when someone checked them (``rejected``, part id as
    a string -> pieces). Until ``checked_at`` its pieces count as good.

    Two kinds of waiting job are the user's, not the planner's, and a plan
    keeps them as they are: one queued by hand (``by_hand``: a plate's file
    printed from the library, the history or a printer card, linked when the
    planner finds it), and one moved by hand to another printer than the plan
    put it on (``planned_printer_id``). A moved job the orders no longer need
    still leaves the queue; one queued by hand never does.

    A finished job with bad pieces can be printed again from the check
    (``reprint_of_id`` on the new job, which counts as queued by hand).

    A job queued by hand counts only when the products settings say plates
    printed by hand count (``counted``); otherwise the planner prints the
    orders as if it were not there.
    """

    __tablename__ = "custom_product_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("custom_products.id", ondelete="CASCADE"), index=True)
    product_plate_id: Mapped[int | None] = mapped_column(
        ForeignKey("custom_product_plates.id", ondelete="SET NULL"), nullable=True
    )
    queue_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("print_queue.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The queue job's created_at: SQLite gives a freed id to the next job, so a
    # job created at another moment is not this one.
    item_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Planned printer, then the printer that took it. Plain ids: this is history.
    printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Pinned to its printer because it prints matched parts.
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    # The printer the plan put it on; a waiting job pinned or reserved elsewhere
    # was moved by hand. None for jobs from before it was kept (printer_id then).
    planned_printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # A matched part moved by hand (see services/products.piece_printer): True
    # when its pieces pair with the matched pieces on the printer it was moved
    # to (its set moved with it, or that printer has the other half), False or
    # None when they pair with any printer's. Each plan sets it for the moved
    # jobs not finished yet; a finished job keeps it, so stock already taken by
    # done orders keeps counting on the printer it was taken from.
    pairs_here: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Queued by hand (a plate's file printed outside the planner), linked so its
    # pieces count; the planner never replaces or removes it.
    by_hand: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Split by hand off a bigger plate of the plan's (services/plate_split.py):
    # the next plans keep it as it is, as one moved by hand, while the orders
    # need it (they would print its pieces on the fewest plates again otherwise).
    split_by_hand: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # The open order someone assigned it to by hand (a product order id): its
    # pieces go to that order first, also once printed, the rest as usual; the
    # next plans keep the job as it is. A plain id: an order that closes leaves
    # it free (services/products.order_reservations).
    for_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Its pieces count: in stock, as coming, for the orders. A plate printed by
    # hand while the products settings say such prints do not count is linked
    # (it shows, it can be checked) but counts for nothing, and its reprints
    # neither. Set when the job is linked; changing the setting later leaves
    # the jobs linked before as they are.
    counted: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    status: Mapped[str] = mapped_column(String(20), default="planned")
    pieces: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Someone looked at the finished pieces; rejected: part id (string) -> bad pieces.
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rejected: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Queued from the check of this finished job, to print its plate again.
    reprint_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The printer someone would rather it printed on: a nudge the next plans
    # weigh, not a pin. A plan that puts the plate elsewhere says why in
    # ``plan_info``, and the job that prints the plate next carries it on.
    preferred_printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # What the plan worked out for it: the filament it takes and what is left
    # on the spools after it, and why it is not on the preferred printer.
    plan_info: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # A waiting job printing for an order whose Print is not confirmed yet
    # (``ProductOrder.awaiting_confirm``): its queue job waits for Start and the
    # scheduler never sends it (services/print_confirm.py). Set by each plan.
    awaiting_confirm: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Prints for stock: the stock order it was made for (``StockOrder``, a plain
    # id). Its pieces go on the shelf, never to a customer's order, and the plans
    # of the orders leave it out (services/stock_orders.py). None: the orders'.
    stock_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # A waiting plate for stock someone moved ahead of other jobs by hand: it
    # keeps that place instead of going behind everything else again.
    stock_moved_up: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class ProductJobProduct(Base):
    """Another product a job prints pieces for: its plate is shared (a mixed plate).

    ``ProductJob.product_id`` is the plate's holder when the job was made; a row
    here for each other product whose parts are in the job's ``pieces``, so the
    job counts for that product too (stock, orders, checks). Kept when the plate
    changes later: what a finished job printed is history.
    """

    __tablename__ = "custom_product_job_products"

    job_id: Mapped[int] = mapped_column(ForeignKey("custom_product_jobs.id", ondelete="CASCADE"), primary_key=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("custom_products.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class ProductStockAdjustment(Base):
    """A correction to the parts in stock: a bad piece thrown away, pieces found."""

    __tablename__ = "custom_product_stock"

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("custom_product_parts.id", ondelete="CASCADE"), index=True)
    # The printer that made the pieces; None when unknown.
    printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delta: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ProductShelfMove(Base):
    """Pieces in stock put on the shelf (+) or taken off it (-).

    The shelf is the part of the stock no order takes by itself: pieces left
    over when a new order comes in, the product's stock corrected by hand,
    boxes a withdrawn order gave back. An order counts shelf pieces only when
    someone marks them as had for it ("I have it"). The shelf of a part on a
    printer is the sum of its moves, never more than the stock there.
    """

    __tablename__ = "custom_product_shelf"

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("custom_product_parts.id", ondelete="CASCADE"), index=True)
    # The printer that made the pieces; None when unknown.
    printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delta: Mapped[int] = mapped_column(Integer)
    # Why (services/products.py SHELF_*): surplus, correction, returned, reclaim, take, give_back, release, lost.
    kind: Mapped[str] = mapped_column(String(16))
    # The Base order a take, give back, return or release was for.
    base_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class StockOrder(Base):
    """Products to print for stock, behind every customer's order (services/stock_orders.py).

    Not a ``ProductOrder``: no customer waits for it, it takes nothing from the
    stock and the orders' plans do not see it. Its plates wait at the end of the
    queue, a few per printer at a time; what they print goes on the shelf.
    """

    __tablename__ = "custom_stock_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # open, done, cancelled
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open", index=True)
    # Its plates wait for someone to press Start (whoever made it needs a review).
    manual_start: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    lines: Mapped[list["StockOrderLine"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="StockOrderLine.sort_order",
    )


class StockOrderLine(Base):
    """One product of a stock order and how many of it to print."""

    __tablename__ = "custom_stock_order_lines"
    __table_args__ = (Index("uq_custom_stock_order_lines_product", "order_id", "product_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("custom_stock_orders.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("custom_products.id", ondelete="CASCADE"), index=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    order: Mapped["StockOrder"] = relationship(back_populates="lines")


from backend.app.models.base_sync import ProductSku  # noqa: E402
from backend.app.models.library import LibraryFile  # noqa: E402
