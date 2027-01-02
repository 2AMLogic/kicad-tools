"""Issue #12155: copper on a ``mixed`` or ``jumper`` layer is copper.

KiCad's Board Setup offers four types for a copper layer: signal, power, mixed
and jumper.  Six readers listed only the first two, so ``kct check`` skipped
copper on a ``mixed`` or ``jumper`` layer -- passing a board with a short --
while ``kct export`` still shipped that layer.  The four types now live in one
constant, :data:`kicad_tools.core.layers.COPPER_LAYER_TYPES`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.core.layers import (
    COPPER_LAYER_TYPES,
    get_copper_layers,
    is_declared_copper_layer,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string

ALL_TYPES = ("signal", "power", "mixed", "jumper")


def _layers(table: str):
    return parse_string(f"(kicad_pcb (version 20240108) (layers {table}))")


def test_the_one_type_list_is_the_four_kicad_offers():
    assert COPPER_LAYER_TYPES == ALL_TYPES
    assert all(is_declared_copper_layer("In1.Cu", kind) for kind in ALL_TYPES)
    assert not is_declared_copper_layer("In1.Cu", "user")


class TestGetCopperLayers:
    """The ordered reader ``kct stitch`` and ``kct fix-vias`` share."""

    def test_every_copper_type_counts_and_user_layers_do_not(self):
        board = _layers(
            '(0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" mixed) (3 "In3.Cu" jumper)'
            ' (31 "B.Cu" signal) (36 "B.SilkS" user) (44 "Edge.Cuts" user)'
        )
        assert get_copper_layers(board) == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "B.Cu"]

    def test_display_name_is_not_read_as_the_type(self):
        """``(1 "In1.Cu" power "mixed")`` is a power layer the user labelled "mixed"."""
        named = _layers(
            '(0 "F.Cu" signal "Top") (1 "In1.Cu" power "mixed")'
            ' (2 "In2.Cu" signal "jumper") (31 "B.Cu" signal "Bottom")'
        )
        assert get_copper_layers(named) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
        # A display name that spells a copper type cannot promote a user layer.
        graphic = _layers('(0 "F.Cu" signal) (31 "B.Cu" signal) (50 "User.1" user "signal")')
        assert get_copper_layers(graphic) == ["F.Cu", "B.Cu"]

    @pytest.mark.parametrize(
        "table",
        [
            # KiCad 9 numbering: B.Cu is layer 2 and sits last in the stack.
            '(0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" mixed) (6 "In2.Cu" jumper)',
            '(31 "B.Cu" signal) (2 "In2.Cu" jumper) (1 "In1.Cu" mixed) (0 "F.Cu" signal)',
        ],
    )
    def test_order_is_the_stackup_not_the_declaration(self, table):
        assert get_copper_layers(_layers(table)) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

    def test_legacy_names_are_kept_in_stack_order(self):
        """Boards from before KiCad 6 name copper freely (#7708)."""
        legacy = _layers("(0 Top signal) (1 VDD power) (2 DigitalGND mixed) (31 Bottom signal)")
        assert get_copper_layers(legacy) == ["Top", "VDD", "DigitalGND", "Bottom"]
        # Only the inner layers renamed: they still sit between F.Cu and B.Cu.
        renamed_inner = _layers("(31 B.Cu signal) (2 PWR power) (1 GND power) (0 F.Cu signal)")
        assert get_copper_layers(renamed_inner) == ["F.Cu", "GND", "PWR", "B.Cu"]

    @pytest.mark.parametrize(
        "board",
        [
            "(kicad_pcb (version 20240108))",
            '(kicad_pcb (version 20240108) (layers (44 "Edge.Cuts" user)))',
        ],
    )
    def test_no_declared_copper_falls_back_to_two_layers(self, board):
        assert get_copper_layers(parse_string(board)) == ["F.Cu", "B.Cu"]

    def test_stitch_and_build_read_through_the_same_function(self):
        """``build_cmd`` imports the reader from ``stitch_cmd``; it must stay there."""
        from kicad_tools.cli import stitch_cmd

        assert stitch_cmd.get_copper_layers is get_copper_layers


class TestPcbCopperLayers:
    """``PCB.copper_layers`` feeds most ``kct check`` rules and the layer count."""

    def _load(self, tmp_path: Path, table: str) -> PCB:
        path = tmp_path / "board.kicad_pcb"
        path.write_text(f"(kicad_pcb (version 20240108) (layers {table}))")
        return PCB.load(path)

    def test_all_four_types_are_copper(self, tmp_path):
        pcb = self._load(
            tmp_path,
            '(0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" mixed) (31 "B.Cu" jumper)'
            ' (44 "Edge.Cuts" user)',
        )
        assert [(layer.name, layer.type) for layer in pcb.copper_layers] == [
            ("F.Cu", "signal"),
            ("In1.Cu", "power"),
            ("In2.Cu", "mixed"),
            ("B.Cu", "jumper"),
        ]

    def test_legacy_top_and_bottom_are_still_counted(self, tmp_path):
        """Selected by type alone: requiring a standard name would drop these (#7708)."""
        pcb = self._load(
            tmp_path,
            "(0 Top signal) (1 VDD mixed) (2 DigitalGND jumper) (31 Bottom signal)"
            " (44 Edge.Cuts user)",
        )
        assert [layer.name for layer in pcb.copper_layers] == [
            "Top",
            "VDD",
            "DigitalGND",
            "Bottom",
        ]


def _crossing_tracks_board(tmp_path: Path, inner_type: str) -> Path:
    """A 4-layer board whose nets A and B cross on ``In1.Cu`` (the issue's repro)."""
    base = tmp_path / "base.kicad_pcb"
    PCB.create(width=40, height=30, layers=4).save(base)
    text = base.read_text().rstrip()[:-1] + '(net 1 "A") (net 2 "B")'
    for ref, x, y, net in [
        ("J1", 138, 105, '1 "A"'),
        ("J2", 158, 105, '1 "A"'),
        ("J3", 148, 96, '2 "B"'),
        ("J4", 148, 114, '2 "B"'),
    ]:
        text += f"""(footprint "t:P" (layer "F.Cu") (at {x} {y})
          (property "Reference" "{ref}" (at 0 -2) (layer "F.Fab"))
          (pad "1" thru_hole circle (at 0 0) (size 1.8 1.8) (drill 1)
            (layers "*.Cu" "*.Mask") (net {net})))"""
    text += """(segment (start 138 105) (end 158 105) (width 0.25) (layer "In1.Cu") (net 1))
        (segment (start 148 96) (end 148 114) (width 0.25) (layer "In1.Cu") (net 2)))"""
    assert text.count('"In1.Cu" signal') == 1
    # Same file name for every type, so reports differ only where the board does.
    board = tmp_path / inner_type / "board.kicad_pcb"
    board.parent.mkdir()
    board.write_text(text.replace('"In1.Cu" signal', f'"In1.Cu" {inner_type}'))
    return board


def _check(board: Path, capsys, *extra: str) -> tuple[int, dict]:
    from kicad_tools.cli.check_cmd import main

    capsys.readouterr()
    code = main([str(board), "--mfr", "jlcpcb", "--format", "json", *extra])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("inner_type", ["power", "mixed", "jumper"])
def test_check_finds_the_same_short_on_every_copper_layer_type(tmp_path, capsys, inner_type):
    """Crossing tracks on a ``mixed`` inner layer get the findings a ``signal`` layer gets."""
    _, signal = _check(_crossing_tracks_board(tmp_path, "signal"), capsys)
    code, report = _check(_crossing_tracks_board(tmp_path, inner_type), capsys)

    shorts = [v for v in report["violations"] if v["rule_id"] == "clearance_segment_segment"]
    assert [(v["layer"], v["nets"], v["severity"]) for v in shorts] == [
        ("In1.Cu", ["A", "B"], "error")
    ]
    assert report["layers"] == 4
    assert code == 2

    assert report["violations"] == signal["violations"]
    assert report["summary"] == signal["summary"]
    assert report["coverage"] == signal["coverage"]


@pytest.mark.parametrize("inner_type", ALL_TYPES)
def test_clearance_only_check_fails_a_short_on_every_copper_layer_type(
    tmp_path, capsys, inner_type
):
    """The false pass: ``--only clearance --drc-only`` exited 0 on mixed and jumper."""
    code, report = _check(
        _crossing_tracks_board(tmp_path, inner_type),
        capsys,
        "--only",
        "clearance",
        "--drc-only",
        "--allow-incomplete",
    )

    assert code == 2
    assert report["summary"]["errors"] == 1
    (short,) = [v for v in report["violations"] if v["severity"] == "error"]
    assert (short["rule_id"], short["layer"]) == ("clearance_segment_segment", "In1.Cu")


def test_recovery_strategies_see_a_mixed_inner_layer(tmp_path):
    """``StrategyGenerator`` offers a layer change only across layers it counts."""
    from kicad_tools.recovery import StrategyGenerator

    path = tmp_path / "board.kicad_pcb"
    path.write_text(
        '(kicad_pcb (version 20240108) (layers (0 "F.Cu" signal) (1 "In1.Cu" mixed)'
        ' (2 "In2.Cu" jumper) (31 "B.Cu" power) (44 "Edge.Cuts" user)))'
    )

    assert StrategyGenerator()._get_copper_layers(PCB.load(path)) == [
        "F.Cu",
        "In1.Cu",
        "In2.Cu",
        "B.Cu",
    ]
