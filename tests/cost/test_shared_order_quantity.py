"""A single supplier inventory serves every fitted reference on an order."""

import csv
import io
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from kicad_tools.cli import bom_cmd, parts_cmd
from kicad_tools.cost.availability import (
    AvailabilityStatus,
    BOMAvailabilityResult,
    LCSCAvailabilityChecker,
    PartAvailabilityResult,
)
from kicad_tools.parts.lcsc import LCSCUnavailableError
from kicad_tools.parts.models import Part, PartPrice, SearchResult
from kicad_tools.schema.bom import BOM, BOMItem


def holder(ref, value, code="C123", **kwargs):
    return BOMItem(ref, value, "Holder:5x20", "Device:Fuseholder", lcsc=code, **kwargs)


def checker_for(stock, find_alternatives=False, **part_fields):
    fields = {
        "fetched_at": datetime.now(),
        "stock_source": "live",
        "prices": [PartPrice(1, 2.00), PartPrice(15, 1.00)],
    } | part_fields
    checker = LCSCAvailabilityChecker(find_alternatives=find_alternatives)
    checker._client = Mock()
    checker._client.lookup_many.return_value = {
        "C123": Part(lcsc_part="C123", stock=stock, **fields),
        "C456": Part(
            lcsc_part="C456",
            manufacturer="",
            mfr_part="",
            stock=20,
            fetched_at=datetime.now(),
            stock_source="live",
        ),
    }
    return checker


@pytest.mark.parametrize("api", ["check_bom", "check_items"])
@pytest.mark.parametrize("stock,enough", [(10, False), (15, True)])
def test_one_stock_pool_and_price_break_across_fitted_lines(api, stock, enough):
    items = [
        holder("F1", "secondary"),
        holder("F2", "bank"),
        holder("F3", "bank", "c123"),
        holder("F4", "bank", dnp=True),
        holder("F5", "bank", in_bom=False),
    ]
    checker = checker_for(stock)
    result = getattr(checker, api)(BOM(items) if api == "check_bom" else items, quantity=5)
    assert sum(i.quantity_needed for i in result.items) == 15
    assert result.all_available == enough
    assert all(i.sufficient_stock == enough for i in result.items)
    assert {i.to_dict()["order_quantity_needed"] for i in result.items} == {15}
    assert result.total_cost == 15.00


def test_matching_value_and_footprint_keep_different_order_codes_and_uncoded_line():
    items = [holder("F1", "bank"), holder("F2", "bank", "C456"), holder("F3", "bank", "")]
    result = checker_for(10).check_bom(BOM(items), quantity=5)
    assert {(i.reference, i.lcsc_part, i.quantity_needed) for i in result.items} == {
        ("F1", "C123", 5),
        ("F2", "C456", 5),
        ("F3", None, 5),
    }
    assert not result.all_available


def test_dnp_first_does_not_hide_a_fitted_reference():
    result = checker_for(10).check_bom(BOM([holder("F1", "bank", dnp=True), holder("F2", "bank")]))
    assert [(i.reference, i.quantity_needed) for i in result.items] == [("F2", 1)]


@pytest.mark.parametrize("api", ["check_bom", "check_items"])
@pytest.mark.parametrize("stock", [0, 4, 1_000_000])
@pytest.mark.parametrize("source", ["offline", "live"])
def test_unverified_stock_stays_unknown_under_combined_demand(api, stock, source):
    # An offline observation is unverified by origin; a live one older than a
    # day is unverified by age and triggers the live refetch.
    stale = {"fetched_at": datetime.now() - timedelta(days=2)} if source == "live" else {}
    checker = checker_for(stock, stock_source=source, **stale)
    items = [holder("F1", "bank"), holder("F2", "secondary")]

    result = getattr(checker, api)(BOM(items) if api == "check_bom" else items, quantity=5)

    assert {i.to_dict()["order_quantity_needed"] for i in result.items} == {10}
    for row in result.items:
        assert row.status is AvailabilityStatus.UNKNOWN
        assert row.in_stock is False
        assert row.sufficient_stock is False
        if source == "offline":
            assert row.error == "Stock unverified: refresh live inventory"
        else:
            assert row.error.startswith("Live refetch failed")
    summary = result.summary()
    assert (summary["unverified"], summary["available"]) == (2, 0)
    assert (summary["low_stock"], summary["out_of_stock"], summary["all_available"]) == (
        0,
        0,
        False,
    )


@pytest.mark.parametrize("api", ["check_bom", "check_items"])
def test_alternatives_screen_and_price_at_combined_demand(api):
    checker = checker_for(
        3, find_alternatives=True, prices=[PartPrice(1, 2.00), PartPrice(10, 1.00)]
    )
    checker._client.search.return_value = SearchResult(
        query="FUSE-5x20",
        parts=[
            Part(lcsc_part="C123", stock=50, prices=[PartPrice(1, 2.00), PartPrice(10, 1.00)]),
            Part(lcsc_part="C900", stock=7),
            Part(lcsc_part="C901", stock=50, prices=[PartPrice(1, 1.50), PartPrice(10, 1.20)]),
        ],
    )
    items = [holder("F1", "bank", mpn="FUSE-5x20"), holder("F2", "secondary", mpn="FUSE-5x20")]

    result = getattr(checker, api)(BOM(items) if api == "check_bom" else items, quantity=5)

    assert [i.status for i in result.items] == [AvailabilityStatus.LOW_STOCK] * 2
    for row in result.items:
        # C900 covers one row's 5 but not the order's 10; the original is skipped.
        assert [(a.lcsc_part, a.stock) for a in row.alternatives] == [("C901", 50)]
        # Priced at the combined 10 ($1.20 vs $1.00), not the row's 5 ($1.50 vs $2.00).
        assert row.alternatives[0].price_diff == pytest.approx(0.20)
    checker._client.search.assert_called_with("FUSE-5x20", in_stock=True, page_size=10)


def low_stock_rows():
    shared = PartAvailabilityResult(
        reference="F1",
        value="bank",
        footprint="Holder:5x20",
        mpn=None,
        lcsc_part="C123",
        quantity_needed=5,
        order_quantity_needed=15,
        quantity_available=10,
        status=AvailabilityStatus.LOW_STOCK,
        in_stock=True,
    )
    single = PartAvailabilityResult(
        reference="F2",
        value="secondary",
        footprint="Holder:5x20",
        mpn=None,
        lcsc_part="C456",
        quantity_needed=5,
        quantity_available=2,
        status=AvailabilityStatus.LOW_STOCK,
        in_stock=True,
    )
    return BOMAvailabilityResult(items=[shared, single])


def test_bom_table_keeps_row_quantity_and_marks_combined_demand(capsys):
    bom_cmd.output_availability_table(low_stock_rows())
    shared, single = [
        re.split(r"\s{2,}", line.strip())
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("F")
    ]
    assert shared[3:] == ["5", "10", "! low_stock (order needs 15)"]
    assert single[3:] == ["5", "2", "! low_stock"]


def test_bom_csv_keeps_row_quantity_and_adds_combined_demand(capsys):
    bom_cmd.output_availability_csv(low_stock_rows())
    header, shared, single = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    needed = header.index("Quantity Needed")
    assert header[-1] == "Order Quantity Needed"
    assert (shared[needed], shared[-1]) == ("5", "15")
    assert (single[needed], single[-1]) == ("5", "5")


def test_parts_table_shows_row_quantity_and_combined_demand(capsys):
    result = low_stock_rows()
    parts_cmd._availability_table(result, result.items, Path("board.kicad_sch"), 1)
    out = capsys.readouterr().out
    assert "    Stock: 10 (need 5 for this row, 15 for this code)" in out
    assert "    Stock: 2 (need 5)\n" in out


@pytest.mark.parametrize("api", ["check_bom", "check_items"])
@pytest.mark.parametrize("stock,enough", [(2, False), (4, True)])
def test_supplier_minimum_can_exceed_aggregate_fitted_quantity(api, stock, enough):
    checker = checker_for(stock, min_order=4, prices=[PartPrice(1, 2.00), PartPrice(4, 1.00)])
    items = [holder("D3", "left"), holder("D4", "right")]
    result = getattr(checker, api)(BOM(items) if api == "check_bom" else items)

    assert result.all_available == enough
    assert sum(i.quantity_needed for i in result.items) == 2
    for row in result.items:
        assert row.sufficient_stock == enough
        assert row.to_dict()["order_quantity_needed"] == 4
        assert row.unit_price == 1.00
        assert row.extended_price == 1.00


def test_alternative_uses_its_own_minimum_and_price_tier():
    checker = checker_for(
        2, find_alternatives=True, min_order=4, prices=[PartPrice(1, 2.00), PartPrice(4, 1.00)]
    )
    checker._client.search.return_value = SearchResult(
        query="LAMP",
        parts=[
            Part(lcsc_part="C900", stock=3, min_order=2, prices=[PartPrice(2, 1.50)]),
            Part(lcsc_part="C901", stock=4, min_order=5),
        ],
    )
    [row] = checker.check_bom(BOM([holder("D3", "red", mpn="LAMP")]), quantity=2).items
    assert [(a.lcsc_part, a.price_diff) for a in row.alternatives] == [("C900", 0.50)]


@pytest.mark.parametrize("api", ["check_bom", "check_items"])
@pytest.mark.parametrize(
    "stock,source,expected_status",
    [(200, "live", "available"), (0, "live", "out_of_stock"), (200, "offline", "unknown")],
)
def test_availability_serializes_exact_catalog_identity_separately_from_bom(
    api, stock, source, expected_status
):
    checker = checker_for(stock, stock_source=source, manufacturer="MDD", mfr_part="BZT52C16")
    # C123 and C456 were found, C999 was absent, and C404 could not be checked.
    lookup = checker._client.lookup_many
    lookup.side_effect = LCSCUnavailableError(
        "partial batch", partial_results=lookup.return_value, unavailable_parts={"C404"}
    )
    items = [
        holder("D1", "16V", mpn="reviewed BOM MPN"),
        holder("D2", "16V", code="C999", mpn="unresolved BOM MPN"),
        holder("D3", "16V", code="", mpn="uncoded BOM MPN"),
        holder("D4", "16V", code="C404", mpn="unavailable BOM MPN"),
        holder("D5", "16V", code="C456", mpn="BOM MPN for empty catalog identity"),
    ]
    result = getattr(checker, api)(BOM(items) if api == "check_bom" else items)
    records = {row.reference: row.to_dict() for row in result.items}

    assert records["D1"]["mpn"] == "reviewed BOM MPN"
    assert records["D2"]["mpn"] == "unresolved BOM MPN"
    assert {
        ref: (row["status"], row["catalog_manufacturer"], row["catalog_mpn"])
        for ref, row in records.items()
    } == {
        "D1": (expected_status, "MDD", "BZT52C16"),
        "D2": ("not_found", None, None),
        "D3": ("no_lcsc", None, None),
        "D4": ("unavailable", None, None),
        "D5": ("low_stock", None, None),
    }
