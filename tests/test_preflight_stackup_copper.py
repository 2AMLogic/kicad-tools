"""Stackup-vs-order copper weight preflight check (issue #7209)."""

from pathlib import Path

import pytest

from kicad_tools.export.preflight import PreflightChecker, PreflightConfig
from kicad_tools.manufacturers import get_profile

_OUTLINE = """
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
"""


def _pcb(tmp_path: Path, outer: float | None, inner: float | None, four_layer=True) -> Path:
    layers = '(0 "F.Cu" signal)\n'
    if four_layer:
        layers += '(4 "In1.Cu" signal)\n(6 "In2.Cu" signal)\n'
    layers += '(31 "B.Cu" signal)\n(44 "Edge.Cuts" user)'
    stackup = ""
    if outer is not None:

        def cu(name: str, t: float) -> str:
            return f'(layer "{name}" (type "copper") (thickness {t}))'

        parts = [cu("F.Cu", outer)]
        if four_layer:
            parts += [cu("In1.Cu", inner), cu("In2.Cu", inner)]
        parts.append(cu("B.Cu", outer))
        stackup = "(setup (stackup " + " ".join(parts) + "))"
    path = tmp_path / "board.kicad_pcb"
    path.write_text(
        f'(kicad_pcb (version 20231014) (generator "pcbnew")\n'
        f'  (general (thickness 1.6))\n  (paper "A4")\n  (layers {layers})\n'
        f'  {stackup}\n  (net 0 "")\n{_OUTLINE})\n'
    )
    return path


def _run(pcb: Path):
    checker = PreflightChecker(
        pcb_path=pcb, manufacturer="jlcpcb", config=PreflightConfig(skip_drc=True, skip_erc=True)
    )
    return next(r for r in checker.run_all() if r.name == "stackup_copper")


def test_profile_offers_one_oz_inner_on_four_layers():
    options = get_profile("jlcpcb").copper_options(4)
    assert (1.0, 0.5) in options
    assert (1.0, 1.0) in options


def test_one_oz_inner_matches_the_one_oz_inner_option(tmp_path):
    r = _run(_pcb(tmp_path, 0.035, 0.035))
    assert r.status == "OK"
    assert "inner 1 oz" in r.message


def test_half_oz_inner_stackup_matches_default_profile(tmp_path):
    assert _run(_pcb(tmp_path, 0.035, 0.0175)).status == "OK"


def test_unorderable_inner_copper_fails_naming_both_values(tmp_path):
    r = _run(_pcb(tmp_path, 0.035, 0.105))  # 3 oz inner: not a JLCPCB option
    assert r.status == "FAIL"
    assert "inner 3 oz" in r.message
    assert "outer 1 oz / inner 0.5 oz" in r.details


def test_jlcpcb_finished_half_oz_inner_0152mm_matches(tmp_path):
    # JLCPCB's published finished 0.5 oz inner copper (jlcpcb.com/impedance).
    assert _run(_pcb(tmp_path, 0.035, 0.0152)).status == "OK"


def test_six_layer_one_oz_inner_is_offered():
    assert (1.0, 1.0) in get_profile("jlcpcb").copper_options(6)
    assert (1.0, 1.0) in get_profile("jlcpcb-tier1").copper_options(4)


def test_two_oz_outer_half_oz_inner_ok(tmp_path):
    assert _run(_pcb(tmp_path, 0.07, 0.0175)).status == "OK"


def test_two_layer_board_has_no_inner_to_compare(tmp_path):
    assert _run(_pcb(tmp_path, 0.035, None, four_layer=False)).status == "OK"


def test_no_declared_stackup_uses_profile_default(tmp_path):
    r = _run(_pcb(tmp_path, None, None))
    assert r.status == "OK"
    assert "profile default" in r.message


def test_board05_manifest_copper_equals_stackup():
    from kicad_tools.export.preflight import resolve_ordered_copper
    from kicad_tools.schema.pcb import PCB

    root = Path(__file__).resolve().parents[1]
    pcb_path = root / "boards/05-bldc-motor-controller/output/bldc_controller.kicad_pcb"
    if not pcb_path.exists():
        pytest.skip("board 05 not present")
    info = resolve_ordered_copper(PCB.load(str(pcb_path)), "jlcpcb")
    assert info["status"] == "match"
    assert (info["ordered_outer_oz"], info["ordered_inner_oz"]) == (1.0, 1.0)


@pytest.mark.parametrize("manufacturer", ["jlcpcb", "jlcpcb-tier1"])
@pytest.mark.parametrize("thickness,order", [(0.030, 1.0), (0.061, 2.0)])
def test_four_layer_heavy_inner_uses_manufacturer_template(
    tmp_path, manufacturer, thickness, order
):
    from kicad_tools.export.preflight import resolve_ordered_copper
    from kicad_tools.schema.pcb import PCB

    path = _pcb(tmp_path, 0.070, thickness)
    record = resolve_ordered_copper(PCB.load(path), manufacturer)
    assert record["status"] == "match"
    assert (record["ordered_outer_oz"], record["ordered_inner_oz"]) == (2.0, order)
    assert record["stackup_inner_oz"] == pytest.approx(thickness / 0.035)

    path.write_text(
        path.read_text().replace("(general (thickness 1.6))", "(general (thickness 1.37))")
    )
    assert resolve_ordered_copper(PCB.load(path), manufacturer)["status"] == "mismatch"


@pytest.mark.parametrize("declared", ["1.589", "1.614", "1.5642"])
def test_heavy_inner_thickness_matched_within_tolerance(tmp_path, declared):
    from kicad_tools.export.preflight import resolve_ordered_copper
    from kicad_tools.schema.pcb import PCB

    path = _pcb(tmp_path, 0.070, 0.061)
    path.write_text(
        path.read_text().replace("(general (thickness 1.6))", f"(general (thickness {declared}))")
    )
    assert resolve_ordered_copper(PCB.load(path), "jlcpcb")["status"] == "match"


def test_heavy_inner_wrong_thickness_message_names_offered_thickness(tmp_path):
    from kicad_tools.export.preflight import PreflightChecker
    from kicad_tools.schema.pcb import PCB

    path = _pcb(tmp_path, 0.070, 0.061)
    path.write_text(
        path.read_text().replace("(general (thickness 1.6))", "(general (thickness 1.2))")
    )
    checker = PreflightChecker.__new__(PreflightChecker)
    checker._pcb = PCB.load(path)
    checker.manufacturer = "jlcpcb"
    result = checker._check_stackup_copper()
    assert result.status == "FAIL"
    assert "1.2 mm board thickness" in result.message
    assert "only at 1.6 mm" in result.details
    assert "copper_orders_by_size" in result.details


# ---------------------------------------------------------------------------
# Receipt provenance (issue #10983): the ordered-copper receipt cites the
# capability entry it matched, never one hard-coded URL and date.
# ---------------------------------------------------------------------------

_SELECTOR = "https://jlcpcb.com/impedance"
_COPPER_WEIGHT_ARTICLE = "https://jlcpcb.com/help/article/jlcpcb-copper-weight"


def _resolve(tmp_path: Path, outer: float | None, inner: float | None, manufacturer="jlcpcb"):
    from kicad_tools.export.preflight import resolve_ordered_copper
    from kicad_tools.schema.pcb import PCB

    return resolve_ordered_copper(PCB.load(_pcb(tmp_path, outer, inner)), manufacturer)


@pytest.mark.parametrize("manufacturer", ["jlcpcb", "jlcpcb-tier1"])
@pytest.mark.parametrize("thickness,order", [(0.030, 1.0), (0.061, 2.0)])
def test_heavy_inner_receipt_cites_the_stackup_selector(tmp_path, manufacturer, thickness, order):
    record = _resolve(tmp_path, 0.070, thickness, manufacturer)
    assert record["status"] == "match"
    assert (record["ordered_outer_oz"], record["ordered_inner_oz"]) == (2.0, order)
    assert record["source"] == _SELECTOR
    assert record["source_verified"] == "2026-11-29"


@pytest.mark.parametrize("outer,inner", [(0.035, 0.0175), (0.035, 0.035), (0.070, 0.0175)])
def test_design_rules_build_omits_provenance(tmp_path, outer, inner):
    # design_rules builds carry no recorded provenance, so none is claimed.
    record = _resolve(tmp_path, outer, inner)
    assert record["status"] == "match"
    assert "source" not in record
    assert "source_verified" not in record


def test_undeclared_stackup_omits_provenance(tmp_path):
    record = _resolve(tmp_path, None, None)
    assert record["status"] == "undeclared"
    assert record["ordered_outer_oz"] is not None
    assert "source" not in record
    assert "source_verified" not in record


@pytest.mark.parametrize("manufacturer", ["seeed", "pcbway", "oshpark"])
def test_other_manufacturer_receipt_omits_provenance(tmp_path, manufacturer):
    record = _resolve(tmp_path, 0.070, 0.030, manufacturer)
    assert "source" not in record
    assert "source_verified" not in record


def test_mismatch_receipt_omits_provenance(tmp_path):
    record = _resolve(tmp_path, 0.035, 0.105)
    assert record["status"] == "mismatch"
    assert "source" not in record


def _package_receipt(tmp_path: Path, outer: float, inner: float, manufacturer="jlcpcb"):
    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    pkg = ManufacturingPackage(pcb_path=_pcb(tmp_path, outer, inner), manufacturer=manufacturer)
    result = ManufacturingResult(output_dir=tmp_path / "out")
    pkg._resolve_ordered_copper(result)
    return pkg, result


@pytest.mark.parametrize("inner,order", [(0.030, 1.0), (0.061, 2.0)])
def test_package_receipt_carries_matched_provenance(tmp_path, inner, order):
    _, result = _package_receipt(tmp_path, 0.070, inner)
    receipt = result.ordered_copper
    assert receipt is not None
    assert (receipt["ordered_outer_oz"], receipt["ordered_inner_oz"]) == (2.0, order)
    assert receipt["source"] == _SELECTOR
    assert receipt["source_verified"] == "2026-11-29"


def test_package_receipt_no_longer_stamps_the_copper_weight_article(tmp_path):
    _, result = _package_receipt(tmp_path, 0.035, 0.0175)
    receipt = result.ordered_copper
    assert receipt is not None
    assert receipt.get("source") != _COPPER_WEIGHT_ARTICLE
    assert "source" not in receipt
    assert "source_verified" not in receipt


def _readme(tmp_path: Path, receipt: dict) -> str:
    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    pkg = ManufacturingPackage(pcb_path=_pcb(tmp_path, 0.070, 0.030), manufacturer="jlcpcb")
    result = ManufacturingResult(output_dir=out_dir, ordered_copper=receipt)
    pkg._generate_readme(out_dir, result)
    return (out_dir / "README.txt").read_text()


def test_readme_cites_matched_provenance(tmp_path):
    _, result = _package_receipt(tmp_path, 0.070, 0.030)
    text = _readme(tmp_path, result.ordered_copper)
    assert "Copper weight to order:" in text
    assert f"  Source: {_SELECTOR} (verified 2026-11-29)" in text
    assert _COPPER_WEIGHT_ARTICLE not in text


def test_readme_renders_without_provenance(tmp_path):
    text = _readme(
        tmp_path,
        {
            "layers": 4,
            "ordered_outer_oz": 1.0,
            "ordered_inner_oz": 0.5,
            "status": "match",
        },
    )
    assert "Copper weight to order:" in text
    assert "Source:" not in text


def test_readme_renders_source_without_a_verification_date(tmp_path):
    text = _readme(
        tmp_path,
        {
            "layers": 4,
            "ordered_outer_oz": 2.0,
            "ordered_inner_oz": 1.0,
            "status": "match",
            "source": _SELECTOR,
        },
    )
    assert f"  Source: {_SELECTOR}\n" in text
    assert "verified" not in text.split("Copper weight to order:")[1]


def test_manifest_ordered_copper_equals_receipt(tmp_path):
    from kicad_tools.export.manufacturing import _build_manifest

    path = _pcb(tmp_path, 0.070, 0.030)
    pkg, result = _package_receipt(tmp_path, 0.070, 0.030)
    result.output_dir.mkdir(exist_ok=True)
    manifest = _build_manifest(result, path, pkg.manufacturer)
    assert manifest["ordered_copper"] == result.ordered_copper
    assert manifest["ordered_copper"]["source"] == _SELECTOR
    assert manifest["ordered_copper"]["source_verified"] == "2026-11-29"
