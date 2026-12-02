"""Upper etch tolerance about the artwork centerlines (Issue #10809)."""

import hashlib
import json
from itertools import combinations
from uuid import UUID

import pytest

from tests.test_drc_mfr_not_checked_7170 import KICAD_CLI_10_DRC_TYPES

_INTENTIONALLY_UNMODELLED = {
    "footprint_symbol_field_mismatch": "footprint-symbol field parity; not assessed",
    "footprint_symbol_mismatch": "footprint-symbol parity; not assessed",
    "generic_error": "generic diagnostic; subject unknown",
    "generic_warning": "generic diagnostic; subject unknown",
    "item_on_disabled_layer": "layer rule; not shown independent of the width edit",
    "items_not_allowed": "keepout rule; may constrain copper width or zone fill",
    "missing_tuning_profile": "tuning profile; not assessed",
    "padstack_invalid": "padstack definition; not assessed",
    "text_on_edge_cuts": "text on the board outline; not assessed",
    "track_angle": "track corner angle; not assessed",
    "track_not_centered_on_via": "via entry geometry; not assessed",
    "track_on_post_machined_layer": "post-machined-layer routing; not assessed",
    "through_hole_pad_without_hole": "pad definition; not assessed",
    "tuning_profile_track_geometries": "tuning profile geometry; not assessed",
}


def _disposition_problems(copper, non_gating, unmodelled, pinned):
    """Defects in a three-way disposition of ``pinned`` keys: non-key spellings,
    overlapping dispositions and keys with no disposition."""
    groups = {
        "_COPPER_CHECKS": set(copper),
        "_NON_GATING": set(non_gating),
        "unmodelled": set(unmodelled),
    }
    pinned = set(pinned)
    problems = [
        f"{name} holds the non-key {key!r}"
        for name, group in groups.items()
        for key in sorted(group - pinned)
    ]
    problems += [
        f"{a} and {b} both claim {key!r}"
        for a, b in combinations(groups, 2)
        for key in sorted(groups[a] & groups[b])
    ]
    problems += [
        f"no disposition for {key!r}" for key in sorted(pinned - set().union(*groups.values()))
    ]
    return problems


def board_text(width=5.5, pitch=6):
    tracks = []
    pads = []
    for net, name, low in ((1, "RAIL", 15), (2, "RETURN", 25 + pitch)):
        vertices = [(15, low), (60, low), (60, low + 10), (15, low + 10)]
        for i, (x, y) in enumerate(vertices):
            x2, y2 = vertices[(i + 1) % 4]
            tracks.append(
                f"(segment (start {x} {y}) (end {x2} {y2}) (width {width}) "
                f'(layer "F.Cu") (net {net}) (uuid "{UUID(int=net * 10 + i)}"))'
            )
        for i in (0, 2):
            x, y = vertices[i]
            pads.append(
                f'(footprint "TestPoint" (layer "F.Cu") (at {x} {y}) '
                f'(uuid "{UUID(int=net * 100 + i)}") (property "Reference" "TP{net}{i}" '
                f'(at 0 0) (layer "F.Fab")) (pad "1" smd circle (at 0 0) (size 1 1) '
                f'(layers "F.Cu" "F.Mask") (net {net} "{name}") '
                f'(uuid "{UUID(int=net * 1000 + i)}")))'
            )
    return (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "RAIL") (net 2 "RETURN") '
        "(gr_rect (start 0 0) (end 80 80) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(pads + tracks) + "\n)"
    )


def test_modeled_widths_change_only_routed_track_width_tokens():
    from kicad_tools.creepage.finished_width import widen_tracks

    source = board_text()[:-1] + (
        '(arc (start 0 0) (mid 5 5) (end 10 0) (width 1) (layer "B.Cu") '
        '(net 1) (uuid "00000000-0000-0000-0000-000000005555")))'
    )
    actual = widen_tracks(source, 20)
    assert actual == source.replace("(width 5.5)", "(width 6.6)").replace(
        "(width 1)", "(width 1.2)"
    )
    absolute = widen_tracks(source, plus_mm=0.1000001)
    assert absolute == source.replace("(width 5.5)", "(width 5.600001)").replace(
        "(width 1)", "(width 1.100001)"
    )


@pytest.mark.parametrize(
    "width,pitch,gap", [(5.5, 6, 0), (5.5, 6.75, 0.15), (5.5, 7.5, 0.9), (4.5, 6, 0.6)]
)
def test_each_voltage_state_uses_its_own_requirements(width, pitch, gap, tmp_path):
    from kicad_tools.creepage.finished_width import voltage_states, widen_tracks
    from kicad_tools.schema.pcb import PCB

    path = tmp_path / "board.kicad_pcb"
    path.write_text(widen_tracks(board_text(width, pitch), 20))
    maps = {"operating": {"RAIL": 12, "RETURN": 0}, "idle": {"RAIL": 0, "RETURN": 0}}
    data = voltage_states(PCB.load(path), path, maps, [("RAIL", "RETURN")])
    row = data["operating"]["pairs"][0]
    assert (row["net_a"], row["net_b"], row["layer"]) == ("RAIL", "RETURN", "F.Cu")
    assert row["creepage_mm"] == pytest.approx(gap)
    assert row["clearance_mm"] == pytest.approx(gap)
    assert (row["required_creepage_mm"], row["required_clearance_mm"]) == (0.42, 0.2)
    assert row["pass"] is (gap >= 0.42)
    assert data["idle"]["pairs"][0]["pass"]
    assert data["idle"]["pairs"][0]["required_clearance_mm"] == 0


def test_process_bound_requires_provenance_for_the_selected_order():
    from kicad_tools.creepage.finished_width import upper_bound

    assert upper_bound("jlc", None)["plus_pct"] == 20
    with pytest.raises(ValueError):
        upper_bound("oshpark", None)
    order = {
        "manufacturer": "oshpark",
        "plus_pct": 7,
        "source": "order 123",
        "basis": "order_confirmed",
        "retrieved": "2026-11-28",
    }
    assert upper_bound("oshpark", order)["plus_pct"] == 7
    for change in (
        {"manufacturer": "jlcpcb"},
        {"source": " "},
        {"plus_pct": -3},
        {"plus_pct": True},
        {"plus_pct": float("nan")},
        {"plus_mm": 0.1},
        {"retrieved": "0"},
    ):
        with pytest.raises(ValueError):
            upper_bound("oshpark", {**order, **change})


def test_upper_screen_reads_only_the_explicit_profile_bound(tmp_path, monkeypatch):
    from kicad_tools.creepage.finished_width import upper_bound
    from kicad_tools.manufacturers import base

    for profile in ("jlcpcb", "jlcpcb-tier1"):
        tolerance = base.load_trace_width_tolerance(profile.replace("-", "_"))
        assert tolerance.minus_pct == tolerance.plus_pct == 20
        assert upper_bound(profile, None) == {
            "manufacturer": profile,
            "basis": tolerance.basis,
            "source": tolerance.source,
            "retrieved": tolerance.retrieved,
            "plus_pct": 20,
        }
    monkeypatch.setattr(base, "_DATA_DIR", tmp_path)
    profile_file = tmp_path / "jlcpcb.yaml"
    data = {"minus_pct": 15, "basis": "capability_page", "source": "fab", "retrieved": "2026-11-29"}
    profile_file.write_text(json.dumps({"trace_width_tolerance": data}))
    with pytest.raises(ValueError, match="No verified upper"):
        upper_bound("jlc", None)
    data["plus_mm"] = 0.125
    profile_file.write_text(json.dumps({"trace_width_tolerance": data}))
    assert base.load_trace_width_tolerance("jlcpcb").to_dict() == data
    assert upper_bound("jlc", None) == {
        "manufacturer": "jlcpcb",
        "basis": "capability_page",
        "source": "fab",
        "retrieved": "2026-11-29",
        "plus_mm": 0.125,
    }


@pytest.mark.parametrize(
    "upper",
    [
        {"plus_pct": 3, "plus_mm": 0},
        {"plus_pct": -1},
        {"plus_mm": False},
        {"plus_mm": float("inf")},
        {"plus_pct": 5, "retrieved": "20261129"},
    ],
)
def test_invalid_upper_profile_declarations_fail_closed(upper):
    from kicad_tools.manufacturers.base import TraceWidthTolerance

    data = {"minus_mm": 0.1, "basis": "capability_page", "source": "fab", "retrieved": "2026-11-29"}
    with pytest.raises(ValueError):
        TraceWidthTolerance.from_dict({**data, **upper}, where="test profile")


def test_voltage_witness_follows_the_curved_track_on_its_layer(tmp_path):
    from kicad_tools.creepage.finished_width import voltage_states, widen_tracks
    from kicad_tools.schema.pcb import PCB

    pcb = tmp_path / "arc.kicad_pcb"
    raw = (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 1 "A") (net 2 "B") '
        '(arc (start 0 10) (mid 5 15) (end 10 10) (width 0.5) (layer "F.Cu") (net 1) '
        '(uuid "00000000-0000-0000-0000-000000000001")) '
        '(segment (start 4 16) (end 6 16) (width 0.5) (layer "F.Cu") (net 2) '
        '(uuid "00000000-0000-0000-0000-000000000002")))'
    )
    for bound, gap in ((0, 0.5), (20, 0.4)):
        pcb.write_text(widen_tracks(raw, bound))
        report = voltage_states(PCB.load(pcb), pcb, {"on": {"A": 12, "B": 0}}, [("A", "B")])
        row = report["on"]["pairs"][0]
        assert row["layer"] == "F.Cu"
        assert row["creepage_mm"] == pytest.approx(gap, abs=0.0001)
        assert row["witness"]["item_a"].startswith("arc:")


@pytest.mark.parametrize(
    "width,pitch,kind",
    [
        (5.5, 6.0, "shorting_items"),
        (5.5, 6.75, "clearance"),
        (5.5, 6.85, "clearance"),
        (5.5, 7.5, None),
        (4.5, 6.0, None),
    ],
)
def test_public_native_screen_preserves_artwork_and_custom_rules(
    width, pitch, kind, tmp_path, capsys
):
    from kicad_tools.cli import main
    from kicad_tools.cli.kicad_toolchain import (
        PINNED_KICAD_VERSION,
        docker_fallback_enabled,
        version_number,
    )
    from kicad_tools.cli.runner import get_kicad_version

    if (
        not docker_fallback_enabled()
        and version_number(get_kicad_version()) != PINNED_KICAD_VERSION
    ):
        pytest.skip("native comparison requires the pinned KiCad release")

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text(width, pitch))
    project = tmp_path / "order.kicad_pro"
    project.write_text("{}")
    project.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "Order clearance" (constraint clearance (min 0.35mm)))\n'
    )
    (tmp_path / "F_Cu.gbr").write_bytes(b"order plot\r\n")
    (tmp_path / "idle.json").write_text(json.dumps({"RAIL": 0, "RETURN": 0}))
    inputs = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    rc = main(
        [
            "finished-width",
            str(board),
            "--project",
            str(project),
            "--pair",
            "RAIL",
            "RETURN",
            "--state",
            f"idle={tmp_path / 'idle.json'}",
        ]
    )
    output = capsys.readouterr()
    assert rc == int(kind is not None), output.stderr
    data = json.loads(output.out)
    nominal, upper = data["cases"]["nominal"], data["cases"]["upper"]
    assert nominal["passed"]
    assert upper["passed"] is (kind is None)
    assert upper["states"]["idle"]["gate_passed"]
    assert {row["nominal_mm"] for row in data["tracks"]} == {width}
    assert {row["upper_mm"] for row in data["tracks"]} == {round(width * 1.2, 6)}
    findings = upper["physical"]["findings"]
    assert {f["type"] for f in findings} == ({kind} if kind else set())
    if findings:
        limiting = min(f["signed_track_gap_mm"] for f in findings if "signed_track_gap_mm" in f)
        assert limiting == pytest.approx(pitch - width * 1.2)
    for f in findings:
        assert {item["net"] for item in f["items"]} == {"RAIL", "RETURN"}
        assert all(item["uuid"] and item["pos"] for item in f["items"])
        if kind == "clearance":
            assert f["required_clearance_mm"] == pytest.approx(0.35)
            assert f["measured_gap_mm"] == pytest.approx(pitch - width * 1.2)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == inputs


def test_missing_project_and_duplicate_state_fail_before_native_drc(tmp_path, capsys):
    from kicad_tools.cli import main

    board = tmp_path / "no-project.kicad_pcb"
    board.write_text(board_text())
    assert main(["finished-width", str(board)]) == 2
    assert "project" in capsys.readouterr().err.lower()
    state = tmp_path / "v.json"
    state.write_text('{"RAIL": 12, "RETURN": 0}')
    assert (
        main(["finished-width", str(board), "--state", f"run={state}", "--state", f"run={state}"])
        == 2
    )
    assert "unique" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("voltage_map", "message"),
    [
        ({"RAIL": "invalid"}, "must be a number"),
        (
            {
                "RAIL": 250,
                "_pair_bounds": [{"nets": ["RAIL", "MISS"], "max_dv": 10, "why": "device limit"}],
            },
            "unmapped nets",
        ),
    ],
)
def test_invalid_second_voltage_state_fails_before_native_drc(
    tmp_path, monkeypatch, capsys, voltage_map, message
):
    from kicad_tools.cli import kicad_toolchain, main

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    valid = tmp_path / "on.json"
    valid.write_text('{"RAIL": 250, "RETURN": 0}')
    invalid = tmp_path / "bad.json"
    invalid.write_text(json.dumps(voltage_map))
    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", lambda *_: pytest.fail("native DRC"))
    assert (
        main(
            [
                "finished-width",
                str(board),
                "--allow-default-rules",
                "--pair",
                "RAIL",
                "RETURN",
                "--state",
                f"on={valid}",
                "--state",
                f"bad={invalid}",
            ]
        )
        == 2
    )
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("states", "pairs", "standard", "message"),
    [
        ({}, [("RAIL", "RETURN")], "iec60664", "--pair-groups"),
        ({"on": {"RAIL": 250}}, [], "iec60664", "--pair-groups"),
        ({"on": {"RAIL": 250}}, [("RAIL", "RETURN")], "unknown-standard", "unknown-standard"),
    ],
)
def test_invalid_electrical_arguments_fail_before_native_drc(
    tmp_path, monkeypatch, states, pairs, standard, message
):
    from kicad_tools.cli import kicad_toolchain
    from kicad_tools.creepage.finished_width import screen

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", lambda *_: pytest.fail("native DRC"))
    with pytest.raises(ValueError, match=message):
        screen(board, "jlcpcb", None, states, pairs, allow_default_rules=True, standard=standard)


def test_selected_pair_errors_remain_in_the_state_receipt(tmp_path):
    from kicad_tools.creepage.finished_width import voltage_states
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    pairs = [("RAIL", "MISS"), ("RAIL", "RAIL"), ("RAIL", "RETURN")]
    state = voltage_states(PCB.load(board), board, {"on": {"RAIL": 250}}, pairs)["on"]
    assert not state["gate_passed"]
    assert {row["reason"] for row in state["unresolved_pairs"]} == {
        "unknown_net",
        "identical_nets",
        "no_potential",
    }


def test_pair_groups_feed_the_same_electrical_screen(tmp_path, monkeypatch, capsys):
    from kicad_tools.cli import main
    from kicad_tools.creepage import finished_width

    board = tmp_path / "board.kicad_pcb"
    state = tmp_path / "run.json"
    state.write_text('{"HV": 100, "REF": 0, "SENSE": 3}')
    groups = tmp_path / "pairs.json"
    groups.write_text(
        '{"groups":{"high":["HV"],"low":["REF","SENSE"]},"comparisons":[["high","low"]]}'
    )
    selections = []

    def record(pcb, mfr, order, states, pairs, **options):
        selections.append(pairs)
        return {"passed": True}

    monkeypatch.setattr(finished_width, "screen", record)
    args = ["finished-width", str(board), "--state", f"run={state}", "--pair-groups", str(groups)]
    assert main(args) == 0
    pair_list = [("HV", "REF"), ("HV", "SENSE")]
    assert selections.pop() == pair_list

    assert main([*args, "--pair", "REF", "SENSE", "--pair-groups", str(groups)]) == 0
    assert selections.pop() == [("REF", "SENSE"), *pair_list, *pair_list]
    groups.write_text('{"groups":{},"comparisons":[["absent","missing"]]}')
    assert main(args) == 2
    assert str(groups) in capsys.readouterr().err
    assert not selections


def test_ignored_native_short_check_and_trackless_artwork_cannot_pass(tmp_path):
    from kicad_tools.creepage.finished_width import _physical, widen_tracks
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    native = {
        "violations": [],
        "unconnected_items": [],
        "ignored_checks": [{"key": "shorting_items"}],
    }
    physical = _physical(native, PCB.load(board))
    assert not physical["passed"]
    assert physical["ignored_copper_checks"] == ["shorting_items"]
    with pytest.raises(ValueError, match="No routed"):
        widen_tracks('(kicad_pcb (version 20240108) (net 1 "A"))', 20)


def _exposed(text):
    return text.replace('(layer "F.Cu") (net', '(layers "F.Cu" "F.Mask") (net')


def test_exposed_tracks_resolve_their_copper_layer(tmp_path):
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "exposed.kicad_pcb"
    board.write_text(
        _exposed(board_text())[:-1]
        + '(arc (start 0 0) (mid 5 5) (end 10 0) (width 1) (layers "B.Cu" "B.Mask") '
        '(net 1) (uuid "00000000-0000-0000-0000-000000005555")))'
    )
    pcb = PCB.load(board)
    assert {s.layer for s in pcb.segments} == {"F.Cu"}
    assert [a.layer for a in pcb.arcs] == ["B.Cu"]


def test_exposed_tracks_keep_their_voltage_geometry(tmp_path):
    from kicad_tools.creepage.finished_width import voltage_states
    from kicad_tools.schema.pcb import PCB

    # The 6.6 mm upper width at 6.9 mm pitch leaves 0.30 mm, below 0.42 mm.
    board = tmp_path / "exposed.kicad_pcb"
    board.write_text(_exposed(board_text(6.6, 6.9)))
    data = voltage_states(
        PCB.load(board), board, {"on": {"RAIL": 12, "RETURN": 0}}, [("RAIL", "RETURN")]
    )
    row = data["on"]["pairs"][0]
    assert row["creepage_mm"] == pytest.approx(0.3)
    assert row["pass"] is False


def test_exposed_tracks_are_unsupported_when_widened():
    from kicad_tools.creepage.finished_width import widen_tracks

    with pytest.raises(ValueError, match="mask"):
        widen_tracks(_exposed(board_text()), 20)


def test_legacy_tstamp_identities_are_read(tmp_path):
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "legacy.kicad_pcb"
    board.write_text(board_text().replace("(uuid ", "(tstamp "))
    pcb = PCB.load(board)
    assert all(s.uuid for s in pcb.segments)
    assert all(p.uuid for fp in pcb.footprints for p in fp.pads)


def test_native_edge_and_hole_clearance_reach_the_verdict(tmp_path):
    from kicad_tools.creepage.finished_width import _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    rows = [
        {
            "type": "copper_edge_clearance",
            "description": "Board edge clearance violation (board setup constraints edge clearance 0.5 mm; actual 0.1 mm)",
            "items": [],
        },
        {
            "type": "hole_clearance",
            "description": "Hole clearance violation (board setup constraints hole clearance 0.25 mm; actual 0.2 mm)",
            "items": [],
        },
    ]
    native = {"violations": rows, "unconnected_items": [], "ignored_checks": []}
    physical = _physical(native, PCB.load(board))
    assert not physical["passed"]
    assert [
        (f["type"], f["required_clearance_mm"], f["measured_gap_mm"]) for f in physical["findings"]
    ] == [
        ("copper_edge_clearance", 0.5, 0.1),
        ("hole_clearance", 0.25, 0.2),
    ]
    ignored = {
        "violations": [],
        "unconnected_items": [],
        "ignored_checks": [{"key": k} for k in ("copper_edge_clearance", "hole_clearance")],
    }
    blocked = _physical(ignored, PCB.load(board))
    assert not blocked["passed"]
    assert blocked["ignored_copper_checks"] == ["copper_edge_clearance", "hole_clearance"]


def test_screen_discovers_the_project_from_the_original_board(tmp_path, monkeypatch):
    import contextlib
    from types import SimpleNamespace

    from kicad_tools.cli import kicad_toolchain, runner
    from kicad_tools.creepage import finished_width

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())

    @contextlib.contextmanager
    def toolchain(_roots):
        yield SimpleNamespace(kicad_cli="kicad-cli", version="test")

    def drc(stage, out, **_):
        out.write_text(
            json.dumps({"violations": [], "unconnected_items": [], "ignored_checks": []})
        )
        return SimpleNamespace(success=True)

    seen = []

    def spy(pcb, project_board, *a, **k):
        seen.append(project_board)
        return {}

    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", toolchain)
    monkeypatch.setattr(runner, "run_drc", drc)
    monkeypatch.setattr(finished_width, "voltage_states", spy)
    finished_width.screen(board, "jlc", None, {}, [], allow_default_rules=True)
    assert seen == [board, board]


def test_unmodelled_native_type_fails_closed_and_creepage_is_measured(tmp_path):
    from kicad_tools.creepage.finished_width import _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    rows = [
        {
            "type": "creepage",
            "description": "Creepage violation (rule 'crp' creepage 1.0000 mm; actual 0.5000 mm)",
            "items": [],
        },
        {"type": "brand_new_native_check", "description": "x", "items": []},
    ]
    native = {"violations": rows, "unconnected_items": [], "ignored_checks": []}
    physical = _physical(native, PCB.load(board))
    assert not physical["passed"]
    assert physical["unmodelled_native_types"] == {"brand_new_native_check": 1}
    (finding,) = physical["findings"]
    assert (finding["type"], finding["required_clearance_mm"], finding["measured_gap_mm"]) == (
        "creepage",
        1.0,
        0.5,
    )
    clean = {
        "violations": [{"type": "track_dangling", "description": "", "items": []}],
        "unconnected_items": [],
        "ignored_checks": [],
    }
    assert _physical(clean, PCB.load(board))["passed"]


def test_native_dangling_via_observations_retain_witness_and_scope(tmp_path):
    from kicad_tools.creepage.finished_width import _physical, widen_tracks
    from kicad_tools.schema.pcb import PCB

    uid = str(UUID(int=888))
    source = board_text()[:-1] + (
        f'(via (at 20 18.73) (size 1.916) (drill 1.416) (layers "F.Cu" "B.Cu") '
        f'(net 1) (uuid "{uid}")))'
    )
    path = tmp_path / "board.kicad_pcb"
    path.write_text(source)
    witness = {"uuid": uid, "pos": {"x": 20, "y": 18.73}, "description": "Via [RAIL]"}
    row = {"type": "via_dangling", "severity": "warning", "items": [witness]}
    native = {
        "included_severities": ["error", "warning"],
        "violations": [row],
        "unconnected_items": [],
    }
    nominal = _physical(native, PCB.load(path))
    assert nominal["passed"]
    assert nominal["dangling_vias"] == {
        "ignored": False,
        "included_severities": ["error", "warning"],
        "findings": [{**row, "items": [{**witness, "net": "RAIL", "layers": ["F.Cu", "B.Cu"]}]}],
    }

    path.write_text(widen_tracks(source, 20))
    upper = PCB.load(path)
    clean = {**native, "violations": []}
    assert _physical(clean, upper)["dangling_vias"]["findings"] == []
    disabled = {**clean, "ignored_checks": [{"key": "via_dangling"}]}
    assert _physical(disabled, upper)["dangling_vias"]["ignored"]


def test_finished_width_pair_accepts_board_edge_endpoint(tmp_path):
    from kicad_tools.creepage.finished_width import voltage_states
    from kicad_tools.schema.pcb import PCB

    from .creepage.fixtures import board_source

    path = tmp_path / "edge.kicad_pcb"
    path.write_text(board_source(with_slot=True))
    edge = "<board edge>"
    state = {"L_MAINS": 307, "GND": 0, "_edge_voltage": 120}
    # `--pair` arrives from argparse as a list of two-item lists.
    data = voltage_states(PCB.load(path), path, {"run": state}, [["L_MAINS", edge]])
    report = data["run"]
    assert not report["unresolved_pairs"] and report["pair_count"] == 1
    row = report["pairs"][0]
    assert {row["net_a"], row["net_b"]} == {"L_MAINS", edge}
    assert row["governing_voltage_v"] == 187  # the configured edge voltage, not 307


def test_native_type_dispositions_partition_the_pinned_kicad_cli_keys():
    """Every pinned kicad-cli DRC key has exactly one disposition: a copper
    finding, non-gating, or intentionally unmodelled (fails closed, by name)."""
    from kicad_tools.creepage.finished_width import _COPPER_CHECKS, _NON_GATING

    assert (
        _disposition_problems(
            _COPPER_CHECKS, _NON_GATING, _INTENTIONALLY_UNMODELLED, KICAD_CLI_10_DRC_TYPES
        )
        == []
    )
    assert all(_INTENTIONALLY_UNMODELLED.values())


@pytest.mark.parametrize(
    "copper,non_gating,unmodelled,expected",
    [
        ({"clearance"}, {"track_width"}, {"items_not_allowed"}, []),
        ({"clearance"}, {"track_width"}, {}, ["no disposition for 'items_not_allowed'"]),
        (
            {"clearance"},
            {"track_width", "item_not_allowed"},
            {"items_not_allowed"},
            ["_NON_GATING holds the non-key 'item_not_allowed'"],
        ),
        (
            {"clearance"},
            {"track_width", "clearance"},
            {"items_not_allowed"},
            ["_COPPER_CHECKS and _NON_GATING both claim 'clearance'"],
        ),
    ],
)
def test_disposition_check_reports_omitted_extra_and_overlapping_keys(
    copper, non_gating, unmodelled, expected
):
    pinned = {"clearance", "track_width", "items_not_allowed"}
    assert _disposition_problems(copper, non_gating, unmodelled, pinned) == expected


@pytest.mark.parametrize("kind", ["hole_to_hole", "holes_co_located"])
def test_drill_to_drill_rows_pass_the_width_screen(tmp_path, kind):
    from kicad_tools.creepage.finished_width import _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    native = {
        "violations": [{"type": kind, "description": f"{kind} violation", "items": []}],
        "unconnected_items": [],
        "ignored_checks": [],
    }
    assert _physical(native, PCB.load(board)) == {
        "passed": True,
        "unmodelled_native_types": {},
        "findings": [],
        "ignored_copper_checks": [],
        "unconnected_items": [],
        "mask_bridge_findings": [],
        "dangling_vias": {"ignored": False, "included_severities": None, "findings": []},
    }


def test_every_pinned_key_reaches_its_declared_disposition(tmp_path):
    from kicad_tools.creepage.finished_width import _COPPER_CHECKS, _NON_GATING, _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    rows = [{"type": kind, "description": "", "items": []} for kind in KICAD_CLI_10_DRC_TYPES]
    native = {"violations": rows, "unconnected_items": [], "ignored_checks": []}
    physical = _physical(native, PCB.load(board))
    assert {f["type"] for f in physical["findings"]} == _COPPER_CHECKS
    assert physical["unmodelled_native_types"] == dict.fromkeys(_INTENTIONALLY_UNMODELLED, 1)
    assert set(KICAD_CLI_10_DRC_TYPES) - _COPPER_CHECKS - set(_INTENTIONALLY_UNMODELLED) == (
        _NON_GATING
    )
    assert physical["passed"] is False


def test_unmodelled_rows_fail_closed_and_are_counted_by_name(tmp_path):
    from kicad_tools.creepage.finished_width import _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    kinds = [
        "items_not_allowed",
        "items_not_allowed",
        "generic_error",
        "brand_new_native_check",
        "brand_new_native_check",
        "brand_new_native_check",
    ]
    rows = [{"type": kind, "description": "", "items": []} for kind in kinds]
    native = {"violations": rows, "unconnected_items": [], "ignored_checks": []}
    physical = _physical(native, PCB.load(board))
    assert physical["passed"] is False
    assert physical["findings"] == []
    assert physical["unmodelled_native_types"] == {
        "brand_new_native_check": 3,
        "generic_error": 1,
        "items_not_allowed": 2,
    }


def test_item_labels_document_the_arc_form():
    from kicad_tools.creepage import engine

    assert "``arc:<uuid>``" in engine._net_labelled_geoms_on_layer.__doc__


# --- Same-net copper-gap census (Issue #10917) ---------------------------------

NETS = {1: "A", 2: "B"}
_ORDER = {
    "manufacturer": "jlcpcb",
    "plus_pct": 20,
    "basis": "order_confirmed",
    "source": "order 123",
    "retrieved": "2026-11-28",
}


def slit_board(*slits, gap=0.18, width=0.5, dx=0, dy=0, extra=""):
    """Pads with a track parallel to one edge.

    Each *slits* entry is ``(layer, pad_net, track_net)``. On one net the pad is
    joined to that track far away through two more segments; on different nets
    the track stands alone. Widening the track about its centerline shrinks the
    pad-to-track gap by 10% of the width while the pad keeps its artwork.
    """

    def at(x, y):
        return f"{x + dx:g} {y + dy:g}"

    x = 10.5 + gap + width / 2
    items = []
    for index, (layer, pad_net, track_net) in enumerate(slits):
        uid = [f"{UUID(int=0xAA00 + 10 * index + n)}" for n in range(5)]
        side = layer[0]
        items.append(
            f'(footprint "Pad{index}" (layer "{layer}") (at {at(10, 10)}) (uuid "{uid[0]}") '
            f'(property "Reference" "R{index}" (at 0 0) (layer "{side}.Fab")) '
            f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}" "{side}.Mask") '
            f'(net {pad_net} "{NETS[pad_net]}") (uuid "{uid[1]}")))'
        )
        joins = [((10, 9.5), (10, 5)), ((10, 5), (x, 5))] if pad_net == track_net else []
        for n, (a, b) in enumerate([*joins, ((x, 5), (x, 15))]):
            items.append(
                f'(segment (start {at(*a)}) (end {at(*b)}) (width {width}) (layer "{layer}") '
                f'(net {track_net}) (uuid "{uid[4 - len(joins) + n]}"))'
            )
    return (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(net 0 "") (net 1 "A") (net 2 "B") '
        f"(gr_rect (start {at(0, 0)}) (end {at(40, 40)}) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(items) + extra + "\n)"
    )


def stub_kicad(monkeypatch, violations=()):
    """Stage DRC without kicad-cli: the toolchain is stubbed, DRC rows are canned."""
    import contextlib
    from types import SimpleNamespace

    from kicad_tools.cli import kicad_toolchain, runner

    @contextlib.contextmanager
    def toolchain(_roots):
        yield SimpleNamespace(kicad_cli="kicad-cli", version="test")

    def drc(_stage, out, **_):
        out.write_text(
            json.dumps(
                {"violations": list(violations), "unconnected_items": [], "ignored_checks": []}
            )
        )
        return SimpleNamespace(success=True)

    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", toolchain)
    monkeypatch.setattr(runner, "run_drc", drc)


def screen_without_kicad(tmp_path, monkeypatch, text, order, violations=()):
    from kicad_tools.creepage.finished_width import screen

    stub_kicad(monkeypatch, violations)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(text)
    return screen(board, "jlcpcb", order, {}, [], allow_default_rules=True)


def test_upper_bound_accepts_optional_gap_thresholds():
    from kicad_tools.creepage.finished_width import upper_bound

    order = {**_ORDER, "min_artwork_gap_mm": 0.15, "min_finished_gap_mm": 0.1}
    assert upper_bound("jlcpcb", order) == order
    assert "min_finished_gap_mm" not in upper_bound(
        "jlcpcb", {**_ORDER, "min_artwork_gap_mm": 0.15}
    )
    with pytest.raises(ValueError, match="Unsupported upper-bound order fields"):
        upper_bound("jlcpcb", {**_ORDER, "min_artwork_gap_mm": 0.15, "other": 1})
    for change in (
        {"min_artwork_gap_mm": 0},
        {"min_artwork_gap_mm": -0.1},
        {"min_artwork_gap_mm": True},
        {"min_artwork_gap_mm": float("nan")},
        {"min_artwork_gap_mm": float("inf")},
        {"min_artwork_gap_mm": "0.15"},
        {"min_artwork_gap_mm": None},
        {"min_finished_gap_mm": 0},
        {"min_finished_gap_mm": 10**400},
    ):
        with pytest.raises(ValueError, match="finite, positive gap"):
            upper_bound("jlcpcb", {**_ORDER, **change})


def test_copper_gap_is_not_supplied_without_order_thresholds(tmp_path, monkeypatch):
    board = slit_board(("F.Cu", 1, 1))
    plain = screen_without_kicad(tmp_path, monkeypatch, board, _ORDER)
    for receipt in (
        plain,
        screen_without_kicad(tmp_path, monkeypatch, board, None),
    ):
        for case in receipt["cases"].values():
            assert case["copper_gap"] == {"status": "not_supplied"}
            assert case["passed"] is True
    supplied = screen_without_kicad(
        tmp_path,
        monkeypatch,
        board,
        {**_ORDER, "min_artwork_gap_mm": 0.15, "min_finished_gap_mm": 0.12},
    )
    assert supplied["passed"] is True
    for name, case in supplied["cases"].items():
        strip = lambda c: {k: v for k, v in c.items() if k != "copper_gap"}  # noqa: E731
        assert strip(case) == strip(plain["cases"][name])
    assert {k: v for k, v in supplied["process"].items() if k in _ORDER} == _ORDER


def test_upper_same_net_gap_is_an_observation_not_a_gate(tmp_path, monkeypatch):
    receipt = screen_without_kicad(
        tmp_path, monkeypatch, slit_board(("F.Cu", 1, 1)), {**_ORDER, "min_artwork_gap_mm": 0.15}
    )
    nominal, upper = (receipt["cases"][n]["copper_gap"] for n in ("nominal", "upper"))
    assert nominal["status"] == "supplied"
    assert nominal["applied_width_tolerance"] == {"plus_pct": 0, "plus_mm": 0}
    assert nominal["scan_threshold_mm"] == 0.15
    assert nominal["artwork_gap"] == {
        "status": "passed",
        "gates": True,
        "threshold_mm": 0.15,
        "order_field": "min_artwork_gap_mm",
        "same_net_below": 0,
        "unlike_net_below": 0,
    }
    assert nominal["findings"] == []
    assert nominal["incomplete"] == []
    assert nominal["finished_gap_observed"] == {
        "status": "not_applicable",
        "gates": False,
        "threshold_mm": 0.15,
        "order_field": "min_artwork_gap_mm",
    }
    assert nominal["finished_gap_requirement"] == {"status": "not_supplied", "gates": False}
    assert upper["applied_width_tolerance"] == {"plus_pct": 20, "plus_mm": 0}
    assert upper["scan_threshold_mm"] == 0.15
    assert upper["artwork_gap"]["status"] == "not_applicable"
    observed = upper["finished_gap_observed"]
    assert (observed["status"], observed["gates"], observed["threshold_mm"]) == (
        "observed",
        False,
        0.15,
    )
    assert (observed["count"], observed["histogram"]) == (1, {"0.1300": 1})
    assert upper["finished_gap_requirement"] == {"status": "not_supplied", "gates": False}
    (finding,) = upper["findings"]
    assert (finding["layer"], finding["nets"], finding["same_net"]) == ("F.Cu", ["A"], True)
    assert finding["distance_mm"] == pytest.approx(0.13)
    assert {tuple(point) for point in finding["closest_locations"]} == {(10.63, 9.5), (10.5, 9.5)}
    assert f"{UUID(int=0xAA01)}" in finding["items"] + finding["witnesses"]
    assert f"{UUID(int=0xAA04)}" in finding["witnesses"]
    assert receipt["cases"]["upper"]["passed"] is True
    assert receipt["passed"] is True
    scope = receipt["model"]["physical_scope"]
    assert "never gates" in scope and "min_finished_gap_mm" in scope
    assert any("artwork minimum" in item for item in receipt["model"]["outside_scope"])


@pytest.mark.parametrize(
    "field,expected",
    [
        ("min_finished_gap_mm", ("not_supplied", "not_supplied", "failed", True, False)),
        ("min_artwork_gap_mm", ("failed", "observed", "not_supplied", False, True)),
    ],
)
def test_each_threshold_gates_only_its_own_stage(tmp_path, monkeypatch, field, expected):
    value = 0.2 if field == "min_artwork_gap_mm" else 0.14
    receipt = screen_without_kicad(
        tmp_path, monkeypatch, slit_board(("F.Cu", 1, 1)), {**_ORDER, field: value}
    )
    nominal, upper = receipt["cases"]["nominal"], receipt["cases"]["upper"]
    statuses = (
        nominal["copper_gap"]["artwork_gap"]["status"],
        upper["copper_gap"]["finished_gap_observed"]["status"],
        upper["copper_gap"]["finished_gap_requirement"]["status"],
    )
    assert statuses == expected[:3]
    assert (nominal["passed"], upper["passed"]) == expected[3:]
    assert receipt["passed"] is False


def test_finished_gap_requirement_gates_the_upper_case(tmp_path, monkeypatch):
    receipt = screen_without_kicad(
        tmp_path, monkeypatch, slit_board(("F.Cu", 1, 1)), {**_ORDER, "min_finished_gap_mm": 0.14}
    )
    nominal, upper = (receipt["cases"][n]["copper_gap"] for n in ("nominal", "upper"))
    assert nominal["findings"] == []
    assert nominal["finished_gap_requirement"]["threshold_mm"] == 0.14
    assert upper["scan_threshold_mm"] == 0.14
    assert upper["finished_gap_requirement"] == {
        "status": "failed",
        "gates": True,
        "threshold_mm": 0.14,
        "order_field": "min_finished_gap_mm",
        "same_net_below": 1,
        "unlike_net_below": 0,
    }
    (finding,) = upper["findings"]
    assert finding["same_net"] is True
    assert receipt["cases"]["nominal"]["passed"] is True
    assert receipt["cases"]["upper"]["passed"] is False
    assert receipt["passed"] is False


def test_nominal_gap_below_the_artwork_minimum_fails(tmp_path, monkeypatch):
    receipt = screen_without_kicad(
        tmp_path,
        monkeypatch,
        slit_board(("F.Cu", 1, 1), gap=0.14),
        {**_ORDER, "min_artwork_gap_mm": 0.15},
    )
    nominal = receipt["cases"]["nominal"]["copper_gap"]
    assert nominal["artwork_gap"]["status"] == "failed"
    assert nominal["artwork_gap"]["same_net_below"] == 1
    (finding,) = nominal["findings"]
    assert finding["distance_mm"] == pytest.approx(0.14)
    assert receipt["cases"]["nominal"]["passed"] is False
    assert receipt["passed"] is False


def test_unlike_net_gap_keeps_native_results_and_gates(tmp_path, monkeypatch):
    row = {
        "type": "clearance",
        "description": "Clearance violation (clearance 0.2000 mm; actual 0.1400 mm)",
        "items": [{"uuid": f"{UUID(int=0xAA04)}", "pos": [10.93, 5]}],
    }
    board = slit_board(("F.Cu", 1, 2), gap=0.14)
    order = {**_ORDER, "min_artwork_gap_mm": 0.15}
    plain = screen_without_kicad(tmp_path, monkeypatch, board, _ORDER, [row])
    receipt = screen_without_kicad(tmp_path, monkeypatch, board, order, [row])
    nominal, upper = (receipt["cases"][n] for n in ("nominal", "upper"))
    for name, case in (("nominal", nominal), ("upper", upper)):
        assert case["physical"] == plain["cases"][name]["physical"]
        assert case["states"] == plain["cases"][name]["states"]
        assert [f["type"] for f in case["physical"]["findings"]] == ["clearance"]
        (finding,) = case["copper_gap"]["findings"]
        assert (finding["nets"], finding["same_net"]) == (["A", "B"], False)
    artwork = nominal["copper_gap"]["artwork_gap"]
    assert (artwork["status"], artwork["same_net_below"], artwork["unlike_net_below"]) == (
        "failed",
        0,
        1,
    )
    assert upper["copper_gap"]["artwork_gap"]["status"] == "not_applicable"
    observed = upper["copper_gap"]["finished_gap_observed"]
    assert (observed["status"], observed["count"], observed["histogram"]) == ("none", 0, {})
    assert nominal["passed"] is False and upper["passed"] is False
    assert receipt["passed"] is False


def test_copper_gap_retains_layer_witness_and_sheet_frame(tmp_path, monkeypatch):
    receipt = screen_without_kicad(
        tmp_path,
        monkeypatch,
        slit_board(("F.Cu", 1, 1), ("B.Cu", 1, 1), dx=100, dy=50),
        {**_ORDER, "min_artwork_gap_mm": 0.15},
    )
    upper = receipt["cases"]["upper"]["copper_gap"]
    assert upper["finished_gap_observed"]["count"] == 2
    assert upper["finished_gap_observed"]["histogram"] == {"0.1300": 2}
    assert {f["layer"] for f in upper["findings"]} == {"F.Cu", "B.Cu"}
    for finding in upper["findings"]:
        assert {tuple(point) for point in finding["closest_locations"]} == {
            (110.63, 59.5),
            (110.5, 59.5),
        }
        assert finding["witnesses"] and finding["items"]
    assert [f["distance_mm"] for f in upper["findings"]] == pytest.approx([0.13, 0.13])


def test_incomplete_gap_coverage_fails_closed(tmp_path, monkeypatch):
    unfilled = (
        ' (zone (net 1) (net_name "A") (layer "F.Cu") (uuid "z") '
        "(polygon (pts (xy 20 20) (xy 30 20) (xy 30 30) (xy 20 30))))"
    )
    receipt = screen_without_kicad(
        tmp_path,
        monkeypatch,
        slit_board(("F.Cu", 1, 1), extra=unfilled),
        {**_ORDER, "min_artwork_gap_mm": 0.15, "min_finished_gap_mm": 0.12},
    )
    for name, case in receipt["cases"].items():
        gap = case["copper_gap"]
        assert gap["incomplete"] == ["Physical gap coverage incomplete: unfilled zone: z"]
        stage = "nominal" if name == "nominal" else "upper"
        assert gap["artwork_gap"]["status"] == (
            "incomplete" if stage == "nominal" else "not_applicable"
        )
        assert gap["finished_gap_observed"]["status"] == (
            "incomplete" if stage == "upper" else "not_applicable"
        )
        assert gap["finished_gap_requirement"]["status"] == (
            "incomplete" if stage == "upper" else "not_applicable"
        )
        assert case["passed"] is False
    assert receipt["passed"] is False


def test_cli_reports_order_gap_thresholds(tmp_path, monkeypatch, capsys):
    from kicad_tools.cli import main

    board = tmp_path / "board.kicad_pcb"
    board.write_text(slit_board(("F.Cu", 1, 1)))
    order = tmp_path / "order.json"
    order.write_text(json.dumps({**_ORDER, "min_finished_gap_mm": 0.14}))
    stub_kicad(monkeypatch)
    args = ["finished-width", str(board), "--allow-default-rules", "--order", str(order)]
    assert main(args) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["process"]["min_finished_gap_mm"] == 0.14
    assert data["cases"]["upper"]["copper_gap"]["finished_gap_requirement"]["status"] == "failed"
    order.write_text(json.dumps({**_ORDER, "min_finished_gap_mm": -1}))
    assert main(args) == 2
    assert "min_finished_gap_mm" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Routed-edge tolerance: contracted perimeter (Issue #10929)
# ---------------------------------------------------------------------------

_EDGE = "<board edge>"
_HV_STATE = {"SRC": 170}  # IEC 60664-1 PD2 IIIa basic: 2.0 mm creepage, 1.5 mm clearance


def _edge_receipt(tmp_path, monkeypatch, order=_ORDER, *, mfr="jlcpcb", project=None):
    from tests.creepage.fixtures import board_routed_edge_source

    stub_kicad(monkeypatch)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_routed_edge_source(track_x=102.311))
    if project is not None:
        (tmp_path / "project.kct").write_text(project)
    from kicad_tools.creepage.finished_width import screen

    return screen(board, mfr, order, {"run": _HV_STATE}, [["SRC", _EDGE]], allow_default_rules=True)


def _edge_row(receipt, case):
    (row,) = receipt["cases"][case]["states"]["run"]["pairs"]
    return row


def test_finished_width_screens_board_edge_against_contracted_perimeter(tmp_path, monkeypatch):
    receipt = _edge_receipt(tmp_path, monkeypatch)
    nominal, upper = (_edge_row(receipt, case) for case in ("nominal", "upper"))
    # Artwork: both widths clear the 2.000 mm requirement.
    assert (nominal["clearance_mm"], nominal["artwork_margin_mm"], nominal["artwork_pass"]) == (
        2.061,
        0.061,
        True,
    )
    assert (upper["clearance_mm"], upper["artwork_margin_mm"], upper["artwork_pass"]) == (
        2.011,
        0.011,
        True,
    )
    # The cnc_regular screen moves the routed edge 0.200 mm inward.
    for row, expected in ((nominal, 1.861), (upper, 1.811)):
        contracted = row["contracted_perimeter"]
        assert (contracted["clearance_mm"], contracted["creepage_mm"]) == (expected, expected)
        assert contracted["pass"] is False
        assert row["pass"] is False
    upper_contracted = upper["contracted_perimeter"]
    assert upper_contracted["margin_mm"] == -0.189
    assert upper["margin_mm"] == -0.189
    assert (upper_contracted["witness"]["item_a"], upper_contracted["witness"]["item_b"]) == (
        "segment:00000000-0000-0000-0000-0000000011a1",
        "Edge.Cuts (contracted perimeter)",
    )
    assert upper_contracted["witness"]["point_a_mm"][0] - upper_contracted["witness"]["point_b_mm"][
        0
    ] == (pytest.approx(1.811))
    assert receipt["cases"]["nominal"]["passed"] is False
    assert receipt["cases"]["upper"]["passed"] is False
    assert receipt["passed"] is False
    assert receipt["process"]["outline"] == {
        "process": "cnc_regular",
        "dimensional_tolerance_mm": 0.2,
        "displacement_assumption": "full_dimensional_tolerance_inward",
        "inward_displacement_mm": 0.2,
        "basis": "capability_page",
        "source": "https://jlcpcb.com/capabilities/pcb-capabilities/",
        "retrieved": "2026-11-30",
    }
    assert "contracted" in receipt["model"]["outline_scope"]
    assert receipt["cases"]["upper"]["states"]["run"]["outline"]["process"] == "cnc_regular"


def test_finished_width_precision_order_fails_with_a_smaller_shortfall(tmp_path, monkeypatch):
    receipt = _edge_receipt(tmp_path, monkeypatch, {**_ORDER, "outline_process": "cnc_precision"})
    upper = _edge_row(receipt, "upper")
    assert upper["artwork_pass"] is True
    assert (
        upper["contracted_perimeter"]["clearance_mm"],
        upper["contracted_perimeter"]["margin_mm"],
    ) == (
        1.911,
        -0.089,
    )
    assert upper["pass"] is False
    assert receipt["process"]["outline"]["process"] == "cnc_precision"
    assert receipt["process"]["outline"]["inward_displacement_mm"] == 0.1


_REGISTRATION_PROJECT = (
    "requirements:\n"
    "  manufacturing:\n"
    "    target_fab: jlcpcb\n"
    "    outline_process: cnc_regular\n"
    "    copper_to_profile_registration_mm: 0.01\n"
    "    copper_to_profile_registration_source: JLCPCB order 4815 registration note\n"
)


def test_project_registration_guarantee_passes_within_margin(tmp_path, monkeypatch):
    receipt = _edge_receipt(tmp_path, monkeypatch, project=_REGISTRATION_PROJECT)
    upper = _edge_row(receipt, "upper")
    contracted = upper["contracted_perimeter"]
    assert (contracted["clearance_mm"], contracted["margin_mm"], contracted["pass"]) == (
        2.001,
        0.001,
        True,
    )
    assert upper["pass"] is True
    assert receipt["passed"] is True
    # The three concepts stay distinct: the published figure is still reported
    # beside the guarantee that supersedes it.
    assert receipt["process"]["outline"] == {
        "process": "cnc_regular",
        "dimensional_tolerance_mm": 0.2,
        "displacement_assumption": "documented_registration_guarantee",
        "inward_displacement_mm": 0.01,
        "basis": "project_declared",
        "source": "JLCPCB order 4815 registration note",
        "retrieved": None,
    }


def test_order_registration_guarantee_and_tolerance_override_the_profile(tmp_path, monkeypatch):
    registered = _edge_receipt(
        tmp_path,
        monkeypatch,
        {
            **_ORDER,
            "copper_to_profile_registration_mm": 0.005,
            "copper_to_profile_registration_source": "order 123 registration note",
        },
    )
    contracted = _edge_row(registered, "upper")["contracted_perimeter"]
    assert (contracted["clearance_mm"], contracted["pass"]) == (2.006, True)
    assert registered["process"]["outline"]["basis"] == "order_confirmed"
    assert registered["process"]["outline"]["retrieved"] == _ORDER["retrieved"]
    assert registered["process"]["outline"]["source"] == "order 123 registration note"

    tolerance = _edge_receipt(tmp_path, monkeypatch, {**_ORDER, "outline_tolerance_mm": 0.3})
    contracted = _edge_row(tolerance, "upper")["contracted_perimeter"]
    assert (contracted["clearance_mm"], contracted["pass"]) == (pytest.approx(1.711), False)
    assert tolerance["process"]["outline"]["dimensional_tolerance_mm"] == 0.3
    assert tolerance["process"]["outline"]["displacement_assumption"] == (
        "full_dimensional_tolerance_inward"
    )


def test_conductor_only_screen_keeps_artwork_only_rows(tmp_path, monkeypatch):
    from kicad_tools.creepage.finished_width import screen

    stub_kicad(monkeypatch)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text(4.5, 6))  # 0.6 mm RAIL/RETURN gap at the upper width
    pairs = [["RAIL", "RETURN"]]
    receipt = screen(
        board, "jlcpcb", _ORDER, {"on": {"RAIL": 12, "RETURN": 0}}, pairs, allow_default_rules=True
    )
    assert "outline" not in receipt["process"]
    assert "outline_scope" not in receipt["model"]
    for case in receipt["cases"].values():
        for row in case["states"]["on"]["pairs"]:
            assert row["pass"] is True
            assert "contracted_perimeter" not in row
            assert "artwork_margin_mm" not in row
        assert case["passed"] is True
    # A project that declares an outline process is not even consulted.
    (tmp_path / "project.kct").write_text(_REGISTRATION_PROJECT)
    again = screen(
        board, "jlcpcb", _ORDER, {"on": {"RAIL": 12, "RETURN": 0}}, pairs, allow_default_rules=True
    )
    assert again["cases"] == receipt["cases"]


def test_board_edge_screen_fails_closed_without_outline_provenance(tmp_path, monkeypatch):
    order = {**_ORDER, "manufacturer": "oshpark"}
    with pytest.raises(ValueError, match="No verified outline tolerance for oshpark"):
        _edge_receipt(tmp_path, monkeypatch, order, mfr="oshpark")
    bad_project = _REGISTRATION_PROJECT.replace(
        "    copper_to_profile_registration_source: JLCPCB order 4815 registration note\n", ""
    )
    with pytest.raises(ValueError, match="copper_to_profile_registration_source"):
        _edge_receipt(tmp_path, monkeypatch, project=bad_project)


@pytest.mark.parametrize(
    "change",
    [
        {"outline_process": "laser"},
        {"outline_tolerance_mm": -0.1},
        {"outline_tolerance_mm": True},
        {"outline_tolerance_mm": float("nan")},
        {"copper_to_profile_registration_mm": -0.01},
        {"copper_to_profile_registration_mm": 0.01},  # no registration source
        {"copper_to_profile_registration_mm": 0.01, "outline_tolerance_mm": 0.1},
        {"copper_to_profile_registration_source": "note"},  # no registration figure
    ],
)
def test_invalid_order_outline_fields_fail_closed(change):
    from kicad_tools.creepage.finished_width import upper_bound

    with pytest.raises(ValueError):
        upper_bound("jlcpcb", {**_ORDER, **change})


def test_order_outline_process_alone_is_accepted():
    from kicad_tools.creepage.finished_width import upper_bound

    assert upper_bound("jlcpcb", {**_ORDER, "outline_process": "vcut"})["outline_process"] == "vcut"
    with pytest.raises(ValueError, match="Unsupported upper-bound order fields"):
        upper_bound("jlcpcb", {**_ORDER, "outline_tolerance": 0.2})


def test_cli_screens_board_edge_against_contracted_perimeter(tmp_path, monkeypatch, capsys):
    from kicad_tools.cli import main
    from tests.creepage.fixtures import board_routed_edge_source

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_routed_edge_source(track_x=102.311))
    state = tmp_path / "state.json"
    state.write_text(json.dumps(_HV_STATE))
    stub_kicad(monkeypatch)
    args = [
        "finished-width",
        str(board),
        "--allow-default-rules",
        "--state",
        f"run={state}",
        "--pair",
        "SRC",
        _EDGE,
    ]
    assert main(args) == 1
    data = json.loads(capsys.readouterr().out)
    row = _edge_row(data, "upper")
    assert (row["clearance_mm"], row["contracted_perimeter"]["clearance_mm"]) == (2.011, 1.811)
    assert data["process"]["outline"]["process"] == "cnc_regular"
    precision = tmp_path / "order.json"
    precision.write_text(json.dumps({**_ORDER, "outline_process": "cnc_precision"}))
    assert main([*args, "--order", str(precision)]) == 1
    row = _edge_row(json.loads(capsys.readouterr().out), "upper")
    assert (
        row["contracted_perimeter"]["clearance_mm"],
        row["contracted_perimeter"]["margin_mm"],
    ) == (
        1.911,
        -0.089,
    )


def test_outline_tolerances_are_published_for_both_jlcpcb_profiles():
    from kicad_tools.manufacturers.base import (
        OUTLINE_PROCESSES,
        load_outline_tolerances,
    )

    source = "https://jlcpcb.com/capabilities/pcb-capabilities/"
    for profile in ("jlcpcb", "jlcpcb_tier1"):
        table = load_outline_tolerances(profile)
        assert table is not None and set(table) == set(OUTLINE_PROCESSES)
        for process, figure in (("cnc_regular", 0.2), ("cnc_precision", 0.1), ("vcut", 0.4)):
            assert table[process].to_dict() == {
                "process": process,
                "dimensional_tolerance_mm": figure,
                "basis": "capability_page",
                "source": source,
                "retrieved": "2026-11-30",
            }
    # A profile without verified outline data records none, never a borrowed figure.
    assert load_outline_tolerances("oshpark") is None


@pytest.mark.parametrize(
    "entry",
    [
        {"dimensional_tolerance_mm": -0.1},
        {"dimensional_tolerance_mm": True},
        {"dimensional_tolerance_mm": float("inf")},
        {"dimensional_tolerance_mm": "0.2"},
        {},
        {"dimensional_tolerance_mm": 0.2, "basis": "wiki"},
        {"dimensional_tolerance_mm": 0.2, "source": " "},
        {"dimensional_tolerance_mm": 0.2, "retrieved": "2026-11-30T00:00"},
        {"dimensional_tolerance_mm": 0.2, "retrieved": 20261130},
        {"dimensional_tolerance_mm": 0.2, "tolerance": 0.2},
    ],
)
def test_invalid_outline_profile_declarations_fail_closed(entry, tmp_path, monkeypatch):
    from kicad_tools.manufacturers import base

    monkeypatch.setattr(base, "_DATA_DIR", tmp_path)
    (tmp_path / "fab.yaml").write_text(
        json.dumps({"outline_tolerances": {"cnc_regular": {"source": "fab", **entry}}})
    )
    with pytest.raises(ValueError, match="cnc_regular"):
        base.load_outline_tolerances("fab")


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ([], "mapping keyed by process"),
        (
            {
                "laser": {
                    "dimensional_tolerance_mm": 0.2,
                    "source": "fab",
                    "retrieved": "2026-11-30",
                }
            },
            "laser",
        ),
        ({"cnc_regular": 0.2}, "must be an object"),
    ],
)
def test_malformed_outline_tolerances_block_fails_closed(tmp_path, monkeypatch, block, message):
    from kicad_tools.manufacturers import base

    monkeypatch.setattr(base, "_DATA_DIR", tmp_path)
    (tmp_path / "fab.yaml").write_text(json.dumps({"outline_tolerances": block}))
    with pytest.raises(ValueError, match=message):
        base.load_outline_tolerances("fab")


@pytest.mark.parametrize(
    ("track_x", "slot_left_x", "artwork", "contracted", "passes"),
    [
        (110.3, 112.65, 2.05, 9.8, True),  # interior slot farther from the perimeter
        (102.35, 104.7, 2.05, 1.85, False),  # equal slot and perimeter gaps
        (102.35, 103.49, 0.84, 1.85, False),  # closer slot, failing perimeter
    ],
)
def test_finished_width_keeps_the_interior_slot_distinct_at_the_upper_width(
    tmp_path, monkeypatch, track_x, slot_left_x, artwork, contracted, passes
):
    from tests.creepage.fixtures import board_routed_edge_source

    stub_kicad(monkeypatch)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_routed_edge_source(track_x=track_x, slot_left_x=slot_left_x))
    from kicad_tools.creepage.finished_width import screen

    receipt = screen(
        board, "jlcpcb", None, {"run": _HV_STATE}, [["SRC", _EDGE]], allow_default_rules=True
    )
    row = _edge_row(receipt, "upper")
    # The artwork row names the nearer contour (the slot when it is closer);
    # the contracted block measures the outer profile alone at x = 100.2.
    assert (row["clearance_mm"], row["witness"]["external_perimeter_clearance_mm"]) == (
        artwork,
        10.0 if track_x == 110.3 else 2.05,
    )
    block = row["contracted_perimeter"]
    assert (block["clearance_mm"], block["creepage_mm"]) == (contracted, contracted)
    assert block["pass"] is passes
    assert block["margin_mm"] == pytest.approx(contracted - 2.0)
    assert block["witness"]["point_b_mm"][0] == 0.2  # board-relative: x = 100.2 on the sheet
    assert row["pass"] is (artwork >= 2.0 and passes)
    assert receipt["passed"] is (artwork >= 2.0 and passes)


# --- Custom-rule compilation probe (Issue #11448) --------------------------------

_CLEARANCE_DRU = (
    '(version 1)\n(rule "Independent clearance"\n'
    "  (condition \"A.NetName == 'SIG1' && B.NetName == 'SIG2'\")\n"
    "  (constraint clearance (min 1.60mm)))\n"
)
_BAD_PROPERTY_RULE = (
    '(rule "Bad property"\n'
    "  (condition \"B.Type == 'Track' && B.Track_Width > 2.0mm\")\n"
    "  (constraint clearance (min 2.0mm)))\n"
)


def clearance_rule_board():
    """The issue's SIG1/SIG2 fixture: two 0.30 mm F.Cu tracks 1.00 mm apart on test pads."""
    items = []
    for net, name in ((1, "SIG1"), (2, "SIG2")):
        y = 20 + net - 1
        for i, x in enumerate((10, 24)):
            items.append(
                f'(footprint "TestPoint" (layer "F.Cu") (at {x} {y}) '
                f'(uuid "{UUID(int=0x500 + net * 10 + i)}") '
                f'(property "Reference" "TP{net}{i}" (at 0 0) (layer "F.Fab")) '
                f'(pad "1" smd circle (at 0 0) (size 0.48 0.48) (layers "F.Cu" "F.Mask") '
                f'(net {net} "{name}") (uuid "{UUID(int=0x600 + net * 10 + i)}")))'
            )
        items.append(
            f'(segment (start 10 {y}) (end 24 {y}) (width 0.30) (layer "F.Cu") (net {net}) '
            f'(uuid "{UUID(int=0x700 + net)}"))'
        )
    return (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "SIG1") (net 2 "SIG2") '
        "(gr_rect (start 5 15) (end 29 26) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(items) + "\n)"
    )


def stub_rule_compilation(monkeypatch, loads, violations=(), probe_failure=None):
    """Stage DRC without kicad-cli, modelling KiCad's silent ``.kicad_dru`` rejection.

    ``loads(rules_text)`` decides, for each run on the canary board, whether the
    fake native rule engine loaded the staged rules; when it did, the canary
    rule's assertion failure is reported.  Other boards get *violations*.  With
    *probe_failure*, every canary-board run fails with that stderr.  Returns
    ``(probe_runs, screen_runs)``, the boards each kind of DRC ran on.
    """
    import contextlib
    from pathlib import Path
    from types import SimpleNamespace

    from kicad_tools.cli import kicad_toolchain, runner
    from kicad_tools.creepage import finished_width

    probe_runs, screen_runs = [], []

    @contextlib.contextmanager
    def toolchain(_roots):
        yield SimpleNamespace(kicad_cli="kicad-cli", version="test")

    def drc(stage, out, **_):
        stage = Path(stage)
        if stage.read_bytes() == finished_width._CANARY_BOARD_BYTES:
            probe_runs.append(stage)
            if probe_failure is not None:
                return SimpleNamespace(success=False, stderr=probe_failure)
            fired = loads(stage.with_suffix(".kicad_dru").read_text())
            canary = (
                [
                    {
                        "type": "assertion_failure",
                        "description": f"Assertion failure (rule '{finished_width._CANARY_RULE}')",
                        "items": [],
                    }
                ]
                if fired
                else []
            )
            out.write_text(
                json.dumps({"violations": canary, "unconnected_items": [], "ignored_checks": []})
            )
            return SimpleNamespace(success=True)
        screen_runs.append(stage)
        out.write_text(
            json.dumps(
                {"violations": list(violations), "unconnected_items": [], "ignored_checks": []}
            )
        )
        return SimpleNamespace(success=True)

    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", toolchain)
    monkeypatch.setattr(runner, "run_drc", drc)
    return probe_runs, screen_runs


def _screen_with_rules(tmp_path, monkeypatch, dru, loads):
    from kicad_tools.creepage.finished_width import screen

    runs = stub_rule_compilation(monkeypatch, loads)
    (tmp_path / "board.kicad_pcb").write_text(board_text())
    (tmp_path / "board.kicad_pro").write_text("{}")
    (tmp_path / "board.kicad_dru").write_bytes(dru.encode())
    receipt = screen(tmp_path / "board.kicad_pcb", "jlcpcb", None, {}, [], allow_default_rules=True)
    return receipt, runs


def test_discarded_dru_fails_every_case_and_names_the_rejected_rule(tmp_path, monkeypatch):
    receipt, (probes, screened) = _screen_with_rules(
        tmp_path,
        monkeypatch,
        _CLEARANCE_DRU + _BAD_PROPERTY_RULE,
        lambda text: "Track_Width" not in text,
    )
    dru = tmp_path / "board.kicad_dru"
    rules = receipt["custom_rules"]
    assert rules == {
        "status": "failed",
        "file": str(dru),
        "sha256": hashlib.sha256(dru.read_bytes()).hexdigest(),
        "error": (
            "KiCad discarded board.kicad_dru without loading any of its custom rules "
            "(rule 'Bad property' does not compile), so only the .kicad_pro rules applied"
        ),
    }
    assert rules["sha256"] == receipt["rule_context_sha256"][str(dru)]
    assert receipt["passed"] is False
    assert [stage.parent.name for stage in screened] == ["nominal", "upper"]
    for case in ("nominal", "upper"):
        physical = receipt["cases"][case]["physical"]
        assert receipt["cases"][case]["passed"] is False
        assert physical["passed"] is False
        assert physical["findings"] == []
        assert physical["custom_rules_error"] == rules["error"]
    assert "custom_rules" in receipt["model"]["physical_scope"]
    assert 2 <= len(probes) <= 4


def test_compiled_dru_is_recorded_and_the_screen_is_unchanged(tmp_path, monkeypatch):
    receipt, (probes, screened) = _screen_with_rules(
        tmp_path, monkeypatch, _CLEARANCE_DRU, lambda text: True
    )
    dru = tmp_path / "board.kicad_dru"
    assert receipt["custom_rules"] == {
        "status": "compiled",
        "file": str(dru),
        "sha256": hashlib.sha256(dru.read_bytes()).hexdigest(),
    }
    assert receipt["passed"] is True
    assert len(probes) == 1
    assert [stage.parent.name for stage in screened] == ["nominal", "upper"]
    assert all(
        "custom_rules_error" not in receipt["cases"][case]["physical"]
        for case in ("nominal", "upper")
    )


def test_no_staged_dru_runs_no_probe(tmp_path, monkeypatch):
    from kicad_tools.creepage.finished_width import screen

    probes, screened = stub_rule_compilation(monkeypatch, lambda text: False)
    (tmp_path / "board.kicad_pcb").write_text(board_text())
    (tmp_path / "board.kicad_pro").write_text("{}")
    receipt = screen(tmp_path / "board.kicad_pcb", "jlcpcb", None, {}, [])
    assert receipt["custom_rules"] == {"status": "not_supplied"}
    assert receipt["passed"] is True
    assert probes == []
    assert [stage.parent.name for stage in screened] == ["nominal", "upper"]


@pytest.mark.parametrize(
    ("dru", "loads", "finding"),
    [
        (
            "\ufeff" + _CLEARANCE_DRU,
            lambda text: not text.startswith("\ufeff"),
            "it starts with a UTF-8 byte-order mark",
        ),
        (
            _CLEARANCE_DRU.replace("(version 1)\n", ""),
            lambda text: "(version" in text,
            "it has no (version N) header",
        ),
        (
            _CLEARANCE_DRU + '; a note\n(rule "C" (constraint clearance (min 0.3mm)))\n',
            lambda text: ";" not in text,
            "line 5: ';' comment",
        ),
        (
            _CLEARANCE_DRU
            + '(rule "C" (condition "A.NetName =~ /x/") (constraint clearance (min 1mm)))\n',
            lambda text: "=~" not in text,
            "line 5: '=~ /regex/' condition",
        ),
        (
            _CLEARANCE_DRU
            + '(rule "C" (condition "A.NetName == \'x\'") (constraint clearance (min 1mm))\n',
            lambda text: text.count("(") == text.count(")"),
            "it does not parse",
        ),
        (
            _CLEARANCE_DRU + '(rule "C" (constraint bogus (min 1mm)))\n',
            lambda text: "bogus" not in text,
            "rule 'C' has an unknown constraint 'bogus'",
        ),
        (
            _CLEARANCE_DRU + '(rule "C" (constraint clearance (min 1mm)) (severity whatever))\n',
            lambda text: "whatever" not in text,
            "rule 'C' has an unknown severity 'whatever'",
        ),
    ],
    ids=[
        "bom",
        "no-version",
        "semicolon-comment",
        "regex-condition",
        "syntax-error",
        "unknown-constraint",
        "unknown-severity",
    ],
)
def test_statically_diagnosable_rejection_names_the_finding_without_bisecting(
    tmp_path, monkeypatch, dru, loads, finding
):
    receipt, (probes, _) = _screen_with_rules(tmp_path, monkeypatch, dru, loads)
    rules = receipt["custom_rules"]
    assert rules["status"] == "failed"
    assert rules["error"].startswith(
        "KiCad discarded board.kicad_dru without loading any of its custom rules ("
    )
    assert finding in rules["error"]
    assert len(probes) == 1
    assert receipt["passed"] is False


def test_rejected_rule_is_bisected_out_of_a_long_file_within_the_probe_cap(tmp_path, monkeypatch):
    from kicad_tools.creepage import finished_width

    filler = "".join(
        f'(rule "R{i}" (condition "A.NetName == \'n{i}\'") '
        f"(constraint clearance (min 0.{i % 9 + 1}mm)))\n"
        for i in range(24)
    )
    receipt, (probes, _) = _screen_with_rules(
        tmp_path,
        monkeypatch,
        "(version 1)\n" + filler + _BAD_PROPERTY_RULE,
        lambda text: "Track_Width" not in text,
    )
    assert receipt["custom_rules"]["status"] == "failed"
    assert "(rule 'Bad property' does not compile)" in receipt["custom_rules"]["error"]
    assert 5 <= len(probes) <= finished_width._ISOLATION_PROBE_CAP


@pytest.mark.parametrize(
    ("dru", "loads"),
    [
        (
            '(rule "L" (constraint clearance (min 0.3mm)))\n(version 1)\n',
            lambda text: text.startswith("(version"),
        ),
        (_CLEARANCE_DRU + _BAD_PROPERTY_RULE, lambda text: text.count("(rule") < 3),
    ],
    ids=["misplaced-version-header", "rules-rejected-only-together"],
)
def test_rejection_no_single_rule_explains_is_reported_without_a_rule_name(
    tmp_path, monkeypatch, dru, loads
):
    receipt, (probes, _) = _screen_with_rules(tmp_path, monkeypatch, dru, loads)
    rules = receipt["custom_rules"]
    assert rules["status"] == "failed"
    assert "(no single rule could be isolated as the cause)" in rules["error"]
    assert receipt["passed"] is False
    assert receipt["cases"]["upper"]["physical"]["passed"] is False
    assert len(probes) <= 5


def test_isolation_stops_at_the_probe_cap_on_an_unnarrowable_file(tmp_path, monkeypatch):
    from kicad_tools.creepage import finished_width

    filler = "".join(
        f'(rule "R{i}" (condition "A.NetName == \'n{i}\'") (constraint clearance (min 0.3mm)))\n'
        for i in range(2000)
    )
    receipt, (probes, _) = _screen_with_rules(
        tmp_path,
        monkeypatch,
        "(version 1)\n" + filler + _BAD_PROPERTY_RULE,
        lambda text: "Track_Width" not in text,
    )
    assert receipt["custom_rules"]["status"] == "failed"
    assert "(no single rule could be isolated as the cause)" in receipt["custom_rules"]["error"]
    assert len(probes) == finished_width._ISOLATION_PROBE_CAP


def test_probe_that_cannot_run_fails_closed_and_keeps_the_native_screen(tmp_path, monkeypatch):
    from kicad_tools.creepage.finished_width import screen

    probes, screened = stub_rule_compilation(
        monkeypatch, lambda text: True, probe_failure="docker: daemon is not running"
    )
    (tmp_path / "board.kicad_pcb").write_text(board_text())
    (tmp_path / "board.kicad_dru").write_text(_CLEARANCE_DRU)
    receipt = screen(tmp_path / "board.kicad_pcb", "jlcpcb", None, {}, [], allow_default_rules=True)
    assert receipt["custom_rules"] == {
        "status": "failed",
        "file": str(tmp_path / "board.kicad_dru"),
        "sha256": hashlib.sha256(_CLEARANCE_DRU.encode()).hexdigest(),
        "error": "the compile probe could not run: docker: daemon is not running",
    }
    assert receipt["passed"] is False
    assert len(probes) == 1
    assert [stage.parent.name for stage in screened] == ["nominal", "upper"]


def test_physical_fails_closed_on_a_custom_rules_error(tmp_path):
    from kicad_tools.creepage.finished_width import _physical
    from kicad_tools.schema.pcb import PCB

    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    clean = {"violations": [], "unconnected_items": [], "ignored_checks": []}
    assert _physical(clean, PCB.load(board))["passed"]
    gated = _physical(clean, PCB.load(board), custom_rules_error="KiCad discarded x")
    assert gated["passed"] is False
    assert gated["custom_rules_error"] == "KiCad discarded x"


def test_cli_exits_one_when_kicad_discarded_the_staged_dru(tmp_path, monkeypatch, capsys):
    from kicad_tools.cli import main

    stub_rule_compilation(monkeypatch, lambda text: "Track_Width" not in text)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(board_text())
    board.with_suffix(".kicad_dru").write_text(_CLEARANCE_DRU + _BAD_PROPERTY_RULE)
    rc = main(["finished-width", str(board), "--allow-default-rules"])
    output = capsys.readouterr()
    assert rc == 1, output.stderr
    data = json.loads(output.out)
    assert data["passed"] is False
    assert data["custom_rules"]["status"] == "failed"
    assert "rule 'Bad property'" in data["custom_rules"]["error"]


@pytest.mark.parametrize(
    ("dru", "compiled"),
    [(_CLEARANCE_DRU, True), (_CLEARANCE_DRU + _BAD_PROPERTY_RULE, False)],
    ids=["valid-control", "bad-property"],
)
def test_native_custom_rule_compile_probe_gates_the_clearance_screen(
    dru, compiled, tmp_path, capsys
):
    from kicad_tools.cli import main
    from kicad_tools.cli.kicad_toolchain import (
        PINNED_KICAD_VERSION,
        docker_fallback_enabled,
        version_number,
    )
    from kicad_tools.cli.runner import get_kicad_version

    if (
        not docker_fallback_enabled()
        and version_number(get_kicad_version()) != PINNED_KICAD_VERSION
    ):
        pytest.skip("native comparison requires the pinned KiCad release")
    board = tmp_path / "sample.kicad_pcb"
    board.write_text(clearance_rule_board())
    project = tmp_path / "sample.kicad_pro"
    project.write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.15}}}})
    )
    project.with_suffix(".kicad_dru").write_text(dru)
    inputs = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    rc = main(["finished-width", str(board), "--project", str(project), "--mfr", "jlcpcb"])
    output = capsys.readouterr()
    data = json.loads(output.out)
    rules = data["custom_rules"]
    assert rules["file"] == str(project.with_suffix(".kicad_dru"))
    assert rules["sha256"] == hashlib.sha256(dru.encode()).hexdigest()
    assert rc == 1, output.stderr
    assert data["passed"] is False
    nominal, upper = data["cases"]["nominal"], data["cases"]["upper"]
    if compiled:
        assert rules == {
            "status": "compiled",
            "file": str(project.with_suffix(".kicad_dru")),
            "sha256": hashlib.sha256(dru.encode()).hexdigest(),
        }
        for case, track_gap in ((nominal, 0.70), (upper, 0.64)):
            findings = case["physical"]["findings"]
            assert case["passed"] is False
            assert {f["type"] for f in findings} == {"clearance"}
            assert {f["required_clearance_mm"] for f in findings} == {1.6}
            assert any(f["measured_gap_mm"] == pytest.approx(track_gap) for f in findings)
            assert all("rule 'Independent clearance'" in f["description"] for f in findings)
            assert "custom_rules_error" not in case["physical"]
    else:
        assert rules["status"] == "failed"
        assert "(rule 'Bad property' does not compile)" in rules["error"]
        assert "sample.kicad_dru" in rules["error"]
        for case in (nominal, upper):
            assert case["passed"] is False
            assert case["physical"]["passed"] is False
            assert case["physical"]["findings"] == []
            assert case["physical"]["custom_rules_error"] == rules["error"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == inputs
