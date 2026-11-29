"""Why the queue did what it did, one row per decision (fork).

A fork-only table, created by ``create_all`` like any model: the official image
has no model for it and never reads it. See services/decision_trace for what
goes in and how a row is reused while the decision stays the same.

No foreign keys on purpose: the history of a job or printer has to outlive it,
which is when someone asks what happened to it.
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class DecisionTrace(Base):
    """One decision of the scheduler, with the printers or trays it weighed."""

    __tablename__ = "custom_decision_traces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # When the decision was first made this way, and when last made the same way (naive UTC).
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    # How many times in a row it came out the same (one per queue pass).
    repeat_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # The queue pass that made it first; the same token is the trace id on the
    # bambuddy.log lines of that pass.
    pass_id: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    queue_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The job's own created_at: SQLite gives a freed queue id to the next job.
    item_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    printer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    library_file_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON: {"candidates": [...], "facts": {...}}
    data: Mapped[str | None] = mapped_column(Text, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(40), nullable=False)
    code_version: Mapped[str | None] = mapped_column(String(48), nullable=True)

    __table_args__ = (
        Index("ix_custom_decision_traces_item", "queue_item_id", "first_seen_at"),
        Index("ix_custom_decision_traces_printer", "printer_id", "first_seen_at"),
    )
