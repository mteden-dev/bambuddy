"""The queue's decision trace (fork; services/decision_trace).

A real queue pass over an in-memory farm, with the recorder writing: what each
job's row says about every printer, that a wait which does not change is one
row, and that recording changes no decision.
"""

import asyncio
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
import backend.app.services.archive as archive_module
import backend.app.services.print_scheduler as scheduler_module
from backend.app.core.database import Base
from backend.app.models.archive import PrintArchive
from backend.app.models.decision_trace import DecisionTrace
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import decision_trace
from backend.app.services.print_scheduler import PrintScheduler

# --- the farm ------------------------------------------------------------------


@pytest.fixture
async def farm(tmp_path):
    """Two P1S printers (A, B) and a factory for jobs."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    base_dir = tmp_path / "farm"
    (base_dir / "archives").mkdir(parents=True, exist_ok=True)

    async with session_maker() as db:
        a = Printer(name="P1S-A", serial_number="SA", ip_address="10.0.0.1", access_code="x", model="P1S")
        b = Printer(name="P1S-B", serial_number="SB", ip_address="10.0.0.2", access_code="x", model="P1S")
        db.add_all([a, b])
        await db.commit()
        ids = SimpleNamespace(a=a.id, b=b.id)

    async def add_job(*, position: int, printer_id: int | None = None, target_model: str | None = None) -> int:
        async with session_maker() as db:
            rel = Path("archives") / f"job-{position}.3mf"
            (base_dir / rel).write_bytes(b"archive payload")
            archive = PrintArchive(
                printer_id=ids.a,
                filename=f"job-{position}.3mf",
                file_path=str(rel),
                file_size=15,
                print_time_seconds=120,
                status="completed",
                sliced_for_model="P1S",
            )
            db.add(archive)
            await db.flush()
            item = PrintQueueItem(
                printer_id=printer_id,
                target_model=target_model,
                archive_id=archive.id,
                status="pending",
                position=position,
                print_time_seconds=120,
            )
            db.add(item)
            await db.commit()
            return item.id

    try:
        yield SimpleNamespace(session_maker=session_maker, base_dir=base_dir, ids=ids, add_job=add_job)
    finally:
        await engine.dispose()


@asynccontextmanager
async def _scheduler(ctx, *, idle: set[int], printing: dict[int, int] | None = None):
    """A scheduler over ``ctx``; printers in ``idle`` take work, those in ``printing`` print (minutes left)."""
    scheduler = PrintScheduler()
    printing = printing or {}

    def status(pid: int):
        if pid in printing:
            return SimpleNamespace(
                state="RUNNING",
                remaining_time=printing[pid],
                subtask_name="other job",
                subtask_id=None,
                gcode_file=None,
                raw_data={},
            )
        return SimpleNamespace(
            state="IDLE", remaining_time=0, subtask_name=None, subtask_id=None, gcode_file=None, raw_data={}
        )

    def spawn(coro, *, name=None):
        return asyncio.create_task(coro, name=name)

    patches = [
        patch.object(scheduler_module.settings, "base_dir", ctx.base_dir),
        patch.object(archive_module.settings, "base_dir", ctx.base_dir),
        patch.object(archive_module.settings, "archive_dir", ctx.base_dir / "archive"),
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(side_effect=status)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=False),
        ),
        patch("backend.app.services.print_scheduler.printer_manager.start_print", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.set_awaiting_plate_clear", MagicMock()),
        patch("backend.app.services.print_scheduler.upload_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.delete_file_async", AsyncMock(return_value=True)),
        patch(
            "backend.app.services.print_scheduler.get_ftp_retry_settings",
            AsyncMock(return_value=(False, 0, 0, 1.0)),
        ),
        patch("backend.app.services.print_scheduler.cache_3mf_download", MagicMock()),
        patch("backend.app.services.print_scheduler.spawn_background_task", spawn),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_started", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_failed", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_assigned", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch("backend.app.services.mqtt_relay.mqtt_relay.on_queue_job_started", AsyncMock()),
        patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *a, **k: pid in idle)),
        patch.object(scheduler, "_propagate_owner_to_printer_manager", AsyncMock()),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
        patch.object(scheduler, "_preheat_and_soak", AsyncMock()),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_watchdog_print_start", AsyncMock()),
        patch.object(scheduler, "_wakeable_printer_ids", AsyncMock(return_value=set())),
    ]
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield scheduler
        tasks = [task for (task, _pid) in scheduler._inflight.values()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await decision_trace.recorder.flush()


@pytest.fixture
def recording(monkeypatch):
    """The recorder writes (conftest switches it off for every other test)."""
    decision_trace.recorder.forget()
    monkeypatch.setattr(decision_trace.recorder, "enabled", True)
    monkeypatch.setattr(decision_trace.recorder, "_last_prune", float("inf"))
    yield decision_trace.recorder
    decision_trace.recorder.forget()


async def _rows(ctx, **where) -> list[DecisionTrace]:
    async with ctx.session_maker() as db:
        query = select(DecisionTrace).order_by(DecisionTrace.id)
        for key, value in where.items():
            query = query.where(getattr(DecisionTrace, key) == value)
        return list((await db.execute(query)).scalars().all())


def _candidates(row: DecisionTrace) -> dict[str, dict]:
    return {c["name"]: c for c in decision_trace.row_to_dict(row)["candidates"]}


# --- a queue pass, recorded ----------------------------------------------------


class TestAnyModelJob:
    @pytest.mark.asyncio
    async def test_every_printer_of_the_model_gets_a_verdict(self, farm, recording):
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle={farm.ids.b}, printing={farm.ids.a: 34}) as scheduler:
            await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        assert row.outcome == "selected"
        assert row.printer_id == farm.ids.b
        assert row.code == "first_eligible"
        candidates = _candidates(row)
        assert candidates["P1S-A"]["verdict"] == "rejected"
        assert candidates["P1S-A"]["code"] == "printing"
        assert candidates["P1S-A"]["detail"]["remaining_min"] == 34
        assert candidates["P1S-B"]["verdict"] == "chosen"
        assert row.pass_id and row.pass_id.startswith("q-")
        assert row.code_version

    @pytest.mark.asyncio
    async def test_the_upload_is_recorded_under_the_pass_that_started_it(self, farm, recording):
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle={farm.ids.a, farm.ids.b}) as scheduler:
            await scheduler.check_queue()

        (selected,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        (sent,) = await _rows(farm, kind=decision_trace.KIND_DISPATCH, queue_item_id=job)
        assert sent.outcome == "sent"
        assert sent.pass_id == selected.pass_id
        assert sent.source == decision_trace.SOURCE_DISPATCH
        guard = await _rows(farm, kind=decision_trace.KIND_GUARD, queue_item_id=job)
        assert [g.outcome for g in guard] == ["passed"]

    @pytest.mark.asyncio
    async def test_the_printer_not_reached_says_it_came_later(self, farm, recording):
        """Both free: the first in the dispatch order wins, the other was never weighed."""
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle={farm.ids.a, farm.ids.b}) as scheduler:
            await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        verdicts = {c["verdict"] for c in _candidates(row).values()}
        assert verdicts == {"chosen", "not_reached"}
        not_reached = next(c for c in _candidates(row).values() if c["verdict"] == "not_reached")
        assert not_reached["code"] == "later_in_order"
        assert decision_trace.row_to_dict(row)["facts"]["model_dispatch_order"] == "fewest_hours"

    @pytest.mark.asyncio
    async def test_hours_copied_from_the_printer_order_and_are_named(self, farm, recording):
        """A's 100 counted hours set to the printer's 10 (an offset below zero): A goes first,
        and the trace says its hours were set, B's are Bambuddy's count."""
        from backend.app.services import printer_hours

        async with farm.session_maker() as db:
            a = await db.get(Printer, farm.ids.a)
            b = await db.get(Printer, farm.ids.b)
            a.runtime_seconds, b.runtime_seconds = 100 * 3600, 50 * 3600
            a.print_hours_offset = -90.0
            await printer_hours.record_hours_set(db, farm.ids.a, 10.0)
            await db.commit()
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle={farm.ids.a, farm.ids.b}) as scheduler:
            await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        candidates = _candidates(row)
        chosen = candidates["P1S-A"]
        assert chosen["verdict"] == "chosen"
        assert chosen["detail"]["hours"] == pytest.approx(10.0)
        assert chosen["detail"]["hours_set_at"]
        later = candidates["P1S-B"]
        assert later["verdict"] == "not_reached"
        assert later["detail"]["hours"] == pytest.approx(50.0)
        assert "hours_set_at" not in later["detail"]


class TestAWaitThatDoesNotChange:
    @pytest.mark.asyncio
    async def test_is_one_row_counted(self, farm, recording):
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle=set(), printing={farm.ids.a: 30, farm.ids.b: 50}) as scheduler:
            for _ in range(3):
                await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        assert row.outcome == "hold"
        assert row.code == "printing"
        assert row.repeat_count == 3
        assert row.summary and "Busy" in row.summary

    @pytest.mark.asyncio
    async def test_a_new_row_when_the_answer_changes(self, farm, recording):
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle=set(), printing={farm.ids.a: 30, farm.ids.b: 50}) as scheduler:
            await scheduler.check_queue()
        async with _scheduler(farm, idle={farm.ids.b}, printing={farm.ids.a: 29}) as scheduler:
            await scheduler.check_queue()

        rows = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        assert [r.outcome for r in rows] == ["hold", "selected"]

    @pytest.mark.asyncio
    async def test_after_a_restart_the_last_row_is_continued(self, farm, recording):
        job = await farm.add_job(position=1, target_model="P1S")

        async with _scheduler(farm, idle=set(), printing={farm.ids.a: 30, farm.ids.b: 50}) as scheduler:
            await scheduler.check_queue()
        recording._last.clear()  # what a restart forgets
        async with _scheduler(farm, idle=set(), printing={farm.ids.a: 20, farm.ids.b: 40}) as scheduler:
            await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        assert row.repeat_count == 2


class TestAPinnedJob:
    @pytest.mark.asyncio
    async def test_taken_earlier_in_the_pass_names_the_job_that_took_it(self, farm, recording):
        first = await farm.add_job(position=1, printer_id=farm.ids.a)
        second = await farm.add_job(position=2, printer_id=farm.ids.a)

        async with _scheduler(farm, idle={farm.ids.a}) as scheduler:
            await scheduler.check_queue()

        (won,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=first)
        (lost,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=second)
        assert won.outcome == "selected"
        assert lost.outcome == "hold"
        assert lost.code == "claimed"
        (pinned,) = decision_trace.row_to_dict(lost)["candidates"]
        assert pinned["id"] == farm.ids.a
        assert pinned["detail"]["by_item"] == first

    @pytest.mark.asyncio
    async def test_on_a_printing_printer_says_so(self, farm, recording):
        job = await farm.add_job(position=1, printer_id=farm.ids.a)

        async with _scheduler(farm, idle=set(), printing={farm.ids.a: 12}) as scheduler:
            await scheduler.check_queue()

        (row,) = await _rows(farm, kind=decision_trace.KIND_QUEUE, queue_item_id=job)
        assert row.outcome == "hold"
        assert row.code == "printing"
        assert row.printer_id == farm.ids.a
        (pinned,) = decision_trace.row_to_dict(row)["candidates"]
        assert pinned["detail"]["remaining_min"] == 12


class TestRecordingChangesNothing:
    @staticmethod
    async def _run(farm, monkeypatch, record: bool):
        decision_trace.recorder.forget()
        monkeypatch.setattr(decision_trace.recorder, "enabled", record)
        jobs = [
            await farm.add_job(position=1, target_model="P1S"),
            await farm.add_job(position=2, printer_id=farm.ids.a),
            await farm.add_job(position=3, target_model="P1S"),
            await farm.add_job(position=4, printer_id=farm.ids.b),
        ]
        async with _scheduler(farm, idle={farm.ids.a, farm.ids.b}) as scheduler:
            await scheduler.check_queue()
            await scheduler.check_queue()
        async with farm.session_maker() as db:
            rows = [await db.get(PrintQueueItem, job) for job in jobs]
            return [(r.status, r.printer_id, r.waiting_reason) for r in rows]

    @pytest.mark.asyncio
    async def test_the_same_jobs_go_to_the_same_printers(self, tmp_path, monkeypatch):
        outcomes = []
        for record in (False, True):
            gen = farm.__wrapped__(tmp_path / str(record))
            ctx = await gen.__anext__()
            try:
                outcomes.append(await self._run(ctx, monkeypatch, record))
            finally:
                await gen.aclose()
        assert outcomes[0] == outcomes[1]


# --- the pieces ----------------------------------------------------------------


class TestPieces:
    def test_exclusion_codes(self):
        assert decision_trace.exclusion_code("an item is already printing on it") == "printing"
        assert decision_trace.exclusion_code("selected for dispatch in this pass") == "claimed"
        assert decision_trace.exclusion_code("its file service refused the last upload; retrying in 30s") == (
            "upload_refused"
        )
        assert decision_trace.exclusion_code("something new upstream") == "busy"

    def test_the_fingerprint_ignores_what_moves_every_pass(self):
        def decision(minutes: int, code: str = "printing") -> decision_trace.Decision:
            d = decision_trace.Decision(kind=decision_trace.KIND_QUEUE, queue_item_id=1)
            d.reject(1, "A", code, remaining_min=minutes, why=f"{minutes} min left")
            d.finish("hold", code)
            return d

        decision_trace.recorder.forget()
        assert decision(30).fingerprint() == decision(29).fingerprint()
        assert decision(30).fingerprint() != decision(30, "plate_not_cleared").fingerprint()

    def test_no_decision_records_nothing(self):
        decision_trace.NO_DECISION.reject(1, "A", "printing")
        decision_trace.NO_DECISION.note(x=1)
        decision_trace.NO_DECISION.finish("hold")
        assert decision_trace.NO_DECISION.candidates == {}
        assert decision_trace.NO_DECISION.facts == {}

    def test_a_check_still_running_when_the_pass_closes_writes_itself(self, monkeypatch):
        monkeypatch.setattr(decision_trace.recorder, "enabled", True)
        decision_trace.recorder.forget()
        p = decision_trace.DecisionPass()
        late = p.decide(decision_trace.KIND_GUARD, queue_item_id=5)
        assert late not in p.close()
        assert decision_trace.recorder._buffer == []
        late.finish("passed", "file_fits")
        assert decision_trace.recorder._buffer == [late]
        decision_trace.recorder.forget()

    def test_the_slot_match_explains_each_slot(self):
        explain: list[dict] = []
        mapping = PrintScheduler()._match_filaments_to_slots(
            [{"slot_id": 1, "type": "PLA", "color": "#000000"}],
            [
                {"global_tray_id": 0, "type": "PLA", "color": "#FFFFFF", "ams_id": 0, "tray_id": 0},
                {"global_tray_id": 1, "type": "PLA", "color": "#000000", "ams_id": 0, "tray_id": 1},
            ],
            explain=explain,
        )
        assert mapping == [1]
        (slot,) = explain
        assert slot["tray"] == 1
        assert slot["via"] == "exact_color"
        assert [alt["tray"] for alt in slot["alternatives"]] == [0]

        decision = decision_trace.Decision(kind=decision_trace.KIND_AMS)
        decision_trace.add_slots(decision, {"slots": explain, "prefer_lowest": False}, lambda g: f"A1-{g + 1}")
        (entry,) = decision.candidates.values()
        assert entry["verdict"] == "mapped"
        assert entry["detail"]["tray"] == "A1-2 (1)"
        assert entry["id"] is None, "a slot must never read as a printer id in the printer search"

    def test_the_timeline_reads_top_to_bottom(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        row = DecisionTrace(
            id=1,
            first_seen_at=now - timedelta(minutes=10),
            last_seen_at=now,
            repeat_count=20,
            pass_id="q-abc123",
            source="queue",
            kind=decision_trace.KIND_QUEUE,
            queue_item_id=7,
            outcome="hold",
            code="printing",
            summary="Busy: P1S-A",
            data='{"candidates":[{"id":3,"name":"P1S-A","verdict":"rejected","code":"printing",'
            '"detail":{"remaining_min":34}}]}',
            fingerprint="x",
        )
        text = decision_trace.render([row])
        assert "HOLD [printing]" in text
        assert "(×20)" in text
        assert "P1S-A (#3): rejected printing — remaining_min=34" in text
        assert "q-abc123" in text


class TestRetention:
    @pytest.mark.asyncio
    async def test_old_rows_are_pruned(self, farm, recording, monkeypatch):
        now = datetime.now(timezone.utc).replace(tzinfo=None)  # stored as naive UTC
        old = now - timedelta(days=decision_trace.RETENTION_DAYS + 1)
        async with farm.session_maker() as db:
            for at in (old, now):
                db.add(
                    DecisionTrace(
                        first_seen_at=at,
                        last_seen_at=at,
                        repeat_count=1,
                        source="queue",
                        kind=decision_trace.KIND_QUEUE,
                        outcome="hold",
                        fingerprint="x",
                    )
                )
            await db.commit()
        monkeypatch.setattr(decision_trace.recorder, "_last_prune", 0.0)
        with patch("backend.app.core.database.async_session", farm.session_maker):
            await decision_trace.recorder.flush()
        assert len(await _rows(farm)) == 1
