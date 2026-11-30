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
    "physical_scope": "Copper shorts and spacing under KiCad project rules and exclusions. Opens and mask bridges are reported separately. Negative signed track gaps measure straight-track overlap. Each case's copper_gap block censuses the open slits on the unioned per-layer copper with check_physical_copper_gap, net-independent and including zone fills, scanned below scan_threshold_mm, the larger of the two order thresholds. artwork_gap measures the nominal artwork against min_artwork_gap_mm, the fabricator's submitted-artwork minimum, and gates the nominal case only. finished_gap_observed lists upper-case same-net gaps below that artwork minimum and never gates. finished_gap_requirement measures the upper geometry against min_finished_gap_mm, an independently confirmed minimum finished gap, and gates the upper case only. Both thresholds are order fields sharing the order's provenance; without them copper_gap is not_supplied.",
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


#: The issue's four-layer controller: 70 um outer faces over 61 um inner copper
#: (JLC041622-3313).  70 um is exactly 2 oz at the 35 um = 1 oz conversion.
CONTROLLER_COPPER = {"F.Cu": 70, "In1.Cu": 61, "In2.Cu": 61, "B.Cu": 70}
_PREPREG = (
    '(layer "prepreg {}" (type "prepreg") (thickness 0.2) (material "FR4") '
    "(epsilon_r 4.5) (loss_tangent 0.02))"
)
_CORE = (
    '(layer "core 1" (type "core") (thickness 1.0) (material "FR4") '
    "(epsilon_r 4.5) (loss_tangent 0.02))"
)


def _four_layer(board: str, copper: dict[str, float] | None = None) -> str:
    """The clamp board on four copper layers.

    ``copper`` maps each copper layer to its declared thickness in um and is
    written as the board's ``(setup (stackup ...))``; a copper layer the dict
    leaves out carries no thickness.  ``None`` (the default) writes no stackup
    at all, so the board declares no copper weight.
    """
    board = board.replace(
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))',
        '(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) '
        '(31 "B.Cu" signal) (44 "Edge.Cuts" user))',
    )
    if copper is None:
        return board

    def layer(name: str) -> str:
        thickness = copper.get(name)
        declared = f" (thickness {thickness / 1000:.3f})" if thickness is not None else ""
        return f'(layer "{name}" (type "copper"){declared})'

    stackup = (
        "  (setup (stackup\n    "
        + "\n    ".join(
            [
                layer("F.Cu"),
                _PREPREG.format(1),
                layer("In1.Cu"),
                _CORE,
                layer("In2.Cu"),
                _PREPREG.format(2),
                layer("B.Cu"),
                '(copper_finish "ENIG")',
                "(dielectric_constraints no)",
            ]
        )
        + "\n  ) (pad_to_mask_clearance 0))\n"
    )
    return board.replace("(setup (pad_to_mask_clearance 0))", stackup)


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
        "model",
        "tracks",
        "cases",
        "passed",
    ]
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


@pytest.mark.parametrize(
    "copper",
    [
        pytest.param(CONTROLLER_COPPER, id="both-faces"),
        pytest.param({"F.Cu": 70, "In1.Cu": 61, "In2.Cu": 61}, id="top-face-only"),
    ],
)
@pytest.mark.parametrize("manufacturer", ["jlcpcb-tier1", "jlcpcb"])
def test_declared_copper_stack_proves_paths_on_its_own_profile_entry(
    tmp_path, native_screen, manufacturer, copper
):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(_four_layer(clamp_board(WIDE_PITCH_MM), copper))
    write_sidecar(tmp_path)

    receipt = _screen(board, manufacturer)

    entry = get_profile(manufacturer).get_design_rules(4, 2.0)
    assert entry.outer_copper_oz == 2.0
    assert receipt["current_paths"]["design_rules"] == {
        "layers": 4,
        "copper_oz": 2.0,
        "min_clearance_mm": entry.min_clearance_mm,
        "min_hole_to_hole_mm": entry.min_hole_to_hole_mm,
        "copper_source": "declared",
        "declared_outer_copper_oz": 2.0,
        "declared_inner_copper_oz": pytest.approx(0.061 / 0.035),
    }
    assert list(receipt["cases"]) == ["lower", "nominal", "upper"]
    for path in receipt["current_paths"]["paths"]:
        assert path["lower_case"] == "lower"
        assert path["tolerance_source"] == "manufacturer_profile"
        assert path["tolerance"] == entry.trace_width_tolerance.to_dict()
    assert receipt["current_paths"]["notes"] == []
    assert receipt["passed"] is True


def test_board_without_a_stackup_keeps_the_documented_fallback(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(_four_layer(clamp_board(WIDE_PITCH_MM)))
    write_sidecar(tmp_path)

    receipt = _screen(board, "jlcpcb-tier1")

    fallback = get_profile("jlcpcb-tier1").get_design_rules(4, 1.0)
    assert fallback.outer_copper_oz == 1.0
    assert receipt["current_paths"]["design_rules"] == {
        "layers": 4,
        "copper_oz": 1.0,
        "min_clearance_mm": fallback.min_clearance_mm,
        "min_hole_to_hole_mm": fallback.min_hole_to_hole_mm,
        "copper_source": "fallback",
        "declared_outer_copper_oz": None,
        "declared_inner_copper_oz": None,
    }
    assert list(receipt["cases"]) == ["lower", "nominal", "upper"]
    assert receipt["cases"]["lower"]["lower_bound"]["tolerance"] == (
        fallback.trace_width_tolerance.to_dict()
    )
    assert [path["tolerance_source"] for path in receipt["current_paths"]["paths"]] == [
        "manufacturer_profile"
    ] * 3
    assert receipt["current_paths"]["notes"] == []
    assert receipt["passed"] is True


def test_declared_stack_with_no_profile_entry_inherits_no_tolerance(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(
        _four_layer(clamp_board(WIDE_PITCH_MM), {**CONTROLLER_COPPER, "F.Cu": 105, "B.Cu": 105})
    )
    write_sidecar(tmp_path)

    receipt = _screen(board, "jlcpcb-tier1")

    one_oz = get_profile("jlcpcb-tier1").get_design_rules(4, 1.0)
    assert one_oz.trace_width_tolerance is not None
    assert receipt["current_paths"]["design_rules"] == {
        "layers": 4,
        "copper_oz": 1.0,
        "min_clearance_mm": one_oz.min_clearance_mm,
        "min_hole_to_hole_mm": one_oz.min_hole_to_hole_mm,
        "copper_source": "unmatched",
        "declared_outer_copper_oz": pytest.approx(3.0),
        "declared_inner_copper_oz": pytest.approx(0.061 / 0.035),
    }
    assert list(receipt["cases"]) == ["nominal", "upper"]
    assert all("lower_mm" not in row for row in receipt["tracks"])
    for path in receipt["current_paths"]["paths"]:
        assert (path["lower_case"], path["tolerance"], path["tolerance_source"]) == (
            None,
            None,
            None,
        )
        assert path["geometries"]["lower"] is None
    notes = receipt["current_paths"]["notes"]
    assert [note["severity"] for note in notes] == ["warning"] * 4
    assert (notes[0]["path"], notes[0]["net"]) == (None, None)
    assert "3 oz outer copper" in notes[0]["message"]
    assert "no 4-layer entry" in notes[0]["message"]
    assert "'trace_width_tolerance'" in notes[0]["message"]
    assert [note["path"] for note in notes[1:]] == ["CLAMP_A", "CLAMP_B", "SERIES"]
    assert all("declared copper stack" in note["message"] for note in notes[1:])
    assert receipt["differing_proofs"] == []
    assert receipt["passed"] is True


def test_sidecar_tolerance_still_screens_an_unmatched_stack(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(
        _four_layer(clamp_board(WIDE_PITCH_MM), {**CONTROLLER_COPPER, "F.Cu": 105, "B.Cu": 105})
    )
    write_sidecar(
        tmp_path,
        tolerances={"default": _order_confirmed(minus_pct=10.0).to_dict()},
    )

    receipt = _screen(board, "jlcpcb-tier1")

    assert receipt["current_paths"]["design_rules"]["copper_source"] == "unmatched"
    assert list(receipt["cases"]) == ["lower", "nominal", "upper"]
    assert receipt["cases"]["lower"]["lower_bound"] == {
        "tolerance": _order_confirmed(minus_pct=10.0).to_dict(),
        "fallback": None,
    }
    paths = {path["name"]: path for path in receipt["current_paths"]["paths"]}
    assert all(path["tolerance_source"] == "order_default" for path in paths.values())
    assert all(path["lower_case"] == "lower" for path in paths.values())
    assert [(note["path"], note["severity"]) for note in receipt["current_paths"]["notes"]] == [
        (None, "warning")
    ]
    assert receipt["passed"] is True


def test_unmatched_stack_on_a_fab_without_a_tolerance_records_both_reasons(tmp_path, native_screen):
    board = tmp_path / "clamp.kicad_pcb"
    board.write_text(_four_layer(clamp_board(WIDE_PITCH_MM), CONTROLLER_COPPER))
    write_sidecar(tmp_path)
    order = {
        "manufacturer": "oshpark",
        "plus_pct": 7,
        "source": "order 123",
        "basis": "order_confirmed",
        "retrieved": "2026-11-28",
    }

    receipt = _screen(board, "oshpark", order)

    assert receipt["current_paths"]["design_rules"]["copper_source"] == "unmatched"
    assert list(receipt["cases"]) == ["nominal", "upper"]
    for path in receipt["current_paths"]["paths"]:
        assert (path["lower_case"], path["tolerance_source"]) == (None, None)
    notes = receipt["current_paths"]["notes"]
    assert "declares 2 oz outer copper" in notes[0]["message"]
    assert "profile 'oshpark' has no 4-layer entry" in notes[0]["message"]
    assert all("unavailable for manufacturer 'oshpark'" in note["message"] for note in notes[1:])
    assert receipt["passed"] is True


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


@pytest.mark.parametrize(
    "trace_class,default,classes,process,source",
    [
        ("bar", None, {"bar": "class"}, "process", "trace_class"),
        ("bar", "order", {"bar": "class"}, "process", "trace_class"),
        ("bar", "order", {}, "process", "order_default"),
        ("bar", None, {}, "process", "manufacturer_profile"),
        (None, "order", {}, "process", "order_default"),
        (None, None, {}, "process", "manufacturer_profile"),
        (None, None, {}, None, None),
        ("bar", None, {}, None, None),
    ],
)
def test_lower_bound_resolution_is_path_ampacity_s(trace_class, default, classes, process, source):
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

    assert (tolerance, fallback, origin) == rule._resolve_tolerance(spec, design_rules, results)
    assert origin == source
    assert (note is not None) == bool(results.violations)
