"""``mask_to_copper`` and one terminal described by two pads (issue #10758).

A footprint can describe a grounded thermal land as a 1.30 x 4.30 mm
copper-only pad with a 1.00 x 4.00 mm pad of the same number -- copper and
mask -- inside it, or as that copper-only pad under a separate unnumbered
mask-only aperture (#10323). The pinned plot is the same for both: one land,
one opening. A 0.15 mm GND track ending on the land under mask, 0.0375 mm
short of the opening, read ``violation`` through the first description and
``within_own_pad`` through the second. The own-land classes now judge both
forms against the same copper -- the opening's pad together with the one
copper-only pad of its terminal that contains the aperture -- so the
description alone no longer decides the verdict. Every control here runs
under the JLCPCB policy ``kct check --mfr jlcpcb`` applies.
"""

import pytest
from shapely.geometry import LineString, Polygon, box

from kicad_tools.validate.mask_copper import (
    assess_attributed_geometry,
    assessment_results,
    default_request_for_manufacturer,
)

POLICY = default_request_for_manufacturer("jlcpcb").policy

#: U1/29's land: the 1.00 x 4.00 mm opening centred in 1.30 x 4.30 mm of copper.
LAND = box(-0.65, -2.15, 0.65, 2.15)
APERTURE = box(-0.5, -2.0, 0.5, 2.0)
#: The issue's track ends, relative to the land's centre: the first leaves
#: its cap 0.0375 mm short of the opening, the second is inside it.
SHORT_OF_OPENING = 0.6125
INSIDE_OPENING = 0.4625
TRACK_START = (1.8125, 0.0)

COPPER_MASK_CENTRAL = "copper_mask_central"
SEPARATE_APERTURE = "separate_aperture"
FORMS = (COPPER_MASK_CENTRAL, SEPARATE_APERTURE)

CENTER = "00000000-0000-0000-0000-0000000000a1"
CONTAINER = "00000000-0000-0000-0000-0000000000a2"
APERTURE_PAD = "00000000-0000-0000-0000-0000000000a3"
TRACK = "00000000-0000-0000-0000-0000000000a4"
SECOND = "00000000-0000-0000-0000-0000000000a5"

#: (track end x, relation, clearance mm, exposed mm², own-pad entry).
ENDPOINTS = {
    SHORT_OF_OPENING: ("disjoint", 0.0375, 0.0, False),
    INSIDE_OPENING: ("overlap", 0.0, 0.0144605, True),
}


def _pad(net, ref, geometry, parent="fp-1", **extra):
    return {
        "kind": "pad:rect",
        "net": net,
        "pad_ref": ref,
        "parent_uuid": parent,
        "layers_geometry": geometry,
        "margin_mm": {"F.Mask": 0.0} if "F.Mask" in geometry else {},
        **extra,
    }


def _track(ends, width, net):
    ends = tuple(ends)
    return {
        "kind": "segment",
        "net": net,
        "layers_geometry": {"F.Cu": LineString(ends).buffer(width / 2, quad_segs=64)},
        "margin_mm": {},
        "endpoints_mm": ends,
        "width_mm": width,
    }


def _thermal_land(
    form,
    *,
    end_x=SHORT_OF_OPENING,
    net="GND",
    land=LAND,
    aperture=APERTURE,
    land_net="GND",
    land_ref="U1/29",
    land_parent="fp-1",
    land_mask=False,
    center_net="GND",
    center_ref="U1/29",
    track=None,
    extra=(),
):
    """U1/29's land in *form* with one track; ``(objects, the opening's UUID)``."""
    objects = {}
    if form == COPPER_MASK_CENTRAL:
        objects[CENTER] = _pad(center_net, center_ref, {"F.Cu": aperture, "F.Mask": aperture})
        opening = CENTER
    else:
        objects[APERTURE_PAD] = _pad("", None, {"F.Mask": aperture}, layers=["F.Mask"])
        opening = APERTURE_PAD
    land_geometry = {"F.Cu": land}
    if land_mask:
        land_geometry["F.Mask"] = land
    objects[CONTAINER] = _pad(land_net, land_ref, land_geometry, parent=land_parent)
    objects[TRACK] = (
        _track((TRACK_START, (end_x, 0.0)), 0.15, net) if track is None else dict(track)
    )
    for identity, item in extra:
        objects[identity] = item
    return objects, opening


def _assess(objects):
    from shapely.ops import unary_union

    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    def material(layer):
        return unary_union(
            [o["layers_geometry"][layer] for o in objects.values() if layer in o["layers_geometry"]]
        )

    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.6",
        {},
        layers={"F.Mask": material("F.Mask"), "F.Cu": material("F.Cu")},
    )
    result = assess_attributed_geometry(AttributedMaskGeometry(exported, objects), POLICY, ())
    assert result.coverage == "complete", result.reasons
    return result


def _findings(result):
    return [v for v in assessment_results(result).violations if v.rule_id == "mask_to_copper"]


def _by_conductor(result, opening):
    """``{conductor UUID: (measurement, finding)}`` against one opening."""
    found = {m.conductor_uuid: m for m in result.measurements if m.opening_uuids == (opening,)}
    findings = {v.items[-1]: v for v in _findings(result) if v.items[0] == opening}
    assert set(found) == set(findings)
    return {identity: (m, findings[identity]) for identity, m in found.items()}


def _track_measurement(form, **kwargs):
    """``(measurement, finding)`` of the track against U1/29's opening."""
    objects, opening = _thermal_land(form, **kwargs)
    return _by_conductor(_assess(objects), opening)[TRACK]


def _profile(result):
    """What the checker measured, without the identities each form mints."""
    return sorted(
        (
            m.opening_kind,
            m.conductor_kind,
            m.conductor_net,
            m.owner_ref,
            m.owner_nets,
            m.relation,
            round(m.clearance_mm, 9),
            round(m.exposed_area_mm2, 9),
            m.disposition,
            m.same_net,
            m.own_pad_entry,
            m.within_own_pad_failed_condition,
            None if m.exposed_beyond_owner_mm2 is None else round(m.exposed_beyond_owner_mm2, 9),
            None if m.beside_owner_excess_mm2 is None else round(m.beside_owner_excess_mm2, 9),
        )
        for m in result.measurements
    )


@pytest.mark.parametrize("end_x", sorted(ENDPOINTS))
def test_both_descriptions_give_one_verdict_for_the_same_track(end_x):
    relation, clearance, area, entry = ENDPOINTS[end_x]
    profiles = {}
    for form in FORMS:
        objects, opening = _thermal_land(form, end_x=end_x)
        result = _assess(objects)
        m, finding = _by_conductor(result, opening)[TRACK]
        assert m.opening_kind == "pad:rect"
        assert m.relation == relation
        assert m.clearance_mm == pytest.approx(clearance, abs=1e-6)
        assert m.exposed_area_mm2 == pytest.approx(area, abs=1e-6)
        assert (m.disposition, finding.severity) == ("within_own_pad", "info")
        assert (m.owner_ref, m.owner_net, m.owner_nets) == ("U1/29", "GND", ("GND",))
        assert (m.conductor_net, m.same_net, m.own_pad_entry) == ("GND", True, entry)
        assert m.within_own_pad_failed_condition is None
        assert m.beside_owner_excess_mm2 == 0.0
        assert m.exposed_beyond_owner_mm2 == (None if area == 0 else 0.0)
        assert [v.severity for v in _findings(result)] == ["info"] * len(result.measurements)
        assert result.passed
        profiles[form] = _profile(result)
    assert profiles[COPPER_MASK_CENTRAL] == profiles[SEPARATE_APERTURE]


def test_the_opening_keeps_the_identity_each_footprint_authored():
    """The evidence names the opening each description authored and the same track."""
    for form, opening in ((COPPER_MASK_CENTRAL, CENTER), (SEPARATE_APERTURE, APERTURE_PAD)):
        objects, authored = _thermal_land(form)
        result = _assess(objects)
        assert authored == opening
        m, finding = _by_conductor(result, opening)[TRACK]
        assert (m.opening_uuids, m.conductor_uuid) == ((opening,), TRACK)
        assert finding.items == (opening, TRACK)
        assert "opening pad:U1/29; exposed copper segment (net GND); same-net" in finding.message


@pytest.mark.parametrize("end_x", sorted(ENDPOINTS))
@pytest.mark.parametrize("form", FORMS)
def test_a_distinct_net_track_keeps_its_error(end_x, form):
    m, finding = _track_measurement(form, end_x=end_x, net="SIG")
    assert (m.conductor_net, m.same_net, m.owner_nets) == ("SIG", False, ("GND",))
    assert (m.disposition, finding.severity) == ("violation", "error")
    assert finding.nets == ("GND", "SIG")
    assert m.within_own_pad_failed_condition is None


@pytest.mark.parametrize("form", FORMS)
def test_a_pass_through_track_is_not_an_entry(form):
    m, finding = _track_measurement(form, track=_track((TRACK_START, (-1.8125, 0.0)), 0.15, "GND"))
    assert m.relation == "overlap"
    assert (m.disposition, finding.severity) == ("violation", "error")
    assert m.within_own_pad_failed_condition == 4


@pytest.mark.parametrize("form", FORMS)
def test_trace_clearance_outside_the_land(form):
    across = _track((TRACK_START, (-1.8125, 0.0)), 0.15, "GND")
    measurement, finding = _track_measurement(form, track=across)
    assert measurement.trace_entirely_on_land is False
    assert measurement.outside_land_trace_clearance_mm == pytest.approx(0.15)
    assert finding.severity == "error"
    assert "outside-land trace clearance 0.15 mm" in finding.message

    touching, _ = _track_measurement(form, land=APERTURE, track=across)
    assert touching.trace_entirely_on_land is False
    assert touching.outside_land_trace_clearance_mm == 0

    inside = _track(((0, 0), (0.25, 0)), 0.15, "GND")
    measurement, finding = _track_measurement(form, track=inside)
    assert measurement.trace_entirely_on_land is True
    assert measurement.outside_land_trace_clearance_mm is None
    assert "trace entirely on owner land" in finding.message

    measurement, _ = _track_measurement(form, track=dict(across, net="OTHER"))
    assert measurement.trace_entirely_on_land is None
    assert measurement.outside_land_trace_clearance_mm is None


@pytest.mark.parametrize("form", FORMS)
def test_a_track_running_along_the_opening_edge_is_not_a_clean_entry(form):
    """Its end is on the land but its run lies beside the opening: condition 4 fails."""
    m, finding = _track_measurement(form, track=_track(((0.5375, 2.3), (0.5375, 1.0)), 0.15, "GND"))
    assert m.relation == "overlap"
    assert (m.disposition, finding.severity) == ("violation", "error")
    assert m.within_own_pad_failed_condition == 4
    assert m.beside_owner_excess_mm2 > 0.0


@pytest.mark.parametrize("form", FORMS)
def test_the_documented_shunt_reads_the_same_through_both_descriptions(form):
    """Issue #10323's shunt: its FORCE entry is info, the SENSE overlap an error."""
    force = _track(((-0.5, 1.0), (2.0, 1.0)), 0.2, "FORCE")
    sense = _track(((-0.5, 3.0), (2.0, 3.0)), 0.2, "SENSE")
    objects, opening = _thermal_land(
        form,
        land=box(0, 0, 3.6, 4.0),
        aperture=box(1.5, 0, 3.6, 4.0),
        land_net="FORCE",
        land_ref="R1/1",
        center_net="FORCE",
        center_ref="R1/1",
        track=force,
        extra=(("sense", sense),),
    )
    measured = {
        identity: pair
        for identity, pair in _by_conductor(_assess(objects), opening).items()
        if pair[0].conductor_kind == "segment"
    }
    assert set(measured) == {TRACK, "sense"}
    assert measured[TRACK][0].disposition == "within_own_pad"
    assert measured[TRACK][1].severity == "info"
    assert measured["sense"][0].disposition == "violation"
    assert measured["sense"][0].exposed_area_mm2 == pytest.approx(0.116, abs=0.001)
    assert (measured["sense"][1].severity, measured["sense"][1].nets) == (
        "error",
        ("FORCE", "SENSE"),
    )


#: A second copper-only pad of the terminal abutting the opening's lower edge.
_SECOND_PAD_AT_OPENING = {
    "extra": ((SECOND, _pad("GND", "U1/29", {"F.Cu": box(-0.5, -2.05, 0.5, -2.0)})),)
}
#: Copper that stops short of the aperture's top: the opening overhangs it.
_OVERHANGING_APERTURE = {"land": box(-0.65, -2.15, 0.65, 1.5)}

_NOT_ONE_LAND = [
    pytest.param({"land_ref": "U1/30"}, id="another-terminal"),
    pytest.param({"land_net": "VCC"}, id="another-net"),
    pytest.param({"land_parent": "fp-2"}, id="another-footprint"),
    pytest.param({"land_mask": True}, id="container-with-its-own-opening"),
    pytest.param(_OVERHANGING_APERTURE, id="aperture-overhanging-the-copper"),
    pytest.param({"center_ref": None}, id="unnumbered-masked-pad"),
    pytest.param(_SECOND_PAD_AT_OPENING, id="second-pad-of-the-terminal-at-the-opening"),
]


@pytest.mark.parametrize("kwargs", _NOT_ONE_LAND)
def test_the_land_is_read_through_its_own_pad_unless_one_pad_of_the_terminal_contains_the_aperture(
    kwargs,
):
    m, finding = _track_measurement(COPPER_MASK_CENTRAL, **kwargs)
    assert (m.disposition, finding.severity) == ("violation", "error")
    assert m.within_own_pad_failed_condition == 2


@pytest.mark.parametrize(
    "form, kwargs",
    [
        pytest.param(COPPER_MASK_CENTRAL, _SECOND_PAD_AT_OPENING, id="second-pad-copper-mask"),
        pytest.param(
            SEPARATE_APERTURE,
            {"extra": ((SECOND, _pad("GND", "U1/29", {"F.Cu": box(0.4, -1.0, 0.8, 1.0)})),)},
            id="second-land-separate-aperture",
        ),
        pytest.param(COPPER_MASK_CENTRAL, _OVERHANGING_APERTURE, id="overhang-copper-mask"),
        pytest.param(
            SEPARATE_APERTURE,
            {"aperture": box(-0.5, -2.0, 0.9, 2.0)},
            id="overhang-separate-aperture",
        ),
        pytest.param(COPPER_MASK_CENTRAL, {"center_net": ""}, id="unnetted-copper-mask"),
        pytest.param(SEPARATE_APERTURE, {"land_net": ""}, id="unnetted-separate-aperture"),
    ],
)
def test_an_ambiguous_or_overhanging_land_keeps_its_error_in_both_descriptions(form, kwargs):
    m, finding = _track_measurement(form, **kwargs)
    assert (m.disposition, finding.severity) == ("violation", "error")


def _foreign_tp():
    """A tiny GND copper-only pad of another footprint inside the aperture."""
    tp = _pad("GND", "TP1/1", {"F.Cu": box(0.0, -0.04, 0.08, 0.04)}, parent="fp-tp")
    return (("foreign-tp", tp),)


@pytest.mark.parametrize("form", FORMS)
def test_a_pad_of_another_footprint_keeps_its_error_in_both_descriptions(form):
    objects, opening = _thermal_land(form, extra=_foreign_tp())
    m, finding = _by_conductor(_assess(objects), opening)["foreign-tp"]
    assert m.disposition != "within_own_pad"
    assert finding.severity == "error"


#: The 1.30 x 4.30 land with its top-left corner chamfered clear of the aperture.
CHAMFERED_LAND = box(-0.65, -2.15, 0.65, 2.15).difference(
    Polygon([(-0.65, 1.95), (-0.45, 2.15), (-0.65, 2.15)])
)


@pytest.mark.parametrize("form", FORMS)
def test_a_chamfered_enclosing_land_is_judged_by_its_own_shape(form):
    objects, opening = _thermal_land(form, land=CHAMFERED_LAND)
    objects[CONTAINER]["kind"] = "pad:roundrect:chamfer"
    m, finding = _by_conductor(_assess(objects), opening)[TRACK]
    assert m.disposition == "violation"
    assert finding.severity == "error"


def test_an_unattributed_opening_keeps_its_incomplete_reason():
    """An unattributed opening (``owners == ()``) must not fail indexing ``owner_items``."""
    from shapely.ops import unary_union

    from kicad_tools.validate.mask_copper_geometry import AttributedMaskGeometry
    from kicad_tools.validate.mask_export_geometry import ExportedMaskGeometry

    objects, _ = _thermal_land(COPPER_MASK_CENTRAL)
    unattributed_mask = box(0.7, -0.1, 0.8, 0.1)
    exported = ExportedMaskGeometry(
        "a" * 64,
        None,
        None,
        "10.0.6",
        {},
        layers={
            "F.Mask": unary_union(
                [
                    *(
                        o["layers_geometry"]["F.Mask"]
                        for o in objects.values()
                        if "F.Mask" in o["layers_geometry"]
                    ),
                    unattributed_mask,
                ]
            ),
            "F.Cu": unary_union(
                [
                    o["layers_geometry"]["F.Cu"]
                    for o in objects.values()
                    if "F.Cu" in o["layers_geometry"]
                ]
            ),
        },
    )
    result = assess_attributed_geometry(AttributedMaskGeometry(exported, objects), POLICY, ())
    assert result.coverage == "incomplete"
    assert "F.Mask: unattributed native mask region" in result.reasons
    assert not any("list index out of range" in r for r in result.reasons)
    unattributed = [m for m in result.measurements if m.opening_uuids == ()]
    assert unattributed
    assert all(m.opening_kind == "merged_region" and m.owner_ref is None for m in unattributed)
