"""Independent native material witnesses for the complete exposure checker.

Set KCT_MASK_NATIVE_PYTHON to a JSON argv for KiCad's Python interpreter.
The selected native CLI and Python must both see the scratch paths unchanged.
"""

import hashlib
import json
import math
import os
import uuid
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon

from kicad_tools.validate.mask_copper import (
    MaskCopperPolicy,
    MaskEscapeIntent,
    assessment_results,
    check_mask_to_copper,
    default_request_for_manufacturer,
)
from kicad_tools.validate.mask_copper_geometry import native_release
from tests._mask_gerbonara_oracle import read_native_gerber
from tests.test_mask_export_geometry import NATIVE_CASES, _board

POLICY = MaskCopperPolicy(0.1, "fixture process specification", "test process", "rev1")


@pytest.fixture
def native_options(tmp_path):
    from kicad_tools.cli.runner import find_kicad_cli

    if not os.environ.get("KCT_MASK_NATIVE_PYTHON") or find_kicad_cli() is None:
        pytest.skip("KiCad CLI and explicit native Python required")
    pytest.importorskip("gerbonara", minversion="1.6.3")
    return {
        "native_python_command": json.loads(os.environ["KCT_MASK_NATIVE_PYTHON"]),
        "artifact_dir": tmp_path / "native",
        "scratch_dir": tmp_path,
    }


# A factory-style rule file, the shape a fabricator ships with an order: a
# handful of silkscreen clearance rules alongside the plain copper clearance
# that native attribution has always accepted. Nothing here changes plotted
# mask or copper geometry, so attribution must be identical to the same board
# without the sidecar (issue #5818).
FACTORY_SILK_DRU = """(version 1)
(rule "Factory silk to pads"
  (condition "A.Type == 'Pad'")
  (constraint silk_clearance (min 0.15mm)))
(rule "Factory silk to holes"
  (condition "A.Type == 'Via'")
  (constraint silk_clearance (min 0.2mm)))
(rule "Factory silk to footprint courtyards"
  (condition "A.Type == 'Footprint'")
  (constraint silk_clearance (min 0.1mm)))
(rule "Factory copper clearance"
  (constraint clearance (min 0.15mm)))
"""

# The kct-managed fab-floor vocabulary (#8948): ``physical_hole_clearance``,
# ``text_thickness`` and ``text_height``, the constraints every shipped tier
# file and the managed ``.kicad_dru`` block carry on top of the silk rules
# above. Shaped like the tier files themselves, and with
# ``physical_hole_clearance`` deliberately appearing in two rules to pin that
# a repeated constraint name yields no duplicated report entry.
FACTORY_FAB_FLOOR_DRU = """(version 1)
(rule "Factory hole to edge"
  (condition "(A.Type == 'via' || A.Type == 'pad') && B.Layer == 'Edge.Cuts'")
  (constraint physical_hole_clearance (min 0.4mm)))
(rule "Factory via hole to edge"
  (condition "A.Type == 'via' && B.Layer == 'Edge.Cuts'")
  (constraint physical_hole_clearance (min 0.5mm)))
(rule "Factory silkscreen width"
  (condition "A.Type == 'text' && (A.Layer == 'F.Silkscreen' || A.Layer == 'B.Silkscreen')")
  (constraint text_thickness (min 0.15mm)))
(rule "Factory silkscreen height"
  (condition "A.Type == 'text' && (A.Layer == 'F.Silkscreen' || A.Layer == 'B.Silkscreen')")
  (constraint text_height (min 1.0mm)))
"""

# Constraint names the allowlist admits for factory and kct-managed rule
# files; the parity tests must show none of them ever reaches the report.
ADMITTED_FACTORY_CONSTRAINTS = (
    "silk_clearance",
    "physical_hole_clearance",
    "text_thickness",
    "text_height",
    "diff_pair_gap",
    "diff_pair_uncoupled",
    "skew",
    "via_count",
    "disallow",
)

# The kct-managed router diff-pair vocabulary (#6443, admitted by #8973):
# ``diff_pair_gap`` (one rule per coupled pair) plus the pair limits
# ``diff_pair_uncoupled``, ``skew`` and ``via_count``, shaped on what
# netclass_dru.py actually writes. A pair KiCad recognises by suffix
# (CLK_P/CLK_N) is selected with ``A.inDiffPair`` and gets all three limits,
# ``skew`` carrying ``(within_diff_pairs)``; a router-recorded pair no KiCad
# suffix recognises (X_POS/X_NEG, #6429) is selected by net name and gets
# only the bare ``skew`` and ``via_count`` -- KiCad never evaluates
# ``diff_pair_gap`` or ``diff_pair_uncoupled`` for it, so neither is written.
# ``skew`` and ``via_count`` each appear in two rules, pinning that a
# repeated constraint name yields no duplicated report entry.
FACTORY_PAIR_LIMIT_DRU = """(version 1)
(rule "kct diff pair gap - CLK_P/CLK_N"
  (condition "A.NetName == 'CLK_P' || A.NetName == 'CLK_N'")
  (constraint diff_pair_gap (min 0.2mm)))
(rule "kct diff pair uncoupled - CLK_P/CLK_N"
  (condition "A.inDiffPair('CLK_')")
  (constraint diff_pair_uncoupled (max 5mm)))
(rule "kct diff pair skew - CLK_P/CLK_N"
  (condition "A.inDiffPair('CLK_')")
  (constraint skew (max 0.5mm) (within_diff_pairs)))
(rule "kct diff pair vias - CLK_P/CLK_N"
  (condition "A.inDiffPair('CLK_')")
  (constraint via_count (max 4)))
(rule "kct diff pair skew - X_POS/X_NEG"
  (condition "A.NetName == 'X_POS' || A.NetName == 'X_NEG'")
  (constraint skew (max 1mm)))
(rule "kct diff pair vias - X_POS/X_NEG"
  (condition "A.NetName == 'X_POS' || A.NetName == 'X_NEG'")
  (constraint via_count (max 6)))
"""

# The kct-managed keepout vocabulary (#6039, admitted by #8973): one
# ``disallow`` rule per rule area, shaped on keepout_dru.py's own rendering,
# carrying both the two-item item list tests/test_keepout_dru.py pins and
# the five-item wide form -- and the explicit ``(layer ...)`` clause a
# single-copper-layer area earns.
FACTORY_KEEPOUT_DRU = """(version 1)
# BEGIN kct keepout rules (Issue #6039) -- managed, do not edit
# Generated from the board's keepout rule areas, board-level (Issue #6039)
# and footprint-embedded (Issue #6087).
# kicad-cli 10.0.1 does not enforce rule areas on its own; these
# explicit intersectsArea rules make `kicad-cli pcb drc` report them.
(rule "kct keepout wall [00000000-0000-0000-0000-000000000004]"
  (condition "A.intersectsArea('00000000-0000-0000-0000-000000000004')")
  (constraint disallow track via))
(rule "kct keepout fence [00000000-0000-0000-0000-000000000005]"
  (layer "F.Cu")
  (condition "A.intersectsArea('00000000-0000-0000-0000-000000000005')")
  (constraint disallow track via pad zone footprint))
# END kct keepout rules
"""

# Two pads and an escaping conductor: enough plotted mask and copper for the
# per-object/full-layer parity comparison to be meaningful, small enough to
# export twice without inflating the native gate's runtime.
PARITY_BODY = """(net 1 "N")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "N"))
       (pad "2" smd roundrect (at 2 0) (size 1 1) (roundrect_rratio .25) (layers "F.Cu" "F.Mask")))
      (segment (start 10.9 9) (end 10.9 11) (width .1) (layer "F.Cu") (net 1)
       (uuid "00000000-0000-0000-0000-000000000099"))"""

# PARITY_BODY plus the two features whose managed blocks the pair-limit and
# keepout fixtures mirror (#8973): a KiCad-recognised diff pair
# (CLK_P/CLK_N) beside a router-recorded one (X_POS/X_NEG, #6429), and two
# keepout rule areas whose flags forbid a short (track via) and a wide
# (track via pad zone footprint) item list. Auto-assigned source UUIDs
# follow document order -- footprint 1, pads 2/3, zones 4/5 -- and the
# keepout rules above reference those zone UUIDs exactly as keepout_dru.py
# would render them.
RULE_AREA_PAIR_BODY = """(net 0 "") (net 1 "N") (net 2 "CLK_P") (net 3 "CLK_N") (net 4 "X_POS") (net 5 "X_NEG")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "N"))
       (pad "2" smd roundrect (at 2 0) (size 1 1) (roundrect_rratio .25) (layers "F.Cu" "F.Mask")))
      (segment (start 10.9 9) (end 10.9 11) (width .1) (layer "F.Cu") (net 1)
       (uuid "00000000-0000-0000-0000-000000000099"))
      (segment (start 12.5 9.2) (end 12.5 10.8) (width .1) (layer "F.Cu") (net 2)
       (uuid "00000000-0000-0000-0000-0000000000a1"))
      (segment (start 12.7 9.2) (end 12.7 10.8) (width .1) (layer "F.Cu") (net 3)
       (uuid "00000000-0000-0000-0000-0000000000a2"))
      (segment (start 13.5 9.2) (end 13.5 10.8) (width .1) (layer "F.Cu") (net 4)
       (uuid "00000000-0000-0000-0000-0000000000a3"))
      (segment (start 13.7 9.2) (end 13.7 10.8) (width .1) (layer "F.Cu") (net 5)
       (uuid "00000000-0000-0000-0000-0000000000a4"))
      (zone (net 0) (net_name "") (name "wall") (layers "F.Cu" "B.Cu")
       (hatch edge 0.5) (keepout (tracks not_allowed) (vias not_allowed))
       (polygon (pts (xy 14.5 9) (xy 15.5 9) (xy 15.5 11) (xy 14.5 11))))
      (zone (net 0) (net_name "") (name "fence") (layers "F.Cu")
       (hatch edge 0.5)
       (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)
        (copperpour not_allowed) (footprints not_allowed))
       (polygon (pts (xy 16 9) (xy 17 9) (xy 17 11) (xy 16 11))))"""


def _dru_board(directory, body, rules=None, *, setup="(pad_to_mask_clearance .05)"):
    """Write a fixture board, optionally with a same-stem ``.kicad_dru``."""
    directory.mkdir(parents=True, exist_ok=True)
    path = _board(directory / f"{directory.name}.kicad_pcb", body, setup=setup)
    if rules is not None:
        path.with_suffix(".kicad_dru").write_text(rules, encoding="utf-8")
    return path


def _attribution(result):
    """Per-object attribution coverage: identity -> plotted geometry per layer."""
    return {
        identity: dict(item["layers_wkt"])
        for identity, item in result.geometry_provenance["source_objects"].items()
    }


def test_factory_silk_clearance_rules_leave_native_attribution_unchanged(tmp_path, native_options):
    """A geometry-neutral silk rule context must not invalidate attribution.

    Issue #5818: ``silk_clearance`` was missing from the custom-rule safe set,
    so an ordinary factory ``.kicad_dru`` made an otherwise-passing board fail
    with ``Native object rule context unsupported: silk_clearance``.
    """
    plain = _dru_board(tmp_path / "plain", PARITY_BODY)
    ruled = _dru_board(tmp_path / "ruled", PARITY_BODY, FACTORY_SILK_DRU)
    rules = ruled.with_suffix(".kicad_dru")
    before = (ruled.read_bytes(), rules.read_bytes())

    plain_result = check_mask_to_copper(plain, POLICY, **native_options)
    ruled_result = check_mask_to_copper(ruled, POLICY, **native_options)

    assert plain_result.coverage == "complete", plain_result.reasons
    assert ruled_result.coverage == "complete", ruled_result.reasons
    assert not any("silk_clearance" in reason for reason in ruled_result.reasons)
    # Equivalent outcome, equivalent plotted material, equivalent attribution.
    assert ruled_result.passed is plain_result.passed
    assert (
        ruled_result.geometry_provenance["export"]["layers_wkt"]
        == plain_result.geometry_provenance["export"]["layers_wkt"]
    )
    assert _attribution(ruled_result) == _attribution(plain_result)
    # The rule file is still bound into provenance and still left untouched --
    # accepting the context is not the same as ignoring the sidecar.
    assert (
        ruled_result.binding.rules_sha256 == hashlib.sha256(FACTORY_SILK_DRU.encode()).hexdigest()
    )
    assert plain_result.binding.rules_sha256 is None
    assert (ruled.read_bytes(), rules.read_bytes()) == before


def test_factory_fab_floor_rules_leave_native_attribution_unchanged(tmp_path, native_options):
    """The kct-managed fab-floor constraints must not invalidate attribution.

    Issue #8948: ``physical_hole_clearance``, ``text_thickness`` and
    ``text_height`` are emitted by every shipped tier file and by kct's own
    managed ``.kicad_dru`` block, so a board carrying them failed with
    ``Native object rule context unsupported`` despite their being measured
    minima over already-plotted material. Same proof pattern as the
    ``silk_clearance`` case above.
    """
    plain = _dru_board(tmp_path / "plain", PARITY_BODY)
    ruled = _dru_board(tmp_path / "ruled", PARITY_BODY, FACTORY_FAB_FLOOR_DRU)
    rules = ruled.with_suffix(".kicad_dru")
    before = (ruled.read_bytes(), rules.read_bytes())

    plain_result = check_mask_to_copper(plain, POLICY, **native_options)
    ruled_result = check_mask_to_copper(ruled, POLICY, **native_options)

    assert plain_result.coverage == "complete", plain_result.reasons
    assert ruled_result.coverage == "complete", ruled_result.reasons
    for name in ADMITTED_FACTORY_CONSTRAINTS:
        assert not any(name in reason for reason in ruled_result.reasons)
    # Equivalent outcome, equivalent plotted material, equivalent attribution.
    assert ruled_result.passed is plain_result.passed
    assert (
        ruled_result.geometry_provenance["export"]["layers_wkt"]
        == plain_result.geometry_provenance["export"]["layers_wkt"]
    )
    assert _attribution(ruled_result) == _attribution(plain_result)
    # The rule file is still bound into provenance and still left untouched --
    # accepting the context is not the same as ignoring the sidecar.
    assert (
        ruled_result.binding.rules_sha256
        == hashlib.sha256(FACTORY_FAB_FLOOR_DRU.encode()).hexdigest()
    )
    assert plain_result.binding.rules_sha256 is None
    assert (ruled.read_bytes(), rules.read_bytes()) == before


def test_factory_pair_limit_rules_leave_native_attribution_unchanged(tmp_path, native_options):
    """The kct-managed diff-pair rules must not invalidate attribution.

    Issue #8973: ``diff_pair_gap``, ``diff_pair_uncoupled``, ``skew`` and
    ``via_count`` are written into the same managed ``.kicad_dru`` for every
    router-coupled pair (#6443), so a board carrying them failed with
    ``Native object rule context unsupported`` despite their being measured
    minima/maxima over already-routed material. Same proof pattern as the
    fab-floor case above; the body carries both a KiCad-recognised pair and
    a router-recorded one, so both emitted rule shapes are exercised.
    """
    plain = _dru_board(tmp_path / "plain", RULE_AREA_PAIR_BODY)
    ruled = _dru_board(tmp_path / "ruled", RULE_AREA_PAIR_BODY, FACTORY_PAIR_LIMIT_DRU)
    rules = ruled.with_suffix(".kicad_dru")
    before = (ruled.read_bytes(), rules.read_bytes())

    plain_result = check_mask_to_copper(plain, POLICY, **native_options)
    ruled_result = check_mask_to_copper(ruled, POLICY, **native_options)

    assert plain_result.coverage == "complete", plain_result.reasons
    assert ruled_result.coverage == "complete", ruled_result.reasons
    for name in ("diff_pair_gap", "diff_pair_uncoupled", "skew", "via_count"):
        assert not any(name in reason for reason in ruled_result.reasons)
    # Equivalent outcome, equivalent plotted material, equivalent attribution.
    assert ruled_result.passed is plain_result.passed
    assert (
        ruled_result.geometry_provenance["export"]["layers_wkt"]
        == plain_result.geometry_provenance["export"]["layers_wkt"]
    )
    assert _attribution(ruled_result) == _attribution(plain_result)
    # The rule file is still bound into provenance and still left untouched --
    # accepting the context is not the same as ignoring the sidecar.
    assert (
        ruled_result.binding.rules_sha256
        == hashlib.sha256(FACTORY_PAIR_LIMIT_DRU.encode()).hexdigest()
    )
    assert plain_result.binding.rules_sha256 is None
    assert (ruled.read_bytes(), rules.read_bytes()) == before


def test_full_managed_sidecar_with_keepouts_leaves_native_attribution_unchanged(
    tmp_path, native_options
):
    """A keepout rule area's ``disallow`` rules must not invalidate attribution.

    Issue #8973: ``disallow`` is not a dimensional minimum but a prohibition
    on item *presence* inside a referenced rule area (#6039) -- DRC reports
    items there; it never moves, resizes, removes or adds plotted geometry,
    which is exactly what the parity below proves rather than asserts. The
    board carries two rule areas (mirrored by the keepout block, short and
    wide item lists both) and a router-coupled diff pair, and the sidecar
    carries every factory and kct-managed block together the way a real
    generated board's does, so the admitted names are exercised beside each
    other, not only in isolation.
    """
    managed = (
        FACTORY_SILK_DRU + FACTORY_FAB_FLOOR_DRU + FACTORY_PAIR_LIMIT_DRU + FACTORY_KEEPOUT_DRU
    )
    plain = _dru_board(tmp_path / "plain", RULE_AREA_PAIR_BODY)
    ruled = _dru_board(tmp_path / "ruled", RULE_AREA_PAIR_BODY, managed)
    rules = ruled.with_suffix(".kicad_dru")
    before = (ruled.read_bytes(), rules.read_bytes())

    plain_result = check_mask_to_copper(plain, POLICY, **native_options)
    ruled_result = check_mask_to_copper(ruled, POLICY, **native_options)

    assert plain_result.coverage == "complete", plain_result.reasons
    assert ruled_result.coverage == "complete", ruled_result.reasons
    for name in ADMITTED_FACTORY_CONSTRAINTS:
        assert not any(name in reason for reason in ruled_result.reasons)
    # Equivalent outcome, equivalent plotted material, equivalent attribution.
    assert ruled_result.passed is plain_result.passed
    assert (
        ruled_result.geometry_provenance["export"]["layers_wkt"]
        == plain_result.geometry_provenance["export"]["layers_wkt"]
    )
    assert _attribution(ruled_result) == _attribution(plain_result)
    # The rule file is still bound into provenance and still left untouched --
    # accepting the context is not the same as ignoring the sidecar.
    assert ruled_result.binding.rules_sha256 == hashlib.sha256(managed.encode()).hexdigest()
    assert plain_result.binding.rules_sha256 is None
    assert (ruled.read_bytes(), rules.read_bytes()) == before


@pytest.mark.parametrize(
    "constraint", ["zone_connection (with solid)", "thermal_relief_gap (min 0.3mm)"]
)
def test_geometry_altering_rule_context_still_fails_beside_silk_rules(
    tmp_path, native_options, constraint
):
    """The allowlist additions are narrow: unsupported contexts still fail closed.

    ``zone_connection`` and ``thermal_relief_gap`` genuinely change the filled
    shape native plotting produces, so they must keep being reported even when
    the same rule file also carries every accepted factory and kct-managed
    constraint. Only the plot-shaping context is reported; the
    geometry-neutral names beside it never appear (#8948, #8973).
    """
    rules = (
        FACTORY_SILK_DRU
        + FACTORY_FAB_FLOOR_DRU
        + FACTORY_PAIR_LIMIT_DRU
        + FACTORY_KEEPOUT_DRU
        + f'(rule "Fab fill" (constraint {constraint}))\n'
    )
    path = _dru_board(tmp_path / "altering", RULE_AREA_PAIR_BODY, rules)

    result = check_mask_to_copper(path, POLICY, **native_options)

    name = constraint.split()[0]
    assert result.coverage == "incomplete"
    assert not result.passed
    assert f"Native object rule context unsupported: {name}" in result.reasons
    for admitted in ADMITTED_FACTORY_CONSTRAINTS:
        assert not any(admitted in reason for reason in result.reasons)


def test_silk_rules_do_not_suppress_an_unsupported_native_graphic(tmp_path, native_options):
    """A silk rule file must not blanket-excuse other attribution gaps."""
    identity = "00000000-0000-0000-0000-000000000098"
    body = (
        PARITY_BODY
        + f'''(gr_line (start 14 9) (end 14 11) (stroke (width .2) (type dash))
          (layer "F.Mask") (uuid "{identity}"))'''
    )
    path = _dru_board(tmp_path / "dashed", body, FACTORY_SILK_DRU)

    result = check_mask_to_copper(path, POLICY, **native_options)

    assert result.coverage == "incomplete"
    assert f"{identity}: dashed native graphic attribution unsupported" in result.reasons
    assert not any("silk_clearance" in reason for reason in result.reasons)


@pytest.mark.parametrize("case", ["custom_rotated", "chamfer", "padstack", "graphics_text", "zone"])
def test_advanced_native_shapes_complete_and_match_independent_material(
    tmp_path, native_options, case
):
    path = _board(
        tmp_path / f"{case}.kicad_pcb", NATIVE_CASES[case], setup="(pad_to_mask_clearance .05)"
    )
    before = path.read_bytes()
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert result.passed, result.to_dict()
    assert path.read_bytes() == before
    for layer in ("F.Mask", "B.Mask", "F.Cu", "B.Cu"):
        oracle = read_native_gerber(
            native_options["artifact_dir"] / f"{case}-{layer.replace('.', '_')}.gbr"
        )
        from shapely import wkt

        actual = wkt.loads(result.geometry_provenance["export"]["layers_wkt"][layer])
        assert actual.difference(oracle.buffer(0.000005)).is_empty
        assert oracle.difference(actual.buffer(0.000005)).is_empty


@pytest.mark.parametrize("case", ["passing", "unintended", "connected", "overlapped"])
def test_final_native_intent_and_exposure_outcomes(tmp_path, native_options, case):
    if case == "connected":
        start, end = (10.4, 10), (12, 10)
    elif case == "overlapped":
        start, end = (9.8, 10), (10.2, 10)
    else:
        x = 10.9 if case == "passing" else 10.58
        start, end = (x, 9), (x, 11)
    trace_uuid = "00000000-0000-0000-0000-000000000099"
    body = f'''(net 1 "N")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "N")))
      (segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width .1) (layer "F.Cu") (net 1) (uuid "{trace_uuid}"))'''
    path = _board(tmp_path / f"{case}.kicad_pcb", body, setup="(pad_to_mask_clearance .1)")
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    # Issue #8858: "overlapped" is a same-net track lying wholly on its own
    # pad's land. It exposes no copper beyond the pad (asserted from the
    # native plot below), so it is ``within_own_pad`` and passes; before #8858
    # it was a violation for copper that was the pad's own exposed land.
    assert result.passed is (case in ("passing", "overlapped")), result.to_dict()
    # Independent Gerbonara interpretation of actual native mask material,
    # intersected with this fixture's exact authored straight conductor capsule.
    mask = read_native_gerber(native_options["artifact_dir"] / f"{case}-F_Mask.gbr")
    conductor = LineString([start, end]).buffer(0.05, quad_segs=4096)
    exposed = mask.intersection(conductor).area
    if case == "passing":
        assert exposed == 0
    else:
        measurement = next(m for m in result.measurements if m.conductor_uuid == trace_uuid)
        assert measurement.exposed_area_mm2 == pytest.approx(exposed, abs=0.000002)
        from shapely.geometry import box

        beyond_pad = mask.intersection(conductor).difference(box(9.5, 9.5, 10.5, 10.5)).area
        if case == "overlapped":
            assert beyond_pad < 0.000002
            assert measurement.disposition == "within_own_pad"
        else:
            # Copper visible outside the pad land (the 0.1 mm expansion ring
            # or a neighbouring pass): still a violation.
            assert beyond_pad > 0.001
            assert measurement.disposition == "violation"
    if case == "connected":
        owner = "00000000-0000-0000-0000-000000000002"
        declaration = MaskEscapeIntent(
            result.binding, owner, trace_uuid, "F.Mask", "explicit reviewed escape"
        )
        intended = check_mask_to_copper(path, POLICY, [declaration], **native_options)
        assert intended.passed, intended.to_dict()
        assert intended.measurements[0].exposed_area_mm2 == pytest.approx(exposed, abs=0.000002)
        assert intended.measurements[0].disposition == "intentional"


def test_rule_area_keepouts_do_not_block_native_attribution(tmp_path, native_options):
    """Issue #9234: rule areas are not mask-attribution objects, end to end.

    A keepout embedded in a footprint (the stock RF-module shape) was never
    found by the worker, and a board-level keepout was reported as
    uninventoried native material; either one made ``mask_to_copper`` read
    incomplete for the whole board. Both must now be invisible to the
    object comparison: the pad alone carries the plotted material.
    """
    body = """(footprint "RF" (layer "F.Cu") (at 10 10)
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask"))
      (zone (layers "F.Cu" "B.Cu")
        (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)
          (copperpour not_allowed) (footprints not_allowed))
        (name "") (hatch edge 0.508)
        (polygon (pts (xy -2 -2) (xy 2 -2) (xy 2 2) (xy -2 2)))))
      (zone (layers "F.Cu" "B.Cu")
        (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)
          (copperpour not_allowed) (footprints not_allowed))
        (name "") (hatch edge 0.508)
        (polygon (pts (xy 20 20) (xy 24 20) (xy 24 24) (xy 20 24))))"""
    path = _board(tmp_path / "keepout.kicad_pcb", body, setup="(pad_to_mask_clearance .05)")
    before = path.read_bytes()
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert result.passed, result.to_dict()
    assert path.read_bytes() == before
    assert not [r for r in result.reasons if "keepout" in r or "uninventoried" in r]


#: Issue #8858 native cases: (copper source, expansion, expected disposition).
#: Pad: 1x1 mm rect at (10, 10); its top edge is y = 9.5. Track width 0.2 mm.
_OWN_PAD_NATIVE = {
    # A clean perpendicular entry at 0 mm expansion: the opening is the pad.
    "entry": ("segment", ((10.0, 10.0), (12.0, 10.0)), "0", "within_own_pad"),
    # The same track lying along the top edge, overlapping it by 0.05 mm
    # (fab #8914 danger items 1-2): copper under mask beside the opening.
    "along_edge": ("segment", ((8.0, 9.45), (12.0, 9.45)), "0", "violation"),
    # An exit from inside the pad that runs along the edge (straddles it).
    "exit_along_edge": ("segment", ((10.0, 9.55), (12.0, 9.55)), "0", "violation"),
    # A perpendicular entry through a 0.015 mm expansion: wider than u.
    "entry_exp0.015": ("segment", ((10.0, 10.0), (12.0, 10.0)), "0.015", "violation"),
    # Family C: a via ring overlapping the pad leaves ring copper beside it.
    "via_ring": ("via", (10.75, 10.0), "0", "violation"),
    # Both authored ends inside the pad; only the round cap pokes 0.05 mm
    # past the right edge (issue #9261). Was a violation before the
    # allowance change.
    "poke_cap": ("segment", ((10.0, 10.0), (10.45, 10.0)), "0", "within_own_pad"),
}


@pytest.mark.parametrize("case", sorted(_OWN_PAD_NATIVE))
def test_native_own_pad_class_is_only_a_clean_entry(tmp_path, native_options, case):
    """Issue #8858: ``within_own_pad`` only for a clean entry, from KiCad's plot.

    The Gerbonara-read native mask shows the copper exposed beyond the pad and
    the conductor's copper under mask within 0.09 mm of the opening; the
    disposition must follow them.
    """
    from shapely.geometry import box

    kind, where, expansion, expected = _OWN_PAD_NATIVE[case]
    trace_uuid = "00000000-0000-0000-0000-000000000099"
    if kind == "segment":
        (x1, y1), (x2, y2) = where
        item = f'(segment (start {x1} {y1}) (end {x2} {y2}) (width .2) (layer "F.Cu") (net 1) (uuid "{trace_uuid}"))'
        copper = LineString(where).buffer(0.1, quad_segs=4096)
    else:
        item = f'(via (at {where[0]} {where[1]}) (size .6) (drill .3) (layers "F.Cu" "B.Cu") (net 1) (uuid "{trace_uuid}"))'
        copper = Point(where).buffer(0.3, quad_segs=4096)
    body = f"""(net 1 "N")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "N")))
      {item}"""
    path = _board(
        tmp_path / f"{case}.kicad_pcb", body, setup=f"(pad_to_mask_clearance {expansion})"
    )
    result = check_mask_to_copper(
        path, MaskCopperPolicy(0.09, "fixture", "test", "rev1", 0.15), **native_options
    )
    assert result.coverage == "complete", result.reasons
    measurement = next(m for m in result.measurements if m.conductor_uuid == trace_uuid)
    assert measurement.disposition == expected, result.to_dict()
    assert result.passed is (expected == "within_own_pad"), result.to_dict()
    mask = read_native_gerber(native_options["artifact_dir"] / f"{case}-F_Mask.gbr")
    pad = box(9.5, 9.5, 10.5, 10.5)
    beyond = mask.intersection(copper).difference(pad).area
    beside = copper.difference(mask).intersection(mask.buffer(0.09)).area
    if expected == "within_own_pad":
        # Nothing beyond the pad, and only one track width's crossing beside it.
        assert beyond < 0.000002
        assert beside <= 0.2 * 0.09 * 1.01
    else:
        # Copper beyond the pad, or more beside it than one clean crossing.
        assert beyond > 0.001 or beside > 0.2 * 0.09 * 1.1


#: Issue #9284 native cases: (pad net, zone connect_pads, zone clearance,
#: thermal gap, spoke width, mask expansion, expected disposition). Pad: 1x1 mm
#: rect at (10, 10) in a 6x6 mm F.Cu pour of net GND, filled by the native
#: pcbnew zone filler (the worker itself never refills).
_OWN_POUR_NATIVE = {
    # The shape the fab evidence covers: thermal spokes, 0 mm expansion, the
    # pour body a relief gap (board 01: 0.2 mm) away.
    "thermal": ("GND", "", 0.2, 0.2, 0.3, "0", "own_pour_thermal"),
    "thermal_gap0.3": ("GND", "", 0.2, 0.3, 0.4, "0", "own_pour_thermal"),
    # Solid connection, 0 mm expansion: the fab reported nothing for 13 such
    # pads (Issue #9436), so info.
    "solid": ("GND", " yes", 0.2, 0.2, 0.3, "0", "own_pour_solid"),
    # Same-net pour not connected to the pad, 0.05 mm beside the opening.
    "unconnected": ("GND", " no", 0.05, 0.2, 0.3, "0", "violation"),
    # Thermal, but spokes exposed through a 0.05 mm expansion ring.
    "thermal_exp0.05": ("GND", "", 0.2, 0.2, 0.3, "0.05", "violation"),
    # Thermal, but the pour body 0.1 mm from the opening (inside 0.15 mm).
    "thermal_gap0.1": ("GND", "", 0.2, 0.1, 0.3, "0", "violation"),
    # Different-net pour 0.12 mm from the opening: a warning, as before.
    "different_net": ("VOUT", "", 0.12, 0.2, 0.3, "0", "warning"),
}


def _native_fill(path, native_options, *, declare_solid_after_fill=False):
    """Fill the board's zones with the selected native pcbnew, in place."""
    import subprocess

    script = (
        "import pcbnew,sys; b=pcbnew.LoadBoard(sys.argv[1]); "
        "assert pcbnew.ZONE_FILLER(b).Fill(b.Zones()); "
    )
    if declare_solid_after_fill:
        # Keep the measured thermal copper while presenting a stale solid
        # declaration. The production assessment must grade the stored fill.
        script += (
            "next(p for p in b.GetPads() if p.GetNumber() == '1')"
            ".SetLocalZoneConnection(pcbnew.ZONE_CONNECTION_FULL); "
            "b.Zones()[0].SetThermalReliefGap(pcbnew.FromMM(0.2)); "
        )
    script += "pcbnew.SaveBoard(sys.argv[1], b)"
    subprocess.run(
        [*native_options["native_python_command"], "-c", script, str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("case", sorted(_OWN_POUR_NATIVE))
def test_native_own_pour_thermal_only_for_spokes(tmp_path, native_options, case):
    """Issue #9284: ``own_pour_thermal`` only for a spoke-connected own pour.

    The pour is filled by native pcbnew; the plotted mask and copper, read by
    Gerbonara, must show what the class claims: nothing exposed beyond the
    pad, and within 0.15 mm of the opening only spoke crossings.
    """
    from shapely.geometry import box

    pad_net, connect, clearance, gap, spoke, expansion, expected = _OWN_POUR_NATIVE[case]
    nets = {"GND": 1, "VOUT": 2}
    body = f"""(net 1 "GND") (net 2 "VOUT")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")
        (net {nets[pad_net]} "{pad_net}")))
      (zone (net 1) (net_name "GND") (layer "F.Cu") (hatch edge .5)
       (connect_pads{connect} (clearance {clearance})) (min_thickness .1)
       (filled_areas_thickness no)
       (fill yes (thermal_gap {gap}) (thermal_bridge_width {spoke}))
       (polygon (pts (xy 7 7) (xy 13 7) (xy 13 13) (xy 7 13))))"""
    path = _board(
        tmp_path / f"{case}.kicad_pcb", body, setup=f"(pad_to_mask_clearance {expansion})"
    )
    # A 0.1 mm netclass clearance, so the zone clearance decides the gap.
    path.with_suffix(".kicad_pro").write_text(
        json.dumps(
            {
                "meta": {"filename": path.with_suffix(".kicad_pro").name, "version": 3},
                "net_settings": {
                    "classes": [{"name": "Default", "clearance": 0.1}],
                    "meta": {"version": 4},
                },
            }
        )
    )
    _native_fill(path, native_options)
    result = check_mask_to_copper(
        path, MaskCopperPolicy(0.09, "fixture", "test", "rev1", 0.15), **native_options
    )
    assert result.coverage == "complete", result.reasons
    zone = [m for m in result.measurements if m.conductor_kind == "zone"]
    assert len(zone) == 1, result.to_dict()
    measurement = zone[0]
    assert measurement.disposition == expected, result.to_dict()
    assert result.passed is (expected in ("own_pour_thermal", "own_pour_solid", "warning")), (
        result.to_dict()
    )
    mask = read_native_gerber(native_options["artifact_dir"] / f"{case}-F_Mask.gbr")
    copper = read_native_gerber(native_options["artifact_dir"] / f"{case}-F_Cu.gbr")
    pad = box(9.5, 9.5, 10.5, 10.5)
    beyond = mask.intersection(copper).difference(pad).area
    pieces = copper.difference(mask.buffer(0.00001)).intersection(mask.buffer(0.15))
    pieces = [p for p in getattr(pieces, "geoms", [pieces]) if p.area > 1e-6]
    if expected == "own_pour_thermal":
        assert measurement.pour_spokes == 4
        assert measurement.pour_relief_gap_mm == pytest.approx(gap)
        assert measurement.pour_spoke_width_mm == pytest.approx(spoke)
        # The plot: nothing beyond the pad, and only four spoke crossings
        # (each one spoke width across the 0.15 mm band) beside it.
        assert beyond < 0.000002
        assert len(pieces) == 4
        assert all(p.area <= spoke * 0.15 * 1.05 for p in pieces)
    elif case == "solid":
        # The plot: nothing beyond the pad, and one solid ring of pour around it.
        assert beyond < 0.000002
        assert len(pieces) == 1 and pieces[0].area > 4 * 1.0 * 0.15 * 0.95
    elif case == "thermal_exp0.05":
        assert beyond > 0.001
    elif case in ("thermal_gap0.1", "unconnected"):
        assert sum(p.area for p in pieces) > 4 * spoke * 0.15 * 1.1


@pytest.mark.parametrize(
    "thermal,zone_width,gap,neighbour_offset,expected_overlap",
    [
        (True, 0.6, 0.2, None, 0.30),
        (True, 6.0, 0.6, None, 0.51),
        (False, 0.6, 0.2, None, 0.60),
        (False, 6.0, 0.2, 0.68, 0.9825),
        (False, 6.0, 0.2, 0.98, 1.0),
    ],
    ids=["clipped-spokes", "actual-gap-0.6", "solid-strip", "near-cutout", "far-cutout"],
)
def test_native_declared_solid_uses_filled_zone(
    tmp_path, native_options, thermal, zone_width, gap, neighbour_offset, expected_overlap
):
    """Paired native pours at a 1 mm GND pad, including a 0.1 mm VOUT obstacle."""
    left, right = 10 - zone_width / 2, 10 + zone_width / 2
    obstacle = ""
    if neighbour_offset:
        obstacle = f"""(pad "2" smd circle (at {neighbour_offset} 0) (size .1 .1)
          (layers "F.Cu" "F.Mask") (net 2 "VOUT"))"""
    body = f"""(net 1 "GND") (net 2 "VOUT")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")
        (thermal_bridge_angle 90) (net 1 "GND")) {obstacle})
      (zone (net 1) (net_name "GND") (layer "F.Cu") (hatch edge .5)
       (connect_pads{"" if thermal else " yes"} (clearance .2)) (min_thickness .1)
       (filled_areas_thickness no) (fill yes (thermal_gap {gap}) (thermal_bridge_width .3))
       (polygon (pts (xy {left} 7) (xy {right} 7) (xy {right} 13) (xy {left} 13))))"""
    path = _board(tmp_path / "solid.kicad_pcb", body)
    _native_fill(path, native_options, declare_solid_after_fill=thermal)
    result = check_mask_to_copper(
        path, MaskCopperPolicy(0.09, "fixture", "test", "rev1", 0.15), **native_options
    )
    assert result.coverage == "complete", result.reasons
    [measurement] = [m for m in result.measurements if m.conductor_kind == "zone"]
    assert measurement.disposition == ("violation" if thermal else "own_pour_solid")
    assert measurement.exposed_area_mm2 == pytest.approx(expected_overlap, abs=0.001)


#: Issue #9261 native corner cases: a 45-degree diagonal entry whose both
#: authored ends sit inside a roundrect pad (r = 0.25 mm corner arcs, the
#: issue's measured shape) and whose round cap pokes *poke* mm past the
#: corner arc centred at (10.25, 10.25) toward corner (10.5, 10.5).
_ROUNDRECT_POKE_NATIVE = {
    "corner_poke0.02": 0.02,
    "corner_poke0.05": 0.05,
}


@pytest.mark.parametrize("case", sorted(_ROUNDRECT_POKE_NATIVE))
def test_native_roundrect_corner_cap_poke_is_within_own_pad(tmp_path, native_options, case):
    """Issue #9261: a cap poking past the corner arc is ``within_own_pad``.

    The issue measured a roundrect-corner cap about 0.02 mm past the corner
    arc as the reported error; after the allowance change the entry budget
    must cover it, from KiCad's own plot. The authored end stays strictly
    inside the pad (0.1 mm short of the arc minus the poke), so only the
    round cap crosses the arc.
    """
    from shapely.geometry import box

    poke = _ROUNDRECT_POKE_NATIVE[case]
    radius = 0.25
    centre = (10.5 - radius, 10.5 - radius)
    reach = radius + poke - 0.1  # cap tip lands *poke* past the arc
    along = math.sqrt(0.5)
    start, end = (10.0, 10.0), (centre[0] + reach * along, centre[1] + reach * along)
    trace_uuid = "00000000-0000-0000-0000-000000000099"
    body = f"""(net 1 "N")
      (footprint "P" (layer "F.Cu") (at 10 10)
       (pad "1" smd roundrect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")
        (roundrect_rratio 0.25) (net 1 "N")))
      (segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width .2)
        (layer "F.Cu") (net 1) (uuid "{trace_uuid}"))"""
    path = _board(tmp_path / f"{case}.kicad_pcb", body, setup="(pad_to_mask_clearance 0)")
    result = check_mask_to_copper(
        path, MaskCopperPolicy(0.09, "fixture", "test", "rev1", 0.15), **native_options
    )
    assert result.coverage == "complete", result.reasons
    measurement = next(m for m in result.measurements if m.conductor_uuid == trace_uuid)
    assert measurement.disposition == "within_own_pad", result.to_dict()
    assert result.passed, result.to_dict()
    # Independent oracle: only the cap lens may lie under mask beside the
    # opening (one crossing's budget), and nothing beyond the pad's bbox.
    copper = LineString([start, end]).buffer(0.1, quad_segs=4096)
    mask = read_native_gerber(native_options["artifact_dir"] / f"{case}-F_Mask.gbr")
    beyond = mask.intersection(copper).difference(box(9.5, 9.5, 10.5, 10.5)).area
    beside = copper.difference(mask).intersection(mask.buffer(0.09)).area
    assert beyond < 0.000002
    assert beside <= 0.2 * 0.09 * 1.01


def test_native_merged_bridge_exposes_third_copper_with_multiple_contributors(
    tmp_path, native_options
):
    path = _board(
        tmp_path / "merged.kicad_pcb",
        NATIVE_CASES["merged"],
        setup="(pad_to_mask_clearance 0) (solder_mask_min_width .3)",
    )
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert not result.passed
    bridge = [
        m
        for m in result.measurements
        if m.opening_kind == "merged_region" and m.exposed_area_mm2 > 0.01
    ]
    assert bridge
    assert all(len(m.opening_uuids) >= 2 and m.disposition == "violation" for m in bridge)
    oracle = read_native_gerber(native_options["artifact_dir"] / "merged-F_Mask.gbr")
    assert oracle.contains(Point(10, 10))


#: B.Mask area (mm^2) KiCad plots for the padstack witness's 2 x 3 mm back
#: land, per (pad_to_mask_clearance, solder_mask_min_width). Through 10.0.8 a
#: direct-mode setter/read asymmetry leaves the opening at copper size unless
#: web merging takes its own polygon expansion path.
_PADSTACK_MASK_AREAS = {
    (0.05, 0): 6,
    (-0.05, 0): 6,
    (0.05, 0.2): 6.507937,
    (-0.05, 0.2): 6,
}
#: KiCad 10.0.9 applies the board clearance to the custom padstack's opening in
#: every context (#11948).
_PADSTACK_MASK_AREAS_10_0_9 = {
    (0.05, 0): 6.507854,
    (-0.05, 0): 5.51,
    (0.05, 0.2): 6.507937,
    (-0.05, 0.2): 5.51,
}


@pytest.mark.parametrize("margin,web", list(_PADSTACK_MASK_AREAS))
def test_native_padstack_plot_branch_context(tmp_path, native_options, margin, web):
    path = _board(
        tmp_path / "stack-context.kicad_pcb",
        NATIVE_CASES["padstack"],
        setup=f"(pad_to_mask_clearance {margin}) (solder_mask_min_width {web})",
    )
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert result.passed, result.to_dict()
    build = result.geometry_provenance["objects"]["native_version"]
    areas = (
        _PADSTACK_MASK_AREAS_10_0_9 if native_release(build) == "10.0.9" else _PADSTACK_MASK_AREAS
    )
    oracle = read_native_gerber(native_options["artifact_dir"] / "stack-context-B_Mask.gbr")
    assert oracle.area == pytest.approx(areas[margin, web], abs=0.00001)


@pytest.mark.parametrize("case", ["custom", "back_roundrect", "negative"])
def test_native_advanced_and_mask_defined_owner_never_hide_neighbor(tmp_path, native_options, case):
    layer = "B.Cu" if case == "back_roundrect" else "F.Cu"
    if case == "custom":
        body = NATIVE_CASES["custom_rotated"]
        start, end = (11.55, 8.79), (11.65, 8.79)
        margin = 0.05
    else:
        side = layer.replace(".Cu", ".Mask")
        body = f'''(footprint "P" (layer "{layer}") (at 10 10 37)
          (pad "1" smd roundrect (at 0 0 37) (size 2 1) (roundrect_rratio .25)
           (layers "{layer}" "{side}")))'''
        start, end = (9.95, 10), (10.05, 10)
        margin = -0.1 if case == "negative" else 0.05
    identity = "00000000-0000-0000-0000-000000000099"
    body += f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width .05) (layer "{layer}") (net 0) (uuid "{identity}"))'
    path = _board(tmp_path / f"{case}.kicad_pcb", body, setup=f"(pad_to_mask_clearance {margin})")
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert not result.passed
    finding = next(m for m in result.measurements if m.conductor_uuid == identity)
    oracle = read_native_gerber(
        native_options["artifact_dir"] / f"{case}-{layer.replace('.Cu', '_Mask')}.gbr"
    )
    expected = oracle.intersection(LineString([start, end]).buffer(0.025, quad_segs=4096)).area
    assert finding.exposed_area_mm2 == pytest.approx(expected, abs=0.000002)
    assert finding.exposed_area_mm2 > 0.001
    assert finding.mask_defined is (case == "negative")
    if case == "negative":
        assert finding.negative_expansion
        assert finding.margin_provenance == "board:pad_to_mask_clearance=-0.1"


@pytest.mark.parametrize("front,back", [("yes", "no"), ("no", "yes"), ("yes", "yes"), ("no", "no")])
def test_native_via_tenting_controls_each_actual_mask_side(tmp_path, native_options, front, back):
    via = "00000000-0000-0000-0000-000000000001"
    body = f'(via (at 10 10) (size .6) (drill .3) (layers "F.Cu" "B.Cu") (tenting (front {front}) (back {back})) (uuid "{via}"))'
    path = _board(tmp_path / "via.kicad_pcb", body)
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert result.passed, result.to_dict()
    for side, tented in [("F", front), ("B", back)]:
        oracle = read_native_gerber(native_options["artifact_dir"] / f"via-{side}_Mask.gbr")
        assert oracle.is_empty is (tented == "yes")


def test_native_stored_plot_policy_default_frame(tmp_path, native_options):
    from kicad_tools.validate.mask_export_geometry import MaskExportOptions

    path = _board(
        tmp_path / "stored.kicad_pcb",
        NATIVE_CASES["padstack"],
        setup="(pcbplotparams (disableapertmacros false) (usegerberextensions true))",
    )
    result = check_mask_to_copper(
        path, POLICY, options=MaskExportOptions(board_plot_params=True), **native_options
    )
    assert result.coverage == "complete", result.reasons
    assert result.passed


@pytest.mark.parametrize(
    "footprint_margin,pad_margin,expected,source",
    [
        (None, None, 0.1, "board:"),
        (0.2, None, 0.2, "footprint:"),
        (0.2, 0, 0, "object:"),
        (0.2, -0.1, -0.1, "object:"),
    ],
)
def test_final_native_expansion_precedence(
    tmp_path, native_options, footprint_margin, pad_margin, expected, source
):
    fp_override = "" if footprint_margin is None else f"(solder_mask_margin {footprint_margin})"
    pad_override = "" if pad_margin is None else f"(solder_mask_margin {pad_margin})"
    body = f"""(footprint "P" (layer "F.Cu") (at 10 10) {fp_override}
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") {pad_override}))"""
    path = _board(tmp_path / "precedence.kicad_pcb", body, setup="(pad_to_mask_clearance .1)")
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert result.passed
    pad = result.geometry_provenance["source_objects"]["00000000-0000-0000-0000-000000000002"]
    assert pad["margin_mm"]["F.Mask"] == expected
    assert pad["margin_source"].startswith(source)
    oracle = read_native_gerber(native_options["artifact_dir"] / "precedence-F_Mask.gbr")
    assert oracle.bounds == pytest.approx(
        (9.5 - expected, 9.5 - expected, 10.5 + expected, 10.5 + expected), abs=0.000005
    )


def test_native_repeated_pad_numbers_do_not_share_owner_exclusion(tmp_path, native_options):
    body = """(footprint "P" (layer "F.Cu") (at 10 10)
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask"))
      (pad "1" smd rect (at .4 0) (size 1 1) (layers "F.Cu" "F.Mask")))"""
    path = _board(tmp_path / "repeated.kicad_pcb", body)
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    assert not result.passed
    first = "00000000-0000-0000-0000-000000000002"
    second = "00000000-0000-0000-0000-000000000003"
    pairs = {(m.opening_uuids, m.conductor_uuid) for m in result.measurements}
    assert ((first,), second) in pairs
    assert ((second,), first) in pairs
    assert all(m.exposed_area_mm2 > 0.59 for m in result.measurements)


#: Issue #10758: U1's grounded thermal land as the public fine-pitch fixture
#: authors it (``_fine_pitch_board(thermal=True)``,
#: tests/test_pour_completion_neck_9424.py) -- 1.00 x 4.00 mm at (118.1875, 110)
#: -- inside a 1.30 x 4.30 mm copper-only pad. The opening is either a second
#: pad "29" with copper and mask, or a separate unnumbered mask-only aperture
#: (#10323). ``form -> the central pad``.
_COPPER_MASK_CENTRAL = "copper_mask_central"
_SEPARATE_APERTURE = "separate_aperture"
_COMPOUND_LAND_FORMS = {
    _COPPER_MASK_CENTRAL: (
        '(pad "29" smd rect (at -1.8125 0) (size 1 4) (layers "F.Cu" "F.Mask") (net 1 "GND")'
        ' (uuid "00000000-0000-0000-0000-0000000000c3"))'
    ),
    _SEPARATE_APERTURE: (
        '(pad "" smd rect (at -1.8125 0) (size 1 4) (layers "F.Mask")'
        ' (uuid "00000000-0000-0000-0000-0000000000c3"))'
    ),
}
#: (segment end x, relation, clearance mm, exposed mm², own-pad entry).
_COMPOUND_LAND_TRACK_ENDS = {
    118.80: ("disjoint", 0.0375, 0.0, False),
    118.65: ("overlap", 0.0, 0.0144605, True),
}
_COMPOUND_LAND_OPENING = "00000000-0000-0000-0000-0000000000c3"
_COMPOUND_LAND_SEGMENT = "00000000-0000-0000-0000-0000000000c4"
_COMPOUND_LAND_RECT_PAD = (
    '(pad "29" smd rect (at -1.8125 0) (size 1.3 4.3) (layers "F.Cu") (net 1 "GND")'
    ' (uuid "00000000-0000-0000-0000-0000000000c8"))'
)
_COMPOUND_LAND_CHAMFER_PAD = (
    '(pad "29" smd roundrect (at -1.8125 0) (size 1.3 4.3) (layers "F.Cu")'
    ' (roundrect_rratio 0) (chamfer_ratio 0.1) (chamfer top_left) (net 1 "GND")'
    ' (uuid "00000000-0000-0000-0000-0000000000c8"))'
)


def _compound_land_board(
    central: str, end_x: float, land_pad: str = _COMPOUND_LAND_RECT_PAD
) -> str:
    """The fixture's U1 with its thermal land in one description, and one track."""
    return f"""(kicad_pcb (version 20241229) (generator "pcbnew")
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user)
        (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "")
      (net 1 "GND")
      (net 2 "V3P3")
      (net 3 "SIG")
      (footprint "Test:FinePitch" (layer "F.Cu") (at 120 110)
        (uuid "00000000-0000-0000-0000-0000000000c1")
        (property "Reference" "U1" (at 0 0) (layer "F.SilkS")
          (uuid "00000000-0000-0000-0000-0000000000c2"))
        (pad "1" smd rect (at 0 -0.65) (size 1.575 0.5) (layers "F.Cu" "F.Mask") (net 2 "V3P3")
          (uuid "00000000-0000-0000-0000-0000000000c5"))
        (pad "2" smd rect (at 0 0) (size 1.575 0.4) (layers "F.Cu" "F.Mask") (net 1 "GND")
          (uuid "00000000-0000-0000-0000-0000000000c6"))
        (pad "3" smd rect (at 0 0.65) (size 1.575 0.5) (layers "F.Cu" "F.Mask") (net 3 "SIG")
          (uuid "00000000-0000-0000-0000-0000000000c7"))
        {land_pad}
        {central})
      (footprint "Test:Backside" (layer "B.Cu") (at 103 93)
        (uuid "00000000-0000-0000-0000-0000000000c9")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu" "B.Mask")
          (uuid "00000000-0000-0000-0000-0000000000ca")))
      (segment (start 120 110) (end {end_x:g} 110) (width 0.15) (layer "F.Cu") (net 1)
        (uuid "{_COMPOUND_LAND_SEGMENT}"))
      (gr_rect (start 100 90) (end 140 130) (stroke (width 0.1) (type default)) (fill none)
        (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000cb"))
    )
    """


@pytest.mark.parametrize("end_x", sorted(_COMPOUND_LAND_TRACK_ENDS))
def test_native_compound_land_and_separate_aperture_are_one_land(tmp_path, native_options, end_x):
    """Issue #10758: how a footprint describes one land does not decide the verdict.

    Both descriptions plot the same four films on the pinned image, so the
    same GND track must measure the same against both, at the issue's two
    track ends: under mask short of the opening, and inside it.
    """
    from shapely.geometry import box

    relation, clearance, area, entry = _COMPOUND_LAND_TRACK_ENDS[end_x]
    opening, segment = (_COMPOUND_LAND_OPENING, _COMPOUND_LAND_SEGMENT)
    films = {}
    profiles = {}
    for form, central in _COMPOUND_LAND_FORMS.items():
        path = tmp_path / f"{form}.kicad_pcb"
        path.write_text(_compound_land_board(central, end_x))
        result = check_mask_to_copper(
            path, default_request_for_manufacturer("jlcpcb").policy, **native_options
        )
        assert result.coverage == "complete", result.reasons
        assert result.passed, result.to_dict()
        measurement = next(
            m for m in result.measurements if m.conductor_uuid == segment and m.owner_ref == "U1/29"
        )
        assert (measurement.opening_uuids, measurement.opening_kind) == ((opening,), "pad:rect")
        assert measurement.relation == relation
        assert measurement.clearance_mm == pytest.approx(clearance, abs=1e-5)
        assert measurement.exposed_area_mm2 == pytest.approx(area, abs=1e-5)
        assert measurement.disposition == "within_own_pad"
        assert measurement.within_own_pad_failed_condition is None
        assert (measurement.owner_net, measurement.owner_nets, measurement.same_net) == (
            "GND",
            ("GND",),
            True,
        )
        assert (measurement.conductor_kind, measurement.conductor_net) == ("segment", "GND")
        assert measurement.own_pad_entry is entry
        findings = [
            v
            for v in assessment_results(result).violations
            if v.rule_id == "mask_to_copper" and segment in v.items and opening in v.items
        ]
        assert len(findings) == 1 and findings[0].severity == "info"
        assert all(
            v.severity == "info"
            for v in assessment_results(result).violations
            if v.rule_id == "mask_to_copper"
        )
        films[form] = {
            layer: read_native_gerber(
                native_options["artifact_dir"] / f"{form}-{layer.replace('.', '_')}.gbr"
            )
            for layer in ("F.Cu", "B.Cu", "F.Mask", "B.Mask")
        }
        profiles[form] = sorted(
            (
                m.relation,
                round(m.clearance_mm, 6),
                round(m.exposed_area_mm2, 6),
                m.disposition,
                m.opening_kind,
                m.conductor_kind,
                m.owner_ref,
                m.owner_nets,
                m.conductor_net,
                m.same_net,
                m.own_pad_entry,
                m.within_own_pad_failed_condition,
            )
            for m in result.measurements
        )
    assert profiles[_COPPER_MASK_CENTRAL] == profiles[_SEPARATE_APERTURE]
    # The films are the issue's: the same land, opening and track on every
    # layer, whichever way the footprint describes the opening.
    land = box(118.1875 - 0.65, 110 - 2.15, 118.1875 + 0.65, 110 + 2.15)
    aperture = box(118.1875 - 0.5, 108, 118.1875 + 0.5, 112)
    for layer in films[_COPPER_MASK_CENTRAL]:
        assert films[_COPPER_MASK_CENTRAL][layer].symmetric_difference(
            films[_SEPARATE_APERTURE][layer]
        ).area == pytest.approx(0.0, abs=1e-9)
    for form in films:
        assert films[form]["F.Cu"].intersection(land).symmetric_difference(land).area == (
            pytest.approx(0.0, abs=1e-7)
        )
        assert films[form]["F.Mask"].intersection(land).symmetric_difference(aperture).area == (
            pytest.approx(0.0, abs=1e-7)
        )
        assert films[form]["F.Cu"].covers(
            LineString([(120, 110), (end_x, 110)]).buffer(0.075, quad_segs=4096)
        )


def test_native_chamfered_compound_land_and_separate_aperture_keep_shape_error(
    tmp_path, native_options
):
    """A chamfered enclosing land fails shape eligibility in both descriptions."""
    opening, segment = (_COMPOUND_LAND_OPENING, _COMPOUND_LAND_SEGMENT)
    films = {}
    profiles = {}
    for form, central in _COMPOUND_LAND_FORMS.items():
        path = tmp_path / f"{form}_chamfer.kicad_pcb"
        path.write_text(_compound_land_board(central, 118.80, _COMPOUND_LAND_CHAMFER_PAD))
        result = check_mask_to_copper(
            path, default_request_for_manufacturer("jlcpcb").policy, **native_options
        )
        assert result.coverage == "complete", result.reasons
        assert not result.passed, result.to_dict()
        measurement = next(
            m for m in result.measurements if m.conductor_uuid == segment and m.owner_ref == "U1/29"
        )
        assert (measurement.opening_uuids, measurement.opening_kind) == ((opening,), "pad:rect")
        assert measurement.clearance_mm == pytest.approx(0.0375, abs=1e-5)
        assert measurement.disposition == "violation"
        assert measurement.within_own_pad_failed_condition == 1
        findings = [
            v
            for v in assessment_results(result).violations
            if v.rule_id == "mask_to_copper" and v.items == (opening, segment)
        ]
        assert len(findings) == 1 and findings[0].severity == "error"
        films[form] = {
            layer: read_native_gerber(
                native_options["artifact_dir"] / f"{form}_chamfer-{layer.replace('.', '_')}.gbr"
            )
            for layer in ("F.Cu", "B.Cu", "F.Mask", "B.Mask")
        }
        profiles[form] = sorted(
            (
                m.relation,
                round(m.clearance_mm, 6),
                round(m.exposed_area_mm2, 6),
                m.disposition,
                m.opening_kind,
                m.conductor_kind,
                m.owner_ref,
                m.owner_nets,
                m.conductor_net,
                m.same_net,
                m.own_pad_entry,
                m.within_own_pad_failed_condition,
            )
            for m in result.measurements
        )
    assert profiles[_COPPER_MASK_CENTRAL] == profiles[_SEPARATE_APERTURE]
    for layer in films[_COPPER_MASK_CENTRAL]:
        assert films[_COPPER_MASK_CENTRAL][layer].symmetric_difference(
            films[_SEPARATE_APERTURE][layer]
        ).area == pytest.approx(0.0, abs=1e-9)


def _reinforced_board_with_foreign_copper(tmp_path):
    """Board whose wire strip was laid by production ``pcb reinforce``, plus foreign copper.

    ``PWR`` carries one B.Cu run that ``pcb reinforce`` anchors and strips. A
    0.1 mm mask margin makes the far-side (F.Mask) anchor opening reach past the
    via pad, and an ``OTHER`` F.Cu trace just outside that pad lands in it.
    Returns ``(board_path, production_records)``; the sidecar is removed so the
    caller decides which records to hand the checker.
    """
    import argparse

    from kicad_tools.cli.commands.pcb import run_pcb_command
    from kicad_tools.pcb.reinforcement_sidecar import load_wires, sidecar_path
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=60, height=40, center=False)
    pcb.add_trace((10.0, 20.0), (50.0, 20.0), width=0.5, layer="B.Cu", net="PWR")
    pcb.add_trace((10.0, 24.0), (50.0, 24.0), width=0.25, layer="B.Cu", net="OTHER")
    path = tmp_path / "reinforced.kicad_pcb"
    pcb.save(path)
    args = argparse.Namespace(
        pcb_command="reinforce",
        pcb=str(path),
        net="PWR",
        wire_gauge=16,
        layer=None,
        output=None,
        format="text",
        dry_run=False,
    )
    assert run_pcb_command(args) == 0
    production = load_wires(sidecar_path(path))
    sidecar_path(path).unlink()
    board = PCB.load(str(path))
    board.add_trace((8.0, 21.1), (16.0, 21.1), width=0.2, layer="F.Cu", net="OTHER")
    board.save(path)
    path.write_text(
        path.read_text().replace("(pad_to_mask_clearance 0)", "(pad_to_mask_clearance 0.1)")
    )
    return path, production


def test_native_adopted_records_match_production_records_end_to_end(tmp_path, native_options):
    """``pcb reinforce --adopt`` records drive ``check_mask_to_copper`` like production ones (#9443).

    The two halves of #9419 were only tested apart. Here one real native
    export is judged three ways: with no records, with the records production
    ``pcb reinforce`` wrote, and with the records ``--adopt`` reads back from
    the same board after the sidecar is gone. Adopted records set a leg's ends
    to the strip chain's ends rather than the track's, so this pins that the
    difference changes no attribution: same-net copper stays excused and the
    different-net copper in the far-side opening stays an error.
    """
    import argparse

    from kicad_tools.cli.commands.pcb import run_pcb_command
    from kicad_tools.pcb.reinforcement_sidecar import load_wires, sidecar_path

    path, production = _reinforced_board_with_foreign_copper(tmp_path)
    adopt = argparse.Namespace(
        pcb_command="reinforce",
        pcb=str(path),
        net=None,
        adopt=True,
        wire_gauge=16,
        layer=None,
        output=None,
        format="text",
        dry_run=False,
    )
    assert run_pcb_command(adopt) == 0
    adopted = load_wires(sidecar_path(path))
    assert len(adopted) == len(production) == 1
    assert adopted[0]["status"] == "adopted"
    assert adopted[0]["anchors"] == production[0]["anchors"]
    # The divergence this test exists to neutralise: adopted legs end at the
    # strip chain's ends, production legs at the track's. Without this the
    # comparison below could go vacuous unnoticed (#9457).
    assert (adopted[0]["leg_start"], adopted[0]["leg_end"]) != (
        production[0]["leg_start"],
        production[0]["leg_end"],
    )

    def run(label, records):
        options = dict(native_options, artifact_dir=native_options["artifact_dir"] / label)
        result = check_mask_to_copper(path, POLICY, reinforce_wires=records, **options)
        assert result.coverage == "complete", result.reasons
        return result

    def profile(result):
        return sorted(
            (m.conductor_uuid, m.mask_side, m.conductor_net, m.disposition, m.exposed_area_mm2)
            for m in result.measurements
        )

    bare = run("bare", [])
    from_production = run("production", production)
    from_adopt = run("adopted", adopted)

    # Without any record the strip's own-net copper is an error, so the
    # records are what the other two runs are being judged on.
    assert any(m.disposition == "violation" and m.conductor_net == "PWR" for m in bare.measurements)
    # Different-net copper in a far-side opening survives both record sources.
    for result in (from_production, from_adopt):
        errors = [m for m in result.measurements if m.disposition == "violation"]
        assert {(m.conductor_net, m.mask_side) for m in errors} == {("OTHER", "F.Mask")}
        assert {m.disposition for m in result.measurements if m.conductor_net == "PWR"} == {
            "within_reinforce_run"
        }
        assert not result.passed
    # Same measurements, same dispositions: adopted records are interchangeable.
    assert profile(from_adopt) == profile(from_production)


def test_actual_native_cli_serializes_exposure_and_report_binding(tmp_path, native_options, capsys):
    from kicad_tools.cli.check_cmd import main
    from kicad_tools.drc.report import DRCReport

    body = """(footprint "P" (layer "F.Cu") (at 10 10)
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")))
      (segment (start 10.58 9) (end 10.58 11) (width .1) (layer "F.Cu") (net 0)
       (uuid "00000000-0000-0000-0000-000000000099"))"""
    path = _board(tmp_path / "cli.kicad_pcb", body, setup="(pad_to_mask_clearance .1)")
    config = tmp_path / "request.json"
    config.write_text(
        json.dumps(
            {
                "schema": "kct.mask-copper-request.v1",
                "policy": POLICY.to_dict(),
                "native": {
                    key: str(value) if isinstance(value, Path) else value
                    for key, value in native_options.items()
                },
            }
        )
    )
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                str(path),
                "--drc-only",
                "--only",
                "mask_to_copper",
                "--mask-copper-config",
                str(config),
                "--format",
                "json",
                "--output",
                str(report_path),
            ]
        )
        == 2
    )
    stdout = json.loads(capsys.readouterr().out)
    assessment = stdout["mask_copper_assessments"][0]
    assert assessment["coverage"] == "complete"
    assert not stdout["summary"]["passed"]
    assert assessment["measurements"][0]["exposed_area_mm2"] > 0
    report = DRCReport.load(report_path)
    assert not report.passed
    assert json.loads(json.dumps(report.mask_copper_assessments[0].to_dict())) == assessment


@pytest.mark.parametrize("defect", ["missing", "duplicate"])
def test_final_native_identity_defects_cannot_pass(tmp_path, native_options, defect):
    body = """(footprint "P" (layer "F.Cu") (at 10 10)
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")))"""
    path = _board(tmp_path / "identity.kicad_pcb", body)
    raw = path.read_text()
    pad_uuid = "00000000-0000-0000-0000-000000000002"
    if defect == "duplicate":
        raw = raw.replace(pad_uuid, "00000000-0000-0000-0000-000000000001")
    else:
        raw = raw.replace(f'(uuid "{pad_uuid}")', "")
    path.write_text(raw)
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "incomplete"
    assert not result.passed
    assert any(
        "uuid" in reason.lower() or "identity" in reason.lower() for reason in result.reasons
    ), result.reasons


@pytest.mark.parametrize("covered_by_pad", [False, True])
def test_uninventoried_native_target_cannot_hide_in_copper_union(
    tmp_path, native_options, covered_by_pad
):
    identity = "00000000-0000-0000-0000-000000000099"
    pad = """(footprint "P" (layer "F.Cu") (at 10 10)
      (pad "1" smd rect (at 0 0) (size 4 4) (layers "F.Cu" "F.Mask")))"""
    target = f'''(target plus (at 10 10) (size 1) (width .1)
      (layer "F.Cu") (uuid "{identity}"))'''
    path = _board(tmp_path / "target.kicad_pcb", (pad if covered_by_pad else "") + target)
    before = path.read_bytes()
    result = check_mask_to_copper(path, POLICY, **native_options)
    # The target-only parameter proves this native object really plots copper;
    # the covered parameter prevents union parity from hiding its omission.
    copper = read_native_gerber(native_options["artifact_dir"] / "target-F_Cu.gbr")
    assert copper.area > 0
    assert path.read_bytes() == before
    assert result.coverage == "incomplete", result.to_dict()
    assert not result.passed
    assert any(identity in reason and "uninventoried" in reason for reason in result.reasons)


# ---------------------------------------------------------------------------
# Interpreter resolution and worker-launch wiring (Issue #8946), hermetic:
# the native export and the worker subprocess are faked, so the command
# plumbing is exercised on every host without any KiCad installation.
# ---------------------------------------------------------------------------

_PAD_BODY = """(footprint "P1" (layer "F.Cu")
      (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0)
        (layers "*.Cu" "*.Mask")))"""

_QUALIFIED_VERSION = "10.0.6"


def _fake_native_launch(monkeypatch, tmp_path, native_version=_QUALIFIED_VERSION):
    """Fake the export and the worker subprocess; capture the worker argv.

    Returns ``(board, seen)`` where ``seen["cmd"]`` is the argv the native
    per-object worker was launched with and the output file it was told to
    write has been filled with a well-formed qualified payload.
    """
    import subprocess

    from kicad_tools.validate import mask_copper_geometry as mcg
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry
    from tests.test_mask_export_geometry import _board

    board = _board(tmp_path / "board.kicad_pcb", _PAD_BODY)
    digest = "a" * 64
    monkeypatch.setattr(
        mcg,
        "inspect_exported_mask_geometry",
        lambda *a, **k: ExportedMaskGeometry(
            source_sha256=digest,
            project_sha256=None,
            rules_sha256=None,
            native_version=native_version,
            export_identity={},
        ),
    )
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        Path(cmd[-1]).write_text(
            json.dumps(
                {
                    "schema": "kct.native-mask-objects.v1",
                    "source_sha256": digest,
                    "native_version": native_version,
                    "errors": [],
                    "objects": {},
                    "max_error_mm": 0.0,
                }
            )
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mcg.subprocess, "run", fake_run)
    return board, seen


def _forbid_discovery(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("discovery must not run when the command is already resolved")

    monkeypatch.setattr("kicad_tools.zones.placement_fill.find_kicad_python", fail)


def test_native_worker_launches_under_explicit_command(monkeypatch, tmp_path):
    """An explicit native_python_command wins unchanged, and provenance records it."""
    from kicad_tools.validate.mask_copper_geometry import (
        inspect_attributed_mask_geometry,
    )

    board, seen = _fake_native_launch(monkeypatch, tmp_path)
    _forbid_discovery(monkeypatch)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    command = ["/explicit/python3", "-I"]
    result = inspect_attributed_mask_geometry(
        board, native_python_command=command, scratch_dir=tmp_path
    )
    assert seen["cmd"][:2] == command
    # Executed argv is untouched; the recorded form is host-independent (#9055).
    assert result.provenance["native_python_command"] == ["python3"]


def test_native_worker_launches_in_pinned_container(monkeypatch, tmp_path):
    """With KCT_KICAD_DOCKER=1 the worker runs as --entrypoint python3 in the image.

    One bind of the stage directory makes the staged worker, board, request
    and output all visible at their host paths; the config home is the pinned
    process-shared one.
    """
    from kicad_tools.validate.mask_copper_geometry import (
        inspect_attributed_mask_geometry,
    )

    board, seen = _fake_native_launch(monkeypatch, tmp_path)
    _forbid_discovery(monkeypatch)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    monkeypatch.setattr(
        "kicad_tools.validate.mask_copper_geometry.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.process_config_home", lambda: cfg)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain._synced_model_dir", lambda: None)
    result = inspect_attributed_mask_geometry(board, scratch_dir=tmp_path)
    cmd = seen["cmd"]
    entry = cmd.index("--entrypoint")
    assert cmd[entry + 1] == "python3"
    stage = Path(cmd[-1]).parent
    assert f"{stage}:{stage}" in cmd
    assert f"KICAD_CONFIG_HOME={cfg}" in cmd
    # Executed argv keeps every mount; the recorded form drops them all and
    # keeps only the pinned image and the entrypoint (#9055).
    from kicad_tools.cli.kicad_toolchain import docker_image

    assert result.provenance["native_python_command"] == [
        "docker",
        "run",
        docker_image(),
        "python3",
    ]
    assert [Path(p).parent for p in cmd[-4:]] == [stage] * 4


def test_recorded_provenance_is_stable_across_stage_dirs(monkeypatch, tmp_path):
    """Two docker runs with different temp dirs record identical bytes (#9055).

    Per-run stage mounts and config homes must not reach the recorded
    provenance, so neither the provenance dict nor the ``export_profile_sha256``
    binding hash (which folds it in) may vary between runs.
    """
    from kicad_tools.cli.kicad_toolchain import docker_image
    from kicad_tools.validate.mask_copper import source_binding
    from kicad_tools.validate.mask_copper_geometry import (
        inspect_attributed_mask_geometry,
    )

    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    monkeypatch.setattr(
        "kicad_tools.validate.mask_copper_geometry.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain._synced_model_dir", lambda: None)
    provenance = []
    bindings = []
    for run in ("stage-one", "stage-two"):
        scratch = tmp_path / run
        scratch.mkdir()
        cfg = scratch / "cfg"
        cfg.mkdir()
        monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.process_config_home", lambda: cfg)
        board, _ = _fake_native_launch(monkeypatch, tmp_path / run)
        _forbid_discovery(monkeypatch)
        result = inspect_attributed_mask_geometry(board, scratch_dir=scratch)
        assert result.provenance["native_python_command"] == [
            "docker",
            "run",
            docker_image(),
            "python3",
        ]
        provenance.append(result.provenance)
        bindings.append(source_binding(result).export_profile_sha256)
    assert provenance[0] == provenance[1]
    assert bindings[0] == bindings[1]


def test_native_worker_discovers_pcbnew_interpreter(monkeypatch, tmp_path):
    """Without an explicit command or docker, discovery probes a plain pcbnew import."""
    from kicad_tools.validate.mask_copper_geometry import (
        inspect_attributed_mask_geometry,
    )

    board, seen = _fake_native_launch(monkeypatch, tmp_path)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: False)
    probes = []

    def fake_find(probe):
        probes.append(probe)
        return Path("/opt/kicad/bin/python3")

    monkeypatch.setattr("kicad_tools.zones.placement_fill.find_kicad_python", fake_find)
    result = inspect_attributed_mask_geometry(board, scratch_dir=tmp_path)
    assert seen["cmd"][0] == "/opt/kicad/bin/python3"
    assert probes == ["import pcbnew"]
    # Recorded form keeps only the executable name (#9055); execution unchanged.
    assert result.provenance["native_python_command"] == ["python3"]


def test_unqualified_discovered_interpreter_still_fails_version_binding(monkeypatch, tmp_path):
    """A weak pcbnew-only probe never widens what a report can claim."""
    from kicad_tools.validate.mask_copper_geometry import (
        inspect_attributed_mask_geometry,
    )

    board, seen = _fake_native_launch(monkeypatch, tmp_path, native_version="9.0.1")
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: False)
    monkeypatch.setattr(
        "kicad_tools.zones.placement_fill.find_kicad_python",
        lambda probe: Path("/opt/old/bin/python3"),
    )
    result = inspect_attributed_mask_geometry(board, scratch_dir=tmp_path)
    assert any("qualified KiCad plot profile" in e for e in result.errors)


def test_resolve_native_python_explicit_wins(monkeypatch, tmp_path):
    from kicad_tools.validate.mask_copper_geometry import (
        _resolve_native_python_command,
    )

    _forbid_discovery(monkeypatch)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    assert _resolve_native_python_command(["/explicit/python3"], tmp_path) == (
        ["/explicit/python3"],
        None,
    )


def test_resolve_native_python_container_argv(monkeypatch, tmp_path):
    from kicad_tools.validate.mask_copper_geometry import (
        _resolve_native_python_command,
    )

    _forbid_discovery(monkeypatch)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    monkeypatch.setattr(
        "kicad_tools.validate.mask_copper_geometry.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.process_config_home", lambda: cfg)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain._synced_model_dir", lambda: None)
    command, reason = _resolve_native_python_command(None, tmp_path / "stage")
    assert reason is None
    entry = command.index("--entrypoint")
    assert command[entry + 1] == "python3"
    assert f"{tmp_path / 'stage'}:{tmp_path / 'stage'}" in command
    assert f"KICAD_CONFIG_HOME={cfg}" in command


def test_resolve_native_python_container_needs_docker_binary(monkeypatch, tmp_path):
    """KCT_KICAD_DOCKER=1 without a docker executable falls back to discovery."""
    import kicad_tools.validate.mask_copper_geometry as mcg

    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: True)
    monkeypatch.setattr(mcg.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        "kicad_tools.zones.placement_fill.find_kicad_python",
        lambda probe: Path("/found/python3"),
    )
    assert mcg._resolve_native_python_command(None, tmp_path) == (
        ["/found/python3"],
        None,
    )


def test_resolve_native_python_unavailable_reason_names_the_fix(monkeypatch, tmp_path):
    from kicad_tools.validate.mask_copper_geometry import (
        _resolve_native_python_command,
    )

    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: False)
    monkeypatch.setattr("kicad_tools.zones.placement_fill.find_kicad_python", lambda probe: None)
    command, reason = _resolve_native_python_command(None, tmp_path)
    assert command is None
    assert "ModuleNotFoundError" not in reason
    assert "native_python_command" in reason
    assert "KCT_KICAD_DOCKER" in reason
    assert "Install KiCad" in reason


# ---------------------------------------------------------------------------
# A refilled pour pinch must repair, not drop the zone (Issue #9072)
# ---------------------------------------------------------------------------

#: Board 05's refilled GND pours hand the reader ring-self-intersecting fills:
#: the outline walks a zero-width neck out and back over the same segment (the
#: real F.Cu region traverses y=92.449496 from x=176.035 to x=177.35 twice,
#: vertices 8469/8470 and 8541/8542), which shapely rejects as
#: ``Ring Self-intersection`` even though the fill's area is unambiguous.
#: This is the same topology scaled down: a lower slab and a finger joined
#: through the doubled corridor, area 4 x 2 + 2 x 2 = 12.
_POUR_PINCH = [
    [0, 0],
    [4, 0],
    [4, 2],
    [1, 2],
    [3, 2],
    [3, 4],
    [1, 4],
    [1, 2],
    [0, 2],
    [0, 0],
]

_ZONE_BODY = """(zone (net 0) (net_name "GND") (layer "F.Cu") (hatch edge .5)
  (connect_pads (clearance .2)) (min_thickness .1) (filled_areas_thickness no) (fill yes)
  (polygon (pts (xy 10 10) (xy 14 10) (xy 14 13) (xy 10 13)))
  (filled_polygon (layer "F.Cu") (pts (xy 10 10) (xy 14 10) (xy 14 13) (xy 10 13))))"""


def test_refilled_zone_fill_pinch_repairs_instead_of_dropping(monkeypatch, tmp_path):
    """A pinched zone fill keeps its layer geometry and the assessment complete.

    The extraction used to drop the whole layer for such a zone
    (``invalid native object polygon``) and then flag the per-object/full-layer
    mismatch, capping every board 05 finding at a provisional warning.

    The fake export supplies the full-layer unions for both copper layers, so
    the per-object/full-layer comparison actually executes: the ``material
    mismatch`` assertion pins the repaired geometry against the layer union
    (falsifiable via a wrong union), and ``B.Cu`` being present but empty must
    not false-positive.
    """
    from shapely.validation import explain_validity

    from kicad_tools.validate.gerber_geometry import repair_self_touching_polygon
    from kicad_tools.validate.mask_copper_geometry import inspect_attributed_mask_geometry

    pinched = Polygon(_POUR_PINCH)
    assert not pinched.is_valid
    assert "Ring Self-intersection" in explain_validity(pinched)
    repaired = repair_self_touching_polygon(pinched)
    assert repaired is not None and repaired.is_valid
    assert repaired.area == pytest.approx(12.0)

    zone_uuid = str(uuid.UUID(int=1))
    board = _board(tmp_path / "board.kicad_pcb", _ZONE_BODY)
    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: False)
    digest = "a" * 64

    import subprocess

    from kicad_tools.validate import mask_copper_geometry as mcg
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    monkeypatch.setattr(
        mcg,
        "inspect_exported_mask_geometry",
        lambda *a, **k: ExportedMaskGeometry(
            source_sha256=digest,
            project_sha256=None,
            rules_sha256=None,
            native_version=_QUALIFIED_VERSION,
            export_identity={},
            # Full-layer unions consistent with the repaired payload: F.Cu is
            # the extraction's own repair product, B.Cu is authored empty.
            # Without these, layers defaults to {} and the per-object/full-layer
            # comparison skips both layers, leaving the "material mismatch"
            # assertion below vacuous (issue #9103).
            layers={"F.Cu": repaired, "B.Cu": Polygon()},
        ),
    )

    def fake_run(cmd, **kw):
        Path(cmd[-1]).write_text(
            json.dumps(
                {
                    "schema": "kct.native-mask-objects.v1",
                    "source_sha256": digest,
                    "native_version": _QUALIFIED_VERSION,
                    "errors": [],
                    "max_error_mm": 0.0,
                    "objects": {
                        zone_uuid: {
                            "kind": "ZONE",
                            "net": "GND",
                            "margin_mm": {},
                            "layers": {"F.Cu": [{"shell": _POUR_PINCH, "holes": []}]},
                        }
                    },
                }
            )
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mcg.subprocess, "run", fake_run)
    result = inspect_attributed_mask_geometry(
        board, native_python_command=["/host/python3"], scratch_dir=tmp_path
    )
    assert not [e for e in result.errors if "invalid native object polygon" in e], result.errors
    assert not [e for e in result.errors if "material mismatch" in e], result.errors
    geometry = result.objects[zone_uuid]["layers_geometry"]["F.Cu"]
    assert geometry.is_valid
    assert geometry.area == pytest.approx(12.0)


def test_replot_summary_matches_only_identical_zip_members(tmp_path):
    from zipfile import ZipFile

    from kicad_tools.cli.runner import find_kicad_cli
    from kicad_tools.validate.mask_copper import assess_attributed_geometry
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import inspect_exported_mask_geometry

    if find_kicad_cli() is None:
        pytest.skip("KiCad CLI required to capture the Gerber files")
    path = _board(tmp_path / "near.kicad_pcb", NATIVE_CASES["merged"])
    artifact = tmp_path / "plot"
    export = inspect_exported_mask_geometry(path, artifact_dir=artifact)
    assert export.complete, export.unsupported
    result = assess_attributed_geometry(AttributedMaskGeometry(export), POLICY)
    summary = result.to_dict()["nominal_exposure"]
    assert summary["artwork_source"] == "internal_replot"
    hashes = {k: v for face in summary["faces"].values() for k, v in face["gerber_sha256"].items()}
    assert set(hashes) == {"F.Mask", "F.Cu", "B.Mask", "B.Cu"}
    for changed in (None, "F.Cu"):
        archive = tmp_path / "outgoing.zip"
        with ZipFile(archive, "w") as z:
            for layer in hashes:
                name = f"near-{layer.replace('.', '_')}.gbr"
                data = (artifact / name).read_bytes()
                z.writestr(name, data + (b"\n" if layer == changed else b""))
        with ZipFile(archive) as z:
            mismatches = {
                layer
                for layer, expected in hashes.items()
                if hashlib.sha256(z.read(f"near-{layer.replace('.', '_')}.gbr")).hexdigest()
                != expected
            }
        assert mismatches == ({changed} if changed else set())


# ---------------------------------------------------------------- solder lands (#11294)
#
# A hand-formed PGND wire ends on J1/2, a paste-free 4.411 x 2.000 mm land
# (copper and mask) that a same-net trace passes through; J1/3 is the same
# shape, undeclared. Explicit UUIDs: footprint a1, reference a2, pads a3-a5,
# traces a6-a7, foreign trace a8, edge a9, strip b1, foreign-under pad b2.

_LAND_FOOTPRINT = "00000000-0000-0000-0000-0000000000a1"
_LAND_TERMINAL = "00000000-0000-0000-0000-0000000000a3"
_LAND_PAD = "00000000-0000-0000-0000-0000000000a4"
_LAND_CONTROL = "00000000-0000-0000-0000-0000000000a5"
_LAND_THROUGH = "00000000-0000-0000-0000-0000000000a6"
_CONTROL_THROUGH = "00000000-0000-0000-0000-0000000000a7"
_LAND_FOREIGN = "00000000-0000-0000-0000-0000000000a8"
_LAND_STRIP = "00000000-0000-0000-0000-0000000000b1"
_LAND_FOREIGN_UNDER = "00000000-0000-0000-0000-0000000000b2"

#: The declared contact: J1/2's own 4.411 x 2.000 mm land at (100, 106).
_LAND_CONTACT = [
    {"x": 97.7945, "y": 105.0},
    {"x": 102.2055, "y": 105.0},
    {"x": 102.2055, "y": 107.0},
    {"x": 97.7945, "y": 107.0},
]


def _solder_land_board(land_layers='"F.Cu" "F.Mask"', land_net=1, margin="", extra=""):
    """The land board. *extra* appends board-level objects (UUIDs b1, b2).

    *land_net* is the land's net number with its board name; pcbnew resolves
    a pad's net by number and name together, and connectivity re-homes a
    track that lies on a pad to that pad's net, so foreign copper under the
    land has to be a pad of another footprint.
    """
    land_net_name = {1: "PGND", 2: "OTHER"}[land_net]
    return f"""(kicad_pcb (version 20241229) (generator "pcbnew")
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user)
        (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "PGND") (net 2 "OTHER")
      (footprint "Test:WireLand" (layer "F.Cu") (at 100 100)
        (uuid "{_LAND_FOOTPRINT}")
        (property "Reference" "J1" (at 0 -6) (layer "F.SilkS")
          (uuid "00000000-0000-0000-0000-0000000000a2"))
        (pad "1" thru_hole circle (at 0 -2) (size 2.2 2.2) (drill 1.4) (layers "*.Cu" "*.Mask")
          (net 1 "PGND") (uuid "{_LAND_TERMINAL}"))
        (pad "2" smd rect (at 0 6) (size 4.411 2) (layers {land_layers}) (net {land_net} "{land_net_name}")
          {margin} (uuid "{_LAND_PAD}"))
        (pad "3" smd rect (at 0 12) (size 4.411 2) (layers "F.Cu" "F.Mask") (net 1 "PGND")
          (uuid "{_LAND_CONTROL}")))
      (segment (start 100 102) (end 100 109) (width 0.5) (layer "F.Cu") (net 1)
        (uuid "{_LAND_THROUGH}"))
      (segment (start 100 110) (end 100 115) (width 0.5) (layer "F.Cu") (net 1)
        (uuid "{_CONTROL_THROUGH}"))
      (segment (start 94 104) (end 94 108) (width 0.4) (layer "F.Cu") (net 2)
        (uuid "{_LAND_FOREIGN}"))
      {extra}
      (gr_rect (start 90 95) (end 110 120) (stroke (width 0.1) (type default)) (fill none)
        (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000a9"))
    )
    """


def _solder_land_record(lands="default", **overrides):
    """One PGND wire record from the terminal hole, declaring J1/2 as its land."""
    record = {
        "net": "PGND",
        "layer": "F.Cu",
        "kind": "track",
        "path": "PGND_BUS",
        "paths": ["PGND_BUS"],
        "leg_start": {"x": 100.0, "y": 98.0},
        "leg_end": {"x": 100.0, "y": 106.0},
        "anchors": [{"x": 100.0, "y": 98.0}],
        "length_mm": 8.0,
        "straight_line_mm": 8.0,
        "wire_gauge_awg": 16,
        "bare_diameter_mm": 1.291,
        "mask_opening": None,
        "status": "full",
        "reason": "",
    }
    if lands == "default":
        lands = [
            {
                "ref": "J1",
                "pad": "2",
                "contact": [dict(p) for p in _LAND_CONTACT],
                "tail": {"points": [{"x": 100.0, "y": 106.0}, {"x": 106.0, "y": 106.0}]},
            }
        ]
    if lands is not None:
        record["lands"] = lands
    record.update(overrides)
    return record


def _land_board(tmp_path, name="land", **board):
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(_solder_land_board(**board))
    return path


def _solder_land_audit(result):
    entries = [e for e in result.intent_audit if e.get("kind") == "solder_land"]
    assert len(entries) == 1, result.intent_audit
    return entries[0]


def _solder_land_findings(result):
    return [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper_solder_land"
    ]


def _on_opening(result, uuid):
    return [m for m in result.measurements if uuid in m.opening_uuids]


@pytest.mark.parametrize("mfr", ["jlcpcb", "jlcpcb-tier1"])
def test_native_declared_land_verifies_and_clears_only_its_routing(tmp_path, native_options, mfr):
    """The land's opening is 8.822 mm², fully backed, and its trace is info (#11294).

    Standard and Tier 1 policies read the same declaration: J1/2's pass-through
    trace is measured and kept as info naming the land and run, while J3 -- the
    same shape, undeclared -- keeps its ordinary error.
    """
    path = _land_board(tmp_path)
    policy = default_request_for_manufacturer(mfr).policy
    result = check_mask_to_copper(
        path, policy, reinforce_wires=[_solder_land_record()], **native_options
    )
    assert result.coverage == "complete", result.reasons
    audit = _solder_land_audit(result)
    assert audit["accepted"] is True, audit
    assert audit["land"] == "pad:J1/2"
    assert audit["pad_uuid"] == _LAND_PAD
    assert audit["opening_area_mm2"] == pytest.approx(8.822, abs=1e-6)
    assert audit["unsupported_area_mm2"] == pytest.approx(0.0, abs=1e-6)
    assert audit["foreign_copper_clearance_mm"] == pytest.approx(99.3545 - 94.2, abs=1e-6)
    assert audit["mask_web_mm"] == pytest.approx(4.0, abs=1e-6)
    assert audit["paste_free"] is True
    assert audit["tail_on_land"] is True
    (land,) = _on_opening(result, _LAND_PAD)
    assert land.conductor_uuid == _LAND_THROUGH
    assert land.disposition == "within_solder_land"
    assert land.relation == "overlap"
    assert land.exposed_area_mm2 == pytest.approx(1.0, abs=1e-6)
    assert land.exposed_beyond_owner_mm2 == pytest.approx(0.0, abs=1e-6)
    assert land.owner_land == "pad:J1/2"
    assert land.owner_run == "PGND_BUS"
    (control,) = _on_opening(result, _LAND_CONTROL)
    assert control.conductor_uuid == _CONTROL_THROUGH
    assert control.disposition == "violation"
    assert control.owner_land is None
    assert not result.passed
    (finding,) = _solder_land_findings(result)
    assert finding.severity == "info"
    assert "Solder land pad:J1/2 (reinforce run PGND_BUS) verified" in finding.message
    assert "opening 8.822 mm² within the declared contact" in finding.message
    assert "unsupported 0 mm²" in finding.message
    assert "paste-free" in finding.message and "tail on land" in finding.message


def test_native_land_without_declaration_keeps_the_ordinary_error(tmp_path, native_options):
    path = _land_board(tmp_path)
    result = check_mask_to_copper(
        path, POLICY, reinforce_wires=[_solder_land_record(None)], **native_options
    )
    assert result.coverage == "complete", result.reasons
    (land,) = _on_opening(result, _LAND_PAD)
    assert land.disposition == "violation"
    assert land.exposed_beyond_owner_mm2 == pytest.approx(0.0, abs=1e-6)
    assert land.beside_owner_excess_mm2 > 0
    assert land.within_own_pad_failed_condition == 4
    assert land.owner_land is None
    assert not _solder_land_findings(result)
    assert not any(e.get("kind") == "solder_land" for e in result.intent_audit)


_LAND_DEFECTS = {
    # (board kwargs, record lands, expected reason fragment)
    "widen": (
        {"margin": "(solder_mask_margin 0.2)"},
        "default",
        "exceeds its declared contact",
    ),
    "paste": ({"land_layers": '"F.Cu" "F.Paste" "F.Mask"'}, "default", "paste layer F.Paste"),
    "foreign_under": (
        {
            "extra": (
                '(footprint "Test:Foreign" (layer "F.Cu") (at 100 106)'
                ' (uuid "00000000-0000-0000-0000-0000000000b3")'
                ' (property "Reference" "J2" (at 0 0) (layer "F.SilkS")'
                ' (uuid "00000000-0000-0000-0000-0000000000b4"))'
                ' (pad "1" smd rect (at 0 0) (size 1 1.5) (layers "F.Cu" "F.Mask") (net 2 "OTHER")'
                f' (uuid "{_LAND_FOREIGN_UNDER}")))'
            )
        },
        "default",
        "exposes copper not on net PGND",
    ),
    "bridge": (
        {
            "extra": (
                f"(gr_line (start 102.2055 106) (end 110 106) (stroke (width 1) (type solid))"
                f' (layer "F.Mask") (uuid "{_LAND_STRIP}"))'
            )
        },
        "default",
        "bridged to another opening",
    ),
    "net_mismatch": ({"land_net": 2}, "default", "is on net OTHER"),
    "tail_off": (
        {},
        [
            {
                "ref": "J1",
                "pad": "2",
                "contact": [dict(p) for p in _LAND_CONTACT],
                "tail": {"points": [{"x": 110.0, "y": 106.0}, {"x": 114.0, "y": 106.0}]},
            }
        ],
        "does not terminate on the land",
    ),
    "stale": ({}, [{"ref": "J9", "pad": "2"}], "no native pad J9/2"),
}


@pytest.mark.parametrize("defect", sorted(_LAND_DEFECTS))
def test_native_refuted_land_declaration_clears_nothing(tmp_path, native_options, defect):
    """One property at a time: the declaration is refuted with its reason (#11294)."""
    board, lands, reason = _LAND_DEFECTS[defect]
    path = _land_board(tmp_path, defect, **board)
    result = check_mask_to_copper(
        path, POLICY, reinforce_wires=[_solder_land_record(lands)], **native_options
    )
    assert result.coverage == "complete", result.reasons
    audit = _solder_land_audit(result)
    assert audit["accepted"] is False, audit
    assert reason in audit["reason"]
    assert audit["physical_defect"] is (defect not in ("net_mismatch", "tail_off", "stale"))
    on_land = _on_opening(result, _LAND_PAD)
    assert on_land and all(m.disposition == "violation" for m in on_land)
    assert all(m.owner_land is None for m in on_land)
    assert not result.passed
    (finding,) = _solder_land_findings(result)
    assert finding.severity == ("error" if audit["physical_defect"] else "warning")
    assert "its ordinary mask_to_copper findings stand" in finding.message


def test_native_worker_reports_paste_layers_as_positive_evidence(tmp_path, native_options):
    """``paste_layers`` is reported per pad, so an empty list is evidence (#11294)."""
    from kicad_tools.validate.mask_copper_geometry import inspect_attributed_mask_geometry

    path = _land_board(tmp_path, "paste", land_layers='"F.Cu" "F.Paste" "F.Mask"')
    geometry = inspect_attributed_mask_geometry(path, **native_options)
    assert not geometry.errors, geometry.errors
    assert geometry.objects[_LAND_PAD]["paste_layers"] == ["F.Paste"]
    assert geometry.objects[_LAND_CONTROL]["paste_layers"] == []
    assert geometry.objects[_LAND_TERMINAL]["paste_layers"] == []
    assert geometry.objects[_LAND_THROUGH]["paste_layers"] is None
    # With paste on the contact the declaration is refuted, not excused.
    result = check_mask_to_copper(
        path, POLICY, reinforce_wires=[_solder_land_record()], **native_options
    )
    assert _solder_land_audit(result)["paste_free"] is False


def test_native_land_cli_reports_the_land_under_jlcpcb(tmp_path, native_options, capsys):
    """``kct check <board> --mfr jlcpcb --format json`` reads the sidecar's land."""
    from kicad_tools.cli.check_cmd import main

    path = _land_board(tmp_path, "cli")
    path.with_name(path.name + ".reinforcement.json").write_text(
        json.dumps({"version": 1, "wires": [_solder_land_record()]})
    )
    for mfr in ("jlcpcb", "jlcpcb-tier1"):
        capsys.readouterr()
        assert (
            main(
                [
                    str(path),
                    "--drc-only",
                    "--only",
                    "mask_to_copper",
                    "--mfr",
                    mfr,
                    "--format",
                    "json",
                ]
            )
            == 2
        )
        data = json.loads(capsys.readouterr().out)
        assessment = data["mask_copper_assessments"][0]
        assert assessment["coverage"] == "complete", assessment["reasons"]
        audit = [e for e in assessment["intent_audit"] if e.get("kind") == "solder_land"]
        assert len(audit) == 1 and audit[0]["accepted"] is True
        assert audit[0]["opening_area_mm2"] == pytest.approx(8.822, abs=1e-6)
        assert audit[0]["unsupported_area_mm2"] == pytest.approx(0.0, abs=1e-6)
        land = [m for m in assessment["measurements"] if m["opening_uuids"] == [_LAND_PAD]]
        assert [m["disposition"] for m in land] == ["within_solder_land"]
        assert land[0]["owner_land"] == "pad:J1/2"
        assert land[0]["owner_run"] == "PGND_BUS"
        control = [m for m in assessment["measurements"] if m["opening_uuids"] == [_LAND_CONTROL]]
        assert [m["disposition"] for m in control] == ["violation"]
        lands = [v for v in data["violations"] if v["rule_id"] == "mask_to_copper_solder_land"]
        assert [v["severity"] for v in lands] == ["info"]
        # Its own type, not the fuzzy fallback's solder-mask bridge (#11294).
        assert [v["type"] for v in lands] == ["mask_to_copper_solder_land"]
        assert not data["summary"]["passed"]


# ------------------------------------------------- surface strips (#11472)
#
# The Rev E softstart shape: two component lands of one net (Q2B/3, Q2A/3, plated
# bores the MOSFET leads occupy) joined on the back by two same-net segments,
# with a 1.4 mm B.Mask ``gr_line`` between them. Explicit UUIDs: footprints
# c1/c3, references c2/c4, pads d1/d2, segments d3/d4, strip e1.

_STRIP_PAD_B = "00000000-0000-0000-0000-0000000000d1"
_STRIP_PAD_A = "00000000-0000-0000-0000-0000000000d2"
_STRIP_SEG_1 = "00000000-0000-0000-0000-0000000000d3"
_STRIP_SEG_2 = "00000000-0000-0000-0000-0000000000d4"
_STRIP_GRAPHIC = "72aa04a6-05d0-4a28-beef-27e9b3a63731"


def _surface_strip_board(strip_end=117.0, extra="", seg_gap=False):
    """*strip_end* is the strip's far end (x); *seg_gap* breaks the backing copper."""
    second = (
        '(segment (start 112 100) (end 117 100) (width 1.5) (layer "B.Cu") (net 1)'
        f' (uuid "{_STRIP_SEG_2}"))'
        if seg_gap
        else f'(segment (start 108.5 100) (end 117 100) (width 1.5) (layer "B.Cu") (net 1) (uuid "{_STRIP_SEG_2}"))'
    )
    first_end = 104 if seg_gap else 108.5
    pad = (
        '(pad "3" thru_hole circle (at 0 0) (size 3 3) (drill 1.2) (layers "*.Cu" "*.Mask")'
        ' (net 1 "SRC_NEG") (uuid "{uuid}"))'
    )
    return f"""(kicad_pcb (version 20241229) (generator "pcbnew")
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user)
        (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SRC_NEG") (net 2 "OTHER")
      (footprint "Test:Lead" (layer "F.Cu") (at 100 100)
        (uuid "00000000-0000-0000-0000-0000000000c1")
        (property "Reference" "Q2B" (at 0 -4) (layer "F.SilkS")
          (uuid "00000000-0000-0000-0000-0000000000c2"))
        {pad.format(uuid=_STRIP_PAD_B)})
      (footprint "Test:Lead" (layer "F.Cu") (at 117 100)
        (uuid "00000000-0000-0000-0000-0000000000c3")
        (property "Reference" "Q2A" (at 0 -4) (layer "F.SilkS")
          (uuid "00000000-0000-0000-0000-0000000000c4"))
        {pad.format(uuid=_STRIP_PAD_A)})
      (segment (start 100 100) (end {first_end} 100) (width 1.5) (layer "B.Cu") (net 1)
        (uuid "{_STRIP_SEG_1}"))
      {second}
      (gr_line (start 100 100) (end {strip_end} 100) (stroke (width 1.4) (type solid))
        (layer "B.Mask") (uuid "{_STRIP_GRAPHIC}"))
      {extra}
      (gr_rect (start 90 90) (end 130 110) (stroke (width 0.1) (type default)) (fill none)
        (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000d9"))
    )
    """


_STRIP_DECLARATION = {
    "layer": "B.Mask",
    "graphic_uuid": _STRIP_GRAPHIC,
    "pads": [{"ref": "Q2B", "pad": "3"}, {"ref": "Q2A", "pad": "3"}],
}


def _strip_board(tmp_path, name="strip", **board):
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(_surface_strip_board(**board))
    return path


def _strip_audit_entries(result):
    return [e for e in result.intent_audit if e.get("kind") == "surface_strip"]


def _error_findings(result):
    return [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper" and v.severity == "error"
    ]


@pytest.mark.parametrize("mfr", ["jlcpcb", "jlcpcb-tier1"])
def test_native_declared_strip_clears_exactly_its_own_net_exposure(tmp_path, native_options, mfr):
    """With and without the declaration, on one board (#11472).

    The undeclared strip reports four ``mask_to_copper`` errors on its own
    graphic (both lands, both segments); the declaration turns exactly those
    into ``within_surface_strip`` at info and leaves no error behind.
    """
    path = _strip_board(tmp_path)
    policy = default_request_for_manufacturer(mfr).policy
    bare = check_mask_to_copper(
        path, policy, reinforce_wires=[], surface_strips=[], **native_options
    )
    assert bare.coverage == "complete", bare.reasons
    on_strip = _on_opening(bare, _STRIP_GRAPHIC)
    assert sorted(m.conductor_uuid for m in on_strip) == sorted(
        [_STRIP_PAD_B, _STRIP_PAD_A, _STRIP_SEG_1, _STRIP_SEG_2]
    )
    assert all(m.disposition == "violation" for m in on_strip)
    assert len(_error_findings(bare)) == 4
    assert not _strip_audit_entries(bare)

    result = check_mask_to_copper(
        path, policy, reinforce_wires=[], surface_strips=[_STRIP_DECLARATION], **native_options
    )
    assert result.coverage == "complete", result.reasons
    (audit,) = _strip_audit_entries(result)
    assert audit["accepted"] is True, audit
    assert audit["pads"] == ["pad:Q2B/3", "pad:Q2A/3"]
    assert audit["pad_uuids"] == [_STRIP_PAD_B, _STRIP_PAD_A]
    assert audit["net"] == "SRC_NEG"
    assert audit["unsupported_area_mm2"] == pytest.approx(0.0, abs=1e-6)
    assert audit["foreign_exposed_mm2"] == pytest.approx(0.0, abs=1e-6)
    on_strip = _on_opening(result, _STRIP_GRAPHIC)
    assert len(on_strip) == 4
    assert all(m.disposition == "within_surface_strip" for m in on_strip)
    assert all(m.owner_strip == f"strip:{_STRIP_GRAPHIC[:8]}" for m in on_strip)
    assert _error_findings(result) == []
    (finding,) = [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper_surface_strip"
    ]
    assert finding.severity == "info"
    assert "no wire-anchor or ampacity credit" in finding.message


def test_native_strip_loads_its_declaration_from_the_sidecar(tmp_path, native_options):
    """The default path reads ``surface_strips`` from ``<board>.reinforcement.json``."""
    path = _strip_board(tmp_path)
    path.with_name(path.name + ".reinforcement.json").write_text(
        json.dumps({"version": 1, "wires": [], "surface_strips": [_STRIP_DECLARATION]})
    )
    result = check_mask_to_copper(path, POLICY, **native_options)
    assert result.coverage == "complete", result.reasons
    (audit,) = _strip_audit_entries(result)
    assert audit["accepted"] is True, audit
    assert _error_findings(result) == []


_STRIP_DEFECTS = {
    # (board kwargs, expected reason fragment, physical defect)
    "short": ({"strip_end": 112.0}, "does not join pad:Q2A/3", True),
    "disconnected": ({"seg_gap": True}, "does not connect pad:Q2B/3 to pad:Q2A/3", True),
    "foreign_under": (
        {
            "extra": (
                '(footprint "Test:Foreign" (layer "F.Cu") (at 108.5 100)'
                ' (uuid "00000000-0000-0000-0000-0000000000e2")'
                ' (property "Reference" "J2" (at 0 0) (layer "F.SilkS")'
                ' (uuid "00000000-0000-0000-0000-0000000000e3"))'
                ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu" "B.Mask") (net 2 "OTHER")'
                ' (uuid "00000000-0000-0000-0000-0000000000e4")))'
            )
        },
        "exposes copper not on net SRC_NEG",
        True,
    ),
}


@pytest.mark.parametrize("defect", sorted(_STRIP_DEFECTS))
def test_native_refuted_strip_clears_nothing(tmp_path, native_options, defect):
    board, reason, physical = _STRIP_DEFECTS[defect]
    path = _strip_board(tmp_path, defect, **board)
    result = check_mask_to_copper(
        path, POLICY, reinforce_wires=[], surface_strips=[_STRIP_DECLARATION], **native_options
    )
    assert result.coverage == "complete", result.reasons
    (audit,) = _strip_audit_entries(result)
    assert audit["accepted"] is False, audit
    assert reason in audit["reason"]
    assert audit["physical_defect"] is physical
    on_strip = _on_opening(result, _STRIP_GRAPHIC)
    assert on_strip and all(m.disposition != "within_surface_strip" for m in on_strip)
    assert all(m.owner_strip is None for m in on_strip)
    (finding,) = [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper_surface_strip"
    ]
    assert finding.severity == "error"
    assert "its ordinary mask_to_copper findings stand" in finding.message
    assert not result.passed


def test_native_strip_cli_reports_the_strip_under_jlcpcb(tmp_path, native_options, capsys):
    """``kct check <board> --mfr jlcpcb --drc-only`` reads the sidecar's strip (#11472)."""
    from kicad_tools.cli.check_cmd import main

    path = _strip_board(tmp_path, "cli")
    sidecar = path.with_name(path.name + ".reinforcement.json")
    argv = [
        str(path),
        "--drc-only",
        "--only",
        "mask_to_copper",
        "--mfr",
        "jlcpcb",
        "--format",
        "json",
    ]
    # Without the declaration: four errors, and the check fails.
    capsys.readouterr()
    assert main(argv) == 2
    data = json.loads(capsys.readouterr().out)
    errors = [
        v
        for v in data["violations"]
        if v["rule_id"] == "mask_to_copper" and v["severity"] == "error"
    ]
    assert len(errors) == 4
    # With it: no mask_to_copper error, a strip finding at info and its own type.
    sidecar.write_text(
        json.dumps({"version": 1, "wires": [], "surface_strips": [_STRIP_DECLARATION]})
    )
    assert main(argv) == 0
    data = json.loads(capsys.readouterr().out)
    assessment = data["mask_copper_assessments"][0]
    assert assessment["coverage"] == "complete", assessment["reasons"]
    strips = [e for e in assessment["intent_audit"] if e.get("kind") == "surface_strip"]
    assert len(strips) == 1 and strips[0]["accepted"] is True
    on_strip = [m for m in assessment["measurements"] if m["opening_uuids"] == [_STRIP_GRAPHIC]]
    assert [m["disposition"] for m in on_strip] == ["within_surface_strip"] * 4
    assert not [
        v
        for v in data["violations"]
        if v["rule_id"] == "mask_to_copper" and v["severity"] == "error"
    ]
    findings = [v for v in data["violations"] if v["rule_id"] == "mask_to_copper_surface_strip"]
    assert [v["severity"] for v in findings] == ["info"]
    assert [v["type"] for v in findings] == ["mask_to_copper_surface_strip"]
    assert data["summary"]["passed"]
