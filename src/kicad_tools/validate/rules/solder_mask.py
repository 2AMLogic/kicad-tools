"""Solder mask and pad dimension DRC rules.

This module implements validation rules for:
- Solder mask expansion/clearance (per-pad and board-level)
- Minimum pad size for manufacturability
- PTH pad annular ring (pad copper ring around drill hole)
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from kicad_tools.core.geometry import rotate_pad_offset

from ..violations import DRCResults, DRCViolation
from .annular_ring import pad_ring, pad_ring_details
from .base import DRC_TOLERANCE, DRCRule

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB

# Layers a pad can name that are known to carry no copper (Issue #11984).  An
# allowlist rather than ``not name.endswith(".Cu")`` (as in
# ``clearance._pad_has_no_copper``), so an unrecognised name keeps the pad
# subject to the copper size floor.
_NON_COPPER_PAD_LAYER = re.compile(
    r"(?:F|B|\*|F&B)\.(?:Paste|Mask|SilkS|Adhes|Fab|CrtYd)"
    r"|(?:Dwgs|Cmts|Eco1|Eco2)\.User|User\.\d+|Edge\.Cuts|Margin"
)


class SolderMaskPadRules(DRCRule):
    """Check solder mask and pad dimension rules.

    Validates:
    - Solder mask expansion meets manufacturer minimum clearance
    - SMD pad dimensions meet minimum pad size
    - Narrowest PTH pad annular ring around a round drill or slot
    """

    rule_id = "solder_mask_pad"
    name = "Solder Mask & Pad Rules"
    description = "Check solder mask clearance, minimum pad size, and PTH pad annular ring"

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules,
    ) -> DRCResults:
        """Check all solder mask and pad rules.

        Args:
            pcb: The PCB to check
            design_rules: Design rules from the manufacturer profile

        Returns:
            DRCResults containing violations found
        """
        results = DRCResults()

        self._check_solder_mask_clearance(pcb, design_rules, results)
        self._check_min_pad_size(pcb, design_rules, results)
        self._check_pth_annular_ring(pcb, design_rules, results)

        # 3 rule categories checked
        results.rules_checked = 3

        return results

    def _check_solder_mask_clearance(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check that solder mask expansion meets manufacturer minimum.

        The solder mask clearance (expansion) is the gap between the pad
        copper and the edge of the solder mask opening. If this is too
        small, the mask may not register properly and could cover part
        of the pad.

        Uses per-pad solder_mask_margin when available, otherwise falls
        back to the board-level pad_to_mask_clearance from PCB setup.
        """
        min_clearance = design_rules.min_solder_mask_clearance_mm

        # Board-level default mask clearance from PCB setup
        board_mask_clearance = getattr(getattr(pcb, "setup", None), "pad_to_mask_clearance", 0.0)

        for fp in pcb.footprints:
            for pad in fp.pads:
                # Only check pads that have mask layers
                has_mask = any(layer.endswith(".Mask") for layer in pad.layers)
                if not has_mask:
                    continue

                # Determine effective mask clearance for this pad
                if pad.solder_mask_margin is not None:
                    effective_clearance = pad.solder_mask_margin
                else:
                    effective_clearance = board_mask_clearance

                # A clearance of 0 means the mask opening exactly matches
                # the pad -- this is common and acceptable if the manufacturer
                # allows it.  Only flag when the effective clearance is
                # explicitly set to a value below the manufacturer minimum
                # AND is non-zero (a zero value is KiCad's default meaning
                # "use global/manufacturer default" and should not be flagged).
                if effective_clearance != 0.0 and effective_clearance < min_clearance:
                    # Pad position is stored footprint-local and must be
                    # rotated by the footprint orientation before translating
                    # to board coordinates (KiCad's negated-angle convention;
                    # see core.geometry.rotate_pad_offset, issue #3739). A
                    # naive add misreports the violation location on
                    # rotated/flipped footprints (issue #4081).
                    rotated_x, rotated_y = rotate_pad_offset(
                        pad.position[0], pad.position[1], fp.rotation
                    )
                    abs_x = fp.position[0] + rotated_x
                    abs_y = fp.position[1] + rotated_y

                    results.add(
                        DRCViolation(
                            rule_id="solder_mask_clearance",
                            severity="warning",
                            message=(
                                f"Solder mask clearance {effective_clearance:.3f}mm "
                                f"< minimum {min_clearance:.3f}mm"
                            ),
                            location=(abs_x, abs_y),
                            layer=None,
                            actual_value=effective_clearance,
                            required_value=min_clearance,
                            items=(f"{fp.reference}-{pad.number}",),
                        )
                    )

    def _check_min_pad_size(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check that pad dimensions meet manufacturer minimum.

        Both width and height of the pad must meet the minimum pad size.
        This applies to SMD pads primarily, as PTH pads are typically
        larger.

        Apertures declared only on known non-copper layers (stencil windows,
        mask openings) are not copper lands and are skipped.  A pad with a
        missing or unrecognised layer is still measured.
        """
        min_size = design_rules.min_pad_size_mm

        for fp in pcb.footprints:
            for pad in fp.pads:
                # Skip non-plated through-holes (mounting holes)
                if pad.type == "np_thru_hole":
                    continue

                if pad.layers and all(map(_NON_COPPER_PAD_LAYER.fullmatch, pad.layers)):
                    continue

                pad_w, pad_h = pad.size
                min_dim = min(pad_w, pad_h)

                if min_dim > 0 and min_dim < min_size:
                    # Rotate footprint-local pad offset into board frame
                    # before translating (KiCad negated-angle convention;
                    # see core.geometry.rotate_pad_offset, issue #3739;
                    # display-only fix, issue #4081).
                    rotated_x, rotated_y = rotate_pad_offset(
                        pad.position[0], pad.position[1], fp.rotation
                    )
                    abs_x = fp.position[0] + rotated_x
                    abs_y = fp.position[1] + rotated_y

                    results.add(
                        DRCViolation(
                            rule_id="min_pad_size",
                            severity="error",
                            message=(
                                f"Pad size {pad_w:.3f}x{pad_h:.3f}mm: "
                                f"smallest dimension {min_dim:.3f}mm "
                                f"< minimum {min_size:.3f}mm"
                            ),
                            location=(abs_x, abs_y),
                            layer=fp.layer,
                            actual_value=min_dim,
                            required_value=min_size,
                            items=(f"{fp.reference}-{pad.number}",),
                        )
                    )

    def _check_pth_annular_ring(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check PTH pad annular ring.

        Measure both axes of a drill and any chamfered corner, on the true
        copper when the drill is offset (Issues #11902, #11903).  For
        unsupported shapes (including custom and trapezoid pads), padstacks
        and unreadable offsets, keep the bounding estimate for round drills
        and skip slots.

        A manufacturer may specify a separate PTH floor; otherwise use
        the profile's existing shared annular-ring constraint.
        """
        min_annular = getattr(design_rules, "min_pth_annular_ring_mm", None)
        if min_annular is None:
            min_annular = design_rules.min_annular_ring_mm

        for fp in pcb.footprints:
            for pad in fp.pads:
                if pad.type != "thru_hole":
                    continue
                annular_ring, _, at_chamfer = pad_ring(pad)
                if annular_ring is None:
                    if pad.drill_size is not None or pad.drill <= 0:
                        continue
                    annular_ring = (min(pad.size) - pad.drill) / 2

                # As in annular_ring, a NaN measurement must not pass.
                if not annular_ring + DRC_TOLERANCE >= min_annular:
                    # Rotate footprint-local pad offset into board frame
                    # before translating (KiCad negated-angle convention;
                    # see core.geometry.rotate_pad_offset, issue #3739;
                    # display-only fix, issue #4081).
                    rotated_x, rotated_y = rotate_pad_offset(
                        pad.position[0], pad.position[1], fp.rotation
                    )
                    abs_x = fp.position[0] + rotated_x
                    abs_y = fp.position[1] + rotated_y
                    net_name = pad.net_name or f"net:{pad.net_number}"

                    results.add(
                        DRCViolation(
                            rule_id="pth_annular_ring",
                            severity="error",
                            message=(
                                f"PTH annular ring {annular_ring:.3f}mm "
                                f"< minimum {min_annular:.3f}mm "
                                f"{pad_ring_details(pad, at_chamfer)}"
                            ),
                            location=(abs_x, abs_y),
                            layer=None,
                            actual_value=annular_ring,
                            required_value=min_annular,
                            items=(
                                f"{fp.reference}-{pad.number}",
                                net_name,
                            ),
                        )
                    )
