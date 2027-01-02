"""``thermal_asymmetry`` measures each pad-to-pour contact once (issue #12112).

The asymmetric and both-solid passive findings used to walk the footprints
separately, so every small passive's two pads were intersected with the zone
fills twice per check.  They now share one classification pass, and
``ZoneFillIndex.contacts`` builds a pad's outline only when a same-net fill
can decide a layer and stops a layer's search at its first solid contact.
These tests pin the lookup counts and the unchanged output order.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules import clearance
from kicad_tools.validate.rules.thermal_asymmetry import (
    SMALL_PASSIVE_COPPER_SPAN_MM,
    SOLID,
    THERMAL,
    ThermalAsymmetryRule,
    ZoneFillIndex,
    asymmetric_passives,
    both_solid_small_passives,
    passive_copper_span_mm,
)

_LAYERS_2 = '(0 "F.Cu" signal) (31 "B.Cu" signal)'
_LAYERS_4 = '(0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)'

_SOLID_PAD = "(zone_connect 2)"
_SOLID_ZONE = "yes "


def _load(tmp_path: Path, body: str, *, layers: str = _LAYERS_2) -> PCB:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(
        f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers {layers} (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG")
  (net 3 "VCC")
{body}
)
"""
    )
    return PCB.load(str(path))


def _zone(
    tag: str,
    net: tuple[int, str],
    layer: str,
    box: tuple[float, float, float, float],
    *,
    connect: str = "",
) -> str:
    """A filled rectangular zone; thermal reliefs unless ``connect`` says solid."""
    x0, y0, x1, y1 = box
    pts = f"(xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})"
    return f"""  (zone (net {net[0]}) (net_name "{net[1]}") (layer "{layer}") (uuid "z-{tag}")
    (connect_pads {connect}(clearance 0.2)) (min_thickness 0.2) (filled_areas_thickness no)
    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
    (polygon (pts {pts}))
    (filled_polygon (layer "{layer}") (pts {pts})))
"""


def _passive(
    ref: str,
    x: float,
    *,
    pad_size: str = "0.54 0.64",
    pad_dx: float = 0.51,
    pad1: str = "",
    pad2: str = "",
    net1: tuple[int, str] = (1, "GND"),
    net2: tuple[int, str] = (2, "SIG"),
) -> str:
    """2-pad chip at (x, 10); the default land pattern is an 0402 (1.56 mm span)."""
    return f"""  (footprint "Resistor_SMD:R_chip" (layer "F.Cu") (at {x} 10)
    (property "Reference" "{ref}" (at 0 -2) (layer "F.SilkS"))
    (pad "1" smd roundrect (at -{pad_dx} 0) (size {pad_size})
      (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net {net1[0]} "{net1[1]}") {pad1})
    (pad "2" smd roundrect (at {pad_dx} 0) (size {pad_size})
      (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net {net2[0]} "{net2[1]}") {pad2})
  )
"""


def _pin(ref: str, x: float, *, net: tuple[int, str] = (1, "GND"), pad: str = "") -> str:
    """Plated through-hole pin at (x, 10) on every copper layer."""
    return f"""  (footprint "Connector:Pin" (layer "F.Cu") (at {x} 10)
    (property "Reference" "{ref}" (at 0 -2) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask")
      (net {net[0]} "{net[1]}") {pad})
  )
"""


# In file order: a both-solid 0402 (R1), an 0805 whose second pad alone is
# solid (C2), a both-solid 0805 (L3, above the size limit), then a plated pin
# solid on both layers (J1).
#   R1 at x=5:  pad 1 (GND) 4.22..4.76, pad 2 (VCC) 5.24..5.78
#   C2 at x=15: pad 1 (SIG) 13.55..14.55, pad 2 (GND) 15.45..16.45
#   L3 at x=20: pad 1 (GND) 18.55..19.55, pad 2 (GND) 20.45..21.45
#   J1 at x=25: 24.15..25.85
_0805 = {"pad_size": "1.0 1.25", "pad_dx": 0.95}
_MIXED = (
    _passive("R1", 5, pad1=_SOLID_PAD, pad2=_SOLID_PAD, net2=(3, "VCC"))
    + _passive("C2", 15, pad2=_SOLID_PAD, net1=(2, "SIG"), net2=(1, "GND"), **_0805)
    + _passive("L3", 20, pad1=_SOLID_PAD, pad2=_SOLID_PAD, net2=(1, "GND"), **_0805)
    + _pin("J1", 25, pad=_SOLID_PAD)
    + _zone("gnd-left", (1, "GND"), "F.Cu", (0, 0, 4.9, 20))
    + _zone("vcc", (3, "VCC"), "F.Cu", (5.1, 0, 9, 20))
    + _zone("gnd-right", (1, "GND"), "F.Cu", (15.2, 0, 30, 20))
    + _zone("gnd-back", (1, "GND"), "B.Cu", (22, 0, 30, 20))
)

_R1_PADS = [("R1", "1"), ("R1", "2")]
_C2_PADS = [("C2", "1"), ("C2", "2")]
_L3_PADS = [("L3", "1"), ("L3", "2")]


@pytest.fixture
def lookups(monkeypatch) -> list[tuple[str, str]]:
    """Record every ``ZoneFillIndex.contacts`` call as ``(reference, pad)``."""
    seen: list[tuple[str, str]] = []
    original = ZoneFillIndex.contacts

    def spy(self, pad, footprint):
        seen.append((footprint.reference, pad.number))
        return original(self, pad, footprint)

    monkeypatch.setattr(ZoneFillIndex, "contacts", spy)
    return seen


@pytest.fixture
def outlines(monkeypatch) -> list[tuple[str, str]]:
    """Record every pad outline built, as ``(reference, pad)``."""
    seen: list[tuple[str, str]] = []
    original = clearance._pad_polygon

    def spy(pad, footprint, **kwargs):
        seen.append((footprint.reference, pad.number))
        return original(pad, footprint, **kwargs)

    monkeypatch.setattr(clearance, "_pad_polygon", spy)
    return seen


class _CountingFill:
    """Stands in for a fill's prepared polygon and counts intersection tests."""

    def __init__(self, polygon) -> None:
        self.polygon = polygon
        self.tests = 0

    def intersects(self, other) -> bool:
        self.tests += 1
        return self.polygon.intersects(other)


def _count_fill_tests(index: ZoneFillIndex, layer: str) -> list[_CountingFill]:
    counters = []
    for fill in index.by_layer[layer]:
        fill.polygon = _CountingFill(fill.polygon)
        counters.append(fill.polygon)
    return counters


def _modes(contacts) -> list[tuple[str, str]]:
    return [(c.layer, c.mode) for c in contacts]


class TestOnePassOverPassives:
    def test_mixed_board_keeps_order_and_looks_each_pad_up_once(self, tmp_path, lookups):
        pcb = _load(tmp_path, _MIXED)
        assert [fp.reference for fp in pcb.footprints] == ["R1", "C2", "L3", "J1"]
        spans = {fp.reference: passive_copper_span_mm(fp) for fp in pcb.footprints[:3]}
        assert spans["R1"] <= SMALL_PASSIVE_COPPER_SPAN_MM < spans["C2"] == spans["L3"]

        found = ThermalAsymmetryRule().check(pcb, None).violations  # type: ignore[arg-type]

        # Asymmetric parts first (solid pad leading), then both-solid small
        # parts, then plated pins -- not file order.  The size limit gates the
        # both-solid finding only: C2 is reported, L3 is not.
        assert [v.items for v in found] == [
            ("C2", "C2-2", "C2-1"),
            ("R1", "R1-1", "R1-2"),
            ("J1", "J1-1"),
        ]
        assert "thermal asymmetry" in found[0].message
        assert "case 1: both pads solid" in found[1].message
        assert "solid to zone fill on 2 layers (F.Cu, B.Cu)" in found[2].message
        assert lookups == [*_R1_PADS, *_C2_PADS, *_L3_PADS, ("J1", "1")]

    def test_both_solid_helper_alone_skips_large_parts_before_any_lookup(self, tmp_path, lookups):
        pcb = _load(tmp_path, _MIXED)
        (item,) = both_solid_small_passives(pcb)
        assert item.footprint.reference == "R1"
        assert (item.pad_a.number, item.pad_b.number) == ("1", "2")
        assert _modes(item.contacts_a) == _modes(item.contacts_b) == [("F.Cu", SOLID)]
        assert lookups == _R1_PADS

    def test_asymmetric_helper_alone_looks_each_passive_pad_up_once(self, tmp_path, lookups):
        pcb = _load(tmp_path, _MIXED)
        (asym,) = asymmetric_passives(pcb)
        assert asym.footprint.reference == "C2"
        assert (asym.solid_pad.number, asym.other_pad.number) == ("2", "1")
        assert _modes(asym.solid_contacts) == [("F.Cu", SOLID)]
        assert asym.other_contacts == ()
        assert lookups == [*_R1_PADS, *_C2_PADS, *_L3_PADS]

    def test_helpers_accept_a_shared_index(self, tmp_path):
        pcb = _load(tmp_path, _MIXED)
        index = ZoneFillIndex(pcb)
        assert [a.footprint.reference for a in asymmetric_passives(pcb, index)] == ["C2"]
        assert [s.footprint.reference for s in both_solid_small_passives(pcb, index)] == ["R1"]


class TestContactLookup:
    def test_unrelated_net_fill_builds_no_outline(self, tmp_path, outlines):
        """A pour of another net over the pad is neither a contact nor measured."""
        pcb = _load(
            tmp_path,
            _passive("R1", 10, net1=(2, "SIG"), net2=(3, "VCC"))
            + _zone("gnd", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE),
        )
        index = ZoneFillIndex(pcb)
        (fill,) = _count_fill_tests(index, "F.Cu")
        footprint = pcb.footprints[0]

        assert [index.contacts(pad, footprint) for pad in footprint.pads] == [[], []]
        assert outlines == []
        assert fill.tests == 0

    def test_pad_that_refuses_the_zone_builds_no_outline(self, tmp_path, outlines):
        """``(zone_connect 0)`` can never yield a contact, whatever the geometry."""
        pcb = _load(
            tmp_path,
            _passive("R1", 10, pad1="(zone_connect 0)")
            + _zone("gnd", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE),
        )
        footprint = pcb.footprints[0]
        assert ZoneFillIndex(pcb).contacts(footprint.pads[0], footprint) == []
        assert outlines == []

    def test_thermal_then_solid_on_one_layer_reports_solid(self, tmp_path):
        """A later solid fill supersedes the relief found first on that layer."""
        pcb = _load(
            tmp_path,
            _pin("J1", 10)
            + _zone("relief", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("solid", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE),
        )
        index = ZoneFillIndex(pcb)
        assert [fill.mode for fill in index.by_layer["F.Cu"]] == ["thermal_reliefs", "solid"]
        relief, solid = _count_fill_tests(index, "F.Cu")
        footprint = pcb.footprints[0]

        assert _modes(index.contacts(footprint.pads[0], footprint)) == [("F.Cu", SOLID)]
        assert (relief.tests, solid.tests) == (1, 1)

    def test_first_solid_contact_ends_that_layers_search(self, tmp_path):
        pcb = _load(
            tmp_path,
            _pin("J1", 10)
            + _zone("solid", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE)
            + _zone("relief", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("solid-2", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE),
        )
        index = ZoneFillIndex(pcb)
        solid, relief, solid_2 = _count_fill_tests(index, "F.Cu")
        footprint = pcb.footprints[0]

        assert _modes(index.contacts(footprint.pads[0], footprint)) == [("F.Cu", SOLID)]
        assert (solid.tests, relief.tests, solid_2.tests) == (1, 0, 0)

    def test_a_relief_is_kept_when_the_solid_fill_misses_the_pad(self, tmp_path):
        """Only a solid fill that actually touches the pad supersedes the relief."""
        pcb = _load(
            tmp_path,
            _pin("J1", 10)
            + _zone("relief", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("relief-2", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("solid-far", (1, "GND"), "F.Cu", (0, 0, 5, 5), connect=_SOLID_ZONE),
        )
        index = ZoneFillIndex(pcb)
        relief, relief_2, solid_far = _count_fill_tests(index, "F.Cu")
        footprint = pcb.footprints[0]

        assert _modes(index.contacts(footprint.pads[0], footprint)) == [("F.Cu", THERMAL)]
        # The second relief cannot change the layer's contact; the solid fill can.
        assert (relief.tests, relief_2.tests, solid_far.tests) == (1, 0, 1)

    def test_second_solid_layer_is_still_reported_from_one_outline(self, tmp_path, outlines):
        """Stopping at F.Cu's solid contact must not hide the other layers."""
        pcb = _load(
            tmp_path,
            _pin("J1", 10)
            + _zone("front-relief", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("front-solid", (1, "GND"), "F.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE)
            + _zone("inner-relief", (1, "GND"), "In2.Cu", (0, 0, 20, 20))
            + _zone("back-solid", (1, "GND"), "B.Cu", (0, 0, 20, 20), connect=_SOLID_ZONE),
            layers=_LAYERS_4,
        )
        footprint = pcb.footprints[0]

        contacts = ZoneFillIndex(pcb).contacts(footprint.pads[0], footprint)

        assert _modes(contacts) == [("F.Cu", SOLID), ("In2.Cu", THERMAL), ("B.Cu", SOLID)]
        assert outlines == [("J1", "1")]
        found = ThermalAsymmetryRule().check(pcb, None).violations  # type: ignore[arg-type]
        assert [(v.items, v.actual_value) for v in found] == [(("J1", "J1-1"), 2.0)]

    def test_degenerate_outline_reports_no_contact(self, tmp_path, monkeypatch):
        pcb = _load(
            tmp_path,
            _pin("J1", 10, pad=_SOLID_PAD)
            + _zone("front", (1, "GND"), "F.Cu", (0, 0, 20, 20))
            + _zone("back", (1, "GND"), "B.Cu", (0, 0, 20, 20)),
        )
        asked: list[str] = []
        monkeypatch.setattr(
            clearance, "_pad_polygon", lambda pad, footprint: asked.append(pad.number)
        )
        footprint = pcb.footprints[0]

        assert ZoneFillIndex(pcb).contacts(footprint.pads[0], footprint) == []
        assert asked == ["1"]
