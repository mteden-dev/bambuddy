"""GET /queue-blocks and "Retry now" (fork; services/queue_blocks)."""

from __future__ import annotations

import time
from datetime import datetime

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import decision_trace
from backend.app.services.bambu_ftp import FtpFailureKind
from backend.app.services.print_scheduler import scheduler

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
def clean_scheduler():
    """The app's scheduler with no run of refusals before or after the test."""

    def clear():
        for keyed in (
            scheduler._upload_backoff,
            scheduler._upload_refusals,
            scheduler._upload_refusal_kind,
            scheduler._upload_refusal_since,
        ):
            keyed.clear()

    clear()
    yield scheduler
    clear()


@pytest.fixture
async def refusing(db_session, printer_factory, archive_factory, clean_scheduler):
    """006 BigBoy refusing with a timeout for 40 minutes, one job pinned to it."""
    printer = await printer_factory(name="006 BigBoy", model="H2S")
    archive = await archive_factory(printer.id, sliced_for_model="H2S")
    item = PrintQueueItem(archive_id=archive.id, printer_id=printer.id, status="pending", position=1)
    db_session.add(item)
    await db_session.commit()
    clean_scheduler._upload_refusals[printer.id] = 6
    clean_scheduler._upload_refusal_kind[printer.id] = FtpFailureKind.TIMEOUT
    clean_scheduler._upload_refusal_since[printer.id] = time.time() - 2400
    clean_scheduler._upload_backoff[printer.id] = time.monotonic() + 1800
    return printer, item


class TestListBlocks:
    async def test_a_refusing_printer_is_listed_with_its_jobs(self, async_client, refusing):
        printer, item = refusing

        response = await async_client.get("/api/v1/queue-blocks")

        assert response.status_code == 200, response.text
        (block,) = response.json()
        assert block["printer_id"] == printer.id
        assert block["kind"] == "upload_refused"
        assert block["failure"] == "timeout"
        assert block["refusals"] == 6
        assert block["needs_action"] is True
        assert block["retrying"] is False
        assert block["item_ids"] == [item.id]
        retry_in = datetime.fromisoformat(block["retry_at"]).timestamp() - time.time()
        assert retry_in == pytest.approx(1800, abs=10)
        assert datetime.fromisoformat(block["since"]).tzinfo is not None

    async def test_nothing_refusing_lists_nothing(self, async_client, clean_scheduler):
        assert (await async_client.get("/api/v1/queue-blocks")).json() == []


class TestRetryNow:
    async def test_it_ends_the_backoff_and_leaves_a_trace(self, async_client, refusing, monkeypatch):
        printer, _ = refusing
        traced = []
        monkeypatch.setattr(decision_trace.recorder, "add", traced.append)

        response = await async_client.post(f"/api/v1/queue-blocks/{printer.id}/retry")

        assert response.status_code == 200, response.text
        assert response.json() == {"printer_id": printer.id, "backoff_ended": True}
        assert printer.id not in scheduler._upload_backoff
        # The run stays until an upload succeeds: the card says "trying now".
        (block,) = (await async_client.get("/api/v1/queue-blocks")).json()
        assert block["retry_at"] is None
        (trace,) = traced
        assert (trace.kind, trace.printer_id, trace.outcome, trace.code) == (
            decision_trace.KIND_DISPATCH,
            printer.id,
            "retry_asked",
            "user_retry",
        )

    async def test_an_unknown_printer_is_404(self, async_client, clean_scheduler):
        assert (await async_client.post("/api/v1/queue-blocks/999/retry")).status_code == 404
