"""Physical wire tails at native plated terminals and paste-free surface laps (#11293)."""

from __future__ import annotations

from copy import deepcopy

import pytest

from kicad_tools.pcb.reinforcement_sidecar import (
    check_wire_records,
    merge_wires,
    translate_sidecar_wires,
)
from kicad_tools.router.current_paths import CurrentPathSpec, PathEndpoint
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.reinforcement_courtyard import ReinforcementCourtyardRule
from tests.test_reinforcement_courtyard import NET, _rules, _spec


def point(x, y):
    return {"x": x, "y": y}


# The bent front tail runs 6 mm east of its terminal, then turns 8 mm north.
# The drop is deep enough that a straight line between the tail's endpoints
# misses a courtyard centred on the elbow by more than a millimetre.
BEND = (6, 8)


def board_and_wire(
    tmp_path,
    *,
    obstacle_x=125,
    obstacle_y=95,
    mask_strip=False,
    land_layers='"F.Cu" "F.Mask"',
    bore=2,
    bend=None,
    contact_shape="circle",
    contact_size="3.2 3.2",
):
    # A continuous back run joins two plated posts. On the front, routed
    # copper runs south to the loads and the formed wire ends extend east.
    def fp(ref, x, y, pads="", body=""):
        return f'(footprint "test:{ref}" (layer "F.Cu") (at {x} {y}) (property "Reference" "{ref}") {pads} {body})'

    def contact(n, x, net=NET):
        return f'(pad "{n}" thru_hole {contact_shape} (at {x} 0) (size {contact_size}) (drill {bore}) (layers "*.Cu" "*.Mask") (net 1 "{net}"))'

    def land(n, x, y=0):
        return f'(pad "{n}" smd rect (at {x} {y}) (size 4.4 2.2) (layers {land_layers}) (net 1 "{NET}"))'

    def trace(layer, x1, y1, x2, y2):
        return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 2) (layer "{layer}") (net 1))'

    anchors = [point(125, 85), point(155, 85)]

    def front_tail(i):
        # The declared polyline of front tail i and its lap, relative to WR1.
        # With bend=(reach, drop) the first tail turns north at reach and the
        # lap is reseated across the vertical leg, the toe 0.3 mm past it.
        p = anchors[i]
        if i == 0 and bend:
            reach, drop = bend
            path = [p, point(p["x"] + reach, p["y"]), point(p["x"] + reach, p["y"] - drop)]
            return path, (reach, -drop + 0.8)
        return [p, point(p["x"] + 10.6, p["y"])], (p["x"] - 125 + 8.1, 0)

    tails = [front_tail(i) for i in range(2)]
    outline = '(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))'
    items = [
        fp(
            "WR1",
            125,
            85,
            contact(1, 0) + contact(2, 30) + land(3, *tails[0][1]) + land(4, *tails[1][1]),
        ),
        fp("J1", 125, 100, contact(1, 0)),
        fp("J2", 155, 100, contact(1, 0)),
        fp("C1", obstacle_x, obstacle_y, body=outline),
        fp("C2", 155, 95, body=outline),
        trace("B.Cu", 125, 85, 155, 85),
    ]
    for x, (path, _) in zip((125, 155), tails, strict=True):
        items.append(trace("F.Cu", x, 85, x, 100))
        items.extend(
            trace("F.Cu", a["x"], a["y"], b["x"], b["y"])
            for a, b in zip(path, path[1:], strict=False)
        )
    if mask_strip:
        items.append(
            '(gr_line (start 125 86) (end 125 99) (stroke (width 1.6) (type solid)) (layer "F.Mask"))'
        )
    p = tmp_path / "formed.kicad_pcb"
    p.write_text(
        "(kicad_pcb (version 20241229) (generator pcbnew) (general (thickness 1.6))"
        '(layers (0 "F.Cu" signal) (2 "In1.Cu" power) (4 "In2.Cu" power) (31 "B.Cu" signal)'
        '(38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user) (47 "F.CrtYd" user))'
        f'(net 0 "") (net 1 "{NET}")'
        '(gr_rect (start 110 70) (end 180 110) (stroke (width 0.05) (type solid)) (fill none) (layer "Edge.Cuts"))'
        + "".join(items)
        + ")"
    )
    wire = {
        "net": NET,
        "layer": "B.Cu",
        "status": "full",
        "wire_gauge_awg": 14,
        "leg_start": anchors[0],
        "leg_end": anchors[1],
        "anchors": anchors,
        "formed_tails": [
            {
                "layer": "F.Cu",
                "terminal": {"ref": "WR1", "pad": str(i)},
                "land": {"ref": "WR1", "pad": str(i + 2)},
                "polyline": path,
            }
            for i, (path, _) in enumerate(tails, 1)
        ],
    }
    return PCB.load(p), wire


def messages(pcb, wire, specs=True):
    if isinstance(specs, bool):
        specs = [_spec()] if specs else []
    rule = ReinforcementCourtyardRule(specs=list(specs), wires=[wire])
    return [v.message for v in rule.check(pcb, _rules())]


def _leg_start_offset(tmp_path, dy):
    # Move only the southward F.Cu trace start off the WR1.1 pad centre.
    path = tmp_path / "formed.kicad_pcb"
    path.write_text(
        path.read_text().replace(
            "(segment (start 125 85) (end 125 100)",
            f"(segment (start 125 {85 + dy}) (end 125 100)",
        )
    )
    return PCB.load(path)


def _extend_board(tmp_path, *items):
    path = tmp_path / "formed.kicad_pcb"
    path.write_text(path.read_text().rstrip()[:-1] + "".join(items) + ")")
    return PCB.load(path)


def _post(ref, x, y):
    return (
        f'(footprint "test:{ref}" (layer "F.Cu") (at {x} {y}) (property "Reference" "{ref}") '
        f'(pad "1" thru_hole circle (at 0 0) (size 0.4 0.4) (drill 0.2) (layers "*.Cu" "*.Mask") (net 1 "{NET}")))'
    )


def _obstacle(ref, x, y):
    return (
        f'(footprint "test:{ref}" (layer "F.Cu") (at {x} {y}) (property "Reference" "{ref}") '
        '(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd")))'
    )


def _trace(x1, y1, x2, y2):
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 1) (layer "F.Cu") (net 1))'


def _spec_between(source, sink):
    return CurrentPathSpec(
        name="SECOND",
        net_name=NET,
        source=PathEndpoint(*source),
        sink=PathEndpoint(*sink),
        continuous_a=10.0,
        reinforcement_eligible=True,
    )


def test_formed_wire_bounds_only_its_surface_tails(tmp_path):
    pcb, wire = board_and_wire(tmp_path)
    assert pcb.board_origin == (110, 70)
    legacy = {k: v for k, v in wire.items() if k != "formed_tails"}
    assert all(any(ref in msg for msg in messages(pcb, legacy)) for ref in ("C1", "C2"))
    assert messages(pcb, wire) == []
    wire["formed_tails"].pop()
    remaining = messages(pcb, wire)
    assert any("C2" in msg for msg in remaining)
    assert not any("C1" in msg for msg in remaining)


def test_valid_bent_tail_is_verified_as_a_path(tmp_path):
    pcb, wire = board_and_wire(tmp_path, bend=BEND)
    assert wire["formed_tails"][0]["polyline"] == [point(125, 85), point(131, 85), point(131, 77)]
    assert messages(pcb, wire) == []


def test_bent_tail_elbow_crossing_a_courtyard_is_flagged(tmp_path):
    # C1 sits on the elbow; neither endpoint of the tail is anywhere near it.
    pcb, wire = board_and_wire(tmp_path, bend=BEND, obstacle_x=131, obstacle_y=85)
    findings = messages(pcb, wire)
    assert any("courtyard of C1" in msg and "[run]" in msg for msg in findings)
    assert not any("[end hole]" in msg for msg in findings)


@pytest.mark.parametrize("offset", [0.001, 0.02, 0.5])
def test_leg_ending_inside_the_terminal_pad_is_bounded_by_its_tail(tmp_path, offset):
    pcb, wire = board_and_wire(tmp_path)
    pcb = _leg_start_offset(tmp_path, offset)
    legacy = {k: v for k, v in wire.items() if k != "formed_tails"}
    assert any("courtyard of C1" in msg for msg in messages(pcb, legacy))
    assert messages(pcb, wire) == []


def test_leg_outside_the_terminal_pad_copper_keeps_its_courtyard_check(tmp_path):
    pcb, wire = board_and_wire(tmp_path)
    # J3.1 sits 1.9 mm from the WR1.1 centre, 0.3 mm outside its 1.6 mm copper.
    pcb = _extend_board(
        tmp_path,
        _post("J3", 125, 83.1),
        _post("J4", 125, 78),
        _obstacle("C3", 125, 80.5),
        _trace(125, 83.1, 125, 78),
    )
    found = messages(pcb, wire, [_spec(), _spec_between(("J3", "1"), ("J4", "1"))])
    assert not any("C1" in msg for msg in found)
    assert found and all("courtyard of C3" in msg for msg in found)


def test_leg_beyond_a_rect_terminal_pad_narrow_axis_keeps_its_courtyard_check(tmp_path):
    # WR1.1 is 4 x 3 mm: J3.1 is 1.8 mm from its centre -- inside the 2 mm
    # circumscribed radius, outside the pad's own 1.5 mm half-height.
    pcb, wire = board_and_wire(tmp_path, contact_shape="rect", contact_size="4 3")
    pcb = _extend_board(
        tmp_path,
        _post("J3", 125, 83.2),
        _post("J4", 125, 78),
        _obstacle("C3", 125, 80.6),
        _trace(125, 83.2, 125, 78),
    )
    found = messages(pcb, wire, [_spec(), _spec_between(("J3", "1"), ("J4", "1"))])
    assert not any("C1" in msg for msg in found)
    assert found and all("courtyard of C3" in msg for msg in found)


@pytest.mark.parametrize("offset", [0.0, 0.5])
def test_two_legs_inside_the_terminal_pad_are_not_bounded(tmp_path, offset):
    pcb, wire = board_and_wire(tmp_path)
    pcb = _leg_start_offset(tmp_path, offset)
    pcb = _extend_board(tmp_path, _post("J3", 125, 78), _trace(125, 84.5, 125, 78))
    found = messages(pcb, wire, [_spec(), _spec_between(("J3", "1"), ("J2", "1"))])
    assert any("courtyard of C1" in msg for msg in found)
    assert not any("C2" in msg for msg in found)


def test_real_courtyard_and_mask_strip_still_block(tmp_path):
    pcb, wire = board_and_wire(tmp_path, obstacle_y=87.5)
    for specs in (True, False):
        findings = messages(pcb, wire, specs)
        assert any("courtyard of C1" in msg and "[run]" in msg for msg in findings)
        assert any("[end hole]" in msg and "C1" in msg for msg in findings)
    pcb, wire = board_and_wire(tmp_path, mask_strip=True)
    assert any("courtyard of C1" in msg for msg in messages(pcb, wire))


@pytest.mark.parametrize(
    "field,value",
    [
        ("layer", "B.Cu"),
        ("terminal", {"ref": "WR1", "pad": "7"}),
        ("land", {"ref": "J1", "pad": "1"}),
        ("polyline", [point(125, 85), point(135.6, 89)]),
        ("polyline", [point(125, 85), point(126, 92), point(133.1, 85), point(135.6, 85)]),
        ("polyline", [point(124, 85), point(135.6, 85)]),
        ("polyline", [point(125, 85.001), point(135.6, 85)]),
        ("polyline", [point(125, 85), point(float("nan"), 85)]),
    ],
)
def test_invalid_declaration_blocks_and_preserves_inference(tmp_path, field, value):
    pcb, wire = board_and_wire(tmp_path)
    wire["formed_tails"][0][field] = value
    found = messages(pcb, wire)
    assert any("Cannot verify" in msg for msg in found)
    assert any("courtyard of C1" in msg for msg in found)


@pytest.mark.parametrize(
    "kwargs",
    [{"land_layers": '"F.Cu"'}, {"land_layers": '"F.Cu" "F.Mask" "F.Paste"'}, {"bore": 1.2}],
)
def test_native_contacts_must_support_the_wire(tmp_path, kwargs):
    pcb, wire = board_and_wire(tmp_path, **kwargs)
    assert any("Cannot verify" in msg for msg in messages(pcb, wire))


def test_translate_moves_all_tail_vertices(tmp_path):
    _, wire = board_and_wire(tmp_path)
    original = deepcopy(wire)
    regenerated = {k: v for k, v in wire.items() if k != "formed_tails"}
    assert merge_wires([wire], [regenerated]) == [wire]
    (translated,) = translate_sidecar_wires([wire], 12, -4)
    assert wire == original
    assert translated["formed_tails"][1]["polyline"] == [point(167, 81), point(177.6, 81)]
    assert translated["formed_tails"][1]["terminal"] == wire["formed_tails"][1]["terminal"]
    wire["formed_tails"][0]["polyline"][1]["x"] = False
    with pytest.raises(ValueError, match=r"wires\[0\].formed_tails\[0\].polyline\[1\]"):
        check_wire_records(tmp_path / "wire.json", [wire])


def test_merge_wires_keeps_declared_lands_and_tails():
    # `lands` are as drawing-sourced as `formed_tails`, so a regenerating
    # copper scan must carry both over (Issue #11340).
    anchors = [point(125, 85), point(155, 85)]
    declared = {
        "net": NET,
        "layer": "B.Cu",
        "leg_start": anchors[0],
        "leg_end": anchors[1],
        "anchors": anchors,
        "formed_tails": [
            {
                "layer": "F.Cu",
                "terminal": {"ref": "WR1", "pad": "1"},
                "land": {"ref": "WR1", "pad": "3"},
                "polyline": [point(125, 85), point(135.6, 85)],
            }
        ],
        "lands": [
            {
                "ref": "J1",
                "pad": "1",
                "contact": [point(123, 99), point(127, 99), point(127, 101), point(123, 101)],
                "tail": {"points": [point(125, 100), point(125, 95)]},
            }
        ],
    }
    scanned = {k: v for k, v in declared.items() if k not in ("formed_tails", "lands")}

    # A record with both keys keeps both across a re-scan that supplies neither.
    (merged,) = merge_wires([declared], [scanned])
    assert merged == declared

    # A new record that supplies its own declaration wins, per key.
    own_land = {**declared["lands"][0], "ref": "J2"}
    (merged,) = merge_wires([declared], [{**scanned, "lands": [own_land]}])
    assert merged["lands"] == [own_land]
    assert merged["formed_tails"] == declared["formed_tails"]
    own_tail = {**declared["formed_tails"][0], "polyline": [point(125, 85), point(131, 85)]}
    (merged,) = merge_wires([declared], [{**scanned, "formed_tails": [own_tail]}])
    assert merged["formed_tails"] == [own_tail]
    assert merged["lands"] == declared["lands"]

    # Neither key on the previous record: the merged record is unchanged.
    (merged,) = merge_wires([scanned], [dict(scanned)])
    assert merged == scanned


def test_separate_installed_front_wire_keeps_its_own_path(tmp_path):
    pcb, wire = board_and_wire(tmp_path)
    endpoints = [point(125, 85), point(125, 100)]
    second_wire = {
        **wire,
        "layer": "F.Cu",
        "anchors": endpoints,
        "leg_start": endpoints[0],
        "leg_end": endpoints[1],
    }
    del second_wire["formed_tails"]
    rule = ReinforcementCourtyardRule(specs=[_spec()], wires=[wire, second_wire])
    assert any("courtyard of C1" in v.message for v in rule.check(pcb, _rules()))


def test_tail_checks_other_same_net_leads_on_reverse(tmp_path):
    pcb, wire = board_and_wire(tmp_path)
    path = tmp_path / "formed.kicad_pcb"
    board = path.read_text().rstrip()[:-1]
    path.write_text(
        board + f'(footprint "test:lead" (layer "B.Cu") (at 130 85.5) (property "Reference" "R7")'
        f'(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1.2) (layers "*.Cu" "*.Mask") (net 1 "{NET}"))))'
    )
    assert any("component drill" in msg and "R7.1" in msg for msg in messages(PCB.load(path), wire))
