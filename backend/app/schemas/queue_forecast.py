"""GET /queue/forecast and POST /queue/plan (fork): see services/queue_forecast
and services/queue_plan."""

import re
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns


class QueueForecastVariant(BaseModel):
    """The printer alternative (#671) a placed job prints on its printer."""

    library_file_id: int
    target_model: str
    name: str | None = None
    plate_id: int | None = None
    has_thumbnail: bool = False
    print_time_seconds: int | None = None


class QueueForecastPlacement(BaseModel):
    item_id: int
    printer_id: int
    start: datetime
    end: datetime
    # Placed by the forecast for an "Any <model>" job, not pinned by the user.
    projected: bool
    # For a job with alternatives: the one this printer's model takes.
    variant: QueueForecastVariant | None = None
    # An "Any" job the timeline's plan holds for this printer.
    reserved: bool = False


class QueueForecastOffTimeline(BaseModel):
    item_id: int
    # waiting | no_printer | unassigned | starting (manual_start from older forecasts)
    reason: str
    detail: str | None = None


class QueueForecastPrinter(BaseModel):
    printer_id: int
    free_at: datetime
    available: bool
    connected: bool
    external_print: bool
    awaiting_plate_clear: bool


class QueueForecastRefusal(BaseModel):
    # inactive | model | location | alternatives | scope | tags | offline
    code: str
    detail: str | None = None


class QueueForecastPlateWait(BaseModel):
    """A printer standing with a finished print on its plate until someone clears it."""

    printer_id: int
    start: datetime
    end: datetime
    # Why until then: clear (only the clearing), unstaffed (outside the staffed
    # hours), absent (nobody there, as marked for that date), typical (how
    # long plates usually wait then), and for a plate
    # waiting now, waiting (as usual) or away (far longer than usual: nobody
    # seems to be there).
    reason: str = "clear"


class QueueForecastOnClear(BaseModel):
    """What a printer standing with a finished plate starts once it is cleared.

    ``item_id``: once the waiting plates are cleared together; the forecast keeps
    that job first on this printer's lane (null: nothing, or a job the caller
    may not see). ``first_item_id``: what it starts instead when its plate is
    cleared before the others, where that differs (a job the lanes have on
    another printer standing with a plate).
    """

    printer_id: int
    item_id: int | None = None
    # For a job with alternatives: the one this printer's model takes.
    variant: QueueForecastVariant | None = None
    first_item_id: int | None = None
    first_variant: QueueForecastVariant | None = None


class QueueForecastWindow(BaseModel):
    start: datetime
    end: datetime


class QueueForecastTypical(BaseModel):
    """How long a plate usually waits, in minutes, for each hour from ``start`` on.

    168 values, one per hour from the current one (UTC); the week repeats.
    """

    start: datetime
    minutes: list[int]


class QueueForecastMark(BaseModel):
    """A stretch marked for given dates: nobody there (away) or someone there (here)."""

    start: datetime
    end: datetime
    kind: str


class QueueForecastStaffed(BaseModel):
    """When someone is there to clear plates (services/staffed_hours.py)."""

    # The weekly hours are used.
    enabled: bool
    # Staffed stretches from a day back to two weeks ahead: the weekly hours
    # (around the clock when not used) with the marks laid over. Empty with
    # neither weekly hours nor marks.
    windows: list[QueueForecastWindow]
    # The marks over the same stretch, in UTC.
    marks: list[QueueForecastMark] = []
    clear_minutes: int
    # Plate-clear confirmation is on, so a printer waits for it after each print.
    waits_for_plate: bool
    # What the forecast learned (services/plate_clears.py), when it goes by it.
    learn: bool = False
    learned_samples: int = 0
    typical: QueueForecastTypical | None = None
    # Nobody seems to be there until then: a plate finished before it waits for it.
    away_until: datetime | None = None
    # Someone cleared a plate a moment ago: a print ending before then is cleared at once.
    present_until: datetime | None = None
    # When someone is expected to be there to start a job by hand
    # (PlateTurnaround.someone_there): a job waiting for a manual start goes on
    # the lanes from then. The reason is present | now | unstaffed | absent | typical | away.
    someone_there_at: datetime | None = None
    someone_there_reason: str | None = None


class QueueForecastReservation(BaseModel):
    printer_id: int
    # Kept to now (the printer can take the job).
    active: bool
    # "plan" (the product planner's) or "user".
    source: Literal["plan", "user"]
    # The planner's hold that gives way when its printer cannot take the job soon.
    soft: bool
    # The forecast placed the job on that printer.
    placed: bool


class QueueForecastResponse(BaseModel):
    generated_at: datetime
    placements: list[QueueForecastPlacement]
    off_timeline: list[QueueForecastOffTimeline]
    printers: list[QueueForecastPrinter]
    # Keyed by queue item id, then printer id (as strings, JSON object keys):
    # why the job may not be pinned to that printer. A printer that is not
    # listed takes it.
    refusals: dict[str, dict[str, QueueForecastRefusal]]
    # Likewise for "Any" jobs: why the plan may not hold the job for that
    # printer (the scheduler's rule for "Any" jobs, and a printer that can work).
    reserve_refusals: dict[str, dict[str, QueueForecastRefusal]] = {}
    # Keyed by queue item id: the printer the plan reserved the job for, and
    # whether that holds now (not while that printer cannot take the job).
    reservations: dict[str, QueueForecastReservation] = {}
    # Keyed by queue item id: a job's alternatives (#671), each with its file and time.
    variants: dict[str, list[QueueForecastVariant]] = {}
    # Printers standing with a finished plate: now, and after each forecast print.
    plate_waits: list[QueueForecastPlateWait] = []
    # Per printer standing with a finished plate now: what it starts once cleared now.
    on_clear: list[QueueForecastOnClear] = []
    staffed: QueueForecastStaffed | None = None


class QueueStaffedDay(BaseModel):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, value: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("expected HH:MM")
        return value


class QueueStaffedMark(BaseModel):
    """A stretch on given dates when nobody is there (away) or someone is (here).

    Wall-clock "YYYY-MM-DDTHH:MM" in the hours' time zone; the end may fall on a later date.
    """

    start: str
    end: str
    kind: Literal["away", "here"] = "away"

    @field_validator("start", "end")
    @classmethod
    def _stamp(cls, value: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("expected YYYY-MM-DDTHH:MM")
        try:
            datetime.fromisoformat(value)
        except ValueError as e:
            raise ValueError("not a date") from e
        return value

    @model_validator(mode="after")
    def _in_order(self) -> "QueueStaffedMark":
        length = datetime.fromisoformat(self.end) - datetime.fromisoformat(self.start)
        if length <= timedelta(0):
            raise ValueError("end must come after start")
        if length > timedelta(days=31):
            raise ValueError("a mark is at most 31 days long")
        return self


class QueueStaffedHours(IgnoresNullForRequiredColumns):
    """GET/PUT /queue/staffed-hours (fork)."""

    # Written as JSON into one settings row, so there are no columns to tell
    # which fields can't be null: none can, and a null counts as not sent
    # (a day of ``days`` may still be null, nobody there).
    __orm_table__ = "settings"

    enabled: bool = False
    # IANA time zone the hours are wall-clock times in, e.g. "Europe/Warsaw".
    timezone: str = "UTC"
    # Monday first; null is a day nobody is there. An end at or before the start runs past midnight.
    days: list[QueueStaffedDay | None] = Field(min_length=7, max_length=7)
    clear_minutes: int = Field(default=0, ge=0, le=240)
    # Also go by how long plates actually wait, and by what is going on now.
    learn: bool = True
    # Given dates when nobody is there or someone is, whatever ``days`` say.
    # Not sent (or null): the stored ones stay.
    marks: list[QueueStaffedMark] | None = Field(default=None, max_length=200)

    @model_validator(mode="before")
    @classmethod
    def _ignore_null_for_required_columns(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {key: value for key, value in data.items() if not (value is None and key in cls.model_fields)}


class QueueStaffedLearned(BaseModel):
    """What the forecast learned from the plates of the last eight weeks."""

    samples: int
    # How many it wants before it goes by them.
    needed: int
    # The usual wait in minutes per hour of the week in ``timezone``, Monday
    # 00:00 first; null until there are enough.
    typical_minutes: list[int] | None = None


class QueueStaffedHoursView(QueueStaffedHours):
    learned: QueueStaffedLearned | None = None


class QueuePlanLane(BaseModel):
    printer_id: int
    # The queued jobs on the printer's lane, in the order it is to print them.
    item_ids: list[int]


class QueuePlanRequest(BaseModel):
    lanes: list[QueuePlanLane]
    # "Any" jobs to hold for the printer whose lane they are on.
    reserve: list[int] = []


class QueueReservationRequest(BaseModel):
    """PUT /queue/{id}/reservation: hold an "Any" job for this printer (the user's, firm)."""

    printer_id: int


class QueuePlanResponse(BaseModel):
    reserved: list[int]
    # Laid out on a lane but forecast elsewhere once applied (a job scheduled
    # for a later time, two printers finishing at once…).
    moved_elsewhere: list[int]
