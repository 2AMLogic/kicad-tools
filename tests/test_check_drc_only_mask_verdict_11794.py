"""Issue #11794: ``kct check --drc-only`` must not report ``pass`` when the
default-applied ``mask_to_copper`` check did not complete.

Before the fix the ``--drc-only`` branch counted errors and warnings only, so
one JSON document said ``"verdict": "pass"`` next to ``summary.passed: false``
and ``summary.coverage_blocking_unknown: ["mask_to_copper"]``.  The verdict is
now ``incomplete``, as it already was without ``--drc-only``.  The exit code
stays 0: that is the documented ``--drc-only`` contract (#8842 upgrade note --
"the verdict is ``incomplete`` ... and ``--drc-only`` does not gate on it"),
and the board recipes that run this command gate on the exit code.

None of these cases depends on whether *this host* has a qualified KiCad: the
native mask call is patched to return a controlled assessment (the same
mechanics as ``tests/test_mask_copper.py::_patch_assessment``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from kicad_tools.validate.mask_copper import (
    MaskCopperAssessment,
    MaskCopperMeasurement,
    MaskCopperPolicy,
    MaskSourceBinding,
)
from kicad_tools.validate.violations import DRCResults, DRCViolation

_POLICY = MaskCopperPolicy(0.09, "spec", "process", "revision")


def _measurement(disposition: str) -> MaskCopperMeasurement:
    return MaskCopperMeasurement(
        opening_uuids=("00000000-0000-0000-0000-000000000001",),
        conductor_uuid="00000000-0000-0000-0000-000000000002",
        mask_side="F.Mask",
        copper_layer="F.Cu",
        location_mm=(1.0, 2.0),
        clearance_mm=0.01,
        exposed_area_mm2=0.5,
        relation="overlap",
        disposition=disposition,
        uncertainty_mm=0.0,
        opening_kind="pad:rect",
        mask_defined=False,
        margin_provenance="native",
    )


def _complete(**kwargs) -> MaskCopperAssessment:
    """An assessment that ran to completion (``passed`` unless given findings)."""
    return MaskCopperAssessment(
        coverage="complete",
        policy=_POLICY,
        binding=MaskSourceBinding("a" * 64, None, None, "b" * 64),
        **kwargs,
    )


def _did_not_complete(coverage: str = "incomplete", **kwargs) -> MaskCopperAssessment:
    return MaskCopperAssessment(
        coverage=coverage, policy=_POLICY, reasons=["native unavailable"], **kwargs
    )


def _verdict(tmp_path: Path, *assessments, violations=(), **kwargs):
    from kicad_tools.cli.check_cmd import evaluate_check_verdict

    results = DRCResults(
        list(violations), mask_copper_assessments=list(assessments), rules_checked=1
    )
    kwargs.setdefault("drc_only", True)
    kwargs.setdefault("mask_copper_default", True)
    return evaluate_check_verdict(tmp_path / "x.kicad_pcb", results, **kwargs)


# ---------------------------------------------------------------------------
# evaluate_check_verdict: the drc_only=True, mask_copper_default=True cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("coverage", ["incomplete", "not_run"])
def test_incomplete_default_mask_reads_incomplete_and_exits_zero(tmp_path, coverage):
    """One assessment that did not complete, no findings: ``incomplete``, exit 0."""
    v = _verdict(tmp_path, _did_not_complete(coverage))

    assert (v.verdict, v.exit_code) == ("incomplete", 0)
    assert v.meta is None  # still the --drc-only path: no meta rollup
    assert v.mask_incomplete is True


def test_drc_only_and_meta_path_agree_on_the_verdict(tmp_path):
    """The same assessment gives the same verdict with and without ``--drc-only``.

    Only the exit code differs: the meta path gates on incompleteness (2),
    ``--drc-only`` does not (0).
    """
    drc_only = _verdict(tmp_path, _did_not_complete())
    meta_path = _verdict(tmp_path, _did_not_complete(), drc_only=False)

    assert drc_only.verdict == meta_path.verdict == "incomplete"
    assert (drc_only.exit_code, meta_path.exit_code) == (0, 2)


def test_complete_default_mask_still_passes(tmp_path):
    v = _verdict(tmp_path, _complete())

    assert (v.verdict, v.exit_code) == ("pass", 0)
    assert v.mask_incomplete is False


def test_no_mask_assessment_still_passes(tmp_path):
    """``--skip mask_to_copper`` / a manufacturer with no default policy."""
    v = _verdict(tmp_path)

    assert (v.verdict, v.exit_code) == ("pass", 0)


@pytest.mark.parametrize(
    "assessment",
    [
        pytest.param(_complete(measurements=[_measurement("violation")]), id="completed"),
        pytest.param(
            _did_not_complete(measurements=[_measurement("uncertain")]),
            id="provisional-on-incomplete",
        ),
    ],
)
def test_real_mask_finding_still_fails(tmp_path, assessment):
    """A real mask violation is ``fail`` / exit 2, never softened to ``incomplete``."""
    v = _verdict(tmp_path, assessment)

    assert (v.verdict, v.exit_code) == ("fail", 2)
    assert v.mask_incomplete is False


def test_explicit_mask_request_that_cannot_run_still_fails(tmp_path):
    """The #8949 boundary: an explicitly requested check that cannot run is a failure."""
    v = _verdict(tmp_path, _did_not_complete("not_run"), mask_copper_default=False)

    assert (v.verdict, v.exit_code) == ("fail", 2)


@pytest.mark.parametrize(
    ("severity", "strict", "expected"),
    [
        ("error", False, ("fail", 2)),
        ("warning", True, ("fail", 2)),
        # Warnings without --strict never fail; the run is still incomplete.
        ("warning", False, ("incomplete", 0)),
        ("info", False, ("incomplete", 0)),
    ],
)
def test_findings_take_precedence_over_incompleteness(tmp_path, severity, strict, expected):
    """Incompleteness never masks a failure (and nothing but a failure masks it)."""
    finding = DRCViolation("example", severity, "x")
    v = _verdict(tmp_path, _did_not_complete(), violations=[finding], strict=strict)

    assert (v.verdict, v.exit_code) == expected


@pytest.mark.parametrize(("allow_incomplete", "exit_code"), [(False, 2), (True, 0)])
def test_dfm_table_incompleteness_keeps_its_exit_code(tmp_path, allow_incomplete, exit_code):
    """A missing DFM-table entry still gates under ``--drc-only`` (#8839).

    The mask case must not swallow it: both incomplete at once is still
    exit 2 without ``--allow-incomplete``.
    """
    v = _verdict(
        tmp_path, _did_not_complete(), dfm_incomplete=True, allow_incomplete=allow_incomplete
    )

    assert (v.verdict, v.exit_code) == ("incomplete", exit_code)


# ---------------------------------------------------------------------------
# The CLI form, with the native assessment patched
# ---------------------------------------------------------------------------


def _patch_assessment(monkeypatch, coverage: str, **kwargs) -> None:
    """Make the checker's native mask call return a controlled assessment.

    A ``complete`` assessment is bound to the board's real source bytes, as a
    native run binds it -- otherwise :meth:`DRCChecker.check_mask_to_copper`
    downgrades it to ``incomplete``.
    """

    def fake(path, policy=None, intents=(), **native_options):
        if coverage != "complete":
            return MaskCopperAssessment(
                coverage=coverage, policy=policy, reasons=["native unavailable"], **kwargs
            )
        source = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        return MaskCopperAssessment(
            coverage="complete",
            policy=policy,
            binding=MaskSourceBinding(source, None, None, "b" * 64),
            **kwargs,
        )

    monkeypatch.setattr("kicad_tools.validate.mask_copper.check_mask_to_copper", fake)


@pytest.fixture
def board(tmp_path: Path) -> Path:
    from kicad_tools.schema.pcb import PCB

    path = tmp_path / "b.kicad_pcb"
    PCB.create(width=10, height=10, layers=2).save(path)
    return path


def _run_json(board: Path, capsys, *extra) -> tuple[int, dict]:
    from kicad_tools.cli.check_cmd import main

    rc = main([str(board), "--drc-only", "--mfr", "jlcpcb", "--format", "json", *extra])
    out = capsys.readouterr().out
    return rc, json.loads(out[out.index("{") :])


def _run_text(board: Path, capsys, *extra) -> tuple[int, str]:
    from kicad_tools.cli.check_cmd import main

    rc = main([str(board), "--drc-only", "--mfr", "jlcpcb", *extra])
    return rc, capsys.readouterr().out


def _closing_line(out: str) -> str:
    return out.rstrip().splitlines()[-1]


def test_cli_json_reports_incomplete_with_exit_code_zero(board, capsys, monkeypatch):
    _patch_assessment(monkeypatch, "incomplete")
    rc, data = _run_json(board, capsys)

    # The verdict now agrees with the two fields that already said so.
    assert data["verdict"] == "incomplete"
    assert data["summary"]["passed"] is False
    assert data["summary"]["coverage_blocking_unknown"] == ["mask_to_copper"]
    # --drc-only does not gate on it, and the JSON carries the real exit code.
    assert data["exit_code"] == rc == 0
    # Still the legacy --drc-only document: no meta rollup.
    assert "meta_checks" not in data


def test_cli_output_file_carries_the_same_verdict(board, tmp_path, capsys, monkeypatch):
    """``--drc-only --output`` is the form the board recipes run."""
    from kicad_tools.cli.check_cmd import main

    _patch_assessment(monkeypatch, "incomplete")
    report = tmp_path / "drc_report.json"
    rc = main([str(board), "--drc-only", "--mfr", "jlcpcb", "--output", str(report)])
    capsys.readouterr()
    data = json.loads(report.read_text())

    assert rc == 0
    assert (data["verdict"], data["exit_code"]) == ("incomplete", 0)


def test_cli_json_complete_assessment_still_passes(board, capsys, monkeypatch):
    _patch_assessment(monkeypatch, "complete")
    rc, data = _run_json(board, capsys)

    assert data["mask_copper_assessments"][0]["passed"] is True
    assert (data["verdict"], data["exit_code"], rc) == ("pass", 0, 0)
    assert data["summary"]["passed"] is True


def test_cli_json_real_mask_violation_still_fails(board, capsys, monkeypatch):
    _patch_assessment(monkeypatch, "complete", measurements=[_measurement("violation")])
    rc, data = _run_json(board, capsys)

    assert (data["verdict"], data["exit_code"], rc) == ("fail", 2, 2)


def test_cli_json_skipped_mask_check_still_passes(board, capsys, monkeypatch):
    """The documented opt-out is untouched: no assessment, nothing incomplete."""
    _patch_assessment(monkeypatch, "incomplete")
    rc, data = _run_json(board, capsys, "--skip", "mask_to_copper")

    assert not data.get("mask_copper_assessments")
    assert (data["verdict"], data["exit_code"], rc) == ("pass", 0, 0)


@pytest.mark.parametrize("extra", [(), ("--errors-only",)], ids=["plain", "errors-only"])
def test_cli_text_closing_line_says_incomplete(board, capsys, monkeypatch, extra):
    """The human output ends on the verdict, including board 07's ``--errors-only`` form."""
    _patch_assessment(monkeypatch, "incomplete")
    rc, out = _run_text(board, capsys, *extra)

    assert rc == 0
    closing = _closing_line(out)
    assert closing.startswith("DRC INCOMPLETE - ")
    assert "mask_to_copper" in closing and "--drc-only" in closing
    assert "DRC PASSED" not in out


def test_cli_text_closing_line_unchanged_when_the_check_completed(board, capsys, monkeypatch):
    _patch_assessment(monkeypatch, "complete")
    rc, out = _run_text(board, capsys)

    assert rc == 0
    assert _closing_line(out).startswith("DRC PASSED - ")
    assert "DRC INCOMPLETE" not in out


def test_cli_text_closing_line_unchanged_on_the_meta_path(board, capsys, monkeypatch):
    """Without ``--drc-only`` the ``Overall:`` line already carries the verdict."""
    from kicad_tools.cli.check_cmd import main

    _patch_assessment(monkeypatch, "incomplete")
    rc = main([str(board), "--mfr", "jlcpcb"])
    out = capsys.readouterr().out

    assert rc == 2
    assert "DRC INCOMPLETE" not in out
    assert "DRC NOT QUALIFIED - " in out
    overall = next(line for line in out.splitlines() if line.startswith("Overall:"))
    assert "INCOMPLETE" in overall


# ---------------------------------------------------------------------------
# output_table: the closing line with findings present
# ---------------------------------------------------------------------------


def _table_closing_line(capsys, tmp_path, violations, **kwargs) -> str:
    from kicad_tools.cli.check_cmd import output_table

    results = DRCResults(list(violations), mask_copper_assessments=[_did_not_complete()])
    output_table(list(violations), results, tmp_path / "b.kicad_pcb", "jlcpcb", 2, False, **kwargs)
    return _closing_line(capsys.readouterr().out)


def test_table_warnings_no_longer_hide_the_incomplete_verdict(capsys, tmp_path):
    """``DRC WARNING - Review warnings`` used to be the whole closing line here."""
    warning = DRCViolation("copper_sliver", "warning", "x")
    closing = _table_closing_line(capsys, tmp_path, [warning], incomplete_note="mask did not run")

    assert closing == "DRC INCOMPLETE - mask did not run; review warnings"


def test_table_errors_still_read_failed(capsys, tmp_path):
    error = DRCViolation("clearance", "error", "x")
    closing = _table_closing_line(capsys, tmp_path, [error], incomplete_note="mask did not run")

    assert closing == "DRC FAILED - Fix errors before manufacturing"


def test_table_without_a_note_keeps_the_existing_line(capsys, tmp_path):
    """Callers that pass no note (the meta path) see no change."""
    info = DRCViolation("example", "info", "advisory")

    assert _table_closing_line(capsys, tmp_path, [info]).startswith("DRC NOT QUALIFIED - ")
    assert _table_closing_line(capsys, tmp_path, []).startswith("DRC NOT QUALIFIED - ")


# ---------------------------------------------------------------------------
# Issue #11816: the two gated DFM causes reach the same closing line
#
# ``evaluate_check_verdict`` also turns a would-be ``pass`` into ``incomplete``
# for a stackup with no DFM-table entry (#8839) and for an uncovered
# danger-capable fab DFM parity row (#8845), and both exit 2 under
# ``--drc-only``.  Their note used to be dropped, so the table closed with
# ``DRC PASSED`` beside that exit code.  ``--copper 3`` on a 2-layer board has
# no jlcpcb entry; ``--skip mask_to_copper`` isolates the DFM cause.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [(), ("--errors-only",)], ids=["plain", "errors-only"])
def test_cli_text_dfm_table_gap_closes_incomplete_and_exits_two(board, capsys, extra):
    rc, out = _run_text(board, capsys, "--skip", "mask_to_copper", "--copper", "3", *extra)

    assert rc == 2
    closing = _closing_line(out)
    assert closing.startswith("DRC INCOMPLETE - ")
    assert "DFM threshold entry" in closing and "3oz" in closing
    assert "DRC PASSED" not in out


def test_cli_text_covered_stackup_still_passes(board, capsys):
    rc, out = _run_text(board, capsys, "--skip", "mask_to_copper", "--copper", "1")

    assert rc == 0
    assert _closing_line(out).startswith("DRC PASSED - ")
    assert "DRC INCOMPLETE" not in out


def test_cli_text_allow_incomplete_keeps_the_label_and_exits_zero(board, capsys):
    """The label stays truthful; only the exit code is waived."""
    rc, out = _run_text(
        board, capsys, "--skip", "mask_to_copper", "--copper", "3", "--allow-incomplete"
    )

    assert rc == 0
    assert _closing_line(out).startswith("DRC INCOMPLETE - ")


def test_cli_text_simultaneous_dfm_and_mask_gaps_name_both(board, capsys, monkeypatch):
    """Both incomplete at once: the gated DFM cause still decides the exit code."""
    _patch_assessment(monkeypatch, "incomplete")
    rc, out = _run_text(board, capsys, "--copper", "3")

    assert rc == 2
    closing = _closing_line(out)
    assert closing.startswith("DRC INCOMPLETE - ")
    assert "DFM threshold entry" in closing and "mask_to_copper" in closing


def test_cli_json_and_meta_path_keep_their_verdict(board, capsys):
    """Only the ``--drc-only`` table closing line changes."""
    rc, data = _run_json(board, capsys, "--skip", "mask_to_copper", "--copper", "3")
    assert (data["verdict"], data["exit_code"], rc) == ("incomplete", 2, 2)
    assert data["copper_weights"]["dfm_table"]["entry"] is None

    from kicad_tools.cli.check_cmd import main

    capsys.readouterr()
    rc = main([str(board), "--mfr", "jlcpcb", "--skip", "mask_to_copper", "--copper", "3"])
    out = capsys.readouterr().out

    assert rc == 2
    assert "DRC INCOMPLETE" not in out
    overall = next(line for line in out.splitlines() if line.startswith("Overall:"))
    assert "INCOMPLETE" in overall and "dfm_table" in overall


# ---------------------------------------------------------------------------
# _drc_only_incomplete_note: which causes are named, and in what order
# ---------------------------------------------------------------------------


def _parity_report(*categories) -> object:
    from kicad_tools.validate import fab_dfm_parity as fdp

    rows = tuple(fdp.ParityRow(c, (), "not_covered", True, note="test table") for c in categories)
    return fdp.ParityReport("jlcpcb", rows, categories)


def _note(**overrides) -> str | None:
    from kicad_tools.cli.check_cmd import _drc_only_incomplete_note

    kwargs: dict = {
        "verdict": "incomplete",
        "fab_dfm_parity": None,
        "drc_only": True,
        "mfr": "jlcpcb",
        "dfm_incomplete": False,
        "copper_weights": None,
        "mask_incomplete": False,
    }
    kwargs.update(overrides)
    return _drc_only_incomplete_note(**kwargs)


_DFMB = {"dfm_table": {"stackup": "2-layer, 3oz outer / 0oz inner"}}


def test_note_is_none_unless_drc_only_and_incomplete():
    assert _note(verdict="fail", dfm_incomplete=True) is None
    assert _note(verdict="pass") is None
    # The meta path: ``Overall:`` already carries the verdict.
    assert _note(drc_only=False, dfm_incomplete=True, copper_weights=_DFMB) is None


def test_note_names_the_dfm_table_stackup():
    note = _note(dfm_incomplete=True, copper_weights=_DFMB)

    assert note == "no jlcpcb DFM threshold entry for 2-layer, 3oz outer / 0oz inner"


def test_note_names_the_uncovered_parity_rows():
    note = _note(fab_dfm_parity=_parity_report("synthetic_danger", "other_gap"))

    assert note == (
        "kct has no rule for 2 danger-capable fab DFM parity categories: "
        "synthetic_danger, other_gap"
    )
    # A row that is danger-capable but covered is not an incomplete run.
    assert _note(fab_dfm_parity=_parity_report()) is None


def test_note_names_every_cause_in_verdict_order():
    from kicad_tools.cli.check_cmd import _DRC_ONLY_MASK_INCOMPLETE_NOTE

    note = _note(
        dfm_incomplete=True,
        copper_weights=_DFMB,
        fab_dfm_parity=_parity_report("synthetic_danger"),
        mask_incomplete=True,
    )

    assert note == "; ".join(
        (
            "no jlcpcb DFM threshold entry for 2-layer, 3oz outer / 0oz inner",
            "kct has no rule for 1 danger-capable fab DFM parity category: synthetic_danger",
            _DRC_ONLY_MASK_INCOMPLETE_NOTE,
        )
    )
