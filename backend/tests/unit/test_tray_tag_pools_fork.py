"""Fork: a printer with the Tray tag pools its spools, per-slot check or not.

The farm weighs every slot on its own spool (``filament_check_per_slot``): an
AMS backup switch mid-print leaves a mark on the part. Trays may show it, so
on a printer carrying the Tray printer tag a print is meant to run on into the
next spool of the same filament, and there the spools are pooled as upstream
pools them with the printer's backup on: in the dispatch check (and so the
look-ahead and Start), the print dialog's check and the product planner.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.api.routes.printers import get_inventory_remain
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryTag
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services import product_filament
from backend.app.services.filament_deficit import SlotMaterial, compute_deficit_for_queue_item
from backend.app.services.printer_tags import write_printer_tags
from backend.app.services.product_planner import SWAP_CHANGE, FilamentUse, _Spools
from backend.app.services.slot_spools import CheckSettings, load_check_settings


async def _tag(db_session, printer_id: int, name: str = "Tray") -> None:
    tag = LibraryTag(name=name, name_key=name.strip().lower())
    db_session.add(tag)
    await db_session.flush()
    await write_printer_tags(db_session, printer_id, [tag.id], exclusive=True)
    await db_session.commit()


async def _settings(db_session, *, per_slot: bool = True, margin: int = 5) -> None:
    db_session.add(Settings(key="filament_check_per_slot", value="true" if per_slot else "false"))
    db_session.add(Settings(key="filament_check_margin_pct", value=str(margin)))
    await db_session.commit()


class TestCheckSettings:
    def test_a_pooled_printer_is_not_weighed_slot_by_slot(self):
        check = CheckSettings(per_slot=True, pooled_printers=frozenset({3}))
        assert check.per_slot_on(3) is False
        assert check.per_slot_on(2) is True
        assert check.per_slot_on(None) is True

    def test_without_the_per_slot_check_every_printer_pools(self):
        assert CheckSettings(per_slot=False, pooled_printers=frozenset({3})).per_slot_on(2) is False

    @pytest.mark.asyncio
    async def test_the_tray_tag_makes_a_printer_pool(self, db_session, printer_factory):
        trays = await printer_factory(name="002")
        other = await printer_factory(name="005")
        await _tag(db_session, trays.id, "  tray ")
        await _settings(db_session)
        check = await load_check_settings(db_session)
        assert check.pooled_printers == frozenset({trays.id})
        assert check.per_slot_on(trays.id) is False
        assert check.per_slot_on(other.id) is True

    @pytest.mark.asyncio
    async def test_another_tag_changes_nothing(self, db_session, printer_factory):
        printer = await printer_factory()
        await _tag(db_session, printer.id, "Toy")
        await _settings(db_session)
        assert (await load_check_settings(db_session)).per_slot_on(printer.id) is True


# ------------------------------------------------------------- the dispatch check


def _write_3mf(file_path: Path, used_g: float) -> None:
    body = f'<filament id="1" type="PETG" color="#408002" used_g="{used_g}" tray_info_idx="GFG99"/>'
    with zipfile.ZipFile(file_path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f'<?xml version="1.0" encoding="utf-8"?><config>{body}</config>')


async def _light_spool_and_a_full_twin(db_session, printer_id: int, tmp_path: Path) -> PrintQueueItem:
    """106 g asked of tray 2 (83 g left), tray 1 a full spool of the same filament."""
    for tray_id, remaining in ((2, 82.51), (1, 1000.0)):
        spool = Spool(
            material="PETG", label_weight=1000, weight_used=1000 - remaining, rgba="408002FF", slicer_filament="GFG99"
        )
        db_session.add(spool)
        await db_session.flush()
        db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer_id, ams_id=0, tray_id=tray_id))
    file_path = tmp_path / f"tray-{printer_id}.3mf"
    _write_3mf(file_path, 106.42)
    archive = PrintArchive(
        filename=file_path.name,
        print_name="Tray",
        file_path=str(file_path),
        file_size=file_path.stat().st_size,
        status="completed",
    )
    db_session.add(archive)
    await db_session.flush()
    item = PrintQueueItem(printer_id=printer_id, archive_id=archive.id, ams_mapping=json.dumps([2]), status="pending")
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item, ["archive", "library_file"])
    return item


async def _deficit(db_session, item: PrintQueueItem, printer_id: int):
    state = SimpleNamespace(ams_filament_backup=True, ams_extruder_map={}, raw_data=None)
    with (
        patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")),
        patch(
            "backend.app.services.printer_manager.printer_manager.get_status",
            lambda pid: state if pid == printer_id else None,
        ),
        patch("backend.app.services.printer_manager.printer_manager.get_model", lambda pid: "P1S"),
    ):
        return await compute_deficit_for_queue_item(db_session, item)


class TestDispatchCheck:
    @pytest.mark.asyncio
    async def test_on_a_tray_printer_the_twin_spool_finishes_it(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory(name="002")
        await _tag(db_session, printer.id)
        await _settings(db_session)
        item = await _light_spool_and_a_full_twin(db_session, printer.id, tmp_path)
        assert await _deficit(db_session, item, printer.id) == []

    @pytest.mark.asyncio
    async def test_elsewhere_the_slot_is_weighed_on_its_own(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory(name="005")
        await _settings(db_session)
        item = await _light_spool_and_a_full_twin(db_session, printer.id, tmp_path)
        deficit = await _deficit(db_session, item, printer.id)
        assert [(d.tray_id, round(d.required_grams), round(d.remaining_grams)) for d in deficit] == [(2, 112, 83)]


# ------------------------------------------------------------- the print dialog


class TestInventoryRemain:
    @pytest.mark.asyncio
    async def test_it_says_whether_the_printer_weighs_slot_by_slot(self):
        check = CheckSettings(per_slot=True, pooled_printers=frozenset({3}))
        with (
            patch("backend.app.services.slot_spools.load_check_settings", AsyncMock(return_value=check)),
            patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=None),
        ):
            assert (await get_inventory_remain(printer_id=3, _=None, db=MagicMock()))["per_slot"] is False
            assert (await get_inventory_remain(printer_id=2, _=None, db=MagicMock()))["per_slot"] is True


# ------------------------------------------------------------- the product planner

GREEN = FilamentUse(type="PETG", color="#408002", grams=106.42, tray=2)


class TestPlannerSpools:
    def test_a_light_spool_is_changed_where_trays_are_not_pooled(self):
        spools = _Spools({2: 82.51, 1: 1000.0}, 5.0, 1000.0)
        assert spools.swap_for([GREEN]) == SWAP_CHANGE

    def test_on_a_pooled_printer_the_plate_runs_on_into_the_next_spool(self):
        spools = _Spools({2: 82.51, 1: 1000.0}, 5.0, 1000.0, {2: "green#0", 1: "green#0"})
        assert spools.swap_for([GREEN]) is None
        notes = spools.take([GREEN])
        assert spools.left[2] == 0.0
        assert spools.left[1] == pytest.approx(1000.0 - (106.42 - 82.51))
        assert notes[0].swap is None

    def test_a_pool_that_runs_out_is_still_changed(self):
        spools = _Spools({2: 82.51, 1: 20.0}, 5.0, 1000.0, {2: "green#0", 1: "green#0"})
        assert spools.swap_for([GREEN]) == SWAP_CHANGE

    def test_another_filament_is_another_pool(self):
        spools = _Spools({2: 82.51, 1: 1000.0}, 5.0, 1000.0, {2: "green#0", 1: "black#0"})
        assert spools.swap_for([GREEN]) == SWAP_CHANGE

    def test_two_trays_of_one_pool_draw_on_the_same_spools(self):
        other = FilamentUse(type="PETG", color="#408002", grams=60.0, tray=1)
        spools = _Spools({2: 82.51, 1: 100.0}, 0.0, 1000.0, {2: "green#0", 1: "green#0"})
        # 166 g asked of 182 g in the pool: enough; 82.5 + 100 for 106 + 120 is not.
        assert spools.swap_for([GREEN, other]) is None
        more = FilamentUse(type="PETG", color="#408002", grams=120.0, tray=1)
        assert spools.swap_for([GREEN, more]) == SWAP_CHANGE

    def test_a_copy_keeps_the_pools(self):
        spools = _Spools({2: 82.51, 1: 1000.0}, 5.0, 1000.0, {2: "green#0", 1: "green#0"})
        assert spools.copy().swap_for([GREEN]) is None


class TestQueuedWorkTakesFromThePool:
    def test_the_tray_first_then_the_rest_of_its_pool(self):
        left = {2: 82.51, 1: 1000.0, 3: 500.0}
        product_filament.take(left, [GREEN], {2: "green#0", 1: "green#0", 3: "black#0"})
        assert left == {2: 0.0, 1: pytest.approx(1000.0 - (106.42 - 82.51)), 3: 500.0}

    def test_without_pools_only_the_tray(self):
        left = {2: 82.51, 1: 1000.0}
        product_filament.take(left, [GREEN])
        assert left == {2: 0.0, 1: 1000.0}


class TestLoadSpools:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("per_slot_on", "backup", "pooled"), [(False, True, True), (True, True, False), (False, False, False)]
    )
    async def test_trays_are_pooled_as_the_check_pools_them(self, per_slot_on, backup, pooled):
        status = SimpleNamespace(raw_data={"print": {}}, ams_filament_backup=backup, fila_switch=None)
        slots = [
            SlotMaterial(
                global_tray_id=2, ams_id=0, tray_id=2, material_key="green", remaining_grams=82.51, extruder=0
            ),
            SlotMaterial(global_tray_id=1, ams_id=0, tray_id=1, material_key="green", remaining_grams=1000, extruder=0),
        ]
        check = MagicMock()
        check.per_slot_on.return_value = per_slot_on
        with (
            patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=status),
            patch("backend.app.services.print_scheduler.scheduler._build_loaded_filaments", MagicMock(return_value=[])),
            patch("backend.app.services.filament_deficit._warnings_disabled", AsyncMock(return_value=False)),
            patch("backend.app.services.filament_deficit.build_slot_materials", AsyncMock(return_value=slots)),
            patch("backend.app.services.slot_spools.load_check_settings", AsyncMock(return_value=check)),
        ):
            spools = await product_filament.load_spools(MagicMock(), [7])
        assert spools[7].left == {2: 82.51, 1: 1000}
        assert spools[7].pools == ({2: "green#0", 1: "green#0"} if pooled else {})
