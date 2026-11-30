"""A single supplier inventory serves every fitted reference on an order."""

from datetime import datetime
from unittest.mock import Mock

import pytest

from kicad_tools.cost.availability import LCSCAvailabilityChecker
from kicad_tools.parts.models import Part, PartPrice
from kicad_tools.schema.bom import BOM, BOMItem


def holder(ref, value, code="C123", **kwargs):
    return BOMItem(ref, value, "Holder:5x20", "Device:Fuseholder", lcsc=code, **kwargs)


def checker_for(stock):
    checker = LCSCAvailabilityChecker(find_alternatives=False)
    checker._client = Mock()
    checker._client.lookup_many.return_value = {
        "C123": Part(
            lcsc_part="C123",
            stock=stock,
            fetched_at=datetime.now(),
            stock_source="live",
            prices=[PartPrice(1, 2.00), PartPrice(15, 1.00)],
        ),
        "C456": Part(lcsc_part="C456", stock=20, fetched_at=datetime.now(), stock_source="live"),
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
