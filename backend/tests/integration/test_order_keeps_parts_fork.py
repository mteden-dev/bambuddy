"""A new order does not take what an older one has; one late without it does (fork).

The case behind it: a shop order (no due date) had its bottom and trays done
and its top printing; an Allegro order of the same box, due in two days, took
all of it, so its Print showed one plate (the top printing) and the shop order
waited for a new box. See services/products.py, "what an order has".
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
from backend.app.models.products import ProductOrder
from backend.app.models.queue_reservations import QueueReservation

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600


def _live(connected: set[int]):
    from backend.app.services.printer_manager import printer_manager

    idle = SimpleNamespace(state="IDLE", remaining_time=0, progress=0)
    return (
        patch.object(printer_manager, "is_connected", side_effect=lambda pid: pid in connected),
        patch.object(printer_manager, "get_status", side_effect=lambda pid: idle),
    )


async def _file(db_session, name: str, seconds: int) -> int:
    f = LibraryFile(
        filename=f"{name}.gcode.3mf",
        file_path=f"/test/{name}.gcode.3mf",
        file_size=100,
        file_type="3mf",
        file_metadata={"sliced_for_model": "P1S", "print_time_seconds": seconds, "printable_objects": {"1": name}},
    )
    db_session.add(f)
    await db_session.commit()
    return f.id


@pytest.fixture
async def ammo(async_client: AsyncClient, db_session, printer_factory):
    """Two P1S printers and an ammo box: top and bottom (matched) and two trays, a plate each."""
    a = await printer_factory(name="P1S-A", model="P1S")
    b = await printer_factory(name="P1S-B", model="P1S")
    files = {
        "top": await _file(db_session, "top", 2 * H),
        "bottom": await _file(db_session, "bottom", 3 * H),
        "tray": await _file(db_session, "tray", 1 * H),
    }
    body = {
        "name": "Ammo box",
        "parts": [
            {"name": "Top", "quantity": 1, "matched": True},
            {"name": "Bottom", "quantity": 1, "matched": True},
            {"name": "Tray", "quantity": 2, "matched": False},
        ],
        "plates": [
            {"library_file_id": files["top"], "pieces": [{"part": 0, "pieces": 1}]},
            {"library_file_id": files["bottom"], "pieces": [{"part": 1, "pieces": 1}]},
            {"library_file_id": files["tray"], "pieces": [{"part": 2, "pieces": 1}]},
        ],
    }
    response = await async_client.post("/api/v1/products/", json=body)
    assert response.status_code == 200, response.text
    product = response.json()
    return SimpleNamespace(
        id=product["id"], connected={a.id, b.id}, files=files, parts={p["name"]: p["id"] for p in product["parts"]}
    )


async def _order(client: AsyncClient, ammo, **body) -> None:
    online, status = _live(ammo.connected)
    with online, status:
        response = await client.post(f"/api/v1/products/{ammo.id}/orders", json={"quantity": 1, **body})
    assert response.status_code == 200, response.text


async def _queue(db_session) -> list[PrintQueueItem]:
    db_session.expire_all()
    rows = await db_session.execute(
        select(PrintQueueItem).where(PrintQueueItem.status == "pending").order_by(PrintQueueItem.position)
    )
    return list(rows.scalars())


async def _shop_order_under_way(async_client: AsyncClient, db_session, ammo) -> int:
    """The shop order (no due date) planned; its bottom and trays done, its top printing. Returns the printer."""
    from backend.app.services import products

    await _order(async_client, ammo, notes="shop")
    items = await _queue(db_session)
    pinned = next(i for i in items if i.library_file_id == ammo.files["top"])
    printer = pinned.printer_id or (await db_session.get(QueueReservation, pinned.id)).printer_id
    for item in items:
        item.printer_id = printer
        item.status = "printing" if item.library_file_id == ammo.files["top"] else "completed"
    await db_session.commit()
    await products.after_queue_items_changed(db_session, [item.id for item in items])
    await db_session.commit()
    return printer


async def _labels(async_client: AsyncClient, db_session, ammo) -> tuple[dict[str, list[int]], list[str]]:
    """Order label -> the plate files queued for it, and the labels of the print under way."""
    tags = (await async_client.get("/api/v1/products/order-tags")).json()
    queued: dict[str, list[int]] = {}
    for item in await _queue(db_session):
        for tag in tags["items"].get(str(item.id), {}).get("orders", []):
            queued.setdefault(tag["label"], []).append(item.library_file_id)
    printing = [t["label"] for entry in tags["printers"].values() for t in entry["orders"]]
    return queued, printing


async def _parts_ready(async_client: AsyncClient, ammo) -> dict[str, dict[str, int]]:
    online, status = _live(ammo.connected)
    with online, status:
        detail = (await async_client.get(f"/api/v1/products/{ammo.id}")).json()
    names = {v: k for k, v in ammo.parts.items()}
    return {
        o["notes"]: {names[p["part_id"]]: p["ready"] for p in o["parts"]}
        for o in detail["orders"]
        if o["status"] == "open"
    }


async def test_a_new_order_due_sooner_gets_a_whole_box_and_the_older_one_keeps_its_parts(
    async_client: AsyncClient, db_session, ammo
):
    await _shop_order_under_way(async_client, db_session, ammo)
    due = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    await _order(async_client, ammo, notes="allegro", due_date=due)

    queued, printing = await _labels(async_client, db_session, ammo)
    # The top printing is still the shop order's; the new order gets a top, a bottom and two trays.
    assert printing == ["shop"]
    assert sorted(queued) == ["allegro"]
    files = queued["allegro"]
    assert files.count(ammo.files["top"]) == 1 and files.count(ammo.files["bottom"]) == 1
    assert files.count(ammo.files["tray"]) == 2
    ready = await _parts_ready(async_client, ammo)
    assert ready["shop"] == {"Top": 0, "Bottom": 1, "Tray": 2}
    assert ready["allegro"] == {"Top": 0, "Bottom": 0, "Tray": 0}

    db_session.expire_all()
    shop = (await db_session.execute(select(ProductOrder).where(ProductOrder.notes == "shop"))).scalar_one()
    assert set(shop.kept) == {"stock", "jobs"}


async def test_an_order_late_without_what_another_has_takes_it_and_the_other_prints_again(
    async_client: AsyncClient, db_session, ammo
):
    await _shop_order_under_way(async_client, db_session, ammo)
    # Due before a new box can be printed: without the shop order's box it would be late.
    due = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    await _order(async_client, ammo, notes="allegro", due_date=due)

    queued, printing = await _labels(async_client, db_session, ammo)
    assert printing == ["allegro"]
    assert sorted(queued) == ["shop"]
    ready = await _parts_ready(async_client, ammo)
    assert ready["allegro"] == {"Top": 0, "Bottom": 1, "Tray": 2}
    assert ready["shop"] == {"Top": 0, "Bottom": 0, "Tray": 0}

    db_session.expire_all()
    rows = {o.notes: o for o in (await db_session.execute(select(ProductOrder))).scalars()}
    took = rows["allegro"].kept["took"]
    assert took == {
        str(rows["shop"].id): {str(ammo.parts["Bottom"]): 1, str(ammo.parts["Tray"]): 2, str(ammo.parts["Top"]): 1}
    }
    # The order's dialog says so: from whom, what, and what prints for that order now.
    online, status = _live(ammo.connected)
    with online, status:
        response = await async_client.get(f"/api/v1/products/orders/{rows['allegro'].id}/taken")
    assert response.status_code == 200, response.text
    [entry] = response.json()
    assert entry["product_order_id"] == rows["shop"].id and entry["label"] == "shop"
    assert {p["name"]: p["pieces"] for p in entry["parts"]} == {"Top": 1, "Bottom": 1, "Tray": 2}
    assert sorted(p["library_file_id"] for p in entry["plates"]) == sorted(queued["shop"])
    assert all(p["status"] == "planned" for p in entry["plates"])
    # The shop order took nothing.
    response = await async_client.get(f"/api/v1/products/orders/{rows['shop'].id}/taken")
    assert response.json() == []
