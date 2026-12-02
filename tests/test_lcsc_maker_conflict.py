"""Tests for LCSC manufacturer and datasheet conflict review items (Issue #11477).

Covers:
1. Pure helpers in ``kicad_tools.export.lcsc_value_check``:
   - ``find_maker_conflict`` (explicit manufacturer contradiction and
     empty-manufacturer + manufacturer-owned datasheet URL)
   - ``infer_manufacturer_from_datasheet``
   - ``normalize_component_manufacturer``
2. Integration with ``PreflightChecker._check_bom_lcsc_values()``:
   - Fixture A: Mornsun datasheet + empty manufacturer vs YLPTEC catalog
     (same ``F1212S-1WR3`` model string) -> WARN with both makers and URLs.
   - Fixture B: matching YLPTEC datasheet via distributor mirror
     (``datasheet.lcsc.com``) -> OK (no finding).
   - Negative / quiet cases: unknown host, empty/``~`` datasheet, empty
     catalog manufacturer, generic or maker-named footprint with no
     maker-specific document, DNP / virtual rows.
   - Never escalates to FAIL (even under ``strict_report_source=True``)
     and never mutates BOM or schematic files.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kicad_tools.export.lcsc_value_check import (
    MakerConflict,
    find_maker_conflict,
    infer_manufacturer_from_datasheet,
    normalize_component_manufacturer,
)
from kicad_tools.export.preflight import PreflightChecker, PreflightConfig
from kicad_tools.parts.cache import PartsCache
from kicad_tools.parts.jlcparts_catalog import JlcpartsCatalog
from kicad_tools.parts.models import Part
from kicad_tools.schema.bom import BOM, BOMItem

MORNSUN_DATASHEET = "https://www.mornsun-power.com/public/uploads/pdf/F_S-1WR3.pdf"
YLPTEC_MIRROR_DATASHEET = (
    "https://datasheet.lcsc.com/datasheet/pdf/"
    "ace0c64d55d0f72fa66960aa069ed6a1.pdf?productCode=C22749929#page=5"
)
YLPTEC_LCSC_DATASHEET = (
    "https://www.lcsc.com/datasheet/lcsc_datasheet_2408261501_YLPTEC-F1212S-1WR3_C22749929.pdf"
)
MORNSUN_SIP7_FOOTPRINT = "Converter_DCDC:Converter_DCDC_Mornsun_FxxxxS-1WR3_THT"
GENERIC_SIP7_FOOTPRINT = "Package_SIP:SIP-7_P2.54mm"


def _ylptec_part(datasheet_url: str = YLPTEC_MIRROR_DATASHEET) -> Part:
    return Part(
        lcsc_part="C22749929",
        mfr_part="F1212S-1WR3",
        manufacturer="YLPTEC",
        description="Isolated DC-DC Converter 12V 1W SIP-7",
        package="SIP,19.5x6mm",
        datasheet_url=datasheet_url,
        stock=299,
    )


def _make_item(
    ref: str,
    value: str = "F1212S-1WR3",
    footprint: str = MORNSUN_SIP7_FOOTPRINT,
    *,
    manufacturer: str = "",
    datasheet: str = "",
    mpn: str = "F1212S-1WR3",
    lcsc: str = "C22749929",
    dnp: bool = False,
    in_bom: bool = True,
) -> BOMItem:
    return BOMItem(
        reference=ref,
        value=value,
        footprint=footprint,
        lib_id="Converter_DCDC:F1212S-1WR3",
        datasheet=datasheet,
        manufacturer=manufacturer,
        mpn=mpn,
        lcsc=lcsc,
        dnp=dnp,
        in_bom=in_bom,
    )


def _make_cache(tmp_path: Path, parts: list[Part]) -> PartsCache:
    cache = PartsCache(db_path=tmp_path / "parts.db")
    for part in parts:
        cache.put(part)
    return cache


def _make_catalog(
    tmp_path: Path, rows: list[tuple[int, str, str, str, str, str]]
) -> JlcpartsCatalog:
    """Build a minimal jlcparts SQLite catalog with (lcsc_int, mfr, manufacturer, package, description, datasheet)."""
    db_path = tmp_path / "jlcparts.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE jlc_components (
            lcsc INTEGER PRIMARY KEY,
            mfr TEXT,
            manufacturer TEXT,
            package TEXT,
            description TEXT,
            datasheet TEXT,
            stock INTEGER,
            min_order INTEGER,
            price TEXT,
            library_type TEXT,
            preferred INTEGER,
            attributes TEXT
        )
        """
    )
    for lcsc_int, mfr, manufacturer, package, description, datasheet in rows:
        conn.execute(
            "INSERT INTO jlc_components VALUES (?, ?, ?, ?, ?, ?, 299, 1, '', 'extended', 0, '')",
            (lcsc_int, mfr, manufacturer, package, description, datasheet),
        )
    conn.commit()
    conn.close()
    return JlcpartsCatalog(db_path)


def _checker(
    tmp_path: Path,
    items: list[BOMItem],
    cache: PartsCache,
    *,
    catalog: JlcpartsCatalog | None = None,
    strict_report_source: bool = False,
) -> PreflightChecker:
    checker = PreflightChecker(
        pcb_path=tmp_path / "board.kicad_pcb",
        config=PreflightConfig(
            skip_drc=True,
            skip_erc=True,
            strict_report_source=strict_report_source,
        ),
        parts_cache=cache,
        parts_catalog=catalog,
    )
    checker._bom = BOM(items=items)
    return checker


# ---------------------------------------------------------------------------
# Unit tests: manufacturer normalization & datasheet host inference
# ---------------------------------------------------------------------------


class TestManufacturerNormalization:
    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ("YLPTEC", "ylptec"),
            ("  YLPTEC  ", "YLPTEC Co., Ltd."),
            ("Mornsun", "MORNSUN(金升阳)"),
            ("Mornsun", "Mornsun Guangzhou Science & Technology Co., Ltd."),
            ("Texas Instruments", "TI"),
            ("Texas Instruments", "Texas Instruments, Inc."),
            ("ON Semiconductor", "onsemi"),
            ("Würth Elektronik", "Wurth Elektronik GmbH & Co. KG"),
            ("STMicroelectronics", "ST Microelectronics N.V."),
            ("YAGEO", "Yageo Corp."),
            ("Diodes Inc.", "Diodes Incorporated"),
            ("Acme Electronics", "Acme Electronics Co., Ltd."),
            ("Bourns", "Bourns, Inc."),
        ],
    )
    def test_equivalent_names_normalize_equal(self, a: str, b: str):
        assert normalize_component_manufacturer(a) == normalize_component_manufacturer(b)
        assert normalize_component_manufacturer(a) != ""

    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ("Mornsun", "YLPTEC"),
            ("Texas Instruments", "Analog Devices"),
            ("Analog Devices", "Analog Microelectronics"),
            ("Murata", "TDK"),
            ("Acme", "Beta"),
        ],
    )
    def test_distinct_names_normalize_different(self, a: str, b: str):
        assert normalize_component_manufacturer(a) != normalize_component_manufacturer(b)

    @pytest.mark.parametrize("raw", ["", "   ", "~"])
    def test_empty_placeholders_normalize_empty(self, raw: str):
        assert normalize_component_manufacturer(raw) == ""


class TestDatasheetMakerInference:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (MORNSUN_DATASHEET, "Mornsun"),
            ("https://mornsun-power.com/public/uploads/pdf/F_S-1WR3.pdf", "Mornsun"),
            ("HTTP://WWW.MORNSUN-POWER.COM/public/uploads/pdf/F_S-1WR3.pdf", "Mornsun"),
            ("https://www.ti.com/lit/ds/symlink/lm358.pdf", "Texas Instruments"),
            ("https://www.st.com/resource/en/datasheet/stm32f103c8.pdf", "STMicroelectronics"),
            ("https://www.recom-power.com/pdf/Econoline/R1SX.pdf", "RECOM"),
        ],
    )
    def test_known_maker_hosts_identified(self, url: str, expected: str):
        assert infer_manufacturer_from_datasheet(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            YLPTEC_MIRROR_DATASHEET,
            YLPTEC_LCSC_DATASHEET,
            "https://mm.digikey.com/Volume0/opasdata/d220001/medias/docus/1234/part.pdf",
            "https://www.mouser.com/datasheet/2/123/part.pdf",
            "https://www.farnell.com/datasheets/12345.pdf",
            "https://docs.rs-online.com/abcd/part.pdf",
            "https://example.com/datasheets/F1212S-1WR3.pdf",
            "https://not-mornsun-power.com/public/uploads/pdf/F_S-1WR3.pdf",
            "https://mornsun-power.com.evil.example/F_S-1WR3.pdf",
            "",
            "   ",
            "~",
            "F_S-1WR3.pdf",
            "/local/mornsun-power.com/F_S-1WR3.pdf",
        ],
    )
    def test_distributor_mirrors_and_unknown_hosts_return_none(self, url: str):
        assert infer_manufacturer_from_datasheet(url) is None


# ---------------------------------------------------------------------------
# Unit tests: find_maker_conflict
# ---------------------------------------------------------------------------


class TestFindMakerConflict:
    def test_fixture_a_empty_mfr_mornsun_datasheet_vs_ylptec_catalog(self):
        part = _ylptec_part()
        conflict = find_maker_conflict("", MORNSUN_DATASHEET, part)

        assert isinstance(conflict, MakerConflict)
        assert conflict.kind == "datasheet_maker_mismatch"
        assert conflict.design_manufacturer == "Mornsun"
        assert conflict.design_manufacturer_source == "datasheet_url"
        assert conflict.design_datasheet == MORNSUN_DATASHEET
        assert conflict.catalog_manufacturer == "YLPTEC"
        assert conflict.catalog_datasheet == YLPTEC_MIRROR_DATASHEET

        desc = conflict.describe()
        assert "Mornsun" in desc
        assert "YLPTEC" in desc
        assert MORNSUN_DATASHEET in desc
        assert YLPTEC_MIRROR_DATASHEET in desc

    def test_fixture_b_distributor_mirror_datasheet_clears_finding(self):
        part = _ylptec_part()
        assert find_maker_conflict("", YLPTEC_MIRROR_DATASHEET, part) is None
        assert find_maker_conflict("", YLPTEC_LCSC_DATASHEET, part) is None

    def test_explicit_contradictory_manufacturers_flagged(self):
        part = _ylptec_part()
        conflict = find_maker_conflict("Mornsun", MORNSUN_DATASHEET, part)

        assert conflict is not None
        assert conflict.kind == "manufacturer_mismatch"
        assert conflict.design_manufacturer == "Mornsun"
        assert conflict.design_manufacturer_source == "manufacturer_field"
        assert conflict.catalog_manufacturer == "YLPTEC"
        desc = conflict.describe()
        assert "Mornsun" in desc
        assert "YLPTEC" in desc
        assert MORNSUN_DATASHEET in desc
        assert YLPTEC_MIRROR_DATASHEET in desc

    def test_explicit_contradictory_manufacturers_without_design_datasheet(self):
        part = _ylptec_part()
        conflict = find_maker_conflict("Mornsun", "~", part)

        assert conflict is not None
        assert conflict.kind == "manufacturer_mismatch"
        assert conflict.design_datasheet == ""
        desc = conflict.describe()
        assert "Mornsun" in desc
        assert "YLPTEC" in desc
        assert YLPTEC_MIRROR_DATASHEET in desc

    def test_equivalent_manufacturers_no_finding(self):
        part = _ylptec_part()
        assert find_maker_conflict("ylptec", YLPTEC_MIRROR_DATASHEET, part) is None
        assert find_maker_conflict("YLPTEC Co., Ltd.", "", part) is None

    def test_matching_datasheet_maker_no_finding(self):
        mornsun_part = Part(
            lcsc_part="C999999",
            mfr_part="F1212S-1WR3",
            manufacturer="MORNSUN(金升阳)",
            package="SIP-7",
            datasheet_url=YLPTEC_LCSC_DATASHEET,
        )
        assert find_maker_conflict("", MORNSUN_DATASHEET, mornsun_part) is None

    def test_unknown_datasheet_host_no_finding(self):
        part = _ylptec_part()
        assert find_maker_conflict("", "https://internal.example.org/docs/dcdc.pdf", part) is None

    def test_empty_or_tilde_datasheet_no_finding(self):
        part = _ylptec_part()
        assert find_maker_conflict("", "", part) is None
        assert find_maker_conflict("", "~", part) is None
        assert find_maker_conflict("~", "~", part) is None

    def test_empty_catalog_manufacturer_no_finding(self):
        part = Part(
            lcsc_part="C22749929",
            mfr_part="F1212S-1WR3",
            manufacturer="",
            package="SIP,19.5x6mm",
            datasheet_url=YLPTEC_MIRROR_DATASHEET,
        )
        assert find_maker_conflict("Mornsun", MORNSUN_DATASHEET, part) is None
        assert find_maker_conflict("", MORNSUN_DATASHEET, part) is None


# ---------------------------------------------------------------------------
# Integration tests: PreflightChecker._check_bom_lcsc_values
# ---------------------------------------------------------------------------


class TestPreflightMakerConflict:
    def test_fixture_a_warns_with_both_makers_and_both_urls(self, tmp_path: Path):
        """Fixture A: empty manufacturer + Mornsun datasheet vs YLPTEC catalog."""
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [_make_item("U1", manufacturer="", datasheet=MORNSUN_DATASHEET)]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.name == "bom_lcsc_values"
        assert result.status == "WARN"
        assert "manufacturer/datasheet" in result.message.lower()
        assert "U1" in result.details
        assert "C22749929" in result.details
        assert "Mornsun" in result.details
        assert "YLPTEC" in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_MIRROR_DATASHEET in result.details
        # Read-only: BOM item is never edited.
        assert items[0].manufacturer == ""
        assert items[0].datasheet == MORNSUN_DATASHEET

    def test_fixture_a_groups_four_identical_gate_driver_supplies(self, tmp_path: Path):
        """Four identical supplies yield one grouped WARN review item with all refs."""
        cache = _make_cache(tmp_path, [_ylptec_part(YLPTEC_LCSC_DATASHEET)])
        items = [
            _make_item(f"PS{i}", manufacturer="", datasheet=MORNSUN_DATASHEET) for i in range(1, 5)
        ]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"
        assert "1 manufacturer/datasheet review item" in result.message
        for ref in ("PS1", "PS2", "PS3", "PS4"):
            assert ref in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_LCSC_DATASHEET in result.details

    def test_fixture_a_never_escalates_to_fail_under_strict_preflight(self, tmp_path: Path):
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [_make_item("U1", manufacturer="", datasheet=MORNSUN_DATASHEET)]
        checker = _checker(tmp_path, items, cache, strict_report_source=True)

        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"

    def test_fixture_a_via_offline_catalog(self, tmp_path: Path):
        """Offline jlcparts catalog populates manufacturer + datasheet_url for conflict review."""
        empty_cache = _make_cache(tmp_path, [])
        catalog = _make_catalog(
            tmp_path,
            [
                (
                    22749929,
                    "F1212S-1WR3",
                    "YLPTEC",
                    "SIP,19.5x6mm",
                    "Isolated DC-DC 12V 1W",
                    YLPTEC_LCSC_DATASHEET,
                )
            ],
        )
        items = [_make_item("U1", manufacturer="", datasheet=MORNSUN_DATASHEET)]
        checker = _checker(tmp_path, items, empty_cache, catalog=catalog)

        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"
        assert "Mornsun" in result.details
        assert "YLPTEC" in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_LCSC_DATASHEET in result.details

    def test_fixture_b_distributor_mirror_datasheet_passes_ok(self, tmp_path: Path):
        """Fixture B: matching YLPTEC datasheet served from datasheet.lcsc.com -> OK."""
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [_make_item("U1", manufacturer="", datasheet=YLPTEC_MIRROR_DATASHEET)]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "OK"

    def test_explicit_contradictory_manufacturer_warns(self, tmp_path: Path):
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [_make_item("U1", manufacturer="Mornsun", datasheet=MORNSUN_DATASHEET)]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"
        assert "Mornsun" in result.details
        assert "YLPTEC" in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_MIRROR_DATASHEET in result.details

    def test_normalized_matching_manufacturer_passes_ok(self, tmp_path: Path):
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [_make_item("U1", manufacturer="YLPTEC Co., Ltd.", datasheet="")]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "OK"

    def test_generic_or_maker_named_footprint_without_maker_doc_passes_ok(self, tmp_path: Path):
        """Footprint names (generic or Mornsun-named) never trigger a finding on their own."""
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [
            _make_item("U1", footprint=GENERIC_SIP7_FOOTPRINT, manufacturer="", datasheet="~"),
            _make_item("U2", footprint=MORNSUN_SIP7_FOOTPRINT, manufacturer="", datasheet=""),
        ]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "OK"

    def test_dnp_and_virtual_items_skipped(self, tmp_path: Path):
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [
            _make_item("U1", manufacturer="Mornsun", datasheet=MORNSUN_DATASHEET, dnp=True),
            _make_item("U2", manufacturer="Mornsun", datasheet=MORNSUN_DATASHEET, in_bom=False),
        ]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "OK"

    def test_coexists_with_unverified_item_in_warn(self, tmp_path: Path):
        cache = _make_cache(tmp_path, [_ylptec_part()])
        items = [
            _make_item("U1", manufacturer="", datasheet=MORNSUN_DATASHEET),
            _make_item(
                "U2", value="10k", footprint="Resistor_SMD:R_0402_1005Metric", lcsc="C99999999"
            ),
        ]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"
        assert "U2 -> C99999999" in result.details
        assert "Mornsun" in result.details
        assert "YLPTEC" in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_MIRROR_DATASHEET in result.details

    def test_value_mismatch_still_fails(self, tmp_path: Path):
        cap_100n = Part(
            lcsc_part="C1525",
            mfr_part="CL05B104KO5NNNC",
            manufacturer="Samsung Electro-Mechanics",
            description="100nF 16V X7R 0402",
            package="0402",
            value="100nF",
        )
        cache = _make_cache(tmp_path, [_ylptec_part(), cap_100n])
        items = [
            _make_item("U1", manufacturer="", datasheet=MORNSUN_DATASHEET),
            _make_item(
                "C10",
                value="16nF",
                footprint="Capacitor_SMD:C_0402_1005Metric",
                lcsc="C1525",
                mpn="",
            ),
        ]
        checker = _checker(tmp_path, items, cache)

        result = checker._check_bom_lcsc_values()

        assert result.status == "FAIL"
        assert "C1525" in result.details
        assert "Mornsun" in result.details

    def test_end_to_end_from_schematic_file_is_read_only(self, tmp_path: Path):
        """A real schematic file with Mornsun Datasheet + empty Manufacturer triggers WARN without edits."""
        sch_text = f"""(kicad_sch
  (version 20231120)
  (generator "kicad-tools-test")
  (uuid "00000000-0000-0000-0000-000000000001")
  (paper "A4")
  (lib_symbols
    (symbol "Converter_DCDC:F1212S-1WR3"
      (property "Reference" "PS" (at 0 0 0))
      (property "Value" "F1212S-1WR3" (at 0 0 0))
      (property "Footprint" "{MORNSUN_SIP7_FOOTPRINT}" (at 0 0 0))
      (property "Datasheet" "{MORNSUN_DATASHEET}" (at 0 0 0))
    )
  )
  (symbol
    (lib_id "Converter_DCDC:F1212S-1WR3")
    (at 100 100 0)
    (unit 1)
    (in_bom yes)
    (on_board yes)
    (dnp no)
    (uuid "00000000-0000-0000-0000-000000000002")
    (property "Reference" "PS1" (at 100 95 0))
    (property "Value" "F1212S-1WR3" (at 100 105 0))
    (property "Footprint" "{MORNSUN_SIP7_FOOTPRINT}" (at 100 110 0))
    (property "Datasheet" "{MORNSUN_DATASHEET}" (at 100 115 0))
    (property "Manufacturer" "" (at 100 120 0))
    (property "MPN" "F1212S-1WR3" (at 100 125 0))
    (property "LCSC" "C22749929" (at 100 130 0))
  )
)
"""
        sch_path = tmp_path / "board.kicad_sch"
        sch_path.write_text(sch_text, encoding="utf-8")
        cache = _make_cache(tmp_path, [_ylptec_part()])

        checker = PreflightChecker(
            pcb_path=tmp_path / "board.kicad_pcb",
            schematic_path=sch_path,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
            parts_cache=cache,
        )
        result = checker._check_bom_lcsc_values()

        assert result.status == "WARN"
        assert "PS1" in result.details
        assert "Mornsun" in result.details
        assert "YLPTEC" in result.details
        assert MORNSUN_DATASHEET in result.details
        assert YLPTEC_MIRROR_DATASHEET in result.details
        assert sch_path.read_text(encoding="utf-8") == sch_text
