"""Staggered start for the whole queue (fork).

Upstream's staggered start (#752) lives only in the print dialog: sending one
file to several printers gives each group after the first a later
``scheduled_time``. Nothing in the scheduler spaces starts, so jobs that are
already in the queue -- the product planner's, an "Any <model>" job, a stagger
group whose time came while its printers were still busy -- all go out at once
when their printers free up. On 2026-11-30 five plates cleared within a minute
started five prints within 55 seconds: five beds heating on one circuit.

With ``queue_stagger_enabled`` on, the scheduler starts at most
``stagger_group_size`` prints in any ``stagger_interval_minutes`` window, the
two numbers the dialog already uses. A job past the limit keeps its place and
its printer and waits with a reason that says when it goes. It needs nobody,
so the reason reads like "Busy": no notification, and the timeline keeps the
job on its lane.

A start is a queue job whose print command went out (``started_at``), one
being uploaded now (claimed or in flight: it starts within seconds) or one the
current pass selected. All of it is read from the database or the scheduler's
own state each pass, so a restart does not open the gate. Prints the queue did
not send (started on the printer itself) are not counted.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings

ENABLED_KEY = "queue_stagger_enabled"
GROUP_KEY = "stagger_group_size"
INTERVAL_KEY = "stagger_interval_minutes"
# The schema's defaults (schemas/settings.py) and its bounds.
DEFAULT_GROUP = 2
DEFAULT_INTERVAL_MIN = 5

# Start of the waiting reason; frontend/src/utils/serverMessages.ts translates it.
REASON_PREFIX = "Staggered start:"
# The decision trace's code for a printer held back by the limit.
TRACE_CODE = "staggered_start"
# check_queue's log words for such a printer (decision_trace maps them to TRACE_CODE).
BUSY_REASON = "held back by the staggered start"

logger = logging.getLogger(__name__)


def is_stagger_reason(part: str) -> bool:
    """Whether one ``" | "`` part of a waiting reason is this hold."""
    return part.strip().startswith(REASON_PREFIX)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _bounded_int(raw: str | None, default: int, low: int, high: int) -> int:
    try:
        value = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    return min(max(value, low), high)


@dataclass
class StartWindow:
    """The starts of the last interval, and when the next ones may go.

    Times are naive UTC, as the database keeps them. A start still being
    uploaded is put at ``now``: it is about to happen.
    """

    group: int
    interval: timedelta
    now: datetime
    starts: list[datetime]
    # Start times promised to the jobs this pass held, in queue order.
    promised: list[datetime] = field(default_factory=list)

    def has_room(self, selected: int) -> bool:
        """Whether one more print may start now, after the ``selected`` this pass took."""
        recent = sum(1 for s in self.starts if self.now - self.interval < s <= self.now)
        return recent + selected < self.group

    def hold(self, selected: int) -> datetime:
        """When the next held job may start; the jobs held before it this pass go first."""
        starts = sorted([*self.starts, *([self.now] * selected), *self.promised])
        at = max([self.now, *self.promised])
        while True:
            recent = [s for s in starts if at - self.interval < s <= at]
            if len(recent) < self.group:
                break
            # The oldest of them leaves the window: strictly later than `at`.
            at = min(recent) + self.interval
        self.promised.append(at)
        return at

    def reason(self, starts_at: datetime) -> str:
        """The held job's waiting reason."""
        minutes = max(1, math.ceil((starts_at - self.now).total_seconds() / 60))
        interval_min = int(self.interval.total_seconds() // 60)
        return f"{REASON_PREFIX} starts in {minutes} min ({self.group} per {interval_min} min)"

    def facts(self, starts_at: datetime) -> dict[str, object]:
        """What the decision trace keeps about the hold."""
        return {
            "starts_at": starts_at.replace(tzinfo=timezone.utc).isoformat(),
            "group": self.group,
            "interval_min": int(self.interval.total_seconds() // 60),
            "recent_starts": len([s for s in self.starts if self.now - self.interval < s <= self.now]),
        }


async def load(db: AsyncSession, inflight_ids: Iterable[int], now: datetime | None = None) -> StartWindow | None:
    """The window for this queue pass, or None while the setting is off."""
    rows = await db.execute(
        select(Settings.key, Settings.value).where(Settings.key.in_((ENABLED_KEY, GROUP_KEY, INTERVAL_KEY)))
    )
    values: dict[str, str | None] = dict(rows.tuples().all())
    if (values.get(ENABLED_KEY) or "").strip().lower() != "true":
        return None
    group = _bounded_int(values.get(GROUP_KEY), DEFAULT_GROUP, 1, 50)
    interval = timedelta(minutes=_bounded_int(values.get(INTERVAL_KEY), DEFAULT_INTERVAL_MIN, 1, 60))
    now = _naive_utc(now or datetime.now(timezone.utc))
    inflight = {int(i) for i in inflight_ids}

    result = await db.execute(
        select(PrintQueueItem.id, PrintQueueItem.started_at, PrintQueueItem.dispatching_at).where(
            or_(
                PrintQueueItem.started_at > now - interval,
                PrintQueueItem.dispatching_at.is_not(None),
                PrintQueueItem.id.in_(inflight) if inflight else false(),
            )
        )
    )
    starts: list[datetime] = []
    seen: set[int] = set()
    for item_id, started_at, dispatching_at in result.all():
        seen.add(item_id)
        if started_at is not None and (item_id not in inflight and dispatching_at is None):
            starts.append(_naive_utc(started_at))
        else:
            # Claimed, uploading, or both: the print command is seconds away.
            starts.append(now)
    # In flight but not visible yet (the claim commits inside the upload task).
    starts.extend(now for _ in inflight - seen)
    return StartWindow(group=group, interval=interval, now=now, starts=sorted(starts))


async def load_safe(db: AsyncSession, inflight_ids: Iterable[int]) -> StartWindow | None:
    """``load`` for check_queue: a limit that cannot be read holds nothing back."""
    try:
        return await load(db, inflight_ids)
    except Exception as e:
        logger.warning("Staggered start: could not read the recent starts, not limiting this pass: %s", e)
        return None


def trace_hold(decision, printer_id: int | None, name: str | None, window: StartWindow, starts_at: datetime) -> None:
    """Say on the job's decision that the limit held its printer back.

    The matcher has already marked the printer an "Any" job got as chosen;
    that entry is turned into the hold rather than listed twice.
    """
    facts = window.facts(starts_at)
    try:
        for entry in decision.candidates.values():
            if entry.get("id") == printer_id and entry.get("verdict") == "chosen":
                entry["verdict"], entry["code"] = "rejected", TRACE_CODE
                entry.setdefault("detail", {}).update(facts)
                break
        else:
            decision.reject(printer_id, name, TRACE_CODE, **facts)
        decision.note(staggered_start=facts)
    except Exception as e:  # never let the trace break a decision
        logger.debug("Staggered start: trace failed: %s", e)
