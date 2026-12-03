"""Factory identity for one outstanding JLC pre-order supplement (issue #9094)."""

import hashlib
import re
from dataclasses import dataclass

# The operator copies both identifiers from the factory's pre-order detail page.
# Unverified against a live account. An unfamiliar reference needs manual review.
_REFERENCE = re.compile(r"[A-Z0-9][A-Z0-9-]{0,39}/[A-Z0-9][A-Z0-9-]{0,39}")


def validate_reference(reference: str) -> None:
    if not _REFERENCE.fullmatch(reference):
        raise ValueError(
            "--supplement-line requires PREORDER/LINE using uppercase letters, digits or '-'"
        )


@dataclass(frozen=True)
class SupplementLine:
    reference: str
    catalog_ids: frozenset[str]

    def __post_init__(self) -> None:
        validate_reference(self.reference)

    @property
    def payment_key(self) -> str:
        # A changed total, a different bundle or a new output directory must not
        # make an uncertain charge on this factory line eligible for another click.
        return hashlib.sha256(
            b"jlc-preorder-supplement\0" + self.reference.encode("ascii")
        ).hexdigest()
