"""A DNP sibling neither hides nor inflates a fitted part (Issue #12149).

R1 is marked do not populate (DNP) and R2 is fitted; both share a value and
footprint, so they fall into one default BOM group.  Assembly validation, the
cost estimate and part suggestions used to read ``items[0].dnp`` to keep or
drop that whole group, so swapping the two symbols in the schematic changed
the answer.  Each consumer must now give the answer it gives for R2 alone.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from kicad_tools.assembly.validation import AssemblyValidator
from kicad_tools.cli import main
from kicad_tools.cost.estimator import ManufacturingCostEstimator
from kicad_tools.cost.suggest import PartSuggester
from kicad_tools.parts.models import SearchResult
from kicad_tools.schema.bom import BOM, extract_bom
from kicad_tools.schema.pcb import PCB

PCB_PATH = Path(__file__).parent / "fixtures" / "pin1_marker.kicad_pcb"
BOARDS = 5
CODE = "C25804"

FITTED_R2 = ("R2", False, "")
ORDERS = {
    "dnp_first": lambda dnp_r1: (dnp_r1, FITTED_R2),
    "dnp_last": lambda dnp_r1: (FITTED_R2, dnp_r1),
}
# The unpopulated R1 without, then with, a supplier code of its own.
DNP_R1 = {"dnp_uncoded": ("R1", True, ""), "dnp_coded": ("R1", True, CODE)}


def _schematic(tmp_path: Path, name: str, *symbols: tuple[str, bool, str]) -> Path:
    """Write a schematic holding 10k 0402 resistors as ``(reference, dnp, lcsc)``."""
    blocks = []
    for index, (reference, dnp, lcsc) in enumerate(symbols):
        lcsc_property = f' (property "LCSC" "{lcsc}")' if lcsc else ""
        blocks.append(
            f'  (symbol (lib_id "Device:R") (at {10 * (index + 1)} 10 0) (unit 1)'
            f" (in_bom yes) (on_board yes) (dnp {'yes' if dnp else 'no'})\n"
            f'    (property "Reference" "{reference}") (property "Value" "10k")'
            f' (property "Footprint" "0402"){lcsc_property})'
        )
    path = tmp_path / f"{name}.kicad_sch"
    path.write_text(
        "(kicad_sch (version 20230121) (generator eeschema)\n" + "\n".join(blocks) + ")\n"
    )
    return path


@pytest.fixture(params=sorted(ORDERS))
def order(request) -> str:
    return request.param


@pytest.fixture(params=sorted(DNP_R1))
def mixed(request, order, tmp_path) -> Path:
    """R1 (DNP) and R2 (fitted) in one group, in either symbol order."""
    return _schematic(tmp_path, "mixed", *ORDERS[order](DNP_R1[request.param]))


@pytest.fixture
def fitted_only(tmp_path) -> Path:
    """The control: R2 alone."""
    return _schematic(tmp_path, "fitted_only", FITTED_R2)


class _Supplier:
    """Stands in for the LCSC client and records every call made to it."""

    def __init__(self, *args, **kwargs):
        self.lookups: list[list[str]] = []
        self.searches: list[str] = []

    def lookup_many(self, codes):
        self.lookups.append(sorted(codes))
        return {}

    def search(self, query, **kwargs):
        self.searches.append(query)
        return SearchResult(query=query)

    def close(self):
        pass


@pytest.fixture
def supplier(monkeypatch) -> _Supplier:
    """One recording supplier behind validation, pricing and suggestions."""
    client = _Supplier()
    monkeypatch.setattr(AssemblyValidator, "_get_client", lambda self: client)
    monkeypatch.setattr(PartSuggester, "_get_client", lambda self: client)
    monkeypatch.setattr("kicad_tools.parts.LCSCClient", lambda *args, **kwargs: client)
    return client


def _validate(path: Path) -> dict:
    with AssemblyValidator() as validator:
        report = validator.validate_bom(extract_bom(str(path)), BOARDS).to_dict()
    del report["validated_at"]
    return report


def _estimate(path: Path) -> dict:
    estimator = ManufacturingCostEstimator(use_lcsc_pricing=True)
    estimate = estimator.estimate(
        pcb=PCB.load(str(PCB_PATH)), bom=extract_bom(str(path)), quantity=BOARDS
    )
    return estimate.to_dict()


def _suggest(path: Path) -> list[dict]:
    with PartSuggester() as suggester:
        return asdict(suggester.suggest_for_bom(extract_bom(str(path))))["suggestions"]


def _cli(argv: list[str], capsys) -> tuple[int, dict]:
    code = main(argv)
    return code, json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# R1 (DNP) + R2 (fitted) must read as R2 alone, whichever symbol comes first
# ---------------------------------------------------------------------------


def test_validation_reports_the_fitted_part_alone(mixed, fitted_only, supplier):
    report = _validate(mixed)

    assert report == _validate(fitted_only)
    assert report["summary"]["assembly_ready"] is False
    assert [(row["references"], row["status"], row["quantity"]) for row in report["items"]] == [
        ("R2", "no_lcsc", BOARDS)
    ]
    # R1's own supplier code is never looked up on R2's behalf.
    assert supplier.lookups == []


def test_cost_estimate_prices_and_places_the_fitted_part_alone(mixed, fitted_only, supplier):
    estimate = _estimate(mixed)

    assert estimate == _estimate(fitted_only)
    components = estimate["components"]
    assert (components["total_parts"], components["unique_parts"]) == (1, 1)
    assert [(row["reference"], row["quantity"], row["lcsc"]) for row in components["items"]] == [
        ("R2", 1, None)
    ]
    specs = estimate["assembly"]["specs"]
    assert (specs["smt_parts"], specs["unique_parts"]) == (1, 1)
    assert supplier.lookups == []


def test_suggestions_search_for_the_fitted_part_alone(mixed, fitted_only, supplier):
    suggestions = _suggest(mixed)
    searches = list(supplier.searches)

    assert suggestions == _suggest(fitted_only)
    assert [(row["reference"], row["existing_lcsc"]) for row in suggestions] == [("R2", None)]
    # One search for R2: R1 neither hides the group nor answers with its code.
    assert len(searches) == 1
    # ...and the control then made that same single search.
    assert supplier.searches == searches * 2


def test_bom_validate_cli_fails_in_either_order(mixed, fitted_only, supplier, capsys):
    argv = ["--validate", "--quantity", str(BOARDS), "--format", "json"]
    code, report = _cli(["bom", str(mixed), *argv], capsys)
    control_code, control = _cli(["bom", str(fitted_only), *argv], capsys)

    assert code == control_code == 1
    del report["validated_at"], control["validated_at"]
    assert report == control
    assert [row["references"] for row in report["items"]] == ["R2"]


def test_estimate_cost_cli_matches_in_either_order(mixed, fitted_only, capsys):
    argv = ["--no-lcsc", "--quantity", str(BOARDS), "--format", "json"]
    code, estimate = _cli(["estimate", "cost", str(PCB_PATH), "--bom", str(mixed), *argv], capsys)
    control_code, control = _cli(
        ["estimate", "cost", str(PCB_PATH), "--bom", str(fitted_only), *argv], capsys
    )

    assert code == control_code == 0
    assert estimate == control
    assert estimate["components"]["total_parts"] == 1
    assert estimate["assembly"]["specs"]["smt_parts"] == 1


# ---------------------------------------------------------------------------
# Controls: nothing fitted, and everything fitted
# ---------------------------------------------------------------------------


@pytest.fixture
def all_dnp(tmp_path) -> Path:
    return _schematic(tmp_path, "all_dnp", ("R1", True, CODE), ("R2", True, ""))


def test_all_dnp_bom_is_an_empty_assembly(all_dnp, supplier, capsys):
    report = _validate(all_dnp)
    assert report["items"] == []
    assert report["summary"]["total_items"] == 0
    assert report["summary"]["assembly_ready"] is True

    estimate = _estimate(all_dnp)
    assert estimate["components"]["items"] == []
    specs = estimate["assembly"]["specs"]
    assert (specs["smt_parts"], specs["unique_parts"]) == (0, 0)

    assert _suggest(all_dnp) == []
    assert supplier.lookups == []
    assert supplier.searches == []

    code, _ = _cli(["bom", str(all_dnp), "--validate", "--format", "json"], capsys)
    assert code == 0


@pytest.mark.parametrize("references", [("R1", "R2"), ("R2", "R1")])
def test_fully_fitted_group_stays_one_line(references, tmp_path, supplier):
    path = _schematic(tmp_path, "fitted", *((reference, False, "") for reference in references))

    report = _validate(path)
    assert [(row["references"], row["status"], row["quantity"]) for row in report["items"]] == [
        ("R1, R2", "no_lcsc", 2 * BOARDS)
    ]

    estimate = _estimate(path)
    assert [row["quantity"] for row in estimate["components"]["items"]] == [2]
    assert estimate["assembly"]["specs"]["smt_parts"] == 2

    # The first fitted reference in schematic order names the suggestion.
    assert [row["reference"] for row in _suggest(path)] == [references[0]]
    assert len(supplier.searches) == 1


@pytest.mark.parametrize("coded_first", [True, False])
def test_fitted_sibling_still_shares_its_supplier_code(coded_first, tmp_path, supplier):
    """Only an unpopulated part stops lending its code to the group."""
    symbols = [("R1", False, CODE), ("R2", False, "")]
    path = _schematic(tmp_path, "shared", *(symbols if coded_first else reversed(symbols)))

    report = _validate(path)
    assert [(row["references"], row["lcsc_part"], row["quantity"]) for row in report["items"]] == [
        ("R1, R2", CODE, 2 * BOARDS)
    ]
    assert [row["existing_lcsc"] for row in _suggest(path)] == [CODE]
    assert [row["lcsc"] for row in _estimate(path)["components"]["items"]] == [CODE]
    # One lookup each from validation and pricing, and no search.
    assert supplier.lookups == [[CODE], [CODE]]
    assert supplier.searches == []


def test_default_grouping_still_includes_dnp(tmp_path):
    """The public ``BOM.grouped()`` default is unchanged: DNP is opt-out."""
    bom: BOM = extract_bom(str(_schematic(tmp_path, "mixed", DNP_R1["dnp_uncoded"], FITTED_R2)))

    assert [group.references for group in bom.grouped()] == ["R1, R2"]
    assert [group.references for group in bom.grouped(include_dnp=False)] == ["R2"]
