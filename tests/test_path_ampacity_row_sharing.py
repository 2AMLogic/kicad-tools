"""Per-barrel current sharing along a straight via row (Issue #10958).

Two layers of tests:

* the resistive ladder in ``kicad_tools.physics.ampacity`` -- a pure circuit
  solve on mm geometry with no PCB involved, reproducing the comparative
  figures of the issue's report (a 13.47 A row of three 1.7 mm holes whose
  aggregate rating passes while its hottest barrel does not) and exercising
  mirrored feeds, centre versus end entry, unequal drills and an open wire
  contact;
* ``PathAmpacityRule`` on synthetic boards -- the row finding itself, its
  severity rule, the reinforced-rail cases (a documented continuous bond is a
  parallel rail; an unknown joint distribution is not guessed at) and the
  fallbacks that leave the aggregate check alone and say so.
"""

from __future__ import annotations

import dataclasses
import math
from pathlib import Path

import pytest

from kicad_tools.physics.ampacity import (
    VIA_PLATING_THICKNESS_MM,
    RailSpan,
    via_barrel_current_capacity,
    via_barrel_resistance_ohm,
    via_barrel_temperature_rise,
    via_row_current_sharing,
)
from kicad_tools.physics.constants import copper_thickness_from_oz
from kicad_tools.physics.wire_gauge import anchor_drill_for_awg
from kicad_tools.router.current_paths import resolve_current_path
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from kicad_tools.validate.rules.reinforcement_incomplete import (
    ReinforcementIncompleteRule,
    WiredLeg,
    _Anchor,
)
from tests.test_path_ampacity_check import (
    _add_pad_footprint,
    _design_rules_2oz,
    _tie_bar_pcb,
    _trunk_spec,
)

# --------------------------------------------------------------------------
# Ladder
# --------------------------------------------------------------------------

PITCH = 2.7
CURRENT = 13.47
#: 16 AWG bare copper, mm**2.
WIRE_16AWG = 1.31


def _row(
    *,
    drills=(1.7, 1.7, 1.7),
    entry: int = 2,
    exit: int | None = None,
    current_a: float = CURRENT,
    collector: float = 8.0,
    back: float = 2.4,
    back_wire_area: float = WIRE_16AWG,
    bare=(),
    barrel_length_mm: float = 1.6,
    plating_mm: float = VIA_PLATING_THICKNESS_MM,
    oz: float = 2.0,
):
    """The report's row: three holes at 2.7 mm pitch between a 2.4 mm back
    trace carrying a 16 AWG wire (rail A, the entry) and a front collector
    (rail B, the exit).

    ``entry`` / ``exit`` are barrel indices; the exit defaults to the entry
    (the current comes in and leaves at the same end of the row). ``bare``
    lists inter-barrel gaps (``0`` is between barrels 0 and 1) over which
    the wire is not bonded, so the back rail is bare copper there.
    """
    thickness = copper_thickness_from_oz(oz)
    count = len(drills)
    exit = entry if exit is None else exit
    barrel_stations = [i * PITCH for i in range(count)]
    points = sorted(set(barrel_stations) | {barrel_stations[entry], barrel_stations[exit]})
    index = {station: i for i, station in enumerate(points)}
    rail_a: list[RailSpan] = []
    rail_b: list[RailSpan] = []
    for lo, hi in zip(points, points[1:], strict=False):
        gap = next(
            (
                i
                for i in range(count - 1)
                if barrel_stations[i] == lo and barrel_stations[i + 1] == hi
            ),
            None,
        )
        wired = back_wire_area if gap not in bare else 0.0
        rail_a.append(RailSpan(hi - lo, back, thickness, wired))
        rail_b.append(RailSpan(hi - lo, collector, thickness, 0.0))
    return via_row_current_sharing(
        barrels=[
            (index[station], drill) for station, drill in zip(barrel_stations, drills, strict=True)
        ],
        rail_a=rail_a,
        rail_b=rail_b,
        entry=index[barrel_stations[entry]],
        exit=index[barrel_stations[exit]],
        current_a=current_a,
        barrel_length_mm=barrel_length_mm,
        plating_mm=plating_mm,
    )


def _currents(sharing) -> list[float]:
    return [barrel.current_a for barrel in sharing.barrels]


def test_current_is_conserved_and_every_barrel_is_reported():
    sharing = _row()
    assert [round(b.station_mm, 6) for b in sharing.barrels] == [0.0, PITCH, 2 * PITCH]
    assert sum(_currents(sharing)) == pytest.approx(CURRENT)
    assert all(barrel.current_a > 0 for barrel in sharing.barrels)
    assert sum(barrel.share for barrel in sharing.barrels) == pytest.approx(1.0)


def test_ideal_rails_share_equally():
    sharing = _row(collector=1000.0, back_wire_area=100.0)
    for barrel in sharing.barrels:
        assert barrel.current_a == pytest.approx(CURRENT / 3, rel=1e-2)


def test_end_entry_overloads_the_entry_barrel():
    """The aggregate rating passes; the barrel at the fed end does not."""
    sharing = _row(plating_mm=0.025)
    hottest = sharing.hottest
    assert sharing.hottest_index == 2
    assert 3 * via_barrel_current_capacity(1.7, plating_mm=0.025) > CURRENT
    assert hottest.current_a > 0.5 * CURRENT > hottest.capacity_a
    assert hottest.rise_c > 10.0
    assert _currents(sharing) == sorted(_currents(sharing))


def test_reported_figures_are_reproduced():
    """The report's comparative model results (not measurements): 7.17 A and
    +13.05 C at 25 um plating, +17.96 C at a 1.62 mm finished hole and 20 um,
    and +15.55 C again with a wider collector."""
    nominal = _row(plating_mm=0.025).hottest
    assert nominal.current_a == pytest.approx(7.17, abs=0.2)
    assert nominal.rise_c == pytest.approx(13.05, abs=0.5)
    finished = _row(drills=(1.62, 1.62, 1.62)).hottest
    assert finished.rise_c == pytest.approx(17.96, abs=0.5)
    wider = _row(drills=(1.62, 1.62, 1.62), collector=12.0).hottest
    assert wider.rise_c == pytest.approx(15.55, abs=0.5)


def test_reported_opposite_ends_figures_are_reproduced():
    """The comparative check's aside (not measurements): its 1.62 mm / 20 um
    case with the ports at opposite ends of the row, the current entering the
    collector at the first barrel and leaving through a bare 2.4 mm back
    trace at the last. A wider collector carries more current to the far end,
    so the exit-side barrel at the back-trace port rises from 7.27 A to
    7.63 A while the barrel at the entry end falls from 3.11 A to 2.66 A."""
    thickness = copper_thickness_from_oz(2.0)

    def opposite_ends(collector: float):
        return via_row_current_sharing(
            barrels=[(0, 1.62), (1, 1.62), (2, 1.62)],
            rail_a=[RailSpan(PITCH, collector, thickness)] * 2,
            rail_b=[RailSpan(PITCH, 2.4, thickness)] * 2,
            entry=0,
            exit=2,
            current_a=CURRENT,
            barrel_length_mm=1.6,
        )

    narrower, wider = opposite_ends(8.0), opposite_ends(12.0)
    assert narrower.barrels[2].current_a == pytest.approx(7.27, abs=0.05)
    assert wider.barrels[2].current_a == pytest.approx(7.63, abs=0.05)
    assert wider.barrels[2].current_a > narrower.barrels[2].current_a
    assert narrower.barrels[0].current_a == pytest.approx(3.105, abs=0.05)
    assert wider.barrels[0].current_a == pytest.approx(2.660, abs=0.05)
    assert wider.barrels[0].current_a < narrower.barrels[0].current_a


def test_mirrored_feed_mirrors_the_sharing():
    forward = _row()
    mirrored = _row(entry=0)
    assert _currents(forward) == pytest.approx(_currents(mirrored)[::-1])
    assert mirrored.hottest_index == 0


def test_centre_entry_is_cooler_than_end_entry():
    assert _row(entry=1).hottest.current_a < _row(entry=2).hottest.current_a
    # A symmetric feed is itself symmetric about the centre barrel.
    sharing = _row(entry=1)
    assert sharing.barrels[0].current_a == pytest.approx(sharing.barrels[2].current_a)
    assert sharing.hottest_index == 1


def test_diagonal_feed_is_cooler_than_a_feed_at_one_end():
    assert _row(entry=0, exit=2).hottest.current_a < _row().hottest.current_a


def test_wider_collector_reduces_the_hottest_barrel():
    assert _row(collector=12.0).hottest.current_a < _row(collector=8.0).hottest.current_a


def test_unequal_drill_sizes_take_unequal_shares():
    """A wider barrel is a lower-resistance rung, so it takes more than its
    neighbours -- and its own limit scales with its drill, so it may still
    be the cooler one."""
    sharing = _row(drills=(1.0, 2.4, 1.0))
    assert sharing.barrels[1].current_a > sharing.barrels[0].current_a
    assert sharing.barrels[1].capacity_a > sharing.barrels[2].capacity_a
    # The wide barrel carries the most current, yet the narrow one at the
    # fed end runs hotter against its own limit -- that is the hottest barrel.
    assert sharing.hottest_index == 2
    assert sharing.hottest.rise_c > sharing.barrels[1].rise_c > sharing.barrels[0].rise_c


def test_bonded_wire_on_the_back_rail_evens_out_the_sharing():
    wired = _row()
    bare = _row(back_wire_area=0.0)
    assert wired.hottest.current_a < bare.hottest.current_a


def test_missing_wire_contact_redistributes_current():
    """A wire not bonded over one span leaves that span bare: the sharing
    moves, and the hottest barrel is hotter than with a continuous bond."""
    wired = _row()
    open_contact = _row(bare=(1,))
    assert _currents(open_contact) != pytest.approx(_currents(wired))
    assert open_contact.hottest.current_a > wired.hottest.current_a
    # The nearer the open contact to the fed end, the more it matters.
    assert open_contact.hottest.current_a > _row(bare=(0,)).hottest.current_a
    assert _row(bare=(0, 1)).hottest.current_a == pytest.approx(
        _row(back_wire_area=0.0).hottest.current_a
    )


def test_barrel_resistance_and_projected_rise():
    assert via_barrel_resistance_ohm(1.7, 1.6, 0.025) == pytest.approx(2.036e-4, rel=1e-3)
    assert via_barrel_resistance_ohm(1.7, 3.2, 0.025) == pytest.approx(
        2 * via_barrel_resistance_ohm(1.7, 1.6, 0.025)
    )
    assert via_barrel_resistance_ohm(0.0, 1.6) == math.inf
    assert via_barrel_resistance_ohm(1.7, 0.0) == math.inf
    assert via_barrel_temperature_rise(via_barrel_current_capacity(0.3), 0.3) == pytest.approx(
        10.0, rel=1e-6
    )
    assert via_barrel_temperature_rise(0.0, 0.3) == 0.0
    assert via_barrel_temperature_rise(1.0, 0.0) == math.inf


def test_single_barrel_carries_everything():
    (barrel,) = _row(drills=(1.7,), entry=0, current_a=5.0).barrels
    assert barrel.current_a == pytest.approx(5.0)
    assert barrel.share == pytest.approx(1.0)


def test_open_rail_leaves_its_barrel_idle():
    """No front copper beyond the middle barrel: the far barrel leads only
    to a dead end on the exit rail, so it idles while the others share."""
    sharing = via_row_current_sharing(
        barrels=[(0, 1.7), (1, 1.7), (2, 1.7)],
        rail_a=[RailSpan(PITCH, 2.4, 0.07, WIRE_16AWG)] * 2,
        rail_b=[RailSpan(PITCH, 8.0, 0.07), RailSpan(PITCH, 0.0, 0.07)],
        entry=0,
        exit=1,
        current_a=10.0,
        barrel_length_mm=1.6,
    )
    currents = _currents(sharing)
    assert currents[2] == 0.0
    assert sum(currents) == pytest.approx(10.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rail_b": []},
        {"barrels": [(3, 1.0)]},
        {"entry": 5},
        {"exit": -1},
        {"current_a": 0.0},
        {"current_a": math.nan},
        {"barrel_length_mm": 0.0},
        {"rail_a": [RailSpan(-1.0, 1.0, 0.07)]},
        {"rail_a": [RailSpan(2.0, 1.0, 0.07)]},
    ],
)
def test_rejects_incoherent_inputs(kwargs):
    base = {
        "barrels": [(0, 1.0), (1, 1.0)],
        "rail_a": [RailSpan(1.0, 1.0, 0.07)],
        "rail_b": [RailSpan(1.0, 1.0, 0.07)],
        "entry": 0,
        "exit": 1,
        "current_a": 1.0,
        "barrel_length_mm": 1.6,
    }
    with pytest.raises(ValueError):
        via_row_current_sharing(**{**base, **kwargs})


def test_entry_with_no_copper_is_rejected():
    with pytest.raises(ValueError, match="no copper"):
        via_row_current_sharing(
            barrels=[(0, 1.0)],
            rail_a=[RailSpan(1.0, 0.0, 0.07)],
            rail_b=[RailSpan(1.0, 1.0, 0.07)],
            entry=1,
            exit=1,
            current_a=1.0,
            barrel_length_mm=1.6,
        )


# --------------------------------------------------------------------------
# Rule-level
# --------------------------------------------------------------------------

ROW_PITCH = 2.2
FIRST = 100.0


def _row_pcb(
    *,
    current_a: float = CURRENT,
    drills=(1.7, 1.7, 1.7),
    pitch: float = ROW_PITCH,
    collector: float = 6.0,
    back: float = 5.6,
    mirror: bool = False,
    eligible: bool = True,
):
    """J1 -F.Cu collector-> [3-via row] -B.Cu back trace-> J2, fed at one end.

    The collector runs along the row axis from its feeder (which lands on
    the axis past the last barrel) to the first barrel; the back trace runs
    from the first barrel under the row and on to J2. The current enters
    F.Cu and leaves B.Cu at the same end of the row, so that end's barrel
    runs hottest. ``mirror`` reflects the board so the other end does.
    """
    pcb = PCB.create(width=200, height=120, center=False)
    last = FIRST + pitch * (len(drills) - 1)
    if mirror:
        _add_pad_footprint(pcb, ref="J1", x=60, y=60, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=50, y=50, net="NET1")
        pcb.add_trace((60, 60), (60, 50), width=collector, layer="F.Cu", net="NET1")
        pcb.add_trace((60, 50), (last, 50), width=collector, layer="F.Cu", net="NET1")
        pcb.add_trace((last, 50), (50, 50), width=back, layer="B.Cu", net="NET1")
    else:
        _add_pad_footprint(pcb, ref="J1", x=140, y=60, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=150, y=50, net="NET1")
        pcb.add_trace((140, 60), (140, 50), width=collector, layer="F.Cu", net="NET1")
        pcb.add_trace((140, 50), (FIRST, 50), width=collector, layer="F.Cu", net="NET1")
        pcb.add_trace((FIRST, 50), (150, 50), width=back, layer="B.Cu", net="NET1")
    for n, drill in enumerate(drills):
        pcb.add_via(FIRST + pitch * n, 50, size=drill + 0.3, drill=drill, net="NET1")
    spec = dataclasses.replace(
        _trunk_spec(current_a), reinforcement_eligible=eligible, continuous_a=current_a
    )
    return pcb, spec


def _sharing_findings(results, spec_name="TRUNK"):
    """The independent per-path row findings (operating-case ones aside)."""
    return [
        v
        for v in results.violations
        if spec_name in v.items
        and "hottest barrel" in v.message
        and not v.message.startswith("Operating case")
    ]


def _case_findings(results):
    return [v for v in results.violations if v.message.startswith("Operating case")]


def _notes(results, *fragments, spec_name="TRUNK"):
    return [
        v
        for v in results.violations
        if spec_name in v.items and all(f in v.message for f in fragments)
    ]


def _check(pcb, spec, **kwargs):
    rule = PathAmpacityRule(specs=[spec], **kwargs)
    return rule, rule.check(pcb, _design_rules_2oz())


def _back_wire(pcb, spec, *, anchor_arc, gauge=16):
    """A 16 AWG leg along the back trace (x=100..150 on B.Cu)."""
    return WiredLeg(
        net=spec.net_name,
        layer="B.Cu",
        points=((FIRST, 50.0), (150.0, 50.0)),
        width=5.6,
        gauge=gauge,
        anchor_arc=anchor_arc,
    )


#: The anchor drill of a 16 AWG wire: a row barrel of this drill is an
#: anchor hole ``ReinforcementIncompleteRule`` accepts as a wire's end.
ANCHOR_DRILL_16AWG = anchor_drill_for_awg(16)

#: The clause every failing layer-change message carries once a verified
#: wire ends on one of its vias (Issue #10955).
WIRE_ENDPOINT_CLAUSE = (
    ". This transfer includes a reinforcement-wire endpoint (16 AWG). "
    "The reported capacity covers the plated barrels only. "
    "Qualify through-wire and solder-joint current capacity separately."
)


def _wired_row_pcb():
    """``_row_pcb`` with 16 AWG anchor-drill barrels and a wire ending on one.

    The back trace's wire is hand-terminated rather than placed: its sidecar
    record names the first barrel as its start anchor, a mask-open anchor via
    beside the trace (off the row axis, so the ladder still sees the row) is
    its other anchor, and a B.Mask strip opens the leg between them. Returns
    the board, the spec and the legs ``ReinforcementIncompleteRule`` judged
    fully wired -- the first barrel is the first leg's anchor via.
    """
    pcb, spec = _row_pcb(drills=(ANCHOR_DRILL_16AWG,) * 3)
    pcb.add_via(145.0, 52.0, size=ANCHOR_DRILL_16AWG + 0.3, drill=ANCHOR_DRILL_16AWG, net="NET1")
    for via in pcb.vias:
        via.tenting_front = via.tenting_back = "no"
    pcb.add_graphic_line((FIRST, 50.0), (150.0, 50.0), "B.Mask")
    records = [
        {
            "net": "NET1",
            "layer": "B.Cu",
            "kind": "run",
            "path": spec.name,
            "paths": [spec.name],
            "leg_start": {"x": FIRST, "y": 50.0},
            "leg_end": {"x": 150.0, "y": 50.0},
            "anchors": [{"x": FIRST, "y": 50.0}, {"x": 145.0, "y": 52.0}],
            "wire_gauge_awg": 16,
            "max_end_shift_mm": 12,
            "status": "full",
            "reason": "",
        }
    ]
    legs = ReinforcementIncompleteRule(specs=[spec], wires=records).fully_wired_legs(
        pcb, _design_rules_2oz()
    )
    return pcb, spec, legs


class TestRowSharingFinding:
    def test_row_passing_the_aggregate_but_overloading_one_barrel_is_an_error(self):
        pcb, spec = _row_pcb()
        rule, results = _check(pcb, spec)
        assert not [v for v in results.violations if "combined capacity" in v.message]
        (finding,) = _sharing_findings(results)
        assert finding.severity == "error"
        assert finding.layer == "F.Cu"
        assert finding.location == pytest.approx((FIRST + 2 * ROW_PITCH, 50.0))
        assert finding.required_value == pytest.approx(via_barrel_current_capacity(1.7))
        assert finding.actual_value > finding.required_value
        assert finding.items == (spec.name, spec.net_name)
        message = finding.message
        assert "layer change F.Cu -> B.Cu through 3 via(s)" in message
        assert "meets the aggregate barrel rating" in message
        assert "assumes the barrels share the current equally" in message
        assert "hottest barrel" in message and "is estimated to carry" in message
        assert "above its own" in message and "projected rise" in message
        # the assumed geometry is spelled out by station along the row;
        # positions themselves stay off the prose (Issue #8928) and ride
        # on ``location`` and the screening record instead
        assert "the hottest barrel (1.700mm drill, 4.4mm along the row)" in message
        assert "entry F.Cu at station 40mm, exit B.Cu at station 50mm" in message
        assert "0mm being the first of 3 barrels spanning 4.4mm" in message
        assert "(" not in message.split("Resistive ladder assumed:")[1].split(";")[0]
        assert "F.Cu rail 6.000mm wide from 0mm to 40mm" in message
        assert "B.Cu rail 5.600mm wide from 0mm to 50mm" in message
        assert "2oz copper, 1.6mm barrels, 20um plating" in message
        # and nothing else was found on the board
        assert list(results.violations) == [finding]

    def test_screening_record_carries_the_estimate(self):
        pcb, spec = _row_pcb()
        rule, _ = _check(pcb, spec)
        (record,) = rule.screenings[0]["via_rows"]
        assert record["status"] == "hottest_barrel_over_limit"
        assert record["via_count"] == 3 and record["aggregate_capacity_a"] > CURRENT
        assert record["barrel_length_mm"] == pytest.approx(1.6)
        assert record["plating_mm"] == VIA_PLATING_THICKNESS_MM
        assert record["entry"] == {
            "layer": "F.Cu",
            "station_mm": 40.0,
            "location": [140.0, 50.0],
        }
        assert record["exit"]["layer"] == "B.Cu" and record["exit"]["station_mm"] == 50.0
        assert [b["station_mm"] for b in record["barrels"]] == pytest.approx([0.0, 2.2, 4.4])
        assert [b["current_a"] for b in record["barrels"]] == sorted(
            b["current_a"] for b in record["barrels"]
        )
        assert sum(b["current_a"] for b in record["barrels"]) == pytest.approx(CURRENT)
        assert record["hottest_barrel_location"] == [104.4, 50.0]
        assert record["hottest_barrel_a"] == record["barrels"][-1]["current_a"]
        rails = {rail["layer"]: rail for rail in record["rails"]}
        assert rails["F.Cu"]["copper_weight_oz"] == 2.0
        assert rails["B.Cu"]["spans"] == [
            {"from_mm": 0.0, "to_mm": 2.2, "width_mm": 5.6, "extra_area_mm2": 0.0},
            {"from_mm": 2.2, "to_mm": 4.4, "width_mm": 5.6, "extra_area_mm2": 0.0},
            {"from_mm": 4.4, "to_mm": 40.0, "width_mm": 5.6, "extra_area_mm2": 0.0},
            {"from_mm": 40.0, "to_mm": 50.0, "width_mm": 5.6, "extra_area_mm2": 0.0},
        ]
        assert rails["F.Cu"]["spans"][-1] == {
            "from_mm": 40.0,
            "to_mm": 50.0,
            "width_mm": 0.0,
            "extra_area_mm2": 0.0,
        }
        assert record["wire_bonds"] == []

    def test_warning_when_not_reinforcement_eligible(self):
        pcb, spec = _row_pcb(eligible=False)
        _, results = _check(pcb, spec)
        (finding,) = _sharing_findings(results)
        assert finding.severity == "warning"
        assert results.errors == []

    def test_mirrored_feed_flags_the_other_end_with_the_same_current(self):
        (_, forward), (_, mirrored) = _check(*_row_pcb()), _check(*_row_pcb(mirror=True))
        assert _sharing_findings(forward)[0].actual_value == pytest.approx(
            _sharing_findings(mirrored)[0].actual_value
        )
        assert _sharing_findings(forward)[0].location == pytest.approx((104.4, 50.0))
        assert _sharing_findings(mirrored)[0].location == pytest.approx((100.0, 50.0))

    def test_a_row_within_every_barrels_limit_is_silent(self):
        pcb, spec = _row_pcb(current_a=6.0)
        rule, results = _check(pcb, spec)
        assert results.violations == []
        (record,) = rule.screenings[0]["via_rows"]
        assert record["status"] == "pass"
        assert record["hottest_barrel_a"] < record["hottest_barrel_limit_a"]

    def test_aggregate_failure_is_not_doubled_with_a_sharing_finding(self):
        pcb, spec = _row_pcb(current_a=40.0)
        _, results = _check(pcb, spec)
        aggregate = [v for v in results.violations if "combined capacity" in v.message]
        assert len(aggregate) == 1 and aggregate[0].severity == "error"
        assert _sharing_findings(results) == []
        assert not _notes(results, "not estimated")

    def test_unequal_drills_are_judged_against_their_own_limits(self):
        """A narrow barrel at the fed end is judged against the narrow
        barrel's limit, not the row's widest drill."""
        pcb, spec = _row_pcb(drills=(0.6, 1.7, 0.6), current_a=10.0)
        rule, results = _check(pcb, spec)
        record = rule.screenings[0]["via_rows"][0]
        limits = [b["capacity_a"] for b in record["barrels"]]
        assert limits[0] == limits[2] < limits[1]
        (finding,) = _sharing_findings(results)
        assert finding.required_value == pytest.approx(limits[2])
        assert finding.location == pytest.approx((FIRST + 2 * ROW_PITCH, 50.0))
        assert "0.600mm drill" in finding.message

    def test_single_via_change_has_no_row_and_no_note(self):
        pcb, spec = _row_pcb(drills=(1.7,), current_a=5.0)
        path = resolve_current_path(pcb, spec, design_rules=_design_rules_2oz())
        assert path.ok, path.reason
        (change,) = path.series_layer_changes
        assert change.row is None and change.row_unavailable_reason == ""
        rule, results = _check(pcb, spec)
        assert results.violations == []
        assert rule.screenings[0]["via_rows"] == []

    def test_row_geometry_is_recorded_on_the_change(self):
        pcb, spec = _row_pcb()
        path = resolve_current_path(pcb, spec, design_rules=_design_rules_2oz())
        assert path.ok, path.reason
        (change,) = path.series_layer_changes
        assert change.count == 3 and change.row_unavailable_reason == ""
        row = change.row
        assert row is not None
        assert row.origin == (FIRST, 50.0) and row.direction == (1.0, 0.0)
        assert row.barrels == (
            (0.0, 1.7),
            (pytest.approx(ROW_PITCH), 1.7),
            (pytest.approx(2 * ROW_PITCH), 1.7),
        )
        assert row.barrel_length_mm == pytest.approx(1.6)
        assert row.at(50.0) == pytest.approx((150.0, 50.0))
        assert row.station((140.0, 50.0)) == pytest.approx(40.0)
        assert row.offset((140.0, 50.05)) == pytest.approx(0.05)
        assert row.on_axis((140.0, 50.0), (150.0, 50.0))
        assert not row.on_axis((140.0, 60.0))
        front, back = row.rails
        assert (front.layer, front.port_mm) == ("F.Cu", 40.0)
        assert (back.layer, back.port_mm) == ("B.Cu", 50.0)
        assert front.spans == ((0.0, 40.0, 6.0),)
        assert back.spans == ((0.0, 50.0, 5.6),)

    def test_width_and_fusing_checks_are_unchanged_and_independent(self):
        """A pulsed declaration keeps its fusing check and its width check;
        the sharing finding neither replaces nor depends on either."""
        pcb, spec = _row_pcb(collector=6.5, back=6.5)
        spec = dataclasses.replace(spec, pulsed_a=20.0, duty_cycle=0.1, pulse_duration_s=0.002)
        _, results = _check(pcb, spec)
        assert not [v for v in results.violations if "would fuse" in v.message]
        assert not [v for v in results.violations if "too narrow" in v.message]
        assert not [v for v in results.violations if "NOT checked" in v.message]
        # The ladder runs at the thermal design current like the width check.
        (finding,) = _sharing_findings(results)
        assert "for 14.26A RMS" in finding.message
        # A narrower back trace is still an under-width error of its own,
        # and the sharing finding stands beside it.
        pcb, spec = _row_pcb(collector=6.5, back=1.0)
        _, results = _check(pcb, spec)
        assert len([v for v in results.violations if "B.Cu too narrow" in v.message]) == 1
        assert len(_sharing_findings(results)) == 1
        # A wire leg credited to the width check is a parallel rail here too.
        pcb, spec = _row_pcb(collector=6.5, back=2.4)
        _, results = _check(pcb, spec, wired_legs=[_back_wire(pcb, spec, anchor_arc=(0.0, 50.0))])
        assert not [v for v in results.violations if "too narrow" in v.message]
        assert len(_sharing_findings(results)) == 1

    def test_operating_case_judges_the_barrels_at_the_combined_current(self):
        """Two paths cross the same row; each alone stays within every
        barrel's limit, together they do not (Issue #10361 + #10958)."""
        from kicad_tools.router.current_paths import CaseContribution, OperatingCase

        pcb, spec = _row_pcb(current_a=6.0)
        twin = dataclasses.replace(spec, name="TWIN")
        case = OperatingCase(
            name="both",
            contributions=(
                CaseContribution("TRUNK", 6.0),
                CaseContribution("TWIN", 6.0),
            ),
        )
        rule = PathAmpacityRule(specs=[spec, twin], cases=[case])
        results = rule.check(pcb, _design_rules_2oz())
        assert _sharing_findings(results) == []
        assert not [v for v in results.violations if "combined capacity" in v.message]
        (error,) = _case_findings(results)
        assert error.severity == "error"
        assert "meets the aggregate barrel rating" in error.message
        assert "hottest barrel" in error.message and "for combined 12A" in error.message
        assert error.location == pytest.approx((FIRST + 2 * ROW_PITCH, 50.0))
        assert (
            error.actual_value
            > error.required_value
            == pytest.approx(via_barrel_current_capacity(1.7))
        )
        assert set(error.items) == {"both", "TRUNK", "TWIN", "NET1"}
        # Opposed contributions cancel on the barrels as on any other copper.
        case = OperatingCase(
            name="opposed",
            contributions=(CaseContribution("TRUNK", 6.0), CaseContribution("TWIN", -6.0)),
        )
        rule = PathAmpacityRule(specs=[spec, twin], cases=[case])
        results = rule.check(pcb, _design_rules_2oz())
        assert _case_findings(results) == []

    def test_a_wire_ending_on_a_barrel_is_named_in_the_sharing_failure(self):
        """Issue #11043: a wire ``ReinforcementIncompleteRule`` verified ends on
        a barrel of the row, so the static sharing failure names its endpoint
        and disclaims the wire's capacity, as its operating-case twin does."""
        pcb, spec, legs = _wired_row_pcb()
        (leg,) = legs
        barrel, _ = leg.anchors
        assert barrel.via is not None and barrel.via.position == (FIRST, 50.0)
        # The row still passes the aggregate and overloads one barrel, with
        # the wire credited to the back rail as a parallel conductor.
        rule, results = _check(pcb, spec, wired_legs=legs)
        (finding,) = _sharing_findings(results)
        assert list(results.violations) == [finding]
        assert finding.severity == "error" and finding.layer == "F.Cu"
        assert finding.actual_value > finding.required_value
        record = rule.screenings[0]["via_rows"][0]
        assert record["status"] == "hottest_barrel_over_limit"
        assert record["wire_bonds"] == [
            {"layer": "B.Cu", "from_mm": 0.0, "to_mm": 45.0, "gauge_awg": 16}
        ]
        message = finding.message
        assert "meets the aggregate barrel rating" in message
        assert "the hottest barrel" in message and "above its own" in message
        assert "+ 16 AWG wire bonded from 0mm to 45mm" in message
        assert message.endswith(WIRE_ENDPOINT_CLAUSE)
        assert message.count("reinforcement-wire endpoint") == 1

    @pytest.mark.parametrize("case", ["matched", "other_net", "other_layer", "nearby", "pad"])
    def test_the_clause_names_only_a_wire_anchored_on_a_barrel_of_the_row(self, case):
        """The clause follows the anchor via, not the wire: a wire of another
        net or layer, a merely nearby hole, or a through-hole pad leaves the
        message byte-identical to a run with no ``wired_legs`` at all."""
        pcb, spec = _row_pcb(drills=(ANCHOR_DRILL_16AWG,) * 3)
        via = pcb.vias[2]
        if case == "nearby":
            # Physically nearby but not one of the barrels of the change.
            via = dataclasses.replace(via, position=(FIRST + 2 * ROW_PITCH + 0.1, 50.0))
        # The leg leaves the row perpendicularly, so it bonds to no rail and
        # the ladder solve is the baseline's: only the clause can differ.
        leg = WiredLeg(
            net="OTHER" if case == "other_net" else spec.net_name,
            layer="In1.Cu" if case == "other_layer" else "B.Cu",
            points=((FIRST + 2 * ROW_PITCH, 50.0), (FIRST + 2 * ROW_PITCH, 40.0)),
            width=5.6,
            gauge=16,
            anchors=(_Anchor(via.position, 0.0, None if case == "pad" else via, via.size / 2),),
        )
        (plain,) = _sharing_findings(PathAmpacityRule(specs=[spec]).check(pcb, _design_rules_2oz()))
        assert "reinforcement-wire endpoint" not in plain.message
        assert plain.message.endswith("plating (barrel model: IPC-2221 external)")
        rule, results = _check(pcb, spec, wired_legs=[leg])
        (finding,) = _sharing_findings(results)
        assert list(results.violations) == [finding]
        assert rule.screenings[0]["via_rows"][0]["wire_bonds"] == []
        assert finding.severity == plain.severity
        assert finding.location == plain.location
        assert finding.actual_value == plain.actual_value
        assert finding.required_value == plain.required_value
        if case == "matched":
            assert finding.message == plain.message + WIRE_ENDPOINT_CLAUSE
        else:
            assert finding.message == plain.message

    def test_a_single_barrel_change_never_reaches_the_sharing_clause(self):
        """One barrel has no row to share along: the wire on it is the
        aggregate finding's business (#10955), never a sharing finding's."""
        pcb, spec = _row_pcb(drills=(ANCHOR_DRILL_16AWG,), current_a=4.0)
        (via,) = pcb.vias
        leg = WiredLeg(
            net=spec.net_name,
            layer="B.Cu",
            points=((FIRST, 50.0), (150.0, 50.0)),
            width=5.6,
            gauge=16,
            anchor_arc=(0.0, 50.0),
            anchors=(_Anchor(via.position, 0.0, via, via.size / 2),),
        )
        rule, results = _check(pcb, spec, wired_legs=[leg])
        assert results.violations == []
        assert rule.screenings[0]["via_rows"] == []


# --------------------------------------------------------------------------
# Reinforced rails
# --------------------------------------------------------------------------


class TestReinforcedRail:
    def test_documented_continuous_bond_is_a_parallel_rail(self):
        """A 16 AWG wire soldered along the back trace over the whole row
        lowers the back rail's resistance, so the hottest barrel cools."""
        pcb, spec = _row_pcb()
        _, bare = _check(pcb, spec)
        _, wired = _check(pcb, spec, wired_legs=[_back_wire(pcb, spec, anchor_arc=(0.0, 50.0))])
        assert _sharing_findings(wired)[0].actual_value < _sharing_findings(bare)[0].actual_value
        assert "+ 16 AWG wire bonded from 0mm to 50mm" in _sharing_findings(wired)[0].message
        assert "AWG" not in _sharing_findings(bare)[0].message

    def test_missing_wire_contact_leaves_that_span_bare(self):
        """A wire bonded only up to its first anchor (x=102.2) reinforces the
        first span alone; the spans beyond stay bare copper, so the sharing
        sits between a continuous bond and no wire at all."""
        pcb, spec = _row_pcb()
        _, bare = _check(pcb, spec)
        _, wired = _check(pcb, spec, wired_legs=[_back_wire(pcb, spec, anchor_arc=(0.0, 50.0))])
        _, partial = _check(
            pcb, spec, wired_legs=[_back_wire(pcb, spec, anchor_arc=(0.0, ROW_PITCH))]
        )
        partial_a = _sharing_findings(partial)[0].actual_value
        assert _sharing_findings(wired)[0].actual_value < partial_a
        assert partial_a < _sharing_findings(bare)[0].actual_value
        assert "+ 16 AWG wire bonded from 0mm to 2.2mm" in _sharing_findings(partial)[0].message

    def test_unknown_joint_distribution_is_not_guessed(self):
        """A wire over the row whose bonded stretch is not documented: no
        per-barrel verdict either way, and the limitation is stated."""
        pcb, spec = _row_pcb()
        _, results = _check(pcb, spec, wired_legs=[_back_wire(pcb, spec, anchor_arc=None)])
        assert _sharing_findings(results) == []
        (note,) = _notes(results, "not supported by the inputs", "joints with the rail are unknown")
        assert note.severity == "warning"
        assert note.layer == "F.Cu" and note.items == (spec.name, spec.net_name)
        assert results.errors == []

    def test_a_wire_on_an_unrelated_layer_or_net_is_ignored(self):
        pcb, spec = _row_pcb()
        _, plain = _check(pcb, spec)
        stranger = dataclasses.replace(
            _back_wire(pcb, spec, anchor_arc=None), layer="F.Cu", net="OTHER"
        )
        _, results = _check(pcb, spec, wired_legs=[stranger])
        assert not _notes(results, "not supported")
        assert _sharing_findings(results)[0].actual_value == pytest.approx(
            _sharing_findings(plain)[0].actual_value
        )


# --------------------------------------------------------------------------
# Fallbacks
# --------------------------------------------------------------------------


class TestFallbacks:
    def test_non_collinear_row_falls_back_to_the_aggregate_check(self):
        """The reporter's shape: one centreline via with hand-placed ties
        scattered through the bar. The aggregate verdict stands, and the
        note says no per-barrel estimate was made."""
        pcb = _tie_bar_pcb(ties=7)
        rule, results = _check(pcb, _trunk_spec(3.0))
        assert not [v for v in results.violations if "combined capacity" in v.message]
        assert _sharing_findings(results) == []
        (note,) = _notes(results, "sharing not estimated")
        assert note.severity == "info"
        assert "through 8 via(s)" in note.message
        assert "not in a straight line" in note.message
        assert "The aggregate rating is not a per-barrel check" in note.message
        (record,) = rule.screenings[0]["via_rows"]
        assert record["status"] == "not_estimated" and record["via_count"] == 8

    def test_fanout_array_is_not_a_straight_row(self):
        """Three vias fed by their own stubs off one pad: the entry is not at
        one station, so the row is outside the ladder model."""
        from tests.test_current_paths_via_array import fixture, spec

        rule, results = _check(fixture(), spec())
        assert _sharing_findings(results) == []
        (note,) = _notes(results, "sharing not estimated", spec_name="force")
        assert "F.Cu rail at 3 places" in note.message
        (record,) = rule.screenings[0]["via_rows"]
        assert record["status"] == "not_estimated"

    def test_bent_feed_into_a_doubled_row_is_not_estimated(self):
        """Both rails run on to the sink pad: the current may stay on F.Cu,
        so what crosses the barrels is not a transfer between two stations."""
        pcb = PCB.create(layers=4)

        def position(along, across=0):
            return (40 + along, 50 + across)

        source, sink = position(-10, -4), position(7)
        _add_pad_footprint(pcb, ref="J1", x=source[0], y=source[1], net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=sink[0], y=sink[1], net="NET1")
        pcb.add_trace(source, position(0), width=5.5, layer="F.Cu", net="NET1")
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace(position(0), sink, width=3.75, layer=layer, net="NET1")
        for along in (0, 1.53, 3.06, 4.59):
            pcb.add_via(*position(along), size=1.65, drill=0.95, net="NET1")
        rule, results = _check(pcb, _trunk_spec(10.0))
        assert not [v for v in results.violations if "combined capacity" in v.message]
        assert _sharing_findings(results) == []
        (note,) = _notes(results, "sharing not estimated")
        assert "F.Cu rail at 2 places" in note.message

    def test_geometry_outside_the_model_names_the_reason(self):
        """The guards that keep a row out of the ladder, each naming its
        reason -- exercised on the geometry directly, since the resolver
        refuses most of these boards before the rule sees them."""
        from kicad_tools.router.current_paths import _via_row_geometry

        layers = ("F.Cu", "B.Cu")

        def geometry(
            *, pads=(), extra_segments=(), keep=(0, 1, 2), members=None, drop_layer=None, stray=()
        ):
            pcb, _ = _row_pcb()
            for ref, x in pads:
                _add_pad_footprint(pcb, ref=ref, x=x, y=50, net="NET1")
            barrels = [pcb.vias[i] for i in keep]
            pcb._vias.extend(stray)
            net = pcb.get_net_by_name("NET1")
            segments = tuple(s for s in pcb.segments if s.layer != drop_layer) + tuple(
                dataclasses.replace(seg) for seg in extra_segments
            )
            return _via_row_geometry(pcb, net, "NET1", segments, members or barrels, layers)

        row, reason = geometry()
        assert row is not None and reason == ""

        row, reason = geometry(pads=(("U9", FIRST + ROW_PITCH),))
        assert row is None and reason == "the row runs under a pad on F.Cu"

        row, reason = geometry(pads=(("U9", FIRST + 3.0 * ROW_PITCH),))
        assert row is None and reason == "the F.Cu rail passes through a pad"

        stray = dataclasses.replace(_row_pcb()[0].vias[0], position=(FIRST + 45.0, 50.0))
        row, reason = geometry(stray=(stray,))
        assert row is None and reason == "the B.Cu rail runs through another via"

        vias = _row_pcb()[0].vias
        bent = (vias[0], dataclasses.replace(vias[1], position=(FIRST + ROW_PITCH, 50.3)), vias[2])
        row, reason = geometry(members=bent)
        assert row is None and reason == "the barrels are not in a straight line"

        row, reason = geometry(keep=(0,))
        assert row is None and reason == ""

        # Both rails run on to a second pad: two places to leave F.Cu.
        pcb, _ = _row_pcb()
        doubled = dataclasses.replace(
            pcb.segments[-1], layer="F.Cu", start=(FIRST, 50.0), end=(150.0, 50.0)
        )
        row, reason = geometry(extra_segments=(doubled,))
        assert row is None
        assert reason == "the current can enter or leave the F.Cu rail at 2 places, not exactly one"

        # No copper on one joined layer along the row: nowhere to enter it.
        row, reason = geometry(drop_layer="B.Cu")
        assert row is None
        assert reason == "the current can enter or leave the B.Cu rail at 0 places, not exactly one"

    def test_a_row_under_a_padstack_back_land_is_seen_on_that_layer(self):
        """Issue #11465: a pad's land on the rail's own layer is what the row runs
        under. U9's 1 mm front circle sits 1.6 mm off the row; its 4 mm back
        oval reaches over the middle barrel."""
        from kicad_tools.router.current_paths import _via_row_geometry
        from kicad_tools.sexp import parse_string

        def geometry(stack: str):
            pcb, _ = _row_pcb()
            _add_pad_footprint(pcb, ref="U9", x=FIRST + ROW_PITCH + 0.9, y=51.6, net="NET1")
            pcb.get_footprint("U9").pads[0]._sexp_node = parse_string(
                '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")'
                f" {stack})"
            )
            net = pcb.get_net_by_name("NET1")
            return _via_row_geometry(
                pcb, net, "NET1", tuple(pcb.segments), list(pcb.vias), ("F.Cu", "B.Cu")
            )

        row, reason = geometry("")
        assert row is not None and reason == ""
        row, reason = geometry(
            '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1))'
            ' (layer "B.Cu" (shape oval) (size 4 4)))'
        )
        assert row is None and reason == "the row runs under a pad on B.Cu"

    def test_barrel_length_comes_from_the_stackup_span(self):
        from kicad_tools.router.current_paths import _barrel_length_mm

        assert _barrel_length_mm(PCB.create(), ("F.Cu", "B.Cu")) == pytest.approx(1.6)
        # The four-layer template's own stackup, copper top to copper bottom.
        assert _barrel_length_mm(PCB.create(layers=4), ("F.Cu", "B.Cu")) == pytest.approx(1.54)
        assert _barrel_length_mm(PCB.create(layers=4), ("F.Cu", "In1.Cu")) == pytest.approx(0.27)
        assert _barrel_length_mm(PCB.create(), ("F.Cu", "In9.Cu")) == 0.0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

#: ``_row_pcb``'s shape in sheet coordinates offset by (100, 100) -- the
#: Edge.Cuts rectangle's corner is the board origin, so every finding and
#: screening location must come back shifted by it. 14 mm rails clear the
#: 1 oz JLCPCB floor for 13.47 A at the finished-width lower bound.
_ROW_PCB_SHEET = """(kicad_pcb (version 20240108) (generator "test")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "NET1")
  (gr_rect (start 100 100) (end 300 220) (stroke (width 0.1) (type default)) (fill none)
    (layer "Edge.Cuts"))
  (footprint "TH:Pad" (layer "F.Cu") (at 240 160)
    (fp_text reference "J1" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "NET1")))
  (footprint "TH:Pad" (layer "F.Cu") (at 250 150)
    (fp_text reference "J2" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "NET1")))
  (segment (start 240 160) (end 240 150) (width 14) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000001"))
  (segment (start 240 150) (end 200 150) (width 14) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000002"))
  (segment (start 200 150) (end 250 150) (width 14) (layer "B.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000003"))
  (via (at 200 150) (size 2) (drill 1.7) (layers "F.Cu" "B.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000011"))
  (via (at 202.2 150) (size 2) (drill 1.7) (layers "F.Cu" "B.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000012"))
  (via (at 204.4 150) (size 2) (drill 1.7) (layers "F.Cu" "B.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000013"))
)
"""


def _run_check(pcb: Path, sidecar: Path, report: Path | None, *extra: str) -> int:
    import json as _json

    from kicad_tools.cli.check_cmd import main
    from kicad_tools.router.current_paths import dump_current_path_specs

    sidecar.write_text(_json.dumps(dump_current_path_specs([_trunk_spec(CURRENT)])))
    argv = [
        str(pcb),
        "--mfr",
        "jlcpcb",
        "--only",
        "path_ampacity",
        "--current-paths",
        str(sidecar),
        "--allow-incomplete",
        *extra,
    ]
    if report is not None:
        argv += ["--output", str(report), "--format", "json"]
    return main(argv)


class TestCli:
    def test_json_report_and_screening_carry_the_hottest_barrel_in_sheet_coordinates(
        self, tmp_path
    ):
        import json

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_ROW_PCB_SHEET)
        report = tmp_path / "report.json"
        assert _run_check(pcb, tmp_path / "cp.json", report) == 2
        data = json.loads(report.read_text())
        (finding,) = [
            v
            for v in data["violations"]
            if v.get("rule_id") == "path_ampacity" and v["severity"] == "error"
        ]
        assert "hottest barrel" in finding["message"]
        assert finding["location"] == [204.4, 150.0]
        assert finding["actual_value"] > finding["required_value"]
        (record,) = data["path_ampacity_screenings"][0]["via_rows"]
        assert record["status"] == "hottest_barrel_over_limit"
        assert record["hottest_barrel_location"] == [204.4, 150.0]
        assert record["entry"] == {"layer": "F.Cu", "station_mm": 40.0, "location": [240.0, 150.0]}
        assert record["exit"]["location"] == [250.0, 150.0]
        assert [b["location"] for b in record["barrels"]] == [
            [200.0, 150.0],
            [202.2, 150.0],
            [204.4, 150.0],
        ]
        assert record["rails"][1]["copper_weight_oz"] == 1.0

    def test_verbose_text_prints_the_sharing_line(self, tmp_path, capsys):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_ROW_PCB_SHEET)
        assert _run_check(pcb, tmp_path / "cp.json", None, "--verbose") == 2
        out = capsys.readouterr().out
        (line,) = [ln for ln in out.splitlines() if "via row F.Cu->B.Cu" in ln]
        assert "3 via(s)" in line and "hottest barrel" in line
        assert "-> hottest_barrel_over_limit" in line
        assert "entry F.Cu at station 40mm, exit B.Cu at station 50mm" in line
        # the barrel's position rides on the finding's location, in sheet coordinates
        assert "-> (204.40, 150.00) mm" in out
