"""The final pour-slot cleanup keeps the manufacturer's mask result (issue #10883).

``optimize-traces --drc-aware --mfr jlcpcb-tier1 --pour-slots`` refereed each
final-cleanup edit with native DRC counts only, so a spread that carried a run
into a mask opening was saved (``success=true``, ``saved=true``) while a fresh
``kct check --mfr`` on the result reported a new ``mask_to_copper`` error.  The
ordinary per-net pass already screens that rule (issue #9748); this module
covers the same acceptance applied to the later, geometry-changing pass.

The two-track control below is the issue's: two different-net runs across a
GND pour slot a strip, each passing 0.15 mm beside its own pad's opening.  The
cleanup moves the shorter run away from the longer one, so with the issue's
segment order the upper run (net B) spreads upward into TP2's opening, while
packing moves it down, away from the opening.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.cli import optimize_cmd
from kicad_tools.router.optimizer.mask_screen import (
    MaskExposureScreen,
    mask_exposure_screen_for_manufacturer,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.pour_slot import iter_pour_slot_pairs

JLCPCB_CLEARANCE = 0.09

#: Netclass clearance 0.3 mm, as the issue's control declares it.
MINIMAL_PROJECT = {
    "meta": {"filename": "control.kicad_pro", "version": 1},
    "net_settings": {"classes": [{"name": "Default", "clearance": 0.3, "track_width": 0.2}]},
}
#: The same netclass in the shape KiCad writes: ``board.design_settings`` is
#: where the pure mask snapshot reads the project's mask settings.
KICAD_PROJECT = {
    **MINIMAL_PROJECT,
    "board": {
        "design_settings": {
            "rules": {
                "min_copper_edge_clearance": 0.0,
                "solder_mask_clearance": 0.0,
                "solder_mask_min_width": 0.0,
            }
        }
    },
}

_RUN_A = '(segment (start 9 10) (end 21 10) (width 0.2) (layer "F.Cu") (net 1))\n'
_RUN_B = '(segment (start 10 10.82) (end 20 10.82) (width 0.2) (layer "F.Cu") (net 2))\n'
_SHORT_A = '(segment (start 10 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
_LONG_B = '(segment (start 9 10.82) (end 21 10.82) (width 0.2) (layer "F.Cu") (net 2))\n'


def _control(
    tmp_path: Path, *, project: dict = KICAD_PROJECT, mover: str = "B", chamfer: bool = False
) -> Path:
    """Write the issue's two-track control and return the board path.

    The cleanup moves the shorter run away from the longer one.  ``mover="B"``
    is the issue's order: B is shorter, so it spreads up into TP2's opening.
    ``mover="A"`` makes A the shorter run, so it spreads down, away from TP2's
    opening; TP1 then sits far enough below that the spread stays clear.
    ``chamfer`` gives both pads a shape the pure mask snapshot cannot model.
    """
    if mover == "B":
        runs, tp1_y = _RUN_A + _RUN_B, 9.4
    else:
        runs, tp1_y = _SHORT_A + _LONG_B, 8.6
    shape = " (chamfer top_left)" if chamfer else ""
    board = tmp_path / "control.kicad_pcb"
    board.write_text(
        '(kicad_pcb (version 20241229) (generator "pcbnew")\n'
        '(general (thickness 1.6)) (paper "A4")\n'
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user) '
        '(38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))\n'
        "(setup (pad_to_mask_clearance 0.05))\n"
        '(net 0 "") (net 1 "A") (net 2 "B") (net 3 "GND")\n'
        f'(footprint "Control" (layer "F.Cu") (at 15 {tp1_y}) '
        '(uuid "10000000-0000-4000-8000-000000000001") '
        '(property "Reference" "TP1" (at 0 0) (layer "F.SilkS")) '
        '(pad "1" smd rect (uuid "20000000-0000-4000-8000-000000000001") (at 0 0) (size 1 0.6) '
        f'(layers "F.Cu" "F.Mask") (net 1 "A"){shape}))\n'
        '(footprint "Control" (layer "F.Cu") (at 15 11.42) '
        '(uuid "10000000-0000-4000-8000-000000000002") '
        '(property "Reference" "TP2" (at 0 0) (layer "F.SilkS")) '
        '(pad "1" smd rect (uuid "20000000-0000-4000-8000-000000000002") (at 0 0) (size 1 0.6) '
        f'(layers "F.Cu" "F.Mask") (net 2 "B"){shape}))\n\n'
        "(gr_rect (start 3 3) (end 27 23) (stroke (width 0.05) (type default)) (fill none) "
        '(layer "Edge.Cuts"))\n'
        + runs
        + '(zone (net 3) (net_name "GND") (layer "F.Cu") (hatch edge 0.5)\n'
        "(connect_pads (clearance 0.3)) (min_thickness 0.2) "
        "(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))\n"
        "(polygon (pts (xy 4 4) (xy 26 4) (xy 26 22) (xy 4 22)))))\n"
    )
    board.with_suffix(".kicad_pro").write_text(json.dumps(project))
    return board


def _pcb(board: Path) -> PCB:
    return PCB.load(str(board))


def _segments(board: Path) -> list[tuple]:
    return sorted((s.start, s.end, s.net_name) for s in _pcb(board).segments)


def _slot_pairs(board: Path) -> list:
    return list(iter_pour_slot_pairs(_pcb(board)))


def _screen() -> MaskExposureScreen:
    screen = mask_exposure_screen_for_manufacturer("jlcpcb-tier1")
    assert screen is not None
    return screen


def _mask_count(board: Path) -> int:
    """The strict screen's whole-snapshot count on a complete project."""
    count = _screen().count(board, _pcb(board))
    assert count is not None
    return count


@pytest.fixture
def no_native(monkeypatch):
    """The native referee, refill and kicad-cli baseline are independent of
    the mask screen; the pure screen and the pair detector run for real."""

    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", lambda *a, **kw: {})
    monkeypatch.setattr(optimize_cmd, "_refill_written_board", lambda *a, **kw: (True, None))
    # The fill half of the referee (Issue #11094): nothing lost, every gap filled.
    monkeypatch.setattr(optimize_cmd, "_make_pour_fill_referee", lambda *a, **kw: lambda p, g: {})
    monkeypatch.setattr(
        optimize_cmd,
        "_kicad_cli_clearance_errors",
        lambda *a, **kw: {"available": True, "clearance_errors": 0, "reason": None},
    )


def _run(board: Path, *, pack: bool, screen: MaskExposureScreen | None) -> dict:
    return optimize_cmd._run_pour_slot_pass(
        board, board.with_suffix(".kicad_pro"), pack=pack, mask_screen=screen
    )


class TestCountModeled:
    """The relative count the per-edit referee needs (issue #10883)."""

    def test_complete_snapshot_matches_strict_count(self, tmp_path: Path):
        board = _control(tmp_path)
        screen = MaskExposureScreen(JLCPCB_CLEARANCE)
        pcb = _pcb(board)
        assert screen.count(board, pcb) == 0
        assert screen.count_modeled(board, pcb) == (0, ())

    def test_incomplete_snapshot_still_counts_modeled_openings(self, tmp_path: Path):
        """The issue's minimal ``.kicad_pro`` (no ``board.design_settings``)
        makes the snapshot incomplete, yet both pad openings are modeled."""
        board = _control(tmp_path, project=MINIMAL_PROJECT)
        screen = MaskExposureScreen(JLCPCB_CLEARANCE)
        pcb = _pcb(board)
        assert screen.count(board, pcb) is None  # the strict screen latches off
        assert screen.count_modeled(board, pcb) == (0, ("project-settings",))
        assert screen.status == "not_evaluated"  # count_modeled leaves it alone

    def test_no_modeled_opening_yields_no_count(self, tmp_path: Path):
        """A board whose only pad is unsupported leaves nothing to screen."""
        board = tmp_path / "chamfered.kicad_pcb"
        board.write_text(
            "(kicad_pcb (version 20240108)\n"
            '\t(generator "test")\n'
            '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            "\t(setup (pad_to_mask_clearance 0))\n"
            '\t(net 0 "") (net 1 "N1")\n'
            '\t(footprint "FLAT" (layer "F.Cu") (at 100 50)\n'
            '\t\t(uuid "fp-a")\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 1.2 0.6) (layers "F.Cu" "F.Paste" "F.Mask") '
            "(chamfer top_left)\n"
            '\t\t\t(uuid "pad-a1") (net 1 "N1"))\n'
            "\t)\n"
            '\t(segment (start 97 50) (end 100.2 50) (width 0.25) (layer "F.Cu") (net 1) '
            '(uuid "s1"))\n'
            ")\n"
        )
        assert MaskExposureScreen(JLCPCB_CLEARANCE).count_modeled(board, _pcb(board)) == (
            None,
            ("advanced-pad",),
        )

    def test_gaps_name_each_unsupported_feature_once(self, tmp_path: Path):
        board = _control(tmp_path, project=MINIMAL_PROJECT)
        board.with_suffix(".kicad_dru").write_text(
            '(version 1)\n(rule "x" (condition "A") (constraint clearance (min 0.3mm)))\n'
        )
        assert MaskExposureScreen(JLCPCB_CLEARANCE).count_modeled(board, _pcb(board)) == (
            0,
            ("custom-rules", "project-settings"),
        )


class TestFinalCleanupRejectsExposure:
    def test_spread_into_a_mask_opening_is_rejected(self, tmp_path: Path, no_native):
        board = _control(tmp_path)
        before = _segments(board)
        assert _mask_count(board) == 0
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 0 and result["left_alone"] == 1
        assert result["pairs_before"] == result["pairs_after"] == 1
        assert _segments(board) == before  # the edit was undone, nothing saved
        assert _mask_count(board) == 0
        assert result["mask_to_copper"] == "screened"
        assert result["mask_to_copper_gaps"] == []
        assert result["left_alone_by_reason"] == {"referee rejected (mask_to_copper +1)": 1}

    def test_issue_minimal_project_is_still_rejected(self, tmp_path: Path, no_native):
        """The issue's exact control files: the gaps are reported and the
        edit is still rejected against the openings the snapshot did model."""
        board = _control(tmp_path, project=MINIMAL_PROJECT)
        before = _segments(board)
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 0 and result["left_alone"] == 1
        assert _segments(board) == before
        assert result["mask_to_copper"] == "partial"
        assert result["mask_to_copper_gaps"] == ["project-settings"]
        assert result["left_alone_by_reason"] == {"referee rejected (mask_to_copper +1)": 1}

    def test_without_the_screen_the_spread_is_saved(self, tmp_path: Path, no_native):
        """Root cause: the same edit under the pre-#10883 referee."""
        board = _control(tmp_path)
        result = _run(board, pack=False, screen=None)
        assert result["spread"] == 1 and result["pairs_after"] == 0
        assert result["mask_to_copper"] == "off"
        assert _mask_count(board) >= 1  # the regression the issue reports

    def test_pack_moves_away_from_the_opening_and_is_kept(self, tmp_path: Path, no_native):
        board = _control(tmp_path)
        result = _run(board, pack=True, screen=_screen())
        assert result["spread"] == 0 and result["packed"] == 1
        assert result["pairs_before"] == 1 and result["pairs_after"] == 0
        assert result["left_alone"] == 0
        assert result["mask_to_copper"] == "screened"
        assert _mask_count(board) == 0

    def test_spread_away_from_a_mask_opening_is_kept(self, tmp_path: Path, no_native):
        board = _control(tmp_path, mover="A")
        assert len(_slot_pairs(board)) == 1
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 1 and result["pairs_after"] == 0
        assert result["left_alone"] == 0
        assert result["mask_to_copper"] == "screened"
        assert _mask_count(board) == 0

    def test_edit_that_moves_an_exposure_to_another_opening_is_rejected(
        self, tmp_path: Path, no_native
    ):
        """Total-preserving swap: the spread clears TP3's opening but exposes
        TP2's, so the aggregate stays 1 -> 1 while a fresh check reports an
        error at a pad that was clean on the input (review of PR #10892)."""
        board = _control(tmp_path)
        text = board.read_text()
        text = text.replace(
            _RUN_A, '(segment (start 5 10) (end 17 10) (width 0.2) (layer "F.Cu") (net 1))\n'
        )
        tp3 = (
            '(footprint "Control" (layer "F.Cu") (at 19 10.41) '
            '(uuid "10000000-0000-4000-8000-000000000003") '
            '(property "Reference" "TP3" (at 0 0) (layer "F.SilkS")) '
            '(pad "1" smd rect (uuid "20000000-0000-4000-8000-000000000003") (at 0 0) '
            '(size 1 0.6) (layers "F.Cu" "F.Mask") (net 2 "B")))\n'
        )
        board.write_text(text.replace("(gr_rect", tp3 + "(gr_rect", 1))
        before = _segments(board)
        assert len(_slot_pairs(board)) == 1
        assert _mask_count(board) == 1  # TP3 is already exposed on the input
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 0 and result["left_alone"] == 1
        assert _segments(board) == before

    def test_swap_is_a_regression_by_opening_not_by_total(self):
        from kicad_tools.optim.pour_slot_cleanup import _no_worse, _regressed_reason

        base = {"mask_to_copper": 1, "mask_to_copper@F.Mask:tp3": 1}
        swap = {"mask_to_copper": 1, "mask_to_copper@F.Mask:tp2": 1}
        assert not _no_worse(swap, base)  # same total, a new opening exposed
        assert _regressed_reason(swap, base) == (
            "referee rejected (mask_to_copper +1 at F.Mask:tp2)"
        )
        cleared = {"mask_to_copper": 0}
        assert _no_worse(cleared, base)

    def test_independent_clean_edit_is_retained(self, tmp_path: Path, no_native):
        """Two slot pairs: the exposed spread is rejected, the far one kept."""
        board = _control(tmp_path)
        far = (
            '(segment (start 9 17) (end 21 17) (width 0.2) (layer "F.Cu") (net 1))\n'
            '(segment (start 10 17.82) (end 20 17.82) (width 0.2) (layer "F.Cu") (net 2))\n'
        )
        board.write_text(board.read_text().replace("(zone", far + "(zone"))
        assert len(_slot_pairs(board)) == 2
        before = _segments(board)
        near_b, far_b = sorted(s for s in before if s[2] == "B")  # by start, then y
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 1 and result["left_alone"] == 1
        assert result["pairs_before"] == 2 and result["pairs_after"] == 1
        assert result["mask_to_copper"] == "screened"
        assert _mask_count(board) == 0
        after = set(_segments(board))
        assert near_b in after  # the exposed run stayed put
        assert far_b not in after  # the far run spread
        (moved,) = [s for s in after if s[2] == "B" and s != near_b]
        assert moved[0][1] > far_b[0][1]

    def test_nothing_modeled_is_reported_not_evaluated(self, tmp_path: Path, no_native):
        """Pads the snapshot cannot model leave nothing to screen: the edit
        proceeds as before and the summary says the mask check did not run."""
        board = _control(tmp_path, chamfer=True)
        result = _run(board, pack=False, screen=_screen())
        assert result["spread"] == 1 and result["pairs_after"] == 0
        assert result["mask_to_copper"] == "not_evaluated"
        assert result["mask_to_copper_gaps"] == ["advanced-pad"]

    def test_no_pair_still_reports_the_screen(self, tmp_path: Path, no_native):
        """With nothing to clean the referee never runs; the summary still
        says what the screen would have seen rather than ``off``."""
        board = _control(tmp_path)
        board.write_text(
            board.read_text().replace(
                _RUN_B,
                '(segment (start 22 10.82) (end 25 10.82) (width 0.2) (layer "F.Cu") (net 2))\n',
            )
        )
        assert _slot_pairs(board) == []
        result = _run(board, pack=False, screen=_screen())
        assert result["pairs_before"] == 0 and result["spread"] == 0
        assert result["mask_to_copper"] == "screened"
        assert result["mask_to_copper_gaps"] == []


class TestPublicCommand:
    """``kct optimize-traces --drc-aware --mfr jlcpcb-tier1 --pour-slots``."""

    @pytest.mark.parametrize("pack", [False, True], ids=["spread-only", "spread-and-pack"])
    def test_json_reports_the_mask_check_and_saves_no_exposure(
        self, tmp_path: Path, capsys, no_native, pack
    ):
        from kicad_tools.cli import main

        board = _control(tmp_path)
        out = tmp_path / "result.kicad_pcb"
        original = _segments(board)
        argv = [
            "optimize-traces",
            str(board),
            "-o",
            str(out),
            "--project",
            str(board.with_suffix(".kicad_pro")),
            "--mfr",
            "jlcpcb-tier1",
            "--drc-aware",
            "--pour-slots",
            "--no-merge",
            "--no-zigzag",
            "--no-45",
            "--no-jogs",
            "--no-staircase",
            "--no-pull-tight",
            "--no-detour",
            "--format",
            "json",
        ]
        if pack:
            argv.append("--pour-slots-pack")
        assert main(argv) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["success"] and data["saved"]
        pour = data["pour_slots"]
        assert pour["mask_to_copper"] == "screened" and pour["mask_to_copper_gaps"] == []
        assert pour["spread"] == 0
        assert pour["packed"] == int(pack)
        assert _mask_count(out) == 0
        assert _segments(board) == original  # the input is untouched

    def test_without_drc_aware_reports_off(self, tmp_path: Path, capsys, no_native):
        from kicad_tools.cli import main

        board = _control(tmp_path)
        assert main(["optimize-traces", str(board), "--pour-slots", "--format", "json"]) == 0
        pour = json.loads(capsys.readouterr().out)["pour_slots"]
        assert pour["mask_to_copper"] == "off"
        assert pour["spread"] == 1

    def test_text_summary_names_the_mask_check(self, tmp_path: Path, capsys, no_native):
        from kicad_tools.cli import main

        board = _control(tmp_path)
        argv = [
            "optimize-traces",
            str(board),
            "--pour-slots",
            "--mfr",
            "jlcpcb-tier1",
            "--drc-aware",
        ]
        assert main(argv) == 0
        out = capsys.readouterr().out
        assert "mask_to_copper: screened" in out
        assert "left alone: 1 x referee rejected (mask_to_copper +1)" in out
