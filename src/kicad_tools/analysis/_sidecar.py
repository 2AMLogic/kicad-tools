"""Input guards shared by the ``analysis`` sidecar checkers.

A sidecar is a caller-reviewed JSON file. ``json`` and pydantic both keep the
last value of a repeated object key, so a reader of the file and the checker can
disagree about what was declared. The hook here makes that an error.
"""

from __future__ import annotations

import json
import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DuplicateKeyError(ValueError):
    """A JSON object repeated a key, so its meaning is ambiguous."""


def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` that raises :class:`DuplicateKeyError` on a repeated key."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def reject_duplicate_keys(raw: bytes) -> None:
    """Raise :class:`DuplicateKeyError` if any object in ``raw`` repeats a key.

    For callers that validate with ``model_validate_json``. Malformed JSON is not
    reported here; the caller's own validation rejects it with its own message.
    """
    try:
        json.loads(raw, object_pairs_hook=no_duplicates)
    except DuplicateKeyError:
        raise
    except (ValueError, RecursionError):
        return


# The models below carry comments rather than docstrings because pydantic copies
# a docstring into the JSON schema the guides tell users to read.
class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def supported_numeric_range(cls, value: Any) -> Any:
        # Bound every nonzero numeric input, including curve coordinates, before
        # any comparison or arithmetic. This is deliberately far wider than
        # physical electronics values while keeping powers/products away from
        # float under/overflow false passes.
        def check(item: Any) -> None:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                magnitude = abs(item)
                if magnitude > 1e20 or (0 < magnitude < 1e-20) or not math.isfinite(item):
                    raise ValueError("nonzero numeric inputs must have magnitude in [1e-20, 1e20]")
            elif isinstance(item, dict):
                for child in item.values():
                    check(child)
            elif isinstance(item, (list, tuple)):
                for child in item:
                    check(child)

        check(value)
        return value


class Evidence(Record):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Provenance(Record):
    source: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    reviewed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
