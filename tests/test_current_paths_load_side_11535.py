"""Only the series copper between a load and shared rails carries its contribution."""

import json

import pytest

from kicad_tools.cli.check_cmd import main as check
from tests.test_cli_current_paths_tap_10799 import _run_audit, _write_sidecar


def _fixture(
    tmp_path,
    width,
    *,
    joint=(49.32, 53.8),
    bypass=False,
    reverse=False,
    arc=False,
    lead_in=False,
    test_point_x=None,
    joint_test_point=False,
    severed=False,
):
    # The reported (48.16, 53.3) transition puts the 1 mm feed cap on D1.
    # Moving only that transition leaves 0.820 mm between the feed and D1.
    d1, j1, q1 = (47, 52.8), (52.8, 55.3), (47.6, 60.2)
    tracks = [
        (j1, q1, 3.45, "F.Cu"),
        (j1, q1, 3.45, "B.Cu"),
    ]
    if not severed:
        tracks.append((d1, joint, width, "F.Cu"))
    tracks.append((joint, j1, 1, "F.Cu"))
    if test_point_x is not None:
        tracks.append(((test_point_x, 52.8), (43, 52.8), 0.3, "F.Cu"))
    if joint_test_point:
        tracks.append((joint, (joint[0], joint[1] - 2.5), 0.3, "F.Cu"))
    if bypass:
        points = [d1, (46.6, 51.6), (48.2, 51.6), joint]
        tracks.extend((a, b, 0.4, "F.Cu") for a, b in zip(points, points[1:], strict=False))
    if lead_in:
        load = (41.2, 50.3)
        tracks.append((load, d1, 0.3, "F.Cu"))
        d1 = load
    copper = [
        f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {w}) (layer "{layer}") (net 1))'
        for a, b, w, layer in tracks
    ]
    if arc:
        copper.append(
            '(arc (start 47 52.8) (mid 48 50) (end 52.8 55.3) (width 0.4) (layer "F.Cu") (net 1))'
        )
    pads = [
        (
            "J1",
            j1,
            'thru_hole roundrect (size 3.8 4.5) (drill 2.15) (roundrect_rratio 0.13) (layers "*.Cu")',
        ),
        (
            "Q1",
            (47.6, 60.7),
            'thru_hole roundrect (size 3 3) (drill 2.15) (roundrect_rratio 0.13) (layers "*.Cu")',
        ),
        ("D1", d1, 'smd rect (size 2 2) (layers "F.Cu")'),
    ]
    if test_point_x is not None:
        pads.append(("TP1", (43, 52.8), 'smd rect (size 1 1) (layers "F.Cu")'))
    if joint_test_point:
        pads.append(("TP2", (joint[0], joint[1] - 2.5), 'smd rect (size 1 1) (layers "F.Cu")'))
    for ref, pos, pad in pads:
        copper.append(
            f'(footprint "fixture:{ref}" (layer "F.Cu") (at {pos[0]} {pos[1]}) '
            f'(property "Reference" "{ref}") (pad "1" {pad} (at 0 0) (net 1 "VBANK")))'
        )
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "test") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 1 "VBANK")\n'
        + "\n".join(reversed(copper) if reverse else copper)
        + ")"
    )
    sidecar = _write_sidecar(
        tmp_path / "current_paths.json",
        *(
            {
                "name": name,
                "net": "VBANK",
                "source": {"ref": ref if reverse else "J1", "pad": "1"},
                "sink": {"ref": "J1" if reverse else ref, "pad": "1"},
                "continuous_a": amps,
            }
            for name, ref, amps in [("charge", "D1", 1.32), ("power", "Q1", 13.42)]
        ),
    )
    return pcb, sidecar


def _manufacturing_report(pcb):
    output = pcb.parent / "report.json"
    check([str(pcb), "--mfr", "jlcpcb", "--copper", "2", "--drc-only", "--output", str(output)])
    return json.loads(output.read_text())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("width,expected", [(0.1, "nominal_shortfall"), (1.0, "pass")])
@pytest.mark.parametrize(
    "test_point_x,joint_test_point",
    [
        pytest.param(None, False, id="bare-load"),
        pytest.param(46.1, False, id="pad-stub"),
        pytest.param(46.9, False, id="pad-and-track-stub"),
        pytest.param(46.9, True, id="stubs-at-both-track-ends"),
    ],
)
def test_only_load_side_width_is_screened(
    tmp_path, reverse, width, expected, test_point_x, joint_test_point
):
    pcb, sidecar = _fixture(
        tmp_path,
        width,
        reverse=reverse,
        test_point_x=test_point_x,
        joint_test_point=joint_test_point,
    )
    audited = {r["name"]: r for r in _run_audit(pcb, sidecar)["resolutions"]}
    assert audited["charge"]["status"] == "ambiguous"
    assert audited["charge"]["witness"]["kind"] == "rail_contact"
    assert audited["charge"]["witness"]["endpoint"] == "J1.1"
    assert audited["power"]["status"] == "resolved"

    report = _manufacturing_report(pcb)
    screens = {r["path"]: r for r in report["path_ampacity_screenings"]}
    charge = screens["charge"]
    assert charge["status"] == "ambiguous"
    assert charge["evidence_scope"] == "declared_path_contribution"
    assert charge["thermal_current_a"] == 1.32
    (row,) = charge["elements"]
    assert row["status"] == expected
    assert row["artwork_width_mm"] == width
    assert row["derated_width_mm"] == pytest.approx(0.8 * width)
    assert row["required_width_mm"] == pytest.approx(0.22026446)
    assert screens["power"]["thermal_current_a"] == 13.42
    assert screens["power"]["status"] == "pass"
    messages = [v["message"] for v in report["violations"] if v["rule_id"] == "path_ampacity"]
    assert any("current split is indeterminate" in msg for msg in messages)
    assert any("load-side trace" in msg and "too narrow" in msg for msg in messages) == (
        width == 0.1
    )


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"joint": (48.16, 53.3)}, id="feed-already-overlaps-load"),
        pytest.param({"bypass": True}, id="explicit-copper-bypass"),
        pytest.param({"arc": True}, id="unknown-same-net-copper"),
    ],
)
@pytest.mark.parametrize("test_point_x", [None, 46.9], ids=["bare-load", "with-dead-end"])
def test_withhold_width_if_current_can_bypass_load_side_track(tmp_path, options, test_point_x):
    pcb, _ = _fixture(tmp_path, 0.1, test_point_x=test_point_x, **options)
    report = _manufacturing_report(pcb)
    assert all(r["path"] != "charge" for r in report.get("path_ampacity_screenings", []))
    assert all("load-side trace" not in v["message"] for v in report["violations"])


def test_severing_the_series_trace_keeps_the_test_point_disconnected_from_the_terminal(tmp_path):
    pcb, sidecar = _fixture(tmp_path, 0.1, test_point_x=46.9, joint_test_point=True, severed=True)
    charge = next(r for r in _run_audit(pcb, sidecar)["resolutions"] if r["name"] == "charge")
    assert charge["status"] == "unresolved"
    report = _manufacturing_report(pcb)
    assert all(r["path"] != "charge" for r in report.get("path_ampacity_screenings", []))


def test_screen_consecutive_mandatory_tracks_up_to_shared_feed(tmp_path):
    pcb, _ = _fixture(tmp_path, 0.1, lead_in=True)
    report = _manufacturing_report(pcb)
    charge = next(r for r in report["path_ampacity_screenings"] if r["path"] == "charge")
    assert charge["status"] == "ambiguous"
    assert [(e["artwork_width_mm"], e["status"]) for e in charge["elements"]] == [
        (0.3, "pass"),
        (0.1, "nominal_shortfall"),
    ]
