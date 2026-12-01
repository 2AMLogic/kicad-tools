"""Issue #11265: a DRC text report keeps a user-excluded finding out of the gate.

``kicad-cli pcb drc --format report --severity-all`` keeps an excluded entry in
its "Found N DRC violations" list, moves it to the end and appends the literal
`` (excluded)`` to the severity line -- on both the named-rule form
(``Rule: <name>; error (excluded)``) and the ``Local override; warning
(excluded)`` form. The text parser used to drop that suffix and count the
finding as a live error/warning, so ``kct drc`` gated on something the board
owner had deliberately waived (the gap #11225 closed for ERC).

``tests/fixtures/drc/kicad10_excluded_11265.rpt`` is a byte-faithful capture
from ``kicad-cli 10.0.8`` on a scratch copy of ``tests/fixtures/drc_7188/
case_a.kicad_pcb`` next to a ``case_a.kicad_pro`` whose
``board.design_settings.drc_exclusions`` and ``board.drc_exclusions`` both
held one entry::

    lib_footprint_mismatch|141000000|87500000|b2281a9a-5484-5f92-b7c3-38e5a4261e90|00000000-0000-0000-0000-000000000000

run with ``KICAD_CONFIG_HOME`` pointing at a scratch home holding only the
pinned ``src/kicad_tools/data/kicad-config/10.0`` tables. With the pinned
``fp-lib-table`` J1 resolves to a *mismatch* (the library is present); a home
without that library reports ``lib_footprint_issues`` instead, which is the
variant quoted on the issue. The exclusion entry's first field is the
violation type, so it must name whichever of the two the environment emits.
The same board with no exclusion entry produced the identical report with J1
in its original position and no suffix.

``tests/fixtures/drc/kicad10_excluded_rule_11265.rpt`` is the named-rule
form, captured the same way (``kicad-cli 10.0.8``, same pinned home) from a
scratch board holding one 0.200 mm F.Cu track from (5, 10) to (15, 10) mm
(uuid ``12345678-1234-4321-8888-000000011265``, net ``SIG``) under a
``rule.kicad_dru`` rule ``"Width control"`` with ``(constraint track_width
(min 0.4mm))``. The project excluded::

    track_width|10000000|10000000|12345678-1234-4321-8888-000000011265|00000000-0000-0000-0000-000000000000

(the position is the track's midpoint; the printed (5, 10) mm start does not
match). Without the entry the row read ``Rule: Width control; error``; with it
the excluded error moved below the still-active dangling-track warning.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.core.types import Severity
from kicad_tools.drc.report import DRCReport, parse_text_report

_FIXTURES = Path(__file__).parent / "fixtures" / "drc"
FIXTURE = _FIXTURES / "kicad10_excluded_11265.rpt"
FIXTURE_RULE = _FIXTURES / "kicad10_excluded_rule_11265.rpt"

_HEADER = "** Drc report for board.kicad_pcb **\n** Created on 2026-12-01T00:00:00 **\n"
_FOOTER = "\n** Found 0 Footprint errors **\n\n** End of Report **\n"


def _text_report(severity_line: str, *, type_: str = "track_width") -> str:
    """A minimal kicad-cli text report with one finding and *severity_line*."""
    return (
        f"{_HEADER}"
        f"** Found 1 DRC violations **\n"
        f"[{type_}]: Track width (rule 'Width control' min width 0.4000 mm; actual 0.2000 mm)\n"
        f"    {severity_line}\n"
        f"    @(10.0000 mm, 10.0000 mm): Track [SIG] on F.Cu, length 10000.0000 mm\n"
        f"{_FOOTER}"
    )


def _single(severity_line: str, **kwargs):
    report = parse_text_report(_text_report(severity_line, **kwargs))
    assert len(report.violations) == 1
    return report, report.violations[0]


# ---------------------------------------------------------------------------
# Real kicad-cli 10.0.8 captures
# ---------------------------------------------------------------------------


class TestKicad10ExcludedCapture:
    def test_fixture_is_the_captured_exclusion(self):
        content = FIXTURE.read_text()
        assert content.count("(excluded)") == 1
        assert "    Local override; warning (excluded)\n" in content
        # The excluded entry is kept in the violations list and written after
        # the live entries of that list (the "unconnected pads" block follows).
        excluded_at = content.index("warning (excluded)")
        assert excluded_at > content.index("): Footprint R1")
        assert excluded_at > content.index("): Footprint D1")
        assert excluded_at < content.index("** Found 3 unconnected pads **")

    def test_excluded_entry_is_info_and_stays_in_violations(self):
        report = DRCReport.load(str(FIXTURE))

        excluded = [v for v in report.violations if v.is_info]
        assert len(excluded) == 1
        assert excluded[0].items == ["Footprint J1"]
        assert excluded[0].type_str == "lib_footprint_mismatch"

    def test_excluded_entry_adds_nothing_to_the_gate(self):
        report = DRCReport.load(str(FIXTURE))

        # 3 live unconnected_items errors, 2 live lib_footprint_mismatch
        # warnings (R1, D1), and J1's waived warning as info.
        assert (report.error_count, report.warning_count, report.info_count) == (3, 2, 1)
        assert len(report.violations) == 6
        assert [v.items[0] for v in report.warnings] == ["Footprint R1", "Footprint D1"]

    def test_live_errors_still_gate(self):
        report = DRCReport.load(str(FIXTURE))

        assert not report.passed
        assert all(v.type_str == "unconnected_items" for v in report.errors)


class TestKicad10ExcludedRuleCapture:
    def test_fixture_is_the_captured_exclusion(self):
        content = FIXTURE_RULE.read_text()
        assert content.count("(excluded)") == 1
        assert "    Rule: Width control; error (excluded)\n" in content

    def test_excluded_rule_error_is_info_and_keeps_its_rule_name(self):
        report = DRCReport.load(str(FIXTURE_RULE))

        excluded = [v for v in report.violations if v.is_info]
        assert len(excluded) == 1
        assert excluded[0].type_str == "track_width"
        assert excluded[0].rule == "Width control"

    def test_live_warning_survives_alongside_the_excluded_error(self):
        report = DRCReport.load(str(FIXTURE_RULE))

        assert (report.error_count, report.warning_count, report.info_count) == (0, 1, 1)
        assert [v.type_str for v in report.warnings] == ["track_dangling"]
        assert len(report.violations) == 2
        # The waived error no longer gates; the dangling-track warning never did.
        assert report.passed


def test_rule_like_exclusion_note_in_pinned_native_report():
    # KiCad 10.0.6 capture. The exclusion note follows the track's location.
    report = DRCReport.load(str(_FIXTURES / "kicad10_excluded_note_11265.rpt"))

    assert [(v.type_str, v.severity, v.rule) for v in report.violations] == [
        ("track_dangling", Severity.WARNING, ""),
        ("track_width", Severity.INFO, "Width control"),
    ]
    assert report.passed


@pytest.mark.parametrize(
    ("severity_line", "note", "rule"),
    [
        ("Rule: Width control; error (excluded)", "Rule: Width control; error", "Width control"),
        ("Local override; warning (excluded)", "Local override; warning", ""),
        ("Local override; error (excluded)", "Rule: Other; error (excluded)", ""),
    ],
)
def test_exclusion_note_cannot_replace_the_structural_severity(severity_line, note, rule):
    content = _text_report(severity_line).replace(_FOOTER, f"    {note}\n{_FOOTER}")
    (violation,) = parse_text_report(content).violations

    assert violation.severity is Severity.INFO
    assert violation.rule == rule


# ---------------------------------------------------------------------------
# Synthetic coverage of the suffix grammar (edge cases the captures cannot show)
# ---------------------------------------------------------------------------


class TestRuleLineExcluded:
    @pytest.mark.parametrize("severity", ["error", "warning"])
    def test_rule_line_with_suffix_is_info(self, severity):
        report, violation = _single(f"Rule: Width control; {severity} (excluded)")

        assert violation.severity is Severity.INFO
        assert violation.rule == "Width control"
        assert violation.is_info
        assert report.passed
        assert (report.error_count, report.warning_count, report.info_count) == (0, 0, 1)

    def test_excluded_error_alone_does_not_gate(self):
        report, _ = _single("Rule: board setup constraints; error (excluded)")

        assert report.passed
        assert report.blocking_count == 0


class TestLocalOverrideLineExcluded:
    @pytest.mark.parametrize("severity", ["error", "warning"])
    def test_override_line_with_suffix_is_info(self, severity):
        report, violation = _single(f"Local override; {severity} (excluded)", type_="via_dangling")

        assert violation.severity is Severity.INFO
        assert violation.rule == ""
        assert report.passed
        assert (report.error_count, report.warning_count, report.info_count) == (0, 0, 1)


class TestSuffixGrammar:
    @pytest.mark.parametrize(
        "severity_line",
        [
            "Rule: Width control; ERROR (Excluded)",
            "Rule: Width control; error   (excluded)",
            "Local override; WARNING (EXCLUDED)",
            "Local override; error\t(excluded)",
        ],
    )
    def test_suffix_matching_is_case_insensitive_and_spacing_tolerant(self, severity_line):
        _, violation = _single(severity_line)

        assert violation.severity is Severity.INFO

    @pytest.mark.parametrize(
        "severity_line,expected",
        [
            ("Rule: Width control; error", Severity.ERROR),
            ("Rule: Width control; warning", Severity.WARNING),
            ("Local override; error", Severity.ERROR),
            ("Local override; warning", Severity.WARNING),
            ("Rule: Width control; Error", Severity.ERROR),
        ],
    )
    def test_lines_without_suffix_parse_as_before(self, severity_line, expected):
        report, violation = _single(severity_line)

        assert violation.severity is expected
        assert report.info_count == 0
        assert report.passed == (expected is Severity.WARNING)

    def test_excluded_in_rule_name_is_not_an_exclusion(self):
        report, violation = _single("Rule: header (excluded); error")

        assert violation.severity is Severity.ERROR
        assert violation.rule == "header (excluded)"
        assert not report.passed

    @pytest.mark.parametrize(
        "severity_line",
        [
            "Local override; error (excluded by owner)",
            "Local override; error excluded",
            "Local override; error (excluded",
        ],
    )
    def test_anything_but_the_literal_suffix_keeps_the_live_severity(self, severity_line):
        _, violation = _single(severity_line)

        assert violation.severity is Severity.ERROR

    def test_excluded_and_live_findings_in_one_report(self):
        content = (
            f"{_HEADER}"
            "** Found 2 DRC violations **\n"
            "[clearance]: Clearance violation (netclass 'Default' clearance 0.2000 mm; actual 0.1154 mm)\n"
            "    Rule: netclass 'Default'; error\n"
            "    @(162.4500 mm, 100.3250 mm): Pad 6 [<no net>] of U3 on F.Cu\n"
            "[track_width]: Track width (rule 'Width control' min width 0.4000 mm; actual 0.2000 mm)\n"
            "    Rule: Width control; error (excluded)\n"
            "    @(10.0000 mm, 10.0000 mm): Track [SIG] on F.Cu, length 10000.0000 mm\n"
            f"{_FOOTER}"
        )
        report = parse_text_report(content)

        assert [v.severity for v in report.violations] == [Severity.ERROR, Severity.INFO]
        assert (report.error_count, report.warning_count, report.info_count) == (1, 0, 1)
        assert not report.passed
