"""Finished-width review re-resolves declared current paths on each geometry (Issue #10913).

``path_ampacity`` derates width after resolving the authored board once, and the
finished-width screen ran native DRC and the voltage census on a widened board.
Neither answered whether a same-net tap still meets a wide rail at the same
places across etch limits. The screen now stages a lower geometry next to the
nominal and upper ones and re-resolves every declared current path on each.

The fixture is the issue's motif: a 4.50 mm rail plated to B.Cu at its far end,
and a 0.50 mm tap that leaves the rail at its head and runs parallel to it
before dropping to two clamp pads. With the rail and tap centrelines 2.25 mm
apart the parallel run has a 0.25 mm gap at -20 %, a 0.25 mm overlap at
nominal and a 0.75 mm overlap at +20 %: the extremes resolve every path, the
nominal artwork proves none. At a 3.45 mm pitch (1.45 / 0.95 / 0.45 mm gaps)
every path resolves at all three widths. The flip comes from the physical
copper bond between the parallel runs, which the resolver judges on its own,
so the fixture holds with or without the plated rail-pair recognition of
PR #10890.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.creepage.finished_width import (
    _lower_binding,
    narrow_tracks,
    screen,
    widen_tracks,
)
from kicad_tools.manufacturers import TraceWidthTolerance, get_profile
from kicad_tools.router.current_paths import (
    CurrentPathSpec,
    PathEndpoint,
    TraceWidthToleranceOverrides,
)
from kicad_tools.schema.pcb import PCB

NET = "CLAMP"
RAIL_MM = 4.5
TAP_MM = 0.5
#: 0.25 mm gap / 0.25 mm overlap / 0.75 mm overlap at -20 % / nominal / +20 %.
FAIL_PITCH_MM = 2.25
#: 1.45 / 0.95 / 0.45 mm gaps: the issue's passing control.
WIDE_PITCH_MM = 3.45
GEOMETRIES = ("lower", "nominal", "upper")
PATHS = (("CLAMP_A", "J4"), ("CLAMP_B", "J5"), ("SERIES", "J2"))
PAGE = "https://jlcpcb.com/capabilities/pcb-capabilities/"
RETRIEVED = "2026-11-29"
NO_MODEL = {
    "varied": "Finished width of routed segments and arcs about their authored centerlines, rounded upward to 1 nm.",
    "fixed": "Pads, vias, copper graphics, saved zone fills and mask apertures retain their artwork geometry.",
    "physical_scope": "Copper shorts and spacing under KiCad project rules and exclusions. A staged .kicad_dru is screened only after KiCad's native rule engine is verified to load it; one KiCad discards fails the screen (custom_rules) instead of leaving the .kicad_pro rules to screen alone. Opens, mask bridges and native dangling-via observations are reported separately. The absence of a via warning alone does not establish a layer connection. Negative signed track gaps measure straight-track overlap. Each case's copper_gap block censuses the open slits on the unioned per-layer copper with check_physical_copper_gap, net-independent and including zone fills, scanned below scan_threshold_mm, the larger of the two order thresholds. artwork_gap measures the nominal artwork against min_artwork_gap_mm, the fabricator's submitted-artwork minimum, and gates the nominal case only. finished_gap_observed lists upper-case same-net gaps below that artwork minimum and never gates. finished_gap_requirement measures the upper geometry against min_finished_gap_mm, an independently confirmed minimum finished gap, and gates the upper case only. Both thresholds are order fields sharing the order's provenance; without them copper_gap is not_supplied.",
    "voltage_scope": "Selected conductor pairs in each declared state, using the creepage census surface and cross-face model.",
    "outside_scope": [
        "pad etch",
        "copper plating",
        "mask registration",
        "lower-width ampacity",
        "a finished-gap contract inferred from the submitted-artwork minimum",
    ],
}


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _pad(ref: str, x: float, y: float, n: int, *, smd: bool = False) -> str:
    kind, layers = (
        ("smd", '(layers "F.Cu" "F.Mask")')
        if smd
        else ("thru_hole", '(drill 0.5) (layers "*.Cu" "*.Mask")')
    )
    size = 0.8 if smd else 1.0
    return (
        f'(footprint "Pad" (layer "F.Cu") (at {x} {y}) (uuid "{_uuid(n)}") '
        f'(property "Reference" "{ref}" (at 0 0) (layer "F.Fab")) '
        f'(pad "1" {kind} circle (at 0 0) (size {size} {size}) {layers} '
        f'(net 1 "{NET}") (uuid "{_uuid(n + 500)}")))'
    )


def _track(x1: float, y1: float, x2: float, y2: float, width: float, layer: str, n: int) -> str:
    return (
        f"(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) "
        f'(layer "{layer}") (net 1) (uuid "{_uuid(n)}"))'
    )


def clamp_board(pitch: float = FAIL_PITCH_MM, *, open_pad: bool = False) -> str:
    """The plated rail, its head tap and the two clamp pads, as authored artwork.

    The rail leaves J1 on F.Cu and is plated to B.Cu through a via at its far
    end. The tap leaves the rail at J1, runs ``pitch`` below its centreline and
    drops to J4 and J5 well clear of the rail's copper at every width.
    """
    run = 50 + pitch
    items = [
        _pad("J1", 20, 50, 1),
        _pad("J2", 95, 20, 2),
        _pad("J4", 60, 56, 4, smd=True),
        _pad("J5", 75, 56, 5, smd=True),
        _track(20, 50, 95, 50, RAIL_MM, "F.Cu", 100),
        f'(via (at 95 50) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "{_uuid(200)}"))',
        _track(95, 50, 95, 20, RAIL_MM, "B.Cu", 101),
        _track(20, 50, 20, run, TAP_MM, "F.Cu", 102),
        _track(20, run, 60, run, TAP_MM, "F.Cu", 103),
        _track(60, run, 60, 56, TAP_MM, "F.Cu", 104),
        _track(60, 56, 75, 56, TAP_MM, "F.Cu", 105),
    ]
    if open_pad:
        items.append(_pad("J9", 40, 70, 9))
    return (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "CLAMP") '
        "(gr_rect (start 0 0) (end 120 80) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(items) + "\n)"
    )


def write_sidecar(
    directory: Path,
    *,
    paths=PATHS,
    trace_classes: dict[str, str] | None = None,
    tolerances: dict | None = None,
) -> Path:
    entries = []
    for name, sink in paths:
        entry = {
            "name": name,
            "net": NET,
            "source": {"ref": "J1", "pad": "1"},
            "sink": {"ref": sink, "pad": "1"},
            "continuous_a": 1.0,
        }
        if trace_classes and name in trace_classes:
            entry["trace_class"] = trace_classes[name]
        entries.append(entry)
    payload = {"paths": entries}
    if tolerances is not None:
        payload["trace_width_tolerance"] = tolerances
    path = directory / "current_paths.json"
    path.write_text(json.dumps(payload))
    return path


def _tolerance(**bound: float) -> TraceWidthTolerance:
    return TraceWidthTolerance(source=PAGE, basis="capability_page", retrieved=RETRIEVED, **bound)


def _order_confirmed(**bound: float) -> TraceWidthTolerance:
    return TraceWidthTolerance(
        source="order 12345", basis="order_confirmed", retrieved=RETRIEVED, **bound
    )


def _process() -> TraceWidthTolerance:
    return get_profile("jlcpcb").get_design_rules(2, 1.0).trace_width_tolerance


def _widths(text: str) -> list[Decimal]:
    return [Decimal(w) for w in re.findall(r'\(width ([\d.]+)\)(?= \(layer "[FB]\.Cu"\))', text)]


def _mm(value: float) -> Decimal:
    return Decimal(str(value))


@pytest.fixture
def native_screen(monkeypatch) -> list[str]:
    """A pinned-toolchain stand-in whose native DRC is clean; records each staged case."""
    from kicad_tools.cli import kicad_toolchain, runner

    staged: list[str] = []

    @contextlib.contextmanager
    def toolchain(_roots):
        yield SimpleNamespace(kicad_cli="kicad-cli", version="test")

    def drc(stage, out, **_):
        staged.append(stage.parent.name)
        out.write_text(
            json.dumps({"violations": [], "unconnected_items": [], "ignored_checks": []})
        )
        return SimpleNamespace(success=True)

    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", toolchain)
    monkeypatch.setattr(runner, "run_drc", drc)
    return staged


def _screen(board: Path, manufacturer: str = "jlc", order: dict | None = None) -> dict:
    return screen(board, manufacturer, order, {}, [], allow_default_rules=True)


@pytest.mark.parametrize("explicit_stack", [False, True])
def test_path_rules_follow_board_copper(tmp_path, native_screen, explicit_stack):
    board = tmp_path / "clamp.kicad_pcb"
    source = clamp_board()
    if explicit_stack:
        source = source.replace(
            '(31 "B.Cu" signal)',
            '(2 "In1.Cu" power) (4 "In2.Cu" power) (31 "B.Cu" signal)',
        ).replace(
            "(setup ",
            '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.070)) '
            '(layer "In1.Cu" (type "copper") (thickness 0.061)) '
            '(layer "In2.Cu" (type "copper") (thickness 0.061)) '
            '(layer "B.Cu" (type "copper") (thickness 0.070))) ',
        )
    board.write_text(source)
    write_sidecar(tmp_path)
    rules = _screen(board, manufacturer="jlcpcb")["current_paths"]["design_rules"]
    assert rules["min_clearance_mm"] == pytest.approx(0.15 if explicit_stack else 0.127)
    assert rules["copper_oz"] == (2.0 if explicit_stack else 1.0)
    assert rules["stackup_outer_oz"] == (2.0 if explicit_stack else None)
    assert rules["stackup_inner_oz"] == (pytest.approx(61 / 35) if explicit_stack else None)


def test_inner_copper_uses_only_its_matching_dfm_entry():
    from kicad_tools.manufacturers import get_profile

    profile = get_profile("jlcpcb")
    ordinary = profile.get_design_rules(4, 1.0)
    heavy_inner = profile.get_design_rules(4, 1.0, inner_copper_oz=61 / 35)
    assert ordinary.trace_width_warning_mm == pytest.approx(0.1524)
    assert heavy_inner.inner_copper_oz == pytest.approx(61 / 35)
    assert heavy_inner.trace_width_warning_mm is None
    assert profile.get_design_rules(4, 1.0) == ordinary


def test_tap_touching_the_rail_only_at_nominal_changes_every_proof(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())
    write_sidecar(tmp_path)
    authored = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    board_uuids = {seg.uuid for seg in PCB.load(board).segments}

    receipt = _screen(board)

    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == authored
    assert receipt["passed"] is False
    assert native_screen == ["nominal", "upper"]
    assert receipt["cases"]["nominal"]["physical"]["passed"]
    listed = {row["path"]: row for row in receipt["differing_proofs"]}
    assert set(listed) == {name for name, _ in PATHS}
    for row in listed.values():
        assert row["severity"] == "warning"
        assert row["geometries"] == {
            "lower": "resolved",
            "nominal": "ambiguous",
            "upper": "resolved",
        }
        assert {"status", "reason", "tracks"} <= set(row["changed"])
        assert "not a current-sharing result" in row["message"]
    assert receipt["cases"]["lower"]["passed"] is False
    assert receipt["cases"]["upper"]["passed"] is False
    assert receipt["cases"]["nominal"]["passed"] is True
    for path in receipt["current_paths"]["paths"]:
        assert (path["source"], path["sink"]) == (
            "J1.1",
            f"{dict(PATHS)[path['name']]}.1",
        )
        assert path["lower_case"] == "lower"
        nominal = path["geometries"]["nominal"]
        assert nominal["status"] == "ambiguous"
        assert "parallel return" in nominal["reason"]
        assert nominal["witness"].startswith(" [witness: segment ")
        assert "loop branches" in nominal["witness"]
        assert set(nominal["tracks"]) <= board_uuids
        for geometry in ("lower", "upper"):
            record = path["geometries"][geometry]
            assert (record["status"], record["reason"], record["witness"]) == ("resolved", "", "")
            assert set(record["tracks"]) <= board_uuids
            assert record["tracks"] != nominal["tracks"]
            assert record["branch_proof"] is None
    clamp_a = {p["name"]: p for p in receipt["current_paths"]["paths"]}["CLAMP_A"]["geometries"]
    # Nominal proves only the drop beyond the parallel run; the tap's neck and
    # the run itself are bypassed through the rail's copper at that width.
    assert clamp_a["nominal"]["tracks"] == [_uuid(104)]
    assert clamp_a["lower"]["tracks"] == [_uuid(102), _uuid(103), _uuid(104)]
    assert clamp_a["upper"]["tracks"] == clamp_a["lower"]["tracks"]
    assert receipt["current_paths"]["summary"] == {
        "lower": {"resolved": 3, "ambiguous": 0, "unresolved": 0},
        "nominal": {"resolved": 0, "ambiguous": 3, "unresolved": 0},
        "upper": {"resolved": 3, "ambiguous": 0, "unresolved": 0},
    }
    assert receipt["current_paths"]["notes"] == []


def test_wider_pitch_control_resolves_every_path_on_every_geometry(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(WIDE_PITCH_MM))
    write_sidecar(tmp_path)

    receipt = _screen(board)

    assert receipt["passed"] is True
    assert receipt["differing_proofs"] == []
    assert all(case["passed"] for case in receipt["cases"].values())
    assert list(receipt["cases"]) == list(GEOMETRIES)
    for path in receipt["current_paths"]["paths"]:
        assert path["changed"] == []
        proofs = {geometry: path["geometries"][geometry] for geometry in GEOMETRIES}
        assert {record["status"] for record in proofs.values()} == {"resolved"}
        assert len({tuple(record["tracks"]) for record in proofs.values()}) == 1
    assert receipt["current_paths"]["summary"]["lower"] == {
        "resolved": 3,
        "ambiguous": 0,
        "unresolved": 0,
    }


def test_lower_geometry_applies_the_tolerance_once_to_authored_widths(tmp_path, native_screen):
    source = clamp_board()
    tolerance = _process()
    lowered = narrow_tracks(source, tolerance)
    assert _widths(source) == [Decimal("4.5"), Decimal("4.5")] + [Decimal("0.5")] * 4
    assert _widths(lowered) == [Decimal("3.6"), Decimal("3.6")] + [Decimal("0.4")] * 4
    # Derating copper that was already widened would apply the tolerance twice.
    assert _widths(narrow_tracks(widen_tracks(source, 20), tolerance))[:1] == [Decimal("4.32")]
    assert _widths(widen_tracks(lowered, 20))[:1] == [Decimal("4.32")]

    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(source)
    write_sidecar(tmp_path)
    receipt = _screen(board)

    assert receipt["cases"]["lower"]["sha256"] == hashlib.sha256(lowered.encode()).hexdigest()
    assert receipt["cases"]["nominal"]["sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert (
        receipt["cases"]["upper"]["sha256"]
        == hashlib.sha256(widen_tracks(source, 20).encode()).hexdigest()
    )
    assert receipt["cases"]["lower"]["lower_bound"] == {
        "tolerance": tolerance.to_dict(),
        "fallback": None,
    }
    for row in receipt["tracks"]:
        nominal = _mm(row["nominal_mm"])
        assert nominal in (Decimal("4.5"), Decimal("0.5"))
        assert _mm(row["lower_mm"]["lower"]) == nominal * Decimal("0.8")
        assert _mm(row["upper_mm"]) == nominal * Decimal("1.2")
    rail, tap = (next(r for r in receipt["tracks"] if r["nominal_mm"] == w) for w in (4.5, 0.5))
    assert _mm(rail["lower_mm"]["lower"]) - _mm(tap["lower_mm"]["lower"]) == Decimal("3.2")


@pytest.mark.parametrize(
    "bound,fallback,expected",
    [
        ({"minus_pct": 20.0}, None, (Decimal("3.6"), Decimal("0.4"))),
        ({"minus_mm": 0.1}, None, (Decimal("4.4"), Decimal("0.4"))),
        # A floor never inflates a narrower track: the tap falls back to the process figure.
        ({"min_finished_width_mm": 4.4}, _process(), (Decimal("4.4"), Decimal("0.4"))),
    ],
)
def test_every_bound_form_reaches_the_lower_geometry(bound, fallback, expected):
    tolerance = _order_confirmed(**bound)
    lowered = _widths(narrow_tracks(clamp_board(), tolerance, fallback))
    assert (lowered[0], lowered[2]) == expected


def test_unprovable_branch_and_open_circuit_stay_apart(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(open_pad=True))
    write_sidecar(tmp_path, paths=(*PATHS, ("OPEN", "J9")))

    receipt = _screen(board)
    paths = {path["name"]: path for path in receipt["current_paths"]["paths"]}

    assert paths["OPEN"]["changed"] == []
    open_statuses = {g: paths["OPEN"]["geometries"][g]["status"] for g in GEOMETRIES}
    assert open_statuses == dict.fromkeys(GEOMETRIES, "unresolved")
    assert "no routed copper touching" in paths["OPEN"]["geometries"]["nominal"]["reason"]
    assert paths["CLAMP_A"]["geometries"]["nominal"]["status"] == "ambiguous"
    assert receipt["current_paths"]["summary"]["nominal"] == {
        "resolved": 0,
        "ambiguous": 3,
        "unresolved": 1,
    }
    assert "OPEN" not in {row["path"] for row in receipt["differing_proofs"]}
    assert receipt["passed"] is False


def test_board_without_current_paths_keeps_the_receipt_as_before(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())

    receipt = _screen(board)

    assert list(receipt) == [
        "board",
        "process",
        "kicad_version",
        "rule_context_sha256",
        "custom_rules",
        "model",
        "tracks",
        "cases",
        "passed",
    ]
    assert receipt["custom_rules"] == {"status": "not_supplied"}
    assert receipt["passed"] is True
    assert list(receipt["cases"]) == ["nominal", "upper"]
    assert receipt["model"] == NO_MODEL
    assert all("lower_mm" not in row for row in receipt["tracks"])
    assert native_screen == ["nominal", "upper"]


def test_fab_without_a_recorded_tolerance_screens_no_lower_geometry(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(WIDE_PITCH_MM))
    write_sidecar(tmp_path)
    order = {
        "manufacturer": "oshpark",
        "plus_pct": 7,
        "source": "order 123",
        "basis": "order_confirmed",
        "retrieved": "2026-11-28",
    }

    receipt = _screen(board, "oshpark", order)

    assert list(receipt["cases"]) == ["nominal", "upper"]
    assert receipt["passed"] is True
    assert receipt["differing_proofs"] == []
    assert all("lower_mm" not in row for row in receipt["tracks"])
    for path in receipt["current_paths"]["paths"]:
        assert path["geometries"]["lower"] is None
        assert (path["lower_case"], path["tolerance"], path["tolerance_source"]) == (
            None,
            None,
            None,
        )
        assert path["changed"] == []
    assert [note["severity"] for note in receipt["current_paths"]["notes"]] == ["warning"] * 3
    assert (
        "unavailable for manufacturer 'oshpark'" in receipt["current_paths"]["notes"][0]["message"]
    )


def test_each_distinct_lower_tolerance_gets_its_own_staged_geometry(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(WIDE_PITCH_MM))
    write_sidecar(
        tmp_path,
        trace_classes={"SERIES": "bar", "CLAMP_A": "undeclared"},
        tolerances={
            "default": {
                "minus_pct": 10.0,
                "source": "s",
                "retrieved": RETRIEVED,
                "basis": "capability_page",
            },
            "trace_classes": {
                "bar": _order_confirmed(minus_mm=0.3).to_dict(),
            },
        },
    )

    receipt = _screen(board)

    assert list(receipt["cases"]) == ["lower", "lower_2", "nominal", "upper"]
    assert receipt["cases"]["lower"]["lower_bound"]["tolerance"]["minus_pct"] == 10.0
    assert receipt["cases"]["lower_2"]["lower_bound"]["tolerance"]["minus_mm"] == 0.3
    paths = {path["name"]: path for path in receipt["current_paths"]["paths"]}
    assert {name: path["lower_case"] for name, path in paths.items()} == {
        "CLAMP_A": "lower",
        "CLAMP_B": "lower",
        "SERIES": "lower_2",
    }
    assert paths["SERIES"]["tolerance_source"] == "trace_class"
    assert paths["CLAMP_A"]["tolerance_source"] == "order_default"
    assert paths["CLAMP_B"]["tolerance_source"] == "order_default"
    rail = next(row for row in receipt["tracks"] if row["nominal_mm"] == 4.5)
    tap = next(row for row in receipt["tracks"] if row["nominal_mm"] == 0.5)
    assert _mm(rail["lower_mm"]["lower"]) == Decimal("4.5") * Decimal("0.9")
    assert _mm(rail["lower_mm"]["lower_2"]) == Decimal("4.2")
    assert _mm(tap["lower_mm"]["lower"]) == Decimal("0.5") * Decimal("0.9")
    assert _mm(tap["lower_mm"]["lower_2"]) == Decimal("0.2")
    assert [(note["path"], note["severity"]) for note in receipt["current_paths"]["notes"]] == [
        ("CLAMP_A", "error")
    ]
    assert receipt["passed"] is True


def test_only_the_lower_case_with_a_different_proof_fails(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(FAIL_PITCH_MM))
    write_sidecar(
        tmp_path,
        trace_classes={"SERIES": "bar"},
        tolerances={
            "default": _order_confirmed(minus_pct=0.01).to_dict(),
            "trace_classes": {"bar": _order_confirmed(minus_pct=20.0).to_dict()},
        },
    )

    receipt = _screen(board)

    assert receipt["passed"] is False
    assert receipt["cases"]["lower"]["passed"] is True
    assert receipt["cases"]["lower_2"]["passed"] is False
    series = next(row for row in receipt["differing_proofs"] if row["path"] == "SERIES")
    assert series["geometries"] == {
        "lower_2": "resolved",
        "nominal": "ambiguous",
        "upper": "resolved",
    }
    assert "lower_2: resolved" in series["message"]


def test_absolute_upper_allowance_keeps_the_lower_path_geometry(
    tmp_path, native_screen, monkeypatch
):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board(WIDE_PITCH_MM))
    write_sidecar(tmp_path)
    profile_bound = dataclasses.replace(_process(), plus_mm=0.125)
    monkeypatch.setattr(
        "kicad_tools.creepage.finished_width.load_trace_width_tolerance", lambda _: profile_bound
    )

    receipt = _screen(board)

    rail = next(row for row in receipt["tracks"] if row["nominal_mm"] == RAIL_MM)
    assert receipt["process"]["plus_mm"] == 0.125
    assert rail["upper_mm"] == 4.625
    assert rail["lower_mm"] == {"lower": 3.6}
    assert receipt["passed"] is True


@pytest.mark.parametrize("loss", [0.4999999, 0.5, 0.6])
def test_lower_bound_that_leaves_no_plottable_track_refuses_the_screen(
    tmp_path, native_screen, capsys, loss
):
    from kicad_tools.cli import main

    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())
    write_sidecar(tmp_path, tolerances={"default": _order_confirmed(minus_mm=loss).to_dict()})
    assert main(["finished-width", str(board), "--allow-default-rules"]) == 2
    assert "0.5 mm" in capsys.readouterr().err
    assert native_screen == []


def test_malformed_sidecar_is_a_declaration_error(tmp_path, native_screen, capsys):
    from kicad_tools.cli import main

    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())
    (tmp_path / "current_paths.json").write_text('{"paths": [{"name": "X"}]}')
    assert main(["finished-width", str(board), "--allow-default-rules"]) == 2
    assert "current-paths sidecar" in capsys.readouterr().err
    assert native_screen == []


def test_cli_exit_codes_follow_the_differing_proofs(tmp_path, native_screen, capsys):
    from kicad_tools.cli import main

    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())
    write_sidecar(tmp_path)
    assert main(["finished-width", str(board), "--allow-default-rules"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [row["path"] for row in data["differing_proofs"]] == [name for name, _ in PATHS]
    assert data["passed"] is False

    board.write_text(clamp_board(WIDE_PITCH_MM))
    assert main(["finished-width", str(board), "--allow-default-rules"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["differing_proofs"] == [] and data["passed"] is True


@pytest.mark.parametrize(("pitch", "exit_code"), [(WIDE_PITCH_MM, 0), (FAIL_PITCH_MM, 1)])
def test_cli_retains_exact_upper_board(tmp_path, native_screen, capsys, pitch, exit_code):
    from hashlib import sha256

    from kicad_tools.cli import main

    board = tmp_path / "clamp.kicad_pcb"
    source = clamp_board(pitch).encode()
    board.write_bytes(source)
    write_sidecar(tmp_path)
    output = tmp_path / "upper.kicad_pcb"
    cmd = ["finished-width", str(board), "--allow-default-rules", "--upper-board"]
    assert main([*cmd, str(output)]) == exit_code
    upper = json.loads(capsys.readouterr().out)["cases"]["upper"]
    assert sha256(output.read_bytes()).hexdigest() == upper["sha256"]
    assert output.read_bytes() != source
    output.write_bytes(b"existing board")
    assert main([*cmd, str(output)]) == 2
    assert output.read_bytes() == b"existing board"
    assert main([*cmd, str(board)]) == 2
    assert board.read_bytes() == source


@pytest.mark.parametrize(
    "trace_class,default,classes,process,source,fallback_source",
    [
        ("bar", None, {"bar": "class"}, "process", "trace_class", "manufacturer_profile"),
        ("bar", "order", {"bar": "class"}, "process", "trace_class", "order_default"),
        ("bar", "order", {}, "process", "order_default", "manufacturer_profile"),
        ("bar", None, {}, "process", "manufacturer_profile", None),
        (None, "order", {}, "process", "order_default", "manufacturer_profile"),
        (None, None, {}, "process", "manufacturer_profile", None),
        (None, None, {}, None, None, None),
        ("bar", None, {}, None, None, None),
    ],
)
def test_lower_bound_resolution_is_path_ampacity_s(
    trace_class, default, classes, process, source, fallback_source
):
    """``_lower_binding`` resolves exactly as ``PathAmpacityRule._resolve_tolerance``."""
    from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
    from kicad_tools.validate.violations import DRCResults

    figures = {
        "class": _order_confirmed(minus_pct=1.0),
        "order": _tolerance(minus_pct=15.0),
        "process": _process(),
    }
    overrides = (
        TraceWidthToleranceOverrides(
            default=figures.get(default) if default else None,
            trace_classes={name: figures[key] for name, key in classes.items()},
        )
        if default or classes
        else None
    )
    process_tolerance = figures.get(process) if process else None
    spec = CurrentPathSpec(
        name="P",
        net_name=NET,
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=1.0,
        trace_class=trace_class,
    )
    design_rules = dataclasses.replace(
        get_profile("jlcpcb").get_design_rules(2, 1.0), trace_width_tolerance=process_tolerance
    )
    rule = PathAmpacityRule([spec], trace_width_tolerances=overrides, manufacturer_id="jlcpcb")
    results = DRCResults(rules_checked=1)

    tolerance, fallback, origin, note = _lower_binding(spec, overrides, process_tolerance, "jlcpcb")

    binding = rule._resolve_tolerance(spec, design_rules, results)
    assert (tolerance, fallback, origin) == (binding.tolerance, binding.fallback, binding.source)
    assert binding.fallback_source == fallback_source
    assert origin == source
    assert (note is not None) == bool(results.violations)


def _stacked_board(inner_layers: int, outer_mm: float) -> str:
    """The clamp board with ``inner_layers`` inner coppers and an explicit stackup."""
    names = [f"In{n}.Cu" for n in range(1, inner_layers + 1)]
    layer_defs = "".join(f'({2 * n} "{name}" power) ' for n, name in enumerate(names, 1))
    stack = f'(layer "F.Cu" (type "copper") (thickness {outer_mm})) '
    stack += "".join(f'(layer "{name}" (type "copper") (thickness 0.035)) ' for name in names)
    stack += f'(layer "B.Cu" (type "copper") (thickness {outer_mm}))'
    return (
        clamp_board(WIDE_PITCH_MM)
        .replace('(31 "B.Cu" signal)', f'{layer_defs}(31 "B.Cu" signal)')
        .replace("(setup ", f"(setup (stackup {stack}) ")
    )


@pytest.mark.parametrize(
    ("inner_layers", "outer_mm", "expected_preset", "expected_copper_oz", "expected_clearance_mm"),
    [
        (2, 0.105, "4layer_1oz", 1.0, 0.1016),
        # 0.0175 mm / 0.035 is an exact 0.5 oz: rounded half-up to the 1 oz
        # preset, which a 0.5 oz stack does not match (Issue #11138).
        (2, 0.0175, "4layer_1oz", 1.0, 0.1016),
        # 0.0525 mm / 0.035 is 1.4999999999999998 oz: rounded half-up to the
        # 2 oz preset's floors, as an exact 1.5 oz already was (Issue #11138).
        (2, 0.0525, "4layer_2oz", 2.0, 0.15),
        (6, 0.035, "2layer_1oz", 1.0, 0.127),
    ],
    ids=["3oz", "half_oz", "one_and_half_oz", "8layer"],
)
@pytest.mark.parametrize("sidecar_tolerance", [False, True])
def test_unmatched_stack_inherits_no_profile_tolerance(
    tmp_path,
    native_screen,
    inner_layers,
    outer_mm,
    expected_preset,
    expected_copper_oz,
    expected_clearance_mm,
    sidecar_tolerance,
):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(_stacked_board(inner_layers, outer_mm))
    override = {"default": {"plus_pct": 3, "minus_pct": 4, **_sidecar_meta()}}
    write_sidecar(tmp_path, tolerances=override if sidecar_tolerance else None)

    current = _screen(board, manufacturer="jlcpcb")["current_paths"]

    rules = current["design_rules"]
    assert rules["stack_resolution"] == "unmatched"
    assert rules["copper_oz"] == pytest.approx(expected_copper_oz)
    assert rules["min_clearance_mm"] == pytest.approx(expected_clearance_mm)
    messages = [note["message"] for note in current["notes"]]
    unmatched_warnings = [
        note["message"]
        for note in current["notes"]
        if note["severity"] == "warning" and "no matching 'jlcpcb' profile entry" in note["message"]
    ]
    assert len(unmatched_warnings) == 1
    warning = unmatched_warnings[0]
    assert "nearest" not in warning.lower()
    assert f"fallback {expected_preset!r} preset" in warning
    assert f"({rules['min_clearance_mm']:.4f} mm min clearance)" in warning
    assert f"({rules['layers']} layers, " in warning
    sources = {path["tolerance_source"] for path in current["paths"]}
    if sidecar_tolerance:
        assert sources == {"order_default"}
    else:
        assert sources == {None}
        assert any("tolerance data is unavailable" in m for m in messages)


def test_cli_unmatched_stack_receipt_names_selected_preset_and_clearance(
    tmp_path, native_screen, capsys
):
    """Public ``kct finished-width`` pins unmatched warning text to the selected rules."""
    from kicad_tools.cli import main

    # 4-layer 3 oz control: JLCPCB falls back to the 1 oz (0.1016 mm) preset, not 2 oz (0.1500 mm).
    three_oz_dir = tmp_path / "three_oz"
    three_oz_dir.mkdir()
    three_oz_board = three_oz_dir / "clamp.kicad_pcb"
    three_oz_board.write_text(_stacked_board(2, 0.105))
    write_sidecar(three_oz_dir)

    assert (
        main(["finished-width", str(three_oz_board), "--mfr", "jlcpcb", "--allow-default-rules"])
        == 0
    )
    three_oz_current = json.loads(capsys.readouterr().out)["current_paths"]
    three_oz_rules = three_oz_current["design_rules"]
    assert three_oz_rules["layers"] == 4
    assert three_oz_rules["stack_resolution"] == "unmatched"
    assert three_oz_rules["copper_oz"] == pytest.approx(1.0)
    assert three_oz_rules["stackup_outer_oz"] == pytest.approx(3.0)
    assert three_oz_rules["min_clearance_mm"] == pytest.approx(0.1016)
    three_oz_warning = three_oz_current["notes"][0]
    assert three_oz_warning["severity"] == "warning"
    assert "nearest" not in three_oz_warning["message"].lower()
    assert "fallback '4layer_1oz' preset (0.1016 mm min clearance)" in three_oz_warning["message"]
    assert (
        f"({three_oz_rules['layers']} layers, "
        f"{three_oz_rules['stackup_outer_oz']:g} oz outer copper)" in three_oz_warning["message"]
    )
    assert {p["tolerance_source"] for p in three_oz_current["paths"]} == {None}

    # 4-layer 1.5 oz with a sidecar override: keeps the order override and names
    # the 2 oz fallback (0.0525 mm / 0.035 rounds half-up, Issue #11138).
    override_dir = tmp_path / "one_and_half_oz_override"
    override_dir.mkdir()
    override_board = override_dir / "clamp.kicad_pcb"
    override_board.write_text(_stacked_board(2, 0.0525))
    write_sidecar(
        override_dir,
        tolerances={"default": {"plus_pct": 3, "minus_pct": 4, **_sidecar_meta()}},
    )

    assert (
        main(["finished-width", str(override_board), "--mfr", "jlcpcb", "--allow-default-rules"])
        == 0
    )
    override_current = json.loads(capsys.readouterr().out)["current_paths"]
    assert override_current["design_rules"]["stack_resolution"] == "unmatched"
    assert override_current["design_rules"]["copper_oz"] == pytest.approx(2.0)
    assert override_current["design_rules"]["min_clearance_mm"] == pytest.approx(0.15)
    assert len(override_current["notes"]) == 1
    assert "nearest" not in override_current["notes"][0]["message"].lower()
    assert (
        "fallback '4layer_2oz' preset (0.1500 mm min clearance)"
        in override_current["notes"][0]["message"]
    )
    assert {p["tolerance_source"] for p in override_current["paths"]} == {"order_default"}

    # Matched 4-layer 2 oz control: selects 2 oz (0.15 mm) with no unmatched warning.
    two_oz_dir = tmp_path / "two_oz"
    two_oz_dir.mkdir()
    two_oz_board = two_oz_dir / "clamp.kicad_pcb"
    two_oz_board.write_text(_stacked_board(2, 0.070))
    write_sidecar(two_oz_dir)

    assert (
        main(["finished-width", str(two_oz_board), "--mfr", "jlcpcb", "--allow-default-rules"]) == 0
    )
    two_oz_current = json.loads(capsys.readouterr().out)["current_paths"]
    assert two_oz_current["design_rules"]["stack_resolution"] == "declared"
    assert two_oz_current["design_rules"]["copper_oz"] == pytest.approx(2.0)
    assert two_oz_current["design_rules"]["min_clearance_mm"] == pytest.approx(0.15)
    assert two_oz_current["notes"] == []
    assert {p["tolerance_source"] for p in two_oz_current["paths"]} == {"manufacturer_profile"}

    # Unmatched 8-layer 1 oz control: JLCPCB falls back to 2-layer 1 oz (0.1270 mm).
    eight_layer_dir = tmp_path / "eight_layer"
    eight_layer_dir.mkdir()
    eight_layer_board = eight_layer_dir / "clamp.kicad_pcb"
    eight_layer_board.write_text(_stacked_board(6, 0.035))
    write_sidecar(eight_layer_dir)

    assert (
        main(
            [
                "finished-width",
                str(eight_layer_board),
                "--mfr",
                "jlcpcb",
                "--allow-default-rules",
            ]
        )
        == 0
    )
    eight_current = json.loads(capsys.readouterr().out)["current_paths"]
    assert eight_current["design_rules"]["layers"] == 8
    assert eight_current["design_rules"]["stack_resolution"] == "unmatched"
    assert eight_current["design_rules"]["copper_oz"] == pytest.approx(1.0)
    assert eight_current["design_rules"]["min_clearance_mm"] == pytest.approx(0.127)
    eight_warning = eight_current["notes"][0]["message"]
    assert "nearest" not in eight_warning.lower()
    assert "fallback '2layer_1oz' preset (0.1270 mm min clearance)" in eight_warning
    assert "(8 layers, 1 oz outer copper)" in eight_warning


def test_declared_and_fallback_stacks_keep_the_profile_tolerance(tmp_path, native_screen):
    declared = tmp_path / "declared"
    declared.mkdir()
    (declared / "clamp.kicad_pcb").write_text(_stacked_board(2, 0.035))
    write_sidecar(declared)
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    (fallback / "clamp.kicad_pcb").write_text(clamp_board(WIDE_PITCH_MM))
    write_sidecar(fallback)

    for directory, label in ((declared, "declared"), (fallback, "fallback")):
        current = _screen(directory / "clamp.kicad_pcb", manufacturer="jlcpcb")["current_paths"]
        assert current["design_rules"]["stack_resolution"] == label
        assert {p["tolerance_source"] for p in current["paths"]} == {"manufacturer_profile"}
        assert current["notes"] == []


def _sidecar_meta() -> dict:
    return {"source": "order 12345", "basis": "order_confirmed", "retrieved": RETRIEVED}


#: The round-PTH negative control of Issue #11457: J2's centre sits this far
#: beyond the end of the single B.Cu track bonded to it.
BARREL_SHORT_MM = 2.286154
BARREL_ORIGIN = (48.5, 55.0)


def barrel_board(width: float = 6.850, *, origin: tuple[float, float] = (0.0, 0.0)) -> str:
    """Two 3.00 mm circular PTH lands with 2.20 mm drills, 20 mm apart, on one B.Cu track.

    The track stops 2.286154 mm short of J2's centre. Its end cap surrounds
    J2's whole barrel at 6.850 mm (margin +0.038846 mm) and only part of it at
    5.480 mm (margin -0.646154 mm), which is that width's -20 % lower geometry.
    """
    ox, oy = origin

    def pad(ref: str, x: float, n: int) -> str:
        return (
            f'(footprint "Pad" (layer "F.Cu") (at {x + ox:.6f} {50 + oy:.6f}) (uuid "{_uuid(n)}") '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.Fab")) '
            f'(pad "1" thru_hole circle (at 0 0) (size 3 3) (drill 2.2) (layers "*.Cu" "*.Mask") '
            f'(net 1 "{NET}") (uuid "{_uuid(n + 500)}")))'
        )

    return (
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "CLAMP") '
        f"(gr_rect (start {ox:.6f} {oy:.6f}) (end {120 + ox:.6f} {80 + oy:.6f}) "
        '(stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))\n'
        + "\n".join(
            [
                pad("J1", 20, 1),
                pad("J2", 40, 2),
                _track(
                    20 + ox,
                    50 + oy,
                    40 - BARREL_SHORT_MM + ox,
                    50 + oy,
                    width,
                    "B.Cu",
                    100,
                ),
            ]
        )
        + "\n)"
    )


def _barrel_witness(origin: tuple[float, float]) -> dict:
    ox, oy = origin
    return {
        "kind": "barrel_overlap",
        "endpoint": "J2.1",
        "role": "sink",
        "position": pytest.approx([40 + ox, 50 + oy]),
        "track_uuid": _uuid(100),
        "layer": "B.Cu",
        "start": pytest.approx([20 + ox, 50 + oy]),
        "end": pytest.approx([40 - BARREL_SHORT_MM + ox, 50 + oy]),
        "drill_mm": 2.2,
        "track_width_mm": 5.48,
        "center_offset_mm": 2.286154,
        "barrel_overlap_margin_mm": -0.646154,
    }


@pytest.mark.parametrize("origin", [(0.0, 0.0), BARREL_ORIGIN])
def test_round_pth_barrel_miss_carries_witness_and_bound_through_the_screen(
    tmp_path, native_screen, origin
):
    board = tmp_path / "barrel.kicad_pcb"
    board.write_text(barrel_board(6.850, origin=origin))
    write_sidecar(tmp_path, paths=[("FORCE", "J2")])
    assert tuple(PCB.load(board).board_origin) == pytest.approx(origin)

    receipt = _screen(board)

    assert native_screen == ["nominal", "upper"]
    assert receipt["passed"] is False
    assert receipt["cases"]["lower"]["passed"] is False
    assert receipt["cases"]["nominal"]["passed"] is True
    (path,) = receipt["current_paths"]["paths"]
    assert path["lower_case"] == "lower"
    geometries = path["geometries"]
    assert {name: record["status"] for name, record in geometries.items()} == {
        "lower": "unresolved",
        "nominal": "resolved",
        "upper": "resolved",
    }
    # The rendered string keeps its shape; the structured detail is new.
    for name in ("nominal", "upper"):
        assert (geometries[name]["reason"], geometries[name]["witness"]) == ("", "")
        assert geometries[name]["witness_detail"] == {}
    lower = geometries["lower"]
    assert lower["tracks"] == []
    assert lower["reason"] == (
        "sink pad J2.1 touches routed copper but has no modeled terminal attachment: "
        "its single bonded track segment misses the single-cap full-barrel overlap "
        "(partial barrel contact, not an open circuit)"
    )
    assert lower["witness"].startswith(" [witness: barrel overlap at J2.1: 5.480 mm track ")
    assert lower["witness"].endswith("full-barrel overlap margin -0.646154 mm]")
    assert "via barrel" not in lower["witness"]
    assert lower["witness_detail"] == _barrel_witness(origin)
    assert "unresolved on every geometry" not in receipt["current_paths"]["scope"]
    assert "not an open circuit" in receipt["current_paths"]["scope"]

    (row,) = receipt["differing_proofs"]
    assert row["path"] == "FORCE"
    assert row["geometries"] == {
        "lower": "unresolved",
        "nominal": "resolved",
        "upper": "resolved",
    }
    assert "status" in row["changed"]
    assert row["witnesses"] == {"lower": _barrel_witness(origin)}
    assert row["bounds"] == {
        "lower": {
            "tolerance": _process().to_dict(),
            "fallback": None,
            "source": "manufacturer_profile",
        }
    }
    assert receipt["current_paths"]["summary"] == {
        "lower": {"resolved": 0, "ambiguous": 0, "unresolved": 1},
        "nominal": {"resolved": 1, "ambiguous": 0, "unresolved": 0},
        "upper": {"resolved": 1, "ambiguous": 0, "unresolved": 0},
    }


def test_barrel_witness_alone_does_not_manufacture_a_differing_proof(tmp_path, native_screen):
    # Authored at 5.480 mm, every geometry misses the barrel (upper margin
    # -0.098154 mm): the margins differ, but status, reason and tracks agree.
    board = tmp_path / "barrel.kicad_pcb"
    board.write_text(barrel_board(5.480))
    write_sidecar(tmp_path, paths=[("FORCE", "J2")])

    receipt = _screen(board)

    (path,) = receipt["current_paths"]["paths"]
    assert path["changed"] == []
    assert receipt["differing_proofs"] == []
    margins = {
        name: record["witness_detail"]["barrel_overlap_margin_mm"]
        for name, record in path["geometries"].items()
    }
    assert margins["nominal"] == -0.646154
    assert margins["lower"] < margins["nominal"] < margins["upper"] < 0
    assert all(record["status"] == "unresolved" for record in path["geometries"].values())


def test_differing_proofs_name_the_bound_of_every_differing_geometry(tmp_path, native_screen):
    # Lower and upper both resolve where nominal is ambiguous, so each carries
    # its own bound: the lower case its tolerance and origin, the upper case
    # the order's allowance. Only nominal has a witness.
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(clamp_board())
    write_sidecar(tmp_path)

    receipt = _screen(board)

    rows = {row["path"]: row for row in receipt["differing_proofs"]}
    assert set(rows) == {name for name, _ in PATHS}
    for row in rows.values():
        assert set(row["bounds"]) == {"lower", "upper"}
        assert row["bounds"]["lower"] == {
            "tolerance": _process().to_dict(),
            "fallback": None,
            "source": "manufacturer_profile",
        }
        assert row["bounds"]["upper"]["basis"] == "capability_page"
        assert ("plus_pct" in row["bounds"]["upper"]) != ("plus_mm" in row["bounds"]["upper"])
        assert set(row["witnesses"]) == {"nominal"}
        assert row["witnesses"]["nominal"]["kind"] == "segment"
        path = next(p for p in receipt["current_paths"]["paths"] if p["name"] == row["path"])
        assert row["witnesses"]["nominal"] == path["geometries"]["nominal"]["witness_detail"]


def test_current_paths_audit_json_quotes_sheet_frame_barrel_witness(tmp_path, capsys):
    import argparse

    from kicad_tools.cli.commands.pcb import run_pcb_command

    board = tmp_path / "barrel.kicad_pcb"
    board.write_text(barrel_board(5.480, origin=BARREL_ORIGIN))
    sidecar = write_sidecar(tmp_path, paths=[("FORCE", "J2")])
    args = argparse.Namespace(
        pcb_command="current-paths-audit",
        pcb=str(board),
        current_paths=str(sidecar),
        format="json",
    )
    assert run_pcb_command(args) == 0
    (res,) = json.loads(capsys.readouterr().out)["resolutions"]
    assert res["status"] == "unresolved"
    assert res["min_width_mm"] is None
    assert res["witness"] == _barrel_witness(BARREL_ORIGIN)
    assert res["reason"].endswith(
        " [witness: barrel overlap at J2.1: 5.480 mm track "
        f"[track {_uuid(100)}] on B.Cu ends 2.286154 mm from the 2.200 mm drill "
        "centre; full-barrel overlap margin -0.646154 mm]"
    )
    assert "open circuit" in res["reason"]

    args.format = "text"
    assert run_pcb_command(args) == 0
    out = capsys.readouterr().out
    assert "barrel overlap at J2.1" in out and "via barrel" not in out
