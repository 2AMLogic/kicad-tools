"""Placement coordinates for a verified package centre (issue #10936)."""

import csv
import io
from pathlib import Path

import pytest

from kicad_tools.export.pnp import export_pnp
from kicad_tools.export.rotation_overrides import RotationOverridesError, parse_rotation_overrides
from kicad_tools.schema.pcb import PCB


@pytest.mark.parametrize(
    ("layer", "angle", "expected"),
    [
        ("F.Cu", 0, (105.45, -46.185)),
        ("F.Cu", 90, (100.185, -40.55)),
        ("B.Cu", 0, (105.45, -45.815)),
        ("B.Cu", 90, (99.815, -40.55)),
    ],
)
@pytest.mark.parametrize("size", [1.8, 3.0])
def test_verified_center_is_independent_of_lands(tmp_path, layer, angle, expected, size):
    path = tmp_path / "f.kicad_pcb"
    path.write_text(f'''(kicad_pcb (version 20240108) (generator "test")
    (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
    (footprint "Demo:Part" (layer "{layer}") (at 102 50 {angle}) (attr through_hole)
    (property "Reference" "Q1") (property "Value" "FET")
    (pad "1" thru_hole circle (at 0 0 {angle}) (size {size} {size}) (drill 1) (layers "*.Cu" "*.Mask"))
    (pad "2" thru_hole oval (at 10 2 {angle}) (size 2 3) (drill 1) (layers "*.Cu" "*.Mask"))))''')
    overrides = parse_rotation_overrides(
        b"centers_by_footprint_mm: {'Demo:Part': [5.45, 0.185]}", Path("cpl_rotations.yaml")
    )
    footprints = PCB.load(path).footprints
    cpl = export_pnp(footprints, "jlcpcb", aux_origin=(2.0, 4.0), rotation_overrides=overrides)
    row = next(csv.DictReader(io.StringIO(cpl)))
    assert tuple(float(row[k].removesuffix("mm")) for k in ("Mid X", "Mid Y")) == pytest.approx(
        expected
    )
    other = parse_rotation_overrides(
        b"centers_by_footprint_mm: {'Other:Part': [5.45, 0.185]}", Path("cpl_rotations.yaml")
    )
    assert export_pnp(footprints, "jlcpcb", rotation_overrides=other) == export_pnp(
        footprints, "jlcpcb"
    )


@pytest.mark.parametrize("value", ["false", "[1]", "[1, false]", "[.nan, 1]", "['1', 2]", "null"])
def test_center_requires_two_finite_millimeter_values(value):
    with pytest.raises(RotationOverridesError, match="center"):
        parse_rotation_overrides(
            f"centers_by_footprint_mm: {{Foo: {value}}}".encode(), Path("overrides.yaml")
        )
