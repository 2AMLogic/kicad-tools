"""Resolving and checking the project's harness wire list (Issue #11188)."""

import pytest

from kicad_tools.export.harness import resolve_harness
from kicad_tools.spec.parser import load_spec

# The controller of the issue: R6.1 on FUSED_LINE and R6.2 on CHG, a normally
# closed manual-reset thermal cutout and a chassis resistor in series between
# them, and a heatsink bonded separately to protective earth.  The two board
# landings stand in for the pads; synthetic identifiers only.
CUTOUT_ROW = (
    "  - id: cutout\n"
    "    description: Normally closed manual-reset thermal cutout\n"
    "    quantity: 1\n"
    "    manufacturer: Example Thermal Co\n"
    "    mpn: SYN-THERMO-1\n"
    "    terminals:\n"
    '      - {terminal: "1", harness: true}\n'
    '      - {terminal: "2", harness: true}\n'
)
RESISTOR_ROW = (
    "  - id: resistor\n"
    "    description: Chassis resistor, wire wound\n"
    "    quantity: 1\n"
    "    manufacturer: Example Resistor Co\n"
    "    mpn: SYN-CHASSIS-R-1\n"
    "    terminals:\n"
    '      - {terminal: "1", harness: true}\n'
    '      - {terminal: "2", harness: true}\n'
)
HEATSINK_ROW = (
    "  - id: heatsink\n"
    "    description: Heatsink for the controller\n"
    "    quantity: 1\n"
    "    manufacturer: Example Thermal Co\n"
    "    mpn: SYN-HS-1\n"
    "    terminals:\n"
    "      - {terminal: earth, harness: true}\n"
)
RECEPTACLE_ROW = (
    "  - description: Receptacle housing\n    quantity: 2\n    pending: keying still to be chosen\n"
)
ROWS = "purchasing:\n" + CUTOUT_ROW + RESISTOR_ROW + HEATSINK_ROW + RECEPTACLE_ROW
CHASSIS = (
    "  chassis:\n    - name: protective-earth\n      description: M4 earth stud on the chassis\n"
)


def wire(first, second):
    return f"    - ends:\n        - {{{first}}}\n        - {{{second}}}\n"


TO_CUTOUT = wire('ref: R1, pad: "1", net: FUSED_LINE', 'item: cutout, terminal: "1"')
MIDDLE = wire('item: cutout, terminal: "2"', 'item: resistor, terminal: "1"')
FROM_RESISTOR = wire('item: resistor, terminal: "2"', 'ref: R1, pad: "2", net: CHG')
EARTH_BOND = wire("item: heatsink, terminal: earth", "chassis: protective-earth")
SERIES = (
    "  series:\n"
    "    - name: Fused line through the cutout and the resistor\n"
    "      path:\n"
    '        - {ref: R1, pad: "1"}\n'
    "        - {item: cutout}\n"
    "        - {item: resistor}\n"
    '        - {ref: R1, pad: "2"}\n'
)
PATH_NAME = "series path 'Fused line through the cutout and the resistor'"


def resolve(tmp_path, rows=ROWS, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND), series=True):
    harness = "harness:\n" + CHASSIS + "  wires:\n" + "".join(wires) + (SERIES if series else "")
    path = tmp_path / "project.kct"
    path.write_text(f"kct_version: '1.0'\nproject:\n  name: T\n{rows}{harness}")
    spec = load_spec(path)
    return resolve_harness(spec.purchasing, spec.harness)


def test_complete_harness_resolves_and_names_both_off_board_ends(tmp_path):
    resolution = resolve(tmp_path)

    assert resolution.resolved, resolution.faults
    document = resolution.document
    assert document is not None
    # The cutout-to-resistor wire has two populated off-board ends: neither is
    # a board landing, and each names its purchased part and terminal.
    assert document["wires"][1] == {
        "ends": [
            {"kind": "purchased", "item": "cutout", "terminal": "2"},
            {"kind": "purchased", "item": "resistor", "terminal": "1"},
        ]
    }
    assert document["wires"][0]["ends"] == [
        {"kind": "pcb", "ref": "R1", "pad": "1", "net": "FUSED_LINE"},
        {"kind": "purchased", "item": "cutout", "terminal": "1"},
    ]
    assert document["wires"][3]["ends"] == [
        {"kind": "purchased", "item": "heatsink", "terminal": "earth"},
        {"kind": "chassis", "name": "protective-earth"},
    ]
    # The list reads on its own: every wired part is spelled out once.
    assert [(part["item"], part["mpn"], part["terminals"]) for part in document["parts"]] == [
        ("cutout", "SYN-THERMO-1", ["1", "2"]),
        ("resistor", "SYN-CHASSIS-R-1", ["1", "2"]),
        ("heatsink", "SYN-HS-1", ["earth"]),
    ]
    assert document["chassis"] == [
        {"name": "protective-earth", "description": "M4 earth stud on the chassis"}
    ]
    assert document["series"] == [
        {
            "name": "Fused line through the cutout and the resistor",
            "path": [
                {"kind": "pcb", "ref": "R1", "pad": "1"},
                {"kind": "purchased", "item": "cutout"},
                {"kind": "purchased", "item": "resistor"},
                {"kind": "pcb", "ref": "R1", "pad": "2"},
            ],
        }
    ]
    # Only the board ends go back for the PCB check, each with its wire.
    assert resolution.board_ends == (
        ("harness wire 1", "R1", "1", "FUSED_LINE"),
        ("harness wire 3", "R1", "2", "CHG"),
    )


def test_earth_bond_is_a_separate_connection(tmp_path):
    """The protective-earth bond is neither part of the series path nor a bypass of it."""
    complete = resolve(tmp_path)
    assert complete.resolved, complete.faults
    assert len(complete.document["wires"]) == 4

    rows = "purchasing:\n" + CUTOUT_ROW + RESISTOR_ROW + RECEPTACLE_ROW
    without_bond = resolve(tmp_path, rows=rows, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR))
    assert without_bond.resolved, without_bond.faults
    assert len(without_bond.document["wires"]) == 3


def test_missing_middle_wire_identifies_the_broken_requirement(tmp_path):
    resolution = resolve(tmp_path, wires=(TO_CUTOUT, FROM_RESISTOR, EARTH_BOND))

    assert not resolution.resolved
    [broken, cutout_unwired, resistor_unwired] = resolution.faults
    assert (
        broken == f"{PATH_NAME} is broken between cutout and resistor: no harness wire joins them"
    )
    assert (
        "purchasing row 1 (Normally closed manual-reset thermal cutout) terminal '2'"
        in cutout_unwired
    )
    assert "purchasing row 2 (Chassis resistor, wire wound) terminal '1'" in resistor_unwired
    assert "declared for the harness but no wire ends there" in cutout_unwired


def test_without_a_series_path_a_missing_wire_still_leaves_a_terminal_unwired(tmp_path):
    resolution = resolve(tmp_path, wires=(TO_CUTOUT, FROM_RESISTOR, EARTH_BOND), series=False)

    assert not resolution.resolved
    assert all("declared for the harness but no wire ends there" in f for f in resolution.faults)
    assert len(resolution.faults) == 2


@pytest.mark.parametrize(
    ("extra", "fault"),
    [
        (
            wire('ref: R1, pad: "1", net: FUSED_LINE', 'ref: R1, pad: "2", net: CHG'),
            f"harness wire 5 (R1 pad 1 (FUSED_LINE) to R1 pad 2 (CHG)) bypasses cutout, resistor in {PATH_NAME}",
        ),
        (
            wire('item: cutout, terminal: "1"', 'ref: R1, pad: "2", net: CHG'),
            # The wire leaves the cutout by the terminal the path entered it by,
            # so the cutout is bypassed along with the resistor between.
            f"harness wire 5 (cutout terminal '1' to R1 pad 2 (CHG)) bypasses cutout, resistor in {PATH_NAME}",
        ),
        (
            wire('item: cutout, terminal: "2"', 'ref: R1, pad: "2", net: CHG'),
            # Leaving by the output terminal keeps the cutout in the path.
            f"harness wire 5 (cutout terminal '2' to R1 pad 2 (CHG)) bypasses resistor in {PATH_NAME}",
        ),
        (
            wire('ref: R1, pad: "1", net: FUSED_LINE', 'item: resistor, terminal: "2"'),
            # Entering the resistor by its output terminal bypasses it as well.
            f"harness wire 5 (R1 pad 1 (FUSED_LINE) to resistor terminal '2') bypasses cutout, resistor in {PATH_NAME}",
        ),
        (
            wire('item: cutout, terminal: "1"', 'item: resistor, terminal: "1"'),
            f"{PATH_NAME} does not pass through cutout: the wires from R1 pad 1 and to resistor both end at terminal '1'",
        ),
        (
            wire('item: cutout, terminal: "1"', 'item: cutout, terminal: "2"'),
            f"harness wire 5 (cutout terminal '1' to cutout terminal '2') shorts cutout in {PATH_NAME}",
        ),
    ],
    ids=[
        "pad-to-pad",
        "cutout-input-to-far-pad",
        "cutout-output-to-far-pad",
        "near-pad-to-resistor-output",
        "input-to-input",
        "shorted-cutout",
    ],
)
def test_wire_bypassing_the_cutout_identifies_the_broken_requirement(tmp_path, extra, fault):
    resolution = resolve(tmp_path, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND, extra))

    assert not resolution.resolved
    # The earth bond adds nothing: the bypass is the one fault.
    assert resolution.faults == (fault,)


@pytest.mark.parametrize(
    ("broken", "fault"),
    [
        (
            wire('item: cutout, terminal: "3"', "chassis: protective-earth"),
            "harness wire 5 ends at terminal '3' of item 'cutout' (purchasing row 1, "
            "Normally closed manual-reset thermal cutout), which declares no such terminal",
        ),
        (
            wire("item: cutoff, terminal: 1", "chassis: protective-earth"),
            "harness wire 5 ends at item 'cutoff', which no purchasing row declares as its id",
        ),
        (
            wire("item: heatsink, terminal: earth", "chassis: pe"),
            "harness wire 5 ends at chassis point 'pe', which harness.chassis does not declare",
        ),
    ],
    ids=["unknown-tab", "unknown-item", "unknown-chassis-point"],
)
def test_unknown_end_names_the_wire(tmp_path, broken, fault):
    resolution = resolve(tmp_path, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND, broken))

    assert not resolution.resolved
    assert resolution.faults == (fault,)
    assert fault.startswith("harness wire 5")


def test_ambiguous_identifier_names_the_wire_and_the_rows(tmp_path):
    # A second row takes the cutout's id: every wire that names it is ambiguous.
    rows = ROWS + RECEPTACLE_ROW.replace(
        "  - description: Receptacle housing\n",
        "  - id: cutout\n    description: Receptacle housing\n",
    )
    resolution = resolve(tmp_path, rows=rows, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND))

    assert not resolution.resolved
    named = "declared by purchasing row 1 (Normally closed manual-reset thermal cutout) and purchasing row 5 (Receptacle housing); the id is ambiguous"
    assert resolution.faults == (
        f"harness wire 1 ends at item 'cutout', {named}",
        f"harness wire 2 ends at item 'cutout', {named}",
    )


@pytest.mark.parametrize(
    ("landing", "disposition"),
    [
        ('{terminal: "1", ref: R1, pad: "1", net: FUSED_LINE}', "mapped to R1 pad 1"),
        ('{terminal: "1", unused: true}', "unused"),
    ],
    ids=["landed", "unused"],
)
def test_wire_may_not_end_at_a_terminal_the_row_lands_or_leaves_unused(
    tmp_path, landing, disposition
):
    rows = ROWS.replace('      - {terminal: "1", harness: true}\n', f"      - {landing}\n", 1)
    resolution = resolve(tmp_path, rows=rows)

    assert not resolution.resolved
    [fault] = resolution.faults
    assert fault == (
        "harness wire 1 ends at terminal '1' of item 'cutout' (purchasing row 1), "
        f"which is {disposition}, not harness: true"
    )


def test_row_without_terminals_cannot_be_wired(tmp_path):
    rows = ROWS.replace(
        '    terminals:\n      - {terminal: "1", harness: true}\n      - {terminal: "2", harness: true}\n',
        "",
        1,
    )
    resolution = resolve(tmp_path, rows=rows)

    assert not resolution.resolved
    # Both wires that end at the cutout are refused, each on its own.
    assert resolution.faults == (
        "harness wire 1 ends at terminal '1' of item 'cutout' (purchasing row 1, "
        "Normally closed manual-reset thermal cutout), which declares no such terminal",
        "harness wire 2 ends at terminal '2' of item 'cutout' (purchasing row 1, "
        "Normally closed manual-reset thermal cutout), which declares no such terminal",
    )


def test_harness_terminal_no_wire_ends_at_is_refused(tmp_path):
    # Drop the earth bond: the heatsink's terminal is then declared but unwired.
    resolution = resolve(tmp_path, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR))

    assert not resolution.resolved
    assert resolution.faults == (
        "purchasing row 3 (Heatsink for the controller) terminal 'earth' is declared "
        "for the harness but no wire ends there",
    )


def test_harness_terminals_without_a_wire_list_are_refused(tmp_path):
    path = tmp_path / "project.kct"
    path.write_text(f"kct_version: '1.0'\nproject:\n  name: T\n{ROWS}")
    spec = load_spec(path)

    resolution = resolve_harness(spec.purchasing, None)

    assert not resolution.resolved
    assert resolution.faults == (
        "purchasing row 1 (Normally closed manual-reset thermal cutout) terminal '1' is declared "
        "for the harness but no wire ends there",
        "purchasing row 1 (Normally closed manual-reset thermal cutout) terminal '2' is declared "
        "for the harness but no wire ends there",
        "purchasing row 2 (Chassis resistor, wire wound) terminal '1' is declared "
        "for the harness but no wire ends there",
        "purchasing row 2 (Chassis resistor, wire wound) terminal '2' is declared "
        "for the harness but no wire ends there",
        "purchasing row 3 (Heatsink for the controller) terminal 'earth' is declared "
        "for the harness but no wire ends there",
    )


def test_rows_without_harness_terminals_resolve_to_nothing(tmp_path):
    rows = "purchasing:\n" + RECEPTACLE_ROW
    path = tmp_path / "project.kct"
    path.write_text(f"kct_version: '1.0'\nproject:\n  name: T\n{rows}")
    spec = load_spec(path)

    resolution = resolve_harness(spec.purchasing, None)

    assert resolution.resolved
    assert resolution.document is None and resolution.board_ends == ()


@pytest.mark.parametrize("series", [True, False], ids=["series", "no-series"])
@pytest.mark.parametrize(
    ("broken", "fault"),
    [
        (
            wire('ref: R1, pad: "1", net: FUSED_LINE', 'ref: R1, pad: "1", net: FUSED_LINE'),
            "harness wire 5 (R1 pad 1 (FUSED_LINE) to R1 pad 1 (FUSED_LINE)) joins a point to itself",
        ),
        (
            wire("chassis: protective-earth", "chassis: protective-earth"),
            "harness wire 5 (chassis point 'protective-earth' to chassis point 'protective-earth') joins a point to itself",
        ),
        (
            wire('item: cutout, terminal: "1"', 'item: cutout, terminal: "1"'),
            "harness wire 5 (cutout terminal '1' to cutout terminal '1') joins a point to itself",
        ),
    ],
    ids=["same-pad", "same-chassis-point", "same-terminal"],
)
def test_wire_from_a_place_to_itself_is_refused(tmp_path, broken, fault, series):
    resolution = resolve(
        tmp_path, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND, broken), series=series
    )

    assert not resolution.resolved
    assert resolution.faults == (fault,)


def test_wire_between_two_terminals_of_one_purchased_part_resolves(tmp_path):
    """The exemption the self-wire check keeps: a purchased part may bridge its own terminals."""
    bridge = wire('item: cutout, terminal: "1"', 'item: cutout, terminal: "2"')
    resolution = resolve(
        tmp_path, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND, bridge), series=False
    )

    assert resolution.resolved, resolution.faults
    assert resolution.document["wires"][4]["ends"] == [
        {"kind": "purchased", "item": "cutout", "terminal": "1"},
        {"kind": "purchased", "item": "cutout", "terminal": "2"},
    ]


def test_series_path_points_are_resolved_like_wire_ends(tmp_path):
    unknown = SERIES.replace("        - {item: resistor}\n", "        - {item: ballast}\n")
    path = tmp_path / "project.kct"
    path.write_text(
        f"kct_version: '1.0'\nproject:\n  name: T\n{ROWS}harness:\n{CHASSIS}  wires:\n"
        f"{TO_CUTOUT}{MIDDLE}{FROM_RESISTOR}{EARTH_BOND}{unknown}"
    )
    spec = load_spec(path)

    resolution = resolve_harness(spec.purchasing, spec.harness)

    assert not resolution.resolved
    assert resolution.faults == (
        f"{PATH_NAME} names item 'ballast', which no purchasing row declares as its id",
    )


def test_chassis_point_in_a_series_path(tmp_path):
    """A path may run to earth through a part; the bond then is the path, and nothing bypasses it."""
    series = (
        "  series:\n    - name: Earth bond\n      path:\n        - {item: heatsink}\n"
        "        - {chassis: protective-earth}\n"
    )
    path = tmp_path / "project.kct"
    path.write_text(
        f"kct_version: '1.0'\nproject:\n  name: T\n{ROWS}harness:\n{CHASSIS}  wires:\n"
        f"{TO_CUTOUT}{MIDDLE}{FROM_RESISTOR}{EARTH_BOND}{series}"
    )
    spec = load_spec(path)
    assert resolve_harness(spec.purchasing, spec.harness).resolved

    # Without the bond the path is broken, and the heatsink's terminal is unwired.
    path.write_text(
        f"kct_version: '1.0'\nproject:\n  name: T\n{ROWS}harness:\n{CHASSIS}  wires:\n"
        f"{TO_CUTOUT}{MIDDLE}{FROM_RESISTOR}{series}"
    )
    spec = load_spec(path)
    resolution = resolve_harness(spec.purchasing, spec.harness)
    assert not resolution.resolved
    assert resolution.faults == (
        "series path 'Earth bond' is broken between heatsink and chassis point 'protective-earth': "
        "no harness wire joins them",
        "purchasing row 3 (Heatsink for the controller) terminal 'earth' is declared "
        "for the harness but no wire ends there",
    )
