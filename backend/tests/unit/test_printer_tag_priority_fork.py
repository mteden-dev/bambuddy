"""Printer tags with priority: trays to the tray printer first, elsewhere when it is busy (fork).

The farm keeps one P1S for trays: it carries the Tray tag, takes only tagged
jobs (``exclusive``) and gives the tag priority (``priority``). A tray goes
there first; another printer takes it only while the tray printer cannot start
it and is not about to finish a print (the planner's preference margin), and
the product planner puts a tray elsewhere only when that is done sooner by more
than the margin. Boxes never go on the tray printer (services/printer_tags,
services/queue_reservations, services/product_planner).
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import select

from backend.app.core.printer_scope import ALL_PRINTERS, PrinterScope
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.services.decision_trace import scope_refusal
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.printer_tags import (
    PRINTER_TAGS_KEY,
    PrinterTags,
    TagRouting,
    preferred_printers,
    printer_queue_filter,
    read_printer_tags,
    soft_tags,
    write_printer_tags,
)
from backend.app.services.product_planner import (
    OrderNeed,
    PartSpec,
    PlanInputs,
    PlannerPrinter,
    PlateOption,
    plan,
)
from backend.app.services.queue_forecast import ForecastJob, ForecastPrinter, place_jobs
from backend.app.services.queue_reservations import QueueReservations, reserve

# The farm fixture: printers 1-3 (P1S, printer 1 the least worn), tags tray /
# left / toy, file 10 tagged tray + toy (a tray), file 11 untagged (a box).
from backend.tests.unit.test_printer_tags_fork import TRAY, _add_job, _load, farm  # noqa: F401

TRAY_PRINTER = 3


async def _tray_printer(ctx, *, priority: bool = True, exclusive: bool = True) -> None:
    async with ctx.session_maker() as db:
        await write_printer_tags(db, TRAY_PRINTER, {TRAY}, exclusive, priority)
        await db.commit()


def _status(printing: dict[int, int]):
    """printer_manager.get_status: ``printing`` is printer id -> minutes left."""
    return lambda pid: SimpleNamespace(state="RUNNING", remaining_time=printing[pid]) if pid in printing else None


class TestSoftTags:
    def test_a_tag_only_priority_printers_carry_is_soft(self):
        printers = {3: PrinterTags(frozenset({TRAY}), exclusive=True, priority=True), 1: PrinterTags()}
        assert soft_tags(printers) == frozenset({TRAY})

    def test_a_tag_a_printer_without_priority_carries_too_stays_a_requirement(self):
        printers = {3: PrinterTags(frozenset({TRAY}), priority=True), 2: PrinterTags(frozenset({TRAY}))}
        assert soft_tags(printers) == frozenset()

    def test_a_printer_need_not_carry_a_soft_tag(self):
        assert PrinterTags().accepts(frozenset({TRAY}), soft=frozenset({TRAY}))
        assert not PrinterTags().accepts(frozenset({TRAY}))

    def test_an_exclusive_printer_still_refuses_jobs_without_its_tags(self):
        tray = PrinterTags(frozenset({TRAY}), exclusive=True, priority=True)
        assert not tray.accepts(frozenset(), soft=frozenset({TRAY}))
        assert tray.accepts(frozenset({TRAY}), soft=frozenset({TRAY}))

    def test_the_preferred_printers_are_the_ones_with_the_soft_tags(self):
        printers = {3: PrinterTags(frozenset({TRAY}), exclusive=True, priority=True), 1: PrinterTags()}
        assert preferred_printers(printers, frozenset({TRAY}), frozenset({TRAY})) == frozenset({3})
        assert preferred_printers(printers, frozenset(), frozenset({TRAY})) == frozenset()


class TestStorage:
    async def test_priority_is_kept_and_read_back(self, farm):
        await _tray_printer(farm)
        async with farm.session_maker() as db:
            assert (await read_printer_tags(db))[TRAY_PRINTER] == PrinterTags(frozenset({TRAY}), True, True)
            raw = (await db.execute(select(Settings.value).where(Settings.key == PRINTER_TAGS_KEY))).scalar()
        assert json.loads(raw) == {"3": {"tag_ids": [TRAY], "exclusive": True, "priority": True}}

    async def test_without_priority_the_row_reads_as_before(self, farm):
        await _tray_printer(farm, priority=False)
        async with farm.session_maker() as db:
            raw = (await db.execute(select(Settings.value).where(Settings.key == PRINTER_TAGS_KEY))).scalar()
        assert json.loads(raw) == {"3": {"tag_ids": [TRAY], "exclusive": True}}


class TestRouting:
    async def _routing(self, ctx, item_id):
        async with ctx.session_maker() as db:
            item = await _load(db, item_id)
            return item, await TagRouting.load(db, [item])

    async def test_a_tray_may_run_on_any_printer_and_prefers_the_tray_printer(self, farm):
        await _tray_printer(farm)
        item, routing = await self._routing(farm, await _add_job(farm, 10))
        assert routing.scope(item).printer_ids == frozenset({1, 2, 3})
        assert routing.preferred(item) == frozenset({TRAY_PRINTER})
        assert routing.refusal(item, 1) is None

    async def test_a_box_never_goes_on_the_tray_printer(self, farm):
        await _tray_printer(farm)
        item, routing = await self._routing(farm, await _add_job(farm, 11))
        assert routing.scope(item).printer_ids == frozenset({1, 2})
        assert routing.preferred(item) == frozenset()
        assert routing.refusal(item, TRAY_PRINTER) == {
            "code": "tags",
            "detail": "The printer only takes jobs tagged tray",
        }

    async def test_without_priority_a_tray_goes_only_to_the_tray_printer_as_before(self, farm):
        await _tray_printer(farm, priority=False)
        item, routing = await self._routing(farm, await _add_job(farm, 10))
        assert routing.scope(item).printer_ids == frozenset({TRAY_PRINTER})
        assert routing.preferred(item) == frozenset()


async def _queue_pass(ctx, *, idle: dict[int, bool], printing: dict[int, int] | None = None):
    """One scheduler pass over the farm, as test_printer_tags_fork's, with printers printing."""
    scheduler = PrintScheduler()
    launched = MagicMock()
    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", _status(printing or {})),
        patch("backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers", AsyncMock(return_value={})),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_assigned", AsyncMock()),
        patch("backend.app.services.print_scheduler.compute_deficit_for_queue_item", AsyncMock(return_value=[])),
        patch.object(scheduler, "_filament_short_on", AsyncMock(return_value=False)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *_: idle[pid])),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_unmatched_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_unmatched_on", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", launched),
        patch.object(scheduler, "_dispatch_one", AsyncMock()),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
    return launched


async def _set_print_time(ctx, item_id: int, seconds: int) -> None:
    async with ctx.session_maker() as db:
        (await db.get(PrintQueueItem, item_id)).print_time_seconds = seconds
        await db.commit()


ALL_IDLE = {1: True, 2: True, 3: True}
TRAY_BUSY = {1: True, 2: True, 3: False}


class TestQueuePass:
    async def test_a_tray_goes_to_the_tray_printer_when_it_is_free(self, farm):
        # Printer 1 is the least worn, first in the printer order: the priority wins.
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        launched = await _queue_pass(farm, idle=ALL_IDLE)
        assert launched.call_args[0][1] == {item_id: TRAY_PRINTER}

    async def test_a_tray_goes_elsewhere_while_the_tray_printer_prints_for_long(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        await _set_print_time(farm, item_id, 3600)
        launched = await _queue_pass(farm, idle=TRAY_BUSY, printing={TRAY_PRINTER: 5 * 60})
        assert launched.call_args[0][1] == {item_id: 1}

    async def test_a_tray_waits_while_the_tray_printer_is_about_to_finish(self, farm):
        # An hour's tray: the margin is 30 minutes (the planner's default), 20 are left.
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        await _set_print_time(farm, item_id, 3600)
        launched = await _queue_pass(farm, idle=TRAY_BUSY, printing={TRAY_PRINTER: 20})
        launched.assert_not_called()
        async with farm.session_maker() as db:
            assert (await db.get(PrintQueueItem, item_id)).printer_id is None

    async def test_a_tray_goes_elsewhere_while_the_tray_printer_cannot_take_it(self, farm):
        # Not printing (a plate to clear, a spool to load): nothing says it is about to be free.
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        launched = await _queue_pass(farm, idle=TRAY_BUSY)
        assert launched.call_args[0][1] == {item_id: 1}

    async def test_a_box_never_goes_on_the_tray_printer(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 11)
        launched = await _queue_pass(farm, idle={1: False, 2: False, 3: True})
        launched.assert_not_called()
        async with farm.session_maker() as db:
            assert (await db.get(PrintQueueItem, item_id)).printer_id is None

    async def test_without_priority_a_tray_waits_for_the_tray_printer_as_before(self, farm):
        await _tray_printer(farm, priority=False)
        await _add_job(farm, 10)
        launched = await _queue_pass(farm, idle=TRAY_BUSY, printing={TRAY_PRINTER: 5 * 60})
        launched.assert_not_called()


class TestPrinterCard:
    async def _shown_on(self, ctx, item_id, printing):
        with (
            patch("backend.app.services.printer_manager.printer_manager.is_connected", MagicMock(return_value=True)),
            patch("backend.app.services.printer_manager.printer_manager.get_status", _status(printing)),
        ):
            async with ctx.session_maker() as db:
                item = await _load(db, item_id)
                allows = await printer_queue_filter(db, [item])
                return {pid for pid in (1, 2, 3) if allows(item, pid)}

    async def test_a_tray_shows_on_the_tray_printer_only_while_it_is_about_to_finish(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        await _set_print_time(farm, item_id, 3600)
        assert await self._shown_on(farm, item_id, {TRAY_PRINTER: 20}) == {TRAY_PRINTER}

    async def test_a_tray_shows_everywhere_once_it_would_go_elsewhere(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        await _set_print_time(farm, item_id, 3600)
        assert await self._shown_on(farm, item_id, {TRAY_PRINTER: 5 * 60}) == {1, 2, 3}

    async def test_a_box_never_shows_on_the_tray_printer(self, farm):
        await _tray_printer(farm)
        assert await self._shown_on(farm, await _add_job(farm, 11), {}) == {1, 2}


class TestAHoldOfItsOwnComesFirst:
    async def test_the_planners_hold_replaces_the_priority(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        async with farm.session_maker() as db:
            await reserve(db, await db.get(PrintQueueItem, item_id), 1, source="plan")
            await db.commit()
        with (
            patch("backend.app.services.printer_manager.printer_manager.is_connected", MagicMock(return_value=True)),
            patch("backend.app.services.printer_manager.printer_manager.get_status", _status({})),
        ):
            async with farm.session_maker() as db:
                item = await _load(db, item_id)
                routing = await TagRouting.load(db, [item])
                reservations = await QueueReservations.load(db, [item], wakeable=set(), routing=routing)
        assert reservations.priority_printers(item, routing.scope(item)) == frozenset()
        attempts = reservations.attempts(item, routing.scope(item), ["candidate"])
        assert attempts.first.printer_ids == frozenset({1})
        assert attempts.priority == frozenset()

    async def test_without_one_the_priority_is_tried_first(self, farm):
        await _tray_printer(farm)
        item_id = await _add_job(farm, 10)
        with (
            patch("backend.app.services.printer_manager.printer_manager.is_connected", MagicMock(return_value=True)),
            patch("backend.app.services.printer_manager.printer_manager.get_status", _status({})),
        ):
            async with farm.session_maker() as db:
                item = await _load(db, item_id)
                routing = await TagRouting.load(db, [item])
                reservations = await QueueReservations.load(db, [item], wakeable=set(), routing=routing)
                attempts = reservations.attempts(item, routing.scope(item), ["candidate"])
                assert attempts.first.printer_ids == frozenset({TRAY_PRINTER})
                assert attempts.fallback.printer_ids == frozenset({1, 2, 3})
                # Why the scheduler passes printer 1 over in the first round.
                code, detail = scope_refusal(
                    1, item=item, creator_scope=ALL_PRINTERS, tag_routing=routing, reservations=reservations
                )
        assert code == "tag_priority_elsewhere"
        assert detail["preferred"] == [TRAY_PRINTER]


NOW = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def _printer(pid: int, free_in: timedelta) -> ForecastPrinter:
    return ForecastPrinter(id=pid, model="P1S", location=None, is_active=True, available=True, free_at=NOW + free_in)


class TestTimeline:
    def _tray(self) -> ForecastJob:
        return ForecastJob(
            id=1,
            target_model="P1S",
            duration_s=3600,
            priority_printer_ids=frozenset({TRAY_PRINTER}),
            yield_margin_s=1800,
        )

    def test_the_tray_waits_for_the_tray_printer_due_within_the_margin(self):
        printers = [_printer(1, timedelta(0)), _printer(TRAY_PRINTER, timedelta(minutes=20))]
        [placement], _ = place_jobs([self._tray()], printers, NOW)
        assert placement.printer_id == TRAY_PRINTER

    def test_the_tray_goes_elsewhere_when_the_tray_printer_is_free_much_later(self):
        printers = [_printer(1, timedelta(0)), _printer(TRAY_PRINTER, timedelta(hours=5))]
        [placement], _ = place_jobs([self._tray()], printers, NOW)
        assert placement.printer_id == 1


H = 3600
TRAY_PART = 7


def _plan_inputs(units: int, tray_printer_free_in: timedelta) -> PlanInputs:
    """Printer 1 free now, the tray printer 2 later; a 2 h tray plate its tags give printer 2."""
    return PlanInputs(
        now=NOW,
        parts=[PartSpec(TRAY_PART, 1, False)],
        options=[PlateOption(1, "p1s", 2 * H, ((TRAY_PART, 1),), prefer=frozenset({2}))],
        printers=[PlannerPrinter(1, "p1s", NOW), PlannerPrinter(2, "p1s", NOW + tray_printer_free_in)],
        orders=[OrderNeed(10, units)],
        stock={},
        plate_cost_s=0,
    )


class TestPlanner:
    def test_a_tray_goes_to_the_tray_printer_done_a_little_later(self):
        # 20 minutes later: within the margin (30 minutes, 25 % of 2 h).
        [plate] = plan(_plan_inputs(1, timedelta(minutes=20))).plates
        assert plate.printer_id == 2

    def test_a_tray_goes_elsewhere_when_that_is_done_much_sooner(self):
        [plate] = plan(_plan_inputs(1, timedelta(hours=3))).plates
        assert plate.printer_id == 1

    def test_many_trays_spread_when_that_gets_them_done_sooner(self):
        plates = plan(_plan_inputs(4, timedelta(minutes=20))).plates
        assert {p.printer_id for p in plates} == {1, 2}
        assert sum(p.printer_id == 2 for p in plates) >= 2


class TestPlateRouting:
    async def test_a_tray_plate_may_go_anywhere_and_prefers_the_tray_printer(self, farm):
        from backend.app.services.products import plate_tag_routing

        await _tray_printer(farm)
        tray_plate = SimpleNamespace(id=100, library_file_id=10)
        box_plate = SimpleNamespace(id=101, library_file_id=11)
        async with farm.session_maker() as db:
            routing = await plate_tag_routing(db, [tray_plate, box_plate], [1, 2, 3])
        assert routing[100] == (frozenset({1, 2, 3}), frozenset({TRAY_PRINTER}))
        assert routing[101] == (frozenset({1, 2}), frozenset())


def test_a_scope_narrower_than_the_tray_printer_holds_no_priority():
    reservations = QueueReservations(
        printers={TRAY_PRINTER: SimpleNamespace(is_active=True, model="P1S", location=None)},
        usable=frozenset({TRAY_PRINTER}),
        priority={5: frozenset({TRAY_PRINTER})},
    )
    item = SimpleNamespace(id=5, printer_id=None, target_model="P1S", target_location=None, print_time_seconds=3600)
    assert reservations.priority_printers(item) == frozenset({TRAY_PRINTER})
    assert reservations.priority_printers(item, PrinterScope(frozenset({1}))) == frozenset()
