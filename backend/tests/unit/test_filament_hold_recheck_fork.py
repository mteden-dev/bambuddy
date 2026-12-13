"""Fork: a filament hold is looked at again, and a missing spool is said in time.

The report: an order's two plates were pinned to a P1S that had just finished a
print. For twenty minutes both read "Waiting for plate confirmation", nothing
said green PETG was not loaded, and the hold came out only once the plate was
confirmed. Green went in, Start sent the first plate, and the second still read
"Needs PETG #408002" with that spool printing next to it. Recalculating the
queue changed nothing: a job the hold staged was never looked at again.

- A job the unmatched-filament hold staged asks the Start button's question on
  every pass. Once the spool is in it goes back in line, or, on a printer that
  could start it right now, says so and waits for Start.
- The job next in line on a printer that is printing or waiting for its plate
  is matched against what is loaded now, and a missing spool joins its reason.
"""

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.print_scheduler import _FILAMENT_LOADED_REASON, PrintScheduler, _needs_clause

GREEN = "PETG #408002"


@pytest.fixture
async def ctx():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        db.add(
            Printer(
                id=1,
                name="003",
                serial_number="P1S0003",
                ip_address="10.0.0.3",
                access_code="x",
                model="P1S",
                is_active=True,
            )
        )
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add_item(ctx, *, position=1, manual_start=False, waiting_reason=None, **extra):
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": "P1S"},
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(
            status="pending",
            position=position,
            printer_id=1,
            library_file_id=lib.id,
            manual_start=manual_start,
            waiting_reason=waiting_reason,
            **extra,
        )
        db.add(item)
        await db.commit()
        return item.id


async def _item(ctx, item_id):
    async with ctx.session_maker() as db:
        return (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


async def _plate_gate_on(ctx):
    async with ctx.session_maker() as db:
        db.add(Settings(key="require_plate_clear", value="true"))
        await db.commit()


async def _run(
    ctx,
    scheduler,
    *,
    missing,
    idle=False,
    awaiting_plate_clear=False,
    waiting=None,
    launched=None,
    weighed=None,
    extra=(),
):
    """One pass, with ``missing`` as what the printer lacks for each job (by id) or for all.

    ``weighed`` is what the loaded spools weigh against the job (short lines,
    any amount unknown); left out, nothing is short and every amount is known.
    """
    launched = launched or MagicMock()

    async def fake_missing(_db, item):
        if isinstance(missing, Exception):
            raise missing
        return missing.get(item.id) if isinstance(missing, dict) else missing

    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=awaiting_plate_clear),
        ),
        patch(
            "backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers",
            AsyncMock(return_value={}),
        ),
        patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_waiting",
            waiting or AsyncMock(),
        ),
        patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_assigned",
            AsyncMock(),
        ),
        patch.object(scheduler, "_missing_filament", AsyncMock(side_effect=fake_missing)),
        patch.object(scheduler, "_weigh_filament", AsyncMock(return_value=weighed or ([], False))),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=idle)),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_block_on_unmatched_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", launched),
        *extra,
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
    return launched


class TestAHoldIsLookedAtAgain:
    @pytest.mark.asyncio
    async def test_the_reported_case_the_spool_is_in_and_the_printer_is_printing(self, ctx):
        """The second plate, staged for green while the first was still to go.
        Green is in and the first plate is printing: it goes back in line."""
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")

        await _run(ctx, PrintScheduler(), missing=[], idle=False)

        item = await _item(ctx, item_id)
        assert item.manual_start is False
        assert item.waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_back_in_line_it_waits_for_the_plate_like_any_other_job(self, ctx):
        await _plate_gate_on(ctx)
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")

        await _run(ctx, PrintScheduler(), missing=[], idle=False, awaiting_plate_clear=True)

        item = await _item(ctx, item_id)
        assert item.manual_start is False
        assert item.waiting_reason == "Waiting for plate confirmation: 003"

    @pytest.mark.asyncio
    async def test_on_a_printer_that_could_start_it_now_it_still_waits_for_start(self, ctx):
        """Whoever loaded the spool may still be at the AMS: Start starts it, as
        before, but the row no longer says something is missing."""
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")

        launched = await _run(ctx, PrintScheduler(), missing=[], idle=True)

        launched.assert_not_called()
        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason == _FILAMENT_LOADED_REASON

    @pytest.mark.asyncio
    async def test_loaded_then_the_printer_gets_busy_it_goes_back_in_line(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=_FILAMENT_LOADED_REASON)

        await _run(ctx, PrintScheduler(), missing=[], idle=False)

        item = await _item(ctx, item_id)
        assert item.manual_start is False
        assert item.waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_a_spool_taken_out_again_is_missing_again(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=_FILAMENT_LOADED_REASON)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=True)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        # Upstream's hold names the printer to load it on (#3590).
        assert item.waiting_reason == f"003 needs {GREEN}"

    @pytest.mark.asyncio
    async def test_one_of_two_spools_loaded_drops_off_the_list(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}, PETG #FFFFFF")

        await _run(ctx, PrintScheduler(), missing=["PETG #FFFFFF"], idle=False)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason == "003 needs PETG #FFFFFF"

    @pytest.mark.asyncio
    async def test_no_evidence_keeps_the_hold_as_it_is(self, ctx):
        """No status, no trays reported or no readable file: nothing is lifted on a guess."""
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")

        await _run(ctx, PrintScheduler(), missing=None, idle=False)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason == f"Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_a_job_staged_on_purpose_is_not_looked_at(self, ctx):
        item_id = await _add_item(ctx, manual_start=True)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, missing=[], idle=False)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason is None

    @pytest.mark.asyncio
    async def test_a_light_spool_loaded_for_a_missing_filament_is_said_at_once(self, ctx):
        """Not "loaded, press Start" for Start to refuse: the grams, now."""
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")

        await _run(
            ctx, PrintScheduler(), missing=[], idle=True, weighed=([f"{GREEN} (115 g needed, 80 g left)"], False)
        )

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.filament_short is True
        assert item.waiting_reason == f"Short of filament: {GREEN} (115 g needed, 80 g left)"

    @pytest.mark.asyncio
    async def test_lifting_the_hold_sends_no_notification(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"Needs {GREEN}")
        waiting = AsyncMock()

        await _run(ctx, PrintScheduler(), missing=[], idle=False, waiting=waiting)

        waiting.assert_not_called()
        assert (await _item(ctx, item_id)).manual_start is False


class TestAHoldNamingAnyPrinter:
    """Upstream 1.4.0 names the printer in the hold (#3590): "003 needs PETG #408002".

    The fork's own readers of the hold knew only the bare "Needs ...", so a job
    held on a pinned printer read as staged by choice, and one moved off the
    printer its hold names waited for Start with nothing saying why.
    """

    @pytest.mark.parametrize("reason", [f"003 needs {GREEN}", f"Needs {GREEN}", f"BigBoy 2 needs {GREEN}"])
    def test_every_form_is_a_filament_hold(self, reason):
        from backend.app.services import products
        from backend.app.services.print_scheduler import held_by_scheduler, staged_for_filament
        from backend.app.services.queue_forecast import is_filament_hold_reason

        item = PrintQueueItem(manual_start=True, waiting_reason=reason, printer_id=1)
        assert staged_for_filament(item) is True
        assert held_by_scheduler(item) is True
        assert products.waits_for_start_by_choice(item) is False
        assert is_filament_hold_reason(reason) is True

    @pytest.mark.parametrize(
        "reason",
        [
            "This file needs a filament your groups do not allow on 003",
            "Waiting for filament: 003 (needs more filament)",
            "No filament loaded on this printer matches the file. It needs PETG; the printer has PLA and no AMS.",
        ],
    )
    def test_other_reasons_with_needs_are_not(self, reason):
        from backend.app.services.print_scheduler import staged_for_filament

        assert staged_for_filament(PrintQueueItem(manual_start=True, waiting_reason=reason, printer_id=1)) is False

    @pytest.mark.parametrize(
        "reason",
        ["P1S: 003 needs PLA #FFFFFF", "Busy: 003 needs x", "Waiting on Door sensor needs closing"],
    )
    def test_a_colon_or_a_sensor_is_no_hold(self, reason):
        from backend.app.services.print_scheduler import _is_any_unmatched_hold_reason

        assert _is_any_unmatched_hold_reason(reason) is False

    @pytest.mark.parametrize("name", ["P1S (003)", "P1S 0.4 #3", "H2C; rack", "A" * 41])
    @pytest.mark.asyncio
    async def test_a_printer_name_the_shape_cannot_hold_is_still_its_own_hold(self, ctx, name):
        async with ctx.session_maker() as db:
            printer = await db.get(Printer, 1)
            printer.name = name
            await db.commit()
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"{name} needs {GREEN}")
        await _run(ctx, PrintScheduler(), missing=[GREEN])
        assert (await _item(ctx, item_id)).waiting_reason == f"{name} needs {GREEN}"
        await _run(ctx, PrintScheduler(), missing=[], idle=False)
        assert (await _item(ctx, item_id)).manual_start is False

    @pytest.mark.asyncio
    async def test_a_hold_whose_job_lost_its_printer_says_what_it_needs_not_where(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"003 needs {GREEN}")
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            item.printer_id = None
            item.target_model = "P1S"
            await db.commit()
        item = await _item(ctx, item_id)
        keep = await PrintScheduler()._staged_filament_reason(None, item, "", can_start_now=lambda: False)
        assert keep == f"Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_moved_from_another_printer_with_the_spool_here_it_goes_back_in_line(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"001 needs {GREEN}")
        await _run(ctx, PrintScheduler(), missing=[], idle=False)
        item = await _item(ctx, item_id)
        assert item.manual_start is False

    @pytest.mark.asyncio
    async def test_moved_from_another_printer_without_the_spool_it_names_this_one(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"001 needs {GREEN}")
        await _run(ctx, PrintScheduler(), missing=[GREEN])
        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason == f"003 needs {GREEN}"


class TestAHoldOnAPrinterInMaintenance:
    @pytest.mark.asyncio
    async def test_the_spool_loaded_does_not_ask_for_start_while_in_maintenance(self, ctx):
        """Maintenance mutes the printer (#3922): no "press Start", the job waits it out."""
        async with ctx.session_maker() as db:
            printer = await db.get(Printer, 1)
            printer.is_active = False
            await db.commit()
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"003 needs {GREEN}")
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), missing=[], idle=True, waiting=waiting)
        item = await _item(ctx, item_id)
        assert item.manual_start is False
        assert item.waiting_reason == "Maintenance: 003"
        assert not any(c.kwargs.get("waiting_reason") == _FILAMENT_LOADED_REASON for c in waiting.call_args_list)


class TestAShortHoldOnAPrinterInMaintenance:
    @pytest.mark.asyncio
    async def test_an_amount_not_on_record_sends_no_notification_while_in_maintenance(self, ctx):
        async with ctx.session_maker() as db:
            printer = await db.get(Printer, 1)
            printer.is_active = False
            await db.commit()
        await _add_item(ctx, manual_start=True, filament_short=True, waiting_reason=f"Short of filament: {GREEN}")
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), missing=[], idle=True, waiting=waiting, weighed=([], True))
        assert not any(c.kwargs.get("waiting_reason") == _FILAMENT_LOADED_REASON for c in waiting.call_args_list)


class TestTheTodoRecordFollowsTheHold:
    """The To-do record (#3615) of a staged job is built again when the hold is reworded."""

    @pytest.mark.asyncio
    async def test_one_of_two_spools_loaded_rebuilds_the_record(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, waiting_reason=f"003 needs {GREEN}, PLA #FFFFFF")
        scheduler = PrintScheduler()
        carry = MagicMock(return_value=True)
        rebuild = AsyncMock()
        extra = (
            patch.object(scheduler, "_carry_filament_hold", carry),
            patch.object(scheduler, "_rebuild_filament_hold", rebuild),
        )
        await _run(ctx, scheduler, missing=[GREEN], extra=extra)
        assert (await _item(ctx, item_id)).waiting_reason == f"003 needs {GREEN}"
        rebuild.assert_awaited_once()
        carry.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unchanged_hold_carries_the_record(self, ctx):
        await _add_item(ctx, manual_start=True, waiting_reason=f"003 needs {GREEN}")
        scheduler = PrintScheduler()
        carry = MagicMock(return_value=True)
        rebuild = AsyncMock()
        extra = (
            patch.object(scheduler, "_carry_filament_hold", carry),
            patch.object(scheduler, "_rebuild_filament_hold", rebuild),
        )
        await _run(ctx, scheduler, missing=[GREEN], extra=extra)
        carry.assert_called_once()
        rebuild.assert_not_awaited()


class TestAMissingSpoolIsSaidInTime:
    @pytest.mark.asyncio
    async def test_the_reported_case_waiting_for_the_plate(self, ctx):
        await _plate_gate_on(ctx)
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=False, awaiting_plate_clear=True)

        assert (await _item(ctx, item_id)).waiting_reason == f"Waiting for plate confirmation: 003 | Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_while_the_printer_prints(self, ctx):
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=False)

        assert (await _item(ctx, item_id)).waiting_reason == f"Busy: 003 | Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_only_the_job_next_in_line_is_matched(self, ctx):
        """The jobs behind it wait for that one, and a spool may be swapped in between."""
        first = await _add_item(ctx, position=1)
        second = await _add_item(ctx, position=2)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=False)

        assert (await _item(ctx, first)).waiting_reason == f"Busy: 003 | Needs {GREEN}"
        assert (await _item(ctx, second)).waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_a_staged_job_ahead_does_not_count_as_next(self, ctx):
        """Staged on purpose ahead of it, the job behind is the one the printer runs next."""
        await _add_item(ctx, position=1, manual_start=True)
        second = await _add_item(ctx, position=2)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=False)

        assert (await _item(ctx, second)).waiting_reason == f"Busy: 003 | Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_everything_loaded_says_nothing_more(self, ctx):
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), missing=[], idle=False)

        assert (await _item(ctx, item_id)).waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_no_evidence_says_nothing_more(self, ctx):
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), missing=None, idle=False)

        assert (await _item(ctx, item_id)).waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_a_missing_spool_is_worth_one_notification(self, ctx):
        """A printer that is printing stays silent (#3074); a spool to load does not."""
        await _add_item(ctx)
        waiting = AsyncMock()
        scheduler = PrintScheduler()

        for _ in range(3):
            await _run(ctx, scheduler, missing=[GREEN], idle=False, waiting=waiting)

        waiting.assert_called_once()
        assert waiting.call_args.kwargs["waiting_reason"] == f"Busy: 003 | Needs {GREEN}"

    @pytest.mark.asyncio
    async def test_a_failing_look_ahead_does_not_stop_the_queue(self, ctx):
        item_id = await _add_item(ctx)
        staged = await _add_item(ctx, position=2, manual_start=True, waiting_reason=f"Needs {GREEN}")

        await _run(ctx, PrintScheduler(), missing=RuntimeError("boom"), idle=False)

        assert (await _item(ctx, item_id)).waiting_reason == "Busy: 003"
        assert (await _item(ctx, staged)).waiting_reason == f"Needs {GREEN}"


SHORT_80 = f"{GREEN} (115 g needed, 80 g left)"


class TestAShortSpoolHoldIsLookedAtAgain:
    """004, 4.12.2026: a job staged by the deficit gate for 80 g of green kept
    reading "too little filament on the assigned spool" a day later, with no
    green loaded at all, and still after a full roll went into another slot."""

    @pytest.mark.asyncio
    async def test_the_reported_case_a_full_roll_on_a_free_printer_waits_for_start_and_says_so(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)
        waiting = AsyncMock()

        launched = await _run(ctx, PrintScheduler(), missing=[], idle=True, weighed=([], False), waiting=waiting)

        launched.assert_not_called()
        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.filament_short is False
        assert item.waiting_reason == _FILAMENT_LOADED_REASON
        waiting.assert_awaited_once()
        assert waiting.await_args.kwargs["waiting_reason"] == _FILAMENT_LOADED_REASON
        assert waiting.await_args.kwargs["target_model"] == "003"

    @pytest.mark.asyncio
    async def test_said_once_not_on_every_pass(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)
        waiting = AsyncMock()
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, missing=[], idle=True, waiting=waiting)
        await _run(ctx, scheduler, missing=[], idle=True, waiting=waiting)

        assert waiting.await_count == 1
        assert (await _item(ctx, item_id)).waiting_reason == _FILAMENT_LOADED_REASON

    @pytest.mark.asyncio
    async def test_the_filament_not_loaded_at_all_is_said_as_missing(self, ctx):
        """The light spool was taken out: "003 needs …" (#3590), not "too little on the spool"."""
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)

        await _run(ctx, PrintScheduler(), missing=[GREEN], idle=True)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.waiting_reason == f"003 needs {GREEN}"
        # Still flagged: #3137 may move an "any model" job to a printer that has it.
        assert item.filament_short is True

    @pytest.mark.asyncio
    async def test_still_too_light_it_gives_the_grams_now(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)

        await _run(ctx, PrintScheduler(), missing=[], idle=True, weighed=([SHORT_80], False))

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.filament_short is True
        assert item.waiting_reason == f"Short of filament: {SHORT_80}"

    @pytest.mark.asyncio
    async def test_enough_on_a_busy_printer_it_goes_back_in_line(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)

        await _run(ctx, PrintScheduler(), missing=[], idle=False, weighed=([], False))

        item = await _item(ctx, item_id)
        assert item.manual_start is False
        assert item.filament_short is False
        assert item.waiting_reason == "Busy: 003"

    @pytest.mark.asyncio
    async def test_an_amount_not_on_record_keeps_it_for_start_even_on_a_busy_printer(self, ctx):
        """Held for its amount: started by someone, not on a guess (as #3137)."""
        item_id = await _add_item(ctx, manual_start=True, filament_short=True)

        await _run(ctx, PrintScheduler(), missing=[], idle=False, weighed=([], True))

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.filament_short is True
        assert item.waiting_reason == _FILAMENT_LOADED_REASON

    @pytest.mark.asyncio
    async def test_no_evidence_keeps_the_flag_and_drops_a_reason_from_before_it_was_staged(self, ctx):
        item_id = await _add_item(
            ctx,
            manual_start=True,
            filament_short=True,
            waiting_reason=f"Waiting for plate confirmation: 003 | Short of filament: {SHORT_80}",
        )

        await _run(ctx, PrintScheduler(), missing=None, idle=True)

        item = await _item(ctx, item_id)
        assert item.manual_start is True
        assert item.filament_short is True
        assert item.waiting_reason is None

    @pytest.mark.asyncio
    async def test_print_anyway_is_not_looked_at(self, ctx):
        item_id = await _add_item(ctx, manual_start=True, filament_short=True, skip_filament_check=True)

        await _run(ctx, PrintScheduler(), missing=[], idle=False)

        assert (await _item(ctx, item_id)).manual_start is True


class TestTheStagingHoldDoesNotSayItTwice:
    """Said while the job waited for its printer, the hold that stages it stays quiet."""

    def _scheduler(self):
        scheduler = PrintScheduler()
        scheduler._unmatched_requirements = AsyncMock(return_value=[{"slot_id": 1, "type": "PETG", "color": "#408002"}])
        scheduler._get_job_name = AsyncMock(return_value="Bottom.green")
        scheduler._get_printer = AsyncMock(return_value=MagicMock(model="P1S"))
        return scheduler

    def _item(self, reason):
        item = MagicMock()
        item.id = 406
        item.printer_id = 1
        item.ams_mapping = json.dumps([-1])
        item.skip_filament_check = False
        item.waiting_reason = reason
        return item

    @pytest.mark.asyncio
    async def test_already_said_while_waiting_for_the_plate(self):
        scheduler = self._scheduler()
        item = self._item(f"Waiting for plate confirmation: 003 | Needs {GREEN}")
        with patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()
        ) as waiting:
            assert await scheduler._block_on_unmatched_filament(AsyncMock(), item) is True
        waiting.assert_not_called()
        assert item.waiting_reason == f"Needs {GREEN}"
        assert item.manual_start is True

    @pytest.mark.asyncio
    async def test_not_said_before_it_still_notifies(self):
        scheduler = self._scheduler()
        item = self._item("Waiting for plate confirmation: 003")
        with patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()
        ) as waiting:
            assert await scheduler._block_on_unmatched_filament(AsyncMock(), item) is True
        waiting.assert_called_once()


class TestMissingFilamentIsAFinding:
    """``_missing_filament``: an empty list is "all there", None is "no saying"."""

    TRAYS = [
        {"global_tray_id": 1, "type": "PETG", "color": "408002FF"},
        {"global_tray_id": 3, "type": "PETG", "color": "FFFFFFFF"},
    ]
    # Forced, as "require file colours" has every slot: white PETG is no stand-in.
    REQUIRED = [{"slot_id": 1, "type": "PETG", "color": "#408002", "tray_info_idx": "GFG99", "force_color_match": True}]

    def _scheduler(self, trays, required=REQUIRED):
        scheduler = PrintScheduler()
        scheduler._build_loaded_filaments = MagicMock(return_value=list(trays))
        scheduler._get_filament_requirements = AsyncMock(return_value=[dict(r) for r in required] if required else None)
        scheduler._get_bool_setting = AsyncMock(return_value=False)
        return scheduler

    def _item(self):
        item = MagicMock()
        item.id = 408
        item.printer_id = 1
        item.ams_mapping = json.dumps([-1])
        item.skip_filament_check = False
        item.filament_overrides = None
        item.required_filament_types = None
        # No creator: upstream's filament scope (#3522) has nothing to look up.
        item.created_by_id = None
        return item

    @pytest.mark.asyncio
    async def test_the_spool_is_loaded(self):
        scheduler = self._scheduler(self.TRAYS)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock()
            assert await scheduler._missing_filament(AsyncMock(), self._item()) == []
            # The Start button's answer is unchanged.
            assert await scheduler.missing_filament_for_start(AsyncMock(), self._item()) is None

    @pytest.mark.asyncio
    async def test_the_spool_is_not_loaded(self):
        scheduler = self._scheduler(self.TRAYS[1:])
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock()
            missing = await scheduler._missing_filament(AsyncMock(), self._item())
        assert missing and "408002" in missing[0].upper()

    @pytest.mark.asyncio
    async def test_no_status_is_no_saying(self):
        scheduler = self._scheduler(self.TRAYS)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = None
            assert await scheduler._missing_filament(AsyncMock(), self._item()) is None

    @pytest.mark.asyncio
    async def test_an_unreadable_file_is_no_saying(self):
        scheduler = self._scheduler(self.TRAYS, required=None)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock()
            assert await scheduler._missing_filament(AsyncMock(), self._item()) is None


def test_the_needs_clause_is_found_whole_or_after_a_bar():
    assert _needs_clause(f"Needs {GREEN}") == f"Needs {GREEN}"
    assert _needs_clause(f"Busy: 003 | Needs {GREEN}") == f"Needs {GREEN}"
    assert _needs_clause("Busy: 003") is None
    assert _needs_clause(None) is None
