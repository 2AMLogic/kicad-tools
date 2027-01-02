"""Fold-back cleanup keeps a track on a two-sided surface pad (Issue #12183).

An undrilled pad on ``"F.Cu" "B.Cu"`` (or ``F&B.Cu``) is copper on both faces
and on nothing in between.  The fold-back pass used to give it a disc on its
primary layer alone, so on the other face default cleanup moved a bend off the
pad and reported the resulting open as a repair.

The new tracks are supplied directly, so the outcome does not depend on the
pathfinder, and each run uses one layer, so it measures contact there alone.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

import pytest

from kicad_tools.router.io import load_pcb_for_routing
from kicad_tools.router.layers import Layer, LayerStack
from kicad_tools.router.placement_delta import PlacementDelta
from kicad_tools.router.placement_feedback import PlacementDeltaFeedbackLoop
from kicad_tools.router.primitives import Route, Segment
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.connectivity import ConnectivityValidator
from kicad_tools.validate.copper_contact import build_copper_contact_graph

_BOARD = """(kicad_pcb (version 20240108) (generator "test")
 (general (thickness 1.6))
 (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)
  (44 "Edge.Cuts" user))
 (net 0 "") (net 1 "SIG")
 (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))
 {fixed}
)
"""

F_B = '"F.Cu" "B.Cu"'
B_F = '"B.Cu" "F.Cu"'
SHORTHAND = '"F&B.Cu"'
TWO_SIDED = [F_B, SHORTHAND, B_F]


def _pad(copper: str, at: tuple[float, float] = (10, 10), kind: str = "connect") -> str:
    drill = "(drill 0.6) " if kind == "thru_hole" else ""
    return (
        f'(footprint "Test:Contact" (layer "F.Cu") (at {at[0]} {at[1]})'
        ' (property "Reference" "J1" (at 0 -2) (layer "F.SilkS"))'
        f' (pad "1" {kind} rect (at 0 0) (size 1 2) {drill}'
        f'(layers {copper} "*.Mask") (net 1 "SIG")))'
    )


THROUGH_VIA = '(via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))'


class Outcome(NamedTuple):
    opens_before: int
    opens_after: int
    tracks_kept: bool
    repairs: tuple[int, int]


def _mirror_j1(router, board: Path, *, revert: bool = False) -> None:
    """Mirror J1 on the router and in ``board``, as placement feedback does."""
    pcb = PCB.load(str(board))
    loop = PlacementDeltaFeedbackLoop(router, pcb, verbose=False)
    placement, router_pads = loop._snapshot_placement(), loop._snapshot_router_pads()
    delta = PlacementDelta("SIG", "J1", "mirror", component_id=loop._router_pads()[0].component_id)
    applied = loop._strategy_applicator.apply_strategy(pcb, loop._strategy_from_delta(delta))
    assert applied.success
    loop._apply_delta_to_router_pads(delta)
    if revert:
        loop._restore_placement(placement)
        loop._restore_router_pads(router_pads)
    pcb.save(str(board))


def _clean_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixed: str,
    layer: Layer,
    *,
    mirror: bool = False,
    revert: bool = False,
) -> Outcome:
    """Default cleanup of a 45 deg bend at (10, 10) on ``layer``, as serialized."""
    source = tmp_path / "fixed.kicad_pcb"
    source.write_text(_BOARD.format(fixed=fixed))
    router, _ = load_pcb_for_routing(
        str(source), load_existing_routes=True, layer_stack=LayerStack.four_layer_all_signal()
    )
    if mirror:
        _mirror_j1(router, source, revert=revert)
    router.routes = [
        Route(
            1,
            "SIG",
            segments=[
                Segment(5, 10, 10, 10, 0.2, layer, 1, "SIG"),
                Segment(10, 10, 6, 14, 0.2, layer, 1, "SIG"),
            ],
        )
    ]
    repairs: list[tuple[int, int]] = []
    repair = router._repair_acute_foldbacks

    def recording_repair() -> tuple[int, int]:
        repairs.append(repair())
        return repairs[-1]

    monkeypatch.setattr(router, "_repair_acute_foldbacks", recording_repair)

    opens, tracks = [], []
    for name, skip_cleanup in (("before", True), ("after", False)):
        board = tmp_path / f"{name}.kicad_pcb"
        board.write_text(
            source.read_text().rstrip()[:-1] + router.to_sexp(skip_cleanup=skip_cleanup) + ")"
        )
        opens.append(build_copper_contact_graph(ConnectivityValidator(board), 1).open_count())
        tracks.append(
            {
                frozenset({tuple(s.start), tuple(s.end)})
                for s in PCB.load(str(board)).segments
                if s.layer == layer.kicad_name
            }
        )
    assert len(repairs) == 1, "default cleanup runs the fold-back pass once"
    return Outcome(opens[0], opens[1], tracks[0] == tracks[1], repairs[0])


@pytest.mark.parametrize("layer", [Layer.F_CU, Layer.B_CU])
@pytest.mark.parametrize("copper", TWO_SIDED)
def test_bend_on_either_face_of_a_two_sided_pad_is_kept(tmp_path, monkeypatch, copper, layer):
    outcome = _clean_up(tmp_path, monkeypatch, _pad(copper), layer)
    assert outcome == Outcome(0, 0, tracks_kept=True, repairs=(0, 0))


@pytest.mark.parametrize(
    ("copper", "layer"), [(F_B, Layer.B_CU), (SHORTHAND, Layer.B_CU), (B_F, Layer.F_CU)]
)
def test_exposed_bend_keeps_a_mid_leg_pad_on_its_second_face(tmp_path, monkeypatch, copper, layer):
    """The pad sits on the diagonal leg, clear of the bend: a contact to retain."""
    outcome = _clean_up(tmp_path, monkeypatch, _pad(copper, at=(9, 11)), layer)
    assert (outcome.opens_before, outcome.opens_after) == (0, 0)
    # The pass did see an exposed bend, whether or not it found a safe repair.
    assert sum(outcome.repairs) == 1


@pytest.mark.parametrize("layer", [Layer.IN1_CU, Layer.IN2_CU])
@pytest.mark.parametrize("copper", TWO_SIDED)
def test_two_sided_pad_has_no_inner_copper(tmp_path, monkeypatch, copper, layer):
    """The track never touched the pad, so the bend is exposed and repairable."""
    outcome = _clean_up(tmp_path, monkeypatch, _pad(copper), layer)
    assert outcome == Outcome(1, 1, tracks_kept=False, repairs=(1, 0))


@pytest.mark.parametrize(
    ("copper", "own", "other"),
    [('"F.Cu"', Layer.F_CU, Layer.B_CU), ('"B.Cu"', Layer.B_CU, Layer.F_CU)],
)
def test_single_face_pad_protects_only_its_own_face(tmp_path, monkeypatch, copper, own, other):
    kept = _clean_up(tmp_path, monkeypatch, _pad(copper, kind="smd"), own)
    assert kept == Outcome(0, 0, tracks_kept=True, repairs=(0, 0))
    repaired = _clean_up(tmp_path, monkeypatch, _pad(copper, kind="smd"), other)
    assert repaired == Outcome(1, 1, tracks_kept=False, repairs=(1, 0))


@pytest.mark.parametrize("layer", [Layer.IN1_CU, Layer.IN2_CU])
@pytest.mark.parametrize(
    "fixed", [_pad('"*.Cu"', kind="thru_hole"), THROUGH_VIA], ids=["pad", "via"]
)
def test_through_copper_protects_inner_layers(tmp_path, monkeypatch, fixed, layer):
    outcome = _clean_up(tmp_path, monkeypatch, fixed, layer)
    assert outcome == Outcome(0, 0, tracks_kept=True, repairs=(0, 0))


FACES = [('"F.Cu"', Layer.F_CU, Layer.B_CU), ('"B.Cu"', Layer.B_CU, Layer.F_CU)]


@pytest.mark.parametrize(("copper", "loaded", "mirrored"), FACES)
@pytest.mark.parametrize("revert", [False, True])
def test_mirrored_pad_protects_the_face_it_is_on(
    tmp_path, monkeypatch, copper, loaded, mirrored, revert
):
    """Placement feedback flips the loaded pad; a rejected flip puts it back."""
    own, other = (loaded, mirrored) if revert else (mirrored, loaded)
    fixed = _pad(copper, kind="smd")
    kept = _clean_up(tmp_path, monkeypatch, fixed, own, mirror=True, revert=revert)
    assert kept == Outcome(0, 0, tracks_kept=True, repairs=(0, 0))
    repaired = _clean_up(tmp_path, monkeypatch, fixed, other, mirror=True, revert=revert)
    assert repaired == Outcome(1, 1, tracks_kept=False, repairs=(1, 0))


@pytest.mark.parametrize(("copper", "loaded", "mirrored"), FACES)
def test_exposed_bend_keeps_a_mid_leg_pad_after_a_mirror(
    tmp_path, monkeypatch, copper, loaded, mirrored
):
    fixed = _pad(copper, at=(9, 11), kind="smd")
    outcome = _clean_up(tmp_path, monkeypatch, fixed, mirrored, mirror=True)
    assert (outcome.opens_before, outcome.opens_after) == (0, 0)


@pytest.mark.parametrize("revert", [False, True])
@pytest.mark.parametrize(
    ("copper", "kind"),
    [
        ('"F.Cu" "F.Mask" "F.Paste"', "smd"),
        ('"B.Cu" "F.Mask"', "smd"),
        (SHORTHAND, "connect"),
        ('"*.Cu" "F.Mask"', "thru_hole"),
    ],
)
def test_mirror_keeps_authored_layers_in_step_with_the_board(tmp_path, copper, kind, revert):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(_BOARD.format(fixed=_pad(copper, kind=kind)))
    router, _ = load_pcb_for_routing(str(board))
    (pad,) = router.pads.values()
    loaded = pad.authored_layers
    _mirror_j1(router, board, revert=revert)
    (board_pad,) = PCB.load(str(board)).footprints[0].pads
    assert pad.authored_layers == tuple(board_pad.layers)
    assert (pad.authored_layers == loaded) is (revert or copper == SHORTHAND)
