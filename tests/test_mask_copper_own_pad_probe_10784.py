"""``clean_own_pad_entry`` against a separate mask aperture over a numbered land.

Issue #10784 probe.  ``mask_to_copper`` resolves the copper its own-land
classes judge against: a mask-only aperture resolves to the one numbered land
of the same footprint that contains it (``_separate_mask_land``, issue #10323).
The prospective helper ``clean_own_pad_entry`` applies no such resolution --
every caller hands it one pad's own copper -- so the two can disagree about the
geometry the checker classes ``within_own_pad``.  This module measures whether
that disagreement is reachable for the #10323 shape, the HTSSOP-24-1EP
``_Mask2.4x2.98mm`` idiom: a numbered ``F.Cu``-only land under an unnumbered
``F.Mask``-only aperture, both centred at (100, 100).

Measured, first on the native pipeline (pinned ``kicad/kicad`` image, KiCad
10.0.6); the same dispositions reproduce below from the source-side standard
pad model, so the module needs no kicad-cli:

* A track ending on the land 0.05 mm short of the aperture, its end cap poking
  into it, reads ``within_own_pad`` because the authored end is inside the
  *land*.  Handed the aperture's own polygon -- what ``repair_mask_copper``
  would supply -- the helper refuses it; handed the resolved land it agrees.
* No caller reaches that call for this shape.  ``pad_slits`` models neither
  the netless aperture nor the maskless land, so ``mask_opening_check`` has no
  opening to judge.  Every ``repair_mask_copper`` path to the helper refuses
  on the aperture's empty net (``not_same_net``) or classifies the finding as
  a pass-through first, and the checker raises no finding for the divergent
  geometry itself.

A two-pad terminal (issue #10758, ``_compound_land_copper``) is a different
shape and is not probed here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import LineString, box
from shapely.ops import unary_union

from kicad_tools.drc.repair_mask_copper import MaskCopperRepairer
from kicad_tools.drc.violation import DRCViolation, Location, Severity, ViolationType
from kicad_tools.router.io import load_pcb_for_routing
from kicad_tools.router.optimizer.pad_slits import mask_opening_check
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

#: U1/25, the 3.4 x 7.8 mm land the aperture sits on.
LAND_SHAPE = box(98.3, 96.1, 101.7, 103.9)
#: Its 2.4 x 2.98 mm mask aperture, wholly inside the land.
APERTURE_SHAPE = box(98.8, 98.51, 101.2, 101.49)

#: Ends inside the land 0.05 mm short of the aperture; the end cap pokes in.
SHORT_OF_APERTURE = ((90.0, 100.0), (98.75, 100.0))
#: Runs along the aperture's bottom edge with both ends outside it.
STRADDLING_EDGE = ((90.0, 98.45), (110.0, 98.45))
#: Crosses the aperture's bottom edge about 58 degrees off its normal, ending inside.
SHALLOW_ENTRY = ((94.0, 95.0), (100.5, 99.0))

TRACK_WIDTH = 0.2


def _board(track) -> str:
    (x1, y1), (x2, y2) = track
    return f"""(kicad_pcb (version 20241229) (generator "probe") (generator_version "8.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (38 "B.Mask" user) (39 "F.Mask" user)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "GND")
  (footprint "Package_SO:EP" (layer "F.Cu") (at 100 100) (uuid "{FOOTPRINT}")
    (property "Reference" "U1" (at 0 -6 0) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15)))
      (uuid "10000000-0000-0000-0000-0000000000a1"))
    (pad "25" smd rect (at 0 0) (size 3.4 7.8) (layers "F.Cu") (zone_connect 2)
      (net 1 "GND") (uuid "{LAND}"))
    (pad "" smd rect (at 0 0) (size 2.4 2.98) (layers "F.Mask") (uuid "{APERTURE}"))
  )
  (segment (start {x1} {y1}) (end {x2} {y2}) (width {TRACK_WIDTH}) (layer "F.Cu") (net 1)
    (uuid "{TRACK}"))
  (gr_rect (start 90 85) (end 110 115) (stroke (width 0.1) (type default)) (fill none)
    (layer "Edge.Cuts") (uuid "10000000-0000-0000-0000-0000000000e1"))
)
"""


def _write(tmp_path: Path, track) -> Path:
    path = tmp_path / "probe.kicad_pcb"
    path.write_text(_board(track))
    return path


def _copper(track):
    """The track's copper as the checker reads it: a capsule around the centreline."""
    return LineString(track).buffer(TRACK_WIDTH / 2, quad_segs=64)


def _assess(track):
    """The checker's assessment of ``track`` on the same geometry as the board."""
    copper = _copper(track)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.6",
        {},
        layers={"F.Mask": APERTURE_SHAPE, "F.Cu": unary_union([LAND_SHAPE, copper])},
    )
    geometry = AttributedMaskGeometry(
        exported,
        {
            LAND: {
                "kind": "pad:rect",
                "net": "GND",
                "pad_ref": "U1/25",
                "parent_uuid": FOOTPRINT,
                "layers_geometry": {"F.Cu": LAND_SHAPE},
                "margin_mm": {},
            },
            APERTURE: {
                "kind": "pad:rect",
                "net": "",
                "pad_ref": None,
                "parent_uuid": FOOTPRINT,
                "layers": ["F.Mask"],
                "layers_geometry": {"F.Mask": APERTURE_SHAPE},
                "margin_mm": {"F.Mask": 0.0},
            },
            TRACK: {
                "kind": "segment",
                "net": "GND",
                "pad_ref": None,
                "parent_uuid": "",
                "layers_geometry": {"F.Cu": copper},
                "margin_mm": {},
                "width_mm": TRACK_WIDTH,
                "endpoints_mm": tuple(track),
            },
        },
        provenance={"max_error_mm_per_construction": 0.005},
    )
    return assess_attributed_geometry(geometry, POLICY, ())


def _track_measurement(track):
    result = _assess(track)
    assert result.coverage == "complete", result.reasons
    found = [m for m in result.measurements if m.conductor_uuid == TRACK]
    assert len(found) == 1
    return found[0]


def _error_findings(track) -> list[DRCViolation]:
    """The checker's error findings as ``fix-drc`` hands them to the repairer."""
    findings = []
    for found in assessment_results(_assess(track)).violations:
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
            )
        )
    return findings


@pytest.mark.parametrize(
    "track, disposition, failed_condition",
    [
        (SHORT_OF_APERTURE, "within_own_pad", None),
        (STRADDLING_EDGE, "violation", 4),
        (SHALLOW_ENTRY, "violation", 4),
    ],
)
def test_checker_judges_the_track_against_the_resolved_land(track, disposition, failed_condition):
    measurement = _track_measurement(track)
    assert (measurement.opening_uuids, measurement.owner_ref) == ((APERTURE,), "U1/25")
    assert measurement.disposition == disposition
    assert measurement.within_own_pad_failed_condition == failed_condition


def test_predictor_refuses_the_short_entry_unless_handed_the_land(tmp_path):
    path = _write(tmp_path, SHORT_OF_APERTURE)
    repairer = MaskCopperRepairer(path)
    aperture = repairer._pad_mask_openings[(APERTURE, "F.Cu")]
    pads = repairer._openings()
    copper = _copper(SHORT_OF_APERTURE)

    def predicts(owner_copper) -> bool:
        return clean_own_pad_entry(
            aperture.geometry,
            copper,
            owner_copper,
            "pad:rect",
            TRACK_WIDTH,
            SHORT_OF_APERTURE,
            clearance_mm=POLICY.clearance_mm,
            uncertainty_mm=0.0101,
            margin_mm=aperture.margin_mm,
        )

    assert pads[APERTURE][3] == "" and aperture.copper.symmetric_difference(APERTURE_SHAPE).is_empty
    assert predicts(pads[APERTURE][0]) is False
    assert predicts(pads[LAND][0]) is True
    assert _track_measurement(SHORT_OF_APERTURE).disposition == "within_own_pad"
    assert _error_findings(SHORT_OF_APERTURE) == []


def test_pad_slits_models_neither_the_aperture_nor_its_maskless_land(tmp_path):
    path = _write(tmp_path, STRADDLING_EDGE)
    router, _ = load_pcb_for_routing(
        str(path), force_python=True, validate_drc=False, mark_plane_zones=False
    )
    aperture, land = sorted(router.grid.pads, key=lambda pad: pad.pin)
    assert (land.ref, land.pin, land.net_name, land.authored_layers) == (
        "U1",
        "25",
        "GND",
        ("F.Cu",),
    )
    assert (aperture.ref, aperture.pin, aperture.net_name, aperture.authored_layers) == (
        "U1",
        "",
        "",
        ("F.Mask",),
    )
    assert mask_opening_check(router.grid, POLICY.clearance_mm, 0.0) is None


def test_repairer_refuses_a_separate_aperture_before_its_prospective_check(tmp_path, monkeypatch):
    owners = []
    real = mask_copper.clean_own_pad_entry

    def spy(opening, copper, owner_copper, *args, **kwargs):
        owners.append(owner_copper)
        return real(opening, copper, owner_copper, *args, **kwargs)

    monkeypatch.setattr(mask_copper, "clean_own_pad_entry", spy)
    for track, reason in ((STRADDLING_EDGE, "not_own_pad_entry"), (SHALLOW_ENTRY, "not_same_net")):
        path = _write(tmp_path, track)
        findings = _error_findings(track)
        assert [finding.items for finding in findings] == [[APERTURE, TRACK]]
        result = MaskCopperRepairer(path).repair(
            findings, max_displacement=0.5, dry_run=True, clearance_mm=0.1
        )
        assert result.repaired == 0 and result.actions == []
        assert [left.reason for left in result.unrepaired] == [reason]
    assert owners == []


def test_stitch_entry_lands_skip_a_separate_aperture_footprint(tmp_path):
    from kicad_tools.router.oracle_completion import _weld_pad_openings

    path = _write(tmp_path, SHORT_OF_APERTURE)
    assert _weld_pad_openings(path, frozenset({"U1.25"})) == {}
