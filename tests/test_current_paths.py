"""Tests for branch-specific current-path intent modeling (Issue #4980).

Covers :mod:`kicad_tools.router.current_paths`: the declared-intent data
model, JSON sidecar round-trip, endpoint resolution (including the
fail-closed unresolved/ambiguous outcomes), and the post-write audit.

Fixtures are built entirely in-memory via ``PCB.create`` + ``add_trace`` +
hand-built ``Footprint``/``Pad`` objects (no golden-board dependency),
mirroring the pattern already established in ``tests/test_pcb_reinforce.py``.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from kicad_tools.router.current_paths import (
    THERMAL_BASIS_CONTINUOUS,
    THERMAL_BASIS_PEAK_AS_CONTINUOUS,
    THERMAL_BASIS_RMS,
    CurrentPathSpec,
    PathEndpoint,
    _build_graph,
    _unmodeled_bonds,
    audit_current_paths,
    describe_witness,
    dump_current_path_specs,
    load_current_path_specs,
    parse_current_path_specs,
    reinforcement_eligible_segment_ids,
    resolve_current_path,
    unmodeled_copper,
    witness_text,
)
from kicad_tools.schema.pcb import Footprint, Pad

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _add_pad_footprint(pcb, *, ref: str, x: float, y: float, net: str, pad: str = "1") -> None:
    """Append an in-memory footprint carrying one pad on ``net``.

    Mirrors ``tests/test_pcb_reinforce.py::_add_th_pad_footprint`` -- built
    directly so tests run without a KiCad library dependency.
    """
    net_obj = pcb.add_net(net)
    p = Pad(
        number=pad,
        type="thru_hole",
        shape="circle",
        position=(0.0, 0.0),
        size=(1.0, 1.0),
        layers=["*.Cu"],
        net_number=net_obj.number,
        net_name=net,
        drill=0.5,
    )
    fp = Footprint(
        name="TH:Pad",
        layer="F.Cu",
        position=(x, y),
        rotation=0.0,
        reference=ref,
        value="TP",
        pads=[p],
    )
    pcb._footprints.append(fp)


def _t_network_pcb(*, trunk_width: float = 3.0, sense_width: float = 0.2):
    """A T-network: J1 -> J2 trunk with a mid-run sense tap to U3.

    Layout:
      J1 (20,50) --trunk--> (60,50) [junction] --trunk--> J2 (120,50)
                                   |
                               sense spur
                                   v
                               U3 (60,70)

    The junction sits at an explicit vertex (the trunk is routed as two
    segments meeting there), matching how a real T-tap is routed -- a
    single continuous trunk segment also connects an exact same-layer
    spur endpoint touching its interior.
    """
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="U3", x=60, y=70, net="NET1")

    pcb.add_trace(("J1", "1"), (60, 50), width=trunk_width, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("J2", "1"), width=trunk_width, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("U3", "1"), width=sense_width, layer="F.Cu", net="NET1")
    return pcb


def _seg_len(seg) -> float:
    import math

    return math.dist(seg.start, seg.end)


def _trunk_spec(name: str = "TRUNK", current_a: float = 15.0) -> CurrentPathSpec:
    return CurrentPathSpec(
        name=name,
        net_name="NET1",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=current_a,
        reinforcement_eligible=True,
    )


def _sense_spec(name: str = "SENSE", current_a: float = 0.01) -> CurrentPathSpec:
    return CurrentPathSpec(
        name=name,
        net_name="NET1",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("U3", "1"),
        continuous_a=current_a,
        reinforcement_eligible=False,
    )


# --------------------------------------------------------------------------
# CurrentPathSpec / PathEndpoint serialization
# --------------------------------------------------------------------------


class TestSerialization:
    def test_round_trip_via_dict(self) -> None:
        spec = _trunk_spec()
        data = spec.to_dict()
        restored = CurrentPathSpec.from_dict(data)
        assert restored == spec

    def test_dump_and_parse_bare_list(self) -> None:
        specs = [_trunk_spec(), _sense_spec()]
        dumped = dump_current_path_specs(specs)
        assert set(dumped.keys()) == {"paths"}
        parsed = parse_current_path_specs(dumped["paths"])
        assert parsed == specs

    def test_parse_wrapped_dict(self) -> None:
        specs = [_trunk_spec()]
        dumped = dump_current_path_specs(specs)
        parsed = parse_current_path_specs(dumped)
        assert parsed == specs

    @pytest.mark.parametrize("wrapped", [False, True])
    def test_duplicate_path_names(self, wrapped: bool) -> None:
        paths = [_trunk_spec(name="FEED").to_dict(), _sense_spec(name="FEED").to_dict()]
        with pytest.raises(ValueError, match="declares path 'FEED' more than once"):
            parse_current_path_specs({"paths": paths} if wrapped else paths)

    def test_load_from_file(self, tmp_path: Path) -> None:
        specs = [_trunk_spec(), _sense_spec()]
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(json.dumps(dump_current_path_specs(specs)))
        loaded = load_current_path_specs(sidecar)
        assert loaded == specs

    def test_parse_rejects_non_list_non_dict(self) -> None:
        with pytest.raises(ValueError, match="list or a"):
            parse_current_path_specs("not valid")

    def test_from_dict_missing_name_raises(self) -> None:
        with pytest.raises(ValueError, match="missing 'name'"):
            CurrentPathSpec.from_dict({"net": "NET1", "source": {}, "sink": {}})

    def test_from_dict_missing_continuous_a_raises(self) -> None:
        with pytest.raises(ValueError, match="continuous_a"):
            CurrentPathSpec.from_dict(
                {
                    "name": "X",
                    "net": "NET1",
                    "source": {"ref": "J1", "pad": "1"},
                    "sink": {"ref": "J2", "pad": "1"},
                }
            )

    def test_endpoint_label(self) -> None:
        assert PathEndpoint("J1", "2").label() == "J1.2"


# --------------------------------------------------------------------------
# resolve_current_path
# --------------------------------------------------------------------------


class TestResolveCurrentPath:
    def test_t_network_trunk_resolves(self) -> None:
        pcb = _t_network_pcb()
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.ok
        assert r.status == "resolved"
        assert len(r.segments) == 2
        assert r.length_mm == pytest.approx(100.0, abs=1e-6)

    def test_t_network_sense_resolves_through_junction(self) -> None:
        pcb = _t_network_pcb()
        r = resolve_current_path(pcb, _sense_spec())
        assert r.ok
        assert len(r.segments) == 2  # J1 -> junction -> U3
        assert r.length_mm == pytest.approx(60.0, abs=1e-6)

    def test_missing_component_unresolved(self) -> None:
        pcb = _t_network_pcb()
        spec = CurrentPathSpec(
            name="BROKEN",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J99", "1"),
            continuous_a=15.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"
        assert "not found" in r.reason

    def test_missing_pad_unresolved(self) -> None:
        pcb = _t_network_pcb()
        spec = CurrentPathSpec(
            name="BROKEN",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "9"),
            continuous_a=15.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"
        assert "not found" in r.reason

    def test_pad_moved_to_different_net_unresolved(self) -> None:
        """A component replaced with a part on a different net fails closed."""
        pcb = _t_network_pcb()
        # Re-point J2's pad to a different net, simulating a footprint swap.
        fp = pcb.get_footprint("J2")
        assert fp is not None
        other_net = pcb.add_net("OTHER")
        fp.pads[0].net_number = other_net.number
        fp.pads[0].net_name = "OTHER"

        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert "expected" in r.reason

    def test_source_sink_different_nets_unresolved(self) -> None:
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="X1", x=10, y=10, net="OTHERNET")
        spec = CurrentPathSpec(
            name="CROSS",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("X1", "1"),
            continuous_a=1.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"

    def test_no_routed_copper_between_endpoints_unresolved(self) -> None:
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=100, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=10, y=10, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=80, y=80, net="NET1")
        # Net exists (both pads share it) but nothing is routed.
        spec = CurrentPathSpec(
            name="UNROUTED",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=1.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"

    def test_disconnected_islands_unresolved(self) -> None:
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=200, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=10, y=10, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=180, y=90, net="NET1")
        # Routed copper exists on the net, but not connecting these pads.
        pcb.add_trace((10, 10), (30, 10), width=1.0, layer="F.Cu", net="NET1")
        pcb.add_trace((150, 90), (180, 90), width=1.0, layer="F.Cu", net="NET1")
        spec = CurrentPathSpec(
            name="ISLANDS",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=1.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"
        assert "no continuous copper" in r.reason

    def test_loop_reachable_from_endpoints_is_ambiguous(self) -> None:
        """Two parallel routes between the same pads must never silently
        collapse into a single trusted path."""
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=200, height=120, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET2")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET2")
        pcb.add_trace(("J1", "1"), (60, 30), width=1.0, layer="F.Cu", net="NET2")
        pcb.add_trace((60, 30), ("J2", "1"), width=1.0, layer="F.Cu", net="NET2")
        pcb.add_trace(("J1", "1"), (60, 70), width=1.0, layer="F.Cu", net="NET2")
        pcb.add_trace((60, 70), ("J2", "1"), width=1.0, layer="F.Cu", net="NET2")

        spec = CurrentPathSpec(
            name="LOOP",
            net_name="NET2",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=5.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "ambiguous"
        assert "loop" in r.reason

    def test_source_equals_sink_resolves_trivially(self) -> None:
        pcb = _t_network_pcb()
        spec = CurrentPathSpec(
            name="TRIVIAL",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J1", "1"),
            continuous_a=1.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.ok
        assert r.segments == ()
        assert r.length_mm == 0.0


# --------------------------------------------------------------------------
# unmodeled_copper() / STATUS_AMBIGUOUS on same-net arcs and pours (#5273)
# --------------------------------------------------------------------------


class TestUnmodeledCopper:
    """A same-net routed arc or non-keepout pour can form a parallel return
    path around a declared branch -- ``resolve_current_path`` must fail
    closed to ``"ambiguous"`` rather than silently ignore it (#5273)."""

    @staticmethod
    def _add_arc(pcb, *, net_name: str = "NET1", start=(20, 50), mid=(70, 20), end=(120, 50)):
        from kicad_tools.sexp import parse_string

        net = pcb.get_net_by_name(net_name)
        assert net is not None
        pcb._sexp.append(
            parse_string(
                f"(arc (start {start[0]} {start[1]}) (mid {mid[0]} {mid[1]}) "
                f'(end {end[0]} {end[1]}) (width 0.2) (layer "F.Cu") (net {net.number}))'
            )
        )

    @staticmethod
    def _add_zone(pcb, *, net_name: str = "NET1", layer: str = "F.Cu", keepout=None):
        from kicad_tools.schema.pcb import Zone

        net = pcb.get_net_by_name(net_name)
        assert net is not None
        pcb._zones.append(
            Zone(
                net.number,
                net_name,
                layer,
                polygon=[(0, 0), (200, 0), (200, 120), (0, 120)],
                keepout=keepout,
            )
        )

    def test_unmodeled_copper_finds_same_net_arc(self) -> None:
        pcb = _t_network_pcb()
        self._add_arc(pcb)
        found = unmodeled_copper(pcb, "NET1")
        assert len(found) == 1
        assert found[0].kind == "arc"
        assert found[0].layer == "F.Cu"
        assert found[0].location == (20.0, 50.0)

    def test_unmodeled_copper_finds_same_net_pour(self) -> None:
        pcb = _t_network_pcb()
        self._add_zone(pcb)
        found = unmodeled_copper(pcb, "NET1")
        assert len(found) == 1
        assert found[0].kind == "zone"
        assert found[0].layer == "F.Cu"

    def test_keepout_zone_excluded(self) -> None:
        from kicad_tools.schema.pcb import ZoneKeepout

        pcb = _t_network_pcb()
        self._add_zone(pcb, keepout=ZoneKeepout())
        assert unmodeled_copper(pcb, "NET1") == []

    def test_different_net_arc_excluded(self) -> None:
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="X1", x=5, y=5, net="OTHERNET")
        self._add_arc(pcb, net_name="OTHERNET")
        assert unmodeled_copper(pcb, "NET1") == []
        assert len(unmodeled_copper(pcb, "OTHERNET")) == 1

    def test_different_net_pour_in_same_physical_area_excluded(self) -> None:
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="X1", x=5, y=5, net="OTHERNET")
        self._add_zone(pcb, net_name="OTHERNET")
        assert unmodeled_copper(pcb, "NET1") == []
        assert len(unmodeled_copper(pcb, "OTHERNET")) == 1

    def test_no_unmodeled_copper_empty_list(self) -> None:
        pcb = _t_network_pcb()
        assert unmodeled_copper(pcb, "NET1") == []

    def test_resolve_reports_ambiguous_with_same_net_arc(self) -> None:
        pcb = _t_network_pcb()
        self._add_arc(pcb)
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "ambiguous"
        assert "arc" in r.reason

    def test_resolve_reports_ambiguous_with_same_net_pour(self) -> None:
        pcb = _t_network_pcb()
        self._add_zone(pcb)
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "ambiguous"
        assert "zone" in r.reason

    def test_keepout_zone_does_not_make_path_ambiguous(self) -> None:
        from kicad_tools.schema.pcb import ZoneKeepout

        pcb = _t_network_pcb()
        self._add_zone(pcb, keepout=ZoneKeepout())
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.ok

    def test_different_net_arc_does_not_make_path_ambiguous(self) -> None:
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="X1", x=5, y=5, net="OTHERNET")
        self._add_arc(pcb, net_name="OTHERNET")
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.ok

    def test_endpoint_resolution_failure_takes_precedence_over_unmodeled_copper(self) -> None:
        """A broken endpoint stays ``unresolved`` even when the net also
        carries unmodeled copper -- endpoint failures fail closed first."""
        pcb = _t_network_pcb()
        self._add_arc(pcb)
        spec = CurrentPathSpec(
            name="BROKEN",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J99", "1"),
            continuous_a=15.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.status == "unresolved"

    def test_degenerate_self_path_unaffected_by_unmodeled_copper(self) -> None:
        """The ``source == sink`` trivial case never touches the graph, so
        it stays resolved even when the net carries unmodeled copper."""
        pcb = _t_network_pcb()
        self._add_arc(pcb)
        spec = CurrentPathSpec(
            name="TRIVIAL",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J1", "1"),
            continuous_a=1.0,
        )
        r = resolve_current_path(pcb, spec)
        assert r.ok
        assert r.segments == ()

    def test_audit_surfaces_unmodeled_field(self) -> None:
        pcb = _t_network_pcb()
        self._add_arc(pcb)
        audit = audit_current_paths(pcb, [_trunk_spec()])
        assert "NET1" in audit.unmodeled
        assert len(audit.unmodeled["NET1"]) == 1
        assert audit.unmodeled["NET1"][0].kind == "arc"
        assert audit.ambiguous
        assert audit.ambiguous[0].spec.name == "TRUNK"

    def test_audit_unmodeled_empty_when_no_arc_or_pour(self) -> None:
        pcb = _t_network_pcb()
        audit = audit_current_paths(pcb, [_trunk_spec(), _sense_spec()])
        assert audit.unmodeled == {}


class TestPadExtentEndpointBinding:
    """Endpoints attach by pad *extent*, not by an exact center hit (#4980).

    A router may terminate a trace anywhere inside a pad's copper, and a
    wide power pad is routinely entered by several stubs at once. Resolving
    only on an exact center match reported such boards as ``unresolved`` --
    a FALSE fail-closed, which teaches users to delete declarations and is
    every bit as unsafe as the silent pass this model exists to prevent.
    Regression fixture is board09's 2.29 x 2.03 mm shunt pad ``RSH1.4``,
    entered by three stubs 0.015 / 0.785 / 0.815 mm off center.
    """

    @staticmethod
    def _round_terminal_pcb(end_x: float):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=160, height=85, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
        terminal = pcb.get_footprint("J2")
        assert terminal is not None
        pad = terminal.pads[0]
        pad.size = (3.0, 3.0)
        pad.drill = 2.2
        pcb.add_trace((20, 50), (end_x, 50), width=5.5, layer="F.Cu", net="NET1")
        return pcb, pad

    @pytest.mark.parametrize(
        ("end_x", "resolved"), [(118.45, True), (118.0, False), (115.0, False)]
    )
    def test_round_pth_under_track_end_cap(self, end_x: float, resolved: bool) -> None:
        # At 118.45 copper reaches the full circumference of the drill. At
        # 118.0 it contacts only part of the barrel, and 115.0 misses the land.
        pcb, _ = self._round_terminal_pcb(end_x)
        assert resolve_current_path(pcb, _trunk_spec()).ok is resolved

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(("end_x", "bonded"), [(118.0, True), (115.0, False)])
    def test_unattached_terminal_diagnostic(self, end_x, bonded, reverse):
        from dataclasses import replace

        pcb, _ = self._round_terminal_pcb(end_x)
        spec = _trunk_spec()
        if reverse:
            spec = replace(spec, source=spec.sink, sink=spec.source)
        result = resolve_current_path(pcb, spec)
        label = "source pad J2.1" if reverse else "sink pad J2.1"
        assert result.status == "unresolved"
        if bonded:
            assert f"{label} touches routed copper" in result.reason
            assert "no modeled terminal attachment" in result.reason
        else:
            assert f"{label} has no routed copper touching it" in result.reason

    @pytest.mark.parametrize("geometry", ["shape", "slot", "offset", "nonplated", "second_track"])
    def test_end_cap_requires_one_track_at_a_round_plated_drill(self, geometry: str) -> None:
        pcb, pad = self._round_terminal_pcb(118.45)
        if geometry == "shape":
            # Circular control: only the pad shape changes below.
            assert resolve_current_path(pcb, _trunk_spec()).ok
            pad.shape = "rect"
        elif geometry == "slot":
            pad.drill_size = (2.2, 2.6)
        elif geometry == "offset":
            pad.drill_offset = (0.5, 0.0)
        elif geometry == "nonplated":
            pad.type = "np_thru_hole"
        elif geometry == "second_track":
            pcb.add_trace((121.55, 50), (130, 50), width=5.5, layer="B.Cu", net="NET1")
        r = resolve_current_path(pcb, _trunk_spec())
        assert not r.ok
        if geometry in ("shape", "second_track"):
            assert r.status == "unresolved"
            assert "no modeled terminal attachment" in r.reason

    @pytest.mark.parametrize(
        ("start", "end", "expected"),
        [
            ((110.0, 50.0), (118.45, 50.0), (118.45, 50.0, "F.Cu")),
            ((119.0, 50.0), (121.0, 50.0), None),
        ],
    )
    def test_end_cap_binds_only_one_enclosing_end(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        expected: tuple[float, float, str] | None,
    ) -> None:
        """Both ends of a short segment enclosing the barrel bind nothing.

        Called through the helper directly: with both ends inside the pad the
        public resolver attaches through the pad extent, and moving the only
        trace disconnects J1, so an unresolved result would not isolate this
        guard.
        """
        from kicad_tools.router.current_paths import _single_barrel_contact
        from kicad_tools.validate.connectivity import ConnectivityValidator
        from kicad_tools.validate.copper_contact import PAD, build_copper_contact_graph

        pcb, pad = self._round_terminal_pcb(118.45)
        (segment,) = pcb.segments
        segment.start, segment.end = start, end
        pad_key = next(
            (i, j)
            for i, fp in enumerate(pcb.footprints)
            for j, candidate in enumerate(fp.pads)
            if candidate is pad
        )
        contacts = build_copper_contact_graph(
            ConnectivityValidator(pcb), pad.net_number, with_bonds=True
        )
        index = next(
            i for i, item in enumerate(contacts.items) if item.kind == PAD and item.key == pad_key
        )
        assert sum(index in bond for bond in contacts.bonds) == 1
        assert _single_barrel_contact(pad, pad_key, lambda: contacts) == expected

    @staticmethod
    def _wide_pad_pcb(*, offsets: tuple[float, ...], pad_size=(2.29, 2.03)):
        """J1 -> J2, where the J1 end fans into ``offsets`` stubs on its pad."""
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=200, height=120, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
        j1 = pcb.get_footprint("J1")
        assert j1 is not None
        j1.pads[0].shape = "roundrect"
        j1.pads[0].size = pad_size

        # Each stub starts ON the pad (dx from its center) and drops to the
        # y=60 rail, which then runs to J2. The pad's own copper is what
        # joins the stubs -- there is no trace between them.
        for dx in offsets:
            pcb.add_trace((20 + dx, 50), (20 + dx, 60), width=0.6, layer="F.Cu", net="NET1")
        for i in range(len(offsets) - 1):
            pcb.add_trace(
                (20 + offsets[i], 60),
                (20 + offsets[i + 1], 60),
                width=2.0,
                layer="F.Cu",
                net="NET1",
            )
        pcb.add_trace((20 + offsets[-1], 60), ("J2", "1"), width=2.0, layer="F.Cu", net="NET1")
        return pcb

    def test_offcenter_stub_on_pad_resolves(self) -> None:
        """A single stub 0.015 mm off center is on the pad, not unresolved."""
        pcb = self._wide_pad_pcb(offsets=(0.015,))
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "resolved", r.reason

    def test_stub_outside_pad_still_fails_closed(self) -> None:
        """The fix must not degrade into "near enough" -- 5 mm away is not on it."""
        pcb = self._wide_pad_pcb(offsets=(5.0,))
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert "no routed copper touching it" in r.reason

    def test_pad_edge_is_inside_and_just_beyond_is_not(self) -> None:
        """Containment is the pad's real extent: half-width 1.145 mm here."""
        assert resolve_current_path(self._wide_pad_pcb(offsets=(1.14,)), _trunk_spec()).ok
        assert not resolve_current_path(self._wide_pad_pcb(offsets=(1.16,)), _trunk_spec()).ok

    def test_multiple_stubs_on_one_pad_are_shorted_by_it(self) -> None:
        """board09's case: three stubs into one shunt pad, none at its center.

        Only the pad connects them, so without pad-extent binding the trunk
        is split across three graph components and never resolves.
        """
        pcb = self._wide_pad_pcb(offsets=(-0.785, 0.015, 0.815))
        r = resolve_current_path(pcb, _trunk_spec())
        # The three stubs plus the y=60 rail form a genuine parallel loop
        # through the pad, which the model reports rather than collapsing.
        assert r.status == "ambiguous", r.reason
        assert "loop" in r.reason

    def test_pad_short_never_appears_as_a_covered_segment(self) -> None:
        """Pad shorts are pseudo-edges: nothing can check their width."""
        pcb = self._wide_pad_pcb(offsets=(0.015,))
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.ok
        assert all(hasattr(s, "width") for s in r.segments)
        assert r.length_mm == pytest.approx(sum(_seg_len(s) for s in r.segments))

    def test_rotated_pad_extent_follows_the_pad(self) -> None:
        """A 90-degree pad rotation swaps which offsets land on the copper."""
        # 0.9 mm off center along x: inside a 2.29-wide pad, outside the
        # 2.03-tall one once that extent is rotated onto the x axis.
        upright = self._wide_pad_pcb(offsets=(1.1,))
        assert resolve_current_path(upright, _trunk_spec()).ok

        rotated = self._wide_pad_pcb(offsets=(1.1,))
        fp = rotated.get_footprint("J1")
        assert fp is not None
        fp.pads[0].size = (2.29, 1.0)
        fp.pads[0].rotation = 90.0
        r = resolve_current_path(rotated, _trunk_spec())
        assert r.status == "unresolved", "the 1.0 mm-wide axis now faces x"


# --------------------------------------------------------------------------
# audit_current_paths
# --------------------------------------------------------------------------


class TestAuditCurrentPaths:
    def test_t_network_fully_covered(self) -> None:
        pcb = _t_network_pcb()
        audit = audit_current_paths(pcb, [_trunk_spec(), _sense_spec()])
        assert audit.all_resolved
        assert audit.fully_covered
        assert audit.uncovered == {}

    def test_uncovered_copper_reported(self) -> None:
        """A declared trunk that doesn't account for the sense spur reports it."""
        pcb = _t_network_pcb()
        audit = audit_current_paths(pcb, [_trunk_spec()])
        assert "NET1" in audit.uncovered
        assert len(audit.uncovered["NET1"]) == 1  # the sense spur segment

    def test_net_with_no_declared_path_not_reported(self) -> None:
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="X1", x=5, y=5, net="UNRELATED")
        _add_pad_footprint(pcb, ref="X2", x=15, y=15, net="UNRELATED")
        pcb.add_trace(("X1", "1"), ("X2", "1"), width=0.2, layer="F.Cu", net="UNRELATED")
        audit = audit_current_paths(pcb, [_trunk_spec(), _sense_spec()])
        assert "UNRELATED" not in audit.uncovered

    def test_unresolved_and_ambiguous_properties(self) -> None:
        pcb = _t_network_pcb()
        broken = CurrentPathSpec(
            name="BROKEN",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J99", "1"),
            continuous_a=1.0,
        )
        audit = audit_current_paths(pcb, [_trunk_spec(), broken])
        assert not audit.all_resolved
        assert len(audit.unresolved) == 1
        assert audit.unresolved[0].spec.name == "BROKEN"
        assert audit.ambiguous == []

    def test_route_time_and_post_write_audit_agree(self) -> None:
        """Two independently-constructed boards with identical routed copper
        produce identical audit results -- the audit is a pure function of
        board content + declared specs, with no hidden route-time state.

        This is the "route-time intent and independent final-copper audit
        agree on the branch/path assignments" acceptance criterion: calling
        :func:`audit_current_paths` "at route time" (on the board just
        built) and again as an "independent final-copper audit" (on a
        freshly, independently constructed board with the same routed
        geometry -- standing in for a later, separate load of the written
        file) must agree exactly on status, segment coverage, and length.
        """
        specs = [_trunk_spec(), _sense_spec()]

        route_time_pcb = _t_network_pcb()
        route_time_audit = audit_current_paths(route_time_pcb, specs)

        independent_pcb = _t_network_pcb()
        independent_audit = audit_current_paths(independent_pcb, specs)

        assert [r.status for r in route_time_audit.resolutions] == [
            r.status for r in independent_audit.resolutions
        ]
        assert [len(r.segments) for r in route_time_audit.resolutions] == [
            len(r.segments) for r in independent_audit.resolutions
        ]
        assert [round(r.length_mm, 3) for r in route_time_audit.resolutions] == [
            round(r.length_mm, 3) for r in independent_audit.resolutions
        ]
        assert set(route_time_audit.uncovered) == set(independent_audit.uncovered)


# --------------------------------------------------------------------------
# reinforcement_eligible_segment_ids
# --------------------------------------------------------------------------


class TestReinforcementEligibleSegmentIds:
    def test_only_eligible_resolved_path_segments_included(self) -> None:
        pcb = _t_network_pcb()
        trunk = _trunk_spec()
        sense = _sense_spec()
        trunk_res = resolve_current_path(pcb, trunk)
        sense_res = resolve_current_path(pcb, sense)

        eligible = reinforcement_eligible_segment_ids(pcb, [trunk, sense])
        assert eligible == {id(s) for s in trunk_res.segments}
        # The sense-only segment (not shared with the trunk) is excluded.
        sense_only = {id(s) for s in sense_res.segments} - {id(s) for s in trunk_res.segments}
        assert sense_only.isdisjoint(eligible)
        assert sense_only  # sanity: the sense spur does have a private segment

    def test_unresolved_eligible_spec_contributes_nothing(self) -> None:
        pcb = _t_network_pcb()
        broken_trunk = CurrentPathSpec(
            name="BROKEN_TRUNK",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J404", "1"),
            continuous_a=15.0,
            reinforcement_eligible=True,
        )
        eligible = reinforcement_eligible_segment_ids(pcb, [broken_trunk])
        assert eligible == set()

    def test_empty_specs_yields_empty_set(self) -> None:
        pcb = _t_network_pcb()
        assert reinforcement_eligible_segment_ids(pcb, []) == set()


class TestPhysicalLayerGraph:
    @pytest.mark.parametrize("bridge", ["missing", "wrong-net", "blind", "malformed", "valid"])
    def test_cross_layer_t_requires_real_bridge(self, bridge):
        pcb = _t_network_pcb()
        pcb.segments[1].layer = "B.Cu"
        if bridge != "missing":
            via = pcb.add_via(60, 50, net="OTHER" if bridge == "wrong-net" else "NET1")
            if bridge == "blind":
                via.layers = ["F.Cu", "In1.Cu"]
            if bridge == "malformed":
                via.layers = ["F.Cu", "garbage", "B.Cu"]
        resolution = resolve_current_path(pcb, _trunk_spec())
        assert resolution.status == ("resolved" if bridge == "valid" else "unresolved")
        if bridge == "valid":
            assert {id(s) for s in resolution.segments} == {id(s) for s in pcb.segments[:2]}
            assert resolution.length_mm == pytest.approx(100)
        else:
            assert not reinforcement_eligible_segment_ids(pcb, [_trunk_spec()])

    @staticmethod
    def _interior_pcb(*, split=False, reverse=False, receiving_layer="B.Cu"):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(layers=4)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
        pcb.add_trace((20, 50), (60, 50), width=3, layer="F.Cu", net="NET1")
        pieces = [((40, 50), (60, 50)), ((60, 50), (120, 50))] if split else [((40, 50), (120, 50))]
        for start, end in pieces:
            pcb.add_trace(start, end, width=3, layer=receiving_layer, net="NET1")
        pcb.add_via(60, 50, net="NET1")
        if reverse:
            pcb._segments.reverse()
            for seg in pcb.segments:
                seg.start, seg.end = seg.end, seg.start
        return pcb

    @pytest.mark.parametrize("split", [False, True])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_interior_via_original_evidence(self, split, reverse):
        pcb = self._interior_pcb(split=split, reverse=reverse)
        original_ids = {id(seg) for seg in pcb.segments}
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        expected = [
            s
            for s in pcb.segments
            if not (split and max(s.start[0], s.end[0]) == 60 and s.layer == "B.Cu")
        ]
        assert {id(s) for s in result.segments} == {id(s) for s in expected}
        assert result.length_mm == pytest.approx(sum(_seg_len(s) for s in expected))
        assert reinforcement_eligible_segment_ids(pcb, [_trunk_spec()]) == {id(s) for s in expected}
        audit = audit_current_paths(pcb, [_trunk_spec()])
        assert {id(s) for s in audit.uncovered.get("NET1", [])} == original_ids - {
            id(s) for s in expected
        }

    @pytest.mark.parametrize(
        "receiving_layer,span,expected",
        [
            ("In1.Cu", ["F.Cu", "B.Cu"], "resolved"),
            ("In1.Cu", ["F.Cu", "In1.Cu"], "resolved"),
            ("B.Cu", ["F.Cu", "In1.Cu"], "unresolved"),
            ("In1.Cu", ["In2.Cu", "B.Cu"], "unresolved"),
        ],
    )
    def test_interior_via_span(self, receiving_layer, span, expected):
        pcb = self._interior_pcb(receiving_layer=receiving_layer)
        pcb.vias[0].layers = span
        assert resolve_current_path(pcb, _trunk_spec()).status == expected

    def test_split_edges_count_as_distinct_cycle_edges(self):
        pcb = self._interior_pcb()
        # Three via contacts split the SAME B.Cu segment. Counting original
        # segment IDs undercounts graph edges and misses this physical cycle.
        pcb.add_trace((60, 50), (100, 50), width=3, layer="F.Cu", net="NET1")
        pcb.add_via(80, 50, net="NET1")
        pcb.add_via(100, 50, net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"
        pcb._segments.reverse()
        assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"

    def test_unused_vias_split_evidence_without_duplicate_accounting(self):
        pcb = _t_network_pcb()
        for x in (30, 40, 50):
            pcb.add_via(x, 50, net="NET1")
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        assert len(result.segments) == 2
        assert result.length_mm == pytest.approx(100)
        assert audit_current_paths(pcb, [_trunk_spec(), _sense_spec()]).fully_covered

    @pytest.mark.parametrize(
        "width,net,span,reverse,expected",
        [
            (2.45, "NET1", ("F.Cu", "B.Cu"), False, "resolved"),
            (2.45, "NET1", ("F.Cu", "B.Cu"), True, "resolved"),
            (1.95, "NET1", ("F.Cu", "B.Cu"), False, "unresolved"),
            (2.45, "OTHER", ("F.Cu", "B.Cu"), False, "unresolved"),
            (2.45, "NET1", ("In2.Cu", "B.Cu"), False, "unresolved"),
        ],
    )
    def test_offset_endpoint_covers_via_drill(self, width, net, span, reverse, expected):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(layers=4)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50.632, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=100, y=50, net="NET1")
        endpoints = [(20, 50.632), (60, 50.632)]
        if reverse:
            endpoints.reverse()
        pcb.add_trace(*endpoints, width=width, layer="In1.Cu", net="NET1")
        pcb.add_trace((60, 50), (100, 50), width=1, layer="F.Cu", net="NET1")
        pcb.add_via(60, 50, size=1.6, drill=0.8, layers=span, net=net)
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.status == expected
        if result.ok:
            assert {id(s) for s in result.segments} == {id(s) for s in pcb.segments}
            assert len(result.layer_changes) == 1
            assert result.layer_changes[0].count == 1
            assert result.layer_changes[0].drill == pytest.approx(0.8)
            # A second bridge across the layers creates a real parallel path.
            pcb.add_via(30, 50.632, size=1.6, drill=0.8, net=net)
            pcb.add_trace((30, 50.632), (100, 50), width=1, layer="F.Cu", net=net)
            assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"

    def _offset_via_pcb(self, end=(60, 50.632), start=(20, 50.632)):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(layers=4)
        _add_pad_footprint(pcb, ref="J1", x=start[0], y=start[1], net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=100, y=50, net="NET1")
        pcb.add_trace(start, end, width=2.45, layer="In1.Cu", net="NET1")
        pcb.add_trace((60, 50), (100, 50), width=1, layer="F.Cu", net="NET1")
        pcb.add_via(60, 50, size=1.6, drill=0.8, net="NET1")
        return pcb

    @pytest.mark.parametrize("split", [False, True])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_horizontal_offset_landing_keeps_all_copper(self, split, reverse):
        pcb = self._offset_via_pcb()
        if split:
            vertex = (59.6, 50.632)
            pcb.segments[0].end = vertex
            pcb.add_trace(vertex, (60, 50.632), width=2.45, layer="In1.Cu", net="NET1")
        if reverse:
            pcb._segments.reverse()
            for segment in pcb.segments:
                segment.start, segment.end = segment.end, segment.start
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        assert result.length_mm == pytest.approx(80)
        assert [change.count for change in result.layer_changes] == [1]
        assert audit_current_paths(pcb, [_trunk_spec()]).fully_covered

    def test_straight_stub_keeps_offset_via_contact(self):
        pcb = self._offset_via_pcb()
        pcb.add_trace((60, 50.632), (62, 50.632), width=2.45, layer="In1.Cu", net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "resolved"
        pcb.add_via(30, 50.632, size=1.6, drill=0.8, net="NET1")
        pcb.add_trace((30, 50.632), (100, 50), width=1, layer="F.Cu", net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"

    def test_diagonal_split_keeps_length(self):
        def length(split):
            pcb = self._offset_via_pcb(start=(20, 10.632))
            if split:
                pcb.segments[0].end = (59.5, 50.132)
                pcb.add_trace((59.5, 50.132), (60, 50.632), width=2.45, layer="In1.Cu", net="NET1")
            result = resolve_current_path(pcb, _trunk_spec())
            assert result.status == "resolved"
            return result.length_mm

        assert length(True) == pytest.approx(length(False))

    def test_interior_via_nearby_is_not_contact(self):
        pcb = self._interior_pcb()
        pcb.vias[0].position = (60, 50.01)
        assert not resolve_current_path(pcb, _trunk_spec()).ok

    @pytest.mark.parametrize(
        "pad_type,layers,expected",
        [
            ("thru_hole", ["*.Cu"], "resolved"),
            ("smd", ["F.Cu"], "unresolved"),
            ("np_thru_hole", ["*.Cu"], "unresolved"),
        ],
    )
    def test_actual_intermediate_pad_copper_bridges_layers(self, pad_type, layers, expected):
        pcb = _t_network_pcb()
        pcb.segments[1].layer = "B.Cu"
        _add_pad_footprint(pcb, ref="TP1", x=60, y=50, net="NET1")
        pad = pcb.get_footprint("TP1").pads[0]
        pad.type, pad.layers = pad_type, layers
        assert resolve_current_path(pcb, _trunk_spec()).status == expected

    def test_distinct_pads_at_same_xy_do_not_make_self_path(self):
        pcb = _t_network_pcb()
        _add_pad_footprint(pcb, ref="BACK", x=20, y=50, net="NET1")
        for ref, layer in (("J1", "F.Cu"), ("BACK", "B.Cu")):
            pad = pcb.get_footprint(ref).pads[0]
            pad.type, pad.layers = "smd", [layer]
        pcb.add_trace((20, 50), (20, 40), width=1, layer="B.Cu", net="NET1")
        spec = CurrentPathSpec(
            name="opposite",
            net_name="NET1",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("BACK", "1"),
            continuous_a=1,
        )
        assert resolve_current_path(pcb, spec).status == "unresolved"

    def test_pad_internal_star_does_not_manufacture_cycle(self):
        pcb = _t_network_pcb()
        # Both endpoints are within J1's copper. The pad already shorts
        # these points, so this internal stub is not a physical return path.
        pcb.add_trace((20, 50), (20.2, 50), width=1, layer="F.Cu", net="NET1")
        pcb.add_trace((20.2, 50), (20.2, 40), width=1, layer="F.Cu", net="NET1")
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        assert len({id(s) for s in result.segments}) == len(result.segments)
        # Rejoining outside the pad is a real parallel route and stays ambiguous.
        pcb.add_trace((20.2, 40), (60, 50), width=1, layer="F.Cu", net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"

    @pytest.mark.parametrize("shape", ["custom", "trapezoid"])
    def test_unsupported_pad_shapes_fail_closed(self, shape):
        pcb = _t_network_pcb()
        pcb.get_footprint("J1").pads[0].shape = shape
        assert resolve_current_path(pcb, _trunk_spec()).status == "unresolved"

    def _collector_board(self, start, rotation=0, tab_start=0.4):
        from kicad_tools.sexp import parse_string

        pcb = _t_network_pcb()
        pad = pcb.get_footprint("J1").pads[0]
        pad.type, pad.shape, pad.drill = "smd", "custom", 0.0
        pad.layers, pad.rotation = ["F.Cu"], rotation
        pad._sexp_node = parse_string(
            f'(pad "1" smd custom (at 0 0 {rotation}) (size 1 1) (layers "F.Cu")'
            " (options (clearance outline) (anchor rect))"
            f" (primitives (gr_poly (pts (xy {tab_start} -0.75) (xy 3 -0.75)"
            f" (xy 3 0.75) (xy {tab_start} 0.75)) (width 0) (fill yes))))"
        )
        pcb.segments[0].start = start
        return pcb

    @pytest.mark.parametrize(
        ("start", "rotation", "tab_start", "status"),
        [
            ((22.25, 50.4), 0, 0.4, "resolved"),
            ((20.4, 47.75), 90, 0.4, "resolved"),
            ((20.0, 50.7), 0, 0.4, "unresolved"),  # Empty bounding-box corner.
            ((22.25, 50.4), 0, 1.0, "unresolved"),  # Island separated from anchor.
        ],
    )
    def test_custom_collector_contact(self, start, rotation, tab_start, status):
        pcb = self._collector_board(start, rotation, tab_start)
        assert resolve_current_path(pcb, _trunk_spec()).status == status

    def test_custom_collector_lateral_track_contact(self):
        pcb = self._collector_board((22.25, 50.4))
        pcb.add_trace((21, 49), (22, 49), width=1, layer="F.Cu", net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "unresolved"

    def test_custom_collector_overlapping_via_ring(self):
        pcb = self._collector_board((22.25, 50.4))
        pcb.add_via(21, 48.9, size=1.2, drill=0.3, net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == "unresolved"

    def test_roundrect_clipped_corner_not_copper(self):
        pcb = _t_network_pcb()
        pad = pcb.get_footprint("J1").pads[0]
        pad.shape, pad.size, pad.roundrect_rratio = "roundrect", (2, 2), 0.5
        pcb.segments[0].start = (20.95, 50.95)
        assert not resolve_current_path(pcb, _trunk_spec()).ok

    def test_duplicate_physical_pad_number_is_not_guessed(self):
        from copy import deepcopy

        pcb = _t_network_pcb()
        fp = pcb.get_footprint("J1")
        fp.pads.append(deepcopy(fp.pads[0]))
        assert resolve_current_path(pcb, _trunk_spec()).status == "unresolved"

    def test_board09_via_array_resolves_and_is_read_only(self):
        """Issue #5197: a benign parallel via array must not force 'ambiguous'.

        ``RSH1.4`` fans into three parallel vias reunited by a wide ``B.Cu``
        trace -- standard high-current practice, not an alternate operating
        mode. Before #5197 this made the WHOLE net ambiguous, including
        unrelated low-current taps that never touch the array.
        """
        from pathlib import Path

        from kicad_tools.schema.pcb import PCB

        board = (
            Path(__file__).resolve().parents[1]
            / "boards/09-usbc-pd-power/output/usbc_pd_power.kicad_pcb"
        )
        before = board.read_bytes()
        pcb = PCB.load(board)
        trunk = CurrentPathSpec(
            name="output",
            net_name="+5V_OUT",
            source=PathEndpoint("RSH1", "4"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=3,
        )
        result = resolve_current_path(pcb, trunk)
        assert result.status == "resolved"
        assert result.segments
        assert result.length_mm > 0.0

        # Unrelated low-current taps sharing the same array-tainted source
        # pad must resolve too -- the array is not "the whole net".
        for sink_ref, sink_pad in (("R16", "1"), ("U3", "8")):
            tap = CurrentPathSpec(
                name=f"tap-{sink_ref}",
                net_name="+5V_OUT",
                source=PathEndpoint("RSH1", "4"),
                sink=PathEndpoint(sink_ref, sink_pad),
                continuous_a=0.02,
            )
            assert resolve_current_path(pcb, tap).status == "resolved"

        assert board.read_bytes() == before

    def test_board09_ordinary_branch_endpoint_is_not_a_fanout(self):
        """Issue #4980: an ordinary branching pad must not be forced 'ambiguous'.

        ``RSH1.1`` (the ``VOUT_PRE`` force-in shunt terminal) has exactly two
        arms: the 2.0 mm force trunk continuing to ``L1.2``, and an unrelated
        0.25 mm sense/feedback tap that happens to drop through a single via
        to reach an inner layer. That single via-tap arm is not a second
        via-array leg -- ``_endpoint_via_array``'s own proof correctly
        rejects it as an array, but the coarser "any arm touches any via"
        fallback in ``resolve_current_path`` used to treat the mere presence
        of one via anywhere on the endpoint's arms as an unproved *damaged*
        array and force the whole declaration ambiguous. ``R7.1`` (the
        feedback-tap endpoint) has the same shape: one dangling stub to a
        pad with nothing else attached, plus one single via-tap arm.
        Neither hub has two independent via-array-leg candidates, so neither
        should trip the fanout fallback.
        """
        from pathlib import Path

        from kicad_tools.schema.pcb import PCB

        board = (
            Path(__file__).resolve().parents[1]
            / "boards/09-usbc-pd-power/output/usbc_pd_power.kicad_pcb"
        )
        before = board.read_bytes()
        pcb = PCB.load(board)

        force = CurrentPathSpec(
            name="vout_pre_force",
            net_name="VOUT_PRE",
            source=PathEndpoint("L1", "2"),
            sink=PathEndpoint("RSH1", "1"),
            continuous_a=3,
        )
        force_result = resolve_current_path(pcb, force)
        assert force_result.status == "resolved"
        assert force_result.segments
        assert force_result.length_mm > 0.0

        feedback = CurrentPathSpec(
            name="vout_pre_feedback",
            net_name="VOUT_PRE",
            source=PathEndpoint("L1", "2"),
            sink=PathEndpoint("R7", "1"),
            continuous_a=0.001,
            reinforcement_eligible=False,
        )
        feedback_result = resolve_current_path(pcb, feedback)
        assert feedback_result.status == "resolved"

        assert board.read_bytes() == before

    def test_transitive_pad_union_does_not_erase_external_return(self):
        pcb = _t_network_pcb()
        pcb.get_footprint("J1").pads[0].size = (1.6, 1.6)
        for ref, x, y in (("TP1", 21, 51), ("TP2", 22, 50)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net="NET1")
            pcb.get_footprint(ref).pads[0].size = (1.6, 1.6)
        for start, end in [
            ((20, 50), (20.5, 50.5)),
            ((20.5, 50.5), (21.5, 50.5)),
            ((21.5, 50.5), (22, 50)),
        ]:
            pcb.add_trace(start, end, width=0.1, layer="F.Cu", net="NET1")
        # The existing trunk crosses outside the joined pad copper at (21,50).
        # Its endpoints collapse transitively but it must remain a self-loop.
        assert resolve_current_path(pcb, _trunk_spec()).status == "ambiguous"

    def test_disabled_copper_layer_is_not_bridged_by_wildcard_pad(self):
        pcb = _t_network_pcb()
        pcb.segments[0].layer = "In1.Cu"  # absent on this two-layer board
        pcb.segments[1].layer = "In1.Cu"
        assert resolve_current_path(pcb, _trunk_spec()).status == "unresolved"

    @pytest.mark.parametrize("layer,expected", [("F.Cu", "ambiguous"), ("B.Cu", "resolved")])
    def test_interior_crossing_cannot_hide_parallel_route(self, layer, expected):
        pcb = _t_network_pcb()
        # This return crosses the trunk interior at (40,50). The source
        # through-hole pad connects either layer, but only F.Cu rejoins it.
        pcb.add_trace((20, 50), (40, 40), width=1, layer=layer, net="NET1")
        pcb.add_trace((40, 40), (40, 60), width=1, layer=layer, net="NET1")
        assert resolve_current_path(pcb, _trunk_spec()).status == expected

    @pytest.mark.parametrize("split_inside_pad", [False, True])
    def test_pad_internal_piece_does_not_cover_external_spur(self, split_inside_pad):
        pcb = _t_network_pcb()
        pcb.add_trace((20, 50), (20, 40), width=0.1, layer="F.Cu", net="NET1")
        spur = pcb.segments[-1]
        if split_inside_pad:
            pcb.add_via(20, 49.8, net="NET1")
        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        assert result.length_mm == pytest.approx(100)
        assert {id(s) for s in result.segments} == {id(s) for s in pcb.segments[:2]}
        audit = audit_current_paths(pcb, [_trunk_spec(), _sense_spec()])
        assert [id(s) for s in audit.uncovered["NET1"]] == [id(spur)]
        assert id(spur) not in reinforcement_eligible_segment_ids(pcb, [_trunk_spec()])


# --------------------------------------------------------------------------
# Pulsed / duty-cycled declarations (Issue #4980)
# --------------------------------------------------------------------------


def _pulsed_spec(**overrides) -> CurrentPathSpec:
    kwargs = {
        "name": "INRUSH",
        "net_name": "NET1",
        "source": PathEndpoint("J1", "1"),
        "sink": PathEndpoint("J2", "1"),
        "continuous_a": 3.0,
        "pulsed_a": 18.0,
        "duty_cycle": 0.08,
        "pulse_duration_s": 0.002,
        "reinforcement_eligible": True,
    }
    kwargs.update(overrides)
    return CurrentPathSpec(**kwargs)


class TestPulsedDeclarationValidation:
    """A half-declared waveform fails closed at construction/load time."""

    def test_duty_cycle_without_pulsed_a_rejected(self) -> None:
        with pytest.raises(ValueError, match="duty_cycle.*without"):
            _pulsed_spec(pulsed_a=None, duty_cycle=0.5, pulse_duration_s=None)

    def test_pulse_duration_without_pulsed_a_rejected(self) -> None:
        with pytest.raises(ValueError, match="pulse_duration_s.*without"):
            _pulsed_spec(pulsed_a=None, duty_cycle=None, pulse_duration_s=0.01)

    def test_pulsed_below_continuous_rejected(self) -> None:
        with pytest.raises(ValueError, match="below 'continuous_a'"):
            _pulsed_spec(continuous_a=10.0, pulsed_a=5.0)

    def test_duty_cycle_out_of_range_rejected(self) -> None:
        with pytest.raises(ValueError, match="duty_cycle"):
            _pulsed_spec(duty_cycle=1.5)
        with pytest.raises(ValueError, match="duty_cycle"):
            _pulsed_spec(duty_cycle=0.0)

    def test_non_positive_pulse_duration_rejected(self) -> None:
        with pytest.raises(ValueError, match="pulse_duration_s"):
            _pulsed_spec(pulse_duration_s=0.0)

    def test_non_positive_continuous_rejected(self) -> None:
        with pytest.raises(ValueError, match="continuous_a"):
            _pulsed_spec(continuous_a=0.0, pulsed_a=None, duty_cycle=None, pulse_duration_s=None)

    def test_from_dict_rejects_non_numeric_duty_cycle(self) -> None:
        with pytest.raises(ValueError, match="duty_cycle"):
            CurrentPathSpec.from_dict(
                {
                    "name": "X",
                    "net": "NET1",
                    "source": {"ref": "J1", "pad": "1"},
                    "sink": {"ref": "J2", "pad": "1"},
                    "continuous_a": 1.0,
                    "pulsed_a": 5.0,
                    "duty_cycle": "half",
                }
            )

    def test_from_dict_rejects_half_declared_waveform(self) -> None:
        with pytest.raises(ValueError, match="pulse_duration_s.*without"):
            CurrentPathSpec.from_dict(
                {
                    "name": "X",
                    "net": "NET1",
                    "source": {"ref": "J1", "pad": "1"},
                    "sink": {"ref": "J2", "pad": "1"},
                    "continuous_a": 1.0,
                    "pulse_duration_s": 0.01,
                }
            )


class TestPulsedSerialization:
    def test_round_trip_preserves_waveform_fields(self) -> None:
        spec = _pulsed_spec()
        restored = CurrentPathSpec.from_dict(spec.to_dict())
        assert restored == spec
        assert restored.duty_cycle == pytest.approx(0.08)
        assert restored.pulse_duration_s == pytest.approx(0.002)

    def test_sidecar_round_trip(self, tmp_path: Path) -> None:
        specs = [_trunk_spec(), _pulsed_spec()]
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(json.dumps(dump_current_path_specs(specs)))
        assert load_current_path_specs(sidecar) == specs

    def test_continuous_only_sidecar_is_unchanged_by_the_new_fields(self) -> None:
        """A pre-existing continuous-only declaration still parses and keeps
        every waveform field at ``None`` (backward compatible)."""
        spec = CurrentPathSpec.from_dict(
            {
                "name": "TRUNK",
                "net": "NET1",
                "source": {"ref": "J1", "pad": "1"},
                "sink": {"ref": "J2", "pad": "1"},
                "continuous_a": 15.0,
                "reinforcement_eligible": True,
            }
        )
        assert spec.pulsed_a is None
        assert spec.duty_cycle is None
        assert spec.pulse_duration_s is None


class TestThermalDesignCurrent:
    def test_continuous_only_uses_its_own_current(self) -> None:
        thermal = _trunk_spec(current_a=15.0).thermal_design_current()
        assert thermal.basis == THERMAL_BASIS_CONTINUOUS
        assert thermal.current_a == pytest.approx(15.0)
        assert thermal.assumption == ""

    def test_duty_cycle_gives_rms_not_peak_and_not_average(self) -> None:
        """18A peak at 8% duty over a 3A baseline -> sqrt(.08*324+.92*9) RMS."""
        thermal = _pulsed_spec().thermal_design_current()
        assert thermal.basis == THERMAL_BASIS_RMS
        assert thermal.current_a == pytest.approx(5.848, abs=0.005)
        # Strictly between the naive average (4.2A) and the peak (18A).
        assert 4.2 < thermal.current_a < 18.0
        assert thermal.assumption == ""

    def test_rms_never_drops_below_the_declared_continuous_current(self) -> None:
        thermal = _pulsed_spec(duty_cycle=0.0001).thermal_design_current()
        assert thermal.current_a >= 3.0

    def test_pulse_without_duty_is_sized_at_peak_and_says_so(self) -> None:
        thermal = _pulsed_spec(duty_cycle=None).thermal_design_current()
        assert thermal.basis == THERMAL_BASIS_PEAK_AS_CONTINUOUS
        assert thermal.current_a == pytest.approx(18.0)
        assert "duty_cycle" in thermal.assumption

    def test_full_duty_pulse_is_its_peak(self) -> None:
        thermal = _pulsed_spec(duty_cycle=1.0).thermal_design_current()
        assert thermal.current_a == pytest.approx(18.0)

    def test_description_names_the_waveform(self) -> None:
        assert "RMS" in _pulsed_spec().thermal_design_current().description
        assert "continuous" in _trunk_spec().thermal_design_current().description


# --------------------------------------------------------------------------
# Doubled copper / simple parallel groups (Issue #8790)
# --------------------------------------------------------------------------


def _doubled_pcb(*, widths=(2.0, 2.0), vias=(), second_xs=None):
    """J1 (20,50) -> J2 (32,50): a B.Cu run plus an F.Cu copy of it."""
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=100, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    xs = [20, *sorted(vias), 32]
    for a, b in zip(xs, xs[1:], strict=False):
        pcb.add_trace((a, 50), (b, 50), width=widths[0], layer="B.Cu", net="NET1")
    cx = second_xs or [20, *sorted(vias), 32]
    for a, b in zip(cx, cx[1:], strict=False):
        pcb.add_trace((a, 50), (b, 50), width=widths[1], layer="F.Cu", net="NET1")
    for x in vias:
        pcb.add_via(x, 50, net="NET1")
    return pcb


def _j_spec() -> CurrentPathSpec:
    return CurrentPathSpec(
        name="DOUBLED",
        net_name="NET1",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=5.0,
    )


def _test_point_stub_pcb(*, stub_layers: tuple[str, ...] = ("F.Cu",)):
    """J1 (20,50) -> J2 (32,50): wide bars on F.Cu and B.Cu, plus a 0.4 mm
    stub from the mid-bar point (26,50) to a through-hole test point TP1
    (26,61), drawn on ``stub_layers`` only (issue #9492)."""
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=100, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="TP1", x=26, y=61, net="NET1")
    for layer in ("F.Cu", "B.Cu"):
        pcb.add_trace((20, 50), (32, 50), width=2.0, layer=layer, net="NET1")
    for layer in stub_layers:
        pcb.add_trace((26, 50), (26, 61), width=0.4, layer=layer, net="NET1")
    return pcb


def _same_layer_bars_pcb(*offsets: float, width: float = 1.0, straight_width: float | None = None):
    """J1 (20,50) -> J2 (32,50): a straight F.Cu track plus one stepped F.Cu
    copy per ``offset`` -- each steps sideways, runs parallel, and rejoins at
    the pad, the reporter's widened-conductor shape (issue #9542). The copies
    overlap the straight track (one contiguous bar) while ``offset`` is under
    half the summed widths, and sit behind a real gap beyond it."""
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=100, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    pcb.add_trace((20, 50), (32, 50), width=straight_width or width, layer="F.Cu", net="NET1")
    for offset in offsets:
        y = 50 - offset
        pcb.add_trace((20, 50), (22, y), width=width, layer="F.Cu", net="NET1")
        pcb.add_trace((22, y), (30, y), width=width, layer="F.Cu", net="NET1")
        pcb.add_trace((30, y), (32, 50), width=width, layer="F.Cu", net="NET1")
    return pcb


class TestParallelGroups:
    def test_doubled_run_resolves_and_names_group(self) -> None:
        r = resolve_current_path(_doubled_pcb(), _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 1
        assert {s.layer for s in r.segments} == {"F.Cu", "B.Cu"}
        assert "parallel group" in r.parallel_groups[0].describe()

    def test_three_unequal_free_widths_two_layers_resolve(self) -> None:
        r = resolve_current_path(_doubled_pcb(widths=(2.0, 1.0)), _j_spec())
        assert r.status == "resolved"

    def test_interior_stitched_full_copy_resolves(self) -> None:
        r = resolve_current_path(_doubled_pcb(vias=(24,)), _j_spec())
        assert r.status == "resolved"  # ladder: one group per span, series-merged
        assert len(r.parallel_groups) == 2

    def test_two_interior_stitching_vias_resolve_and_name_groups(self) -> None:
        r = resolve_current_path(_doubled_pcb(vias=(24, 28)), _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 3
        assert all("parallel group" in g.describe() for g in r.parallel_groups)

    def test_shorter_stitched_copy_resolves(self) -> None:
        pcb = _doubled_pcb(vias=(24, 28), second_xs=[24, 28])
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved"

    def test_same_layer_detour_stays_ambiguous(self) -> None:
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=100, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=2.0, layer="F.Cu", net="NET1")
        pcb.add_trace(("J1", "1"), (26, 60), width=2.0, layer="B.Cu", net="NET1")
        pcb.add_trace((26, 60), ("J2", "1"), width=2.0, layer="B.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "ambiguous"
        assert r.witness
        branches = r.witness["blocking_branches"]
        assert {b["layer"] for b in branches} == {"F.Cu", "B.Cu"}
        assert len(branches) == 2
        # The branches are rendered from the witness, not baked into reason (#8928).
        assert "blocking branches" not in r.reason
        assert "[blocking branches: " in describe_witness(r.witness)

    def test_loop_through_third_pad_stays_ambiguous(self) -> None:
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=100, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="U3", x=26, y=50, net="NET1")
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=2.0, layer="B.Cu", net="NET1")
        pcb.add_trace(("J1", "1"), ("U3", "1"), width=2.0, layer="F.Cu", net="NET1")
        pcb.add_trace(("U3", "1"), ("J2", "1"), width=2.0, layer="F.Cu", net="NET1")
        assert resolve_current_path(pcb, _j_spec()).status == "ambiguous"

    def test_three_node_mesh_stays_ambiguous(self) -> None:
        pcb = _doubled_pcb()
        _add_pad_footprint(pcb, ref="U3", x=26, y=70, net="NET1")
        pcb.add_trace(("J1", "1"), ("U3", "1"), width=2.0, layer="F.Cu", net="NET1")
        pcb.add_trace(("U3", "1"), ("J2", "1"), width=2.0, layer="F.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "ambiguous"

    def test_dead_end_stub_to_test_point_resolves(self) -> None:
        """Issue #9492: the stub is a tree branch carrying no path current --
        the two-layer bar still forms one parallel group, the stub is not part
        of it, and the path resolves instead of reporting ambiguous."""
        pcb = _test_point_stub_pcb()
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 1
        group = r.parallel_groups[0]
        assert len(group.branches) == 2
        assert {branch[0].layer for branch in group.branches} == {"F.Cu", "B.Cu"}
        assert {s.width for s in group.segments} == {2.0}
        stub = [s for s in pcb.segments if s.width == 0.4]
        assert len(stub) == 1
        assert stub[0] not in r.segments

    def test_multi_segment_stub_resolves(self) -> None:
        """A stub routed as a chain of segments prunes leaf by leaf."""
        pcb = _test_point_stub_pcb()
        pcb.add_trace((26, 61), (30, 61), width=0.4, layer="F.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 1

    def test_two_stubs_on_one_junction_resolve(self) -> None:
        pcb = _test_point_stub_pcb()
        _add_pad_footprint(pcb, ref="TP2", x=26, y=39, net="NET1")
        pcb.add_trace((26, 50), (26, 39), width=0.4, layer="F.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 1

    def test_dangling_stub_without_pad_resolves(self) -> None:
        """A stub ending on bare track copper (no pad at the far end) is
        still a leaf, not a loop."""
        pcb = _doubled_pcb()
        pcb.add_trace((26, 50), (26, 61), width=0.4, layer="F.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved"
        assert len(r.parallel_groups) == 1

    def test_stub_loop_through_test_point_stays_ambiguous(self) -> None:
        """The same stub on both layers closes a real loop through the TH
        test point: still ambiguous, and the witness names the looping
        branch -- a stub segment -- not a segment of the healthy bar."""
        r = resolve_current_path(_test_point_stub_pcb(stub_layers=("F.Cu", "B.Cu")), _j_spec())
        assert r.status == "ambiguous"
        assert r.witness
        assert r.witness.get("kind") == "segment"
        loop_points = {(26.0, 50.0), (26.0, 61.0), (20.0, 50.0)}
        assert tuple(r.witness["start"]) in loop_points
        assert tuple(r.witness["end"]) in loop_points
        assert tuple(r.witness["start"]) != tuple(r.witness["end"])

    def test_overlapping_same_layer_pair_resolves_as_merged_copper(self) -> None:
        """Issue #9542: two F.Cu tracks that overlap along their run between
        the same two junctions are one piece of copper, not a loop."""
        r = resolve_current_path(_same_layer_bars_pcb(0.6), _j_spec())
        assert r.status == "resolved", r.reason
        (group,) = r.parallel_groups
        assert {branch[0].layer for branch in group.branches} == {"F.Cu"}
        found = r.min_width
        assert found is not None
        # 0.6 mm centreline offset + two half-widths: 1.6 mm of merged
        # copper, not the 2.0 mm a summed-width reading would report.
        assert found.width_mm == pytest.approx(1.6)
        assert found.parallel_group is True

    def test_gapped_same_layer_pair_stays_ambiguous_and_names_it(self) -> None:
        """A same-layer pair with a real gap keeps today's fail-closed
        ambiguity, but the reason names the case and the alternatives."""
        r = resolve_current_path(_same_layer_bars_pcb(1.6), _j_spec())
        assert r.status == "ambiguous"
        assert "parallel same-layer copper" in r.reason
        assert "overlapping tracks" in r.reason and "zone" in r.reason
        assert "two-layer parallel group" in r.reason
        # The stepped branch reaches the witness series-merged out of path
        # order; it must still render its true pad-to-pad span.
        rendered = describe_witness(r.witness)
        assert "[blocking branches: " in rendered
        assert rendered.count("(20.000, 50.000)->(32.000, 50.000) on F.Cu") == 2

    def test_touching_same_layer_pair_is_not_an_overlap(self) -> None:
        """Offset exactly one track width: the edges meet along one line
        with no shared area, so it stays unsupported like a gap."""
        r = resolve_current_path(_same_layer_bars_pcb(1.0), _j_spec())
        assert r.status == "ambiguous"
        assert "parallel same-layer copper" in r.reason

    def test_three_overlapping_same_layer_bars_resolve(self) -> None:
        r = resolve_current_path(_same_layer_bars_pcb(0.3, 0.6), _j_spec())
        assert r.status == "resolved", r.reason
        (group,) = r.parallel_groups
        assert len(group.branches) == 3
        found = r.min_width
        assert found is not None
        # The extreme pair sits 0.6 mm apart: same merged extent as the pair.
        assert found.width_mm == pytest.approx(1.6)

    def test_mixed_width_overlapping_pair_merges_at_union_extent(self) -> None:
        r = resolve_current_path(
            _same_layer_bars_pcb(1.0, width=1.0, straight_width=2.0), _j_spec()
        )
        assert r.status == "resolved", r.reason
        found = r.min_width
        assert found is not None
        # 1.0 mm offset + 2.0/2 + 1.0/2 = 2.5 mm of merged copper.
        assert found.width_mm == pytest.approx(2.5)

    def test_group_shape_names_merged_summed_and_mixed(self) -> None:
        """``shape`` names exactly how ``width_mm`` is composed (issue #9560)."""
        merged = resolve_current_path(_same_layer_bars_pcb(0.6), _j_spec())
        assert merged.ok, merged.reason
        assert merged.parallel_groups[0].shape == "merged"
        summed = resolve_current_path(_doubled_pcb(), _j_spec())
        assert summed.ok, summed.reason
        assert summed.parallel_groups[0].shape == "summed"

    def test_mixed_group_is_merged_per_layer_summed_across_layers(self) -> None:
        """Issue #9560: a same-layer F.Cu pair plus a B.Cu branch does both.

        The figure is 1.4 mm of merged F.Cu copper *plus* 1.0 mm on B.Cu --
        labelling it plainly "merged" invites reading 2.4 mm as one
        contiguous bar.
        """
        pcb = _same_layer_bars_pcb(0.4)
        pcb.add_trace((20, 50), (32, 50), width=1.0, layer="B.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved", r.reason
        (group,) = r.parallel_groups
        assert len(group.branches) == 3
        assert group.shape == "merged+summed"
        assert group.layer_widths() == pytest.approx({"F.Cu": 1.4, "B.Cu": 1.0})
        assert group.width_mm == pytest.approx(2.4)

    def test_two_merged_layers_still_read_as_merged_and_summed(self) -> None:
        """Edge: every layer carries an overlapping pair (test plan).

        One group of four branches -- merged within each layer, summed
        across the two -- so the shape says both.
        """
        pcb = _same_layer_bars_pcb(0.4)
        y = 50 - 0.4
        pcb.add_trace((20, 50), (32, 50), width=1.0, layer="B.Cu", net="NET1")
        pcb.add_trace((20, 50), (22, y), width=1.0, layer="B.Cu", net="NET1")
        pcb.add_trace((22, y), (30, y), width=1.0, layer="B.Cu", net="NET1")
        pcb.add_trace((30, y), (32, 50), width=1.0, layer="B.Cu", net="NET1")
        r = resolve_current_path(pcb, _j_spec())
        assert r.status == "resolved", r.reason
        (group,) = r.parallel_groups
        assert len(group.branches) == 4
        assert group.shape == "merged+summed"
        assert group.width_mm == pytest.approx(2.8)


# --------------------------------------------------------------------------
# Witness rendering (issue #8928)
# --------------------------------------------------------------------------

_COORD_RE = re.compile(r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)")


def _same_layer_detour_pcb(*, center: bool = False):
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=100, height=100, center=center)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=2.0, layer="F.Cu", net="NET1")
    pcb.add_trace(("J1", "1"), (26, 60), width=2.0, layer="B.Cu", net="NET1")
    pcb.add_trace((26, 60), ("J2", "1"), width=2.0, layer="B.Cu", net="NET1")
    return pcb


class TestWitnessRendering:
    """``reason`` is prose; the witness is rendered per frame (issue #8928)."""

    def test_reason_quotes_no_coordinates_for_any_status(self) -> None:
        import dataclasses

        missing = dataclasses.replace(_j_spec(), source=PathEndpoint("NOPE", "1"))
        resolutions = [
            resolve_current_path(_doubled_pcb(vias=(24,)), _j_spec()),  # resolved
            resolve_current_path(_doubled_pcb(vias=(24,)), missing),  # unresolved
            resolve_current_path(_same_layer_detour_pcb(), _j_spec()),  # ambiguous
            resolve_current_path(_same_layer_detour_pcb(center=True), _j_spec()),
            resolve_current_path(_doubled_pcb(), _j_spec()),
        ]
        assert {r.status for r in resolutions} == {"resolved", "unresolved", "ambiguous"}
        assert any(r.witness for r in resolutions), "no witness exercised"
        for r in resolutions:
            assert not _COORD_RE.search(r.reason), f"{r.status}: {r.reason}"

    def test_reason_is_identical_across_board_origins(self) -> None:
        flat = resolve_current_path(_same_layer_detour_pcb(), _j_spec())
        shifted_pcb = _same_layer_detour_pcb(center=True)
        assert tuple(shifted_pcb.board_origin) != (0.0, 0.0)
        shifted = resolve_current_path(shifted_pcb, _j_spec())
        assert flat.status == shifted.status == "ambiguous"
        assert flat.reason == shifted.reason
        # The witness stays board-relative; only the renderer applies an origin.
        assert flat.witness == shifted.witness

    def test_segment_witness_and_branches_take_the_origin(self) -> None:
        witness = {
            "kind": "segment",
            "layer": "B.Cu",
            "start": [70.0, 58.0],
            "end": [70.0, 50.0],
            "width": 0.25,
            "blocking_branches": [{"layer": "F.Cu", "start": [20.0, 50.0], "end": [32.0, 50.0]}],
        }
        assert describe_witness(witness, (48.5, 55.0)) == (
            " [witness: segment (118.500, 113.000)->(118.500, 105.000) on B.Cu]"
            " [blocking branches: (68.500, 105.000)->(80.500, 105.000) on F.Cu]"
        )

    def test_default_origin_is_board_relative(self) -> None:
        witness = {"kind": "segment", "layer": "B.Cu", "start": [70.0, 58.0], "end": [70.0, 50.0]}
        assert describe_witness(witness) == (
            " [witness: segment (70.000, 58.000)->(70.000, 50.000) on B.Cu]"
        )
        assert witness_text(witness) == "segment (70.000, 58.000)->(70.000, 50.000) on B.Cu"

    def test_via_witness_takes_the_origin(self) -> None:
        witness = {"kind": "via", "layer": "F.Cu", "position": [10.0, 20.0]}
        assert (
            describe_witness(witness, (1.5, -2.0)) == " [witness: via barrel at (11.500, 18.000)]"
        )

    def test_empty_blocking_branches_add_nothing(self) -> None:
        witness = {
            "kind": "via",
            "layer": "F.Cu",
            "position": [10.0, 20.0],
            "blocking_branches": [],
        }
        assert "blocking" not in describe_witness(witness)

    def test_long_floats_round_to_three_places(self) -> None:
        witness = {"kind": "via", "layer": "F.Cu", "position": [10.799999999999997, 10.8]}
        assert describe_witness(witness) == " [witness: via barrel at (10.800, 10.800)]"

    def test_empty_witness_renders_nothing(self) -> None:
        assert describe_witness({}) == ""
        assert describe_witness({}, (5.0, 5.0)) == ""
        assert witness_text({}) == ""


def test_single_junction_loop_with_physical_return_to_trunk_stays_ambiguous():
    pcb = _t_network_pcb(trunk_width=4)
    pcb.add_trace((60, 70), (70, 65), width=0.2, layer="F.Cu", net="NET1")
    pcb.add_trace((70, 65), (60, 50), width=0.2, layer="F.Cu", net="NET1")
    # The spur ends inside the wide track, away from its centreline.
    pcb.add_trace((70, 65), (90, 51), width=0.2, layer="F.Cu", net="NET1")
    assert resolve_current_path(pcb, _trunk_spec(current_a=5)).status == "ambiguous"


def test_offset_branch_within_straight_trunk_preserves_minimum_width():
    pcb = _same_layer_bars_pcb(0.6, width=0.2, straight_width=4)
    spec = _trunk_spec(current_a=5)
    result = resolve_current_path(pcb, spec)
    assert result.ok and result.min_width.width_mm == pytest.approx(4)
    assert result.length_mm == pytest.approx(12)
    assert not result.parallel_groups
    assert reinforcement_eligible_segment_ids(pcb, [spec]) == {id(pcb.segments[0])}
    assert not audit_current_paths(pcb, [spec]).uncovered


def test_overlay_beyond_a_midtrack_turn_is_excluded_from_reinforcement():
    from dataclasses import replace

    pcb = _t_network_pcb(trunk_width=4)
    pcb.remove_segments(list(pcb.segments[:2]))
    pcb.add_trace((20, 50), (120, 50), width=4, layer="F.Cu", net="NET1")
    pcb.add_trace((25, 50), (45, 50), width=0.2, layer="F.Cu", net="NET1")
    branch = replace(_trunk_spec(), source=PathEndpoint("U3", "1"))
    result = resolve_current_path(pcb, branch)
    assert result.ok and result.length_mm == pytest.approx(80)
    assert reinforcement_eligible_segment_ids(pcb, [branch]) == {id(pcb.segments[0])}


def test_covered_interval_with_tail_rejoining_through_copper_width():
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.create(width=200, height=200, center=False)
    for ref, (x, y) in [("J1", (93.5, 177.45)), ("J2", (108.7, 182.7))]:
        _add_pad_footprint(pcb, ref=ref, x=x, y=y, net="NET1")
    pcb.add_trace((93.5, 177.45), (108.7, 177.45), width=4, layer="B.Cu", net="NET1")
    pcb.add_trace((108.7, 177.45), (108.7, 182.7), width=4, layer="B.Cu", net="NET1")
    pcb.add_trace((108.7, 169), (108.7, 182.7), width=0.2, layer="B.Cu", net="NET1")
    pcb.add_trace((108.7, 169), (98, 176.5), width=0.2, layer="B.Cu", net="NET1")
    assert resolve_current_path(pcb, _trunk_spec(current_a=5)).status == "ambiguous"


def test_thin_loop_on_an_arm_of_a_doubled_trunk():
    pcb = _doubled_pcb()
    for start, end in [((26, 50), (22, 60)), ((22, 60), (30, 60)), ((30, 60), (26, 50))]:
        pcb.add_trace(start, end, width=0.2, layer="B.Cu", net="NET1")
    result = resolve_current_path(pcb, _j_spec())
    assert result.ok and len(result.parallel_groups) == 1 and len(result.off_path_loops) == 1
    assert all(s.width != 0.2 for s in result.segments)


# --------------------------------------------------------------------------
# Padstack lands (Issue #11465)
# --------------------------------------------------------------------------

_PADSTACK_BOARD = """(kicad_pcb (version 20240108) (generator "t") (generator_version "8.0")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "POWER")
  (footprint "T:J1" (layer "F.Cu") (uuid "j1") (at {j1})
    (property "Reference" "J1" (at 0 -3 0) (layer "F.SilkS") (uuid "r1"))
    (pad "1" thru_hole circle (at 0 0) (size 4 4) (drill 2) (layers "*.Cu" "*.Mask")
      (net 1 "POWER") (uuid "p1")))
  (footprint "T:J2" (layer "F.Cu") (uuid "j2") (at {j2})
    (property "Reference" "J2" (at 0 -3 0) (layer "F.SilkS") (uuid "r2"))
    (pad "1" thru_hole {shape} (at 0 0 {angle}) (size {size}) (drill 2) (layers "*.Cu" "*.Mask")
      (net 1 "POWER") (uuid "p2"){stack}))
  {segments}
)
"""

_BACK_OVAL = """
      (padstack (mode front_inner_back)
        (layer "Inner" (shape circle) (size 4 4))
        (layer "B.Cu" (shape oval) (size 5.4 4)))"""


_BACK_ONLY = '(padstack (mode front_inner_back) (layer "B.Cu" (shape oval) (size 5.4 4)))'


def _padstack_pcb(
    tmp_path: Path,
    *,
    stack: str = _BACK_OVAL,
    shape: str = "circle",
    size: str = "4 4",
    j1: str = "10 10",
    j2: str = "30 10",
    angle: str = "",
    tracks: tuple[tuple[str, float, float, float, float], ...] = (("B.Cu", 10, 10, 27.6, 10),),
):
    """A four-layer board with 2 mm drilled 4 mm terminals J1 and J2 on POWER.

    ``tracks`` are 0.5 mm segments ``(layer, x1, y1, x2, y2)``. J2 carries
    ``stack``, a ``(padstack ...)`` whose front land stays the pad's own.
    """
    from kicad_tools.schema.pcb import PCB

    segments = "".join(
        f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.5) (layer "{layer}") '
        f'(net 1) (uuid "s{index}"))'
        for index, (layer, x1, y1, x2, y2) in enumerate(tracks)
    )
    path = tmp_path / "padstack.kicad_pcb"
    path.write_text(
        _PADSTACK_BOARD.format(
            j1=j1, j2=j2, shape=shape, size=size, angle=angle, stack=stack, segments=segments
        )
    )
    return PCB.load(str(path))


def _terminal_spec() -> CurrentPathSpec:
    return CurrentPathSpec(
        name="terminal-contact",
        net_name="POWER",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=1.0,
    )


class TestPadstackLands:
    """A track attaches to the pad's land on its own layer, not to the front land.

    Issue #11465: a through-hole terminal with a larger back land than front
    land was audited against the front circle on both faces, so KiCad's own
    connected board (kicad-cli 10.0.8: 0 unconnected) read ``unresolved``.
    """

    @pytest.mark.parametrize(
        ("tracks", "shape", "size", "status", "reason"),
        [
            pytest.param(
                (("B.Cu", 10, 10, 27.6, 10),),
                "circle",
                "4 4",
                "resolved",
                "",
                id="back-track-ends-0.30mm-inside-the-back-oval",
            ),
            pytest.param(
                (("F.Cu", 10, 10, 27.6, 10),),
                "circle",
                "4 4",
                "unresolved",
                "sink pad J2.1 has no routed copper touching it",
                id="front-track-end-cap-stops-0.15mm-short-of-the-front-circle",
            ),
            pytest.param(
                (("B.Cu", 10, 10, 27.6, 10),),
                "oval",
                "5.4 4",
                "resolved",
                "",
                id="uniform-oval-control",
            ),
        ],
    )
    def test_reproduction_matrix(self, tmp_path, tracks, shape, size, status, reason):
        pcb = _padstack_pcb(
            tmp_path,
            shape=shape,
            size=size,
            stack=_BACK_OVAL if shape == "circle" else "",
            tracks=tracks,
        )
        result = resolve_current_path(pcb, _terminal_spec())
        assert result.status == status
        assert result.reason == reason

    @pytest.mark.parametrize(
        ("tracks", "shape", "size", "status", "reason"),
        [
            (("B.Cu", 10, 10, 27.6, 10), "circle", "4 4", "resolved", ""),
            (
                ("F.Cu", 10, 10, 27.6, 10),
                "circle",
                "4 4",
                "unresolved",
                "sink pad J2.1 has no routed copper touching it",
            ),
            (("B.Cu", 10, 10, 27.6, 10), "oval", "5.4 4", "resolved", ""),
        ],
    )
    def test_reproduction_matrix_through_the_audit_cli(
        self, tmp_path, tracks, shape, size, status, reason
    ):
        """``kct pcb current-paths-audit --format json`` with the issue's sidecar."""
        import contextlib
        import io

        from kicad_tools.cli.commands.pcb import run_pcb_command

        _padstack_pcb(
            tmp_path,
            shape=shape,
            size=size,
            stack=_BACK_OVAL if shape == "circle" else "",
            tracks=(tracks,),
        )
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(
            '{"paths":[{"name":"terminal-contact","net":"POWER",'
            '"source":{"ref":"J1","pad":"1"},"sink":{"ref":"J2","pad":"1"},"continuous_a":1.0}]}'
        )
        args = argparse.Namespace(
            pcb_command="current-paths-audit",
            pcb=str(tmp_path / "padstack.kicad_pcb"),
            current_paths=str(sidecar),
            format="json",
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert run_pcb_command(args) == 0
        (resolution,) = json.loads(buffer.getvalue())["resolutions"]
        assert (resolution["name"], resolution["status"], resolution["reason"]) == (
            "terminal-contact",
            status,
            reason,
        )

    def test_larger_front_land_lends_no_copper_to_a_back_track(self, tmp_path):
        """The reverse asymmetry: a back track in the front oval's shadow, but
        0.3 mm clear of the back circle, is open; on the front it is attached."""
        stack = """
      (padstack (mode front_inner_back)
        (layer "Inner" (shape oval) (size 5.4 4))
        (layer "B.Cu" (shape circle) (size 4 4)))"""
        back = _padstack_pcb(
            tmp_path, stack=stack, shape="oval", size="5.4 4", tracks=(("B.Cu", 10, 10, 27.6, 10),)
        )
        assert resolve_current_path(back, _terminal_spec()).status == "unresolved"
        front = _padstack_pcb(
            tmp_path, stack=stack, shape="oval", size="5.4 4", tracks=(("F.Cu", 10, 10, 27.6, 10),)
        )
        assert resolve_current_path(front, _terminal_spec()).status == "resolved"

    @pytest.mark.parametrize(
        ("layer", "end_x", "status"),
        [
            ("B.Cu", 27.6, "resolved"),
            ("In1.Cu", 27.3, "resolved"),
            ("In2.Cu", 29.0, "resolved"),
            ("In2.Cu", 28.2, "unresolved"),
        ],
    )
    def test_custom_mode_resolves_each_layer_against_its_authored_land(
        self, tmp_path, layer, end_x, status
    ):
        """``In1.Cu`` is a 6 x 2 rectangle wider than the front circle; ``In2.Cu``
        a 3 x 5 oval narrower than it. Each track ends on a vertical line the
        front circle reaches (28.0) but the named land may not."""
        stack = """
      (padstack (mode custom)
        (layer "In1.Cu" (shape rect) (size 6 2))
        (layer "In2.Cu" (shape oval) (size 3 5))
        (layer "B.Cu" (shape oval) (size 5.4 4)))"""
        pcb = _padstack_pcb(tmp_path, stack=stack, tracks=((layer, 10, 10, end_x, 10),))
        assert resolve_current_path(pcb, _terminal_spec()).status == status

    @pytest.mark.parametrize(
        "stack",
        [
            pytest.param(
                '\n      (padstack (mode custom) (layer "B.Cu" (shape oval) (size 5.4 4)))',
                id="custom-with-omitted-inner-layers",
            ),
            pytest.param(
                '\n      (padstack (mode front_inner_back) (layer "B.Cu" (shape oval) (size 5.4 4)))',
                id="front_inner_back-with-omitted-inner",
            ),
        ],
    )
    def test_padstack_leaving_a_layer_out_is_refused_rather_than_guessed(self, tmp_path, stack):
        """KiCad plots the front land on a layer a padstack leaves out (measured
        on kicad-cli 10.0.8), so the layer is neither modelled as the front land
        nor as no copper: the net fails closed."""
        for track in (("B.Cu", 10, 10, 27.6, 10), ("In1.Cu", 10, 10, 29, 10)):
            pcb = _padstack_pcb(tmp_path, stack=stack, tracks=(track,))
            result = resolve_current_path(pcb, _terminal_spec())
            assert result.status == "unresolved"
            assert result.reason == "unsupported physical pad contact at J2.1"
            assert not result.segments

    @pytest.mark.parametrize(
        ("tracks", "ratio", "status"),
        [
            pytest.param(
                (("B.Cu", 30, 25, 30, 12.1),), "", "resolved", id="inside-the-offset-land-only"
            ),
            pytest.param(
                (("B.Cu", 30, 25, 30, 12.4),), "", "unresolved", id="beyond-the-offset-land"
            ),
            pytest.param(
                (("B.Cu", 30, 25, 28.15, 20), ("B.Cu", 28.15, 20, 28.15, 12.05)),
                "",
                "resolved",
                id="in-the-square-corner-of-an-unrounded-land",
            ),
            pytest.param(
                (("B.Cu", 30, 25, 28.15, 20), ("B.Cu", 28.15, 20, 28.15, 12.05)),
                " (roundrect_rratio 0.25)",
                "unresolved",
                id="outside-a-rounded-corner",
            ),
        ],
    )
    def test_rotated_land_honours_its_offset_and_its_own_corner_ratio(
        self, tmp_path, tracks, ratio, status
    ):
        """J2 is turned 90 degrees. Its back land, a 5.4 x 4 roundrect offset
        0.5 mm along the pad's local x, sits at x 28..32 and y 6.8..12.2: a
        4 mm square above the front circle's top at y 12.0. A layer that
        omits ``(roundrect_rratio ...)`` is square (Issue #11060)."""
        stack = (
            "\n      (padstack (mode front_inner_back)"
            '\n        (layer "Inner" (shape circle) (size 4 4))'
            f'\n        (layer "B.Cu" (shape roundrect) (size 5.4 4) (offset 0.5 0){ratio}))'
        )
        pcb = _padstack_pcb(
            tmp_path,
            stack=stack,
            j1="30 25",
            j2="30 10 90",
            angle="90",
            tracks=tracks,
        )
        assert resolve_current_path(pcb, _terminal_spec()).status == status

    def test_end_cap_touching_the_back_land_is_reported_as_partial_contact(self, tmp_path):
        """The centrelines end 0.2 mm short of the back oval, so only the round
        cap reaches it: physical copper touches, but the graph cannot model it."""
        pcb = _padstack_pcb(tmp_path, tracks=(("B.Cu", 10, 10, 27.1, 10),))
        result = resolve_current_path(pcb, _terminal_spec())
        assert result.status == "unresolved"
        assert result.reason == (
            "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
            "its single bonded track segment misses the single-cap full-barrel overlap "
            "(partial barrel contact, not an open circuit)"
        )

    @pytest.mark.parametrize(
        ("shape", "stack", "layer", "track_end"),
        [
            (
                "custom",
                "(options (clearance outline) (anchor circle))"
                "(primitives (gr_poly (pts (xy -2 -2) (xy 2 -2) (xy 2 2) (xy -2 2))"
                " (width 0) (fill yes)))" + _BACK_OVAL,
                "F.Cu",
                28,
            ),
            ("circle", _BACK_ONLY, "In1.Cu", 29),
            ("circle", _BACK_ONLY, "B.Cu", 27.6),
        ],
        ids=["custom-front", "omitted-inner", "modeled-back"],
    )
    def test_connectivity_with_partially_modeled_padstack(
        self, tmp_path, shape, stack, layer, track_end
    ):
        from kicad_tools.validate.connectivity import ConnectivityValidator

        pcb = _padstack_pcb(
            tmp_path, shape=shape, stack=stack, tracks=((layer, 10, 10, track_end, 10),)
        )
        assert not ConnectivityValidator(pcb).validate().issues

    @pytest.mark.parametrize("layer", ["B.Cu", "F.Cu"])
    def test_off_path_track_bonding_to_the_back_land_is_an_unmodeled_return(self, tmp_path, layer):
        """The declared path is on F.Cu. A second track on ``layer`` ends where
        only the back oval's copper is: on B.Cu its cap bonds to J2 behind the
        graph's back, on F.Cu nothing touches J2."""
        from kicad_tools.validate.connectivity import ConnectivityValidator
        from kicad_tools.validate.copper_contact import PAD, TRACK, build_copper_contact_graph

        pcb = _padstack_pcb(
            tmp_path,
            tracks=(("F.Cu", 10, 10, 29, 10), (layer, 10, 10, 27.1, 10)),
        )
        contacts = build_copper_contact_graph(ConnectivityValidator(pcb), 1, with_bonds=True)
        pad = next(
            i for i, item in enumerate(contacts.items) if item.kind == PAD and item.key == (1, 0)
        )
        stub = next(
            i
            for i, item in enumerate(contacts.items)
            if item.kind == TRACK and item.key == ("segment", 1)
        )
        assert ((min(pad, stub), max(pad, stub)) in contacts.bonds) is (layer == "B.Cu")
        result = resolve_current_path(pcb, _terminal_spec())
        assert result.status == "resolved"
        adjacency = _build_graph(
            list(pcb.segments), pcb, "POWER", physical_contacts=lambda: contacts
        )
        missing = _unmodeled_bonds(pcb, adjacency, contacts, [])
        assert bool(missing) is (layer == "B.Cu")

    @pytest.mark.parametrize(
        "stack",
        [
            pytest.param("\n      (padstack (mode front))", id="unsupported-mode"),
            pytest.param(
                '\n      (padstack (layer "B.Cu" (shape oval) (size 5.4 4)))', id="no-mode"
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape custom) (size 5.4 4)'
                "\n          (options (clearance outline) (anchor rect))"
                "\n          (primitives (gr_rect (start -2.7 -2) (end 2.7 2) (fill yes)))))",
                id="custom-shape-layer",
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape trapezoid) (size 5.4 4) (rect_delta 0.2 0)))',
                id="trapezoid-layer",
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape roundrect) (size 5.4 4) (chamfer top_left)))',
                id="chamfered-layer",
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape oval) (size 0 4)))',
                id="zero-size",
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape oval) (size 5.4 4))'
                '\n        (layer "B.Cu" (shape oval) (size 5.4 4)))',
                id="duplicate-layer",
            ),
            pytest.param(
                "\n      (padstack (mode custom)"
                '\n        (layer "F.Cu" (shape oval) (size 0 4))'
                '\n        (layer "In1.Cu" (shape circle) (size 4 4))'
                '\n        (layer "In2.Cu" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape oval) (size 5.4 4)))',
                id="unresolvable-front-entry",
            ),
        ],
    )
    def test_unsupported_padstack_fails_closed(self, tmp_path, stack):
        pcb = _padstack_pcb(tmp_path, stack=stack)
        result = resolve_current_path(pcb, _terminal_spec())
        assert result.status == "unresolved"
        assert result.reason == "unsupported physical pad contact at J2.1"
        assert not result.segments

    @pytest.mark.parametrize(
        "stack",
        [
            pytest.param(
                "\n      (padstack (mode custom)"
                '\n        (layer "F.Cu" (shape circle) (size 4 4))'
                '\n        (layer "In1.Cu" (shape circle) (size 4 4))'
                '\n        (layer "In2.Cu" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape circle) (size 4 4)))',
                id="custom-fully-specified",
            ),
            pytest.param(
                "\n      (padstack (mode front_inner_back)"
                '\n        (layer "F.Cu" (shape circle) (size 4 4))'
                '\n        (layer "Inner" (shape circle) (size 4 4))'
                '\n        (layer "B.Cu" (shape circle) (size 4 4)))',
                id="front_inner_back-fully-specified",
            ),
        ],
    )
    def test_fully_specified_padstack_naming_the_front_layer_resolves(self, tmp_path, stack):
        """Issue #11465 review: an explicit F.Cu entry is a modeled front land."""
        pcb = _padstack_pcb(
            tmp_path, stack=stack, tracks=(("B.Cu", 10, 10, 28.5, 10),)
        )  # inside the 4 mm back land
        assert resolve_current_path(pcb, _terminal_spec()).status == "resolved"

    def test_bare_normal_padstack_is_the_pads_own_land(self, tmp_path):
        pcb = _padstack_pcb(
            tmp_path, stack="\n      (padstack (mode normal))", shape="oval", size="5.4 4"
        )
        assert resolve_current_path(pcb, _terminal_spec()).status == "resolved"

    @pytest.mark.parametrize(
        ("layer", "x", "covered"),
        [
            ("B.Cu", 27.6, True),
            ("B.Cu", 27.2, False),
            ("F.Cu", 27.6, False),
            ("F.Cu", 28.2, True),
            ("In1.Cu", 28.2, True),
            ("In2.Cu", 28.2, True),
        ],
    )
    def test_pad_coverage_is_the_land_on_the_node_layer(self, tmp_path, layer, x, covered):
        from kicad_tools.router.current_paths import _physical_pad_covers

        pcb = _padstack_pcb(tmp_path)
        fp = pcb.get_footprint("J2")
        assert _physical_pad_covers(fp, fp.pads[0], (x, 10), layer) is covered


def test_padstack_layer_left_out_covers_nothing_on_its_layer(tmp_path):
    """An authored back land is that layer's copper; a layer the padstack leaves
    out is nobody's, whatever the front land covers there."""
    from kicad_tools.router.current_paths import _physical_pad_covers

    stack = '\n      (padstack (mode custom) (layer "B.Cu" (shape oval) (size 5.4 4)))'
    pcb = _padstack_pcb(tmp_path, stack=stack)
    fp = pcb.get_footprint("J2")
    assert _physical_pad_covers(fp, fp.pads[0], (27.6, 10), "B.Cu")
    assert not _physical_pad_covers(fp, fp.pads[0], (29, 10), "In1.Cu")
    assert _physical_pad_covers(fp, fp.pads[0], (29, 10), "F.Cu")
    stack = "\n      (padstack (mode front))"
    pcb = _padstack_pcb(tmp_path, stack=stack)
    fp = pcb.get_footprint("J2")
    assert not _physical_pad_covers(fp, fp.pads[0], (29, 10), "B.Cu")
    assert _physical_pad_covers(fp, fp.pads[0], (29, 10))


class TestBarrelOverlapWitness:
    """A partial barrel contact reports its signed margin (Issue #11457).

    Two circular 3.00 mm PTH lands with 2.20 mm drills, 20 mm apart, joined by
    one straight B.Cu track stopping 2.286154 mm short of the second centre.
    At 6.850 mm the end cap surrounds the whole barrel (margin +0.038846 mm)
    and the path resolves; at 5.480 mm it covers only part of it
    (margin -0.646154 mm). That is a physical bond the graph cannot model:
    the path stays ``unresolved`` with a structured witness -- not an open
    circuit, and no measured thermal capacity.
    """

    OFFSET = 2.286154

    @staticmethod
    def _pcb(width: float, *, end_x: float = 40.0 - OFFSET, layer: str = "B.Cu"):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=160, height=85, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=40, y=50, net="NET1")
        terminal = pcb.get_footprint("J2")
        assert terminal is not None
        terminal.pads[0].size = (3.0, 3.0)
        terminal.pads[0].drill = 2.2
        pcb.add_trace((20, 50), (end_x, 50), width=width, layer=layer, net="NET1")
        return pcb

    @staticmethod
    def _terminal(pcb) -> Pad:
        terminal = pcb.get_footprint("J2")
        assert terminal is not None
        return terminal.pads[0]

    def test_negative_control_resolves_or_reports_signed_margin(self):
        resolved = resolve_current_path(self._pcb(6.850), _trunk_spec())
        assert resolved.ok and resolved.witness == {}

        pcb = self._pcb(5.480)
        uuid = pcb.segments[0].uuid
        assert uuid
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert r.min_width is None
        assert r.reason == (
            "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
            "its single bonded track segment misses the single-cap full-barrel overlap "
            "(partial barrel contact, not an open circuit)"
        )
        assert r.witness == {
            "kind": "barrel_overlap",
            "endpoint": "J2.1",
            "role": "sink",
            "position": [40.0, 50.0],
            "track_uuid": uuid,
            "layer": "B.Cu",
            "start": [20.0, 50.0],
            "end": [40.0 - self.OFFSET, 50.0],
            "drill_mm": 2.2,
            "track_width_mm": 5.48,
            "center_offset_mm": 2.286154,
            "barrel_overlap_margin_mm": -0.646154,
        }

    @pytest.mark.parametrize("reverse", [False, True])
    def test_witness_names_the_unattached_role(self, reverse):
        from dataclasses import replace

        spec = _trunk_spec()
        if reverse:
            spec = replace(spec, source=spec.sink, sink=spec.source)
        r = resolve_current_path(self._pcb(5.480), spec)
        assert r.status == "unresolved"
        assert r.witness["role"] == ("source" if reverse else "sink")
        assert r.witness["endpoint"] == "J2.1"
        assert r.reason.startswith("source pad J2.1" if reverse else "sink pad J2.1")

    def test_uuid_less_track_reports_null_uuid(self):
        pcb = self._pcb(5.480)
        pcb.segments[0].uuid = ""
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert r.witness["track_uuid"] is None
        assert "barrel" in describe_witness(r.witness)

    def test_zero_margin_is_strictly_unresolved(self):
        # 5.25 / 2 - 1.625 - 2.0 / 2 == 0 exactly; binding needs strict <.
        pcb = self._pcb(5.25, end_x=40.0 - 1.625)
        self._terminal(pcb).drill = 2.0
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert r.witness["barrel_overlap_margin_mm"] == 0.0

    @pytest.mark.parametrize(
        ("geometry", "expected"),
        [
            ("open", "has no routed copper touching it"),
            ("rect", "pad or drill geometry is not supported"),
            ("slot", "pad or drill geometry is not supported"),
            ("offset", "pad or drill geometry is not supported"),
            ("nonplated", "pad or drill geometry is not supported"),
            ("second_track", "multiple bonded copper contacts"),
        ],
    )
    def test_other_cases_keep_their_own_reason_and_no_witness(self, geometry, expected):
        pcb = self._pcb(5.480, end_x=35.0 if geometry == "open" else 40.0 - self.OFFSET)
        pad = self._terminal(pcb)
        if geometry == "rect":
            pad.shape = "rect"
        elif geometry == "slot":
            pad.drill_size = (2.2, 2.6)
        elif geometry == "offset":
            pad.drill_offset = (0.5, 0.0)
        elif geometry == "nonplated":
            pad.type = "np_thru_hole"
        elif geometry == "second_track":
            pcb.add_trace((42.286154, 50), (50, 50), width=5.48, layer="F.Cu", net="NET1")
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert r.witness == {}
        if geometry == "open":
            assert r.reason == "sink pad J2.1 has no routed copper touching it"
        else:
            assert r.reason.startswith(
                "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
            )
            assert expected in r.reason

    @pytest.mark.parametrize("contact", ["smd", "via", "arc"])
    def test_unsupported_pad_or_non_segment_contact(self, contact):
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.create(width=160, height=85, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=40, y=50, net="NET1")
        pad = self._terminal(pcb)
        if contact == "smd":
            pad.type = "smd"
            pad.layers = ["F.Cu", "F.Mask"]
            pad.drill = 0.0
            # A 0.50 mm F.Cu run brushing the pad edge: bonded, no node inside.
            for a, b in (((20, 50), (30, 50.6)), ((30, 50.6), (50, 50.6))):
                pcb.add_trace(a, b, width=0.5, layer="F.Cu", net="NET1")
            expected = "pad or drill geometry is not supported"
        elif contact == "via":
            # The 3.00 mm land reaches the via's annulus; its centre (1.7 mm
            # out) lies outside the copper, so no graph node lands on the pad.
            pad.size, pad.drill = (3.0, 3.0), 2.2
            for a, b in (((20, 50), (20, 40)), ((20, 40), (41.7, 40)), ((41.7, 40), (41.7, 50))):
                pcb.add_trace(a, b, width=0.3, layer="F.Cu", net="NET1")
            pcb.add_via(41.7, 50, size=0.5, drill=0.25, net="NET1")
            expected = "single bonded contact is a via barrel"
        else:
            # An arc bulging 0.05 mm into the land's edge, both ends far away.
            pad.size, pad.drill = (3.0, 3.0), 2.2
            pcb.add_trace((20, 50), (36, 55.7), width=0.3, layer="F.Cu", net="NET1")
            pcb.add_arc((36, 55.7), (41.7, 50), (36, 44.3), width=0.5, layer="F.Cu", net="NET1")
            expected = "single bonded contact is an arc"
        r = resolve_current_path(pcb, _trunk_spec())
        assert r.status == "unresolved"
        assert r.witness == {}
        assert r.reason.startswith(
            "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
        )
        assert expected in r.reason

    def test_segment_enclosing_the_barrel_at_both_ends_binds_neither(self):
        from kicad_tools.router.current_paths import _unattached_terminal_diagnostic
        from kicad_tools.validate.connectivity import ConnectivityValidator
        from kicad_tools.validate.copper_contact import build_copper_contact_graph

        pcb = self._pcb(5.5)
        pcb.segments[0].start, pcb.segments[0].end = (39.0, 50), (41.0, 50)
        sink = _resolve_sink(pcb)
        contacts = build_copper_contact_graph(
            ConnectivityValidator(pcb), sink.net_number, with_bonds=True
        )
        reason, witness = _unattached_terminal_diagnostic(pcb, sink, "sink", contacts)
        assert witness == {}
        assert reason == (
            "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
            "its single bonded track segment encloses the barrel at both ends, so neither "
            "end alone can be bound"
        )

    def test_witness_text_and_describe_witness_render_the_miss(self):
        pcb = self._pcb(5.480)
        uuid = pcb.segments[0].uuid
        r = resolve_current_path(pcb, _trunk_spec())
        assert witness_text(r.witness) == (
            f"barrel overlap at J2.1: 5.480 mm track [track {uuid}] on B.Cu ends "
            "2.286154 mm from the 2.200 mm drill centre; full-barrel overlap margin "
            "-0.646154 mm"
        )
        assert describe_witness(r.witness, (48.5, 55.0)) == (
            f" [witness: barrel overlap at J2.1: 5.480 mm track [track {uuid}] on B.Cu ends "
            "2.286154 mm from the 2.200 mm drill centre; full-barrel overlap margin "
            "-0.646154 mm]"
        )
        assert "via barrel" not in describe_witness(r.witness)

    def test_witness_text_quotes_endpoints_when_the_track_has_no_uuid(self):
        r = resolve_current_path(self._pcb(5.480), _trunk_spec())
        assert r.witness["track_uuid"] is not None
        r.witness["track_uuid"] = None
        assert witness_text(r.witness, (48.5, 55.0)) == (
            "barrel overlap at J2.1: 5.480 mm track (68.500, 105.000)->(86.214, 105.000) "
            "on B.Cu ends 2.286154 mm from the 2.200 mm drill centre; full-barrel overlap "
            "margin -0.646154 mm"
        )

    def test_shift_witness_moves_every_coordinate_once(self):
        from kicad_tools.router.current_paths import shift_witness

        r = resolve_current_path(self._pcb(5.480), _trunk_spec())
        shifted = shift_witness(r.witness, (48.5, 55.0))
        assert shifted["position"] == pytest.approx([88.5, 105.0])
        assert shifted["start"] == pytest.approx([68.5, 105.0])
        assert shifted["end"] == pytest.approx([86.213846, 105.0])
        assert {k: v for k, v in shifted.items() if k not in ("position", "start", "end")} == {
            k: v for k, v in r.witness.items() if k not in ("position", "start", "end")
        }
        # The input is not mutated, absent keys stay absent, and nested records move too.
        assert r.witness["position"] == [40.0, 50.0]
        loop = {
            "kind": "via",
            "position": [10.0, 20.0],
            "loop_branches": [
                {
                    "start": [1.0, 2.0],
                    "end": [3.0, 4.0],
                    "barrels": [{"position": [5.0, 6.0], "layers": ["F.Cu"]}],
                }
            ],
        }
        moved = shift_witness(loop, (1.0, -1.0))
        assert moved == {
            "kind": "via",
            "position": [11.0, 19.0],
            "loop_branches": [
                {
                    "start": [2.0, 1.0],
                    "end": [4.0, 3.0],
                    "barrels": [{"position": [6.0, 5.0], "layers": ["F.Cu"]}],
                }
            ],
        }
        assert "start" not in shift_witness({"kind": "via", "position": [1.0, 1.0]}, (1.0, 1.0))
        assert shift_witness({}, (1.0, 1.0)) == {}


def _resolve_sink(pcb):
    from kicad_tools.router.current_paths import _resolve_endpoint

    sink, err = _resolve_endpoint(pcb, PathEndpoint("J2", "1"), "NET1")
    assert sink is not None and err is None
    return sink
