"""The decision trace for the product planner and queue reservations (fork; services/decision_trace)."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.services import decision_trace, product_planner as planner
from backend.app.services.queue_reservations import QueueReservations, YieldRule

NOW = datetime(2026, 11, 30, 8, 0)


@pytest.fixture
def recording(monkeypatch):
    decision_trace.recorder.forget()
    monkeypatch.setattr(decision_trace.recorder, "enabled", True)
    token = decision_trace.begin_planner_run()
    yield decision_trace.recorder
    decision_trace.end_planner_run(token)
    decision_trace.recorder.forget()


def _plan():
    option = planner.PlateOption(id=12, model="P1S", duration_s=5400, pieces=((1, 2),))
    on_b = planner.PlannedPlate(
        option=option,
        printer_id=2,
        start=NOW + timedelta(hours=1),
        end=NOW + timedelta(hours=2, minutes=30),
        ready=NOW + timedelta(hours=2, minutes=30),
        pinned=False,
        preferred=1,
        overruled=planner.OVERRULED_EARLIER,
        overruled_by_s=95 * 60,
    )
    result = planner.Plan(
        plates=[on_b],
        ready_at={7: NOW + timedelta(hours=2, minutes=30)},
        cost=6000.0,
        packing=planner.PACK_CHEAPEST,
        alternatives={planner.PACK_CHEAPEST: 6000.0, planner.PACK_WHOLE: 7200.0},
        caps={("P1S", "loose"): 2},
    )
    inputs = planner.PlanInputs(
        now=NOW,
        parts=[],
        options=[option],
        printers=[
            planner.PlannerPrinter(id=1, model="P1S", free_at=NOW + timedelta(hours=3)),
            planner.PlannerPrinter(id=2, model="P1S", free_at=NOW + timedelta(hours=1)),
        ],
        orders=[planner.OrderNeed(id=7, units=2, due=NOW + timedelta(days=1))],
        stock={},
    )
    return result, on_b, inputs


class TestPlannerPlan:
    def test_the_plates_and_what_the_choice_compared(self, recording):
        result, on_b, inputs = _plan()

        decision_trace.planner_plan([5], result, [on_b], lambda pid: f"{pid}:box.3mf", [], inputs)

        (decision,) = recording._buffer
        assert decision.kind == decision_trace.KIND_PLANNER
        assert decision.source == decision_trace.SOURCE_PLANNER
        assert decision.pass_id and decision.pass_id.startswith("p-")
        assert decision.outcome == "planned"
        (plate,) = decision.candidates.values()
        assert plate["id"] == 2, "the printer is the candidate's id, so the printer's timeline finds it"
        assert plate["code"] == "overruled_earlier"
        assert plate["detail"]["preferred"] == 1
        assert plate["detail"]["sooner_by_min"] == 95
        facts = decision.facts
        assert facts["products"] == [5]
        assert facts["by_packing"] == {"cheapest": 100, "whole": 120}
        assert [p["id"] for p in facts["printers"]] == [1, 2]
        assert facts["orders"][0]["ready"] == "2026-11-30 10:30"

    def test_the_same_plan_later_is_the_same_decision(self, recording):
        result, on_b, inputs = _plan()
        decision_trace.planner_plan([5], result, [on_b], str, [], inputs)
        moved = planner.PlannedPlate(**{**on_b.__dict__, "start": on_b.start + timedelta(minutes=10)})
        decision_trace.planner_plan([5], result, [moved], str, [], inputs)

        first, second = recording._buffer
        assert first.fingerprint() == second.fingerprint(), "times move on every replan; the choice did not"

    def test_a_job_says_why_its_printer(self, recording):
        _result, on_b, _inputs = _plan()
        item = SimpleNamespace(id=31, created_at=NOW, library_file_id=4)

        decision_trace.planner_job(item, on_b, "planned", "12:box.3mf", 5)

        (job,) = recording._buffer
        assert job.kind == decision_trace.KIND_PLANNER_JOB
        assert job.queue_item_id == 31
        assert job.printer_id == 2
        assert job.code == "overruled_earlier"
        assert "preferred printer #1 overruled" in job.summary

    def test_a_failed_plan_drops_what_it_decided(self, recording):
        result, on_b, inputs = _plan()
        decision_trace.planner_plan([5], result, [on_b], str, [], inputs)
        decision_trace.planner_job(SimpleNamespace(id=31, created_at=NOW), on_b, "planned", "x", 5)
        decision_trace.planner_plan([6], result, [on_b], str, [], inputs)

        decision_trace.planner_failed([5], RuntimeError("boom"))

        kinds = [(d.kind, d.outcome, d.facts.get("products") or d.facts.get("product")) for d in recording._buffer]
        assert kinds == [
            (decision_trace.KIND_PLANNER, "planned", [6]),
            (decision_trace.KIND_PLANNER, "failed", None),
        ]


class TestReservationFacts:
    def _reservations(self, *, usable=True, source="plan"):
        printer = SimpleNamespace(id=2, model="P1S", location="", is_active=True)
        return QueueReservations(
            rows={9: 2},
            printers={2: printer},
            usable=frozenset({2}) if usable else frozenset(),
            sources={9: source},
            rule=YieldRule(enabled=True, prefer_min_s=1800, prefer_pct=25.0),
        )

    def _item(self):
        return SimpleNamespace(
            id=9, printer_id=None, target_model="P1S", target_location=None, variants=[], print_time_seconds=3600
        )

    def test_a_planner_hold_says_when_it_gives_way(self):
        status = SimpleNamespace(state="RUNNING", remaining_time=45)
        with patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=status):
            facts = decision_trace.reservation_facts(self._item(), self._reservations(), 2, None)
        assert facts["holds"] is True
        assert facts["soft"] is True
        assert facts["margin_min"] == 30
        assert facts["remaining_min"] == 45
        assert facts["may_yield"] is True

    def test_a_hold_on_an_offline_printer_says_why_it_does_not_hold(self):
        facts = decision_trace.reservation_facts(self._item(), self._reservations(usable=False, source="user"), 2, None)
        assert facts["holds"] is False
        assert facts["why_not"] == "printer offline, no Auto On plug"
        assert facts["soft"] is False
