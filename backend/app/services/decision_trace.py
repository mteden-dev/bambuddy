"""Why the queue did what it did (fork): the decision trace.

Every queue pass decides, for each pending job, whether it goes out and on
which printer; the dispatch then maps the file's filaments to trays, weighs
the spools and reads the file for its printer model. The queue row keeps only
the latest answer, worded for the user (``waiting_reason``), and bambuddy.log
rotates and cannot be read over the API. This module keeps the answers
themselves, with the printers or trays each one weighed and why every one of
them was or was not taken, so "why did printer X take job Y and not Z" still
has an answer the next day.

Shape
-----
A ``Decision`` is one answer: its ``kind`` (``queue.select``, ``ams.mapping``,
``filament.deficit``, ``guard.model``, ``dispatch.result``), what it is about
(job, printer, file), its ``outcome`` and main reason ``code``, a one-line
``summary``, the ``candidates`` it weighed (each with a verdict, a reason code
and details) and the ``facts`` it was made on (settings, reservation, tags).

A queue pass is a ``DecisionPass``: one ``queue.select`` decision per job it
looked at, plus whatever the checks inside it decided. Its ``pass_id`` is also
the trace id of every bambuddy.log line the pass (and the uploads it starts)
writes, so a row leads straight to the log lines around it.

Volume
------
A pass runs every 30 s, so a job waiting six hours would write the same answer
720 times. A decision is therefore written only when it changes. Its
fingerprint is the outcome, the reason code, the printer and every candidate's
verdict, code and details, leaving out what moves on every pass (minutes left,
grams, the free-text "why"; see ``VOLATILE``). The same fingerprint as the last
row for that job, kind and printer only moves that row's ``last_seen_at`` on
and adds to its ``repeat_count``.

Safety
------
Recording never changes a decision and never stops the queue: every entry
point catches its own errors (logged at debug level), and rows are written
once per pass, in their own session, after the scheduler has committed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import subprocess
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

KIND_QUEUE = "queue.select"
KIND_AMS = "ams.mapping"
KIND_DEFICIT = "filament.deficit"
KIND_GUARD = "guard.model"
KIND_DISPATCH = "dispatch.result"
KIND_PLANNER = "planner.plan"
KIND_PLANNER_JOB = "planner.job"
KIND_PREHEAT = "heat.preheat"
KIND_KEEP_WARM = "heat.keep_warm"
KIND_DRYING = "drying.auto"
KIND_POWER_WAKE = "power.wake"
KIND_POWER_OFF = "power.off"
KINDS = (
    KIND_QUEUE,
    KIND_AMS,
    KIND_DEFICIT,
    KIND_GUARD,
    KIND_DISPATCH,
    KIND_PLANNER,
    KIND_PLANNER_JOB,
    KIND_PREHEAT,
    KIND_KEEP_WARM,
    KIND_DRYING,
    KIND_POWER_WAKE,
    KIND_POWER_OFF,
)

SOURCE_QUEUE = "queue"
SOURCE_DISPATCH = "dispatch"
SOURCE_PLANNER = "planner"
SOURCE_OTHER = "other"

RETENTION_DAYS = 30
_MAX_CANDIDATES = 60
_MAX_TEXT = 600
_MAX_BUFFER = 5000
_MAX_REMEMBERED = 20000
_PRUNE_EVERY_S = 3600.0

# Detail keys whose values move from one pass to the next without the decision
# changing: left out of the fingerprint, kept in the row.
VOLATILE = frozenset(
    {
        "why",
        "remaining_min",
        "remaining_s",
        "retry_in_s",
        "remain",
        "remain_pct",
        "remaining_g",
        "left_g",
        "need_g",
        "have_g",
        "hours",
        "last_finished",
        "alternatives",
        "position",
        "by_position",
        "deltaE",
        "rank",
        "state",
        "printing",
        "start",
        "end",
        "ready",
    }
)

# Why a printer was out of a pass, from the words check_queue's mark_busy
# records it with (the text is kept as "why", so an unknown one loses nothing).
_EXCLUSION_CODES = (
    ("an item is already printing on it", "printing"),
    ("selected for dispatch in this pass", "claimed"),
    ("still inside its post-dispatch hold window", "dispatch_hold"),
    ("an upload to it is still in flight", "upload_in_flight"),
    ("its file service refused", "upload_refused"),
    ("smart-plug power-on failed", "power_on_failed"),
    ("offline, with no smart plug", "offline_no_plug"),
    ("not idle", "not_idle"),
    ("drying", "drying"),
    ("holding its place", "library_row_in_use"),
    ("held back by the staggered start", "staggered_start"),  # services/start_stagger
)

# skip_reasons keys check_queue counts that mean the job will go out soon on
# its own: the pass only put it off.
_DEFERRING_SKIPS = frozenset({"library_row_in_use", "powered_on_printer"})


def exclusion_code(reason: str | None) -> str:
    """The reason code of a printer check_queue took out of a pass with ``reason``."""
    text = (reason or "").strip().lower()
    for prefix, code in _EXCLUSION_CODES:
        if text.startswith(prefix):
            return code
    return "busy"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _jsonable(value: Any, depth: int = 0) -> Any:
    """``value`` as plain JSON data: sets sorted, floats rounded, text capped."""
    if depth > 6:
        return str(value)[:_MAX_TEXT]
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, str):
        return value if len(value) <= _MAX_TEXT else value[:_MAX_TEXT] + "…"
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return value.name
    if isinstance(value, dict):
        return {str(k): _jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        items = [_jsonable(v, depth + 1) for v in value]
        try:
            return sorted(items)
        except TypeError:
            return items
    if isinstance(value, (list, tuple)):
        return [_jsonable(v, depth + 1) for v in value]
    return str(value)[:_MAX_TEXT]


def _stable(detail: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (detail or {}).items() if k not in VOLATILE}


@dataclass(eq=False)
class Decision:
    """One answer of the scheduler, with what it weighed. See the module docstring."""

    kind: str
    source: str = SOURCE_QUEUE
    pass_id: str | None = None
    queue_item_id: int | None = None
    item_created_at: datetime | None = None
    printer_id: int | None = None
    archive_id: int | None = None
    library_file_id: int | None = None
    outcome: str = ""
    code: str | None = None
    summary: str | None = None
    # Insertion-ordered: the order the candidates were weighed in. Keyed by
    # printer (and model, for a cross-model job), so a printer weighed again in
    # the same pass keeps its place and shows the last verdict.
    candidates: dict[str, dict[str, Any]] = field(default_factory=dict)
    facts: dict[str, Any] = field(default_factory=dict)
    at: datetime = field(default_factory=_now)
    # Set by check_queue for an "Any <model>" job: why a printer is outside the
    # printers the job may use (its creator's, its tags, its reservation).
    scope_reason: Callable[[int], tuple[str, dict[str, Any]]] | None = field(default=None, repr=False)
    # Printers this job alone may not take this pass, with why (its failed last print).
    exclusions: dict[int, tuple[str, dict[str, Any]]] = field(default_factory=dict, repr=False)
    # What else, beside kind, job and printer, makes two decisions about the same
    # thing (a planner run is about its products).
    dedup_key: str | None = None
    _pass: DecisionPass | None = field(default=None, repr=False)
    _queued: bool = field(default=False, repr=False)

    enabled = True

    # --- building ---------------------------------------------------------

    def candidate(
        self,
        printer_id: int | None,
        name: str | None,
        verdict: str,
        code: str,
        *,
        model: str | None = None,
        key: str | None = None,
        **detail: Any,
    ) -> None:
        """Weigh one printer (or tray, or slot, with ``key``)."""
        try:
            entry: dict[str, Any] = {"id": printer_id, "name": name or "", "verdict": verdict, "code": code}
            if model:
                entry["model"] = model
            clean = {k: _jsonable(v) for k, v in detail.items() if v is not None}
            if clean:
                entry["detail"] = clean
            self.candidates[key or f"{printer_id}:{model or ''}"] = entry
        except Exception as e:  # never let the trace break a decision
            logger.debug("decision trace: candidate failed: %s", e)

    def reject(self, printer_id: int | None, name: str | None, code: str, **detail: Any) -> None:
        self.candidate(printer_id, name, "rejected", code, **detail)

    def choose(self, printer_id: int | None, name: str | None, code: str = "first_eligible", **detail: Any) -> None:
        self.candidate(printer_id, name, "chosen", code, **detail)

    def note(self, **facts: Any) -> None:
        """Record what the decision was made on."""
        try:
            self.facts.update({k: _jsonable(v) for k, v in facts.items()})
        except Exception as e:
            logger.debug("decision trace: note failed: %s", e)

    def exclude(self, printer_id: int, code: str, **detail: Any) -> None:
        """Take ``printer_id`` out for this job only, with why."""
        self.exclusions[printer_id] = (code, detail)

    def exclusion(self, printer_id: int) -> tuple[str, dict[str, Any]]:
        """Why ``printer_id`` was not available to this job this pass."""
        if printer_id in self.exclusions:
            return self.exclusions[printer_id]
        if self._pass is not None:
            return self._pass.exclusion(printer_id)
        return "excluded", {}

    def scope_from(self, *, item: Any, creator_scope: Any, tag_routing: Any, reservations: Any) -> None:
        """What limits an "Any <model>" job's printers: its creator's, its tags, its reservation."""
        try:

            def reason(printer_id: int) -> tuple[str, dict[str, Any]]:
                return scope_refusal(
                    printer_id,
                    item=item,
                    creator_scope=creator_scope,
                    tag_routing=tag_routing,
                    reservations=reservations,
                )

            self.scope_reason = reason
            facts: dict[str, Any] = {}
            if creator_scope is not None and not creator_scope.is_unrestricted:
                facts["creator_scope"] = sorted(creator_scope.printer_ids or ())
            if tag_routing is not None and (wanted := tag_routing.wanted(item)):
                facts["tags_wanted"] = tag_routing.label(wanted)
            scope = creator_scope
            if tag_routing is not None and scope is not None:
                scope = scope.intersect(tag_routing.scope(item))
            if reservations is not None and (reserved_for := reservations.stored_printer(item)) is not None:
                facts["reservation"] = reservation_facts(item, reservations, reserved_for, scope)
            elif reservations is not None and (priority := priority_facts(item, reservations, scope)):
                facts["tag_priority"] = priority
            self.note(**facts)
        except Exception as e:
            logger.debug("decision trace: scope facts failed: %s", e)

    def out_of_scope(self, printer_id: int) -> tuple[str, dict[str, Any]]:
        """Why ``printer_id`` is not one of the printers this job may use."""
        if self.scope_reason is not None:
            try:
                return self.scope_reason(printer_id)
            except Exception as e:
                logger.debug("decision trace: scope reason failed: %s", e)
        return "out_of_scope", {}

    def finish(
        self,
        outcome: str,
        code: str | None = None,
        summary: str | None = None,
        *,
        printer_id: int | None = None,
    ) -> None:
        """Set the answer. A decision outside an open pass is queued for writing now."""
        self.outcome = outcome
        if code:
            self.code = code
        if summary is not None:
            self.summary = summary
        if printer_id is not None:
            self.printer_id = printer_id
        if not self._queued and (self._pass is None or self._pass.closed):
            self._queued = True
            recorder.add(self)

    # --- reading ----------------------------------------------------------

    def fingerprint(self) -> str:
        """What makes this the same decision as another (see the module docstring)."""
        candidates = [
            [key, c.get("verdict"), c.get("code"), _stable(c.get("detail"))] for key, c in self.candidates.items()
        ]
        payload = [self.kind, self.outcome, self.code, self.printer_id, candidates]
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def data(self) -> dict[str, Any]:
        candidates = list(self.candidates.values())
        out: dict[str, Any] = {"candidates": candidates[:_MAX_CANDIDATES]}
        if len(candidates) > _MAX_CANDIDATES:
            out["candidates_dropped"] = len(candidates) - _MAX_CANDIDATES
        if self.facts:
            out["facts"] = self.facts
        return out


class NullDecision(Decision):
    """A decision that records nothing: the default where no trace is wanted."""

    enabled = False

    def candidate(self, *args: Any, **kwargs: Any) -> None:
        return None

    def note(self, **facts: Any) -> None:
        return None

    def exclude(self, *args: Any, **kwargs: Any) -> None:
        return None

    def scope_from(self, **kwargs: Any) -> None:
        return None

    def finish(self, *args: Any, **kwargs: Any) -> None:
        return None


NO_DECISION = NullDecision(kind="")


class DecisionPass:
    """One queue pass: a ``queue.select`` decision per job, and what it was made on."""

    def __init__(self, source: str = SOURCE_QUEUE):
        self.pass_id = "q-" + secrets.token_hex(3)
        self.source = source
        self.started_at = _now()
        self.decisions: list[Decision] = []
        self.closed = False
        # printer id -> (code, detail): why it was out of this pass.
        self.excluded: dict[int, tuple[str, dict[str, Any]]] = {}
        self.facts: dict[str, Any] = {}
        # printer id -> name, for the printers pinned jobs name.
        self.names: dict[int, str] = {}
        self._current: Decision | None = None
        self._current_item: Any = None
        self._pinned_printer: int | None = None
        self._skip_reasons: dict[str, int] | None = None
        self._dispatch_ids: list[int] | None = None
        self._skip_before: dict[str, int] = {}
        self._tokens: tuple[Token, Token] | None = None

    # --- what the pass shares between jobs --------------------------------

    def watch(self, *, skip_reasons: dict[str, int], dispatch_ids: list[int]) -> None:
        """The pass's own tallies, read to tell how each job left the loop."""
        self._skip_reasons = skip_reasons
        self._dispatch_ids = dispatch_ids

    def note(self, **facts: Any) -> None:
        try:
            self.facts.update({k: _jsonable(v) for k, v in facts.items()})
        except Exception as e:
            logger.debug("decision trace: pass note failed: %s", e)

    def exclude(self, printer_id: int, reason: str) -> None:
        """``printer_id`` is out of this pass for ``reason`` (first reason wins, as in check_queue)."""
        if printer_id not in self.excluded:
            self.excluded[printer_id] = (exclusion_code(reason), {"why": reason})

    def exclude_code(self, printer_id: int, code: str, **detail: Any) -> None:
        if printer_id not in self.excluded:
            self.excluded[printer_id] = (code, detail)

    def claim(self, printer_id: int, item_id: int | None) -> None:
        """``printer_id`` goes to job ``item_id`` in this pass."""
        detail: dict[str, Any] = {"by_item": item_id}
        if self._current is not None and self._current.facts.get("position") is not None:
            detail["by_position"] = self._current.facts.get("position")
        self.excluded[printer_id] = ("claimed", detail)

    def exclusion(self, printer_id: int) -> tuple[str, dict[str, Any]]:
        code, detail = self.excluded.get(printer_id, ("excluded", {}))
        return code, dict(detail)

    # --- one job ------------------------------------------------------------

    @property
    def current(self) -> Decision:
        return self._current if self._current is not None else NO_DECISION

    def item(self, item: Any) -> Decision:
        """Start the decision about ``item``, closing the one about the job before it."""
        self._finalize_current()
        decision = Decision(
            kind=KIND_QUEUE,
            source=self.source,
            pass_id=self.pass_id,
            queue_item_id=getattr(item, "id", None),
            item_created_at=getattr(item, "created_at", None),
            printer_id=getattr(item, "printer_id", None),
            archive_id=getattr(item, "archive_id", None),
            library_file_id=getattr(item, "library_file_id", None),
            _pass=self,
        )
        try:
            variants = getattr(item, "variants", None) or []
            decision.note(
                position=getattr(item, "position", None),
                pinned_printer_id=getattr(item, "printer_id", None),
                target_model=getattr(item, "target_model", None),
                target_location=getattr(item, "target_location", None),
                variant_models=[getattr(v, "target_model", None) for v in variants] or None,
                print_time_s=getattr(item, "print_time_seconds", None),
                manual_start=bool(getattr(item, "manual_start", False)),
                filament_short=bool(getattr(item, "filament_short", False)),
                scheduled_time=getattr(item, "scheduled_time", None),
                require_previous_success=bool(getattr(item, "require_previous_success", False)),
                been_jumped=bool(getattr(item, "been_jumped", False)),
                plate_id=getattr(item, "plate_id", None),
            )
        except Exception as e:
            logger.debug("decision trace: item facts failed: %s", e)
        self.decisions.append(decision)
        self._current = decision
        self._current_item = item
        self._pinned_printer = getattr(item, "printer_id", None)
        self._skip_before = dict(self._skip_reasons or {})
        return decision

    def end_items(self) -> None:
        """Close the decision about the last job of the loop."""
        self._finalize_current()

    def decide(self, kind: str, **subject: Any) -> Decision:
        """A decision made inside this pass by a check the current job went through."""
        decision = Decision(kind=kind, source=self.source, pass_id=self.pass_id, _pass=self, **subject)
        self.decisions.append(decision)
        return decision

    def _finalize_current(self) -> None:
        decision, item = self._current, self._current_item
        self._current = None
        self._current_item = None
        if decision is None or item is None:
            return
        try:
            self._finalize(decision, item)
        except Exception as e:
            logger.debug("decision trace: finalize failed for item %s: %s", getattr(item, "id", None), e)
            if not decision.outcome:
                decision.outcome = "unknown"

    def _finalize(self, decision: Decision, item: Any) -> None:
        """Read how the job left the loop: check_queue's exits do not all say."""
        status = getattr(item, "status", "pending")
        waiting = getattr(item, "waiting_reason", None)
        skipped_now = [key for key, n in (self._skip_reasons or {}).items() if n > self._skip_before.get(key, 0)]
        printer_id = getattr(item, "printer_id", None)
        pinned = self._pinned_printer
        if pinned is not None and printer_id is not None and printer_id != pinned:
            pinned = printer_id  # moved to another printer in this pass (a short-filament hold released)
        chosen_code = next((c.get("code") for c in decision.candidates.values() if c.get("verdict") == "chosen"), None)

        if not decision.outcome:
            if self._dispatch_ids is not None and getattr(item, "id", None) in self._dispatch_ids:
                decision.outcome = "selected"
                decision.code = decision.code or chosen_code or ("pinned" if pinned else "matched")
                decision.printer_id = printer_id
            elif status != "pending":
                decision.outcome, decision.code = status, decision.code or status
                decision.summary = getattr(item, "error_message", None)
            elif skipped_now:
                decision.code = decision.code or skipped_now[0]
                decision.outcome = "deferred" if decision.code in _DEFERRING_SKIPS else "hold"
            elif getattr(item, "manual_start", False):
                decision.outcome = "staged"
                decision.code = decision.code or (
                    "filament_short" if getattr(item, "filament_short", False) else "manual_start"
                )
            elif waiting:
                decision.outcome = "hold"
            else:
                # Left for the next pass without a word: edited while the pass ran,
                # or a printer was just switched on and has not reported yet.
                decision.outcome, decision.code = "deferred", decision.code or "next_pass"

        if decision.summary is None and waiting:
            decision.summary = waiting

        # A pinned job weighed one printer: say what it found there.
        if pinned is not None and not any(c.get("id") == pinned for c in decision.candidates.values()):
            name = self.names.get(pinned)
            if decision.outcome == "selected":
                decision.choose(pinned, name, "pinned")
            elif pinned in self.excluded:
                code, detail = self.exclusion(pinned)
                decision.reject(pinned, name, code, **detail)
                decision.code = decision.code or code
            elif decision.outcome in ("hold", "staged"):
                decision.reject(pinned, name, decision.code or "hold", why=waiting)
        if decision.outcome == "hold" and not decision.code:
            decision.code = _hold_code(decision)
        if decision.printer_id is None and pinned is not None:
            decision.printer_id = pinned

    # --- the end of the pass ------------------------------------------------

    def close(self) -> list[Decision]:
        """End the pass; returns the decisions it finished.

        One still without an outcome (a check that started late) is written by
        its own ``finish`` instead, now that the pass is closed.
        """
        self._finalize_current()
        self.closed = True
        finished = []
        for decision in self.decisions:
            if not decision.outcome:
                continue
            decision._queued = True
            if self.facts:
                decision.facts.setdefault("pass", self.facts)
            finished.append(decision)
        return finished


def _hold_code(decision: Decision) -> str:
    """The main reason a job with no printer waits: what held most of its printers."""
    codes = [c.get("code") for c in decision.candidates.values() if c.get("verdict") == "rejected"]
    if not codes:
        return "no_printer"
    counts: dict[str, int] = {}
    for code in codes:
        counts[str(code)] = counts.get(str(code), 0) + 1
    return max(counts.items(), key=lambda kv: kv[1])[0]


_current_pass: ContextVar[DecisionPass | None] = ContextVar("decision_pass", default=None)


def begin_pass(source: str = SOURCE_QUEUE) -> DecisionPass:
    """Open a queue pass; its id becomes the trace id of the log lines it writes."""
    from backend.app.core.trace import trace_id_var

    decision_pass = DecisionPass(source)
    try:
        decision_pass._tokens = (_current_pass.set(decision_pass), trace_id_var.set(decision_pass.pass_id))
    except Exception as e:
        logger.debug("decision trace: begin_pass failed: %s", e)
    return decision_pass


async def end_pass(decision_pass: DecisionPass | None) -> None:
    """Close a queue pass and write what it decided."""
    if decision_pass is None or decision_pass.closed:
        return
    try:
        recorder.extend(decision_pass.close())
    except Exception as e:
        logger.debug("decision trace: closing pass failed: %s", e)
    finally:
        _reset_pass(decision_pass)
    await recorder.flush()


def _reset_pass(decision_pass: DecisionPass) -> None:
    from backend.app.core.trace import trace_id_var

    tokens, decision_pass._tokens = decision_pass._tokens, None
    if tokens is None:
        return
    try:
        _current_pass.reset(tokens[0])
        trace_id_var.reset(tokens[1])
    except ValueError:
        # Reset from another context (a task the pass started): just clear.
        _current_pass.set(None)


def current_pass() -> DecisionPass | None:
    return _current_pass.get()


def wants_detail(decision: Decision) -> bool:
    """Whether to ask a check for its details (an ``explain`` argument) for ``decision``.

    Only while rows are written: the details cost a little, and a check called
    with one more argument than a stand-in for it in a test accepts would fail.
    """
    return decision.enabled and recorder.enabled


def detach_pass() -> None:
    """In a task a pass started (an upload): decide on its own, under the pass's id.

    The task's context is a copy, so this leaves the pass itself open.
    """
    _current_pass.set(None)


def decide(kind: str, *, item: Any = None, printer_id: int | None = None, **subject: Any) -> Decision:
    """A decision about ``item`` on ``printer_id``.

    Inside an open queue pass it belongs to that pass; anywhere else (an upload
    the pass started, a route) it is written once ``finish`` gives it an
    outcome, under the id of the pass that started it, if any.
    """
    try:
        if item is not None:
            subject.setdefault("queue_item_id", getattr(item, "id", None))
            subject.setdefault("item_created_at", getattr(item, "created_at", None))
            subject.setdefault("archive_id", getattr(item, "archive_id", None))
            subject.setdefault("library_file_id", getattr(item, "library_file_id", None))
            if printer_id is None:
                printer_id = getattr(item, "printer_id", None)
        decision_pass = _current_pass.get()
        if decision_pass is not None and not decision_pass.closed:
            return decision_pass.decide(kind, printer_id=printer_id, **subject)
        from backend.app.core.trace import get_trace_id

        trace_id = get_trace_id()
        return Decision(
            kind=kind,
            source=SOURCE_DISPATCH if trace_id.startswith("q-") else SOURCE_OTHER,
            pass_id=trace_id if trace_id and trace_id != "-" else None,
            printer_id=printer_id,
            **subject,
        )
    except Exception as e:
        logger.debug("decision trace: decide failed: %s", e)
        return NO_DECISION


def decide_for_current(kind: str, **subject: Any) -> Decision:
    """A decision about the job the open queue pass is looking at now (a wake for it, say)."""
    decision_pass = _current_pass.get()
    if decision_pass is not None and decision_pass._current is not None:
        subject.setdefault("queue_item_id", decision_pass._current.queue_item_id)
        subject.setdefault("item_created_at", decision_pass._current.item_created_at)
    return decide(kind, **subject)


def _drying_capable(state: Any) -> bool:
    """Whether a printer has an AMS that dries (AMS 2 Pro, AMS HT), from its last status."""
    try:
        units = (getattr(state, "raw_data", None) or {}).get("ams", []) or []
        return any(str(u.get("module_type") or "") in ("n3f", "n3s") for u in units if isinstance(u, dict))
    except Exception:
        return False


def drying_skip(printer_id: int, state: Any) -> Callable[[str], None]:
    """Auto-drying passing a whole printer over: recorded only for a printer that has a dryer."""
    capable = _drying_capable(state)

    def skip(code: str) -> None:
        if capable:
            decide(KIND_DRYING, printer_id=printer_id, dedup_key="printer").finish("skipped", code)

    return skip


def drying_unit(printer_id: int, ams_id: int, humidity: int | None, threshold: int, mid_print: bool) -> Decision:
    """Auto-drying weighing one AMS unit: its humidity against the threshold."""
    decision = decide(KIND_DRYING, printer_id=printer_id, dedup_key=f"ams:{ams_id}")
    decision.note(ams=ams_id, humidity=humidity, threshold=threshold, mid_print=mid_print or None)
    return decision


def scope_refusal(
    printer_id: int,
    *,
    item: Any,
    creator_scope: Any,
    tag_routing: Any,
    reservations: Any,
    attempt_scope: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Why an "Any <model>" job may not use ``printer_id`` (creator, tags, reservation)."""
    if creator_scope is not None and not creator_scope.allows(printer_id):
        return "creator_scope", {}
    if tag_routing is not None:
        refusal = tag_routing.refusal(item, printer_id)
        if refusal:
            return "tags", {"why": refusal.get("detail")}
    if reservations is not None:
        reserved_for = reservations.stored_printer(item)
        if reserved_for is not None and reserved_for != printer_id:
            return "reserved_elsewhere", {
                "reserved_for": reserved_for,
                "source": reservations.source(item),
                "soft": reservations.is_soft(item),
            }
        scope = creator_scope
        if tag_routing is not None and scope is not None:
            scope = scope.intersect(tag_routing.scope(item))
        preferred = (
            reservations.priority_printers(item, scope) if scope is not None else reservations.priority_printers(item)
        )
        if reserved_for is None and preferred and printer_id not in preferred:
            # Fork: printer tags with priority; out of scope only while the job waits for those.
            return "tag_priority_elsewhere", {
                "preferred": sorted(preferred),
                "margin_min": round(reservations.yield_margin_s(item) / 60),
            }
    if attempt_scope is not None and not attempt_scope.allows(printer_id):
        return "out_of_scope", {}
    return "out_of_scope", {}


def add_slots(decision: Decision, explain: dict | None, label: Callable[[int], str] | None = None) -> None:
    """An AMS match as the decision's candidates (one per filament slot) and facts."""
    if not decision.enabled or not explain:
        return

    def name(tray: Any) -> Any:
        if tray is None or label is None or not isinstance(tray, int) or tray < 0:
            return tray
        try:
            return f"{label(tray)} ({tray})"
        except Exception:
            return tray

    try:
        for slot in explain.get("slots") or []:
            tray = slot.get("tray")
            alternatives = [
                {**alt, "tray": name(alt.get("tray"))}
                for alt in (slot.get("alternatives") or [])
                if isinstance(alt, dict)
            ]
            decision.candidate(
                None,
                f"slot {slot.get('slot')}",
                "mapped" if tray is not None and tray >= 0 else "unmapped",
                slot.get("via") or "no_match",
                key=f"slot:{slot.get('slot')}",
                tray=name(tray),
                wanted=" ".join(str(v) for v in (slot.get("type"), slot.get("color")) if v),
                tii=slot.get("tii"),
                nozzle=slot.get("nozzle"),
                forced=slot.get("forced"),
                deltaE=slot.get("deltaE"),
                left_g=slot.get("left_g"),  # fork: services/tray_choice
                alternatives=alternatives or None,
                trays_taken_by_other_slots=[name(t) for t in slot.get("trays_taken_by_other_slots") or []] or None,
            )
        facts = {k: v for k, v in explain.items() if k != "slots"}
        if facts.get("loaded"):
            facts["loaded"] = [
                {**f, "tray": name(f.get("tray"))} if isinstance(f, dict) else f for f in facts["loaded"]
            ]
        decision.note(**facts)
    except Exception as e:
        logger.debug("decision trace: slots failed: %s", e)


def add_deficit(decision: Decision, explain: dict | None) -> None:
    """A filament check as the decision's candidates (one per printed slot) and facts."""
    if not decision.enabled or not explain:
        return
    try:
        for slot in explain.get("slots") or []:
            have = slot.get("have_g")
            verdict = "unknown" if have is None else ("short" if slot.get("short") else "enough")
            ams_id, tray_id = slot.get("ams_id"), slot.get("tray_id")
            decision.candidate(
                None,
                f"slot {slot.get('slot')}",
                verdict,
                "pool" if slot.get("pool") else ("no_amount_on_record" if have is None else "spool"),
                key=f"slot:{slot.get('slot')}",
                ams=ams_id,
                tray=tray_id,
                type=slot.get("type"),
                need_g=slot.get("need_g"),
                have_g=have,
            )
        decision.note(**{k: v for k, v in explain.items() if k != "slots"})
    except Exception as e:
        logger.debug("decision trace: deficit failed: %s", e)


def reservation_facts(item: Any, reservations: Any, reserved_for: int, scope: Any) -> dict[str, Any]:
    """Whether a job's reservation holds this pass, and if it may give way (services/queue_reservations)."""
    from backend.app.services.queue_reservations import job_models, known_remaining_s, model_key

    facts: dict[str, Any] = {"printer": reserved_for, "source": reservations.source(item)}
    try:
        active = reservations.active_printer(item, scope) if scope is not None else reservations.active_printer(item)
        facts["holds"] = active is not None
        if active is None:
            printer = reservations.printers.get(reserved_for)
            if printer is None or not printer.is_active:
                facts["why_not"] = "printer gone or inactive"
            elif reserved_for not in reservations.usable:
                facts["why_not"] = "printer offline, no Auto On plug"
            elif model_key(printer.model) not in job_models(item):
                facts["why_not"] = "printer of another model"
            elif item.target_location and (printer.location or "") != item.target_location:
                facts["why_not"] = "printer in another location"
            else:
                facts["why_not"] = "outside the job's printers (creator, tags)"
        soft = reservations.is_soft(item)
        facts["soft"] = soft
        if soft:
            remaining = known_remaining_s(reserved_for)
            facts["margin_min"] = round(reservations.yield_margin_s(item) / 60)
            facts["remaining_min"] = round(remaining / 60) if remaining is not None else None
            facts["may_yield"] = reservations.may_yield(item, reserved_for)
    except Exception as e:
        logger.debug("decision trace: reservation facts failed: %s", e)
    return facts


def priority_facts(item: Any, reservations: Any, scope: Any) -> dict[str, Any] | None:
    """The printers ``item``'s printer tags give it priority on, as the scheduler weighs them; None for none."""
    try:
        preferred = (
            reservations.priority_printers(item, scope) if scope is not None else reservations.priority_printers(item)
        )
        if not preferred:
            return None
        from backend.app.services.queue_reservations import known_remaining_s

        remaining = {str(pid): known_remaining_s(pid) for pid in sorted(preferred)}
        return {
            "printers": sorted(preferred),
            "margin_min": round(reservations.yield_margin_s(item) / 60),
            "remaining_min": {pid: round(r / 60) if r is not None else None for pid, r in remaining.items()},
            "may_yield": reservations.priority_may_yield(item, preferred),
        }
    except Exception as e:
        logger.debug("decision trace: tag priority facts failed: %s", e)
        return None


# --- the product planner -------------------------------------------------------

_planner_run: ContextVar[str | None] = ContextVar("planner_run", default=None)


def begin_planner_run() -> Token:
    """A planner pass (``products.replan_pass``): its plans and jobs share one id."""
    return _planner_run.set("p-" + secrets.token_hex(3))


def end_planner_run(token: Token | None) -> None:
    if token is None:
        return
    try:
        _planner_run.reset(token)
    except ValueError:
        _planner_run.set(None)


def planner_run_id() -> str:
    run = _planner_run.get()
    if run is None:
        run = "p-" + secrets.token_hex(3)
        _planner_run.set(run)
    return run


def _when(value: Any) -> str | None:
    return value.strftime("%Y-%m-%d %H:%M") if isinstance(value, datetime) else None


def _plate_code(plate: Any) -> str:
    if getattr(plate, "pinned", False):
        return "pinned"
    if getattr(plate, "overruled", None):
        return f"overruled_{plate.overruled}"
    if getattr(plate, "preferred", None) is not None and plate.preferred == plate.printer_id:
        return "preferred"
    # Fork: printer tags with priority (PlateOption.prefer).
    prefer = getattr(getattr(plate, "option", None), "prefer", None)
    if prefer:
        return "tag_priority" if plate.printer_id in prefer else "tag_priority_overruled"
    return "first_free"


def _plate_detail(plate: Any) -> dict[str, Any]:
    option = plate.option
    detail: dict[str, Any] = {
        "plate": option.id,
        "minutes": round(option.duration_s / 60),
        "start": _when(plate.start),
        "end": _when(plate.end),
        "ready": _when(plate.ready),
        "pieces": {str(part): n for part, n in option.pieces},
    }
    if getattr(option, "risk", 0):
        detail["risk"] = option.risk
    if plate.swap:
        detail["spool"] = plate.swap
    # Fork: printers passed over because a spool would have to be loaded there.
    if getattr(plate, "load_avoided", ()):
        detail["no_load_on"] = list(plate.load_avoided)
    if plate.preferred is not None:
        detail["preferred"] = plate.preferred
    if plate.overruled:
        detail["overruled"] = plate.overruled
        if plate.overruled_by_s:
            detail["sooner_by_min"] = round(plate.overruled_by_s / 60)
    return detail


def _staffed_facts(inputs: Any) -> dict[str, Any]:
    """What the plan assumed about people (staffed hours): when someone is next there to
    load a spool, and when a print ending now would be taken off its plate."""
    facts: dict[str, Any] = {}
    try:
        staffed_at = getattr(inputs, "staffed_at", None)
        if callable(staffed_at):
            facts["next_staffed"] = _when(staffed_at(inputs.now))
        ready_after = getattr(inputs, "ready_after", None)
        if callable(ready_after):
            facts["cleared_if_done_now"] = _when(ready_after(inputs.now))
    except Exception as e:
        logger.debug("decision trace: staffed facts failed: %s", e)
    return facts


def planner_plan(
    family: Iterable[int],
    result: Any,
    planned: Iterable[Any],
    label: Callable[[int], str],
    skipped: Iterable[Any],
    inputs: Any,
    order_facts: Mapping[int, Mapping[str, Any]] | None = None,
) -> None:
    """What the product planner chose for a product (or a family), and what it weighed.

    The plates with their printers and times are the candidates (the printer is
    the candidate's id, so a printer's timeline finds them); the facts are what
    the choice compared: the packings' costs, the printers and when each is free,
    the orders and when each can be picked up. ``order_facts``: more about an
    order (its id -> facts; None values left out), such as ``takes_kept`` (it
    takes what later orders had, to make its due date) and ``took`` (from whom).
    """
    try:
        products = list(family)
        decision = Decision(
            kind=KIND_PLANNER,
            source=SOURCE_PLANNER,
            pass_id=planner_run_id(),
            dedup_key="products:" + ",".join(map(str, products)),
        )
        for i, plate in enumerate(planned):
            decision.candidate(
                plate.printer_id,
                f"{label(plate.option.id)} → printer #{plate.printer_id}",
                "planned",
                _plate_code(plate),
                key=f"plate:{i}",
                **_plate_detail(plate),
            )
        decision.note(
            products=products,
            packing=result.packing,
            cost_min=round(result.cost / 60),
            by_packing={k: round(v / 60) for k, v in (result.alternatives or {}).items()} or None,
            caps={f"{model}/{kind}": n for (model, kind), n in (result.caps or {}).items()} or None,
            preference_min=round(result.preference_s / 60) if result.preference_s else None,
            short=result.short or None,
            extra=result.extra or None,
            abandoned=getattr(result, "abandoned", None) or None,
            skipped_plates=list(skipped) or None,
            printers=[{"id": p.id, "model": p.model, "free_at": _when(p.free_at)} for p in inputs.printers],
            orders=[
                {
                    "id": o.id,
                    "units": o.units,
                    "due": _when(o.due),
                    "ready": _when(result.ready_at.get(o.id)),
                    "product": o.product_id or None,
                    "priority": True if getattr(o, "priority", False) else None,
                    **{k: v for k, v in ((order_facts or {}).get(o.id) or {}).items() if v is not None},
                }
                for o in inputs.orders
            ],
            plate_cost_min=round(inputs.plate_cost_s / 60),
            prefer=f"max({round(inputs.prefer_min_s / 60)} min, {inputs.prefer_pct:g}%)",
            **_staffed_facts(inputs),
        )
        plates = len(decision.candidates)
        decision.finish(
            "planned" if plates else "nothing",
            result.packing if plates else ("short" if result.short else "nothing_to_print"),
            f"{plates} plate(s) for product(s) {', '.join(map(str, products))}, "
            f"{result.packing} packing, cost {round(result.cost / 60)} min",
        )
    except Exception as e:
        logger.debug("decision trace: planner plan failed: %s", e)


def planner_job(
    item: Any,
    plate: Any,
    outcome: str,
    label: str,
    product_id: int | None,
    priority_orders: Iterable[int] | None = None,
    *,
    waits_for_confirm: bool = False,
    stock_order: int | None = None,
) -> None:
    """One queue job of a plan: which printer the planner gave it, and why that one.

    ``priority_orders``: the priority orders it prints for (products.py, "priority
    orders"): it went to the front of the queue for them, which the decision's code
    (``priority_order``) and summary say; its printer's reason stays on the candidate.
    ``waits_for_confirm``: it prints for an order whose Print is not confirmed
    yet, so it waits for that (services/print_confirm.py). ``stock_order``: it
    prints for stock, behind every order's job (services/stock_orders.py).
    """
    try:
        code = _plate_code(plate)
        detail = _plate_detail(plate)
        priority = sorted(priority_orders or ())
        decision = Decision(
            kind=KIND_PLANNER_JOB,
            source=SOURCE_PLANNER,
            pass_id=planner_run_id(),
            queue_item_id=getattr(item, "id", None),
            item_created_at=getattr(item, "created_at", None),
            printer_id=plate.printer_id,
            library_file_id=getattr(item, "library_file_id", None),
        )
        decision.candidate(plate.printer_id, f"printer #{plate.printer_id}", "planned", code, **detail)
        decision.note(
            product=product_id,
            pinned=bool(plate.pinned) or None,
            priority_orders=priority or None,
            waits_for_confirm=waits_for_confirm or None,
            stock_order=stock_order,
        )
        why = {
            "pinned": "prints matched parts, stays on this printer",
            "preferred": "the printer someone prefers for it",
            "first_free": "free first for this work in the plan",
            "tag_priority": "the printer its printer tags give priority",
            "tag_priority_overruled": (
                f"done sooner here than on its priority printer (#{', #'.join(map(str, sorted(plate.option.prefer)))})"
                " by more than the margin"
            ),
        }.get(code)
        if why is None and plate.overruled:
            why = f"preferred printer #{plate.preferred} overruled ({plate.overruled})"
        first = (
            f"; front of the queue: prints for priority order(s) #{', #'.join(map(str, priority))}" if priority else ""
        )
        waiting = "; waits for its order's print to be confirmed" if waits_for_confirm else ""
        if stock_order is not None:
            waiting += f"; for stock (stock order #{stock_order}), behind every order's job"
        avoided = getattr(plate, "load_avoided", ())
        spool = (
            f"; not on #{', #'.join(map(str, avoided))}: a spool would have to be loaded there, this printer has the filament"
            if avoided
            else ""
        )
        decision.finish(
            outcome,
            "priority_order" if priority else code,
            f"{label}: printer #{plate.printer_id}, {_when(plate.start)} → {_when(plate.end)};"
            f" {why}{spool}{first}{waiting}",
        )
    except Exception as e:
        logger.debug("decision trace: planner job failed: %s", e)


def planner_move(
    items: Iterable[Any],
    labels: list[str],
    *,
    from_printer: int | None,
    to_printer: int,
    replaced: list[int],
    product_id: int | None,
) -> None:
    """Someone moved a plan's plate to another printer (services/plate_move.py): the new queue jobs,
    the plates of that printer's model that print the pieces now, and the jobs they replace."""
    try:
        for item, label in zip(items, labels, strict=True):
            decision = Decision(
                kind=KIND_PLANNER_JOB,
                source=SOURCE_PLANNER,
                queue_item_id=getattr(item, "id", None),
                item_created_at=getattr(item, "created_at", None),
                printer_id=to_printer,
                library_file_id=getattr(item, "library_file_id", None),
            )
            decision.candidate(to_printer, f"printer #{to_printer}", "chosen", "user_move", plate=label)
            decision.note(product=product_id, from_printer=from_printer, replaced=replaced)
            source = f" from printer #{from_printer}" if from_printer is not None else ""
            decision.finish(
                "moved",
                "user_move",
                f"{label}: moved by hand{source} to printer #{to_printer} (replaces queue job(s) "
                f"#{', #'.join(map(str, replaced))}); the plan keeps it there",
            )
    except Exception as e:
        logger.debug("decision trace: planner move failed: %s", e)


def planner_split(
    items: Iterable[Any],
    labels: list[str],
    printers: list[int],
    *,
    from_printer: int | None,
    replaced: int,
    product_id: int | None,
) -> None:
    """Someone split a plan's plate into smaller plates (services/plate_split.py): the new queue jobs,
    the plate each prints and the printer it went on, and the job they replace."""
    try:
        for item, label, printer_id in zip(items, labels, printers, strict=True):
            decision = Decision(
                kind=KIND_PLANNER_JOB,
                source=SOURCE_PLANNER,
                queue_item_id=getattr(item, "id", None),
                item_created_at=getattr(item, "created_at", None),
                printer_id=printer_id,
                library_file_id=getattr(item, "library_file_id", None),
            )
            decision.candidate(printer_id, f"printer #{printer_id}", "chosen", "user_split", plate=label)
            decision.note(product=product_id, from_printer=from_printer, replaced=replaced)
            decision.finish(
                "split",
                "user_split",
                f"{label}: split by hand off queue job #{replaced} (on printer #{from_printer}), "
                f"on printer #{printer_id}; the plan keeps it as it is",
            )
    except Exception as e:
        logger.debug("decision trace: planner split failed: %s", e)


def planner_assign(item: Any, label: str, *, order_label: str | None, product_id: int | None) -> None:
    """Someone assigned a plate to an order by hand, or took it off (services/plate_order.py)."""
    try:
        decision = Decision(
            kind=KIND_PLANNER_JOB,
            source=SOURCE_PLANNER,
            queue_item_id=getattr(item, "id", None),
            item_created_at=getattr(item, "created_at", None),
            printer_id=getattr(item, "printer_id", None),
            library_file_id=getattr(item, "library_file_id", None),
        )
        decision.note(product=product_id, order=order_label)
        if order_label is not None:
            decision.finish("assigned", "user_order", f"{label}: assigned by hand to order {order_label}")
        else:
            decision.finish("assigned", "user_order_off", f"{label}: taken off its order, shared out as usual")
    except Exception as e:
        logger.debug("decision trace: planner assign failed: %s", e)


def planner_failed(products: Iterable[int], error: BaseException | None = None) -> None:
    """A plan that failed: what it decided is dropped, the failure stays."""
    try:
        run = _planner_run.get()
        if run is not None:
            recorder.discard(run, kinds=(KIND_PLANNER, KIND_PLANNER_JOB), products=list(products))
        ids = list(products)
        Decision(
            kind=KIND_PLANNER,
            source=SOURCE_PLANNER,
            pass_id=run,
            dedup_key="products:" + ",".join(map(str, ids)),
        ).finish("failed", "plan_failed", f"Plan for product(s) {ids} failed: {error}" if error else None)
    except Exception as e:
        logger.debug("decision trace: planner failure failed: %s", e)


_PRINTING_STATES = frozenset({"RUNNING", "PREPARE", "SLICING", "PAUSE"})


def printer_state(printer_id: int, require_plate_clear: bool) -> tuple[str, dict[str, Any]]:
    """Why a connected printer is not idle, as the scheduler's idle check sees it."""
    try:
        from backend.app.services.printer_manager import printer_manager

        status = printer_manager.get_status(printer_id)
        if status is None:
            return "no_status", {}
        detail: dict[str, Any] = {"state": status.state}
        # The printer's own setting overrides the app's (#2860), as in the idle check.
        from backend.app.services import plate_clear

        if plate_clear.applies(printer_id, require_plate_clear) and printer_manager.is_awaiting_plate_clear(printer_id):
            return "plate_not_cleared", detail
        if status.state in _PRINTING_STATES:
            if status.remaining_time and status.remaining_time > 0:
                detail["remaining_min"] = status.remaining_time
            if status.subtask_name:
                detail["printing"] = status.subtask_name
            return "printing", detail
        if status.state in ("IDLE", "FINISH", "FAILED"):
            return "firmware_update", detail
        return "not_idle", detail
    except Exception as e:
        logger.debug("decision trace: printer state failed: %s", e)
        return "not_idle", {}


# --- writing ------------------------------------------------------------------


def _git_commit() -> str | None:
    commit = (os.environ.get("BAMBUDDY_COMMIT") or "").strip()
    if commit:
        return commit[:12]
    root = Path(__file__).resolve().parents[3]
    if not (root / ".git" / "objects").is_dir():
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _compute_code_version() -> str:
    from backend.app.core.config import APP_VERSION

    commit = _git_commit()
    if commit:
        return f"{APP_VERSION}+{commit}"
    # No git in the image: the scheduler's source itself names the logic that ran.
    try:
        source = Path(__file__).with_name("print_scheduler.py").read_bytes()
        return f"{APP_VERSION}+src:{hashlib.sha1(source).hexdigest()[:8]}"
    except OSError:
        return APP_VERSION


class Recorder:
    """Buffers decisions and writes them, a row per change (see the module docstring)."""

    def __init__(self) -> None:
        self.enabled = True
        self._buffer: list[Decision] = []
        # (kind, item, item created, printer) -> (row id, fingerprint) of its last row
        self._last: OrderedDict[tuple, tuple[int, str]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._last_prune = 0.0
        self._code_version: str | None = None
        self._failures_logged_at = 0.0

    @property
    def code_version(self) -> str:
        if self._code_version is None:
            try:
                self._code_version = _compute_code_version()
            except Exception:
                self._code_version = "unknown"
        return self._code_version

    def add(self, decision: Decision) -> None:
        if not self.enabled or not decision.kind or not decision.enabled:
            return
        self._buffer.append(decision)
        if len(self._buffer) > _MAX_BUFFER:
            del self._buffer[: len(self._buffer) - _MAX_BUFFER]

    def extend(self, decisions: Iterable[Decision]) -> None:
        for decision in decisions:
            self.add(decision)

    def discard(self, pass_id: str, *, kinds: Iterable[str], products: Iterable[int]) -> int:
        """Drop buffered decisions of ``pass_id`` about ``products`` (a plan rolled back)."""
        kinds, products = set(kinds), set(products)

        def about(decision: Decision) -> bool:
            if decision.pass_id != pass_id or decision.kind not in kinds:
                return False
            mentioned = set(decision.facts.get("products") or []) | {decision.facts.get("product")}
            return bool(mentioned & products)

        kept = [d for d in self._buffer if not about(d)]
        dropped = len(self._buffer) - len(kept)
        self._buffer = kept
        return dropped

    def forget(self) -> None:
        """Drop what is buffered and remembered (tests)."""
        self._buffer.clear()
        self._last.clear()

    @staticmethod
    def _key(decision: Decision) -> tuple:
        # A job's queue decision is about the job, whichever printer it chose;
        # the rest are about the job on one printer.
        printer = None if decision.kind == KIND_QUEUE else decision.printer_id
        created = decision.item_created_at.isoformat() if decision.item_created_at else None
        return (decision.kind, decision.queue_item_id, created, printer, decision.dedup_key)

    async def flush(self) -> int:
        """Write what is buffered; returns how many rows were added. Never raises."""
        if not self._buffer:
            await self._maybe_prune()
            return 0
        async with self._lock:
            batch, self._buffer = self._buffer, []
            try:
                from backend.app.core.database import async_session

                async with async_session() as db:
                    added = await self._write(db, batch)
                    await db.commit()
            except Exception as e:
                # Rows this batch thought it wrote may not exist: forget them.
                for decision in batch:
                    self._last.pop(self._key(decision), None)
                now = time.monotonic()
                if now - self._failures_logged_at > 600:
                    self._failures_logged_at = now
                    logger.warning("Decision trace: could not write %d decision(s): %s", len(batch), e)
                return 0
        await self._maybe_prune()
        return added

    async def _write(self, db: AsyncSession, batch: list[Decision]) -> int:
        from backend.app.models.decision_trace import DecisionTrace

        added = 0
        repeats: dict[int, tuple[datetime, int]] = {}
        for decision in batch:
            if not decision.outcome:
                continue
            key = self._key(decision)
            fingerprint = decision.fingerprint()
            last = self._last.get(key)
            if last is None and decision.queue_item_id is not None:
                last = await self._last_row(db, decision)
            if last is not None and last[1] == fingerprint:
                at, n = repeats.get(last[0], (decision.at, 0))
                repeats[last[0]] = (max(at, decision.at), n + 1)
                self._remember(key, last)
                continue
            row = DecisionTrace(
                first_seen_at=_naive(decision.at),
                last_seen_at=_naive(decision.at),
                repeat_count=1,
                pass_id=decision.pass_id,
                source=decision.source,
                kind=decision.kind,
                queue_item_id=decision.queue_item_id,
                item_created_at=_naive(decision.item_created_at),
                printer_id=decision.printer_id,
                archive_id=decision.archive_id,
                library_file_id=decision.library_file_id,
                outcome=decision.outcome[:16],
                code=(decision.code or "")[:48] or None,
                summary=(decision.summary or "")[: _MAX_TEXT * 2] or None,
                data=json.dumps(decision.data(), separators=(",", ":"), default=str),
                fingerprint=fingerprint,
                code_version=self.code_version[:48],
            )
            db.add(row)
            await db.flush()
            added += 1
            self._remember(key, (row.id, fingerprint))
        for row_id, (at, n) in repeats.items():
            await db.execute(
                update(DecisionTrace)
                .where(DecisionTrace.id == row_id)
                .values(last_seen_at=_naive(at), repeat_count=DecisionTrace.repeat_count + n)
                .execution_options(synchronize_session=False)
            )
        return added

    @staticmethod
    async def _last_row(db: AsyncSession, decision: Decision) -> tuple[int, str] | None:
        """The last row written for this decision's job, kind and printer (after a restart)."""
        from backend.app.models.decision_trace import DecisionTrace

        query = select(DecisionTrace.id, DecisionTrace.fingerprint).where(
            DecisionTrace.kind == decision.kind, DecisionTrace.queue_item_id == decision.queue_item_id
        )
        if decision.item_created_at is not None:
            # Not a row left by a deleted job whose id this one was given.
            query = query.where(DecisionTrace.item_created_at == _naive(decision.item_created_at))
        if decision.kind != KIND_QUEUE:
            query = query.where(
                DecisionTrace.printer_id.is_(None)
                if decision.printer_id is None
                else DecisionTrace.printer_id == decision.printer_id
            )
        row = (await db.execute(query.order_by(DecisionTrace.id.desc()).limit(1))).first()
        return (row[0], row[1]) if row is not None else None

    def _remember(self, key: tuple, value: tuple[int, str]) -> None:
        self._last[key] = value
        self._last.move_to_end(key)
        while len(self._last) > _MAX_REMEMBERED:
            self._last.popitem(last=False)

    async def _maybe_prune(self) -> None:
        now = time.monotonic()
        if now - self._last_prune < _PRUNE_EVERY_S:
            return
        self._last_prune = now
        try:
            from backend.app.core.database import async_session
            from backend.app.models.decision_trace import DecisionTrace

            cutoff = _naive(_now() - timedelta(days=RETENTION_DAYS))
            async with async_session() as db:
                await db.execute(delete(DecisionTrace).where(DecisionTrace.last_seen_at < cutoff))
                await db.commit()
        except Exception as e:
            logger.debug("decision trace: prune failed: %s", e)


def _naive(value: datetime | None) -> datetime | None:
    """As the database stores times: naive UTC (a naive value is taken to be UTC already)."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


recorder = Recorder()


# --- reading ------------------------------------------------------------------


async def query(
    db: AsyncSession,
    *,
    queue_item_id: int | None = None,
    printer_id: int | None = None,
    kind: str | None = None,
    pass_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    item_created_at: datetime | None = None,
    limit: int = 200,
) -> list[Any]:
    """Rows, oldest first. ``printer_id`` also finds queue decisions that weighed it."""
    from backend.app.models.decision_trace import DecisionTrace

    q = select(DecisionTrace)
    if queue_item_id is not None:
        q = q.where(DecisionTrace.queue_item_id == queue_item_id)
        if item_created_at is not None:
            q = q.where(
                or_(DecisionTrace.item_created_at.is_(None), DecisionTrace.item_created_at == _naive(item_created_at))
            )
    if printer_id is not None:
        q = q.where(
            or_(
                DecisionTrace.printer_id == printer_id,
                DecisionTrace.data.like(f'%{{"id":{int(printer_id)},%'),
            )
        )
    if kind:
        q = q.where(DecisionTrace.kind == kind)
    if pass_id:
        q = q.where(DecisionTrace.pass_id == pass_id)
    if since is not None:
        q = q.where(DecisionTrace.last_seen_at >= _naive(since))
    if until is not None:
        q = q.where(DecisionTrace.first_seen_at <= _naive(until))
    # The newest ``limit``, returned oldest first.
    rows = (await db.execute(q.order_by(DecisionTrace.id.desc()).limit(max(1, min(limit, 2000))))).scalars().all()
    return list(reversed(rows))


def row_to_dict(row: Any) -> dict[str, Any]:
    try:
        data = json.loads(row.data) if row.data else {}
    except ValueError:
        data = {}
    return {
        "id": row.id,
        "first_seen_at": _aware(row.first_seen_at).isoformat() if row.first_seen_at else None,
        "last_seen_at": _aware(row.last_seen_at).isoformat() if row.last_seen_at else None,
        "repeat_count": row.repeat_count,
        "pass_id": row.pass_id,
        "source": row.source,
        "kind": row.kind,
        "queue_item_id": row.queue_item_id,
        "printer_id": row.printer_id,
        "archive_id": row.archive_id,
        "library_file_id": row.library_file_id,
        "outcome": row.outcome,
        "code": row.code,
        "summary": row.summary,
        "candidates": data.get("candidates", []),
        "facts": data.get("facts", {}),
        "code_version": row.code_version,
    }


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _local(value: datetime | None) -> str:
    """As bambuddy.log writes times: the server's local time."""
    if value is None:
        return "?"
    return _aware(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _short_detail(detail: dict[str, Any] | None) -> str:
    if not detail:
        return ""
    parts = []
    for key, value in detail.items():
        if key == "why":
            continue
        if isinstance(value, (list, dict)):
            value = json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)
        parts.append(f"{key}={value}")
    text = ", ".join(parts)
    why = detail.get("why")
    if why:
        text = f"{text} — {why}" if text else str(why)
    return text


def render(rows: Iterable[Any], printer_names: dict[int, str] | None = None) -> str:
    """Rows as a timeline a person (or Claude) reads top to bottom."""
    names = printer_names or {}
    lines: list[str] = []
    last_pass_facts: Any = None
    for row in rows:
        entry = row_to_dict(row)
        pass_facts = entry["facts"].get("pass")
        if pass_facts and pass_facts != last_pass_facts:
            lines.append(
                "  queue settings: " + json.dumps(pass_facts, separators=(", ", "="), ensure_ascii=False, default=str)
            )
            last_pass_facts = pass_facts
        when = _local(row.first_seen_at)
        if entry["repeat_count"] and entry["repeat_count"] > 1:
            when += f" → {_local(row.last_seen_at)} (×{entry['repeat_count']})"
        subject = []
        if entry["queue_item_id"] is not None:
            subject.append(f"job #{entry['queue_item_id']}")
        if entry["printer_id"] is not None:
            label = names.get(entry["printer_id"])
            subject.append(f"printer {label} (#{entry['printer_id']})" if label else f"printer #{entry['printer_id']}")
        head = f"{when}  {entry['kind']}  {entry['outcome'].upper()}"
        if entry["code"]:
            head += f" [{entry['code']}]"
        if subject:
            head += "  " + ", ".join(subject)
        if entry["pass_id"]:
            head += f"  ({entry['pass_id']})"
        lines.append(head)
        if entry["summary"]:
            lines.append(f"    {entry['summary']}")
        for c in entry["candidates"]:
            label = c.get("name") or (names.get(c.get("id")) if c.get("id") is not None else None) or ""
            ident = f"#{c['id']}" if c.get("id") is not None else ""
            who = " ".join(p for p in (label, f"({ident})" if ident and label else ident) if p) or c.get("code", "")
            if c.get("model"):
                who += f" [{c['model']}]"
            detail = _short_detail(c.get("detail"))
            lines.append(f"    · {who}: {c.get('verdict')} {c.get('code')}" + (f" — {detail}" if detail else ""))
        facts = {k: v for k, v in entry["facts"].items() if k != "pass" and v not in (None, False, [], {})}
        if facts:
            lines.append("    facts: " + json.dumps(facts, separators=(", ", "="), ensure_ascii=False, default=str))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n" if lines else "No decisions recorded.\n"


async def printer_names(db: AsyncSession) -> dict[int, str]:
    from backend.app.models.printer import Printer

    rows = (await db.execute(select(Printer.id, Printer.name))).all()
    return {pid: name or "" for pid, name in rows}


async def explain_queue_item(db: AsyncSession, item_id: int, limit: int = 300) -> str:
    """The timeline of one job: every decision about it, and where it stands now."""
    from backend.app.models.print_queue import PrintQueueItem

    item = await db.get(PrintQueueItem, item_id)
    names = await printer_names(db)
    head: list[str] = []
    if item is None:
        head.append(f"Job #{item_id}: no longer in the queue (history below may include an earlier job with this id).")
    else:
        where = (
            f"printer {names.get(item.printer_id, '?')} (#{item.printer_id})"
            if item.printer_id
            else f"Any {item.target_model or '?'}" + (f" in {item.target_location}" if item.target_location else "")
        )
        head.append(f"Job #{item.id}: status={item.status}, {where}, position={item.position}")
        if item.waiting_reason:
            head.append(f"Waiting now: {item.waiting_reason}")
        if item.error_message:
            head.append(f"Error: {item.error_message}")
    rows = await query(
        db,
        queue_item_id=item_id,
        item_created_at=item.created_at if item is not None else None,
        limit=limit,
    )
    return "\n".join(head) + "\n\n" + render(rows, names)


async def explain_printer(db: AsyncSession, printer_id: int, since: datetime, limit: int = 300) -> str:
    """What one printer was given, and every job that weighed it, since ``since``."""
    names = await printer_names(db)
    head = f"Printer {names.get(printer_id, '?')} (#{printer_id}) since {_local(since)}"
    rows = await query(db, printer_id=printer_id, since=since, limit=limit)
    return head + "\n\n" + render(rows, names)


async def count_rows(db: AsyncSession) -> int:
    from backend.app.models.decision_trace import DecisionTrace

    return int((await db.execute(select(func.count()).select_from(DecisionTrace))).scalar() or 0)
