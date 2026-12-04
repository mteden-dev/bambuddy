"""Plates assigned to orders by hand: their pieces go to that order first (fork).

See planner.allocate's ``reserved`` and products.serve_in_order's ``pins``.
"""

from __future__ import annotations

from types import SimpleNamespace

from backend.app.services import product_planner as planner, products as svc

TOP, BOTTOM, TRAY = 1, 2, 3
SPECS = [
    planner.PartSpec(TOP, 1, matched=True),
    planner.PartSpec(BOTTOM, 1, matched=True),
    planner.PartSpec(TRAY, 1),
]


def order(order_id: int, quantity: int = 1):
    return SimpleNamespace(id=order_id, quantity=quantity, due_date=None, product_id=0, priority=False)


def box(printer_id: int, n: int = 1) -> planner.Pool:
    pool: planner.Pool = {}
    planner.pool_add(pool, printer_id, ((TOP, n), (BOTTOM, n), (TRAY, n)))
    return pool


def test_reserved_pieces_go_to_their_order_and_no_earlier_one_takes_them():
    needs = [planner.OrderNeed(10, 1), planner.OrderNeed(20, 1)]
    stock = box(3)
    # Without a reservation the earlier order takes the one box.
    assert planner.allocate(SPECS, stock, needs).units == {10: 1, 20: 0}
    kept = planner.allocate(SPECS, stock, needs, {20: box(3)})
    assert kept.units == {10: 0, 20: 1}
    assert kept.taken[20] == box(3)


def test_what_a_reservation_does_not_need_goes_on_to_the_later_orders():
    needs = [planner.OrderNeed(10, 1), planner.OrderNeed(20, 1)]
    stock = box(3, 2)
    # Order 10 is first: of the two boxes kept for it, the second goes on to order 20.
    kept = planner.allocate(SPECS, stock, needs, {10: box(3, 2)})
    assert kept.units == {10: 1, 20: 1}


def test_pieces_kept_for_an_order_not_sharing_go_to_none_and_never_more_than_there():
    needs = [planner.OrderNeed(10, 1)]
    assert planner.allocate(SPECS, box(3), needs, {99: box(3)}).units == {10: 0}
    # A reservation of more than the stock holds takes what there is.
    assert planner.allocate(SPECS, box(3), [planner.OrderNeed(20, 1)], {20: box(3, 5)}).units == {20: 1}


def test_a_job_assigned_to_an_order_serves_it_first_and_the_rest_flows_on():
    a, b = order(10), order(20)
    jobs = [((TOP, 1), (BOTTOM, 1), (TRAY, 1)), ((TOP, 1), (BOTTOM, 1), (TRAY, 1))]
    assert svc.serve_in_order(SPECS, {}, [a, b], jobs) == [[a], [b]]
    # The second plate assigned to order 10: it serves 10, and the first one goes to 20.
    assert svc.serve_in_order(SPECS, {}, [a, b], jobs, [None, 10]) == [[b], [a]]
    # Assigned to an order that no longer shares (closed): as usual.
    assert svc.serve_in_order(SPECS, {}, [a, b], jobs, [None, 99]) == [[a], [b]]
