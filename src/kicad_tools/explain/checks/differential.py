"""Differential pair routing checks.

Differential pairs (USB, Ethernet, LVDS, etc.) require:
- Matched trace lengths to maintain signal timing
- Consistent spacing for impedance control
- Proper termination
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

from ...router.diffpair import DifferentialPairType, detect_differential_pairs
from ..mistakes import Mistake, MistakeCategory, is_supply_net

if TYPE_CHECKING:
    from ...schema.pcb import PCB


# Maximum length mismatch for USB pairs (mm)
MAX_USB_SKEW_MM = 2.0

# Maximum length mismatch for general differential pairs (mm)
MAX_GENERAL_SKEW_MM = 5.0

# Match the last signal and polarity in the sheet-local name (DP_TXP, USB_DP1,
# USB_D+_CONN, USB_DPLUS). D+, DPLUS, TX, RX and LVDS may follow any prefix
# (USB_SSTXP). DP may too at the end of a name (HSDP); before a suffix it needs
# a separator or a USB prefix, so that ADP_EN and ADM_EN aren't a pair. After
# the polarity, allow a port number or letter, then a separator and any suffix.
_LEGACY_POSITIVE = re.compile(
    r"(?:.*(?=D\+|DPLUS|[TR]X|LVDS|DP\d*\)?$)|(?:.*[^A-Z0-9])?(?:USB[A-Z0-9]*|U|HS|FS|OTG)?)"
    r"(D|[TR]X|LVDS)(\+|PLUS|POS|P)"
    r"(?:(?<=\+)[^/]*|\d*[A-Z]?(?:[^A-Z0-9/][^/]*)?)",
    re.IGNORECASE,
)
_NEGATIVE = {"+": "-", "PLUS": "MINUS", "POS": "NEG", "P": "N"}


def _find_differential_pairs(pcb: PCB) -> list[tuple[str, str, bool]]:
    """Return positive name, negative name and USB flag for each complete pair."""
    names = {number: net.name for number, net in pcb.nets.items()}
    pairs = []
    paired: set[str] = set()
    for pair in detect_differential_pairs(names):
        pos, neg = pair.positive.net_name, pair.negative.net_name
        paired.update((pos, neg))
        # VBUS+ and VBUS- are supply terminals.
        if pair.positive.notation == "plus_minus" and is_supply_net(pair.name):
            continue
        is_usb = pair.pair_type in (DifferentialPairType.USB2, DifferentialPairType.USB3)
        # D+ and D- are USB data pins under any prefix (CONN_D+, HSD+).
        pairs.append((pos, neg, is_usb or pos.upper().endswith("D+")))

    # Keep legacy spellings only for nets the router didn't pair. In KiCad's
    # automatic names, pad IDs and alternate pin functions differ between
    # polarities: Net-(J1-D+-PadA6), Net-(U1-GPIO20{slash}USB_D+).
    remaining: dict[str, list[str]] = defaultdict(list)
    for name in names.values():
        if name not in paired:
            key = name
            if name.startswith("Net-("):
                key = re.sub(r"-Pad\w+\)$", ")", key)
                key = re.sub(r"-[^-]*\{slash\}", "-", key)
            remaining[key].append(name)

    for key, positives in remaining.items():
        match = _LEGACY_POSITIVE.fullmatch(key)
        if not match:
            continue
        # Change only the polarity, keeping the port, sheet and suffix intact.
        signal, positive = match.groups()
        negative = _NEGATIVE[positive.upper()]
        if signal.upper() == "D" and negative == "N":
            negative = "M"  # Not N: DP0/DN0 are usually MIPI lanes, not USB.
        if positive.islower():
            negative = negative.lower()
        elif not positive.isupper():
            negative = negative.title()
        partner = key[: match.start(2)] + negative + key[match.end(2) :]
        negatives = remaining.get(partner, [])
        if len(positives) == len(negatives) == 1:
            is_usb = signal.upper() == "D" or "USB" in key.upper()
            pairs.append((positives[0], negatives[0], is_usb))

    return pairs


class DifferentialPairSkewCheck:
    """Check differential pair length matching.

    Flag skew above 2 mm for USB pairs or 5 mm for other pairs.
    """

    category = MistakeCategory.DIFFERENTIAL_PAIR

    def check(self, pcb: PCB) -> list[Mistake]:
        """Check differential pair length matching.

        Args:
            pcb: The PCB to analyze

        Returns:
            List of Mistake objects for mismatched differential pairs
        """
        pairs = _find_differential_pairs(pcb)
        if not pairs:
            return []

        from ...analysis.trace_length import TraceLengthAnalyzer

        mistakes: list[Mistake] = []
        analyzer = TraceLengthAnalyzer()
        for pos_net, neg_net, is_usb in pairs:
            report = analyzer.analyze_diff_pair(pcb, pos_net, neg_net)
            pos_length = report.report_p.total_length_mm
            neg_length = report.report_n.total_length_mm
            if not pos_length or not neg_length:
                continue
            skew = report.skew_mm

            # Determine max allowed skew based on interface type
            max_skew = MAX_USB_SKEW_MM if is_usb else MAX_GENERAL_SKEW_MM
            interface = "USB" if is_usb else "differential"

            if skew > max_skew:
                longer = pos_net if pos_length > neg_length else neg_net
                shorter = neg_net if pos_length > neg_length else pos_net

                mistakes.append(
                    Mistake(
                        category=MistakeCategory.DIFFERENTIAL_PAIR,
                        severity="error" if is_usb else "warning",
                        title="Differential pair length mismatch",
                        components=[pos_net, neg_net],
                        location=None,
                        explanation=(
                            f"{pos_net} is {pos_length:.1f}mm, {neg_net} is {neg_length:.1f}mm "
                            f"({skew:.1f}mm difference). The {interface} pair limit is "
                            f"{max_skew}mm. "
                            f"Mismatched lengths cause timing skew that degrades signal quality."
                        ),
                        fix_suggestion=(
                            f"Add serpentine to {shorter} to match {longer} length, "
                            f"or shorten the {longer} routing path. Aim for "
                            f"{max(pos_length, neg_length):.1f}mm for both traces."
                        ),
                        learn_more_url="docs/mistakes/differential-pair-matching.md",
                        measurements={
                            "positive_length_mm": round(pos_length, 1),
                            "negative_length_mm": round(neg_length, 1),
                            "skew_mm": round(skew, 1),
                        },
                    )
                )
            elif skew > max_skew * 0.5:
                # Warning for marginal cases
                mistakes.append(
                    Mistake(
                        category=MistakeCategory.DIFFERENTIAL_PAIR,
                        severity="info",
                        title="Differential pair length matching could be improved",
                        components=[pos_net, neg_net],
                        location=None,
                        explanation=(
                            f"{pos_net}/{neg_net} have {skew:.1f}mm length difference. "
                            f"While within spec ({max_skew}mm max), better matching "
                            f"improves signal integrity margin."
                        ),
                        fix_suggestion=(
                            f"Consider adding serpentine to improve length matching. "
                            f"Current: {pos_length:.1f}mm / {neg_length:.1f}mm."
                        ),
                        learn_more_url="docs/mistakes/differential-pair-matching.md",
                        measurements={
                            "positive_length_mm": round(pos_length, 1),
                            "negative_length_mm": round(neg_length, 1),
                            "skew_mm": round(skew, 1),
                        },
                    )
                )

        return mistakes
