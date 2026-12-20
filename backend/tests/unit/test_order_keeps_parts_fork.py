"""What an order has stays its own: a later order does not take it (fork).

See planner.allocate's ``kept``, planner.ready_times with ``Arrival.kept_for``
and services/products.py, "what an order has".
"""

from __future__ import annotations

from datetime import datetime, timedelta

from backend.app.services import product_planner as planner

TOP, BOTTOM, TRAY = 1, 2, 3
# A box: top and bottom from one printer, two trays.
SPECS = [
    planner.PartSpec(TOP, 1, matched=True),
    planner.PartSpec(BOTTOM, 1, matched=True),
    planner.PartSpec(TRAY, 2),
]
NOW = datetime(2026, 12, 19, 22, 30)


def pool(*cells: tuple[int, int, int]) -> planner.Pool:
    result: planner.Pool = {}
    for part_id, printer_id, n in cells:
        planner.pool_add(result, printer_id, ((part_id, n),))
    return result


def box(printer_id: int) -> planner.Pool:
    return pool((TOP, printer_id, 1), (BOTTOM, printer_id, 1), (TRAY, printer_id, 2))


def test_a_new_order_due_sooner_does_not_take_the_box_an_older_one_has():
    # The new order (due) comes first in the sharing, the older one (no due date) has the box.
    new, old = planner.OrderNeed(20, 1, NOW + timedelta(days=2)), planner.OrderNeed(10, 1)
    assert planner.allocate(SPECS, box(5), [new, old]).units == {20: 1, 10: 0}
    kept = planner.allocate(SPECS, box(5), [new, old], kept={10: box(5)})
    assert kept.units == {20: 0, 10: 1}
    assert kept.pieces[20] == {TOP: 0, BOTTOM: 0, TRAY: 0}


def test_an_order_short_of_its_box_holds_on_to_what_it_has():
    # The older order has the bottom and the trays in stock; its top is still printing.
    has = pool((BOTTOM, 5, 1), (TRAY, 3, 2))
    new, old = planner.OrderNeed(20, 1, NOW), planner.OrderNeed(10, 1)
    # Shared in order, the new one counts them as its progress.
    assert planner.allocate(SPECS, has, [new, old]).pieces[20] == {TOP: 0, BOTTOM: 1, TRAY: 2}
    allocation = planner.allocate(SPECS, has, [new, old], kept={10: has})
    assert allocation.units == {20: 0, 10: 0}
    assert allocation.held[10] == has
    assert allocation.left == {BOTTOM: {5: 0}, TRAY: {3: 0}}
    assert allocation.pieces[10] == {TOP: 0, BOTTOM: 1, TRAY: 2}
    assert allocation.pieces[20] == {TOP: 0, BOTTOM: 0, TRAY: 0}
    # Its top done, on the same printer: it completes with what it has.
    done = pool((BOTTOM, 5, 1), (TRAY, 3, 2), (TOP, 5, 1))
    assert planner.allocate(SPECS, done, [new, old], kept={10: has}).units == {20: 0, 10: 1}


def test_what_a_complete_order_does_not_need_goes_on():
    first, second = planner.OrderNeed(1, 1), planner.OrderNeed(2, 1)
    two = pool((TOP, 5, 2), (BOTTOM, 5, 2), (TRAY, 5, 4))
    assert planner.allocate(SPECS, two, [first, second], kept={1: two}).units == {1: 1, 2: 1}


def test_an_order_that_may_take_kept_pieces_uses_the_free_ones_first_and_the_last_order_loses_first():
    taker = planner.OrderNeed(1, 1, NOW, takes_kept=True)
    middle, last = planner.OrderNeed(2, 1), planner.OrderNeed(3, 1)
    # A free box: it takes that one and nobody loses anything.
    stock = pool((TOP, 5, 3), (BOTTOM, 5, 3), (TRAY, 5, 6))
    kept = {2: box(5), 3: box(5)}
    allocation = planner.allocate(SPECS, stock, [taker, middle, last], kept=kept)
    assert allocation.units == {1: 1, 2: 1, 3: 1}
    assert allocation.took == {}
    # No free box: it takes the last order's, the middle one keeps its own.
    stock = pool((TOP, 5, 2), (BOTTOM, 5, 2), (TRAY, 5, 4))
    allocation = planner.allocate(SPECS, stock, [taker, middle, last], kept=kept)
    assert allocation.units == {1: 1, 2: 1, 3: 0}
    assert allocation.took == {1: {3: {TOP: 1, BOTTOM: 1, TRAY: 2}}}
    # Without leave to take it does not.
    plain = planner.OrderNeed(1, 1, NOW)
    assert planner.allocate(SPECS, stock, [plain, middle, last], kept=kept).units == {1: 0, 2: 1, 3: 1}


def test_a_priority_order_takes_what_later_orders_have():
    first, later = planner.OrderNeed(1, 1, priority=True), planner.OrderNeed(2, 1)
    allocation = planner.allocate(SPECS, box(5), [first, later], kept={2: box(5)})
    assert allocation.units == {1: 1, 2: 0}
    assert allocation.took == {1: {2: {TOP: 1, BOTTOM: 1, TRAY: 2}}}


def test_ready_times_give_an_order_what_it_keeps_and_the_new_plates_to_the_others_in_order():
    new = planner.OrderNeed(20, 1, NOW + timedelta(days=2))
    old = planner.OrderNeed(10, 1)
    top_done = NOW + timedelta(hours=8)
    plates_done = NOW + timedelta(hours=15)
    arrivals = [
        # The old order's bottom and trays in stock, its top printing.
        planner.Arrival(NOW, 5, ((BOTTOM, 1),), finished=True, kept_for=10),
        planner.Arrival(NOW, 3, ((TRAY, 2),), finished=True, kept_for=10),
        planner.Arrival(top_done, 5, ((TOP, 1),), kept_for=10),
        # The plan's plates: a whole box more.
        planner.Arrival(plates_done, 5, ((TOP, 1), (BOTTOM, 1))),
        planner.Arrival(plates_done, 3, ((TRAY, 2),)),
    ]
    ready = planner.ready_times(SPECS, [new, old], arrivals, NOW)
    assert ready == {10: top_done, 20: plates_done}
    # Without what the old one keeps, the first box goes to the order first in the sharing.
    plain = [planner.replace(a, kept_for=None) for a in arrivals]
    assert planner.ready_times(SPECS, [new, old], plain, NOW) == {20: top_done, 10: plates_done}
    # One that may take it is ready with the top.
    taker = planner.OrderNeed(20, 1, NOW + timedelta(hours=1), takes_kept=True)
    assert planner.ready_times(SPECS, [taker, old], arrivals, NOW) == {20: top_done, 10: plates_done}
