"""``kct route-auto`` writes copper at the project's minimum sizes (Issue #12172).

KiCad keeps a board's minimum track width, via diameter and hole size in the
``.kicad_pro``, not in the ``.kicad_pcb``.  ``route-auto`` derived its sizes
from a text scan of the board file, which for every KiCad 6+ board returned
built-in constants: 0.2 mm tracks and 0.6/0.3 mm vias, whatever the project
required.  On the board below the project asks for 0.3 mm tracks and 0.8/0.4 mm
vias; ``route-auto`` exited 0 and KiCad 10.0.8 then reported 7 ``track_width``,
2 ``via_diameter`` and 2 ``drill_out_of_range`` errors.

Three things had to change, and each has a case here:

1. the parser reads the board's own legacy ``(net_class …)`` blocks through
   :attr:`PCB.net_classes`, including the unquoted KiCad 5 class name the old
   scan missed;
2. ``route-auto`` raises track width, via diameter and drill to the project's
   minimums, and its dry run reports the same values;
3. the router's name-inferred net classes no longer undercut those sizes: each
   carried its own 0.6 mm via and 0.2 mm width, and the class wins over the
   rules.  This is also what makes ``kct route --via-diameter`` take effect
   above 0.6 mm.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.router.cache import CacheKey
from kicad_tools.router.clearance_resolver import (
    ProjectSizeMinimums,
    read_project_size_minimums,
)
from kicad_tools.router.io import PCBDesignRules, load_pcb_for_routing, parse_pcb_design_rules
from kicad_tools.router.route_auto import board_size_rules, route_net_auto
from kicad_tools.router.rules import DesignRules, NetClassRouting, raise_library_net_classes
from kicad_tools.schema.pcb import PCB

#: The project of the issue's reproduction: every size above the built-in
#: 0.2 mm track and 0.6/0.3 mm via.
PROJECT_RULES = {
    "min_clearance": 0.2,
    "min_track_width": 0.3,
    "min_via_diameter": 0.8,
    "min_through_hole_diameter": 0.4,
}

#: SIG_B as a full-height F.Cu wall between SIG_A's two pads: SIG_A can only
#: cross on B.Cu, so the route needs two vias.
_WALL = """\t(footprint "t:W" (layer "F.Cu") (at 112.5 110)
\t\t(property "Reference" "J1" (at 0 -2 0) (layer "F.Fab"))
\t\t(pad "1" smd rect (at 0 0) (size 1 18.6) (layers "F.Cu") (net 2 "SIG_B")))
"""


def _board(tmp_path: Path, *, wall: bool = True, rules: dict | None = None) -> Path:
    """The issue's board, with the project's ``design_settings.rules`` if given."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(
        f"""(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "9.0")
\t(general (thickness 1.6)) (paper "A4")
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
\t(setup (pad_to_mask_clearance 0))
\t(net 0 "") (net 1 "SIG_A") (net 2 "SIG_B")
\t(footprint "t:A" (layer "F.Cu") (at 105 110)
\t\t(property "Reference" "R1" (at 0 -2 0) (layer "F.Fab"))
\t\t(pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 1 "SIG_A")))
\t(footprint "t:B" (layer "F.Cu") (at 120 110)
\t\t(property "Reference" "R2" (at 0 -2 0) (layer "F.Fab"))
\t\t(pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 1 "SIG_A")))
{_WALL if wall else ""}\t(gr_rect (start 100 100) (end 130 120) (stroke (width 0.05) (type default)) (fill no) (layer "Edge.Cuts"))
)
"""
    )
    if rules is not None:
        project = {"board": {"design_settings": {"rules": rules}}, "meta": {"version": 3}}
        pcb.with_suffix(".kicad_pro").write_text(json.dumps(project))
    return pcb


def _route(pcb: Path, **kwargs) -> tuple[dict, set[float], set[tuple[float, float]]]:
    """Route SIG_A; return the result, the written track widths and via sizes."""
    out = pcb.with_name("out.kicad_pcb")
    result = route_net_auto(str(pcb), "SIG_A", output_path=str(out), **kwargs)
    assert result["success"], result
    written = PCB.load(str(out))
    assert written.segments, "the fixture must write copper for the sizes to mean anything"
    return (
        result,
        {seg.width for seg in written.segments},
        {(via.size, via.drill) for via in written.vias},
    )


# --- the written copper ------------------------------------------------------


@pytest.mark.requires_router_cpp
def test_default_strategy_writes_the_project_minimums(tmp_path):
    """The reproduction: the wall forces the board-grid strategy and two vias."""
    result, widths, vias = _route(_board(tmp_path, rules=PROJECT_RULES))

    assert result["strategy_used"] == "HIERARCHICAL_DIFF_PAIR"
    assert widths == {0.3}  # was {0.2}: 7 KiCad track_width errors
    assert vias == {(0.8, 0.4)}  # was {(0.6, 0.3)}: via_diameter + drill_out_of_range


def test_global_strategy_writes_the_project_minimum_width(tmp_path):
    """Without the wall the coarse ``global`` corridor connects the pads.

    It materialises its segments at the net's class width, a different code
    path from the board-grid router above.
    """
    result, widths, vias = _route(_board(tmp_path, wall=False, rules=PROJECT_RULES))

    assert result["strategy_used"] == "GLOBAL_WITH_REPAIR"
    assert widths == {0.3}
    assert vias == set()


@pytest.mark.requires_router_cpp
def test_a_board_whose_project_declares_nothing_keeps_its_sizes(tmp_path):
    """Sizes only go up: no project minimum, no change to the written copper."""
    _, widths, vias = _route(_board(tmp_path))

    assert widths == {0.2}
    assert vias == {(0.6, 0.3)}


@pytest.mark.requires_router_cpp
def test_project_minimums_below_the_defaults_change_nothing(tmp_path):
    """KiCad's stock project (0.2 / 0.5 / 0.3) is at or below the built-ins."""
    stock = {"min_track_width": 0.2, "min_via_diameter": 0.5, "min_through_hole_diameter": 0.3}
    _, widths, vias = _route(_board(tmp_path, rules=stock))

    assert widths == {0.2}
    assert vias == {(0.6, 0.3)}


@pytest.mark.requires_router_cpp
def test_explicit_via_flags_are_written(tmp_path):
    """``--via-diameter 0.8`` was ignored: the inferred class's 0.6 mm won."""
    _, _, vias = _route(_board(tmp_path), via_diameter=0.8, via_drill=0.4)

    assert vias == {(0.8, 0.4)}  # was {(0.6, 0.4)}


@pytest.mark.requires_router_cpp
def test_explicit_via_below_the_project_minimum_wins_and_warns(tmp_path):
    """An explicit flag still wins, as ``--clearance`` does, but not silently."""
    result, _, vias = _route(_board(tmp_path, rules=PROJECT_RULES), via_diameter=0.7)

    assert vias == {(0.7, 0.4)}  # the drill flag was not given: project minimum
    warnings = [w for w in result["warnings"] if "min_via_diameter" in w]
    assert len(warnings) == 1
    assert "--via-diameter 0.7mm" in warnings[0] and "0.8mm" in warnings[0]
    assert not any("min_through_hole_diameter" in w for w in result["warnings"])


# --- the project reader ------------------------------------------------------


def test_project_size_minimums_are_read_from_the_kicad_pro(tmp_path):
    assert read_project_size_minimums(_board(tmp_path, rules=PROJECT_RULES)) == ProjectSizeMinimums(
        track_width=0.3, via_diameter=0.8, via_drill=0.4
    )


@pytest.mark.parametrize(
    "project_text",
    [
        None,  # no project beside the board
        "{not json",
        "[]",
        '{"board": {"design_settings": {"rules": {}}}}',
        # 0 is KiCad's "no minimum"; a netclass width is a default, not a limit.
        json.dumps(
            {
                "board": {"design_settings": {"rules": {"min_track_width": 0.0}}},
                "net_settings": {"classes": [{"name": "Default", "track_width": 0.5}]},
            }
        ),
    ],
)
def test_a_project_that_declares_no_minimum_reads_as_none(tmp_path, project_text):
    pcb = _board(tmp_path)
    if project_text is not None:
        pcb.with_suffix(".kicad_pro").write_text(project_text)

    assert read_project_size_minimums(pcb) == ProjectSizeMinimums(None, None, None)


def test_board_size_rules_raise_and_never_lower(tmp_path):
    """A project minimum below what the board already has leaves it alone."""
    pcb = _board(tmp_path, rules={"min_track_width": 0.1, "min_via_diameter": 0.8})

    rules, minimums = board_size_rules(pcb)

    assert rules.min_track_width == 0.2  # built-in, above the project's 0.1
    assert rules.min_via_diameter == 0.8  # raised from the built-in 0.6
    assert rules.min_via_drill == 0.3  # the project declares none
    assert minimums == ProjectSizeMinimums(track_width=0.1, via_diameter=0.8, via_drill=None)


# --- the board-file parser ---------------------------------------------------

_KICAD5_BOARD = """(kicad_pcb (version 20171130) (host pcbnew 5.1.9)
  (general (thickness 1.6))
  (layers (0 F.Cu signal) (31 B.Cu signal) (44 Edge.Cuts user))
  (setup (trace_min 0.2) (via_size 0.8) (via_drill 0.4) (pad_to_mask_clearance 0.051))
  (net 0 "")
  (net 1 GND)
  (net_class Default "This is the default net class."
    (clearance 0.18)
    (trace_width 0.25)
    (via_dia 0.8)
    (via_drill 0.4)
    (uvia_dia 0.3)
    (uvia_drill 0.1)
    (add_net GND)
  )
  (net_class Power "wide rails"
    (clearance 0.3) (trace_width 0.5) (via_dia 1.0) (via_drill 0.5))
)
"""


def test_parser_reads_kicad5_unquoted_class_names():
    """``(net_class Default "…")``: the old pattern required a quoted name."""
    rules = parse_pcb_design_rules(_KICAD5_BOARD)

    # Smallest clearance and width; largest via and drill (Issue #4247).
    assert rules.min_clearance == 0.18
    assert rules.min_track_width == 0.25
    assert rules.min_via_diameter == 1.0
    assert rules.min_via_drill == 0.5


def test_parser_reads_nothing_else_from_a_board_file():
    """``(design_settings …)`` is a project section; KiCad refuses it in a board.

    The scan used to take minimums from it, and read ``(setup …)`` only to
    discard the values.  Neither is a place a board file keeps a size rule.
    """
    text = """(kicad_pcb (version 20241229)
  (setup (pad_to_mask_clearance 0.05) (min_via_annular_width 0.2))
  (design_settings (min_clearance 0.5) (min_track_width 0.5)
    (min_via_diameter 1.2) (min_via_drill 0.6) (min_drill 0.4))
)
"""
    assert parse_pcb_design_rules(text) == PCBDesignRules()


# --- the router's inferred net classes ---------------------------------------


def test_library_classes_are_raised_and_never_lowered():
    classes = {
        "SIG": NetClassRouting(name="Digital", trace_width=0.2, via_size=0.6),
        "GND": NetClassRouting(name="Power", trace_width=0.5, via_size=0.8),
    }

    raised = raise_library_net_classes(classes, min_trace_width=0.3, min_via_diameter=0.7)

    assert (raised["SIG"].trace_width, raised["SIG"].via_size) == (0.3, 0.7)
    assert raised["GND"] is classes["GND"]  # already above both
    assert (classes["SIG"].trace_width, classes["SIG"].via_size) == (0.2, 0.6)  # input kept
    assert raise_library_net_classes(classes) == classes  # no floor, no change


def test_loader_raises_inferred_class_vias_to_the_floor(tmp_path):
    """What ``kct route --via-diameter 0.8`` and ``route-auto`` now set."""
    router, _ = load_pcb_for_routing(
        str(_board(tmp_path)),
        rules=DesignRules(grid_resolution=0.25, via_diameter=0.8, min_via_diameter_floor=0.8),
        validate_drc=False,
    )

    assert router.net_class_map["SIG_A"].via_size == 0.8


def test_plain_design_rules_keep_the_library_via(tmp_path):
    """``DesignRules()`` defaults ``via_diameter`` to 0.7 mm.

    A Python caller that never asked for a via floor must keep the 0.6 mm
    class via it gets today, which is why the floor is its own field.
    """
    rules = DesignRules(grid_resolution=0.25)
    assert rules.via_diameter == 0.7 and rules.min_via_diameter_floor is None

    router, _ = load_pcb_for_routing(str(_board(tmp_path)), rules=rules, validate_drc=False)

    assert router.net_class_map["SIG_A"].via_size == 0.6


def test_via_floor_keys_the_routing_cache():
    """It changes the written vias, so two runs that differ in it never share an entry."""
    plain = CacheKey.compute("board", DesignRules(), 0.1)

    assert CacheKey.compute("board", DesignRules(min_via_diameter_floor=None), 0.1) == plain
    assert CacheKey.compute("board", DesignRules(min_via_diameter_floor=0.8), 0.1) != plain


@pytest.mark.requires_router_cpp
def test_kct_route_via_diameter_takes_effect(tmp_path):
    """``kct route --via-diameter 0.8`` wrote 0.6 mm vias: same cause, same fix."""
    from kicad_tools.cli import route_cmd

    out = tmp_path / "routed.kicad_pcb"
    argv = [str(_board(tmp_path)), "-o", str(out), "--skip-drc", "--quiet", "--no-cache"]
    rc = route_cmd.main([*argv, "--via-diameter", "0.8", "--via-drill", "0.4"])

    assert rc == 0, f"route failed with exit {rc}"
    vias = PCB.load(str(out)).vias
    assert vias, "the wall must force vias for the sizes to mean anything"
    assert {(via.size, via.drill) for via in vias} == {(0.8, 0.4)}  # was {(0.6, 0.4)}
