"""Firmware-target pin checks against a native netlist export and the board (Issue #11159)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from kicad_tools.cli import main
from kicad_tools.schema.pcb import PCB
from kicad_tools.schema.schematic import Schematic
from kicad_tools.sexp import SExp, parse_string
from kicad_tools.spec.parser import collect_unknown_keys, load_spec, validate_spec_detailed
from kicad_tools.spec.schema import FirmwareDeclarations, FirmwarePin
from tests.test_board_lvs_multi_unit_nc import _write_kicad_board, _write_schematic

requires_kicad = pytest.mark.skipif(
    shutil.which("kicad-cli") is None, reason="needs kicad-cli for a native export"
)

BOARD04 = Path(__file__).parent.parent / "boards" / "04-stm32-devboard" / "output"

# ---------------------------------------------------------------------------
# A tiny design in KiCad's native export and board formats
# ---------------------------------------------------------------------------

VCC, SIG = "+3.3V", "SIG"
FUNCTIONS = {("U2", "1"): "VBAT", ("U2", "10"): "PA0", ("U2", "11"): "PA1", ("R1", "1"): "A"}


def export(*nets: tuple[str, list[tuple[str, str, str]]]) -> str:
    """Render a native netlist from ``(net name, [(ref, pin, pintype), ...])``."""
    body = ""
    for code, (name, nodes) in enumerate(nets, 1):
        body += f'    (net (code "{code}") (name "{name}")\n'
        for ref, pin, pintype in nodes:
            function = FUNCTIONS.get((ref, pin), "B")
            body += (
                f'      (node (ref "{ref}") (pin "{pin}") (pinfunction "{function}") '
                f'(pintype "{pintype}"))\n'
            )
        body += ")\n"
    return (
        '(export (version "E")\n  (components\n    (comp (ref "U2") (value "MCU"))\n'
        f'    (comp (ref "R1") (value "10k"))\n  )\n  (nets\n{body}  )\n)\n'
    )


def board(footprints: list[tuple[str, dict[str, str]]]) -> str:
    """Render a board from ``[(ref, {pad: net})]``; an empty net is an unconnected pad."""
    nets = sorted({net for _, pads in footprints for net in pads.values() if net})
    codes = {name: code for code, name in enumerate(nets, 1)}
    text = (
        '(kicad_pcb (version 20240108) (generator "pcbnew")\n  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n  (net 0 "")\n'
    )
    for name in nets:
        text += f'  (net {codes[name]} "{name}")\n'
    for ref, pads in footprints:
        text += '  (footprint "Test:Part" (layer "F.Cu") (at 25.4 50.8)\n'
        text += f'    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))\n'
        for pad, net in pads.items():
            number = codes[net] if net else 0
            text += (
                f'    (pad "{pad}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
                f'(net {number} "{net}"))\n'
            )
        text += "  )\n"
    return text + ")\n"


PA0_MARKED = ("U2", "10", "bidirectional+no_connect")
PA0_FLOATING = ("U2", "10", "bidirectional")
PA1 = ("U2", "11", "bidirectional")
PA1_MARKED = ("U2", "11", "bidirectional+no_connect")
VCC_NET = (VCC, [("U2", "1", "power_in"), ("R1", "2", "passive")])
SIG_NET = (SIG, [PA1, ("R1", "1", "passive")])
UNCONNECTED_PA0 = "unconnected-(U2-PA0-Pad10)"
UNCONNECTED_PA1 = "unconnected-(U2-PA1-Pad11)"
DEFAULT_NETS = (VCC_NET, (UNCONNECTED_PA0, [PA0_MARKED]), SIG_NET)
U2_PADS = {"1": VCC, "10": "", "11": SIG}
R1_PADS = {"1": SIG, "2": VCC}
DEFAULT_PCB = [("U2", U2_PADS), ("R1", R1_PADS)]
NC10 = {"ref": "U2", "pin": 10, "no_connect": True}
SIG11 = {"ref": "U2", "pin": 11, "net": SIG}
VCC1 = {"ref": "U2", "pin": 1, "net": VCC}


def design(tmp_path, nets=DEFAULT_NETS, pcb=DEFAULT_PCB):
    (tmp_path / "mcu.net").write_text(export(*nets))
    (tmp_path / "mcu.kicad_pcb").write_text(board(pcb))
    return tmp_path / "mcu.net", tmp_path / "mcu.kicad_pcb"


def write_spec(path, targets, shared=None, artifacts=None) -> Path:
    spec = {
        "kct_version": "1.0",
        "project": {"name": "Softstart controller", "revision": "D"},
        "firmware": {"targets": [{"name": name, "pins": pins} for name, pins in targets.items()]},
    }
    if shared is not None:
        spec["firmware"]["shared_pins"] = shared
    if artifacts is not None:
        spec["project"]["artifacts"] = artifacts
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    return path


def check(spec, target, capsys, status, *paths, fmt="json"):
    argv = ["validate", "--firmware-target", target, str(spec), *map(str, paths)]
    if fmt != "table":
        argv += ["--format", fmt]
    assert main(argv) == status
    out = capsys.readouterr().out
    return json.loads(out)["findings"] if fmt == "json" else out


KEYS = [
    "ref",
    "pin",
    "pin_function",
    "expected",
    "schematic",
    "schematic_no_connect",
    "pcb",
    "reason",
]


def rows(findings):
    return [tuple(f[key] for key in KEYS) for f in findings]


# ---------------------------------------------------------------------------
# Every diagnosis, on the tiny design (no kicad-cli needed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nets", "pcb", "declared", "expected"),
    [
        pytest.param(DEFAULT_NETS, DEFAULT_PCB, NC10, None, id="marked-and-unused-passes"),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"10": UNCONNECTED_PA0})],
            NC10,
            None,
            id="isolated-native-no-connect-net",
        ),
        pytest.param(
            ((UNCONNECTED_PA0, [PA0_FLOATING]),),
            [("U2", {"10": UNCONNECTED_PA0})],
            NC10,
            [
                (
                    "U2",
                    "10",
                    "PA0",
                    "no-connect",
                    UNCONNECTED_PA0,
                    False,
                    UNCONNECTED_PA0,
                    "floating_unmarked",
                )
            ],
            id="isolated-name-cannot-replace-native-marker",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"10": UNCONNECTED_PA0, "11": UNCONNECTED_PA0})],
            NC10,
            [
                (
                    "U2",
                    "10",
                    "PA0",
                    "no-connect",
                    UNCONNECTED_PA0,
                    True,
                    UNCONNECTED_PA0,
                    "net_mismatch",
                )
            ],
            id="no-connect-net-used-by-another-board-pad",
        ),
        pytest.param(
            ((UNCONNECTED_PA1, [PA0_MARKED]),),
            [("U2", {"10": UNCONNECTED_PA1})],
            NC10,
            [
                (
                    "U2",
                    "10",
                    "PA0",
                    "no-connect",
                    UNCONNECTED_PA1,
                    True,
                    UNCONNECTED_PA1,
                    "net_mismatch",
                )
            ],
            id="native-sentinel-belongs-to-another-pad",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"10": SIG})],
            NC10,
            [("U2", "10", "PA0", "no-connect", UNCONNECTED_PA0, True, SIG, "net_mismatch")],
            id="board-wires-a-marked-pin",
        ),
        pytest.param(
            (VCC_NET, (UNCONNECTED_PA0, [PA0_FLOATING]), SIG_NET),
            DEFAULT_PCB,
            NC10,
            [("U2", "10", "PA0", "no-connect", UNCONNECTED_PA0, False, None, "floating_unmarked")],
            id="floating-without-marker",
        ),
        pytest.param(
            (VCC_NET, (SIG, [PA0_FLOATING, *SIG_NET[1]])),
            DEFAULT_PCB,
            NC10,
            [("U2", "10", "PA0", "no-connect", SIG, False, None, "net_mismatch")],
            id="wired-without-marker",
        ),
        pytest.param(
            (VCC_NET, (SIG, [PA0_MARKED, *SIG_NET[1]])),
            DEFAULT_PCB,
            NC10,
            [("U2", "10", "PA0", "no-connect", SIG, True, None, "net_mismatch")],
            id="marked-yet-wired",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"1": VCC, "11": SIG})],
            NC10,
            [("U2", "10", "PA0", "no-connect", UNCONNECTED_PA0, True, None, "missing_pad")],
            id="missing-pad",
        ),
        pytest.param(DEFAULT_NETS, DEFAULT_PCB, SIG11, None, id="required-net-passes"),
        pytest.param(
            (VCC_NET, (UNCONNECTED_PA0, [PA0_MARKED]), (SIG, [PA1_MARKED, ("R1", "1", "passive")])),
            DEFAULT_PCB,
            SIG11,
            [("U2", "11", "PA1", SIG, SIG, True, SIG, "no_connect_marked")],
            id="marked-where-a-signal-is-required",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"1": VCC, "10": "", "11": ""}), ("R1", R1_PADS)],
            SIG11,
            [("U2", "11", "PA1", SIG, SIG, False, None, "net_mismatch")],
            id="named-net-on-the-schematic-only",
        ),
        pytest.param(
            (
                VCC_NET,
                (UNCONNECTED_PA0, [PA0_MARKED]),
                (UNCONNECTED_PA1, [PA1]),
                ("SIG", [("R1", "1", "passive")]),
            ),
            DEFAULT_PCB,
            SIG11,
            [("U2", "11", "PA1", SIG, UNCONNECTED_PA1, False, SIG, "net_mismatch")],
            id="named-net-on-the-board-only",
        ),
        pytest.param(
            (VCC_NET, (UNCONNECTED_PA0, [PA0_MARKED]), ("OTHER", SIG_NET[1])),
            [("U2", {"1": VCC, "10": "", "11": "OTHER"}), ("R1", {"1": "OTHER", "2": VCC})],
            SIG11,
            [("U2", "11", "PA1", SIG, "OTHER", False, "OTHER", "net_mismatch")],
            id="wrong-net-on-both",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", {"1": VCC, "11": SIG})],
            {"ref": "U3", "pin": 11, "net": SIG},
            [("U3", "11", "", SIG, None, False, None, "missing_symbol")],
            id="missing-symbol",
        ),
        pytest.param(
            DEFAULT_NETS,
            DEFAULT_PCB,
            {"ref": "U2", "pin": 12, "net": SIG},
            [("U2", "12", "", SIG, None, False, None, "missing_pin")],
            id="missing-pin",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("R1", R1_PADS)],
            SIG11,
            [("U2", "11", "PA1", SIG, SIG, False, None, "missing_footprint")],
            id="missing-footprint",
        ),
        pytest.param(
            DEFAULT_NETS,
            [("U2", U2_PADS), ("U2", {"11": "OTHER"})],
            SIG11,
            [("U2", "11", "PA1", SIG, SIG, False, "OTHER | SIG", "net_mismatch")],
            id="stacked-pads-disagree",
        ),
    ],
)
def test_diagnoses(tmp_path, capsys, nets, pcb, declared, expected):
    paths = design(tmp_path, nets, pcb)
    spec = write_spec(tmp_path / "p.kct", {"t": [declared]})
    findings = check(spec, "t", capsys, int(expected is not None), *paths)
    assert rows(findings) == (expected or [])


@pytest.mark.parametrize(
    "copper",
    [
        '(segment (start 25 50) (end 26 50) (width 0.25) (layer "F.Cu") (net 1))',
        '(arc (start 25 50) (mid 26 49) (end 27 50) (width 0.25) (layer "F.Cu") (net 1))',
        '(via (at 25 50) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))',
        '(zone (net 1) (layer "F.Cu") (hatch edge 0.5) (polygon (pts (xy 25 50) (xy 26 50) (xy 26 51))))',
    ],
)
def test_copper_assigned_to_a_single_pad_sentinel_is_reported(tmp_path, capsys, copper):
    netlist, pcb = design(tmp_path, pcb=[("U2", {"10": UNCONNECTED_PA0})])
    pcb.write_text(pcb.read_text().rstrip()[:-1] + copper + ")\n")
    spec = write_spec(tmp_path / "p.kct", {"t": [NC10]})
    (finding,) = check(spec, "t", capsys, 1, netlist, pcb)
    assert (finding["reason"], finding["pcb"]) == ("net_mismatch", UNCONNECTED_PA0)


def test_stacked_pads_that_agree_pass(tmp_path, capsys):
    paths = design(tmp_path, pcb=[("U2", U2_PADS), ("U2", {"11": SIG})])
    spec = write_spec(tmp_path / "p.kct", {"t": [SIG11]})
    assert check(spec, "t", capsys, 0, *paths) == []


def test_shared_pins_apply_to_every_target(tmp_path, capsys):
    paths = design(tmp_path)
    spec = write_spec(
        tmp_path / "p.kct",
        {"relay-free": [NC10], "k1": [{"ref": "U2", "pin": 10, "net": "CHARGE_REQ"}]},
        shared=[VCC1, SIG11],
    )
    assert check(spec, "relay-free", capsys, 0, *paths) == []
    findings = check(spec, "k1", capsys, 1, *paths)
    assert rows(findings) == [
        ("U2", "10", "PA0", "CHARGE_REQ", UNCONNECTED_PA0, True, None, "no_connect_marked")
    ]


def test_one_finding_per_pin_however_many_sides_disagree(tmp_path, capsys):
    paths = design(tmp_path, (VCC_NET, ("OTHER", [PA0_MARKED]), SIG_NET), [("U2", {"10": "THIRD"})])
    spec = write_spec(tmp_path / "p.kct", {"t": [{"ref": "U2", "pin": 10, "net": "TARGET_A"}]})
    findings = check(spec, "t", capsys, 1, *paths)
    assert rows(findings) == [
        ("U2", "10", "PA0", "TARGET_A", "OTHER", True, "THIRD", "no_connect_marked")
    ]


def test_board_comes_from_the_spec_when_only_a_design_is_given(tmp_path, capsys):
    design_path, _ = design(tmp_path)
    spec = write_spec(
        tmp_path / "p.kct",
        {"t": [NC10]},
        artifacts={"pcb": "mcu.kicad_pcb", "schematic": "mcu.net"},
    )
    assert check(spec, "t", capsys, 0, design_path) == []


def test_text_output_names_each_side(tmp_path, capsys):
    paths = design(tmp_path, (VCC_NET, (UNCONNECTED_PA0, [PA0_FLOATING]), SIG_NET))
    spec = write_spec(tmp_path / "p.kct", {"t": [NC10, {"ref": "U2", "pin": 12, "net": SIG}]})
    out = check(spec, "t", capsys, 1, *paths, fmt="table")
    assert out.splitlines() == [
        "t U2 pin 10 (PA0): expected no-connect, schematic floating, no marker, "
        "board unconnected [floating_unmarked]",
        "t U2 pin 12 (): expected SIG, schematic absent, board not compared [missing_pin]",
        "Firmware target t: 2 mismatches across 2 declared pins",
    ]
    assert check(spec, "t", capsys, 1, *paths, fmt="summary") == (
        "Firmware target t: 2 mismatches across 2 declared pins\n"
    )


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("unknown-target", "no firmware target named 'k1'"),
        ("no-firmware", "declares no firmware targets"),
        ("no-spec", "Provide one .kct spec"),
        ("no-artifacts", "names no schematic or board artifact"),
        ("combined-mode", "sole validation mode"),
    ],
)
def test_input_errors_exit_two_before_any_comparison(tmp_path, capsys, error, message):
    paths = design(tmp_path)
    spec = write_spec(tmp_path / "p.kct", {"t": [NC10]})
    target, argv = "t", [str(spec), *map(str, paths)]
    if error == "unknown-target":
        target = "k1"
    elif error == "no-firmware":
        spec.write_text('kct_version: "1.0"\nproject:\n  name: x\n')
    elif error == "no-spec":
        argv = list(map(str, paths))
    elif error == "no-artifacts":
        argv = [str(spec)]
    else:
        argv = ["--lvs", str(spec)]
    assert main(["validate", "--firmware-target", target, *argv]) == 2
    assert message in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Spec schema
# ---------------------------------------------------------------------------


def test_firmware_block_round_trips_without_unknown_key_warnings(tmp_path):
    spec = write_spec(
        tmp_path / "p.kct",
        {"a": [NC10, SIG11], "b": [VCC1]},
        shared=[{"ref": "R1", "pin": 1, "net": SIG}],
    )
    assert validate_spec_detailed(spec) == (True, [], [])
    assert collect_unknown_keys(load_spec(spec)) == []
    assert load_spec(spec).firmware.pins_for("b") == [
        FirmwarePin(ref="R1", pin="1", net=SIG),
        FirmwarePin(ref="U2", pin="1", net=VCC),
    ]


def test_spec_without_firmware_block_loads_unchanged(tmp_path):
    path = tmp_path / "p.kct"
    path.write_text('kct_version: "1.0"\nproject:\n  name: x\n')
    assert load_spec(path).firmware is None


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("neither", "firmware pin U2 pin 10: needs a net"),
        ("both", "firmware pin U2 pin 10: declare net or no_connect"),
        ("blank-pin", "requires a pin number"),
        ("duplicate-target", "duplicate firmware target names"),
        ("pin-also-shared", "are also shared pins"),
        ("duplicate-shared", "shared_pins declares a pin more than once"),
        ("twice-in-target", "a pin is declared more than once"),
        ("no-targets", "at least 1 item"),
    ],
)
def test_invalid_declarations_are_rejected(error, message):
    pin = {"ref": "U2", "pin": "10", "no_connect": True}
    shared = None
    if error == "neither":
        pin = {"ref": "U2", "pin": "10"}
    elif error == "both":
        pin = {"ref": "U2", "pin": "10", "net": SIG, "no_connect": True}
    elif error == "blank-pin":
        pin = {"ref": "U2", "pin": " ", "no_connect": True}
    elif error == "pin-also-shared":
        shared = [{"ref": "U2", "pin": "10", "net": SIG}]
    elif error == "duplicate-shared":
        shared = [{"ref": "R1", "pin": "1", "net": SIG}] * 2
    targets = [{"name": "a", "pins": [pin]}]
    if error == "duplicate-target":
        targets.append({"name": "a", "pins": []})
    elif error == "twice-in-target":
        targets[0]["pins"].append({"ref": "U2", "pin": "10", "net": SIG})
    elif error == "no-targets":
        targets = []
    with pytest.raises(ValueError, match=message):
        FirmwareDeclarations.model_validate({"shared_pins": shared, "targets": targets})


def test_same_pin_may_be_declared_differently_per_target():
    declarations = FirmwareDeclarations.model_validate(
        {
            "targets": [
                {"name": "relay-free", "pins": [{"ref": "U1", "pin": 20, "no_connect": True}]},
                {"name": "k1", "pins": [{"ref": "U1", "pin": "20", "net": "CHARGE_REQ"}]},
            ]
        }
    )
    assert [p.expected for p in declarations.pins_for("k1")] == ["CHARGE_REQ"]
    assert [p.expected for p in declarations.pins_for("relay-free")] == ["no-connect"]
    with pytest.raises(ValueError, match="no firmware target named 'k9'"):
        declarations.pins_for("k9")


# ---------------------------------------------------------------------------
# The public Board 04 controls, exported natively by kicad-cli
# ---------------------------------------------------------------------------


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _drop_no_connect(text: str, pos: tuple[float, float]) -> str:
    """Remove the two-line ``(no_connect (at X Y) (uuid ...))`` block at a pin position."""
    marker = f"(no_connect (at {_number(pos[0])} {_number(pos[1])}) (uuid "
    start = text.index(marker)
    end = text.index("\n\t)\n", start) + len("\n\t)\n")
    return text[:start] + text[end:]


def _footprint_reference(fp) -> str:
    for p in fp.find_all("property"):
        if p.get_string(0) == "Reference":
            return p.get_string(1)
    for t in fp.find_all("fp_text"):
        if t.get_string(0) == "reference":
            return t.get_string(1)
    return ""


def _rewrite_board(source: Path, dest: Path, pad_nets: dict[str, str], drop_pad: str = "") -> None:
    """Copy a board, moving U2's pads onto new nets and optionally deleting one pad."""
    doc = parse_string(source.read_text())
    top = [n for n in doc.children if n.tag == "net"]
    numbers = {
        net: max(int(n.get_int(0)) for n in top) + 1 + i for i, net in enumerate(pad_nets.values())
    }
    last = doc.children.index(top[-1])
    for offset, (net, number) in enumerate(numbers.items()):
        doc.children.insert(last + 1 + offset, SExp.list("net", number, SExp.quoted_atom(net)))
    for fp in doc.find_all("footprint"):
        if _footprint_reference(fp) != "U2":
            continue
        for pad in fp.find_all("pad"):
            if pad.get_string(0) in pad_nets:
                net = pad_nets[pad.get_string(0)]
                pad.find("net").children = [SExp.atom(numbers[net]), SExp.quoted_atom(net)]
        fp.children = [
            c for c in fp.children if not (c.tag == "pad" and c.get_string(0) == drop_pad)
        ]
    dest.write_text(doc.to_string())


@pytest.fixture(scope="module")
def controls(tmp_path_factory) -> dict[str, dict[str, Path]]:
    """The four Board 04 controls: working, comparison, floating and missing-pad."""
    root = tmp_path_factory.mktemp("board04")
    sch, pro, pcb = (f"stm32_devboard.{ext}" for ext in ("kicad_sch", "kicad_pro", "kicad_pcb"))

    def stage(folder: str) -> Path:
        out = root / folder
        out.mkdir()
        for name in (sch, pro, pcb):
            shutil.copy(BOARD04 / name, out / name)
        return out

    def native(out: Path) -> Path:
        net = out / "stm32_devboard.net"
        subprocess.run(
            [
                "kicad-cli",
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadsexpr",
                "--output",
                str(net),
                str(out / sch),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return net

    sch0 = Schematic.load(BOARD04 / sch)
    u2 = sch0.get_symbol("U2")
    lib = sch0.get_lib_symbol_resolved(u2.lib_id)
    pins = lib.get_all_pin_positions(
        instance_pos=u2.position, instance_rot=u2.rotation, mirror=u2.mirror
    )

    working = stage("working")

    comparison = stage("comparison")
    sch_path = comparison / sch
    text = _drop_no_connect(_drop_no_connect(sch_path.read_text(), pins["10"]), pins["11"])
    sch_path.write_text(text)
    edited = Schematic.load(sch_path)
    for pin, label in (("10", "TARGET_A"), ("11", "TARGET_B")):
        x, y = pins[pin]
        edited.add_wire((x, y), (x + 5.08, y))
        edited.add_global_label(label, (x + 5.08, y), rotation=0, shape="bidirectional")
    edited.save(sch_path)
    _rewrite_board(BOARD04 / pcb, comparison / pcb, {"10": "TARGET_A", "11": "TARGET_B"})

    floating = stage("floating")
    (floating / sch).write_text(_drop_no_connect((floating / sch).read_text(), pins["10"]))

    missing_pad = stage("missing_pad")
    _rewrite_board(BOARD04 / pcb, missing_pad / pcb, {}, drop_pad="10")

    return {
        "working": {"sch": working / sch, "pcb": working / pcb, "net": native(working)},
        "comparison": {"sch": comparison / sch, "pcb": comparison / pcb, "net": native(comparison)},
        "floating": {"sch": floating / sch, "pcb": floating / pcb, "net": native(floating)},
        "missing_pad": {"sch": missing_pad / sch, "pcb": missing_pad / pcb, "net": None},
    }


def _spec(folder: Path) -> Path:
    targets = {
        "no-connect": [
            {"ref": "U2", "pin": 10, "no_connect": True},
            {"ref": "U2", "pin": 11, "no_connect": True},
        ],
        "labelled": [
            {"ref": "U2", "pin": 10, "net": "TARGET_A"},
            {"ref": "U2", "pin": 11, "net": "TARGET_B"},
        ],
    }
    return write_spec(
        folder / "project.kct",
        targets,
        shared=[{"ref": "U2", "pin": 1, "net": "+3.3V"}],
        artifacts={
            "schematic": "stm32_devboard.kicad_sch",
            "pcb_routed": "stm32_devboard.kicad_pcb",
        },
    )


@pytest.mark.parametrize(
    ("control", "target", "expected"),
    [
        ("working", "no-connect", []),
        (
            "comparison",
            "no-connect",
            [("10", "PA0_10", "net_mismatch"), ("11", "PA1_11", "net_mismatch")],
        ),
        (
            "working",
            "labelled",
            [("10", "PA0_10", "no_connect_marked"), ("11", "PA1_11", "no_connect_marked")],
        ),
        ("comparison", "labelled", []),
    ],
)
@requires_kicad
def test_acceptance_table(controls, capsys, control, target, expected):
    c = controls[control]
    spec = _spec(c["net"].parent)
    findings = check(spec, target, capsys, int(bool(expected)), c["net"], c["pcb"])
    assert [(f["pin"], f["pin_function"], f["reason"]) for f in findings] == expected


@requires_kicad
def test_live_schematic_export_agrees_with_the_saved_netlist(controls, capsys):
    c = controls["working"]
    spec = _spec(c["net"].parent)
    assert check(spec, "no-connect", capsys, 0, c["net"], c["pcb"]) == []
    assert check(spec, "no-connect", capsys, 0, c["sch"], c["pcb"]) == []


@requires_kicad
def test_floating_and_missing_pad_controls_each_have_their_own_reason(controls, capsys):
    working = controls["working"]
    spec = _spec(working["net"].parent)
    floating = check(spec, "no-connect", capsys, 1, controls["floating"]["net"], working["pcb"])
    assert rows(floating) == [
        (
            "U2",
            "10",
            "PA0_10",
            "no-connect",
            UNCONNECTED_PA0,
            False,
            UNCONNECTED_PA0,
            "floating_unmarked",
        )
    ]
    missing = check(spec, "no-connect", capsys, 1, working["net"], controls["missing_pad"]["pcb"])
    assert rows(missing) == [
        ("U2", "10", "PA0_10", "no-connect", UNCONNECTED_PA0, True, None, "missing_pad")
    ]


@requires_kicad
def test_spec_artifacts_resolve_both_designs(controls, capsys):
    spec = _spec(controls["working"]["net"].parent)
    assert check(spec, "no-connect", capsys, 0) == []


@requires_kicad
def test_missing_pad_control_really_lacks_the_pad(controls):
    pads = {pad.number for pad in PCB.load(controls["missing_pad"]["pcb"]).get_footprint("U2").pads}
    assert "10" not in pads and {"1", "11"} <= pads


# ---------------------------------------------------------------------------
# Unit-lettered no-connect nets on a two-unit part (Issue #11998)
# ---------------------------------------------------------------------------

# Pin -> the no-connect nets ``kicad-cli`` lists it on; common pin 9 gets one per unit.
DUAL_NETS = {
    "1": ["unconnected-(U1A-A1-Pad1)"],
    "2": ["unconnected-(U1A-B-Pad2)"],
    "7": ["unconnected-(U1B-TEST-Pad7)"],
    "9": ["unconnected-(U1A-VCC-Pad9)", "unconnected-(U1B-VCC-Pad9)"],
}


def dual_export(nets: dict[str, list[str]], units: dict[str, list[str]]) -> str:
    """A native netlist of ``U1`` with the given per-pin nets and ``(units ...)`` block."""
    listed = "".join(
        f'(unit (name "{name}") (pins {"".join(f"(pin (num {n!r}))" for n in pins)}))'
        for name, pins in units.items()
    ).replace("'", '"')
    body = "".join(
        f'(net (code "{code}") (name "{name}") (node (ref "U1") (pin "{pin}") '
        '(pintype "input+no_connect")))'
        for code, (pin, name) in enumerate(
            ((pin, name) for pin, names in nets.items() for name in names), 1
        )
    )
    return (
        f'(export (version "E") (components (comp (ref "U1") (value "x") (units {listed})))'
        f" (nets {body}))"
    )


TWO_UNITS = {"A": ["1", "2", "9"], "B": ["6", "7", "8", "9"]}


def check_dual(tmp_path, capsys, netlist: str, pads: dict[str, str], pin: int):
    (tmp_path / "dual.net").write_text(netlist)
    (tmp_path / "dual.kicad_pcb").write_text(board([("U1", pads)]))
    spec = write_spec(tmp_path / "p.kct", {"t": [{"ref": "U1", "pin": pin, "no_connect": True}]})
    argv = ["validate", "--firmware-target", "t", str(spec)]
    argv += [str(tmp_path / "dual.net"), str(tmp_path / "dual.kicad_pcb"), "--format", "json"]
    status = main(argv)
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert status == int(bool(findings))
    return [finding["reason"] for finding in findings]


@pytest.mark.parametrize(
    ("pin", "net"),
    [(pin, name) for pin, names in DUAL_NETS.items() for name in names],
)
def test_unit_lettered_no_connect_passes(tmp_path, capsys, pin, net):
    netlist = dual_export(DUAL_NETS, TWO_UNITS)
    assert check_dual(tmp_path, capsys, netlist, {pin: net}, int(pin)) == []


@pytest.mark.parametrize(
    ("net", "units"),
    [
        pytest.param("unconnected-(U1A-TEST-Pad7)", TWO_UNITS, id="not-the-owning-unit"),
        pytest.param("unconnected-(U1C-TEST-Pad7)", TWO_UNITS, id="no-such-unit"),
        pytest.param("unconnected-(U10B-TEST-Pad7)", TWO_UNITS, id="wrong-reference"),
        pytest.param("unconnected-(U2B-TEST-Pad7)", TWO_UNITS, id="another-reference"),
        pytest.param("unconnected-(U1B-TEST-Pad2)", TWO_UNITS, id="another-pad"),
        pytest.param("unconnected-(U1A-TEST-Pad7)", {"A": ["7"]}, id="single-unit-part"),
    ],
)
def test_foreign_unit_lettered_net_is_reported(tmp_path, capsys, net, units):
    """Board and netlist agree on the name, so only the sentinel rule can reject it."""
    netlist = dual_export({"7": [net]}, units)
    assert check_dual(tmp_path, capsys, netlist, {"7": net}, 7) == ["net_mismatch"]


@requires_kicad
def test_native_two_unit_export_passes_from_schematic_and_netlist(tmp_path, capsys):
    sch = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb = _write_kicad_board(tmp_path / "dual.kicad_pcb")
    netlist = tmp_path / "dual.net"
    subprocess.run(
        ["kicad-cli", "sch", "export", "netlist", "-o", str(netlist), str(sch)],
        check=True,
        capture_output=True,
    )
    declared = [{"ref": "U1", "pin": pin, "no_connect": True} for pin in (1, 2, 7, 8, 9)]
    spec = write_spec(tmp_path / "p.kct", {"t": declared})
    assert check(spec, "t", capsys, 0, sch, pcb) == []
    assert check(spec, "t", capsys, 0, netlist, pcb) == []
