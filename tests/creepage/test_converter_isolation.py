"""Public CLI checks for converter working-voltage evidence (issue #11539)."""

import json

import pytest

from kicad_tools.cli import main


@pytest.fixture
def project(tmp_path):
    pins = {"1": "V12", "2": "GND", "5": "/BUS", "7": "OUT"}
    nets = "\n".join(f'(net {pin} "{net}")' for pin, net in pins.items())
    pads = "\n".join(
        f'(pad "{pin}" smd rect (at {pin} 0) (size 1 1) (layers "F.Cu") (net {pin} "{net}"))'
        for pin, net in pins.items()
    )
    board = tmp_path / "controller.kicad_pcb"
    board.write_text(f"""(kicad_pcb (version 20240108) (generator "test") {nets}
        (footprint "Module" (layer "F.Cu") (at 10 10) (property "Reference" "PS2")
          (property "Value" "Generic") (property "Mfr_PN" "IHA0112S12") {pads}))""")
    for name, voltages in {
        "positive": {"V12": 12, "GND": 0, "BUS": 120, "OUT": 132},
        "negative": {"V12": 12, "GND": 0, "BUS": -187, "OUT": -175},
    }.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(voltages))
    converter = {"reference": "PS2", "primary_pins": ["1", "2"], "secondary_pins": ["5", "7"]}
    part = {
        "working_ratings": [
            {
                "value": 250,
                "basis": "ac_rms",
                "unit": "VAC",
                "insulation_class": "functional",
                "source": "IHA01 data sheet, p. 3",
            },
            {
                "value": 400,
                "basis": "dc",
                "unit": "VDC",
                "insulation_class": "functional",
                "source": "IHA01 data sheet, p. 3",
            },
        ],
        "withstand_tests": [
            {
                "value": 6000,
                "unit": "VDC",
                "duration_s": 60,
                "insulation_class": "functional",
                "source": "IHA01 data sheet, p. 3",
            }
        ],
    }
    return board, {
        "scenarios": {"positive": "positive.json", "negative": "negative.json"},
        "converters": [converter],
        "parts": {"IHA0112S12": part},
    }


def report(project, capsys):
    board, spec = project
    path = board.with_suffix(".json")
    path.write_text(json.dumps(spec))
    rc = main(["converter-isolation", str(board), str(path), "--format", "json"])
    (row,) = json.loads(capsys.readouterr().out)["converters"]
    assert rc == (0 if row["status"] == "within_rating" else 1)
    return row


def test_peak_only_and_witness(project, capsys):
    row = report(project, capsys)
    assert row["status"] == "unqualified"
    assert row["working_stress"] is None
    assert row["ordered_mpn"] == "IHA0112S12"
    pos, neg = [s["instantaneous_peak"] for s in row["scenarios"]]
    assert (pos["primary"]["pin"], pos["secondary"]["pin"], pos["abs_dv"]) == ("2", "7", 132)
    assert neg == {
        "scenario": "negative",
        "primary": {"pin": "1", "net": "V12", "volts": 12},
        "secondary": {"pin": "5", "net": "/BUS", "volts": -187},
        "abs_dv": 199,
    }
    assert row["instantaneous_peak"] == neg
    assert row["working_ratings"][1]["insulation_class"] == "functional"
    assert row["withstand_tests"][0]["duration_s"] == 60


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({}, "within_rating"),
        ({"value": 400}, "within_rating"),
        ({"value": 401}, "exceeds_rating"),
        ({"unit": "VAC"}, "unqualified"),
        ({"insulation_class": "reinforced"}, "unqualified"),
        ({"basis": "repetitive_peak"}, "unqualified"),
        ({"source": ""}, "unqualified"),
        ({"basis": "ac_rms", "unit": "VAC", "value": 251}, "exceeds_rating"),
    ],
)
def test_working_declaration(project, capsys, change, status):
    stress = {
        "basis": "dc",
        "unit": "VDC",
        "value": 300,
        "insulation_class": "functional",
        "source": "circuit operating specification",
    } | change
    project[1]["converters"][0]["working_stress"] = stress
    row = report(project, capsys)
    assert row["status"] == status
    assert row["working_stress"] == stress


def test_withstand_only_return_supply(project, capsys):
    board, spec = project
    board.write_text(board.read_text().replace("IHA0112S12", "F1212S-1WR3"))
    proof = {"value": 3000, "unit": "VDC", "duration_s": 60, "source": "F_S-1WR3, p. 3"}
    spec["parts"]["F1212S-1WR3"] = {"withstand_tests": [proof]}
    for path in spec["scenarios"].values():
        (board.parent / path).write_text(json.dumps({"V12": 12, "GND": 0, "BUS": 15, "OUT": 27}))
    row = report(project, capsys)
    assert row["status"] == "unqualified" and row["instantaneous_peak"]["abs_dv"] == 27
    spec["converters"][0]["working_stress"] = dict(
        spec["parts"]["IHA0112S12"]["working_ratings"][1], value=25
    )
    row = report(project, capsys)
    assert row["status"] == "unqualified" and row["ordered_mpn"] == "F1212S-1WR3"
    assert row["working_ratings"] == [] and row["withstand_tests"] == [proof]


@pytest.mark.parametrize("bus", [None, {"min": -187, "max": 120}])
def test_missing_or_noninstantaneous_terminal(project, capsys, bus):
    board, spec = project
    spec["converters"][0]["working_stress"] = spec["parts"]["IHA0112S12"]["working_ratings"][1]
    potentials = {"V12": 12, "GND": 0, "OUT": -175}
    if bus is not None:
        potentials["BUS"] = bus
    (board.parent / "negative.json").write_text(json.dumps(potentials))
    row = report(project, capsys)
    assert row["status"] == "unqualified"
    (gap,) = row["scenarios"][1]["unresolved_terminals"]
    assert (gap["side"], gap["pin"], gap["net"]) == ("secondary", "5", "/BUS")
    assert gap["reason"]
    assert row["instantaneous_peak"]["abs_dv"] == 187


def test_repetitive_peak_requires_matching_conditions(project, capsys):
    _, spec = project
    rating = {
        "value": 500,
        "basis": "repetitive_peak",
        "unit": "Vpk",
        "insulation_class": "basic",
        "source": "example part data",
        "conditions": "bipolar square wave, 20 kHz, 50% duty",
    }
    spec["parts"]["IHA0112S12"]["working_ratings"] = [rating]
    spec["converters"][0]["working_stress"] = dict(
        rating, value=450, source="operating specification"
    )
    assert report(project, capsys)["status"] == "within_rating"
    spec["converters"][0]["working_stress"]["conditions"] = "bipolar square wave, 50 kHz, 50% duty"
    row = report(project, capsys)
    assert row["status"] == "unqualified"
    assert row["rating_comparisons"][0]["reason"] == "mismatched conditions"


def test_no_value_fallback_for_ordered_part(project, capsys):
    board, spec = project
    board.write_text(
        board.read_text()
        .replace('property "Mfr_PN"', 'property "Description"')
        .replace('"Generic"', '"IHA0112S12"')
    )
    spec["converters"][0]["working_stress"] = spec["parts"]["IHA0112S12"]["working_ratings"][1]
    row = report(project, capsys)
    assert row["ordered_mpn"] is None and row["status"] == "unqualified"
    assert row["instantaneous_peak"]["abs_dv"] == 199 and not row["working_ratings"]
