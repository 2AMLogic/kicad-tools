"""Tests for FootprintOutsideBoardRule placement validation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from unittest.mock import MagicMock

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.placement import (
    FootprintOutsideBoardRule,
    point_in_polygon,
)

# ---------------------------------------------------------------------------
# Helpers -- lightweight stand-ins for schema objects
# ---------------------------------------------------------------------------


@dataclass
class _FakeFootprint:
    reference: str
    position: tuple[float, float]
    layer: str = "F.Cu"
    rotation: float = 0.0
    pads: list = field(default_factory=list)


class _FakePCB:
    """Minimal PCB stub that provides the methods used by the rule."""

    def __init__(
        self,
        footprints: list[_FakeFootprint],
        outline_polygon: list[tuple[float, float]],
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
        board_origin: tuple[float, float] = (0.0, 0.0),
    ) -> None:
        self.footprints = footprints
        self.board_origin = board_origin
        self._outline_polygon = outline_polygon
        # Derive segments from consecutive polygon vertices if not given.
        if outline_segments is not None:
            self._outline_segments = outline_segments
        elif outline_polygon and len(outline_polygon) >= 3:
            segs = []
            for i in range(len(outline_polygon)):
                segs.append(
                    (
                        outline_polygon[i],
                        outline_polygon[(i + 1) % len(outline_polygon)],
                    )
                )
            self._outline_segments = segs
        else:
            self._outline_segments = []

    def get_board_outline_tessellated(self) -> tuple[list[tuple[float, float]], float]:
        return self._outline_polygon, 0.0

    def get_board_outline_segments(
        self,
    ) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        return self._outline_segments


# A simple 10x10 rectangle from (0,0) to (10,10)
_RECT_OUTLINE = [(0, 0), (10, 0), (10, 10), (0, 10)]

# Dummy design rules (unused by this rule but required by the interface)
_DUMMY_RULES = MagicMock()


# ---------------------------------------------------------------------------
# point_in_polygon unit tests
# ---------------------------------------------------------------------------


class TestPointInPolygon:
    """Direct tests for the ray-casting helper."""

    def test_inside_rectangle(self):
        assert point_in_polygon(5.0, 5.0, _RECT_OUTLINE) is True

    def test_outside_rectangle(self):
        assert point_in_polygon(15.0, 5.0, _RECT_OUTLINE) is False

    def test_outside_negative(self):
        assert point_in_polygon(-1.0, 5.0, _RECT_OUTLINE) is False

    def test_concave_polygon_inside(self):
        # L-shaped polygon (concave)
        polygon = [(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)]
        # Inside the bottom leg
        assert point_in_polygon(7.0, 2.0, polygon) is True
        # Inside the left leg
        assert point_in_polygon(2.0, 7.0, polygon) is True

    def test_concave_polygon_outside_notch(self):
        # Point in the concave "notch" of the L
        polygon = [(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)]
        assert point_in_polygon(7.0, 7.0, polygon) is False


# ---------------------------------------------------------------------------
# FootprintOutsideBoardRule tests
# ---------------------------------------------------------------------------


class TestFootprintOutsideBoardRule:
    """Tests for the DRC rule itself."""

    def test_all_footprints_inside(self):
        """No violations when all footprints are inside the board."""
        pcb = _FakePCB(
            footprints=[
                _FakeFootprint("U1", (5.0, 5.0)),
                _FakeFootprint("C1", (2.0, 3.0)),
            ],
            outline_polygon=_RECT_OUTLINE,
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 0
        assert results.rules_checked == 1

    def test_footprint_outside(self):
        """Violations reported for footprints outside the board."""
        pcb = _FakePCB(
            footprints=[
                _FakeFootprint("U1", (5.0, 5.0)),  # inside
                _FakeFootprint("R1", (15.0, 5.0)),  # outside
                _FakeFootprint("C1", (-5.0, 5.0)),  # outside
            ],
            outline_polygon=_RECT_OUTLINE,
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 2
        refs = {v.items[0] for v in results.violations}
        assert refs == {"R1", "C1"}
        for v in results.violations:
            assert v.rule_id == "footprint_outside_board"
            assert v.severity == "error"
            assert v.actual_value > 0

    def test_no_board_outline(self):
        """No violations and no crash when the board has no outline."""
        pcb = _FakePCB(
            footprints=[_FakeFootprint("U1", (5.0, 5.0))],
            outline_polygon=[],
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 0
        assert results.rules_checked == 1

    def test_degenerate_outline(self):
        """Fewer than 3 vertices -- treated as no outline."""
        pcb = _FakePCB(
            footprints=[_FakeFootprint("U1", (5.0, 5.0))],
            outline_polygon=[(0, 0), (10, 0)],
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 0
        assert results.rules_checked == 1

    def test_concave_outline(self):
        """Non-rectangular (concave) outline classifies correctly."""
        polygon = [(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)]
        pcb = _FakePCB(
            footprints=[
                _FakeFootprint("U1", (2.0, 2.0)),  # inside bottom leg
                _FakeFootprint("R1", (7.0, 7.0)),  # in the notch (outside)
            ],
            outline_polygon=polygon,
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 1
        assert results.violations[0].items == ("R1",)

    def test_violation_has_distance(self):
        """Violation message includes distance from board edge."""
        pcb = _FakePCB(
            footprints=[_FakeFootprint("R1", (15.0, 5.0))],
            outline_polygon=_RECT_OUTLINE,
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 1
        v = results.violations[0]
        # Distance from (15, 5) to nearest edge at x=10 should be 5.0
        assert v.actual_value == pytest.approx(5.0)
        assert "5.00mm" in v.message

    def test_nonzero_origin_footprints_inside(self):
        """With board-relative coordinates, footprints inside should pass.

        Simulates the scenario where get_board_outline() returns
        board-relative coordinates (0,0)-(10,10) and footprint positions
        are also board-relative. This is the post-fix behaviour.
        """
        pcb = _FakePCB(
            footprints=[
                _FakeFootprint("U1", (5.0, 5.0)),
                _FakeFootprint("J1", (1.5, 3.25)),
            ],
            outline_polygon=[(0, 0), (10, 0), (10, 10), (0, 10)],
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 0

    def test_nonzero_origin_footprint_outside_detected(self):
        """A footprint genuinely outside the board-relative outline is flagged."""
        pcb = _FakePCB(
            footprints=[
                _FakeFootprint("U1", (5.0, 5.0)),  # inside
                _FakeFootprint("R1", (-5.0, 5.0)),  # outside (negative x)
            ],
            outline_polygon=[(0, 0), (10, 0), (10, 10), (0, 10)],
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 1
        assert results.violations[0].items == ("R1",)

    def test_message_coordinates_are_sheet_absolute(self):
        """Message shows footprint.position + board_origin, matching the absolutized location."""
        from kicad_tools.validate.checker import DRCChecker

        pcb = _FakePCB(
            footprints=[_FakeFootprint("R1", (-5.0, 5.0))],
            outline_polygon=[(0, 0), (10, 0), (10, 10), (0, 10)],
            board_origin=(100.0, 50.0),
        )
        raw = FootprintOutsideBoardRule().check(pcb, _DUMMY_RULES)
        v = raw.violations[0]
        assert v.location == (-5.0, 5.0)  # board-relative until _absolutize
        assert "(95.00, 55.00)" in v.message

        checker = DRCChecker.__new__(DRCChecker)
        checker.pcb = pcb
        shifted = checker._absolutize(raw).violations[0]
        assert shifted.location == (95.0, 55.0)

    def test_no_footprints(self):
        """Empty footprint list produces no violations."""
        pcb = _FakePCB(
            footprints=[],
            outline_polygon=_RECT_OUTLINE,
        )
        rule = FootprintOutsideBoardRule()
        results = rule.check(pcb, _DUMMY_RULES)

        assert len(results.violations) == 0
        assert results.rules_checked == 1


# ---------------------------------------------------------------------------
# Issue #7224: footprint origins exactly on the outline are inside
# ---------------------------------------------------------------------------


class TestOriginOnBoundary7224:
    @pytest.mark.parametrize(
        "pos",
        [(5, 0), (0, 5), (5, 10), (10, 5), (0, 0), (10, 0), (10, 10), (0, 10)],
        ids=["bottom", "left", "top", "right", "v00", "v10", "v1010", "v010"],
    )
    @pytest.mark.parametrize("closed_ring", [False, True])
    def test_origin_on_edge_or_vertex_passes(self, pos, closed_ring):
        outline = _RECT_OUTLINE + ([_RECT_OUTLINE[0]] if closed_ring else [])
        pcb = _FakePCB([_FakeFootprint("J1", pos)], outline)
        results = FootprintOutsideBoardRule().check(pcb, _DUMMY_RULES)
        assert results.error_count == 0

    @pytest.mark.parametrize("pos", [(10.001, 5), (-0.001, 5), (5, 10.001), (5, -0.001)])
    def test_origin_1um_outside_still_errors(self, pos):
        pcb = _FakePCB([_FakeFootprint("J1", pos)], _RECT_OUTLINE)
        results = FootprintOutsideBoardRule().check(pcb, _DUMMY_RULES)
        assert results.error_count == 1


# ---------------------------------------------------------------------------
# Issue #11995: containment follows the true arc, not its two chords
# ---------------------------------------------------------------------------

# (start, mid, end) triples, sheet-absolute.  A 10 mm circle about (20, 20).
_ROUND_ARCS = [((10, 20), (20, 10), (30, 20)), ((30, 20), (20, 30), (10, 20))]
# A 20 mm square whose top edge is an inward arc: r=12.5 about (20, 2.5).
_NOTCH_LINES = [((10, 10), (10, 30)), ((10, 30), (30, 30)), ((30, 30), (30, 10))]
_NOTCH_ARCS = [((30, 10), (20, 15), (10, 10))]


def _load_board(tmp_path, arcs, footprints, lines=(), *, form="gr", swap=False):
    """Load a real board; ``form="fp"`` draws the outline inside a footprint."""

    def xy(point):
        return f"{point[0]!r} {point[1]!r}"

    def footprint(ref, at, body=""):
        return f'(footprint "T" (layer "F.Cu") (at {xy(at)}) (property "Reference" "{ref}") {body})'

    holder = (20.0, 20.0)

    def local(point):
        return (point[0] - holder[0], point[1] - holder[1]) if form == "fp" else point

    outline = []
    for start, mid, end in arcs:
        if swap:
            start, end = end, start
        outline.append(
            f"({form}_arc (start {xy(local(start))}) (mid {xy(local(mid))}) "
            f'(end {xy(local(end))}) (layer "Edge.Cuts"))'
        )
    for start, end in lines:
        outline.append(
            f'({form}_line (start {xy(local(start))}) (end {xy(local(end))}) (layer "Edge.Cuts"))'
        )
    nodes = [footprint("OUTLINE", holder, " ".join(outline))] if form == "fp" else outline
    nodes += [footprint(ref, at) for ref, at in footprints.items()]
    path = tmp_path / "board.kicad_pcb"
    path.write_text(f"(kicad_pcb (version 20241229) {' '.join(nodes)})")
    return PCB.load(path)


def _violations(pcb):
    return FootprintOutsideBoardRule().check(pcb, _DUMMY_RULES).violations


@pytest.mark.parametrize("swap", [False, True], ids=["authored", "swapped"])
@pytest.mark.parametrize("form", ["gr", "fp"])
class TestArcContainment11995:
    def test_round_board(self, tmp_path, form, swap):
        pcb = _load_board(
            tmp_path,
            _ROUND_ARCS,
            {"R1": (26, 26), "R2": (29, 29), "R3": (20, 20)},
            form=form,
            swap=swap,
        )
        [violation] = _violations(pcb)
        assert violation.items == ("R2",)
        assert violation.location == pytest.approx((19, 19))
        assert "(29.00, 29.00)" in violation.message
        assert violation.actual_value == pytest.approx(math.hypot(9, 9) - 10, abs=2e-5)

    def test_inward_arc(self, tmp_path, form, swap):
        pcb = _load_board(
            tmp_path,
            _NOTCH_ARCS,
            {"R4": (15, 13.2)},
            _NOTCH_LINES,
            form=form,
            swap=swap,
        )
        [violation] = _violations(pcb)
        assert violation.items == ("R4",)
        assert violation.actual_value == pytest.approx(12.5 - math.hypot(5, 10.7), abs=2e-5)

    @pytest.mark.parametrize(
        ("arcs", "lines", "center", "radius", "degrees", "outward"),
        [
            (_ROUND_ARCS, (), (20, 20), 10.0, (1.0, 37.0, 133.3, 222.2, 301.7), 1),
            # Outward from the board is *toward* the centre of an inward arc.
            (_NOTCH_ARCS, _NOTCH_LINES, (20, 2.5), 12.5, (50.0, 71.3, 101.9, 127.0), -1),
        ],
        ids=["convex", "concave"],
    )
    def test_origin_on_curve(
        self, tmp_path, form, swap, arcs, lines, center, radius, degrees, outward
    ):
        def at(r, angle):
            a = math.radians(angle)
            return (center[0] + r * math.cos(a), center[1] + r * math.sin(a))

        footprints = {f"ON{i}": at(radius, angle) for i, angle in enumerate(degrees)}
        footprints |= {
            f"OUT{i}": at(radius + outward * 0.001, angle) for i, angle in enumerate(degrees)
        }
        pcb = _load_board(tmp_path, arcs, footprints, lines, form=form, swap=swap)
        assert {v.items[0] for v in _violations(pcb)} == {f"OUT{i}" for i in range(len(degrees))}


class TestArcOutlineAssembly11995:
    def test_chords_shorter_than_stitch_tolerance(self, tmp_path):
        """0.5 mm fillets tessellate into ~6 um chords (below the 0.01 mm stitch)."""
        k = 0.5 * (1 - math.sqrt(0.5))
        lines = [
            ((10.5, 10), (29.5, 10)),
            ((30, 10.5), (30, 29.5)),
            ((29.5, 30), (10.5, 30)),
            ((10, 29.5), (10, 10.5)),
        ]
        arcs = [
            ((29.5, 10), (30 - k, 10 + k), (30, 10.5)),
            ((30, 29.5), (30 - k, 30 - k), (29.5, 30)),
            ((10.5, 30), (10 + k, 30 - k), (10, 29.5)),
            ((10, 10.5), (10 + k, 10 + k), (10.5, 10)),
        ]
        pcb = _load_board(tmp_path, arcs, {"IN": (20, 20), "CORNER": (10.05, 10.05)}, lines)
        polygon, max_error = pcb.get_board_outline_tessellated()
        assert len(polygon) > 100
        assert 0 < max_error <= 1e-5
        assert [v.items[0] for v in _violations(pcb)] == ["CORNER"]

    def test_only_outer_contour_counts(self, tmp_path):
        cutout = [
            ((18, 18), (22, 18)),
            ((22, 18), (22, 22)),
            ((22, 22), (18, 22)),
            ((18, 22), (18, 18)),
        ]
        pcb = _load_board(tmp_path, _ROUND_ARCS, {"IN": (20, 20), "OUT": (29, 29)}, cutout)
        assert [v.items[0] for v in _violations(pcb)] == ["OUT"]

    def test_collinear_arc_keeps_its_chords(self, tmp_path):
        arcs = [((10, 10), (20, 10), (30, 10))]
        lines = [((30, 10), (30, 30)), ((30, 30), (10, 30)), ((10, 30), (10, 10))]
        pcb = _load_board(tmp_path, arcs, {"IN": (20, 20), "OUT": (35, 20)}, lines)
        assert pcb.get_board_outline_tessellated() == (pcb.get_board_outline(), 0.0)
        assert [v.items[0] for v in _violations(pcb)] == ["OUT"]

    def test_get_board_outline_is_unchanged(self, tmp_path):
        """Other consumers still receive the three-point approximation."""
        pcb = _load_board(tmp_path, _ROUND_ARCS, {})
        assert pcb.get_board_outline() == [(0, 10), (10, 0), (20, 10), (10, 20), (0, 10)]
