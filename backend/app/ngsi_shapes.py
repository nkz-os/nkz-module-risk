"""Shapes of attribute values as the context broker accepts and returns them."""
from typing import Any


def without_empty_lists(value: Any) -> Any:
    """``value`` with every empty list left out of its objects (absent = none).

    The broker refuses an empty array anywhere in an attribute value. The input
    is not modified.
    """
    if isinstance(value, dict):
        return {k: without_empty_lists(v) for k, v in value.items() if v != []}
    if isinstance(value, list):
        return [without_empty_lists(v) for v in value]
    return value


def as_list(value: Any) -> list:
    """A list value as a list: the broker answers a one-element array as the bare element."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
