"""Fold-back cleanup keeps a track on the blind via it taps (Issue #12158).

A blind or buried via is copper on **every** layer of its drilled span, not
only on the two layers its ``(layers ...)`` pair names.  The fold-back pass
used to give such a via a disc on its two end layers alone, so on a layer in
between it neither saw the via burying a bend at its centre nor kept the via
on the copper it rewrote: default cleanup moved the bend off the via and
reported the resulting open as a repair.

Each board here supplies its new tracks directly, so the outcome does not
depend on the pathfinder.  The fixed copper comes from the input board, which
is the copper the pass's connectivity guard cannot see.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.router.io import load_pcb_for_routing
from kicad_tools.router.layers import Layer, LayerStack
from kicad_tools.router.primitives import Route, Segment
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.connectivity import ConnectivityValidator
from kicad_tools.validate.copper_contact import build_copper_contact_graph
from kicad_tools.validate.rules.sharp_trace_corner import SharpTraceCornerRule

Point = tuple[float, float]

_BOARD = """(kicad_pcb (version 20240108) (generator "test")
 (general (thickness 1.6))
 (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)
  (44 "Edge.Cuts" user))
 (net 0 "") (net 1 "SIG")
 (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))
 {fixed}
)
"""

# A 45 deg bend on In1.Cu with its vertex at (10, 10): legs of 5.00 and 5.66 mm.
_BEND: tuple[tuple[Point, Point], ...] = (((5, 10), (10, 10)), ((10, 10), (6, 14)))


def _via(at: Point, layers: tuple[str, str], keyword: str = "") -> str:
    return (
        f"(via {keyword} (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) "
        f'(layers "{layers[0]}" "{layers[1]}") (net 1))'
    )


def _stub(at: Point, layer: str) -> str:
    """Fixed track leaving the via sideways on ``layer``."""
    return (
        f'(segment (start {at[0]} {at[1]}) (end 15 {at[1]}) (width 0.2) (layer "{layer}") (net 1))'
    )


def _clean_up(tmp_path: Path, fixed: str, tracks=_BEND) -> tuple[Path, Path]:
    """The board with ``tracks`` added on In1.Cu, before and after default cleanup."""
    source = tmp_path / "fixed.kicad_pcb"
    source.write_text(_BOARD.format(fixed=fixed))
    router, _ = load_pcb_for_routing(
        str(source), load_existing_routes=True, layer_stack=LayerStack.four_layer_all_signal()
    )
    router.routes = [
        Route(
            1,
            "SIG",
            segments=[
                Segment(a[0], a[1], b[0], b[1], 0.2, Layer.IN1_CU, 1, "SIG") for a, b in tracks
            ],
        )
    ]
    boards = []
    for name, skip_cleanup in (("before", True), ("after", False)):
        board = tmp_path / f"{name}.kicad_pcb"
        board.write_text(
            source.read_text().rstrip()[:-1] + router.to_sexp(skip_cleanup=skip_cleanup) + ")"
        )
        boards.append(board)
    return boards[0], boards[1]


def _opens(board: Path) -> int:
    return build_copper_contact_graph(ConnectivityValidator(board), 1).open_count()


def _in1_tracks(board: Path) -> set[frozenset[Point]]:
    return {
        frozenset(
            {(round(s.start[0], 4), round(s.start[1], 4)), (round(s.end[0], 4), round(s.end[1], 4))}
        )
        for s in PCB.load(str(board)).segments
        if s.layer == "In1.Cu"
    }


def _sharp_corners(board: Path) -> list[tuple[str, Point, str]]:
    violations = SharpTraceCornerRule().check(PCB.load(str(board)), None).violations
    return [
        (v.layer, (round(v.location[0], 2), round(v.location[1], 2)), v.corner_class)
        for v in violations
    ]


@pytest.mark.parametrize(
    ("layers", "keyword"),
    [(("F.Cu", "In2.Cu"), "blind"), (("In2.Cu", "F.Cu"), "blind"), (("F.Cu", "B.Cu"), "")],
    ids=["blind_f_to_in2", "blind_in2_to_f", "through"],
)
def test_bend_at_a_via_that_reaches_its_layer_stays_connected(tmp_path, layers, keyword):
    """The issue's repro: a bend at the centre of a via whose span crosses In1.Cu."""
    fixed = _stub((10, 10), "F.Cu") + _via((10, 10), layers, keyword)
    before, after = _clean_up(tmp_path, fixed)

    assert _opens(before) == 0
    # The via's copper fills the wedge on In1.Cu, so the gate does not flag
    # the bend and cleanup has nothing to repair there.
    assert _sharp_corners(before) == []
    assert _opens(after) == 0
    assert _in1_tracks(after) == _in1_tracks(before)


@pytest.mark.parametrize(
    "layers", [("B.Cu", "In2.Cu"), ("In2.Cu", "B.Cu")], ids=["b_to_in2", "in2_to_b"]
)
def test_bend_over_a_blind_via_that_stops_short_of_its_layer_is_repaired(tmp_path, layers):
    """A B.Cu-In2.Cu via has no copper on In1.Cu: the bend there is exposed."""
    fixed = _stub((10, 10), "B.Cu") + _via((10, 10), layers, "blind")
    before, after = _clean_up(tmp_path, fixed)

    assert _sharp_corners(before) == [("In1.Cu", (10.0, 10.0), "bend")]
    assert _sharp_corners(after) == []
    assert _in1_tracks(after) != _in1_tracks(before)
    # The new tracks never touched the via, so the repair changes no contact.
    assert _opens(before) == _opens(after) == 1


def test_blind_via_tapped_mid_leg_stays_on_the_copper(tmp_path):
    """Anchor retention: every candidate would strand a via the long leg crosses.

    The bend at (10, 10) is 1.5 mm from the via, so the via does not bury it
    and the fold-back is a repair target.  Each rewrite drops the stretch of
    the long leg the via sits on, so all of them must be refused.
    """
    tracks = (((10, 10), (10, 16)), ((10, 10), (7, 13)))
    fixed = _stub((10, 11.5), "F.Cu") + _via((10, 11.5), ("F.Cu", "In2.Cu"), "blind")
    before, after = _clean_up(tmp_path, fixed, tracks)

    assert _opens(before) == 0
    assert _sharp_corners(before) == [("In1.Cu", (10.0, 10.0), "bend")]
    assert _opens(after) == 0
    assert _in1_tracks(after) == _in1_tracks(before)
