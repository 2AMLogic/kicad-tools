"""Upper etch tolerance about the artwork centerlines (Issue #10809)."""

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
