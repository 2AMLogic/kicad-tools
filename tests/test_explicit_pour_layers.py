"""Explicit pour layers shared by routing, plane-split checks and repair."""

from types import SimpleNamespace

import pytest

from kicad_tools.core.layers import explicit_pour_layers


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        (SimpleNamespace(layer="F.Cu", layers=[]), ["F.Cu"]),
        (
            SimpleNamespace(
                layer="In2.Cu",
                layers=["B.Cu", "*.Cu", "In2.Cu", "", "F&B.Cu", "F.Cu", "B.Cu"],
            ),
            ["In2.Cu", "B.Cu", "F.Cu"],
        ),
        (SimpleNamespace(layer="*.Cu", layers=["F&B.Cu"]), []),
        (SimpleNamespace(layer="", layers=["In1.Cu"]), ["In1.Cu"]),
        (SimpleNamespace(layer="B.Cu"), ["B.Cu"]),
        (SimpleNamespace(layer="VDD", layers=["Top", "VDD"]), ["VDD", "Top"]),
    ],
)
def test_explicit_pour_layers(zone, expected):
    assert explicit_pour_layers(zone) == expected
