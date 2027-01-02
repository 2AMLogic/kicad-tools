"""CPL rotation comparison against a previous assembly package (issue #11163)."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from kicad_tools.cli.cpl_compare_cmd import main as cpl_compare_main
from kicad_tools.core.geometry import rotate_pad_offset
from kicad_tools.export.assembly import (
    AssemblyConfig,
    AssemblyPackage,
    review_cpl_rotations,
)
from kicad_tools.export.cpl_compare import (
    STATUS_ANGLE_CHANGED,
    STATUS_ANGLE_DRIFT,
    STATUS_ORIENTATION_CHANGED,
    STATUS_PIN_FRAME_CHANGED,
    STATUS_SIDE_CHANGED,
    STATUS_UNCHANGED,
    Correction,
    CplCompareError,
    compare_cpl_rotations,
    normalise_degrees,
)

STOCK = "Package_TO_SOT_SMD:SOT-23-5"
CUSTOM = "Softstart:MCP6001_OT"
# An asymmetric numbered pattern (the issue's SOT-23-5): pins 1-3 left, 4-5 right.
SOT_PADS = ((-1.0, -0.95), (-1.0, 0.0), (-1.0, 0.95), (1.0, 0.95), (1.0, -0.95))
R_PADS = ((-0.82, 0.0), (0.82, 0.0))
DEVICES = (("U8", 10.0, 0.0), ("U26", 20.0, 90.0), ("U27", 30.0, 180.0))


def _footprint(
    ref,
    name,
    x,
    y,
    angle,
    pads,
    *,
    layer="F.Cu",
    lcsc="C116490",
    width=1.0,
    pad_shift=(0.0, 0.0),
):
    copper = "B" if layer == "B.Cu" else "F"
    pad_text = "".join(
        f'\n    (pad "{n}" smd rect (at {px + pad_shift[0]:.4f} {py + pad_shift[1]:.4f}) '
        f'(size {width} 0.6) (layers "{copper}.Cu" "{copper}.Paste" "{copper}.Mask"))'
        for n, (px, py) in enumerate(pads, 1)
    )
    return (
        f'  (footprint "{name}" (layer "{layer}") (at {x:.4f} {y:.4f} {angle % 360:g}) (attr smd)\n'
        f'    (property "Reference" "{ref}") (property "Value" "MCP6001") '
        f'(property "LCSC" "{lcsc}"){pad_text})\n'
    )


def _board(root: Path, name: str, footprints: list[str]) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.kicad_pcb"
    path.write_text(
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n' + "".join(footprints) + ")\n"
    )
    return path


def _device_board(
    root: Path,
    name: str,
    *,
    footprint=STOCK,
    width=1.0,
    turn=0.0,
    pads=SOT_PADS,
    layer="F.Cu",
    lcsc=("C116490", "C116490", "C116490"),
    move=lambda x, y: (x, y),
):
    """U8 / U26 / U27 at 0 / 90 / 180 degrees plus an 0402 resistor."""
    footprints = []
    for (ref, x, angle), part in zip(DEVICES, lcsc, strict=True):
        nx, ny = move(x, 10.0)
        footprints.append(
            _footprint(
                ref, footprint, nx, ny, angle + turn, pads, layer=layer, lcsc=part, width=width
            )
        )
    nx, ny = move(40.0, 10.0)
    footprints.append(_footprint("R1", "Resistor_SMD:R_0402", nx, ny, turn, R_PADS, lcsc="C25744"))
    return _board(root, name, footprints)


def _export(pcb: Path, out: Path) -> Path:
    """A real export of *pcb*, so the previous CPL is what the tool ships."""
    result = AssemblyPackage(
        pcb, None, "jlcpcb", AssemblyConfig(include_bom=False, include_gerbers=False)
    ).export(out)
    assert result.success, result.errors
    return out


def _add_provenance(package: Path, pcb: Path) -> None:
    """Give a shipped package the BOM and the readiness correction record."""
    review = review_cpl_rotations(pcb, "jlcpcb")
    (package / "bom_jlcpcb.csv").write_text(
        "Comment,Designator,Footprint,LCSC Part #\n"
        'MCP6001,"U26,U27,U8",Package_TO_SOT_SMD:SOT-23-5,C116490\n'
        "10k,R1,Resistor_SMD:R_0402,C25744\n",
        encoding="utf-8",
    )
    (package / "readiness.json").write_text(
        json.dumps({"cpl_rotations": review.to_report()}), encoding="utf-8"
    )


def _rows(comparison, group="same_part"):
    return {row.reference: row for row in getattr(comparison, group)}


def _digests(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# --------------------------------------------------------------------------
# The issue's five exports
# --------------------------------------------------------------------------


def test_renamed_footprint_drifts_the_exported_angle_without_moving_the_part(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    comparison = compare_cpl_rotations(custom, previous, previous_pcb=stock)

    rows = _rows(comparison)
    assert {(r.previous.angle, r.proposed.angle) for r in rows.values()} == {
        (180.0, 0.0),
        (270.0, 90.0),
        (0.0, 180.0),
    }
    for row in rows.values():
        assert row.status == STATUS_ANGLE_DRIFT
        assert row.same_part is True
        assert row.previous.footprint == STOCK and row.proposed.footprint == CUSTOM
        assert row.footprint_changed
        assert row.previous.correction == Correction(180.0, "footprint_glob")
        assert row.proposed.correction == Correction(0.0, None)
        assert row.pin_frame_rotation == 0.0
        assert row.kicad_angle_change == 0.0
        assert any("did not turn on the board" in note for note in row.notes)
    assert comparison.unchanged == 1  # R1
    assert comparison.needs_review


def test_narrower_lands_with_the_same_pad_centres_stay_comparable(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    narrow = _device_board(tmp_path, "narrow", width=0.6)
    assert (narrow.parent / "narrow.kicad_pcb").read_text().count("size 0.6 0.6") == 15

    comparison = compare_cpl_rotations(narrow, previous, previous_pcb=stock)

    assert comparison.same_part == [] and comparison.part_replaced == []
    assert (comparison.retained, comparison.unchanged) == (4, 4)
    assert comparison.needs_review is False


def test_override_restoring_the_angle_clears_the_finding_and_reports_the_source(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)
    (custom.parent / "cpl_rotations.yaml").write_text("by_lcsc:\n  C116490: 180\n")

    comparison = compare_cpl_rotations(custom, previous, previous_pcb=stock)

    rows = _rows(comparison)
    assert {r.previous.angle for r in rows.values()} == {r.proposed.angle for r in rows.values()}
    for row in rows.values():
        assert row.status == STATUS_UNCHANGED
        assert row.angle_change == 0.0
        assert row.source_changed is True
        assert row.previous.correction == Correction(180.0, "footprint_glob")
        assert row.proposed.correction == Correction(180.0, "by_lcsc")
        assert any("reproduces the previous angle" in note for note in row.notes)
    assert comparison.needs_review is False
    assert comparison.sidecar == custom.parent / "cpl_rotations.yaml"
    assert comparison.sidecar_sha256 and len(comparison.sidecar_sha256) == 64


def test_rotating_the_placements_on_the_board_is_a_genuine_orientation_change(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    turned = _device_board(tmp_path, "turned", turn=90.0)

    comparison = compare_cpl_rotations(turned, previous, previous_pcb=stock)

    rows = _rows(comparison)
    assert {(r.previous.angle, r.proposed.angle) for r in rows.values()} == {
        (180.0, 270.0),
        (270.0, 0.0),
        (0.0, 90.0),
    }
    assert {r.reference for r in rows.values()} == {"U8", "U26", "U27", "R1"}
    for row in rows.values():
        assert row.status == STATUS_ORIENTATION_CHANGED
        assert row.angle_change == 90.0 and row.pin_frame_rotation == 90.0
        assert row.source_changed is False
    assert comparison.needs_review is False


def test_without_the_previous_pcb_the_change_cannot_be_attributed(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    comparison = compare_cpl_rotations(custom, previous)

    rows = _rows(comparison)
    for row in rows.values():
        assert row.status == STATUS_ANGLE_CHANGED
        assert row.pin_frame_rotation is None
        assert row.source_changed is True
        assert row.kicad_angle_change == 0.0  # from the saved record
    assert any("numbered-pad frames are unknown" in line for line in comparison.limitations)
    assert comparison.previous_pcb is None and comparison.needs_review


# --------------------------------------------------------------------------
# Controls: board motion, side, origin, redrawn pin frame
# --------------------------------------------------------------------------


def test_rigid_board_rotation_and_translation_is_not_every_part_turning(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")

    def moved(x, y):
        rx, ry = rotate_pad_offset(x, y, 90.0)
        return rx + 5.0, ry + 3.0

    rigid = _device_board(tmp_path, "rigid", turn=90.0, move=moved)
    comparison = compare_cpl_rotations(rigid, previous, previous_pcb=stock)

    assert comparison.board_rotation == 90.0
    assert comparison.board_translation == pytest.approx((5.0, -3.0))
    assert comparison.moved == []
    assert comparison.same_part == []
    assert (comparison.retained, comparison.unchanged) == (4, 4)
    assert comparison.needs_review is False


def test_bottom_placements_compare_like_top_ones(tmp_path):
    bottom = _device_board(tmp_path, "bottom", layer="B.Cu")
    previous = _export(bottom, tmp_path / "prev_bottom")
    _add_provenance(previous, bottom)
    custom = _device_board(tmp_path, "custom_bottom", footprint=CUSTOM, layer="B.Cu")

    comparison = compare_cpl_rotations(custom, previous, previous_pcb=bottom)

    rows = _rows(comparison)
    assert {r.layer for r in rows.values()} == {"bottom"}
    assert {r.status for r in rows.values()} == {STATUS_ANGLE_DRIFT}
    assert {r.pin_frame_rotation for r in rows.values()} == {0.0}


def test_moving_a_part_to_the_other_side_is_reported_even_at_the_same_angle(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    footprints = [_footprint("U8", STOCK, 10.0, 10.0, 0.0, SOT_PADS, layer="B.Cu")]
    for ref, x, angle in DEVICES[1:]:
        footprints.append(_footprint(ref, STOCK, x, 10.0, angle, SOT_PADS))
    footprints.append(
        _footprint("R1", "Resistor_SMD:R_0402", 40.0, 10.0, 0.0, R_PADS, lcsc="C25744")
    )
    flipped = _board(tmp_path, "flipped", footprints)

    comparison = compare_cpl_rotations(flipped, previous, previous_pcb=stock)

    row = _rows(comparison)["U8"]
    assert row.status == STATUS_SIDE_CHANGED
    assert (row.previous.angle, row.proposed.angle) == (180.0, 180.0)
    assert row.layer == "bottom" and row.pin_frame_rotation is None
    assert comparison.unchanged == 3
    assert not comparison.needs_review


@pytest.mark.parametrize(
    ("layer", "expected_status"),
    [("F.Cu", STATUS_PIN_FRAME_CHANGED), ("B.Cu", STATUS_SIDE_CHANGED)],
)
def test_lost_correction_on_a_redrawn_footprint_requires_review(
    tmp_path, capsys, layer, expected_status
):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "previous")
    _add_provenance(previous, stock)
    repitched = tuple((x * 1.05, y) for x, y in SOT_PADS)
    proposed = _device_board(tmp_path, "proposed", footprint=CUSTOM, pads=repitched, layer=layer)

    args = [str(proposed), "--previous", str(previous), "--previous-pcb", str(stock)]
    assert cpl_compare_main([*args, "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["needs_review"]
    rows = report["same_part"]
    assert {row["reference"] for row in rows} == {"U8", "U26", "U27"}
    assert all(row["status"] == expected_status and row["needs_review"] for row in rows)
    assert all(row["angle_change"] == 180 for row in rows)
    assert all(row["previous"]["correction"]["degrees"] == 180 for row in rows)
    assert all(row["proposed"]["correction"]["degrees"] == 0 for row in rows)
    assert cpl_compare_main(args) == 1
    assert "Review needed" in capsys.readouterr().out

    # The project override restores the earlier CPL angles on both faces.
    (proposed.parent / "cpl_rotations.yaml").write_text("by_lcsc:\n  C116490: 180\n")
    assert cpl_compare_main([*args, "--format", "json"]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert not restored["needs_review"]
    assert all(row["source_changed"] and not row["needs_review"] for row in restored["same_part"])


def test_flip_with_the_same_correction_from_a_new_source_is_informational(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "previous")
    _add_provenance(previous, stock)
    flipped = _device_board(tmp_path, "flipped", footprint=CUSTOM, layer="B.Cu", turn=90)
    (flipped.parent / "cpl_rotations.yaml").write_text("by_lcsc:\n  C116490: 180\n")

    result = compare_cpl_rotations(flipped, previous, previous_pcb=stock)

    flipped_rows = [row for row in result.same_part if row.status == STATUS_SIDE_CHANGED]
    assert len(flipped_rows) == 3
    assert all(row.angle_change and row.source_changed for row in flipped_rows)
    assert not result.needs_review


def test_shifted_footprint_origin_keeps_the_pin_frame_comparable(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    shift = (-1.0, -0.95)  # the origin moves from the pad centre to pad 1
    moved_pads = tuple((px - shift[0], py - shift[1]) for px, py in SOT_PADS)

    footprints = []
    for (ref, x, angle), part in zip(DEVICES, ("C116490",) * 3, strict=True):
        dx, dy = rotate_pad_offset(shift[0], shift[1], angle)
        footprints.append(_footprint(ref, STOCK, x + dx, 10.0 + dy, angle, moved_pads, lcsc=part))
    footprints.append(
        _footprint("R1", "Resistor_SMD:R_0402", 40.0, 10.0, 0.0, R_PADS, lcsc="C25744")
    )
    shifted = _board(tmp_path, "shifted", footprints)

    comparison = compare_cpl_rotations(shifted, previous, previous_pcb=stock)

    assert comparison.same_part == []
    assert (comparison.retained, comparison.unchanged) == (4, 4)
    assert comparison.needs_review is False


def test_redrawn_pin_frame_turned_to_compensate_is_drift_not_orientation(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    # The library draws the pads rotated +90 inside the footprint; the placement
    # is turned -90 so every pad lands on the same board position.
    turned_pads = tuple(rotate_pad_offset(px, py, 90.0) for px, py in SOT_PADS)
    turned = _device_board(tmp_path, "redrawn", turn=-90.0, pads=turned_pads)

    comparison = compare_cpl_rotations(turned, previous, previous_pcb=stock)

    rows = _rows(comparison)
    assert {(r.previous.angle, r.proposed.angle) for r in rows.values()} == {
        (180.0, 90.0),
        (270.0, 180.0),
        (0.0, 270.0),
        (0.0, 270.0),
    }
    for reference, row in rows.items():
        if reference == "R1":  # its pads were not redrawn: it genuinely turned
            assert row.status == STATUS_ORIENTATION_CHANGED
            continue
        assert row.status == STATUS_ANGLE_DRIFT
        assert row.pin_frame_rotation == 0.0
        assert row.local_frame_rotation == 90.0
        assert row.kicad_angle_change == -90.0
        assert row.source_changed is False
        assert any("inside its library frame" in note for note in row.notes)


def test_pads_that_moved_relative_to_each_other_are_not_comparable_by_pin_frame(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    repitched = tuple((px * 1.1, py) for px, py in SOT_PADS)  # pads spread, not moved as one
    other = _device_board(tmp_path, "repitched", turn=90.0, pads=repitched)

    comparison = compare_cpl_rotations(other, previous, previous_pcb=stock)

    rows = _rows(comparison)
    devices = [row for reference, row in rows.items() if reference != "R1"]
    assert len(devices) == 3
    assert {r.status for r in devices} == {STATUS_PIN_FRAME_CHANGED}
    assert all(r.pin_frame_rotation == 90.0 for r in devices)
    assert all(r.local_frame_rotation is None for r in devices)
    assert rows["R1"].status == STATUS_ORIENTATION_CHANGED


# --------------------------------------------------------------------------
# Part identity and what a legacy package can prove
# --------------------------------------------------------------------------


def test_part_replacement_is_kept_apart_from_the_same_device(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    replaced = _device_board(tmp_path, "replaced", lcsc=("C999999", "C116490", "C116490"))

    comparison = compare_cpl_rotations(replaced, previous, previous_pcb=stock)

    assert comparison.same_part == []
    row = _rows(comparison, "part_replaced")["U8"]
    assert row.same_part is False
    assert (row.previous.lcsc, row.proposed.lcsc) == ("C116490", "C999999")
    assert row.status == STATUS_UNCHANGED
    assert (comparison.retained, comparison.unchanged) == (4, 3)


def test_csv_only_shows_the_shipped_values_and_names_what_is_unknown(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    for extra in ("bom_jlcpcb.csv", "readiness.json"):
        assert not (previous / extra).exists()
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    comparison = compare_cpl_rotations(custom, previous)
    row = _rows(comparison, "unknown_part")["U8"]

    assert (row.previous.angle, row.previous.footprint) == (180.0, STOCK)
    assert row.previous.position == pytest.approx((10.0, -10.0))
    assert row.same_part is None
    assert row.previous.lcsc == "" and row.previous.correction is None
    assert row.source_changed is None
    assert row.status == STATUS_ANGLE_CHANGED
    assert [line.split(" (")[0] for line in comparison.limitations] == [
        "Previous catalog parts are unknown",
        "Previous correction sources are unknown",
        "Previous numbered-pad frames are unknown",
    ]
    assert "CSV only" in "\n".join(comparison.summary_lines())


def test_previous_bom_with_no_usable_catalog_parts_is_named(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "previous")
    (previous / "bom_jlcpcb.csv").write_text("Designator,Description\nU8,Amplifier\n")
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    result = compare_cpl_rotations(custom, previous, previous_pcb=stock)

    assert {r.reference for r in result.unknown_part} == {"U8", "U26", "U27"}
    assert any("previous BOM supplied no LCSC numbers" in note for note in result.limitations)


def test_record_whose_rederivation_was_skipped_is_named(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    (previous / "readiness.json").write_text(
        json.dumps({"cpl_rotations": {"rederivation_skipped": "sidecar invalid"}})
    )
    comparison = compare_cpl_rotations(stock, previous)
    assert comparison.previous_record is None
    assert any("sidecar invalid" in line for line in comparison.limitations)


def test_added_and_removed_placements_are_listed_not_compared(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    footprints = [_footprint(ref, STOCK, x, 10.0, angle, SOT_PADS) for ref, x, angle in DEVICES]
    footprints.append(_footprint("U30", STOCK, 50.0, 10.0, 0.0, SOT_PADS))
    board = _board(tmp_path, "changed_set", footprints)

    comparison = compare_cpl_rotations(board, previous, previous_pcb=stock)

    assert comparison.added == ["U30"] and comparison.removed == ["R1"]
    assert comparison.retained == 3


def test_both_packages_are_left_intact(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)
    (custom.parent / "cpl_rotations.yaml").write_text("by_lcsc:\n  C116490: 180\n")
    before = {
        name: _digests(path)
        for name, path in (("prev", previous), ("stock", stock.parent), ("custom", custom.parent))
    }

    compare_cpl_rotations(custom, previous, previous_pcb=stock)

    after = {
        name: _digests(path)
        for name, path in (("prev", previous), ("stock", stock.parent), ("custom", custom.parent))
    }
    assert after == before
    assert set(before["prev"]) == {"cpl_jlcpcb.csv", "bom_jlcpcb.csv", "readiness.json"}


def test_angles_normalise_across_zero_and_360():
    assert normalise_degrees(360.0) == 0.0
    assert normalise_degrees(-180.0) == 180.0
    assert normalise_degrees(540.0) == 180.0
    assert normalise_degrees(-90.0) == -90.0
    assert normalise_degrees(0.0) == 0.0 and str(normalise_degrees(-0.0)) == "0.0"


def test_previous_csv_may_write_360_for_0(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    cpl = previous / "cpl_jlcpcb.csv"
    rows = list(csv.reader(cpl.read_text().splitlines()))
    for row in rows[1:]:
        if row[0] == "R1":
            row[5] = "360.0"
    cpl.write_text("\n".join(",".join(row) for row in rows) + "\n")

    comparison = compare_cpl_rotations(stock, previous, previous_pcb=stock)

    assert comparison.same_part == [] and comparison.unchanged == 4


def test_previous_cpl_path_may_be_the_csv_itself(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    comparison = compare_cpl_rotations(custom, previous / "cpl_jlcpcb.csv")

    assert comparison.previous_cpl == previous / "cpl_jlcpcb.csv"
    assert comparison.previous_bom is None
    assert len(_rows(comparison, "unknown_part")) == 3


def test_missing_previous_package_is_an_error(tmp_path):
    stock = _device_board(tmp_path, "stock")
    with pytest.raises(CplCompareError, match="not found"):
        compare_cpl_rotations(stock, tmp_path / "nowhere")
    (tmp_path / "nowhere").mkdir()
    with pytest.raises(CplCompareError, match="previous CPL not found"):
        compare_cpl_rotations(stock, tmp_path / "nowhere")


def test_bare_and_qualified_forms_of_one_footprint_name_are_not_a_change():
    from kicad_tools.export.cpl_compare import _same_footprint

    assert _same_footprint("SOT-23-5", "Package_TO_SOT_SMD:SOT-23-5")
    assert _same_footprint("Package_TO_SOT_SMD:SOT-23-5", "Package_TO_SOT_SMD:SOT-23-5")
    assert not _same_footprint("LibA:SOT-23-5", "LibB:SOT-23-5")
    assert not _same_footprint(STOCK, CUSTOM)


def test_proposed_bom_supplies_the_catalog_part_like_the_export(tmp_path):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM, lcsc=("", "", ""))
    bom = tmp_path / "bom_jlcpcb.csv"
    bom.write_text(
        "Comment,Designator,Footprint,LCSC Part #\n"
        'MCP6001,"U26,U27,U8",Softstart:MCP6001_OT,C116490\n'
        "10k,R1,Resistor_SMD:R_0402,C25744\n"
    )

    without = compare_cpl_rotations(custom, previous)
    with_bom = compare_cpl_rotations(custom, previous, bom=bom)

    assert len(_rows(without, "unknown_part")) == 3 and without.same_part == []
    assert {r.reference for r in with_bom.same_part} == {"U8", "U26", "U27"}
    assert all(r.same_part is True for r in with_bom.same_part)


# --------------------------------------------------------------------------
# Issue #12135: the footprint fallback names the same part as the BOM
# --------------------------------------------------------------------------

# The issue's footprint: two purchasing aliases, the later one is the BOM's part.
_ALIAS_PROPS = (("JLCPCB", "C99999999"), ("LCSC", "C51118"))


def _alias_board(root: Path, name: str, aliases: Sequence[tuple[str, str]]) -> Path:
    """One SOT-23-5 carrying an LCSC number under several property aliases."""
    props = "".join(f'(property "{key}" "{value}") ' for key, value in aliases)
    text = _footprint("U1", STOCK, 10.0, 10.0, 0.0, SOT_PADS, lcsc="")
    return _board(root, name, [text.replace('(property "LCSC" "")', props)])


def _export_with_bom(pcb: Path, out: Path) -> Path:
    """The issue's ``--bom-source pcb --no-auto-lcsc`` export, BOM included."""
    config = AssemblyConfig(include_gerbers=False, auto_lcsc=False, bom_source="pcb")
    result = AssemblyPackage(pcb, None, "jlcpcb", config).export(out)
    assert result.success, result.errors
    return out


def _cpl_angle(package: Path, reference: str) -> float:
    with (package / "cpl_jlcpcb.csv").open(newline="") as stream:
        row = next(r for r in csv.DictReader(stream) if r["Designator"] == reference)
    return float(row["Rotation"])


@pytest.mark.parametrize(
    "aliases, part, angle",
    [
        # The later LCSC alias is the BOM's part: the shipped 270° catalog entry.
        (_ALIAS_PROPS, "C51118", 270.0),
        # Reversed, the JLCPCB alias wins and misses the catalog: the 180° default.
        (_ALIAS_PROPS[::-1], "C99999999", 180.0),
    ],
    ids=["lcsc-last", "jlcpcb-last"],
)
def test_conflicting_lcsc_aliases_keep_an_unchanged_board_unchanged(tmp_path, aliases, part, angle):
    pcb = _alias_board(tmp_path, "board", aliases)
    previous = _export_with_bom(pcb, tmp_path / "previous")
    assert _cpl_angle(previous, "U1") == angle

    comparison = compare_cpl_rotations(pcb, previous)

    assert comparison.previous_bom == previous / "bom_jlcpcb.csv"
    assert (comparison.part_replaced, comparison.unknown_part, comparison.same_part) == ([], [], [])
    assert (comparison.retained, comparison.unchanged) == (1, 1)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def test_cli_text_exit_1_when_an_angle_drifts(tmp_path, capsys):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    code = cpl_compare_main(
        [str(custom), "--previous", str(previous), "--previous-pcb", str(stock)]
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "CPL rotation comparison (jlcpcb)" in out
    assert f"footprint: {STOCK} -> {CUSTOM}" in out
    assert "angle 180.0 -> 0.0  [angle_drift]" in out
    assert "Review needed" in out


def test_cli_exit_0_when_nothing_drifts(tmp_path, capsys):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    narrow = _device_board(tmp_path, "narrow", width=0.6)

    code = cpl_compare_main([str(narrow), "--previous", str(previous)])

    assert code == 0
    assert "Review needed" not in capsys.readouterr().out


def test_cli_unchanged_board_with_conflicting_lcsc_aliases_exits_0(tmp_path, capsys):
    pcb = _alias_board(tmp_path, "board", _ALIAS_PROPS)
    previous = _export_with_bom(pcb, tmp_path / "previous")

    code = cpl_compare_main([str(pcb), "--previous", str(previous)])

    assert code == 0
    assert "Review needed" not in capsys.readouterr().out


def test_cli_json_is_one_document(tmp_path, capsys):
    stock = _device_board(tmp_path, "stock")
    previous = _export(stock, tmp_path / "prev_stock")
    _add_provenance(previous, stock)
    custom = _device_board(tmp_path, "custom", footprint=CUSTOM)

    code = cpl_compare_main(
        [str(custom), "--previous", str(previous), "--previous-pcb", str(stock), "--format", "json"]
    )

    document = json.loads(capsys.readouterr().out)
    assert code == 1
    assert document["success"] is True and document["needs_review"] is True
    assert document["previous_pcb"] == str(stock)
    assert {row["reference"] for row in document["same_part"]} == {"U8", "U26", "U27"}
    assert document["same_part"][0]["status"] == "angle_drift"


@pytest.mark.parametrize(
    "argv",
    [["missing.kicad_pcb", "--previous", "x"], ["board.kicad_pcb", "--previous", "nowhere"]],
    ids=["missing-pcb", "missing-previous"],
)
def test_cli_input_errors_exit_2(tmp_path, argv, capsys):
    if argv[0] == "board.kicad_pcb":
        argv = [str(_device_board(tmp_path, "stock")), *argv[1:]]
    else:
        argv = [str(tmp_path / argv[0]), *argv[1:]]
    code = cpl_compare_main(argv)
    assert code == 2
    assert "Traceback" not in capsys.readouterr().err


def test_cli_json_error_is_a_document(tmp_path, capsys):
    stock = _device_board(tmp_path, "stock")
    code = cpl_compare_main(
        [str(stock), "--previous", str(tmp_path / "nowhere"), "--format", "json"]
    )
    document = json.loads(capsys.readouterr().out)
    assert code == 2 and document["success"] is False and "not found" in document["error"]
