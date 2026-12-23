"""Rules-projection port adapter for the Beta Python stack.

The adapter compiles bootstrapper-style rule sources (the ``.farna/resources/rules``
and ``.farna/resources/guidance`` frontmatter layout) into a read-only compiled
rule artefact, pins its canonical digest, detects the four named drift states and
projects the compiled documents into workspace files.

Projected rule files are reported, detection-only data. They are recorded with
the canonical detection-only label and reported provenance, never carry
credential-shaped values and never alter the enforcement boundary.

The Beta projection supports the ``python-uv-pytest`` stack tuple only. A
request for any other stack tuple fails closed with a named error; the
TypeScript stack projection ships with its supported stack in v1.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Final
from urllib.parse import unquote

import yaml

from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK, is_sensitive_key, mask_secret_values_in_text
from farna.detection_only import (
    DETECTION_ONLY_LABEL,
    DetectionOnlyOutput,
    record_projected_rule_output,
)
from farna.port_contracts import CURRENT_CONTRACT_VERSION
from farna.ports import CapabilityProbeResult
from farna.ports.rules_projection import (
    CAPABILITY_RULES_COMPILE,
    CAPABILITY_RULES_DIGEST_PIN,
    CAPABILITY_RULES_DRIFT_DETECT,
    CAPABILITY_RULES_PROJECT,
    RULES_PROJECTION_OPTIONAL_CAPABILITIES,
    RULES_PROJECTION_REQUIRED_CAPABILITIES,
)
from farna.provenance_classes import ProvenanceClass
from farna.reference_bindings import (
    BETA_RULES_PROJECTION_BINDING,
    REFERENCE_ADAPTER_VERSION,
    RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    binding_adapter_digest,
    binding_manifest_payload,
    reference_degraded_modes,
)

RULES_PROJECTION_PORT: Final[str] = Port.RULES_PROJECTION.value
RULES_PROJECTION_CONTRACT_VERSION: Final[str] = CURRENT_CONTRACT_VERSION
RULES_PROJECTION_SUPPORTED_STACK_TUPLES: Final[frozenset[str]] = frozenset({RULES_PROJECTION_SUPPORTED_STACK_TUPLE})

_RULE_SOURCE_DIR: Final[str] = ".farna/resources/rules/"
_GUIDANCE_SOURCE_DIR: Final[str] = ".farna/resources/guidance/"
_FRONTMATTER_DELIMITER: Final[str] = "---"
_GUIDANCE_LOAD_VALUES: Final[frozenset[str]] = frozenset({"always", "scoped"})
_SAFE_DOCUMENT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SENSITIVE_ASSIGNMENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?P<key>[\"']?[A-Za-z_][A-Za-z0-9_.\-]*(?:[ \t]+[A-Za-z0-9_.\-]+){0,2}[\"']?)"
    r"[ \t]*[:=][ \t]*(?:#[^\n]*(?=\r?\n|$))?"
    r"(?:(?:\r?\n(?:[ \t]*(?:\r?\n|#[^\n]*\r?\n))*[ \t]+))?"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s#]\S*)",
)
_CAMEL_BOUNDARY_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_BEARER_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?i)\bBearer[ \t]+([^\s\"'}]+)")
_TRAILING_BEARER_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?im)\bBearer(?=[ \t]*$)")
_ESCAPED_PUNCTUATION: Final[str] = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
_UNICODE_ESCAPE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|U([0-9a-fA-F]{8})|([" + re.escape(_ESCAPED_PUNCTUATION) + r"]))",
)
_ESCAPE_DECODE_PASS_LIMIT: Final[int] = 32
_PLACEHOLDER_CONNECTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?i)[a-z][a-z0-9+.\-]*://[^\s:/@]*:(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}|\{\{[^}]+\}\})@",
)
_PLACEHOLDER_BEARER_VALUES: Final[frozenset[str]] = frozenset({"token", "redacted", "tombstone"})
_PROSE_PLURAL_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset({"keys", "credentials", "secrets", "tokens", "passwords"})
_NON_PROSE_KEY_TAIL_WORDS: Final[frozenset[str]] = frozenset(
    {
        "value",
        "values",
        "enc",
        "primary",
        "url",
        "token",
        "tokens",
        "secret",
        "secrets",
        "key",
        "keys",
        "password",
        "passwords",
        "credential",
        "credentials",
    },
)
_ASSIGNMENT_TAIL_WORDS: Final[frozenset[str]] = frozenset({"value", "values", "enc", "primary", "url"})
_PROSE_KEY_VALUE_LIMIT: Final[int] = 10
_LOOSE_PLURAL_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset({"keywords"})
_NON_SECRET_PLURAL_SCALARS: Final[frozenset[str]] = frozenset({"none", "null", "nil", "~", "true", "false"})
_FLOW_LIST_IDENTIFIER_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$"),
    re.compile(r"^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+$"),
)
_BENIGN_FLOW_LIST_WORDS: Final[frozenset[str]] = frozenset({"one", "two", "three", "alpha", "beta", "gamma", "foo", "bar", "baz"})
_SENSITIVE_ASSIGNMENT_KEY_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "api_key",
        "apikey",
        "apikeys",
        "password",
        "passwords",
        "passwd",
        "key",
        "keys",
        "credential",
        "credentials",
        "encryption",
        "signing",
        "private",
    },
)
_CREDENTIAL_ASSIGNMENT_KEY_EXACT: Final[frozenset[str]] = frozenset(
    {
        "key",
        "keys",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "credential",
        "credentials",
        "apikey",
        "database_url",
        "databaseurl",
    },
)
_CREDENTIAL_ASSIGNMENT_KEY_SUFFIXES: Final[tuple[str, ...]] = (
    "_key",
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_credential",
    "_credentials",
    "_keys",
    "_tokens",
    "_secrets",
    "_passwords",
    "_database_url",
)


def _normalize_assignment_key(key: str) -> str:
    return re.sub(r"[\s-]+", "_", key.strip().lower())


def _key_words(key: str) -> list[str]:
    split = _CAMEL_BOUNDARY_PATTERN.sub("_", key.strip("\"'"))
    return [part.lower() for part in re.split(r"[\s_-]+", split) if part]


def _is_sensitive_key_window(key: str) -> bool:
    normalized = _normalize_assignment_key(key)
    if normalized in _CREDENTIAL_ASSIGNMENT_KEY_EXACT:
        return True
    if normalized.endswith(_CREDENTIAL_ASSIGNMENT_KEY_SUFFIXES):
        return True
    if "_" not in normalized:
        return is_sensitive_key(normalized) or bool(set(_key_words(key)) & _SENSITIVE_ASSIGNMENT_KEY_TOKENS)
    parts = set(_key_words(key))
    if parts & _SENSITIVE_ASSIGNMENT_KEY_TOKENS:
        return True
    return {"database", "url"} <= parts


def _is_sensitive_assignment_key(key: str) -> bool:
    words = key.strip("\"'").split()
    return any(_is_sensitive_key_window(" ".join(words[start:])) for start in range(len(words)))


def _is_plural_sensitive_key(normalized_key: str) -> bool:
    return normalized_key in _PROSE_PLURAL_SENSITIVE_KEYS or normalized_key.endswith("s")


def _is_strict_plural_sensitive_key(normalized_key: str) -> bool:
    return normalized_key not in _LOOSE_PLURAL_SENSITIVE_KEYS


_SAFE_RULE_TARGET_PREFIX: Final[str] = ".farna-rules/"
_SAFE_GUIDANCE_TARGET_PREFIX: Final[str] = ".farna-guidance/"
_AGENTS_TARGET_PATH: Final[str] = "AGENTS.md"

_CAPABILITY_METHODS: Final[tuple[tuple[str, str], ...]] = (
    (CAPABILITY_RULES_COMPILE, "compile_rules"),
    (CAPABILITY_RULES_DIGEST_PIN, "pin_compiled_digest"),
    (CAPABILITY_RULES_DRIFT_DETECT, "detect_drift"),
    (CAPABILITY_RULES_PROJECT, "project_rules"),
)


class RulesProjectionAdapterError(RuntimeError):
    """Named fail-closed error for rules-projection adapter operations."""

    error_code: str = "rules_projection.adapter_error"


class RulesProjectionInputError(RulesProjectionAdapterError):
    """Raised when a rule source or compiled artefact is malformed."""

    error_code = "rules_projection.invalid_input"


class RulesProjectionUnsupportedStackError(RulesProjectionAdapterError):
    """Raised when a stack tuple is outside the supported Beta projection set."""

    error_code = "rules_projection.unsupported_stack"


class RulesProjectionCredentialError(RulesProjectionAdapterError):
    """Raised when rule material carries a credential-shaped value.

    The refusal names only the offending path(s); the credential value itself
    never appears in the error message.
    """

    error_code = "rules_projection.credential_detected"

    def __init__(self, *, paths: tuple[str, ...]) -> None:
        self.paths = tuple(_masked_text(path) for path in paths)
        rendered = ", ".join(self.paths) if self.paths else "<unknown>"
        super().__init__(f"rule material contains credential-shaped values and was refused; offending path(s): {rendered}")


class RulesProjectionIntegrityError(RulesProjectionAdapterError):
    """Raised when a compiled rule artefact does not match its content digest."""

    error_code = "rules_projection.artefact_integrity"


@dataclass(frozen=True, slots=True)
class RuleSourceFile:
    """One repository rule-source file and its text content."""

    path: str
    content: str


@dataclass(frozen=True, slots=True)
class RuleSource:
    """A deterministic, path-sorted rule-source snapshot."""

    files: tuple[RuleSourceFile, ...]

    @classmethod
    def from_mapping(cls, files: Mapping[str, str]) -> RuleSource:
        """Build a sorted rule source from a path-to-content mapping."""
        if not isinstance(files, Mapping):
            raise RulesProjectionInputError("rule source must be a mapping of source path to text content")
        entries: list[RuleSourceFile] = []
        seen_paths: set[str] = set()
        for raw_path, raw_content in files.items():
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise RulesProjectionInputError("rule source paths must be non-empty strings")
            path = raw_path.strip()
            if path in seen_paths:
                raise RulesProjectionInputError(f"rule source repeats path {_masked_text(path)!r}")
            if not isinstance(raw_content, str):
                raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} content must be text")
            seen_paths.add(path)
            entries.append(RuleSourceFile(path=path, content=raw_content))
        entries.sort(key=lambda entry: entry.path)
        return cls(files=tuple(entries))


@dataclass(frozen=True, slots=True)
class CompiledRuleDocument:
    """One rendered compiled rule document inside the read-only artefact."""

    source_path: str
    target_path: str
    kind: str
    document_id: str
    display_name: str
    content: str
    content_digest: str


@dataclass(frozen=True, slots=True)
class CompiledRuleArtefact:
    """The immutable compiled rule artefact produced from one rule source."""

    stack_tuple: str
    source_digest: str
    digest: str
    source_digests: tuple[tuple[str, str], ...]
    documents: tuple[CompiledRuleDocument, ...]


@dataclass(frozen=True, slots=True)
class PinnedRuleDigest:
    """The digest pin recorded for a compiled rule artefact."""

    stack_tuple: str
    artefact_digest: str
    source_digest: str


class DriftState(StrEnum):
    """The four named drift states between repository source and compiled artefact."""

    IN_SYNC = "in_sync"
    SOURCE_CHANGED = "source_changed"
    COMPILED_STALE = "compiled_stale"
    SOURCE_MISSING = "source_missing"


@dataclass(frozen=True, slots=True)
class DriftReport:
    """The named drift state and the compared digests."""

    state: DriftState
    source_digest: str | None
    compiled_digest: str | None
    detail: str


@dataclass(frozen=True, slots=True)
class ProjectedRuleFile:
    """One projected rule file, labelled reported detection-only data."""

    path: str
    content: str
    content_digest: str
    author: str
    provenance_class: str = ProvenanceClass.REPORTED.value
    detection_only: bool = True
    label: str = DETECTION_ONLY_LABEL


@dataclass(frozen=True, slots=True)
class ProjectedRules:
    """The projected workspace rule files and their detection-only records."""

    stack_tuple: str
    artefact_digest: str
    files: tuple[ProjectedRuleFile, ...]
    detection_only_outputs: tuple[DetectionOnlyOutput, ...]
    provenance_class: str = ProvenanceClass.REPORTED.value
    detection_only: bool = True
    label: str = DETECTION_ONLY_LABEL


@dataclass(frozen=True, slots=True)
class _DocumentSpec:
    source_path: str
    kind: str
    document_id: str
    display_name: str
    load: str | None
    body: str


def _digest_text(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _iter_sensitive_assignments(text: str) -> Iterator[tuple[str, re.Match[str]]]:
    position = 0
    while True:
        match = _SENSITIVE_ASSIGNMENT_PATTERN.search(text, position)
        if match is None:
            return
        key = match.group("key").strip("\"'")
        if _is_sensitive_assignment_key(key):
            yield key, match
        position = match.start() + 1


def _normalise_escaped_text(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        simple = match.group(4)
        if simple is not None:
            return simple
        hex_value = match.group(1) or match.group(2) or match.group(3)
        codepoint = int(hex_value, 16)
        if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            return match.group(0)
        return chr(codepoint)

    current = text
    for _ in range(_ESCAPE_DECODE_PASS_LIMIT):
        candidate = _UNICODE_ESCAPE_PATTERN.sub(_replace, current)
        candidate = html.unescape(candidate)
        candidate = unquote(candidate)
        if candidate == current:
            return current
        current = candidate
    return current


def _masked_text(text: str) -> str:
    decoded = _normalise_escaped_text(text)
    if decoded != text:
        text = decoded
    masked = mask_secret_values_in_text(text)
    for _key, match in _iter_sensitive_assignments(masked):
        return f"{masked[: match.start('value')]}{SENSITIVE_VALUE_MASK}"
    return masked


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _ensure_trailing_newline(text: str) -> str:
    stripped = text.strip()
    return f"{stripped}\n" if stripped else ""


def _source_digest(files: tuple[RuleSourceFile, ...]) -> tuple[tuple[tuple[str, str], ...], str]:
    pairs = tuple((file.path, _digest_text(file.content)) for file in sorted(files, key=lambda item: item.path))
    payload = [{"path": path, "digest": digest} for path, digest in pairs]
    return pairs, _digest_text(_canonical_json({"files": payload}))


def compiled_artefact_digest(artefact: CompiledRuleArtefact) -> str:
    payload = {
        "stack_tuple": artefact.stack_tuple,
        "source_digest": artefact.source_digest,
        "source_digests": [{"path": path, "digest": digest} for path, digest in artefact.source_digests],
        "documents": [
            {
                "source_path": document.source_path,
                "target_path": document.target_path,
                "kind": document.kind,
                "document_id": document.document_id,
                "display_name": document.display_name,
                "content": document.content,
                "content_digest": document.content_digest,
            }
            for document in artefact.documents
        ],
    }
    return _digest_text(_canonical_json(payload))


def _strip_benign_bearer_prose(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        cleaned = token.strip(".,;:()[]{}\"'`")
        if cleaned.lower() in _PLACEHOLDER_BEARER_VALUES or cleaned == SENSITIVE_VALUE_MASK:
            return f"BearerX {token}"
        if cleaned.startswith(("$", "{{")) or (cleaned.startswith("<") and cleaned.endswith(">")):
            return f"BearerX {token}"
        return match.group(0)

    neutralised = _TRAILING_BEARER_PATTERN.sub("BearerX", text)
    return _BEARER_PATTERN.sub(_replace, neutralised)


def _is_placeholder_assignment_value(value: str) -> bool:
    stripped = value.strip().strip("\"'`.,;:!?")
    if not stripped:
        return True
    if stripped.lower() in _PLACEHOLDER_BEARER_VALUES:
        return True
    if stripped == SENSITIVE_VALUE_MASK:
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    return stripped.startswith(("$", "{{"))


def _looks_like_assignment_secret(value: str) -> bool:
    raw = value.strip().strip("\"'`")
    if raw in {"|", ">", "|-", ">-", "|+", ">+"} or raw.endswith(":"):
        return True
    stripped = raw.strip(".,;:!?")
    if not stripped or " " in stripped:
        return False
    if any(character.isdigit() for character in stripped):
        return True
    if any(character in "_-./+=" for character in stripped):
        return True
    return len(stripped) >= 16


def _flow_list_element_is_secret(element: str) -> bool:
    raw = element.strip().strip("\"'`")
    if not raw or _is_placeholder_assignment_value(raw) or raw.lower() in _NON_SECRET_PLURAL_SCALARS:
        return False
    if mask_secret_values_in_text(raw) != raw:
        return True
    if any(pattern.fullmatch(raw) for pattern in _FLOW_LIST_IDENTIFIER_PATTERNS):
        return False
    if any(character.isdigit() for character in raw):
        return True
    if any(character in "_-./+=" for character in raw):
        return True
    return raw.lower() not in _BENIGN_FLOW_LIST_WORDS


def _flow_list_is_secret(text: str, match: re.Match[str]) -> bool:
    start = match.start("value")
    line_end = text.find("\n", start)
    fallback_end = len(text) if line_end == -1 else line_end
    close = text.find("]", start)
    segment = text[start : close + 1] if close != -1 else text[start:fallback_end]
    inner = segment.strip().removeprefix("[").removesuffix("]")
    return any(_flow_list_element_is_secret(element) for element in inner.split(","))


def _is_obvious_secret(value: str) -> bool:
    return _looks_like_assignment_secret(value)


def _is_non_strict_or_object(raw: str, strict: bool) -> bool:
    return not strict or raw.startswith("{")


def _is_quoted_string(raw: str) -> bool:
    return len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'"


def _strip_quotes_and_punct(raw: str) -> str:
    return raw.strip("\"'").strip(".,;:!?").strip("\"'")


def _is_empty_or_plural_scalar(stripped: str) -> bool:
    return not stripped or " " in stripped or stripped.lower() in _NON_SECRET_PLURAL_SCALARS


def _prose_context_indicates_secret(remainder: str) -> bool:
    return re.match(r"(?i)^(?:in|for)\s+(?:the\s+)?(?:config|configuration|prod|production|client|auth)\b", remainder) is not None


def _remainder_is_empty_or_comment(remainder: str) -> bool:
    return not remainder or remainder.startswith("#")


def _plural_assignment_is_secret(text: str, match: re.Match[str], *, strict: bool, allow_prose: bool) -> bool:
    value = match.group("value")
    raw = value.strip()

    start = match.start("value")
    if start < len(text) and text[start] == "[":
        return _flow_list_is_secret(text, match)

    if _is_obvious_secret(value):
        return True
    if _is_non_strict_or_object(raw, strict):
        return False

    quoted = _is_quoted_string(raw)
    stripped = _strip_quotes_and_punct(raw)

    if _is_empty_or_plural_scalar(stripped):
        return False
    if quoted:
        return True
    if not allow_prose:
        return True

    line_end = text.find("\n", match.end())
    remainder = text[match.end() : len(text) if line_end == -1 else line_end].strip()

    if _prose_context_indicates_secret(remainder):
        return True
    return _remainder_is_empty_or_comment(remainder)


def _key_has_assignment_tail(key: str) -> bool:
    words = key.split()
    return bool(words) and words[-1].lower() in _ASSIGNMENT_TAIL_WORDS


def _has_minimum_prose_words(words: list[str]) -> bool:
    if len(words) < 2:
        return False
    if not words:
        return False
    return all(word.isalpha() for word in words)


def _last_word_is_prose_tail(words: list[str]) -> bool:
    return words[-1].lower() not in _NON_PROSE_KEY_TAIL_WORDS


def _last_word_has_no_sensitive_tokens(words: list[str]) -> bool:
    return not (set(_key_words(words[-1])) & _SENSITIVE_ASSIGNMENT_KEY_TOKENS)


def _raw_value_is_valid_prose(raw: str) -> bool:
    return bool(raw) and len(raw) <= _PROSE_KEY_VALUE_LIMIT


def _raw_value_has_mixed_alnum(raw: str) -> bool:
    has_digit = any(character.isdigit() for character in raw)
    if not has_digit:
        return False
    return any(not character.isalnum() for character in raw)


def _raw_value_is_alnum_with_digits(raw: str) -> bool:
    has_digit = any(character.isdigit() for character in raw)
    if not has_digit:
        return False
    if not raw:
        return False
    return all(character.isalnum() for character in raw)


def _raw_value_not_secret(raw: str) -> bool:
    return mask_secret_values_in_text(raw) == raw


def _remainder_is_prose_context(text: str, match: re.Match[str]) -> bool:
    line_end = text.find("\n", match.end())
    remainder = text[match.end() : len(text) if line_end == -1 else line_end].strip()
    return bool(remainder) and not remainder.startswith("#")


def _is_prose_key_phrase(key: str, text: str, match: re.Match[str]) -> bool:
    words = key.split()
    if not _has_minimum_prose_words(words):
        return False
    if not _last_word_is_prose_tail(words):
        return False
    if not _last_word_has_no_sensitive_tokens(words):
        return False

    value = match.group("value")
    raw = value.strip().strip("\"'`")

    if not _raw_value_is_valid_prose(raw):
        return False
    if _raw_value_is_alnum_with_digits(raw):
        return False
    if _raw_value_has_mixed_alnum(raw):
        return True
    if not _raw_value_not_secret(raw):
        return False

    return _remainder_is_prose_context(text, match)


def _has_sensitive_assignment(text: str) -> bool:
    for key, match in _iter_sensitive_assignments(text):
        normalized_key = _normalize_assignment_key(key)
        value = match.group("value")
        if _is_placeholder_assignment_value(value) or _is_placeholder_assignment_value(_normalise_escaped_text(value)):
            continue
        if " " in key and _is_prose_key_phrase(key, text, match):
            continue
        if _is_plural_sensitive_key(normalized_key):
            if _plural_assignment_is_secret(
                text,
                match,
                strict=_is_strict_plural_sensitive_key(normalized_key),
                allow_prose=not _key_has_assignment_tail(key),
            ):
                return True
            continue
        return True
    return False


def _has_credential(text: str) -> bool:
    normalised = _normalise_escaped_text(text)
    candidates = (text, normalised) if normalised != text else (text,)
    for candidate in candidates:
        scrubbed = _PLACEHOLDER_CONNECTION_PATTERN.sub("placeholder-connection", candidate)
        scrubbed = _strip_benign_bearer_prose(scrubbed)
        if mask_secret_values_in_text(scrubbed) != scrubbed or _has_sensitive_assignment(candidate):
            return True
    return False


def _credential_in_value(value: Any) -> bool:
    if isinstance(value, str):
        return _has_credential(value)
    if isinstance(value, Mapping):
        return any(_credential_in_value(item) for item in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_credential_in_value(item) for item in value)
    return False


def _credential_paths_from_files(files: Iterable[RuleSourceFile]) -> tuple[str, ...]:
    return tuple(file.path for file in files if _has_credential(file.path) or _has_credential(file.content))


def _credential_paths_from_artefact(artefact: CompiledRuleArtefact) -> tuple[str, ...]:
    offending: list[str] = []
    top_level = (
        ("stack_tuple", artefact.stack_tuple),
        ("source_digest", artefact.source_digest),
        ("digest", artefact.digest),
    )
    for field_name, value in top_level:
        if _has_credential(value):
            offending.append(f"compiled-rule-artefact:{field_name}")
    for path, digest in artefact.source_digests:
        if _has_credential(path) or _has_credential(digest):
            offending.append(path)
    for document in artefact.documents:
        metadata = (
            document.source_path,
            document.target_path,
            document.kind,
            document.document_id,
            document.display_name,
            document.content,
            document.content_digest,
        )
        if any(_has_credential(field) for field in metadata):
            offending.append(document.target_path)
    return tuple(offending)


def _is_safe_document_id(value: str) -> bool:
    return _SAFE_DOCUMENT_ID_PATTERN.fullmatch(value) is not None


def _is_safe_compiled_target(path: str) -> bool:
    if path == _AGENTS_TARGET_PATH:
        return True
    for prefix in (_SAFE_RULE_TARGET_PREFIX, _SAFE_GUIDANCE_TARGET_PREFIX):
        if path.startswith(prefix) and path.endswith(".md"):
            return _is_safe_document_id(path[len(prefix) : -3])
    return False


def _validate_projected_paths(artefact: CompiledRuleArtefact) -> None:
    targets = [document.target_path for document in artefact.documents]
    if len(targets) != len(set(targets)):
        raise RulesProjectionInputError("compiled rule artefact contains duplicate projected target paths")
    for document in artefact.documents:
        if not _is_safe_compiled_target(document.target_path):
            raise RulesProjectionInputError(
                f"compiled rule document target path {_masked_text(document.target_path)!r} is outside the projected workspace rule paths",
            )


def _coerce_rule_source(source: RuleSource | Mapping[str, str]) -> RuleSource:
    if isinstance(source, RuleSource):
        return source
    if isinstance(source, Mapping):
        return RuleSource.from_mapping(source)
    raise RulesProjectionInputError("rule source must be a RuleSource or a path-to-content mapping")


def _coerce_artefact(value: CompiledRuleArtefact | Mapping[str, Any]) -> CompiledRuleArtefact:
    if isinstance(value, CompiledRuleArtefact):
        return value
    if isinstance(value, Mapping):
        return compiled_artefact_from_dict(value)
    raise RulesProjectionInputError("rules projection requires a compiled rule artefact")


def _artefact_integrity_problem(artefact: CompiledRuleArtefact) -> str | None:
    expected = compiled_artefact_digest(artefact)
    if artefact.digest != expected:
        return f"compiled rule artefact digest {_masked_text(artefact.digest)!r} does not match its content digest {expected!r}"
    for document in artefact.documents:
        expected_content_digest = _digest_text(document.content)
        if document.content_digest != expected_content_digest:
            return f"compiled rule document {_masked_text(document.target_path)!r} content digest does not match its content"
    return None


def _validate_artefact_integrity(artefact: CompiledRuleArtefact) -> None:
    problem = _artefact_integrity_problem(artefact)
    if problem is not None:
        raise RulesProjectionIntegrityError(problem)


def _parse_frontmatter(path: str, content: str) -> tuple[dict[str, Any], str]:
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].strip() != _FRONTMATTER_DELIMITER:
        raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} is missing YAML frontmatter")
    closing_index: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() == _FRONTMATTER_DELIMITER:
            closing_index = index
            break
    if closing_index is None:
        raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} has unterminated YAML frontmatter")
    raw_frontmatter = "".join(lines[1:closing_index])
    body = "".join(lines[closing_index + 1 :])
    try:
        parsed = yaml.safe_load(raw_frontmatter)
    except yaml.YAMLError as exc:
        raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} frontmatter is not valid YAML ({type(exc).__name__})") from None
    if not isinstance(parsed, Mapping):
        raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} frontmatter must be a mapping")
    return {str(key): value for key, value in parsed.items()}, body


def _frontmatter_text(data: Mapping[str, Any], key: str, path: str, *, required: bool = True) -> str:
    raw = data.get(key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if not required and raw is None:
        return ""
    raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} frontmatter must record a non-empty {key!r}")


def _document_spec(file: RuleSourceFile) -> _DocumentSpec | None:
    path = file.path
    if path.startswith(_RULE_SOURCE_DIR) and path.endswith(".md"):
        expected_kind = "rule"
    elif path.startswith(_GUIDANCE_SOURCE_DIR) and path.endswith(".md"):
        expected_kind = "guidance"
    else:
        return None
    data, body = _parse_frontmatter(path, file.content)
    if _credential_in_value(data):
        raise RulesProjectionCredentialError(paths=(path,))
    kind = _frontmatter_text(data, "kind", path)
    if kind != expected_kind:
        raise RulesProjectionInputError(f"rule source {_masked_text(path)!r} must declare kind {expected_kind!r}, got {_masked_text(kind)!r}")
    document_id = _frontmatter_text(data, "id", path)
    if not _is_safe_document_id(document_id):
        raise RulesProjectionInputError(
            f"rule source {_masked_text(path)!r} id must contain only letters, digits, dots, underscores and dashes",
        )
    display_name = _frontmatter_text(data, "displayName", path, required=False) or document_id
    load: str | None = None
    if kind == "guidance":
        load = _frontmatter_text(data, "load", path, required=False) or "always"
        if load not in _GUIDANCE_LOAD_VALUES:
            raise RulesProjectionInputError(
                f"guidance source {_masked_text(path)!r} load must be one of: {', '.join(sorted(_GUIDANCE_LOAD_VALUES))}",
            )
    return _DocumentSpec(
        source_path=path,
        kind=kind,
        document_id=document_id,
        display_name=display_name,
        load=load,
        body=body.strip(),
    )


def _document_specs(source: RuleSource) -> tuple[_DocumentSpec, ...]:
    specs = [spec for file in source.files if (spec := _document_spec(file)) is not None]
    if not specs:
        raise RulesProjectionInputError("rule source contains no rule or guidance documents")
    return tuple(specs)


def _standalone_document(spec: _DocumentSpec) -> CompiledRuleDocument:
    target_path = f"{_SAFE_RULE_TARGET_PREFIX}{spec.document_id}.md" if spec.kind == "rule" else f"{_SAFE_GUIDANCE_TARGET_PREFIX}{spec.document_id}.md"
    content = _ensure_trailing_newline(spec.body)
    return CompiledRuleDocument(
        source_path=spec.source_path,
        target_path=target_path,
        kind=spec.kind,
        document_id=spec.document_id,
        display_name=spec.display_name,
        content=content,
        content_digest=_digest_text(content),
    )


def _agents_document(specs: list[_DocumentSpec]) -> CompiledRuleDocument:
    ordered = sorted(specs, key=lambda item: item.document_id)
    content = "\n".join(f"<!-- farna-guidance:{spec.document_id} -->\n{spec.body}\n" for spec in ordered)
    return CompiledRuleDocument(
        source_path=",".join(spec.source_path for spec in ordered),
        target_path=_AGENTS_TARGET_PATH,
        kind="guidance",
        document_id="agents",
        display_name=_AGENTS_TARGET_PATH,
        content=content,
        content_digest=_digest_text(content),
    )


def _find_duplicate(items: list[str]) -> str | None:
    seen: set[str] = set()
    for item in items:
        if item in seen:
            return item
        seen.add(item)
    return None


def _build_standalone_documents(specs: tuple[_DocumentSpec, ...]) -> list[CompiledRuleDocument]:
    return [_standalone_document(spec) for spec in specs if not (spec.kind == "guidance" and spec.load == "always")]


def _build_always_guidance_document(specs: tuple[_DocumentSpec, ...]) -> CompiledRuleDocument | None:
    always_guidance = [spec for spec in specs if spec.kind == "guidance" and spec.load == "always"]
    if not always_guidance:
        return None
    guidance_ids = [spec.document_id for spec in always_guidance]
    duplicate_id = _find_duplicate(guidance_ids)
    if duplicate_id is not None:
        raise RulesProjectionInputError(f"rule source declares duplicate always-guidance id {_masked_text(duplicate_id)!r}")
    return _agents_document(always_guidance)


def _render_documents(specs: tuple[_DocumentSpec, ...]) -> tuple[CompiledRuleDocument, ...]:
    standalone = _build_standalone_documents(specs)
    duplicate_target = _find_duplicate([doc.target_path for doc in standalone])
    if duplicate_target is not None:
        raise RulesProjectionInputError(f"rule source declares duplicate target path {_masked_text(duplicate_target)!r}")
    documents = list(standalone)
    agents_doc = _build_always_guidance_document(specs)
    if agents_doc is not None:
        documents.append(agents_doc)
    documents.sort(key=lambda document: document.target_path)
    return tuple(documents)


def _require_str(payload: Mapping[str, Any], key: str, *, context: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RulesProjectionInputError(f"{context} must record a non-empty {key!r}")
    return value


def _require_text(payload: Mapping[str, Any], key: str, *, context: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise RulesProjectionInputError(f"{context} must record a text {key!r}")
    return value


def _document_to_dict(document: CompiledRuleDocument) -> dict[str, Any]:
    return {
        "source_path": document.source_path,
        "target_path": document.target_path,
        "kind": document.kind,
        "document_id": document.document_id,
        "display_name": document.display_name,
        "content": document.content,
        "content_digest": document.content_digest,
    }


def _document_from_dict(raw: Any, index: int) -> CompiledRuleDocument:
    if not isinstance(raw, Mapping):
        raise RulesProjectionInputError(f"compiled rule document #{index + 1} must be a mapping")
    context = f"compiled rule document #{index + 1}"
    return CompiledRuleDocument(
        source_path=_require_str(raw, "source_path", context=context),
        target_path=_require_str(raw, "target_path", context=context),
        kind=_require_str(raw, "kind", context=context),
        document_id=_require_str(raw, "document_id", context=context),
        display_name=_require_str(raw, "display_name", context=context),
        content=_require_text(raw, "content", context=context),
        content_digest=_require_str(raw, "content_digest", context=context),
    )


def compiled_artefact_to_dict(artefact: CompiledRuleArtefact) -> dict[str, Any]:
    """Serialise a compiled rule artefact to a deterministic JSON-compatible mapping."""
    credential_paths = _credential_paths_from_artefact(artefact)
    if credential_paths:
        raise RulesProjectionCredentialError(paths=credential_paths)
    return {
        "stack_tuple": artefact.stack_tuple,
        "source_digest": artefact.source_digest,
        "digest": artefact.digest,
        "source_digests": [{"path": path, "digest": digest} for path, digest in artefact.source_digests],
        "documents": [_document_to_dict(document) for document in artefact.documents],
    }


def compiled_artefact_from_dict(payload: Mapping[str, Any]) -> CompiledRuleArtefact:
    """Load a compiled rule artefact from its serialised mapping shape."""
    raw_documents = payload.get("documents")
    if not isinstance(raw_documents, list):
        raise RulesProjectionInputError("compiled rule artefact must record a documents list")
    raw_source_digests = payload.get("source_digests")
    if not isinstance(raw_source_digests, list):
        raise RulesProjectionInputError("compiled rule artefact must record a source_digests list")
    source_digests: list[tuple[str, str]] = []
    for index, entry in enumerate(raw_source_digests):
        if not isinstance(entry, Mapping):
            raise RulesProjectionInputError(f"compiled rule artefact source digest #{index + 1} must be a mapping")
        context = f"compiled rule artefact source digest #{index + 1}"
        source_digests.append((_require_str(entry, "path", context=context), _require_str(entry, "digest", context=context)))
    artefact = CompiledRuleArtefact(
        stack_tuple=_require_str(payload, "stack_tuple", context="compiled rule artefact"),
        source_digest=_require_str(payload, "source_digest", context="compiled rule artefact"),
        digest=_require_str(payload, "digest", context="compiled rule artefact"),
        source_digests=tuple(source_digests),
        documents=tuple(_document_from_dict(raw, index) for index, raw in enumerate(raw_documents)),
    )
    credential_paths = _credential_paths_from_artefact(artefact)
    if credential_paths:
        raise RulesProjectionCredentialError(paths=credential_paths)
    return artefact


def pinned_digest_to_dict(pinned: PinnedRuleDigest) -> dict[str, Any]:
    """Serialise a pinned rule digest."""
    return {
        "stack_tuple": pinned.stack_tuple,
        "artefact_digest": pinned.artefact_digest,
        "source_digest": pinned.source_digest,
    }


def drift_report_to_dict(report: DriftReport) -> dict[str, Any]:
    """Serialise a drift report."""
    return {
        "state": report.state.value,
        "source_digest": report.source_digest,
        "compiled_digest": report.compiled_digest,
        "detail": report.detail,
    }


def projected_rules_to_dict(projected: ProjectedRules) -> dict[str, Any]:
    """Serialise projected rule files and their detection-only records."""
    return {
        "stack_tuple": projected.stack_tuple,
        "artefact_digest": projected.artefact_digest,
        "provenance_class": projected.provenance_class,
        "detection_only": projected.detection_only,
        "label": projected.label,
        "files": [
            {
                "path": file.path,
                "content": file.content,
                "content_digest": file.content_digest,
                "author": file.author,
                "provenance_class": file.provenance_class,
                "detection_only": file.detection_only,
                "label": file.label,
            }
            for file in projected.files
        ],
        "detection_only_outputs": [output.model_dump(mode="json") for output in projected.detection_only_outputs],
    }


class RulesProjectionAdapter:
    """Adapts bootstrapper-style rule sources to the rules-projection port contract."""

    __all__ = ["manifest", "probe", "compile_rules", "pin_compiled_digest", "detect_drift", "project_rules"]  # noqa: RUF012 - closed capability name list

    def __init__(
        self,
        *,
        stack_tuple: str = RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
        adapter_identity: str = BETA_RULES_PROJECTION_BINDING,
        contract_version: str = RULES_PROJECTION_CONTRACT_VERSION,
        adapter_version: str = REFERENCE_ADAPTER_VERSION,
        adapter_digest: str | None = None,
        required_capabilities: Iterable[str] | None = None,
        optional_capabilities: Iterable[str] | None = None,
        degraded_modes: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        self._stack_tuple = stack_tuple
        self._adapter_identity = adapter_identity
        self._contract_version = contract_version
        self._adapter_version = adapter_version
        self._required_capabilities = tuple(sorted(RULES_PROJECTION_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities))
        self._optional_capabilities = tuple(sorted(RULES_PROJECTION_OPTIONAL_CAPABILITIES if optional_capabilities is None else optional_capabilities))
        self._adapter_digest = (
            adapter_digest
            if adapter_digest is not None
            else binding_adapter_digest(
                port=Port.RULES_PROJECTION,
                adapter_identifier=adapter_identity,
                adapter_version=adapter_version,
                contract_version=contract_version,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
            )
        )
        self._degraded_modes = tuple(dict(mode) for mode in (reference_degraded_modes(Port.RULES_PROJECTION) if degraded_modes is None else degraded_modes))

    @property
    def adapter_identity(self) -> str:
        """Stable adapter identifier for this binding."""
        return self._adapter_identity

    @property
    def stack_tuple(self) -> str:
        """The supported stack tuple this projection binding targets."""
        return self._stack_tuple

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this rules-projection binding."""
        payload = binding_manifest_payload(
            Port.RULES_PROJECTION,
            adapter_identifier=self._adapter_identity,
            adapter_version=self._adapter_version,
            adapter_digest=self._adapter_digest,
            required_capabilities=self._required_capabilities,
            optional_capabilities=self._optional_capabilities,
            contract_version=self._contract_version,
            degraded_modes=self._degraded_modes,
            credential_name=None,
        )
        return load_capability_manifest(payload)

    def probe(self) -> CapabilityProbeResult:
        """Observe the rules-projection capabilities this adapter actually provides."""
        if self._stack_tuple not in RULES_PROJECTION_SUPPORTED_STACK_TUPLES:
            supported = ", ".join(sorted(RULES_PROJECTION_SUPPORTED_STACK_TUPLES))
            return CapabilityProbeResult(
                port=RULES_PROJECTION_PORT,
                contract_version=self._contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail=f"rules projection supports only {supported}; stack tuple {_masked_text(self._stack_tuple)!r} is not supported",
            )
        supported_capabilities = self.manifest().supported_capabilities
        observed = frozenset(capability for capability, method_name in _CAPABILITY_METHODS if capability in supported_capabilities and callable(getattr(self, method_name, None)))
        succeeded = bool(observed)
        detail = "" if succeeded else "rules projection adapter exposes no supported capability method"
        return CapabilityProbeResult(
            port=RULES_PROJECTION_PORT,
            contract_version=self._contract_version,
            observed_capabilities=observed,
            succeeded=succeeded,
            detail=detail,
        )

    def _resolve_stack_tuple(self, stack_tuple: str | None) -> str:
        if _has_credential(self._stack_tuple):
            raise RulesProjectionCredentialError(paths=("stack_tuple",))
        if self._stack_tuple not in RULES_PROJECTION_SUPPORTED_STACK_TUPLES:
            supported = ", ".join(sorted(RULES_PROJECTION_SUPPORTED_STACK_TUPLES))
            raise RulesProjectionUnsupportedStackError(
                f"rules projection does not support stack tuple {_masked_text(self._stack_tuple)!r}; supported stack tuples: {supported}",
            )
        resolved = self._stack_tuple if stack_tuple is None else stack_tuple
        if _has_credential(resolved):
            raise RulesProjectionCredentialError(paths=("stack_tuple",))
        if resolved not in RULES_PROJECTION_SUPPORTED_STACK_TUPLES:
            supported = ", ".join(sorted(RULES_PROJECTION_SUPPORTED_STACK_TUPLES))
            raise RulesProjectionUnsupportedStackError(
                f"rules projection does not support stack tuple {_masked_text(resolved)!r}; supported stack tuples: {supported}",
            )
        return resolved

    def compile_rules(
        self,
        source: RuleSource | Mapping[str, str],
        *,
        stack_tuple: str | None = None,
    ) -> CompiledRuleArtefact:
        """Compile rule sources into a read-only compiled rule artefact."""
        normalized = _coerce_rule_source(source)
        credential_paths = _credential_paths_from_files(normalized.files)
        if credential_paths:
            raise RulesProjectionCredentialError(paths=credential_paths)
        resolved_stack = self._resolve_stack_tuple(stack_tuple)
        if not normalized.files:
            raise RulesProjectionInputError("rule source is empty")
        documents = _render_documents(_document_specs(normalized))
        source_digests, source_digest = _source_digest(normalized.files)
        artefact = CompiledRuleArtefact(
            stack_tuple=resolved_stack,
            source_digest=source_digest,
            digest="",
            source_digests=source_digests,
            documents=documents,
        )
        return replace(artefact, digest=compiled_artefact_digest(artefact))

    def pin_compiled_digest(self, artefact: CompiledRuleArtefact | Mapping[str, Any]) -> PinnedRuleDigest:
        """Pin the canonical digest of a compiled rule artefact."""
        resolved = _coerce_artefact(artefact)
        credential_paths = _credential_paths_from_artefact(resolved)
        if credential_paths:
            raise RulesProjectionCredentialError(paths=credential_paths)
        self._resolve_stack_tuple(resolved.stack_tuple)
        _validate_artefact_integrity(resolved)
        return PinnedRuleDigest(
            stack_tuple=resolved.stack_tuple,
            artefact_digest=resolved.digest,
            source_digest=resolved.source_digest,
        )

    def _resolve_and_validate_compiled(self, compiled: CompiledRuleArtefact | Mapping[str, Any] | None) -> CompiledRuleArtefact | None:
        if compiled is None:
            return None
        resolved = _coerce_artefact(compiled)
        credential_paths = _credential_paths_from_artefact(resolved)
        if credential_paths:
            raise RulesProjectionCredentialError(paths=credential_paths)
        return resolved

    def _check_stack_tuple_match(self, resolved_compiled: CompiledRuleArtefact, resolved_stack: str) -> None:
        if resolved_compiled.stack_tuple != resolved_stack:
            raise RulesProjectionUnsupportedStackError(
                f"compiled rule artefact targets stack tuple {_masked_text(resolved_compiled.stack_tuple)!r}; this drift check supports {_masked_text(resolved_stack)!r}",
            )

    def _source_missing_report(self, resolved_compiled: CompiledRuleArtefact | None) -> DriftReport:
        return DriftReport(
            state=DriftState.SOURCE_MISSING,
            source_digest=None,
            compiled_digest=resolved_compiled.digest if resolved_compiled is not None else None,
            detail="no rule source is present",
        )

    def _compile_fresh(self, source: RuleSource | Mapping[str, str]) -> CompiledRuleArtefact:
        normalized = _coerce_rule_source(source)
        if not normalized.files:
            raise RulesProjectionInputError("rule source is empty")
        return self.compile_rules(normalized)

    def _no_compiled_artefact_report(self, fresh: CompiledRuleArtefact) -> DriftReport:
        return DriftReport(
            state=DriftState.COMPILED_STALE,
            source_digest=fresh.source_digest,
            compiled_digest=None,
            detail="no compiled rule artefact is present",
        )

    def _integrity_problem_report(self, fresh: CompiledRuleArtefact, resolved: CompiledRuleArtefact) -> DriftReport | None:
        integrity_problem = _artefact_integrity_problem(resolved)
        if integrity_problem is None:
            return None
        return DriftReport(
            state=DriftState.COMPILED_STALE,
            source_digest=fresh.source_digest,
            compiled_digest=resolved.digest,
            detail=integrity_problem,
        )

    def _source_changed_report(self, fresh: CompiledRuleArtefact, resolved: CompiledRuleArtefact) -> DriftReport | None:
        if resolved.source_digest == fresh.source_digest:
            return None
        return DriftReport(
            state=DriftState.SOURCE_CHANGED,
            source_digest=fresh.source_digest,
            compiled_digest=resolved.digest,
            detail="repository rule source changed since the compiled rule artefact was produced",
        )

    def _pinned_digest_mismatch_report(self, fresh: CompiledRuleArtefact, resolved: CompiledRuleArtefact, pinned_digest: str | None) -> DriftReport | None:
        if pinned_digest is None or pinned_digest == resolved.digest:
            return None
        return DriftReport(
            state=DriftState.COMPILED_STALE,
            source_digest=fresh.source_digest,
            compiled_digest=resolved.digest,
            detail="compiled rule artefact does not match its pinned digest",
        )

    def _stale_artefact_report(self, fresh: CompiledRuleArtefact, resolved: CompiledRuleArtefact) -> DriftReport | None:
        if resolved.digest == fresh.digest:
            return None
        return DriftReport(
            state=DriftState.COMPILED_STALE,
            source_digest=fresh.source_digest,
            compiled_digest=resolved.digest,
            detail="compiled rule artefact is stale relative to its source",
        )

    def _in_sync_report(self, fresh: CompiledRuleArtefact, resolved: CompiledRuleArtefact) -> DriftReport:
        return DriftReport(
            state=DriftState.IN_SYNC,
            source_digest=fresh.source_digest,
            compiled_digest=resolved.digest,
            detail="repository rule source and compiled rule artefact are in sync",
        )

    def detect_drift(
        self,
        source: RuleSource | Mapping[str, str] | None,
        compiled: CompiledRuleArtefact | Mapping[str, Any] | None,
        *,
        pinned_digest: str | None = None,
    ) -> DriftReport:
        """Report the named drift state between repository source and compiled artefact."""
        resolved_compiled = self._resolve_and_validate_compiled(compiled)
        resolved_stack = self._resolve_stack_tuple(None)
        if resolved_compiled is not None:
            self._check_stack_tuple_match(resolved_compiled, resolved_stack)

        if source is None:
            return self._source_missing_report(resolved_compiled)

        normalized = _coerce_rule_source(source)
        if not normalized.files:
            return self._source_missing_report(resolved_compiled)

        fresh = self._compile_fresh(source)

        if resolved_compiled is None:
            return self._no_compiled_artefact_report(fresh)

        resolved = resolved_compiled

        checks: tuple[Callable[[], DriftReport | None], ...] = (
            lambda: self._integrity_problem_report(fresh, resolved),
            lambda: self._source_changed_report(fresh, resolved),
            lambda: self._pinned_digest_mismatch_report(fresh, resolved, pinned_digest),
            lambda: self._stale_artefact_report(fresh, resolved),
        )
        for check in checks:
            report = check()
            if report is not None:
                return report

        return self._in_sync_report(fresh, resolved)

    def project_rules(
        self,
        artefact: CompiledRuleArtefact | Mapping[str, Any],
        *,
        stack_tuple: str | None = None,
    ) -> ProjectedRules:
        """Project compiled rule documents into reported detection-only workspace files."""
        resolved = _coerce_artefact(artefact)
        credential_paths = _credential_paths_from_artefact(resolved)
        if credential_paths:
            raise RulesProjectionCredentialError(paths=credential_paths)
        resolved_stack = self._resolve_stack_tuple(stack_tuple)
        if resolved.stack_tuple != resolved_stack:
            raise RulesProjectionUnsupportedStackError(
                f"compiled rule artefact targets stack tuple {_masked_text(resolved.stack_tuple)!r}; this projection supports {_masked_text(resolved_stack)!r}",
            )
        _validate_projected_paths(resolved)
        _validate_artefact_integrity(resolved)
        files = tuple(
            ProjectedRuleFile(
                path=document.target_path,
                content=document.content,
                content_digest=document.content_digest,
                author=self._adapter_identity,
            )
            for document in resolved.documents
        )
        outputs = tuple(
            record_projected_rule_output(
                rule_path=f"projected-rule:{file.content_digest}",
                output={
                    "stack_tuple": resolved_stack,
                    "artefact_digest": resolved.digest,
                    "content_digest": file.content_digest,
                    "provenance_class": file.provenance_class,
                },
                author=self._adapter_identity,
                summary="Projected rule file recorded as reported detection-only data.",
            )
            for file in files
        )
        return ProjectedRules(
            stack_tuple=resolved_stack,
            artefact_digest=resolved.digest,
            files=files,
            detection_only_outputs=outputs,
        )


__all__ = [
    "RULES_PROJECTION_CONTRACT_VERSION",
    "RULES_PROJECTION_PORT",
    "RULES_PROJECTION_SUPPORTED_STACK_TUPLES",
    "CompiledRuleArtefact",
    "CompiledRuleDocument",
    "DriftReport",
    "DriftState",
    "PinnedRuleDigest",
    "ProjectedRuleFile",
    "ProjectedRules",
    "RuleSource",
    "RuleSourceFile",
    "RulesProjectionAdapter",
    "RulesProjectionAdapterError",
    "RulesProjectionCredentialError",
    "RulesProjectionInputError",
    "RulesProjectionIntegrityError",
    "RulesProjectionUnsupportedStackError",
    "compiled_artefact_digest",
    "compiled_artefact_from_dict",
    "compiled_artefact_to_dict",
    "drift_report_to_dict",
    "pinned_digest_to_dict",
    "projected_rules_to_dict",
]
