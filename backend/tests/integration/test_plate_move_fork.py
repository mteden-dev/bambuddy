"""Moving a plate of the plan's to another printer, of any model; matched parts moved by hand (fork).

See services/plate_move.py and products.settle_moved_pairs.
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


@pytest.fixture
async def farm(async_client: AsyncClient, db_session, printer_factory):
    """Three P1S, one H2S and an A1 nothing is sliced for; a box (lid and base matched, a tray).

    P1S plates print one part each; the H2S has a plate per part and one printing the whole box.
    """
    a = await printer_factory(name="003", model="P1S")
    b = await printer_factory(name="005", model="P1S")
    c = await printer_factory(name="004", model="P1S")
    h = await printer_factory(name="006 BigBoy", model="H2S")
    x = await printer_factory(name="A1", model="A1")
    files = {}
    for part, seconds in (("lid", 2 * H), ("base", 2 * H), ("tray", 1 * H)):
        files[("P1S", part)] = await _file(db_session, f"{part}", "P1S", seconds)
        files[("H2S", part)] = await _file(db_session, f"H2S.{part}", "H2S", int(seconds * 0.8))
    files[("H2S", "whole")] = await _file(db_session, "H2S.whole", "H2S", 5 * H)
    index = {"lid": 0, "base": 1, "tray": 2}
    plates = [
        {"library_file_id": file_id, "pieces": [{"part": index[part], "pieces": 1}]}
        for (_, part), file_id in files.items()
        if part != "whole"
    ]
    plates.append(
        {
            "library_file_id": files[("H2S", "whole")],
            "pieces": [{"part": 0, "pieces": 1}, {"part": 1, "pieces": 1}, {"part": 2, "pieces": 1}],
        }
    )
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
    return SimpleNamespace(id=product["id"], a=a.id, b=b.id, c=c.id, h=h.id, x=x.id, parts=parts, files=files)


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
    """An open order planned by nobody yet (the tests lay out the queue themselves)."""
    order = ProductOrder(product_id=farm.id, quantity=quantity, status="open")
    db_session.add(order)
    await db_session.commit()
    return order.id


async def _job(
    db_session,
    farm,
    file: tuple[str, str],
    *,
    printer_id: int,
    planned_on: int,
    status: str,
    position: int,
    pinned: bool = True,
) -> int:
    """A planner job and its queue job: printing on, or waiting pinned to, ``printer_id``."""
    plate = next(
        p
        for p in (await svc.load_product(db_session, farm.id)).plates
        if p.library_file_id == farm.files[file] and len(p.pieces) == 1
    )
    item = PrintQueueItem(
        library_file_id=farm.files[file],
        printer_id=printer_id,
        status="printing" if status == "printing" else "pending",
        position=position,
        print_time_seconds=2 * H,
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
            planned_printer_id=planned_on,
            pinned=pinned,
            status=status,
            pieces={str(p.part_id): p.pieces for p in plate.pieces},
        )
    )
    await db_session.commit()
    return item.id


def _pieces_on(items: list[PrintQueueItem], farm, name: str) -> dict[int, int]:
    """printer id -> waiting jobs printing ``name`` (a P1S or H2S single-part plate)."""
    files = {farm.files[("P1S", name)], farm.files[("H2S", name)]}
    result: dict[int, int] = {}
    for item in items:
        if item.library_file_id in files:
            result[item.printer_id] = result.get(item.printer_id, 0) + 1
    return result


# --- matched parts moved by hand pair on their printer -----------------------------------------


async def test_a_lid_and_base_moved_together_stay_a_set_and_the_other_base_gets_its_lid(
    async_client: AsyncClient, db_session, farm
):
    """The case seen live (a priority order of two boxes, 3.12.2026): the plan put a bottom and its
    top on 004; both were moved to 005 by hand; the other bottom prints on 003. The top 003's bottom needs
    goes on 003, not on the first free printer to pair with 005's bottom."""
    await _order(db_session, farm, 2)
    await _job(db_session, farm, ("P1S", "base"), printer_id=farm.a, planned_on=farm.a, status="printing", position=1)
    await _job(db_session, farm, ("P1S", "base"), printer_id=farm.b, planned_on=farm.c, status="printing", position=2)
    moved_lid = await _job(
        db_session, farm, ("P1S", "lid"), printer_id=farm.b, planned_on=farm.c, status="planned", position=3
    )
    connected = {farm.a, farm.b, farm.c, farm.h}
    result = await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)

    items = await _queue(db_session)
    assert result["held"] == 1
    assert any(i.id == moved_lid and i.printer_id == farm.b for i in items)
    # One more top, on 003 with its bottom; no bottom printed again.
    assert _pieces_on(items, farm, "lid") == {farm.b: 1, farm.a: 1}
    assert _pieces_on(items, farm, "base") == {}
    jobs = {j.queue_item_id: j for j in (await db_session.execute(select(ProductJob))).scalars()}
    assert jobs[moved_lid].pairs_here is True


async def test_a_lid_moved_alone_away_from_its_base_still_pairs_with_it(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    await _job(db_session, farm, ("P1S", "base"), printer_id=farm.a, planned_on=farm.a, status="printing", position=1)
    moved_lid = await _job(
        db_session, farm, ("P1S", "lid"), printer_id=farm.b, planned_on=farm.a, status="planned", position=2
    )
    result = await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, {farm.a, farm.b, farm.c})
    items = await _queue(db_session)
    assert result["held"] == 1
    # Moved knowingly: no lid or base printed again for it.
    assert _pieces_on(items, farm, "lid") == {farm.b: 1}
    assert _pieces_on(items, farm, "base") == {}
    job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == moved_lid))).scalar_one()
    assert job.pairs_here is False


# --- moving a plate to another printer ----------------------------------------------------------


async def _plan_on_h2s(async_client: AsyncClient, db_session, farm, quantity: int = 1) -> list[PrintQueueItem]:
    """An order planned while only the H2S works: everything on its plates."""
    await _post(async_client, f"/api/v1/products/{farm.id}/orders", {"quantity": quantity}, {farm.h})
    items = await _queue(db_session)
    assert items and all(
        i.library_file_id in {f for (model, _), f in farm.files.items() if model == "H2S"} for i in items
    )
    return items


async def test_an_h2s_lid_moved_to_a_p1s_becomes_the_p1s_plate_and_takes_its_base_along(
    async_client: AsyncClient, db_session, farm
):
    items = await _plan_on_h2s(async_client, db_session, farm)
    lid = next(i for i in items if i.library_file_id == farm.files[("H2S", "lid")])
    connected = {farm.a, farm.h}

    options = await _get(async_client, f"/api/v1/products/queue-items/{lid.id}/move-options", connected)
    assert options["movable"] is True
    assert options["printer_id"] == farm.h
    # Its base waits on the same printer: they go together.
    assert sorted(p["name"] for p in options["pieces"]) == ["Bottom", "Top"]
    assert len(options["jobs"]) == 2
    targets = {t["printer_id"]: t for t in options["targets"]}
    assert targets[farm.h]["reason"] == "current"
    assert targets[farm.x] == {**targets[farm.x], "allowed": False, "reason": "no_plate"}
    to_a = targets[farm.a]
    assert to_a["allowed"] and to_a["swap"] and not to_a["split"] and to_a["pairs"] == "here"
    assert sorted(p["library_file_id"] for p in to_a["plates"]) == sorted(
        [farm.files[("P1S", "lid")], farm.files[("P1S", "base")]]
    )
    assert to_a["surplus"] == []

    result = await _post(async_client, f"/api/v1/products/queue-items/{lid.id}/move", {"printer_id": farm.a}, connected)
    assert len(result["moved"]) == 2 and len(result["removed"]) == 2
    items = await _queue(db_session)
    on_a = [i for i in items if i.printer_id == farm.a]
    assert sorted(i.library_file_id for i in on_a) == sorted([farm.files[("P1S", "lid")], farm.files[("P1S", "base")]])
    # Nothing of another model on a printer, and no lid or base left on the H2S.
    assert _pieces_on(items, farm, "lid") == {farm.a: 1}
    assert _pieces_on(items, farm, "base") == {farm.a: 1}
    jobs = list((await db_session.execute(select(ProductJob).where(ProductJob.status == "planned"))).scalars())
    moved = [j for j in jobs if j.queue_item_id in result["moved"]]
    assert all(j.planned_printer_id == farm.h and j.printer_id == farm.a and j.pinned for j in moved)
    assert all(j.pairs_here for j in moved)

    # The next plans keep them where they were put.
    await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    items = await _queue(db_session)
    assert {i.id for i in items if i.printer_id == farm.a} == set(result["moved"])


async def test_a_lid_whose_base_is_printing_moves_alone_and_pairs_with_the_base_on_its_printer(
    async_client: AsyncClient, db_session, farm
):
    """The 006 top to 003, where its bottom prints: only the top moves, as the P1S top."""
    await _order(db_session, farm, 1)
    await _job(db_session, farm, ("P1S", "base"), printer_id=farm.a, planned_on=farm.a, status="printing", position=1)
    h2s_lid = await _job(
        db_session, farm, ("H2S", "lid"), printer_id=farm.h, planned_on=farm.h, status="planned", position=2
    )
    connected = {farm.a, farm.b, farm.h}
    options = await _get(async_client, f"/api/v1/products/queue-items/{h2s_lid}/move-options", connected)
    targets = {t["printer_id"]: t for t in options["targets"]}
    assert len(options["jobs"]) == 1
    assert targets[farm.a]["pairs"] == "here"
    assert targets[farm.b]["pairs"] == "elsewhere"

    result = await _post(
        async_client, f"/api/v1/products/queue-items/{h2s_lid}/move", {"printer_id": farm.a}, connected
    )
    items = await _queue(db_session)
    [moved] = result["moved"]
    assert any(
        i.id == moved and i.printer_id == farm.a and i.library_file_id == farm.files[("P1S", "lid")] for i in items
    )
    assert _pieces_on(items, farm, "lid") == {farm.a: 1}
    assert _pieces_on(items, farm, "base") == {}


async def test_a_whole_box_plate_moved_to_a_p1s_splits_into_its_plates(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    plate = next(
        p
        for p in (await svc.load_product(db_session, farm.id)).plates
        if p.library_file_id == farm.files[("H2S", "whole")]
    )
    item = PrintQueueItem(library_file_id=plate.library_file_id, printer_id=farm.h, status="pending", position=1)
    db_session.add(item)
    await db_session.flush()
    await db_session.refresh(item, ["created_at"])
    db_session.add(
        ProductJob(
            product_id=farm.id,
            product_plate_id=plate.id,
            queue_item_id=item.id,
            item_created_at=item.created_at,
            printer_id=farm.h,
            planned_printer_id=farm.h,
            pinned=True,
            status="planned",
            pieces={str(p.part_id): p.pieces for p in plate.pieces},
        )
    )
    await db_session.commit()
    connected = {farm.a, farm.h}
    options = await _get(async_client, f"/api/v1/products/queue-items/{item.id}/move-options", connected)
    to_a = next(t for t in options["targets"] if t["printer_id"] == farm.a)
    assert to_a["allowed"] and to_a["split"] and len(to_a["plates"]) == 3
    assert to_a["duration_s"] == 5 * H

    result = await _post(
        async_client, f"/api/v1/products/queue-items/{item.id}/move", {"printer_id": farm.a}, connected
    )
    assert len(result["moved"]) == 3
    items = await _queue(db_session)
    assert {i.library_file_id for i in items if i.printer_id == farm.a} == {
        farm.files[("P1S", part)] for part in ("lid", "base", "tray")
    }
    assert not any(i.library_file_id == farm.files[("H2S", "whole")] for i in items)


async def test_a_printer_without_plates_for_the_pieces_or_refused_by_the_guard_changes_nothing(
    async_client: AsyncClient, db_session, farm
):
    items = await _plan_on_h2s(async_client, db_session, farm)
    lid = next(i for i in items if i.library_file_id == farm.files[("H2S", "lid")])
    before = sorted((i.id, i.printer_id, i.library_file_id) for i in items)
    connected = {farm.a, farm.h, farm.x}

    online, state = _live(connected)
    with online, state:
        response = await async_client.post(f"/api/v1/products/queue-items/{lid.id}/move", json={"printer_id": farm.x})
    assert response.status_code == 400

    from backend.app.services import printer_model_guard

    async def refuse(db, *, printer_id, archive_id, library_file_id):
        return "Sliced for another model"

    with patch.object(printer_model_guard, "queue_job_refusal_async", side_effect=refuse):
        options = await _get(async_client, f"/api/v1/products/queue-items/{lid.id}/move-options", connected)
        to_a = next(t for t in options["targets"] if t["printer_id"] == farm.a)
        assert (to_a["allowed"], to_a["reason"], to_a["detail"]) == (False, "guard", "Sliced for another model")
        online, state = _live(connected)
        with online, state:
            response = await async_client.post(
                f"/api/v1/products/queue-items/{lid.id}/move", json={"printer_id": farm.a}
            )
        assert response.status_code == 400
    after = sorted((i.id, i.printer_id, i.library_file_id) for i in await _queue(db_session))
    assert after == before


async def test_a_started_job_cannot_be_moved(async_client: AsyncClient, db_session, farm):
    await _order(db_session, farm, 1)
    printing = await _job(
        db_session, farm, ("P1S", "base"), printer_id=farm.a, planned_on=farm.a, status="printing", position=1
    )
    options = await _get(async_client, f"/api/v1/products/queue-items/{printing}/move-options", {farm.a})
    assert options["movable"] is False and options["reason"] == "not_planned"
    await _post(
        async_client, f"/api/v1/products/queue-items/{printing}/move", {"printer_id": farm.b}, {farm.a}, status=409
    )


async def test_a_queue_job_of_no_product_plate_has_no_move_options(async_client: AsyncClient, db_session, farm):
    other = await _file(db_session, "benchy", "P1S", H)
    item = PrintQueueItem(library_file_id=other, printer_id=farm.a, status="pending", position=1)
    db_session.add(item)
    await db_session.commit()
    online, state = _live({farm.a})
    with online, state:
        response = await async_client.get(f"/api/v1/products/queue-items/{item.id}/move-options")
    assert response.status_code == 404


async def test_a_product_plate_queued_by_hand_moves_alone_and_stays_queued_by_hand(
    async_client: AsyncClient, db_session, farm
):
    """The H2S lid file printed from the library onto the H2S, its plan's base waiting there too:
    moved to a P1S it becomes the P1S lid, still the user's, and the plan's base stays."""
    await _order(db_session, farm, 1)
    base = await _job(
        db_session, farm, ("H2S", "base"), printer_id=farm.h, planned_on=farm.h, status="planned", position=1
    )
    item = PrintQueueItem(library_file_id=farm.files[("H2S", "lid")], printer_id=farm.h, status="pending", position=2)
    db_session.add(item)
    await db_session.commit()
    connected = {farm.a, farm.h}

    options = await _get(async_client, f"/api/v1/products/queue-items/{item.id}/move-options", connected)
    assert (options["movable"], options["by_hand"], len(options["jobs"])) == (True, True, 1)
    result = await _post(
        async_client, f"/api/v1/products/queue-items/{item.id}/move", {"printer_id": farm.a}, connected
    )
    [moved] = result["moved"]
    items = {i.id: i for i in await _queue(db_session)}
    assert items[moved].printer_id == farm.a and items[moved].library_file_id == farm.files[("P1S", "lid")]
    assert items[base].printer_id == farm.h
    job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == moved))).scalar_one()
    assert job.by_hand is True


# --- printer tags: a tag with priority is a preference, a required one refuses -----------------


async def _tray_printer(async_client: AsyncClient, db_session, farm, *, priority: bool) -> None:
    """005 keeps the Tray tag, takes only tagged jobs and (``priority``) gives the tag priority; the
    tray plates (P1S and H2S) are tagged Tray, the lids and bases are not (live: 002, 1.12.2026)."""
    from backend.app.models.library import LibraryFileTag, LibraryTag

    tag = LibraryTag(name="Tray", name_key="tray")
    db_session.add(tag)
    await db_session.flush()
    db_session.add_all([LibraryFileTag(file_id=farm.files[(model, "tray")], tag_id=tag.id) for model in ("P1S", "H2S")])
    await db_session.commit()
    response = await async_client.put(
        f"/api/v1/printer-tags/{farm.b}", json={"tag_ids": [tag.id], "exclusive": True, "priority": priority}
    )
    assert response.status_code == 200, response.text


def _target(options: dict, printer_id: int) -> dict:
    return next(t for t in options["targets"] if t["printer_id"] == printer_id)


async def test_a_tray_moves_off_the_tray_printer_its_tag_only_prefers_and_the_plan_keeps_it(
    async_client: AsyncClient, db_session, farm
):
    """The case seen live (4.12.2026): a tray plate on 002, 001 and 004 idle. With priority the
    Tray tag is a preference: every P1S takes the tray, said to be off the printer trays prefer."""
    await _tray_printer(async_client, db_session, farm, priority=True)
    await _order(db_session, farm, 1)
    tray = await _job(
        db_session, farm, ("P1S", "tray"), printer_id=farm.b, planned_on=farm.b, status="planned", position=1
    )
    connected = {farm.a, farm.b, farm.c, farm.h}

    options = await _get(async_client, f"/api/v1/products/queue-items/{tray}/move-options", connected)
    for other in (farm.a, farm.c):
        target = _target(options, other)
        assert (target["allowed"], target["reason"]) == (True, None)
        assert (target["tag_note"], target["tag_names"], target["tag_printers"]) == ("prefers", ["Tray"], ["005"])
        assert target["swap"] is False
    assert _target(options, farm.b)["reason"] == "current"
    # Never a file of another model: the A1 has no plate, the H2S prints its own tray plate.
    assert (_target(options, farm.x)["allowed"], _target(options, farm.x)["reason"]) == (False, "no_plate")
    h2s = _target(options, farm.h)
    assert h2s["allowed"] is True and [p["library_file_id"] for p in h2s["plates"]] == [farm.files[("H2S", "tray")]]

    result = await _post(async_client, f"/api/v1/products/queue-items/{tray}/move", {"printer_id": farm.a}, connected)
    [moved] = result["moved"]
    items = {i.id: i for i in await _queue(db_session)}
    assert items[moved].printer_id == farm.a and items[moved].library_file_id == farm.files[("P1S", "tray")]
    assert [i.printer_id for i in items.values() if i.library_file_id == farm.files[("P1S", "tray")]] == [farm.a]

    # The next plans keep it where it was put, though the tag prefers 005.
    again = await _post(async_client, f"/api/v1/products/{farm.id}/replan", None, connected)
    assert again["held"] == 1
    items = await _queue(db_session)
    assert [(i.id, i.printer_id) for i in items if i.library_file_id == farm.files[("P1S", "tray")]] == [
        (moved, farm.a)
    ]
    job = (await db_session.execute(select(ProductJob).where(ProductJob.queue_item_id == moved))).scalar_one()
    assert (job.printer_id, job.planned_printer_id) == (farm.a, farm.b)


async def test_without_priority_the_tray_tag_is_required_and_says_which_printer_could_give_it(
    async_client: AsyncClient, db_session, farm
):
    await _tray_printer(async_client, db_session, farm, priority=False)
    await _order(db_session, farm, 1)
    tray = await _job(
        db_session, farm, ("P1S", "tray"), printer_id=farm.b, planned_on=farm.b, status="planned", position=1
    )
    connected = {farm.a, farm.b, farm.c}

    options = await _get(async_client, f"/api/v1/products/queue-items/{tray}/move-options", connected)
    for other in (farm.a, farm.c):
        target = _target(options, other)
        assert (target["allowed"], target["reason"]) == (False, "tags")
        assert (target["tag_note"], target["tag_names"], target["tag_printers"]) == ("missing", ["Tray"], ["005"])
    before = sorted((i.id, i.printer_id) for i in await _queue(db_session))
    await _post(
        async_client, f"/api/v1/products/queue-items/{tray}/move", {"printer_id": farm.a}, connected, status=400
    )
    assert sorted((i.id, i.printer_id) for i in await _queue(db_session)) == before


async def test_a_box_never_moves_onto_the_tray_printer_also_with_priority(async_client: AsyncClient, db_session, farm):
    await _tray_printer(async_client, db_session, farm, priority=True)
    await _order(db_session, farm, 1)
    lid = await _job(
        db_session, farm, ("P1S", "lid"), printer_id=farm.a, planned_on=farm.a, status="planned", position=1
    )
    connected = {farm.a, farm.b, farm.c}

    options = await _get(async_client, f"/api/v1/products/queue-items/{lid}/move-options", connected)
    tray_printer = _target(options, farm.b)
    assert (tray_printer["allowed"], tray_printer["reason"]) == (False, "tags")
    assert (tray_printer["tag_note"], tray_printer["tag_names"]) == ("exclusive", ["Tray"])
    # Another P1S takes the box, and nothing is said of tags there.
    other = _target(options, farm.c)
    assert (other["allowed"], other["tag_note"], other["tag_names"]) == (True, None, [])
    await _post(async_client, f"/api/v1/products/queue-items/{lid}/move", {"printer_id": farm.b}, connected, status=400)
