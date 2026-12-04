"""Splitting a plate of the plan's into smaller plates, each on a printer of its model (fork).

See services/plate_split.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.products import ProductJob, ProductOrder
from backend.app.services import products as svc

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600


def _live(connected: set[int]):
    from backend.app.services.printer_manager import printer_manager

    idle = SimpleNamespace(state="IDLE", remaining_time=0, progress=0)
    return (
        patch.object(printer_manager, "is_connected", side_effect=lambda pid: pid in connected),
        patch.object(printer_manager, "get_status", side_effect=lambda pid: idle),
    )


async def _file(db_session, name: str, model: str, seconds: int) -> int:
    f = LibraryFile(
        filename=f"{name}.gcode.3mf",
        file_path=f"/test/{name}.gcode.3mf",
        file_size=100,
        file_type="3mf",
        file_metadata={"sliced_for_model": model, "print_time_seconds": seconds, "printable_objects": {"1": name}},
    )
    db_session.add(f)
    await db_session.commit()
    return f.id


# Plates: file name, model, seconds, part index -> pieces (0 lid, 1 base, 2 tray).
PLATES = [
    ("H2S.whole", "H2S", 5 * H, {0: 1, 1: 1, 2: 1}),
    ("H2S.set", "H2S", int(3.5 * H), {0: 1, 1: 1}),
    ("H2S.lid", "H2S", int(1.6 * H), {0: 1}),
    ("H2S.base", "H2S", int(1.6 * H), {1: 1}),
    ("H2S.tray", "H2S", int(0.8 * H), {2: 1}),
    ("lid", "P1S", 2 * H, {0: 1}),
    ("lid_x2", "P1S", int(3.5 * H), {0: 2}),
    ("base", "P1S", 2 * H, {1: 1}),
    ("tray", "P1S", 1 * H, {2: 1}),
    ("A1.set", "A1", 4 * H, {0: 1, 1: 1}),
]


@pytest.fixture
async def farm(async_client: AsyncClient, db_session, printer_factory):
    """Two P1S, an H2S and an A1; a box (lid and base matched, a tray) with plates of several sizes."""
    a = await printer_factory(name="003", model="P1S")
    b = await printer_factory(name="005", model="P1S")
    h = await printer_factory(name="006 BigBoy", model="H2S")
    x = await printer_factory(name="A1", model="A1")
    files = {}
    plates = []
    for name, model, seconds, pieces in PLATES:
        files[name] = await _file(db_session, name, model, seconds)
        plates.append({"library_file_id": files[name], "pieces": [{"part": p, "pieces": n} for p, n in pieces.items()]})
    body = {
        "name": "Box .223",
        "parts": [
            {"name": "Top", "quantity": 1, "matched": True},
            {"name": "Bottom", "quantity": 1, "matched": True},
            {"name": "Tray", "quantity": 1, "matched": False},
        ],
        "plates": plates,
    }
    response = await async_client.post("/api/v1/products/", json=body)
    assert response.status_code == 200, response.text
    product = response.json()
    parts = {p["name"]: p["id"] for p in product["parts"]}
    return SimpleNamespace(id=product["id"], a=a.id, b=b.id, h=h.id, x=x.id, parts=parts, files=files)


async def _post(client: AsyncClient, url: str, body: dict | None, connected: set[int], status: int = 200):
    online, state = _live(connected)
    with online, state:
        response = await client.post(url, json=body or {})
    assert response.status_code == status, response.text
    return response.json()


async def _get(client: AsyncClient, url: str, connected: set[int]):
    online, state = _live(connected)
    with online, state:
        response = await client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


async def _queue(db_session) -> list[PrintQueueItem]:
    db_session.expire_all()
    rows = await db_session.execute(
        select(PrintQueueItem).where(PrintQueueItem.status == "pending").order_by(PrintQueueItem.position)
    )
    return list(rows.scalars())


async def _order(db_session, farm, quantity: int) -> int:
    order = ProductOrder(product_id=farm.id, quantity=quantity, status="open")
    db_session.add(order)
    await db_session.commit()
    return order.id


async def _job(db_session, farm, file: str, *, printer_id: int, status: str = "planned", position: int = 1) -> int:
    """A planner job and its queue job printing ``file``'s plate, waiting (or printing) on ``printer_id``."""
    plate = next(
        p for p in (await svc.load_product(db_session, farm.id)).plates if p.library_file_id == farm.files[file]
    )
    item = PrintQueueItem(
        library_file_id=farm.files[file],
        printer_id=printer_id,
        status="printing" if status == "printing" else "pending",
        position=position,
        print_time_seconds=svc.plate_duration(plate),
    )
    db_session.add(item)
    await db_session.flush()
    await db_session.refresh(item, ["created_at"])
    db_session.add(
        ProductJob(
            product_id=farm.id,
            product_plate_id=plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=printer_id,
            planned_printer_id=printer_id,
            pinned=True,
            status=status,
            pieces={str(p.part_id): p.pieces for p in plate.pieces},
        )
    )
    await db_session.commit()
    return item.id


def _files(farm, way: dict) -> list[str]:
    names = {file_id: name for name, file_id in farm.files.items()}
    return sorted(names[p["library_file_id"]] for p in way["plates"])


def _body(way: dict, printers: list[int] | None = None) -> dict:
    return {
        "plates": [
            {"plate_id": p["plate_id"], "printer_id": printers[i] if printers else p["printers"][0]}
            for i, p in enumerate(way["plates"])
        ]
    }


async def test_a_whole_box_plate_offers_a_set_and_its_tray_then_every_part_on_its_own(
    async_client: AsyncClient, db_session, farm
):
    await _order(db_session, farm, 1)
    whole = await _job(db_session, farm, "H2S.whole", printer_id=farm.h)
    options = await _get(async_client, f"/api/v1/products/queue-items/{whole}/split-options", {farm.h})
    assert options["splittable"] is True and options["reason"] is None
    assert options["printer_id"] == farm.h and options["model"] == "H2S"
    assert sorted(p["name"] for p in options["pieces"]) == ["Bottom", "Top", "Tray"]
    assert [_files(farm, way) for way in options["splits"]] == [
        ["H2S.set", "H2S.tray"],
        ["H2S.base", "H2S.lid", "H2S.tray"],
    ]
    # Only its own model: the one H2S, never a P1S or the A1.
    assert all(p["printers"] == [farm.h] for way in options["splits"] for p in way["plates"])
    assert [p["id"] for p in options["printers"]] == [farm.h]
    assert options["splits"][0]["surplus"] == []
    assert options["sets"] == [
        {
            "product": "Box .223",
            "parts": [{"part_id": farm.parts["Top"], "per_unit": 1}, {"part_id": farm.parts["Bottom"], "per_unit": 1}],
        }
    ]


async def test_a_split_plate_stays_split_through_the_next_plans(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    whole = await _job(db_session, farm, "H2S.whole", printer_id=farm.h)
    connected = {farm.h}
    options = await _get(async_client, f"/api/v1/products/queue-items/{whole}/split-options", connected)
    way = options["splits"][0]

    result = await _post(async_client, f"/api/v1/products/queue-items/{whole}/split", _body(way), connected)
    assert result["removed"] == [whole] and len(result["split"]) == 2
    items = await _queue(db_session)
    assert sorted((i.id, i.printer_id) for i in items) == sorted((i, farm.h) for i in result["split"])
    assert sorted(i.library_file_id for i in items) == sorted([farm.files["H2S.set"], farm.files["H2S.tray"]])
    jobs = list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())
    assert all(j.split_by_hand and j.printer_id == farm.h and j.planned_printer_id == farm.h for j in jobs)
    # The set plate prints matched parts: pinned as such; the tray is not.
    pinned = {j.queue_item_id: j.pinned for j in jobs}
    assert sorted(pinned.values()) == [False, True]
    job_id = jobs[0].id

    # A plan prints on the fewest plates: without the split kept it would print the whole plate again.
    replanned = await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    assert replanned["held"] == 2
    assert {i.id for i in await _queue(db_session)} == set(result["split"])

    # The order plates say so, and take no preferred printer.
    plates = await _get(async_client, f"/api/v1/products/{farm.id}", connected)
    assert all(job["split"] for job in plates["jobs"] if job["status"] == "planned")
    online, state = _live(connected)
    with online, state:
        response = await async_client.put(f"/api/v1/products/jobs/{job_id}/preference", json={"printer_id": None})
    assert response.status_code == 409
    assert response.json()["detail"] == "The plate was split by hand: it stays where it was put"


async def test_two_lids_split_over_two_printers_and_the_moved_one_counts_as_moved(
    async_client: AsyncClient, db_session, farm
):
    await _order(db_session, farm, 2)
    lids = await _job(db_session, farm, "lid_x2", printer_id=farm.a)
    connected = {farm.a, farm.b}
    options = await _get(async_client, f"/api/v1/products/queue-items/{lids}/split-options", connected)
    [way] = options["splits"]
    assert _files(farm, way) == ["lid", "lid"]
    # Its own printer first, then the other P1S; never a printer of another model.
    assert all(p["printers"] == [farm.a, farm.b] for p in way["plates"])

    result = await _post(
        async_client, f"/api/v1/products/queue-items/{lids}/split", _body(way, [farm.a, farm.b]), connected
    )
    items = {i.id: i for i in await _queue(db_session)}
    assert sorted(items[i].printer_id for i in result["split"]) == sorted([farm.a, farm.b])
    jobs = {
        j.queue_item_id: j
        for j in (await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars()
    }
    on_b = next(jobs[i] for i in result["split"] if items[i].printer_id == farm.b)
    assert on_b.planned_printer_id == farm.a and on_b.split_by_hand

    # The plan keeps both where they were put and plans the rest around them.
    await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    items = {i.id: i for i in await _queue(db_session)}
    assert all(i in items for i in result["split"])
    assert sorted(items[i].printer_id for i in result["split"]) == sorted([farm.a, farm.b])


async def test_a_product_plate_queued_by_hand_splits_and_its_plates_stay_queued_by_hand(
    async_client: AsyncClient, db_session, farm
):
    """The two-lid file printed from the library onto 003, no order behind it (seen live, 4.12.2026):
    it splits like a plate of the plan's, and the plates stay the user's, kept with no order."""
    item = PrintQueueItem(library_file_id=farm.files["lid_x2"], printer_id=farm.a, status="pending", position=1)
    db_session.add(item)
    await db_session.commit()
    connected = {farm.a, farm.b}

    options = await _get(async_client, f"/api/v1/products/queue-items/{item.id}/split-options", connected)
    assert options["splittable"] is True and options["reason"] is None
    [way] = options["splits"]
    assert _files(farm, way) == ["lid", "lid"]
    result = await _post(
        async_client, f"/api/v1/products/queue-items/{item.id}/split", _body(way, [farm.a, farm.b]), connected
    )
    jobs = list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())
    assert sorted(j.queue_item_id for j in jobs) == sorted(result["split"])
    assert all(j.by_hand and j.split_by_hand for j in jobs)

    # No order needs them: the plan keeps them anyway, as anything queued by hand.
    await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    items = {i.id: i for i in await _queue(db_session)}
    assert sorted(items[i].printer_id for i in result["split"]) == sorted([farm.a, farm.b])


async def test_a_plate_of_one_piece_or_without_smaller_plates_cannot_be_split(
    async_client: AsyncClient, db_session, farm
):
    await _order(db_session, farm, 1)
    lid = await _job(db_session, farm, "lid", printer_id=farm.a)
    options = await _get(async_client, f"/api/v1/products/queue-items/{lid}/split-options", {farm.a, farm.x})
    assert (options["splittable"], options["reason"], options["splits"]) == (False, "one_piece", [])

    a1_set = await _job(db_session, farm, "A1.set", printer_id=farm.x, position=2)
    options = await _get(async_client, f"/api/v1/products/queue-items/{a1_set}/split-options", {farm.a, farm.x})
    # No A1 plate prints a lid or a base alone: P1S plates are not for the A1.
    assert (options["splittable"], options["reason"]) == (False, "no_smaller")
    await _post(
        async_client,
        f"/api/v1/products/queue-items/{a1_set}/split",
        {
            "plates": [
                {"plate_id": 1, "printer_id": farm.x},
                {"plate_id": 2, "printer_id": farm.x},
            ]
        },
        {farm.x},
        status=400,
    )


async def test_the_guard_or_a_wrong_printer_or_plates_change_nothing(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    whole = await _job(db_session, farm, "H2S.whole", printer_id=farm.h)
    connected = {farm.a, farm.h}
    before = sorted((i.id, i.printer_id, i.library_file_id) for i in await _queue(db_session))
    options = await _get(async_client, f"/api/v1/products/queue-items/{whole}/split-options", connected)
    way = options["splits"][0]

    # A P1S for an H2S plate.
    await _post(
        async_client,
        f"/api/v1/products/queue-items/{whole}/split",
        _body(way, [farm.a, farm.h]),
        connected,
        status=400,
    )
    # Plates that are not a way to split it (the set twice: no tray, two lids and bases).
    set_plate = way["plates"][0] if _files(farm, {"plates": way["plates"][:1]}) == ["H2S.set"] else way["plates"][1]
    twice = {"plates": [{"plate_id": set_plate["plate_id"], "printer_id": farm.h}] * 2}
    response = await _post(async_client, f"/api/v1/products/queue-items/{whole}/split", twice, connected, status=400)
    assert response["detail"] == "Those plates do not print this plate's pieces"

    from backend.app.services import printer_model_guard

    async def refuse(db, *, printer_id, archive_id, library_file_id):
        return "Sliced for another model"

    with patch.object(printer_model_guard, "queue_job_refusal_async", side_effect=refuse):
        options = await _get(async_client, f"/api/v1/products/queue-items/{whole}/split-options", connected)
        assert (options["splittable"], options["reason"]) == (False, "no_smaller")
        await _post(async_client, f"/api/v1/products/queue-items/{whole}/split", _body(way), connected, status=400)
    after = sorted((i.id, i.printer_id, i.library_file_id) for i in await _queue(db_session))
    assert after == before


async def test_a_started_job_cannot_be_split(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    printing = await _job(db_session, farm, "H2S.whole", printer_id=farm.h, status="printing")
    options = await _get(async_client, f"/api/v1/products/queue-items/{printing}/split-options", {farm.h})
    assert (options["splittable"], options["reason"]) == (False, "not_planned")


# --- assigning a plate to an order (services/plate_order.py) ------------------------------------


async def _orders(db_session, farm) -> tuple[int, int]:
    """Order A due tomorrow, order B the day after: A shares the pieces first."""
    from datetime import datetime, timedelta

    soon = datetime.utcnow() + timedelta(days=1)
    a = ProductOrder(product_id=farm.id, quantity=1, status="open", due_date=soon)
    b = ProductOrder(product_id=farm.id, quantity=1, status="open", due_date=soon + timedelta(days=1))
    db_session.add_all([a, b])
    await db_session.commit()
    return a.id, b.id


async def _tags(async_client: AsyncClient, connected: set[int]) -> dict[int, list[int]]:
    tags = await _get(async_client, "/api/v1/products/order-tags", connected)
    return {int(k): [o["product_order_id"] for o in v["orders"]] for k, v in tags["items"].items()}


async def test_a_plate_printing_for_order_a_assigned_to_order_b_serves_b_and_closes_b_once_printed(
    async_client: AsyncClient, db_session, farm
):
    a, b = await _orders(db_session, farm)
    first = await _job(db_session, farm, "H2S.whole", printer_id=farm.h, position=1)
    second = await _job(db_session, farm, "H2S.whole", printer_id=farm.h, position=2)
    connected = {farm.h}
    assert await _tags(async_client, connected) == {first: [a], second: [b]}

    options = await _get(async_client, f"/api/v1/products/queue-items/{first}/order-options", connected)
    assert options["assignable"] is True and options["for_order_id"] is None
    assert [o["product_order_id"] for o in options["orders"]] == [a, b]
    assert [o["product_order_id"] for o in options["serving"]] == [a]

    online, state = _live(connected)
    with online, state:
        response = await async_client.put(f"/api/v1/products/queue-items/{first}/order", json={"order_id": b})
    assert response.status_code == 200, response.text
    # The first plate prints for B now and the plan keeps it; the plan's other plates print for A.
    tags = await _tags(async_client, connected)
    assert tags.pop(first) == [b]
    assert tags and all(served == [a] for served in tags.values())
    assert first in {i.id for i in await _queue(db_session)}

    # Printed: its pieces close B, not A (due sooner), and stay B's.
    job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == first))).scalar_one()
    job.status = "done"
    item = await db_session.get(PrintQueueItem, first)
    item.status = "completed"
    await db_session.commit()
    await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    db_session.expire_all()
    statuses = {o.id: o.status for o in (await db_session.execute(select(ProductOrder))).scalars()}
    assert statuses == {a: "open", b: "done"}


async def test_a_plate_queued_by_hand_counts_for_the_order_it_is_assigned_to(
    async_client: AsyncClient, db_session, farm
):
    a, _ = await _orders(db_session, farm)
    item = PrintQueueItem(library_file_id=farm.files["H2S.whole"], printer_id=farm.h, status="pending", position=1)
    db_session.add(item)
    await db_session.commit()
    item_id = item.id
    connected = {farm.h}
    options = await _get(async_client, f"/api/v1/products/queue-items/{item_id}/order-options", connected)
    # Plates printed by hand do not count by default: it prints for nobody.
    assert (options["by_hand"], options["counted"], options["serving"]) == (True, False, [])

    online, state = _live(connected)
    with online, state:
        response = await async_client.put(f"/api/v1/products/queue-items/{item_id}/order", json={"order_id": a})
        assert response.status_code == 200, response.text
        assert (await _tags(async_client, connected))[item_id] == [a]
        job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == item_id))).scalar_one()
        assert (job.for_order_id, job.counted, job.by_hand) == (a, True, True)

        # Taken off the order it counts as plates printed by hand do: not at all.
        response = await async_client.put(f"/api/v1/products/queue-items/{item_id}/order", json={"order_id": None})
        assert response.status_code == 200, response.text
    db_session.expire_all()
    job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == item_id))).scalar_one()
    assert (job.for_order_id, job.counted) == (None, False)


async def test_a_plate_cannot_go_to_an_order_of_another_product_and_a_split_keeps_its_order(
    async_client: AsyncClient, db_session, farm
):
    a, b = await _orders(db_session, farm)
    other = await async_client.post(
        "/api/v1/products/", json={"name": "Other", "parts": [{"name": "P", "quantity": 1}]}
    )
    foreign = ProductOrder(product_id=other.json()["id"], quantity=1, status="open")
    db_session.add(foreign)
    await db_session.commit()
    whole = await _job(db_session, farm, "H2S.whole", printer_id=farm.h)
    connected = {farm.h}
    online, state = _live(connected)
    with online, state:
        response = await async_client.put(f"/api/v1/products/queue-items/{whole}/order", json={"order_id": foreign.id})
        assert response.status_code == 400
        assert response.json()["detail"] == "The order is not an open order of this plate's product"
        response = await async_client.put(f"/api/v1/products/queue-items/{whole}/order", json={"order_id": b})
        assert response.status_code == 200

    options = await _get(async_client, f"/api/v1/products/queue-items/{whole}/split-options", connected)
    result = await _post(
        async_client, f"/api/v1/products/queue-items/{whole}/split", _body(options["splits"][0]), connected
    )
    jobs = list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())
    split = [j for j in jobs if j.queue_item_id in result["split"]]
    assert len(split) == 2 and all(j.for_order_id == b and j.split_by_hand for j in split)
    tags = await _tags(async_client, connected)
    assert all(tags[i] == [b] for i in result["split"])
