"""Regression tests for part numbers in the Seeed, PCBWay and generic BOMs (issue #12110).

The three formatters read ``mfr_part``, a field only the test mock carried:
real ``BOMItem`` objects store the part number in ``mpn``, so every part
number cell came out blank. Seeed, which groups by part number, fell back
to the value text and put a trimmer and nine fixed resistors on one
quantity-10 order line because all ten say ``10k``.

Reading the right field is not enough on its own. A grouped row prints one
part number for all of its designators, so the part number has to be part of
what forms the row, or parts that differ only in part number inherit the
first member's -- and which one that is depends on input order.
"""

from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

from kicad_tools.cli.bom_cmd import group_items
from kicad_tools.export.bom_formats import BOMExportConfig, export_bom
from kicad_tools.schema.bom import BOM, BOMItem, extract_bom, extract_bom_from_pcb, load_bom_csv

FABS = ("seeed", "pcbway", "generic")

# Where each format writes (designators, part number, quantity).
_COLUMNS = {"seeed": (0, 1, 2), "pcbway": (1, 4, 2), "generic": (0, 6, 3)}

Line = tuple[str, tuple[str, ...], int]


def _item(ref: str, value: str = "10k", footprint: str = "R_0402", mpn: str = "") -> BOMItem:
    return BOMItem(reference=ref, value=value, footprint=footprint, lib_id="Device:R", mpn=mpn)


def _lines(fab: str, items: list, *, grouped: bool = True) -> list[Line]:
    """The export's rows as sorted ``(part number, designators, quantity)``."""
    output = export_bom(items, fab, BOMExportConfig(group_by_value=grouped))
    refs, part, qty = _COLUMNS[fab]
    return sorted(
        (row[part], tuple(row[refs].split(",")), int(row[qty]))
        for row in list(csv.reader(io.StringIO(output)))[1:]
    )


def _both_orders(items: list) -> list[list]:
    return [list(items), list(reversed(items))]


# ---------------------------------------------------------------------------
# Board 05: every fitted part carries an MPN in the schematic and on the PCB
# ---------------------------------------------------------------------------

_BOARD05 = Path(__file__).resolve().parent.parent / "boards/05-bldc-motor-controller/output"

TRIMMER = "3296W-1-103LF"
RESISTOR_10K = "0805W8F1002T5E"
NINE_10K = ("R10", "R11", "R12", "R3", "R5", "R6", "R7", "R8", "R9")
SHARED_HEADER = "ZX-PZ2.54-1-2PZZ"


@pytest.fixture(scope="module", params=["schematic", "pcb"])
def board05(request: pytest.FixtureRequest) -> BOM:
    if request.param == "schematic":
        return extract_bom(str(_BOARD05 / "bldc_controller.kicad_sch"))
    # The board reader warns about footprints it cannot classify; not under test.
    logging.disable(logging.WARNING)
    try:
        return extract_bom_from_pcb(str(_BOARD05 / "bldc_controller_routed.kicad_pcb"))
    finally:
        logging.disable(logging.NOTSET)


def _expected_by_part_number(bom: BOM) -> list[Line]:
    return sorted(
        (group.mpn, tuple(sorted(item.reference for item in group.items)), group.quantity)
        for group in bom.grouped(by="mpn")
    )


def _expected_by_value_footprint_part_number(bom: BOM) -> list[Line]:
    return sorted(
        (group["mpn"], tuple(sorted(group["references"])), group["quantity"])
        for group in group_items(bom.items)
    )


class TestBoard05:
    def test_fixture_still_exercises_both_grouping_rules(self, board05: BOM) -> None:
        """Guard the premises the tests below rely on."""
        by_ref = {item.reference: item for item in board05.items}

        assert len(by_ref) == 42
        assert all(item.mpn for item in by_ref.values())
        # Same value, different parts: must not share a row anywhere.
        assert {by_ref[ref].value for ref in (*NINE_10K, "RV1")} == {"10k"}
        assert by_ref["RV1"].mpn == TRIMMER
        assert {by_ref[ref].mpn for ref in NINE_10K} == {RESISTOR_10K}
        # Same part, different values: one Seeed order line, two rows elsewhere.
        assert by_ref["J1"].mpn == by_ref["J5"].mpn == SHARED_HEADER
        assert by_ref["J1"].value != by_ref["J5"].value

    @pytest.mark.parametrize("fab", FABS)
    @pytest.mark.parametrize("grouped", [True, False])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_every_reference_keeps_its_own_part_number(
        self, board05: BOM, fab: str, grouped: bool, reverse: bool
    ) -> None:
        items = list(reversed(board05.items)) if reverse else board05.items

        lines = _lines(fab, items, grouped=grouped)

        printed = {ref: part for part, refs, _qty in lines for ref in refs}
        assert printed == {item.reference: item.mpn for item in board05.items}
        assert sum(qty for _part, _refs, qty in lines) == 42
        assert all(qty == len(refs) for _part, refs, qty in lines)
        if not grouped:
            assert len(lines) == 42

    @pytest.mark.parametrize("reverse", [False, True])
    def test_seeed_has_one_order_line_per_part_number(self, board05: BOM, reverse: bool) -> None:
        items = list(reversed(board05.items)) if reverse else board05.items

        lines = _lines("seeed", items)

        assert lines == _expected_by_part_number(board05)
        assert len(lines) == 23
        # The trimmer no longer rides on the fixed resistors' quantity-10 row.
        assert (TRIMMER, ("RV1",), 1) in lines
        assert (RESISTOR_10K, NINE_10K, 9) in lines
        # Two connectors with different value text are one part to order.
        assert (SHARED_HEADER, ("J1", "J5"), 2) in lines

    @pytest.mark.parametrize("fab", ["pcbway", "generic"])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_pcbway_and_generic_keep_value_and_footprint_rows(
        self, board05: BOM, fab: str, reverse: bool
    ) -> None:
        items = list(reversed(board05.items)) if reverse else board05.items

        lines = _lines(fab, items)

        assert lines == _expected_by_value_footprint_part_number(board05)
        assert len(lines) == 24
        assert (TRIMMER, ("RV1",), 1) in lines
        assert (RESISTOR_10K, NINE_10K, 9) in lines
        # These formats print the value, so the two connectors stay apart.
        assert (SHARED_HEADER, ("J1",), 1) in lines
        assert (SHARED_HEADER, ("J5",), 1) in lines

    @pytest.mark.parametrize("grouped", [True, False])
    def test_generic_round_trips_through_the_csv_loader(
        self, board05: BOM, grouped: bool, tmp_path: Path
    ) -> None:
        path = tmp_path / "bom.csv"
        path.write_text(
            export_bom(board05.items, "generic", BOMExportConfig(group_by_value=grouped))
        )

        loaded = load_bom_csv(path)

        assert {item.reference: item.mpn for item in loaded.items} == {
            item.reference: item.mpn for item in board05.items
        }


# ---------------------------------------------------------------------------
# Parts that differ only in part number
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fab", FABS)
@pytest.mark.parametrize("grouped", [True, False])
class TestSameValueAndFootprint:
    def test_distinct_part_numbers_get_a_row_each(self, fab: str, grouped: bool) -> None:
        # Reading ``mpn`` without regrouping printed A for both references,
        # then B for both once the input was reversed.
        items = [_item("R1", mpn="A"), _item("R2", mpn="B")]

        for ordered in _both_orders(items):
            assert _lines(fab, ordered, grouped=grouped) == [("A", ("R1",), 1), ("B", ("R2",), 1)]

    def test_a_missing_part_number_is_not_filled_from_a_neighbour(
        self, fab: str, grouped: bool
    ) -> None:
        items = [_item("R1", mpn="A"), _item("R2")]

        for ordered in _both_orders(items):
            assert _lines(fab, ordered, grouped=grouped) == [("", ("R2",), 1), ("A", ("R1",), 1)]

    def test_nine_resistors_and_one_trimmer(self, fab: str, grouped: bool) -> None:
        resistors = [_item(f"R{n}", mpn=RESISTOR_10K) for n in range(1, 10)]
        items = [_item("RV1", footprint="Potentiometer_3296W", mpn=TRIMMER), *resistors]
        refs = tuple(sorted(item.reference for item in resistors))

        for ordered in _both_orders(items):
            lines = _lines(fab, ordered, grouped=grouped)

            assert (TRIMMER, ("RV1",), 1) in lines
            if grouped:
                assert lines == [(RESISTOR_10K, refs, 9), (TRIMMER, ("RV1",), 1)]
            else:
                assert lines == sorted(
                    [(TRIMMER, ("RV1",), 1), *((RESISTOR_10K, (ref,), 1) for ref in refs)]
                )


@pytest.mark.parametrize("fab", FABS)
@pytest.mark.parametrize("missing", ["", "  ", "~", " ~ "])
def test_parts_without_a_part_number_still_group_by_value(fab: str, missing: str) -> None:
    items = [_item("R1", mpn=missing), _item("R2"), _item("R3", value="1k", mpn=missing)]

    for ordered in _both_orders(items):
        assert _lines(fab, ordered) == [("", ("R1", "R2"), 2), ("", ("R3",), 1)]


@pytest.mark.parametrize("fab", ["pcbway", "generic"])
def test_pcbway_and_generic_do_not_merge_across_footprints(fab: str) -> None:
    items = [_item("R1", mpn="A"), _item("R2", footprint="R_0805", mpn="A"), _item("R3")]

    for ordered in _both_orders(items):
        assert _lines(fab, ordered) == [("", ("R3",), 1), ("A", ("R1",), 1), ("A", ("R2",), 1)]


def test_generic_without_the_mpn_column_groups_by_value_and_footprint() -> None:
    # Nothing on the row tells the two parts apart, so they share it.
    items = [_item("R1", mpn="A"), _item("R2", mpn="B"), _item("R3", footprint="R_0805")]
    config = BOMExportConfig(include_mfr=False)

    for ordered in _both_orders(items):
        rows = list(csv.reader(io.StringIO(export_bom(ordered, "generic", config))))

        assert rows == [
            ["Reference", "Value", "Footprint", "Quantity", "LCSC"],
            ["R1,R2", "10k", "R_0402", "2", ""],
            ["R3", "10k", "R_0805", "1", ""],
        ]


class TestSeeedIdentifier:
    def test_one_part_number_is_one_order_line_whatever_the_value(self) -> None:
        items = [
            _item("J1", value="12-24V INPUT", footprint="PinHeader_1x02", mpn=SHARED_HEADER),
            _item("J5", value="RUN SWITCH", footprint="PinHeader_1x02", mpn=SHARED_HEADER),
        ]

        for ordered in _both_orders(items):
            assert _lines("seeed", ordered) == [(SHARED_HEADER, ("J1", "J5"), 2)]

    def test_value_fallback_ignores_the_footprint(self) -> None:
        # The Seeed sheet has no footprint column to tell such rows apart.
        items = [_item("R1"), _item("R2", footprint="R_0805")]

        for ordered in _both_orders(items):
            assert _lines("seeed", ordered) == [("", ("R1", "R2"), 2)]

    def test_value_fallback_never_joins_a_real_part_number_spelled_the_same(self) -> None:
        # R1's part number happens to read like R2's value; R2 has none.
        items = [_item("R1", value="resistor", mpn="10k"), _item("R2", value="10k")]

        for ordered in _both_orders(items):
            assert _lines("seeed", ordered) == [("", ("R2",), 1), ("10k", ("R1",), 1)]


# ---------------------------------------------------------------------------
# Items that are not BOMItem: the field names this module read before
# ---------------------------------------------------------------------------


@dataclass
class LegacyItem:
    """A caller-supplied item using the pre-#12110 field names."""

    reference: str
    value: str = "10k"
    footprint: str = "R_0402"
    mfr_part: str = ""
    seeed_sku: str = ""


@dataclass
class BothNamesItem(LegacyItem):
    mpn: str = ""


class TestLegacyFieldNames:
    @pytest.mark.parametrize("fab", FABS)
    @pytest.mark.parametrize("grouped", [True, False])
    def test_mfr_part_is_still_read(self, fab: str, grouped: bool) -> None:
        items = [
            LegacyItem("R1", mfr_part="RC0402"),
            LegacyItem("R2", mfr_part="RC0402"),
            LegacyItem("R3", mfr_part="ERJ2"),
        ]

        for ordered in _both_orders(items):
            lines = _lines(fab, ordered, grouped=grouped)

            if grouped:
                assert lines == [("ERJ2", ("R3",), 1), ("RC0402", ("R1", "R2"), 2)]
            else:
                assert lines == [
                    ("ERJ2", ("R3",), 1),
                    ("RC0402", ("R1",), 1),
                    ("RC0402", ("R2",), 1),
                ]

    @pytest.mark.parametrize("fab", FABS)
    def test_mpn_wins_over_mfr_part(self, fab: str) -> None:
        items = [BothNamesItem("R1", mfr_part="OLD", mpn="NEW")]

        assert _lines(fab, items) == [("NEW", ("R1",), 1)]

    @pytest.mark.parametrize("fab", FABS)
    def test_placeholder_mpn_falls_back_to_mfr_part(self, fab: str) -> None:
        items = [BothNamesItem("R1", mpn=" ~ ", mfr_part="RC0402"), _item("R2", mpn="RC0402")]

        for ordered in _both_orders(items):
            assert _lines(fab, ordered) == [("RC0402", ("R1", "R2"), 2)]

    def test_seeed_skips_placeholders_in_all_identifier_fields(self) -> None:
        items = [
            BothNamesItem("R1", mpn="~", mfr_part=" ~ ", seeed_sku="301010299"),
            LegacyItem("R2", seeed_sku="~"),
        ]

        assert _lines("seeed", items) == [("", ("R2",), 1), ("301010299", ("R1",), 1)]

    def test_seeed_sku_identifies_a_part_without_a_part_number(self) -> None:
        items = [
            LegacyItem("R1", seeed_sku="301010299"),
            LegacyItem("R2", value="10K 1%", seeed_sku="301010299"),
            LegacyItem("R3", seeed_sku="301010300"),
            LegacyItem("R4"),
        ]

        for ordered in _both_orders(items):
            assert _lines("seeed", ordered) == [
                ("", ("R4",), 1),
                ("301010299", ("R1", "R2"), 2),
                ("301010300", ("R3",), 1),
            ]

    def test_seeed_prefers_the_part_number_to_the_sku(self) -> None:
        items = [LegacyItem("R1", mfr_part="RC0402", seeed_sku="301010299")]

        assert _lines("seeed", items) == [("RC0402", ("R1",), 1)]

    @pytest.mark.parametrize("fab", ["pcbway", "generic"])
    def test_seeed_sku_is_not_a_part_number_elsewhere(self, fab: str) -> None:
        items = [LegacyItem("R1", seeed_sku="301010299"), LegacyItem("R2", seeed_sku="301010300")]

        assert _lines(fab, items) == [("", ("R1", "R2"), 2)]
