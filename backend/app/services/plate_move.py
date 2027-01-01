"""Moving a plate of the product planner's to another printer, of any model (fork).

Someone picks a printer for a waiting planner job (a plate in the queue, on
the timeline or in an order's plates), and the pieces it prints go there:
printed by the plates of that printer's model that print them (the cheapest
cover: fewest plates, then fewest extra pieces, then the shortest time),
pinned to it. An H2S lid moved to a P1S becomes the P1S lid plate; a mixed
H2S plate may become several P1S plates (``MoveTarget.split``) or print
pieces nobody asked for (``surplus``). The new jobs are the user's (moved by
hand: ``planned_printer_id`` stays the plan's printer), so the next plans
keep them and plan the rest around them; their matched pieces pair on the
printer they went to when they can (``products.settle_moved_pairs``).

A job printing matched parts takes the waiting jobs of its set on the same
printer along (a lid goes with its base: ``group``); a half already printing
or printed elsewhere stays, and the options say whether the moved half finds
its other half on the new printer (``pairs``).

A product plate's file someone queued by hand moves too (linked first when
the plan has not linked it yet: ``product_job``); its new jobs stay queued by
hand (``by_hand``), so the plans keep them whatever the orders need, and
alone (it takes no plan's jobs along).

Never a file on a printer of another model (services/printer_model_guard):
the cover only takes plates of the printer's model, each one is checked by
the model guard before anything changes, and the before_flush guard refuses
any that slipped through. Printer tags hold as in the planner (a box never
goes to the printer kept for trays). A tag the printers carrying it give
priority (``priority``: services/printer_tags) is a preference, not a
requirement: the pieces may move to any printer of the model (trays off the
tray printer while it is busy), and the option says it is not the printer
they prefer (``tag_note`` "prefers"). A required tag the printer lacks, or an
exclusive printer the plates have no tag of, refuses it, and the option says
which tags and which printers would have to give priority (``tag_note``
"missing" / "exclusive").
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.products import Product, ProductJob, ProductPlate
from backend.app.services import decision_trace, product_planner as planner, products as svc
from backend.app.services.queue_reservations import model_key

logger = logging.getLogger(__name__)

# Why a job cannot move at all.
NOT_PLANNED = "not_planned"  # not a waiting job of a product plate's (started, gone)
BEING_SENT = "being_sent"  # the scheduler is sending it
# Why a printer cannot take it.
CURRENT = "current"  # it is there already
DISABLED = "disabled"  # the printer is switched off in Bambuddy
NO_MODEL = "no_model"  # the printer has no model set
NO_PLATE = "no_plate"  # no plate of the printer's model prints these pieces
TAGS = "tags"  # the plates' printer tags keep them off it
GUARD = "guard"  # the model guard refuses a plate's file there
# What the printer tags say of a printer (``MoveTarget.tag_note``).
TAG_MISSING = "missing"  # it lacks a tag the plates require (one no printer carrying it gives priority)
TAG_EXCLUSIVE = "exclusive"  # it takes only jobs with its tags, and the plates have none of them
TAG_PREFERS = "prefers"  # it may take them, but their tags prefer other printers (``priority``)
# The cover search stops after this many steps: a family's plates per model are few.
COVER_STEPS = 20_000


class MoveError(Exception):
    """A move that cannot be made: ``status`` is the HTTP status, ``code`` says why."""

    def __init__(self, status: int, code: str, detail: str | None = None):
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class CoverPlate:
    plate: ProductPlate
    pieces: planner.Pieces
    duration_s: int


@dataclass
class MoveTarget:
    """A printer the moved pieces may go to, on which plates, and what that changes."""

    printer: Printer
    available: bool
    allowed: bool
    reason: str | None = None
    # The guard's words, for ``reason == GUARD``.
    detail: str | None = None
    plates: list[CoverPlate] = field(default_factory=list)
    # part id -> pieces printed beyond the ones moved.
    surplus: dict[int, int] = field(default_factory=dict)
    # More plates than the jobs moved: the pieces split over several plates.
    split: bool = False
    # Other files than now (another model, or other plates of it).
    swap: bool = False
    # Matched pieces moved: "here" when they make a set on the printer (with
    # each other or the other half there), "elsewhere" when they pair with
    # another printer's (walls from two printers); None without matched pieces.
    pairs: str | None = None
    # What the printer tags say (TAG_MISSING / TAG_EXCLUSIVE with ``reason == TAGS``,
    # TAG_PREFERS on an allowed printer), the tags it is about, and the printers:
    # for "missing" the ones carrying the tags without priority (giving it would
    # let the pieces here), for "prefers" the ones the tags prefer.
    tag_note: str | None = None
    tag_names: list[str] = field(default_factory=list)
    tag_printers: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> int:
        return sum(p.duration_s for p in self.plates)


@dataclass
class _Tags:
    """The printer tags, read once for the options: what each plate asks and each printer carries."""

    printers: dict  # printer id -> printer_tags.PrinterTags
    soft: frozenset[int]
    used: frozenset[int]
    names: dict[int, str]
    file_tags: dict[int, frozenset[int]]
    printer_names: dict[int, str]

    @classmethod
    async def load(cls, db: AsyncSession, plates: list[ProductPlate], printers: list[Printer]) -> _Tags:
        from backend.app.services.printer_tags import read_printer_tags, soft_tags, tag_names

        names = await tag_names(db)
        tags = await read_printer_tags(db, names)
        return cls(
            printers=tags,
            soft=soft_tags(tags),
            used=frozenset().union(*(t.tag_ids for t in tags.values())) if tags else frozenset(),
            names=names,
            file_tags=await svc._file_tag_ids(db, {p.library_file_id for p in plates if p.library_file_id}),
            printer_names={p.id: p.name for p in printers},
        )

    def wanted(self, plate: ProductPlate) -> frozenset[int]:
        return self.file_tags.get(plate.library_file_id, frozenset()) & self.used

    def label(self, tag_ids) -> list[str]:
        return sorted((self.names.get(t, f"#{t}") for t in tag_ids), key=str.lower)

    def printer_label(self, printer_ids) -> list[str]:
        return sorted((self.printer_names.get(p, f"#{p}") for p in printer_ids), key=str.lower)

    def refusal(self, target: MoveTarget, plates: list[CoverPlate]) -> None:
        """Why the tags keep ``plates`` (a cover of the model's, tags or not) off the target's printer."""
        from backend.app.services.printer_tags import NO_TAGS

        here = self.printers.get(target.printer.id, NO_TAGS)
        missing: set[int] = set()
        exclusive = False
        for option in plates:
            wanted = self.wanted(option.plate)
            lacks = (wanted - self.soft) - here.tag_ids
            missing |= lacks
            if not lacks and here.exclusive and here.tag_ids and not wanted & here.tag_ids:
                exclusive = True
        if missing:
            target.tag_note = TAG_MISSING
            target.tag_names = self.label(missing)
            target.tag_printers = self.printer_label(
                pid for pid, tags in self.printers.items() if tags.tag_ids & missing and not tags.priority
            )
        elif exclusive:
            target.tag_note = TAG_EXCLUSIVE
            target.tag_names = self.label(here.tag_ids)

    def preference(self, target: MoveTarget, preferred: frozenset[int]) -> None:
        """On an allowed printer: whether the chosen plates' soft tags prefer other printers."""
        if not preferred or target.printer.id in preferred:
            return
        target.tag_note = TAG_PREFERS
        target.tag_names = self.label(frozenset().union(*(self.wanted(o.plate) for o in target.plates)) & self.soft)
        target.tag_printers = self.printer_label(preferred)


@dataclass
class MoveOptions:
    job: ProductJob
    item: PrintQueueItem
    # The job, then the waiting jobs of its set that move with it.
    group: list[ProductJob]
    items: dict[int, PrintQueueItem]
    # Every piece moved: part id -> pieces.
    pieces: dict[int, int]
    # The products the moved jobs print for.
    products: list[Product]
    part_names: dict[int, str]
    # The printer the job is on now.
    printer_id: int | None
    movable: bool
    reason: str | None
    targets: list[MoveTarget] = field(default_factory=list)
    # The family's matched part ids (a new job printing one is pinned as matched).
    matched_parts: set[int] = field(default_factory=set)


def cover(options: list[CoverPlate], needs: dict[int, int]) -> list[CoverPlate] | None:
    """The plates printing at least ``needs``: fewest plates, then fewest extra pieces, then shortest.

    None when no combination of ``options`` prints every piece.
    """
    wanted = {part_id: n for part_id, n in needs.items() if n > 0}
    if not wanted:
        return []
    useful = [o for o in options if any(dict(o.pieces).get(p, 0) > 0 for p in wanted)]
    best: tuple[tuple[int, int, int], list[CoverPlate]] | None = None
    steps = 0

    def score(chosen: list[CoverPlate]) -> tuple[int, int, int]:
        made: dict[int, int] = {}
        for option in chosen:
            for part_id, n in option.pieces:
                made[part_id] = made.get(part_id, 0) + n
        extra = sum(n - wanted.get(part_id, 0) for part_id, n in made.items())
        return len(chosen), extra, sum(o.duration_s for o in chosen)

    def go(left: dict[int, int], chosen: list[CoverPlate]) -> None:
        nonlocal best, steps
        steps += 1
        if steps > COVER_STEPS:
            return
        if all(n <= 0 for n in left.values()):
            candidate = (score(chosen), list(chosen))
            if best is None or candidate[0] < best[0]:
                best = candidate
            return
        if best is not None and len(chosen) + 1 > best[0][0]:
            return
        part_id = min(p for p, n in left.items() if n > 0)
        for option in useful:
            counts = dict(option.pieces)
            if counts.get(part_id, 0) <= 0:
                continue
            go({p: n - counts.get(p, 0) for p, n in left.items()}, [*chosen, option])

    go(wanted, [])
    return best[1] if best is not None else None


async def plate_times(db: AsyncSession, plates: list[ProductPlate]) -> dict[int, int]:
    """Plate id -> the time the plan counts for it: its history's (``learn_history``), else the slicer's."""
    from backend.app.services.plate_history import load_plate_history

    estimates = {plate.id: est for plate in plates if (est := svc.plate_duration(plate)) is not None}
    settings = await svc.read_plan_settings(db)
    history = await load_plate_history(db, plates, estimates) if settings.learn_history else {}
    times = {}
    for plate in plates:
        learned = history.get(plate.id)
        times[plate.id] = int(
            (learned.duration_s if learned else None) or estimates.get(plate.id) or svc.DEFAULT_DURATION_S
        )
    return times


async def product_job(db: AsyncSession, item: PrintQueueItem) -> ProductJob | None:
    """The product job behind a queue job: the planner's, or one queued by hand printing a product
    plate's file (linked here when nothing linked it yet, as the next plan would)."""
    job = await svc.job_of_item(db, item)
    if job is None:
        linked = await svc.link_hand_jobs(db, item_ids=[item.id])
        job = next((j for j in linked if j.queue_item_id == item.id), None)
    return job


def _matched_of(job: ProductJob, matched: dict[int, int], part_ids: set[int]) -> dict[int, int]:
    return {p: n for p, n in svc.job_pieces(job, part_ids) if p in matched}


async def _group(
    job: ProductJob,
    waiting: list[ProductJob],
    placed_on: dict[int, int],
    items: dict[int, PrintQueueItem],
    matched: dict[int, int],
    part_ids: set[int],
) -> list[ProductJob]:
    """The job, and the waiting jobs of its set on the same printer that go along with it.

    Only for a job printing matched parts: the planner's waiting jobs of the
    same product pinned on the same printer that print the matched parts this
    one does not, in queue order, as many as make its sets whole.
    """
    own = _matched_of(job, matched, part_ids)
    if not own:
        return [job]
    units = max(math.ceil(n / matched[p]) for p, n in own.items())
    need = {p: units * per for p, per in matched.items() if p not in own}
    here = placed_on.get(job.id)
    mates: list[ProductJob] = []
    for other in sorted(waiting, key=lambda j: (items[j.queue_item_id or -1].position or 0, j.id)):
        if not any(n > 0 for n in need.values()):
            break
        if other.id == job.id or other.by_hand or other.product_id != job.product_id or not other.pinned:
            continue
        if placed_on.get(other.id) != here:
            continue
        theirs = _matched_of(other, matched, part_ids)
        if set(theirs) & set(own) or not any(need.get(p, 0) > 0 for p in theirs):
            continue
        mates.append(other)
        for p, n in theirs.items():
            need[p] = need.get(p, 0) - n
    return [job, *mates]


def _pairs_on(
    printer_id: int,
    moved: dict[int, int],
    matched: dict[int, int],
    stock: planner.Pool,
    staying: list[tuple[ProductJob, int | None]],
    part_ids: set[int],
) -> str | None:
    """Whether matched pieces moved to a printer make a set there (with each other or what is there).

    ``staying``: the jobs that stay, each with the printer it is on; one moved
    there by hand pairs with any printer's and is left out.
    """
    if not moved:
        return None
    base = {p: max(0, stock.get(p, {}).get(printer_id, 0)) for p in matched}
    for job, on in staying:
        moved_by_hand = job.pinned and job.planned_printer_id is not None and on != job.planned_printer_id
        if on == printer_id and not (moved_by_hand and not job.pairs_here):
            for p, n in _matched_of(job, matched, part_ids).items():
                base[p] += n
    after = {p: base[p] + moved.get(p, 0) for p in matched}

    def sets(pool: dict[int, int]) -> int:
        return min(pool[p] // per for p, per in matched.items())

    return "here" if sets(after) > sets(base) else "elsewhere"


async def move_options(db: AsyncSession, item_id: int) -> MoveOptions:
    """Where a waiting planner job may move, on which plates, and what each move changes.

    Raises MoveError(404) when the queue job is not the planner's.
    """
    from backend.app.services.printer_model_guard import queue_job_refusal_async
    from backend.app.services.queue_forecast import load_forecast_inputs

    item = await db.get(PrintQueueItem, item_id)
    job = await product_job(db, item) if item is not None else None
    if item is None or job is None:
        raise MoveError(404, NOT_PLANNED, "The planner did not make this job for an order")
    family = await svc.family_of(db, job.product_id)
    products = [p for pid in family if (p := await svc.load_product(db, pid)) is not None]
    specs = [spec for product in products for spec in svc.part_specs(product)]
    part_ids = {s.id for s in specs}
    part_names = {p.id: p.name for product in products for p in product.parts}
    # A plate printing for stock goes with its stock order's plates, an order's with the orders'.
    for_stock = job.stock_order_id
    jobs = [
        j
        for j in await svc.active_jobs_of(db, tuple(p.id for p in products), stock=for_stock is not None)
        if j.stock_order_id == for_stock
    ]
    waiting = await svc.waiting_jobs(db, jobs)
    items = {
        i.id: i
        for i in (
            await db.execute(
                select(PrintQueueItem).where(
                    PrintQueueItem.id.in_([j.queue_item_id for j in jobs if j.queue_item_id is not None])
                )
            )
        ).scalars()
    }
    items.setdefault(item.id, item)
    placed_on = await svc._placed_on(db, waiting, items)
    printing_for = await svc.job_products(db, [job])
    its = [p for p in products if p.id in printing_for.get(job.id, [job.product_id])]
    options = MoveOptions(
        job=job,
        item=item,
        group=[job],
        items=items,
        pieces=dict(svc.job_pieces(job, part_ids)),
        products=its,
        part_names=part_names,
        printer_id=placed_on.get(job.id, item.printer_id),
        movable=True,
        reason=None,
        matched_parts={s.id for s in specs if s.matched},
    )
    if job.status != "planned" or job not in waiting:
        options.movable = False
        options.reason = BEING_SENT if job.status == "planned" and item.status == "pending" else NOT_PLANNED
        return options

    matched = {s.id: s.per_unit for s in specs if s.matched and s.product_id == job.product_id}
    # One queued by hand moves alone: the plan's jobs stay the plan's.
    options.group = [job] if job.by_hand else await _group(job, waiting, placed_on, items, matched, part_ids)
    pieces: dict[int, int] = {}
    moved_matched: dict[int, int] = {}
    for member in options.group:
        for p, n in svc.job_pieces(member, part_ids):
            pieces[p] = pieces.get(p, 0) + n
            if p in matched:
                moved_matched[p] = moved_matched.get(p, 0) + n
    options.pieces = pieces
    for member in options.group[1:]:
        for pid in (await svc.job_products(db, [member])).get(member.id, []):
            if pid not in {p.id for p in options.products}:
                options.products += [p for p in products if p.id == pid]

    # Every usable plate of the family, with the time the plan would count.
    plates = [plate for product in products for plate in product.plates if svc.plate_usable(plate)]
    durations = await plate_times(db, plates)
    printers = list((await db.execute(select(Printer).order_by(Printer.id))).scalars())
    routing = await svc.plate_tag_routing(db, plates, [p.id for p in printers])
    tags = await _Tags.load(db, plates, printers)
    inputs = await load_forecast_inputs(db)
    available = {p.id: bool(p.available) for p in inputs.printers}
    # Where the moved matched pieces pair: with the stock, the printing jobs and
    # the waiting jobs that stay (as the next plan counts them).
    own_product = next((p for p in products if p.id == job.product_id), None)
    stock: planner.Pool = {}
    if own_product is not None and matched:
        from backend.app.services import stock_orders

        stock = (
            await stock_orders.printed(db, for_stock, {p.id for p in own_product.parts})
            if for_stock is not None
            else await svc.order_pool(db, own_product)
        )
    group_ids = {member.id for member in options.group}
    staying = [
        (j, placed_on.get(j.id, j.printer_id) if j in waiting else j.printer_id)
        for j in jobs
        if j.id not in group_ids and (j.status == "printing" or j in waiting)
    ]
    current_files = sorted(
        (items[m.queue_item_id or -1].library_file_id or 0, items[m.queue_item_id or -1].plate_id or 0)
        for m in options.group
    )

    for printer in printers:
        target = MoveTarget(printer=printer, available=available.get(printer.id, False), allowed=False)
        options.targets.append(target)
        model = model_key(printer.model)
        if printer.id == options.printer_id:
            target.reason = CURRENT
            continue
        if not printer.is_active:
            target.reason = DISABLED
            continue
        if not model:
            target.reason = NO_MODEL
            continue
        of_model = []
        kept_off = False
        for plate in plates:
            if model_key(svc.plate_model(plate.library_file)) != model:
                continue
            plate_pieces = svc.plate_pieces(plate, part_ids)
            if not plate_pieces:
                continue
            allowed = routing.get(plate.id, (None, frozenset()))[0]
            if allowed is not None and printer.id not in allowed:
                kept_off = True
                continue
            of_model.append(CoverPlate(plate, plate_pieces, durations[plate.id]))
        chosen = cover(of_model, pieces)
        if chosen is None:
            untagged = cover(_all_of_model(plates, model, part_ids, durations), pieces) if kept_off else None
            target.reason = TAGS if untagged is not None else NO_PLATE
            if untagged is not None:
                tags.refusal(target, untagged)
            continue
        refusal = None
        for option in chosen:
            refusal = await queue_job_refusal_async(
                db, printer_id=printer.id, archive_id=None, library_file_id=option.plate.library_file_id
            )
            if refusal:
                break
        if refusal:
            target.reason, target.detail = GUARD, refusal
            continue
        made: dict[int, int] = {}
        for option in chosen:
            for p, n in option.pieces:
                made[p] = made.get(p, 0) + n
        target.allowed = True
        target.plates = chosen
        target.surplus = {p: n - pieces.get(p, 0) for p, n in sorted(made.items()) if n > pieces.get(p, 0)}
        target.split = len(chosen) > len(options.group)
        target.swap = sorted((o.plate.library_file_id or 0, o.plate.plate_id or 0) for o in chosen) != current_files
        target.pairs = _pairs_on(printer.id, moved_matched, matched, stock, staying, part_ids)
        tags.preference(
            target,
            frozenset().union(*(routing.get(o.plate.id, (None, frozenset()))[1] for o in chosen)),
        )
    return options


def _all_of_model(
    plates: list[ProductPlate], model: str, part_ids: set[int], durations: dict[int, int]
) -> list[CoverPlate]:
    """Every plate of a model, tags or not: whether the tags are what keeps the pieces off a printer."""
    return [
        CoverPlate(plate, pieces, durations.get(plate.id) or svc.DEFAULT_DURATION_S)
        for plate in plates
        if model_key(svc.plate_model(plate.library_file)) == model and (pieces := svc.plate_pieces(plate, part_ids))
    ]


@dataclass
class MoveResult:
    product_id: int
    # The queue jobs made on the new printer, and the ones they replace.
    created: list[int]
    removed: list[int]
    target: MoveTarget


async def move_job(db: AsyncSession, item_id: int, printer_id: int, *, actor_id: int | None) -> MoveResult:
    """Move a waiting planner job (and the rest of its set) to ``printer_id``, on that printer's plates.

    The new queue jobs take the place of the first moved one in the queue,
    pinned to the printer and counted as moved by hand; the old ones go. The
    caller plans the product again (the plan keeps the moved jobs) and commits.
    Raises MoveError when it cannot be made.
    """
    from backend.app.services.print_defaults import default_print_options
    from backend.app.services.printer_model_guard import queue_job_refusal_async
    from backend.app.services.queue_position import lock_queue_positions

    options = await move_options(db, item_id)
    if not options.movable:
        raise MoveError(409, options.reason or NOT_PLANNED, "Only a waiting plate of the plan can be moved")
    target = next((t for t in options.targets if t.printer.id == printer_id), None)
    if target is None:
        raise MoveError(400, DISABLED, "Printer not found")
    if not target.allowed:
        raise MoveError(400, target.reason or NO_PLATE, target.detail or "The printer cannot print these parts")
    # The guard once more, right before writing (the before_flush guard checks again on flush).
    for option in target.plates:
        refusal = await queue_job_refusal_async(
            db, printer_id=printer_id, archive_id=None, library_file_id=option.plate.library_file_id
        )
        if refusal:
            raise MoveError(400, GUARD, refusal)

    group = options.group
    old_items = [options.items[j.queue_item_id or -1] for j in group]
    # Still waiting and not being sent: the scheduler may have claimed one meanwhile.
    if len(await svc.waiting_jobs(db, group)) != len(group):
        raise MoveError(409, BEING_SENT, "The plate is being sent to a printer already")
    await lock_queue_positions(db)
    position = min(i.position or 0 for i in old_items)
    waits = any(j.awaiting_confirm for j in group)
    # Waiting for Start stays as it was by choice (the Base settings' "wait for Start"), apart
    # from a confirmation or a filament hold: those were for the old printer (svc.waits_for_start).
    manual = await svc.waits_for_start(
        db,
        [i for i, j in zip(old_items, group, strict=True) if not j.awaiting_confirm],
        await svc.family_of(db, options.job.product_id),
    )
    planned_printer = group[0].planned_printer_id if group[0].planned_printer_id is not None else group[0].printer_id
    settings = await svc.read_plan_settings(db)
    defaults = await default_print_options(db)
    printer_models = dict((await db.execute(select(Printer.id, Printer.model))).all())
    matched_ids = options.matched_parts
    from_printer = options.printer_id
    old_ids = [i.id for i in old_items]
    # Queued by hand stays the user's (and counts as it did); the plan's stays the plan's.
    by_hand = bool(options.job.by_hand)
    counted = options.job.counted is not False
    # An order the plate was assigned to by hand stays its order.
    for_order = next((j.for_order_id for j in group if j.for_order_id is not None), None)
    # One printing for stock still does, in the place someone gave it.
    for_stock = options.job.stock_order_id
    moved_up = any(j.stock_moved_up for j in group)

    # The old jobs go first: their places in the queue are taken by the new ones.
    removed = await svc._remove_waiting_jobs(db, group)
    if removed != len(group):
        raise MoveError(409, BEING_SENT, "The plate is being sent to a printer already")
    later = list(
        (
            await db.execute(
                select(PrintQueueItem).where(PrintQueueItem.status == "pending", PrintQueueItem.position >= position)
            )
        ).scalars()
    )
    for other in later:
        other.position = (other.position or 0) + len(target.plates)
    created: list[ProductJob] = []
    new_items: list[PrintQueueItem] = []
    for offset, option in enumerate(target.plates):
        item = await svc.new_plate_item(
            db,
            option.plate,
            printer_id=printer_id,
            pinned=True,
            duration_s=option.duration_s,
            position=position + offset,
            manual_start=manual,
            waits=waits,
            actor_id=actor_id,
            defaults=defaults,
            force_color=settings.force_color,
            printer_models=printer_models,
        )
        new_items.append(item)
        new_job = ProductJob(
            product_id=option.plate.product_id,
            product_plate_id=option.plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=printer_id,
            planned_printer_id=planned_printer,
            pinned=any(p in matched_ids for p, _ in option.pieces),
            status="planned",
            pieces={str(p): n for p, n in option.pieces},
            awaiting_confirm=waits,
            by_hand=by_hand,
            counted=counted,
            for_order_id=for_order,
            stock_order_id=for_stock,
            stock_moved_up=moved_up,
        )
        db.add(new_job)
        created.append(new_job)
    await db.flush()
    await svc.link_job_products(db, created)
    await db.flush()
    decision_trace.planner_move(
        new_items,
        [svc.plate_label(o.plate) for o in target.plates],
        from_printer=from_printer,
        to_printer=printer_id,
        replaced=old_ids,
        product_id=options.job.product_id,
    )
    logger.info(
        "[PRODUCTS] Moved queue jobs %s (product %s) from printer %s to printer %s as queue jobs %s",
        old_ids,
        options.job.product_id,
        from_printer,
        printer_id,
        [i.id for i in new_items],
    )
    return MoveResult(
        product_id=options.job.product_id,
        created=[i.id for i in new_items],
        removed=old_ids,
        target=target,
    )
