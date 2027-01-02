"""Four-layer via pair for checked moves and clearance scans (Issue #12203)."""

BURIED = 'via buried (layers "In1.Cu" "In2.Cu")'
BLIND = 'via blind (layers "F.Cu" "In1.Cu")'
THROUGH = 'via (layers "F.Cu" "B.Cu")'
KEEP_ENDS = "(remove_unused_layers yes) (keep_end_layers yes)"
REMOVE = "(remove_unused_layers yes) (keep_end_layers no)"
HV_TRACK = '(segment (start 10 10) (end 6 10) (width 0.2) (layer "In1.Cu") (net 1))'


def plated_pad(
    x: float, options: str = "", *, size: str = "0.6 0.6", drill: str = "0.3", layers: str = "*.Cu"
) -> str:
    """An HV through-hole pad at (x, 10)."""
    return (
        f'(footprint "test:TH" (layer "F.Cu") (at {x} 10)'
        ' (property "Reference" "TP1" (at 0 -2 0) (layer "F.Fab"))'
        f' (pad "1" thru_hole oval (at 0 0) (size {size}) (drill {drill})'
        f' (layers "{layers}") {options} (net 1 "HV")))'
    )


def pad_stack(inner: float, back: float, back_extra: str = "") -> str:
    """Padstack of round lands for :func:`plated_pad`."""
    return (
        f'(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size {inner} {inner}))'
        f' (layer "B.Cu" (shape circle) (size {back} {back}) {back_extra}))'
    )


#: The pad meets the HV via's kept 1.2 mm land on B.Cu only (PR #12272 review).
WIDE_BACK_PAD = plated_pad(8.95, pad_stack(0.6, 1.2))
#: The bare pad barrel misses that land, so nothing holds the inner rings.
REMOVED_PAD = plated_pad(9.2, REMOVE)


def via_pair_board(
    x: float,
    second: str = BURIED,
    *,
    outer: float = 1.2,
    inner: float | None = None,
    hv_options: str = "",
    extra: str = "",
) -> str:
    """An HV through via at (10, 10) and a 1.2 mm SIG via at (x, 10)."""
    stack = ""
    if inner is not None:
        stack = (
            f'(padstack (mode front_inner_back) (layer "Inner" (size {inner}))'
            f' (layer "B.Cu" (size {outer})))'
        )
    return f"""(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal)
    (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "HV") (net 2 "SIG")
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))
  (via (at 10 10) (size {outer}) (drill 0.3) (layers "F.Cu" "B.Cu")
    {hv_options} {stack} (free yes) (net 1) (uuid "v1"))
  ({second} (at {x} 10) (size 1.2) (drill 0.3) (free yes) (net 2) (uuid "v2"))
  {extra})
"""
