"""Splitting a plate into smaller plates: the ways to print its pieces on two plates or more (fork).

See services/plate_split.py.
"""

from __future__ import annotations

from types import SimpleNamespace

from backend.app.services.plate_move import CoverPlate
from backend.app.services.plate_split import splits

TOP, BOTTOM, TRAY = 1, 2, 3


def plate(pid: int, pieces: dict[int, int], seconds: int = 3600) -> CoverPlate:
    return CoverPlate(SimpleNamespace(id=pid), tuple(sorted(pieces.items())), seconds)  # type: ignore[arg-type]


def ids(found: list[list[CoverPlate]]) -> list[list[int]]:
    return [sorted(o.plate.id for o in way) for way in found]


def test_two_lids_split_into_the_lid_plate_twice():
    lid = plate(1, {TOP: 1})
    assert ids(splits([lid], {TOP: 2})) == [[1, 1]]


def test_a_whole_box_splits_into_a_set_and_its_tray_before_every_part_on_its_own():
    lid, base, tray = plate(1, {TOP: 1}), plate(2, {BOTTOM: 1}), plate(3, {TRAY: 1})
    pair = plate(4, {TOP: 1, BOTTOM: 1})
    assert ids(splits([lid, base, tray, pair], {TOP: 1, BOTTOM: 1, TRAY: 1})) == [[3, 4], [1, 2, 3]]


def test_no_way_keeps_a_spare_plate_or_one_printing_nothing_wanted():
    lid, base = plate(1, {TOP: 1}), plate(2, {BOTTOM: 1})
    pair = plate(4, {TOP: 1, BOTTOM: 1})
    whole = plate(5, {TOP: 1, BOTTOM: 1, TRAY: 1})
    other = plate(6, {9: 1})
    found = ids(splits([lid, base, pair, whole, other], {TOP: 1, BOTTOM: 1}))
    # The pair alone (or the whole box alone) is one plate, not a split; nothing with a plate to spare.
    assert found == [[1, 2]]


def test_ways_printing_nothing_extra_come_first_then_the_fewest_plates_then_the_shortest():
    one, two = plate(1, {TRAY: 1}, 1000), plate(2, {TRAY: 2}, 1500)
    with_lid = plate(3, {TRAY: 2, TOP: 1}, 100)
    found = ids(splits([one, two, with_lid], {TRAY: 4}))
    assert found[:3] == [[2, 2], [1, 1, 2], [1, 1, 1, 1]]
    # The ones printing a lid nobody asked for after all of those.
    assert all(3 in way for way in found[3:]) and found[3:]


def test_the_same_size_plate_alone_gives_no_split():
    assert splits([plate(1, {TOP: 2})], {TOP: 2}) == []
    assert splits([], {TOP: 2}) == []
