"""Single-link router used by the oracle completion loop (Issue #5785)."""

from __future__ import annotations

import pytest

shapely = pytest.importorskip("shapely")
from shapely.geometry import box  # noqa: E402

from kicad_tools.router.link_router import (  # noqa: E402
    LinkRouteRules,
    LinkTerminal,
    _BoardModel,
    _Item,
    _octilinear,
    _shortcut,
    net_components,
    padless_components,
    route_link,
)

RULES = LinkRouteRules(trace_width=0.2, clearance=0.2, via_size=0.6, via_drill=0.3, margin=2.0)


def _model(copper, items=(), fills=None) -> _BoardModel:
    return _BoardModel(
        copper=list(copper),
        items=list(items),
        drills=[],
        pad_geoms=[],
        fills=fills or {},
        outline=None,
    )


def _term(label, x, y, layer="F.Cu", half=0.4) -> LinkTerminal:
    return LinkTerminal(label, (x, y), {layer: box(x - half, y - half, x + half, y + half)})


class TestShortcut:
    def test_staircase_collapses_to_one_diagonal(self):
        stairs = [(0.0, 0.0), (0.05, 0.0), (0.05, 0.05), (0.1, 0.05), (0.1, 0.1)]
        # Octilinear only: the whole thing is the (0,0)-(0.1,0.1) diagonal.
        assert _shortcut(stairs, [], 0.1, None) == [(0.0, 0.0), (0.1, 0.1)]

    def test_blocked_shortcut_is_refused(self):
        pts = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
        wall = box(0.4, 0.4, 0.6, 0.6)  # sits on the diagonal, clear of both legs
        assert _shortcut(pts, [(wall, 0.1)], 0.0, None) == pts

    def test_endpoints_always_kept(self):
        pts = [(0.0, 0.0), (0.3, 0.1), (0.5, 0.5)]
        out = _shortcut(pts, [], 0.1, None)
        assert out[0] == pts[0] and out[-1] == pts[-1]

    @pytest.mark.parametrize(
        ("p", "q", "ok"),
        [
            ((0, 0), (1, 0), True),
            ((0, 0), (0, 2), True),
            ((0, 0), (2, 2), True),
            ((0, 0), (2, 1), False),
        ],
    )
    def test_octilinear(self, p, q, ok):
        assert _octilinear(p, q) is ok


class TestRouteLink:
    def test_straight_link_lands_on_centi_mm_inside_terminals(self):
        a, b = _term("a", 10.003, 10.0), _term("b", 14.0, 10.0)
        route = route_link(None, 1, "N", a, b, RULES, model=_model(["F.Cu", "B.Cu"]))
        assert route is not None and not route.vias
        for x1, y1, x2, y2, layer in route.segments:
            assert layer == "F.Cu"
            for v in (x1, y1, x2, y2):
                assert round(v, 2) == pytest.approx(v)  # exactly what the writer keeps
        (sx, sy, *_), (*_, ex, ey, _l) = route.segments[0], route.segments[-1]
        assert box(9.6, 9.6, 10.4, 10.4).contains(shapely.geometry.Point(sx, sy))
        assert box(13.6, 9.6, 14.4, 10.4).contains(shapely.geometry.Point(ex, ey))

    @pytest.mark.parametrize(("mask_gap", "lands_on_pad"), [(0.0, False), (0.09, True)])
    def test_wide_link_endpoint_beside_same_net_pad(self, mask_gap, lands_on_pad):
        # An island's existing track protrudes 0.20 mm beyond its pad. A wide
        # cap ending on that track would graze the opening beside the pad tip.
        land = box(10, 9.65, 10.30, 10.35)
        island = LinkTerminal(
            "island", (10.15, 10), {"F.Cu": land.union(box(10.15, 9.9, 10.50, 10.1))}
        )
        pad = _Item(1, {"F.Cu": land}, is_pad=True)
        rules = LinkRouteRules(trace_width=0.5, pad_entry_gap=mask_gap)
        route = route_link(
            None, 1, "GND", _term("start", 12, 10), island, rules, model=_model(["F.Cu"], [pad])
        )
        assert route is not None
        _, _, x, y, _ = route.segments[-1]
        assert land.contains(shapely.geometry.Point(x, y)) == lands_on_pad

    def test_foreign_wall_forces_detour_clear_of_it(self):
        wall = _Item(2, {"F.Cu": box(11.8, 8.0, 12.2, 12.0)})
        a, b = _term("a", 10.0, 10.0), _term("b", 14.0, 10.0)
        route = route_link(None, 1, "N", a, b, RULES, model=_model(["F.Cu", "B.Cu"], [wall]))
        assert route is not None
        assert route.vias  # the wall spans the F.Cu window: hop to B.Cu
        for x1, y1, x2, y2, layer in route.segments:
            if layer == "F.Cu":
                line = shapely.geometry.LineString([(x1, y1), (x2, y2)])
                assert line.distance(wall.layers["F.Cu"]) >= 0.2 + 0.1 - 1e-6

    #: Board 05's U2.29, in a bare model: the 1.0 mm land the mask opens,
    #: inside a 1.3 mm copper-only heat spreader.
    LAND = box(10.0, 8.0, 11.0, 12.0)
    SPREADER = box(9.85, 7.5, 11.15, 12.5)

    def _link_onto_the_stack(self, opened: bool):
        pads = [
            _Item(1, {"F.Cu": self.LAND}, is_pad=True, mask_layers=frozenset({"F.Cu"})),
            _Item(
                1, {"F.Cu": self.SPREADER}, is_pad=True, mask_layers=frozenset() if opened else None
            ),
        ]
        island = LinkTerminal("island", (10.5, 10), {"F.Cu": self.SPREADER})
        return route_link(
            None,
            1,
            "GND",
            _term("start", 14, 10),
            island,
            LinkRouteRules(trace_width=0.5, pad_entry_gap=0.09),
            model=_model(["F.Cu"], pads),
        )

    def test_wide_link_endpoint_off_the_spreader_margin(self):
        """Issue #9424: the margin is inside the pad's copper and beside its opening."""
        route = self._link_onto_the_stack(opened=True)
        assert route is not None
        _, _, x, y, _ = route.segments[-1]
        assert self.LAND.contains(shapely.geometry.Point(x, y))

    def test_model_without_mask_layers_keeps_the_old_landing(self):
        """Control: an item that does not say which copper opens the mask is all land."""
        route = self._link_onto_the_stack(opened=False)
        assert route is not None
        _, _, x, y, _ = route.segments[-1]
        assert self.SPREADER.contains(shapely.geometry.Point(x, y))
        assert not self.LAND.contains(shapely.geometry.Point(x, y))

    @pytest.mark.parametrize("side", ["F.Cu", "B.Cu"])
    def test_pad_on_one_copper_layer_of_a_two_layer_model(self, side):
        """Issue #9424: a pad's mask lookup never indexes copper it does not have.

        A one-sided pad with the default ``mask_layers`` (``None``) used to pass
        the mask test on the opposite copper layer and then index geometry the
        pad lacks (``KeyError``).  Both copper layers are in the model.
        """
        pad = _Item(1, {side: self.SPREADER}, is_pad=True)
        island = LinkTerminal("island", (10.5, 10), {side: self.SPREADER})
        route = route_link(
            None,
            1,
            "GND",
            _term("start", 14, 10, layer=side),
            island,
            LinkRouteRules(trace_width=0.5, pad_entry_gap=0.09),
            model=_model(["F.Cu", "B.Cu"], [pad]),
        )
        assert route is not None
        assert {seg[4] for seg in route.segments} == {side}


class TestMaskLands:
    """Issue #9424: ``_build_model`` names the copper of each pad shape that opens the mask."""

    def _pads(self, tmp_path, text: str) -> list[_Item]:
        from kicad_tools.router.link_router import _build_model
        from kicad_tools.schema.pcb import PCB

        path = tmp_path / "lands.kicad_pcb"
        path.write_text(
            '(kicad_pcb (version 20240108) (generator "pcbnew")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "")\n  (net 1 "GND")\n'
            '  (footprint "Test:Lands" (layer "F.Cu") (at 120 110)\n'
            '    (property "Reference" "U1" (at 0 0) (layer "F.SilkS"))\n' + text + "  )\n)\n"
        )
        return [it for it in _build_model(PCB.load(str(path))).items if it.is_pad]

    def test_a_land_that_opens_the_mask_is_its_own_opening(self, tmp_path):
        (land,) = self._pads(
            tmp_path,
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n',
        )
        assert land.mask_layers == {"F.Cu"}

    @pytest.mark.parametrize("mask", ["*.Mask", "F&B.Mask"])
    def test_a_through_hole_pad_opens_both_sides(self, tmp_path, mask):
        (pad,) = self._pads(
            tmp_path,
            '(pad "2" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1) '
            f'(layers "*.Cu" "{mask}") (net 1 "GND"))\n',
        )
        assert pad.mask_layers == {"F.Cu", "B.Cu"}

    def test_the_spreader_of_a_pad_stack_opens_nothing(self, tmp_path):
        """Board 05's U2.29: a 3.4 mm copper-only rect around the 3.1 mm land the mask opens."""
        land, spreader, back = self._pads(
            tmp_path,
            '(pad "29" smd rect (at 0 0) (size 3.1 5.18) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
            '(pad "29" smd rect (at 0 0) (size 3.4 9.7) (layers "F.Cu") (net 1 "GND"))\n'
            '(pad "29" smd rect (at 0 0) (size 2.9 8.9) (layers "B.Cu") (net 1 "GND"))\n',
        )
        assert land.mask_layers == {"F.Cu"}
        assert spreader.mask_layers == frozenset()
        assert back.mask_layers == frozenset()

    def test_tented_barrel_inside_spreader_outside_central_mask(self, tmp_path):
        """Review of #10757: a via barrel joined to the opening through the spreader is tented."""
        central, spreader, barrel, distant = self._pads(
            tmp_path,
            '(pad "29" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
            '(pad "29" smd rect (at 0 0) (size 4 1.5) (layers "F.Cu") (net 1 "GND"))\n'
            '(pad "29" thru_hole circle (at 1.5 0) (size 0.5 0.5) (drill 0.25) '
            '(layers "*.Cu") (net 1 "GND"))\n'
            '(pad "29" smd rect (at 5 0) (size 1 1) (layers "F.Cu") (net 1 "GND"))\n',
        )
        assert central.mask_layers == {"F.Cu"}
        assert spreader.mask_layers == frozenset()
        assert barrel.mask_layers == frozenset()
        assert distant.mask_layers == {"F.Cu"}

    def test_a_separately_exposed_land_ignores_a_distant_same_numbered_pad(self, tmp_path):
        """Issue #9424: a land exposed by its own unnumbered aperture keeps its keepout.

        A distant pad that merely shares the number must not turn the land's
        endpoint protection off (it is not part of the same physical stack).
        """
        land, far = self._pads(
            tmp_path,
            '(pad "1" smd rect (at 0 0) (size 0.3 0.7) (layers "F.Cu") (net 1 "GND"))\n'
            '(pad "" smd rect (at 0 0) (size 0.5 0.9) (layers "F.Mask"))\n'
            '(pad "1" smd rect (at 4 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n',
        )
        assert land.mask_layers == {"F.Cu"}
        assert far.mask_layers == {"F.Cu"}

    @pytest.mark.parametrize("aperture_number", ["", "1", "99"])
    def test_opposite_side_or_edge_touching_sibling_keeps_the_land(self, tmp_path, aperture_number):
        """Review of #10757: an aperture is judged on its own physical side.

        A coincident sibling that opens only the other side, or one that only
        touches the land's edge on the same side, must not switch the land's
        keepout off. The separate aperture physically exposes the land.
        """
        aperture = f'(pad "{aperture_number}" smd rect (at 0 0) (size 0.5 0.9) (layers "F.Mask"))\n'
        land = '(pad "1" smd rect (at 0 0) (size 0.3 0.7) (layers "F.Cu") (net 1 "GND"))\n'
        opposite = (
            '(pad "1" smd rect (at 0 0) (size 0.3 0.7) (layers "B.Cu" "B.Mask") (net 1 "GND"))\n'
        )
        touching = (
            '(pad "1" smd rect (at 0.3 0) (size 0.3 0.7) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
        )
        first, _ = self._pads(tmp_path, land + aperture + opposite)
        assert first.mask_layers == {"F.Cu"}
        first, _ = self._pads(tmp_path, land + aperture + touching)
        assert first.mask_layers == {"F.Cu"}

    def test_separate_aperture_also_exposes_a_spreader_on_the_open_side(self, tmp_path):
        central, spreader = self._pads(
            tmp_path,
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
            '(pad "1" smd rect (at 0 0) (size 4 1) (layers "F.Cu") (net 1 "GND"))\n'
            '(pad "99" smd rect (at 1.5 0) (size 0.4 0.4) (layers "F.Mask"))\n',
        )
        assert central.mask_layers == spreader.mask_layers == {"F.Cu"}

    @pytest.mark.parametrize("mode", ["front_inner_back", "custom"])
    @pytest.mark.parametrize("x,exposed", [(0, True), (0.5, False), (0.7, False)])
    def test_aperture_uses_the_copper_land_on_its_side(self, tmp_path, mode, x, exposed):
        (land,) = self._pads(
            tmp_path,
            '(pad "1" thru_hole rect (at 0 0) (size 2 2) (drill 0.2) '
            '(layers "*.Cu" "F.Mask") (net 1 "GND") '
            f'(padstack (mode {mode}) (layer "B.Cu" (shape rect) (size 0.6 0.6))))\n'
            f'(pad "" smd rect (at {x} 0) (size 0.4 0.4) (layers "B.Mask"))\n',
        )
        assert land.mask_layers == ({"F.Cu", "B.Cu"} if exposed else {"F.Cu"})

    def test_a_bare_copper_land_keeps_its_copper(self, tmp_path):
        """Control: no shape of the pad opens a mask, so its copper stays the land, as before."""
        (pad,) = self._pads(
            tmp_path, '(pad "3" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "GND"))\n'
        )
        assert pad.mask_layers == {"F.Cu"}

    def test_no_track_runs_along_a_plane_layer(self):
        plane = {"In1.Cu": [(9, box(0, 0, 40, 40))]}  # foreign pour on In1
        wall = _Item(2, {"F.Cu": box(11.8, 0.0, 12.2, 40.0), "B.Cu": box(11.8, 0.0, 12.2, 40.0)})
        a, b = _term("a", 10.0, 10.0), _term("b", 14.0, 10.0)
        model = _model(["F.Cu", "In1.Cu", "B.Cu"], [wall], plane)
        route = route_link(None, 1, "N", a, b, RULES, model=model)
        # F.Cu and B.Cu are walled; In1 is a plane layer: no legal route.
        assert route is None

    def test_unreachable_returns_none(self):
        ring = [
            _Item(2, {"F.Cu": box(12.0, 8.0, 12.4, 12.0), "B.Cu": box(12.0, 8.0, 12.4, 12.0)}),
        ]
        a, b = _term("a", 10.0, 10.0), _term("b", 14.0, 10.0)
        tight = LinkRouteRules(margin=0.5)
        assert route_link(None, 1, "N", a, b, tight, model=_model(["F.Cu", "B.Cu"], ring)) is None


def _edge_gap(route, geom, layer="F.Cu") -> float:
    """Smallest copper-edge gap between ``route``'s tracks on ``layer`` and ``geom``."""
    gaps = [
        shapely.geometry.LineString([(x1, y1), (x2, y2)]).buffer(route.width / 2).distance(geom)
        for x1, y1, x2, y2, lyr in route.segments
        if lyr == layer
    ]
    return min(gaps) if gaps else float("inf")


class TestPerNetClearance:
    """Issue #6374: a link keeps each neighbour's class clearance, not one scalar."""

    # A foreign pad whose edge sits 0.17 mm off the straight corridor's copper
    # edge: legal at 0.15 mm, illegal at a 0.2 mm class clearance.
    PAD = box(11.5, 10.0 + 0.1 + 0.17, 12.5, 11.0)

    def _route(self, rules, items):
        a, b = _term("a", 10.0, 10.0), _term("b", 14.0, 10.0)
        return route_link(None, 1, "GND", a, b, rules, model=_model(["F.Cu"], items))

    def test_default_scalar_passes_at_the_floor(self):
        rules = LinkRouteRules(trace_width=0.2, clearance=0.15, margin=2.0)
        route = self._route(rules, [_Item(2, {"F.Cu": self.PAD}, True)])
        assert route is not None
        gap = _edge_gap(route, self.PAD)
        assert 0.15 - 1e-6 <= gap < 0.2  # the straight corridor, as before

    def test_neighbour_class_clearance_is_kept(self):
        rules = LinkRouteRules(
            trace_width=0.2, clearance=0.15, margin=2.0, clearance_by_net={2: 0.2}
        )
        route = self._route(rules, [_Item(2, {"F.Cu": self.PAD}, True)])
        assert route is not None
        assert _edge_gap(route, self.PAD) >= 0.2 - 1e-6

    def test_classless_third_net_keeps_only_the_floor(self):
        # Net 2 demands 0.2; net 3 (no class entry) only the 0.15 floor.
        other = box(11.5, 10.0 - 0.1 - 0.17 - 0.73, 12.5, 10.0 - 0.1 - 0.17)
        rules = LinkRouteRules(
            trace_width=0.2, clearance=0.15, margin=2.0, clearance_by_net={2: 0.2}
        )
        items = [_Item(2, {"F.Cu": self.PAD}, True), _Item(3, {"F.Cu": other}, True)]
        route = self._route(rules, items)
        assert route is not None
        assert _edge_gap(route, self.PAD) >= 0.2 - 1e-6
        gap3 = _edge_gap(route, other)
        assert 0.15 - 1e-6 <= gap3 < 0.2  # pushed toward the classless net

    def test_floor_wins_over_a_smaller_class(self):
        rules = LinkRouteRules(clearance=0.2, clearance_by_net={2: 0.1})
        assert rules.clearance_for(2) == 0.2
        assert rules.clearance_for(99) == 0.2
        assert LinkRouteRules(clearance=0.15).clearance_for(2) == 0.15

    def test_none_map_is_byte_identical_to_an_empty_one(self):
        items = [_Item(2, {"F.Cu": self.PAD}, True)]
        plain = self._route(LinkRouteRules(clearance=0.15, margin=2.0), items)
        empty = self._route(LinkRouteRules(clearance=0.15, margin=2.0, clearance_by_net={}), items)
        assert plain is not None and empty is not None
        assert plain.segments == empty.segments and plain.vias == empty.vias


class TestPadlessComponents:
    def test_pad_bearing_island_is_not_floating(self):
        pad = _Item(1, {"F.Cu": box(0, 0, 1, 1)}, True)
        model = _model(
            ["F.Cu"],
            [pad],
            {"F.Cu": [(1, box(0.5, 0.5, 3, 3)), (1, box(20, 20, 24, 24))]},
        )
        comps = net_components(model, 1)
        assert len(comps) == 2
        floating = padless_components(model, 1, comps)
        assert len(floating) == 1
        assert floating[0]["F.Cu"].bounds == (20.0, 20.0, 24.0, 24.0)


class TestDegenerateSegmentCommitCheck:
    """Issue #8417: a start == end segment is a disc of the trace width."""

    @staticmethod
    def _route(x: float, y: float):
        from kicad_tools.router.link_router import LinkRoute

        r = LinkRoute(net_number=1, net_name="A", width=0.2, via_size=0.6, via_drill=0.3)
        r.segments.append((x, y, x, y, "F.Cu"))
        return r

    @staticmethod
    def _foreign():
        from shapely.geometry import LineString

        # Net B: 45-degree track, buffered by its half width, 0.2 mm clearance.
        return {"F.Cu": [(LineString([(0, 0), (4, 4)]).buffer(0.1), 0.2)]}

    def test_degenerate_segment_on_foreign_track_rejected(self):
        from kicad_tools.router.link_router import _route_violates_foreign

        assert _route_violates_foreign(self._route(2.0, 2.0), self._foreign(), 0.1)

    def test_degenerate_segment_inside_clearance_rejected(self):
        from kicad_tools.router.link_router import _route_violates_foreign

        assert _route_violates_foreign(self._route(2.0, 2.2), self._foreign(), 0.1)

    def test_degenerate_segment_clear_of_foreign_accepted(self):
        from kicad_tools.router.link_router import _route_violates_foreign

        assert not _route_violates_foreign(self._route(2.0, 4.0), self._foreign(), 0.1)

    def test_no_foreign_copper_accepted(self):
        from kicad_tools.router.link_router import _route_violates_foreign

        assert not _route_violates_foreign(self._route(2.0, 2.0), {}, 0.1)


class TestSubResolutionSliverNotWritten:
    """Issue #8495: a sliver that rounds to start == end must not be written."""

    @staticmethod
    def _written(segments, origin=(0.0, 0.0)):
        from kicad_tools.router.link_router import LinkRoute, _append_route_nodes

        r = LinkRoute(net_number=1, net_name="A", width=0.2, via_size=0.6, via_drill=0.3)
        r.segments.extend(segments)
        doc: list = []
        _append_route_nodes(doc, r, origin)
        return doc

    def test_sliver_dropped(self):
        assert self._written([(188.981, 69.0, 188.984, 69.002, "F.Cu")]) == []

    def test_sliver_dropped_with_origin(self):
        assert self._written([(8.981, 9.0, 8.984, 9.002, "F.Cu")], origin=(180.0, 60.0)) == []

    def test_genuine_short_segment_kept(self):
        assert len(self._written([(188.98, 69.0, 189.0, 69.0, "F.Cu")])) == 1
        assert len(self._written([(188.98, 69.0, 188.99, 69.0, "F.Cu")])) == 1


def test_plane_corridor_allows_vias_from_external_endpoints():
    from kicad_tools.router.link_router import PlaneCorridor

    layer = "In1.Cu"
    corridor = PlaneCorridor(layer, 11, 9.8, 13, 10.2)
    # Only the outer layers have a wall. The pour is remote from the
    # rectangle, so even an entirely copper-free corridor requires opt-in.
    wall = _Item(2, {l: box(11.9, 0, 12.1, 20) for l in ("F.Cu", "B.Cu")})
    model = _model(["F.Cu", layer, "B.Cu"], [wall], {layer: [(2, box(2, 2, 5, 5))]})
    a, b = _term("a", 10, 10), _term("b", 14, 10)
    route = route_link(None, 1, "SIG", a, b, RULES, model=model, plane_corridor=corridor)
    assert route is not None and len(route.vias) == 2
    assert any(s[-1] == layer for s in route.segments)
    assert corridor.covers_route(route)
    # The inner-layer wall could be bypassed on the open grid, but that
    # detour would take the track outside the authorized strip.
    model.items.append(_Item(3, {layer: box(11.9, 9.6, 12.1, 10.4)}))
    assert route_link(None, 1, "SIG", a, b, RULES, model=model, plane_corridor=corridor) is None
