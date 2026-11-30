"""The whole queue's staggered start (fork, services/start_stagger).

Upstream's staggered start only spaces a batch sent from the print dialog. On
2026-11-30 five plates cleared within a minute started five queued prints
within 55 seconds. With ``queue_stagger_enabled`` the scheduler starts at most
``stagger_group_size`` prints in any ``stagger_interval_minutes`` window; the
rest keep their place and wait with a reason that needs nobody.
"""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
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
from backend.app.services import decision_trace, start_stagger
from backend.app.services.print_scheduler import PrintScheduler, _asks_nothing_new
from backend.app.services.queue_forecast import _is_busy_only as forecast_busy_only
from backend.app.services.start_stagger import StartWindow

NOW = datetime(2026, 11, 30, 13, 53, 0)
MIN = timedelta(minutes=1)


def _window(*starts_min_ago: float, group: int = 2, interval_min: int = 5) -> StartWindow:
    return StartWindow(
        group=group,
        interval=timedelta(minutes=interval_min),
        now=NOW,
        starts=sorted(NOW - timedelta(minutes=m) for m in starts_min_ago),
    )


class TestWindow:
    def test_an_empty_window_lets_a_group_start(self):
        window = _window()
        assert window.has_room(0)
        assert window.has_room(1)
        assert not window.has_room(2)

    def test_jobs_held_after_a_full_group_go_a_group_per_interval(self):
        window = _window()
        assert [window.hold(2) for _ in range(3)] == [NOW + 5 * MIN, NOW + 5 * MIN, NOW + 10 * MIN]

    def test_each_recent_start_frees_its_slot_an_interval_after_it(self):
        window = _window(4, 1)
        assert not window.has_room(0)
        assert [window.hold(0) for _ in range(3)] == [NOW + 1 * MIN, NOW + 4 * MIN, NOW + 6 * MIN]

    def test_a_start_older_than_the_interval_does_not_count(self):
        assert _window(6, 5).has_room(1)

    def test_the_reason_says_when_and_reads_as_waiting_its_turn(self):
        window = _window(4, 1)
        reason = window.reason(window.hold(0))
        assert reason == "Staggered start: starts in 1 min (2 per 5 min)"
        assert start_stagger.is_stagger_reason(reason)
        assert PrintScheduler._is_busy_only(reason)
        assert _asks_nothing_new(reason)
        assert forecast_busy_only(reason)
        assert PrintScheduler._is_busy_only(f"Busy: P1S-1 | {reason}")

    def test_the_log_words_map_to_the_trace_code(self):
        assert decision_trace.exclusion_code(start_stagger.BUSY_REASON) == start_stagger.TRACE_CODE


# --- with a database -----------------------------------------------------


@pytest.fixture
async def ctx():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async with session_maker() as db:
        for pid in (1, 2, 3, 4):
            db.add(
                Printer(
                    id=pid,
                    name=f"P2S-{pid}",
                    serial_number=f"P2S000{pid}",
                    ip_address=f"10.0.0.{pid}",
                    access_code="x",
                    model="P2S",
                    is_active=True,
                )
            )
        await db.commit()

    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add(ctx, *, position, printer_id=None, target_model=None, status="pending", **columns):
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": "P2S"},
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(
            status=status,
            position=position,
            printer_id=printer_id,
            target_model=target_model,
            library_file_id=lib.id,
            **columns,
        )
        db.add(item)
        await db.commit()
        return item.id


async def _settings(ctx, **values):
    async with ctx.session_maker() as db:
        for key, value in values.items():
            db.add(Settings(key=key, value=str(value).lower() if isinstance(value, bool) else str(value)))
        await db.commit()


async def _item(ctx, item_id):
    async with ctx.session_maker() as db:
        return (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TestLoad:
    @pytest.mark.asyncio
    async def test_off_by_default(self, ctx):
        async with ctx.session_maker() as db:
            assert await start_stagger.load(db, []) is None

    @pytest.mark.asyncio
    async def test_counts_recent_starts_claims_and_uploads(self, ctx):
        await _settings(ctx, queue_stagger_enabled=True, stagger_group_size=3, stagger_interval_minutes=5)
        now = _utcnow_naive()
        await _add(ctx, position=1, printer_id=1, status="printing", started_at=now - 2 * MIN)
        await _add(ctx, position=2, printer_id=2, status="completed", started_at=now - 10 * MIN)
        await _add(ctx, position=3, printer_id=3, dispatching_at=now)
        uploading = await _add(ctx, position=4, printer_id=4)

        async with ctx.session_maker() as db:
            window = await start_stagger.load(db, [uploading, 999], now=now)

        assert window is not None
        assert window.group == 3
        assert window.interval == timedelta(minutes=5)
        # Started two minutes ago; claimed; uploading; in flight before its claim is seen.
        assert window.starts == sorted([now - 2 * MIN, now, now, now])

    @pytest.mark.asyncio
    async def test_a_broken_read_limits_nothing(self, ctx):
        async with ctx.session_maker() as db:
            with patch.object(start_stagger, "load", AsyncMock(side_effect=RuntimeError("db gone"))):
                assert await start_stagger.load_safe(db, []) is None


async def _run(ctx, *, idle_printers):
    """One check_queue pass; returns ({item_id: printer_id} sent, the waiting notification mock)."""
    scheduler = PrintScheduler()
    launched = MagicMock()
    waiting = AsyncMock()
    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=False),
        ),
        patch(
            "backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers",
            AsyncMock(return_value={}),
        ),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", waiting),
        patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_assigned",
            AsyncMock(),
        ),
        patch.object(
            scheduler,
            "_is_printer_idle",
            MagicMock(side_effect=lambda pid, *_a, **_k: pid in idle_printers),
        ),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", launched),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()

    dispatched = {}
    if launched.called:
        for item_id in launched.call_args[0][0]:
            dispatched[item_id] = (await _item(ctx, item_id)).printer_id
    return dispatched, waiting


class TestCheckQueue:
    @pytest.mark.asyncio
    async def test_off_every_free_printer_starts(self, ctx):
        jobs = [await _add(ctx, position=i, printer_id=i) for i in (1, 2, 3, 4)]

        dispatched, _ = await _run(ctx, idle_printers={1, 2, 3, 4})

        assert set(dispatched) == set(jobs)

    @pytest.mark.asyncio
    async def test_four_plates_cleared_at_once_start_two(self, ctx):
        """The reported case: every plate cleared within a minute."""
        await _settings(ctx, queue_stagger_enabled=True)
        jobs = [await _add(ctx, position=i, printer_id=i) for i in (1, 2, 3, 4)]

        dispatched, waiting = await _run(ctx, idle_printers={1, 2, 3, 4})

        assert dispatched == {jobs[0]: 1, jobs[1]: 2}
        for job in jobs[2:]:
            item = await _item(ctx, job)
            assert item.status == "pending"
            assert item.waiting_reason == "Staggered start: starts in 5 min (2 per 5 min)"
        waiting.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_print_started_a_minute_ago_takes_a_slot(self, ctx):
        await _settings(ctx, queue_stagger_enabled=True)
        await _add(ctx, position=0, printer_id=4, status="printing", started_at=_utcnow_naive() - MIN)
        first = await _add(ctx, position=1, printer_id=1)
        second = await _add(ctx, position=2, printer_id=2)

        dispatched, _ = await _run(ctx, idle_printers={1, 2})

        assert dispatched == {first: 1}
        assert (await _item(ctx, second)).waiting_reason == "Staggered start: starts in 4 min (2 per 5 min)"

    @pytest.mark.asyncio
    async def test_any_printer_jobs_are_held_without_a_printer(self, ctx):
        await _settings(ctx, queue_stagger_enabled=True, stagger_group_size=2, stagger_interval_minutes=3)
        jobs = [await _add(ctx, position=i, target_model="P2S") for i in (1, 2, 3)]

        dispatched, waiting = await _run(ctx, idle_printers={1, 2, 3})

        assert set(dispatched) == set(jobs[:2])
        held = await _item(ctx, jobs[2])
        assert held.printer_id is None
        assert held.waiting_reason == "Staggered start: starts in 3 min (2 per 3 min)"
        waiting.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_job_starts_once_its_turn_comes(self, ctx):
        """Held one pass, it goes when the window has room again, and its reason is cleared."""
        await _settings(ctx, queue_stagger_enabled=True, stagger_group_size=1)
        job = await _add(ctx, position=1, printer_id=1)
        await _add(ctx, position=0, printer_id=2, status="printing", started_at=_utcnow_naive() - MIN)

        assert (await _run(ctx, idle_printers={1}))[0] == {}
        assert (await _item(ctx, job)).waiting_reason.startswith("Staggered start:")

        async with ctx.session_maker() as db:
            running = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.status == "printing"))).scalar_one()
            running.started_at = _utcnow_naive() - 6 * MIN
            await db.commit()

        assert (await _run(ctx, idle_printers={1}))[0] == {job: 1}
        assert (await _item(ctx, job)).waiting_reason is None
