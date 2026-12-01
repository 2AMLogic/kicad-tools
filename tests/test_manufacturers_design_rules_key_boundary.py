"""Profile design-rule preset selection is independent of float representation.

``_base_design_rules`` builds its lookup key from the copper weight. Python's
``f"{oz:.0f}"`` rounds half to even, so two physically identical 1.5 oz builds
could select different presets depending on how the thickness float was
produced: ``0.0525 mm / 0.035`` is ``1.4999999999999998``, which formatted as
``1``, while an exact ``1.5`` formatted as ``2``. The key weight is now rounded
half-up with a ``1e-6`` tolerance (Issue #11138).
"""

from __future__ import annotations

import pytest

from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import (
    UnsupportedCopperWeightError,
    preset_copper_oz,
)

#: The two float representations of a 1.5 oz outer layer: 0.0525 mm divided by
#: 0.035 mm-per-oz lands one ulp below the half, 3 x 0.0175 mm lands on it.
ONE_AND_A_HALF_OZ_BELOW = 1.4999999999999998
ONE_AND_A_HALF_OZ_EXACT = 0.052500000000000005 / 0.035


@pytest.fixture
def jlcpcb():
    return get_profile("jlcpcb")


@pytest.fixture
def pcbway():
    return get_profile("pcbway")


@pytest.mark.parametrize(
    ("copper_oz", "expected"),
    [
        (0.5, 1),
        (1.0, 1),
        (ONE_AND_A_HALF_OZ_BELOW, 2),
        (1.5, 2),
        (ONE_AND_A_HALF_OZ_EXACT, 2),
        (2.0, 2),
        (2.4999999999999996, 3),
        (2.5, 3),
        (2.9999999999999996, 3),
        (3.0, 3),
    ],
    ids=[
        "half_oz",
        "1oz",
        "1.5oz_below_half",
        "1.5oz_exact",
        "1.5oz_from_thickness",
        "2oz",
        "2.5oz_below_half",
        "2.5oz_exact",
        "3oz_below_half",
        "3oz_exact",
    ],
)
def test_preset_copper_oz_rounds_half_up_with_tolerance(copper_oz, expected):
    assert preset_copper_oz(copper_oz) == expected


def test_half_oz_is_the_1oz_preset_not_a_missing_0oz_preset(jlcpcb):
    assert preset_copper_oz(0.5) == 1
    assert f"4layer_{preset_copper_oz(0.5)}oz" == "4layer_1oz"
    assert jlcpcb._base_design_rules(4, 0.5).outer_copper_oz == pytest.approx(1.0)


@pytest.mark.parametrize("copper_oz", [ONE_AND_A_HALF_OZ_BELOW, 1.5, ONE_AND_A_HALF_OZ_EXACT])
def test_both_sides_of_the_half_oz_boundary_select_the_2oz_preset(jlcpcb, copper_oz):
    """JLCPCB gives 4layer_1oz and 4layer_2oz different clearance floors."""
    for rules in (
        jlcpcb._base_design_rules(4, copper_oz),
        jlcpcb.get_design_rules(4, copper_oz, strict=True),
    ):
        assert rules.outer_copper_oz == pytest.approx(2.0)
        assert rules.min_clearance_mm == pytest.approx(0.15)
    assert jlcpcb.get_design_rules(4, copper_oz) == jlcpcb.get_design_rules(4, 1.5)


@pytest.mark.parametrize(
    ("below", "exact"),
    [
        (ONE_AND_A_HALF_OZ_BELOW, 1.5),
        (2.4999999999999996, 2.5),
        (2.9999999999999996, 3.0),
    ],
)
def test_each_half_boundary_pair_resolves_to_the_same_rules(jlcpcb, below, exact):
    assert jlcpcb.get_design_rules(4, below) == jlcpcb.get_design_rules(4, exact)


@pytest.mark.parametrize(
    ("below", "exact"),
    [(ONE_AND_A_HALF_OZ_BELOW, 1.5), (2.4999999999999996, 2.5), (2.9999999999999996, 3.0)],
)
def test_strict_refuses_both_sides_of_a_boundary_the_profile_lacks(pcbway, below, exact):
    """PCBWay has no 4layer_2oz entry, so neither 1.5 oz float may borrow 1 oz floors."""
    for copper_oz in (below, exact):
        with pytest.raises(UnsupportedCopperWeightError):
            pcbway.get_design_rules(4, copper_oz, strict=True)


@pytest.mark.parametrize(
    ("layers", "copper_oz", "expected_outer_oz", "expected_clearance_mm"),
    [
        (2, 1.0, 1.0, 0.127),
        (2, 2.0, 2.0, 0.16),
        (4, 1.0, 1.0, 0.1016),
        (4, 2.0, 2.0, 0.15),
        (4, 3.0, 1.0, 0.1016),
        (6, 1.0, 1.0, 0.0889),
    ],
)
def test_exact_integer_weights_keep_their_presets(
    jlcpcb, layers, copper_oz, expected_outer_oz, expected_clearance_mm
):
    rules = jlcpcb.get_design_rules(layers, copper_oz)
    assert rules.outer_copper_oz == pytest.approx(expected_outer_oz)
    assert rules.min_clearance_mm == pytest.approx(expected_clearance_mm)
