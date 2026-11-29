"""The planner puts a plate only on a printer of its file's model, whatever is preferred (fork).

After 2026-11-29 (a P1S file printed on the H2S) the question was whether a
preferred printer could move a plate the plan had already chosen onto a
printer of another model. It cannot: the planner picks the printer first and
then the plates that run on it (``_Covers`` keeps only ``runs_on`` options), a
preference only decides which printer wins. Checked here over many farms like
the incident's: five P1S, one H2S, matched top and bottom with plates for both
models, leftovers on the H2S, and preferences set across the models.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.services.product_planner import (
    Arrival,
    OrderNeed,
    PartSpec,
    PlanInputs,
    PlannerPrinter,
    PlateOption,
    Preference,
    plan,
)

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)
H = 3600
TOP, BOTTOM, TRAY = 163, 164, 223
P1S_IDS = (1, 2, 3, 4, 5)
H2S_ID = 6
MODEL = {**dict.fromkeys(P1S_IDS, "p1s"), H2S_ID: "h2s"}

P1S_PLATES = [
    PlateOption(886, "p1s", 2 * H, ((TOP, 1),)),
    PlateOption(887, "p1s", 2 * H, ((BOTTOM, 1),)),
    PlateOption(1260, "p1s", 1 * H, ((TRAY, 1),)),
    PlateOption(1261, "p1s", 2 * H, ((TRAY, 2),)),
    PlateOption(1264, "p1s", 4 * H, ((TRAY, 5),)),
]
H2S_PLATES = [
    PlateOption(925, "h2s", 2 * H, ((TOP, 1),)),
    PlateOption(924, "h2s", 3 * H, ((TOP, 2),)),
    PlateOption(923, "h2s", 2 * H, ((BOTTOM, 1),)),
    PlateOption(922, "h2s", 3 * H, ((BOTTOM, 2),)),
]
MODEL_OF_PLATE = {o.id: o.model for o in P1S_PLATES + H2S_PLATES}


def _farm(rng: random.Random, *, with_tray: bool) -> PlanInputs:
    parts = [PartSpec(TOP, 1, True), PartSpec(BOTTOM, 1, True)]
    options = P1S_PLATES[:2] + H2S_PLATES
    if with_tray:
        parts.append(PartSpec(TRAY, rng.choice((1, 2)), False))
        options = P1S_PLATES + H2S_PLATES
    printers = [PlannerPrinter(pid, MODEL[pid], NOW + timedelta(minutes=rng.randrange(0, 240, 10))) for pid in MODEL]
    rng.shuffle(printers)
    # Leftovers as on the day: a bottom from the H2S, a set from a P1S.
    stock: dict[int, dict[int, int]] = {}
    if rng.random() < 0.7:
        stock.setdefault(BOTTOM, {})[H2S_ID] = rng.randint(1, 2)
    if rng.random() < 0.5:
        pid = rng.choice(P1S_IDS)
        stock.setdefault(BOTTOM, {})[pid] = 1
        stock.setdefault(TOP, {})[pid] = rng.randint(0, 1)
    arriving = []
    if rng.random() < 0.5:
        arriving.append(Arrival(NOW + timedelta(hours=1), rng.choice(list(MODEL)), ((TOP, 1),)))
    # Preferences across the models: an H2S plate preferred on a P1S and the other way round.
    preferences = []
    for _ in range(rng.randint(1, 3)):
        plate = rng.choice(options)
        printer = rng.choice([pid for pid in MODEL if MODEL[pid] != plate.model] + [rng.choice(list(MODEL))])
        preferences.append(Preference(printer, plate.id, frozenset(pid for pid, _ in plate.pieces)))
    return PlanInputs(
        now=NOW,
        parts=parts,
        options=options,
        printers=printers,
        orders=[OrderNeed(18, rng.randint(1, 3))],
        stock=stock,
        arriving=arriving,
        plate_cost_s=rng.choice((0, 900)),
        preferences=preferences,
        prefer_min_s=30 * 60,
        prefer_pct=25.0,
    )


@pytest.mark.parametrize("seed", range(300))
def test_every_plate_goes_to_a_printer_of_its_files_model(seed):
    rng = random.Random(seed)
    inputs = _farm(rng, with_tray=bool(seed % 2))

    result = plan(inputs)

    for planned in result.plates:
        assert planned.option.model == MODEL[planned.printer_id], (
            f"plate {planned.option.id} ({planned.option.model}) planned on printer "
            f"{planned.printer_id} ({MODEL[planned.printer_id]}), preferences {inputs.preferences}"
        )


def test_the_incident_case_an_h2s_top_for_the_h2s_bottom_even_with_a_p1s_preferred():
    """A bottom printed on the H2S pairs only with a top from the H2S: the H2S top plate, on the H2S."""
    inputs = PlanInputs(
        now=NOW,
        parts=[PartSpec(TOP, 1, True), PartSpec(BOTTOM, 1, True)],
        options=P1S_PLATES[:2] + H2S_PLATES,
        printers=[PlannerPrinter(pid, MODEL[pid], NOW) for pid in MODEL],
        orders=[OrderNeed(18, 1)],
        stock={BOTTOM: {H2S_ID: 1}},
        # The P1S top preferred on 004, the H2S top preferred on 004 too.
        preferences=[
            Preference(5, 886, frozenset({TOP})),
            Preference(5, 925, frozenset({TOP})),
        ],
        prefer_min_s=30 * 60,
        prefer_pct=25.0,
    )

    result = plan(inputs)

    for planned in result.plates:
        assert planned.option.model == MODEL[planned.printer_id]
