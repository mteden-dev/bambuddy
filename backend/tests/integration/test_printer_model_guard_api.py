"""The queue routes never pin a job to a printer of another model (fork, services/printer_model_guard).

Create, edit and bulk edit answer before the write; the flush guard behind
them answers 400 for any other route that would try.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import insert

from backend.app.models.print_queue import PrintQueueItem

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

H2S_FILE = {"print_name": "H2S part", "sliced_for_model": "H2S"}


@pytest.fixture
def library_file_factory(db_session):
    counter = [0]

    async def _create(**kwargs):
        from backend.app.models.library import LibraryFile

        counter[0] += 1
        lib = LibraryFile(
            filename=f"part_{counter[0]}.gcode.3mf",
            file_path=f"/test/library/part_{counter[0]}.gcode.3mf",
            file_size=2048,
            file_type="3mf",
            **kwargs,
        )
        db_session.add(lib)
        await db_session.commit()
        await db_session.refresh(lib)
        return lib

    return _create


async def test_queueing_an_h2s_file_on_a_p1s_is_refused(
    async_client: AsyncClient, printer_factory, library_file_factory
):
    p1s = await printer_factory(name="004", model="P1S")
    lib = await library_file_factory(file_metadata=H2S_FILE)

    response = await async_client.post("/api/v1/queue/", json={"printer_id": p1s.id, "library_file_id": lib.id})

    assert response.status_code == 400
    assert response.json()["detail"] == "The file was sliced for H2S and cannot be printed on 004 (P1S)"


async def test_queueing_a_p1s_archive_on_the_h2s_is_refused(
    async_client: AsyncClient, printer_factory, archive_factory
):
    h2s = await printer_factory(name="006 BigBoy", model="H2S")
    archive = await archive_factory(h2s.id, sliced_for_model="P1S")

    response = await async_client.post("/api/v1/queue/", json={"printer_id": h2s.id, "archive_id": archive.id})

    assert response.status_code == 400
    assert "sliced for P1S" in response.json()["detail"]


async def test_queueing_on_the_right_model_still_works(
    async_client: AsyncClient, printer_factory, library_file_factory
):
    h2s = await printer_factory(name="006 BigBoy", model="H2S")
    lib = await library_file_factory(file_metadata=H2S_FILE)

    response = await async_client.post("/api/v1/queue/", json={"printer_id": h2s.id, "library_file_id": lib.id})

    assert response.status_code == 200, response.text
    assert response.json()["printer_id"] == h2s.id


async def test_editing_a_job_onto_another_model_is_refused(
    async_client: AsyncClient, db_session, printer_factory, library_file_factory
):
    h2s = await printer_factory(name="006 BigBoy", model="H2S")
    p1s = await printer_factory(name="004", model="P1S")
    h2s_id, p1s_id = h2s.id, p1s.id
    lib = await library_file_factory(file_metadata=H2S_FILE)
    item = PrintQueueItem(printer_id=h2s_id, library_file_id=lib.id, status="pending", position=1)
    db_session.add(item)
    await db_session.commit()
    item_id = item.id

    response = await async_client.patch(f"/api/v1/queue/{item_id}", json={"printer_id": p1s_id, "ams_mapping": [2, 3]})

    assert response.status_code == 400
    assert response.json()["detail"] == "The file was sliced for H2S and cannot be printed on 004 (P1S)"
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, item_id)).printer_id == h2s_id


async def test_saving_a_legacy_mismatched_job_without_moving_it_is_refused(
    async_client: AsyncClient, db_session, printer_factory, library_file_factory
):
    """The edit dialog sends the printer every time: a job already on the wrong printer cannot be saved there."""
    p1s = await printer_factory(name="004", model="P1S")
    p1s_id = p1s.id
    lib = await library_file_factory(file_metadata=H2S_FILE)
    result = await db_session.execute(
        insert(PrintQueueItem.__table__).values(printer_id=p1s_id, library_file_id=lib.id, status="pending", position=1)
    )
    await db_session.commit()
    item_id = result.inserted_primary_key[0]

    response = await async_client.patch(f"/api/v1/queue/{item_id}", json={"printer_id": p1s_id, "ams_mapping": [2]})

    assert response.status_code == 400


async def test_a_bulk_move_leaves_jobs_of_another_model_where_they_are(
    async_client: AsyncClient, db_session, printer_factory, library_file_factory
):
    h2s = await printer_factory(name="006 BigBoy", model="H2S")
    p1s_a = await printer_factory(name="004", model="P1S")
    p1s_b = await printer_factory(name="005", model="P1S")
    h2s_id, a_id, b_id = h2s.id, p1s_a.id, p1s_b.id
    h2s_lib = await library_file_factory(file_metadata=H2S_FILE)
    p1s_lib = await library_file_factory(file_metadata={"print_name": "P1S part", "sliced_for_model": "P1S"})
    h2s_job = PrintQueueItem(printer_id=h2s_id, library_file_id=h2s_lib.id, status="pending", position=1)
    p1s_job = PrintQueueItem(printer_id=a_id, library_file_id=p1s_lib.id, status="pending", position=2)
    db_session.add_all([h2s_job, p1s_job])
    await db_session.commit()
    h2s_job_id, p1s_job_id = h2s_job.id, p1s_job.id

    response = await async_client.patch(
        "/api/v1/queue/bulk", json={"item_ids": [h2s_job_id, p1s_job_id], "printer_id": b_id}
    )

    assert response.status_code == 200, response.text
    assert response.json()["skipped_count"] == 1
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, h2s_job_id)).printer_id == h2s_id
    assert (await db_session.get(PrintQueueItem, p1s_job_id)).printer_id == b_id
