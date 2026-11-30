"""Tests for ``kct footprint promote`` (issue #10903).

Promoting a group of identically edited footprint instances into a
project-local library: normalization to library orientation (de-flip,
un-rotate, strip instance data), grouping, divergence reporting, the
fail-closed apply (library file + ``fp-lib-table`` + PCB and schematic
rebind) and the before/after manufacturing-layer comparison.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid as uuidlib
from pathlib import Path

import pytest

from kicad_tools.library.lib_table import register_footprint_library
from kicad_tools.library.promote import (
    SOURCE_PROPERTY,
    apply_promotion,
    build_library_footprint,
    build_report,
    compare_placed,
    describe_difference,
    find_project_root,
    normalize_footprint,
    place_footprint,
    placement_noise,
    report_to_dict,
    result_to_dict,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PCBNEW_PROMOTE_GOLDEN = (
    FIXTURES / "footprint_promote" / "pcbnew_text_boxes_and_inner_flip.kicad_pcb"
)

BOARD_HEADER = """(kicad_pcb
	(version 20241229)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(13 "F.Paste" user)
		(15 "B.Paste" user)
		(5 "F.SilkS" user "F.Silkscreen")
		(7 "B.SilkS" user "B.Silkscreen")
		(1 "F.Mask" user)
		(3 "B.Mask" user)
		(35 "F.Fab" user)
		(33 "B.Fab" user)
	)
	(net 0 "")
	(net 1 "GND")
	(net 2 "VCC")
"""

# A library footprint as pcbnew writes one: front, rotation 0, instance-free.
WIDGET = """(footprint "Acme:Widget"
	(version 20241229)
	(generator "test")
	(layer "F.Cu")
	(descr "Widget SMD 0603, test footprint (c) Acme, CC-BY-SA")
	(tags "widget test")
	(property "Reference" "REF**"
		(at 0 -2.5 0)
		(layer "F.SilkS")
		(uuid "11111111-1111-4111-8111-111111111111")
		(effects
			(font
				(size 1 1)
				(thickness 0.15)
			)
		)
	)
	(property "Value" "Widget"
		(at 0 2.5 0)
		(layer "F.Fab")
		(uuid "22222222-2222-4222-8222-222222222222")
		(effects
			(font
				(size 1 1)
				(thickness 0.15)
			)
		)
	)
	(attr smd)
	(fp_line
		(start -1.6 -0.9)
		(end 1.6 -0.9)
		(stroke
			(width 0.12)
			(type solid)
		)
		(layer "F.SilkS")
		(uuid "33333333-3333-4333-8333-333333333333")
	)
	(fp_line
		(start -1.6 0.9)
		(end 1.6 0.9)
		(stroke
			(width 0.12)
			(type solid)
		)
		(layer "F.SilkS")
		(uuid "44444444-4444-4444-8444-444444444444")
	)
	(fp_text user "${REFERENCE}"
		(at 0 0 0)
		(layer "F.Fab")
		(uuid "55555555-5555-4555-8555-555555555555")
		(effects
			(font
				(size 0.8 0.8)
				(thickness 0.12)
			)
		)
	)
	(pad "1" smd roundrect
		(at -0.8 0)
		(size 0.8 0.95)
		(layers "F.Cu" "F.Paste" "F.Mask")
		(roundrect_rratio 0.25)
		(uuid "66666666-6666-4666-8666-666666666666")
	)
	(pad "2" smd roundrect
		(at 0.8 0)
		(size 0.8 0.95)
		(layers "F.Cu" "F.Paste" "F.Mask")
		(roundrect_rratio 0.25)
		(uuid "77777777-7777-4777-8777-777777777777")
	)
	(embedded_fonts no)
	(model "${KICAD10_3DMODEL_DIR}/Acme.3dshapes/Widget.step"
		(offset
			(xyz 0 0 0)
		)
		(scale
			(xyz 1 1 1)
		)
		(rotate
			(xyz 0 0 90)
		)
	)
)
"""


def _uid(seed: str) -> str:
    return str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"promote-test:{seed}"))


def _placed(
    reference: str,
    x: float,
    y: float,
    rotation: float = 0.0,
    *,
    back: bool = False,
    library: str = WIDGET,
    lib_id: str | None = None,
    net: int = 1,
) -> str:
    """A board instance of *library* at a pose, carrying the usual instance data.

    The pose is applied with the repository's pcbnew-pinned placement code
    (``place_footprint``, the sequence ``PCB.add_footprint_from_file`` uses),
    then reference / value text, uuid, schematic path and pad nets are added
    the way a board file carries them.
    """
    node = place_footprint(parse_string(library), (x, y, rotation, back), copper_layers=2)
    for tag in ("version", "generator"):
        child = node.find_child(tag)
        if child is not None:
            node.remove(child)
    if lib_id is not None:
        node.children[0] = node.children[0].__class__.quoted_atom(lib_id)
    uuid_node = node.find_child("uuid")
    if uuid_node is None:
        layer = node.find_child("layer")
        node.children.insert(
            node.children.index(layer) + 1, parse_string(f'(uuid "{_uid(reference)}")')
        )
    else:
        uuid_node.set_value(0, _uid(reference))
    node.append(parse_string(f'(path "/sheet/{_uid("root")}/{_uid(reference + "-sym")}")'))
    for prop in node.find_children("property"):
        if prop.get_string(0) == "Reference":
            prop.children[1] = prop.children[1].__class__.quoted_atom(reference)
    for pad in node.find_children("pad"):
        pad.append(parse_string(f'(net {net} "GND")'))
    return node.to_string(indent=1)


def _write_board(path: Path, footprints: list[str]) -> Path:
    path.write_text(BOARD_HEADER + "\n".join(footprints) + "\n)\n", encoding="utf-8")
    return path


SCHEMA_TEMPLATE = """(kicad_sch
	(version 20231120)
	(generator "test")
	(uuid "{root}")
	(paper "A4")
	(lib_symbols
		(symbol "Acme:Widget"
			(pin_names (offset 1.016))
			(exclude_from_sim no)
			(in_bom yes)
			(on_board yes)
			(property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
			(property "Value" "Widget" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
			(symbol "Widget_1_1"
				(pin passive line (at -5.08 0 0) (length 3.81)
					(name "~" (effects (font (size 1.27 1.27))))
					(number "1" (effects (font (size 1.27 1.27))))
				)
				(pin passive line (at 5.08 0 180) (length 3.81)
					(name "~" (effects (font (size 1.27 1.27))))
					(number "2" (effects (font (size 1.27 1.27))))
				)
			)
		)
	)
{symbols})
"""


def _write_schematic(path: Path, references: list[str], footprint: str = "Acme:Widget") -> Path:
    root = _uid("root")
    symbols = []
    for index, reference in enumerate(references):
        x = 40 + 20 * (index % 8)
        y = 30 + 20 * (index // 8)
        symbols.append(
            f'\t(symbol\n\t\t(lib_id "Acme:Widget")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n'
            f'\t\t(uuid "{_uid(reference + "-sym")}")\n'
            f'\t\t(property "Reference" "{reference}" (at {x + 2} {y - 2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
            f'\t\t(property "Value" "Widget" (at {x + 2} {y + 2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
            f'\t\t(property "Footprint" "{footprint}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'\t\t(pin "1" (uuid "{_uid(reference + "-pin1")}"))\n'
            f'\t\t(pin "2" (uuid "{_uid(reference + "-pin2")}"))\n'
            f'\t\t(instances\n\t\t\t(project "board"\n\t\t\t\t(path "/{root}"\n\t\t\t\t\t(reference "{reference}")\n\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
        )
    path.write_text(SCHEMA_TEMPLATE.format(root=root, symbols="".join(symbols)), encoding="utf-8")
    return path


def _write_project(
    tmp_path: Path, footprints: list[str], references: list[str]
) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "board.kicad_pro").write_text(
        '{"board": {"design_settings": {}}}\n', encoding="utf-8"
    )
    pcb = _write_board(project / "board.kicad_pcb", footprints)
    sch = _write_schematic(project / "board.kicad_sch", references)
    return pcb, sch


def _edited_library(stroke: float = 0.2, pad_width: float | None = None) -> str:
    """The finisher's edit: wider silk strokes, optionally another land width."""
    text = WIDGET.replace("(width 0.12)", f"(width {stroke})")
    if pad_width is not None:
        text = text.replace("(size 0.8 0.95)", f"(size {pad_width} 0.95)")
    return text


POSES = [
    ("U1", 20, 20, 0.0, False),
    ("U2", 40, 20, 90.0, False),
    ("U3", 60, 20, 30.0, False),
    ("U4", 20, 40, 0.0, True),
    ("U5", 40, 40, 90.0, True),
    ("U6", 60, 40, 37.5, True),
    ("U7", 20, 60, 180.0, True),
    ("U8", 40, 60, -120.0, False),
]


def _edited_group() -> list[str]:
    return [
        _placed(ref, x, y, rot, back=back, library=_edited_library())
        for ref, x, y, rot, back in POSES
    ]


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


class TestNormalize:
    def test_pcbnew_golden_poses_are_one_land_pattern(self):
        """Footprints pcbnew itself placed at four poses share one normalized form."""
        from kicad_tools.library.promote import footprint_node_frame

        digests = {}
        sources = {}
        for name in ("base", "rot30", "back_rot90", "flip_lr"):
            pcb = PCB.load(FIXTURES / "fp_zone_transform" / f"{name}.kicad_pcb")
            for fp in pcb.footprints:
                frame = footprint_node_frame(fp._sexp_node)
                normalized = normalize_footprint(fp._sexp_node, copper_layers=2)
                digests[name] = normalized.digest
                sources[name] = frame
        assert len(set(digests.values())) == 1
        assert sources["rot30"][2] == 30.0 and not sources["rot30"][3]
        assert sources["back_rot90"][3] and sources["flip_lr"][3]

    def test_pose_nets_uuids_and_fields_are_not_geometry(self):
        front = normalize_footprint(parse_string(_placed("U1", 10, 10, 0)), copper_layers=2)
        back = normalize_footprint(
            parse_string(_placed("U9", 70, 70, 133, back=True, net=2)), copper_layers=2
        )
        assert front.digest == back.digest
        node_text = front.node.to_string()
        assert "(path" not in node_text and "(at 10 10" not in node_text
        assert 'property "Reference" "U1"' not in node_text
        assert "(net " not in node_text

    def test_back_side_layers_are_swapped_back_to_the_front(self):
        normalized = normalize_footprint(
            parse_string(_placed("U4", 20, 40, 0, back=True)), copper_layers=2
        )
        layers = {
            atom.value
            for pad in normalized.node.find_children("pad")
            for atom in pad.find_child("layers").children
        }
        assert layers == {"F.Cu", "F.Paste", "F.Mask"}
        lines = normalized.node.find_children("fp_line")
        assert {line.find_child("layer").get_string(0) for line in lines} == {"F.SilkS"}
        # the back instance stored the two lines at y = -0.9 / +0.9 mirrored; both are back
        assert {
            (line.find_child("start").get_float(0), line.find_child("start").get_float(1))
            for line in lines
        } == {
            (-1.6, -0.9),
            (-1.6, 0.9),
        }
        pad = normalized.node.find_children("pad")[0]
        assert pad.find_child("at").get_float(0) == pytest.approx(-0.8)
        assert (pad.find_child("at").get_float(2) or 0.0) == 0.0

    def test_library_id_is_not_part_of_the_geometry(self):
        a = normalize_footprint(parse_string(WIDGET), copper_layers=2)
        b = normalize_footprint(
            parse_string(WIDGET.replace('"Acme:Widget"', '"Other:Widget"')), copper_layers=2
        )
        assert a.digest == b.digest

    def test_a_changed_pad_is_a_different_land_pattern(self):
        a = normalize_footprint(parse_string(WIDGET), copper_layers=2)
        b = normalize_footprint(parse_string(_edited_library(pad_width=0.9)), copper_layers=2)
        assert a.digest != b.digest
        differences = describe_difference(a.node, b.node)
        pads = [d for d in differences if d.kind == "pad"]
        assert {d.subject for d in pads} == {'"1" size', '"2" size'}
        assert pads[0].before == "(size 0.8 0.95)" and pads[0].after == "(size 0.9 0.95)"

    def test_a_wider_stroke_is_a_different_land_pattern(self):
        a = normalize_footprint(parse_string(WIDGET), copper_layers=2)
        b = normalize_footprint(parse_string(_edited_library(stroke=0.2)), copper_layers=2)
        assert a.digest != b.digest
        differences = [d for d in describe_difference(a.node, b.node) if d.kind == "fp_line"]
        # each line is paired with itself and reported with the token that changed
        assert [d.subject for d in differences] == ["F.SilkS stroke"] * 2
        assert {(d.before, d.after) for d in differences} == {
            ('(stroke (type "solid") (width 0.12))', '(stroke (type "solid") (width 0.2))')
        }
        # a line that exists on one side only is reported as such
        extra = parse_string(
            WIDGET.replace(
                "\t(attr smd)",
                '\t(fp_line (start -1 -1) (end 1 1) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))\n\t(attr smd)',
            )
        )
        moved = [
            d
            for d in describe_difference(a.node, normalize_footprint(extra, copper_layers=2).node)
            if d.kind == "fp_line"
        ]
        assert len(moved) == 1 and moved[0].before is None and moved[0].subject == "F.SilkS"

    def test_nanometre_placement_noise_does_not_split_a_group(self):
        noisy = WIDGET.replace("(at -0.8 0)", "(at -0.800001 0.000001)").replace(
            "(start -1.6 -0.9)", "(start -1.600001 -0.899999)"
        )
        assert (
            normalize_footprint(parse_string(noisy), copper_layers=2).digest
            == normalize_footprint(parse_string(WIDGET), copper_layers=2).digest
        )
        assert placement_noise(
            normalize_footprint(parse_string(noisy), copper_layers=2).node
        ) < placement_noise(parse_string(noisy))

    def test_authored_sub_micron_coordinates_are_kept_exactly(self):
        authored = WIDGET.replace("(start -1.6 -0.9)", "(start -0.633605 -1.3375)")
        normalized = normalize_footprint(parse_string(authored), copper_layers=2)
        start = normalized.node.find_children("fp_line")[0].find_child("start")
        assert start.get_float(0) == pytest.approx(-0.633605)
        assert start.get_float(1) == pytest.approx(-1.3375)

    def test_pcbnew_token_upgrades_do_not_split_a_group(self):
        a = normalize_footprint(
            parse_string(WIDGET.replace("(attr smd)", "(attr smd dnp exclude_from_bom)")),
            copper_layers=2,
        )
        b = normalize_footprint(parse_string(WIDGET), copper_layers=2)
        assert a.digest == b.digest  # dnp is component-instance data

    def test_placement_noise_scores_a_rotated_instance_above_an_unrotated_one(self):
        quiet = normalize_footprint(parse_string(_placed("U1", 10, 10, 0)), copper_layers=2)
        # what pcbnew leaves on every coordinate of a footprint it rotated by 30 degrees
        noisy = (
            _placed("U2", 10, 10, 30)
            .replace("(at -0.8 0 30)", "(at -0.800001 0.000001 30)")
            .replace("(at 0.8 0 30)", "(at 0.799999 -0.000001 30)")
        )
        rotated = normalize_footprint(parse_string(noisy), copper_layers=2)
        assert rotated.noise > quiet.noise
        assert rotated.digest == quiet.digest

    def test_pcbnew_text_boxes_knockout_angles_and_inner_copper_poses_normalize(self):
        """pcbnew 10.0.6 poses carrying knockout/rotated boxes and In1.Cu text share one digest."""
        pcb = PCB.load(PCBNEW_PROMOTE_GOLDEN)
        by_ref = {fp.reference: fp._sexp_node for fp in pcb.footprints}
        digests = {
            ref: normalize_footprint(by_ref[ref], copper_layers=4).digest
            for ref in ("U1", "U2", "U3", "U4")
        }
        assert len(set(digests.values())) == 1
        # U4's 30-deg rotated box aligned with sheet axes at -150 deg, so pcbnew
        # serialized it as (start)/(end) + (angle 150) rather than (pts ...).
        u4_rot30 = next(
            box for box in by_ref["U4"].find_children("fp_text_box") if box.get_string(0) == "ROT30"
        )
        assert u4_rot30.find_child("start") is not None
        assert u4_rot30.find_child("angle").get_float(0) == 150.0
        # Back-side U3/U4 moved In1.Cu text to In2.Cu with (justify ... mirror),
        # while Cmts.User kept its un-mirrored justify.
        u3_in = next(
            t for t in by_ref["U3"].find_children("fp_text") if t.get_string(1) == "IN1_TXT"
        )
        assert u3_in.find_child("layer").get_string(0) == "In2.Cu"
        assert "mirror" in u3_in.find_child("effects").find_child("justify").to_string()
        u3_cmts = next(
            t for t in by_ref["U3"].find_children("fp_text") if t.get_string(1) == "CMTS_TXT"
        )
        assert u3_cmts.find_child("effects").find_child("justify") is None
        # J1 (front) and J2 (FLIP_DIRECTION_TOP_BOTTOM) with In1.Cu text also match,
        # and a 2-layer In1.Cu flip (layer stays In1.Cu, mirror still toggles) matches too.
        assert (
            normalize_footprint(by_ref["J1"], copper_layers=4).digest
            == normalize_footprint(by_ref["J2"], copper_layers=4).digest
        )
        j2_two_layer = parse_string(by_ref["J2"].to_string().replace('"In2.Cu"', '"In1.Cu"'))
        assert (
            normalize_footprint(by_ref["J1"], copper_layers=2).digest
            == normalize_footprint(j2_two_layer, copper_layers=2).digest
        )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


class TestReport:
    def test_identical_instances_across_poses_form_one_group(self, tmp_path):
        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        report = build_report(pcb)
        assert len(report.groups) == 1
        group = report.groups[0]
        assert group.count == 8
        assert group.references == [ref for ref, *_ in POSES]
        assert group.library_status == "not_found"
        assert group.promotable
        assert {member.side for member in group.members} == {"F", "B"}
        assert group.source == "U1"  # least placement noise

    def test_a_divergent_instance_is_reported_not_merged(self, tmp_path):
        footprints = _edited_group()
        footprints.append(_placed("U9", 80, 20, 0, library=_edited_library(pad_width=0.9)))
        pcb, _ = _write_project(tmp_path, footprints, [ref for ref, *_ in POSES] + ["U9"])
        report = build_report(pcb)
        by_ref = {
            group.references[0] if group.count == 1 else None: group for group in report.groups
        }
        main = next(group for group in report.groups if group.count == 8)
        odd = next(group for group in report.groups if group.references == ["U9"])
        assert main.divergent_from is None and main.promotable
        assert odd.divergent_from == main.id
        assert not odd.promotable
        assert [d.subject for d in odd.divergence] == ['"1" size', '"2" size']
        assert by_ref.get("U9") is odd

    def test_pcbnew_knockout_and_text_box_angle_differences_diverge(self, tmp_path):
        """pcbnew-saved knockout and text-box angle differences split groups instead of merging."""
        report = build_report(PCBNEW_PROMOTE_GOLDEN)
        main = next(g for g in report.groups if set(g.references) == {"U1", "U2", "U3", "U4"})
        inner_pair = next(g for g in report.groups if set(g.references) == {"J1", "J2"})
        assert main.promotable and inner_pair.promotable

        by_single = {g.references[0]: g for g in report.groups if g.count == 1}
        assert set(by_single) == {"U5", "U6", "U7", "U8"}
        for ref, odd in by_single.items():
            assert not odd.promotable and odd.divergent_from == main.id, ref

        assert [(d.kind, d.subject, d.before, d.after) for d in by_single["U5"].divergence] == [
            ("fp_text_box", "F.SilkS knockout", '(knockout "yes")', None)
        ]
        assert [(d.kind, d.subject, d.before, d.after) for d in by_single["U6"].divergence] == [
            ("fp_text_box", "F.SilkS angle", "(angle 90)", None)
        ]
        assert {d.subject for d in by_single["U7"].divergence} == {"F.SilkS angle", "F.SilkS pts"}
        assert [(d.kind, d.subject, d.before, d.after) for d in by_single["U8"].divergence] == [
            ("fp_text", "F.SilkS layer", '(layer "F.SilkS" "knockout")', '(layer "F.SilkS")')
        ]

        # Three-board matrix using pcbnew-saved U1 (knockout) and U5 (ordinary):
        pcb = PCB.load(PCBNEW_PROMOTE_GOLDEN)
        fp_nodes = {fp.reference: fp._sexp_node for fp in pcb.footprints}
        layers_node = pcb._sexp.find_child("layers")

        def group_summary(
            name: str, first_ref: str, second_ref: str
        ) -> list[tuple[str, int, bool]]:
            import copy

            root = parse_string('(kicad_pcb (version 20241229) (generator "test"))')
            root.append(copy.deepcopy(layers_node))
            for idx, src_ref in enumerate((first_ref, second_ref), start=1):
                clone = copy.deepcopy(fp_nodes[src_ref])
                clone.find_child("uuid").set_value(0, _uid(f"{name}:{idx}"))
                for prop in clone.find_children("property"):
                    if prop.get_string(0) == "Reference":
                        prop.set_value(1, f"Q{idx}")
                root.append(clone)
            board_path = tmp_path / f"{name}.kicad_pcb"
            board_path.write_text(root.to_string() + "\n", encoding="utf-8")
            rep = build_report(board_path)
            return [(g.id, g.count, g.promotable) for g in rep.groups]

        ord_ord = group_summary("ord_ord", "U5", "U5")
        ord_ko = group_summary("ord_ko", "U5", "U1")
        ko_ko = group_summary("ko_ko", "U1", "U1")
        assert len(ord_ord) == 1 and ord_ord[0][1:] == (2, True)
        assert len(ko_ko) == 1 and ko_ko[0][1:] == (2, True)
        assert ord_ord[0][0] != ko_ko[0][0]
        assert len(ord_ko) == 2 and all(count == 1 and not prom for _, count, prom in ord_ko)

    def test_a_single_instance_is_not_offered(self, tmp_path):
        pcb, _ = _write_project(tmp_path, [_placed("U1", 20, 20, 0)], ["U1"])
        report = build_report(pcb)
        assert report.groups[0].count == 1
        assert not report.groups[0].promotable
        assert "single" in report.groups[0].reason
        assert report.promotable == []

    def test_group_matching_its_library_is_not_promotable(self, tmp_path):
        footprints = [_placed(ref, x, y, rot, back=back) for ref, x, y, rot, back in POSES]
        pcb, _ = _write_project(tmp_path, footprints, [ref for ref, *_ in POSES])
        (tmp_path / "proj" / "Acme.pretty").mkdir()
        (tmp_path / "proj" / "Acme.pretty" / "Widget.kicad_mod").write_text(
            WIDGET, encoding="utf-8"
        )
        register_footprint_library(
            tmp_path / "proj" / "fp-lib-table", "Acme", "${KIPRJMOD}/Acme.pretty"
        )
        report = build_report(pcb)
        group = report.groups[0]
        assert group.library_status == "match"
        assert group.library_path == tmp_path / "proj" / "Acme.pretty" / "Widget.kicad_mod"
        assert group.project_local
        assert not group.promotable
        assert "matches" in group.reason

    def test_library_differences_are_described(self, tmp_path):
        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        (tmp_path / "proj" / "Acme.pretty").mkdir()
        (tmp_path / "proj" / "Acme.pretty" / "Widget.kicad_mod").write_text(
            WIDGET, encoding="utf-8"
        )
        register_footprint_library(
            tmp_path / "proj" / "fp-lib-table", "Acme", "${KIPRJMOD}/Acme.pretty"
        )
        group = build_report(pcb).groups[0]
        assert group.library_status == "mismatch"
        assert {d.kind for d in group.library_differences} == {"fp_line"}

    def test_find_group_accepts_a_unique_prefix(self, tmp_path):
        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        report = build_report(pcb)
        group = report.groups[0]
        assert report.find_group(group.id) is group
        assert report.find_group(group.id[:6]) is group
        assert report.find_group("zzzz") is None

    def test_report_json_document(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        data = report_to_dict(build_report(pcb))
        json.dumps(data)
        assert data["summary"] == {
            "footprints": 8,
            "library_ids": 1,
            "groups": 1,
            "promotable": 1,
            "divergent": 0,
            "singletons": 0,
            "library_mismatches": 0,
        }
        assert data["schematic"] == str(sch)
        assert data["groups"][0]["members"][3] == {
            "reference": "U4",
            "side": "B",
            "rotation": 0.0,
            "position": [20.0, 40.0],
        }


def test_find_project_root_prefers_the_nearest_project():
    assert (
        find_project_root(FIXTURES / "projects" / "test_project.kicad_pcb") == FIXTURES / "projects"
    )
    assert find_project_root(FIXTURES / "board06_j1_usb2.kicad_pcb") == FIXTURES


# ---------------------------------------------------------------------------
# Manufacturing-layer comparison
# ---------------------------------------------------------------------------


class TestCompare:
    def test_a_placed_library_footprint_matches_its_instance_at_every_pose(self):
        library = parse_string(WIDGET)
        for ref, x, y, rot, back in POSES:
            after = place_footprint(library, (x, y, rot, back), copper_layers=2)
            layers = compare_placed(
                parse_string(_placed(ref, x, y, rot, back=back)), after, copper_layers=2
            )
            assert all(layer.identical for layer in layers), ref
            side = "B" if back else "F"
            assert {layer.layer for layer in layers} >= {
                f"{side}.Cu",
                f"{side}.Mask",
                f"{side}.Paste",
                f"{side}.SilkS",
                f"{side}.Fab",
                "(3D models)",
            }

    def test_fields_are_not_part_of_the_comparison(self):
        library = parse_string(WIDGET)
        instance = parse_string(_placed("R99", 5, 5, 0))
        layers = compare_placed(
            instance, place_footprint(library, (5, 5, 0.0, False)), copper_layers=2
        )
        assert all(layer.identical for layer in layers)

    def test_a_changed_land_shows_on_the_copper_paste_and_mask_layers(self):
        library = parse_string(WIDGET.replace("(size 0.8 0.95)", "(size 0.9 0.95)"))
        instance = parse_string(_placed("U1", 5, 5, 0))
        layers = compare_placed(
            instance, place_footprint(library, (5, 5, 0.0, False)), copper_layers=2
        )
        by_layer = {layer.layer: layer for layer in layers}
        assert not by_layer["F.Cu"].identical
        assert not by_layer["F.Paste"].identical
        assert not by_layer["F.Mask"].identical
        assert by_layer["F.SilkS"].identical
        assert len(by_layer["F.Cu"].only_before) == 2 and len(by_layer["F.Cu"].only_after) == 2

    def test_knockout_and_text_box_angle_differences_show_on_silkscreen_layer(self):
        report = build_report(PCBNEW_PROMOTE_GOLDEN)
        main = next(g for g in report.groups if set(g.references) == {"U1", "U2", "U3", "U4"})
        lib_node = build_library_footprint(main.normalized, "Proj:Widget_ko", "Acme:Widget")
        for member in main.members:
            placed = place_footprint(lib_node, member.frame, copper_layers=report.copper_layers)
            layers = compare_placed(member.node, placed, copper_layers=report.copper_layers)
            assert all(layer.identical for layer in layers), member.reference
        for ref in ("U5", "U6", "U7", "U8"):
            odd = next(g for g in report.groups if g.references == [ref]).members[0]
            placed = place_footprint(lib_node, odd.frame, copper_layers=report.copper_layers)
            by_layer = {
                layer.layer: layer
                for layer in compare_placed(odd.node, placed, copper_layers=report.copper_layers)
            }
            assert not by_layer["F.SilkS"].identical, ref
            assert by_layer["F.Cu"].identical, ref


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _apply(tmp_path, pcb, sch, **kwargs):
    report = build_report(pcb)
    group = next(group for group in report.groups if group.count >= 2)
    return apply_promotion(report, group.id, "Proj:Widget_silk", schematic=sch, **kwargs), group


class TestApply:
    def test_apply_rebinds_pcb_and_schematic_together_and_registers_the_library(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        before = {
            fp.reference: (fp.position, fp.rotation, fp.layer) for fp in PCB.load(pcb).footprints
        }
        result, group = _apply(tmp_path, pcb, sch)
        assert result.ok, result.error
        assert (
            result.library_footprint == tmp_path / "proj" / "Proj.pretty" / "Widget_silk.kicad_mod"
        )
        assert result.library_footprint.is_file()
        assert result.fp_lib_table == tmp_path / "proj" / "fp-lib-table"
        assert result.fp_lib_table_registered
        assert (
            '(lib (name "Proj") (type "KiCad") (uri "${KIPRJMOD}/Proj.pretty")'
            in result.fp_lib_table.read_text()
        )
        assert result.schematic_changed == 8 and result.pcb_written

        board = PCB.load(pcb)
        assert {fp.name for fp in board.footprints} == {"Proj:Widget_silk"}
        assert set(before) == {fp.reference for fp in board.footprints}
        for fp in board.footprints:
            assert (fp.position, fp.rotation, fp.layer) == before[fp.reference]
            assert fp.path  # symbol link kept
        sch_text = sch.read_text(encoding="utf-8")
        assert sch_text.count('(property "Footprint" "Proj:Widget_silk"') == 8
        assert '(property "Footprint" "Acme:Widget"' not in sch_text
        assert '(symbol "Acme:Widget"' in sch_text  # the lib_symbols entry stays

    def test_written_footprint_keeps_lands_model_and_attribution(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        text = result.library_footprint.read_text(encoding="utf-8")
        root = parse_string(text)
        assert root.get_string(0) == "Widget_silk"
        assert root.find_child("layer").get_string(0) == "F.Cu"
        assert root.find_child("descr").get_string(0).startswith("Widget SMD 0603")
        assert root.find_child("tags").get_string(0) == "widget test"
        assert root.find_child("model").get_string(0).endswith("Acme.3dshapes/Widget.step")
        assert root.find_child("model").find_child("rotate").find_child("xyz").get_float(2) == 90.0
        assert [pad.get_string(0) for pad in root.find_children("pad")] == ["1", "2"]
        assert all(
            line.find_child("stroke").find_child("width").get_float(0) == 0.2
            for line in root.find_children("fp_line")
        )
        # upstream attribution: the source library id, in a hidden field
        source = next(
            p for p in root.find_children("property") if p.get_string(0) == SOURCE_PROPERTY
        )
        assert source.get_string(1) == "Acme:Widget"
        assert source.find_child("hide") is not None
        # no component-instance data in the library file, no shared identity with the board
        assert root.find_child("path") is None and root.find_child("at") is None
        assert "(net " not in text
        board_uuids = {n.get_string(0) for n in PCB.load(pcb)._sexp.iter_all() if n.name == "uuid"}
        lib_uuids = {n.get_string(0) for n in root.iter_all() if n.name == "uuid"}
        assert lib_uuids and not (lib_uuids & board_uuids)

    def test_layer_comparison_is_reported_per_instance(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, group = _apply(tmp_path, pcb, sch, backup=False)
        assert [ref for ref, _ in result.comparisons] == group.references
        for reference, layers in result.comparisons:
            side = "B" if reference in {"U4", "U5", "U6", "U7"} else "F"
            assert layers and all(layer.identical for layer in layers), reference
            assert {
                f"{side}.Cu",
                f"{side}.Mask",
                f"{side}.Paste",
                f"{side}.SilkS",
                f"{side}.Fab",
            } <= {layer.layer for layer in layers}

    def test_group_members_follow_the_reminted_identities(self):
        normalized = normalize_footprint(parse_string(WIDGET), copper_layers=2)
        normalized.node.append(
            parse_string(
                '(group "outline" (members "33333333-3333-4333-8333-333333333333"'
                ' "44444444-4444-4444-8444-444444444444"))'
            )
        )
        node = build_library_footprint(normalized, "Proj:Widget", "Acme:Widget")
        uuids = [n.get_string(0) for n in node.iter_all() if n.name == "uuid"]
        assert len(uuids) == len(set(uuids))  # all fresh, no duplicates
        assert not set(uuids) & {
            "33333333-3333-4333-8333-333333333333",
            "44444444-4444-4444-8444-444444444444",
        }
        members = [a.value for a in node.find_child("group").find_child("members").children]
        line_uuids = [
            line.find_child("uuid").get_string(0) for line in node.find_children("fp_line")
        ]
        assert sorted(members) == sorted(line_uuids)
        assert (
            build_library_footprint(normalized, "Proj:Widget", "Acme:Widget").to_string()
            == node.to_string()
        )

    def test_result_json_document(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        data = result_to_dict(result)
        assert data["ok"] and data["source_instance"] == "U1" and data["schematic_changed"] == 8
        assert all(entry["identical"] for entry in data["layer_comparison"])
        json.dumps(data)

    def test_rerunning_the_report_shows_no_remaining_divergence(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        assert result.ok
        report = build_report(pcb)
        assert len(report.groups) == 1
        group = report.groups[0]
        assert group.lib_id == "Proj:Widget_silk"
        assert group.library_status == "match" and group.divergent_from is None
        assert group.project_local and not group.promotable
        assert report_to_dict(report)["summary"]["library_mismatches"] == 0

    def test_apply_writes_nothing_when_a_layer_would_differ(self, tmp_path, monkeypatch):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        before_pcb, before_sch = pcb.read_text(encoding="utf-8"), sch.read_text(encoding="utf-8")
        import kicad_tools.library.promote as promote_module

        real_place = promote_module.place_footprint

        def drifting(lib_node, frame, *, copper_layers=2):
            node = real_place(lib_node, frame, copper_layers=copper_layers)
            node.append(
                parse_string(
                    '(fp_line (start -9 -9) (end 9 -9) (stroke (width 0.2) (type solid)) (layer "F.SilkS"))'
                )
            )
            return node

        monkeypatch.setattr(promote_module, "place_footprint", drifting)
        result, _ = _apply(tmp_path, pcb, sch)
        monkeypatch.undo()
        assert not result.ok and "manufacturing layers" in result.error
        assert [ref for ref, _ in result.differences] == [ref for ref, *_ in POSES]
        silk = next(layer for layer in result.differences[0][1] if layer.layer == "F.SilkS")
        assert len(silk.only_after) == 1 and not silk.only_before
        assert pcb.read_text(encoding="utf-8") == before_pcb
        assert sch.read_text(encoding="utf-8") == before_sch
        assert not (tmp_path / "proj" / "Proj.pretty").exists()
        assert not (tmp_path / "proj" / "fp-lib-table").exists()

    def test_dry_run_runs_every_check_and_writes_nothing(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        before_pcb, before_sch = pcb.read_text(encoding="utf-8"), sch.read_text(encoding="utf-8")
        result, _ = _apply(tmp_path, pcb, sch, write=False)
        assert result.ok and len(result.comparisons) == 8
        assert (
            result.library_footprint == tmp_path / "proj" / "Proj.pretty" / "Widget_silk.kicad_mod"
        )
        assert not result.library_footprint.exists() and not result.pcb_written
        assert (
            pcb.read_text(encoding="utf-8") == before_pcb
            and sch.read_text(encoding="utf-8") == before_sch
        )

    def test_refuses_a_group_of_one(self, tmp_path):
        pcb, sch = _write_project(tmp_path, [_placed("U1", 20, 20, 0)], ["U1"])
        result = apply_promotion(
            build_report(pcb), build_report(pcb).groups[0].id, "Proj:Widget", schematic=sch
        )
        assert not result.ok and "single instance" in result.error
        assert not (tmp_path / "proj" / "Proj.pretty").exists()

    def test_refuses_a_group_that_already_matches_its_library(self, tmp_path):
        pcb, sch = _write_project(
            tmp_path,
            [_placed(ref, x, y, rot) for ref, x, y, rot, _ in POSES],
            [r for r, *_ in POSES],
        )
        (tmp_path / "proj" / "Acme.pretty").mkdir()
        (tmp_path / "proj" / "Acme.pretty" / "Widget.kicad_mod").write_text(
            WIDGET, encoding="utf-8"
        )
        register_footprint_library(
            tmp_path / "proj" / "fp-lib-table", "Acme", "${KIPRJMOD}/Acme.pretty"
        )
        report = build_report(pcb)
        result = apply_promotion(report, report.groups[0].id, "Proj:Widget", schematic=sch)
        assert not result.ok and "already matches" in result.error
        assert not (tmp_path / "proj" / "Proj.pretty").exists()

    def test_promoting_under_the_current_lib_id_only_refreshes_the_library(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        assert result.ok
        board = PCB.load(pcb)
        for fp in board.footprints:
            for line in fp._sexp_node.find_children("fp_line"):
                line.find_child("stroke").find_child("width").set_value(0, 0.3)
        board.save(pcb)
        before_pcb, before_sch = pcb.read_text(encoding="utf-8"), sch.read_text(encoding="utf-8")
        again = apply_promotion(
            build_report(pcb),
            build_report(pcb).groups[0].id,
            "Proj:Widget_silk",
            schematic=sch,
            overwrite=True,
            backup=False,
        )
        assert again.ok, again.error
        assert not again.pcb_written and again.schematic_changed == 0
        assert "(width 0.3)" in again.library_footprint.read_text(encoding="utf-8")
        assert (
            pcb.read_text(encoding="utf-8") == before_pcb
            and sch.read_text(encoding="utf-8") == before_sch
        )

    def test_refuses_a_name_collision_unless_overwrite_is_given(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        assert result.ok
        # edit the instances again and promote once more under the same name
        board = PCB.load(pcb)
        for fp in board.footprints:
            for line in fp._sexp_node.find_children("fp_line"):
                line.find_child("stroke").find_child("width").set_value(0, 0.3)
        board.save(pcb)
        report = build_report(pcb)
        group = report.groups[0]
        assert group.library_status == "mismatch" and group.count == 8
        refused = apply_promotion(report, group.id, "Proj:Widget_silk", schematic=sch)
        assert not refused.ok and "already exists" in refused.error
        assert (
            "(width 0.2)"
            in (tmp_path / "proj" / "Proj.pretty" / "Widget_silk.kicad_mod").read_text()
        )
        forced = apply_promotion(
            report, group.id, "Proj:Widget_silk", schematic=sch, overwrite=True, backup=False
        )
        assert forced.ok, forced.error
        assert (
            "(width 0.3)"
            in (tmp_path / "proj" / "Proj.pretty" / "Widget_silk.kicad_mod").read_text()
        )

    @pytest.mark.parametrize(
        "name, fragment",
        [
            ("Widget", "Lib:Name"),
            ("Proj:Bad Name", "footprint name"),
            ("Proj:Bad/Name", "footprint name"),
            ("Bad Nick:Widget", "nickname"),
            ("${X}:Widget", "nickname"),
        ],
    )
    def test_refuses_malformed_names(self, tmp_path, name, fragment):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        report = build_report(pcb)
        result = apply_promotion(report, report.groups[0].id, name, schematic=sch)
        assert not result.ok and fragment in result.error
        assert not (tmp_path / "proj" / "Proj.pretty").exists()

    def test_refuses_a_project_library_whose_uri_does_not_resolve(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        register_footprint_library(
            tmp_path / "proj" / "fp-lib-table", "Proj", "${MISSING_VAR}/Proj.pretty"
        )
        report = build_report(pcb)
        result = apply_promotion(report, report.groups[0].id, "Proj:Widget_silk", schematic=sch)
        assert not result.ok and "does not resolve" in result.error
        assert not (tmp_path / "proj" / "Proj.pretty").exists()

    def test_uses_an_existing_project_library_registration(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        (tmp_path / "proj" / "Lands").mkdir()
        register_footprint_library(tmp_path / "proj" / "fp-lib-table", "Proj", "${KIPRJMOD}/Lands")
        result, _ = _apply(tmp_path, pcb, sch, backup=False)
        assert result.ok, result.error
        assert result.library_footprint == tmp_path / "proj" / "Lands" / "Widget_silk.kicad_mod"
        assert not result.fp_lib_table_registered
        assert (tmp_path / "proj" / "fp-lib-table").read_text().count('(name "Proj")') == 1

    def test_refuses_when_a_schematic_symbol_is_missing(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES][:-1])
        result, _ = _apply(tmp_path, pcb, sch)
        assert not result.ok and "no symbol" in result.error and "U8" in result.error
        assert not (tmp_path / "proj" / "Proj.pretty").exists()

    def test_refuses_without_a_schematic_unless_every_instance_is_board_only(self, tmp_path):
        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, group = _apply(tmp_path, pcb, pcb.with_name("missing.kicad_sch"))
        assert not result.ok and "--schematic" in result.error
        board_only = [
            _placed(
                ref,
                x,
                y,
                rot,
                back=back,
                library=_edited_library().replace("(attr smd)", "(attr smd board_only)"),
            )
            for ref, x, y, rot, back in POSES
        ]
        pcb2, _ = _write_project(tmp_path / "b", board_only, [])
        report = build_report(pcb2)
        result = apply_promotion(report, report.groups[0].id, "Proj:Widget_silk", write=True)
        assert result.ok, result.error
        assert result.schematic is None and result.schematic_changed == 0
        assert {fp.name for fp in PCB.load(pcb2).footprints} == {"Proj:Widget_silk"}

    def test_schematic_backup_is_written_unless_disabled(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        result, _ = _apply(tmp_path, pcb, sch)
        assert result.ok
        backups = list(tmp_path.joinpath("proj").glob("board_backup_*.kicad_sch"))
        assert len(backups) == 1 and "Acme:Widget" in backups[0].read_text(encoding="utf-8")

    @pytest.mark.parametrize("backup", [True, False])
    def test_read_only_schematic_leaves_promotion_retryable(self, tmp_path, backup):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        sheets = tmp_path / "schematics"
        sheets.mkdir()
        sch = sch.rename(sheets / sch.name)
        originals = pcb.read_bytes(), sch.read_bytes()
        report = build_report(pcb)
        group = report.groups[0]
        options = {"schematic": sch, "backup": backup}
        sch.chmod(0o444)
        sheets.chmod(0o555)
        try:
            if os.access(sch, os.W_OK):
                pytest.skip("the process can write a read-only schematic")
            failed = apply_promotion(report, group.id, "Proj:Reviewed", **options)
        finally:
            sheets.chmod(0o755)
            sch.chmod(0o644)
        assert not failed.ok and failed.error
        assert not failed.pcb_written and failed.schematic_changed == 0
        assert (pcb.read_bytes(), sch.read_bytes()) == originals
        assert not (pcb.parent / "Proj.pretty").exists()
        assert not (pcb.parent / "fp-lib-table").exists()
        assert list(sheets.iterdir()) == [sch]
        assert {member.footprint.name for member in group.members} == {"Acme:Widget"}

        fresh = build_report(pcb)
        assert fresh.groups[0].id == group.id
        retried = apply_promotion(fresh, group.id, "Proj:Reviewed", **options)
        assert retried.ok, retried.error
        assert retried.schematic_changed == len(POSES)
        assert {fp.name for fp in PCB.load(pcb).footprints} == {"Proj:Reviewed"}
        assert sch.read_text().count('(property "Footprint" "Proj:Reviewed"') == len(POSES)

    @pytest.mark.parametrize("overwrite", [True, False])
    def test_late_board_failure_restores_library_and_hierarchy(
        self, tmp_path, monkeypatch, overwrite
    ):
        from kicad_tools.core import package_publication

        refs = [ref for ref, *_ in POSES]
        pcb, root = _write_project(tmp_path, _edited_group(), refs[:4])
        child = _write_schematic(root.with_name("child.kicad_sch"), refs[4:])
        root.write_text(
            root.read_text().rstrip()[:-1] + '(sheet (property "Sheetfile" "child.kicad_sch")))\n'
        )
        table = pcb.parent / "fp-lib-table"
        target = pcb.parent / "Proj.pretty" / "Reviewed.kicad_mod"
        if overwrite:
            register_footprint_library(table, "Other", "${KIPRJMOD}/Other.pretty")
            target.parent.mkdir()
            target.write_bytes(b"an existing footprint owned by the project\n")
        before = {path: path.read_bytes() for path in pcb.parent.rglob("*") if path.is_file()}
        report = build_report(pcb)
        group = report.groups[0]
        claim = package_publication._claim_target

        def fail_last(path, *args, **kwargs):
            if path == pcb and kwargs.get("reserve"):
                assert target.read_bytes() != before.get(target)
                assert root.read_bytes() != before[root] and child.read_bytes() != before[child]
                raise OSError("interrupted board publication")
            return claim(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(package_publication, "_claim_target", fail_last)
            failed = apply_promotion(
                report, group.id, "Proj:Reviewed", schematic=root, overwrite=overwrite
            )
        assert not failed.ok and "interrupted board publication" in failed.error
        assert {
            path: path.read_bytes() for path in pcb.parent.rglob("*") if path.is_file()
        } == before
        assert target.parent.exists() == overwrite
        retried = apply_promotion(
            report, group.id, "Proj:Reviewed", schematic=root, overwrite=overwrite
        )
        assert retried.ok, retried.error
        assert retried.schematic_changed == len(refs)
        assert all(
            sheet.read_text().count('(property "Footprint" "Proj:Reviewed"') == 4
            for sheet in (root, child)
        )

    def test_board_saved_after_report_keeps_the_new_save(self, tmp_path):
        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        report = build_report(pcb)
        new_bytes = pcb.read_bytes() + b"\n"
        pcb.write_bytes(new_bytes)
        old_sheet = sch.read_bytes()
        result = apply_promotion(report, report.groups[0].id, "Proj:Reviewed", schematic=sch)
        assert not result.ok and "board changed" in result.error
        assert pcb.read_bytes() == new_bytes and sch.read_bytes() == old_sheet
        assert not (pcb.parent / "Proj.pretty").exists()
        assert not (pcb.parent / "fp-lib-table").exists()

    def test_apply_retains_pcbnew_knockout_rotated_boxes_and_inner_copper(self, tmp_path):
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "board.kicad_pro").write_text('{"board": {}}\n', encoding="utf-8")
        pcb = proj / "board.kicad_pcb"
        shutil.copy(PCBNEW_PROMOTE_GOLDEN, pcb)
        sch = _write_schematic(
            proj / "board.kicad_sch",
            ["U1", "U2", "U3", "U4", "U5", "U6", "U7", "U8", "J1", "J2"],
        )

        report = build_report(pcb)
        widget_group = next(
            g for g in report.promotable if set(g.references) == {"U1", "U2", "U3", "U4"}
        )
        result = apply_promotion(
            report, widget_group.id, "Project:KnockoutProbe", schematic=sch, backup=False
        )
        assert result.ok, result.error
        mod_text = result.library_footprint.read_text(encoding="utf-8")
        mod_root = parse_string(mod_text)
        boxes = {b.get_string(0): b for b in mod_root.find_children("fp_text_box")}
        assert boxes["KO"].find_child("knockout").get_string(0) == "yes"
        assert boxes["ROT30"].find_child("angle").get_float(0) == 30.0
        assert boxes["TA90"].find_child("angle").get_float(0) == 90.0
        # Every exported text-box polygon must be a non-self-intersecting perimeter (area2 > 0).
        for name, box in boxes.items():
            xy = [
                (pt.get_float(0), pt.get_float(1))
                for pt in box.find_child("pts").find_children("xy")
            ]
            area2 = sum(
                xy[i][0] * xy[(i + 1) % len(xy)][1] - xy[(i + 1) % len(xy)][0] * xy[i][1]
                for i in range(len(xy))
            )
            assert area2 > 0.0, name
        txt_ko = next(t for t in mod_root.find_children("fp_text") if t.get_string(1) == "TXT_KO")
        assert [c.value for c in txt_ko.find_child("layer").children] == ["F.SilkS", "knockout"]

        # Promote the 4-layer In1.Cu flipped pair too and confirm both groups match library on rerun.
        report2 = build_report(pcb)
        inner_group = next(g for g in report2.promotable if set(g.references) == {"J1", "J2"})
        inner_res = apply_promotion(
            report2, inner_group.id, "Project:InnerPair", schematic=sch, backup=False
        )
        assert inner_res.ok, inner_res.error
        assert "(knockout" not in inner_res.library_footprint.read_text(encoding="utf-8")

        after = build_report(pcb)
        promoted = [g for g in after.groups if g.lib_id.startswith("Project:")]
        assert len(promoted) == 2 and all(g.library_status == "match" for g in promoted)


# ---------------------------------------------------------------------------
# fp-lib-table registration
# ---------------------------------------------------------------------------


def _table_names(table_path):
    table = parse_string(table_path.read_text())
    return [str(n.get("name").get_first_atom()) for n in table.find_all("lib")]


class TestRegisterFootprintLibrary:
    def test_creates_table(self, tmp_path):
        table = tmp_path / "fp-lib-table"
        assert register_footprint_library(table, "Lands", "${KIPRJMOD}/Lands.pretty", "d")
        assert table.read_text().startswith("(fp_lib_table\n\t(version 7)")
        assert _table_names(table) == ["Lands"]
        assert "${KIPRJMOD}/Lands.pretty" in table.read_text()

    def test_appends_preserving_others_and_is_idempotent(self, tmp_path):
        table = tmp_path / "fp-lib-table"
        register_footprint_library(table, "a", "${KIPRJMOD}/a.pretty")
        assert register_footprint_library(table, "b", "${KIPRJMOD}/b.pretty")
        assert _table_names(table) == ["a", "b"]
        before = table.read_text()
        assert not register_footprint_library(table, "b", "${KIPRJMOD}/other.pretty")
        assert table.read_text() == before

    def test_malformed_and_wrong_root_raise_without_touching_the_file(self, tmp_path):
        table = tmp_path / "fp-lib-table"
        table.write_text("(fp_lib_table (lib")
        with pytest.raises(ValueError):
            register_footprint_library(table, "a", "x")
        assert table.read_text() == "(fp_lib_table (lib"
        table.write_text("(sym_lib_table (version 7))")
        with pytest.raises(ValueError):
            register_footprint_library(table, "a", "x")
        assert table.read_text() == "(sym_lib_table (version 7))"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_report_text(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        assert main(["footprint", "promote", str(pcb)]) == 0
        out = capsys.readouterr().out
        assert "Footprint promote report" in out
        assert "PROMOTABLE" in out and "1 promotable" in out
        assert re.search(r"members: U1, U2, U3, U4, U5, U6, U7, U8", out)
        assert "4 front; rotations" in out

    def test_report_json_is_a_single_document(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb, _ = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        assert main(["footprint", "promote", str(pcb), "--format", "json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["summary"]["promotable"] == 1 and data["groups"][0]["count"] == 8

    def test_apply_via_cli(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        report = main(["footprint", "promote", str(pcb), "--format", "json"])
        assert report == 0
        group = json.loads(capsys.readouterr().out)["groups"][0]["id"]
        assert (
            main(
                [
                    "footprint",
                    "promote",
                    str(pcb),
                    "--apply",
                    "--group",
                    group,
                    "--name",
                    "Proj:Widget_silk",
                    "--no-backup",
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "8 of 8 instances identical on every layer" in out
        assert "Changed 8 footprint(s)" in out
        assert {fp.name for fp in PCB.load(pcb).footprints} == {"Proj:Widget_silk"}
        assert sch.read_text(encoding="utf-8").count('"Proj:Widget_silk"') == 8

    def test_apply_json_and_dry_run(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        before = pcb.read_text(encoding="utf-8")
        group = build_report(pcb).groups[0].id
        rc = main(
            [
                "footprint",
                "promote",
                str(pcb),
                "--apply",
                "--group",
                group,
                "--name",
                "Proj:Widget_silk",
                "--dry-run",
                "--format",
                "json",
            ]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] and not data["pcb_written"] and len(data["layer_comparison"]) == 8
        assert pcb.read_text(encoding="utf-8") == before

    def test_apply_failure_exits_non_zero_without_writing(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb, sch = _write_project(tmp_path, _edited_group(), [ref for ref, *_ in POSES])
        before = pcb.read_text(encoding="utf-8")
        group = build_report(pcb).groups[0].id
        assert (
            main(
                [
                    "footprint",
                    "promote",
                    str(pcb),
                    "--apply",
                    "--group",
                    "zzzz",
                    "--name",
                    "Proj:Widget_silk",
                ]
            )
            == 1
        )
        assert "not in this board" in capsys.readouterr().err
        assert (
            main(
                [
                    "footprint",
                    "promote",
                    str(pcb),
                    "--apply",
                    "--group",
                    group,
                    "--name",
                    "not-a-lib-id",
                ]
            )
            == 1
        )
        assert "Lib:Name" in capsys.readouterr().err
        assert main(["footprint", "promote", str(pcb), "--apply", "--group", group]) == 1
        assert "--name" in capsys.readouterr().err
        assert pcb.read_text(encoding="utf-8") == before

    def test_missing_board(self, tmp_path, capsys):
        from kicad_tools.cli import main

        assert main(["footprint", "promote", str(tmp_path / "nope.kicad_pcb")]) == 1
        assert "not found" in capsys.readouterr().err
