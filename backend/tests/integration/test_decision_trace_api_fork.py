"""GET /decisions and the explain timelines (fork; services/decision_trace)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.models.decision_trace import DecisionTrace
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import decision_trace

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _row(**fields) -> DecisionTrace:
    at = fields.pop("at", datetime.now(timezone.utc)).replace(tzinfo=None)  # stored as naive UTC
    candidates = fields.pop("candidates", [])
    return DecisionTrace(
        first_seen_at=at,
        last_seen_at=at,
        repeat_count=fields.pop("repeat_count", 1),
        source="queue",
        fingerprint="x",
        data=json.dumps({"candidates": candidates}, separators=(",", ":")),
        **fields,
    )


@pytest.fixture
async def history(db_session, printer_factory, archive_factory):
    a = await printer_factory(name="P1S-A", model="P1S")
    b = await printer_factory(name="P1S-B", model="P1S")
    archive = await archive_factory(a.id, sliced_for_model="P1S")
    item = PrintQueueItem(archive_id=archive.id, status="pending", position=1, target_model="P1S")
    db_session.add(item)
    await db_session.commit()
    earlier = datetime.now(timezone.utc) - timedelta(minutes=30)
    db_session.add_all(
        [
            _row(
                at=earlier,
                pass_id="q-000001",
                kind=decision_trace.KIND_QUEUE,
                queue_item_id=item.id,
                outcome="hold",
                code="printing",
                summary=f"Busy: {a.name}, {b.name}",
                repeat_count=60,
                candidates=[
                    {"id": a.id, "name": a.name, "verdict": "rejected", "code": "printing"},
                    {"id": b.id, "name": b.name, "verdict": "rejected", "code": "plate_not_cleared"},
                ],
            ),
            _row(
                pass_id="q-000002",
                kind=decision_trace.KIND_QUEUE,
                queue_item_id=item.id,
                printer_id=b.id,
                outcome="selected",
                code="first_eligible",
                candidates=[
                    {"id": a.id, "name": a.name, "verdict": "rejected", "code": "printing"},
                    {"id": b.id, "name": b.name, "verdict": "chosen", "code": "first_eligible"},
                ],
            ),
            # Another job, which only weighed printer A.
            _row(
                pass_id="q-000002",
                kind=decision_trace.KIND_QUEUE,
                queue_item_id=item.id + 100,
                outcome="hold",
                code="claimed",
                candidates=[{"id": a.id, "name": a.name, "verdict": "rejected", "code": "claimed"}],
            ),
        ]
    )
    await db_session.commit()
    return a, b, item


async def test_the_rows_of_a_job(async_client, history):
    _a, b, item = history
    response = await async_client.get(f"/api/v1/decisions?queue_item_id={item.id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [d["outcome"] for d in body["decisions"]] == ["hold", "selected"]
    assert body["decisions"][0]["repeat_count"] == 60
    assert body["decisions"][1]["printer_id"] == b.id
    assert body["code_version"]


async def test_a_printer_finds_the_jobs_that_weighed_it(async_client, history):
    a, _b, item = history
    response = await async_client.get(f"/api/v1/decisions?printer_id={a.id}")
    assert response.status_code == 200, response.text
    items = [d["queue_item_id"] for d in response.json()["decisions"]]
    assert items == [item.id, item.id, item.id + 100]


async def test_one_pass_as_text(async_client, history):
    response = await async_client.get("/api/v1/decisions?pass_id=q-000002&format=text")
    assert response.status_code == 200, response.text
    assert "SELECTED [first_eligible]" in response.text
    assert "HOLD [claimed]" in response.text


async def test_the_timeline_of_a_job(async_client, history):
    a, b, item = history
    response = await async_client.get(f"/api/v1/decisions/explain/queue-item/{item.id}")
    assert response.status_code == 200, response.text
    text = response.text
    assert text.startswith(f"Job #{item.id}: status=pending, Any P1S")
    assert text.index("HOLD [printing]") < text.index("SELECTED [first_eligible]")
    assert "(×60)" in text
    assert f"{b.name} (#{b.id}): rejected plate_not_cleared" in text
    assert f"{b.name} (#{b.id}): chosen first_eligible" in text
    assert f"{a.name} (#{a.id}): rejected printing" in text


async def test_the_timeline_of_a_printer(async_client, history):
    a, _b, item = history
    response = await async_client.get(f"/api/v1/decisions/explain/printer/{a.id}?hours=2")
    assert response.status_code == 200, response.text
    assert response.text.startswith(f"Printer {a.name} (#{a.id})")
    assert f"job #{item.id + 100}" in response.text


async def test_a_job_that_left_the_queue(async_client, history):
    response = await async_client.get("/api/v1/decisions/explain/queue-item/999999")
    assert response.status_code == 200
    assert "no longer in the queue" in response.text
    assert "No decisions recorded." in response.text
