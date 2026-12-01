"""Same-net routes share copper once (Issue #9424).

Several connections of one net can leave the same pad.  The pathfinder
routes each on its own, so the shared escape leg is drawn once per
connection, and the trace optimizer's pad-entry straightening and via
minimisation then align those copies on one line -- the copper ``kct
check`` reports as ``redundant_copper_covered`` (8 warnings on board 05's
unattended seed-42 route), with a 45-degree branch off the shared trunk
that ``sharp_trace_corner`` reports as an acute 3-way junction.

The geometry below is that route's RESET pad U1.29 at (160.1, 95.838)
translated to (10, 10): three connections leave the pad north along its
axis, one turns north-west, one continues to R5.2 and the third turns
45 degrees to its via.
"""

from __future__ import annotations

import pytest

from kicad_tools.router.core import Autorouter
from kicad_tools.router.layers import Layer
from kicad_tools.router.optimizer.sibling import (
    authored_pour_regions,
    plan_same_net_reconcile,
    reconcile_same_net_routes,
)
from kicad_tools.router.primitives import Pad, Route, Segment, Via

NET = 7
NAME = "RESET"
PAD = (10.0, 10.0)
SPLIT = (10.77, 8.447)  # the via the 45-degree branch ends in
FOOT = (10.0, 8.447)  # its perpendicular foot on the trunk


def _seg(a, b, width=0.2, net=NET, name=NAME, layer=Layer.F_CU) -> Segment:
    return Segment(
        x1=a[0], y1=a[1], x2=b[0], y2=b[1], width=width, layer=layer, net=net, net_name=name
    )


def _via(p, net=NET, name=NAME, diameter=0.6) -> Via:
    return Via(
        x=p[0],
        y=p[1],
        drill=0.3,
        diameter=diameter,
        layers=(Layer.F_CU, Layer.B_CU),
        net=net,
        net_name=name,
    )


def _route(segments, vias=(), net=NET, name=NAME) -> Route:
    return Route(net=net, net_name=name, segments=list(segments), vias=list(vias))


def _coords(segments) -> list[tuple[float, float, float, float]]:
    return [(round(s.x1, 3), round(s.y1, 3), round(s.x2, 3), round(s.y2, 3)) for s in segments]


def _pad_route() -> Route:
    """U1.29 -> R5.2: the trunk the other two connections run along."""
    return _route([_seg(PAD, (10.0, 4.474)), _seg((10.0, 4.474), (11.312, 3.162))])


def _west_route() -> Route:
    """U1.29 -> U3.3: leaves the trunk 0.698 mm from the pad centre."""
    return _route([_seg(PAD, (10.0, 9.302)), _seg((10.0, 9.302), (9.0, 8.302))])


def _via_route() -> Route:
    """U1.29 -> its via: the 45-degree branch that makes the acute junction."""
    return _route([_seg(PAD, (10.0, 9.217)), _seg((10.0, 9.217), SPLIT)], vias=[_via(SPLIT)])


def _segments(plan, index: int, route: Route) -> list[Segment]:
    return plan.rewrites.get(index, route.segments)


#: U1.29 itself: 0.55 x 1.475 mm, so its inscribed circle stops 0.275 mm from
#: the centre and the junction 0.783 mm up the trunk is not under it.
_PAD = Pad(x=PAD[0], y=PAD[1], width=0.55, height=1.475, net=NET, net_name=NAME, layer=Layer.F_CU)


def _plan(routes, pads=None, **kwargs):
    return plan_same_net_reconcile(routes, pads=[_PAD] if pads is None else pads, **kwargs)


class TestCoveredLegIsKeptOnce:
    def test_trunk_takes_the_shared_pad_escape(self):
        trunk, west, via = _pad_route(), _west_route(), _via_route()
        plan = _plan([trunk, west, via])

        # The longest leg keeps the whole escape; the copies inside it go.
        assert _segments(plan, 0, trunk) == trunk.segments
        assert _coords(_segments(plan, 1, west)) == [(10.0, 9.302, 9.0, 8.302)]
        assert _coords(_segments(plan, 2, via)) == [(10.0, 9.217, *SPLIT)]
        assert (plan.dropped, plan.trimmed, plan.squared) == (2, 0, 0)

    def test_order_of_the_routes_does_not_decide_the_keeper(self):
        trunk, west, via = _pad_route(), _west_route(), _via_route()
        plan = _plan([via, west, trunk])

        assert _segments(plan, 2, trunk) == trunk.segments
        assert len(_segments(plan, 0, via)) == 1
        assert len(_segments(plan, 1, west)) == 1

    def test_a_narrower_leg_is_not_covered(self):
        trunk = _pad_route()
        thick = _route(
            [_seg(PAD, (10.0, 9.302), width=0.5), _seg((10.0, 9.302), (9.0, 8.302), width=0.5)]
        )
        plan = _plan([trunk, thick])

        # Dropping the wider copy would remove copper.
        assert plan.rewrites == {}

    def test_a_reportable_offset_does_not_remove_exposed_copper(self):
        trunk = _pad_route()
        offset = _route([_seg((10.0005, 10.0), (10.0005, 9.302))])
        assert _plan([trunk, offset]).rewrites == {}

    def test_another_net_or_layer_is_not_a_keeper(self):
        trunk = _pad_route()
        other_net = _west_route()
        for seg in other_net.segments:
            seg.net, seg.net_name = 8, "RUN"
        other_layer = _route([_seg(PAD, (10.0, 9.302), layer=Layer.B_CU)])
        plan = _plan([trunk, other_net, other_layer])

        assert plan.rewrites == {}

    def test_equal_length_copies_are_the_duplicate_dedupe_s_business(self):
        first = _route([_seg(PAD, (10.0, 9.302))])
        second = _route([_seg(PAD, (10.0, 9.302))])
        plan = _plan([first, second])

        assert plan.rewrites == {}

    def test_fixed_copper_shelters_a_route_leg_and_is_never_rewritten(self):
        fixed = _route([_seg(PAD, (10.0, 4.474))])
        west = _west_route()
        plan = _plan([west], fixed=[fixed])

        assert _coords(plan.rewrites[0]) == [(10.0, 9.302, 9.0, 8.302)]
        assert fixed.segments[0].x2 == PAD[0] and fixed.segments[0].y2 == 4.474

    def test_a_wider_leg_over_narrower_fixed_copper_stays(self):
        fixed = _route([_seg(PAD, (10.0, 9.302))])
        thick = _route(
            [_seg(PAD, (10.0, 9.302), width=0.5), _seg((10.0, 9.302), (9.0, 8.302), width=0.5)]
        )
        plan = _plan([thick], fixed=[fixed])

        # Dropping the wider copy would remove copper.
        assert plan.rewrites == {}

    def test_a_skipped_net_passes_through_untouched(self):
        trunk, west = _pad_route(), _west_route()
        plan = _plan([trunk, west], skip_nets={NET})

        assert plan.rewrites == {}


class TestDeadTipBeyondAVia:
    """The board's RESET B.Cu pair at (170.49, 75.305): a 1.365 mm leg under a
    9.36 mm leg that runs on through a via to the short leg's free end."""

    def _routes(self):
        short = _route(
            [
                _seg((10.0, 5.0), (10.0, 6.365), layer=Layer.B_CU),
                _seg((10.0, 6.365), (10.0, 15.805)),
            ],
            vias=[_via((10.0, 6.365))],
        )
        long_ = _route([_seg((10.0, 14.36), (10.0, 5.0), layer=Layer.B_CU)])
        return short, long_

    def test_the_long_leg_stops_at_the_via(self):
        short, long_ = self._routes()
        plan = _plan([short, long_])

        assert _coords(_segments(plan, 0, short)) == [(10.0, 6.365, 10.0, 15.805)]
        assert _coords(_segments(plan, 1, long_)) == [(10.0, 14.36, 10.0, 6.365)]
        assert (plan.dropped, plan.trimmed) == (1, 1)

    def test_without_a_via_to_stop_at_the_pair_stays(self):
        short, long_ = self._routes()
        short.vias.clear()
        plan = _plan([short, long_])

        assert plan.rewrites == {}

    def test_a_shared_end_on_a_pad_needs_no_trim(self):
        short, long_ = self._routes()
        short.vias.clear()
        pad = Pad(x=10.0, y=5.0, width=1.0, height=1.0, net=NET, net_name=NAME, layer=Layer.B_CU)
        plan = _plan([short, long_], pads=[pad])

        assert _segments(plan, 0, short) == short.segments[1:]
        assert _segments(plan, 1, long_) == long_.segments

    def test_contact_near_a_via_must_touch_the_retained_barrel(self):
        short, long_ = self._routes()
        adjacent = _route([_seg((10.199, 6.015), (12.0, 6.015), layer=Layer.B_CU)])

        plan = _plan([short, long_, adjacent])

        assert plan.rewrites == {}

    def test_a_pad_corner_contacts_the_tip_beyond_its_inscribed_circle(self):
        short, long_ = self._routes()
        pad = Pad(
            x=10.45,
            y=4.55,
            width=1.0,
            height=1.0,
            shape="rect",
            net=NET,
            net_name=NAME,
            layer=Layer.B_CU,
        )

        plan = _plan([short, long_], pads=[pad])

        assert plan.trimmed == 0
        assert _segments(plan, 1, long_) == long_.segments

    @pytest.mark.parametrize(
        ("layer", "left", "expected_trims"),
        [("B.Cu", 9, 0), ("F.Cu", 9, 1), ("B.Cu", 14, 1)],
    )
    def test_zone_contact_uses_its_net_layer_and_sheet_position(
        self, tmp_path, layer, left, expected_trims
    ):
        from kicad_tools.schema.pcb import PCB

        # A clipped copy on a board with a nonzero origin must use sheet coordinates.
        # The footprint rule area is independent of the board-level copper pour.
        path = tmp_path / "zone.kicad_pcb"
        path.write_text(
            "(kicad_pcb (version 20240108) (generator pcbnew) "
            '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
            '(net 0 "") (net 7 "RESET") '
            "(gr_rect (start 3 1) (end 30 25) (stroke (width 0.1) (type solid)) "
            '(fill none) (layer "Edge.Cuts")) '
            '(footprint "Test" (layer "F.Cu") (at 20 20) '
            '(zone (net 0) (layer "F.Cu") (keepout (tracks not_allowed)) '
            "(polygon (pts (xy 0 0) (xy 1 0) (xy 0 1))))) "
            f'(zone (net 7) (net_name "RESET") (layer "{layer}") '
            f"(polygon (pts (xy {left} 4) (xy {left + 2} 4) "
            f"(xy {left + 2} 5.3) (xy {left} 5.3)))))"
        )
        regions = authored_pour_regions(PCB.load(path), {NAME: NET})
        short, long_ = self._routes()
        plan = _plan([short, long_], pads=[], fixed_regions=regions)
        assert plan.dropped == expected_trims
        assert plan.trimmed == expected_trims

    @pytest.mark.parametrize(
        ("kind", "net", "layer", "expected"),
        [
            ("arc", NET, "B.Cu", 0),
            ("arc", NET + 1, "B.Cu", 1),
            ("arc", NET, "F.Cu", 1),
            ("footprint", 0, "B.Cu", 0),
        ],
    )
    def test_retained_copper_can_be_the_only_contact_on_the_tail(self, kind, net, layer, expected):
        from shapely.geometry import box

        router = Autorouter(width=24.0, height=20.0)
        short, long_ = self._routes()
        for route in (short, long_):
            router.grid.mark_route(route)
            router.routes.append(route)
        contact = box(9.5, 5.1, 10.1, 5.3)
        if kind == "arc":
            router.grid.authored_arc_copper = {layer: [(net, contact)]}
        else:
            router.grid.authored_footprint_poly_copper = {layer: [contact]}

        plan = reconcile_same_net_routes(router)

        assert plan.trimmed == expected
        assert plan.dropped == expected

    def test_a_branch_joined_to_the_tail_keeps_it(self):
        short, long_ = self._routes()
        join = _route([_seg((10.0, 5.6), (12.0, 5.6), layer=Layer.B_CU)])
        plan = _plan([short, long_, join])

        assert plan.rewrites == {}

    def test_a_fixed_keeper_cannot_be_trimmed_so_nothing_is_dropped(self):
        short, _ = self._routes()
        fixed = _route([_seg((10.0, 14.36), (10.0, 5.0), layer=Layer.B_CU)])
        plan = _plan([short], fixed=[fixed])

        assert plan.rewrites == {}


class TestAcuteBranchEntersItsViaSquarely:
    def test_the_diagonal_becomes_a_perpendicular_entry(self):
        trunk, via = _pad_route(), _via_route()
        plan = _plan([trunk, via], validate=lambda old, new, kept: True)

        assert _coords(_segments(plan, 1, via)) == [(FOOT[0], FOOT[1], SPLIT[0], SPLIT[1])]
        assert plan.squared == 1
        assert via.vias == [_via(SPLIT)]

    def test_the_trunk_is_untouched(self):
        trunk, via = _pad_route(), _via_route()
        plan = _plan([trunk, via], validate=lambda old, new, kept: True)

        assert _segments(plan, 0, trunk) == trunk.segments

    def test_without_the_clearance_gates_the_diagonal_stays(self):
        trunk, via = _pad_route(), _via_route()
        plan = _plan([trunk, via])

        assert _coords(_segments(plan, 1, via)) == [(10.0, 9.217, *SPLIT)]
        assert plan.squared == 0

    def test_a_vetoed_entry_stays_a_diagonal(self):
        trunk, via = _pad_route(), _via_route()
        seen: list[tuple[Segment, Segment]] = []

        def veto(old, new, kept):
            seen.append((old, new))
            return False

        plan = _plan([trunk, via], validate=veto)

        assert _coords(_segments(plan, 1, via)) == [(10.0, 9.217, *SPLIT)]
        assert seen[0][0] is via.segments[1]
        assert [(s.start, s.end) for s in seen[0][1]] == [(FOOT, SPLIT)]

    def test_the_validator_sees_the_trunk_as_kept_copper(self):
        trunk, via = _pad_route(), _via_route()
        kept: list[list[Segment]] = []
        plan = _plan([trunk, via], validate=lambda old, new, keep: kept.append(list(keep)) or True)

        assert plan.squared == 1
        assert [s.start for s in kept[0]] == [PAD, (10.0, 4.474)]

    def test_a_branch_that_already_leaves_squarely_is_left_alone(self):
        trunk = _pad_route()
        square = _route(
            [_seg((10.0, 6.0), (12.0, 6.0)), _seg((12.0, 6.0), (14.0, 6.0))],
            vias=[_via((14.0, 6.0))],
        )
        # The branch starts on the trunk and runs east from there.
        square.segments[0] = _seg(FOOT, (12.0, FOOT[1]))
        square.segments[1] = _seg((12.0, FOOT[1]), (14.0, FOOT[1]))
        plan = _plan([trunk, square], validate=lambda old, new, kept: True)

        assert _segments(plan, 1, square) == square.segments

    def test_a_junction_under_pad_copper_is_not_reported_so_not_rewritten(self):
        trunk, via = _pad_route(), _via_route()
        pad = Pad(x=10.0, y=9.0, width=1.0, height=1.0, net=NET, net_name=NAME, layer=Layer.F_CU)
        plan = _plan([trunk, via], pads=[_PAD, pad], validate=lambda old, new, kept: True)

        assert _coords(_segments(plan, 1, via)) == [(10.0, 9.217, *SPLIT)]
        assert plan.squared == 0

    def test_a_third_branch_on_the_diagonal_body_refuses_the_rewrite(self):
        trunk, via = _pad_route(), _via_route()
        # A stub that meets the diagonal half-way and nothing else.
        mid = (10.25, 8.967)
        stub = _route([_seg(mid, (12.25, 8.967))])
        plan = _plan([trunk, via, stub], validate=lambda old, new, kept: True)

        assert _coords(_segments(plan, 1, via)) == [(10.0, 9.217, *SPLIT)]
        assert plan.squared == 0

    def test_a_foot_off_the_trunk_is_no_via_entry(self):
        # The via's perpendicular foot lies past the trunk's end, so the branch
        # does not become one perpendicular leg; it may still be squared as a tap.
        trunk = _route([_seg(PAD, (10.0, 8.6))])  # ends above the via's level
        via = _via_route()
        plan = _plan([trunk, via], validate=lambda old, new, kept: True)

        assert plan.rewrites.get(1) != [(FOOT[0], FOOT[1], SPLIT[0], SPLIT[1])]
        assert _coords(_segments(plan, 1, via)) == [
            (10.0, 9.017, 10.2, 9.017),
            (10.2, 9.017, 10.77, 8.447),
        ]


#: Board 05's VM junction at (121.8, 81.0) translated to (20, 20): two
#: connections leave it south-west along one diagonal; the optimizer slid each
#: jog into the corner, so the second connection's vertical leg taps the first
#: connection's longer diagonal 0.735 mm before its end.
JOIN = (20.0, 20.0)
TAP = (18.445, 21.555)
TIP = (17.925, 22.075)
FAR = (18.445, 32.635)
FOOT_TAP = (18.3037, 21.6963)
CORNER = (18.445, 21.8378)


def _join_route() -> Route:
    """The connection that leaves the junction north-east; it stays."""
    return _route([_seg(JOIN, (24.0, 24.0))])


def _trunk_route() -> Route:
    return _route([_seg(JOIN, TIP), _seg(TIP, (17.925, 30.295))])


def _tap_route() -> Route:
    return _route([_seg(JOIN, TAP), _seg(TAP, FAR)])


def _board(tmp_path, *items: Segment | Via):
    from kicad_tools.schema.pcb import PCB

    path = tmp_path / "vm.kicad_pcb"
    path.write_text(
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        f'  (net 0 "") (net {NET} "{NAME}")\n' + "\n".join(item.to_sexp() for item in items) + ")\n"
    )
    return PCB.load(str(path))


def _corners(tmp_path, *legs: list[Segment]) -> list:
    from kicad_tools.validate.rules.sharp_trace_corner import SharpTraceCornerRule

    pcb = _board(tmp_path, *(seg for group in legs for seg in group))
    return SharpTraceCornerRule().check(pcb, None).violations


def _flat(points: list[tuple[float, ...]]) -> list[float]:
    return [c for point in points for c in point]


def _points(segments: list[Segment]) -> list[float]:
    return _flat([(s.x1, s.y1, s.x2, s.y2) for s in segments])


class TestViaBesideTheTrunkBend:
    """The two VM routes that leave C1.1 together on the unattended Board 05."""

    join = (8.300, 21.000)
    tap = (8.300, 25.440)
    bend = (8.300, 25.850)
    landing = (9.865, 27.005)
    foot = (9.660, 27.210)
    pad = Pad(x=join[0], y=join[1], width=1.2, height=1.2, net=NET, net_name=NAME, layer=Layer.F_CU)

    def routes(self):
        trunk = _route([_seg(self.join, self.bend), _seg(self.bend, (17.950, 35.500))])
        via = _route(
            [_seg(self.join, self.tap), _seg(self.landing, self.tap)], vias=[_via(self.landing)]
        )
        return trunk, via

    def test_via_meets_the_continuation_without_a_parallel_slit(self, tmp_path):
        from kicad_tools.validate.rules.physical_gap import check_physical_copper_gap

        trunk, via = self.routes()

        def gaps(legs):
            pcb = _board(tmp_path, *trunk.segments, *legs, *via.vias)
            return [
                v.actual_value
                for v in check_physical_copper_gap(pcb, 0.1016).violations
                if v.rule_id == "physical_copper_gap"
            ]

        before = gaps(via.segments)
        assert before and all(value == pytest.approx(0.08991, abs=1e-4) for value in before)
        plan = _plan([trunk, via], pads=[self.pad], validate=lambda old, new, kept: True)

        (entry,) = plan.rewrites[1]
        assert entry.start == pytest.approx(self.landing)
        assert entry.end == pytest.approx(self.foot)
        assert entry.width == via.segments[-1].width
        assert 0 not in plan.rewrites
        assert plan.dropped == plan.squared == 1
        assert gaps([entry]) == []

    @pytest.mark.parametrize(
        "control", ["narrow", "other-layer", "other-net", "disconnected", "small-via"]
    )
    def test_only_a_connected_full_width_continuation_under_the_via_qualifies(self, control):
        trunk, via = self.routes()
        continuation = trunk.segments[1]
        if control == "narrow":
            continuation.width = 0.15
        elif control == "other-layer":
            continuation.layer = Layer.B_CU
        elif control == "other-net":
            continuation.net += 1
        elif control == "disconnected":
            continuation.x1 += 0.5
            continuation.y1 += 0.5
        else:
            via.vias[0].diameter = 0.5
        plan = _plan([trunk, via], pads=[self.pad], validate=lambda old, new, kept: True)
        assert len(plan.rewrites[1]) == 2
        assert plan.squared == 1

    def test_contact_on_the_parallel_branch_survives(self):
        trunk, via = self.routes()
        tap = (9.1, 26.24)
        third = _route([_seg(tap, (11.1, 26.24))])
        plan = _plan([trunk, via, third], pads=[self.pad], validate=lambda old, new, kept: True)
        remainder, _stub = plan.rewrites[1]
        assert _coords([remainder]) == [(*self.landing, 8.5, 25.64)]
        assert 2 not in plan.rewrites

    def test_fabrication_veto_keeps_the_ordinary_squared_tap(self):
        trunk, via = self.routes()
        lengths = []

        def validate(old, new, kept):
            lengths.append(len(new))
            return len(new) == 2

        plan = _plan([trunk, via], pads=[self.pad], validate=validate)
        assert lengths == [1, 2]
        assert len(plan.rewrites[1]) == 2

    def test_an_earlier_squared_tap_keeps_its_attachment(self):
        from shapely.geometry import LineString, Point

        trunk, via = self.routes()
        tap = (8.95, 26.09)
        third = _route([_seg(self.tap, tap), _seg(tap, (11.0, 26.09))])
        plan = _plan([trunk, third, via], pads=[self.pad], validate=lambda old, new, kept: True)

        stub, _ = plan.rewrites[1]
        attachment = Point(stub.start)
        assert any(
            LineString([s.start, s.end]).distance(attachment) < 1e-6 for s in plan.rewrites[2]
        )


class TestAcuteStraightTapEntersSquarely:
    def _plan(self, routes, **kwargs):
        return _plan([_join_route(), *routes], pads=[], **kwargs)

    def test_the_tap_leaves_the_trunk_perpendicular(self):
        trunk, tap = _trunk_route(), _tap_route()
        plan = self._plan([trunk, tap], validate=lambda old, new, kept: True)

        stub, rest = plan.rewrites[2]
        assert _points([stub]) == pytest.approx([*FOOT_TAP, *CORNER], abs=1e-3)
        assert _points([rest]) == pytest.approx([*CORNER, *FAR], abs=1e-3)
        assert stub.x1 + stub.y1 == pytest.approx(JOIN[0] + JOIN[1], abs=1e-3)
        assert stub.x2 - stub.x1 == pytest.approx(stub.y2 - stub.y1, abs=1e-6)
        assert (plan.dropped, plan.squared) == (1, 1)
        assert 1 not in plan.rewrites

    def test_the_rule_passes_the_squared_tap_and_flagged_the_old_one(self, tmp_path):
        trunk, tap = _trunk_route(), _tap_route()
        join = _join_route().segments
        old = [*join, *trunk.segments, *tap.segments]
        assert [v.location for v in _corners(tmp_path, old)] == [TAP]

        plan = self._plan([trunk, tap], validate=lambda old, new, kept: True)
        assert _corners(tmp_path, join, trunk.segments, plan.rewrites[2]) == []

    @pytest.mark.parametrize("ends_in_via", [False, True])
    def test_a_long_branch_is_squared_however_it_ends(self, ends_in_via):
        # Board 05's branch ends in its own via 11 mm away: the via entry's
        # perpendicular foot falls off the 2.9 mm trunk, so the tap goes instead.
        tap = _tap_route()
        if ends_in_via:
            tap = _route(tap.segments, vias=[_via(FAR)])
        plan = self._plan([_trunk_route(), tap], validate=lambda old, new, kept: True)

        assert plan.squared == 1
        assert _points(plan.rewrites[2]) == pytest.approx(
            [*FOOT_TAP, *CORNER, *CORNER, *FAR], abs=1e-3
        )
        assert tap.vias == ([_via(FAR)] if ends_in_via else [])

    def test_without_the_clearance_gates_the_tap_stays(self):
        plan = self._plan([_trunk_route(), _tap_route()])

        assert plan.squared == 0
        # Only the covered escape leg goes.
        assert _coords(plan.rewrites[2]) == [(TAP[0], TAP[1], *FAR)]

    def test_a_vetoed_stub_keeps_the_tap(self):
        tap = _tap_route()
        seen: list[tuple[Segment, list[Segment]]] = []

        def veto(old, new, kept):
            seen.append((old, list(new)))
            return False

        plan = self._plan([_trunk_route(), tap], validate=veto)

        assert seen[0][0] is tap.segments[1]
        assert _points(seen[0][1]) == pytest.approx([*FOOT_TAP, *CORNER, *CORNER, *FAR], abs=1e-3)
        assert _coords(plan.rewrites[2]) == [(TAP[0], TAP[1], *FAR)]

    def test_the_validator_sees_the_trunk_as_kept_copper(self):
        kept: list[list[Segment]] = []
        plan = self._plan(
            [_trunk_route(), _tap_route()],
            validate=lambda old, new, keep: kept.append(list(keep)) or True,
        )

        assert plan.squared == 1
        assert [s.start for s in kept[0]] == [JOIN, JOIN, TIP]

    def test_a_tap_under_pad_copper_is_not_reported_so_not_rewritten(self):
        pad = Pad(
            x=TAP[0], y=TAP[1], width=1.0, height=1.0, net=NET, net_name=NAME, layer=Layer.F_CU
        )
        plan = _plan(
            [_join_route(), _trunk_route(), _tap_route()],
            pads=[pad],
            validate=lambda old, new, kept: True,
        )

        assert plan.squared == 0
        assert _coords(plan.rewrites[2]) == [(TAP[0], TAP[1], *FAR)]

    def test_a_route_that_shared_no_escape_leg_is_left_alone(self):
        lone = _route([_seg(TAP, FAR)])
        plan = self._plan([_trunk_route(), lone], validate=lambda old, new, kept: True)

        assert plan.squared == 0
        assert 2 not in plan.rewrites

    def test_a_branch_stored_far_end_first_writes_the_stub_last(self):
        tap = _route([_seg(JOIN, TAP), _seg(FAR, TAP)])
        plan = self._plan([_trunk_route(), tap], validate=lambda old, new, kept: True)

        assert _points(plan.rewrites[2]) == pytest.approx(
            [*FAR, *CORNER, *FOOT_TAP, *CORNER], abs=1e-3
        )

    def test_a_trunk_too_short_beyond_the_tap_refuses_the_rewrite(self):
        trunk = _route([_seg(JOIN, (18.35, 21.65)), _seg((18.35, 21.65), (18.35, 30.0))])
        plan = self._plan([trunk, _tap_route()], validate=lambda old, new, kept: True)

        assert plan.squared == 0
        assert _coords(plan.rewrites[2]) == [(TAP[0], TAP[1], *FAR)]

    @pytest.mark.parametrize("far_end_first", [False, True])
    def test_a_third_branch_on_the_removed_piece_refuses_the_rewrite(self, far_end_first):
        # A stub that meets the vertical leg inside the piece the rewrite removes.
        third = _route([_seg((16.0, 21.7), (18.445, 21.7))])
        tap = _route([_seg(JOIN, TAP), _seg(FAR, TAP) if far_end_first else _seg(TAP, FAR)])
        plan = self._plan([_trunk_route(), tap, third], validate=lambda o, n, k: True)

        assert plan.squared == 0


class TestReconcileRoutesOnTheRouter:
    def _router(self) -> Autorouter:
        router = Autorouter(width=40.0, height=40.0)
        router.add_component(
            "U1",
            [
                {
                    "number": "29",
                    "x": PAD[0],
                    "y": PAD[1],
                    "width": _PAD.width,
                    "height": _PAD.height,
                    "net": NET,
                    "net_name": NAME,
                    "layer": Layer.F_CU,
                }
            ],
        )
        for route in (_pad_route(), _west_route(), _via_route()):
            router.grid.mark_route(route)
            router.routes.append(route)
        return router

    @staticmethod
    def _geometries(routes) -> list[tuple[int, tuple]]:
        return sorted((r.net, tuple((s.x1, s.y1, s.x2, s.y2) for s in r.segments)) for r in routes)

    def test_routes_and_grid_agree_after_the_pass(self):
        router = self._router()
        trunk = router.routes[0]

        plan = reconcile_same_net_routes(router)

        assert plan.dropped == 2
        assert len(router.routes[1].segments) == 1
        assert len(router.routes[2].segments) == 1
        assert router.routes[0] is trunk
        assert self._geometries(router.routes) == self._geometries(router.grid.routes)
        for route in router.routes:
            for seg in route.segments:
                cells = router.grid._get_segment_cells(seg)
                assert cells, "a kept segment has no marked cell"
                for gx, gy, layer_idx in cells:
                    assert router.grid.grid[layer_idx][gy][gx].blocked

    def test_a_squared_tap_passes_the_optimizer_gates_and_the_grid(self):
        from kicad_tools.router.optimizer.collision import make_collision_checker
        from kicad_tools.router.optimizer.trace import TraceOptimizer

        router = Autorouter(width=40.0, height=40.0)
        routes = [_join_route(), _trunk_route(), _tap_route()]
        for route in routes:
            router.grid.mark_route(route)
            router.routes.append(route)
        optimizer = TraceOptimizer(collision_checker=make_collision_checker(router.grid))

        plan = reconcile_same_net_routes(router, optimizer)

        assert (plan.dropped, plan.squared) == (1, 1)
        assert _points(router.routes[2].segments) == pytest.approx(
            [*FOOT_TAP, *CORNER, *CORNER, *FAR], abs=1e-3
        )
        assert self._geometries(router.routes) == self._geometries(router.grid.routes)
        for route in router.routes:
            for seg in route.segments:
                assert router.grid._get_segment_cells(seg), "a written segment has no cell"

    def test_nothing_to_do_leaves_every_route_object_alone(self):
        router = self._router()
        before = list(router.routes)

        plan = reconcile_same_net_routes(router, skip_nets={NET})

        assert plan.rewrites == {}
        assert router.routes == before
