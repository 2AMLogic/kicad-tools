"""Net-level ampacity findings reconciled with declared current paths (Issue #11194).

One ``kct check`` run applies two assumptions to the same copper:
``AmpacityRule`` judges every segment of a net at the net-class
``target_ampacity`` scalar, while ``PathAmpacityRule`` judges each declared
current path at its own declared current. Before this issue a net-level
error on a narrow sense leg carried only the net name, so a reader could
not join it to the branch-level screening that had passed the same segment.

The fixture mirrors the reporting board: a 15 A ``/FUSED_LINE`` net with a
9.00 mm common feed, a genuinely narrow 3.00 mm outlet leg (both rules
must fail it) and a 1.50 mm sense leg that only the 1.32 A ``FUSED_FEED``
path traverses (only the net-level rule flags it). Checked at 2 oz outer
copper, the IPC-2221 floors are 6.293 mm for 15 A and 0.220 mm for 1.32 A
(``width_for_current``), and JLCPCB's -20 % finished-width tolerance takes
the 1.50 mm leg to 1.200 mm -- still far above its own floor.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

from kicad_tools.physics.ampacity import width_for_current
from kicad_tools.validate.rules.ampacity import AmpacityRule

NET = "/FUSED_LINE"
NET_TARGET_A = 15.0
FEED_CURRENT_A = 1.32
OUTLET_CURRENT_A = 15.0

REQUIRED_15A_2OZ_MM = width_for_current(15.0, copper_weight_oz=2.0, layer="external")
REQUIRED_FEED_MM = width_for_current(FEED_CURRENT_A, copper_weight_oz=2.0, layer="external")

UUID_FEED = "00000000-0000-0000-0000-000000000001"
UUID_OUTLET = "00000000-0000-0000-0000-000000000002"
UUID_SENSE = "00000000-0000-0000-0000-000000000003"
UUID_OUTLET_FAR = "00000000-0000-0000-0000-000000000004"
UUID_BAR_TOP = "00000000-0000-0000-0000-000000000005"
UUID_BAR_BOTTOM = "00000000-0000-0000-0000-000000000006"

_HEAD = """(kicad_pcb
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
  (net 1 "/FUSED_LINE")
  (gr_rect (start 0 0) (end 200 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
  )
  (footprint "TH:Pad" (layer "F.Cu") (at 20 50)
    (fp_text reference "J1" (at 0 -3) (layer "F.SilkS"))
    (pad "3" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")
      (net 1 "/FUSED_LINE"))
  )
  (footprint "TH:Pad" (layer "F.Cu") (at 120 50)
    (fp_text reference "J2" (at 0 -3) (layer "F.SilkS"))
    (pad "3" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")
      (net 1 "/FUSED_LINE"))
  )
  (footprint "TH:Pad" (layer "F.Cu") (at 60 80)
    (fp_text reference "R6" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")
      (net 1 "/FUSED_LINE"))
  )
"""


def _segment(uuid: str, start: str, end: str, width: float, layer: str = "F.Cu") -> str:
    return (
        f'  (segment (start {start}) (end {end}) (width {width}) (layer "{layer}") (net 1)\n'
        f'    (uuid "{uuid}")\n'
        "  )\n"
    )


def _board(*, outlet_legs: int = 1) -> str:
    """The reporting board; ``outlet_legs=2`` splits the outlet leg at (90, 50)."""
    tracks = [
        _segment(UUID_FEED, "20 50", "60 50", 9.0),
        _segment(UUID_SENSE, "60 50", "60 80", 1.5),
    ]
    if outlet_legs == 1:
        tracks.append(_segment(UUID_OUTLET, "60 50", "120 50", 3.0))
    else:
        tracks.extend(
            [
                _segment(UUID_OUTLET, "60 50", "90 50", 3.0),
                _segment(UUID_OUTLET_FAR, "90 50", "120 50", 3.0),
            ]
        )
    return _HEAD + "".join(tracks) + ")\n"


def _doubled_board() -> str:
    """J1.3 -> J2.3 doubled on F.Cu and B.Cu: a parallel group, no sense leg."""
    tracks = [
        _segment(UUID_BAR_TOP, "20 50", "120 50", 4.0, "F.Cu"),
        _segment(UUID_BAR_BOTTOM, "20 50", "120 50", 4.0, "B.Cu"),
    ]
    return _HEAD + "".join(tracks) + ")\n"


def _outlet_spec(sink: dict | None = None) -> dict:
    return {
        "name": "OUTLET",
        "net": NET,
        "source": {"ref": "J1", "pad": "3"},
        "sink": sink or {"ref": "J2", "pad": "3"},
        "continuous_a": OUTLET_CURRENT_A,
        "reinforcement_eligible": True,
    }


def _feed_spec(name: str = "FUSED_FEED") -> dict:
    return {
        "name": name,
        "net": NET,
        "source": {"ref": "J1", "pad": "3"},
        "sink": {"ref": "R6", "pad": "1"},
        "continuous_a": FEED_CURRENT_A,
    }


def _run_check(
    tmp_path: Path,
    board: str,
    *,
    paths: list[dict] | None,
    cases: list[dict] | None = None,
    only: str = "ampacity,path_ampacity",
) -> tuple[int, dict]:
    """``kct check --format json`` at 2 oz on ``board``; the parsed report."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(board)
    ncm = tmp_path / "ncm.json"
    ncm.write_text(json.dumps({"FUSED_LINE": {"name": "FUSED_LINE", "target_ampacity": 15.0}}))
    argv = [
        str(pcb),
        "--mfr",
        "jlcpcb",
        "--copper",
        "2",
        "--net-class-map",
        str(ncm),
        "--only",
        only,
        "--allow-incomplete",
    ]
    if paths is not None:
        sidecar = tmp_path / "current_paths.json"
        payload: dict = {"paths": paths}
        if cases is not None:
            payload["cases"] = cases
        sidecar.write_text(json.dumps(payload))
        argv += ["--current-paths", str(sidecar)]
    report = tmp_path / "report.json"
    argv += ["--format", "json", "--output", str(report)]
    rc = _main(argv)
    return rc, json.loads(report.read_text())


def _text_report(tmp_path: Path, board: str, *, paths: list[dict] | None) -> str:
    """The default table output of the same check."""
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(board)
    ncm = tmp_path / "ncm.json"
    ncm.write_text(json.dumps({"FUSED_LINE": {"name": "FUSED_LINE", "target_ampacity": 15.0}}))
    argv = [
        str(pcb),
        "--mfr",
        "jlcpcb",
        "--copper",
        "2",
        "--net-class-map",
        str(ncm),
        "--only",
        "ampacity,path_ampacity",
        "--allow-incomplete",
    ]
    if paths is not None:
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(json.dumps({"paths": paths}))
        argv += ["--current-paths", str(sidecar)]
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        _main(argv)
    return buffer.getvalue()


def _main(argv: list[str]) -> int:
    from kicad_tools.cli.check_cmd import main

    return main(argv)


def _ampacity(report: dict) -> list[dict]:
    return [v for v in report["violations"] if v.get("rule_id") == "ampacity"]


def _by_uuid(report: dict) -> dict[str, dict]:
    return {v["segment_uuid"]: v for v in _ampacity(report)}


def _groups(report: dict) -> list[dict]:
    return report["ampacity_reconciliation"]["groups"]


class TestSegmentIdentity:
    def test_rule_alone_sets_segment_uuid(self, tmp_path: Path) -> None:
        """``AmpacityRule`` stays pure: it names the copper, nothing else."""
        from kicad_tools.manufacturers import DesignRules
        from kicad_tools.schema.pcb import PCB

        pcb_file = tmp_path / "board.kicad_pcb"
        pcb_file.write_text(_board())
        pcb = PCB.load(str(pcb_file))
        rule = AmpacityRule(specs={NET: NET_TARGET_A})
        results = rule.check(
            pcb,
            DesignRules(
                min_trace_width_mm=0.127,
                min_clearance_mm=0.127,
                min_via_drill_mm=0.2,
                min_via_diameter_mm=0.45,
                min_annular_ring_mm=0.13,
                outer_copper_oz=2.0,
                inner_copper_oz=2.0,
            ),
        )
        by_uuid = {v.segment_uuid: v for v in results.errors}
        assert set(by_uuid) == {UUID_OUTLET, UUID_SENSE}
        for v in by_uuid.values():
            assert v.items == (NET,)
            assert v.path_coverage is None
            assert v.current_paths == ()

    def test_json_entries_carry_uuid_and_memberships(self, tmp_path: Path) -> None:
        """Every net-level entry names its segment and the paths covering it."""
        _, report = _run_check(tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()])
        by_uuid = _by_uuid(report)
        assert set(by_uuid) == {UUID_OUTLET, UUID_SENSE}
        assert by_uuid[UUID_OUTLET]["current_paths"] == ["OUTLET"]
        assert by_uuid[UUID_SENSE]["current_paths"] == ["FUSED_FEED"]
        assert by_uuid[UUID_OUTLET]["operating_cases"] == []
        assert by_uuid[UUID_SENSE]["operating_cases"] == []


class TestBothVerdictsOnOneSegment:
    def test_branch_only_segment_shows_both_verdicts(self, tmp_path: Path) -> None:
        """The 1.50 mm sense leg: net-level error, branch-level pass, both shown."""
        rc, report = _run_check(tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()])
        sense = _by_uuid(report)[UUID_SENSE]

        # Net-level verdict: unchanged, an error at the 15 A scalar.
        assert rc == 2
        assert sense["severity"] == "error"
        assert sense["status"] == "error"
        assert sense["waived"] is False
        assert sense["required_value"] == pytest.approx(REQUIRED_15A_2OZ_MM, abs=1e-6)

        # Branch-level verdict: attached, at the declared 1.32 A.
        assert sense["path_coverage"] == "branch_constrained"
        assert sense["coverage_reasons"] == []
        (verdict,) = sense["branch_verdicts"]
        assert verdict["path"] == "FUSED_FEED"
        assert verdict["source"] == "J1.3"
        assert verdict["sink"] == "R6.1"
        assert verdict["current_a"] == pytest.approx(FEED_CURRENT_A)
        assert verdict["basis"] == "1.32A continuous"
        assert verdict["status"] == "pass"
        assert verdict["required_width_mm"] == pytest.approx(REQUIRED_FEED_MM, abs=1e-6)
        assert verdict["artwork_width_mm"] == pytest.approx(1.5)
        assert verdict["derated_width_mm"] == pytest.approx(1.2)

    def test_narrow_trunk_segment_is_not_branch_constrained(self, tmp_path: Path) -> None:
        """The 3.00 mm outlet leg carries the full current: a real defect, kept."""
        rc, report = _run_check(tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()])
        outlet = _by_uuid(report)[UUID_OUTLET]

        assert rc == 2
        assert outlet["severity"] == "error"
        assert outlet["waived"] is False
        assert outlet["path_coverage"] == "coverage_ambiguous"
        assert outlet["coverage_reasons"] == ["trunk_current"]
        (verdict,) = outlet["branch_verdicts"]
        assert verdict["path"] == "OUTLET"
        assert verdict["status"] == "nominal_shortfall"
        assert verdict["required_width_mm"] == pytest.approx(REQUIRED_15A_2OZ_MM, abs=1e-6)

    def test_report_states_both_assumptions(self, tmp_path: Path) -> None:
        """JSON and text both say what each rule assumed."""
        _, report = _run_check(tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()])
        rec = report["ampacity_reconciliation"]
        net_level = rec["net_level_assumption"]
        branch_level = rec["branch_level_assumption"]
        assert "every segment of the net" in net_level
        assert "target_ampacity" in net_level
        assert "continuous" in net_level
        assert "declared current" in branch_level
        assert "source and sink pads" in branch_level
        assert "pulsed" in branch_level

        out = _text_report(tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()])
        assert "NET-LEVEL vs BRANCH AMPACITY" in out
        assert "ampacity (net level): the net-class target_ampacity scalar" in out
        assert "path_ampacity (branch level): each declared current path" in out
        assert (
            "branch-constrained by path 'FUSED_FEED' (J1.3 -> R6.1): pass at 1.32A continuous"
            in out
        )
        assert "coverage ambiguous (a covering path carries the net's full current)" in out

    def test_declaring_the_branch_waives_nothing(self, tmp_path: Path) -> None:
        """Naming the branch spec explains the finding; the count is unchanged."""
        rc_plain, plain = _run_check(tmp_path / "plain", _board(), paths=None)
        rc_declared, declared = _run_check(
            tmp_path / "declared", _board(), paths=[_outlet_spec(), _feed_spec()]
        )
        assert rc_plain == rc_declared == 2
        assert len(_ampacity(plain)) == len(_ampacity(declared)) == 2
        assert {v["severity"] for v in _ampacity(declared)} == {"error"}
        # No new waiver or setting: the branch-level rule reports as before.
        path_errors = [v for v in declared["violations"] if v["rule_id"] == "path_ampacity"]
        assert len(path_errors) == 1
        assert path_errors[0]["items"] == ["OUTLET", NET]


class TestAmbiguousCoverage:
    def test_operating_case_keeps_coverage_ambiguous(self, tmp_path: Path) -> None:
        """A case judges the leg at its own combined current: not one declaration."""
        cases = [
            {
                "name": "FUSED_RUN",
                "contributions": [
                    {"path": "OUTLET", "current_a": OUTLET_CURRENT_A},
                    {"path": "FUSED_FEED", "current_a": FEED_CURRENT_A},
                ],
            }
        ]
        _, report = _run_check(
            tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()], cases=cases
        )
        sense = _by_uuid(report)[UUID_SENSE]
        assert sense["path_coverage"] == "coverage_ambiguous"
        assert sense["coverage_reasons"] == ["operating_case"]
        assert sense["operating_cases"] == ["FUSED_RUN"]
        assert sense["severity"] == "error"

    def test_paths_sharing_copper_without_a_case_are_ambiguous(self, tmp_path: Path) -> None:
        """Two declarations over one leg: whether their currents add is not said."""
        _, report = _run_check(
            tmp_path, _board(), paths=[_outlet_spec(), _feed_spec(), _feed_spec("SENSE_TAP")]
        )
        sense = _by_uuid(report)[UUID_SENSE]
        assert sense["path_coverage"] == "coverage_ambiguous"
        assert sense["coverage_reasons"] == ["shared_paths"]
        assert sense["current_paths"] == ["FUSED_FEED", "SENSE_TAP"]

    def test_parallel_member_is_ambiguous(self, tmp_path: Path) -> None:
        """A group member is judged on the summed section, not its own width."""
        doubled = {
            "name": "DOUBLED",
            "net": NET,
            "source": {"ref": "J1", "pad": "3"},
            "sink": {"ref": "J2", "pad": "3"},
            "continuous_a": 8.0,
        }
        _, report = _run_check(tmp_path, _doubled_board(), paths=[doubled])
        by_uuid = _by_uuid(report)
        assert set(by_uuid) == {UUID_BAR_TOP, UUID_BAR_BOTTOM}
        for v in by_uuid.values():
            assert v["path_coverage"] == "coverage_ambiguous"
            assert v["coverage_reasons"] == ["parallel_member"]
            assert v["current_paths"] == ["DOUBLED"]
            assert v["severity"] == "error"

    def test_uncovered_segment_is_ambiguous(self, tmp_path: Path) -> None:
        """No declared path traverses the leg: unknown, never branch-constrained."""
        _, report = _run_check(tmp_path, _board(), paths=[_outlet_spec()])
        sense = _by_uuid(report)[UUID_SENSE]
        assert sense["path_coverage"] == "coverage_ambiguous"
        assert sense["coverage_reasons"] == ["uncovered"]
        assert sense["current_paths"] == []
        assert sense["branch_verdicts"] == []

    def test_unresolved_declaration_leaves_its_copper_ambiguous(self, tmp_path: Path) -> None:
        """A trunk declared to a pad that is not on the board resolves nothing."""
        _, report = _run_check(
            tmp_path,
            _board(),
            paths=[_outlet_spec(sink={"ref": "J9", "pad": "3"}), _feed_spec()],
        )
        by_uuid = _by_uuid(report)
        outlet = by_uuid[UUID_OUTLET]
        assert outlet["path_coverage"] == "coverage_ambiguous"
        assert outlet["coverage_reasons"] == ["uncovered"]
        assert outlet["current_paths"] == []
        # The sense leg's own coverage is resolved by the feed path alone.
        assert by_uuid[UUID_SENSE]["path_coverage"] == "branch_constrained"
        # The rule's own fail-closed error names the dead declaration; the
        # leg's uncovered copper is its warning, not a second error.
        path_errors = [
            v
            for v in report["violations"]
            if v["rule_id"] == "path_ampacity" and v["severity"] == "error"
        ]
        assert len(path_errors) == 1
        assert "unresolved" in path_errors[0]["message"]


class TestGrouping:
    def test_split_trunk_keeps_the_group_set(self, tmp_path: Path) -> None:
        """Splitting the outlet leg at a junction adds a row, not a finding group."""

        def group_keys(report: dict) -> set[tuple]:
            return {
                (
                    g["net"],
                    g["layer"],
                    g["width_mm"],
                    round(g["required_mm"], 6),
                    tuple(g["current_paths"]),
                    g["path_coverage"],
                    tuple(g["coverage_reasons"]),
                )
                for g in _groups(report)
            }

        rc_whole, whole = _run_check(
            tmp_path / "whole", _board(outlet_legs=1), paths=[_outlet_spec(), _feed_spec()]
        )
        rc_split, split = _run_check(
            tmp_path / "split", _board(outlet_legs=2), paths=[_outlet_spec(), _feed_spec()]
        )

        # The raw count moves; the set of distinct findings does not.
        assert rc_whole == rc_split == 2
        assert len(_ampacity(whole)) == 2
        assert len(_ampacity(split)) == 3
        assert group_keys(whole) == group_keys(split)
        assert len(group_keys(split)) == 2

        outlet = next(g for g in _groups(split) if g["current_paths"] == ["OUTLET"])
        assert outlet["count"] == 2
        assert outlet["segment_uuids"] == [UUID_OUTLET, UUID_OUTLET_FAR]
        assert next(g for g in _groups(whole) if g["current_paths"] == ["OUTLET"])["count"] == 1

    def test_text_groups_same_width_segments(self, tmp_path: Path) -> None:
        out = _text_report(tmp_path, _board(outlet_legs=2), paths=[_outlet_spec(), _feed_spec()])
        assert "2 segments (one group: same net, layer, width and coverage)" in out
        assert out.count("Coverage: coverage ambiguous") == 2
        assert out.count("Coverage: branch-constrained") == 1


class TestNoDeclaredPath:
    def test_without_sidecar_nothing_is_reconciled(self, tmp_path: Path) -> None:
        """No declared path: the finding names its copper and stands alone."""
        rc, report = _run_check(tmp_path, _board(), paths=None)
        assert rc == 2
        assert len(_ampacity(report)) == 2
        for v in _ampacity(report):
            assert v["segment_uuid"] in {UUID_OUTLET, UUID_SENSE}
            assert v["path_coverage"] == "none_declared"
            assert v["current_paths"] == []
            assert v["operating_cases"] == []
            assert v["branch_verdicts"] == []
            assert v["severity"] == "error"
        assert "ampacity_reconciliation" not in report
        assert "NET-LEVEL vs BRANCH AMPACITY" not in _text_report(tmp_path, _board(), paths=None)

    def test_only_ampacity_does_not_claim_a_reconciliation(self, tmp_path: Path) -> None:
        """With the branch rule deselected there is no branch verdict to cite."""
        _, report = _run_check(
            tmp_path, _board(), paths=[_outlet_spec(), _feed_spec()], only="ampacity"
        )
        assert len(_ampacity(report)) == 2
        for v in _ampacity(report):
            assert "segment_uuid" in v
            assert "path_coverage" not in v
            assert "current_paths" not in v
        assert "ampacity_reconciliation" not in report


@pytest.mark.parametrize("width, fails", [(0.20, True), (0.32, False)])
def test_branch_verdict_includes_series_pulse_screen(tmp_path: Path, width: float, fails: bool):
    path = {
        **_feed_spec(),
        "continuous_a": 0.2,
        "pulsed_a": 10,
        "pulse_duration_s": 0.15,
        "duty_cycle": 0.01,
    }
    sense = _board().replace("(width 1.5)", f"(width {width})")
    # The same copper also carries this unrelated low-current continuous load.
    other = {**_feed_spec("SENSE"), "continuous_a": 0.001}
    _, report = _run_check(tmp_path, sense, paths=[path, other])
    rows = _by_uuid(report)[UUID_SENSE]["branch_verdicts"]
    pulse, steady = rows
    assert steady["status"] == "pass" and "pulse_case" not in steady
    assert pulse["status"] == ("pulse_fusing_failure" if fails else "pass")
    group = next(g for g in _groups(report) if UUID_SENSE in g["segment_uuids"])
    assert group["branch_verdicts"] == rows
    if fails:
        (finding,) = [v for v in report["violations"] if "would fuse" in v["message"]]
        assert pulse["width_status"] == "pass"
        assert pulse["pulse_case"] == "whole_pulse"
        assert pulse["pulse_a"] == finding["actual_value"] == 10
        assert pulse["duration_s"] == 0.15
        assert pulse["fusing_limit_a"] == finding["required_value"]
        assert pulse["pulse_location"] == finding["location"]
        assert "8.35A" in _text_report(tmp_path, sense, paths=[path, other])
    else:
        assert "pulse_case" not in pulse


def test_branch_verdict_pulse_is_specific_to_the_parallel_member(tmp_path: Path):
    board = _doubled_board().replace('(width 4.0) (layer "F.Cu")', '(width 0.20) (layer "F.Cu")')
    spec = {
        **_outlet_spec(),
        "continuous_a": 0.2,
        "pulsed_a": 10,
        "pulse_duration_s": 0.15,
        "duty_cycle": 0.01,
    }
    _, report = _run_check(tmp_path, board, paths=[spec])
    (top,) = _by_uuid(report)[UUID_BAR_TOP]["branch_verdicts"]
    (bottom,) = _by_uuid(report)[UUID_BAR_BOTTOM]["branch_verdicts"]
    assert top["pulse_layer"] == "F.Cu"
    assert top["pulse_finished_width_mm"] == pytest.approx(0.160)
    assert top["pulse_case"] == "conservative_single_remaining_layer"
    assert top["status"] == "pulse_fusing_failure" and top["width_status"] == "pass"
    assert bottom["status"] == "pass" and "pulse_case" not in bottom
