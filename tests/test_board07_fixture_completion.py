"""Physical pad-exit and completed-bundle controls for the four-layer Board 07 fixture."""

from __future__ import annotations

import json
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from kicad_tools.schema.pcb import PCB


@pytest.fixture(scope="module")
def generate_design_mod():
    from scripts.ci.net_class_map_resolver import load_board_recipe_module

    recipe = load_board_recipe_module(
        Path(__file__).resolve().parents[1] / "boards/07-matchgroup-test"
    )
    assert recipe is not None
    return recipe


def _id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, name))


def _a7_board(path, case):
    points = [
        (10, 10),
        (10.4, 10),
        (10.4, 10.4927),
        (10.8, 10.4927),
        (10.8, 10),
        (11.2, 10),
        (11.2, 10.4927),
        (11.6, 10.4927),
        (11.6, 10),
        (14, 10),
    ]

    def track(start, end, uid, layer="B.Cu", net=1):
        return (
            f"(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) "
            f'(width 0.2) (layer "{layer}") (net {net}) (uuid "{uid}"))'
        )

    def pad(ref, x):
        return (
            f'(footprint "Header" (layer "F.Cu") (at {x} 10) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) '
            '(pad "9" thru_hole circle (at 0 0) (size 1.60 1.60) (drill 0.8) '
            '(layers "*.Cu" "*.Mask") (net 1 "A7")))'
        )

    items = [pad("J3", 10), pad("U5", 14)]
    if case == "different-route":
        points[2] = (10.4, 10.6)
    items.extend(track(a, b, _id(f"a7/{i}")) for i, (a, b) in enumerate(pairwise(points)))
    if case == "group-lock":
        items.append(
            f'(group "hold" (uuid "{_id("group")}") (locked yes) (members "{_id("a7/0")}"))'
        )
    elif case == "branch":
        items.append(track(points[2], (10.4, 12), _id("tap")))
    elif case in ("obstruction", "other-side"):
        layer = "F.Cu" if case == "other-side" else "B.Cu"
        items.append(track((11.0, 11.0), (11.8, 11.0), _id("foreign"), layer=layer, net=2))
    elif case == "same-net-contact":
        # An offset end touches the old left bump partway along its length.
        items.append(track((10.25, 10.4), (9.5, 11.15), _id("tap")))
    elif case == "tangent-via":
        # The old bump overlaps this barrel. The new straight only touches its outer rim.
        items.append(
            f'(via (at 10.6 10.35) (size 0.5) (drill 0.2) (layers "F.Cu" "B.Cu") '
            f'(net 1) (uuid "{_id("tap-via")}"))'
        )
    elif case == "keepout":
        items.append(
            '(zone (net 0) (net_name "") (layers "F&B.Cu") (hatch edge 0.5) '
            "(keepout (tracks not_allowed)) (polygon (pts (xy 11.1 10.71) "
            "(xy 11.5 10.71) (xy 11.5 10.8) (xy 11.1 10.8))))"
        )
    path.write_text(
        "(kicad_pcb (version 20240108) (generator test) (general (thickness 1.6)) "
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (setup (pad_to_mask_clearance 0)) '
        '(net 0 "") (net 1 "A7") (net 2 "A1")\n' + "\n".join(items) + ")\n"
    )


@pytest.mark.parametrize(
    "case",
    [
        "clear",
        "other-side",
        "group-lock",
        "branch",
        "different-route",
        "obstruction",
        "same-net-contact",
        "tangent-via",
        "keepout",
    ],
)
def test_address_escape_splices_only_its_unobstructed_unbranched_copper(
    tmp_path, monkeypatch, case
):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "boards/07-matchgroup-test")
    )
    from ddr_pad_escapes import clear_fixture_pad_escapes

    path = tmp_path / "board.kicad_pcb"
    _a7_board(path, case)
    source = path.read_bytes()
    expected = case in ("clear", "other-side")
    assert clear_fixture_pad_escapes(path) == int(expected)
    if expected:
        routed = PCB.load(path)
        by_net = [s for s in routed.segments if s.net_name == "A7"]
        assert len(by_net) == 5
        assert any(
            s.start == pytest.approx((11.2, 10.74)) and s.end == pytest.approx((11.6, 10.74))
            for s in by_net
        )
        assert any(s.uuid == _id("a7/8") and s.start == pytest.approx((11.6, 10)) for s in by_net)
        saved = path.read_bytes()
        assert clear_fixture_pad_escapes(path) == 0 and path.read_bytes() == saved
    else:
        assert path.read_bytes() == source


def _tmds_d2_board(path):
    """U4.E1/F1 as shipped on board 07: the router's pad exits, their vias and
    the +1V8 via beside F1, at the routed board's coordinates (Issue #10843)."""

    def track(start, end, uid, layer="F.Cu", net=1):
        return (
            f"(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) "
            f'(width 0.225) (layer "{layer}") (net {net}) (uuid "{uid}"))'
        )

    def via(at, net, uid):
        return (
            f"(via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) "
            f'(layers "F.Cu" "B.Cu") (net {net}) (uuid "{uid}"))'
        )

    def pad(num, at, net, name):
        return (
            f'(pad "{num}" smd rect (at {at[0]} {at[1]}) (size 0.45 0.45) '
            f'(layers "F.Cu" "F.Mask" "F.Paste") (net {net} "{name}"))'
        )

    p_via, n_via, power_via = (80.49, 56.505), (80.49, 57.305), (80.58, 58.13)
    p_pad, n_pad = (81.19, 56.27), (81.19, 57.54)
    items = [
        '(footprint "BGA" (layer "F.Cu") (at 85 55) '
        '(property "Reference" "U4" (at 0 0) (layer "F.SilkS")) '
        + pad("E1", (-3.81, 1.27), 1, "TMDS_D2_P")
        + pad("F1", (-3.81, 2.54), 2, "TMDS_D2_N")
        + ")",
        via(p_via, 1, _id("d2/p-via")),
        via(n_via, 2, _id("d2/n-via")),
        via(power_via, 3, _id("d2/power-via")),
        track(p_pad, (80.955, 56.505), _id("d2/p-0")),
        track((80.955, 56.505), p_via, _id("d2/p-1")),
        track(n_pad, (80.955, 57.305), _id("d2/n-0"), net=2),
        track((80.955, 57.305), n_via, _id("d2/n-1"), net=2),
        track(p_via, (79.5, 56.505), _id("d2/p-2"), layer="B.Cu"),
        track(n_via, (79.5, 57.305), _id("d2/n-2"), layer="B.Cu", net=2),
    ]
    path.write_text(
        "(kicad_pcb (version 20240108) (generator test) (general (thickness 1.6)) "
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (setup (pad_to_mask_clearance 0)) '
        '(net 0 "") (net 1 "TMDS_D2_P") (net 2 "TMDS_D2_N") (net 3 "+1V8")\n'
        + "\n".join(items)
        + ")\n"
    )
    return power_via


def _tmds_d2_measure(path):
    """``(P - N) kicad-cli net length, and each leg's F.Cu pad-exit run."""
    from kicad_tools.router.kicad_length import measure_pcb_net_parts

    routed = PCB.load(path)
    nets = {n.name: i for i, n in routed.nets.items() if n.name in ("TMDS_D2_P", "TMDS_D2_N")}
    parts = {name: measure_pcb_net_parts(routed, nid) for name, nid in nets.items()}
    exits = {
        name: next(length for layer, length in part.runs if layer == "F.Cu" and length < 0.9)
        for name, part in parts.items()
    }
    return parts["TMDS_D2_P"].total - parts["TMDS_D2_N"].total, exits


def _asymmetric_d2_exits(escapes):
    """The #10627 table: E1 straight into its via, the in-via stub on F1 only."""
    for key, net, layer, old, new in escapes():
        if key == "U4/E1":
            new = [(0, 0), (-0.465, 0), (-0.7, 0.235)]
        yield key, net, layer, old, new


def test_tmds_d2_exits_keep_the_skew_kicad_measures(tmp_path, monkeypatch):
    from shapely.geometry import LineString, Point

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "boards/07-matchgroup-test")
    )
    from ddr_pad_escapes import clear_fixture_pad_escapes

    path = tmp_path / "board.kicad_pcb"
    power_via = _tmds_d2_board(path)
    before, exits_before = _tmds_d2_measure(path)
    assert before == pytest.approx(0.0, abs=1e-9)
    for exit_run in exits_before.values():
        assert exit_run == pytest.approx(0.235 * 2**0.5 + 0.465)

    assert clear_fixture_pad_escapes(path) == 2
    saved = path.read_bytes()

    after, exits_after = _tmds_d2_measure(path)
    assert after == pytest.approx(before, abs=1e-9)
    assert exits_after["TMDS_D2_P"] == pytest.approx(exits_after["TMDS_D2_N"])
    assert exits_after["TMDS_D2_P"] == pytest.approx(0.790539, abs=1e-6)

    routed = PCB.load(path)
    f1 = sorted(
        (s for s in routed.segments if s.net_name == "TMDS_D2_N" and s.layer == "F.Cu"),
        key=lambda s: -s.start[0],
    )
    assert [(tuple(s.start), tuple(s.end)) for s in f1[:3]] == [
        ((81.19, 57.54), (80.75, 57.54)),
        ((80.75, 57.54), (80.515, 57.305)),
        ((80.515, 57.305), (80.49, 57.305)),
    ]
    copper = Point(power_via).buffer(0.3, quad_segs=64)
    gaps = [
        LineString([s.start, s.end]).buffer(s.width / 2, quad_segs=64).distance(copper) for s in f1
    ]
    assert min(gaps) >= 0.20
    assert min(gaps) == pytest.approx(0.2015, abs=1e-4)
    assert clear_fixture_pad_escapes(path) == 0 and path.read_bytes() == saved


def test_tmds_d2_stub_on_one_leg_alone_skews_the_pair(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "boards/07-matchgroup-test")
    )
    import ddr_pad_escapes

    escapes = ddr_pad_escapes._escapes
    monkeypatch.setattr(ddr_pad_escapes, "_escapes", lambda: _asymmetric_d2_exits(escapes))
    path = tmp_path / "board.kicad_pcb"
    _tmds_d2_board(path)
    before, _ = _tmds_d2_measure(path)
    assert ddr_pad_escapes.clear_fixture_pad_escapes(path) == 2
    after, exits = _tmds_d2_measure(path)
    # A 25 µm stub bends the F1 run inside its via; kicad-cli measures that
    # in-via stretch as the 0.3 mm chord, 6.8 µm shorter than the copper.
    assert exits["TMDS_D2_P"] == pytest.approx(0.79734, abs=1e-6)
    assert exits["TMDS_D2_N"] == pytest.approx(0.790539, abs=1e-6)
    assert after - before == pytest.approx(0.006801, abs=1e-6)


def test_kicad_length_measures_an_in_via_bend_as_the_chord():
    from kicad_tools.router.kicad_length import KicadStackup, LPad, LSeg, LVia, net_length_parts

    pad = LPad(0, 0, 0.45, 0.45, layers=frozenset({"F.Cu"}))
    via = LVia(-0.7, -0.235, 0.6, ("F.Cu", "B.Cu"))
    stackup = KicadStackup.default(1.6, 2)

    def exit_length(points):
        segs = [LSeg(*a, *b, "F.Cu") for a, b in pairwise(points)]
        runs = net_length_parts(segs, [via], [pad], stackup).runs
        return sum(length for layer, length in runs if layer == "F.Cu")

    straight = exit_length([(0, 0), (-0.465, 0), (-0.7, -0.235)])
    stubbed = exit_length([(0, 0), (-0.44, 0), (-0.675, -0.235), (-0.7, -0.235)])
    assert straight == pytest.approx(0.797340, abs=1e-6)
    assert stubbed == pytest.approx(0.790539, abs=1e-6)


@pytest.mark.parametrize(
    ("exit_code", "changes", "complete"),
    [
        (0, {"verdict": "success"}, True),
        (0, {"verdict": "success", "nets_routed": 30}, False),
        (3, {"failure_reason": "post_route_drc"}, True),
        (3, {"failure_reason": "post_route_drc", "nets_partial": 1}, False),
        (3, {"failure_reason": "post_route_drc", "has_disconnected_islands": True}, False),
        (3, {}, False),
        (4, {"failure_reason": "post_route_drc"}, False),
        (10, {"verdict": "unverified"}, False),
    ],
)
def test_complete_signal_route_keeps_unresolved_failures(
    generate_design_mod, exit_code, changes, complete
):
    summary = {
        "nets_requested": 31,
        "nets_routed": 31,
        "nets_partial": 0,
        "nets_unrouted": 0,
        "has_disconnected_islands": False,
        "verdict": "failed",
    }
    summary.update(changes)
    report = subprocess.CompletedProcess([], exit_code, json.dumps({"summary": summary}))
    assert generate_design_mod._route_completed(report) is complete
    assert not generate_design_mod._route_completed(subprocess.CompletedProcess([], exit_code, ""))


@pytest.mark.parametrize("bundle_written", [False, True])
def test_full_gate_rechecks_the_exported_bundle(
    generate_design_mod, monkeypatch, tmp_path, bundle_written
):
    from kicad_tools.drc.geometric import GeometricDRCResult
    from kicad_tools.recipes.gate import evaluate_pipeline_gate

    pcb = tmp_path / "fixture.kicad_pcb"
    monkeypatch.setattr(generate_design_mod, "write_lvs_report", lambda *a, **kw: (True, True))
    calls = []

    def fake_check(path, *, drc_only=False):
        assert path == pcb
        calls.append(drc_only)
        # An absent or invalid manifest cannot pass the completed bundle's check.
        return drc_only

    monkeypatch.setattr(generate_design_mod, "run_drc", fake_check)
    monkeypatch.setattr(
        generate_design_mod,
        "evaluate_pipeline_gate",
        lambda *a, **kw: evaluate_pipeline_gate(*a, **kw, _drc_result=GeometricDRCResult(ran=True)),
    )
    gate = generate_design_mod.check_finished_board(
        pcb.with_suffix(".kicad_sch"), pcb, True, bundle_written=bundle_written
    )
    assert calls == [not bundle_written]
    assert gate.passed is not bundle_written
    assert gate.export_ok is (False if bundle_written else None)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("rollback", [False, True])
def test_recipe_distinguishes_post_route_drc_from_a_failed_repair(
    generate_design_mod, tmp_path, capsys, monkeypatch, rollback
):
    """A fully routed board with a failed repair and one with only DRC both exit 3."""
    from kicad_tools.cli import main, route_cmd

    pcb = tmp_path / "input.kicad_pcb"
    shutil.copyfile(Path(__file__).parent / "fixtures/projects/test_project.kicad_pcb", pcb)
    monkeypatch.setattr(route_cmd, "run_post_route_drc", lambda *a, **kw: (1, 0))
    monkeypatch.setattr(route_cmd, "_run_auto_fix", lambda *a, **kw: 3)
    args = [
        "route",
        str(pcb),
        "-o",
        str(tmp_path / "out.kicad_pcb"),
        "--no-optimize",
        "--no-sync-check",
        "--no-auto-pour",
        "--no-placement-feedback",
        "--oracle-rounds",
        "0",
        "--no-current-paths",
        "--no-auto-layers",
        "--format",
        "json",
    ]
    if rollback:
        args.append("--auto-fix")
    rc = main(args)
    stdout = capsys.readouterr().out
    assert rc == 3
    summary = json.loads(stdout)["summary"]
    assert summary["verdict"] == "failed"
    assert summary.get("failure_reason") == (None if rollback else "post_route_drc")
    assert (
        generate_design_mod._route_completed(subprocess.CompletedProcess(args, rc, stdout))
        is not rollback
    )


@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    ("layer_args", "drc_errors", "fix_result"),
    [
        pytest.param([], 1, None, id="default"),
        pytest.param(["--no-auto-layers"], 1, None, id="direct"),
        pytest.param(["--auto-layers", "--adaptive-rules"], 1, None, id="combined-failure"),
        pytest.param(["--no-auto-layers", "--adaptive-rules"], 1, None, id="adaptive-failure"),
        pytest.param(["--auto-layers", "--adaptive-rules"], 0, None, id="combined-clean"),
        pytest.param(["--no-auto-layers", "--adaptive-rules"], 0, None, id="adaptive-clean"),
        pytest.param([], 1, 0, id="default-repaired"),
        pytest.param(["--no-auto-layers"], 1, 0, id="direct-repaired"),
        pytest.param(["--adaptive-rules"], 1, 0, id="combined-repaired"),
        pytest.param(["--no-auto-layers", "--adaptive-rules"], 1, 0, id="adaptive-repaired"),
        pytest.param([], 1, 2, id="default-partially-repaired"),
    ],
)
def test_route_json_reports_verified_post_route_drc(
    tmp_path, capsys, monkeypatch, layer_args, drc_errors, fix_result
):
    """Report the final DRC verdict for the selected route in every layer/rule mode."""
    from kicad_tools.cli import main, route_cmd

    pcb = tmp_path / "input.kicad_pcb"
    shutil.copyfile(Path(__file__).parent / "fixtures/projects/test_project.kicad_pcb", pcb)
    monkeypatch.setattr(route_cmd, "run_post_route_drc", lambda *a, **kw: (drc_errors, 0))
    args = [
        "route",
        str(pcb),
        "-o",
        str(tmp_path / "out.kicad_pcb"),
        "--no-optimize",
        "--no-sync-check",
        "--no-auto-pour",
        "--no-placement-feedback",
        "--oracle-rounds",
        "0",
        "--no-current-paths",
        "--format",
        "json",
        *layer_args,
    ]
    if fix_result is not None:
        monkeypatch.setattr(route_cmd, "_run_auto_fix", lambda **kwargs: fix_result)
        args.append("--auto-fix")
    rc = main(args)
    doc = json.loads(capsys.readouterr().out)
    assert (tmp_path / "out.kicad_pcb").is_file()
    errors_remain = drc_errors > 0 and fix_result != 0
    if "--adaptive-rules" in layer_args:
        assert doc["exit_code"] == rc
        assert doc["verdict"] == ("failed" if errors_remain else "success")
    if not errors_remain:
        assert rc == 0 and "failure_reason" not in doc.get("summary", {})
        return
    summary = doc["summary"]
    assert rc == 3 and summary["verdict"] == "failed"
    assert summary["failure_reason"] == "post_route_drc"
    assert summary["nets_requested"] == summary["nets_routed"] > 0
    assert not summary["has_disconnected_islands"]


@pytest.mark.timeout(240)
def test_route_json_default_path_other_exit3_cause_omits_failure_reason(
    tmp_path, capsys, monkeypatch
):
    """Issue #10057: an ``--auto-fix`` rollback exits 3 on the default path without the key.

    ``summary.failure_reason = "post_route_drc"`` must stay exclusive to the
    DRC-only failure; the rollback exit 3 (issue #2852) is another cause, on
    the escalation path too.
    """
    from kicad_tools.cli import main, route_cmd

    pcb = tmp_path / "input.kicad_pcb"
    shutil.copyfile(Path(__file__).parent / "fixtures/projects/test_project.kicad_pcb", pcb)
    monkeypatch.setattr(route_cmd, "run_post_route_drc", lambda *a, **kw: (1, 0))
    monkeypatch.setattr(route_cmd, "_run_auto_fix", lambda *a, **kw: 3)
    args = [
        "route",
        str(pcb),
        "-o",
        str(tmp_path / "out.kicad_pcb"),
        "--no-optimize",
        "--no-sync-check",
        "--no-auto-pour",
        "--no-placement-feedback",
        "--oracle-rounds",
        "0",
        "--no-current-paths",
        "--auto-fix",
        "--format",
        "json",
    ]
    rc = main(args)
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert rc == 3
    assert summary["verdict"] == "failed"
    assert summary.get("failure_reason") is None
