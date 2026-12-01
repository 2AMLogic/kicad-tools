"""Package envelope check: declared worst-case bodies vs the placed 3D model (issue #11189).

The fixture is a synthetic radial capacitor: a cylindrical can of radius 5 mm
standing on a seating datum at Z = 0, two 0.5 mm lead cylinders reaching 3 mm
below it, written as a hand-built AP214 B-rep.  One copy carries an
unreferenced ``CARTESIAN_POINT`` at Z = 99 mm: a scan over every point in the
file would call its 16.1 mm can adequate for a 27 mm envelope.

The transform convention (offset / scale / rotate, back-side mirror) is pinned
two ways: against numbers established black-box on the pinned kicad-cli image
with ``pcb export stl --no-board-body --component-filter``, and live, by
``test_kicad_cli_export_agrees_on_both_faces`` where a kicad-cli is reachable.
"""

from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from kicad_tools.modelgen.step_writer import StepBox, format_header, write_boxes_step
from kicad_tools.validate import coverage as cov
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.package_envelope import (
    ENVELOPE_TOLERANCE_MM,
    RULE_DATUM_MISSING,
    RULE_IDS,
    RULE_MALFORMED,
    RULE_MODEL_MISSING,
    RULE_MODEL_UNREADABLE,
    RULE_NOMINAL_MODEL,
    RULE_NOT_PLACED,
    RULE_SHORT_BODY,
    RULE_SHORT_TAIL,
    ModelTransform,
    StepError,
    check_package_envelopes,
    measure_step_solid,
    package_envelope_sidecar_path,
    parse_package_envelope,
    place_solid,
    read_package_envelope_sidecar,
    sidecar_declared,
)

LIB_ID = "Capacitor_Radial:CP_Radial_D10.0mm_P5.00mm"


# ---------------------------------------------------------------- fixtures


def _r(v: float) -> str:
    v = 0.0 if abs(v) < 5e-10 else v
    return f"{v:.6f}".rstrip("0")


class _Ids:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, entity: str) -> int:
        self.lines.append(entity)
        return len(self.lines)

    def render(self) -> str:
        return "".join(f"#{i}={e};\n" for i, e in enumerate(self.lines, start=1))


def _cylinder(
    d: _Ids, name: str, cx: float, cy: float, z0: float, z1: float, r: float, axis: int, refx: int
) -> int:
    c0 = d.add(f"CARTESIAN_POINT('',({_r(cx)},{_r(cy)},{_r(z0)}))")
    ax0 = d.add(f"AXIS2_PLACEMENT_3D('',#{c0},#{axis},#{refx})")
    c1 = d.add(f"CARTESIAN_POINT('',({_r(cx)},{_r(cy)},{_r(z1)}))")
    ax1 = d.add(f"AXIS2_PLACEMENT_3D('',#{c1},#{axis},#{refx})")
    circ0 = d.add(f"CIRCLE('',#{ax0},{_r(r)})")
    circ1 = d.add(f"CIRCLE('',#{ax1},{_r(r)})")
    s0 = d.add(f"CARTESIAN_POINT('',({_r(cx + r)},{_r(cy)},{_r(z0)}))")
    v0 = d.add(f"VERTEX_POINT('',#{s0})")
    s1 = d.add(f"CARTESIAN_POINT('',({_r(cx + r)},{_r(cy)},{_r(z1)}))")
    v1 = d.add(f"VERTEX_POINT('',#{s1})")
    e_b = d.add(f"EDGE_CURVE('',#{v0},#{v0},#{circ0},.T.)")
    e_t = d.add(f"EDGE_CURVE('',#{v1},#{v1},#{circ1},.T.)")
    lv = d.add(f"VECTOR('',#{axis},{_r(z1 - z0)})")
    line = d.add(f"LINE('',#{s0},#{lv})")
    e_s = d.add(f"EDGE_CURVE('',#{v0},#{v1},#{line},.T.)")
    oe = [
        d.add(f"ORIENTED_EDGE('',*,*,#{e_s},.F.)"),
        d.add(f"ORIENTED_EDGE('',*,*,#{e_t},.T.)"),
        d.add(f"ORIENTED_EDGE('',*,*,#{e_s},.T.)"),
        d.add(f"ORIENTED_EDGE('',*,*,#{e_b},.F.)"),
    ]
    loop = d.add("EDGE_LOOP('',(" + ",".join(f"#{o}" for o in oe) + "))")
    bound = d.add(f"FACE_OUTER_BOUND('',#{loop},.T.)")
    cyl = d.add(f"CYLINDRICAL_SURFACE('',#{ax0},{_r(r)})")
    face_side = d.add(f"ADVANCED_FACE('',(#{bound}),#{cyl},.T.)")
    vc0 = d.add(f"VERTEX_POINT('',#{c0})")
    vl0 = d.add(f"VERTEX_LOOP('',(#{vc0}))")
    fb0 = d.add(f"FACE_BOUND('',#{vl0},.T.)")
    oe_b = d.add(f"ORIENTED_EDGE('',*,*,#{e_b},.T.)")
    loop_b = d.add("EDGE_LOOP('',(#" + str(oe_b) + "))")
    fob0 = d.add(f"FACE_OUTER_BOUND('',#{loop_b},.T.)")
    plane_b = d.add(f"PLANE('',#{ax0})")
    face_b = d.add(f"ADVANCED_FACE('',(#{fb0},#{fob0}),#{plane_b},.F.)")
    vc1 = d.add(f"VERTEX_POINT('',#{c1})")
    vl1 = d.add(f"VERTEX_LOOP('',(#{vc1}))")
    fb1 = d.add(f"FACE_BOUND('',#{vl1},.T.)")
    oe_t = d.add(f"ORIENTED_EDGE('',*,*,#{e_t},.F.)")
    loop_t = d.add("EDGE_LOOP('',(#" + str(oe_t) + "))")
    fob1 = d.add(f"FACE_OUTER_BOUND('',#{loop_t},.T.)")
    plane_t = d.add(f"PLANE('',#{ax1})")
    face_t = d.add(f"ADVANCED_FACE('',(#{fb1},#{fob1}),#{plane_t},.T.)")
    shell = d.add(f"CLOSED_SHELL('',(#{face_side},#{face_b},#{face_t}))")
    return d.add(f"MANIFOLD_SOLID_BREP('{name}',#{shell})")


def write_radial_step(
    path: Path,
    *,
    height: float,
    tail: float = 3.0,
    construction_point: bool = False,
) -> None:
    """A radial can on two leads: can Z in [0, height], leads Z in [-tail, 0]."""
    d = _Ids()
    app = d.add("APPLICATION_CONTEXT('core data for automotive mechanical design processes')")
    d.add(
        f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#{app})"
    )
    pctx = d.add(f"PRODUCT_CONTEXT('',#{app},'mechanical')")
    prod = d.add(f"PRODUCT('radial','radial','',(#{pctx}))")
    d.add(f"PRODUCT_RELATED_PRODUCT_CATEGORY('part',$,(#{prod}))")
    pdf = d.add(f"PRODUCT_DEFINITION_FORMATION('','',#{prod})")
    pdctx = d.add(f"PRODUCT_DEFINITION_CONTEXT('part definition',#{app},'design')")
    pdef = d.add(f"PRODUCT_DEFINITION('design','',#{pdf},#{pdctx})")
    pds = d.add(f"PRODUCT_DEFINITION_SHAPE('','',#{pdef})")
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
        "REPRESENTATION_CONTEXT('Context #1','3D Context with UNIT and UNCERTAINTY') )"
    )
    o = d.add("CARTESIAN_POINT('',(0.,0.,0.))")
    dz = d.add("DIRECTION('',(0.,0.,1.))")
    dx = d.add("DIRECTION('',(1.,0.,0.))")
    placement = d.add(f"AXIS2_PLACEMENT_3D('',#{o},#{dz},#{dx})")
    can = _cylinder(d, "can", 0.0, 0.0, 0.0, height, 5.0, dz, dx)
    lead1 = _cylinder(d, "lead1", 2.5, 0.0, -tail, 0.0, 0.5, dz, dx)
    lead2 = _cylinder(d, "lead2", -2.5, 0.0, -tail, 0.0, 0.5, dz, dx)
    if construction_point:
        # Carried by the file, referenced by nothing: not part of the solid.
        d.add("CARTESIAN_POINT('',(0.,0.,99.))")
    rep = d.add(
        "ADVANCED_BREP_SHAPE_REPRESENTATION('radial',("
        + ",".join(f"#{i}" for i in (placement, can, lead1, lead2))
        + f"),#{ctx})"
    )
    d.add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds},#{rep})")
    path.write_text(
        "ISO-10303-21;\n"
        + format_header(path.name, (), system="kicad-tools test fixture")
        + "DATA;\n"
        + d.render()
        + "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )


def write_box_step(path: Path) -> None:
    """The repo's own box writer: X in [0, 2], Y in [0, 4], Z in [0, 10]."""
    write_boxes_step(
        str(path),
        [StepBox(x0=0.0, y0=-4.0, x1=2.0, y1=0.0, z0=0.0, z1=10.0, rgb=(1.0, 0.0, 0.0))],
        product="box",
    )


def _model(
    ref: str,
    path: str,
    *,
    layer: str = "F.Cu",
    lib_id: str = LIB_ID,
    offset: str = "0 0 0",
    scale: str = "1 1 1",
    rotate: str = "0 0 0",
    hide: bool = False,
    extra: str = "",
) -> str:
    hide_node = " (hide yes)" if hide else ""
    body = (
        f'(model "{path}"{hide_node} (offset (xyz {offset})) (scale (xyz {scale})) '
        f"(rotate (xyz {rotate})))\n{extra}"
    )
    return (
        f'(footprint "{lib_id}" (layer "{layer}") (at 100 100)\n'
        f'  (property "Reference" "{ref}")\n'
        f'  (pad "1" thru_hole circle (at -2.5 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask"))\n'
        f'  (pad "2" thru_hole circle (at 2.5 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask"))\n'
        f"  {body})\n"
    )


def _no_model(ref: str, *, lib_id: str = LIB_ID) -> str:
    return f'(footprint "{lib_id}" (layer "F.Cu") (at 100 100) (property "Reference" "{ref}"))\n'


def _write_board(directory: Path, *footprints: str, name: str = "board", extra: str = "") -> Path:
    pcb = directory / f"{name}.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20260214) (generator "pcbnew") (general (thickness 1.6))\n'
        + "".join(footprints)
        + extra
        + ")\n",
        encoding="utf-8",
    )
    return pcb


def _write_sidecar(pcb: Path, *records: dict[str, Any], **top: Any) -> Path:
    path = package_envelope_sidecar_path(pcb)
    data = {"version": 1, "packages": list(records), **top}
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return path


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "label": "ADCR-S03R0SA256MB worst case",
        "lib_id": LIB_ID,
        "max_body_height_mm": 27.0,
        "max_tail_depth_mm": 3.0,
        "seating_datum_mm": 0.0,
        "approved_model": "radial_full.step",
        "source": "https://example.test/datasheet.pdf#page=2",
    }
    record.update(overrides)
    return record


def _by_rule(pcb: Path) -> dict[str, list[dict[str, Any]]]:
    report = check_package_envelopes(pcb)
    out: dict[str, list[dict[str, Any]]] = {}
    for v in report.results.violations:
        out.setdefault(v.rule_id, []).append(v.to_dict())
    return out


@pytest.fixture
def radial(tmp_path: Path) -> Path:
    write_radial_step(tmp_path / "radial_short.step", height=16.1, construction_point=True)
    write_radial_step(tmp_path / "radial_full.step", height=27.0)
    write_radial_step(tmp_path / "radial_stub.step", height=27.0, tail=1.0)
    write_box_step(tmp_path / "box.step")
    (tmp_path / "not_a_step.step").write_text("hello\n", encoding="utf-8")
    (tmp_path / "empty.step").write_text(
        "ISO-10303-21;\nDATA;\n#1 = CARTESIAN_POINT('',(0.,0.,99.));\nENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    return tmp_path


# ------------------------------------------------------- the measurement


def test_solid_geometry_excludes_the_unreferenced_construction_point(tmp_path: Path):
    write_radial_step(tmp_path / "with_point.step", height=16.1, construction_point=True)
    text = (tmp_path / "with_point.step").read_text()
    assert re.search(r"CARTESIAN_POINT\('',\(0\.,0\.,99\.\)\)", text), "fixture carries the point"

    body = place_solid(text, ModelTransform())

    assert (body.z_min, body.z_max) == (-3.0, 16.1)
    assert body.vertices == 24 and body.closed_curves == 6


def test_height_is_read_from_the_datum_not_the_laminate(tmp_path: Path):
    write_radial_step(tmp_path / "can.step", height=16.1)
    body = measure_step_solid(tmp_path / "can.step", ModelTransform(offset=(0.0, 0.0, 0.085)))

    # The 0.085 mm standoff moves both the datum and the body: from the
    # laminate the can would read 16.185 and the tails 2.915.
    datum_z = ModelTransform(offset=(0.0, 0.0, 0.085)).placed_z((0.0, 0.0, 0.0))
    assert datum_z == pytest.approx(0.085)
    assert body.z_max - datum_z == pytest.approx(16.1)
    assert datum_z - body.z_min == pytest.approx(3.0)


def test_rotation_sign_and_order_match_the_pinned_export(tmp_path: Path):
    """Numbers established black-box on the pinned image (see the module docstring):
    a written angle is a right-handed rotation of its negative, X then Y then Z."""
    write_box_step(tmp_path / "box.step")
    text = (tmp_path / "box.step").read_text()

    def span(**kw: Any) -> tuple[float, float]:
        body = place_solid(text, ModelTransform(**kw))
        return (round(body.z_min, 3), round(body.z_max, 3))

    assert span() == (0.0, 10.0)
    assert span(rotate=(90, 0, 0)) == (-4.0, 0.0)
    assert span(rotate=(-90, 0, 0)) == (0.0, 4.0)
    assert span(rotate=(0, 90, 0)) == (0.0, 2.0)
    assert span(rotate=(0, 0, 90)) == (0.0, 10.0)
    assert span(rotate=(90, 90, 0)) == (0.0, 2.0)
    assert span(rotate=(90, 0, 90)) == (-4.0, 0.0)
    assert span(rotate=(30, 60, 90)) == (-1.0, 6.062)
    # Offset is added after scaling and is not rotated.
    assert span(offset=(0, 0, 1), rotate=(90, 0, 0)) == (-3.0, 1.0)
    assert span(offset=(1, 0, 0), scale=(2, 3, 4)) == (0.0, 40.0)
    # Extent 16.954, the exporter's figure for this placement.
    assert span(scale=(2, 0.5, 3), rotate=(30, 60, 90)) == (-0.5, 16.454)


def test_a_lying_can_is_measured_through_its_circular_edges(tmp_path: Path):
    """A vertex-only scan of a can rotated onto its side reads a line of seam
    vertices (Z extent 0); the closed end circles carry the diameter."""
    write_radial_step(tmp_path / "can.step", height=16.1)

    body = measure_step_solid(tmp_path / "can.step", ModelTransform(rotate=(90, 0, 0)))

    assert (round(body.z_min, 6), round(body.z_max, 6)) == (-5.0, 5.0)


@pytest.mark.parametrize(
    "name, reason",
    [
        ("not_a_step.step", "no ISO-10303 header"),
        ("empty.step", "no solid geometry"),
        ("missing.step", "cannot read model"),
    ],
)
def test_unreadable_models_name_the_reason(radial: Path, name: str, reason: str):
    with pytest.raises(StepError, match=reason):
        measure_step_solid(radial / name, ModelTransform())


def test_a_non_millimetre_file_is_refused_not_converted(tmp_path: Path):
    write_box_step(tmp_path / "box.step")
    path = tmp_path / "inch.step"
    path.write_text(
        (tmp_path / "box.step")
        .read_text()
        .replace("SI_UNIT(.MILLI.,.METRE.)", "SI_UNIT($,.METRE.)"),
        encoding="utf-8",
    )
    with pytest.raises(StepError, match="not millimetres"):
        measure_step_solid(path, ModelTransform())


_CORRUPT = {
    # A run of quotes: an unterminated string followed by more statements.
    "quote_run": "ISO-10303-21;\nDATA;\n#1 = PRODUCT('"
    + "''" * 2000
    + "\n#2 = X('',(1.,2.,3.));\n",
    "unterminated_string": "ISO-10303-21;\nDATA;\n#1 = PRODUCT('never closed " + "x" * 100000,
    "unterminated_comment": "ISO-10303-21;\nDATA;\n/* never closed " + "y" * 100000,
    "truncated_tail": "ISO-10303-21;\nDATA;\n#1 = X('',(1.,2.,3.));\n#2 = PRODUCT('" + "z" * 100000,
    "truncated_rhs": "ISO-10303-21;\nDATA;\n#5 = " + "w" * 100000,
    "many_unterminated": "ISO-10303-21;\nDATA;\n" + "#1 = PRODUCT('" * 500 + "v" * 200000,
}


@pytest.mark.parametrize("name", sorted(_CORRUPT))
def test_a_corrupt_file_fails_fast_and_is_reported_unreadable(name: str, tmp_path: Path):
    """Each of these once made the statement scanner backtrack without bound;
    a model file must never hang ``kct check``."""
    path = tmp_path / f"{name}.step"
    path.write_text(_CORRUPT[name], encoding="utf-8")

    started = time.perf_counter()
    with pytest.raises(StepError, match="no solid geometry"):
        measure_step_solid(path, ModelTransform())
    assert time.perf_counter() - started < 5.0


# ------------------------------------------------------------ the check


def test_short_body_is_flagged_on_both_faces_and_the_full_body_passes(radial: Path):
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/radial_short.step", offset="0 0 0.085"),
        _model("C2", "${KIPRJMOD}/radial_full.step", offset="0 0 0.085"),
        _model("C3", "${KIPRJMOD}/radial_short.step", layer="B.Cu", offset="0 0 0.085"),
        _model("C4", "${KIPRJMOD}/radial_full.step", layer="B.Cu", offset="0 0 0.085"),
    )
    _write_sidecar(pcb, _record())

    findings = _by_rule(pcb)

    assert set(findings) == {RULE_SHORT_BODY, RULE_NOMINAL_MODEL}
    short = findings[RULE_SHORT_BODY]
    assert len(short) == 1, "one finding per package, every installation listed"
    assert short[0]["items"] == ["C1", "C3"]
    assert "C1 (F.Cu): body 16.100 mm" in short[0]["message"]
    assert "C3 (B.Cu): body 16.100 mm" in short[0]["message"]
    assert "C2" not in short[0]["message"] and "C4" not in short[0]["message"]
    assert short[0]["actual_value"] == pytest.approx(16.1)
    assert short[0]["required_value"] == 27.0
    assert short[0]["severity"] == "warning"
    assert "envelope source: https://example.test/datasheet.pdf#page=2" in short[0]["message"]
    # The same 16.1 mm model is not the approved one either.
    assert findings[RULE_NOMINAL_MODEL][0]["items"] == ["C1", "C3"]
    assert "not the approved model radial_full.step" in findings[RULE_NOMINAL_MODEL][0]["message"]
    # The approved 27 mm model, on either face, raises nothing.
    assert check_package_envelopes(pcb).host_library_refs == 0


def test_tails_are_measured_below_the_datum_and_reported_separately(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_stub.step"))
    _write_sidecar(pcb, _record(approved_model="radial_stub.step"))

    findings = _by_rule(pcb)

    assert set(findings) == {RULE_SHORT_TAIL}
    assert (
        "C1 (F.Cu): tails 1.000 mm below the seating datum"
        in findings[RULE_SHORT_TAIL][0]["message"]
    )
    assert findings[RULE_SHORT_TAIL][0]["actual_value"] == pytest.approx(1.0)
    assert findings[RULE_SHORT_TAIL][0]["required_value"] == 3.0


def test_the_approved_project_relative_model_is_recognised(radial: Path):
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/radial_full.step"),
        _model("C2", "radial_full.step", layer="B.Cu"),
    )
    _write_sidecar(pcb, _record(approved_model="${KIPRJMOD}/radial_full.step"))

    assert _by_rule(pcb) == {}


def test_without_an_approved_model_every_model_is_nominal(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_full.step"))
    _write_sidecar(pcb, _record(approved_model=None))

    findings = _by_rule(pcb)

    assert set(findings) == {RULE_NOMINAL_MODEL}
    assert (
        "no approved_model is declared for this package"
        in findings[RULE_NOMINAL_MODEL][0]["message"]
    )


def test_an_approved_model_that_is_not_in_the_project_is_reported(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_full.step"))
    _write_sidecar(pcb, _record(approved_model="gone.step"))

    findings = _by_rule(pcb)

    assert "'gone.step' is not in the project" in findings[RULE_NOMINAL_MODEL][0]["message"]


def test_a_missing_datum_is_an_unknown_never_a_pass(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_short.step"))
    _write_sidecar(pcb, _record(seating_datum_mm=None))

    findings = _by_rule(pcb)

    assert RULE_SHORT_BODY not in findings
    unknown = findings[RULE_DATUM_MISSING]
    assert len(unknown) == 1
    assert "envelope cannot be judged, seating_datum_mm not declared" in unknown[0]["message"]
    assert "spans 19.100 mm along Z; body and tails not separated" in unknown[0]["message"]
    # The model is still known not to be the approved one.
    assert RULE_NOMINAL_MODEL in findings


def test_a_record_that_declares_no_dimension_is_an_unknown(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_full.step"))
    _write_sidecar(
        pcb,
        _record(max_body_height_mm=None, max_tail_depth_mm=None, approved_model="radial_full.step"),
    )

    findings = _by_rule(pcb)

    assert set(findings) == {RULE_DATUM_MISSING}
    assert (
        "max_body_height_mm, max_tail_depth_mm not declared"
        in findings[RULE_DATUM_MISSING][0]["message"]
    )


def test_a_tail_only_record_judges_the_tails(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_stub.step"))
    _write_sidecar(pcb, _record(max_body_height_mm=None, approved_model="radial_stub.step"))

    assert set(_by_rule(pcb)) == {RULE_SHORT_TAIL}


def test_missing_models_are_reported_not_skipped(radial: Path):
    pcb = _write_board(
        radial,
        _no_model("C1"),
        _model("C2", "${KIPRJMOD}/gone.step"),
        _model("C3", "${KIPRJMOD}/radial_full.step", hide=True),
    )
    _write_sidecar(pcb, _record())

    missing = _by_rule(pcb)[RULE_MODEL_MISSING]

    assert len(missing) == 1
    assert missing[0]["items"] == ["C1", "C2", "C3"]
    message = missing[0]["message"]
    assert "C1 (F.Cu): footprint has no model" in message
    assert "C2 (F.Cu): ${KIPRJMOD}/gone.step: model file not found" in message
    assert "C3 (F.Cu): every model is hidden" in message


def test_unreadable_models_are_reported_not_skipped(radial: Path):
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/not_a_step.step"),
        _model("C2", "${KIPRJMOD}/empty.step"),
        _model("C3", "kicad-embed://blob.step"),
    )
    _write_sidecar(pcb, _record())

    unreadable = _by_rule(pcb)[RULE_MODEL_UNREADABLE]

    assert len(unreadable) == 1
    assert unreadable[0]["items"] == ["C1", "C2", "C3"]
    message = unreadable[0]["message"]
    assert "no ISO-10303 header" in message
    assert "no solid geometry" in message
    assert "embedded model data is not read" in message


def test_offset_scale_and_rotation_are_honoured(radial: Path):
    pcb = _write_board(
        radial,
        # Lifted clear of the board and turned on the board: the datum moves
        # with the model, so the can still reads 27 mm from it.
        _model("C1", "${KIPRJMOD}/radial_full.step", offset="1 -2 5", rotate="0 0 90"),
        _model("C2", "${KIPRJMOD}/radial_full.step", offset="0 0 -0.5"),
        # Scaled up: 16.1 mm becomes 32.2 mm, which meets the envelope.
        _model("C3", "${KIPRJMOD}/radial_short.step", scale="1 1 2", rotate="0 0 180"),
        # Scaled down: 27 mm becomes 13.5 mm.
        _model("C4", "${KIPRJMOD}/radial_full.step", scale="1 1 0.5"),
    )
    _write_sidecar(pcb, _record())

    findings = _by_rule(pcb)

    # C1 and C2 (lifted, sunk, turned) both read 27 mm from a datum that moves
    # with the model and raise nothing.
    assert set(findings) == {RULE_SHORT_BODY, RULE_SHORT_TAIL, RULE_NOMINAL_MODEL}
    assert findings[RULE_SHORT_BODY][0]["items"] == ["C4"]
    assert "body 13.500 mm" in findings[RULE_SHORT_BODY][0]["message"]
    # Half scale undersells the tails too: 1.5 mm against a 3 mm worst case.
    assert findings[RULE_SHORT_TAIL][0]["items"] == ["C4"]
    assert "tails 1.500 mm" in findings[RULE_SHORT_TAIL][0]["message"]
    # C3's doubled can (32.2 mm, tails 6 mm) meets the envelope in both
    # directions but is still not the approved model.
    assert findings[RULE_NOMINAL_MODEL][0]["items"] == ["C3"]


def test_a_tilted_model_says_so(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_full.step", rotate="90 0 0"))
    _write_sidecar(pcb, _record(approved_model="radial_full.step"))

    report = check_package_envelopes(pcb)

    short = [v for v in report.results.violations if v.rule_id == RULE_SHORT_BODY]
    assert len(short) == 1
    assert "body 5.000 mm" in short[0].message
    assert (
        "seating plane tilted by the model rotation; read along the board normal"
        in short[0].message
    )


def test_tolerance_keeps_authoring_roundoff_from_flagging(radial: Path):
    write_radial_step(radial / "just_under.step", height=27.0 - ENVELOPE_TOLERANCE_MM / 2)
    write_radial_step(radial / "under.step", height=27.0 - ENVELOPE_TOLERANCE_MM * 2)
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/just_under.step"),
        _model("C2", "${KIPRJMOD}/under.step"),
    )
    _write_sidecar(pcb, _record(approved_model="just_under.step"))

    findings = _by_rule(pcb)

    assert findings[RULE_SHORT_BODY][0]["items"] == ["C2"]


def test_references_are_grouped_into_one_finding_per_package(radial: Path):
    pcb = _write_board(
        radial,
        *(_model(f"C{i}", "${KIPRJMOD}/radial_short.step") for i in range(1, 41)),
    )
    _write_sidecar(pcb, _record(references=[f"C{i}" for i in range(1, 41)], lib_id=None))

    report = check_package_envelopes(pcb)

    short = [v for v in report.results.violations if v.rule_id == RULE_SHORT_BODY]
    assert len(short) == 1
    assert list(short[0].items) == [f"C{i}" for i in range(1, 41)]
    assert short[0].message.count("body 16.100 mm") == 40


def test_a_record_matches_by_lib_id_or_by_reference(radial: Path):
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/radial_short.step"),
        _model("C2", "${KIPRJMOD}/radial_short.step", lib_id="Other:Part"),
        _model("C3", "${KIPRJMOD}/radial_short.step", lib_id="Other:Part"),
    )
    _write_sidecar(pcb, _record(lib_id=None, references=["C1", "C2"]))

    short = _by_rule(pcb)[RULE_SHORT_BODY]

    assert short[0]["items"] == ["C1", "C2"]


def test_a_declared_reference_that_is_not_on_the_board_is_reported(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_full.step"))
    _write_sidecar(pcb, _record(lib_id=None, references=["C1", "C40", "C41"]))

    findings = _by_rule(pcb)

    assert set(findings) == {RULE_NOT_PLACED}
    assert findings[RULE_NOT_PLACED][0]["items"] == ["C40", "C41"]
    assert (
        "declared reference(s) not on the board: C40, C41"
        in findings[RULE_NOT_PLACED][0]["message"]
    )


def test_a_record_for_another_part_judges_nothing(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_short.step"))
    _write_sidecar(pcb, _record(lib_id="Other:Part"))

    assert _by_rule(pcb) == {}


# ----------------------------------------------- host library models


def _library_env(monkeypatch: pytest.MonkeyPatch, model_dir: Path) -> None:
    for var in ("KICAD7", "KICAD8", "KICAD9", "KICAD10"):
        monkeypatch.setenv(f"{var}_3DMODEL_DIR", str(model_dir))


def test_a_stock_library_model_is_nominal_on_every_host_and_only_noted_here(
    radial: Path, monkeypatch: pytest.MonkeyPatch
):
    """The manufacturing case: a plausible stock can, 16.1 mm where 27 mm is
    permitted.  The serialized verdict is the host-independent one; the
    measurement that needs the library goes to stderr, so evidence bytes never
    depend on which libraries a host has (#7743)."""
    stock = radial / "stock"
    stock.mkdir()
    write_radial_step(stock / "CP_Radial_D10.0mm_P5.00mm.step", height=16.1)
    _library_env(monkeypatch, stock)
    pcb = _write_board(
        radial, _model("C1", "${KICAD10_3DMODEL_DIR}/CP_Radial_D10.0mm_P5.00mm.step")
    )
    _write_sidecar(pcb, _record())

    report = check_package_envelopes(pcb)
    rules = {v.rule_id for v in report.results.violations}

    assert rules == {RULE_NOMINAL_MODEL}
    assert report.host_library_refs == 1
    assert any("measures 16.100 mm body / 3.000 mm tails" in note for note in report.notes)
    assert any("not a finding" in note for note in report.notes)


def test_a_stock_model_absent_on_this_host_is_still_nominal_and_noted(
    radial: Path, monkeypatch: pytest.MonkeyPatch
):
    _library_env(monkeypatch, radial / "no_such_dir")
    pcb = _write_board(
        radial, _model("C1", "${KICAD10_3DMODEL_DIR}/CP_Radial_D10.0mm_P5.00mm.step")
    )
    _write_sidecar(pcb, _record())

    report = check_package_envelopes(pcb)

    assert {v.rule_id for v in report.results.violations} == {RULE_NOMINAL_MODEL}
    assert report.host_library_refs == 1
    assert any("not measured on this host" in note for note in report.notes)


def test_an_absolute_model_path_is_treated_as_host_library(
    radial: Path, monkeypatch: pytest.MonkeyPatch
):
    _library_env(monkeypatch, radial / "no_such_dir")
    pcb = _write_board(radial, _model("C1", str(radial / "radial_short.step")))
    _write_sidecar(pcb, _record(approved_model="radial_short.step"))

    report = check_package_envelopes(pcb)

    # Even the right file, by an absolute path, is not the approved *project* model.
    assert {v.rule_id for v in report.results.violations} == {RULE_NOMINAL_MODEL}
    assert report.host_library_refs == 1


def test_a_solid_no_product_references_does_not_move_the_measurement(tmp_path: Path):
    write_radial_step(tmp_path / "orphan.step", height=16.1)
    path = tmp_path / "orphan.step"
    text = path.read_text()
    extra = (
        "#900=CARTESIAN_POINT('',(0.,0.,32.));\n#901=VERTEX_POINT('',#900);\n"
        "#902=CARTESIAN_POINT('',(0.,0.,40.));\n#903=VERTEX_POINT('',#902);\n"
        "#904=EDGE_CURVE('',#901,#903,#900,.T.);\n#905=ORIENTED_EDGE('',*,*,#904,.T.);\n"
        "#906=EDGE_LOOP('',(#905));\n#907=FACE_OUTER_BOUND('',#906,.T.);\n"
        "#908=ADVANCED_FACE('',(#907),#900,.T.);\n#909=CLOSED_SHELL('',(#908));\n"
        "#910=MANIFOLD_SOLID_BREP('construction',#909);\n"
    )
    path.write_text(text.replace("ENDSEC;\nEND-ISO", extra + "ENDSEC;\nEND-ISO"))

    body = place_solid(path.read_text(), ModelTransform())

    assert (body.z_min, body.z_max) == (-3.0, 16.1)


def test_model_order_does_not_change_the_datum(radial: Path):
    write_box_step(radial / "insert.step")
    results = {}
    for name, models in (
        ("ab", ("radial_short.step", "insert.step")),
        ("ba", ("insert.step", "radial_short.step")),
    ):
        fp = (
            f'(footprint "{LIB_ID}" (layer "F.Cu") (at 100 100)\n'
            '  (property "Reference" "C1")\n'
            + "".join(
                f'  (model "{m}" (offset (xyz 0 0 {"5" if m == "insert.step" else "0"})) '
                "(scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n"
                for m in models
            )
            + ")\n"
        )
        pcb = _write_board(radial, fp, name=name)
        _write_sidecar(pcb, _record(approved_model="radial_short.step"))
        finding = _by_rule(pcb)[RULE_SHORT_BODY][0]
        results[name] = (finding["items"], finding["actual_value"])

    assert results["ab"] == results["ba"] == (["C1"], 16.1)


def test_a_host_library_file_being_unreadable_does_not_change_portable_evidence(
    radial: Path, monkeypatch: pytest.MonkeyPatch
):
    stock = radial / "stock"
    stock.mkdir()
    _library_env(monkeypatch, stock)
    pcb = _write_board(radial, _model("C1", "${KICAD10_3DMODEL_DIR}/library.step"))
    _write_sidecar(pcb, _record())
    absent = check_package_envelopes(pcb)
    (stock / "library.step").write_text("hello\n", encoding="utf-8")
    present = check_package_envelopes(pcb)

    assert [v.to_dict() for v in present.results.violations] == [
        v.to_dict() for v in absent.results.violations
    ]
    assert present.host_library_refs == absent.host_library_refs == 1
    assert any("no ISO-10303 header" in note for note in present.notes)


# ------------------------------------------------------- malformed sidecar


@pytest.mark.parametrize(
    "text, problem",
    [
        ("{not json", "unreadable"),
        ('{"version": 2, "packages": []}', "not a version 1"),
        ('{"packages": []}', "not a version 1"),
        ('{"version": 1}', "missing 'packages' list"),
        ('{"version": 1, "packages": [], "extra": 1}', "unknown key(s) extra"),
    ],
)
def test_a_malformed_sidecar_file_is_reported(radial: Path, text: str, problem: str):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_short.step"))
    package_envelope_sidecar_path(pcb).write_text(text, encoding="utf-8")

    malformed = _by_rule(pcb)[RULE_MALFORMED]

    assert len(malformed) == 1
    assert problem in malformed[0]["message"]


@pytest.mark.parametrize(
    "record, problem",
    [
        ("not an object", "packages[0]: the entry is not a JSON object"),
        (_record(lib_id=None, references=None), "names neither a lib_id nor references"),
        (_record(lib_id=""), "lib_id must be a non-empty string"),
        (_record(references=[]), "references must be a non-empty list"),
        (_record(references=["C1", 3]), "references must list non-empty reference designators"),
        (_record(max_body_height_mm=-1), "max_body_height_mm must be a positive number"),
        (_record(max_body_height_mm="27"), "max_body_height_mm must be a positive number"),
        (_record(max_tail_depth_mm=-3), "max_tail_depth_mm must be a non-negative number"),
        (_record(seating_datum_mm="0"), "seating_datum_mm must be a finite number"),
        (_record(approved_model="/etc/step.step"), "is absolute; it must be project-relative"),
        (_record(approved_model="C:\\models\\x.step"), "is absolute; it must be project-relative"),
        (_record(approved_model="${KICAD10_3DMODEL_DIR}/x.step"), "may use only ${KIPRJMOD}"),
        (_record(approved_model=5), "approved_model must be a project-relative STEP path"),
        (_record(source=3), "source must be a string"),
        (_record(max_body_height=27), "unknown key(s) max_body_height"),
    ],
)
def test_malformed_records_name_the_record_and_the_key(record: Any, problem: str):
    parsed = parse_package_envelope(record, 0)

    assert isinstance(parsed, str)
    assert parsed.startswith("ADCR-S03R0SA256MB worst case: ") or parsed.startswith("packages[0]")
    assert problem in parsed


def test_a_malformed_record_does_not_stop_the_others(radial: Path):
    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/radial_short.step"),
        _model("C2", "${KIPRJMOD}/radial_short.step", lib_id="Other:Part"),
    )
    _write_sidecar(
        pcb,
        _record(),
        _record(label="broken", lib_id="Other:Part", max_body_height_mm=-1),
    )

    findings = _by_rule(pcb)

    assert findings[RULE_SHORT_BODY][0]["items"] == ["C1"]
    assert (
        "broken: max_body_height_mm must be a positive number"
        in findings[RULE_MALFORMED][0]["message"]
    )


# ------------------------------------------------------------ no sidecar


def test_without_a_sidecar_nothing_is_declared_or_reported(radial: Path):
    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_short.step"))

    assert read_package_envelope_sidecar(pcb) is None
    assert sidecar_declared(pcb) is False
    assert check_package_envelopes(pcb).results.violations == []


def test_a_default_check_run_without_the_sidecar_is_byte_identical(radial: Path):
    """``package_envelope`` adds no coverage entry without its sidecar, so a
    serialized ``kct check`` report is unchanged for every board that declares
    nothing."""
    from kicad_tools.cli.check_cmd import run_selected_checks
    from kicad_tools.schema.pcb import PCB

    pcb = _write_board(
        radial,
        _model("C1", "${KIPRJMOD}/radial_short.step"),
        _model("C2", "${KIPRJMOD}/radial_short.step", layer="B.Cu"),
        extra='(gr_line (start 90 90) (end 110 90) (layer "Edge.Cuts") (width 0.1))\n'
        '(gr_line (start 110 90) (end 110 110) (layer "Edge.Cuts") (width 0.1))\n'
        '(gr_line (start 110 110) (end 90 110) (layer "Edge.Cuts") (width 0.1))\n'
        '(gr_line (start 90 110) (end 90 90) (layer "Edge.Cuts") (width 0.1))\n',
    )
    checker = DRCChecker(PCB.load(pcb), manufacturer="jlcpcb", layers=2)

    without: dict = {}
    run_selected_checks(checker, None, set(), pcb_path=pcb, coverage=without)
    assert "package_envelope" not in without

    _write_sidecar(pcb, _record())
    with_sidecar: dict = {}
    results = run_selected_checks(checker, None, set(), pcb_path=pcb, coverage=with_sidecar)
    assert with_sidecar["package_envelope"] == cov.checked("package_envelope")
    assert {v.rule_id for v in results.violations} >= {RULE_SHORT_BODY, RULE_NOMINAL_MODEL}

    only: dict = {}
    run_selected_checks(checker, {"package_envelope"}, set(), pcb_path=pcb, coverage=only)
    assert only["package_envelope"] == cov.checked("package_envelope")


def test_an_explicit_only_without_the_sidecar_records_why_nothing_ran(radial: Path):
    from kicad_tools.cli.check_cmd import run_selected_checks
    from kicad_tools.schema.pcb import PCB

    pcb = _write_board(radial, _model("C1", "${KIPRJMOD}/radial_short.step"))
    checker = DRCChecker(PCB.load(pcb), manufacturer="jlcpcb", layers=2)

    coverage: dict = {}
    results = run_selected_checks(
        checker, {"package_envelope"}, set(), pcb_path=pcb, coverage=coverage
    )

    assert coverage["package_envelope"] == cov.skipped("package_envelope", "no_package_envelopes")
    assert results.violations == []


def test_a_host_library_envelope_reads_unknown_on_every_host(
    radial: Path, monkeypatch: pytest.MonkeyPatch
):
    from kicad_tools.cli.check_cmd import run_selected_checks
    from kicad_tools.schema.pcb import PCB

    _library_env(monkeypatch, radial / "no_such_dir")
    pcb = _write_board(
        radial, _model("C1", "${KICAD10_3DMODEL_DIR}/CP_Radial_D10.0mm_P5.00mm.step")
    )
    _write_sidecar(pcb, _record())
    checker = DRCChecker(PCB.load(pcb), manufacturer="jlcpcb", layers=2)

    coverage: dict = {}
    results = run_selected_checks(checker, None, set(), pcb_path=pcb, coverage=coverage)

    assert (
        coverage["package_envelope"].status
        == "unknown:host_library_refs (1 footprint(s); per-host detail on stderr)"
    )
    envelope_rules = {
        v.rule_id for v in results.violations if v.rule_id.startswith("package_envelope")
    }
    assert envelope_rules == {RULE_NOMINAL_MODEL}


# ------------------------------------------------------------- registration


def test_the_category_and_its_rules_are_registered():
    from kicad_tools.cli.check_categories import CHECK_CATEGORIES, DEFERRED_OPT_IN_CATEGORIES
    from kicad_tools.validate.coverage import precheck

    assert "package_envelope" in CHECK_CATEGORIES
    assert "package_envelope" not in DEFERRED_OPT_IN_CATEGORIES
    for rule_id in RULE_IDS:
        assert DRCChecker.category_for_rule(rule_id) == DRCChecker.CATEGORY_ADVISORY
    assert precheck("package_envelope", _minimal_checker(), pcb_path=None) == cov.unknown(
        "package_envelope", "needs_input:pcb_path"
    )


def _minimal_checker() -> DRCChecker:
    from kicad_tools.schema.pcb import PCB

    return DRCChecker(
        PCB.create(width=10.0, height=10.0, layers=2), manufacturer="jlcpcb", layers=2
    )


# ------------------------------------------- black-box on a real exporter

#: A board kicad-cli loads: one through-hole footprint per placement.  The
#: model block is the only thing that varies.
_KICAD_BOARD = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general (thickness 1.6))
	(paper "A4")
	(setup
		(stackup
			(layer "F.SilkS" (type "Top Silk Screen"))
			(layer "F.Paste" (type "Top Solder Paste"))
			(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
			(layer "F.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
			(layer "B.Cu" (type "copper") (thickness 0.035))
			(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
			(layer "B.Paste" (type "Bottom Solder Paste"))
			(layer "B.SilkS" (type "Bottom Silk Screen"))
			(copper_finish "None")
			(dielectric_constraints no)
		)
	)
	(layers (0 "F.Cu" signal) (31 "B.Cu" signal))
	(net 0 "")
	(net 1 "N1")
{footprints})
"""

_KICAD_FOOTPRINT = """	(footprint "Probe:Part"
		(layer "{layer}")
		(at {at})
		(property "Reference" "{ref}" (at 0 -6 0) (layer "F.SilkS"))
		(attr through_hole)
		(pad "1" thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask") (net 1 "N1"))
		(model "${{KIPRJMOD}}/{step}" (offset (xyz {offset})) (scale (xyz {scale})) (rotate (xyz {rotate})))
	)
"""


def _stl_bbox(path: Path) -> tuple[tuple[float, float], ...]:
    data = path.read_bytes()
    if data.lstrip().startswith(b"solid") and b"facet" in data[:400]:
        pts = [
            (float(a), float(b), float(c))
            for a, b, c in re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
        ]
    else:
        pts = []
        count = struct.unpack_from("<I", data, 80)[0]
        offset = 84
        for _ in range(count):
            values = struct.unpack_from("<12f", data, offset)
            offset += 50
            pts.extend((values[3 + 3 * i], values[4 + 3 * i], values[5 + 3 * i]) for i in range(3))
    return tuple((min(p[i] for p in pts), max(p[i] for p in pts)) for i in range(3))  # type: ignore[misc]


def _kicad_cli() -> str | None:
    from kicad_tools.cli.runner import find_kicad_cli

    found = find_kicad_cli()
    return str(found) if found else None


def _export(kicad_cli: str, board: Path, ref: str) -> tuple[tuple[float, float], ...]:
    out = board.with_name(f"{board.stem}-{ref}.stl")
    proc = subprocess.run(
        [
            kicad_cli,
            "pcb",
            "export",
            "stl",
            "--no-board-body",
            "--component-filter",
            ref,
            "--force",
            "-o",
            str(out),
            str(board),
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, f"kicad-cli export failed for {ref}: {proc.stderr}"
    return _stl_bbox(out)


def _triple(text: str) -> tuple[float, float, float]:
    values = tuple(float(v) for v in text.split())
    assert len(values) == 3
    return values  # type: ignore[return-value]


def _board(dir: Path, name: str, placements: list[tuple[str, str, str, str, str, str]]) -> Path:
    board = dir / f"{name}.kicad_pcb"
    board.write_text(
        _KICAD_BOARD.format(
            footprints="".join(
                _KICAD_FOOTPRINT.format(
                    layer=layer,
                    at=f"{100 + 15 * i} 100",
                    ref=ref,
                    step=step,
                    offset=offset,
                    scale=scale,
                    rotate=rotate,
                )
                for i, (ref, layer, step, offset, scale, rotate) in enumerate(placements)
            )
        ),
        encoding="utf-8",
    )
    return board


def test_kicad_cli_export_agrees_on_both_faces(radial: Path):
    """The Champion's acceptance check: on each face the exporter's component
    solid must measure the body from the seating datum and the tails past it,
    and must not contain the unused Z = 99 mm point."""
    kicad_cli = _kicad_cli()
    if kicad_cli is None:
        pytest.skip("needs a kicad-cli (set KCT_KICAD_DOCKER=1 for the pinned image)")
    # A 1 mm datum box with an identity transform marks the footprint plane
    # of its face in the exporter's frame.
    write_boxes_step(
        str(radial / "datum.step"),
        [StepBox(x0=0.0, y0=-1.0, x1=1.0, y1=0.0, z0=0.0, z1=1.0, rgb=(0.0, 0.0, 1.0))],
        product="datum",
    )
    standoff = ModelTransform(offset=(0.0, 0.0, 0.085))
    placements = [
        ("U1", "F.Cu", "datum.step", "0 0 0", "1 1 1", "0 0 0"),
        ("C1", "F.Cu", "radial_short.step", "0 0 0.085", "1 1 1", "0 0 0"),
        ("C2", "F.Cu", "radial_full.step", "0 0 0.085", "1 1 1", "0 0 0"),
        ("C5", "F.Cu", "radial_full.step", "0 0 0.5", "1 1 1", "0 0 90"),
        ("U2", "B.Cu", "datum.step", "0 0 0", "1 1 1", "0 0 0"),
        ("C3", "B.Cu", "radial_short.step", "0 0 0.085", "1 1 1", "0 0 0"),
        ("C4", "B.Cu", "radial_full.step", "0 0 0.085", "1 1 1", "0 0 0"),
    ]
    board = _board(radial, "kicad_radial", placements)
    bbox = {ref: _export(kicad_cli, board, ref) for ref, *_ in placements}

    assert bbox["U1"][2][1] - bbox["U1"][2][0] == pytest.approx(1.0, abs=1e-3)
    assert bbox["U2"][2][1] - bbox["U2"][2][0] == pytest.approx(1.0, abs=1e-3)
    plane_f = bbox["U1"][2][0]  # the front footprint plane: model Z = 0
    plane_b = bbox["U2"][2][1]  # the back plane: model Z = 0 mirrors to the top of the box
    for plane, sign, short, full in ((plane_f, 1.0, "C1", "C2"), (plane_b, -1.0, "C3", "C4")):
        for ref, step, height in (
            (short, "radial_short.step", 16.1),
            (full, "radial_full.step", 27.0),
        ):
            lo, hi = bbox[ref][2]
            body = (hi - plane) if sign > 0 else (plane - lo)
            tail = (plane - lo) if sign > 0 else (hi - plane)
            # From the seating datum: 16.100 / 27.000 of body, 3.000 of tails.
            # From the laminate each would read 0.085 mm differently.
            assert body == pytest.approx(height + 0.085, abs=1e-3), (ref, "body")
            assert tail == pytest.approx(3.0 - 0.085, abs=1e-3), (ref, "tail")
            if step == "radial_short.step":
                # The unused construction point at Z = 99 mm is not in the solid.
                assert max(abs(lo), abs(hi)) < 20.0
            placed = measure_step_solid(radial / step, standoff)
            assert placed.z_max - standoff.placed_z((0.0, 0.0, 0.0)) == pytest.approx(height)
            assert standoff.placed_z((0.0, 0.0, 0.0)) - placed.z_min == pytest.approx(3.0)
            assert placed.z_max - placed.z_min == pytest.approx(hi - lo, abs=1e-3), ref

    # A placement turned on the board keeps its height above the datum.
    lo, hi = bbox["C5"][2]
    assert hi - plane_f == pytest.approx(27.5, abs=1e-3)
    turned = measure_step_solid(
        radial / "radial_full.step", ModelTransform(offset=(0.0, 0.0, 0.5), rotate=(0.0, 0.0, 90.0))
    )
    assert turned.z_max - 0.5 == pytest.approx(27.0)
    assert turned.z_min == pytest.approx(-2.5)


def _stl_points(
    corners: Iterable[tuple[float, float, float]],
    offset: tuple[float, float, float],
    scale: tuple[float, float, float],
    rotate: tuple[float, float, float],
    *,
    back: bool,
    at_x: float,
    plane: float,
) -> list[tuple[float, float, float]]:
    """The exporter's expected vertices: Rz(-rz) . Ry(-ry) . Rx(-rx) . (S p) + o
    in a y-up model frame, then the board frame (front: -y; back: +y, -z)."""
    ax, ay, az = (-math.radians(v) for v in rotate)
    cx, sx, cy, sy, cz, sz = (
        math.cos(ax),
        math.sin(ax),
        math.cos(ay),
        math.sin(ay),
        math.cos(az),
        math.sin(az),
    )
    rows = (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )
    out = []
    for corner in corners:
        q = [p * s for p, s in zip(corner, scale, strict=True)]
        r = [sum(row[k] * q[k] for k in range(3)) + o for row, o in zip(rows, offset, strict=True)]
        board = (r[0], r[1], -r[2]) if back else (r[0], -r[1], r[2])
        out.append((at_x + board[0], -(100.0 + board[1]), plane + board[2]))
    return out


def test_kicad_cli_export_agrees_on_offset_scale_and_rotation(radial: Path):
    """The transform convention, live: for every offset, scale and rotation
    axis the exporter's solid must sit where the convention puts the model's
    eight corners, on either face."""
    kicad_cli = _kicad_cli()
    if kicad_cli is None:
        pytest.skip("needs a kicad-cli (set KCT_KICAD_DOCKER=1 for the pinned image)")
    cases = [
        ("U1", "F.Cu", "0 0 0", "1 1 1", "0 0 0"),
        ("U2", "F.Cu", "1 2 3", "1 1 1", "0 0 0"),
        ("U3", "F.Cu", "0 0 0", "1 1 1", "90 0 0"),
        ("U4", "F.Cu", "0 0 0", "1 1 1", "-90 0 0"),
        ("U5", "F.Cu", "0 0 0", "1 1 1", "0 90 0"),
        ("U6", "F.Cu", "0 0 0", "1 1 1", "0 0 90"),
        ("U7", "F.Cu", "1 0 0", "2 3 4", "0 0 0"),
        ("U8", "F.Cu", "0 1 0", "1 1 1", "90 0 0"),
        ("U9", "F.Cu", "0.5 -1 2", "1 1 1", "30 60 90"),
        ("U10", "F.Cu", "0 0 0", "2 0.5 3", "30 60 90"),
        ("U11", "F.Cu", "0 0 0", "1 1 1", "90 90 0"),
        ("U12", "B.Cu", "0 0 0", "1 1 1", "0 0 0"),
        ("U13", "B.Cu", "0.5 -1 2", "1 1 1", "30 60 90"),
        ("U14", "B.Cu", "1 2 3", "2 3 4", "0 0 0"),
        ("U15", "B.Cu", "0 0 0", "1 1 1", "90 0 0"),
    ]
    board = _board(radial, "kicad_boxes", [(r, l, "box.step", o, s, z) for r, l, o, s, z in cases])
    bbox = {ref: _export(kicad_cli, board, ref) for ref, *_ in cases}
    plane_f = bbox["U1"][2][0]
    plane_b = bbox["U12"][2][1]
    corners = [(x, y, z) for x in (0.0, 2.0) for y in (0.0, 4.0) for z in (0.0, 10.0)]

    for i, (ref, layer, offset, scale, rotate) in enumerate(cases):
        back = layer == "B.Cu"
        expected = _stl_points(
            corners,
            _triple(offset),
            _triple(scale),
            _triple(rotate),
            back=back,
            at_x=100.0 + 15.0 * i,
            plane=plane_b if back else plane_f,
        )
        for axis in range(3):
            assert bbox[ref][axis][0] == pytest.approx(min(p[axis] for p in expected), abs=1e-3), (
                ref,
                axis,
            )
            assert bbox[ref][axis][1] == pytest.approx(max(p[axis] for p in expected), abs=1e-3), (
                ref,
                axis,
            )
        # And the module's own model-frame numbers agree with the exporter's
        # solid: the same span, and the same place relative to the footprint
        # plane.  A back-side footprint mirrors the model through the board,
        # so the model's +z (away from the seating face) is the exporter's -z.
        placed = measure_step_solid(
            radial / "box.step",
            ModelTransform(offset=_triple(offset), scale=_triple(scale), rotate=_triple(rotate)),
        )
        assert placed.z_max - placed.z_min == pytest.approx(
            bbox[ref][2][1] - bbox[ref][2][0], abs=1e-3
        ), ref
        lo, hi = bbox[ref][2]
        if back:
            assert plane_b - hi == pytest.approx(placed.z_min, abs=1e-3), ref
            assert plane_b - lo == pytest.approx(placed.z_max, abs=1e-3), ref
        else:
            assert lo - plane_f == pytest.approx(placed.z_min, abs=1e-3), ref
            assert hi - plane_f == pytest.approx(placed.z_max, abs=1e-3), ref
