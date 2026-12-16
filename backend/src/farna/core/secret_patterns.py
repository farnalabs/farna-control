"""Canonical secret-format VALUE redaction patterns (single source of truth).

The canonical patterns and the tree scrubber live in the dependency-free leaf
:mod:`farna.credential_redaction` so both ``farna.core`` and the DB/capture
layers can share them without breaching import layering. This module re-exports
the historical names imported by core and API callers, and owns the
corrupted-mask detection and trigger-config key vocabulary.
"""

from __future__ import annotations

import re

from farna.credential_redaction import (
    _SENSITIVE_KEY_PATTERNS,
    AWS_ACCESS_KEY_PATTERN,
    CONNECTION_STRING_PATTERN,
    GITHUB_PAT_PATTERN,
    PRIVATE_KEY_PATTERN,
    REDACTED_VALUE,
    SECRET_VALUE_PATTERNS,
    SECRET_VALUE_REDACT_CHAR_CAP,
    SENSITIVE_CREDENTIAL_FIELD_NAMES,
    SENSITIVE_VALUE_MASK,
    WHOLESALE_REDACT_FIELDS,
    _close_marker_end,
    is_sensitive_env_key,
    is_sensitive_field_name,
    is_sensitive_key,
    mask_secret_values_in_text,
    scrub_credentials,
)

#: The single codepoint the credential mask is built from.
MASK_BULLET = "\u2022"
#: What a lossy decode substitutes for a bullet (Unicode replacement character).
MASK_REPLACEMENT_CHAR = "\ufffd"
#: Recognised mojibake renderings of U+2022's UTF-8 bytes (``E2 80 A2``).
MASK_MOJIBAKE_SEQUENCES: tuple[str, ...] = ("\u00e2\u20ac\u00a2", "\u00e2\u0080\u00a2")
#: Smallest recognisable truncated mask run.
CORRUPTED_MASK_RUN_FLOOR = 3
#: Most non-glyph characters a corrupted whole-value mask may carry.
CORRUPTED_MASK_MAX_STRAY_CHARS = 2
_MASK_GLYPH_RUN = re.compile(rf"[{re.escape(MASK_BULLET)}{re.escape(MASK_REPLACEMENT_CHAR)}]{{{CORRUPTED_MASK_RUN_FLOOR},}}")


def _normalise_bullet_mojibake(value: str) -> str:
    """Replace each recognised U+2022 mojibake sequence with the bullet glyph."""
    for sequence in MASK_MOJIBAKE_SEQUENCES:
        value = value.replace(sequence, MASK_BULLET)
    return value


def is_corrupted_mask_echo(value: object) -> bool:
    """True when *value* IS a corrupted credential mask, NOT a genuine new value."""
    if not isinstance(value, str):
        return False
    if not value or SENSITIVE_VALUE_MASK in value:
        return False
    normalised = _normalise_bullet_mojibake(value)
    if _MASK_GLYPH_RUN.search(normalised) is None:
        return False
    core = normalised.strip()
    glyph_count = sum(1 for character in core if character in (MASK_BULLET, MASK_REPLACEMENT_CHAR))
    return len(core) - glyph_count <= CORRUPTED_MASK_MAX_STRAY_CHARS


TRIGGER_CONFIG_SECRET_KEYS: frozenset[str] = frozenset({"hmac_secret", "signing_secret"})

__all__ = [
    "AWS_ACCESS_KEY_PATTERN",
    "CONNECTION_STRING_PATTERN",
    "CORRUPTED_MASK_RUN_FLOOR",
    "GITHUB_PAT_PATTERN",
    "MASK_BULLET",
    "MASK_MOJIBAKE_SEQUENCES",
    "MASK_REPLACEMENT_CHAR",
    "PRIVATE_KEY_PATTERN",
    "REDACTED_VALUE",
    "SECRET_VALUE_PATTERNS",
    "SECRET_VALUE_REDACT_CHAR_CAP",
    "SENSITIVE_CREDENTIAL_FIELD_NAMES",
    "SENSITIVE_VALUE_MASK",
    "TRIGGER_CONFIG_SECRET_KEYS",
    "WHOLESALE_REDACT_FIELDS",
    "_SENSITIVE_KEY_PATTERNS",
    "_close_marker_end",
    "is_corrupted_mask_echo",
    "is_sensitive_env_key",
    "is_sensitive_field_name",
    "is_sensitive_key",
    "mask_secret_values_in_text",
    "scrub_credentials",
]
