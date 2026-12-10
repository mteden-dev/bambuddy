"""Orders from Base become product orders; read-only, no buyer data kept (fork).

See services/base_sync.py. Base's API is faked: no request leaves the test.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.base_sync import BaseOrder
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductJob, ProductOrder, ProductStockAdjustment
from backend.app.services import base_sync

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600
TAKE, CANCELLED = 100001, 100002
# "Ship today" and "ship tomorrow": an automation moves accepted orders there within seconds.
TODAY, TOMORROW = 100011, 100012


def _order(order_id: int, lines: list[tuple[str, int]], status: int = TAKE, confirmed: int = 1795111511) -> dict:
    """A Base order as getOrders sends it, buyer data included (only the name and login may be kept)."""
    return {
        "order_id": order_id,
        "shop_order_id": order_id - 1000,
        "external_order_id": str(order_id - 1000),
        "order_source": "allegro",
        "order_source_id": 1111,
        "order_status_id": status,
        "date_confirmed": confirmed,
        "date_add": confirmed - 60,
        "date_in_status": confirmed + 5,
        "user_login": f"nick_{order_id}",
        "email": "buyer@example.com",
        "phone": "+48000000000",
        "delivery_fullname": "Jan Kowalski",
        "delivery_address": "Ulica 1",
        "invoice_fullname": "Anna Nowak",
        "invoice_nip": "1234567890",
        "products": [
            {"sku": sku, "name": f"Name of {sku}", "quantity": qty, "attributes": "Black", "price_brutto": 10}
            for sku, qty in lines
        ],
    }


def _ts(when: datetime) -> int:
    return int(when.replace(tzinfo=timezone.utc).timestamp())


class FakeBase:
    """Answers getOrders by status, getOrderTransactionData, getOrderSources and getOrderStatusList."""

    def __init__(self):
        self.orders: list[dict] = []
        # order id -> its marketplace ship-by deadline (naive UTC); a shop order has none.
        self.ship_by: dict[int, datetime] = {}
        self.calls: list[tuple[str, dict]] = []

    async def handle(self, method: str, parameters: dict | None = None) -> dict:
        parameters = parameters or {}
        self.calls.append((method, parameters))
        if method == "getOrders":
            found = [o for o in self.orders if o["order_status_id"] == parameters.get("status_id")]
            since = parameters.get("date_confirmed_from")
            if since:
                found = [o for o in found if o["date_confirmed"] >= since]
            return {"status": "SUCCESS", "orders": found}
        if method == "getOrderTransactionData":
            ship_by = self.ship_by.get(parameters["order_id"])
            return {
                "status": "SUCCESS",
                "currency": "PLN",
                "ship_date_from": str(_ts(ship_by) - 86399) if ship_by else "",
                "ship_date_to": str(_ts(ship_by)) if ship_by else "",
            }
        if method == "getOrderSources":
            return {"status": "SUCCESS", "sources": {"allegro": {"1111": "Allegro Shop A"}, "shop": {"2222": "Sklep"}}}
        if method == "getOrderStatusList":
            return {
                "status": "SUCCESS",
                "statuses": [{"id": TAKE, "name": "Przyjęte do realizacji"}, {"id": CANCELLED, "name": "Anulowane"}],
            }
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


def _live(connected: set[int]):
    from backend.app.services.printer_manager import printer_manager

    idle = SimpleNamespace(state="IDLE", remaining_time=0, progress=0)
    return (
        patch.object(printer_manager, "is_connected", side_effect=lambda pid: pid in connected),
        patch.object(printer_manager, "get_status", side_effect=lambda pid: idle),
    )


@pytest.fixture
async def shop(async_client: AsyncClient, db_session, printer_factory, fake_base):
    """A P1S, a box (lid + base, matched) with SKU SKU-BOX-100-B, and the sync set up."""
    printer = await printer_factory(name="P1S-A", model="P1S")
    files = []
    for name in ("lid", "base"):
        f = LibraryFile(
            filename=f"{name}.gcode.3mf",
            file_path=f"/test/{name}.gcode.3mf",
            file_size=1,
            file_type="3mf",
            file_metadata={"sliced_for_model": "P1S", "print_time_seconds": 2 * H, "printable_objects": {"1": name}},
        )
        db_session.add(f)
        await db_session.commit()
        files.append(f.id)
    response = await async_client.post(
        "/api/v1/products/",
        json={
            "name": "9mm 100 Black",
            "parts": [{"name": "Lid", "matched": True}, {"name": "Base", "matched": True}],
            "plates": [
                {"library_file_id": files[0], "pieces": [{"part_name": "Lid", "pieces": 1}]},
                {"library_file_id": files[1], "pieces": [{"part_name": "Base", "pieces": 1}]},
            ],
            "skus": [{"sku": "SKU-BOX-100-B"}],
        },
    )
    assert response.status_code == 200, response.text
    product = response.json()
    response = await async_client.put(
        "/api/v1/base-sync/settings",
        json={
            "api_token": "secret-token",
            "status_ids": [TAKE],
            "cancel_status_id": CANCELLED,
            "enabled": True,
            "clear_since": True,
        },
    )
    assert response.status_code == 200, response.text
    return SimpleNamespace(product_id=product["id"], printer=printer.id)


async def _sync(client: AsyncClient, connected: set[int]) -> dict:
    online, status = _live(connected)
    with online, status:
        response = await client.post("/api/v1/base-sync/sync")
    assert response.status_code == 200, response.text
    return response.json()


async def _product_orders(db_session) -> list[ProductOrder]:
    db_session.expire_all()
    return list((await db_session.execute(select(ProductOrder).order_by(ProductOrder.id))).scalars())


async def test_the_token_is_write_only(async_client: AsyncClient, shop):
    body = (await async_client.get("/api/v1/base-sync/settings")).json()
    assert body["token_set"] is True
    assert "secret-token" not in str(body)
    assert body["status_ids"] == [TAKE] and body["enabled"] is True


async def test_the_connection_test_lists_statuses_and_sources(async_client: AsyncClient, shop):
    response = await async_client.post("/api/v1/base-sync/test", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert {s["name"] for s in body["statuses"]} == {"Przyjęte do realizacji", "Anulowane"}
    assert {"key": "allegro:1111", "name": "Allegro Shop A"} in body["sources"]


async def test_a_new_order_waits_and_keeps_only_the_buyers_name(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5001, [("SKU-BOX-100-B", 2), ("SKU-STICKER-W", 1)])]
    result = await _sync(async_client, {shop.printer})
    assert (result["seen"], result["new"]) == (1, 1)
    assert await _product_orders(db_session) == []  # waits for someone to send it

    row = await db_session.get(BaseOrder, 5001)
    stored = str({c.name: getattr(row, c.name) for c in BaseOrder.__table__.columns})
    for buyer in ("buyer@example.com", "+48000000000", "Ulica", "1234567890", "Nowak"):
        assert buyer not in stored
    assert row.source_name == "Allegro Shop A" and row.number == "4001"
    # The parcel's recipient, the order's heading on the list; its prints keep the nick.
    assert (row.buyer_name, row.buyer_login) == ("Jan Kowalski", "nick_5001")

    [listed] = (await async_client.get("/api/v1/base-sync/orders")).json()
    assert listed["state"] == "new"
    assert (listed["buyer_name"], listed["buyer_login"], listed["label"]) == ("Jan Kowalski", "nick_5001", "nick_5001")
    assert [(line["sku"], line["mapping"]) for line in listed["lines"]] == [
        ("SKU-BOX-100-B", "product"),
        ("SKU-STICKER-W", "unmapped"),
    ]
    skus = (await async_client.get("/api/v1/base-sync/skus")).json()
    assert skus["unmapped"] == [{"sku": "SKU-STICKER-W", "name": "Name of SKU-STICKER-W", "orders": 1}]


async def test_accepting_an_order_queues_its_prints(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5001, [("SKU-BOX-100-B", 2), ("SKU-STICKER-W", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5001/accept")
    assert response.status_code == 200, response.text
    [po] = await _product_orders(db_session)
    assert (po.product_id, po.quantity, po.external_source, po.external_ref) == (
        shop.product_id,
        2,
        "base",
        "5001/" + str(shop.product_id),
    )
    assert "Base #4001 (Allegro Shop A)" in (po.notes or "")
    items = list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
    assert items  # planned into the queue

    # The stickers are not printed: marking them clears the unmapped list.
    response = await async_client.put("/api/v1/base-sync/skus/SKU-STICKER-W", json={"product_id": None})
    assert response.status_code == 200
    assert (await async_client.get("/api/v1/base-sync/skus")).json()["unmapped"] == []


async def test_an_accepted_order_lists_its_plates_with_the_printers_to_prefer(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5001, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5001/accept")
        assert response.status_code == 200, response.text
        response = await async_client.get("/api/v1/base-sync/orders/5001/plates")
    assert response.status_code == 200, response.text
    plates = response.json()
    assert sorted(p["filename"] for p in plates) == ["base.gcode.3mf", "lid.gcode.3mf"]
    for plate in plates:
        assert plate["status"] == "planned"
        assert plate["printer_id"] == shop.printer and plate["printer_name"] == "P1S-A"
        assert plate["pinned"] is True  # lid and base are matched
        assert plate["editable"] is True
        assert plate["preferred_printer_id"] is None
        assert [p["id"] for p in plate["printers"]] == [shop.printer]
        assert plate["orders"] == ["nick_5001"]
        assert plate["start"].endswith("Z")
    assert {p["pieces"][0]["name"] for p in plates} == {"Lid", "Base"}

    # A waiting order has none yet.
    fake_base.orders.append(_order(5002, [("SKU-BOX-100-B", 1)]))
    await _sync(async_client, {shop.printer})
    response = await async_client.get("/api/v1/base-sync/orders/5002/plates")
    assert response.status_code == 200 and response.json() == []
    assert (await async_client.get("/api/v1/base-sync/orders/999/plates")).status_code == 404


async def test_auto_accepted_orders_follow_their_lines_and_cancellations(
    async_client: AsyncClient, db_session, shop, fake_base
):
    await async_client.put("/api/v1/base-sync/settings", json={"auto_accept": True})
    fake_base.orders = [_order(5002, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    [po] = await _product_orders(db_session)
    assert (po.quantity, po.status) == (1, "open")

    # The buyer adds one more in Base: the product order follows.
    fake_base.orders = [_order(5002, [("SKU-BOX-100-B", 3)])]
    result = await _sync(async_client, {shop.printer})
    assert result["updated"] == 1
    [po] = await _product_orders(db_session)
    assert po.quantity == 3

    # Cancelled in Base: the product order is cancelled too.
    fake_base.orders = [_order(5002, [("SKU-BOX-100-B", 3)], status=CANCELLED)]
    result = await _sync(async_client, {shop.printer})
    assert result["cancelled"] == 1
    [po] = await _product_orders(db_session)
    assert po.status == "cancelled"
    assert all(method.startswith("get") for method, _ in fake_base.calls)


async def test_mapping_a_sku_later_adds_its_product_order(async_client: AsyncClient, db_session, shop, fake_base):
    await async_client.put("/api/v1/base-sync/settings", json={"auto_accept": True})
    fake_base.orders = [_order(5003, [("SKU-BOX-100-G", 1)])]
    await _sync(async_client, {shop.printer})
    assert await _product_orders(db_session) == []
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.put(
            "/api/v1/base-sync/skus/SKU-BOX-100-G", json={"product_id": shop.product_id, "units": 2}
        )
    assert response.status_code == 200, response.text
    [po] = await _product_orders(db_session)
    assert po.quantity == 2


async def test_skipping_an_order_cancels_its_open_product_orders(
    async_client: AsyncClient, db_session, shop, fake_base
):
    await async_client.put("/api/v1/base-sync/settings", json={"auto_accept": True})
    fake_base.orders = [_order(5004, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5004/skip")
    assert response.json()["state"] == "skipped"
    [po] = await _product_orders(db_session)
    assert po.status == "cancelled"


async def test_only_chosen_sources_are_taken(async_client: AsyncClient, db_session, shop, fake_base):
    await async_client.put("/api/v1/base-sync/settings", json={"sources": ["shop:2222"]})
    fake_base.orders = [_order(5005, [("SKU-BOX-100-B", 1)])]
    result = await _sync(async_client, {shop.printer})
    assert result["seen"] == 0
    assert await db_session.get(BaseOrder, 5005) is None


async def test_a_sku_belongs_to_one_product(async_client: AsyncClient, shop):
    response = await async_client.post(
        "/api/v1/products/",
        json={"name": "Other", "parts": [{"name": "Lid"}], "skus": [{"sku": "sku-box-100-b"}]},
    )
    assert response.status_code == 409


async def test_a_base_error_is_reported(async_client: AsyncClient, shop, monkeypatch):
    async def refuse(self, method, parameters=None):
        raise base_sync.BaseApiError("ERROR_BAD_TOKEN: Invalid user token")

    monkeypatch.setattr(base_sync.BaseClient, "call", refuse)
    response = await async_client.post("/api/v1/base-sync/sync")
    assert response.status_code == 502
    assert (await async_client.get("/api/v1/base-sync/settings")).json()["last_error"].startswith("ERROR_BAD_TOKEN")


async def test_parse_order_keeps_the_buyers_name_and_drops_the_rest():
    data = base_sync.parse_order(_order(6000, [("X", 1), ("Y", 0)]))
    assert data is not None
    assert [line.sku for line in data.lines] == ["X"]
    assert data.buyer_name == "Jan Kowalski"
    assert not any(hasattr(data, field) for field in ("email", "phone", "delivery_fullname", "delivery_address"))


@pytest.mark.parametrize(
    ("fields", "name"),
    [
        ({"delivery_fullname": "  Jan   Kowalski ", "invoice_fullname": "Anna Nowak"}, "Jan Kowalski"),
        ({"delivery_fullname": "", "invoice_fullname": "Anna Nowak"}, "Anna Nowak"),
        ({"delivery_fullname": "", "invoice_fullname": "", "delivery_company": "Firma Sp. z o.o."}, "Firma Sp. z o.o."),
        ({"delivery_fullname": "", "invoice_fullname": None}, None),
        ({"delivery_fullname": "x" * 150}, "x" * 100),
    ],
)
async def test_the_buyers_name_is_the_recipient_else_the_invoice_else_the_company(fields, name):
    raw = {key: value for key, value in _order(6001, [("X", 1)]).items() if key not in ("invoice_fullname",)}
    assert base_sync.parse_order({**raw, **fields}).buyer_name == name


async def test_setting_up_takes_orders_from_now_on(async_client: AsyncClient, db_session, printer_factory, fake_base):
    response = await async_client.put("/api/v1/base-sync/settings", json={"api_token": "t", "status_ids": [TAKE]})
    since = response.json()["since"]
    assert since is not None
    when = datetime.fromisoformat(since.replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - when).total_seconds()) < 60

    now = int(datetime.now(timezone.utc).timestamp())
    fake_base.orders = [
        _order(7001, [("SKU-BOX-100-B", 1)], confirmed=now - 86400),  # before the sync was set up
        _order(7002, [("SKU-BOX-100-B", 1)], confirmed=now + 60),
    ]
    result = await _sync(async_client, set())
    assert result["seen"] == 1
    assert await db_session.get(BaseOrder, 7001) is None
    assert await db_session.get(BaseOrder, 7002) is not None
    # Base was asked from that moment on.
    [(_, parameters)] = [c for c in fake_base.calls if c[0] == "getOrders"]
    assert parameters["date_confirmed_from"] == int(when.timestamp())


async def test_a_date_can_be_set_or_cleared(async_client: AsyncClient, shop):
    response = await async_client.put("/api/v1/base-sync/settings", json={"since": "2026-11-01T00:00:00Z"})
    assert response.json()["since"] == "2026-11-01T00:00:00Z"
    response = await async_client.put("/api/v1/base-sync/settings", json={"clear_since": True})
    assert response.json()["since"] is None
    # Changing other settings leaves it alone.
    await async_client.put("/api/v1/base-sync/settings", json={"since": "2026-11-01T00:00:00Z"})
    response = await async_client.put("/api/v1/base-sync/settings", json={"poll_minutes": 10})
    assert response.json()["since"] == "2026-11-01T00:00:00Z"


async def test_orders_are_taken_from_every_chosen_status_and_due_when_they_must_ship(
    async_client: AsyncClient, db_session, shop, fake_base
):
    await async_client.put(
        "/api/v1/base-sync/settings", json={"status_ids": [TAKE, TODAY, TOMORROW], "auto_accept": True}
    )
    wednesday, thursday = datetime(2026, 11, 25, 22, 59, 59), datetime(2026, 11, 26, 22, 59, 59)
    fake_base.orders = [
        _order(5101, [("SKU-BOX-100-B", 1)], status=TODAY),
        _order(5102, [("SKU-BOX-100-B", 1)], status=TOMORROW),
        _order(5104, [("SKU-BOX-100-B", 1)], status=TAKE),  # a shop order: no ship-by date
    ]
    fake_base.ship_by = {5101: wednesday, 5102: thursday}
    result = await _sync(async_client, {shop.printer})
    assert (result["seen"], result["new"]) == (3, 3)
    assert sorted(p["status_id"] for m, p in fake_base.calls if m == "getOrders") == [TAKE, TODAY, TOMORROW]

    due = {po.external_ref.split("/")[0]: po.due_date for po in await _product_orders(db_session)}
    assert due == {"5101": wednesday, "5102": thursday, "5104": None}
    listed = {o["order_id"]: o["ship_by"] for o in (await async_client.get("/api/v1/base-sync/orders")).json()}
    assert listed[5101] == "2026-11-25T22:59:59Z" and listed[5104] is None

    # Each order's transaction is read once, also the one that has no date.
    await _sync(async_client, {shop.printer})
    asked = [p["order_id"] for m, p in fake_base.calls if m == "getOrderTransactionData"]
    assert sorted(asked) == [5101, 5102, 5104]

    # Working days after confirmation for orders without a ship-by date; the others keep theirs.
    online, status = _live({shop.printer})
    with online, status:
        await async_client.put("/api/v1/base-sync/settings", json={"handling_days": 2})
    due = {po.external_ref.split("/")[0]: po.due_date for po in await _product_orders(db_session)}
    assert due["5101"] == wednesday
    assert due["5104"] is not None and due["5104"] > datetime.fromtimestamp(1795111511, tz=timezone.utc).replace(
        tzinfo=None
    )


async def test_ship_dates_are_read_a_few_a_pass(async_client: AsyncClient, db_session, shop, fake_base, monkeypatch):
    monkeypatch.setattr(base_sync, "SHIP_DATE_READS", 1)
    await async_client.put("/api/v1/base-sync/settings", json={"status_ids": [TODAY], "auto_accept": True})
    fake_base.orders = [
        _order(5401, [("SKU-BOX-100-B", 1)], status=TODAY, confirmed=1795111511),
        _order(5402, [("SKU-BOX-100-B", 1)], status=TODAY, confirmed=1795111600),
    ]
    fake_base.ship_by = {5401: datetime(2026, 11, 25, 22, 59, 59), 5402: datetime(2026, 11, 26, 22, 59, 59)}
    await _sync(async_client, {shop.printer})
    due = {po.external_ref.split("/")[0]: po.due_date for po in await _product_orders(db_session)}
    assert due == {"5401": datetime(2026, 11, 25, 22, 59, 59), "5402": None}  # the oldest first
    await _sync(async_client, {shop.printer})
    due = {po.external_ref.split("/")[0]: po.due_date for po in await _product_orders(db_session)}
    assert due["5402"] == datetime(2026, 11, 26, 22, 59, 59)


async def test_a_due_date_set_by_hand_stays(async_client: AsyncClient, db_session, shop, fake_base):
    await async_client.put("/api/v1/base-sync/settings", json={"status_ids": [TOMORROW], "auto_accept": True})
    fake_base.orders = [_order(5201, [("SKU-BOX-100-B", 1)], status=TOMORROW)]
    fake_base.ship_by = {5201: datetime(2026, 11, 26, 22, 59, 59)}
    await _sync(async_client, {shop.printer})
    [po] = await _product_orders(db_session)
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.patch(
            f"/api/v1/products/orders/{po.id}", json={"due_date": "2026-12-10T12:00:00Z"}
        )
    assert response.status_code == 200, response.text
    # Base moves it from "tomorrow" to "today" in the morning: the date set by hand stays.
    fake_base.orders = [_order(5201, [("SKU-BOX-100-B", 1)], status=TODAY)]
    await async_client.put("/api/v1/base-sync/settings", json={"status_ids": [TODAY, TOMORROW]})
    await _sync(async_client, {shop.printer})
    [po] = await _product_orders(db_session)
    assert po.due_date == datetime(2026, 12, 10, 12, 0)


async def test_a_setting_stored_with_one_status_reads_as_a_list():
    assert base_sync.parse_config(f'{{"status_id": {TAKE}}}').status_ids == [TAKE]
    assert base_sync.parse_config('{"status_ids": [1, "2", 1, null]}').status_ids == [1, 2]


async def test_an_order_is_sent_line_by_line_with_parts_on_hand(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5501, [("SKU-BOX-100-B", 3)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    parts = {p["name"]: p["id"] for p in product["parts"]}

    # Two of the three boxes are printed, and a lid for one of them is on the shelf.
    choice = {"product_id": shop.product_id, "units": 2, "have": [{"part_id": parts["Lid"], "pieces": 1}]}
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5501/accept", json={"products": [choice]})
    assert response.status_code == 200, response.text
    assert response.json()["held"] == {str(shop.product_id): 1}
    [po] = await _product_orders(db_session)
    assert (po.quantity, po.status) == (2, "open")
    [adjustment] = list((await db_session.execute(select(ProductStockAdjustment))).scalars())
    assert (adjustment.part_id, adjustment.printer_id, adjustment.delta) == (parts["Lid"], None, 1)
    assert "Base #4501" in adjustment.note
    planned = list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())
    printed: dict[int, int] = {}
    for job in planned:
        for part_id, n in job.pieces.items():
            printed[int(part_id)] = printed.get(int(part_id), 0) + n
    # The lid on hand goes with a base from any printer: one lid and two bases to print.
    assert printed == {parts["Lid"]: 1, parts["Base"]: 2}

    # Changing it with the same lid on hand puts nothing in twice; none on hand takes it out.
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5501/accept", json={"products": [choice]})
    assert response.json()["on_hand"] == {str(parts["Lid"]): 1}
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    assert sum(deltas) == 1
    with online, status:
        await async_client.post(
            "/api/v1/base-sync/orders/5501/accept",
            json={"products": [{**choice, "have": []}]},
        )
    db_session.expire_all()
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    assert sum(deltas) == 0
    with online, status:
        await async_client.post("/api/v1/base-sync/orders/5501/accept", json={"products": [choice]})

    # The buyer adds a box in Base: the one held back stays held back.
    fake_base.orders = [_order(5501, [("SKU-BOX-100-B", 4)])]
    await _sync(async_client, {shop.printer})
    [po] = await _product_orders(db_session)
    assert po.quantity == 3

    # Nothing printed for the order after all: its product order is cancelled.
    with online, status:
        response = await async_client.post(
            "/api/v1/base-sync/orders/5501/accept", json={"products": [{"product_id": shop.product_id, "units": 0}]}
        )
    assert response.status_code == 200, response.text
    [po] = await _product_orders(db_session)
    assert po.status == "cancelled"

    response = await async_client.post(
        "/api/v1/base-sync/orders/5501/accept",
        json={"products": [{"product_id": shop.product_id, "units": 1, "have": [{"part_id": 999999, "pieces": 1}]}]},
    )
    assert response.status_code == 400


async def test_sending_an_order_can_be_taken_back(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5601, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    lid = next(p["id"] for p in product["parts"] if p["name"] == "Lid")
    online, status = _live({shop.printer})
    with online, status:
        await async_client.post(
            "/api/v1/base-sync/orders/5601/accept",
            json={"products": [{"product_id": shop.product_id, "units": 1, "have": [{"part_id": lid, "pieces": 1}]}]},
        )
        response = await async_client.post("/api/v1/base-sync/orders/5601/reset")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["held"], body["on_hand"]) == ("new", {}, {})
    [po] = await _product_orders(db_session)
    assert po.status == "cancelled"
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    assert sum(deltas) == 0


def _shop_order(order_id: int, confirmed: int) -> dict:
    order = _order(order_id, [("SKU-BOX-100-B", 1)], confirmed=confirmed)
    return {**order, "order_source": "shop", "order_source_id": 2222, "shop_order_id": order_id - 4000}


async def test_waiting_orders_come_in_the_order_they_are_made(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [
        _order(5701, [("SKU-BOX-100-B", 1)], confirmed=1795111511),
        _order(5702, [("SKU-BOX-100-B", 1)], confirmed=1795111600),
        _shop_order(5704, confirmed=1795111800),  # shop orders: no ship-by date
        _shop_order(5703, confirmed=1795111700),
    ]
    fake_base.ship_by = {5701: datetime(2026, 11, 27, 22, 59, 59), 5702: datetime(2026, 11, 25, 22, 59, 59)}
    await _sync(async_client, {shop.printer})
    listed = (await async_client.get("/api/v1/base-sync/orders?state=new")).json()
    # Allegro by ship-by date, then the shop's oldest first.
    assert [o["order_id"] for o in listed] == [5702, 5701, 5703, 5704]
    # Allegro orders are labelled with the buyer's nick, the shop's with their number.
    assert {o["order_id"]: o["label"] for o in listed} == {
        5701: "nick_5701",
        5702: "nick_5702",
        5703: "#1703",
        5704: "#1704",
    }
    allegro = (await async_client.get("/api/v1/base-sync/orders?state=new&source=allegro")).json()
    assert [o["order_id"] for o in allegro] == [5702, 5701]
    shop_only = (await async_client.get("/api/v1/base-sync/orders?state=new&source=shop")).json()
    assert [o["order_id"] for o in shop_only] == [5703, 5704]


async def test_a_waiting_order_keeps_a_draft_until_it_is_sent(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5801, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    base = next(p["id"] for p in product["parts"] if p["name"] == "Base")

    # "I have a base already": saved on the waiting order, nothing in stock or the queue yet.
    response = await async_client.post(
        "/api/v1/base-sync/orders/5801/draft",
        json={"products": [{"product_id": shop.product_id, "units": 2, "have": [{"part_id": base, "pieces": 1}]}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["draft"]) == (
        "new",
        {"held": {}, "on_hand": {str(base): 1}, "lines": {}, "nothing_to_print": False},
    )
    assert list((await db_session.execute(select(ProductStockAdjustment))).scalars()) == []
    assert await _product_orders(db_session) == []

    # Sent as it stands: the draft is applied (the base goes into stock) and cleared.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5801/accept")
    body = response.json()
    assert (body["state"], body["draft"], body["on_hand"]) == ("accepted", None, {str(base): 1})
    [po] = await _product_orders(db_session)
    assert po.quantity == 2
    # In production it shows how far its parts are, the base on hand counted.
    [progress] = body["progress"]
    parts = {p["name"]: p for p in progress["parts"]}
    assert (parts["Base"]["ready"], parts["Base"]["needed"], parts["Base"]["on_hand"]) == (1, 2, 1)
    assert parts["Lid"]["ready"] == 0
    assert body["source_kind"] == "allegro"

    # An accepted order keeps no draft.
    response = await async_client.post(
        "/api/v1/base-sync/orders/5801/draft", json={"products": [{"product_id": shop.product_id, "units": 1}]}
    )
    assert response.status_code == 409


async def test_an_order_held_back_in_full_is_ready_to_pack(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5811, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})

    # "Print 0 of 1": the draft leaves nothing to print.
    response = await async_client.post(
        "/api/v1/base-sync/orders/5811/draft", json={"products": [{"product_id": shop.product_id, "units": 0}]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["nothing_to_print"] is True

    # Sent, it has no product order and can be packed at once.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5811/accept")
    body = response.json()
    assert (body["state"], body["held"], body["ready"]) == ("accepted", {str(shop.product_id): 1}, True)
    assert await _product_orders(db_session) == []

    # Ready orders are listed apart from the ones in production.
    ready = (await async_client.get("/api/v1/base-sync/orders?state=ready")).json()
    in_production = (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()
    assert ([o["order_id"] for o in ready], in_production) == ([5811], [])
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert (counts["ready"], counts["accepted"]) == ({"allegro": 1, "shop": 0}, {"allegro": 0, "shop": 0})


async def test_an_order_with_every_part_on_hand_is_ready_to_pack(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5812, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    parts = {p["name"]: p["id"] for p in product["parts"]}

    # One part on the shelf still leaves the other to print.
    response = await async_client.post(
        "/api/v1/base-sync/orders/5812/draft",
        json={
            "products": [{"product_id": shop.product_id, "units": 2, "have": [{"part_id": parts["Lid"], "pieces": 2}]}]
        },
    )
    assert response.json()["draft"]["nothing_to_print"] is False

    # Both on the shelf: nothing to print.
    have = [{"part_id": part_id, "pieces": 2} for part_id in parts.values()]
    response = await async_client.post(
        "/api/v1/base-sync/orders/5812/draft",
        json={"products": [{"product_id": shop.product_id, "units": 2, "have": have}]},
    )
    assert response.json()["draft"]["nothing_to_print"] is True

    # Sent, its product order is done from those pieces: it can be packed.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5812/accept")
    body = response.json()
    assert (body["state"], body["ready"]) == ("accepted", True)
    [po] = await _product_orders(db_session)
    assert po.status == "done"


async def test_an_order_still_printing_stays_in_production(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5813, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        await async_client.post("/api/v1/base-sync/orders/5813/accept")
    in_production = (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()
    assert [(o["order_id"], o["ready"]) for o in in_production] == [(5813, False)]
    assert (await async_client.get("/api/v1/base-sync/orders?state=ready")).json() == []
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert (counts["accepted"]["allegro"], counts["ready"]["allegro"]) == (1, 0)


async def _have(client: AsyncClient, order_id: int, have: dict[str, int], connected: set[int] | None = None):
    """Send an order, or change one in production, saying how much of its lines someone has."""
    online, status = _live(connected or set())
    with online, status:
        response = await client.post(
            f"/api/v1/base-sync/orders/{order_id}/accept",
            json={"lines": [{"key": key, "have": n} for key, n in have.items()]},
        )
    assert response.status_code == 200, response.text
    return response.json()


async def _draft_lines(client: AsyncClient, order_id: int, have: dict[str, int]):
    response = await client.post(
        f"/api/v1/base-sync/orders/{order_id}/draft",
        json={"lines": [{"key": key, "have": n} for key, n in have.items()]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_line_with_no_product_is_ready_once_all_of_it_is_had(
    async_client: AsyncClient, db_session, shop, fake_base
):
    # Made by hand: in no product yet.
    fake_base.orders = [_order(5821, [("SKU-HANDMADE", 2)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        body = (await async_client.post("/api/v1/base-sync/orders/5821/accept")).json()
    # Sent, it is in production, not ready: nobody said they have it.
    assert (body["state"], body["ready"]) == ("accepted", False)
    assert [(line["key"], line["have"]) for line in body["lines"]] == [("sku-handmade", 0)]
    assert [o["order_id"] for o in (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()] == [5821]

    # One of two made: still waiting.
    body = await _have(async_client, 5821, {"sku-handmade": 1})
    assert (body["lines"][0]["have"], body["ready"]) == (1, False)

    body = await _have(async_client, 5821, {"sku-handmade": 5})  # at most what the line wants
    assert [(line["mapping"], line["have"]) for line in body["lines"]] == [("unmapped", 2)]
    assert body["ready"] is True
    assert [o["order_id"] for o in (await async_client.get("/api/v1/base-sync/orders?state=ready")).json()] == [5821]
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert (counts["ready"]["allegro"], counts["accepted"]["allegro"]) == (1, 0)
    # Had, it asks for no SKU mapping any more; nothing was printed for it.
    assert (await async_client.get("/api/v1/base-sync/skus")).json()["unmapped"] == []
    assert await _product_orders(db_session) == []

    # Taken back: in production again.
    body = await _have(async_client, 5821, {"sku-handmade": 0})
    assert (body["lines"][0]["have"], body["ready"]) == (0, False)


async def test_a_line_with_no_product_keeps_its_order_from_ready(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5822, [("SKU-BOX-100-B", 1), ("SKU-HANDMADE", 1)])]
    await _sync(async_client, {shop.printer})
    # The box from the shelf: the draft holds it back, yet the other line is not had.
    response = await async_client.post(
        "/api/v1/base-sync/orders/5822/draft", json={"products": [{"product_id": shop.product_id, "units": 0}]}
    )
    assert response.json()["draft"]["nothing_to_print"] is False
    # The line is kept in the same draft, next to the product.
    body = await _draft_lines(async_client, 5822, {"sku-handmade": 1})
    assert body["state"] == "new"
    assert body["draft"]["held"] == {str(shop.product_id): 1}
    assert (body["draft"]["lines"], body["draft"]["nothing_to_print"]) == ({"sku-handmade": 1}, True)
    assert body["lines"][1]["have"] == 0  # not applied yet

    body = await _draft_lines(async_client, 5822, {"sku-handmade": 0})
    assert (body["draft"]["lines"], body["draft"]["nothing_to_print"]) == ({}, False)
    online, status = _live({shop.printer})
    with online, status:
        body = (await async_client.post("/api/v1/base-sync/orders/5822/accept")).json()
    assert (body["state"], body["held"], body["ready"]) == ("accepted", {str(shop.product_id): 1}, False)
    # Done by hand later: now it can be packed; the box stays held back.
    body = await _have(async_client, 5822, {"sku-handmade": 1})
    assert (body["held"], body["ready"]) == ({str(shop.product_id): 1}, True)


async def test_sending_an_order_applies_the_lines_of_its_draft(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5825, [("SKU-HANDMADE", 1)])]
    await _sync(async_client, {shop.printer})
    body = await _draft_lines(async_client, 5825, {"sku-handmade": 1})
    assert body["draft"]["nothing_to_print"] is True
    online, status = _live({shop.printer})
    with online, status:
        body = (await async_client.post("/api/v1/base-sync/orders/5825/accept")).json()
    assert (body["state"], body["draft"], body["lines"][0]["have"], body["ready"]) == ("accepted", None, 1, True)

    # Taken back, it waits as it came from Base: what was had is forgotten, as held products are.
    with online, status:
        body = (await async_client.post("/api/v1/base-sync/orders/5825/reset")).json()
    assert (body["state"], body["draft"], body["lines"][0]["have"]) == ("new", None, 0)


async def test_a_line_had_prints_nothing_when_its_sku_is_mapped_later(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5823, [("SKU-BOX-100-G", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        await async_client.post("/api/v1/base-sync/orders/5823/accept")
    await _have(async_client, 5823, {"sku-box-100-g": 1})
    # Sliced at last and mapped: the order has it already, nothing prints for it.
    with online, status:
        response = await async_client.put("/api/v1/base-sync/skus/SKU-BOX-100-G", json={"product_id": shop.product_id})
    assert response.status_code == 200, response.text
    assert await _product_orders(db_session) == []
    [order] = (await async_client.get("/api/v1/base-sync/orders?state=ready")).json()
    assert [(line["mapping"], line["have"]) for line in order["lines"]] == [("product", 1)]

    # Taken back: it prints.
    body = await _have(async_client, 5823, {"sku-box-100-g": 0}, connected={shop.printer})
    assert body["ready"] is False
    [po] = await _product_orders(db_session)
    assert (po.product_id, po.quantity, po.status) == (shop.product_id, 1, "open")


async def test_only_a_line_of_the_order_can_be_had(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5824, [("SKU-HANDMADE", 1)])]
    await _sync(async_client, {shop.printer})
    for action in ("draft", "accept"):
        response = await async_client.post(
            f"/api/v1/base-sync/orders/5824/{action}", json={"lines": [{"key": "sku-other", "have": 1}]}
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "The order has no such line"
    row = await db_session.get(BaseOrder, 5824)
    await db_session.refresh(row)
    assert (row.state, row.draft, row.have_lines) == ("new", None, None)


async def test_lines_had_before_counts_mean_all_of_them():
    # Marked before the counts: a list of keys.
    order = SimpleNamespace(
        state="accepted",
        have_lines=["sku-handmade"],
        draft=None,
        items=[{"sku": "SKU-HANDMADE", "quantity": 2}, {"sku": "", "name": "Sticker", "quantity": 1}],
    )
    assert base_sync.had_lines(order) == {"sku-handmade": 2}
    # On a waiting order they are its draft, as what is marked there before it is sent.
    order.state = "new"
    assert (base_sync.had_lines(order), base_sync.draft_lines(order)) == ({}, {"sku-handmade": 2})
    order.state = "accepted"
    order.have_lines = {"sku-handmade": 1, "name:sticker": 3, "gone": 1}
    assert base_sync.had_lines(order) == {"sku-handmade": 1, "name:sticker": 1}


async def test_a_waiting_order_shows_lines_marked_before_the_counts_as_its_draft(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5826, [("SKU-HANDMADE", 2), ("SKU-STICKER", 1)])]
    await _sync(async_client, {shop.printer})
    row = await db_session.get(BaseOrder, 5826)
    row.have_lines = ["sku-handmade"]
    await db_session.commit()
    [order] = [
        o for o in (await async_client.get("/api/v1/base-sync/orders?state=new")).json() if o["order_id"] == 5826
    ]
    assert order["draft"]["lines"] == {"sku-handmade": 2}
    # Saving the draft takes them in; they are kept, next to the new line.
    body = await _draft_lines(async_client, 5826, {"sku-sticker": 1})
    assert (body["draft"]["lines"], body["draft"]["nothing_to_print"]) == ({"sku-handmade": 2, "sku-sticker": 1}, True)
    await db_session.refresh(row)
    assert row.have_lines is None


async def test_order_counts_by_state_and_source(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5901, [("SKU-BOX-100-B", 1)]), _shop_order(5902, confirmed=1795111800)]
    await _sync(async_client, {shop.printer})
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert counts["new"] == {"allegro": 1, "shop": 1}
    assert counts["accepted"] == {"allegro": 0, "shop": 0}


async def _accepted(client: AsyncClient, connected: set[int]) -> dict:
    online, status = _live(connected)
    with online, status:
        response = await client.get("/api/v1/base-sync/orders", params={"state": "accepted"})
    assert response.status_code == 200, response.text
    [order] = response.json()
    return order


def _missing(order: dict) -> int:
    return sum(part["missing"] for progress in order["progress"] for part in progress["parts"])


async def test_an_order_whose_print_left_the_queue_says_so_and_is_sent_again(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5101, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5101/accept")
    assert response.status_code == 200, response.text
    assert _missing(await _accepted(async_client, {shop.printer})) == 0

    # Someone deletes one of its prints from the queue.
    pending = list(
        (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars()
    )
    assert len(pending) == 2
    response = await async_client.delete(f"/api/v1/queue/{pending[0].id}")
    assert response.status_code == 200, response.text
    assert _missing(await _accepted(async_client, {shop.printer})) == 1

    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5101/requeue")
    assert response.status_code == 200, response.text
    assert _missing(response.json()) == 0
    db_session.expire_all()
    pending = list(
        (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars()
    )
    assert len(pending) == 2


async def test_only_an_order_in_production_is_sent_again(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5102, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    response = await async_client.post("/api/v1/base-sync/orders/5102/requeue")
    assert response.status_code == 409


async def test_withdrawing_a_base_order_from_its_print_in_the_queue(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5103, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        await async_client.post("/api/v1/base-sync/orders/5103/accept")
    tags = (await async_client.get("/api/v1/products/order-tags")).json()["items"]
    pending = list(
        (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars()
    )
    served = [t["product_order_id"] for t in tags[str(pending[0].id)]["orders"]]
    with online, status:
        response = await async_client.post(
            f"/api/v1/products/queue-items/{pending[0].id}/cancel", json={"then": "withdraw", "orders": served}
        )
    assert response.status_code == 200, response.text
    assert response.json()["withdrawn_base_orders"] == [5103]
    db_session.expire_all()
    assert await db_session.scalar(select(BaseOrder.state).where(BaseOrder.order_id == 5103)) == "skipped"
    # Both of its prints left the queue: the one cancelled and the one only it needed.
    assert (
        list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
        == []
    )


async def _accept(client: AsyncClient, order_id: int, connected: set[int]) -> dict:
    online, status = _live(connected)
    with online, status:
        response = await client.post(f"/api/v1/base-sync/orders/{order_id}/accept")
    assert response.status_code == 200, response.text
    return response.json()


async def _print_everything(db_session, printer_id: int) -> None:
    """Every waiting print finishes on the printer; the products follow."""
    from backend.app.services import products

    items = list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
    for item in items:
        item.status = "completed"
        item.printer_id = printer_id
    await db_session.commit()
    await products.after_queue_items_changed(db_session, [i.id for i in items])
    await db_session.commit()


async def _stock(client: AsyncClient, product_id: int, connected: set[int]) -> dict[str, int]:
    online, status = _live(connected)
    with online, status:
        detail = (await client.get(f"/api/v1/products/{product_id}")).json()
    names = {p["id"]: p["name"] for p in detail["parts"]}
    return {names[s["part_id"]]: s["pieces"] for s in detail["stock"]}


async def test_withdrawing_a_ready_order_can_put_its_boxes_back_in_stock(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5201, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5201, {shop.printer})
    await _print_everything(db_session, shop.printer)
    [po] = await _product_orders(db_session)
    assert po.status == "done"
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {}

    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5201/skip", json={"return_done": True})
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "skipped"
    [po] = await _product_orders(db_session)
    assert (po.status, po.consumed) == ("cancelled", None)
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {"Lid": 1, "Base": 1}

    # Sent again (Undo): the box on the shelf is its again, nothing is printed.
    await _accept(async_client, 5201, {shop.printer})
    [po] = await _product_orders(db_session)
    assert po.status == "done"
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {}


async def test_withdrawing_a_ready_order_keeps_its_boxes_unless_asked(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5202, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5202, {shop.printer})
    await _print_everything(db_session, shop.printer)
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5202/skip")
    assert response.status_code == 200, response.text
    [po] = await _product_orders(db_session)
    assert po.status == "done"


async def test_an_order_cancelled_in_base_before_it_left_gives_its_boxes_back(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5203, [("SKU-BOX-100-B", 1)]), _order(5204, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5203, {shop.printer})
    await _accept(async_client, 5204, {shop.printer})
    await _print_everything(db_session, shop.printer)
    assert [po.status for po in await _product_orders(db_session)] == ["done", "done"]

    # 5204 was packed and moved on in Base; then both are cancelled.
    fake_base.orders = [_order(5203, [("SKU-BOX-100-B", 1)]), _order(5204, [("SKU-BOX-100-B", 1)], status=100003)]
    await _sync(async_client, {shop.printer})
    fake_base.orders = [
        _order(5203, [("SKU-BOX-100-B", 1)], status=CANCELLED),
        _order(5204, [("SKU-BOX-100-B", 1)], status=CANCELLED),
    ]
    result = await _sync(async_client, {shop.printer})
    assert result["cancelled"] == 2
    statuses = {po.external_ref.split("/")[0]: po.status for po in await _product_orders(db_session)}
    # The one still on the shelf is back in stock; the one that left stays done.
    assert statuses == {"5203": "cancelled", "5204": "done"}
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {"Lid": 1, "Base": 1}


async def _listed(client: AsyncClient, state: str, connected: set[int]) -> list[dict]:
    online, status = _live(connected)
    with online, status:
        response = await client.get("/api/v1/base-sync/orders", params={"state": state})
    assert response.status_code == 200, response.text
    return response.json()


async def _finish(db_session, items: list[PrintQueueItem], printer_id: int) -> None:
    from backend.app.services import products

    for item in items:
        item.status = "completed"
        item.printer_id = printer_id
    await db_session.commit()
    await products.after_queue_items_changed(db_session, [i.id for i in items])
    await db_session.commit()


async def test_an_order_packed_in_base_prints_nothing_more(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(5301, [("SKU-BOX-100-B", 2)]), _order(5302, [("SKU-BOX-100-B", 1), ("SKU-X", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5301, {shop.printer})
    db_session.expire_all()
    pending = list(
        (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars()
    )
    files = {f.id: f.filename for f in (await db_session.execute(select(LibraryFile))).scalars()}
    lids = [i for i in pending if files[i.library_file_id].startswith("lid")]
    bases = [i for i in pending if files[i.library_file_id].startswith("base")]
    assert (len(lids), len(bases)) == (2, 2)
    # One box and one more lid are printed; a base still waits.
    await _finish(db_session, [*lids, bases[0]], shop.printer)
    assert [po.status for po in await _product_orders(db_session)] == ["open"]
    assert [o["order_id"] for o in await _listed(async_client, "accepted", {shop.printer})] == [5301]

    # Both are packed in Base (moved on to "to send"): the one in production
    # takes what was printed for it and nothing more is printed; the waiting one
    # was packed without Bambuddy.
    fake_base.orders = [
        _order(5301, [("SKU-BOX-100-B", 2)], status=100003),
        _order(5302, [("SKU-BOX-100-B", 1), ("SKU-X", 1)], status=100003),
    ]
    result = await _sync(async_client, {shop.printer})
    assert result["packed"] == 2
    [po] = await _product_orders(db_session)
    assert po.status == "done"
    lid_id, base_id = sorted(int(k) for k in po.consumed)
    assert {int(k): v for k, v in po.consumed.items()} == {
        lid_id: {str(shop.printer): 2},
        base_id: {str(shop.printer): 1},
    }
    db_session.expire_all()
    assert (
        list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
        == []
    )
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {}

    # Listed with the ready ones, as packed; not waiting, not in production.
    assert await _listed(async_client, "new", {shop.printer}) == []
    assert await _listed(async_client, "accepted", {shop.printer}) == []
    ready = await _listed(async_client, "ready", {shop.printer})
    assert {o["order_id"]: o["packed"] for o in ready} == {5301: True, 5302: True}
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert counts["new"]["allegro"] == counts["accepted"]["allegro"] == 0
    assert counts["ready"]["allegro"] == 2
    # Its unmapped SKU is nobody's worry any more.
    assert (await async_client.get("/api/v1/base-sync/skus")).json()["unmapped"] == []
    # And it is not sent to production any more.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5302/accept")
    assert response.status_code == 409

    # A lid of it found bad afterwards does not open it again.
    db_session.expire_all()
    lid_job = next(
        j
        for j in (await db_session.execute(select(ProductJob).where(ProductJob.status == "done"))).scalars()
        if str(lid_id) in (j.pieces or {})
    )
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post(
            f"/api/v1/products/jobs/{lid_job.id}/check", json={"rejected": [{"part_id": lid_id, "pieces": 1}]}
        )
    assert response.status_code == 200, response.text
    [po] = await _product_orders(db_session)
    assert po.status == "done"
    db_session.expire_all()
    assert (
        list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())
        == []
    )


async def test_a_packed_order_takes_its_pieces_ahead_of_an_earlier_one(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [
        _order(5303, [("SKU-BOX-100-B", 1)]),
        _order(5304, [("SKU-BOX-100-B", 1)], confirmed=1795111611),
    ]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5303, {shop.printer})
    await _accept(async_client, 5304, {shop.printer})
    # A box is in stock that is not counted yet: the earlier order would get it.
    db_session.add_all(
        [
            ProductStockAdjustment(part_id=part_id, printer_id=shop.printer, delta=1)
            for part_id in (await _part_ids(async_client, shop.product_id, {shop.printer}))
        ]
    )
    await db_session.commit()

    # The later one is packed: the box went into it, the earlier one still needs one.
    fake_base.orders = [_order(5303, [("SKU-BOX-100-B", 1)]), _order(5304, [("SKU-BOX-100-B", 1)], status=100003)]
    await _sync(async_client, {shop.printer})
    statuses = {po.external_ref.split("/")[0]: po.status for po in await _product_orders(db_session)}
    assert statuses == {"5303": "open", "5304": "done"}
    assert await _stock(async_client, shop.product_id, {shop.printer}) == {}


async def _part_ids(client: AsyncClient, product_id: int, connected: set[int]) -> list[int]:
    online, status = _live(connected)
    with online, status:
        detail = (await client.get(f"/api/v1/products/{product_id}")).json()
    return [p["id"] for p in detail["parts"]]


async def _preview(client: AsyncClient, order_id: int, body: dict | None, connected: set[int]) -> dict:
    online, status = _live(connected)
    with online, status:
        response = await client.post(f"/api/v1/base-sync/orders/{order_id}/skip/preview", json=body or {})
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_withdraw_preview_says_what_would_happen_and_saves_nothing(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5205, [("SKU-BOX-100-B", 1)]), _order(5206, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5205, {shop.printer})
    await _accept(async_client, 5206, {shop.printer})
    db_session.expire_all()
    pending_ids = list(
        (await db_session.execute(select(PrintQueueItem.id).where(PrintQueueItem.status == "pending"))).scalars()
    )
    assert len(pending_ids) == 4
    # One of them is printing for 5205 now.
    tags = (await async_client.get("/api/v1/products/order-tags")).json()["items"]
    po_5205 = next(po.id for po in await _product_orders(db_session) if po.external_ref.startswith("5205/"))
    running_id = next(i for i in pending_ids if po_5205 in [t["product_order_id"] for t in tags[str(i)]["orders"]])
    running = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == running_id))).scalar_one()
    running.status = "printing"
    running.started_at = running.created_at
    await db_session.commit()

    preview = await _preview(async_client, 5205, None, {shop.printer})
    [printing] = preview["printing"]
    assert printing["queue_item_id"] == running_id
    # The piece printing for it now goes to 5206 instead: a lid and a base leave the queue,
    # nothing is left over for stock.
    assert sorted(p["name"] for r in preview["removed"] for p in r["pieces"]) == ["Base", "Lid"]
    assert all(r["filename"] and r["printer_name"] == "P1S-A" for r in preview["removed"])
    assert preview["added"] == []
    assert preview["to_stock"] == []
    assert preview["done"] == []

    # Nothing was saved.
    db_session.expire_all()
    assert await db_session.scalar(select(BaseOrder.state).where(BaseOrder.order_id == 5205)) == "accepted"
    statuses = sorted(
        (await db_session.execute(select(PrintQueueItem.status).where(PrintQueueItem.id.in_(pending_ids)))).scalars()
    )
    assert statuses == ["pending", "pending", "pending", "printing"]
    assert all(po.status == "open" for po in await _product_orders(db_session))


async def test_the_withdraw_preview_of_a_ready_order_lists_its_boxes(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5207, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5207, {shop.printer})
    await _print_everything(db_session, shop.printer)
    preview = await _preview(async_client, 5207, {"return_done": True}, {shop.printer})
    assert preview["done"] == [{"product_id": shop.product_id, "name": "9mm 100 Black", "units": 2}]
    assert sorted((p["name"], p["pieces"]) for p in preview["to_stock"]) == [("Base", 2), ("Lid", 2)]
    assert preview["removed"] == [] and preview["printing"] == []
    [po] = await _product_orders(db_session)
    assert po.status == "done"


async def test_the_withdraw_preview_puts_a_piece_printing_for_no_one_else_in_stock(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5208, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5208, {shop.printer})
    db_session.expire_all()
    items = list(
        (
            await db_session.execute(
                select(PrintQueueItem).where(PrintQueueItem.status == "pending").order_by(PrintQueueItem.position)
            )
        ).scalars()
    )
    items[0].status = "printing"
    items[0].started_at = items[0].created_at
    await db_session.commit()
    preview = await _preview(async_client, 5208, None, {shop.printer})
    [printing] = preview["printing"]
    [removed] = preview["removed"]
    assert printing["pieces"][0]["name"] != removed["pieces"][0]["name"]
    assert [(p["name"], p["pieces"]) for p in preview["to_stock"]] == [
        (printing["pieces"][0]["name"], printing["pieces"][0]["pieces"])
    ]


# --- what the Orders page is told -----------------------------------------------------------------


async def test_two_saves_on_one_order_at_once_count_shelf_pieces_once(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5701, [("SKU-BOX-100-B", 3)])]
    await _sync(async_client, {shop.printer})
    product = (await async_client.get(f"/api/v1/products/{shop.product_id}")).json()
    lid = next(p["id"] for p in product["parts"] if p["name"] == "Lid")

    def choice(pieces: int) -> dict:
        return {"products": [{"product_id": shop.product_id, "units": 3, "have": [{"part_id": lid, "pieces": pieces}]}]}

    # The page saves after each tap: two saves of one order run at once.
    online, status = _live({shop.printer})
    with online, status:
        first, second = await asyncio.gather(
            async_client.post("/api/v1/base-sync/orders/5701/accept", json=choice(1)),
            async_client.post("/api/v1/base-sync/orders/5701/accept", json=choice(2)),
        )
    assert first.status_code == 200 and second.status_code == 200, (first.text, second.text)
    db_session.expire_all()
    row = await db_session.get(BaseOrder, 5701)
    on_hand = base_sync.on_hand_parts(row)
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    # Stock holds what the order says is on hand, whichever save came last.
    assert on_hand[lid] in (1, 2)
    assert sum(deltas) == on_hand[lid]


async def test_an_order_answer_says_what_else_was_planned_and_its_plates_their_times(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5702, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    broadcast = AsyncMock()
    online, status = _live({shop.printer})
    with online, status, patch("backend.app.core.websocket.ws_manager.broadcast", broadcast):
        response = await async_client.post("/api/v1/base-sync/orders/5702/accept")
        plates = (await async_client.get("/api/v1/base-sync/orders/5702/plates")).json()
        [listed] = (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["also_replanned"], body["plan_failed"]) == ([], [])
    broadcast.assert_awaited_once_with({"type": "products_replanned", "product_ids": [shop.product_id]})
    assert {(p["planned_seconds"], p["learned"]) for p in plates} == {(2 * H, False)}
    [progress] = listed["progress"]
    assert progress["estimated_ready_at"] is not None and progress["no_estimate_reason"] is None

    # Its prints deleted from the queue: nothing queued for it.
    db_session.expire_all()
    for item in (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars():
        assert (await async_client.delete(f"/api/v1/queue/{item.id}")).status_code == 200
    with online, status:
        [listed] = (await async_client.get("/api/v1/base-sync/orders?state=accepted")).json()
    [progress] = listed["progress"]
    assert (progress["estimated_ready_at"], progress["no_estimate_reason"]) == (None, "nothing_queued")


async def test_a_sync_that_plans_tells_every_client(async_client: AsyncClient, db_session, shop, fake_base):
    await async_client.put("/api/v1/base-sync/settings", json={"auto_accept": True})
    fake_base.orders = [_order(5703, [("SKU-BOX-100-B", 1)])]
    broadcast = AsyncMock()
    with patch("backend.app.core.websocket.ws_manager.broadcast", broadcast):
        await _sync(async_client, {shop.printer})
    broadcast.assert_awaited_once_with({"type": "products_replanned", "product_ids": [shop.product_id]})

    # Nothing changed at the next pass: no message.
    broadcast.reset_mock()
    with patch("backend.app.core.websocket.ws_manager.broadcast", broadcast):
        await _sync(async_client, {shop.printer})
    broadcast.assert_not_awaited()


# --- sending an order line by line, sliced or not -------------------------------------------


async def _unsliced_product(client: AsyncClient, sku: str) -> int:
    """A product with a part and a SKU but no plate yet (not sliced)."""
    response = await client.post(
        "/api/v1/products/", json={"name": f"New {sku}", "parts": [{"name": "Body"}], "skus": [{"sku": sku}]}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _send(client: AsyncClient, order_id: int, body: dict | None, connected: set[int], what: str = "accept"):
    online, status = _live(connected)
    with online, status:
        return await client.post(f"/api/v1/base-sync/orders/{order_id}/{what}", json=body)


def _line(order: dict, sku: str) -> dict:
    return next(line for line in order["lines"] if line["sku"] == sku)


def _stage(order: dict, product_id: int) -> dict:
    return next(stage for stage in order["stages"] if stage["product_id"] == product_id)


async def test_one_line_of_an_order_is_sent_on_its_own_and_the_order_waits_for_the_rest(
    async_client: AsyncClient, db_session, shop, fake_base
):
    new_id = await _unsliced_product(async_client, "SKU-NEW")
    fake_base.orders = [_order(6101, [("SKU-BOX-100-B", 1), ("SKU-NEW", 2), ("SKU-NONE", 1)])]
    await _sync(async_client, {shop.printer})
    [waiting] = await _listed(async_client, "new", {shop.printer})
    assert _line(waiting, "SKU-BOX-100-B")["sliced"] is True
    assert _line(waiting, "SKU-NEW")["sliced"] is False
    assert _line(waiting, "SKU-NONE")["sliced"] is None
    assert not any(line["started"] for line in waiting["lines"])

    # The box alone: it prints, the rest waits, and the order stays with the waiting ones.
    response = await _send(async_client, 6101, {"start": ["sku-box-100-b"]}, {shop.printer})
    assert response.status_code == 200, response.text
    order = response.json()
    assert (order["state"], order["partial"], order["ready"]) == ("accepted", True, False)
    assert {line["sku"]: line["started"] for line in order["lines"]} == {
        "SKU-BOX-100-B": True,
        "SKU-NEW": False,
        "SKU-NONE": False,
    }
    [po] = await _product_orders(db_session)
    assert (po.product_id, po.quantity, po.status) == (shop.product_id, 1, "open")
    assert _stage(order, shop.product_id)["stage"] == "planned"
    assert _stage(order, shop.product_id)["printer_name"] == "P1S-A"
    assert [o["order_id"] for o in await _listed(async_client, "new", {shop.printer})] == [6101]
    assert await _listed(async_client, "accepted", {shop.printer}) == []
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert (counts["new"]["allegro"], counts["accepted"]["allegro"]) == (1, 0)

    # A product not sliced yet is sent all the same: it has its order, and waits for plates.
    order = (await _send(async_client, 6101, {"start": ["sku-new"]}, {shop.printer})).json()
    assert order["partial"] is True
    assert _stage(order, new_id)["stage"] == "unsliced"
    assert {po.product_id: (po.quantity, po.status) for po in await _product_orders(db_session)} == {
        shop.product_id: (1, "open"),
        new_id: (2, "open"),
    }

    # Sliced later: its order plans by itself.
    f = LibraryFile(
        filename="body.gcode.3mf",
        file_path="/test/body.gcode.3mf",
        file_size=1,
        file_type="3mf",
        file_metadata={"sliced_for_model": "P1S", "print_time_seconds": H, "printable_objects": {"1": "body"}},
    )
    db_session.add(f)
    await db_session.commit()
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post(
            f"/api/v1/products/{new_id}/plates",
            json={"plates": [{"library_file_id": f.id, "pieces": [{"part_name": "Body", "pieces": 1}]}]},
        )
    assert response.status_code == 200, response.text
    db_session.expire_all()
    jobs = list((await db_session.execute(select(ProductJob).where(ProductJob.product_id == new_id))).scalars())
    assert sum(n for job in jobs for n in job.pieces.values()) == 2
    [order] = await _listed(async_client, "new", {shop.printer})
    assert _stage(order, new_id)["stage"] == "planned"
    assert _line(order, "SKU-NEW")["sliced"] is True

    # The rest: the line no product is mapped to is sent too, and the order is in production.
    order = (await _send(async_client, 6101, {"start_rest": True}, {shop.printer})).json()
    assert (order["partial"], order["ready"]) == (False, False)
    assert all(line["started"] for line in order["lines"])
    assert await _listed(async_client, "new", {shop.printer}) == []
    assert [o["order_id"] for o in await _listed(async_client, "accepted", {shop.printer})] == [6101]


async def test_a_line_sent_on_its_own_can_be_taken_back(async_client: AsyncClient, db_session, shop, fake_base):
    new_id = await _unsliced_product(async_client, "SKU-NEW")
    fake_base.orders = [_order(6201, [("SKU-BOX-100-B", 1), ("SKU-NEW", 1)])]
    await _sync(async_client, {shop.printer})
    # Only an order in production prints lines.
    response = await _send(async_client, 6201, {"keys": ["sku-new"]}, {shop.printer}, "stop")
    assert response.status_code == 409
    await _send(async_client, 6201, {"start": ["sku-box-100-b"]}, {shop.printer})
    await _send(async_client, 6201, {"start": ["sku-new"]}, {shop.printer})

    response = await _send(async_client, 6201, {"keys": ["sku-new"]}, {shop.printer}, "stop")
    assert response.status_code == 200, response.text
    order = response.json()
    assert (order["state"], order["partial"]) == ("accepted", True)
    assert not _line(order, "SKU-NEW")["started"]
    assert {po.product_id: po.status for po in await _product_orders(db_session)} == {
        shop.product_id: "open",
        new_id: "cancelled",
    }
    # Sent again: the same product order opens again.
    order = (await _send(async_client, 6201, {"start": ["sku-new"]}, {shop.printer})).json()
    assert order["partial"] is False
    assert {po.product_id: po.status for po in await _product_orders(db_session)} == {
        shop.product_id: "open",
        new_id: "open",
    }

    # Taken back whole (the undo of the first line): it waits again, as it came.
    body = (await _send(async_client, 6201, None, {shop.printer}, "reset")).json()
    assert (body["state"], body["partial"]) == ("new", False)
    assert not any(line["started"] for line in body["lines"])


async def test_a_line_added_in_base_waits_on_an_order_sent_in_part(
    async_client: AsyncClient, db_session, shop, fake_base
):
    new_id = await _unsliced_product(async_client, "SKU-NEW")
    fake_base.orders = [_order(6301, [("SKU-BOX-100-B", 1), ("SKU-NEW", 1)])]
    await _sync(async_client, {shop.printer})
    await _send(async_client, 6301, {"start": ["sku-box-100-b"]}, {shop.printer})
    # More boxes: the line sent follows Base; the other one still waits for its Print.
    fake_base.orders = [_order(6301, [("SKU-BOX-100-B", 3), ("SKU-NEW", 1)])]
    await _sync(async_client, {shop.printer})
    [po] = await _product_orders(db_session)
    assert (po.product_id, po.quantity) == (shop.product_id, 3)
    [order] = await _listed(async_client, "new", {shop.printer})
    assert order["partial"] is True

    # Every line sent, one by one: the order counts as sent whole, and a line added later prints.
    await _send(async_client, 6301, {"start": ["sku-new"]}, {shop.printer})
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 6301)).started is None
    other = await _unsliced_product(async_client, "SKU-OTHER")
    fake_base.orders = [_order(6301, [("SKU-BOX-100-B", 3), ("SKU-NEW", 1), ("SKU-OTHER", 1)])]
    await _sync(async_client, {shop.printer})
    assert {po.product_id for po in await _product_orders(db_session) if po.status == "open"} == {
        shop.product_id,
        new_id,
        other,
    }


async def test_a_line_held_back_or_not_printed_needs_no_print_of_its_own(
    async_client: AsyncClient, db_session, shop, fake_base
):
    new_id = await _unsliced_product(async_client, "SKU-NEW")
    await async_client.put("/api/v1/base-sync/skus/SKU-STICKER", json={"product_id": None})
    fake_base.orders = [_order(6401, [("SKU-BOX-100-B", 1), ("SKU-NEW", 1), ("SKU-STICKER", 1)])]
    await _sync(async_client, {shop.printer})
    # The new product is on the shelf: sending the box is sending all there is to print.
    body = {"start": ["sku-box-100-b"], "products": [{"product_id": new_id, "units": 0}]}
    order = (await _send(async_client, 6401, body, {shop.printer})).json()
    assert (order["state"], order["partial"]) == ("accepted", False)
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 6401)).started is None


async def test_only_lines_of_the_order_are_sent(async_client: AsyncClient, db_session, shop, fake_base):
    fake_base.orders = [_order(6501, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    response = await _send(async_client, 6501, {"start": ["sku-nope"]}, {shop.printer})
    assert response.status_code == 400
    response = await _send(async_client, 6501, {"start": ["sku-box-100-b"], "start_rest": True}, {shop.printer})
    assert response.status_code == 400
    db_session.expire_all()
    assert (await db_session.get(BaseOrder, 6501)).state == "new"


async def test_waiting_and_in_production_orders_are_listed_and_counted_together(
    async_client: AsyncClient, db_session, shop, fake_base
):
    await _unsliced_product(async_client, "SKU-NEW")
    fake_base.orders = [
        _order(6201, [("SKU-BOX-100-B", 1)]),  # in production
        _order(6202, [("SKU-BOX-100-B", 1)]),  # waiting
        _shop_order(6203, confirmed=1795111800),  # waiting, no ship-by date
        _order(6204, [("SKU-BOX-100-B", 1)]),  # held back in full: ready
        _order(6205, [("SKU-BOX-100-B", 1), ("SKU-NEW", 1)]),  # sent in part
    ]
    fake_base.ship_by = {
        6201: datetime(2026, 11, 27, 22, 59, 59),
        6202: datetime(2026, 11, 25, 22, 59, 59),
        6204: datetime(2026, 11, 26, 22, 59, 59),
        6205: datetime(2026, 11, 28, 22, 59, 59),
    }
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 6201, {shop.printer})
    response = await async_client.post(
        "/api/v1/base-sync/orders/6204/draft", json={"products": [{"product_id": shop.product_id, "units": 0}]}
    )
    assert response.status_code == 200, response.text
    assert (await _accept(async_client, 6204, {shop.printer}))["ready"] is True
    response = await _send(async_client, 6205, {"start": ["sku-box-100-b"]}, {shop.printer})
    assert response.json()["partial"] is True

    # One list in the order of making, the ones in production among the waiting ones; not the ready one.
    listed = await _listed(async_client, "open", {shop.printer})
    assert [(o["order_id"], o["state"], o["partial"]) for o in listed] == [
        (6202, "new", False),
        (6201, "accepted", False),
        (6205, "accepted", True),
        (6203, "new", False),
    ]
    assert [o["order_id"] for o in await _listed(async_client, "ready", {shop.printer})] == [6204]
    # The source filter works on it too.
    online, status = _live({shop.printer})
    with online, status:
        allegro = (await async_client.get("/api/v1/base-sync/orders?state=open&source=allegro")).json()
        shop_only = (await async_client.get("/api/v1/base-sync/orders?state=open&source=shop")).json()
    assert ([o["order_id"] for o in allegro], [o["order_id"] for o in shop_only]) == ([6202, 6201, 6205], [6203])

    # Counted together, next to the old states, which still list as before.
    counts = (await async_client.get("/api/v1/base-sync/orders/counts")).json()
    assert counts["open"] == {"allegro": 3, "shop": 1}
    assert (counts["new"], counts["accepted"], counts["ready"]) == (
        {"allegro": 2, "shop": 1},
        {"allegro": 1, "shop": 0},
        {"allegro": 1, "shop": 0},
    )
    assert [o["order_id"] for o in await _listed(async_client, "new", {shop.printer})] == [6202, 6205, 6203]
    assert [o["order_id"] for o in await _listed(async_client, "accepted", {shop.printer})] == [6201]


# --- the shelf: stock an order counts only once it is marked as had for it -------------------------


async def _planned(db_session) -> dict[int, int]:
    """Part id -> pieces of the planner's waiting jobs."""
    db_session.expire_all()
    printed: dict[int, int] = {}
    for job in (await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars():
        for part_id, n in job.pieces.items():
            printed[int(part_id)] = printed.get(int(part_id), 0) + n
    return printed


async def _set(client: AsyncClient, order_id: int, product_id: int, units: int, have: dict[int, int]) -> dict:
    """Send an order, or change one in production, with what it has of each part."""
    online, status = _live(set())
    with online, status:
        response = await client.post(
            f"/api/v1/base-sync/orders/{order_id}/accept",
            json={
                "products": [
                    {
                        "product_id": product_id,
                        "units": units,
                        "have": [{"part_id": part_id, "pieces": n} for part_id, n in have.items()],
                    }
                ]
            },
        )
    assert response.status_code == 200, response.text
    return response.json()


async def _stock_rows(client: AsyncClient, product_id: int) -> dict[str, tuple[int, int]]:
    """Part name -> (pieces in stock, of them on the shelf)."""
    online, status = _live(set())
    with online, status:
        detail = (await client.get(f"/api/v1/products/{product_id}")).json()
    names = {p["id"]: p["name"] for p in detail["parts"]}
    result: dict[str, tuple[int, int]] = {}
    for s in detail["stock"]:
        pieces, shelf = result.get(names[s["part_id"]], (0, 0))
        result[names[s["part_id"]]] = (pieces + s["pieces"], shelf + s["shelf"])
    return result


async def _box_parts(client: AsyncClient, product_id: int, connected: set[int]) -> dict[str, int]:
    return dict(zip(("Lid", "Base"), await _part_ids(client, product_id, connected), strict=True))


async def test_stock_on_the_shelf_is_not_taken_by_an_order_until_it_is_marked(
    async_client: AsyncClient, db_session, shop, fake_base
):
    parts = await _box_parts(async_client, shop.product_id, {shop.printer})
    # A whole box corrected into stock on the product: it lies on the shelf.
    for part_id in parts.values():
        online, status = _live({shop.printer})
        with online, status:
            response = await async_client.post(
                f"/api/v1/products/{shop.product_id}/stock",
                json={"part_id": part_id, "printer_id": shop.printer, "delta": 1, "note": "found"},
            )
        assert response.status_code == 200, response.text
    assert await _stock_rows(async_client, shop.product_id) == {"Lid": (1, 1), "Base": (1, 1)}

    # A new order sees it on the shelf, and sent as it is prints the whole box.
    fake_base.orders = [_order(5901, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    [waiting] = (await async_client.get("/api/v1/base-sync/orders?state=new")).json()
    assert waiting["shelf"] == {str(parts["Lid"]): 1, str(parts["Base"]): 1}
    body = await _accept(async_client, 5901, {shop.printer})
    [po] = await _product_orders(db_session)
    assert po.status == "open"
    [progress] = body["progress"]
    assert [p["ready"] for p in progress["parts"]] == [0, 0]
    assert await _planned(db_session) == {parts["Lid"]: 1, parts["Base"]: 1}
    assert body["shelf"] == {str(parts["Lid"]): 1, str(parts["Base"]): 1}

    # Marked as had in production: the shelf's box, no new pieces; nothing left to print.
    body = await _set(async_client, 5901, shop.product_id, 1, {parts["Lid"]: 1, parts["Base"]: 1})
    assert body["on_hand"] == {str(parts["Lid"]): 1, str(parts["Base"]): 1}
    assert (body["shelf"], body["ready"]) == ({}, True)
    db_session.expire_all()
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    assert sum(deltas) == 2  # the two corrections only
    assert await _planned(db_session) == {}

    # Taken back to none: the box is on the shelf again and the plan prints one.
    body = await _set(async_client, 5901, shop.product_id, 1, {})
    assert (body["on_hand"], body["ready"]) == ({}, False)
    assert body["shelf"] == {str(parts["Lid"]): 1, str(parts["Base"]): 1}
    [po] = await _product_orders(db_session)
    assert po.status == "open"
    assert await _planned(db_session) == {parts["Lid"]: 1, parts["Base"]: 1}
    assert await _stock_rows(async_client, shop.product_id) == {"Lid": (1, 1), "Base": (1, 1)}


async def test_what_counts_for_an_order_in_production_can_be_lowered_to_nothing(
    async_client: AsyncClient, db_session, shop, fake_base
):
    """The bug: an order counted stock nobody marked for it, its "I have" said 0 and nothing undid it."""
    fake_base.orders = [_order(5911, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5911, {shop.printer})
    parts = await _box_parts(async_client, shop.product_id, {shop.printer})
    # A box that counts for it without a mark (taken from stock before the shelf, or printed for it).
    db_session.add_all(
        [ProductStockAdjustment(part_id=part_id, printer_id=shop.printer, delta=1) for part_id in parts.values()]
    )
    await db_session.commit()
    [listed] = await _listed(async_client, "accepted", {shop.printer})
    [progress] = listed["progress"]
    assert ([p["ready"] for p in progress["parts"]], listed["on_hand"]) == ([1, 1], {})
    # Looked at, the product closes the order with it.
    await _stock_rows(async_client, shop.product_id)
    [listed] = await _listed(async_client, "ready", {shop.printer})
    assert listed["on_hand"] == {}
    [po] = await _product_orders(db_session)
    assert po.status == "done"

    # "I have" goes down to none: the box goes on the shelf, the order opens again and prints it.
    body = await _set(async_client, 5911, shop.product_id, 1, {parts["Lid"]: 0, parts["Base"]: 0})
    assert (body["state"], body["ready"], body["on_hand"]) == ("accepted", False, {})
    [po] = await _product_orders(db_session)
    assert po.status == "open"
    [progress] = body["progress"]
    assert [p["ready"] for p in progress["parts"]] == [0, 0]
    assert body["shelf"] == {str(parts["Lid"]): 1, str(parts["Base"]): 1}
    assert await _planned(db_session) == {parts["Lid"]: 1, parts["Base"]: 1}

    # Up again (Undo): the same box comes back off the shelf, as a mark.
    body = await _set(async_client, 5911, shop.product_id, 1, {parts["Lid"]: 1, parts["Base"]: 1})
    assert (body["ready"], body["shelf"]) == (True, {})
    assert await _planned(db_session) == {}
    deltas = [a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()]
    assert sum(deltas) == 2


async def test_a_mark_takes_shelf_pieces_first_and_gives_them_back_when_taken_back(
    async_client: AsyncClient, db_session, shop, fake_base
):
    parts = await _box_parts(async_client, shop.product_id, {shop.printer})
    online, status = _live({shop.printer})
    with online, status:
        await async_client.post(
            f"/api/v1/products/{shop.product_id}/stock", json={"part_id": parts["Lid"], "delta": 1, "note": "found"}
        )
    fake_base.orders = [_order(5921, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    # Two lids had while it waits: the one on the shelf, and one Bambuddy did not know of.
    lids = [{"part_id": parts["Lid"], "pieces": 2}]
    response = await async_client.post(
        "/api/v1/base-sync/orders/5921/draft",
        json={"products": [{"product_id": shop.product_id, "units": 2, "have": lids}]},
    )
    assert response.status_code == 200, response.text
    body = await _accept(async_client, 5921, {shop.printer})
    assert body["shelf"] == {}
    db_session.expire_all()
    adjustments = list((await db_session.execute(select(ProductStockAdjustment))).scalars())
    assert sorted(a.delta for a in adjustments) == [1, 1]  # the correction, and the lid from elsewhere
    assert await _planned(db_session) == {parts["Base"]: 2}

    # Taken back: the shelf's lid lies there again, the other leaves stock.
    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5921/reset")
    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert sum(a.delta for a in (await db_session.execute(select(ProductStockAdjustment))).scalars()) == 1
    assert await _stock_rows(async_client, shop.product_id) == {"Lid": (1, 1)}


async def test_pieces_no_order_counts_go_on_the_shelf_before_a_new_order(
    async_client: AsyncClient, db_session, shop, fake_base
):
    fake_base.orders = [_order(5931, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5931, {shop.printer})
    await _print_everything(db_session, shop.printer)
    parts = await _box_parts(async_client, shop.product_id, {shop.printer})
    # A lid printed beyond the order (left over): no order counts it.
    db_session.add(ProductStockAdjustment(part_id=parts["Lid"], printer_id=shop.printer, delta=1))
    await db_session.commit()

    # The next order does not take it: it goes on the shelf, and the order prints a whole box.
    fake_base.orders = [_order(5931, [("SKU-BOX-100-B", 1)]), _order(5932, [("SKU-BOX-100-B", 1)])]
    await _sync(async_client, {shop.printer})
    body = await _accept(async_client, 5932, {shop.printer})
    assert body["shelf"] == {str(parts["Lid"]): 1}
    assert await _planned(db_session) == {parts["Lid"]: 1, parts["Base"]: 1}
    assert await _stock_rows(async_client, shop.product_id) == {"Lid": (1, 1)}


async def test_an_order_sent_again_with_nothing_had_prints_it_all(
    async_client: AsyncClient, db_session, shop, fake_base
):
    """The bug: withdrawn after a lid printed for it, sent again with "I have" at 0, the
    order took that lid by itself, and printed one lid less than the panel said."""
    fake_base.orders = [_order(5941, [("SKU-BOX-100-B", 2)])]
    await _sync(async_client, {shop.printer})
    await _accept(async_client, 5941, {shop.printer})
    parts = await _box_parts(async_client, shop.product_id, {shop.printer})
    # A lid printed for it: it counts for the order.
    db_session.add(ProductStockAdjustment(part_id=parts["Lid"], printer_id=shop.printer, delta=1))
    await db_session.commit()

    online, status = _live({shop.printer})
    with online, status:
        response = await async_client.post("/api/v1/base-sync/orders/5941/skip")
    assert response.status_code == 200, response.text
    # Withdrawn, the lid is offered on the shelf.
    [waiting] = await _listed(async_client, "skipped", {shop.printer})
    assert waiting["shelf"] == {str(parts["Lid"]): 1}

    # Sent again with nothing had: the whole order prints, the lid stays on the shelf.
    body = await _set(async_client, 5941, shop.product_id, 2, {})
    [po] = await _product_orders(db_session)
    assert po.status == "open"
    assert body["shelf"] == {str(parts["Lid"]): 1}
    assert await _planned(db_session) == {parts["Lid"]: 2, parts["Base"]: 2}

    # Marked as had, it takes that lid off the shelf.
    body = await _set(async_client, 5941, shop.product_id, 2, {parts["Lid"]: 1})
    assert body["shelf"] == {}
    assert await _planned(db_session) == {parts["Lid"]: 1, parts["Base"]: 2}
