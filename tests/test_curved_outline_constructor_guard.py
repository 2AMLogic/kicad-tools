"""BBox-only engines must not silently admit newly supported curved edges."""

import math

import pytest

from kicad_tools.router.lattice.pathfinder import LatticePathfinder
from kicad_tools.router.mesh.pathfinder import MeshPathfinder

_CIRCLE_BOARD = '(gr_circle (center 5 5) (end 10 5) (layer "Edge.Cuts"))'
_CIRCLE_HOLE = (
    '(gr_rect (start 0 0) (end 10 10) (layer "Edge.Cuts")) '
    '(gr_circle (center 5 5) (end 6 5) (layer "Edge.Cuts"))'
)


@pytest.mark.parametrize("outline", [_CIRCLE_BOARD, _CIRCLE_HOLE])
def test_bbox_constructor_refuses_curved_boundary(outline):
    with pytest.raises(ValueError, match="curved Edge.Cuts.*bounding box"):
        LatticePathfinder.from_board(f"(kicad_pcb {outline})")


def test_mesh_keeps_a_curved_outer_boundary():
    """Issue #11955: the mesh follows the chord ring, not a bounding box."""
    router = MeshPathfinder.from_board(f"(kicad_pcb {_CIRCLE_BOARD})")
    assert len(router.outline) > 8
    assert all(math.dist(p, (5, 5)) == pytest.approx(5) for p in router.outline)
    assert router.outline_margin > 0
    assert router.cutouts == []


def test_mesh_keeps_a_curved_cutout():
    router = MeshPathfinder.from_board(f"(kicad_pcb {_CIRCLE_HOLE})")
    assert router.outline == [(0, 0), (10, 0), (10, 10), (0, 10)]
    assert len(router.cutouts) == 1
    assert router.cutout_margin > 0


@pytest.mark.parametrize("engine", [MeshPathfinder, LatticePathfinder])
def test_constructor_retains_shifted_rectangle(engine):
    router = engine.from_board(
        '(kicad_pcb (gr_rect (start 20 30) (end 30 40) (layer "Edge.Cuts")))'
    )
    assert router.outline == [(20, 30), (30, 30), (30, 40), (20, 40)]
