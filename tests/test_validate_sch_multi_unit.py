"""``kct sch validate`` resolves only the pins of each placed unit (Issue #12226)."""

from __future__ import annotations

import json

import pytest

from kicad_tools.cli.sch_validate import main

# Every unit puts its own pin at the symbol origin, so looking up the wrong
# unit yields a different pin number at the same point.
_UNIT_PINS = """
  (symbol "P_1_1" (pin passive line (at 0 0 0) (length 0) (name "A") (number "1")))
  (symbol "P_2_1" (pin passive line (at 0 0 0) (length 0) (name "B") (number "2")))"""
_SHARED_PIN = """
  (symbol "P_0_1" (pin passive line (at 0 10.16 0) (length 0) (name "S") (number "3")))"""


def _findings(tmp_path, capsys, lib_pins: str, items: str) -> list[tuple[str, list[str]]]:
    """Validate a sheet holding U1's two units; return (category, items) per finding."""
    path = tmp_path / "unit.kicad_sch"
    path.write_text(f"""(kicad_sch (version 20250114) (generator "test")
 (uuid "root") (paper "A4")
 (lib_symbols (symbol "Test:P"{lib_pins}))
 (symbol (lib_id "Test:P") (at 7.62 0 0) (unit 2) (uuid "s1") (property "Reference" "U1"))
 (symbol (lib_id "Test:P") (at 25.4 0 0) (unit 1) (uuid "s2") (property "Reference" "U1"))
 {items})""")
    with pytest.raises(SystemExit):
        main([str(path), "--format", "json"])
    issues = json.loads(capsys.readouterr().out)["issues"]
    return [
        (issue["category"], issue["items"])
        for issue in issues
        if issue["category"] in ("orphan_label", "wire_stub")
    ]


def test_placed_unit_owns_the_reported_pin(tmp_path, capsys):
    """The stub targets unit 2's pin and the label's lone unit 1 pin is an orphan."""
    items = """(label "UART_TX" (at 25.4 0 0) (uuid "l1"))
 (wire (pts (xy -5.08 0) (xy 5.08 0)) (uuid "w1"))"""

    findings = _findings(tmp_path, capsys, _UNIT_PINS, items)

    assert sorted(findings) == [("orphan_label", ["UART_TX", "U1.1"]), ("wire_stub", ["U1.2"])]


def test_shared_unit_zero_pin_belongs_to_every_placed_unit(tmp_path, capsys):
    """Unit zero's pin 3 is found on both placements, at y = -10.16."""
    items = """(label "UART_TX" (at 25.4 -10.16 0) (uuid "l1"))
 (wire (pts (xy -5.08 -10.16) (xy 5.08 -10.16)) (uuid "w1"))"""

    findings = _findings(tmp_path, capsys, _SHARED_PIN + _UNIT_PINS, items)

    assert sorted(findings) == [("orphan_label", ["UART_TX", "U1.3"]), ("wire_stub", ["U1.3"])]
