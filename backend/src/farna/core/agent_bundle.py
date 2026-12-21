"""Canonical Farna Agents resolved model, runner-facing bundle projection and digests.

The runner-facing bundle is the shared contract with ``farna-bootstrapper`` remote
source mode: compact canonical JSON with sorted keys, UTF-8 without BOM, LF text,
no timestamps or host data, and only the fields ``schemaVersion``, ``agentId``,
``agentVersionId``, ``harness``, ``personaId``, ``modelId`` and sorted ``files``.
Each file is ``{"path", "content"}`` with a normalised relative POSIX path inside
the flattened ``.farna`` source layout.  Bundles never contain secret references,
vault key names, secret values or credentials; MCP configuration carries
environment-variable references only.

The internal resolved model carries the full flattened composition (including
reference-only secret bindings and provenance) and is hashed separately as
``resolved_digest``.  ``bundle_digest`` is the SHA-256 over the exact canonical
bundle bytes.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from farna.core.agent_composition import (
    GUIDANCE_ALWAYS_MAX_BYTES,
    HARNESS_TARGETS,
    ID_RE,
    MAX_BUNDLE_BYTES,
    MAX_FILE_BYTES,
    MAX_PATH_LENGTH,
    MAX_RESOURCE_FILES,
    SAFE_ID_RE,
    AgentCompositionError,
    AgentIdentity,
    ResolvedComposition,
    ResolvedMcpServer,
    ResolvedSnippet,
    contains_literal_secret,
    validate_identifier,
    validate_safe_identifier,
)

BUNDLE_SCHEMA_VERSION = 1
RESOLVED_MODEL_SCHEMA_VERSION = 1
MAX_PERSONA_RESOURCES = 200
_BUNDLE_IDENTITY_KEYS = frozenset({"schemaVersion", "agentId", "agentVersionId", "harness", "personaId", "modelId", "files"})
_BUNDLE_FILE_KEYS = frozenset({"path", "content"})
_RESOURCE_SINGLE_FILE_KINDS = frozenset({"rules", "permissions", "mcp", "commands", "hooks", "guidance"})
_SECRET_KEY_NAMES = ("secretref", "secretrefs", "secret_ref", "secret_refs", "vaultkey", "vaultkeys", "vault_key", "vault_keys")
_QUOTED_SECRET_KEY_RE = re.compile(r'"(?:' + "|".join(_SECRET_KEY_NAMES) + r')"\s*:', re.IGNORECASE)
_YAML_SECRET_KEY_RE = re.compile(r"(?im)^[ \t]*(?:" + "|".join(_SECRET_KEY_NAMES) + r")[ \t]*:")
_TEMPLATE_SECRET_RE = re.compile(r"\{\{\s*secrets\.", re.IGNORECASE)


class AgentBundleError(AgentCompositionError):
    """Typed fail-closed failure for canonical bundle projection and validation."""


@dataclass(frozen=True)
class RunnerBundle:
    """Runner-facing canonical bundle object plus its exact bytes and digest."""

    bundle: Mapping[str, Any]
    bundle_text: str
    bundle_digest: str


def _utf16_key(value: str) -> bytes:
    return value.encode("utf-16-be")


def _sort_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise AgentBundleError("agent_canonical_json_invalid", "canonical JSON object keys must be strings")
        return {key: _sort_value(value[key]) for key in sorted(value, key=_utf16_key)}
    if isinstance(value, (list, tuple)):
        return [_sort_value(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise AgentBundleError("agent_canonical_json_invalid", "canonical JSON values must be JSON primitives")


def canonical_json(value: Any) -> str:
    """Return compact canonical JSON matching farna-bootstrapper key ordering and escaping."""
    return json.dumps(_sort_value(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def canonical_json_file(value: Any) -> str:
    """Return canonical JSON for a source file: sorted keys, two-space indent and one trailing newline."""
    return f"{json.dumps(_sort_value(value), ensure_ascii=False, indent=2, allow_nan=False)}\n"


def canonical_json_bytes(value: Any) -> bytes:
    """Return canonical JSON encoded as UTF-8 without a BOM."""
    return canonical_json(value).encode("utf-8")


def sha256_hex(value: str | bytes) -> str:
    """Return the lower-case SHA-256 hex digest of UTF-8 text or raw bytes."""
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def _validate_identity(identity: AgentIdentity) -> None:
    try:
        validate_safe_identifier(identity.agent_id, "agent id")
        validate_safe_identifier(identity.agent_version_id, "agent version id")
    except AgentCompositionError as exc:
        raise AgentBundleError("agent_identity_invalid", "agent id and version id must be safe identifiers") from exc
    if not isinstance(identity.persona_id, str) or not ID_RE.fullmatch(identity.persona_id) or len(identity.persona_id) > 64:
        raise AgentBundleError("agent_identity_invalid", "persona id must be a lower-case kebab-case identifier")
    if not isinstance(identity.display_name, str) or not identity.display_name or len(identity.display_name) > 80:
        raise AgentBundleError("agent_identity_invalid", "display name must be 1..80 characters")
    if not isinstance(identity.purpose, str) or not identity.purpose or len(identity.purpose) > 120:
        raise AgentBundleError("agent_identity_invalid", "purpose must be 1..120 characters")


def _validate_model_id(resolved_model_id: Any) -> str:
    if not isinstance(resolved_model_id, str) or not resolved_model_id or len(resolved_model_id) > 256 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in resolved_model_id):
        raise AgentBundleError("agent_model_id_invalid", "resolved model id must be 1..256 printable characters")
    return resolved_model_id


def _validate_composition_matches_identity(composition: ResolvedComposition, identity: AgentIdentity) -> None:
    version = composition.provenance.get("version")
    if not isinstance(version, Mapping):
        raise AgentBundleError("agent_identity_invalid", "resolved composition is missing version provenance")
    if version.get("versionId") != identity.agent_version_id or version.get("agentId") != identity.agent_id:
        raise AgentBundleError("agent_identity_mismatch", "agent identity does not match the resolved version")


def _snippet_to_dict(entry: ResolvedSnippet) -> dict[str, Any]:
    return {
        "targetKey": entry.target_key,
        "snippetId": entry.snippet_id,
        "snippetVersionId": entry.snippet_version_id,
        "slug": entry.slug,
        "kind": entry.kind,
        "body": entry.body,
        "bodySha256": entry.body_sha256,
        "configJson": dict(entry.config_json),
        "name": entry.name,
        "origin": entry.origin,
        "versionId": entry.version_id,
    }


def _mcp_to_dict(entry: ResolvedMcpServer) -> dict[str, Any]:
    return {
        "mcpServerId": entry.mcp_server_id,
        "bundleId": entry.bundle_id,
        "transport": entry.transport,
        "toolsHash": entry.tools_hash,
        "allowedTools": list(entry.allowed_tools),
        "command": entry.command,
        "endpoint": entry.endpoint,
        "args": list(entry.args),
        "envRefs": dict(entry.env_refs),
        "headerRefs": dict(entry.header_refs),
        "origin": entry.origin,
        "versionId": entry.version_id,
    }


def build_resolved_model(composition: ResolvedComposition, identity: AgentIdentity, resolved_model_id: str) -> dict[str, Any]:
    """Build the canonical internal resolved model stored as ``resolved_json``."""
    _validate_identity(identity)
    _validate_composition_matches_identity(composition, identity)
    model_id = _validate_model_id(resolved_model_id)
    harness = composition.harness
    if harness is None:
        raise AgentBundleError("agent_harness_missing", "resolved composition has no harness target")
    model_class = composition.model_class
    if model_class is None:
        raise AgentBundleError("agent_model_class_missing", "resolved composition has no model class")
    return {
        "schemaVersion": RESOLVED_MODEL_SCHEMA_VERSION,
        "kind": composition.kind,
        "agent": {
            "agentId": identity.agent_id,
            "agentVersionId": identity.agent_version_id,
            "personaId": identity.persona_id,
            "displayName": identity.display_name,
            "purpose": identity.purpose,
        },
        "harness": harness,
        "model": {"modelClass": model_class, "modelId": model_id},
        "roleSnippets": [_snippet_to_dict(entry) for entry in composition.role_snippets],
        "guidanceSnippets": [_snippet_to_dict(entry) for entry in composition.guidance_snippets],
        "files": [{"path": entry.path, "content": entry.content, "sha256": entry.sha256, "origin": entry.origin, "versionId": entry.version_id} for entry in composition.files],
        "mcpServers": [_mcp_to_dict(entry) for entry in composition.mcp_servers],
        "secretRefs": [
            {
                "envVar": entry.env_var,
                "vaultKey": entry.secret_key.removeprefix("secretref://"),
                "reference": entry.secret_key,
                "purpose": entry.purpose,
                "origin": entry.origin,
                "versionId": entry.version_id,
            }
            for entry in composition.secret_refs
        ],
        "permissions": dict(composition.permissions),
        "requiredEnvironmentCapabilities": list(composition.required_capabilities),
        "provenance": dict(composition.provenance),
    }


def build_resolved_model_with_digest(composition: ResolvedComposition, identity: AgentIdentity, resolved_model_id: str) -> tuple[dict[str, Any], str]:
    """Build the canonical resolved model and its SHA-256 digest over canonical UTF-8 JSON."""
    resolved_model = build_resolved_model(composition, identity, resolved_model_id)
    return resolved_model, sha256_hex(canonical_json(resolved_model))


def _yaml_document(value: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(value), sort_keys=False, allow_unicode=True, default_flow_style=False, width=10**9)


def _frontmatter(value: Mapping[str, Any]) -> str:
    return f"---\n{_yaml_document(value)}---\n"


def _guidance_file(snippet: ResolvedSnippet, display_name: str) -> str:
    config = snippet.config_json
    frontmatter: dict[str, Any] = {
        "kind": "guidance",
        "id": snippet.slug,
        "displayName": display_name,
        "load": config["load"],
        "emit": config["emit"],
    }
    scope = config.get("scope")
    if scope:
        frontmatter["scope"] = list(scope)
    if "directory" in config:
        frontmatter["directory"] = config["directory"]
    if config.get("safety"):
        frontmatter["safety"] = True
    return f"{_frontmatter(frontmatter)}{snippet.body}"


def _rule_file(snippet: ResolvedSnippet) -> str:
    frontmatter: dict[str, Any] = {"kind": "rule", "id": snippet.slug}
    if snippet.name is not None:
        frontmatter["displayName"] = snippet.name
    return f"{_frontmatter(frontmatter)}{snippet.body}"


def _assert_native_directories_disjoint(guidance: Sequence[ResolvedSnippet]) -> None:
    directories = [str(entry.config_json["directory"]) for entry in guidance if entry.config_json.get("emit") == "native"]
    unique = sorted(set(directories), key=_utf16_key)
    if len(unique) != len(directories):
        raise AgentBundleError("agent_guidance_directory_conflict", "two native guidance units write the same directory")
    for left_index, left in enumerate(unique):
        for right in unique[left_index + 1 :]:
            if right == left or right.startswith(f"{left}/") or left.startswith(f"{right}/"):
                raise AgentBundleError("agent_guidance_directory_conflict", "native guidance directories must be disjoint")


def _mcp_resource_file(server: ResolvedMcpServer) -> str:
    if server.transport == "stdio":
        server_doc: dict[str, Any] = {"type": "stdio", "command": server.command}
        if server.args:
            server_doc["args"] = list(server.args)
        if server.env_refs:
            server_doc["env"] = {key: {"fromEnv": value} for key, value in sorted(server.env_refs.items(), key=lambda pair: _utf16_key(pair[0]))}
    else:
        server_doc = {"type": "http", "url": server.endpoint}
        if server.header_refs:
            server_doc["headers"] = {key: {"fromEnv": value} for key, value in sorted(server.header_refs.items(), key=lambda pair: _utf16_key(pair[0]))}
    return canonical_json_file({"kind": "mcp", "id": server.bundle_id, "server": server_doc})


def _bundle_path_for_internal(path: str) -> str:
    segments = path.split("/")
    if segments[0] == "skill":
        return f"resources/skills/{segments[1]}/{'/'.join(segments[2:])}"
    if segments[0] == "command":
        return f"resources/commands/{segments[1]}"
    return f"resources/hooks/{segments[1]}"


def _add_file(files: dict[str, str], path: str, content: str) -> None:
    lowered = {existing.lower() for existing in files}
    if path.lower() in lowered:
        raise AgentBundleError("agent_bundle_duplicate_path", f"bundle file path {path} collides with another file")
    files[path] = content


def _validate_bundle_path(path: Any) -> str:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LENGTH:
        raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path must be a bounded non-empty relative path")
    if "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path must be a relative POSIX path")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path) or "\x00" in path:
        raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path contains a control character")
    if posixpath.normpath(path) != path:
        raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path must be normalised")
    segments = path.split("/")
    if any(segment in {"", ".", ".."} or segment.startswith(".") for segment in segments):
        raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path contains an unsafe segment")
    if path == "config.jsonc":
        return path
    if len(segments) == 2 and segments[0] == "personas" and path.endswith(".yaml"):
        return path
    if segments[0] == "resources" and len(segments) >= 3:
        kind = segments[1]
        leaf_count = len(segments) - 2
        if kind == "skills":
            return path
        if kind in _RESOURCE_SINGLE_FILE_KINDS and leaf_count == 1:
            return path
    raise AgentBundleError("agent_bundle_path_unsafe", "bundle file path is outside the supported .farna source layout")


def _contains_secret_reference(content: str) -> bool:
    lowered = content.lower()
    if "secretref://" in lowered:
        return True
    if _TEMPLATE_SECRET_RE.search(content):
        return True
    return _QUOTED_SECRET_KEY_RE.search(content) is not None or _YAML_SECRET_KEY_RE.search(content) is not None


def _validate_bundle_content(content: Any) -> str:
    if not isinstance(content, str):
        raise AgentBundleError("agent_bundle_invalid", "bundle file content must be a string")
    if "\x00" in content:
        raise AgentBundleError("agent_bundle_invalid", "bundle file content contains a NUL character")
    try:
        content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AgentBundleError("agent_bundle_invalid", "bundle file content must be valid UTF-8 text") from exc
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise AgentBundleError("agent_bundle_too_large", "bundle file content exceeds the per-file size cap")
    if _contains_secret_reference(content):
        raise AgentBundleError("agent_bundle_secret_reference", "bundle file content contains a secret reference or vault key name")
    if contains_literal_secret(content):
        raise AgentBundleError("agent_bundle_literal_secret", "bundle file content contains a credential-shaped literal")
    return content


def validate_runner_bundle(bundle: Any, *, canonical_text: str | None = None) -> dict[str, Any]:
    """Validate a runner-facing bundle against the strict shared bootstrapper contract."""
    if not isinstance(bundle, Mapping):
        raise AgentBundleError("agent_bundle_invalid", "bundle must be a JSON object")
    if "schemaVersion" not in bundle:
        raise AgentBundleError("agent_bundle_invalid", "bundle must declare schemaVersion")
    raw_version = bundle["schemaVersion"]
    if type(raw_version) is not int or raw_version != BUNDLE_SCHEMA_VERSION:
        if isinstance(raw_version, (int, str)) and not isinstance(raw_version, bool):
            raise AgentBundleError("agent_bundle_unsupported_schema", "unsupported bundle schemaVersion")
        raise AgentBundleError("agent_bundle_invalid", "bundle schemaVersion must be an integer")
    if set(bundle.keys()) != _BUNDLE_IDENTITY_KEYS:
        raise AgentBundleError("agent_bundle_invalid", "bundle must contain exactly the schema fields")
    agent_id = bundle.get("agentId")
    agent_version_id = bundle.get("agentVersionId")
    harness = bundle.get("harness")
    persona_id = bundle.get("personaId")
    model_id = bundle.get("modelId")
    if not isinstance(agent_id, str) or not SAFE_ID_RE.fullmatch(agent_id):
        raise AgentBundleError("agent_bundle_invalid", "bundle agentId must be a safe identifier")
    if not isinstance(agent_version_id, str) or not SAFE_ID_RE.fullmatch(agent_version_id):
        raise AgentBundleError("agent_bundle_invalid", "bundle agentVersionId must be a safe identifier")
    if not isinstance(harness, str) or harness not in HARNESS_TARGETS:
        raise AgentBundleError("agent_bundle_invalid", "bundle harness must be a supported target")
    if not isinstance(persona_id, str) or not ID_RE.fullmatch(persona_id) or len(persona_id) > 64:
        raise AgentBundleError("agent_bundle_invalid", "bundle personaId must be a lower-case kebab-case identifier")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 256:
        raise AgentBundleError("agent_bundle_invalid", "bundle modelId must be 1..256 characters")
    files = bundle.get("files")
    if not isinstance(files, list) or not files:
        raise AgentBundleError("agent_bundle_invalid", "bundle files must be a non-empty array")
    if len(files) > MAX_RESOURCE_FILES:
        raise AgentBundleError("agent_bundle_too_large", "bundle carries too many files")
    previous = ""
    seen: set[str] = set()
    for file_entry in files:
        if not isinstance(file_entry, Mapping) or set(file_entry.keys()) != _BUNDLE_FILE_KEYS:
            raise AgentBundleError("agent_bundle_invalid", "bundle file entries must contain exactly path and content")
        path = _validate_bundle_path(file_entry["path"])
        _validate_bundle_content(file_entry["content"])
        if previous and _utf16_key(previous) >= _utf16_key(path):
            raise AgentBundleError("agent_bundle_invalid", "bundle files must be sorted by path with no duplicates")
        if path.lower() in seen:
            raise AgentBundleError("agent_bundle_invalid", "bundle contains a case-colliding path")
        previous = path
        seen.add(path.lower())
    resolved_text = canonical_json(bundle)
    if canonical_text is not None and canonical_text != resolved_text:
        raise AgentBundleError("agent_bundle_not_canonical", "bundle text is not canonical JSON")
    if len(resolved_text.encode("utf-8")) > MAX_BUNDLE_BYTES:
        raise AgentBundleError("agent_bundle_too_large", "bundle exceeds the size cap")
    return dict(bundle)


def _build_runner_bundle(composition: ResolvedComposition, identity: AgentIdentity, resolved_model_id: str) -> RunnerBundle:
    _validate_identity(identity)
    _validate_composition_matches_identity(composition, identity)
    model_id = _validate_model_id(resolved_model_id)
    harness = composition.harness
    if harness is None:
        raise AgentBundleError("agent_harness_missing", "resolved composition has no harness target")
    if harness not in HARNESS_TARGETS:
        raise AgentBundleError("agent_harness_unsupported", "harness target is not supported")
    model_class = composition.model_class
    if model_class is None:
        raise AgentBundleError("agent_model_class_missing", "resolved composition has no model class")
    _assert_native_directories_disjoint(composition.guidance_snippets)
    always_guidance_bytes = sum(len(entry.body.encode("utf-8")) for entry in composition.guidance_snippets if entry.config_json.get("load") == "always")
    if always_guidance_bytes > GUIDANCE_ALWAYS_MAX_BYTES:
        raise AgentBundleError("agent_guidance_size_exceeded", "always-on guidance exceeds the root AGENTS.md ceiling")
    files: dict[str, str] = {}
    resources: list[str] = []
    for snippet in composition.role_snippets:
        _add_file(files, f"resources/rules/{snippet.slug}.md", _rule_file(snippet))
        resources.append(f"rule/{snippet.slug}")
    for snippet in composition.guidance_snippets:
        display_name = snippet.name if snippet.name is not None else snippet.slug
        _add_file(files, f"resources/guidance/{snippet.slug}.md", _guidance_file(snippet, display_name))
        resources.append(f"guidance/{snippet.slug}")
    for server in composition.mcp_servers:
        _add_file(files, f"resources/mcp/{server.bundle_id}.jsonc", _mcp_resource_file(server))
        resources.append(f"mcp/{server.bundle_id}")
    if composition.permissions:
        permission_id = validate_identifier(identity.persona_id, "permission resource id")
        _add_file(files, f"resources/permissions/{permission_id}.jsonc", canonical_json_file({"kind": "permission", "id": permission_id, "tools": dict(composition.permissions)}))
        resources.append(f"permission/{permission_id}")
    for entry in composition.files:
        _add_file(files, _bundle_path_for_internal(entry.path), entry.content)
    skill_ids = sorted({entry.path.split("/")[1] for entry in composition.files if entry.path.startswith("skill/")}, key=_utf16_key)
    for skill_id in skill_ids:
        if f"resources/skills/{skill_id}/SKILL.md" not in files:
            raise AgentBundleError("agent_file_skill_missing_skill_md", f"skill {skill_id} must include SKILL.md")
        resources.append(f"skill/{skill_id}")
    command_ids = sorted({entry.path.split("/")[1][:-3] for entry in composition.files if entry.path.startswith("command/")}, key=_utf16_key)
    resources.extend(f"command/{command_id}" for command_id in command_ids)
    hook_ids = sorted({entry.path.split("/")[1][:-6] for entry in composition.files if entry.path.startswith("hook/")}, key=_utf16_key)
    resources.extend(f"hook/{hook_id}" for hook_id in hook_ids)
    if len(resources) > MAX_PERSONA_RESOURCES:
        raise AgentBundleError("agent_bundle_too_many_resources", "persona resource count exceeds the source schema cap")
    persona_doc = {
        "kind": "persona",
        "id": identity.persona_id,
        "displayName": identity.display_name,
        "purpose": identity.purpose,
        "model": model_class,
        "resources": resources,
    }
    _add_file(files, f"personas/{identity.persona_id}.yaml", _yaml_document(persona_doc))
    _add_file(files, "config.jsonc", canonical_json_file({"schemaVersion": 1, "targets": {harness: {"active": identity.persona_id}}, "models": {model_class: {harness: model_id}}}))
    bundle_files = [{"path": path, "content": files[path]} for path in sorted(files, key=_utf16_key)]
    bundle: dict[str, Any] = {
        "schemaVersion": BUNDLE_SCHEMA_VERSION,
        "agentId": identity.agent_id,
        "agentVersionId": identity.agent_version_id,
        "harness": harness,
        "personaId": identity.persona_id,
        "modelId": model_id,
        "files": bundle_files,
    }
    raw = canonical_json_bytes(bundle)
    bundle_digest = sha256_hex(raw)
    verify_bundle_bytes(raw, expect_digest=bundle_digest, agent_version_id=identity.agent_version_id)
    return RunnerBundle(bundle=bundle, bundle_text=raw.decode("utf-8"), bundle_digest=bundle_digest)


def build_runner_bundle(composition: ResolvedComposition, identity: AgentIdentity, resolved_model_id: str) -> RunnerBundle:
    """Project a resolved composition into the canonical runner-facing bundle and digest."""
    return _build_runner_bundle(composition, identity, resolved_model_id)


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result or key == "__proto__":
            raise ValueError("duplicate or forbidden JSON key")
        result[key] = value
    return result


def verify_bundle_bytes(raw: bytes, *, expect_digest: str, agent_version_id: str) -> dict[str, Any]:
    """Verify raw canonical bundle bytes: bounded size, raw-byte digest, strict JSON, schema and identity."""
    if not isinstance(raw, bytes):
        raise AgentBundleError("agent_bundle_invalid", "bundle response must be raw bytes")
    if len(raw) > MAX_BUNDLE_BYTES:
        raise AgentBundleError("agent_bundle_too_large", "bundle response exceeds the size cap")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expect_digest:
        raise AgentBundleError("agent_bundle_digest_mismatch", "raw bundle bytes do not match the expected digest")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AgentBundleError("agent_bundle_invalid_utf8", "bundle response is not valid UTF-8") from exc
    if text.startswith("\ufeff"):
        raise AgentBundleError("agent_bundle_invalid", "bundle response must not start with a BOM")
    try:
        parsed = json.loads(text, object_pairs_hook=_strict_object, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise AgentBundleError("agent_bundle_invalid", "bundle response is not strict JSON") from exc
    try:
        canonical = canonical_json(parsed)
    except AgentBundleError as exc:
        raise AgentBundleError("agent_bundle_invalid", "bundle response could not be canonicalised") from exc
    if canonical != text:
        raise AgentBundleError("agent_bundle_not_canonical", "bundle response is not canonical JSON")
    validated = validate_runner_bundle(parsed, canonical_text=text)
    if validated["agentVersionId"] != agent_version_id:
        raise AgentBundleError("agent_bundle_invalid", "bundle names a different agent version than requested")
    return validated
