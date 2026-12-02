"""Fork: a spool too light for the next job is said while the printer prints or waits for its plate.

The report: printer 005 had finished a print and waited for its plate to be
confirmed. The job next in line (pinned to it) needed 106 g of green PETG, the
green spool in the AMS had 83 g left, and nothing said so: the filament
look-ahead only checked that a green spool was loaded, and the grams were
weighed by the deficit gate once the plate was confirmed, too late to put a
fuller spool in while nobody was waiting on it.

- With every slot loaded, the job next in line on a busy printer has its spools
  weighed as the gate weighs them; a spool too light joins its reason
  ("Waiting for plate confirmation: 005 | Short of filament: PETG #408002
  (112 g needed, 83 g left)").
- That is one notification, even on a job already waiting for its plate, and
  the gate staging the job later does not send a second.
"""

import zipfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services.filament_deficit import FilamentDeficit
from backend.app.services.print_scheduler import PrintScheduler, _filament_asks, _short_clause

GREEN = "PETG #408002"
SHORT = f"{GREEN} (112 g needed, 83 g left)"
PLATE = "Waiting for plate confirmation: 005"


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
                name="005",
                serial_number="P1S0005",
                ip_address="10.0.0.5",
                access_code="x",
                model="P1S",
                is_active=True,
            )
        )
        db.add(Settings(key="require_plate_clear", value="true"))
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add_item(ctx, *, position=1, waiting_reason=None, **extra):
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
            manual_start=False,
            waiting_reason=waiting_reason,
            **extra,
        )
        db.add(item)
        await db.commit()
        return item.id


async def _item(ctx, item_id):
    async with ctx.session_maker() as db:
        return (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


_ALL_LOADED: list[str] = []


def _as_mock(short):
    if isinstance(short, AsyncMock):
        return short
    if isinstance(short, Exception):
        return AsyncMock(side_effect=short)
    return AsyncMock(return_value=short)


async def _run(ctx, scheduler, *, missing=_ALL_LOADED, short=None, waiting=None):
    """One pass on a printer waiting for its plate, with what its spools lack.

    ``missing`` is the matcher's answer (None: no saying), ``short`` the weighing's.
    """
    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=True),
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
        patch.object(scheduler, "_missing_filament", AsyncMock(return_value=missing)),
        patch.object(scheduler, "_short_filament", _as_mock(short)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=False)),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_block_on_unmatched_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", MagicMock()),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()


@pytest.mark.asyncio
class TestSaidAhead:
    async def test_the_reported_case(self, ctx):
        item_id = await _add_item(ctx)
        await _run(ctx, PrintScheduler(), short=[SHORT])
        assert (await _item(ctx, item_id)).waiting_reason == f"{PLATE} | Short of filament: {SHORT}"

    async def test_a_spool_heavy_enough_says_nothing_more(self, ctx):
        item_id = await _add_item(ctx)
        await _run(ctx, PrintScheduler(), short=[])
        assert (await _item(ctx, item_id)).waiting_reason == PLATE

    async def test_a_missing_spool_is_said_instead(self, ctx):
        """No spool to weigh: the one to load is what matters."""
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()
        await _run(ctx, scheduler, missing=[GREEN], short=[SHORT])
        assert (await _item(ctx, item_id)).waiting_reason == f"{PLATE} | Needs {GREEN}"

    async def test_no_saying_from_the_matcher_does_not_weigh(self, ctx):
        item_id = await _add_item(ctx)
        weigh = AsyncMock(return_value=[SHORT])
        await _run(ctx, PrintScheduler(), missing=None, short=weigh)
        weigh.assert_not_called()
        assert (await _item(ctx, item_id)).waiting_reason == PLATE

    async def test_only_the_job_next_in_line_is_weighed(self, ctx):
        first = await _add_item(ctx, position=1)
        second = await _add_item(ctx, position=2)
        await _run(ctx, PrintScheduler(), short=[SHORT])
        assert (await _item(ctx, first)).waiting_reason == f"{PLATE} | Short of filament: {SHORT}"
        assert _short_clause((await _item(ctx, second)).waiting_reason) is None

    async def test_a_failing_weigh_does_not_stop_the_queue(self, ctx):
        item_id = await _add_item(ctx)
        await _run(ctx, PrintScheduler(), short=RuntimeError("spoolman down"))
        assert (await _item(ctx, item_id)).waiting_reason == PLATE


@pytest.mark.asyncio
class TestNotification:
    async def test_said_once_on_a_job_already_waiting_for_its_plate(self, ctx):
        """The plate wait was already asked for; the light spool is a new ask."""
        item_id = await _add_item(ctx, waiting_reason=PLATE)
        waiting = AsyncMock()
        scheduler = PrintScheduler()
        await _run(ctx, scheduler, short=[SHORT], waiting=waiting)
        waiting.assert_called_once()
        assert waiting.call_args.kwargs["waiting_reason"] == f"{PLATE} | Short of filament: {SHORT}"

        # The grams on record change while it waits: not a new ask.
        await _run(ctx, scheduler, short=[f"{GREEN} (112 g needed, 80 g left)"], waiting=waiting)
        waiting.assert_called_once()
        assert "80 g left" in (await _item(ctx, item_id)).waiting_reason

    async def test_the_plate_wait_alone_still_says_nothing_new(self, ctx):
        await _add_item(ctx, waiting_reason=PLATE)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), short=[], waiting=waiting)
        waiting.assert_not_called()


@pytest.mark.asyncio
class TestTheGateDoesNotSayItTwice:
    def _item(self, reason):
        return SimpleNamespace(
            id=427,
            printer_id=1,
            target_model=None,
            skip_filament_check=False,
            filament_short=False,
            manual_start=False,
            waiting_reason=reason,
            archive_id=None,
            library_file_id=1,
        )

    async def _block(self, item):
        scheduler = PrintScheduler()
        scheduler._get_job_name = AsyncMock(return_value="9mm Bottom")
        scheduler._get_printer = AsyncMock(return_value=SimpleNamespace(model="P1S", name="005"))
        deficit = [FilamentDeficit(1, 0, 2, "PETG", 111.7, 82.5)]
        with (
            patch(
                "backend.app.services.print_scheduler.compute_deficit_for_queue_item",
                AsyncMock(return_value=deficit),
            ),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()
            ) as waiting,
        ):
            assert await scheduler._block_on_filament_deficit(AsyncMock(), item) is True
        assert item.filament_short is True and item.manual_start is True
        return waiting

    async def test_already_said_while_waiting_for_the_plate(self):
        waiting = await self._block(self._item(f"{PLATE} | Short of filament: {SHORT}"))
        waiting.assert_not_called()

    async def test_not_said_before_it_still_notifies(self):
        waiting = await self._block(self._item(PLATE))
        waiting.assert_called_once()
        # Upstream words the wait (#3642): "Not enough filament on 005: PETG in ...".
        assert waiting.call_args.kwargs["waiting_reason"].startswith("Not enough filament on 005: PETG")


# ------------------------------------------------------------- the weighing itself


def _write_3mf(file_path: Path, used_g: float) -> None:
    body = f'<filament id="1" type="PETG" color="#408002" used_g="{used_g}" tray_info_idx="GFG99"/>'
    with zipfile.ZipFile(file_path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f'<?xml version="1.0" encoding="utf-8"?><config>{body}</config>')


async def _job_on_a_light_spool(db_session, printer_id: int, tmp_path: Path, *, remaining: float | None):
    file_path = tmp_path / "bottom.3mf"
    _write_3mf(file_path, 106.42)
    archive = PrintArchive(
        filename="bottom.3mf",
        print_name="Bottom",
        file_path=str(file_path),
        file_size=file_path.stat().st_size,
        status="completed",
    )
    db_session.add(archive)
    if remaining is not None:
        spool = Spool(
            material="PETG",
            label_weight=1000,
            weight_used=1000 - remaining,
            rgba="408002FF",
            slicer_filament="GFG99",
        )
        db_session.add(spool)
        await db_session.flush()
        db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer_id, ams_id=0, tray_id=2))
    db_session.add(Settings(key="filament_check_per_slot", value="true"))
    db_session.add(Settings(key="filament_check_margin_pct", value="5"))
    await db_session.flush()
    # No stored mapping, as on the reported job: the look-ahead's own is weighed.
    item = PrintQueueItem(printer_id=printer_id, archive_id=archive.id, status="pending")
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item, ["archive", "library_file"])
    return item


async def _weigh(db_session, item, printer_id: int, found):
    scheduler = PrintScheduler()
    scheduler._filament_on_printer_now = AsyncMock(return_value=found)
    state = SimpleNamespace(ams_filament_backup=True, ams_extruder_map={}, raw_data=None)
    with (
        patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")),
        patch(
            "backend.app.services.printer_manager.printer_manager.get_status",
            lambda pid: state if pid == printer_id else None,
        ),
        patch("backend.app.services.printer_manager.printer_manager.get_model", lambda pid: "P1S"),
    ):
        return await scheduler._short_filament(db_session, item)


REQUIRED = [{"slot_id": 1, "type": "PETG", "color": "#408002", "force_color_match": True}]


class TestWeighing:
    @pytest.mark.asyncio
    async def test_the_reported_spool_is_too_light(self, db_session, printer_factory, tmp_path):
        """106.42 g sliced, 5 % margin, 82.51 g left in AMS slot 3 (tray 2)."""
        printer = await printer_factory()
        item = await _job_on_a_light_spool(db_session, printer.id, tmp_path, remaining=82.51)
        assert await _weigh(db_session, item, printer.id, ([2], REQUIRED)) == [SHORT]

    @pytest.mark.asyncio
    async def test_a_full_spool_is_enough(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        item = await _job_on_a_light_spool(db_session, printer.id, tmp_path, remaining=1000)
        assert await _weigh(db_session, item, printer.id, ([2], REQUIRED)) == []

    @pytest.mark.asyncio
    async def test_a_spool_with_no_weight_on_record_says_nothing(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        item = await _job_on_a_light_spool(db_session, printer.id, tmp_path, remaining=None)
        assert await _weigh(db_session, item, printer.id, ([2], REQUIRED)) == []

    @pytest.mark.asyncio
    async def test_no_evidence_is_no_saying(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        item = await _job_on_a_light_spool(db_session, printer.id, tmp_path, remaining=82.51)
        assert await _weigh(db_session, item, printer.id, None) is None

    @pytest.mark.asyncio
    async def test_print_anyway_is_not_weighed(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        item = await _job_on_a_light_spool(db_session, printer.id, tmp_path, remaining=82.51)
        item.skip_filament_check = True
        # The real lookup answers None for Print Anyway before anything is read.
        assert await PrintScheduler()._filament_on_printer_now(db_session, item) is None


def test_the_short_clause_is_found_whole_or_after_a_bar():
    assert _short_clause(f"Short of filament: {SHORT}") == f"Short of filament: {SHORT}"
    assert _short_clause(f"{PLATE} | Short of filament: {SHORT}") == f"Short of filament: {SHORT}"
    assert _short_clause(PLATE) is None
    assert _short_clause(None) is None


def test_a_filament_ask_is_the_filament_not_its_grams():
    assert _filament_asks(f"{PLATE} | Short of filament: {SHORT}") == {f"Short of filament: {GREEN}"}
    assert _filament_asks(f"Busy: 005 | Needs {GREEN}") == {f"Needs {GREEN}"}
    assert _filament_asks(PLATE) == set()
    assert _filament_asks(None) == set()
