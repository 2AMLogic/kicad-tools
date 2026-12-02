"""Issue #11297: projected copper overlap and voltage stress across adjacent dielectrics.

The fixture is synthetic and stands on its own: the four copper plots of a
four-layer board, written the way KiCad plots them (X2 ``TF.FileFunction``,
``TO.N`` object attributes, y-up coordinates). Sheet coordinates in the helpers
are millimetres, y down -- the frame the strict Gerber reader returns -- so the
selected 0.24 mm In1.Cu strip at sheet y = -1.12 crosses 0.30 mm of foreign
copper on each adjacent film, 0.072 mm2 each, witnessed at (2.15, -1.12) on
F.Cu and (5.15, -1.12) on In2.Cu. With declared potentials of +120, -187 and
-120 V the negative-crest state gives 307 V and 240 V.
"""

from __future__ import annotations

import json
import math
import zipfile
from pathlib import Path

import pytest
from shapely.geometry import Point

from kicad_tools.analysis.adjacent_overlap import (
    COMPLETE,
    EXPLICIT,
    INCOMPLETE,
    MEASURED,
    MISSING_ARTWORK,
    NO_COPPER,
    UNATTRIBUTED_COPPER,
    UNKNOWN,
    UNKNOWN_POTENTIAL,
    _claims,
    review_adjacent_overlaps,
)
from kicad_tools.analysis.component_stress import OperatingStateManifest
from kicad_tools.validate.gerber_geometry import parse_gerber_geometry

BOARD = "board"
NET = "SENSE"
#: Sheet y of the selected strip's centreline.
Y = -1.12
STRIP = 0.24
FOREIGN = 0.30
#: Sheet x of each vertical crossing of the strip, by net.
CROSSINGS = {"HV_NEG": 2.15, "AUX": 3.65, "DRV_NEG": 5.15, NET: 8.15}
FUNCTION = {
    "F.Cu": "Copper,L1,Top",
    "In1.Cu": "Copper,L2,Inr",
    "In2.Cu": "Copper,L3,Inr",
    "B.Cu": "Copper,L4,Bot",
}
SUFFIX = {"F.Cu": "gtl", "In1.Cu": "g1", "In2.Cu": "g2", "B.Cu": "gbl"}
#: The x extent of the In2.Cu plane's clearance window around the DRV_NEG crossing.
WINDOW = (4.80, 5.50)

STATES = {
    "states": {
        "mains_negative": {
            "description": "negative crest, sense trace at +120 V",
            "source": "synthetic fixture of issue #11297",
            "nets": {"SENSE": 120, "HV_NEG": -187, "DRV_NEG": -120, "GND": 0, "AUX": 5},
        },
        "startup": {
            "description": "drives off",
            "source": "synthetic fixture of issue #11297",
            "nets": {"SENSE": 0, "HV_NEG": -17, "GND": 0, "AUX": 0},
        },
    }
}
STATES_YAML = """\
version: 1
states:
  mains_negative:
    description: negative crest, sense trace at +120 V
    source: synthetic fixture of issue #11297
    nets:
      SENSE: 120
      HV_NEG: -187
      DRV_NEG: -120
      GND: 0
      AUX: 5
  startup:
    description: drives off
    source: synthetic fixture of issue #11297
    nets:
      SENSE: 0
      HV_NEG: -17
      GND: 0
      AUX: 0
"""

_EXPLICIT_STACKUP = """\
		(stackup
			(layer "F.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 1" (type "prepreg") (thickness 0.2) (material "FR4"))
			(layer "In1.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 2" (type "core") (thickness 1.0) (material "FR4"))
			(layer "In2.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 3" (type "prepreg") (thickness 0.2) (material "FR4"))
			(layer "B.Cu" (type "copper") (thickness 0.035))
		)
"""
#: The core between In1.Cu and In2.Cu is two plies, the way KiCad writes one.
_SUBLAYER_STACKUP = """\
		(stackup
			(layer "F.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 1" (type "prepreg") (thickness 0.2) (material "FR4"))
			(layer "In1.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 2" (type "prepreg") (thickness 0.1) (material "FR4") addsublayer (thickness 0.11) (material "FR4"))
			(layer "In2.Cu" (type "copper") (thickness 0.035))
			(layer "dielectric 3" (type "prepreg") (thickness 0.2) (material "FR4"))
			(layer "B.Cu" (type "copper") (thickness 0.035))
		)
"""
_STACKUPS = {"explicit": _EXPLICIT_STACKUP, "sublayers": _SUBLAYER_STACKUP, "none": ""}


def board_text(stackup: str = "explicit") -> str:
    """A four-layer board whose copper order is F.Cu, In1.Cu, In2.Cu, B.Cu."""
    return f"""\
(kicad_pcb
	(version 20241229)
	(generator "kicad_tools")
	(generator_version "10.0")
	(general
		(thickness 1.54)
	)
	(paper "A4")
	(layers
		(0 "F.Cu" signal)
		(1 "In1.Cu" signal)
		(2 "In2.Cu" power)
		(31 "B.Cu" signal)
	)
	(setup
{_STACKUPS[stackup]}	)
	(net 0 "")
	(net 1 "GND")
	(net 2 "SENSE")
	(net 3 "HV_NEG")
	(net 4 "DRV_NEG")
	(net 5 "AUX")
)
"""


# --------------------------------------------------------------------------- Gerber writer

FORMAT = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n"


def _at(x: float, y: float) -> str:
    """A y-down sheet coordinate as the y-up coordinate KiCad plots."""
    return f"X{int(round(x * 1_000_000))}Y{-int(round(y * 1_000_000))}"


class Gerber:
    """A minimal KiCad-flavoured Gerber writer: apertures, strokes, flashes, regions, X2."""

    def __init__(self, layer: str, *, x2: bool = True) -> None:
        self.header = (
            "%TF.GenerationSoftware,KiCad,Pcbnew,10.0.6*%\n"
            f"%TF.FileFunction,{FUNCTION[layer]}*%\n"
            "%TF.FilePolarity,Positive*%\n"
            if x2
            else ""
        )
        self.apertures: dict[str, int] = {}
        self.body: list[str] = []

    def aperture(self, template: str) -> str:
        if template not in self.apertures:
            self.apertures[template] = 10 + len(self.apertures)
        return f"D{self.apertures[template]}*"

    def stroke(self, start: tuple[float, float], end: tuple[float, float], width: float) -> None:
        self.body.append(f"{self.aperture(f'C,{width:.6f}')}\n{_at(*start)}D02*\n{_at(*end)}D01*\n")

    def flash(self, at: tuple[float, float], template: str) -> None:
        self.body.append(f"{self.aperture(template)}\n{_at(*at)}D03*\n")

    def region(self, *contours: list[tuple[float, float]]) -> None:
        self.body.append("G36*\n")
        for contour in contours:
            closed = [*contour, contour[0]]
            self.body.append(f"{_at(*closed[0])}D02*\n")
            self.body.extend(f"{_at(*point)}D01*\n" for point in closed[1:])
        self.body.append("G37*\n")

    def net(self, name: str) -> None:
        self.body.append(f"%TO.N,{name}*%\n")

    def reset(self) -> None:
        self.body.append("%TD*%\n")

    def clear(self) -> None:
        self.body.append("%LPC*%\n")

    def dark(self) -> None:
        self.body.append("%LPD*%\n")

    def text(self) -> str:
        apertures = "".join(
            f"%ADD{number}{template}*%\n" for template, number in self.apertures.items()
        )
        return self.header + FORMAT + apertures + "".join(self.body) + "M02*\n"


def _vertical(gerber: Gerber, x: float, width: float = FOREIGN) -> None:
    gerber.stroke((x, -3.0), (x, 1.0), width)


def plots(
    *,
    aperture: bool = True,
    unattributed: bool = False,
    layers: tuple[str, ...] = tuple(FUNCTION),
    x2: bool = True,
) -> dict[str, str]:
    """The copper plots: the selected strip, its crossings, an adjacent plane and the traps.

    ``aperture`` erases the AUX crossing where it meets the strip with a
    clear-polarity flash; ``unattributed`` adds a stroke with no X2 attributes
    crossing the strip; ``layers`` keeps only those plots; ``x2`` drops the
    ``TF.FileFunction`` so the members are known by their KiCad names alone.
    """
    out: dict[str, str] = {}

    gerber = Gerber("In1.Cu", x2=x2)
    gerber.net(NET)
    gerber.stroke((0.5, Y), (9.5, Y), STRIP)
    gerber.reset()
    out["In1.Cu"] = gerber.text()

    gerber = Gerber("F.Cu", x2=x2)
    gerber.net("HV_NEG")
    _vertical(gerber, CROSSINGS["HV_NEG"])
    gerber.reset()
    gerber.net("AUX")
    _vertical(gerber, CROSSINGS["AUX"])
    gerber.reset()
    if aperture:
        gerber.clear()
        gerber.flash((CROSSINGS["AUX"], Y), "R,0.500000X0.500000")
        gerber.dark()
    if unattributed:
        _vertical(gerber, 6.65)
    gerber.net(NET)
    _vertical(gerber, CROSSINGS[NET])
    gerber.reset()
    out["F.Cu"] = gerber.text()

    gerber = Gerber("In2.Cu", x2=x2)
    gerber.net("GND")
    left, right = WINDOW
    gerber.region(
        [(0.0, -4.0), (10.0, -4.0), (10.0, 2.0), (0.0, 2.0)],
        [(left, -3.0), (left, 1.0), (right, 1.0), (right, -3.0)],
    )
    gerber.reset()
    gerber.net("DRV_NEG")
    gerber.stroke((CROSSINGS["DRV_NEG"], -2.9), (CROSSINGS["DRV_NEG"], 0.9), FOREIGN)
    gerber.reset()
    out["In2.Cu"] = gerber.text()

    gerber = Gerber("B.Cu", x2=x2)
    gerber.net("HV_NEG")
    _vertical(gerber, CROSSINGS["HV_NEG"])
    gerber.reset()
    out["B.Cu"] = gerber.text()

    return {member(layer): text for layer, text in out.items() if layer in layers}


def member(layer: str) -> str:
    """kicad-cli's member name for ``layer``, e.g. ``board-In1_Cu.g1``."""
    return f"{BOARD}-{layer.replace('.', '_')}.{SUFFIX[layer]}"


def save(
    directory: Path,
    members: dict[str, str] | None = None,
    *,
    stackup: str = "explicit",
    zipped: bool = False,
) -> tuple[Path, Path, Path]:
    """Write the plots, the board and the manifest to disk; return their paths."""
    directory.mkdir(parents=True, exist_ok=True)
    pcb = directory / f"{BOARD}.kicad_pcb"
    pcb.write_text(board_text(stackup))
    states = directory / "states.yaml"
    states.write_text(STATES_YAML)
    members = plots() if members is None else members
    if zipped:
        gerbers = directory / "gerbers.zip"
        with zipfile.ZipFile(gerbers, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, text in members.items():
                zf.writestr(name, text)
    else:
        gerbers = directory / "gerbers"
        gerbers.mkdir(exist_ok=True)
        for name, text in members.items():
            (gerbers / name).write_text(text)
    return pcb, gerbers, states


def review(gerbers, pcb, *, net: str = NET, layer: str | None = "In1.Cu", states=None):
    if states is None:
        states = OperatingStateManifest.from_dict(STATES)
    return review_adjacent_overlaps(gerbers, pcb, net, states, layer=layer)


def neighbor(found, layer: str):
    (found_neighbor,) = [n for n in found.neighbors if n.layer == layer]
    return found_neighbor


def _features(members: dict[str, str], layer: str):
    return parse_gerber_geometry(members[member(layer)], with_features=True).features


def _strip(members: dict[str, str]):
    (feature,) = _features(members, "In1.Cu")
    return feature.geometry


# --------------------------------------------------------------------------- the overlaps


def test_foreign_crossings_report_names_units_area_point_and_every_state(tmp_path):
    pcb, gerbers, states = save(tmp_path)
    found = review(gerbers, pcb, states=OperatingStateManifest.load(states))
    record = json.loads(json.dumps(found.to_dict()))

    assert record["schema_version"] == 1
    assert record["check"] == "adjacent_overlap"
    assert record["selected_net"] == NET
    assert record["units"] == {"length": "mm", "area": "mm2", "potential": "V"}
    assert record["copper_order"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert record["states"] == ["mains_negative", "startup"]
    assert record["stack"]["explicit"] is True

    (subject,) = record["subjects"]
    assert (subject["layer"], subject["net"], subject["status"]) == ("In1.Cu", NET, MEASURED)
    assert subject["copper_mm2"] == pytest.approx(
        9.0 * STRIP + math.pi * (STRIP / 2) ** 2, abs=1e-6
    )
    assert [n["layer"] for n in subject["neighbors"]] == ["F.Cu", "In2.Cu"]

    crossings = {
        (overlap["layer"], overlap["net"]): overlap
        for measured in subject["neighbors"]
        for overlap in measured["overlaps"]
        if overlap["kind"] == "trace"
    }
    assert set(crossings) == {("F.Cu", "HV_NEG"), ("In2.Cu", "DRV_NEG")}
    front, inner = crossings[("F.Cu", "HV_NEG")], crossings[("In2.Cu", "DRV_NEG")]
    assert front["area_mm2"] == pytest.approx(STRIP * FOREIGN, abs=1e-9)
    assert inner["area_mm2"] == pytest.approx(STRIP * FOREIGN, abs=1e-9)
    assert front["point_mm"] == [CROSSINGS["HV_NEG"], Y]
    assert inner["point_mm"] == [CROSSINGS["DRV_NEG"], Y]
    assert (front["component"], front["pad"], front["index"]) == (None, None, 0)

    def by_state(overlap):
        return {stress["state"]: stress for stress in overlap["states"]}

    front_states, inner_states = by_state(front), by_state(inner)
    assert set(front_states) == set(inner_states) == set(record["states"])
    assert front_states["mains_negative"] == {
        "state": "mains_negative",
        "selected_v": 120.0,
        "foreign_v": -187.0,
        "stress_v": 307.0,
    }
    assert front_states["startup"]["stress_v"] == 17.0
    assert inner_states["mains_negative"]["stress_v"] == 240.0
    assert inner_states["startup"]["stress_v"] is None


def test_same_net_crossing_and_coincident_b_cu_feature_are_not_in1_findings(tmp_path):
    pcb, gerbers, _ = save(tmp_path)
    found = review(gerbers, pcb)

    assert {o.net for o in found.overlaps if o.layer == "F.Cu"} == {"HV_NEG"}
    assert {o.net for o in found.overlaps if o.layer == "In2.Cu"} == {"DRV_NEG", "GND"}
    assert "B.Cu" not in {o.layer for o in found.overlaps}

    # Both traps are real: each projects 0.072 mm2 onto the strip, and the
    # B.Cu feature is geometrically the F.Cu finding's own twin.
    members = plots()
    strip = _strip(members)
    (same_net,) = [f for f in _features(members, "F.Cu") if f.net == NET]
    (beyond,) = [f for f in _features(members, "B.Cu") if f.net == "HV_NEG"]
    (front,) = [f for f in _features(members, "F.Cu") if f.net == "HV_NEG"]
    assert strip.intersection(same_net.geometry).area == pytest.approx(0.072, abs=1e-9)
    assert strip.intersection(beyond.geometry).area == pytest.approx(0.072, abs=1e-9)
    assert beyond.geometry.equals(front.geometry)
    (reported,) = [o for o in found.overlaps if o.net == "HV_NEG"]
    assert reported.layer == "F.Cu" and reported.point_mm == (CROSSINGS["HV_NEG"], Y)


def test_clear_polarity_aperture_removes_the_overlap_and_keeps_the_net_of_surviving_parts(
    tmp_path,
):
    pcb, gerbers, _ = save(tmp_path / "open", plots(aperture=False))
    (open_crossing,) = [o for o in review(gerbers, pcb).overlaps if o.net == "AUX"]
    assert open_crossing.area_mm2 == pytest.approx(0.072, abs=1e-9)
    assert open_crossing.point_mm == (CROSSINGS["AUX"], Y)
    assert [s.stress_v for s in open_crossing.states] == [115.0, 0.0]

    pcb, gerbers, _ = save(tmp_path / "aperture")
    found = review(gerbers, pcb)
    assert "AUX" not in {o.net for o in found.overlaps}
    assert len(found.overlaps) == 4

    # The aperture erased only the crossing: the two surviving parts of the
    # one AUX stroke still carry the net, and neither touches the strip.
    members = plots()
    strip = _strip(members)
    (surviving,) = [f for f in _features(members, "F.Cu") if f.net == "AUX"]
    assert surviving.geometry.geom_type == "MultiPolygon"
    above, below = sorted(surviving.geometry.geoms, key=lambda part: part.bounds[1])
    assert above.bounds[3] < Y - STRIP / 2 < Y + STRIP / 2 < below.bounds[1]
    assert strip.intersection(surviving.geometry).is_empty
    assert surviving.geometry.area == pytest.approx(
        4.0 * FOREIGN + math.pi * (FOREIGN / 2) ** 2 - 0.5 * FOREIGN, abs=1e-6
    )


def test_adjacent_plane_is_reported_per_connected_intersection_with_interior_points(tmp_path):
    pcb, gerbers, _ = save(tmp_path)
    found = review(gerbers, pcb)
    plane = [o for o in neighbor(found, "In2.Cu").overlaps if o.net == "GND"]

    assert [o.kind for o in plane] == ["region", "region"]
    half_disc = math.pi * (STRIP / 2) ** 2 / 2
    expected = sorted(
        [(WINDOW[0] - 0.5) * STRIP + half_disc, (9.5 - WINDOW[1]) * STRIP + half_disc]
    )
    assert sorted(o.area_mm2 for o in plane) == pytest.approx(expected, abs=1e-6)
    left, right = sorted(plane, key=lambda o: o.point_mm[0])
    assert left.point_mm[0] < WINDOW[0] < WINDOW[1] < right.point_mm[0]
    assert {s.stress_v for o in plane for s in o.states} == {0.0, 120.0}

    # Each witness is inside its own connected piece, and the same again.
    members = plots()
    pieces = _strip(members).intersection(
        [f for f in _features(members, "In2.Cu") if f.net == "GND"][0].geometry
    )
    assert pieces.geom_type == "MultiPolygon" and len(pieces.geoms) == 2
    for overlap in plane:
        (piece,) = [p for p in pieces.geoms if p.covers(Point(*overlap.point_mm))]
        assert piece.area == pytest.approx(overlap.area_mm2, abs=1e-9)
    again = review(gerbers, pcb)
    assert [o.to_dict() for o in neighbor(again, "In2.Cu").overlaps if o.net == "GND"] == [
        o.to_dict() for o in plane
    ]


# --------------------------------------------------------------------------- the stack


def test_dielectric_plies_between_neighbours_come_from_the_board_stackup(tmp_path):
    pcb, gerbers, _ = save(tmp_path / "explicit", stackup="explicit")
    found = review(gerbers, pcb)
    front, inner = neighbor(found, "F.Cu"), neighbor(found, "In2.Cu")
    assert front.dielectric.status == EXPLICIT
    assert front.dielectric.thickness_mm == 0.2
    assert front.dielectric.plies == (
        {"name": "dielectric 1", "material": "FR4", "thickness_mm": 0.2},
    )
    assert inner.dielectric.thickness_mm == 1.0
    assert [ply["name"] for ply in inner.dielectric.plies] == ["dielectric 2"]
    assert found.missing()["dielectrics"] == []

    pcb, gerbers, _ = save(tmp_path / "sublayers", stackup="sublayers")
    plies = neighbor(review(gerbers, pcb), "In2.Cu").dielectric
    assert plies.status == EXPLICIT
    assert plies.thickness_mm == pytest.approx(0.21)
    assert [ply["name"] for ply in plies.plies] == ["dielectric 2", "dielectric 2 (sublayer 2)"]


def test_board_without_a_stackup_reports_the_dimension_as_unknown(tmp_path):
    pcb, gerbers, _ = save(tmp_path, stackup="none")
    found = review(gerbers, pcb)
    assert found.stack_explicit is False
    for measured in found.neighbors:
        assert measured.dielectric.status == UNKNOWN
        assert measured.dielectric.thickness_mm is None
    missing = found.missing()["dielectrics"]
    assert {tuple(item["between"]) for item in missing} == {
        ("In1.Cu", "F.Cu"),
        ("In1.Cu", "In2.Cu"),
    }
    assert all("declares no stackup" in item["reason"] for item in missing)
    assert found.coverage() == {
        "status": INCOMPLETE,
        "reasons": [
            "F.Cu:unknown_dielectric",
            "In2.Cu:unknown_dielectric",
            "In2.Cu:unknown_potential",
        ],
    }
    # The overlaps themselves do not depend on the stack.
    assert len(found.overlaps) == 4


def test_unknown_potential_is_reported_explicitly_and_leaves_coverage_incomplete(tmp_path):
    pcb, gerbers, _ = save(tmp_path)
    found = review(gerbers, pcb)
    assert found.missing()["potentials"] == [
        {
            "state": "startup",
            "nets": ["DRV_NEG"],
            "subject": "In1.Cu",
            "layer": "In2.Cu",
            "point_mm": [CROSSINGS["DRV_NEG"], Y],
        }
    ]
    assert neighbor(found, "In2.Cu").problems == [UNKNOWN_POTENTIAL]
    assert found.coverage() == {"status": INCOMPLETE, "reasons": ["In2.Cu:unknown_potential"]}
    assert found.summary() == {"overlaps": 4, "unknown_stress": 1, "max_stress_v": 307.0}

    every_net = OperatingStateManifest.from_dict(
        {"states": {"mains_negative": dict(STATES["states"]["mains_negative"]["nets"])}}
    )
    closed = review(gerbers, pcb, states=every_net)
    assert closed.coverage() == {"status": COMPLETE, "reasons": []}
    assert closed.summary() == {"overlaps": 4, "unknown_stress": 0, "max_stress_v": 307.0}


def test_unattributed_copper_under_the_selection_is_a_coverage_gap_not_a_guess(tmp_path):
    pcb, gerbers, _ = save(tmp_path, plots(unattributed=True))
    found = review(gerbers, pcb)
    assert {o.net for o in found.overlaps} == {"HV_NEG", "GND", "DRV_NEG"}
    assert found.missing()["unattributed"] == [{"layer": "F.Cu", "overlapping_objects": 1}]
    assert neighbor(found, "F.Cu").problems == [UNATTRIBUTED_COPPER]


def test_a_missing_adjacent_plot_is_reported_and_the_other_side_is_still_measured(tmp_path):
    pcb, gerbers, _ = save(tmp_path, plots(layers=("F.Cu", "In1.Cu", "B.Cu")))
    found = review(gerbers, pcb)
    front, inner = neighbor(found, "F.Cu"), neighbor(found, "In2.Cu")
    assert front.status == COMPLETE and len(front.overlaps) == 1
    assert inner.status == INCOMPLETE
    assert inner.problems == [MISSING_ARTWORK]
    assert inner.member is None and inner.overlaps == []
    assert found.missing()["artwork"] == [
        {"layer": "In2.Cu", "reason": "no archive member for this layer"}
    ]
    assert found.coverage()["reasons"] == ["In2.Cu:missing_artwork"]


def test_plot_made_for_another_layer_is_not_read_as_the_layer_its_name_claims(tmp_path):
    members = plots()
    members[member("In2.Cu")] = members[member("F.Cu")].replace(FUNCTION["F.Cu"], FUNCTION["B.Cu"])
    pcb, gerbers, _ = save(tmp_path, members)
    found = review(gerbers, pcb)
    inner = neighbor(found, "In2.Cu")
    assert inner.problems == [MISSING_ARTWORK]
    assert "not the layer its name claims" in inner.details[0]
    assert inner.overlaps == []
    assert neighbor(found, "F.Cu").status == COMPLETE


def test_unreadable_adjacent_plot_is_reported_not_guessed(tmp_path):
    members = plots()
    members[member("In2.Cu")] = "%FSLAX46Y46*%\n%MOMM*%\nG04 no end*\n"
    pcb, gerbers, _ = save(tmp_path, members)
    found = review(gerbers, pcb)
    inner = neighbor(found, "In2.Cu")
    assert inner.problems == [MISSING_ARTWORK]
    assert found.missing()["artwork"] == [
        {"layer": "In2.Cu", "reason": "unreadable Gerber: Incomplete Gerber layer"}
    ]
    assert neighbor(found, "F.Cu").status == COMPLETE


# --------------------------------------------------------------------------- subjects


def test_a_subject_without_the_net_is_reported_and_an_unknown_layer_is_refused(tmp_path):
    pcb, gerbers, _ = save(tmp_path)
    found = review(gerbers, pcb, layer="B.Cu")
    (subject,) = found.subjects
    assert (subject.layer, subject.status) == ("B.Cu", NO_COPPER)
    assert "no attributed copper" in subject.problem
    assert subject.neighbors == []
    assert found.coverage() == {"status": INCOMPLETE, "reasons": ["B.Cu:no_copper"]}
    assert found.missing()["potentials"] == []
    with pytest.raises(ValueError, match="not a copper layer"):
        review(gerbers, pcb, layer="F.SilkS")


def test_without_a_layer_every_copper_layer_carrying_the_net_is_a_subject(tmp_path):
    pcb, gerbers, _ = save(tmp_path)
    found = review(gerbers, pcb, layer=None)
    assert [s.layer for s in found.subjects] == ["F.Cu", "In1.Cu"]
    (below,) = found.subjects[0].neighbors
    assert below.layer == "In1.Cu" and below.overlaps == []
    assert len(found.overlaps) == 4


def test_unreadable_subject_layer_is_reported_as_artwork_not_as_no_copper(tmp_path):
    members = plots()
    members[member("In1.Cu")] = "%MOMM*%\nM02*\n"
    pcb, gerbers, _ = save(tmp_path, members)
    found = review(gerbers, pcb)
    (subject,) = found.subjects
    assert (subject.layer, subject.status) == ("In1.Cu", MISSING_ARTWORK)
    assert "Incomplete Gerber layer" in subject.problem
    assert found.coverage() == {"status": INCOMPLETE, "reasons": ["In1.Cu:missing_artwork"]}


# --------------------------------------------------------------------------- saved input


def test_saved_directory_zip_and_mapping_inputs_give_the_same_review(tmp_path):
    pcb, gerbers, states = save(tmp_path / "dir")
    zipped = save(tmp_path / "zip", zipped=True)
    manifest = OperatingStateManifest.load(states)

    from_dir = review_adjacent_overlaps(gerbers, pcb, NET, manifest, layer="In1.Cu")
    from_zip = review_adjacent_overlaps(zipped[1], zipped[0], NET, manifest, layer="In1.Cu")
    from_mapping = review_adjacent_overlaps(plots(), pcb, NET, manifest, layer="In1.Cu")
    assert from_dir.to_dict() == from_zip.to_dict() == from_mapping.to_dict()
    assert from_dir.neighbors[0].member == member("F.Cu")
    assert len(from_dir.neighbors[0].sha256) == 64

    # Members known by their KiCad names alone (no X2 file attributes) read the same.
    by_name = review_adjacent_overlaps(plots(x2=False), pcb, NET, manifest, layer="In1.Cu")
    assert [o.to_dict() for o in by_name.overlaps] == [o.to_dict() for o in from_dir.overlaps]


def test_committed_fixture_is_the_synthetic_board():
    fixture = Path(__file__).parent / "fixtures" / "adjacent_overlap"
    found = review_adjacent_overlaps(
        fixture / "gerbers",
        fixture / f"{BOARD}.kicad_pcb",
        NET,
        OperatingStateManifest.load(fixture / "states.yaml"),
        layer="In1.Cu",
    )
    crossings = {(o.layer, o.net): o for o in found.overlaps if o.kind == "trace"}
    assert set(crossings) == {("F.Cu", "HV_NEG"), ("In2.Cu", "DRV_NEG")}
    assert crossings[("F.Cu", "HV_NEG")].point_mm == (CROSSINGS["HV_NEG"], Y)
    assert crossings[("F.Cu", "HV_NEG")].area_mm2 == pytest.approx(0.072, abs=1e-9)
    assert [s.stress_v for s in crossings[("F.Cu", "HV_NEG")].states] == [307.0, 17.0]
    assert crossings[("In2.Cu", "DRV_NEG")].point_mm == (CROSSINGS["DRV_NEG"], Y)
    assert [s.stress_v for s in crossings[("In2.Cu", "DRV_NEG")].states] == [240.0, None]
    assert found.summary() == {"overlaps": 4, "unknown_stress": 1, "max_stress_v": 307.0}
    assert neighbor(found, "F.Cu").dielectric.thickness_mm == 0.2
    assert neighbor(found, "In2.Cu").dielectric.thickness_mm == 1.0
    assert {o.layer for o in found.overlaps} == {"F.Cu", "In2.Cu"}


# --------------------------------------------------------------------------- the CLI


def test_cli_prints_the_review_as_json_and_as_text(tmp_path, capsys, monkeypatch):
    from kicad_tools.cli.analyze_cmd import main

    monkeypatch.setenv("COLUMNS", "250")
    pcb, gerbers, states = save(tmp_path)
    base = ["adjacent-overlap", str(pcb), str(gerbers), "--net", NET, "--states", str(states)]

    assert main([*base, "--layer", "In1.Cu", "--format", "json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["selected_net"] == NET
    assert document["summary"] == {"overlaps": 4, "unknown_stress": 1, "max_stress_v": 307.0}
    assert document["coverage"]["status"] == INCOMPLETE
    assert document["scope"]["stack"]

    assert main(base) == 0
    out = capsys.readouterr().out
    for text in (
        "Adjacent-Layer Copper Overlap: SENSE",
        "dielectric (mm)",
        "area (mm2)",
        "In1.Cu",
        "F.Cu",
        "HV_NEG",
        "0.072000",
        "(2.15, -1.12)",
        "307 V",
        "17 V",
        "unknown",
        "Missing data:",
        "startup: no declared potential for DRV_NEG (In1.Cu over In2.Cu at (5.15, -1.12))",
        "coverage=incomplete",
        "reasons: In2.Cu:unknown_potential",
        "not an insulation verdict",
        "qualified solid-insulation construction",
    ):
        assert text in out, text


def test_cli_refuses_input_the_review_cannot_run_on(tmp_path, capsys):
    from kicad_tools.cli.analyze_cmd import main

    pcb, gerbers, states = save(tmp_path)
    base = ["adjacent-overlap", str(pcb), str(gerbers), "--states", str(states)]

    assert main([*base, "--net", "NOPE"]) == 1
    assert "no attributed copper on any copper layer" in capsys.readouterr().err
    assert main([*base, "--net", NET, "--layer", "In9.Cu"]) == 1
    assert "not a copper layer" in capsys.readouterr().err
    assert main([*base, "--net", NET, "--layer", "B.Cu"]) == 1
    assert "no attributed copper on B.Cu" in capsys.readouterr().err
    assert main([*base, "--net", NET, "--states", str(tmp_path / "missing.yaml")]) == 1
    assert "not found" in capsys.readouterr().err
    (tmp_path / "bad.yaml").write_text("states: {startup: {A: not-a-voltage}}\n")
    assert main([*base, "--net", NET, "--states", str(tmp_path / "bad.yaml")]) == 1
    assert "invalid operating-state manifest" in capsys.readouterr().err
    wrong = ["adjacent-overlap", str(gerbers), str(pcb), "--net", NET, "--states", str(states)]
    assert main(wrong) == 1
    assert "Expected .kicad_pcb file" in capsys.readouterr().err
    assert main([*base, "--net", NET, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["selected_net"] == NET


# --------------------------------------------------------------------------- layer order, In2.Cu


def _in2_subject_members() -> dict[str, str]:
    """The plots with the SENSE strip moved onto In2.Cu (B.Cu keeps its HV_NEG crossing)."""
    members = plots()
    gerber = Gerber("In2.Cu")
    gerber.net(NET)
    gerber.stroke((0.5, Y), (9.5, Y), STRIP)
    gerber.reset()
    members[member("In2.Cu")] = gerber.text()
    return members


def test_in2_cu_subject_is_measured_against_in1_cu_and_b_cu(tmp_path):
    pcb, gerbers, _ = save(tmp_path, _in2_subject_members())
    found = review(gerbers, pcb, layer="In2.Cu")

    assert [n.layer for n in found.neighbors] == ["In1.Cu", "B.Cu"]
    assert neighbor(found, "In1.Cu").dielectric.thickness_mm == 1.0
    assert neighbor(found, "B.Cu").dielectric.thickness_mm == 0.2
    (back,) = neighbor(found, "B.Cu").overlaps
    assert back.net == "HV_NEG" and back.layer == "B.Cu"
    assert back.area_mm2 == pytest.approx(0.072, abs=1e-9)


@pytest.mark.parametrize("kind", ["mixed", "layer-ids"])
@pytest.mark.parametrize("stackup", ["explicit", "none"])
def test_copper_order_is_physical_for_mixed_layers_and_kicad_layer_id_order(
    tmp_path, kind, stackup
):
    pcb, gerbers, _ = save(tmp_path, stackup=stackup)
    text = pcb.read_text()
    declared = """\
		(0 "F.Cu" signal)
		(1 "In1.Cu" signal)
		(2 "In2.Cu" power)
		(31 "B.Cu" signal)
"""
    if kind == "mixed":
        replacement = declared.replace('(2 "In2.Cu" power)', '(2 "In2.Cu" mixed)')
    else:
        replacement = """\
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(4 "In1.Cu" signal)
		(6 "In2.Cu" power)
"""
    assert declared in text
    pcb.write_text(text.replace(declared, replacement))

    found = review(gerbers, pcb, layer="In2.Cu" if kind == "mixed" else "In1.Cu")
    assert found.copper_order == ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
    subject = review(gerbers, pcb, layer="In1.Cu")
    assert [n.layer for n in subject.neighbors] == ["F.Cu", "In2.Cu"]


@pytest.mark.parametrize(
    "text",
    [
        "%TF.FileFunction,Soldermask,Top*%\n",
        "%TF.FileFunction,Copper,L5,Inr*%\n",
    ],
)
def test_a_contradicting_file_function_is_a_mismatch(text):
    order = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
    claimed, why = _claims("board-In2_Cu.g2", text, order)
    assert claimed == frozenset({"In2.Cu"}) and why is not None


def test_inner_file_function_names_its_layer_not_a_position():
    claimed, why = _claims("plot.gbr", "%TF.FileFunction,Copper,In1*%\n", ("F.Cu", "B.Cu"))
    assert claimed == frozenset() and why is None
    claimed, why = _claims(
        "plot.gbr", "%TF.FileFunction,Copper,In2,Inr*%\n", ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
    )
    assert claimed == frozenset({"In2.Cu"}) and why is None
