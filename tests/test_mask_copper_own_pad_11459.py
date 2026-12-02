"""A sense tap outside the mask web leaves a straight entry's verdict alone (issue #11459).

The ``within_own_pad`` class reads the outer piece of a straight entry split on
the pad edge through its authored continuation (issue #10645), but only while
the two pieces are the only tracks at each joint. A same-net sense tap forking
from that joint therefore turned the distal piece back into an error, although
the tap adds no copper anywhere the rule measures: its copper is 0.587 mm from
the opening, outside the checked mask band, and the opening and the copper
within its clearance band plot identically with or without it.

The walk now tolerates a fork at an outside joint when the main chain is still
unambiguous -- exactly one collinear forward continuation of the same declared
width -- and every other conductor there lies strictly outside the opening's
checked mask band: ``opening.distance(branch) > outer_limit + u``, where
``outer_limit`` is the policy's warning clearance when it has one and its
clearance otherwise. A branch that reaches the band, a joint with two collinear
forwards, and every #10645 control keep their verdict.

Geometry is the issue's, at the issue's scale: a 2.5 x 3.3 mm ``pad:roundrect``
(ratio 0.10, 1:1 mask opening) at (121.40, 127.50), a 2.00 mm track from the
pad centre to (114.50, 134.40), split at (119.55, 129.35) -- 0.71 mm from the
opening -- and a 0.25 mm sense tap from there to (117.80, 127.60).
"""

import uuid

import pytest
from shapely.geometry import LineString, Point, box

from kicad_tools.validate.mask_copper import (
    MaskCopperPolicy,
    assess_attributed_geometry,
    assessment_results,
)

# Interim JLCPCB values written literally (issue #8842), as in the #10645 suite.
POLICY = MaskCopperPolicy(
    clearance_mm=0.09,
    source="order",
    process="process",
    revision="rev",
    warning_clearance_mm=0.15,
)
NO_WARNING = MaskCopperPolicy(
    clearance_mm=0.09,
    source="order",
    process="process",
    revision="rev",
    warning_clearance_mm=None,
)
PAD = "00000000-0000-0000-0000-000000000001"
CENTRE = (121.40, 127.50)
FORK = (119.55, 129.35)
FAR = (114.50, 134.40)
TAP_END = (117.80, 127.60)
WIDTH = 2.00

#: The split entry: ``t0`` proximal (pad centre to the fork), ``t1`` distal.
ENTRY = ((CENTRE, FORK), (FORK, FAR))
#: The issue's sense tap: 0.25 mm, 0.587 mm from the opening.
SENSE = (FORK, TAP_END, {"width": 0.25})
#: Where the entry's centreline crosses the pad edge.
EDGE = (120.15, 128.75)
#: A horizontal branch end past the pad's top-left corner; its width sets its distance.
OVER = (120.6, 129.35)


def _opening():
    """The pad's copper and 1:1 mask opening: a 2.5 x 3.3 mm roundrect, ratio 0.10."""
    return (
        box(CENTRE[0] - 1.25, CENTRE[1] - 1.65, CENTRE[0] + 1.25, CENTRE[1] + 1.65)
        .buffer(-0.25, join_style="round")
        .buffer(0.25, join_style="round")
    )


def _options(track):
    return track[2] if len(track) > 2 else {}


def _copper(track):
    """A track's copper: a straight segment's, or a via's disc of its size."""
    options = _options(track)
    width = options.get("width", WIDTH)
    if options.get("kind") == "via":
        return Point(track[0]).buffer(width / 2, quad_segs=64)
    return LineString([track[0], track[1]]).buffer(width / 2, quad_segs=64)


def _board(*tracks, max_error=0.0):
    """The pad (one net, ``N1``) and straight tracks on front copper.

    A track is ``(a, b)`` of authored ends, or ``(a, b, options)`` overriding
    ``width`` (default the entry's 2.00 mm), ``side``, ``net`` or ``kind``
    (``"arc"``, or ``"via"``: a disc at ``a`` of ``width`` with ``drill``).
    The tracks are the objects ``t0`` ...
    """
    from shapely.ops import unary_union

    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    pad = _opening()
    objects = {
        PAD: {
            "kind": "pad:roundrect",
            "net": "N1",
            "pad_ref": "U1/1",
            "layers_geometry": {"F.Mask": pad, "F.Cu": pad},
            "margin_mm": {"F.Mask": 0.0},
        }
    }
    coppers = [pad]
    for position, track in enumerate(tracks):
        options = _options(track)
        width = options.get("width", WIDTH)
        copper = _copper(track)
        if options.get("kind") == "via":
            objects[f"t{position}"] = {
                "kind": "via",
                "net": options.get("net", "N1"),
                "layers_geometry": {"F.Cu": copper, "B.Cu": copper},
                "margin_mm": {},
                "width_mm": width,
                "endpoints_mm": None,
                "drill_mm": options.get("drill", width / 2),
            }
        else:
            side = options.get("side", "F")
            objects[f"t{position}"] = {
                "kind": options.get("kind", "segment"),
                "net": options.get("net", "N1"),
                "layers_geometry": {f"{side}.Cu": copper},
                "margin_mm": {},
                "width_mm": width,
                "endpoints_mm": (tuple(track[0]), tuple(track[1])),
            }
            if side != "F":
                continue
        coppers.append(copper)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.6",
        {},
        layers={"F.Mask": pad, "F.Cu": unary_union(coppers)},
    )
    geometry = AttributedMaskGeometry(exported, objects)
    if max_error:
        geometry.provenance["max_error_mm_per_construction"] = max_error
    return geometry


def _at_pad(geometry, policy=POLICY):
    """``(result, {track: measurement})`` for every track measured against the pad."""
    result = assess_attributed_geometry(geometry, policy)
    assert result.coverage == "complete", result.reasons
    return result, {m.conductor_uuid: m for m in result.measurements if m.opening_uuids == (PAD,)}


def _severity(result, conductor):
    found = [
        v.severity
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper" and PAD in v.items and v.items[-1] == conductor
    ]
    return found[0] if found else None


def _errors(geometry, policy=POLICY):
    """The tracks that read as ``mask_to_copper`` errors against the pad."""
    result, measured = _at_pad(geometry, policy)
    return sorted(t for t in measured if _severity(result, t) == "error")


# --- the issue's table -----------------------------------------------------------------


@pytest.mark.parametrize(
    "tracks,distal",
    [
        (((CENTRE, FAR),), "t0"),
        (ENTRY, "t1"),
        ((*ENTRY, SENSE), "t1"),
    ],
    ids=["straight", "split", "tapped"],
)
def test_issue_table_has_no_error_whatever_taps_the_fork(tracks, distal):
    result, measured = _at_pad(_board(*tracks))
    assert _errors(_board(*tracks)) == []
    piece = measured[distal]
    assert piece.disposition == "within_own_pad"
    assert piece.within_own_pad_failed_condition is None
    assert piece.beside_owner_excess_mm2 == pytest.approx(0.0, abs=1e-9)
    assert _severity(result, distal) == "info"
    assert result.passed


def test_tapped_entry_measures_like_the_split_entry():
    """The sense tap changes no measurement on the main chain (the issue)."""
    _, split = _at_pad(_board(*ENTRY))
    _, tapped = _at_pad(_board(*ENTRY, SENSE))
    assert split.keys() == tapped.keys() == {"t0", "t1"}
    for track in split:
        a, b = split[track], tapped[track]
        assert a.disposition == b.disposition == "within_own_pad"
        assert a.exposed_area_mm2 == pytest.approx(b.exposed_area_mm2)
        assert a.beside_owner_excess_mm2 == pytest.approx(b.beside_owner_excess_mm2)
    # The tap itself is outside the checked band: not even a candidate.
    assert _opening().distance(_copper(SENSE)) == pytest.approx(0.587, abs=1e-3)


# --- a branch that reaches the checked band still stops the walk -----------------------


@pytest.mark.parametrize(
    "branch,distance",
    [
        ((FORK, EDGE, {"width": 0.25}), 0.0),
        ((FORK, TAP_END, {"width": 2.0}), 0.0),
        ((FORK, OVER, {"width": 0.30}), 0.05),
        ((FORK, OVER, {"width": 0.20}), 0.10),
        ((FORK, OVER, {"width": 0.16}), 0.12),
        ((FORK, OVER, {"width": 0.10}), 0.15),
    ],
    ids=[
        "aimed-at-pad",
        "wide-tap",
        "danger-band",
        "warning-band-0.10",
        "warning-band-0.12",
        "warning-limit",
    ],
)
def test_branch_reaching_the_checked_band_stops_the_walk(branch, distance):
    """From the danger band up to the warning limit itself: no continuation allowance."""
    assert _opening().distance(_copper(branch)) == pytest.approx(distance, abs=1e-6)
    result, measured = _at_pad(_board(*ENTRY, branch))
    assert measured["t1"].disposition == "violation"
    assert measured["t1"].within_own_pad_failed_condition == 4
    assert _severity(result, "t1") == "error"


def test_via_reaching_the_warning_band_stops_the_walk():
    via = (FORK, FORK, {"kind": "via", "width": 1.2, "drill": 0.6})
    assert _opening().distance(_copper(via)) == pytest.approx(0.112, abs=1e-3)
    assert "t1" in _errors(_board(*ENTRY, via))


@pytest.mark.parametrize(
    "width,blocked",
    [(0.30, True), (0.16, False), (0.10, False)],
    ids=["danger-band", "warning-band", "warning-limit"],
)
def test_without_a_warning_clearance_the_band_is_the_danger_clearance(width, blocked):
    """The reach collapses to ``clearance_mm + u``: only copper within 0.09 mm stops the walk."""
    branch = (FORK, OVER, {"width": width})
    assert ("t1" in _errors(_board(*ENTRY, branch), policy=NO_WARNING)) is blocked


# --- a branch outside the band leaves the entry alone -----------------------------------


@pytest.mark.parametrize(
    "branch",
    [
        SENSE,
        (FORK, (118.0, 129.35), {"width": 0.25}),
        (FORK, TAP_END, {"width": 0.25, "kind": "arc"}),
        (FORK, FORK, {"kind": "via", "width": 0.6, "drill": 0.3}),
    ],
    ids=["sense-tap", "left-tap", "arc", "via"],
)
def test_branch_outside_the_checked_band_keeps_the_entry(branch):
    assert _opening().distance(_copper(branch)) > POLICY.warning_clearance_mm
    assert _errors(_board(*ENTRY, branch)) == []


def test_several_branches_outside_the_band_at_one_joint():
    assert _errors(_board(*ENTRY, SENSE, (FORK, (118.0, 129.35), {"width": 0.25}))) == []


# --- the main chain must still be one unambiguous straight entry -----------------------


def test_two_collinear_forwards_at_the_joint_are_ambiguous():
    assert "t1" in _errors(_board(*ENTRY, (FORK, EDGE), SENSE))


def test_a_forward_piece_of_another_width_is_a_branch_in_the_band():
    assert "t1" in _errors(_board(*ENTRY, (FORK, CENTRE, {"width": 1.0}), SENSE))


def test_pass_through_the_pad_stays_an_error():
    """The chain runs on past the inside end: the fork allowance never excuses it."""
    assert "t1" in _errors(_board(*ENTRY, (CENTRE, (123.3, 125.6)), SENSE))


def test_branch_at_the_pad_edge_joint_still_stops_the_walk():
    """Split again on the pad edge, with a branch there: inside the band, refused."""
    errors = _errors(
        _board((CENTRE, EDGE), (EDGE, FORK), ENTRY[1], (EDGE, (120.15, 130.5), {"width": 0.25}))
    )
    assert "t2" in errors


def test_fork_inside_the_pad_still_stops_the_walk():
    """A branch at a joint inside the pad is in the band by construction: refused."""
    inside = (120.65, 128.25)
    errors = _errors(
        _board(
            (inside, CENTRE), (inside, FORK), ENTRY[1], (inside, (119.0, 128.25), {"width": 0.25})
        )
    )
    assert "t2" in errors


@pytest.mark.parametrize(
    "proximal",
    [
        (),
        ((CENTRE, (119.56, 129.34)),),
        ((FORK, EDGE),),
        ((FORK, (120.5, 127.5)),),
    ],
    ids=["no-proximal", "gap", "edge-stub", "bend"],
)
def test_no_continuous_authored_continuation_means_no_allowance(proximal):
    """Without a physically continuous straight chain into the pad the distal piece is on its own."""
    distal = f"t{len(proximal)}"
    assert distal in _errors(_board(*proximal, ENTRY[1], SENSE))


def test_different_net_distal_segment_stays_an_error():
    assert "t1" in _errors(_board(ENTRY[0], (FORK, FAR, {"net": "N2"}), SENSE))


def test_different_net_proximal_continuation_stays_an_error():
    assert "t1" in _errors(_board((CENTRE, FORK, {"net": "N2"}), ENTRY[1], SENSE))


# --- end to end: the issue's command on a plotted board ---------------------------------

_BODY = """(net 1 "N")
      (footprint "P" (layer "F.Cu") (at 121.4 127.5)
       (pad "1" smd roundrect (at 0 0) (size 2.5 3.3) (roundrect_rratio .1)
        (layers "F.Cu" "F.Mask") (net 1 "N")))
"""
_SEGMENT = """(segment (start {0} {1}) (end {2} {3}) (width {4}) (layer "F.Cu") (net 1)
       (uuid "{5}"))
"""


def _pcb(path, *segments):
    """The issue's pad (net ``N``) and segments, each an ``(a, b, width)``."""
    from tests.test_mask_export_geometry import _board

    body = _BODY
    for position, (a, b, width) in enumerate(segments):
        body += _SEGMENT.format(a[0], a[1], b[0], b[1], width, uuid.UUID(int=0x100 + position))
    return _board(path, body)


@pytest.fixture
def kicad_cli():
    """The default ``--mfr`` request plots with KiCad; skip without a ``kicad-cli`` at all."""
    from kicad_tools.cli.runner import find_kicad_cli

    if find_kicad_cli() is None:
        pytest.skip("kicad-cli is required to plot the board")


#: Environment refusals, not verdicts: this host's KiCad is not a qualified
#: plot profile, or no interpreter with pcbnew was found. CI's pinned image is
#: where the plot is meaningful (``KCT_KICAD_DOCKER=1`` routes there elsewhere).
_ENVIRONMENT_REFUSALS = (
    "Native object attribution requires a qualified KiCad plot profile",
    "Native per-object geometry unavailable",
)


def _check(path):
    """Run the issue's command; ``(exit code, parsed JSON report)``."""
    import json

    from kicad_tools.cli.check_cmd import main

    report = path.with_suffix(".json")
    code = main(
        [
            str(path),
            "--mfr",
            "jlcpcb-tier1",
            "--copper",
            "outer=2,inner=0.5",
            "--drc-only",
            "--only",
            "mask_to_copper",
            "--format",
            "json",
            "--output",
            str(report),
        ]
    )
    return code, json.loads(report.read_text())


@pytest.mark.parametrize(
    "segments,clean",
    [
        ([(CENTRE, FAR, 2.0)], True),
        ([(CENTRE, FORK, 2.0), (FORK, FAR, 2.0)], True),
        ([(CENTRE, FORK, 2.0), (FORK, FAR, 2.0), (FORK, TAP_END, 0.25)], True),
        ([(CENTRE, FORK, 2.0), (FORK, FAR, 2.0), (FORK, OVER, 0.30)], False),
        ([(CENTRE, FORK, 2.0), (FORK, FAR, 2.0), (FORK, TAP_END, 0.25), (FORK, OVER, 0.16)], False),
        ([(FORK, FAR, 2.0), (FORK, TAP_END, 0.25)], False),
        ([(CENTRE, FORK, 2.0), (FORK, FAR, 2.0), (FORK, TAP_END, 0.25), (FORK, EDGE, 2.0)], False),
    ],
    ids=[
        "straight",
        "split",
        "tapped",
        "branch-in-danger-band",
        "branch-in-warning-band",
        "unconnected",
        "two-collinear-forwards",
    ],
)
def test_cli_issue_command_on_plotted_boards(tmp_path, kicad_cli, segments, clean):
    """The issue's command, on real boards through KiCad's plot, with no waiver."""
    path = _pcb(tmp_path / "board.kicad_pcb", *segments)
    code, data = _check(path)
    (assessment,) = data["mask_copper_assessments"]
    for reason in assessment["reasons"]:
        if reason.startswith(_ENVIRONMENT_REFUSALS):
            pytest.skip(reason)
    assert assessment["coverage"] == "complete", assessment["reasons"]
    errors = [
        v
        for v in data["violations"]
        if v["rule_id"] == "mask_to_copper" and v["severity"] == "error"
    ]
    assert bool(errors) is not clean, data["violations"]
    assert code == (0 if clean else 2)
