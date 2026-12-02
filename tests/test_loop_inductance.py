"""Series-branch conductor export, FastHenry deck and loop-inductance replay (Issue #11479)."""

import copy
import json
import math

import pytest

from kicad_tools.analysis.loop_inductance import (
    BranchInductanceExport,
    export_branch_inductance,
    format_fasthenry_deck,
    parse_section,
    replay_branch_inductance,
)
from kicad_tools.cli.analyze_cmd import main as analyze_main
from kicad_tools.physics import LayerType, Stackup, StackupLayer
from kicad_tools.schema.pcb import PCB

SECTIONS = ["J1.1:R1.1", "R1.2:C1.1", "C1.2:J1.2"]

_SETUP_EXPLICIT = """\t(setup (stackup
\t\t(layer "F.SilkS" (type "Top Silk Screen"))
\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t(layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
\t\t(layer "B.SilkS" (type "Bottom Silk Screen"))
\t))
"""


def _th(num, dx, dy, net_no, net):
    return (
        f'\t\t(pad "{num}" thru_hole circle (at {dx} {dy}) (size 1.6 1.6) (drill 0.8) '
        f'(layers "*.Cu") (net {net_no} "{net}"))'
    )


def _smd(num, dx, net_no, net):
    return (
        f'\t\t(pad "{num}" smd rect (at {dx} 0) (size 1 1) (layers "F.Cu") (net {net_no} "{net}"))'
    )


def _fp(ref, x, pads):
    return (
        f'\t(footprint "Test:{ref}" (layer "F.Cu") (at {x} 0)\n'
        f'\t\t(property "Reference" "{ref}" (at 0 -2 0) (layer "F.SilkS"))\n'
        f'\t\t(property "Value" "{ref}" (at 0 2 0) (layer "F.Fab"))\n' + "\n".join(pads) + "\n\t)"
    )


def _seg(a, b, layer, net_no, n):
    return (
        f"\t(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.25) "
        f'(layer "{layer}") (net {net_no}) (uuid "00000000-0000-4000-8000-{n:012d}"))'
    )


def clamp_pcb_text(
    return_y=2.0,
    *,
    setup="",
    extra_items=(),
    extra_nets=(),
):
    """J1 -> (B.Cu, via, F.Cu) -> R1 -> C1 -> B.Cu return trace -> J1.

    ``return_y`` moves only the return trace's lateral leg; the J1, R1 and C1
    pad coordinates (the ports) never change.
    """
    nets = [(1, "N1"), (2, "N2"), (3, "N3"), *extra_nets]
    net_lines = "\n".join(f'\t(net {n} "{name}")' for n, name in nets)
    footprints = [
        _fp("J1", 0, [_th("1", 0, 0, 1, "N1"), _th("2", 0, 8, 3, "N3")]),
        _fp("R1", 15, [_smd("1", -1, 1, "N1"), _smd("2", 1, 2, "N2")]),
        _fp("C1", 21.25, [_th("1", -1.25, 0, 2, "N2"), _th("2", 1.25, 0, 3, "N3")]),
    ]
    items = [
        _seg((0, 0), (10, 0), "B.Cu", 1, 1),
        '\t(via (at 10 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) '
        '(uuid "00000000-0000-4000-8000-0000000000a1"))',
        _seg((10, 0), (14, 0), "F.Cu", 1, 2),
        _seg((16, 0), (20, 0), "F.Cu", 2, 3),
        _seg((22.5, 0), (22.5, return_y), "B.Cu", 3, 4),
        _seg((22.5, return_y), (0, return_y), "B.Cu", 3, 5),
        _seg((0, return_y), (0, 8), "B.Cu", 3, 6),
        *extra_items,
    ]
    return (
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        f"{setup}"
        '\t(net 0 "")\n'
        + net_lines
        + "\n"
        + "\n".join(footprints)
        + "\n"
        + "\n".join(items)
        + "\n)\n"
    )


def load(tmp_path, text, name="board.kicad_pcb"):
    path = tmp_path / name
    path.write_text(text)
    return PCB.load(path), path


@pytest.fixture
def clamp(tmp_path):
    pcb, _ = load(tmp_path, clamp_pcb_text())
    return export_branch_inductance(pcb, SECTIONS)


# --------------------------------------------------------------------------- stackup


class TestStackupHeights:
    def test_explicit_two_layer_excludes_mask_and_silk(self, tmp_path):
        pcb, _ = load(tmp_path, clamp_pcb_text(setup=_SETUP_EXPLICIT))
        stack = Stackup.from_pcb(pcb)
        assert stack.stackup_source == "explicit"
        heights = stack.copper_layer_heights()
        assert heights["B.Cu"].z_min_mm == 0.0
        assert heights["B.Cu"].z_center_mm == pytest.approx(0.0175)
        assert heights["F.Cu"].z_max_mm == pytest.approx(0.035 + 1.51 + 0.035)
        assert stack.layer_center_z_mm("F.Cu") - stack.layer_center_z_mm("B.Cu") == pytest.approx(
            1.51 + 0.035
        )
        assert stack.copper_layer_center_heights_mm()["F.Cu"][1] == pytest.approx(
            stack.layer_center_z_mm("F.Cu")
        )

    def test_default_two_layer(self):
        stack = Stackup.default_2layer()
        assert stack.stackup_source == "default"
        gap = stack.layer_center_z_mm("F.Cu") - stack.layer_center_z_mm("B.Cu")
        thickness = stack.get_copper_thickness("F.Cu")
        assert gap == pytest.approx(1.6 - thickness)

    def test_four_layer_sums_intervening_layers(self):
        stack = Stackup(
            layers=[
                StackupLayer("F.Mask", LayerType.SOLDER_MASK, 0.01),
                StackupLayer("F.Cu", LayerType.COPPER, 0.035),
                StackupLayer("pp1", LayerType.DIELECTRIC, 0.2),
                StackupLayer("In1.Cu", LayerType.COPPER, 0.0175),
                StackupLayer("core", LayerType.DIELECTRIC, 1.0),
                StackupLayer("In2.Cu", LayerType.COPPER, 0.0175),
                StackupLayer("pp2", LayerType.DIELECTRIC, 0.3),
                StackupLayer("B.Cu", LayerType.COPPER, 0.035),
            ],
            has_explicit_data=True,
        )
        assert stack.layer_center_z_mm("B.Cu") == pytest.approx(0.0175)
        assert stack.layer_center_z_mm("In2.Cu") == pytest.approx(0.035 + 0.3 + 0.00875)
        assert stack.layer_center_z_mm("F.Cu") - stack.layer_center_z_mm("B.Cu") == pytest.approx(
            0.0175 + 0.3 + 0.0175 + 1.0 + 0.0175 + 0.2 + 0.0175
        )
        with pytest.raises(KeyError):
            stack.layer_center_z_mm("F.Mask")


# --------------------------------------------------------------------------- export


class TestClampExport:
    def test_parse_section(self):
        assert parse_section("J1.1:R1.1") == (("J1", "1"), ("R1", "1"))
        for bad in ("J1.1", "J1.1:", "J1:R1.1", "a:b:c"):
            with pytest.raises(ValueError):
                parse_section(bad)

    def test_sections_record_ports_net_layers_and_direction(self, clamp):
        doc = clamp.document
        assert doc["schema_version"] == 1
        assert doc["stackup"]["source"] == "default"
        first, second, third = doc["sections"]
        assert first["direction"] == "source -> sink"
        assert first["net"] == "N1"
        assert first["source"]["pin"] == "J1.1" and first["source"]["pad_type"] == "thru_hole"
        assert first["source"]["drill_mm"] == pytest.approx(0.8)
        assert first["source"]["attachment_layer"] == "B.Cu"
        assert first["sink"]["pin"] == "R1.1" and first["sink"]["attachment_layer"] == "F.Cu"
        assert second["net"] == "N2" and third["net"] == "N3"
        assert third["sink"]["pad_center_xy_mm"] == [0.0, 8.0]
        z = doc["stackup"]["copper_layers"]
        by_id = {c["id"]: c for c in doc["conductors"]}
        for cid in first["conductors"]:
            c = by_id[cid]
            if c["kind"] == "trace":
                layer = c["layer"]
                assert c["start_xyz_mm"][2] == pytest.approx(z[layer]["z_center_mm"])
                assert c["thickness_mm"] == pytest.approx(z[layer]["thickness_mm"])
                assert c["width_mm"] == pytest.approx(0.25)

    def test_via_barrel_spans_layer_centres_and_states_its_model(self, clamp):
        doc = clamp.document
        (barrel,) = [c for c in doc["conductors"] if c["kind"] == "via_barrel"]
        z = doc["stackup"]["copper_layers"]
        assert barrel["from_layer"] == "B.Cu" and barrel["to_layer"] == "F.Cu"
        assert barrel["start_xyz_mm"][2] == pytest.approx(z["B.Cu"]["z_center_mm"])
        assert barrel["end_xyz_mm"][2] == pytest.approx(z["F.Cu"]["z_center_mm"])
        assert barrel["direction_unit"] == [0.0, 0.0, 1.0]
        model = doc["via_barrel_model"]
        assert model["plating_thickness_mm"] == pytest.approx(0.020)
        assert any("square bar" in a for a in model["approximations"])
        (rec,) = model["barrels"]
        assert rec["drill_mm"] == pytest.approx(0.3)
        assert rec["pad_diameter_mm"] == pytest.approx(0.6)
        assert rec["annulus_area_mm2"] == pytest.approx(math.pi * 0.02 * 0.32)
        assert rec["equivalent_width_mm"] == pytest.approx((0.32 / 2) / 0.44705)

    def test_component_gaps_are_open_and_named(self, clamp):
        doc = clamp.document
        gaps = {g["name"]: g for g in doc["component_gaps"]}
        assert set(gaps) == {"R1", "C1"}
        assert gaps["R1"]["from_pin"] == "R1.1" and gaps["R1"]["to_pin"] == "R1.2"
        assert gaps["R1"]["open"] and gaps["R1"]["kind"] == "component"
        assert gaps["R1"]["distance_mm"] == pytest.approx(2.0)
        node_ids = {n["id"] for n in doc["nodes"]}
        for gap in gaps.values():
            assert gap["from_node"] != gap["to_node"]
            assert {gap["from_node"], gap["to_node"]} <= node_ids
            # No conductor ever bridges a gap.
            assert not [
                c
                for c in doc["conductors"]
                if {c["start_node"], c["end_node"]} == {gap["from_node"], gap["to_node"]}
            ]
        assert doc["loop_port"]["positive"]["pin"] == "J1.1"
        assert doc["loop_port"]["negative"]["pin"] == "J1.2"

    def test_measurement_boundary_separates_board_only_from_device_and_loop(self, clamp):
        boundary = clamp.document["measurement_boundary"]
        assert boundary["model_scope"] == "board_only_partial_inductance"
        assert "device_or_component_esl" in boundary["not_a_measurement_of"]
        assert "assembled_loop_inductance" in boundary["not_a_measurement_of"]
        assert boundary["excluded"]

    def test_json_round_trip_replays_identically(self, clamp):
        text = clamp.to_json()
        again = BranchInductanceExport.from_json(text)
        assert replay_branch_inductance(again) == replay_branch_inductance(clamp)
        assert replay_branch_inductance(json.loads(text)) == clamp.document["result"]

    def test_replay_reads_a_path(self, clamp, tmp_path):
        path = tmp_path / "export.json"
        path.write_text(clamp.to_json())
        assert replay_branch_inductance(path) == clamp.document["result"]


class TestReturnSpacing:
    def test_farther_return_trace_increases_loop_inductance(self, tmp_path):
        totals = []
        for y in (1.0, 2.0, 4.0, 6.0):
            pcb, _ = load(tmp_path, clamp_pcb_text(return_y=y), f"b{y}.kicad_pcb")
            export = export_branch_inductance(pcb, SECTIONS)
            # Port geometry is fixed: the three pad-attachment points never move.
            assert export.document["sections"][2]["source"]["pad_center_xy_mm"] == [22.5, 0.0]
            totals.append(replay_branch_inductance(export)["total_inductance_nh"])
        assert totals == sorted(totals)
        assert len(set(totals)) == len(totals)

    def test_mutual_term_is_negative_for_the_antiparallel_return(self, clamp):
        assert clamp.document["result"]["mutual_inductance_nh"] < 0
        total = clamp.document["result"]
        assert total["total_inductance_nh"] == pytest.approx(
            total["self_inductance_nh"] + total["mutual_inductance_nh"]
        )
        matrix = total["section_matrix_nh"]
        assert sum(sum(row) for row in matrix) == pytest.approx(total["total_inductance_nh"])


# --------------------------------------------------------------------------- replay physics


def _two_bar_doc(length, sep, *, antiparallel):
    def bar(y, d, section):
        a, b = (0.0, length) if d > 0 else (length, 0.0)
        return {
            "id": f"E{section}",
            "section": section,
            "kind": "trace",
            "start_xyz_mm": [a, y, 0.0],
            "end_xyz_mm": [b, y, 0.0],
            "width_mm": 0.2,
            "thickness_mm": 0.035,
            "current_share": 1.0,
        }

    return {
        "schema_version": 1,
        "kind": "kicad_tools.loop_inductance",
        "conductors": [bar(0.0, 1, 1), bar(sep, -1 if antiparallel else 1, 2)],
    }


class TestReplayPhysics:
    def test_self_inductance_matches_rosa_closed_form(self):
        doc = _two_bar_doc(10.0, 5.0, antiparallel=False)
        doc["conductors"] = doc["conductors"][:1]
        r = 0.2235 * (0.2 + 0.035)
        expected = 0.2 * (10.0 * math.asinh(10.0 / r) - math.hypot(10.0, r) + r)
        assert replay_branch_inductance(doc)["total_inductance_nh"] == pytest.approx(expected)

    @pytest.mark.parametrize("sep", [0.5, 2.0, 10.0])
    def test_parallel_bar_mutual_matches_closed_form(self, sep):
        length = 10.0
        doc = _two_bar_doc(length, sep, antiparallel=False)
        res = replay_branch_inductance(doc)
        expected = 0.2 * (length * math.asinh(length / sep) - math.hypot(length, sep) + sep)
        # Both orderings are counted in the series total.
        assert res["mutual_inductance_nh"] == pytest.approx(2 * expected, rel=1e-6)

    def test_orthogonal_elements_do_not_couple(self):
        doc = _two_bar_doc(5.0, 1.0, antiparallel=False)
        doc["conductors"][1]["start_xyz_mm"] = [2.5, 1.0, 0.0]
        doc["conductors"][1]["end_xyz_mm"] = [2.5, 6.0, 0.0]
        assert replay_branch_inductance(doc)["mutual_inductance_nh"] == 0.0

    def test_parallel_barrels_share_current(self):
        single = _two_bar_doc(3.0, 1.0, antiparallel=False)
        single["conductors"] = single["conductors"][:1]
        split = copy.deepcopy(_two_bar_doc(3.0, 1.0, antiparallel=False))
        for c in split["conductors"]:
            c["current_share"] = 0.5
            c["section"] = 1
        one = replay_branch_inductance(single)["total_inductance_nh"]
        two = replay_branch_inductance(split)["total_inductance_nh"]
        assert two < one

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.update(schema_version=2),
            lambda d: d.update(kind="other"),
            lambda d: d.update(conductors=[]),
            lambda d: d["conductors"][0].pop("width_mm"),
            lambda d: d["conductors"][0].update(width_mm=float("nan")),
            lambda d: d["conductors"][0].update(end_xyz_mm=d["conductors"][0]["start_xyz_mm"]),
        ],
    )
    def test_malformed_document_is_rejected(self, mutate):
        doc = _two_bar_doc(5.0, 1.0, antiparallel=True)
        mutate(doc)
        with pytest.raises(ValueError):
            replay_branch_inductance(doc)


# --------------------------------------------------------------------------- FastHenry


class TestFastHenryDeck:
    def test_deck_is_well_formed(self, clamp):
        deck = format_fasthenry_deck(clamp)
        lines = [ln for ln in deck.splitlines() if ln and not ln.startswith("*")]
        assert ".units mm" in lines
        assert ".default sigma=5.8e4 nhinc=1 nwinc=1" in lines
        assert lines[-1] == ".end"
        nodes = {}
        for ln in lines:
            if ln.startswith("N"):
                name, *coords = ln.split()
                nodes[name] = tuple(float(c.split("=")[1]) for c in coords)
        assert len(nodes) == len(clamp.document["nodes"])
        elements = [ln.split() for ln in lines if ln.startswith("E")]
        assert len(elements) == len(clamp.document["conductors"])
        for el in elements:
            _, a, b, *attrs = el
            assert nodes[a] != nodes[b]
            kv = {k: float(v) for k, v in (t.split("=") for t in attrs)}
            length = math.dist(nodes[a], nodes[b])
            direction = [(q - p) / length for p, q in zip(nodes[a], nodes[b], strict=True)]
            wvec = [kv["wx"], kv["wy"], kv["wz"]]
            assert abs(sum(d * w for d, w in zip(direction, wvec, strict=True))) < 1e-9
            assert kv["w"] > 0 and kv["h"] > 0
        externals = [ln.split() for ln in lines if ln.startswith(".external")]
        assert len(externals) == 3
        for _, a, b, _name in externals:
            assert a in nodes and b in nodes

    def test_deck_marks_gaps_and_boundary(self, clamp):
        deck = format_fasthenry_deck(clamp)
        assert "OPEN component gap R1" in deck and "OPEN component gap C1" in deck
        assert "board_only_partial_inductance" in deck
        assert "NOT device/component ESL" in deck

    def test_gap_nodes_are_never_joined(self, clamp):
        doc = clamp.document
        deck = format_fasthenry_deck(doc)
        ends = {(c["start_node"], c["end_node"]) for c in doc["conductors"]}
        for gap in doc["component_gaps"]:
            assert (gap["from_node"], gap["to_node"]) not in ends
            assert f".equiv {gap['from_node']} {gap['to_node']}" not in deck


# --------------------------------------------------------------------------- omitted copper


def _zone(net_no, net, layer="F.Cu"):
    return (
        f'\t(zone (net {net_no}) (net_name "{net}") (layer "{layer}") '
        '(uuid "00000000-0000-4000-8000-0000000000b1") (hatch edge 0.5) '
        "(connect_pads (clearance 0.2)) (min_thickness 0.2) "
        "(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        "(polygon (pts (xy -5 -5) (xy 30 -5) (xy 30 12) (xy -5 12))))"
    )


class TestOmittedCopper:
    def test_inventory_lists_pour_stub_and_other_nets(self, tmp_path):
        text = clamp_pcb_text(
            extra_nets=[(4, "GND"), (5, "SIG")],
            extra_items=[
                _zone(4, "GND"),
                _seg((5, 0), (5, -3), "B.Cu", 1, 90),  # dead-end stub on a selected net
                _seg((3, 20), (9, 20), "F.Cu", 5, 91),  # unrelated routed net
            ],
        )
        pcb, _ = load(tmp_path, text)
        doc = export_branch_inductance(pcb, SECTIONS).document
        assert [p["net"] for p in doc["omitted_pours"]] == ["GND"]
        assert doc["omitted_pours"][0]["layers"] == ["F.Cu"]
        (stub,) = doc["omitted_parallel_routes"]
        assert stub["net"] == "N1" and stub["start_xy_mm"] == [5.0, 0.0]
        assert stub["reason"] == "off_path_branch"
        assert stub["end_xy_mm"] == [5.0, -3.0]
        returns = {r["net"]: r for r in doc["omitted_return_paths"]}
        assert returns["SIG"]["segments"] == 1 and returns["SIG"]["layers"] == ["F.Cu"]
        assert returns["GND"]["zones"] == 1
        assert "N1" not in returns

    def test_clean_board_has_empty_inventory(self, clamp):
        doc = clamp.document
        assert doc["omitted_pours"] == [] and doc["omitted_parallel_routes"] == []
        assert doc["omitted_return_paths"] == []


# --------------------------------------------------------------------------- fail closed


class TestFailClosed:
    def test_missing_component_and_pad(self, tmp_path):
        pcb, _ = load(tmp_path, clamp_pcb_text())
        with pytest.raises(ValueError, match="X9"):
            export_branch_inductance(pcb, ["X9.1:R1.1"])
        with pytest.raises(ValueError, match="R1.7"):
            export_branch_inductance(pcb, ["J1.1:R1.7"])

    def test_cross_net_section(self, tmp_path):
        pcb, _ = load(tmp_path, clamp_pcb_text())
        with pytest.raises(ValueError, match="different nets"):
            export_branch_inductance(pcb, ["J1.1:R1.2"])

    def test_disconnected_pads(self, tmp_path):
        text = clamp_pcb_text().replace(_seg((10, 0), (14, 0), "F.Cu", 1, 2), "")
        pcb, _ = load(tmp_path, text)
        with pytest.raises(ValueError, match="unresolved"):
            export_branch_inductance(pcb, SECTIONS)

    def test_loop_is_ambiguous(self, tmp_path):
        text = clamp_pcb_text(
            extra_items=[
                _seg((0, 0), (0, -2), "B.Cu", 1, 90),
                _seg((0, -2), (10, -2), "B.Cu", 1, 91),
            ]
            + [_seg((10, -2), (10, 0), "B.Cu", 1, 92)]
        )
        pcb, _ = load(tmp_path, text)
        with pytest.raises(ValueError, match="ambiguous|unresolved"):
            export_branch_inductance(pcb, SECTIONS)

    def test_same_net_pour_fails_closed(self, tmp_path):
        text = clamp_pcb_text(extra_items=[_zone(1, "N1", "B.Cu")])
        pcb, _ = load(tmp_path, text)
        with pytest.raises(ValueError, match="ambiguous|unresolved"):
            export_branch_inductance(pcb, SECTIONS)

    def test_no_sections(self, tmp_path):
        pcb, _ = load(tmp_path, clamp_pcb_text())
        with pytest.raises(ValueError):
            export_branch_inductance(pcb, [])


# --------------------------------------------------------------------------- CLI


class TestCli:
    def _args(self, path, *extra):
        args = ["loop-inductance", str(path)]
        for s in SECTIONS:
            args += ["--section", s]
        return [*args, *extra]

    def test_round_trip(self, tmp_path, capsys):
        _, pcb_path = load(tmp_path, clamp_pcb_text())
        out_json = tmp_path / "out.json"
        assert analyze_main(self._args(pcb_path, "--format", "json", "-o", str(out_json))) == 0
        doc = json.loads(out_json.read_text())
        assert doc["result"]["total_inductance_nh"] > 0

        deck = tmp_path / "out.inp"
        assert analyze_main(self._args(pcb_path, "--format", "fasthenry", "-o", str(deck))) == 0
        assert deck.read_text().rstrip().endswith(".end")

        capsys.readouterr()
        assert analyze_main(["loop-inductance", "--replay", str(out_json), "--format", "json"]) == 0
        replayed = json.loads(capsys.readouterr().out)
        assert replayed["result"] == doc["result"]

        assert analyze_main(["loop-inductance", "--replay", str(out_json)]) == 0
        text = capsys.readouterr().out
        assert "board_only_partial_inductance" in text
        assert f"{doc['result']['total_inductance_nh']:.4f} nH" in text

        replay_deck = tmp_path / "replay.inp"
        assert (
            analyze_main(
                [
                    "loop-inductance",
                    "--replay",
                    str(out_json),
                    "-f",
                    "fasthenry",
                    "-o",
                    str(replay_deck),
                ]
            )
            == 0
        )
        assert replay_deck.read_text() == deck.read_text()

    def test_unresolved_section_exits_1_and_writes_nothing(self, tmp_path, capsys):
        _, pcb_path = load(tmp_path, clamp_pcb_text())
        out = tmp_path / "never.json"
        rc = analyze_main(
            ["loop-inductance", str(pcb_path), "-s", "J1.1:R1.2", "-f", "json", "-o", str(out)]
        )
        assert rc == 1
        assert not out.exists()
        assert "different nets" in json.loads(capsys.readouterr().out)["error"]

    def test_text_error_goes_to_stderr(self, tmp_path, capsys):
        _, pcb_path = load(tmp_path, clamp_pcb_text())
        assert analyze_main(["loop-inductance", str(pcb_path), "-s", "bogus"]) == 1
        assert "invalid section" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["loop-inductance"],
            ["loop-inductance", "board.kicad_pcb"],
            ["loop-inductance", "--replay", "x.json", "-s", "J1.1:R1.1"],
        ],
    )
    def test_argument_errors(self, argv, capsys):
        assert analyze_main(argv) == 1
        assert capsys.readouterr().err.startswith("Error:")

    def test_malformed_replay(self, tmp_path, capsys):
        bad = tmp_path / "bad.json"
        bad.write_text('{"schema_version": 1}')
        assert analyze_main(["loop-inductance", "--replay", str(bad)]) == 1
        missing = tmp_path / "missing.json"
        assert analyze_main(["loop-inductance", "--replay", str(missing)]) == 1
