"""``F&B.Cu`` pads must be measured like pads naming both outer faces (Issue #12153)."""

import json
from types import SimpleNamespace

import pytest

from kicad_tools.cli import main
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.clearance import ClearanceRule, _pad_on_layer

SELECTOR = '"F&B.Cu"'
EXPLICIT = '"F.Cu" "B.Cu"'
VIA_UUID = "11111111-1111-4111-8111-111111111111"


def _track(layer: str) -> str:
    return f'(segment (start 8 10) (end 12 10) (width 0.2) (layer "{layer}") (net 2))'


def _via(x: float) -> str:
    return (
        f'(via (at {x} 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) '
        f'(uuid "{VIA_UUID}"))'
    )


def _fill(layer: str) -> str:
    pts = "(xy 8 8) (xy 12 8) (xy 12 12) (xy 8 12)"
    return (
        f'(zone (net 2) (net_name "VCC") (layer "{layer}") (hatch edge 0.5) '
        f"(connect_pads (clearance 0.2)) (min_thickness 0.2) (fill yes) "
        f'(polygon (pts {pts})) (filled_polygon (layer "{layer}") (pts {pts})))'
    )


def _write_board(path, pad_layers: str, copper: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""(kicad_pcb (version 20240108) (generator "test")
 (general (thickness 1.6))
 (paper "A4")
 (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)
  (44 "Edge.Cuts" user))
 (setup (pad_to_mask_clearance 0))
 (net 0 "") (net 1 "GND") (net 2 "VCC")
 (footprint "Test:Contact" (layer "F.Cu") (at 10 10)
  (property "Reference" "J1" (at 0 -2) (layer "F.SilkS"))
  (pad "1" connect rect (at 0 0) (size 1 2) (layers {pad_layers} "*.Mask") (net 1 "GND")))
 {copper}
)
""")
    return path


def _check(board, capsys):
    """Run ``kct check`` and return its exit code and location-free findings."""
    capsys.readouterr()
    code = main(
        ["check", str(board), "--mfr", "jlcpcb", "--only", "clearance,via_zone"]
        + ["--drc-only", "--allow-incomplete", "--format", "json"]
    )
    report = json.loads(capsys.readouterr().out)
    return code, sorted(
        (v["rule_id"], v["layer"], tuple(v["nets"]), tuple(v["items"]))
        for v in report["violations"]
    )


@pytest.mark.parametrize(
    ("copper", "expected"),
    [
        (_track("F.Cu"), [("clearance_pad_segment", "F.Cu")]),
        (_track("B.Cu"), [("clearance_pad_segment", "B.Cu")]),
        (_track("In1.Cu"), []),
        (_via(10), [("clearance_pad_via", "B.Cu"), ("clearance_pad_via", "F.Cu")]),
        (_fill("B.Cu"), [("clearance_pad_zone", "B.Cu")]),
        (_fill("In1.Cu"), []),
    ],
    ids=["track-front", "track-back", "track-inner", "via", "fill-back", "fill-inner"],
)
def test_check_reports_the_same_shorts_for_both_spellings(tmp_path, capsys, copper, expected):
    selector = _check(_write_board(tmp_path / "s" / "b.kicad_pcb", SELECTOR, copper), capsys)
    explicit = _check(_write_board(tmp_path / "e" / "b.kicad_pcb", EXPLICIT, copper), capsys)

    assert selector == explicit
    code, findings = selector
    assert [f[:2] for f in findings] == expected
    assert code == (2 if expected else 0)


def test_checked_via_move_refuses_the_short_and_writes_nothing(tmp_path, capsys):
    reports = []
    for name, pad_layers in (("s", SELECTOR), ("e", EXPLICIT)):
        board = _write_board(tmp_path / name / "b.kicad_pcb", pad_layers, _via(14))
        before = board.read_bytes()
        output = board.with_name("moved.kicad_pcb")
        capsys.readouterr()
        code = main(
            ["pcb", "move-via", str(board), "--at", "14", "10", "--to", "10", "10"]
            + ["--check", "-o", str(output), "--format", "json"]
        )
        assert code == 1
        assert not output.exists()
        assert board.read_bytes() == before
        reports.append(json.loads(capsys.readouterr().out)["check"])

    selector, explicit = reports
    assert selector == explicit
    assert selector["new_violations"] == 4
    assert sorted((v["rule_id"], v["layer"]) for v in selector["details"]) == [
        ("clearance_pad_via", "B.Cu"),
        ("clearance_pad_via", "F.Cu"),
        ("hole_clearance", "B.Cu"),
        ("hole_clearance", "F.Cu"),
    ]


@pytest.mark.parametrize(
    ("tokens", "on"),
    [
        (["F&B.Cu", "*.Mask"], {"F.Cu", "B.Cu"}),
        (["F&B.Cu", "In1.Cu"], {"F.Cu", "In1.Cu", "B.Cu"}),
        (["F.Cu", "F.Mask"], {"F.Cu"}),
        (["B.Cu"], {"B.Cu"}),
        (["*.Cu", "*.Mask"], {"F.Cu", "In1.Cu", "In2.Cu", "B.Cu"}),
        (["F.Paste"], set()),
        (["*.Mask"], set()),
        ([], set()),
    ],
)
def test_pad_membership_per_layer(tokens, on):
    pad = SimpleNamespace(layers=tokens)
    assert {n for n in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu") if _pad_on_layer(pad, n)} == on


def test_collector_keeps_selector_off_inner_layers_and_leaves_tokens_alone(tmp_path):
    pcb = PCB.load(_write_board(tmp_path / "b.kicad_pcb", SELECTOR, ""))
    counts = {
        layer.name: len(ClearanceRule()._collect_elements(pcb, layer.name))
        for layer in pcb.copper_layers
    }
    assert counts == {"F.Cu": 1, "In1.Cu": 0, "In2.Cu": 0, "B.Cu": 1}
    assert pcb.footprints[0].pads[0].layers == ["F&B.Cu", "*.Mask"]
