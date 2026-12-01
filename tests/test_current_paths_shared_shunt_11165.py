"""Shared-shunt measurement declarations on a current-paths sidecar (Issue #11165).

Two independently switched bank returns terminate on one shunt force pad
(``R9.1``) and ``U3`` senses the shunt. Each declared path is valid copper,
yet a control design that reads the shunt as "bank 3 current" is wrong
whenever bank 4 conducts. The sidecar's optional ``measurements`` list says
what the sense measurement *means*, and ``path_ampacity`` judges it:

* ``quantity: "branch"`` on a force pad another declared path also reaches
  is a topological ``shared_shunt_ambiguity`` listing that other branch and
  its endpoints;
* a justified ``exclusive_with`` entry for that path suppresses the
  ambiguity; an unjustified or misdirected one is
  ``missing_operating_state_evidence`` -- evidence, not topology;
* ``quantity: "total"`` expects every contributor and lists them.

The fixture is built in memory (``PCB.create`` + ``add_trace`` + hand-built
footprints) for the rule, and as raw text for the CLI, which reloads the
board from disk.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_tools.manufacturers import DesignRules
from kicad_tools.router.current_paths import (
    EXCLUSIVE_STATE_DECLARED,
    MEASUREMENT_UNEVALUABLE,
    MISSING_OPERATING_STATE_EVIDENCE,
    SHARED_SHUNT_AMBIGUITY,
    TOTAL_CURRENT,
    CurrentPathSpec,
    MeasurementSpec,
    PathEndpoint,
    analyze_measurements,
    audit_current_paths,
    dump_current_path_specs,
    parse_current_path_sidecar,
    resolve_current_path,
)
from kicad_tools.schema.pcb import Footprint, Pad
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from tests.test_current_paths import _add_pad_footprint

NET = "/BANK_RET"
SHUNT = PathEndpoint("R9", "1")
BRANCH_WIDTH_MM = 0.5


def _one_oz() -> DesignRules:
    """A bare 1 oz rule set with no fab profile behind it (no tolerance warning)."""
    return DesignRules(
        min_trace_width_mm=0.127,
        min_clearance_mm=0.127,
        min_via_drill_mm=0.2,
        min_via_diameter_mm=0.45,
        min_annular_ring_mm=0.13,
        outer_copper_oz=1.0,
        inner_copper_oz=1.0,
    )


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _add_two_pad_footprint(pcb, *, ref: str, x: float, y: float, net: str, pads: tuple[str, str]):
    """Append an in-memory footprint carrying two pads on ``net``."""
    net_obj = pcb.add_net(net)
    foot_pads = [
        Pad(
            number=number,
            type="smd",
            shape="rect",
            position=(0.0, offset),
            size=(1.0, 1.0),
            layers=["F.Cu"],
            net_number=net_obj.number,
            net_name=net,
        )
        for number, offset in zip(pads, (-1.0, 1.0), strict=True)
    ]
    pcb._footprints.append(
        Footprint(
            name="AMP:2",
            layer="F.Cu",
            position=(x, y),
            rotation=0.0,
            reference=ref,
            value="SENSE",
            pads=foot_pads,
        )
    )


def _two_branch_pcb(*, third: bool = False):
    """Two bank returns meeting only at the shunt force pad, no loop.

    Layout::

      Q3B.2 (20,40) --\\              /-- Q4B.2 (100,40)
                       (60,50) R9.1
                           |
                          U3 (60,80), pads 3 and 4

    ``third`` adds ``Q5.2 (60,20)`` as a third return to the same pad.
    """
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="Q3B", x=20, y=40, net=NET, pad="2")
    _add_pad_footprint(pcb, ref="Q4B", x=100, y=40, net=NET, pad="2")
    _add_pad_footprint(pcb, ref="R9", x=60, y=50, net=NET)
    _add_two_pad_footprint(pcb, ref="U3", x=60, y=80, net=NET, pads=("3", "4"))
    pcb.add_trace(("Q3B", "2"), ("R9", "1"), width=BRANCH_WIDTH_MM, layer="F.Cu", net=NET)
    pcb.add_trace(("Q4B", "2"), ("R9", "1"), width=BRANCH_WIDTH_MM, layer="F.Cu", net=NET)
    if third:
        _add_pad_footprint(pcb, ref="Q5", x=60, y=20, net=NET, pad="2")
        pcb.add_trace(("Q5", "2"), ("R9", "1"), width=BRANCH_WIDTH_MM, layer="F.Cu", net=NET)
    return pcb


def _path(name: str, source: str, sink: str, *, net: str = NET, current_a: float = 0.05):
    ref, _, pad = source.partition(".")
    sink_ref, _, sink_pad = sink.partition(".")
    return CurrentPathSpec(
        name=name,
        net_name=net,
        source=PathEndpoint(ref, pad),
        sink=PathEndpoint(sink_ref, sink_pad),
        continuous_a=current_a,
    )


def _q3(name: str = "Q3B_to_R9") -> CurrentPathSpec:
    return _path(name, "Q3B.2", "R9.1")


def _q4(name: str = "Q4B_to_R9") -> CurrentPathSpec:
    return _path(name, "Q4B.2", "R9.1")


def _measurement(
    *,
    name: str = "R9_BANK3",
    quantity: str = "branch",
    branch: str | None = "Q3B_to_R9",
    shunt: str = "R9.1",
    sense_ref: str = "U3",
    sense_pads: tuple[str, str] = ("3", "4"),
    exclusive_with: tuple[dict[str, str], ...] = (),
) -> MeasurementSpec:
    shunt_ref, _, shunt_pad = shunt.partition(".")
    return MeasurementSpec.from_dict(
        {
            "name": name,
            "shunt": {"ref": shunt_ref, "pad": shunt_pad},
            "sense": {"ref": sense_ref, "pads": list(sense_pads)},
            "quantity": quantity,
            "branch": branch,
            "exclusive_with": list(exclusive_with),
        }
    )


def _total(name: str = "R9_TOTAL") -> MeasurementSpec:
    return _measurement(name=name, quantity="total", branch=None)


def _findings(pcb, specs, measurements):
    return PathAmpacityRule(specs=specs, measurements=measurements).check(pcb, _one_oz()).violations


def _kinds(violations) -> list[str | None]:
    return [v.measurement_kind for v in violations if v.measurement_kind is not None]


def _of_kind(violations, kind: str):
    return [v for v in violations if v.measurement_kind == kind]


# --------------------------------------------------------------------------
# The fixture itself: both branches are valid, unambiguous copper
# --------------------------------------------------------------------------


@pytest.mark.parametrize("spec", [_q3(), _q4()], ids=["Q3B", "Q4B"])
def test_each_branch_is_a_resolved_unique_route(spec: CurrentPathSpec) -> None:
    resolution = resolve_current_path(_two_branch_pcb(), spec)
    assert resolution.status == "resolved", resolution.reason


def test_without_measurements_the_two_branches_audit_clean() -> None:
    pcb = _two_branch_pcb()
    audit = audit_current_paths(pcb, [_q3(), _q4()])
    assert audit.all_resolved
    assert audit.uncovered == {}
    assert _findings(pcb, [_q3(), _q4()], []) == []


# --------------------------------------------------------------------------
# Sidecar parsing
# --------------------------------------------------------------------------


def test_sidecar_parses_measurements_alongside_paths_and_cases() -> None:
    sidecar = parse_current_path_sidecar(
        {
            "paths": [
                {
                    "name": "Q3B_to_R9",
                    "net": NET,
                    "source": {"ref": "Q3B", "pad": "2"},
                    "sink": {"ref": "R9", "pad": "1"},
                    "continuous_a": 0.05,
                }
            ],
            "cases": [
                {"name": "bank3", "contributions": [{"path": "Q3B_to_R9", "current_a": 0.05}]}
            ],
            "measurements": [
                {
                    "name": "R9_BANK3",
                    "shunt": {"ref": "R9", "pad": "1"},
                    "sense": {"ref": "U3", "pads": ["3", "4"]},
                    "quantity": "branch",
                    "branch": "Q3B_to_R9",
                    "exclusive_with": [{"path": "Q4B_to_R9", "justification": "bank 4 off"}],
                },
                {
                    "name": "R9_TOTAL",
                    "shunt": {"ref": "R9", "pad": "1"},
                    "sense": {"ref": "U3", "pads": ["3", "4"]},
                    "quantity": "total",
                },
            ],
        }
    )
    assert [spec.name for spec in sidecar.specs] == ["Q3B_to_R9"]
    assert [case.name for case in sidecar.cases] == ["bank3"]
    assert [m.name for m in sidecar.measurements] == ["R9_BANK3", "R9_TOTAL"]
    (bank3, total) = sidecar.measurements
    assert (bank3.quantity, bank3.branch) == ("branch", "Q3B_to_R9")
    assert bank3.shunt == SHUNT
    assert (bank3.sense_ref, bank3.sense_pads) == ("U3", ("3", "4"))
    assert [(e.path, e.justification) for e in bank3.exclusive_with] == [
        ("Q4B_to_R9", "bank 4 off")
    ]
    assert (total.quantity, total.branch, total.exclusive_with) == ("total", None, ())


def test_sidecar_without_measurements_has_none() -> None:
    for data in ([], {"paths": []}):
        assert parse_current_path_sidecar(data).measurements == []


def test_dump_round_trips_measurements_and_omits_the_key_when_empty() -> None:
    measurement = _measurement(
        exclusive_with=({"path": "Q4B_to_R9", "justification": "bank 4 off"},)
    )
    payload = dump_current_path_specs([_q3()], [], None, [measurement, _total()])
    assert payload["measurements"] == [measurement.to_dict(), _total().to_dict()]
    assert parse_current_path_sidecar(payload).measurements == [measurement, _total()]
    assert "measurements" not in dump_current_path_specs([_q3()])


def test_to_dict_omits_what_was_not_declared() -> None:
    assert _total().to_dict() == {
        "name": "R9_TOTAL",
        "shunt": {"ref": "R9", "pad": "1"},
        "sense": {"ref": "U3", "pads": ["3", "4"]},
        "quantity": "total",
    }


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"quantity": "rail"}, "'quantity' must be one of total, branch"),
        ({"quantity": "branch", "branch": None}, "needs a 'branch'"),
        ({"quantity": "branch", "branch": ""}, "'branch' must be a non-empty path name"),
        ({"quantity": "branch", "branch": 7}, "'branch' must be a non-empty path name"),
        ({"quantity": "total"}, "a 'total' measurement takes no 'branch'"),
        (
            {"quantity": "total", "branch": None, "exclusive_with": [{"path": "Q4B_to_R9"}]},
            "a 'total' measurement takes no 'exclusive_with'",
        ),
        (
            {
                "quantity": "total",
                "branch": None,
                "exclusive_with": [{"path": "Q4B_to_R9", "justification": "x"}],
            },
            "a 'total' measurement takes no 'exclusive_with'",
        ),
        (
            {"exclusive_with": [{"path": "Q3B_to_R9", "justification": "self"}]},
            "declared mutually exclusive with itself",
        ),
        (
            {
                "exclusive_with": [
                    {"path": "Q4B_to_R9", "justification": "a"},
                    {"path": "Q4B_to_R9", "justification": "b"},
                ]
            },
            "'exclusive_with' names 'Q4B_to_R9' more than once",
        ),
        ({"exclusive_with": [{"justification": "no path"}]}, "missing 'path'"),
        (
            {"exclusive_with": [{"path": "Q4B_to_R9", "justification": 3}]},
            "non-string 'justification'",
        ),
        ({"exclusive_with": "Q4B_to_R9"}, "'exclusive_with' must be a list"),
        ({"sense": {"ref": "U3", "pads": ["3", "3"]}}, "distinct"),
        ({"sense": {"ref": "U3", "pads": ["3"]}}, "exactly two 'pads'"),
        ({"sense": {"ref": "U3", "pads": ["3", 4]}}, "exactly two 'pads'"),
        ({"sense": {"ref": "U3"}}, "exactly two 'pads'"),
        ({"sense": "U3"}, "needs a 'sense' object"),
        ({"name": ""}, "missing 'name'"),
        ({"shunt": "R9.1"}, "needs a 'shunt'"),
        ({"shunt": {"ref": "R9"}}, "missing 'pad'"),
    ],
    ids=(
        "unknown-quantity",
        "branch-missing",
        "branch-empty",
        "branch-non-string",
        "total-with-branch",
        "total-with-exclusive",
        "total-with-justified-exclusive",
        "exclusive-with-self",
        "exclusive-with-twice",
        "exclusive-without-path",
        "exclusive-justification-type",
        "exclusive-not-a-list",
        "repeated-sense-pad",
        "sense-one-pad",
        "sense-pad-type",
        "sense-without-pads",
        "sense-not-an-object",
        "empty-name",
        "shunt-not-an-object",
        "shunt-without-pad",
    ),
)
def test_malformed_measurements_are_rejected_at_load(override: dict, fragment: str) -> None:
    data = {**_measurement().to_dict(), **override}
    with pytest.raises(ValueError, match=fragment):
        parse_current_path_sidecar({"paths": [], "measurements": [data]})


def test_measurements_must_be_a_list_of_objects_with_unique_names() -> None:
    with pytest.raises(ValueError, match="'measurements' key must be a list"):
        parse_current_path_sidecar({"paths": [], "measurements": {"name": "R9_BANK3"}})
    with pytest.raises(ValueError, match="must be an object"):
        parse_current_path_sidecar({"paths": [], "measurements": ["R9_BANK3"]})
    with pytest.raises(ValueError, match="'R9_BANK3' more than once"):
        parse_current_path_sidecar(
            {"paths": [], "measurements": [_measurement().to_dict(), _measurement().to_dict()]}
        )


# --------------------------------------------------------------------------
# The three finding kinds on the two-branch board
# --------------------------------------------------------------------------


def test_branch_claim_on_a_shared_force_pad_is_ambiguity_naming_the_other_branch() -> None:
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [_measurement()])
    (ambiguity,) = _of_kind(violations, SHARED_SHUNT_AMBIGUITY)
    assert ambiguity.severity == "error"
    assert ambiguity.rule_id == "path_ampacity"
    assert "'R9_BANK3'" in ambiguity.message and "'Q3B_to_R9'" in ambiguity.message
    assert "1 other declared path" in ambiguity.message
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in ambiguity.message
    assert "Q3B_to_R9 (Q3B.2 -> R9.1)" not in ambiguity.message
    assert ambiguity.items == ("R9_BANK3", "R9.1", "Q4B_to_R9")
    assert _kinds(violations) == [SHARED_SHUNT_AMBIGUITY]


def test_three_branches_on_one_pad_list_every_other_branch() -> None:
    specs = [_q3(), _q4(), _path("Q5_to_R9", "Q5.2", "R9.1")]
    pcb = _two_branch_pcb(third=True)
    assert all(r.ok for r in audit_current_paths(pcb, specs).resolutions)
    (ambiguity,) = _of_kind(_findings(pcb, specs, [_measurement()]), SHARED_SHUNT_AMBIGUITY)
    assert "2 other declared paths" in ambiguity.message
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in ambiguity.message
    assert "Q5_to_R9 (Q5.2 -> R9.1)" in ambiguity.message
    assert ambiguity.items == ("R9_BANK3", "R9.1", "Q4B_to_R9", "Q5_to_R9")


def test_justified_exclusivity_suppresses_the_ambiguity() -> None:
    justified = _measurement(exclusive_with=({"path": "Q4B_to_R9", "justification": "bank 4 off"},))
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [justified])
    assert not [v for v in violations if v.severity != "info"]
    (record,) = _of_kind(violations, EXCLUSIVE_STATE_DECLARED)
    assert "Q4B_to_R9" in record.message and "bank 4 off" in record.message
    assert "'Q3B_to_R9'" in record.message


def test_three_branches_need_every_other_one_justified() -> None:
    specs = [_q3(), _q4(), _path("Q5_to_R9", "Q5.2", "R9.1")]
    pcb = _two_branch_pcb(third=True)
    partial = _measurement(exclusive_with=({"path": "Q4B_to_R9", "justification": "bank 4 off"},))
    (ambiguity,) = _of_kind(_findings(pcb, specs, [partial]), SHARED_SHUNT_AMBIGUITY)
    assert "Q5_to_R9 (Q5.2 -> R9.1)" in ambiguity.message
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" not in ambiguity.message


@pytest.mark.parametrize("justification", ["", "   "], ids=["empty", "blank"])
def test_unjustified_exclusivity_is_missing_evidence_not_ambiguity(justification: str) -> None:
    unjustified = _measurement(
        exclusive_with=({"path": "Q4B_to_R9", "justification": justification},)
    )
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [unjustified])
    assert _kinds(violations) == [MISSING_OPERATING_STATE_EVIDENCE]
    (evidence,) = violations
    assert evidence.severity == "error"
    assert evidence.rule_id == "path_ampacity"
    assert "'R9_BANK3'" in evidence.message
    assert "Q4B_to_R9" in evidence.message and "without a justification" in evidence.message
    assert evidence.items == ("R9_BANK3", "R9.1", "Q4B_to_R9")


def test_exclusivity_naming_an_undeclared_path_is_missing_evidence_and_leaves_the_real_one() -> (
    None
):
    misdirected = _measurement(exclusive_with=({"path": "Q9_to_Q10", "justification": "x"},))
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [misdirected])
    assert _kinds(violations) == [MISSING_OPERATING_STATE_EVIDENCE, SHARED_SHUNT_AMBIGUITY]
    (evidence,) = _of_kind(violations, MISSING_OPERATING_STATE_EVIDENCE)
    assert evidence.severity == "error"
    assert "'Q9_to_Q10', which is not a declared path" in evidence.message
    (ambiguity,) = _of_kind(violations, SHARED_SHUNT_AMBIGUITY)
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in ambiguity.message


def _board_with_a_path_elsewhere_on_the_net():
    """The two-branch board plus a declared ``U3.3 -> U3.4`` path that never nears R9.1."""
    pcb = _two_branch_pcb()
    pcb.add_trace(("U3", "3"), ("U3", "4"), width=BRANCH_WIDTH_MM, layer="F.Cu", net=NET)
    return pcb, [_q3(), _q4(), _path("SENSE_LOOP", "U3.3", "U3.4")]


def test_exclusivity_naming_a_path_that_does_not_reach_the_pad_is_missing_evidence() -> None:
    pcb, specs = _board_with_a_path_elsewhere_on_the_net()
    misdirected = _measurement(exclusive_with=({"path": "SENSE_LOOP", "justification": "x"},))
    violations = _findings(pcb, specs, [misdirected])
    (evidence,) = _of_kind(violations, MISSING_OPERATING_STATE_EVIDENCE)
    assert "does not reach shunt pad R9.1 (U3.3 -> U3.4)" in evidence.message
    assert _of_kind(violations, SHARED_SHUNT_AMBIGUITY)


def test_total_measurement_expects_and_lists_both_contributors() -> None:
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [_total()])
    assert not [v for v in violations if v.severity != "info"]
    (record,) = _of_kind(violations, TOTAL_CURRENT)
    assert record.severity == "info"
    assert record.rule_id == "path_ampacity"
    assert "'R9_TOTAL'" in record.message and "total" in record.message
    assert "2 declared paths" in record.message
    assert "Q3B_to_R9 (Q3B.2 -> R9.1)" in record.message
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in record.message
    assert record.items == ("R9_TOTAL", "R9.1", "Q3B_to_R9", "Q4B_to_R9")


def test_wrong_net_path_is_excluded_from_contributors() -> None:
    findings = analyze_measurements(
        _two_branch_pcb(), [_total()], [_q3(), replace(_q4(), net_name="/WRONG_NET")]
    )
    (record,) = findings
    assert record.contributors == ("Q3B_to_R9",)


def test_positional_waived_argument_remains_compatible() -> None:
    from kicad_tools.validate.violations import DRCViolation

    finding = DRCViolation(
        "path_ampacity",
        "error",
        "test",
        None,
        None,
        None,
        None,
        (),
        (),
        None,
        None,
        None,
        None,
        True,
    )
    assert finding.waived and not finding.is_error
    assert finding.measurement_kind is None


def test_both_a_total_and_a_branch_declaration_on_one_shunt_are_judged_apart() -> None:
    """The issue's two-branch fixture with aggregate and individual declarations."""
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [_total(), _measurement()])
    (total,) = _of_kind(violations, TOTAL_CURRENT)
    (ambiguity,) = _of_kind(violations, SHARED_SHUNT_AMBIGUITY)
    assert "'R9_TOTAL'" in total.message and "'R9_BANK3'" in ambiguity.message
    assert total.items != ambiguity.items


# --------------------------------------------------------------------------
# Fail-closed declarations
# --------------------------------------------------------------------------


def test_unknown_branch_path_is_reported_not_skipped() -> None:
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [_measurement(branch="Q3B_to_R9_")])
    (unevaluable,) = _of_kind(violations, MEASUREMENT_UNEVALUABLE)
    assert unevaluable.severity == "error"
    assert (
        "Shunt measurement 'R9_BANK3' cannot be evaluated: unknown path 'Q3B_to_R9_'"
        in unevaluable.message
    )
    assert not _of_kind(violations, SHARED_SHUNT_AMBIGUITY)


def test_branch_whose_name_is_shared_is_ambiguous() -> None:
    shared_name = [_q3(), _path("Q3B_to_R9", "Q4B.2", "R9.1")]
    violations = _findings(_two_branch_pcb(), shared_name, [_measurement()])
    (unevaluable,) = _of_kind(violations, MEASUREMENT_UNEVALUABLE)
    assert "path name 'Q3B_to_R9' is ambiguous (2 declarations share it)" in unevaluable.message


def test_named_branch_that_does_not_reach_the_shunt_is_reported() -> None:
    pcb, specs = _board_with_a_path_elsewhere_on_the_net()
    violations = _findings(pcb, specs, [_measurement(branch="SENSE_LOOP")])
    (unevaluable,) = _of_kind(violations, MEASUREMENT_UNEVALUABLE)
    assert (
        "Shunt measurement 'R9_BANK3' cannot be evaluated: path 'SENSE_LOOP' does not reach "
        "shunt pad R9.1 (U3.3 -> U3.4)" in unevaluable.message
    )


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"shunt": "R9.9"}, "shunt pad R9.9: pad R9.9 not found on component 'R9'"),
        ({"shunt": "RX.1"}, "shunt pad RX.1: component 'RX' not found on board"),
        ({"sense_ref": "U4"}, "sense pad U4.3: component 'U4' not found on board"),
        ({"sense_pads": ("3", "9")}, "sense pad U3.9: pad U3.9 not found on component 'U3'"),
    ],
    ids=["shunt-pad-missing", "shunt-ref-missing", "sense-ref-missing", "sense-pad-missing"],
)
def test_unresolved_shunt_or_sense_pads_fail_closed(kwargs: dict, fragment: str) -> None:
    violations = _findings(_two_branch_pcb(), [_q3(), _q4()], [_measurement(**kwargs)])
    (unevaluable,) = _of_kind(violations, MEASUREMENT_UNEVALUABLE)
    assert unevaluable.severity == "error"
    assert f"Shunt measurement 'R9_BANK3' cannot be evaluated: {fragment}" in unevaluable.message
    assert not _of_kind(violations, SHARED_SHUNT_AMBIGUITY)


def test_shunt_on_a_net_no_declared_path_reaches_is_a_warning_for_a_total() -> None:
    """The shunt pad is real, but it sits on another net and no declared path names it."""
    pcb = _two_branch_pcb()
    _add_pad_footprint(pcb, ref="RN", x=140, y=90, net="/OTHER")
    orphan_total = _measurement(name="RN_TOTAL", quantity="total", branch=None, shunt="RN.1")
    violations = _findings(pcb, [_q3(), _q4()], [orphan_total])
    (record,) = _of_kind(violations, TOTAL_CURRENT)
    assert record.severity == "warning"
    assert "no declared path reaches the force pad" in record.message


def test_measurements_without_any_path_still_judge() -> None:
    results = PathAmpacityRule(specs=[], measurements=[_measurement()]).check(
        _two_branch_pcb(), _one_oz()
    )
    (unevaluable,) = _of_kind(results.violations, MEASUREMENT_UNEVALUABLE)
    assert "unknown path 'Q3B_to_R9'" in unevaluable.message


# --------------------------------------------------------------------------
# Where the findings sit: the current-path stage, never an ampacity finding
# --------------------------------------------------------------------------


def test_measurements_add_findings_only_under_path_ampacity_and_change_no_width_record() -> None:
    pcb = _two_branch_pcb()
    specs = [_q3(), _q4()]
    baseline_rule = PathAmpacityRule(specs=specs)
    baseline = baseline_rule.check(pcb, _one_oz())
    with_measurements = PathAmpacityRule(specs=specs, measurements=[_measurement(), _total()])
    results = with_measurements.check(pcb, _one_oz())
    assert results.violations[: len(baseline.violations)] == baseline.violations
    added = results.violations[len(baseline.violations) :]
    assert added and all(v.rule_id == "path_ampacity" for v in added)
    assert not any("too narrow" in v.message or "width" in v.message for v in added)
    assert all(v.actual_value is None and v.required_value is None for v in added)
    assert all(v.margin_status is None for v in added)
    assert with_measurements.screenings == baseline_rule.screenings
    assert all(v.measurement_kind is None for v in baseline.violations)
    assert all(v.measurement_kind is not None for v in added)
    assert {v.key for v in added} == {
        "path_ampacity|Q3B_to_R9,Q4B_to_R9,R9.1,R9_TOTAL||",
        "path_ampacity|Q4B_to_R9,R9.1,R9_BANK3||",
    }


def test_analysis_is_pure_and_matches_the_rule() -> None:
    pcb = _two_branch_pcb()
    specs = [_q3(), _q4()]
    (finding,) = analyze_measurements(pcb, [_measurement()], specs)
    assert finding.kind == SHARED_SHUNT_AMBIGUITY
    assert finding.measurement == "R9_BANK3"
    assert finding.contributors == ("Q3B_to_R9", "Q4B_to_R9")
    (total,) = analyze_measurements(pcb, [_total()], specs)
    assert (total.kind, total.severity) == (TOTAL_CURRENT, "info")
    assert total.contributors == ("Q3B_to_R9", "Q4B_to_R9")


# --------------------------------------------------------------------------
# Through the CLI: the findings reach ``kct check`` JSON and text output
# --------------------------------------------------------------------------

_TWO_BRANCH_PCB = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "/BANK_RET")
  (gr_rect (start 0 0) (end 200 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
  )
  (footprint "TH:Pad"
    (layer "F.Cu")
    (at 20 40)
    (fp_text reference "Q3B" (at 0 -3) (layer "F.SilkS"))
    (pad "2" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "/BANK_RET"))
  )
  (footprint "TH:Pad"
    (layer "F.Cu")
    (at 100 40)
    (fp_text reference "Q4B" (at 0 -3) (layer "F.SilkS"))
    (pad "2" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "/BANK_RET"))
  )
  (footprint "R:Shunt"
    (layer "F.Cu")
    (at 60 50)
    (fp_text reference "R9" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "/BANK_RET"))
  )
  (footprint "AMP:2"
    (layer "F.Cu")
    (at 60 80)
    (fp_text reference "U3" (at 0 -3) (layer "F.SilkS"))
    (pad "3" smd rect (at 0 -1) (size 1 1) (layers "F.Cu") (net 1 "/BANK_RET"))
    (pad "4" smd rect (at 0 1) (size 1 1) (layers "F.Cu") (net 1 "/BANK_RET"))
  )
  (segment (start 20 40) (end 60 50) (width 0.5) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000001"))
  (segment (start 100 40) (end 60 50) (width 0.5) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000002"))
)
"""


def _write_board(path: Path) -> Path:
    path.write_text(_TWO_BRANCH_PCB)
    return path


def _write_sidecar(path: Path, measurements: list[dict]) -> Path:
    payload = dump_current_path_specs([_q3(), _q4()])
    payload["measurements"] = measurements
    path.write_text(json.dumps(payload))
    return path


def _run_check(pcb: Path, report: Path, *, sidecar: Path, fmt: str = "json") -> int:
    """``fmt`` is a ``--format`` choice: ``json`` or the text ``table``."""
    from kicad_tools.cli.check_cmd import main

    return main(
        [
            str(pcb),
            "--mfr",
            "jlcpcb",
            "--only",
            "path_ampacity",
            "--output",
            str(report),
            "--format",
            fmt,
            "--allow-incomplete",
            "--current-paths",
            str(sidecar),
        ]
    )


def _cli(tmp_path: Path, measurements: list[dict]) -> tuple[int, list[dict]]:
    pcb = _write_board(tmp_path / "board.kicad_pcb")
    sidecar = _write_sidecar(tmp_path / "cp.json", measurements)
    report = tmp_path / "report.json"
    code = _run_check(pcb, report, sidecar=sidecar)
    data = json.loads(report.read_text())
    return code, [v for v in data["violations"] if v.get("rule_id") == "path_ampacity"]


def test_cli_without_measurements_is_unchanged_and_clean(tmp_path: Path) -> None:
    code, violations = _cli(tmp_path, [])
    assert code == 0
    assert violations == []


def test_cli_reports_the_ambiguity_in_json_and_fails(tmp_path: Path) -> None:
    code, violations = _cli(tmp_path, [_measurement().to_dict()])
    assert code == 2
    (ambiguity,) = violations
    assert ambiguity["rule_id"] == "path_ampacity"
    assert ambiguity["measurement_kind"] == SHARED_SHUNT_AMBIGUITY
    assert ambiguity["severity"] == "error"
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in ambiguity["message"]
    assert ambiguity["items"] == ["R9_BANK3", "R9.1", "Q4B_to_R9"]


def test_cli_clean_declarations_pass_and_carry_the_record(tmp_path: Path) -> None:
    code, violations = _cli(
        tmp_path,
        [
            _total().to_dict(),
            _measurement(
                exclusive_with=({"path": "Q4B_to_R9", "justification": "bank 4 off"},)
            ).to_dict(),
        ],
    )
    assert code == 0
    assert sorted(v["measurement_kind"] for v in violations) == sorted(
        [TOTAL_CURRENT, EXCLUSIVE_STATE_DECLARED]
    )
    assert all(v["severity"] == "info" for v in violations)


def test_cli_unjustified_exclusivity_fails_as_missing_evidence(tmp_path: Path) -> None:
    code, violations = _cli(
        tmp_path,
        [_measurement(exclusive_with=({"path": "Q4B_to_R9", "justification": ""},)).to_dict()],
    )
    assert code == 2
    assert [v["measurement_kind"] for v in violations] == [MISSING_OPERATING_STATE_EVIDENCE]


def test_cli_text_output_names_the_finding(tmp_path: Path) -> None:
    pcb = _write_board(tmp_path / "board.kicad_pcb")
    sidecar = _write_sidecar(tmp_path / "cp.json", [_measurement().to_dict()])
    report = tmp_path / "report.txt"
    assert _run_check(pcb, report, sidecar=sidecar, fmt="table") == 2
    text = report.read_text()
    assert "path_ampacity" in text
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in text


def test_cli_malformed_measurement_fails_closed_for_an_explicit_sidecar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pcb = _write_board(tmp_path / "board.kicad_pcb")
    bad = _measurement().to_dict()
    bad["quantity"] = "rail"
    sidecar = _write_sidecar(tmp_path / "cp.json", [bad])
    report = tmp_path / "report.json"
    assert _run_check(pcb, report, sidecar=sidecar) == 1
    err = capsys.readouterr().err
    assert "Error: parsing current-paths JSON" in err
    assert "'quantity' must be one of total, branch" in err


def test_malformed_discovered_measurement_blocks_an_overloaded_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from kicad_tools.cli import check_cmd, route_cmd

    pcb = _write_board(tmp_path / "board.kicad_pcb")
    sidecar = tmp_path / "current_paths.json"
    payload = dump_current_path_specs([replace(_q3(), continuous_a=100), _q4()])
    sidecar.write_text(json.dumps(payload))
    args = [
        str(pcb),
        "--mfr",
        "jlcpcb",
        "--only",
        "path_ampacity",
        "--format",
        "json",
        "--allow-incomplete",
    ]
    assert check_cmd.main(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert len(report["path_ampacity_screenings"]) == 2
    assert any(v["rule_id"] == "path_ampacity" for v in report["violations"])

    payload["measurements"] = [{**_measurement().to_dict(), "quantity": "rail"}]
    sidecar.write_text(json.dumps(payload))
    assert check_cmd.main(args) == 1
    assert "quantity" in capsys.readouterr().err
    with pytest.raises(ValueError, match="quantity"):
        check_cmd.build_check_rule_set(pcb)
    route_args = argparse.Namespace(current_paths=None, no_current_paths=False, quiet=True)
    assert route_cmd._preload_current_paths(route_args, pcb) == 1
    assert "quantity" in capsys.readouterr().err


def test_cli_measurement_waiver_goes_stale_when_kind_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from kicad_tools.cli.check_cmd import main

    pcb = _write_board(tmp_path / "board.kicad_pcb")
    sidecar = tmp_path / "current_paths.json"
    measurement = _measurement(exclusive_with=({"path": "Q4B_to_R9", "justification": ""},))
    _write_sidecar(sidecar, [measurement.to_dict()])
    args = [str(pcb), "--only", "path_ampacity", "--format", "json", "--allow-incomplete"]
    assert main(args) == 2
    (before,) = json.loads(capsys.readouterr().out)["violations"]
    assert before["measurement_kind"] == MISSING_OPERATING_STATE_EVIDENCE
    assert (
        main(
            [
                *args,
                "--waive",
                before["key"],
                "--waive-reason",
                "reviewed state",
                "--waive-reviewer",
                "pytest",
            ]
        )
        == 0
    )
    (waived,) = json.loads(capsys.readouterr().out)["violations"]
    assert waived["waived"]
    _write_sidecar(sidecar, [_measurement().to_dict()])
    assert main(args) == 2
    findings = json.loads(capsys.readouterr().out)["violations"]
    ambiguity = next(v for v in findings if v.get("measurement_kind") == SHARED_SHUNT_AMBIGUITY)
    assert not ambiguity["waived"]
    assert ambiguity["waiver_status"] == "stale"


# --------------------------------------------------------------------------
# ``kct route`` carries the section: route-time and audit-time read the same
# declarations (the module's re-emission contract)
# --------------------------------------------------------------------------


def test_route_preload_and_re_emission_keep_the_measurements(tmp_path: Path) -> None:
    import argparse

    from kicad_tools.cli import route_cmd
    from kicad_tools.router.current_paths import load_current_path_sidecar

    pcb = _write_board(tmp_path / "board.kicad_pcb")
    justified = _measurement(exclusive_with=({"path": "Q4B_to_R9", "justification": "bank 4 off"},))
    _write_sidecar(tmp_path / "cp.json", [_total().to_dict(), justified.to_dict()])
    args = argparse.Namespace(
        current_paths=str(tmp_path / "cp.json"), no_current_paths=False, quiet=True
    )
    assert route_cmd._preload_current_paths(args, pcb) == 0
    assert args._loaded_current_path_measurements == [_total(), justified]

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    route_cmd._write_current_paths_sidecar(
        out_dir / "routed.kicad_pcb",
        args._loaded_current_paths,
        quiet=True,
        current_path_cases=args._loaded_current_path_cases,
        trace_width_tolerances=args._loaded_trace_width_tolerances,
        measurements=args._loaded_current_path_measurements,
    )
    reloaded = load_current_path_sidecar(out_dir / "current_paths.json")
    assert reloaded.measurements == [_total(), justified]
    assert reloaded.specs == args._loaded_current_paths


def test_route_re_emission_omits_an_absent_measurements_section(tmp_path: Path) -> None:
    from kicad_tools.cli import route_cmd

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    route_cmd._write_current_paths_sidecar(
        out_dir / "routed.kicad_pcb", [_q3()], quiet=True, current_path_cases=()
    )
    payload = json.loads((out_dir / "current_paths.json").read_text())
    assert "measurements" not in payload
    assert list(payload) == ["paths"]
