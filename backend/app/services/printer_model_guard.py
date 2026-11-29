"""A file is never sent to a printer of another model (fork).

On 2026-11-29 jobs pinned to a printer of the wrong model went out: a P1S file
printed on the H2S (nozzle and bed damaged) and an H2S file on a P1S. Upstream's
cross-model gate (#2578) covers only "Any <model>" jobs; a job pinned to one
printer had no check anywhere, from the edit dialog down to the print command.

So there are several gates, each enough on its own:

1. the dispatch itself (``print_scheduler._start_print``, the only caller of
   ``printer_manager.start_print``): the 3MF about to be uploaded is read --
   ``slice_info.config``, ``project_settings.config`` and the plate's G-code --
   and every model it declares must suit the printer. A file that declares no
   model, one that cannot be read, or a printer with no model set are refused
   too (``file_refusal``);
2. the scheduler's branch for pinned jobs holds such a job with a reason
   instead of dispatching it (``metadata_refusal`` on the database metadata);
3. every write of a waiting queue job: a flush that puts a job on a printer its
   file was not sliced for raises ``PrinterModelMismatch`` (hooked below), and
   the queue routes answer 400 before it comes to that;
4. the print dialog does not offer such a printer at all (frontend).

"Suits" is upstream's ``is_gcode_compatible``: the same model, or the X1/P1
family. Unlike that function, unknown on either side never passes here.
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from sqlalchemy import Table, event, select
from sqlalchemy.orm import Session, attributes

from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.utils.printer_models import is_gcode_compatible, normalize_printer_model, normalize_printer_model_id

logger = logging.getLogger(__name__)

_printer_table: Table = Printer.__table__  # type: ignore[assignment]
_archive_table: Table = PrintArchive.__table__  # type: ignore[assignment]
_library_table: Table = LibraryFile.__table__  # type: ignore[assignment]

# The G-code's config block names the printer: "; printer_model = Bambu Lab P1S".
# Not "printer_model_id": the "=" has to follow the key.
_GCODE_MODEL = re.compile(rb"^[ \t]*;[ \t]*printer_model[ \t]*=[ \t]*(.+?)[ \t]*\r?$", re.MULTILINE)
_PLATE_GCODE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")
_CHUNK = 1 << 20
# Longer than any "; printer_model = ..." line, so one cut by a chunk edge is
# whole in the next read.
_OVERLAP = 512


# A file that declares no model is refused: nothing could vouch for it, and
# every file Bambu Studio or OrcaSlicer slices declares one. Off only in the
# test suite, whose stand-in files are a few bytes (tests/conftest.py).
REFUSE_UNDECLARED = True


class PrinterModelMismatch(ValueError):
    """A waiting queue job was about to be put on a printer its file was not sliced for."""


def models_match(sliced_for: str | None, printer_model: str | None) -> bool:
    """Whether G-code sliced for ``sliced_for`` may run on ``printer_model``; unknown never may."""
    if not sliced_for or not printer_model:
        return False
    return is_gcode_compatible(sliced_for, printer_model)


def mismatch_detail(sliced_for: str, printer_name: str | None, printer_model: str | None) -> str:
    """The one wording of a mismatch: API errors, the flush guard, the scheduler's hold."""
    return (
        f"The file was sliced for {sliced_for} and cannot be printed on {printer_name or '?'} ({printer_model or '?'})"
    )


def hold_reason(sliced_for: str, printer_name: str | None, printer_model: str | None) -> str:
    """Why a pinned job waits instead of going out (the queue row's waiting reason)."""
    return f"{mismatch_detail(sliced_for, printer_name, printer_model)} — move the job to a {sliced_for} printer or cancel it"


def metadata_refusal(sliced_for: str | None, printer_name: str | None, printer_model: str | None) -> str | None:
    """Why a job whose file the database says was sliced for ``sliced_for`` may not go to this printer.

    None when it may, and when the database does not know the file's model:
    the dispatch reads the file itself and refuses then (``file_refusal``).
    """
    if not sliced_for:
        return None
    if models_match(sliced_for, printer_model):
        return None
    return mismatch_detail(sliced_for, printer_name, printer_model)


# --- reading the file ---------------------------------------------------------


def _from_slice_info(zf: zipfile.ZipFile, plate_id: int | None) -> set[str]:
    try:
        root = ET.fromstring(zf.read("Metadata/slice_info.config"))
    except KeyError:
        return set()
    by_plate: dict[str, set[str]] = {}
    loose: set[str] = set()
    plate_metas = set()
    for plate in root.iter("plate"):
        meta: dict[str, str] = {}
        for m in plate.findall("metadata"):
            plate_metas.add(id(m))
            key, value = m.get("key"), m.get("value")
            if key and value is not None:
                meta[key] = value.strip()
        if meta.get("printer_model_id"):
            by_plate.setdefault(meta.get("index") or "", set()).add(meta["printer_model_id"])
    for m in root.iter("metadata"):
        if id(m) not in plate_metas and m.get("key") == "printer_model_id" and (m.get("value") or "").strip():
            loose.add((m.get("value") or "").strip())
    if plate_id is not None and str(plate_id) in by_plate:
        ids = by_plate[str(plate_id)]
    else:
        ids = {i for found in by_plate.values() for i in found}
    return {normalize_printer_model_id(i) or i for i in ids | loose}


def _from_project_settings(zf: zipfile.ZipFile) -> set[str]:
    try:
        data = json.loads(zf.read("Metadata/project_settings.config"))
    except KeyError:
        return set()
    raw = data.get("printer_model") if isinstance(data, dict) else None
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if not isinstance(raw, str) or not raw.strip():
        return set()
    return {normalize_printer_model(raw.strip()) or raw.strip()}


def _scan_gcode(stream: Any) -> str | None:
    """The first ``; printer_model =`` of a G-code stream, read in chunks to its end if need be."""
    tail = b""
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        data = tail + chunk
        match = _GCODE_MODEL.search(data)
        if match:
            return match.group(1).decode("utf-8", "replace").strip()
        tail = data[-_OVERLAP:]
    return None


def _from_gcode(zf: zipfile.ZipFile, plate_id: int | None) -> set[str]:
    plates = {int(m.group(1)): name for name in zf.namelist() if (m := _PLATE_GCODE.match(name))}
    if plate_id is not None and plate_id in plates:
        names = [plates[plate_id]]
    else:
        # The plate is not known or not in the file: every plate must agree.
        names = sorted(plates.values())
    found = set()
    for name in names:
        with zf.open(name) as stream:
            raw = _scan_gcode(stream)
        if raw:
            found.add(normalize_printer_model(raw) or raw)
    return found


def declared_models(path: Path, plate_id: int | None = None) -> dict[str, set[str]]:
    """Every printer model the file says it was sliced for, by where it says so.

    A 3MF: its slice_info (the plate's ``printer_model_id``), its project
    settings (``printer_model``) and the plate's G-code (``; printer_model =``).
    A plain G-code file: its ``; printer_model =`` line. Raises when the file
    cannot be read.
    """
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            return {
                "slice_info": _from_slice_info(zf, plate_id),
                "project_settings": _from_project_settings(zf),
                "gcode": _from_gcode(zf, plate_id),
            }
    with open(path, "rb") as stream:
        raw = _scan_gcode(stream)
    return {"gcode": {normalize_printer_model(raw) or raw} if raw else set()}


def file_refusal(
    path: Path,
    plate_id: int | None,
    printer_name: str | None,
    printer_model: str | None,
    explain: dict | None = None,
) -> str | None:
    """Why the file at ``path`` may not be sent to this printer; None only when it surely may.

    Refused: a printer with no model, a file that cannot be read or declares
    no model, and a file any of whose declarations does not suit the printer.
    Blocking: reads the file (the whole G-code at worst); run it in a thread.

    ``explain`` gets the models the file declares, per place it says so
    (services/decision_trace).
    """
    if not (printer_model or "").strip():
        return f"Not sent: printer {printer_name or '?'} has no model set"
    try:
        declared = declared_models(path, plate_id)
    except Exception as e:  # unreadable is not "fits"
        logger.warning("Model check: could not read %s: %s", path, e)
        return "Not sent: the file could not be read to check which printer it was sliced for"
    if explain is not None:
        explain["declared"] = {source: sorted(found) for source, found in declared.items()}
    models = {m for found in declared.values() for m in found if m}
    if not models:
        return "Not sent: the file does not say which printer it was sliced for" if REFUSE_UNDECLARED else None
    wrong = sorted(m for m in models if not models_match(m, printer_model))
    if wrong:
        logger.error(
            "Model check: %s declares %s (%s), printer %s is %s",
            path,
            wrong,
            {source: sorted(found) for source, found in declared.items()},
            printer_name,
            printer_model,
        )
        return f"Not sent: {mismatch_detail(' / '.join(wrong), printer_name, printer_model)}"
    return None


# --- the database -------------------------------------------------------------


def _source_model(connection: Any, archive_id: int | None, library_file_id: int | None) -> str | None:
    if archive_id is not None:
        model = connection.execute(
            select(_archive_table.c.sliced_for_model).where(_archive_table.c.id == archive_id)
        ).scalar()
        if model:
            return model
    if library_file_id is not None:
        metadata = connection.execute(
            select(_library_table.c.file_metadata).where(_library_table.c.id == library_file_id)
        ).scalar()
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = None
        if isinstance(metadata, dict):
            return metadata.get("sliced_for_model")
    return None


def _printer(connection: Any, printer_id: int) -> tuple[str | None, str | None] | None:
    row = connection.execute(
        select(_printer_table.c.name, _printer_table.c.model).where(_printer_table.c.id == printer_id)
    ).first()
    return (row[0], row[1]) if row is not None else None


def queue_job_refusal(
    connection: Any, *, printer_id: int | None, archive_id: int | None, library_file_id: int | None
) -> str | None:
    """Why a waiting job with this file may not be pinned to ``printer_id`` (database metadata)."""
    if printer_id is None:
        return None
    printer = _printer(connection, printer_id)
    if printer is None:
        return None
    return metadata_refusal(_source_model(connection, archive_id, library_file_id), printer[0], printer[1])


async def queue_job_refusal_async(
    db: Any, *, printer_id: int | None, archive_id: int | None, library_file_id: int | None
) -> str | None:
    """``queue_job_refusal`` for an AsyncSession, as the queue routes check before writing."""
    if printer_id is None:
        return None
    connection = await db.connection()
    return await connection.run_sync(
        lambda sync: queue_job_refusal(
            sync, printer_id=printer_id, archive_id=archive_id, library_file_id=library_file_id
        )
    )


_WATCHED = ("printer_id", "library_file_id")


@event.listens_for(Session, "before_flush")
def _refuse_wrong_printer(session: Session, flush_context: Any, instances: Any) -> None:
    """Gate 3: no flush puts a waiting job on a printer its file was not sliced for.

    A new job, or one whose printer or library file changes. The archive a
    dispatch attaches is left to the dispatch's own check (gate 1), which reads
    the file; a job that is no longer waiting is history and left alone.
    """
    checks = []
    for obj in session.new:
        if isinstance(obj, PrintQueueItem) and obj.printer_id is not None and obj.status in (None, "pending"):
            checks.append(obj)
    for obj in session.dirty:
        if (
            isinstance(obj, PrintQueueItem)
            and obj.printer_id is not None
            and obj.status == "pending"
            and any(attributes.get_history(obj, name).has_changes() for name in _WATCHED)
        ):
            checks.append(obj)
    if not checks:
        return
    connection = session.connection()
    for obj in checks:
        refusal = queue_job_refusal(
            connection, printer_id=obj.printer_id, archive_id=obj.archive_id, library_file_id=obj.library_file_id
        )
        if refusal:
            logger.error("Refused to put queue job %s on printer %s: %s", obj.id, obj.printer_id, refusal)
            raise PrinterModelMismatch(refusal)
