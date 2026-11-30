"""Finished-width diagnostics on two straight escape traces between fixed lands."""

import json
from uuid import UUID

import pytest

from kicad_tools.creepage.finished_width import _physical, widen_tracks
from kicad_tools.schema.pcb import PCB


def uid(n):
    return str(UUID(int=n))


def channel_artwork(
    *,
    opening=0.950,
    pad_shift=0,
    second_layer="F.Cu",
    single=False,
    second_start=26,
    second_end=34,
    shape="rect",
    pad_extra="",
):
    rail_offset = (opening - 2 * 0.192) / 3 + 0.096
    rails = [(2, round(30 + rail_offset, 6), 26, 34, "F.Cu")]
    if not single:
        rails.append(
            (3, round(30 + opening - rail_offset, 6), second_start, second_end, second_layer)
        )
    tracks = [
        f"(segment (start {start} {y}) (end {end} {y}) (width 0.160) "
        f'(layer "{layer}") (net {net}) (uuid "{uid(net)}"))'
        for net, y, start, end, layer in rails
    ]
    nets = ("LOW", "A", "B", "HIGH")
    return "\n".join(
        [
            '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6))',
            '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))',
            '(setup (pad_to_mask_clearance 0)) (net 0 "")',
            *(f'(net {i} "{name}")' for i, name in enumerate(nets, start=1)),
            "(gr_rect (start 15 20) (end 50 40) (stroke (width 0.05) (type default)) "
            '(fill none) (layer "Edge.Cuts"))',
            '(footprint "Test:Channel" (layer "F.Cu") (at 30 30)',
            f'(uuid "{uid(10)}") (property "Reference" "U1" (at 0 0) (layer "F.Fab"))',
            '(pad "1" smd rect (at 0 -0.25) (size 6 0.50) (layers "F.Cu" "F.Mask") '
            f'(net 1 "LOW") (uuid "{uid(1)}"))',
            f'(pad "6" smd {shape} (at {pad_shift} {opening + 0.25}) (size 6 0.50) '
            f'(layers "F.Cu" "F.Mask") (net 4 "HIGH") (uuid "{uid(4)}") {pad_extra}))',
            *tracks,
            ")",
        ]
    )


def clearance(a, b, source, *, required=0.2, measured=0.1887):
    return {
        "type": "clearance",
        "description": f"Clearance violation (rule '{source}' clearance {required:.4f} mm; "
        f"actual {measured:.4f} mm)",
        "severity": "error",
        "items": [{"uuid": uid(a)}, {"uuid": uid(b)}],
    }


def native_report():
    return {
        "violations": [
            clearance(2, 1, "Lower pad"),
            clearance(3, 2, "Between tracks"),
            clearance(4, 3, "Upper pad"),
        ],
        "unconnected_items": [],
    }


def physical(tmp_path, report=None, **geometry):
    board = tmp_path / "channel.kicad_pcb"
    board.write_text(widen_tracks(channel_artwork(**geometry), 20))
    return _physical(
        native_report() if report is None else report,
        PCB.load(board),
        nominal_widths={uid(2): 0.160, uid(3): 0.160},
    )


def test_fixed_escape_group_keeps_native_members_and_resolves_each_rule(tmp_path):
    result = physical(tmp_path)
    assert not result["passed"]
    assert len(result["findings"]) == 3
    (group,) = result["finding_groups"]
    assert group["member_count"] == 3
    assert group["finding_indices"] == [0, 1, 2]
    proof = group["channel_deficit"]
    assert proof["layer"] == "F.Cu"
    assert [p["pad"] for p in proof["pads"]] == ["U1.1", "U1.6"]
    assert [r["uuid"] for r in proof["traces"]] == [uid(2), uid(3)]
    assert [r["nominal_width_mm"] for r in proof["traces"]] == [0.160, 0.160]
    assert [r["corner_width_mm"] for r in proof["traces"]] == [0.192, 0.192]
    assert [gap["source"] for gap in proof["gaps"]] == [
        "rule 'Lower pad'",
        "rule 'Between tracks'",
        "rule 'Upper pad'",
    ]
    assert proof["overlap_length_mm"] == pytest.approx(6)
    assert proof["cross_section_mm"] == [[30, 30], [30, 30.95]]
    assert proof["nominal_required_span_mm"] == pytest.approx(0.920)
    assert proof["required_span_mm"] == pytest.approx(0.984)
    assert proof["available_span_mm"] == pytest.approx(0.950)
    assert proof["deficit_mm"] == pytest.approx(0.034)


@pytest.mark.parametrize(
    "geometry",
    [
        {"pad_shift": 6.01},
        {"second_layer": "B.Cu"},
        {"single": True},
        {"opening": 1.050},
        {"second_start": 33, "second_end": 35},
        {"shape": "oval"},
        {"pad_extra": "(padstack (mode front_inner_back))"},
    ],
)
def test_unsupported_or_open_geometry_keeps_native_findings(tmp_path, geometry):
    result = physical(tmp_path, **geometry)
    assert not result.get("finding_groups")
    assert not result["passed"]
    assert len(result["findings"]) == 3


@pytest.mark.parametrize(
    "change", ["missing", "conflicting", "unknown", "excluded", "other measurement"]
)
def test_unresolved_rule_or_witness_stays_ungrouped(tmp_path, change):
    report = native_report()
    findings = report["violations"]
    if change == "missing":
        findings.pop()
    elif change == "conflicting":
        findings.append(clearance(1, 2, "Other rule", required=0.215))
    elif change == "unknown":
        findings[1]["description"] = "Clearance violation"
    elif change == "excluded":
        findings[1]["severity"] = "exclusion"
    else:
        findings[1] = clearance(2, 3, "Between tracks", measured=0.15)
    result = physical(tmp_path, report)
    assert not result.get("finding_groups")
    assert not result["passed"]
    assert len(result["findings"]) == len(findings)


def test_different_per_pair_thresholds_and_reversed_track_are_preserved(tmp_path):
    report = native_report()
    report["violations"][0] = clearance(2, 1, "Pad rule", required=0.215)
    report["violations"].append(dict(report["violations"][2]))
    (group,) = physical(tmp_path, report, second_start=34, second_end=26)["finding_groups"]
    assert group["member_count"] == 4
    proof = group["channel_deficit"]
    assert [r["required_clearance_mm"] for r in proof["gaps"]] == [0.215, 0.2, 0.2]
    assert proof["required_span_mm"] == pytest.approx(0.999)


def test_rotated_pad_channel_uses_sheet_coordinates_and_actual_common_interval(tmp_path):
    from kicad_tools.geometry.channel_deficit import channel_deficit_groups

    board = tmp_path / "rotated.kicad_pcb"
    # Rotate the footprint and tracks 90° in the KiCad sheet frame; stop the
    # second track at the centre of the pad instead of past the far pad end.
    source = channel_artwork().replace("(at 30 30)", "(at 30 30 90)")
    source = source.replace("(at 0 -0.25)", "(at 0 -0.25 90)").replace(
        "(at 0 1.2)", "(at 0 1.2 90)"
    )
    source = source.replace(
        "(start 26 30.284667) (end 34 30.284667)", "(start 30.284667 34) (end 30.284667 26)"
    )
    source = source.replace(
        "(start 26 30.665333) (end 34 30.665333)", "(start 30.665333 34) (end 30.665333 30)"
    )
    board.write_text(widen_tracks(source, 20))
    pcb = PCB.load(board)
    findings = _physical(native_report(), pcb)["findings"]
    (group,) = channel_deficit_groups(pcb, findings, {uid(2): 0.16, uid(3): 0.16})
    assert group["channel_deficit"]["cross_section_mm"] == [[30, 31.5], [30.95, 31.5]]
    assert group["channel_deficit"]["overlap_length_mm"] == 3.0


def test_public_native_width_report_proves_only_the_upper_channel(tmp_path, capsys):
    from kicad_tools.cli import main
    from kicad_tools.cli.kicad_toolchain import (
        PINNED_KICAD_VERSION,
        docker_fallback_enabled,
        version_number,
    )
    from kicad_tools.cli.runner import get_kicad_version

    if (
        not docker_fallback_enabled()
        and version_number(get_kicad_version()) != PINNED_KICAD_VERSION
    ):
        pytest.skip("native comparison requires pinned KiCad")
    board = tmp_path / "channel.kicad_pcb"
    board.write_text(channel_artwork())
    board.with_suffix(".kicad_pro").write_text("{}")
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "Escape clearance" (constraint clearance (min 0.2mm)))\n'
    )
    state = tmp_path / "idle.json"
    state.write_text('{"A": 0, "B": 0}')
    rc = main(["finished-width", str(board), "--pair", "A", "B", "--state", f"idle={state}"])
    output = capsys.readouterr()
    assert rc == 1, output.err
    nominal, upper = (json.loads(output.out)["cases"][stage] for stage in ("nominal", "upper"))
    assert nominal["physical"]["passed"]
    assert not nominal["physical"].get("finding_groups")
    assert not upper["physical"]["passed"]
    (group,) = upper["physical"]["finding_groups"]
    assert group["member_count"] == len(upper["physical"]["findings"]) == 3
    assert group["channel_deficit"]["deficit_mm"] == pytest.approx(0.034)
