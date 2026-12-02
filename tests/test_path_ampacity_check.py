"""Unit tests for the branch current-path ampacity DRC rule (Issue #4980).

Exercises :class:`kicad_tools.validate.rules.path_ampacity.PathAmpacityRule`
against synthetic in-memory PCBs -- no golden-board dependency. The golden
IPC-2221 widths mirror ``tests/test_ampacity_check.py``.
"""

from __future__ import annotations

import dataclasses

import pytest

from kicad_tools.manufacturers import DesignRules
from kicad_tools.pcb.reinforce import reinforce_net
from kicad_tools.router.current_paths import CurrentPathSpec, PathEndpoint
from kicad_tools.schema.pcb import PCB, Footprint, Pad
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from kicad_tools.validate.rules.reinforcement_incomplete import WiredLeg
from tests.test_pcb_reinforce import _add_th_pad_footprint

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _add_pad_footprint(pcb: PCB, *, ref: str, x: float, y: float, net: str) -> None:
    net_obj = pcb.add_net(net)
    pad = Pad(
        number="1",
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
        pads=[pad],
    )
    pcb._footprints.append(fp)


def _t_network_pcb(*, trunk_width: float, sense_width: float = 0.2) -> PCB:
    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="U3", x=60, y=70, net="NET1")
    pcb.add_trace(("J1", "1"), (60, 50), width=trunk_width, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("J2", "1"), width=trunk_width, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("U3", "1"), width=sense_width, layer="F.Cu", net="NET1")
    return pcb


def _design_rules_2oz() -> DesignRules:
    return DesignRules(
        min_trace_width_mm=0.127,
        min_clearance_mm=0.127,
        min_via_drill_mm=0.2,
        min_via_diameter_mm=0.45,
        min_annular_ring_mm=0.13,
        outer_copper_oz=2.0,
        inner_copper_oz=2.0,
    )


def _trunk_spec(current_a: float = 15.0) -> CurrentPathSpec:
    return CurrentPathSpec(
        name="TRUNK",
        net_name="NET1",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=current_a,
        reinforcement_eligible=True,
    )


def _sense_spec(current_a: float = 0.01) -> CurrentPathSpec:
    return CurrentPathSpec(
        name="SENSE",
        net_name="NET1",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("U3", "1"),
        continuous_a=current_a,
        reinforcement_eligible=False,
    )


# --------------------------------------------------------------------------
# PathAmpacityRule
# --------------------------------------------------------------------------


class TestPathAmpacityRule:
    def test_no_specs_is_clean_noop(self) -> None:
        pcb = _t_network_pcb(trunk_width=0.1)
        rule = PathAmpacityRule(specs=None)
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert results.warnings == []

    def test_t_network_adequate_trunk_and_narrow_sense_passes(self) -> None:
        """A 15A trunk routed at >= required width, sense spur declared its
        own tiny current -- both pass, no findings at all."""
        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert results.warnings == []

    def test_t_network_narrow_trunk_fails(self) -> None:
        """Narrowing the trunk below the IPC-2221 floor for its declared
        15A -- while the sense spur's own tiny requirement is still met --
        fails on the trunk only."""
        pcb = _t_network_pcb(trunk_width=3.0, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())

        trunk_errors = [v for v in results.errors if "TRUNK" in v.items]
        assert len(trunk_errors) == 2  # both trunk segments under-width
        for v in trunk_errors:
            assert v.severity == "error"
            assert v.required_value == pytest.approx(6.29, abs=0.05)
        # The sense spur's own declared current is tiny -- its segment is
        # never flagged even though it is physically narrower than the
        # trunk's requirement.
        assert not any("SENSE" in v.items for v in results.errors)

    def test_whole_net_current_would_have_failed_sense_spur(self) -> None:
        """Sanity check that the branch-scoped current -- not the trunk's --
        governs the sense spur: at the trunk's 15A the spur's 0.2mm width
        would fail, but the sense spec declares 0.01A so it does not."""
        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []

    def test_moved_pad_endpoint_fails_closed(self) -> None:
        """A declared trunk endpoint that no longer resolves is a visible
        error, never a silent fallback to whole-net ampacity."""
        pcb = _t_network_pcb(trunk_width=6.3)
        fp = pcb.get_footprint("J2")
        assert fp is not None
        other_net = pcb.add_net("OTHER")
        fp.pads[0].net_number = other_net.number
        fp.pads[0].net_name = "OTHER"

        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        assert "unresolved" in results.errors[0].message

    def test_ambiguous_loop_is_error(self) -> None:
        pcb = PCB.create(width=200, height=120, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET2")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET2")
        pcb.add_trace(("J1", "1"), (60, 30), width=6.3, layer="F.Cu", net="NET2")
        pcb.add_trace((60, 30), ("J2", "1"), width=6.3, layer="F.Cu", net="NET2")
        pcb.add_trace(("J1", "1"), (60, 70), width=6.3, layer="F.Cu", net="NET2")
        pcb.add_trace((60, 70), ("J2", "1"), width=6.3, layer="F.Cu", net="NET2")

        spec = CurrentPathSpec(
            name="LOOP",
            net_name="NET2",
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=5.0,
        )
        rule = PathAmpacityRule(specs=[spec])
        results = rule.check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        assert "ambiguous" in results.errors[0].message

    def test_uncovered_copper_is_warning_not_error(self) -> None:
        """A net with a declared trunk but no declared sense spec reports
        the spur as uncovered -- visible (warning), not silently waived,
        and NOT an error (declaring a path is opt-in, not mandatory)."""
        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])  # no sense spec declared
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert len(results.warnings) == 1
        assert "uncovered" in results.warnings[0].message.lower() or (
            "not covered" in results.warnings[0].message.lower()
        )

    def test_test_point_stub_resolves_with_one_uncovered_warning(self) -> None:
        """Issue #9492: a 0.4 mm test-point stub off a two-layer power bar is
        a dead-end branch, not a loop -- no ambiguity error, the bars still
        sum as a parallel group, and the stub is reported once as uncovered
        copper (warning)."""
        pcb = PCB.create(width=100, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="TP1", x=26, y=61, net="NET1")
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace((20, 50), (32, 50), width=6.3, layer=layer, net="NET1")
        pcb.add_trace((26, 50), (26, 61), width=0.4, layer="F.Cu", net="NET1")
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert len(results.warnings) == 1
        assert "uncovered" in results.warnings[0].message.lower() or (
            "not covered" in results.warnings[0].message.lower()
        )

    def test_unmodeled_arc_is_warning_plus_ambiguous_error(self) -> None:
        """A same-net routed arc (#5273) makes the declared trunk ambiguous
        (error) AND is separately surfaced by name (warning) -- the warning
        names the specific object responsible, on top of the status error."""
        from kicad_tools.sexp import parse_string

        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        net = pcb.get_net_by_name("NET1")
        assert net is not None
        pcb._sexp.append(
            parse_string(
                f"(arc (start 20 50) (mid 70 20) (end 120 50) (width 0.2) "
                f'(layer "F.Cu") (net {net.number}))'
            )
        )
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())

        ambiguous_errors = [v for v in results.errors if "ambiguous" in v.message]
        assert len(ambiguous_errors) == 2  # both TRUNK and SENSE resolve ambiguous

        unmodeled_warnings = [v for v in results.warnings if "arc" in v.message]
        assert len(unmodeled_warnings) == 1
        assert unmodeled_warnings[0].severity == "warning"

    def test_unmodeled_pour_is_warning(self) -> None:
        """A same-net non-keepout zone (#5273) is surfaced the same way."""
        from kicad_tools.schema.pcb import Zone

        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        net = pcb.get_net_by_name("NET1")
        assert net is not None
        pcb._zones.append(
            Zone(
                net.number,
                "NET1",
                "F.Cu",
                polygon=[(0, 0), (200, 0), (200, 120), (0, 120)],
            )
        )
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(pcb, _design_rules_2oz())

        unmodeled_warnings = [v for v in results.warnings if "zone" in v.message]
        assert len(unmodeled_warnings) == 1

    def test_keepout_zone_is_not_flagged_as_unmodeled(self) -> None:
        """A keepout rule area carries no copper -- excluded entirely."""
        from kicad_tools.schema.pcb import Zone, ZoneKeepout

        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        net = pcb.get_net_by_name("NET1")
        assert net is not None
        pcb._zones.append(
            Zone(
                net.number,
                "NET1",
                "F.Cu",
                polygon=[(0, 0), (200, 0), (200, 120), (0, 120)],
                keepout=ZoneKeepout(),
            )
        )
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert results.warnings == []

    def test_kelvin_force_and_sense_declared_currents_independent(self) -> None:
        """A four-terminal-shunt-style fixture: a force path across the
        shunt and a Kelvin sense path sharing the electrical net, but
        carrying wildly different declared currents. Both must pass
        independently at their own declared current."""
        pcb = PCB.create(width=200, height=120, center=False)
        _add_pad_footprint(pcb, ref="RSH1", x=60, y=50, net="PGND")  # force- side
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="PGND")  # force+ side
        _add_pad_footprint(pcb, ref="U3", x=60, y=80, net="PGND")  # INA181 sense pad
        pcb.add_trace(("RSH1", "1"), ("J2", "1"), width=6.3, layer="F.Cu", net="PGND")
        pcb.add_trace(("RSH1", "1"), ("U3", "1"), width=0.2, layer="F.Cu", net="PGND")

        force = CurrentPathSpec(
            name="FORCE",
            net_name="PGND",
            source=PathEndpoint("RSH1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=15.0,
            reinforcement_eligible=True,
        )
        sense = CurrentPathSpec(
            name="KELVIN_SENSE",
            net_name="PGND",
            source=PathEndpoint("RSH1", "1"),
            sink=PathEndpoint("U3", "1"),
            continuous_a=0.001,
            reinforcement_eligible=False,
        )
        rule = PathAmpacityRule(specs=[force, sense])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert results.warnings == []


@pytest.mark.parametrize("bridge", [False, True])
def test_layer_transition_is_audited_before_ampacity(bridge):
    pcb = _t_network_pcb(trunk_width=6.3)
    pcb.segments[1].layer = "B.Cu"
    if bridge:
        pcb.add_via(60, 50, net="NET1")
    result = PathAmpacityRule(specs=[_trunk_spec(), _sense_spec()]).check(pcb, _design_rules_2oz())
    if bridge:
        # Issue #8745: the 15 A path now crosses layers through one 0.3 mm
        # via -- a true positive -- but it is no longer "unresolved".
        assert result.errors
        assert not any("unresolved" in error.message.lower() for error in result.errors)
        assert all("changes layer" in error.message for error in result.errors)
    else:
        assert result.errors
        assert any("unresolved" in error.message.lower() for error in result.errors)


# --------------------------------------------------------------------------
# Layer-change via capacity (Issue #8745)
# --------------------------------------------------------------------------


def _layer_change_pcb(*, drill: float = 0.3) -> PCB:
    pcb = _t_network_pcb(trunk_width=6.3)
    pcb.segments[1].layer = "B.Cu"
    pcb.add_via(60, 50, size=drill + 0.3, drill=drill, net="NET1")
    return pcb


@pytest.mark.parametrize("fault", ["none", "feed", "via"])
def test_recorded_back_wire_preserves_shared_front_feed_checks(fault):
    from kicad_tools.pcb.reinforcement_sidecar import build_wire_records
    from kicad_tools.validate.checker import DRCChecker

    pcb = _t_network_pcb(trunk_width=5.5, sense_width=5.5)
    pcb.segments[1].layer = "B.Cu"
    pcb.add_via(60, 50, size=3, drill=2, net="NET1")
    specs = [_trunk_spec(3), _sense_spec(3)]
    plan = reinforce_net(
        pcb, "NET1", layer="B.Cu", current_paths=specs, end_offset_mm=8, max_end_shift_mm=12
    )
    records = build_wire_records(plan, *pcb.board_origin)
    assert any(r["layer"] == "B.Cu" and r["status"] == "full" for r in records)
    if fault == "feed":
        pcb.segments[0].width = 0.15
    elif fault == "via":
        pcb.vias[0].drill = 0.15

    checker = DRCChecker(pcb, current_path_specs=specs, reinforcement_wires=records)
    findings = [v.message for v in checker.check_path_ampacity()]
    if fault == "none":
        # Issue #11476: JLCPCB publishes only an average hole-wall copper, so
        # a path with a barrel transfer carries the unknown-guarantee warning;
        # every other finding must still be absent.
        assert not [m for m in findings if "is not guaranteed" not in m]
    elif fault == "feed":
        for path in ("TRUNK", "SENSE"):
            assert any(path in m and "F.Cu too narrow" in m for m in findings)
    else:
        assert any("TRUNK" in m and "changes layer" in m for m in findings)
        assert not any("SENSE" in m for m in findings)


class TestLayerChangeVia:
    def test_undersized_via_is_error_for_force_path(self):
        res = PathAmpacityRule(specs=[_trunk_spec(), _sense_spec()]).check(
            _layer_change_pcb(), _design_rules_2oz()
        )
        assert len(res.errors) == 1
        assert "changes layer" in res.errors[0].message
        assert res.errors[0].required_value == 15.0

    @pytest.mark.parametrize("case", ["matched", "other_net", "other_layer", "nearby", "pad"])
    def test_wire_endpoint_names_the_unqualified_joint_without_changing_capacity(self, case):
        from kicad_tools.validate.rules.reinforcement_incomplete import WiredLeg, _Anchor

        pcb = _layer_change_pcb(drill=1.416)
        via = pcb.vias[0]
        if case == "nearby":
            # Physically nearby but not one of the vias carrying the layer change.
            from dataclasses import replace

            via = replace(via, position=(60.1, 50))
        leg = WiredLeg(
            net="OTHER" if case == "other_net" else "NET1",
            layer="In1.Cu" if case == "other_layer" else "B.Cu",
            points=((60, 50), (70, 50)),
            width=6.3,
            gauge=16,
            anchors=(_Anchor(via.position, 0, None if case == "pad" else via, via.size / 2),),
        )
        specs = [_trunk_spec(), _sense_spec()]
        baseline = PathAmpacityRule(specs=specs).check(pcb, _design_rules_2oz()).errors
        actual = (
            PathAmpacityRule(specs=specs, wired_legs=[leg]).check(pcb, _design_rules_2oz()).errors
        )
        assert len(actual) == len(baseline) == 1
        assert actual[0].actual_value == baseline[0].actual_value
        assert actual[0].required_value == baseline[0].required_value
        if case == "matched":
            assert "reinforcement-wire endpoint (16 AWG)" in actual[0].message
            assert "plated barrels only" in actual[0].message
        else:
            assert actual[0].message == baseline[0].message

    def test_warning_when_not_reinforcement_eligible(self):
        import dataclasses

        spec = dataclasses.replace(_trunk_spec(), reinforcement_eligible=False)
        res = PathAmpacityRule(specs=[spec, _sense_spec()]).check(
            _layer_change_pcb(), _design_rules_2oz()
        )
        assert res.errors == []
        assert any("changes layer" in w.message for w in res.warnings)

    def test_low_current_does_not_fail(self):
        res = PathAmpacityRule(specs=[_trunk_spec(0.05), _sense_spec()]).check(
            _layer_change_pcb(), _design_rules_2oz()
        )
        assert res.errors == []
        assert not any("changes layer" in w.message for w in res.warnings)

    def test_adequate_via_does_not_newly_fail(self):
        res = PathAmpacityRule(specs=[_trunk_spec(), _sense_spec()]).check(
            _layer_change_pcb(drill=8.0), _design_rules_2oz()
        )
        assert res.errors == []

    def test_layer_changes_recorded_on_resolution(self):
        from kicad_tools.router.current_paths import resolve_current_path

        res = resolve_current_path(_layer_change_pcb(), _trunk_spec())
        assert res.ok and len(res.layer_changes) == 1
        change = res.layer_changes[0]
        assert change.count == 1 and change.drill == 0.3 and change.pad_diameter == 0.6
        assert change.position == (60.0, 50.0)

    def test_single_layer_path_has_no_layer_changes(self):
        from kicad_tools.router.current_paths import resolve_current_path

        res = resolve_current_path(_t_network_pcb(trunk_width=6.3), _trunk_spec())
        assert res.ok and res.layer_changes == ()


def _series_hop_pcb(*, gap: float) -> PCB:
    """J1 -F.Cu-> via -B.Cu-> via -F.Cu-> J2: two vias in SERIES."""
    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), (60, 50), width=6.3, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), (60 + gap, 50), width=6.3, layer="B.Cu", net="NET1")
    pcb.add_trace((60 + gap, 50), ("J2", "1"), width=6.3, layer="F.Cu", net="NET1")
    pcb.add_via(60, 50, size=0.6, drill=0.3, net="NET1")
    pcb.add_via(60 + gap, 50, size=0.6, drill=0.3, net="NET1")
    return pcb


class TestSeriesVersusParallelVias:
    @pytest.mark.parametrize("gap", [1.0, 10.0])
    def test_series_vias_are_separate_changes_at_any_spacing(self, gap):
        from kicad_tools.router.current_paths import resolve_current_path

        pcb = _series_hop_pcb(gap=gap)
        res = resolve_current_path(pcb, _trunk_spec(3.0))
        assert res.ok, res.reason
        assert [c.count for c in res.layer_changes] == [1, 1]
        out = PathAmpacityRule(specs=[_trunk_spec(3.0)]).check(pcb, _design_rules_2oz())
        assert len([e for e in out.errors if "changes layer" in e.message]) == 2

    @pytest.mark.parametrize("row_direction", [(1, 0), (0, 1), (-1, 0), (0, -1)])
    @pytest.mark.parametrize("feed_offset", [(-10, -4), (0, -10)], ids=["bent", "right-angle"])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_packed_row_entered_at_a_bent_track_vertex(self, row_direction, feed_offset, reverse):
        from kicad_tools.router.current_paths import resolve_current_path

        def position(along, across=0):
            dx, dy = row_direction
            return (40 + dx * along - dy * across, 50 + dy * along + dx * across)

        pcb = PCB.create(layers=4)
        source = position(*feed_offset)
        sink = position(7)
        _add_pad_footprint(pcb, ref="J1", x=source[0], y=source[1], net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=sink[0], y=sink[1], net="NET1")
        pcb.add_trace(source, position(0), width=5.5, layer="F.Cu", net="NET1")
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace(position(0), sink, width=3.75, layer=layer, net="NET1")
        for along in (0, 1.53, 3.06, 4.59):
            pcb.add_via(*position(along), size=1.65, drill=0.95, net="NET1")
        if reverse:
            for seg in pcb.segments:
                seg.start, seg.end = seg.end, seg.start
        path = resolve_current_path(pcb, _trunk_spec())
        assert path.ok
        (change,) = path.series_layer_changes
        assert change.count == 4
        assert 14 < change.current_capacity_a() < 15

    @pytest.mark.parametrize("split_at", [None, 39.45, 35.0], ids=["whole", "near-bend", "mid"])
    def test_offset_landing_keeps_short_entry_into_a_packed_row(self, split_at):
        from kicad_tools.router.current_paths import audit_current_paths, resolve_current_path

        pcb = PCB.create(layers=4)
        source, bend, entry, sink = (30, 49.55), (39.55, 49.55), (40, 50), (47, 50)
        _add_pad_footprint(pcb, ref="J1", x=source[0], y=source[1], net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=sink[0], y=sink[1], net="NET1")
        # Splitting the feeder at a vertex must not expose that vertex as a
        # second landing that bypasses the routed bend.
        vertices = [source, bend] if split_at is None else [source, (split_at, 49.55), bend]
        for a, b in zip(vertices, vertices[1:], strict=False):
            pcb.add_trace(a, b, width=5.5, layer="F.Cu", net="NET1")
        pcb.add_trace(bend, entry, width=5.5, layer="F.Cu", net="NET1")
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace(entry, sink, width=3.75, layer=layer, net="NET1")
        for x in (40, 41.53, 43.06, 44.59):
            pcb.add_via(x, 50, size=1.65, drill=0.95, net="NET1")

        result = resolve_current_path(pcb, _trunk_spec())
        assert result.ok
        assert any(seg.start == bend and seg.end == entry for seg in result.segments)
        (transfer,) = result.series_layer_changes
        assert transfer.count == 4
        assert 14 < transfer.current_capacity_a() < 15
        audit = audit_current_paths(pcb, [_trunk_spec()])
        assert not audit.uncovered

    def test_same_direction_tracks_do_not_prove_an_entry_to_a_row(self):
        from kicad_tools.router.current_paths import _layer_changes

        pcb = PCB.create(layers=4)
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace((40, 50), (47, 50), width=3.75, layer=layer, net="NET1")
        pcb.add_trace((40, 50), (45, 50), width=3.75, layer="F.Cu", net="NET1")
        for x in (40, 41.53, 43.06, 44.59):
            pcb.add_via(x, 50, size=1.65, drill=0.95, net="NET1")
        assert [change.count for change in _layer_changes(pcb, "NET1", pcb.segments)] == [1] * 4

    def test_proved_via_array_meeting_capacity_is_not_flagged(self):
        from kicad_tools.router.current_paths import resolve_current_path
        from tests.test_current_paths_via_array import fixture, spec

        pcb = fixture()
        res = resolve_current_path(pcb, spec())  # 3 A through a 3-via array
        assert res.ok, res.reason
        arrays = [c for c in res.layer_changes if c.count == 3]
        assert len(arrays) == 1
        assert arrays[0].current_capacity_a() >= 3.0
        out = PathAmpacityRule(specs=[spec()]).check(pcb, _design_rules_2oz())
        assert not any("changes layer" in m.message for m in [*out.errors, *out.warnings])

    def test_audit_json_reports_layer_changes(self, tmp_path, capsys, monkeypatch):
        import argparse
        import json

        from kicad_tools.cli.commands.pcb import run_pcb_command
        from kicad_tools.router.current_paths import dump_current_path_specs

        # Programmatic footprints do not survive a save/load round trip, so
        # hand the in-memory board to the CLI.
        pcb_path = tmp_path / "series.kicad_pcb"
        pcb_path.write_text("")
        board = _series_hop_pcb(gap=1.0)
        monkeypatch.setattr(PCB, "load", classmethod(lambda cls, *_a, **_k: board))
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(json.dumps(dump_current_path_specs([_trunk_spec(3.0)])))
        args = argparse.Namespace(
            pcb_command="current-paths-audit",
            pcb=str(pcb_path),
            current_paths=str(sidecar),
            format="json",
        )
        assert run_pcb_command(args) == 0
        changes = json.loads(capsys.readouterr().out)["resolutions"][0]["layer_changes"]
        assert len(changes) == 2
        assert changes[0]["via_count"] == 1 and changes[0]["drill_mm"] == 0.3
        assert changes[0]["from_layer"] == "F.Cu" and changes[0]["to_layer"] == "B.Cu"
        assert changes[0]["capacity_a"] == pytest.approx(1.6, abs=0.01)


def test_via_barrel_capacity_grows_with_drill():
    from kicad_tools.physics.ampacity import via_barrel_current_capacity

    assert 1.0 < via_barrel_current_capacity(0.3) < 3.0
    assert via_barrel_current_capacity(0.6) > via_barrel_current_capacity(0.3)


# --------------------------------------------------------------------------
# Pulsed / duty-cycled branches (Issue #4980)
# --------------------------------------------------------------------------


def _pulsed_trunk_spec(**overrides) -> CurrentPathSpec:
    kwargs = {
        "name": "TRUNK",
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


class TestPulsedPathAmpacity:
    """A declared pulse drives an RMS thermal width check plus an Onderdonk
    fusing check -- neither of which the continuous-only check could see."""

    def test_rms_width_governs_a_duty_cycled_branch(self) -> None:
        """18A peak at 8% duty over 3A heats like ~5.85A RMS: a trace wide
        enough for 5.85A passes, even though it is far too narrow for 18A
        of *continuous* current."""
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec(), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []

    def test_peak_as_continuous_would_have_failed_the_same_trace(self) -> None:
        """Same board, same peak, duty cycle withheld: the peak is sized as
        continuous, so the trace that passed above now fails. This is the
        whole point of declaring a duty cycle."""
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec(duty_cycle=None)])
        results = rule.check(pcb, _design_rules_2oz())
        assert [v for v in results.errors if "too narrow" in v.message]

    def test_peak_as_continuous_assumption_is_disclosed(self) -> None:
        """Sizing at the peak is conservative, so it is not an error -- but
        it is never silent: an info finding names the missing duty cycle."""
        pcb = _t_network_pcb(trunk_width=8.2, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec(duty_cycle=None)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        notices = [v for v in results.infos if "duty_cycle" in v.message]
        assert len(notices) == 1
        assert notices[0].severity == "info"

    def test_declared_duty_cycle_emits_no_assumption_notice(self) -> None:
        pcb = _t_network_pcb(trunk_width=8.0, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec()])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.infos == []

    def test_underwidth_message_names_the_rms_basis(self) -> None:
        pcb = _t_network_pcb(trunk_width=0.3, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec()])
        results = rule.check(pcb, _design_rules_2oz())
        narrow = [v for v in results.errors if "too narrow" in v.message]
        assert narrow
        assert "RMS" in narrow[0].message
        assert "18" in narrow[0].message  # the peak is named alongside the RMS

    def test_fusing_failure_on_a_thermally_adequate_trace(self) -> None:
        """A trace can be comfortable on RMS heating and still be melted by
        a single pulse. 30A for 2s exceeds the ~25.7A Onderdonk limit of
        1.8mm of 2oz copper, while the ~5.98A RMS needs only ~1.77mm -- so
        the thermal check passes and only the fusing check fires."""
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=0.2)
        spec = _pulsed_trunk_spec(pulsed_a=30.0, duty_cycle=0.03, pulse_duration_s=2.0)
        rule = PathAmpacityRule(specs=[spec])
        results = rule.check(pcb, _design_rules_2oz())
        assert not [v for v in results.errors if "too narrow" in v.message]
        fusing = [v for v in results.errors if "fuse" in v.message]
        assert fusing, [v.message for v in results.errors]
        assert fusing[0].actual_value == pytest.approx(30.0)
        assert fusing[0].required_value == pytest.approx(25.72, abs=0.1)

    def test_fusing_failure_is_on_the_screening_record(self) -> None:
        """An undivided track's fusing failure is on its path's screening
        record, labelled as the whole pulse -- there is no split to assume
        (Issue #11204)."""
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=0.2)
        spec = _pulsed_trunk_spec(pulsed_a=30.0, duty_cycle=0.03, pulse_duration_s=2.0)
        rule = PathAmpacityRule(specs=[spec])
        results = rule.check(pcb, _design_rules_2oz())
        fusing = [v for v in results.errors if "fuse" in v.message]
        (record,) = rule.screenings
        assert record["status"] == "pulse_fusing_failure"
        findings = record["pulse_fusing"]["findings"]
        assert len(findings) == len(fusing)
        for finding, violation in zip(findings, fusing, strict=True):
            assert finding["case"] == "whole_pulse" and not finding["parallel_member"]
            assert finding["evaluated_a"] == 30.0 and finding["pulse_duration_s"] == 2.0
            assert finding["fusing_limit_a"] == violation.required_value
            assert finding["location"] == list(violation.location)
        # A pulse the track survives leaves a passing record with nothing to report.
        rule = PathAmpacityRule(
            specs=[_pulsed_trunk_spec(pulsed_a=30.0, duty_cycle=0.03, pulse_duration_s=0.02)]
        )
        assert not [v for v in rule.check(pcb, _design_rules_2oz()).errors if "fuse" in v.message]
        (record,) = rule.screenings
        assert record["status"] == "pass"
        assert record["pulse_fusing"]["status"] == "pass"
        assert record["pulse_fusing"]["findings"] == []

    def test_short_enough_pulse_survives(self) -> None:
        """The same 30A peak over a 100x shorter pulse does not fuse
        (Onderdonk scales as 1/sqrt(t))."""
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=0.2)
        spec = _pulsed_trunk_spec(pulsed_a=30.0, duty_cycle=0.03, pulse_duration_s=0.02)
        rule = PathAmpacityRule(specs=[spec])
        results = rule.check(pcb, _design_rules_2oz())
        assert not [v for v in results.errors if "fuse" in v.message]

    def test_missing_pulse_duration_reports_the_unchecked_mode(self) -> None:
        """No declared duration -> fusing cannot be evaluated. That is a
        visible warning, never a silent pass."""
        pcb = _t_network_pcb(trunk_width=8.0, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec(pulse_duration_s=None)])
        results = rule.check(pcb, _design_rules_2oz())
        unchecked = [v for v in results.warnings if "fusing" in v.message]
        assert len(unchecked) == 1
        assert "NOT checked" in unchecked[0].message

    def test_continuous_only_path_reports_nothing_about_pulses(self) -> None:
        """Regression guard: a purely continuous declaration behaves exactly
        as it did before pulsed support existed."""
        pcb = _t_network_pcb(trunk_width=6.3, sense_width=0.2)
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0), _sense_spec(0.01)])
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []
        assert results.warnings == []
        assert results.infos == []

    def test_unresolved_pulsed_path_still_fails_closed_without_extra_noise(self) -> None:
        """A broken endpoint mapping short-circuits to the unresolved error
        -- no waveform findings are emitted for copper nobody could find."""
        pcb = _t_network_pcb(trunk_width=1.6)
        fp = pcb.get_footprint("J2")
        assert fp is not None
        other_net = pcb.add_net("OTHER")
        fp.pads[0].net_number = other_net.number
        fp.pads[0].net_name = "OTHER"

        rule = PathAmpacityRule(specs=[_pulsed_trunk_spec(duty_cycle=None)])
        results = rule.check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        assert "unresolved" in results.errors[0].message
        assert results.infos == []


# --------------------------------------------------------------------------
# Doubled copper judged on summed cross-section (Issue #8790)
# --------------------------------------------------------------------------


def _doubled_ampacity_pcb(width_b: float, width_f: float) -> PCB:
    pcb = PCB.create(width=100, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=width_b, layer="B.Cu", net="NET1")
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=width_f, layer="F.Cu", net="NET1")
    return pcb


def _same_layer_doubled_ampacity_pcb(width: float, offset: float) -> PCB:
    """The issue #9542 shape: one straight F.Cu track plus a stepped F.Cu
    copy ``offset`` mm sideways, overlapping it along the whole run."""
    pcb = PCB.create(width=100, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
    y = 50 - offset
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=width, layer="F.Cu", net="NET1")
    pcb.add_trace(("J1", "1"), (22, y), width=width, layer="F.Cu", net="NET1")
    pcb.add_trace((22, y), (30, y), width=width, layer="F.Cu", net="NET1")
    pcb.add_trace((30, y), ("J2", "1"), width=width, layer="F.Cu", net="NET1")
    return pcb


class TestDoubledCopper:
    def test_doubled_pair_meeting_summed_requirement_passes(self) -> None:
        # 15 A needs ~6.29 mm at 2 oz; 2 x 3.5 mm carries it, 1 x 3.5 mm would not.
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(_doubled_ampacity_pcb(3.5, 3.5), _design_rules_2oz())
        assert results.errors == []

    def test_under_width_doubled_pair_still_fails(self) -> None:
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(_doubled_ampacity_pcb(2.0, 2.0), _design_rules_2oz())
        assert len(results.errors) == 1
        assert "parallel group" in results.errors[0].message

    def test_under_width_stitched_pair_still_fails(self) -> None:
        pcb = _doubled_ampacity_pcb(2.0, 2.0)
        pcb.add_via(26, 50, net="NET1")
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(pcb, _design_rules_2oz())
        messages = [e.message for e in results.errors]
        assert not any("ambiguous" in m for m in messages)
        assert any("parallel group" in m for m in messages)

    def test_single_run_same_width_still_fails(self) -> None:
        pcb = PCB.create(width=100, height=100, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=32, y=50, net="NET1")
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=3.5, layer="B.Cu", net="NET1")
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        assert rule.check(pcb, _design_rules_2oz()).errors


class TestSameLayerDoubledCopper:
    """Overlapping same-layer tracks are one conductor of merged width (#9542)."""

    def test_overlapping_pair_passes_at_merged_width(self) -> None:
        # 15 A needs ~6.29 mm at 2 oz; the merged bar is 3.0 + 2 x 1.75 = 6.5 mm.
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(_same_layer_doubled_ampacity_pcb(3.5, 3.0), _design_rules_2oz())
        assert results.errors == []

    def test_overlapping_pair_is_judged_on_merged_not_summed_width(self) -> None:
        # Merged 1.0 + 2 x 1.75 = 4.5 mm is under the ~6.29 mm requirement,
        # even though the summed-width reading (2 x 3.5 mm) would pass.
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(_same_layer_doubled_ampacity_pcb(3.5, 1.0), _design_rules_2oz())
        assert len(results.errors) == 1
        message = results.errors[0].message
        assert "parallel group" in message
        assert "merged width 4.500mm" in message
        assert "summed width" not in message

    def test_mixed_group_names_merged_and_summed(self) -> None:
        """Issue #9560: merged within F.Cu, summed with B.Cu -- say both.

        0.6 + 2 x 1.0 = 2.6 mm of merged F.Cu copper plus 2.0 mm on B.Cu;
        plain "merged" would read the 4.6 mm figure as one contiguous bar.
        """
        pcb = _same_layer_doubled_ampacity_pcb(2.0, 0.6)
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=2.0, layer="B.Cu", net="NET1")
        rule = PathAmpacityRule(specs=[_trunk_spec(15.0)])
        results = rule.check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        message = results.errors[0].message
        assert "merged+summed width 4.600mm" in message
        # Not the plain merged noun: "merged width" is absent (the mixed
        # wording embeds "summed width", so it cannot double as the negative).
        assert "merged width" not in message


# --------------------------------------------------------------------------
# A width-swap via between doubled stretches (Issue #8950 part b)
# --------------------------------------------------------------------------


def _width_swap_pcb(*, swap: bool) -> PCB:
    """Two doubled stretches meeting at one shared via (Issue #8950 (b)).

    Both sides of the via are doubled copper (wide on one layer, narrow on
    the other). With ``swap`` the split flips across the via -- wide F.Cu /
    narrow B.Cu, then narrow F.Cu / wide B.Cu -- so current must cross
    layers at the via to follow the wider copper. Without it the same split
    continues through the via, which is the benign stitching shape.
    """
    wide, narrow = 5.0, 2.0
    f_second, b_second = (narrow, wide) if swap else (wide, narrow)
    pcb = PCB.create(width=200, height=100, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=44, y=50, net="NET1")
    pcb.add_via(32, 50, size=0.6, drill=0.3, net="NET1")
    pcb.add_trace((20, 50), (32, 50), width=wide, layer="F.Cu", net="NET1")
    pcb.add_trace((32, 50), (44, 50), width=f_second, layer="F.Cu", net="NET1")
    pcb.add_trace((20, 50), (32, 50), width=narrow, layer="B.Cu", net="NET1")
    pcb.add_trace((32, 50), (44, 50), width=b_second, layer="B.Cu", net="NET1")
    return pcb


class TestWidthSwapVia:
    def test_width_swap_at_a_shared_via_is_judged(self) -> None:
        """The swap via carries real redistribution current, so it stays a
        series layer change and is judged on the path's current."""
        from kicad_tools.router.current_paths import resolve_current_path

        pcb = _width_swap_pcb(swap=True)
        resolution = resolve_current_path(pcb, _trunk_spec(15.0))
        (change,) = resolution.series_layer_changes
        assert change.count == 1 and change.position == pytest.approx((32.0, 50.0))
        errors = PathAmpacityRule(specs=[_trunk_spec(15.0)]).check(pcb, _design_rules_2oz()).errors
        assert len(errors) == 1
        assert "changes layer" in errors[0].message and "1 via(s)" in errors[0].message

    def test_matching_split_through_the_shared_via_stays_silent(self) -> None:
        """The control: same split on both sides, so the via only equalises
        the two branches -- no series layer change, no finding."""
        from kicad_tools.router.current_paths import resolve_current_path

        pcb = _width_swap_pcb(swap=False)
        resolution = resolve_current_path(pcb, _trunk_spec(15.0))
        assert resolution.series_layer_changes == ()
        assert (
            PathAmpacityRule(specs=[_trunk_spec(15.0)]).check(pcb, _design_rules_2oz()).errors == []
        )


# --------------------------------------------------------------------------
# Off-centreline tie vias in a layer-change bar (Issue #9561)
# --------------------------------------------------------------------------


def _tie_bar_pcb(*, ties: int = 7, width: float = 5.5, layers: int = 2) -> PCB:
    """The reporter's shape: a wide two-layer bar changing layer once.

    F.Cu carries the bar from J1 to the change at x=60, B.Cu from there to
    J2. One via sits exactly on the centreline junction; ``ties`` extra
    same-net vias are hand-placed inside the bar's copper, off the
    centreline, spreading to ~2.8 mm from the junction via (the reporter's
    own board stays within 3.2 mm).
    """
    pcb = PCB.create(width=200, height=120, center=False, layers=layers)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), (60, 50), width=width, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("J2", "1"), width=width, layer="B.Cu", net="NET1")
    pcb.add_via(60, 50, size=0.6, drill=0.3, net="NET1")
    offsets = [
        (0.9, 0.9),
        (-0.9, 0.9),
        (0.9, -0.9),
        (-0.9, -0.9),
        (1.8, 0.9),
        (-1.8, -0.9),
        (2.4, 1.5),
    ]
    for dx, dy in offsets[:ties]:
        pcb.add_via(60 + dx, 50 + dy, size=0.6, drill=0.3, net="NET1")
    return pcb


def _branch_via_pcb() -> PCB:
    """A same-net via on a thin branch teed off the junction, hanging off
    the bar's copper on the B.Cu side -- near the change, never parallel."""
    pcb = _tie_bar_pcb(ties=0)
    pcb.add_trace((60, 50), (61.2, 53.2), width=0.3, layer="F.Cu", net="NET1")
    pcb.add_via(61.2, 53.2, size=0.6, drill=0.3, net="NET1")
    return pcb


def _wide_bar_pcb() -> PCB:
    """An 8 mm bar with a same-net via on both layers' copper but 4.12 mm
    from the junction via -- past the tie bound, so never counted."""
    pcb = _tie_bar_pcb(ties=0, width=8.0)
    pcb.add_via(64.0, 51.0, size=0.6, drill=0.3, net="NET1")
    return pcb


def _blind_via_pcb() -> PCB:
    """A 4-layer bar with a blind via (F.Cu -> In1.Cu) inside the bar's
    F.Cu copper: it never reaches the change's B.Cu side."""
    pcb = _tie_bar_pcb(ties=0, layers=4)
    pcb.add_via(60.9, 50.9, size=0.6, drill=0.3, layers=("F.Cu", "In1.Cu"), net="NET1")
    return pcb


def _two_hop_pcb() -> PCB:
    """Two series layer changes 3 mm apart with one off-centre via inside
    the copper of both hops -- it must join the first change only."""
    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), (50, 50), width=5.5, layer="F.Cu", net="NET1")
    pcb.add_trace((50, 50), (53, 50), width=5.5, layer="B.Cu", net="NET1")
    pcb.add_trace((53, 50), ("J2", "1"), width=5.5, layer="F.Cu", net="NET1")
    pcb.add_via(50, 50, size=0.6, drill=0.3, net="NET1")
    pcb.add_via(53, 50, size=0.6, drill=0.3, net="NET1")
    pcb.add_via(51.5, 50.8, size=0.6, drill=0.3, net="NET1")
    return pcb


class TestTieViasInLayerChangeBar:
    """Off-centreline tie vias inside the bar's copper count in parallel.

    A same-net via whose pad overlaps the change's copper on both layers,
    chained to a centreline via within the tie bound, is provably parallel
    to it, so its barrel capacity joins the change (Issue #9561).
    """

    def test_tie_vias_join_the_layer_change(self) -> None:
        from kicad_tools.physics.ampacity import via_barrel_current_capacity
        from kicad_tools.router.current_paths import resolve_current_path

        res = resolve_current_path(_tie_bar_pcb(ties=7), _trunk_spec())
        assert res.ok, res.reason
        (change,) = res.layer_changes
        assert change.count == 8
        assert len(change.vias) == 1 and len(change.tie_vias) == 7
        assert change.current_capacity_a() == pytest.approx(8 * via_barrel_current_capacity(0.3))

    def test_tie_vias_clear_the_warning_at_a_suitable_current(self) -> None:
        """One 0.3 mm drill barrel carries ~1.6 A: 8 A needs the tie vias.
        With them the finding is gone; without them it fires."""
        with_ties = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(
            _tie_bar_pcb(ties=7), _design_rules_2oz()
        )
        assert with_ties.errors == []
        assert with_ties.warnings == []
        without = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(
            _tie_bar_pcb(ties=0), _design_rules_2oz()
        )
        assert len([e for e in without.errors if "changes layer" in e.message]) == 1

    def test_message_breaks_the_count_down(self) -> None:
        out = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(
            _tie_bar_pcb(ties=2), _design_rules_2oz()
        )
        (message,) = [e.message for e in out.errors if "changes layer" in e.message]
        assert "through 3 via(s) (1 on the centreline, 2 tie vias in the bar)" in message
        assert "not counted" not in message

    def test_branch_via_off_the_bar_copper_is_excluded_with_reason(self) -> None:
        out = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(
            _branch_via_pcb(), _design_rules_2oz()
        )
        (message,) = [e.message for e in out.errors if "changes layer" in e.message]
        assert "through 1 via(s)" in message
        assert "1 same-net via(s) not counted: 1 off the bar copper" in message

    def test_on_copper_via_beyond_the_tie_bound_is_excluded_with_reason(self) -> None:
        out = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(_wide_bar_pcb(), _design_rules_2oz())
        (message,) = [e.message for e in out.errors if "changes layer" in e.message]
        assert "through 1 via(s)" in message
        assert "1 same-net via(s) not counted: 1 beyond the 3.5mm tie bound" in message

    def test_blind_via_on_one_layer_of_the_pair_is_excluded_with_reason(self) -> None:
        out = PathAmpacityRule(specs=[_trunk_spec(8.0)]).check(
            _blind_via_pcb(), _design_rules_2oz()
        )
        (message,) = [e.message for e in out.errors if "changes layer" in e.message]
        assert "through 1 via(s)" in message
        assert "1 same-net via(s) not counted: 1 not spanning both layers" in message

    def test_via_within_range_of_two_changes_joins_the_first(self) -> None:
        from kicad_tools.router.current_paths import resolve_current_path

        res = resolve_current_path(_two_hop_pcb(), _trunk_spec())
        assert res.ok, res.reason
        assert [c.count for c in res.layer_changes] == [2, 1]
        assert len(res.layer_changes[0].tie_vias) == 1
        assert res.layer_changes[1].tie_vias == ()

    def test_off_centre_stitch_beside_an_interior_stitch_stays_benign(self) -> None:
        """#8916 guard: an off-centre hand via that chains to a benign
        interior stitch inside doubled copper must not turn that stitch
        into a series layer change."""
        from kicad_tools.router.current_paths import resolve_current_path

        pcb = _doubled_ampacity_pcb(3.5, 3.5)
        pcb.add_via(26, 50, size=0.6, drill=0.3, net="NET1")
        pcb.add_via(26.9, 50.8, size=0.6, drill=0.3, net="NET1")
        res = resolve_current_path(pcb, _trunk_spec(15.0))
        assert res.ok, res.reason
        assert res.series_layer_changes == ()
        assert (
            PathAmpacityRule(specs=[_trunk_spec(15.0)]).check(pcb, _design_rules_2oz()).errors == []
        )


# --------------------------------------------------------------------------
# Buttress-wire credit on fully wired legs (Issue #9648)
# --------------------------------------------------------------------------

_WIRE_NET = "FUSED_LINE"


def _force_spec(
    continuous_a: float = 15.0,
    *,
    pulsed_a: float | None = None,
    duty_cycle: float | None = None,
    pulse_duration_s: float | None = None,
) -> CurrentPathSpec:
    return CurrentPathSpec(
        name="FORCE",
        net_name=_WIRE_NET,
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=continuous_a,
        pulsed_a=pulsed_a,
        duty_cycle=duty_cycle,
        pulse_duration_s=pulse_duration_s,
        reinforcement_eligible=True,
    )


def _wired_trunk(
    trace_width: float = 2.0, *, reinforced: bool = True, end_width: float | None = None
) -> tuple[PCB, list[dict]]:
    """A straight reinforcement-eligible trunk, with a real placed 16 AWG wire.

    Built with the placer itself (``reinforce_net``) so the credit is judged
    against what ``kct pcb reinforce`` actually writes: two end anchors, a
    continuous mask opening and a sidecar wire record. ``end_width`` splits
    the run into wide end stretches at that width flanking a ``trace_width``
    middle -- the shape a board the wire actually rescues has, since the
    hole-to-pad stubs outside the anchors are always judged at bare copper
    (Issue #9654).
    """
    pcb = PCB.create(width=200, height=100, center=False)
    if end_width is None or end_width == trace_width:
        pcb.add_trace((20, 50), (120, 50), width=trace_width, layer="F.Cu", net=_WIRE_NET)
    else:
        pcb.add_trace((20, 50), (30, 50), width=end_width, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((30, 50), (110, 50), width=trace_width, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((110, 50), (120, 50), width=end_width, layer="F.Cu", net=_WIRE_NET)
    _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
    _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
    wires: list[dict] = []
    if reinforced:
        from kicad_tools.pcb.reinforcement_sidecar import build_wire_records

        outcome = reinforce_net(pcb, _WIRE_NET)
        wires = build_wire_records(outcome, 0.0, 0.0)
    return pcb, wires


def _wired_legs(pcb: PCB, wires: list[dict], spec: CurrentPathSpec) -> list[WiredLeg]:
    from kicad_tools.validate.rules.reinforcement_incomplete import ReinforcementIncompleteRule

    return ReinforcementIncompleteRule(specs=[spec], wires=wires).fully_wired_legs(
        pcb, _design_rules_2oz()
    )


def _t_junction(
    specs: list[CurrentPathSpec], *, branch_offset: float = 0.0
) -> tuple[PCB, list[WiredLeg]]:
    """A reinforced T-junction, wired by the placer itself (Issue #9654).

    A 6.5 mm trunk from J1 at (20, 50) through the junction at (85, 50) to
    J2 at (150, 50), with a branch dropping from the junction through
    y = 56 and 70 to J3 at (85 + ``branch_offset``, 80) at 2, 2 and
    6.5 mm. ``branch_offset`` skews the branch: its first segment leaves
    the junction to (85 + d, 56) -- always the 6 mm stub, perpendicular
    at d = 0 and 45 degrees at d = 6 -- before running straight down. Every leg of every spec is declared
    reinforcement-eligible, so ``reinforce_net`` wires both the trunk and
    the branch -- the first branch segment sits inside the trunk's
    corridor (its midpoint passes the trunk's distance test), the shape
    that must be matched to the leg it follows, perpendicular or angled.
    """
    x = 85.0 + branch_offset
    pcb = PCB.create(width=200, height=120, center=False)
    pcb.add_trace((20, 50), (85, 50), width=6.5, layer="F.Cu", net=_WIRE_NET)
    pcb.add_trace((85, 50), (150, 50), width=6.5, layer="F.Cu", net=_WIRE_NET)
    pcb.add_trace((85, 50), (x, 56), width=2.0, layer="F.Cu", net=_WIRE_NET)
    pcb.add_trace((x, 56), (x, 70), width=2.0, layer="F.Cu", net=_WIRE_NET)
    pcb.add_trace((x, 70), (x, 80), width=6.5, layer="F.Cu", net=_WIRE_NET)
    _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
    _add_th_pad_footprint(pcb, ref="J2", x=150.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
    _add_th_pad_footprint(pcb, ref="J3", x=x, y=80.0, net=_WIRE_NET, drill=1.0, size=2.0)
    from kicad_tools.pcb.reinforcement_sidecar import build_wire_records
    from kicad_tools.validate.rules.reinforcement_incomplete import ReinforcementIncompleteRule

    outcome = reinforce_net(pcb, _WIRE_NET, current_paths=specs, all_runs=True)
    wires = build_wire_records(outcome, 0.0, 0.0)
    legs = ReinforcementIncompleteRule(specs=specs, wires=wires).fully_wired_legs(
        pcb, _design_rules_2oz()
    )
    return pcb, legs


class TestButtressWireCredit:
    def test_hole_to_pad_stub_is_judged_at_copper_width(self) -> None:
        # Issue #9654: the wire is soldered between the two anchors, so the
        # ~2.96 mm hole-to-pad stub at each end of the run is bare copper
        # and must fail at its own width (15 A at 2 oz needs ~6.29 mm),
        # while the anchored span between them stays clean.
        pcb, wires = _wired_trunk(trace_width=2.0)
        spec = _force_spec(15.0)
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        assert len(underwidth) == 2
        for v in underwidth:
            assert "width 2.000mm; this stretch is not covered by a wire leg" in v.message
            assert "wire =" not in v.message
        xs = sorted(v.location[0] for v in underwidth)
        assert xs[0] == pytest.approx(21.5, abs=0.1)
        assert xs[1] == pytest.approx(118.5, abs=0.1)

    def test_stub_across_a_bend_is_still_bare_copper(self) -> None:
        # The run bends 2 mm in from its end, inside the start stub: each
        # stretch of the polyline before the anchor is judged at its own
        # copper width, the span between the anchors stays clean.
        pcb = PCB.create(width=200, height=100, center=False)
        pcb.add_trace((20, 50), (22, 50), width=2.0, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((22, 50), (120, 68), width=2.0, layer="F.Cu", net=_WIRE_NET)
        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=68.0, net=_WIRE_NET, drill=1.0, size=2.0)
        from kicad_tools.pcb.reinforcement_sidecar import build_wire_records

        outcome = reinforce_net(pcb, _WIRE_NET)
        wires = build_wire_records(outcome, 0.0, 0.0)
        spec = _force_spec(15.0)
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        assert len(underwidth) == 3  # first segment, bent stub, end stub
        for v in underwidth:
            assert "width 2.000mm; this stretch is not covered by a wire leg" in v.message
        # the whole first segment sits in the start stub, at its midpoint
        assert underwidth[0].location == pytest.approx((21.0, 50.0))

    def test_segment_straddling_one_anchor_splits_at_it(self) -> None:
        # Two collinear segments sharing a leg whose anchors sit at arc
        # 10 and 90: each segment is credited only past the anchor it
        # straddles, and both bare stubs fail at their own width.
        pcb = PCB.create(width=200, height=100, center=False)
        pcb.add_trace((20, 50), (70, 50), width=2.0, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((70, 50), (120, 50), width=2.0, layer="F.Cu", net=_WIRE_NET)
        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        leg = WiredLeg(
            net=_WIRE_NET,
            layer="F.Cu",
            points=((20.0, 50.0), (70.0, 50.0), (120.0, 50.0)),
            width=2.0,
            gauge=16,
            anchor_arc=(10.0, 90.0),
        )
        rule = PathAmpacityRule(specs=[_force_spec(15.0)], wired_legs=[leg])
        results = rule.check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        assert [v.location for v in underwidth] == [(25.0, 50.0), (115.0, 50.0)]
        for v in underwidth:
            assert "width 2.000mm; this stretch is not covered by a wire leg" in v.message

    def test_fully_wired_leg_clears_the_underwidth_errors(self) -> None:
        # The unwired stubs are wide enough on their own (6.5 mm > 6.29 mm
        # at 15 A) and the 2.0 mm middle stretch rides the 16 AWG wire
        # (~18.7 mm of extra width at 2 oz): nothing fails.
        pcb, wires = _wired_trunk(trace_width=2.0, end_width=6.5)
        spec = _force_spec(15.0)
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        assert results.errors == []

    def test_same_path_without_a_wire_still_fails_identically(self) -> None:
        pcb, _ = _wired_trunk(trace_width=2.0, reinforced=False)
        spec = _force_spec(15.0)
        with_legs = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, [], spec)).check(
            pcb, _design_rules_2oz()
        )
        baseline = PathAmpacityRule(specs=[spec]).check(pcb, _design_rules_2oz())
        assert [v.message for v in with_legs.errors] == [v.message for v in baseline.errors]
        assert len(with_legs.errors) == 1
        assert "too narrow" in with_legs.errors[0].message

    def test_incomplete_leg_gets_no_credit(self) -> None:
        # Remove one end anchor: reinforcement_incomplete rejects the leg, so
        # path_ampacity must not credit the wire it no longer trusts.
        pcb, wires = _wired_trunk(trace_width=2.0)
        anchor = min((v for v in pcb.vias if v.net_name == _WIRE_NET), key=lambda v: v.position[0])
        pcb.vias.remove(anchor)
        spec = _force_spec(15.0)
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        assert "too narrow" in results.errors[0].message

    def test_unwired_neck_on_the_same_path_still_fails(self) -> None:
        # The wire leg covers only the first stretch; the 0.5 mm neck past
        # its end is judged at its bare copper width and says so.
        pcb = PCB.create(width=200, height=100, center=False)
        pcb.add_trace((20, 50), (70, 50), width=2.4, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((70, 50), (120, 50), width=0.5, layer="F.Cu", net=_WIRE_NET)
        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        leg = WiredLeg(
            net=_WIRE_NET,
            layer="F.Cu",
            points=((20.0, 50.0), (70.0, 50.0)),
            width=2.4,
            gauge=16,
        )
        rule = PathAmpacityRule(specs=[_force_spec(13.42)], wired_legs=[leg])
        results = rule.check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        assert len(underwidth) == 1
        assert "not covered by a wire leg" in underwidth[0].message
        assert "width 0.500mm" in underwidth[0].message

    def test_credited_segment_that_still_fails_states_the_wire(self) -> None:
        # ~224 mm is required at 200 A: even the credited 2.0 + ~18.7 mm
        # effective width fails and must say what was counted -- while the
        # two bare hole-to-pad stubs fail at their own copper width.
        pcb, wires = _wired_trunk(trace_width=2.0)
        spec = _force_spec(200.0)
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        assert len(underwidth) == 3
        (with_wire,) = [v for v in underwidth if "wire =" in v.message]
        assert "width 2.000mm + 16 AWG wire = 20.700mm effective" in with_wire.message
        assert "not covered" not in with_wire.message
        assert with_wire.actual_value == pytest.approx(20.7, abs=0.01)
        assert all(
            "not covered by a wire leg" in v.message for v in underwidth if v is not with_wire
        )

    def test_wire_leg_on_another_layer_does_not_credit(self) -> None:
        pcb, _ = _wired_trunk(trace_width=2.0, reinforced=False)
        spec = _force_spec(15.0)
        leg = WiredLeg(
            net=_WIRE_NET,
            layer="B.Cu",
            points=((20.0, 50.0), (120.0, 50.0)),
            width=2.0,
            gauge=16,
        )
        results = PathAmpacityRule(specs=[spec], wired_legs=[leg]).check(pcb, _design_rules_2oz())
        assert len(results.errors) == 1
        assert "width 2.000mm" in results.errors[0].message

    def test_unsupported_gauge_falls_back_to_no_credit(self) -> None:
        pcb, _ = _wired_trunk(trace_width=2.0, reinforced=False)
        spec = _force_spec(15.0)
        leg = WiredLeg(
            net=_WIRE_NET,
            layer="F.Cu",
            points=((20.0, 50.0), (120.0, 50.0)),
            width=2.0,
            gauge=18,
        )
        with_leg = PathAmpacityRule(specs=[spec], wired_legs=[leg]).check(pcb, _design_rules_2oz())
        baseline = PathAmpacityRule(specs=[spec]).check(pcb, _design_rules_2oz())
        assert [v.message for v in with_leg.errors] == [v.message for v in baseline.errors]

    def test_credit_scales_with_the_layer_copper_thickness(self) -> None:
        # The same wire over 1 oz foil is worth twice the width (same area,
        # half the thickness): the credited stretch that still fails at
        # 200 A reports ~39.4 mm effective at 1 oz versus ~20.7 mm at 2 oz.
        pcb, wires = _wired_trunk(trace_width=2.0)
        spec = _force_spec(200.0)
        rules_1oz = dataclasses.replace(_design_rules_2oz(), outer_copper_oz=1.0)
        from kicad_tools.validate.rules.reinforcement_incomplete import ReinforcementIncompleteRule

        def credited_effective(rules: DesignRules) -> float:
            legs = ReinforcementIncompleteRule(specs=[spec], wires=wires).fully_wired_legs(
                pcb, rules
            )
            results = PathAmpacityRule(specs=[spec], wired_legs=legs).check(pcb, rules)
            (with_wire,) = [v for v in results.errors if "wire =" in v.message]
            return float(with_wire.actual_value)

        assert credited_effective(_design_rules_2oz()) == pytest.approx(20.7, abs=0.01)
        assert credited_effective(rules_1oz) == pytest.approx(39.4, abs=0.05)


class TestButtressWireFusing:
    """Onderdonk fusing is judged on the combined section (#9648)."""

    # 6.0 mm of 2 oz copper fuses at ~121 A for a 1 s pulse; + 16 AWG wire
    # (~18.7 mm credit) raises that to ~499 A. The RMS floor of a 300 A peak
    # at 0.2% duty (~13.45 A -> ~5.4 mm) stays met by the bare 6.0 mm copper,
    # so the fusing check is the only thing that moves.
    _SPEC = {"continuous_a": 1.0, "pulsed_a": 300.0, "duty_cycle": 0.002, "pulse_duration_s": 1.0}

    def test_the_stubs_fuse_but_the_wired_span_carries_the_pulse(self) -> None:
        pcb, wires = _wired_trunk(trace_width=6.0)
        spec = _force_spec(**self._SPEC)
        bare = PathAmpacityRule(specs=[spec]).check(pcb, _design_rules_2oz())
        assert any("would fuse" in v.message for v in bare.errors)
        credited = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec)).check(
            pcb, _design_rules_2oz()
        )
        # The bare ~2.96 mm hole-to-pad stubs still fuse at their own
        # 6.0 mm copper (Issue #9654); the stretch between the anchors
        # rides the wire (~499 A) and survives.
        fused = [v for v in credited.errors if "would fuse" in v.message]
        assert len(fused) == 2
        for v in fused:
            assert "6.000mm of 2.0oz copper" in v.message
            assert "wire" not in v.message

    def test_pulse_above_the_combined_section_names_the_wire(self) -> None:
        # 600 A for 1 s fuses even the combined ~24.7 mm section; the bare
        # stubs fuse at 6.0 mm copper too, but only the credited stretch
        # names the wire.
        pcb, wires = _wired_trunk(trace_width=6.0)
        spec = _force_spec(
            continuous_a=1.0, pulsed_a=600.0, duty_cycle=0.0005, pulse_duration_s=1.0
        )
        rule = PathAmpacityRule(specs=[spec], wired_legs=_wired_legs(pcb, wires, spec))
        results = rule.check(pcb, _design_rules_2oz())
        fused = [v for v in results.errors if "would fuse" in v.message]
        assert len(fused) == 3
        (with_wire,) = [v for v in fused if "wire" in v.message]
        assert "24.700mm effective" in with_wire.message
        assert "16 AWG wire" in with_wire.message


class TestButtressWireTJunction:
    """A wired trunk must not hide an undersized stub on its branch (#9654).

    The first branch segment passes the trunk's midpoint-distance test and
    both of its endpoints project to the same trunk point: it must be
    matched to the leg whose polyline it follows (the branch wire), so the
    2 mm stretch between the junction and the first branch anchor is
    judged at bare copper -- in either leg order, for both the width and
    the fusing checks that share the credit spans.
    """

    @staticmethod
    def _specs(
        *, pulsed_a: float | None = None, duty_cycle: float | None = None
    ) -> list[CurrentPathSpec]:
        trunk = CurrentPathSpec(
            name="TRUNK",
            net_name=_WIRE_NET,
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=15.0,
            reinforcement_eligible=True,
        )
        branch = CurrentPathSpec(
            name="BRANCH",
            net_name=_WIRE_NET,
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J3", "1"),
            continuous_a=15.0,
            pulsed_a=pulsed_a,
            duty_cycle=duty_cycle,
            pulse_duration_s=1.0 if pulsed_a is not None else None,
            reinforcement_eligible=True,
        )
        return [trunk, branch]

    def test_branch_stub_fails_at_bare_copper_in_either_leg_order(self) -> None:
        specs = self._specs()
        pcb, legs = _t_junction(specs)
        assert len(legs) == 2  # the trunk wire and the branch wire
        for wired in (legs, legs[::-1]):
            results = PathAmpacityRule(specs=specs, wired_legs=wired).check(
                pcb, _design_rules_2oz()
            )
            underwidth = [v for v in results.errors if "too narrow" in v.message]
            assert [v.location for v in underwidth] == [pytest.approx((85.0, 52.604))]
            assert "width 2.000mm; this stretch is not covered by a wire leg" in (
                underwidth[0].message
            )
            assert "wire =" not in underwidth[0].message

    def test_branch_stub_pulse_fuses_at_bare_copper_in_either_leg_order(self) -> None:
        specs = self._specs(pulsed_a=100.0, duty_cycle=0.001)
        pcb, legs = _t_junction(specs)
        assert len(legs) == 2
        for wired in (legs, legs[::-1]):
            results = PathAmpacityRule(specs=specs, wired_legs=wired).check(
                pcb, _design_rules_2oz()
            )
            underwidth = [v for v in results.errors if "too narrow" in v.message]
            fused = [v for v in results.errors if "would fuse" in v.message]
            assert [v.location for v in underwidth] == [pytest.approx((85.0, 52.604))]
            assert [v.location for v in fused] == [pytest.approx((85.0, 52.604))]
            for v in fused:
                assert "2.000mm of 2.0oz copper" in v.message
                assert "wire" not in v.message


class TestButtressWireAngledTJunction:
    """An angled branch must not ride the trunk's wire either (#9654).

    The first branch segment leaves the junction at 45 degrees, so its
    midpoint is inside the trunk's corridor and its endpoints project to
    two different trunk positions -- only its far endpoint leaving the
    corridor betrays that it follows the branch, not the trunk. The bare
    stretch between the junction and the first branch anchor must fail
    for both the width and the fusing check, in either leg order.
    """

    def test_angled_branch_stub_fails_at_bare_copper_in_either_leg_order(self) -> None:
        specs = TestButtressWireTJunction._specs()
        pcb, legs = _t_junction(specs, branch_offset=6.0)
        assert len(legs) == 2  # the trunk wire and the branch wire
        for wired in (legs, legs[::-1]):
            results = PathAmpacityRule(specs=specs, wired_legs=wired).check(
                pcb, _design_rules_2oz()
            )
            underwidth = [v for v in results.errors if "too narrow" in v.message]
            assert [v.location for v in underwidth] == [pytest.approx((87.604, 52.604))]
            assert "width 2.000mm; this stretch is not covered by a wire leg" in (
                underwidth[0].message
            )
            assert "wire =" not in underwidth[0].message

    def test_angled_branch_stub_pulse_fuses_at_bare_copper_in_either_leg_order(self) -> None:
        specs = TestButtressWireTJunction._specs(pulsed_a=100.0, duty_cycle=0.001)
        pcb, legs = _t_junction(specs, branch_offset=6.0)
        assert len(legs) == 2
        for wired in (legs, legs[::-1]):
            results = PathAmpacityRule(specs=specs, wired_legs=wired).check(
                pcb, _design_rules_2oz()
            )
            underwidth = [v for v in results.errors if "too narrow" in v.message]
            fused = [v for v in results.errors if "would fuse" in v.message]
            assert [v.location for v in underwidth] == [pytest.approx((87.604, 52.604))]
            assert [v.location for v in fused] == [pytest.approx((87.604, 52.604))]
            for v in fused:
                assert "2.000mm of 2.0oz copper" in v.message
                assert "wire" not in v.message


class TestButtressWireUnwiredBranch:
    """An unwired branch must not inherit the wired trunk's credit (#9654).

    Only the trunk is reinforcement-eligible, so the placer wires one leg,
    entirely along y = 50. The branch's first segment diverges from the
    trunk inside the 6.5 mm copper's corridor; its far endpoint still sits
    inside the widest-copper half-width, so a corridor-only match would
    grant it the trunk's wire. It must be judged at bare copper for both
    the width and the fusing checks, while the trunk keeps its credit.
    """

    @staticmethod
    def _board(
        bend_y: float, *, neck_length: float
    ) -> tuple[PCB, list[CurrentPathSpec], list[dict]]:
        from kicad_tools.pcb.reinforcement_sidecar import build_wire_records

        pcb = PCB.create(width=200, height=120, center=False)
        for a, b, w in (
            ((20, 50), (30, 50), 6.5),
            ((30, 50), (85, 50), 2.0),
            ((85, 50), (140, 50), 2.0),
            ((140, 50), (150, 50), 6.5),
        ):
            pcb.add_trace(a, b, width=w, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace((85, 50), (105, bend_y), width=2.0, layer="F.Cu", net=_WIRE_NET)
        shoulder = (105, bend_y + neck_length)
        if neck_length:
            # Widen only after the branch has cleared the trunk's copper.
            pcb.add_trace((105, bend_y), shoulder, width=2.0, layer="F.Cu", net=_WIRE_NET)
        pcb.add_trace(shoulder, (105, 80), width=6.5, layer="F.Cu", net=_WIRE_NET)
        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=150.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J3", x=105.0, y=80.0, net=_WIRE_NET, drill=1.0, size=2.0)
        trunk = CurrentPathSpec(
            name="TRUNK",
            net_name=_WIRE_NET,
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J2", "1"),
            continuous_a=15.0,
            reinforcement_eligible=True,
        )
        branch = CurrentPathSpec(
            name="BRANCH",
            net_name=_WIRE_NET,
            source=PathEndpoint("J1", "1"),
            sink=PathEndpoint("J3", "1"),
            continuous_a=15.0,
            pulsed_a=100.0,
            duty_cycle=0.001,
            pulse_duration_s=1.0,
            reinforcement_eligible=False,
        )
        specs = [trunk, branch]
        outcome = reinforce_net(pcb, _WIRE_NET, current_paths=specs, all_runs=True)
        return pcb, specs, build_wire_records(outcome, 0.0, 0.0)

    @pytest.mark.parametrize("bend_y", [53.0, 54.0])
    def test_unwired_branch_stub_fails_width_and_fusing(self, bend_y: float) -> None:
        from kicad_tools.validate.checker import DRCChecker

        pcb, specs, wires = self._board(bend_y, neck_length=5.0)
        assert len(wires) == 1  # only the trunk is wired
        errors = (
            DRCChecker(pcb, current_path_specs=specs, reinforcement_wires=wires)
            .check_path_ampacity()
            .errors
        )
        mid = (95.0, (50.0 + bend_y) / 2.0)
        narrow = [v for v in errors if "too narrow" in v.message]
        fused = [v for v in errors if "would fuse" in v.message]
        assert [v.location for v in narrow if v.location[1] > 50.5 and v.location[0] < 100] == [
            pytest.approx(mid)
        ]
        assert [v.location for v in fused if v.location[1] > 50.5 and v.location[0] < 100] == [
            pytest.approx(mid)
        ]
        for v in errors:
            if v.location[1] > 50.5 and v.location[0] < 100:
                assert "wire" not in v.message.replace("not covered by a wire leg", "")
        # The eligible trunk keeps its wire credit: nothing fails on y = 50
        # between the anchors.
        assert not [
            v for v in errors if abs(v.location[1] - 50.0) < 0.5 and 31.5 < v.location[0] < 138.5
        ]

    @pytest.mark.parametrize("bend_y", [53.0, 54.0])
    def test_widening_at_the_bend_gives_both_paths_a_physical_return(self, bend_y: float) -> None:
        from kicad_tools.router.current_paths import resolve_current_path

        pcb, specs, _ = self._board(bend_y, neck_length=0.0)
        for spec in specs:
            result = resolve_current_path(pcb, spec)
            assert result.status == "ambiguous"
            assert result.witness["loop_branches"]


class TestButtressWireCreditThroughChecker:
    def test_check_path_ampacity_credits_placed_wires(self) -> None:
        from kicad_tools.validate.checker import DRCChecker

        # The 16 mm end stretches carry 15 A on bare copper past the
        # anchors even at the checker's default foil weight AND at the
        # jlcpcb profile's -20% finished-width bound (12.8 mm, Issue
        # #10803); the 2.0 mm middle is rescued by the wire.
        pcb, wires = _wired_trunk(trace_width=2.0, end_width=16.0)
        checker = DRCChecker(pcb, current_path_specs=[_force_spec(15.0)], reinforcement_wires=wires)
        assert checker.check_path_ampacity().errors == []

        # Break the wire (one end anchor gone): the credit disappears and
        # the bare-width error comes back on the middle stretch.
        anchor = min((v for v in pcb.vias if v.net_name == _WIRE_NET), key=lambda v: v.position[0])
        pcb.vias.remove(anchor)
        broken = DRCChecker(pcb, current_path_specs=[_force_spec(15.0)], reinforcement_wires=wires)
        errors = broken.check_path_ampacity().errors
        assert errors and "too narrow" in errors[0].message
        assert "width 2.000mm" in errors[0].message

    def test_unreinforced_board_output_is_unchanged(self) -> None:
        from kicad_tools.validate.checker import DRCChecker

        pcb, _ = _wired_trunk(trace_width=2.0, reinforced=False)
        checker = DRCChecker(pcb, current_path_specs=[_force_spec(15.0)])
        errors = checker.check_path_ampacity().errors
        assert len(errors) == 1
        assert "too narrow" in errors[0].message


class TestSurfaceStripGrantsNoAmpacityCredit:
    """A declared surface-soldered mask strip is not a buttress wire (Issue #11472).

    ``surface_strips`` sit beside ``wires`` in the sidecar and no ampacity
    consumer reads them, so declaring one between the path's two pads leaves
    ``fully_wired_legs`` empty and an under-width path failing exactly as before.
    """

    STRIPS = [
        {
            "layer": "B.Mask",
            "graphic_uuid": "72aa04a6-05d0-4a28-beef-27e9b3a63731",
            "pads": [{"ref": "J1", "pad": "1"}, {"ref": "J2", "pad": "1"}],
        }
    ]

    def _sidecar_wires(self, tmp_path, strips):
        from kicad_tools.pcb.reinforcement_sidecar import (
            load_wires_if_present,
            render_sidecar,
            sidecar_path,
        )

        board = tmp_path / "board.kicad_pcb"
        board.write_text("(kicad_pcb)")
        sidecar_path(board).write_text(render_sidecar([], strips))
        return load_wires_if_present(board)

    def test_declared_strip_yields_no_wired_leg_and_no_credit(self, tmp_path) -> None:
        from kicad_tools.validate.checker import DRCChecker

        pcb, _ = _wired_trunk(trace_width=2.0, reinforced=False)
        spec = _force_spec(15.0)
        outcomes = {}
        for label, strips in (("without", None), ("with", self.STRIPS)):
            wires = self._sidecar_wires(tmp_path, strips)
            assert wires == []
            assert _wired_legs(pcb, wires, spec) == []
            checker = DRCChecker(pcb, current_path_specs=[spec], reinforcement_wires=wires)
            errors = checker.check_path_ampacity().errors
            assert len(errors) == 1 and "too narrow" in errors[0].message
            outcomes[label] = [(e.message, e.location) for e in errors]
        assert outcomes["with"] == outcomes["without"]

    def test_a_real_wire_alongside_strips_is_credited_exactly_as_without(self, tmp_path) -> None:
        from kicad_tools.pcb.reinforcement_sidecar import (
            load_wires_if_present,
            render_sidecar,
            sidecar_path,
        )

        pcb, wires = _wired_trunk(trace_width=2.0, end_width=16.0)
        spec = _force_spec(15.0)
        board = tmp_path / "board.kicad_pcb"
        board.write_text("(kicad_pcb)")
        sidecar_path(board).write_text(render_sidecar(wires, self.STRIPS))
        with_strips = load_wires_if_present(board)
        assert with_strips == wires
        assert _wired_legs(pcb, with_strips, spec) == _wired_legs(pcb, wires, spec)


class TestButtressWireCreditFromReinforceNet:
    """The uncovered-stretch verdict on legs the placer itself derived (#9666).

    The uncovered-stretch cases above feed ``PathAmpacityRule`` hand-built
    ``WiredLeg`` geometry; this one builds a layer-change board, lets
    ``reinforce_net`` anchor only the F.Cu leg, and judges the credit through
    the real leg derivation (frame, per-layer splitting, run chaining).
    """

    def test_bcu_stretch_outside_a_reinforce_net_leg_still_fails(self) -> None:
        from kicad_tools.pcb.reinforcement_sidecar import build_wire_records

        # F.Cu (20,50)->(70,50) 2.4 mm, via at (70,50), B.Cu
        # (70,50)->(120,50) 2.4 mm, one declared 13.42 A eligible path.
        # reinforce_net anchors the F.Cu leg only, so path_ampacity credits
        # the F.Cu span between that leg's anchors and must judge both the
        # B.Cu stretch and the F.Cu hole-to-pad stubs at bare copper width
        # (Issue #9654).
        pcb = PCB.create(width=200, height=100, center=False)
        pcb.add_trace((20, 50), (70, 50), width=2.4, layer="F.Cu", net=_WIRE_NET)
        pcb.add_via(70, 50, size=0.6, drill=0.3, net=_WIRE_NET)
        pcb.add_trace((70, 50), (120, 50), width=2.4, layer="B.Cu", net=_WIRE_NET)
        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=_WIRE_NET, drill=1.0, size=2.0)
        spec = _force_spec(13.42)
        outcome = reinforce_net(pcb, _WIRE_NET, current_paths=[spec], layer="F.Cu")
        wires = build_wire_records(outcome, 0.0, 0.0)
        legs = _wired_legs(pcb, wires, spec)

        # The placer derived exactly the F.Cu leg: the B.Cu stretch of the
        # same path is anchored on no layer and must not be credited.
        assert [(leg.layer, leg.points, leg.width, leg.gauge) for leg in legs] == [
            ("F.Cu", ((20.0, 50.0), (70.0, 50.0)), 2.4, 16)
        ]
        results = PathAmpacityRule(specs=[spec], wired_legs=legs).check(pcb, _design_rules_2oz())
        underwidth = [v for v in results.errors if "too narrow" in v.message]
        # The B.Cu stretch fails at bare copper, and so do the two F.Cu
        # hole-to-pad stubs outside the leg's anchors; only the anchored
        # F.Cu span between them rides the wire (Issue #9654).
        assert len(underwidth) == 3
        for v in underwidth:
            assert "width 2.400mm" in v.message
            assert "not covered by a wire leg" in v.message
        (bcu,) = [v for v in underwidth if v.layer == "B.Cu"]
        assert "trace on B.Cu too narrow" in bcu.message
        assert bcu.location == pytest.approx((95.0, 50.0))
        assert sorted(v.location[0] for v in underwidth if v.layer == "F.Cu") == (
            pytest.approx([21.479, 68.871], abs=0.01)
        )


# --------------------------------------------------------------------------
# Operating cases: simultaneous currents on shared copper (Issue #10361)
# --------------------------------------------------------------------------


def _case(name: str, *contributions: tuple[str, float], overlap: str | None = None):
    from kicad_tools.router.current_paths import CaseContribution, OperatingCase

    return OperatingCase(
        name=name,
        contributions=tuple(CaseContribution(path, amps) for path, amps in contributions),
        pulse_overlap=overlap,
    )


def _case_check(pcb: PCB, cases, specs=None):
    rule = PathAmpacityRule(specs=specs or [_trunk_spec(2), _sense_spec(2)], cases=cases)
    return rule.check(pcb, _design_rules_2oz())


def _shared_feed_pcb(*, reverse_feed: bool = False) -> PCB:
    pcb = _t_network_pcb(trunk_width=0.60, sense_width=0.60)
    if reverse_feed:
        feed = pcb.segments[0]
        feed.start, feed.end = feed.end, feed.start
    return pcb


class TestOperatingCases:
    def test_no_cases_keeps_the_independent_result(self) -> None:
        results = _case_check(_shared_feed_pcb(), None)
        assert results.errors == []
        assert results.warnings == []

    @pytest.mark.parametrize("reverse_feed", [False, True])
    def test_simultaneous_loads_fail_only_on_the_common_feed(self, reverse_feed: bool) -> None:
        pcb = _shared_feed_pcb(reverse_feed=reverse_feed)
        results = _case_check(pcb, [_case("both", ("TRUNK", 2.0), ("SENSE", 2.0))])
        assert results.warnings == []
        (error,) = results.errors
        assert error.layer == "F.Cu"
        assert error.location == pytest.approx((40.0, 50.0))
        assert error.required_value == pytest.approx(1.016, abs=1e-3)
        assert error.actual_value == pytest.approx(0.60)
        assert set(error.items) == {"both", "TRUNK", "SENSE", "NET1"}
        assert "TRUNK +2A" in error.message and "SENSE +2A" in error.message
        assert "combined 4A" in error.message

    def test_each_load_alone_passes(self) -> None:
        cases = [_case("charge", ("TRUNK", 2.0)), _case("support", ("SENSE", 2.0))]
        results = _case_check(_shared_feed_pcb(), cases)
        assert results.errors == []
        assert results.warnings == []

    @pytest.mark.parametrize("reverse_feed", [False, True])
    def test_equal_and_opposing_contributions_cancel_on_the_shared_span(
        self, reverse_feed: bool
    ) -> None:
        pcb = _shared_feed_pcb(reverse_feed=reverse_feed)
        results = _case_check(pcb, [_case("opposed", ("TRUNK", 2.0), ("SENSE", -2.0))])
        assert results.errors == []
        assert results.warnings == []

    def test_opposing_unequal_contributions_leave_the_difference(self) -> None:
        pcb = _t_network_pcb(trunk_width=0.60, sense_width=0.60)
        pcb.segments[0].width = 0.20  # the shared feed
        # Declared ratings are tiny, so only the case judges the copper:
        # 2 A and -0.5 A leave 1.5 A on the feed, while each branch after the
        # junction still carries its own current and passes.
        specs = [_trunk_spec(0.1), _sense_spec(0.1)]
        results = _case_check(pcb, [_case("net", ("TRUNK", 2.0), ("SENSE", -0.5))], specs=specs)
        (error,) = [e for e in results.errors if "Operating case" in e.message]
        assert error.location == pytest.approx((40.0, 50.0))
        assert "combined 1.5A" in error.message

    def test_reversing_endpoints_and_sign_together_is_the_same_physical_case(self) -> None:
        pcb = _shared_feed_pcb()
        reversed_sense = dataclasses.replace(
            _sense_spec(2), source=PathEndpoint("U3", "1"), sink=PathEndpoint("J1", "1")
        )
        results = _case_check(
            pcb,
            [_case("both", ("TRUNK", 2.0), ("SENSE", -2.0))],
            specs=[_trunk_spec(2), reversed_sense],
        )
        (error,) = results.errors
        assert error.location == pytest.approx((40.0, 50.0))
        assert "combined 4A" in error.message

    def test_overlapping_declarations_alone_never_sum(self) -> None:
        # Both paths are declared but no case lists them together.
        results = _case_check(_shared_feed_pcb(), [_case("only-trunk", ("TRUNK", 2.0))])
        assert results.errors == []

    def test_cases_are_evaluated_independently(self) -> None:
        cases = [
            _case("a", ("TRUNK", 2.0)),
            _case("both", ("TRUNK", 2.0), ("SENSE", 2.0)),
            _case("b", ("SENSE", 2.0)),
        ]
        results = _case_check(_shared_feed_pcb(), cases)
        assert [e.items[0] for e in results.errors] == ["both"]

    @pytest.mark.parametrize(
        ("cases", "fragment"),
        [
            ([_case("c", ("TRUNK", 2.0), ("NOPE", 1.0))], "unknown path 'NOPE'"),
            ([_case("c", ("TRUNK", 2.0), ("TRUNK", 1.0))], "listed more than once"),
            ([_case("c", ("TRUNK", 0.0))], "zero or non-finite"),
            ([_case("c")], "lists no active path"),
        ],
    )
    def test_bad_case_references_are_diagnosed_and_not_evaluated(self, cases, fragment) -> None:
        results = _case_check(_shared_feed_pcb(), cases)
        assert any(
            fragment in e.message and "cannot be evaluated" in e.message for e in results.errors
        )
        # Never a verdict on a partial total.
        assert not any("too narrow" in e.message for e in results.errors)

    def test_ambiguous_path_name_is_diagnosed(self) -> None:
        twin = dataclasses.replace(_sense_spec(2), name="TRUNK")
        results = _case_check(
            _shared_feed_pcb(), [_case("c", ("TRUNK", 2.0))], specs=[_trunk_spec(2), twin]
        )
        assert any("ambiguous" in e.message for e in results.errors)

    def test_unresolved_member_is_visible_and_blocks_a_clean_verdict(self) -> None:
        pcb = _shared_feed_pcb()
        pcb.segments.pop(2)  # SENSE loses its copper
        results = _case_check(pcb, [_case("both", ("TRUNK", 2.0), ("SENSE", 2.0))])
        case_errors = [e for e in results.errors if "Operating case" in e.message]
        assert len(case_errors) == 1
        assert "'SENSE'" in case_errors[0].message and "unresolved" in case_errors[0].message
        assert "too narrow" not in case_errors[0].message


def _undetermined(results) -> list:
    return [w for w in results.warnings if "NOT determined" in w.message]


class TestOperatingCasePulses:
    @pytest.mark.parametrize(
        ("overlap", "sense_sign", "reverse", "fails"),
        [
            ("coincident", 1, False, True),
            ("coincident", 1, True, True),
            ("disjoint", 1, False, False),
            ("coincident", -1, False, False),
        ],
    )
    def test_local_pulse_fusing(self, overlap, sense_sign, reverse, fails) -> None:
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=1.8)
        if reverse:
            feed = pcb.segments[0]
            feed.start, feed.end = feed.end, feed.start
        specs = [
            dataclasses.replace(s, pulsed_a=15, duty_cycle=0.01, pulse_duration_s=2)
            for s in (_trunk_spec(0.1), _sense_spec(0.1))
        ]
        result = _case_check(
            pcb,
            [_case("both", ("TRUNK", 0.1), ("SENSE", sense_sign * 0.1), overlap=overlap)],
            specs=specs,
        )
        assert len(result.errors) == int(fails)
        assert not result.warnings
        if fails:
            error = result.errors[0]
            assert error.location == pytest.approx((40, 50))
            assert error.actual_value == pytest.approx(30)
            assert error.required_value == pytest.approx(25.72, abs=0.02)

    def test_single_pulse_on_steady_feed_uses_finished_width(self) -> None:
        from kicad_tools.manufacturers import get_profile

        pcb = _t_network_pcb(trunk_width=1.8, sense_width=1.8)
        rules = get_profile("jlcpcb").get_design_rules(2, 2.0)
        specs = [
            _trunk_spec(1.5),
            dataclasses.replace(
                _sense_spec(0.1), pulsed_a=20, duty_cycle=0.001, pulse_duration_s=2
            ),
        ]
        result = PathAmpacityRule(
            specs=specs, cases=[_case("start", ("TRUNK", 1.5), ("SENSE", 0.1))]
        ).check(pcb, rules)
        (error,) = result.errors
        assert error.location == pytest.approx((40, 50))
        assert error.actual_value == pytest.approx(21.5)
        assert error.required_value == pytest.approx(25.72 * 0.8, abs=0.02)

    def test_shared_wire_fusing_credit_ends_at_the_anchors(self) -> None:
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=1.8)
        wire = WiredLeg("NET1", "F.Cu", ((20, 50), (60, 50)), 1.8, 16, (5, 35))
        specs = [
            dataclasses.replace(s, pulsed_a=15, duty_cycle=0.01, pulse_duration_s=2)
            for s in (_trunk_spec(0.1), _sense_spec(0.1))
        ]
        rule = PathAmpacityRule(
            specs=specs,
            wired_legs=[wire],
            cases=[_case("start", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="coincident")],
        )
        errors = rule.check(pcb, _design_rules_2oz()).errors
        assert sorted(error.location for error in errors) == [(22.5, 50), (57.5, 50)]
        assert all(error.actual_value == 30 for error in errors)

    def test_combined_exposure_already_judged_on_the_single_path(self) -> None:
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=1.8)
        specs = [
            dataclasses.replace(_trunk_spec(0.1), pulsed_a=30, duty_cycle=0.01, pulse_duration_s=2),
            _sense_spec(1),
        ]
        result = _case_check(pcb, [_case("both", ("TRUNK", 0.1), ("SENSE", -1))], specs=specs)
        assert len(result.errors) == 2
        assert all(e.items[0] == "TRUNK" for e in result.errors)

    def test_missing_duration_names_the_contributor(self) -> None:
        specs = [
            dataclasses.replace(_trunk_spec(0.1), pulsed_a=8, duty_cycle=0.01),
            dataclasses.replace(_sense_spec(0.1), pulsed_a=8, duty_cycle=0.01, pulse_duration_s=2),
        ]
        result = _case_check(
            _t_network_pcb(trunk_width=1.8, sense_width=1.8),
            [_case("start", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="coincident")],
            specs=specs,
        )
        assert not result.errors
        assert any("pulse_duration_s for TRUNK" in warning.message for warning in result.warnings)

    def test_fusing_flags_unknown_pulse_edges(self) -> None:
        specs = [
            dataclasses.replace(s, pulsed_a=8, duty_cycle=0.01, pulse_duration_s=t)
            for s, t in [(_trunk_spec(0.1), 1), (_sense_spec(0.1), 2)]
        ]
        result = _case_check(
            _t_network_pcb(trunk_width=1.8, sense_width=1.8),
            [_case("start", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="coincident")],
            specs=specs,
        )
        assert not result.errors
        (warning,) = result.warnings
        assert "unequal coincident durations" in warning.message

    @staticmethod
    def _pulsed(spec: CurrentPathSpec, duty: float | None) -> CurrentPathSpec:
        return dataclasses.replace(spec, pulsed_a=4.0, duty_cycle=duty)

    def test_two_pulsed_members_without_overlap_are_undetermined(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), 0.2), self._pulsed(_sense_spec(0.1), 0.2)]
        results = _case_check(
            _shared_feed_pcb(), [_case("pulses", ("TRUNK", 0.1), ("SENSE", 0.1))], specs=specs
        )
        (warning,) = _undetermined(results)
        assert "RMS and peak" in warning.message
        assert "pulse_overlap" in warning.message
        assert set(warning.items) >= {"pulses", "TRUNK", "SENSE"}
        assert not [e for e in results.errors if "Operating case" in e.message]

    def test_existing_single_path_pulse_checks_still_run(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), None), _sense_spec(0.1)]
        results = _case_check(
            _shared_feed_pcb(), [_case("one", ("TRUNK", 0.1), ("SENSE", 0.1))], specs=specs
        )
        # The peak-as-continuous assumption is still disclosed per path.
        assert any(v.severity == "info" and "TRUNK" in v.message for v in results.violations)
        assert _undetermined(results) == []

    def test_coincident_pulses_with_a_common_duty_are_determined(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), 0.5), self._pulsed(_sense_spec(0.1), 0.5)]
        results = _case_check(
            _shared_feed_pcb(),
            [_case("together", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="coincident")],
            specs=specs,
        )
        # Peaks add to 8 A, base 0.2 A: RMS = sqrt(0.5*8**2 + 0.5*0.2**2) ~ 5.66 A.
        (error,) = [e for e in results.errors if "Operating case" in e.message]
        assert "combined" in error.message
        assert error.required_value > 1.5
        assert _undetermined(results) == []

    def test_coincident_pulses_with_different_duty_leave_rms_undetermined(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), 0.5), self._pulsed(_sense_spec(0.1), 0.25)]
        results = _case_check(
            _shared_feed_pcb(),
            [_case("together", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="coincident")],
            specs=specs,
        )
        (warning,) = _undetermined(results)
        assert "combined RMS current" in warning.message
        assert "peak" not in warning.message.split("missing")[0]
        assert "common 'duty_cycle'" in warning.message

    def test_disjoint_pulses_need_duty_cycles_summing_to_one_at_most(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), 0.7), self._pulsed(_sense_spec(0.1), 0.7)]
        results = _case_check(
            _shared_feed_pcb(),
            [_case("alt", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="disjoint")],
            specs=specs,
        )
        (warning,) = _undetermined(results)
        assert "summing to at most 1" in warning.message

    def test_disjoint_pulses_with_valid_duty_are_determined(self) -> None:
        specs = [self._pulsed(_trunk_spec(0.1), 0.3), self._pulsed(_sense_spec(0.1), 0.3)]
        results = _case_check(
            _shared_feed_pcb(),
            [_case("alt", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="disjoint")],
            specs=specs,
        )
        assert _undetermined(results) == []


def _series_via_pcb(*, drill: float, unrelated_via: bool = False) -> PCB:
    """T network whose shared feed crosses F.Cu -> B.Cu through one series via."""
    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="U3", x=60, y=70, net="NET1")
    pcb.add_trace(("J1", "1"), (30, 50), width=3.0, layer="F.Cu", net="NET1")
    pcb.add_via(30, 50, size=drill + 0.3, drill=drill, net="NET1")
    pcb.add_trace((30, 50), (60, 50), width=3.0, layer="B.Cu", net="NET1")
    pcb.add_trace((60, 50), ("J2", "1"), width=3.0, layer="B.Cu", net="NET1")
    pcb.add_trace((60, 50), ("U3", "1"), width=3.0, layer="B.Cu", net="NET1")
    if unrelated_via:
        pcb.add_via(60, 60, size=drill + 0.3, drill=drill, net="NET1")
    return pcb


class TestOperatingCaseViaTransfer:
    def test_series_via_between_individual_and_combined_demand(self) -> None:
        # 0.8 mm drill carries ~3.17 A: enough for 2 A alone, not for 4 A.
        pcb = _series_via_pcb(drill=0.8)
        alone = _case_check(pcb, [_case("one", ("TRUNK", 2.0))])
        assert alone.errors == [] and alone.warnings == []
        both = _case_check(pcb, [_case("both", ("TRUNK", 2.0), ("SENSE", 2.0))])
        transfers = [v for v in both.violations if "layer change" in v.message]
        assert len(transfers) == 1  # identified once, not once per path
        (transfer,) = transfers
        assert transfer.required_value == pytest.approx(4.0)
        assert transfer.actual_value == pytest.approx(3.165, abs=0.01)
        assert set(transfer.items) >= {"both", "TRUNK", "SENSE"}
        assert "F.Cu -> B.Cu" in transfer.message

    @pytest.mark.parametrize(("amps", "expected"), [(-2, [4.0]), (2, [])])
    def test_reversed_via_traversal(self, amps, expected):
        sense = _sense_spec(2)
        reverse = dataclasses.replace(sense, source=sense.sink, sink=sense.source)
        result = _case_check(
            _series_via_pcb(drill=0.8),
            [_case("via", ("TRUNK", 2), ("SENSE", amps))],
            [_trunk_spec(2), reverse],
        )
        assert [
            v.required_value for v in result.violations if "layer change" in v.message
        ] == expected

    def test_shared_section_of_four_layer_barrel(self):
        pcb = PCB.create(layers=4, width=200, height=120, center=False)
        for ref, x, y in [("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)]:
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net="NET1")
        for endpoint, layer in [("J1", "F.Cu"), ("J2", "B.Cu"), ("U3", "In1.Cu")]:
            pcb.add_trace((30, 50), (endpoint, "1"), width=3.0, layer=layer, net="NET1")
        pcb.add_via(30, 50, size=1.1, drill=0.8, net="NET1")
        result = _case_check(pcb, [_case("via", ("TRUNK", 2), ("SENSE", 2))])
        (error,) = result.errors
        assert "F.Cu -> In1.Cu" in error.message
        assert error.required_value == 4

    def test_opposing_contributions_cancel_through_the_via(self) -> None:
        results = _case_check(
            _series_via_pcb(drill=0.8), [_case("opp", ("TRUNK", 2.0), ("SENSE", -2.0))]
        )
        assert results.errors == [] and results.warnings == []

    def test_unrelated_same_net_via_gets_no_contribution(self) -> None:
        pcb = _series_via_pcb(drill=0.8, unrelated_via=True)
        results = _case_check(pcb, [_case("both", ("TRUNK", 2.0), ("SENSE", 2.0))])
        transfers = [v for v in results.violations if "layer change" in v.message]
        assert len(transfers) == 1
        assert transfers[0].location == pytest.approx((30.0, 50.0))

    @pytest.mark.parametrize("case", ["matched", "other_net", "other_layer", "nearby", "pad"])
    def test_wire_endpoint_names_the_unqualified_joint_in_operating_case(self, case: str) -> None:
        from kicad_tools.validate.rules.reinforcement_incomplete import WiredLeg, _Anchor

        # 1.416 mm drill carries ~4.75 A: enough for 3 A alone, not for 3 A + 3 A.
        pcb = _series_via_pcb(drill=1.416)
        via = pcb.vias[0]
        if case == "nearby":
            via = dataclasses.replace(via, position=(30.1, 50))
        leg = WiredLeg(
            net="OTHER" if case == "other_net" else "NET1",
            layer="In1.Cu" if case == "other_layer" else "B.Cu",
            points=((30, 50), (60, 50)),
            width=3.0,
            gauge=16,
            anchors=(_Anchor(via.position, 0, None if case == "pad" else via, via.size / 2),),
        )
        specs = [_trunk_spec(3), _sense_spec(3)]
        cases = [_case("both", ("TRUNK", 3.0), ("SENSE", 3.0))]
        baseline = PathAmpacityRule(specs=specs, cases=cases).check(pcb, _design_rules_2oz()).errors
        actual = (
            PathAmpacityRule(specs=specs, cases=cases, wired_legs=[leg])
            .check(pcb, _design_rules_2oz())
            .errors
        )
        assert len(actual) == len(baseline) == 1
        assert actual[0].severity == baseline[0].severity == "error"
        assert actual[0].actual_value == baseline[0].actual_value
        assert actual[0].required_value == baseline[0].required_value == pytest.approx(6.0)
        if case == "matched":
            assert "reinforcement-wire endpoint (16 AWG)" in actual[0].message
            assert "plated barrels only" in actual[0].message
            assert (
                "Qualify through-wire and solder-joint current capacity separately."
                in actual[0].message
            )
        else:
            assert actual[0].message == baseline[0].message

    def test_wire_endpoint_matches_any_contributing_cover_net(self) -> None:
        from kicad_tools.router.current_paths import LayerChange
        from kicad_tools.validate.rules.path_operating_cases import (
            CombinedCurrent,
            Cover,
            ElementResult,
        )
        from kicad_tools.validate.rules.reinforcement_incomplete import WiredLeg, _Anchor

        pcb = _series_via_pcb(drill=1.416)
        via = pcb.vias[0]
        change = LayerChange(
            position=via.position,
            from_layer="F.Cu",
            to_layer="B.Cu",
            vias=((via.position, via.drill, via.size),),
        )
        first_spec = dataclasses.replace(_trunk_spec(3), net_name="OTHER")
        second_spec = _sense_spec(3)
        cover_a = Cover("transfer", ("transfer", "OTHER"), 0.0, 3.0, 1, change, first_spec)
        cover_b = Cover("transfer", ("transfer", "NET1"), 0.0, 3.0, 1, change, second_spec)
        combined = CombinedCurrent(6.0, "continuous")
        element = ElementResult(
            cover=cover_a,
            x0=0.0,
            x1=3.0,
            lo=combined,
            hi=combined,
            covers=(cover_a, cover_b),
            independent_a=3.0,
        )
        leg = WiredLeg(
            net="NET1",
            layer="B.Cu",
            points=((30, 50), (60, 50)),
            width=3.0,
            gauge=16,
            anchors=(_Anchor(via.position, 0, via, via.size / 2),),
        )
        rule = PathAmpacityRule(specs=[first_spec, second_spec], wired_legs=[leg])
        violation = rule._case_violation(
            _case("both", ("TRUNK", 3.0), ("SENSE", 3.0)),
            element,
            {
                "key": ("transfer",),
                "kind": "transfer",
                "capacity_a": change.current_capacity_a(),
                "location": change.position,
            },
            {"TRUNK": 3.0, "SENSE": 3.0},
            sure=True,
            lo_a=6.0,
            hi_a=6.0,
        )
        assert "reinforcement-wire endpoint (16 AWG)" in violation.message
        assert "plated barrels only" in violation.message


@pytest.mark.parametrize(
    ("duty", "expected"), [(None, 3.9), (1, 2), (0.5, ((3.9**2 + 2**2) / 2) ** 0.5)]
)
def test_opposing_pulse_levels(duty, expected):
    from kicad_tools.validate.rules.path_operating_cases import Wave, combine_waves

    waves = [Wave("supply", 4), Wave("return", -0.1, -2, duty)]
    assert combine_waves(waves, None).current_a == pytest.approx(expected)


@pytest.mark.parametrize("overlap", ["coincident", "disjoint"])
def test_no_between_pulse_state_at_full_duty(overlap):
    from kicad_tools.validate.rules.path_operating_cases import Wave, combine_waves

    duty = 1 if overlap == "coincident" else 0.5
    waves = [Wave("supply", 6), Wave("A", -0.1, -2, duty), Wave("B", -0.1, -2, duty)]
    expected = 2 if overlap == "coincident" else 3.9
    assert combine_waves(waves, overlap).current_a == pytest.approx(expected)


def test_many_unknown_directions_bound_mixed_contributions():
    from kicad_tools.validate.rules.path_operating_cases import Member, _extremes

    members = [(Member(_trunk_spec(2), 2 if i % 2 else -2), 0) for i in range(11)]
    low, high = _extremes(members, None)
    assert (low.current_a, high.current_a) == (0, 22)


# --------------------------------------------------------------------------
# Bounded two-pulse overlap (Issue #11493)
# --------------------------------------------------------------------------


class TestBoundedTwoPulseOverlap:
    """Phase-independent RMS bounds for two unequal-duty rectangular pulse trains."""

    def test_reported_same_direction_and_reversed_bounds(self) -> None:
        from kicad_tools.validate.rules.path_operating_cases import Wave, combine_waves

        same = [Wave("MOV", 0.001, 30.0, 0.06), Wave("module", 0.2, 10.0, 0.01)]
        result = combine_waves(same, "bounded")
        assert result.basis == "rms-bound"
        assert result.undetermined == ()
        assert result.lower_current_a == pytest.approx(7.467273, abs=1e-6)
        assert result.current_a == pytest.approx(7.851113, abs=1e-6)
        # Matches disjoint at f=0 on the lower endpoint.
        assert result.lower_current_a == pytest.approx(
            combine_waves(same, "disjoint").current_a, abs=1e-9
        )

        # Reversing module traversal moves the maximum RMS to zero overlap (f = 0).
        reversed_waves = [Wave("MOV", 0.001, 30.0, 0.06), Wave("module", -0.2, -10.0, 0.01)]
        rev_result = combine_waves(reversed_waves, "bounded")
        assert rev_result.basis == "rms-bound"
        assert rev_result.undetermined == ()
        assert rev_result.lower_current_a == pytest.approx(6.959829, abs=1e-6)
        assert rev_result.current_a == pytest.approx(7.370144, abs=1e-6)
        assert rev_result.current_a == pytest.approx(
            combine_waves(reversed_waves, "disjoint").current_a, abs=1e-9
        )

    def test_positive_minimum_overlap_full_duty_and_steady_offset(self) -> None:
        import math

        from kicad_tools.validate.rules.path_operating_cases import Wave, combine_waves

        # Duties summing above 1: d1=0.7, d2=0.6 -> 0.3 <= f <= 0.6, plus steady 2.0 A offset.
        steady = Wave("DC", 2.0)
        w1 = Wave("A", 0.5, 10.5, 0.7)  # a = +10
        w2 = Wave("B", 0.2, 6.2, 0.6)  # b = +6
        B = 2.0 + 0.5 + 0.2  # 2.7
        expected_lo = math.sqrt(
            0.0 * B**2 + 0.4 * (B + 10.0) ** 2 + 0.3 * (B + 6.0) ** 2 + 0.3 * (B + 16.0) ** 2
        )
        expected_hi = math.sqrt(
            0.3 * B**2 + 0.1 * (B + 10.0) ** 2 + 0.0 * (B + 6.0) ** 2 + 0.6 * (B + 16.0) ** 2
        )
        res = combine_waves([steady, w1, w2], "bounded")
        assert res.basis == "rms-bound"
        assert res.lower_current_a == pytest.approx(expected_lo, abs=1e-9)
        assert res.current_a == pytest.approx(expected_hi, abs=1e-9)

        # Opposing pulses with positive minimum overlap: max occurs at f_min = 0.3.
        w2_opp = w2.flipped()  # base=-0.2, peak=-6.2 -> b = -6
        B_opp = 2.0 + 0.5 - 0.2  # 2.3
        expected_opp_hi = math.sqrt(
            0.0 * B_opp**2
            + 0.4 * (B_opp + 10.0) ** 2
            + 0.3 * (B_opp - 6.0) ** 2
            + 0.3 * (B_opp + 4.0) ** 2
        )
        expected_opp_lo = math.sqrt(
            0.3 * B_opp**2
            + 0.1 * (B_opp + 10.0) ** 2
            + 0.0 * (B_opp - 6.0) ** 2
            + 0.6 * (B_opp + 4.0) ** 2
        )
        res_opp = combine_waves([steady, w1, w2_opp], "bounded")
        assert res_opp.lower_current_a == pytest.approx(expected_opp_lo, abs=1e-9)
        assert res_opp.current_a == pytest.approx(expected_opp_hi, abs=1e-9)

        # Full-duty endpoint: d1=1.0, d2=0.25 -> f_min == f_max == 0.25, exact collapse.
        full = [Wave("DC", 1.0), Wave("A", 0.5, 5.5, 1.0), Wave("B", 0.2, 4.2, 0.25)]
        B_full = 1.7
        expected_full = math.sqrt(0.75 * (B_full + 5.0) ** 2 + 0.25 * (B_full + 9.0) ** 2)
        res_full = combine_waves(full, "bounded")
        assert res_full.lower_current_a == pytest.approx(expected_full, abs=1e-9)
        assert res_full.current_a == pytest.approx(expected_full, abs=1e-9)

    def test_lone_pulse_missing_duty_three_pulses_and_unknown_overlap(self) -> None:
        from kicad_tools.validate.rules.path_operating_cases import Wave, combine_waves

        # Lone pulsed member retains its existing RMS / peak-as-continuous calculation.
        lone_rms = combine_waves([Wave("DC", 1.0), Wave("P1", 0.5, 5.5, 0.25)], "bounded")
        assert lone_rms == combine_waves([Wave("DC", 1.0), Wave("P1", 0.5, 5.5, 0.25)], None)
        assert lone_rms.basis == "rms"

        lone_peak = combine_waves([Wave("DC", 1.0), Wave("P1", 0.5, 5.5, None)], "bounded")
        assert lone_peak == combine_waves([Wave("DC", 1.0), Wave("P1", 0.5, 5.5, None)], None)
        assert lone_peak.basis == "peak-as-continuous"

        # Missing duty leaves RMS undetermined and names the missing path.
        missing = combine_waves([Wave("A", 0.1, 10.0, 0.2), Wave("B", 0.1, 10.0, None)], "bounded")
        assert missing.basis == "continuous"
        assert missing.current_a == pytest.approx(0.2)
        assert missing.undetermined == ("RMS",)
        assert "B" in missing.missing and "duty_cycle" in missing.missing

        # Three pulsed members cannot use the two-pulse bound.
        three = combine_waves(
            [
                Wave("A", 0.1, 10.0, 0.1),
                Wave("B", 0.1, 10.0, 0.1),
                Wave("C", 0.1, 10.0, 0.1),
            ],
            "bounded",
        )
        assert three.basis == "continuous"
        assert three.current_a == pytest.approx(0.3)
        assert three.undetermined == ("RMS",)
        assert "two pulsed" in three.missing and "3" in three.missing

        # Unrecognized non-empty overlap must not fall through to disjoint.
        unknown = combine_waves([Wave("A", 0.1, 10.0, 0.1), Wave("B", 0.1, 10.0, 0.1)], "bogus")
        assert unknown.basis == "continuous"
        assert "RMS" in unknown.undetermined and "peak" in unknown.undetermined

    def test_reported_feed_finished_width_screen_and_fusing_guard(self) -> None:
        from kicad_tools.manufacturers import get_profile
        from kicad_tools.validate.rules.path_ampacity import MARGIN_FINISHED_WIDTH_SHORTFALL

        # 3.00 mm artwork at 2 oz external with JLCPCB -20% tolerance -> 2.400 mm finished.
        # Same-direction MOV+module RMS bound is 7.467273..7.851113 A, requiring 2.404346..2.576460 mm.
        pcb = _t_network_pcb(trunk_width=3.0, sense_width=3.0)
        rules = get_profile("jlcpcb").get_design_rules(2, 2.0)
        mov = dataclasses.replace(
            _trunk_spec(0.001),
            name="MOV",
            pulsed_a=30.0,
            duty_cycle=0.06,
            pulse_duration_s=0.0005,
        )
        module = dataclasses.replace(
            _sense_spec(0.2),
            name="module",
            pulsed_a=10.0,
            duty_cycle=0.01,
            pulse_duration_s=0.15,
        )
        case = _case("feed", ("MOV", 0.001), ("module", 0.2), overlap="bounded")
        rule = PathAmpacityRule(specs=[mov, module], cases=[case], manufacturer_id="jlcpcb")
        results = rule.check(pcb, rules)

        # Shortfall across the whole range -> definite error at finished-width lower bound.
        (error,) = results.errors
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.actual_value == pytest.approx(2.400, abs=1e-6)
        assert error.required_value == pytest.approx(2.576460, abs=1e-5)
        assert "phase-independent RMS bound" in error.message
        assert "7.467A to 7.851A" in error.message
        assert "2.400mm" in error.message
        assert "2.576mm" in error.message
        assert "traversal direction not established" not in error.message

        # Case screening records capture the bounded interval and sizing basis.
        case_records = [s for s in rule.screenings if s.get("case") == "feed"]
        assert sorted(r["path"] for r in case_records) == ["MOV", "module"]
        for record in case_records:
            assert record["case_current_a"] == pytest.approx(7.851113, abs=1e-5)
            assert record["case_current_basis"] == "rms-bound"
            assert record["case_current_range_a"] == pytest.approx([7.467273, 7.851113], abs=1e-5)
            assert record["case_sizing_bound"] == "phase_independent_rms_upper_bound"
            assert record["case_traversal_known"] is True
            assert record["case_overload_certain"] is True
            assert record["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
            (elem,) = record["elements"]
            assert elem["derated_width_mm"] == pytest.approx(2.400, abs=1e-6)
            assert elem["required_width_mm"] == pytest.approx(2.576460, abs=1e-5)

        # Shared fusing check stays indeterminate for the 0.5 ms and 150 ms pair.
        fusing_warnings = [w for w in results.warnings if "shared pulse fusing" in w.message]
        assert len(fusing_warnings) == 1
        assert "relative pulse edges" in fusing_warnings[0].message
        assert _undetermined(results) == []

    def test_width_between_endpoints_warns_can_exceed_capacity(self) -> None:
        from kicad_tools.manufacturers import get_profile

        # 3.10 mm artwork with -20% -> 2.480 mm finished, between 2.404346 mm and 2.576460 mm.
        pcb = _t_network_pcb(trunk_width=3.1, sense_width=3.1)
        rules = get_profile("jlcpcb").get_design_rules(2, 2.0)
        mov = dataclasses.replace(
            _trunk_spec(0.001),
            name="MOV",
            pulsed_a=30.0,
            duty_cycle=0.06,
            pulse_duration_s=0.0005,
        )
        module = dataclasses.replace(
            _sense_spec(0.2),
            name="module",
            pulsed_a=10.0,
            duty_cycle=0.01,
            pulse_duration_s=0.15,
        )
        case = _case("feed", ("MOV", 0.001), ("module", 0.2), overlap="bounded")
        rule = PathAmpacityRule(specs=[mov, module], cases=[case], manufacturer_id="jlcpcb")
        results = rule.check(pcb, rules)

        assert results.errors == []
        width_warnings = [w for w in results.warnings if "can exceed capacity" in w.message]
        assert len(width_warnings) == 1
        warning = width_warnings[0]
        assert "phase-independent RMS bound" in warning.message
        assert "7.467A to 7.851A" in warning.message
        assert "relative pulse phase unknown" in warning.message
        assert "traversal direction not established" not in warning.message
        assert warning.actual_value == pytest.approx(2.480, abs=1e-6)
        assert warning.required_value == pytest.approx(2.576460, abs=1e-5)

        case_records = [s for s in rule.screenings if s.get("case") == "feed"]
        assert len(case_records) == 2
        for record in case_records:
            assert record["case_traversal_known"] is True
            assert record["case_overload_certain"] is False
            assert record["case_current_basis"] == "rms-bound"

    def test_reversed_module_traversal_end_to_end(self) -> None:
        from kicad_tools.physics.ampacity import width_for_current

        # Reversed module traversal: RMS range 6.959829..7.370144 A (max at zero overlap).
        # Independent MOV is 7.348469 A -> 2.352 mm; upper bound 7.370144 A -> 2.362 mm.
        # A 2.356 mm nominal trace clears MOV independently and the lower bound, but fails the upper bound.
        pcb = _t_network_pcb(trunk_width=2.356, sense_width=2.356)
        mov = dataclasses.replace(
            _trunk_spec(0.001),
            name="MOV",
            pulsed_a=30.0,
            duty_cycle=0.06,
            pulse_duration_s=0.0005,
        )
        module = dataclasses.replace(
            _sense_spec(0.2),
            name="module",
            source=PathEndpoint("U3", "1"),
            sink=PathEndpoint("J1", "1"),
            pulsed_a=10.0,
            duty_cycle=0.01,
            pulse_duration_s=0.15,
        )
        case = _case("rev", ("MOV", 0.001), ("module", 0.2), overlap="bounded")
        rule = PathAmpacityRule(specs=[mov, module], cases=[case])
        results = rule.check(pcb, _design_rules_2oz())

        assert results.errors == []
        width_warnings = [w for w in results.warnings if "can exceed capacity" in w.message]
        assert len(width_warnings) == 1
        assert "6.96A to 7.37A" in width_warnings[0].message
        expected_req = width_for_current(7.370144, copper_weight_oz=2.0, layer="external")
        assert width_warnings[0].required_value == pytest.approx(expected_req, abs=1e-4)
        case_records = [s for s in rule.screenings if s.get("case") == "rev"]
        assert len(case_records) == 2
        for record in case_records:
            assert record["case_current_range_a"] == pytest.approx([6.959829, 7.370144], abs=1e-5)
            assert record["case_traversal_known"] is True
            assert record["case_overload_certain"] is False

    def test_unresolved_traversal_distinguished_from_timing_uncertainty(self) -> None:
        from kicad_tools.validate.rules.path_operating_cases import Cover, Member, evaluate_case
        from kicad_tools.validate.violations import DRCResults

        pcb = _t_network_pcb(trunk_width=2.5, sense_width=2.5)
        feed = pcb.segments[0]
        mov = dataclasses.replace(
            _trunk_spec(0.001),
            name="MOV",
            pulsed_a=30.0,
            duty_cycle=0.06,
            pulse_duration_s=0.0005,
        )
        module = dataclasses.replace(
            _sense_spec(0.2),
            name="module",
            pulsed_a=10.0,
            duty_cycle=0.01,
            pulse_duration_s=0.15,
        )
        covers_by_path = {
            "MOV": [Cover("track", ("track", id(feed)), 0.0, 40.0, 0, feed, mov)],
            "module": [Cover("track", ("track", id(feed)), 0.0, 40.0, 0, feed, module)],
        }
        (elem,) = evaluate_case(
            [Member(mov, 0.001), Member(module, 0.2)],
            covers_by_path,
            {("track", id(feed)): [(0.0, 40.0, mov.thermal_design_current().current_a)]},
            "bounded",
        )
        # Across both traversal orientations, range spans 6.959829..7.851113 A.
        assert elem.direction_known is False
        assert elem.phase_bounded is True
        assert elem.lo.current_a == pytest.approx(6.959829, abs=1e-5)
        assert elem.hi.current_a == pytest.approx(7.851113, abs=1e-5)

        rule = PathAmpacityRule(specs=[mov, module])
        results = DRCResults(rules_checked=1)
        rule._judge_case_element(
            _case("unknown-dir", ("MOV", 0.001), ("module", 0.2), overlap="bounded"),
            elem,
            {"MOV": 0.001, "module": 0.2},
            _design_rules_2oz(),
            [],
            results,
            set(),
            {},
        )
        assert results.errors == []
        width_warnings = [w for w in results.warnings if "can exceed capacity" in w.message]
        assert len(width_warnings) == 1
        assert "phase-independent RMS bound" in width_warnings[0].message
        assert "traversal direction not established" in width_warnings[0].message
        assert "relative pulse phase unknown" in width_warnings[0].message
        case_records = [s for s in rule.screenings if s.get("case") == "unknown-dir"]
        assert len(case_records) == 2
        assert all(r["case_traversal_known"] is False for r in case_records)

    def test_optional_conductor_preserves_conservative_adding_direction(self) -> None:
        from kicad_tools.validate.rules.path_operating_cases import Cover, Member, evaluate_case
        from kicad_tools.validate.violations import DRCResults

        pcb = _t_network_pcb(trunk_width=2.39, sense_width=2.39)
        feed = pcb.segments[0]
        mov = dataclasses.replace(
            _trunk_spec(0.001),
            name="MOV",
            pulsed_a=30.0,
            duty_cycle=0.06,
            pulse_duration_s=0.0005,
        )
        module = dataclasses.replace(
            _sense_spec(0.2),
            name="module",
            pulsed_a=10.0,
            duty_cycle=0.01,
            pulse_duration_s=0.15,
        )
        # Optional cover with opposite sign must NOT credit cancellation.
        covers_by_path = {
            "MOV": [Cover("track", ("track", id(feed)), 0.0, 40.0, 1, feed, mov)],
            "module": [
                Cover("track", ("track", id(feed)), 0.0, 40.0, -1, feed, module, optional=True)
            ],
        }
        (elem,) = evaluate_case(
            [Member(mov, 0.001), Member(module, -0.2)],
            covers_by_path,
            {("track", id(feed)): [(0.0, 40.0, mov.thermal_design_current().current_a)]},
            "bounded",
        )
        assert elem.direction_known is True
        assert elem.phase_bounded is True
        assert elem.lo.current_a == pytest.approx(7.467273, abs=1e-5)
        assert elem.hi.current_a == pytest.approx(7.851113, abs=1e-5)

        # 2.39 mm fails even at 7.467273 A (needs 2.404 mm) -> definite error, no traversal caveat.
        rule = PathAmpacityRule(specs=[mov, module])
        results = DRCResults(rules_checked=1)
        rule._judge_case_element(
            _case("opt", ("MOV", 0.001), ("module", -0.2), overlap="bounded"),
            elem,
            {"MOV": 0.001, "module": -0.2},
            _design_rules_2oz(),
            [],
            results,
            set(),
            {},
        )
        (error,) = results.errors
        assert "phase-independent RMS bound" in error.message
        assert "traversal direction not established" not in error.message

    def test_bounded_fusing_retains_independent_and_lone_pulse_checks(self) -> None:
        # 1) Lone pulsed member + steady contributor in bounded mode still checks shared fusing.
        pcb = _t_network_pcb(trunk_width=1.8, sense_width=1.8)
        specs = [
            _trunk_spec(1.5),
            dataclasses.replace(
                _sense_spec(0.1), pulsed_a=25.0, duty_cycle=0.001, pulse_duration_s=2.0
            ),
        ]
        result = _case_check(
            pcb,
            [_case("lone", ("TRUNK", 1.5), ("SENSE", 0.1), overlap="bounded")],
            specs=specs,
        )
        # 1.8 mm 2 oz fusing limit at 2s is ~25.72 A; 25 A alone passes, 26.5 A combined fuses.
        (error,) = result.errors
        assert error.actual_value == pytest.approx(26.5)
        assert not result.warnings

        # 2) Two pulsed members in bounded mode: independent fusing failure still fires,
        #    while shared fusing stays indeterminate (warning, no second combined-fusing error).
        specs_two = [
            dataclasses.replace(
                _trunk_spec(0.1), pulsed_a=30.0, duty_cycle=0.01, pulse_duration_s=2.0
            ),
            dataclasses.replace(
                _sense_spec(0.1), pulsed_a=10.0, duty_cycle=0.02, pulse_duration_s=0.15
            ),
        ]
        result_two = _case_check(
            pcb,
            [_case("pair", ("TRUNK", 0.1), ("SENSE", 0.1), overlap="bounded")],
            specs=specs_two,
        )
        # Independent fusing errors on TRUNK's two segments; no combined-fusing error.
        assert all(e.items[0] == "TRUNK" for e in result_two.errors)
        assert len(result_two.errors) >= 2
        assert any(
            "shared pulse fusing was not checked" in w.message
            and "relative pulse edges" in w.message
            for w in result_two.warnings
        )

    def test_bounded_three_pulsed_members_warns_through_rule(self) -> None:
        pcb = PCB.create(width=200, height=120, center=False)
        for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70), ("U4", 60, 30)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net="NET1")
        for start, end in (
            (("J1", "1"), (60, 50)),
            ((60, 50), ("J2", "1")),
            ((60, 50), ("U3", "1")),
            ((60, 50), ("U4", "1")),
        ):
            pcb.add_trace(start, end, width=2.0, layer="F.Cu", net="NET1")
        specs = [
            CurrentPathSpec(
                name="P1",
                net_name="NET1",
                source=PathEndpoint("J1", "1"),
                sink=PathEndpoint("J2", "1"),
                continuous_a=0.1,
                pulsed_a=5.0,
                duty_cycle=0.1,
                pulse_duration_s=0.001,
            ),
            CurrentPathSpec(
                name="P2",
                net_name="NET1",
                source=PathEndpoint("J1", "1"),
                sink=PathEndpoint("U3", "1"),
                continuous_a=0.1,
                pulsed_a=5.0,
                duty_cycle=0.2,
                pulse_duration_s=0.002,
            ),
            CurrentPathSpec(
                name="P3",
                net_name="NET1",
                source=PathEndpoint("J1", "1"),
                sink=PathEndpoint("U4", "1"),
                continuous_a=0.1,
                pulsed_a=5.0,
                duty_cycle=0.3,
                pulse_duration_s=0.003,
            ),
        ]
        results = _case_check(
            pcb,
            [_case("tri", ("P1", 0.1), ("P2", 0.1), ("P3", 0.1), overlap="bounded")],
            specs=specs,
        )
        (warning,) = _undetermined(results)
        assert "two pulsed" in warning.message
        assert "3" in warning.message
