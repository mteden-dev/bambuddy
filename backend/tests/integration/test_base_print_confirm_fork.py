"""Print on a Base order waits for its confirmation: nothing prints before it, cancel puts all back (fork).

See services/print_confirm.py and services/base_sync.py (``hold``). Base's API
is faked as in test_base_sync_api_fork.py, whose fixtures this reuses.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.base_sync import BaseOrder
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductJob, ProductOrder, ProductStockAdjustment
from backend.app.services import base_sync, print_confirm
from backend.tests.integration.test_base_sync_api_fork import (  # noqa: F401  (fixtures)
    _live,
    _order,
    _send,
    _sync,
    _unsliced_product,
    fake_base,
    shop,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _jobs(db_session) -> list[ProductJob]:
    db_session.expire_all()
    return list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())


async def _pending(db_session) -> list[PrintQueueItem]:
    db_session.expire_all()
    return list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())


async def _product_orders(db_session) -> list[ProductOrder]:
    db_session.expire_all()
    return list((await db_session.execute(select(ProductOrder).order_by(ProductOrder.id))).scalars())


async def _check_queue(printer_id: int) -> AsyncMock:
    """One scheduler pass, the printer idle and connected; returns the dispatch stand-in."""
    from backend.app.core import database
    from backend.app.services.print_scheduler import PrintScheduler

    scheduler = PrintScheduler()
    dispatch = AsyncMock()
    patches = [
        patch("backend.app.services.print_scheduler.async_session", database.async_session),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        patch.object(scheduler, "_dispatch_one", dispatch),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
    return dispatch


async def _hold(client: AsyncClient, order_id: int, printer_id: int, body: dict | None = None) -> dict:
    response = await _send(client, order_id, {**(body or {}), "hold": True}, {printer_id})
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_print_is_planned_but_nothing_prints_until_it_is_confirmed(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(7001, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})

    order = await _hold(async_client, 7001, shop.printer)
    # Listed as it was, with the waiting ones, and saying it waits.
    assert (order["awaiting_confirm"], order["state"]) == (True, "new")
    assert order["confirm_by"].endswith("Z")
    [listed] = (await async_client.get("/api/v1/base-sync/orders", params={"state": "new"})).json()
    assert (listed["order_id"], listed["awaiting_confirm"]) == (7001, True)
    assert (await async_client.get("/api/v1/base-sync/orders", params={"state": "accepted"})).json() == []
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert (counts["new"]["allegro"], counts["accepted"]["allegro"]) == (1, 0)

    # Planned: the dialog has its plates, each taking a preferred printer.
    online, status = _live({shop.printer})
    with online, status:
        plates = (await async_client.get("/api/v1/base-sync/orders/7001/plates")).json()
    assert sorted(p["filename"] for p in plates) == ["base.gcode.3mf", "lid.gcode.3mf"]
    assert all(p["editable"] for p in plates)
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("open", True)
    jobs = await _jobs(db_session)
    assert len(jobs) == 2 and all(job.awaiting_confirm for job in jobs)
    job_id = jobs[0].id
    items = await _pending(db_session)
    assert all(item.manual_start for item in items)
    assert {item.waiting_reason for item in items} == {print_confirm.WAITING_REASON}

    # The scheduler sends none of them, also after Start was pressed in the queue.
    for item in items:
        item.manual_start = False
    await db_session.commit()
    dispatch = await _check_queue(shop.printer)
    dispatch.assert_not_awaited()
    items = await _pending(db_session)
    assert {item.waiting_reason for item in items} == {print_confirm.WAITING_REASON}
    # Start pressed is undone: shown held, not as the job a printer takes next.
    assert all(item.manual_start for item in items)

    # A plan made for anything else (a preference, "Plan again") lets nothing go.
    with online, status:
        response = await async_client.put(f"/api/v1/products/jobs/{job_id}/preference", json={"printer_id": None})
        assert response.status_code == 200, response.text
        response = await async_client.post("/api/v1/products/replan", json={})
        assert response.status_code == 200, response.text
    jobs = await _jobs(db_session)
    assert jobs and all(job.awaiting_confirm for job in jobs)
    assert all(item.manual_start for item in await _pending(db_session))
    (await _check_queue(shop.printer)).assert_not_awaited()

    # Other changes wait for the confirmation.
    response = await _send(async_client, 7001, None, {shop.printer})
    assert response.status_code == 409
    assert response.json()["detail"] == "The order's print waits for confirmation: confirm or cancel it first"

    # Confirmed: in production, and the scheduler takes its plates.
    response = await _send(async_client, 7001, None, {shop.printer}, "confirm")
    assert response.status_code == 200, response.text
    order = response.json()
    assert (order["awaiting_confirm"], order["state"], order["confirm_by"]) == (False, "accepted", None)
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("open", False)
    assert not any(job.awaiting_confirm for job in await _jobs(db_session))
    items = await _pending(db_session)
    assert items and not any(item.manual_start for item in items)
    assert not any(item.waiting_reason == print_confirm.WAITING_REASON for item in items)
    dispatch = await _check_queue(shop.printer)
    dispatch.assert_awaited()
    [listed] = (await async_client.get("/api/v1/base-sync/orders", params={"state": "accepted"})).json()
    assert listed["order_id"] == 7001

    # Nothing waits any more.
    response = await _send(async_client, 7001, None, {shop.printer}, "confirm")
    assert response.status_code == 409


async def test_cancel_puts_the_order_back_as_it_was_with_its_draft(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(7101, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    base = next(p["id"] for p in product["parts"] if p["name"] == "Base")
    draft = {"products": [{"product_id": shop.product_id, "units": 2, "have": [{"part_id": base, "pieces": 1}]}]}
    response = await async_client.post("/api/v1/base-sync/orders/7101/draft", json=draft)
    assert response.status_code == 200, response.text
    before = response.json()["draft"]

    order = await _hold(async_client, 7101, shop.printer)
    assert order["awaiting_confirm"] is True
    # Shown as it was: its draft, not what the Print applied.
    assert order["draft"] == before
    assert sum(a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()) == 1
    assert await _pending(db_session)

    response = await _send(async_client, 7101, None, {shop.printer}, "cancel-print")
    assert response.status_code == 200, response.text
    order = response.json()
    assert (order["state"], order["awaiting_confirm"], order["draft"]) == ("new", False, before)
    assert (order["held"], order["on_hand"]) == ({}, {})
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("cancelled", False)
    assert await _pending(db_session) == []
    db_session.expire_all()
    assert sum(a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()) == 0
    row = await db_session.get(BaseOrder, 7101)
    assert (row.confirm_by, row.unconfirmed, row.draft["on_hand"]) == (None, None, {str(base): 1})

    # Cancelling again changes nothing; printing again works as before.
    response = await _send(async_client, 7101, None, {shop.printer}, "cancel-print")
    assert response.status_code == 200 and response.json()["state"] == "new"
    order = await _hold(async_client, 7101, shop.printer)
    assert order["awaiting_confirm"] is True
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("open", True)


async def test_cancelling_a_line_sent_alone_keeps_the_lines_sent_before(
    async_client: AsyncClient, db_session, shop, fake_base
):
    new_id = await _unsliced_product(async_client, "SKU-NEW")
    fake_base.orders = [_order(7201, [("SKU-BOX-100-B", 1), ("SKU-NEW", 1), ("SKU-NONE", 1)])]
    await _sync(async_client, {shop.printer})
    order = await _hold(async_client, 7201, shop.printer, {"start": ["sku-box-100-b"]})
    response = await _send(async_client, 7201, None, {shop.printer}, "confirm")
    assert response.status_code == 200, response.text
    assert response.json()["partial"] is True
    box_jobs = {job.id for job in await _jobs(db_session)}

    # The next line alone waits for its confirmation; the box goes on printing meanwhile.
    order = await _hold(async_client, 7201, shop.printer, {"start": ["sku-new"]})
    assert (order["awaiting_confirm"], order["state"], order["partial"]) == (True, "accepted", True)
    assert {line["sku"]: line["started"] for line in order["lines"]}["SKU-NEW"] is False
    assert {po.product_id: (po.status, po.awaiting_confirm) for po in await _product_orders(db_session)} == {
        shop.product_id: ("open", False),
        new_id: ("open", True),
    }
    assert not any(job.awaiting_confirm for job in await _jobs(db_session) if job.id in box_jobs)

    response = await _send(async_client, 7201, None, {shop.printer}, "cancel-print")
    assert response.status_code == 200, response.text
    order = response.json()
    assert (order["state"], order["partial"], order["awaiting_confirm"]) == ("accepted", True, False)
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 7201)).started == ["sku-box-100-b"]
    assert {po.product_id: po.status for po in await _product_orders(db_session)} == {
        shop.product_id: "open",
        new_id: "cancelled",
    }


async def test_a_print_nobody_confirms_goes_back_by_itself(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(7301, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _hold(async_client, 7301, shop.printer)
    row = await db_session.get(BaseOrder, 7301)
    assert row.confirm_by - datetime.now(timezone.utc).replace(tzinfo=None) > timedelta(
        minutes=base_sync.CONFIRM_MINUTES - 1
    )

    # Not yet.
    online, status = _live({shop.printer})
    with online, status:
        await base_sync.expire_holds()
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 7301)).confirm_by is not None

    row = await db_session.get(BaseOrder, 7301)
    row.confirm_by = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    await db_session.commit()
    with online, status:
        await base_sync.expire_holds()
    db_session.expire_all()
    row = await db_session.get(BaseOrder, 7301)
    assert (row.state, row.confirm_by, row.unconfirmed) == ("new", None, None)
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("cancelled", False)
    assert await _pending(db_session) == []


async def test_a_print_with_everything_on_hand_has_nothing_to_confirm(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(7401, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    have = [{"part_id": p["id"], "pieces": 1} for p in product["parts"]]
    order = await _hold(
        async_client, 7401, shop.printer, {"products": [{"product_id": shop.product_id, "units": 1, "have": have}]}
    )
    assert (order["awaiting_confirm"], order["state"], order["ready"]) == (False, "accepted", True)
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 7401)).confirm_by is None


async def test_an_order_cancelled_in_base_while_its_print_waits_is_put_back_first(
    async_client: AsyncClient, db_session, shop, fake_base
):
    from backend.tests.integration.test_base_sync_api_fork import CANCELLED

    fake_base.orders = [_order(7501, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _hold(async_client, 7501, shop.printer)
    fake_base.orders = [_order(7501, [("SKU-BOX-100-B", 1)], status=CANCELLED)]
    await _sync(async_client, {shop.printer})
    db_session.expire_all()
    row = await db_session.get(BaseOrder, 7501)
    assert (row.state, row.confirm_by) == ("cancelled", None)
    [po] = await _product_orders(db_session)
    assert (po.status, po.awaiting_confirm) == ("cancelled", False)
    assert await _pending(db_session) == []


async def test_the_dispatch_refuses_a_job_that_waits_and_the_forecast_never_starts_it(
    async_client: AsyncClient, db_session, shop, fake_base
):
    from backend.app.core import database
    from backend.app.services.print_scheduler import PrintScheduler
    from backend.app.services.printer_manager import printer_manager
    from backend.app.services.queue_forecast import build_queue_forecast

    fake_base.orders = [_order(7601, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _hold(async_client, 7601, shop.printer)
    items = await _pending(db_session)
    item_ids = {item.id for item in items}

    # Picked by a pass before the plan made it wait: the dispatch still sends nothing.
    scheduler = PrintScheduler()
    start = AsyncMock()
    with (
        patch("backend.app.services.print_scheduler.async_session", database.async_session),
        patch.object(scheduler, "_claim_for_dispatch", AsyncMock(return_value=True)),
        patch.object(scheduler, "_clear_dispatch_claim", AsyncMock()),
        patch.object(scheduler, "_start_print", start),
    ):
        await scheduler._dispatch_one(items[0].id, shop.printer)  # noqa: SLF001
    start.assert_not_awaited()

    # On the timeline where the plan has it, but never what the printer starts once its plate is cleared.
    online, status = _live({shop.printer})
    with online, status, patch.object(printer_manager, "is_awaiting_plate_clear", return_value=True):
        forecast = await build_queue_forecast(db_session)
    assert item_ids <= {p.item_id for p in forecast.placements}
    assert not any(entry.item_id in item_ids or entry.first_item_id in item_ids for entry in forecast.on_clear)


async def test_cancel_puts_a_marked_piece_from_the_shelf_back_on_the_shelf(
    async_client: AsyncClient, db_session, shop, fake_base
):
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    base = next(p["id"] for p in product["parts"] if p["name"] == "Base")
    # A base corrected into stock on the product: it lies on the shelf.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post(
            f"/api/v1/products/{shop.product_id}/stock", json={"part_id": base, "delta": 1, "note": "found"}
        )
    assert response.status_code == 200, response.text
    fake_base.orders = [_order(7701, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    draft = {"products": [{"product_id": shop.product_id, "units": 1, "have": [{"part_id": base, "pieces": 1}]}]}
    response = await async_client.post("/api/v1/base-sync/orders/7701/draft", json=draft)
    assert response.status_code == 200, response.text

    # The held Print's mark takes the shelf's base; nothing new goes into stock for it.
    order = await _hold(async_client, 7701, shop.printer)
    assert order["awaiting_confirm"] is True
    db_session.expire_all()
    assert sum(a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()) == 1

    # Cancelled: the base lies on the shelf again, still in stock, for the next order.
    response = await _send(async_client, 7701, None, {shop.printer}, "cancel-print")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "new"
    db_session.expire_all()
    assert sum(a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()) == 1
    online, status = _live({shop.printer})
    with online, status:
        detail = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    stock = [(s["part_id"], s["pieces"], s["shelf"]) for s in detail["stock"] if s["pieces"]]
    assert stock == [(base, 1, 1)]
