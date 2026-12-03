"""Moving a plate to another printer: the cover of its pieces, and where moved matched parts pair (fork).

See services/plate_move.py and products.settle_moved_pairs; the API in
tests/integration/test_plate_move_fork.py.
"""

from __future__ import annotations

from types import SimpleNamespace

from backend.app.models.products import ProductJob
from backend.app.services import product_planner as planner, products as svc
from backend.app.services.plate_move import CoverPlate, cover


def test_settling_pairs_takes_only_the_moved_pieces_that_make_sets():
    specs = [
        planner.PartSpec(1, 1, True, product_id=7),
        planner.PartSpec(2, 1, True, product_id=7),
        planner.PartSpec(3, 1, False, product_id=7),
    ]

    def job(pieces: dict[int, int], printer: int, planned: int, status: str = "planned") -> ProductJob:
        return ProductJob(
            product_id=7,
            printer_id=printer,
            planned_printer_id=planned,
            pinned=True,
            status=status,
            pieces={str(k): v for k, v in pieces.items()},
            counted=True,
        )

    # Printer 5 has a set of its own and a lid left over; two lids and a base moved there.
    own_lid, own_base, spare_lid = job({1: 1}, 5, 5), job({2: 1}, 5, 5), job({1: 1}, 5, 5)
    moved_base = job({2: 1}, 5, 9, status="printing")
    moved_lids = [job({1: 1}, 5, 9), job({1: 1}, 5, 9)]
    svc.settle_moved_pairs(specs, {}, [own_lid, own_base, spare_lid, moved_base, *moved_lids], {1, 2, 3})
    # The moved base completes the spare lid; the moved lids find nothing there.
    assert moved_base.pairs_here is True
    assert [j.pairs_here for j in moved_lids] == [False, False]
    assert own_lid.pairs_here is None
    assert svc.piece_printer(moved_base) == 5
    assert svc.piece_printer(moved_lids[0]) == planner.UNKNOWN_PRINTER

    # A base in stock on printer 6 pairs a lid moved there.
    lid = job({1: 1}, 6, 9)
    svc.settle_moved_pairs(specs, {2: {6: 1}}, [lid], {1, 2, 3})
    assert lid.pairs_here is True


def test_the_cover_takes_fewest_plates_then_fewest_extra_pieces_then_the_shortest():
    def plate(pid: int, pieces: dict[int, int], seconds: int) -> CoverPlate:
        return CoverPlate(SimpleNamespace(id=pid), tuple(sorted(pieces.items())), seconds)

    lid, lid2, base, whole, slow_lid = (
        plate(1, {1: 1}, 100),
        plate(2, {1: 2}, 150),
        plate(3, {2: 1}, 100),
        plate(4, {1: 1, 2: 1, 3: 1}, 300),
        plate(5, {1: 1}, 900),
    )
    assert [o.plate.id for o in cover([lid, lid2, base, whole, slow_lid], {1: 1})] == [1]
    assert [o.plate.id for o in cover([lid, lid2, base], {1: 2})] == [2]
    # One plate printing a tray too beats two plates.
    assert [o.plate.id for o in cover([lid, base, whole], {1: 1, 2: 1})] == [4]
    assert sorted(o.plate.id for o in cover([lid, base], {1: 1, 2: 1})) == [1, 3]
    assert cover([lid], {2: 1}) is None
    assert cover([lid], {}) == []
