"""Issue #10995: exposed-face copper spacing at a sourced conductor-space reduction.

Every fixture is synthetic and stands on its own: the copper members of the
Gerber archive ``kct export`` would ship, written the way KiCad plots them (X2
``TF.FileFunction``, ``TO.N`` / ``TO.C`` / ``TO.P`` object attributes, y-up
coordinates). Sheet coordinates in the helpers are millimetres, y down, exactly
as a ``.kicad_pcb`` stores them.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import zipfile
import zlib
from pathlib import Path

import pytest

from kicad_tools.export.exposed_space_screen import (
    CHECK_NAME,
    COMPLETE,
    INCOMPLETE,
    MISSING_ARTWORK,
    UNATTRIBUTED_COPPER,
    SpaceReduction,
    measure_exposed_space_screen,
    unmeasured_exposed_space_screen,
)

BOARD = "board"
FRONT = f"{BOARD}-F_Cu.gtl"
BACK = f"{BOARD}-B_Cu.gbl"
REDUCTION_SOURCE = "https://www.multi-circuit-boards.eu/en/quality/manufacturing-tolerances.html"
TARGET_SOURCE = "project routing class"
# The issue's front-face example: 2.53702 mm nominal, 1.77591 mm at 30 %.
ISSUE = SpaceReduction(30.0, 2.5, REDUCTION_SOURCE, TARGET_SOURCE)
PAD = "R,1.000000X1.000000"
VIA = "C,0.600000"


# --------------------------------------------------------------------------- Gerber writer

FORMAT = (
    "%FSLAX46Y46*%\n"
    "G04 Gerber Fmt 4.6, Leading zero omitted, Abs format (unit mm)*\n"
    "%MOMM*%\n"
    "%LPD*%\n"
    "G01*\n"
)


def _at(x: float, y: float) -> str:
    """A y-down board coordinate as a Gerber (y-up) coordinate."""
    return f"X{int(round(x * 1_000_000))}Y{-int(round(y * 1_000_000))}"


class Gerber:
    """A minimal KiCad-flavoured Gerber writer: apertures, flashes, strokes, regions, X2."""

    def __init__(self, function: str, polarity: str = "Positive", *, x2: bool = True) -> None:
        self.function = function
        self.polarity = polarity
        self.x2 = x2
        self.apertures: dict[str, int] = {}
        self.body: list[str] = []

    def aperture(self, template: str) -> str:
        if template not in self.apertures:
            self.apertures[template] = 10 + len(self.apertures)
        return f"D{self.apertures[template]}*"

    def flash(self, x: float, y: float, template: str) -> None:
        self.body.append(f"{self.aperture(template)}\n{_at(x, y)}D03*")

    def stroke(self, start: tuple[float, float], end: tuple[float, float], width: float) -> None:
        self.body.append(f"{self.aperture(f'C,{width:.6f}')}\n{_at(*start)}D02*\n{_at(*end)}D01*")

    def region(self, points: list[tuple[float, float]]) -> None:
        self.body.append("G36*")
        closed = [*points, points[0]]
        self.body.append(f"{_at(*closed[0])}D02*")
        for point in closed[1:]:
            self.body.append(f"{_at(*point)}D01*")
        self.body.append("G37*")

    def attribute(
        self,
        net: str | None = None,
        pad: tuple[str, str] | None = None,
        component: str | None = None,
    ) -> None:
        """Set the object attributes of what is plotted next; ``net=None`` sets no net."""
        if component is not None:
            self.body.append(f"%TO.C,{component}*%")
        if pad is not None:
            self.body.append(f"%TO.P,{pad[0]},{pad[1]}*%")
        if net is not None:
            self.body.append(f"%TO.N,{net}*%")

    def reset(self) -> None:
        self.body.append("%TD*%")

    def clear(self) -> None:
        self.body.append("%LPC*%")

    def dark(self) -> None:
        self.body.append("%LPD*%")

    def text(self) -> str:
        header = (
            ""
            if not self.x2
            else (
                "%TF.GenerationSoftware,KiCad,Pcbnew,10.0.6*%\n"
                f"%TF.FileFunction,{self.function}*%\n"
                f"%TF.FilePolarity,{self.polarity}*%\n"
            )
        )
        apertures = "".join(
            f"%ADD{number}{template}*%\n" for template, number in self.apertures.items()
        )
        return header + FORMAT + apertures + "\n".join(self.body) + "\nM02*\n"


def _copper(layer: str, items, *, x2: bool = True) -> str:
    """A copper member from ``(attribute kwargs, plot call)`` items."""
    function = {"F": "Copper,L1,Top", "B": "Copper,L2,Bot"}[layer]
    gerber = Gerber(function, x2=x2)
    for attributes, plot in items:
        gerber.attribute(**attributes)
        plot(gerber)
        gerber.reset()
    return gerber.text()


def _pad(gerber: Gerber, at: tuple[float, float], template: str = PAD) -> None:
    gerber.flash(at[0], at[1], template)


def _trace(gerber: Gerber, start: tuple[float, float], end: tuple[float, float], width=0.5) -> None:
    gerber.stroke(start, end, width)


def front_items(*items, x2: bool = True) -> str:
    return _copper("F", items, x2=x2)


def back_items(*items, x2: bool = True) -> str:
    return _copper("B", items, x2=x2)


GND_PAD = ({"net": "GND", "pad": ("U1", "3"), "component": "U1"}, lambda g: _pad(g, (10.0, 10.0)))
# Top edge at y = 13.03702: a 2.53702 mm gap below the GND pad's bottom edge at 10.5.
VCC_TRACE = (
    {"net": "VCC"},
    lambda g: _trace(g, (10.0, 13.28702), (20.0, 13.28702)),
)
GND_PAD_2 = ({"net": "GND", "pad": ("U2", "1"), "component": "U2"}, lambda g: _pad(g, (30.0, 10.0)))
# Bottom edge at 13.0: a 2.5 mm pad-to-pad gap.
VCC_PAD_2 = ({"net": "VCC", "pad": ("U2", "2"), "component": "U2"}, lambda g: _pad(g, (30.0, 13.5)))
GND_VIA = ({"net": "GND"}, lambda g: _pad(g, (50.0, 10.0), VIA))
# Top edge at 12.55: a 2.25 mm gap below the 0.6 mm via's bottom edge at 10.3.
VCC_TRACE_VIA = ({"net": "VCC"}, lambda g: _trace(g, (50.0, 12.8), (60.0, 12.8)))


def write_archive(path: Path, members: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return path


def _entry(result):
    assert result.name == CHECK_NAME
    return result


def _findings(result):
    return _entry(result).data["findings"]


def _one(result):
    (row,) = _findings(result)
    return row


def _assert_json(result):
    return json.loads(json.dumps(result.to_dict()))["data"]


# --------------------------------------------------------------------------- the specification


def test_specification_derives_factor_and_bound():
    assert ISSUE.fraction == pytest.approx(0.3)
    assert ISSUE.factor == pytest.approx(0.7)
    assert ISSUE.reach_mm == pytest.approx(2.5 / 0.7)
    assert ISSUE.bound_mm(2.53702) == pytest.approx(1.775914, abs=1e-9)
    model = ISSUE.to_dict()
    assert model["space_reduction_pct"] == 30.0
    assert model["target_mm"] == 2.5
    assert model["reduction_source"] == REDUCTION_SOURCE
    assert model["target_source"] == TARGET_SOURCE
    assert model["reach_mm"] == round(2.5 / 0.7, 6)
    assert "layout target" in model["scope"]
    assert "separate inputs" in model["separate_inputs"]
    assert "min_artwork_gap_mm" in model["separate_inputs"]


@pytest.mark.parametrize(
    ("field", "value", "name"),
    [
        ("reduction_pct", 0, "space_reduction_pct"),
        ("reduction_pct", 100, "space_reduction_pct"),
        ("reduction_pct", -1, "space_reduction_pct"),
        ("reduction_pct", 150, "space_reduction_pct"),
        ("reduction_pct", float("nan"), "space_reduction_pct"),
        ("reduction_pct", float("inf"), "space_reduction_pct"),
        ("reduction_pct", "abc", "space_reduction_pct"),
        ("reduction_pct", None, "space_reduction_pct"),
        ("target_mm", 0, "target_mm"),
        ("target_mm", -0.1, "target_mm"),
        ("target_mm", float("nan"), "target_mm"),
        ("target_mm", float("inf"), "target_mm"),
        ("target_mm", "x", "target_mm"),
        ("reduction_source", "", "space_reduction_source"),
        ("reduction_source", "   ", "space_reduction_source"),
        ("reduction_source", None, "space_reduction_source"),
        ("reduction_source", 7, "space_reduction_source"),
        ("target_source", "", "space_target_source"),
        ("target_source", None, "space_target_source"),
    ],
)
def test_invalid_inputs_fail_closed(field, value, name):
    """No default is ever substituted: an invalid input is an error naming the field."""
    values = {
        "reduction_pct": 30.0,
        "target_mm": 2.5,
        "reduction_source": REDUCTION_SOURCE,
        "target_source": TARGET_SOURCE,
    }
    values[field] = value
    with pytest.raises(ValueError, match=name):
        SpaceReduction(**values)


@pytest.mark.parametrize("pct", [1e-9, 0.001, 29.999, 99.999, 99.9999999])
def test_reduction_at_either_end_of_its_open_interval_is_accepted(pct):
    spec = SpaceReduction(pct, 2.5, REDUCTION_SOURCE, TARGET_SOURCE)
    assert 0.0 < spec.factor < 1.0


def test_partial_opt_in_fails_closed_and_names_what_is_missing():
    assert SpaceReduction.opt_in(None, None, None, None) is None
    with pytest.raises(ValueError, match="space_target_source"):
        SpaceReduction.opt_in(30.0, 2.5, REDUCTION_SOURCE, None)
    with pytest.raises(ValueError, match="space_reduction_pct, target_mm"):
        SpaceReduction.opt_in(None, None, REDUCTION_SOURCE, TARGET_SOURCE)
    built = SpaceReduction.opt_in(30, "2.5", REDUCTION_SOURCE, TARGET_SOURCE)
    assert built == ISSUE


def test_specification_strips_its_sources():
    spec = SpaceReduction(30.0, 2.5, f"  {REDUCTION_SOURCE} \n", f"{TARGET_SOURCE}\t")
    assert spec.reduction_source == REDUCTION_SOURCE
    assert spec.target_source == TARGET_SOURCE


# --------------------------------------------------------------------------- the measurement


def test_trace_to_pad_reports_the_issue_arithmetic():
    members = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items()}
    result = measure_exposed_space_screen(members, ISSUE)

    assert result.status == "WARN"
    assert "1 different-net gap" in result.message
    assert "2.5 mm target at a 30% conductor-space reduction" in result.message
    assert "layout target, not an insulation verdict" in result.message
    assert "(coverage complete)" in result.message
    row = _one(result)
    assert (row["face"], row["layer"]) == ("F", "F.Cu")
    assert (row["net_a"], row["net_b"]) == ("GND", "VCC")
    assert row["a"] == {"kind": "pad", "net": "GND", "component": "U1", "pad": "3", "index": 0}
    assert row["b"] == {"kind": "trace", "net": "VCC", "component": None, "pad": None, "index": 1}
    assert row["nominal_gap_mm"] == 2.53702
    assert row["bound_mm"] == round(2.53702 * 0.7, 6) == 1.775914
    assert row["target_mm"] == 2.5
    assert row["overlap_mm2"] == 0.0
    assert row["space_reduction_pct"] == 30.0
    assert row["reduction_source"] == REDUCTION_SOURCE
    assert row["target_source"] == TARGET_SOURCE
    on_a, on_b = row["closest_points_mm"]
    assert on_a[1] == 10.5 and on_b[1] == 13.03702
    assert pytest.approx(on_b[1] - on_a[1]) == 2.53702
    assert "F F.Cu: GND pad U1/3 to VCC trace: 2.53702 mm nominal, 1.77591 mm bound" in (
        result.details
    )
    data = _assert_json(result)
    assert data["summary"] == {"findings": 1, "by_face": {"F": 1, "B": 0}}
    assert data["coverage"] == {"status": COMPLETE, "reasons": []}
    assert data["faces"]["F"] == {
        "layer": "F.Cu",
        "member": FRONT,
        "sha256": hashlib.sha256(members[FRONT].encode()).hexdigest(),
        "status": COMPLETE,
        "reasons": [],
        "detail": None,
        "features": 2,
        "attributed": 2,
        "unattributed": 0,
        "unattributed_in_reach": 0,
        "candidate_pairs": 1,
        "findings": 1,
    }
    assert data["faces"]["B"]["features"] == 0
    assert data["archive_sha256"] is None
    assert data["plot_origin_mm"] == [0.0, 0.0]
    assert data["coordinate_frame"] == "sheet-absolute, y down, mm"
    assert data["model"] == ISSUE.to_dict()


def test_pad_to_pad_and_via_flash_are_covered():
    members = {
        FRONT: front_items(GND_PAD_2, VCC_PAD_2, GND_VIA, VCC_TRACE_VIA),
        BACK: back_items(),
    }
    rows = _findings(measure_exposed_space_screen(members, ISSUE))
    assert len(rows) == 2
    pad_pair = next(row for row in rows if row["a"]["kind"] == "pad")
    via_pair = next(row for row in rows if row["a"]["kind"] == "via")
    assert (pad_pair["a"]["kind"], pad_pair["b"]["kind"]) == ("pad", "pad")
    assert (pad_pair["a"]["component"], pad_pair["a"]["pad"]) == ("U2", "1")
    assert pad_pair["nominal_gap_mm"] == 2.5
    assert pad_pair["bound_mm"] == 1.75
    assert (via_pair["a"]["kind"], via_pair["b"]["kind"]) == ("via", "trace")
    assert via_pair["a"] == {
        "kind": "via",
        "net": "GND",
        "component": None,
        "pad": None,
        "index": 2,
    }
    assert via_pair["nominal_gap_mm"] == 2.25
    assert via_pair["bound_mm"] == round(2.25 * 0.7, 6)
    assert [row["nominal_gap_mm"] for row in rows] == sorted(row["nominal_gap_mm"] for row in rows)


def test_front_and_back_faces_are_reported_separately():
    members = {
        FRONT: front_items(GND_PAD, VCC_TRACE),
        BACK: back_items(GND_PAD_2, VCC_PAD_2),
    }
    result = measure_exposed_space_screen(members, ISSUE)
    rows = _findings(result)
    assert [(row["face"], row["layer"]) for row in rows] == [("F", "F.Cu"), ("B", "B.Cu")]
    assert _entry(result).data["summary"]["by_face"] == {"F": 1, "B": 1}
    assert _entry(result).data["faces"]["B"]["member"] == BACK
    assert "F F.Cu:" in result.details and "B B.Cu:" in result.details


def test_a_gap_at_or_beyond_the_reach_is_not_a_finding():
    far = (
        {"net": "VCC"},
        lambda g: _trace(g, (10.0, 10.5 + 3.6 + 0.25), (20.0, 10.5 + 3.6 + 0.25)),
    )
    at_reach = (
        {"net": "VCC"},
        lambda g: _trace(g, (10.0, 10.5 + 3.5 + 0.25), (20.0, 10.5 + 3.5 + 0.25)),
    )
    clear = measure_exposed_space_screen(
        {FRONT: front_items(GND_PAD, far), BACK: back_items()}, ISSUE
    )
    assert clear.status == "OK"
    assert "no different-net gap" in clear.message
    assert _findings(clear) == []
    assert _entry(clear).data["faces"]["F"]["candidate_pairs"] == 0

    close = measure_exposed_space_screen(
        {FRONT: front_items(GND_PAD, at_reach), BACK: back_items()}, ISSUE
    )
    row = _one(close)
    assert row["nominal_gap_mm"] == 3.5
    assert row["bound_mm"] == 2.45


def test_same_net_pairs_are_excluded_and_no_net_copper_is_not():
    same = {"net": "GND"}, lambda g: _trace(g, (10.0, 11.5), (20.0, 11.5))
    result = measure_exposed_space_screen({FRONT: front_items(GND_PAD, same)}, ISSUE)
    assert _findings(result) == []
    assert _entry(result).data["faces"]["F"]["candidate_pairs"] == 0
    assert "excluded" in result.data["model"]["same_net"]

    no_net_a = ({"net": ""}, lambda g: _pad(g, (10.0, 10.0)))
    no_net_b = ({"net": ""}, lambda g: _pad(g, (10.0, 13.5)))
    result = measure_exposed_space_screen({FRONT: front_items(no_net_a, no_net_b)}, ISSUE)
    row = _one(result)
    assert (row["net_a"], row["net_b"]) == ("", "")
    assert row["nominal_gap_mm"] == 2.5
    assert "(no net) via to (no net) via" in result.details


def test_tangent_and_overlapping_copper_are_zero_gap_findings():
    # The GND pad spans y 9.5..10.5; a 1 mm VCC pad centred at 11.0 touches it,
    # one centred at 10.7 overlaps it by 0.3 mm over the 1 mm width.
    tangent = {"net": "VCC", "pad": ("U9", "1"), "component": "U9"}, lambda g: _pad(g, (10.0, 11.0))
    overlap = {"net": "VCC", "pad": ("U9", "1"), "component": "U9"}, lambda g: _pad(g, (10.0, 10.7))
    rows = {
        row["overlap_mm2"] > 0: row
        for row in _findings(
            measure_exposed_space_screen({FRONT: front_items(GND_PAD, tangent, overlap)}, ISSUE)
        )
    }
    assert len(rows) == 2
    touching, overlapping = rows[False], rows[True]
    assert touching["nominal_gap_mm"] == 0.0 and touching["bound_mm"] == 0.0
    assert touching["overlap_mm2"] == 0.0
    assert overlapping["nominal_gap_mm"] == 0.0
    assert overlapping["overlap_mm2"] == pytest.approx(0.3, abs=1e-6)
    assert touching["closest_points_mm"][0] == touching["closest_points_mm"][1]


def test_copper_erased_by_a_clear_object_is_no_candidate():
    erased = ({"net": "VCC"}, lambda g: _pad(g, (10.0, 11.2)))
    members = front_items(GND_PAD, erased)
    gerber = Gerber("Copper,L1,Top")
    gerber.attribute(net="GND", pad=("U1", "3"), component="U1")
    _pad(gerber, (10.0, 10.0))
    gerber.reset()
    gerber.attribute(net="VCC")
    _pad(gerber, (10.0, 11.2))
    gerber.reset()
    gerber.clear()
    _pad(gerber, (10.0, 11.2), "R,1.400000X1.400000")
    gerber.dark()
    result = measure_exposed_space_screen({FRONT: gerber.text()}, ISSUE)
    assert _findings(result) == []
    face = _entry(result).data["faces"]["F"]
    assert (face["features"], face["attributed"]) == (1, 1)
    assert measure_exposed_space_screen({FRONT: members}, ISSUE).data["faces"]["F"]["features"] == 2


def test_plot_origin_shifts_only_the_reported_locations():
    members = {FRONT: front_items(GND_PAD, VCC_TRACE)}
    origin = (100.0, 50.0)
    shifted = _one(measure_exposed_space_screen(members, ISSUE, plot_origin_mm=origin))
    plain = _one(measure_exposed_space_screen(members, ISSUE))
    assert shifted["nominal_gap_mm"] == plain["nominal_gap_mm"]
    assert shifted["bound_mm"] == plain["bound_mm"]
    assert shifted["closest_points_mm"] == [
        [p[0] + 100.0, p[1] + 50.0] for p in plain["closest_points_mm"]
    ]
    data = measure_exposed_space_screen(members, ISSUE, plot_origin_mm=origin).data
    assert data["plot_origin_mm"] == [100.0, 50.0]


def test_regions_are_measured_like_traces_and_flashes():
    pour = (
        {"net": "VCC"},
        lambda g: g.region([(5.0, 13.03702), (20.0, 13.03702), (20.0, 16.0), (5.0, 16.0)]),
    )
    row = _one(measure_exposed_space_screen({FRONT: front_items(GND_PAD, pour)}, ISSUE))
    assert row["b"]["kind"] == "region"
    assert row["nominal_gap_mm"] == pytest.approx(2.53702, abs=2e-6)


def test_inner_layers_do_not_claim_a_face():
    inner = Gerber("Copper,L2,Innr").text()
    members = {
        FRONT: front_items(GND_PAD, VCC_TRACE),
        f"{BOARD}-In1_Cu.g1": inner,
        f"{BOARD}-B_Cu.gbr": back_items(GND_PAD_2, VCC_PAD_2),
    }
    rows = _findings(measure_exposed_space_screen(members, ISSUE))
    assert {row["layer"] for row in rows} == {"F.Cu", "B.Cu"}
    assert _entry(measure_exposed_space_screen(members, ISSUE)).data["faces"]["B"]["member"] == (
        f"{BOARD}-B_Cu.gbr"
    )


def test_a_member_is_identified_by_its_file_function_without_kicad_naming():
    members = {
        "top.gbr": front_items(GND_PAD, VCC_TRACE),
        "bottom.gbr": back_items(),
    }
    result = measure_exposed_space_screen(members, ISSUE)
    assert len(_findings(result)) == 1
    assert _entry(result).data["faces"]["F"]["member"] == "top.gbr"


def test_record_is_deterministic():
    members = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items(GND_PAD_2, VCC_PAD_2)}
    first = measure_exposed_space_screen(members, ISSUE).to_dict()
    second = measure_exposed_space_screen(dict(reversed(list(members.items()))), ISSUE).to_dict()
    assert first == second
    assert json.dumps(first, sort_keys=True)


# --------------------------------------------------------------------------- coverage


def test_unattributed_copper_within_reach_is_incomplete_not_passed():
    mystery = ({}, lambda g: _pad(g, (10.0, 12.0)))
    members = {FRONT: front_items(GND_PAD, VCC_TRACE, mystery), BACK: back_items()}
    result = measure_exposed_space_screen(members, ISSUE)
    assert result.status == "WARN"
    assert "coverage incomplete: F.Cu:unattributed_copper" in result.message
    face = _entry(result).data["faces"]["F"]
    assert face["status"] == INCOMPLETE
    assert face["reasons"] == [UNATTRIBUTED_COPPER]
    assert (face["features"], face["attributed"], face["unattributed"]) == (3, 2, 1)
    assert face["unattributed_in_reach"] == 1
    assert "plotted without an X2 net attribute" in face["detail"]
    assert UNATTRIBUTED_COPPER in result.details
    assert _entry(result).data["coverage"] == {
        "status": INCOMPLETE,
        "reasons": ["F.Cu:unattributed_copper"],
    }
    # The finding that is judged is kept.
    assert len(_findings(result)) == 1
    assert _entry(result).data["faces"]["B"]["status"] == COMPLETE


def test_unattributed_copper_far_from_everything_hides_no_finding():
    mystery = ({}, lambda g: _pad(g, (200.0, 200.0)))
    members = {FRONT: front_items(GND_PAD, VCC_TRACE, mystery), BACK: back_items()}
    result = measure_exposed_space_screen(members, ISSUE)
    face = _entry(result).data["faces"]["F"]
    assert face["unattributed"] == 1 and face["unattributed_in_reach"] == 0
    assert face["status"] == COMPLETE
    assert _entry(result).data["coverage"]["status"] == COMPLETE
    assert result.status == "WARN"  # the GND/VCC finding, not the coverage
    assert "(coverage complete)" in result.message


def test_two_unattributed_objects_near_each_other_are_incomplete():
    near = ({}, lambda g: _pad(g, (100.0, 100.0)))
    result = measure_exposed_space_screen({FRONT: front_items(near, near)}, ISSUE)
    face = _entry(result).data["faces"]["F"]
    assert face["reasons"] == [UNATTRIBUTED_COPPER]
    assert face["unattributed_in_reach"] == 2
    assert _findings(result) == []


def test_copper_plotted_without_any_net_attribute_is_unattributed():
    gerber = Gerber("Copper,L1,Top")
    _pad(gerber, (10.0, 10.0))
    _pad(gerber, (10.0, 13.5))
    result = measure_exposed_space_screen({FRONT: gerber.text(), BACK: back_items()}, ISSUE)
    face = _entry(result).data["faces"]["F"]
    assert (face["features"], face["attributed"], face["unattributed"]) == (2, 0, 2)
    assert face["reasons"] == [UNATTRIBUTED_COPPER]
    assert face["status"] == INCOMPLETE
    assert _findings(result) == []
    assert result.status == "WARN"
    assert "coverage incomplete: F.Cu:unattributed_copper" in result.message


def test_an_attribute_reset_leaves_no_stale_identity():
    """Copper plotted after ``%TD`` is unknown, never the net plotted before it."""
    items = [GND_PAD, ({}, lambda g: _pad(g, (10.0, 12.5)))]
    result = measure_exposed_space_screen({FRONT: front_items(*items)}, ISSUE)
    face = _entry(result).data["faces"]["F"]
    assert face["reasons"] == [UNATTRIBUTED_COPPER]
    assert face["unattributed"] == 1


def test_a_member_without_a_file_function_is_identified_by_its_name():
    members = {
        FRONT: front_items(GND_PAD, VCC_TRACE, x2=False),
        BACK: back_items(GND_PAD_2, VCC_PAD_2, x2=False),
    }
    result = measure_exposed_space_screen(members, ISSUE)
    assert _entry(result).data["coverage"]["status"] == COMPLETE
    assert {row["face"] for row in _findings(result)} == {"F", "B"}


def test_missing_layer_keeps_the_other_faces_findings():
    members = {FRONT: front_items(GND_PAD, VCC_TRACE)}
    result = measure_exposed_space_screen(members, ISSUE)
    assert result.status == "WARN"
    assert _entry(result).data["coverage"] == {
        "status": INCOMPLETE,
        "reasons": ["B.Cu:missing_artwork"],
    }
    assert _entry(result).data["faces"]["B"]["status"] == INCOMPLETE
    assert (
        "B B.Cu: not measured (missing_artwork: no archive member for this layer)" in result.details
    )
    assert len(_findings(result)) == 1


@pytest.mark.parametrize(
    "members",
    [
        {FRONT: front_items(GND_PAD, VCC_TRACE), f"{BOARD}-F_Cu.gbr": front_items(GND_PAD)},
        {FRONT: "G04 not a gerber*%\nM02*\n"},
        {FRONT: Gerber("Copper,L2,Bot").text()},
    ],
    ids=["ambiguous", "unreadable", "mislabelled"],
)
def test_ambiguous_unreadable_and_mislabelled_members_are_missing_artwork(members):
    result = measure_exposed_space_screen(members, ISSUE)
    face = _entry(result).data["faces"]["F"]
    assert face["status"] == INCOMPLETE
    assert face["reasons"] == [MISSING_ARTWORK]
    assert face["features"] == 0
    assert "F.Cu:missing_artwork" in _entry(result).data["coverage"]["reasons"]


def test_mislabelled_member_names_its_file_function():
    members = {FRONT: Gerber("Copper,L2,Bot").text()}
    face = _entry(measure_exposed_space_screen(members, ISSUE)).data["faces"]["F"]
    assert face["detail"] == "FileFunction is Copper,L2,Bot, not the layer its name claims"


def test_unreadable_member_names_the_gerber_error():
    members = {FRONT: "G04 not a gerber*%\nM02*\n"}
    face = _entry(measure_exposed_space_screen(members, ISSUE)).data["faces"]["F"]
    assert face["detail"].startswith("unreadable Gerber: ")


def test_no_archive_is_incomplete():
    result = measure_exposed_space_screen(None, ISSUE)
    assert result.status == "WARN"
    assert result.data["coverage"]["reasons"] == ["F.Cu:missing_artwork", "B.Cu:missing_artwork"]
    assert result.data["archive"] is None
    assert result.data["archive_sha256"] is None


def test_unmeasured_result_records_why():
    result = unmeasured_exposed_space_screen(
        ["archive_missing"], ISSUE, archive_name="gerbers/gerbers.zip", plot_origin_mm=(1.0, 2.0)
    )
    assert result.status == "WARN"
    assert result.message == (
        "Exposed space screen not measured (F.Cu:missing_artwork, B.Cu:missing_artwork)"
    )
    assert result.details == (
        "F F.Cu: not measured (missing_artwork: archive_missing); "
        "B B.Cu: not measured (missing_artwork: archive_missing)"
    )
    assert result.data["archive"] == "gerbers/gerbers.zip"
    assert result.data["plot_origin_mm"] == [1.0, 2.0]
    assert result.data["model"] == ISSUE.to_dict()


def test_an_empty_copper_face_is_a_measured_zero():
    result = measure_exposed_space_screen({FRONT: front_items(), BACK: back_items()}, ISSUE)
    assert result.status == "OK"
    assert _entry(result).data["faces"]["F"] == {
        "layer": "F.Cu",
        "member": FRONT,
        "sha256": hashlib.sha256(front_items().encode()).hexdigest(),
        "status": COMPLETE,
        "reasons": [],
        "detail": None,
        "features": 0,
        "attributed": 0,
        "unattributed": 0,
        "unattributed_in_reach": 0,
        "candidate_pairs": 0,
        "findings": 0,
    }


# --------------------------------------------------------------------------- archive containers


def test_a_zip_file_is_named_and_hashed_in_the_record(tmp_path: Path):
    archive = write_archive(
        tmp_path / "gerbers.zip", {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items()}
    )
    result = measure_exposed_space_screen(archive, ISSUE, archive_name="gerbers/gerbers.zip")
    data = _entry(result).data
    assert data["archive"] == "gerbers/gerbers.zip"
    assert data["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert len(_findings(result)) == 1
    bare = measure_exposed_space_screen(archive, ISSUE).data
    assert bare["archive"] == "gerbers.zip"


def test_an_open_zip_and_a_loose_directory_are_read_the_same(tmp_path: Path):
    members = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items(GND_PAD_2, VCC_PAD_2)}
    archive = write_archive(tmp_path / "gerbers.zip", members)
    with zipfile.ZipFile(archive) as opened:
        from_zip = measure_exposed_space_screen(opened, ISSUE, archive_sha256="given").data
    assert from_zip["archive_sha256"] == "given"
    assert _findings(measure_exposed_space_screen(members, ISSUE)) == from_zip["findings"]

    loose = tmp_path / "loose"
    loose.mkdir()
    for name, text in members.items():
        (loose / name).write_text(text)
    (loose / "board-PTH.drl").write_text("M48\nMETRIC\n%\nM30\n")
    from_dir = measure_exposed_space_screen(loose, ISSUE).data
    assert from_dir["archive_sha256"] is None
    assert from_dir["findings"] == from_zip["findings"]
    assert from_dir["faces"] == from_zip["faces"]


def test_a_corrupt_member_keeps_the_other_layer(tmp_path: Path):
    members = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items(GND_PAD_2, VCC_PAD_2)}
    path = tmp_path / "crc.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    front_text = members[FRONT].encode()
    path.write_bytes(path.read_bytes().replace(front_text, b"!" + front_text[1:]))
    result = measure_exposed_space_screen(path, ISSUE)
    assert "CRC" in _entry(result).data["faces"]["F"]["detail"]
    assert _entry(result).data["faces"]["F"]["status"] == INCOMPLETE
    assert _entry(result).data["faces"]["B"]["status"] == COMPLETE
    assert len(_findings(result)) == 1 and _findings(result)[0]["face"] == "B"


def _compressed_start(blob: bytes, name: str) -> int:
    """Where a member's compressed bytes begin: past its local header, name and extra field."""
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        header = archive.getinfo(name).header_offset
    name_len, extra_len = struct.unpack_from("<HH", blob, header + 26)
    return header + 30 + name_len + extra_len


def _assert_front_lost_and_back_kept(result) -> None:
    """The front face is missing artwork and the back face keeps its finding."""
    faces = _entry(result).data["faces"]
    assert faces["F"]["status"] == INCOMPLETE
    assert faces["F"]["reasons"] == [MISSING_ARTWORK]
    assert faces["F"]["detail"].startswith("archive member unreadable: ")
    assert faces["B"]["status"] == COMPLETE
    assert [row["face"] for row in _findings(result)] == ["B"]
    assert result.data["coverage"] == {"status": INCOMPLETE, "reasons": ["F.Cu:missing_artwork"]}


def test_a_deflate_stream_zlib_rejects_keeps_the_other_layer(tmp_path: Path):
    """Issue #11035: a zlib error is that member's problem, not the whole screen's."""
    members = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items(GND_PAD_2, VCC_PAD_2)}
    path = write_archive(tmp_path / "block-type.zip", members)
    blob = bytearray(path.read_bytes())
    # The reserved block type in the stream's first byte: the reader raises zlib.error, not
    # BadZipFile, which the per-member handler already caught.
    blob[_compressed_start(blob, FRONT)] |= 0b110
    path.write_bytes(blob)
    with pytest.raises(zlib.error):
        zipfile.ZipFile(path).read(FRONT)
    _assert_front_lost_and_back_kept(measure_exposed_space_screen(path, ISSUE))


def test_a_truncated_deflate_stream_keeps_the_other_layer(tmp_path: Path):
    """Issue #11035: a member cut short under an open archive is that member's problem too."""
    # The front member is written last, so a cut inside its deflate stream leaves the back whole.
    members = {BACK: back_items(GND_PAD_2, VCC_PAD_2), FRONT: front_items(GND_PAD, VCC_TRACE)}
    staged = write_archive(tmp_path / "staged.zip", members).read_bytes()
    data = io.BytesIO(staged)
    with zipfile.ZipFile(data) as opened:
        data.truncate(_compressed_start(staged, FRONT) + 1)
        with pytest.raises(EOFError):
            opened.read(FRONT)
        _assert_front_lost_and_back_kept(measure_exposed_space_screen(opened, ISSUE))


def test_an_absent_archive_path_is_unreadable(tmp_path: Path):
    result = measure_exposed_space_screen(tmp_path / "missing.zip", ISSUE)
    assert result.status == "WARN"
    assert result.message == (
        "Exposed space screen not measured (F.Cu:missing_artwork, B.Cu:missing_artwork)"
    )
    assert result.data["faces"]["F"]["detail"].startswith("Gerber archive unreadable: ")
    assert result.data["archive"] == "missing.zip"


def test_a_file_that_is_not_a_zip_is_unreadable(tmp_path: Path):
    path = tmp_path / "gerbers.zip"
    path.write_bytes(b"not a zip")
    result = measure_exposed_space_screen(path, ISSUE)
    assert result.status == "WARN"
    assert "Gerber archive unreadable" in result.data["faces"]["B"]["detail"]


def test_non_finite_plot_origin_is_refused():
    with pytest.raises(ValueError, match="plot_origin_mm"):
        measure_exposed_space_screen(
            {FRONT: front_items()}, ISSUE, plot_origin_mm=(float("nan"), 0.0)
        )


# --------------------------------------------------------------------------- package entry point


def _board_text(*, aux_origin=None) -> str:
    setup = "(setup (pad_to_mask_clearance 0)"
    if aux_origin is not None:
        setup += f" (aux_axis_origin {aux_origin[0]} {aux_origin[1]})"
    setup += ")"
    return f"""(kicad_pcb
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
  {setup}
  (net 0 "")
  (net 1 "GND")
  (gr_rect (start 100 100) (end 140 120) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
)
"""


def _package(tmp_path: Path, members: dict[str, str] | None, *, config=None, aux_origin=None):
    """Drive ``ManufacturingPackage.export`` with the Gerber stage replaced by ``members``."""
    from kicad_tools.export.assembly import AssemblyPackageResult
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    proj = tmp_path / "project"
    proj.mkdir(parents=True)
    pcb = proj / "board.kicad_pcb"
    pcb.write_text(_board_text(aux_origin=aux_origin))
    config = config or ManufacturingConfig(
        include_report=False,
        include_project_zip=False,
        latest_report_only=False,
        emit_drc_constraints=False,
        bom_source="pcb",
        preflight=PreflightConfig(skip_all=True),
    )
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=config)
    if members is None:
        pkg._generate_assembly = lambda out_dir, result: True
    else:
        staged = write_archive(tmp_path / "staged.zip", members)

        def fake_assembly(out_dir: Path, result):
            target = out_dir / "gerbers" / "gerbers.zip"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(staged.read_bytes())
            result.assembly_result = AssemblyPackageResult(output_dir=out_dir, gerber_path=target)
            return True

        pkg._generate_assembly = fake_assembly
    result = pkg.export(tmp_path / "out")
    assert result.success, result.errors
    return result


def _screen(result):
    return [pr for pr in result.preflight_results if pr.name == CHECK_NAME]


def _config(spec, **overrides):
    from kicad_tools.export.manufacturing import ManufacturingConfig
    from kicad_tools.export.preflight import PreflightConfig

    options = {
        "include_report": False,
        "include_project_zip": False,
        "latest_report_only": False,
        "emit_drc_constraints": False,
        "bom_source": "pcb",
        "preflight": PreflightConfig(skip_all=True),
        "exposed_space": spec,
    }
    options.update(overrides)
    return ManufacturingConfig(**options)


MEMBERS = {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items(GND_PAD_2, VCC_PAD_2)}


def test_package_report_carries_the_screen(tmp_path: Path):
    result = _package(tmp_path, MEMBERS, config=_config(ISSUE))

    (entry,) = _screen(result)
    assert entry.status == "WARN"
    assert len(entry.data["findings"]) == 2
    shipped_zip = tmp_path / "out" / "gerbers" / "gerbers.zip"
    assert entry.data["archive"] == "gerbers/gerbers.zip"
    assert entry.data["archive_sha256"] == hashlib.sha256(shipped_zip.read_bytes()).hexdigest()

    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    shipped = next(p for p in manifest["preflight"] if p["name"] == CHECK_NAME)
    assert shipped == entry.to_dict()
    assert manifest["files"]["gerbers/gerbers.zip"]["sha256"] == entry.data["archive_sha256"]
    # A layout target never turns into an export error.
    assert result.errors == []


def test_package_report_uses_the_aux_origin_of_the_board(tmp_path: Path):
    result = _package(
        tmp_path,
        {FRONT: front_items(GND_PAD, VCC_TRACE), BACK: back_items()},
        config=_config(ISSUE),
        aux_origin=(100.0, 50.0),
    )
    (entry,) = _screen(result)
    assert entry.data["plot_origin_mm"] == [100.0, 50.0]


def test_package_with_a_clean_archive_reports_ok(tmp_path: Path):
    result = _package(
        tmp_path, {FRONT: front_items(GND_PAD), BACK: back_items()}, config=_config(ISSUE)
    )
    (entry,) = _screen(result)
    assert entry.status == "OK"
    assert "(coverage complete)" in entry.message


def test_package_without_the_opt_in_is_unchanged(tmp_path: Path, monkeypatch):
    """The no-tolerance control: no inputs, no result, and the screen is never invoked."""
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

    assert ManufacturingConfig().exposed_space is None
    called = []
    monkeypatch.setattr(
        ManufacturingPackage,
        "_measure_exposed_space_screen",
        lambda self, result: called.append(result),
    )
    result = _package(tmp_path, MEMBERS, config=_config(None))
    assert called == []
    assert _screen(result) == []
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert all(p["name"] != CHECK_NAME for p in manifest.get("preflight", []))


def test_package_without_gerbers_is_not_measured(tmp_path: Path):
    result = _package(tmp_path, None, config=_config(ISSUE))
    (entry,) = _screen(result)
    assert entry.status == "WARN"
    assert entry.message == (
        "Exposed space screen not measured (F.Cu:missing_artwork, B.Cu:missing_artwork)"
    )
    assert "archive_missing" in entry.details
    assert entry.data["model"] == ISSUE.to_dict()


def test_package_never_fails_on_a_measurement_error(tmp_path: Path, monkeypatch):
    import kicad_tools.export.exposed_space_screen as screen

    def boom(*args, **kwargs):
        raise RuntimeError("probe")

    monkeypatch.setattr(screen, "measure_exposed_space_screen", boom)
    result = _package(tmp_path, MEMBERS, config=_config(ISSUE))
    assert result.success
    (entry,) = _screen(result)
    assert entry.status == "WARN"
    assert "measurement_failed:RuntimeError" in entry.details
    assert entry.data["coverage"]["status"] == INCOMPLETE
