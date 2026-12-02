"""A through-hole pad's drill offset moves the copper, not the hole (Issue #11441).

``(drill D (offset X Y))`` separates a pad's drilled hole from its copper: the
hole stays at the pad anchor and the copper lands at the anchor plus the offset
rotated through the pad's ABSOLUTE angle.  That is the convention
``tests/test_fix_vias.py::test_hole_floor_drill_offset_displaces_copper_not_the_hole``
pins against the KiCad 10 image, and the one ``_pad_polygon`` applies
(#11437).  The shared clearance kernel's ``KPad`` did not: ``make_pad`` built
the copper core around ``cx``/``cy`` -- the anchor, where the hole is -- so
``kct check`` measured an offset pad's copper where the hole sits and passed a
board whose real copper gap is a fraction of the requirement.

Probe method (2026-12-02, ``kicad/kicad:10.0`` image at the CI-pinned digest,
kicad-cli 10.0.6, ``KCT_KICAD_DOCKER=1``): the issue's repro -- two 2.0 mm
circular through-hole pads with 0.6 mm drills at (10, 10) and (13, 10), netclass
clearance 0.5 mm, pad 1 carrying ``(offset 0.9 0)`` -- reports ``actual
0.1000 mm`` and fails; with no offset it is clean.  The pad was then turned
through 45/90/180/270 degrees and read again: every ``actual`` equals the
closed-form gap to a copper centre at ``anchor + (0.9 cos(-a), 0.9 sin(-a))``
to 4 decimals, and the 45-degree board with the neighbour moved to (13, 9)
reads 0.3914 mm -- the wrong rotation sign would leave it 0.875 mm clear.
``PROBED`` below is that table.

The rule-level tests run everywhere and pin ``kct check``'s verdicts on those
boards.  The black-box tests additionally re-run ``kicad-cli pcb drc`` on the
same boards -- the pinned 10.0.6 binary is *required* (a missing or
wrong-version one fails the test; CI installs it natively, ``KCT_KICAD_DOCKER=1``
routes it through the image) -- and fail if the two engines disagree.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_tools.router import clearance_kernel as ck
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.clearance_shapes import pad_center, pad_shape
from kicad_tools.validate.rules.base import DRC_TOLERANCE
from kicad_tools.validate.rules.clearance import ClearanceRule, CopperElement
from kicad_tools.validate.rules.edge import EdgeClearanceRule
from kicad_tools.validate.spatial import candidate_pairs

MIN_CLEARANCE = 0.5
PAD_SIZE = 2.0
DRILL = 0.6
OFFSET = 0.9

_C45 = OFFSET / math.sqrt(2.0)

#: ``(pad angle, neighbour anchor, copper centre, expected gap, violating)``.
#: The copper centres are hand-derived from the KiCad-pinned convention and the
#: gaps follow from two unit-radius discs; every row is a kicad-cli 10.0.6
#: reading (see the module docstring).
PROBED = [
    pytest.param(0, (13.0, 10.0), (10.9, 10.0), 0.1, True, id="0deg-toward-neighbour"),
    pytest.param(45, (13.0, 10.0), (10.0 + _C45, 10.0 - _C45), 0.4478, True, id="45deg"),
    pytest.param(45, (13.0, 9.0), (10.0 + _C45, 10.0 - _C45), 0.3914, True, id="45deg-asymmetric"),
    pytest.param(90, (13.0, 10.0), (10.0, 9.1), 1.1321, False, id="90deg"),
    pytest.param(180, (13.0, 10.0), (9.1, 10.0), 1.9, False, id="180deg"),
    pytest.param(270, (13.0, 10.0), (10.0, 10.9), 1.1321, False, id="270deg"),
]

_PROJECT = {
    "meta": {"filename": "probe.kicad_pro", "version": 3},
    "net_settings": {
        "meta": {"version": 4},
        "classes": [
            {
                "name": "Default",
                "clearance": MIN_CLEARANCE,
                "track_width": 0.2,
                "via_diameter": 0.6,
                "via_drill": 0.3,
                "microvia_diameter": 0.3,
                "microvia_drill": 0.1,
                "diff_pair_width": 0.2,
                "diff_pair_gap": 0.25,
                "diff_pair_via_gap": 0.25,
                "wire_width": 6,
                "bus_width": 12,
                "line_style": 0,
                "schematic_color": "rgba(0, 0, 0, 0.000)",
                "pcb_color": "rgba(0, 0, 0, 0.000)",
                "priority": 2147483647,
            }
        ],
        "netclass_assignments": None,
        "netclass_patterns": [],
    },
    "board": {
        "design_settings": {
            "rules": {
                "min_clearance": MIN_CLEARANCE,
                "min_track_width": 0.2,
                "min_copper_edge_clearance": 0.5,
                "min_hole_to_hole": 0.25,
            },
        },
    },
}

_OUTLINE = (
    "\t(gr_rect (start 0 0) (end 30 30) (stroke (width 0.05) (type solid))\n"
    '\t\t(layer "Edge.Cuts") (fill none))\n'
)

_HEADER = (
    '(kicad_pcb (version 20241229) (generator "probe_11441")\n'
    "\t(general (thickness 1.6))\n"
    '\t(paper "A4")\n'
    '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
    '\t(net 0 "") (net 1 "N1") (net 2 "N2")\n' + _OUTLINE
)


def _drill(offset: tuple[float, float] | None) -> str:
    """``(drill D)`` or ``(drill D (offset X Y))``; ``None`` writes no offset token."""
    if offset is None:
        return f"(drill {DRILL:g})"
    return f"(drill {DRILL:g} (offset {offset[0]:g} {offset[1]:g}))"


def _footprint(ref: str, net: int, at: tuple[float, float], pad_sexp: str) -> str:
    return (
        f'\t(footprint "probe:{ref}" (layer "F.Cu") (at {at[0]:g} {at[1]:g})\n'
        "\t\t(attr through_hole exclude_from_pos_files exclude_from_bom allow_missing_courtyard)\n"
        f'\t\t(property "Reference" "{ref}" (at 0 -2) (layer "F.SilkS"))\n'
        f"\t\t{pad_sexp}\n"
        "\t)\n"
    )


def _circle_pad(angle: float, offset: tuple[float, float] | None, net: int) -> str:
    return (
        f'\t(pad "1" thru_hole circle (at 0 0 {angle:g}) (size {PAD_SIZE:g} {PAD_SIZE:g}) '
        f'{_drill(offset)} (layers "*.Cu") (net {net} "N{net}"))'
    )


def offset_pad_board(
    angle: float = 0.0,
    offset: tuple[float, float] | None = (OFFSET, 0.0),
    neighbour: tuple[float, float] = (13.0, 10.0),
) -> str:
    """The repro: one offset pad at (10, 10) facing a plain pad at ``neighbour``."""
    return (
        _HEADER
        + _footprint("A1", 1, (10.0, 10.0), _circle_pad(angle, offset, 1))
        + _footprint("B1", 2, neighbour, _circle_pad(0.0, None, 2))
        + ")\n"
    )


class _Rules:
    """Minimal rule source: one general clearance floor, nothing else."""

    min_clearance_mm = MIN_CLEARANCE
    min_smd_pad_clearance_mm = None
    min_pth_hole_to_track_mm = None
    min_inner_pth_hole_to_copper_mm = None


class _EdgeRules:
    """Minimal rule source for the edge rule's pad branches."""

    min_copper_to_edge_mm = 0.5
    min_hole_to_edge_mm = 0.5


def _clearance_violations(board: str):
    results = ClearanceRule().check(PCB(parse_string(board)), _Rules())
    return [v for v in results.violations if v.rule_id.startswith("clearance")]


def _offset_pads(board: str):
    pcb = PCB(parse_string(board))
    fp_a, fp_b = pcb.footprints[:2]
    return (fp_a.pads[0], fp_a), (fp_b.pads[0], fp_b)


# ---------------------------------------------------------------------------
# The kernel model: copper displaced, hole at the anchor
# ---------------------------------------------------------------------------


def test_pad_shape_displaces_the_copper_and_keeps_the_hole_at_the_anchor() -> None:
    """The issue's repro at the kernel: copper gap 0.1 mm, hole gap 2.4 mm."""
    (pad_a, fp_a), (pad_b, fp_b) = _offset_pads(offset_pad_board())
    a = pad_shape(pad_a, fp_a)
    b = pad_shape(pad_b, fp_b)

    assert ck.copper_gap(a, b) == pytest.approx(0.1, abs=1e-9)
    assert (a.cx, a.cy) == pad_center(pad_a, fp_a) == (10.0, 10.0)
    assert ck.hole_gap(a, b) == pytest.approx(3.0 - DRILL / 2.0 - DRILL / 2.0, abs=1e-9)


def test_incomplete_drill_offset_keeps_clearance_and_edge_violations() -> None:
    # A missing Y parses as NaN. Both checks should measure from the anchor.
    board = (
        _HEADER
        + _footprint("A1", 1, (1.2, 10.0), _circle_pad(0.0, None, 1))
        + _footprint("B1", 2, (3.4, 10.0), _circle_pad(0.0, None, 2))
        + ")\n"
    )
    drill = _drill(None)
    malformed = board.replace(drill, drill[:-1] + " (offset 0.9))", 1)
    (pad, _), _ = _offset_pads(malformed)
    assert math.isnan(pad.drill_offset[1])
    assert _clearance_violations(malformed)[0].actual_value == pytest.approx(0.2)
    edge = EdgeClearanceRule().check(PCB(parse_string(malformed)), _EdgeRules())
    assert [v.actual_value for v in edge.violations if v.rule_id == "edge_clearance_pad_hole"] == [
        pytest.approx(0.2)
    ]


def test_kernel_shape_is_the_displaced_copper() -> None:
    """``CopperElement.kernel_shape()`` -- what ``ClearanceRule`` and
    ``redundant_copper`` both consume -- carries the displaced core with the
    hole still at the anchor."""
    (pad_a, fp_a), _ = _offset_pads(offset_pad_board())
    shape = CopperElement.from_pad(pad_a, fp_a).kernel_shape()

    assert isinstance(shape, ck.KPad)
    assert shape.core == (pytest.approx((10.9, 10.0), abs=1e-9),)
    assert (shape.cx, shape.cy) == (10.0, 10.0)
    assert shape.drill == pytest.approx(DRILL)


@pytest.mark.parametrize(("angle", "neighbour", "copper_centre", "gap", "violating"), PROBED)
def test_copper_centre_follows_the_pad_angle(
    angle: float,
    neighbour: tuple[float, float],
    copper_centre: tuple[float, float],
    gap: float,
    violating: bool,
) -> None:
    """Every probed angle: the kernel's copper centre and gap are the closed
    form, so an ignored offset, an unrotated one or the wrong rotation sign
    each fails a row."""
    (pad_a, fp_a), (pad_b, fp_b) = _offset_pads(offset_pad_board(angle, neighbour=neighbour))
    a = pad_shape(pad_a, fp_a)
    b = pad_shape(pad_b, fp_b)

    assert a.core == (pytest.approx(copper_centre, abs=1e-9),)
    assert (a.cx, a.cy) == (10.0, 10.0)
    assert ck.copper_gap(a, b) == pytest.approx(gap, abs=5e-5)
    assert (ck.copper_gap(a, b) < MIN_CLEARANCE) is violating


def test_hole_queries_still_measure_the_hole_at_the_anchor() -> None:
    """Every ``hole_gap`` partner kind reads the drilled pad's hole at ``cx``/``cy``,
    so the offset leaves each reading untouched while the copper moves."""
    base = {"shape": "circle", "w": PAD_SIZE, "h": PAD_SIZE, "cx": 10.0, "cy": 10.0, "drill": DRILL}
    plain = ck.make_pad(**base)
    shifted = ck.make_pad(**base, offset_x=OFFSET)

    ring = ((8.0, 12.0), (14.0, 12.0), (14.0, 14.0), (8.0, 14.0), (8.0, 12.0))
    partners = [
        ck.KVia(10.0, 13.0, 0.8, 0.4),
        ck.KVia(10.0, 12.0, 0.8, 0.0),
        ck.KSegment(10.0, 12.0, 14.0, 12.0, 0.2),
        ck.KEdge(((4.0, 4.0), (4.0, 20.0))),
        ck.KZonePoly((ring,)),
        ck.make_pad("rect", 1.0, 1.0, cx=10.0, cy=13.0),
    ]
    for other in partners:
        expected = ck.hole_gap(plain, other)
        assert ck.hole_gap(shifted, other) == pytest.approx(expected, abs=1e-12)
        assert ck.hole_gap(other, shifted) == pytest.approx(expected, abs=1e-12)

    probe = ck.KVia(10.9, 10.0, 0.0, 0.0)
    assert ck.copper_gap(shifted, probe) == pytest.approx(-1.0)
    assert ck.hole_gap(shifted, probe) == pytest.approx(OFFSET - DRILL / 2.0)


def test_zero_offset_builds_the_identical_pad() -> None:
    """The offset parameters default to zero and change nothing when left there."""
    for shape_kw in ("circle", "rect", "oval", "roundrect", "trapezoid"):
        for rotation in (0.0, 45.0, 137.5):
            plain = ck.make_pad(shape_kw, 1.4, 0.8, 0.25, rotation, 3.0, -4.0, 1, 0.3)
            explicit = ck.make_pad(shape_kw, 1.4, 0.8, 0.25, rotation, 3.0, -4.0, 1, 0.3, 0.0, 0.0)
            assert explicit == plain
            assert explicit.offset_x == explicit.offset_y == 0.0


def test_smd_np_thru_hole_and_slot_pads() -> None:
    """Edge cases: an SMD pad has no offset to apply; an ``np_thru_hole`` pad
    and an oval-slot pad displace their copper exactly like a round THT pad,
    and the slot keeps its undrilled ``KPad.drill`` of 0."""
    board = _HEADER + (
        '\t(footprint "probe:E" (layer "F.Cu") (at 10 10)\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "N1"))\n'
        '\t\t(pad "2" np_thru_hole circle (at 0 0) (size 1 1) (drill 0.5 (offset 0.9 0)) (layers "*.Cu"))\n'
        '\t\t(pad "3" thru_hole oval (at 0 0 90) (size 2 1.2) (drill oval 0.6 1.0 (offset 0.9 0)) (layers "*.Cu") (net 1 "N1"))\n'
        "\t)\n)\n"
    )
    fp = PCB(parse_string(board)).footprints[0]
    smd, npth, slot = (pad_shape(p, fp) for p in fp.pads)

    assert (smd.core[0], smd.core[2]) == (
        pytest.approx((9.5, 9.5), abs=1e-9),
        pytest.approx((10.5, 10.5), abs=1e-9),
    )
    assert (npth.cx, npth.cy) == (10.0, 10.0)
    assert npth.core == (pytest.approx((10.9, 10.0), abs=1e-9),)
    assert (slot.drill, slot.cx, slot.cy) == (0.0, 10.0, 10.0)
    assert slot.corner_radius == pytest.approx(0.6)
    assert [round(x, 9) for x, _ in slot.core] == [10.0, 10.0]
    assert [round(y, 9) for _, y in slot.core] == [9.5, 8.7]


# ---------------------------------------------------------------------------
# kct check: the verdict, the broad phase and the edge rule
# ---------------------------------------------------------------------------


def test_clearance_rule_flags_the_issue_repro() -> None:
    """``kct check``'s clearance verdict is the displaced copper's 0.1 mm gap;
    the same board without the offset is clean."""
    found = _clearance_violations(offset_pad_board())
    assert found, "the 0.1 mm copper gap must be a clearance violation"
    assert all(v.actual_value == pytest.approx(0.1, abs=1e-6) for v in found)
    assert all(v.required_value == pytest.approx(MIN_CLEARANCE) for v in found)
    assert _clearance_violations(offset_pad_board(offset=None)) == []


@pytest.mark.parametrize(("angle", "neighbour", "copper_centre", "gap", "violating"), PROBED)
def test_clearance_rule_verdict_matches_the_pinned_probe(
    angle: float,
    neighbour: tuple[float, float],
    copper_centre: tuple[float, float],
    gap: float,
    violating: bool,
) -> None:
    """``ClearanceRule`` reproduces the kicad-cli verdict and ``actual`` on
    every probed board."""
    found = _clearance_violations(offset_pad_board(angle, neighbour=neighbour))
    assert bool(found) is violating
    if violating:
        assert all(v.actual_value == pytest.approx(gap, abs=5e-5) for v in found)


def test_bounds_enclose_the_displaced_copper() -> None:
    """The broad phase gates on ``bounds()``, which must enclose every shape the
    exact predicate measures: here the displaced copper, 0.9 mm past the
    anchor-centred box, so the 0.1 mm pair survives ``candidate_pairs``."""
    (pad_a, fp_a), (pad_b, fp_b) = _offset_pads(offset_pad_board())
    elem_a = CopperElement.from_pad(pad_a, fp_a)
    elem_b = CopperElement.from_pad(pad_b, fp_b)
    kernel = elem_a.kernel_shape()
    assert isinstance(kernel, ck.KPad)
    r = kernel.corner_radius
    core_minx = min(x for x, _ in kernel.core) - r
    core_maxx = max(x for x, _ in kernel.core) + r

    minx, _, maxx, _ = elem_a.bounds()
    assert minx <= core_minx + 1e-9
    assert maxx >= core_maxx - 1e-9
    assert maxx >= 11.9 - 1e-9
    pairs = set(candidate_pairs([elem_a.bounds(), elem_b.bounds()], MIN_CLEARANCE + DRC_TOLERANCE))
    assert (0, 1) in pairs


def test_edge_clearance_measures_the_displaced_copper() -> None:
    """Copper-to-edge reads the displaced copper: an offset toward the board
    edge pulls the pad across it, the same offset away from the edge is clear,
    and the undisplaced pad is clear either way (0.6 mm against a 0.5 mm floor)."""

    def edge_board(offset: tuple[float, float] | None) -> str:
        return _HEADER + _footprint("P1", 1, (1.6, 10.0), _circle_pad(0.0, offset, 1)) + ")\n"

    def violations(offset: tuple[float, float] | None):
        results = EdgeClearanceRule().check(PCB(parse_string(edge_board(offset))), _EdgeRules())
        return [v for v in results.violations if v.rule_id.startswith("edge_clearance")]

    toward = violations((-OFFSET, 0.0))
    assert [v.rule_id for v in toward] == ["edge_clearance_pad_hole"]
    assert toward[0].actual_value == pytest.approx(-0.3, abs=1e-6)
    assert violations((OFFSET, 0.0)) == []
    assert violations(None) == []


def _shaped_pad(shape: str, size: tuple[float, float], angle: float, offset, net: int) -> str:
    extra = " (roundrect_rratio 0.25)" if shape == "roundrect" else ""
    return (
        f'\t(pad "1" thru_hole {shape} (at 0 0 {angle:g}) (size {size[0]:g} {size[1]:g}) '
        f'{_drill(offset)}{extra} (layers "*.Cu") (net {net} "N{net}"))'
    )


@pytest.mark.parametrize(
    ("shape", "size", "offset", "neighbour"),
    [
        ("oval", (8.0, 4.0), (1.0, 0.0), (16.4954, 9.8528)),
        ("roundrect", (10.0, 6.0), (1.5, 0.0), (18.0666, 11.2529)),
    ],
)
def test_rotated_offset_pad_bounds_enclose_the_kernel_copper(
    shape, size, offset, neighbour
) -> None:
    """A tessellated polygon is inscribed in the pad, so its box can fall short of
    the displaced copper and drop the pair before the exact distance check
    (Issue #11441 review): bounds must enclose core plus corner radius."""
    board = (
        _HEADER
        + _footprint("A1", 1, (10.0, 10.0), _shaped_pad(shape, size, 2.8125, offset, 1))
        + _footprint("B1", 2, neighbour, _circle_pad(0.0, None, 2).replace("1.0", "2.0"))
        + ")\n"
    )
    (pad_a, fp_a), (pad_b, fp_b) = _offset_pads(board)
    elem_a = CopperElement.from_pad(pad_a, fp_a)
    kernel = elem_a.kernel_shape()
    assert isinstance(kernel, ck.KPad)
    r = kernel.corner_radius
    minx, miny, maxx, maxy = elem_a.bounds()
    assert minx <= min(x for x, _ in kernel.core) - r + 1e-9
    assert maxx >= max(x for x, _ in kernel.core) + r - 1e-9
    assert miny <= min(y for _, y in kernel.core) - r + 1e-9
    assert maxy >= max(y for _, y in kernel.core) + r - 1e-9


def test_filled_cutout_contains_the_displaced_copper_not_the_anchor() -> None:
    """The hole anchor sits outside a filled Edge.Cuts rectangle but the displaced
    copper lies wholly inside it: containment must use the copper centre."""
    cutout = (
        "\t(gr_rect (start 10 5) (end 25 20) (stroke (width 0.05) (type solid))\n"
        '\t\t(layer "Edge.Cuts") (fill yes))\n'
    )
    board = (
        _HEADER + cutout + _footprint("P1", 1, (9.0, 10.0), _circle_pad(0.0, (3.0, 0.0), 1)) + ")\n"
    )
    results = EdgeClearanceRule().check(PCB(parse_string(board)), _EdgeRules())
    hits = [v for v in results.violations if v.rule_id.startswith("edge_clearance")]
    assert hits, "copper inside a filled cut-out must violate"
    assert any(v.actual_value == pytest.approx(0.0, abs=1e-6) for v in hits)


def test_cli_check_only_clearance_flags_the_repro(tmp_path: Path, capsys) -> None:
    """End to end: ``kct check --only clearance --drc-only`` exits non-zero on the
    repro and clean on the control, with the displaced copper's gap as
    ``actual_value``.  ``--drc-only`` keeps the exit code to the DRC verdict: a
    board with no schematic beside it otherwise exits non-zero because the LVS
    hard gate was not run, which has nothing to do with clearance."""
    from kicad_tools.cli.check_cmd import main

    def run(board: str, name: str) -> tuple[int, list[dict]]:
        stem = tmp_path / name
        stem.with_suffix(".kicad_pcb").write_text(board)
        stem.with_suffix(".kicad_pro").write_text(json.dumps(_PROJECT))
        rc = main(
            [
                str(stem.with_suffix(".kicad_pcb")),
                "--only",
                "clearance",
                "--drc-only",
                "--format",
                "json",
            ]
        )
        out = capsys.readouterr().out
        report = json.loads(out[out.index("{") :])
        return rc, [v for v in report["violations"] if str(v["rule_id"]).startswith("clearance")]

    rc, found = run(offset_pad_board(), "offset")
    assert rc != 0
    assert found
    assert all(v["actual_value"] == pytest.approx(0.1, abs=1e-6) for v in found)
    rc, found = run(offset_pad_board(offset=None), "control")
    assert rc == 0
    assert found == []


# ---------------------------------------------------------------------------
# Black-box: pinned kicad-cli on the same boards
# ---------------------------------------------------------------------------


def _pinned_kicad_cli() -> str:
    """The kicad-cli to probe with; a hard failure when it cannot be trusted.

    Under ``KCT_KICAD_DOCKER=1`` the session fixture routes ``find_kicad_cli``
    to the pinned image; CI installs the same release natively.  Any other
    answer fails the test instead of skipping it: the probe is only
    meaningful against the version the table was measured on, and a silent
    skip would disarm the tripwire.
    """
    from kicad_tools.cli.kicad_toolchain import PINNED_KICAD_VERSION
    from kicad_tools.cli.runner import find_kicad_cli

    binary = find_kicad_cli() or shutil.which("kicad-cli")
    if binary is None:
        pytest.fail(
            f"pinned kicad-cli {PINNED_KICAD_VERSION} not found: the probe must run "
            "against it (CI's Test job installs it natively; locally set "
            "KCT_KICAD_DOCKER=1 to route through the pinned image)"
        )
    try:
        version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.fail(f"pinned kicad-cli at {binary} is unusable: {exc!r}")
    if version.returncode != 0 or PINNED_KICAD_VERSION not in version.stdout:
        pytest.fail(
            f"kicad-cli at {binary} is not the pinned {PINNED_KICAD_VERSION} "
            f"(rc={version.returncode}, stdout={version.stdout.strip()!r}); set "
            "KCT_KICAD_DOCKER=1 to route through the pinned image"
        )
    return binary


@pytest.mark.pr_required
@pytest.mark.parametrize(("angle", "neighbour", "copper_centre", "gap", "violating"), PROBED)
def test_pinned_kicad_cli_agrees_on_offset_pad_clearance(
    angle: float,
    neighbour: tuple[float, float],
    copper_centre: tuple[float, float],
    gap: float,
    violating: bool,
    tmp_path: Path,
) -> None:
    """Black-box: ``kicad-cli pcb drc`` returns the pinned ``clearance`` verdict
    *and* ``actual`` that ``ClearanceRule`` just returned on the same board.

    A future KiCad that moves the copper differently flips these rows while the
    rule rows do not, so the disagreement goes red instead of silent."""
    _pinned_kicad_cli()
    from kicad_tools.cli.runner import run_drc

    board = offset_pad_board(angle, neighbour=neighbour)
    stem = tmp_path / f"offset_{angle}_{neighbour[0]:g}_{neighbour[1]:g}"
    stem.with_suffix(".kicad_pcb").write_text(board)
    stem.with_suffix(".kicad_pro").write_text(json.dumps(_PROJECT))
    report = stem.with_suffix(".rpt.json")
    result = run_drc(
        stem.with_suffix(".kicad_pcb"), output_path=report, format="json", schematic_parity=False
    )
    assert result.success, f"kicad-cli run failed: {result.stderr}"
    kicad = [
        v
        for v in json.loads(report.read_text()).get("violations", [])
        if v.get("type") == "clearance"
    ]
    kct = _clearance_violations(board)
    assert bool(kicad) is violating is bool(kct), (
        f"pinned kicad-cli reported {len(kicad)} clearance violations and kct reported "
        f"{len(kct)}; the probed expectation is {'a' if violating else 'no'} violation "
        f"(pad angle {angle}, neighbour {neighbour})"
    )
    if violating:
        assert kct[0].actual_value == pytest.approx(gap, abs=5e-5)
        assert all(f"{gap:.4f}" in v.get("description", "") for v in kicad)
