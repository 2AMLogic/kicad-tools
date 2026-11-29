"""Prospective own-pad entries against the land ``mask_to_copper`` really judges.

Issue #10784 probe and regression tests.  ``mask_to_copper`` resolves the
copper its own-land classes judge against: a mask-only aperture resolves to the
one numbered land of the same footprint that contains it (issue #10323), and a
masked pad inside a copper-only pad of the same number to the two together
(issue #10758).  The prospective helper ``clean_own_pad_entry`` applies no such
resolution -- its callers hand it one pad's own copper -- so a caller could
refuse a track the checker classes ``within_own_pad``.  The resolver the checker
uses, ``resolve_mask_land``, is now shared with every caller that holds the
footprint's pads.

Both descriptions are probed on the boards their issues describe, each with
the 0.15 mm GND track of issue #10758: one ending on the land under mask
0.0375 mm short of the opening, one ending inside the opening, one crossing the
opening, and one shallow entry into it.  The checker's dispositions were first
measured on the native pipeline (pinned ``kicad/kicad`` image, KiCad 10.0.6);
they reproduce below from the source-side standard pad model, so the module
needs no kicad-cli.

Before the fix, measured on main:

* A two-pad terminal was reachable and wrong in all three callers.  The track
  ending on the land short of the opening read ``within_own_pad`` to the
  checker and a defect to ``pad_slits`` (which also charged the disjoint gap
  outright); ``repair_mask_copper`` and the stitch weld handed the helper the
  inner pad alone.
* A separate aperture was wrong only in principle: handed the aperture's own
  polygon the helper refuses the same track, but no caller reached that call.
  ``repair_mask_copper`` refuses every finding on the aperture on its empty net
  first, and the stitch weld only resolves numbered pads.  Those facts are
  pinned below so a change to any of them has to come with the resolver.
  ``pad_slits`` modelled neither the netless aperture nor the maskless land
  until issue #10802 keyed the aperture by the land it resolves to
  (``test_pad_slits_judges_a_separate_aperture_against_its_land``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import LineString, box
from shapely.ops import unary_union

from kicad_tools.drc.repair_mask_copper import MaskCopperRepairer
from kicad_tools.drc.violation import DRCViolation, Location, Severity, ViolationType
from kicad_tools.router.io import load_pcb_for_routing
from kicad_tools.router.layers import Layer
from kicad_tools.router.optimizer.pad_slits import mask_opening_check
from kicad_tools.router.oracle_completion import _weld_pad_openings
from kicad_tools.router.primitives import Segment
from kicad_tools.validate import mask_copper
from kicad_tools.validate.mask_copper import (
    MaskCopperPolicy,
    assess_attributed_geometry,
    assessment_results,
    clean_own_pad_entry,
)
from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

LAND = "10000000-0000-0000-0000-000000000001"
APERTURE = "10000000-0000-0000-0000-000000000002"
TRACK = "20000000-0000-0000-0000-000000000001"
FOOTPRINT = "10000000-0000-0000-0000-00000000000f"

POLICY = MaskCopperPolicy(
    clearance_mm=0.09,
    source="probe",
    process="probe",
    revision="r1",
    warning_clearance_mm=0.15,
)

# --- A separate mask aperture over a numbered land (issue #10323) -----------

#: U1/25, the 3.4 x 7.8 mm HTSSOP land the aperture sits on.
LAND_SHAPE = box(98.3, 96.1, 101.7, 103.9)
#: Its 2.4 x 2.98 mm mask aperture, wholly inside the land.
APERTURE_SHAPE = box(98.8, 98.51, 101.2, 101.49)

#: Ends inside the land 0.05 mm short of the aperture; the end cap pokes in.
SHORT_OF_APERTURE = ((90.0, 100.0), (98.75, 100.0))
#: Runs along the aperture's bottom edge with both ends outside it.
STRADDLING_EDGE = ((90.0, 98.45), (110.0, 98.45))
#: Crosses the aperture's bottom edge about 58 degrees off its normal, ending inside.
SHALLOW_ENTRY = ((94.0, 95.0), (100.5, 99.0))
#: Ends at the aperture's centre: the one clean entry through it.
CENTRE_ENTRY = ((90.0, 100.0), (100.0, 100.0))
#: Crosses the aperture through its centre with both ends outside it.
APERTURE_CROSSING = ((90.0, 100.0), (110.0, 100.0))
#: Ends on the land under mask, 1.4 mm short of the opening: nothing beside it.
ON_THE_LAND = ((90.0, 103.0), (99.0, 103.0))

APERTURE_WIDTH = 0.2

# --- One terminal written as two pads (issue #10758) -------------------------

#: U1/29: a 1.30 x 4.30 mm copper-only pad with a 1.00 x 4.00 mm copper-and-mask
#: pad of the same number inside it, both centred at (100, 100).
OUTER_SHAPE = box(99.35, 97.85, 100.65, 102.15)
INNER_SHAPE = box(99.5, 98.0, 100.5, 102.0)

#: The issue's track: ends on the land, its cap 0.0375 mm short of the opening.
SHORT_OF_OPENING = ((101.8125, 100.0), (100.6125, 100.0))
#: Ends on the land, its cap 0.025 mm inside the opening.
CAP_INTO_OPENING = ((101.8125, 100.0), (100.55, 100.0))
#: Crosses the land and the opening, both ends outside.
CROSSING = ((90.0, 100.0), (110.0, 100.0))
#: Crosses the opening's bottom edge about 58 degrees off its normal, ending inside.
SHALLOW_INNER_ENTRY = ((96.0, 94.0), (100.3, 99.6))

TWO_PAD_WIDTH = 0.15


def _board(track, width, pads, side: str = "F") -> str:
    (x1, y1), (x2, y2) = track
    return f"""(kicad_pcb (version 20241229) (generator "probe") (generator_version "8.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (38 "B.Mask" user) (39 "F.Mask" user)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "GND")
  (footprint "Package_SO:EP" (layer "{side}.Cu") (at 100 100) (uuid "{FOOTPRINT}")
    (property "Reference" "U1" (at 0 -6 0) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15)))
      (uuid "10000000-0000-0000-0000-0000000000a1"))
{pads}
  )
  (segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{side}.Cu") (net 1)
    (uuid "{TRACK}"))
  (gr_rect (start 90 85) (end 110 115) (stroke (width 0.1) (type default)) (fill none)
    (layer "Edge.Cuts") (uuid "10000000-0000-0000-0000-0000000000e1"))
)
"""


def _aperture_board(
    track, side: str = "F", aperture_size: str = "2.4 2.98", extra_layer=None
) -> str:
    extra = (
        f'(pad "" smd rect (at 0.6 0.4) (size 0.3 0.3) (layers "{extra_layer}")'
        ' (uuid "10000000-0000-0000-0000-0000000000c1"))'
        if extra_layer
        else ""
    )
    return _board(
        track,
        APERTURE_WIDTH,
        f"""    (pad "25" smd rect (at 0 0) (size 3.4 7.8) (layers "{side}.Cu") (zone_connect 2)
      (net 1 "GND") (uuid "{LAND}"))
    (pad "" smd rect (at 0 0) (size {aperture_size}) (layers "{side}.Mask") (uuid "{APERTURE}"))
    {extra}""",
        side,
    )


def _two_pad_board(track) -> str:
    return _board(
        track,
        TWO_PAD_WIDTH,
        f"""    (pad "29" smd rect (at 0 0) (size 1.3 4.3) (layers "F.Cu") (zone_connect 2)
      (net 1 "GND") (uuid "{LAND}"))
    (pad "29" smd rect (at 0 0) (size 1.0 4.0) (layers "F.Cu" "F.Mask") (net 1 "GND")
      (uuid "{APERTURE}"))""",
    )


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "probe.kicad_pcb"
    path.write_text(text)
    return path


def _copper(track, width):
    """The track's copper as the checker reads it: a capsule around the centreline."""
    return LineString(track).buffer(width / 2, quad_segs=64)


def _land_pad(shape, ref):
    return {
        "kind": "pad:rect",
        "net": "GND",
        "pad_ref": ref,
        "parent_uuid": FOOTPRINT,
        "layers_geometry": {"F.Cu": shape},
        "margin_mm": {},
    }


def _inner_pad():
    return {
        "kind": "pad:rect",
        "net": "GND",
        "pad_ref": "U1/29",
        "parent_uuid": FOOTPRINT,
        "layers_geometry": {"F.Cu": INNER_SHAPE, "F.Mask": INNER_SHAPE},
        "margin_mm": {"F.Mask": 0.0},
    }


def _assess(track, width, land, opening_pad):
    """The checker's assessment of ``track`` on the same geometry as the board."""
    objects = {
        LAND: land,
        APERTURE: opening_pad,
        TRACK: {
            "kind": "segment",
            "net": "GND",
            "pad_ref": None,
            "parent_uuid": "",
            "layers_geometry": {"F.Cu": _copper(track, width)},
            "margin_mm": {},
            "width_mm": width,
            "endpoints_mm": tuple(track),
        },
    }

    def material(layer):
        return unary_union(
            [o["layers_geometry"][layer] for o in objects.values() if layer in o["layers_geometry"]]
        )

    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.6",
        {},
        layers={"F.Mask": material("F.Mask"), "F.Cu": material("F.Cu")},
    )
    return assess_attributed_geometry(
        AttributedMaskGeometry(
            exported, objects, provenance={"max_error_mm_per_construction": 0.005}
        ),
        POLICY,
        (),
    )


SEPARATE_APERTURE_PAD = {
    "kind": "pad:rect",
    "net": "",
    "pad_ref": None,
    "parent_uuid": FOOTPRINT,
    "layers": ["F.Mask"],
    "layers_geometry": {"F.Mask": APERTURE_SHAPE},
    "margin_mm": {"F.Mask": 0.0},
}


def _measurement(track, width, land, opening_pad):
    result = _assess(track, width, land, opening_pad)
    assert result.coverage == "complete", result.reasons
    found = [m for m in result.measurements if m.conductor_uuid == TRACK]
    assert len(found) == 1
    return found[0]


def _error_findings(track, width, land, opening_pad) -> list[DRCViolation]:
    """The checker's error findings as ``fix-drc`` hands them to the repairer."""
    findings = []
    for found in assessment_results(_assess(track, width, land, opening_pad)).violations:
        if found.severity != "error":
            continue
        location = found.location or (0.0, 0.0)
        findings.append(
            DRCViolation(
                type=ViolationType.MASK_TO_COPPER,
                type_str="mask_to_copper",
                severity=Severity.ERROR,
                message=found.message,
                locations=[Location(x_mm=location[0], y_mm=location[1], layer=found.layer or "")],
                items=list(found.items),
                nets=list(found.nets),
                required_value_mm=found.required_value,
                actual_value_mm=found.actual_value,
            )
        )
    return findings


def _predicts(opening, track, width, owner_copper) -> bool:
    return clean_own_pad_entry(
        opening,
        _copper(track, width),
        owner_copper,
        "pad:rect",
        width,
        track,
        clearance_mm=POLICY.clearance_mm,
        uncertainty_mm=0.0101,
        margin_mm=0.0,
    )


# --- A separate aperture ------------------------------------------------------


@pytest.mark.parametrize(
    "track, disposition, failed_condition",
    [
        (SHORT_OF_APERTURE, "within_own_pad", None),
        (STRADDLING_EDGE, "violation", 4),
        (SHALLOW_ENTRY, "violation", 4),
    ],
)
def test_checker_judges_a_separate_aperture_against_the_resolved_land(
    track, disposition, failed_condition
):
    measurement = _measurement(
        track, APERTURE_WIDTH, _land_pad(LAND_SHAPE, "U1/25"), SEPARATE_APERTURE_PAD
    )
    assert (measurement.opening_uuids, measurement.owner_ref) == ((APERTURE,), "U1/25")
    assert measurement.disposition == disposition
    assert measurement.within_own_pad_failed_condition == failed_condition


def test_predictor_refuses_the_short_entry_unless_handed_the_land():
    """The asymmetry itself: the aperture's own polygon refuses what the land admits."""
    assert _predicts(APERTURE_SHAPE, SHORT_OF_APERTURE, APERTURE_WIDTH, APERTURE_SHAPE) is False
    assert _predicts(APERTURE_SHAPE, SHORT_OF_APERTURE, APERTURE_WIDTH, LAND_SHAPE) is True
    assert _measurement(
        SHORT_OF_APERTURE, APERTURE_WIDTH, _land_pad(LAND_SHAPE, "U1/25"), SEPARATE_APERTURE_PAD
    ).disposition == ("within_own_pad")
    assert (
        _error_findings(
            SHORT_OF_APERTURE, APERTURE_WIDTH, _land_pad(LAND_SHAPE, "U1/25"), SEPARATE_APERTURE_PAD
        )
        == []
    )


def test_repairer_opening_model_carries_the_separate_apertures_land(tmp_path):
    path = _write(tmp_path, _aperture_board(SHORT_OF_APERTURE))
    repairer = MaskCopperRepairer(path)
    aperture = repairer._pad_mask_openings[(APERTURE, "F.Cu")]
    assert repairer._openings()[APERTURE][3] == ""
    assert aperture.copper.symmetric_difference(LAND_SHAPE).is_empty


def _aperture_gate(
    tmp_path, track=STRADDLING_EDGE, side="F", aperture_size="2.4 2.98", extra_layer=None
):
    """The optimizer's mask gate on the aperture board, and a leg builder on its GND net."""
    path = _write(tmp_path, _aperture_board(track, side, aperture_size, extra_layer))
    router, net_map = load_pcb_for_routing(
        str(path), force_python=True, validate_drc=False, mark_plane_zones=False
    )
    ((net_name, net),) = net_map.items()
    land = next(pad for pad in router.grid.pads if pad.pin == "25")
    aperture = next(pad for pad in router.grid.pads if f"{side}.Mask" in pad.authored_layers)
    assert (land.pin, land.net_name, land.authored_layers) == ("25", "GND", (f"{side}.Cu",))
    assert (aperture.pin, aperture.net_name, aperture.authored_layers) == (
        "",
        "",
        (f"{side}.Mask",),
    )
    layer = Layer.F_CU if side == "F" else Layer.B_CU

    def leg(points, width=APERTURE_WIDTH, on=layer, net_id=net):
        return Segment(*points[0], *points[1], width, on, net_id, net_name)

    return mask_opening_check(router.grid, POLICY.clearance_mm, 0.0), leg


@pytest.mark.parametrize(
    "track, clean",
    [
        (SHORT_OF_APERTURE, True),
        (CENTRE_ENTRY, True),
        (APERTURE_CROSSING, False),
        (STRADDLING_EDGE, False),
        (SHALLOW_ENTRY, False),
    ],
)
def test_pad_slits_judges_a_separate_aperture_against_its_land(tmp_path, track, clean):
    """Issue #10802: the netless aperture is keyed by the land the resolver finds under it."""
    gate, leg = _aperture_gate(tmp_path, track)
    assert gate is not None
    assert gate([], [leg(track)], []) is clean
    assert _measurement(
        track, APERTURE_WIDTH, _land_pad(LAND_SHAPE, "U1/25"), SEPARATE_APERTURE_PAD
    ).disposition == ("within_own_pad" if clean else "violation")


def test_pad_slits_declines_a_rewrite_across_a_separate_aperture(tmp_path):
    """Both directions: copper laid across the aperture is declined, a clean entry is kept."""
    gate, leg = _aperture_gate(tmp_path)
    on_the_land = [leg(ON_THE_LAND)]
    assert gate([], on_the_land, [])
    assert not gate(on_the_land, [leg(APERTURE_CROSSING)], [])
    assert not gate(on_the_land, [leg(STRADDLING_EDGE)], [])
    assert gate(on_the_land, [leg(CENTRE_ENTRY)], [])
    assert gate([leg(STRADDLING_EDGE)], on_the_land, [])


def test_pad_slits_keys_a_separate_aperture_by_its_lands_net_and_layer(tmp_path):
    gate, leg = _aperture_gate(tmp_path)
    straddle = ((90.0, 98.45), (110.0, 98.45))
    assert not gate([], [leg(straddle)], [])
    assert gate([], [leg(straddle, net_id=7)], [])
    assert gate([], [leg(straddle, on=Layer.B_CU)], [])


def test_pad_slits_judges_a_back_side_aperture_on_its_lands_layer(tmp_path):
    """The loader files a copper-less pad under the top layer: the gate reads the mask side."""
    gate, leg = _aperture_gate(tmp_path, side="B")
    straddle = ((90.0, 98.45), (110.0, 98.45))
    assert not gate([], [leg(straddle)], [])
    assert gate([], [leg(straddle, on=Layer.F_CU)], [])


def test_pad_slits_leaves_an_aperture_that_is_no_single_land_unmodelled(tmp_path):
    """A 3.6 mm aperture overhangs the 3.4 mm land: not exactly one land, as the resolver reads it."""
    gate, _leg = _aperture_gate(tmp_path, aperture_size="3.6 2.98")
    assert gate is None


@pytest.mark.parametrize("side", ["F", "B"])
@pytest.mark.parametrize("extra_layer", ["F.Paste", "B.Paste", "F.Cu", "B.Cu"])
def test_pad_slits_resolves_a_separate_aperture_with_an_overlapping_pad(
    tmp_path, side, extra_layer
):
    gate, leg = _aperture_gate(tmp_path, side=side, extra_layer=extra_layer)
    if extra_layer == f"{side}.Cu":
        # A real, unidentified copper land under the opening makes ownership ambiguous.
        assert gate is None
    else:
        assert gate is not None
        assert not gate([], [leg(APERTURE_CROSSING)], [])
        assert gate([], [leg(CENTRE_ENTRY)], [])


def test_repairer_refuses_a_separate_aperture_before_its_prospective_check(tmp_path, monkeypatch):
    owners = []
    real = mask_copper.clean_own_pad_entry

    def spy(opening, copper, owner_copper, *args, **kwargs):
        owners.append(owner_copper)
        return real(opening, copper, owner_copper, *args, **kwargs)

    monkeypatch.setattr(mask_copper, "clean_own_pad_entry", spy)
    tracks = ((STRADDLING_EDGE, "not_own_pad_entry"), (SHALLOW_ENTRY, "not_same_net"))
    for track, reason in tracks:
        path = _write(tmp_path, _aperture_board(track))
        findings = _error_findings(
            track, APERTURE_WIDTH, _land_pad(LAND_SHAPE, "U1/25"), SEPARATE_APERTURE_PAD
        )
        assert [finding.items for finding in findings] == [[APERTURE, TRACK]]
        result = MaskCopperRepairer(path).repair(
            findings, max_displacement=0.5, dry_run=True, clearance_mm=0.1
        )
        assert result.repaired == 0 and result.actions == []
        assert [left.reason for left in result.unrepaired] == [reason]
    assert owners == []


def test_stitch_entry_lands_skip_a_separate_aperture_footprint(tmp_path):
    path = _write(tmp_path, _aperture_board(SHORT_OF_APERTURE))
    assert _weld_pad_openings(path, frozenset({"U1.25"})) == {}


# --- One terminal written as two pads ----------------------------------------


@pytest.mark.parametrize(
    "track, disposition",
    [
        (SHORT_OF_OPENING, "within_own_pad"),
        (CAP_INTO_OPENING, "within_own_pad"),
        (CROSSING, "violation"),
        (SHALLOW_INNER_ENTRY, "violation"),
    ],
)
def test_checker_judges_a_two_pad_terminal_against_the_whole_land(track, disposition):
    measurement = _measurement(track, TWO_PAD_WIDTH, _land_pad(OUTER_SHAPE, "U1/29"), _inner_pad())
    assert (measurement.opening_uuids, measurement.owner_ref) == ((APERTURE,), "U1/29")
    assert measurement.disposition == disposition


@pytest.mark.parametrize(
    "track, clean",
    [
        (SHORT_OF_OPENING, True),
        (CAP_INTO_OPENING, True),
        (CROSSING, False),
        (SHALLOW_INNER_ENTRY, False),
    ],
)
def test_pad_slits_judges_a_two_pad_terminal_against_the_whole_land(tmp_path, track, clean):
    path = _write(tmp_path, _two_pad_board(track))
    router, net_map = load_pcb_for_routing(
        str(path), force_python=True, validate_drc=False, mark_plane_zones=False
    )
    ((net_name, net),) = net_map.items()
    check = mask_opening_check(router.grid, POLICY.clearance_mm, 0.0)
    segment = Segment(*track[0], *track[1], TWO_PAD_WIDTH, Layer.F_CU, net, net_name)
    assert check([], [segment], []) is clean
    assert _measurement(
        track, TWO_PAD_WIDTH, _land_pad(OUTER_SHAPE, "U1/29"), _inner_pad()
    ).disposition == ("within_own_pad" if clean else "violation")


def test_repairer_and_stitch_entry_lands_carry_the_whole_land(tmp_path):
    path = _write(tmp_path, _two_pad_board(SHORT_OF_OPENING))
    repairer = MaskCopperRepairer(path)._pad_mask_openings[(APERTURE, "F.Cu")]
    weld = _weld_pad_openings(path, frozenset({"U1.29"}))[("U1.29", "F.Cu")]
    for opening in (repairer, weld):
        assert opening.copper.symmetric_difference(OUTER_SHAPE).is_empty
        assert opening.geometry.symmetric_difference(INNER_SHAPE).is_empty


_UUIDLESS_OUTER = (
    '    (pad "29" smd rect (at 0 0) (size 1.3 4.3) (layers "F.Cu") (zone_connect 2)\n'
    '      (net 1 "GND"))'
)
_UUIDLESS_INNER = (
    '    (pad "29" smd rect (at 0 0) (size 1.0 4.0) (layers "F.Cu" "F.Mask") (net 1 "GND"))'
)


@pytest.mark.parametrize("outer_first", [True, False])
def test_weld_lands_survive_uuidless_two_pad_terminals(tmp_path, outer_first):
    """Both pads share number "29" and no uuid: identities must stay distinct."""
    pads = [_UUIDLESS_OUTER, _UUIDLESS_INNER]
    if not outer_first:
        pads.reverse()
    path = _write(tmp_path, _board(SHORT_OF_OPENING, TWO_PAD_WIDTH, "\n".join(pads)))
    weld = _weld_pad_openings(path, frozenset({"U1.29"}))[("U1.29", "F.Cu")]
    assert weld.copper.symmetric_difference(OUTER_SHAPE).is_empty
    assert weld.geometry.symmetric_difference(INNER_SHAPE).is_empty


def test_weld_does_not_borrow_an_unrelated_second_pads_copper(tmp_path):
    """A disjoint, maskless second "29" pad must not replace the masked pad's land."""
    pads = (
        '    (pad "29" smd rect (at 0 0) (size 1.0 4.0) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
        '    (pad "29" smd rect (at 5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "VCC"))'
    )
    path = _write(tmp_path, _board(SHORT_OF_OPENING, TWO_PAD_WIDTH, pads))
    weld = _weld_pad_openings(path, frozenset({"U1.29"}))[("U1.29", "F.Cu")]
    assert weld.geometry.bounds == pytest.approx((99.5, 98.0, 100.5, 102.0))
    assert weld.copper.area > 0.25


def test_pad_slits_judges_a_chamfered_enclosing_land_by_its_own_shape(tmp_path):
    """The chamfered outer land is not clean-entry eligible (checker: violation)."""
    pads = f"""    (pad "29" smd roundrect (at 0 0) (size 1.3 4.3) (roundrect_rratio 0)
      (chamfer_ratio 0.153846) (chamfer top_left) (layers "F.Cu") (net 1 "GND")
      (uuid "{LAND}"))
    (pad "29" smd rect (at 0 0) (size 1.0 4.0) (layers "F.Cu" "F.Mask") (net 1 "GND")
      (uuid "{APERTURE}"))"""
    path = _write(tmp_path, _board(SHORT_OF_OPENING, TWO_PAD_WIDTH, pads))
    router, net_map = load_pcb_for_routing(
        str(path), force_python=True, validate_drc=False, mark_plane_zones=False
    )
    ((net_name, net),) = net_map.items()
    check = mask_opening_check(router.grid, POLICY.clearance_mm, 0.0)
    segment = Segment(
        *SHORT_OF_OPENING[0], *SHORT_OF_OPENING[1], TWO_PAD_WIDTH, Layer.F_CU, net, net_name
    )
    assert check([], [segment], []) is False
