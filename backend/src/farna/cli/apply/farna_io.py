"""Deterministic ``.farna`` export and import for ``farna-control apply``.

Export writes the API's flattened ``.farna`` source tree under a resolved root
directory, refusing unsafe paths, path collisions, and any file carrying a
secret reference or credential-shaped literal. Import parses a local tree with
strict YAML/JSONC parsing and path safety, maps supported resources to an
:class:`ApplyConfig`, and fails loudly on unsupported kinds or unresolved
references.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError

from farna.cli.apply.models import (
    AgentEntity,
    AgentVersionEntity,
    ApplyAgentParentRef,
    ApplyConfig,
    EntitySet,
    SnippetEntity,
)
from farna.core.agent_composition import (
    HARNESS_TARGETS,
    MAX_FILE_BYTES,
    MAX_PATH_LENGTH,
    MAX_RESOURCE_FILES,
    AgentCompositionError,
    contains_literal_secret,
    validate_identifier,
)

if TYPE_CHECKING:
    from farna.cli.apply.executor import ApplyExecutor

EXPORT_MANIFEST_NAME = "export-manifest.json"
EXPORT_FORMAT = "farna"
_JSONC_SUFFIX = ".jsonc"
_YAML_SUFFIX = ".yaml"
_CONFIG_FILENAME = "config.jsonc"
MAX_IMPORT_FILES = MAX_RESOURCE_FILES
MAX_IMPORT_TOTAL_BYTES = 8 * 1024 * 1024
_ALLOWED_TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".json",
        _JSONC_SUFFIX,
        _YAML_SUFFIX,
        ".yml",
        ".txt",
        ".sh",
        ".py",
        ".ts",
        ".js",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".html",
        ".css",
        ".xml",
        ".sql",
    }
)
_ALLOWED_ROOT_FILES = frozenset({_CONFIG_FILENAME, EXPORT_MANIFEST_NAME, "lock.json"})
_RESOURCE_DIRS = {"rules": "rule", "guidance": "guidance", "permissions": "permission", "mcp": "mcp", "skills": "skill"}
_RESOURCE_REF_KINDS = frozenset({"rule", "guidance", "permission", "mcp", "skill"})
_SECRET_REFERENCE_PATTERNS = (
    re.compile(r"secretref://", re.IGNORECASE),
    re.compile(r"\{\{\s*secrets\.", re.IGNORECASE),
    re.compile(r'"(?:secretref|secretrefs|secret_ref|secret_refs|vaultkey|vaultkeys|vault_key|vault_keys)"\s*:', re.IGNORECASE),
    re.compile(r"(?im)^[ \t]*(?:secretref|secretrefs|secret_ref|secret_refs|vaultkey|vaultkeys|vault_key|vault_keys)[ \t]*:"),
)
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*\Z")
_PERMISSION_RANK = {"allow": 1, "ask": 2, "deny": 3}


class FarnaIOError(ValueError):
    """Raised when a ``.farna`` tree or export payload is invalid or unsafe."""


def _contains_secret_reference(text: str) -> bool:
    return any(pattern.search(text) is not None for pattern in _SECRET_REFERENCE_PATTERNS)


def validate_safe_relative_path(path: Any, *, label: str = "path") -> str:
    """Validate one normalised relative POSIX path inside the export/import root."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LENGTH:
        msg = f"{label} must be a bounded non-empty relative path"
        raise FarnaIOError(msg)
    if "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        msg = f"{label} {path!r} must be a relative POSIX path"
        raise FarnaIOError(msg)
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        msg = f"{label} {path!r} contains a control character"
        raise FarnaIOError(msg)
    if posixpath.normpath(path) != path:
        msg = f"{label} {path!r} must be a normalised relative path"
        raise FarnaIOError(msg)
    segments = path.split("/")
    if any(segment in {"", ".", ".."} or segment.startswith(".") for segment in segments):
        msg = f"{label} {path!r} contains an unsafe segment"
        raise FarnaIOError(msg)
    return path


def _validate_export_layout(path: str) -> None:  # NOSONAR S3776 - one .farna export-layout validation contract over documented path kinds
    """Validate that an export path belongs to the supported .farna layout."""
    segments = path.split("/")
    if path == _CONFIG_FILENAME:
        return
    if len(segments) == 2 and segments[0] == "personas" and segments[1].endswith(_YAML_SUFFIX):
        _require_identifier(segments[1][:-5], field="persona id", path=path)
        return
    if len(segments) >= 3 and segments[0] == "resources":
        directory = segments[1]
        if directory in ("rules", "guidance"):
            if len(segments) != 3 or not segments[2].endswith(".md"):
                msg = f"export file {path}: {directory} resources must be a single Markdown file"
                raise FarnaIOError(msg)
            _require_identifier(segments[2][:-3], field=f"{directory} id", path=path)
            return
        if directory in ("permissions", "mcp"):
            if len(segments) != 3 or not segments[2].endswith(_JSONC_SUFFIX):
                msg = f"export file {path}: {directory} resources must be a single JSONC file"
                raise FarnaIOError(msg)
            _require_identifier(segments[2][:-6], field=f"{directory} id", path=path)
            return
        if directory == "skills":
            if len(segments) < 4:
                msg = f"export file {path}: skill files must sit under resources/skills/<id>/"
                raise FarnaIOError(msg)
            _require_identifier(segments[2], field="skill id", path=path)
            suffix = Path(segments[-1]).suffix.lower()
            if suffix not in _ALLOWED_TEXT_SUFFIXES:
                msg = f"export file {path}: skill file extension {suffix or '<none>'!r} is not an allowed text extension"
                raise FarnaIOError(msg)
            return
        msg = f"export file {path}: unsupported .farna resource kind {directory!r}"
        raise FarnaIOError(msg)
    msg = f"export file {path}: path is outside the supported .farna layout"
    raise FarnaIOError(msg)


def parse_jsonc(text: str, *, path: str) -> Any:  # NOSONAR S3776 - one strict JSONC lexer and parser over the documented token arms
    """Parse JSONC (line/block comments and trailing commas) into JSON values."""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escape = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            index += 2
            while index < length and text[index] not in "\r\n":
                index += 1
            out.append(" ")
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end == -1:
                msg = f"{path}: unterminated block comment"
                raise FarnaIOError(msg)
            index = end + 2
            out.append(" ")
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < length and text[lookahead] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    try:
        return json.loads("".join(out))
    except json.JSONDecodeError as exc:
        msg = f"{path}: invalid JSONC ({exc.msg})"
        raise FarnaIOError(msg) from None


def _validate_export_file(path: str, content: Any) -> str:
    safe_path = validate_safe_relative_path(path, label="export path")
    if not isinstance(content, str):
        msg = f"export file {safe_path}: content must be a string"
        raise FarnaIOError(msg)
    if "\x00" in content or content.startswith("\ufeff"):
        msg = f"export file {safe_path}: content must be UTF-8 text without a NUL or BOM"
        raise FarnaIOError(msg)
    try:
        content.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"export file {safe_path}: content must be valid UTF-8"
        raise FarnaIOError(msg) from exc
    if _contains_secret_reference(content) or contains_literal_secret(content):
        msg = f"export file {safe_path}: refusing secret reference or credential-shaped content"
        raise FarnaIOError(msg)
    return content


def validate_export_files(payload: dict[str, Any]) -> dict[str, str]:
    """Validate an export API response and return path -> content."""
    if not isinstance(payload, Mapping):
        msg = "export response must be an object"
        raise FarnaIOError(msg)
    if payload.get("format") != EXPORT_FORMAT:
        msg = f"export format must be {EXPORT_FORMAT!r}"
        raise FarnaIOError(msg)
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        msg = "export response carries no files"
        raise FarnaIOError(msg)
    resolved: dict[str, str] = {}
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, Mapping):
            msg = "export file entry must be an object"
            raise FarnaIOError(msg)
        safe_path = validate_safe_relative_path(entry.get("path"), label="export path")
        _validate_export_layout(safe_path)
        if safe_path.lower() in seen:
            msg = f"export contains case-colliding path {safe_path!r}"
            raise FarnaIOError(msg)
        seen.add(safe_path.lower())
        resolved[safe_path] = _validate_export_file(safe_path, entry.get("content"))
    return resolved


def _require_export_digest(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value or len(value) > 256:
        msg = f"export response field {field!r} must be a bounded string"
        raise FarnaIOError(msg)
    return value


def _validated_mcp_tools_hashes(mcp_tools_hashes: Mapping[str, Any]) -> dict[str, str]:
    validated: dict[str, str] = {}
    for resource_id, tools_hash in mcp_tools_hashes.items():
        if not isinstance(resource_id, str) or not resource_id:
            msg = "mcp_tools_hashes keys must be non-empty resource ids"
            raise FarnaIOError(msg)
        if not isinstance(tools_hash, str) or len(tools_hash) != 64 or any(char not in "0123456789abcdef" for char in tools_hash):
            msg = f"mcp_tools_hashes[{resource_id!r}] must be a 64-character lower-case hex digest"
            raise FarnaIOError(msg)
        validated[resource_id] = tools_hash
    return validated


def render_export_manifest(payload: Mapping[str, Any], *, mcp_tools_hashes: Mapping[str, Any] | None = None) -> str:
    """Render the deterministic export manifest (no secret material)."""
    files = validate_export_files(dict(payload))
    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "format": EXPORT_FORMAT,
        "agent_id": _require_export_digest(payload, "agent_id"),
        "agent_version_id": _require_export_digest(payload, "agent_version_id"),
        "version_no": int(payload.get("version_no") or 0),
        "bundle_digest": _require_export_digest(payload, "bundle_digest"),
        "files": sorted(files),
    }
    pins = mcp_tools_hashes if mcp_tools_hashes is not None else payload.get("mcp_tools_hashes")
    if pins is not None:
        if not isinstance(pins, Mapping):
            msg = "mcp_tools_hashes must be an object"
            raise FarnaIOError(msg)
        manifest["mcp_tools_hashes"] = _validated_mcp_tools_hashes(pins)
    return json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _safe_output_target(root: Path, relative: str) -> Path:  # NOSONAR S3776 - one output-path containment check over relative, absolute and resolved arms
    current = root
    segments = relative.split("/")
    for position, segment in enumerate(segments):
        current = current / segment
        if current.exists() or current.is_symlink():
            if current.is_symlink():
                msg = f"refusing to write export through symlink {current}"
                raise FarnaIOError(msg)
            if position < len(segments) - 1 and not current.is_dir():
                msg = f"export path parent {current} is not a directory"
                raise FarnaIOError(msg)
            if position == len(segments) - 1 and current.is_dir():
                msg = f"export target {current} is a directory"
                raise FarnaIOError(msg)
            if position == len(segments) - 1:
                msg = f"refusing to overwrite existing export file {current}"
                raise FarnaIOError(msg)
    return current


def write_farna_export(
    output_dir: Path,
    payload: dict[str, Any],
    *,
    mcp_tools_hashes: Mapping[str, Any] | None = None,
) -> list[str]:
    """Write a validated export tree plus its deterministic manifest."""
    files = validate_export_files(payload)
    mcp_resource_ids = sorted({path.split("/")[2][:-6] for path in files if path.startswith("resources/mcp/")})
    raw_pins = mcp_tools_hashes if mcp_tools_hashes is not None else payload.get("mcp_tools_hashes")
    pin_map = _validated_mcp_tools_hashes(raw_pins) if isinstance(raw_pins, Mapping) else {}
    missing_pins = [resource_id for resource_id in mcp_resource_ids if resource_id not in pin_map]
    if missing_pins:
        msg = f"exported MCP resource(s) {missing_pins} have no tools_hash pin; refusing to write an export that cannot round-trip its pins"
        raise FarnaIOError(msg)
    manifest = render_export_manifest(payload, mcp_tools_hashes=mcp_tools_hashes)
    files[EXPORT_MANIFEST_NAME] = manifest
    if output_dir.exists() and output_dir.is_symlink():
        msg = f"refusing to write export into symlink {output_dir}"
        raise FarnaIOError(msg)
    if output_dir.exists() and not output_dir.is_dir():
        msg = f"export output {output_dir} is not a directory"
        raise FarnaIOError(msg)
    output_dir.mkdir(parents=True, exist_ok=True)
    root = output_dir.resolve()
    targets = {relative: _safe_output_target(root, relative) for relative in sorted(files)}
    written: list[str] = []
    for relative, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[relative].encode("utf-8"))
        written.append(relative)
    return written


def export_agent_tree(
    executor: ApplyExecutor,
    *,
    slug: str,
    version: str | None,
    output_dir: Path,
) -> list[str]:
    """Fetch one agent version's export from the API and write it to disk."""
    agents = executor._get_paginated("/agents")
    matches = [item for item in agents if item.get("slug") == slug]
    if not matches:
        msg = f"agent slug {slug!r} not found in target org"
        raise FarnaIOError(msg)
    if len(matches) > 1:
        msg = f"agent slug {slug!r} is ambiguous ({len(matches)} matches)"
        raise FarnaIOError(msg)
    params: dict[str, Any] = {"format": EXPORT_FORMAT}
    if version is not None:
        params["version"] = version
    agent_id = str(matches[0]["id"])
    payload = executor._get(f"/agents/{agent_id}/export", params=params)
    files = validate_export_files(payload)
    mcp_resource_ids = sorted({path.split("/")[2][:-6] for path in files if path.startswith("resources/mcp/")})
    mcp_tools_hashes: dict[str, str] | None = None
    if mcp_resource_ids:
        version_id = payload.get("agent_version_id")
        if not isinstance(version_id, str) or not version_id:
            msg = "export response carries no agent_version_id for MCP tools_hash pinning"
            raise FarnaIOError(msg)
        detail = executor._get(f"/agents/{agent_id}/versions/{version_id}/preview")
        resolved = detail.get("resolved_json")
        if not isinstance(resolved, Mapping):
            msg = "agent version preview carries no resolved_json for MCP tools_hash pinning"
            raise FarnaIOError(msg)
        servers = resolved.get("mcpServers")
        if not isinstance(servers, list):
            msg = "agent version resolved model carries no mcpServers list for MCP tools_hash pinning"
            raise FarnaIOError(msg)
        pins = {str(server.get("bundleId")): str(server.get("toolsHash")) for server in servers if isinstance(server, Mapping) and isinstance(server.get("bundleId"), str) and isinstance(server.get("toolsHash"), str)}
        missing = sorted(resource_id for resource_id in mcp_resource_ids if resource_id not in pins)
        if missing:
            msg = f"cannot preserve MCP tools_hash pin(s) for {missing} in the exported tree"
            raise FarnaIOError(msg)
        mcp_tools_hashes = {resource_id: pins[resource_id] for resource_id in mcp_resource_ids}
    return write_farna_export(output_dir, payload, mcp_tools_hashes=mcp_tools_hashes)


def _split_frontmatter(text: str, path: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        msg = f"{path}: missing YAML frontmatter"
        raise FarnaIOError(msg)
    end = text.find("\n---", 4)
    if end == -1:
        msg = f"{path}: unterminated YAML frontmatter"
        raise FarnaIOError(msg)
    frontmatter_text = text[4:end]
    after = text[end + 4 :]
    if not after:
        body = ""
    elif after.startswith("\n"):
        body = after[1:]
    elif after.startswith("\r\n"):
        body = after[2:]
    else:
        msg = f"{path}: malformed frontmatter delimiter"
        raise FarnaIOError(msg)
    try:
        parsed = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError as exc:
        msg = f"{path}: invalid YAML frontmatter ({exc})"
        raise FarnaIOError(msg) from None
    if not isinstance(parsed, dict):
        msg = f"{path}: frontmatter must be a mapping"
        raise FarnaIOError(msg)
    return parsed, body


def _require_identifier(value: Any, *, field: str, path: str) -> str:
    try:
        return validate_identifier(value, field)
    except AgentCompositionError as exc:
        raise FarnaIOError(f"{path}: {exc.code}: {exc.detail}") from None


def _validate_model(model_cls: Any, payload: dict[str, Any], *, path: str) -> Any:
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        msg = f"{path}: {exc}"
        raise FarnaIOError(msg) from None


def _read_text(root: Path, relative: str, *, total_bytes: int) -> tuple[str, int]:
    path = root / relative
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        msg = f"{relative}: cannot read file ({exc})"
        raise FarnaIOError(msg) from None
    if len(data) > MAX_FILE_BYTES:
        msg = f"{relative}: file exceeds the per-file size cap"
        raise FarnaIOError(msg)
    if total_bytes + len(data) > MAX_IMPORT_TOTAL_BYTES:
        msg = f"{relative}: import tree exceeds the total size cap"
        raise FarnaIOError(msg)
    if b"\x00" in data:
        msg = f"{relative}: file contains a NUL byte"
        raise FarnaIOError(msg)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{relative}: file is not valid UTF-8 ({exc})"
        raise FarnaIOError(msg) from None
    if text.startswith("\ufeff"):
        msg = f"{relative}: file must not start with a UTF-8 BOM"
        raise FarnaIOError(msg)
    return text, total_bytes + len(data)


def _walk_import_tree(root: Path) -> dict[str, str]:  # NOSONAR S3776 - one import-tree walk with documented directory and file arm checks
    if root.is_symlink() or not root.is_dir():
        msg = f"import root {root} is not a regular directory"
        raise FarnaIOError(msg)
    relative_files: dict[str, str] = {}
    total_bytes = 0
    import os

    for current_dir, dir_names, file_names in os.walk(root, followlinks=False):
        current_path = Path(current_dir)
        for directory in dir_names:
            candidate = current_path / directory
            if candidate.is_symlink():
                msg = f"{candidate}: symlinks are not allowed in a .farna import tree"
                raise FarnaIOError(msg)
        for filename in file_names:
            candidate = current_path / filename
            if candidate.is_symlink():
                msg = f"{candidate}: symlinks are not allowed in a .farna import tree"
                raise FarnaIOError(msg)
            relative = candidate.relative_to(root).as_posix()
            validate_safe_relative_path(relative, label="import path")
            suffix = candidate.suffix.lower()
            if suffix not in _ALLOWED_TEXT_SUFFIXES:
                msg = f"{relative}: file extension {suffix or '<none>'!r} is not an allowed text extension"
                raise FarnaIOError(msg)
            if len(relative_files) >= MAX_IMPORT_FILES:
                msg = f"import tree exceeds the {MAX_IMPORT_FILES}-file cap"
                raise FarnaIOError(msg)
            text, total_bytes = _read_text(root, relative, total_bytes=total_bytes)
            relative_files[relative] = text
    if not relative_files:
        msg = f"import root {root} contains no files"
        raise FarnaIOError(msg)
    return relative_files


def _parse_config(files: dict[str, str]) -> tuple[str, dict[str, dict[str, Any]]]:
    if _CONFIG_FILENAME not in files:
        msg = "config.jsonc: missing .farna config"
        raise FarnaIOError(msg)
    parsed = parse_jsonc(files[_CONFIG_FILENAME], path=_CONFIG_FILENAME)
    if not isinstance(parsed, dict):
        msg = "config.jsonc: config must be an object"
        raise FarnaIOError(msg)
    if parsed.get("schemaVersion") != 1:
        msg = "config.jsonc: schemaVersion must be 1"
        raise FarnaIOError(msg)
    targets = parsed.get("targets")
    if not isinstance(targets, dict) or len(targets) != 1:
        msg = "config.jsonc: targets must name exactly one harness target for import"
        raise FarnaIOError(msg)
    harness = next(iter(targets))
    if harness not in HARNESS_TARGETS:
        msg = f"config.jsonc: harness target {harness!r} is not supported"
        raise FarnaIOError(msg)
    models_raw = parsed.get("models")
    if models_raw is None:
        models_raw = {}
    if not isinstance(models_raw, dict):
        msg = "config.jsonc: models must be an object"
        raise FarnaIOError(msg)
    models: dict[str, dict[str, Any]] = {}
    for class_name, mapping in models_raw.items():
        if not isinstance(class_name, str) or not isinstance(mapping, dict):
            msg = "config.jsonc: each model class must map targets to concrete ids"
            raise FarnaIOError(msg)
        models[class_name] = mapping
    return harness, models


def _parse_personas(files: dict[str, str]) -> dict[str, dict[str, Any]]:  # NOSONAR S3776 - one persona-file parser over documented YAML and identity arms
    personas: dict[str, dict[str, Any]] = {}
    seen_paths: dict[str, str] = {}
    for relative, text in sorted(files.items()):
        if not relative.startswith("personas/"):
            continue
        rest = relative[len("personas/") :]
        if "/" in rest:
            msg = f"{relative}: persona files must sit directly under personas/"
            raise FarnaIOError(msg)
        suffix = Path(rest).suffix.lower()
        if suffix not in (_YAML_SUFFIX, ".yml"):
            msg = f"{relative}: persona file must be YAML"
            raise FarnaIOError(msg)
        stem = Path(rest).stem
        _require_identifier(stem, field="persona id", path=relative)
        if stem in seen_paths:
            msg = f"{relative}: duplicate persona id {stem!r} (already declared by {seen_paths[stem]})"
            raise FarnaIOError(msg)
        seen_paths[stem] = relative
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            msg = f"{relative}: invalid YAML ({exc})"
            raise FarnaIOError(msg) from None
        if not isinstance(parsed, dict):
            msg = f"{relative}: persona must be a mapping"
            raise FarnaIOError(msg)
        allowed_keys = {"kind", "id", "displayName", "purpose", "model", "extends", "resources"}
        unknown = sorted(set(parsed) - allowed_keys)
        if unknown:
            msg = f"{relative}: unsupported persona field(s) {unknown}"
            raise FarnaIOError(msg)
        if parsed.get("kind") != "persona":
            msg = f"{relative}: kind must be persona"
            raise FarnaIOError(msg)
        if parsed.get("id") != stem:
            msg = f"{relative}: persona id {parsed.get('id')!r} must match the file name {stem!r}"
            raise FarnaIOError(msg)
        display_name = parsed.get("displayName")
        purpose = parsed.get("purpose")
        if not isinstance(display_name, str) or not display_name.strip():
            msg = f"{relative}: displayName is required"
            raise FarnaIOError(msg)
        if not isinstance(purpose, str) or not purpose.strip():
            msg = f"{relative}: purpose is required"
            raise FarnaIOError(msg)
        model = parsed.get("model")
        if model is not None and not isinstance(model, str):
            msg = f"{relative}: model must be a string model class"
            raise FarnaIOError(msg)
        extends = parsed.get("extends")
        if extends is not None:
            if not isinstance(extends, str):
                msg = f"{relative}: extends must be a persona id string"
                raise FarnaIOError(msg)
            _require_identifier(extends, field="extends persona", path=relative)
        resources = parsed.get("resources")
        if resources is None:
            resources = []
        if not isinstance(resources, list) or any(not isinstance(item, str) for item in resources):
            msg = f"{relative}: resources must be a list of kind/id strings"
            raise FarnaIOError(msg)
        personas[stem] = {
            "path": relative,
            "displayName": display_name.strip(),
            "purpose": purpose.strip(),
            "model": model,
            "extends": extends,
            "resources": list(resources),
        }
    if not personas:
        msg = "personas: import tree declares no personas"
        raise FarnaIOError(msg)
    return personas


def _parse_export_manifest(files: dict[str, str]) -> dict[str, str]:
    if EXPORT_MANIFEST_NAME not in files:
        return {}
    try:
        parsed = json.loads(files[EXPORT_MANIFEST_NAME])
    except ValueError as exc:
        msg = f"{EXPORT_MANIFEST_NAME}: invalid JSON ({exc})"
        raise FarnaIOError(msg) from None
    if not isinstance(parsed, dict):
        msg = f"{EXPORT_MANIFEST_NAME}: manifest must be a JSON object"
        raise FarnaIOError(msg)
    raw_pins = parsed.get("mcp_tools_hashes")
    if raw_pins is None:
        return {}
    if not isinstance(raw_pins, dict):
        msg = f"{EXPORT_MANIFEST_NAME}: mcp_tools_hashes must be an object"
        raise FarnaIOError(msg)
    try:
        return _validated_mcp_tools_hashes(raw_pins)
    except FarnaIOError as exc:
        raise FarnaIOError(f"{EXPORT_MANIFEST_NAME}: {exc}") from None


def _parse_resource_files(files: dict[str, str], mcp_tools_hashes: Mapping[str, str]) -> dict[str, Any]:  # NOSONAR S3776 - one .farna resource-file parser over documented resource-kind arms
    rules: dict[str, dict[str, Any]] = {}
    guidance: dict[str, dict[str, Any]] = {}
    permissions: dict[str, dict[str, str]] = {}
    mcp: dict[str, dict[str, Any]] = {}
    skills: dict[str, dict[str, str]] = {}
    seen_resource_ids: dict[tuple[str, str], str] = {}
    seen_skill_paths: dict[tuple[str, str], str] = {}
    for relative, text in sorted(files.items()):
        if not relative.startswith("resources/"):
            continue
        parts = relative.split("/")
        if len(parts) < 3:
            msg = f"{relative}: files must sit under resources/<kind>/"
            raise FarnaIOError(msg)
        directory = parts[1]
        if directory not in _RESOURCE_DIRS:
            msg = f"{relative}: unsupported resource kind {directory!r}"
            raise FarnaIOError(msg)
        if directory == "skills":
            if len(parts) < 4:
                msg = f"{relative}: skill files must sit under resources/skills/<id>/"
                raise FarnaIOError(msg)
            skill_id = _require_identifier(parts[2], field="skill id", path=relative)
            subpath = "/".join(parts[3:])
            skill_key = (skill_id, subpath.casefold())
            if skill_key in seen_skill_paths:
                msg = f"{relative}: duplicate skill file path {subpath!r} for skill {skill_id!r} (already declared by {seen_skill_paths[skill_key]})"
                raise FarnaIOError(msg)
            seen_skill_paths[skill_key] = relative
            skills.setdefault(skill_id, {})[subpath] = text
            continue
        if len(parts) != 3:
            msg = f"{relative}: {directory} resources must be one file per resource"
            raise FarnaIOError(msg)
        filename = parts[2]
        stem = Path(filename).stem
        resource_id = _require_identifier(stem, field=f"{directory} id", path=relative)
        resource_key = (directory, resource_id)
        if resource_key in seen_resource_ids:
            msg = f"{relative}: duplicate {directory} resource id {resource_id!r} (already declared by {seen_resource_ids[resource_key]})"
            raise FarnaIOError(msg)
        seen_resource_ids[resource_key] = relative
        suffix = Path(filename).suffix.lower()
        if directory in ("rules", "guidance"):
            if suffix != ".md":
                msg = f"{relative}: {directory} resources must be Markdown"
                raise FarnaIOError(msg)
            frontmatter, body = _split_frontmatter(text, relative)
            kind_value = frontmatter.get("kind")
            if kind_value != _RESOURCE_DIRS[directory]:
                msg = f"{relative}: frontmatter kind must be {_RESOURCE_DIRS[directory]!r}"
                raise FarnaIOError(msg)
            if frontmatter.get("id") != resource_id:
                msg = f"{relative}: frontmatter id must match the file name {resource_id!r}"
                raise FarnaIOError(msg)
            if directory == "rules":
                unknown = sorted(set(frontmatter) - {"kind", "id", "displayName"})
                if unknown:
                    msg = f"{relative}: unsupported rule frontmatter field(s) {unknown}"
                    raise FarnaIOError(msg)
                display = frontmatter.get("displayName")
                if display is not None and (not isinstance(display, str) or not display.strip()):
                    msg = f"{relative}: displayName must be a non-empty string"
                    raise FarnaIOError(msg)
                rules[resource_id] = {"path": relative, "name": display.strip() if isinstance(display, str) else resource_id, "body": body}
            else:
                unknown = sorted(set(frontmatter) - {"kind", "id", "displayName", "load", "emit", "directory", "scope", "safety"})
                if unknown:
                    msg = f"{relative}: unsupported guidance frontmatter field(s) {unknown}"
                    raise FarnaIOError(msg)
                display = frontmatter.get("displayName")
                if display is not None and (not isinstance(display, str) or not display.strip()):
                    msg = f"{relative}: displayName must be a non-empty string"
                    raise FarnaIOError(msg)
                config_json = {key: frontmatter[key] for key in ("load", "emit", "directory", "scope", "safety") if key in frontmatter}
                guidance[resource_id] = {
                    "path": relative,
                    "name": display.strip() if isinstance(display, str) else resource_id,
                    "body": body,
                    "config_json": config_json,
                }
            continue
        if suffix != _JSONC_SUFFIX:
            msg = f"{relative}: {directory} resources must be JSONC"
            raise FarnaIOError(msg)
        parsed = parse_jsonc(text, path=relative)
        if not isinstance(parsed, dict):
            msg = f"{relative}: resource must be a JSON object"
            raise FarnaIOError(msg)
        if parsed.get("kind") != _RESOURCE_DIRS[directory]:
            msg = f"{relative}: kind must be {_RESOURCE_DIRS[directory]!r}"
            raise FarnaIOError(msg)
        if parsed.get("id") != resource_id:
            msg = f"{relative}: id must match the file name {resource_id!r}"
            raise FarnaIOError(msg)
        if directory == "permissions":
            unknown = sorted(set(parsed) - {"kind", "id", "tools"})
            if unknown:
                msg = f"{relative}: unsupported permission field(s) {unknown} (patterns/allowlist are not supported)"
                raise FarnaIOError(msg)
            tools = parsed.get("tools")
            if not isinstance(tools, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in tools.items()):
                msg = f"{relative}: permission tools must be a string mapping"
                raise FarnaIOError(msg)
            _validate_model(
                AgentVersionEntity,
                {"version": 1, "permissions": tools},
                path=relative,
            )
            permissions[resource_id] = dict(tools)
        else:
            _validate_mcp_resource(parsed, path=relative)
            tools_hash = mcp_tools_hashes.get(resource_id)
            if tools_hash is None:
                msg = f"{relative}: MCP resource {resource_id!r} has no tools_hash pin in {EXPORT_MANIFEST_NAME}; import refuses to silently pin the server's current tools_hash"
                raise FarnaIOError(msg)
            mcp[resource_id] = {"path": relative, "tools_hash": tools_hash}
    unknown_pins = sorted(set(mcp_tools_hashes) - set(mcp))
    if unknown_pins:
        msg = f"{EXPORT_MANIFEST_NAME}: mcp_tools_hashes names unknown MCP resource(s) {unknown_pins}"
        raise FarnaIOError(msg)
    for skill_id, skill_files in skills.items():
        if "SKILL.md" not in skill_files:
            msg = f"resources/skills/{skill_id}: skill must include SKILL.md"
            raise FarnaIOError(msg)
    return {
        "rules": rules,
        "guidance": guidance,
        "permissions": permissions,
        "mcp": mcp,
        "skills": skills,
    }


def _validate_mcp_resource(parsed: dict[str, Any], *, path: str) -> None:  # NOSONAR S3776 - one MCP resource validation contract over documented field arms
    if set(parsed) != {"kind", "id", "server"}:
        msg = f"{path}: MCP resource contains unsupported fields"
        raise FarnaIOError(msg)
    server = parsed.get("server")
    if not isinstance(server, dict):
        msg = f"{path}: MCP resource server must be an object"
        raise FarnaIOError(msg)
    transport = server.get("type")
    if transport == "stdio":
        if "headers" in server:
            msg = f"{path}: stdio MCP server cannot declare headers"
            raise FarnaIOError(msg)
        if set(server) - {"type", "command", "args", "env"}:
            msg = f"{path}: stdio MCP server contains unsupported fields"
            raise FarnaIOError(msg)
        command = server.get("command")
        if not isinstance(command, str) or not command:
            msg = f"{path}: stdio MCP server requires a command"
            raise FarnaIOError(msg)
        args = server.get("args", [])
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            msg = f"{path}: stdio MCP args must be a list of strings"
            raise FarnaIOError(msg)
        env = server.get("env", {})
        _validate_mcp_ref_map(env, field="env", path=path)
        return
    if transport == "http":
        if "env" in server:
            msg = f"{path}: http MCP server cannot declare env"
            raise FarnaIOError(msg)
        if set(server) - {"type", "url", "headers"}:
            msg = f"{path}: http MCP server contains unsupported fields"
            raise FarnaIOError(msg)
        url = server.get("url")
        if not isinstance(url, str) or not url:
            msg = f"{path}: http MCP server requires a url"
            raise FarnaIOError(msg)
        headers = server.get("headers", {})
        _validate_mcp_ref_map(headers, field="headers", path=path)
        return
    msg = f"{path}: unsupported MCP transport {transport!r}"
    raise FarnaIOError(msg)


def _validate_mcp_ref_map(value: Any, *, field: str, path: str) -> None:
    if not isinstance(value, dict):
        msg = f"{path}: MCP {field} must be an object of fromEnv references"
        raise FarnaIOError(msg)
    for key, entry in value.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or set(entry) != {"fromEnv"}:
            msg = f"{path}: MCP {field}.{key} must be an env reference object (fromEnv only)"
            raise FarnaIOError(msg)
        env_name = entry.get("fromEnv")
        if not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name):
            msg = f"{path}: MCP {field}.{key}.fromEnv must be an environment variable name"
            raise FarnaIOError(msg)


def _resolve_model_class(persona: Mapping[str, Any], harness: str, models: dict[str, dict[str, Any]]) -> str | None:
    model = persona.get("model")
    if model is None:
        return None
    mapping = models.get(model)
    if mapping is None:
        msg = f"{persona['path']}: model class {model!r} is not defined in config.jsonc models"
        raise FarnaIOError(msg)
    target_id = mapping.get(harness)
    if not isinstance(target_id, str) or not target_id.strip():
        msg = f"{persona['path']}: model class {model!r} has no mapping for target {harness!r}"
        raise FarnaIOError(msg)
    return str(model)


def _merge_permissions(target: dict[str, str], incoming: dict[str, str]) -> None:
    for category, value in incoming.items():
        existing = target.get(category)
        if existing is None or _PERMISSION_RANK[value] > _PERMISSION_RANK[existing]:
            target[category] = value


def _parse_resource_reference(reference: str, *, path: str) -> tuple[str, str]:
    if "/" not in reference:
        msg = f"{path}: resource reference {reference!r} must be kind/id"
        raise FarnaIOError(msg)
    kind, identifier = reference.split("/", 1)
    if kind not in _RESOURCE_REF_KINDS:
        msg = f"{path}: unsupported resource kind {kind!r} in reference {reference!r}"
        raise FarnaIOError(msg)
    _require_identifier(identifier, field=f"{kind} id", path=path)
    return kind, identifier


def _map_persona_resources(  # NOSONAR S3776 - one persona-resource mapping pass over documented kind arms
    persona: Mapping[str, Any],
    resources: dict[str, Any],
) -> dict[str, Any]:
    path = str(persona["path"])
    snippet_refs: list[dict[str, Any]] = []
    seen_snippets: set[str] = set()
    files: list[dict[str, Any]] = []
    seen_skills: set[str] = set()
    mcp_refs: list[dict[str, Any]] = []
    seen_mcp: set[str] = set()
    permissions: dict[str, str] = {}
    ordinal = 0
    for reference in persona["resources"]:
        kind, identifier = _parse_resource_reference(reference, path=path)
        if kind in ("rule", "guidance"):
            bucket = "rules" if kind == "rule" else "guidance"
            if identifier not in resources[bucket]:
                msg = f"{path}: referenced {kind} {identifier!r} is not present in this import"
                raise FarnaIOError(msg)
            if identifier in seen_snippets:
                continue
            seen_snippets.add(identifier)
            snippet_refs.append(
                {
                    "snippet": identifier,
                    "version": 1,
                    "mode": "include",
                    "target_key": identifier,
                    "ordinal": ordinal,
                }
            )
            ordinal += 1
        elif kind == "permission":
            incoming = resources["permissions"].get(identifier)
            if incoming is None:
                msg = f"{path}: referenced permission {identifier!r} is not present in this import"
                raise FarnaIOError(msg)
            _merge_permissions(permissions, incoming)
        elif kind == "mcp":
            mcp_entry = resources["mcp"].get(identifier)
            if mcp_entry is None:
                msg = f"{path}: referenced MCP server {identifier!r} is not present in this import"
                raise FarnaIOError(msg)
            if identifier in seen_mcp:
                continue
            seen_mcp.add(identifier)
            mcp_refs.append({"name": identifier, "tools_hash": mcp_entry["tools_hash"]})
        else:
            skill_files = resources["skills"].get(identifier)
            if skill_files is None:
                msg = f"{path}: referenced skill {identifier!r} is not present in this import"
                raise FarnaIOError(msg)
            if identifier in seen_skills:
                continue
            seen_skills.add(identifier)
            files.extend({"path": f"skill/{identifier}/{subpath}", "mode": "include", "content": skill_files[subpath]} for subpath in sorted(skill_files))
    return {
        "snippets": snippet_refs,
        "files": files,
        "mcp_servers": mcp_refs,
        "permissions": permissions,
    }


def build_apply_config_from_farna(root: Path) -> ApplyConfig:  # NOSONAR S3776 - one .farna tree to ApplyConfig assembly across resource arms
    """Parse a ``.farna`` tree into an additive :class:`ApplyConfig`."""
    files = _walk_import_tree(root)
    for relative, text in files.items():
        if relative not in {EXPORT_MANIFEST_NAME, "lock.json"} and contains_literal_secret(text):
            msg = f"{relative}: contains a credential-shaped literal"
            raise FarnaIOError(msg)
        if _contains_secret_reference(text):
            msg = f"{relative}: secret references are not allowed in a .farna import"
            raise FarnaIOError(msg)
        if "/" not in relative:
            if relative not in _ALLOWED_ROOT_FILES:
                msg = f"{relative}: unsupported root file in .farna import"
                raise FarnaIOError(msg)
        elif relative.split("/", 1)[0] not in {"personas", "resources"}:
            msg = f"{relative}: unsupported top-level path in .farna import"
            raise FarnaIOError(msg)
    mcp_tools_hashes = _parse_export_manifest(files)
    harness, models = _parse_config(files)
    personas = _parse_personas(files)
    resources = _parse_resource_files(files, mcp_tools_hashes)
    snippets = [
        _validate_model(
            SnippetEntity,
            {"slug": identifier, "name": rule["name"], "kind": "role", "versions": [{"version": 1, "body": rule["body"], "config_json": {}}]},
            path=rule["path"],
        )
        for identifier, rule in sorted(resources["rules"].items())
    ] + [
        _validate_model(
            SnippetEntity,
            {
                "slug": identifier,
                "name": item["name"],
                "kind": "guidance",
                "versions": [{"version": 1, "body": item["body"], "config_json": item["config_json"]}],
            },
            path=item["path"],
        )
        for identifier, item in sorted(resources["guidance"].items())
    ]
    agents: list[AgentEntity] = []
    for slug, persona in sorted(personas.items()):
        extends = persona["extends"]
        if extends is not None and extends not in personas:
            msg = f"{persona['path']}: extends base persona {extends!r} is not present in this import; refusing to flatten"
            raise FarnaIOError(msg)
        model_class = _resolve_model_class(persona, harness, models)
        if model_class is None and extends is None:
            msg = f"{persona['path']}: persona has no model class and no extends parent"
            raise FarnaIOError(msg)
        mapped = _map_persona_resources(persona, resources)
        version_payload: dict[str, Any] = {
            "version": 1,
            "harness": harness,
            "model_class": model_class,
            "snippets": mapped["snippets"],
            "files": mapped["files"],
            "mcp_servers": mapped["mcp_servers"],
            "permissions": mapped["permissions"],
        }
        if extends is not None:
            version_payload["extends"] = ApplyAgentParentRef(agent=extends, version=1).model_dump(mode="json")
        version = _validate_model(AgentVersionEntity, version_payload, path=persona["path"])
        agent_payload = {
            "slug": slug,
            "name": persona["displayName"],
            "description": persona["purpose"],
            "kind": "harness",
            "versions": [version.model_dump(mode="json")],
        }
        agents.append(_validate_model(AgentEntity, agent_payload, path=persona["path"]))
    try:
        return ApplyConfig(api_version="farna.dev/v1", entities=EntitySet(snippets=snippets, agents=agents))
    except ValidationError as exc:
        msg = f"invalid .farna import: {exc}"
        raise FarnaIOError(msg) from None


__all__ = [
    "EXPORT_MANIFEST_NAME",
    "FarnaIOError",
    "build_apply_config_from_farna",
    "export_agent_tree",
    "parse_jsonc",
    "render_export_manifest",
    "validate_export_files",
    "validate_safe_relative_path",
    "write_farna_export",
]
