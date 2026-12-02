"""Board 03's routed files as committed before the #8900 reissue.

Several tool tests used the committed Board 03 copper as their material: the
redundant-copper pass (#10667), the acute-branch reroute (#10732), the first
plane-split plan (#11100), the shield-slot via nudge and the tier-1 USB
corridor graft (#7084).  The #8900 reissue applied those repairs to the
board, so the committed copper no longer has the defects they measure.  This
archive keeps the pre-reissue bytes (``origin/main`` at 802f11d10) so those
tests keep the material they were written against.

Tests about the board as shipped read ``boards/03-usb-joystick/output``.
"""

from __future__ import annotations

import hashlib
import tarfile
from pathlib import Path

ARCHIVE = Path(__file__).parent / "board03_pre8900_reissue.tar.xz"
ROUTED_NAME = "usb_joystick_routed.kicad_pcb"

#: SHA-256 of every member, as committed at 802f11d10.
MEMBERS = {
    "net_class_map.json": "253ca3e0aec449a4e1e00d61d572619c19f0c1b0f695f0c09a8d5b6f75bbd134",
    "usb_joystick_routed.kicad_dru": (
        "a0fff7260014fd241ca7e42b5a789964bda7b8dd13691c6ac4409c8605e40ee5"
    ),
    ROUTED_NAME: "4d3ad6dad097f7722c0587649156ad504bd158510d712461ccd8c6a35b8cde7d",
    "usb_joystick_routed.kicad_pro": (
        "e1b779bc9454f7e182c9f507a78162bc3e5b96e7cb9fc9231fb9bbabc046db00"
    ),
}


def extract(dest: Path, members: tuple[str, ...] = tuple(MEMBERS)) -> Path:
    """Write the named members into *dest* and return the routed board's path."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(ARCHIVE) as archive:
        for name in members:
            handle = archive.extractfile(name)
            assert handle is not None, name
            data = handle.read()
            assert hashlib.sha256(data).hexdigest() == MEMBERS[name], name
            (dest / name).write_bytes(data)
    return dest / ROUTED_NAME
