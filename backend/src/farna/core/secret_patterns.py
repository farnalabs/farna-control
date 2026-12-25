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
    mask_binding_snapshot_payload,
    mask_config_json,
    mask_config_value,
    mask_private_key_fragments,
    mask_secret_values_in_text,
    scrub_credentials,
)

# ---------------------------------------------------------------------------
# Corrupted credential-mask detection
# ---------------------------------------------------------------------------
# The mask is exactly six U+2022 BULLET codepoints. Mask detection elsewhere
# (``_is_masked_echo`` / ``find_mask_sentinel_values``) is the EXACT canonical
# substring test, so a mask whose codepoints changed in transit no longer
# matches and — under a full-replace write — would be accepted as a genuine
# caller value and overwrite the stored secret with garbage. These constants and
# :func:`is_corrupted_mask_echo` recognise that corrupted class so the write
# path can fail closed instead.

#: The single codepoint the credential mask is built from.
MASK_BULLET = "\u2022"
#: What a lossy decode substitutes for a bullet (Unicode replacement character).
MASK_REPLACEMENT_CHAR = "\ufffd"
#: Recognised mojibake renderings of U+2022's UTF-8 bytes (``E2 80 A2``) read back
#: through a legacy code page: cp1252 -> ``'â€¢'`` (U+00E2 U+20AC U+00A2),
#: latin-1 -> ``'â\\x80¢'`` (U+00E2 U+0080 U+00A2). A genuine credential never
#: contains either sequence, so their presence is unambiguous corruption.
MASK_MOJIBAKE_SEQUENCES: tuple[str, ...] = ("\u00e2\u20ac\u00a2", "\u00e2\u0080\u00a2")
#: A RUN of this many consecutive mask glyphs (U+2022 / U+FFFD) is the smallest
#: recognisable (truncated) mask. The real mask is SIX contiguous bullets, so a
#: corrupted six-glyph mask still carries a long run; ordinary prose (a markdown
#: list ``"• item"``) has runs of one or two.
CORRUPTED_MASK_RUN_FLOOR = 3
#: How many non-glyph characters a corrupted mask may carry and still count as
#: "the mask, not prose". A corrupted mask is the WHOLE value with at most a
#: codepoint or two altered (``"•••••·"`` — five bullets and a MIDDLE DOT); a
#: bullet run embedded in real text sits among many other characters and is far
#: above this bound, so it is preserved (see :func:`is_corrupted_mask_echo`).
CORRUPTED_MASK_MAX_STRAY_CHARS = 2
_MASK_GLYPH_RUN = re.compile(rf"[{re.escape(MASK_BULLET)}{re.escape(MASK_REPLACEMENT_CHAR)}]{{{CORRUPTED_MASK_RUN_FLOOR},}}")


def _normalise_bullet_mojibake(value: str) -> str:
    """Replace each recognised U+2022 mojibake sequence with the bullet glyph."""
    for sequence in MASK_MOJIBAKE_SEQUENCES:
        value = value.replace(sequence, MASK_BULLET)
    return value


def is_corrupted_mask_echo(value: object) -> bool:
    """True when *value* IS a corrupted credential mask, NOT a genuine new value.

    Fail-closed guard. The canonical sentinel is exactly
    :data:`SENSITIVE_VALUE_MASK` (six U+2022 bullets). A mask corrupted in transit
    — truncated, an altered codepoint, a U+FFFD substitution, or the classic
    UTF-8 -> legacy code-page mojibake of U+2022 — no longer contains the exact
    sentinel, so the exact-substring detector treats it as a genuine caller value
    and, under full-replace semantics, would persist garbage over the stored
    secret. This predicate recognises that corrupted class, but ONLY when the
    mask is essentially the WHOLE value:

    - a value that DOES contain the exact canonical sentinel is a legitimate
      masked echo (the masker embeds it inside wider strings such as
      ``"Bearer ••••••"``), so it is NOT corrupted and is left for the resolve
      path;
    - a value whose whole content is a mask-glyph run (U+2022 / U+FFFD, or a
      recognised U+2022 mojibake decode) with at most
      :data:`CORRUPTED_MASK_MAX_STRAY_CHARS` other characters is a corrupted mask
      (a six-glyph mask that lost or altered a codepoint or two);
    - a value where the run is embedded in surrounding text (``"Intro\\n•••\\nOutro"``)
      is a legitimate text value, NOT a whole-value mask, and is left alone — the
      guard must never break a read -> write round-trip of an ordinary field such
      as a ``context_files`` entry;
    - an empty string, a single bullet, or any bullet-free value is a genuine
      (possibly empty) caller value and is NOT flagged.

    Requiring the run to be essentially the whole value is what keeps a bullet
    run inside prose from being mistaken for a corrupted credential mask while
    still catching every truncated / altered / U+FFFD / mojibake WHOLE mask. The
    false-positive cost stays near zero: a real credential is neither a mask run
    nor a value made almost entirely of bullets.
    """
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


# The trigger-config keys whose VALUES are secrets encrypted at rest
# (FAR-1732): the write-path helper
# (``api.routes.triggers._encrypt_trigger_config_secrets``), the Fernet
# rotation service (``core.fernet_rotation._rotate_triggers``) and the
# migration-0305 parity test all pin THIS set. It lives in this module (whose
# only ``farna.*`` import is the dependency-free ``farna.credential_redaction``
# leaf) so the core rotation service can share the exact write-path vocabulary
# without breaching the ``core-does-not-import-api`` contract — a second copy in
# either layer is exactly how a future third secret key would silently escape
# rotation or encryption.
TRIGGER_CONFIG_SECRET_KEYS: frozenset[str] = frozenset({"hmac_secret", "signing_secret"})

__all__ = [
    "AWS_ACCESS_KEY_PATTERN",
    "CONNECTION_STRING_PATTERN",
    "CORRUPTED_MASK_MAX_STRAY_CHARS",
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
    "mask_binding_snapshot_payload",
    "mask_config_json",
    "mask_config_value",
    "mask_private_key_fragments",
    "mask_secret_values_in_text",
    "scrub_credentials",
]
