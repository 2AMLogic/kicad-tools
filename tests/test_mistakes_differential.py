"""Differential-pair length findings from detect-mistakes (issue #12159)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.cli import mistakes_cmd
from kicad_tools.explain.checks import DifferentialPairSkewCheck
from kicad_tools.schema.pcb import PCB


def _board(*traces: tuple[str, float]) -> PCB:
    pcb = PCB.create()
    for i, (name, length) in enumerate(traces):
        y = 10 + 2 * i
        pcb.add_trace((10, y), (10 + length, y), net=name)
    return pcb


@pytest.mark.parametrize(
    ("first", "second", "severity"),
    [
        ("USB1_D", "USB2_D", "error"),
        ("HDMI_D0", "HDMI_D1", "warning"),
        ("ETH0_TX", "ETH1_TX", "warning"),
    ],
)
def test_each_port_is_checked_separately(first, second, severity):
    pcb = _board((first + "+", 30), (second + "-", 20), (second + "+", 30), (first + "-", 20))
    findings = DifferentialPairSkewCheck().check(pcb)
    assert sorted((m.components, m.severity) for m in findings) == [
        ([base + "+", base + "-"], severity) for base in (first, second)
    ]


@pytest.mark.parametrize(
    ("positive", "negative", "severity"),
    [
        ("USB_DP", "USB_DN", "error"),
        ("USB_DP", "USB_DM", "error"),
        ("usb_dp", "usb_dm", "error"),
        ("USBDP", "USBDM", "error"),
        ("USB_DP1", "USB_DM1", "error"),
        ("USB_D+_CONN", "USB_D-_CONN", "error"),
        ("TXP", "TXN", "warning"),
        ("DP_TXP", "DP_TXN", "warning"),
        ("ETH_RXP", "ETH_RXN", "warning"),
        ("/conn/D+", "/conn/D-", "error"),
        ("CONN_D+", "CONN_D-", "error"),
        ("HSD+", "HSD-", "error"),
        ("/Ethernet/D+", "/Ethernet/D-", "error"),
        ("Net-(J1-D+)", "Net-(J1-D-)", "error"),
        ("Net-(J1-D+-PadA6)", "Net-(J1-D--PadA7)", "error"),
        ("USB_SSTXP", "USB_SSTXN", "error"),
        ("USB3_SSRXP", "USB3_SSRXN", "error"),
        ("SSTXP1", "SSTXN1", "warning"),
        ("PCIETXP", "PCIETXN", "warning"),
        ("UDP", "UDM", "error"),
        ("HSDP", "HSDM", "error"),
        ("HSDP_CONN", "HSDM_CONN", "error"),
        ("HSD+_CONN", "HSD-_CONN", "error"),
        ("USB_OTGDP", "USB_OTGDM", "error"),
        ("PHYDP1", "PHYDM1", "error"),
        ("USB.DP", "USB.DM", "error"),
        ("USB_DP.1", "USB_DM.1", "error"),
        ("Net-(U1-HSDP)", "Net-(U1-HSDM)", "error"),
        ("Net-(U1-PA12{slash}USB_DP)", "Net-(U1-PA11{slash}USB_DM)", "error"),
        ("Net-(U1-GPIO20{slash}USB_D+)", "Net-(U1-GPIO19{slash}USB_D-)", "error"),
        ("USB_DPLUS", "USB_DMINUS", "error"),
        ("DPLUS", "DMINUS", "error"),
        ("usb_dplus", "usb_dminus", "error"),
        ("USB_DPlus", "USB_DMinus", "error"),
        ("HSDPLUS1_CONN", "HSDMINUS1_CONN", "error"),
        ("Net-(J1-DPLUS-PadA6)", "Net-(J1-DMINUS-PadA7)", "error"),
        ("ETH_TXPOS", "ETH_TXNEG", "warning"),
        ("USBCDP_CONN", "USBCDM_CONN", "error"),
        ("USB_TXP[0]", "USB_TXN[0]", "error"),
        ("USB_DPA", "USB_DMA", "error"),
        ("USB_D+IN", "USB_D-IN", "error"),
        ("HDMI_D0+", "HDMI_D0-", "warning"),
        ("MIPI_CLK+", "MIPI_CLK-", "warning"),
        ("ISENSE_A+", "ISENSE_A-", "warning"),
    ],
)
def test_pair_spellings_preserve_polarity_and_severity(positive, negative, severity):
    pcb = _board((negative, 20), (positive, 30))
    [finding] = DifferentialPairSkewCheck().check(pcb)
    assert finding.components == [positive, negative]
    assert finding.severity == severity
    assert finding.measurements == {
        "positive_length_mm": 30,
        "negative_length_mm": 20,
        "skew_mm": 10,
    }


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("DMA_REQ", "ADMIN_EN"),
        ("ADP_EN", "ADM_EN"),
        ("Net-(U1-ADP_EN)", "Net-(U1-ADM_EN)"),
        ("/DP_IO/CLK", "/DM_IO/CLK"),
        ("/HSDP/CLK", "/HSDM/CLK"),
        ("TXPWR", "TXNWR"),
        ("CARDPOS", "CARDNEG"),
        ("USB1_DPLUS", "USB2_DMINUS"),
        ("USB1_D+", "USB2_D-"),
        ("USB_DP1", "USB_DM2"),
        ("/A/USB_DP", "/a/USB_DM"),
        ("Net-(J1-D+-PadA6)", "Net-(J2-D--PadA7)"),
        ("VBUS+", "VBUS-"),
    ],
)
def test_unrelated_nets_are_not_pairs(first, second):
    assert DifferentialPairSkewCheck().check(_board((first, 30), (second, 10))) == []


def test_ambiguous_automatic_pad_names_are_not_paired_arbitrarily():
    pcb = _board(("Net-(J1-D+-PadA6)", 30), ("Net-(J1-D+-PadB6)", 40), ("Net-(J1-D--PadA7)", 20))
    assert DifferentialPairSkewCheck().check(pcb) == []


def test_superspeed_lanes_of_one_port_are_checked_separately():
    pcb = _board(("USB_SSTXP", 30), ("USB_SSTXN", 20), ("USB_SSRXP", 30), ("USB_SSRXN", 20))
    findings = DifferentialPairSkewCheck().check(pcb)
    assert sorted((m.components, m.severity) for m in findings) == [
        (["USB_SSRXP", "USB_SSRXN"], "error"),
        (["USB_SSTXP", "USB_SSTXN"], "error"),
    ]


@pytest.mark.parametrize("prefix", ["", "CONN_", "HS"])
@pytest.mark.parametrize(("skew", "severity"), [(2.0, "info"), (2.1, "error")])
def test_usb_data_limit(prefix, skew, severity):
    pcb = _board((prefix + "D+", 20 + skew), (prefix + "D-", 20))
    [finding] = DifferentialPairSkewCheck().check(pcb)
    assert finding.severity == severity


def test_shared_base_names_keep_distinct_pairs_and_prefer_the_router_partner():
    pcb = _board(("USB_D+", 30), ("USB_D-", 20), ("USB_DP", 30), ("USB_DN", 20), ("USB_DM", 10))
    assert sorted(m.components for m in DifferentialPairSkewCheck().check(pcb)) == [
        ["USB_D+", "USB_D-"],
        ["USB_DP", "USB_DN"],
    ]


def test_skew_includes_arcs_but_skips_unrouted_nets():
    pcb = _board(("USB_D+", 50), ("USB_D-", 34.292), ("USB2_D+", 30))
    pcb.add_net("USB2_D-")
    # A quarter circle of radius 10 mm completes the 50 mm negative trace.
    pcb.add_arc((44.292, 12), (51.363068, 14.928932), (54.292, 22), net="USB_D-")
    assert DifferentialPairSkewCheck().check(pcb) == []


def test_board_06_reports_all_four_usb_errors(capsys):
    board = Path(__file__).resolve().parents[1] / (
        "boards/06-diffpair-test/regression-fixture/diffpair_test_routed.kicad_pcb"
    )
    assert (
        mistakes_cmd.main([str(board), "--category", "differential_pair", "--format", "json"]) == 1
    )
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["errors"] == 4
    assert {
        tuple(m["components"]): m["measurements"]["skew_mm"]
        for m in report["mistakes"]
        if m["severity"] == "error"
    } == {
        ("USB2_D+", "USB2_D-"): 3.1,
        ("USB3_RX1+", "USB3_RX1-"): 2.9,
        ("USB3_RX2+", "USB3_RX2-"): 2.2,
        ("USB3_TX2+", "USB3_TX2-"): 2.8,
    }
