"""Canonical credential patterns and structured credential scrubbing.

Shared by the observation-capture redaction boundary, the evidence-pack
exporter and the audit logger. The module imports no other ``farna`` package so
DB-layer callers can scrub before a durable write without an indirect import
of ``farna.core``.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping, Sequence
from typing import Any

SENSITIVE_VALUE_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022"
REDACTED_VALUE = "[REDACTED]"

SECRET_VALUE_REDACT_CHAR_CAP = 5000

GITHUB_PAT_PATTERN = re.compile(r"github_pat_\w{50,}", re.ASCII)
AWS_ACCESS_KEY_PATTERN = re.compile(r"(?:AKIA|ASIA)[\dA-Z]{16}", re.ASCII)
CONNECTION_STRING_PATTERN = re.compile(r"(?i)([a-z][a-z0-9+.\-]*://[^\s:/@]*:)(\S+)(@)")
#: A private-key armor label: an optional flavour prefix (RSA, EC, OPENSSH,
#: DSA, ENCRYPTED, PGP, ...) + ``PRIVATE KEY`` and the optional ``BLOCK``
#: suffix real OpenPGP armor uses (``PGP PRIVATE KEY BLOCK``).
_PRIVATE_KEY_LABEL = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?"
PRIVATE_KEY_PATTERN = re.compile(
    rf"-----BEGIN {_PRIVATE_KEY_LABEL}-----[^-]*"
    rf"(?:-[^-]*)*-----END {_PRIVATE_KEY_LABEL}-----",
    re.DOTALL,
)
_PRIVATE_KEY_HEADER_PATTERN = re.compile(rf"-----BEGIN {_PRIVATE_KEY_LABEL}-----")
_PRIVATE_KEY_END_PATTERN = re.compile(rf"-----END {_PRIVATE_KEY_LABEL}(?:-----)?")

_BOUNDED_REDACT_PATTERNS: frozenset[re.Pattern[str]] = frozenset({CONNECTION_STRING_PATTERN, PRIVATE_KEY_PATTERN})
_BOUNDED_WINDOW_HINTS: dict[re.Pattern[str], tuple[str, str, int]] = {
    PRIVATE_KEY_PATTERN: ("-----BEGIN ", "-----END ", 0),
    CONNECTION_STRING_PATTERN: ("://", "@", 40),
}


def _has_valid_basic_auth_credentials(token: str) -> bool:
    padded = token + "=" * (-len(token) % 4)
    try:
        decoded = base64.b64decode(padded, validate=True).decode("utf-8")
    except ValueError:
        return False
    return ":" in decoded and decoded.isprintable()


def _mask_basic_auth(match: re.Match[str]) -> str:
    if not _has_valid_basic_auth_credentials(match.group(2)):
        return match.group(0)
    return f"{match.group(1)}{SENSITIVE_VALUE_MASK}"


def _mask_basic_auth_with(replacement: str) -> Any:
    def _replace(match: re.Match[str]) -> str:
        if not _has_valid_basic_auth_credentials(match.group(2)):
            return match.group(0)
        return replacement

    return _replace


_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)[^\"'}\s<>\[\]]+")
_BASIC_AUTH_PATTERN = re.compile(r"(?i)(\bBasic[ \t]+)([a-z0-9+/]{2,}={0,2})")


# A secret value must START a token, never appear inside a longer hyphenated
# word: without this boundary ``task-orchestration-pipeline`` contains
# ``sk-orchestration-pipeline`` and ``risk-assessment-and-mitigation`` contains
# ``sk-assessment-and-mitigation`` — ordinary prose would be masked. Applied
# ONLY to the hyphenated ``sk-`` family: its short prefix occurs as the tail of
# ordinary words. Every other prefix stays UNBOUNDED so a credential adjacent
# to filler text (``"x" * 4990 + token``) is still masked and cannot persist
# into durable sinks just because an alphanumeric character precedes it.
_TOKEN_START = r"(?<![A-Za-z0-9])"

SECRET_VALUE_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    (AWS_ACCESS_KEY_PATTERN, SENSITIVE_VALUE_MASK),
    (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), SENSITIVE_VALUE_MASK),
    # GitHub tokens (classic ``gh*_`` and fine-grained ``github_pat_``) stay
    # unbounded: the durable error-detail write path scrubs before its
    # 5000-char cut (``"x" * 4990 + secret``), so an alphanumeric-adjacent
    # token must still be masked. The underscore-delimited prefix does not
    # collide with ordinary hyphenated prose.
    (re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"), SENSITIVE_VALUE_MASK),
    (GITHUB_PAT_PATTERN, SENSITIVE_VALUE_MASK),
    (re.compile(r"glpat-[A-Za-z0-9_-]{8,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"lin_api_[A-Za-z0-9]{20,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"npm_[A-Za-z0-9]{20,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"secret_[A-Za-z0-9]{16,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"xapp-[A-Za-z0-9-]{10,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"xox[baprs]-[0-9A-Za-z-]{8,}"), SENSITIVE_VALUE_MASK),
    # Stripe live/restricted keys carry a long body; the 20-char minimum keeps
    # snake_case identifiers such as ``risk_live_assessment``,
    # ``desk_live_configuration`` and ``risk_live_dashboardsettings`` intact.
    (re.compile(r"(?:sk|rk)_live_[0-9A-Za-z]{20,}"), SENSITIVE_VALUE_MASK),
    # The body class includes ``-`` so hyphenated vendor prefixes (sk-proj-…,
    # sk-or-v1-…, sk-svcacct-…) are matched, and ``_`` so underscore-containing
    # key bodies are consumed in full instead of leaking their tail. The
    # Anthropic shape matches first (it shares the ``sk-`` prefix but allows
    # underscores in its body). The 20-char minimum still leaves short
    # non-secret strings untouched, and the token-start boundary keeps ordinary
    # hyphenated prose (``task-orchestration-pipeline``) unmasked.
    (re.compile(_TOKEN_START + r"sk-ant-[A-Za-z0-9_\-]{20,}"), SENSITIVE_VALUE_MASK),
    (re.compile(_TOKEN_START + r"sk-[A-Za-z0-9_-]{20,}"), SENSITIVE_VALUE_MASK),
    # Label-based patterns mask the token AFTER a credential label (possibly
    # embedded in an env-var name such as ``MY_N8N_API_KEY=``), so they must
    # not require a token-start boundary before the label itself.
    (re.compile(r"(?:DD-API-KEY|DD-APPLICATION-KEY)[\s:=]+[0-9A-Fa-f]{32}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"(?i)n8n[\s_-]*(?:api[\s_-]*)?(?:key|token)[\s:=]+[A-Z0-9]{20,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"u\+[0-9A-Fa-f]{20,}"), SENSITIVE_VALUE_MASK),
    (re.compile(r"(?i)sentry[_-]?(?:auth[_-]?token|token|dsn)[\s:=]+[A-Z0-9]{32,}"), SENSITIVE_VALUE_MASK),
    # Requiring the second segment to start with ``eyJ`` (the base64url prefix
    # of a JSON object payload) keeps camelCase dotted paths such as
    # ``monkeyJson.value.items`` from matching while still catching real JWTs
    # adjacent to filler text.
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
        SENSITIVE_VALUE_MASK,
    ),
    (PRIVATE_KEY_PATTERN, SENSITIVE_VALUE_MASK),
    (
        CONNECTION_STRING_PATTERN,
        lambda m: f"{m.group(1)}{SENSITIVE_VALUE_MASK}{m.group(3)}",
    ),
    (_BEARER_PATTERN, lambda m: f"{m.group(1)}{SENSITIVE_VALUE_MASK}"),
    (_BASIC_AUTH_PATTERN, _mask_basic_auth),
]

_SENSITIVE_ENV_KEYS: frozenset[str] = frozenset({"FARNA_CONTROL_USERS", "DATABASE_URL", "PYPI_TOKEN"})

_SENSITIVE_KEY_PATTERNS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "api_key",
        "password",
        "passwd",
        "key",
        "credential",
        "database_url",
        "encryption",
        "signing",
        "private",
    }
)

SENSITIVE_CREDENTIAL_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "kubeconfig_data",
        "docker_config",
        "gcp_service_account_json",
        "client_certificate_data",
    }
)

WHOLESALE_REDACT_FIELDS: frozenset[str] = frozenset(
    {
        "oidc_providers",
        "users",
        "alert_webhook_url",
        "alert_teams_webhook_url",
    }
)

_NON_CREDENTIAL_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "argument_keys",
        "api_key_id",
        "api_key_name",
        "budget_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cached_tokens",
        "completion_tokens",
        "context_window_tokens",
        "credential_class",
        "credential_id",
        "credential_name",
        "credential_type",
        "input_tokens",
        "key",
        "key_id",
        "key_name",
        "key_path",
        "key_scope",
        "key_type",
        "key_version",
        "max_input_tokens",
        "max_output_tokens",
        "max_tokens",
        "output_tokens",
        "prompt_tokens",
        "reasoning_tokens",
        "remaining_tokens",
        "reported_cache_read_tokens",
        "reported_cache_write_tokens",
        "reported_input_tokens",
        "reported_output_tokens",
        "reported_total_tokens",
        "secret_id",
        "secret_key_names",
        "secret_name",
        "secret_type",
        "token_count",
        "token_expires_at",
        "token_limit",
        "token_name",
        "token_ttl",
        "token_type",
        "token_usage",
        "tokens_limit",
        "tokens_used",
        "total_tokens",
    }
)

_RESERVED_SYSTEM_KEYS: frozenset[str] = frozenset(
    {
        "_ci_failure_coalesce_key",
        "_coalesce_key",
        "_feedback_correction",
        "_modulo.work_item",
        "_run_overrides",
        "_work_item_id",
        "_work_item_refs",
    }
)

_DURABLE_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "access_key",
        "access_keys",
        "access_token",
        "access_tokens",
        "aes_key",
        "api_key",
        "api_keys",
        "api_secret",
        "api_tokens",
        "apikey",
        "auth_token",
        "auth_tokens",
        "authorization",
        "bearer_token",
        "bearer_tokens",
        "client_secret",
        "client_secrets",
        "credential",
        "credentials",
        "decryption_key",
        "encryption_key",
        "encryption_keys",
        "fernet_key",
        "hmac_key",
        "id_token",
        "id_tokens",
        "jwt_key",
        "license_key",
        "master_key",
        "oauth_token",
        "oauth_tokens",
        "password",
        "passwords",
        "passwd",
        "private_key",
        "private_keys",
        "refresh_token",
        "refresh_tokens",
        "secret",
        "secret_key",
        "secrets",
        "service_key",
        "session_token",
        "session_tokens",
        "signing_key",
        "signing_keys",
        "signing_secrets",
        "token",
        "webhook_key",
        "webhook_secret",
        "webhook_secrets",
    }
)

_DURABLE_CREDENTIAL_KEY_SUFFIXES: tuple[str, ...] = (
    "_access_key",
    "_access_token",
    "_api_key",
    "_api_keys",
    "_apikey",
    "_auth_token",
    "_bearer_token",
    "_client_secret",
    "_credential",
    "_credentials",
    "_encryption_key",
    "_id_token",
    "_oauth_token",
    "_password",
    "_passwd",
    "_private_key",
    "_private_keys",
    "_refresh_token",
    "_secret",
    "_secret_key",
    "_session_token",
    "_signing_key",
    "_token",
    "_webhook_secret",
)


def _close_marker_end(text: str, pattern: re.Pattern[str], close_off: int, close: str) -> int:
    if pattern is CONNECTION_STRING_PATTERN:
        return close_off + len(close)
    # The END marker runs from the ``-----END `` anchor through the label (and
    # trailing dashes when present). Match the label shape rather than scanning
    # to any later ``-----``, which could swallow unrelated text after a
    # malformed END marker.
    match = _PRIVATE_KEY_END_PATTERN.match(text, close_off)
    if match is not None:
        return match.end()
    return close_off + len(close)


def _resolve_overlaps(text: str, matches: Sequence[tuple[int, int, str]]) -> str:
    parts: list[str] = []
    last = 0
    for start, end, mask in matches:
        if start < last:
            continue
        parts.append(text[last:start])
        parts.append(mask)
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _contiguous_token_bounds(text: str, index: int) -> tuple[int, int]:
    start = index
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    end = index
    length = len(text)
    while end < length and not text[end].isspace():
        end += 1
    return start, end


def _connection_credential_bounds(
    text: str,
    scheme_end: int,
    token_bounds: tuple[int, int],
    last_at: int,
) -> tuple[int, int] | None:
    """Bounds of the contiguous credential token around a ``://`` anchor.

    Returns ``None`` when the token is not connection-string shaped: the
    authority before any path must carry a ``:`` userinfo separator (the
    canonical pattern's ``scheme://userinfo:`` requirement). This keeps the
    fail-closed path from swallowing benign prose between a URL and a distant
    ``@``.
    """
    token_start, token_end = token_bounds
    authority_start = scheme_end + len("://")
    slash = text.find("/", authority_start, token_end)
    authority_end = slash if slash != -1 else token_end
    if text.find(":", authority_start, authority_end) == -1:
        return None
    if last_at < authority_start:
        return None
    return token_start, last_at


def _window_matches(
    text: str,
    pattern: re.Pattern[str],
    render: Any,
    span_mask: str,
    window_start: int,
    span_start: int,
    close_end: int,
) -> list[tuple[int, int, str]]:
    if close_end - span_start > SECRET_VALUE_REDACT_CHAR_CAP:
        return [(span_start, close_end, span_mask)]
    window = text[window_start:close_end]
    return [(window_start + match.start(), window_start + match.end(), render(match)) for match in pattern.finditer(window)]


def _connection_anchor_matches(
    text: str,
    pattern: re.Pattern[str],
    render: Any,
    span_mask: str,
) -> list[tuple[int, int, str]]:
    anchor, close, prefix = _BOUNDED_WINDOW_HINTS[pattern]
    matches: list[tuple[int, int, str]] = []
    pos = 0
    while (off := text.find(anchor, pos)) != -1:
        token_bounds = _contiguous_token_bounds(text, off)
        token_start, token_end = token_bounds
        last_at = text.rfind(close, token_start, token_end)
        anchor_pos = off
        while anchor_pos != -1 and anchor_pos < token_end:
            bounds = _connection_credential_bounds(text, anchor_pos, token_bounds, last_at)
            if bounds is not None:
                span_start, close_off = bounds
                close_end = _close_marker_end(text, pattern, close_off, close)
                window_start = max(0, anchor_pos - prefix)
                matches.extend(_window_matches(text, pattern, render, span_mask, window_start, span_start, close_end))
            anchor_pos = text.find(anchor, anchor_pos + 1, token_end)
        pos = token_end
    return matches


def _private_key_anchor_matches(
    text: str,
    pattern: re.Pattern[str],
    render: Any,
    span_mask: str,
) -> list[tuple[int, int, str]]:
    anchor, close, prefix = _BOUNDED_WINDOW_HINTS[pattern]
    matches: list[tuple[int, int, str]] = []
    pos = 0
    while (off := text.find(anchor, pos)) != -1:
        close_off = text.find(close, off + len(anchor))
        if close_off == -1:
            break
        window_start = max(0, off - prefix)
        close_end = _close_marker_end(text, pattern, close_off, close)
        found = _window_matches(text, pattern, render, span_mask, window_start, window_start, close_end)
        matches.extend(found)
        pos = max((end for _start, end, _mask in found), default=off + 1)
    return matches


def _mask_bounded_pattern(text: str, pattern: re.Pattern[str], replacement: Any) -> str:
    if len(text) <= SECRET_VALUE_REDACT_CHAR_CAP:
        return pattern.sub(replacement, text)
    render = replacement if callable(replacement) else (lambda _match: replacement)
    span_mask = SENSITIVE_VALUE_MASK if callable(replacement) else replacement
    matches = _connection_anchor_matches(text, pattern, render, span_mask) if pattern is CONNECTION_STRING_PATTERN else _private_key_anchor_matches(text, pattern, render, span_mask)
    return _resolve_overlaps(text, matches)


def mask_private_key_fragments(text: str, replacement: str) -> str:
    """Mask leftover private-key fragments the full-block pattern did not cover.

    A complete block is already masked by :data:`PRIVATE_KEY_PATTERN`. Any
    remaining BEGIN header is a truncated/malformed block whose key material
    must not persist: mask from the header through the next END label when one
    exists (preserving text after it), else through end of text (fail closed).
    """
    parts: list[str] = []
    pos = 0
    while True:
        header = _PRIVATE_KEY_HEADER_PATTERN.search(text, pos)
        if header is None:
            parts.append(text[pos:])
            return "".join(parts)
        parts.append(text[pos : header.start()])
        end = _PRIVATE_KEY_END_PATTERN.search(text, header.end())
        parts.append(replacement)
        if end is None:
            return "".join(parts)
        pos = end.end()


def mask_secret_values_in_text(text: str) -> str:
    """Mask gitleaks-style secret VALUES embedded in free text.

    Non-secret content is preserved in full. Patterns with nested quantifiers
    are fed ReDoS-bounded windows anchored at the secret start.
    """
    if not isinstance(text, str) or not text:
        return text
    masked = text
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        if pattern in _BOUNDED_REDACT_PATTERNS:
            continue
        masked = pattern.sub(replacement, masked)
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        if pattern not in _BOUNDED_REDACT_PATTERNS:
            continue
        masked = _mask_bounded_pattern(masked, pattern, replacement)
    # A bare BEGIN header (a truncated/one-line key fragment) is still a secret
    # marker and must not persist -- run AFTER the full-block pattern so a
    # complete private key block is masked in full, not only its header.
    return mask_private_key_fragments(masked, SENSITIVE_VALUE_MASK)


def redact_secret_values_in_text(text: str, replacement: str) -> str:
    """Mask canonical secret values in *text* with a whole-match *replacement*.

    Shared by the error-text sanitizer so both redaction sites use the SAME
    canonical pattern list and bounded-window handling. Unlike
    :func:`mask_secret_values_in_text` every match is replaced wholesale (the
    sanitizer emits its own ``<redacted>`` marker rather than preserving a
    ``Bearer``/connection-string prefix). Basic-auth candidates still go through
    the same base64 credential validation, so benign ``Basic <word>`` prose is
    left intact.
    """
    if not isinstance(text, str) or not text:
        return text
    masked = text
    for pattern, _canonical_replacement in SECRET_VALUE_PATTERNS:
        if pattern in _BOUNDED_REDACT_PATTERNS:
            continue
        sub_replacement: Any = _mask_basic_auth_with(replacement) if pattern is _BASIC_AUTH_PATTERN else replacement
        masked = pattern.sub(sub_replacement, masked)
    for pattern, _canonical_replacement in SECRET_VALUE_PATTERNS:
        if pattern not in _BOUNDED_REDACT_PATTERNS:
            continue
        masked = _mask_bounded_pattern(masked, pattern, replacement)
    return mask_private_key_fragments(masked, replacement)


def scrub_text_credentials(text: str | None) -> str | None:
    """Mask credential-shaped values in free text (None-safe for optional columns).

    Used by durable error-detail writers so a secret embedded in an exception
    message is redacted before it reaches ``runs.error_detail``.
    """
    if text is None:
        return None
    if not isinstance(text, str):
        text = str(text)
    return mask_secret_values_in_text(text)


def is_sensitive_key(key: str) -> bool:
    """Return True when *key* is credential-shaped."""
    key_lower = key.lower().replace("-", "_").replace(" ", "_")
    if key_lower in SENSITIVE_CREDENTIAL_FIELD_NAMES:
        return True
    return any(pattern in key_lower for pattern in _SENSITIVE_KEY_PATTERNS)


def is_sensitive_env_key(key: str) -> bool:
    """Return True when *key* is always treated as a credential."""
    return key in _SENSITIVE_ENV_KEYS or is_sensitive_key(key)


def is_sensitive_field_name(name: str) -> bool:
    """Return True when *name* is a sensitive field name."""
    if name.lower() in WHOLESALE_REDACT_FIELDS:
        return True
    return is_sensitive_env_key(name.upper())


def mask_config_value(value: Any, key: str | None = None) -> Any:
    """Recursively mask a config_json value.

    A string is masked when its key-path is sensitive (:func:`is_sensitive_key`)
    OR its value matches a secret-VALUE pattern (:func:`mask_secret_values_in_text`).
    Recursing through nested dicts and lists means a secret buried under a
    ``headers`` / ``params`` / ``operations`` / ``<resource>`` / ``body`` /
    ``base_url`` path (an embedded token) is masked too. Shared with the API
    layer so core historical reads (release evidence) apply the same mask.
    """
    if isinstance(value, dict):
        return {str(k): mask_config_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_config_value(v, key) for v in value]
    if isinstance(value, str):
        if key is not None and is_sensitive_key(key):
            return SENSITIVE_VALUE_MASK if value else value
        return mask_secret_values_in_text(value)
    return value


def mask_config_json(config: dict[str, Any]) -> dict[str, Any]:
    masked = mask_config_value(config)
    return masked if isinstance(masked, dict) else {}


def mask_binding_snapshot_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Mask sensitive values in a rendered run binding snapshot payload.

    The snapshot's ``binding_config`` carries configuration copied from live
    rows at mint (model-backend ``default_params``, environment-profile
    ``config_json``, connector type refs). Those source surfaces mask sensitive
    keys through :func:`mask_config_json`; the historical run record, evidence
    record and release-evidence digest must apply the same mask so a
    viewer-level read cannot see a credential-like value the source surface
    hides. The snapshot row itself is untouched — this masks only the rendered
    payload.
    """
    if payload is None:
        return None
    raw_slots = payload.get("slots")
    if not isinstance(raw_slots, list):
        return dict(payload)
    masked_slots: list[Any] = []
    for slot in raw_slots:
        if not isinstance(slot, dict):
            masked_slots.append(slot)
            continue
        masked_slot = dict(slot)
        raw_config = slot.get("binding_config")
        if isinstance(raw_config, dict):
            masked_slot["binding_config"] = mask_config_json(raw_config)
        masked_slots.append(masked_slot)
    masked_payload = dict(payload)
    masked_payload["slots"] = masked_slots
    return masked_payload


_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_ACRONYM_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_CREDENTIAL_KEY_SEGMENTS: frozenset[str] = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "passwds",
        "credential",
        "credentials",
        "apikey",
        "apikeys",
        "decryption",
    }
)
_METADATA_KEY_LAST_SEGMENTS: frozenset[str] = frozenset({"id", "name", "type", "class", "scope", "count", "usage", "ttl", "version", "path", "at", "expires"})


def _normalise_key_name(key: str) -> str:
    """Normalise a JSON key for credential classification (camelCase aware)."""
    separated = _ACRONYM_BOUNDARY.sub("_", key)
    separated = _CAMEL_CASE_BOUNDARY.sub("_", separated)
    return separated.lower().replace("-", "_").replace(" ", "_")


def _is_scrubbable_key(key: str) -> bool:
    normalised = _normalise_key_name(key)
    if normalised in _RESERVED_SYSTEM_KEYS:
        return False
    if normalised in _NON_CREDENTIAL_METADATA_KEYS:
        return False
    if normalised in SENSITIVE_CREDENTIAL_FIELD_NAMES:
        return True
    if normalised in _DURABLE_CREDENTIAL_KEYS:
        return True
    if normalised.endswith(_DURABLE_CREDENTIAL_KEY_SUFFIXES):
        return True
    segments = [segment for segment in normalised.split("_") if segment]
    if segments and segments[-1] in _METADATA_KEY_LAST_SEGMENTS:
        return False
    return bool(set(segments) & _CREDENTIAL_KEY_SEGMENTS)


def _redact_string(value: str, sentinel: str) -> tuple[str, bool]:
    if value in (sentinel, SENSITIVE_VALUE_MASK):
        return value, False
    return sentinel, True


def _sanitise_mapping_key(key: Any) -> tuple[Any, bool]:
    if not isinstance(key, str):
        return key, False
    masked_key = mask_secret_values_in_text(key)
    return (masked_key, True) if masked_key != key else (key, False)


def _should_scrub_key(key: Any, *, scrub_keys: bool, force_scrub: bool) -> bool:
    return force_scrub or (scrub_keys and isinstance(key, str) and _is_scrubbable_key(key))


def _scrub_mapping_item(
    item: Any,
    *,
    key_scrub: bool,
    sentinel: str,
    scrub_keys: bool,
    force_scrub: bool,
    mask_values: bool,
) -> tuple[Any, bool]:
    if key_scrub and isinstance(item, str):
        return _redact_string(item, sentinel)
    if key_scrub and isinstance(item, (Mapping, list, tuple)):
        return scrub_credentials(
            item,
            sentinel=sentinel,
            scrub_keys=scrub_keys,
            force_scrub=True,
            mask_values=mask_values,
        )
    return scrub_credentials(
        item,
        sentinel=sentinel,
        scrub_keys=scrub_keys,
        force_scrub=force_scrub,
        mask_values=mask_values,
    )


def _scrub_mapping(
    value: Mapping[Any, Any],
    *,
    sentinel: str,
    scrub_keys: bool,
    force_scrub: bool,
    mask_values: bool,
) -> tuple[dict[Any, Any], bool]:
    changed = False
    result: dict[Any, Any] = {}
    for key, item in value.items():
        result_key, key_changed = _sanitise_mapping_key(key)
        key_scrub = _should_scrub_key(key, scrub_keys=scrub_keys, force_scrub=force_scrub)
        scrubbed, item_changed = _scrub_mapping_item(
            item,
            key_scrub=key_scrub,
            sentinel=sentinel,
            scrub_keys=scrub_keys,
            force_scrub=force_scrub,
            mask_values=mask_values,
        )
        if item_changed:
            changed = True
            result[result_key] = scrubbed
        else:
            changed = changed or key_changed
            result[result_key] = item
    return result, changed


def _scrub_sequence(
    value: Sequence[Any],
    *,
    sentinel: str,
    scrub_keys: bool,
    force_scrub: bool,
    mask_values: bool,
) -> tuple[Any, bool]:
    changed = False
    items: list[Any] = []
    for item in value:
        if force_scrub and isinstance(item, str):
            scrubbed, item_changed = _redact_string(item, sentinel)
        else:
            scrubbed, item_changed = scrub_credentials(
                item,
                sentinel=sentinel,
                scrub_keys=scrub_keys,
                force_scrub=force_scrub,
                mask_values=mask_values,
            )
        if item_changed:
            changed = True
            items.append(scrubbed)
        else:
            items.append(item)
    if not changed:
        return value, False
    return (tuple(items) if isinstance(value, tuple) else items), True


def _scrub_string(value: str, *, sentinel: str, force_scrub: bool, mask_values: bool) -> tuple[str, bool]:
    if force_scrub:
        return _redact_string(value, sentinel)
    if not mask_values:
        return value, False
    masked = mask_secret_values_in_text(value)
    return (masked, True) if masked != value else (value, False)


def scrub_credentials(
    value: Any,
    *,
    sentinel: str = REDACTED_VALUE,
    scrub_keys: bool = True,
    force_scrub: bool = False,
    mask_values: bool = True,
) -> tuple[Any, bool]:
    """Return ``(copied_value, changed)`` with credentials replaced by *sentinel*.

    Credential-named keys have their string values replaced wholesale and
    containers under them scrubbed at every string leaf; string values at any
    depth are masked for secret-shaped content (unless *mask_values* is False,
    for callers that apply their own value-pattern masker afterwards). A value
    with no credentials is returned unchanged without copying.
    """
    if isinstance(value, Mapping):
        result, changed = _scrub_mapping(
            value,
            sentinel=sentinel,
            scrub_keys=scrub_keys,
            force_scrub=force_scrub,
            mask_values=mask_values,
        )
        return (result, True) if changed else (value, False)
    if isinstance(value, (list, tuple)):
        return _scrub_sequence(
            value,
            sentinel=sentinel,
            scrub_keys=scrub_keys,
            force_scrub=force_scrub,
            mask_values=mask_values,
        )
    if isinstance(value, str):
        return _scrub_string(value, sentinel=sentinel, force_scrub=force_scrub, mask_values=mask_values)
    return value, False


__all__ = [
    "AWS_ACCESS_KEY_PATTERN",
    "CONNECTION_STRING_PATTERN",
    "GITHUB_PAT_PATTERN",
    "PRIVATE_KEY_PATTERN",
    "REDACTED_VALUE",
    "SECRET_VALUE_PATTERNS",
    "SECRET_VALUE_REDACT_CHAR_CAP",
    "SENSITIVE_CREDENTIAL_FIELD_NAMES",
    "SENSITIVE_VALUE_MASK",
    "WHOLESALE_REDACT_FIELDS",
    "_SENSITIVE_KEY_PATTERNS",
    "_TOKEN_START",
    "_close_marker_end",
    "is_sensitive_env_key",
    "is_sensitive_field_name",
    "is_sensitive_key",
    "mask_binding_snapshot_payload",
    "mask_config_json",
    "mask_config_value",
    "mask_private_key_fragments",
    "mask_secret_values_in_text",
    "scrub_credentials",
    "scrub_text_credentials",
]
