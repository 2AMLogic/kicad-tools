"""Stackup-vs-order copper weight preflight check (issue #7209)."""

from pathlib import Path

import pytest

from kicad_tools.export.preflight import (
    PreflightChecker,
    PreflightConfig,
    resolve_ordered_copper,
)
from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB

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


# --- Issue #10925: a recognised factory construction and its DFM entry in the receipt


def named_board(
    tmp_path: Path, identifier: str, extra: str = "", thickness: float | None = None
) -> Path:
    """A four-layer board whose explicit stackup IS ``identifier``, plus ``extra``.

    Layer dimensions and permittivities come from ``Stackup.jlcpcb_named``; the
    nominal thickness is the construction's 1.6 mm unless ``thickness`` says
    otherwise.  Shared with the DFM table tests (``tests/test_jlcpcb_dfm_threshold_table.py``).
    """
    from kicad_tools.physics import Stackup
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=20, height=20, layers=4)
    stack = Stackup.jlcpcb_named(identifier)
    nodes = [
        n
        for n in pcb._sexp.get("setup").get("stackup").find_children("layer")
        if n.get("type") and n.get("type").get_atoms()[0] in {"copper", "core", "prepreg"}
    ]
    assert len(nodes) == 7
    for node, layer in zip(nodes, stack.layers, strict=True):
        node.get("thickness").set_value(0, layer.thickness_mm)
        if layer.is_dielectric:
            node.get("epsilon_r").set_value(0, layer.epsilon_r)
    if thickness is not None:
        pcb._sexp.get("general").get("thickness").set_value(0, thickness)
    path = tmp_path / "named.kicad_pcb"
    pcb.save(path)
    if extra:
        text = path.read_text().rstrip()
        path.write_text(text[:-1] + extra + ")\n")
    return path


@pytest.mark.parametrize(
    "identifier,entry,inner_mm",
    [
        ("JLC041621-3313", "4layer_2oz_inner1oz", 0.030),
        ("JLC041622-3313", "4layer_2oz_inner2oz", 0.061),
    ],
)
def test_export_receipt_records_the_construction_and_dfm_entry(
    tmp_path, identifier, entry, inner_mm
):
    from kicad_tools.export.stackup import recognize_named_construction

    pcb = PCB.load(named_board(tmp_path, identifier))
    assert recognize_named_construction(pcb) == identifier
    info = resolve_ordered_copper(pcb, "jlcpcb")
    assert info["status"] == "match"
    assert info["construction"] == identifier
    dfm = info["dfm_table"]
    assert (dfm["version"], dfm["construction"], dfm["entry"], dfm["resolved_by"]) == (
        5,
        identifier,
        entry,
        "construction",
    )
    assert dfm["unsourced"] == ["annular_ring_via"]
    # The ampacity copper stays the finished dimension (0.030 / 0.061 mm), not the order weight.
    assert info["stackup_inner_oz"] == pytest.approx(inner_mm / 0.035)


def test_recognition_needs_the_whole_construction(tmp_path):
    from kicad_tools.export.stackup import recognize_named_construction

    # Copper alone (the plain ``_pcb`` board: no dielectric layers) is not a construction.
    assert recognize_named_construction(PCB.load(_pcb(tmp_path, 0.070, 0.061))) is None
    # The construction's copper at another nominal thickness is not the construction.
    assert (
        recognize_named_construction(
            PCB.load(named_board(tmp_path, "JLC041622-3313", thickness=1.2))
        )
        is None
    )
    # Neither is an implicit stackup.
    implicit = tmp_path / "implicit.kicad_pcb"
    pcb = PCB.create(layers=4)
    pcb._sexp.get("setup").children.remove(pcb._sexp.get("setup").get("stackup"))
    pcb.save(implicit)
    assert recognize_named_construction(PCB.load(implicit)) is None


def test_unrecognised_70_61_board_orders_but_has_no_dfm_entry(tmp_path):
    """The order matches (2/2 at 1.6 mm) while the DFM table stays incomplete."""
    info = resolve_ordered_copper(PCB.load(_pcb(tmp_path, 0.070, 0.061)), "jlcpcb")
    assert info["status"] == "match"
    assert (info["ordered_outer_oz"], info["ordered_inner_oz"]) == (2.0, 2.0)
    assert info["construction"] is None
    assert info["dfm_table"]["entry"] is None and info["dfm_table"]["construction"] is None


def test_other_manufacturers_recognise_no_jlcpcb_construction(tmp_path):
    info = resolve_ordered_copper(PCB.load(named_board(tmp_path, "JLC041622-3313")), "pcbway")
    assert info["construction"] is None
    assert info["dfm_table"]["entry"] is None
    assert info["dfm_table"]["version"] is None  # pcbway has no table


def test_preflight_message_names_the_construction_and_dfm_entry(tmp_path):
    checker = PreflightChecker.__new__(PreflightChecker)
    checker._pcb = PCB.load(named_board(tmp_path, "JLC041622-3313"))
    checker.manufacturer = "jlcpcb"
    result = checker._check_stackup_copper()
    assert result.status == "OK"
    assert "construction JLC041622-3313" in result.message
    assert "DFM entry 4layer_2oz_inner2oz" in result.message


@pytest.mark.parametrize("alias", ["jlc", "lcsc", "JLCPCB"])
def test_manufacturer_aliases_record_the_same_construction_and_entry(tmp_path, alias):
    """``--mfr jlc`` and ``--mfr jlcpcb`` must record the same construction (#10925)."""
    pcb = PCB.load(named_board(tmp_path, "JLC041622-3313"))
    assert resolve_ordered_copper(pcb, alias) == resolve_ordered_copper(pcb, "jlcpcb")
    info = resolve_ordered_copper(pcb, alias)
    assert info["construction"] == "JLC041622-3313"
    assert info["dfm_table"]["entry"] == "4layer_2oz_inner2oz"


def test_undeclared_stackup_resolves_the_entry_kct_check_resolves(tmp_path):
    """No declared stackup: the profile-default inner weight keys the entry, not 0.

    The expected entry is a literal.  Check and export share one weight
    default (Issue #11814), so an expectation derived from either side would
    still agree with the other if that default were wrong.
    """
    from types import SimpleNamespace

    from kicad_tools.cli.check_cmd import _apply_dfm_table

    pcb = PCB.load(_pcb(tmp_path, None, None))
    info = resolve_ordered_copper(pcb, "jlcpcb")
    assert info["status"] == "undeclared"
    assert info["dfm_table"]["entry"] == "4layer_1oz"
    assert info["dfm_table"]["resolved_by"] == "weight"

    # ``kct check`` on the same board: same entry, and it says it assumed.
    profile = get_profile("jlcpcb")
    checker = SimpleNamespace(pcb=pcb, design_rules=profile.get_design_rules(4, 1.0))
    copper_weights: dict = {}
    assert _apply_dfm_table(checker, "jlcpcb", None, None, None, 1.0, copper_weights) is False
    receipt = copper_weights["dfm_table"]
    assert receipt["entry"] == "4layer_1oz"
    assert receipt["stackup"] == (
        "4-layer, 1oz outer / 0.5oz inner (assumed: no stackup/--copper weight declared)"
    )
    # The key export once built for this board (0 oz inner) has no entry.
    assert profile.get_dfm_entry(4, 1.0, 0.0) is None


@pytest.mark.parametrize(
    ("layers", "outer", "inner", "preset", "expected"),
    [
        (4, None, None, 1.0, (1.0, 0.5, True)),  # undeclared: the preset's inner, not 0
        (2, None, None, 1.0, (1.0, 0.0, True)),  # two layers have no inner copper
        (2, 1.0, None, 1.0, (1.0, 0.0, False)),  # ...so none is assumed for them
        (4, 1.0, 1.0, 1.0, (1.0, 1.0, False)),  # declared weights pass through
        (4, 2.0, None, 2.0, (2.0, 0.5, True)),  # inner from the caller's preset
        (4, None, 0.5, 2.0, (2.0, 0.5, True)),  # undeclared outer takes the preset
    ],
)
def test_dfm_lookup_weights_defaults(layers, outer, inner, preset, expected):
    """The shared defaults behind both lookups, pinned to literal weights (#11814)."""
    profile = get_profile("jlcpcb")
    assert profile.dfm_lookup_weights(layers, outer, inner, preset_oz=preset) == expected


def test_manifest_binds_the_construction_to_its_dfm_entry(tmp_path):
    import json

    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    path = named_board(tmp_path, "JLC041622-3313")
    result = ManufacturingPackage(
        path,
        manufacturer="jlcpcb",
        config=ManufacturingConfig(
            stackup_id="JLC041622-3313",
            bom_source="pcb",
            include_bom=False,
            include_pnp=False,
            include_gerbers=False,
            include_report=False,
            include_project_zip=False,
            silk_fix=False,
            preflight=PreflightConfig(skip_all=True),
        ),
    ).export(tmp_path / "out")
    assert result.success, result.errors
    manifest = json.loads(result.manifest_path.read_text())
    ordered = manifest["ordered_copper"]
    assert ordered["construction"] == "JLC041622-3313"
    assert ordered["dfm_table"]["entry"] == "4layer_2oz_inner2oz"
    assert ordered["dfm_table"]["resolved_by"] == "construction"
    record = json.loads(result.stackup_path.read_text())
    assert record["construction"]["factory_id"] == "JLC041622-3313"
    # The generated rules agree with ``kct check``: one 0.15 mm clearance, no
    # 0.1016 mm inner rule for this construction.
    dru = path.with_suffix(".kicad_dru").read_text()
    assert "(constraint clearance (min 0.15mm))" in dru
    assert "0.1016mm" not in dru


@pytest.mark.parametrize("mfr", ["jlcpcb", "jlc"])
def test_exported_manifest_records_one_construction_for_both_mfr_spellings(tmp_path, mfr):
    """The exported record must not depend on how JLCPCB is spelled (#10925)."""
    import json

    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    path = named_board(tmp_path, "JLC041622-3313")
    result = ManufacturingPackage(
        path,
        manufacturer=mfr,
        config=ManufacturingConfig(
            bom_source="pcb",
            include_bom=False,
            include_pnp=False,
            include_gerbers=False,
            include_report=False,
            include_project_zip=False,
            silk_fix=False,
            preflight=PreflightConfig(skip_all=True),
        ),
    ).export(tmp_path / "out")
    assert result.success, result.errors
    ordered = json.loads(result.manifest_path.read_text())["ordered_copper"]
    assert ordered["construction"] == "JLC041622-3313"
    assert ordered["dfm_table"]["entry"] == "4layer_2oz_inner2oz"
    assert ordered["dfm_table"]["resolved_by"] == "construction"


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


@pytest.mark.parametrize("alias", ["jlc", "lcsc", "JLCPCB"])
def test_manufacturing_package_recognises_construction_for_every_alias(tmp_path, alias):
    """``--mfr jlc`` must bind the same construction to the ``.kicad_dru`` (#10925)."""
    from kicad_tools.export.manufacturing import ManufacturingPackage

    path = named_board(tmp_path, "JLC041622-3313")
    pkg = ManufacturingPackage(path, manufacturer=alias)
    assert pkg._named_construction() == "JLC041622-3313"


@pytest.mark.parametrize("alias", ["jlc", "lcsc"])
def test_build_check_rule_set_alias_matches_canonical_floors(tmp_path, alias):
    """Aliases must not lose the construction's sourced inner floor (#10925)."""
    from kicad_tools.cli.check_cmd import build_check_rule_set

    path = named_board(tmp_path, "JLC041622-3313")
    canonical = build_check_rule_set(path, manufacturer="jlcpcb")
    aliased = build_check_rule_set(path, manufacturer=alias)
    assert aliased.manufacturer == canonical.manufacturer == "jlcpcb"
    assert (
        aliased.checker.design_rules.min_inner_clearance_mm
        == canonical.checker.design_rules.min_inner_clearance_mm
        == 0.15
    )


@pytest.mark.parametrize("alias", ["jlc", "lcsc", "JLCPCB"])
def test_kct_check_named_construction_gate_accepts_every_alias(tmp_path, alias):
    """``kct check --mfr <alias>`` binds the construction like ``jlcpcb`` (#10925).

    ``main()`` passes ``--mfr`` verbatim to ``_named_construction``.
    """
    from kicad_tools.cli.check_cmd import _named_construction

    path = named_board(tmp_path, "JLC041622-3313")
    pcb = PCB.load(path)
    expected = _named_construction(pcb, "jlcpcb")
    assert expected is not None
    assert _named_construction(pcb, alias) == expected
