"""``kct creepage-compare``: before/after diff of two saved census reports (Issue #11268).

``kct creepage-compare BEFORE AFTER`` reads two ``kct creepage --format json``
documents and lists, per metric, the pairs a revision resolved, made fail or
pushed further under their requirement -- the trade a stable failing-pair
count hides.  It measures nothing: no board is read and nothing is written.

Covers the filer's scenario (5 failing pairs on both sides, two resolved and
two newly failing), the board / same-footprint / attach-zone split, waivers,
the three ways a comparison is unavailable (differing standard or voltage map,
a per-pair requirement difference, a scope or unresolved request on one side),
the worst-row rule, the JSON document, the three exit codes and the input
error paths.
"""

from __future__ import annotations

import json

import pytest

from kicad_tools.cli.commands.creepage_compare import EXIT_REGRESSION, run_creepage_compare_command
from kicad_tools.cli.parser import create_parser
from kicad_tools.creepage.compare import (
    METRICS,
    NOT_MEASURED_AFTER,
    NOT_MEASURED_BEFORE,
    REQUIREMENT_DIFFERS,
    STANDARD_DIFFERS,
    VOLTAGE_MAP_DIFFERS,
    ReportError,
    compare_reports,
    load_report,
    pair_identity,
)

VMAP = {
    "Negative bus gate": -400.0,
    "Positive switch source": 400.0,
    "Positive return drive": 0.0,
    "3.3 V": 3.3,
    "HV sense": 230.0,
    "Drive enable": 5.0,
    "PFC inductor": 380.0,
}

#: The filer's pairs (Issue #11268), as ``(HV net, other conductor)``.
BUS_GATE = ("Negative bus gate", "3.3 V")
SWITCH_3V3 = ("Positive switch source", "3.3 V")
SWITCH_RETURN = ("Positive switch source", "Positive return drive")
SENSE_3V3 = ("HV sense", "3.3 V")
SENSE_RETURN = ("HV sense", "Positive return drive")
GATE_RETURN = ("Negative bus gate", "Positive return drive")
ENABLE_3V3 = ("Drive enable", "3.3 V")
PFC_3V3 = ("PFC inductor", "3.3 V")

#: Which of them fail on each side: 5 before, 5 after, 3 in common.
FAILING_BEFORE = {BUS_GATE, SWITCH_3V3, SENSE_3V3, SENSE_RETURN, PFC_3V3}
FAILING_AFTER = {SENSE_3V3, SENSE_RETURN, PFC_3V3, SWITCH_RETURN, ENABLE_3V3}


def _row(
    net_a: str,
    net_b: str,
    *,
    creepage: float,
    required: float,
    layer: str = "F.Cu",
    item_a: str = "U1.1",
    item_b: str = "R1.2",
    clearance: float | None = None,
    required_clearance: float | None = 1.5,
    kind: str = "conductor",
    relationship: str = "board",
    **extra,
) -> dict:
    """A phase-2 census row whose air gap equals its surface path unless told."""
    if clearance is None:
        clearance = creepage
    margin = round(creepage - required, 4)
    creepage_pass = margin >= 0
    row = {
        "net_a": net_a,
        "net_b": net_b,
        "kind": kind,
        "layer": layer,
        "clearance_mm": clearance,
        "creepage_mm": creepage,
        "margin_mm": margin,
        "relationship": relationship,
        "required_creepage_mm": required,
        "governing_bound": "derived",
        "provenance": {},
        "witness": {
            "point_a_mm": [10.0, 10.0],
            "point_b_mm": [10.0 + clearance, 10.0],
            "item_a": item_a,
            "item_b": item_b,
        },
    }
    if required_clearance is None:
        row["pass"] = creepage_pass
    else:
        air = round(clearance - required_clearance, 4)
        row.update(
            {
                "required_clearance_mm": required_clearance,
                "clearance_margin_mm": air,
                "creepage_pass": creepage_pass,
                "clearance_pass": air >= 0,
                "pass": creepage_pass and air >= 0,
            }
        )
    row.update(extra)
    return row


def _report(pairs: list[dict], **overrides) -> dict:
    """A full-census report document around ``pairs``."""
    nets = {frozenset((row["net_a"], row["net_b"])) for row in pairs}
    failing = {frozenset((row["net_a"], row["net_b"])) for row in pairs if not row["pass"]}
    doc = {
        "board": "controller.kicad_pcb",
        "net_class": "HV",
        "min_mm": None,
        "standard": "iec60664",
        "standard_edition": "2020 (Ed. 3.0)",
        "working_voltage_v": None,
        "pollution_degree": 2,
        "material_group": "IIIa",
        "dimension_x_mm": 1.0,
        "insulation": "basic",
        "required_creepage_mm": None,
        "required_clearance_mm": None,
        "creepage_provenance": {},
        "clearance_provenance": {},
        "hv_nets": sorted({row["net_a"] for row in pairs}),
        "pair_count": len(pairs),
        "pairs": pairs,
        "passed": not failing,
        "gate_passed": all(
            row["pass"] or row.get("waived") or row.get("gate_pass") for row in pairs
        ),
        "waived_count": sum(1 for row in pairs if row.get("waived")),
        "netless_items": 0,
        "netless_treatment": "floating",
        "measured_net_pair_count": len(nets),
        "failing_measured_net_pair_count": len(failing),
        "voltage_source": "per-pair |dV| (voltage-map)",
        "voltage_map": VMAP,
        "edge_voltage_v": 0.0,
    }
    doc.update(overrides)
    return doc


def _phase1(pairs: list[dict], min_mm: float) -> dict:
    """A manual-``--min`` report: no standard, no clearance requirement."""
    return {
        "board": "controller.kicad_pcb",
        "net_class": "HV",
        "min_mm": min_mm,
        "hv_nets": sorted({row["net_a"] for row in pairs}),
        "pair_count": len(pairs),
        "pairs": pairs,
        "passed": all(row["pass"] for row in pairs),
        "gate_passed": all(row["pass"] for row in pairs),
        "waived_count": 0,
        "netless_items": 0,
        "netless_treatment": "floating",
        "measured_net_pair_count": len(pairs),
        "failing_measured_net_pair_count": sum(1 for row in pairs if not row["pass"]),
    }


def _phase1_row(net_a: str, net_b: str, creepage: float, min_mm: float) -> dict:
    margin = round(creepage - min_mm, 4)
    return {
        "net_a": net_a,
        "net_b": net_b,
        "kind": "conductor",
        "layer": "F.Cu",
        "clearance_mm": creepage,
        "creepage_mm": creepage,
        "margin_mm": margin,
        "relationship": "board",
        "pass": margin >= 0,
    }


def _filer_rows(*, after: bool) -> list[dict]:
    """The two revisions of Issue #11268 as census rows.

    BEFORE fails BUS_GATE, SWITCH_3V3, SENSE_3V3, SENSE_RETURN and PFC_3V3;
    AFTER fixes the first two and breaks SWITCH_RETURN (binding witness now on
    an internal sense trace) and ENABLE_3V3 (binding witness now a back-layer
    via) -- 5 failing on each side, traded two for two.
    """
    if not after:
        return [
            _row(*BUS_GATE, creepage=0.270, required=2.0, item_a="Q1.2", item_b="R3.1"),
            _row(*SWITCH_3V3, creepage=0.470, required=1.5, item_a="Q2.3", item_b="C4.1"),
            _row(*SWITCH_RETURN, creepage=6.0854, required=2.0, item_a="Q2.2", item_b="R7.1"),
            _row(*SENSE_3V3, creepage=1.2, required=2.0),
            _row(*SENSE_RETURN, creepage=0.9, required=1.5),
            _row(*GATE_RETURN, creepage=3.0, required=2.0),
            _row(*ENABLE_3V3, creepage=2.5, required=1.5, item_a="U5.1", item_b="R9.2"),
            _row(*PFC_3V3, creepage=1.0, required=2.0),
        ]
    return [
        _row(*BUS_GATE, creepage=4.240, required=2.0, layer="B.Cu", item_a="Q1.2", item_b="R3.1"),
        _row(*SWITCH_3V3, creepage=3.160, required=1.5, item_a="Q2.3", item_b="C4.1"),
        _row(
            *SWITCH_RETURN,
            creepage=0.7114,
            required=2.0,
            layer="In2.Cu",
            item_a="U3.4",
            item_b="segment:sense-trace",
            witness_layer_location="internal_copper_layer",
        ),
        _row(*SENSE_3V3, creepage=1.2, required=2.0),
        _row(*SENSE_RETURN, creepage=0.9, required=1.5),
        _row(*GATE_RETURN, creepage=3.0, required=2.0),
        _row(
            *ENABLE_3V3,
            creepage=1.1,
            required=1.5,
            layer="B.Cu",
            item_a="U5.1",
            item_b="via:9f3a1c2e",
        ),
        _row(*PFC_3V3, creepage=1.0, required=2.0),
    ]


def _names(changes) -> list[tuple[str, str]]:
    return [(change.net_a, change.net_b) for change in changes]


def _names_block(entries) -> set[tuple[str, str]]:
    return {(entry["net_a"], entry["net_b"]) for entry in entries}


def _entry(block, pair, *lists):
    for name in lists:
        for change in getattr(block, name):
            if (change.net_a, change.net_b) == pair:
                return name, change
    raise AssertionError(f"{pair} is in none of {lists}: {_names(block.resolved)}")


def _write(tmp_path, name, data) -> str:
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return str(path)


def _run(argv):
    args = create_parser().parse_args(["creepage-compare", *argv])
    return run_creepage_compare_command(args)


def _json_run(capsys, argv):
    rc = _run([*argv, "--format", "json"])
    captured = capsys.readouterr()
    assert captured.err == "", captured.err
    return rc, json.loads(captured.out)  # exactly one JSON document on stdout


# ---------------------------------------------------------------------------
# The regression: a stable failing count that hides a trade
# ---------------------------------------------------------------------------


def test_filer_scenario_equal_counts_trade_two_failures_for_two():
    before = _report(_filer_rows(after=False))
    after = _report(_filer_rows(after=True))

    result = compare_reports(before, after)

    assert result.comparable is True and result.comparable_reasons == []
    assert result.scope_differs is False
    assert result.before_summary == {"pair_count": 8, "failing_net_pair_count": 5}
    assert result.after_summary == {"pair_count": 8, "failing_net_pair_count": 5}
    assert result.regression is True

    for metric in METRICS:
        block = result.metrics[metric]
        assert block.scored is True
        assert (block.failing_before, block.failing_after) == (5, 5)
        assert set(_names(block.resolved)) == {BUS_GATE, SWITCH_3V3}
        assert set(_names(block.newly_failing)) == {SWITCH_RETURN, ENABLE_3V3}
        assert block.worsened == [] and block.improved == [] and block.unavailable == []
        assert block.unchanged_failing == 3  # SENSE_3V3, SENSE_RETURN, PFC_3V3

    creepage = result.metrics["creepage"]
    _, switch_return = _entry(creepage, SWITCH_RETURN, "newly_failing")
    assert switch_return.kind == "conductor" and switch_return.relationship == "board"
    assert switch_return.before.layer == "F.Cu" and switch_return.before.measured_mm == 6.0854
    assert switch_return.after.layer == "In2.Cu" and switch_return.after.measured_mm == 0.7114
    assert switch_return.after.required_mm == 2.0 and switch_return.after.margin_mm == -1.2886
    assert (switch_return.after.item_a, switch_return.after.item_b) == (
        "U3.4",
        "segment:sense-trace",
    )

    _, enable = _entry(creepage, ENABLE_3V3, "newly_failing")
    assert enable.after.layer == "B.Cu" and enable.after.item_b == "via:9f3a1c2e"

    _, bus_gate = _entry(creepage, BUS_GATE, "resolved")
    assert bus_gate.before.measured_mm == 0.270 and bus_gate.after.measured_mm == 4.240
    assert bus_gate.before.required_mm == bus_gate.after.required_mm == 2.0
    assert bus_gate.before.layer == "F.Cu" and bus_gate.after.layer == "B.Cu"
    assert (bus_gate.before.item_a, bus_gate.before.item_b) == ("Q1.2", "R3.1")

    _, switch_3v3 = _entry(creepage, SWITCH_3V3, "resolved")
    assert switch_3v3.before.measured_mm == 0.470 and switch_3v3.after.measured_mm == 3.160
    assert switch_3v3.after.required_mm == 1.5


def test_filer_scenario_json_document_and_text(tmp_path, capsys):
    before = _write(tmp_path, "before.json", _report(_filer_rows(after=False)))
    after = _write(tmp_path, "after.json", _report(_filer_rows(after=True)))

    rc, doc = _json_run(capsys, [before, after])

    assert rc == EXIT_REGRESSION == 2
    assert doc["command"] == "creepage-compare" and doc["success"] is True
    assert doc["before"] == before and doc["after"] == after
    assert doc["fail_on_unavailable"] is False
    assert doc["comparable"] is True and doc["comparable_reasons"] == []
    assert doc["scope"] == {
        "before": {"mode": "full_census", "requested_pair_count": None},
        "after": {"mode": "full_census", "requested_pair_count": None},
        "differs": False,
    }
    assert doc["regression"] is True and doc["unavailable_count"] == 0
    for metric in METRICS:
        block = doc[metric]
        assert set(block) == {
            "metric",
            "scored",
            "failing_before",
            "failing_after",
            "resolved",
            "newly_failing",
            "worsened",
            "improved",
            "unavailable",
            "unchanged_failing",
        }
        assert set(_names_block(block["resolved"])) == {BUS_GATE, SWITCH_3V3}
        assert set(_names_block(block["newly_failing"])) == {SWITCH_RETURN, ENABLE_3V3}
        assert block["worsened"] == [] and block["improved"] == [] and block["unavailable"] == []
    entry = next(
        e for e in doc["creepage"]["newly_failing"] if (e["net_a"], e["net_b"]) == SWITCH_RETURN
    )
    assert entry["metric"] == "creepage" and entry["kind"] == "conductor"
    assert entry["relationship"] == "board"
    assert entry["before"] == {
        "layer": "F.Cu",
        "measured_mm": 6.0854,
        "required_mm": 2.0,
        "margin_mm": 4.0854,
        "item_a": "Q2.2",
        "item_b": "R7.1",
        "waived": False,
    }
    assert entry["after"]["layer"] == "In2.Cu" and entry["after"]["item_b"] == "segment:sense-trace"

    assert _run([before, after]) == EXIT_REGRESSION
    out = capsys.readouterr().out
    assert f"kct creepage-compare: {before} -> {after}" in out
    assert "Assumptions: comparable" in out
    assert "Scope: full census on both sides" in out
    assert "BEFORE: 8 pair rows, 5 failing net pairs" in out
    assert "AFTER: 8 pair rows, 5 failing net pairs" in out
    assert "Creepage (mm): 5 failing before, 5 failing after" in out
    assert "Clearance (mm): 5 failing before, 5 failing after" in out
    assert "Negative bus gate vs 3.3 V [conductor, board]" in out
    assert "before: F.Cu 0.2700 mm, required 2.0000, Q1.2 / R3.1" in out
    assert "after:  B.Cu 4.2400 mm, required 2.0000, Q1.2 / R3.1" in out
    assert "Positive switch source vs Positive return drive [conductor, board]" in out
    assert "after:  In2.Cu 0.7114 mm, required 2.0000, U3.4 / segment:sense-trace" in out
    assert "after:  B.Cu 1.1000 mm, required 1.5000, U5.1 / via:9f3a1c2e" in out
    assert "REGRESSION: 4 pair(s) newly failing, 0 worsened (exit 2)." in out
    assert all(line == line.rstrip() for line in out.splitlines())


# ---------------------------------------------------------------------------
# Identity: board vs within-footprint, worst row per metric
# ---------------------------------------------------------------------------


def test_board_and_footprint_rows_of_the_same_nets_compare_independently():
    before = _report(
        [
            _row("HV+", "HV-", creepage=0.8, required=2.0, relationship="board"),
            _row(
                "HV+",
                "HV-",
                creepage=1.2,
                required=2.5,
                relationship="same_footprint",
                footprint="U1",
                pads=["1", "2"],
            ),
            _row("HV+", "HV-", creepage=3.0, required=2.0, relationship="attach_zone"),
        ]
    )
    after = _report(
        [
            _row("HV+", "HV-", creepage=2.5, required=2.0, relationship="board"),
            _row(
                "HV+",
                "HV-",
                creepage=1.2,
                required=2.5,
                relationship="same_footprint",
                footprint="U1",
                pads=["1", "2"],
            ),
            _row("HV+", "HV-", creepage=1.0, required=2.0, relationship="attach_zone"),
        ]
    )

    result = compare_reports(before, after)
    block = result.metrics["creepage"]

    assert [
        (c.relationship, c.before.measured_mm, c.after.measured_mm) for c in block.resolved
    ] == [("board", 0.8, 2.5)]
    assert [
        (c.relationship, c.before.measured_mm, c.after.measured_mm) for c in block.newly_failing
    ] == [("attach_zone", 3.0, 1.0)]
    assert block.unchanged_failing == 1  # the same-footprint pin pitch
    assert pair_identity(before["pairs"][1]) == (("HV+", "HV-"), "conductor", "same_footprint")
    assert pair_identity(before["pairs"][0]) == (("HV+", "HV-"), "conductor", "board")


def test_worst_row_per_metric_is_compared_and_a_waived_row_hides_nothing():
    # The waived pad pair sits closer, but the unwaived one is the failure.
    waived = _row(
        "A", "B", creepage=0.2, required=2.0, waived=True, footprint="U1", pads=["1", "2"]
    )
    failing = _row("A", "B", creepage=1.0, required=2.0, footprint="U2", pads=["1", "2"])
    before = _report([waived, failing])
    after = _report([_row("A", "B", creepage=2.5, required=2.0)])

    block = compare_reports(before, after).metrics["creepage"]

    assert len(block.resolved) == 1
    (resolved,) = block.resolved
    assert resolved.before.footprint == "U2" and resolved.before.measured_mm == 1.0
    assert resolved.before.waived is False and resolved.before.shortfall_units == 10000
    assert resolved.before.pads == ("1", "2")

    # A passing key shows its unwaived worst row, not a waived closer one.
    passing = _row("A", "B", creepage=2.5, required=2.0)
    block = compare_reports(_report([waived, passing]), after).metrics["creepage"]
    assert block.resolved == [] and block.newly_failing == [] and block.unchanged_failing == 0

    # Of two failing rows the larger shortfall binds, whichever row the edit
    # moved: ``near`` bound BEFORE, ``far`` (untouched) binds AFTER.
    far = _row("A", "B", creepage=1.5, required=2.0, footprint="U9", pads=["1", "2"])
    near = _row("A", "B", creepage=1.0, required=2.0, footprint="U8", pads=["1", "2"])
    moved = _row("A", "B", creepage=1.8, required=2.0, footprint="U8", pads=["1", "2"])
    block = compare_reports(_report([far, near]), _report([far, moved])).metrics["creepage"]
    assert [(c.before.footprint, c.after.footprint) for c in block.improved] == [("U8", "U9")]
    assert block.improved[0].after.measured_mm == 1.5


# ---------------------------------------------------------------------------
# Waivers
# ---------------------------------------------------------------------------


def test_waived_rows_are_not_failures():
    # Whole-row waiver: the copper did not move, the gate no longer counts it.
    failing = _row("A", "B", creepage=0.5, required=2.0)
    waived = _row("A", "B", creepage=0.5, required=2.0, waived=True)
    result = compare_reports(_report([failing]), _report([waived]))
    block = result.metrics["creepage"]
    assert _names(block.resolved) == [("A", "B")] and block.resolved[0].after.waived is True
    assert result.regression is False

    result = compare_reports(_report([waived]), _report([waived]))
    assert result.metrics["creepage"].unavailable == [] and not result.regression

    # Scoped per-metric exception (#10317): creepage reviewed, air still fails.
    exception = _row(
        "A",
        "B",
        creepage=0.5,
        clearance=0.5,
        required=2.0,
        required_clearance=1.5,
        exception={"creepage": "reviewed: functional insulation"},
        gate_pass=False,
    )
    result = compare_reports(
        _report([_row("A", "B", creepage=2.5, required=2.0)]), _report([exception])
    )
    assert result.metrics["creepage"].newly_failing == []
    assert result.metrics["creepage"].resolved == []
    assert _names(result.metrics["clearance"].newly_failing) == [("A", "B")]
    assert result.regression is True

    # Waiving the only failing metric resolves the pair for that metric.
    cleared_air = _row(
        "A",
        "B",
        creepage=0.5,
        clearance=1.6,
        required=2.0,
        required_clearance=1.5,
        exception={"creepage": "reviewed"},
        gate_pass=True,
    )
    result = compare_reports(_report([failing]), _report([cleared_air]))
    (resolved,) = result.metrics["creepage"].resolved
    assert resolved.after.waived is True and resolved.after.measured_mm == 0.5
    assert result.metrics["clearance"].newly_failing == []


# ---------------------------------------------------------------------------
# Verdicts on pairs both sides measured
# ---------------------------------------------------------------------------


def test_worsened_improved_and_unchanged_failing_pairs():
    before = _report(
        [
            _row("W", "GND", creepage=1.5, required=2.0),
            _row("I", "GND", creepage=1.0, required=2.0),
            _row("U", "GND", creepage=1.2, required=2.0),
        ]
    )
    after = _report(
        [
            _row("W", "GND", creepage=1.2, required=2.0),
            _row("I", "GND", creepage=1.8, required=2.0),
            _row("U", "GND", creepage=1.2, required=2.0),
        ]
    )

    block = compare_reports(before, after).metrics["creepage"]

    assert _names(block.worsened) == [("W", "GND")]
    assert block.worsened[0].before.margin_mm == -0.5 and block.worsened[0].after.margin_mm == -0.8
    assert _names(block.improved) == [("I", "GND")]
    assert block.unchanged_failing == 1
    assert block.resolved == [] and block.newly_failing == []
    assert compare_reports(before, after).regression is True

    # A deeper shortfall of one step (0.1 um) is still a regression (#9640).
    nudged = _report([_row("W", "GND", creepage=1.4999, required=2.0)])
    block = compare_reports(
        _report([_row("W", "GND", creepage=1.5, required=2.0)]), nudged
    ).metrics["creepage"]
    assert _names(block.worsened) == [("W", "GND")]


def test_identical_reports_have_empty_lists_and_no_regression():
    report = _report(_filer_rows(after=False))
    result = compare_reports(report, report)

    assert result.comparable is True and result.regression is False
    assert result.unavailable_count == 0
    for block in result.metrics.values():
        assert block.resolved == [] and block.newly_failing == []
        assert block.worsened == [] and block.improved == [] and block.unavailable == []
        assert block.unchanged_failing == 5


def test_empty_censuses_compare_cleanly():
    empty = _report([])
    result = compare_reports(empty, empty)
    assert result.regression is False and result.unavailable_count == 0
    for block in result.metrics.values():
        assert block.scored is False and block.to_dict()["resolved"] == []


def test_clearance_and_creepage_are_scored_separately():
    # A slot detour: the surface path clears, the straight-line air gap does not.
    air_only = _row("A", "B", creepage=2.5, clearance=0.8, required=2.0, required_clearance=1.5)
    surface_only = _row("C", "D", creepage=1.0, clearance=1.6, required=2.0, required_clearance=1.5)

    result = compare_reports(_report([]), _report([air_only, surface_only]))

    assert _names(result.metrics["creepage"].newly_failing) == [("C", "D")]
    assert _names(result.metrics["clearance"].newly_failing) == [("A", "B")]
    assert result.metrics["creepage"].failing_after == 1
    assert result.metrics["clearance"].failing_after == 1


def test_phase1_report_compares_creepage_only():
    before = _phase1([_phase1_row("A", "B", 0.5, 1.0)], min_mm=1.0)
    after = _phase1([_phase1_row("A", "B", 1.5, 1.0)], min_mm=1.0)

    result = compare_reports(before, after)

    assert result.comparable is True
    (resolved,) = result.metrics["creepage"].resolved
    assert resolved.before.required_mm == 1.0 and resolved.after.required_mm == 1.0
    assert resolved.before.measured_mm == 0.5 and resolved.after.measured_mm == 1.5
    assert result.metrics["clearance"].scored is False
    assert result.metrics["clearance"].newly_failing == []


# ---------------------------------------------------------------------------
# Unavailable comparisons
# ---------------------------------------------------------------------------


def test_differing_standard_makes_every_failing_pair_unavailable():
    before = _report(
        [_row("A", "B", creepage=1.0, required=2.0), _row("P", "Q", creepage=5.0, required=2.0)]
    )
    after = _report(
        [_row("A", "B", creepage=1.0, required=3.2), _row("P", "Q", creepage=5.0, required=3.2)],
        pollution_degree=3,
    )

    result = compare_reports(before, after)

    assert result.comparable is False and result.comparable_reasons == [STANDARD_DIFFERS]
    assert [(d.key, d.before, d.after) for d in result.assumption_diffs] == [
        ("pollution_degree", 2, 3)
    ]
    for block in result.metrics.values():
        assert block.resolved == [] and block.newly_failing == []
        assert block.worsened == [] and block.improved == []
        assert [(c.reason, _names([c])) for c in block.unavailable] == [
            (STANDARD_DIFFERS, [("A", "B")])
        ]
        assert "pollution_degree 2 -> 3" in block.unavailable[0].detail
        assert block.unavailable[0].before is not None and block.unavailable[0].after is not None
    assert result.regression is False and result.unavailable_count == 2


def test_phase1_against_phase2_is_a_standard_difference():
    before = _phase1([_phase1_row("A", "B", 0.5, 1.0)], min_mm=1.0)
    after = _report([_row("A", "B", creepage=0.5, required=2.0)])

    result = compare_reports(before, after)

    # A phase-1 report carries no standard context at all, so every key of
    # the standard group differs; the standard outranks the voltage map.
    assert result.comparable is False
    assert result.comparable_reasons == [STANDARD_DIFFERS, VOLTAGE_MAP_DIFFERS]
    assert "standard" in {diff.key for diff in result.assumption_diffs}
    assert result.metrics["creepage"].newly_failing == []
    assert result.metrics["creepage"].unavailable[0].reason == STANDARD_DIFFERS


def test_differing_voltage_map_makes_every_failing_pair_unavailable():
    failing = [_row("A", "B", creepage=1.0, required=2.0)]
    after = _report(failing, voltage_map={**VMAP, "HV sense": 800.0})

    result = compare_reports(_report(failing), after)

    assert result.comparable is False and result.comparable_reasons == [VOLTAGE_MAP_DIFFERS]
    assert result.assumption_diffs[0].key == "voltage_map"
    for block in result.metrics.values():
        assert block.unavailable[0].reason == VOLTAGE_MAP_DIFFERS
        assert block.unavailable[0].before.measured_mm == block.unavailable[0].after.measured_mm
    assert result.regression is False

    # Both differ: the standard outranks the voltage map on the pair, both are reported.
    both = _report(failing, voltage_map={**VMAP, "HV sense": 800.0}, material_group="IIIb")
    result = compare_reports(_report(failing), both)
    assert result.comparable_reasons == [STANDARD_DIFFERS, VOLTAGE_MAP_DIFFERS]
    assert result.metrics["creepage"].unavailable[0].reason == STANDARD_DIFFERS


def test_per_pair_requirement_difference_is_unavailable_not_a_verdict():
    before = _report([_row("A", "B", creepage=1.0, required=2.0)])
    after = _report([_row("A", "B", creepage=1.0, required=2.5)])

    result = compare_reports(before, after)

    assert result.comparable is True
    (unavailable,) = result.metrics["creepage"].unavailable
    assert unavailable.reason == REQUIREMENT_DIFFERS
    assert unavailable.detail == "required 2.0000 mm before, 2.5000 mm after"
    assert result.metrics["creepage"].worsened == []
    # The clearance requirement did not change: that metric still gets a verdict.
    assert result.metrics["clearance"].unavailable == []
    assert result.metrics["clearance"].unchanged_failing == 1
    assert result.regression is False and result.unavailable_count == 1


def test_pair_absent_on_one_side_of_two_same_scope_censuses():
    before = _report([_row("A", "B", creepage=0.5, required=2.0)])
    after = _report([_row("C", "D", creepage=0.5, required=2.0)])

    result = compare_reports(before, after)

    assert result.scope_differs is False
    (resolved,) = result.metrics["creepage"].resolved
    assert _names([resolved]) == [("A", "B")] and resolved.after is None
    (new,) = result.metrics["creepage"].newly_failing
    assert _names([new]) == [("C", "D")] and new.before is None
    assert result.regression is True

    # Disappearing while passing is not a finding.
    result = compare_reports(_report([_row("A", "B", creepage=2.5, required=2.0)]), _report([]))
    assert result.metrics["creepage"].resolved == [] and result.unavailable_count == 0


def test_pair_absent_because_the_other_side_never_measured_it():
    failing = [
        _row("A", "B", creepage=0.5, required=2.0),
        _row("C", "D", creepage=0.5, required=2.0),
    ]
    selected = {
        "mode": "selected_pairs",
        "limited": True,
        "complete_census": False,
        "notice": "selected pairs only",
        "requested_pairs": [["A", "B"]],
    }

    # AFTER is a diagnostic that never asked for C/D.
    result = compare_reports(_report(failing), _report(failing[:1], diagnostic=selected))
    assert result.scope_differs is True
    (unavailable,) = result.metrics["creepage"].unavailable
    assert (unavailable.reason, _names([unavailable])) == (NOT_MEASURED_AFTER, [("C", "D")])
    assert (
        "BEFORE is a full census, AFTER is a selected-pair diagnostic (1 requested)"
        in unavailable.detail
    )
    assert unavailable.before is not None and unavailable.after is None
    assert result.metrics["creepage"].resolved == [] and result.regression is False

    # The mirror image: BEFORE is the diagnostic.
    result = compare_reports(_report(failing[:1], diagnostic=selected), _report(failing))
    (unavailable,) = result.metrics["creepage"].unavailable
    assert (unavailable.reason, _names([unavailable])) == (NOT_MEASURED_BEFORE, [("C", "D")])
    assert result.metrics["creepage"].newly_failing == []

    # Requested on both sides, but AFTER could not measure it.
    both = {**selected, "requested_pairs": [["A", "B"], ["C", "D"]]}
    unresolved = [{"nets": ["C", "D"], "reason": "no_potential", "detail": "C has no potential"}]
    result = compare_reports(
        _report(failing, diagnostic=both),
        _report(failing[:1], diagnostic=both, unresolved_pairs=unresolved),
    )
    assert result.scope_differs is False
    (unavailable,) = result.metrics["creepage"].unavailable
    assert unavailable.reason == NOT_MEASURED_AFTER
    assert unavailable.detail == "requested, but unresolved: no_potential"


def test_fail_on_unavailable_changes_only_the_exit_code(tmp_path, capsys):
    before = _write(tmp_path, "before.json", _report([_row("A", "B", creepage=1.0, required=2.0)]))
    after = _write(
        tmp_path,
        "after.json",
        _report([_row("A", "B", creepage=1.0, required=2.5)]),
    )

    assert _run([before, after]) == 0
    out = capsys.readouterr().out
    assert "Unavailable (1):" in out and "requirement_differs -- required 2.0000 mm before" in out
    assert "NO REGRESSION" in out
    assert "exit 0; pass --fail-on-unavailable to fail on this" in out

    rc, doc = _json_run(capsys, [before, after, "--fail-on-unavailable"])
    assert rc == EXIT_REGRESSION == 2
    assert doc["fail_on_unavailable"] is True and doc["unavailable_count"] == 1
    assert doc["creepage"]["unavailable"][0]["reason"] == REQUIREMENT_DIFFERS
    assert _run([before, after, "--fail-on-unavailable"]) == EXIT_REGRESSION
    out = capsys.readouterr().out
    assert "exit 2 (--fail-on-unavailable)" in out and "NO REGRESSION" in out


def test_not_comparable_text_and_json(tmp_path, capsys):
    rows = _filer_rows(after=False)
    before = _write(tmp_path, "before.json", _report(rows))
    after = _write(tmp_path, "after.json", _report(rows, pollution_degree=3))

    rc, doc = _json_run(capsys, [before, after])
    assert rc == 0
    assert doc["comparable"] is False and doc["comparable_reasons"] == [STANDARD_DIFFERS]
    assert doc["assumption_diffs"] == [
        {"key": "pollution_degree", "reason": STANDARD_DIFFERS, "before": 2, "after": 3}
    ]
    assert len(doc["creepage"]["unavailable"]) == 5 and doc["regression"] is False

    assert _run([before, after]) == 0
    out = capsys.readouterr().out
    assert "Assumptions: NOT comparable (standard_differs) -- pollution_degree 2 -> 3" in out
    assert "unavailable: standard_differs -- reports differ: pollution_degree 2 -> 3" in out
    assert "Unavailable: 10 comparison(s) could not be made" in out
    assert "NO REGRESSION" in out


# ---------------------------------------------------------------------------
# Inputs: the three exit codes, never a board, never a write
# ---------------------------------------------------------------------------


def test_unreadable_or_non_report_input_exits_1(tmp_path, capsys):
    good = _write(tmp_path, "good.json", _report([_row("A", "B", creepage=0.5, required=2.0)]))
    missing = str(tmp_path / "missing.json")
    not_json = _write(tmp_path, "board.kicad_pcb", "(kicad_pcb (version 20240108))\n")
    drc_report = _write(tmp_path, "drc.json", {"violations": [], "schema_version": 1})
    a_list = _write(tmp_path, "list.json", [{"pairs": []}])
    bad_row = _write(tmp_path, "bad_row.json", {"pairs": [{"net_a": "A", "margin_mm": -1.0}]})
    duplicate = _write(tmp_path, "dup.json", '{"pairs": [], "pairs": []}')

    for bad in (missing, not_json, drc_report, a_list, bad_row, duplicate):
        capsys.readouterr()
        assert _run([bad, good]) == 1, bad
        assert "Error:" in capsys.readouterr().err
        rc, doc = _json_run(capsys, [good, bad])
        assert rc == 1 and doc["success"] is False and doc["command"] == "creepage-compare"
        assert isinstance(doc["error"], str) and doc["error"]

    assert _run([str(tmp_path), good]) == 1  # a directory
    capsys.readouterr()
    rc, doc = _json_run(capsys, [missing, good])
    assert "cannot read" in doc["error"] and "No such file" in doc["error"]
    rc, doc = _json_run(capsys, [good, drc_report])
    assert 'not a creepage report (expected a JSON object with a "pairs" list)' in doc["error"]
    rc, doc = _json_run(capsys, [good, bad_row])
    assert "a pair row lacks 'net_b'" in doc["error"]

    with pytest.raises(ReportError):
        load_report(drc_report)


def test_command_never_reads_a_board_and_never_writes(tmp_path, capsys, monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("creepage-compare must not load a board or run a census")

    from kicad_tools.creepage import engine
    from kicad_tools.schema.pcb import PCB

    monkeypatch.setattr(PCB, "load", _boom)
    monkeypatch.setattr(engine, "compute_creepage_census", _boom)

    before = _write(tmp_path, "before.json", _report(_filer_rows(after=False)))
    after = _write(tmp_path, "after.json", _report(_filer_rows(after=True)))
    (tmp_path / "board.kicad_pcb").write_text("(kicad_pcb)")
    listing_before = sorted(p.name for p in tmp_path.iterdir())

    assert _run([before, after]) == EXIT_REGRESSION
    capsys.readouterr()
    assert _run([before, after, "--format", "json"]) == EXIT_REGRESSION
    capsys.readouterr()
    assert sorted(p.name for p in tmp_path.iterdir()) == listing_before


def test_handler_is_exported_by_the_commands_package():
    from kicad_tools.cli import commands

    assert "run_creepage_compare_command" in dir(commands)
    assert commands.run_creepage_compare_command is run_creepage_compare_command
