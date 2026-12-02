"""Priority orders go to the front of the print queue, Base and hand-entered alike (fork).

See services/products.py ("priority orders"), services/base_sync.py and the
``PUT .../priority`` routes. Base's API is faked: no request leaves the test.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductOrder, ProductStockAdjustment
from backend.app.services import base_sync, decision_trace

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600
TAKE = 100001
ALLEGRO, SHOP = 6001, 6002


def _live(connected: set[int]):
    from backend.app.services.printer_manager import printer_manager

    idle = SimpleNamespace(state="IDLE", remaining_time=0, progress=0)
    return (
        patch.object(printer_manager, "is_connected", side_effect=lambda pid: pid in connected),
        patch.object(printer_manager, "get_status", side_effect=lambda pid: idle),
    )


def _base_order(order_id: int, sku: str, *, source: str, source_id: int) -> dict:
    return {
        "order_id": order_id,
        "shop_order_id": order_id - 4000,
        "external_order_id": str(order_id - 1000),
        "order_source": source,
        "order_source_id": source_id,
        "order_status_id": TAKE,
        "date_confirmed": 1795111511,
        "date_add": 1795111451,
        "user_login": f"nick_{order_id}",
        "products": [{"sku": sku, "name": f"Name of {sku}", "quantity": 1, "attributes": "", "price_brutto": 10}],
    }


class FakeBase:
    """getOrders, getOrderTransactionData, getOrderSources and getOrderStatusList, nothing else."""

    def __init__(self):
        self.orders: list[dict] = []
        self.ship_by: dict[int, datetime] = {}

    async def handle(self, method: str, parameters: dict | None = None) -> dict:
        parameters = parameters or {}
        if method == "getOrders":
            return {
                "status": "SUCCESS",
                "orders": [o for o in self.orders if o["order_status_id"] == parameters.get("status_id")],
            }
        if method == "getOrderTransactionData":
            ship_by = self.ship_by.get(parameters["order_id"])
            stamp = str(int(ship_by.replace(tzinfo=timezone.utc).timestamp())) if ship_by else ""
            return {"status": "SUCCESS", "ship_date_from": "", "ship_date_to": stamp}
        if method == "getOrderSources":
            return {"status": "SUCCESS", "sources": {"allegro": {"1111": "Allegro Shop A"}, "shop": {"2222": "Sklep"}}}
        if method == "getOrderStatusList":
            return {"status": "SUCCESS", "statuses": [{"id": TAKE, "name": "Przyjęte do realizacji"}]}
        raise AssertionError(f"the sync must only read, not call {method}")


@pytest.fixture
def fake_base(monkeypatch):
    fake = FakeBase()

    async def call(self, method, parameters=None):
        return await fake.handle(method, parameters)

    monkeypatch.setattr(base_sync.BaseClient, "call", call)
    base_sync.state.last_error = None
    base_sync._ship_checked.clear()
    yield fake


async def _product(client: AsyncClient, db_session, name: str, seconds: int, sku: str | None = None):
    """A product of one part, one piece a plate, sliced for a P1S."""
    f = LibraryFile(
        filename=f"{name}.gcode.3mf",
        file_path=f"/test/{name}.gcode.3mf",
        file_size=100,
        file_type="3mf",
        file_metadata={"sliced_for_model": "P1S", "print_time_seconds": seconds, "printable_objects": {"1": name}},
    )
    db_session.add(f)
    await db_session.commit()
    body = {
        "name": name,
        "parts": [{"name": name}],
        "plates": [{"library_file_id": f.id, "pieces": [{"part": 0, "pieces": 1}]}],
    }
    if sku:
        body["skus"] = [{"sku": sku}]
    response = await client.post("/api/v1/products/", json=body)
    assert response.status_code == 200, response.text
    return SimpleNamespace(id=response.json()["id"], file=f.id)


async def _positions(db_session, library_file_id: int) -> dict[int, int]:
    """Queue job id -> position of a file's waiting jobs."""
    db_session.expire_all()
    rows = await db_session.execute(
        select(PrintQueueItem.id, PrintQueueItem.position).where(
            PrintQueueItem.status == "pending", PrintQueueItem.library_file_id == library_file_id
        )
    )
    return dict(rows.all())


def _ahead(first: dict[int, int], then: dict[int, int]) -> bool:
    return bool(first) and bool(then) and max(first.values()) < min(then.values())


@pytest.fixture
async def farm(async_client: AsyncClient, db_session, printer_factory, fake_base):
    """One P1S; a crate sold on Allegro (due tomorrow) and a tag sold in the shop (no due date)."""
    printer = await printer_factory(name="P1S-A", model="P1S")
    crate = await _product(async_client, db_session, "Crate", 2 * H, "SKU-CRATE")
    tag = await _product(async_client, db_session, "Tag", 1 * H, "SKU-TAG")
    response = await async_client.put(
        "/api/v1/base-sync/settings",
        json={"api_token": "secret-token", "status_ids": [TAKE], "enabled": True, "clear_since": True},
    )
    assert response.status_code == 200, response.text
    fake_base.orders = [
        _base_order(ALLEGRO, "SKU-CRATE", source="allegro", source_id=1111),
        _base_order(SHOP, "SKU-TAG", source="shop", source_id=2222),
    ]
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None, microsecond=0)
    fake_base.ship_by = {ALLEGRO: tomorrow}
    online, status = _live({printer.id})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/sync")
    assert response.status_code == 200, response.text
    return SimpleNamespace(printer=printer.id, crate=crate, tag=tag, connected={printer.id})


async def _send(client: AsyncClient, method: str, url: str, connected: set[int], body: dict | None = None):
    online, status = _live(connected)
    with online, status:
        response = await client.request(method, url, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _shop_product_orders(db_session) -> list[ProductOrder]:
    db_session.expire_all()
    rows = await db_session.execute(select(ProductOrder).where(ProductOrder.external_ref.like(f"{SHOP}/%")))
    return list(rows.scalars())


async def test_a_waiting_order_keeps_its_priority_and_goes_before_an_earlier_allegro_order(
    async_client: AsyncClient, db_session, farm
):
    await _send(async_client, "POST", f"/api/v1/base-sync/orders/{ALLEGRO}/accept", farm.connected)
    crates = await _positions(db_session, farm.crate.file)
    assert crates

    marked = await _send(
        async_client, "PUT", f"/api/v1/base-sync/orders/{SHOP}/priority", farm.connected, {"priority": True}
    )
    # Remembered on the waiting order: nothing in the queue for it yet.
    assert marked["priority"] is True and marked["state"] == "new"
    assert await _shop_product_orders(db_session) == []
    assert await _positions(db_session, farm.tag.file) == {}

    traced = []
    real = decision_trace.planner_job

    def spy(item, plate, outcome, label, product_id, priority_orders=None, **kwargs):
        traced.append((getattr(item, "id", None), outcome, list(priority_orders or ())))
        return real(item, plate, outcome, label, product_id, priority_orders=priority_orders, **kwargs)

    with patch.object(decision_trace, "planner_job", side_effect=spy):
        sent = await _send(async_client, "POST", f"/api/v1/base-sync/orders/{SHOP}/accept", farm.connected)
    assert sent["priority"] is True
    [po] = await _shop_product_orders(db_session)
    po_id, po_priority = po.id, po.priority
    assert po_priority is True
    tags = await _positions(db_session, farm.tag.file)
    # The shop's tag goes before the Allegro crates due tomorrow.
    assert _ahead(tags, await _positions(db_session, farm.crate.file))
    # And the trace says it went first for the priority order.
    [tag_item] = tags
    assert (tag_item, "planned", [po_id]) in traced

    listed = (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()
    assert [o["order_id"] for o in listed] == [SHOP, ALLEGRO]
    assert [o["priority"] for o in listed] == [True, False]


async def test_an_order_in_production_moves_up_when_marked_and_back_when_not(
    async_client: AsyncClient, db_session, farm
):
    await _send(async_client, "POST", f"/api/v1/base-sync/orders/{ALLEGRO}/accept", farm.connected)
    await _send(async_client, "POST", f"/api/v1/base-sync/orders/{SHOP}/accept", farm.connected)
    before = await _positions(db_session, farm.tag.file)
    # Without priority the shop's tag (no due date) waits behind the crates due tomorrow.
    assert _ahead(await _positions(db_session, farm.crate.file), before)

    marked = await _send(
        async_client, "PUT", f"/api/v1/base-sync/orders/{SHOP}/priority", farm.connected, {"priority": True}
    )
    assert marked["priority"] is True
    assert all(po.priority for po in await _shop_product_orders(db_session))
    tags = await _positions(db_session, farm.tag.file)
    assert _ahead(tags, await _positions(db_session, farm.crate.file))
    # The same queue job, moved up (whatever was changed on it stays).
    assert set(tags) == set(before)

    unmarked = await _send(
        async_client, "PUT", f"/api/v1/base-sync/orders/{SHOP}/priority", farm.connected, {"priority": False}
    )
    assert unmarked["priority"] is False
    assert not any(po.priority for po in await _shop_product_orders(db_session))
    tags = await _positions(db_session, farm.tag.file)
    assert _ahead(await _positions(db_session, farm.crate.file), tags)
    assert set(tags) == set(before)


async def test_priority_can_be_set_as_the_order_is_sent(async_client: AsyncClient, db_session, farm):
    await _send(async_client, "POST", f"/api/v1/base-sync/orders/{ALLEGRO}/accept", farm.connected)
    sent = await _send(
        async_client, "POST", f"/api/v1/base-sync/orders/{SHOP}/accept", farm.connected, {"priority": True}
    )
    assert sent["priority"] is True
    assert _ahead(await _positions(db_session, farm.tag.file), await _positions(db_session, farm.crate.file))


async def test_priority_is_refused_on_a_cancelled_order(async_client: AsyncClient, db_session, farm):
    from backend.app.models.base_sync import BaseOrder

    row = await db_session.get(BaseOrder, SHOP)
    row.state = "cancelled"
    await db_session.commit()
    response = await async_client.put(f"/api/v1/base-sync/orders/{SHOP}/priority", json={"priority": True})
    assert response.status_code == 409


async def _manual(client: AsyncClient, product_id: int, connected: set[int], **body) -> dict:
    return await _send(client, "POST", f"/api/v1/products/{product_id}/orders", connected, {"quantity": 1, **body})


async def test_an_order_entered_by_hand_can_be_priority(async_client: AsyncClient, db_session, printer_factory):
    printer = await printer_factory(name="P1S-A", model="P1S")
    connected = {printer.id}
    crate = await _product(async_client, db_session, "Crate", 2 * H)
    tag = await _product(async_client, db_session, "Tag", 1 * H)
    due = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    await _manual(async_client, crate.id, connected, due_date=due)
    planned = await _manual(async_client, tag.id, connected, priority=True)
    [order] = [o for o in planned["product"]["orders"] if o["status"] == "open"]
    assert order["priority"] is True
    assert _ahead(await _positions(db_session, tag.file), await _positions(db_session, crate.file))

    listed = (await async_client.get("/api/v1/products/orders")).json()
    assert [(o["product_id"], o["priority"]) for o in listed] == [(tag.id, True), (crate.id, False)]

    await _send(async_client, "PUT", f"/api/v1/products/orders/{order['id']}/priority", connected, {"priority": False})
    assert _ahead(await _positions(db_session, crate.file), await _positions(db_session, tag.file))
    listed = (await async_client.get("/api/v1/products/orders")).json()
    assert [(o["product_id"], o["priority"]) for o in listed] == [(crate.id, False), (tag.id, False)]

    await _send(async_client, "PUT", f"/api/v1/products/orders/{order['id']}/priority", connected, {"priority": True})
    assert _ahead(await _positions(db_session, tag.file), await _positions(db_session, crate.file))
    tags = (await async_client.get("/api/v1/products/order-tags")).json()["items"]
    assert any(t["priority"] for entry in tags.values() for t in entry["orders"])


async def test_a_base_orders_product_order_takes_its_priority_from_the_orders_page(
    async_client: AsyncClient, db_session, farm
):
    await _send(async_client, "POST", f"/api/v1/base-sync/orders/{SHOP}/accept", farm.connected)
    [po] = await _shop_product_orders(db_session)
    po_id = po.id
    response = await async_client.put(f"/api/v1/products/orders/{po_id}/priority", json={"priority": True})
    assert response.status_code == 409


async def test_a_priority_order_of_the_same_product_takes_the_stock_first(
    async_client: AsyncClient, db_session, printer_factory
):
    printer = await printer_factory(name="P1S-A", model="P1S")
    connected = {printer.id}
    tag = await _product(async_client, db_session, "Tag", 1 * H)
    due = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    await _manual(async_client, tag.id, connected, due_date=due, notes="allegro")
    await _manual(async_client, tag.id, connected, notes="shop", priority=True)
    detail = (await async_client.get(f"/api/v1/products/{tag.id}")).json()
    part = detail["parts"][0]["id"]
    # A piece that counts for the open orders (printed for them; a correction would lie on the
    # shelf until someone marks it for one): the priority order takes it first.
    db_session.add(ProductStockAdjustment(part_id=part, printer_id=printer.id, delta=1))
    await db_session.commit()
    detail = (await async_client.get(f"/api/v1/products/{tag.id}")).json()
    status = {o["notes"]: o["status"] for o in detail["orders"]}
    assert status == {"shop": "done", "allegro": "open"}
