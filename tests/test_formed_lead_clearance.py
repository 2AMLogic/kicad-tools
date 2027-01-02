"""Nominal geometry of a formed lead lap-soldered to the reinforcement (Issue #11181).

The public flat-link film fixture (``tests/test_flat_link_clearance.py``) is
the control: its Gerber writers plot a B-face bore with a 3.0 mm plated drill,
a 2.4 mm ``LOAD_OUT`` trace from the bore, a mask opening along the lap,
foreign tracks on each face and the Edge.Cuts outline. A formed 12 AWG lead
-- in through the bore from the far face, bent, laid along the trace -- is
declared with a known wettable contact span, and the controls are the expected
regressions: a shorter mask opening, an oversized prepared bundle, a lead
raised beyond the assembly envelope, an open solder bond, and the refusals
that make missing material or measured data explicit.
"""

from __future__ import annotations

import hashlib
import json
import math
import zipfile
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point  # type: ignore[import-untyped]
from shapely.ops import unary_union  # type: ignore[import-untyped]

from kicad_tools.export.flat_link_clearance import measure_flat_link_clearance
from kicad_tools.export.formed_lead_clearance import (
    _bend_radius,
    describe_lead,
    measure_formed_lead_clearance,
    read_formed_lead_sidecar,
    summary_lines,
)
from tests.test_flat_link_clearance import (
    Gerber,
    _drill_at,
    edge_cuts,
    member_name,
    write_archive,
)

# --------------------------------------------------------------------------- the control film

NET = "LOAD_OUT"
FOREIGN = "VBUS"
BORE = (10.0, 10.0)
DRILL = 3.0
TRACE = ((10.0, 10.0), (19.0, 10.0))
TRACE_WIDTH = 2.4
#: The lap's mask opening: a 3.0 mm stroke whose round caps reach x = 11.0 and 17.0.
OPENING = ((12.5, 10.0), (15.5, 10.0))
OPENING_WIDTH = 3.0
REAR_TRACK = ((8.0, 14.0), (20.0, 14.0))
FRONT_TRACK = ((9.0, 7.0), (17.0, 7.0))
TRACK_WIDTH = 0.6

#: A 12 AWG bundle: 2.40 mm prepared, in through a 1.6 mm board, seated at its radius.
CENTERLINE = [(10.0, 10.0, -2.6), (10.0, 10.0, 0.2), (11.0, 10.0, 1.2), (18.0, 10.0, 1.2)]
PREPARED = {"diameter_mm": 2.40, "tolerance_mm": 0.05}
BORE_RECORD = {"x": 10.0, "y": 10.0, "finished_diameter_mm": 2.92, "depth_mm": 1.6}
ENVELOPE = {"height_mm": 3.0}
ALLOWANCES = {"solder": 0.3, "placement": 0.1, "board_edge": 1.0}
OFFSET = 1.2 + 0.3 + 0.1
PROTRUSIONS = [
    {"label": "REINF", "x": 12.0, "y": 10.0, "height_mm": 1.2, "diameter_mm": 2.4, "net": NET},
    {"label": "C110", "x": 14.0, "y": 13.2, "height_mm": 2.5, "diameter_mm": 2.0, "net": "PGND"},
]
CURRENT = {"rms_load_a": 24.24, "foil_screen_a": 12.99}


def copper_back(*, trace_width=TRACK_WIDTH, unattributed=False) -> str:
    g = Gerber("B.Cu")
    g.attribute(net=NET)
    g.flash(*BORE, "C,4.000000")
    g.stroke(*TRACE, TRACE_WIDTH)
    g.reset()
    g.attribute(net=FOREIGN)
    g.stroke(*REAR_TRACK, trace_width)
    g.reset()
    if unattributed:
        g.flash(17.0, 10.0, "R,0.400000X0.400000")
    return g.text()


def copper_front() -> str:
    g = Gerber("F.Cu")
    g.attribute(net=NET)
    g.flash(*BORE, "C,4.000000")
    g.reset()
    g.attribute(net=FOREIGN)
    g.stroke(*FRONT_TRACK, TRACK_WIDTH)
    g.reset()
    return g.text()


def mask_back(*, opening=OPENING) -> str:
    g = Gerber("B.Mask")
    g.flash(*BORE, "C,4.200000")
    if opening:
        g.stroke(*opening, OPENING_WIDTH)
    return g.text()


def mask_front() -> str:
    g = Gerber("F.Mask")
    g.flash(*BORE, "C,4.200000")
    return g.text()


def pth_drill() -> str:
    return (
        "M48\n"
        "; #@! TF.CreationDate,2026-12-01T00:00:00+00:00\n"
        "; FORMAT={-:-/ absolute / metric / decimal}\n"
        "; #@! TF.FileFunction,Plated,1,4,PTH\n"
        "FMAT,2\n"
        "METRIC\n"
        "; #@! TA.APERFUNCTION,Plated,PTH,ComponentDrill\n"
        f"T1C{DRILL:.6f}\n"
        "; #@! TA.APERFUNCTION,Plated,PTH,ViaDrill\n"
        "T2C0.300000\n"
        "%\nG90\nG05\n"
        f"T1\n{_drill_at(*BORE)}\n"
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


def texts(**overrides: str | None) -> dict[str, str]:
    """The control film's members, drills included; ``None`` drops a member."""
    layers: dict[str, str | None] = {
        "F.Cu": copper_front(),
        "B.Cu": copper_back(),
        "F.Mask": mask_front(),
        "B.Mask": mask_back(),
        "Edge.Cuts": edge_cuts(),
    }
    layers.update({k: v for k, v in overrides.items() if k in layers})
    members = {member_name(layer): text for layer, text in layers.items() if text is not None}
    members.update({k: v for k, v in overrides.items() if k not in layers and v is not None})
    return members


def control_texts() -> dict[str, str]:
    return texts(**{"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()})


def lead(**overrides) -> dict:
    """One formed-lead record: the 3D centreline, bundle, bore, span, witnesses and figures."""
    record = {
        "label": "J1-LOAD",
        "face": "B",
        "net": NET,
        "centerline_mm": [list(point) for point in CENTERLINE],
        "prepared_mm": dict(PREPARED),
        "bore": dict(BORE_RECORD),
        "envelope_mm": dict(ENVELOPE),
        "min_bend_radius_mm": 2.0,
        "contact_span": {"from_index": 2, "to_index": 3},
        "protrusions": [dict(p) for p in PROTRUSIONS],
        "current": dict(CURRENT),
        "allowances_mm": dict(ALLOWANCES),
    }
    record.update(overrides)
    return record


def raised(record: dict, height: float) -> dict:
    """The same record with its span lifted to ``height`` above the face."""
    moved = dict(record)
    moved["centerline_mm"] = [
        [x, y, height if index >= 2 else z]
        for index, (x, y, z) in enumerate(record["centerline_mm"])
    ]
    return moved


def shifted(records, dx, dy):
    out = []
    for record in records:
        moved = dict(record)
        moved["centerline_mm"] = [[x + dx, y + dy, z] for x, y, z in record["centerline_mm"]]
        moved["bore"] = {
            **record["bore"],
            "x": record["bore"]["x"] + dx,
            "y": record["bore"]["y"] + dy,
        }
        moved["protrusions"] = [
            {**p, "x": p["x"] + dx, "y": p["y"] + dy} for p in record.get("protrusions") or []
        ]
        out.append(moved)
    return out


def the_lead(report):
    (only,) = report["leads"]
    return only


def item(report, label):
    return next(i for i in report["protrusions"]["items"] if i["label"] == label)


def face(result, film, side):
    return next(f for f in result["films"][film]["faces"] if f["face"] == side)


@pytest.fixture
def nominal(tmp_path: Path) -> Path:
    return write_archive(tmp_path / "gerbers" / "gerbers.zip", control_texts())


# --------------------------------------------------------------------------- the known control


def test_the_qualifying_lap_is_measured_against_the_films(nominal):
    report = measure_formed_lead_clearance(nominal, [lead()])
    data = report.to_dict()
    assert report.coverage == "complete", json.dumps(data, indent=1)
    assert data["schema"] == "kct.formed-lead-clearance.v1"
    assert data["plot_origin_mm"] == [0.0, 0.0]
    measured = the_lead(data)
    assert (measured["label"], measured["face"], measured["net"], measured["status"]) == (
        "J1-LOAD",
        "B",
        NET,
        "complete",
    )
    assert measured["centerline_mm"] == [list(p) for p in CENTERLINE]
    assert measured["prepared_mm"] == {
        "diameter_mm": 2.4,
        "tolerance_mm": 0.05,
        "max_mm": 2.45,
        "radius_mm": 1.2,
    }

    bore = measured["bore"]
    assert bore["status"] == "complete" and bore["reason"] is None
    assert bore["drill"]["diameter_mm"] == 3.0 and bore["drill"]["plated"] is True
    assert bore["drill"]["member"] == "board-PTH.drl"
    assert bore["drill"]["center_mm"] == [10.0, 10.0]
    assert bore["solder_opening"]["member"] == "board-B_Mask.gbs"
    assert bore["finished_diameter_mm"] == 2.92 and bore["depth_mm"] == 1.6
    assert bore["prepared_max_mm"] == pytest.approx(2.45)
    assert bore["fit_margin_mm"] == pytest.approx(0.47)
    assert bore["drill_margin_mm"] == pytest.approx(0.08)
    assert bore["in_bore_length_mm"] == pytest.approx(1.6, abs=1e-6)
    assert bore["max_offset_mm"] == 0.0
    # The radial room is stated at the declared maximum diameter, nominal beside it.
    assert bore["bore_fit_margin_mm"] == pytest.approx(0.235)
    assert bore["bore_fit_margin_nominal_mm"] == pytest.approx(0.26)
    assert bore["passes_through"] is True
    assert "plated 3.000 mm drill" in bore["detail"] and "0.470 mm of fit" in bore["detail"]

    lap = measured["lap"]
    assert lap["status"] == "complete"
    assert lap["span"] == {
        "from_index": 2,
        "to_index": 3,
        "start_mm": [11.0, 10.0, 1.2],
        "end_mm": [18.0, 10.0, 1.2],
    }
    assert lap["intended_length_mm"] == pytest.approx(7.0)
    assert lap["seated_length_mm"] == pytest.approx(7.0)
    # Exposed board copper: 6.0 mm of opening less the 1.46 mm radius of the finished
    # hole it starts in (x = 11.0 to 11.46).
    assert lap["exposed_length_mm"] == pytest.approx(5.54, abs=1e-3)
    # The joint: that, within 0.4 mm (solder reach + placement) of the REINF body's surface
    # -- the lead centreline's plan distance to its axis is at most 1.2 + 1.2 + 0.4 = 2.8 mm.
    assert lap["wettable_length_mm"] == pytest.approx(14.8 - 11.46, abs=1e-3)
    assert lap["counter_conductors"] == ["REINF"]
    assert lap["seating_height_mm"] == pytest.approx(1.3)
    assert lap["members"]["copper"]["member"] == "board-B_Cu.gbl"
    assert lap["members"]["mask"]["sha256"] == _sha(nominal, "board-B_Mask.gbs")
    footprint = LineString(TRACE).buffer(TRACE_WIDTH / 2)
    opening = unary_union([LineString(OPENING).buffer(OPENING_WIDTH / 2), Point(BORE).buffer(2.1)])
    copper = footprint.intersection(opening).difference(Point(BORE).buffer(2.92 / 2))
    # Circles are plotted as chords, so an area bounded by one carries that approximation.
    assert lap["wettable_area_mm2"] == pytest.approx(
        LineString([(11.46, 10), (14.8, 10)]).buffer(1.2).intersection(copper).area, abs=0.05
    )
    assert lap["exposed_area_mm2"] == pytest.approx(
        LineString([(11, 10), (18, 10)]).buffer(1.2).intersection(copper).area, abs=0.05
    )
    assert "3.340 of 7.000 mm intended" in lap["detail"]

    depth = measured["depth"]
    assert depth["status"] == "complete" and depth["within_envelope"] is True
    assert depth["envelope_height_mm"] == 3.0
    assert depth["rise_mm"] == pytest.approx(2.4)
    assert depth["available_mm"] == pytest.approx(0.6)
    assert depth["witness"] == {"vertex": 3, "point_mm": [11.0, 10.0, 1.2]}

    bend = measured["bend_radius"]
    assert bend["declared_min_mm"] == 2.0
    assert bend["measured_min_mm"] == pytest.approx(math.sqrt(2) * math.sqrt(15.44) / 2, abs=1e-6)
    assert bend["shortfall_mm"] == 0.0 and bend["below_declared"] is False
    assert bend["witness"]["vertex"] == 2

    protrusions = measured["protrusions"]
    assert protrusions["status"] == "complete"
    counter = item(measured, "REINF")
    assert counter["same_net"] is True and counter["distance_mm"] == 0.0
    assert counter["overlap_mm2"] == pytest.approx(Point(12.0, 10.0).buffer(1.2).area, abs=1e-6)
    assert counter["lead_z_mm"] == pytest.approx(1.2) and counter["body_overlap"] is True
    # The segment that establishes the contact is named: vertices 3 to 4, the lap itself.
    assert counter["gap_mm"] == pytest.approx(-1.2)
    assert counter["segment"]["from_vertex"] == 3 and counter["segment"]["to_vertex"] == 4
    foreign = item(measured, "C110")
    assert foreign["same_net"] is False
    assert foreign["distance_mm"] == pytest.approx(0.6, abs=1e-3)
    assert foreign["overlap_mm2"] == 0.0 and foreign["body_overlap"] is False
    assert foreign["lead_z_mm"] == pytest.approx(1.2)
    assert protrusions["nearest"]["label"] == "REINF"

    rear = face(measured, "nominal", "B")
    assert rear["installed"] is True
    assert rear["all_copper"]["distance_mm"] == pytest.approx(2.1, abs=1e-3)
    assert (rear["all_copper"]["net"], rear["all_copper"]["detail"]) == (FOREIGN, "track")
    # The rear track is under its mask: covered copper, nothing exposed.
    assert rear["exposed"]["distance_mm"] is None
    assert rear["exposed"]["detail"] == "no copper of another net is exposed on this face"
    front = face(measured, "nominal", "F")
    assert front["installed"] is False
    assert front["all_copper"]["distance_mm"] == pytest.approx(1.1, abs=1e-3)
    edge = measured["films"]["nominal"]["board_edge"]
    assert edge["distance_mm"] == pytest.approx(3.4, abs=1e-3)
    assert edge["margin_mm"] == pytest.approx(2.4, abs=1e-3)
    assert edge["outside_board"] is False and edge["crosses_edge"] is False
    assert measured["footprint"]["offset_mm"] == pytest.approx(OFFSET)
    assert measured["footprint"]["installed_bounds_mm"] == pytest.approx(
        [10.0 - OFFSET, 10.0 - OFFSET, 18.0 + OFFSET, 10.0 + OFFSET]
    )
    assert measured["footprint"]["other_face"] == "portion"
    assert measured["allowances_mm"] == ALLOWANCES


def _sha(path: Path, member: str) -> str:
    with zipfile.ZipFile(path) as zf:
        return hashlib.sha256(zf.read(member)).hexdigest()


def test_no_verdict_no_sharing_figure_and_a_passing_preflight_entry(nominal):
    report = measure_formed_lead_clearance(nominal, [lead()])
    data = report.to_dict()
    assert data["verdict"] is None
    assert "no clearance, ampacity or current-sharing verdict" in data["scope"]
    assert "not read or changed" in data["statement"] and "never evaluates" in data["statement"]
    entry = report.preflight_result()
    assert entry.status == "OK" and entry.name == "formed_lead_clearance"
    assert "no verdict" in entry.message
    assert entry.details.startswith(
        "J1-LOAD on B (LOAD_OUT): bore: 3.000 mm drill, finished 2.920 mm"
    )
    lines = summary_lines(data)
    assert lines[0] == "  Films: nominal (gerbers.zip)"
    assert lines[1].startswith("  J1-LOAD on B (LOAD_OUT): bore: 3.000 mm drill")
    assert lines[2] == f"  {data['statement']}"


# --------------------------------------------------------------------------- the expected regressions


def test_a_shorter_mask_opening_shortens_the_wettable_lap(tmp_path, nominal):
    full = the_lead(measure_formed_lead_clearance(nominal, [lead()]).to_dict())["lap"]
    assert full["exposed_length_mm"] == pytest.approx(5.54, abs=1e-3)
    assert full["wettable_length_mm"] == pytest.approx(3.34, abs=1e-3)

    short = write_archive(
        tmp_path / "short.zip",
        texts(
            **{
                "B.Mask": mask_back(opening=((12.5, 10.0), (13.5, 10.0))),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    lap = the_lead(measure_formed_lead_clearance(short, [lead()]).to_dict())["lap"]
    assert lap["status"] == "complete"
    # The strip now ends at x = 15.0: the exposed copper shortens, though the joint -- bounded
    # by the counter-conductor's reach at x = 14.8 -- does not.
    assert lap["exposed_length_mm"] == pytest.approx(3.54, abs=1e-3)
    assert lap["wettable_length_mm"] == pytest.approx(3.34, abs=1e-3)
    assert lap["intended_length_mm"] == full["intended_length_mm"]

    shorter = write_archive(
        tmp_path / "shorter.zip",
        texts(
            **{
                "B.Mask": mask_back(opening=((11.5, 10.0), (12.0, 10.0))),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    lap = the_lead(measure_formed_lead_clearance(shorter, [lead()]).to_dict())["lap"]
    assert lap["exposed_length_mm"] == pytest.approx(13.5 - 11.46, abs=1e-3)
    assert lap["wettable_length_mm"] == pytest.approx(13.5 - 11.46, abs=1e-3)

    closed = write_archive(
        tmp_path / "closed.zip",
        texts(
            **{
                "B.Mask": mask_back(opening=None),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    # With the strip gone, only the bore's own 4.2 mm opening still wets the span.
    lap = the_lead(measure_formed_lead_clearance(closed, [lead()]).to_dict())["lap"]
    assert lap["status"] == "complete"
    assert lap["exposed_length_mm"] == pytest.approx(12.1 - 11.46, abs=1e-3)
    assert lap["wettable_length_mm"] == pytest.approx(12.1 - 11.46, abs=1e-3)
    assert lap["seated_length_mm"] == pytest.approx(7.0)

    # A span clear of the bore's opening under a closed mask wets nothing at all.
    clear = lead(
        centerline_mm=[
            [10.0, 10.0, -2.6],
            [10.0, 10.0, 0.2],
            [13.0, 10.0, 1.2],
            [18.0, 10.0, 1.2],
        ],
        contact_span={"from_index": 2, "to_index": 3},
    )
    lap = the_lead(measure_formed_lead_clearance(closed, [clear]).to_dict())["lap"]
    assert lap["status"] == "complete"
    assert lap["wettable_length_mm"] == 0.0
    assert lap["seated_length_mm"] == pytest.approx(5.0)
    assert "leaves the 'LOAD_OUT' copper under it covered" in lap["detail"]
    # The footprint's end cap still reaches the bore's opening; no centreline does.
    assert 0.0 < lap["exposed_area_mm2"] < 0.5 and lap["wettable_area_mm2"] == 0.0
    lap = the_lead(measure_formed_lead_clearance(nominal, [clear]).to_dict())["lap"]
    assert lap["exposed_length_mm"] == pytest.approx(4.0, abs=1e-3)
    assert lap["wettable_length_mm"] == pytest.approx(14.8 - 13.0, abs=1e-3)


def test_an_oversized_bundle_is_beyond_the_finished_bore_by_measurement(nominal):
    data = measure_formed_lead_clearance(
        nominal, [lead(prepared_mm={"diameter_mm": 3.0, "tolerance_mm": 0.05})]
    ).to_dict()
    assert data["coverage"] == "complete"
    bore = the_lead(data)["bore"]
    assert bore["prepared_max_mm"] == pytest.approx(3.05)
    assert bore["fit_margin_mm"] == pytest.approx(-0.13)
    assert bore["bore_fit_margin_mm"] == pytest.approx(-0.065)
    assert "0.130 mm beyond the finished bore" in bore["detail"]
    # The footprint grows with the bundle: the rear neighbour comes closer.
    assert face(the_lead(data), "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(
        1.8, abs=1e-3
    )


def test_a_lead_rising_beyond_the_envelope_is_out_of_depth_and_off_the_lap(nominal):
    data = measure_formed_lead_clearance(nominal, [raised(lead(), 4.0)]).to_dict()
    measured = the_lead(data)
    depth = measured["depth"]
    assert depth["status"] == "complete" and depth["within_envelope"] is False
    assert depth["rise_mm"] == pytest.approx(5.2)
    assert depth["available_mm"] == pytest.approx(-2.2)
    assert depth["witness"]["point_mm"] == [11.0, 10.0, 4.0]
    lap = measured["lap"]
    assert lap["status"] == "complete"
    assert lap["seated_length_mm"] == 0.0 and lap["wettable_length_mm"] == 0.0
    assert "stands 2.800 mm above the prepared bundle's seating height" in lap["detail"]
    assert data["coverage"] == "complete"
    assert "2.200 mm beyond a 3.000 mm envelope" in describe_lead(measured)


def test_an_open_bond_keeps_the_artwork_results_and_the_bare_copper_figure(nominal):
    closed = the_lead(measure_formed_lead_clearance(nominal, [lead()]).to_dict())
    opened = the_lead(measure_formed_lead_clearance(nominal, [lead(bond="open")]).to_dict())

    assert closed["current"]["declared"] == {
        "rms_load_a": 24.24,
        "foil_screen_a": 12.99,
        "lead_minimum_a": 11.25,
        "load_less_foil_screen_a": 11.25,
    }
    assert closed["current"]["sharing"]["status"] == "not_established"
    assert closed["current"]["sharing"]["reason"] == "no_contact_model"

    assert opened["bond"] == "open"
    assert opened["current"]["declared"] == {
        "rms_load_a": 24.24,
        "foil_screen_a": 12.99,
        "lead_minimum_a": None,
        "load_less_foil_screen_a": 11.25,
    }
    assert opened["current"]["sharing"] == {
        "status": "not_established",
        "reason": "bond_declared_open",
        "detail": (
            "the bond is declared open: the lead carries no current and the unreinforced "
            "result stands alone"
        ),
    }
    # The artwork did not change, so neither did any geometry: only the bond did.
    for block in ("bore", "lap", "depth", "bend_radius", "protrusions", "footprint", "films"):
        assert opened[block] == closed[block]
    assert (
        opened["current"]["declared"]["foil_screen_a"]
        == closed["current"]["declared"]["foil_screen_a"]
    )

    # A declared contact model is reported as declared, never evaluated.
    modelled = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    contact_resistance={"model": "measured", "value_ohm": 0.0004},
                    terminations={"model": "crimp", "value_ohm": 0.0002},
                )
            ],
        ).to_dict()
    )
    assert modelled["current"]["sharing"]["status"] == "declared"
    assert modelled["current"]["contact_resistance"] == {"model": "measured", "value_ohm": 0.0004}
    assert modelled["current"]["terminations"] == {"model": "crimp", "value_ohm": 0.0002}
    assert modelled["current"]["declared"]["lead_minimum_a"] == 11.25


def test_the_flat_link_and_reinforcement_readers_are_not_changed(nominal):
    """A formed-lead record beside a flat link leaves the flat-link report byte-identical."""
    from tests.test_flat_link_clearance import link

    flat_alone = measure_flat_link_clearance(nominal, [link()]).to_dict()
    flat_beside = measure_flat_link_clearance(nominal, [link()]).to_dict()
    assert flat_alone == flat_beside
    measure_formed_lead_clearance(nominal, [lead()])
    assert measure_flat_link_clearance(nominal, [link()]).to_dict() == flat_alone


def test_the_bend_radius_is_the_circumscribed_circle_and_names_the_vertex(nominal):
    assert _bend_radius((0, 0, 0), (2, 0, 0), (2, 2, 0)) == pytest.approx(math.sqrt(2))
    assert _bend_radius((0, 0, 0), (1, 0, 0), (2, 0, 0)) == math.inf

    sharp = lead(
        centerline_mm=[
            [10.0, 10.0, -2.6],
            [10.0, 10.0, -0.6],
            [12.0, 10.0, -0.6],
            [18.0, 10.0, 1.2],
        ],
        contact_span={"from_index": 2, "to_index": 3},
    )
    bend = the_lead(measure_formed_lead_clearance(nominal, [sharp]).to_dict())["bend_radius"]
    assert bend["measured_min_mm"] == pytest.approx(math.sqrt(2), abs=1e-6)
    assert bend["shortfall_mm"] == pytest.approx(2.0 - math.sqrt(2), abs=1e-6)
    assert bend["below_declared"] is True
    assert bend["witness"] == {"vertex": 2, "point_mm": [10.0, 10.0, -0.6]}
    assert "1.414 mm at vertex 2" in bend["detail"] and "0.586 mm short of it" in bend["detail"]

    # An L-shaped three-point centreline bends: half its hypotenuse, 4.428 mm here.
    elbow = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    centerline_mm=[[10.0, 10.0, -2.6], [10.0, 10.0, 1.2], [18.0, 10.0, 1.2]],
                    contact_span={"from_index": 1, "to_index": 2},
                )
            ],
        ).to_dict()
    )["bend_radius"]
    assert elbow["measured_min_mm"] == pytest.approx(math.sqrt(64 + 14.44) / 2, abs=1e-6)
    assert elbow["below_declared"] is False

    straight = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    centerline_mm=[
                        [10.0, 10.0, -2.6],
                        [14.0, 10.0, -2.6],
                        [18.0, 10.0, -2.6],
                    ],
                    contact_span={"from_index": 1, "to_index": 2},
                )
            ],
        ).to_dict()
    )["bend_radius"]
    assert straight["measured_min_mm"] is None and straight["witness"]["vertex"] == 2
    assert straight["shortfall_mm"] == 0.0 and straight["below_declared"] is False
    assert "the tightest bend is straight" in straight["detail"]

    unbent = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    centerline_mm=[[10.0, 10.0, 0.2], [18.0, 10.0, 1.2]],
                    contact_span={"from_index": 0, "to_index": 1},
                )
            ],
        ).to_dict()
    )["bend_radius"]
    assert unbent["measured_min_mm"] is None and unbent["witness"] is None
    assert "no interior vertex" in unbent["detail"]


# --------------------------------------------------------------------------- bore registration


def test_an_unregistered_bore_names_itself_and_leaves_the_geometry_unmeasured(nominal):
    no_drill = the_lead(
        measure_formed_lead_clearance(nominal, [lead(bore={**BORE_RECORD, "x": 12.0})]).to_dict()
    )
    assert no_drill["status"] == "incomplete" and no_drill["reason"] == "no_drill_at_bore"
    assert no_drill["bore"]["reason"] == "no_drill_at_bore"
    assert "the bore at (12.000, 10.000) mm has no drill centre" in no_drill["bore"]["detail"]
    assert "eye" not in no_drill["bore"]["detail"]
    assert no_drill["bore"]["fit_margin_mm"] == pytest.approx(0.47)
    for film in no_drill["films"].values():
        for measured in film["faces"]:
            assert measured["status"] == "incomplete"
            assert measured["all_copper"]["distance_mm"] is None
        assert film["board_edge"]["status"] == "incomplete"
    assert no_drill["lap"]["reason"] == "no_drill_at_bore"
    # The declared geometry does not depend on the films and is still measured.
    assert (
        no_drill["depth"]["status"] == "complete"
        and no_drill["bend_radius"]["status"] == "complete"
    )

    on_npth = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [lead(bore={"x": 30.0, "y": 12.0, "finished_diameter_mm": 3.1, "depth_mm": 1.6})],
        ).to_dict()
    )
    assert on_npth["bore"]["reason"] == "non_plated_drill"

    wrong_net = the_lead(measure_formed_lead_clearance(nominal, [lead(net=FOREIGN)]).to_dict())
    assert wrong_net["bore"]["reason"] == "net_mismatch"

    ghost = the_lead(measure_formed_lead_clearance(nominal, [lead(net="GHOST")]).to_dict())
    assert ghost["bore"]["reason"] == "net_mismatch"


def test_a_finished_bore_beyond_its_drill_and_a_lead_outside_the_bore_are_refused(nominal):
    too_wide = the_lead(
        measure_formed_lead_clearance(
            nominal, [lead(bore={**BORE_RECORD, "finished_diameter_mm": 3.2})]
        ).to_dict()
    )
    bore = too_wide["bore"]
    assert bore["status"] == "incomplete" and bore["reason"] == "bore_exceeds_drill"
    assert bore["drill_margin_mm"] == pytest.approx(-0.2)
    assert "3.200 mm, exceeds the 3.000 mm drill" in bore["detail"]
    assert too_wide["reason"] == "bore_exceeds_drill"
    # The drill, copper and mask stand on the bore: the position is proven, so
    # the lap, the faces and the edge are still measured.
    assert too_wide["lap"]["status"] == "complete"
    assert face(too_wide, "nominal", "B")["status"] == "complete"
    assert too_wide["films"]["nominal"]["board_edge"]["status"] == "complete"

    aside = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    centerline_mm=[[10.0, 10.0, 0.2], [11.0, 10.0, 1.2], [18.0, 10.0, 1.2]],
                    contact_span={"from_index": 1, "to_index": 2},
                )
            ],
        ).to_dict()
    )
    bore = aside["bore"]
    assert bore["reason"] == "lead_not_in_bore"
    assert bore["in_bore_length_mm"] is None and bore["passes_through"] is None
    assert "does not enter the bore" in bore["detail"]
    # A lead with no portion beyond the installed face: that face's footprint is
    # projected onto the other, and says so.
    projected = face(aside, "nominal", "F")
    assert projected["status"] == "complete" and projected["installed"] is False
    assert projected["detail"] == (
        "the lead has no portion on this face: the installed face's footprint is projected here"
    )
    assert projected["all_copper"]["distance_mm"] == pytest.approx(1.1, abs=1e-3)
    assert aside["footprint"]["other_face"] == "projected"
    assert aside["lap"]["status"] == "complete"
    assert aside["lap"]["wettable_length_mm"] == pytest.approx(14.8 - 11.46, abs=1e-3)


def test_a_bent_lead_inside_the_bore_loses_fit_along_the_depth(nominal):
    bent = the_lead(
        measure_formed_lead_clearance(
            nominal,
            [
                lead(
                    centerline_mm=[
                        [10.0, 10.0, -2.6],
                        [10.0, 10.0, -1.6],
                        [10.3, 10.0, -0.8],
                        [10.0, 10.0, 0.2],
                        [11.0, 10.0, 1.2],
                        [18.0, 10.0, 1.2],
                    ],
                    contact_span={"from_index": 4, "to_index": 5},
                )
            ],
        ).to_dict()
    )
    bore = bent["bore"]
    assert bore["status"] == "complete"
    assert bore["max_offset_mm"] == pytest.approx(0.3)
    assert bore["bore_fit_margin_mm"] == pytest.approx(-0.065)
    # Both in-bore pieces: the slanted one whole, the return one up to the face.
    assert bore["in_bore_length_mm"] == pytest.approx(
        math.sqrt(0.3**2 + 0.8**2) + 0.8 * math.sqrt(0.3**2 + 1.0**2), abs=1e-6
    )


def test_incomplete_artwork_keeps_the_declared_geometry(tmp_path, nominal):
    no_mask = write_archive(
        tmp_path / "no-mask.zip",
        texts(**{"B.Mask": None, "board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}),
    )
    measured = the_lead(measure_formed_lead_clearance(no_mask, [lead()]).to_dict())
    assert measured["bore"]["reason"] == "missing_artwork"
    assert measured["depth"]["rise_mm"] == pytest.approx(2.4)

    no_drill = write_archive(tmp_path / "no-drill.zip", texts())
    measured = the_lead(measure_formed_lead_clearance(no_drill, [lead()]).to_dict())
    assert measured["reason"] == "missing_drill"

    absent = measure_formed_lead_clearance(None, [lead()])
    assert absent.coverage == "incomplete"
    assert the_lead(absent.to_dict())["reason"] == "missing_artwork"

    no_edge = write_archive(
        tmp_path / "no-edge.zip",
        texts(**{"Edge.Cuts": None, "board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}),
    )
    measured = the_lead(measure_formed_lead_clearance(no_edge, [lead()]).to_dict())
    assert measured["films"]["nominal"]["board_edge"]["reason"] == "missing_edge"
    assert measured["reason"] == "missing_edge"
    assert face(measured, "nominal", "B")["status"] == "complete"

    unattributed = write_archive(
        tmp_path / "unattributed.zip",
        texts(
            **{
                "B.Cu": copper_back(unattributed=True),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    measured = the_lead(measure_formed_lead_clearance(unattributed, [lead()]).to_dict())
    assert face(measured, "nominal", "B")["reason"] == "unattributed_copper"
    assert face(measured, "nominal", "F")["status"] == "complete"


# --------------------------------------------------------------------------- missing data made explicit


def test_undeclared_protrusions_and_current_are_reported_not_assumed(nominal):
    bare = lead()
    del bare["protrusions"]
    measured = the_lead(measure_formed_lead_clearance(nominal, [bare]).to_dict())
    assert measured["status"] == "incomplete"
    assert measured["reason"] == "protrusions_undeclared"
    assert measured["protrusions"] == {
        "status": "incomplete",
        "reason": "protrusions_undeclared",
        "detail": (
            "protrusions is absent: the position and height of the counter-conductor and "
            "other protrusions are not declared, so no joint clearance is measured"
        ),
        "items": [],
        "nearest": None,
    }
    assert measured["bore"]["status"] == "complete"

    del bare["current"]
    bare["protrusions"] = [p for p in PROTRUSIONS if p["label"] == "C110"]
    # A foreign body alone is no counter-conductor: the joint is named missing, not assumed.
    assert (
        the_lead(measure_formed_lead_clearance(nominal, [bare]).to_dict())["lap"]["reason"]
        == "counter_conductor_missing"
    )
    bare["protrusions"] = []
    measured = the_lead(measure_formed_lead_clearance(nominal, [bare]).to_dict())
    # With none declared the lap cannot name its counter-conductor; the exposed copper is kept.
    assert measured["reason"] == "counter_conductor_missing"
    assert measured["lap"]["exposed_length_mm"] == pytest.approx(5.54, abs=1e-3)
    assert measured["lap"]["wettable_length_mm"] is None
    assert measured["current"]["reason"] == "current_undeclared"
    assert measured["current"]["declared"] is None and measured["current"]["sharing"] is None
    assert measured["protrusions"]["status"] == "complete"
    assert measured["protrusions"]["nearest"] is None
    assert measured["protrusions"]["detail"] == "no protrusion is declared near the lead"
    assert measure_formed_lead_clearance(nominal, [bare]).preflight_result().status == "WARN"


def test_a_record_missing_material_is_refused_and_named(nominal):
    def reason(**overrides):
        return the_lead(measure_formed_lead_clearance(nominal, [lead(**overrides)]).to_dict())

    no_prepared = lead()
    del no_prepared["prepared_mm"]
    measured = the_lead(measure_formed_lead_clearance(nominal, [no_prepared]).to_dict())
    assert measured["reason"] == "prepared_missing" and measured["bore"] is None
    assert measured["label"] == "J1-LOAD"
    assert reason(prepared_mm={"diameter_mm": 2.4})["reason"] == "prepared_missing"
    assert (
        reason(prepared_mm={"diameter_mm": 0.0, "tolerance_mm": 0.05})["reason"]
        == "prepared_invalid"
    )
    assert (
        reason(prepared_mm={"diameter_mm": 2.4, "tolerance_mm": -0.05})["reason"]
        == "prepared_invalid"
    )
    assert (
        reason(bore={k: v for k, v in BORE_RECORD.items() if k != "depth_mm"})["reason"]
        == "bore_missing"
    )
    assert reason(bore={**BORE_RECORD, "finished_diameter_mm": 0.0})["reason"] == "bore_invalid"

    no_envelope = lead()
    del no_envelope["envelope_mm"]
    assert (
        the_lead(measure_formed_lead_clearance(nominal, [no_envelope]).to_dict())["reason"]
        == "envelope_missing"
    )
    assert reason(envelope_mm={"height_mm": -1.0})["reason"] == "envelope_invalid"

    no_radius = lead()
    del no_radius["min_bend_radius_mm"]
    assert (
        the_lead(measure_formed_lead_clearance(nominal, [no_radius]).to_dict())["reason"]
        == "bend_radius_missing"
    )

    assert (
        reason(allowances_mm={k: v for k, v in ALLOWANCES.items() if k != "solder"})["reason"]
        == "allowance_missing"
    )
    assert reason(allowances_mm={**ALLOWANCES, "placement": -0.1})["reason"] == "allowance_invalid"

    assert reason(contact_span={"from_index": 3, "to_index": 2})["reason"] == "malformed_record"
    assert reason(contact_span={"from_index": 2, "to_index": 4})["reason"] == "malformed_record"
    assert reason(centerline_mm=[[10.0, 10.0, 1.2]])["reason"] == "malformed_record"
    assert reason(centerline_mm=[[10.0, 10.0], [11.0, 10.0]])["reason"] == "malformed_record"
    assert reason(bond="maybe")["reason"] == "malformed_record"
    assert reason(face="Q")["reason"] == "malformed_record"
    assert reason(net="")["reason"] == "malformed_record"
    assert (
        reason(protrusions=[{"label": "X", "x": 1.0, "y": 1.0}])["reason"] == "protrusions_invalid"
    )
    assert (
        reason(current={"rms_load_a": -1.0, "foil_screen_a": 12.99})["reason"] == "current_invalid"
    )
    assert reason(contact_resistance="modelled")["reason"] == "malformed_record"

    data = measure_formed_lead_clearance(nominal, [{"face": "B"}, lead()]).to_dict()
    assert data["leads"][0]["label"] == "formed_leads[0]"
    assert data["leads"][0]["reason"] == "malformed_record"
    assert data["leads"][1]["status"] == "complete"
    assert data["coverage"] == "incomplete"


# --------------------------------------------------------------------------- sidecar, films, origin


def test_sidecar_films_and_plot_origin(tmp_path, nominal):
    films = tmp_path / "films"
    wide = write_archive(
        films / "max-width.zip",
        texts(
            **{
                "B.Cu": copper_back(trace_width=1.0),
                "board-PTH.drl": pth_drill(),
                "board-NPTH.drl": npth_drill(),
            }
        ),
    )
    sidecar_path = films / "board.kicad_pcb.formed-leads.json"
    sidecar_path.write_text(
        json.dumps({"version": 1, "formed_leads": [lead(films={"max_width": "max-width.zip"})]})
    )
    sidecar = read_formed_lead_sidecar(films / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is None
    data = measure_formed_lead_clearance(nominal, sidecar).to_dict()
    assert data["coverage"] == "complete", data
    assert data["sidecar"] == {
        "member": "board.kicad_pcb.formed-leads.json",
        "status": "read",
        "detail": None,
    }
    assert sorted(data["films"]) == ["max_width", "nominal"]
    wide_rear = face(the_lead(data), "max_width", "B")["all_copper"]
    assert wide_rear["distance_mm"] == pytest.approx(1.9, abs=1e-3)
    assert wide_rear["members"]["copper"]["sha256"] == _sha(wide, "board-B_Cu.gbl")
    assert read_formed_lead_sidecar(tmp_path / "nowhere.kicad_pcb") is None

    moved = shifted([lead()], 100.0, 50.0)
    data = measure_formed_lead_clearance(nominal, moved, plot_origin_mm=(100.0, 50.0)).to_dict()
    measured = the_lead(data)
    assert data["coverage"] == "complete", data
    assert measured["bore"]["sheet"] == [110.0, 60.0]
    assert measured["bore"]["drill"]["center_mm"] == [110.0, 60.0]
    assert measured["lap"]["wettable_length_mm"] == pytest.approx(14.8 - 11.46, abs=1e-3)
    assert measured["depth"]["witness"]["point_mm"] == [111.0, 60.0, 1.2]
    assert item(measured, "C110")["distance_mm"] == pytest.approx(0.6, abs=1e-3)
    assert face(measured, "nominal", "B")["all_copper"]["distance_mm"] == pytest.approx(
        2.1, abs=1e-3
    )
    assert measured["films"]["nominal"]["board_edge"]["distance_mm"] == pytest.approx(3.4, abs=1e-3)
    wrong = measure_formed_lead_clearance(nominal, moved).to_dict()
    assert wrong["coverage"] == "incomplete" and the_lead(wrong)["reason"] == "no_drill_at_bore"


def test_loose_members_read_like_the_zip(tmp_path, nominal):
    loose = tmp_path / "loose"
    loose.mkdir()
    for name, text in control_texts().items():
        (loose / name).write_text(text)
    zipped = the_lead(measure_formed_lead_clearance(nominal, [lead()]).to_dict())
    data = the_lead(measure_formed_lead_clearance(loose, [lead()]).to_dict())
    for block in ("bore", "lap", "depth", "bend_radius", "protrusions", "current"):
        assert data[block] == zipped[block]


def test_records_naming_one_film_key_with_different_archives_refuse_the_second(tmp_path, nominal):
    films = tmp_path / "films"
    write_archive(films / "a.zip", control_texts())
    write_archive(films / "b.zip", texts(**{"board-PTH.drl": pth_drill()}))
    first = lead(films={"max_width": "a.zip"})
    second = lead(label="J2-LOAD", films={"max_width": "b.zip"})
    report = measure_formed_lead_clearance(nominal, [first, second], base_dir=films)
    data = report.to_dict()
    assert report.coverage == "incomplete"
    alone = the_lead(measure_formed_lead_clearance(nominal, [first], base_dir=films).to_dict())
    assert data["leads"][0] == alone
    refused = data["leads"][1]
    assert refused["label"] == "J2-LOAD" and refused["reason"] == "film_conflict"
    assert str(films / "a.zip") in refused["detail"] and str(films / "b.zip") in refused["detail"]
    assert data["films"]["max_width"]["archive"]["member"] == "a.zip"


def test_a_refused_record_leaves_none_of_its_films_behind(tmp_path, nominal):
    """A film a record names before its conflict is not kept (Issue #12062)."""
    films = tmp_path / "films"
    drills = {"board-PTH.drl": pth_drill(), "board-NPTH.drl": npth_drill()}
    write_archive(films / "a.zip", texts(**{"B.Cu": copper_back(trace_width=1.0), **drills}))
    write_archive(films / "b.zip", control_texts())
    records = [
        lead(films={"A": "a.zip"}),
        # C is a new name when it is read; the record is refused afterwards, on A.
        lead(label="J2-LOAD", films={"C": "ghost.zip", "A": "b.zip"}),
        lead(label="J3-LOAD", films={"C": "a.zip"}),
    ]
    report = measure_formed_lead_clearance(nominal, records, base_dir=films)
    data = report.to_dict()
    first, refused, third = data["leads"]
    assert [item["reason"] for item in data["leads"]] == [None, "film_conflict", None]
    assert refused["label"] == "J2-LOAD"
    assert refused["detail"] == (
        f"films.A is declared as {films / 'b.zip'} by J2-LOAD, "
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
        assert face(item, "C", "B")["all_copper"]["distance_mm"] == pytest.approx(1.9, abs=1e-3)


def test_an_empty_declaration_is_not_run_and_an_unreadable_one_is_reported(tmp_path, nominal):
    report = measure_formed_lead_clearance(nominal, [])
    assert report.coverage == "not_run"
    result = report.preflight_result()
    assert result.status == "OK" and "no formed leads declared" in result.message

    path = tmp_path / "board.kicad_pcb.formed-leads.json"
    path.write_text(json.dumps({"version": 1, "formed_leads": []}))
    sidecar = read_formed_lead_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is None
    assert measure_formed_lead_clearance(nominal, sidecar).coverage == "not_run"

    path.write_text("{not json")
    sidecar = read_formed_lead_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and sidecar.problem is not None
    report = measure_formed_lead_clearance(nominal, sidecar)
    data = report.to_dict()
    assert data["coverage"] == "incomplete"
    assert data["sidecar"]["status"] == "unreadable" and data["leads"] == []
    assert report.preflight_result().status == "WARN"

    path.write_text(json.dumps({"version": 2, "formed_leads": []}))
    sidecar = read_formed_lead_sidecar(tmp_path / "board.kicad_pcb")
    assert sidecar is not None and "version" in (sidecar.problem or "")


# --------------------------------------------------------------------------- export wiring


def test_the_export_step_measures_a_board_with_a_sidecar(tmp_path, nominal):
    """``ManufacturingPackage`` finds the sidecar beside the board and appends one entry."""
    from types import SimpleNamespace

    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    def package(board: Path) -> ManufacturingPackage:
        pkg = ManufacturingPackage.__new__(ManufacturingPackage)
        pkg._live_pcb_path = None
        pkg.pcb_path = board
        pkg._gerber_plot_origin = lambda: (0.0, 0.0)
        return pkg

    def measured(pkg: ManufacturingPackage) -> ManufacturingResult:
        result = ManufacturingResult(tmp_path)
        result.assembly_result = SimpleNamespace(gerber_path=nominal)
        pkg._measure_formed_lead_clearance(result)
        return result

    # Without a sidecar nothing is recorded: the package is what it was.
    bare = measured(package(tmp_path / "bare.kicad_pcb"))
    assert bare.formed_lead_clearance is None and bare.preflight_results == []

    (tmp_path / "board.kicad_pcb.formed-leads.json").write_text(
        json.dumps({"version": 1, "formed_leads": [lead(bond="open")]})
    )
    result = measured(package(tmp_path / "board.kicad_pcb"))
    (entry,) = result.preflight_results
    assert entry.name == "formed_lead_clearance" and entry.status == "OK"
    assert "1 lead(s) measured on the shipped films (nominal, no verdict)" in entry.message
    assert result.formed_lead_clearance["leads"][0]["bond"] == "open"
    assert result.formed_lead_clearance["leads"][0]["current"]["declared"] == {
        "rms_load_a": 24.24,
        "foil_screen_a": 12.99,
        "lead_minimum_a": None,
        "load_less_foil_screen_a": 11.25,
    }
    assert entry.data == result.formed_lead_clearance
    assert "bond open, lead carries none" in entry.details


# --------------------------------------------------------------------------- review regressions (#11203)


def run(nominal, record):
    return the_lead(measure_formed_lead_clearance(nominal, [record]).to_dict())


def test_a_lap_needs_a_counter_conductor_within_reach(nominal):
    far_away = lead()
    far_away["protrusions"] = [{**PROTRUSIONS[0], "x": 50.0}, PROTRUSIONS[1]]
    lap = run(nominal, far_away)["lap"]
    # Exposed copper is not a joint: nothing of the lap is within reach of REINF.
    assert lap["status"] == "complete"
    assert lap["exposed_length_mm"] == pytest.approx(5.54, abs=1e-3)
    assert lap["wettable_length_mm"] == 0.0 and "no joint is made" in lap["detail"]

    none_declared = run(nominal, lead(protrusions=[]))
    assert none_declared["lap"]["status"] == "incomplete"
    assert none_declared["lap"]["reason"] == "counter_conductor_missing"
    assert none_declared["lap"]["wettable_length_mm"] is None

    # A span wholly beyond the far face of the 1.6 mm board is not seated on the installed face.
    beyond = lead(
        centerline_mm=[
            [10.0, 10.0, -2.6],
            [10.0, 10.0, 0.2],
            [18.0, 10.0, -4.0],
            [11.0, 10.0, -4.0],
        ],
        contact_span={"from_index": 2, "to_index": 3},
    )
    lap = run(nominal, beyond)["lap"]
    assert lap["seated_length_mm"] == 0.0 and lap["exposed_length_mm"] == 0.0
    assert lap["wettable_length_mm"] == 0.0 and "beyond the installed face" in lap["detail"]


def test_the_finished_hole_is_not_wettable_copper(nominal):
    over_hole = lead(
        centerline_mm=[[10.0, 10.0, -2.6], [10.0, 10.0, 1.2], [10.2, 10.0, 1.2], [18.0, 10.0, 1.2]],
        contact_span={"from_index": 1, "to_index": 2},
    )
    lap = run(nominal, over_hole)["lap"]
    assert lap["seated_length_mm"] == pytest.approx(0.2)
    assert lap["exposed_length_mm"] == 0.0 and lap["wettable_length_mm"] == 0.0
    assert lap["exposed_area_mm2"] < 0.05


def test_bore_engagement_follows_the_radial_bound_and_the_fit_is_at_maximum(nominal):
    moved = lead(centerline_mm=[[x + 8.0, y, z] for x, y, z in CENTERLINE])
    bore = run(nominal, moved)["bore"]
    assert bore["reason"] == "lead_not_in_bore" and bore["in_bore_length_mm"] is None
    assert bore["passes_through"] is None

    offset = lead(
        centerline_mm=[
            [10.25, 10.0, -2.6],
            [10.25, 10.0, 0.2],
            [11.0, 10.0, 1.2],
            [18.0, 10.0, 1.2],
        ]
    )
    bore = run(nominal, offset)["bore"]
    assert bore["max_offset_mm"] == pytest.approx(0.25)
    assert bore["bore_fit_margin_mm"] == pytest.approx(-0.015)
    assert bore["bore_fit_margin_nominal_mm"] == pytest.approx(0.010)
    assert "-0.015 mm at the 2.450 mm maximum diameter" in bore["detail"]


def test_the_far_face_is_at_the_board_depth_and_the_edge_covers_it(nominal):
    # A tip 0.15 mm below the installed face has not reached the far face of a 1.6 mm board.
    short = lead(
        centerline_mm=[[10.0, 10.0, -0.15], [10.0, 10.0, 0.2], [11.0, 10.0, 1.2], [18.0, 10.0, 1.2]]
    )
    measured = run(nominal, short)
    assert measured["bore"]["passes_through"] is False
    assert measured["footprint"]["other_face"] == "projected"
    assert face(measured, "nominal", "F")["detail"].startswith("the lead has no portion")

    # A far-side tail that runs across the Edge.Cuts outline is a crossing, and says which portion.
    tail = lead(
        centerline_mm=[
            [1.0, 10.0, -4.0],
            [10.0, 10.0, -2.6],
            [10.0, 10.0, 0.2],
            [11.0, 10.0, 1.2],
            [18.0, 10.0, 1.2],
        ],
        contact_span={"from_index": 3, "to_index": 4},
    )
    edge = run(nominal, tail)["films"]["nominal"]["board_edge"]
    assert edge["crosses_edge"] is True and edge["distance_mm"] == 0.0
    assert edge["set_by"] == {"portion": "far", "face": "F"}
    nominal_edge = run(nominal, lead())["films"]["nominal"]["board_edge"]
    assert nominal_edge["set_by"] == {"portion": "installed", "face": "B"}


def test_a_protrusion_is_tested_against_every_segment_not_the_nearest_vertex(nominal):
    joint = {
        "label": "J2",
        "x": 15.0,
        "y": 10.0,
        "height_mm": 0.5,
        "diameter_mm": 1.0,
        "net": FOREIGN,
    }
    record = lead(
        centerline_mm=[
            [10.0, 10.0, -2.6],
            [10.0, 10.0, 1.2],
            [11.0, 10.0, 4.0],
            [18.0, 10.0, 4.0],
            [18.0, 10.2, 1.2],
            [14.0, 10.2, 1.2],
        ],
        contact_span={"from_index": 1, "to_index": 2},
        protrusions=[joint],
    )
    found = item(run(nominal, record), "J2")
    # The run at z = 4.0 clears the 0.5 mm joint; the low return at y = 10.2 passes through it.
    assert found["body_overlap"] is True and found["gap_mm"] < 0.0
    assert found["lead_z_mm"] == pytest.approx(1.2)
    assert found["segment"]["from_vertex"] == 5 and found["segment"]["to_vertex"] == 6
    high = dict(record)
    high["centerline_mm"] = record["centerline_mm"][:4]
    clear = item(run(nominal, high), "J2")
    assert clear["body_overlap"] is False and clear["gap_mm"] == pytest.approx(4.0 - 0.5 - 1.2)
    assert clear["lead_z_mm"] == pytest.approx(4.0)


def test_a_reversal_is_not_straight_travel(nominal):
    doubled = lead(
        centerline_mm=[[10.0, 10.0, -2.6], [10.0, 10.0, 1.2], [10.0, 10.0, -2.6]],
        contact_span={"from_index": 0, "to_index": 1},
    )
    bend = run(nominal, doubled)["bend_radius"]
    assert bend["status"] == "incomplete" and bend["reason"] == "bend_not_measurable"
    assert bend["unmeasurable"][0]["vertex"] == 2
    assert bend["unmeasurable"][0]["kind"] == "reverses on itself"
    assert bend["measured_min_mm"] is None and bend["below_declared"] is None
    assert "cannot be measured" in bend["detail"] and "straight" not in bend["detail"]


def test_the_required_current_is_never_negative(nominal):
    covered = run(nominal, lead(current={"rms_load_a": 3.0, "foil_screen_a": 12.99}))["current"]
    assert covered["declared"]["lead_minimum_a"] == 0.0
    assert covered["declared"]["load_less_foil_screen_a"] == pytest.approx(-9.99)
    assert "required contribution is zero" in covered["detail"]
    assert "-9.99" not in covered["detail"]
