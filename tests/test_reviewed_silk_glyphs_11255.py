"""The Q10 reference and its pin-one triangle clear on the front Gerber."""

import json

import pytest

from kicad_tools.cli import main
from kicad_tools.validate.mask_copper_geometry import _resolve_native_python_command


def _fixture(board, triangle_y):
    points = " ".join(
        f"(xy {x} {y + triangle_y})" for x, y in [(-1.77, 2.21), (-2.01, 2.54), (-1.53, 2.54)]
    )
    board.write_text(f"""(kicad_pcb (version 20241229) (generator "pcbnew")
      (layers (0 "F.Cu" signal) (2 "B.Cu" signal)
              (37 "F.SilkS" user) (25 "Edge.Cuts" user))
      (gr_rect (start 100 60) (end 130 85) (stroke (width 0.05) (type default))
               (fill none) (layer "Edge.Cuts"))
      (footprint "Test:SOT89" (layer "F.Cu") (at 115 72 -90)
        (property "Reference" "Q10" (at -0.3 3.5 270) (layer "F.SilkS")
          (uuid "6b61f01e-5235-51e6-9063-ed9c41b2e3d4")
          (effects (font (size 1 1) (thickness 0.15))))
        (fp_poly (pts {points}) (stroke (width 0.15) (type solid))
          (fill yes) (layer "F.SilkS"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask"))))""")


def test_reviewed_ink_clears_triangle_and_refuses_real_contact(tmp_path, capsys, monkeypatch):
    if _resolve_native_python_command(None, tmp_path)[0] is None:
        pytest.skip("KiCad Python is needed to measure printed reference strokes")
    pcb, record = tmp_path / "q.kicad_pcb", tmp_path / "positions.json"
    _fixture(pcb, 0)
    assert main(["place-silk-refs", str(pcb), "--record-positions", str(record)]) == 0
    capsys.readouterr()
    args = [
        "place-silk-refs",
        str(pcb),
        "--restore-positions",
        str(record),
        "--clearance",
        "0.2",
        "--dry-run",
        "--format",
        "json",
    ]

    def check(expected_code, expected_status):
        before = pcb.read_bytes()
        assert main(args) == expected_code
        assert json.loads(capsys.readouterr().out)["restore"][0]["status"] == expected_status
        assert pcb.read_bytes() == before

    # Independent front plots place the strokes 0.387095 mm apart.
    check(0, "restored")
    _fixture(pcb, 0.65)
    check(1, "blocked")

    # When native measurement is unavailable the enclosing-box check still runs.
    _fixture(pcb, 0)

    def unavailable(*args):
        raise RuntimeError("no native geometry")

    monkeypatch.setattr("kicad_tools.validate.native_silk_text._native_shapes", unavailable)
    check(1, "blocked")


def test_missing_and_reused_library_field_ids_remain_separate(tmp_path):
    from kicad_tools.silkscreen.place_refs import SilkRefPlacer
    from kicad_tools.silkscreen.reviewed_refs import measured_reference_ink

    if _resolve_native_python_command(None, tmp_path)[0] is None:
        pytest.skip("KiCad Python is needed to measure printed reference strokes")
    board = tmp_path / "q.kicad_pcb"
    _fixture(board, 0)
    text = board.read_text()
    start = text.index('(footprint "Test:SOT89"')
    end = text.rfind(")")
    footprint = text[start:end]
    sibling = footprint.replace('"Q10"', '"Q11"').replace("115 72 -90", "120 72 -90")
    legacy = (
        sibling.replace('"Q11"', '"Q12"')
        .replace("120 72 -90", "125 72 -90")
        .replace('(uuid "6b61f01e-5235-51e6-9063-ed9c41b2e3d4")', "")
    )
    board.write_text(text[:end] + sibling + legacy + ")")
    original = board.read_bytes()
    shapes = measured_reference_ink(SilkRefPlacer(board), {})
    assert shapes.keys() == {"Q10", "Q11", "Q12"}
    assert shapes["Q10"].bounds[2] < shapes["Q11"].bounds[0]
    assert shapes["Q11"].bounds[2] < shapes["Q12"].bounds[0]
    assert board.read_bytes() == original
