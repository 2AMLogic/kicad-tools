"""Tests for ``kct constraints check --constraints FILE``."""

import json
from pathlib import Path

import pytest

from kicad_tools.cli import main

BOARD = Path(__file__).parent / "fixtures" / "board06_j1_usb2.kicad_pcb"

# U1 and U2 are 50 mm apart; R1 sits between them.
SPREAD_BOARD = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (footprint "Test:U" (layer "F.Cu") (at 10 10) (property "Reference" "U1"))
  (footprint "Test:U" (layer "F.Cu") (at 60 10) (property "Reference" "U2"))
  (footprint "Test:R" (layer "F.Cu") (at 35 10) (property "Reference" "R1"))
)
"""


def _check(pcb: Path, constraints: Path, fmt: str) -> int:
    return main(
        ["constraints", "check", str(pcb), "--constraints", str(constraints), "--format", fmt]
    )


def test_unknown_constraint_type_fails(tmp_path, capsys):
    """A misspelled type is an error, not 'No constraint conflicts'."""
    constraints = tmp_path / "bad.yaml"
    constraints.write_text(
        """groups:
  - name: leds
    members: ["D1", "R1"]
    constraints:
      - type: max-distance
        anchor: U1
        radius_mm: 3
      - type: max_distance
"""
    )

    assert _check(BOARD, constraints, "summary") == 1

    captured = capsys.readouterr()
    assert "Unknown constraint type 'max-distance', must be one of:" in captured.err
    assert "PASSED" not in captured.out


@pytest.mark.parametrize(
    ("params", "missing"),
    [("radius_mm: 3", "anchor"), ("anchor: U1", "radius_mm")],
)
def test_max_distance_missing_parameter_fails(tmp_path, capsys, params, missing):
    """Missing max_distance parameters are reported, not filled with defaults."""
    constraints = tmp_path / "incomplete.yaml"
    constraints.write_text(
        f"""groups:
  - name: leds
    members: ["R1"]
    constraints:
      - type: max_distance
        {params}
"""
    )

    assert _check(BOARD, constraints, "summary") == 1
    assert f"max_distance constraint requires '{missing}' parameter" in capsys.readouterr().err


def test_valid_max_distance_conflict_is_reported(tmp_path, capsys):
    """R1 cannot be within 5 mm of both U1 and U2, which are 50 mm apart."""
    pcb = tmp_path / "spread.kicad_pcb"
    pcb.write_text(SPREAD_BOARD)
    constraints = tmp_path / "valid.yaml"
    constraints.write_text(
        """groups:
  - name: near_u1
    members: ["R1"]
    constraints:
      - type: max_distance
        anchor: U1
        radius_mm: 5
  - name: near_u2
    members: ["R1"]
    constraints:
      - type: max_distance
        anchor: U2
        radius_mm: 5
"""
    )

    assert _check(pcb, constraints, "json") == 1

    conflicts = json.loads(capsys.readouterr().out)["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["conflict_type"] == "impossible"
    assert conflicts[0]["description"] == (
        "Component 'R1' cannot satisfy both groups: must be within 5mm of 'U1' (near_u1) "
        "and within 5mm of 'U2' (near_u2), but anchors are 50.0mm apart"
    )


@pytest.mark.parametrize("content", ["", "# no groups yet\n", "{}", "groups: []"])
def test_empty_constraints_file_passes(tmp_path, capsys, content):
    """An empty file means no constraints, as in ``kct placement optimize``."""
    constraints = tmp_path / "empty.yaml"
    constraints.write_text(content)

    assert _check(BOARD, constraints, "summary") == 0
    assert "No constraint conflicts" in capsys.readouterr().out


@pytest.mark.parametrize("content", ["false", "0", "[]", '""', "- name: leds", "leds"])
def test_non_mapping_root_fails(tmp_path, capsys, content):
    """A falsy scalar or list is a malformed file, not an empty one."""
    constraints = tmp_path / "bad.yaml"
    constraints.write_text(content)

    assert _check(BOARD, constraints, "json") == 1

    captured = capsys.readouterr()
    assert "Constraint file must contain a mapping with a 'groups' list" in captured.err
    assert captured.out == ""
