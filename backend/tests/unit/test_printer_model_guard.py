"""A file is never sent to a printer of another model (fork, services/printer_model_guard).

On 2026-11-29 a P1S file printed on an H2S (nozzle and bed damaged) and an H2S
file on a P1S: jobs pinned to one printer had no model check anywhere. Each
gate is tested on its own, as each has to hold on its own:

1. the dispatch reads the file itself (``file_refusal``, ``_refuse_other_model``);
2. the scheduler holds a pinned job of another model;
3. no flush puts a waiting job on such a printer;
(4. the print dialog: frontend PrinterSelectorModelGuard.test.tsx;
 the queue routes' 400: integration test_printer_model_guard_api.py).
"""

from __future__ import annotations

import json
import zipfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.printer_model_guard import (
    PrinterModelMismatch,
    declared_models,
    file_refusal,
    metadata_refusal,
)

# --- building files ------------------------------------------------------------


def make_3mf(
    path: Path,
    *,
    plates: dict[int, str | None] | None = None,
    project_model: str | None = None,
    gcode: dict[int, str | None] | None = None,
    gcode_padding: int = 0,
) -> Path:
    """A sliced 3MF: per plate a slice_info ``printer_model_id`` and a G-code ``printer_model``."""
    plates = {1: None} if plates is None else plates
    gcode = {} if gcode is None else gcode
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        xml = ["<?xml version='1.0' encoding='UTF-8'?>", "<config>", "<header/>"]
        for index, model_id in plates.items():
            xml.append("<plate>")
            xml.append(f'<metadata key="index" value="{index}"/>')
            if model_id:
                xml.append(f'<metadata key="printer_model_id" value="{model_id}"/>')
            xml.append("</plate>")
        xml.append("</config>")
        zf.writestr("Metadata/slice_info.config", "\n".join(xml))
        if project_model is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps({"printer_model": project_model}))
        for index in plates:
            body = "; HEADER_BLOCK_START\n; HEADER_BLOCK_END\nG28\n" + ("G1 X10 Y10\n" * gcode_padding)
            model = gcode.get(index)
            if model:
                # At the end, as some slicers write their config block.
                body += f"; CONFIG_BLOCK_START\n; printer_model_id = x\n; printer_model = {model}\n; CONFIG_BLOCK_END\n"
            zf.writestr(f"Metadata/plate_{index}.gcode", body)
    return path


def h2s_file(tmp_path: Path, **kwargs) -> Path:
    return make_3mf(
        tmp_path / "H2S.part.gcode.3mf",
        plates={1: "O1S"},
        project_model="Bambu Lab H2S",
        gcode={1: "Bambu Lab H2S"},
        **kwargs,
    )


def p1s_file(tmp_path: Path) -> Path:
    return make_3mf(
        tmp_path / "part.gcode.3mf", plates={1: "C12"}, project_model="Bambu Lab P1S", gcode={1: "Bambu Lab P1S"}
    )


# --- gate 1: what the file says ------------------------------------------------


@pytest.fixture
def strict(monkeypatch):
    """As in production: a file that declares no model is refused (tests/conftest.py turns it off)."""
    from backend.app.services import printer_model_guard

    monkeypatch.setattr(printer_model_guard, "REFUSE_UNDECLARED", True)


def test_reads_every_declaration_of_a_bambu_file(tmp_path):
    assert declared_models(h2s_file(tmp_path), 1) == {
        "slice_info": {"H2S"},
        "project_settings": {"H2S"},
        "gcode": {"H2S"},
    }


def test_the_gcode_line_is_found_past_the_first_chunk(tmp_path):
    # Over a megabyte of moves before the config block, as Orca writes it last.
    path = make_3mf(tmp_path / "x.gcode.3mf", plates={1: None}, gcode={1: "Bambu Lab H2S"}, gcode_padding=200_000)
    assert declared_models(path, 1)["gcode"] == {"H2S"}


def test_the_plate_printed_is_the_one_read(tmp_path):
    path = make_3mf(
        tmp_path / "x.gcode.3mf", plates={1: "C12", 2: "O1S"}, gcode={1: "Bambu Lab P1S", 2: "Bambu Lab H2S"}
    )
    assert declared_models(path, 2) == {"slice_info": {"H2S"}, "project_settings": set(), "gcode": {"H2S"}}
    # Plate not known: every plate counts.
    assert declared_models(path, None)["slice_info"] == {"P1S", "H2S"}


def test_a_p1s_file_is_refused_on_the_h2s_and_the_other_way_round(tmp_path):
    refusal = file_refusal(p1s_file(tmp_path), 1, "006 BigBoy", "H2S")
    assert refusal == "Not sent: The file was sliced for P1S and cannot be printed on 006 BigBoy (H2S)"
    assert "sliced for H2S" in file_refusal(h2s_file(tmp_path), 1, "004", "P1S")


def test_a_file_goes_to_its_own_model_and_family(tmp_path):
    assert file_refusal(h2s_file(tmp_path), 1, "006 BigBoy", "H2S") is None
    assert file_refusal(p1s_file(tmp_path), 1, "004", "P1S") is None
    x1c = make_3mf(tmp_path / "x1c.gcode.3mf", plates={1: "BL-P001"}, gcode={1: "Bambu Lab X1 Carbon"})
    assert file_refusal(x1c, 1, "004", "P1S") is None


def test_one_wrong_declaration_is_enough_to_refuse(tmp_path):
    # slice_info says P1S, the G-code that would actually run says H2S.
    path = make_3mf(tmp_path / "x.gcode.3mf", plates={1: "C12"}, gcode={1: "Bambu Lab H2S"})
    assert "sliced for H2S" in file_refusal(path, 1, "004", "P1S")


def test_a_file_that_declares_no_model_is_refused(tmp_path, strict):
    path = make_3mf(tmp_path / "x.gcode.3mf", plates={1: None})
    assert file_refusal(path, 1, "004", "P1S") == "Not sent: the file does not say which printer it was sliced for"


def test_an_unknown_model_code_is_refused(tmp_path):
    path = make_3mf(tmp_path / "x.gcode.3mf", plates={1: "Z99"})
    assert "sliced for Z99" in file_refusal(path, 1, "004", "P1S")


def test_a_printer_without_a_model_is_refused(tmp_path):
    assert file_refusal(p1s_file(tmp_path), 1, "004", None) == "Not sent: printer 004 has no model set"
    assert file_refusal(p1s_file(tmp_path), 1, "004", " ") == "Not sent: printer 004 has no model set"


def test_an_unreadable_file_is_refused(tmp_path, strict):
    broken = tmp_path / "broken.gcode.3mf"
    broken.write_bytes(b"PK\x03\x04 not really a zip")
    assert file_refusal(broken, 1, "004", "P1S") is not None


def test_a_plain_gcode_file_is_read_too(tmp_path, strict):
    path = tmp_path / "part.gcode"
    path.write_text("G28\n; printer_model = Bambu Lab H2S\n")
    assert "sliced for H2S" in file_refusal(path, None, "004", "P1S")
    assert file_refusal(path, None, "006 BigBoy", "H2S") is None


def test_database_metadata_refuses_only_what_it_knows():
    assert metadata_refusal("P1S", "006 BigBoy", "H2S") == (
        "The file was sliced for P1S and cannot be printed on 006 BigBoy (H2S)"
    )
    assert metadata_refusal("P1S", "004", "P1S") is None
    assert metadata_refusal("X1C", "004", "P1S") is None
    # Not known here: the dispatch reads the file and decides.
    assert metadata_refusal(None, "004", "P1S") is None


# --- a database with the incident's printers ------------------------------------


@pytest.fixture
async def farm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        for pid, name, model in ((5, "004", "P1S"), (6, "006 BigBoy", "H2S")):
            db.add(
                Printer(
                    id=pid,
                    name=name,
                    serial_number=f"SN{pid}",
                    ip_address=f"10.0.0.{pid}",
                    access_code="x",
                    model=model,
                    is_active=True,
                )
            )
        db.add(
            LibraryFile(
                id=1312,
                filename="H2S.part.gcode.3mf",
                file_path="/lib/h2s.3mf",
                file_size=1,
                file_type="3mf",
                file_metadata={"sliced_for_model": "H2S"},
            )
        )
        db.add(
            LibraryFile(
                id=325,
                filename="part.gcode.3mf",
                file_path="/lib/p1s.3mf",
                file_size=1,
                file_type="3mf",
                file_metadata={"sliced_for_model": "P1S"},
            )
        )
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


# --- gate 3: no write puts a waiting job on a printer of another model ------------


async def test_a_new_waiting_job_for_another_model_cannot_be_saved(farm):
    async with farm.session_maker() as db:
        db.add(PrintQueueItem(printer_id=5, library_file_id=1312, status="pending", position=1))
        with pytest.raises(PrinterModelMismatch, match="sliced for H2S and cannot be printed on 004"):
            await db.commit()


async def test_a_waiting_job_cannot_be_moved_onto_another_model(farm):
    async with farm.session_maker() as db:
        item = PrintQueueItem(printer_id=6, library_file_id=1312, status="pending", position=1)
        db.add(item)
        await db.commit()
        item_id = item.id
        item.printer_id = 5
        with pytest.raises(PrinterModelMismatch):
            await db.commit()
        await db.rollback()
    async with farm.session_maker() as db:
        assert (await db.get(PrintQueueItem, item_id)).printer_id == 6


async def test_nor_can_its_file_be_swapped_for_one_of_another_model(farm):
    async with farm.session_maker() as db:
        item = PrintQueueItem(printer_id=6, library_file_id=1312, status="pending", position=1)
        db.add(item)
        await db.commit()
        item.library_file_id = 325
        with pytest.raises(PrinterModelMismatch, match="sliced for P1S"):
            await db.commit()


async def test_matching_jobs_and_history_are_saved(farm):
    async with farm.session_maker() as db:
        db.add(PrintQueueItem(printer_id=6, library_file_id=1312, status="pending", position=1))
        db.add(PrintQueueItem(printer_id=5, library_file_id=325, status="pending", position=2))
        # A finished row is history, whatever it says.
        db.add(PrintQueueItem(printer_id=5, library_file_id=1312, status="failed", position=3))
        # "Any H2S" and a file of no known model: for the other gates.
        db.add(PrintQueueItem(target_model="H2S", library_file_id=1312, status="pending", position=4))
        await db.commit()


async def test_the_archive_counts_when_it_knows_the_model(farm):
    async with farm.session_maker() as db:
        archive = PrintArchive(
            filename="p.3mf", file_path="a/p.3mf", file_size=1, status="completed", sliced_for_model="P1S"
        )
        db.add(archive)
        await db.flush()
        db.add(PrintQueueItem(printer_id=6, archive_id=archive.id, status="pending", position=1))
        with pytest.raises(PrinterModelMismatch, match="sliced for P1S"):
            await db.commit()


# --- gate 2: the scheduler holds a pinned job of another model --------------------


async def _legacy_pinned_item(farm, printer_id: int, library_file_id: int) -> int:
    """A row written before the guard existed: inserted around the ORM's flush."""
    async with farm.session_maker() as db:
        result = await db.execute(
            insert(PrintQueueItem.__table__).values(
                printer_id=printer_id, library_file_id=library_file_id, status="pending", position=1
            )
        )
        await db.commit()
        return result.inserted_primary_key[0]


async def _check_queue(farm, scheduler: PrintScheduler):
    patches = [
        patch("backend.app.services.print_scheduler.async_session", farm.session_maker),
        patch("backend.app.core.database.async_session", farm.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        patch.object(scheduler, "_dispatch_one", AsyncMock()),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
        return scheduler._dispatch_one  # noqa: SLF001


async def test_the_scheduler_holds_an_h2s_file_pinned_to_a_p1s(farm):
    item_id = await _legacy_pinned_item(farm, 5, 1312)
    scheduler = PrintScheduler()

    dispatch = await _check_queue(farm, scheduler)

    dispatch.assert_not_awaited()
    async with farm.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
    assert item.status == "pending"
    assert item.waiting_reason == (
        "The file was sliced for H2S and cannot be printed on 004 (P1S) — move the job to a H2S printer or cancel it"
    )


async def test_the_scheduler_does_not_hold_a_matching_pinned_job(farm):
    item_id = await _legacy_pinned_item(farm, 6, 1312)
    scheduler = PrintScheduler()

    await _check_queue(farm, scheduler)

    async with farm.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
    assert "cannot be printed on" not in (item.waiting_reason or "")


# --- gate 1 in the dispatch: the file is read before anything is done with it ----


async def test_the_dispatch_refuses_the_file_and_fails_the_job(farm, tmp_path):
    path = h2s_file(tmp_path)
    item_id = await _legacy_pinned_item(farm, 5, 1312)
    scheduler = PrintScheduler()
    failed_notice = AsyncMock()
    with (
        patch("backend.app.services.print_scheduler.notification_service.on_queue_job_failed", failed_notice),
        patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
    ):
        async with farm.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            printer = await db.get(Printer, 5)
            refused = await scheduler._refuse_other_model(db, item, printer, path, path.name)  # noqa: SLF001

    assert refused is True
    async with farm.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
    assert item.status == "failed"
    assert item.error_message == "Not sent: The file was sliced for H2S and cannot be printed on 004 (P1S)"
    failed_notice.assert_awaited_once()


async def test_the_dispatch_lets_a_matching_file_through(farm, tmp_path):
    path = h2s_file(tmp_path)
    item_id = await _legacy_pinned_item(farm, 6, 1312)
    scheduler = PrintScheduler()
    async with farm.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        printer = await db.get(Printer, 6)
        assert await scheduler._refuse_other_model(db, item, printer, path, path.name) is False  # noqa: SLF001
    async with farm.session_maker() as db:
        assert (await db.get(PrintQueueItem, item_id)).status == "pending"


async def test_start_print_reads_the_file_before_it_makes_an_archive_or_uploads(farm, tmp_path):
    """The gate runs in _start_print ahead of the archive, the library cleanup and the FTP upload."""
    path = h2s_file(tmp_path)
    async with farm.session_maker() as db:
        library_file = await db.get(LibraryFile, 1312)
        library_file.file_path = str(path)
        await db.commit()
    item_id = await _legacy_pinned_item(farm, 5, 1312)
    scheduler = PrintScheduler()
    archive_print = AsyncMock()
    upload = AsyncMock(return_value=True)
    with (
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.start_print", MagicMock(return_value=True)
        ) as start,
        patch("backend.app.services.print_scheduler.notification_service.on_queue_job_failed", AsyncMock()),
        patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()),
        patch("backend.app.services.archive.ArchiveService.archive_print", archive_print),
        patch("backend.app.services.print_scheduler.upload_file_async", upload, create=True),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
    ):
        async with farm.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            await scheduler._start_print(db, item)  # noqa: SLF001

    archive_print.assert_not_awaited()
    upload.assert_not_awaited()
    start.assert_not_called()
    async with farm.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
    assert item.status == "failed"
    assert "sliced for H2S" in item.error_message


def test_outside_the_test_suite_a_file_that_declares_no_model_is_refused():
    """The suite turns it off for its stand-in files; the code as shipped refuses."""
    from backend.app.services import printer_model_guard

    assert "\nREFUSE_UNDECLARED = True\n" in Path(printer_model_guard.__file__).read_text()
