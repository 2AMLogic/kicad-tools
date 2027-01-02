"""Word separators in the shared rail-name rules (issue #12154).

``kct pcb strip --layers`` used to keep power nets with a private prefix
regex.  It now asks ``is_power_rail_name`` / ``is_ground_rail_name``, so the
rails that regex kept by prefix -- ``GND-ISO``, ``VSS_A``, ``+3V3-A``,
``+5V/USB`` -- have to be rails to the shared rules too.
"""

from __future__ import annotations

import pytest

from kicad_tools.router.bundle_crossings import _is_signal_net
from kicad_tools.router.net_class import is_ground_rail_name, is_power_rail_name


@pytest.mark.parametrize(
    "name",
    [
        "+3V3-A",
        "+BATT-RAW",
        "5V-USB",
        "VDD-USB",
        "/PSU/+3V3-A",
        # A "/" inside a label: KiCad 6+ spelling, then the literal one.
        "+5V{slash}USB",
        "/PSU/+5V{slash}USB",
        "+5V/USB",
    ],
)
def test_separated_power_rail_names(name: str) -> None:
    assert is_power_rail_name(name)
    assert not is_ground_rail_name(name)
    assert not _is_signal_net(name)


@pytest.mark.parametrize(
    "name",
    ["GND-ISO", "/PSU/GND-ISO", "GND{slash}ISO", "VSS_A", "VSS-A", "VSS_1", "VSS_ADC"],
)
def test_separated_ground_rail_names(name: str) -> None:
    assert is_ground_rail_name(name)
    assert not is_power_rail_name(name)
    assert not _is_signal_net(name)


@pytest.mark.parametrize(
    "name",
    [
        # A derived-signal qualifier still wins behind a hyphen.
        "VDD-EN",
        "VBUS-DET",
        "3V3-EN",
        "VSS_SENSE",
        "VSS-SENSE",
        # A hyphen that is a polarity mark, not a separator.
        "USB_D-",
        "ISENSE_A-",
        "VIN-",
        "SDA-SCL",
    ],
)
def test_separated_signal_names_are_not_rails(name: str) -> None:
    assert not is_power_rail_name(name)
    assert not is_ground_rail_name(name)
    assert _is_signal_net(name)


@pytest.mark.parametrize("name", ["GND_SENSE", "GND-SENSE"])
def test_ground_sense_is_still_a_routable_signal(name: str) -> None:
    """``GND-SENSE`` reads like ``GND_SENSE``: a ground by name, routed as a signal."""
    assert is_ground_rail_name(name)
    assert _is_signal_net(name)


@pytest.mark.parametrize("name", ["-12V", "PWR_-12V"])
def test_a_sign_is_not_a_word_separator(name: str) -> None:
    assert is_power_rail_name(name)


def test_a_bare_sheet_path_is_still_a_sheet_path() -> None:
    """``A/B`` without a leading ``/`` stays net ``B`` on sheet ``A`` (#5815).

    Only a name that leads with ``+`` is read as one label, so a signal on a
    sheet that happens to be named like a rail does not become a rail.
    """
    assert is_power_rail_name("MCU/+5V")
    assert is_ground_rail_name("MCU/GND")
    for name in ("3V3/SDA", "VBUS/CC1", "GND/SDA", "VDD/NRST"):
        assert not is_power_rail_name(name)
        assert not is_ground_rail_name(name)
        assert _is_signal_net(name)
