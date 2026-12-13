"""A printer the queue cannot send to says so, and can be retried (fork).

8.12.2026: 006 BigBoy's file service took connections and never answered.
Every upload timed out and went back to the queue for hours, but only the
queue row said so ("is not accepting files"), nothing offered a retry and the
card looked like any finished printer. Pinned here:

* a timeout says the file service is not answering and to restart the printer,
* the scheduler keeps when each run began, and services/queue_blocks turns the
  run into a block naming the jobs it holds up, red once it needs someone,
* "Retry now" ends the backoff so the next pass tries again,
* a run that lasts half an hour sends one more notification, once.
"""

import time
from unittest.mock import AsyncMock

import pytest

from backend.app.services.bambu_ftp import FtpFailure, FtpFailureKind
from backend.app.services.print_scheduler import (
    UPLOAD_FAILURE_BACKOFF_SECONDS,
    UPLOAD_REFUSAL_REMINDER_SECONDS,
    PrintScheduler,
)
from backend.app.services.queue_blocks import KIND_UPLOAD_REFUSED, printer_queue_blocks
from backend.tests.unit.test_scheduler_upload_requeue_3210 import (  # noqa: F401 - fixture
    REFUSING_IP,
    _item,
    _scheduler,
    _upload_refused_by,
    farm,
)

pytestmark = pytest.mark.unit

TIMEOUT = FtpFailure(FtpFailureKind.TIMEOUT, "timed out")
STORAGE = FtpFailure(FtpFailureKind.STORAGE, "553 Could not create file.", "553")
HANDSHAKE = FtpFailure(FtpFailureKind.HANDSHAKE, "WRONG_VERSION_NUMBER")


async def _refuse(farm, scheduler: PrintScheduler, failure: FtpFailure, **kwargs) -> None:  # noqa: F811
    """One pass that dispatches and is refused, then one that holds the job."""
    upload = _upload_refused_by(REFUSING_IP, failure)
    async with _scheduler(farm, upload, scheduler=scheduler, **kwargs):
        await scheduler.check_queue()
    async with _scheduler(farm, upload, scheduler=scheduler, **kwargs):
        await scheduler.check_queue()


def _expire(scheduler: PrintScheduler, printer_id: int) -> None:
    scheduler._upload_backoff[printer_id] = time.monotonic() - 1


async def _blocks(farm, scheduler: PrintScheduler, **kwargs):  # noqa: F811
    async with farm.session_maker() as db:
        return await printer_queue_blocks(db, scheduler.upload_refusal_runs(), **kwargs)


class TestTheReason:
    @pytest.mark.asyncio
    async def test_a_timeout_says_the_file_service_is_not_answering(self, farm):  # noqa: F811
        item_id = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()

        await _refuse(farm, scheduler, TIMEOUT)

        assert (await _item(farm, item_id)).waiting_reason == (
            "P2S-8's file service is not answering — if this does not clear, restart the printer. "
            "Bambuddy will retry automatically"
        )

    @pytest.mark.asyncio
    async def test_other_transient_refusals_keep_their_words(self, farm):  # noqa: F811
        item_id = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()

        await _refuse(farm, scheduler, HANDSHAKE)

        assert (await _item(farm, item_id)).waiting_reason == (
            "P2S-8 is not accepting files — Bambuddy will retry automatically"
        )


class TestTheRun:
    @pytest.mark.asyncio
    async def test_the_scheduler_says_when_the_run_began_and_when_it_retries(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        before = time.time()

        await _refuse(farm, scheduler, TIMEOUT)

        run = scheduler.upload_refusal_runs()[farm.ids.refusing]
        assert run["refusals"] == 1
        assert run["kind"] is FtpFailureKind.TIMEOUT
        assert before <= run["since"] <= time.time()
        assert run["retry_at"] - time.time() == pytest.approx(UPLOAD_FAILURE_BACKOFF_SECONDS, abs=5)

    @pytest.mark.asyncio
    async def test_the_run_keeps_its_start_across_refusals(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()

        await _refuse(farm, scheduler, TIMEOUT)
        first_since = scheduler._upload_refusal_since[farm.ids.refusing]
        _expire(scheduler, farm.ids.refusing)
        await _refuse(farm, scheduler, TIMEOUT)

        assert scheduler._upload_refusals[farm.ids.refusing] == 2
        assert scheduler._upload_refusal_since[farm.ids.refusing] == first_since

    @pytest.mark.asyncio
    async def test_a_successful_upload_ends_the_run(self, farm):  # noqa: F811
        item_id = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()

        await _refuse(farm, scheduler, TIMEOUT)
        scheduler._upload_refusal_reminded.add(farm.ids.refusing)
        _expire(scheduler, farm.ids.refusing)
        async with _scheduler(farm, AsyncMock(return_value=True), scheduler=scheduler):
            await scheduler.check_queue()

        assert (await _item(farm, item_id)).status == "printing"
        assert scheduler.upload_refusal_runs() == {}
        assert farm.ids.refusing not in scheduler._upload_refusal_since
        assert farm.ids.refusing not in scheduler._upload_refusal_reminded
        assert await _blocks(farm, scheduler) == []

    def test_a_reconnect_starts_the_run_again(self):
        """Upstream restarts the refusal count on a reconnect (#3790); the run's start and reminder go too."""
        scheduler = PrintScheduler()
        scheduler._upload_refusals[6] = 4
        scheduler._upload_refusal_since[6] = time.time() - 7200
        scheduler._upload_refusal_reminded.add(6)
        scheduler._upload_refusal_notified[6] = "006 refused"

        scheduler.printer_reconnected(6, None)

        assert 6 not in scheduler._upload_refusals
        assert 6 not in scheduler._upload_refusal_since
        assert 6 not in scheduler._upload_refusal_reminded
        # As upstream: the text already sent stays, so no second "job waiting".
        assert scheduler._upload_refusal_notified[6] == "006 refused"

    def test_retry_now_keeps_the_run(self):
        scheduler = PrintScheduler()
        since = time.time() - 600
        scheduler._upload_refusals[6] = 3
        scheduler._upload_refusal_since[6] = since
        scheduler._upload_refusal_reminded.add(6)

        scheduler.retry_uploads_now(6, None)

        assert scheduler._upload_refusals[6] == 3
        assert scheduler._upload_refusal_since[6] == since
        assert 6 in scheduler._upload_refusal_reminded

    def test_a_deleted_printer_leaves_no_run(self):
        scheduler = PrintScheduler()
        scheduler._upload_refusals[7] = 2
        scheduler._upload_refusal_since[7] = time.time()
        scheduler._upload_refusal_reminded.add(7)

        scheduler.forget_printer(7)

        assert scheduler.upload_refusal_runs() == {}
        assert 7 not in scheduler._upload_refusal_since
        assert 7 not in scheduler._upload_refusal_reminded


class TestRetryNow:
    @pytest.mark.asyncio
    async def test_it_ends_the_backoff_and_the_next_pass_sends(self, farm):  # noqa: F811
        item_id = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        await _refuse(farm, scheduler, TIMEOUT)
        assert farm.ids.refusing in scheduler._upload_backoff

        assert scheduler.retry_uploads_now(farm.ids.refusing, REFUSING_IP) is True
        async with _scheduler(farm, AsyncMock(return_value=True), scheduler=scheduler):
            await scheduler.check_queue()

        assert (await _item(farm, item_id)).status == "printing"

    @pytest.mark.asyncio
    async def test_a_printer_that_still_refuses_gets_the_next_window_and_no_second_notification(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _refuse(farm, scheduler, TIMEOUT, waiting_notify=waiting)

        scheduler.retry_uploads_now(farm.ids.refusing, REFUSING_IP)
        await _refuse(farm, scheduler, TIMEOUT, waiting_notify=waiting)

        assert scheduler._upload_refusals[farm.ids.refusing] == 2
        assert scheduler.upload_refusal_runs()[farm.ids.refusing]["retry_at"] - time.time() == pytest.approx(
            2 * UPLOAD_FAILURE_BACKOFF_SECONDS, abs=5
        )
        assert waiting.await_count == 1

    def test_without_a_backoff_it_says_so(self):
        assert PrintScheduler().retry_uploads_now(3, None) is False


class TestTheReminder:
    @pytest.mark.asyncio
    async def test_a_run_past_the_threshold_notifies_once_more_and_only_once(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await _refuse(farm, scheduler, TIMEOUT, waiting_notify=waiting)
        assert waiting.await_count == 1
        # Forty minutes later, still refusing.
        scheduler._upload_refusal_since[farm.ids.refusing] -= UPLOAD_REFUSAL_REMINDER_SECONDS + 600
        for _ in range(3):
            _expire(scheduler, farm.ids.refusing)
            await _refuse(farm, scheduler, TIMEOUT, waiting_notify=waiting)

        assert waiting.await_count == 2
        reminder = waiting.await_args.kwargs["waiting_reason"]
        assert reminder.startswith("P2S-8 has not accepted a file for 40 min — restart the printer.")
        assert reminder.endswith("Bambuddy will retry automatically")

    @pytest.mark.asyncio
    async def test_a_short_run_sends_no_reminder(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for _ in range(3):
            await _refuse(farm, scheduler, TIMEOUT, waiting_notify=waiting)
            _expire(scheduler, farm.ids.refusing)

        assert waiting.await_count == 1


class TestTheBlock:
    @pytest.mark.asyncio
    async def test_it_names_the_jobs_it_holds_up_in_queue_order(self, farm):  # noqa: F811
        pinned_a = await farm.add_item(printer_id=farm.ids.refusing)
        await farm.add_item(printer_id=farm.ids.healthy)
        pinned_b = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        # The healthy printer is busy, so the second pinned job only waits.
        await _refuse(farm, scheduler, TIMEOUT, busy={farm.ids.healthy})

        (block,) = await _blocks(farm, scheduler)

        assert block.printer_id == farm.ids.refusing
        assert block.kind == KIND_UPLOAD_REFUSED
        assert block.failure == "timeout"
        assert block.refusals == 1
        assert block.retry_at is not None and block.retrying is False
        assert block.needs_action is False
        assert block.item_ids == [pinned_a, pinned_b]

    @pytest.mark.asyncio
    async def test_an_any_job_left_waiting_on_it_counts(self, farm):  # noqa: F811
        any_job = await farm.add_item(target_model="P2S")
        scheduler = PrintScheduler()
        # Its only free P2S refuses; the other one prints.
        await _refuse(farm, scheduler, TIMEOUT, busy={farm.ids.healthy})

        item = await _item(farm, any_job)
        assert item.printer_id is None
        assert "file service is not answering" in (item.waiting_reason or "")
        (block,) = await _blocks(farm, scheduler)
        assert block.item_ids == [any_job]

    @pytest.mark.asyncio
    async def test_it_turns_red_once_the_run_needs_someone(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        await _refuse(farm, scheduler, TIMEOUT)
        since = scheduler._upload_refusal_since[farm.ids.refusing]

        (fresh,) = await _blocks(farm, scheduler, now=since + UPLOAD_REFUSAL_REMINDER_SECONDS - 1)
        (old,) = await _blocks(farm, scheduler, now=since + UPLOAD_REFUSAL_REMINDER_SECONDS)

        assert fresh.needs_action is False
        assert old.needs_action is True

    @pytest.mark.asyncio
    async def test_a_card_problem_is_red_at_once(self, farm):  # noqa: F811
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        await _refuse(farm, scheduler, STORAGE)

        (block,) = await _blocks(farm, scheduler)

        assert block.failure == "storage"
        assert block.needs_action is True

    @pytest.mark.asyncio
    async def test_a_run_with_nothing_waiting_and_no_window_is_left_out(self, farm):  # noqa: F811
        item_id = await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        await _refuse(farm, scheduler, TIMEOUT)
        async with farm.session_maker() as db:
            row = await db.get(type(await _item(farm, item_id)), item_id)
            row.status = "cancelled"
            await db.commit()

        assert len(await _blocks(farm, scheduler)) == 1  # the window still runs
        _expire(scheduler, farm.ids.refusing)
        scheduler._upload_backoff.pop(farm.ids.refusing)
        assert await _blocks(farm, scheduler) == []
