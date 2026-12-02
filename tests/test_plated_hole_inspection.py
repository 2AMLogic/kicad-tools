"""Issue #11453: plated-hole inspection sites located on the shipped artwork.

Every fixture is synthetic and stands on its own: the copper and drill members
of the Gerber archive ``kct export`` would ship, written the way KiCad plots
them (X2 ``TF.FileFunction``, ``TO.C`` / ``TO.P`` object attributes, y-up
coordinates, Excellon with ``TF.FILEFUNCTION`` and ``TA.APERFUNCTION``).
Sheet coordinates in the helpers are millimetres in the front view, Y up --
exactly the frame the inspection sheet reports.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from kicad_tools.export.plated_hole_inspection import (
    AMBIGUOUS_COPPER_FLASH,
    AMBIGUOUS_DRILL_HIT,
    CHECK_NAME,
    CLASSIFICATION_UNKNOWN,
    COLUMNS,
    COMPLETE,
    COPPER_FACE_MISMATCH,
    COPPER_FLASH_NOT_FOUND,
    INCOMPLETE,
    LEAD_PITCH,
    MOUNTING_HOLES,
    NO_PLATED_HIT,
    SHARED_DRILL_HIT,
    UNPLATED_HIT_ONLY,
    VIA_DRILL_ONLY,
    DeclaredPair,
    DeclaredSlot,
    declared_pairs,
    load_declared_pairs,
    measure_plated_hole_inspection,
    render_inspection_csv,
    unmeasured_plated_hole_inspection,
)

BOARD = "bank"
FRONT = f"{BOARD}-F_Cu.gtl"
BACK = f"{BOARD}-B_Cu.gbl"
PTH = f"{BOARD}-PTH.drl"
NPTH = f"{BOARD}-NPTH.drl"
COMPONENT = "Plated,PTH,ComponentDrill"
VIA = "Plated,PTH,ViaDrill"
NON_PLATED = "NonPlated,NPTH,ComponentDrill"

# The regression of the issue: C1's two 1.65 mm plated holes on 7.50 mm centres,
# Rev A, in the front-view artwork frame.
PAD_1 = (85.75, -35.5)
PAD_2 = (78.25, -35.5)
DRILL = 1.65
C1 = DeclaredPair("C1", MOUNTING_HOLES, ("1", "2"))


# --------------------------------------------------------------------------- writers


def _at(x: float, y: float, step: float = 1.0, decimals: int = 6) -> str:
    """A front-view (y-up) millimetre coordinate as a Gerber coordinate."""
    return f"X{int(round(x / step * 10**decimals))}Y{int(round(y / step * 10**decimals))}"


def _gerber(
    pads: list[tuple[str, str, tuple[float, float]]],
    *,
    function: str = "Copper,L1,Top",
    decimals: int = 6,
    units: str = "MM",
    macro_flashes: int = 1,
) -> str:
    """A copper member; each pad is ``(reference, number, (x, y))``.

    ``macro_flashes`` plots a pad that many times with the same attributes,
    the way a custom pad made of several primitives would plot.
    """
    step = 1.0 if units == "MM" else 25.4
    body = []
    for ref, number, (x, y) in pads:
        for _ in range(macro_flashes):
            body.append(
                f"%TO.C,{ref}*%\n%TO.P,{ref},{number}*%\n%TO.N,NET_{ref}_{number}*%\n"
                f"D10*\n{_at(x, y, step, decimals)}D03*\n%TD*%"
            )
    return (
        "%TF.GenerationSoftware,KiCad,Pcbnew,10.0.6*%\n"
        f"%TF.FileFunction,{function}*%\n"
        f"%FSLAX4{decimals}Y4{decimals}*%\n"
        f"%MO{units}*%\n%LPD*%\nG01*\n%ADD10C,2.500000*%\n" + "\n".join(body) + "\nM02*\n"
    )


def _excellon(
    hits: list[tuple[float, float, float, str | None]],
    *,
    function: str = "Plated,1,2,PTH",
    units: str = "METRIC",
    decimals: int = 3,
) -> str:
    """One drill member; ``hits`` are ``(x, y, drill, TA.AperFunction)``.

    An attribute of ``None`` is a tool the writer never labelled; the header
    still carries the file's plating. Coordinates and diameters are given in
    millimetres and written in the file's units.
    """
    scale = 1.0 if units == "METRIC" else 1 / 25.4
    tools = sorted({(drill, attribute) for _, _, drill, attribute in hits})
    header = []
    for number, (drill, attribute) in enumerate(tools, 1):
        if attribute is not None:
            header.append(f"; #@! TA.AperFunction,{attribute}\n")
        header.append(f"T{number}C{drill * scale:.{decimals}f}\n")
    body = "".join(
        f"T{tools.index((drill, attribute)) + 1}\n"
        f"X{x * scale:.{decimals}f}Y{y * scale:.{decimals}f}\n"
        for x, y, drill, attribute in hits
    )
    return (
        f"M48\n; #@! TF.FileFunction,{function}\n{units}\n"
        + "".join(header)
        + "%\nG90\nG05\n"
        + body
        + "M30\n"
    )


def _front(*pads: tuple[str, str, tuple[float, float]], **options) -> str:
    return _gerber(list(pads), **options)


def _back(*pads: tuple[str, str, tuple[float, float]], **options) -> str:
    return _gerber(list(pads), function="Copper,L2,Bot", **options)


def _c1(
    *, dx: float = 0.0, dy: float = 0.0, **options
) -> list[tuple[str, str, tuple[float, float]]]:
    return [
        ("C1", "1", (PAD_1[0] + dx, PAD_1[1] + dy)),
        ("C1", "2", (PAD_2[0] + dx, PAD_2[1] + dy)),
    ]


def _c1_hits(*, dx: float = 0.0, dy: float = 0.0, drill: float = DRILL) -> list[tuple]:
    return [
        (PAD_1[0] + dx, PAD_1[1] + dy, drill, COMPONENT),
        (PAD_2[0] + dx, PAD_2[1] + dy, drill, COMPONENT),
    ]


def _archive(tmp_path: Path, members: dict[str, str], name: str = "gerbers.zip") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, text in members.items():
            zf.writestr(member, text)
    return path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _measure(members, pairs, **kwargs):
    return measure_plated_hole_inspection(members, pairs, board_name=BOARD, **kwargs)


def _rows(result) -> list[dict[str, str]]:
    assert result.name == CHECK_NAME
    return result.data["rows"]


def _review_reasons(result) -> str:
    return _rows(result)[0]["review_reason"]


# --------------------------------------------------------------------------- the regression


def test_the_translation_moves_the_coordinates_and_keeps_the_pitch(tmp_path: Path):
    """Rev A -> Rev B: identical component-relative geometry, translated by (-5, 0) mm."""
    sheets = {}
    for revision, dx in (("A", 0.0), ("B", -5.0)):
        archive = _archive(
            tmp_path / revision,
            {FRONT: _front(*_c1(dx=dx)), BACK: _back(*_c1(dx=dx)), PTH: _excellon(_c1_hits(dx=dx))},
        )
        result = _measure(archive, [C1], board_revision=revision, use_aux_origin=True)
        assert result.status == "OK", result.details
        assert result.data["coverage"] == {"status": COMPLETE, "reasons": []}
        assert result.data["board_revision"] == revision
        assert result.data["frame"] == {
            "units": "mm",
            "view": "front_y_up",
            "origin": "aux_axis_origin",
        }
        sheets[revision] = _rows(result)[0]
    a, b = sheets["A"], sheets["B"]
    assert (a["pad_1_x_mm"], a["pad_1_y_mm"], a["pad_2_x_mm"], a["pad_2_y_mm"]) == (
        "85.7500",
        "-35.5000",
        "78.2500",
        "-35.5000",
    )
    assert (b["pad_1_x_mm"], b["pad_1_y_mm"], b["pad_2_x_mm"], b["pad_2_y_mm"]) == (
        "80.7500",
        "-35.5000",
        "73.2500",
        "-35.5000",
    )
    assert float(a["pad_1_x_mm"]) - float(b["pad_1_x_mm"]) == pytest.approx(5.0)
    for row in (a, b):
        assert row["pad_1_drill_diameter_mm"] == row["pad_2_drill_diameter_mm"] == "1.6500"
        assert row["nominal_pitch_mm"] == "7.5000"
        assert row["status"] == "ok" and row["review_reason"] == ""
    for column in ("gerber_archive_sha256", "drill_sha256", "f_cu_sha256", "b_cu_sha256"):
        assert a[column] != b[column], column


def test_each_row_records_the_digests_of_the_files_it_was_read_from(tmp_path: Path):
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    archive = _archive(tmp_path, members)
    row = _rows(_measure(archive, [C1], archive_name="gerbers/gerbers.zip"))[0]
    assert row["gerber_archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert row["drill_file"] == PTH
    assert row["drill_sha256"] == _sha(members[PTH])
    assert row["f_cu_sha256"] == _sha(members[FRONT])
    assert row["b_cu_sha256"] == _sha(members[BACK])
    result = _measure(archive, [C1])
    assert result.data["archive"] == "gerbers.zip"


def test_a_mapping_archive_is_named_and_hashed_from_what_it_was_given():
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    result = _measure(members, [C1], archive_name="gerbers/gerbers.zip", archive_sha256="b" * 64)
    row = _rows(result)[0]
    assert row["gerber_archive_sha256"] == "b" * 64
    assert row["drill_sha256"] == hashlib.sha256(members[PTH].encode()).hexdigest()
    assert row["status"] == "ok"


def test_every_row_carries_the_frame_and_blank_inspector_fields():
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    for origin, label in ((True, "aux_axis_origin"), (False, "absolute")):
        row = _rows(_measure(members, [C1], use_aux_origin=origin))[0]
        assert (row["units"], row["view"], row["origin"]) == ("mm", "front_y_up", label)
        for column in (
            "actual_pad_1_diameter_mm",
            "actual_pad_2_diameter_mm",
            "actual_pitch_mm",
            "inspector_notes",
        ):
            assert row[column] == "", column
    assert list(_rows(_measure(members, [C1]))[0]) == list(COLUMNS)


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ([C1], ["C1:mounting_holes"]),
        (
            [DeclaredPair("C10", LEAD_PITCH, ("1", "2")), C1],
            ["C1:mounting_holes", "C10:lead_pitch"],
        ),
        (
            [
                DeclaredPair("C1", LEAD_PITCH, ("1", "2")),
                DeclaredPair("C2", MOUNTING_HOLES, ("1", "2")),
                C1,
            ],
            ["C1:mounting_holes", "C1:lead_pitch", "C2:mounting_holes"],
        ),
    ],
)
def test_rows_keep_the_declared_pad_order_and_sort_naturally(declarations, expected):
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    rows = _rows(_measure(members, declarations))
    assert [f"{row['designator']}:{row['declaration']}" for row in rows] == expected
    for row in rows:
        assert (row["pad_1"], row["pad_2"]) == ("1", "2")
    # Only C1 is on the artwork; the others are review rows, never guessed.
    assert [row["status"] for row in rows] == [
        "ok" if row["designator"] == "C1" else "review" for row in rows
    ]


# --------------------------------------------------------------------------- the join


def test_a_plated_component_hit_is_required_not_merely_a_hit_at_the_place():
    """Only a plated ComponentDrill / MechanicalDrill satisfies; nothing else is substituted."""
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1())}
    plated = _excellon(_c1_hits())
    assert _rows(_measure({**members, PTH: plated}, [C1]))[0]["status"] == "ok"
    mechanical = _excellon([(x, y, d, "Plated,PTH,MechanicalDrill") for x, y, d, _ in _c1_hits()])
    assert _rows(_measure({**members, PTH: mechanical}, [C1]))[0]["status"] == "ok"


def test_an_unplated_hit_never_satisfies_a_plated_component_hole(tmp_path: Path):
    """The negative control of the issue: an NPTH mounting hole at a declared pad's place."""
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon([_c1_hits()[0]]),
        NPTH: _excellon([(PAD_2[0], PAD_2[1], 3.2, NON_PLATED)], function="NonPlated,1,2,NPTH"),
    }
    result = _measure(members, [C1])
    assert result.status == "WARN"
    row = _rows(result)[0]
    assert row["status"] == "review"
    assert UNPLATED_HIT_ONLY in row["review_reason"]
    assert row["pad_1_x_mm"] == "85.7500" and row["pad_1_drill_diameter_mm"] == "1.6500"
    for column in ("pad_2_x_mm", "pad_2_y_mm", "pad_2_drill_diameter_mm", "nominal_pitch_mm"):
        assert row[column] == "", column
    assert result.data["summary"] == {"declared": 1, "ok": 0, "review": 1}


def test_a_merged_plating_file_plates_by_tool_not_by_file():
    """The OSH Park style merged file: plating is the tool's, the file says MIXEDPLATING."""
    merged = f"{BOARD}-drill.drl"
    hits = [
        *_c1_hits(),
        (PAD_2[0] + 0.0, PAD_2[1] + 5.0, 3.2, NON_PLATED),
    ]
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        merged: _excellon(hits, function="MixedPlating,1,2,PTH"),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "ok"
    assert row["drill_file"] == merged


def test_a_merged_file_rejects_a_non_plated_tool_at_the_declared_place():
    merged = f"{BOARD}-drill.drl"
    hits = [_c1_hits()[0], (PAD_2[0], PAD_2[1], DRILL, NON_PLATED)]
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        merged: _excellon(hits, function="MixedPlating,1,2,PTH"),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and UNPLATED_HIT_ONLY in row["review_reason"]
    assert row["pad_2_x_mm"] == "" and row["nominal_pitch_mm"] == ""


def _shifted(**drill_options):
    return {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon(_c1_hits(dx=0.01), **drill_options),
    }


def test_a_shifted_drill_file_is_not_joined_to_the_copper():
    result = _measure(_shifted(), [C1])
    row = _rows(result)[0]
    assert row["status"] == "review"
    assert NO_PLATED_HIT in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["nominal_pitch_mm"] == ""
    assert result.status == "WARN"
    assert result.data["coverage"]["status"] == COMPLETE


@pytest.mark.parametrize(
    ("delta", "located"),
    [
        (0.0004, True),  # inside the 0.0005 mm drill step: the same hole
        (0.01, False),  # a shifted drill file
    ],
)
def test_the_join_window_is_the_drill_step_plus_the_gerber_step(delta: float, located: bool):
    """The copper flash and the drill hit are the same hole within their quantization."""
    pads = [("C1", "1", (PAD_1[0] + delta, PAD_1[1])), _c1()[1]]
    members = {FRONT: _front(*pads), BACK: _back(*pads), PTH: _excellon(_c1_hits())}
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == ("ok" if located else "review")
    assert (NO_PLATED_HIT not in row["review_reason"]) is located
    assert row["pad_1_x_mm"] == ("85.7500" if located else "")
    assert row["nominal_pitch_mm"] == ("7.5000" if located else "")


def test_the_two_faces_must_agree_on_where_the_pad_is():
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(("C1", "1", (PAD_1[0], PAD_1[1] + 0.02)), *_c1()[1:]),
        PTH: _excellon(_c1_hits()),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and COPPER_FACE_MISMATCH in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["pad_2_x_mm"] == "78.2500"
    assert row["nominal_pitch_mm"] == ""


def test_duplicate_flashes_on_one_face_are_ambiguous_not_guessed():
    members = {
        FRONT: _front(*_c1(), macro_flashes=2),
        BACK: _back(*_c1()),
        PTH: _excellon(_c1_hits()),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review"
    assert f"F.Cu:{AMBIGUOUS_COPPER_FLASH}:2" in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["pad_2_x_mm"] == "" and row["nominal_pitch_mm"] == ""


def test_a_pad_no_face_plots_is_not_found():
    members = {
        FRONT: _front(_c1()[0]),
        BACK: _back(_c1()[0]),
        PTH: _excellon(_c1_hits()),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and COPPER_FLASH_NOT_FOUND in row["review_reason"]
    assert (
        row["pad_2_x_mm"] == "" and row["pad_1_x_mm"] == "85.7500" and row["nominal_pitch_mm"] == ""
    )


def test_a_flash_without_its_pad_attribute_is_not_the_pad():
    unattributed = (
        "%TF.FileFunction,Copper,L1,Top*%\n%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n%ADD10C,2.5*%\n"
        f"D10*\n{_at(*PAD_1)}D03*\nM02*\n"
    )
    members = {FRONT: unattributed, BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    row = _rows(_measure(members, [C1]))[0]
    # F.Cu plots unattributed copper there; B.Cu alone names the pad, which is enough.
    assert row["status"] == "ok" and row["pad_1_x_mm"] == "85.7500"


def test_duplicate_plated_hits_are_ambiguous():
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon([*_c1_hits(), (PAD_1[0], PAD_1[1], 1.0, COMPONENT)]),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and f"{AMBIGUOUS_DRILL_HIT}:2" in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["pad_2_x_mm"] == "78.2500"


def test_a_via_drill_alone_does_not_satisfy_a_component_hole():
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon([_c1_hits()[0], (PAD_2[0], PAD_2[1], DRILL, VIA)]),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and VIA_DRILL_ONLY in row["review_reason"]
    assert row["pad_2_x_mm"] == "" and row["nominal_pitch_mm"] == ""


def test_an_unclassified_plated_tool_is_never_trusted_as_a_component_hole():
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon([(x, y, d, None) for x, y, d, _ in _c1_hits()]),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and CLASSIFICATION_UNKNOWN in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["pad_2_x_mm"] == "" and row["nominal_pitch_mm"] == ""


def test_two_declared_pads_on_one_hit_share_it_and_neither_is_located():
    """Pad 1 and pad 2 of one pair, or of two pairs, cannot be the same bore."""
    same = [("C1", "1", PAD_1), ("C1", "2", PAD_1)]
    members = {FRONT: _front(*same), BACK: _back(*same), PTH: _excellon([_c1_hits()[0]])}
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "review" and SHARED_DRILL_HIT in row["review_reason"]
    assert row["pad_1_x_mm"] == "" and row["pad_2_x_mm"] == "" and row["nominal_pitch_mm"] == ""


def test_an_unreadable_copper_layer_leaves_every_site_to_review():
    members = {FRONT: _front(*_c1()), PTH: _excellon(_c1_hits())}
    result = _measure(members, [C1])
    row = _rows(result)[0]
    assert row["status"] == "review" and "B.Cu:missing_artwork" in row["review_reason"]
    assert row["b_cu_sha256"] == "" and row["nominal_pitch_mm"] == ""
    assert result.data["coverage"] == {"status": INCOMPLETE, "reasons": ["B.Cu:missing_artwork"]}
    assert result.status == "WARN"


def test_a_drill_member_that_could_not_be_read_is_propagated_into_the_rows():
    gerber_drill = f"{BOARD}-drl.gbr"
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon(_c1_hits()),
        gerber_drill: "%TF.FileFunction,Drill*%\n%MOMM*%\nX85750000Y-35500000D03*\nM02*\n",
    }
    result = _measure(members, [C1])
    assert result.status == "WARN"
    assert f"{gerber_drill}:format_unknown" in _rows(result)[0]["review_reason"]
    assert f"{gerber_drill}:format_unknown" in result.data["coverage"]["reasons"]


def test_inch_units_scale_cleanly_to_millimetres():
    """An inch Gerber and an inch Excellon member both read as the same millimetres."""
    # The writers convert: a 0.05 inch (1.27 mm) drill, as the inch drill file states it.
    hits = [(x, y, 0.05 * 25.4, COMPONENT) for x, y, _, _ in _c1_hits()]
    members = {
        FRONT: _front(*_c1(), decimals=6, units="IN"),
        BACK: _back(*_c1(), decimals=6, units="IN"),
        PTH: _excellon(hits, units="INCH", decimals=6),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "ok", row["review_reason"]
    assert (row["pad_1_x_mm"], row["pad_1_y_mm"], row["pad_2_x_mm"], row["pad_2_y_mm"]) == (
        "85.7500",
        "-35.5000",
        "78.2500",
        "-35.5000",
    )
    assert row["pad_1_drill_diameter_mm"] == "1.2700" and row["nominal_pitch_mm"] == "7.5000"


def test_a_negative_zero_coordinate_prints_as_zero():
    members = {
        FRONT: _front(("C1", "1", (0.0, 0.0)), ("C1", "2", (7.5, 0.0))),
        BACK: _back(("C1", "1", (0.0, 0.0)), ("C1", "2", (7.5, 0.0))),
        PTH: _excellon([(-0.0, -0.0, DRILL, COMPONENT), (7.5, 0.0, DRILL, COMPONENT)]),
    }
    row = _rows(_measure(members, [C1]))[0]
    assert row["status"] == "ok", row["review_reason"]
    assert (row["pad_1_x_mm"], row["pad_1_y_mm"]) == ("0.0000", "0.0000")
    assert row["nominal_pitch_mm"] == "7.5000"


# --------------------------------------------------------------------------- the Gerber reader


def test_a_flash_feature_keeps_its_exact_coordinate_and_the_layer_its_resolution():
    """``flash_point`` survives an asymmetric clear cutout that shifts the centroid."""
    from kicad_tools.validate.gerber_geometry import parse_gerber_geometry

    text = (
        "%TF.FileFunction,Copper,L1,Top*%\n%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n"
        "%ADD10R,2.0X1.0*%\n%ADD11C,0.6*%\n"
        "%TO.C,R1*%\n%TO.P,R1,1*%\nD10*\nX5000000Y-3500000D03*\n%TD*%\n"
        "%LPC*%\nD11*\nX5600000Y-3500000D03*\nM02*\n"
    )
    parsed = parse_gerber_geometry(text, with_features=True)
    # The clear flash erases itself from the retained features; only the land is left.
    (land,) = parsed.features
    assert land.operation == "flash" and land.pad == ("R1", "1", None)
    # The feature frame is y down: the file's Y-3500000 is +3.5 mm.
    assert land.flash_point == (5.0, 3.5)
    assert land.geometry.centroid.x < 5.0  # the cutout moved the centroid off the flash
    assert land.geometry.area < 2.0  # ... and took a bite out of the land
    assert parsed.resolution_mm == pytest.approx(0.5e-6)
    assert parse_gerber_geometry(text).resolution_mm == pytest.approx(0.5e-6)
    inch = parse_gerber_geometry(
        "%FSLAX25Y25*%\n%MOIN*%\n%LPD*%\n%ADD10C,0.01*%\nD10*\nX10000Y0D03*\nM02*\n"
    )
    assert inch.resolution_mm == pytest.approx(0.5 * 25.4 / 10**5)
    assert inch.features == ()


# --------------------------------------------------------------------------- declarations


SPEC = """\
kct_version: '1.0'
project:
  name: Centred bank
  revision: SPEC_REV
bom_entries:
  - ref: C1
    part: SNAP-IN
    exempt: hand_solder
    exempt_reason: hand soldered after the SMT pass
    mounting_holes:
      pads: ["1", "2"]
      hole_diameter: {min_mm: 1.55, max_mm: 1.75}
      pitch: {min_mm: 7.4, max_mm: 7.6}
      source: "Vendor drawing, p. 2"
  - ref: C2, C10
    part: RADIAL
    lead:
      shape: round
      diameter_mm: 0.5
      source: "Vendor drawing, p. 1"
    lead_pitch:
      pads: ["1", "2"]
      pitch: {min_mm: 2.4, max_mm: 2.6}
      source: "Vendor drawing, p. 1"
  - ref: C3
    part: NO_PITCH
    mounting_holes:
      pads: ["1", "2"]
      hole_diameter: {min_mm: 0.9, max_mm: 1.1}
      source: "Vendor drawing, p. 3"
  - ref: C4
    part: BROKEN
    mounting_holes:
      pads: ["1", "2", "3"]
      hole_diameter: {min_mm: 0.9, max_mm: 1.1}
      pitch: {min_mm: 2.4, max_mm: 2.6}
      source: "Vendor drawing, p. 4"
"""


# Only C1 declared: the package-level DNP and no-Gerber controls read this one.
SPEC_C1 = """\
kct_version: '1.0'
project:
  name: Centred bank
bom_entries:
  - ref: C1
    part: SNAP-IN
    exempt: hand_solder
    exempt_reason: hand soldered after the SMT pass
    mounting_holes:
      pads: ["1", "2"]
      hole_diameter: {min_mm: 1.55, max_mm: 1.75}
      pitch: {min_mm: 7.4, max_mm: 7.6}
      source: "Vendor drawing, p. 2"
"""


def _spec(tmp_path: Path, text: str = SPEC) -> Path:
    path = tmp_path / "project.kct"
    path.write_text(text)
    return path


def test_the_spec_declares_both_kinds_and_keeps_a_dropped_one_as_review(tmp_path: Path):
    declarations = load_declared_pairs(_spec(tmp_path))
    assert declarations.revision == "SPEC_REV"
    assert [(p.reference, p.declaration, p.pads) for p in declarations.pairs] == [
        ("C1", MOUNTING_HOLES, ("1", "2")),
        ("C2", LEAD_PITCH, ("1", "2")),
        # C3's mounting_holes has no pitch: not a pair here.
        ("C4", MOUNTING_HOLES, ("1", "2")),
        ("C10", LEAD_PITCH, ("1", "2")),
    ]
    invalid = [p for p in declarations.pairs if p.invalid is not None]
    assert [p.reference for p in invalid] == ["C4"]
    assert invalid[0].invalid.startswith("invalid_declaration:invalid mounting_holes:")
    assert "exactly two pad numbers" in invalid[0].invalid


def test_dnp_references_are_skipped_and_a_pitchless_pattern_is_not_a_pair(tmp_path: Path):
    declarations = load_declared_pairs(_spec(tmp_path), dnp={"C2", "C4"})
    assert [p.reference for p in declarations.pairs] == ["C1", "C10"]
    # C3's mounting_holes has no pitch: one row per hole is preflight's, not a pair here.
    assert all(p.reference != "C3" for p in declarations.pairs)


def test_an_invalid_declaration_is_a_review_row_with_its_pads_and_reason(tmp_path: Path):
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    declarations = load_declared_pairs(_spec(tmp_path))
    result = _measure(members, declarations.pairs)
    rows = {row["designator"]: row for row in _rows(result)}
    assert rows["C4"]["status"] == "review"
    assert rows["C4"]["review_reason"].startswith("invalid_declaration:invalid mounting_holes")
    assert rows["C4"]["pad_1"] == "1" and rows["C4"]["pad_2"] == "2"
    assert rows["C4"]["nominal_pitch_mm"] == "" and rows["C4"]["pad_1_x_mm"] == ""
    # C2 and C10 are on no artwork: located nowhere, so review and never a guess,
    # and a reason both pads share is named once.
    assert (
        rows["C2"]["status"] == "review" and rows["C2"]["review_reason"] == COPPER_FLASH_NOT_FOUND
    )


def test_declared_pairs_without_a_spec_are_empty(tmp_path: Path):
    from kicad_tools.export.bom_spec_overlay import AssemblySpecErrors
    from kicad_tools.export.plated_hole_inspection import Declarations

    assert declared_pairs(None, AssemblySpecErrors()) == []
    assert load_declared_pairs(tmp_path / "nowhere.kct") == Declarations((), "")
    (tmp_path / "broken.kct").write_text("project: [unclosed\n")
    assert load_declared_pairs(tmp_path / "broken.kct") == Declarations((), "")


# --------------------------------------------------------------------------- record & sheet


def test_no_declared_pair_is_a_header_only_sheet_that_is_ok():
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}
    result = _measure(members, [])
    assert result.status == "OK"
    assert result.data["summary"] == {"declared": 0, "ok": 0, "review": 0}
    text = render_inspection_csv(result.data)
    assert text == ",".join(COLUMNS) + "\n"


def test_the_sheet_round_trips_through_a_csv_reader_and_the_record_through_json():
    members = {
        FRONT: _front(*_c1()),
        BACK: _back(*_c1()),
        PTH: _excellon(_c1_hits()),
        NPTH: _excellon([(PAD_2[0] + 5, PAD_2[1], 3.2, NON_PLATED)], function="NonPlated,1,2,NPTH"),
    }
    result = _measure(members, [C1, DeclaredPair("C9", LEAD_PITCH, ("1", "2"))])
    text = render_inspection_csv(result.data)
    assert "\r" not in text and text.endswith("\n")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert list(rows[0]) == list(COLUMNS)
    assert rows == [{column: row[column] for column in COLUMNS} for row in result.data["rows"]]
    assert json.loads(json.dumps(result.to_dict()))["data"]["rows"] == result.data["rows"]


def test_the_details_name_each_site_and_its_reason():
    members = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon([_c1_hits()[0]])}
    result = _measure(members, [C1])
    assert "C1 1,2 [mounting_holes]: review (no_plated_hit)" in result.details
    ok = _measure({**members, PTH: _excellon(_c1_hits())}, [C1])
    assert ok.details == "C1 1,2 [mounting_holes]: ok, pitch 7.5000 mm"
    assert "1 declared pair, 1 ok, 0 review" in ok.message


def test_unmeasured_records_why_for_every_pair_and_writes_no_geometry():
    pairs = [C1, DeclaredPair("C2", LEAD_PITCH, ("3", "4"))]
    result = unmeasured_plated_hole_inspection(
        ["archive_missing"], pairs, board_revision="B", use_aux_origin=True
    )
    assert result.status == "WARN"
    assert result.data["coverage"] == {"status": INCOMPLETE, "reasons": ["archive_missing"]}
    assert [row["review_reason"] for row in _rows(result)] == ["archive_missing"] * 2
    assert all(row["pad_1_x_mm"] == "" and row["board_revision"] == "B" for row in _rows(result))
    assert _rows(result)[1]["pad_1"] == "3" and _rows(result)[1]["origin"] == "aux_axis_origin"


# --------------------------------------------------------------------------- package entry point


def _board_text(*, revision: str | None = None, dnp: str = "") -> str:
    title = f'(title_block (rev "{revision}"))' if revision else ""
    pads = "".join(
        f'  (pad "{number}" thru_hole circle (at {offset} 0) (size 2.5 2.5) (drill {DRILL})'
        ' (layers "*.Cu" "*.Mask") (net 1 "BANK"))\n'
        for number, offset in (("1", -3.75), ("2", 3.75))
    )
    attribute = "through_hole dnp" if dnp else "through_hole"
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
  {title}
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "BANK")
  (gr_rect (start 100 100) (end 140 120) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
  (footprint "Probe:C1" (layer "F.Cu") (at 89.5 35.5) (attr {attribute})
    (fp_text reference "C1" (at 0 -2) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
{pads}  )
)
"""


def _config(**overrides):
    from kicad_tools.export.manufacturing import ManufacturingConfig
    from kicad_tools.export.preflight import PreflightConfig

    options = {
        "include_report": False,
        "include_project_zip": False,
        "latest_report_only": False,
        "emit_drc_constraints": False,
        "bom_source": "pcb",
        "preflight": PreflightConfig(skip_all=True),
    }
    options.update(overrides)
    return ManufacturingConfig(**options)


def _package(
    tmp_path: Path,
    members: dict[str, str] | None,
    *,
    config=None,
    revision: str | None = "A",
    dnp: str = "",
    spec: str | None = SPEC,
    sub: str = "",
):
    """Drive ``ManufacturingPackage.export`` with the Gerber stage replaced by ``members``."""
    from kicad_tools.export.assembly import AssemblyPackageResult
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / sub / "project"
    proj.mkdir(parents=True, exist_ok=True)
    pcb = proj / f"{BOARD}.kicad_pcb"
    pcb.write_text(_board_text(revision=revision, dnp=dnp))
    if spec is not None:
        (proj / "project.kct").write_text(spec)
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=config or _config())
    if members is None:
        pkg._generate_assembly = lambda out_dir, result: True
    else:
        staged = _archive(tmp_path / sub / "staged.zip", members)

        def fake_assembly(out_dir: Path, result):
            target = out_dir / "gerbers" / "gerbers.zip"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(staged.read_bytes())
            result.assembly_result = AssemblyPackageResult(output_dir=out_dir, gerber_path=target)
            return True

        pkg._generate_assembly = fake_assembly
    result = pkg.export(tmp_path / sub / "out")
    assert result.success, result.errors
    return result


def _inspection(result):
    return [pr for pr in result.preflight_results if pr.name == CHECK_NAME]


MEMBERS = {FRONT: _front(*_c1()), BACK: _back(*_c1()), PTH: _excellon(_c1_hits())}


def test_package_writes_the_sheet_and_binds_it_into_the_bundle(tmp_path: Path):
    result = _package(
        tmp_path,
        MEMBERS,
        config=_config(plated_hole_inspection=True),
        revision="B",
        spec=SPEC_C1,
    )
    path = tmp_path / "out" / "plated_hole_inspection.csv"
    assert result.plated_hole_inspection_path == path
    assert path in result.all_files
    assert "plated_hole_inspection.csv" in str(result)

    (entry,) = _inspection(result)
    assert entry.status == "OK"
    assert entry.data["archive"] == "gerbers/gerbers.zip"
    assert (
        entry.data["archive_sha256"]
        == hashlib.sha256((tmp_path / "out" / "gerbers" / "gerbers.zip").read_bytes()).hexdigest()
    )
    rows = list(csv.DictReader(io.StringIO(path.read_text())))
    assert rows == entry.data["rows"]
    assert rows[0]["board_revision"] == "B"
    assert rows[0]["designator"] == "C1" and rows[0]["declaration"] == "mounting_holes"
    assert rows[0]["pad_1_x_mm"] == "85.7500" and rows[0]["pad_2_x_mm"] == "78.2500"
    assert rows[0]["nominal_pitch_mm"] == "7.5000"
    assert rows[0]["status"] == "ok"
    # ``generic`` plots with the default GerberConfig, which uses the aux origin.
    assert rows[0]["origin"] == "aux_axis_origin"

    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["files"]["plated_hole_inspection.csv"] == {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size": path.stat().st_size,
    }
    assert next(p for p in manifest["preflight"] if p["name"] == CHECK_NAME) == entry.to_dict()
    assert "plated_hole_inspection.csv" in result.readme_path.read_text()
    assert "Plated-hole inspection" in result.readme_path.read_text()


def test_package_translates_rev_a_to_rev_b_on_identical_geometry(tmp_path: Path):
    sheets = {}
    for revision, dx in (("A", 0.0), ("B", -5.0)):
        members = {
            FRONT: _front(*_c1(dx=dx)),
            BACK: _back(*_c1(dx=dx)),
            PTH: _excellon(_c1_hits(dx=dx)),
        }
        result = _package(
            tmp_path,
            members,
            config=_config(plated_hole_inspection=True),
            revision=revision,
            spec=SPEC_C1,
            sub=revision,
        )
        (entry,) = _inspection(result)
        assert entry.status == "OK", entry.details
        sheets[revision] = entry.data["rows"][0]
    a, b = sheets["A"], sheets["B"]
    assert (a["pad_1_x_mm"], a["pad_2_x_mm"]) == ("85.7500", "78.2500")
    assert (b["pad_1_x_mm"], b["pad_2_x_mm"]) == ("80.7500", "73.2500")
    assert a["pad_1_y_mm"] == b["pad_1_y_mm"] == "-35.5000"
    assert a["nominal_pitch_mm"] == b["nominal_pitch_mm"] == "7.5000"
    assert a["pad_1_drill_diameter_mm"] == b["pad_1_drill_diameter_mm"] == "1.6500"
    for column in ("gerber_archive_sha256", "drill_sha256", "f_cu_sha256", "b_cu_sha256"):
        assert a[column] != b[column]


def test_package_skips_dnp_footprints(tmp_path: Path):
    """The same spec and artwork, with and without the footprint marked DNP."""
    placed = _package(
        tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1, sub="placed"
    )
    (entry,) = _inspection(placed)
    assert entry.status == "OK" and entry.data["summary"]["declared"] == 1
    skipped = _package(
        tmp_path,
        MEMBERS,
        config=_config(plated_hole_inspection=True),
        dnp="yes",
        spec=SPEC_C1,
        sub="dnp",
    )
    (entry,) = _inspection(skipped)
    assert entry.status == "OK"
    assert entry.data["rows"] == []
    assert entry.data["summary"]["declared"] == 0


def test_package_falls_back_to_the_spec_revision_when_the_board_names_none(tmp_path: Path):
    result = _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), revision=None)
    (entry,) = _inspection(result)
    assert entry.data["board_revision"] == "SPEC_REV"


def test_package_names_no_revision_when_neither_board_nor_spec_has_one(tmp_path: Path):
    result = _package(
        tmp_path,
        MEMBERS,
        config=_config(plated_hole_inspection=True),
        revision=None,
        spec="kct_version: '1.0'\nproject:\n  name: Bank\n  revision: ''\n",
    )
    (entry,) = _inspection(result)
    assert entry.data["board_revision"] == ""


def test_package_without_the_opt_in_is_unchanged(tmp_path: Path, monkeypatch):
    """The no-request control: no sheet, no result, and the measurement is never invoked."""
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

    assert ManufacturingConfig().plated_hole_inspection is False
    called = []
    monkeypatch.setattr(
        ManufacturingPackage,
        "_measure_plated_hole_inspection",
        lambda self, result: called.append(result),
    )
    result = _package(tmp_path, MEMBERS)
    assert called == []
    assert _inspection(result) == []
    assert result.plated_hole_inspection_path is None
    assert not (tmp_path / "out" / "plated_hole_inspection.csv").exists()
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert all(p["name"] != CHECK_NAME for p in manifest.get("preflight", []))
    assert "plated_hole_inspection.csv" not in manifest["files"]
    assert "plated_hole_inspection.csv" not in result.readme_path.read_text()


def test_package_without_gerbers_is_not_measured_and_writes_no_sheet(tmp_path: Path):
    result = _package(
        tmp_path,
        None,
        config=_config(plated_hole_inspection=True, include_gerbers=False),
        spec=SPEC_C1,
    )
    (entry,) = _inspection(result)
    assert entry.status == "WARN"
    assert entry.data["coverage"] == {"status": INCOMPLETE, "reasons": ["archive_missing"]}
    assert entry.data["rows"][0]["review_reason"] == "archive_missing"
    assert result.plated_hole_inspection_path is None
    assert not (tmp_path / "out" / "plated_hole_inspection.csv").exists()


def test_package_never_fails_on_a_measurement_error(tmp_path: Path, monkeypatch):
    import kicad_tools.export.plated_hole_inspection as inspection

    def boom(*args, **kwargs):
        raise RuntimeError("probe")

    monkeypatch.setattr(inspection, "measure_plated_hole_inspection", boom)
    result = _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1)
    assert result.errors == []
    (entry,) = _inspection(result)
    assert entry.status == "WARN"
    assert entry.data["rows"][0]["review_reason"] == "measurement_failed:RuntimeError"
    assert result.plated_hole_inspection_path is None


def test_package_dry_run_lists_the_sheet_without_writing_it(tmp_path: Path):
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / "project"
    proj.mkdir()
    pcb = proj / f"{BOARD}.kicad_pcb"
    pcb.write_text(_board_text())
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=_config())
    pkg.config.plated_hole_inspection = True
    result = pkg.export(tmp_path / "out", dry_run=True)
    assert result.plated_hole_inspection_path == tmp_path / "out" / "plated_hole_inspection.csv"
    assert result.plated_hole_inspection_path in result.all_files
    assert not (tmp_path / "out").exists()
    pkg.config.plated_hole_inspection = False
    assert pkg.export(tmp_path / "out", dry_run=True).plated_hole_inspection_path is None


def test_package_withdraws_an_earlier_sheet_once_the_opt_in_is_off(tmp_path: Path):
    """A stale sheet is the hazard: its coordinates describe artwork that no longer ships."""
    first = _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1)
    assert first.plated_hole_inspection_path is not None
    second = _package(
        tmp_path,
        {
            FRONT: _front(*_c1(dx=-5.0)),
            BACK: _back(*_c1(dx=-5.0)),
            PTH: _excellon(_c1_hits(dx=-5.0)),
        },
        config=_config(),
        sub="",
    )
    assert second.plated_hole_inspection_path is None
    assert not (tmp_path / "out" / "plated_hole_inspection.csv").exists()
    assert _inspection(second) == []
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert "plated_hole_inspection.csv" not in manifest["files"]


def test_package_withdraws_the_earlier_sheet_when_it_cannot_measure(tmp_path: Path):
    """No sheet is left in the bundle against artwork that was not read."""
    _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1)
    again = _package(
        tmp_path,
        None,
        config=_config(plated_hole_inspection=True, include_gerbers=False),
        spec=SPEC_C1,
    )
    assert again.plated_hole_inspection_path is None
    assert not (tmp_path / "out" / "plated_hole_inspection.csv").exists()
    (entry,) = _inspection(again)
    assert entry.status == "WARN" and entry.data["coverage"]["reasons"] == ["archive_missing"]
    assert (
        "plated_hole_inspection.csv"
        not in json.loads((tmp_path / "out" / "manifest.json").read_text())["files"]
    )


def test_package_replaces_its_own_earlier_sheet(tmp_path: Path):
    _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1)
    again = _package(
        tmp_path,
        {
            FRONT: _front(*_c1(dx=-5.0)),
            BACK: _back(*_c1(dx=-5.0)),
            PTH: _excellon(_c1_hits(dx=-5.0)),
        },
        config=_config(plated_hole_inspection=True),
        spec=SPEC_C1,
    )
    rows = list(csv.DictReader(io.StringIO(again.plated_hole_inspection_path.read_text())))
    assert rows[0]["pad_1_x_mm"] == "80.7500"


def test_package_refuses_a_sheet_it_did_not_write(tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "plated_hole_inspection.csv").write_text("mine\n")
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / "project"
    proj.mkdir()
    pcb = proj / f"{BOARD}.kicad_pcb"
    pcb.write_text(_board_text())
    pkg = ManufacturingPackage(
        pcb_path=pcb, manufacturer="generic", config=_config(plated_hole_inspection=True)
    )
    result = pkg.export(out)
    assert not result.success
    assert any(
        "Plated-hole inspection sheet conflicts with an existing file" in e for e in result.errors
    )
    assert (out / "plated_hole_inspection.csv").read_text() == "mine\n"


def test_package_refuses_to_overwrite_a_sheet_the_inspector_filled_in(tmp_path: Path):
    """The manifest still names the sheet, but its bytes changed: it is theirs now."""
    _package(tmp_path, MEMBERS, config=_config(plated_hole_inspection=True), spec=SPEC_C1)
    sheet = tmp_path / "out" / "plated_hole_inspection.csv"
    sheet.write_text(sheet.read_text().replace(",ok,", ",ok,1.6400"))
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / "project"
    pcb = proj / f"{BOARD}.kicad_pcb"
    pkg = ManufacturingPackage(
        pcb_path=pcb, manufacturer="generic", config=_config(plated_hole_inspection=True)
    )
    result = pkg.export(tmp_path / "out")
    assert not result.success
    assert any("differs from the previous export manifest" in e for e in result.errors)
    assert "1.6400" in sheet.read_text()


def test_package_leaves_a_foreign_sheet_alone_without_the_opt_in(tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "plated_hole_inspection.csv").write_text("mine\n")
    from kicad_tools.export.manufacturing import ManufacturingPackage

    proj = tmp_path / "project"
    proj.mkdir()
    pcb = proj / f"{BOARD}.kicad_pcb"
    pcb.write_text(_board_text())
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=_config())
    pkg._generate_assembly = lambda out_dir, result: True
    result = pkg.export(out)
    assert result.success, result.errors
    assert (out / "plated_hole_inspection.csv").read_text() == "mine\n"
    assert (
        "plated_hole_inspection.csv" not in json.loads((out / "manifest.json").read_text())["files"]
    )


def test_a_configured_output_cannot_take_the_sheet_name():
    from kicad_tools.export.manufacturing import PLATED_HOLE_INSPECTION_FILENAME, _PackageOutputs

    with pytest.raises(ValueError, match="conflicts with the plated-hole inspection sheet"):
        _PackageOutputs(
            Path("/tmp/x"),
            _config(bom_filename=PLATED_HOLE_INSPECTION_FILENAME),
            "generic",
            purchasing=False,
            inspection=True,
        )


def _slot_program(routed):
    def cut(start, end):
        return f"G00{start}\nM15\nG01{end}\nM16\nG05" if routed else f"{start}G85{end}\nG05"

    header = (
        "M48\n; #@! TF.FileFunction,Plated,1,4,PTH\nMETRIC\n"
        "; #@! TA.AperFunction,Plated,PTH,ComponentDrill\nT1C1.280\n"
        "; #@! TA.AperFunction,Plated,PTH,ComponentDrill\nT2C1.360\n%\nG90\nG05\n"
    )
    first = cut("X132.56Y-142.7", "X131.24Y-142.7")
    second = cut("X127.17Y-139.65", "X125.73Y-139.65")
    return header + f"T1\n{first}\nT2\n{second}\nX20.0Y30.0\nM30\n"


@pytest.mark.parametrize("routed", [False, True])
def test_export_declared_slots_from_shipped_artwork(tmp_path, monkeypatch, routed):
    from kicad_tools.export.drill_via_match import parse_excellon

    # The lead angle is relative. The board's two absolute drill axes are horizontal.
    spec = SPEC_C1.split("    mounting_holes:")[0].replace("C1", "Q1A") + (
        "    pad_leads:\n"
        '      "1": {shape: rectangular, width_mm: 1.5, thickness_mm: 0.6, slot_angle_deg: 45, source: drawing}\n'
        '      "2": {shape: round, diameter_mm: 1.1, source: drawing}\n'
    )
    board = _board_text().replace("C1", "Q1A").replace("(drill 1.65)", "(drill oval 2.60 1.28)", 1)
    board = board.replace("(drill 1.65)", "(drill oval 1.36 2.80)").replace(
        "(at 3.75 0)", "(at 3.75 0 90)"
    )
    monkeypatch.setattr(__name__ + "._board_text", lambda **kwargs: board)
    pads = [("Q1A", "1", (131.9, -142.7)), ("Q1A", "2", (126.45, -139.65))]
    members = {FRONT: _front(*pads), BACK: _back(*pads), PTH: _slot_program(routed)}
    result = _package(tmp_path, members, spec=spec, config=_config(plated_slot_inspection=True))
    rows = list(csv.DictReader(io.StringIO(result.plated_hole_inspection_path.read_text())))
    assert [
        (
            r["designator"],
            r["pad"],
            r["center_x_mm"],
            r["center_y_mm"],
            r["nominal_length_mm"],
            r["nominal_width_mm"],
            r["axis_deg"],
        )
        for r in rows
    ] == [
        ("Q1A", "1", "131.9000", "-142.7000", "2.6000", "1.2800", "0.0000"),
        ("Q1A", "2", "126.4500", "-139.6500", "2.8000", "1.3600", "0.0000"),
    ]
    for row in rows:
        assert row["status"] == "ok"
        assert row["drill_classification"] == "plated_component"
        assert row["drill_sha256"] == _sha(members[PTH])
        assert row["f_cu_sha256"] == _sha(members[FRONT])
        assert row["b_cu_sha256"] == _sha(members[BACK])
        assert row["gerber_archive_sha256"] == _inspection(result)[0].data["archive_sha256"]
        assert row["actual_length_mm"] == row["actual_width_mm"] == row["inspector_notes"] == ""
    parsed = parse_excellon(PTH, members[PTH])
    assert [h.center_mm for h in parsed.hits] == [(20.0, 30.0)]


_FIRST_CUT = "X132.56Y-142.7G85X131.24Y-142.7"
_SLOT_PAD = ("Q1A", "1", (131.9, -142.7))


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize(
    ("other_cut", "overlaps"),
    [
        ("X131.9Y-143.2", True),  # A 1 mm bore widens the cut to 1.640 mm.
        ("X131.9Y-143.840", True),  # Tangent at the slot wall.
        ("X131.9Y-143.841", False),
        ("X131.9Y-144.2", False),
        ("X133.2Y-143.2", True),  # Hits the slot's round end.
        ("X133.7Y-143.3", False),
        ("X131.5Y-140.0G85X131.5Y-143.0", True),  # Crossing cut, different midpoint.
        ("X131.5Y-140.0G85X131.5Y-141.3", False),
    ],
)
def test_another_drill_cut_must_clear_the_slot_sweep(routed, other_cut, overlaps):
    program = _slot_program(routed).replace(
        "%\n", "; #@! TA.AperFunction,Plated,PTH,ComponentDrill\nT3C1.000\n%\n"
    )
    program = program.replace("M30", f"T3\n{other_cut}\nM30")
    result = _measure(
        {FRONT: _front(_SLOT_PAD), BACK: _back(_SLOT_PAD), PTH: program},
        [],
        slots=[DeclaredSlot("Q1A", "1", 0)],
    )
    (row,) = _rows(result)
    if overlaps:
        assert row["status"] == "review" and row["review_reason"] == AMBIGUOUS_DRILL_HIT
        assert not any(
            row[k] for k in ("center_x_mm", "axis_deg", "nominal_length_mm", "nominal_width_mm")
        )
    else:
        assert row["status"] == "ok" and row["nominal_width_mm"] == "1.2800"


def test_overlapping_cut_in_a_separate_nonplated_drill_program_requires_review():
    members = {
        FRONT: _front(_SLOT_PAD),
        BACK: _back(_SLOT_PAD),
        PTH: _slot_program(False),
        NPTH: _excellon([(131.9, -143.2, 1.0, NON_PLATED)], function="NonPlated,1,4,NPTH"),
    }
    (row,) = _rows(_measure(members, [], slots=[DeclaredSlot("Q1A", "1", 0)]))
    assert row["status"] == "review" and row["review_reason"] == AMBIGUOUS_DRILL_HIT
    assert row["nominal_width_mm"] == ""


@pytest.mark.parametrize(
    ("original", "replacement", "back_pad", "reason"),
    [
        (_FIRST_CUT, "X131.9Y-142.04G85X131.9Y-143.36", _SLOT_PAD, "slot_axis_mismatch"),
        (_FIRST_CUT, "X132.57Y-142.7G85X131.25Y-142.7", _SLOT_PAD, "no_plated_slot"),
        (_FIRST_CUT, "", _SLOT_PAD, "no_plated_slot"),
        ("", "", ("Q1A", "1", (131.9, -142.8)), COPPER_FACE_MISMATCH),
        ("", "", ("Q1A", "9", (131.9, -142.7)), COPPER_FLASH_NOT_FOUND),
        (COMPONENT, VIA, _SLOT_PAD, "not_plated_component_slot"),
        (COMPONENT, NON_PLATED, _SLOT_PAD, "not_plated_component_slot"),
        (COMPONENT, "Plated,PTH,MechanicalDrill", _SLOT_PAD, "not_plated_component_slot"),
        (COMPONENT, "", _SLOT_PAD, "not_plated_component_slot"),
        (_FIRST_CUT, _FIRST_CUT + "\nX131.9Y-142.7", _SLOT_PAD, AMBIGUOUS_DRILL_HIT),
        (_FIRST_CUT, _FIRST_CUT + "\n" + _FIRST_CUT, _SLOT_PAD, AMBIGUOUS_DRILL_HIT),
        (
            _FIRST_CUT,
            "G00X0.0Y0.0\nM15\nG01X2.0Y0.0\nG01X2.0Y1.0\nM16",
            _SLOT_PAD,
            "slot_geometry_unknown",
        ),
    ],
)
def test_unresolved_slot_geometry_stays_blank(original, replacement, back_pad, reason):
    program = _slot_program(False).replace(original, replacement, 1)
    program = program.replace("FileFunction,Plated", "FileFunction,MixedPlating")
    members = {FRONT: _front(_SLOT_PAD), BACK: _back(back_pad), "bank-drill.drl": program}
    result = _measure(members, [], slots=[DeclaredSlot("Q1A", "1", 0)])
    (row,) = _rows(result)
    assert result.status == "WARN" and row["status"] == "review"
    assert reason in row["review_reason"]
    assert row["center_x_mm"] == row["axis_deg"] == row["nominal_length_mm"] == ""


def test_slot_shared_by_two_pad_identities_is_unresolved():
    pads = [("Q1A", pin, (131.9, -142.7)) for pin in ("1", "3")]
    result = _measure(
        {FRONT: _front(*pads), BACK: _back(*pads), PTH: _slot_program(False)},
        [],
        slots=[DeclaredSlot(ref, pin) for ref, pin, _ in pads],
    )
    for row in _rows(result):
        assert row["review_reason"] == SHARED_DRILL_HIT and row["center_x_mm"] == ""


def test_mixed_inspection_keeps_round_pairs_and_slots_distinct():
    pads = [("Q1A", "1", (131.9, -142.7)), *_c1()]
    drills = _slot_program(True).replace("M30", "X85.75Y-35.5\nX78.25Y-35.5\nM30")
    result = _measure(
        {FRONT: _front(*pads), BACK: _back(*pads), PTH: drills},
        [C1],
        slots=[DeclaredSlot("Q1A", "1")],
    )
    pair, slot = _rows(result)
    assert result.status == "OK"
    assert pair["nominal_pitch_mm"] == "7.5000" and pair["nominal_length_mm"] == ""
    assert slot["nominal_pitch_mm"] == "" and slot["nominal_length_mm"] == "2.6000"


def test_diagonal_slot_axis_in_front_view_is_undirected():
    program = _slot_program(False).replace(_FIRST_CUT, "X132.4Y-142.2G85X131.4Y-143.2")
    result = _measure(
        {FRONT: _front(_SLOT_PAD), BACK: _back(_SLOT_PAD), PTH: program},
        [],
        slots=[DeclaredSlot("Q1A", "1", 45)],
    )
    (row,) = _rows(result)
    assert row["status"] == "ok" and row["axis_deg"] == "45.0000"
