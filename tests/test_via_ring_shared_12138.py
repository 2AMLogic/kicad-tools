"""One via ring measurement for ``annular_ring``, ``dimensions`` and ``kct audit`` (Issue #12138).

``dimension_annular_ring`` and the audit's ``min_annular_ring_mm`` row each
computed ``(via.size - via.drill) / 2``.  A via's top-level size is only its
front layer's, so a padstack with thinner copper on another layer read as a
full ring: a PCBWay four-layer via with 0.125 mm of inner copper against the
0.150 mm floor left ``kct check`` and ``kct audit`` both at exit 0.  The audit
also compared without the float guard, so a via exactly at the floor failed it.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from kicad_tools.audit.auditor import ManufacturingAudit
from kicad_tools.cli.audit_cmd import main as audit_main
from kicad_tools.cli.check_cmd import main as check_main
from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.annular_ring import (
    INCOMPLETE_RULE_ID,
    check_annular_ring,
    via_barrel_ring_mm,
    via_ring_mm,
    via_ring_or_nominal_mm,
)
from kicad_tools.validate.rules.dimensions import DimensionRules

PCBWAY_4L = get_profile("pcbway").get_design_rules(layers=4, copper_oz=1.0)
JLCPCB_4L = get_profile("jlcpcb").get_design_rules(layers=4, copper_oz=1.0)

# The shared ``Inner`` example of tests/test_annular_ring_11608.py: 0.6 mm on
# both outer layers, 0.55 mm on every inner layer.
SHARED_INNER = (
    '(padstack (mode front_inner_back) (layer "Inner" (size 0.55)) (layer "B.Cu" (size 0.6)))'
)
# A custom stack: the front layer is the top-level size, the back is thinner.
CUSTOM = '(padstack (mode custom) (layer "F.Cu" (size 0.6)) (layer "B.Cu" (size 0.45)))'
# Full copper down to In1.Cu, thin copper below it.
THIN_BELOW_IN1 = (
    '(padstack (mode custom) (layer "F.Cu" (size 0.6)) (layer "In1.Cu" (size 0.6)) '
    '(layer "In2.Cu" (size 0.4)) (layer "B.Cu" (size 0.4)))'
)
UNREADABLE = "(padstack)"


def _via(*, size=0.6, drill=0.3, padstack="", kind="", layers='(layers "F.Cu" "B.Cu")', at=4):
    token = f"{kind} " if kind else ""
    return f"(via {token}(at {at} 4) (size {size}) (drill {drill}) {layers} {padstack} (net 1))"


def _text(*items):
    return f"""(kicad_pcb (version 20240108) (generator pcbnew)
 (general (thickness 1.6))
 (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal)
         (31 "B.Cu" signal) (44 "Edge.Cuts" user))
 (setup (stackup
   (layer "F.Cu" (type "copper") (thickness 0.035))
   (layer "In1.Cu" (type "copper") (thickness 0.0175))
   (layer "In2.Cu" (type "copper") (thickness 0.0175))
   (layer "B.Cu" (type "copper") (thickness 0.035))))
 (net 0 "") (net 1 "A")
 (gr_rect (start 0 0) (end 10 10) (layer "Edge.Cuts") (width 0.1))
 {" ".join(items)})
"""


def _write(tmp_path, *items):
    path = tmp_path / "board.kicad_pcb"
    path.write_text(_text(*items))
    return path


def _load(tmp_path, *items):
    return PCB.load(_write(tmp_path, *items))


def _ring_findings(pcb, rules):
    found = DimensionRules().check(pcb, rules).violations
    return [v for v in found if v.rule_id == "dimension_annular_ring"]


def _audit(path, mfr, **kwargs):
    """An audit of the four-layer board; ``run()`` detects the count, a bare helper call does not."""
    return ManufacturingAudit(path, manufacturer=mfr, layers=4, skip_erc=True, **kwargs)


# ---------------------------------------------------------------------------
# The measurement.
# ---------------------------------------------------------------------------


def test_inner_layers_between_a_through_vias_endpoints_are_measured(tmp_path):
    pcb = _load(tmp_path, _via(padstack=SHARED_INNER))
    (via,) = pcb.vias
    assert via_barrel_ring_mm(via, pcb) == pytest.approx(0.125)
    # The two layers the via names are both 0.6 mm: the endpoints alone miss it.
    assert via_ring_mm(via, via.layers) == pytest.approx(0.150)


def test_custom_stack_is_measured_by_its_thinnest_layer(tmp_path):
    pcb = _load(tmp_path, _via(padstack=CUSTOM))
    assert via_barrel_ring_mm(pcb.vias[0], pcb) == pytest.approx(0.075)


def test_blind_via_is_not_measured_on_layers_outside_its_span(tmp_path):
    blind = _via(padstack=THIN_BELOW_IN1, kind="blind", layers='(layers "F.Cu" "In1.Cu")')
    through = _via(padstack=THIN_BELOW_IN1, at=6)
    pcb = _load(tmp_path, blind, through)
    assert via_barrel_ring_mm(pcb.vias[0], pcb) == pytest.approx(0.150)
    assert via_barrel_ring_mm(pcb.vias[1], pcb) == pytest.approx(0.050)
    # Only the through via, whose barrel reaches the thin layers, is flagged.
    (finding,) = _ring_findings(pcb, PCBWAY_4L)
    assert finding.location == pcb.vias[1].position
    assert finding.actual_value == pytest.approx(0.050)
    audit = _audit(tmp_path / "board.kicad_pcb", "pcbway")
    assert audit._get_min_annular_ring(pcb) == pytest.approx(0.050)


def test_uniform_via_needs_no_layer_lookup(tmp_path):
    """The usual via has one diameter, so the board's layers are never read for it."""
    (via,) = _load(tmp_path, _via()).vias

    class _NoLayers:
        @property
        def copper_layers(self):
            raise AssertionError("a uniform via must not read the board's layers")

    assert via_barrel_ring_mm(via, _NoLayers()) == pytest.approx(0.150)
    assert via_ring_or_nominal_mm(via, _NoLayers()) == pytest.approx(0.150)


@pytest.mark.parametrize(
    ("layers", "measured", "judged"),
    [
        # No layer named: no span to measure, so the older callers fall back.
        ("", None, 0.150),
        # One layer named: that layer's copper (the front, at the top-level size).
        ('(layers "F.Cu")', 0.150, 0.150),
        # Three named: the outermost two bound the barrel.
        ('(layers "F.Cu" "In1.Cu" "B.Cu")', 0.125, 0.125),
    ],
    ids=["none", "one", "three"],
)
def test_layers_list_that_is_not_a_pair_is_measured_not_raised(tmp_path, layers, measured, judged):
    """The span lookup now reaches every profile's ``dimensions`` and the audit."""
    path = _write(tmp_path, _via(padstack=SHARED_INNER, layers=layers))
    pcb = PCB.load(path)
    (via,) = pcb.vias
    ring = via_barrel_ring_mm(via, pcb)
    assert ring == (None if measured is None else pytest.approx(measured))
    assert via_ring_or_nominal_mm(via, pcb) == pytest.approx(judged)
    assert bool(_ring_findings(pcb, PCBWAY_4L)) is (judged < 0.150)
    assert _audit(path, "pcbway")._get_min_annular_ring(pcb) == pytest.approx(judged)
    fab = check_annular_ring(pcb, 0.15, 0.15).violations
    assert [v.rule_id for v in fab] == (
        [INCOMPLETE_RULE_ID] if measured is None else ["annular_ring"] * (measured < 0.150)
    )


# ---------------------------------------------------------------------------
# ``dimension_annular_ring``.
# ---------------------------------------------------------------------------


def test_dimensions_flags_the_thin_inner_ring(tmp_path):
    pcb = _load(tmp_path, _via(padstack=SHARED_INNER))
    (finding,) = _ring_findings(pcb, PCBWAY_4L)
    assert finding.severity == "error"
    assert finding.actual_value == pytest.approx(0.125)
    assert finding.required_value == pytest.approx(0.150)
    # The finding keeps its shape: the optimizer and waivers match on it.
    assert finding.message == "Annular ring 0.125mm < minimum 0.150mm"
    assert finding.items == ("A",)
    assert finding.layer == "F.Cu"


def test_dimensions_still_takes_its_floor_from_the_rules_it_is_given(tmp_path):
    pcb = _load(tmp_path, _via(padstack=SHARED_INNER))
    assert not _ring_findings(pcb, replace(PCBWAY_4L, min_annular_ring_mm=0.125))
    assert not _ring_findings(pcb, JLCPCB_4L)  # 0.125 mm clears JLCPCB's 0.100 mm


@pytest.mark.parametrize(
    ("via", "flagged"),
    [
        # 0.6 / 0.4 is a nominal 0.100 mm ring that floats to 0.09999999999999998.
        (_via(size=0.6, drill=0.4), False),
        (_via(size=0.599, drill=0.4), True),  # 0.0995 mm
        # The same two rings on an inner layer of a wider via.
        (_via(size=0.8, drill=0.4, padstack=SHARED_INNER.replace("0.55", "0.6")), False),
        (_via(size=0.8, drill=0.4, padstack=SHARED_INNER.replace("0.55", "0.599")), True),
    ],
    ids=["exact", "0.0995", "inner-exact", "inner-0.0995"],
)
def test_the_floor_is_inclusive_and_0_0995_mm_still_fails(tmp_path, via, flagged):
    path = _write(tmp_path, via)
    pcb = PCB.load(path)
    assert JLCPCB_4L.min_annular_ring_mm == pytest.approx(0.100)
    assert bool(_ring_findings(pcb, JLCPCB_4L)) is flagged
    errors = [v for v in check_annular_ring(pcb, 0.1, 0.1).violations if v.severity == "error"]
    assert bool(errors) is flagged
    compat = _audit(path, "jlcpcb")._check_compatibility(pcb)
    actual, limit, passed = compat.min_annular_ring
    assert limit == pytest.approx(0.100)
    assert actual == pytest.approx(0.0995 if flagged else 0.100)
    assert passed is not flagged
    assert compat.passed is not flagged


def test_measured_zero_ring_fails_and_is_not_replaced_by_the_nominal_size(tmp_path):
    no_ring = SHARED_INNER.replace("0.55", "0.3")  # inner copper as wide as the drill
    path = _write(tmp_path, _via(padstack=no_ring))
    pcb = PCB.load(path)
    assert via_ring_or_nominal_mm(pcb.vias[0], pcb) == 0.0
    (finding,) = _ring_findings(pcb, PCBWAY_4L)
    assert finding.actual_value == 0.0
    actual, _, passed = _audit(path, "pcbway")._check_compatibility(pcb).min_annular_ring
    assert (actual, passed) == (0.0, False)


@pytest.mark.parametrize(("size", "flagged"), [(0.6, False), (0.5, True)])
def test_unreadable_padstack_keeps_the_nominal_estimate_and_the_incomplete_report(
    tmp_path, size, flagged
):
    path = _write(tmp_path, _via(size=size, padstack=UNREADABLE))
    pcb = PCB.load(path)
    (via,) = pcb.vias
    nominal = (size - 0.3) / 2
    assert via_barrel_ring_mm(via, pcb) is None
    assert via_ring_or_nominal_mm(via, pcb) == pytest.approx(nominal)
    # The two older callers judge the nominal size, as they always did.
    assert bool(_ring_findings(pcb, PCBWAY_4L)) is flagged
    assert _audit(path, "pcbway")._get_min_annular_ring(pcb) == pytest.approx(nominal)
    # The fab-view rule reports it unmeasured and grades nothing.
    (incomplete,) = check_annular_ring(pcb, 0.15, 0.15).violations
    assert incomplete.rule_id == INCOMPLETE_RULE_ID
    assert "1 via(s) with an unreadable padstack were not measured" in incomplete.message


def test_microvias_stay_exempt_whatever_their_padstack_says(tmp_path):
    micro = _via(size=0.3, drill=0.15, padstack=SHARED_INNER.replace("0.55", "0.2"), kind="micro")
    path = _write(tmp_path, micro, _via(at=6))
    pcb = PCB.load(path)
    assert not _ring_findings(pcb, PCBWAY_4L)
    audit = _audit(path, "pcbway")
    assert audit._get_min_annular_ring(pcb) == pytest.approx(0.150)  # the through via's
    # With only the microvia left, the audit reports its no-via default.
    only_micro = PCB.load(_write(tmp_path, micro))
    assert audit._get_min_annular_ring(only_micro) == pytest.approx(0.15)


# ---------------------------------------------------------------------------
# ``kct audit`` compatibility.
# ---------------------------------------------------------------------------


def test_audit_compatibility_fails_the_thin_inner_ring(tmp_path):
    path = _write(tmp_path, _via(padstack=SHARED_INNER))
    compat = _audit(path, "pcbway")._check_compatibility(PCB.load(path))
    actual, limit, passed = compat.min_annular_ring
    assert actual == pytest.approx(0.125)
    assert limit == pytest.approx(0.150)
    assert passed is False
    assert compat.passed is False
    assert set(compat.to_dict()["min_annular_ring_mm"]) == {"actual", "limit", "pass"}


def test_audit_still_takes_its_floor_from_a_design_rules_override(tmp_path):
    path = _write(tmp_path, _via(padstack=SHARED_INNER))
    reviewed = replace(PCBWAY_4L, min_annular_ring_mm=0.125)
    compat = _audit(path, "pcbway", design_rules=reviewed)._check_compatibility(PCB.load(path))
    assert compat.min_annular_ring == (pytest.approx(0.125), pytest.approx(0.125), True)


# ---------------------------------------------------------------------------
# End to end.
# ---------------------------------------------------------------------------


def _check(capsys, path, mfr, *only):
    argv = [str(path), "--mfr", mfr, "--drc-only", "--format", "json"]
    rc = check_main(argv + (["--only", ",".join(only)] if only else []))
    out = capsys.readouterr().out
    return rc, json.loads(out[out.index("{") :])


def test_kct_check_pcbway_exits_2_on_the_thin_inner_ring(tmp_path, capsys):
    rc, report = _check(capsys, _write(tmp_path, _via(padstack=SHARED_INNER)), "pcbway")
    assert rc == 2
    (finding,) = [v for v in report["violations"] if v["severity"] == "error"]
    assert finding["rule_id"] == "dimension_annular_ring"
    assert finding["actual_value"] == pytest.approx(0.125)
    assert finding["required_value"] == pytest.approx(0.150)
    # The fab-view rule stays JLCPCB-only: PCBWay gets the one older rule id.
    assert report["coverage"]["annular_ring"]["status"] == "skipped:opt_in:--mfr jlcpcb"


def test_kct_check_jlcpcb_lists_the_ring_once_under_each_rule_id(tmp_path, capsys):
    thin = SHARED_INNER.replace("0.55", "0.45")
    path = _write(tmp_path, _via(padstack=thin))
    rc, report = _check(capsys, path, "jlcpcb", "dimensions", "annular_ring")
    assert rc == 2
    assert sorted(v["rule_id"] for v in report["violations"]) == [
        "annular_ring",
        "dimension_annular_ring",
    ]
    for finding in report["violations"]:
        assert finding["severity"] == "error"
        assert finding["actual_value"] == pytest.approx(0.075)
        assert finding["required_value"] == pytest.approx(0.100)


def test_kct_audit_pcbway_exits_2_on_the_thin_inner_ring(tmp_path, capsys):
    path = _write(tmp_path, _via(padstack=SHARED_INNER))
    rc = audit_main([str(path), "--mfr", "pcbway", "--skip-erc", "--format", "json"])
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    assert rc == 2
    assert report["verdict"] == "not_ready"
    ring = report["compatibility"]["min_annular_ring_mm"]
    assert ring["actual"] == pytest.approx(0.125)
    assert ring["limit"] == pytest.approx(0.150)
    assert ring["pass"] is False
