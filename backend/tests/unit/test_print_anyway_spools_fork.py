"""Print Anyway holds for the spools it was given for (fork, services/print_anyway.py).

12.12.2026 on 004: AB-223100 Bottom (98 g) and Top (69 g) FDE were queued at
09:19 with Print Anyway against spool #82 with 60 g in A3, both forced to
PETG #E2DF60. The Bottom ran out halfway and A3 stood empty. When the plate
was cleared at 20:30 the Top went out all the same, with ``[2, 0]``: slot 1 on
the empty A3. Print Anyway kept the stored mapping and its empty tray, and the
answer about a 60 g spool was taken for good.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import filament_aliases, print_anyway
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.utils.tray_ids import TrayLayout

PRESET = "P1a2b3c4"
FDE = "#E2DF60"
BLACK = "#000000"

TRAYS_004_MORNING = [
    {"global_tray_id": 0, "type": "PETG", "color": BLACK, "tray_info_idx": PRESET},
    {"global_tray_id": 1, "type": "PETG", "color": "#408002", "tray_info_idx": PRESET},
    {"global_tray_id": 2, "type": "PETG", "color": FDE, "tray_info_idx": PRESET},
    {"global_tray_id": 3, "type": "PETG", "color": "#FFFFFF", "tray_info_idx": "GFG02"},
]
# 20:30: spool #82 ran out in A3.
TRAYS_004_EVENING = [t for t in TRAYS_004_MORNING if t["global_tray_id"] != 2]

TOP_FDE = [
    {"slot_id": 1, "type": "PETG", "color": FDE, "tray_info_idx": PRESET, "force_color_match": True},
    {"slot_id": 2, "type": "PETG", "color": BLACK, "tray_info_idx": PRESET, "force_color_match": True},
]


@pytest.fixture(autouse=True)
def no_groups():
    filament_aliases.apply(filament_aliases.Aliases())
    yield
    filament_aliases.apply(filament_aliases.Aliases())


def _item(**overrides) -> PrintQueueItem:
    item = PrintQueueItem(
        printer_id=5,
        library_file_id=179,
        ams_mapping=json.dumps([2, 0]),
        use_ams=True,
        skip_filament_check=True,
        filament_overrides=json.dumps(TOP_FDE),
        manual_start=False,
        filament_short=False,
        status="pending",
    )
    item.id = 1465
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


def _scheduler(trays: list[dict]) -> PrintScheduler:
    scheduler = PrintScheduler()
    scheduler._build_loaded_filaments = MagicMock(return_value=[dict(t) for t in trays])
    scheduler._get_filament_requirements = AsyncMock(return_value=[dict(r) for r in TOP_FDE])
    scheduler._get_bool_setting = AsyncMock(return_value=False)
    scheduler._get_job_name = AsyncMock(return_value="AB-223100 Top.fde")
    scheduler._get_printer = AsyncMock(return_value=MagicMock(model="P1S"))
    return scheduler


def _status():
    return MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)


class TestForcedSlotOnAnEmptyTray:
    @pytest.mark.asyncio
    async def test_the_top_is_held_for_fde_instead_of_going_out_to_the_empty_a3(self):
        scheduler = _scheduler(TRAYS_004_EVENING)
        item = _item()
        db = AsyncMock()
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = _status()
            await scheduler._ensure_ams_mapping(db, 5, item)
            held = await scheduler._block_on_unmatched_filament(db, item)

        assert held is True
        assert json.loads(item.ams_mapping) == [-1, 0]
        assert item.manual_start is True
        assert item.waiting_reason == f"Needs PETG {FDE}"
        assert item.skip_filament_check is False

    @pytest.mark.asyncio
    async def test_start_refuses_print_anyway_while_a3_is_empty(self):
        scheduler = _scheduler(TRAYS_004_EVENING)
        item = _item()
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = _status()
            blockers = await scheduler.print_anyway_blockers(AsyncMock(), item, from_request=True)
        assert blockers == [f"PETG {FDE}"]


def _spools(by_tray: dict[int, int | None]):
    async def spools_in_trays(_db, _printer_id, trays, _layout, *, spoolman):
        return {tray: by_tray.get(tray) for tray in trays}

    return spools_in_trays


async def _take_back(scheduler: PrintScheduler, item: PrintQueueItem, spools: dict[int, int | None]) -> bool:
    with (
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.printer_tray_layout", return_value=TrayLayout()),
        patch.object(print_anyway, "spools_in_trays", _spools(spools)),
    ):
        pm.get_status.return_value = _status()
        return await scheduler._take_back_print_anyway(AsyncMock(), item)


class TestTakenBack:
    @pytest.mark.asyncio
    async def test_the_first_pass_notes_the_spools_the_answer_was_for(self):
        item = _item()
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {2: 82, 0: 83}) is False
        assert item.skip_filament_check is True
        assert print_anyway.load_note(item.print_anyway_spools, 5) == {2: 82, 0: 83}

    @pytest.mark.asyncio
    async def test_the_same_spools_keep_it(self):
        """The Bottom: #82 was still in A3 when it went. The answer was given for it."""
        item = _item(print_anyway_spools=print_anyway.dump_note(5, {2: 82, 0: 83}))
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {2: 82, 0: 83}) is False
        assert item.skip_filament_check is True

    @pytest.mark.asyncio
    async def test_the_spool_running_out_takes_it_back(self):
        """The Top at 20:30: A3 empty."""
        item = _item(print_anyway_spools=print_anyway.dump_note(5, {2: 82, 0: 83}))
        assert await _take_back(_scheduler(TRAYS_004_EVENING), item, {0: 83}) is True
        assert item.skip_filament_check is False
        assert item.print_anyway_spools is None

    @pytest.mark.asyncio
    async def test_another_spool_in_the_tray_takes_it_back(self):
        item = _item(print_anyway_spools=print_anyway.dump_note(5, {2: 82, 0: 83}))
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {2: 90, 0: 83}) is True
        assert item.skip_filament_check is False

    @pytest.mark.asyncio
    async def test_a_tray_empty_when_it_was_given_may_be_loaded(self):
        """Print Anyway for a missing spool waits for exactly that."""
        item = _item()
        assert await _take_back(_scheduler(TRAYS_004_EVENING), item, {0: 83}) is False
        assert print_anyway.load_note(item.print_anyway_spools, 5) == {0: 83}
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {2: 91, 0: 83}) is False
        assert item.skip_filament_check is True

    @pytest.mark.asyncio
    async def test_a_tray_the_plate_does_not_print_is_not_looked_at(self):
        item = _item(ams_mapping=json.dumps([2, 0]))
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {2: 82, 0: 83, 1: 55}) is False
        assert print_anyway.load_note(item.print_anyway_spools, 5) == {2: 82, 0: 83}

    @pytest.mark.asyncio
    async def test_untracked_spools_count_by_the_tray_being_loaded(self):
        item = _item(print_anyway_spools=print_anyway.dump_note(5, {2: None, 0: None}))
        assert await _take_back(_scheduler(TRAYS_004_MORNING), item, {}) is False
        assert await _take_back(_scheduler(TRAYS_004_EVENING), item, {}) is True

    @pytest.mark.asyncio
    async def test_nothing_changes_without_evidence(self):
        noted = print_anyway.dump_note(5, {2: 82, 0: 83})
        scheduler = _scheduler([])  # no trays reported
        item = _item(print_anyway_spools=noted)
        assert await _take_back(scheduler, item, {}) is False
        assert item.skip_filament_check is True and item.print_anyway_spools == noted

        scheduler = _scheduler(TRAYS_004_EVENING)
        scheduler._get_filament_requirements = AsyncMock(return_value=[])  # unreadable file
        assert await _take_back(scheduler, item, {}) is False
        assert item.skip_filament_check is True

        item = _item(print_anyway_spools=noted, ams_mapping=None)
        assert await _take_back(_scheduler(TRAYS_004_EVENING), item, {}) is False
        assert item.skip_filament_check is True

    @pytest.mark.asyncio
    async def test_a_job_without_print_anyway_is_left_alone(self):
        item = _item(skip_filament_check=False)
        assert await _take_back(_scheduler(TRAYS_004_EVENING), item, {}) is False
        assert item.print_anyway_spools is None


class TestTheNoteFollowsTheAnswer:
    def test_a_new_answer_mapping_or_printer_drops_it(self):
        noted = print_anyway.dump_note(5, {2: 82})
        for field, value in (("ams_mapping", json.dumps([3, 0])), ("printer_id", 3), ("skip_filament_check", False)):
            item = _item(print_anyway_spools=noted)
            setattr(item, field, value)
            assert item.print_anyway_spools is None, field

    def test_setting_the_same_value_keeps_it(self):
        noted = print_anyway.dump_note(5, {2: 82})
        item = _item(print_anyway_spools=noted)
        item.skip_filament_check = True
        item.ams_mapping = json.dumps([2, 0])
        assert item.print_anyway_spools == noted

    def test_a_note_for_another_printer_or_unreadable_is_none(self):
        assert print_anyway.load_note(print_anyway.dump_note(4, {2: 82}), 5) is None
        assert print_anyway.load_note("{oops", 5) is None
        assert print_anyway.load_note(None, 5) is None

    def test_printed_trays(self):
        assert print_anyway.printed_trays(TOP_FDE, [2, 0]) == [2, 0]
        assert print_anyway.printed_trays(TOP_FDE, [-1, 0]) == [0]
        assert print_anyway.printed_trays(TOP_FDE, [3]) == [3]
        assert print_anyway.printed_trays(TOP_FDE, [3, 3]) == [3]
