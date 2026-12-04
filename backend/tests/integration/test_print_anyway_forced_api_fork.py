"""Start with Print Anyway says at once when it cannot get past a forced colour (fork).

See print_scheduler.print_anyway_blockers.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.models.print_queue import PrintQueueItem

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

BLOCKERS = "backend.app.services.print_scheduler.scheduler.print_anyway_blockers"


async def _staged(db_session, printer_factory) -> PrintQueueItem:
    printer = await printer_factory(model="H2S")
    item = PrintQueueItem(status="pending", position=1, printer_id=printer.id, manual_start=True)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def test_print_anyway_past_a_forced_colour_with_no_tray_is_refused(
    async_client: AsyncClient, db_session, printer_factory
):
    item = await _staged(db_session, printer_factory)
    with patch(BLOCKERS, AsyncMock(return_value=["PETG #DCDB4E"])):
        response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert (detail["code"], detail["missing"]) == ("forced_filament_missing", ["PETG #DCDB4E"])
    await db_session.refresh(item)
    assert (item.manual_start, item.skip_filament_check) == (True, False)


async def test_print_anyway_goes_ahead_when_nothing_is_in_the_way(
    async_client: AsyncClient, db_session, printer_factory
):
    item = await _staged(db_session, printer_factory)
    check = AsyncMock(return_value=[])
    with patch(BLOCKERS, check):
        response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")

    assert response.status_code == 200, response.text
    assert response.json()["skip_filament_check"] is True
    check.assert_awaited_once()
    # A failing check never breaks Start: the scheduler holds the item again if need be.
    item = await _staged(db_session, printer_factory)
    with patch(BLOCKERS, AsyncMock(side_effect=RuntimeError("boom"))):
        response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")
    assert response.status_code == 200


MAPPING = "backend.app.services.print_scheduler.scheduler.print_anyway_mapping"


async def test_print_anyway_saves_the_trays_it_was_judged_on(async_client: AsyncClient, db_session, printer_factory):
    """004: held with [2] (green in A3), green in A2 a day later. Start judged the
    move, dispatch sent the stored [2]; now dispatch gets what Start judged."""
    item = await _staged(db_session, printer_factory)
    item.ams_mapping = "[2]"
    item.filament_short = True
    await db_session.commit()
    check = AsyncMock(return_value=[])
    with patch(MAPPING, AsyncMock(return_value=[1])), patch(BLOCKERS, check):
        response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")

    assert response.status_code == 200, response.text
    assert check.await_args.args[2] == [1]
    await db_session.refresh(item)
    assert (item.ams_mapping, item.skip_filament_check, item.filament_short) == ("[1]", True, False)


async def test_print_anyway_keeps_the_stored_trays_when_there_is_no_saying(
    async_client: AsyncClient, db_session, printer_factory
):
    item = await _staged(db_session, printer_factory)
    item.ams_mapping = "[2]"
    await db_session.commit()
    for mapping in (None, [-1]):
        with patch(MAPPING, AsyncMock(return_value=mapping)), patch(BLOCKERS, AsyncMock(return_value=[])):
            response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")
        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert item.ams_mapping == "[2]"
        item.manual_start = True
        await db_session.commit()


async def test_refused_print_anyway_saves_no_trays(async_client: AsyncClient, db_session, printer_factory):
    item = await _staged(db_session, printer_factory)
    item.ams_mapping = "[2]"
    await db_session.commit()
    with patch(MAPPING, AsyncMock(return_value=[-1])), patch(BLOCKERS, AsyncMock(return_value=["PETG #408002"])):
        response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")

    assert response.status_code == 409
    await db_session.refresh(item)
    assert item.ams_mapping == "[2]"
