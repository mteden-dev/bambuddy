"""The product planner never loads a spool for work another printer has the filament for (fork).

See services/product_planner.py, "A spool is never loaded" in the module docstring.
Matched parts (a box's lid and base from one printer) come first: the rule picks
among printers that print the whole set from their spools, and a printer already
holding a set's pieces finishes the set there.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.app.services import decision_trace, product_planner as planner
from backend.app.services.product_planner import (
    OVERRULED_FILAMENT,
    PACK_CHEAPEST,
    SWAP_CHANGE,
    SWAP_LOAD,
    FilamentUse,
    OrderNeed,
    PartSpec,
    PlanInputs,
    PlannerPrinter,
    PlateOption,
    Preference,
    plan,
)

NOW = datetime(2026, 12, 11, 17, 35, tzinfo=timezone.utc)
H = 3600
GREEN = FilamentUse("PETG", "#408002", 80.0)
WHITE = FilamentUse("PETG", "#ffffff", 5.0)

# A loose part: one plate of 3 h.
TRAY = 3
TRAY_PLATE = 1
# A box: base and lid are matched (one printer per box).
BASE, LID = 10, 11
BASE_PLATE, LID_PLATE = 20, 21


def _printers(*free_h: float) -> list[PlannerPrinter]:
    return [PlannerPrinter(i + 1, "p1s", NOW + timedelta(hours=h)) for i, h in enumerate(free_h)]


def _loose(printers: list[PlannerPrinter], green_on: set[int], units: int = 1, **kw) -> PlanInputs:
    """One green tray plate; ``green_on``: the printers with a green spool in a tray."""
    values = {
        "now": NOW,
        "parts": [PartSpec(TRAY, 1, False)],
        "options": [PlateOption(TRAY_PLATE, "p1s", 3 * H, ((TRAY, 1),))],
        "printers": printers,
        "orders": [OrderNeed(1, units)],
        "stock": {},
        "plate_cost_s": 0,
        "swap_s": 600,
        "filament_use": {
            TRAY_PLATE: {p.id: (replace(GREEN, tray=0) if p.id in green_on else GREEN,) for p in printers}
        },
    }
    values.update(kw)
    return PlanInputs(**values)


def _box(printers: list[PlannerPrinter], green_on: set[int], white_on: set[int], **kw) -> PlanInputs:
    """A box: a green base plate (4 h) and a green and white lid plate (1 h)."""

    def uses(printer_id: int, *filaments: FilamentUse) -> tuple[FilamentUse, ...]:
        on = {GREEN.key: green_on, WHITE.key: white_on}
        return tuple(replace(f, tray=0 if f is GREEN else 1) if printer_id in on[f.key] else f for f in filaments)

    values = {
        "now": NOW,
        "parts": [PartSpec(BASE, 1, True), PartSpec(LID, 1, True)],
        "options": [
            PlateOption(BASE_PLATE, "p1s", 4 * H, ((BASE, 1),)),
            PlateOption(LID_PLATE, "p1s", 1 * H, ((LID, 1),)),
        ],
        "printers": printers,
        "orders": [OrderNeed(1, 1)],
        "stock": {},
        "plate_cost_s": 0,
        "swap_s": 600,
        "filament_use": {
            BASE_PLATE: {p.id: uses(p.id, GREEN) for p in printers},
            LID_PLATE: {p.id: uses(p.id, GREEN, WHITE) for p in printers},
        },
    }
    values.update(kw)
    return PlanInputs(**values)


# --- loose plates --------------------------------------------------------------------------


def test_a_printer_without_the_filament_never_takes_what_another_has_it_for():
    # 001 is free now but has no green; 004 has green and is free only in 5 h.
    [plate] = plan(_loose(_printers(0, 5), green_on={2})).plates
    assert plate.printer_id == 2
    assert plate.swap is None
    assert plate.load_avoided == (1,)


def test_a_spool_is_loaded_when_no_printer_has_the_filament():
    [plate] = plan(_loose(_printers(0, 5), green_on=set())).plates
    assert (plate.printer_id, plate.swap, plate.load_avoided) == (1, SWAP_LOAD, ())


def test_every_plate_waits_for_the_printer_with_the_filament():
    # Two plates: the second does not go to the free printer to be loaded either.
    plates = plan(_loose(_printers(0, 2), green_on={2}, units=2)).plates
    assert len(plates) == 2
    assert {p.printer_id for p in plates} == {2}
    assert all(p.swap is None for p in plates)


def test_a_spool_running_out_is_changed_not_avoided():
    # 001 has green, only too little of it: changing the spool is no load, so the
    # printer done first takes it as before.
    inputs = _loose(_printers(0, 5), green_on={1, 2}, filament_left={1: {0: 20.0}})
    [plate] = plan(inputs).plates
    assert (plate.printer_id, plate.swap, plate.load_avoided) == (1, SWAP_CHANGE, ())


def test_a_printer_whose_spools_are_not_known_does_not_bar_a_load():
    # 002's status is not known (no filament for it): it is not a printer "with the filament".
    inputs = _loose(_printers(0, 5), green_on=set())
    inputs.filament_use = {TRAY_PLATE: {1: (GREEN,)}}
    [plate] = plan(inputs).plates
    assert (plate.printer_id, plate.load_avoided) == (1, ())


def test_a_preference_for_a_printer_without_the_filament_is_overruled_for_it():
    # Someone prefers 001, done 5 h sooner, but it would need a spool loaded and 004 has green.
    inputs = _loose(_printers(0, 5), green_on={2}, preferences=[Preference(1, TRAY_PLATE, frozenset({TRAY}))])
    [plate] = plan(inputs).plates
    assert plate.printer_id == 2
    assert (plate.preferred, plate.overruled) == (1, OVERRULED_FILAMENT)


def test_the_improvement_does_not_move_a_plate_onto_a_printer_without_the_filament():
    # Three plates: spreading one onto the free 001 would end sooner, but 001 has no green.
    inputs = _loose(_printers(0, 1), green_on={2}, units=3)
    plates = plan(inputs).plates
    assert len(plates) == 3
    assert {p.printer_id for p in plates} == {2}


def test_the_improvement_may_still_move_a_plate_between_printers_with_the_filament():
    # Both 002 and 003 have green: the plates spread over them; 001 (none) gets nothing.
    inputs = _loose(_printers(0, 1, 1), green_on={2, 3}, units=2)
    plates = plan(inputs).plates
    assert sorted(p.printer_id for p in plates) == [2, 3]


# --- matched parts first -------------------------------------------------------------------


def test_the_whole_set_goes_to_the_printer_with_every_filament_of_it():
    # 001 free now has nothing, 002 has green only (the lid would need white loaded),
    # 004 has both and is free in 5 h: base and lid both print on 004.
    inputs = _box(_printers(0, 0, 5), green_on={2, 3}, white_on={3})
    plates = plan(inputs).plates
    assert sorted((p.option.id, p.printer_id) for p in plates) == [(BASE_PLATE, 3), (LID_PLATE, 3)]
    assert all(p.pinned and p.swap is None for p in plates)
    assert all(p.load_avoided == (1, 2) for p in plates)


def test_a_set_is_never_split_to_save_a_load():
    # No printer has both colours: the set stays on one printer, loading what it lacks,
    # rather than the base on 002 (green) and the lid on 003 (white).
    inputs = _box(_printers(0, 1, 1), green_on={2}, white_on={3})
    plates = plan(inputs).plates
    assert len({p.printer_id for p in plates}) == 1
    assert any(p.swap == SWAP_LOAD for p in plates)
    assert all(p.load_avoided == () for p in plates)


def test_a_printer_holding_the_base_finishes_the_set_with_a_spool_loaded():
    # The base printed on 001, which has no green now; 002 has green and is free.
    # The lid still prints on 001: top and bottom of a box come from one printer.
    inputs = _box(_printers(0, 0), green_on={2}, white_on={1, 2}, stock={BASE: {1: 1}})
    [plate] = plan(inputs).plates
    assert (plate.option.id, plate.printer_id, plate.swap) == (LID_PLATE, 1, SWAP_LOAD)


@pytest.mark.parametrize("leftovers_first", [True, False])
def test_both_ways_of_building_keep_a_set_on_the_printer_holding_its_pieces(leftovers_first):
    # The build that does not place sets' leftovers first must not bar their printer either.
    inputs = _box(_printers(0, 0), green_on={2}, white_on={1, 2}, stock={BASE: {1: 1}})
    covers = planner._Covers(inputs, frozenset({BASE, LID}))
    built = planner._build(inputs, {("p1s", "matched"): 1}, leftovers_first, covers, PACK_CHEAPEST)
    assert [(p.option.id, p.printer_id) for p in built.plates] == [(LID_PLATE, 1)]


# --- why ----------------------------------------------------------------------------------


@pytest.fixture
def recording(monkeypatch):
    decision_trace.recorder.forget()
    monkeypatch.setattr(decision_trace.recorder, "enabled", True)
    token = decision_trace.begin_planner_run()
    yield decision_trace.recorder
    decision_trace.end_planner_run(token)
    decision_trace.recorder.forget()


def test_the_trace_names_the_printers_passed_over(recording):
    [plate] = plan(_loose(_printers(0, 5), green_on={2})).plates

    decision_trace.planner_job(SimpleNamespace(id=31, created_at=NOW), plate, "planned", "1:tray.3mf", 5)

    (job,) = recording._buffer
    (candidate,) = job.candidates.values()
    assert candidate["detail"]["no_load_on"] == [1]
    assert "not on #1: a spool would have to be loaded there" in job.summary
