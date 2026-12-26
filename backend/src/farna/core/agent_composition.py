"""Farna Agents composition resolver.

Resolves one harness agent version plus its single-parent ``extends`` chain into
a flattened composition: role and guidance snippets, text files, MCP server
references, secret references, permission categories, required capabilities,
harness, model class and per-item provenance.  Snippet additions are ordered by
ordinal after inherited entries, and explicit ``append`` operations are placed
after same-version ``include`` additions.  The resolver is pure: it reads
explicit version inputs and returns deterministic values without touching the
database.  Every failure raises :class:`AgentCompositionError` with a stable
machine-readable ``code``.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from farna.core.secret_patterns import SECRET_VALUE_PATTERNS, SECRET_VALUE_REDACT_CHAR_CAP
from farna.core.secrets_backend.references import CredentialReferenceError, parse_secret_ref
from farna.db.models.snapshot_agent_pin import CAPABILITY_TOKEN_RE
from farna.db.models.snapshot_agent_pin import HARNESS_TARGETS as HARNESS_TARGETS  # noqa: PLC0414 - explicit re-export
from farna.db.runner_binding_constraints import BindingValidationError, validate_target_env_var

AGENT_KINDS: tuple[str, ...] = ("inline_llm", "harness")
AGENT_VERSION_STATUSES: tuple[str, ...] = ("draft", "published", "archived")
SNIPPET_KINDS: tuple[str, ...] = ("role", "guidance")
SNIPPET_MODES: tuple[str, ...] = ("include", "override", "append", "remove")
FILE_MODES: tuple[str, ...] = ("include", "override", "remove")
MCP_MODES: tuple[str, ...] = ("include", "repin", "remove")
SECRET_REF_MODES: tuple[str, ...] = ("include", "override", "remove")
MAX_EXTENDS_DEPTH = 8
PERMISSION_CATEGORIES: tuple[str, ...] = ("read", "write", "edit", "shell", "network", "mcp", "task")
PERMISSION_KEYS: tuple[str, ...] = (*PERMISSION_CATEGORIES, "*")
PERMISSION_VALUES: tuple[str, ...] = ("allow", "ask", "deny")
PERMISSION_RANK: Mapping[str, int] = {"allow": 1, "ask": 2, "deny": 3}
MCP_TRANSPORTS: tuple[str, ...] = ("stdio", "http")
MAX_RESOURCE_FILES = 512
MAX_FILE_BYTES = 512 * 1024
MAX_SNIPPET_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_PATH_LENGTH = 512
GUIDANCE_SCOPE_MAX_LENGTH = 512
GUIDANCE_ALWAYS_MAX_BYTES = 20 * 1024
MCP_COMMAND_MAX_LENGTH = 2048
MCP_ARG_MAX_LENGTH = 2048
MCP_ARGS_MAX_COUNT = 64
SECRET_REF_PREFIX = "secretref://"

ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
CAPABILITY_RE = CAPABILITY_TOKEN_RE
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SECRET_TEMPLATE_RE = re.compile(r"^\{\{\s*secrets\.([A-Za-z0-9_.:-]+)\s*\}\}$")


class AgentCompositionError(ValueError):
    """Typed fail-closed failure raised by the agent composition resolver."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class AgentIdentity:
    """Bundle identity for the agent version being resolved or previewed."""

    agent_id: str
    agent_version_id: str
    persona_id: str
    display_name: str
    purpose: str


@dataclass(frozen=True)
class SnippetVersionInput:
    """One exact snippet version referenced by a snippet operation."""

    id: str
    snippet_id: str
    slug: str
    kind: str
    version_no: int
    body: str
    body_sha256: str | None = None
    name: str | None = None
    config_json: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class SnippetOperation:
    """Explicit child operation against inherited snippets by stable target key."""

    mode: str
    target_key: str
    snippet_version_id: str | None = None
    ordinal: int = 0


@dataclass(frozen=True)
class FileOperation:
    """Explicit child operation against inherited files by logical path."""

    path: str
    mode: str = "include"
    content: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class McpServerInput:
    """Approved MCP server metadata pinned into the resolved composition."""

    mcp_server_id: str
    bundle_id: str
    transport: str
    approval_status: str
    observed_tools_hash: str | None
    command: str | None = None
    endpoint: str | None = None
    args: tuple[str, ...] = ()
    env_refs: Mapping[str, str] | None = None
    header_refs: Mapping[str, str] | None = None


@dataclass(frozen=True)
class McpOperation:
    """Explicit child operation against inherited MCP servers by server id."""

    mode: str
    mcp_server_id: str
    server: McpServerInput | None = None
    tools_hash: str | None = None
    allowed_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class SecretRefOperation:
    """Explicit child operation against inherited secret references by env key."""

    mode: str
    env_var: str
    secret_key: str | None = None
    purpose: str | None = None


@dataclass(frozen=True)
class AgentVersionInput:
    """One agent version's metadata and local composition operations."""

    id: str
    agent_id: str
    organisation_id: str
    version_no: int
    status: str
    kind: str
    parent_version_id: str | None = None
    harness: str | None = None
    model_class: str | None = None
    snippets: tuple[SnippetOperation, ...] = ()
    files: tuple[FileOperation, ...] = ()
    mcp_servers: tuple[McpOperation, ...] = ()
    secret_refs: tuple[SecretRefOperation, ...] = ()
    permissions: Mapping[str, str | None] | None = None
    required_environment_capabilities: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedSnippet:
    """Resolved role or guidance snippet entry with provenance."""

    target_key: str
    snippet_id: str
    snippet_version_id: str
    slug: str
    kind: str
    body: str
    body_sha256: str
    config_json: Mapping[str, Any]
    name: str | None
    version_id: str
    origin: str


@dataclass(frozen=True)
class ResolvedFile:
    """Resolved text file entry with provenance."""

    path: str
    content: str
    sha256: str
    version_id: str
    origin: str


@dataclass(frozen=True)
class ResolvedMcpServer:
    """Resolved approved MCP server reference with pinned tools hash."""

    mcp_server_id: str
    bundle_id: str
    transport: str
    tools_hash: str
    allowed_tools: tuple[str, ...]
    command: str | None
    endpoint: str | None
    args: tuple[str, ...]
    env_refs: Mapping[str, str]
    header_refs: Mapping[str, str]
    version_id: str
    origin: str


@dataclass(frozen=True)
class ResolvedSecretRef:
    """Resolved reference-only secret binding (never a literal value)."""

    env_var: str
    secret_key: str
    purpose: str | None
    version_id: str
    origin: str


@dataclass(frozen=True)
class ResolvedComposition:
    """Flattened composition of an agent version and its parent chain."""

    kind: str
    harness: str | None
    model_class: str | None
    role_snippets: tuple[ResolvedSnippet, ...]
    guidance_snippets: tuple[ResolvedSnippet, ...]
    files: tuple[ResolvedFile, ...]
    mcp_servers: tuple[ResolvedMcpServer, ...]
    secret_refs: tuple[ResolvedSecretRef, ...]
    permissions: Mapping[str, str]
    required_capabilities: tuple[str, ...]
    provenance: Mapping[str, Any]


@dataclass(frozen=True)
class _NormalisedSnippet:
    snippet_id: str
    snippet_version_id: str
    slug: str
    kind: str
    body: str
    body_sha256: str
    config_json: Mapping[str, Any]
    name: str | None


@dataclass
class _PermissionState:
    value: str
    version_id: str
    origin: str


@dataclass
class _ValueState:
    value: str
    version_id: str
    origin: str


@dataclass
class _State:
    role_snippets: list[ResolvedSnippet]
    guidance_snippets: list[ResolvedSnippet]
    files: dict[str, ResolvedFile]
    mcp_servers: dict[str, ResolvedMcpServer]
    secret_refs: dict[str, ResolvedSecretRef]
    permissions: dict[str, _PermissionState]
    capabilities: dict[str, _ValueState]
    harness: _ValueState | None
    model_class: _ValueState | None
    overrides: list[dict[str, Any]]
    removed: list[dict[str, Any]]


def _error(code: str, detail: str) -> AgentCompositionError:
    return AgentCompositionError(code, detail)


def _utf16_key(value: str) -> bytes:
    return value.encode("utf-16-be")


def validate_identifier(value: Any, field: str) -> str:
    """Validate a lower-case kebab-case identifier such as a snippet slug or bundle id."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value) or len(value) > 64:
        raise _error("agent_identifier_invalid", f"{field} must be a lower-case kebab-case identifier of at most 64 characters")
    return value


def validate_safe_identifier(value: Any, field: str) -> str:
    """Validate a safe identifier such as an agent id or UUID string."""
    if not isinstance(value, str) or not SAFE_ID_RE.fullmatch(value):
        raise _error("agent_identifier_invalid", f"{field} must be a non-empty safe identifier")
    return value


def validate_sha256(value: Any, *, code: str, field: str) -> str:
    """Validate a lower-case SHA-256 hex digest."""
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise _error(code, f"{field} must be a lower-case SHA-256 hex digest")
    return value


_JWT_RE = re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.")
_LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/=-]{32,}(?![A-Za-z0-9_+/=-])")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[a-z0-9._~+/=-]{16,}")
_SUPPLEMENTAL_SECRET_PREFIXES: tuple[str, ...] = ("sk-", "sk_", "glpat-", "npm_")
_SUPPLEMENTAL_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(prefix) for prefix in _SUPPLEMENTAL_SECRET_PREFIXES) + r")[A-Za-z0-9._~+/=-]+")
_CANONICAL_SECRET_PATTERNS = tuple(pattern for pattern, _replacement in SECRET_VALUE_PATTERNS if not pattern.pattern.startswith("(?i)(Bearer"))
_CANONICAL_SCAN_OVERLAP = 1024


def _contains_canonical_secret(value: str) -> bool:
    if not value:
        return False
    window_size = SECRET_VALUE_REDACT_CHAR_CAP
    step = window_size - _CANONICAL_SCAN_OVERLAP
    for start in range(0, len(value), step):
        window = value[start : start + window_size]
        for pattern in _CANONICAL_SECRET_PATTERNS:
            for match in pattern.finditer(window):
                if match.start() > 0 and window[match.start() - 1].isascii() and window[match.start() - 1].isalnum():
                    continue
                return True
    return False


def looks_secret_shaped(value: str) -> bool:
    """Return true when a token looks like a published credential literal."""
    if any(value.startswith(prefix) for prefix in _SUPPLEMENTAL_SECRET_PREFIXES):
        return True
    if _contains_canonical_secret(value):
        return True
    if _JWT_RE.match(value):
        return True
    return len(value) >= 32 and bool(re.fullmatch(r"[A-Za-z0-9_+/=-]+", value)) and bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))


def contains_literal_secret(text: str) -> bool:
    """Return true when text contains a credential-shaped literal, including embedded JSON or flag values."""
    if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
        return True
    if _contains_canonical_secret(text):
        return True
    if _SUPPLEMENTAL_PREFIX_RE.search(text) is not None:
        return True
    if _BEARER_RE.search(text) is not None:
        return True
    if _JWT_RE.search(text) is not None:
        return True
    return any(looks_secret_shaped(match.group(0)) for match in _LONG_TOKEN_RE.finditer(text))


def assert_no_literal_secret(text: str, *, subject: str) -> None:
    """Fail closed when text contains a credential-shaped literal, without echoing it."""
    if contains_literal_secret(text):
        raise _error("agent_literal_secret", f"{subject} contains a credential-shaped literal")


def _validate_text(content: Any, subject: str, *, code: str, max_bytes: int) -> str:
    if not isinstance(content, str):
        raise _error(code, f"{subject} must be a string")
    if content.startswith("\ufeff"):
        raise _error(code, f"{subject} must not start with a UTF-8 BOM")
    if "\x00" in content:
        raise _error(code, f"{subject} must not contain a NUL character")
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _error(code, f"{subject} must be valid UTF-8 text") from exc
    normalised = content.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalised.encode("utf-8")) > max_bytes or len(encoded) > max_bytes:
        raise _error(code, f"{subject} exceeds the size cap")
    return normalised


def normalise_snippet_body(body: Any, kind: str, *, subject: str) -> str:
    """Validate and LF-normalise a snippet body, raising on empty or literal-secret content."""
    if not isinstance(body, str):
        raise _error("agent_snippet_invalid", f"{subject} body must be a string")
    normalised = _validate_text(body, subject, code="agent_snippet_invalid", max_bytes=MAX_SNIPPET_BYTES)
    normalised = normalised.strip("\n") + "\n" if kind == "guidance" else normalised.rstrip("\n") + "\n"
    if not normalised.strip():
        raise _error("agent_snippet_invalid", f"{subject} body must not be empty")
    assert_no_literal_secret(normalised, subject=subject)
    return normalised


def normalise_snippet_version(
    *,
    kind: str,
    slug: str,
    body: Any,
    config_json: Mapping[str, Any] | None = None,
    name: str | None = None,
    body_sha256: str | None = None,
) -> tuple[str, str, dict[str, Any], str | None]:
    """Validate and normalise one snippet version's body, config and digest."""
    normalised = _normalise_snippet(
        SnippetVersionInput(
            id="snippet-version",
            snippet_id="snippet",
            slug=slug,
            kind=kind,
            version_no=1,
            body=body,
            body_sha256=body_sha256,
            name=name,
            config_json=config_json,
        )
    )
    return normalised.body, normalised.body_sha256, dict(normalised.config_json), normalised.name


def normalise_secret_reference(value: Any, *, field: str) -> str:
    """Normalise a reference-only secret binding to ``secretref://<key>``."""
    if not isinstance(value, str):
        raise _error("agent_secret_ref_invalid", f"{field} must be a secretref:// reference")
    trimmed = value.strip()
    template_match = SECRET_TEMPLATE_RE.fullmatch(trimmed)
    if template_match is not None:
        trimmed = f"{SECRET_REF_PREFIX}{template_match.group(1)}"
    try:
        key = parse_secret_ref(trimmed)
    except CredentialReferenceError as exc:
        raise _error("agent_secret_ref_invalid", f"{field} must be a secretref://<key> or {{{{ secrets.KEY }}}} reference") from exc
    return f"{SECRET_REF_PREFIX}{key}"


def validate_agent_file_path(path: Any) -> str:
    """Validate one logical agent file path under ``skill/``, ``command/`` or ``hook/``."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LENGTH:
        raise _error("agent_file_path_unsafe", "file path must be a non-empty relative path within the length cap")
    if "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise _error("agent_file_path_unsafe", "file path must be a relative POSIX path")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        raise _error("agent_file_path_unsafe", "file path must not contain control characters")
    if posixpath.normpath(path) != path:
        raise _error("agent_file_path_unsafe", "file path must be a normalised relative path")
    segments = path.split("/")
    if any(segment in {"", ".", ".."} or segment.startswith(".") for segment in segments):
        raise _error("agent_file_path_unsafe", "file path must not contain empty, dot or hidden segments")
    kind = segments[0]
    if kind == "skill" and len(segments) >= 3:
        validate_identifier(segments[1], "skill id")
        return path
    if kind == "command" and len(segments) == 2 and segments[1].endswith(".md"):
        validate_identifier(segments[1][:-3], "command id")
        return path
    if kind == "hook" and len(segments) == 2 and segments[1].endswith(".jsonc"):
        validate_identifier(segments[1][:-6], "hook id")
        return path
    raise _error("agent_file_path_unsafe", "file path must use skill/<id>/..., command/<id>.md or hook/<id>.jsonc")


def _validate_scope_entry(entry: Any) -> str:
    if not isinstance(entry, str) or not entry or len(entry) > GUIDANCE_SCOPE_MAX_LENGTH or entry != entry.strip() or entry.startswith("/") or re.match(r"^[A-Za-z]:", entry) or any(ord(char) < 0x20 or ord(char) == 0x7F for char in entry):
        raise _error("agent_guidance_config_invalid", "guidance scope entries must be bounded repo-relative paths")
    if entry.startswith(("\\\\", "//")) or "\\" in entry:
        raise _error("agent_guidance_config_invalid", "guidance scope entries must use forward slashes")
    segments = entry.split("/")
    if ".." in segments or "" in segments:
        raise _error("agent_guidance_config_invalid", "guidance scope entries must stay inside the repository root")
    return entry


def _validate_guidance_directory(directory: Any) -> str:
    if not isinstance(directory, str) or not directory or directory == ".":
        raise _error("agent_guidance_config_invalid", "native guidance directory must be a repo-relative directory")
    validated = _validate_scope_entry(directory)
    segments = validated.split("/")
    if "." in segments:
        raise _error("agent_guidance_config_invalid", "native guidance directory must not contain a dot segment")
    if segments[0] == ".farna-guidance" or any(segment in (".git", "node_modules") for segment in segments):
        raise _error("agent_guidance_config_invalid", "native guidance directory must not be compiler-owned or excluded")
    return validated


def _validate_guidance_display_name(name: str | None, slug: str) -> str:
    display_name = name if name is not None else slug
    if not isinstance(display_name, str) or not display_name or len(display_name) > 80 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in display_name):
        raise _error("agent_guidance_config_invalid", "guidance display name must be 1..80 printable characters")
    return display_name


def _validate_guidance_scope(load: str, scope_raw: Any) -> list[str]:
    if load == "always":
        if scope_raw not in (None, []):
            raise _error("agent_guidance_config_invalid", "always-on guidance must not declare a scope")
        return []
    if not isinstance(scope_raw, list) or not scope_raw or len(scope_raw) > 64:
        raise _error("agent_guidance_config_invalid", "scoped guidance must declare 1..64 scope entries")
    scope = [_validate_scope_entry(entry) for entry in scope_raw]
    if len(set(scope)) != len(scope):
        raise _error("agent_guidance_config_invalid", "guidance scope entries must be unique")
    return sorted(scope, key=_utf16_key)


def _validate_guidance_emit_directory(emit: str, load: str, directory_raw: Any) -> str | None:
    if emit == "router":
        if directory_raw is not None:
            raise _error("agent_guidance_config_invalid", "router guidance must not declare a directory")
        return None
    if load != "scoped":
        raise _error("agent_guidance_config_invalid", "native guidance must be load scoped")
    return _validate_guidance_directory(directory_raw)


def _validate_guidance_safety(safety_raw: Any, load: str, emit: str) -> bool:
    if not isinstance(safety_raw, bool):
        raise _error("agent_guidance_config_invalid", "guidance safety must be a boolean")
    if safety_raw and (load != "always" or emit != "router"):
        raise _error("agent_guidance_config_invalid", "safety guidance must be always-on and router-emitted")
    return safety_raw


def _validate_guidance_config(config: Mapping[str, Any] | None, *, slug: str, name: str | None) -> tuple[dict[str, Any], str]:
    allowed = {"load", "emit", "scope", "directory", "safety"}
    raw: Mapping[str, Any] = config or {}
    if not isinstance(raw, Mapping):
        raise _error("agent_guidance_config_invalid", "guidance config must be a mapping")
    if not set(raw).issubset(allowed):
        raise _error("agent_guidance_config_invalid", "guidance config contains an unknown key")
    display_name = _validate_guidance_display_name(name, slug)
    load = raw.get("load", "always")
    emit = raw.get("emit", "router")
    if load not in ("always", "scoped"):
        raise _error("agent_guidance_config_invalid", "guidance load must be always or scoped")
    if emit not in ("router", "native"):
        raise _error("agent_guidance_config_invalid", "guidance emit must be router or native")
    scope = _validate_guidance_scope(load, raw.get("scope"))
    directory = _validate_guidance_emit_directory(emit, load, raw.get("directory"))
    safety_raw = _validate_guidance_safety(raw.get("safety", False), load, emit)
    canonical: dict[str, Any] = {"load": load, "emit": emit, "scope": scope, "safety": safety_raw}
    if directory is not None:
        canonical["directory"] = directory
    return canonical, display_name


def _validate_snippet_input_metadata(input_snippet: SnippetVersionInput) -> None:
    if input_snippet.kind not in SNIPPET_KINDS:
        raise _error("agent_snippet_invalid", "snippet kind must be role or guidance")
    if not isinstance(input_snippet.id, str) or not input_snippet.id or not isinstance(input_snippet.snippet_id, str) or not input_snippet.snippet_id:
        raise _error("agent_snippet_invalid", "snippet input must name its id and snippet id")
    if not isinstance(input_snippet.version_no, int) or input_snippet.version_no <= 0:
        raise _error("agent_snippet_invalid", "snippet version number must be positive")


def _validate_snippet_declared_hash(body: str, declared: str | None, subject: str) -> str:
    computed_hash = _sha256_text(body)
    if declared is None:
        return computed_hash
    expected_hash = validate_sha256(declared, code="agent_snippet_invalid", field="snippet body_sha256")
    if expected_hash != computed_hash:
        raise _error("agent_snippet_hash_mismatch", f"{subject} body does not match its declared body_sha256")
    return computed_hash


def _validate_role_snippet_name(config_json: Mapping[str, Any] | None, name: str | None, subject: str) -> dict[str, Any]:
    if config_json:
        raise _error("agent_snippet_invalid", f"{subject} role snippet must not carry guidance config")
    if name is not None and (not isinstance(name, str) or not name or len(name) > 80 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in name)):
        raise _error("agent_snippet_invalid", f"{subject} display name must be 1..80 printable characters")
    return {}


def _normalise_snippet(input_snippet: SnippetVersionInput) -> _NormalisedSnippet:
    _validate_snippet_input_metadata(input_snippet)
    slug = validate_identifier(input_snippet.slug, "snippet slug")
    subject = f"snippet/{slug}"
    body = normalise_snippet_body(input_snippet.body, input_snippet.kind, subject=subject)
    computed_hash = _validate_snippet_declared_hash(body, input_snippet.body_sha256, subject)
    name = input_snippet.name
    if input_snippet.kind == "role":
        config = _validate_role_snippet_name(input_snippet.config_json, name, subject)
    else:
        config, name = _validate_guidance_config(input_snippet.config_json, slug=slug, name=name)
    return _NormalisedSnippet(
        snippet_id=input_snippet.snippet_id,
        snippet_version_id=input_snippet.id,
        slug=slug,
        kind=input_snippet.kind,
        body=body,
        body_sha256=computed_hash,
        config_json=config,
        name=name,
    )


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _check_snippet_operation(op: SnippetOperation) -> None:
    if op.mode not in SNIPPET_MODES:
        raise _error("agent_snippet_mode_invalid", "snippet operation mode is invalid")
    if not isinstance(op.target_key, str) or not op.target_key or len(op.target_key) > 255:
        raise _error("agent_snippet_invalid", "snippet target key must be 1..255 characters")
    if not isinstance(op.ordinal, int) or op.ordinal < 0:
        raise _error("agent_snippet_ordinal_duplicate", "snippet ordinal must be non-negative")


def _find_snippet_list(state: _State, target_key: str) -> tuple[str, int] | None:
    for index, entry in enumerate(state.role_snippets):
        if entry.target_key == target_key:
            return "role", index
    for index, entry in enumerate(state.guidance_snippets):
        if entry.target_key == target_key:
            return "guidance", index
    return None


def _all_snippet_keys(state: _State) -> set[str]:
    return {entry.target_key for entry in state.role_snippets} | {entry.target_key for entry in state.guidance_snippets}


def _build_resolved_snippet(normalised: _NormalisedSnippet, target_key: str, version_id: str, origin: str) -> ResolvedSnippet:
    return ResolvedSnippet(
        target_key=target_key,
        snippet_id=normalised.snippet_id,
        snippet_version_id=normalised.snippet_version_id,
        slug=normalised.slug,
        kind=normalised.kind,
        body=normalised.body,
        body_sha256=normalised.body_sha256,
        config_json=dict(normalised.config_json),
        name=normalised.name,
        version_id=version_id,
        origin=origin,
    )


def _validate_permission_value(value: Any, key: str) -> str | None:
    if key not in PERMISSION_KEYS:
        raise _error("agent_permission_invalid", "permission key is not a known category")
    if value is None:
        if key == "*":
            raise _error("agent_permission_invalid", "wildcard permission cannot be removed")
        return None
    if not isinstance(value, str) or value not in PERMISSION_VALUES:
        raise _error("agent_permission_invalid", "permission value must be allow, ask, deny or null")
    return value


def _expand_permissions(permissions: Mapping[str, str | None]) -> dict[str, str | None]:
    if not isinstance(permissions, Mapping):
        raise _error("agent_permission_invalid", "permissions must be a mapping")
    validated = {key: _validate_permission_value(value, key) for key, value in permissions.items()}
    if "*" in validated:
        if len(validated) != 1:
            raise _error("agent_permission_invalid", "wildcard permission cannot be combined with a specific category")
        star = validated["*"]
        return dict.fromkeys(PERMISSION_CATEGORIES, star)
    return validated


def _validate_mcp_url(endpoint: Any) -> str:
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in endpoint):
        raise _error("agent_mcp_invalid", "MCP http endpoint must be a bounded absolute URL")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise _error("agent_mcp_invalid", "MCP http endpoint must use http or https without userinfo credentials")
    assert_no_literal_secret(endpoint, subject="mcp endpoint")
    return endpoint


def _validate_env_ref_map(refs: Mapping[str, str] | None, field: str) -> dict[str, str]:
    if refs is None:
        return {}
    if not isinstance(refs, Mapping):
        raise _error("agent_mcp_invalid", f"MCP {field} must be a mapping")
    validated: dict[str, str] = {}
    for key, value in refs.items():
        if not isinstance(key, str) or not key or len(key) > 200 or key == "__proto__":
            raise _error("agent_mcp_invalid", f"MCP {field} key is invalid")
        if not isinstance(value, str) or not ENV_NAME_RE.fullmatch(value):
            raise _error("agent_mcp_invalid", f"MCP {field} values must be environment variable references")
        validated[key] = value
    return validated


def _validate_allowed_tools(allowed_tools: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(allowed_tools, tuple):
        raise _error("agent_mcp_invalid", "MCP allowed tools must be a tuple of tool names")
    seen: set[str] = set()
    for tool in allowed_tools:
        if not isinstance(tool, str) or not tool or tool != tool.strip() or len(tool) > 200:
            raise _error("agent_mcp_invalid", "MCP allowed tool names must be non-empty strings")
        if tool in seen:
            raise _error("agent_mcp_invalid", "MCP allowed tool names must be unique")
        seen.add(tool)
    return tuple(sorted(allowed_tools, key=_utf16_key))


def _validate_mcp_server_header(server: McpServerInput, tools_hash: str | None) -> str:
    if not isinstance(server.mcp_server_id, str) or not server.mcp_server_id:
        raise _error("agent_mcp_invalid", "MCP server id is required")
    validate_identifier(server.bundle_id, "MCP bundle id")
    if server.transport not in MCP_TRANSPORTS:
        raise _error("agent_mcp_transport_unsupported", "MCP server transport must be stdio or http")
    if server.approval_status != "approved":
        raise _error("agent_mcp_unapproved", f"MCP server {server.bundle_id} is not approved")
    if not isinstance(server.observed_tools_hash, str) or not SHA256_RE.fullmatch(server.observed_tools_hash):
        raise _error("agent_mcp_tools_hash_invalid", f"MCP server {server.bundle_id} has no valid observed tools hash")
    if tools_hash is None:
        return server.observed_tools_hash
    validate_sha256(tools_hash, code="agent_mcp_tools_hash_invalid", field="MCP tools_hash")
    if tools_hash != server.observed_tools_hash:
        raise _error("agent_mcp_tools_changed", f"MCP server {server.bundle_id} tools_hash does not match the observed server hash")
    return tools_hash


def _validate_mcp_stdio_command(server: McpServerInput) -> None:
    if not isinstance(server.command, str) or not server.command or len(server.command) > MCP_COMMAND_MAX_LENGTH or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in server.command) or server.endpoint is not None:
        raise _error("agent_mcp_invalid", f"MCP stdio server {server.bundle_id} needs a bounded command without whitespace or control and no endpoint")
    assert_no_literal_secret(server.command, subject=f"MCP server {server.bundle_id} command")


def _validate_mcp_stdio_args(server: McpServerInput) -> None:
    if len(server.args) > MCP_ARGS_MAX_COUNT:
        raise _error("agent_mcp_invalid", f"MCP stdio server {server.bundle_id} has too many arguments")
    for argument in server.args:
        if not isinstance(argument, str) or not argument or len(argument) > MCP_ARG_MAX_LENGTH or any(ord(char) < 0x20 or ord(char) == 0x7F for char in argument):
            raise _error("agent_mcp_invalid", f"MCP stdio server {server.bundle_id} has an invalid argument")
        assert_no_literal_secret(argument, subject=f"MCP server {server.bundle_id} argument")


def _validate_mcp_stdio_refs(server: McpServerInput) -> tuple[dict[str, str], dict[str, str]]:
    _validate_mcp_stdio_command(server)
    _validate_mcp_stdio_args(server)
    if server.header_refs:
        raise _error("agent_mcp_invalid", f"MCP stdio server {server.bundle_id} cannot declare header references")
    return _validate_env_ref_map(server.env_refs, "env refs"), {}


def _validate_mcp_http_server(server: McpServerInput) -> tuple[McpServerInput, dict[str, str], dict[str, str]]:
    if server.command is not None or server.args:
        raise _error("agent_mcp_invalid", f"MCP http server {server.bundle_id} cannot declare a command or arguments")
    endpoint = _validate_mcp_url(server.endpoint)
    if server.env_refs:
        raise _error("agent_mcp_invalid", f"MCP http server {server.bundle_id} cannot declare env references")
    header_refs = _validate_env_ref_map(server.header_refs, "header refs")
    updated = McpServerInput(mcp_server_id=server.mcp_server_id, bundle_id=server.bundle_id, transport=server.transport, approval_status=server.approval_status, observed_tools_hash=server.observed_tools_hash, command=None, endpoint=endpoint, args=(), env_refs=None, header_refs=header_refs)
    return updated, {}, header_refs


def _validate_mcp_server(server: McpServerInput, tools_hash: str | None, allowed_tools: tuple[str, ...]) -> tuple[McpServerInput, str, tuple[str, ...], dict[str, str], dict[str, str]]:
    pinned_hash = _validate_mcp_server_header(server, tools_hash)
    validated_tools = _validate_allowed_tools(allowed_tools)
    if server.transport == "stdio":
        env_refs, header_refs = _validate_mcp_stdio_refs(server)
        return server, pinned_hash, validated_tools, env_refs, header_refs
    server, env_refs, header_refs = _validate_mcp_http_server(server)
    return server, pinned_hash, validated_tools, env_refs, header_refs


def _resolve_snippet_location(state: _State, target_key: str) -> tuple[str | None, int, ResolvedSnippet | None]:
    located = _find_snippet_list(state, target_key)
    if located is None:
        return None, 0, None
    kind, index = located
    entry = state.role_snippets[index] if kind == "role" else state.guidance_snippets[index]
    return kind, index, entry


def _cached_normalised_snippet(
    snippet_version_id: str | None,
    snippets: Mapping[str, SnippetVersionInput],
    norm_cache: dict[str, _NormalisedSnippet],
) -> _NormalisedSnippet:
    if snippet_version_id is None or snippet_version_id not in snippets:
        raise _error("agent_snippet_missing", f"snippet version {snippet_version_id!r} is missing")
    normalised = norm_cache.get(snippet_version_id)
    if normalised is None:
        normalised = _normalise_snippet(snippets[snippet_version_id])
        norm_cache[snippet_version_id] = normalised
    return normalised


def _remove_snippet(state: _State, version: AgentVersionInput, op: SnippetOperation, located_kind: str, located_index: int, inherited_entry: ResolvedSnippet, *, is_child: bool) -> None:
    if located_kind == "role":
        state.role_snippets.pop(located_index)
    else:
        state.guidance_snippets.pop(located_index)
    if is_child:
        state.removed.append(
            {
                "field": "snippet",
                "targetKey": op.target_key,
                "versionId": version.id,
                "previousVersionId": inherited_entry.version_id,
                "snippetKind": located_kind,
                "snippetVersionId": inherited_entry.snippet_version_id,
            }
        )


def _override_snippet(state: _State, version: AgentVersionInput, op: SnippetOperation, located_kind: str, located_index: int, inherited_entry: ResolvedSnippet, snippets: Mapping[str, SnippetVersionInput], norm_cache: dict[str, _NormalisedSnippet], *, is_child: bool) -> None:
    normalised_override = _cached_normalised_snippet(op.snippet_version_id, snippets, norm_cache)
    if normalised_override.kind != inherited_entry.kind:
        raise _error("agent_snippet_kind_mismatch", f"snippet override for {op.target_key} cannot change snippet kind")
    replacement = _build_resolved_snippet(normalised_override, op.target_key, version.id, "override")
    if located_kind == "role":
        state.role_snippets[located_index] = replacement
    else:
        state.guidance_snippets[located_index] = replacement
    if is_child:
        state.overrides.append(
            {
                "field": "snippet",
                "targetKey": op.target_key,
                "versionId": version.id,
                "previousVersionId": inherited_entry.version_id,
                "snippetKind": located_kind,
                "snippetVersionId": normalised_override.snippet_version_id,
            }
        )


def _apply_snippet_replacement(
    state: _State,
    version: AgentVersionInput,
    op: SnippetOperation,
    inherited: set[str],
    located_kind: str | None,
    located_index: int,
    inherited_entry: ResolvedSnippet | None,
    snippets: Mapping[str, SnippetVersionInput],
    norm_cache: dict[str, _NormalisedSnippet],
    seen_target_ops: set[str],
    *,
    is_child: bool,
) -> None:
    if op.target_key in seen_target_ops:
        raise _error("agent_snippet_duplicate_operation", f"snippet target {op.target_key} has more than one override or remove operation")
    seen_target_ops.add(op.target_key)
    if located_kind is None or inherited_entry is None or op.target_key not in inherited:
        raise _error(
            "agent_snippet_override_target_missing" if op.mode == "override" else "agent_snippet_remove_target_missing",
            f"snippet target {op.target_key} is not inherited",
        )
    if op.mode == "remove":
        _remove_snippet(state, version, op, located_kind, located_index, inherited_entry, is_child=is_child)
        return
    _override_snippet(state, version, op, located_kind, located_index, inherited_entry, snippets, norm_cache, is_child=is_child)


def _apply_snippet_addition(state: _State, version: AgentVersionInput, op: SnippetOperation, already_present: bool, snippets: Mapping[str, SnippetVersionInput], norm_cache: dict[str, _NormalisedSnippet]) -> None:
    normalised = _cached_normalised_snippet(op.snippet_version_id, snippets, norm_cache)
    if already_present:
        raise _error("agent_snippet_duplicate_target", f"snippet target {op.target_key} already exists")
    if normalised.kind == "guidance":
        duplicate_identity = next((entry for entry in state.guidance_snippets if entry.snippet_id == normalised.snippet_id), None)
        if duplicate_identity is not None:
            if duplicate_identity.snippet_version_id == normalised.snippet_version_id:
                return
            raise _error("agent_snippet_duplicate_identity", f"guidance snippet identity {normalised.snippet_id} is already present with another version")
        state.guidance_snippets.append(_build_resolved_snippet(normalised, op.target_key, version.id, "version"))
        return
    state.role_snippets.append(_build_resolved_snippet(normalised, op.target_key, version.id, "version"))


def _apply_snippets(state: _State, version: AgentVersionInput, snippets: Mapping[str, SnippetVersionInput], norm_cache: dict[str, _NormalisedSnippet], *, is_child: bool) -> None:
    inherited = _all_snippet_keys(state)
    if not version.snippets:
        return
    ordinals: set[int] = set()
    operations = sorted(version.snippets, key=lambda op: (op.mode == "append", op.ordinal))
    seen_target_ops: set[str] = set()
    for op in operations:
        _check_snippet_operation(op)
        if op.ordinal in ordinals:
            raise _error("agent_snippet_ordinal_duplicate", "snippet ordinals must be unique within one version")
        ordinals.add(op.ordinal)
        located_kind, located_index, inherited_entry = _resolve_snippet_location(state, op.target_key)
        if op.mode in ("override", "remove"):
            _apply_snippet_replacement(state, version, op, inherited, located_kind, located_index, inherited_entry, snippets, norm_cache, seen_target_ops, is_child=is_child)
            continue
        _apply_snippet_addition(state, version, op, located_kind is not None, snippets, norm_cache)


def _normalise_file_content(op: FileOperation) -> tuple[str, str]:
    if op.content is None:
        raise _error("agent_file_missing_content", "file content is required for include and override operations")
    content = _validate_text(op.content, f"file {op.path}", code="agent_file_invalid", max_bytes=MAX_FILE_BYTES)
    if not content.strip():
        raise _error("agent_file_invalid", f"file {op.path} must not be empty")
    assert_no_literal_secret(content, subject=f"file {op.path}")
    if op.sha256 is not None:
        declared = validate_sha256(op.sha256, code="agent_file_hash_mismatch", field="file sha256")
        computed = _sha256_text(content)
        if declared != computed:
            raise _error("agent_file_hash_mismatch", f"file {op.path} content does not match its declared sha256")
    return content, _sha256_text(content)


def _remove_file(state: _State, version: AgentVersionInput, path: str, key: str, existing: ResolvedFile | None, inherited: set[str], *, is_child: bool) -> None:
    if existing is None or key not in inherited:
        raise _error("agent_file_remove_target_missing", f"file path {path} is not inherited")
    del state.files[key]
    if is_child:
        state.removed.append({"field": "file", "targetKey": existing.path, "versionId": version.id, "previousVersionId": existing.version_id})


def _store_override_file(state: _State, version: AgentVersionInput, path: str, key: str, content: str, digest: str, existing: ResolvedFile, *, is_child: bool) -> None:
    state.files[key] = ResolvedFile(path=path, content=content, sha256=digest, version_id=version.id, origin="override")
    if is_child:
        state.overrides.append({"field": "file", "targetKey": existing.path, "versionId": version.id, "previousVersionId": existing.version_id})


def _apply_file_operation(state: _State, version: AgentVersionInput, op: FileOperation, path: str, key: str, existing: ResolvedFile | None, inherited: set[str], *, is_child: bool) -> None:
    if op.mode == "remove":
        _remove_file(state, version, path, key, existing, inherited, is_child=is_child)
        return
    content, digest = _normalise_file_content(op)
    if op.mode == "override":
        if existing is None or key not in inherited:
            raise _error("agent_file_override_target_missing", f"file path {path} is not inherited")
        _store_override_file(state, version, path, key, content, digest, existing, is_child=is_child)
        return
    if existing is not None:
        _store_override_file(state, version, path, key, content, digest, existing, is_child=is_child)
        return
    state.files[key] = ResolvedFile(path=path, content=content, sha256=digest, version_id=version.id, origin="version")


def _apply_files(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    inherited = set(state.files)
    added: set[str] = set()
    for op in version.files:
        if op.mode not in FILE_MODES:
            raise _error("agent_file_mode_invalid", "file operation mode is invalid")
        path = validate_agent_file_path(op.path)
        key = path.lower()
        if key in added:
            raise _error("agent_file_duplicate_path", f"file path {path} is declared more than once")
        added.add(key)
        _apply_file_operation(state, version, op, path, key, state.files.get(key), inherited, is_child=is_child)
    if len(state.files) > MAX_RESOURCE_FILES:
        raise _error("agent_file_count_exceeded", "resolved file count exceeds the cap")


def _resolved_mcp_server(op: McpOperation, server: McpServerInput, pinned_hash: str, allowed_tools: tuple[str, ...], env_refs: dict[str, str], header_refs: dict[str, str], version_id: str, origin: str) -> ResolvedMcpServer:
    return ResolvedMcpServer(
        mcp_server_id=op.mcp_server_id,
        bundle_id=server.bundle_id,
        transport=server.transport,
        tools_hash=pinned_hash,
        allowed_tools=allowed_tools,
        command=server.command,
        endpoint=server.endpoint,
        args=server.args,
        env_refs=env_refs,
        header_refs=header_refs,
        version_id=version_id,
        origin=origin,
    )


def _remove_mcp_server(state: _State, version: AgentVersionInput, op: McpOperation, existing: ResolvedMcpServer | None, inherited: set[str], *, is_child: bool) -> None:
    if existing is None or op.mcp_server_id not in inherited:
        raise _error("agent_mcp_remove_target_missing", f"MCP server {op.mcp_server_id} is not inherited")
    del state.mcp_servers[op.mcp_server_id]
    if is_child:
        state.removed.append({"field": "mcpServer", "targetKey": op.mcp_server_id, "versionId": version.id, "previousVersionId": existing.version_id})


def _include_mcp_server(state: _State, version: AgentVersionInput, op: McpOperation, server: McpServerInput, pinned_hash: str, allowed_tools: tuple[str, ...], env_refs: dict[str, str], header_refs: dict[str, str], existing: ResolvedMcpServer | None) -> None:
    if existing is not None:
        raise _error("agent_mcp_duplicate", f"MCP server {op.mcp_server_id} is already present")
    state.mcp_servers[op.mcp_server_id] = _resolved_mcp_server(op, server, pinned_hash, allowed_tools, env_refs, header_refs, version.id, "version")


def _override_mcp_server(
    state: _State,
    version: AgentVersionInput,
    op: McpOperation,
    server: McpServerInput,
    pinned_hash: str,
    allowed_tools: tuple[str, ...],
    env_refs: dict[str, str],
    header_refs: dict[str, str],
    existing: ResolvedMcpServer | None,
    inherited: set[str],
    *,
    is_child: bool,
) -> None:
    if existing is None or op.mcp_server_id not in inherited:
        raise _error("agent_mcp_override_target_missing", f"MCP server {op.mcp_server_id} is not inherited")
    if existing.tools_hash != pinned_hash:
        raise _error("agent_mcp_tools_changed", f"MCP server {server.bundle_id} pinned tools hash differs from the inherited pin")
    state.mcp_servers[op.mcp_server_id] = _resolved_mcp_server(op, server, pinned_hash, allowed_tools, env_refs, header_refs, version.id, "override")
    if is_child:
        state.overrides.append({"field": "mcpServer", "targetKey": op.mcp_server_id, "versionId": version.id, "previousVersionId": existing.version_id})


def _apply_mcp_present(state: _State, version: AgentVersionInput, op: McpOperation, existing: ResolvedMcpServer | None, inherited: set[str], *, is_child: bool) -> None:
    if op.server is None:
        raise _error("agent_mcp_invalid", "MCP server metadata is required")
    server, pinned_hash, allowed_tools, env_refs, header_refs = _validate_mcp_server(op.server, op.tools_hash, op.allowed_tools)
    if server.mcp_server_id != op.mcp_server_id:
        raise _error("agent_mcp_invalid", "MCP operation server id does not match its metadata")
    if any(other_id != op.mcp_server_id and entry.bundle_id == server.bundle_id for other_id, entry in state.mcp_servers.items()):
        raise _error("agent_mcp_bundle_id_duplicate", f"MCP bundle id {server.bundle_id} is not unique")
    if op.mode == "include":
        _include_mcp_server(state, version, op, server, pinned_hash, allowed_tools, env_refs, header_refs, existing)
        return
    _override_mcp_server(state, version, op, server, pinned_hash, allowed_tools, env_refs, header_refs, existing, inherited, is_child=is_child)


def _apply_mcp(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    inherited = set(state.mcp_servers)
    seen_operations: set[str] = set()
    for op in version.mcp_servers:
        if op.mode not in MCP_MODES:
            raise _error("agent_mcp_mode_invalid", "MCP operation mode is invalid")
        if not isinstance(op.mcp_server_id, str) or not op.mcp_server_id:
            raise _error("agent_mcp_invalid", "MCP server id is required")
        if op.mcp_server_id in seen_operations:
            raise _error("agent_mcp_duplicate_operation", f"MCP server {op.mcp_server_id} has more than one operation in one version")
        seen_operations.add(op.mcp_server_id)
        existing = state.mcp_servers.get(op.mcp_server_id)
        if op.mode == "remove":
            _remove_mcp_server(state, version, op, existing, inherited, is_child=is_child)
            continue
        _apply_mcp_present(state, version, op, existing, inherited, is_child=is_child)


def _validate_secret_ref_env_var(op: SecretRefOperation) -> str:
    try:
        return validate_target_env_var(op.env_var)
    except BindingValidationError as exc:
        raise _error("agent_secret_ref_env_invalid", "secret reference env var is invalid or reserved") from exc


def _remove_secret_ref(state: _State, version: AgentVersionInput, env_var: str, existing: ResolvedSecretRef | None, inherited: set[str], *, is_child: bool) -> None:
    if existing is None or env_var not in inherited:
        raise _error("agent_secret_ref_remove_target_missing", f"secret reference {env_var} is not inherited")
    del state.secret_refs[env_var]
    if is_child:
        state.removed.append({"field": "secretRef", "targetKey": env_var, "versionId": version.id, "previousVersionId": existing.version_id})


def _apply_secret_ref_present(state: _State, version: AgentVersionInput, op: SecretRefOperation, env_var: str, existing: ResolvedSecretRef | None, inherited: set[str], *, is_child: bool) -> None:
    secret_key = normalise_secret_reference(op.secret_key, field=f"secret reference {env_var}")
    if op.purpose is not None and (not isinstance(op.purpose, str) or len(op.purpose) > 255):
        raise _error("agent_secret_ref_invalid", "secret reference purpose must be at most 255 characters")
    if op.mode == "override":
        if existing is None or env_var not in inherited:
            raise _error("agent_secret_ref_override_target_missing", f"secret reference {env_var} is not inherited")
        state.secret_refs[env_var] = ResolvedSecretRef(env_var=env_var, secret_key=secret_key, purpose=op.purpose, version_id=version.id, origin="override")
        if is_child:
            state.overrides.append({"field": "secretRef", "targetKey": env_var, "versionId": version.id, "previousVersionId": existing.version_id})
        return
    if existing is not None:
        raise _error("agent_secret_ref_duplicate", f"secret reference {env_var} is already present")
    state.secret_refs[env_var] = ResolvedSecretRef(env_var=env_var, secret_key=secret_key, purpose=op.purpose, version_id=version.id, origin="version")


def _apply_secret_refs(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    inherited = set(state.secret_refs)
    seen_operations: set[str] = set()
    for op in version.secret_refs:
        if op.mode not in SECRET_REF_MODES:
            raise _error("agent_secret_ref_mode_invalid", "secret reference mode is invalid")
        env_var = _validate_secret_ref_env_var(op)
        if env_var in seen_operations:
            raise _error("agent_secret_ref_duplicate_operation", f"secret reference {env_var} has more than one operation in one version")
        seen_operations.add(env_var)
        existing = state.secret_refs.get(env_var)
        if op.mode == "remove":
            _remove_secret_ref(state, version, env_var, existing, inherited, is_child=is_child)
            continue
        _apply_secret_ref_present(state, version, op, env_var, existing, inherited, is_child=is_child)


def _remove_permission(state: _State, version: AgentVersionInput, category: str, existing: _PermissionState | None, *, is_child: bool) -> None:
    if existing is None:
        raise _error("agent_permission_remove_target_missing", f"permission category {category} is not inherited")
    if existing.value in ("deny", "ask"):
        raise _error("agent_permission_widening", f"permission category {category} cannot widen an inherited restriction")
    del state.permissions[category]
    if is_child:
        state.removed.append({"field": "permission", "targetKey": category, "versionId": version.id, "previousVersionId": existing.version_id})


def _apply_permission(state: _State, version: AgentVersionInput, category: str, value: str | None, inherited_values: dict[str, str], *, is_child: bool) -> None:
    existing = state.permissions.get(category)
    if value is None:
        _remove_permission(state, version, category, existing, is_child=is_child)
        return
    if existing is None:
        state.permissions[category] = _PermissionState(value=value, version_id=version.id, origin="version")
        if is_child:
            state.overrides.append({"field": "permission", "targetKey": category, "versionId": version.id, "previousVersionId": None, "value": value, "previousValue": None})
        return
    if PERMISSION_RANK[value] > PERMISSION_RANK[existing.value]:
        state.permissions[category] = _PermissionState(value=value, version_id=version.id, origin="override")
        if is_child:
            state.overrides.append({"field": "permission", "targetKey": category, "versionId": version.id, "previousVersionId": existing.version_id, "value": value, "previousValue": inherited_values[category]})


def _apply_permissions(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    if not version.permissions:
        return
    declared = _expand_permissions(version.permissions)
    inherited_values = {category: entry.value for category, entry in state.permissions.items()}
    for category, value in declared.items():
        _apply_permission(state, version, category, value, inherited_values, is_child=is_child)


def _apply_capabilities(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    for capability in version.required_environment_capabilities:
        if not isinstance(capability, str) or not CAPABILITY_RE.fullmatch(capability):
            raise _error("agent_capability_invalid", "required capability must be a bounded capability token")
        if capability not in state.capabilities:
            state.capabilities[capability] = _ValueState(value=capability, version_id=version.id, origin="version")
            if is_child:
                state.overrides.append({"field": "capability", "targetKey": capability, "versionId": version.id, "previousVersionId": None, "value": capability, "previousValue": None})


def _apply_harness(state: _State, version: AgentVersionInput) -> None:
    if version.kind not in AGENT_KINDS:
        raise _error("agent_kind_unsupported", "agent kind must be inline_llm or harness")
    if version.kind != "harness":
        raise _error("agent_kind_unsupported", "composition resolution supports harness agent versions only")
    if version.harness is None:
        return
    if version.harness not in HARNESS_TARGETS:
        raise _error("agent_harness_unsupported", "harness target is not supported")
    if state.harness is not None and state.harness.value != version.harness:
        raise _error("agent_harness_change_not_allowed", "a child version cannot change the inherited harness")
    if state.harness is None:
        state.harness = _ValueState(value=version.harness, version_id=version.id, origin="version")


def _apply_model_class(state: _State, version: AgentVersionInput, *, is_child: bool) -> None:
    if version.model_class is None:
        return
    model_class = validate_identifier(version.model_class, "model_class")
    if state.model_class is not None and state.model_class.value != model_class:
        previous = state.model_class
        state.model_class = _ValueState(value=model_class, version_id=version.id, origin="override")
        if is_child:
            state.overrides.append({"field": "modelClass", "targetKey": "modelClass", "versionId": version.id, "previousVersionId": previous.version_id, "value": model_class, "previousValue": previous.value})
    elif state.model_class is None:
        state.model_class = _ValueState(value=model_class, version_id=version.id, origin="version")


def _reset_origins_for_child(state: _State) -> None:
    state.role_snippets = [replace(entry, origin="parent") for entry in state.role_snippets]
    state.guidance_snippets = [replace(entry, origin="parent") for entry in state.guidance_snippets]
    state.files = {key: replace(entry, origin="parent") for key, entry in state.files.items()}
    state.mcp_servers = {key: replace(entry, origin="parent") for key, entry in state.mcp_servers.items()}
    state.secret_refs = {key: replace(entry, origin="parent") for key, entry in state.secret_refs.items()}
    for permission_entry in state.permissions.values():
        permission_entry.origin = "parent"
    for capability_entry in state.capabilities.values():
        capability_entry.origin = "parent"
    if state.model_class is not None:
        state.model_class.origin = "parent"
    if state.harness is not None:
        state.harness.origin = "parent"


def _resolve_chain(version: AgentVersionInput, ancestors: Mapping[str, AgentVersionInput]) -> list[AgentVersionInput]:
    chain: list[AgentVersionInput] = []
    visited: set[str] = {version.id}
    current = version
    while current.parent_version_id is not None:
        parent_id = current.parent_version_id
        if parent_id in visited:
            raise _error("agent_parent_cycle", f"extends cycle detected at version {parent_id}")
        if len(chain) >= MAX_EXTENDS_DEPTH:
            raise _error("agent_parent_depth_exceeded", f"extends chain exceeds depth cap {MAX_EXTENDS_DEPTH}")
        parent = ancestors.get(parent_id)
        if parent is None:
            raise _error("agent_version_missing", f"parent agent version {parent_id} is missing")
        if parent.organisation_id != version.organisation_id:
            raise _error("agent_parent_cross_org", f"parent agent version {parent_id} belongs to another organisation")
        if parent.status != "published":
            raise _error("agent_version_unpublished", f"parent agent version {parent_id} is not published")
        if parent.kind != version.kind:
            raise _error("agent_kind_mismatch", f"parent agent version {parent_id} has a different kind")
        visited.add(parent_id)
        chain.append(parent)
        current = parent
    chain.reverse()
    return chain


def _build_provenance(version: AgentVersionInput, chain: list[AgentVersionInput], state: _State) -> dict[str, Any]:
    snippets = [
        {
            "field": "role" if entry.kind == "role" else "guidance",
            "targetKey": entry.target_key,
            "snippetId": entry.snippet_id,
            "snippetVersionId": entry.snippet_version_id,
            "origin": entry.origin,
            "versionId": entry.version_id,
        }
        for entry in [*state.role_snippets, *state.guidance_snippets]
    ]
    snippets.sort(key=lambda item: (_utf16_key(str(item["field"])), _utf16_key(str(item["targetKey"]))))
    overrides = sorted(state.overrides, key=lambda item: (_utf16_key(str(item["field"])), _utf16_key(str(item["targetKey"])), str(item.get("previousVersionId", ""))))
    removed = sorted(state.removed, key=lambda item: (_utf16_key(str(item["field"])), _utf16_key(str(item["targetKey"])), str(item.get("previousVersionId", ""))))
    permissions = [{"targetKey": category, "value": entry.value, "origin": entry.origin, "versionId": entry.version_id} for category, entry in sorted(state.permissions.items(), key=lambda pair: _utf16_key(pair[0]))]
    capabilities = [{"targetKey": capability, "origin": entry.origin, "versionId": entry.version_id} for capability, entry in sorted(state.capabilities.items(), key=lambda pair: _utf16_key(pair[0]))]
    return {
        "version": {"agentId": version.agent_id, "versionId": version.id, "versionNo": version.version_no, "status": version.status},
        "parent": {"versionId": version.parent_version_id, "chain": [entry.id for entry in chain], "depth": len(chain)},
        "snippet": snippets,
        "override": overrides,
        "removed": removed,
        "permission": permissions,
        "capability": capabilities,
    }


def resolve_composition(version: AgentVersionInput, ancestors: Mapping[str, AgentVersionInput], *, snippets: Mapping[str, SnippetVersionInput]) -> ResolvedComposition:
    """Resolve one agent version and its single-parent chain into a flattened composition."""
    if version.status not in AGENT_VERSION_STATUSES:
        raise _error("agent_version_invalid_status", "agent version status is invalid")
    chain = _resolve_chain(version, ancestors)
    state = _State(role_snippets=[], guidance_snippets=[], files={}, mcp_servers={}, secret_refs={}, permissions={}, capabilities={}, harness=None, model_class=None, overrides=[], removed=[])
    norm_cache: dict[str, _NormalisedSnippet] = {}
    for item in [*chain, version]:
        is_child = item.id == version.id and item is version
        if is_child:
            _reset_origins_for_child(state)
        _apply_harness(state, item)
        _apply_model_class(state, item, is_child=is_child)
        _apply_capabilities(state, item, is_child=is_child)
        _apply_permissions(state, item, is_child=is_child)
        _apply_snippets(state, item, snippets, norm_cache, is_child=is_child)
        _apply_files(state, item, is_child=is_child)
        _apply_mcp(state, item, is_child=is_child)
        _apply_secret_refs(state, item, is_child=is_child)
    if state.harness is None:
        raise _error("agent_harness_missing", "harness agent version must resolve a harness target")
    if state.model_class is None:
        raise _error("agent_model_class_missing", "harness agent version must resolve a model class")
    files = tuple(sorted(state.files.values(), key=lambda entry: _utf16_key(entry.path)))
    mcp_servers = tuple(sorted(state.mcp_servers.values(), key=lambda entry: _utf16_key(entry.mcp_server_id)))
    secret_refs = tuple(sorted(state.secret_refs.values(), key=lambda entry: _utf16_key(entry.env_var)))
    capabilities = tuple(sorted(state.capabilities, key=_utf16_key))
    permissions = {category: entry.value for category, entry in sorted(state.permissions.items(), key=lambda pair: _utf16_key(pair[0]))}
    provenance = _build_provenance(version, chain, state)
    return ResolvedComposition(
        kind=version.kind,
        harness=state.harness.value,
        model_class=state.model_class.value,
        role_snippets=tuple(state.role_snippets),
        guidance_snippets=tuple(state.guidance_snippets),
        files=files,
        mcp_servers=mcp_servers,
        secret_refs=secret_refs,
        permissions=permissions,
        required_capabilities=capabilities,
        provenance=provenance,
    )
