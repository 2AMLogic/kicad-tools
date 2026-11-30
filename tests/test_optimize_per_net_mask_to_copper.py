"""The per-net DRC-aware referee compares mask_to_copper per opening (issue #10935).

``optimize-traces --drc-aware --mfr jlcpcb`` screened ``mask_to_copper`` in the
per-net rollback gate as one board-wide total (#9748), so a rewrite that
cleared an exposure at one opening and created one at another kept the total
flat, passed the gate, and was saved -- while a fresh ``kct check --mfr``
reported an error at an opening that was clean on the input.  The final
pour-slot cleanup had the same hole and the same fix (#10883); this module
covers the ordinary per-net pass, whose referee now emits the cleanup pass's
``mask_to_copper@<mask layer>:<opening uuid>`` keys and rejects growth of any
of them.

Reachability (the issue's first question) is settled here two ways:

* Through :func:`optimize_pcb` with a hand-written per-net rewrite -- the
  pass's ``optimize_fn`` injection point -- on a two-opening board.
* End to end: the *production* optimizer's ``pull_tight`` slides one run out
  of a through-hole pad's mask band and into an untented via's, under default
  flags and with the pad-zone mask guard engaged (#9524/#9748).  That guard
  builds its zones from pads only, so a via opening is a gap only the referee
  can see.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

from kicad_tools.router.optimizer.config import OptimizationConfig
from kicad_tools.router.optimizer.mask_screen import (
    MaskExposureScreen,
    mask_exposure_screen_for_manufacturer,
)
from kicad_tools.router.optimizer.pcb import (
    _pad_violations_grew,
    _run_drc_error_count_by_category,
    optimize_pcb,
    parse_segments,
)
from kicad_tools.schema.pcb import PCB

JLCPCB_CLEARANCE = 0.09  # the cited interim JLCDFM policy floor (epic #8838)


def _board(*segments: str, chamfered: bool = False) -> str:
    """A three-pad board the pure mask snapshot models completely.

    Pad A1 at (100, 50): a flat 1.2 x 0.6 SMD rect on net 1.  Through-hole
    pads B2 at (110, 50) and C3 at (110, 52): 1.2 mm circles on net 1, whose
    openings are the pad copper (board mask expansion 0).  A 0.25 mm net-2
    track at y = 50.775 sits 0.05 mm from B2's opening -- inside the 0.09 mm
    policy band -- and clear of C3's; at y = 51.325 it is the other way round;
    at y = 51.0 it is clear of both.
    """
    chamfer = "\t\t\t(chamfer top_left)" if chamfered else ""
    return (
        "(kicad_pcb\n"
        "\t(version 20240108)\n"
        '\t(generator "test")\n'
        "\t(general (thickness 1.6))\n"
        '\t(paper "A4")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        "\t(setup (pad_to_mask_clearance 0))\n"
        '\t(net 0 "")\n'
        '\t(net 1 "N1")\n'
        '\t(net 2 "N2")\n'
        '\t(net 3 "N3")\n'
        '\t(footprint "FLAT" (layer "F.Cu") (at 100 50)\n'
        '\t\t(uuid "fp-a")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 1.2 0.6) (layers "F.Cu" "F.Paste" "F.Mask")'
        f"{chamfer}\n"
        '\t\t\t(uuid "pad-a1") (net 1 "N1"))\n'
        "\t)\n"
        '\t(footprint "TH" (layer "F.Cu") (at 110 50)\n'
        '\t\t(uuid "fp-b")\n'
        '\t\t(pad "2" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.6)\n'
        '\t\t\t(layers "*.Cu" "*.Mask") (uuid "pad-b2") (net 1 "N1"))\n'
        "\t)\n"
        '\t(footprint "TH" (layer "F.Cu") (at 110 52)\n'
        '\t\t(uuid "fp-c")\n'
        '\t\t(pad "3" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.6)\n'
        '\t\t\t(layers "*.Cu" "*.Mask") (uuid "pad-c3") (net 1 "N1"))\n'
        "\t)\n" + "".join(f"\t{seg}\n" for seg in segments) + ")\n"
    )


def _seg(sx: float, sy: float, ex: float, ey: float, net: int, uuid: str) -> str:
    return (
        f"(segment (start {sx:.4f} {sy:.4f}) (end {ex:.4f} {ey:.4f}) "
        f'(width 0.25) (layer "F.Cu") (net {net}) (uuid "{uuid}"))'
    )


AT_B2 = _seg(105.0, 50.775, 115.0, 50.775, 2, "s-n2")  # exposes B2 only
AT_C3 = _seg(105.0, 51.325, 115.0, 51.325, 2, "s-n2")  # exposes C3 only
CLEAR = _seg(105.0, 51.0, 115.0, 51.0, 2, "s-n2")  # clear of both
FAR_N3 = _seg(105.0, 53.2, 115.0, 53.2, 3, "s-n3")  # far from every opening

_B2 = "mask_to_copper@F.Mask:pad-b2"
_C3 = "mask_to_copper@F.Mask:pad-c3"


def _move_to(net_name: str, y: float):
    """A per-net rewrite that slides net ``net_name``'s track to ``y``."""

    def rewrite(segs):
        return [
            type(s)(**{**s.__dict__, "y1": y, "y2": y}) if s.net_name == net_name else s
            for s in segs
        ]

    return rewrite


def _screen_by_opening(board: str, tmp_path: Path, name: str) -> dict[str, int] | None:
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(board)
    return MaskExposureScreen(JLCPCB_CLEARANCE).count_modeled_by_opening(path, PCB.load(str(path)))[
        0
    ]


@pytest.fixture
def no_drc(monkeypatch):
    """Neutralise the DRC checks so the referee's counts isolate the mask screen."""

    import kicad_tools.validate as validate

    class _Res:
        errors: list = []

        def merge(self, other):
            return None

    class _Checker:
        def __init__(self, *a, **k):
            pass

        def check_clearances(self):
            return _Res()

        def check_dimensions(self):
            return _Res()

        def check_segment_zone_clearances(self):
            return _Res()

        def check_via_zone_clearances(self):
            return _Res()

    monkeypatch.setattr(validate, "DRCChecker", _Checker)


def _referee(board: str, screen: MaskExposureScreen | None) -> dict[str, int]:
    return _run_drc_error_count_by_category(
        board,
        manufacturer="jlcpcb",
        layers=2,
        copper_oz=1.0,
        mask_screen=screen,
    )


class TestRefereeKeysTheScreenByOpening:
    """The referee emits the cleanup pass's per-opening keys (issue #10883)."""

    def test_complete_snapshot_is_keyed_by_opening(self, no_drc):
        counts = _referee(_board(AT_C3), mask_exposure_screen_for_manufacturer("jlcpcb"))
        assert counts[_C3] == 1
        assert _B2 not in counts  # only openings with a finding appear
        assert counts["mask_to_copper"] == sum(
            n for k, n in counts.items() if k.startswith("mask_to_copper@")
        )
        assert counts["__total__"] == counts["mask_to_copper"]  # keys are a breakdown

    def test_swap_keeps_the_category_total_and_moves_the_key(self, no_drc):
        at_b2 = _referee(_board(AT_B2), mask_exposure_screen_for_manufacturer("jlcpcb"))
        at_c3 = _referee(_board(AT_C3), mask_exposure_screen_for_manufacturer("jlcpcb"))
        assert at_b2["mask_to_copper"] == at_c3["mask_to_copper"] == 1
        assert (_B2 in at_b2, _C3 in at_b2) == (True, False)
        assert (_B2 in at_c3, _C3 in at_c3) == (False, True)

    def test_count_by_opening_mirrors_the_strict_count(self, tmp_path: Path):
        """The keyed count carries ``count``'s whole-board contract: the same
        number on a complete snapshot, ``None`` (and the latch) on an
        incomplete one."""
        complete = tmp_path / "complete.kicad_pcb"
        complete.write_text(_board(AT_B2))
        pcb = PCB.load(str(complete))
        screen = MaskExposureScreen(JLCPCB_CLEARANCE)
        keyed = screen.count_by_opening(complete, pcb)
        assert keyed == {"F.Mask:pad-b2": 1}
        assert screen.status == "screened"

        incomplete = tmp_path / "incomplete.kicad_pcb"
        incomplete.write_text(_board(AT_B2, chamfered=True))
        screen = MaskExposureScreen(JLCPCB_CLEARANCE)
        assert screen.count_by_opening(incomplete, PCB.load(str(incomplete))) is None
        assert screen.status == "not_evaluated"
        # latched, exactly like ``count``: a later complete board is not counted
        assert screen.count_by_opening(complete, pcb) is None

    def test_count_itself_is_unchanged(self, tmp_path: Path):
        """#9748's strict whole-board latch keeps its own contract."""
        path = tmp_path / "chamfer.kicad_pcb"
        path.write_text(_board(AT_B2, chamfered=True))
        screen = MaskExposureScreen(JLCPCB_CLEARANCE)
        assert screen.count(path, PCB.load(str(path))) is None
        assert screen.status == "not_evaluated"

    def test_unmodelable_board_contributes_no_keys(self, no_drc):
        counts = _referee(
            _board(AT_B2, chamfered=True), mask_exposure_screen_for_manufacturer("jlcpcb")
        )
        assert not any(k.startswith("mask_to_copper") for k in counts)

    def test_without_a_screen_no_keys(self, no_drc):
        counts = _referee(_board(AT_B2), None)
        assert not any(k.startswith("mask_to_copper") for k in counts)


class TestGateRejectsATotalPreservingSwap:
    """``_pad_violations_grew`` -- the per-net no-worse check -- sees the keys."""

    def test_swap_is_growth_even_at_a_flat_total(self):
        before = {"__total__": 1, "mask_to_copper": 1, _B2: 1}
        after = {"__total__": 1, "mask_to_copper": 1, _C3: 1}
        assert _pad_violations_grew(before, after)

    def test_clearing_an_opening_is_not_growth(self):
        before = {"__total__": 1, "mask_to_copper": 1, _B2: 1}
        assert not _pad_violations_grew(before, {"__total__": 0})
        assert not _pad_violations_grew(before, {"__total__": 1, "mask_to_copper": 1, _B2: 1})

    def test_category_total_still_counts_on_its_own(self):
        """Counts the screen keyed only by category (no ``@`` keys) still gate."""
        assert _pad_violations_grew({"__total__": 0}, {"__total__": 1, "mask_to_copper": 1})

    def test_non_protected_categories_are_still_allowed_to_swap(self):
        before = {"__total__": 5, "clearance_segment_segment": 5}
        after = {"__total__": 5, "clearance_segment_segment": 4, "clearance_track_track": 1}
        assert not _pad_violations_grew(before, after)


class TestSwapThroughThePerNetPass:
    """The swap through :func:`optimize_pcb` itself, with a hand-written rewrite."""

    def _run(self, tmp_path: Path, board: str, rewrite, *, chamfered: bool = False):
        src, out = tmp_path / "in.kicad_pcb", tmp_path / "out.kicad_pcb"
        src.write_text(board)
        cfg = OptimizationConfig(drc_aware=True, drc_manufacturer="jlcpcb")
        stats = optimize_pcb(str(src), str(out), rewrite, cfg)
        return stats, out.read_text(), {row.net: row for row in stats.per_net}

    def test_swap_is_rolled_back_and_names_the_new_opening(self, tmp_path: Path, no_drc):
        """AC: the rewrite clears B2's exposure and creates C3's; the total is
        flat (1 -> 1) and the gate must still reject it."""
        stats, text, rows = self._run(tmp_path, _board(AT_B2), _move_to("N2", 51.325))
        assert stats.drc_mask_screen == "screened"
        assert stats.drc_errors_before == stats.drc_errors_after == 1
        assert stats.nets_rolled_back == 1
        assert not stats.drc_failsafe_reverted  # the greedy rollback caught it
        assert rows["N2"].rolled_back and rows["N2"].changed is False
        assert rows["N2"].new_violations == {_C3: 1}
        assert parse_segments(text)["N2"][0].y1 == 50.775  # the input restored
        assert _screen_by_opening(text, tmp_path, "out") == {"F.Mask:pad-b2": 1}

    def test_growth_is_reported_by_category_without_double_listing(self, tmp_path: Path, no_drc):
        """A rewrite that adds an exposure keeps #9748's report shape: the
        category names it once, not once more per opening."""
        stats, _text, rows = self._run(tmp_path, _board(CLEAR), _move_to("N2", 51.325))
        assert stats.nets_rolled_back == 1
        assert rows["N2"].new_violations == {"mask_to_copper": 1}

    def test_independent_clean_net_is_kept(self, tmp_path: Path, no_drc):
        """Only the swapping net is reverted; an unrelated clean edit survives."""

        def rewrite(segs):
            return _move_to("N3", 53.4)(_move_to("N2", 51.325)(segs))

        stats, text, rows = self._run(tmp_path, _board(AT_B2, FAR_N3), rewrite)
        assert stats.nets_rolled_back == 1
        assert rows["N2"].rolled_back
        assert not rows["N3"].rolled_back and rows["N3"].new_violations == {}
        final = parse_segments(text)
        assert final["N2"][0].y1 == 50.775  # restored
        assert final["N3"][0].y1 == 53.4  # kept

    def test_clearing_the_exposure_is_kept(self, tmp_path: Path, no_drc):
        """A rewrite that only clears the opening is an improvement, kept."""
        stats, text, rows = self._run(tmp_path, _board(AT_B2), _move_to("N2", 51.0))
        assert stats.nets_rolled_back == 0
        assert rows["N2"].new_violations == {}
        assert parse_segments(text)["N2"][0].y1 == 51.0
        assert stats.drc_errors_after == 0

    def test_unmodelable_board_keeps_pre_10935_behaviour(self, tmp_path: Path, no_drc):
        """Screen status ``not_evaluated``: no keys, nothing compared, the
        rewrite is judged by the DRC categories alone as before."""
        stats, text, rows = self._run(
            tmp_path, _board(AT_B2, chamfered=True), _move_to("N2", 51.325)
        )
        assert stats.drc_mask_screen == "not_evaluated"
        assert stats.nets_rolled_back == 0
        assert rows["N2"].new_violations == {}
        assert parse_segments(text)["N2"][0].y1 == 51.325


# --- end to end: the production optimizer -----------------------------------
#
# Net N1 owns through-hole pad B2 (110, 50) and untented vias V (110, 52), W
# (108.3, 52.9) and U (111, 55); W and U only block the shorter straight /
# single-bend paths so the detour is necessary.  Net N2 runs pad S (105, 52.5)
# -> up -> across at y = 50.94 -> down to pad E (115, 55).  With a board mask
# expansion of 0.15 mm the across-run sits in B2's mask band (0.065 mm from
# the opening) while 0.215 mm from its copper; ``pull_tight`` slides it down
# until the 0.2 mm copper clearance from V stops it (y = 51.375), which is
# 0.05 mm from V's opening -- a new exposure at an opening that was clean.
_PRODUCTION_BOARD = """(kicad_pcb (version 20241229) (generator "pcbnew")
(general (thickness 1.6)) (paper "A4")
(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
(setup (pad_to_mask_clearance 0.15))
(net 0 "") (net 1 "N1") (net 2 "N2")
(footprint "TH" (layer "F.Cu") (at 110 50) (uuid "10000000-0000-4000-8000-000000000001")
	(pad "1" thru_hole circle (uuid "10000000-0000-4000-8000-000000000002") (at 0 0) (size 1.2 1.2) (drill 0.6) (layers "*.Cu" "*.Mask") (net 1 "N1")))
(via (at 110 52) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (tenting (front no) (back no)) (net 1) (uuid "10000000-0000-4000-8000-000000000003"))
(via (at 108.3 52.9) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (tenting (front no) (back no)) (net 1) (uuid "10000000-0000-4000-8000-000000000004"))
(via (at 111 55) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (tenting (front no) (back no)) (net 1) (uuid "10000000-0000-4000-8000-000000000005"))
(footprint "S" (layer "F.Cu") (at 105 52.5) (uuid "10000000-0000-4000-8000-000000000006")
	(pad "1" smd rect (uuid "10000000-0000-4000-8000-000000000007") (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 2 "N2")))
(footprint "E" (layer "F.Cu") (at 115 55) (uuid "10000000-0000-4000-8000-000000000008")
	(pad "1" smd rect (uuid "10000000-0000-4000-8000-000000000009") (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 2 "N2")))
(segment (start 105 52.5) (end 105 50.94) (width 0.25) (layer "F.Cu") (net 2) (uuid "10000000-0000-4000-8000-000000000010"))
(segment (start 105 50.94) (end 115 50.94) (width 0.25) (layer "F.Cu") (net 2) (uuid "10000000-0000-4000-8000-000000000011"))
(segment (start 115 50.94) (end 115 55) (width 0.25) (layer "F.Cu") (net 2) (uuid "10000000-0000-4000-8000-000000000012"))
(gr_rect (start 100 45) (end 120 60) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
)
"""
_UUID = "10000000-0000-4000-8000-{:012d}"  # the fixture's ids, by order of appearance
_ACROSS_RUN = f"F.Mask:{_UUID.format(2)}"  # pad-b2
_VIA_V = f"F.Mask:{_UUID.format(3)}"  # via-v
#: Openings exposed on the input besides the swapped ones: with a positive
#: mask expansion the screen also counts N2's two own-pad entries; they do
#: not move, so they cancel in every comparison.
_CONSTANT = {f"F.Mask:{_UUID.format(7)}": 1, f"F.Mask:{_UUID.format(9)}": 1}  # pad-s, pad-e


@pytest.fixture
def no_kicad_cli(monkeypatch):
    """The kicad-cli seams (clearance cross-check, refill, output verifiers)
    are independent of the in-process referee; keep the run hermetic."""
    from kicad_tools.cli import optimize_cmd

    monkeypatch.setattr(
        optimize_cmd,
        "_kicad_cli_clearance_errors",
        lambda *a, **kw: {"available": False, "clearance_errors": None, "reason": "test"},
    )
    monkeypatch.setattr(optimize_cmd, "_refill_written_board", lambda *a, **kw: (True, None))
    monkeypatch.setattr(optimize_cmd, "_make_opens_verifier", lambda rules: lambda text: None)
    monkeypatch.setattr(optimize_cmd, "_make_drc_verifier", lambda rules: lambda text: None)


def _run_cli(board: Path, out: Path, *extra: str) -> dict:
    from kicad_tools.cli.optimize_cmd import main

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(
            [
                str(board),
                "-o",
                str(out),
                "--allow-default-rules",
                "--format",
                "json",
                *extra,
            ]
        )
    raw = buf.getvalue()
    assert code == 0, raw
    return json.loads(raw[raw.index("{") :])


def _across_run_y(board: Path) -> float:
    """y of N2's horizontal run (the only segment longer than 1 mm), in the
    file's own coordinates."""
    (across,) = [s for s in parse_segments(board.read_text())["N2"] if abs(s.x2 - s.x1) > 1.0]
    return across.y1


class TestProductionOptimizerSwap:
    """The same swap made by ``kct optimize-traces --drc-aware --mfr jlcpcb``
    itself, under default flags.

    The configuration matters: only there does the pad-zone guard carry the
    policy band (#9748), which vetoes the 45-degree pass's chamfer -- it
    re-creates the run inside B2's band -- and so leaves the rectilinear run
    for ``pull_tight`` to slide.  Without ``--drc-aware`` the chamfer is kept
    and the run stays in B2's band: the input exposure persists, no swap.
    """

    def test_control_without_the_mask_screen_the_production_optimizer_makes_the_swap(
        self, tmp_path: Path, no_kicad_cli, monkeypatch
    ):
        """The referee's screen removed, nothing stops the rewrite: the saved
        board exposes V while B2 is cleared.  This is the fixture's live
        control -- the gate under test is what stands between the two."""
        from kicad_tools.router.optimizer import mask_screen as screen_mod

        monkeypatch.setattr(screen_mod, "mask_exposure_screen_for_manufacturer", lambda mfr: None)
        board, out = tmp_path / "in.kicad_pcb", tmp_path / "out.kicad_pcb"
        board.write_text(_PRODUCTION_BOARD)
        assert _screen_by_opening(board.read_text(), tmp_path, "in") == {
            _ACROSS_RUN: 1,
            **_CONSTANT,
        }
        result = _run_cli(board, out, "--drc-aware", "--mfr", "jlcpcb")
        assert result["stats"]["drc_mask_screen"] == "off"
        assert result["stats"]["nets_rolled_back"] == 0
        assert _across_run_y(out) == pytest.approx(51.375, abs=1e-3)
        assert _screen_by_opening(out.read_text(), tmp_path, "out") == {_VIA_V: 1, **_CONSTANT}

    def test_drc_aware_rolls_the_swapping_net_back(self, tmp_path: Path, no_kicad_cli):
        board, out = tmp_path / "in.kicad_pcb", tmp_path / "out.kicad_pcb"
        board.write_text(_PRODUCTION_BOARD)
        result = _run_cli(board, out, "--drc-aware", "--mfr", "jlcpcb")
        stats = result["stats"]
        assert stats["drc_mask_screen"] == "screened"
        assert stats["drc_errors_before"] == stats["drc_errors_after"] == 3
        assert stats["nets_rolled_back"] == 1 and not stats["drc_failsafe_reverted"]
        (n2,) = [n for n in stats["per_net"] if n["net"] == "N2"]
        assert n2["rolled_back"] and n2["new_violations"] == {f"mask_to_copper@{_VIA_V}": 1}
        assert _across_run_y(out) == pytest.approx(50.94)  # the input restored
        assert _screen_by_opening(out.read_text(), tmp_path, "out") == {
            _ACROSS_RUN: 1,
            **_CONSTANT,
        }
