"""Print hours copied from the printer's own counter (fork; services/printer_hours).

The total set by hand holds below Bambuddy's own count too (the offset goes
negative), and when it was set, and to what, comes back with the maintenance
overview for the printer card.
"""

import json
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.settings import Settings
from backend.app.services import printer_hours


def _overview(rows: list[dict], printer_id: int) -> dict:
    return next(r for r in rows if r["printer_id"] == printer_id)


class TestSetFromThePrinter:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_total_below_bambuddys_count_holds(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="Counted too much", runtime_seconds=100 * 3600)

        response = await async_client.patch(
            f"/api/v1/maintenance/printers/{printer.id}/hours", params={"total_hours": 40}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["total_hours"] == 40
        assert data["offset_hours"] == pytest.approx(-60.0)
        assert data["hours_set_at"]
        overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer.id}")).json()
        assert overview["total_print_hours"] == pytest.approx(40.0)
        assert overview["hours_set_total"] == pytest.approx(40.0)
        assert overview["hours_set_at"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_negative_total_is_refused(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="No negative hours")

        response = await async_client.patch(
            f"/api/v1/maintenance/printers/{printer.id}/hours", params={"total_hours": -5}
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_overview_says_which_printers_were_set(self, async_client: AsyncClient, printer_factory):
        set_one = await printer_factory(name="Set", runtime_seconds=3600)
        counted = await printer_factory(name="Counted", runtime_seconds=7200)
        await async_client.patch(f"/api/v1/maintenance/printers/{set_one.id}/hours", params={"total_hours": 900})

        rows = (await async_client.get("/api/v1/maintenance/overview")).json()

        assert _overview(rows, set_one.id)["hours_set_total"] == pytest.approx(900.0)
        assert _overview(rows, set_one.id)["total_print_hours"] == pytest.approx(900.0)
        assert _overview(rows, counted.id)["hours_set_at"] is None
        assert _overview(rows, counted.id)["hours_set_total"] is None
        assert _overview(rows, counted.id)["total_print_hours"] == pytest.approx(2.0)


class TestTheSettingsRow:
    @pytest.mark.asyncio
    async def test_setting_again_replaces_and_deleted_printers_drop_out(self, db_session, printer_factory):
        kept = await printer_factory(name="Kept")
        at = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        db_session.add(
            Settings(
                key=printer_hours.PRINTER_HOURS_SET_KEY,
                value=json.dumps({"9999": {"at": at.isoformat(), "total": 5}}),
            )
        )
        await db_session.commit()

        await printer_hours.record_hours_set(db_session, kept.id, 100.0, at=at)
        await printer_hours.record_hours_set(db_session, kept.id, 120.5)
        await db_session.commit()

        stored = await printer_hours.read_hours_set(db_session)
        assert set(stored) == {kept.id}
        assert stored[kept.id].total == pytest.approx(120.5)
        assert stored[kept.id].at > at
        raw = (
            await db_session.execute(select(Settings.value).where(Settings.key == printer_hours.PRINTER_HOURS_SET_KEY))
        ).scalar()
        assert "9999" not in json.loads(raw)


class TestParsing:
    def test_a_broken_row_reads_as_nothing_set(self):
        assert printer_hours._parse(None) == {}
        assert printer_hours._parse("not json") == {}
        assert printer_hours._parse("[1, 2]") == {}

    def test_bad_entries_are_skipped_and_naive_times_are_utc(self):
        parsed = printer_hours._parse(
            json.dumps(
                {
                    "1": {"at": "2026-11-30T10:00:00", "total": 12},
                    "2": {"at": "yesterday", "total": 3},
                    "3": {"total": 3},
                    "4": {"at": "2026-11-30T10:00:00", "total": "NaN"},
                    "x": {"at": "2026-11-30T10:00:00", "total": 1},
                }
            )
        )
        assert set(parsed) == {1}
        assert parsed[1].at.tzinfo is not None
        assert parsed[1].total == 12

    def test_the_trace_names_only_printers_that_were_set(self):
        at = datetime(2026, 11, 30, 9, 30, tzinfo=timezone.utc)
        hours_set = {1: printer_hours.HoursSet(at, 10.0)}
        assert printer_hours.trace_detail(hours_set, 1) == {"hours_set_at": "2026-11-30T09:30:00+00:00"}
        assert printer_hours.trace_detail(hours_set, 2) == {}
