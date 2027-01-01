"""Splitting a plate of the product planner's into smaller plates (fork).

A waiting planner job printing more than one piece (two lids, a lid and its
base, a box and its tray, pieces of two products on a shared plate) can print
them on several plates instead: plates of the family's, of the same model,
that together print the same pieces. ``splits`` lists the ways: two plates or
more, none of which can be left out, the ones printing nothing extra first,
then the fewest plates, then the shortest. Someone picks one, and a printer
for each of its plates (the one the plate is on, by default, when its tags let
it go there). Printers of the same model only, each plate through the model
guard (services/printer_model_guard) before anything changes, and the
before_flush guard refuses any that slipped through. Taking a part to a
printer of another model afterwards is a move (services/plate_move.py).

The new jobs are the user's: ``ProductJob.split_by_hand`` keeps them through
the next plans, as a job moved by hand is kept, while the orders need them (a
plan prints pieces on the fewest plates, so it would join them again). One put
on another printer than the plan's counts as moved too; its matched pieces
pair there when they can (``products.settle_moved_pairs``). A product plate's
file someone queued by hand splits too (``plate_move.product_job``); its new
jobs stay queued by hand, kept whatever the orders need.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.products import Product, ProductJob, ProductPlate
from backend.app.services import decision_trace, products as svc
from backend.app.services.plate_move import (
    BEING_SENT,
    GUARD,
    NOT_PLANNED,
    CoverPlate,
    MoveError,
    plate_times,
    product_job,
)
from backend.app.services.queue_reservations import model_key

logger = logging.getLogger(__name__)

# Why a plate cannot be split.
ONE_PIECE = "one_piece"  # it prints a single piece
NO_SMALLER = "no_smaller"  # no smaller plates of its model print its pieces (or none fits a printer)
# Why a split is refused.
NOT_A_SPLIT = "not_a_split"  # the plates asked for are not one of the ways to split it
# The ways offered, and the search's steps: a family's plates per model are few.
MAX_SPLITS = 8
SPLIT_STEPS = 50_000


@dataclass
class SplitPlate:
    option: CoverPlate
    # The printers it may go on (enabled, of its model, its tags let it, the
    # model guard passes), the default first: the plate's own printer when it may.
    printers: list[int]


@dataclass
class Split:
    plates: list[SplitPlate]
    # part id -> pieces printed beyond the plate's.
    surplus: dict[int, int] = field(default_factory=dict)

    @property
    def duration_s(self) -> int:
        return sum(p.option.duration_s for p in self.plates)


@dataclass
class SplitOptions:
    job: ProductJob
    item: PrintQueueItem
    # The pieces the plate prints: part id -> pieces.
    pieces: dict[int, int]
    # The products it prints for.
    products: list[Product]
    part_names: dict[int, str]
    # Every product of the family (a split's plate may be another one's): id -> name.
    product_names: dict[int, str]
    # The printer it is on now, and the model of its file.
    printer_id: int | None
    model: str | None
    splittable: bool
    reason: str | None
    splits: list[Split] = field(default_factory=list)
    printers: dict[int, Printer] = field(default_factory=dict)
    available: dict[int, bool] = field(default_factory=dict)
    # Matched parts by product: product id -> part id -> pieces per unit.
    sets: dict[int, dict[int, int]] = field(default_factory=dict)


def splits(options: list[CoverPlate], needs: dict[int, int]) -> list[list[CoverPlate]]:
    """Every way ``options`` print at least ``needs`` on two plates or more, none of which can be left out.

    A plate may repeat (two lids from the lid plate twice). The ones printing
    nothing extra first, then the fewest plates, then the shortest.
    """
    wanted = {part_id: n for part_id, n in needs.items() if n > 0}
    useful = [o for o in options if any(dict(o.pieces).get(p, 0) > 0 for p in wanted)]
    most = sum(wanted.values())
    found: list[list[CoverPlate]] = []
    steps = 0

    def made_by(chosen: list[CoverPlate]) -> dict[int, int]:
        made: dict[int, int] = {}
        for option in chosen:
            for part_id, n in option.pieces:
                made[part_id] = made.get(part_id, 0) + n
        return made

    def covers(made: dict[int, int]) -> bool:
        return all(made.get(p, 0) >= n for p, n in wanted.items())

    def none_spare(chosen: list[CoverPlate]) -> bool:
        made = made_by(chosen)
        for option in chosen:
            without = dict(made)
            for part_id, n in option.pieces:
                without[part_id] -= n
            if covers(without):
                return False
        return True

    def go(start: int, left: dict[int, int], chosen: list[CoverPlate]) -> None:
        nonlocal steps
        steps += 1
        if steps > SPLIT_STEPS:
            return
        if all(n <= 0 for n in left.values()):
            if len(chosen) >= 2 and none_spare(chosen):
                found.append(list(chosen))
            return
        if len(chosen) >= most:
            return
        for index in range(start, len(useful)):
            counts = dict(useful[index].pieces)
            # Each plate prints some piece still wanted: no plate for nothing.
            if not any(counts.get(p, 0) > 0 and n > 0 for p, n in left.items()):
                continue
            go(index, {p: n - counts.get(p, 0) for p, n in left.items()}, [*chosen, useful[index]])

    go(0, wanted, [])

    def score(chosen: list[CoverPlate]) -> tuple[int, int, int]:
        made = made_by(chosen)
        extra = sum(max(0, n - wanted.get(p, 0)) for p, n in made.items())
        return extra, len(chosen), sum(o.duration_s for o in chosen)

    return sorted(found, key=score)


async def split_options(db: AsyncSession, item_id: int) -> SplitOptions:
    """How a waiting planner job's plate may be split into smaller plates, and where each may print.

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
    placed_on = await svc._placed_on(db, [job], {item.id: item})
    printing_for = await svc.job_products(db, [job])
    plates = [plate for product in products for plate in product.plates if svc.plate_usable(plate)]
    own_plate = next((p for product in products for p in product.plates if p.id == job.product_plate_id), None)
    pieces = dict(svc.job_pieces(job, part_ids))
    options = SplitOptions(
        job=job,
        item=item,
        pieces=pieces,
        products=[p for p in products if p.id in printing_for.get(job.id, [job.product_id])],
        part_names=part_names,
        product_names={p.id: p.name for p in products},
        printer_id=placed_on.get(job.id, item.printer_id),
        model=svc.plate_model(own_plate.library_file) if own_plate is not None else None,
        splittable=True,
        reason=None,
    )
    for spec in specs:
        if spec.matched:
            options.sets.setdefault(spec.product_id, {})[spec.id] = spec.per_unit
    if job.status != "planned" or not await svc.waiting_jobs(db, [job]):
        options.splittable = False
        options.reason = BEING_SENT if job.status == "planned" and item.status == "pending" else NOT_PLANNED
        return options
    if sum(pieces.values()) < 2:
        options.splittable, options.reason = False, ONE_PIECE
        return options

    printers = list((await db.execute(select(Printer).order_by(Printer.id))).scalars())
    options.printers = {p.id: p for p in printers}
    if options.model is None and options.printer_id in options.printers:
        options.model = options.printers[options.printer_id].model
    model = model_key(options.model)
    inputs = await load_forecast_inputs(db)
    options.available = {p.id: bool(p.available) for p in inputs.printers}
    of_model = [
        plate
        for plate in plates
        if plate.id != job.product_plate_id and model and model_key(svc.plate_model(plate.library_file)) == model
    ]
    durations = await plate_times(db, of_model)
    candidates = [
        CoverPlate(plate, plate_pieces, durations[plate.id])
        for plate in of_model
        if (plate_pieces := svc.plate_pieces(plate, part_ids))
    ]
    routing = await svc.plate_tag_routing(db, of_model, [p.id for p in printers])
    same_model = [p for p in printers if p.is_active and model and model_key(p.model) == model]
    refusals: dict[tuple[int, int], str | None] = {}

    async def printers_for(plate: ProductPlate) -> list[int]:
        allowed, preferred = routing.get(plate.id, (None, frozenset()))
        fit = []
        for printer in same_model:
            if allowed is not None and printer.id not in allowed:
                continue
            key = (plate.id, printer.id)
            if key not in refusals:
                refusals[key] = await queue_job_refusal_async(
                    db, printer_id=printer.id, archive_id=None, library_file_id=plate.library_file_id
                )
            if refusals[key] is None:
                fit.append(printer.id)
        # The plate's own printer first, then the ones its tags give priority.
        return sorted(fit, key=lambda pid: (pid != options.printer_id, pid not in preferred, pid))

    for chosen in splits(candidates, pieces):
        split_plates = [SplitPlate(option, await printers_for(option.plate)) for option in chosen]
        if any(not p.printers for p in split_plates):
            continue
        made: dict[int, int] = {}
        for option in chosen:
            for part_id, n in option.pieces:
                made[part_id] = made.get(part_id, 0) + n
        surplus = {p: n - pieces.get(p, 0) for p, n in sorted(made.items()) if n > pieces.get(p, 0)}
        options.splits.append(Split(split_plates, surplus))
        if len(options.splits) >= MAX_SPLITS:
            break
    if not options.splits:
        options.splittable, options.reason = False, NO_SMALLER
    return options


@dataclass
class SplitResult:
    product_id: int
    # The queue jobs made, each with its printer, and the one they replace.
    created: list[int]
    printers: list[int]
    removed: list[int]
    split: Split


async def split_job(
    db: AsyncSession, item_id: int, chosen: list[tuple[int, int]], *, actor_id: int | None
) -> SplitResult:
    """Split a waiting planner job's plate into ``chosen``: (plate id, printer id) per new plate.

    The plates must be one of the ways ``split_options`` offers, each on a
    printer it lists for it. The new queue jobs take the old one's place in
    the queue, pinned to their printers and kept by the next plans as split by
    hand; the old one goes. The caller plans the product again and commits.
    Raises MoveError when it cannot be made.
    """
    from backend.app.services.print_defaults import default_print_options
    from backend.app.services.printer_model_guard import queue_job_refusal_async
    from backend.app.services.queue_position import lock_queue_positions

    options = await split_options(db, item_id)
    if not options.splittable:
        status = 409 if options.reason in (BEING_SENT, NOT_PLANNED) else 400
        raise MoveError(status, options.reason or NOT_PLANNED, "Only a waiting plate of the plan can be split")
    wanted = sorted(plate_id for plate_id, _ in chosen)
    split = next((s for s in options.splits if sorted(p.option.plate.id for p in s.plates) == wanted), None)
    if split is None:
        raise MoveError(400, NOT_A_SPLIT, "Those plates do not print this plate's pieces")
    # Each asked plate takes one of the split's plates with its id, in order.
    left = list(split.plates)
    placed: list[tuple[SplitPlate, int]] = []
    for plate_id, printer_id in chosen:
        match = next(p for p in left if p.option.plate.id == plate_id)
        left.remove(match)
        if printer_id not in match.printers:
            raise MoveError(400, GUARD, "The printer cannot print that plate")
        placed.append((match, printer_id))
    # The guard once more, right before writing (the before_flush guard checks again on flush).
    for split_plate, printer_id in placed:
        refusal = await queue_job_refusal_async(
            db, printer_id=printer_id, archive_id=None, library_file_id=split_plate.option.plate.library_file_id
        )
        if refusal:
            raise MoveError(400, GUARD, refusal)

    job, item = options.job, options.item
    # Still waiting and not being sent: the scheduler may have claimed it meanwhile.
    if not await svc.waiting_jobs(db, [job]):
        raise MoveError(409, BEING_SENT, "The plate is being sent to a printer already")
    await lock_queue_positions(db)
    position = item.position or 0
    waits = bool(job.awaiting_confirm)
    # Waiting for Start stays as it was by choice (the Base settings' "wait for Start"), apart
    # from a confirmation or a filament hold: those were for the old plate (svc.waits_for_start).
    manual = not job.awaiting_confirm and await svc.waits_for_start(db, [item], await svc.family_of(db, job.product_id))
    planned_printer = job.planned_printer_id if job.planned_printer_id is not None else job.printer_id
    matched_ids = {part_id for parts in options.sets.values() for part_id in parts}
    settings = await svc.read_plan_settings(db)
    defaults = await default_print_options(db)
    printer_models = dict((await db.execute(select(Printer.id, Printer.model))).all())
    old_id = item.id
    from_printer = options.printer_id

    if await svc._remove_waiting_jobs(db, [job]) != 1:
        raise MoveError(409, BEING_SENT, "The plate is being sent to a printer already")
    later = list(
        (
            await db.execute(
                select(PrintQueueItem).where(PrintQueueItem.status == "pending", PrintQueueItem.position >= position)
            )
        ).scalars()
    )
    for other in later:
        other.position = (other.position or 0) + len(placed)
    created: list[ProductJob] = []
    new_items: list[PrintQueueItem] = []
    for offset, (split_plate, printer_id) in enumerate(placed):
        option = split_plate.option
        new_item = await svc.new_plate_item(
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
        new_items.append(new_item)
        new_job = ProductJob(
            product_id=option.plate.product_id,
            product_plate_id=option.plate.id,
            queue_item_id=new_item.id,
            item_created_at=new_item.created_at,
            printer_id=printer_id,
            planned_printer_id=planned_printer,
            pinned=any(p in matched_ids for p, _ in option.pieces),
            status="planned",
            pieces={str(p): n for p, n in option.pieces},
            awaiting_confirm=waits,
            split_by_hand=True,
            # Queued by hand stays the user's (and counts as it did); an order it was assigned to stays.
            by_hand=bool(job.by_hand),
            counted=job.counted is not False,
            for_order_id=job.for_order_id,
            stock_order_id=job.stock_order_id,
            stock_moved_up=bool(job.stock_moved_up),
        )
        db.add(new_job)
        created.append(new_job)
    await db.flush()
    await svc.link_job_products(db, created)
    await db.flush()
    printers = [printer_id for _, printer_id in placed]
    decision_trace.planner_split(
        new_items,
        [svc.plate_label(p.option.plate) for p, _ in placed],
        printers,
        from_printer=from_printer,
        replaced=old_id,
        product_id=job.product_id,
    )
    logger.info(
        "[PRODUCTS] Split queue job %s (product %s, printer %s) into queue jobs %s on printers %s",
        old_id,
        job.product_id,
        from_printer,
        [i.id for i in new_items],
        printers,
    )
    return SplitResult(
        product_id=job.product_id,
        created=[i.id for i in new_items],
        printers=printers,
        removed=[old_id],
        split=split,
    )
