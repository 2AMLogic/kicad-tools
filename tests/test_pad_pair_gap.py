"""Issue #11280: named THT-to-SMD pad pair gaps measured on the shipped Gerbers.

Every fixture is synthetic and stands on its own: the copper members of the
Gerber archive ``kct export`` would ship, written the way KiCad plots them (X2
``TF.FileFunction``, ``TO.N`` / ``TO.C`` / ``TO.P`` object attributes, the
``%AMRoundRect`` macro KiCad 10 flashes a roundrect land with, y-up
coordinates). Sheet coordinates in the helpers are millimetres, y down, exactly
as a ``.kicad_pcb`` stores them.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from kicad_tools.export.pad_pair_gap import (
    AMBIGUOUS,
    CALIBRATED_SOURCE,
    CHECK_NAME,
    EXPLICIT_SOURCE,
    FAIL,
    INCOMPLETE,
    NOT_FOUND,
    PASS,
    UNMEASURED,
    Limit,
    PadPair,
    measure_pad_pair_gap,
    profile_limit,
    unmeasured_pad_pair_gap,
)
from kicad_tools.validate.rules.tht_smd_spacing import DANGER_MM, WARNING_MM

BOARD = "board"
FRONT = f"{BOARD}-F_Cu.gtl"
BACK = f"{BOARD}-B_Cu.gbl"
J2_1 = ("J2", "1")
J2_5 = ("J2", "5")
R53_2 = ("R53", "2")
JLCPCB = Limit(WARNING_MM, "jlcpcb profile tht_smd_warning_mm")
# THT roundrect land: 1.7 mm square, 0.25 mm corner radius, flashed as KiCad 10 does.
ROUNDRECT = (
    "RoundRect,0.250000X-0.600000X-0.600000X0.600000X-0.600000X0.600000X0.600000X"
    "-0.600000X0.600000X0"
)
# SMD rect land: 1.0 mm wide, 0.5 mm tall.
SMD = "R,1.000000X0.500000"


# --------------------------------------------------------------------------- Gerber writer

FORMAT = (
    "%FSLAX46Y46*%\n"
    "G04 Gerber Fmt 4.6, Leading zero omitted, Abs format (unit mm)*\n"
    "%MOMM*%\n"
    "%LPD*%\n"
    "G01*\n"
)

# KiCad 10's %AMRoundRect body, byte-identical on every layer in the committed
# archives (issue #8959): comment, outline, 4 circles, 4 vector lines.
KICAD_ROUNDRECT = (
    "%AMRoundRect*\n"
    "0 Rectangle with rounded corners*\n"
    "0 $1 Rounding radius*\n"
    "0 $2 $3 $4 $5 $6 $7 $8 $9 X,Y pos of 4 corners*\n"
    "0 Add a 4 corners polygon primitive as box body*\n"
    "4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*\n"
    "0 Add four circle primitives for the rounded corners*\n"
    "1,1,$1+$1,$2,$3*\n"
    "1,1,$1+$1,$4,$5*\n"
    "1,1,$1+$1,$6,$7*\n"
    "1,1,$1+$1,$8,$9*\n"
    "0 Add four rect primitives between the rounded corners*\n"
    "20,1,$1+$1,$2,$3,$4,$5,0*\n"
    "20,1,$1+$1,$4,$5,$6,$7,0*\n"
    "20,1,$1+$1,$6,$7,$8,$9,0*\n"
    "20,1,$1+$1,$8,$9,$2,$3,0*%\n"
)


def _at(x: float, y: float) -> str:
    """A y-down board coordinate as a Gerber (y-up) coordinate."""
    return f"X{int(round(x * 1_000_000))}Y{-int(round(y * 1_000_000))}"


class Gerber:
    """A minimal KiCad-flavoured Gerber writer: apertures, the roundrect macro, flashes, X2."""

    def __init__(self, function: str) -> None:
        self.function = function
        self.apertures: dict[str, int] = {}
        self.macro = False
        self.body: list[str] = []

    def aperture(self, template: str) -> str:
        if template not in self.apertures:
            self.apertures[template] = 10 + len(self.apertures)
            if template.startswith("RoundRect"):
                self.macro = True
        return f"D{self.apertures[template]}*"

    def flash(self, x: float, y: float, template: str) -> None:
        self.body.append(f"{self.aperture(template)}\n{_at(x, y)}D03*")

    def pad(self, net: str, ref: str, pin: str, at: tuple[float, float], template: str) -> None:
        """Flash one land with the X2 attributes KiCad plots a pad with."""
        self.body.append(f"%TO.C,{ref}*%\n%TO.P,{ref},{pin}*%\n%TO.N,{net}*%")
        self.flash(at[0], at[1], template)
        self.body.append("%TD*%")

    def text(self) -> str:
        header = (
            "%TF.GenerationSoftware,KiCad,Pcbnew,10.0.6*%\n"
            f"%TF.FileFunction,{self.function}*%\n"
            "%TF.FilePolarity,Positive*%\n"
        )
        apertures = "".join(
            f"%ADD{number}{template}*%\n" for template, number in self.apertures.items()
        )
        return (
            header
            + FORMAT
            + (KICAD_ROUNDRECT if self.macro else "")
            + apertures
            + "\n".join(self.body)
            + "\nM02*\n"
        )


def _copper(layer: str, pads: list[tuple[str, str, str, tuple[float, float], str]]) -> str:
    function = {"F": "Copper,L1,Top", "B": "Copper,L2,Bot"}[layer]
    gerber = Gerber(function)
    for net, ref, pin, at, template in pads:
        gerber.pad(net, ref, pin, at, template)
    return gerber.text()


def front(*pads) -> str:
    return _copper("F", list(pads))


def back(*pads) -> str:
    return _copper("B", list(pads))


def tht(ref: str, pin: str, net: str, at: tuple[float, float] = (10.0, 10.0)) -> tuple:
    return (net, ref, pin, at, ROUNDRECT)


def smd(ref: str, pin: str, net: str, at: tuple[float, float]) -> tuple:
    return (net, ref, pin, at, SMD)


# The regression fixture of the issue: a rectangular SMT land in front of a
# roundrect THT land, moved across both profile thresholds. The THT land's
# bottom edge is at y = 10.85; the SMD land's top edge is at y - 0.25, so the
# edge-to-edge gap is y - 11.1.
THT_LAND = tht("J2", "1", "EARTH")
# 1.5 mm: below the 2.032 mm danger band and the 3.05 mm warning band.
SMD_DANGER = smd("R53", "2", "LED", (10.0, 12.6))
# 2.5 mm: clear of the danger band, still below the warning band.
SMD_WARNING = smd("R53", "2", "LED", (10.0, 13.6))
# 3.5 mm: clear of both.
SMD_CLEAR = smd("R53", "2", "LED", (10.0, 14.6))


def write_archive(path: Path, members: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _measure(members, pairs, default=JLCPCB, **kwargs):
    return measure_pad_pair_gap(members, pairs, default, **kwargs)


def _pair(result, index=0):
    assert result.name == CHECK_NAME
    return result.data["pairs"][index]


def _face_row(result, index=0):
    return _pair(result, index)["measurements"][0]


def _json(result):
    return json.loads(json.dumps(result.to_dict()))["data"]


# --------------------------------------------------------------------------- the request


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("J2.1:R53.2", PadPair(J2_1, R53_2)),
        ("J2.1:R53.2:3.05", PadPair(J2_1, R53_2, 3.05)),
        ("J2.5:R64.2:2.032", PadPair(J2_5, ("R64", "2"), 2.032)),
        # A pin may itself carry a dot: the reference ends at the first one.
        ("J2.1.5:R1.2", PadPair(("J2", "1.5"), ("R1", "2"))),
        (" J2.1 : R53.2 ", PadPair(J2_1, R53_2)),
    ],
)
def test_request_parses_two_lands_and_an_optional_limit(text, expected):
    assert PadPair.parse(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "J2.1",
        "J2.1:R53.2:3.05:extra",
        "J2:R53.2",
        "J2.1:R53",
        ".1:R53.2",
        "J2.:R53.2",
        "J2.1:",
        "J2.1:R53.2:",
        "J2.1:R53.2:0",
        "J2.1:R53.2:-1",
        "J2.1:R53.2:nan",
        "J2.1:R53.2:inf",
        "J2.1:R53.2:three",
    ],
)
def test_a_malformed_request_is_refused_naming_the_spec(text):
    with pytest.raises(ValueError) as refused:
        PadPair.parse(text)
    assert text in str(refused.value)


def test_request_names_the_pair_without_its_limit():
    assert PadPair.parse("J2.1:R53.2:3.05").request == "J2.1:R53.2"


# --------------------------------------------------------------------------- the limit


def test_the_profile_limit_comes_from_the_active_profile():
    limit = profile_limit("jlcpcb")
    assert (limit.mm, limit.source) == (WARNING_MM, "jlcpcb profile tht_smd_warning_mm")
    assert limit.mm == 3.05


@pytest.mark.parametrize("manufacturer", ["generic", "pcbway", "seeed", "oshpark", "jlcpcb-tier1"])
def test_a_profile_without_a_band_falls_back_to_the_calibrated_default(manufacturer):
    limit = profile_limit(manufacturer)
    assert limit.mm == WARNING_MM
    assert CALIBRATED_SOURCE in limit.source
    if manufacturer != "generic":
        assert f"{manufacturer} profile sets no tht_smd_warning_mm" in limit.source


def test_the_two_profile_thresholds_are_the_rule_bands():
    assert (DANGER_MM, WARNING_MM) == (2.032, 3.05)


# --------------------------------------------------------------------------- measuring


def test_the_regression_fixture_measures_the_named_lands_across_both_thresholds():
    """The SMD land moves across the 2.032 / 3.05 mm bands; the two named lands stay the comparison."""
    members = {
        FRONT: front(THT_LAND, SMD_DANGER),
        BACK: back(THT_LAND),
    }
    danger = _measure(members, [PadPair(J2_1, R53_2, DANGER_MM)])
    warning = _measure(members, [PadPair(J2_1, R53_2, WARNING_MM)])

    for result in (danger, warning):
        row = _face_row(result)
        pair = _pair(result)
        assert (pair["a"], pair["b"]) == (
            {"component": "J2", "pad": "1"},
            {"component": "R53", "pad": "2"},
        )
        assert row["distance_mm"] == 1.5
        assert row["status"] == FAIL
        assert pair["status"] == FAIL
    assert _face_row(danger)["margin_mm"] == round(1.5 - DANGER_MM, 6)
    assert _face_row(warning)["margin_mm"] == round(1.5 - WARNING_MM, 6)

    members[FRONT] = front(THT_LAND, SMD_WARNING)
    at_danger = _measure(members, [PadPair(J2_1, R53_2, DANGER_MM)])
    at_warning = _measure(members, [PadPair(J2_1, R53_2, WARNING_MM)])
    assert _face_row(at_danger)["distance_mm"] == 2.5
    # 2.5 mm is clear of the danger band and still inside the warning band.
    assert (_pair(at_danger)["status"], _pair(at_warning)["status"]) == (PASS, FAIL)

    members[FRONT] = front(THT_LAND, SMD_CLEAR)
    clear = _measure(members, [PadPair(J2_1, R53_2, WARNING_MM)])
    assert _face_row(clear)["distance_mm"] == 3.5
    assert (_face_row(clear)["status"], _pair(clear)["status"]) == (PASS, PASS)
    assert clear.status == "OK"
    assert clear.data["coverage"] == {"status": "complete", "reasons": []}


def test_the_distance_is_edge_to_edge_between_the_closest_points():
    result = _measure(
        {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}, [PadPair(J2_1, R53_2)]
    )
    row = _face_row(result)
    (on_a, on_b) = row["closest_points_mm"]
    # The THT land's bottom edge is at y = 10.85; the SMD land's top edge at 14.35.
    assert (on_a[1], on_b[1]) == (10.85, 14.35)
    assert on_a[0] == on_b[0]
    assert 9.5 <= on_a[0] <= 10.5
    assert (
        round(((on_b[0] - on_a[0]) ** 2 + (on_b[1] - on_a[1]) ** 2) ** 0.5, 6) == row["distance_mm"]
    )


def test_a_passing_pair_is_reported_with_limit_margin_and_points():
    result = _measure(
        {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}, [PadPair(J2_1, R53_2)]
    )
    pair = _pair(result)
    row = _face_row(result)
    assert pair["status"] == PASS
    assert pair["reason"] is None
    assert pair["limit_mm"] == 3.05
    assert pair["limit_source"] == "jlcpcb profile tht_smd_warning_mm"
    assert row["margin_mm"] == 0.45
    assert (row["face"], row["layer"], row["member"], row["status"]) == ("F", "F.Cu", FRONT, PASS)
    assert result.status == "OK"
    assert result.message == (
        "Pad pair gaps: all 1 requested pair at or above their limit on the shipped "
        "copper (coverage complete)"
    )


def test_each_measurement_records_the_layer_member_and_sha256_of_the_gerber_it_read():
    members = {FRONT: front(THT_LAND, SMD_DANGER), BACK: back(THT_LAND)}
    result = _measure(members, [PadPair(J2_1, R53_2)])
    assert _face_row(result)["sha256"] == hashlib.sha256(members[FRONT].encode()).hexdigest()
    assert result.data["archive"] is None


def test_a_second_same_net_pin_of_the_connector_is_not_substituted():
    """J2.1 and J2.5 share EARTH; J2.5 is nearer R53.2, so a net-wide nearest point would differ."""
    near = tht("J2", "5", "EARTH", (12.0, 12.6))
    members = {FRONT: front(THT_LAND, near, SMD_DANGER), BACK: back(THT_LAND, near)}
    named = _measure(members, [PadPair(J2_1, R53_2), PadPair(J2_5, R53_2)])
    far_row, near_row = _face_row(named, 0), _face_row(named, 1)
    assert _pair(named, 0)["a"] == {"component": "J2", "pad": "1"}
    assert _pair(named, 1)["a"] == {"component": "J2", "pad": "5"}
    assert far_row["distance_mm"] == 1.5
    # J2.5's left edge (x = 11.15) faces R53.2's right edge (x = 10.5).
    assert near_row["distance_mm"] == 0.65
    assert [p[0] for p in near_row["closest_points_mm"]] == [11.15, 10.5]
    # The named pair answers with J2.1's 1.5 mm, not the nearest EARTH copper.
    assert far_row["closest_points_mm"][0][1] == 10.85


def test_an_explicit_limit_replaces_the_profile_limit_and_says_so():
    members = {FRONT: front(THT_LAND, SMD_WARNING), BACK: back(THT_LAND)}
    result = _measure(members, [PadPair(J2_1, R53_2, 2.0)])
    pair = _pair(result)
    assert (pair["limit_mm"], pair["limit_source"], pair["status"]) == (2.0, EXPLICIT_SOURCE, PASS)
    assert result.data["default_limit_mm"] == 3.05
    assert result.data["default_limit_source"] == "jlcpcb profile tht_smd_warning_mm"


def test_a_limit_equal_to_the_distance_is_at_the_limit():
    """Rect lands 3.0 mm apart: exactly 3.0 is at the limit and passes; 3.000001 fails."""
    members = {FRONT: front(THT_LAND, smd("R53", "2", "LED", (10.0, 14.1))), BACK: back()}
    at = _measure(members, [PadPair(J2_1, R53_2, 3.0)])
    below = _measure(members, [PadPair(J2_1, R53_2, 3.000001)])
    assert _face_row(at)["distance_mm"] == 3.0
    assert (_face_row(at)["margin_mm"], _pair(at)["status"]) == (0.0, PASS)
    assert str(_face_row(at)["margin_mm"]) == "0.0"
    assert (_face_row(below)["margin_mm"], _pair(below)["status"]) == (-1e-06, FAIL)


def test_a_missing_reference_is_unmeasured_naming_the_pair_and_side():
    members = {FRONT: front(THT_LAND, SMD_DANGER), BACK: back(THT_LAND)}
    result = _measure(members, [PadPair(J2_1, R53_2), PadPair(("J9", "1"), R53_2)])
    missing = _pair(result, 1)
    assert missing["status"] == UNMEASURED
    assert missing["reason"] == f"J9.1 {NOT_FOUND}"
    assert missing["measurements"] == []
    assert _pair(result, 0)["status"] == FAIL
    assert result.data["coverage"] == {
        "status": INCOMPLETE,
        "reasons": [f"J9.1:R53.2: J9.1 {NOT_FOUND}"],
    }
    assert result.status == "WARN"
    assert "1 unmeasured" in result.message
    assert result.data["summary"] == {"requested": 2, "pass": 0, "fail": 1, "unmeasured": 1}


def test_a_missing_pin_of_a_present_footprint_is_not_found():
    members = {FRONT: front(THT_LAND, SMD_DANGER), BACK: back(THT_LAND)}
    result = _measure(members, [PadPair(J2_1, ("R53", "1"))])
    pair = _pair(result)
    assert (pair["status"], pair["reason"]) == (UNMEASURED, "R53.1 not_found")
    assert result.data["coverage"]["status"] == INCOMPLETE


def test_a_land_matching_more_than_one_object_is_ambiguous_not_guessed():
    duplicated = front(THT_LAND, SMD_DANGER, smd("R53", "2", "LED", (30.0, 12.6)))
    result = _measure({FRONT: duplicated, BACK: back(THT_LAND)}, [PadPair(J2_1, R53_2)])
    pair = _pair(result)
    assert (pair["status"], pair["reason"]) == (UNMEASURED, "R53.2 ambiguous:2")
    assert pair["measurements"] == [
        {
            "face": "F",
            "layer": "F.Cu",
            "member": FRONT,
            "sha256": _sha(duplicated),
            "status": UNMEASURED,
            "reason": "R53.2 ambiguous:2",
            "distance_mm": None,
            "margin_mm": None,
            "closest_points_mm": None,
        }
    ]
    assert result.data["coverage"]["reasons"] == ["J2.1:R53.2: R53.2 ambiguous:2"]
    assert result.data["summary"]["unmeasured"] == 1
    assert AMBIGUOUS in result.details


def test_both_sides_ambiguous_names_both():
    members = {
        FRONT: front(
            THT_LAND,
            SMD_DANGER,
            tht("J2", "1", "EARTH", (20.0, 10.0)),
            smd("R53", "2", "LED", (30.0, 12.6)),
        ),
        BACK: back(),
    }
    result = _measure(members, [PadPair(J2_1, R53_2)])
    assert _pair(result)["reason"] == "J2.1 ambiguous:2; R53.2 ambiguous:2"


def test_a_pair_on_the_back_face_is_measured_there():
    members = {FRONT: front(), BACK: back(THT_LAND, SMD_CLEAR)}
    result = _measure(members, [PadPair(J2_1, R53_2)])
    row = _face_row(result)
    assert (row["face"], row["layer"], row["member"], row["sha256"]) == (
        "B",
        "B.Cu",
        BACK,
        _sha(members[BACK]),
    )
    assert row["distance_mm"] == 3.5
    assert result.data["coverage"]["status"] == "complete"


def test_a_through_hole_pair_is_measured_on_both_faces():
    # Both lands are 1.7 mm squares here, so each gap is centre distance minus 1.7.
    members = {
        FRONT: front(THT_LAND, tht("R53", "2", "LED", (10.0, 12.6))),
        BACK: back(THT_LAND, tht("R53", "2", "LED", (10.0, 15.0))),
    }
    result = _measure(members, [PadPair(J2_1, R53_2)])
    rows = _pair(result)["measurements"]
    assert [(r["face"], r["distance_mm"], r["status"]) for r in rows] == [
        ("F", 0.9, FAIL),
        ("B", 3.3, PASS),
    ]
    assert _pair(result)["status"] == FAIL


def test_an_ambiguous_face_does_not_hide_the_measured_one():
    members = {
        FRONT: front(THT_LAND, SMD_DANGER),
        BACK: back(THT_LAND, SMD_DANGER, smd("R53", "2", "LED", (30.0, 12.6))),
    }
    result = _measure(members, [PadPair(J2_1, R53_2)])
    pair = _pair(result)
    assert [r["status"] for r in pair["measurements"]] == [FAIL, UNMEASURED]
    assert pair["status"] == FAIL
    assert pair["reason"] == "R53.2 ambiguous:2"
    # The pair is not incomplete on account of a face it failed on, only the unmeasured one.
    assert result.data["coverage"]["reasons"] == ["J2.1:R53.2: R53.2 ambiguous:2"]


def test_a_face_that_plots_only_one_land_is_where_the_pair_does_not_meet():
    """The THT land is on the back too; the SMD land is not, and that is not a finding."""
    result = _measure(
        {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}, [PadPair(J2_1, R53_2)]
    )
    assert [_pair(result)["measurements"][0]["face"]] == ["F"]
    assert result.data["coverage"] == {"status": "complete", "reasons": []}


def test_two_lands_that_never_share_a_face_are_unmeasured():
    members = {FRONT: front(THT_LAND), BACK: back(SMD_CLEAR)}
    result = _measure(members, [PadPair(J2_1, R53_2)])
    assert (_pair(result)["status"], _pair(result)["reason"]) == (
        UNMEASURED,
        "no face plots both lands",
    )


def test_the_plot_origin_shifts_only_the_reported_points():
    members = {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}
    plain = _measure(members, [PadPair(J2_1, R53_2)])
    shifted = _measure(members, [PadPair(J2_1, R53_2)], plot_origin_mm=(100.0, 50.0))
    assert _face_row(shifted)["distance_mm"] == _face_row(plain)["distance_mm"]
    assert _face_row(shifted)["closest_points_mm"] == [
        [p[0] + 100.0, p[1] + 50.0] for p in _face_row(plain)["closest_points_mm"]
    ]
    assert shifted.data["plot_origin_mm"] == [100.0, 50.0]


def test_a_zip_file_is_named_and_hashed_in_the_record(tmp_path: Path):
    members = {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}
    archive = write_archive(tmp_path / "gerbers.zip", members)
    result = _measure(archive, [PadPair(J2_1, R53_2)])
    assert result.data["archive"] == "gerbers.zip"
    assert result.data["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert _face_row(result)["sha256"] == _sha(members[FRONT])


def test_an_open_zip_and_a_loose_directory_read_the_same(tmp_path: Path):
    members = {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}
    archive = write_archive(tmp_path / "gerbers.zip", members)
    with zipfile.ZipFile(archive) as opened:
        from_zip = _measure(opened, [PadPair(J2_1, R53_2)])
    loose = tmp_path / "loose"
    loose.mkdir()
    for name, text in members.items():
        (loose / name).write_text(text)
    from_dir = _measure(loose, [PadPair(J2_1, R53_2)])
    assert _face_row(from_zip)["distance_mm"] == _face_row(from_dir)["distance_mm"] == 3.5


def test_a_missing_layer_keeps_the_measured_face_and_is_incomplete():
    result = _measure({FRONT: front(THT_LAND, SMD_CLEAR)}, [PadPair(J2_1, R53_2)])
    assert _pair(result)["status"] == PASS
    assert _pair(result)["measurements"][0]["face"] == "F"
    assert result.data["coverage"] == {"status": INCOMPLETE, "reasons": ["B.Cu:missing_artwork"]}
    assert result.status == "WARN"
    # Not found on a face that exists is not_found; the missing face is named alongside.
    absent = _measure({FRONT: front(THT_LAND)}, [PadPair(J2_1, R53_2)])
    assert _pair(absent)["reason"] == "R53.2 not_found; B.Cu:missing_artwork"


def test_an_ambiguous_member_is_missing_artwork():
    result = _measure(
        {FRONT: front(THT_LAND, SMD_CLEAR), "other-F_Cu.gtl": front(), BACK: back()},
        [PadPair(J2_1, R53_2)],
    )
    assert _pair(result)["status"] == UNMEASURED
    assert result.data["coverage"]["reasons"][0] == "F.Cu:missing_artwork"


def test_no_archive_is_unmeasured():
    result = _measure(None, [PadPair(J2_1, R53_2)])
    assert _pair(result)["status"] == UNMEASURED
    assert result.data["coverage"]["status"] == INCOMPLETE
    assert "missing_artwork" in " ".join(result.data["coverage"]["reasons"])


def test_an_unreadable_archive_is_unmeasured(tmp_path: Path):
    broken = tmp_path / "gerbers.zip"
    broken.write_bytes(b"not a zip file")
    result = _measure(broken, [PadPair(J2_1, R53_2)])
    pair = _pair(result)
    assert pair["status"] == UNMEASURED
    # Nothing was read, so no land is reported as not found.
    assert pair["reason"] == "F.Cu:missing_artwork; B.Cu:missing_artwork"
    assert result.data["coverage"]["reasons"][0].startswith("Gerber archive unreadable")
    assert result.data["archive"] == "gerbers.zip"


def test_a_non_finite_plot_origin_is_refused():
    with pytest.raises(ValueError, match="plot_origin_mm must be finite"):
        _measure(
            {FRONT: front(THT_LAND, SMD_CLEAR)},
            [PadPair(J2_1, R53_2)],
            plot_origin_mm=(float("nan"), 0),
        )


def test_unmeasured_result_records_why_for_every_pair():
    pairs = [PadPair(J2_1, R53_2), PadPair(J2_5, ("R64", "2"), 2.0)]
    result = unmeasured_pad_pair_gap(
        ["archive_missing"], pairs, JLCPCB, archive_name="gerbers/gerbers.zip", archive_sha256="abc"
    )
    assert result.status == "WARN"
    assert [p["status"] for p in result.data["pairs"]] == [UNMEASURED, UNMEASURED]
    assert all(p["reason"] == "archive_missing" for p in result.data["pairs"])
    assert result.data["pairs"][1]["limit_source"] == EXPLICIT_SOURCE
    assert result.data["coverage"] == {"status": INCOMPLETE, "reasons": ["archive_missing"]}
    assert result.data["summary"]["unmeasured"] == 2
    assert (result.data["archive"], result.data["archive_sha256"]) == ("gerbers/gerbers.zip", "abc")
    assert "archive_missing" in result.message


def test_the_record_is_json_round_trippable_and_ordered_as_requested():
    members = {FRONT: front(THT_LAND, SMD_DANGER), BACK: back(THT_LAND)}
    pairs = [PadPair(("R64", "2"), J2_5), PadPair(J2_1, R53_2)]
    data = _json(_measure(members, pairs))
    assert [p["request"] for p in data["pairs"]] == ["R64.2:J2.5", "J2.1:R53.2"]
    assert data["schema_version"] == 1
    assert data["summary"] == {"requested": 2, "pass": 0, "fail": 1, "unmeasured": 1}
    assert data["coordinate_frame"] == "sheet-absolute, y down, mm"
    assert json.dumps(data)


def test_the_details_name_each_pair_and_its_land():
    members = {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}
    result = _measure(members, [PadPair(J2_1, R53_2), PadPair(("J9", "1"), R53_2)])
    assert (
        "J2.1:R53.2 at the 3.05 mm limit (jlcpcb profile tht_smd_warning_mm): F F.Cu 3.50000 mm, "
        "margin +0.45000 mm (pass)" in result.details
    )
    assert "J9.1:R53.2 at the 3.05 mm limit" in result.details
    assert "unmeasured (J9.1 not_found)" in result.details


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
  (net 1 "EARTH")
  (gr_rect (start 100 100) (end 140 120) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
)
"""


def _package(
    tmp_path: Path,
    members: dict[str, str] | None,
    *,
    config=None,
    manufacturer: str = "generic",
    aux_origin=None,
    sub: str = "",
):
    """Drive ``ManufacturingPackage.export`` with the Gerber stage replaced by ``members``."""
    from kicad_tools.export.assembly import AssemblyPackageResult
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    proj = tmp_path / sub / "project"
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
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer=manufacturer, config=config)
    if members is None:
        pkg._generate_assembly = lambda out_dir, result: True
    else:
        staged = write_archive(tmp_path / sub / "staged.zip", members)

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


def _gaps(result):
    return [pr for pr in result.preflight_results if pr.name == CHECK_NAME]


def _config(pairs, **overrides):
    from kicad_tools.export.manufacturing import ManufacturingConfig
    from kicad_tools.export.preflight import PreflightConfig

    options = {
        "include_report": False,
        "include_project_zip": False,
        "latest_report_only": False,
        "emit_drc_constraints": False,
        "bom_source": "pcb",
        "preflight": PreflightConfig(skip_all=True),
        "pad_pairs": tuple(pairs),
    }
    options.update(overrides)
    return ManufacturingConfig(**options)


MEMBERS = {FRONT: front(THT_LAND, SMD_CLEAR), BACK: back(THT_LAND)}


def test_package_report_carries_the_pairs(tmp_path: Path):
    result = _package(tmp_path, MEMBERS, config=_config([PadPair(J2_1, R53_2)]))

    (entry,) = _gaps(result)
    assert entry.status == "OK"
    shipped_zip = tmp_path / "out" / "gerbers" / "gerbers.zip"
    assert entry.data["archive"] == "gerbers/gerbers.zip"
    assert entry.data["archive_sha256"] == hashlib.sha256(shipped_zip.read_bytes()).hexdigest()

    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    shipped = next(p for p in manifest["preflight"] if p["name"] == CHECK_NAME)
    assert shipped == entry.to_dict()
    # A spacing band never turns into an export error.
    assert result.errors == []


def test_package_reads_the_limit_from_the_active_profile(tmp_path: Path):
    members = {FRONT: front(THT_LAND, SMD_WARNING), BACK: back(THT_LAND)}
    jlcpcb = _package(
        tmp_path, members, config=_config([PadPair(J2_1, R53_2)]), manufacturer="jlcpcb", sub="a"
    )
    (entry,) = _gaps(jlcpcb)
    assert entry.data["default_limit_source"] == "jlcpcb profile tht_smd_warning_mm"
    assert _pair(entry)["status"] == FAIL

    generic = _package(
        tmp_path, members, config=_config([PadPair(J2_1, R53_2)]), manufacturer="generic", sub="b"
    )
    (entry,) = _gaps(generic)
    assert entry.data["default_limit_mm"] == 3.05
    assert "no manufacturer profile for 'generic'" in entry.data["default_limit_source"]


def test_package_report_uses_the_aux_origin_of_the_board(tmp_path: Path):
    result = _package(
        tmp_path, MEMBERS, config=_config([PadPair(J2_1, R53_2)]), aux_origin=(100.0, 50.0)
    )
    (entry,) = _gaps(result)
    assert entry.data["plot_origin_mm"] == [100.0, 50.0]
    points = _face_row(entry)["closest_points_mm"]
    # Only the y of each closest point is fixed: the lands' flat edges overlap in x.
    assert [p[1] for p in points] == [60.85, 64.35]
    assert points[0][0] == points[1][0] and 110.0 <= points[0][0] <= 110.5


def test_package_without_the_opt_in_is_unchanged(tmp_path: Path, monkeypatch):
    """The no-request control: no pairs, no result, and the measurement is never invoked."""
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

    assert ManufacturingConfig().pad_pairs == ()
    called = []
    monkeypatch.setattr(
        ManufacturingPackage,
        "_measure_pad_pair_gap",
        lambda self, result: called.append(result),
    )
    result = _package(tmp_path, MEMBERS, config=_config([]))
    assert called == []
    assert _gaps(result) == []
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert all(p["name"] != CHECK_NAME for p in manifest.get("preflight", []))


def test_package_without_gerbers_is_not_measured(tmp_path: Path):
    result = _package(tmp_path, None, config=_config([PadPair(J2_1, R53_2)]))
    (entry,) = _gaps(result)
    assert entry.status == "WARN"
    assert _pair(entry)["reason"] == "archive_missing"
    assert "archive_missing" in entry.message
    assert entry.data["coverage"] == {"status": INCOMPLETE, "reasons": ["archive_missing"]}


def test_package_never_fails_on_a_measurement_error(tmp_path: Path, monkeypatch):
    import kicad_tools.export.pad_pair_gap as gaps

    def boom(*args, **kwargs):
        raise RuntimeError("probe")

    monkeypatch.setattr(gaps, "measure_pad_pair_gap", boom)
    result = _package(tmp_path, MEMBERS, config=_config([PadPair(J2_1, R53_2)]))
    assert result.success
    (entry,) = _gaps(result)
    assert entry.status == "WARN"
    assert "measurement_failed:RuntimeError" in _pair(entry)["reason"]
    assert entry.data["coverage"]["status"] == INCOMPLETE


def test_package_records_a_limit_it_could_not_resolve(tmp_path: Path, monkeypatch):
    import kicad_tools.export.pad_pair_gap as gaps

    def boom(*args, **kwargs):
        raise RuntimeError("probe")

    monkeypatch.setattr(gaps, "profile_limit", boom)
    result = _package(tmp_path, MEMBERS, config=_config([PadPair(J2_1, R53_2)]))
    (entry,) = _gaps(result)
    assert entry.data["default_limit_mm"] == WARNING_MM
    assert (
        entry.data["default_limit_source"]
        == f"limit not resolved (RuntimeError); {CALIBRATED_SOURCE}"
    )


# --------------------------------------------------------------------------- the flag


def test_the_flag_parses_pairs_and_keeps_the_order():
    from kicad_tools.cli.export_cmd import build_parser

    ns = build_parser().parse_args(
        ["x.kicad_pcb", "--pad-pair", "J2.1:R53.2", "--pad-pair", "J2.5:R64.2:2.032"]
    )
    assert ns.pad_pair == [PadPair(J2_1, R53_2), PadPair(J2_5, ("R64", "2"), 2.032)]
    assert build_parser().parse_args(["x.kicad_pcb"]).pad_pair is None


@pytest.mark.parametrize(
    "spec",
    ["J2.1", "J2.1:R53.2:0", "J2.1:R53.2:nan", "J2.1:R53.2:inf", "J2:R53.2", "J2.1:R53.2:x"],
)
def test_a_malformed_flag_is_a_usage_error_before_any_output(tmp_path: Path, spec):
    from kicad_tools.cli.export_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exited:
        main([str(pcb), "--pad-pair", spec, "-o", str(out)])
    assert exited.value.code == 2
    assert not out.exists()


def test_the_flag_reaches_the_config():
    from kicad_tools.cli.export_cmd import build_manufacturing_config

    pairs = (PadPair(J2_1, R53_2), PadPair(J2_5, ("R64", "2"), 2.0))
    config = build_manufacturing_config(output_dir=Path("out"), pad_pairs=pairs)
    assert config.pad_pairs == pairs
    assert build_manufacturing_config(output_dir=Path("out")).pad_pairs == ()


def test_the_unified_cli_forwards_the_pair_text(tmp_path: Path, monkeypatch):
    from kicad_tools.cli import main as cli_main
    from kicad_tools.cli.export_cmd import build_parser

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    captured = {}

    def spy_main(argv=None):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)
    assert cli_main(["export", str(pcb), "--pad-pair", "J2.1:R53.2:3.05"]) == 0
    ns = build_parser().parse_args(captured["argv"])
    assert ns.pad_pair == [PadPair(J2_1, R53_2, 3.05)]
