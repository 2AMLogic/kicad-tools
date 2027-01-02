"""A declared placement centre survives the BOM's library prefix (issue #12144).

The CPL ships the BOM's ``lib:name`` package form (#8569) while a placement
centre belongs to the exact footprint on the board (#10936).  The export and
``kct readiness`` must resolve both the same way.
"""

from __future__ import annotations

import csv
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.cli.readiness_cmd import _cpl_rotation_state, _verify_cpl_rotations
from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage
from kicad_tools.export.pnp import PnPExportConfig, extract_placements, extract_tht_exclusions
from kicad_tools.export.rotation_overrides import SIDECAR_NAME
from kicad_tools.schema.pcb import PCB

_SMD_PAD = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}"))'
_THT_PAD = '(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu" "*.Mask"))'


def _footprint(ref, name, x, *, layer="F.Cu", angle=0, attr="smd", lcsc=""):
    pad = _THT_PAD if "through_hole" in attr else _SMD_PAD.format(layer=layer)
    code = f'(property "LCSC" "{lcsc}")' if lcsc else ""
    return (
        f'(footprint "{name}" (layer "{layer}") (at {x} 20 {angle}) (attr {attr})'
        f' (property "Reference" "{ref}") (property "Value" "{ref}-part") {code} {pad})'
    )


def _symbol(ref, footprint, *, dnp=False):
    return (
        f'(symbol (lib_id "Demo:Device") (at 25.4 25.4 0) (unit 1) (in_bom yes) (on_board yes)'
        f" (dnp {'yes' if dnp else 'no'})"
        f' (property "Reference" "{ref}") (property "Value" "{ref}-part")'
        f' (property "Footprint" "{footprint}"))'
    )


def _project(tmp_path: Path, footprints, symbols, *, sidecar=None, aux=None) -> Path:
    """Write a board, its schematic and (optionally) the centre sidecar."""
    setup = f"(setup (aux_axis_origin {aux[0]} {aux[1]}))" if aux else ""
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "test") '
        f'(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) {setup} ' + " ".join(footprints) + ")"
    )
    (tmp_path / "board.kicad_sch").write_text(
        '(kicad_sch (version 20231120) (generator "eeschema") ' + " ".join(symbols) + ")"
    )
    if sidecar is not None:
        (tmp_path / SIDECAR_NAME).write_text(sidecar)
    return pcb


def _export(pcb: Path, out: Path, **config):
    config.setdefault("include_gerbers", False)
    config.setdefault("auto_lcsc", False)
    package = AssemblyPackage(
        pcb, pcb.with_suffix(".kicad_sch"), "jlcpcb", AssemblyConfig(**config)
    )
    result = package.export(out)
    assert result.success, result.errors
    return result


def _rows(cpl: Path) -> dict[str, dict[str, str]]:
    with cpl.open(newline="") as stream:
        return {row["Designator"]: row for row in csv.DictReader(stream)}


def _xy(row: dict[str, str]) -> tuple[float, float]:
    return (float(row["Mid X"].removesuffix("mm")), float(row["Mid Y"].removesuffix("mm")))


def _options(pcb: Path, out: Path, **extra):
    return SimpleNamespace(
        assembly=True, pcb=pcb, output_dir=out, manufacturer="jlcpcb", include_tht=False, **extra
    )


def _edit_mid_x(cpl: Path, reference: str) -> None:
    rows = list(_rows(cpl).values())
    next(row for row in rows if row["Designator"] == reference)["Mid X"] = "0.0000mm"
    with cpl.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def _assert_readiness_rederives_the_export(pcb: Path, out: Path, result, **options) -> None:
    """Readiness re-derives the very rows the export wrote, and accepts its CPL."""
    review, problem = _cpl_rotation_state(_options(pcb, out, **options))
    assert problem is None
    exported = result.rotation_review
    assert review.to_report() == exported.to_report()
    assert review.cpl_centers_mm == exported.cpl_centers_mm
    assert review.rotations == exported.rotations
    assert _verify_cpl_rotations(_options(pcb, out, **options)) == []


# U1 is bare on the board and qualified in the schematic, U2 is qualified on
# both, and U3 shares the bare name in an unrelated library.  U1 and U2 ship
# under the same package name.
_THREE = (
    [
        _footprint("U1", "Module", 10),
        _footprint("U2", "Demo:Module", 30),
        _footprint("U3", "Other:Module", 50),
    ],
    [
        _symbol("U1", "Demo:Module"),
        _symbol("U2", "Demo:Module"),
        _symbol("U3", "Other:Module"),
    ],
)
_ORIGINS = {"U1": (10.0, -20.0), "U2": (30.0, -20.0), "U3": (50.0, -20.0)}


@pytest.mark.parametrize(
    ("sidecar", "moved", "keys", "unmatched"),
    [
        pytest.param(
            "centers_by_footprint_mm: {Module: [2, 1]}\n",
            {"U1": (12.0, -21.0)},
            {"U1": (2.0, 1.0)},
            [],
            id="bare-key-moves-only-the-bare-board-footprint",
        ),
        pytest.param(
            "centers_by_footprint_mm: {'Demo:Module': [2, 1]}\n",
            {"U1": (12.0, -21.0), "U2": (32.0, -21.0)},
            {"U1": (2.0, 1.0), "U2": (2.0, 1.0)},
            [],
            id="qualified-only-key-is-the-fallback",
        ),
        pytest.param(
            "centers_by_footprint_mm: {Module: [0.25, 0.5], 'Demo:Module': [0.75, 0.25]}\n",
            {"U1": (10.25, -20.5), "U2": (30.75, -20.25)},
            {"U1": (0.25, 0.5), "U2": (0.75, 0.25)},
            [],
            id="conflicting-keys-each-part-keeps-its-board-calibration",
        ),
        pytest.param(
            "centers_by_footprint_mm: {'Elsewhere:Module': [2, 1]}\n",
            {},
            {},
            ["centers_by_footprint_mm:Elsewhere:Module"],
            id="unrelated-library-key-moves-nothing",
        ),
        pytest.param(None, {}, {}, [], id="no-sidecar"),
    ],
)
def test_center_follows_the_board_footprint_under_a_shared_package_name(
    tmp_path, sidecar, moved, keys, unmatched
):
    pcb = _project(tmp_path, *_THREE, sidecar=sidecar)
    out = tmp_path / "out"
    result = _export(pcb, out)

    rows = _rows(result.pnp_path)
    # #8569 stands: the CPL ships the BOM's qualified form for both parts.
    assert [rows[ref]["Package"] for ref in ("U1", "U2", "U3")] == [
        "Demo:Module",
        "Demo:Module",
        "Other:Module",
    ]
    with result.bom_path.open(newline="") as stream:
        bom = {
            ref: row["Footprint"]
            for row in csv.DictReader(stream)
            for ref in row["Designator"].split(",")
        }
    assert bom == {ref: row["Package"] for ref, row in rows.items()}

    assert {ref: _xy(row) for ref, row in rows.items()} == pytest.approx({**_ORIGINS, **moved})
    review = result.rotation_review
    assert review.centers_by_reference_mm == keys
    assert review.cpl_centers_mm == pytest.approx(moved)
    assert review.unmatched_overrides == unmatched

    _assert_readiness_rederives_the_export(pcb, out, result)
    for reference in moved:
        _edit_mid_x(result.pnp_path, reference)
        assert any(
            f"position for {reference} " in problem
            for problem in _verify_cpl_rotations(_options(pcb, out))
        )


def test_regenerating_the_package_is_stable(tmp_path):
    """The issue's reproduction: the untouched CPL passes, and so does a second export."""
    pcb = _project(
        tmp_path,
        [_footprint("U1", "Module", 10)],
        [_symbol("U1", "Demo:Module")],
        sidecar="centers_by_footprint_mm: {Module: [2, 1]}\n",
    )
    out = tmp_path / "out"
    first = _export(pcb, out).pnp_path.read_text()
    assert first.splitlines()[1] == "U1,U1-part,Demo:Module,12.0000mm,-21.0000mm,0.0,Top"
    assert _verify_cpl_rotations(_options(pcb, out)) == []
    assert _export(pcb, out).pnp_path.read_text() == first
    assert _verify_cpl_rotations(_options(pcb, out)) == []


@pytest.mark.parametrize("layer", ["F.Cu", "B.Cu"])
@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("include_bom", [True, False])
@pytest.mark.parametrize("smt_only", [True, False])
def test_prefixed_package_matches_the_unprefixed_control_with_an_aux_origin(
    tmp_path, layer, angle, include_bom, smt_only
):
    """Only the schematic's library prefix differs; the centre must not."""
    sidecar = "centers_by_footprint_mm: {Module: [2, 1]}\n"
    config = {"include_bom": include_bom, "smt_only": smt_only}

    def build(name: str, schematic_footprint: str):
        root = tmp_path / name
        root.mkdir()
        pcb = _project(
            root,
            [_footprint("U1", "Module", 10, layer=layer, angle=angle)],
            [_symbol("U1", schematic_footprint)],
            sidecar=sidecar,
            aux=(3, 7),
        )
        return pcb, root / "out", _export(pcb, root / "out", **config)

    control_pcb, control_out, control = build("control", "Module")
    pcb, out, result = build("prefixed", "Demo:Module")

    row, control_row = _rows(result.pnp_path)["U1"], _rows(control.pnp_path)["U1"]
    assert (row["Package"], control_row["Package"]) == ("Demo:Module", "Module")
    assert {k: v for k, v in row.items() if k != "Package"} == {
        k: v for k, v in control_row.items() if k != "Package"
    }
    # The centre moved the row off the footprint origin, in the aux-origin frame.
    assert _xy(row) != pytest.approx((10 - 3, 7 - 20))
    assert result.rotation_review.centers_by_reference_mm == {"U1": (2.0, 1.0)}
    assert result.pnp_placement_count == 1

    _assert_readiness_rederives_the_export(control_pcb, control_out, control)
    _assert_readiness_rederives_the_export(pcb, out, result)
    _edit_mid_x(result.pnp_path, "U1")
    assert any("position for U1 " in p for p in _verify_cpl_rotations(_options(pcb, out)))


def test_filters_and_rotation_precedence_see_the_shipped_package_name(tmp_path):
    """DNP, THT and side filters and the rotation sources are unchanged by the centre."""
    sot = "Package_TO_SOT_SMD:SOT-23"
    header = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
    pcb = _project(
        tmp_path,
        [
            _footprint("Q1", "SOT-23", 10),  # shipped-table glob, +180
            _footprint("Q2", "SOT-23", 20, lcsc="C123"),  # by_lcsc beats the glob
            _footprint("Q3", "SOT-23", 30),  # by_reference beats everything
            _footprint("Q4", "SOT-23", 40, layer="B.Cu"),
            _footprint("Q5", "SOT-23", 50, attr="smd dnp"),
            _footprint("J1", "PinHeader_1x02_P2.54mm_Vertical", 60, attr="through_hole"),
        ],
        [
            *(_symbol(f"Q{n}", sot, dnp=n == 5) for n in range(1, 6)),
            _symbol("J1", header),
        ],
        sidecar=(
            "by_reference: {Q3: 90}\nby_lcsc: {C123: 270}\n"
            "centers_by_footprint_mm: {SOT-23: [2, 1]}\n"
        ),
    )
    out = tmp_path / "out"
    pnp_config = PnPExportConfig(top_only=True, exclude_tht=True)
    result = _export(pcb, out, pnp_config=pnp_config)

    rows = _rows(result.pnp_path)
    assert sorted(rows) == ["Q1", "Q2", "Q3"]  # Q4 bottom, Q5 DNP, J1 through-hole
    assert {row["Package"] for row in rows.values()} == {sot}
    assert {ref: float(row["Rotation"]) for ref, row in rows.items()} == {
        "Q1": 180.0,
        "Q2": 270.0,
        "Q3": 90.0,
    }
    assert {ref: _xy(row) for ref, row in rows.items()} == pytest.approx(
        {"Q1": (12.0, -21.0), "Q2": (22.0, -21.0), "Q3": (32.0, -21.0)}
    )
    review = result.rotation_review
    assert [(a["reference"], a["source"], a["key"]) for a in review.applied] == [
        ("Q1", "footprint_glob", sot),
        ("Q2", "by_lcsc", "C123"),
        ("Q3", "by_reference", "Q3"),
    ]
    assert result.rotation_corrections_applied == 3
    assert (result.pnp_placement_count, result.pnp_layers) == (3, ["top"])
    # The hand-solder set keeps the shipped package label too.
    assert [(p.reference, p.footprint) for p in result.tht_excluded] == [("J1", header)]

    review, problem = _cpl_rotation_state(_options(pcb, out))
    assert problem is None
    # Readiness takes the fab default (THT kept, both sides), so compare the
    # rows the two placement sets share.
    exported = result.rotation_review
    assert [a for a in review.applied if a["reference"] in rows] == exported.applied
    assert {r: review.cpl_centers_mm[r] for r in rows} == exported.cpl_centers_mm
    assert {r: review.rotations[r] for r in rows} == exported.rotations


def test_an_explicit_zero_rotation_match_is_reviewed_but_not_counted(tmp_path):
    pcb = _project(
        tmp_path,
        [_footprint("U1", "Module", 10), _footprint("U2", "Module", 30)],
        [_symbol("U1", "Demo:Module"), _symbol("U2", "Demo:Module")],
        sidecar="by_reference: {U1: 0, U2: 90}\n",
    )
    result = _export(pcb, tmp_path / "out")
    assert [(a["reference"], a["degrees"]) for a in result.rotation_review.applied] == [
        ("U1", 0.0),
        ("U2", 90.0),
    ]
    assert result.rotation_corrections_applied == 1


def test_review_flags_the_uncalibrated_footprint_behind_a_shared_package_name(tmp_path):
    """One order code on two board footprints, one calibrated: the other is flagged."""
    pcb = _project(
        tmp_path,
        [
            _footprint("U1", "Module", 10, lcsc="C1"),
            _footprint("U2", "Demo:Module", 30, lcsc="C1"),
        ],
        [_symbol("U1", "Demo:Module"), _symbol("U2", "Demo:Module")],
        sidecar="centers_by_footprint_mm: {Module: [2, 1]}\n",
    )
    out = tmp_path / "out"
    result = _export(pcb, out)
    assert result.rotation_review.uncalibrated_centers == [
        {"reference": "U2", "footprint": "Demo:Module", "lcsc": "C1"}
    ]
    assert result.rotation_review.unmatched_overrides == []
    _assert_readiness_rederives_the_export(pcb, out, result)


def test_extraction_without_a_package_map_keeps_the_board_name():
    """``kct export cpl-compare`` and the public helpers pass no package map."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        pcb = _project(
            Path(tmp),
            [
                _footprint("U1", "Module", 10),
                _footprint("U2", "Demo:Module", 30),
                _footprint("J1", "Header", 50, attr="through_hole"),
            ],
            [],
        )
        footprints = list(PCB.load(pcb).footprints)
    centers = {"Module": (2.0, 1.0), "Header": (4.0, 0.0)}
    config = PnPExportConfig(centers_by_footprint_mm=centers, exclude_tht=True)

    bare = {p.reference: p for p in extract_placements(footprints, config)}
    assert {r: (p.footprint, p.center_key, p.x, p.y) for r, p in bare.items()} == {
        "U1": ("Module", "Module", 12.0, -21.0),
        "U2": ("Demo:Module", "", 30.0, -20.0),
    }

    names = {"U1": "Demo:Module", "J1": "Conn:Header"}
    mapped = {p.reference: p for p in extract_placements(footprints, config, package_names=names)}
    assert (mapped["U1"].footprint, mapped["U1"].center_key) == ("Demo:Module", "Module")
    assert (mapped["U1"].x, mapped["U1"].y) == (bare["U1"].x, bare["U1"].y)
    assert mapped["U2"] == bare["U2"]

    (dropped,) = extract_tht_exclusions(footprints, config, package_names=names)
    assert (dropped.footprint, dropped.center_key, dropped.x, dropped.y) == (
        "Conn:Header",
        "Header",
        54.0,
        -20.0,
    )
    assert extract_tht_exclusions(footprints, config)[0].footprint == "Header"
