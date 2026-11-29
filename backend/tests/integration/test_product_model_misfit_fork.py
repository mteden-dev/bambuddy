"""A planner job left on a printer of another model is planned again, not kept (fork).

A job someone moves to another printer is kept there by the plan ("moved by
hand"). One moved onto a printer its file was not sliced for -- possible only
before services/printer_model_guard -- would wait there for ever, as the
scheduler holds it; the plan replaces it with a plate for a printer it fits.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H = 3600


def _live(connected: set[int]):
    from backend.app.services.printer_manager import printer_manager

    idle = SimpleNamespace(state="IDLE", remaining_time=0, progress=0)
    return (
        patch.object(printer_manager, "is_connected", side_effect=lambda pid: pid in connected),
        patch.object(printer_manager, "get_status", side_effect=lambda pid: idle),
    )


async def _file(db_session, name: str, model: str) -> int:
    f = LibraryFile(
        filename=f"{name}.gcode.3mf",
        file_path=f"/test/{name}.gcode.3mf",
        file_size=100,
        file_type="3mf",
        file_metadata={"sliced_for_model": model, "print_time_seconds": 2 * H, "printable_objects": {"1": name}},
    )
    db_session.add(f)
    await db_session.commit()
    return f.id


async def _post(client: AsyncClient, url: str, body: dict | None, connected: set[int]) -> dict:
    online, status = _live(connected)
    with online, status:
        response = await client.post(url, json=body or {})
    assert response.status_code == 200, response.text
    return response.json()


async def _pending(db_session) -> list[PrintQueueItem]:
    db_session.expire_all()
    return list((await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.status == "pending"))).scalars())


async def test_a_p1s_plate_left_on_the_h2s_is_planned_again_on_a_p1s(
    async_client: AsyncClient, db_session, printer_factory
):
    p1s = await printer_factory(name="004", model="P1S")
    h2s = await printer_factory(name="006 BigBoy", model="H2S")
    p1s_id, h2s_id = p1s.id, h2s.id
    lid = await _file(db_session, "lid", "P1S")
    base = await _file(db_session, "base", "P1S")
    response = await async_client.post(
        "/api/v1/products/",
        json={
            "name": "Box",
            "parts": [
                {"name": "Lid", "quantity": 1, "matched": True},
                {"name": "Base", "quantity": 1, "matched": True},
            ],
            "plates": [
                {"library_file_id": lid, "pieces": [{"part": 0, "pieces": 1}]},
                {"library_file_id": base, "pieces": [{"part": 1, "pieces": 1}]},
            ],
        },
    )
    assert response.status_code == 200, response.text
    product_id = response.json()["id"]
    connected = {p1s_id, h2s_id}
    await _post(async_client, f"/api/v1/products/{product_id}/orders", {"quantity": 1}, connected)
    lid_item = next(i for i in await _pending(db_session) if i.library_file_id == lid)
    assert lid_item.printer_id == p1s_id
    lid_item_id = lid_item.id
    # Moved onto the H2S the way it could happen before the guard: around the ORM.
    await db_session.execute(update(PrintQueueItem).where(PrintQueueItem.id == lid_item_id).values(printer_id=h2s_id))
    await db_session.commit()

    result = await _post(async_client, f"/api/v1/products/{product_id}/replan", None, connected)

    assert result["held"] == 0
    pending = await _pending(db_session)
    assert lid_item_id not in {i.id for i in pending}
    models = dict((await db_session.execute(select(Printer.id, Printer.model))).all())
    assert {(i.library_file_id, models[i.printer_id]) for i in pending} == {(lid, "P1S"), (base, "P1S")}
