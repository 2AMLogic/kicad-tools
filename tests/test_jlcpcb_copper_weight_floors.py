"""JLCPCB floors scale with outer copper weight (Issue #8836)."""

import dataclasses

import pytest

from kicad_tools.manufacturers import generate_dru, get_profile
from kicad_tools.manufacturers.base import UnsupportedCopperWeightError


@pytest.fixture
def profile():
    return get_profile("jlcpcb")


def test_two_oz_outer_clearance_floor_is_tighter_than_one_oz(profile):
    two = profile.get_design_rules(4, 2.0)
    one = profile.get_design_rules(4, 1.0)
    assert two.min_clearance_mm >= 0.15
    assert two.min_clearance_mm > 0.13  # a 0.13 mm different-net gap must fail
    assert one.min_clearance_mm < 0.13  # ... but passes at 1 oz
    assert two.min_inner_clearance_mm == pytest.approx(0.1016)


def test_emitted_dru_scopes_outer_and_inner_clearance(profile):
    dru = generate_dru(profile.get_design_rules(4, 2.0), manufacturer_name="JLCPCB")
    assert "(layer outer)" in dru and "(layer inner)" in dru
    assert "Clearance (outer)" in dru
    assert "(constraint clearance (min 0.15mm))" in dru


def test_one_oz_dru_keeps_single_unscoped_clearance(profile):
    dru = generate_dru(profile.get_design_rules(4, 1.0), manufacturer_name="JLCPCB")
    assert '(rule "Clearance - JLCPCB"' in dru
    assert "(layer outer)" not in dru


def test_unsupported_heavy_copper_raises_not_one_oz_fallback(profile):
    with pytest.raises(UnsupportedCopperWeightError, match="3 oz"):
        profile.get_design_rules(4, 3.0, strict=True)


def test_two_layer_two_oz_clearance(profile):
    assert profile.get_design_rules(2, 2.0).min_clearance_mm >= 0.15


def test_non_strict_lookup_keeps_legacy_fallback(profile):
    assert profile.get_design_rules(4, 3.0).min_clearance_mm == pytest.approx(0.1016)


def test_four_layer_two_oz_outer_boundary_matches_fab_8865(profile):
    """JLCPCB publishes 0.15 mm multilayer 2 oz: 0.150 passes, 0.148 fails."""
    rules = profile.get_design_rules(4, 2.0)
    assert rules.min_clearance_mm == pytest.approx(0.15)
    assert rules.min_clearance_mm - 1e-9 <= 0.150
    assert rules.min_clearance_mm > 0.148
    assert rules.min_inner_clearance_mm == pytest.approx(0.1016)


@pytest.mark.parametrize(
    ("layers", "copper_oz", "expected"),
    [
        (4, 2.0, "4layer_2oz"),
        (4, 3.0, "4layer_1oz"),
        (6, 1.0, "6layer_1oz"),
        (8, 1.0, "2layer_1oz"),
    ],
    ids=["exact", "one_oz_of_same_layer_count", "six_layer_exact", "two_layer_when_absent"],
)
def test_design_rules_key_names_the_entry_get_design_rules_selects(
    profile, layers, copper_oz, expected
):
    """The key identifies the fallback preset; its weight alone cannot (Issue #11117)."""
    assert profile.design_rules_key(layers, copper_oz) == expected
    assert profile.design_rules[expected] is profile._base_design_rules(layers, copper_oz)


def test_strict_design_rules_key_refuses_a_heavier_weight_without_an_entry(profile):
    with pytest.raises(UnsupportedCopperWeightError, match="3 oz"):
        profile.design_rules_key(4, 3.0, strict=True)


def test_design_rules_key_names_the_first_entry_when_no_two_layer_preset_exists(profile):
    rules = profile.design_rules
    only = dataclasses.replace(profile, design_rules={"6layer_1oz": rules["6layer_1oz"]})
    assert only.design_rules_key(8, 1.0) == "6layer_1oz"
    assert only._base_design_rules(8, 1.0) is rules["6layer_1oz"]
