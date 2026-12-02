"""Board 02 ships with no reviewed ``tht_smd_spacing`` / ``sharp_trace_corner`` findings (Issue #11381).

R5, C1 and C2 sit far enough from the through-hole pads beside them that
``tht_smd_spacing`` finds nothing to warn about, the recipe seats the
bottom-right fiducial clear of J2's through-hole pads, and
``finalize_routing._square_trunk_taps`` makes a via's two-leg escape tap its
trunk perpendicularly so the release cleanup cannot chamfer it into the acute
3-way junction ``sharp_trace_corner`` reports. The passes are pure geometry on
a loaded ``PCB``, so these tests need no KiCad.
"""

import runpy
import tempfile
from pathlib import Path

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.sharp_trace_corner import SharpTraceCornerRule
from kicad_tools.validate.rules.tht_smd_spacing import WARNING_MM, check_tht_smd_spacing

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARD_DIR = REPO_ROOT / "boards" / "02-charlieplex-led"
OUTPUT = BOARD_DIR / "output"
RECIPE = runpy.run_path(str(BOARD_DIR / "finalize_routing.py"))


def _load_generate_design():
    """``generate_design.py`` imports ``design_spec`` from the board directory."""
    import importlib.util
    import sys

    sys.path.insert(0, str(BOARD_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "board02_generate_design_11381", BOARD_DIR / "generate_design.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(BOARD_DIR))


GENERATE = _load_generate_design()

PCB_TEXT = """(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user "F.Silkscreen")
          (39 "F.Mask" user) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "A") (net 2 "B")
  {items}
)
"""


def _board(*items):
    path = Path(tempfile.mkdtemp()) / "board.kicad_pcb"
    path.write_text(PCB_TEXT.format(items="\n".join(items)))
    return PCB.load(str(path))


def _segment(n, start, end, net=1):
    return (
        f"(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width 0.2) "
        f'(layer "F.Cu") (net {net}) (uuid "aaaaaaaa-0000-0000-0000-{n:012d}"))'
    )


def _geometry(pcb):
    nets = {number: getattr(net, "name", net) for number, net in pcb.nets.items()}
    return sorted(
        (
            s.layer,
            str(nets[s.net_number]),
            tuple(round(c, 4) for c in s.start),
            tuple(round(c, 4) for c in s.end),
        )
        for s in pcb.segments
    )


def _warnings(pcb, rule_id):
    return [v for v in check_tht_smd_spacing(pcb).violations if v.rule_id == rule_id]


def test_recipe_placement_keeps_every_smd_pad_clear_of_tht_pads():
    """The unrouted placement alone clears the rule: no routed copper is involved."""
    assert WARNING_MM == 3.05
    unrouted = PCB.load(str(OUTPUT / "charlieplex_3x3.kicad_pcb"))
    routed = PCB.load(str(OUTPUT / "charlieplex_3x3_routed.kicad_pcb"))
    assert _warnings(unrouted, "tht_smd_spacing") == []
    assert _warnings(routed, "tht_smd_spacing") == []


def test_committed_release_reports_none_of_the_reviewed_warnings():
    """The shipped evidence carries no spacing, mask-opening or sharp-corner warning."""
    import json

    report = json.loads((OUTPUT / "readiness" / "kct-check.json").read_text())
    reviewed = ("tht_smd_spacing", "mask_to_copper", "sharp_trace_corner")
    found = [
        (v["type"], tuple(v["location"]))
        for v in report["violations"]
        if v["type"] in reviewed and v["severity"] == "warning"
    ]
    assert found == [], found
    assert [
        v.message
        for v in SharpTraceCornerRule()
        .check(PCB.load(str(OUTPUT / "charlieplex_3x3_routed.kicad_pcb")), None)
        .violations
    ] == []


def test_bottom_right_fiducial_is_seated_clear_of_the_isp_header():
    """FID2 left the placer's site 2.65 mm from J2.5 for one 3.05 mm+ clear of it."""
    pcb = PCB.load(str(OUTPUT / "charlieplex_3x3_routed.kicad_pcb"))
    fid2 = next(fp for fp in pcb.footprints if fp.reference == "FID2")
    fiducials = {
        fp.reference: fp.position for fp in pcb.footprints if fp.reference.startswith("FID")
    }
    assert fid2.position == (36.0, 48.5)
    # The other two fiducials keep the placer's own sites.
    assert (fiducials["FID1"], fiducials["FID3"]) == ((3.5, 3.5), (8.5, 51.5))
    assert _warnings(pcb, "tht_smd_spacing") == []


def test_clear_fiducial_tht_spacing_reseats_only_the_fiducial_inside_the_band():
    """From the placer's site the step moves FID2 alone; on the shipped board it is a no-op."""
    import shutil

    scratch = Path(tempfile.mkdtemp()) / "board.kicad_pcb"
    shutil.copy2(OUTPUT / "charlieplex_3x3_routed.kicad_pcb", scratch)
    pcb = PCB.load(str(scratch))
    fid2 = next(fp for fp in pcb.footprints if fp.reference == "FID2")
    fid2.position = (39.0, 50.0)
    pcb.save(str(scratch))
    before = PCB.load(str(scratch))
    before_others = {
        fp.reference: fp.position for fp in before.footprints if fp.reference != "FID2"
    }

    assert GENERATE.clear_fiducial_tht_spacing(scratch) == [("FID2", (39.0, 50.0), (36.0, 48.5))]

    after = PCB.load(str(scratch))
    assert {
        fp.reference: fp.position for fp in after.footprints if fp.reference != "FID2"
    } == before_others
    assert _geometry(after) == _geometry(before)
    assert _warnings(after, "tht_smd_spacing") == []
    assert GENERATE.clear_fiducial_tht_spacing(scratch) == []


def test_square_trunk_taps_replaces_the_two_leg_tap_with_a_perpendicular_leg():
    """The L the release cleanup would chamfer becomes the shortest T the via allows."""
    pcb = _board(
        '(via (at 13.5 9.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "bbbbbbbb-0000-0000-0000-000000000001"))',
        _segment(1, (14.0625, 8.0), (14.0625, 15.3375)),
        _segment(2, (14.0625, 9.1125), (13.5, 9.1125)),
        _segment(3, (13.5, 9.1125), (13.5, 9.7)),
    )
    assert RECIPE["_square_trunk_taps"](pcb) == 1
    assert _geometry(pcb) == [
        ("F.Cu", "A", (14.0625, 8.0), (14.0625, 15.3375)),
        ("F.Cu", "A", (14.0625, 9.7), (13.5, 9.7)),
    ]
    assert RECIPE["_square_trunk_taps"](pcb) == 0  # Stable on rerun.


def test_square_trunk_taps_leaves_a_tap_that_would_cross_other_net_copper():
    """An other-net via on the perpendicular leg keeps the two-leg tap as routed."""
    pcb = _board(
        '(via (at 13.5 9.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "bbbbbbbb-0000-0000-0000-000000000001"))',
        '(via (at 13.75 9.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "bbbbbbbb-0000-0000-0000-000000000002"))',
        _segment(1, (14.0625, 8.0), (14.0625, 15.3375)),
        _segment(2, (14.0625, 9.1125), (13.5, 9.1125)),
        _segment(3, (13.5, 9.1125), (13.5, 9.7)),
    )
    before = _geometry(pcb)
    assert RECIPE["_square_trunk_taps"](pcb) == 0
    assert _geometry(pcb) == before
