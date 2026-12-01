"""Declared finished-hole anchors for ``reinforcement_incomplete`` (Issue #11290).

``kct pcb reinforce`` generates anchor vias of one slip-fit drill and the
completeness rule accepted a hole only within ``DRILL_TOLERANCE_MM`` of it,
and never a pad the leg ends on. A wire terminating on native plated
component pads -- whose finished diameter the fabricator controls by a
pad-hole tolerance -- therefore reported zero anchors. A path may now
declare ``reinforcement_anchors``: the declaration is resolved against the
board and its finished interval is judged against the wire, with the
control that holds the hole and the values used recorded in every finding.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from kicad_tools.core.types import Severity
from kicad_tools.drc.reinforcement import _record_usable, _wire_candidates, explain_wire_ends
from kicad_tools.drc.violation import DRCViolation, Location, ViolationType
from kicad_tools.manufacturers import DesignRules, get_profile
from kicad_tools.pcb.reinforce import _FALLBACK_DESIGN_RULES, reinforce_net
from kicad_tools.pcb.reinforcement_sidecar import (
    build_wire_records,
    fitted_centerline_export,
    sidecar_path,
)
from kicad_tools.physics.wire_gauge import (
    DEFAULT_SLIP_FIT_CLEARANCE_MM,
    bare_copper_diameter_mm,
)
from kicad_tools.router.current_paths import (
    HOLE_CONTROL_COMPONENT_PAD,
    HOLE_CONTROL_SUPPLIER_AGREEMENT,
    CurrentPathSpec,
    PathEndpoint,
    ReinforcementAnchorSpec,
    dump_current_path_specs,
    load_current_path_specs,
    parse_current_path_specs,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.reinforcement_incomplete import (
    CHECK_DECLARED_HOLE,
    ReinforcementIncompleteRule,
)
from tests.test_pcb_reinforce import _straight_run_pcb, _write_single_pad_footprint_lib
from tests.test_reinforcement_incomplete import _subchecks

NET = "FUSED_LINE"
OTHER = "OTHER"
#: JLCPCB's pad-hole tolerance (-0.08/+0.13 mm) on a 1.600 mm nominal hole.
LO, HI = 1.520, 1.730
NOMINAL = 1.600
PAD_SIZE = 2.5
BARE = bare_copper_diameter_mm(16)  # 1.291 mm

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_MD = REPO_ROOT / "docs" / "reference" / "cli.md"


def _rules(**kw) -> DesignRules:
    base = {
        "min_trace_width_mm": 0.127,
        "min_clearance_mm": 0.127,
        "min_via_drill_mm": 0.2,
        "min_via_diameter_mm": 0.45,
        "min_annular_ring_mm": 0.13,
    }
    base.update(kw)
    return DesignRules(**base)


def _anchor(
    ref: str = "J1",
    *,
    pad: str = "1",
    lo: float = LO,
    hi: float = HI,
    gap: float | None = 0.45,
    **kw,
) -> ReinforcementAnchorSpec:
    return ReinforcementAnchorSpec(
        finished_hole_min_mm=lo,
        finished_hole_max_mm=hi,
        ref=ref,
        pad=pad,
        max_hole_gap_mm=gap,
        **kw,
    )


def _via_anchor(at: tuple[float, float], *, lo: float = 1.40, hi: float = 1.42, **kw):
    return ReinforcementAnchorSpec(
        finished_hole_min_mm=lo,
        finished_hole_max_mm=hi,
        at=at,
        hole_control=HOLE_CONTROL_SUPPLIER_AGREEMENT,
        agreement="JLCPCB RFQ 12345: anchor vias drilled to 1.41 +/-0.01 mm",
        max_hole_gap_mm=0.2,
        **kw,
    )


def _spec(
    anchors=(), *, eligible: bool = True, net: str = NET, name: str = "FORCE"
) -> CurrentPathSpec:
    return CurrentPathSpec(
        name=name,
        net_name=net,
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=10.0,
        reinforcement_eligible=eligible,
        reinforcement_anchors=tuple(anchors),
    )


def _add_anchor_pad(
    pcb: PCB,
    *,
    ref: str,
    x: float,
    y: float,
    net: str = NET,
    drill: float = NOMINAL,
    size: float = PAD_SIZE,
    number: str = "1",
    mask: bool = True,
) -> None:
    """A plated round component pad on ``net``; ``mask`` adds both mask openings."""
    from kicad_tools.schema.pcb import Footprint, Pad

    net_obj = pcb.add_net(net)
    layers = ["*.Cu"] + (["*.Mask"] if mask else [])
    pad = Pad(
        number=number,
        type="thru_hole",
        shape="circle",
        position=(0.0, 0.0),
        size=(size, size),
        layers=layers,
        net_number=net_obj.number,
        net_name=net,
        drill=drill,
    )
    fp = Footprint(
        name="TH:WirePad",
        layer="F.Cu",
        position=(x, y),
        rotation=0.0,
        reference=ref,
        value="WP",
        pads=[pad],
    )
    pcb._footprints.append(fp)


def _declared_board(j1: dict | None = None, j2: dict | None = None, **pad_kw) -> PCB:
    """A 100 mm leg terminating on a declared component hole at each end.

    The reporter's geometry: the holes are centred on the actual track ends
    and both faces have mask openings; the mask strip runs hole to hole.
    ``j1``/``j2`` override one end's pad (``pad_kw`` apply to both).
    """
    pcb = _straight_run_pcb(length=100.0)
    _add_anchor_pad(pcb, ref="J1", x=20.0, y=50.0, **{**pad_kw, **(j1 or {})})
    _add_anchor_pad(pcb, ref="J2", x=120.0, y=50.0, **{**pad_kw, **(j2 or {})})
    pcb.add_graphic_line((20.0, 50.0), (120.0, 50.0), "F.Mask", width=2.2)
    return pcb


def _run(pcb: PCB, anchors=(), *, specs=None, rules=None, waived=()):
    rule = ReinforcementIncompleteRule(
        specs=specs if specs is not None else [_spec(anchors)], waived_nets=waived
    )
    return rule.check(pcb, rules or _rules())


def _hole_messages(results) -> list[str]:
    return [
        v.message for v in results.violations if v.items[1].startswith(f"{CHECK_DECLARED_HOLE}@")
    ]


# --------------------------------------------------------------------------
# The declaration
# --------------------------------------------------------------------------


class TestDeclaration:
    def test_reporter_interval_round_trips(self):
        spec = _spec([_anchor("J1"), _anchor("J2")])
        data = dump_current_path_specs([spec])
        assert data["paths"][0]["reinforcement_anchors"] == [
            {
                "finished_hole_mm": [LO, HI],
                "ref": "J1",
                "pad": "1",
                "max_hole_gap_mm": 0.45,
            },
            {"finished_hole_mm": [LO, HI], "ref": "J2", "pad": "1", "max_hole_gap_mm": 0.45},
        ]
        back = parse_current_path_specs(data)[0]
        assert back == spec
        assert back.reinforcement_anchors[0].hole_control == HOLE_CONTROL_COMPONENT_PAD

    def test_sidecar_without_declarations_re_emits_unchanged(self):
        assert "reinforcement_anchors" not in _spec().to_dict()
        assert parse_current_path_specs(dump_current_path_specs([_spec()]))[0] == _spec()

    def test_via_declaration_names_its_agreement(self):
        a = _via_anchor((20.0, 50.0))
        assert a.is_via
        assert a.to_dict() == {
            "finished_hole_mm": [1.40, 1.42],
            "at": [20.0, 50.0],
            "max_hole_gap_mm": 0.2,
            "hole_control": HOLE_CONTROL_SUPPLIER_AGREEMENT,
            "agreement": a.agreement,
        }
        assert "supplier_agreement" in a.hole_control_source()
        assert a.agreement in a.hole_control_source()

    @pytest.mark.parametrize(
        "kw,fragment",
        [
            ({"lo": 1.7, "hi": 1.5}, "below 'finished_hole_min_mm'"),
            ({"lo": 0.0}, "must be positive"),
            ({"hole_control": "maybe"}, "'hole_control' must be one of"),
            ({"hole_control": HOLE_CONTROL_SUPPLIER_AGREEMENT}, "needs 'agreement'"),
            ({"gap": -0.1}, "must not be negative"),
        ],
    )
    def test_incoherent_declarations_are_rejected(self, kw, fragment):
        with pytest.raises(ValueError, match=re.escape(fragment)):
            _anchor(**kw)

    def test_via_with_component_pad_control_is_rejected(self):
        with pytest.raises(ValueError, match="a via may be resized"):
            ReinforcementAnchorSpec(
                finished_hole_min_mm=LO, finished_hole_max_mm=HI, at=(20.0, 50.0)
            )

    def test_neither_nor_both_targets_are_rejected(self):
        with pytest.raises(ValueError, match="exactly one of 'ref'/'pad'"):
            ReinforcementAnchorSpec(finished_hole_min_mm=LO, finished_hole_max_mm=HI)
        with pytest.raises(ValueError, match="exactly one of 'ref'/'pad'"):
            ReinforcementAnchorSpec(
                finished_hole_min_mm=LO, finished_hole_max_mm=HI, ref="J1", pad="1", at=(1.0, 2.0)
            )
        with pytest.raises(ValueError, match="both 'ref' and 'pad'"):
            ReinforcementAnchorSpec(finished_hole_min_mm=LO, finished_hole_max_mm=HI, ref="J1")

    def test_anchors_on_an_unreinforced_path_are_rejected(self):
        with pytest.raises(ValueError, match="not reinforcement_eligible"):
            _spec([_anchor()], eligible=False)

    def test_duplicate_identity_is_rejected_at_load(self):
        raw = {
            "name": "FORCE",
            "net": NET,
            "source": {"ref": "J1", "pad": "1"},
            "sink": {"ref": "J2", "pad": "1"},
            "continuous_a": 10.0,
            "reinforcement_eligible": True,
            "reinforcement_anchors": [
                {"ref": "J1", "pad": "1", "finished_hole_mm": [LO, HI]},
                {"ref": "J1", "pad": "1", "finished_hole_mm": [1.55, 1.70]},
            ],
        }
        with pytest.raises(ValueError, match="declared twice"):
            parse_current_path_specs([raw])

    def test_malformed_interval_is_rejected_at_load(self):
        raw = {
            "name": "FORCE",
            "net": NET,
            "source": {"ref": "J1", "pad": "1"},
            "sink": {"ref": "J2", "pad": "1"},
            "continuous_a": 10.0,
            "reinforcement_eligible": True,
            "reinforcement_anchors": [{"ref": "J1", "pad": "1", "finished_hole_mm": "1.6"}],
        }
        with pytest.raises(ValueError, match=re.escape("'finished_hole_mm' must be a [min, max]")):
            parse_current_path_specs([raw])

    def test_published_example_parses(self):
        """The ``cli.md`` example is what the shipped parser accepts."""
        from tests.test_current_paths_docs import _JSON_BLOCK, _section

        section = _section(CLI_MD.read_text(encoding="utf-8"), "#### `reinforcement_incomplete`")
        blocks = [b for b in _JSON_BLOCK.findall(section) if "reinforcement_anchors" in b]
        assert blocks, "cli.md no longer publishes a reinforcement_anchors example"
        for block in blocks:
            specs = parse_current_path_specs(json.loads(block)["paths"])
            assert all(s.reinforcement_anchors for s in specs)

    def test_sidecar_file_round_trip(self, tmp_path: Path):
        path = tmp_path / "cp.json"
        path.write_text(json.dumps(dump_current_path_specs([_spec([_anchor()])])))
        assert load_current_path_specs(path)[0].reinforcement_anchors == (_anchor(),)


# --------------------------------------------------------------------------
# Resolving the declaration
# --------------------------------------------------------------------------


class TestResolution:
    def test_component_holes_centred_on_the_track_ends_anchor_the_leg(self):
        """The reporter's board: zero findings, with no generated via anywhere."""
        pcb = _declared_board()
        assert not [v for v in pcb.vias if v.net_name == NET]
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        assert _subchecks(results) == []

    def test_recorded_control_and_values_on_the_wired_leg(self):
        pcb = _declared_board()
        legs = ReinforcementIncompleteRule(
            specs=[_spec([_anchor("J1"), _anchor("J2")])]
        ).fully_wired_legs(pcb, _rules())
        assert len(legs) == 1
        assert legs[0].anchor_hole_controls == (
            f"declared J1.1 hole control component_pad {LO:.3f}-{HI:.3f} mm",
            f"declared J2.1 hole control component_pad {LO:.3f}-{HI:.3f} mm",
        )
        assert [a.pad.number for a in legs[0].anchors] == ["1", "1"]
        assert legs[0].anchor_arc == (0.0, 100.0)

    def test_interval_wider_than_the_drill_tolerance_is_still_judged(self):
        """The hole is matched by identity; only the declared interval is judged."""
        pcb = _declared_board(drill=1.6)
        results = _run(
            pcb,
            [
                _anchor("J1", lo=1.5, hi=1.8, gap=0.55),
                _anchor("J2", lo=1.5, hi=1.8, gap=0.55),
            ],
        )
        assert _subchecks(results) == []

    def test_missing_declaration_is_reported_not_skipped(self):
        results = _run(_declared_board(), [_anchor("J9"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert "declared anchor J9.1 (hole control component_pad) is not on the board" in msgs[0]
        assert "declared finished interval 1.520-1.730 mm" in msgs[0]
        assert _subchecks(results) == ["a", CHECK_DECLARED_HOLE]

    def test_declaration_problem_on_a_skipped_path_is_still_reported(self):
        """An unresolved path is reported as skipped -- its declaration problems too."""
        results = _run(_declared_board(j2={"net": OTHER}), [_anchor("J9"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert any(
            "declared anchor J9.1 (hole control component_pad) is not on the board" in m
            for m in msgs
        )
        assert any("is on net 'OTHER', not the path's net 'FUSED_LINE'" in m for m in msgs)
        assert "skipped" in _subchecks(results)

    def test_ambiguous_declaration_is_reported(self):
        pcb = _declared_board()
        _add_anchor_pad(pcb, ref="J3", x=160.0, y=80.0)
        _add_anchor_pad(pcb, ref="J3", x=160.0, y=20.0)
        results = _run(pcb, [_anchor("J1"), _anchor("J2"), _anchor("J3")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert "is ambiguous: 2 pads are J3.1" in msgs[0]

    def test_same_hole_declared_by_two_paths_is_ambiguous(self):
        results = _run(
            _declared_board(),
            specs=[_spec([_anchor("J1"), _anchor("J2")]), _spec([_anchor("J1")], name="FORCE2")],
        )
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert all(
            "declared anchor J1.1 (hole control component_pad) is declared more than once" in m
            for m in msgs
        )

    def test_pad_on_the_wrong_net_is_reported(self):
        pcb = _declared_board()
        _add_anchor_pad(pcb, ref="J3", x=160.0, y=80.0, net=OTHER)
        results = _run(pcb, [_anchor("J1"), _anchor("J2"), _anchor("J3")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert "is on net 'OTHER', not the path's net 'FUSED_LINE'" in msgs[0]

    def test_path_endpoint_on_the_wrong_net_is_reported_as_skipped(self):
        """The path's own endpoint off its net is the path resolver's finding."""
        results = _run(_declared_board(j2={"net": OTHER}), [_anchor("J1"), _anchor("J2")])
        assert "skipped" in _subchecks(results)
        assert "resolves to net 'OTHER'" in results.violations[0].message

    def test_unplated_pad_is_reported(self):
        pcb = _declared_board()
        pcb.get_footprint("J1").pads[0].type = "np_thru_hole"
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        assert (
            "is not a plated through-hole (pad J1.1 is np_thru_hole)" in _hole_messages(results)[0]
        )

    def test_unrelated_endpoint_is_reported(self):
        """A declared pad on the net that is at no leg end anchors nothing."""
        pcb = _declared_board()
        _add_anchor_pad(pcb, ref="J3", x=160.0, y=50.0)
        pcb.add_trace((120.0, 50.0), (160.0, 50.0), width=2.0, layer="F.Cu", net=NET)
        results = _run(pcb, [_anchor("J1"), _anchor("J3")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert (
            "declared anchor J3.1 (plated component pad at (160.000, 50.000)) is on the net"
            in msgs[0]
        )
        assert "at no end of its wire legs" in msgs[0]
        # The end the unrelated pad left without an anchor is still short one.
        assert _subchecks(results) == ["a", CHECK_DECLARED_HOLE]

    def test_declared_via_at_resolves_to_the_via(self):
        pcb = _straight_run_pcb()
        _add_anchor_pad(pcb, ref="J1", x=20.0, y=50.0, drill=1.0, size=2.0)
        _add_anchor_pad(pcb, ref="J2", x=120.0, y=50.0, drill=1.0, size=2.0)
        reinforce_net(pcb, NET)
        anchors = sorted((v for v in pcb.vias if v.net_name == NET), key=lambda v: v.position[0])
        specs = [_spec([_via_anchor(tuple(v.position)) for v in anchors])]
        assert _subchecks(_run(pcb, specs=specs)) == []
        legs = ReinforcementIncompleteRule(specs=specs).fully_wired_legs(pcb, _rules())
        assert len(legs) == 1
        assert all("supplier_agreement" in c for c in legs[0].anchor_hole_controls)

    def test_declared_via_with_no_via_there_is_reported(self):
        pcb = _declared_board()
        results = _run(pcb, [_anchor("J1"), _anchor("J2"), _via_anchor((70.0, 50.0))])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert "names no via of net 'FUSED_LINE' at (70.000, 50.000)" in msgs[0]

    def test_via_declaration_positions_are_sheet_absolute(self):
        pcb = PCB.create(width=200, height=100, center=True)
        pcb.add_trace((20, 50), (120, 50), width=2.0, layer="F.Cu", net=NET)
        _add_anchor_pad(pcb, ref="J1", x=20.0, y=50.0, drill=1.0, size=2.0)
        _add_anchor_pad(pcb, ref="J2", x=120.0, y=50.0, drill=1.0, size=2.0)
        reinforce_net(pcb, NET)
        assert pcb.board_origin != (0.0, 0.0)
        anchors = sorted((v for v in pcb.vias if v.net_name == NET), key=lambda v: v.position[0])
        ox, oy = pcb.board_origin
        sheet = [(v.position[0] + ox, v.position[1] + oy) for v in anchors]
        specs = [_spec([_via_anchor(p) for p in sheet])]
        assert _subchecks(_run(pcb, specs=specs)) == []


# --------------------------------------------------------------------------
# The physical checks
# --------------------------------------------------------------------------


class TestPhysicalChecks:
    def test_undersize_interval_does_not_admit_the_wire(self):
        pcb = _declared_board(drill=1.2)
        results = _run(pcb, [_anchor("J1", lo=1.10, hi=1.30), _anchor("J2", lo=1.10, hi=1.30)])
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert all(
            "does not admit the 1.291 mm bare wire at its minimum (1.100 mm, -0.191 mm)" in m
            for m in msgs
        )
        assert {v.actual_value for v in results.violations} == {1.10}
        assert {v.required_value for v in results.violations} == {BARE}

    def test_oversize_interval_does_not_pass_by_default(self):
        """Without a declared allowed gap the generated anchor's slip-fit gap stands."""
        results = _run(_declared_board(), [_anchor("J1", gap=None), _anchor("J2", gap=None)])
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert all(
            "the 1.730 mm maximum finished hole leaves a 0.439 mm gap over the 1.291 mm bare "
            "wire, beyond the 0.125 mm allowed by the generated anchor's slip-fit gap" in m
            for m in msgs
        )
        assert DEFAULT_SLIP_FIT_CLEARANCE_MM == 0.125

    def test_declared_allowed_gap_admits_the_interval(self):
        results = _run(_declared_board(), [_anchor("J1", gap=0.45), _anchor("J2", gap=0.45)])
        assert _subchecks(results) == []

    def test_declared_allowed_gap_itself_is_judged(self):
        results = _run(_declared_board(), [_anchor("J1", gap=0.40), _anchor("J2", gap=0.40)])
        assert len(_hole_messages(results)) == 2
        assert all(
            "beyond the 0.400 mm allowed by declared max_hole_gap_mm" in m
            for m in _hole_messages(results)
        )

    def test_stale_declaration_drill_outside_interval(self):
        pcb = _declared_board(drill=1.4)
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert all(
            "the board's nominal drill 1.400 mm lies outside the declared finished interval" in m
            for m in msgs
        )

    def test_annulus_is_judged_at_the_maximum_finished_hole(self):
        # 1.9 mm land: (1.9 - 1.6) / 2 = 0.15 >= 0.13 nominally, but only
        # (1.9 - 1.73) / 2 = 0.085 at the maximum finished hole.
        results = _run(_declared_board(size=1.9), [_anchor("J1"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 2
        assert all(
            "the 1.900 mm copper land leaves a 0.085 mm annulus at the 1.730 mm maximum "
            "finished hole, below the 0.130 mm minimum annular ring" in m
            for m in msgs
        )

    def test_web_is_judged_at_the_maximum_finished_hole(self):
        # A 0.3 mm drill 1.48 mm from a 2.0 mm land: 0.53 mm of web at the
        # nominal hole (clears 0.5), 0.465 mm at the maximum finished one.
        pcb = _declared_board(size=2.0)
        pcb.add_via(20.0 + 1.48, 50.0, size=0.6, drill=0.3, net=OTHER)
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert (
            "the web to the 0.300 mm drill at (21.480, 50.000) is 0.465 mm at the 1.730 mm "
            "maximum finished hole, below the 0.500 mm hole-to-hole minimum" in msgs[0]
        )

    def test_coincident_via_is_reported_once_and_never_as_stray(self):
        pcb = _declared_board()
        pcb.add_via(20.0, 50.0, size=2.2, drill=1.416, net=NET)
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        msgs = _hole_messages(results)
        assert len(msgs) == 1
        assert "coincides with a via (1.416 mm drill at (20.000, 50.000))" in msgs[0]
        assert "ComponentDrill" in msgs[0] and "ViaDrill" in msgs[0]
        assert _subchecks(results) == [CHECK_DECLARED_HOLE]

    def test_generated_anchor_beside_the_declared_one_is_not_a_third_anchor(self):
        """The declaration supersedes the generated-anchor search at its end."""
        pcb = _declared_board()
        pcb.add_via(24.5, 50.0, size=2.2, drill=1.416, net=NET)
        results = _run(pcb, [_anchor("J1"), _anchor("J2")])
        assert _subchecks(results) == []

    def test_mask_covered_declared_pad_fails_the_ring_check(self):
        results = _run(_declared_board(mask=False), [_anchor("J1"), _anchor("J2")])
        assert _subchecks(results) == ["c", "c"]
        msgs = [v.message for v in results.violations]
        assert "declared anchor J1.1 pad is mask-covered on the front and back side" in msgs[0]
        assert "declared anchor J2.1 pad is mask-covered" in msgs[1]
        assert all("hole control component_pad" in m for m in msgs)

    def test_a_failing_declared_anchor_is_not_a_wired_leg(self):
        rule = ReinforcementIncompleteRule(
            specs=[_spec([_anchor("J1", gap=None), _anchor("J2", gap=None)])]
        )
        assert rule.fully_wired_legs(_declared_board(), _rules()) == []

    def test_fallback_rules_judge_a_bare_fully_wired_call(self):
        """``fully_wired_legs(pcb)`` without rules still judges the annulus and web."""
        rule = ReinforcementIncompleteRule(specs=[_spec([_anchor("J1"), _anchor("J2")])])
        assert len(rule.fully_wired_legs(_declared_board(size=1.9))) == 0
        assert len(rule.fully_wired_legs(_declared_board())) == 1

    def test_findings_are_errors_under_a_reinforcement_waiver(self):
        results = _run(
            _declared_board(), [_anchor("J1", gap=None), _anchor("J2", gap=None)], waived={NET}
        )
        assert {v.severity for v in results.violations} == {"error"}

    def test_values_recorded_on_the_violation(self):
        results = _run(_declared_board(), [_anchor("J1", gap=None), _anchor("J2", gap=None)])
        v = results.violations[0]
        assert v.layer == "F.Cu"
        assert v.actual_value == pytest.approx(HI - BARE)
        assert v.required_value == DEFAULT_SLIP_FIT_CLEARANCE_MM
        assert "nominal drill 1.600 mm" in v.message


# --------------------------------------------------------------------------
# Legacy designs keep their inspection
# --------------------------------------------------------------------------


class TestLegacyUnchanged:
    def test_generated_via_record_is_still_clean(self):
        pcb = _straight_run_pcb()
        from tests.test_pcb_reinforce import _add_th_pad_footprint

        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=NET, drill=1.0, size=2.0)
        _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=NET, drill=1.0, size=2.0)
        reinforce_net(pcb, NET)
        assert _subchecks(_run(pcb)) == []
        assert _subchecks(_run(pcb, specs=[_spec()])) == []

    def test_one_declared_end_and_one_generated_end_mix(self):
        pcb = _straight_run_pcb()
        from tests.test_pcb_reinforce import _add_th_pad_footprint

        _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=NET, drill=1.0, size=2.0)
        _add_anchor_pad(pcb, ref="J2", x=120.0, y=50.0)
        reinforce_net(pcb, NET)
        # The generated strip stops at the generated via; carry the opening
        # on into the declared hole, where the wire is now soldered.
        pcb.add_graphic_line((90.0, 50.0), (120.0, 50.0), "F.Mask", width=2.2)
        results = _run(pcb, [_anchor("J2")])
        assert _subchecks(results) == []
        legs = ReinforcementIncompleteRule(specs=[_spec([_anchor("J2")])]).fully_wired_legs(
            pcb, _rules()
        )
        assert len(legs) == 1
        assert legs[0].anchor_hole_controls[0].startswith("generated drill 1.416 mm")
        assert legs[0].anchor_hole_controls[1].startswith("declared J2.1")

    def test_undeclared_large_component_hole_still_reports_no_anchor(self):
        """Without a declaration the 1.6 mm hole is still not a 1.416 mm anchor."""
        results = _run(_declared_board())
        assert _subchecks(results) == ["a"]
        assert not _hole_messages(results)


# --------------------------------------------------------------------------
# The public CLI and the emitted drill function
# --------------------------------------------------------------------------

_BOARD_TEMPLATE = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (35 "F.Mask" user)
    (36 "B.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "FUSED_LINE")
  (net 2 "OTHER")
  (gr_rect (start 0 0) (end 200 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
  )
  (footprint "TH:WirePad"
    (layer "F.Cu")
    (at 20 50)
    (fp_text reference "J1" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 2.5 2.5) (drill 1.6)
      (layers "*.Cu" "*.Mask") (net 1 "FUSED_LINE"))
  )
  (footprint "TH:WirePad"
    (layer "F.Cu")
    (at 120 50)
    (fp_text reference "J2" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 2.5 2.5) (drill 1.6)
      (layers "*.Cu" "*.Mask") (net 1 "FUSED_LINE"))
  )
  (segment (start 20 50) (end 120 50) (width 2.0) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000001"))
  (gr_line (start 20 50) (end 120 50) (stroke (width 2.2) (type default))
    (layer "F.Mask") (uuid "00000000-0000-0000-0000-000000000002"))
  (via (at 100 80) (size 2.2) (drill 1.416) (layers "F.Cu" "B.Cu") (net 2)
    (uuid "00000000-0000-0000-0000-000000000003"))
)
"""


def _write_board(path: Path) -> Path:
    path.write_text(_BOARD_TEMPLATE)
    return path


def _run_check(pcb: Path, sidecar: Path, report: Path) -> int:
    from kicad_tools.cli.check_cmd import main

    return main(
        [
            str(pcb),
            "--mfr",
            "jlcpcb",
            "--only",
            "reinforcement_incomplete",
            "--current-paths",
            str(sidecar),
            "--output",
            str(report),
            "--format",
            "json",
            "--drc-only",
            "--allow-incomplete",
        ]
    )


def _reinforcement_violations(report: Path) -> list[dict]:
    data = json.loads(report.read_text())
    return [v for v in data["violations"] if v.get("rule_id") == "reinforcement_incomplete"]


class TestPublicCLI:
    def test_declared_component_holes_pass_through_kct_check(self, tmp_path: Path):
        board = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "cp.json"
        sidecar.write_text(
            json.dumps(dump_current_path_specs([_spec([_anchor("J1"), _anchor("J2")])]))
        )
        report = tmp_path / "report.json"
        assert _run_check(board, sidecar, report) == 0
        assert _reinforcement_violations(report) == []

    def test_without_a_declaration_the_same_board_still_reports_no_anchor(self, tmp_path: Path):
        board = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "cp.json"
        sidecar.write_text(json.dumps(dump_current_path_specs([_spec()])))
        report = tmp_path / "report.json"
        _run_check(board, sidecar, report)
        kinds = sorted(v["items"][1].split("@")[0] for v in _reinforcement_violations(report))
        assert kinds == ["a"]
        assert all(
            "found 0 anchor hole(s) of 1.416 mm drill" in v["message"]
            for v in _reinforcement_violations(report)
        )

    def test_oversize_declaration_is_a_hole_finding_in_the_report(self, tmp_path: Path):
        board = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "cp.json"
        sidecar.write_text(
            json.dumps(
                dump_current_path_specs([_spec([_anchor("J1", gap=None), _anchor("J2", gap=None)])])
            )
        )
        report = tmp_path / "report.json"
        _run_check(board, sidecar, report)
        found = _reinforcement_violations(report)
        assert sorted(v["items"][1].split("@")[0] for v in found) == ["hole", "hole"]
        assert all("hole control component_pad" in v["message"] for v in found)
        assert all("beyond the 0.125 mm allowed" in v["message"] for v in found)
        assert all(v["severity"] == "warning" for v in found)


# --------------------------------------------------------------------------
# A consumer that holds the profile's rules passes them (Issue #11341)
# --------------------------------------------------------------------------


def _jlcpcb_rules() -> DesignRules:
    rules = get_profile("jlcpcb").get_design_rules(2)
    assert rules.min_annular_ring_mm < 0.200 < _FALLBACK_DESIGN_RULES.min_annular_ring_mm
    return rules


class TestProfileRulesReachTheConsumers:
    """``fully_wired_legs`` judges a declared anchor against the rules it is given.

    The CLI template's land shrunk to 2.13 mm leaves a 0.200 mm annulus at the
    1.730 mm maximum finished hole: above JLCPCB's 0.15 mm ring at two layers,
    below the 0.25 mm fallback a caller with no profile in hand applies.
    """

    @staticmethod
    def _shrunk_board(tmp_path: Path) -> PCB:
        board = tmp_path / "board.kicad_pcb"
        board.write_text(_BOARD_TEMPLATE.replace("(size 2.5 2.5)", "(size 2.13 2.13)"))
        return PCB.load(board)

    @staticmethod
    def _recorded_wire() -> dict:
        return {
            "net": NET,
            "layer": "F.Cu",
            "strategy": "wire",
            "status": "full",
            "wire_gauge_awg": 16,
            "anchors": [{"x": 20.0, "y": 50.0}, {"x": 120.0, "y": 50.0}],
            "leg_start": {"x": 20.0, "y": 50.0},
            "leg_end": {"x": 120.0, "y": 50.0},
        }

    def test_check_and_the_profile_agree_while_the_bare_fallback_withholds(self, tmp_path):
        pcb = self._shrunk_board(tmp_path)
        rule = ReinforcementIncompleteRule(specs=[_spec([_anchor("J1"), _anchor("J2")])])
        assert rule.check(pcb, _jlcpcb_rules()).violations == []
        assert len(rule.fully_wired_legs(pcb, _jlcpcb_rules())) == 1
        assert rule.fully_wired_legs(pcb) == []

    def test_wire_candidates_take_the_profile_rules(self, tmp_path):
        pcb = self._shrunk_board(tmp_path)
        specs = [_spec([_anchor("J1"), _anchor("J2")])]
        wires = {0: self._recorded_wire()}
        assert len(_wire_candidates(pcb, specs, wires, design_rules=_jlcpcb_rules())) == 1
        assert _wire_candidates(pcb, specs, wires) == []
        assert _record_usable(pcb, specs, wires[0], _jlcpcb_rules())
        assert _record_usable(pcb, specs, wires[0])

    def test_fitted_centerline_takes_the_profile_rules(self, tmp_path):
        pcb = self._shrunk_board(tmp_path)
        specs = [_spec([_anchor("J1"), _anchor("J2")])]
        records = [self._recorded_wire()]
        (wire,) = fitted_centerline_export(pcb, specs, records, design_rules=_jlcpcb_rules())[
            "wires"
        ]
        assert wire["status"] == "verified" and wire["centerline"] is not None
        (wire,) = fitted_centerline_export(pcb, specs, records)["wires"]
        assert wire["status"] == "unknown" and wire["centerline"] is None

    @staticmethod
    def _declared_via_board(tmp_path: Path) -> Path:
        """A saved board whose generated anchor vias are declared under a supplier agreement.

        The 1.916 mm via at the 1.420 mm declared maximum leaves a 0.248 mm
        annulus: under the 0.25 mm fallback, above JLCPCB's ring. ``at`` is
        sheet-absolute and the sheet is centred, so the leg resolves only
        through the declaration.
        """
        pcb = PCB.create(width=200, height=100, layers=4)
        mod = _write_single_pad_footprint_lib(tmp_path)
        for ref, x in (("J1", 20.0), ("J2", 120.0)):
            pcb.add_footprint_from_file(mod, ref, x, 50.0)
            pcb.assign_net_to_footprint_pad(ref, "1", NET)
        pcb.add_trace((20, 50), (120, 50), width=2.0, layer="F.Cu", net=NET)
        result = reinforce_net(pcb, NET, current_paths=[_spec()])
        ox, oy = pcb.board_origin
        vias = sorted((v for v in pcb.vias if v.net_name == NET), key=lambda v: v.position[0])
        specs = [_spec([_via_anchor((v.position[0] + ox, v.position[1] + oy)) for v in vias])]
        board = tmp_path / "board.kicad_pcb"
        pcb.save(board)
        (tmp_path / "current_paths.json").write_text(json.dumps(dump_current_path_specs(specs)))
        sidecar_path(board).write_text(
            json.dumps({"version": 1, "wires": build_wire_records(result, ox, oy)})
        )
        return board

    def test_wire_end_evidence_follows_the_rules_for_a_declared_via_anchor(self, tmp_path):
        board = self._declared_via_board(tmp_path)
        pcb = PCB.load(board)
        ox, oy = pcb.board_origin
        vias = sorted((v for v in pcb.vias if v.net_name == NET), key=lambda v: v.position[0])
        jlcpcb = get_profile("jlcpcb").get_design_rules(4)
        declared_max = _via_anchor((0.0, 0.0)).finished_hole_max_mm
        annulus = (vias[0].size - declared_max) / 2
        assert jlcpcb.min_annular_ring_mm < annulus < _FALLBACK_DESIGN_RULES.min_annular_ring_mm

        def dangling() -> list[DRCViolation]:
            return [
                DRCViolation(
                    type=ViolationType.from_string("via_dangling"),
                    type_str="via_dangling",
                    severity=Severity.WARNING,
                    message="Via is not connected",
                    locations=[Location(x_mm=v.position[0] + ox, y_mm=v.position[1] + oy)],
                    items=["Via"],
                    nets=[NET],
                    item_uuids=[v.uuid],
                )
                for v in vias
            ]

        explained = dangling()
        explain_wire_ends(board, explained, design_rules=jlcpcb)
        assert [f.wire_end.endpoint for f in explained] == ["start", "end"]
        unexplained = dangling()
        explain_wire_ends(board, unexplained)
        assert [f.wire_end for f in unexplained] == [None, None]


def _kicad_cli() -> Path | None:
    from kicad_tools.cli.runner import find_kicad_cli

    return find_kicad_cli()


@pytest.mark.skipif(_kicad_cli() is None, reason="kicad-cli not installed")
class TestEmittedDrillFunction:
    """What the identity check rests on, re-measured on the installed kicad-cli.

    A plated component pad exports as ``ComponentDrill`` and a via as
    ``ViaDrill`` (kicad-cli 10.0.8 on 2026-12-01): a fabricator that controls
    pad-hole diameter and resizes vias treats the two differently, which is
    why a declared ``component_pad`` anchor must resolve to a pad and a via
    needs an explicit agreement.
    """

    def test_pad_holes_are_component_drills_and_vias_are_via_drills(self, tmp_path: Path):
        from kicad_tools.export.drill_via_match import parse_excellon

        board = _write_board(tmp_path / "board.kicad_pcb")
        out = tmp_path / "drill"
        out.mkdir()
        subprocess.run(
            [
                str(_kicad_cli()),
                "pcb",
                "export",
                "drill",
                str(board),
                "--output",
                str(out) + "/",
                "--format",
                "excellon",
                "--excellon-units",
                "mm",
                "--excellon-zeros-format",
                "decimal",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        parsed = parse_excellon("board.drl", (out / "board.drl").read_text(), "board")
        by_pos = {(round(h.center_mm[0], 3), round(abs(h.center_mm[1]), 3)): h for h in parsed.hits}
        for x in (20.0, 120.0):
            hit = by_pos[(x, 50.0)]
            assert hit.plated is True and hit.component is True
            assert hit.diameter_mm == pytest.approx(NOMINAL)
        via = by_pos[(100.0, 80.0)]
        assert via.plated is True and via.component is False
