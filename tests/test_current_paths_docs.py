"""Doc/code coupling for the current-paths sidecar schema (Issue #10396).

``docs/reference/cli.md`` is the schema reference for ``--current-paths``.
PR #10374 added the sidecar's ``cases`` key (Issue #10361) without extending
that reference, and the parser that preceded it accepted the object form
while silently ignoring ``cases`` -- so a published example being valid JSON
proves nothing about it. This module keeps the published examples honest
against the shipped parser and checker:

* the operating-case sidecar is extracted verbatim and
  :func:`~kicad_tools.router.current_paths.parse_current_path_sidecar`
  returns its paths and each case with its signed contributions;
* the shared-feed arithmetic the example states (4 A combined, 2 A with one
  member omitted, cancellation when opposed, each case judged on its own,
  and nothing summed without ``cases``) is what ``PathAmpacityRule`` reports
  for that sidecar on a board laid out as the example describes;
* the ``pulse_overlap`` example parses, the ``burst`` illustration's currents
  are what the checker sizes the shared feed for, and every ``pulse_overlap``
  table row matches what the checker reports when its requirement is unmet;
* the shunt-measurement sidecar (issue #11165) parses with its paths, and
  the ambiguity, exclusivity, missing-evidence and total claims the section
  makes -- and every row of its ``measurement_kind`` table -- are what the
  checker reports on a board laid out as the section describes;
* the barrel-plating section (issue #11476, #11502) parses both of its
  declarations, the profiles it names record the published average it
  shows, its wall and bore precedence and its per-path unknown-guarantee
  warning are what the rule reports, its capacities are the barrel model's,
  and every malformation it lists is rejected when the sidecar loads;
* the DRC guide's ``--current-paths`` mention links to the schema section.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from kicad_tools.cli.check_cmd import _barrel_transfer_text
from kicad_tools.manufacturers import (
    BarrelPlatingSpec,
    load_barrel_plating,
    load_design_rules_from_yaml,
)
from kicad_tools.physics.ampacity import (
    VIA_PLATING_THICKNESS_MM,
    via_barrel_current_capacity,
    width_for_current,
)
from kicad_tools.router.current_paths import (
    BarrelPlatingDeclarationError,
    CaseContribution,
    CurrentPathSidecar,
    CurrentPathSpec,
    MeasurementSpec,
    OperatingCase,
    PathEndpoint,
    dump_current_path_specs,
    parse_current_path_sidecar,
    parse_current_path_specs,
    resolve_current_path,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from kicad_tools.validate.violations import DRCViolation
from tests.test_current_paths_shared_shunt_11165 import _one_oz, _two_branch_pcb
from tests.test_path_ampacity_check import _add_pad_footprint

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_MD = REPO_ROOT / "docs" / "reference" / "cli.md"
DRC_GUIDE = REPO_ROOT / "docs" / "guides" / "drc-and-validation.md"

SCHEMA_HEADING = "#### Declared branch current paths (`--current-paths`)"
CASES_HEADING = "##### Operating cases"
NET = "/VOUT"
# The example's copper is 1.0 mm wide on an external layer (``F.Cu``, the
# checker's default 10 C rise): it clears 2 A on 1 oz copper (0.781 mm) and not
# the 4 A of ``load+holdup`` (2.033 mm). On an inner layer 2 A would need 2.033 mm.
COPPER_WIDTH_MM = 1.0
FEED_MIDPOINT = (40.0, 50.0)  # midway from J1.1 (20, 50) to the junction (60, 50)

_FENCE = re.compile(r"^(```|~~~).*?^\1", re.DOTALL | re.MULTILINE)
_JSON_BLOCK = re.compile(r"```json\n(.*?)\n```", re.DOTALL)
# The prose illustration that follows the published ``burst`` case, matched on
# whitespace-normalized text so a reflow of the paragraph cannot break it.
_BURST_ILLUSTRATION = re.compile(
    r'`VOUT_LOAD` declaring `"pulsed_a": (?P<load>[\d.]+)` and `VOUT_HOLDUP` '
    r'`"pulsed_a": (?P<holdup>[\d.]+)`, both at `"duty_cycle": (?P<duty>[\d.]+)`, '
    r"the `burst` case puts (?P<base>[\d.]+) A on the shared feed between pulses and "
    r"(?P<peak>[\d.]+) A at the coincident peak, and sizes the feed for their "
    r"(?P<rms>[\d.]+) A RMS"
)
# A row of the "Current on the shared feed" table, and the sentences stating
# the IPC-2221 widths for the example's 1.0 mm copper, on an external layer
# and then on an inner one.
_FEED_TABLE_ROW = re.compile(
    r"^\| `(?P<case>[\w+-]+)` \| \*{0,2}(?P<amps>[\d.]+) A\*{0,2} \|", re.MULTILINE
)
_WIDTH_SENTENCE = re.compile(
    r"(?P<alone>[\d.]+) A needs (?P<alone_mm>[\d.]+) mm and "
    r"(?P<together>[\d.]+) A needs (?P<together_mm>[\d.]+) mm"
)
_INNER_WIDTH_SENTENCE = re.compile(
    r"On an inner layer the same currents need "
    r"(?P<alone_mm>[\d.]+) mm and (?P<together_mm>[\d.]+) mm"
)


def _section(markdown: str, heading: str) -> str:
    """Text under the first heading starting with ``heading``, to the next peer."""
    level = len(heading) - len(heading.lstrip("#"))
    match = re.search(
        rf"^{re.escape(heading)}[^\n]*\n(.*?)(?=^#{{1,{level}}} |\Z)",
        markdown,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"{heading!r} section is missing"
    return match.group(1)


def _cases_section() -> str:
    """The published "Operating cases" subsection."""
    return _section(CLI_MD.read_text(encoding="utf-8"), CASES_HEADING)


def _bullet(lead_in: str) -> str:
    """The subsection's bullet whose bold lead-in is ``lead_in``, whitespace-normalized."""
    match = re.search(
        rf"^- \*\*{re.escape(lead_in)}\*\* (?P<text>.*?)(?=^- |\n\n|\Z)",
        _cases_section(),
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"the {lead_in!r} bullet is missing from the Operating cases section"
    return " ".join(match.group("text").split())


def _published_cases_json() -> tuple[str, str]:
    """The section's two JSON blocks, verbatim: the sidecar and the ``burst`` case."""
    blocks = _JSON_BLOCK.findall(_cases_section())
    assert len(blocks) == 2, f"expected the sidecar and the burst case, got {len(blocks)}"
    return blocks[0], blocks[1]


def _published_sidecar() -> CurrentPathSidecar:
    return parse_current_path_sidecar(json.loads(_published_cases_json()[0]))


def _burst_case(overlap: str | None) -> OperatingCase:
    """The published ``burst`` case, its ``pulse_overlap`` replaced by ``overlap``."""
    data = json.loads(_published_cases_json()[1])
    data["pulse_overlap"] = overlap
    (case,) = parse_current_path_sidecar({"paths": [], "cases": [data]}).cases
    return case


def _pulsed(
    peaks: tuple[float | None, ...], duties: tuple[float | None, ...]
) -> list[CurrentPathSpec]:
    """The published paths, each declaring the given pulse and duty cycle."""
    return [
        dataclasses.replace(spec, pulsed_a=peak, duty_cycle=duty)
        for spec, peak, duty in zip(_published_sidecar().specs, peaks, duties, strict=True)
    ]


def _case_findings(
    specs: Sequence[CurrentPathSpec], cases: Sequence[OperatingCase]
) -> list[DRCViolation]:
    """What ``cases`` themselves report on the documented board.

    A case finding's first item is the case name; the per-path findings the
    same check still raises name the path instead.
    """
    results = PathAmpacityRule(specs=specs, cases=cases).check(_documented_board(), _one_oz())
    names = {case.name for case in cases}
    return [v for v in results.violations if v.items[:1] and v.items[0] in names]


def _documented_feed_currents() -> dict[str, float]:
    """The "Current on the shared feed" table: case name -> published amps."""
    rows = _FEED_TABLE_ROW.findall(_cases_section())
    assert len(rows) == 3, rows
    return {case: float(amps) for case, amps in rows}


def _feed_findings(
    specs: Sequence[CurrentPathSpec], case: OperatingCase, board: PCB
) -> list[DRCViolation]:
    """What ``case`` reports on the shared feed of ``board`` for paths declared as ``specs``."""
    results = PathAmpacityRule(specs=specs, cases=[case]).check(board, _one_oz())
    return [v for v in results.violations if v.location == pytest.approx(FEED_MIDPOINT)]


def _documented_board(*, feed_width: float = COPPER_WIDTH_MM) -> PCB:
    """The example's layout: J1.1 feeds a junction that splits to J2.1 and U3.1."""
    pcb = PCB.create(width=200, height=120, center=False)
    for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET)
    for start, end, width in (
        (("J1", "1"), (60, 50), feed_width),
        ((60, 50), ("J2", "1"), COPPER_WIDTH_MM),
        ((60, 50), ("U3", "1"), COPPER_WIDTH_MM),
    ):
        pcb.add_trace(start, end, width=width, layer="F.Cu", net=NET)
    return pcb


def test_operating_case_sidecar_parses_with_its_cases() -> None:
    sidecar = _published_sidecar()
    assert [spec.name for spec in sidecar.specs] == ["VOUT_LOAD", "VOUT_HOLDUP"]
    assert all(spec.net_name == NET for spec in sidecar.specs)
    assert [
        (case.name, [(c.path, c.current_a) for c in case.contributions]) for case in sidecar.cases
    ] == [
        ("load+holdup", [("VOUT_LOAD", 2.0), ("VOUT_HOLDUP", 2.0)]),
        ("holdup-only", [("VOUT_HOLDUP", 2.0)]),
        ("holdup-discharge", [("VOUT_LOAD", 2.0), ("VOUT_HOLDUP", -2.0)]),
    ]


@pytest.mark.parametrize("case_name", ["load+holdup", "holdup-only", "holdup-discharge"])
def test_each_case_places_the_documented_current_on_the_shared_feed(case_name: str) -> None:
    sidecar = _published_sidecar()
    amps = _documented_feed_currents()[case_name]
    case = next(c for c in sidecar.cases if c.name == case_name)
    board, rules = _documented_board(), _one_oz()

    # On a feed too narrow for any current in the table, with the paths rated
    # far below them, the finding states exactly what the case puts there: a
    # cancelled case has nothing to report.
    rated_low = [dataclasses.replace(spec, continuous_a=0.01) for spec in sidecar.specs]
    findings = _feed_findings(rated_low, case, _documented_board(feed_width=0.5))
    assert len(findings) == (0 if amps == 0 else 1), findings
    if amps:
        assert f"combined {amps:g}A" in findings[0].message

    # As published, each path's own declared current already covers the feed
    # up to that current: only a larger total is news.
    results = PathAmpacityRule(specs=sidecar.specs, cases=[case]).check(board, rules)
    if amps <= max(spec.continuous_a for spec in sidecar.specs):
        assert (results.errors, results.warnings) == ([], [])
        return
    (error,) = results.errors
    assert results.warnings == []
    assert error.message.startswith(
        f"Operating case {case_name!r} (VOUT_LOAD +2A, VOUT_HOLDUP +2A)"
    )
    assert error.location == pytest.approx(FEED_MIDPOINT)
    assert error.actual_value == pytest.approx(COPPER_WIDTH_MM)
    assert error.required_value == pytest.approx(2.033, abs=1e-3)


def test_published_ipc_2221_widths_are_what_the_checker_requires() -> None:
    text = " ".join(_cases_section().split())
    published = _WIDTH_SENTENCE.search(text)
    assert published, "the 1.0 mm copper sentence is missing from the Operating cases section"
    inner = _INNER_WIDTH_SENTENCE.search(text, published.end())
    assert inner, "the inner-layer widths are missing from the 1.0 mm copper sentence"
    for amps, widths in (
        (published["alone"], (published["alone_mm"], inner["alone_mm"])),
        (published["together"], (published["together_mm"], inner["together_mm"])),
    ):
        for layer, width in zip(("external", "internal"), widths, strict=True):
            required = width_for_current(float(amps), copper_weight_oz=1.0, layer=layer)
            assert f"{required:.3f}" == width, f"{amps} A on {layer}: {required:.3f} mm"


@pytest.mark.parametrize(
    ("case", "checker_says", "documented"),
    [
        pytest.param(
            OperatingCase("idle", (CaseContribution("VOUT_LOAD", 0.0),)),
            "zero or non-finite current",
            "`current_a` is zero or non-finite",
            id="zero-current",
        ),
        pytest.param(
            OperatingCase("idle", (CaseContribution("VOUT_LOAD", math.inf),)),
            "zero or non-finite current",
            "`current_a` is zero or non-finite",
            id="non-finite-current",
        ),
        pytest.param(
            OperatingCase("idle", ()),
            "lists no active path",
            "lists no contributions",
            id="no-contributions",
        ),
    ],
)
def test_bad_reference_bullet_covers_zero_current_and_no_contributions(
    case: OperatingCase, checker_says: str, documented: str
) -> None:
    """What a case says about itself blocks a verdict too: an `error`, never a skip."""
    (finding,) = _case_findings(_published_sidecar().specs, [case])
    assert finding.severity == "error"
    assert finding.message.startswith("Operating case 'idle' cannot be evaluated: ")
    assert checker_says in finding.message
    assert documented in _bullet("A bad reference blocks a verdict.")


def test_cases_are_judged_together_but_never_merged() -> None:
    sidecar = _published_sidecar()
    board, rules = _documented_board(), _one_oz()
    results = PathAmpacityRule(specs=sidecar.specs, cases=sidecar.cases).check(board, rules)
    assert [error.items[0] for error in results.errors] == ["load+holdup"]
    assert results.warnings == []


def test_sidecar_without_cases_keeps_the_independent_checks() -> None:
    sidecar = _published_sidecar()
    results = PathAmpacityRule(specs=sidecar.specs).check(_documented_board(), _one_oz())
    assert results.errors == []
    assert results.warnings == []


def test_pulse_overlap_example_parses() -> None:
    fragment = _published_cases_json()[1]
    (case,) = parse_current_path_sidecar({"paths": [], "cases": [json.loads(fragment)]}).cases
    assert case.name == "burst"
    assert case.pulse_overlap == "coincident"
    assert [(c.path, c.current_a) for c in case.contributions] == [
        ("VOUT_LOAD", 0.5),
        ("VOUT_HOLDUP", 0.5),
    ]


def test_burst_illustration_is_what_the_checker_sizes_the_feed_for() -> None:
    published = _BURST_ILLUSTRATION.search(" ".join(_cases_section().split()))
    assert published, "the burst illustration is missing from the Operating cases section"
    duty = float(published["duty"])
    specs = _pulsed((float(published["load"]), float(published["holdup"])), (duty, duty))
    case = _burst_case("coincident")
    between = sum(c.current_a for c in case.contributions)
    peak = between
    for contribution in case.contributions:
        pulsed_a = next(spec.pulsed_a for spec in specs if spec.name == contribution.path)
        assert pulsed_a is not None
        peak += pulsed_a - contribution.current_a
    rms = math.sqrt(duty * peak**2 + (1 - duty) * between**2)
    assert (float(published["base"]), float(published["peak"])) == pytest.approx((between, peak))
    assert float(published["rms"]) == pytest.approx(rms, abs=0.005)
    findings = _case_findings(specs, [case])
    (finding,) = [v for v in findings if v.severity == "error"]
    (missing,) = [v for v in findings if v.severity == "warning"]
    assert "pulse_duration_s" in missing.message
    assert set(missing.items) >= {"burst", "VOUT_LOAD", "VOUT_HOLDUP"}
    assert f"combined {rms:.4g}A" in finding.message
    assert finding.location == pytest.approx(FEED_MIDPOINT)


@pytest.mark.parametrize(
    ("overlap", "duties", "not_determined", "checker_says", "row", "documented"),
    [
        (
            None,
            (0.1, 0.1),
            "combined RMS and peak current",
            "'pulse_overlap'",
            "| omitted |",
            "RMS **and** peak are undetermined",
        ),
        (
            "coincident",
            (0.1, 0.25),
            "combined RMS current",
            "common 'duty_cycle'",
            '| `"coincident"` |',
            "The same `duty_cycle` on every pulsed path",
        ),
        (
            "disjoint",
            (0.7, 0.7),
            "combined RMS current",
            "summing to at most 1",
            '| `"disjoint"` |',
            "`duty_cycle` on every pulsed path, summing to at most 1",
        ),
        (
            "bounded",
            (0.1, None),
            "combined RMS current",
            "'duty_cycle'",
            '| `"bounded"` |',
            "Exactly two pulsed paths, each with a declared `duty_cycle`",
        ),
    ],
)
def test_pulse_overlap_rows_match_what_the_checker_reports(
    overlap: str | None,
    duties: tuple[float | None, float | None],
    not_determined: str,
    checker_says: str,
    row: str,
    documented: str,
) -> None:
    """A row's unmet requirement leaves exactly the quantity the row names."""
    findings = _case_findings(_pulsed((4.0, 4.0), duties), [_burst_case(overlap)])
    (warning,) = [v for v in findings if "NOT determined" in v.message]
    assert warning.severity == "warning"
    assert warning.message.startswith(
        f"Operating case 'burst': {not_determined} on copper shared by "
        "VOUT_LOAD, VOUT_HOLDUP is NOT determined"
    )
    assert checker_says in warning.message
    (table_row,) = [line for line in _cases_section().splitlines() if line.startswith(row)]
    assert documented in table_row


def test_disjoint_pulses_with_duties_summing_to_one_at_most_are_determined() -> None:
    findings = _case_findings(_pulsed((4.0, 4.0), (0.3, 0.3)), [_burst_case("disjoint")])
    assert not any("NOT determined" in v.message for v in findings)


def test_bounded_unequal_duty_pulses_report_phase_independent_rms_bound() -> None:
    specs = [
        dataclasses.replace(spec, pulsed_a=peak, duty_cycle=duty, pulse_duration_s=dur)
        for spec, peak, duty, dur in zip(
            _published_sidecar().specs,
            (6.0, 4.0),
            (0.2, 0.05),
            (0.0005, 0.15),
            strict=True,
        )
    ]
    findings = _case_findings(specs, [_burst_case("bounded")])
    assert not any("NOT determined" in v.message for v in findings)
    assert any("phase-independent RMS bound" in v.message for v in findings)
    assert any(
        "shared pulse fusing was not checked" in v.message and "relative pulse edges" in v.message
        for v in findings
    )


@pytest.mark.parametrize("overlap", [None, "coincident", "disjoint", "bounded"])
def test_pulse_overlap_is_read_only_where_two_pulsed_members_share_copper(
    overlap: str | None,
) -> None:
    """Only one of the two paths pulses, so nothing about the feed is left open."""
    findings = _case_findings(_pulsed((4.0, None), (0.7, None)), [_burst_case(overlap)])
    assert not any("NOT determined" in v.message for v in findings)


MEASUREMENTS_HEADING = "##### Shunt measurements: what a sense reading means (`measurements`)"


def _measurements_section() -> str:
    return _section(CLI_MD.read_text(encoding="utf-8"), MEASUREMENTS_HEADING)


def _published_measurement_blocks() -> tuple[str, str]:
    """The section's two JSON blocks, verbatim: the sidecar and the exclusive-state claim."""
    blocks = _JSON_BLOCK.findall(_measurements_section())
    assert len(blocks) == 2, f"expected the sidecar and the exclusive claim, got {len(blocks)}"
    return blocks[0], blocks[1]


def _published_measurements_sidecar() -> CurrentPathSidecar:
    return parse_current_path_sidecar(json.loads(_published_measurement_blocks()[0]))


def _published_exclusive_measurement() -> MeasurementSpec:
    (measurement,) = parse_current_path_sidecar(
        {"paths": [], "measurements": [json.loads(_published_measurement_blocks()[1])]}
    ).measurements
    return measurement


def _measurement_findings(sidecar: CurrentPathSidecar) -> list[DRCViolation]:
    """What ``path_ampacity`` reports for the sidecar's measurements on the two-branch board."""
    rule = PathAmpacityRule(specs=sidecar.specs, measurements=sidecar.measurements)
    return rule.check(_two_branch_pcb(), _one_oz()).violations


def _kinds(findings: Sequence[DRCViolation]) -> list[str | None]:
    return [v.measurement_kind for v in findings if v.measurement_kind is not None]


def test_measurements_example_parses_with_its_paths() -> None:
    sidecar = _published_measurements_sidecar()
    assert [spec.name for spec in sidecar.specs] == ["Q3B_to_R9", "Q4B_to_R9"]
    assert all(spec.net_name == "/BANK_RET" for spec in sidecar.specs)
    assert [(m.name, m.quantity, m.branch) for m in sidecar.measurements] == [
        ("R9_BANK3", "branch", "Q3B_to_R9"),
        ("R9_TOTAL", "total", None),
    ]
    assert all(m.shunt.label() == "R9.1" for m in sidecar.measurements)
    assert all((m.sense_ref, m.sense_pads) == ("U3", ("3", "4")) for m in sidecar.measurements)


def test_measurements_section_states_what_the_checker_reports() -> None:
    """The section's ambiguity, exclusivity and total claims are what ``path_ampacity`` reports."""
    sidecar = _published_measurements_sidecar()
    (bank3, total) = sidecar.measurements
    findings = _measurement_findings(sidecar)
    (ambiguity,) = [v for v in findings if v.measurement_kind == "shared_shunt_ambiguity"]
    assert ambiguity.severity == "error"
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in ambiguity.message
    (record,) = [v for v in findings if v.measurement_kind == "total_current"]
    assert record.severity == "info"
    assert "Q3B_to_R9 (Q3B.2 -> R9.1)" in record.message
    assert "Q4B_to_R9 (Q4B.2 -> R9.1)" in record.message
    # Every measurement finding is about which branch a reading belongs to.
    assert all(v.rule_id == "path_ampacity" for v in findings)
    assert not any("width" in v.message or "too narrow" in v.message for v in findings)
    assert all(v.actual_value is None and v.required_value is None for v in findings)
    assert _kinds(findings) == ["shared_shunt_ambiguity", "total_current"]

    # The published exclusive-state claim clears the ambiguity ...
    exclusive = _published_exclusive_measurement()
    assert exclusive.exclusive_with[0].path == "Q4B_to_R9"
    justified = _measurement_findings(dataclasses.replace(sidecar, measurements=[exclusive]))
    assert not [v for v in justified if v.severity != "info"]
    assert _kinds(justified) == ["exclusive_state_declared"]
    # ... and the same entry with a blank justification is missing evidence, nothing else.
    blank = dataclasses.replace(
        exclusive,
        exclusive_with=(dataclasses.replace(exclusive.exclusive_with[0], justification="  "),),
    )
    evidence = _measurement_findings(dataclasses.replace(sidecar, measurements=[blank]))
    assert _kinds(evidence) == ["missing_operating_state_evidence"]
    assert evidence[0].severity == "error"


@pytest.mark.parametrize(
    ("kind", "severity"),
    [
        ("shared_shunt_ambiguity", "error"),
        ("missing_operating_state_evidence", "error"),
        ("measurement_unevaluable", "error"),
        ("total_current", "info"),
        ("exclusive_state_declared", "info"),
    ],
)
def test_measurement_kind_table_rows_match_the_checker(kind: str, severity: str) -> None:
    """Each row of the kind table is a kind the checker emits, at that severity."""
    assert f"| `{kind}` | `{severity}` |" in _measurements_section()
    sidecar = _published_measurements_sidecar()
    (bank3, total) = sidecar.measurements
    (entry,) = _published_exclusive_measurement().exclusive_with
    variants = {
        "shared_shunt_ambiguity": [bank3],
        "missing_operating_state_evidence": [
            dataclasses.replace(
                bank3, exclusive_with=(dataclasses.replace(entry, justification=""),)
            )
        ],
        "measurement_unevaluable": [dataclasses.replace(bank3, branch="Q3B_to_R9_")],
        "total_current": [total],
        "exclusive_state_declared": [_published_exclusive_measurement()],
    }
    findings = _measurement_findings(dataclasses.replace(sidecar, measurements=variants[kind]))
    assert kind in _kinds(findings)
    emitted = [v for v in findings if v.measurement_kind == kind]
    assert {v.severity for v in emitted} == {severity}


def test_measurements_section_links_the_unevaluable_and_exclusivity_claims() -> None:
    """The prose names the unevaluable cases and the misaimed-entry behaviour the checker has."""
    text = " ".join(_measurements_section().split())
    assert "an unknown or shared `branch` name" in text
    assert "does not reach the pad" in text
    assert "the real other branch stays an ambiguity" in text
    sidecar = _published_measurements_sidecar()
    (bank3, _) = sidecar.measurements
    misaimed = dataclasses.replace(
        bank3,
        exclusive_with=(
            dataclasses.replace(_published_exclusive_measurement().exclusive_with[0], path="NOPE"),
        ),
    )
    kinds = _kinds(_measurement_findings(dataclasses.replace(sidecar, measurements=[misaimed])))
    assert kinds == ["missing_operating_state_evidence", "shared_shunt_ambiguity"]


TAP_HEADING = "##### Low-current tap on a verified doubled rail (`branch_check`)"


def _tap_section() -> str:
    return _section(CLI_MD.read_text(encoding="utf-8"), TAP_HEADING)


def _published_tap_spec() -> CurrentPathSpec:
    blocks = _JSON_BLOCK.findall(_tap_section())
    assert len(blocks) == 1, f"expected the probe declaration, got {len(blocks)}"
    (spec,) = parse_current_path_specs([json.loads(blocks[0])])
    return spec


def _doubled_rail_board() -> PCB:
    """The example's node: coincident 5.5 mm rails between J1.1 and J2.1, a 0.4 mm spur to U3.1."""
    pcb = PCB.create(width=200, height=120, center=False)
    for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET)
    pcb.add_trace(("J1", "1"), (60, 50), width=5.5, layer="F.Cu", net=NET)
    pcb.add_trace((60, 50), ("J2", "1"), width=5.5, layer="F.Cu", net=NET)
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=5.5, layer="B.Cu", net=NET)
    pcb.add_trace((60, 50), ("U3", "1"), width=0.4, layer="F.Cu", net=NET)
    return pcb


def test_branch_check_example_parses() -> None:
    spec = _published_tap_spec()
    assert spec.branch_check == "conservative"
    assert (spec.source.label(), spec.sink.label()) == ("J1.1", "U3.1")
    assert spec.continuous_a == 0.001
    assert spec.reinforcement_eligible is False


def test_branch_check_section_states_what_the_resolver_does() -> None:
    """The section's 40 mm / 160 mm arms and takeoff are what the resolver finds (issue #10799)."""
    text = " ".join(_tap_section().split())
    assert "40 mm of front copper or by 160 mm" in text
    assert "stays `ambiguous` saying why" in text
    board = _doubled_rail_board()
    probe = dataclasses.replace(_published_tap_spec(), net_name=NET)
    published = resolve_current_path(board, probe)
    assert published.status == "resolved"
    assert published.branch_proof is not None
    assert published.branch_proof.takeoff == (60.0, 50.0)
    assert [
        round(sum(math.dist(s.start, s.end) for s in arm)) for arm in published.branch_proof.arms
    ] == [40, 160]
    assert sum(math.dist(s.start, s.end) for s in published.branch_proof.spur) == pytest.approx(
        20.0
    )
    # Without the option the same declaration is the ambiguous one the section opens with.
    plain = dataclasses.replace(probe, branch_check=None)
    assert resolve_current_path(board, plain).status == "ambiguous"
    # ...and the 30 A declaration over the same copper resolves as one parallel group.
    force = dataclasses.replace(
        probe,
        name="BANK_FORCE",
        sink=PathEndpoint("J2", "1"),
        continuous_a=30.0,
        reinforcement_eligible=True,
        branch_check=None,
    )
    resolved = resolve_current_path(board, force)
    assert resolved.status == "resolved"
    assert len(resolved.parallel_groups) == 1


BARREL_HEADING = "##### Plated-barrel hole-wall copper and bore tolerance (`barrel_plating`)"
#: The ``--mfr`` profiles the section says carry hole-wall data, by the YAML
#: file id the loader reads (``jlcpcb_tier1`` backs ``--mfr jlcpcb-tier1``),
#: and the ``--mfr`` profiles it says record none.
PROFILES_WITH_WALL_DATA = {"jlcpcb": "jlcpcb", "jlcpcb-tier1": "jlcpcb_tier1"}
PROFILES_WITHOUT_WALL_DATA = ("oshpark", "pcbway", "seeed", "flashpcb")
PROFILE_FILE_IDS = {**PROFILES_WITH_WALL_DATA, **{m: m for m in PROFILES_WITHOUT_WALL_DATA}}
# The sentence stating the three capacities at the minimum finished bore, and
# the one stating JLCPCB's lower bore tolerance, on whitespace-normalized text.
_BARREL_NUMBERS = re.compile(
    r"a barrel carrying (?P<amps>[\d.]+) A passes at the model's "
    r"(?P<default_um>[\d.]+) µm default \((?P<default_a>[\d.]+) A\) and at the "
    r"published (?P<average_um>[\d.]+) µm average \((?P<average_a>[\d.]+) A\), "
    r"but falls short at a confirmed (?P<minimum_um>[\d.]+) µm minimum "
    r"\((?P<minimum_a>[\d.]+) A\)"
)
_BARREL_BORE = re.compile(
    r"gives a −(?P<minus>[\d.]+) mm lower bore tolerance, so a "
    r"(?P<nominal>[\d.]+) mm bore finishes as small as (?P<finished>[\d.]+) mm"
)
_BARREL_RECORD_FIELDS = re.compile(r"`barrel_transfers` entries \((?P<fields>[^)]*)\)")


def _barrel_section() -> str:
    return _section(CLI_MD.read_text(encoding="utf-8"), BARREL_HEADING)


def _published_barrel_blocks() -> tuple[str, str]:
    """The section's two JSON blocks, verbatim: the sidecar and the published average."""
    blocks = _JSON_BLOCK.findall(_barrel_section())
    assert len(blocks) == 2, f"expected the sidecar and the published average, got {len(blocks)}"
    return blocks[0], blocks[1]


def _published_barrel_sidecar() -> CurrentPathSidecar:
    return parse_current_path_sidecar(json.loads(_published_barrel_blocks()[0]))


def _published_average() -> BarrelPlatingSpec:
    declared = parse_current_path_sidecar(
        {"paths": [], "barrel_plating": json.loads(_published_barrel_blocks()[1])}
    ).barrel_plating
    assert declared is not None
    return declared


def _barrel_board(*, layer_changes: int = 1) -> PCB:
    """The example's copper: J1.1 to J2.1 on /VBUS through 0, 1 or 2 plated 3.00 mm barrels."""
    pcb = PCB.create(width=200, height=120, center=False)
    for ref, x in (("J1", 20), ("J2", 120)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=50, net="/VBUS")
    layer, start = "F.Cu", ("J1", "1")
    for x in {0: (), 1: (60,), 2: (50, 70)}[layer_changes]:
        pcb.add_trace(start, (x, 50), width=8.0, layer=layer, net="/VBUS")
        pcb.add_via(x, 50, size=3.4, drill=3.0, net="/VBUS")
        start, layer = (x, 50), "B.Cu" if layer == "F.Cu" else "F.Cu"
    pcb.add_trace(start, ("J2", "1"), width=8.0, layer=layer, net="/VBUS")
    return pcb


def _barrel_rule(
    declared: BarrelPlatingSpec | None, mfr: str | None, *, layer_changes: int = 1
) -> tuple[list[dict[str, object]], list[DRCViolation]]:
    """The example's barrel-transfer records and findings under ``mfr`` and ``declared``.

    ``mfr`` is a ``--mfr`` name whose profile supplies the design rules;
    ``None`` is a rule built on hand-set 1 oz rules with no manufacturer.
    """
    rules = (
        _one_oz()
        if mfr is None
        else load_design_rules_from_yaml(PROFILE_FILE_IDS[mfr])["2layer_1oz"]
    )
    sidecar = _published_barrel_sidecar()
    rule = PathAmpacityRule(specs=sidecar.specs, manufacturer_id=mfr, barrel_plating=declared)
    results = rule.check(_barrel_board(layer_changes=layer_changes), rules)
    (record,) = rule.screenings
    transfers = cast(list[dict[str, object]], record["barrel_transfers"])
    return transfers, results.violations


def _capacity_errors(findings: Sequence[DRCViolation]) -> list[DRCViolation]:
    return [v for v in findings if "combined capacity" in v.message]


def _guarantee_warnings(findings: Sequence[DRCViolation]) -> list[DRCViolation]:
    return [v for v in findings if "is not guaranteed" in v.message]


def test_barrel_plating_example_parses_and_its_profiles_record_the_published_average() -> None:
    sidecar = _published_barrel_sidecar()
    (spec,) = sidecar.specs
    assert (spec.name, spec.net_name, spec.source.label(), spec.sink.label()) == (
        "VBUS_BANK",
        "/VBUS",
        "J1.1",
        "J2.1",
    )
    assert spec.reinforcement_eligible is True
    confirmed = sidecar.barrel_plating
    assert confirmed == BarrelPlatingSpec(
        min_wall_um=17.0,
        bore_minus_mm=0.08,
        basis="order_confirmed",
        source="JLCPCB order 12345 confirmation",
        retrieved="2026-12-02",
        label="JLCPCB order 12345",
    )
    assert (confirmed.wall_kind, confirmed.guarantee) == ("minimum", "confirmed_minimum")
    # ``kct route`` re-emits the section through dump_current_path_specs.
    reemitted = dump_current_path_specs(sidecar.specs, barrel_plating=confirmed)
    assert reemitted["barrel_plating"] == confirmed.to_dict()
    assert parse_current_path_sidecar(reemitted).barrel_plating == confirmed

    average = _published_average()
    assert (average.wall_kind, average.guarantee, average.bore_minus_mm) == (
        "average",
        "unknown",
        0.08,
    )
    # The section says the two JLCPCB profiles record that declaration and the
    # rest record nothing rather than borrow it.
    text = " ".join(_barrel_section().split())
    for mfr, file_id in PROFILES_WITH_WALL_DATA.items():
        assert load_barrel_plating(file_id) == average, mfr
        assert f"`{mfr}`" in text, mfr
    for mfr in PROFILES_WITHOUT_WALL_DATA:
        assert load_barrel_plating(mfr) is None, mfr
        assert f"`{mfr}`" in text, mfr


def test_barrel_plating_numbers_are_what_the_model_reports() -> None:
    text = " ".join(_barrel_section().split())
    numbers = _BARREL_NUMBERS.search(text)
    assert numbers, "the 7.35 A sentence is missing from the barrel-plating section"
    bore = _BARREL_BORE.search(text)
    assert bore, "the finished-bore sentence is missing from the barrel-plating section"
    profile = load_barrel_plating("jlcpcb")
    assert profile is not None and profile.average_wall_um is not None
    assert profile.bore_minus_mm == pytest.approx(float(bore["minus"]))
    finished = float(bore["finished"])
    assert float(bore["nominal"]) - profile.bore_minus_mm == pytest.approx(finished)
    # Each capacity is the barrel model's at that wall and the minimum bore ...
    for wall, capacity in (
        ("default_um", "default_a"),
        ("average_um", "average_a"),
        ("minimum_um", "minimum_a"),
    ):
        model = via_barrel_current_capacity(finished, plating_mm=float(numbers[wall]) / 1000)
        assert f"{model:.2f}" == numbers[capacity], wall
    # ... the walls are the model default and the profile's own average ...
    assert float(numbers["default_um"]) == pytest.approx(VIA_PLATING_THICKNESS_MM * 1000)
    assert float(numbers["average_um"]) == pytest.approx(profile.average_wall_um)
    # ... and the verdict the sentence states follows at the example's current.
    amps = float(numbers["amps"])
    assert _published_barrel_sidecar().specs[0].continuous_a == pytest.approx(amps)
    assert float(numbers["average_a"]) >= amps > float(numbers["minimum_a"])


def test_barrel_plating_section_states_the_precedence_the_rule_applies() -> None:
    """Wall: sidecar over profile over the model default. Bore: the sidecar's when stated, else the profile's."""
    confirmed = _published_barrel_sidecar().barrel_plating
    jlcpcb = load_barrel_plating("jlcpcb")
    assert confirmed is not None and jlcpcb is not None

    # The sidecar's confirmed minimum governs the wall, its bore tolerance the bore.
    (transfer,), findings = _barrel_rule(confirmed, "jlcpcb")
    assert (transfer["wall_um"], transfer["wall_kind"], transfer["wall_basis"]) == (
        17.0,
        "minimum",
        "order_confirmed",
    )
    assert (transfer["wall_guarantee"], transfer["wall_source"]) == ("confirmed_minimum", "sidecar")
    assert transfer["wall_provenance"] == transfer["bore_provenance"] == confirmed.to_dict()
    assert (transfer["nominal_bore_mm"], transfer["min_finished_bore_mm"]) == (
        3.0,
        pytest.approx(2.92),
    )
    assert transfer["capacity_a"] == pytest.approx(
        via_barrel_current_capacity(2.92, plating_mm=0.017)
    )
    assert transfer["status"] == "capacity_shortfall"
    (error,) = _capacity_errors(findings)
    assert error.severity == "error"
    assert error.actual_value == pytest.approx(transfer["capacity_a"])
    assert error.required_value == pytest.approx(7.35)
    for text in (
        "3.000mm nominal bore",
        "2.920mm minimum finished bore",
        "17um wall",
        "minimum hole-wall copper, order confirmed",
        "confirmed minimum",
    ):
        assert text in error.message, text
    assert _guarantee_warnings(findings) == []

    # A minimum stated without a bore tolerance keeps the profile's.
    (transfer,), findings = _barrel_rule(
        dataclasses.replace(confirmed, bore_minus_mm=None), "jlcpcb"
    )
    assert transfer["wall_source"] == "sidecar"
    assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
    assert transfer["bore_provenance"] == jlcpcb.to_dict()
    (error,) = _capacity_errors(findings)
    assert "2.920mm minimum finished bore" in error.message

    # ``0`` states "no tolerance" explicitly.
    (transfer,), findings = _barrel_rule(
        dataclasses.replace(confirmed, bore_minus_mm=0.0), "jlcpcb"
    )
    assert transfer["min_finished_bore_mm"] == 3.0
    assert (
        transfer["bore_provenance"] == dataclasses.replace(confirmed, bore_minus_mm=0.0).to_dict()
    )
    (error,) = _capacity_errors(findings)
    assert "3.000mm bore, no bore tolerance applied" in error.message
    assert error.actual_value == pytest.approx(via_barrel_current_capacity(3.0, plating_mm=0.017))

    # Without a sidecar wall the profile's published average governs: a pass
    # whose guarantee is unknown.
    (transfer,), findings = _barrel_rule(None, "jlcpcb")
    assert (transfer["wall_um"], transfer["wall_kind"], transfer["wall_basis"]) == (
        18.0,
        "average",
        "capability_page",
    )
    assert (transfer["wall_guarantee"], transfer["wall_source"]) == (
        "unknown",
        "manufacturer_profile",
    )
    assert transfer["wall_provenance"] == jlcpcb.to_dict()
    assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
    assert transfer["capacity_a"] == pytest.approx(
        via_barrel_current_capacity(2.92, plating_mm=0.018)
    )
    assert transfer["status"] == "pass"
    assert _capacity_errors(findings) == []
    assert len(_guarantee_warnings(findings)) == 1

    # A profile without hole-wall data: the explicit model default at the
    # nominal bore, never a borrowed figure.
    (transfer,), findings = _barrel_rule(None, "pcbway")
    assert (
        transfer["wall_um"],
        transfer["wall_kind"],
        transfer["wall_basis"],
        transfer["wall_source"],
    ) == (20.0, "model_default", "model_default", "model_default")
    assert (transfer["wall_guarantee"], transfer["wall_provenance"]) == ("unknown", None)
    assert (transfer["bore_minus_mm"], transfer["min_finished_bore_mm"]) == (0.0, 3.0)
    assert transfer["capacity_a"] == pytest.approx(via_barrel_current_capacity(3.0))
    assert transfer["status"] == "pass"
    assert _capacity_errors(findings) == []
    assert len(_guarantee_warnings(findings)) == 1

    # The sidecar needs no profile data behind it.
    (transfer,), findings = _barrel_rule(confirmed, "pcbway")
    assert (transfer["wall_guarantee"], transfer["wall_source"]) == ("confirmed_minimum", "sidecar")
    assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
    assert _guarantee_warnings(findings) == []


def test_unknown_guarantee_warning_is_one_per_path_and_points_at_the_fix() -> None:
    """A sidecar average over two layer changes: one warning, naming what was assumed."""
    average = _published_average()
    transfers, findings = _barrel_rule(average, "jlcpcb", layer_changes=2)
    assert len(transfers) == 2
    assert all(
        transfer["wall_guarantee"] == "unknown" and transfer["wall_source"] == "sidecar"
        for transfer in transfers
    )
    (warning,) = _guarantee_warnings(findings)
    assert (warning.rule_id, warning.severity) == ("path_ampacity", "warning")
    assert warning.items == ("VBUS_BANK", "/VBUS")
    assert warning.actual_value is None and warning.required_value is None
    for text in (
        "is not guaranteed for manufacturer 'jlcpcb'",
        "18um wall",
        "average hole-wall copper",
        "capability page",
        "minimum guarantee unknown",
        f"({average.source}, retrieved {average.retrieved})",
        "3.000mm nominal bore, 2.920mm minimum finished bore",
        "a pass here does not establish the local wall",
        "'barrel_plating.min_wall_um' in the current-paths sidecar",
    ):
        assert text in warning.message, text
    assert _capacity_errors(findings) == []
    assert "one `warning` per path, however many layer changes it has" in " ".join(
        _barrel_section().split()
    )

    # The model default warns the same way under a profile without data.
    _, findings = _barrel_rule(None, "pcbway")
    (warning,) = _guarantee_warnings(findings)
    assert "20um wall" in warning.message and "model default" in warning.message
    assert "'pcbway'" in warning.message
    assert "3.000mm bore, no bore tolerance applied" in warning.message

    # A path without a layer change has nothing to warn about ...
    transfers, findings = _barrel_rule(None, "jlcpcb", layer_changes=0)
    assert transfers == [] and _guarantee_warnings(findings) == []

    # ... and a rule built without a manufacturer records the assumption silently.
    (transfer,), findings = _barrel_rule(None, None)
    assert (transfer["wall_guarantee"], transfer["wall_basis"]) == ("unknown", "model_default")
    assert findings == []


@pytest.mark.parametrize(
    ("mutation", "documented"),
    [
        pytest.param({"min_wall_um": None}, "No wall", id="no-wall"),
        pytest.param({"average_wall_um": 18.0}, "or both", id="both-walls"),
        pytest.param({"min_wall_um": 0.0}, "non-positive", id="zero-wall"),
        pytest.param({"min_wall_um": -1.0}, "non-positive", id="negative-wall"),
        pytest.param({"min_wall_um": math.nan}, "non-finite wall", id="nan-wall"),
        pytest.param({"min_wall_um": math.inf}, "non-finite wall", id="infinite-wall"),
        pytest.param({"bore_minus_mm": -0.01}, "a negative", id="negative-bore"),
        pytest.param({"bore_minus_mm": math.nan}, "non-finite `bore_minus_mm`", id="nan-bore"),
        pytest.param({"source": ""}, "a missing `source`", id="no-source"),
        pytest.param({"retrieved": "  "}, "`retrieved`", id="blank-retrieved"),
        pytest.param({"retrieved": "02/12/2026"}, "`YYYY-MM-DD` date", id="not-a-date"),
        pytest.param({"basis": ""}, "`basis`", id="no-basis"),
        pytest.param({"basis": "guess"}, "an unknown `basis`", id="unknown-basis"),
        pytest.param({"min_wall": 17.0}, "a key the section does not define", id="unknown-key"),
    ],
)
def test_barrel_plating_malformed_declarations_fail_closed_as_documented(
    mutation: dict[str, object], documented: str
) -> None:
    """Each malformation the section lists is rejected when the sidecar loads.

    ``BarrelPlatingDeclarationError`` is the kind ``kct check`` and ``kct
    route`` exit 1 on even for an auto-discovered sidecar (pinned by
    ``test_path_ampacity_barrel_plating_11476.py``).
    """
    assert documented in " ".join(_barrel_section().split()), documented
    payload = json.loads(_published_barrel_blocks()[0])
    payload["barrel_plating"].update(mutation)
    with pytest.raises(BarrelPlatingDeclarationError, match="barrel_plating"):
        parse_current_path_sidecar(payload)


def test_barrel_plating_section_that_is_not_an_object_is_rejected() -> None:
    text = " ".join(_barrel_section().split())
    assert "a section that is not an object" in text
    assert "even when the sidecar was auto-discovered" in text
    with pytest.raises(BarrelPlatingDeclarationError, match="must be an object"):
        parse_current_path_sidecar({"paths": [], "barrel_plating": "17 um, order confirmed"})


def test_barrel_plating_null_is_an_omitted_section_not_a_rejection() -> None:
    """The fail-closed text exempts ``null`` and says ``paths`` parse first."""
    text = " ".join(_barrel_section().split())
    assert "`null` is the exception: it reads as an omitted section" in text
    assert "only once `paths` has parsed" in text
    assert "auto-discovered sidecar whose `paths` are malformed is ignored" in text
    payload = json.loads(_published_barrel_blocks()[0])
    payload["barrel_plating"] = None
    assert parse_current_path_sidecar(payload).barrel_plating is None
    payload["barrel_plating"] = []
    with pytest.raises(BarrelPlatingDeclarationError, match="must be an object"):
        parse_current_path_sidecar(payload)


def test_barrel_plating_section_limits_screening_to_series_layer_changes() -> None:
    text = " ".join(_barrel_section().split())
    assert "**series** layer change" in text
    assert "merely stitches two continuous parallel traces" in text


def test_barrel_plating_section_separates_verbose_output_from_the_json_record() -> None:
    declared = _published_barrel_sidecar().barrel_plating
    assert declared is not None and declared.label
    (transfer,), _ = _barrel_rule(declared, "jlcpcb")
    line = _barrel_transfer_text(transfer)
    assert "17um minimum wall (order confirmed), guarantee confirmed minimum" in line
    assert declared.label not in line
    assert declared.source not in line
    assert declared.retrieved not in line
    assert transfer["wall_provenance"] == declared.to_dict()
    assert transfer["bore_provenance"] == declared.to_dict()

    for mfr, expected_wall in (
        ("jlcpcb", "18um average wall (capability page)"),
        ("pcbway", "20um wall (model default, no fabricator or order data)"),
    ):
        (transfer,), _ = _barrel_rule(None, mfr)
        assert f"{expected_wall}, minimum guarantee unknown" in _barrel_transfer_text(transfer)

    text = " ".join(_barrel_section().split())
    assert "resolved wall (minimum, average or model default), its basis and its guarantee" in text


def test_barrel_plating_record_fields_the_section_lists_are_what_the_record_carries() -> None:
    listed = _BARREL_RECORD_FIELDS.search(" ".join(_barrel_section().split()))
    assert listed, "the barrel_transfers field list is missing from the barrel-plating section"
    fields = re.findall(r"`(\w+)`", listed["fields"])
    assert len(fields) >= 10, fields
    (transfer,), _ = _barrel_rule(_published_barrel_sidecar().barrel_plating, "jlcpcb")
    assert set(fields) <= set(transfer), set(fields) - set(transfer)


def _heading_slugs(markdown: str) -> set[str]:
    """GitHub-style anchors of every heading outside a code fence."""
    slugs = set()
    for line in _FENCE.sub("", markdown).splitlines():
        heading = re.match(r"^#{1,6} (.+?)(?:\s+#+)?$", line)
        if heading:
            text = re.sub(r"[^\w\- ]", "", heading.group(1).lower())
            slugs.add(text.replace(" ", "-"))
    return slugs


def test_drc_guide_links_current_paths_to_the_schema_section() -> None:
    targets = re.findall(
        r"\[`--current-paths`\]\(([^)\s]+)\)", DRC_GUIDE.read_text(encoding="utf-8")
    )
    assert len(targets) == 1, targets
    path, _, fragment = targets[0].partition("#")
    assert (DRC_GUIDE.parent / path).resolve() == CLI_MD.resolve()
    slugs = _heading_slugs(CLI_MD.read_text(encoding="utf-8"))
    assert fragment in slugs
    assert fragment == _heading_slugs(SCHEMA_HEADING + "\n").pop()
