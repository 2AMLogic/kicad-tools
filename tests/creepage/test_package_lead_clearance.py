"""Assembly package-lead air clearance for ``kct creepage`` (Issue #11438).

A board's copper can clear a creepage / clearance screen while the fitted
component's exposed leads sit closer through air.  The analytic control is
three parallel conductors at 5.45 mm pitch -- a 3.20 mm wide centre shoulder
and 2.20 mm wide outer shoulders, coplanar and centred on the pin axes -- so
the centre-to-neighbour air gap is ``5.45 - 3.20/2 - 2.20/2 = 2.75 mm`` while
the PCB lands keep a 3.65 mm copper gap.  A 3.20 mm creepage / 3.00 mm
clearance screen therefore passes the board and fails the leads.

The screen runs on a pure-Python STEP reader, so nothing here needs the
optional ``cadquery`` extra.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

import numpy as np
import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.cli.commands.creepage import run_creepage_command
from kicad_tools.cli.parser import create_parser
from kicad_tools.modelgen.step_writer import StepBox, format_header, write_boxes_step

pytestmark = pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")

PITCH = 5.45
LEAD_GAP = 2.75  # 5.45 - 3.20 / 2 - 2.20 / 2
# iec60664, PD 2, group IIIa, basic: 3.20 mm creepage and 3.00 mm clearance.
STANDARD = [
    "--standard",
    "iec60664",
    "--working-voltage",
    "320",
    "--pollution-degree",
    "2",
    "--material-group",
    "IIIa",
]
MODEL_REF = "${KIPRJMOD}/to247_leads.step"
NOTICE = (
    "assembly_clearance evaluates through-air distance between mapped conductor "
    "solids only; molded-package surface creepage requires separate evidence."
)

# The outline spans (100, 100) -> (140, 120); the loader reports coordinates
# relative to that corner, so the census witness frame has the footprint at
# ANCHOR and the lead faces 4.35 / 1.6 mm to either side of it.
ANCHOR = (20.0, 10.0)

_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_package_lead_clearance")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "OUTER1")
  (net 2 "HV_MID")
  (net 3 "OUTER2")
  (gr_line (start 100 100) (end 140 100) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 140 100) (end 140 120) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 140 120) (end 100 120) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 100 120) (end 100 100) (layer "Edge.Cuts") (width 0.1))
"""

_NETS = ("OUTER1", "HV_MID", "OUTER2")


def board_source(
    *,
    pad_w: float = 1.8,
    pad_dy: float = 0.0,
    layer: str = "F.Cu",
    at: tuple[float, float, float] = (120.0, 110.0, 0.0),
    model: str | None = MODEL_REF,
    model_scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> str:
    """Q1 with three pads on the 5.45 mm pitch; ``pad_w`` wide, so 5.45 - pad_w apart."""
    pads = "".join(
        f'    (pad "{i + 1}" smd rect (at {x:+.2f} {pad_dy:+.2f}) (size {pad_w} 2) '
        f'(layers "{layer}") (net {i + 1} "{net}"))\n'
        for i, (x, net) in enumerate(zip((-PITCH, 0.0, PITCH), _NETS, strict=True))
    )
    scale = " ".join(f"{v:g}" for v in model_scale)
    model_node = (
        ""
        if model is None
        else (
            f'    (model "{model}" (offset (xyz 0 0 0)) (scale (xyz {scale})) '
            f"(rotate (xyz 0 0 0)))\n"
        )
    )
    angle = f" {at[2]:g}" if at[2] else ""
    return (
        f"{_HEADER}"
        f'  (footprint "test:to247" (layer "{layer}") (at {at[0]:g} {at[1]:g}{angle})\n'
        '    (property "Reference" "Q1") (property "Value" "STW70N60DM2")\n'
        f"{pads}{model_node}  )\n)\n"
    )


def shoulders() -> list[StepBox]:
    """The coplanar control: 2.20 mm outer and 3.20 mm centre shoulders, z in [1, 2]."""
    return [
        StepBox(-PITCH - 1.1, -1.0, -PITCH + 1.1, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin1_shoulder"),
        StepBox(-1.6, -1.0, 1.6, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin2_shoulder"),
        StepBox(PITCH - 1.1, -1.0, PITCH + 1.1, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin3_shoulder"),
    ]


def stepped_leads() -> list[StepBox]:
    """The control plus a narrow shank under every shoulder, offset 0.4 mm below it."""
    boxes = shoulders()
    for i, x in enumerate((-PITCH, 0.0, PITCH), start=1):
        boxes.append(
            StepBox(x - 0.4, -0.5, x + 0.4, 0.5, 0.4, 1.4, (0.6, 0.6, 0.6), f"pin{i}_shank")
        )
    return boxes


def write_model(directory: Path, boxes: list[StepBox], name: str = "to247_leads.step") -> Path:
    path = directory / name
    write_boxes_step(
        str(path),
        boxes,
        product="to247_leads",
        description=["analytic control", "STW70N60DM2 fig. 19"],
    )
    return path


def declaration(pins: dict, *, basis: str = "nominal_step", **package: str) -> dict:
    entry = {
        "references": ["Q1"],
        "model": MODEL_REF,
        "geometry_basis": basis,
        "source": "ST STW70N60DM2 rev 4 fig. 19 / table 8 (analytic control)",
        "pin_solids": pins,
    }
    entry.update(package)
    if entry["model"] is None:
        del entry["model"]
    if entry["references"] is None:
        del entry["references"]
    return {"version": 1, "packages": [entry]}


ONE_SOLID_PER_PIN = {"1": "pin1_shoulder", "2": "pin2_shoulder", "3": "pin3_shoulder"}


def _run(argv: list[str]) -> int:
    return run_creepage_command(create_parser().parse_args(argv))


def _setup(
    tmp_path: Path, board: str, decl: dict | None, *, boxes=None, **kwargs
) -> tuple[Path, Path]:
    directory = tmp_path / "board"
    directory.mkdir(exist_ok=True)
    pcb = directory / "board.kicad_pcb"
    pcb.write_text(board)
    if boxes is None:
        boxes = shoulders()
    write_model(directory, boxes)
    leads = directory / "leads.json"
    if decl is not None:
        leads.write_text(json.dumps(decl))
    return pcb, leads


def _json_run(tmp_path: Path, capsys, board: str, decl: dict | None, *extra: str, **kwargs):
    pcb, leads = _setup(tmp_path, board, decl, **kwargs)
    argv = ["creepage", str(pcb), "--format", "json", *extra]
    if decl is not None:
        argv += ["--package-leads", str(leads)]
    rc = _run(argv)
    captured = capsys.readouterr()
    return rc, captured


def _rows(payload: dict) -> dict[tuple[str, str], dict]:
    return {
        (r["pin_pair"][0], r["pin_pair"][1]): r for r in payload["assembly_clearance"]["pin_pairs"]
    }


# ---------------------------------------------------------------------------
# The reproducible control: copper passes, leads fail
# ---------------------------------------------------------------------------


def test_leads_fail_a_screen_the_copper_passes(tmp_path, capsys):
    """3.65 mm lands pass 3.20 / 3.00; the 2.75 mm lead gap fails it -> exit 1."""
    rc, out = _json_run(tmp_path, capsys, board_source(), declaration(ONE_SOLID_PER_PIN), *STANDARD)
    payload = json.loads(out.out)
    assert rc == 1
    assert payload["passed"] is False
    assert payload["gate_passed"] is False
    assert payload["board_passed"] is True
    copper = [p for p in payload["pairs"] if p["kind"] == "conductor"]
    assert len(copper) == 2 and all(p["pass"] for p in copper)
    assert all(p["clearance_mm"] == pytest.approx(3.65) for p in copper)

    assembly = payload["assembly_clearance"]
    assert assembly["basis"] == NOTICE
    assert assembly["status"] == "fail"
    assert (
        assembly["assessed_count"],
        assembly["failing_count"],
        assembly["unassessed_count"],
    ) == (2, 2, 0)
    rows = _rows(payload)
    assert set(rows) == {("1", "2"), ("2", "3")}
    for key, (net_a, net_b) in (
        (("1", "2"), ("OUTER1", "HV_MID")),
        (("2", "3"), ("HV_MID", "OUTER2")),
    ):
        row = rows[key]
        assert row["footprint"] == "Q1"
        assert row["nets"] == [net_a, net_b]
        # The derived through-air clearance governs, not the 3.20 mm creepage.
        assert row["applicable_clearance_mm"] == pytest.approx(3.0)
        assert row["clearance_source"] == "derived"
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert row["margin_mm"] == pytest.approx(LEAD_GAP - 3.0, abs=1e-4)
        assert row["status"] == "fail" and row["pass"] is False
        assert (row["solid_a"], row["solid_b"]) == (
            f"pin{key[0]}_shoulder",
            f"pin{key[1]}_shoulder",
        )
    # Witness points: the facing lead faces, 2.75 mm apart, 1 mm above the copper.
    for key, (x_a, x_b) in ((("1", "2"), (15.65, 18.4)), (("2", "3"), (21.6, 24.35))):
        a, b = rows[key]["point_a_mm"], rows[key]["point_b_mm"]
        assert (a[0], b[0]) == pytest.approx((x_a, x_b))
        assert a[2] == pytest.approx(1.0) and b[2] == pytest.approx(1.0)
        assert abs(a[1] - ANCHOR[1]) == pytest.approx(1.0) and a[1] == b[1]
        assert math.dist(a, b) == pytest.approx(LEAD_GAP, abs=1e-4)
    model = rows[("1", "2")]["model"]
    digest = hashlib.sha256((tmp_path / "board" / "to247_leads.step").read_bytes()).hexdigest()
    assert model == {
        "path": MODEL_REF,
        "sha256": digest,
        "geometry_basis": "nominal_step",
        "description": "analytic control; STW70N60DM2 fig. 19",
        "source": "ST STW70N60DM2 rev 4 fig. 19 / table 8 (analytic control)",
    }


def test_table_states_the_basis_and_keeps_the_verdicts_apart(tmp_path, capsys):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD])
    out = capsys.readouterr().out
    assert rc == 1
    assert "PASS: all 3 pair(s) clear" in out
    assert "Assembly clearance  (exposed package leads, through-air)" in out
    assert f"NOTE: {NOTICE}" in out
    assert (
        "Board copper: PASS  |  Assembly: FAIL  (2 failing, 2 assessed, 0 unassessed of 2 pin pair(s))"
        in out
    )
    lead_rows = [ln for ln in out.splitlines() if ln.startswith("Q1 ")]
    assert len(lead_rows) == 2
    for ln, pins in zip(lead_rows, ("1-2", "2-3"), strict=True):
        assert pins in ln and "3.000   2.750   -0.250 nominal_step       FAIL" in ln
        assert "shoulder ->" in ln
    assert "Model: ${KIPRJMOD}/to247_leads.step  sha256 " in out
    assert "FAIL: 2 assessed package pin pair(s) fall below their clearance" in out


def test_witness_option_prints_the_closest_points(tmp_path, capsys):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), "--min", "3.0", "--witness"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "[15.650," in out and " -> 18.400," in out
    assert "24.350," in out


@pytest.mark.parametrize(
    ("clearance", "status", "rc_exit"), [("3.0", "fail", 1), ("2.5", "pass", 0)]
)
def test_min_only_mode_screens_against_the_manual_minimum(
    tmp_path, capsys, clearance, status, rc_exit
):
    rc, out = _json_run(
        tmp_path, capsys, board_source(), declaration(ONE_SOLID_PER_PIN), "--min", clearance
    )
    payload = json.loads(out.out)
    assert rc == rc_exit
    assert payload["passed"] is (status == "pass")
    assert payload["board_passed"] is True
    assembly = payload["assembly_clearance"]
    assert assembly["status"] == status
    for row in assembly["pin_pairs"]:
        assert row["applicable_clearance_mm"] == pytest.approx(float(clearance))
        assert row["clearance_source"] == "manual (--min)"
        assert row["status"] == status
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)


def test_wide_leads_pass_the_screen(tmp_path, capsys):
    """2.00 mm shoulders leave 5.45 - 2.00 = 3.45 mm: above the 3.00 mm clearance."""
    boxes = [
        StepBox(-PITCH - 1.0, -1.0, -PITCH + 1.0, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin1_shoulder"),
        StepBox(-1.0, -1.0, 1.0, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin2_shoulder"),
        StepBox(PITCH - 1.0, -1.0, PITCH + 1.0, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "pin3_shoulder"),
    ]
    rc, out = _json_run(
        tmp_path, capsys, board_source(), declaration(ONE_SOLID_PER_PIN), *STANDARD, boxes=boxes
    )
    payload = json.loads(out.out)
    assert rc == 0
    assert payload["passed"] is True and payload["gate_passed"] is True
    assert payload["assembly_clearance"]["status"] == "pass"
    assert all(
        r["air_clearance_mm"] == pytest.approx(3.45)
        for r in payload["assembly_clearance"]["pin_pairs"]
    )


def test_waiving_same_footprint_copper_does_not_waive_the_leads(tmp_path, capsys):
    """2.60 mm lands (2.85 mm apart) fail the copper rows; the waiver cannot reach the leads."""
    board = board_source(pad_w=2.6)
    _, out = _json_run(
        tmp_path, capsys, board, declaration(ONE_SOLID_PER_PIN), *STANDARD, "--waive-same-footprint"
    )
    payload = json.loads(out.out)
    waived_copper = [p for p in payload["pairs"] if p["kind"] == "conductor"]
    assert all(p["waived"] for p in waived_copper)
    assert payload["board_passed"] is False  # the raw copper verdict
    assert payload["gate_passed"] is False  # the copper is waived, the leads are not
    assert payload["passed"] is False
    assert payload["assembly_clearance"]["failing_count"] == 2


# ---------------------------------------------------------------------------
# Invariance: shanks below the shoulders, lands moved
# ---------------------------------------------------------------------------


def test_shanks_below_the_shoulders_and_moved_lands_leave_the_gap(tmp_path, capsys):
    pins = {str(i): [f"pin{i}_shoulder", f"pin{i}_shank"] for i in (1, 2, 3)}
    board = board_source(pad_w=2.0, pad_dy=0.5)
    rc, out = _json_run(
        tmp_path, capsys, board, declaration(pins), *STANDARD, boxes=stepped_leads()
    )
    payload = json.loads(out.out)
    assert rc == 1 and payload["board_passed"] is True
    rows = _rows(payload)
    for key in (("1", "2"), ("2", "3")):
        assert rows[key]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert rows[key]["solid_a"] == f"pin{key[0]}_shoulder"
        assert rows[key]["solid_b"] == f"pin{key[1]}_shoulder"
    copper = [p for p in payload["pairs"] if p["kind"] == "conductor"]
    assert all(p["clearance_mm"] == pytest.approx(3.45) for p in copper)


@pytest.mark.parametrize(
    ("layer", "at"),
    [
        ("F.Cu", (120.0, 110.0, 0.0)),
        ("F.Cu", (120.0, 110.0, 90.0)),
        ("F.Cu", (120.0, 110.0, 270.0)),
        ("B.Cu", (120.0, 110.0, 0.0)),
        ("B.Cu", (120.0, 110.0, 180.0)),
    ],
    ids=["fcu", "fcu-rot90", "fcu-rot270", "bcu", "bcu-rot180"],
)
def test_placement_preserves_the_gap_and_places_the_witnesses(tmp_path, capsys, layer, at):
    rc, out = _json_run(
        tmp_path,
        capsys,
        board_source(layer=layer, at=at),
        declaration(ONE_SOLID_PER_PIN),
        *STANDARD,
    )
    payload = json.loads(out.out)
    assert rc == 1 and payload["assembly_clearance"]["failing_count"] == 2
    rows = _rows(payload)
    for row in rows.values():
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert math.dist(a, b) == pytest.approx(LEAD_GAP, abs=1e-4)
        # A rigid placement: the midpoints keep their distance from the anchor
        # (the facing faces sit at -4.35 and -1.6 mm, the y offset is +-1 mm),
        # and the leads stay on the footprint's own side of the board.
        mid = [(a[i] + b[i]) / 2 for i in range(2)]
        assert math.hypot(mid[0] - ANCHOR[0], mid[1] - ANCHOR[1]) == pytest.approx(
            math.hypot(2.975, 1.0), abs=1e-4
        )
        assert a[2] == pytest.approx(1.0 if layer == "F.Cu" else -1.0)
        assert b[2] == pytest.approx(1.0 if layer == "F.Cu" else -1.0)


# ---------------------------------------------------------------------------
# STEP assemblies place the same solids through ITEM_DEFINED_TRANSFORMATION
# ---------------------------------------------------------------------------


def write_assembly_step(
    path: Path, boxes: list[StepBox], placements: list[np.ndarray | None], style: str
) -> None:
    """A one-level STEP assembly: each box is its own part, placed by an occurrence.

    ``style="direct"`` relates each part's own geometry representation to the
    root (how Unigraphics/Theorem exporters write it); ``style="occurrence"``
    adds a per-occurrence representation linked to the part by a plain
    relationship (the OCCT layout).  Per ISO 10303-43 the first transform item
    lies in the child's frame and the second in the parent's, so the placement
    is applied to the child.
    """
    from kicad_tools.modelgen.step_writer import _box_solid, _Data, _r, _s

    d = _Data()
    app = d.add("APPLICATION_CONTEXT('core data for automotive mechanical design processes')")
    d.add(
        f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#{app})"
    )
    pctx = d.add(f"PRODUCT_CONTEXT('',#{app},'mechanical')")
    pdctx = d.add(f"PRODUCT_DEFINITION_CONTEXT('part definition',#{app},'design')")
    mm = d.add("( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )")
    rad = d.add("( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) )")
    sr = d.add("( NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT() )")
    unc = d.add(
        f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-07),#{mm},"
        "'distance_accuracy_value','confusion accuracy')"
    )
    ctx = d.add(
        f"( GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#{unc})) "
        f"GLOBAL_UNIT_ASSIGNED_CONTEXT((#{mm},#{rad},#{sr})) "
        "REPRESENTATION_CONTEXT('Context #1','3D Context') )"
    )

    def axis(origin, z=(0.0, 0.0, 1.0), x=(1.0, 0.0, 0.0)) -> int:
        p = d.add(f"CARTESIAN_POINT('',({_r(origin[0])},{_r(origin[1])},{_r(origin[2])}))")
        dz = d.add(f"DIRECTION('',({_r(z[0])},{_r(z[1])},{_r(z[2])}))")
        dx = d.add(f"DIRECTION('',({_r(x[0])},{_r(x[1])},{_r(x[2])}))")
        return d.add(f"AXIS2_PLACEMENT_3D('',#{p},#{dz},#{dx})")

    def product(name: str) -> int:
        prod = d.add(f"PRODUCT({_s(name)},{_s(name)},'',(#{pctx}))")
        d.add(f"PRODUCT_RELATED_PRODUCT_CATEGORY('part',$,(#{prod}))")
        pdf = d.add(f"PRODUCT_DEFINITION_FORMATION('','',#{prod})")
        return d.add(f"PRODUCT_DEFINITION('design','',#{pdf},#{pdctx})")

    root_pdef = product("to247_leads")
    root_rep = d.add(f"SHAPE_REPRESENTATION('',(#{axis((0.0, 0.0, 0.0))}),#{ctx})")
    root_pds = d.add(f"PRODUCT_DEFINITION_SHAPE('','',#{root_pdef})")
    d.add(f"SHAPE_DEFINITION_REPRESENTATION(#{root_pds},#{root_rep})")

    for index, (box, placement) in enumerate(zip(boxes, placements, strict=True), start=1):
        pdef = product(box.name)
        solid = _box_solid(d, box)
        geom_rep = d.add(
            f"ADVANCED_BREP_SHAPE_REPRESENTATION({_s(box.name)},(#{axis((0.0, 0.0, 0.0))},#{solid}),#{ctx})"
        )
        pds = d.add(f"PRODUCT_DEFINITION_SHAPE('','',#{pdef})")
        d.add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds},#{geom_rep})")
        nauo = d.add(
            f"NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO{index}','{box.name}','',#{root_pdef},#{pdef},$)"
        )
        pds_nauo = d.add(f"PRODUCT_DEFINITION_SHAPE('occurrence','',#{nauo})")
        item_1 = axis((0.0, 0.0, 0.0))
        if placement is None:
            item_2 = axis((0.0, 0.0, 0.0))
        else:
            rotation, offset = placement[:3, :3], placement[:3, 3]
            item_2 = axis(
                tuple(float(c) for c in offset),
                tuple(float(c) for c in rotation @ np.array([0.0, 0.0, 1.0])),
                tuple(float(c) for c in rotation @ np.array([1.0, 0.0, 0.0])),
            )
        idt = d.add(f"ITEM_DEFINED_TRANSFORMATION('','',#{item_1},#{item_2})")
        child = geom_rep
        if style == "occurrence":
            child = d.add(f"SHAPE_REPRESENTATION('',(#{item_1}),#{ctx})")
            d.add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds_nauo},#{child})")
            d.add(f"SHAPE_REPRESENTATION_RELATIONSHIP('','',#{geom_rep},#{child})")
        rrwt = d.add(
            f"( REPRESENTATION_RELATIONSHIP('','{box.name}',#{child},#{root_rep}) "
            f"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#{idt}) "
            "SHAPE_REPRESENTATION_RELATIONSHIP() )"
        )
        d.add(f"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#{rrwt},#{pds_nauo})")

    path.write_text(
        "ISO-10303-21;\n"
        + format_header(path.name, ["analytic control assembly"], system="kicad-tools test")
        + "DATA;\n"
        + d.render()
        + "ENDSEC;\nEND-ISO-10303-21;\n"
    )


def _raised(dz: float) -> np.ndarray:
    matrix = np.eye(4)
    matrix[2, 3] = dz
    return matrix


@pytest.mark.parametrize("style", ["direct", "occurrence"])
def test_step_assembly_places_the_leads_like_a_flat_part(tmp_path, capsys, style):
    """Same 2.75 mm gaps; the raised centre lead meets its neighbours at z = 2 only."""
    directory = tmp_path / "board"
    directory.mkdir()
    pcb = directory / "board.kicad_pcb"
    pcb.write_text(board_source())
    # A wrong transform direction would drop the centre lead to z in [0, 1]
    # instead of raising it to [2, 3], moving the meeting plane to z = 1.
    write_assembly_step(
        directory / "to247_leads.step", shoulders(), [None, _raised(1.0), None], style
    )
    leads = directory / "leads.json"
    leads.write_text(json.dumps(declaration(ONE_SOLID_PER_PIN)))
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["board_passed"] is True
    rows = _rows(payload)
    assert set(rows) == {("1", "2"), ("2", "3")}
    for key in (("1", "2"), ("2", "3")):
        row = rows[key]
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert row["point_a_mm"][2] == pytest.approx(2.0) and row["point_b_mm"][2] == pytest.approx(
            2.0
        )
        assert (row["solid_a"], row["solid_b"]) == (
            f"pin{key[0]}_shoulder",
            f"pin{key[1]}_shoulder",
        )
    assert rows[("1", "2")]["model"]["description"] == "analytic control assembly"


def test_assembly_direction_is_read_from_the_transform_items(tmp_path):
    """ISO 10303-43: item_1 is in rep_1's (child's) frame, item_2 in rep_2's (parent's)."""
    from kicad_tools.creepage.package_leads import _place_solid, load_step_model

    path = tmp_path / "asm.step"
    boxes = [StepBox(-0.5, -0.5, 0.5, 0.5, 0.0, 1.0, (0.5, 0.5, 0.5), "lead")]
    write_assembly_step(path, boxes, [_raised(7.0)], "direct")
    model = load_step_model(path)
    assert model.problem is None and len(model.solids) == 1
    placed = _place_solid(*model.solids[0])
    assert placed.lo[2] == pytest.approx(7.0) and placed.hi[2] == pytest.approx(8.0)


# ---------------------------------------------------------------------------
# Exact polyhedral distance: never vertex-only, 0.0 on crossing or containment
# ---------------------------------------------------------------------------


def _placed(tmp_path: Path, boxes: list[StepBox], index: int):
    from kicad_tools.creepage.package_leads import _place_solid, load_step_model

    model = load_step_model(write_model(tmp_path, boxes))
    return _place_solid(*model.solids[index])


def test_distance_is_exact_on_face_and_edge_interiors(tmp_path):
    from kicad_tools.creepage.package_leads import _solid_distance

    # Two bars crossing in projection: the closest points lie inside the top
    # face of the first and the bottom face of the second, 1.0 mm apart.  The
    # nearest vertex pair is sqrt(0.5^2 + 0.5^2 + 1^2) = 1.22 mm away.
    low = StepBox(0.0, -0.5, 10.0, 0.5, 0.0, 1.0, (0.5, 0.5, 0.5), "low")
    high = StepBox(4.5, 0.0, 5.5, 10.0, 2.0, 3.0, (0.5, 0.5, 0.5), "high")
    distance, point_a, point_b = _solid_distance(
        _placed(tmp_path, [low, high], 0), _placed(tmp_path, [low, high], 1)
    )
    assert distance == pytest.approx(1.0, abs=1e-9)
    assert math.dist(point_a, point_b) == pytest.approx(1.0, abs=1e-9)
    assert point_a[2] == pytest.approx(1.0) and point_b[2] == pytest.approx(2.0)
    assert 0.0 < point_a[0] < 10.0 and -0.5 < point_a[1] < 0.5  # inside the low bar's top face
    assert 4.5 <= point_b[0] <= 5.5 and -10.0 <= point_b[1] <= 0.0  # on the high bar's bottom face


@pytest.mark.parametrize(
    ("bounds_a", "bounds_b", "gap"),
    [
        ((0, 0, 10, 10, 0, 10), (3, -8, 5, 18, 12.75, 13.75), 2.75),
        ((-6, -0.9, 6, 0.9, 0, 2), (-0.7, -5.1, 0.7, 5.1, 1, 3), 0.0),
        ((-0.7, -5.1, 0.7, 5.1, 1, 3), (-6, -0.9, 6, 0.9, 0, 2), 0.0),
    ],
    ids=["overlapping-projections", "piercing", "piercing-reversed"],
)
def test_edge_geometry_fails_screen_with_exact_witnesses(tmp_path, capsys, bounds_a, bounds_b, gap):
    boxes = [
        StepBox(*bounds, (0.5, 0.5, 0.5), ONE_SOLID_PER_PIN[str(i)])
        for i, bounds in enumerate([bounds_a, bounds_b, (40, 40, 41, 41, 0, 1)], start=1)
    ]
    rc, out = _json_run(
        tmp_path, capsys, board_source(), declaration(ONE_SOLID_PER_PIN), *STANDARD, boxes=boxes
    )
    payload = json.loads(out.out)
    assert rc == 1 and payload["assembly_clearance"]["failing_count"] == 1
    row = _rows(payload)["1", "2"]
    assert row["status"] == "fail" and row["air_clearance_mm"] == pytest.approx(gap)
    assert math.dist(row["point_a_mm"], row["point_b_mm"]) == pytest.approx(gap)


@pytest.mark.parametrize(
    ("other", "why"),
    [
        (StepBox(9.0, -0.5, 11.0, 0.5, 0.5, 1.5, (0.5, 0.5, 0.5), "crossing"), "edges cross faces"),
        (StepBox(3.0, -0.25, 4.0, 0.25, 0.25, 0.75, (0.5, 0.5, 0.5), "inside"), "fully contained"),
    ],
    ids=["crossing", "contained"],
)
def test_touching_solids_measure_zero(tmp_path, other, why):
    from kicad_tools.creepage.package_leads import _solid_distance

    base = StepBox(0.0, -0.5, 10.0, 0.5, 0.0, 1.0, (0.5, 0.5, 0.5), "base")
    distance, point_a, point_b = _solid_distance(
        _placed(tmp_path, [base, other], 0), _placed(tmp_path, [base, other], 1)
    )
    assert distance == pytest.approx(0.0, abs=1e-9), why
    assert math.dist(point_a, point_b) == pytest.approx(0.0, abs=1e-9)


# ---------------------------------------------------------------------------
# Unassessed: a termination that cannot be measured is never a pass
# ---------------------------------------------------------------------------


def _unassessed(tmp_path, capsys, board: str, decl: dict | None, *extra: str, **kwargs):
    rc, out = _json_run(tmp_path, capsys, board, decl, *extra, **kwargs)
    payload = json.loads(out.out)
    return rc, payload


def test_no_declaration_reports_every_audited_pin_pair_unassessed(tmp_path, capsys):
    rc, payload = _unassessed(
        tmp_path, capsys, board_source(), None, *STANDARD, "--assembly-clearance"
    )
    assert rc == 0  # nothing failed, but nothing was verified either
    assert payload["passed"] is True and payload["board_passed"] is True
    assembly = payload["assembly_clearance"]
    assert assembly["status"] == "unassessed"
    assert (
        assembly["assessed_count"],
        assembly["failing_count"],
        assembly["unassessed_count"],
    ) == (0, 0, 2)
    for row in assembly["pin_pairs"]:
        assert row["status"] == "unassessed" and row["pass"] is None
        assert row["reason"] == "missing_pin_assignments"
        assert row["air_clearance_mm"] is None and row["margin_mm"] is None
        assert "model" not in row


@pytest.mark.parametrize(
    ("decl", "board", "boxes", "reason"),
    [
        (declaration({"1": "pin1_shoulder", "2": "pin2_shoulder"}), board_source(), None, None),
        (
            declaration({"1": "pin1_shoulder", "2": "pin1_shoulder", "3": "pin3_shoulder"}),
            board_source(),
            None,
            "single_fused_solid",
        ),
        (
            declaration({"1": "fused", "2": "fused", "3": "fused"}),
            board_source(),
            [StepBox(-PITCH - 1.1, -1.0, PITCH + 1.1, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "fused")],
            "single_fused_solid",
        ),
        (declaration(ONE_SOLID_PER_PIN), board_source(model=None), None, "no_model"),
        (
            declaration(ONE_SOLID_PER_PIN, model=None),
            board_source(model="${KICAD10_3DMODEL_DIR}/x.step"),
            None,
            "non_portable_model",
        ),
        (
            declaration(ONE_SOLID_PER_PIN, model="${KIPRJMOD}/absent.step"),
            board_source(model="${KIPRJMOD}/absent.step"),
            None,
            "model_missing",
        ),
    ],
    ids=["partial", "shared-solid", "one-solid", "no-model", "host-library", "missing-file"],
)
def test_unmeasurable_terminations_carry_a_reason(tmp_path, capsys, decl, board, boxes, reason):
    rc, payload = _unassessed(tmp_path, capsys, board, decl, *STANDARD, boxes=boxes)
    rows = _rows(payload)
    assert payload["board_passed"] is True
    if reason is None:  # partial: pin 3 has no assignment, so only (2, 3) is unassessed
        assert rc == 1 and payload["assembly_clearance"]["status"] == "fail"
        assert rows["1", "2"]["status"] == "fail"
        assert rows["1", "2"]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert rows["2", "3"]["reason"] == "missing_pin_assignments"
        assert payload["assembly_clearance"]["failing_count"] == 1
        return
    assert rc == 0  # nothing measured fell below its clearance
    assert payload["assembly_clearance"]["status"] == "unassessed"
    for row in rows.values():
        assert row["status"] == "unassessed" and row["reason"] == reason
        assert row["air_clearance_mm"] is None and row["pass"] is None


def test_conversion_based_length_context_is_unassessed(tmp_path, capsys):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    step = pcb.parent / "to247_leads.step"
    text = step.read_text()
    context = re.search(r"GLOBAL_UNIT_ASSIGNED_CONTEXT\(\((#\d+),", text)
    assert context is not None
    mm = context[1]
    text = text.replace(context[0], "GLOBAL_UNIT_ASSIGNED_CONTEXT((#99002,")
    mil = (
        f"#99001=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(0.0254),{mm});\n"
        "#99002=(CONVERSION_BASED_UNIT('MIL',#99001) LENGTH_UNIT() NAMED_UNIT(*));\n"
    )
    step.write_text(text.replace("DATA;\n", "DATA;\n" + mil))
    rc = _run(
        ["creepage", str(pcb), "--package-leads", str(leads), "--min", "2", "--format", "json"]
    )
    rows = _rows(json.loads(capsys.readouterr().out))
    assert rc == 0 and rows
    for row in rows.values():
        assert row["reason"] == "model_unreadable" and row["air_clearance_mm"] is None
        assert "millimetre" in row["detail"]


def test_portable_override_uses_library_model_placement(tmp_path, capsys):
    board = board_source(model="${KICAD10_3DMODEL_DIR}/TO247.step").replace(
        "(offset (xyz 0 0 0))", "(offset (xyz 0 0 7))"
    )
    rc, out = _json_run(tmp_path, capsys, board, declaration(ONE_SOLID_PER_PIN), *STANDARD)
    payload = json.loads(out.out)
    assert rc == 1 and payload["assembly_clearance"]["failing_count"] == 2
    for row in _rows(payload).values():
        assert row["model"]["path"] == MODEL_REF
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP)
        assert row["point_a_mm"][2] == row["point_b_mm"][2] == pytest.approx(8.0)


def test_unreadable_and_curved_models_are_unassessed(tmp_path, capsys):
    directory = tmp_path / "board"
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    step = directory / "to247_leads.step"

    step.write_text("this is not a STEP file\n")
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    rows = _rows(payload)
    assert all(r["reason"] == "model_unreadable" for r in rows.values())

    # Replace pin 1's first face plane with a cylinder: the solid is no
    # longer a planar polyhedron, so (1, 2) cannot be measured; (2, 3) can.
    write_model(directory, shoulders())
    step.write_text(step.read_text().replace("PLANE(", "CYLINDRICAL_SURFACE(", 1))
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1  # (2, 3) is measured and fails; (1, 2) is unassessed
    rows = _rows(payload)
    assert rows["1", "2"]["status"] == "unassessed"
    assert rows["1", "2"]["reason"] == "non_planar_step_geometry"
    assert "CYLINDRICAL_SURFACE" in rows["1", "2"]["detail"]
    assert rows["2", "3"]["status"] == "fail"
    assert rows["2", "3"]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
    assert payload["assembly_clearance"]["status"] == "fail"
    assert payload["assembly_clearance"]["unassessed_count"] == 1


def test_table_marks_unassessed_rows_as_such(tmp_path, capsys):
    fused = [StepBox(-PITCH - 1.1, -1.0, PITCH + 1.1, 1.0, 1.0, 2.0, (0.8, 0.8, 0.8), "fused")]
    pcb, leads = _setup(
        tmp_path,
        board_source(),
        declaration({"1": "fused", "2": "fused", "3": "fused"}),
        boxes=fused,
    )
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), "--min", "3.0"])
    out = capsys.readouterr().out
    assert rc == 0
    assert (
        "Board copper: PASS  |  Assembly: UNASSESSED  (0 failing, 0 assessed, 2 unassessed of 2 pin pair(s))"
        in out
    )
    assert out.count("UNASSESSED  single_fused_solid:") == 2
    copper, assembly = out.split("Assembly clearance", 1)
    assert "PASS: all" in copper  # the copper verdict on its own
    assert "PASS: all" not in assembly  # an unassessed termination is never a pass
    assert "UNASSESSED: 2 package pin pair(s) could not be measured" in assembly


@pytest.mark.parametrize("basis", ["nominal_step", "manufacturer_min"])
def test_geometry_basis_is_carried_through_json_and_table(tmp_path, capsys, basis):
    decl = declaration(ONE_SOLID_PER_PIN, basis=basis)
    pcb, leads = _setup(tmp_path, board_source(), decl)
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert all(
        r["model"]["geometry_basis"] == basis for r in payload["assembly_clearance"]["pin_pairs"]
    )
    assert ("manufacturer_min" in json.dumps(payload)) is (basis == "manufacturer_min")
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD])
    out = capsys.readouterr().out
    assert rc == 1 and out.count(basis) == 3  # two rows and the model line


# ---------------------------------------------------------------------------
# Activation and the untouched default
# ---------------------------------------------------------------------------


def test_default_run_is_unchanged_without_flag_or_sidecar(tmp_path, capsys):
    pcb, _ = _setup(tmp_path, board_source(), None)
    rc = _run(["creepage", str(pcb), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert "assembly_clearance" not in payload and "board_passed" not in payload
    assert set(payload) == {
        "board",
        "net_class",
        "min_mm",
        "standard",
        "standard_edition",
        "working_voltage_v",
        "pollution_degree",
        "material_group",
        "dimension_x_mm",
        "insulation",
        "required_creepage_mm",
        "required_clearance_mm",
        "creepage_provenance",
        "clearance_provenance",
        "hv_nets",
        "pair_count",
        "pairs",
        "passed",
        "gate_passed",
        "waived_count",
        "netless_items",
        "netless_treatment",
        "measured_net_pair_count",
        "failing_measured_net_pair_count",
    }
    rc = _run(["creepage", str(pcb), *STANDARD])
    out = capsys.readouterr().out
    assert rc == 0 and "Assembly clearance" not in out


@pytest.mark.parametrize("name", ["board.package-leads.json", "board.kicad_pcb.package-leads.json"])
def test_sidecar_beside_the_board_activates_the_screen(tmp_path, capsys, name):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    (pcb.parent / name).write_text(leads.read_text())
    rc = _run(["creepage", str(pcb), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["assembly_clearance"]["failing_count"] == 2
    assert payload["assembly_clearance"]["point_frame"].startswith("board mm")


def test_lib_id_matches_when_no_reference_is_named(tmp_path, capsys):
    decl = declaration(ONE_SOLID_PER_PIN)
    del decl["packages"][0]["references"]
    decl["packages"][0]["lib_id"] = "test:to247"
    rc, out = _json_run(tmp_path, capsys, board_source(), decl, *STANDARD)
    payload = json.loads(out.out)
    assert rc == 1 and payload["assembly_clearance"]["assessed_count"] == 2
    decl["packages"][0]["lib_id"] = "test:other"
    rc, out = _json_run(tmp_path, capsys, board_source(), decl, *STANDARD)
    assert rc == 1 and "lib_id 'test:other': no footprint" in out.err


@pytest.mark.parametrize(
    ("decl", "fragment"),
    [
        ({"version": 2, "packages": []}, "not a version 1"),
        ({"version": 1, "packages": [], "extra": True}, "unknown key(s) extra"),
        ({"version": 1}, "missing 'packages' list"),
        (declaration(ONE_SOLID_PER_PIN, geometry_basis="typical"), "geometry_basis must be one of"),
        (
            declaration({"1": "nope", "2": "pin2_shoulder", "3": "pin3_shoulder"}),
            "no STEP solid named 'nope'",
        ),
        (
            declaration({"1": "pin1_shoulder", "9": "pin2_shoulder", "3": "pin3_shoulder"}),
            "pad '9'",
        ),
        (
            declaration(ONE_SOLID_PER_PIN, references=None, lib_id="U9"),
            "no footprint with that lib_id",
        ),
        (declaration(ONE_SOLID_PER_PIN, references=["Q9"]), "no footprint with that reference"),
        (
            declaration({"1": [], "2": "pin2_shoulder", "3": "pin3_shoulder"}),
            "non-empty list of solids",
        ),
        (declaration(ONE_SOLID_PER_PIN, model="/usr/share/models/x.step"), "absolute or embedded"),
    ],
    ids=[
        "version",
        "unknown-key",
        "no-packages",
        "basis",
        "solid",
        "pad",
        "lib-id",
        "ref",
        "empty-solids",
        "absolute-model",
    ],
)
def test_bad_declarations_fail_closed(tmp_path, capsys, decl, fragment):
    pcb, leads = _setup(tmp_path, board_source(), decl)
    capsys.readouterr()
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert fragment in captured.err
    assert captured.out == ""  # no partial JSON report


def test_unreadable_declaration_files_fail_closed(tmp_path, capsys):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    rc = _run(["creepage", str(pcb), "--package-leads", str(tmp_path / "absent.json"), *STANDARD])
    assert rc == 1 and "package-leads file not found" in capsys.readouterr().err
    leads.write_text("{not json")
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD])
    assert rc == 1 and "parsing package-leads JSON" in capsys.readouterr().err
    leads.write_text('{"version": 1, "version": 1, "packages": []}')
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD])
    assert rc == 1 and "duplicate key 'version'" in capsys.readouterr().err
    sidecar = tmp_path / "board" / "board.kicad_pcb.package-leads.json"
    sidecar.write_text("{not json")
    rc = _run(["creepage", str(pcb), *STANDARD, "--format", "json"])
    assert rc == 1 and "unreadable" in capsys.readouterr().err


def test_open_shunt_faults_refuses_the_assembly_flags(tmp_path):
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    faults = tmp_path / "faults.json"
    faults.write_text("{}")
    argv = [
        "creepage",
        str(pcb),
        "--standard",
        "iec60664",
        "--pollution-degree",
        "2",
        "--open-shunt-faults",
        str(faults),
    ]
    assert _run([*argv, "--assembly-clearance"]) == 1
    assert _run([*argv, "--package-leads", str(leads)]) == 1


# ---------------------------------------------------------------------------
# Curved STEP leads via the optional Open CASCADE (models) backend (#11488)
# ---------------------------------------------------------------------------


def _write_to247_curved_shoulder_step(
    path: Path,
    *,
    sub_offset: tuple[float, float, float] = (0.0, 1.0, 0.5),
    sub_angle: float = 0.0,
) -> Path:
    """TO-247-style leads: 5.45 mm pitch, 3.20 mm centre / 2.20 mm outer shoulders,
    cylindrical-bend shanks below the shoulders so the 2.750 mm shoulder gap governs.
    Placed inside a non-identity sub-assembly to exercise assembly locations; the
    sub-assembly is turned ``sub_angle`` degrees about +Z before ``sub_offset``.
    """
    cq = pytest.importorskip("cadquery")

    def bent_lead(shoulder_w: float, shank_w: float = 0.8) -> object:
        shoulder = (
            cq.Workplane("XY")
            .box(shoulder_w, 1.0, 2.0, centered=(True, True, False))
            .translate((0.0, 0.0, 2.0))
        )
        shank = (
            cq.Workplane("YZ")
            .moveTo(-0.3, 2.0)
            .lineTo(-0.3, 0.6)
            .tangentArcPoint((0.3, 0.0), relative=False)
            .lineTo(1.5, 0.0)
            .lineTo(1.5, 0.6)
            .lineTo(0.3, 0.6)
            .lineTo(0.3, 2.0)
            .close()
            .extrude(shank_w / 2.0, both=True)
        )
        return shoulder.union(shank)

    sub = cq.Assembly(name="LeadsSub")
    sub.add(bent_lead(2.20), name="Gate", loc=cq.Location((-PITCH, 0.0, 0.0)))
    sub.add(bent_lead(3.20), name="Drain", loc=cq.Location((0.0, 0.0, 0.0)))
    sub.add(bent_lead(2.20), name="Source", loc=cq.Location((PITCH, 0.0, 0.0)))
    root = cq.Assembly(name="TO247_Curved")
    root.add(sub, name="LeadsPlacement", loc=cq.Location(sub_offset, (0, 0, 1), sub_angle))
    root.export(str(path))
    return path


def _write_curved_shank_governing_step(
    path: Path, *, sub_offset: tuple[float, float, float] = (0.0, 0.5, 0.25)
) -> Path:
    """Bent-lead fixture whose shoulders pass (3.650 mm > 3.00 mm) while curved
    cylindrical shanks bow inward to an exact 1.850 mm gap (< 3.00 mm).
    """
    cq = pytest.importorskip("cadquery")

    def bowed_outer(direction: int) -> object:
        shoulder = (
            cq.Workplane("XY")
            .box(1.80, 1.0, 1.5, centered=(True, True, False))
            .translate((0.0, 0.0, 3.0))
        )
        stem = cq.Workplane("XY").box(0.80, 0.80, 3.0, centered=(True, True, False))
        arm = (
            cq.Workplane("XZ")
            .moveTo(0.0, 1.1)
            .lineTo(direction * 2.25, 1.1)
            .lineTo(direction * 2.25, 1.9)
            .lineTo(0.0, 1.9)
            .close()
            .extrude(0.4, both=True)
        )
        bulge = (
            cq.Workplane("XZ").center(direction * 2.25, 1.5).circle(0.80).extrude(0.4, both=True)
        )
        return shoulder.union(stem).union(arm).union(bulge)

    def drain_cyl() -> object:
        shoulder = (
            cq.Workplane("XY")
            .box(1.80, 1.0, 1.5, centered=(True, True, False))
            .translate((0.0, 0.0, 3.0))
        )
        shank = cq.Workplane("XY").circle(0.55).extrude(3.0)
        return shoulder.union(shank)

    sub = cq.Assembly(name="ShankSub")
    sub.add(bowed_outer(+1), name="Gate", loc=cq.Location((-PITCH, 0.0, 0.0)))
    sub.add(drain_cyl(), name="Drain", loc=cq.Location((0.0, 0.0, 0.0)))
    sub.add(bowed_outer(-1), name="Source", loc=cq.Location((PITCH, 0.0, 0.0)))
    root = cq.Assembly(name="BentShank_Governing")
    root.add(sub, name="ShankPlacement", loc=cq.Location(sub_offset))
    root.export(str(path))
    return path


def _setup_custom_step(
    tmp_path: Path, board: str, decl: dict, step_writer
) -> tuple[Path, Path, Path]:
    directory = tmp_path / "board"
    directory.mkdir(parents=True, exist_ok=True)
    pcb = directory / "board.kicad_pcb"
    pcb.write_text(board)
    step = directory / "to247_leads.step"
    step_writer(step)
    leads = directory / "leads.json"
    leads.write_text(json.dumps(decl))
    return pcb, leads, step


def test_curved_to247_shoulders_govern_with_assembly_placement(tmp_path, capsys):
    """AC1: curved TO-247 shanks do not block the 2.750 mm shoulder failure."""
    sub_offset = (0.0, 1.0, 0.5)
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    pcb, leads, step = _setup_custom_step(
        tmp_path,
        board_source(),
        declaration(pins),
        lambda p: _write_to247_curved_shoulder_step(p, sub_offset=sub_offset),
    )
    step_text = step.read_text()
    assert "CIRCLE(" in step_text and "CYLINDRICAL_SURFACE(" in step_text

    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["passed"] is False
    assert payload["gate_passed"] is False
    assert payload["board_passed"] is True
    assembly = payload["assembly_clearance"]
    assert assembly["basis"] == NOTICE
    assert assembly["status"] == "fail"
    assert (
        assembly["assessed_count"],
        assembly["failing_count"],
        assembly["unassessed_count"],
    ) == (
        2,
        2,
        0,
    )

    digest = hashlib.sha256(step.read_bytes()).hexdigest()
    rows = _rows(payload)
    # Board frame: x = 20 + x_model, y = 10 - (y_local + 1.0), z = z_local + 0.5.
    # Shoulders span y_local in [-0.5, 0.5] -> y_board in [8.5, 9.5], z_board in [2.5, 4.5].
    for key, (solid_a, solid_b), (x_a, x_b) in (
        (("1", "2"), ("Gate", "Drain"), (15.65, 18.4)),
        (("2", "3"), ("Drain", "Source"), (21.6, 24.35)),
    ):
        row = rows[key]
        assert row["status"] == "fail" and row["pass"] is False
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert row["margin_mm"] == pytest.approx(-0.250, abs=1e-4)
        assert (row["solid_a"], row["solid_b"]) == (solid_a, solid_b)
        assert row["model"]["path"] == MODEL_REF
        assert row["model"]["sha256"] == digest
        assert row["model"]["geometry_basis"] == "nominal_step"
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert (a[0], b[0]) == pytest.approx((x_a, x_b), abs=1e-3)
        assert 8.5 - 1e-3 <= a[1] <= 9.5 + 1e-3
        assert 8.5 - 1e-3 <= b[1] <= 9.5 + 1e-3
        assert a[1] == pytest.approx(b[1], abs=1e-3)
        assert 2.5 - 1e-3 <= a[2] <= 4.5 + 1e-3
        assert 2.5 - 1e-3 <= b[2] <= 4.5 + 1e-3
        assert a[2] == pytest.approx(b[2], abs=1e-3)
        assert math.dist(a, b) == pytest.approx(row["air_clearance_mm"], abs=1e-4)


@pytest.mark.parametrize(
    ("model_scale", "gap", "status", "rc_exit"),
    [
        ((2.0, 2.0, 2.0), 5.500, "pass", 0),
        ((0.5, 1.0, 1.0), 1.375, "fail", 1),
    ],
    ids=["uniform-2", "x-half"],
)
def test_curved_leads_follow_the_board_model_scale(
    tmp_path, capsys, model_scale, gap, status, rc_exit
):
    """The footprint's ``(scale ...)`` reaches the Open CASCADE measurement: each mm of
    the 2.750 mm shoulder gap scales with the model, so 2x clears the 3.00 mm screen
    while half X (1.375 mm) fails it.  A uniform scale multiplies the untransformed
    measurement; a non-uniform one transforms the solids before measuring."""
    sx, sy, sz = model_scale
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    pcb, leads, _ = _setup_custom_step(
        tmp_path,
        board_source(model_scale=model_scale),
        declaration(pins),
        _write_to247_curved_shoulder_step,
    )
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == rc_exit
    assert payload["passed"] is (status == "pass")
    assert payload["gate_passed"] is (status == "pass")
    assert payload["board_passed"] is True
    assembly = payload["assembly_clearance"]
    assert assembly["status"] == status
    assert (
        assembly["assessed_count"],
        assembly["failing_count"],
        assembly["unassessed_count"],
    ) == (2, 0 if status == "pass" else 2, 0)

    rows = _rows(payload)
    # The facing shoulder faces in the model frame: Gate's +x, Drain's -x / +x, Source's -x.
    faces = (-PITCH + 1.1, -1.6, 1.6, PITCH - 1.1)
    for key, i, (solid_a, solid_b) in (
        (("1", "2"), 0, ("Gate", "Drain")),
        (("2", "3"), 2, ("Drain", "Source")),
    ):
        row = rows[key]
        assert row["status"] == status and row["pass"] is (status == "pass")
        assert row["applicable_clearance_mm"] == pytest.approx(3.0)
        assert row["air_clearance_mm"] == pytest.approx(gap, abs=1e-4)
        assert row["margin_mm"] == pytest.approx(gap - 3.0, abs=1e-4)
        assert (row["solid_a"], row["solid_b"]) == (solid_a, solid_b)
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert (a[0], b[0]) == pytest.approx(
            (ANCHOR[0] + sx * faces[i], ANCHOR[0] + sx * faces[i + 1]), abs=1e-3
        )
        # Shoulders span model y in [0.5, 1.5] (flipped on the board) and z in [2.5, 4.5].
        for p in (a, b):
            assert ANCHOR[1] - 1.5 * sy - 1e-3 <= p[1] <= ANCHOR[1] - 0.5 * sy + 1e-3
            assert 2.5 * sz - 1e-3 <= p[2] <= 4.5 * sz + 1e-3
        assert a[1] == pytest.approx(b[1], abs=1e-3)
        assert a[2] == pytest.approx(b[2], abs=1e-3)
        assert math.dist(a, b) == pytest.approx(gap, abs=1e-4)


def test_curved_shank_governs_over_passing_shoulders(tmp_path, capsys):
    """AC2: shoulders clear 3.00 mm (3.650 mm), but bowed cylindrical shanks fail at 1.850 mm."""
    sub_offset = (0.0, 0.5, 0.25)
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    pcb, leads, step = _setup_custom_step(
        tmp_path,
        board_source(),
        declaration(pins),
        lambda p: _write_curved_shank_governing_step(p, sub_offset=sub_offset),
    )
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["board_passed"] is True
    assert payload["passed"] is False and payload["gate_passed"] is False
    assert payload["assembly_clearance"]["status"] == "fail"
    assert payload["assembly_clearance"]["basis"] == NOTICE

    rows = _rows(payload)
    # Closest points on the cylindrical shanks in model frame:
    # Gate-Drain: (-2.40, 0.50, 1.75) <-> (-0.55, 0.50, 1.75)
    # Drain-Source: (0.55, 0.50, 1.75) <-> (2.40, 0.50, 1.75)
    # Board frame (ANCHOR=(20, 10), y_board = 10 - y_model):
    # y_board = 9.50, z_board = 1.75 (strictly below shoulder z in [3.25, 4.75]).
    for key, (solid_a, solid_b), (x_a, x_b) in (
        (("1", "2"), ("Gate", "Drain"), (17.60, 19.45)),
        (("2", "3"), ("Drain", "Source"), (20.55, 22.40)),
    ):
        row = rows[key]
        assert row["status"] == "fail" and row["pass"] is False
        assert row["air_clearance_mm"] == pytest.approx(1.850, abs=1e-4)
        assert row["margin_mm"] == pytest.approx(-1.150, abs=1e-4)
        assert (row["solid_a"], row["solid_b"]) == (solid_a, solid_b)
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert a == pytest.approx([x_a, 9.50, 1.75], abs=1e-3)
        assert b == pytest.approx([x_b, 9.50, 1.75], abs=1e-3)
        assert a[2] < 3.25 and b[2] < 3.25  # on the shanks, below the shoulders
        assert math.dist(a, b) == pytest.approx(row["air_clearance_mm"], abs=1e-4)


@pytest.mark.parametrize(
    ("layer", "at"),
    [
        ("F.Cu", (120.0, 110.0, 90.0)),
        ("B.Cu", (120.0, 110.0, 0.0)),
    ],
    ids=["fcu-rot90", "bcu"],
)
def test_curved_leads_respect_footprint_rotation_and_back_side(tmp_path, capsys, layer, at):
    """Curved-lead witnesses follow the same board-frame transform as planar leads."""
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    board = board_source(layer=layer, at=at).replace(
        "(offset (xyz 0 0 0))", "(offset (xyz 0 0 1.25))"
    )
    pcb, leads, _ = _setup_custom_step(
        tmp_path,
        board,
        declaration(pins),
        lambda p: _write_curved_shank_governing_step(p, sub_offset=(0.0, 0.0, 0.0)),
    )
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    rows = _rows(payload)
    # Local z = 1.5 + 1.25 = 2.75; negated on B.Cu.
    expected_z = -2.75 if layer == "B.Cu" else 2.75
    for key in (("1", "2"), ("2", "3")):
        row = rows[key]
        assert row["air_clearance_mm"] == pytest.approx(1.850, abs=1e-4)
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert a[2] == pytest.approx(expected_z, abs=1e-3)
        assert b[2] == pytest.approx(expected_z, abs=1e-3)
        assert math.dist(a, b) == pytest.approx(1.850, abs=1e-4)


def test_curved_leads_rotated_shoulder_gap_is_not_scaled_with_x(tmp_path, capsys):
    """Turning the sub-assembly 90 degrees puts the 2.750 mm shoulder gap along model Y,
    which ``(scale (xyz 2 1 1))`` leaves untouched (Issue #11504).  Multiplying the
    untransformed distance by the X scale instead would report 5.500 mm and pass the
    3.00 mm screen, so the solids must be transformed before they are measured.
    """
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    board = board_source().replace("(scale (xyz 1 1 1))", "(scale (xyz 2 1 1))")
    assert "(scale (xyz 2 1 1))" in board
    pcb, leads, _ = _setup_custom_step(
        tmp_path,
        board,
        declaration(pins),
        lambda p: _write_to247_curved_shoulder_step(p, sub_angle=90.0),
    )
    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["passed"] is False and payload["gate_passed"] is False
    assert payload["board_passed"] is True
    assembly = payload["assembly_clearance"]
    assert assembly["status"] == "fail"
    assert (
        assembly["assessed_count"],
        assembly["failing_count"],
        assembly["unassessed_count"],
    ) == (2, 2, 0)

    rows = _rows(payload)
    assert set(rows) == {("1", "2"), ("2", "3")}
    # Board frame: x = 20 + 2 * x_model, y = 10 - (y_model + 1.0), z = z_model + 0.5.
    # The facing shoulder faces are model y = -4.35 / -1.60 and 1.60 / 4.35, so the
    # witnesses meet 2.750 mm apart along board Y, the unscaled axis.
    for key, (solid_a, solid_b), (y_a, y_b) in (
        (("1", "2"), ("Gate", "Drain"), (13.35, 10.6)),
        (("2", "3"), ("Drain", "Source"), (7.4, 4.65)),
    ):
        row = rows[key]
        assert row["status"] == "fail" and row["pass"] is False
        assert row["applicable_clearance_mm"] == pytest.approx(3.0)
        assert row["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)
        assert row["margin_mm"] == pytest.approx(LEAD_GAP - 3.0, abs=1e-4)
        assert (row["solid_a"], row["solid_b"]) == (solid_a, solid_b)
        a, b = row["point_a_mm"], row["point_b_mm"]
        assert (a[1], b[1]) == pytest.approx((y_a, y_b), abs=1e-3)
        assert a[0] == pytest.approx(b[0], abs=1e-3)
        for p in (a, b):
            assert 2.5 - 1e-3 <= p[2] <= 4.5 + 1e-3  # on the shoulder faces
        assert math.dist(a, b) == pytest.approx(LEAD_GAP, abs=1e-4)


def test_curved_pair_unassessed_when_models_backend_absent(tmp_path, capsys, monkeypatch):
    """AC3 (missing backend): keeps non_planar_step_geometry and names the missing models extra."""
    import kicad_tools.creepage.package_leads as pl

    assert pl.UNASSESSED_REASONS == (
        "missing_pin_assignments",
        "single_fused_solid",
        "no_model",
        "non_portable_model",
        "model_missing",
        "model_unreadable",
        "non_planar_step_geometry",
    )

    # Force the absent-backend path even when running under --extra models.
    monkeypatch.setattr(pl, "_import_ocp_backend", lambda: None)

    directory = tmp_path / "board"
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    step = directory / "to247_leads.step"
    step.write_text(step.read_text().replace("PLANE(", "CYLINDRICAL_SURFACE(", 1))

    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1  # (2, 3) planar pair still fails
    assert payload["board_passed"] is True
    assert payload["assembly_clearance"]["basis"] == NOTICE
    rows = _rows(payload)
    row12 = rows["1", "2"]
    assert row12["status"] == "unassessed"
    assert row12["reason"] == "non_planar_step_geometry"
    assert row12["air_clearance_mm"] is None
    assert row12["margin_mm"] is None
    assert row12["point_a_mm"] is None and row12["point_b_mm"] is None
    assert row12["solid_a"] is None and row12["solid_b"] is None
    assert row12["pass"] is None
    assert "CYLINDRICAL_SURFACE" in row12["detail"]
    assert "models" in row12["detail"].lower()
    assert "solver" not in row12["detail"].lower()
    # Planar pair (2, 3) still measured normally.
    assert rows["2", "3"]["status"] == "fail"
    assert rows["2", "3"]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)


def test_curved_pair_unassessed_when_solver_fails(tmp_path, capsys, monkeypatch):
    """AC3 (solver failure): distinct detail from missing models extra; other pairs survive."""
    import kicad_tools.creepage.package_leads as pl

    pytest.importorskip("cadquery")

    # Case 1: malformed curved solid on pin 1 fails to resolve in Open CASCADE; planar (2, 3) still fails.
    directory = tmp_path / "corrupt"
    directory.mkdir()
    pcb = directory / "board.kicad_pcb"
    pcb.write_text(board_source())
    step = write_model(directory, shoulders())
    step.write_text(step.read_text().replace("PLANE(", "CYLINDRICAL_SURFACE(", 1))
    leads = directory / "leads.json"
    leads.write_text(json.dumps(declaration(ONE_SOLID_PER_PIN)))

    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    rows = _rows(payload)
    row12 = rows["1", "2"]
    assert row12["status"] == "unassessed"
    assert row12["reason"] == "non_planar_step_geometry"
    assert row12["air_clearance_mm"] is None and row12["pass"] is None
    assert row12["point_a_mm"] is None and row12["point_b_mm"] is None
    assert "CYLINDRICAL_SURFACE" in row12["detail"]
    assert "Open CASCADE" in row12["detail"]
    assert "install" not in row12["detail"].lower()
    assert rows["2", "3"]["status"] == "fail"
    assert rows["2", "3"]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)

    # Case 2: valid curved fixture where distance solver raises -> unassessed with solver detail.
    pins = {"1": "Gate", "2": "Drain", "3": "Source"}
    pcb2, leads2, _ = _setup_custom_step(
        tmp_path / "solver_err",
        board_source(),
        declaration(pins),
        lambda p: _write_to247_curved_shoulder_step(p),
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("extrema failed to converge")

    monkeypatch.setattr(pl, "_ocp_solid_distance", _boom)
    rc2 = _run(
        ["creepage", str(pcb2), "--package-leads", str(leads2), *STANDARD, "--format", "json"]
    )
    payload2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0  # all pairs unassessed, copper passes
    assert payload2["board_passed"] is True
    assert payload2["assembly_clearance"]["status"] == "unassessed"
    for row in _rows(payload2).values():
        assert row["status"] == "unassessed"
        assert row["reason"] == "non_planar_step_geometry"
        assert row["air_clearance_mm"] is None and row["pass"] is None
        assert row["point_a_mm"] is None and row["point_b_mm"] is None
        assert "extrema failed to converge" in row["detail"]
        assert "install" not in row["detail"].lower()


def test_curved_pair_incomplete_multi_solid_conductor_stays_unassessed(tmp_path, capsys):
    """AC3: if any solid of a multi-solid curved pin fails to resolve, the whole pair is unassessed."""
    pytest.importorskip("cadquery")

    directory = tmp_path / "partial_solid"
    directory.mkdir()
    pcb = directory / "board.kicad_pcb"
    pcb.write_text(board_source())
    step = write_model(directory, stepped_leads())
    # Corrupt only pin1_shank (the 4th solid in stepped_leads) so pin1_shoulder is valid
    # while pin1_shank cannot form a complete solid in Open CASCADE.
    text = step.read_text()
    # Replace the last PLANE( in the file (belongs to pin3_shank); corrupt pin1_shank specifically.
    marker = "MANIFOLD_SOLID_BREP('pin1_shank'"
    idx = text.index(marker)
    prev_plane = text.rindex("PLANE(", 0, idx)
    step.write_text(text[:prev_plane] + "CYLINDRICAL_SURFACE(" + text[prev_plane + len("PLANE(") :])
    pins = {str(i): [f"pin{i}_shoulder", f"pin{i}_shank"] for i in (1, 2, 3)}
    leads = directory / "leads.json"
    leads.write_text(json.dumps(declaration(pins)))

    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1  # (2, 3) planar pair still fails at 2.750 mm
    rows = _rows(payload)
    row12 = rows["1", "2"]
    assert row12["status"] == "unassessed"
    assert row12["reason"] == "non_planar_step_geometry"
    assert row12["air_clearance_mm"] is None and row12["pass"] is None
    assert "pin1_shank" in row12["detail"]
    assert "Open CASCADE" in row12["detail"]
    assert rows["2", "3"]["status"] == "fail"
    assert rows["2", "3"]["air_clearance_mm"] == pytest.approx(LEAD_GAP, abs=1e-4)


def test_curved_pair_solver_failure_detail_without_models_extra(tmp_path, capsys, monkeypatch):
    """AC3 contract check runnable in --extra dev without cadquery installed."""
    import kicad_tools.creepage.package_leads as pl

    monkeypatch.setattr(pl, "_import_ocp_backend", lambda: object())
    monkeypatch.setattr(
        pl,
        "_load_ocp_model",
        lambda _path, _api: pl._OcpModel(problem="STEP reader could not read file"),
    )

    directory = tmp_path / "board"
    pcb, leads = _setup(tmp_path, board_source(), declaration(ONE_SOLID_PER_PIN))
    step = directory / "to247_leads.step"
    step.write_text(step.read_text().replace("PLANE(", "CYLINDRICAL_SURFACE(", 1))

    rc = _run(["creepage", str(pcb), "--package-leads", str(leads), *STANDARD, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    rows = _rows(payload)
    row12 = rows["1", "2"]
    assert row12["status"] == "unassessed"
    assert row12["reason"] == "non_planar_step_geometry"
    assert row12["air_clearance_mm"] is None and row12["pass"] is None
    assert "CYLINDRICAL_SURFACE" in row12["detail"]
    assert "Open CASCADE solver failed" in row12["detail"]
    assert "install" not in row12["detail"].lower()
    assert rows["2", "3"]["status"] == "fail"


def test_package_leads_imports_ocp_lazily():
    """OCP is never imported at module scope in package_leads.py."""
    import ast

    import kicad_tools.creepage.package_leads as pl

    tree = ast.parse(Path(pl.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert not any(a.name.split(".")[0] in ("OCP", "cadquery") for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in ("OCP", "cadquery")
