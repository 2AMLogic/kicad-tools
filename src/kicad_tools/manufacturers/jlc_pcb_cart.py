"""Bind the opted-in PCB/PCBA cart to the frozen submission, including its quantity."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .jlc_site_driver import DriverAbort


@dataclass(frozen=True)
class PcbCartBinding:
    plan_sha256: str
    quantity: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", self.plan_sha256):
            raise ValueError("expected the full frozen plan SHA-256")
        if type(self.quantity) is not int or self.quantity < 1:
            raise ValueError("expected a positive frozen board quantity")

    @property
    def upload_name(self) -> str:
        # All ordinary frozen plans call this file gerbers.zip. The factory must
        # echo this particular upload's name for the checkout to identify it.
        return f"kct-{self.plan_sha256}.zip"


@contextmanager
def pcb_gerber_upload(source: Path, binding: PcbCartBinding | None) -> Iterator[Path]:
    """Stage the checkout upload privately. The site driver still verifies its bytes."""
    if binding is None:
        yield source
        return
    with ExitStack() as cleanup:
        try:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="kct-pcb-checkout-")
            )
            upload = Path(directory) / binding.upload_name
            shutil.copyfile(source, upload)
        except OSError:
            raise DriverAbort(
                "prepare-checkout-upload", "could not stage the frozen Gerber"
            ) from None
        yield upload
