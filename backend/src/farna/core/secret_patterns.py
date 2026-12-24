"""Canonical secret-format VALUE redaction patterns (single source of truth).

The secret-VALUE redaction knowledge — the gitleaks-style
``SECRET_VALUE_PATTERNS`` list and the shared ``AWS_ACCESS_KEY_PATTERN`` /
``GITHUB_PAT_PATTERN`` raw patterns — is defined ONCE here so the AWS-key and
fine-grained-GitHub-PAT coverage is never duplicated or drifted across
redaction sites. Agent-output masking (:mod:`farna.api.routes.runs`) and the
API-layer :mod:`farna.api.middleware.sensitive_mask` import these names
directly.

Key-NAME detection (matching config/env keys such as ``token`` / ``password``)
also lives here — :func:`is_sensitive_key` / :func:`is_sensitive_env_key`,
re-exported by :mod:`farna.api.middleware.sensitive_mask` so API-layer callers
keep importing from their documented home while core export paths
(``workflow_import_export``, FAR-1181) can share the SAME classifier without
breaching the ``core-does-not-import-api`` contract. The specialised key
matching owned by individual read surfaces (``error_codes.py``,
``node_runner.py``, ``soc2.py``, ``logging_config``) stays where it is: those
mask by key rather than by secret value and this leaf module must not pull
them in.

The canonical trigger-config secret-key VOCABULARY
(:data:`TRIGGER_CONFIG_SECRET_KEYS`, FAR-1732) also lives here for the same
cross-contract reason: the API write path, the core rotation service and the
migration-0305 parity test share one definition instead of three literals.

This module lives in ``farna.core`` (a leaf with no ``farna.*`` imports) so
that core redaction sites can use it without violating the
``core-does-not-import-api`` architecture contract. The API-layer
:mod:`farna.api.middleware.sensitive_mask` re-exports ``SENSITIVE_VALUE_MASK``
so callers in the API layer keep importing from the documented location.
"""

import base64
import binascii
import re
from collections.abc import Sequence
from typing import Any

# The DOM-safe mask returned for any redacted value.
SENSITIVE_VALUE_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022"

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
    - a value where the run is embedded in surrounding text (``"Intro\n•••\nOutro"``)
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


# Hard cap BEFORE any value-pattern regex runs — bounds the ReDoS surface on the
# connection-string / private-key patterns (which use nested quantifiers). Mirrors
# the 5000-char cap in error_codes.py (``runs.error_detail`` is ``Text``), so
# the pattern engine is never fed an unbounded string.
SECRET_VALUE_REDACT_CHAR_CAP = 5000

# Raw compiled secret-format patterns shared with every other redaction site so
# the github_pat_ / AWS key knowledge lives ONLY here.
GITHUB_PAT_PATTERN = re.compile(r"github_pat_\w{50,}", re.ASCII)
AWS_ACCESS_KEY_PATTERN = re.compile(r"(?:AKIA|ASIA)[\dA-Z]{16}", re.ASCII)

# Connection strings with inline credentials: scheme://user:PASSWORD@host.
# The password group captures ``\S+`` (one whitespace-free token) so it never
# crosses a space: a ``scheme://host:PORT`` (no credentials) that is later
# followed by an unrelated ``@`` (e.g. an email such as ``admin@example.com`` in
# the same free-text string) is NOT mistaken for a secret and left untouched.
# A genuine password that itself contains ``@`` / ``:`` / ``/`` is still wholly
# masked because ``\S+`` is greedy within its contiguous run and backtracks to
# that run's final ``@`` (the host separator).
CONNECTION_STRING_PATTERN = re.compile(r"(?i)([a-z][a-z0-9+.\-]*://[^\s:/@]*:)(\S+)(@)")
# Private key blocks (multiline, any flavour). Uses a nested quantifier, so it
# is fed bounded slices of :data:`SECRET_VALUE_REDACT_CHAR_CAP` at masking time.
PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |)PRIVATE KEY-----[^-]*"
    r"(?:-[^-]*)*-----END (?:RSA |EC |OPENSSH |DSA |PGP |)PRIVATE KEY-----",
    re.DOTALL,
)

# Patterns that use nested quantifiers and must be fed bounded slices (ReDoS
# guard). Every other pattern is a flat char-class pattern, safe to run over the
# entire input string.
_BOUNDED_REDACT_PATTERNS: frozenset[re.Pattern[str]] = frozenset({CONNECTION_STRING_PATTERN, PRIVATE_KEY_PATTERN})

# For each bounded pattern, the literal that begins a secret (``anchor``), the
# literal that must appear within the same bounded window for a match to be
# possible (``close``), and how many chars BEFORE the anchor must be included in
# the window so the regex can match the secret's full prefix (e.g. the scheme
# before ``://``). We anchor each ReDoS-bounded window at the secret's START
# rather than at fixed 5000-char boundaries: a private-key / connection string
# that begins in one fixed slice and ends in the next would be contained by
# neither slice (and so leak unmasked). Anchoring at the start guarantees the
# secret's whole body falls inside one bounded window.
_BOUNDED_WINDOW_HINTS: dict[re.Pattern[str], tuple[str, str, int]] = {
    PRIVATE_KEY_PATTERN: ("-----BEGIN ", "-----END ", 0),
    CONNECTION_STRING_PATTERN: ("://", "@", 40),
}


def _mask_basic_auth(match: re.Match[str]) -> str:
    token = match.group(2)
    padded = token + "=" * (-len(token) % 4)
    if len(padded) % 4 != 0:
        return match.group(0)
    try:
        decoded = base64.b64decode(padded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return match.group(0)
    if ":" not in decoded or not decoded.isprintable():
        return match.group(0)
    return f"{match.group(1)}{SENSITIVE_VALUE_MASK}"


# Canonical gitleaks-style secret-VALUE redaction patterns. Each entry is
# ``(compiled_pattern, replacement)`` where ``replacement`` is either a fixed
# string or a callable receiving the match and returning the masked text.
SECRET_VALUE_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # AWS access key ids — classic (AKIA) and temporary/session (ASIA)
    (AWS_ACCESS_KEY_PATTERN, SENSITIVE_VALUE_MASK),
    # Google API key
    (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), SENSITIVE_VALUE_MASK),
    # GitHub tokens (classic pat/oauth/app/refresh/user-to-server)
    (re.compile(r"gh[pousr]_[0-9A-Za-z]{36,}"), SENSITIVE_VALUE_MASK),
    # GitHub fine-grained PATs (github_pat_<22 chars>_<59 chars> = 50+ after prefix)
    (GITHUB_PAT_PATTERN, SENSITIVE_VALUE_MASK),
    # Slack tokens
    (re.compile(r"xox[baprs]-[0-9A-Za-z-]{8,}"), SENSITIVE_VALUE_MASK),
    # Stripe live secret / restricted keys
    (re.compile(r"(?:sk|rk)_live_[0-9A-Za-z]{16,}"), SENSITIVE_VALUE_MASK),
    # OpenAI / generic sk- prefixed keys
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), SENSITIVE_VALUE_MASK),
    # Anthropic keys
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), SENSITIVE_VALUE_MASK),
    # JSON Web Tokens (three base64url segments)
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
        SENSITIVE_VALUE_MASK,
    ),
    # Private key blocks (multiline, any flavour)
    (PRIVATE_KEY_PATTERN, SENSITIVE_VALUE_MASK),
    # Connection strings carrying inline credentials: scheme://user:PASSWORD@host
    (
        CONNECTION_STRING_PATTERN,
        lambda m: f"{m.group(1)}{SENSITIVE_VALUE_MASK}{m.group(3)}",
    ),
    # Standalone Bearer tokens in free text
    (
        re.compile(r"(?i)(Bearer\s+)[^\"'}\s]+"),
        lambda m: f"{m.group(1)}{SENSITIVE_VALUE_MASK}",
    ),
    (
        re.compile(r"(?i)(\bBasic[ \t]+)([A-Za-z0-9+/]{2,}={0,2})"),
        _mask_basic_auth,
    ),
]


# ---------------------------------------------------------------------------
# Sensitive KEY-name detection (canonical; re-exported by api.middleware.sensitive_mask)
# ---------------------------------------------------------------------------

# Explicit env-var names that are always credentials, regardless of any
# substring pattern.
_SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "FARNA_CONTROL_USERS",
        "DATABASE_URL",
        "PYPI_TOKEN",
    }
)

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

# Connector credential-FIELD names that carry an OPAQUE credential blob but that
# no substring pattern above recognises — their spelling ends in ``_data`` /
# ``_config`` / ``_json`` rather than a credential word. They are declared
# credential fields by the connector-type registry
# (``core.library.integrations.definitions``), and their value is an opaque
# secret the VALUE-pattern tier cannot catch: a base64 kubeconfig (client
# cert/key/tokens), a base64 Docker config with ``auths``, a service-account
# JSON with a private key, or a base64 client certificate. Classifying the NAME
# is what lets the key tier mask them on every read surface (graph read, run
# snapshot, node-output read, connector config read, workflow export, CLI plan).
#
# Deliberately EXACT (normalised full-name) matches, not substrings: the
# registry also declares identifier fields — ``username``, ``email``,
# ``auth_mode``, ``in``, ``header_name``, ``query_param_name``,
# ``registry_username``, ``basic_auth_user`` — which are NOT secrets, and a
# substring rule (e.g. a bare ``in`` pattern) would mask them and break
# usability. ``tests/unit/api/test_credential_field_classification.py`` pins
# both directions: every registry credential field is either classified here
# (or by a substring pattern) or proven an identifier, and the identifiers stay
# unmasked.
SENSITIVE_CREDENTIAL_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "kubeconfig_data",
        "docker_config",
        "gcp_service_account_json",
        "client_certificate_data",
    }
)


def is_sensitive_key(key: str) -> bool:
    """True when a config / parameter KEY name looks credential-shaped.

    Two tiers, both case-insensitive after normalising dashes and spaces to
    underscores (so ``api-key``, ``api key`` and ``API_KEY`` all match):

    - exact credential-FIELD names the connector registry declares
      (:data:`SENSITIVE_CREDENTIAL_FIELD_NAMES`), whose opaque blob no substring
      pattern would catch;
    - a substring match against :data:`_SENSITIVE_KEY_PATTERNS`.
    """
    key_lower = key.lower().replace("-", "_").replace(" ", "_")
    if key_lower in SENSITIVE_CREDENTIAL_FIELD_NAMES:
        return True
    return any(pattern in key_lower for pattern in _SENSITIVE_KEY_PATTERNS)


def is_sensitive_env_key(key: str) -> bool:
    """True when an env-var KEY name is always treated as a credential."""
    return key in _SENSITIVE_ENV_KEYS or is_sensitive_key(key)


# Whole-value redaction regardless of the canonical classifier: structured
# values that embed credentials the token/classifier match cannot see
# (``oidc_providers`` is a JSON array with client_secret values,
# ``users`` an "email:password" list, the alert webhook URLs carry the
# token in the URL PATH rather than userinfo). Single definition (FAR-2305):
# ``farna-control env``, the doctor report and the support bundle all import this set
# instead of keeping their own copy.
WHOLESALE_REDACT_FIELDS: frozenset[str] = frozenset(
    {
        "oidc_providers",
        "users",
        "alert_webhook_url",
        "alert_teams_webhook_url",
    }
)


def is_sensitive_field_name(name: str) -> bool:
    """Canonical sensitive-FIELD classification (single source of truth).

    The one classifier every redaction surface uses: ``farna-control env``'s Settings
    dump, ``farna-control doctor --report``'s KEY=value scrub and the support
    bundle's structural layer. A field is sensitive when it is in the
    wholesale set, or when the shared env-key classifier matches it.

    ``name`` is matched case-insensitively via :func:`is_sensitive_env_key`
    (which normalises to upper case for the exact set and lower cases for the
    substring patterns), so callers may pass a Settings field name or an
    env-var spelling interchangeably.
    """
    if name.lower() in WHOLESALE_REDACT_FIELDS:
        return True
    return is_sensitive_env_key(name.upper())


# The trigger-config keys whose VALUES are secrets encrypted at rest
# (FAR-1732): the write-path helper
# (``api.routes.triggers._encrypt_trigger_config_secrets``), the Fernet
# rotation service (``core.fernet_rotation._rotate_triggers``) and the
# migration-0305 parity test all pin THIS set. It lives in this leaf module
# (no ``farna.*`` imports) so the core rotation service can share the exact
# write-path vocabulary without breaching the ``core-does-not-import-api``
# contract — a second copy in either layer is exactly how a future third
# secret key would silently escape rotation or encryption.
TRIGGER_CONFIG_SECRET_KEYS: frozenset[str] = frozenset({"hmac_secret", "signing_secret"})


def mask_secret_values_in_text(text: str) -> str:
    """Mask gitleaks-style secret VALUES embedded in *text*.

    Unlike key-name masking, this matches the secret's VALUE content, so it
    catches secrets in free text and under non-sensitive keys alike. Text
    without a matching secret pattern is returned unchanged — and crucially,
    non-secret content is NEVER truncated (an earlier 5000-char cap silently
    dropped long benign strings such as LLM answers, code blocks or log tails).

    ReDoS defense: flat char-class patterns run over the whole string; the two
    patterns with nested quantifiers (private-key block, connection-string) are
    fed bounded slices of :data:`SECRET_VALUE_REDACT_CHAR_CAP` chars and the
    slices rejoined — so the returned string is always the full input with only
    secret matches replaced. Non-str input passes through unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    # Flat patterns: safe to run over the whole string (no nested quantifiers).
    masked = text
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        if pattern in _BOUNDED_REDACT_PATTERNS:
            continue
        masked = pattern.sub(replacement, masked)
    # Bounded patterns: feed each a ReDoS-bounded window anchored at the secret's
    # start so secrets straddling a fixed slice boundary are still caught, while
    # non-secret content is preserved in full (no truncation).
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        if pattern not in _BOUNDED_REDACT_PATTERNS:
            continue
        masked = _mask_bounded_pattern(masked, pattern, replacement)
    return masked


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


def _close_marker_end(text: str, pattern: re.Pattern[str], close_off: int, close: str) -> int:
    """Return the index just past the COMPLETE close delimiter for *pattern*.

    ``close`` is the short literal searched for in :data:`_BOUNDED_WINDOW_HINTS`
    (e.g. ``"-----END "`` for private keys). For a private-key block the real
    marker is ``-----END ... PRIVATE KEY-----``, so we extend past the short
    close literal to the end of that full marker — otherwise masking would stop
    after ``-----END `` and leak the ``... PRIVATE KEY-----`` tail. Connection
    strings close on ``@`` (a single character), which needs no extension.
    """
    if pattern is CONNECTION_STRING_PATTERN:
        return close_off + len(close)
    idx = text.find("PRIVATE KEY-----", close_off)
    if idx != -1:
        return idx + len("PRIVATE KEY-----")
    return close_off + len(close)


def _resolve_overlaps(text: str, matches: Sequence[tuple[int, int, str]]) -> str:
    """Assemble *text* with each candidate mask applied, skipping overlaps.

    *matches* is the ordered ``(start, end, mask)`` candidate list produced by
    the window scan in :func:`_mask_bounded_pattern`, in discovery order. A
    candidate that starts before the end of the previously ACCEPTED span is
    already covered by that span's mask, so it is dropped — never double-masked
    and never left to leak (the covering span is the wider mask). The gaps
    between accepted spans and the tail after the last one are copied through
    verbatim, so non-secret content is preserved in full.
    """
    parts: list[str] = []
    last = 0
    for start, end, mask in matches:
        if start < last:
            # Already covered by a previous replacement; avoid double-masking.
            continue
        parts.append(text[last:start])
        parts.append(mask)
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _mask_bounded_pattern(text: str, pattern: re.Pattern[str], replacement: Any) -> str:
    """Mask *pattern* (a nested-quantifier pattern) without ReDoS or truncation.

    The pattern is only ever fed windows of at most
    :data:`SECRET_VALUE_REDACT_CHAR_CAP` characters, which bounds the ReDoS
    surface. Each window is anchored at a literal that begins a potential
    secret (e.g. ``-----BEGIN `` for private keys) so a secret whose body crosses
    a fixed 5000-char slice boundary is still wholly contained in one window and
    gets masked. A short string with no anchor is masked in one pass.

    A secret whose body is LONGER than the cap (e.g. an 8192-bit private key,
    well over 5000 chars) is still located by finding its close delimiter in the
    full text and masking the whole span directly — without ever running the
    nested-quantifier regex over an unbounded string. Previously such a secret's
    close fell outside the bounded window and the secret was skipped entirely,
    leaking it unmasked.

    The window scan collects ``(start, end, mask)`` candidates and the final
    assembly — overlap resolution against earlier spans — happens in
    :func:`_resolve_overlaps`; every redaction decision (window anchoring,
    close-delimiter resolution, over-cap span masking) stays here.
    """
    if len(text) <= SECRET_VALUE_REDACT_CHAR_CAP:
        return pattern.sub(replacement, text)
    anchor, close, prefix = _BOUNDED_WINDOW_HINTS[pattern]
    # The replacement is fixed for this call: either the bare mask (a str) or a
    # formatter that needs the real match object (the connection-string case).
    # Resolve the FORM once so the window scan carries no per-match branching.
    # An over-cap span never runs the regex, so it always takes the bare mask.
    render = replacement if callable(replacement) else (lambda _match: replacement)
    span_mask = SENSITIVE_VALUE_MASK if callable(replacement) else replacement
    matches: list[tuple[int, int, str]] = []
    pos = 0
    while (off := text.find(anchor, pos)) != -1:
        pos = off + 1
        # Include ``prefix`` chars before the anchor so the regex can match the
        # secret's leading context (e.g. the scheme before ``://``).
        window_start = max(0, off - prefix)
        # Locate the close delimiter in the FULL text (plain ``str`` searches,
        # not a regex) so a secret longer than the ReDoS cap is still found. If
        # no close follows the anchor it is not a real secret — leave it
        # untouched. Connection strings close on the FINAL ``@`` of the
        # password's contiguous whitespace-free run (the host separator — a
        # password may itself contain ``@``, e.g. ``pa@ss``), so take the last
        # ``@`` inside the bounded region, falling back to the first ``@`` after
        # the anchor when none lies inside it; private keys close on the first
        # ``-----END ``.
        region_end = window_start + SECRET_VALUE_REDACT_CHAR_CAP
        close_off = text.rfind(close, off + len(anchor), region_end) if pattern is CONNECTION_STRING_PATTERN else -1
        if close_off == -1:
            close_off = text.find(close, off + len(anchor))
        if close_off == -1:
            continue
        close_end = _close_marker_end(text, pattern, close_off, close)
        # Over-cap span: both delimiters are confirmed present, so mask the
        # whole span directly — never run the nested-quantifier regex over an
        # unbounded string. Under-cap: run the precise regex over the secret
        # span only, preserving formatting (e.g. connection-string scheme/host).
        if close_end - window_start > SECRET_VALUE_REDACT_CHAR_CAP:
            matches.append((window_start, close_end, span_mask))
            continue
        window = text[window_start:close_end]
        matches.extend((window_start + match.start(), window_start + match.end(), render(match)) for match in pattern.finditer(window))
    return _resolve_overlaps(text, matches)
