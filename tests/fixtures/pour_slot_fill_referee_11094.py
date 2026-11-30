"""Two reductions of Board 03's fixed-pad VCC pour slot for the fill-aware referee (Issue #11094).

Both start from the ``U1.2`` reduction of Issue #11025 (``pour_slot_reroute_11025.BOARD``): the
pad-ended 0.50 mm VCC run ``M`` beside the 0.25 mm ``USB_MCU_D-`` run at a 0.625 mm edge gap over
a 0.800 mm fill threshold.  Cutting ``M`` and routing ``U1.2`` to the VCC body clears the
parallel-track census on both boards, and the approach kicad-cli referees clean; what differs is
whether the refilled GND comes back into the gap ``M`` left (board-relative mm, F.Cu only):

* :func:`walled` -- the VCC body one pad pitch closer (``x = 10.8``), so the approach runs along
  ``y = 9.0`` between the pad row and ``H`` and walls the old gap off from the pour on every
  side.  The gap stays empty while the F.Cu pour area is unchanged to the last digit (the
  approach costs exactly what ``M`` freed), so only the gap check can refuse the reroute.
* :func:`open_to_pour` -- no ``H``: ``M`` runs on up to VCC pad ``U1.45``, which reaches the
  body the long way round the right (``y = 5``, ``x = 14``, back to ``C1.1``), so the nearest
  same-net copper to ``U1.2`` is the run below the pad row and the approach leaves the gap open
  to the pour from above.  The gap fills and the pour grows.

Native DRC on both (kicad-cli 10.0.8) reports no clearance or connectivity finding: the VCC net
is one island before the edit and the baseline is clean apart from the ``lib_footprint_issues``
a hand-written footprint always carries.
"""

from __future__ import annotations

from tests.fixtures.pour_slot_reroute_11025 import BOARD

_H = '\n\t(segment (start 10 8.7) (end 11.8 8.7) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000013") (net 1))'
_RISER = '\n\t(segment (start 11.8 8.7) (end 11.8 9.3) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000014") (net 1))'
_C1_GND = '(pad "2" smd rect (at 13 12.9) (size 0.6 0.8) (layers "F.Cu" "F.Mask") (net 3 "GND")'


def _swap(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new)


def walled(text: str = BOARD) -> str:
    """The VCC body one pad pitch closer: the approach walls the old gap, which stays empty."""
    for old, new in (
        ('(pad "44" smd rect (at 11.8 10)', '(pad "44" smd rect (at 10.8 10)'),
        (
            "(segment (start 10 8.7) (end 11.8 8.7) (width 0.5)",
            "(segment (start 10 8.7) (end 10.8 8.7) (width 0.5)",
        ),
        (
            "(segment (start 11.8 8.7) (end 11.8 9.3) (width 0.5)",
            "(segment (start 10.8 8.7) (end 10.8 9.3) (width 0.5)",
        ),
        (
            "(segment (start 11.8 10.75) (end 11.8 12.7) (width 0.5)",
            "(segment (start 10.8 10.75) (end 10.8 12.7) (width 0.5)",
        ),
        ('(pad "1" smd rect (at 11.8 12.9)', '(pad "1" smd rect (at 10.8 12.9)'),
        ('(pad "2" smd rect (at 13 12.9)', '(pad "2" smd rect (at 12 12.9)'),
    ):
        text = _swap(text, old, new)
    return text


def open_to_pour(text: str = BOARD) -> str:
    """No ``H``: the approach leaves by the pad row and the pour fills the old gap from above."""
    text = _swap(text, _H, "")
    text = _swap(
        text,
        _RISER,
        '\n\t(segment (start 10 5) (end 14 5) (width 0.5) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000013") (net 1))'
        '\n\t(segment (start 14 5) (end 14 12.9) (width 0.5) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000014") (net 1))'
        '\n\t(segment (start 14 12.9) (end 12.1 12.9) (width 0.5) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000017") (net 1))',
    )
    text = _swap(
        text,
        "(segment (start 10 8.7) (end 10 10) (width 0.5)",
        "(segment (start 10 5) (end 10 10) (width 0.5)",
    )
    text = _swap(
        text,
        '(pad "44" smd rect (at 11.8 10)',
        '\n\t\t(pad "45" smd rect (at 10 5) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 1 "VCC")'
        ' (uuid "00000000-0000-0000-0000-0000000000b5"))'
        '\n\t\t(pad "44" smd rect (at 11.8 10)',
    )
    return _swap(
        text,
        _C1_GND,
        '(pad "2" smd rect (at 10.6 12.9) (size 0.6 0.8) (layers "F.Cu" "F.Mask") (net 3 "GND")',
    )
