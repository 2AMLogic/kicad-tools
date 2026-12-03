"""Mechanical stack-fit regressions through the public analysis command."""

import json
import math
import re
import shutil
from pathlib import Path

import pytest

from kicad_tools.cli.analyze_cmd import main

FIXTURE = Path(__file__).parent / "fixtures" / "stack_fit"


@pytest.fixture
def cavity(tmp_path):
    shutil.copytree(FIXTURE, tmp_path, dirs_exist_ok=True)
    return json.loads((tmp_path / "spec.json").read_text()), tmp_path / "spec.json"


def run_report(cavity, capsys):
    spec, path = cavity
    path.write_text(json.dumps(spec))
    assert main(["stack-fit", str(path), "--format", "json"]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("axis", "a", "b", "height", "gap"),
    [
        ("x", "outlet", "C33", 4.45, 0.05),
        ("y", "R6", "C1", 4.12, 0.38),
    ],
)
def test_flip_changes_limiting_installed_pair(cavity, capsys, axis, a, b, height, gap):
    spec, path = cavity
    spec["board_b"]["transform"]["flip_axis"] = axis
    inputs = {p: p.read_bytes() for p in path.parent.iterdir() if p != path}
    report = run_report(cavity, capsys)
    assert report["coverage"]["status"] == "complete"
    first = report["overlaps"][0]
    assert (first["a"]["reference"], first["b"]["reference"]) == (a, b)
    assert first["projection_a_mm"] == pytest.approx(height)
    assert first["projection_b_mm"] == 27.5
    assert first["gap_mm"] == pytest.approx(gap)
    assert all(p.read_bytes() == data for p, data in inputs.items())


def test_separated_tall_parts_and_negative_gap(cavity, capsys):
    spec, _ = cavity
    spec["face_to_face_mm"] = 1
    assert run_report(cavity, capsys)["overlaps"][0]["gap_mm"] < 0
    spec["board_b"]["transform"]["translate_mm"] = [300, 400]
    assert run_report(cavity, capsys)["overlaps"] == []


@pytest.mark.parametrize(
    ("left", "right", "left_radius"),
    [("circle", "circle", 10), ("wire", "circle", 4), ("wire", "wire", 10)],
)
@pytest.mark.parametrize("distance", [19.997, 20.001])
def test_round_envelopes_resolve_shallow_contacts(
    cavity, capsys, left, right, left_radius, distance
):
    spec, _ = cavity
    spec["face_to_face_mm"] = 10
    # Halfway between vertices of a 128-sided approximation of a 10 mm circle.
    angle = math.pi / 128
    offset = (distance * math.cos(angle), distance * math.sin(angle))
    right_radius = 20 - left_radius
    for side, kind, radius, flip, shift, direction in (
        ("board_a", left, left_radius, "none", [0, 0], -1),
        ("board_b", right, right_radius, "x", offset, 1),
    ):
        board = spec[side]
        board.update(pcb="lower.kicad_pcb", facing_surface="F.Cu", wires=[])
        board["transform"] = {"origin_mm": [94, 53], "flip_axis": flip, "translate_mm": shift}
        board["envelopes"] = [
            {
                "references": ["R6"],
                "shape": "circle",
                "radius_mm": radius,
                "projection_mm": 6 if kind == "circle" else 0,
            }
        ]
        if kind == "wire":
            # Each horizontal wire extends away from its opposing cap.
            board["wires"] = [
                {
                    "name": "lead",
                    "radius_mm": radius,
                    "samples": [[94, 53, 6 - radius], [94 + direction, 53, 6 - radius]],
                }
            ]
    report = run_report(cavity, capsys)
    assert report["coverage"]["status"] == "complete"
    if distance > 20:
        assert report["overlaps"] == []
    else:
        (pair,) = report["overlaps"]
        assert pair["gap_mm"] == pytest.approx(-2)
        assert math.dist(pair["xy_mm"], (0, 0)) <= left_radius
        assert math.dist(pair["xy_mm"], offset) <= right_radius


def test_improper_flip_is_invalid(cavity, capsys):
    spec, path = cavity
    spec["board_a"]["transform"]["flip_axis"] = "none"
    path.write_text(json.dumps(spec))
    assert main(["stack-fit", str(path), "--format", "json"]) == 1
    assert "flip_axis" in json.loads(capsys.readouterr().out)["error"]


def test_rigid_rotation_translation_and_segment_heights(cavity, capsys):
    spec, _ = cavity
    a, b = spec["board_a"], spec["board_b"]
    a["wires"] = [
        {
            "name": "formed",
            "frame": "board_3d",
            "gauge_awg": 16,
            "allowance_mm": 0.2,
            # y up, Z relative to F.Cu. These are 0, 0 and 10 mm outside B.Cu.
            "samples": [[104, -53, -1.6], [107, -53, -1.6], [113, -53, -1.6], [114, -53, -11.6]],
        }
    ]
    for board in (a, b):
        board["transform"].update(rotate_deg=90, translate_mm=[6, -3])
    (pair,) = run_report(cavity, capsys)["overlaps"]
    assert pair["projection_a_mm"] == pytest.approx(1.291 / 2 + 0.2)
    assert pair["xy_mm"] == pytest.approx([3, 2], abs=0.5)


def test_clipped_step_leads_preserve_xy_separation(cavity, capsys):
    from tests.test_package_envelope import write_radial_step

    spec, path = cavity
    a, b = spec["board_a"], spec["board_b"]
    a.update(wires=[], envelopes=[])
    r6 = path.parent / a["pcb"]
    r6.write_text(
        r6.read_text().replace("(at 94 53)", '(at 105 53 90) (model "${KIPRJMOD}/radial.step")')
    )
    model = path.parent / "radial.step"
    write_radial_step(model, height=40, tail=3, construction_point=True)
    # Pin axes rotate onto +/-Y. The tall body behind the board and the
    # space between the two projecting pins contribute no overlap.
    assert run_report(cavity, capsys)["overlaps"] == []
    b["transform"]["translate_mm"] = [0, 2.5]
    report = run_report(cavity, capsys)
    (row,) = report["overlaps"]
    assert row["projection_a_mm"] == pytest.approx(1.4)
    assert report["coverage"]["status"] == "complete"
    write_radial_step(model, height=40, tail=1.5)
    report = run_report(cavity, capsys)
    assert report["overlaps"] == []
    assert report["coverage"]["missing_models"] == []
    assert report["coverage"]["unbounded_leads"][0]["reference"] == "R6"


@pytest.mark.parametrize(("face", "y"), [("F.Cu", 1), ("B.Cu", -1)])
def test_model_placement_and_footprint_mirror(cavity, capsys, face, y):
    from kicad_tools.modelgen.step_writer import StepBox, write_boxes_step

    spec, path = cavity
    a, b = spec["board_a"], spec["board_b"]
    a.update(wires=[], envelopes=[], facing_surface=face)
    a["transform"] = {"flip_axis": "x" if face == "B.Cu" else "none"}
    pcb = path.parent / a["pcb"]
    # Unit cube, doubled in Z and translated +2 in model Y. The board
    # rotation moves that offset onto sheet X, with opposite signs by side.
    write_boxes_step(
        str(path.parent / "part.step"),
        [StepBox(-0.5, -0.5, 0.5, 0.5, 0, 1, (1, 1, 1))],
        product="part",
    )
    pcb.write_text(
        pcb.read_text()
        .replace('(layer "F.Cu")', f'(layer "{face}")')
        .replace(
            "(at 94 53)",
            '(at 20 10 90) (model "part.step" (scale (xyz 1 1 2)) (offset (xyz 0 2 1)))',
        )
    )
    # With rotation 90, sheet offset is -2 front and +2 back.
    b["transform"] = {
        "flip_axis": "x",
        "origin_mm": [105, 53],
        "translate_mm": [20 - 2 * y, -10 * y],
    }
    (row,) = run_report(cavity, capsys)["overlaps"]
    assert row["projection_a_mm"] == pytest.approx(3)
    assert row["a"]["reference"] == "R6"
    # A declared keepout away from the cell can supplement the STEP body
    # or replace its geometry entirely.
    a["envelopes"] = [
        {
            "references": ["R6"],
            "mode": "supplement",
            "shape": "rect",
            "size_mm": [1, 1],
            "center_mm": [50, 0],
            "projection_mm": 7,
        }
    ]
    assert run_report(cavity, capsys)["overlaps"] == [row]
    a["envelopes"][0]["mode"] = "replace"
    assert run_report(cavity, capsys)["overlaps"] == []


def test_nonportable_and_unreadable_models(cavity, capsys, monkeypatch):
    spec, path = cavity
    a, b = spec["board_a"], spec["board_b"]
    a["envelopes"].clear()
    b["envelopes"].clear()
    local = path.parent / "broken.step"
    local.write_text("not a STEP file")
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(path.parent))
    bank = path.parent / b["pcb"]
    bank.write_text(
        bank.read_text()
        .replace("(at 103 53)", '(at 103 53) (model "${KICAD10_3DMODEL_DIR}/broken.step")')
        .replace("(at 104 47)", '(at 104 47) (model "broken.step")')
    )
    coverage = run_report(cavity, capsys)["coverage"]
    assert coverage["status"] == "incomplete"
    reasons = {r["reference"]: r["reason"] for r in coverage["missing_models"]}
    assert set(reasons) == {"R6", "C1", "C33"}
    assert "non-portable" in reasons["C33"]
    assert "STEP" in reasons["C1"]
    assert [r["reference"] for r in coverage["unbounded_leads"]] == ["R6"]


def test_fitted_export_and_sidecar_recovery(cavity, capsys):
    from kicad_tools.pcb.reinforcement_sidecar import fitted_centerline_export, write_sidecar
    from kicad_tools.router.current_paths import dump_current_path_specs
    from tests.test_reinforcement_fitted_centerline import NET, _dogleg_board, _records, _spec

    pcb, plan = _dogleg_board()
    records = _records(pcb, plan)
    spec, path = cavity
    a, b = spec["board_a"], spec["board_b"]
    board_path = path.parent / a["pcb"]
    pcb.save(str(board_path))
    # The dogleg helper's connector footprints live only in memory; include
    # their actual pads in the on-disk board consumed by both recovery paths.
    ox, oy = pcb.board_origin
    connectors = "".join(
        f'(footprint "TH:Pad" (layer "F.Cu") (at {ox + x} {oy + y}) '
        f'(property "Reference" "{ref}") (pad "1" thru_hole circle (at 0 0) '
        f'(size 2 2) (drill 1) (layers "*.Cu" "*.Mask") (net 1 "{NET}")))'
        for ref, x, y in [("J1", 20, 20), ("J2", 100, 60)]
    )
    board_path.write_text(board_path.read_text().rstrip()[:-1] + connectors + ")")
    write_sidecar(board_path, records)
    current = board_path.with_suffix(".current_paths.json")
    current.write_text(json.dumps(dump_current_path_specs([_spec()])))
    doc = fitted_centerline_export(pcb, [_spec()], records)
    export_path = path.parent / "fitted.json"
    export_path.write_text(json.dumps(doc))
    a["envelopes"] = []
    a["wires"] = [{"net": NET, "projection_mm": 4, "allowance_mm": 0.2}]
    wire = doc["wires"][0]
    bend = wire["centerline"][1]
    a["transform"]["origin_mm"] = [bend["x"], bend["y"]]
    b["transform"]["origin_mm"] = [105, 53]
    before = {p: p.read_bytes() for p in path.parent.iterdir() if p != path}
    recovered = run_report(cavity, capsys)
    assert recovered["overlaps"][0]["projection_a_mm"] == pytest.approx(4.2)
    assert recovered["overlaps"][0]["a"]["reference"] == NET
    a["fitted_centerline_export"] = export_path.name
    assert run_report(cavity, capsys) == recovered
    a["wires"] = []
    assert "no height bound" in str(run_report(cavity, capsys)["coverage"]["unbounded_leads"])
    del a["fitted_centerline_export"]
    assert all(p.read_bytes() == data for p, data in before.items())
    current.unlink()
    assert "centreline unknown" in str(run_report(cavity, capsys)["coverage"]["unbounded_leads"])


def test_thickness_fallback_and_output_protection(cavity, capsys):
    spec, path = cavity
    board = path.parent / spec["board_a"]["pcb"]
    board.write_text(board.read_text().replace("(general (thickness 1.6))", ""))
    report = run_report(cavity, capsys)
    assert report["notes"] == ["controller: using default board thickness 1.6 mm"]
    before = board.read_bytes()
    out = path.parent / "alias"
    out.symlink_to(board)
    assert main(["stack-fit", str(path), "--output", str(out)]) == 1
    assert board.read_bytes() == before


def test_declared_rect_polygon_and_wire_file_formats(cavity, capsys):
    spec, path = cavity
    a, b = spec["board_a"], spec["board_b"]
    a["wires"][0].update(diameter_mm=2)
    del a["wires"][0]["radius_mm"]
    env = b["envelopes"][0]
    del env["radius_mm"]
    for contents in ("index,Y,X,Z\n1,53,105,3\n2,53,106,3\n", "105,53,3\n106,53,3\n"):
        (path.parent / "outlet.csv").write_text(contents)
        env.update(shape="rect", size_mm=[1, 1])
        assert run_report(cavity, capsys)["overlaps"][0]["gap_mm"] == pytest.approx(0.05)
    env.pop("size_mm")
    env.update(shape="polygon", points_mm=[[-1, -1], [1, -1], [0, 1]])
    assert run_report(cavity, capsys)["overlaps"][0]["gap_mm"] == pytest.approx(0.05)
    (path.parent / "outlet.csv").unlink()
    assert main(["stack-fit", str(path), "--format", "json"]) == 1
    assert "outlet.csv" in json.loads(capsys.readouterr().out)["error"]


def test_back_depth_stays_on_physical_back_after_turnover(cavity, capsys):
    spec, path = cavity
    board = spec["board_a"]
    board["facing_surface"] = "F.Cu"
    board["transform"]["flip_axis"] = "none"
    board["wires"][0]["allowance_mm"] = 0
    spec["board_b"]["transform"]["translate_mm"] = [0, -6]
    # The same XY is in front of a cell, but the CSV lives below B.Cu.
    assert run_report(cavity, capsys)["overlaps"] == []
    csv = path.parent / "outlet.csv"
    csv.write_text("x,y,z\n105,53,3\n106,53,3\n")
    (pair,) = run_report(cavity, capsys)["overlaps"]
    assert pair["projection_a_mm"] == 4


def test_tilted_ellipse_cut_through_the_laminate(tmp_path):
    from shapely.geometry import MultiPoint, Point

    from kicad_tools.validate.package_envelope import ModelTransform, projected_step_solids
    from tests.test_package_envelope import write_radial_step

    path = tmp_path / "tilted.step"
    write_radial_step(path, height=10)
    text = path.read_text()

    # An elliptical cylinder with radii 5 in X and 2 in Y. Turn its axis
    # onto Y. At the board face (1 mm through the radius-2 axis) the section
    # is 5*sqrt(1-1/4) mm wide on each side.
    text = re.sub(r"CIRCLE\('',(#\d+),5\.\)", r"ELLIPSE('',\1,5.,2.)", text)
    path.write_text(text)
    solids = projected_step_solids(path, ModelTransform(rotate=(90, 0, 0)), True, 1)
    points, height = max(solids, key=lambda s: s[1])
    assert height == pytest.approx(1)
    hull = MultiPoint(points).convex_hull
    assert hull.covers(Point(4.32, 5))
    assert not hull.covers(Point(4.35, 5))


def test_output_file_and_malformed_spec(cavity, capsys):
    spec, path = cavity
    out = path.parent / "report.json"
    assert main(["stack-fit", str(path), "--format", "json", "--output", str(out)]) == 0
    assert capsys.readouterr().out == ""
    assert json.loads(out.read_text())["overlaps"][0]["gap_mm"] == pytest.approx(0.05)
    spec["face_to_face_mm"] = -1
    path.write_text(json.dumps(spec))
    assert main(["stack-fit", str(path), "--format", "json"]) == 1
    assert "face_to_face_mm" in json.loads(capsys.readouterr().out)["error"]


def test_reports_all_pairs_in_gap_order(cavity, capsys):
    spec, _ = cavity
    spec["board_a"]["wires"].append(
        {"name": "sense", "samples": [[106, 47, 3], [107, 47, 3]], "gauge_awg": 24}
    )
    report = run_report(cavity, capsys)
    assert [(r["a"]["reference"], r["b"]["reference"]) for r in report["overlaps"]] == [
        ("outlet", "C33"),
        ("sense", "C1"),
    ]
    assert report["overlaps"][1]["projection_a_mm"] == pytest.approx(3.2553, abs=0.0001)


def test_opposite_site_with_explicit_bound_and_no_through_hole_attribute(cavity, capsys):
    spec, path = cavity
    pcb = path.parent / spec["board_a"]["pcb"]
    pcb.write_text(pcb.read_text().replace("through_hole", "smd").replace("thru_hole", "smd"))
    spec["board_b"]["transform"]["flip_axis"] = "y"
    (pair,) = run_report(cavity, capsys)["overlaps"]
    assert pair["a"]["reference"] == "R6"
    assert pair["gap_mm"] == pytest.approx(0.38)
    spec["board_a"]["envelopes"].clear()
    report = run_report(cavity, capsys)
    assert report["overlaps"] == []
    assert report["coverage"]["status"] == "complete"
