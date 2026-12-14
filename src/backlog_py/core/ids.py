from __future__ import annotations

import re
from collections.abc import Sequence


_NUMERIC_ID_RE = re.compile(r"(?P<prefix>.*-)(?P<nums>\d+(?:\.\d+)*)")


def numeric_id_key(identifier: str) -> tuple[str, tuple[int, ...]] | None:
    """Return a zero-padding-insensitive comparison key for a prefixed numeric id.

    ``TASK-007`` and ``task-7`` both map to ``("task-", (7,))``; ``task-1.02`` maps
    to ``("task-", (1, 2))``. Returns ``None`` when the id has no ``prefix-number``
    shape, so callers fall back to plain string comparison.
    """
    match = _NUMERIC_ID_RE.fullmatch(identifier.strip())
    if match is None:
        return None
    prefix = match.group("prefix").casefold()
    nums = tuple(int(part) for part in match.group("nums").split("."))
    return (prefix, nums)


def reference_key(identifier: str) -> str:
    """Canonical key for graph and membership lookups on a task id.

    ``TASK-7``, ``task-007`` and ``TASK-007`` all collapse to one key, matching
    what ``get_task`` and the id-reservation check already consider one task.
    Ids without a ``prefix-number`` shape fall back to a casefolded string.
    """
    numeric = numeric_id_key(identifier)
    if numeric is None:
        return identifier.strip().casefold()
    prefix, numbers = numeric
    return prefix + ".".join(str(number) for number in numbers)


def parse_dependency_ids(value: object) -> list[str]:
    """Read dependencies written as YAML lists, scalars or comma-separated values."""
    if value is None:
        return []
    items = value if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)) else [value]
    return [part.strip() for item in items for part in str(item).split(",") if part.strip()]


def ids_equivalent(left: str, right: str) -> bool:
    """True when two ids refer to the same entity, ignoring zero-padding and case."""
    if left.strip().casefold() == right.strip().casefold():
        return True
    left_key = numeric_id_key(left)
    return left_key is not None and left_key == numeric_id_key(right)


def format_numbered_id(prefix: str, number: int, zero_padded_ids: int | None) -> str:
    body = _format_number(number, zero_padded_ids)
    return f"{prefix}{body}"


def format_child_task_id(parent_task_id: str, number: int, zero_padded_ids: int | None) -> str:
    child_width = 2 if zero_padded_ids and zero_padded_ids > 0 else None
    return f"{parent_task_id}.{_format_number(number, child_width)}"


def _format_number(number: int, width: int | None) -> str:
    if width is not None and width > 0:
        return str(number).zfill(width)
    return str(number)
