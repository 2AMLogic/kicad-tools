"""Issue #11271: plated footprint holes against the same-face mask, stencil and land.

The board and plot helpers are those of ``tests/test_via_land_overlap.py``.
The footprint under test follows the pattern the issue reports from an
ESP32-C3-WROOM-02: a large exposed land, plated holes numbered like the land
they sit in, and stencil windows drawn as separate unnumbered apertures.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.export.footprint_hole_land_overlap import (
    CHECK_NAME,
    measure_footprint_hole_land_overlap,
)
from kicad_tools.export.via_land_overlap import _Preparation, measure_via_land_overlap
from kicad_tools.schema.pcb import PCB
from kicad_tools.schema.physical_identity import physical_pad_position
from tests.test_via_land_overlap import (
    ABSOLUTE,
    AUX,
    BACK,
    BOARD,
    COMPLETE,
    FRONT,
    HEATSINK,
    POFV,
    PROCESS,
    U1,
    U2,
    _archive,
    _board,
    _board_text,
    _drill,
    _export_rc,
    _footprint,
    _hit,
    _land,
    _layer,
    _pad,
    _via,
    _window,
)

MODULE = (130.0, 60.0)  # the exposed land, in sheet millimetres
QUINCUNX = ((-0.6, -0.6), (0.6, -0.6), (0.0, 0.0), (-0.6, 0.6), (0.6, 0.6))
CENTRE = ((0.0, 0.0),)
COMPONENT = "Plated,PTH,ComponentDrill"
VIA_DRILL = "Plated,PTH,ViaDrill"
NON_PLATED = "NonPlated,NPTH,ComponentDrill"
HEATSINK_PROPERTY = "pad_prop_heatsink"
DISK_AREA = 0.070014  # a 0.30 mm drill, shrunk by the half-step of a 3-decimal drill file
MASK = ((*MODULE, 2.9, 2.9),)
ONE_WINDOW = ((*MODULE, 1.0, 1.0),)  # centred on the land's own hole
FOUR_WINDOWS = tuple(
    (MODULE[0] + 0.75 * sx, MODULE[1] + 0.75 * sy, 1.0, 1.0) for sx in (-1, 1) for sy in (-1, 1)
)
THT = (
    '(footprint "Probe:J1" (layer "F.Cu") (at 120 60) (attr through_hole)\n'
    '  (fp_text reference "J1" (at 0 -2) (layer "F.SilkS")'
    " (effects (font (size 1 1) (thickness 0.15))))\n"
    '  (pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.6) (layers "*.Cu" "*.Mask")'
    ' (net 1 "GND"))\n'
    '  (pad "" np_thru_hole circle (at 2 0) (size 1 1) (drill 0.8) (layers "*.Cu" "*.Mask"))\n'
    ")\n"
)


def _hole(number, offset, drill=0.3, prop=HEATSINK_PROPERTY):
    property_node = f" (property {prop})" if prop else ""
    return (
        f'(pad "{number}" thru_hole circle (at {offset[0]} {offset[1]}) (size 0.6 0.6)'
        f' (drill {drill}){property_node} (layers "*.Cu" "F.Mask") (net 1 "GND"))'
    )


def _thermal(holes=QUINCUNX, prop=HEATSINK_PROPERTY, at=MODULE, windows=True):
    """An exposed land with plated holes inside it, as the ESP32-C3 module draws them.

    The stencil windows are separate unnumbered paste apertures, never a paste
    layer on the land itself.
    """
    land = _pad("19", (0, 0), (2.9, 2.9), ("F.Cu", "F.Mask"), prop)
    paste = [
        _pad("", (0.5 * sx, 0.5 * sy), (1.2, 1.2), ("F.Paste",)) for sx in (-1, 1) for sy in (-1, 1)
    ] * windows
    return _footprint(
        "U3",
        "F.Cu",
        at,
        land,
        *(_hole("19", offset, prop=prop) for offset in holes),
        *paste,
    )


def _sheet(offset):
    return MODULE[0] + offset[0], MODULE[1] + offset[1]


def _excellon(hits, function, origin=AUX):
    """One Excellon member; ``hits`` are sheet (x, y, drill, TA.AperFunction) tuples."""
    tools = sorted({(drill, attribute) for _, _, drill, attribute in hits})
    header = "".join(
        f"; #@! TA.AperFunction,{attribute}\nT{number}C{drill:.3f}\n"
        for number, (drill, attribute) in enumerate(tools, 1)
    )
    body = "".join(
        f"T{tools.index((drill, attribute)) + 1}\n{_hit(x, y, origin)}\n"
        for x, y, drill, attribute in hits
    )
    return f"M48\n; #@! TF.FileFunction,{function}\nMETRIC\n{header}%\nG90\nG05\n{body}M30\n"


def _drills(board, origin=AUX, extra=(), drop=()):
    """The classified drill members kicad-cli plots for ``board``.

    Every via is a ViaDrill, every thru-hole pad a ComponentDrill and every
    non-plated pad an NPTH ComponentDrill, each at the sheet position of its
    pad. ``drop`` removes the hits at given sheet positions, ``extra`` adds
    (x, y, drill, attribute) tuples.
    """
    bx, by = board.board_origin
    hits = [(v.position[0] + bx, v.position[1] + by, v.drill, VIA_DRILL) for v in board.vias]
    for footprint in board.footprints:
        for pad in footprint.pads:
            attribute = {"thru_hole": COMPONENT, "np_thru_hole": NON_PLATED}.get(pad.type)
            if attribute is None or not pad.drill:
                continue
            x, y = physical_pad_position(footprint, pad)
            hits.append((x + bx, y + by, pad.drill, attribute))
    hits += [*extra]
    hits = [hit for hit in hits if hit[:2] not in tuple(drop)]
    members = {
        f"{BOARD}-PTH.drl": _excellon(
            [hit for hit in hits if hit[3] != NON_PLATED], "Plated,1,2,PTH", origin
        )
    }
    unplated = [hit for hit in hits if hit[3] == NON_PLATED]
    if unplated:
        members[f"{BOARD}-NPTH.drl"] = _excellon(unplated, "NonPlated,1,2,NPTH", origin)
    return members


def _members(board, *, extra=(), origin=AUX, **layers):
    """The plot members of ``_archive`` with the drill files kicad-cli would plot."""
    return {
        **_archive(board, origin=origin, **layers),
        **_drills(board, origin, extra=extra),
    }


def _rows(result):
    assert result.name == CHECK_NAME
    return result.data["observations"]


def _one(result):
    (row,) = _rows(result)
    return row


def _identified(row):
    return {key: row[key] for key in ("face", "reference", "pad", "hole_reference", "hole_pad")}


IDENTIFIED = {
    "face": "F",
    "reference": "U3",
    "pad": "19",
    "hole_reference": "U3",
    "hole_pad": "19",
}

# Issue #11275: the four dispositions a footprint result counts, all zero.
DISPOSITIONS_ZERO = {"undeclared": 0, "filled_capped": 0, "exposed_thermal": 0, "pin_in_paste": 0}
GEOMETRY = (
    "face",
    "reference",
    "pad",
    "hole_reference",
    "hole_pad",
    "drill_file",
    "drill_center_mm",
    "drill_diameter_mm",
    "overlap_area_mm2",
    "stencil_clearance_mm",
)
PIP_SOURCE = "assembly drawing note 4, pin-in-paste reflow"
PIP = {
    "source": "project_spec",
    "name": "pin_in_paste_pads",
    "ref": "U3",
    "pad": "19",
    "declaration_source": PIP_SOURCE,
}


def _pip(ref="U3", pad="19", source=PIP_SOURCE):
    """The project's pin-in-paste pad list, naming one drilled pad."""
    from kicad_tools.spec.schema import PinInPastePad

    return [PinInPastePad(ref=ref, pad=pad, source=source)]


def _land_with_hole(reference, number, at, prop=None):
    """An exposed land with one plated hole of the same number at its centre."""
    return _footprint(
        reference,
        "F.Cu",
        at,
        _pad(number, (0, 0), (2.9, 2.9), ("F.Cu", "F.Mask"), prop),
        _hole(number, (0, 0), prop=prop),
    )


def test_a_hole_centred_in_one_stencil_aperture_overlaps_wholly(tmp_path):
    """The 0.30 mm centre hole lies wholly inside a front stencil opening."""
    board = _board(tmp_path, _thermal(CENTRE))
    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=ONE_WINDOW), use_aux_origin=True
    )

    assert result.status == "OK"
    data = result.data
    assert (data["expected_holes"], data["matched_holes"]) == (1, 1)
    assert (data["distinct_holes"], data["overlapping_holes"]) == (1, 1)
    assert data["coverage"] == COMPLETE
    assert data["frame"] == {"name": "excellon", "units": "mm", "origin": "aux_axis_origin"}
    assert data["schema_version"] == 1
    row = _one(result)
    assert _identified(row) == IDENTIFIED
    assert row["drill_file"] == f"{BOARD}-PTH.drl"
    assert row["drill_center_mm"] == [30.0, -10.0]
    assert row["drill_diameter_mm"] == 0.3
    assert row["overlap_area_mm2"] == pytest.approx(DISK_AREA, abs=1e-5)
    assert row["stencil_clearance_mm"] == 0.0
    assert row["process_disposition"] == "exposed_thermal"
    assert row["declarations"] == [HEATSINK]
    assert data["dispositions"] == DISPOSITIONS_ZERO | {"exposed_thermal": 1}
    assert data["faces"] == {
        "F": {
            "measured": True,
            "distinct_holes": 1,
            "overlapping_holes": 1,
            "observations": 1,
            "reasons": [],
        },
        "B": {
            "measured": True,
            "distinct_holes": 0,
            "overlapping_holes": 0,
            "observations": 0,
            "reasons": [],
        },
    }
    assert "1 of 1 plated footprint hole" in result.message
    assert "1 exposed_thermal" in result.message
    assert "F U3 pad 19" in result.details
    assert "0 mm stencil clearance" in result.details
    assert "\n" not in result.details
    json.dumps(result.to_dict())


def test_the_same_hole_between_four_windows_reports_zero_overlap_and_the_clearance(
    tmp_path,
):
    """Four windows leave a 0.5 mm cross the hole sits in; its edge clears each corner."""
    board = _board(tmp_path, _thermal(CENTRE))
    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=FOUR_WINDOWS), use_aux_origin=True
    )

    row = _one(result)
    assert _identified(row) == IDENTIFIED
    assert row["overlap_area_mm2"] == 0.0
    assert row["stencil_clearance_mm"] == pytest.approx(0.2036, abs=1e-3)
    assert (result.data["distinct_holes"], result.data["overlapping_holes"]) == (1, 0)
    assert result.data["dispositions"] == DISPOSITIONS_ZERO
    assert result.data["faces"]["F"]["overlapping_holes"] == 0
    assert result.data["coverage"] == COMPLETE
    assert result.status == "OK"
    assert "0 of 1 plated footprint hole" in result.message
    assert "0.2036 mm stencil clearance" in result.details


def test_each_hole_of_a_five_hole_thermal_land_is_one_observation(tmp_path):
    board = _board(tmp_path, _thermal())
    windows = tuple(
        (MODULE[0] + 0.5 * sx, MODULE[1] + 0.5 * sy, 1.2, 1.2) for sx in (-1, 1) for sy in (-1, 1)
    )

    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=windows), use_aux_origin=True
    )

    rows = _rows(result)
    assert [_identified(row) for row in rows] == [IDENTIFIED] * 5
    assert [row["drill_center_mm"] for row in rows] == [
        [29.4, -10.6],
        [29.4, -9.4],
        [30.0, -10.0],
        [30.6, -10.6],
        [30.6, -9.4],
    ]
    assert [row["overlap_area_mm2"] for row in rows] == pytest.approx([DISK_AREA] * 5, abs=1e-4)
    assert result.data["expected_holes"] == 5 == result.data["matched_holes"]
    assert result.data["distinct_holes"] == 5 == result.data["overlapping_holes"]
    assert result.data["dispositions"]["exposed_thermal"] == 5
    assert result.data["coverage"] == COMPLETE
    assert "5 of 5 plated footprint holes" in result.message


def test_routed_vias_unrelated_through_hole_pins_and_non_plated_holes_are_not_footprint_holes(
    tmp_path,
):
    """Only the footprints' own plated holes in an SMD land are the population."""
    npth_in_land = (
        '(pad "" np_thru_hole circle (at 0 0) (size 0.8 0.8) (drill 0.8) (layers "*.Cu" "*.Mask"))'
    )
    land_with_npth = _footprint(
        "U5", "F.Cu", (110.0, 60.0), _pad("1", (0, 0), (1, 1), FRONT), npth_in_land
    )
    board = _board(tmp_path, THT, land_with_npth, _via((110.6, 60.0), 1))
    members = _members(board, mask_f=_window(U1)["mask"], paste_f=_window(U1)["paste"])

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    assert (result.data["expected_holes"], result.data["matched_holes"]) == (1, 1)
    assert _rows(result) == []
    assert (result.data["distinct_holes"], result.data["overlapping_holes"]) == (0, 0)
    assert result.data["coverage"] == COMPLETE
    assert result.status == "OK"
    assert result.data["faces"]["F"]["distinct_holes"] == 0

    vias = measure_via_land_overlap(board, members, use_aux_origin=True)
    assert (vias.data["expected_vias"], vias.data["matched_vias"]) == (1, 1)
    assert vias.data["distinct_holes"] == 1
    assert vias.data["observations"][0]["reference"] == "U5"


def test_an_unnumbered_plated_hole_in_a_land_is_observed_too(tmp_path):
    """The hole is matched by position; a missing pad number is reported, not skipped."""
    board = _board(
        tmp_path, _thermal(CENTRE, prop=None).replace('(pad "19" thru_hole', '(pad "" thru_hole')
    )

    row = _one(
        measure_footprint_hole_land_overlap(
            board, _members(board, mask_f=MASK, paste_f=ONE_WINDOW), use_aux_origin=True
        )
    )

    assert row["pad"] == "19"
    assert row["hole_pad"] == ""
    assert row["process_disposition"] == "undeclared"


@pytest.mark.parametrize(
    ("process", "prop", "disposition", "declarations"),
    [
        (None, HEATSINK_PROPERTY, "exposed_thermal", [HEATSINK]),
        (None, None, "undeclared", []),
        (POFV, None, "filled_capped", [PROCESS]),
        (POFV, HEATSINK_PROPERTY, "filled_capped", [PROCESS, HEATSINK]),
    ],
)
def test_each_observation_carries_its_process_disposition(
    tmp_path, process, prop, disposition, declarations
):
    """A declared process or heatsink property is told apart from an unexplained overlap."""
    board = _board(tmp_path, _thermal(CENTRE, prop=prop))

    result = measure_footprint_hole_land_overlap(
        board,
        _members(board, mask_f=MASK, paste_f=ONE_WINDOW),
        use_aux_origin=True,
        fabrication_process=process,
    )

    row = _one(result)
    assert row["process_disposition"] == disposition
    assert row["declarations"] == declarations
    assert result.data["dispositions"][disposition] == 1
    assert result.status == ("WARN" if disposition == "undeclared" else "OK")
    assert ("1 undeclared" in result.message) == (disposition == "undeclared")


def test_declaring_the_one_undeclared_overlap_turns_warn_into_ok_and_changes_nothing_measured(
    tmp_path,
):
    """The same archive measured twice: only the disposition, its declarations
    and the status differ; the drill geometry, overlap, clearance, counts and
    coverage agree across the two runs."""
    board = _board(tmp_path, _thermal(CENTRE, prop=None))
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW)

    undeclared = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)
    declared = measure_footprint_hole_land_overlap(
        board, members, use_aux_origin=True, pin_in_paste_pads=_pip()
    )

    assert undeclared.status == "WARN"
    assert declared.status == "OK"
    before, after = _one(undeclared), _one(declared)
    assert {key: before[key] for key in GEOMETRY} == {key: after[key] for key in GEOMETRY}
    assert after["overlap_area_mm2"] == pytest.approx(DISK_AREA, abs=1e-5)
    assert before["process_disposition"] == "undeclared"
    assert before["declarations"] == []
    assert after["process_disposition"] == "pin_in_paste"
    assert after["declarations"] == [PIP]
    for key in ("expected_holes", "matched_holes", "distinct_holes", "overlapping_holes"):
        assert undeclared.data[key] == declared.data[key]
    assert declared.data["faces"] == undeclared.data["faces"]
    assert declared.data["coverage"] == COMPLETE == undeclared.data["coverage"]
    assert undeclared.data["dispositions"] == DISPOSITIONS_ZERO | {"undeclared": 1}
    assert declared.data["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 1}
    assert "1 undeclared" in undeclared.message
    assert "1 pin_in_paste" in declared.message
    assert "undeclared" not in declared.message
    assert declared.details == undeclared.details.replace("undeclared", "pin_in_paste")
    json.dumps(declared.to_dict())


def test_every_overlapping_listed_hole_is_counted_under_pin_in_paste(tmp_path):
    """The five holes share one pad number, so one declaration covers them all;
    a listed hole with zero overlap carries the declaration but is not counted."""
    board = _board(tmp_path, _thermal(prop=None))
    windows = tuple(
        (MODULE[0] + 0.5 * sx, MODULE[1] + 0.5 * sy, 1.2, 1.2) for sx in (-1, 1) for sy in (-1, 1)
    )

    result = measure_footprint_hole_land_overlap(
        board,
        _members(board, mask_f=MASK, paste_f=windows),
        use_aux_origin=True,
        pin_in_paste_pads=_pip(),
    )

    rows = _rows(result)
    assert [_identified(row) for row in rows] == [IDENTIFIED] * 5
    assert [row["overlap_area_mm2"] for row in rows] == pytest.approx([DISK_AREA] * 5, abs=1e-4)
    assert [row["process_disposition"] for row in rows] == ["pin_in_paste"] * 5
    assert [row["declarations"] for row in rows] == [[PIP]] * 5
    assert result.data["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 5}
    assert result.data["overlapping_holes"] == 5
    assert result.status == "OK"
    assert "5 pin_in_paste" in result.message

    centre = tmp_path / "centre"
    centre.mkdir()
    single = _board(centre, _thermal(CENTRE, prop=None))
    between = _one(
        measure_footprint_hole_land_overlap(
            single,
            _members(single, mask_f=MASK, paste_f=FOUR_WINDOWS),
            use_aux_origin=True,
            pin_in_paste_pads=_pip(),
        )
    )
    assert _identified(between) == IDENTIFIED
    assert between["overlap_area_mm2"] == 0.0
    assert between["process_disposition"] == "pin_in_paste"
    assert between["declarations"] == [PIP]


@pytest.mark.parametrize(
    ("process", "prop", "declarations"),
    [
        (None, None, [PIP]),
        (None, HEATSINK_PROPERTY, [PIP, HEATSINK]),
        (POFV, None, [PIP, PROCESS]),
        (POFV, HEATSINK_PROPERTY, [PIP, PROCESS, HEATSINK]),
    ],
)
def test_the_explicit_pad_selection_leads_the_declarations_and_outranks_them(
    tmp_path, process, prop, declarations
):
    """A listed hole reads ``pin_in_paste`` whatever else declares it; the other
    applicable declarations stay in the row beside the project's one."""
    board = _board(tmp_path, _thermal(CENTRE, prop=prop))

    result = measure_footprint_hole_land_overlap(
        board,
        _members(board, mask_f=MASK, paste_f=ONE_WINDOW),
        use_aux_origin=True,
        fabrication_process=process,
        pin_in_paste_pads=_pip(),
    )

    row = _one(result)
    assert row["process_disposition"] == "pin_in_paste"
    assert row["declarations"] == declarations
    assert result.data["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 1}
    assert result.status == "OK"
    assert "1 pin_in_paste" in result.message


def test_another_undeclared_overlap_or_partial_coverage_still_warns(tmp_path):
    """A second land drills an unlisted hole; one of two listed holes lacks its hit."""
    second_at = (110.0, 60.0)
    board = _board(tmp_path, _thermal(CENTRE, prop=None), _land_with_hole("J1", "1", second_at))
    members = _members(
        board,
        mask_f=(*MASK, (*second_at, 2.9, 2.9)),
        paste_f=(*ONE_WINDOW, (*second_at, 1.0, 1.0)),
    )
    both = [*_pip(), *_pip("J1", "1", "order remark")]

    partial_list = measure_footprint_hole_land_overlap(
        board, members, use_aux_origin=True, pin_in_paste_pads=_pip()
    )

    assert partial_list.data["coverage"] == COMPLETE
    assert partial_list.data["dispositions"] == DISPOSITIONS_ZERO | {
        "undeclared": 1,
        "pin_in_paste": 1,
    }
    assert partial_list.status == "WARN"
    assert "1 undeclared" in partial_list.message
    assert "1 pin_in_paste" in partial_list.message

    both_declared = measure_footprint_hole_land_overlap(
        board, members, use_aux_origin=True, pin_in_paste_pads=both
    )
    assert both_declared.data["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 2}
    assert both_declared.status == "OK"

    members[f"{BOARD}-PTH.drl"] = _drills(board, drop=[_sheet(CENTRE[0])])[f"{BOARD}-PTH.drl"]
    missing_hit = measure_footprint_hole_land_overlap(
        board, members, use_aux_origin=True, pin_in_paste_pads=both
    )
    assert missing_hit.data["coverage"] == {"status": "partial", "reasons": ["unmatched_hole"]}
    assert missing_hit.data["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 1}
    assert missing_hit.status == "WARN"
    assert "unmatched_hole" in missing_hit.message


def test_only_the_named_component_and_pad_are_declared(tmp_path):
    """The pair ``(hole_reference, hole_pad)`` is matched exactly: another
    component with the same pad number, another drilled pad under the listed
    land and an unnumbered hole keep their classification, and the routed via
    is untouched."""
    listed_at = MODULE
    same_number_at, unnumbered_at, via_land = (
        (110.0, 60.0),
        (120.0, 60.0),
        ("U1", "F.Cu", (115.0, 65.0)),
    )
    listed = _footprint(
        "U3",
        "F.Cu",
        listed_at,
        _pad("19", (0, 0), (2.9, 2.9), ("F.Cu", "F.Mask")),
        _hole("19", (-0.3, 0), prop=None),
        _hole("20", (0.3, 0), prop=None),
    )
    board = _board(
        tmp_path,
        listed,
        _land_with_hole("U4", "19", same_number_at, prop=HEATSINK_PROPERTY),
        _land_with_hole("U5", "", unnumbered_at),
        _land(via_land),
        _via((115.6, 65.0), 1),
    )
    members = _members(
        board,
        mask_f=(
            *MASK,
            (*same_number_at, 2.9, 2.9),
            (*unnumbered_at, 2.9, 2.9),
            *_window(via_land)["mask"],
        ),
        paste_f=(
            *ONE_WINDOW,
            (*same_number_at, 1.0, 1.0),
            (*unnumbered_at, 1.0, 1.0),
            *_window(via_land)["paste"],
        ),
    )

    plain = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)
    declared = measure_footprint_hole_land_overlap(
        board, members, use_aux_origin=True, pin_in_paste_pads=_pip()
    )

    assert declared.data["coverage"] == COMPLETE
    by_hole = {(row["hole_reference"], row["hole_pad"]): row for row in _rows(declared)}
    assert set(by_hole) == {("U3", "19"), ("U3", "20"), ("U4", "19"), ("U5", "")}
    assert all(row["overlap_area_mm2"] > 0.0 for row in by_hole.values())
    assert by_hole["U3", "19"]["process_disposition"] == "pin_in_paste"
    assert by_hole["U3", "19"]["declarations"] == [PIP]
    assert by_hole["U4", "19"]["process_disposition"] == "exposed_thermal"
    assert by_hole["U4", "19"]["declarations"] == [HEATSINK]
    for key in (("U3", "20"), ("U5", "")):
        assert by_hole[key]["process_disposition"] == "undeclared"
        assert by_hole[key]["declarations"] == []
    assert declared.data["dispositions"] == DISPOSITIONS_ZERO | {
        "undeclared": 2,
        "exposed_thermal": 1,
        "pin_in_paste": 1,
    }
    assert declared.status == "WARN"
    assert plain.data["dispositions"] == DISPOSITIONS_ZERO | {"undeclared": 3, "exposed_thermal": 1}
    changed = [
        before["process_disposition"] != after["process_disposition"]
        for before, after in zip(_rows(plain), _rows(declared), strict=True)
    ]
    assert changed == [True, False, False, False]

    vias = measure_via_land_overlap(board, members, use_aux_origin=True)
    assert vias.data["dispositions"] == {"undeclared": 1, "filled_capped": 0, "exposed_thermal": 0}
    assert vias.status == "WARN"


def test_a_declaration_dropped_as_malformed_leaves_its_pad_undeclared(tmp_path):
    """One malformed row is dropped alone; the valid row beside it still declares."""
    from kicad_tools.export.bom_spec_overlay import load_assembly_spec

    spec_file = tmp_path / "project.kct"
    spec_file.write_text(
        "kct_version: '1.0'\n"
        "project:\n"
        "  name: probe\n"
        "requirements:\n"
        "  manufacturing:\n"
        "    pin_in_paste_pads:\n"
        "      - ref: J1\n"
        '        pad: ""\n'
        "        source: order remark\n"
        "      - ref: U3\n"
        '        pad: "19"\n'
        f"        source: {PIP_SOURCE}\n"
    )
    spec, errors = load_assembly_spec(spec_file)
    assert spec.requirements is not None
    assert spec.requirements.manufacturing is not None
    pads = spec.requirements.manufacturing.pin_in_paste_pads
    assert pads is not None
    assert [(pad.ref, pad.pad) for pad in pads] == [("U3", "19")]
    (fault,) = errors.pin_in_paste
    assert fault.startswith("pin_in_paste_pads[0]: pad: ")
    assert "pad number" in fault

    board = _board(tmp_path, _thermal(CENTRE, prop=None), _land_with_hole("J1", "1", (110.0, 60.0)))
    result = measure_footprint_hole_land_overlap(
        board,
        _members(
            board,
            mask_f=(*MASK, (110.0, 60.0, 2.9, 2.9)),
            paste_f=(*ONE_WINDOW, (110.0, 60.0, 1.0, 1.0)),
        ),
        use_aux_origin=True,
        pin_in_paste_pads=pads,
    )

    by_hole = {(row["hole_reference"], row["hole_pad"]): row for row in _rows(result)}
    assert by_hole["U3", "19"]["process_disposition"] == "pin_in_paste"
    assert by_hole["J1", "1"]["process_disposition"] == "undeclared"
    assert result.status == "WARN"


def test_a_hole_under_a_land_without_any_stencil_window_has_no_clearance_to_measure(
    tmp_path,
):
    """No aperture on the face: zero overlap, and the clearance is ``null``, not a number."""
    board = _board(tmp_path, _thermal(CENTRE))

    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK), use_aux_origin=True
    )

    row = _one(result)
    assert row["overlap_area_mm2"] == 0.0
    assert row["stencil_clearance_mm"] is None
    assert "no stencil window" in result.details


def test_a_missing_paste_layer_leaves_the_face_unmeasured_and_coverage_partial(tmp_path):
    board = _board(tmp_path, _thermal(CENTRE))
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW)
    del members[f"{BOARD}-F_Paste.gtp"]

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    assert _rows(result) == []
    assert result.data["faces"]["F"] == {
        "measured": False,
        "distinct_holes": 0,
        "overlapping_holes": 0,
        "observations": 0,
        "reasons": ["F.Paste:missing"],
    }
    assert result.data["faces"]["B"]["measured"] is True
    assert result.data["coverage"] == {"status": "partial", "reasons": ["F.Paste:missing"]}
    assert result.status == "WARN"
    assert "F.Paste:missing" in result.message
    assert "partial" in result.message


def test_a_plot_written_for_another_origin_leaves_the_face_unmeasured(tmp_path):
    """The drill file matches the board, but the plots sit 1 mm away from the land."""
    board = _board(tmp_path, _thermal(CENTRE))
    members = _archive(
        board,
        mask_f=MASK,
        paste_f=ONE_WINDOW,
        origin=(99.0, 49.0),
    )
    members.update(_drills(board))

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    reasons = ["F.Mask:unregistered", "F.Paste:unregistered"]
    assert _rows(result) == []
    assert result.data["faces"]["F"]["reasons"] == reasons
    assert result.data["coverage"] == {"status": "partial", "reasons": reasons}
    assert "F.Mask:unregistered" in result.message


def test_an_absolute_drill_origin_registers_without_an_auxiliary_origin(tmp_path):
    board = _board(tmp_path, _thermal(CENTRE))
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW, origin=ABSOLUTE)

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=False)

    row = _one(result)
    assert row["drill_center_mm"] == [130.0, -60.0]
    assert result.data["frame"] == {"name": "excellon", "units": "mm", "origin": "absolute"}


def test_an_unknown_drill_origin_is_partial_with_nothing_measured(tmp_path):
    board = _board(tmp_path, _thermal(CENTRE))

    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=ONE_WINDOW), use_aux_origin=None
    )

    assert result.data["coverage"] == {"status": "partial", "reasons": ["registration_unknown"]}
    assert (result.data["expected_holes"], result.data["matched_holes"]) == (1, 0)
    assert _rows(result) == []
    assert result.data["faces"] == {}
    assert result.status == "WARN"


def test_two_lands_sharing_the_hole_are_ambiguous(tmp_path):
    """Another footprint's land lies over the thermal land; the hole belongs to both."""
    stacked = _footprint("U7", "F.Cu", MODULE, _pad("1", (0, 0), (2.9, 2.9), FRONT))
    board = _board(tmp_path, _thermal(CENTRE), stacked)

    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=ONE_WINDOW), use_aux_origin=True
    )

    assert _rows(result) == []
    assert result.data["distinct_holes"] == 0
    assert result.data["faces"]["F"] == {
        "measured": True,
        "distinct_holes": 0,
        "overlapping_holes": 0,
        "observations": 0,
        "reasons": ["ambiguous_land"],
    }
    assert result.data["coverage"] == {"status": "partial", "reasons": ["ambiguous_land"]}
    assert "ambiguous_land" in result.message


def test_a_hole_the_drill_file_lacks_marks_coverage_partial(tmp_path):
    board = _board(tmp_path, _thermal())
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW)
    members[f"{BOARD}-PTH.drl"] = _drills(board, drop=[_sheet(QUINCUNX[2])])[f"{BOARD}-PTH.drl"]

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    assert result.data["coverage"] == {"status": "partial", "reasons": ["unmatched_hole"]}
    assert (result.data["expected_holes"], result.data["matched_holes"]) == (5, 4)
    assert len(_rows(result)) == 4
    assert "5 expected, 4 matched" in result.message


def test_a_component_hit_with_no_footprint_hole_marks_coverage_partial(tmp_path):
    board = _board(tmp_path, _thermal(CENTRE))
    members = _members(
        board, mask_f=MASK, paste_f=ONE_WINDOW, extra=[(125.0, 65.0, 0.3, COMPONENT)]
    )

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    assert result.data["coverage"] == {"status": "partial", "reasons": ["unmatched_hit"]}
    assert len(_rows(result)) == 1


def test_two_footprint_holes_at_one_position_are_ambiguous(tmp_path):
    board = _board(tmp_path, _thermal((CENTRE[0], CENTRE[0])))

    result = measure_footprint_hole_land_overlap(
        board, _members(board, mask_f=MASK, paste_f=ONE_WINDOW), use_aux_origin=True
    )

    assert _rows(result) == []
    assert (result.data["expected_holes"], result.data["matched_holes"]) == (2, 0)
    assert result.data["coverage"] == {"status": "partial", "reasons": ["ambiguous_hit"]}


def test_a_drill_file_without_tool_classification_is_measured_but_partial(tmp_path):
    """With no TA.AperFunction the holes are still paired by position, never called complete."""
    board = _board(tmp_path, _thermal(CENTRE))
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW)
    members[f"{BOARD}-PTH.drl"] = _drill([(*_sheet(CENTRE[0]), 0.3)])

    result = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)

    row = _one(result)
    assert _identified(row) == IDENTIFIED
    assert result.data["coverage"] == {
        "status": "partial",
        "reasons": ["classification_unknown"],
    }
    assert result.status == "WARN"
    assert "classification_unknown" in result.message


def test_a_board_with_no_plated_footprint_hole_is_a_complete_zero(tmp_path):
    board = _board(tmp_path, _land(U1))

    result = measure_footprint_hole_land_overlap(board, _members(board), use_aux_origin=True)

    assert result.status == "OK"
    assert (result.data["distinct_holes"], result.data["overlapping_holes"]) == (0, 0)
    assert (result.data["expected_holes"], result.data["matched_holes"]) == (0, 0)
    assert result.data["coverage"] == COMPLETE
    assert result.data["faces"] == {}
    assert "no plated footprint hole" in result.message


def test_an_unreadable_archive_is_a_coverage_reason(tmp_path, monkeypatch):
    board = _board(tmp_path, _thermal(CENTRE))
    path = tmp_path / "gerbers.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{BOARD}-PTH.drl", "M48\n")
    broken = zipfile.BadZipFile("central directory is corrupt")

    def fail():
        raise broken

    with zipfile.ZipFile(path) as archive:
        monkeypatch.setattr(archive, "infolist", fail)
        result = measure_footprint_hole_land_overlap(board, archive, use_aux_origin=True)

    assert result.status == "WARN"
    assert result.data["coverage"] == {"status": "partial", "reasons": ["archive_unreadable"]}
    assert result.data["distinct_holes"] is None
    assert result.data["expected_holes"] is None
    assert _rows(result) == []
    assert "footprint hole land overlap not measured" in result.message


def test_geometry_prepared_for_other_inputs_is_not_measured_against(tmp_path):
    """Issue #12055: only a preparation of this very board, archive and origin is reused."""
    board = _board(tmp_path, _thermal(CENTRE))
    members = _members(board, mask_f=MASK, paste_f=ONE_WINDOW)
    alone = measure_footprint_hole_land_overlap(board, members, use_aux_origin=True)
    assert alone.data["coverage"] == COMPLETE

    for prepared in (
        _Preparation(board, _members(board), True),  # an archive that opens no mask
        _Preparation(board, members, False),  # the same archive, read at another origin
    ):
        prepared.face("F")
        result = measure_footprint_hole_land_overlap(
            board, members, use_aux_origin=True, prepared=prepared
        )
        assert result.to_dict() == alone.to_dict()


def _export_fixture(
    tmp_path, holes=QUINCUNX, prop=HEATSINK_PROPERTY, items=(), spoil=None, **layers
):
    """A project whose mocked assembly stage ships the synthetic thermal archive.

    ``items`` are board items beside the thermal footprint, ``layers`` replace
    the front mask and stencil window the archive plots over it, and ``spoil``
    edits the archive's members before they are shipped.
    """
    from kicad_tools.export import assembly

    items = (_thermal(holes, prop=prop), *items)
    project = tmp_path / "project"
    project.mkdir()
    pcb = project / f"{BOARD}.kicad_pcb"
    pcb.write_text(_board_text(*items))
    (project / f"{BOARD}.kicad_sch").write_text("(kicad_sch)")
    (project / f"{BOARD}.kicad_pro").write_text("{}")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    board = _board(scratch, *items)
    members = _members(board, **(layers or {"mask_f": MASK, "paste_f": ONE_WINDOW}))
    if spoil is not None:
        spoil(members)

    def fake_export(self, output_dir=None):
        od = Path(output_dir) if output_dir else self.config.output_dir
        od.mkdir(parents=True, exist_ok=True)
        (od / "bom_jlcpcb.csv").write_text("Comment,Designator,Footprint,LCSC Part #\n")
        gerbers = od / self.config.gerbers_subdir / "gerbers.zip"
        gerbers.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(gerbers, "w") as archive:
            for name, text in members.items():
                archive.writestr(name, text)
        return assembly.AssemblyPackageResult(
            output_dir=od, bom_path=od / "bom_jlcpcb.csv", gerber_path=gerbers
        )

    return pcb, fake_export


def _run(pcb, monkeypatch, capsys, out, assembly_export, *flags):
    from kicad_tools.export import assembly

    monkeypatch.setattr(assembly.AssemblyPackage, "export", assembly_export)
    rc = _export_rc(pcb, out, *flags)
    assert rc == 0, capsys.readouterr().out
    return out, json.loads(capsys.readouterr().out)


# Issue #12055: routed vias and a footprint hole that each reach both faces,
# with SMD lands on each. Via 1 sits in U1's front land and via 2 in U2's back
# land; the thermal hole sits in U3's front land and in U4's back land.
U4 = ("U4", "B.Cu", MODULE)
MIXED = (
    _land(U1),
    _via(U1[2], 1),
    _land(U2, layers=BACK),
    _via(U2[2], 2),
    _land(U4, size=(2.0, 2.0), layers=BACK),
)
MIXED_LAYERS = {
    "mask_f": (*_window(U1)["mask"], *MASK),
    "paste_f": (*_window(U1)["paste"], *ONE_WINDOW),
    "mask_b": (*_window(U2)["mask"], (*MODULE, 2.1, 2.1)),
    "paste_b": (*_window(U2)["paste"], *ONE_WINDOW),
}
UNREGISTERED_FRONT = ["F.Mask:unregistered", "F.Paste:unregistered"]


def _no_back_paste(members):
    del members[f"{BOARD}-B_Paste.gbp"]


def _two_front_masks(members):
    members["variant-b/F_Mask.gts"] = members[f"{BOARD}-F_Mask.gts"]


def _unsupported_front_paste(members):
    members[f"{BOARD}-F_Paste.gtp"] = "%TF.FileFunction,Paste,Top*%\n%MOMM*%\nG42*\nM02*%\n"


def _front_plots_for_another_origin(members):
    elsewhere = (99.0, 49.0)
    members[f"{BOARD}-F_Mask.gts"] = _layer(
        "Soldermask,Top", "Negative", MIXED_LAYERS["mask_f"], origin=elsewhere
    )
    members[f"{BOARD}-F_Paste.gtp"] = _layer(
        "Paste,Top", "Positive", MIXED_LAYERS["paste_f"], origin=elsewhere
    )


def _count_preparation(monkeypatch, fail_parse=None):
    """Record every Gerber parse and every land index the measurements build.

    Returns the parsed texts and the land count of each index. The parse
    numbered ``fail_parse`` raises, that one time.
    """
    import shapely

    from kicad_tools.validate import gerber_geometry

    parsed: list[str] = []
    indexed: list[int] = []
    parse, tree = gerber_geometry.parse_gerber_geometry, shapely.STRtree

    def counting_parse(text, *args, **kwargs):
        parsed.append(text)
        if len(parsed) == fail_parse:
            raise RuntimeError("boom")
        return parse(text, *args, **kwargs)

    def counting_tree(geometries, *args, **kwargs):
        indexed.append(len(geometries))
        return tree(geometries, *args, **kwargs)

    monkeypatch.setattr(gerber_geometry, "parse_gerber_geometry", counting_parse)
    monkeypatch.setattr(shapely, "STRtree", counting_tree)
    return parsed, indexed


def _independent(pcb, out, manifest):
    """Both results as two separate measurements of the shipped archive report them."""
    shipped = out / "gerbers" / "gerbers.zip"
    board = PCB.load(pcb)
    entries = []
    for measure in (measure_via_land_overlap, measure_footprint_hole_land_overlap):
        with zipfile.ZipFile(shipped) as archive:
            entries.append(
                measure(
                    board,
                    archive,
                    use_aux_origin=True,
                    fabrication_process=manifest.get("fabrication_process"),
                    archive_name="gerbers/gerbers.zip",
                    archive_sha256=hashlib.sha256(shipped.read_bytes()).hexdigest(),
                ).to_dict()
            )
    return entries


def _fail_first_read(monkeypatch, member):
    """Make the first read of the archive member raise ``OSError``, that one time.

    Returns one entry per read of the member, the failed one included.
    """
    reads: list[str] = []
    read = zipfile.ZipFile.read

    def flaky_read(self, name, *args, **kwargs):
        if getattr(name, "filename", name) == member:
            reads.append(member)
            if len(reads) == 1:
                raise OSError("transient")
        return read(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", flaky_read)
    return reads


def _run_mixed(tmp_path, monkeypatch, capsys, spoil=None, fail_parse=None, items=MIXED):
    """Export the mixed board with ``--via-land-overlap``, counting the preparation.

    Returns the exported entries, the manifest's, what independent measurements
    of the shipped archive report, and the Gerber parses and land indexes the
    export itself made.
    """
    pcb, fake_export = _export_fixture(tmp_path, CENTRE, items=items, spoil=spoil, **MIXED_LAYERS)
    parsed, indexed = _count_preparation(monkeypatch, fail_parse)
    out, exported = _run(
        pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
    )
    assert exported["success"] is True
    counts = len(parsed), [*indexed]
    manifest = json.loads((out / "manifest.json").read_text())
    return exported["preflight"], manifest["preflight"], _independent(pcb, out, manifest), counts


class TestExportEntryPoint:
    def test_the_opt_in_appends_both_results_to_the_json_and_the_manifest(
        self, tmp_path, monkeypatch, capsys
    ):
        pcb, fake_export = _export_fixture(tmp_path)
        out, exported = _run(
            pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
        )

        manifest = json.loads((out / "manifest.json").read_text())
        assert manifest["preflight"] == exported["preflight"]
        assert [entry["name"] for entry in exported["preflight"]] == [
            "via_land_overlap",
            CHECK_NAME,
        ]
        via, holes = exported["preflight"]
        assert via["data"]["expected_vias"] == 0
        record = holes["data"]
        assert holes["status"] == "OK"
        assert record["archive"] == "gerbers/gerbers.zip"
        assert (
            record["archive_sha256"]
            == hashlib.sha256((out / "gerbers" / "gerbers.zip").read_bytes()).hexdigest()
        )
        assert record["frame"]["origin"] == "aux_axis_origin"
        assert (record["expected_holes"], record["matched_holes"]) == (5, 5)
        assert (record["distinct_holes"], record["overlapping_holes"]) == (5, 5)
        assert [_identified(row) for row in record["observations"]] == [IDENTIFIED] * 5
        assert record["coverage"] == COMPLETE

    def test_both_results_prepare_each_face_once_and_report_as_independent_calls_do(
        self, tmp_path, monkeypatch, capsys
    ):
        """Issue #12055: one parse per mask and paste plot, one land index per face."""
        exported, manifest, independent, counts = _run_mixed(tmp_path, monkeypatch, capsys)

        # Four plots, and on each face the two lands: U1 and U3 in front, U2 and U4 behind.
        assert counts == (4, [2, 2])
        via, holes = (entry["data"] for entry in exported)
        assert [
            (row["face"], row["reference"], row["drill_center_mm"]) for row in via["observations"]
        ] == [("F", "U1", [10.0, -10.0]), ("B", "U2", [20.0, -20.0])]
        assert [_identified(row) for row in holes["observations"]] == [
            IDENTIFIED,
            {**IDENTIFIED, "face": "B", "reference": "U4", "pad": "1"},
        ]
        for record in (via, holes):
            assert record["coverage"] == COMPLETE
            assert [(face, info["measured"]) for face, info in record["faces"].items()] == [
                ("F", True),
                ("B", True),
            ]
        assert json.dumps(exported) == json.dumps(independent)
        assert json.dumps(manifest) == json.dumps(independent)

    @pytest.mark.parametrize(
        ("spoil", "counts", "reasons"),
        [
            pytest.param(_no_back_paste, (3, [2]), ["B.Paste:missing"], id="missing"),
            pytest.param(_two_front_masks, (3, [2]), ["F.Mask:duplicate"], id="duplicate"),
            pytest.param(
                _unsupported_front_paste, (4, [2]), ["F.Paste:unsupported"], id="unsupported"
            ),
            pytest.param(
                _front_plots_for_another_origin, (4, [2]), UNREGISTERED_FRONT, id="unregistered"
            ),
        ],
    )
    def test_a_face_left_unmeasured_is_left_unmeasured_for_both_results(
        self, tmp_path, monkeypatch, capsys, spoil, counts, reasons
    ):
        """Issue #12055: the shared verdict on a face is the one each result reached alone."""
        exported, manifest, independent, counted = _run_mixed(tmp_path, monkeypatch, capsys, spoil)

        assert counted == counts  # every readable plot once, and the measured face's lands
        face = reasons[0][0]
        for entry in exported:
            assert entry["data"]["coverage"] == {"status": "partial", "reasons": reasons}
            assert entry["data"]["faces"][face]["measured"] is False
            assert entry["data"]["faces"]["FB".replace(face, "")]["observations"] == 1
        assert json.dumps(exported) == json.dumps(independent)
        assert json.dumps(manifest) == json.dumps(independent)

    def test_a_preparation_that_raised_once_is_repeated_for_the_footprint_result(
        self, tmp_path, monkeypatch, capsys
    ):
        """Issue #12055: a failure while preparing is the via result's alone.

        The back mask fails to parse for the via result. The footprint result
        keeps the front face that was already prepared and prepares the back
        face again.
        """
        exported, manifest, independent, counts = _run_mixed(
            tmp_path, monkeypatch, capsys, fail_parse=3
        )

        assert counts == (5, [2, 2])  # front plots, the failed back mask, then both back plots
        via, holes = exported
        assert via["data"]["coverage"] == {
            "status": "partial",
            "reasons": ["measurement_failed:RuntimeError"],
        }
        assert holes["data"]["coverage"] == COMPLETE
        assert (holes["data"]["distinct_holes"], holes["data"]["overlapping_holes"]) == (1, 1)
        assert json.dumps(holes) == json.dumps(independent[1])
        assert manifest == exported

    @pytest.mark.parametrize(
        ("items", "counts"),
        [
            # The via result parses all four plots, blind to the second front mask;
            # the footprint result then parses the three it can use.
            pytest.param(MIXED, (7, [2, 2, 2]), id="with-vias"),
            pytest.param(MIXED[::2], (3, [2]), id="without-vias"),
        ],
    )
    def test_a_preparation_with_an_unread_member_is_not_handed_on(
        self, tmp_path, monkeypatch, capsys, items, counts
    ):
        """Issue #12055: a read that failed once never decides the footprint result.

        The second front mask is named by its X2 attribute alone, so while it
        cannot be read nothing says the front mask is duplicated. The footprint
        result reads the archive again and finds both.
        """
        reads = _fail_first_read(monkeypatch, "variant-b/F_Mask.gts")
        exported, manifest, independent, counted = _run_mixed(
            tmp_path, monkeypatch, capsys, _two_front_masks, items=items
        )

        assert len(reads) == 4  # the failed read, the footprint result's, two independent ones
        assert counted == counts
        holes = exported[1]
        assert holes["status"] == "WARN"
        assert holes["data"]["coverage"] == {"status": "partial", "reasons": ["F.Mask:duplicate"]}
        assert [(row["face"], row["reference"]) for row in holes["data"]["observations"]] == [
            ("B", "U4")
        ]
        assert json.dumps(holes) == json.dumps(independent[1])
        assert manifest == exported

    def test_the_default_export_is_unchanged(self, tmp_path, monkeypatch, capsys):
        pcb, fake_export = _export_fixture(tmp_path)
        out, exported = _run(pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export)

        assert "preflight" not in exported
        assert "preflight" not in json.loads((out / "manifest.json").read_text())

    def test_a_missing_archive_leaves_both_results_unmeasured(self, tmp_path, monkeypatch, capsys):
        pcb, fake_export = _export_fixture(tmp_path)

        def no_gerbers(self, output_dir=None):
            result = fake_export(self, output_dir)
            result.gerber_path.unlink()
            return result

        _out, exported = _run(
            pcb,
            monkeypatch,
            capsys,
            tmp_path / "manufacturing",
            no_gerbers,
            "--via-land-overlap",
        )

        assert [entry["name"] for entry in exported["preflight"]] == [
            "via_land_overlap",
            CHECK_NAME,
        ]
        for entry in exported["preflight"]:
            assert entry["status"] == "WARN"
            assert entry["data"]["coverage"] == {
                "status": "partial",
                "reasons": ["archive_missing"],
            }
        holes = exported["preflight"][1]["data"]
        assert (holes["distinct_holes"], holes["expected_holes"]) == (None, None)
        assert "archive_missing" in exported["preflight"][1]["message"]

    def test_a_failed_via_measurement_leaves_the_footprint_result_measured(
        self, tmp_path, monkeypatch, capsys
    ):
        from kicad_tools.export import via_land_overlap

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(via_land_overlap, "measure_via_land_overlap", boom)
        pcb, fake_export = _export_fixture(tmp_path, CENTRE)
        out, exported = _run(
            pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
        )

        assert exported["success"] is True
        via, holes = exported["preflight"]
        assert via["data"]["coverage"] == {
            "status": "partial",
            "reasons": ["measurement_failed:RuntimeError"],
        }
        assert holes["data"]["coverage"] == COMPLETE
        assert (holes["data"]["distinct_holes"], holes["data"]["overlapping_holes"]) == (1, 1)
        assert (out / "manifest.json").exists()

    def test_a_failed_footprint_measurement_leaves_the_via_result_and_never_blocks(
        self, tmp_path, monkeypatch, capsys
    ):
        from kicad_tools.export import footprint_hole_land_overlap

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            footprint_hole_land_overlap, "measure_footprint_hole_land_overlap", boom
        )
        pcb, fake_export = _export_fixture(tmp_path, CENTRE)
        out, exported = _run(
            pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
        )

        assert exported["success"] is True
        via, holes = exported["preflight"]
        assert via["data"]["coverage"] == COMPLETE
        assert via["data"]["expected_vias"] == 0
        assert holes["data"]["coverage"] == {
            "status": "partial",
            "reasons": ["measurement_failed:RuntimeError"],
        }
        assert (out / "manifest.json").exists()


def _pip_spec(source):
    """A project spec whose only declaration names U3 pad 19 for pin-in-paste."""
    return (
        "kct_version: '1.0'\n"
        "project:\n"
        "  name: probe\n"
        "requirements:\n"
        "  manufacturing:\n"
        "    pin_in_paste_pads:\n"
        "      - ref: U3\n"
        '        pad: "19"\n'
        f"        source: {source}\n"
    )


def _without_digest(entry):
    """A preflight entry minus the archive hash, which each fresh archive re-randomizes."""
    return {**entry, "data": {k: v for k, v in entry["data"].items() if k != "archive_sha256"}}


class TestPinInPasteDeclarationThroughExport:
    """Issue #11275: the selected project spec's declaration reaches the shipped result."""

    @staticmethod
    def _holes(exported):
        via, holes = exported["preflight"]
        assert via["name"] == "via_land_overlap"
        assert holes["name"] == CHECK_NAME
        return via, holes

    def test_the_discovered_spec_declares_the_hole_in_json_and_manifest(
        self, tmp_path, monkeypatch, capsys
    ):
        pcb, fake_export = _export_fixture(tmp_path, CENTRE, prop=None)
        (pcb.parent / "project.kct").write_text(_pip_spec(PIP_SOURCE))
        out, exported = _run(
            pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
        )

        via, holes = self._holes(exported)
        assert holes["status"] == "OK"
        (row,) = holes["data"]["observations"]
        assert row["process_disposition"] == "pin_in_paste"
        assert row["declarations"] == [PIP]
        assert holes["data"]["dispositions"] == DISPOSITIONS_ZERO | {"pin_in_paste": 1}
        assert holes["data"]["coverage"] == COMPLETE
        assert via["data"]["dispositions"] == {
            "undeclared": 0,
            "filled_capped": 0,
            "exposed_thermal": 0,
        }
        assert json.loads((out / "manifest.json").read_text())["preflight"] == exported["preflight"]

    def test_an_explicitly_selected_spec_outranks_the_discovered_one(
        self, tmp_path, monkeypatch, capsys
    ):
        pcb, fake_export = _export_fixture(tmp_path, CENTRE, prop=None)
        (pcb.parent / "project.kct").write_text(_pip_spec("discovered spec"))
        explicit = tmp_path / "explicit.kct"
        explicit.write_text(_pip_spec("explicit spec"))

        _out, discovered = _run(
            pcb, monkeypatch, capsys, tmp_path / "a", fake_export, "--via-land-overlap"
        )
        _out, selected = _run(
            pcb,
            monkeypatch,
            capsys,
            tmp_path / "b",
            fake_export,
            "--via-land-overlap",
            "--spec",
            str(explicit),
        )

        (_, discovered_holes), (_, selected_holes) = self._holes(discovered), self._holes(selected)
        (discovered_row,) = discovered_holes["data"]["observations"]
        (selected_row,) = selected_holes["data"]["observations"]
        assert discovered_row["declarations"] == [PIP | {"declaration_source": "discovered spec"}]
        assert selected_row["declarations"] == [PIP | {"declaration_source": "explicit spec"}]
        assert selected_holes["status"] == "OK"

    def test_no_spec_suppresses_the_declaration_and_leaves_the_via_result_identical(
        self, tmp_path, monkeypatch, capsys
    ):
        pcb, fake_export = _export_fixture(tmp_path, CENTRE, prop=None)
        (pcb.parent / "project.kct").write_text(_pip_spec(PIP_SOURCE))

        _out, declared = _run(
            pcb, monkeypatch, capsys, tmp_path / "a", fake_export, "--via-land-overlap"
        )
        _out, plain = _run(
            pcb,
            monkeypatch,
            capsys,
            tmp_path / "b",
            fake_export,
            "--via-land-overlap",
            "--no-spec",
        )

        declared_via, declared_holes = self._holes(declared)
        plain_via, plain_holes = self._holes(plain)
        assert _without_digest(declared_via) == _without_digest(plain_via)
        assert declared_holes["status"] == "OK"
        assert plain_holes["status"] == "WARN"
        for key in (
            "archive",
            "expected_holes",
            "matched_holes",
            "distinct_holes",
            "overlapping_holes",
            "faces",
            "coverage",
        ):
            assert declared_holes["data"][key] == plain_holes["data"][key]
        declared_row, plain_row = (
            declared_holes["data"]["observations"][0],
            plain_holes["data"]["observations"][0],
        )
        assert {k: declared_row[k] for k in GEOMETRY} == {k: plain_row[k] for k in GEOMETRY}
        assert plain_row["process_disposition"] == "undeclared"
        assert plain_row["declarations"] == []
        assert plain_holes["data"]["dispositions"] == DISPOSITIONS_ZERO | {"undeclared": 1}

    def test_an_unreadable_spec_declares_nothing_and_never_blocks(
        self, tmp_path, monkeypatch, capsys
    ):
        pcb, fake_export = _export_fixture(tmp_path, CENTRE, prop=None)
        (pcb.parent / "project.kct").write_text("requirements: [unclosed\n")

        out, exported = _run(
            pcb, monkeypatch, capsys, tmp_path / "manufacturing", fake_export, "--via-land-overlap"
        )

        assert exported["success"] is True
        _via, holes = self._holes(exported)
        assert holes["status"] == "WARN"
        (row,) = holes["data"]["observations"]
        assert row["process_disposition"] == "undeclared"
        assert row["declarations"] == []
        assert (out / "manifest.json").exists()


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
def test_a_kicad_cli_archive_measures_as_plotted(tmp_path):
    """Black-box check on the pinned toolchain's own drill and Gerber output."""
    from kicad_tools.export.gerber import GerberExporter

    pcb = tmp_path / "plotted.kicad_pcb"
    outline = '(gr_rect (start 105 55) (end 125 75) (layer "Edge.Cuts") (width 0.1))'
    pcb.write_text(_board_text(outline, _thermal(at=(110.0, 60.0)), _via((115.0, 65.0), 1)))
    zip_path = GerberExporter(pcb).export_for_manufacturer("jlcpcb", tmp_path / "gerbers")

    with zipfile.ZipFile(zip_path) as archive:
        result = measure_footprint_hole_land_overlap(PCB.load(pcb), archive, use_aux_origin=True)

    rows = _rows(result)
    assert [_identified(row) for row in rows] == [IDENTIFIED] * 5
    assert [row["drill_center_mm"] for row in rows] == [
        [9.4, -10.6],
        [9.4, -9.4],
        [10.0, -10.0],
        [10.6, -10.6],
        [10.6, -9.4],
    ]
    assert [row["overlap_area_mm2"] for row in rows] == pytest.approx([DISK_AREA] * 5, abs=1e-4)
    assert {row["stencil_clearance_mm"] for row in rows} == {0.0}
    assert result.data["expected_holes"] == 5 == result.data["matched_holes"]
    assert result.data["coverage"] == COMPLETE
