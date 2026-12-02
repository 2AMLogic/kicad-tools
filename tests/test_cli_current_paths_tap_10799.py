"""A low-current tap on a verified doubled power rail (Issue #10799).

A routed node carries coincident 5.5 mm F.Cu/B.Cu rails between two plated
terminals, and a 0.4 mm front-only voltage probe leaves the middle of the top
rail. The 30 A force declaration resolves the rails as one parallel group, but
a 1 mA probe declaration used to come out ``ambiguous``: the probe can reach its
takeoff by 40 mm of front copper or by 160 mm using both layers, and no single
route says how the milliamp divides.

A path may now declare ``"branch_check": "conservative"``. The resolver finds
the takeoff and proves the tap arm by arm: every rail arm from the source to
the takeoff and the unique spur beyond it are each judged **alone** at the full
declared current. This module exercises the issue's four board variants, the
undersized-arm and undersized-spur findings, and the force path's independence
through the public CLI (``kct pcb current-paths-audit`` and ``kct check``) on
temporary boards.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from kicad_tools.physics.ampacity import via_barrel_current_capacity, width_for_current
from kicad_tools.router.current_paths import CurrentPathSpec, PathEndpoint

RAIL_WIDTH_MM = 5.5
PROBE_WIDTH_MM = 0.4
# The summed rails would carry this; one rail alone would not (1 oz external:
# 12 A needs ~9.25 mm, each arm is 5.5 mm, both are 11 mm).
SUMMED_ONLY_CURRENT_A = 12.0

_BOARD_TEMPLATE = """(kicad_pcb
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
  (net 1 "NET1")
  (gr_rect (start 0 0) (end 200 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
  )
  (footprint "TH:Pad"
    (layer "F.Cu")
    (at 20 50)
    (fp_text reference "J1" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "NET1"))
  )
  (footprint "TH:Pad"
    (layer "F.Cu")
    (at 120 50)
    (fp_text reference "J2" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "NET1"))
  )
  (footprint "TH:Pad"
    (layer "F.Cu")
    (at 60 70)
    (fp_text reference "U3" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "NET1"))
  )
{copper}
)
"""


def _board(
    *,
    back: str = "none",
    spur_width: float = PROBE_WIDTH_MM,
    back_width: float = RAIL_WIDTH_MM,
    spur_gap_mm: float = 0.0,
    feeds: int = 1,
    bent_spur: bool = False,
    via_at: tuple[int, int] | None = None,
    joint_pads: tuple[float, ...] = (),
    tail_width: float = RAIL_WIDTH_MM,
    single_front: bool = False,
) -> str:
    """The issue's node: J1.1 and J2.1 plated terminals 100 mm apart on y = 50,
    a front rail with a vertex at (60, 50), and a spur from that vertex to U3.1.

    ``back`` picks the rear rail: ``"none"`` (front rail only), ``"coincident"``
    (straight back rail) or ``"detour"`` (back rail stepping 4 mm sideways).
    ``feeds`` > 1 replaces the single spur with that many charge-gauge feeds
    from the rail (every 10 mm from x = 60) joined by a bus along y = 70 into
    the gauge node U3.1 -- several routes to the sink, no unique spur.
    """
    rail_end = (90, 50) if via_at == (90, 50) or 90 in joint_pads else (120, 50)
    segments: list[tuple[tuple[float, float], tuple[float, float], float, str]] = [
        ((20, 50), (60, 50), RAIL_WIDTH_MM, "F.Cu"),
        ((60, 50), rail_end, RAIL_WIDTH_MM, "F.Cu"),
    ]
    if single_front:
        segments = [((20, 50), (120, 50), RAIL_WIDTH_MM, "F.Cu")]
    if back == "coincident" and 60 in joint_pads:
        segments += [
            ((20, 50), (60, 50), back_width, "B.Cu"),
            ((60, 50), rail_end, back_width, "B.Cu"),
        ]
    elif back == "coincident":
        segments.append(((20, 50), rail_end, back_width, "B.Cu"))
    elif back == "detour":
        y = 54
        segments += [
            ((20, 50), (20, y), back_width, "B.Cu"),
            ((20, y), (120, y), back_width, "B.Cu"),
            ((120, y), (120, 50), back_width, "B.Cu"),
        ]
    if feeds > 1:
        xs = [60 + 10 * i for i in range(feeds)]
        segments += [((x, 50), (x, 70), spur_width, "F.Cu") for x in xs]
        segments.append(((xs[0], 70), (xs[-1], 70), spur_width, "F.Cu"))
    elif bent_spur:
        segments.append(((60, 50), (65, 60), spur_width, "F.Cu"))
        layer = "B.Cu" if via_at == (65, 60) else "F.Cu"
        segments.append(((65, 60), (60, 70), PROBE_WIDTH_MM, layer))
    elif spur_gap_mm:
        segments.append(((60, 50), (60, 60), spur_width, "F.Cu"))
        segments.append(((60, 60 + spur_gap_mm), (60, 70), spur_width, "F.Cu"))
    else:
        segments.append(((60, 50), (60, 70), spur_width, "F.Cu"))
    if rail_end == (90, 50):
        segments.append((rail_end, (120, 50), tail_width, "F.Cu"))
        if back == "coincident":
            segments.append((rail_end, (120, 50), tail_width, "B.Cu"))
    copper = "\n".join(
        f'  (segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width {width}) (layer "{layer}") (net 1)\n'
        f'    (uuid "00000000-0000-0000-0000-{index:012d}"))'
        for index, (start, end, width, layer) in enumerate(segments, start=1)
    )
    if via_at is not None:
        x, y = via_at
        copper += f'\n  (via (at {x} {y}) (size 0.6) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))'
    pads = "".join(
        f'  (footprint "TH:Pad" (layer "F.Cu") (at {x} 50) '
        f'(fp_text reference "JP{int(x)}" (at 0 -3) (layer "F.SilkS")) '
        f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") '
        f'(net 1 "NET1")))\n'
        for x in joint_pads
    )
    return _BOARD_TEMPLATE.format(copper=pads + copper)


def _write_board(path: Path, **variant) -> Path:
    path.write_text(_board(**variant))
    return path


def _force_spec(**overrides) -> dict:
    spec = {
        "name": "BANK_FORCE",
        "net": "NET1",
        "source": {"ref": "J1", "pad": "1"},
        "sink": {"ref": "J2", "pad": "1"},
        "continuous_a": 30.0,
        "reinforcement_eligible": True,
        "notes": "30A force path",
    }
    spec.update(overrides)
    return spec


def _probe_spec(**overrides) -> dict:
    spec = {
        "name": "BANK_PROBE",
        "net": "NET1",
        "source": {"ref": "J1", "pad": "1"},
        "sink": {"ref": "U3", "pad": "1"},
        "continuous_a": 0.001,
        "reinforcement_eligible": False,
        "branch_check": "conservative",
        "notes": "1 mA voltage probe",
    }
    spec.update(overrides)
    return spec


def _write_sidecar(path: Path, *paths: dict) -> Path:
    path.write_text(json.dumps({"paths": list(paths)}, indent=2))
    return path


def _run_audit(pcb: Path, sidecar: Path, *, fmt: str = "json") -> dict | str:
    """``kct pcb current-paths-audit`` on the board; parsed JSON or raw text."""
    import contextlib
    import io

    from kicad_tools.cli.commands.pcb import run_pcb_command

    args = argparse.Namespace(
        pcb_command="current-paths-audit",
        pcb=str(pcb),
        current_paths=str(sidecar),
        format=fmt,
    )
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = run_pcb_command(args)
    assert code == 0
    return json.loads(buffer.getvalue()) if fmt == "json" else buffer.getvalue()


def _run_check(pcb: Path, sidecar: Path, tmp_path: Path) -> tuple[int, list[dict]]:
    """``kct check --only path_ampacity`` with the sidecar; its exit code and findings."""
    from kicad_tools.cli.check_cmd import main

    report = tmp_path / "report.json"
    code = main(
        [
            str(pcb),
            "--mfr",
            "jlcpcb",
            "--only",
            "path_ampacity",
            "--output",
            str(report),
            "--format",
            "json",
            "--allow-incomplete",
            "--current-paths",
            str(sidecar),
        ]
    )
    data = json.loads(report.read_text())
    # Issue #11476: JLCPCB's average hole-wall copper adds one "minimum not
    # guaranteed" warning per path with a layer change; these tests are about
    # the tap verdicts, so that unrelated notice is left out.
    return code, [
        v
        for v in data["violations"]
        if v.get("rule_id") == "path_ampacity" and "is not guaranteed" not in v["message"]
    ]


def _probe(report: dict) -> dict:
    return next(r for r in report["resolutions"] if r["name"] == "BANK_PROBE")


def _force(report: dict) -> dict:
    return next(r for r in report["resolutions"] if r["name"] == "BANK_FORCE")


# ---------------------------------------------------------------------------
# The issue's four board variants, through the public audit
# ---------------------------------------------------------------------------


class TestFourBoardVariants:
    @pytest.mark.parametrize("back", ["none", "coincident", "detour"])
    def test_force_path_verdicts_are_unchanged_by_the_option(
        self, tmp_path: Path, back: str
    ) -> None:
        """Resolves / resolves as one parallel group / ambiguous, as the issue reports."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back=back)
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        force = _force(_run_audit(pcb, sidecar))
        expected = {"none": "resolved", "coincident": "resolved", "detour": "ambiguous"}[back]
        assert force["status"] == expected
        assert force["branch_proof"] is None

    def test_front_rail_alone_resolves_the_probe_without_a_branch_proof(
        self, tmp_path: Path
    ) -> None:
        """No loop, so the option changes nothing: an ordinary unique route."""
        pcb = _write_board(tmp_path / "b.kicad_pcb")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        probe = _probe(_run_audit(pcb, sidecar))
        assert probe["status"] == "resolved"
        assert probe["branch_check"] == "conservative"
        assert probe["branch_proof"] is None

    def test_coincident_rails_pass_the_conservative_branch_check(self, tmp_path: Path) -> None:
        """Acceptance: each rail arm and the unique spur carry the whole 1 mA.

        The report names the takeoff and the checked copper: the 40 mm direct
        front arm, the 160 mm arm around the other terminal, and the 20 mm spur.
        """
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        report = _run_audit(pcb, sidecar)
        probe = _probe(report)
        assert probe["status"] == "resolved"
        assert probe["branch_check"] == "conservative"
        proof = probe["branch_proof"]
        assert proof["takeoff"] == [60.0, 50.0]
        assert proof["takeoff_layer"] == "F.Cu"
        assert [
            (arm["layers"], arm["length_mm"], arm["min_width_mm"], len(arm["segments"]))
            for arm in proof["arms"]
        ] == [
            (["F.Cu"], 40.0, RAIL_WIDTH_MM, 1),
            (["B.Cu", "F.Cu"], 160.0, RAIL_WIDTH_MM, 2),
        ]
        assert proof["spur"]["layers"] == ["F.Cu"]
        assert proof["spur"]["length_mm"] == 20.0
        assert proof["spur"]["min_width_mm"] == PROBE_WIDTH_MM
        assert proof["spur"]["segments"][0]["start"] == [60.0, 50.0]
        assert proof["spur"]["segments"][0]["end"] == [60.0, 70.0]
        # The spur is now covered copper, not an orphan.
        assert report["all_resolved"] is True
        assert report["fully_covered"] is True
        assert report["uncovered"] == {}

    def test_text_audit_names_takeoff_arms_and_spur(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        text = _run_audit(pcb, sidecar, fmt="text")
        assert "branch check (conservative): takeoff at (60.000, 50.000) on F.Cu" in text
        assert "rail arm 1: F.Cu 5.500mm, 1 segment(s), 40.00 mm" in text
        assert "rail arm 2: B.Cu 5.500mm + F.Cu 5.500mm, 2 segment(s), 160.00 mm" in text
        assert "spur: F.Cu 0.400mm, 1 segment(s), 20.00 mm" in text
        assert "No uncovered copper on any net with a declared path." in text

    def test_without_the_option_the_probe_stays_ambiguous(self, tmp_path: Path) -> None:
        """Existing declarations keep their verdicts: the opt-in is what changes it."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(
            tmp_path / "cp.json", _force_spec(), _probe_spec(branch_check=None)
        )
        report = _run_audit(pcb, sidecar)
        probe = _probe(report)
        assert probe["status"] == "ambiguous"
        assert probe["branch_proof"] is None
        assert "conservative branch check" not in probe["reason"]
        # ...and the spur is uncovered copper again.
        assert [s["start"] for s in report["uncovered"]["NET1"]] == [[60.0, 50.0]]

    def test_detoured_rear_rail_is_an_unverified_trunk(self, tmp_path: Path) -> None:
        """The rails no longer form a parallel group, so no proof can be made."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="detour")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        report = _run_audit(pcb, sidecar)
        assert _force(report)["status"] == "ambiguous"
        probe = _probe(report)
        assert probe["status"] == "ambiguous"
        assert probe["branch_proof"] is None
        assert (
            "the conservative branch check cannot be made: the rail arms do not form a verified parallel group"
            in probe["reason"]
        )
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        (error,) = [v for v in findings if v["severity"] == "error" and "BANK_PROBE" in v["items"]]
        assert "is ambiguous" in error["message"]
        assert "conservative branch check cannot be made" in error["message"]
        assert not any(v["severity"] == "info" for v in findings)

    def test_broken_spur_stays_unresolved(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident", spur_gap_mm=5.0)
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        report = _run_audit(pcb, sidecar)
        assert _force(report)["status"] == "resolved"
        probe = _probe(report)
        assert probe["status"] == "unresolved"
        assert probe["branch_proof"] is None
        assert probe["reason"] == "no continuous copper path found between declared endpoints"

    @pytest.mark.parametrize("feeds", [2, 5], ids=["two-feeds", "five-charge-gauge-feeds"])
    def test_ambiguous_takeoff_cannot_be_proved(self, tmp_path: Path, feeds: int) -> None:
        """Several feeds into the gauge node leave the takeoff in doubt.

        The issue's other case: five charge-gauge feeds on an end node give the
        same ambiguous result as the single probe, and the option cannot turn a
        sink with several routes to it into a proof. (The feeds and their bus
        also close a loop through the gauge node with the rail, so the force
        path over that rail is ambiguous too -- a real loop, not this option's
        business.)
        """
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident", feeds=feeds)
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(), _probe_spec())
        report = _run_audit(pcb, sidecar)
        probe = _probe(report)
        assert probe["status"] == "ambiguous"
        assert probe["branch_proof"] is None
        assert "the spur is not unique" in probe["reason"]
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        (error,) = [v for v in findings if v["severity"] == "error" and "BANK_PROBE" in v["items"]]
        assert "is ambiguous" in error["message"]
        assert not any(v["severity"] == "info" for v in findings)


# ---------------------------------------------------------------------------
# The ampacity check (kct check --only path_ampacity)
# ---------------------------------------------------------------------------


class TestAmpacityCheck:
    def test_adequate_arms_and_spur_pass_with_an_info_naming_the_takeoff(
        self, tmp_path: Path
    ) -> None:
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(continuous_a=3.0), _probe_spec())
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 0, findings
        (notice,) = [v for v in findings if "BANK_PROBE" in v["items"]]
        assert notice["severity"] == "info"
        assert "checked branch by branch from the takeoff on F.Cu" in notice["message"]
        assert "2 rail arm(s) to it and the unique spur beyond it" in notice["message"]
        assert "judged alone at 0.001A continuous" in notice["message"]
        assert "no current is divided among the arms and no widths are summed" in notice["message"]
        assert notice["location"] == [60.0, 50.0]
        # Path-level like the rule's other notices: a waiver keyed on the
        # takeoff layer would also name an undersized spur on that layer.
        assert notice["layer"] == ""
        assert notice["key"] != "path_ampacity|BANK_PROBE,NET1||F.Cu"
        (rail,) = [v for v in findings if "BANK_FORCE" in v["items"]]
        assert rail["items"] == ["BANK_FORCE", "NET1", "parallel member thermal estimate"]
        assert rail["severity"] == "info"
        assert "An additional track contact can redistribute the branch current." in rail["message"]
        assert rail["nets"] == ["NET1"]
        assert rail["layer"] == "B.Cu"
        assert rail["location"] == [70.0, 50.0]
        assert len(findings) == 2

    def test_insufficient_spur_is_reported_as_the_spur(self, tmp_path: Path) -> None:
        """1 A needs ~0.30 mm on 1 oz external; the 0.2 mm spur does not carry it."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident", spur_width=0.2)
        sidecar = _write_sidecar(
            tmp_path / "cp.json", _force_spec(continuous_a=3.0), _probe_spec(continuous_a=1.0)
        )
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        (error,) = [v for v in findings if v["severity"] == "error"]
        assert "BANK_PROBE" in error["items"]
        assert "spur trace on F.Cu too narrow for 1A continuous" in error["message"]
        assert error["actual_value"] == pytest.approx(0.2)
        assert error["required_value"] == pytest.approx(0.3004, abs=1e-3)

    @pytest.mark.parametrize("via_at", [None, (65, 60)], ids=["bend", "bend-with-via"])
    def test_multisegment_spur_starts_at_the_rail(self, tmp_path: Path, via_at) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb",
            back="coincident",
            bent_spur=True,
            via_at=via_at,
            spur_width=0.2,
        )
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=1.0))
        proof = _probe(_run_audit(pcb, sidecar))["branch_proof"]
        assert proof["takeoff"] == [60, 50]
        assert proof["takeoff_layer"] == "F.Cu"
        assert [arm["length_mm"] for arm in proof["arms"]] == [40, 160]
        first, last = proof["spur"]["segments"]
        assert first["start"] == [60, 50]
        assert first["end"] == last["start"] == [65, 60]
        assert last["end"] == [60, 70]
        assert last["layer"] == ("B.Cu" if via_at else "F.Cu")
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        (error,) = [v for v in findings if v["severity"] == "error"]
        assert "spur trace on F.Cu too narrow for 1A continuous" in error["message"]

    def test_probe_checks_a_trunk_stitching_via_at_full_current(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", via_at=(90, 50), spur_width=2
        )
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=2.0))
        assert _probe(_run_audit(pcb, sidecar))["branch_proof"]["takeoff"] == [60, 50]
        _, findings = _run_check(pcb, sidecar, tmp_path)
        # Issue #11476: the barrel is judged at JLCPCB's -0.08 mm lower bore
        # tolerance and 18 um average wall, so the 0.5 mm plated pad on the
        # path now falls short of 2 A as well; this test is about the via.
        (via,) = [
            v
            for v in findings
            if "BANK_PROBE" in v["items"]
            and "changes layer" in v["message"]
            and "through 1 via(s)" in v["message"]
        ]
        assert via["location"] == [90, 50]
        assert via["actual_value"] == pytest.approx(
            via_barrel_current_capacity(0.2 - 0.08, plating_mm=0.018), abs=0.01
        )
        assert via["required_value"] == 2.0

    def test_insufficient_arm_is_reported_as_that_arm(self, tmp_path: Path) -> None:
        """Only the rear rail is thin; the direct front arm and the spur are fine."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident", back_width=0.2)
        sidecar = _write_sidecar(
            tmp_path / "cp.json", _force_spec(continuous_a=3.0), _probe_spec(continuous_a=1.0)
        )
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        errors = [v for v in findings if v["severity"] == "error"]
        assert len(errors) == 1
        (error,) = errors
        assert "BANK_PROBE" in error["items"]
        assert "rail arm 2 trace on B.Cu too narrow for 1A continuous" in error["message"]
        assert error["layer"] == "B.Cu"
        assert "rail arm 1" not in error["message"]

    def test_arms_are_never_summed_to_satisfy_the_probe(self, tmp_path: Path) -> None:
        """12 A needs ~9.25 mm: both 5.5 mm arms fail alone, though 11 mm summed would pass."""
        required = width_for_current(SUMMED_ONLY_CURRENT_A, copper_weight_oz=1.0, layer="external")
        assert RAIL_WIDTH_MM < required < 2 * RAIL_WIDTH_MM
        # 12 mm clears the finished-width bound too (-20% -> 9.6 mm >= 9.25 mm),
        # so the spur stays clean and only the arms fail.
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident", spur_width=12.0)
        sidecar = _write_sidecar(
            tmp_path / "cp.json",
            _force_spec(continuous_a=3.0),
            _probe_spec(continuous_a=SUMMED_ONLY_CURRENT_A),
        )
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        probe_errors = [
            v for v in findings if v["severity"] == "error" and "BANK_PROBE" in v["items"]
        ]
        assert (
            len(probe_errors) == 3
        )  # front arm, rear rail, and the front piece back to the takeoff
        assert all("rail arm" in v["message"] for v in probe_errors)
        assert not any("parallel group" in v["message"] for v in probe_errors)
        assert not any("spur" in v["message"] for v in probe_errors)
        assert all(v["required_value"] == pytest.approx(required) for v in probe_errors)


# ---------------------------------------------------------------------------
# The force declaration keeps its own verdict
# ---------------------------------------------------------------------------


def _signature(findings: list[dict], name: str) -> list[tuple]:
    return [
        (v["severity"], v["message"], v["actual_value"], v["required_value"], v["location"])
        for v in findings
        if name in v["items"]
    ]


class TestForcePathKeepsItsOwnVerdict:
    @pytest.mark.parametrize(
        "force",
        [
            pytest.param(_force_spec(continuous_a=3.0), id="adequate"),
            pytest.param(_force_spec(), id="under-width-30A"),
            pytest.param(
                _force_spec(
                    continuous_a=3.0,
                    pulsed_a=200.0,
                    duty_cycle=0.0001,
                    pulse_duration_s=0.1,
                ),
                id="fusing-failure",
            ),
        ],
    )
    def test_force_findings_are_identical_with_and_without_the_probe(
        self, tmp_path: Path, force: dict
    ) -> None:
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        _, without = _run_check(pcb, _write_sidecar(tmp_path / "force.json", force), tmp_path)
        _, with_probe = _run_check(
            pcb,
            _write_sidecar(tmp_path / "both.json", force, _probe_spec()),
            tmp_path,
        )
        assert _signature(without, "BANK_FORCE") == _signature(with_probe, "BANK_FORCE")
        # The probe contributes only its own info notice -- never a finding
        # about the force path, and never a change to it.
        assert [v["severity"] for v in with_probe if "BANK_PROBE" in v["items"]] == ["info"]

    def test_failing_pulse_rating_is_still_reported_beside_a_passing_probe(
        self, tmp_path: Path
    ) -> None:
        """3 A steady is comfortable on 11 mm; a 200 A / 100 ms pulse fuses it."""
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(
            tmp_path / "cp.json",
            _force_spec(continuous_a=3.0, pulsed_a=200.0, duty_cycle=0.0001, pulse_duration_s=0.1),
            _probe_spec(),
        )
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        fusing = [v for v in findings if v["severity"] == "error" and "would fuse" in v["message"]]
        assert len(fusing) == 3  # every rail segment, at the force path's own pulsed_a
        assert all("BANK_FORCE" in v["items"] for v in fusing)
        assert not any(v["severity"] == "error" and "BANK_PROBE" in v["items"] for v in findings)


# ---------------------------------------------------------------------------
# Declaration validation
# ---------------------------------------------------------------------------


class TestDeclaration:
    def test_unknown_branch_check_is_rejected_at_load(self, tmp_path: Path, capsys) -> None:
        from kicad_tools.cli.check_cmd import main

        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(
            tmp_path / "cp.json", _force_spec(), _probe_spec(branch_check="eager")
        )
        assert main([str(pcb), "--current-paths", str(sidecar)]) == 1
        assert "'branch_check' must be one of conservative" in capsys.readouterr().err

    def test_branch_check_round_trips_through_the_sidecar_form(self) -> None:
        spec = CurrentPathSpec.from_dict(_probe_spec())
        assert spec.branch_check == "conservative"
        assert spec.to_dict()["branch_check"] == "conservative"
        assert CurrentPathSpec.from_dict(_force_spec()).branch_check is None
        assert CurrentPathSpec.from_dict(_force_spec()).to_dict()["branch_check"] is None

    def test_non_string_branch_check_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-string 'branch_check'"):
            CurrentPathSpec.from_dict(_probe_spec(branch_check=True))

    def test_spec_rejects_unknown_value_at_construction(self) -> None:
        with pytest.raises(ValueError, match="'branch_check' must be one of"):
            CurrentPathSpec(
                name="X",
                net_name="NET1",
                source=PathEndpoint("J1", "1"),
                sink=PathEndpoint("U3", "1"),
                continuous_a=0.001,
                branch_check="eager",
            )

    def test_an_operating_case_may_list_a_proved_probe(self, tmp_path: Path) -> None:
        """A resolved conservative probe is an ordinary member of a case (issue #10361).

        Its share of the trunk is the group's, as for any resolved path over
        doubled copper, so the case is evaluated rather than refused -- and
        a case naming only the probe has nothing to combine.
        """
        pcb = _write_board(tmp_path / "b.kicad_pcb", back="coincident")
        sidecar = _write_sidecar(tmp_path / "cp.json", _force_spec(continuous_a=3.0), _probe_spec())
        data = json.loads(sidecar.read_text())
        data["cases"] = [
            {
                "name": "both",
                "contributions": [
                    {"path": "BANK_FORCE", "current_a": 3.0},
                    {"path": "BANK_PROBE", "current_a": 0.001},
                ],
            },
            {"name": "probe-only", "contributions": [{"path": "BANK_PROBE", "current_a": 0.001}]},
        ]
        sidecar.write_text(json.dumps(data))
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 0, findings
        assert not any("cannot be evaluated" in v["message"] for v in findings)
        assert sorted((v["items"][0], v["severity"]) for v in findings) == [
            ("BANK_FORCE", "info"),
            ("BANK_PROBE", "info"),
        ]


# ---------------------------------------------------------------------------
# Review of the first head: the opt-in is honoured everywhere (Issue #10799)
# ---------------------------------------------------------------------------


def _errors(findings: list[dict]) -> list[dict]:
    return [v for v in findings if v["severity"] == "error"]


class TestOptInIsHonoured:
    def test_plated_joint_at_the_takeoff_still_checks_each_arm(self, tmp_path: Path) -> None:
        """An ordinary parallel reduction no longer skips the requested arm check."""
        pcb = _write_board(
            tmp_path / "b.kicad_pcb",
            back="coincident",
            back_width=0.4,
            spur_width=3.0,
            joint_pads=(60,),
        )
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=2.0))
        assert _probe(_run_audit(pcb, sidecar))["branch_proof"] is not None
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        assert any("rail arm" in v["message"] and "B.Cu" in v["message"] for v in _errors(findings))

    def test_spur_off_the_far_terminal_still_checks_each_arm(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        text = pcb.read_text().replace(
            "(segment (start 60 50) (end 60 70) (width 3.0)",
            "(segment (start 120 50) (end 120 70) (width 3.0)",
        )
        pcb.write_text(text.replace("(at 60 70)", "(at 120 70)"))
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=2.0))
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2
        assert any("rail arm" in v["message"] for v in _errors(findings))

    def test_declarations_without_the_option_keep_ordinary_groups(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, joint_pads=(60,)
        )
        sidecar = _write_sidecar(
            tmp_path / "cp.json", _probe_spec(continuous_a=2.0, branch_check=None)
        )
        assert _probe(_run_audit(pcb, sidecar))["branch_proof"] is None


class TestCasesKeepArmCoverage:
    def _case_sidecar(self, tmp_path: Path, *members: tuple[str, float], probes: int = 1) -> Path:
        specs = [_probe_spec(name=f"P{i}", continuous_a=0.001) for i in range(probes)]
        path = _write_sidecar(tmp_path / "cp.json", *specs)
        data = json.loads(path.read_text())
        data["cases"] = [
            {
                "name": "c",
                "contributions": [{"path": n, "current_a": a} for n, a in members],
            }
        ]
        path.write_text(json.dumps(data))
        return path

    def test_single_member_case_current_is_judged_on_the_arms(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        sidecar = self._case_sidecar(tmp_path, ("P0", 2.0))
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2, findings
        assert any(v["severity"] == "error" for v in findings)

    def test_two_probes_sharing_arms_add_in_a_simultaneous_case(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        alone = self._case_sidecar(tmp_path, ("P0", 1.0), probes=2)
        code, findings = _run_check(pcb, alone, tmp_path)
        assert code == 0, findings
        both = self._case_sidecar(tmp_path, ("P0", 1.0), ("P1", 1.0), probes=2)
        code, findings = _run_check(pcb, both, tmp_path)
        assert code == 2, findings


class TestProofCopper:
    def test_probe_is_not_assigned_trunk_copper_it_never_traverses(self, tmp_path: Path) -> None:
        """Narrow rail beyond a junction past the takeoff is not the probe's copper."""
        pcb = _write_board(
            tmp_path / "b.kicad_pcb",
            back="coincident",
            spur_width=2.0,
            joint_pads=(90,),
            tail_width=0.2,
        )
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=1.0))
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 0, findings

    def test_split_edge_reports_only_the_traversed_interval(self, tmp_path: Path) -> None:
        split = _run_audit(
            _write_board(tmp_path / "a.kicad_pcb", back="coincident"),
            _write_sidecar(tmp_path / "a.json", _probe_spec()),
        )
        whole = _run_audit(
            _write_board(tmp_path / "b.kicad_pcb", back="coincident", single_front=True),
            _write_sidecar(tmp_path / "b.json", _probe_spec()),
        )

        def lengths(report: dict) -> list[float]:
            proof = _probe(report)["branch_proof"]
            return sorted(round(arm["length_mm"], 3) for arm in proof["arms"])

        assert lengths(whole) == lengths(split)


class TestBoundedProof:
    def test_search_work_is_not_exponential_in_trunk_sections(self) -> None:
        from kicad_tools.router.current_paths import (
            _GraphEdge,
            _route_blocks,
            _simple_routes,
            _spur_takeoff,
        )

        class Counting(list):
            lookups = 0

            def __iter__(self):
                Counting.lookups += 1
                return super().__iter__()

        def chain(sections: int):
            adjacency: dict = {}
            nodes = [(float(i), 0.0, "F.Cu") for i in range(sections + 2)]
            for i in range(sections):
                for _ in range(2):
                    edge = _GraphEdge()
                    adjacency.setdefault(nodes[i], Counting()).append((nodes[i + 1], edge))
                    adjacency.setdefault(nodes[i + 1], Counting()).append((nodes[i], edge))
            tail = _GraphEdge()
            adjacency[nodes[sections]].append((nodes[sections + 1], tail))
            adjacency.setdefault(nodes[sections + 1], Counting()).append((nodes[sections], tail))
            return adjacency, nodes

        counts = []
        for sections in (6, 9, 12, 15):
            adjacency, nodes = chain(sections)
            Counting.lookups = 0
            takeoff, spur = _spur_takeoff(adjacency, nodes[0], nodes[-1])
            assert takeoff == nodes[sections] and len(spur) == 1
            _simple_routes(
                adjacency,
                nodes[0],
                takeoff,
                64,
                allowed=_route_blocks(adjacency, nodes[0], takeoff),
            )
            counts.append(Counting.lookups)
        assert counts[-1] < 2000


class TestSpecFieldOrder:
    def test_trace_class_keeps_its_positional_slot(self) -> None:
        spec = CurrentPathSpec(
            "p",
            "NET1",
            PathEndpoint("J1", "1"),
            PathEndpoint("J2", "1"),
            1.0,
            None,
            None,
            None,
            False,
            "",
            "power",
        )
        assert spec.trace_class == "power"
        assert spec.branch_check is None


class TestRequestedProofIsNeverDowngraded:
    """A failed requested proof stays ambiguous; it never falls back to summed rails."""

    def test_non_unique_spur_is_ambiguous_not_summed(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        text = pcb.read_text()
        extra = (
            '  (segment (start 60 50) (end 60 70) (width 0.2) (layer "B.Cu") (net 1)\n'
            '    (uuid "00000000-0000-0000-0000-000000009999"))\n'
        )
        pcb.write_text(text.rstrip()[:-1] + extra + ")\n")
        sidecar = _write_sidecar(tmp_path / "cp.json", _probe_spec(continuous_a=2.0))
        probe = _probe(_run_audit(pcb, sidecar))
        assert probe["status"] != "resolved" or probe["branch_proof"] is not None
        code, _ = _run_check(pcb, sidecar, tmp_path)
        assert code != 0


class TestSharedRailAcrossForceAndProbe:
    def _setup(
        self,
        tmp_path: Path,
        force_a: float,
        probe_a: float,
        active: tuple[str, ...] = ("BANK_FORCE", "BANK_PROBE"),
    ) -> tuple[Path, Path]:
        """The shared-rail board and a sidecar whose one case lists only ``active``.

        A path left out of ``active`` is still declared, but contributes zero
        to the case.
        """
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        text = pcb.read_text().replace(
            "(segment (start 60 50) (end 60 70) (width 3.0)",
            "(segment (start 120 50) (end 120 70) (width 3.0)",
        )
        text = text.replace("(at 60 70)", "(at 120 70)").replace(
            f'(width {RAIL_WIDTH_MM}) (layer "F.Cu")', '(width 0.4) (layer "F.Cu")'
        )
        pcb.write_text(text)
        path = _write_sidecar(
            tmp_path / "cp.json",
            _force_spec(continuous_a=0.1, reinforcement_eligible=False),
            _probe_spec(continuous_a=0.001),
        )
        data = json.loads(path.read_text())
        currents = {"BANK_FORCE": force_a, "BANK_PROBE": probe_a}
        data["cases"] = [
            {
                "name": "c",
                "contributions": [{"path": name, "current_a": currents[name]} for name in active],
            }
        ]
        path.write_text(json.dumps(data))
        return pcb, path

    @pytest.mark.parametrize("alone", ["BANK_FORCE", "BANK_PROBE"])
    def test_each_alone_passes(self, tmp_path: Path, alone: str) -> None:
        pcb, sidecar = self._setup(tmp_path, 1.5, 1.0, active=(alone,))
        # Independent checks at the member currents pass; see the combined test.
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 0, (alone, findings)

    def test_simultaneous_loads_add_on_the_shared_rails(self, tmp_path: Path) -> None:
        pcb, sidecar = self._setup(tmp_path, 1.5, 1.0)
        code, findings = _run_check(pcb, sidecar, tmp_path)
        assert code == 2, findings


class TestOpposingProbesDoNotCancelOnOptionalArms:
    def test_opposite_signs_still_error_when_each_fails_alone(self, tmp_path: Path) -> None:
        pcb = _write_board(
            tmp_path / "b.kicad_pcb", back="coincident", back_width=0.4, spur_width=3.0
        )
        path = _write_sidecar(
            tmp_path / "cp.json",
            _probe_spec(name="P0", continuous_a=0.001),
            _probe_spec(name="P1", continuous_a=0.001),
        )
        data = json.loads(path.read_text())
        data["cases"] = [
            {
                "name": "c",
                "contributions": [
                    {"path": "P0", "current_a": 2.0},
                    {"path": "P1", "current_a": -2.0},
                ],
            }
        ]
        path.write_text(json.dumps(data))
        code, findings = _run_check(pcb, path, tmp_path)
        assert code == 2, findings


@pytest.mark.parametrize(
    ("start", "end_y", "back_rail", "back_land", "feed_width", "expected"),
    [
        pytest.param((25, 55), 51, True, None, 0.5, "ambiguous", id="off-land"),
        pytest.param((25, 55), 51, True, 14, 0.5, "resolved", id="larger-back-land"),
        pytest.param((50, 60), 51.5, True, None, 0.5, "resolved", id="land-only"),
        pytest.param((50, 60), 51.9, True, None, 0.5, "resolved", id="separated"),
        pytest.param((25, 55), 51, False, None, 0.5, "resolved", id="other-layers"),
        pytest.param((25, 55), 50, True, 20, 0.5, "resolved", id="center-larger-back-land"),
        pytest.param((25, 55), 50, False, None, 0.5, "resolved", id="center-other-layers"),
        pytest.param((60, 50), 50, True, 3, 3, "resolved", id="collinear-pad-boundary"),
        pytest.param((60, 50), 50, True, 2.99999999, 3, "resolved", id="sub-tolerance-sliver"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["into-terminal", "out-of-terminal"])
def test_feed_stroke_at_parallel_rail_terminal(
    tmp_path: Path,
    start: tuple[int, int],
    end_y: float,
    back_rail: bool,
    back_land: float | None,
    feed_width: float,
    expected: str,
    reverse: bool,
) -> None:
    """Only copper shared outside the land on the feed's layer bypasses the terminal."""
    layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    stack = (
        '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 4 4)) '
        f'(layer "B.Cu" (shape circle) (size {back_land} {back_land})))'
        if back_land is not None
        else ""
    )
    pads = [
        f'(footprint "Test:Pad" (layer "F.Cu") (at {x} {y}) '
        f'(fp_text reference "{ref}" (at 0 0) (layer "F.SilkS")) '
        f'(pad "1" thru_hole circle (at 0 0) (size {size} {size}) '
        f'(drill 0.5) (layers "*.Cu") (net 1 "P") {stack if ref == "J" else ""}))'
        for ref, (x, y), size in [("A", (10, 50), 4), ("J", (50, 50), 4), ("S", start, 1)]
    ]
    rails = [
        f'(segment (start 10 50) (end 50 50) (width 3) (layer "{layer}") (net 1))'
        for layer in layers
        if back_rail or layer != "B.Cu"
    ]
    feed = f'(segment (start {start[0]} {start[1]}) (end 50 {end_y}) (width {feed_width}) (layer "B.Cu") (net 1))'
    pcb = tmp_path / "rail.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "test") '
        '(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        "(gr_rect (start 5 40) (end 65 70) (stroke (width 0.1) (type default)) "
        '(fill none) (layer "Edge.Cuts")) '
        '(net 0 "") (net 1 "P")\n' + "\n".join([*pads, *rails, feed]) + ")\n"
    )
    sidecar = _write_sidecar(
        tmp_path / "paths.json",
        *(
            {
                "name": name,
                "net": "P",
                "source": {"ref": "J" if reverse else ref, "pad": "1"},
                "sink": {"ref": ref if reverse else "J", "pad": "1"},
                "continuous_a": 1,
            }
            for name, ref in [("feed", "S"), ("rail", "A")]
        ),
    )
    report = _run_audit(pcb, sidecar)
    result = next(row for row in report["resolutions"] if row["name"] == "feed")
    assert result["status"] == expected, result
    if expected == "ambiguous":
        assert "parallel rail" in result["reason"]
        assert "indeterminate" in result["reason"]
        assert "J.1" in result["reason"]
        witness = result["witness"]
        assert witness["kind"] == "rail_contact"
        assert witness["endpoint"] == "J.1"
        assert witness["layer"] == "B.Cu"
        x, y = witness["position"]
        assert (x - 50) ** 2 + (y - 50) ** 2 > 2**2
        assert 25 <= x <= 50 and 48.5 <= y <= 51.5
        # The witness lies within the 0.5 mm feed as well as the 3 mm rail.
        assert abs(4 * (x - 25) + 25 * (y - 55)) <= 0.25 * (25**2 + 4**2) ** 0.5
    else:
        assert not result.get("witness")


@pytest.mark.parametrize(
    ("rail_width", "feed_width", "expected"),
    [(3.45, 1.0, "ambiguous"), (4.14, 1.2, "ambiguous"), (2.76, 0.8, "resolved")],
    ids=["nominal", "wide", "enclosed"],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_charge_feed_meeting_parallel_rail_at_pad_center(
    tmp_path: Path, rail_width: float, feed_width: float, expected: str, reverse: bool
) -> None:
    """The reported J1.1 junction (#11516), with nominal and finished trace widths."""
    from shapely.geometry import LineString, Point

    from kicad_tools.geometry.copper import pad_copper_outline
    from kicad_tools.schema.pcb import PCB

    pcb = tmp_path / "center.kicad_pcb"
    pcb.write_text(f"""(kicad_pcb (version 20260206) (generator "pcbnew")
      (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
      (footprint "fixture:J1" (layer "F.Cu") (at 52.8 55.3) (property "Reference" "J1")
        (pad "1" thru_hole roundrect (at 0 0) (size 3.8 4.5) (drill 2.15)
          (layers "*.Cu" "*.Mask") (roundrect_rratio 0.13) (net "VBANK")))
      (footprint "fixture:Q1" (layer "F.Cu") (at 47.6 60.7) (property "Reference" "Q1")
        (pad "1" thru_hole roundrect (at 0 0) (size 3 3) (drill 2.15)
          (layers "*.Cu" "*.Mask") (roundrect_rratio 0.13) (net "VBANK")))
      (footprint "fixture:D1" (layer "F.Cu") (at 47 52.8) (property "Reference" "D1")
        (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu" "F.Mask") (net "VBANK")))
      (segment (start 52.8 55.3) (end 47.6 60.2) (width {rail_width}) (layer "F.Cu") (net "VBANK"))
      (segment (start 52.8 55.3) (end 47.6 60.2) (width {rail_width}) (layer "B.Cu") (net "VBANK"))
      (segment (start 47 52.8) (end 52.8 55.3) (width {feed_width}) (layer "F.Cu") (net "VBANK")))""")
    sidecar = _write_sidecar(
        tmp_path / "paths.json",
        *(
            {
                "name": name,
                "net": "VBANK",
                "source": {"ref": ref if reverse else "J1", "pad": "1"},
                "sink": {"ref": "J1" if reverse else ref, "pad": "1"},
                "continuous_a": amps,
            }
            for name, ref, amps in [("power", "Q1", 13.42), ("charge", "D1", 1.32)]
        ),
    )
    rows = {row["name"]: row for row in _run_audit(pcb, sidecar)["resolutions"]}
    assert rows["power"]["status"] == "resolved"
    charge = rows["charge"]
    assert charge["status"] == expected, charge
    if expected == "resolved":
        assert not charge["witness"]
        return
    assert "J1.1 land does not cover the feed's contact with a parallel rail" in charge["reason"]
    assert "current split is indeterminate" in charge["reason"]
    witness = charge["witness"]
    assert (witness["kind"], witness["endpoint"], witness["layer"]) == (
        "rail_contact",
        "J1.1",
        "F.Cu",
    )
    point = Point(witness["position"])
    hub = (52.8, 55.3)
    assert LineString([hub, (47.6, 60.2)]).distance(point) < rail_width / 2
    assert LineString([hub, (47, 52.8)]).distance(point) < feed_width / 2
    fp = PCB.load(pcb).get_footprint("J1")
    land = pad_copper_outline(fp.pads[0], fp.position, fp.rotation)
    assert land.disjoint(point)
