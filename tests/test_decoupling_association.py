"""Exercise cap ownership on actual KiCad drawings with a shared power rail."""

import json
from uuid import NAMESPACE_URL, uuid5

import pytest


def uid(name):
    return str(uuid5(NAMESPACE_URL, "kct/association/" + name))


def make_sheet(path, parts, wires=(), *, children=(), global_rail=False):
    """Each part has its supply contact at (x, y) and return at (x, y+5.08).

    ``C*`` refs draw a ``Device:C``, ``X*`` refs an ``Oscillator:`` part with a
    ``power_in`` supply pin (its reference deliberately does not look like an
    IC, so only its lib id admits it), anything else a ``Test:IC``.
    """

    def lib(name, kind, first, second):
        return f'''(symbol "{name}" (in_bom yes) (on_board yes)
          (symbol "{name.split(":")[1]}_1_1"
            (pin {kind} line (at 0 0 270) (length 1.27) (name "{first}") (number "1"))
            (pin {kind} line (at 0 -5.08 90) (length 1.27) (name "{second}") (number "2"))))'''

    def label(net, x, y, key):
        return f'''({"global_label" if global_rail else "label"} "{net}" (at {x} {y} 0)
          (effects (font (size 1.27 1.27))) (uuid {uid(key)}))'''

    body = []
    for ref, x, y, rail, override in parts:
        is_cap = ref.startswith("C")
        is_osc = ref.startswith("X")
        lib_id = "Device:C" if is_cap else "Oscillator:Osc" if is_osc else "Test:IC"
        value = "100nF" if is_cap else "25MHz" if is_osc else "IC"
        field = f'(property "KCT_Decouples" "{override}" (at {x} {y} 0))' if override else ""
        body.extend(
            (
                f'''(symbol (lib_id "{lib_id}") (at {x} {y} 0) (unit 1)
              (in_bom yes) (on_board yes) (uuid {uid(ref)})
              (property "Reference" "{ref}" (at {x} {y} 0))
              (property "Value" "{value}" (at {x} {y} 0)) {field}
              (instances (project "{path.stem}" (path "/{uid(path.stem)}" (reference "{ref}") (unit 1)))))''',
                label(rail, x, y, ref + rail),
                label("GND", x, y + 5.08, ref + "GND"),
            )
        )
    for i, (x1, y1, x2, y2) in enumerate(wires):
        body.append(f"""(wire (pts (xy {x1} {y1}) (xy {x2} {y2}))
            (stroke (width 0) (type default)) (uuid {uid("wire" + str(i))}))""")
    for name, filename in children:
        body.append(f'''(sheet (at 152.4 50.8) (size 15.24 10.16) (uuid {uid(name)})
          (property "Sheetname" "{name}" (at 152.4 48.26 0))
          (property "Sheetfile" "{filename}" (at 152.4 63.5 0)))''')
    path.write_text(f"""(kicad_sch (version 20250114) (generator eeschema)
      (uuid {uid(path.stem)}) (paper "A4")
      (lib_symbols {lib("Device:C", "passive", "~", "~")} {lib("Test:IC", "power_in", "VDD", "GND")}
      {lib("Oscillator:Osc", "power_in", "VDD", "GND")})
      {" ".join(body)})""")
    return path


def two_ics(folder, *, override=None, swapped=False):
    return make_sheet(
        folder / "paired.kicad_sch",
        [
            ("U1", 50.8, 50.8, "+3V3", None),
            ("U2", 101.6, 50.8, "+3V3", None),
            ("C1", 106.68 if swapped else 55.88, 50.8, "+3V3", override),
            ("C2", 55.88 if swapped else 106.68, 50.8, "+3V3", None),
        ],
        [(50.8, 50.8, 55.88, 50.8), (101.6, 50.8, 106.68, 50.8)],
    )


def associations(path):
    from kicad_tools.placement.decoupling import schematic_cap_associations

    return {row.cap.reference: row for row in schematic_cap_associations(path)}


def make_soic_sheet(
    path, *, override=None, return_override=None, pin_types=None, grounded=(2, 3, 4)
):
    """SOIC-8 ``U3`` beside ``C49``: the land pattern from issue #11307.

    ``VDD`` is pin 6 and the cap is wired to it; ``GND`` is pin 2 on the
    opposite row, while the grounded ``REF`` input (pin 3) and reserved
    ``RSV`` land (pin 4) sit nearer the cap's ground pad.  ``pin_types``
    overrides a pin's electrical type and ``grounded`` picks which of pins
    2-4 carry the ``GND`` label.
    """
    pins = {
        "2": ("power_in", "GND"),
        "3": ("input", "REF"),
        "4": ("passive", "RSV"),
        "6": ("power_in", "VDD"),
    }
    for number, kind in (pin_types or {}).items():
        pins[number] = (kind, pins[number][1])
    at = {"2": (0, -5.08), "3": (2.54, -5.08), "4": (5.08, -7.62), "6": (0, 0)}
    soic_lib = (
        '(symbol "Test:SOIC" (in_bom yes) (on_board yes) (symbol "SOIC_1_1" '
        + " ".join(
            f"(pin {pins[n][0]} line (at {at[n][0]} {at[n][1]} 90) (length 1.27) "
            f'(name "{pins[n][1]}") (number "{n}"))'
            for n in sorted(pins)
        )
        + "))"
    )
    cap_lib = """(symbol "Device:C" (in_bom yes) (on_board yes) (symbol "C_1_1"
      (pin passive line (at 0 0 270) (length 1.27) (name "~") (number "1"))
      (pin passive line (at 0 -5.08 90) (length 1.27) (name "~") (number "2"))))"""

    def label(net, x, y, key):
        return f'''(label "{net}" (at {x} {y} 0)
          (effects (font (size 1.27 1.27))) (uuid {uid(key)}))'''

    def symbol(lib_id, ref, value, x, y, fields=()):
        props = " ".join(f'(property "{name}" "{val}" (at {x} {y} 0))' for name, val in fields)
        return f'''(symbol (lib_id "{lib_id}") (at {x} {y} 0) (unit 1)
          (in_bom yes) (on_board yes) (uuid {uid(ref)})
          (property "Reference" "{ref}" (at {x} {y} 0)) (property "Value" "{value}" (at {x} {y} 0))
          {props}
          (instances (project "{path.stem}" (path "/{uid(path.stem)}" (reference "{ref}") (unit 1)))))'''

    fields = []
    if override:
        fields.append(("KCT_Decouples", override))
    if return_override:
        fields.append(("KCT_Decouples_Return", return_override))
    body = [
        symbol("Test:SOIC", "U3", "IC", 50.8, 50.8),
        label("+3V3", 50.8, 50.8, "U3+3V3"),
        symbol("Device:C", "C49", "100nF", 55.88, 50.8, fields),
        label("+3V3", 55.88, 50.8, "C49+3V3"),
        label("GND", 55.88, 55.88, "C49GND"),
        f"""(wire (pts (xy 50.8 50.8) (xy 55.88 50.8))
          (stroke (width 0) (type default)) (uuid {uid("wire0")}))""",
    ]
    body.extend(
        label("GND", 50.8 + at[str(n)][0], 50.8 - at[str(n)][1], f"U3GND{n}") for n in grounded
    )
    path.write_text(f"""(kicad_sch (version 20250114) (generator eeschema)
      (uuid {uid(path.stem)}) (paper "A4") (lib_symbols {cap_lib} {soic_lib})
      {" ".join(body)})""")
    return path


def target(row):
    return (row.pin.reference, row.pin.pad) if row.pin else None


@pytest.mark.parametrize("swap", [False, True])
def test_two_ics_on_one_rail_follow_the_drawing(tmp_path, swap):
    rows = associations(two_ics(tmp_path, swapped=swap))
    assert target(rows["C1"]) == ("U2" if swap else "U1", "1")
    assert target(rows["C2"]) == ("U1" if swap else "U2", "1")
    assert rows["C1"].source == rows["C2"].source == "derived"
    assert rows["C1"].cap.supply_pad == "1"
    assert rows["C1"].net == "/+3V3"


def test_override_can_designate_the_other_ics_pin(tmp_path):
    rows = associations(two_ics(tmp_path, override="U2.1"))
    assert target(rows["C1"]) == target(rows["C2"]) == ("U2", "1")
    assert rows["C1"].source == "overridden"
    assert rows["C2"].source == "derived"


@pytest.mark.parametrize("field", ["U2.2", "U99.1", "U2"])
def test_unusable_override_is_visible_and_never_silently_repaired(tmp_path, field):
    row = associations(two_ics(tmp_path, override=field))["C1"]
    assert row.pin is None and row.source == "unassociated"
    assert field in row.reason


def test_lookalike_on_other_sheet_and_distant_pin_are_not_guessed(tmp_path):
    make_sheet(tmp_path / "child.kicad_sch", [("U2", 55.88, 50.8, "+3V3", None)], global_rail=True)
    path = make_sheet(
        tmp_path / "root.kicad_sch",
        [
            ("C1", 50.8, 50.8, "+3V3", None),
            ("U1", 127, 50.8, "+3V3", None),
        ],
        children=[("Interface", "child.kicad_sch")],
        global_rail=True,
    )
    row = associations(path)["C1"]
    assert row.pin is None and row.source == "unassociated" and row.reason


def test_oscillator_pin_is_a_valid_supply_target(tmp_path):
    """Issue #5995: an ``Oscillator:`` part is an association target, not only ``U*``."""
    path = make_sheet(
        tmp_path / "osc.kicad_sch",
        [
            ("C1", 55.88, 50.8, "+3V3", None),
            ("X1", 50.8, 50.8, "+3V3", None),
        ],
        [(50.8, 50.8, 55.88, 50.8)],
    )
    row = associations(path)["C1"]
    assert target(row) == ("X1", "1")
    assert row.source == "derived"


def test_near_label_can_associate_and_a_wired_pin_has_priority(tmp_path):
    parts = [
        ("C1", 50.8, 50.8, "+3V3", None),
        ("U1", 60.96, 50.8, "+3V3", None),
        ("U2", 50.8, 46.99, "+3V3", None),
    ]
    path = make_sheet(tmp_path / "labels.kicad_sch", parts)
    assert target(associations(path)["C1"]) == ("U2", "1")
    path = make_sheet(path, parts, [(50.8, 50.8, 60.96, 50.8)])
    assert target(associations(path)["C1"]) == ("U1", "1")


def test_equal_local_candidates_stay_unassociated(tmp_path):
    path = make_sheet(
        tmp_path / "tie.kicad_sch",
        [
            ("C1", 50.8, 50.8, "+3V3", None),
            ("U1", 45.72, 50.8, "+3V3", None),
            ("U2", 55.88, 50.8, "+3V3", None),
        ],
    )
    assert associations(path)["C1"].pin is None


@pytest.mark.parametrize("global_rail", [True, False])
def test_explicit_cross_sheet_target_requires_the_same_electrical_net(tmp_path, global_rail):
    make_sheet(
        tmp_path / "child.kicad_sch", [("U2", 50.8, 50.8, "+3V3", None)], global_rail=global_rail
    )
    path = make_sheet(
        tmp_path / "root.kicad_sch",
        [("C1", 50.8, 50.8, "+3V3", "U2.1")],
        children=[("Interface", "child.kicad_sch")],
        global_rail=global_rail,
    )
    row = associations(path)["C1"]
    assert target(row) == (("U2", "1") if global_rail else None)
    assert row.source == ("overridden" if global_rail else "unassociated")


def test_two_nearby_caps_can_designate_the_same_pin(tmp_path):
    path = make_sheet(
        tmp_path / "one-bank.kicad_sch",
        [
            ("U1", 50.8, 50.8, "+3V3", None),
            ("U2", 101.6, 50.8, "+3V3", None),
            ("C1", 45.72, 50.8, "+3V3", None),
            ("C2", 55.88, 50.8, "+3V3", None),
        ],
    )
    assert [target(row) for row in associations(path).values()] == [("U1", "1"), ("U1", "1")]


def test_reused_sheet_uses_its_annotated_references_and_local_net(tmp_path):
    child = make_sheet(
        tmp_path / "child.kicad_sch",
        [
            ("C1", 50.8, 50.8, "+3V3", None),
            ("U1", 55.88, 50.8, "+3V3", None),
        ],
    )
    drawing = child.read_text()
    for kind in ("C", "U"):
        default = f'(project "child" (path "/{uid("child")}" (reference "{kind}1") (unit 1)))'
        placements = " ".join(
            f'(path "/{uid("root")}/{uid(name)}" (reference "{kind}{n}") (unit 1))'
            for n, name in enumerate(("BankA", "BankB"), start=1)
        )
        assert default in drawing
        drawing = drawing.replace(default, f'(project "root" {placements})')
    child.write_text(drawing)
    root = make_sheet(
        tmp_path / "root.kicad_sch",
        [],
        children=[
            ("BankA", "child.kicad_sch"),
            ("BankB", "child.kicad_sch"),
        ],
    )
    rows = associations(root)
    assert [(target(r), r.sheet, r.net) for r in rows.values()] == [
        (("U1", "1"), "/BankA", "/BankA/+3V3"),
        (("U2", "1"), "/BankB", "/BankB/+3V3"),
    ]


def test_paired_and_swapped_drawings_have_identical_native_terminal_nets(tmp_path):
    import subprocess
    from xml.etree import ElementTree

    from kicad_tools.cli.runner import find_kicad_cli

    cli = find_kicad_cli()
    if cli is None:
        pytest.skip("requires the native KiCad netlist exporter")
    expected = {
        "/+3V3": {(r, "1") for r in ("C1", "C2", "U1", "U2")},
        "/GND": {(r, "2") for r in ("C1", "C2", "U1", "U2")},
    }
    for swapped in (False, True):
        path = two_ics(tmp_path, swapped=swapped)
        xml = path.with_suffix(".xml")
        subprocess.run(
            [
                str(cli),
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadxml",
                "-o",
                str(xml),
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
        native = {
            net.attrib["name"]: {
                (item.attrib["ref"], item.attrib["pin"]) for item in net.findall("node")
            }
            for net in ElementTree.parse(xml).findall("./nets/net")
        }
        assert native == expected
        assert target(associations(path)["C1"]) == ("U2" if swapped else "U1", "1")


def test_public_sch_output_explains_each_association(tmp_path, capsys):
    from kicad_tools.cli import main

    path = two_ics(tmp_path, override="U2.1")
    original = path.read_bytes()
    assert main(["sch", "decoupling", str(path), "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["associations"]
    assert {r["cap"]: (r["pin"], r["source"]) for r in rows} == {
        "C1": ("U2.1", "overridden"),
        "C2": ("U2.1", "derived"),
    }
    assert main(["sch", "decoupling", str(path)]) == 0
    rendered = capsys.readouterr().out
    assert "C1" in rendered and "U2.1" in rendered and "overridden" in rendered
    assert path.read_bytes() == original


# ---------------------------------------------------------------------------
# Routed-return target: the IC's ground pin (issue #11307)
# ---------------------------------------------------------------------------


def return_target(row):
    return (row.return_pin.reference, row.return_pin.pad) if row.return_pin else None


def test_single_power_typed_ground_pin_is_derived(tmp_path):
    row = associations(make_soic_sheet(tmp_path / "soic.kicad_sch"))["C49"]
    assert return_target(row) == ("U3", "2") and row.return_source == "derived"
    assert row.ground_net == "/GND" and row.cap.ground_pad == "2"
    assert target(row) == ("U3", "6")


@pytest.mark.parametrize("field", ["U3.2", "U3.3", "U3.4"])
def test_return_override_may_name_any_ground_pin_of_the_designated_ic(tmp_path, field):
    row = associations(make_soic_sheet(tmp_path / "soic.kicad_sch", return_override=field))["C49"]
    assert return_target(row) == tuple(field.split("."))
    assert row.return_source == "overridden"


@pytest.mark.parametrize("field", ["U3.6", "U3.9", "U2.2", "U3"])
def test_unusable_return_override_is_unassociated_and_never_repaired(tmp_path, field):
    row = associations(make_soic_sheet(tmp_path / "soic.kicad_sch", return_override=field))["C49"]
    assert row.return_pin is None and row.return_source == "unassociated"
    assert field in row.return_reason


def test_several_power_typed_ground_pins_are_ambiguous_not_guessed(tmp_path):
    row = associations(
        make_soic_sheet(tmp_path / "soic.kicad_sch", pin_types={"3": "power_in", "4": "power_in"})
    )["C49"]
    assert row.return_pin is None and row.return_source == "ambiguous"
    assert "KCT_Decouples_Return" in row.return_reason
    assert all(pad in row.return_reason for pad in ("2", "3", "4"))


def test_no_ground_pin_on_the_ic_is_unassociated(tmp_path):
    row = associations(make_soic_sheet(tmp_path / "soic.kicad_sch", grounded=()))["C49"]
    assert row.return_pin is None and row.return_source == "unassociated"
    assert "no pin on" in row.return_reason


def test_unassociated_supply_pin_leaves_the_return_unassociated(tmp_path):
    row = associations(make_soic_sheet(tmp_path / "soic.kicad_sch", override="U9.6"))["C49"]
    assert row.pin is None and row.return_pin is None
    assert row.return_source == "unassociated"


def test_sch_decoupling_json_reports_the_return_pin(tmp_path, capsys):
    from kicad_tools.cli import main

    path = make_soic_sheet(tmp_path / "soic.kicad_sch", return_override="U3.4")
    assert main(["sch", "decoupling", str(path), "--format", "json"]) == 0
    row = json.loads(capsys.readouterr().out)["associations"][0]
    assert {key: row[key] for key in ("ground_net", "return_pin", "return_source")} == {
        "ground_net": "/GND",
        "return_pin": "U3.4",
        "return_source": "overridden",
    }
    assert row["return_reason"] == "KCT_Decouples_Return"
