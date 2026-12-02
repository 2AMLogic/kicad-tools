"""End-to-end catalog frame checks against independently specified X2 flashes."""

import json
import zipfile
from pathlib import Path

import pytest

from kicad_tools.cli import main


def copper(side, flashes):
    return (
        f"%TF.FileFunction,Copper,{side}*%\n%FSLAX46Y46*%\n%MOMM*%\n"
        "%LPD*%\n%ADD10C,0.3*%\nD10*\n"
        + "".join(
            f"%TO.P,{pad}*%\nX{x * 1000000}Y{y * 1000000}D03*\n%TD*%\n" for pad, x, y in flashes
        )
        + "M02*\n"
    )


@pytest.fixture
def package(tmp_path):
    def write(name, contents):
        path = tmp_path / name
        path.write_text(contents)
        return str(path)

    frame = {
        "C100": {
            "source": "fixture catalog drawing rev A",
            "terminals": {
                "gate": {"pad": "1", "xy_mm": [2, 1]},
                "tab": {"pad": "2", "xy_mm": [-1, 0]},
            },
        },
        "C200": {
            "source": "fixture diode drawing rev B",
            "terminals": {
                "K": {"pad": "2", "xy_mm": [-1, 0]},
                "A": {"pad": "1", "xy_mm": [1, 0]},
            },
            "board_pads": {"D1": {"K": "1", "A": "2"}},
        },
    }
    args = [
        "cpl-fit",
        write(
            "cpl.csv",
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "Q1,10mm,20mm,90,Top\nQ2,30,40,90,Bottom\nD1,6,4,0,Top\nR1,0,0,0,Top\n",
        ),
        "--bom",
        write("bom.csv", 'Designator,LCSC Part #\n"Q1,Q2",C100\nD1,C200\nR1,C300\n'),
        "--frames",
        write("frames.json", json.dumps(frame)),
        "--front",
        write(
            "F.gbr",
            copper(
                "L1,Top",
                [
                    ("Q1,1,gate", 8, 19),
                    ("Q1,2,tab", 11, 20),
                    ("D1,1,K", 5, 4),
                    ("D1,2,A", 7, 4),
                ],
            ),
        ),
        "--back",
        write("B.gbr", copper("L4,Bot", [("Q2,1,gate", 29, 38), ("Q2,2,tab", 30, 41)])),
    ]
    return args


def test_explicit_json_matches_default(package, capsys):
    assert main(package) == 0
    default_report = json.loads(capsys.readouterr().out)

    assert main([*package, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == default_report


def test_top_bottom_and_numbering(package, capsys):
    assert main(package) == 0
    report = json.loads(capsys.readouterr().out)
    top, bottom, diode, missing = report["placements"]
    assert (top["reference"], top["part"], top["source"]) == (
        "Q1",
        "C100",
        "fixture catalog drawing rev A",
    )
    assert top["position_mm"] == [10, 20]
    assert top["angle_deg"] == 90
    assert top["terminals"][0]["predicted_mm"] == pytest.approx([9, 22])
    assert top["terminals"][0]["flash_mm"] == [8, 19]
    assert top["max_residual_mm"] == pytest.approx(10**0.5)
    assert top["candidate"]["correction_deg"] == 90
    assert bottom["terminals"][0]["predicted_mm"] == pytest.approx([31, 42])
    assert bottom["max_residual_mm"] == pytest.approx(20**0.5)
    assert bottom["candidate"]["correction_deg"] == 180
    assert bottom["candidate"]["max_residual_mm"] == pytest.approx(0)
    assert diode["status"] == "exported_fit"
    assert diode["candidate"] is None
    assert (
        diode["terminals"][0]["name"],
        diode["terminals"][0]["catalog_pad"],
        diode["terminals"][0]["board_pad"],
    ) == ("K", "2", "1")
    assert missing["status"] == "missing_frame"


def test_uncertain_evidence(package, tmp_path, capsys):
    frames = json.loads((tmp_path / "frames.json").read_text())
    del frames["C200"]["board_pads"]
    (tmp_path / "frames.json").write_text(json.dumps(frames))
    (tmp_path / "F.gbr").write_text(
        copper(
            "L1,Top",
            [
                ("Q1,1,gate", 8, 19),
                ("D1,1,K", 5, 4),
                ("D1,2,A", 7, 4),
            ],
        )
    )
    assert main(package[:-2]) == 0
    top, bottom, diode, _ = json.loads(capsys.readouterr().out)["placements"]
    assert top["status"] == "missing_artwork_identity"
    assert top["terminals"][0]["residual_mm"] == pytest.approx(10**0.5)
    assert bottom["status"] == "missing_artwork"
    assert diode["status"] == "ambiguous_mapping"
    assert all(row["candidate"] is None for row in [top, bottom, diode])


def test_multiple_angles_inside_tolerance(package, capsys):
    assert main([*package, "--tolerance-mm", "10"]) == 0
    row = json.loads(capsys.readouterr().out)["placements"][0]
    assert row["status"] == "ambiguous_fit"
    assert row["candidate"] is None


def test_wrong_copper_side(package, capsys):
    package[package.index("--front") + 1] = package[-1]
    assert main(package) == 2
    assert "front" in capsys.readouterr().err.lower()


def test_delivered_simple_led(tmp_path, capsys):
    package = Path(__file__).resolve().parents[1] / "boards/00-simple-led/output/manufacturing"
    with zipfile.ZipFile(package / "gerbers/gerbers.zip") as archive:
        copper = archive.read("simple_led_routed-F_Cu.gtl")
    (tmp_path / "front.gbr").write_bytes(copper)
    # EasyEDA component C87271, package a654709f54ef4253acfad52cf3ac83e3:
    # the two centers are ±5 editor units (0.254 mm each) from its placement origin.
    # https://easyeda.com/api/products/C87271/components?version=6.4.19.5
    frame = {
        "C87271": {
            "source": "JLCEDA/EasyEDA Official Library C87271, package a654709f54ef4253acfad52cf3ac83e3",
            "terminals": {
                "cathode": {"pad": "1", "xy_mm": [-1.27, 0]},
                "anode": {"pad": "2", "xy_mm": [1.27, 0]},
            },
            "board_pads": {"D1": {"cathode": "1", "anode": "2"}},
        }
    }
    frames = tmp_path / "frames.json"
    frames.write_text(json.dumps(frame))
    assert (
        main(
            [
                "cpl-fit",
                str(package / "cpl_jlcpcb.csv"),
                "--bom",
                str(package / "bom_jlcpcb.csv"),
                "--frames",
                str(frames),
                "--front",
                str(tmp_path / "front.gbr"),
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)["placements"]
    diode = next(row for row in rows if row["reference"] == "D1")
    assert diode["part"] == "C87271"
    assert diode["status"] == "exported_fit"
    assert diode["max_residual_mm"] == pytest.approx(0, abs=1e-9)


def test_one_terminal_cannot_establish_an_angle(package, tmp_path, capsys):
    frames = json.loads((tmp_path / "frames.json").read_text())
    del frames["C100"]["terminals"]["tab"]
    (tmp_path / "frames.json").write_text(json.dumps(frames))
    assert main(package) == 0
    top = json.loads(capsys.readouterr().out)["placements"][0]
    assert top["max_residual_mm"] == pytest.approx(10**0.5)
    assert top["status"] == "insufficient_distinct_pads"
    assert top["candidate"] is None


def test_untagged_artwork_keeps_the_placement(package, tmp_path, capsys):
    front = tmp_path / "F.gbr"
    front.write_text("%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.3*%\nD10*\nX0Y0D03*\nM02*\n")
    assert main(package) == 0
    top = json.loads(capsys.readouterr().out)["placements"][0]
    assert top["status"] == "missing_artwork_identity"
    assert top["candidate"] is None


def test_conflicting_manufacturer_pinout_requires_mapping_even_if_labels_agree(
    package, tmp_path, capsys
):
    frames_path = tmp_path / "frames.json"
    frames = json.loads(frames_path.read_text())
    frames["C47787"] = frames.pop("C100")
    frames_path.write_text(json.dumps(frames))
    bom_path = tmp_path / "bom.csv"
    bom_path.write_text(bom_path.read_text().replace("C100", "C47787"))
    assert main(package) == 0
    top = json.loads(capsys.readouterr().out)["placements"][0]
    assert top["status"] == "ambiguous_mapping"
    assert top["candidate"] is None


@pytest.mark.parametrize(
    ("filename", "row"),
    [
        ("cpl.csv", "Q1,0,0,0,Top\n"),
        ("bom.csv", "Q1,C999\n"),
        ("cpl.csv", "Q3,nan,1,0,Top\n"),
    ],
)
def test_conflicting_or_invalid_deliverables(package, tmp_path, capsys, filename, row):
    with (tmp_path / filename).open("a") as stream:
        stream.write(row)
    assert main(package) == 2
    assert filename in capsys.readouterr().err
