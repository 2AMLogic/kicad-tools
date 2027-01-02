"""Unit tests for the orphan-label ERC rule.

The orphan-label rule detects named global / local labels that connect
to exactly one pin in the schematic.  See
:mod:`kicad_tools.validate.sch_orphan_label` for the algorithm
description.

These tests build synthetic in-memory "schematics" using lightweight
namespace objects (no S-expression parsing) so the algorithm can be
exercised in isolation from the KiCad file format.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from kicad_tools.validate import sch_orphan_label as rule
from kicad_tools.validate.sch_orphan_label import (
    OrphanLabelFinding,
    _is_intended_signal_name,
    find_orphan_labels,
)

# ---------------------------------------------------------------------------
# Helpers for building synthetic Schematic / LibrarySymbol shims.
# ---------------------------------------------------------------------------


class _FakeLibSymbol:
    """A minimal stand-in for :class:`LibrarySymbol`.

    Stores pin positions in absolute schematic coordinates so the
    rule can probe them directly via ``get_all_pin_positions``.  The
    ``instance_pos`` and ``instance_rot`` arguments are ignored --
    callers building this object encode the final position already.
    """

    def __init__(self, pin_positions_abs: dict[str, tuple[float, float]]):
        self._abs = pin_positions_abs

    def get_all_pin_positions(
        self, instance_pos, instance_rot=0, mirror="", snap_to_grid=True, *, unit=None
    ):
        # Translate absolute coordinates by subtracting the requested
        # instance position so a test can place the same library
        # symbol at multiple positions.  The synthetic library always
        # stores absolute pin positions.
        return dict(self._abs)


def _label(text: str, x: float, y: float):
    """Build a synthetic Label-like object."""
    return SimpleNamespace(text=text, position=(x, y))


def _wire(x1: float, y1: float, x2: float, y2: float):
    return SimpleNamespace(start=(x1, y1), end=(x2, y2))


def _junction(x: float, y: float):
    return SimpleNamespace(position=(x, y))


def _no_connect(x: float, y: float):
    return SimpleNamespace(position=(x, y))


def _symbol(
    reference: str,
    lib_id: str,
    x: float = 0.0,
    y: float = 0.0,
    rotation: float = 0.0,
    mirror: str = "",
    dnp: bool = False,
):
    return SimpleNamespace(
        reference=reference,
        lib_id=lib_id,
        position=(x, y),
        rotation=rotation,
        mirror=mirror,
        dnp=dnp,
        unit=1,
    )


def _sheet(
    symbols=None,
    labels=None,
    global_labels=None,
    hierarchical_labels=None,
    wires=None,
    junctions=None,
    no_connects=None,
):
    return SimpleNamespace(
        symbols=symbols or [],
        labels=labels or [],
        global_labels=global_labels or [],
        hierarchical_labels=hierarchical_labels or [],
        wires=wires or [],
        junctions=junctions or [],
        no_connects=no_connects or [],
    )


def _stub(lib_symbols: dict, reference: str, pin: str, x: float, y: float):
    """Place one pin at ``(x, y)`` wired to a label point 10 mm to its right.

    Registers the symbol's library shim in ``lib_symbols`` and returns
    ``(symbol, wire, label_position)``.
    """
    lib_id = f"Stub:{len(lib_symbols)}"
    lib_symbols[lib_id] = _FakeLibSymbol({pin: (x, y)})
    return _symbol(reference, lib_id), _wire(x, y, x + 10.0, y), (x + 10.0, y)


def _find_recording_searches(sheets, lib_symbols):
    """Run the rule; return ``(findings, label positions searched, in order)``."""
    with patch.object(
        rule, "_collect_label_pin_endpoints", wraps=rule._collect_label_pin_endpoints
    ) as search:
        findings = find_orphan_labels(sheets=sheets, lib_symbols=lib_symbols)
    return findings, [call.args[0] for call in search.call_args_list]


# ---------------------------------------------------------------------------
# _is_intended_signal_name
# ---------------------------------------------------------------------------


class TestIntendedSignalNameFilter:
    """The filter accepts real signal names, rejects power & default nets."""

    def test_accepts_named_signal(self):
        assert _is_intended_signal_name("UART_TX")
        assert _is_intended_signal_name("I2S_BCLK")
        assert _is_intended_signal_name("DBG_LED2")
        assert _is_intended_signal_name("NRST")
        assert _is_intended_signal_name("SCK1")

    def test_rejects_power_names(self):
        assert not _is_intended_signal_name("GND")
        assert not _is_intended_signal_name("VCC")
        assert not _is_intended_signal_name("VDD")
        assert not _is_intended_signal_name("+3V3")
        assert not _is_intended_signal_name("+5V")
        assert not _is_intended_signal_name("-12V")

    def test_rejects_default_nets(self):
        assert not _is_intended_signal_name("Net-(U1-Pad3)")
        assert not _is_intended_signal_name("Net-(J2-11)")


# ---------------------------------------------------------------------------
# find_orphan_labels
# ---------------------------------------------------------------------------


class TestOrphanLabelDetection:
    """End-to-end synthetic-schematic tests for find_orphan_labels."""

    def test_single_pin_global_label_is_orphan(self):
        """A global label ``UART_TX`` connected only to one MCU pin fires.

        Setup: U8 has pin "10" at (100, 80); a wire connects (100, 80)
        to a global label at (110, 80).  No other pin or label exists.
        Expectation: one finding for ``UART_TX``.
        """
        lib = _FakeLibSymbol({"10": (100.0, 80.0)})
        u8 = _symbol("U8", "MCU:Test")
        wire = _wire(100.0, 80.0, 110.0, 80.0)
        lbl = _label("UART_TX", 110.0, 80.0)
        sheet = _sheet(symbols=[u8], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"MCU:Test": lib},
        )

        assert len(findings) == 1
        assert findings[0].label_name == "UART_TX"
        assert findings[0].pin_ref == "U8.10"
        assert findings[0].position_mm == (100.0, 80.0)

    def test_multi_pin_label_is_not_orphan(self):
        """A label reaching two pins is a healthy net, not an orphan."""
        lib = _FakeLibSymbol({"10": (100.0, 80.0)})
        lib2 = _FakeLibSymbol({"8": (200.0, 80.0)})
        u8 = _symbol("U8", "MCU:Test")
        j2 = _symbol("J2", "Conn:Test")
        # Wire from pin to label
        w1 = _wire(100.0, 80.0, 110.0, 80.0)
        # Wire from label to other pin
        w2 = _wire(110.0, 80.0, 200.0, 80.0)
        lbl = _label("UART_TX", 110.0, 80.0)
        sheet = _sheet(
            symbols=[u8, j2],
            global_labels=[lbl],
            wires=[w1, w2],
        )

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"MCU:Test": lib, "Conn:Test": lib2},
        )

        assert findings == []

    def test_power_label_not_flagged(self):
        """A single-pin label named ``GND`` is silently allowed."""
        lib = _FakeLibSymbol({"1": (50.0, 50.0)})
        u1 = _symbol("U1", "Power:Test")
        wire = _wire(50.0, 50.0, 60.0, 50.0)
        lbl = _label("GND", 60.0, 50.0)
        sheet = _sheet(symbols=[u1], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"Power:Test": lib},
        )

        assert findings == []

    def test_no_connect_suppresses_orphan(self):
        """An explicit no_connect at the lone pin silences the finding."""
        lib = _FakeLibSymbol({"4": (30.0, 40.0)})
        u1 = _symbol("U1", "Test:Test")
        wire = _wire(30.0, 40.0, 40.0, 40.0)
        lbl = _label("SPARE_GPIO", 40.0, 40.0)
        nc = _no_connect(30.0, 40.0)
        sheet = _sheet(
            symbols=[u1],
            global_labels=[lbl],
            wires=[wire],
            no_connects=[nc],
        )

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
        )

        assert findings == []

    def test_default_named_net_not_flagged(self):
        """A label named ``Net-(U1-Pad3)`` is silently allowed.

        Default-named nets are categorized by the PCB-side
        single_pad_net DRC rule, not the orphan-label ERC rule.
        """
        lib = _FakeLibSymbol({"3": (30.0, 40.0)})
        u1 = _symbol("U1", "Test:Test")
        wire = _wire(30.0, 40.0, 40.0, 40.0)
        lbl = _label("Net-(U1-Pad3)", 40.0, 40.0)
        sheet = _sheet(symbols=[u1], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
        )

        assert findings == []

    def test_multiple_orphans_reported_individually(self):
        """When multiple labels orphan-fire, each is reported."""
        lib_mcu = _FakeLibSymbol(
            {
                "9": (50.0, 50.0),
                "10": (50.0, 52.54),
            }
        )
        u8 = _symbol("U8", "MCU:Test")
        w1 = _wire(50.0, 50.0, 60.0, 50.0)
        w2 = _wire(50.0, 52.54, 60.0, 52.54)
        l1 = _label("UART_TX", 60.0, 50.0)
        l2 = _label("UART_RX", 60.0, 52.54)
        sheet = _sheet(symbols=[u8], global_labels=[l1, l2], wires=[w1, w2])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"MCU:Test": lib_mcu},
        )

        names = sorted(f.label_name for f in findings)
        assert names == ["UART_RX", "UART_TX"]

    def test_finding_has_error_severity(self):
        """OrphanLabelFinding.kind defaults to ``"error"``."""
        lib = _FakeLibSymbol({"1": (10.0, 10.0)})
        u1 = _symbol("U1", "Test:Test")
        wire = _wire(10.0, 10.0, 20.0, 10.0)
        lbl = _label("TEST_NET", 20.0, 10.0)
        sheet = _sheet(symbols=[u1], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
        )

        assert len(findings) == 1
        assert findings[0].kind == "error"
        assert isinstance(findings[0], OrphanLabelFinding)


class TestScopesShareOneEarlyStoppingLoop:
    """Global and per-placement groups stop at the second distinct pin.

    Issue #12092: both scopes answer the same one-pin question, so each
    group is walked only until a second distinct ``(reference, pin)``
    is known.  Findings, their order and the pin location they report
    are unchanged.
    """

    def test_later_global_shadows_earlier_local(self):
        """A name that is global on a later sheet is never a local group."""
        libs: dict = {}
        u1, w1, local_at = _stub(libs, "U1", "1", 10.0, 10.0)
        u2, w2, global_at = _stub(libs, "U2", "5", 30.0, 30.0)
        first = _sheet(symbols=[u1], labels=[_label("SIG", *local_at)], wires=[w1])
        later = _sheet(symbols=[u2], global_labels=[_label("SIG", *global_at)], wires=[w2])

        findings, searched = _find_recording_searches(
            [("a.kicad_sch", first), ("b.kicad_sch", later)], libs
        )

        assert findings == [
            OrphanLabelFinding(
                label_name="SIG", sheet="b.kicad_sch", pin_ref="U2.5", position_mm=(30.0, 30.0)
            )
        ]
        assert searched == [global_at]

    def test_repeated_placement_keeps_one_local_group_each(self):
        """A sheet placed twice pools its globals and keeps two local groups."""
        libs: dict = {}
        u1, w1, local_at = _stub(libs, "U1", "1", 10.0, 10.0)
        u2, w2, global_at = _stub(libs, "U2", "2", 10.0, 20.0)
        child = _sheet(
            symbols=[u1, u2],
            labels=[_label("LOCAL_SIG", *local_at)],
            global_labels=[_label("GLOBAL_SIG", *global_at)],
            wires=[w1, w2],
        )

        findings, searched = _find_recording_searches(
            [("root.kicad_sch", _sheet()), ("child.kicad_sch", child), ("child.kicad_sch", child)],
            libs,
        )

        local = OrphanLabelFinding(
            label_name="LOCAL_SIG",
            sheet="child.kicad_sch",
            pin_ref="U1.1",
            position_mm=(10.0, 10.0),
        )
        assert findings == [
            OrphanLabelFinding(
                label_name="GLOBAL_SIG",
                sheet="child.kicad_sch",
                pin_ref="U2.2",
                position_mm=(10.0, 20.0),
            ),
            local,
            local,
        ]
        assert searched == [global_at, global_at, local_at, local_at]

    def test_local_and_hierarchical_labels_share_a_group(self):
        """Same-named local and hierarchical labels on a sheet are one group."""
        libs: dict = {}
        u1, w1, local_at = _stub(libs, "U1", "1", 10.0, 10.0)
        j1, w2, hier_at = _stub(libs, "J1", "1", 10.0, 20.0)
        j2, w3, unsearched_at = _stub(libs, "J2", "1", 10.0, 30.0)
        sheet = _sheet(
            symbols=[u1, j1, j2],
            labels=[_label("BUS", *local_at)],
            hierarchical_labels=[_label("BUS", *hier_at), _label("BUS", *unsearched_at)],
            wires=[w1, w2, w3],
        )

        findings, searched = _find_recording_searches([("root.kicad_sch", sheet)], libs)

        assert findings == []
        assert searched == [local_at, hier_at]

    def test_no_connect_counts_only_where_the_pin_was_first_reached(self):
        """A repeat of the lone pin elsewhere neither adds a pin nor a flag."""
        libs: dict = {}
        u1_a, w1, first_at = _stub(libs, "U1", "1", 10.0, 10.0)
        u1_b, w2, second_at = _stub(libs, "U1", "1", 50.0, 50.0)

        def sheets(first_flags, second_flags):
            return [
                (
                    "a.kicad_sch",
                    _sheet(
                        symbols=[u1_a],
                        global_labels=[_label("SIG", *first_at)],
                        wires=[w1],
                        no_connects=first_flags,
                    ),
                ),
                (
                    "b.kicad_sch",
                    _sheet(
                        symbols=[u1_b],
                        global_labels=[_label("SIG", *second_at)],
                        wires=[w2],
                        no_connects=second_flags,
                    ),
                ),
            ]

        findings, searched = _find_recording_searches(sheets([], [_no_connect(50.0, 50.0)]), libs)

        assert findings == [
            OrphanLabelFinding(
                label_name="SIG", sheet="a.kicad_sch", pin_ref="U1.1", position_mm=(10.0, 10.0)
            )
        ]
        assert searched == [first_at, second_at]

        findings, searched = _find_recording_searches(sheets([_no_connect(10.0, 10.0)], []), libs)

        assert findings == []
        assert searched == [first_at, second_at]

    def test_second_distinct_pin_stops_the_group(self):
        """Labels after the second distinct pin are not searched."""
        libs: dict = {}
        u2a, w1, vm1 = _stub(libs, "U2", "4", 10.0, 10.0)
        u2b, w2, vm2 = _stub(libs, "U2", "11", 10.0, 20.0)
        u3, w3, vm3 = _stub(libs, "U3", "1", 10.0, 30.0)
        u4, w4, vm4 = _stub(libs, "U4", "1", 10.0, 40.0)
        u5, w5, next_at = _stub(libs, "U5", "7", 10.0, 50.0)
        sheet = _sheet(
            symbols=[u2a, u2b, u3, u4, u5],
            global_labels=[
                _label("VM", *vm1),
                _label("VM", *vm2),
                _label("VM", *vm3),
                _label("VM", *vm4),
                _label("NEXT_SIG", *next_at),
            ],
            wires=[w1, w2, w3, w4, w5],
        )

        findings, searched = _find_recording_searches([("root.kicad_sch", sheet)], libs)

        assert findings == [
            OrphanLabelFinding(
                label_name="NEXT_SIG",
                sheet="root.kicad_sch",
                pin_ref="U5.7",
                position_mm=(10.0, 50.0),
            )
        ]
        assert searched == [vm1, vm2, next_at]

    def test_two_pins_from_one_search_stop_the_group(self):
        """One search that reaches two distinct pins already settles it."""
        libs: dict = {}
        u1, w1, first_at = _stub(libs, "U1", "1", 10.0, 10.0)
        j1, _, _ = _stub(libs, "J1", "1", 30.0, 10.0)
        u2, w3, later_at = _stub(libs, "U2", "1", 10.0, 20.0)
        sheet = _sheet(
            symbols=[u1, j1, u2],
            global_labels=[_label("SIG", *first_at), _label("SIG", *later_at)],
            # first_at is wired to U1.1 on its left and J1.1 on its right.
            wires=[w1, _wire(20.0, 10.0, 30.0, 10.0), w3],
        )

        findings, searched = _find_recording_searches([("root.kicad_sch", sheet)], libs)

        assert findings == []
        assert searched == [first_at]

    def test_global_labels_read_once_per_placement(self):
        """``Schematic.global_labels`` reparses on every read; read it once."""
        libs: dict = {}
        u1, w1, at = _stub(libs, "U1", "1", 10.0, 10.0)
        reads = []

        class _CountingSheet(SimpleNamespace):
            @property
            def global_labels(self):
                reads.append(self.name)
                return [_label("SIG", *at)]

        def counting_sheet(name):
            return _CountingSheet(
                name=name,
                symbols=[u1],
                labels=[],
                hierarchical_labels=[],
                wires=[w1],
                junctions=[],
                no_connects=[],
            )

        findings = find_orphan_labels(
            sheets=[("a.kicad_sch", counting_sheet("a")), ("b.kicad_sch", counting_sheet("b"))],
            lib_symbols=libs,
        )

        assert [f.label_name for f in findings] == ["SIG"]
        assert reads == ["a", "b"]


class TestDnpAndMissingLibSymbol:
    """Defensive cases: DNP symbols and missing library defs are ignored."""

    def test_dnp_symbol_pins_not_counted(self):
        """A label only attached to a DNP symbol's pin is not flagged.

        (Edge case: DNP components are excluded from the active
        design, so an orphan global label on a DNP pin is vacuously
        ok -- there's no real pin to count.)
        """
        lib = _FakeLibSymbol({"1": (10.0, 10.0)})
        u1 = _symbol("U1", "Test:Test", dnp=True)
        wire = _wire(10.0, 10.0, 20.0, 10.0)
        lbl = _label("DNP_SIG", 20.0, 10.0)
        sheet = _sheet(symbols=[u1], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={"Test:Test": lib},
        )

        # No pins resolved -> no orphan signal to report.
        assert findings == []

    def test_unresolved_lib_id_skipped(self):
        """A symbol with no resolved lib symbol contributes no pins."""
        u1 = _symbol("U1", "Unknown:Symbol")
        wire = _wire(10.0, 10.0, 20.0, 10.0)
        lbl = _label("MYSTERY_NET", 20.0, 10.0)
        sheet = _sheet(symbols=[u1], global_labels=[lbl], wires=[wire])

        findings = find_orphan_labels(
            sheets=[("root.kicad_sch", sheet)],
            lib_symbols={},  # empty: lib_id not resolvable
        )

        # No pins resolved -> no orphan to flag.
        assert findings == []
