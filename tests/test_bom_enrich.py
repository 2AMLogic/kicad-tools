"""Tests for BOM LCSC auto-enrichment (export.bom_enrich)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kicad_tools.export.bom_enrich import EnrichmentReport, enrich_bom_lcsc
from kicad_tools.parts.cache import PartsCache
from kicad_tools.schema.bom import BOMItem

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_item(
    ref: str,
    value: str,
    footprint: str,
    lcsc: str = "",
    dnp: bool = False,
    mpn: str = "",
) -> BOMItem:
    """Build a BOMItem with minimal required fields."""
    return BOMItem(
        reference=ref,
        value=value,
        footprint=footprint,
        lib_id="Device:R",
        lcsc=lcsc,
        dnp=dnp,
        mpn=mpn,
    )


def _make_suggester_mock(mock_instance: MagicMock) -> None:
    """Configure a mock PartSuggester with no cache (default for tests)."""
    mock_instance.__enter__ = MagicMock(return_value=mock_instance)
    mock_instance.__exit__ = MagicMock(return_value=False)
    # Ensure the cache fallback path finds no cache
    mock_client = MagicMock()
    mock_client.cache = None
    mock_instance._get_client.return_value = mock_client


def _put_resistor_part(cache: PartsCache, lcsc: str = "C25744", package: str = "0402") -> None:
    """Seed the catalogue record that positively establishes a chip resistor's package."""
    from kicad_tools.parts.models import Part

    cache.put(
        Part(
            lcsc_part=lcsc,
            mfr_part="RC0402FR-0710KL",
            description=f"10kΩ ±1% 62.5mW {package}",
            package=package,
        )
    )


def _mock_suggestion(lcsc_part: str, is_basic: bool = True, confidence: float = 0.8):
    """Return a mock PartSuggestion whose best_suggestion has the given LCSC part."""
    from kicad_tools.cost.suggest import PartSuggestion, SuggestedPart

    best = SuggestedPart(
        lcsc_part=lcsc_part,
        mfr_part="MFR-XXXX",
        description="Test part",
        package="0402",
        stock=5000,
        is_basic=is_basic,
        is_preferred=False,
        unit_price=0.001,
        confidence=confidence,
    )
    return PartSuggestion(
        reference="R1",
        value="10k",
        footprint="Resistor_SMD:R_0402_1005Metric",
        package="0402",
        existing_lcsc=None,
        suggestions=[best],
        best_suggestion=best,
    )


def _mock_no_match():
    """Return a mock PartSuggestion with no match."""
    from kicad_tools.cost.suggest import PartSuggestion

    return PartSuggestion(
        reference="U1",
        value="STM32C011F4P6",
        footprint="Package_SO:TSSOP-20",
        package="TSSOP-20",
        existing_lcsc=None,
        suggestions=[],
        best_suggestion=None,
        error="no matching parts found",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestEnrichBomLcsc:
    """Tests for the enrich_bom_lcsc function."""

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_auto_matches_missing_lcsc(self, MockSuggester):
        """Items without LCSC get populated from PartSuggester."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        mock_instance.suggest_for_component.return_value = _mock_suggestion("C25744")
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("R2", "10k", "Resistor_SMD:R_0402_1005Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # Both items should now have the LCSC number
        assert items[0].lcsc == "C25744"
        assert items[1].lcsc == "C25744"

        # Report should show 1 auto-matched group
        assert report.auto_matched == 1
        assert report.unmatched == 0
        assert report.already_populated == 0

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_preserves_existing_lcsc(self, MockSuggester):
        """Items with existing LCSC are not searched and are left as-is."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric", lcsc="C1525"),
            _make_item("C2", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # Existing LCSC preserved and propagated to group mate
        assert items[0].lcsc == "C1525"
        assert items[1].lcsc == "C1525"

        # suggest_for_component should NOT have been called
        mock_instance.suggest_for_component.assert_not_called()

        assert report.already_populated == 1
        assert report.auto_matched == 0

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_reports_unmatched(self, MockSuggester):
        """Unmatched parts appear in the report."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        mock_instance.suggest_for_component.return_value = _mock_no_match()
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("U1", "STM32C011F4P6", "Package_SO:TSSOP-20"),
        ]

        report = enrich_bom_lcsc(items)

        assert items[0].lcsc == ""
        assert report.unmatched == 1
        assert len(report.unmatched_entries) == 1
        assert report.unmatched_entries[0].value == "STM32C011F4P6"

    @patch("kicad_tools.cost.suggest.PartSuggester._get_client")
    @patch("kicad_tools.parts.lcsc.LCSCClient._get_session")
    def test_null_list_yields_clean_unmatched_reason(self, mock_session, mock_get_client):
        """A no-match query (API ``"list": null``) reports a clean reason.

        End-to-end regression for #4407: previously the null candidate list
        raised ``TypeError: 'NoneType' object is not iterable`` inside
        ``LCSCClient.search()``; that TypeError was swallowed by
        ``suggest_for_component``'s broad ``except`` and stored verbatim as the
        per-part reason, so ``summary_lines()`` printed
        ``... (J1) ('NoneType' object is not iterable)``. With the parse-site
        guard the query flows through the normal unmatched path and reports the
        user-facing ``"no matching parts found"`` reason instead.
        """
        from kicad_tools.parts import LCSCClient

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "code": 200,
            "data": {"componentPageInfo": {"list": None, "total": 0}},
        }
        mock_resp.raise_for_status = MagicMock()
        mock_session.return_value.post.return_value = mock_resp

        # Real client (no cache / no offline catalog / no rate limit) so the
        # real search() + parse path runs against the mocked null response.
        client = LCSCClient(use_cache=False, use_local_catalog=False, rate_limit=0)
        mock_get_client.return_value = client

        items = [
            _make_item(
                "J1",
                "PinHeader_1x02",
                "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
            ),
        ]

        report = enrich_bom_lcsc(items)

        # The live search was actually exercised (not short-circuited).
        assert mock_session.return_value.post.called

        # Clean unmatched outcome, no leaked exception.
        assert items[0].lcsc == ""
        assert report.unmatched == 1
        entry = report.unmatched_entries[0]
        assert entry.source == "unmatched"
        assert entry.error == "no matching parts found"

        # The raw exception string must never reach user-facing output.
        summary = "\n".join(report.summary_lines())
        assert "not iterable" not in summary
        assert "no matching parts found" in summary

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_skips_dnp_items(self, MockSuggester):
        """DNP items are not searched."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric", dnp=True),
        ]

        report = enrich_bom_lcsc(items)

        assert items[0].lcsc == ""
        assert report.total_groups == 0
        mock_instance.suggest_for_component.assert_not_called()

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_groups_by_value_footprint(self, MockSuggester):
        """Same value+footprint searched only once, result applied to all."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        mock_instance.suggest_for_component.return_value = _mock_suggestion("C25744")
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("R2", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("R3", "10k", "Resistor_SMD:R_0402_1005Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # All items get the same LCSC
        for item in items:
            assert item.lcsc == "C25744"

        # Only one search call for the group
        mock_instance.suggest_for_component.assert_called_once()
        assert report.auto_matched == 1

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_different_values_searched_separately(self, MockSuggester):
        """Different value+footprint combos are searched independently."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)

        # Return different parts for different searches
        def side_effect(*, reference, value, footprint, existing_lcsc):
            if value == "10k":
                return _mock_suggestion("C25744")
            else:
                return _mock_suggestion("C1525")

        mock_instance.suggest_for_component.side_effect = side_effect
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
        ]

        report = enrich_bom_lcsc(items)

        assert items[0].lcsc == "C25744"
        assert items[1].lcsc == "C1525"
        assert report.auto_matched == 2

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_mixed_existing_and_missing(self, MockSuggester):
        """Mix of items with and without LCSC numbers."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        mock_instance.suggest_for_component.return_value = _mock_suggestion("C25744")
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric", lcsc="C1525"),
        ]

        report = enrich_bom_lcsc(items)

        assert items[0].lcsc == "C25744"  # auto-matched
        assert items[1].lcsc == "C1525"  # preserved
        assert report.auto_matched == 1
        assert report.already_populated == 1

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_suggester_exception_handled(self, MockSuggester):
        """If PartSuggester.suggest_for_component raises, item is unmatched."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        # The suggest_for_component itself doesn't raise; errors are reported
        # via suggestion.error. But the PartSuggester catches exceptions internally.
        # Let's test the case where it returns an error suggestion.
        from kicad_tools.cost.suggest import PartSuggestion

        error_suggestion = PartSuggestion(
            reference="R1",
            value="10k",
            footprint="Resistor_SMD:R_0402_1005Metric",
            package="0402",
            existing_lcsc=None,
            suggestions=[],
            best_suggestion=None,
            error="API timeout",
        )
        mock_instance.suggest_for_component.return_value = error_suggestion
        MockSuggester.return_value = mock_instance

        items = [_make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric")]
        report = enrich_bom_lcsc(items)

        assert items[0].lcsc == ""
        assert report.unmatched == 1
        assert report.unmatched_entries[0].error == "API timeout"


class TestEnrichBomLcscExplicitSourcing:
    """Regression coverage for #4995: an explicit MPN/supplier with no LCSC
    (a spec-overlay/CSV-preserved non-LCSC part) must never be silently
    assigned a generic (value, footprint) auto-match.

    Board06's fixture is the real-world reproduction: J1 is a Samtec
    connector (``mpn="Samtec TSW-102-07-G-S"``, no ``lcsc``) grouped by
    (value, footprint) with other 2-pin-header-shaped parts; the bug
    assigned it an unrelated JLCPCB catalog LCSC ID (``C404027``).
    """

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_explicit_mpn_no_lcsc_skips_auto_match(self, MockSuggester):
        """An item with mpn set, lcsc empty, ref in spec_refs is never
        sent to the generic auto-matcher and stays unresolved."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        MockSuggester.return_value = mock_instance

        items = [
            _make_item(
                "J1",
                "Conn_02x01",
                "Connector_PinHeader_2.54mm:PinHeader_2x01_P2.54mm_Vertical",
                mpn="Samtec TSW-102-07-G-S",
            ),
        ]

        report = enrich_bom_lcsc(items, spec_refs={"J1"})

        # (a) LCSC stays empty -- no generic guess was substituted.
        assert items[0].lcsc == ""

        # (b) The catalog search path was never invoked for this group.
        mock_instance.suggest_for_component.assert_not_called()

        assert report.entries[0].source == "spec_unresolved"
        assert report.spec_unresolved == 1
        assert report.unmatched == 0  # distinct bucket from "no match found"

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_shared_group_protects_only_spec_sourced_ref(self, MockSuggester):
        """Explicit intent protects its reference without blocking an unselected peer."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        MockSuggester.return_value = mock_instance

        items = [
            _make_item(
                "J2",
                "Conn_02x08",
                "Samtec_TSW:TSW-108-07-G-S",
                mpn="Samtec TSW-108-07-G-S",
            ),
            _make_item("J3", "Conn_02x08", "Samtec_TSW:TSW-108-07-G-S"),
        ]

        report = enrich_bom_lcsc(items, spec_refs={"J2"})

        assert items[0].lcsc == ""
        mock_instance.suggest_for_component.assert_called_once()
        assert report.spec_unresolved == 1
        assert report.spec_unresolved_entries[0].references == ["J2"]

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_mpn_and_lcsc_both_set_takes_existing_lcsc_path(self, MockSuggester):
        """No regression: an item with BOTH mpn and lcsc set already takes
        the existing_lcsc branch and is reported as 'spec', not
        'spec_unresolved'."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        MockSuggester.return_value = mock_instance

        items = [
            _make_item(
                "U1",
                "STM32G031F6P6",
                "Package_QFP:LQFP-32_7x7mm_P0.8mm",
                lcsc="C529330",
                mpn="STM32G031F6P6",
            ),
        ]

        report = enrich_bom_lcsc(items, spec_refs={"U1"})

        assert items[0].lcsc == "C529330"
        mock_instance.suggest_for_component.assert_not_called()
        assert report.entries[0].source == "spec"
        assert report.spec_unresolved == 0

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_mpn_without_spec_ref_matches_exact_catalogue_mpn(self, MockSuggester):
        """An item with mpn set but whose ref is NOT in spec_refs (e.g. an
        mpn carried over from the schematic library, not the project spec)
        may still be matched when the exact catalogue MPN agrees."""
        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)
        mock_instance.suggest_for_component.return_value = _mock_suggestion("C25744")
        mock_instance.suggest_for_component.return_value.best_suggestion.mfr_part = (
            "RC0402FR-0710KL"
        )
        MockSuggester.return_value = mock_instance

        items = [
            _make_item(
                "R1",
                "10k",
                "Resistor_SMD:R_0402_1005Metric",
                mpn="RC0402FR-0710KL",
            ),
        ]

        report = enrich_bom_lcsc(items)  # no spec_refs at all

        assert items[0].lcsc == "C25744"
        mock_instance.suggest_for_component.assert_called_once()
        assert report.entries[0].source == "auto"

    def test_summary_lines_mentions_spec_unresolved(self):
        """The report summary distinguishes spec-unresolved from unmatched."""
        from kicad_tools.export.bom_enrich import EnrichmentEntry

        report = EnrichmentReport(
            entries=[
                EnrichmentEntry(
                    value="Conn_02x01",
                    footprint="TSW-102-07-G-S",
                    references=["J1"],
                    lcsc_part="",
                    source="spec_unresolved",
                    error="explicit MPN set via project spec/CSV with no LCSC",
                ),
            ]
        )
        lines = report.summary_lines()
        assert "1 explicitly sourced (no LCSC)" in lines[0]
        assert "0 unmatched" in lines[0]
        assert any("Explicitly-sourced parts left unresolved" in line for line in lines)
        assert report.spec_unresolved == 1
        assert report.unmatched == 0


class TestEnrichBomLcscCircuitBreaker:
    """Tests for enrichment loop short-circuit on 403 Forbidden."""

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_stops_remaining_lookups(self, MockSuggester):
        """After a 403 with empty cache, remaining groups are unmatched."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)

        # First call raises LCSCForbiddenError
        mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
            _make_item("L1", "4.7uH", "Inductor_SMD:L_0603_1608Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # suggest_for_component should only be called once (for the first group)
        assert mock_instance.suggest_for_component.call_count == 1

        # All three groups should be unmatched with the 403 error
        assert report.unmatched == 3
        for entry in report.entries:
            assert entry.source == "unmatched"
            assert "403" in entry.error

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_preserves_existing_lcsc_in_remaining_groups(self, MockSuggester):
        """Groups with existing LCSC are still handled after 403."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)

        # The first group that needs a lookup will get 403
        mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
        MockSuggester.return_value = mock_instance

        items = [
            # Group 1: has existing LCSC -- processed before any API call
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric", lcsc="C1525"),
            # Group 2: needs lookup -- will trigger 403
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            # Group 3: needs lookup -- should be skipped
            _make_item("L1", "4.7uH", "Inductor_SMD:L_0603_1608Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # Group 1 should still be from schematic
        assert report.already_populated == 1
        assert items[0].lcsc == "C1525"

        # Groups 2 and 3 should be unmatched with 403
        assert report.unmatched == 2
        assert mock_instance.suggest_for_component.call_count == 1

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_successful_before_403(self, MockSuggester):
        """Groups matched before the 403 keep their results."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        mock_instance = MagicMock()
        _make_suggester_mock(mock_instance)

        call_count = [0]

        def side_effect(*, reference, value, footprint, existing_lcsc):
            call_count[0] += 1
            if call_count[0] == 1:
                return _mock_suggestion("C25744")
            raise LCSCForbiddenError("403 Forbidden")

        mock_instance.suggest_for_component.side_effect = side_effect
        MockSuggester.return_value = mock_instance

        items = [
            _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
            _make_item("L1", "4.7uH", "Inductor_SMD:L_0603_1608Metric"),
        ]

        report = enrich_bom_lcsc(items)

        # First group was successfully matched
        assert items[0].lcsc == "C25744"
        assert report.auto_matched == 1

        # Remaining groups unmatched with 403
        assert report.unmatched == 2

        # Only 2 API calls made (first success, second 403, third skipped)
        assert mock_instance.suggest_for_component.call_count == 2


class TestEnrichBomLcscCacheFallback:
    """Tests for cache fallback when API returns 403."""

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_falls_back_to_enrichment_cache(self, MockSuggester):
        """When API is forbidden, cached enrichment matches are used."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        # Create a real PartsCache with pre-populated enrichment matches
        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            _put_resistor_part(cache)
            cache.put_enrichment_match(
                "10k",
                "Resistor_SMD:R_0402_1005Metric",
                "C25744",
                confidence=0.85,
                part_type="Basic",
            )
            cache.put_enrichment_match(
                "100nF",
                "Capacitor_SMD:C_0402_1005Metric",
                "C1525",
                confidence=0.9,
                part_type="Basic",
            )

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            # Wire up the real cache
            mock_instance._get_client.return_value.cache = cache

            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
                _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
            ]

            report = enrich_bom_lcsc(items)

            # Both should be resolved from cache
            assert items[0].lcsc == "C25744"
            assert items[1].lcsc == "C1525"
            assert report.cache_matched == 2
            assert report.unmatched == 0

            # Verify source is "cache" for both entries
            for entry in report.entries:
                assert entry.source == "cache"

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_mixed_cache_hit_and_miss(self, MockSuggester):
        """When API is forbidden, parts not in cache remain unmatched."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            # Only cache the resistor, not the capacitor
            _put_resistor_part(cache)
            cache.put_enrichment_match(
                "10k",
                "Resistor_SMD:R_0402_1005Metric",
                "C25744",
                confidence=0.85,
                part_type="Basic",
            )

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache

            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
                _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
            ]

            report = enrich_bom_lcsc(items)

            assert items[0].lcsc == "C25744"
            assert items[1].lcsc == ""
            assert report.cache_matched == 1
            assert report.unmatched == 1

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_auto_match_populates_enrichment_cache(self, MockSuggester):
        """Successful auto-matches are stored in the enrichment cache."""
        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache
            mock_instance.suggest_for_component.return_value = _mock_suggestion(
                "C25744", confidence=0.8
            )
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            ]

            enrich_bom_lcsc(items)

            # Verify the match was stored in the enrichment cache
            match = cache.get_enrichment_match("10k", "Resistor_SMD:R_0402_1005Metric")
            assert match is not None
            assert match["lcsc_part"] == "C25744"
            assert match["confidence"] == 0.8
            assert match["part_type"] == "Basic"

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_cache_fallback_uses_expired_entries(self, MockSuggester):
        """Expired enrichment cache entries are still used when API is forbidden."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            # Create cache with very short TTL so entries expire immediately
            cache = PartsCache(db_path=Path(tmp) / "test.db", ttl_days=0)
            _put_resistor_part(cache)
            cache.put_enrichment_match(
                "10k",
                "Resistor_SMD:R_0402_1005Metric",
                "C25744",
                confidence=0.85,
                part_type="Basic",
            )

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache

            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            ]

            report = enrich_bom_lcsc(items)

            # Should still resolve from expired cache
            assert items[0].lcsc == "C25744"
            assert report.cache_matched == 1
            assert report.unmatched == 0

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_403_empty_cache_reports_unmatched(self, MockSuggester):
        """With empty cache and API forbidden, parts are unmatched (no crash)."""
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache

            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            ]

            report = enrich_bom_lcsc(items)

            assert items[0].lcsc == ""
            assert report.unmatched == 1
            assert report.cache_matched == 0


class TestEnrichBomLcscDeterminism:
    """Regression tests for degraded-mode (API-forbidden) determinism.

    Issue #3935: BOM enrichment was observed to drift across "identical"
    runs (8 -> 9 -> 10 matches) when the JLCPCB API was intermittently
    available. The drift comes from the enrichment cache *accumulating*
    matches across runs -- not from any nondeterminism within a single
    call. These tests pin the contract: for a fixed cache state and fixed
    input, two API-forbidden runs produce byte-identical reports.
    """

    def _seed_cache(self, cache: PartsCache) -> None:
        """Populate the enrichment cache with a known set of matches."""
        _put_resistor_part(cache)
        cache.put_enrichment_match(
            "10k",
            "Resistor_SMD:R_0402_1005Metric",
            "C25744",
            confidence=0.85,
            part_type="Basic",
        )
        cache.put_enrichment_match(
            "100nF",
            "Capacitor_SMD:C_0402_1005Metric",
            "C1525",
            confidence=0.9,
            part_type="Basic",
        )

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_two_offline_runs_produce_identical_reports(self, MockSuggester):
        """AC5: two 403-forbidden runs with the same cache are byte-identical.

        This is the direct regression guard for the sweep-observed drift:
        with a frozen cache state and frozen inputs, the degraded-mode
        output must not change between runs.
        """
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            self._seed_cache(cache)

            def _run() -> EnrichmentReport:
                mock_instance = MagicMock()
                _make_suggester_mock(mock_instance)
                mock_instance._get_client.return_value.cache = cache
                mock_instance.suggest_for_component.side_effect = LCSCForbiddenError(
                    "403 Forbidden"
                )
                MockSuggester.return_value = mock_instance
                # One cache hit ("10k"), one cache miss ("47uF" -> unmatched),
                # exercising both the cache and unmatched degraded branches.
                items = [
                    _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
                    _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
                    _make_item("C2", "47uF", "Capacitor_SMD:C_0805_2012Metric"),
                ]
                return enrich_bom_lcsc(items)

            report1 = _run()
            report2 = _run()

            # @dataclass generates field-by-field __eq__, so this asserts
            # same entries, sources, lcsc_part values, confidences, order.
            # ``inventory.read_at`` stamps the wall-clock read of the seeded
            # catalogue record; every other field must be identical.
            for report in (report1, report2):
                for entry in report.entries:
                    entry.inventory.pop("read_at", None)
            assert report1.entries == report2.entries
            assert report1 == report2

            # Sanity: the cache state was not mutated between runs, so the
            # bucket counts are stable and reflect the seeded state.
            assert report1.cache_matched == 2
            assert report1.unmatched == 1
            assert report2.cache_matched == 2
            assert report2.unmatched == 1

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_offline_run_does_not_mutate_cache(self, MockSuggester):
        """The API-forbidden path performs pure reads (no cache writes).

        If a degraded run wrote to the cache, the second run could observe
        a different state -- the exact mechanism behind the reported drift.
        """
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            self._seed_cache(cache)

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache
            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
                # A brand-new (value, footprint) that is NOT in the cache:
                # a degraded run must not write it back.
                _make_item("C2", "47uF", "Capacitor_SMD:C_0805_2012Metric"),
            ]

            enrich_bom_lcsc(items)

            # The uncached group must remain absent -- no write-back occurred.
            assert (
                cache.get_enrichment_match(
                    "47uF", "Capacitor_SMD:C_0805_2012Metric", ignore_expiry=True
                )
                is None
            )
            # The seeded entries are untouched.
            match = cache.get_enrichment_match(
                "10k", "Resistor_SMD:R_0402_1005Metric", ignore_expiry=True
            )
            assert match is not None
            assert match["lcsc_part"] == "C25744"

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_offline_run_emits_warning_not_debug(self, MockSuggester, caplog):
        """AC2: degraded mode surfaces a WARNING-level message to callers.

        The 403 circuit breaker and each stale cache fallback must log at
        WARNING (not be silenced to DEBUG), so an operator reviewing logs
        can tell a connected run from an offline one.
        """
        import logging

        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            self._seed_cache(cache)

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache
            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
            ]

            with caplog.at_level(logging.WARNING, logger="kicad_tools.export.bom_enrich"):
                enrich_bom_lcsc(items)

            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            # The 403 circuit-breaker warning must be present.
            assert any("403 Forbidden" in r.getMessage() for r in warnings)
            # The stale cache fallback must also warn (degraded, verify-before-fab).
            assert any("Cache fallback" in r.getMessage() for r in warnings)

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_cache_bucket_surfaced_distinct_from_auto(self, MockSuggester):
        """AC3: the summary distinguishes cache-sourced entries from auto.

        A degraded run's ``cache`` count must be a distinct bucket in the
        summary so two exports can be compared without reading raw logs.
        """
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        with tempfile.TemporaryDirectory() as tmp:
            cache = PartsCache(db_path=Path(tmp) / "test.db")
            self._seed_cache(cache)

            mock_instance = MagicMock()
            _make_suggester_mock(mock_instance)
            mock_instance._get_client.return_value.cache = cache
            mock_instance.suggest_for_component.side_effect = LCSCForbiddenError("403 Forbidden")
            MockSuggester.return_value = mock_instance

            items = [
                _make_item("R1", "10k", "Resistor_SMD:R_0402_1005Metric"),
                _make_item("C1", "100nF", "Capacitor_SMD:C_0402_1005Metric"),
            ]

            report = enrich_bom_lcsc(items)
            summary = report.summary_lines()[0]

            # "cache" is a distinct bucket, and none were auto-matched.
            assert "2 from cache" in summary
            assert "0 auto-matched" in summary
            assert report.cache_matched == 2
            assert report.auto_matched == 0


class TestEnrichmentReport:
    """Tests for the EnrichmentReport dataclass."""

    def test_summary_lines_all_matched(self):
        """Summary with only auto-matched entries."""
        from kicad_tools.export.bom_enrich import EnrichmentEntry

        report = EnrichmentReport(
            entries=[
                EnrichmentEntry(
                    value="10k",
                    footprint="R_0402",
                    references=["R1", "R2"],
                    lcsc_part="C25744",
                    source="auto",
                    confidence=0.9,
                    part_type="Basic",
                ),
            ]
        )
        lines = report.summary_lines()
        assert "1 auto-matched" in lines[0]
        assert "0 unmatched" in lines[0]

    def test_summary_lines_with_cache(self):
        """Summary includes cache hit count when present."""
        from kicad_tools.export.bom_enrich import EnrichmentEntry

        report = EnrichmentReport(
            entries=[
                EnrichmentEntry(
                    value="10k",
                    footprint="R_0402",
                    references=["R1"],
                    lcsc_part="C25744",
                    source="cache",
                    confidence=0.85,
                    part_type="Basic",
                ),
            ]
        )
        lines = report.summary_lines()
        assert "1 from cache" in lines[0]
        assert "0 auto-matched" in lines[0]

    def test_summary_lines_with_unmatched(self):
        """Summary includes detail lines for unmatched parts."""
        from kicad_tools.export.bom_enrich import EnrichmentEntry

        report = EnrichmentReport(
            entries=[
                EnrichmentEntry(
                    value="STM32C011F4P6",
                    footprint="TSSOP-20",
                    references=["U1"],
                    lcsc_part="",
                    source="unmatched",
                    error="no matching parts found",
                ),
            ]
        )
        lines = report.summary_lines()
        assert "1 unmatched" in lines[0]
        assert len(lines) >= 2
        assert "STM32C011F4P6" in lines[2]  # after "Unmatched parts:" header

    def test_properties(self):
        """Test EnrichmentReport property accessors."""
        from kicad_tools.export.bom_enrich import EnrichmentEntry

        report = EnrichmentReport(
            entries=[
                EnrichmentEntry(
                    value="10k",
                    footprint="R_0402",
                    references=["R1"],
                    lcsc_part="C25744",
                    source="auto",
                ),
                EnrichmentEntry(
                    value="100nF",
                    footprint="C_0402",
                    references=["C1"],
                    lcsc_part="C1525",
                    source="schematic",
                ),
                EnrichmentEntry(
                    value="4.7uH",
                    footprint="L_0603",
                    references=["L1"],
                    lcsc_part="C99999",
                    source="cache",
                ),
                EnrichmentEntry(
                    value="IC1",
                    footprint="QFN-32",
                    references=["U1"],
                    lcsc_part="",
                    source="unmatched",
                ),
            ]
        )
        assert report.total_groups == 4
        assert report.auto_matched == 1
        assert report.already_populated == 1
        assert report.cache_matched == 1
        assert report.unmatched == 1


class TestExplicitSourcingMixedGroups:
    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_distinct_schematic_mpns_do_not_share_lcsc(self, MockSuggester):
        mock = MockSuggester.return_value
        _make_suggester_mock(mock)
        mock.suggest_for_component.return_value = _mock_no_match()
        footprint = "Resistor_SMD:R_1206_3216Metric"

        for reverse in (False, True):
            items = [
                _make_item("R1", "10k", footprint, lcsc="C12345", mpn="MPN-A"),
                _make_item("R2", "10k", footprint, mpn="MPN-B"),
            ]
            if reverse:
                items.reverse()

            report = enrich_bom_lcsc(items)

            assert {item.reference: item.lcsc for item in items} == {"R1": "C12345", "R2": ""}
            assert {tuple(e.references): e.source for e in report.entries} == {
                ("R1",): "schematic",
                ("R2",): "unmatched",
            }

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_peer_lcsc_never_reaches_explicit_mpn(self, MockSuggester):
        for reverse in (False, True):
            mock = MockSuggester.return_value
            _make_suggester_mock(mock)
            mock.suggest_for_component.reset_mock()
            items = [
                _make_item("J1", "CONN", "Header", mpn="Samtec TSW-102-07-G-S"),
                _make_item("J2", "CONN", "Header", lcsc="C12345"),
                _make_item("J3", "CONN", "Header"),
            ]
            if reverse:
                items.reverse()
            report = enrich_bom_lcsc(items, spec_refs={"J1"})
            by_ref = {item.reference: item for item in items}
            assert by_ref["J1"].lcsc == ""
            assert by_ref["J2"].lcsc == by_ref["J3"].lcsc == "C12345"
            assert [(e.source, e.references) for e in report.entries if "J1" in e.references] == [
                ("spec_unresolved", ["J1"])
            ]
            assert not any(e.source == "spec" for e in report.entries)
            mock.suggest_for_component.assert_not_called()

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_unprotected_peer_still_matches(self, MockSuggester):
        for reverse in (False, True):
            mock = MockSuggester.return_value
            _make_suggester_mock(mock)
            mock.suggest_for_component.reset_mock()
            mock.suggest_for_component.return_value = _mock_suggestion("C12345")
            items = [
                _make_item("J1", "CONN", "Header", mpn="Samtec TSW-102-07-G-S"),
                _make_item("J2", "CONN", "Header"),
            ]
            if reverse:
                items.reverse()
            report = enrich_bom_lcsc(items, spec_refs={"J1"})
            assert next(it for it in items if it.reference == "J1").lcsc == ""
            assert next(it for it in items if it.reference == "J2").lcsc == "C12345"
            assert [(e.source, e.references) for e in report.entries if "J2" in e.references] == [
                ("auto", ["J2"])
            ]
            mock.suggest_for_component.assert_called_once()

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_report_tracks_actual_spec_and_conflicting_existing_parts(self, MockSuggester):
        _make_suggester_mock(MockSuggester.return_value)
        items = [
            _make_item("J1", "CONN", "Header", lcsc="C111", mpn="Reviewed"),
            _make_item("J2", "CONN", "Header", lcsc="C222"),
            _make_item("J3", "CONN", "Header"),
        ]
        report = enrich_bom_lcsc(items, spec_refs={"J1"})
        entries = {ref: e for e in report.entries for ref in e.references}
        assert entries["J1"].source == "spec"
        assert entries["J1"].references == ["J1"]
        assert entries["J2"].lcsc_part == "C222"
        assert entries["J2"].source == entries["J3"].source == "schematic"
        assert items[0].lcsc == "C111" and items[1].lcsc == "C222"

    @patch("kicad_tools.export.bom_enrich.PartSuggester")
    def test_cache_hit_only_enriches_unprotected_peer(self, MockSuggester, tmp_path):
        from kicad_tools.parts.lcsc import LCSCForbiddenError

        cache = PartsCache(db_path=tmp_path / "parts.db")
        cache.put_enrichment_match("CONN", "Header", "C12345", confidence=0.9, part_type="Basic")
        mock = MockSuggester.return_value
        _make_suggester_mock(mock)
        mock._get_client.return_value.cache = cache
        mock.suggest_for_component.side_effect = LCSCForbiddenError("offline fixture")
        for reverse in (False, True):
            items = [
                _make_item("J1", "CONN", "Header", mpn="Samtec TSW-102-07-G-S"),
                _make_item("J2", "CONN", "Header"),
            ]
            if reverse:
                items.reverse()
            report = enrich_bom_lcsc(items, spec_refs={"J1"})
            assert next(it for it in items if it.reference == "J1").lcsc == ""
            assert next(it for it in items if it.reference == "J2").lcsc == "C12345"
            assert [(e.source, e.references) for e in report.entries if "J2" in e.references] == [
                ("cache", ["J2"])
            ]


@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_rejects_incompatible_assembly_part(MockSuggester):
    cases = [
        ("R31", "330k 0.1%", "R_1206", "", "330kΩ ±1% 1206", True),
        ("R34", "3.30k 0.1%", "R_1206", "", "3.3kΩ ±5% 1206", True),
        ("R11", "10k 0.1%", "R_1206", "", "10kΩ ±0.05% 1206", False),
        ("R21", "100k 1W", "R_2512", "", "100kΩ 250mW 2512", True),
        ("R21", "100k 1/4W", "R_2512", "", "100kΩ 250mW 2512", False),
        ("R30", "330k", "R_MELF_MMB-0207", "MMB02070D3303BB200", "330kΩ 0603", True),
        ("SW1", "ARM", "Connector_Wire:SolderWire_1x02", "", "5V relay", True),
    ]
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    for ref, value, footprint, mpn, description, rejected in cases:
        suggestion = _mock_suggestion("C12345")
        suggestion.best_suggestion.description = description
        suggestion.best_suggestion.package = footprint.removeprefix("R_")
        mock.suggest_for_component.return_value = suggestion
        item = _make_item(ref, value, footprint, mpn=mpn)
        report = enrich_bom_lcsc([item])
        assert (not item.lcsc) == rejected, (ref, report.entries)
        assert (report.entries[0].source == "unmatched") == rejected


@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_cached_guess_needs_evidence_for_explicit_tolerance(MockSuggester, tmp_path):
    from kicad_tools.parts.lcsc import LCSCForbiddenError

    cache = PartsCache(db_path=tmp_path / "parts.db")
    from kicad_tools.parts.models import Part

    cache.put(
        Part(
            lcsc_part="C125845",
            mfr_part="RC1206FR-073K3L",
            description="3.3kΩ ±1% 1206",
            package="1206",
        )
    )
    cache.put_enrichment_match("3.3k 0.1%", "R_1206", "C125845", confidence=0.9, part_type="Ext")
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    mock._get_client.return_value.cache = cache
    mock.suggest_for_component.side_effect = LCSCForbiddenError("fixture")
    item = _make_item("R34", "3.3k 0.1%", "R_1206")
    report = enrich_bom_lcsc([item])
    assert not item.lcsc and "tolerance" in report.entries[0].error


def test_previous_csv_cannot_restore_incompatible_sourcing(tmp_path):
    from kicad_tools.export.bom_formats import apply_existing_lcsc_assignments
    from kicad_tools.parts.models import Part

    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(
        Part(lcsc_part="C17902", mfr_part="1206W4F1002T5E", description="10kΩ ±1%", package="1206")
    )
    precision = _make_item("R11", "10k 0.1%", "R_1206")
    remote = _make_item("SW1", "ARM", "Connector_Wire:SolderWire_1x02")
    ordinary = _make_item("R10", "10k", "R_1206")
    merged, refs = apply_existing_lcsc_assignments(
        [precision, remote, ordinary],
        {
            (precision.value, precision.footprint): "C17902",
            (remote.value, remote.footprint): "C28975",
            (ordinary.value, ordinary.footprint): "C17902",
        },
        parts_cache=cache,
    )
    assert (merged, refs) == (1, {"R10"})
    assert ordinary.lcsc == "C17902" and not precision.lcsc and not remote.lcsc


def test_previous_csv_checks_explicit_rating_properties_and_melf_body(tmp_path):
    from kicad_tools.export.bom_formats import apply_existing_lcsc_assignments
    from kicad_tools.parts.models import Part

    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(
        Part(
            lcsc_part="C17902",
            mfr_part="1206W4F1002T5E",
            description="10kΩ ±1% 125mW 1206",
            package="1206",
        )
    )
    chip = "Resistor_SMD:R_1206_3216Metric"
    melf = "Resistor_SMD:R_MELF_MMB-0207"
    r1 = _make_item("R1", "10k", chip)
    r1.properties = {"Tolerance": "0.1%", "Power": "250 mW"}
    r2 = _make_item("R2", "10k", chip)  # no stated ratings: compatible
    r5 = _make_item("R5", "10k", melf)
    existing = {("10k", chip): "C17902", ("10k", melf): "C17902"}
    merged, refs = apply_existing_lcsc_assignments([r1, r2, r5], existing, parts_cache=cache)
    assert (merged, refs) == (1, {"R2"})
    assert r2.lcsc == "C17902" and not r1.lcsc and not r5.lcsc


# --- Review round 3 (#10424): per-receiver acceptance, positive evidence, ratings ---

_CHIP_1206 = "Resistor_SMD:R_1206_3216Metric"


def _precision_item(ref: str):
    item = _make_item(ref, "10k", _CHIP_1206)
    item.properties = {"Tolerance": "0.1%", "Power": "250 mW"}
    return item


def _plain_1206_part(lcsc: str = "C17902", **overrides):
    from kicad_tools.parts.models import Part

    fields = {
        "lcsc_part": lcsc,
        "mfr_part": "1206W4F1002T5E",
        "description": "10kΩ ±1% 125mW 1206",
        "package": "1206",
    }
    fields.update(overrides)
    return Part(**fields)


def _suggestion_for(part):
    from kicad_tools.cost.suggest import PartSuggestion, SuggestedPart

    best = SuggestedPart(
        lcsc_part=part.lcsc_part,
        mfr_part=part.mfr_part,
        description=part.description,
        package=part.package,
        stock=5000,
        is_basic=True,
        is_preferred=False,
        unit_price=0.001,
        confidence=0.9,
        tolerance=part.tolerance,
        power_rating=part.power_rating,
    )
    return PartSuggestion(
        reference="R1",
        value="10k",
        footprint=_CHIP_1206,
        package="1206",
        existing_lcsc=None,
        suggestions=[best],
        best_suggestion=best,
    )


@pytest.mark.parametrize("precision_first", [True, False])
@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_search_checks_each_receiver_in_both_orders(MockSuggester, precision_first, tmp_path):
    cache = PartsCache(db_path=tmp_path / "parts.db")
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    mock._get_client.return_value.cache = cache
    mock.suggest_for_component.return_value = _suggestion_for(_plain_1206_part())
    r1, r2 = _make_item("R1", "10k", _CHIP_1206), _precision_item("R2")
    report = enrich_bom_lcsc([r2, r1] if precision_first else [r1, r2])
    assert r1.lcsc == "C17902" and not r2.lcsc
    assert any(e.references == ["R2"] and e.source == "unmatched" for e in report.entries)
    assert cache.get_enrichment_match("10k", _CHIP_1206)["lcsc_part"] == "C17902"


@pytest.mark.parametrize("precision_first", [True, False])
@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_cache_fallback_checks_each_receiver_in_both_orders(
    MockSuggester, precision_first, tmp_path
):
    from kicad_tools.parts.lcsc import LCSCForbiddenError

    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(_plain_1206_part())
    cache.put_enrichment_match("10k", _CHIP_1206, "C17902", confidence=0.9, part_type="Basic")
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    mock._get_client.return_value.cache = cache
    mock.suggest_for_component.side_effect = LCSCForbiddenError("fixture")
    r1, r2 = _make_item("R1", "10k", _CHIP_1206), _precision_item("R2")
    enrich_bom_lcsc([r2, r1] if precision_first else [r1, r2])
    assert r1.lcsc == "C17902" and not r2.lcsc
    assert cache.get_enrichment_match("10k", _CHIP_1206, ignore_expiry=True) is not None


@pytest.mark.parametrize("precision_first", [True, False])
@pytest.mark.parametrize("same_power", [True, False])
@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_explicit_code_does_not_reach_incompatible_sibling(
    MockSuggester, precision_first, same_power, tmp_path
):
    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(_plain_1206_part())
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    mock._get_client.return_value.cache = cache
    r1, r2 = _make_item("R1", "10k", _CHIP_1206), _precision_item("R2")
    if same_power:
        r1.properties = r2.properties = {"Power": "250 mW"}
    r1.lcsc = "C17902"
    enrich_bom_lcsc([r2, r1] if precision_first else [r1, r2])
    assert r1.lcsc == "C17902" and not r2.lcsc


@pytest.mark.parametrize("precision_first", [True, False])
@pytest.mark.parametrize("unreadable_power", [True, False])
def test_previous_csv_checks_each_receiver_in_both_orders(
    precision_first, unreadable_power, tmp_path
):
    from kicad_tools.export.bom_formats import apply_existing_lcsc_assignments

    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(_plain_1206_part())
    r1, r2 = _make_item("R1", "10k", _CHIP_1206), _precision_item("R2")
    if unreadable_power:
        r2.properties = {"Power": "0.25 watts"}
    apply_existing_lcsc_assignments(
        [r2, r1] if precision_first else [r1, r2],
        {("10k", _CHIP_1206): "C17902"},
        parts_cache=cache,
    )
    assert r1.lcsc == "C17902" and not r2.lcsc


@pytest.mark.parametrize(
    "overrides",
    [
        {"package": "Axial", "description": "10kΩ ±0.1% 250mW"},
        {"package": "", "description": "10kΩ ±0.1% 250mW", "mfr_part": "ABC"},
    ],
)
@patch("kicad_tools.export.bom_enrich.PartSuggester")
def test_chip_package_needs_positive_evidence(MockSuggester, overrides, tmp_path):
    from kicad_tools.export.bom_formats import apply_existing_lcsc_assignments

    part = _plain_1206_part(tolerance="0.1%", power_rating="250 mW", **overrides)
    cache = PartsCache(db_path=tmp_path / "parts.db")
    cache.put(part)
    mock = MockSuggester.return_value
    _make_suggester_mock(mock)
    mock._get_client.return_value.cache = cache
    mock.suggest_for_component.return_value = _suggestion_for(part)
    item = _make_item("R1", "10k", _CHIP_1206)
    enrich_bom_lcsc([item])
    assert not item.lcsc
    csv_item = _make_item("R1", "10k", _CHIP_1206)
    apply_existing_lcsc_assignments([csv_item], {("10k", _CHIP_1206): "C17902"}, parts_cache=cache)
    assert not csv_item.lcsc
    # A cached mapping with no catalogue record at all is not positive evidence either.
    empty = PartsCache(db_path=tmp_path / "empty.db")
    bare = _make_item("R1", "10k", _CHIP_1206)
    apply_existing_lcsc_assignments([bare], {("10k", _CHIP_1206): "C17902"}, parts_cache=empty)
    assert not bare.lcsc


def test_ratings_come_from_the_catalogue_record():
    from kicad_tools.export.lcsc_value_check import sourcing_problem

    item = _precision_item("R2")
    pulse = _plain_1206_part(description="10kΩ ±0.1% pulse power 1 W, rated power 125 mW 1206")
    assert sourcing_problem(item, pulse)
    structured = _plain_1206_part(description="10kΩ 1206", tolerance="0.1%", power_rating="250 mW")
    assert sourcing_problem(item, structured) is None


# --- Review round 4 (#10424): package evidence, measurement kind, numeric forms, wire landings ---


def test_review4_numeric_forms_parse_completely():
    from kicad_tools.export.lcsc_value_check import _watts, stated_ratings

    assert _watts("1 / 8 W") == 0.125
    assert _watts(".25 W") == 0.25
    item = _make_item("R1", "10k", _CHIP_1206)
    item.properties = {"Tolerance": ".1%", "Power": ".25 W"}
    tol, power = stated_ratings(item)
    assert float(tol[1]) == 0.1 and power == 0.25


def test_review4_unrelated_measurements_do_not_establish_ratings():
    from kicad_tools.export.lcsc_value_check import sourcing_problem

    item = _precision_item("R1")
    pulse = _plain_1206_part(description="10kΩ 1206 pulse power 1 W", package="1206")
    drift = _plain_1206_part(description="10kΩ 1206 load-life resistance change ±0.1%")
    assert sourcing_problem(item, pulse)
    assert sourcing_problem(item, drift)
    frac = _plain_1206_part(power_rating="1 / 8 W", tolerance="0.1%")
    assert sourcing_problem(item, frac)


def test_review4_melf_needs_positive_body_evidence():
    from kicad_tools.export.lcsc_value_check import sourcing_problem
    from kicad_tools.parts.models import Part

    melf = _make_item("R1", "10k", "Resistor_SMD:R_MELF_MMB-0207")
    axial = Part(lcsc_part="C1", mfr_part="X", description="10kΩ", package="Axial")
    good = Part(lcsc_part="C2", mfr_part="X", description="10kΩ", package="MMB-0207")
    assert sourcing_problem(melf, axial)
    assert sourcing_problem(melf, None)
    assert sourcing_problem(melf, good) is None


@pytest.mark.parametrize(
    ("footprint", "package", "compatible"),
    [
        ("R_MELF_MMB-0207", "MMA-0204", False),
        ("R_MELF_MMB-0207", "MELF", False),
        ("R_MELF_MMB-0207", "MMB-0207", True),
        ("R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", "1206", False),
        ("R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", "Axial DIN0207", True),
    ],
)
def test_sourcing_requires_requested_body_size(footprint, package, compatible):
    from kicad_tools.export.lcsc_value_check import sourcing_problem

    row = _make_item("R1", "10k", footprint)
    assert (sourcing_problem(row, _plain_1206_part(package=package)) is None) == compatible


@pytest.mark.parametrize(("code", "power"), [("C98220", "100 mW"), ("C511023", "1 W")])
def test_captured_ratings_alongside_temperature_coefficient(code, power):
    from kicad_tools.export.lcsc_value_check import sourcing_problem
    from kicad_tools.parts.models import Part

    path = Path(__file__).parent / "fixtures/lcsc_fleet_packages_7166.json"
    part = Part(lcsc_part=code, **json.loads(path.read_text())["parts"][code])
    row = _make_item("R1", "10k" if code == "C98220" else "500mΩ", f"R_{part.package}")
    row.properties = {"Tolerance": "1%", "Power": power}
    assert sourcing_problem(row, part) is None


def test_review4_explicit_wire_landing_code_not_shared():
    from kicad_tools.export.bom_enrich import enrich_bom_lcsc

    fp = "Connector_Wire:SolderWire_1x02"
    r1, r2 = _make_item("R1", "10k", fp), _make_item("R2", "10k", fp)
    r1.lcsc = "C123456"
    enrich_bom_lcsc([r1, r2])
    assert r1.lcsc == "C123456" and not r2.lcsc


# --- Review round 5 (#10424): a model number's "W<digit>" is not a wattage ---


def test_review5_model_number_is_not_a_wattage():
    from kicad_tools.export.lcsc_value_check import _candidate_power, _watts

    # "0805W8F1002T5E" must not read as an 805 W rating (token boundary, #10589).
    assert _watts("0805W8F1002T5E") is None
    assert _watts("1206W4F1002T5E") is None
    assert _watts("125mW") == 0.125

    mpn = "0805W8F1002T5E"
    assert _candidate_power(_plain_1206_part(mfr_part=mpn, description=mpn)) is None
    described = _plain_1206_part(mfr_part=mpn, description=f"10kΩ ±1% 125mW 0805 {mpn}")
    assert _candidate_power(described) == 0.125


def _power_item(watts: str):
    item = _make_item("R1", "10k", _CHIP_1206)
    item.properties = {"Power": watts}
    return item


@pytest.mark.parametrize(
    ("requested", "description", "accepted"),
    [
        ("1 W", "10kΩ ±1% 0805W8F1002T5E", False),  # model only: no power evidence
        ("1 W", "10kΩ ±1% 125mW 0805", False),  # 125 mW part vs 1 W row
        ("1/8 W", "10kΩ ±1% 125mW 0805", True),
        ("1/8 W", "10kΩ ±1% 125mW 0805 0805W8F1002T5E", True),  # model appended
    ],
)
def test_review5_power_evidence_matrix(requested, description, accepted):
    from kicad_tools.export.lcsc_value_check import sourcing_problem

    part = _plain_1206_part(mfr_part="0805W8F1002T5E", description=description, package="1206")
    assert (sourcing_problem(_power_item(requested), part) is None) is accepted
