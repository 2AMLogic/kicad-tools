"""Argument conversion shared by CLI options backed by the manufacturer registry."""


def normalize_manufacturer_name(value: str) -> str:
    """Strip whitespace and lowercase the supplied ID or alias before checking choices."""
    return value.strip().lower()
