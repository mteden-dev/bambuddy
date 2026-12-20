"""The product planner: a set begun is finished on its printer (fork).

See services/product_planner.py ("a set begun" in the module docstring). The
case behind it (2026-12-20): a base printing on one printer lost its lid to a
whole new set on another printer that was ready three hours sooner, for an
order with no due date, and the base was left with nothing to go with it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backend.app.services import product_planner as planner
from backend.app.services.product_planner import (
    Arrival,
    OrderNeed,
    PartSpec,
    PlanInputs,
    PlannedPlate,
    PlannerPrinter,
    PlateOption,
    plan,
)

NOW = datetime(2026, 12, 20, 18, 36, tzinfo=timezone.utc)
LID, BASE, TRAY = 1, 2, 3
PARTS = [PartSpec(LID, 1, True), PartSpec(BASE, 1, True, finish_s=3600), PartSpec(TRAY, 1, False, finish_s=3600)]
LID_PLATE = PlateOption(501, "p1s", 106 * 60, ((LID, 1),))
BASE_PLATE = PlateOption(502, "p1s", 169 * 60, ((BASE, 1),))
TRAY_PLATE = PlateOption(503, "p1s", 90 * 60, ((TRAY, 1),))
# Printer 2 is printing a base and is busy with other work until tomorrow
# noon; printers 1 and 4 are free this evening.
BUSY_UNTIL = datetime(2026, 12, 21, 11, 32, tzinfo=timezone.utc)
BASE_DONE = datetime(2026, 12, 20, 20, 56, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 23, 22, 59, tzinfo=timezone.utc)


def _staffed(end: datetime) -> datetime:
    """Someone clears plates from 6:15 to 22:00, in 15 minutes."""
    if 6 <= end.hour < 22:
        return end + timedelta(minutes=15)
    morning = end.replace(hour=6, minute=15, second=0, microsecond=0)
    if end.hour >= 22:
        morning += timedelta(days=1)
    return morning


def _inputs(orders: list[OrderNeed], **kw) -> PlanInputs:
    values = {
        "now": NOW,
        "parts": PARTS,
        "options": [LID_PLATE, BASE_PLATE, TRAY_PLATE],
        "printers": [
            PlannerPrinter(1, "p1s", NOW.replace(hour=19, minute=37)),
            PlannerPrinter(2, "p1s", BUSY_UNTIL),
            PlannerPrinter(4, "p1s", NOW.replace(hour=22, minute=16)),
        ],
        "orders": orders,
        "stock": {TRAY: {0: 2}},
        "arriving": [Arrival(BASE_DONE, 2, ((BASE, 1),))],
        "ready_after": _staffed,
    }
    values.update(kw)
    return PlanInputs(**values)


def _printed(result: planner.Plan) -> list[tuple[int, int]]:
    return sorted((p.printer_id, p.option.id) for p in result.plates)


def test_a_base_printing_without_its_lid_gets_the_lid_on_its_printer():
    # A whole new set on printer 4 would make order 11 ready about three hours
    # sooner, but order 11 has no due date: the base printing on printer 2
    # gets its lid there, and one new set prints for order 10.
    result = plan(_inputs([OrderNeed(10, 1, due=LATER), OrderNeed(11, 1)]))
    assert (2, LID_PLATE.id) in _printed(result)
    assert sum(1 for p in result.plates if p.option.id == BASE_PLATE.id) == 1
    assert result.abandoned == {}
    assert result.extra == {}
    assert all(ready is not None and ready <= LATER for ready in result.ready_at.values())


def test_a_due_date_met_either_way_still_finishes_the_set():
    due = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)
    result = plan(_inputs([OrderNeed(10, 1, due=LATER), OrderNeed(11, 1, due=due)]))
    assert (2, LID_PLATE.id) in _printed(result)
    assert result.abandoned == {}
    assert result.ready_at[11] is not None and result.ready_at[11] <= due


def test_a_new_set_elsewhere_wins_only_when_finishing_would_miss_a_due_date():
    # Order 11 ships tomorrow at 10:00: printer 2 cannot print the lid before
    # noon, so a whole new set elsewhere is the only way to keep the date,
    # and the plan says the base is left waiting.
    due = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    result = plan(_inputs([OrderNeed(10, 1, due=LATER), OrderNeed(11, 1, due=due)]))
    assert all(p.printer_id != 2 for p in result.plates)
    assert sum(1 for p in result.plates if p.option.id == BASE_PLATE.id) == 2
    assert result.abandoned == {BASE: 1}
    assert all(ready is not None and ready <= due for ready in result.ready_at.values())


def test_an_order_late_already_takes_whichever_way_is_less_late():
    # Due an hour ago: late whatever prints. With printer 2 busy until noon a
    # new set elsewhere is less late, so it wins.
    due = NOW - timedelta(hours=1)
    result = plan(_inputs([OrderNeed(11, 1, due=due)]))
    assert result.abandoned == {BASE: 1}
    # Printer 2 free now: finishing the set is the sooner way too.
    free = _inputs([OrderNeed(11, 1, due=due)])
    free.printers = [PlannerPrinter(1, "p1s", NOW), PlannerPrinter(2, "p1s", NOW)]
    result = plan(free)
    assert _printed(result) == [(2, LID_PLATE.id)]
    assert result.abandoned == {}


def test_more_sets_begun_than_wanted_leave_only_the_rest_waiting():
    # Bases printing on printers 2 and 4, one box wanted: one base gets its
    # lid, the other waits for a later order; nothing new is printed beyond it.
    arriving = [Arrival(BASE_DONE, 2, ((BASE, 1),)), Arrival(BASE_DONE, 4, ((BASE, 1),))]
    result = plan(_inputs([OrderNeed(10, 1)], arriving=arriving))
    assert [o for _, o in _printed(result)] == [LID_PLATE.id]
    assert result.plates[0].printer_id in (2, 4)
    assert result.abandoned == {BASE: 1}


def test_left_waiting_counts_only_pieces_of_sets_begun_that_stay_unpaired():
    inputs = _inputs([OrderNeed(10, 1)])
    begun = planner._Begun.of(inputs)
    assert begun.pieces == {BASE: {2: 1}}

    def at(printer_id: int, option: PlateOption) -> PlannedPlate:
        return PlannedPlate(option, printer_id, NOW, NOW, NOW, True)

    # A lid on printer 2 pairs with the base there.
    assert begun.left_waiting([at(2, LID_PLATE)]) == {}
    # A whole set on printer 1 leaves it waiting, and so does a lid elsewhere.
    assert begun.left_waiting([at(1, LID_PLATE), at(1, BASE_PLATE)]) == {BASE: 1}
    assert begun.left_waiting([at(4, LID_PLATE)]) == {BASE: 1}
    # A whole new set on printer 2 itself leaves one base there over.
    assert begun.left_waiting([at(2, LID_PLATE), at(2, BASE_PLATE)]) == {BASE: 1}
    # A lid of no known printer in stock completes the base: nothing was begun.
    assert planner._Begun.of(_inputs([OrderNeed(10, 1)], stock={LID: {0: 1}})).pieces == {}


def test_without_a_set_begun_nothing_is_left_waiting():
    result = plan(_inputs([OrderNeed(10, 1), OrderNeed(11, 1)], arriving=[]))
    assert result.abandoned == {}
    assert sum(1 for p in result.plates if p.option.id == BASE_PLATE.id) == 2
