"""Priority orders: first in the stock and the plan, and the trace says why (fork).

See services/product_planner.py (``OrderNeed.priority``, ``PRIORITY_WEIGHT``),
services/products.py ("priority orders") and services/decision_trace.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.app.services import decision_trace, product_planner as pl
from backend.app.services.products import order_sort_key

NOW = datetime(2026, 12, 2, 8, tzinfo=UTC)
H = 3600


def _two_products(priority: bool) -> pl.PlanInputs:
    """Two products on one printer, a 2 h plate each: an Allegro order due in an hour, and a shop
    order with no due date listed first when it is priority (the caller sorts them so)."""
    allegro = pl.OrderNeed(61, 1, NOW + timedelta(hours=1), product_id=12)
    shop = pl.OrderNeed(60, 1, None, product_id=11, priority=priority)
    return pl.PlanInputs(
        now=NOW,
        parts=[pl.PartSpec(1, 1, product_id=11), pl.PartSpec(2, 1, product_id=12)],
        options=[pl.PlateOption(201, "P1S", 2 * H, ((1, 1),)), pl.PlateOption(202, "P1S", 2 * H, ((2, 1),))],
        printers=[pl.PlannerPrinter(1, "P1S", NOW)],
        orders=[shop, allegro] if priority else [allegro, shop],
        stock={},
    )


def test_without_priority_the_order_due_sooner_prints_first():
    plan = pl.plan(_two_products(priority=False))
    assert [p.option.id for p in plan.plates] == [202, 201]
    assert plan.ready_at[61] < plan.ready_at[60]


def test_a_priority_order_prints_first_whatever_the_others_due_date():
    plan = pl.plan(_two_products(priority=True))
    assert [p.option.id for p in plan.plates] == [201, 202]
    assert plan.ready_at[60] < plan.ready_at[61]


def test_a_priority_order_takes_the_stock_first():
    parts = [pl.PartSpec(1, 1)]
    orders = [pl.OrderNeed(60, 1, None, priority=True), pl.OrderNeed(61, 1, NOW)]
    allocation = pl.allocate(parts, {1: {0: 1}}, orders)
    assert allocation.units == {60: 1, 61: 0}


def test_priority_orders_share_the_stock_first_then_by_due_date_then_arrival():
    def order(order_id: int, *, priority: bool, due: datetime | None, created: datetime):
        return SimpleNamespace(id=order_id, priority=priority, due_date=due, created_at=created)

    naive = NOW.replace(tzinfo=None)
    orders = [
        order(1, priority=False, due=naive, created=naive),
        order(2, priority=True, due=None, created=naive + timedelta(hours=2)),
        order(3, priority=True, due=None, created=naive + timedelta(hours=1)),
        order(4, priority=True, due=naive + timedelta(days=3), created=naive + timedelta(hours=3)),
        order(5, priority=False, due=None, created=naive - timedelta(days=1)),
    ]
    assert [o.id for o in sorted(orders, key=order_sort_key)] == [4, 3, 2, 1, 5]


@pytest.fixture
def recording(monkeypatch):
    decision_trace.recorder.forget()
    monkeypatch.setattr(decision_trace.recorder, "enabled", True)
    token = decision_trace.begin_planner_run()
    yield decision_trace.recorder
    decision_trace.end_planner_run(token)
    decision_trace.recorder.forget()


def _planned() -> pl.PlannedPlate:
    option = pl.PlateOption(id=12, model="P1S", duration_s=5400, pieces=((1, 2),))
    return pl.PlannedPlate(
        option=option,
        printer_id=2,
        start=NOW + timedelta(hours=1),
        end=NOW + timedelta(hours=2, minutes=30),
        ready=NOW + timedelta(hours=2, minutes=30),
        pinned=False,
    )


def test_the_trace_says_a_job_went_first_for_a_priority_order(recording):
    item = SimpleNamespace(id=31, created_at=NOW, library_file_id=4)

    decision_trace.planner_job(item, _planned(), "planned", "12:box.3mf", 5, priority_orders=[8, 3])

    (job,) = recording._buffer
    assert job.code == "priority_order"
    assert job.facts["priority_orders"] == [3, 8]
    assert "priority order(s) #3, #8" in job.summary
    # Why its printer is still said on the printer.
    (candidate,) = job.candidates.values()
    assert candidate["code"] == "first_free"


def test_the_trace_of_a_job_of_no_priority_order_is_as_before(recording):
    item = SimpleNamespace(id=31, created_at=NOW, library_file_id=4)

    decision_trace.planner_job(item, _planned(), "planned", "12:box.3mf", 5, priority_orders=[])

    (job,) = recording._buffer
    assert job.code == "first_free"
    assert job.facts.get("priority_orders") is None
    assert "priority" not in job.summary
