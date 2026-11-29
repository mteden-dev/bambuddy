"""The Orders page's tab of orders entered by hand (fork): GET /products/orders.

Every product's orders that are not a Base order's, the open ones in the
order they share the stock, the closed ones newest first, each with its
label (as the queue shows it), what is there of it and its plates. See
routes/products.py ``list_manual_orders``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import AsyncClient

from backend.tests.integration.test_product_plan_report_fork import H, _order, _product, _send

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _manual(client: AsyncClient, connected: set[int], state: str | None = None) -> list[dict]:
    url = "/api/v1/products/orders" + (f"?state={state}" if state else "")
    response = await _send(client, "GET", url, None, connected)
    assert response.status_code == 200, response.text
    return response.json()


async def test_lists_open_orders_entered_by_hand_of_every_product_but_no_base_order(
    async_client: AsyncClient, db_session, printer_factory
):
    printer = await printer_factory(name="P1S-A", model="P1S")
    connected = {printer.id}
    crate = await _product(async_client, db_session, "Crate", 2 * H)
    lid = await _product(async_client, db_session, "Lid", H)
    await _order(async_client, crate.id, connected, quantity=2)
    await _order(async_client, lid.id, connected, due_in=timedelta(days=1), notes="For the fair")
    await _order(async_client, crate.id, connected, external_source="base", external_ref=f"70001/{crate.id}")

    orders = await _manual(async_client, connected)

    # The one due first comes first; the Base order is the Base tab's.
    assert [(o["product_name"], o["quantity"]) for o in orders] == [("Lid", 1), ("Crate", 2)]
    lid_order, crate_order = orders
    assert lid_order["label"] == "For the fair"
    assert crate_order["label"] == f"#{crate_order['id']}"
    assert crate_order["product_id"] == crate.id
    assert crate_order["status"] == "open"
    assert crate_order["units_ready"] == 0
    assert [(p["name"], p["ready"], p["needed"]) for p in crate_order["parts"]] == [("Part 0", 0, 2)]
    # The plan put its plates in the queue: they print for it.
    assert crate_order["plates"] >= 1
    assert crate_order["printing_on"] == []


async def test_closed_orders_come_newest_first_and_open_ones_leave(
    async_client: AsyncClient, db_session, printer_factory
):
    printer = await printer_factory(name="P1S-A", model="P1S")
    connected = {printer.id}
    crate = await _product(async_client, db_session, "Crate", 2 * H)
    first = await _order(async_client, crate.id, connected)
    first_id = next(o["id"] for o in first["product"]["orders"] if o["status"] == "open")
    await _order(async_client, crate.id, connected, quantity=3)

    response = await _send(async_client, "POST", f"/api/v1/products/orders/{first_id}/cancel", None, connected)
    assert response.status_code == 200, response.text

    assert [o["quantity"] for o in await _manual(async_client, connected)] == [3]
    [closed] = await _manual(async_client, connected, "closed")
    assert (closed["id"], closed["status"], closed["plates"]) == (first_id, "cancelled", 0)
    assert closed["completed_at"] is not None


async def test_an_unknown_state_is_refused(async_client: AsyncClient):
    response = await async_client.get("/api/v1/products/orders?state=all")
    assert response.status_code == 422


async def test_the_plates_of_an_order_entered_by_hand(async_client: AsyncClient, db_session, printer_factory):
    printer = await printer_factory(name="P1S-A", model="P1S")
    connected = {printer.id}
    crate = await _product(async_client, db_session, "Crate", 2 * H)
    result = await _order(async_client, crate.id, connected, quantity=2)
    order_id = next(o["id"] for o in result["product"]["orders"] if o["status"] == "open")

    response = await _send(async_client, "GET", f"/api/v1/products/orders/{order_id}/plates", None, connected)
    assert response.status_code == 200, response.text
    plates = response.json()
    assert plates and all(p["product_name"] == "Crate" for p in plates)
    assert sum(p["pieces"][0]["pieces"] for p in plates) == 2
    assert all(f"#{order_id}" in p["orders"] for p in plates)

    response = await async_client.get("/api/v1/products/orders/999999/plates")
    assert response.status_code == 404
