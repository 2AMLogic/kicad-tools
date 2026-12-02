"""``mask_to_copper`` vs the openings ``pcb reinforce`` writes on purpose (#9315).

A reinforced run's strip, end holes and anchor flashes are the design, not
defects: with ``<board>.reinforcement.json`` present, the run's own copper
measures ``within_reinforce_run`` (info) and the opening names the owning
net and run. Different-net copper inside a strip's clearance band stays an
error; same-net copper off the run stays at its current severity. Without a
sidecar (or with no matching record) the assessment is unchanged.
"""

import json

import pytest
from shapely.geometry import Point, box

from kicad_tools.validate.mask_copper import (
    MaskCopperPolicy,
    assess_attributed_geometry,
    assessment_results,
    check_mask_to_copper,
)

POLICY = MaskCopperPolicy(0.1, "order", "process", "rev")

A, B = (12.0, 10.0), (28.0, 10.0)


def _disk(x, y, r):
    return Point(x, y).buffer(r)


def reinforce_record(**overrides):
    record = {
        "net": "PWR",
        "layer": "F.Cu",
        "kind": "track",
        "path": "HS_POWER",
        "paths": ["HS_POWER"],
        "leg_start": {"x": 10.0, "y": 10.0},
        "leg_end": {"x": 30.0, "y": 10.0},
        "anchors": [{"x": A[0], "y": A[1]}, {"x": B[0], "y": B[1]}],
        "length_mm": 20.0,
        "straight_line_mm": 20.0,
        "wire_gauge_awg": 16,
        "bare_diameter_mm": 1.29,
        "mask_opening": True,
        "status": "full",
        "reason": "",
    }
    record.update(overrides)
    return record


def _geometry(mask_pieces, copper_pieces):
    """AttributedMaskGeometry from (kind, net, layers_geometry) tuples."""
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    objects = {}
    mask_union = None
    copper_union = None
    for index, (kind, net, layers) in enumerate(mask_pieces + copper_pieces, start=1):
        identity = f"00000000-0000-0000-0000-{index:012d}"
        margin = {side: 0.0 for side in layers if side.endswith(".Mask")}
        objects[identity] = {
            "kind": kind,
            "net": net,
            "layers_geometry": layers,
            "margin_mm": margin,
        }
        for side, shape in layers.items():
            if side.endswith(".Mask"):
                mask_union = shape if mask_union is None else mask_union.union(shape)
            else:
                copper_union = shape if copper_union is None else copper_union.union(shape)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.5",
        {},
        layers={"F.Mask": mask_union, "F.Cu": copper_union},
    )
    return AttributedMaskGeometry(exported, objects)


def straight_geometry(
    neighbour=None,
    offrun=None,
    pad_on_run=False,
    stray_via=False,
    stray_strip=False,
    beside=False,
):
    """One straight reinforced leg: strip from anchor to anchor, untented anchors."""
    track = box(10.0, 9.75, 30.0, 10.25)
    strip = box(A[0], 9.75, B[0], 10.25)
    copper = [("segment", "PWR", {"F.Cu": track})]
    mask = [
        ("gr_line", "", {"F.Mask": strip}),
        ("via", "PWR", {"F.Cu": _disk(*A, 0.4), "F.Mask": _disk(*A, 0.4)}),
        ("via", "PWR", {"F.Cu": _disk(*B, 0.4), "F.Mask": _disk(*B, 0.4)}),
    ]
    if pad_on_run:
        copper.append(
            (
                "pad:circle",
                "PWR",
                {"F.Cu": _disk(20.0, 10.0, 0.6).difference(_disk(20.0, 10.0, 0.3))},
            )
        )
    if stray_via:
        copper.append(
            ("via", "PWR", {"F.Cu": _disk(22.0, 10.6, 0.4), "F.Mask": _disk(22.0, 10.6, 0.4)})
        )
    if stray_strip:
        copper.append(("segment", "PWR", {"F.Cu": box(40.0, 39.75, 50.0, 40.25)}))
        mask.append(("gr_line", "", {"F.Mask": box(41.0, 39.75, 47.0, 40.25)}))
    if neighbour is not None:
        copper.append(("segment", "OTHER", {"F.Cu": box(15.0, 10.32, 18.0, 10.42)}))
    if offrun is not None:
        copper.append(("segment", "PWR", {"F.Cu": box(20.0, 9.5, 20.2, 10.5)}))
    if beside:
        # Same net, 0.07 mm off the strip edge: inside the clearance band but
        # not under the strip, so it is not copper the run exposes (#9419).
        copper.append(("segment", "PWR", {"F.Cu": box(20.0, 10.32, 20.2, 11.0)}))
    return _geometry(mask, copper)


def test_run_own_copper_is_info_and_opening_names_the_run():
    geometry = straight_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    assert result.passed
    assert result.measurements
    for measurement in result.measurements:
        assert measurement.disposition == "within_reinforce_run"
        assert measurement.owner_net == "PWR"
        assert measurement.owner_run == "HS_POWER"
        assert measurement.same_net is True
    severity = {v.severity for v in assessment_results(result).violations}
    assert "error" not in severity
    assert "warning" not in severity


def test_opening_label_falls_back_to_leg_endpoints():
    geometry = straight_geometry()
    record = reinforce_record(path=None, paths=[])
    result = assess_attributed_geometry(geometry, POLICY, (), [record])
    assert result.measurements
    assert {m.owner_run for m in result.measurements} == {"PWR leg (10.00,10.00)-(30.00,10.00)"}


def test_different_net_neighbour_inside_clearance_band_still_error():
    geometry = straight_geometry(neighbour=True)
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    neighbour = [m for m in result.measurements if m.conductor_net == "OTHER"]
    assert neighbour, "different-net neighbour was not measured at all"
    assert {m.disposition for m in neighbour} == {"violation"}
    assert {m.same_net for m in neighbour} == {False}
    # The opening is attributed even for the gated finding: it names the run.
    assert {m.owner_net for m in neighbour} == {"PWR"}
    assert {m.owner_run for m in neighbour} == {"HS_POWER"}
    own = [m for m in result.measurements if m.disposition == "within_reinforce_run"]
    assert own
    violation = assessment_results(result)
    severities = {
        m.disposition: v.severity
        for m, v in zip(
            result.measurements,
            _measurement_severities(result),
            strict=True,
        )
    }
    assert severities["violation"] == "error"
    assert severities["within_reinforce_run"] == "info"
    assert violation.violations


def _measurement_severities(result):
    from kicad_tools.validate.violations import DRCViolation

    return [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper" and isinstance(v, DRCViolation)
    ]


def test_finding_message_names_run_and_net_relation():
    geometry = straight_geometry(neighbour=True)
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    messages = [v.message for v in assessment_results(result).violations]
    excused = [m for m in messages if "within_reinforce_run" in m]
    assert excused and all("reinforce run HS_POWER" in m and "same-net" in m for m in excused)
    gated = [m for m in messages if "different-net" in m]
    assert gated and all("reinforce run HS_POWER" in m for m in gated)


def test_same_net_beside_the_strip_still_reported():
    geometry = straight_geometry(beside=True)
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    gated = [m for m in result.measurements if m.disposition == "violation"]
    assert gated, "same-net copper beside the strip was excused"
    assert {m.conductor_net for m in gated} == {"PWR"}
    assert {m.same_net for m in gated} == {True}
    # ...while the run's own copper on the same strip stays excused.
    assert {m.disposition for m in result.measurements} == {
        "violation",
        "within_reinforce_run",
    }
    assert not result.passed


def test_same_net_branch_under_the_strip_is_not_an_error():
    """A branch teeing off the run inside the strip width is the wire's attachment (#9419)."""
    geometry = straight_geometry(offrun=True)
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    assert result.passed
    assert {m.disposition for m in result.measurements} == {"within_reinforce_run"}


def test_strip_over_same_net_pad_on_the_run_is_excused():
    geometry = straight_geometry(pad_on_run=True)
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    pad = [m for m in result.measurements if m.conductor_kind == "pad:circle"]
    assert pad
    assert {m.disposition for m in pad} == {"within_reinforce_run"}
    assert result.passed


def test_stray_untented_via_off_the_run_is_not_excused():
    geometry = straight_geometry(stray_via=True)
    stray_uuid = next(
        identity
        for identity, item in geometry.objects.items()
        if item["kind"] == "via" and abs(item["layers_geometry"]["F.Cu"].centroid.x - 22.0) < 1e-9
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    stray = [
        m
        for m in result.measurements
        if m.conductor_uuid == stray_uuid or stray_uuid in m.opening_uuids
    ]
    assert stray
    own_measurements = [m for m in stray if stray_uuid in m.opening_uuids]
    assert {m.disposition for m in own_measurements} == {"violation"}
    # Its opening is not attributed either: no owner net, no run. The stray
    # conductor measured against the attributed strip still names that run.
    own_opening = [m for m in stray if stray_uuid in m.opening_uuids]
    assert own_opening
    assert {m.owner_run for m in own_opening} == {None}
    over_strip = [m for m in stray if m.conductor_uuid == stray_uuid]
    assert over_strip
    assert {m.owner_run for m in over_strip} == {"HS_POWER"}
    # Same-net copper the attributed strip passes over is excused (#9419).
    assert {m.disposition for m in over_strip} == {"within_reinforce_run"}


def _pad_beside_anchor_geometry(pad_net):
    """Straight leg plus an untented pad whose opening sits at anchor A's flash."""
    geometry = straight_geometry()
    pad = _disk(A[0] - 0.53, A[1], 0.5)
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry

    identity = "00000000-0000-0000-0000-0000000000ff"
    geometry.objects[identity] = {
        "kind": "pad:circle",
        "net": pad_net,
        "layers_geometry": {"F.Cu": pad, "F.Mask": pad},
        "margin_mm": {"F.Mask": 0.0},
    }
    exported = geometry.exported
    exported.layers["F.Mask"] = exported.layers["F.Mask"].union(pad)
    exported.layers["F.Cu"] = exported.layers["F.Cu"].union(pad)
    return AttributedMaskGeometry(exported, geometry.objects), identity


def test_different_net_pad_opening_near_anchor_is_not_attributed():
    """A pad opening within strip tolerance of an anchor needs the run's net (#9348).

    Via anchor flashes were net-gated; a pad-kind opening was not, so a
    different-net pad beside the anchor was attributed to the run and the
    triage metadata named the run's net as its owner.
    """
    geometry, pad_uuid = _pad_beside_anchor_geometry("OTHER")
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    own = [m for m in result.measurements if pad_uuid in m.opening_uuids]
    assert own, "the pad opening was not measured"
    assert {m.owner_run for m in own} == {None}
    assert {m.owner_net for m in own} == {"OTHER"}


def test_same_net_pad_opening_near_anchor_is_still_attributed():
    geometry, pad_uuid = _pad_beside_anchor_geometry("PWR")
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    own = [m for m in result.measurements if pad_uuid in m.opening_uuids]
    assert own, "the pad opening was not measured"
    assert {m.owner_run for m in own} == {"HS_POWER"}
    assert {m.owner_net for m in own} == {"PWR"}


def test_same_net_trace_under_unrelated_opening_not_excused():
    """A same-net trace wholly under its own cutout far from the run stays an error.

    The run's strip was never net-scoped: an opening 30 mm away is not
    continuous with either anchor flash, so it attributes to nothing and the
    trace under it keeps its measured verdict (#9315 review blocker).
    """
    geometry = straight_geometry(stray_strip=True)
    stray_uuid = next(
        identity
        for identity, item in geometry.objects.items()
        if item["kind"] == "segment"
        and abs(item["layers_geometry"]["F.Cu"].centroid.y - 40.0) < 1e-9
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    stray = [m for m in result.measurements if m.conductor_uuid == stray_uuid]
    assert stray, "same-net trace under its own unrelated opening was not measured"
    assert {m.disposition for m in stray} == {"violation"}
    # The cutout it sits under is a bare board graphic: unattributed, so no
    # owner net and no run name it.
    assert {m.owner_run for m in stray} == {None}
    assert {m.owner_net for m in stray} == {None}
    assert {m.same_net for m in stray} == {None}
    assert not result.passed


def test_bent_leg_with_several_strip_pieces():
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    seg1 = box(10.0, 9.75, 30.0, 10.25)
    seg2 = box(29.75, 10.0, 30.25, 25.0)
    piece1 = box(A[0], 9.75, 30.0, 10.25)
    piece2 = box(29.75, 10.0, 30.25, 23.0)
    anchor_far = (30.0, 23.0)
    via_a = _disk(*A, 0.4)
    via_far = _disk(*anchor_far, 0.4)
    objects = {}
    layers = {
        "F.Mask": piece1.union(piece2).union(via_a).union(via_far),
        "F.Cu": seg1.union(seg2).union(via_a).union(via_far),
    }
    for index, (kind, net, geoms) in enumerate(
        [
            ("segment", "PWR", {"F.Cu": seg1}),
            ("segment", "PWR", {"F.Cu": seg2}),
            ("gr_line", "", {"F.Mask": piece1}),
            ("gr_line", "", {"F.Mask": piece2}),
            ("via", "PWR", {"F.Cu": via_a, "F.Mask": via_a}),
            ("via", "PWR", {"F.Cu": via_far, "F.Mask": via_far}),
        ],
        start=1,
    ):
        objects[f"00000000-0000-0000-0000-{index:012d}"] = {
            "kind": kind,
            "net": net,
            "layers_geometry": geoms,
            "margin_mm": {side: 0.0 for side in geoms if side.endswith(".Mask")},
        }
    geometry = AttributedMaskGeometry(
        ExportedMaskGeometry("a" * 64, None, None, "10.0.5", {}, layers=layers), objects
    )
    record = reinforce_record(
        leg_start={"x": 10.0, "y": 10.0},
        leg_end={"x": 30.0, "y": 25.0},
        anchors=[{"x": A[0], "y": A[1]}, {"x": anchor_far[0], "y": anchor_far[1]}],
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [record])
    assert result.measurements
    for measurement in result.measurements:
        assert measurement.disposition == "within_reinforce_run", measurement
    assert result.passed


def test_b_side_strip_and_anchors():
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    track = box(10.0, 9.75, 30.0, 10.25)
    strip = box(A[0], 9.75, B[0], 10.25)
    via_a = _disk(*A, 0.4)
    via_b = _disk(*B, 0.4)
    objects = {}
    layers = {
        "B.Mask": strip.union(via_a).union(via_b),
        "B.Cu": track.union(via_a).union(via_b),
    }
    for index, (kind, net, geoms) in enumerate(
        [
            ("segment", "PWR", {"B.Cu": track}),
            ("gr_line", "", {"B.Mask": strip}),
            ("via", "PWR", {"B.Cu": via_a, "B.Mask": via_a}),
            ("via", "PWR", {"B.Cu": via_b, "B.Mask": via_b}),
        ],
        start=1,
    ):
        objects[f"00000000-0000-0000-0000-{index:012d}"] = {
            "kind": kind,
            "net": net,
            "layers_geometry": geoms,
            "margin_mm": {side: 0.0 for side in geoms if side.endswith(".Mask")},
        }
    geometry = AttributedMaskGeometry(
        ExportedMaskGeometry("a" * 64, None, None, "10.0.5", {}, layers=layers), objects
    )
    record = reinforce_record(
        layer="B.Cu",
        leg_start={"x": 10.0, "y": 10.0},
        leg_end={"x": 30.0, "y": 10.0},
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [record])
    assert result.measurements
    for measurement in result.measurements:
        assert measurement.copper_layer == "B.Cu"
        assert measurement.disposition == "within_reinforce_run"


@pytest.mark.parametrize(
    "wires",
    [
        (),
        [reinforce_record(net="OTHER")],
        [reinforce_record(layer="B.Cu")],
        [{"net": "PWR", "layer": "F.Cu"}],
    ],
)
def test_no_matching_record_keeps_today_verdict(wires):
    geometry = straight_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), wires)
    assert result.measurements
    assert {m.disposition for m in result.measurements} == {"violation"}
    assert {m.owner_run for m in result.measurements} == {None}
    # Board-level graphics carry no native net: those openings stay null
    # (an unattributed via opening still names its own net).
    graphic = [m for m in result.measurements if m.opening_kind == "gr_line"]
    assert graphic
    assert {m.owner_net for m in graphic} == {None}
    assert not result.passed


def test_check_mask_to_copper_loads_the_sidecar(tmp_path, monkeypatch):
    import kicad_tools.validate.mask_copper_geometry as geometry_module

    geometry = straight_geometry()
    monkeypatch.setattr(
        geometry_module, "inspect_attributed_mask_geometry", lambda path, **kw: geometry
    )
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    result = check_mask_to_copper(board, POLICY)
    assert {m.disposition for m in result.measurements} == {"violation"}
    sidecar = tmp_path / "board.kicad_pcb.reinforcement.json"
    sidecar.write_text(json.dumps({"version": 1, "wires": [reinforce_record()]}))
    result = check_mask_to_copper(board, POLICY)
    assert result.measurements
    assert {m.disposition for m in result.measurements} == {"within_reinforce_run"}
    assert result.passed
    # An explicit empty list means exactly that: no attribution.
    result = check_mask_to_copper(board, POLICY, reinforce_wires=[])
    assert {m.disposition for m in result.measurements} == {"violation"}


def test_assessment_round_trip_keeps_run_metadata():
    geometry = straight_geometry(neighbour=True)
    assessment = assess_attributed_geometry(geometry, POLICY, (), [reinforce_record()])
    restored = type(assessment).from_dict(assessment.to_dict())
    assert restored.measurements == assessment.measurements


# ---------------------------------------------------------------- solder lands (#11294)
#
# A hand-formed wire ends on a paste-free rectangular land (copper and mask,
# no paste) that a same-net trace passes through. Declared on the wire's sidecar
# record and verified against the native inventory, the land's own routing is
# info; undeclared, or with the declaration refuted, the ordinary error stands.

LAND = box(17.7945, 15.0, 22.2055, 17.0)  # 4.411 x 2.000 mm, 8.822 mm²
CONTROL = box(17.7945, 21.0, 22.2055, 23.0)
TERMINAL = _disk(20.0, 8.0, 1.1)
THROUGH_A = box(19.75, 12.0, 20.25, 19.0)  # PGND, passes through the land
THROUGH_B = box(19.75, 20.0, 20.25, 25.0)  # PGND, passes through the control
FOREIGN = box(13.8, 14.0, 14.2, 18.0)  # OTHER, 5 mm west of the land


def land_declaration(**overrides):
    declaration = {
        "ref": "J1",
        "pad": "2",
        "contact": [
            {"x": 17.7945, "y": 15.0},
            {"x": 22.2055, "y": 15.0},
            {"x": 22.2055, "y": 17.0},
            {"x": 17.7945, "y": 17.0},
        ],
        "tail": {"points": [{"x": 20.0, "y": 16.0}, {"x": 26.0, "y": 16.0}]},
    }
    declaration.update(overrides)
    return declaration


def land_record(declarations="default", **overrides):
    record = reinforce_record(
        net="PGND",
        path="PGND_BUS",
        paths=["PGND_BUS"],
        anchors=[{"x": 20.0, "y": 8.0}, {"x": 40.0, "y": 8.0}],
    )
    if declarations == "default":
        declarations = [land_declaration()]
    if declarations is not None:
        record["lands"] = declarations
    record.update(overrides)
    return record


def land_geometry(variant=None):
    """The land board: a plated terminal, the land, an undeclared control, routing."""
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    land_mask, land_copper, land_net = LAND, LAND, "PGND"
    land_paste = []
    foreign = FOREIGN
    extra = []
    if variant == "widen":
        land_mask = box(17.6, 14.8, 22.4, 17.2)
    elif variant == "backing":
        land_copper = box(18.0, 15.2, 22.0, 16.8)
    elif variant == "foreign_under":
        extra.append(("segment", "OTHER", {"F.Cu": box(18.5, 15.5, 19.5, 16.5)}, None, None, None))
    elif variant == "foreign_close":
        foreign = box(26.7, 14.0, 26.9, 18.0)
    elif variant == "bridge":
        extra.append(("gr_line", "", {"F.Mask": box(22.2055, 15.5, 25.0, 16.5)}, None, None, None))
    elif variant == "paste":
        land_paste = ["F.Paste"]
    elif variant == "paste_unknown":
        land_paste = None
    elif variant == "ambiguous":
        extra.append(("pad:rect", "PGND", {"F.Cu": box(40.0, 30.0, 44.0, 32.0)}, None, "J1", "2"))
    elif variant == "net_mismatch":
        land_net = "OTHER"
    elif variant == "incomplete":
        pass

    def pad(number, copper, mask, net, paste):
        return ("pad:rect", net, {"F.Cu": copper, "F.Mask": mask}, paste, "J1", number)

    pieces = [
        ("pad:circle", "PGND", {"F.Cu": TERMINAL, "F.Mask": TERMINAL}, [], "J1", "1"),
        pad("2", land_copper, land_mask, land_net, land_paste),
        pad("3", CONTROL, CONTROL, "PGND", []),
        ("segment", "PGND", {"F.Cu": THROUGH_A}, None, None, None),
        ("segment", "PGND", {"F.Cu": THROUGH_B}, None, None, None),
        ("segment", "OTHER", {"F.Cu": foreign}, None, None, None),
        *extra,
    ]
    objects = {}
    mask_union = copper_union = None
    for index, (kind, net, layers, paste, ref, number) in enumerate(pieces, start=1):
        identity = f"00000000-0000-0000-0000-{index:012d}"
        item = {
            "kind": kind,
            "net": net,
            "layers_geometry": layers,
            "margin_mm": {side: 0.0 for side in layers if side.endswith(".Mask")},
            "paste_layers": paste,
            "footprint_ref": ref,
            "pad_number": number,
            "pad_ref": f"{ref}/{number}" if ref else None,
        }
        if kind == "segment":
            item["width_mm"] = layers["F.Cu"].bounds[3] - layers["F.Cu"].bounds[1]
            if layers["F.Cu"] is THROUGH_A:
                item["endpoints_mm"] = ((20.0, 12.0), (20.0, 19.0))
                item["width_mm"] = 0.5
            elif layers["F.Cu"] is THROUGH_B:
                item["endpoints_mm"] = ((20.0, 20.0), (20.0, 25.0))
                item["width_mm"] = 0.5
            else:
                item["endpoints_mm"] = ((14.0, 14.0), (14.0, 18.0))
                item["width_mm"] = 0.4
        objects[identity] = item
        for side, shape in layers.items():
            if side.endswith(".Mask"):
                mask_union = shape if mask_union is None else mask_union.union(shape)
            else:
                copper_union = shape if copper_union is None else copper_union.union(shape)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.5",
        {},
        layers={"F.Mask": mask_union, "F.Cu": copper_union},
    )
    errors = ["F.Mask: unattributed native mask region"] if variant == "incomplete" else []
    return AttributedMaskGeometry(exported, objects, errors)


def _land_uuid(geometry, number):
    return next(
        identity for identity, item in geometry.objects.items() if item.get("pad_number") == number
    )


def _land_findings(result):
    from kicad_tools.validate.violations import DRCViolation

    return [
        v
        for v in assessment_results(result).violations
        if isinstance(v, DRCViolation) and v.rule_id == "mask_to_copper_solder_land"
    ]


def _land_audit(result):
    entries = [e for e in result.intent_audit if e.get("kind") == "solder_land"]
    assert len(entries) == 1
    return entries[0]


def test_verified_land_clears_its_routing_and_reports_evidence():
    geometry = land_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), [land_record()])
    assert result.coverage == "complete"
    land_uuid, control_uuid = _land_uuid(geometry, "2"), _land_uuid(geometry, "3")
    on_land = [m for m in result.measurements if land_uuid in m.opening_uuids]
    on_control = [m for m in result.measurements if control_uuid in m.opening_uuids]
    # The trace through the land is measured and kept, as info naming both.
    assert len(on_land) == 1
    assert on_land[0].disposition == "within_solder_land"
    assert on_land[0].relation == "overlap"
    assert on_land[0].exposed_area_mm2 == pytest.approx(1.0, abs=1e-9)
    assert on_land[0].same_net is True
    assert on_land[0].owner_land == "pad:J1/2"
    assert on_land[0].owner_run == "PGND_BUS"
    # The undeclared control on the same board keeps its ordinary error.
    assert len(on_control) == 1
    assert on_control[0].disposition == "violation"
    assert on_control[0].owner_land is None
    assert not result.passed
    audit = _land_audit(result)
    assert audit["accepted"] is True
    assert audit["land"] == "pad:J1/2"
    assert audit["opening_area_mm2"] == pytest.approx(8.822, abs=1e-6)
    assert audit["unsupported_area_mm2"] == pytest.approx(0.0, abs=1e-9)
    # From the tail's swept envelope (its west cap at 20 - 1.29 / 2) to the
    # foreign trace 5 mm west of the land.
    assert audit["foreign_copper_clearance_mm"] == pytest.approx(20.0 - 0.645 - 14.2, abs=1e-9)
    assert audit["mask_web_mm"] == pytest.approx(4.0, abs=1e-9)
    assert audit["paste_free"] is True
    assert audit["tail_on_land"] is True
    assert audit["foreign_copper_band"] == "ok"
    severities = {v.rule_id: v.severity for v in assessment_results(result).violations}
    assert severities["mask_to_copper_solder_land"] == "info"
    message = _land_findings(result)[0].message
    assert "Solder land pad:J1/2 (reinforce run PGND_BUS) verified" in message
    assert "opening 8.822 mm² within the declared contact" in message
    assert "unsupported 0 mm²" in message
    assert "foreign copper clearance 5.155 mm from the wire envelope" in message
    assert "mask web 4 mm" in message
    assert "paste-free" in message and "tail on land" in message
    land_message = _measurement_severities(result)
    assert [v.severity for v in land_message] == ["info", "error"]
    assert "solder land pad:J1/2" in land_message[0].message
    assert "reinforce run PGND_BUS" in land_message[0].message
    assert "solder land" not in land_message[1].message


def test_removing_the_declaration_restores_the_ordinary_error():
    geometry = land_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), [land_record(None)])
    land_uuid = _land_uuid(geometry, "2")
    on_land = [m for m in result.measurements if land_uuid in m.opening_uuids]
    assert len(on_land) == 1
    assert on_land[0].disposition == "violation"
    assert on_land[0].exposed_beyond_owner_mm2 == pytest.approx(0.0, abs=1e-9)
    assert on_land[0].beside_owner_excess_mm2 > 0
    assert on_land[0].within_own_pad_failed_condition == 4
    assert on_land[0].owner_land is None
    assert not any(e.get("kind") == "solder_land" for e in result.intent_audit)
    assert not _land_findings(result)


@pytest.mark.parametrize(
    "variant,physical,reason_fragment",
    [
        ("widen", True, "exceeds its declared contact"),
        ("backing", True, "beyond its same-net copper backing"),
        ("foreign_under", True, "exposes copper not on net PGND"),
        ("foreign_close", True, "under the 0.1 mm clearance"),
        ("bridge", True, "bridged to another opening"),
        ("paste", True, "paste layer F.Paste is authored on the contact"),
        ("paste_unknown", False, "paste evidence unavailable"),
        ("ambiguous", False, "ambiguous"),
        ("net_mismatch", False, "is on net OTHER"),
        ("incomplete", False, "coverage is incomplete"),
    ],
)
def test_refuted_declaration_clears_nothing_and_reports_why(variant, physical, reason_fragment):
    geometry = land_geometry(variant)
    result = assess_attributed_geometry(geometry, POLICY, (), [land_record()])
    land_uuid = _land_uuid(geometry, "2")
    on_land = [m for m in result.measurements if land_uuid in m.opening_uuids]
    assert on_land, "the land's routing was not measured"
    assert all(m.disposition != "within_solder_land" for m in on_land)
    assert all(m.owner_land is None for m in on_land)
    assert all(m.disposition == "violation" for m in on_land)
    audit = _land_audit(result)
    assert audit["accepted"] is False
    assert audit["physical_defect"] is physical
    assert reason_fragment in audit["reason"]
    (finding,) = _land_findings(result)
    assert finding.severity == ("error" if physical else "warning")
    assert finding.message.startswith(
        f"Declared solder land {audit['land']} (reinforce run PGND_BUS) not verified: "
    )
    assert "its ordinary mask_to_copper findings stand" in finding.message
    assert finding.items == ((land_uuid,) if audit["pad_uuid"] else ())
    assert not result.passed


def test_refuted_declaration_evidence_records_what_was_measured():
    geometry = land_geometry("widen")
    audit = _land_audit(assess_attributed_geometry(geometry, POLICY, (), [land_record()]))
    assert audit["opening_area_mm2"] == pytest.approx(4.8 * 2.4, abs=1e-6)
    assert audit["unsupported_area_mm2"] is None
    geometry = land_geometry("backing")
    audit = _land_audit(assess_attributed_geometry(geometry, POLICY, (), [land_record()]))
    # Backed by the shrunken land (4.0 x 1.6) plus the trace's 0.5 mm strip
    # through it (0.5 x 2.0, overlapping the land by 0.5 x 1.6).
    assert audit["unsupported_area_mm2"] == pytest.approx(8.822 - 6.4 - 1.0 + 0.8, abs=1e-6)
    geometry = land_geometry("foreign_close")
    audit = _land_audit(assess_attributed_geometry(geometry, POLICY, (), [land_record()]))
    assert audit["foreign_copper_clearance_mm"] == pytest.approx(26.7 - 26.645, abs=1e-9)
    assert audit["foreign_copper_band"] == "violation"
    geometry = land_geometry("bridge")
    audit = _land_audit(assess_attributed_geometry(geometry, POLICY, (), [land_record()]))
    assert audit["mask_web_mm"] == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize(
    "declaration,reason_fragment",
    [
        (land_declaration(ref="J9"), "no native pad J9/2"),
        (land_declaration(side="B"), "declares side 'B'"),
        (
            land_declaration(tail={"points": [{"x": 30.0, "y": 16.0}, {"x": 34.0, "y": 16.0}]}),
            "does not terminate",
        ),
        (
            land_declaration(contact=[{"x": 17.7945, "y": 15.0}, {"x": 22.2055, "y": 17.0}]),
            "not a valid polygon",
        ),
        (
            {"ref": "J1", "pad": "2", "contact": land_declaration()["contact"]},
            "not a polyline",
        ),
        ({"ref": "J1"}, "names no footprint reference or pad number"),
        ("not an object", "not a JSON object"),
    ],
)
def test_declaration_that_does_not_hold_is_a_warning(declaration, reason_fragment):
    geometry = land_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), [land_record([declaration])])
    audit = _land_audit(result)
    assert audit["accepted"] is False
    assert audit["physical_defect"] is False
    assert reason_fragment in audit["reason"]
    (finding,) = _land_findings(result)
    assert finding.severity == "warning"


def test_face_mismatch_against_the_record_layer_is_a_warning():
    geometry = land_geometry()
    record = land_record(layer="B.Cu")
    result = assess_attributed_geometry(geometry, POLICY, (), [record])
    audit = _land_audit(result)
    assert audit["accepted"] is False
    assert "plots no mask material on B.Mask" in audit["reason"]


def test_tail_width_falls_back_to_the_record_then_the_gauge():
    geometry = land_geometry()
    narrow = land_declaration(tail={"points": [{"x": 20.0, "y": 16.0}, {"x": 26.0, "y": 26.0}]})
    record = land_record([narrow], bare_diameter_mm=1.29, wire_gauge_awg=16)
    # A 1.29 mm tail ending 10 mm north of the foreign trace verifies.
    assert _land_audit(assess_attributed_geometry(geometry, POLICY, (), [record]))["accepted"]
    # With no width to be had, the land is not verified.
    record = land_record([narrow], bare_diameter_mm=None, wire_gauge_awg=None)
    audit = _land_audit(assess_attributed_geometry(geometry, POLICY, (), [record]))
    assert audit["accepted"] is False
    assert "tail width unavailable" in audit["reason"]


def test_foreign_copper_in_the_warning_band_verifies_with_a_warning():
    geometry = land_geometry()
    # Envelope reaches x = 26.645; 0.12 mm east of it is inside the 0.15 mm
    # warning clearance of POLICY but beyond its 0.1 mm clearance.
    geometry.objects["00000000-0000-0000-0000-0000000000ff"] = {
        "kind": "segment",
        "net": "OTHER",
        "layers_geometry": {"F.Cu": box(26.765, 14.0, 26.9, 18.0)},
        "margin_mm": {},
    }
    geometry.exported.layers["F.Cu"] = geometry.exported.layers["F.Cu"].union(
        box(26.765, 14.0, 26.9, 18.0)
    )
    from kicad_tools.validate.mask_copper import MaskCopperPolicy

    policy = MaskCopperPolicy(0.1, "order", "process", "rev", warning_clearance_mm=0.15)
    result = assess_attributed_geometry(geometry, policy, (), [land_record()])
    audit = _land_audit(result)
    assert audit["accepted"] is True
    assert audit["foreign_copper_band"] == "warning"
    (finding,) = _land_findings(result)
    assert finding.severity == "warning"
    assert "(within the warning clearance)" in finding.message


def test_foreign_copper_inside_the_construction_budget_refutes_without_calling_it_under():
    geometry = land_geometry()
    # Envelope reaches x = 26.645; 2 nm above the 0.1 mm clearance is inside
    # the 4 nm construction budget (zero native error here), so ``uncertain``.
    geometry.objects["00000000-0000-0000-0000-0000000000ff"] = {
        "kind": "segment",
        "net": "OTHER",
        "layers_geometry": {"F.Cu": box(26.745002, 14.0, 26.9, 18.0)},
        "margin_mm": {},
    }
    geometry.exported.layers["F.Cu"] = geometry.exported.layers["F.Cu"].union(
        box(26.745002, 14.0, 26.9, 18.0)
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [land_record()])
    audit = _land_audit(result)
    assert audit["accepted"] is False
    assert audit["physical_defect"] is True
    assert audit["foreign_copper_band"] == "uncertain"
    assert audit["foreign_copper_clearance_mm"] > POLICY.clearance_mm
    assert audit["foreign_copper_clearance_mm"] == pytest.approx(0.100002, abs=1e-9)
    assert "0.100002 mm from copper not on net PGND" in audit["reason"]
    assert "within the construction budget of the 0.1 mm clearance" in audit["reason"]
    assert "under the 0.1 mm clearance" not in audit["reason"]
    (finding,) = _land_findings(result)
    assert finding.severity == "error"
    assert not result.passed


def test_land_audit_round_trips_with_the_assessment():
    geometry = land_geometry()
    assessment = assess_attributed_geometry(geometry, POLICY, (), [land_record()])
    restored = type(assessment).from_dict(assessment.to_dict())
    assert restored.measurements == assessment.measurements
    assert restored.intent_audit == assessment.intent_audit
    assert restored.measurements[0].owner_land == "pad:J1/2"


# ------------------------------------------------- surface strips (#11472)
#
# Q2B/3 and Q2A/3 are two occupied through-hole lands of one net (SRC_NEG)
# joined on the back by two same-net segments; a 1.4 mm B.Mask ``gr_line`` runs
# from one pad centre to the other. Without a declaration the strip's own
# opening reports four errors (both pads and both segments); a verified
# ``surface_strips`` entry turns exactly those into ``within_surface_strip``.

STRIP_UUID = "72aa04a6-05d0-4a28-beef-27e9b3a63731"
PAD_B, PAD_A = (10.0, 20.0), (27.0, 20.0)


def strip_declaration(**overrides):
    declaration = {
        "layer": "B.Mask",
        "graphic_uuid": STRIP_UUID,
        "pads": [{"ref": "Q2B", "pad": "3"}, {"ref": "Q2A", "pad": "3"}],
    }
    declaration.update(overrides)
    return declaration


def strip_geometry(variant=None):
    """The Rev E shape: two occupied lands, two backing segments, one mask strip."""
    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    strip = box(10.0, 19.3, 27.0, 20.7)
    net_a = net_b = "SRC_NEG"
    segments = [box(10.0, 19.25, 18.5, 20.75), box(18.5, 19.25, 27.0, 20.75)]
    extra = []
    errors = []
    if variant == "widen":
        strip = box(10.0, 18.8, 27.0, 21.2)
    elif variant == "shift":
        strip = box(14.0, 19.3, 27.0, 20.7)
    elif variant == "disconnect":
        segments = [box(10.0, 19.25, 17.0, 20.75), box(20.0, 19.25, 27.0, 20.75)]
    elif variant == "foreign_under":
        extra.append(("segment", "OTHER", {"B.Cu": box(14.0, 19.5, 15.0, 20.5)}, None, None))
    elif variant == "foreign_beside":
        extra.append(("segment", "OTHER", {"B.Cu": box(14.0, 20.78, 16.0, 21.4)}, None, None))
    elif variant == "bridge":
        third = _disk(18.5, 21.5, 1.0)
        extra.append(
            (
                "pad:circle",
                "OTHER",
                {"B.Cu": _disk(18.5, 21.5, 0.6), "B.Mask": third},
                "Q9",
                "1",
            )
        )
    elif variant == "net_mismatch":
        net_a = "OTHER"
    elif variant == "unnamed":
        net_a = ""
        net_b = ""
    elif variant == "ambiguous":
        extra.append(("pad:circle", "SRC_NEG", {"B.Cu": _disk(40.0, 40.0, 1.0)}, "Q2A", "3"))
    elif variant == "incomplete":
        errors = ["B.Mask: unattributed native mask region"]
    elif variant == "own_pad_pass_through":
        extra.append(("segment", "SRC_NEG", {"B.Cu": box(9.9, 14.0, 10.1, 26.0)}, None, None))
    pieces = [
        (
            "pad:circle",
            net_b,
            {"B.Cu": _disk(*PAD_B, 1.5), "B.Mask": _disk(*PAD_B, 1.6)},
            "Q2B",
            "3",
        ),
        (
            "pad:circle",
            net_a,
            {"B.Cu": _disk(*PAD_A, 1.5), "B.Mask": _disk(*PAD_A, 1.6)},
            "Q2A",
            "3",
        ),
        *[("segment", "SRC_NEG", {"B.Cu": seg}, None, None) for seg in segments],
        *extra,
    ]
    objects = {}
    mask_union = copper_union = None
    # The strip is object 100 so its UUID is declared separately from the pads.
    entries = [("gr_line", "", {"B.Mask": strip}, None, None, STRIP_UUID)]
    for index, (kind, net, layers, ref, number) in enumerate(pieces, start=1):
        entries.append((kind, net, layers, ref, number, f"00000000-0000-0000-0000-{index:012d}"))
    for kind, net, layers, ref, number, identity in entries:
        objects[identity] = {
            "kind": kind,
            "net": net,
            "layers_geometry": layers,
            "margin_mm": {side: 0.0 for side in layers if side.endswith(".Mask")},
            "paste_layers": [],
            "footprint_ref": ref,
            "pad_number": number,
            "pad_ref": f"{ref}/{number}" if ref else None,
            "parent_uuid": "fp-uuid" if ref else "",
        }
        for side, shape in layers.items():
            if side.endswith(".Mask"):
                mask_union = shape if mask_union is None else mask_union.union(shape)
            else:
                copper_union = shape if copper_union is None else copper_union.union(shape)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.5",
        {},
        layers={"B.Mask": mask_union, "B.Cu": copper_union},
    )
    return AttributedMaskGeometry(exported, objects, errors)


def _strip_ids(geometry, number="3"):
    return [i for i, item in geometry.objects.items() if item.get("pad_number") == number]


def _strip_audit(result):
    entries = [e for e in result.intent_audit if e.get("kind") == "surface_strip"]
    assert len(entries) == 1, result.intent_audit
    return entries[0]


def _strip_findings(result):
    return [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper_surface_strip"
    ]


def _on_strip(result):
    return [m for m in result.measurements if m.opening_uuids == (STRIP_UUID,)]


def _assess_strip(variant=None, strips="default"):
    geometry = strip_geometry(variant)
    declared = [strip_declaration()] if strips == "default" else strips
    return geometry, assess_attributed_geometry(geometry, POLICY, (), [], declared)


def test_undeclared_strip_reports_four_errors():
    geometry, result = _assess_strip(strips=None)
    on_strip = _on_strip(result)
    assert sorted(m.conductor_kind for m in on_strip) == [
        "pad:circle",
        "pad:circle",
        "segment",
        "segment",
    ]
    assert all(m.disposition == "violation" for m in on_strip)
    assert not any(e.get("kind") == "surface_strip" for e in result.intent_audit)
    assert not _strip_findings(result)


def test_verified_strip_turns_its_four_errors_into_info_evidence():
    geometry, result = _assess_strip()
    assert result.coverage == "complete"
    on_strip = _on_strip(result)
    assert len(on_strip) == 4
    assert all(m.disposition == "within_surface_strip" for m in on_strip)
    assert all(m.relation == "overlap" and m.same_net is True for m in on_strip)
    assert all(m.owner_strip == f"strip:{STRIP_UUID[:8]}" for m in on_strip)
    assert all(m.owner_nets == ("SRC_NEG",) for m in on_strip)
    audit = _strip_audit(result)
    assert audit["accepted"] is True
    assert audit["pads"] == ["pad:Q2B/3", "pad:Q2A/3"]
    assert audit["net"] == "SRC_NEG"
    assert audit["unsupported_area_mm2"] == pytest.approx(0.0, abs=1e-9)
    (finding,) = _strip_findings(result)
    assert finding.severity == "info"
    assert "verified between pad:Q2B/3 and pad:Q2A/3 on net SRC_NEG" in finding.message
    assert "unsupported 0 mm²" in finding.message
    assert "no wire-anchor or ampacity credit" in finding.message
    strip_errors = [
        v
        for v in assessment_results(result).violations
        if v.rule_id == "mask_to_copper" and v.severity == "error" and STRIP_UUID in v.items
    ]
    assert not strip_errors
    assert any(
        "surface strip strip:72aa04a6" in v.message for v in assessment_results(result).violations
    )


def test_verified_strip_leaves_the_pads_own_openings_unchanged():
    undeclared = _assess_strip("own_pad_pass_through", strips=None)[1]
    declared = _assess_strip("own_pad_pass_through")[1]
    assert _strip_audit(declared)["accepted"] is True

    def own(result):
        return [
            (m.opening_uuids, m.conductor_uuid, m.disposition, m.owner_strip)
            for m in result.measurements
            if m.opening_uuids != (STRIP_UUID,)
        ]

    assert own(declared) == own(undeclared)
    assert all(owner_strip is None for *_, owner_strip in own(declared))
    assert any(disposition == "violation" for _, _, disposition, _ in own(declared))


@pytest.mark.parametrize(
    "variant,physical,reason_fragment",
    [
        ("foreign_under", True, "exposes copper not on net SRC_NEG"),
        ("widen", True, "extends beyond its same-net copper backing"),
        ("shift", True, "does not join pad:Q2B/3"),
        ("bridge", True, "bridged to a third mask opening"),
        ("disconnect", True, "does not connect pad:Q2B/3 to pad:Q2A/3 continuously"),
        ("net_mismatch", False, "pads are on SRC_NEG and OTHER"),
        ("unnamed", False, "pads are on no named net"),
        ("ambiguous", False, "pad pad:Q2A/3 is ambiguous"),
        ("incomplete", False, "coverage is incomplete"),
    ],
)
def test_refuted_strip_clears_nothing_and_reports_why(variant, physical, reason_fragment):
    geometry, result = _assess_strip(variant)
    audit = _strip_audit(result)
    assert audit["accepted"] is False, audit
    assert audit["physical_defect"] is physical
    assert reason_fragment in audit["reason"]
    on_strip = _on_strip(result)
    assert on_strip
    assert all(m.disposition != "within_surface_strip" for m in on_strip)
    assert all(m.owner_strip is None for m in on_strip)
    (finding,) = _strip_findings(result)
    assert finding.severity == ("error" if physical else "warning")
    assert "its ordinary mask_to_copper findings stand" in finding.message


def test_foreign_copper_beside_a_verified_strip_keeps_its_verdict():
    geometry, result = _assess_strip("foreign_beside")
    assert _strip_audit(result)["accepted"] is True
    foreign = [m for m in _on_strip(result) if m.conductor_net == "OTHER"]
    assert len(foreign) == 1
    assert foreign[0].disposition == "violation"
    assert foreign[0].same_net is False
    assert foreign[0].owner_strip == f"strip:{STRIP_UUID[:8]}"
    assert sum(m.disposition == "within_surface_strip" for m in _on_strip(result)) == 4


@pytest.mark.parametrize(
    "declaration,reason_fragment",
    [
        ("not an object", "is not a JSON object"),
        (strip_declaration(layer="F.Cu"), "is not F.Mask or B.Mask"),
        (strip_declaration(graphic_uuid=None), "names no graphic_uuid"),
        (strip_declaration(pads=[{"ref": "Q2B", "pad": "3"}]), "exactly two distinct pads"),
        (
            strip_declaration(pads=[{"ref": "Q2B", "pad": "3"}, {"ref": "Q2B", "pad": 3}]),
            "exactly two distinct pads",
        ),
        (strip_declaration(pads=[{"ref": "Q2B"}, {"ref": "Q2A", "pad": "3"}]), "exactly two"),
        (strip_declaration(graphic_uuid="dead-beef"), "no native graphic dead-beef"),
        (
            strip_declaration(pads=[{"ref": "Q2B", "pad": "3"}, {"ref": "Q9", "pad": "3"}]),
            "no native pad pad:Q9/3",
        ),
    ],
)
def test_strip_declaration_that_does_not_hold_is_a_warning(declaration, reason_fragment):
    geometry, result = _assess_strip(strips=[declaration])
    audit = _strip_audit(result)
    assert audit["accepted"] is False
    assert audit["physical_defect"] is False
    assert reason_fragment in audit["reason"]
    assert all(m.disposition == "violation" for m in _on_strip(result))
    (finding,) = _strip_findings(result)
    assert finding.severity == "warning"


def test_graphic_declared_twice_is_a_conflict_and_clears_nothing():
    geometry, result = _assess_strip(strips=[strip_declaration(), strip_declaration()])
    audits = [e for e in result.intent_audit if e.get("kind") == "surface_strip"]
    assert len(audits) == 2
    assert all("conflicting declarations" in e["reason"] for e in audits)
    assert all(m.disposition == "violation" for m in _on_strip(result))
    assert [f.severity for f in _strip_findings(result)] == ["warning", "warning"]


def test_text_or_footprint_graphic_cannot_be_a_strip():
    geometry = strip_geometry()
    geometry.objects[STRIP_UUID]["kind"] = "gr_text"
    result = assess_attributed_geometry(geometry, POLICY, (), [], [strip_declaration()])
    assert "not a board-level mask graphic" in _strip_audit(result)["reason"]
    geometry = strip_geometry()
    geometry.objects[STRIP_UUID]["parent_uuid"] = "some-footprint"
    result = assess_attributed_geometry(geometry, POLICY, (), [], [strip_declaration()])
    assert "not a board-level mask graphic" in _strip_audit(result)["reason"]


def test_strip_attributed_to_a_reinforce_run_is_refused():
    geometry = strip_geometry()
    record = reinforce_record(
        net="SRC_NEG",
        layer="B.Cu",
        leg_start={"x": 10.0, "y": 20.0},
        leg_end={"x": 27.0, "y": 20.0},
        anchors=[{"x": 10.0, "y": 20.0}, {"x": 27.0, "y": 20.0}],
    )
    result = assess_attributed_geometry(geometry, POLICY, (), [record], [strip_declaration()])
    audit = _strip_audit(result)
    assert audit["accepted"] is False
    assert "already attributed to reinforce run" in audit["reason"]
    assert audit["physical_defect"] is False
    assert all(m.disposition != "within_surface_strip" for m in result.measurements)
    assert all(m.owner_strip is None for m in result.measurements)
    (finding,) = _strip_findings(result)
    assert finding.severity == "warning"


def test_strip_audit_round_trips_with_the_assessment():
    from kicad_tools.validate.mask_copper import MaskCopperAssessment

    geometry, result = _assess_strip()
    loaded = MaskCopperAssessment.from_dict(json.loads(json.dumps(result.to_dict())))
    assert [m.disposition for m in loaded.measurements] == [
        m.disposition for m in result.measurements
    ]
    assert any(m.owner_strip for m in loaded.measurements)
    assert _strip_audit(loaded)["accepted"] is True


def test_surface_strip_confers_no_wire_record():
    from kicad_tools.pcb.reinforcement_sidecar import load_surface_strips_if_present

    # A strip is not a wire record, so passing it as ``reinforce_wires`` finds nothing.
    geometry = strip_geometry()
    result = assess_attributed_geometry(geometry, POLICY, (), [strip_declaration()], [])
    assert all(m.owner_run is None for m in result.measurements)
    assert not any(e.get("kind") == "surface_strip" for e in result.intent_audit)
    assert callable(load_surface_strips_if_present)


def test_check_mask_to_copper_loads_surface_strips_from_the_sidecar(tmp_path, monkeypatch):
    from kicad_tools.validate import mask_copper

    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    (tmp_path / "board.kicad_pcb.reinforcement.json").write_text(
        json.dumps({"version": 1, "wires": [], "surface_strips": [strip_declaration()]})
    )
    seen = {}

    def fake_assess(geometry, policy, intents, reinforce_wires, surface_strips):
        seen["wires"], seen["strips"] = reinforce_wires, surface_strips
        return mask_copper.MaskCopperAssessment(coverage="incomplete")

    import kicad_tools.validate.mask_copper_geometry as geometry_module

    monkeypatch.setattr(geometry_module, "inspect_attributed_mask_geometry", lambda *a, **k: None)
    monkeypatch.setattr(mask_copper, "assess_attributed_geometry", fake_assess)
    mask_copper.check_mask_to_copper(board, POLICY)
    assert seen["wires"] == []
    assert seen["strips"] == [strip_declaration()]
