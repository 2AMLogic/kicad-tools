"""Per-project CPL rotation sidecar ``cpl_rotations.yaml`` (issue #9322)."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.export.assembly import (
    AssemblyConfig,
    AssemblyPackage,
    profile_rotation_corrections,
    review_cpl_rotations,
)
from kicad_tools.export.pnp import (
    PlacementData,
    export_pnp,
    extract_placements,
    footprint_lcsc,
)
from kicad_tools.export.rotation_overrides import (
    SIDECAR_NAME,
    RotationOverridesError,
    discover_rotation_overrides,
    is_polarised_reference,
    load_rotation_overrides,
    parse_rotation_overrides,
    resolve_rotation_correction,
)
from kicad_tools.schema.bom import extract_bom_from_pcb
from kicad_tools.schema.pcb import PCB

# The three parts from the issue plus a stock SOT-23 (shipped-table +180), an
# unrelated header (same footprint, different LCSC) and a bottom-side header.
_PCB = """(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical" (layer "F.Cu") (at 10 10 0) (attr through_hole)
    (property "Reference" "J1") (property "Value" "5p") (property "LCSC" "C5156614")
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask")))
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical" (layer "F.Cu") (at 20 10 270) (attr through_hole)
    (property "Reference" "J2") (property "Value" "4p") (property "LCSC" "C5116483")
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask")))
  (footprint "Connector_Audio:Jack_3.5mm_CUI_SJ-3523-SMT_Horizontal" (layer "F.Cu") (at 30 10 180) (attr smd)
    (property "Reference" "J3") (property "Value" "jack") (property "LCSC" "C4991872")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical" (layer "F.Cu") (at 40 10 0) (attr through_hole)
    (property "Reference" "J4") (property "Value" "5p other") (property "LCSC" "C9999999")
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask")))
  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 50 10 0) (attr smd)
    (property "Reference" "Q1") (property "Value" "npn")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))
  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 60 10 0) (attr smd)
    (property "Reference" "R1") (property "Value" "10k")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical" (layer "B.Cu") (at 70 10 350) (attr through_hole)
    (property "Reference" "J5") (property "Value" "5p bottom") (property "LCSC" "C5156614")
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask")))
)
"""

_SIDECAR = """\
by_lcsc:
  C5156614: 90
  C5116483: 90
  C4991872: 270
"""


@pytest.fixture
def board(tmp_path: Path) -> Path:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(_PCB)
    return path


def _rotations(csv_text: str) -> dict[str, float]:
    return {r["Designator"]: float(r["Rotation"]) for r in csv.DictReader(io.StringIO(csv_text))}


def _cpl(board: Path, **kwargs) -> dict[str, float]:
    pcb = PCB.load(board)
    kwargs.setdefault("rotation_corrections", profile_rotation_corrections("jlcpcb"))
    return _rotations(export_pnp(pcb.footprints, "jlcpcb", pcb_path=board, **kwargs))


# --------------------------------------------------------------------------
# Sidecar parsing
# --------------------------------------------------------------------------


def test_parse_valid_sidecar_normalises_lcsc(tmp_path):
    raw = b"by_reference:\n  J1: 90\nby_lcsc:\n  ' c5156614 ': -90.5\n"
    overrides = parse_rotation_overrides(raw, tmp_path / SIDECAR_NAME)
    assert overrides.by_reference == {"J1": 90.0}
    assert overrides.by_lcsc == {"C5156614": -90.5}
    assert len(overrides.sha256) == 64


def test_empty_sidecar_is_valid_and_falsy(tmp_path):
    overrides = parse_rotation_overrides(b"# nothing yet\n", tmp_path / SIDECAR_NAME)
    assert not overrides


@pytest.mark.parametrize(
    "text",
    [
        "by_lcsc: [C1, C2]\n",  # wrong shape
        "by_reference:\n  J1: ninety\n",  # non-numeric
        "by_reference:\n  J1: true\n",  # bool is not degrees
        "by_reference:\n  J1: .inf\n",  # not finite
        "by_lcsc:\n  5156614: 90\n",  # not an LCSC number
        "by_ref:\n  J1: 90\n",  # typo'd section
        "- J1\n- J2\n",  # not a mapping
        "by_reference: {J1: 90\n",  # broken YAML
    ],
)
def test_invalid_sidecar_raises(tmp_path, text):
    with pytest.raises(RotationOverridesError):
        parse_rotation_overrides(text.encode(), tmp_path / SIDECAR_NAME)


def test_duplicate_lcsc_after_normalisation_rejected(tmp_path):
    with pytest.raises(RotationOverridesError, match="twice"):
        parse_rotation_overrides(b"by_lcsc:\n  C1: 90\n  c1: 180\n", tmp_path / SIDECAR_NAME)


def test_load_missing_file_is_an_error(tmp_path):
    with pytest.raises(RotationOverridesError):
        load_rotation_overrides(tmp_path / "nope.yaml")


def test_discover_sits_next_to_pcb(board):
    assert discover_rotation_overrides(board) is None
    (board.parent / SIDECAR_NAME).write_text(_SIDECAR)
    assert discover_rotation_overrides(board) == board.parent / SIDECAR_NAME


# --------------------------------------------------------------------------
# Resolution: precedence and additivity
# --------------------------------------------------------------------------


def _placement(ref="J1", footprint="Lib:FP", lcsc="") -> PlacementData:
    return PlacementData(ref, "v", footprint, 0, 0, 0, "F.Cu", lcsc=lcsc)


def test_precedence_reference_over_lcsc_over_glob(tmp_path):
    overrides = parse_rotation_overrides(
        b"by_reference:\n  J1: 10\nby_lcsc:\n  C1: 20\n", tmp_path / SIDECAR_NAME
    )
    glob = {"SOT-23*": 180.0}
    assert resolve_rotation_correction(_placement("J1", lcsc="C1"), glob, overrides) == (
        10.0,
        "by_reference",
    )
    assert resolve_rotation_correction(_placement("J2", lcsc="c1"), glob, overrides) == (
        20.0,
        "by_lcsc",
    )
    assert resolve_rotation_correction(
        _placement("Q1", "Package_TO_SOT_SMD:SOT-23"), glob, overrides
    ) == (180.0, "footprint_glob")
    assert resolve_rotation_correction(_placement("R1"), glob, overrides) == (0.0, None)


def test_sidecar_entry_replaces_glob_for_that_part(tmp_path):
    overrides = parse_rotation_overrides(b"by_reference:\n  Q1: 0\n", tmp_path / SIDECAR_NAME)
    degrees, source = resolve_rotation_correction(
        _placement("Q1", "Package_TO_SOT_SMD:SOT-23"), {"SOT-23*": 180.0}, overrides
    )
    assert (degrees, source) == (0.0, "by_reference")


def test_without_sidecar_connectors_are_unchanged(board):
    rot = _cpl(board)
    assert (rot["J1"], rot["J2"], rot["J3"]) == (0.0, 270.0, 180.0)


def test_issue_scenario_three_parts_corrected_by_lcsc(board, tmp_path):
    overrides = parse_rotation_overrides(_SIDECAR.encode(), tmp_path / SIDECAR_NAME)
    rot = _cpl(board, rotation_overrides=overrides)
    assert rot["J1"] == 90.0  # 0 + 90
    assert rot["J2"] == 0.0  # 270 + 90 wraps at 360
    assert rot["J3"] == 90.0  # 180 + 270 wraps at 360
    # The same footprint with a different LCSC number is NOT rotated.
    assert rot["J4"] == 0.0
    # Shipped-table correction still applies where the sidecar is silent.
    assert rot["Q1"] == 180.0


def test_bottom_layer_part_gets_the_same_additive_correction(board, tmp_path):
    overrides = parse_rotation_overrides(_SIDECAR.encode(), tmp_path / SIDECAR_NAME)
    rot = _cpl(board, rotation_overrides=overrides)
    assert rot["J5"] == 80.0  # 350 + 90, wrapped


def test_lcsc_from_bom_map_beats_missing_footprint_property(board, tmp_path):
    overrides = parse_rotation_overrides(b"by_lcsc:\n  C777: 90\n", tmp_path / SIDECAR_NAME)
    # J4 carries C9999999 on the footprint; the BOM's number wins.
    rot = _cpl(board, rotation_overrides=overrides, lcsc_by_reference={"J4": "C777"})
    assert rot["J4"] == 90.0


def test_footprint_without_lcsc_is_left_alone(board, tmp_path):
    overrides = parse_rotation_overrides(b"by_lcsc:\n  C1: 90\n", tmp_path / SIDECAR_NAME)
    assert _cpl(board, rotation_overrides=overrides)["R1"] == 0.0


# The footprint fallback names the same part as the PCB BOM reader (issue #12135).
# C51118 on SOT-23-5 is a shipped 270° catalog entry; an unlisted part falls
# back to the footprint's 180° default.
_ALIAS_PROPS = (("JLCPCB", "C99999999"), ("LCSC", "C51118"))


def _alias_board(tmp_path: Path, *props: tuple[str, str]) -> Path:
    """A board whose one SOT-23-5 carries *props*, in this order."""
    text = "".join(f'(property "{name}" "{value}")' for name, value in props)
    path = tmp_path / "aliases.kicad_pcb"
    path.write_text(
        _PCB[: _PCB.index("  (footprint")]
        + '(footprint "Package_TO_SOT_SMD:SOT-23-5" (layer "F.Cu") (at 10 10 0) (attr smd) '
        '(property "Reference" "U1") (property "Value" "AP2112K-3.3") '
        + text
        + '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))))'
    )
    return path


@pytest.mark.parametrize(
    "props, expected",
    [
        (_ALIAS_PROPS, "C51118"),  # the last populated alias wins, as for the BOM
        (_ALIAS_PROPS[::-1], "C99999999"),
        ((("JLCPCB", "C51118"), ("LCSC", "")), "C51118"),  # a trailing blank alias cannot clobber
        ((("LCSC", " "), ("JLCPCB", " C99999999 ")), "C99999999"),
    ],
    ids=["lcsc-last", "jlcpcb-last", "trailing-blank", "blank-then-padded"],
)
def test_footprint_lcsc_selects_the_part_the_pcb_bom_reports(tmp_path, props, expected):
    board = _alias_board(tmp_path, *props)
    assert footprint_lcsc(PCB.load(board).footprints[0]) == expected
    # The BOM reader picks the same alias; the CPL adapter also trims it.
    assert extract_bom_from_pcb(board).items[0].lcsc.strip() == expected


@pytest.mark.parametrize(
    "fp, expected",
    [
        (SimpleNamespace(properties={"LCSC": 51118}), "51118"),  # a non-string value
        (SimpleNamespace(properties={"LCSC": " C51118 "}), "C51118"),
        (SimpleNamespace(properties=None), ""),
        (SimpleNamespace(), ""),  # no properties at all
    ],
    ids=["int-value", "padded", "none", "missing"],
)
def test_footprint_lcsc_adapts_footprint_like_objects(fp, expected):
    assert footprint_lcsc(fp) == expected


def test_conflicting_aliases_take_the_catalog_rotation_of_the_bom_part(tmp_path):
    board = _alias_board(tmp_path, *_ALIAS_PROPS)
    footprints = PCB.load(board).footprints

    assert [p.lcsc for p in extract_placements(footprints)] == ["C51118"]
    assert _cpl(board)["U1"] == 270.0

    # An explicit BOM part still wins over the footprint's own aliases.
    overrides = parse_rotation_overrides(b"by_lcsc:\n  C777: 90\n", tmp_path / SIDECAR_NAME)
    parts = {"U1": "C777"}
    assert [p.lcsc for p in extract_placements(footprints, lcsc_by_reference=parts)] == ["C777"]
    assert _cpl(board, rotation_overrides=overrides, lcsc_by_reference=parts)["U1"] == 90.0


# --------------------------------------------------------------------------
# Review: applied entries, unreviewed list, stale keys
# --------------------------------------------------------------------------


def test_review_lists_applied_and_unreviewed(board):
    (board.parent / SIDECAR_NAME).write_text("by_lcsc:\n  C5156614: 90\nby_reference:\n  Z99: 90\n")
    review = review_cpl_rotations(board, "jlcpcb")
    applied = {(a["reference"], a["source"], a["key"], a["degrees"]) for a in review.applied}
    assert ("J1", "by_lcsc", "C5156614", 90.0) in applied
    assert ("J5", "by_lcsc", "C5156614", 90.0) in applied
    assert ("Q1", "footprint_glob", "Package_TO_SOT_SMD:SOT-23", 180.0) in applied
    # Polarised parts nothing matched: J2/J3/J4. R1 is not polarised; Q1 matched.
    assert [u["reference"] for u in review.unreviewed] == ["J2", "J3", "J4"]
    assert review.sidecar_sha256 and len(review.sidecar_sha256) == 64
    assert review.unmatched_overrides == ["by_reference:Z99"]


def test_review_without_sidecar_still_lists_unreviewed(board):
    review = review_cpl_rotations(board, "jlcpcb")
    assert review.sidecar is None
    assert "J1" in [u["reference"] for u in review.unreviewed]


def test_review_rejects_invalid_sidecar(board):
    (board.parent / SIDECAR_NAME).write_text("by_lcsc: nope\n")
    with pytest.raises(RotationOverridesError):
        review_cpl_rotations(board, "jlcpcb")


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("J1", True),
        ("U12", True),
        ("D3", True),
        ("Q1", True),
        ("LED2", True),
        ("R1", False),
        ("C5", False),
        ("JP1", True),
        ("SW1", True),
        ("Y1", True),
        ("X1", True),
        ("", False),
    ],
)
def test_polarised_prefixes(ref, expected):
    assert is_polarised_reference(ref) is expected


# --------------------------------------------------------------------------
# AssemblyPackage: auto-discovery, result recording, errors
# --------------------------------------------------------------------------


def _package(board: Path, **config) -> AssemblyPackage:
    return AssemblyPackage(
        board,
        None,
        "jlcpcb",
        AssemblyConfig(include_bom=False, include_gerbers=False, **config),
    )


def test_assembly_package_auto_discovers_sidecar(board, tmp_path):
    (board.parent / SIDECAR_NAME).write_text(_SIDECAR)
    result = _package(board).export(tmp_path / "out")
    assert result.success, result.errors
    rows = _rotations(result.pnp_path.read_text())
    assert (rows["J1"], rows["J2"], rows["J3"]) == (90.0, 0.0, 90.0)
    review = result.rotation_review
    assert review is not None and review.sidecar == str(board.parent / SIDECAR_NAME)
    # J1, J2, J3, J5 by LCSC plus Q1 by the shipped table.
    assert result.rotation_corrections_applied == 5
    assert "Rotation overrides" in str(result)


def test_assembly_package_without_sidecar_matches_old_behaviour(board, tmp_path):
    result = _package(board).export(tmp_path / "out")
    rows = _rotations(result.pnp_path.read_text())
    assert (rows["J1"], rows["J2"], rows["J3"]) == (0.0, 270.0, 180.0)
    assert result.rotation_corrections_applied == 1  # Q1 via the shipped table
    assert result.rotation_review.sidecar is None


def test_assembly_package_opt_out(board, tmp_path):
    (board.parent / SIDECAR_NAME).write_text(_SIDECAR)
    result = _package(board, no_rotation_overrides=True).export(tmp_path / "out")
    assert _rotations(result.pnp_path.read_text())["J1"] == 0.0


def test_assembly_package_explicit_path_must_exist(board, tmp_path):
    result = _package(board, rotation_overrides_path=tmp_path / "missing.yaml").export(
        tmp_path / "out"
    )
    assert not result.success
    assert any("CPL generation failed" in e for e in result.errors)


def test_invalid_sidecar_fails_the_cpl_instead_of_shipping_uncorrected(board, tmp_path):
    (board.parent / SIDECAR_NAME).write_text("by_reference:\n  J1: ninety\n")
    result = _package(board).export(tmp_path / "out")
    assert not result.success
    assert any("J1" in e for e in result.errors)


# --------------------------------------------------------------------------
# Readiness: provenance binding, report block, verify
# --------------------------------------------------------------------------


def _readiness_options(board: Path, out: Path):
    from types import SimpleNamespace

    return SimpleNamespace(
        assembly=True, pcb=board, output_dir=out, manufacturer="jlcpcb", include_tht=False
    )


def _ship_bundle(board: Path, out: Path) -> None:
    """A real export, so the retained CPL/BOM match what readiness re-derives."""
    result = AssemblyPackage(
        board, None, "jlcpcb", AssemblyConfig(include_bom=False, include_gerbers=False)
    ).export(out)
    assert result.success, result.errors


def test_readiness_report_block_records_sidecar_and_review(board, tmp_path):
    import hashlib

    from kicad_tools.cli.readiness_cmd import _cpl_rotation_state

    sidecar = board.parent / SIDECAR_NAME
    sidecar.write_text(_SIDECAR)
    out = tmp_path / "out"
    _ship_bundle(board, out)
    review, error = _cpl_rotation_state(_readiness_options(board, out))
    assert error is None and review is not None
    block = review.to_report("board/" + SIDECAR_NAME)
    assert block["sidecar"] == "board/" + SIDECAR_NAME
    assert block["sidecar_sha256"] == hashlib.sha256(sidecar.read_bytes()).hexdigest()
    assert {(a["reference"], a["source"], a["degrees"]) for a in block["applied"]} >= {
        ("J1", "by_lcsc", 90.0),
        ("J2", "by_lcsc", 90.0),
        ("J3", "by_lcsc", 270.0),
    }
    assert [u["reference"] for u in block["unreviewed"]] == ["J4"]


def test_verify_passes_on_untouched_bundle_and_fails_when_sidecar_edited(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    sidecar = board.parent / SIDECAR_NAME
    sidecar.write_text(_SIDECAR)
    out = tmp_path / "out"
    _ship_bundle(board, out)
    options = _readiness_options(board, out)
    assert _verify_cpl_rotations(options) == []

    sidecar.write_text(_SIDECAR.replace("C5156614: 90", "C5156614: 180"))
    problems = _verify_cpl_rotations(options)
    assert problems and any("J1" in p and "180" in p for p in problems)


def test_verify_defers_a_removed_sidecar_to_the_hash_binding(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    (board.parent / SIDECAR_NAME).write_text(_SIDECAR)
    out = tmp_path / "out"
    _ship_bundle(board, out)
    # Removed: the CPL still carries corrections the project no longer declares.
    (board.parent / SIDECAR_NAME).unlink()
    # With no sidecar present there is nothing to re-derive; the hash binding
    # (read_readiness: "input missing") is what catches this -- see below.
    assert _verify_cpl_rotations(_readiness_options(board, out)) == []


def test_verify_reports_invalid_sidecar(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    out = tmp_path / "out"
    _ship_bundle(board, out)
    (board.parent / SIDECAR_NAME).write_text("by_lcsc: nope\n")
    problems = _verify_cpl_rotations(_readiness_options(board, out))
    assert problems and "invalid" in problems[0]


def test_verify_without_sidecar_does_not_inspect_the_cpl(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    out = tmp_path / "out"
    _ship_bundle(board, out)
    assert _verify_cpl_rotations(_readiness_options(board, out)) == []


def test_review_records_empty_but_present_sidecar(board):
    # Issue #9362: an empty-but-present sidecar still has a path and a hash;
    # the old truthiness guard (via ``__bool__``) nulled both.
    (board.parent / SIDECAR_NAME).write_text("# comment only\n")
    review = review_cpl_rotations(board, "jlcpcb")
    assert review.sidecar == str(board.parent / SIDECAR_NAME)
    assert review.sidecar_sha256 and len(review.sidecar_sha256) == 64
    block = review.to_report("board/" + SIDECAR_NAME)
    assert block["sidecar"] == "board/" + SIDECAR_NAME
    assert block["sidecar_sha256"] == review.sidecar_sha256


# --------------------------------------------------------------------------
# The re-derivation must fail visibly, never silently skip (#9346)
# --------------------------------------------------------------------------


def test_unexpected_rederivation_error_is_reported_not_swallowed(board, tmp_path, monkeypatch):
    import kicad_tools.cli.readiness_cmd as readiness_cmd
    import kicad_tools.export.assembly as assembly_mod

    out = tmp_path / "out"
    _ship_bundle(board, out)

    def boom(*args, **kwargs):
        raise RuntimeError("rederive blew up")

    # Patch at the source module: _cpl_rotation_state imports the symbol at
    # call time, so the local import must see the replacement.
    monkeypatch.setattr(assembly_mod, "review_cpl_rotations", boom)
    options = _readiness_options(board, out)
    review, problem = readiness_cmd._cpl_rotation_state(options)
    assert review is None
    assert problem and "RuntimeError" in problem and "rederive blew up" in problem
    assert readiness_cmd._verify_cpl_rotations(options) == [problem]


def test_unreadable_board_reports_a_visible_skip_not_silence(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _cpl_rotation_state, _verify_cpl_rotations

    out = tmp_path / "out"
    _ship_bundle(board, out)
    # A CPL exists, so the export parsed this board once; if it no longer
    # parses the re-derivation must say so instead of passing by omission.
    board.write_text("(kicad_pcb (version 20240108)")
    review, problem = _cpl_rotation_state(_readiness_options(board, out))
    assert review is None
    assert problem and "skipped" in problem and "ParseError" in problem
    assert _verify_cpl_rotations(_readiness_options(board, out)) == [problem]


def test_report_block_records_the_skip(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _cpl_rotation_report_entry

    out = tmp_path / "out"
    _ship_bundle(board, out)
    board.write_text("(kicad_pcb (version 20240108)")
    entry = _cpl_rotation_report_entry(_readiness_options(board, out))
    assert entry is not None and "rederivation_skipped" in entry

    board.write_text(_PCB)
    entry = _cpl_rotation_report_entry(_readiness_options(board, out))
    assert entry is not None
    assert "rederivation_skipped" not in entry and "applied" in entry


def test_verify_still_reports_an_invalid_sidecar_message(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    out = tmp_path / "out"
    _ship_bundle(board, out)
    (board.parent / SIDECAR_NAME).write_text("by_lcsc: nope\n")
    problems = _verify_cpl_rotations(_readiness_options(board, out))
    assert problems and "invalid" in problems[0]


def test_readiness_rederivation_mirrors_include_tht(board, tmp_path, monkeypatch):
    import kicad_tools.export.assembly as assembly_mod
    from kicad_tools.cli.readiness_cmd import _cpl_rotation_state
    from kicad_tools.export.pnp import PnPExportConfig

    out = tmp_path / "out"
    _ship_bundle(board, out)
    captured: dict[str, object] = {}
    real = assembly_mod.review_cpl_rotations

    def spy(*args, **kwargs):
        captured["pnp_config"] = kwargs.get("pnp_config")
        return real(*args, **kwargs)

    monkeypatch.setattr(assembly_mod, "review_cpl_rotations", spy)
    _cpl_rotation_state(_readiness_options(board, out))
    assert captured["pnp_config"] is None  # no --include-tht: the fab's resolution

    options = _readiness_options(board, out)
    options.include_tht = True
    _cpl_rotation_state(options)
    assert captured["pnp_config"] == PnPExportConfig(exclude_tht=False)


def test_review_cpl_rotations_honours_exclude_tht(board):
    from kicad_tools.export.pnp import PnPExportConfig

    tht_refs = {"J1", "J2", "J4", "J5"}
    with_tht = review_cpl_rotations(board, "jlcpcb")
    assert tht_refs <= set(with_tht.rotations)
    without_tht = review_cpl_rotations(
        board, "jlcpcb", pnp_config=PnPExportConfig(exclude_tht=True)
    )
    assert not tht_refs & set(without_tht.rotations)
    assert "Q1" in without_tht.rotations


def test_resolve_pnp_config_mirrors_the_export_resolution():
    from kicad_tools.export.assembly import resolve_pnp_config
    from kicad_tools.export.pnp import PnPExportConfig

    explicit = PnPExportConfig(exclude_tht=False)
    assert resolve_pnp_config("jlcpcb", explicit) is explicit
    assert resolve_pnp_config("jlcpcb", None) is None  # aux-origin preset: left to the formatter
    assert resolve_pnp_config("oshpark", None) == PnPExportConfig(use_aux_origin=False)


def test_export_prints_the_unreviewed_rotation_list(board, tmp_path, capsys):
    # Issue #9362: `kct export` shows the same review list as the result's
    # __str__ (rendered from rotation_review_lines(), not a re-implementation).
    from kicad_tools.cli import export_cmd

    rc = export_cmd.main(
        [
            str(board),
            "--output",
            str(tmp_path / "mfg"),
            "--mfr",
            "jlcpcb",
            "--skip-preflight",
            "--no-bom",
            "--no-gerbers",
            "--no-report",
            "--no-project-zip",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Unreviewed rotation (no correction matched): J1, J2, J3, J4, J5" in out
    # A present sidecar also surfaces its provenance line.
    (board.parent / SIDECAR_NAME).write_text(_SIDECAR)
    rc = export_cmd.main(
        [
            str(board),
            "--output",
            str(tmp_path / "mfg2"),
            "--mfr",
            "jlcpcb",
            "--skip-preflight",
            "--no-bom",
            "--no-gerbers",
            "--no-report",
            "--no-project-zip",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Rotation overrides: cpl_rotations.yaml (4 row(s) corrected)" in out
    assert "Unreviewed rotation (no correction matched): J4" in out


def _bound_report(root: Path):
    import hashlib
    import json

    from tests.test_board_readiness import report_fixture, save

    report_fixture(root)
    sidecar = root / "output" / SIDECAR_NAME
    sidecar.write_text(_SIDECAR)
    report = json.loads((root / "output/readiness.json").read_text())
    report["inputs"][f"output/{SIDECAR_NAME}"] = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    save(root, report)
    return sidecar


def test_readiness_input_binds_sidecar_hash_missing_and_changed(tmp_path):
    from kicad_tools.cli.board_readiness import read_readiness

    sidecar = _bound_report(tmp_path)
    assert read_readiness(tmp_path)["status"] == "ready"

    sidecar.write_text(_SIDECAR + "by_reference:\n  J9: 90\n")
    changed = read_readiness(tmp_path)
    assert changed["status"] == "unverified" and "stale" in changed["blockers"][0]

    sidecar.unlink()
    missing = read_readiness(tmp_path)
    assert missing["status"] == "unverified"


def test_unlisted_rotation_sidecar_refuses_evidence(tmp_path):
    from kicad_tools.cli.board_readiness import read_readiness
    from tests.test_board_readiness import report_fixture

    report_fixture(tmp_path)
    (tmp_path / "output" / SIDECAR_NAME).write_text(_SIDECAR)
    result = read_readiness(tmp_path)
    assert result["status"] == "unverified"
    assert "omits current project or rule files" in result["blockers"][0]


@pytest.fixture
def catalog_board(tmp_path):
    """Board with previewed catalog parts and controls using the same footprint."""
    packages = [
        ("U1", "Package_TO_SOT_SMD:SOT-23-5", "C51118"),
        ("U2", "Package_TO_SOT_SMD:SOT-23-5", "C19829593"),
        ("D1", "LED_SMD:LED_0603_1608Metric", "C2286"),
        ("D2", "LED_SMD:LED_0603_1608Metric", "C12624"),
        ("D3", "Package_TO_SOT_SMD:SOT-23", "C408389"),
        ("U3", "Package_TO_SOT_SMD:SOT-23-5", ""),
        ("D4", "LED_SMD:LED_0603_1608Metric", "C99999999"),
        ("U4", "Package_TO_SOT_SMD:SOT-23-6", "C51118"),
    ]

    def write(angle):
        path = tmp_path / "catalog.kicad_pcb"
        rows = [
            f'''(footprint "{fp}" (layer "F.Cu") (at {10 + i * 3} 10 {angle}) (attr smd)
                 (property "Reference" "{ref}") (property "Value" "test") (property "LCSC" "{part}")
                 (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))'''
            for i, (ref, fp, part) in enumerate(packages)
        ]
        path.write_text(_PCB[: _PCB.index("  (footprint")] + "\n".join(rows) + ")")
        return path

    return write


@pytest.mark.parametrize("angle", [-90, 0, 90, 180, 270])
def test_jlcpcb_catalog_rotations_in_cpl(catalog_board, angle):
    board = catalog_board(angle)
    offsets = {"U1": 270, "U2": 270, "D1": 0, "D2": 0, "D3": 180, "U3": 180, "D4": 180, "U4": 180}
    assert _cpl(board) == {ref: (angle + offset) % 360 for ref, offset in offsets.items()}


def test_catalog_rotations_use_the_selected_parts_and_project_precedence(catalog_board):
    board = catalog_board(0)
    (board.parent / SIDECAR_NAME).write_text(
        "by_reference:\n  U1: 90\nby_lcsc:\n  C51118: 0\n  C2286: 180\n"
    )
    review = review_cpl_rotations(board, "jlcpcb-tier1", lcsc_by_reference={"U3": "c51118"})
    applied = {
        row["reference"]: (row["degrees"], row["source"], row["key"]) for row in review.applied
    }
    assert applied["U1"] == (90, "by_reference", "U1")
    assert applied["U3"] == (0, "by_lcsc", "C51118")
    assert applied["U2"] == (270, "catalog_lcsc", "C19829593")
    assert applied["D1"] == (180, "by_lcsc", "C2286")
    assert applied["D2"] == (0, "catalog_lcsc", "C12624")
    assert _cpl(board, lcsc_by_reference={"U3": "c51118"})["U3"] == 270
    other = review_cpl_rotations(board, "pcbway")
    assert all(row["source"] != "catalog_lcsc" for row in other.applied)


@pytest.mark.parametrize("manufacturer", ["jlcpcb", "jlcpcb-tier1"])
def test_cpl_only_uses_the_same_project_catalog_parts_as_full_export(catalog_board, manufacturer):
    from kicad_tools.cli import export_cmd

    pcb = catalog_board(0)
    parts = {"U1": "C51118", "U2": "C19829593", "D1": "C2286", "D2": "C12624"}
    board_text = pcb.read_text()
    for part in parts.values():
        board_text = board_text.replace(f'(property "LCSC" "{part}")', '(property "LCSC" "")')
    pcb.write_text(board_text)
    (pcb.parent / "project.kct").write_text(
        "kct_version: '1.0'\nproject:\n  name: Catalog rotations\nbom_entries:\n"
        + "".join(f"- ref: {ref}\n  part: device\n  lcsc: {part}\n" for ref, part in parts.items())
    )
    args = [
        str(pcb),
        "--mfr",
        manufacturer,
        "--no-auto-lcsc",
        "--no-gerbers",
        "--no-report",
        "--no-project-zip",
        "--skip-preflight",
    ]
    full = pcb.parent / "complete"
    assert export_cmd.main([*args, "--bom-source", "pcb", "-o", str(full)]) == 0
    expected = (full / "cpl_jlcpcb.csv").read_bytes()
    angles = _rotations(expected.decode())
    assert {ref: angles[ref] for ref in parts} == {"U1": 270, "U2": 270, "D1": 0, "D2": 0}
    only = pcb.parent / "placements"
    # No schematic is required when only the placements are requested.
    assert export_cmd.main([*args, "--no-bom", "-o", str(only)]) == 0
    assert (only / "cpl_jlcpcb.csv").read_bytes() == expected
    assert not (only / "bom_jlcpcb.csv").exists()


def test_cpl_only_reuses_the_selected_bom_without_searching_for_new_parts(
    catalog_board, monkeypatch
):
    pcb = catalog_board(0)
    pcb.write_text(
        pcb.read_text().replace(
            '(property "Reference" "U3") (property "Value" "test")',
            '(property "Reference" "U3") (property "Value" "AP2112K-3.3")',
        )
    )
    previous = pcb.parent / "previous.csv"
    content = "Comment,Designator,Footprint,LCSC Part #\nAP2112K-3.3,U3,Package_TO_SOT_SMD:SOT-23-5,C51118\n"
    previous.write_text(content)
    monkeypatch.setattr(
        "kicad_tools.export.assembly.enrich_bom_lcsc",
        lambda *a, **k: pytest.fail("unexpected catalog search"),
    )
    result = _package(pcb, merge_lcsc_from=previous).export(pcb.parent / "placements")
    assert result.success, result.errors
    assert result.bom_path is None
    assert _rotations(result.pnp_path.read_text())["U3"] == 270
    assert previous.read_text() == content


def test_rotation_counter_matches_catalog_offsets_in_the_default_python_export(catalog_board):
    from kicad_tools.export.pnp import count_rotation_corrections

    footprints = list(PCB.load(catalog_board(0)).footprints)
    angles = _rotations(export_pnp(footprints, "jlcpcb"))
    changed = [fp.reference for fp in footprints if angles[fp.reference] != fp.rotation]
    assert set(changed) == {"U1", "U2"}
    assert count_rotation_corrections(footprints, "jlcpcb") == len(changed)


def test_readiness_detects_stale_catalog_rotations_without_a_sidecar(catalog_board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    board = catalog_board(0)
    out = tmp_path / "output"
    out.mkdir()
    cpl = out / "cpl_jlcpcb.csv"
    cpl.write_text("Designator,Rotation\nU1,270\nD1,0.00\n")
    options = _readiness_options(board, out)
    assert _verify_cpl_rotations(options) == []
    cpl.write_text("Designator,Rotation\nU1,180.0\nD1,180.0\n")
    problems = _verify_cpl_rotations(options)
    assert any("U1" in message and "270" in message and "C51118" in message for message in problems)
    assert any("D1" in message and "0.0" in message and "C2286" in message for message in problems)


def test_verify_centers_against_the_retained_file(board, tmp_path):
    from kicad_tools.cli.readiness_cmd import _verify_cpl_rotations

    sidecar = board.parent / SIDECAR_NAME
    name = "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical"
    sidecar.write_text(f"centers_by_footprint_mm: {{'{name}': [4.5, 0.15]}}")
    out = tmp_path / "out"
    _ship_bundle(board, out)
    options = _readiness_options(board, out)
    assert _verify_cpl_rotations(options) == []
    cpl = next(out.glob("cpl*.csv"))
    with cpl.open() as stream:
        rows = list(csv.DictReader(stream))
    row = next(r for r in rows if r["Package"] == name)
    row["Mid X"] = "0.0000mm"
    with cpl.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    assert any(
        "position for " + row["Designator"] in error for error in _verify_cpl_rotations(options)
    )


def test_project_zip_retains_the_exact_placement_sidecar(board, tmp_path):
    import zipfile

    from kicad_tools.export.manufacturing import (
        ManufacturingConfig,
        ManufacturingPackage,
        ManufacturingResult,
    )

    sidecar = board.parent / SIDECAR_NAME
    sidecar.write_text(_SIDECAR)
    output = tmp_path / "out"
    assembly = _package(board).export(output)
    assert assembly.success
    result = ManufacturingResult(output_dir=output, assembly_result=assembly)
    package = ManufacturingPackage(board, manufacturer="jlcpcb", config=ManufacturingConfig())
    package._generate_project_zip(output, result)
    assert result.project_zip_path
    with zipfile.ZipFile(result.project_zip_path) as archive:
        assert archive.read(SIDECAR_NAME) == sidecar.read_bytes()
    sidecar.write_text(_SIDECAR + "# edited after export")
    package._generate_project_zip(output, result)
    assert any("sidecar changed" in e for e in result.errors)


def test_missing_center_on_another_footprint_for_the_same_part(board, tmp_path):
    from kicad_tools.export.manufacturing import ManufacturingResult, _build_manifest

    calibrated = "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical"
    variant = "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical"
    board.write_text(board.read_text().replace('"C5116483"', '" c5156614 "'))
    sidecar = board.parent / SIDECAR_NAME
    sidecar.write_text("by_lcsc: {C5156614: 0}\n")
    out = tmp_path / "out"

    def export():
        assembly = _package(board).export(out)
        assert assembly.success, assembly.errors
        manifest = _build_manifest(
            ManufacturingResult(out, assembly_result=assembly), board, "jlcpcb"
        )
        with assembly.pnp_path.open() as stream:
            rows = {row["Designator"]: row for row in csv.DictReader(stream)}
        return assembly, manifest, rows

    _, _, baseline = export()
    with sidecar.open("a") as stream:
        stream.write(f"centers_by_footprint_mm:\n  '{calibrated}': [2, 0]\n")
    assembly, manifest, rows = export()
    expected = [{"reference": "J2", "footprint": variant, "lcsc": "C5156614"}]
    assert assembly.rotation_review.to_report()["uncalibrated_centers"] == expected
    assert manifest["uncalibrated_placement_centers"] == expected
    assert any(
        "Review placement center for J2" in line for line in assembly.rotation_review_lines()
    )
    assert rows["J2"] == baseline["J2"]
    assert rows["J1"]["Mid X"] != baseline["J1"]["Mid X"]

    with sidecar.open("a") as stream:
        stream.write(f"  '{variant}': [0, 0]\n")
    reviewed, manifest, _ = export()
    assert "uncalibrated_placement_centers" not in manifest
    assert "uncalibrated_centers" not in reviewed.rotation_review.to_report()
    assert not any("Review placement center" in line for line in reviewed.rotation_review_lines())
