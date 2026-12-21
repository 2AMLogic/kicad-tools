"""Schematics for ``fix-erc`` tests, with pin ends at known sheet positions.

Every element helper returns the text of one top-level schematic element and
takes ``n``, a per-schematic serial that keys the element's UUIDs.
:func:`schematic` wraps a sequence of elements in a root sheet that both the
``Schematic`` model and ``kicad-cli`` read.

Where a placed element's pins end:

============  ==============================================================
Helper        Pin ends, for the element placed at ``(x, y)``
============  ==============================================================
``ground``    ``(x, y)``, one power-input pin
``plus5v``    ``(x, y)``, one power-input pin
``pwr_flag``  ``(x, y)``, one power-output pin
``resistor``  ``(x, y - 3.81)`` and ``(x, y + 3.81)``, two passive pins
``regulator`` ``(x, y - 5.08)`` power input and ``(x, y + 5.08)`` power output
============  ==============================================================
"""

from __future__ import annotations

from pathlib import Path

ROOT_UUID = "00000000-0000-4000-8000-000000000000"

_LIB_SYMBOLS = """\
\t(symbol "power:GND"
\t\t(power)
\t\t(pin_names (offset 0) hide)
\t\t(symbol "GND_1_1"
\t\t\t(pin power_in line (at 0 0 270)
\t\t\t\t(length 0)
\t\t\t\t(name "GND")
\t\t\t\t(number "1")
\t\t\t)
\t\t)
\t)
\t(symbol "power:+5V"
\t\t(power)
\t\t(pin_names (offset 0) hide)
\t\t(symbol "+5V_1_1"
\t\t\t(pin power_in line (at 0 0 90)
\t\t\t\t(length 0)
\t\t\t\t(name "+5V")
\t\t\t\t(number "1")
\t\t\t)
\t\t)
\t)
\t(symbol "power:PWR_FLAG"
\t\t(power)
\t\t(pin_names (offset 0) hide)
\t\t(symbol "PWR_FLAG_0_0"
\t\t\t(pin power_out line (at 0 0 270)
\t\t\t\t(length 0)
\t\t\t\t(name "pwr")
\t\t\t\t(number "1")
\t\t\t)
\t\t)
\t)
\t(symbol "test:Resistor"
\t\t(pin_numbers hide)
\t\t(pin_names (offset 0) hide)
\t\t(symbol "Resistor_1_1"
\t\t\t(pin passive line (at 0 3.81 270)
\t\t\t\t(length 1.27)
\t\t\t\t(name "~")
\t\t\t\t(number "1")
\t\t\t)
\t\t\t(pin passive line (at 0 -3.81 90)
\t\t\t\t(length 1.27)
\t\t\t\t(name "~")
\t\t\t\t(number "2")
\t\t\t)
\t\t)
\t)
\t(symbol "test:Regulator"
\t\t(pin_names (offset 1.016) hide)
\t\t(symbol "Regulator_1_1"
\t\t\t(pin power_in line (at 0 5.08 270)
\t\t\t\t(length 2.54)
\t\t\t\t(name "VIN")
\t\t\t\t(number "1")
\t\t\t)
\t\t\t(pin power_out line (at 0 -5.08 90)
\t\t\t\t(length 2.54)
\t\t\t\t(name "VOUT")
\t\t\t\t(number "2")
\t\t\t)
\t\t)
\t)
"""


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def _placed(
    n: int, lib_id: str, x: float, y: float, ref: str, value: str, pins: int, rotation: float
) -> str:
    at = f"{float(x)} {float(y)} {float(rotation):g}"
    pin_uuids = "".join(
        f'\t\t(pin "{number}"\n\t\t\t(uuid "{_uuid(1000 + 10 * n + number)}")\n\t\t)\n'
        for number in range(1, pins + 1)
    )
    return (
        "\t(symbol\n"
        f'\t\t(lib_id "{lib_id}")\n'
        f"\t\t(at {at})\n"
        "\t\t(unit 1)\n"
        f'\t\t(uuid "{_uuid(n)}")\n'
        f'\t\t(property "Reference" "{ref}"\n'
        f"\t\t\t(at {at})\n"
        "\t\t\t(effects\n"
        "\t\t\t\t(font\n"
        "\t\t\t\t\t(size 1.27 1.27)\n"
        "\t\t\t\t)\n"
        "\t\t\t\t(hide yes)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        f'\t\t(property "Value" "{value}"\n'
        f"\t\t\t(at {at})\n"
        "\t\t\t(effects\n"
        "\t\t\t\t(font\n"
        "\t\t\t\t\t(size 1.27 1.27)\n"
        "\t\t\t\t)\n"
        "\t\t\t)\n"
        "\t\t)\n" + pin_uuids + "\t\t(instances\n"
        '\t\t\t(project "test"\n'
        f'\t\t\t\t(path "/{ROOT_UUID}"\n'
        f'\t\t\t\t\t(reference "{ref}")\n'
        "\t\t\t\t\t(unit 1)\n"
        "\t\t\t\t)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )


def ground(n: int, x: float, y: float) -> str:
    """A ``power:GND`` whose power-input pin ends at ``(x, y)``."""
    return _placed(n, "power:GND", x, y, f"#PWR{n:02d}", "GND", pins=1, rotation=0)


def plus5v(n: int, x: float, y: float) -> str:
    """A ``power:+5V`` whose power-input pin ends at ``(x, y)``."""
    return _placed(n, "power:+5V", x, y, f"#PWR{n:02d}", "+5V", pins=1, rotation=0)


def pwr_flag(n: int, x: float, y: float) -> str:
    """A ``power:PWR_FLAG`` whose power-output pin ends at ``(x, y)``."""
    return _placed(n, "power:PWR_FLAG", x, y, f"#FLG{n:02d}", "PWR_FLAG", pins=1, rotation=0)


def resistor(n: int, x: float, y: float) -> str:
    """A ``test:Resistor`` with passive pin ends at ``(x, y -+ 3.81)``."""
    return _placed(n, "test:Resistor", x, y, f"R{n}", "R", pins=2, rotation=0)


def regulator(n: int, x: float, y: float, rotation: float = 0) -> str:
    """A ``test:Regulator``; at rotation 0 its VIN pin ends at ``(x, y - 5.08)``."""
    return _placed(n, "test:Regulator", x, y, f"U{n}", "Regulator", pins=2, rotation=rotation)


def wire(n: int, start: tuple[float, float], end: tuple[float, float]) -> str:
    """A wire from ``start`` to ``end``."""
    return (
        "\t(wire\n"
        "\t\t(pts\n"
        f"\t\t\t(xy {float(start[0]):g} {float(start[1]):g})"
        f" (xy {float(end[0]):g} {float(end[1]):g})\n"
        "\t\t)\n"
        "\t\t(stroke\n"
        "\t\t\t(width 0)\n"
        "\t\t\t(type default)\n"
        "\t\t)\n"
        f'\t\t(uuid "{_uuid(n)}")\n'
        "\t)\n"
    )


def schematic(*elements: str) -> str:
    """A root sheet holding ``elements``."""
    return (
        "(kicad_sch\n"
        "\t(version 20231120)\n"
        '\t(generator "kicadtools_test")\n'
        f'\t(uuid "{ROOT_UUID}")\n'
        '\t(paper "A4")\n'
        "\t(lib_symbols\n"
        + _LIB_SYMBOLS
        + "\t)\n"
        + "".join(elements)
        + ('\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n)\n')
    )


def write_schematic(directory: Path, *elements: str) -> Path:
    """Write :func:`schematic` text to ``directory/board.kicad_sch``."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "board.kicad_sch"
    path.write_text(schematic(*elements))
    return path
