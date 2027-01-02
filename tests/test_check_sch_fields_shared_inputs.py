"""The ``sch_fields`` category parses and places once per call (Issue #12100).

``kct check``'s ``sch_fields`` category runs the field-geometry rules and the
wire-through-symbol rule.  Each used to enumerate, load and place the sheets
for itself, so one category run parsed every sheet four times and computed
every body box twice.  They now share one call-scoped loader.  These tests pin
the work done and the behaviour the sharing must not change: findings and
their order, the per-rule counters, each rule's own stderr warnings, the extra
load attempt after a failed enumeration, and fresh reads on every call.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.cli.check_cmd import run_selected_checks
from kicad_tools.schema import Schematic
from kicad_tools.validate.rules import schematic_fields
from kicad_tools.validate.rules.schematic_fields import (
    RULE_FIELD_OFFSET,
    RULE_FIELD_OVERLAP,
    check_schematic_fields,
)
from kicad_tools.validate.rules.schematic_wire_symbol import (
    RULE_WIRE_THROUGH_SYMBOL,
    check_schematic_wire_symbol,
)
from tests.test_check_cmd_coverage import _build_minimal_checker
from tests.test_check_schematic_fields import _sch_document, _symbol, _write_sch
from tests.test_check_schematic_wire_symbol import _wire

BOARD05 = Path(__file__).parent / "fixtures" / "board05_sync_drift" / "bldc_controller.kicad_sch"

# R1 with its Reference ~56 mm adrift and a wire through its body: one
# ``sch_field_offset`` and one ``sch_wire_through_symbol`` finding.
_DEFECTS = _symbol("R1", (100, 100), (140, 60)) + _wire(90, 100, 110, 100)
# The same part with the field beside the body and a stub into its top pin.
_CLEAN = _symbol("R1", (100, 100), (104, 100)) + _wire(100, 90, 100, 96.19)


class _Work:
    """What one run asked of the schematic model."""

    def __init__(self) -> None:
        self.loads: list[str] = []  # sheet file name, one per load attempt
        self.resolutions = 0  # Schematic.get_lib_symbol_resolved calls
        self.boxes = 0  # placed_body_bbox calls
        self.fail: dict[str, float] = {}  # sheet file name -> attempts still to fail


@pytest.fixture
def work(monkeypatch) -> _Work:
    """Count loads, library resolutions and body boxes; optionally fail loads."""
    counted = _Work()
    real_load = Schematic.load.__func__
    real_resolve = Schematic.get_lib_symbol_resolved
    real_bbox = schematic_fields.placed_body_bbox

    def load(cls, path):
        name = Path(path).name
        counted.loads.append(name)
        if counted.fail.get(name, 0) > 0:
            counted.fail[name] -= 1
            raise OSError("boom")
        return real_load(cls, path)

    def resolve(self, lib_id):
        counted.resolutions += 1
        return real_resolve(self, lib_id)

    def bbox(*args, **kwargs):
        counted.boxes += 1
        return real_bbox(*args, **kwargs)

    monkeypatch.setattr(Schematic, "load", classmethod(load))
    monkeypatch.setattr(Schematic, "get_lib_symbol_resolved", resolve)
    # The one place a body box is computed for the category; the wire rule
    # no longer imports placed_body_bbox at all.
    monkeypatch.setattr(schematic_fields, "placed_body_bbox", bbox)
    return counted


def _category(sch: Path, **kwargs):
    """Run the ``sch_fields`` category the way ``kct check`` dispatches it."""
    return run_selected_checks(
        _build_minimal_checker(), {"sch_fields"}, set(), sch_path=sch, **kwargs
    )


def _rule_ids(results) -> list[str]:
    return [v.rule_id for v in results.violations]


def _sheet(sheetfile: str, n: int) -> str:
    return (
        "\t(sheet\n"
        f"\t\t(at 100 {20 * n})\n"
        "\t\t(size 20 15)\n"
        f'\t\t(uuid "sheet-uuid-{n}")\n'
        f'\t\t(property "Sheetname" "Sub{n}"\n'
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        f'\t\t(property "Sheetfile" "{sheetfile}"\n'
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        "\t)\n"
    )


def _root_and_sub(tmp_path: Path, sub_body: str = _DEFECTS) -> Path:
    """A root that instantiates ``sub.kicad_sch`` twice, under two spellings."""
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        _sch_document(_sheet("sub.kicad_sch", 1) + _sheet("./sub.kicad_sch", 2), uuid="root-uuid")
    )
    (tmp_path / "sub.kicad_sch").write_text(_sch_document(sub_body, uuid="sub-uuid"))
    return root


# ---------------------------------------------------------------------------
# Work done: Board 05 (51 placed non-power symbols on one sheet)
# ---------------------------------------------------------------------------


class TestBoard05Work:
    def test_category_parses_once_and_places_each_symbol_once(self, work: _Work) -> None:
        results = _category(BOARD05)

        # Was four parses and 102 boxes for the same 51 symbols.
        assert work.loads == [BOARD05.name]
        assert work.resolutions == 51
        assert work.boxes == 51
        # Field findings first, then wire findings, as when the two checks
        # ran back to back.
        assert _rule_ids(results) == [RULE_FIELD_OVERLAP] * 13 + [RULE_WIRE_THROUGH_SYMBOL] * 40
        assert results.rules_checked == 3
        assert list(results.rules_checked_by_rule.items()) == [
            (RULE_FIELD_OFFSET, 1),
            (RULE_FIELD_OVERLAP, 1),
            (RULE_WIRE_THROUGH_SYMBOL, 1),
        ]

    def test_category_is_the_two_standalone_results_in_order(self) -> None:
        fields = check_schematic_fields(BOARD05)
        wires = check_schematic_wire_symbol(BOARD05)

        assert _category(BOARD05).violations == fields.violations + wires.violations
        assert _rule_ids(fields) == [RULE_FIELD_OVERLAP] * 13
        assert _rule_ids(wires) == [RULE_WIRE_THROUGH_SYMBOL] * 40

    def test_standalone_fields_parses_once(self, work: _Work) -> None:
        results = check_schematic_fields(BOARD05)

        assert work.loads == [BOARD05.name]
        assert work.boxes == 51
        assert results.rules_checked_by_rule == {RULE_FIELD_OFFSET: 1, RULE_FIELD_OVERLAP: 1}

    def test_standalone_wire_parses_once(self, work: _Work) -> None:
        results = check_schematic_wire_symbol(BOARD05)

        assert work.loads == [BOARD05.name]
        assert work.boxes == 51
        assert results.rules_checked_by_rule == {RULE_WIRE_THROUGH_SYMBOL: 1}

    def test_threshold_still_reaches_the_field_rule(self, work: _Work) -> None:
        results = _category(BOARD05, sch_field_threshold=2.0)

        assert work.loads == [BOARD05.name]
        assert RULE_FIELD_OFFSET in _rule_ids(results)
        assert _rule_ids(results)[-40:] == [RULE_WIRE_THROUGH_SYMBOL] * 40


# ---------------------------------------------------------------------------
# Hierarchy: repeated children, failed reads
# ---------------------------------------------------------------------------


class TestHierarchy:
    def test_repeated_child_is_loaded_and_linted_once(self, tmp_path: Path, work: _Work) -> None:
        results = _category(_root_and_sub(tmp_path))

        assert work.loads == ["root.kicad_sch", "sub.kicad_sch"]
        assert work.boxes == 1
        assert _rule_ids(results) == [RULE_FIELD_OFFSET, RULE_WIRE_THROUGH_SYMBOL]
        assert all("[sub.kicad_sch]" in v.message for v in results.violations)

    def test_temporary_read_failure_is_retried_by_the_lint(
        self, tmp_path: Path, work: _Work, capsys
    ) -> None:
        root = _root_and_sub(tmp_path)
        work.fail["sub.kicad_sch"] = 1

        results = _category(root)

        # The enumeration's failed read is not remembered: the field lint
        # reads the sheet again and succeeds, and the wire rule reuses that.
        assert work.loads == ["root.kicad_sch", "sub.kicad_sch", "sub.kicad_sch"]
        assert _rule_ids(results) == [RULE_FIELD_OFFSET, RULE_WIRE_THROUGH_SYMBOL]
        assert capsys.readouterr().err == (
            "Warning: sch_fields: could not parse sub.kicad_sch for sheet enumeration (boom)\n"
        )

    def test_temporary_root_failure_hides_children_from_that_rule_only(
        self, tmp_path: Path, work: _Work, capsys
    ) -> None:
        root = _root_and_sub(tmp_path)
        work.fail["root.kicad_sch"] = 1

        results = _category(root)

        # The field rule's enumeration never saw the children; the wire
        # rule's own enumeration does.  Two independent passes, as before.
        assert work.loads == ["root.kicad_sch", "root.kicad_sch", "sub.kicad_sch"]
        assert _rule_ids(results) == [RULE_WIRE_THROUGH_SYMBOL]
        assert capsys.readouterr().err == (
            "Warning: sch_fields: could not parse root.kicad_sch for sheet enumeration (boom)\n"
        )

    def test_persistent_read_failure_warns_once_per_pass(
        self, tmp_path: Path, work: _Work, capsys
    ) -> None:
        root = _root_and_sub(tmp_path)
        work.fail["sub.kicad_sch"] = float("inf")

        results = _category(root)

        assert not results.violations
        assert work.loads == ["root.kicad_sch"] + ["sub.kicad_sch"] * 4
        assert capsys.readouterr().err.splitlines() == [
            "Warning: sch_fields: could not parse sub.kicad_sch for sheet enumeration (boom)",
            "Warning: sch_fields: could not parse sub.kicad_sch (boom); skipped",
            "Warning: sch_fields: could not parse sub.kicad_sch for sheet enumeration (boom)",
            "Warning: sch_wire_through_symbol: could not parse sub.kicad_sch (boom); skipped",
        ]

    def test_missing_child_warns_once_per_pass(self, tmp_path: Path, work: _Work, capsys) -> None:
        root = _root_and_sub(tmp_path)
        (tmp_path / "sub.kicad_sch").unlink()

        assert not _category(root).violations
        assert work.loads == ["root.kicad_sch"]
        missing = (
            f"Warning: sch_fields: sheet file not found: {tmp_path / 'sub.kicad_sch'}; skipped"
        )
        assert capsys.readouterr().err.splitlines() == [missing, missing]


# ---------------------------------------------------------------------------
# Diagnostics and freshness
# ---------------------------------------------------------------------------


class TestDiagnostics:
    def test_unresolved_symbol_is_reported_under_both_prefixes(
        self, tmp_path: Path, work: _Work, capsys
    ) -> None:
        body = _symbol("R9", (100, 100), (100, 95), lib_id="Nope:Missing") + _DEFECTS
        sch = _write_sch(tmp_path, body)

        results = _category(sch)

        assert work.resolutions == 2  # R9 and R1, once each
        assert work.boxes == 1  # only R1 resolves
        assert _rule_ids(results) == [RULE_FIELD_OFFSET, RULE_WIRE_THROUGH_SYMBOL]
        skipped = "test.kicad_sch: R9: lib_id 'Nope:Missing' not found in embedded lib_symbols"
        assert capsys.readouterr().err.splitlines() == [
            f"Warning: sch_fields: {skipped}; skipped",
            f"Warning: sch_wire_through_symbol: {skipped}; skipped",
        ]

    def test_power_symbols_are_neither_resolved_nor_placed(
        self, tmp_path: Path, work: _Work
    ) -> None:
        body = _symbol("#PWR01", (100, 100), (140, 60), lib_id="power:GND") + _CLEAN
        sch = _write_sch(tmp_path, body)

        assert not _category(sch).violations
        assert work.resolutions == 1
        assert work.boxes == 1


class TestFreshReads:
    @pytest.mark.parametrize(
        "run",
        [
            _category,
            check_schematic_fields,
            check_schematic_wire_symbol,
        ],
        ids=["category", "fields", "wire"],
    )
    def test_second_run_sees_the_edited_file(self, tmp_path: Path, work: _Work, run) -> None:
        sch = _write_sch(tmp_path, _CLEAN)
        assert not run(sch).violations

        sch.write_text(_sch_document(_DEFECTS))
        assert run(sch).violations

        sch.write_text(_sch_document(_CLEAN))
        assert not run(sch).violations
        # One read per call: nothing is carried from one call to the next.
        assert work.loads == ["test.kicad_sch"] * 3
