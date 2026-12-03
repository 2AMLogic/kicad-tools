"""A via ring keeps off its own pad's solder-mask opening (Issue #9424).

The slit band accepts a via annulus seated across its own SMD pad as one
copper union (``router.via_clearance.same_net_pad_gap_acceptable``), and no
fab-view guard held the ring off that pad's mask opening. On board 05 the
pathfinder seated four ``VM`` vias across pads C1/1 (twice), C2/1 and U3/5,
and ``kct check --mfr jlcpcb`` reported each as a ``mask_to_copper`` error:
the ring reaches past the opening and leaves copper beside it.

``DesignRules.same_net_pad_mask_clearance_mm`` turns on the mask twin of the
slit band in both A* via checks: the ring sits wholly inside its pad or keeps
that distance from the opening (the pad copper grown by
``solder_mask_margin_mm``). ``kct route`` resolves the distance from the
cited mask policy's advisory tier, so a seated ring is neither an error nor a
warning.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from kicad_tools.router.io import load_pcb_for_routing
from kicad_tools.router.rules import DesignRules
from kicad_tools.router.via_clearance import same_net_pad_mask_ring_clear

BACKENDS = [
    pytest.param(True, id="python"),
    pytest.param(
        False,
        id="cpp",
        marks=pytest.mark.requires_router_cpp,
    ),
]

# Board outline and R1.1's centre (sheet coordinates).
BX0, BY0, BX1, BY1 = 100.0, 100.0, 130.0, 116.0
PAD_X, PAD_Y = 104.0, 108.0
CLEARANCE = 0.15


def _pad(layer: str = "F.Cu", *, size: tuple[float, float] = (0.6, 0.6)) -> str:
    paste, mask = ("F.Paste", "F.Mask") if layer == "F.Cu" else ("B.Paste", "B.Mask")
    return (
        f'(pad "1" smd rect (at 0 0) (size {size[0]} {size[1]}) '
        f'(layers "{layer}" "{paste}" "{mask}") (net 1 "/SIG"))'
    )


def _fp(ref: str, uid: int, x: float, y: float, pads: str) -> str:
    return f"""  (footprint "Resistor_SMD:R_0603_1608Metric"
    (layer "F.Cu")
    (uuid "00000000-0000-0000-0000-0000000000{uid:02d}")
    (at {x} {y})
    (property "Reference" "{ref}" (at 0 -1.5 0) (layer "F.SilkS"))
    {pads}
  )
"""


def _board(left: str, right: str) -> str:
    """``/SIG`` from R1.1 on F.Cu to R2.1; a back-side destination needs a via."""
    return f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "/SIG")
  (gr_rect (start {BX0} {BY0}) (end {BX1} {BY1})
    (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
{_fp("R1", 10, PAD_X, PAD_Y, left)}{_fp("R2", 11, 126.0, PAD_Y, right)}
)
"""


#: Front-side source, back-side destination: the layer change falls at R1.1.
_CROSS_LAYER = _board(_pad(), _pad("B.Cu"))
#: A 1.0 x 1.6 mm source lands the stock via on its own pad's edge.
_WIDE_SOURCE = _board(_pad(size=(1.0, 1.6)), _pad("B.Cu"))


def _rules(mask: bool, **overrides) -> DesignRules:
    base: dict = {
        "grid_resolution": 0.1,
        "trace_width": 0.2,
        "trace_clearance": 0.15,
        "via_drill": 0.3,
        "via_diameter": 0.6,
        "via_clearance": 0.15,
        "same_net_pad_gap_band_edge_mm": 0.15,
        "same_net_pad_mask_clearance_mm": CLEARANCE if mask else None,
        "solder_mask_margin_mm": 0.0 if mask else None,
    }
    base.update(overrides)
    return DesignRules(**base)


def _load(tmp_path: Path, text: str, force_python: bool, rules: DesignRules, name="board"):
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(text)
    router, _net_map = load_pcb_for_routing(
        str(pcb),
        rules=rules,
        use_pcb_rules=False,
        validate_drc=False,
        force_python=force_python,
    )
    return router


def _route(router) -> list:
    router.route_all(suppress_no_timeout_warning=True)
    return list(router.routes)


def _ring_gap(via, pad_x: float, pad_y: float, half_w: float, half_h: float) -> float:
    """Copper gap between a via's annulus and a square pad of half-size."""
    dx = max(0.0, abs(via.x - pad_x) - half_w)
    dy = max(0.0, abs(via.y - pad_y) - half_h)
    return math.hypot(dx, dy) - via.diameter / 2


def _vias(routes):
    for route in routes:
        yield from route.vias


# ---------------------------------------------------------------------------
# The predicate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("y", "clear"),
    [
        (0.0, True),  # wholly inside the 1 mm pad
        (0.19, True),  # ring edge 0.01 inside the pad's face
        (0.21, False),  # ring crosses the face
        (0.5, False),  # centre on the face
        (0.9, False),  # 0.10 from the face: inside the band
        (0.95, True),  # exactly the clearance
        (1.2, True),
    ],
)
def test_ring_is_inside_or_clear_of_a_rect_pad(y: float, clear: bool) -> None:
    assert same_net_pad_mask_ring_clear(0.0, y, 0.3, 0.0, 0.0, 0.5, 0.5, 0.0, 0.0, CLEARANCE) is (
        clear
    )


def test_margin_grows_the_opening() -> None:
    kw = (0.3, 0.0, 0.0, 0.5, 0.5, 0.0)
    assert same_net_pad_mask_ring_clear(0.0, 0.95, *kw, 0.0, CLEARANCE)
    assert not same_net_pad_mask_ring_clear(0.0, 0.95, *kw, 0.05, CLEARANCE)
    assert same_net_pad_mask_ring_clear(0.0, 1.0, *kw, 0.05, CLEARANCE)


def test_rounded_corner_leaves_the_box_corner_clear() -> None:
    """A roundrect pad's square box corner is air: a ring there is clear."""
    radius = 0.15  # 0.25 rratio on the 0.6 mm side
    corner = (0.45, 0.45)  # outside the 0.85 x 0.85 copper core
    assert not same_net_pad_mask_ring_clear(
        *corner, 0.3, 0.0, 0.0, 0.5, 0.5, None, 0.0, CLEARANCE
    ), "the unknown radius keeps the conservative box corner"
    ring_to_corner = math.hypot(corner[0] - 0.35, corner[1] - 0.35) - radius
    assert same_net_pad_mask_ring_clear(
        *corner, 0.3, 0.0, 0.0, 0.5, 0.5, radius, 0.0, ring_to_corner - 0.3
    )
    assert not same_net_pad_mask_ring_clear(
        *corner, 0.3, 0.0, 0.0, 0.5, 0.5, radius, 0.0, ring_to_corner - 0.29
    )


# ---------------------------------------------------------------------------
# Both engines read the same rule
# ---------------------------------------------------------------------------


@pytest.mark.requires_router_cpp
def test_cpp_and_python_refuse_the_same_seats(tmp_path: Path) -> None:
    """Every cell round R1.1 gets one verdict on both engines: the C++ seat
    refusal is the Python predicate, negated."""
    off = _load(tmp_path, _CROSS_LAYER, False, _rules(False), "cpp-off")
    on = _load(tmp_path, _CROSS_LAYER, False, _rules(True), "cpp-on")
    py = _load(tmp_path, _CROSS_LAYER, True, _rules(True), "py-on")
    grid = on.grid
    cells = {
        grid.world_to_grid(PAD_X + 0.05 * i, PAD_Y + 0.05 * j)
        for i in range(-26, 27)
        for j in range(-26, 27)
    }
    checked = refused = 0
    for gx, gy in sorted(cells):
        if off.router._impl.is_via_blocked(gx, gy, 1, True, 0):
            continue  # another rule already refuses this seat
        wx, wy = grid.grid_to_world(gx, gy)
        expected = same_net_pad_mask_ring_clear(
            wx, wy, 0.3, PAD_X, PAD_Y, 0.3, 0.3, 0.0, 0.0, CLEARANCE
        )
        assert on.router._impl.is_via_blocked(gx, gy, 1, True, 0) is (not expected), (gx, gy)
        assert py.router._own_pad_mask_clear(gx, gy, 1) is expected, (gx, gy)
        checked += 1
        refused += not expected
    assert checked > 400
    assert refused > 100


@pytest.mark.requires_router_cpp
def test_another_net_is_not_governed(tmp_path: Path) -> None:
    """The guard is own-net: on a seat it refuses for /SIG it changes no
    verdict for a foreign net (clearance already governs that one)."""
    off = _load(tmp_path, _CROSS_LAYER, False, _rules(False), "off")
    on = _load(tmp_path, _CROSS_LAYER, False, _rules(True), "on")
    grid = on.grid
    governed = 0
    for i in range(-14, 15):
        for j in range(-14, 15):
            gx, gy = grid.world_to_grid(PAD_X + 0.05 * i, PAD_Y + 0.05 * j)
            if off.router._impl.is_via_blocked(gx, gy, 1, True, 0):
                continue
            if on.router._impl.is_via_blocked(gx, gy, 1, True, 0):
                governed += 1
                foreign = off.router._impl.is_via_blocked(gx, gy, 2, True, 0)
                assert on.router._impl.is_via_blocked(gx, gy, 2, True, 0) is foreign, (gx, gy)
    assert governed > 50


# ---------------------------------------------------------------------------
# Routing behaviour, both backends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("force_python", BACKENDS)
@pytest.mark.parametrize("text", [_CROSS_LAYER, _WIDE_SOURCE], ids=["cross-layer", "wide-source"])
def test_stock_route_seats_the_via_across_its_own_pad(
    tmp_path: Path, force_python: bool, text: str
) -> None:
    routes = _route(_load(tmp_path, text, force_python, _rules(False)))
    vias = list(_vias(routes))
    assert len(vias) == 1
    assert _ring_gap(vias[0], PAD_X, PAD_Y, 0.3, 0.3) < 0.0


@pytest.mark.parametrize("force_python", BACKENDS)
@pytest.mark.parametrize("text", [_CROSS_LAYER, _WIDE_SOURCE], ids=["cross-layer", "wide-source"])
def test_guarded_via_clears_the_opening_and_the_net_still_routes(
    tmp_path: Path, force_python: bool, text: str
) -> None:
    routes = _route(_load(tmp_path, text, force_python, _rules(True)))
    vias = list(_vias(routes))
    assert len(vias) == 1, "the layer change still needs exactly one via"
    assert _ring_gap(vias[0], PAD_X, PAD_Y, 0.3, 0.3) >= CLEARANCE


@pytest.mark.parametrize("force_python", BACKENDS)
def test_without_a_policy_the_route_is_unchanged(tmp_path: Path, force_python: bool) -> None:
    def copper(router) -> list:
        pieces = []
        for route in _route(router):
            for seg in route.segments:
                ends = sorted(
                    ((round(seg.x1, 4), round(seg.y1, 4)), (round(seg.x2, 4), round(seg.y2, 4)))
                )
                pieces.append((str(seg.layer), ends, round(seg.width, 4)))
            for via in route.vias:
                pieces.append(("via", round(via.x, 4), round(via.y, 4)))
        return pieces

    unset = copper(_load(tmp_path, _CROSS_LAYER, force_python, _rules(False), "unset"))
    zeroed = copper(
        _load(
            tmp_path,
            _CROSS_LAYER,
            force_python,
            _rules(True, same_net_pad_mask_clearance_mm=0.0),
            "zeroed",
        )
    )
    assert unset == zeroed


# ---------------------------------------------------------------------------
# The CLI resolves the policy distance
# ---------------------------------------------------------------------------


def test_cli_resolves_the_advisory_tier_and_needs_a_uniform_margin() -> None:
    from kicad_tools.cli.route_cmd import _resolve_route_mask_via_clearance

    assert _resolve_route_mask_via_clearance("jlcpcb", (0.09, 0.0)) == pytest.approx(0.15)
    assert _resolve_route_mask_via_clearance("jlcpcb", None) is None
    assert _resolve_route_mask_via_clearance(None, (0.09, 0.0)) is None
    assert _resolve_route_mask_via_clearance("no-such-fab", (0.09, 0.0)) is None


@pytest.mark.requires_router_cpp
def test_native_build_carries_the_guard() -> None:
    from kicad_tools.router import cpp_backend, router_cpp

    assert cpp_backend._REQUIRED_CPP_BUILD_VERSION >= 83
    assert router_cpp.BUILD_VERSION == cpp_backend._REQUIRED_CPP_BUILD_VERSION
    assert hasattr(router_cpp.DesignRules(), "same_net_pad_mask_clearance_mm")


# ---------------------------------------------------------------------------
# A pad turned 45 degrees: measured in its own frame, not its rotated AABB
# ---------------------------------------------------------------------------

_TURNED_PAD = (
    '(pad "1" smd rect (at 0 0 45) (size 2.4 0.8) (layers "F.Cu" "F.Paste" "F.Mask") '
    '(net 1 "/SIG"))'
)
_TURNED = _board(_TURNED_PAD, _pad("B.Cu"))


def _plotted_gap(wx: float, wy: float, ring: float) -> float:
    """Copper gap from a via ring to the 2.4 x 0.8 pad turned 45 degrees (plotted)."""
    from shapely import affinity
    from shapely.geometry import Point, box

    # The router's local frame is R(+rotation) applied to the offset from the
    # pad centre, so the pad's long axis lies along (cos, -sin) on the sheet.
    pad = affinity.rotate(
        box(PAD_X - 1.2, PAD_Y - 0.4, PAD_X + 1.2, PAD_Y + 0.4), -45, origin=(PAD_X, PAD_Y)
    )
    return Point(wx, wy).distance(pad) - ring


@pytest.mark.parametrize(
    ("dx", "dy", "clear"),
    [
        (0.6, 0.4, False),  # 0.007 mm from the opening: a mask_to_copper violation
        (1.0, 0.9, True),  # 0.6435 mm: clear
        (0.9, 1.0, True),  # 0.6435 mm: clear
    ],
)
def test_turned_pad_is_measured_in_its_own_frame(dx: float, dy: float, clear: bool) -> None:
    got = same_net_pad_mask_ring_clear(
        PAD_X + dx, PAD_Y + dy, 0.3, PAD_X, PAD_Y, 1.2, 0.4, 0.0, 0.0, 0.09, rotation_deg=45.0
    )
    assert got is clear
    gap = _plotted_gap(PAD_X + dx, PAD_Y + dy, 0.3)
    assert (gap >= 0.09) is clear


@pytest.mark.requires_router_cpp
def test_cpp_and_python_agree_on_a_turned_pad(tmp_path: Path) -> None:
    on = _load(tmp_path, _TURNED, False, _rules(True), "turned-cpp")
    py = _load(tmp_path, _TURNED, True, _rules(True), "turned-py")
    off = _load(tmp_path, _TURNED, False, _rules(False), "turned-off")
    grid = on.grid
    cells = {
        grid.world_to_grid(PAD_X + 0.1 * i, PAD_Y + 0.1 * j)
        for i in range(-20, 21)
        for j in range(-20, 21)
    }
    checked = 0
    for gx, gy in sorted(cells):
        if off.router._impl.is_via_blocked(gx, gy, 1, True, 0):
            continue
        wx, wy = grid.grid_to_world(gx, gy)
        pad = py.grid._pads[0]
        expected = same_net_pad_mask_ring_clear(
            wx, wy, 0.3, PAD_X, PAD_Y, 1.2, 0.4, 0.0, 0.0, CLEARANCE, rotation_deg=pad.rotation
        )
        assert on.router._impl.is_via_blocked(gx, gy, 1, True, 0) is (not expected), (gx, gy)
        assert py.router._own_pad_mask_clear(gx, gy, 1) is expected, (gx, gy)
        checked += 1
    assert checked > 100
