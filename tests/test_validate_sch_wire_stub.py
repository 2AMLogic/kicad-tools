"""Unit tests for the wire-stub ERC rule.

The wire-stub rule detects wires whose dangling endpoint is an exact
integer multiple of the schematic grid short of a real pin -- the
canonical "off-by-N-grids" defect class found in the chorus-test-revA
schematic.  See :mod:`kicad_tools.validate.sch_wire_stub` for the
algorithm description.

These tests build synthetic in-memory "schematics" using lightweight
namespace objects (no S-expression parsing).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kicad_tools.validate.sch_wire_stub import (
    DEFAULT_GRID_MM,
    WireStubFinding,
    find_wire_stubs,
)

# ---------------------------------------------------------------------------
# Synthetic schematic helpers (parallel to the orphan-label tests)
# ---------------------------------------------------------------------------


class _FakeLibSymbol:
    def __init__(self, pin_positions_abs: dict[str, tuple[float, float]]):
        self._abs = pin_positions_abs

    def get_all_pin_positions(
        self, instance_pos, instance_rot=0, mirror="", snap_to_grid=True, *, unit=None
    ):
        return dict(self._abs)


def _wire(x1: float, y1: float, x2: float, y2: float):
    return SimpleNamespace(start=(x1, y1), end=(x2, y2))


def _symbol(reference: str, lib_id: str, dnp: bool = False):
    return SimpleNamespace(
        reference=reference,
        lib_id=lib_id,
        position=(0.0, 0.0),
        rotation=0.0,
        mirror="",
        dnp=dnp,
        unit=1,
    )


def _junction(x: float, y: float):
    return SimpleNamespace(position=(x, y))


def _label_at(x: float, y: float):
    return SimpleNamespace(text="", position=(x, y))


def _no_connect(x: float, y: float):
    return SimpleNamespace(position=(x, y))


def _sheet(
    symbols=None,
    wires=None,
    junctions=None,
    labels=None,
    global_labels=None,
    hierarchical_labels=None,
    no_connects=None,
):
    return SimpleNamespace(
        symbols=symbols or [],
        wires=wires or [],
        junctions=junctions or [],
        labels=labels or [],
        global_labels=global_labels or [],
        hierarchical_labels=hierarchical_labels or [],
        no_connects=no_connects or [],
    )


# ---------------------------------------------------------------------------
# find_wire_stubs
# ---------------------------------------------------------------------------


class TestWireStubDetection:
    """End-to-end synthetic-schematic tests."""

    @pytest.mark.parametrize(
        "no_connects", [[], [_no_connect(1e308, 90)]], ids=["plain", "extreme-marker"]
    )
    def test_one_grid_short_horizontal_stub(self, no_connects):
        """The canonical chorus-test pattern: wire ends 2.54mm short of J2 pin.

        Setup: a wire from (60.0, 80.0) to (81.28, 80.0); the target
        pin J2.8 is at (83.82, 80.0).  Endpoint x=81.28 is exactly
        one 2.54mm grid step short of x=83.82.
        """
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        w = _wire(60.0, 80.0, 81.28, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w], no_connects=no_connects)

        findings = find_wire_stubs(
            sheets=[("connectors.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert len(findings) == 1
        f = findings[0]
        assert isinstance(f, WireStubFinding)
        assert f.candidate_pin_ref == "J2.8"
        assert f.grid_steps_short == 1
        assert f.axis == "x"
        assert f.dangling_endpoint == (81.28, 80.0)
        assert f.candidate_pin_position == (83.82, 80.0)

    def test_two_grids_short_horizontal_stub(self):
        """A 2-grid (5.08mm) gap is still detected and reported correctly."""
        lib = _FakeLibSymbol({"1": (88.9, 60.0)})
        j = _symbol("J1", "Conn:Test")
        w = _wire(60.0, 60.0, 78.74, 60.0)  # 88.9 - 78.74 = 10.16mm = 4 grids
        sheet = _sheet(symbols=[j], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert len(findings) == 1
        assert findings[0].grid_steps_short == 4

    def test_vertical_stub_detected(self):
        """A wire ending one grid above its target pin fires the rule."""
        lib = _FakeLibSymbol({"3": (50.0, 80.0)})
        j = _symbol("J3", "Conn:Test")
        # Wire ends one grid above the pin: y = 77.46 vs pin y=80.0
        w = _wire(50.0, 70.0, 50.0, 77.46)
        sheet = _sheet(symbols=[j], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert len(findings) == 1
        assert findings[0].axis == "y"
        assert findings[0].grid_steps_short == 1

    def test_endpoint_on_pin_not_flagged(self):
        """A wire that already terminates on a pin is NOT flagged."""
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        w = _wire(60.0, 80.0, 83.82, 80.0)  # exact match -- no stub
        sheet = _sheet(symbols=[j2], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_endpoint_on_junction_not_flagged(self):
        """A wire endpoint at a junction is connected, not a stub."""
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        w = _wire(60.0, 80.0, 81.28, 80.0)
        jct = _junction(81.28, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w], junctions=[jct])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_endpoint_on_label_not_flagged(self):
        """A wire endpoint at a label is connected (label is a real anchor)."""
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        w = _wire(60.0, 80.0, 81.28, 80.0)
        lbl = _label_at(81.28, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w], global_labels=[lbl])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_endpoint_on_no_connect_not_flagged(self):
        """A wire endpoint at a no_connect flag is intentional, not a stub."""
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        w = _wire(60.0, 80.0, 81.28, 80.0)
        nc = _no_connect(81.28, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w], no_connects=[nc])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    @pytest.mark.parametrize(
        "x, y, connected",
        [
            (0.009, 0.009, True),  # Two cells away on the pin-type index's finer grid.
            (-0.01, 0.01, True),
            (0.0101, 0.0, False),
            (0.0, -0.0101, False),
        ],
    )
    def test_anchor_tolerance_is_inclusive_per_axis(self, x, y, connected):
        sheet = _sheet(
            symbols=[_symbol("U1", "Test")],
            wires=[_wire(0, 0, 0, 5)],
            hierarchical_labels=[_label_at(x, y)],
        )
        lib = _FakeLibSymbol({"1": (2.54, 0)})

        findings = find_wire_stubs([("test.kicad_sch", sheet)], {"Test": lib})

        assert [f.endpoint_index for f in findings] == ([] if connected else [0])

    def test_sub_grid_offset_not_flagged(self):
        """An endpoint less than one grid step from a pin is NOT flagged.

        These are caught by KiCad's built-in ``endpoint_off_grid`` rule
        and would duplicate the report.
        """
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        # 0.5mm short -- below one grid step (2.54mm).
        w = _wire(60.0, 80.0, 83.32, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_non_integer_grid_offset_not_flagged(self):
        """An endpoint not an integer multiple of the grid is NOT flagged.

        These are also caught by ``endpoint_off_grid`` separately.
        """
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        # Off-grid: 80.0 + 1.5mm = neither integer multiple of 2.54.
        w = _wire(60.0, 80.0, 82.32, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_max_grids_limit_respected(self):
        """Stubs beyond max_stub_grids are NOT flagged."""
        lib = _FakeLibSymbol({"8": (100.0, 80.0)})
        j2 = _symbol("J2", "Conn:Test")
        # 6 grid steps away: would be flagged if we allowed it.
        w = _wire(60.0, 80.0, 84.76, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
            max_stub_grids=4,
        )

        assert findings == []

    def test_multiple_stubs_each_reported(self):
        """Replicates the chorus-test pattern: many wires all 1 grid short."""
        lib = _FakeLibSymbol(
            {
                "8": (83.82, 72.39),
                "10": (83.82, 74.93),
                "12": (83.82, 85.09),
            }
        )
        j2 = _symbol("J2", "Conn:Test")
        w_tx = _wire(66.04, 72.39, 81.28, 72.39)  # UART_TX
        w_rx = _wire(66.04, 74.93, 81.28, 74.93)  # UART_RX
        w_bclk = _wire(54.61, 85.09, 81.28, 85.09)  # I2S_BCLK
        sheet = _sheet(symbols=[j2], wires=[w_tx, w_rx, w_bclk])

        findings = find_wire_stubs(
            sheets=[("connectors.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert len(findings) == 3
        pins = sorted(f.candidate_pin_ref for f in findings)
        assert pins == ["J2.10", "J2.12", "J2.8"]
        for f in findings:
            assert f.grid_steps_short == 1
            assert f.axis == "x"

    @pytest.mark.parametrize("child_first", [False, True])
    def test_wire_free_sheet_does_not_hide_other_sheets(self, child_first):
        """A sheet with no wires is skipped without reading its junctions.

        Junctions are parsed on first access, so a malformed one raises
        there.  Reading it would abort the whole design and lose the
        parent's finding.
        """

        class _WireFreeSheet(SimpleNamespace):
            @property
            def junctions(self):
                raise OverflowError("int too large to convert to float")

        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        parent = _sheet(
            symbols=[_symbol("J2", "Conn:Test")], wires=[_wire(60.0, 80.0, 81.28, 80.0)]
        )
        child = _WireFreeSheet(
            symbols=[],
            wires=[],
            labels=[],
            global_labels=[],
            hierarchical_labels=[],
            no_connects=[],
        )
        sheets = [("root.kicad_sch", parent), ("child.kicad_sch", child)]
        if child_first:
            sheets.reverse()

        findings = find_wire_stubs(sheets, {"Conn:Test": lib})

        assert [(f.sheet, f.dangling_endpoint) for f in findings] == [
            ("root.kicad_sch", (81.28, 80.0))
        ]

    def test_dnp_symbol_pins_skipped(self):
        """A DNP symbol's pins are not used as stub candidates."""
        lib = _FakeLibSymbol({"8": (83.82, 80.0)})
        j2 = _symbol("J2", "Conn:Test", dnp=True)
        w = _wire(60.0, 80.0, 81.28, 80.0)
        sheet = _sheet(symbols=[j2], wires=[w])

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Conn:Test": lib},
        )

        assert findings == []

    def test_uses_custom_grid_mm(self):
        """Caller can override the grid step (e.g., 1.27mm fine grid)."""
        lib = _FakeLibSymbol({"1": (10.0, 10.0)})
        u1 = _symbol("U1", "Test:Test")
        # 1.27mm short -- one grid on a 1.27mm grid.
        w = _wire(0.0, 10.0, 8.73, 10.0)
        sheet = _sheet(symbols=[u1], wires=[w])

        # On the default 2.54mm grid, 1.27 isn't an integer multiple.
        findings_default = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
        )
        assert findings_default == []

        # On a 1.27mm grid, the stub is detected.
        findings_fine = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
            grid_mm=1.27,
        )
        assert len(findings_fine) == 1
        assert findings_fine[0].grid_steps_short == 1


class TestWireStubSharedCorners:
    """Regression: two wires meeting at a corner share an endpoint.

    The original implementation filtered the "other wires' endpoints"
    set by position, which accidentally dropped legitimate corner
    connections from other wires.  An L-shaped path consisting of two
    perpendicular wires meeting at the corner was therefore reported
    as a wire stub for both endpoints of both wires.  The fix tracks
    owning-wire identity by index instead of by position.
    """

    def test_wire_owners_match_direct_scan(self):
        # Every free end is within four 1 mm steps of a pin on its row.
        lib = _FakeLibSymbol({"1": (0, 0), "2": (0, 1)})
        wires = [
            _wire(1, 0, 2, 0),
            _wire(2, 0, 2, 1),  # shared corner
            _wire(2.009, 1.009, 3, 1),  # near the preceding end
            _wire(3, 0, 4, 0),
            _wire(3, 0, 4, 0),  # duplicate
            _wire(-1, 0, -1, 0),  # zero length, both ends free
            _wire(-2, 0, -3, 0),  # isolated
        ]
        expected = []
        for i, wire in enumerate(wires):
            wire.uuid = f"wire-{i}"
            for end, (x, y) in enumerate((wire.start, wire.end)):
                if not any(
                    abs(px - x) <= 0.01 and abs(py - y) <= 0.01
                    for j, other in enumerate(wires)
                    if i != j
                    for px, py in (other.start, other.end)
                ):
                    expected.append((wire.uuid, end, (x, y)))

        sheet = _sheet(symbols=[_symbol("U1", "Test")], wires=wires)
        findings = find_wire_stubs([("test.kicad_sch", sheet)], {"Test": lib}, grid_mm=1.0)

        assert [(f.wire_uuid, f.endpoint_index, f.dangling_endpoint) for f in findings] == expected

    def test_l_shaped_path_to_pin_not_flagged(self):
        """Two wires forming a corner: horizontal segment reaches the
        pin, vertical segment connects elsewhere.  The shared corner
        endpoint is connected via the vertical wire, so neither wire
        should be flagged.
        """
        lib = _FakeLibSymbol({"1": (101.6, 119.38)})
        flg = _symbol("#FLG03", "power:PWR_FLAG")
        horiz = _wire(93.98, 119.38, 101.6, 119.38)  # reaches pin
        vert = _wire(93.98, 107.95, 93.98, 119.38)  # joins corner
        # The (93.98, 107.95) endpoint needs an anchor so it doesn't
        # fire the rule on its own — give it a label.
        lbl = _label_at(93.98, 107.95)
        sheet = _sheet(symbols=[flg], wires=[horiz, vert], global_labels=[lbl])

        findings = find_wire_stubs(
            sheets=[("power.kicad_sch", sheet)],
            lib_symbols={"power:PWR_FLAG": lib},
        )

        assert findings == []

    def test_three_wires_at_shared_corner_not_flagged(self):
        """T-junction of three wires meeting at the corner pin.  Two
        approach from perpendicular directions; the third reaches the
        pin.  None should fire.
        """
        lib = _FakeLibSymbol({"1": (50.0, 50.0)})
        u = _symbol("U1", "Device:Test")
        # All three wires share the (50.0, 50.0) corner = pin position.
        horiz = _wire(40.0, 50.0, 50.0, 50.0)  # endpoint at pin
        vert_up = _wire(50.0, 50.0, 50.0, 60.0)  # endpoint at pin
        # vert_down ends 1 grid short — should fire normally
        vert_down = _wire(50.0, 50.0, 50.0, 47.46)
        # Anchor the dangling ends with labels so they don't fire
        lbl_left = _label_at(40.0, 50.0)
        lbl_up = _label_at(50.0, 60.0)
        sheet = _sheet(
            symbols=[u],
            wires=[horiz, vert_up, vert_down],
            global_labels=[lbl_left, lbl_up],
        )

        findings = find_wire_stubs(
            sheets=[("test.kicad_sch", sheet)],
            lib_symbols={"Device:Test": lib},
        )

        # vert_down (50.0, 47.46) is 1 grid short — flagged.
        # horiz and vert_up both reach pin (50.0, 50.0) — not flagged.
        assert len(findings) == 1
        assert findings[0].dangling_endpoint == (50.0, 47.46)


class TestWireStubDefaults:
    """The module exposes documented defaults."""

    def test_default_grid_is_2_54(self):
        assert DEFAULT_GRID_MM == 2.54
