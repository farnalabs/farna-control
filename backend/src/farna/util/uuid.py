"""Lenient UUID coercion helpers shared across request and persistence boundaries.

The schema migrations promote several historically ``String`` FK columns to
native ``Uuid`` (see migration 0166_promote_uuid_fk_columns), but the API request models still
accept ``str`` for those fields. Casting a free-form ``str`` with ``uuid.UUID(...)``
raises ``ValueError`` on malformed input and produces an unhandled 500 at the
boundary. ``coerce_uuid`` returns ``None`` for anything that is not a valid UUID,
so callers can downgrade a bad value to "unset" instead of crashing.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any


def coerce_uuid(value: Any) -> uuid.UUID | None:
    """Return ``value`` as a ``uuid.UUID`` or ``None`` when it is not a valid UUID.

    Accepts ``None``, already-``UUID`` instances, and ``str``/``bytes``/``int``
    forms that ``uuid.UUID`` understands. Any ``TypeError``/``ValueError`` (e.g. a
    malformed UUID string from an API boundary) yields ``None`` rather than
    raising, so callers can treat the value as unset and avoid 500s. ``bool``
    values yield ``None`` (``bool`` subclasses ``int`` but is never a valid UUID).
    """
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, int):
            return uuid.UUID(int=value)
        return uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return None


def uuid_or_none(value: Any) -> uuid.UUID | None:
    """Return a UUID for *value* or ``None`` for unset/invalid input."""
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def canonical_uuid_text(value: Any) -> str | None:
    """Return the canonical UUID text for *value*; preserve unknown text.

    Template/import JSON can spell a UUID uppercase, braced or padded.
    Reference guards look rows up by canonical ``str(uuid.UUID)`` so a
    non-canonical spelling must normalise to the same key or the guard misses a
    live reference. Non-UUID text is preserved (stripped) so malformed
    references are still reported rather than silently dropped.
    """
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return str(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return str(uuid.UUID(text))
    except (AttributeError, TypeError, ValueError):
        return text


def try_parse_uuid(raw: object) -> uuid.UUID | None:
    """Parse a UUID from an arbitrary value, returning None on failure."""
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        return None


def try_parse_uuids(raw_values: Collection[object]) -> tuple[set[uuid.UUID], list[object]]:
    """Parse UUIDs from a collection, returning (valid_uuids, invalid_values)."""
    valid: set[uuid.UUID] = set()
    invalid: list[object] = []
    for v in raw_values:
        parsed = try_parse_uuid(v)
        if parsed is None:
            invalid.append(v)
        else:
            valid.add(parsed)
    return valid, invalid
