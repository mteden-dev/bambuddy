"""Printing for stock, behind every customer's order (fork): services/stock_orders.py, /stock-orders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductJob, StockOrder
from backend.app.models.queue_reservations import QueueReservation
from backend.app.services import products as product_service, stock_orders
from backend.app.services.print_scheduler import scheduler
from backend.tests.integration.test_order_priority_fork import _live, _product

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600


@pytest.fixture(autouse=True)
def _fresh_memory():
    """What the service remembers between passes is about another test's database."""
    stock_orders._settled = None
    stock_orders._broken.clear()


@pytest.fixture
async def farm(async_client: AsyncClient, db_session, printer_factory):
    """Two P1S; a box (one plate each) and a tag."""
    a = await printer_factory(name="P1S-A", model="P1S")
    b = await printer_factory(name="P1S-B", model="P1S")
    box = await _product(async_client, db_session, "Box", 2 * H)
    tag = await _product(async_client, db_session, "Tag", 1 * H)
    return SimpleNamespace(a=a.id, b=b.id, box=box, tag=tag, connected={a.id, b.id})


async def _call(client: AsyncClient, method: str, url: str, connected: set[int], body=None, status: int = 200):
    online, state = _live(connected)
    with online, state:
        response = await client.request(method, f"/api/v1{url}", json=body)
    assert response.status_code == status, response.text
    return response.json()


async def _for_stock(client: AsyncClient, farm, *lines: tuple[int, int], name: str | None = None) -> dict:
    body = {"name": name, "lines": [{"product_id": pid, "quantity": n} for pid, n in lines]}
    return await _call(client, "POST", "/stock-orders", farm.connected, body)


async def _order(client: AsyncClient, farm, product_id: int, quantity: int, days: float | None = None) -> dict:
    due = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days is not None else None
    body = {"quantity": quantity, "due_date": due}
    return await _call(client, "POST", f"/products/{product_id}/orders", farm.connected, body)


async def _top_up(db_session, farm, **kwargs) -> stock_orders.TopUp:
    db_session.expire_all()
    online, state = _live(farm.connected)
    with online, state:
        return await stock_orders.top_up(db_session, **kwargs)


async def _waiting(db_session) -> list[tuple[PrintQueueItem, ProductJob | None]]:
    """The waiting queue jobs in order, each with its product job."""
    db_session.expire_all()
    items = list(
        (
            await db_session.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.status == "pending")
                .order_by(PrintQueueItem.position, PrintQueueItem.id)
            )
        ).scalars()
    )
    jobs = {job.queue_item_id: job for job in (await db_session.execute(select(ProductJob))).scalars()}
    return [(item, jobs.get(item.id)) for item in items]


async def _waiting_ids(db_session) -> list[int]:
    return [item.id for item, _ in await _waiting(db_session)]


def _kinds(waiting) -> list[str]:
    return ["stock" if job is not None and job.stock_order_id is not None else "order" for _, job in waiting]


async def _finish(db_session, item_id: int, status: str = "completed") -> None:
    db_session.expire_all()
    item = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
    if item.printer_id is None:
        item.printer_id = (await db_session.get(QueueReservation, item.id)).printer_id
    item.started_at = item.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    item.status = status
    await db_session.commit()
    await product_service.after_queue_items_changed(db_session, [item_id])
    await db_session.commit()


async def _shelf(client: AsyncClient, farm, product_id: int) -> tuple[int, int]:
    """(pieces in stock, pieces on the shelf) of a one-part product."""
    detail = await _call(client, "GET", f"/products/{product_id}", farm.connected)
    return sum(s["pieces"] for s in detail["stock"]), sum(s["shelf"] for s in detail["stock"])


# --- a few plates at a time ------------------------------------------------------------


async def test_two_hundred_boxes_queue_only_a_few_plates_per_printer(async_client, db_session, farm):
    made = await _for_stock(async_client, farm, (farm.box.id, 150), (farm.tag.id, 50), name="Winter")

    assert (made["quantity"], made["units_ready"], made["status"], made["name"]) == (200, 0, "open", "Winter")
    waiting = await _waiting(db_session)
    assert len(waiting) == 2 * stock_orders.PER_PRINTER
    held = [(await db_session.get(QueueReservation, item.id)).printer_id for item, _ in waiting]
    assert sorted(held) == [farm.a] * 3 + [farm.b] * 3
    # The first product first; the second one's turn comes when it has all its plates.
    assert {job.product_id for _, job in waiting} == {farm.box.id}
    assert [(line["quantity"], line["waiting"]) for line in made["lines"]] == [(150, 6), (50, 0)]


async def test_the_timer_queues_more_once_a_printer_runs_low(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 50))
    assert (await _top_up(db_session, farm, only_when_low=True)).item_ids == []

    on_a = [
        item.id
        for item, _ in await _waiting(db_session)
        if (await db_session.get(QueueReservation, item.id)).printer_id == farm.a
    ]
    await _finish(db_session, on_a[0])
    assert (await _top_up(db_session, farm, only_when_low=True)).item_ids == []  # two still wait there
    await _finish(db_session, on_a[1])
    assert len((await _top_up(db_session, farm, only_when_low=True)).item_ids) == 2
    assert len(await _waiting(db_session)) == 6


async def test_no_more_plates_than_the_order_needs(async_client, db_session, farm):
    made = await _for_stock(async_client, farm, (farm.box.id, 2), (farm.tag.id, 1))
    assert len(await _waiting(db_session)) == 3
    assert [line["waiting"] for line in made["lines"]] == [2, 1]
    assert (await _top_up(db_session, farm)).item_ids == []


# --- behind every customer's order ------------------------------------------------------


async def test_a_customers_order_goes_first_with_or_without_a_ship_date(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 50))
    await _order(async_client, farm, farm.tag.id, 1)
    await _order(async_client, farm, farm.tag.id, 1, days=3)
    assert _kinds(await _waiting(db_session)) == ["order"] * 2 + ["stock"] * 6


async def test_an_order_for_the_same_box_gets_its_own_plate_up_front(async_client, db_session, farm):
    await _order(async_client, farm, farm.tag.id, 2, days=3)
    await _for_stock(async_client, farm, (farm.box.id, 50))
    stock_before = {item.id for item, job in await _waiting(db_session) if job.stock_order_id is not None}

    planned = await _order(async_client, farm, farm.box.id, 1, days=1)

    waiting = await _waiting(db_session)
    assert _kinds(waiting) == ["order"] * 3 + ["stock"] * 6
    # Due tomorrow: before the tags due in three days, on a plate of its own.
    assert waiting[0][1].product_id == farm.box.id
    assert {item.id for item, job in waiting if job.stock_order_id is not None} == stock_before
    # And it is expected as if the stock order were not there: the first plate to print.
    [order] = [o for o in planned["product"]["orders"] if o["status"] == "open"]
    ready = datetime.fromisoformat(order["estimated_ready_at"].replace("Z", "+00:00"))
    assert ready <= datetime.now(timezone.utc) + timedelta(hours=2, minutes=5)


async def test_stock_for_a_box_with_an_urgent_order_does_not_pass_other_customers(async_client, db_session, farm):
    await _order(async_client, farm, farm.box.id, 1, days=1)
    await _order(async_client, farm, farm.tag.id, 2, days=3)
    await _for_stock(async_client, farm, (farm.box.id, 50))
    await _call(async_client, "POST", "/products/replan", farm.connected)
    assert _kinds(await _waiting(db_session)) == ["order"] * 3 + ["stock"] * 6


async def test_a_job_queued_by_hand_goes_before_the_stock_at_the_next_pass(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 50))
    last = max(item.position for item, _ in await _waiting(db_session))
    by_hand = PrintQueueItem(printer_id=farm.a, library_file_id=farm.tag.file, position=last + 1, status="pending")
    db_session.add(by_hand)
    await db_session.commit()
    item_id = by_hand.id

    for_stock = await scheduler._settle_stock_plates(db_session)

    waiting = await _waiting(db_session)
    assert waiting[0][0].id == item_id
    assert {item.id for item, _ in waiting[1:]} == for_stock
    positions = [item.position for item, _ in waiting]
    assert positions == sorted(set(positions))


async def test_the_forecast_has_the_stock_last_too(async_client, db_session, farm):
    from backend.app.services.queue_forecast import load_forecast_inputs

    await _for_stock(async_client, farm, (farm.box.id, 50))
    by_hand = PrintQueueItem(printer_id=farm.a, library_file_id=farm.tag.file, position=99, status="pending")
    db_session.add(by_hand)
    await db_session.commit()
    online, state = _live(farm.connected)
    with online, state:
        inputs = await load_forecast_inputs(db_session)
    assert inputs.pending[0].id == by_hand.id


async def test_a_plate_moved_up_by_hand_keeps_its_place(async_client, db_session, farm):
    await _order(async_client, farm, farm.tag.id, 2, days=3)
    await _for_stock(async_client, farm, (farm.box.id, 50))
    order = [item.id for item, _ in await _waiting(db_session)]
    wanted = [order[4], *order[:4], *order[5:]]
    body = {"items": [{"id": item_id, "position": i + 1} for i, item_id in enumerate(wanted)]}
    await _call(async_client, "POST", "/queue/reorder", farm.connected, body)

    await scheduler._settle_stock_plates(db_session)
    assert [item.id for item, _ in await _waiting(db_session)] == wanted
    # A customer's new plate still goes before the rest of the stock.
    await _order(async_client, farm, farm.tag.id, 1, days=4)
    assert _kinds(await _waiting(db_session)) == ["stock"] + ["order"] * 3 + ["stock"] * 5

    # Dragged back to the end, it goes with the others again.
    order = [item.id for item, _ in await _waiting(db_session)]
    body = {"items": [{"id": item_id, "position": i + 1} for i, item_id in enumerate([*order[1:], order[0]])]}
    await _call(async_client, "POST", "/queue/reorder", farm.connected, body)
    db_session.expire_all()
    moved = (await db_session.execute(select(ProductJob.stock_moved_up))).scalars().all()
    assert not any(moved)


# --- on the shelf, not for orders ---------------------------------------------------------


async def test_what_it_prints_goes_on_the_shelf_and_to_no_order(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 5))
    first, *_ = await _waiting(db_session)
    await _order(async_client, farm, farm.box.id, 1, days=1)
    await _finish(db_session, first[0].id)

    assert await _shelf(async_client, farm, farm.box.id) == (1, 1)
    detail = await _call(async_client, "GET", f"/products/{farm.box.id}", farm.connected)
    [order] = detail["orders"]
    assert (order["status"], order["units_ready"]) == ("open", 0)
    # Its own plate still waits for it after another plan.
    await _call(async_client, "POST", "/products/replan", farm.connected)
    assert _kinds(await _waiting(db_session))[0] == "order"
    [listed] = await _call(async_client, "GET", "/stock-orders", farm.connected)
    assert listed["units_ready"] == 1


async def test_printed_in_full_it_closes_and_the_boxes_stay(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 2))
    for item_id in await _waiting_ids(db_session):
        await _finish(db_session, item_id)
    done = await _top_up(db_session, farm)

    assert len(done.closed) == 1
    assert await _call(async_client, "GET", "/stock-orders", farm.connected) == []
    [closed] = await _call(async_client, "GET", "/stock-orders?state=closed", farm.connected)
    assert (closed["status"], closed["units_ready"]) == ("done", 2)
    assert await _shelf(async_client, farm, farm.box.id) == (2, 2)
    # A new order does not take them by itself: it prints its own.
    await _order(async_client, farm, farm.box.id, 1)
    assert _kinds(await _waiting(db_session)) == ["order"]
    assert await _shelf(async_client, farm, farm.box.id) == (2, 2)


async def test_marked_as_had_a_box_from_the_shelf_goes_to_the_order(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 2))
    for item_id in await _waiting_ids(db_session):
        await _finish(db_session, item_id)
    await _order(async_client, farm, farm.box.id, 1)
    product = await product_service.load_product(db_session, farm.box.id)
    part_id = product.parts[0].id

    assert await product_service.take_from_shelf(db_session, product, part_id, 1, base_order_id=77, note=None) == 1
    await db_session.commit()
    await _call(async_client, "POST", "/products/replan", farm.connected)

    # The order is done with it and prints nothing; the other box stays on the shelf.
    detail = await _call(async_client, "GET", f"/products/{farm.box.id}", farm.connected)
    assert [order["status"] for order in detail["orders"]] == ["done"]
    assert await _waiting(db_session) == []
    assert await _shelf(async_client, farm, farm.box.id) == (1, 1)


async def test_a_bad_piece_opens_it_again_and_leaves_the_shelf(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 1))
    [(item, job)] = await _waiting(db_session)
    job_id, part_id = job.id, int(next(iter(job.pieces)))
    await _finish(db_session, item.id)
    await _top_up(db_session, farm)

    body = {"rejected": [{"part_id": part_id, "pieces": 1}]}
    checked = await _call(async_client, "POST", f"/products/jobs/{job_id}/check", farm.connected, body)
    assert checked["reopened_orders"] == []
    assert await _shelf(async_client, farm, farm.box.id) == (0, 0)
    [listed] = await _call(async_client, "GET", "/stock-orders", farm.connected)
    assert (listed["status"], listed["units_ready"]) == ("open", 0)
    assert len((await _top_up(db_session, farm)).item_ids) == 1


async def test_plates_that_keep_failing_stop_it(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 50), (farm.tag.id, 1))
    for item_id in (await _waiting_ids(db_session))[: stock_orders.FAIL_LIMIT]:
        await _finish(db_session, item_id, "failed")
    added = await _top_up(db_session, farm)

    [listed] = await _call(async_client, "GET", "/stock-orders", farm.connected)
    assert [line["blocked"] for line in listed["lines"]] == ["failing", None]
    # The next product goes on.
    jobs = [job for item, job in await _waiting(db_session) if item.id in added.item_ids]
    assert {job.product_id for job in jobs} == {farm.tag.id}


# --- the user's hand on it ------------------------------------------------------------------


async def test_cancelling_takes_the_waiting_plates_out_and_keeps_the_boxes(async_client, db_session, farm):
    made = await _for_stock(async_client, farm, (farm.box.id, 50))
    first, second, *_ = await _waiting_ids(db_session)
    await _finish(db_session, first)
    printing = await db_session.get(PrintQueueItem, second)
    printing.status, printing.printer_id = "printing", farm.b
    await db_session.commit()

    out = await _call(async_client, "POST", f"/stock-orders/{made['id']}/cancel", farm.connected)
    assert (out["status"], out["units_ready"]) == ("cancelled", 1)
    assert await _waiting(db_session) == []
    assert (await _top_up(db_session, farm)).item_ids == []
    # The one printing finishes on the shelf.
    await _finish(db_session, second)
    assert await _shelf(async_client, farm, farm.box.id) == (2, 2)
    await _call(async_client, "POST", f"/stock-orders/{made['id']}/cancel", farm.connected, status=409)


async def test_changing_it_queues_what_is_still_wanted(async_client, db_session, farm):
    made = await _for_stock(async_client, farm, (farm.box.id, 50))
    body = {
        "name": "Less",
        "lines": [{"product_id": farm.tag.id, "quantity": 4}, {"product_id": farm.box.id, "quantity": 1}],
    }
    out = await _call(async_client, "PUT", f"/stock-orders/{made['id']}", farm.connected, body)

    assert [(line["product_id"], line["quantity"], line["waiting"]) for line in out["lines"]] == [
        (farm.tag.id, 4, 4),
        (farm.box.id, 1, 1),
    ]
    assert len(await _waiting(db_session)) == 5
    body["lines"] = body["lines"][:1]
    out = await _call(async_client, "PUT", f"/stock-orders/{made['id']}", farm.connected, body)
    assert {job.product_id for _, job in await _waiting(db_session)} == {farm.tag.id}


async def test_a_plate_given_to_a_customer_is_printed_again_for_stock(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 2))
    await _order(async_client, farm, farm.box.id, 1)
    waiting = await _waiting(db_session)
    order_id = (await _call(async_client, "GET", "/products/orders", farm.connected))[0]["id"]
    given = waiting[-1][0].id
    await _call(async_client, "PUT", f"/products/queue-items/{given}/order", farm.connected, {"order_id": order_id})

    job = next(job for item, job in await _waiting(db_session) if item.id == given)
    assert (job.stock_order_id, job.for_order_id) == (None, order_id)
    # The order has its plate; the stock order gets another for the one it gave away.
    assert len((await _top_up(db_session, farm)).item_ids) == 1
    assert sorted(_kinds(await _waiting(db_session))) == ["order", "stock", "stock"]


async def test_a_plate_moved_to_another_printer_stays_for_stock(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 1))
    [(item, _)] = await _waiting(db_session)
    other = farm.b if (await db_session.get(QueueReservation, item.id)).printer_id == farm.a else farm.a
    url = f"/products/queue-items/{item.id}/move"
    await _call(async_client, "POST", url, farm.connected, {"printer_id": other})
    [(moved, job)] = await _waiting(db_session)
    assert (moved.printer_id, job.stock_order_id is not None) == (other, True)
    assert (await _top_up(db_session, farm)).item_ids == []


async def test_a_cancelled_plate_is_planned_again_and_cannot_go_to_orders(async_client, db_session, farm):
    await _for_stock(async_client, farm, (farm.box.id, 1))
    [(item, _)] = await _waiting(db_session)
    url = f"/products/queue-items/{item.id}/cancel"
    await _call(async_client, "POST", url, farm.connected, {"then": "stock"}, status=400)
    await _call(async_client, "POST", url, farm.connected, {"then": "replan"})
    assert await _shelf(async_client, farm, farm.box.id) == (0, 0)
    assert len((await _top_up(db_session, farm)).item_ids) == 1


async def test_its_plates_are_labelled_for_stock_and_listed_with_the_product(async_client, db_session, farm):
    made = await _for_stock(async_client, farm, (farm.box.id, 1), name="Winter")
    [(item, _)] = await _waiting(db_session)
    tags = await _call(async_client, "GET", "/products/order-tags", farm.connected)
    entry = tags["items"][str(item.id)]
    assert (entry["orders"], entry["for_stock"]) == ([], True)
    assert (entry["stock_order_id"], entry["stock_name"]) == (made["id"], "Winter")
    detail = await _call(async_client, "GET", f"/products/{farm.box.id}", farm.connected)
    assert [job["stock_order_id"] for job in detail["jobs"]] == [made["id"]]
    await _call(async_client, "DELETE", f"/products/{farm.box.id}", farm.connected, status=409)


async def test_what_cannot_be_printed_is_refused(async_client, db_session, farm):
    bare = await async_client.post("/api/v1/products/", json={"name": "Bare", "parts": [{"name": "Lid"}]})
    line = {"product_id": bare.json()["id"], "quantity": 1}
    refused = await _call(async_client, "POST", "/stock-orders", farm.connected, {"lines": [line]}, status=400)
    assert "Bare" in refused["detail"]
    twice = [{"product_id": farm.box.id, "quantity": 1}] * 2
    await _call(async_client, "POST", "/stock-orders", farm.connected, {"lines": twice}, status=422)
    await _call(async_client, "POST", "/stock-orders", farm.connected, {"lines": []}, status=422)
    assert (await db_session.execute(select(StockOrder))).scalars().all() == []


# --- sets ---------------------------------------------------------------------------------


async def test_a_lid_and_its_base_are_printed_on_one_printer(async_client: AsyncClient, db_session, farm):
    """Matched parts pair per printer over the top-ups: nothing is printed beyond the boxes wanted."""
    files = []
    for name, seconds in (("Lid", H), ("Base", 2 * H)):
        f = LibraryFile(
            filename=f"{name}.gcode.3mf",
            file_path=f"/test/{name}.gcode.3mf",
            file_size=100,
            file_type="3mf",
            file_metadata={"sliced_for_model": "P1S", "print_time_seconds": seconds, "printable_objects": {"1": name}},
        )
        db_session.add(f)
        await db_session.commit()
        files.append(f.id)
    body = {
        "name": "Ammo box",
        "parts": [{"name": "Lid", "matched": True}, {"name": "Base", "matched": True}],
        "plates": [{"library_file_id": f, "pieces": [{"part": i, "pieces": 1}]} for i, f in enumerate(files)],
    }
    product = (await async_client.post("/api/v1/products/", json=body)).json()
    await _for_stock(async_client, farm, (product["id"], 5))
    for _ in range(12):
        waiting = await _waiting(db_session)
        if not waiting:
            break
        assert all(item.printer_id in farm.connected for item, _ in waiting)
        await _finish(db_session, waiting[0][0].id)
        await _top_up(db_session, farm)

    [closed] = await _call(async_client, "GET", "/stock-orders?state=closed", farm.connected)
    assert (closed["status"], closed["units_ready"]) == ("done", 5)
    printed = (await db_session.execute(select(ProductJob).where(ProductJob.status == "done"))).scalars().all()
    assert len(printed) == 10
