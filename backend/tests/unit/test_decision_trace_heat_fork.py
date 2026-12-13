"""The decision trace for heating, drying and smart plugs (fork; services/decision_trace).

Runs the scheduler's own preheat, keep-warm, auto-drying and wake steps the way
their tests do, with the recorder on, and reads what it would write.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import decision_trace
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit import test_scheduler_keep_warm as keep_warm, test_scheduler_preheat as preheat
from backend.tests.unit.test_scheduler_auto_drying import TestAmbientDrying, TestPlateHoldDoesNotGateDrying


@pytest.fixture
def recording(monkeypatch):
    decision_trace.recorder.forget()
    monkeypatch.setattr(decision_trace.recorder, "enabled", True)
    yield decision_trace.recorder
    decision_trace.recorder.forget()


def _of(recorder, kind):
    return [d for d in recorder._buffer if d.kind == kind]


class TestPreheat:
    @pytest.mark.asyncio
    async def test_a_job_turned_off_says_so(self, recording):
        scheduler = PrintScheduler()
        item = SimpleNamespace(id=42, preheat_override="off", preheat_chamber_target_override=None)
        with patch("backend.app.services.print_scheduler.printer_manager"):
            await scheduler._preheat_and_soak(
                AsyncMock(), item, preheat._make_printer("H2D"), preheat.archive.__wrapped__()
            )

        (decision,) = _of(recording, decision_trace.KIND_PREHEAT)
        assert (decision.outcome, decision.code) == ("skipped", "override_off")
        assert decision.queue_item_id == 42
        assert decision.printer_id == 7

    @pytest.mark.asyncio
    async def test_a_pla_print_needs_no_chamber(self, recording):
        scheduler = PrintScheduler()
        item = SimpleNamespace(id=42, preheat_override="inherit", preheat_chamber_target_override=None)
        with (
            patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
            patch.object(scheduler, "_get_int_setting", preheat._ints()),
            patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
        ):
            pm.get_client.return_value = preheat._make_client()
            pm.get_status.return_value = preheat._make_state(trays=["PLA"])
            await scheduler._preheat_and_soak(
                AsyncMock(), item, preheat._make_printer("H2D"), preheat.archive.__wrapped__()
            )

        (decision,) = _of(recording, decision_trace.KIND_PREHEAT)
        assert (decision.outcome, decision.code) == ("skipped", "no_chamber_need")
        assert decision.facts["chamber_source"] == "filament-map"

    @pytest.mark.asyncio
    async def test_a_forced_preheat_runs_and_says_how_it_ended(self, recording):
        scheduler = PrintScheduler()
        item = SimpleNamespace(id=42, preheat_override="on", preheat_chamber_target_override=None)
        with (
            patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
            patch.object(scheduler, "_get_int_setting", preheat._ints(preheat_soak_seconds=0)),
            patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
            patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
        ):
            pm.get_client.return_value = preheat._make_client()
            pm.get_status.return_value = preheat._make_state(60.0, 0.0, trays=["PLA"])
            await scheduler._preheat_and_soak(
                AsyncMock(), item, preheat._make_printer("H2D"), preheat.archive.__wrapped__()
            )

        (decision,) = _of(recording, decision_trace.KIND_PREHEAT)
        assert (decision.outcome, decision.code) == ("done", "target_reached")
        assert decision.facts["bed_target"] == 60

    @pytest.mark.asyncio
    async def test_start_now_during_the_soak_says_so(self, recording):
        """Start now (#3839) cut the soak short: not "target reached" with the whole soak."""
        scheduler = PrintScheduler()
        item = SimpleNamespace(id=42, preheat_override="on", preheat_chamber_target_override=None)

        async def soak_cut_short(item_id, seconds):
            if seconds >= 600:  # the soak, not a poll of the wait
                scheduler._skip_preheat.add(item_id)
            return True

        with (
            patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
            patch.object(scheduler, "_get_int_setting", preheat._ints(preheat_soak_seconds=600)),
            patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
            patch.object(scheduler, "_preheat_sleep", AsyncMock(side_effect=soak_cut_short)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
            patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
        ):
            pm.get_client.return_value = preheat._make_client()
            pm.get_status.return_value = preheat._make_state(60.0, 0.0, trays=["PLA"])
            assert await scheduler._preheat_and_soak(
                AsyncMock(), item, preheat._make_printer("H2D"), preheat.archive.__wrapped__()
            )

        (decision,) = _of(recording, decision_trace.KIND_PREHEAT)
        assert (decision.outcome, decision.code) == ("done", "start_now")
        assert decision.facts["soaked_s"] < 600


class TestKeepWarm:
    @pytest.mark.asyncio
    async def test_a_held_bed_names_the_next_job(self, recording):
        scheduler = PrintScheduler()
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = keep_warm._make_state()
            pm.get_client.return_value = keep_warm._make_client()
            await keep_warm._run(scheduler, items=[keep_warm._make_item(item_id=5)])

        (decision,) = _of(recording, decision_trace.KIND_KEEP_WARM)
        assert (decision.outcome, decision.code) == ("held", "next_job_needs_chamber_heat")
        assert decision.queue_item_id == 5
        assert decision.printer_id == keep_warm.PRINTER_ID

    @pytest.mark.asyncio
    async def test_a_job_without_chamber_need_is_not_held_for(self, recording):
        scheduler = PrintScheduler()
        item = keep_warm._make_item(preheat_chamber_target_override=0)
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = keep_warm._make_state()
            pm.get_client.return_value = keep_warm._make_client()
            await keep_warm._run(scheduler, items=[item])

        (decision,) = _of(recording, decision_trace.KIND_KEEP_WARM)
        assert (decision.outcome, decision.code) == ("skipped", "no_chamber_need")

    @pytest.mark.asyncio
    async def test_a_printing_printer_writes_nothing(self, recording):
        scheduler = PrintScheduler()
        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = keep_warm._make_state(state="RUNNING")
            pm.get_client.return_value = keep_warm._make_client()
            await keep_warm._run(scheduler)

        assert _of(recording, decision_trace.KIND_KEEP_WARM) == []


class TestAutoDrying:
    @staticmethod
    def _db():
        return TestPlateHoldDoesNotGateDrying._db(None)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    @patch("backend.app.services.print_scheduler.supports_drying", return_value=True)
    async def test_a_started_cycle_says_why_and_how(self, _sd, pm, recording):
        scheduler = PrintScheduler()
        pm.get_status.return_value = TestPlateHoldDoesNotGateDrying._finished_printer_state()
        pm.is_connected.return_value = True
        pm.get_model.return_value = "P2S"
        pm.send_drying_command.return_value = True
        scheduler._is_printer_idle = MagicMock(return_value=True)

        await scheduler._check_auto_drying(self._db(), [], set())

        (decision,) = _of(recording, decision_trace.KIND_DRYING)
        assert (decision.outcome, decision.code) == ("started", "humidity_above_threshold")
        assert decision.facts["humidity"] == 75
        assert decision.facts["threshold"] == 60
        assert decision.facts["temp"] == 45
        assert decision.dedup_key == "ams:0"

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    @patch("backend.app.services.print_scheduler.supports_drying", return_value=True)
    async def test_a_printing_printer_with_a_dryer_says_it_waits(self, _sd, pm, recording):
        scheduler = PrintScheduler()
        state = TestPlateHoldDoesNotGateDrying._finished_printer_state()
        state.state = "RUNNING"
        pm.get_status.return_value = state
        pm.is_connected.return_value = True
        pm.get_model.return_value = "P1S"

        await scheduler._check_auto_drying(self._db(), [], {1})

        (decision,) = _of(recording, decision_trace.KIND_DRYING)
        assert (decision.outcome, decision.code) == ("skipped", "printing")
        assert decision.dedup_key == "printer"

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    @patch("backend.app.services.print_scheduler.supports_drying", return_value=True)
    async def test_a_printer_without_a_dryer_writes_nothing(self, _sd, pm, recording):
        scheduler = PrintScheduler()
        state = TestPlateHoldDoesNotGateDrying._finished_printer_state()
        state.state = "RUNNING"
        state.raw_data = {"ams": [{"id": 0, "module_type": "ams", "tray": []}]}
        pm.get_status.return_value = state
        pm.is_connected.return_value = True
        pm.get_model.return_value = "P1S"

        await scheduler._check_auto_drying(self._db(), [], {1})

        assert _of(recording, decision_trace.KIND_DRYING) == []


class TestWake:
    @staticmethod
    def _candidate():
        return SimpleNamespace(
            target_model="P1S",
            sliced_nozzle=None,
            extruder_nozzles=None,  # upstream's nozzle per side (#3814)
            required_filament_types=None,
            filament_overrides=None,
        )

    @pytest.mark.asyncio
    async def test_an_offline_printer_without_a_plug_is_named(self, recording):
        scheduler = PrintScheduler()
        printer = SimpleNamespace(id=3, name="P1S-C")
        with (
            patch.object(scheduler, "_printers_for_model", AsyncMock(return_value=[printer])),
            patch("backend.app.services.print_scheduler._filament_constraints", return_value=(None, None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
        ):
            pm.is_connected.return_value = False
            woken, attempted = await scheduler._wake_printer_for_model(
                AsyncMock(), [self._candidate()], None, set(), set(), False
            )

        assert (woken, attempted) == (None, None)
        (decision,) = _of(recording, decision_trace.KIND_POWER_WAKE)
        assert (decision.outcome, decision.code) == ("nothing", "no_printer_to_wake")
        (only,) = decision.candidates.values()
        assert (only["id"], only["code"]) == (3, "offline_no_plug")

    @pytest.mark.asyncio
    async def test_a_printer_switched_on_is_the_choice(self, recording):
        scheduler = PrintScheduler()
        printer = SimpleNamespace(id=3, name="P1S-C")
        plug = SimpleNamespace(id=11, name="Plug C", printer_id=3, ha_entity_id=None, controls_printer_power=True)
        with (
            patch.object(scheduler, "_printers_for_model", AsyncMock(return_value=[printer])),
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[plug])),
            patch.object(scheduler, "_auto_on_plugs", MagicMock(return_value=[plug])),
            patch.object(scheduler, "_power_on_and_wait", AsyncMock(return_value=True)),
            patch.object(scheduler, "_cached_filament_shortfall", MagicMock(return_value=None)),
            patch("backend.app.services.print_scheduler._filament_constraints", return_value=(None, None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
        ):
            pm.is_connected.return_value = False
            pm.is_awaiting_plate_clear.return_value = False
            pm.get_status.return_value = None
            woken, _attempted = await scheduler._wake_printer_for_model(
                AsyncMock(), [self._candidate()], None, set(), {3}, False
            )

        assert woken == 3
        (decision,) = _of(recording, decision_trace.KIND_POWER_WAKE)
        assert (decision.outcome, decision.code, decision.printer_id) == ("woke", "no_printer_free", 3)

    @pytest.mark.asyncio
    async def test_no_offline_printer_writes_nothing(self, recording):
        scheduler = PrintScheduler()
        printer = SimpleNamespace(id=3, name="P1S-C")
        with (
            patch.object(scheduler, "_printers_for_model", AsyncMock(return_value=[printer])),
            patch("backend.app.services.print_scheduler._filament_constraints", return_value=(None, None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
        ):
            pm.is_connected.return_value = True
            await scheduler._wake_printer_for_model(AsyncMock(), [self._candidate()], None, set(), {3}, False)

        assert _of(recording, decision_trace.KIND_POWER_WAKE) == []


class TestPlannerStaffing:
    def test_the_plan_says_when_someone_is_there(self, recording):
        from datetime import datetime, timedelta

        from backend.app.services import product_planner as planner

        now = datetime(2026, 11, 30, 2, 0)
        inputs = planner.PlanInputs(
            now=now,
            parts=[],
            options=[],
            printers=[],
            orders=[],
            stock={},
            staffed_at=lambda at: at.replace(hour=8),
            ready_after=lambda at: at + timedelta(hours=6),
        )
        result = planner.Plan(plates=[], ready_at={}, cost=0.0)
        decision_trace.planner_plan([1], result, [], str, [], inputs)

        (decision,) = recording._buffer
        assert decision.facts["next_staffed"] == "2026-11-30 08:00"
        assert decision.facts["cleared_if_done_now"] == "2026-11-30 08:00"


def test_ambient_helpers_still_exist():
    """This file leans on the drying tests' helpers; fail loudly if they move."""
    assert callable(TestAmbientDrying._make_db_side_effect)
    assert callable(TestAmbientDrying._make_setting)
