"""Exercise the #8900 staging patch on the published and BTN2/VBUS routing plans."""

import hashlib
import json
import runpy
import subprocess
import tarfile
from collections import Counter
from pathlib import Path

import pytest

from kicad_tools.sexp import parse_string

FIXTURES = Path(__file__).parent / "fixtures"
BOARD = FIXTURES.parents[1] / "boards/03-usb-joystick"
PATCH = BOARD / "engineering/u1-vcc-neck-11071.patch"
VIA_ID = "582b4e6e-65a3-58a9-95af-cb0251c52966"


@pytest.fixture(scope="module")
def captured_plan(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("board03-capture")
    pcb = scratch / "usb_joystick_routed.kicad_pcb"
    with tarfile.open(FIXTURES / "board03_plane_split_11100.tar.xz") as archive:
        with archive.extractfile(pcb.name) as source:
            pcb.write_bytes(source.read())
    plan = scratch / "routing-plan.json"
    runpy.run_path(str(BOARD / "routing_plan.py"))["save_plan"](pcb, plan)
    return plan.read_bytes()


def _point(node, field):
    point = node.find_child(field)
    return point.get_float(0), point.get_float(1)


@pytest.mark.parametrize(
    ("btn2_vbus", "source_digest"),
    [
        (False, "c8ac36eda759f812f70fd3c54322bb51d86a707cf1f39497a1c9d2735dc943e3"),
        (True, "847a24dade9ef6afd1883a19f59c6c8feeee60a0bb1a80010d0e8eff120f4b95"),
    ],
    ids=["published", "btn2-vbus"],
)
def test_vcc_neck_changes_only_the_reviewed_copper(
    tmp_path, captured_plan, btn2_vbus, source_digest
):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    plan = tmp_path / "routing-plan.json"
    plan.write_bytes(captured_plan)
    if btn2_vbus:
        subprocess.run(
            ["git", "apply", FIXTURES / "board03_btn2_vbus_8900.patch"], cwd=tmp_path, check=True
        )
    before = json.loads(plan.read_bytes())
    # Native KiCad can reorder copper. Compare all fields and every copper record
    # to the corresponding published producer input, independent of record order.
    canonical = {**before, "copper": sorted(before["copper"])}
    assert (
        hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest() == source_digest
    )

    subprocess.run(["git", "apply", PATCH], cwd=tmp_path, check=True)
    after = json.loads(plan.read_bytes())
    old = Counter(before.pop("copper"))
    new = Counter(after.pop("copper"))
    assert before == after
    removed = [parse_string(row) for row in (old - new).elements()]
    added = [parse_string(row) for row in (new - old).elements()]
    assert len(removed) == 3
    assert len(added) == 6
    assert all(n.find_child("net").get_string() == "VCC" for n in removed + added)
    assert {n.find_child("uuid").get_string() for n in removed} == {
        "63244208-2d17-464d-9348-0c4c204722c8",
        "77d7eed8-4d27-4714-a91d-08e33bce0238",
        VIA_ID,
    }
    (old_via,) = [n for n in removed if n.name == "via"]
    (new_via,) = [n for n in added if n.name == "via"]
    assert _point(old_via, "at") == (149.75, 78.5)
    assert _point(new_via, "at") == (150.08, 78.52)
    assert [str(c) for c in old_via.children if c.name != "at"] == [
        str(c) for c in new_via.children if c.name != "at"
    ]
    tracks = [n for n in added if n.name == "segment"]
    assert all(n.find_child("layer").get_string() == "F.Cu" for n in tracks)
    assert {
        (_point(n, "start"), _point(n, "end"), n.find_child("width").get_float()) for n in tracks
    } == {
        ((149.70, 79.84), (149.83, 79.71), 0.32),
        ((149.83, 79.71), (149.83, 78.77), 0.32),
        ((149.83, 78.77), (150.08, 78.52), 0.32),
        ((150.08, 78.52), (150.10, 78.54), 0.50),
        ((150.10, 78.54), (150.94, 78.54), 0.50),
    }


def test_changed_via_prevents_partial_application(tmp_path, captured_plan):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    data = json.loads(captured_plan)
    (index,) = [i for i, row in enumerate(data["copper"]) if VIA_ID in row]
    data["copper"][index] = data["copper"][index].replace("(at 149.75 78.5)", "(at 149.8 78.5)")
    changed = json.dumps(data, indent=2) + "\n"
    plan = tmp_path / "routing-plan.json"
    plan.write_text(changed)
    assert (
        subprocess.run(["git", "apply", PATCH], cwd=tmp_path, capture_output=True).returncode != 0
    )
    assert plan.read_text() == changed
