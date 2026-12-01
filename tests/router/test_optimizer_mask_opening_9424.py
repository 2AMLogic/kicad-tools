"""Board 05's seed-42 optimizer shortcuts that park a bend beside their own pad's mask opening."""

import argparse
import math

import pytest

from kicad_tools.cli.route_cmd import (
    _optimize_traces,
    _resolve_route_mask_guard,
    _uniform_board_mask_margin,
)
from kicad_tools.geometry.copper import standard_pad_polygon
from kicad_tools.router.core import Autorouter
from kicad_tools.router.layers import Layer
from kicad_tools.router.optimizer.mask_entry import pad_entry_stubs, pad_exit_slides
from kicad_tools.router.optimizer.pad_slits import mask_opening_check
from kicad_tools.router.primitives import Route, Segment
from kicad_tools.router.rules import DesignRules
from kicad_tools.validate.mask_copper import clean_own_pad_entry

JLCPCB_MASK_CLEARANCE = 0.09
CHECKER_UNCERTAINTY_MM = 0.010004
GUARD = (JLCPCB_MASK_CLEARANCE, 0.0)
RULES = {"same_net_pad_gap_band_edge_mm": 0.15, "same_net_trace_gap_band_edge_mm": 0.1016}

#: U1/14 on board 05: a 0.55 x 1.475 roundrect centred (161.7, 104.1625).
U1_14 = ((161.7, 104.1625), (0.55, 1.475), "roundrect")
#: J3/3 on board 05: a 1.7 mm circle centred (178.5, 95.08).
J3_3 = ((178.5, 95.08), (1.7, 1.7), "circle")
#: RV1/2 on board 05: a 1.44 mm circle centred (169.96, 131.0), the SPEED chain's end.
RV1_2 = ((169.96, 131.0), (1.44, 1.44), "circle")

#: The nFAULT F.Cu chain the router left before the optimizer (commit journal record 314).
NFAULT = [
    (161.7, 104.1625),
    (161.585, 104.0475),
    (161.585, 103.58),
    (161.585, 103.19),
    (161.065, 102.67),
    (157.815, 102.67),
]
#: The HALL_A F.Cu chain the router left before the optimizer (record 317).
HALL_A = [
    (173.4125, 91.0),
    (173.87, 90.5425),
    (173.87, 90.32),
    (174.455, 89.735),
    (175.17, 89.735),
    (177.055, 91.62),
    (177.055, 93.7),
    (177.705, 94.35),
    (178.435, 95.08),
    (178.5, 95.08),
]
#: The SPEED F.Cu chain the router left before the optimizer (record 50).
SPEED = [
    (170.55, 126.0),
    (170.1, 126.45),
    (170.1, 126.72),
    (170.1, 130.295),
    (169.96, 130.435),
    (169.96, 131.0),
]

_ROUNDRECT = {"shape": "roundrect", "roundrect_rratio": 0.25}
_PIN = {"width": 0.55, "height": 1.475, **_ROUNDRECT}
NFAULT_PADS = [
    ("U1", {"x": 161.7, "y": 104.1625, **_PIN}),
    ("U1L", {"x": 160.9, "y": 104.1625, "net": 11, "net_name": "OTHER_A", **_PIN}),
    ("U1R", {"x": 162.5, "y": 104.1625, "net": 12, "net_name": "OTHER_B", **_PIN}),
    ("V1", {"x": 157.815, "y": 102.67, "width": 0.6, "height": 0.6, "shape": "circle"}),
]
HALL_A_PADS = [
    ("R10", {"x": 173.4125, "y": 91.0, "width": 0.6, "height": 0.6, "shape": "circle"}),
    (
        "J3",
        {
            "x": 178.5,
            "y": 95.08,
            "width": 1.7,
            "height": 1.7,
            "shape": "circle",
            "through_hole": True,
            "drill": 1.0,
        },
    ),
]
SPEED_PADS = [
    (
        "C14",
        {"x": 170.55, "y": 126.0, "width": 1.0, "height": 1.45, **_ROUNDRECT},
    ),
    (
        "RV1",
        {
            "x": 169.96,
            "y": 131.0,
            "width": 1.44,
            "height": 1.44,
            "shape": "circle",
            "through_hole": True,
            "drill": 1.0,
        },
    ),
]


def _router(origin, pads, points, net, name):
    router = Autorouter(
        16,
        16,
        rules=DesignRules(**RULES),
        origin_x=origin[0],
        origin_y=origin[1],
        force_python=True,
        physics_enabled=False,
    )
    for ref, kwargs in pads:
        router.add_component(
            ref,
            [
                {
                    "number": "1",
                    "net": net,
                    "net_name": name,
                    "authored_layers": ("*.Mask",) if kwargs.get("through_hole") else ("F.Mask",),
                    **kwargs,
                }
            ],
        )
    route = Route(
        net=net,
        net_name=name,
        segments=[
            Segment(*a, *b, 0.2, Layer.F_CU, net, name)
            for a, b in zip(points, points[1:], strict=False)
        ],
    )
    router.routes = [route]
    router.grid.mark_route(route)
    return router


def _nfault(points=NFAULT):
    return _router((155, 99), NFAULT_PADS, points, 10, "nFAULT")


def _hall_a():
    return _router((170, 86), HALL_A_PADS, HALL_A, 15, "HALL_A")


def _speed():
    return _router((164, 121), SPEED_PADS, SPEED, 18, "SPEED")


#: The cited policy's warning tier, the distance a re-seated entry joint keeps
#: from the opening it enters: ``_resolve_route_mask_via_clearance("jlcpcb")``.
JLCPCB_MASK_WARNING = 0.15


def _run(router, *, guard, advisory=JLCPCB_MASK_WARNING):
    args = (
        argparse.Namespace(_mfr_mask_guard=GUARD, _mfr_mask_via_clearance=advisory)
        if guard
        else argparse.Namespace()
    )
    _optimize_traces(router, args, quiet=True)
    return router.routes[0]


def _points(route):
    segments = route.segments
    return [(round(s.x1, 6), round(s.y1, 6)) for s in segments] + [
        (round(segments[-1].x2, 6), round(segments[-1].y2, 6))
    ]


def _length(route):
    return sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in route.segments)


def _mask_defects(route, pad):
    """Legs ``kct check --mfr jlcpcb`` reports against *pad*'s opening, by the rule's own measure."""
    from shapely.geometry import LineString

    (cx, cy), (w, h), shape = pad
    opening = standard_pad_polygon(cx, cy, w, h, shape, 0.0, 0.25)
    defects = []
    for seg in route.segments:
        copper = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)]).buffer(
            seg.width / 2, quad_segs=64
        )
        gap = copper.distance(opening)
        if 0 < gap < JLCPCB_MASK_CLEARANCE:
            defects.append(round(gap, 4))
        elif gap == 0 and not clean_own_pad_entry(
            opening,
            copper,
            opening,
            f"pad:{shape}",
            seg.width,
            ((seg.x1, seg.y1), (seg.x2, seg.y2)),
            clearance_mm=JLCPCB_MASK_CLEARANCE,
            uncertainty_mm=CHECKER_UNCERTAINTY_MM,
        ):
            defects.append(0.0)
    return defects


def test_staircase_shortcut_parks_its_bend_beside_the_pad_without_the_guard():
    """The defect: the compressed exit turns 0.12 mm above U1/14, 0.02 mm from the opening."""
    route = _run(_nfault(), guard=False)
    assert _points(route) == [
        (161.7, 104.1625),
        (161.7, 103.305),
        (161.065, 102.67),
        (157.815, 102.67),
    ]
    assert _mask_defects(route, U1_14) == [0.02]


def test_staircase_shortcut_beside_own_pad_is_declined():
    route = _run(_nfault(), guard=True)
    assert _points(route) == [
        (161.7, 104.1625),
        (161.585, 104.0475),
        (161.585, 103.19),
        (161.065, 102.67),
        (157.815, 102.67),
    ]
    assert _mask_defects(route, U1_14) == []


def test_detour_shortcut_beside_own_pad_is_declined():
    unguarded = _run(_hall_a(), guard=False)
    assert _points(unguarded) == [(173.4125, 91.0), (177.4925, 95.08), (178.5, 95.08)]
    assert _mask_defects(unguarded, J3_3) == [0.0575]

    incoming = _hall_a().routes[0]
    guarded = _run(_hall_a(), guard=True)
    assert _mask_defects(guarded, J3_3) == []
    assert _length(guarded) < _length(incoming)


def test_shortcut_beside_own_pad_is_kept_when_the_router_left_the_same_defect():
    """The router's own RV1/2 exit already sits 0.014 mm from the wiper opening.

    Without the guard the shortcut is kept: it trades the router's defect for one
    of its own, and the veto only declines growth.
    """
    route = _run(_speed(), guard=False)
    assert _points(route) == [
        (170.55, 126.0),
        (170.55, 130.41),
        (169.96, 131.0),
    ]
    assert _mask_defects(route, RV1_2) == [0.0144]


def test_entry_joint_inside_own_pad_clearance_is_reseated():
    """With the guard the joint backs off one grid step past the clearing distance.

    The vertical leg shortens to (170.55, 129.41), the 45 degree leg keeps its
    offset and ends 0.18 mm from the opening (clear of the 0.15 mm warning tier),
    and a 1.0 mm axis-aligned stub enters the wiper pad: the shape ``kct check``
    reports as ``within_own_pad`` info.
    """
    route = _run(_speed(), guard=True)
    assert _points(route) == [
        (170.55, 126.0),
        (170.55, 129.41),
        (169.96, 130.0),
        (169.96, 131.0),
    ]
    assert _mask_defects(route, RV1_2) == []
    # The 45 degree leg is translated, not resized: the chain is no longer.
    assert _length(route) == pytest.approx(_length(_run(_speed(), guard=False)))


def test_reseated_joint_falls_back_to_the_danger_clearance_without_an_advisory_tier():
    grid = _speed().grid
    guard = mask_opening_check(grid, JLCPCB_MASK_CLEARANCE)
    assert guard.seat_clearance == pytest.approx(JLCPCB_MASK_CLEARANCE + 0.0101)
    advisory = mask_opening_check(grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert advisory.seat_clearance == pytest.approx(JLCPCB_MASK_WARNING + 0.0101)


@pytest.mark.parametrize(("grid", "clearance"), [(None, 0.09), ("grid", 0.0), ("grid", -0.1)])
def test_guard_needs_a_grid_and_a_clearance(grid, clearance):
    assert mask_opening_check(grid, clearance) is None


def test_mask_margin_grows_the_opening():
    grid = _nfault().grid
    above = [Segment(161.2, 103.2, 162.2, 103.2, 0.2, Layer.F_CU, 10, "nFAULT")]
    assert mask_opening_check(grid, JLCPCB_MASK_CLEARANCE, 0.0)([], above, [])
    assert not mask_opening_check(grid, JLCPCB_MASK_CLEARANCE, 0.05)([], above, [])


def test_board_mask_margin_resolution(tmp_path):
    plain = tmp_path / "plain.kicad_pcb"
    plain.write_text("(kicad_pcb (setup (pad_to_mask_clearance 0.05)))")
    assert _uniform_board_mask_margin(plain) == 0.05
    undeclared = tmp_path / "undeclared.kicad_pcb"
    undeclared.write_text("(kicad_pcb (setup))")
    assert _uniform_board_mask_margin(undeclared) == 0.0
    overridden = tmp_path / "overridden.kicad_pcb"
    overridden.write_text(
        "(kicad_pcb (setup (pad_to_mask_clearance 0)) (pad (solder_mask_margin 0.2)))"
    )
    assert _uniform_board_mask_margin(overridden) is None
    ruled = tmp_path / "ruled.kicad_pcb"
    ruled.write_text("(kicad_pcb (setup))")
    (tmp_path / "ruled.kicad_dru").write_text("(constraint solder_mask_margin 0.1)")
    assert _uniform_board_mask_margin(ruled) is None
    assert _uniform_board_mask_margin(tmp_path / "missing.kicad_pcb") is None


def test_route_mask_guard_resolution(tmp_path):
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (setup (pad_to_mask_clearance 0)))")
    assert _resolve_route_mask_guard(None, board) is None
    assert _resolve_route_mask_guard("seeed", board) is None
    assert _resolve_route_mask_guard("jlcpcb", board) == GUARD
    board.write_text("(kicad_pcb (pad (solder_mask_margin 0.1)))")
    assert _resolve_route_mask_guard("jlcpcb", board) is None


def test_covered_pads_cannot_offset_a_new_front_mask_defect():
    from pathlib import Path

    from kicad_tools.router.io import load_pcb_for_routing

    fixture = Path(__file__).parents[1] / "fixtures" / "mask_pass_through_via_contact.kicad_pcb"
    router, _ = load_pcb_for_routing(str(fixture), validate_drc=False, force_python=True)
    points = [(91, 99.35), (92.7, 101.05), (106, 101.05), (107.7, 99.35), (109, 99.35)]
    check = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE)
    original = [
        Segment(*a, *b, 0.2, Layer.F_CU, 1, "N1") for a, b in zip(points, points[1:], strict=False)
    ]
    shortcut = Segment(*points[0], *points[-1], 0.2, Layer.F_CU, 1, "N1")
    assert not check(original, [shortcut], [])
    shortcut.layer = Layer.B_CU
    assert check([], [shortcut], [])


def test_mask_opening_follows_offset_and_chamfer():
    offset = {
        "x": 100,
        "y": 100,
        "width": 2,
        "height": 2,
        "shape": "rect",
        "through_hole": True,
        "drill": 0.4,
        "copper_offset": (0, 0.6),
    }
    grid = _router((92, 92), [("R1", offset)], [], 1, "N1").grid
    check = mask_opening_check(grid, JLCPCB_MASK_CLEARANCE)
    for layer in (Layer.F_CU, Layer.B_CU):
        assert not check([], [Segment(97, 101.75, 103, 101.75, 0.2, layer, 1, "N1")], [])

    chamfer = {
        **offset,
        "shape": "roundrect",
        "copper_offset": (0, 0),
        "chamfered_outline": ((-1, -1), (0, -1), (1, 0), (1, 1), (-1, 1)),
    }
    grid = _router((92, 92), [("R1", chamfer)], [], 1, "N1").grid
    check = mask_opening_check(grid, JLCPCB_MASK_CLEARANCE)
    assert check([], [Segment(100, 98, 102, 100, 0.1, Layer.F_CU, 1, "N1")], [])


@pytest.mark.parametrize("minimum", [0, 0.65])
def test_mask_web_merging_disables_guard_in_board_or_project(tmp_path, minimum):
    import json

    board = tmp_path / "board.kicad_pcb"
    expected = GUARD if minimum == 0 else None
    board.write_text(f"(kicad_pcb (setup (solder_mask_min_width {minimum})))")
    assert _resolve_route_mask_guard("jlcpcb", board) == expected
    board.write_text("(kicad_pcb (setup))")
    board.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": {"solder_mask_min_width": minimum}}}})
    )
    assert _resolve_route_mask_guard("jlcpcb", board) == expected


@pytest.mark.parametrize("ratio", [None, 0.25])
def test_roundrect_mask_shortcuts_use_plotted_radius(ratio):
    pad = {"x": 100, "y": 100, "width": 2, "height": 2, "shape": "roundrect"}
    if ratio is not None:
        pad["roundrect_rratio"] = ratio
    grid = _router((92, 92), [("R1", pad)], [], 1, "N1").grid
    check = mask_opening_check(grid, JLCPCB_MASK_CLEARANCE)
    for points, allowed in [
        ([(98.85, 103), (99.85, 104), (104, 99.85), (103, 98.85)], False),
        ([(102, 102), (100.67, 100.67), (100.57, 100.77), (100.79, 100.79)], True),
    ]:
        before = [
            Segment(*a, *b, 0.10, Layer.F_CU, 1, "N1")
            for a, b in zip(points, points[1:], strict=False)
        ]
        shortcut = Segment(*points[0], *points[-1], 0.10, Layer.F_CU, 1, "N1")
        assert check(before, [shortcut], []) == allowed


@pytest.mark.parametrize("token", [".2", "0.2", "2e-1"])
def test_equivalent_mask_margins_resolve_to_same_guard(tmp_path, token):
    board = tmp_path / "margin.kicad_pcb"
    board.write_text(f"(kicad_pcb (setup (pad_to_mask_clearance {token})))")
    assert _resolve_route_mask_guard("jlcpcb", board) == (JLCPCB_MASK_CLEARANCE, 0.2)


def _file_shortcut(tmp_path, pad_fields, points, width, *, minimum=None):
    from pathlib import Path

    from kicad_tools.router.io import load_pcb_for_routing

    fixture = Path(__file__).parents[1] / "fixtures" / "mask_pass_through_via_contact.kicad_pcb"
    text = fixture.read_text()
    start = text.index('(pad "1" smd rect')
    end = text.index('(net 1 "N1")', start)
    text = text[:start] + '(pad "1" smd ' + pad_fields + "\n" + text[end:]
    if minimum:
        text = text.replace("(pad_to_mask_clearance 0)", minimum)
    start = text.index("\t(segment")
    tracks = "".join(
        f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "F.Cu") (net 1))\n'
        for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False)
    )
    board = tmp_path / "shortcut.kicad_pcb"
    board.write_text(text[:start] + tracks + text[text.index("\t(gr_rect", start) :])
    router, _ = load_pcb_for_routing(
        str(board), validate_drc=False, force_python=True, load_existing_routes=True
    )
    router.routes, router.existing_routes = router.existing_routes, []
    guard = _resolve_route_mask_guard("jlcpcb", board)
    _optimize_traces(router, argparse.Namespace(_mfr_mask_guard=guard), quiet=True)
    return guard, _points(router.routes[0])


@pytest.mark.parametrize("radius", ["", "(roundrect_rratio 0.25)"])
def test_file_chamfer_retains_plotted_round_corners(tmp_path, radius):
    points = [(98.85, 103), (99.85, 104), (104, 99.85), (103, 98.85)]
    pad = f'roundrect (at 0 0) (size 2 2) (chamfer_ratio 0.2) (chamfer top_left) {radius} (layers "F.Cu" "F.Mask")'
    from shapely.geometry import LineString, box

    guard, result = _file_shortcut(tmp_path, pad, points, 0.10)
    assert guard == GUARD
    # The nearest (bottom-right) corner is a 0.5 mm arc around the inset box.
    gap = LineString(result).distance(box(99.5, 99.5, 100.5, 100.5)) - 0.5 - 0.05
    assert gap == pytest.approx(1.465255, abs=0.001)


@pytest.mark.parametrize("space", ["", " "])
@pytest.mark.parametrize("setting", ["layers", "solder_mask_margin", "solder_mask_min_width"])
def test_file_mask_fields_accept_equivalent_whitespace(tmp_path, space, setting):
    points = [(91, 99.35), (92.7, 101.05), (106, 101.05), (107.7, 99.35), (109, 99.35)]
    pad = f'rect (at 0 0) (size 2 1) ({space}layers "F.Cu" "F.Mask")'
    minimum = None
    if setting == "solder_mask_margin":
        pad += f" ({space}solder_mask_margin -0.2)"
    elif setting == "solder_mask_min_width":
        minimum = f"({space}solder_mask_min_width 0.65)"
    guard, result = _file_shortcut(tmp_path, pad, points, 0.20, minimum=minimum)
    if setting == "layers":
        assert guard == GUARD
        from shapely.geometry import LineString, box

        gap = LineString(result).distance(box(99, 99.5, 101, 100.5)) - 0.10
        assert gap == pytest.approx(0.45)
    else:
        assert guard is None
        assert result == [points[0], points[-1]]


# ---------------------------------------------------------------------------
# pad_entry_stubs: the proposal on its own, on the board 05 shapes
# ---------------------------------------------------------------------------

SENSE_IN = [
    (135.6375, 103.575),
    (134.81, 103.575),
    (132.92, 105.465),
    (132.92, 113.4925),
    (132.4125, 114.0),
]
#: R4/2 on board 05: a 1.025 x 1.4 roundrect centred (132.4125, 114.0), the SENSE_IN chain's end.
R4_2 = ((132.4125, 114.0), (1.025, 1.4), "roundrect")
SENSE_IN_PADS = [
    ("U2", {"x": 135.6375, "y": 103.575, "width": 1.575, "height": 0.4, **_ROUNDRECT}),
    ("R4", {"x": 132.4125, "y": 114.0, "width": 1.025, "height": 1.4, **_ROUNDRECT}),
]


def _sense_in():
    return _router((126, 98), SENSE_IN_PADS, SENSE_IN, 32, "SENSE_IN")


def _chain(points, net, name, width=0.2):
    return [
        Segment(*a, *b, width, Layer.F_CU, net, name)
        for a, b in zip(points, points[1:], strict=False)
    ]


def _proposals(router, chain, advisory=JLCPCB_MASK_WARNING):
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, advisory)
    return [(legs, chain) for legs, chain in pad_entry_stubs(chain, guard, router.grid.resolution)]


def test_sense_in_exit_at_r4_is_reseated_at_its_far_end():
    """The chain's closing legs are the board 05 shape: a vertical leg into a 45 degree entry."""
    router = _sense_in()
    incoming = _chain(SENSE_IN, 32, "SENSE_IN")
    ((legs, candidate),) = _proposals(router, incoming)
    assert _points_route(candidate) == [
        (135.6375, 103.575),
        (134.81, 103.575),
        (132.92, 105.465),
        (132.92, 112.4925),
        (132.4125, 113.0),
        (132.4125, 114.0),
    ]
    assert _points_route(legs) == [
        (132.92, 105.465),
        (132.92, 112.4925),
        (132.4125, 113.0),
        (132.4125, 114.0),
    ]
    # The chain's other end (U2/13: an axis stub out of the pin with the 45 degree
    # leg bending at its end face) is the arrangement this repair leaves alone.
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(incoming) == 2 and guard.defects(candidate) == 1


def test_reversed_chain_is_reseated_at_its_start():
    router = _speed()
    incoming = _chain([(169.96, 131.0), (170.55, 130.41), (170.55, 126.0)], 18, "SPEED")
    ((legs, candidate),) = _proposals(router, incoming)
    assert _points_route(candidate) == [
        (169.96, 131.0),
        (169.96, 130.0),
        (170.55, 129.41),
        (170.55, 126.0),
    ]


def test_reversed_chain_with_a_far_leg_keeps_it_and_reseats_the_start():
    """A chain longer than two legs: the start is re-seated and every later leg survives."""
    incoming = _chain(
        [(169.96, 131.0), (170.55, 130.41), (170.55, 126.0), (175.0, 126.0)], 18, "SPEED"
    )
    ((legs, candidate),) = _proposals(_speed(), incoming)
    assert _points_route(candidate) == [
        (169.96, 131.0),
        (169.96, 130.0),
        (170.55, 129.41),
        (170.55, 126.0),
        (175.0, 126.0),
    ]
    assert _points_route(legs) == _points_route(candidate)[:4]
    contiguous = all(a.end == b.start for a, b in zip(candidate, candidate[1:], strict=False))
    assert contiguous and candidate[0].start == incoming[0].start
    assert candidate[-1].end == incoming[-1].end


@pytest.mark.parametrize(
    "points",
    [
        # the axis leg closes on the pad travelling +y, -y, +x and -x
        [(170.55, 126.0), (170.55, 130.41), (169.96, 131.0)],
        [(170.55, 136.0), (170.55, 131.59), (169.96, 131.0)],
        [(165.0, 130.41), (169.37, 130.41), (169.96, 131.0)],
        [(175.0, 130.41), (170.55, 130.41), (169.96, 131.0)],
    ],
    ids=["+y", "-y", "+x", "-x"],
)
def test_every_closing_direction_is_reseated(points):
    router = _speed()
    incoming = _chain(points, 18, "SPEED")
    ((legs, candidate),) = _proposals(router, incoming)
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(candidate) < guard.defects(incoming)
    assert all(a.end == b.start for a, b in zip(candidate, candidate[1:], strict=False))
    assert (candidate[0].start, candidate[-1].end) == (incoming[0].start, incoming[-1].end)
    # the stub enters the pad axis-aligned from the side the chain came from
    assert (legs[-1].x1 == legs[-1].x2) or (legs[-1].y1 == legs[-1].y2)


@pytest.mark.parametrize(
    "points",
    [
        # the joint is a V, not a 45 degree turn
        [(170.55, 126.0), (170.55, 130.41), (171.14, 131.0)],
        # the entry is not a true diagonal
        [(170.55, 126.0), (170.55, 130.41), (169.96, 130.6)],
        # the leg before the entry is itself diagonal
        [(170.55, 126.0), (171.14, 126.59), (170.55, 130.41), (169.96, 131.0)][1:],
        # the axis leg cannot keep its width once the joint backs off
        [(170.55, 129.8), (170.55, 130.41), (169.96, 131.0)],
        # the chain ends beside the pad, not in it
        [(170.55, 126.0), (170.55, 130.41), (170.55, 130.95)],
    ],
)
def test_shapes_that_are_not_this_defect_yield_nothing(points):
    assert _proposals(_speed(), _chain(points, 18, "SPEED")) == []


def test_a_joint_already_clear_of_the_opening_yields_nothing():
    assert (
        _proposals(
            _speed(),
            _chain(
                [(170.55, 126.0), (170.55, 129.41), (169.96, 130.0), (169.96, 131.0)], 18, "SPEED"
            ),
        )
        == []
    )


def _points_route(segments):
    return [(round(s.x1, 6), round(s.y1, 6)) for s in segments] + [
        (round(segments[-1].x2, 6), round(segments[-1].y2, 6))
    ]


# ---------------------------------------------------------------------------
# pad_exit_slides: a 45 degree leg beside the opening of the pad its axis
# stub enters, on the three board 05 shapes the entry stubs leave alone
# ---------------------------------------------------------------------------

#: The board's routing grid pitch (``coarse_grid_mm`` in the public gate's row).
BOARD_PITCH = 0.065

#: U2/13 on board 05: a 1.575 x 0.4 roundrect centred (135.6375, 103.575), the SENSE_IN chain's start.
U2_13 = ((135.6375, 103.575), (1.575, 0.4), "roundrect")
#: U3/7 on board 05: a 1.4 x 0.45 roundrect centred (163.7, 74.675), the PG_DELAY chain's start.
U3_7 = ((163.7, 74.675), (1.4, 0.45), "roundrect")
#: C13/1 on board 05: a 1.0 x 1.45 roundrect centred (160.55, 81.0), the PG_DELAY chain's end.
C13_1 = ((160.55, 81.0), (1.0, 1.45), "roundrect")

#: The PG_DELAY F.Cu chain as the optimizer left it (commit journal record 16):
#: the stub ends on U3/7's end face and the 45 degree leg is 0.305 mm per axis.
PG_DELAY = [
    (163.7, 74.675),
    (164.4, 74.675),
    (164.705, 74.98),
    (164.705, 76.865),
    (160.57, 81.0),
    (160.55, 81.0),
]
_MSOP_LAND = {"width": 1.4, "height": 0.45, "roundrect_rratio": 0.111111}
PG_DELAY_PADS = [
    ("U3", {"x": 163.7, "y": 74.675, **_MSOP_LAND}),
    ("U3b", {"x": 163.7, "y": 75.325, "net": 40, "net_name": "U3_NC", **_MSOP_LAND}),
    ("U3c", {"x": 163.7, "y": 74.025, "net": 41, "net_name": "VM", **_MSOP_LAND}),
    ("C13", {"x": 160.55, "y": 81.0, "width": 1.0, "height": 1.45, **_ROUNDRECT}),
]

#: The HALL_A F.Cu chain that ends at J3/3 as the optimizer sorts it (record
#: 41): the 45 degree leg that ends 0.1575 mm short of the circle opens the chain.
HALL_A_J3 = [
    (173.4125, 91.0),
    (177.4925, 95.08),
    (178.5, 95.08),
]
#: The same leg read with the 0.2975 mm leg the router left before it.
HALL_A_J3_WITH_NEIGHBOUR = [
    (172.18, 92.53),
    (173.4125, 91.2975),
    *HALL_A_J3,
]


def _pg_delay():
    return _router((155, 70), PG_DELAY_PADS, PG_DELAY, 20, "PG_DELAY")


def _hall_a_j3(points=HALL_A_J3):
    return _router((170, 86), [HALL_A_PADS[1]], points, 15, "HALL_A")


def _slides(router, chain, pitch=BOARD_PITCH):
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    return [(copper, candidate) for copper, candidate in pad_exit_slides(chain, guard, pitch)]


def _pieces(copper):
    """Each piece of new copper as ``(x1, y1, x2, y2)``."""
    return [(round(s.x1, 6), round(s.y1, 6), round(s.x2, 6), round(s.y2, 6)) for s in copper]


def _on_chain(copper, candidate):
    """Every piece of new copper lies on the chain it is spliced into."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    laid = unary_union(
        [LineString([s.start, s.end]).buffer(s.width / 2, quad_segs=64) for s in candidate]
    )
    return all(laid.covers(LineString([s.start, s.end])) for s in copper)


def _stays_on_the_45_lattice(segments):
    """Every leg keeps a lattice direction, so every turn stays a multiple of 45 degrees."""
    from kicad_tools.router.quantize import off_angle_degrees

    return all(off_angle_degrees(s.x2 - s.x1, s.y2 - s.y1) <= 1e-6 for s in segments)


def _is_connected(segments):
    return all(a.end == b.start for a, b in zip(segments, segments[1:], strict=False))


def test_sense_in_leaving_leg_is_slid_off_the_pin():
    """The shape the entry stubs leave alone: the 45 degree leg leaves the end of the axis stub.

    The joint backs off four grid steps, the 45 degree leg keeps its offset and
    ends where its line meets the vertical leg, which grows by the same length.
    """
    router = _sense_in()
    incoming = _chain(SENSE_IN, 32, "SENSE_IN")
    proposals = _slides(router, incoming)
    copper, candidate = proposals[0]
    assert _points_route(candidate) == [
        (135.6375, 103.575),
        (134.55, 103.575),
        (132.92, 105.205),
        (132.92, 113.4925),
        (132.4125, 114.0),
    ]
    # Only the copper the slide adds: the stub's growth, the diagonal, the vertical leg's growth.
    assert _pieces(copper) == [
        (134.81, 103.575, 134.55, 103.575),
        (132.92, 105.205, 134.55, 103.575),
        (132.92, 105.465, 132.92, 105.205),
    ]
    assert _on_chain(copper, candidate)
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    # U2/13 is clear; R4/2 is the entry stub's own repair.
    assert guard.defects(incoming) == 2 and guard.defects(candidate) == 1
    assert _stays_on_the_45_lattice(candidate) and _is_connected(candidate)
    # The slide is the whole offer: the chain's other end and the legs it did
    # not touch survive.
    assert len(proposals) == 1
    assert (candidate[0].start, candidate[-1].end) == (incoming[0].start, incoming[-1].end)
    assert any(s.start == (132.92, 113.4925) and s.end == (132.4125, 114.0) for s in candidate)


def test_hall_a_short_neighbour_slides_with_the_arriving_leg():
    """Keeping the vertical leg's line would leave it 0.1675 mm long, under the track width.

    The vertical leg translates with the 45 degree leg instead and the diagonal
    before it meets the translated line: the two legs change length, nothing
    is shorter than the width.
    """
    router = _hall_a_j3(HALL_A_J3_WITH_NEIGHBOUR)
    incoming = _chain(HALL_A_J3_WITH_NEIGHBOUR, 15, "HALL_A")
    copper, candidate = _slides(router, incoming)[0]
    assert _points_route(candidate) == [
        (172.18, 92.53),
        (173.2825, 91.4275),
        (173.2825, 91.0),
        (177.3625, 95.08),
        (178.5, 95.08),
    ]
    # The diagonal before it shrank, so it adds no copper.
    assert _pieces(copper) == [
        (177.4925, 95.08, 177.3625, 95.08),
        (173.2825, 91.0, 177.3625, 95.08),
        (173.2825, 91.4275, 173.2825, 91.0),
    ]
    assert _on_chain(copper, candidate)
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(incoming) == 1 and guard.defects(candidate) == 0
    assert _stays_on_the_45_lattice(candidate) and _is_connected(candidate)


def test_pg_delay_leaving_leg_translates_the_staircase_beside_it():
    """The 45 degree leg is 0.305 mm per axis: it translates with the vertical leg.

    Its line through the new joint meets the vertical leg's line behind the
    joint, so the vertical leg moves 0.325 mm right, shortens by as much, and
    the diagonal beyond it grows.
    """
    router = _pg_delay()
    incoming = _chain(PG_DELAY, 20, "PG_DELAY")
    copper, candidate = _slides(router, incoming)[0]
    assert _points_route(candidate) == [
        (163.7, 74.675),
        (164.725, 74.675),
        (165.03, 74.98),
        (165.03, 76.54),
        (160.57, 81.0),
        (160.55, 81.0),
    ]
    assert _pieces(copper) == [
        (164.4, 74.675, 164.725, 74.675),
        (165.03, 74.98, 164.725, 74.675),
        (165.03, 76.54, 165.03, 74.98),
        (164.705, 76.865, 165.03, 76.54),
    ]
    assert _on_chain(copper, candidate)
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(incoming) == 1 and guard.defects(candidate) == 0
    assert _stays_on_the_45_lattice(candidate) and _is_connected(candidate)


def test_hall_a_diagonal_that_opens_its_chain_swaps_its_legs():
    """No leg precedes the 45 degree leg to slide it against: the stub leaves its far end.

    The stub and the diagonal change places, so the diagonal enters the circle
    at 45 degrees and the chain keeps its one bend and its length.
    """
    router = _hall_a_j3()
    incoming = _chain(HALL_A_J3, 15, "HALL_A")
    ((copper, candidate),) = _slides(router, incoming)
    assert _points_route(candidate) == [
        (173.4125, 91.0),
        (174.42, 91.0),
        (178.5, 95.08),
    ]
    assert _pieces(copper) == [
        (173.4125, 91.0, 174.42, 91.0),
        (174.42, 91.0, 178.5, 95.08),
    ]
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(incoming) == 1 and guard.defects(candidate) == 0
    assert _stays_on_the_45_lattice(candidate) and _is_connected(candidate)
    assert _length(type("R", (), {"segments": candidate})()) == pytest.approx(
        _length(type("R", (), {"segments": incoming})())
    )


def test_reversed_chain_is_slid_at_its_end():
    """The same geometry read from the other end: the pad closes the chain instead of opening it."""
    router = _pg_delay()
    incoming = _chain(list(reversed(PG_DELAY)), 20, "PG_DELAY")
    copper, candidate = _slides(router, incoming)[0]
    assert _points_route(candidate) == list(
        reversed(
            [
                (163.7, 74.675),
                (164.725, 74.675),
                (165.03, 74.98),
                (165.03, 76.54),
                (160.57, 81.0),
                (160.55, 81.0),
            ]
        )
    )
    assert _on_chain(copper, candidate)
    assert (candidate[0].start, candidate[-1].end) == (incoming[0].start, incoming[-1].end)


@pytest.mark.parametrize(
    "points",
    [
        # the leg beyond the 45 degree leg is itself diagonal: no slide partner,
        # and with a third leg no swap either
        [
            (163.7, 74.675),
            (164.4, 74.675),
            (164.705, 74.98),
            (164.905, 75.18),
            (165.5, 76.0),
        ],
        # the joint is strictly inside the pin: an own-pad entry, not copper beside the opening
        [
            (163.7, 74.675),
            (164.3, 74.675),
            (164.605, 74.98),
            (164.605, 76.865),
            (160.57, 81.0),
            (160.55, 81.0),
        ],
        # the stub does not end inside the pad
        [
            (162.9, 74.675),
            (164.4, 74.675),
            (164.705, 74.98),
            (164.705, 76.865),
            (160.57, 81.0),
            (160.55, 81.0),
        ],
        # the 45 degree leg already keeps the advisory tier from the opening
        [
            (163.7, 74.675),
            (164.75, 74.675),
            (165.055, 74.98),
            (165.055, 76.515),
            (160.57, 81.0),
            (160.55, 81.0),
        ],
    ],
)
def test_shapes_that_are_not_a_leaving_leg_defect_yield_nothing(points):
    assert _slides(_pg_delay(), _chain(points, 20, "PG_DELAY")) == []


def _seat_once(router, chain):
    """``_seat_mask_entries`` on *chain* alone, with the optimizer ``_optimize_traces`` builds."""
    from kicad_tools.router.optimizer import (
        OptimizationConfig,
        TraceOptimizer,
        make_collision_checker,
    )

    optimizer = TraceOptimizer(
        config=OptimizationConfig(
            merge_collinear=True,
            eliminate_zigzags=True,
            compress_staircase=True,
            convert_45_corners=True,
            corner_chamfer_size=0.5,
            minimize_vias=True,
        ),
        collision_checker=make_collision_checker(router.grid, ignore_overflow=False),
    )
    optimizer.set_mask_opening_guard(GUARD[0], GUARD[1], advisory_clearance=JLCPCB_MASK_WARNING)
    # The state ``optimize_segments`` establishes for a chain that is alone
    # on its layer: no other chain's copper, no other chain's ends.
    optimizer._other_copper, optimizer._branch_anchors = [], []
    optimizer._protected_vertices = []
    return optimizer._seat_mask_entries(list(chain), list(chain))


def test_a_chain_defective_at_both_ends_is_reseated_by_one_call(monkeypatch):
    """SENSE_IN carries an entry joint at R4/2 and a leaving leg at U2/13; one call re-seats both.

    Each rewrite goes through the gates on its own: the entry stub first,
    then the chain is offered again and the leaving leg slides.  With only
    the entry stub offered, the call stops at one defect.
    """
    from kicad_tools.router.optimizer import trace as trace_module

    router = _sense_in()
    chain = _chain(SENSE_IN, 32, "SENSE_IN")
    guard = mask_opening_check(router.grid, JLCPCB_MASK_CLEARANCE, 0.0, JLCPCB_MASK_WARNING)
    assert guard.defects(chain) == 2
    monkeypatch.setattr(trace_module, "pad_exit_slides", lambda *_args: iter(()))
    entry_only = _seat_once(router, chain)
    assert guard.defects(entry_only) == 1
    assert _points_route(entry_only) == [
        (135.6375, 103.575),
        (134.81, 103.575),
        (132.92, 105.465),
        (132.92, 112.4925),
        (132.4125, 113.0),
        (132.4125, 114.0),
    ]
    monkeypatch.undo()
    reseated = _seat_once(router, chain)
    assert _points_route(reseated) == [
        (135.6375, 103.575),
        (134.51, 103.575),
        (132.92, 105.165),
        (132.92, 112.4925),
        (132.4125, 113.0),
        (132.4125, 114.0),
    ]
    assert guard.defects(reseated) == 0
    assert (reseated[0].start, reseated[-1].end) == (chain[0].start, chain[-1].end)
    assert _stays_on_the_45_lattice(reseated) and _is_connected(reseated)


def test_optimizer_seats_the_leaving_leg_through_its_passes():
    """The whole ``_optimize_traces`` pipeline lands SENSE_IN clear of both pads."""
    route = _run(_sense_in(), guard=True)
    assert _mask_defects(route, U2_13) == [] and _mask_defects(route, R4_2) == []
    points = _points(route)
    assert (points[0], points[-1]) == ((135.6375, 103.575), (132.4125, 114.0))
    assert _stays_on_the_45_lattice(route.segments) and _is_connected(route.segments)


@pytest.mark.parametrize(
    ("factory", "pads"),
    [
        (_pg_delay, (U3_7, C13_1)),
        (_hall_a_j3, (J3_3,)),
        (lambda: _hall_a_j3(HALL_A_J3_WITH_NEIGHBOUR), (J3_3,)),
    ],
    ids=["pg_delay", "hall_a_j3", "hall_a_j3_neighbour"],
)
def test_leaving_legs_are_moved_by_the_optimizer(factory, pads):
    """The new copper goes through the clearance gates with the neighbouring pins present."""
    incoming = _points(factory().routes[0])
    route = _run(factory(), guard=True)
    points = _points(route)
    assert (points[0], points[-1]) == (incoming[0], incoming[-1])
    for pad in pads:
        assert _mask_defects(route, pad) == []
    assert _stays_on_the_45_lattice(route.segments) and _is_connected(route.segments)
