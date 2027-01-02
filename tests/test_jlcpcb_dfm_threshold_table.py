"""JLCPCB versioned DFM threshold table (Issue #8839)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.cli.check_cmd import _apply_dfm_table
from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import (
    DFM_OPTIONAL_THRESHOLD_NAMES,
    DFM_OZ_SNAP_TOLERANCE,
    DFM_THRESHOLD_NAMES,
)


@pytest.fixture(scope="module")
def table():
    t = get_profile("jlcpcb").dfm_thresholds
    assert t is not None
    return t


def test_table_has_version(table):
    assert table.version >= 1


def test_every_threshold_has_provenance(table):
    for entry in table.entries:
        names = set(entry.thresholds)
        assert names - set(DFM_THRESHOLD_NAMES) <= set(DFM_OPTIONAL_THRESHOLD_NAMES)
        for name, th in entry.thresholds.items():
            assert th.source_url.startswith("http"), (entry.key, name)
            assert len(th.retrieved) == 10 and th.retrieved[4] == "-", (entry.key, name)
            assert th.basis in {"capability_page", "observed_jlcdfm"}
        if entry.construction is None:
            # A weight-keyed entry carries every required number (#8839).
            assert set(DFM_THRESHOLD_NAMES) <= names, entry.key
        else:
            # A construction entry may leave an unsourced number out (#10925),
            # but only explicitly: what it omits is exactly ``unsourced``.
            assert set(DFM_THRESHOLD_NAMES) - names == set(entry.unsourced_thresholds)


def test_every_design_rule_stackup_is_covered(table):
    p = get_profile("jlcpcb")
    for key, rules in p.design_rules.items():
        layers = int(key.split("layer_")[0])
        assert p.get_dfm_entry(layers, rules.outer_copper_oz, rules.inner_copper_oz), key


def test_pth_ring_varies_by_copper_weight():
    p = get_profile("jlcpcb")
    one = p.get_dfm_entry(2, 1.0, 0.0).thresholds["annular_ring_pth"].danger_mm
    two = p.get_dfm_entry(4, 2.0, 0.5).thresholds["annular_ring_pth"].danger_mm
    assert one == pytest.approx(0.18)
    assert two == pytest.approx(0.254)


def test_observed_2oz_trace_spacing_recorded():
    ts = get_profile("jlcpcb").get_dfm_entry(4, 2.0, 0.5).thresholds["trace_spacing"]
    assert (ts.danger_mm, ts.warning_mm) == (0.10, 0.15)
    assert ts.basis == "observed_jlcdfm"


@pytest.mark.parametrize("stackup", [(4, 3.0, 0.5), (2, 3.0, 0.0), (4, 2.0, 1.0)])
def test_missing_stackup_has_no_fallback(stackup):
    assert get_profile("jlcpcb").get_dfm_entry(*stackup) is None


def _checker(n_layers=4, copper_oz=2.0):
    return SimpleNamespace(
        pcb=SimpleNamespace(copper_layers=list(range(n_layers))),
        design_rules=get_profile("jlcpcb").get_design_rules(n_layers, copper_oz),
    )


def test_apply_table_missing_stackup_is_incomplete(capsys):
    cw: dict = {}
    checker = _checker(copper_oz=1.0)
    assert checker.design_rules.trace_width_warning_mm is not None
    assert _apply_dfm_table(checker, "jlcpcb", 4, 3.0, 0.5, 1.0, cw) is True
    assert cw["dfm_table"]["entry"] is None
    assert checker.design_rules.trace_width_warning_mm is None
    assert "INCOMPLETE" in capsys.readouterr().err


def test_apply_table_2oz_floors():
    cw: dict = {}
    c = _checker()
    assert _apply_dfm_table(c, "jlcpcb", 4, 2.0, 0.5, 1.0, cw) is False
    assert c.design_rules.min_pth_annular_ring_mm == pytest.approx(0.254)
    assert c.design_rules.min_solder_mask_dam_mm == pytest.approx(0.20)
    assert cw["dfm_table"]["entry"] == "4layer_2oz"


def test_apply_table_none_profile_fields_use_table_floor():
    """Optional profile fields left as None must not crash max() (#8839)."""
    from dataclasses import replace

    c = _checker()
    c.design_rules = replace(
        c.design_rules, min_smd_pad_clearance_mm=None, min_pth_annular_ring_mm=None
    )
    assert _apply_dfm_table(c, "jlcpcb", 4, 2.0, 0.5, 1.0, {}) is False
    assert c.design_rules.min_pth_annular_ring_mm == pytest.approx(0.254)
    assert c.design_rules.min_smd_pad_clearance_mm is not None


def test_verdict_incomplete_when_dfm_missing(tmp_path):
    from kicad_tools.cli.check_cmd import evaluate_check_verdict

    results = SimpleNamespace(violations=[], mask_copper_assessments=[], rules_checked=1)
    v = evaluate_check_verdict(
        tmp_path / "x.kicad_pcb", results, drc_only=True, dfm_incomplete=True
    )
    assert v.verdict == "incomplete" and v.exit_code != 0
    ok = evaluate_check_verdict(
        tmp_path / "x.kicad_pcb", results, drc_only=True, dfm_incomplete=True, allow_incomplete=True
    )
    assert ok.verdict == "incomplete" and ok.exit_code == 0
    clean = evaluate_check_verdict(tmp_path / "x.kicad_pcb", results, drc_only=True)
    assert clean.verdict == "pass"


_REPO = Path(__file__).resolve().parent.parent
_BOARD_4L = _REPO / "boards/03-usb-joystick/output/usb_joystick_routed.kicad_pcb"


@pytest.mark.parametrize("inner", [0.5, 0.434286, 0.45])
def test_lookup_snaps_stock_inner_copper(inner):
    """KiCad's stock 0.0152 mm inner copper is the fab's 0.5 oz (review item 1)."""
    assert get_profile("jlcpcb").get_dfm_entry(4, 1.0, inner).key == "4layer_1oz"


@pytest.mark.parametrize("stackup", [(4, 2.5, 0.5), (4, 1.0, 0.25), (6, 1.0, 2.0)])
def test_lookup_snap_does_not_reach_unoffered_weights(stackup):
    assert get_profile("jlcpcb").get_dfm_entry(*stackup) is None


# Each main() is a full `kct check` (~13s locally); allow headroom on loaded CI.
@pytest.mark.timeout(300)
def test_real_4layer_board_is_not_incomplete(capsys):
    """Regression: a committed 4L board with a stock stackup must not go incomplete."""
    from kicad_tools.cli.check_cmd import main

    main([str(_BOARD_4L), "--mfr", "jlcpcb", "--skip", "mask_to_copper", "--format", "json"])
    out = capsys.readouterr().out
    data = json.loads(out[out.index("{") :])
    # The overall verdict can also be "incomplete" for an unrelated reason
    # (fab DFM parity, #8845), so assert on this table's own lookup.
    dfm = data["copper_weights"]["dfm_table"]
    assert dfm["entry"] is not None and dfm["entry"].startswith("4layer_")


# Each main() is a full `kct check` (~13s locally); allow headroom on loaded CI.
@pytest.mark.timeout(300)
def test_real_board_3oz_is_incomplete_and_allow_incomplete(capsys):
    from kicad_tools.cli.check_cmd import main

    args = [str(_BOARD_4L), "--mfr", "jlcpcb", "--skip", "mask_to_copper", "--copper", "3"]
    assert main(args) != 0
    assert main([*args, "--allow-incomplete"]) == 0


def test_table_floors_not_looser_than_profile_outer_floor():
    """Table danger floors may only tighten the profile's outer floors."""
    p = get_profile("jlcpcb")
    for key, rules in p.design_rules.items():
        layers = int(key.split("layer_")[0])
        e = p.get_dfm_entry(layers, rules.outer_copper_oz, rules.inner_copper_oz)
        assert e.thresholds["annular_ring_pth"].danger_mm >= (rules.min_pth_annular_ring_mm or 0)
        assert e.thresholds["mask_bridge"].danger_mm >= rules.min_solder_mask_dam_mm - 1e-9


def test_observed_warning_basis_recorded():
    e = get_profile("jlcpcb").get_dfm_entry(4, 2.0, 0.5)
    assert e.thresholds["annular_ring_via"].warning_basis == "observed_jlcdfm"
    assert e.thresholds["pad_spacing"].warning_mm == pytest.approx(0.13)


# Bump ``version`` in jlcpcb.yaml AND this digest together when any number,
# ``source_url``, ``retrieved`` date or ``construction`` binding changes (the
# digest covers provenance, not just the millimetre values).
_PINNED = (6, "d3519b3c9158549f")


def _digest(table) -> str:
    rows = [
        (
            e.key,
            e.layers,
            e.outer_oz,
            e.inner_oz,
            e.construction,
            n,
            t.danger_mm,
            t.warning_mm,
            t.basis,
            t.warning_basis,
            t.source_url,
            t.retrieved,
        )
        for e in table.entries
        for n, t in sorted(e.thresholds.items())
    ]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]


def test_version_pinned_to_content_digest(table):
    assert (table.version, _digest(table)) == _PINNED, (
        f"dfm_thresholds changed: bump version and set _PINNED = ({table.version + 1}, "
        f"{_digest(table)!r})"
    )


def test_drc_checker_default_fails_closed_on_3oz_jlcpcb():
    """Non-`kct check` DRCChecker callers keep the #8836 fail-closed raise.

    Only ``kct check`` opts out (``strict_copper=False``) because it applies the
    table's ``incomplete`` verdict; export/MCP/fix-drc/audit paths must not
    silently fall back to 1 oz floors.
    """
    from kicad_tools.manufacturers.base import UnsupportedCopperWeightError
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.checker import DRCChecker

    pcb = PCB.load(str(_BOARD_4L))
    with pytest.raises(UnsupportedCopperWeightError):
        DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=3.0)
    # The explicit opt-out used by `kct check` does not raise.
    DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=3.0, strict_copper=False)


# --- Issue #8857: one effective-rules path for check / apply-rules / .kicad_dru

_FLOOR_FIELDS = {
    "trace_spacing": "min_clearance_mm",
    "pad_spacing": "min_smd_pad_clearance_mm",
    "annular_ring_via": "min_annular_ring_mm",
    "annular_ring_pth": "min_pth_annular_ring_mm",
    "mask_bridge": "min_solder_mask_dam_mm",
    "tht_smd_spacing": "tht_smd_danger_mm",
}


def _weight_keyed_entries():
    """Entries the oz snap resolves; construction entries are exact-id only (#10925)."""
    t = get_profile("jlcpcb").dfm_thresholds
    return [e for e in t.entries if e.construction is None]


def _table_stackups():
    return [(e.layers, e.outer_oz, e.inner_oz) for e in _weight_keyed_entries()]


@pytest.mark.parametrize("stackup", _table_stackups())
def test_effective_rules_meet_table_floors_and_match_check(stackup):
    layers, outer, inner = stackup
    p = get_profile("jlcpcb")
    entry = p.get_dfm_entry(*stackup)
    eff = p.get_design_rules(layers, outer)
    for name, field_name in _FLOOR_FIELDS.items():
        assert getattr(eff, field_name) >= entry.thresholds[name].danger_mm - 1e-9, (
            entry.key,
            field_name,
        )
    assert eff.tht_smd_warning_mm == pytest.approx(entry.thresholds["tht_smd_spacing"].warning_mm)
    # kct check applies the same floors: its result equals the profile's.
    c = SimpleNamespace(
        pcb=SimpleNamespace(copper_layers=list(range(layers))),
        design_rules=p._base_design_rules(layers, outer),
    )
    assert _apply_dfm_table(c, "jlcpcb", layers, outer, inner, outer, {}) is False
    # ``get_design_rules(layers, outer)`` cannot express the inner weight, so for
    # the 1 oz-inner stackup it resolves the 0.5 oz-inner entry; the optional
    # #10173 ``trace_width`` warning is therefore compared against the entry the
    # check path actually resolved, and everything else must be identical.
    from dataclasses import replace

    tw = entry.thresholds.get("trace_width")
    assert c.design_rules.trace_width_warning_mm == (tw.warning_mm if tw else None)
    assert replace(c.design_rules, trace_width_warning_mm=None) == replace(
        eff, trace_width_warning_mm=None
    )


def test_tht_smd_spacing_thresholds_recorded_on_all_stackups(table):
    """Issue #10172: JLCPCB profile carries calibrated THT-to-SMD bands with provenance."""
    for entry in table.entries:
        th = entry.thresholds["tht_smd_spacing"]
        assert th.danger_mm == pytest.approx(2.032)
        assert th.warning_mm == pytest.approx(3.05)
        assert th.basis == "observed_jlcdfm"
        assert th.source_url == "https://github.com/2AMLogic/kicad-tools/issues/9421"
        assert th.retrieved == "2026-11-18"


def test_checker_tht_smd_spacing_verdict_follows_loaded_profile_threshold(monkeypatch):
    """Issue #10172: varying the loaded JLCPCB profile threshold shifts the checker verdict."""
    from dataclasses import replace

    from kicad_tools.manufacturers.base import DfmEntry, DfmThresholdTable
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.sexp import parse_string
    from kicad_tools.validate.checker import DRCChecker

    # THT 1.6 mm round pad at x=0 (edge x=0.8); SMD 1 mm square at x = 0.8 + 2.2 + 0.5 = 3.5.
    # Copper-edge gap is 2.20 mm: warning under the default 2.032 / 3.05 mm profile bands.
    pcb = PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
              (general (thickness 1.6))
              (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
              (net 0 "") (net 1 "A") (net 2 "B")
              (footprint "T" (layer "F.Cu") (at 0 0) (property "Reference" "J1")
                (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9)
                  (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "tht")))
              (footprint "S" (layer "F.Cu") (at 3.5 0) (property "Reference" "R1")
                (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "B") (uuid "smd"))))"""
        )
    )
    profile = get_profile("jlcpcb")
    base_table = profile.dfm_thresholds
    assert base_table is not None

    def _with_tht_band(danger_mm: float, warning_mm: float) -> DfmThresholdTable:
        entries = []
        for e in base_table.entries:
            new_th = replace(
                e.thresholds["tht_smd_spacing"],
                danger_mm=danger_mm,
                warning_mm=warning_mm,
            )
            entries.append(
                DfmEntry(
                    key=e.key,
                    layers=e.layers,
                    outer_oz=e.outer_oz,
                    inner_oz=e.inner_oz,
                    thresholds={**e.thresholds, "tht_smd_spacing": new_th},
                )
            )
        return DfmThresholdTable(version=base_table.version, entries=tuple(entries))

    # Default profile: 2.20 mm sits between 2.032 and 3.05 -> warning.
    default_found = (
        DRCChecker(pcb, manufacturer="jlcpcb", layers=2, fab_view=True)
        .check_tht_smd_spacing()
        .violations
    )
    assert [v.severity for v in default_found] == ["warning"]

    # Tighter profile (danger=2.50, warning=3.50): 2.20 mm becomes error.
    monkeypatch.setattr(profile, "dfm_thresholds", _with_tht_band(2.50, 3.50))
    tight_found = (
        DRCChecker(pcb, manufacturer="jlcpcb", layers=2, fab_view=True)
        .check_tht_smd_spacing()
        .violations
    )
    assert [v.severity for v in tight_found] == ["error"]
    assert tight_found[0].required_value == pytest.approx(2.50)

    # Looser profile (danger=1.50, warning=2.10): 2.20 mm becomes clean.
    monkeypatch.setattr(profile, "dfm_thresholds", _with_tht_band(1.50, 2.10))
    loose_found = (
        DRCChecker(pcb, manufacturer="jlcpcb", layers=2, fab_view=True)
        .check_tht_smd_spacing()
        .violations
    )
    assert not loose_found


def test_4layer_2oz_mask_dam_is_table_floor_everywhere():
    """The divergence behind #8857: profile said 0.1, table (and check) 0.2."""
    from kicad_tools.manufacturers.dru_generator import generate_dru

    eff = get_profile("jlcpcb").get_design_rules(4, 2.0)
    assert eff.min_solder_mask_dam_mm == pytest.approx(0.20)
    assert "0.2" in generate_dru(eff, "JLCPCB")


@pytest.mark.parametrize("stackup", [s for s in _table_stackups() if s[0] > 2])
def test_inner_and_outer_spacing_stay_separate(stackup):
    layers, outer, _ = stackup
    p = get_profile("jlcpcb")
    base = p._base_design_rules(layers, outer)
    eff = p.get_design_rules(layers, outer)
    assert eff.min_inner_clearance_mm == base.min_inner_clearance_mm


def test_3oz_main_is_incomplete_not_error(tmp_path):
    from kicad_tools.cli.check_cmd import evaluate_check_verdict

    c = SimpleNamespace(
        pcb=SimpleNamespace(copper_layers=list(range(4))),
        design_rules=get_profile("jlcpcb").get_design_rules(4, 1.0),
    )
    assert _apply_dfm_table(c, "jlcpcb", 4, 3.0, 0.5, 1.0, {}) is True
    res = SimpleNamespace(violations=[], mask_copper_assessments=[], rules_checked=1)
    v = evaluate_check_verdict(tmp_path / "x.kicad_pcb", res, drc_only=True, dfm_incomplete=True)
    assert v.verdict == "incomplete"


def test_trace_width_is_optional_and_recorded_only_for_4layer_1oz(table):
    """#10173: the optional threshold exists only where JLCDFM evidence does."""
    with_tw = [e.key for e in table.entries if "trace_width" in e.thresholds]
    assert with_tw == ["4layer_1oz"]
    tw = table.lookup(4, 1.0, 0.5).thresholds["trace_width"]
    assert tw.warning_mm == pytest.approx(0.1524)
    assert tw.danger_mm == pytest.approx(0.1016)
    assert tw.warning_basis == "observed_jlcdfm"
    assert tw.source_url.endswith("/issues/10173")


def test_trace_width_warning_is_applied_without_moving_the_error_floor():
    p = get_profile("jlcpcb")
    rules = p.get_design_rules(4, 1.0)
    assert rules.trace_width_warning_mm == pytest.approx(0.1524)
    assert rules.min_trace_width_mm == pytest.approx(0.1016)  # error floor unchanged
    assert p.get_design_rules(2, 1.0).trace_width_warning_mm is None
    assert p.get_design_rules(6, 1.0).trace_width_warning_mm is None


# --- Issue #10925: a named factory construction binds to its own process table

_EVIDENCE = _REPO / "tests/fixtures/fab_dfm_parity"
_CAPABILITIES = json.loads((_EVIDENCE / "jlcpcb_capabilities_2026-11-30.json").read_text())
_GUIDE = json.loads((_EVIDENCE / "jlcpcb_copper_weight_guide_2026-11-30.json").read_text())
_CAPABILITY_URL = "https://jlcpcb.com/capabilities/pcb-capabilities"
_FINISHED_2_2_INNER_OZ = 0.061 / 0.035  # 1.742857 oz: the finished copper, not the order weight


def _construction_entry(factory_id: str):
    entry = get_profile("jlcpcb").get_dfm_entry(
        4, 2.0, _FINISHED_2_2_INNER_OZ, construction=factory_id
    )
    assert entry is not None and entry.construction == factory_id
    return entry


def test_finished_inner_copper_is_not_the_order_weight():
    """0.061 mm is 1.74 oz: 0.26 oz from the 2 oz order, well outside the snap."""
    assert abs(_FINISHED_2_2_INNER_OZ - 2.0) > DFM_OZ_SNAP_TOLERANCE


@pytest.mark.parametrize(
    "factory_id,key",
    [("JLC041621-3313", "4layer_2oz_inner1oz"), ("JLC041622-3313", "4layer_2oz_inner2oz")],
)
def test_heavy_inner_constructions_bind_to_their_own_entry(factory_id, key):
    assert _construction_entry(factory_id).key == key


@pytest.mark.parametrize(
    "stackup",
    [(4, 2.0, 1.0), (4, 2.0, 2.0), (4, 2.0, _FINISHED_2_2_INNER_OZ), (4, 2.0, 0.030 / 0.035)],
)
def test_construction_entries_never_resolve_by_weight(stackup):
    """Neither the nominal order weights nor the finished copper snap to them."""
    p = get_profile("jlcpcb")
    assert p.get_dfm_entry(*stackup) is None
    assert p.dfm_thresholds.lookup(*stackup) is None


def test_construction_lookup_is_exact_not_nearest():
    p = get_profile("jlcpcb")
    # An id with no entry falls through to the weight snap (unchanged) ...
    e = p.get_dfm_entry(4, 1.0, 0.5, construction="JLC04161H-3313")
    assert e is not None and e.key == "4layer_1oz" and e.construction is None
    # ... and so does a typo, a wrong layer count, or any other thickness-less id.
    assert p.get_dfm_entry(4, 2.0, _FINISHED_2_2_INNER_OZ, construction="JLC041622-9999") is None
    assert p.get_dfm_entry(6, 2.0, _FINISHED_2_2_INNER_OZ, construction="JLC041622-3313") is None
    assert p.get_dfm_entry(4, 2.0, _FINISHED_2_2_INNER_OZ, construction="") is None


def test_2_2_construction_inner_floor_is_sourced_and_applied():
    p = get_profile("jlcpcb")
    entry = _construction_entry("JLC041622-3313")
    assert entry.thresholds["inner_trace_spacing"].danger_mm == pytest.approx(0.15)
    assert entry.thresholds["inner_trace_spacing"].basis == "capability_page"
    eff = p.get_design_rules(4, 2.0, construction="JLC041622-3313")
    assert eff.min_clearance_mm == pytest.approx(0.15)  # outer
    assert eff.min_inner_clearance_mm == pytest.approx(0.15)  # tightened from the 0.1016 preset
    # Without the construction the same 2 oz preset keeps its 0.1016 mm inner floor.
    assert p.get_design_rules(4, 2.0).min_inner_clearance_mm == pytest.approx(0.1016)


def test_2_1_construction_inner_floor_only_tightens():
    p = get_profile("jlcpcb")
    entry = _construction_entry("JLC041621-3313")
    assert entry.thresholds["inner_trace_spacing"].danger_mm == pytest.approx(0.09)
    eff = p.get_design_rules(4, 2.0, construction="JLC041621-3313")
    assert eff.min_inner_clearance_mm == pytest.approx(0.1016)  # max(0.1016, 0.09)
    assert eff.min_clearance_mm == pytest.approx(0.15)


def test_inner_and_outer_floors_are_not_applied_to_each_other():
    from dataclasses import replace

    p = get_profile("jlcpcb")
    entry = _construction_entry("JLC041621-3313")  # outer 0.15, inner 0.09
    loose = replace(
        p._base_design_rules(4, 2.0), min_clearance_mm=0.05, min_inner_clearance_mm=0.05
    )
    eff = p.apply_dfm_floors(loose, entry)
    assert eff.min_clearance_mm == pytest.approx(0.15)  # from trace_spacing only
    assert eff.min_inner_clearance_mm == pytest.approx(0.09)  # from inner_trace_spacing only
    # Inner layers sharing the outer floor stay that way when the inner figure is looser.
    shared = replace(p._base_design_rules(4, 2.0), min_inner_clearance_mm=None)
    assert p.apply_dfm_floors(shared, entry).min_inner_clearance_mm is None


def test_unsourced_annular_ring_via_leaves_the_profile_floor():
    entry = _construction_entry("JLC041622-3313")
    assert entry.unsourced_thresholds == ("annular_ring_via",)
    p = get_profile("jlcpcb")
    eff = p.get_design_rules(4, 2.0, construction="JLC041622-3313")
    assert eff.min_annular_ring_mm == pytest.approx(
        p._base_design_rules(4, 2.0).min_annular_ring_mm
    )
    assert eff.min_annular_ring_mm == pytest.approx(0.10)


@pytest.mark.parametrize("factory_id", ["JLC041621-3313", "JLC041622-3313"])
def test_construction_entries_match_the_committed_evidence(factory_id):
    """Every number is read off the captured pages (or the #9421 JLCDFM read)."""
    rows = _CAPABILITIES["rows"]
    t = _construction_entry(factory_id).thresholds

    def capability_page(th) -> bool:
        return (
            th.basis == "capability_page"
            and th.source_url == _CAPABILITY_URL
            and th.retrieved == _CAPABILITIES["retrieved"]
        )

    # "Min. track width and spacing (2 oz) ... Multilayer: 0.15 / 0.15 mm (6 / 6 mil)"
    assert "Multilayer: 0.15 / 0.15 mm" in rows["min_track_width_and_spacing_2oz"]["description"]
    assert t["trace_spacing"].danger_mm == pytest.approx(0.15) and capability_page(
        t["trace_spacing"]
    )
    # The inner floor follows the inner copper's weight: 2 oz for the 2/2 build, 1 oz for 2/1.
    inner_oz = _construction_entry(factory_id).inner_oz
    inner_mm = {2.0: 0.15, 1.0: 0.09}[inner_oz]
    row = rows[f"min_track_width_and_spacing_{inner_oz:g}oz"]
    assert f"Multilayer: {inner_mm:.2f} / {inner_mm:.2f} mm" in row["description"]
    assert t["inner_trace_spacing"].danger_mm == pytest.approx(inner_mm)
    assert capability_page(t["inner_trace_spacing"])
    guide = {r["copper_weight"]: r for r in _GUIDE["design_rules_min_trace_width_space"]}
    assert guide["0.5oz or 1oz"]["min_trace_width_space"].startswith("0.09 mm")
    assert guide["0.5oz or 1oz"]["applicable_pcb_type"] == "≥ 4 layers FR4"
    # The guide's 2 oz row is its any-layer figure; the page's Multilayer row governs (#8865).
    assert guide["2oz"]["min_trace_width_space"].startswith("0.16 mm")
    assert rows["finished_inner_layer_copper"]["capability"] == "0.5 oz / 1 oz / 2 oz"
    assert [r for r in _GUIDE["available_copper_weights"] if r["layer"] == "Inner layer"][0][
        "available_copper_weight"
    ] == "0.5oz (default), 1oz, 2oz"
    # Same-net spacing is a separate, labelled figure.
    assert rows["same_net_track_spacing"]["capability"] == "0.25mm"
    assert t["same_net_spacing"].danger_mm == pytest.approx(0.25) and capability_page(
        t["same_net_spacing"]
    )
    assert rows["smd_pad_to_pad_clearance_different_nets"]["capability"] == "0.15mm"
    assert t["pad_spacing"].danger_mm == pytest.approx(0.15) and capability_page(t["pad_spacing"])
    assert "2 oz: 0.254 mm or above" in rows["pth_annular_ring"]["description"]
    assert t["annular_ring_pth"].danger_mm == pytest.approx(0.254) and capability_page(
        t["annular_ring_pth"]
    )
    assert "2oz: Min. pad spacing: 0.20 mm" in rows["soldermask_bridge"]["description"]
    assert t["mask_bridge"].danger_mm == pytest.approx(0.2) and capability_page(t["mask_bridge"])
    th = t["tht_smd_spacing"]
    assert (th.danger_mm, th.warning_mm, th.basis) == (2.032, 3.05, "observed_jlcdfm")
    assert th.source_url == "https://github.com/2AMLogic/kicad-tools/issues/9421"
    # The page states the via as a hole/diameter pair, not a ring: nothing was invented.
    assert (
        "0.15 mm hole size / 0.25 mm via diameter"
        in rows["min_via_hole_size_diameter"]["description"]
    )
    assert "annular_ring_via" not in t


def test_spacing_scopes_label_layers_and_nets():
    from kicad_tools.manufacturers.base import DFM_SPACING_SCOPES

    assert DFM_SPACING_SCOPES == {
        "trace_spacing": ("outer", "unlike_net"),
        "inner_trace_spacing": ("inner", "unlike_net"),
        "pad_spacing": ("outer", "unlike_net"),
        "same_net_spacing": (None, "same_net"),
    }


def test_check_receipt_names_the_construction_and_resolved_entry():
    cw: dict = {}
    c = _checker(copper_oz=2.0)
    assert (
        _apply_dfm_table(
            c, "jlcpcb", 4, 2.0, _FINISHED_2_2_INNER_OZ, 2.0, cw, construction="JLC041622-3313"
        )
        is False
    )
    dfm = cw["dfm_table"]
    assert dfm["version"] == 6
    assert dfm["construction"] == "JLC041622-3313"
    assert dfm["resolved_by"] == "construction"
    assert dfm["entry"] == "4layer_2oz_inner2oz"
    assert dfm["stackup"] == "4-layer, 2oz outer / 1.74286oz inner, construction JLC041622-3313"
    assert dfm["unsourced"] == ["annular_ring_via"]
    assert c.design_rules.min_inner_clearance_mm == pytest.approx(0.15)


def test_receipt_labels_same_net_and_unlike_net_spacings_apart():
    cw: dict = {}
    c = _checker(copper_oz=2.0)
    _apply_dfm_table(
        c, "jlcpcb", 4, 2.0, _FINISHED_2_2_INNER_OZ, 2.0, cw, construction="JLC041622-3313"
    )
    th = cw["dfm_table"]["thresholds"]
    assert th["trace_spacing"]["scope"] == {"layers": "outer", "nets": "unlike_net"}
    assert th["inner_trace_spacing"]["scope"] == {"layers": "inner", "nets": "unlike_net"}
    assert th["same_net_spacing"]["scope"] == {"layers": None, "nets": "same_net"}
    assert th["pad_spacing"]["scope"] == {"layers": "outer", "nets": "unlike_net"}
    assert "scope" not in th["mask_bridge"]
    assert cw["dfm_table"]["same_net_distinction"].startswith(
        "sourced: same_net_spacing 0.25 mm (capability_page)"
    )


def test_receipt_says_the_same_net_distinction_is_unsourced_where_it_is():
    cw: dict = {}
    c = _checker(copper_oz=1.0)
    _apply_dfm_table(c, "jlcpcb", 4, 1.0, 0.5, 1.0, cw)
    dfm = cw["dfm_table"]
    assert (dfm["entry"], dfm["construction"], dfm["resolved_by"]) == ("4layer_1oz", None, "weight")
    assert dfm["unsourced"] == []
    assert dfm["same_net_distinction"].startswith("unsourced:")


def test_70_61_board_without_a_construction_stays_incomplete(capsys):
    cw: dict = {}
    c = _checker(copper_oz=2.0)
    assert _apply_dfm_table(c, "jlcpcb", 4, 2.0, _FINISHED_2_2_INNER_OZ, 2.0, cw) is True
    assert cw["dfm_table"]["entry"] is None and cw["dfm_table"]["construction"] is None
    assert "INCOMPLETE" in capsys.readouterr().err


def test_construction_without_a_table_entry_stays_incomplete(monkeypatch, capsys):
    """The fallback the issue allows: binding shipped, entries not yet sourced."""
    from kicad_tools.manufacturers.base import DfmThresholdTable

    profile = get_profile("jlcpcb")
    base = profile.dfm_thresholds
    monkeypatch.setattr(
        profile,
        "dfm_thresholds",
        DfmThresholdTable(
            version=base.version, entries=tuple(e for e in base.entries if not e.construction)
        ),
    )
    cw: dict = {}
    c = _checker(copper_oz=2.0)
    assert (
        _apply_dfm_table(
            c, "jlcpcb", 4, 2.0, _FINISHED_2_2_INNER_OZ, 2.0, cw, construction="JLC041622-3313"
        )
        is True
    )
    dfm = cw["dfm_table"]
    assert dfm["entry"] is None and dfm["construction"] == "JLC041622-3313"
    assert dfm["resolved_by"] == "weight"
    assert "no DFM threshold entry for construction JLC041622-3313" in dfm["reason"]
    assert "INCOMPLETE" in capsys.readouterr().err


def test_unsourced_number_is_named_on_stderr(capsys):
    cw: dict = {}
    c = _checker(copper_oz=2.0)
    _apply_dfm_table(
        c, "jlcpcb", 4, 2.0, _FINISHED_2_2_INNER_OZ, 2.0, cw, construction="JLC041622-3313"
    )
    err = capsys.readouterr().err
    assert "INCOMPLETE" not in err
    assert "no sourced number for annular_ring_via" in err


def test_dru_for_the_2_2_construction_carries_one_0_15_clearance():
    from kicad_tools.manufacturers.dru_generator import generate_dru

    p = get_profile("jlcpcb")
    dru = generate_dru(p.get_design_rules(4, 2.0, construction="JLC041622-3313"), "JLCPCB")
    assert '(rule "Clearance - JLCPCB"' in dru  # one rule: inner == outer for the 2/2 build
    assert "(constraint clearance (min 0.15mm))" in dru
    assert "Clearance (inner)" not in dru and "Clearance (outer)" not in dru
    # The weight-keyed 2 oz preset still splits: 0.15 outer / 0.1016 inner.
    weight_keyed = generate_dru(p.get_design_rules(4, 2.0), "JLCPCB")
    assert '(rule "Clearance (inner) - JLCPCB"' in weight_keyed and "0.1016mm" in weight_keyed


# Two different-net In1.Cu tracks whose edges are 0.1275 mm apart -- the J5
# pad-to-plane gap of Issue #10925.
_INNER_PAIR_0_1275 = """
  (net 1 "A") (net 2 "B")
  (segment (start 5 5) (end 15 5) (width 0.2) (layer "In1.Cu") (net 1))
  (segment (start 5 5.3275) (end 15 5.3275) (width 0.2) (layer "In1.Cu") (net 2))
"""


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="requires native KiCad DRC")
@pytest.mark.parametrize(
    ("construction", "authored", "expected_clearance"),
    [
        ("JLC041621-3313", None, None),
        ("JLC041621-3313", 0.15, 0.15),
        ("JLC041621-3313", 0.22, 0.22),
        ("JLC041622-3313", None, 0.15),
    ],
)
def test_inner_pair_with_exported_project(
    tmp_path, capsys, construction, authored, expected_clearance
):
    from kicad_tools.cli.check_cmd import main
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig
    from tests.test_preflight_stackup_copper import named_board

    path = named_board(tmp_path, construction, extra=_INNER_PAIR_0_1275)
    if authored is not None:
        netclass = {"name": "Default", "clearance": authored}
        path.with_suffix(".kicad_pro").write_text(
            json.dumps({"net_settings": {"classes": [netclass]}})
        )
    config = ManufacturingConfig(
        include_bom=False,
        include_pnp=False,
        include_gerbers=False,
        include_report=False,
        include_project_zip=False,
        silk_fix=False,
        preflight=PreflightConfig(skip_all=True),
    )
    for attempt in range(2):
        result = ManufacturingPackage(path, manufacturer="jlcpcb", config=config).export(
            tmp_path / f"out-{attempt}"
        )
        assert result.success, result.errors
        report = tmp_path / "native.json"
        subprocess.run(
            ["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(report), str(path)],
            check=True,
            capture_output=True,
            timeout=60,
        )
        violations = [
            v for v in json.loads(report.read_text())["violations"] if v["type"] == "clearance"
        ]
        if expected_clearance is None:
            assert not violations
        else:
            assert len(violations) == 1
            assert f"{expected_clearance:.4f} mm" in violations[0]["description"]
        if authored is None:
            capsys.readouterr()
            main(
                [
                    str(path),
                    "--mfr",
                    "jlcpcb",
                    "--only",
                    "clearance",
                    "--drc-only",
                    "--format",
                    "json",
                ]
            )
            output = capsys.readouterr().out
            checked = json.loads(output[output.index("{") :])
            assert checked["verdict"] == ("pass" if expected_clearance is None else "fail")

        # Check the exported project through the normal command as well. The
        # clearance-only path omits both the fab-view and netclass checks.
        capsys.readouterr()
        main([str(path), "--mfr", "jlcpcb", "--format", "json"])
        output = capsys.readouterr().out
        checked = json.loads(output[output.index("{") :])
        errors = [v for v in checked["violations"] if v["severity"] == "error"]
        assert not any(v["rule_id"] == "netclass_clearance" for v in errors)
        fab_gaps = [v for v in errors if v["rule_id"] == "physical_copper_gap"]
        if construction == "JLC041622-3313":
            assert [(v["layer"], v["required_value"]) for v in fab_gaps] == [("In1.Cu", 0.15)]
        else:
            assert not fab_gaps
            if authored is None:
                assert not errors


@pytest.mark.timeout(300)
def test_0_1275_mm_inner_pair_fails_on_the_2_2_construction(tmp_path, capsys):
    from kicad_tools.cli.check_cmd import main
    from tests.test_preflight_stackup_copper import named_board

    path = named_board(tmp_path, "JLC041622-3313", extra=_INNER_PAIR_0_1275)
    assert (
        main(
            [str(path), "--mfr", "jlcpcb", "--only", "clearance", "--drc-only", "--format", "json"]
        )
        != 0
    )
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    dfm = report["copper_weights"]["dfm_table"]
    assert (dfm["construction"], dfm["entry"]) == ("JLC041622-3313", "4layer_2oz_inner2oz")
    assert report["verdict"] != "incomplete"
    # Ampacity still reads the finished copper, not the nominal order weight.
    assert report["copper_weights"]["inner"]["oz"] == pytest.approx(_FINISHED_2_2_INNER_OZ)
    pair = [v for v in report["violations"] if v["rule_id"].startswith("clearance")]
    assert pair, "0.1275 mm between different nets on In1.Cu must fail the 0.15 mm inner floor"
    assert all(v["layer"] == "In1.Cu" for v in pair)
    assert all(v["actual_value"] == pytest.approx(0.1275) for v in pair)
    assert all(v["required_value"] == pytest.approx(0.15) for v in pair)


@pytest.mark.timeout(300)
def test_same_inner_pair_passes_on_a_1_0_5_board(tmp_path, capsys):
    from kicad_tools.cli.check_cmd import main
    from tests.test_preflight_stackup_copper import named_board

    path = named_board(tmp_path, "JLC04161H-3313", extra=_INNER_PAIR_0_1275)
    main([str(path), "--mfr", "jlcpcb", "--only", "clearance", "--drc-only", "--format", "json"])
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    dfm = report["copper_weights"]["dfm_table"]
    assert (dfm["construction"], dfm["entry"], dfm["resolved_by"]) == (
        "JLC04161H-3313",
        "4layer_1oz",
        "weight",
    )
    assert not [v for v in report["violations"] if v["rule_id"].startswith("clearance")]
    assert report["verdict"] == "pass"


@pytest.mark.timeout(300)
def test_70_61_copper_that_is_not_the_construction_stays_incomplete(tmp_path, capsys):
    from kicad_tools.cli.check_cmd import main
    from kicad_tools.schema.pcb import PCB
    from tests.test_preflight_stackup_copper import named_board

    path = named_board(tmp_path, "JLC041622-3313")
    pcb = PCB.load(path)
    for node in pcb._sexp.get("setup").get("stackup").find_children("layer"):
        if node.get_atoms()[0] == "dielectric 1":
            node.get("thickness").set_value(0, 0.2)  # same copper, another prepreg
    pcb.save(path)
    assert (
        main(
            [str(path), "--mfr", "jlcpcb", "--only", "clearance", "--drc-only", "--format", "json"]
        )
        != 0
    )
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    assert report["verdict"] == "incomplete"
    assert report["copper_weights"]["dfm_table"]["entry"] is None
    assert report["copper_weights"]["dfm_table"]["construction"] is None


@pytest.mark.timeout(300)
def test_recognised_copper_at_another_thickness_stays_incomplete(tmp_path, capsys):
    from kicad_tools.cli.check_cmd import main
    from tests.test_preflight_stackup_copper import named_board

    path = named_board(tmp_path, "JLC041622-3313", thickness=1.2)
    assert (
        main(
            [str(path), "--mfr", "jlcpcb", "--only", "clearance", "--drc-only", "--format", "json"]
        )
        != 0
    )
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    assert report["verdict"] == "incomplete"
    assert report["copper_weights"]["dfm_table"]["entry"] is None
    assert report["copper_weights"]["dfm_table"]["construction"] is None


@pytest.mark.parametrize("override", [False, True], ids=["profile-drill", "board-override"])
@pytest.mark.parametrize("mfr", ["jlcpcb", "jlc"])
@pytest.mark.parametrize(
    ("stackup", "entry_key"),
    [
        ((None, None), "4layer_1oz"),
        ((0.070, 0.0175), "4layer_2oz"),
        ((0.070, 0.035), None),
        ("JLC041622-3313", "4layer_2oz_inner2oz"),
    ],
    ids=["undeclared", "covered", "uncovered", "construction"],
)
def test_cli_and_rule_set_builder_bind_the_same_table_entry(
    tmp_path, capsys, monkeypatch, stackup, entry_key, mfr, override
):
    """Issue #12238: one table binding, so both checkers carry equal rules and gap bands."""
    from kicad_tools.cli import check_cmd
    from tests.test_preflight_stackup_copper import _pcb, named_board

    path = named_board(tmp_path, stackup) if isinstance(stackup, str) else _pcb(tmp_path, *stackup)
    if override:
        (tmp_path / "fabrication_overrides.json").write_text(
            json.dumps(
                {
                    "fabrication_overrides": {
                        "min_hole_to_hole_mm": {
                            "value": 0.45,
                            "manufacturer": "jlcpcb",
                            "source": "https://jlcpcb.com/capabilities/pcb-capabilities/",
                            "reason": "published pad-hole minimum",
                            "tracking_issue": "https://github.com/2AMLogic/kicad-tools/issues/5006",
                        }
                    }
                }
            )
        )
    seen = []
    run = check_cmd.run_selected_checks

    def capture(checker, *args, **kwargs):
        seen.append(checker)
        return run(checker, *args, **kwargs)

    monkeypatch.setattr(check_cmd, "run_selected_checks", capture)
    check_cmd.main(
        [str(path), "--mfr", mfr, "--only", "annular_ring", "--drc-only", "--format", "json"]
    )
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    assert report["copper_weights"]["dfm_table"]["entry"] == entry_key

    (cli,) = seen
    built = check_cmd.build_check_rule_set(path, manufacturer=mfr).checker
    assert built.design_rules == cli.design_rules
    assert built.fab_view_gap_policy == cli.fab_view_gap_policy
    policy = built.fab_view_gap_policy
    assert (policy.stackup_key if policy is not None else None) == entry_key
    if override:
        assert built.design_rules.min_hole_to_hole_mm == pytest.approx(0.45)


def test_rule_set_builder_still_rejects_an_unsupported_preset(tmp_path):
    """Only the CLI turns a missing heavy-copper preset into ``incomplete`` (#8836)."""
    from kicad_tools.cli.check_cmd import build_check_rule_set
    from kicad_tools.manufacturers.base import UnsupportedCopperWeightError
    from tests.test_preflight_stackup_copper import _pcb

    with pytest.raises(UnsupportedCopperWeightError):
        build_check_rule_set(_pcb(tmp_path, 0.105, 0.0175), manufacturer="jlcpcb")
