"""Print Anyway gets past a missing or light spool, not past the wrong tray (fork).

4.12.2026, job #668 on 004: held as short with ``[2]``, green PETG #408002 in
A3 with 80 g left, forced to that colour. A day later A3 held black and the
green spool was in A2. Start → Print Anyway set ``skip_filament_check``, and
``_ensure_ams_mapping`` kept any stored mapping under it, so dispatch would
have sent ``[2]`` and printed the green part in black. ``print_anyway_blockers``
saw nothing wrong: green was loaded, just not in the tray the mapping named.

What Print Anyway still keeps: a tray of another material picked by hand in
the print dialog (``mappingSubstitutesMaterial`` sends it with
``skip_filament_check``, #2799), the empty tray of a slot not forced to its
colour, and the mapping's gaps.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import filament_aliases
from backend.app.services.print_scheduler import PrintScheduler

PRESET = "P1a2b3c4"
GREEN = "#408002"

# 004 a day after the hold: the green spool went from A3 to A2, black into A3.
TRAYS_004_NOW = [
    {"global_tray_id": 0, "type": "PETG", "color": "#FFFFFF", "tray_info_idx": PRESET},
    {"global_tray_id": 1, "type": "PETG", "color": GREEN, "tray_info_idx": PRESET},
    {"global_tray_id": 2, "type": "PETG", "color": "#000000", "tray_info_idx": PRESET},
    {"global_tray_id": 3, "type": "PETG", "color": "#898989", "tray_info_idx": PRESET},
]
# The same printer when the job was held.
TRAYS_004_AT_HOLD = [
    {"global_tray_id": 0, "type": "PETG", "color": "#FFFFFF", "tray_info_idx": PRESET},
    {"global_tray_id": 2, "type": "PETG", "color": GREEN, "tray_info_idx": PRESET},
    {"global_tray_id": 3, "type": "PETG", "color": "#898989", "tray_info_idx": PRESET},
]


@pytest.fixture(autouse=True)
def no_groups():
    filament_aliases.apply(filament_aliases.Aliases())
    yield
    filament_aliases.apply(filament_aliases.Aliases())


def _req(slot: int, color: str, *, forced: bool = True, type_: str = "PETG") -> dict:
    return {"slot_id": slot, "type": type_, "color": color, "tray_info_idx": PRESET, "force_color_match": forced}


GREEN_FORCED = [_req(1, GREEN)]


def _item(requirements: list[dict], **overrides):
    item = MagicMock()
    item.id = 668
    item.printer_id = 4
    item.archive_id = None
    item.library_file_id = 1201
    item.plate_id = None
    item.ams_mapping = json.dumps([2])  # what it was held with: A3
    item.use_ams = True
    item.skip_filament_check = True  # Start → Print Anyway
    item.filament_short = False
    item.filament_overrides = json.dumps([r for r in requirements if r["force_color_match"]]) or None
    item.manual_start = False
    item.waiting_reason = None
    item.created_by_id = None  # no creator: upstream's filament scope (#3522) allows every tray
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


def _scheduler(requirements: list[dict], trays: list[dict] = TRAYS_004_NOW) -> PrintScheduler:
    scheduler = PrintScheduler()
    scheduler._build_loaded_filaments = MagicMock(return_value=[dict(t) for t in trays])
    scheduler._get_filament_requirements = AsyncMock(return_value=[dict(r) for r in requirements])
    scheduler._get_bool_setting = AsyncMock(return_value=False)
    scheduler._get_job_name = AsyncMock(return_value="9x19 Lid")
    scheduler._get_printer = AsyncMock(return_value=MagicMock(model="P1S"))
    return scheduler


def _status():
    return MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)


async def _dispatch_checks(scheduler: PrintScheduler, item) -> bool:
    """What a pass does with a pinned job: map its trays, then the unmatched hold."""
    db = AsyncMock()
    with patch("backend.app.services.print_scheduler.printer_manager") as pm:
        pm.get_status.return_value = _status()
        await scheduler._ensure_ams_mapping(db, item.printer_id, item)
        return await scheduler._block_on_unmatched_filament(db, item)


class TestDispatchUnderPrintAnyway:
    @pytest.mark.asyncio
    async def test_the_004_job_prints_from_the_tray_the_green_spool_moved_to(self):
        scheduler = _scheduler(GREEN_FORCED)
        item = _item(GREEN_FORCED)

        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [1]  # A2, not the black spool in A3
        assert item.skip_filament_check is True  # still past the 80 g it was short of

    @pytest.mark.asyncio
    async def test_with_the_green_spool_gone_it_is_held_again_rather_than_printed_black(self):
        trays = [t for t in TRAYS_004_NOW if t["color"] != GREEN]
        scheduler = _scheduler(GREEN_FORCED, trays)
        item = _item(GREEN_FORCED)

        assert await _dispatch_checks(scheduler, item) is True
        assert item.manual_start is True
        assert item.waiting_reason == f"Needs PETG {GREEN}"
        assert item.skip_filament_check is False

    @pytest.mark.asyncio
    async def test_a_spool_that_has_not_moved_is_kept_without_matching_again(self):
        scheduler = _scheduler(GREEN_FORCED, TRAYS_004_AT_HOLD)
        scheduler._compute_ams_mapping_for_printer = AsyncMock(return_value=[0])
        item = _item(GREEN_FORCED)

        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [2]
        scheduler._compute_ams_mapping_for_printer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_colour_marked_as_the_same_is_not_a_moved_spool(self):
        filament_aliases.apply(filament_aliases.clean({"colors": [[GREEN, "#000000"]]}))
        scheduler = _scheduler(GREEN_FORCED)
        item = _item(GREEN_FORCED)

        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [2]

    @pytest.mark.asyncio
    async def test_a_tray_of_another_material_picked_in_the_print_dialog_is_kept(self):
        """#2799: the dialog sends a pick of another material with skip_filament_check
        so that the scheduler leaves it alone. Its other slots are left out of the
        colour check as well (the dialog warns of no colour wait for such a job)."""
        requirements = [_req(1, GREEN, forced=False), _req(2, "#FFFFFF")]
        trays = TRAYS_004_NOW + [{"global_tray_id": 4, "type": "PLA", "color": "#000000", "tray_info_idx": "GFA00"}]
        scheduler = _scheduler(requirements, trays)
        scheduler._compute_ams_mapping_for_printer = AsyncMock(return_value=[1, 0])
        # Slot 1 on the black PLA by hand, slot 2 on the grey PETG.
        item = _item(requirements, ams_mapping=json.dumps([4, 3]))

        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [4, 3]
        scheduler._compute_ams_mapping_for_printer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_empty_tray_is_what_print_anyway_acknowledges(self):
        """Of a slot not forced to its colour: a forced one is matched again
        (12.12.2026, test_print_anyway_spools_fork.py)."""
        green = [_req(1, GREEN, forced=False)]
        trays = [t for t in TRAYS_004_NOW if t["global_tray_id"] != 2]
        scheduler = _scheduler(green, trays)
        scheduler._compute_ams_mapping_for_printer = AsyncMock(return_value=[1])
        item = _item(green)

        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [2]
        scheduler._compute_ams_mapping_for_printer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_print_anyway_the_moved_spool_is_matched_again_as_before(self):
        scheduler = _scheduler(GREEN_FORCED)
        item = _item(GREEN_FORCED, skip_filament_check=False)

        db = AsyncMock()
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = _status()
            await scheduler._ensure_ams_mapping(db, item.printer_id, item)
        assert json.loads(item.ams_mapping) == [1]


class TestConflictUnderPrintAnyway:
    async def _conflict(self, requirements, trays, mapping):
        scheduler = _scheduler(requirements, trays)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = _status()
            return await scheduler._stored_mapping_conflict(
                AsyncMock(), 4, _item(requirements), mapping, print_anyway=True
            )

    @pytest.mark.asyncio
    async def test_a_forced_slot_on_its_type_in_another_colour_conflicts(self):
        conflict = await self._conflict(GREEN_FORCED, TRAYS_004_NOW, [2])
        assert conflict is not None
        assert "slot 1" in conflict and GREEN in conflict

    @pytest.mark.asyncio
    async def test_a_forced_slot_after_a_fitting_one_is_still_found(self):
        requirements = [_req(1, "#FFFFFF"), _req(2, GREEN)]
        conflict = await self._conflict(requirements, TRAYS_004_NOW, [0, 2])
        assert conflict is not None and "slot 2" in conflict

    @pytest.mark.asyncio
    async def test_another_material_on_any_slot_keeps_the_whole_mapping(self):
        requirements = [_req(1, GREEN), _req(2, "#FFFFFF", forced=False, type_="ASA")]
        conflict = await self._conflict(requirements, TRAYS_004_NOW, [2, 0])
        assert conflict is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mapping",
        [
            [-1],  # a gap
            [],  # too short for the plate
        ],
    )
    async def test_missing_filament_is_not_a_conflict(self, mapping):
        assert await self._conflict(GREEN_FORCED, TRAYS_004_NOW, mapping) is None

    @pytest.mark.asyncio
    async def test_a_tray_this_printer_does_not_have_loaded_is_a_conflict_only_for_a_forced_slot(self):
        """12.12.2026: FDE forced, sent to an empty A3 (test_print_anyway_spools_fork.py)."""
        conflict = await self._conflict(GREEN_FORCED, TRAYS_004_NOW, [7])
        assert conflict is not None and "slot 1" in conflict and "tray 7 is empty" in conflict
        assert await self._conflict([_req(1, GREEN, forced=False)], TRAYS_004_NOW, [7]) is None

    @pytest.mark.asyncio
    async def test_an_unforced_slot_in_another_colour_is_not_a_conflict(self):
        requirements = [_req(1, GREEN, forced=False)]
        assert await self._conflict(requirements, TRAYS_004_NOW, [2]) is None


class TestStartAgreesWithDispatch:
    """Start judges Print Anyway on the trays dispatch will send, and saves them."""

    async def _start(self, scheduler, item):
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = _status()
            mapping = await scheduler.print_anyway_mapping(AsyncMock(), item)
            blockers = await scheduler.print_anyway_blockers(AsyncMock(), item, mapping)
            from_request = await scheduler.print_anyway_blockers(AsyncMock(), item, from_request=True)
        assert from_request == blockers
        return mapping, blockers

    @pytest.mark.asyncio
    async def test_the_004_job_held_as_short_goes_by_a2(self):
        scheduler = _scheduler(GREEN_FORCED)
        # Held by the deficit gate, so not yet acknowledged.
        item = _item(GREEN_FORCED, skip_filament_check=False, filament_short=True, manual_start=True)

        mapping, blockers = await self._start(scheduler, item)

        assert mapping == [1]
        assert blockers == []
        # Dispatch after Start then keeps what Start judged.
        item.skip_filament_check = True
        item.ams_mapping = json.dumps(mapping)
        assert await _dispatch_checks(scheduler, item) is False
        assert json.loads(item.ams_mapping) == [1]

    @pytest.mark.asyncio
    async def test_a_held_job_whose_tray_now_holds_another_material_is_matched_again(self):
        """Not acknowledged yet, so this cannot be a pick from the print dialog."""
        trays = [dict(t) for t in TRAYS_004_NOW]
        trays[2] = {"global_tray_id": 2, "type": "PLA", "color": "#000000", "tray_info_idx": "GFA00"}
        scheduler = _scheduler(GREEN_FORCED, trays)
        item = _item(GREEN_FORCED, skip_filament_check=False, filament_short=True)

        mapping, blockers = await self._start(scheduler, item)

        assert (mapping, blockers) == ([1], [])

    @pytest.mark.asyncio
    async def test_a_held_job_has_its_gap_matched_as_plain_start_would(self):
        """The forced slot had no tray when the job was held; green is in A2 now.
        Start used to judge a fresh match while dispatch kept the gap and held
        the job again."""
        requirements = [_req(1, "#FFFFFF"), _req(2, GREEN)]
        scheduler = _scheduler(requirements)
        item = _item(requirements, ams_mapping=json.dumps([0, -1]), skip_filament_check=False, filament_short=True)

        mapping, blockers = await self._start(scheduler, item)

        assert (mapping, blockers) == ([0, 1], [])

    @pytest.mark.asyncio
    async def test_an_acknowledged_pick_of_another_material_is_kept(self):
        requirements = [_req(1, GREEN, forced=False)]
        trays = TRAYS_004_NOW + [{"global_tray_id": 4, "type": "PLA", "color": "#000000", "tray_info_idx": "GFA00"}]
        scheduler = _scheduler(requirements, trays)
        item = _item(requirements, ams_mapping=json.dumps([4]))

        mapping, blockers = await self._start(scheduler, item)

        assert (mapping, blockers) == ([4], [])

    @pytest.mark.asyncio
    async def test_with_the_green_spool_gone_start_refuses_at_once(self):
        trays = [t for t in TRAYS_004_NOW if t["color"] != GREEN]
        scheduler = _scheduler(GREEN_FORCED, trays)
        item = _item(GREEN_FORCED, skip_filament_check=False, filament_short=True)

        _, blockers = await self._start(scheduler, item)

        assert blockers == [f"PETG {GREEN}"]

    @pytest.mark.asyncio
    async def test_no_saying_without_a_status(self):
        scheduler = _scheduler(GREEN_FORCED)
        item = _item(GREEN_FORCED)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = None
            assert await scheduler.print_anyway_mapping(AsyncMock(), item) is None
        assert await scheduler.print_anyway_mapping(AsyncMock(), _item(GREEN_FORCED, printer_id=None)) is None
        assert await scheduler.print_anyway_mapping(AsyncMock(), _item(GREEN_FORCED, use_ams=False)) is None
