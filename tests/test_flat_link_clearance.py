"""Nominal clearance of installed flat links against the shipped films (Issue #11078).

A synthetic two-face X2 archive with its Excellon members and an Edge.Cuts
outline supplies the minimal fixture of the issue's test plan: two plated bores
4.854 mm apart, an asymmetric two-eye hull, a front-only neighbouring track and
an offset rear neutral pad. The controls are the expected regressions: a
mirrored placement, a wrong hole, a wrong net, incomplete plots, a radial
solder envelope, and the round-wire reinforcement results staying unchanged.
"""

from __future__ import annotations

import hashlib
import json
import math
import zipfile
from pathlib import Path

import pytest
from shapely.geometry import Point, Polygon  # type: ignore[import-untyped]
from shapely.ops import unary_union  # type: ignore[import-untyped]

from kicad_tools.export.flat_link_clearance import (
    measure_flat_link_clearance,
    read_flat_link_sidecar,
)

# --------------------------------------------------------------------------- film writers

FORMAT = (
    "%FSLAX46Y46*%\n"
    "G04 Gerber Fmt 4.6, Leading zero omitted, Abs format (unit mm)*\n"
    "%MOMM*%\n"
    "%LPD*%\n"
    "G01*\n"
)
FILE_FUNCTION = {
    "F.Cu": "Copper,L1,Top",
    "B.Cu": "Copper,L4,Bot",
    "F.Mask": "Soldermask,Top",
    "B.Mask": "Soldermask,Bot",
    "Edge.Cuts": "Profile,PF",
}
POLARITY = {
    "F.Cu": "Positive",
    "B.Cu": "Positive",
    "F.Mask": "Negative",
    "B.Mask": "Negative",
    "Edge.Cuts": "Positive",
}
EXTENSION = {"F.Cu": "gtl", "B.Cu": "gbl", "F.Mask": "gts", "B.Mask": "gbs", "Edge.Cuts": "gm1"}

E1, E2 = (10.0, 10.0), (14.854, 10.0)
NET = "PGND"
FRONT_TRACK = ((9.0, 8.0), (17.0, 8.0))
REAR_PAD = (18.5, 10.0)
EDGE = (5.0, 5.0, 40.0, 30.0)
# An L-shaped flat pattern: a 7.2 x 2.0 mm body with a 2.0 x 1.0 mm tab above
# its right end only, so a mirror about the eye axis moves the hull.
HULL = [(8.8, 9.0), (14.0, 9.0), (14.0, 8.0), (16.0, 8.0), (16.0, 11.0), (8.8, 11.0)]
ALLOWANCES = {"profile": 0.1, "registration": 0.05, "solder": 0.3, "board_edge": 1.0}
OFFSET = 0.45
ZERO = dict.fromkeys(ALLOWANCES, 0.0)


def _at(x: float, y: float) -> str:
    """A y-down sheet coordinate as a Gerber (y-up) integer coordinate."""
    return f"X{int(round(x * 1_000_000))}Y{-int(round(y * 1_000_000))}"


def _drill_at(x: float, y: float) -> str:
    """A y-down sheet coordinate as a decimal Excellon (y-up) coordinate."""

    def number(value: float) -> str:
        text = f"{value:.6f}".rstrip("0")
        return text + "0" if text.endswith(".") else text

    return f"X{number(x)}Y{number(-y)}"


class Gerber:
    def __init__(self, layer: str) -> None:
        self.layer = layer
        self.apertures: dict[str, int] = {}
        self.body: list[str] = []

    def aperture(self, template: str) -> str:
        self.apertures.setdefault(template, 10 + len(self.apertures))
        return f"D{self.apertures[template]}*"

    def flash(self, x: float, y: float, template: str) -> None:
        self.body.append(f"{self.aperture(template)}\n{_at(x, y)}D03*")

    def stroke(self, start: tuple[float, float], end: tuple[float, float], width: float) -> None:
        self.body.append(f"{self.aperture(f'C,{width:.6f}')}\n{_at(*start)}D02*\n{_at(*end)}D01*")

    def attribute(self, net: str | None = None, pad=None, component=None) -> None:
        if component is not None:
            self.body.append(f"%TO.C,{component}*%")
        if pad is not None:
            self.body.append(f"%TO.P,{pad[0]},{pad[1]}*%")
        if net is not None:
            self.body.append(f"%TO.N,{net}*%")

    def reset(self) -> None:
        self.body.append("%TD*%")

    def text(self) -> str:
        header = (
            "%TF.GenerationSoftware,KiCad,Pcbnew,10.0.6*%\n"
            f"%TF.FileFunction,{FILE_FUNCTION[self.layer]}*%\n"
            f"%TF.FilePolarity,{POLARITY[self.layer]}*%\n"
        )
        apertures = "".join(
            f"%ADD{number}{template}*%\n" for template, number in self.apertures.items()
        )
        return header + FORMAT + apertures + "\n".join(self.body) + "\nM02*\n"


def _rect(width: float, height: float) -> str:
    return f"R,{width:.6f}X{height:.6f}"


NEUTRAL_PAD = _rect(1.0, 1.0)


def copper_back(*, pad=NEUTRAL_PAD, unattributed=False) -> str:
    """The installed face: the eyes' pads and the offset neutral pad."""
    g = Gerber("B.Cu")
    g.attribute(net=NET)
    g.flash(*E1, "C,2.400000")
    g.flash(*E2, "C,2.400000")
    g.reset()
    # A plotted "no net": the attribute is present and empty.
    g.attribute(net="", pad=("J9", "1"), component="J9")
    g.flash(*REAR_PAD, pad)
    g.reset()
    if unattributed:
        g.flash(17.0, 10.0, _rect(0.4, 0.4))
    return g.text()


def copper_front(*, track_width=0.6) -> str:
    """The other face: the eyes' pads again and the front-only neighbouring track."""
    g = Gerber("F.Cu")
    g.attribute(net=NET)
    g.flash(*E1, "C,2.400000")
    g.flash(*E2, "C,2.400000")
    g.reset()
    g.attribute(net="VBUS")
    g.stroke(*FRONT_TRACK, track_width)
    g.reset()
    return g.text()


def mask_back(*, opening=NEUTRAL_PAD) -> str:
    g = Gerber("B.Mask")
    g.flash(*E1, "C,2.600000")
    g.flash(*E2, "C,2.600000")
    g.attribute(component="J9")
    g.flash(*REAR_PAD, opening)
    g.reset()
    return g.text()


def mask_front(*, eye_openings=True) -> str:
    g = Gerber("F.Mask")
    if eye_openings:
        g.flash(*E1, "C,2.600000")
        g.flash(*E2, "C,2.600000")
    return g.text()


def edge_cuts() -> str:
    g = Gerber("Edge.Cuts")
    x0, y0, x1, y1 = EDGE
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for a, b in zip(corners, corners[1:], strict=False):
        g.stroke(a, b, 0.1)
    return g.text()


def pth_drill() -> str:
    return (
        "M48\n"
        "; #@! TF.CreationDate,2026-11-30T15:00:00+00:00\n"
        "; FORMAT={-:-/ absolute / metric / decimal}\n"
        "; #@! TF.FileFunction,Plated,1,4,PTH\n"
        "FMAT,2\n"
        "METRIC\n"
        "; #@! TA.APERFUNCTION,Plated,PTH,ComponentDrill\n"
        "T1C1.200000\n"
        "; #@! TA.APERFUNCTION,Plated,PTH,ViaDrill\n"
        "T2C0.300000\n"
        "%\nG90\nG05\n"
        f"T1\n{_drill_at(*E1)}\n{_drill_at(*E2)}\n"
        f"T2\n{_drill_at(30.0, 20.0)}\n"
        "M30\n"
    )


def npth_drill() -> str:
    return (
        "M48\n"
        "; FORMAT={-:-/ absolute / metric / decimal}\n"
        "; #@! TF.FileFunction,NonPlated,1,4,NPTH\n"
        "FMAT,2\n"
        "METRIC\n"
        "; #@! TA.APERFUNCTION,NonPlated,NPTH,ComponentDrill\n"
        "T1C3.200000\n"
        "%\nG90\nG05\n"
        f"T1\n{_drill_at(30.0, 12.0)}\n"
        "M30\n"
    )


def member_name(layer: str) -> str:
    return f"board-{layer.replace('.', '_')}.{EXTENSION[layer]}"


def texts(**overrides: str) -> dict[str, str]:
    """The nominal film's members, drills included; ``None`` drops a member."""
    layers = {
        "F.Cu": copper_front(),
        "B.Cu": copper_back(),
        "F.Mask": mask_front(),
        "B.Mask": mask_back(),
        "Edge.Cuts": edge_cuts(),
    }
    layers.update({k: v for k, v in overrides.items() if k in layers})
    members = {member_name(layer): text for layer, text in layers.items() if text is not None}
    members.update({k: v for k, v in overrides.items() if k not in layers})
    return {name: text for name, text in members.items() if text is not None}


def wide_texts() -> dict[str, str]:
    """The maximum-width film: a wider front track and a larger rear pad."""
    return texts(
        **{
            "F.Cu": copper_front(track_width=1.0),
            "B.Cu": copper_back(pad=_rect(1.4, 1.4)),
            "B.Mask": mask_back(opening=_rect(1.4, 1.4)),
        }
    )


def write_archive(path: Path, members: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return path


def link(**overrides) -> dict:
    """One flat-link record: the B.Fab outline, both eyes and the allowances."""
    record = {
        "label": "C110-LINK1",
        "face": "B",
        "outline_mm": [list(point) for point in HULL],
        "eyes": [
            {"x": E1[0], "y": E1[1], "net": NET},
            {"x": E2[0], "y": E2[1], "net": NET},
        ],
        "allowances_mm": dict(ALLOWANCES),
    }
    record.update(overrides)
    return record


def shifted(records, dx, dy):
    out = []
    for record in records:
        moved = dict(record)
        moved["outline_mm"] = [[x + dx, y + dy] for x, y in record["outline_mm"]]
        moved["eyes"] = [{**eye, "x": eye["x"] + dx, "y": eye["y"] + dy} for eye in record["eyes"]]
        out.append(moved)
    return out


def mirrored(records, axis_x):
    """A record mirrored about a vertical axis: the footprint's local pattern un-mirrored."""
    out = []
    for record in records:
        moved = dict(record)
        moved["outline_mm"] = [[2 * axis_x - x, y] for x, y in record["outline_mm"]]
        moved["eyes"] = [{**eye, "x": 2 * axis_x - eye["x"]} for eye in record["eyes"]]
        out.append(moved)
    return out


def face(result, film, side):
    return next(f for f in result["films"][film]["faces"] if f["face"] == side)


def eye(result, number, label="C110-LINK1"):
    the_link = next(l for l in result["links"] if l["label"] == label)
    return next(e for e in the_link["eyes"] if e["eye"] == number)


@pytest.fixture
def nominal(tmp_path: Path) -> Path:
    return write_archive(
        tmp_path / "gerbers" / "gerbers.zip",
        texts(**{"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}),
    )


@pytest.fixture
def max_width(tmp_path: Path) -> Path:
    return write_archive(tmp_path / "films" / "max-width.zip", wide_texts())


# --------------------------------------------------------------------------- the minimal fixture


def test_front_interference_and_rear_clearance_are_named_per_face(nominal, max_width):
    report = measure_flat_link_clearance(
        nominal, [link()], films={"max_width": max_width}
    ).to_dict()

    assert report["schema"] == "kct.flat-link-clearance.v1"
    assert report["coverage"] == "complete", report
    assert report["plot_origin_mm"] == [0.0, 0.0]
    assert sorted(report["films"]) == ["max_width", "nominal"]
    (the_link,) = report["links"]
    assert (the_link["label"], the_link["face"], the_link["status"]) == (
        "C110-LINK1",
        "B",
        "complete",
    )
    assert the_link["outline_mm"] == [list(p) for p in HULL]
    assert the_link["eyes"][0]["drill"]["diameter_mm"] == 1.2
    assert the_link["eyes"][1]["drill"]["center_mm"] == [14.854, 10.0]
    assert [m["member"] for m in report["drill"]["members"]] == ["board-NPTH.drl", "board-PTH.drl"]
    assert report["drill"]["members"][1]["sha256"] == _sha(nominal, "board-PTH.drl")

    rear = face(the_link, "nominal", "B")
    assert rear["installed"] is True
    assert rear["all_copper"]["distance_mm"] == pytest.approx(1.55, abs=1e-6)
    assert (rear["all_copper"]["net"], rear["all_copper"]["pad"]) == ("", "J9/1")
    assert rear["all_copper"]["members"]["copper"]["member"] == "board-B_Cu.gbl"
    assert rear["all_copper"]["members"]["copper"]["sha256"] == _sha(nominal, "board-B_Cu.gbl")
    assert rear["exposed"]["distance_mm"] == pytest.approx(1.55, abs=1e-6)

    front = face(the_link, "nominal", "F")
    assert front["installed"] is False
    assert front["all_copper"]["distance_mm"] == 0.0
    assert front["all_copper"]["overlap_mm2"] > 0
    assert (front["all_copper"]["net"], front["all_copper"]["detail"]) == ("VBUS", "track")
    assert front["all_copper"]["members"]["copper"]["sha256"] == _sha(nominal, "board-F_Cu.gtl")

    # The maximum-width film is measured on its own members.
    wide_rear = face(the_link, "max_width", "B")
    assert wide_rear["all_copper"]["distance_mm"] == pytest.approx(1.35, abs=1e-6)
    assert wide_rear["all_copper"]["members"]["copper"]["sha256"] == _sha(
        max_width, "board-B_Cu.gbl"
    )
    assert face(the_link, "max_width", "F")["all_copper"]["distance_mm"] == 0.0

    edge = the_link["films"]["nominal"]["board_edge"]
    assert edge["distance_mm"] == pytest.approx(2.55, abs=1e-6)
    assert edge["allowance_mm"] == 1.0
    assert edge["margin_mm"] == pytest.approx(1.55, abs=1e-6)
    assert edge["outside_board"] is False and edge["crosses_edge"] is False
    assert edge["members"]["edge"]["sha256"] == _sha(nominal, "board-Edge_Cuts.gm1")
    assert the_link["films"]["max_width"]["board_edge"]["members"]["edge"]["sha256"] == _sha(
        max_width, "board-Edge_Cuts.gm1"
    )

    # The user's tolerances are echoed, with the hull they produce.
    assert the_link["allowances_mm"] == ALLOWANCES
    assert the_link["hull"]["offset_mm"] == pytest.approx(0.45)
    assert the_link["hull"]["bounds_mm"] == pytest.approx(
        [8.8 - OFFSET, 8.0 - OFFSET, 16.0 + OFFSET, 11.0 + OFFSET]
    )
    assert the_link["hull"]["hull_area_mm2"] == pytest.approx(
        Polygon(HULL).buffer(OFFSET).area, rel=1e-6
    )
    assert the_link["placement"]["registration"] == "registered"


def _sha(path: Path, member: str) -> str:
    with zipfile.ZipFile(path) as zf:
        return hashlib.sha256(zf.read(member)).hexdigest()


def test_no_ampacity_or_thermal_credit_is_derived(nominal):
    report = measure_flat_link_clearance(nominal, [link()])
    data = report.to_dict()
    assert data["verdict"] is None
    assert "no clearance or ampacity verdict" in data["scope"]
    assert "no ampacity, thermal or electrical credit" in data["statement"]
    assert "current sharing" in data["statement"] and "independent evidence" in data["statement"]
    entry = report.preflight_result()
    assert entry.status == "OK" and entry.name == "flat_link_clearance"
    assert "no verdict" in entry.message


def test_eyes_register_to_plated_bores_and_their_net(nominal):
    data = measure_flat_link_clearance(nominal, [link()]).to_dict()
    for number in (1, 2):
        measured = eye(data, number)
        assert measured["status"] == "complete"
        assert measured["net"] == NET
        assert measured["drill"]["plated"] is True
        assert measured["drill"]["offset_mm"] == 0.0
        assert measured["drill"]["member"] == "board-PTH.drl"
        assert measured["solder_opening"]["status"] == "complete"
        assert measured["solder_opening"]["member"] == "board-B_Mask.gbs"


# --------------------------------------------------------------------------- the expected regressions


def test_mirrored_placement_is_unregistered_and_names_the_eye(nominal):
    data = measure_flat_link_clearance(nominal, mirrored([link()], axis_x=E1[0])).to_dict()

    the_link = data["links"][0]
    assert data["coverage"] == "incomplete"
    assert the_link["status"] == "incomplete"
    assert the_link["reason"] == "no_drill_at_eye"
    assert "eye 2" in the_link["detail"]
    second = eye(data, 2)
    assert second["reason"] == "no_drill_at_eye"
    assert "4.854 mm away" in second["detail"]
    assert the_link["placement"]["registration"] == "unregistered"
    # Nothing about the hull's position is proven, so no face or edge is measured.
    for film in the_link["films"].values():
        for measured in film["faces"]:
            assert measured["status"] == "incomplete"
            assert measured["all_copper"]["distance_mm"] is None
        assert film["board_edge"]["status"] == "incomplete"
        assert film["board_edge"]["distance_mm"] is None


def test_a_mirror_about_the_eye_axis_is_declared_not_proven(nominal):
    """The films cannot see the flat pattern: a hull flipped about its eye axis stays a declaration."""
    axis = (E1[0] + E2[0]) / 2
    data = measure_flat_link_clearance(nominal, mirrored([link()], axis_x=axis)).to_dict()

    the_link = data["links"][0]
    assert the_link["placement"]["registration"] == "registered"
    assert "not proven" in the_link["placement"]["orientation"]
    assert the_link["placement"]["detail"] != ""


def test_wrong_hole_is_refused(nominal):
    on_npth = link(eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {"x": 30.0, "y": 12.0, "net": NET}])
    data = measure_flat_link_clearance(nominal, [on_npth]).to_dict()
    assert eye(data, 2)["reason"] == "non_plated_drill"
    assert data["links"][0]["status"] == "incomplete"
    assert data["links"][0]["reason"] == "non_plated_drill"

    in_open_board = link(
        eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {"x": 12.0, "y": 14.0, "net": NET}]
    )
    data = measure_flat_link_clearance(nominal, [in_open_board]).to_dict()
    assert eye(data, 2)["reason"] == "no_drill_at_eye"
    assert "eye 2" in data["links"][0]["detail"]


def test_wrong_net_is_refused_and_names_the_eye(nominal):
    wrong = link(
        eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {"x": E2[0], "y": E2[1], "net": "VBUS"}]
    )
    data = measure_flat_link_clearance(nominal, [wrong]).to_dict()
    second = eye(data, 2)
    assert second["reason"] == "net_mismatch"
    assert NET in second["detail"] and "VBUS" in second["detail"]
    assert data["links"][0]["reason"] == "net_mismatch"
    assert "eye 2" in data["links"][0]["detail"]

    ghost = link(
        eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {"x": E2[0], "y": E2[1], "net": "GHOST"}]
    )
    data = measure_flat_link_clearance(nominal, [ghost]).to_dict()
    assert eye(data, 2)["reason"] == "net_mismatch"
    assert "GHOST" in data["links"][0]["detail"] and NET in data["links"][0]["detail"]

    # A plated via bore with no copper plotted around it: the declared net
    # is not on the face at all, or is plotted elsewhere but not here.
    on_via = {"x": 30.0, "y": 20.0}
    unplotted = link(eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {**on_via, "net": "GHOST"}])
    data = measure_flat_link_clearance(nominal, [unplotted]).to_dict()
    assert eye(data, 2)["reason"] == "missing_net_attribute"
    elsewhere = link(eyes=[{"x": E1[0], "y": E1[1], "net": NET}, {**on_via, "net": NET}])
    data = measure_flat_link_clearance(nominal, [elsewhere]).to_dict()
    assert eye(data, 2)["reason"] == "unverified_registration"
    assert "plot origin" in data["links"][0]["detail"]


def test_incomplete_plots_are_named_and_the_other_results_kept(tmp_path, nominal):
    # A missing front mask: the projected face is incomplete, the rear stands.
    data = measure_flat_link_clearance(nominal, [link()]).to_dict()
    assert face(data["links"][0], "nominal", "F")["status"] == "complete"
    no_front_mask = write_archive(
        tmp_path / "a.zip",
        texts(
            **{
                "F.Mask": None,
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    data = measure_flat_link_clearance(no_front_mask, [link()]).to_dict()
    the_link = data["links"][0]
    assert the_link["status"] == "incomplete"
    assert face(the_link, "nominal", "F")["reason"] == "missing_artwork"
    assert face(the_link, "nominal", "B")["status"] == "complete"
    assert face(the_link, "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(1.55)

    # The installed face's copper missing: no eye can be verified.
    no_rear = write_archive(
        tmp_path / "b.zip",
        texts(
            **{
                "B.Cu": None,
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    data = measure_flat_link_clearance(no_rear, [link()]).to_dict()
    assert eye(data, 1)["reason"] == "missing_artwork"
    assert data["links"][0]["reason"] == "missing_artwork"

    # No Edge.Cuts member: the edge is unproven, the faces stand.
    no_edge = write_archive(
        tmp_path / "c.zip",
        texts(**{"Edge.Cuts": None, "board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}),
    )
    data = measure_flat_link_clearance(no_edge, [link()]).to_dict()
    the_link = data["links"][0]
    assert the_link["films"]["nominal"]["board_edge"]["reason"] == "missing_edge"
    assert the_link["status"] == "incomplete"
    assert face(the_link, "nominal", "B")["status"] == "complete"

    # No drill member: no eye can be placed on a bore.
    no_drill = write_archive(tmp_path / "d.zip", texts())
    data = measure_flat_link_clearance(no_drill, [link()]).to_dict()
    assert eye(data, 1)["reason"] == "missing_drill"
    assert data["links"][0]["reason"] == "missing_drill"

    # Copper plotted after an attribute reset near the hull: the rear minimum is not proven.
    unknown = write_archive(
        tmp_path / "e.zip",
        texts(
            **{
                "B.Cu": copper_back(unattributed=True),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    data = measure_flat_link_clearance(unknown, [link()]).to_dict()
    the_link = data["links"][0]
    assert face(the_link, "nominal", "B")["reason"] == "unattributed_copper"
    assert face(the_link, "nominal", "F")["status"] == "complete"


def test_solder_allowance_grows_the_true_outline_not_a_radial_envelope(nominal):
    data = measure_flat_link_clearance(nominal, [link()]).to_dict()
    the_link = data["links"][0]
    measured = face(the_link, "nominal", "B")["all_copper"]["distance_mm"]

    hull = Polygon(HULL).buffer(OFFSET)
    pad = _pad()
    assert hull.distance(pad) == pytest.approx(measured, abs=1e-6)
    assert the_link["hull"]["hull_area_mm2"] == pytest.approx(hull.area, rel=1e-6)
    assert the_link["hull"]["area_mm2"] == pytest.approx(Polygon(HULL).area, rel=1e-6)

    # A radial envelope around the eye centres that reaches the part's
    # farthest vertex covers the pad and reports no clearance at all; one of
    # the eyes' own reach stops short of the tab and misses the track.
    reach = max(math.dist(centre, vertex) for centre in (E1, E2) for vertex in HULL)
    radial = unary_union([Point(c).buffer(reach + OFFSET) for c in (E1, E2)])
    assert radial.distance(pad) == 0.0
    local = unary_union([Point(c).buffer(1.2 + OFFSET) for c in (E1, E2)])
    assert local.distance(pad) == pytest.approx(1.496, abs=1e-6)
    assert local.distance(_track()) > 0
    assert face(the_link, "nominal", "F")["all_copper"]["distance_mm"] == 0.0


def _pad():
    from shapely.geometry import box  # type: ignore[import-untyped]

    return box(REAR_PAD[0] - 0.5, REAR_PAD[1] - 0.5, REAR_PAD[0] + 0.5, REAR_PAD[1] + 0.5)


def _track():
    from shapely.geometry import LineString  # type: ignore[import-untyped]

    return LineString(FRONT_TRACK).buffer(0.3)


def test_zero_tolerances_measure_the_bare_outline(nominal):
    data = measure_flat_link_clearance(nominal, [link(allowances_mm=ZERO)]).to_dict()
    the_link = data["links"][0]
    assert data["coverage"] == "complete"
    assert the_link["allowances_mm"] == ZERO
    assert the_link["hull"]["offset_mm"] == 0.0
    assert face(the_link, "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(2.0)
    edge = the_link["films"]["nominal"]["board_edge"]
    assert edge["distance_mm"] == pytest.approx(3.0)
    assert edge["margin_mm"] == pytest.approx(3.0)


def test_missing_tolerance_or_malformed_record_is_refused(nominal):
    no_solder = link(allowances_mm={k: v for k, v in ALLOWANCES.items() if k != "solder"})
    data = measure_flat_link_clearance(nominal, [no_solder]).to_dict()
    the_link = data["links"][0]
    assert the_link["status"] == "incomplete"
    assert the_link["reason"] == "allowance_missing"
    assert "solder" in the_link["detail"]

    negative = link(allowances_mm={**ALLOWANCES, "profile": -0.1})
    data = measure_flat_link_clearance(nominal, [negative]).to_dict()
    assert data["links"][0]["reason"] == "allowance_invalid"

    data = measure_flat_link_clearance(nominal, [{"face": "B"}, link()]).to_dict()
    first = data["links"][0]
    assert first["label"] == "flat_links[0]"
    assert first["status"] == "incomplete" and first["reason"] == "malformed_record"
    assert data["links"][1]["status"] == "complete"
    assert data["coverage"] == "incomplete"

    one_eye = link(eyes=[{"x": E1[0], "y": E1[1], "net": NET}])
    data = measure_flat_link_clearance(nominal, [one_eye]).to_dict()
    assert data["links"][0]["reason"] == "malformed_record"
    assert "two eyes" in data["links"][0]["detail"]

    bad_face = link(face="Q")
    data = measure_flat_link_clearance(nominal, [bad_face]).to_dict()
    assert data["links"][0]["reason"] == "malformed_record"

    open_outline = link(outline_mm=[[8.8, 9.0], [16.0, 8.0]])
    data = measure_flat_link_clearance(nominal, [open_outline]).to_dict()
    assert data["links"][0]["reason"] == "malformed_record"


def test_eye_without_a_mask_opening_on_its_face_is_refused(tmp_path):
    closed = write_archive(
        tmp_path / "closed.zip",
        texts(
            **{
                "B.Mask": Gerber("B.Mask").text(),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    data = measure_flat_link_clearance(closed, [link()]).to_dict()
    the_link = data["links"][0]
    assert eye(data, 1)["reason"] == "eye_not_open"
    assert the_link["status"] == "incomplete" and the_link["reason"] == "eye_not_open"
    # The hull's position is proven by the bores, so its faces are still measured.
    assert face(the_link, "nominal", "B")["status"] == "complete"


def test_plot_origin_moves_the_sidecar_frame(nominal):
    records = shifted([link()], 100.0, 50.0)
    moved = measure_flat_link_clearance(nominal, records, plot_origin_mm=(100.0, 50.0)).to_dict()
    assert moved["coverage"] == "complete", moved
    assert moved["plot_origin_mm"] == [100.0, 50.0]
    the_link = moved["links"][0]
    assert eye(moved, 1)["sheet"] == [110.0, 60.0]
    assert the_link["hull"]["bounds_mm"] == pytest.approx(
        [108.8 - OFFSET, 58.0 - OFFSET, 116.0 + OFFSET, 61.0 + OFFSET]
    )
    assert face(the_link, "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(1.55)
    assert the_link["films"]["nominal"]["board_edge"]["distance_mm"] == pytest.approx(2.55)

    # An origin the artwork does not corroborate places no eye on a bore.
    wrong = measure_flat_link_clearance(nominal, records).to_dict()
    assert wrong["coverage"] == "incomplete"
    assert wrong["links"][0]["reason"] == "no_drill_at_eye"


def test_missing_archive_and_missing_film_are_incomplete(tmp_path, nominal, max_width):
    data = measure_flat_link_clearance(None, [link()]).to_dict()
    assert data["coverage"] == "incomplete"
    assert eye(data, 1)["reason"] == "missing_artwork"
    assert face(data["links"][0], "nominal", "B")["reason"] == "missing_artwork"

    absent = tmp_path / "films" / "absent.zip"
    data = measure_flat_link_clearance(nominal, [link()], films={"max_width": absent}).to_dict()
    the_link = data["links"][0]
    assert data["coverage"] == "incomplete"
    assert face(the_link, "nominal", "B")["status"] == "complete"
    assert face(the_link, "max_width", "B")["reason"] == "missing_artwork"
    assert the_link["films"]["max_width"]["board_edge"]["reason"] == "missing_artwork"
    assert "absent.zip" in face(the_link, "max_width", "B")["detail"]

    report = measure_flat_link_clearance(nominal, None)
    assert report.coverage == "not_run"
    assert report.to_dict()["links"] == []


def test_record_named_films_resolve_against_the_sidecar_directory(tmp_path, nominal, max_width):
    (tmp_path / "films" / "board.kicad_pcb.flat-links.json").write_text(
        json.dumps(
            {
                "version": 1,
                "flat_links": [link(films={"max_width": "max-width.zip"})],
            }
        )
    )
    sidecar = read_flat_link_sidecar(tmp_path / "films" / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is None
    data = measure_flat_link_clearance(nominal, sidecar).to_dict()
    assert data["coverage"] == "complete", data
    assert face(data["links"][0], "max_width", "B")["all_copper"]["distance_mm"] == pytest.approx(
        1.35
    )
    assert read_flat_link_sidecar(tmp_path / "nowhere.kicad_pcb") is None


def test_two_records_naming_one_film_key_with_different_archives_refuse_the_second(
    tmp_path, nominal
):
    films = tmp_path / "films"
    write_archive(films / "a.zip", wide_texts())
    write_archive(films / "b.zip", texts())
    first = link(films={"max_width": "a.zip"})
    second = link(label="C110-LINK2", films={"max_width": "b.zip"})
    report = measure_flat_link_clearance(nominal, [first, second], base_dir=films)
    data = report.to_dict()
    assert report.coverage == "incomplete"
    alone = measure_flat_link_clearance(nominal, [first], base_dir=films).to_dict()
    assert data["links"][0] == alone["links"][0]
    assert data["links"][0]["status"] == "complete"
    refused = data["links"][1]
    assert refused["label"] == "C110-LINK2"
    assert refused["status"] == "incomplete"
    assert refused["reason"] == "film_conflict"
    assert "C110-LINK2" in refused["detail"]
    assert str(films / "a.zip") in refused["detail"]
    assert str(films / "b.zip") in refused["detail"]
    assert data["films"]["max_width"]["archive"]["member"] == "a.zip"


def test_a_refused_record_leaves_none_of_its_films_behind(tmp_path, nominal):
    """A film a record names before its conflict is not kept (Issue #12062)."""
    films = tmp_path / "films"
    write_archive(films / "a.zip", wide_texts())
    write_archive(films / "b.zip", texts())
    records = [
        link(films={"A": "a.zip"}),
        # C is a new name when it is read; the record is refused afterwards, on A.
        link(label="C110-LINK2", films={"C": "ghost.zip", "A": "b.zip"}),
        link(label="C110-LINK3", films={"C": "a.zip"}),
    ]
    report = measure_flat_link_clearance(nominal, records, base_dir=films)
    data = report.to_dict()
    first, refused, third = data["links"]
    assert [item["reason"] for item in data["links"]] == [None, "film_conflict", None]
    assert refused["label"] == "C110-LINK2"
    assert refused["detail"] == (
        f"films.A is declared as {films / 'b.zip'} by C110-LINK2, "
        f"but {films / 'a.zip'} is already the A film"
    )
    # ghost.zip does not exist: kept as C it would be missing artwork under the
    # first record and a conflict for the third.
    assert first["status"] == "complete" and third["status"] == "complete"
    assert report.coverage == "incomplete"
    assert sorted(data["films"]) == ["A", "C", "nominal"]
    assert data["films"]["C"]["archive"]["member"] == "a.zip"
    assert data["films"]["C"]["archive"] == data["films"]["A"]["archive"]
    assert "ghost.zip" not in json.dumps(data)
    for item in (first, third):
        assert face(item, "C", "B")["all_copper"]["distance_mm"] == pytest.approx(1.35)


def test_two_records_naming_the_same_film_archive_are_both_measured(tmp_path, nominal, max_width):
    records = [
        link(films={"max_width": "max-width.zip"}),
        link(label="C110-LINK2", films={"max_width": str(max_width)}),
    ]
    report = measure_flat_link_clearance(nominal, records, base_dir=tmp_path / "films")
    data = report.to_dict()
    assert report.coverage == "complete", data
    assert [item["status"] for item in data["links"]] == ["complete", "complete"]
    assert sorted(data["films"]) == ["max_width", "nominal"]
    for item in data["links"]:
        assert face(item, "max_width", "B")["all_copper"]["distance_mm"] == pytest.approx(1.35)


def test_the_callers_film_keeps_precedence_over_a_disagreeing_record(tmp_path, nominal, max_width):
    other = write_archive(tmp_path / "films" / "other.zip", texts())
    record = link(films={"max_width": "other.zip"})
    data = measure_flat_link_clearance(
        nominal, [record], films={"max_width": max_width}, base_dir=tmp_path / "films"
    ).to_dict()
    assert data["coverage"] == "incomplete"
    assert data["links"][0]["reason"] == "film_conflict"
    assert str(other) in data["links"][0]["detail"]
    assert str(max_width) in data["links"][0]["detail"]
    assert data["films"]["max_width"]["archive"]["member"] == "max-width.zip"

    agreeing = link(films={"max_width": str(max_width)})
    data = measure_flat_link_clearance(
        nominal, [agreeing], films={"max_width": max_width}, base_dir=tmp_path / "films"
    ).to_dict()
    assert data["coverage"] == "complete", data


def test_an_empty_declaration_is_not_run_and_ok(tmp_path, nominal):
    report = measure_flat_link_clearance(nominal, [])
    assert report.coverage == "not_run"
    result = report.preflight_result()
    assert result.status == "OK"
    assert "no flat links declared" in result.message

    (tmp_path / "board.kicad_pcb.flat-links.json").write_text(
        json.dumps({"version": 1, "flat_links": []})
    )
    sidecar = read_flat_link_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is None
    report = measure_flat_link_clearance(nominal, sidecar)
    assert report.coverage == "not_run"
    result = report.preflight_result()
    assert result.status == "OK"
    assert "no flat links declared" in result.message


def test_unreadable_sidecar_is_reported_never_skipped(tmp_path, nominal):
    path = tmp_path / "board.kicad_pcb.flat-links.json"
    path.write_text("{not json")
    sidecar = read_flat_link_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is not None
    report = measure_flat_link_clearance(nominal, sidecar)
    data = report.to_dict()
    assert data["coverage"] == "incomplete"
    assert data["sidecar"]["status"] == "unreadable"
    assert data["links"] == []
    assert report.preflight_result().status == "WARN"

    path.write_text(json.dumps({"version": 2, "flat_links": []}))
    sidecar = read_flat_link_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and "version" in (sidecar.problem or "")


def test_loose_member_directory_reads_like_the_zip(tmp_path, nominal):
    loose = tmp_path / "loose"
    loose.mkdir()
    for name, text in texts(
        **{"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}
    ).items():
        (loose / name).write_text(text)
    from_zip = measure_flat_link_clearance(nominal, [link()]).to_dict()
    from_dir = measure_flat_link_clearance(loose, [link()]).to_dict()
    assert from_dir["films"]["nominal"]["archive"]["sha256"] is None
    assert from_dir["links"] == from_zip["links"]


def test_report_is_json_and_deterministic(nominal, max_width):
    first = measure_flat_link_clearance(nominal, [link()], films={"max_width": max_width}).to_dict()
    second = measure_flat_link_clearance(
        nominal, [link()], films={"max_width": max_width}
    ).to_dict()
    assert json.loads(json.dumps(first)) == second == first
    text = json.dumps(first)
    assert "nominal geometry" in first["scope"]
    assert "ampacity" not in text.replace(first["statement"], "").replace(first["scope"], "")


# --------------------------------------------------------------------------- package entry point


def _board_text() -> str:
    return """(kicad_pcb
  (version 20250114)
  (generator "pcbnew")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "PGND")
  (gr_rect (start 100 100) (end 140 120) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
)
"""


def _package(tmp_path: Path, members: dict[str, str], sidecar_text: str | None):
    """Drive ``ManufacturingPackage.export`` with the Gerber stage replaced by ``members``."""
    from kicad_tools.export.assembly import AssemblyPackageResult
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    proj = tmp_path / "project"
    proj.mkdir(parents=True, exist_ok=True)
    pcb = proj / "board.kicad_pcb"
    pcb.write_text(_board_text())
    if sidecar_text is not None:
        (proj / "board.kicad_pcb.flat-links.json").write_text(sidecar_text)
    config = ManufacturingConfig(
        include_report=False,
        include_project_zip=False,
        latest_report_only=False,
        emit_drc_constraints=False,
        bom_source="pcb",
        preflight=PreflightConfig(skip_all=True),
    )
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=config)
    staged = write_archive(tmp_path / "staged.zip", members)

    def fake_assembly(out_dir: Path, result):
        target = out_dir / "gerbers" / "gerbers.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        staged.replace(target)
        result.assembly_result = AssemblyPackageResult(output_dir=out_dir, gerber_path=target)
        return True

    pkg._generate_assembly = fake_assembly
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    result = pkg.export(out)
    assert result.success, result.errors
    return out, result


def _entry(result):
    return next(pr for pr in result.preflight_results if pr.name == "flat_link_clearance")


def test_package_report_carries_the_measurements(tmp_path, nominal):
    sidecar = json.dumps({"version": 1, "flat_links": [link()]}, indent=2, sort_keys=True) + "\n"
    out, result = _package(
        tmp_path, texts(**{"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}), sidecar
    )

    entry = _entry(result)
    assert entry.status == "OK", entry.details
    data = json.loads(json.dumps(entry.to_dict()))["data"]
    assert data["coverage"] == "complete"
    the_link = data["links"][0]
    assert face(the_link, "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(1.55)
    assert face(the_link, "nominal", "F")["all_copper"]["net"] == "VBUS"
    assert result.flat_link_clearance == data
    assert result.reinforcement_clearance is None

    manifest = json.loads((out / "manifest.json").read_text())
    shipped = next(p for p in manifest["preflight"] if p["name"] == "flat_link_clearance")
    assert shipped == entry.to_dict()
    shipped_zip = out / "gerbers" / "gerbers.zip"
    assert (
        data["films"]["nominal"]["archive"]["sha256"]
        == hashlib.sha256(shipped_zip.read_bytes()).hexdigest()
    )
    assert (
        data["films"]["nominal"]["archive"]["sha256"]
        == manifest["files"]["gerbers/gerbers.zip"]["sha256"]
    )

    readme = (out / "README.txt").read_text()
    assert "Flat-link clearance" in readme
    assert "C110-LINK1" in readme and "VBUS" in readme and "J9/1" in readme
    assert "1.550 mm" in readme
    assert "no verdict" in readme
    assert "ampacity" in readme


def test_package_report_names_incomplete_coverage(tmp_path, nominal):
    sidecar = (
        json.dumps({"version": 1, "flat_links": mirrored([link()], axis_x=E1[0])}, indent=2) + "\n"
    )
    out, result = _package(
        tmp_path, texts(**{"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}), sidecar
    )

    entry = _entry(result)
    assert entry.status == "WARN"
    assert "no_drill_at_eye" in entry.details
    assert entry.data["coverage"] == "incomplete"
    assert result.errors == []
    readme = (out / "README.txt").read_text()
    assert "incomplete (no_drill_at_eye)" in readme

    _out, unreadable = _package(tmp_path / "second", texts(), "{not json\n")
    entry = _entry(unreadable)
    assert entry.status == "WARN"
    assert entry.data["sidecar"]["status"] == "unreadable"


def test_package_without_sidecar_is_unchanged(tmp_path):
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / "project"
    proj.mkdir(parents=True)
    pcb = proj / "board.kicad_pcb"
    pcb.write_text(_board_text())
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic")
    result = pkg.export(tmp_path / "out", dry_run=True)
    assert result.preflight_results == []
    assert result.flat_link_clearance is None
