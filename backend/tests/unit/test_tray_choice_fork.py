"""Which of several matching trays a printer takes (fork, services/tray_choice).

The farm's Tray printer (002) pools its spools: it drains the emptiest matching
spool first and lets AMS backup move on to the next. Every other printer takes
the smallest spool that holds the whole slot, so remnants get used without a
mid-print switch.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import filament_aliases, product_filament, tray_choice
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.product_filament import PrinterSpools
from backend.app.services.tray_choice import EMPTIEST, SMALLEST_FIT, TrayChoice

GREEN = "#408002"


def _tray(gtid: int, color: str = GREEN, kind: str = "PETG", tii: str = "GFG99", remain: int = -1) -> dict:
    return {
        "type": kind,
        "color": color,
        "color_known": True,
        "tray_info_idx": tii,
        "ams_id": 0,
        "tray_id": gtid,
        "is_ht": False,
        "is_external": False,
        "global_tray_id": gtid,
        "extruder_id": None,
        "remain": remain,
    }


def _req(grams: float | None = 107.5, color: str = GREEN, forced: bool = True, tii: str = "GFG99") -> dict:
    req = {"slot_id": 1, "type": "PETG", "color": color, "tray_info_idx": tii, "force_color_match": forced}
    if grams is not None:
        req["used_grams"] = grams
    return req


def _ids(trays: list[dict]) -> list[int]:
    return [t["global_tray_id"] for t in trays]


# 002 on 2026-12-07: A1 495 g, A2 38 g, A3 62 g of the same green, A4 white.
LEFT_002 = {0: 495.0, 1: 38.0, 2: 62.0, 3: 888.0}
LOADED_002 = [_tray(0), _tray(1), _tray(2), _tray(3, color="#FFFFFF")]


class TestModeFor:
    def test_a_tray_printer_with_backup_on_drains_its_spools(self):
        assert tray_choice.mode_for(3, frozenset({3}), True) == EMPTIEST

    def test_backup_not_reported_yet_counts_as_on(self):
        assert tray_choice.mode_for(3, frozenset({3}), None) == EMPTIEST

    def test_without_backup_even_a_tray_printer_takes_a_spool_that_fits(self):
        assert tray_choice.mode_for(3, frozenset({3}), False) == SMALLEST_FIT

    def test_every_other_printer_takes_the_smallest_spool_that_fits(self):
        assert tray_choice.mode_for(4, frozenset({3}), True) == SMALLEST_FIT

    def test_the_global_setting_drains_every_printer_with_backup(self):
        assert tray_choice.mode_for(4, frozenset(), True, prefer_lowest=True) == EMPTIEST
        assert tray_choice.mode_for(4, frozenset(), False, prefer_lowest=True) == SMALLEST_FIT


class TestOrder:
    def test_emptiest_puts_the_least_grams_first_and_the_unknown_last(self):
        choice = TrayChoice(EMPTIEST, left={0: 495.0, 1: 38.0, 2: 62.0})
        trays = [_tray(0), _tray(1), _tray(4, remain=30), _tray(5), _tray(2)]
        # Known grams, then an RFID spool's per-cent, then nothing known.
        assert _ids(choice.order(_req(), trays)) == [1, 2, 0, 4, 5]

    def test_smallest_fit_takes_the_smallest_spool_holding_the_slot_with_the_margin(self):
        choice = TrayChoice(SMALLEST_FIT, left={0: 495.0, 1: 38.0, 2: 110.0, 3: 150.0}, margin_pct=5)
        trays = [_tray(0), _tray(1), _tray(2), _tray(3), _tray(4)]
        # 107.5 g + 5 % = 112.9 g: 110 g no longer holds it. Then the unknown
        # tray, then the too-small ones, the largest first.
        assert _ids(choice.order(_req(107.5), trays)) == [3, 0, 4, 2, 1]

    def test_smallest_fit_without_grams_in_the_file_keeps_slot_order(self):
        choice = TrayChoice(SMALLEST_FIT, left={0: 495.0, 1: 38.0})
        assert _ids(choice.order(_req(grams=None), [_tray(0), _tray(1)])) == [0, 1]

    def test_spools_that_rank_the_same_keep_their_slot_order(self):
        choice = TrayChoice(SMALLEST_FIT, left={0: 500.0, 1: 500.0})
        assert _ids(choice.order(_req(100), [_tray(0), _tray(1)])) == [0, 1]


def _external(gtid: int = 254, color: str = GREEN, remain: int = 0) -> dict:
    return {**_tray(gtid, color=color, tii="Pae1b18a", remain=remain), "ams_id": -1, "tray_id": 0, "is_external": True}


class TestExternalWithoutASpool:
    """A P1S reports the filament last set for its external holder with nothing there.

    003 on 2026-12-13: a 9x19 box needing 95 g of black went to that phantom
    black (no amount, so no check) instead of A3's 14 g, and failed with
    "External filament is missing" instead of waiting for a spool.
    """

    def test_smallest_fit_takes_even_a_too_small_ams_spool_before_it(self):
        choice = TrayChoice(SMALLEST_FIT, left={2: 14.0}, margin_pct=5)
        assert _ids(choice.order(_req(94.8), [_tray(2), _external()])) == [2, 254]

    def test_smallest_fit_takes_an_ams_spool_of_unknown_amount_before_it(self):
        choice = TrayChoice(SMALLEST_FIT, left={}, margin_pct=5)
        assert _ids(choice.order(_req(94.8), [_external(), _tray(2)])) == [2, 254]

    def test_without_grams_in_the_file_it_still_comes_after_the_ams(self):
        choice = TrayChoice(SMALLEST_FIT, left={})
        assert _ids(choice.order(_req(grams=None), [_external(), _tray(2)])) == [2, 254]

    def test_the_tray_printer_drains_the_ams_before_it_despite_its_zero_per_cent(self):
        choice = TrayChoice(EMPTIEST, left={1: 38.0})
        assert _ids(choice.order(_req(), [_external(remain=0), _tray(1), _tray(2)])) == [1, 2, 254]

    def test_an_external_spool_on_record_is_weighed_like_any_tray(self):
        choice = TrayChoice(SMALLEST_FIT, left={2: 14.0, 254: 600.0}, margin_pct=5)
        assert _ids(choice.order(_req(94.8), [_tray(2), _external()])) == [254, 2]

    def test_with_nothing_else_of_its_colour_it_is_still_taken(self, scheduler):
        loaded = [_tray(0, color="#FFFFFF"), _external(color="#000000")]
        mapping = scheduler._match_filaments_to_slots(
            [_req(94.8, color="#000000", tii="Pae1b18a")],
            loaded,
            tray_order=TrayChoice(SMALLEST_FIT, left={0: 500.0}, margin_pct=5),
        )
        assert mapping == [254]

    @pytest.fixture
    def farm_aliases(self):
        # Live's groups on 2026-12-13: the external holder's 161616 is black,
        # and the custom PETG profile is GFG99.
        filament_aliases.apply(
            filament_aliases.clean({"colors": [["161616", "000000"]], "presets": [["GFG99", "Pae1b18a"]]})
        )
        yield
        filament_aliases.apply(filament_aliases.Aliases())

    def test_003_takes_a3_for_the_box_not_the_external_holder(self, scheduler, farm_aliases):
        # 003's live status on 2026-12-13, as MQTT reported it: A3 and the
        # external holder are the same black to the matcher, so only the order decides.
        def ams_tray(tray_id: int, color: str, tii: str = "Pae1b18a") -> dict:
            return {"id": str(tray_id), "tray_type": "PETG", "tray_color": f"{color}FF", "tray_info_idx": tii}

        status = SimpleNamespace(
            raw_data={
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            ams_tray(0, "E2DF60"),
                            {"id": "1"},
                            ams_tray(2, "000000"),
                            ams_tray(3, "FFFFFF", "GFG02"),
                        ],
                    }
                ],
                "vt_tray": [
                    {"id": 254, "tray_type": "PETG", "tray_color": "161616FF", "tray_info_idx": "Pae1b18a", "remain": 0}
                ],
            },
            nozzles=[],
            ams_extruder_map={},
        )
        loaded = scheduler._build_loaded_filaments(status)
        assert [f["global_tray_id"] for f in loaded if f["is_external"]] == [254]
        required = [
            {**_req(94.8, color="#000000", tii="GFG99"), "slot_id": 1},
            {**_req(1.05, color="#FFFFFF", tii="GFG02"), "slot_id": 2},
        ]
        choice = TrayChoice(SMALLEST_FIT, left={0: 531.56, 2: 14.03, 3: 98.56}, margin_pct=5)
        assert scheduler._match_filaments_to_slots(required, loaded, tray_order=choice) == [2, 3]


class TestExternalWithoutASpoolInANearestColourBucket:
    """Since #3917 the similar and fallback buckets take the nearest colour.

    The order alone only breaks ties there, so on 1.4.0 a phantom external of a
    nearer colour beat an AMS tray the order put first. It now ranks after every
    AMS tray of its bucket, as it did on 1.3.2 when the fallback took the first.
    """

    FIT = TrayChoice(SMALLEST_FIT, left={0: 500.0}, margin_pct=5)

    def _map(self, scheduler, req: dict, loaded: list[dict], **kwargs) -> list[int] | None:
        return scheduler._match_filaments_to_slots([req], loaded, **{"tray_order": self.FIT, **kwargs})

    def test_a_similar_ams_tray_beats_a_nearer_similar_external(self, scheduler):
        loaded = [_tray(0, color="#202020"), _external(color="#101010")]
        assert self._map(scheduler, _req(color="#000000", forced=False, tii=""), loaded) == [0]

    def test_the_fallback_takes_an_ams_tray_of_the_type_before_a_nearer_external(self, scheduler):
        loaded = [_tray(0, color="#FFFFFF"), _external(color="#505050")]
        assert self._map(scheduler, _req(color="#000000", forced=False, tii=""), loaded) == [0]

    def test_the_right_variant_in_another_colour_takes_the_ams_tray_first(self, scheduler):
        loaded = [_tray(0, color="#FFFFFF", tii="Pae1b18a"), _external(color="#505050")]
        assert self._map(scheduler, _req(color="#000000", forced=False, tii="Pae1b18a"), loaded) == [0]

    def test_the_very_colour_on_the_phantom_does_not_beat_a_similar_one_in_the_ams(self, scheduler):
        loaded = [_tray(0, color="#202020"), _external(color="#000000")]
        assert self._map(scheduler, _req(color="#000000", forced=False, tii=""), loaded) == [0]

    def test_the_very_colour_on_an_external_spool_on_record_still_beats_a_similar_one(self, scheduler):
        loaded = [_tray(0, color="#202020"), _external(color="#000000")]
        choice = TrayChoice(SMALLEST_FIT, left={0: 500.0, 254: 600.0}, margin_pct=5)
        req = _req(color="#000000", forced=False, tii="")
        assert self._map(scheduler, req, loaded, tray_order=choice) == [254]

    def test_the_phantom_of_the_very_colour_is_still_taken_when_the_ams_has_no_such_colour(self, scheduler):
        loaded = [_tray(0, color="#FFFFFF"), _external(color="#000000")]
        assert self._map(scheduler, _req(color="#000000", forced=False, tii=""), loaded) == [254]

    def test_an_external_spool_on_record_is_ranked_by_colour(self, scheduler):
        loaded = [_tray(0, color="#202020"), _external(color="#101010")]
        choice = TrayChoice(SMALLEST_FIT, left={0: 500.0, 254: 600.0}, margin_pct=5)
        req = _req(color="#000000", forced=False, tii="")
        assert self._map(scheduler, req, loaded, tray_order=choice) == [254]

    def test_the_global_setting_keeps_upstreams_nearest_colour(self, scheduler):
        loaded = [_tray(0, color="#202020"), _external(color="#101010")]
        req = _req(color="#000000", forced=False, tii="")
        assert self._map(scheduler, req, loaded, prefer_lowest=True, tray_order=None) == [254]

    def test_the_second_pass_does_not_hand_a_later_slot_the_external(self, scheduler):
        # Slot 1 has no good match and falls back; slot 2 takes its exact white.
        loaded = [_tray(0, color="#FFFFFF"), _tray(1, color="#E0E000"), _external(color="#505050")]
        required = [
            {**_req(color="#000000", forced=False, tii=""), "slot_id": 1},
            {**_req(color="#FFFFFF", forced=False, tii=""), "slot_id": 2},
        ]
        assert scheduler._match_filaments_to_slots(required, loaded, tray_order=self.FIT) == [1, 0]


class TestExternalWithoutASpoolBeyondTheOrder:
    """Where the matcher re-sorts or takes a unique profile, the order alone did not hold.

    Proofs from the review of the rebase onto 1.4.0: a forced slot (every
    product plate) and a profile only the phantom names still took it.
    """

    FIT = TrayChoice(SMALLEST_FIT, left={2: 500.0}, margin_pct=5)

    def _map(self, scheduler, req, loaded, choice=None):
        return scheduler._match_filaments_to_slots([req], loaded, tray_order=choice or self.FIT)

    def test_a_forced_slot_takes_an_ams_tray_no_eye_tells_apart_before_the_very_same_hex(self, scheduler):
        loaded = [_tray(2, color="#171717", tii="Pae1b18a"), _external(color="#161616")]
        assert self._map(scheduler, _req(95.0, color="#161616", tii="Pae1b18a"), loaded) == [2]

    def test_a_forced_slot_takes_an_ams_tray_naming_no_profile_before_the_phantom_naming_it(self, scheduler):
        loaded = [_tray(2, color="#000000", tii=""), _external(color="#000000")]
        assert self._map(scheduler, _req(95.0, color="#000000", tii="Pae1b18a"), loaded) == [2]

    def test_a_forced_slot_still_takes_the_external_when_nothing_else_fits(self, scheduler):
        loaded = [_tray(2, color="#FFFFFF"), _external(color="#000000")]
        assert self._map(scheduler, _req(95.0, color="#000000", tii="Pae1b18a"), loaded) == [254]

    @pytest.mark.parametrize("mode", [SMALLEST_FIT, EMPTIEST])
    def test_a_profile_only_the_phantom_names_does_not_beat_the_colour_in_the_ams(self, scheduler, mode):
        loaded = [_tray(2, color="#000000", tii="GFG99"), _external(color="#000000")]
        choice = TrayChoice(mode, left={2: 500.0}, margin_pct=5)
        req = _req(95.0, color="#000000", forced=False, tii="Pae1b18a")
        assert self._map(scheduler, req, loaded, choice) == [2]

    @pytest.mark.parametrize(
        "ams_tii,ext_tii",
        [("GFG99", "Pae1b18a"), ("Pae1b18a", "Pae1b18a"), ("GFG99", "GFG98")],
        ids=["only the phantom names the profile", "both name it", "neither names it"],
    )
    def test_an_unforced_slot_takes_an_ams_tray_no_eye_tells_apart_before_the_very_hex(
        self, scheduler, ams_tii, ext_tii
    ):
        external = {**_external(color="#161616"), "tray_info_idx": ext_tii}
        loaded = [_tray(2, color="#171717", tii=ams_tii), external]
        req = _req(95.0, color="#161616", forced=False, tii="Pae1b18a")
        assert self._map(scheduler, req, loaded) == [2]

    def test_a_slot_without_a_colour_takes_the_ams_tray_of_its_type(self, scheduler):
        loaded = [_tray(2, color="#000000", tii="GFG99"), _external(color="#000000")]
        req = {**_req(95.0, forced=False, tii="Pae1b18a"), "color": ""}
        assert self._map(scheduler, req, loaded) == [2]

    def test_the_profile_on_an_external_spool_on_record_still_wins(self, scheduler):
        loaded = [_tray(2, color="#000000", tii="GFG99"), _external(color="#000000")]
        choice = TrayChoice(SMALLEST_FIT, left={2: 500.0, 254: 600.0}, margin_pct=5)
        req = _req(95.0, color="#000000", forced=False, tii="Pae1b18a")
        assert self._map(scheduler, req, loaded, choice) == [254]

    def test_the_global_setting_keeps_upstreams_unique_profile(self, scheduler):
        loaded = [_tray(2, color="#000000", tii="GFG99"), _external(color="#000000")]
        req = _req(95.0, color="#000000", forced=False, tii="Pae1b18a")
        assert scheduler._match_filaments_to_slots([req], loaded, prefer_lowest=True) == [254]


def test_the_trace_names_the_right_profile_in_another_colour(scheduler):
    loaded = [_tray(0, color="#FFFFFF", tii="Pae1b18a"), _tray(1, color="#E0E000", tii="Pae1b18a")]
    explain: list[dict] = []
    req = _req(95.0, color="#000000", forced=False, tii="Pae1b18a")
    scheduler._match_filaments_to_slots([req], loaded, explain=explain)
    assert explain[0]["via"] == "idx_other_color"


@pytest.fixture
def scheduler():
    return PrintScheduler()


class TestMatcher:
    def test_the_tray_printer_prints_from_the_emptiest_green_spool(self, scheduler):
        mapping = scheduler._match_filaments_to_slots(
            [_req()], LOADED_002, tray_order=TrayChoice(EMPTIEST, left=LEFT_002)
        )
        assert mapping == [1]

    def test_another_printer_prints_from_the_smallest_green_spool_that_holds_it(self, scheduler):
        left = {0: 495.0, 1: 38.0, 2: 160.0}
        mapping = scheduler._match_filaments_to_slots([_req()], LOADED_002, tray_order=TrayChoice(SMALLEST_FIT, left))
        assert mapping == [2]

    def test_when_no_spool_holds_it_the_fullest_is_taken(self, scheduler):
        left = {0: 95.0, 1: 38.0, 2: 62.0}
        mapping = scheduler._match_filaments_to_slots([_req()], LOADED_002, tray_order=TrayChoice(SMALLEST_FIT, left))
        assert mapping == [0]

    def test_without_an_order_the_first_matching_tray_is_taken_as_upstream(self, scheduler):
        assert scheduler._match_filaments_to_slots([_req()], LOADED_002) == [0]

    def test_an_exact_colour_still_beats_an_emptier_similar_one(self, scheduler):
        loaded = [_tray(0, color="#418103"), _tray(1)]
        mapping = scheduler._match_filaments_to_slots(
            [_req(forced=False, tii="")], loaded, tray_order=TrayChoice(EMPTIEST, left={0: 10.0, 1: 900.0})
        )
        assert mapping == [1]

    def test_unforced_slots_are_ordered_too(self, scheduler):
        mapping = scheduler._match_filaments_to_slots(
            [_req(forced=False)], LOADED_002, tray_order=TrayChoice(EMPTIEST, left=LEFT_002)
        )
        assert mapping == [1]

    def test_the_global_setting_wins_over_the_printer_order(self, scheduler):
        mapping = scheduler._match_filaments_to_slots(
            [_req()],
            LOADED_002,
            True,
            {0: 10.0, 1: 900.0, 2: 900.0},
            tray_order=TrayChoice(SMALLEST_FIT, left=LEFT_002),
        )
        assert mapping == [0]

    def test_the_trace_names_the_grams_on_the_picked_tray_and_the_others(self, scheduler):
        explain: list[dict] = []
        scheduler._match_filaments_to_slots(
            [_req()], LOADED_002, tray_order=TrayChoice(EMPTIEST, left=LEFT_002), explain=explain
        )
        [slot] = explain
        assert slot["tray"] == 1 and slot["left_g"] == 38.0
        assert {a["tray"]: a["left_g"] for a in slot["alternatives"]} == {2: 62.0, 0: 495.0, 3: 888.0}


class TestScheduler:
    async def _mapping_call(self, scheduler, *, prefer_lowest: bool, choice: TrayChoice | None):
        captured: dict = {}

        def _capture(reqs, loaded, prefer, overrides, fts_installed=False, **kwargs):
            captured.update(prefer=prefer, **kwargs)
            return [0]

        status = SimpleNamespace(ams_filament_backup=True, raw_data={})
        # No creator: upstream's filament scope (#3522) lets every tray through.
        item = SimpleNamespace(filament_overrides=None, created_by_id=None)
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", return_value=status),
            patch.object(scheduler, "_get_filament_requirements", new=AsyncMock(return_value=[_req()])),
            patch.object(scheduler, "_build_loaded_filaments", return_value=LOADED_002),
            patch.object(scheduler, "_get_bool_setting", new=AsyncMock(return_value=prefer_lowest)),
            patch.object(scheduler, "_build_inventory_remain_overrides", new=AsyncMock(return_value={})),
            patch.object(tray_choice, "load", new=AsyncMock(return_value=choice)) as load,
            patch.object(scheduler, "_match_filaments_to_slots", side_effect=_capture),
        ):
            await scheduler._compute_ams_mapping_for_printer(MagicMock(), printer_id=3, item=item)
        return captured, load

    @pytest.mark.asyncio
    async def test_the_printer_order_reaches_the_matcher(self, scheduler):
        choice = TrayChoice(EMPTIEST, left=LEFT_002)
        captured, _ = await self._mapping_call(scheduler, prefer_lowest=False, choice=choice)
        assert captured["tray_order"] is choice

    @pytest.mark.asyncio
    async def test_with_the_global_setting_on_no_printer_order_is_read(self, scheduler):
        captured, load = await self._mapping_call(scheduler, prefer_lowest=True, choice=None)
        assert "tray_order" not in captured and captured["prefer"] is True
        load.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_order_leaves_upstream_slot_order(self, scheduler):
        captured, _ = await self._mapping_call(scheduler, prefer_lowest=False, choice=None)
        assert "tray_order" not in captured


class TestLoad:
    @pytest.mark.asyncio
    async def test_reads_the_mode_the_margin_and_the_grams(self):
        slots = [SimpleNamespace(global_tray_id=1, remaining_grams=38.0)]
        with (
            patch(
                "backend.app.services.slot_spools.load_check_settings",
                new=AsyncMock(return_value=SimpleNamespace(margin_pct=5.0)),
            ),
            patch("backend.app.services.slot_spools.pooled_printer_ids", new=AsyncMock(return_value=frozenset({3}))),
            patch("backend.app.services.filament_deficit.build_slot_materials", new=AsyncMock(return_value=slots)),
        ):
            choice = await tray_choice.load(MagicMock(), 3, SimpleNamespace(ams_filament_backup=True))
        assert choice == TrayChoice(EMPTIEST, left={1: 38.0}, margin_pct=5.0)

    @pytest.mark.asyncio
    async def test_a_failure_gives_no_order(self):
        with patch(
            "backend.app.services.slot_spools.pooled_printer_ids", new=AsyncMock(side_effect=RuntimeError("db"))
        ):
            assert await tray_choice.load(MagicMock(), 3, SimpleNamespace(ams_filament_backup=True)) is None


class TestPlanner:
    def test_the_plan_takes_the_tray_the_scheduler_will(self):
        spools = PrinterSpools(loaded=LOADED_002, left=LEFT_002, choice=TrayChoice(EMPTIEST, left=LEFT_002))
        [use] = product_filament.match([_req()], spools, force=True)
        assert use.tray == 1

    def test_a_plan_does_not_count_on_an_external_spool_without_a_spool(self):
        left = {2: 14.0}
        loaded = [_tray(2), _external()]
        spools = PrinterSpools(loaded=loaded, left=left, choice=TrayChoice(SMALLEST_FIT, left=left, margin_pct=5))
        [use] = product_filament.match([_req(94.8)], spools, force=True)
        assert use.tray == 2

    def test_a_plan_on_another_printer_takes_the_smallest_spool_that_holds_the_plate(self):
        left = {0: 495.0, 1: 38.0, 2: 160.0}
        spools = PrinterSpools(loaded=LOADED_002, left=left, choice=TrayChoice(SMALLEST_FIT, left=left))
        [use] = product_filament.match([_req()], spools, force=True)
        assert use.tray == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("printer_id", "mode"), [(3, EMPTIEST), (4, SMALLEST_FIT)])
    async def test_each_printer_gets_its_order_with_the_amounts(self, printer_id, mode):
        status = SimpleNamespace(raw_data={"print": {}}, ams_filament_backup=True, fila_switch=None)
        slots = [SimpleNamespace(global_tray_id=1, remaining_grams=38.0, material_key="green", extruder=0)]
        check = MagicMock(margin_pct=5.0)
        check.per_slot_on.return_value = printer_id != 3
        with (
            patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=status),
            patch("backend.app.services.print_scheduler.scheduler._build_loaded_filaments", MagicMock(return_value=[])),
            patch("backend.app.services.print_scheduler.scheduler._get_bool_setting", AsyncMock(return_value=False)),
            patch("backend.app.services.filament_deficit._warnings_disabled", AsyncMock(return_value=False)),
            patch("backend.app.services.filament_deficit.build_slot_materials", AsyncMock(return_value=slots)),
            patch("backend.app.services.slot_spools.load_check_settings", AsyncMock(return_value=check)),
            patch("backend.app.services.slot_spools.pooled_printer_ids", AsyncMock(return_value=frozenset({3}))),
        ):
            spools = await product_filament.load_spools(MagicMock(), [printer_id])
        assert spools[printer_id].choice == TrayChoice(mode, left={1: 38.0}, margin_pct=5.0)


class TestPrintDialog:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("printer_id", "backup", "mode"), [(3, True, EMPTIEST), (3, False, SMALLEST_FIT), (4, True, SMALLEST_FIT)]
    )
    async def test_the_dialog_is_told_the_order_the_scheduler_uses(self, printer_id, backup, mode):
        with (
            patch(
                "backend.app.services.slot_spools.load_check_settings",
                new=AsyncMock(return_value=SimpleNamespace(margin_pct=5.0)),
            ),
            patch("backend.app.services.slot_spools.pooled_printer_ids", new=AsyncMock(return_value=frozenset({3}))),
        ):
            got = await tray_choice.describe_for(MagicMock(), printer_id, SimpleNamespace(ams_filament_backup=backup))
        assert got == {"mode": mode, "margin_pct": 5.0}
