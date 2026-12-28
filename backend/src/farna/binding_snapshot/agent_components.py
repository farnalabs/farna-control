from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from farna.canonical_json import canonical_json_bytes
from farna.credential_redaction import is_sensitive_key, mask_secret_values_in_text
from farna.db.crud.agent_version import canonical_json_text
from farna.db.models.snapshot_agent_pin import RESOLVED_AGENT_VERSION_FIELD
from farna.provenance_classes import ProvenanceClass

AGENT_COMPONENTS_KEY = "agent_components"
SKILL_DIGEST_METHOD = "agent_bundle.skill_files_sha256"
MCP_CONFIG_DIGEST_METHOD = "agent_bundle.mcp_client_config_sha256_excluding_url_userinfo_query_fragment_and_secret_arguments"
TOOL_DEFINITIONS_AS_OF = "agent_version_publish"
TOOL_DEFINITIONS_AUTHOR = "submitter of the MCP server tool observation"

_SKILL_PREFIX = "resources/skills/"
_MCP_PREFIX = "resources/mcp/"
_MCP_SUFFIX = ".jsonc"
_SOURCE_AGENT_BUNDLE = "agent_bundle"
_EXCLUDED = "<excluded>"
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"']+")
_ASSIGNMENT_RE = re.compile(r"([^=:\s/]++)\s*+[=:](?!//)\s*+(?=.)", re.DOTALL)
_PACKAGE_VERSION_RE = re.compile(r":\d++(?:\.\d++){2}")
_VERSION_HOST_RE = re.compile(r"latest|\d++(?:\.\d++){2}")
_URL_DELIMITER_RE = re.compile(r"[/?#]")
_HOST_PORT_RE = re.compile(r"(?:\[[0-9A-Fa-f:.]*+\]|[^:\[\]]*+)(?::(?:\d*+|\$?\{\w++\}))?")
_PORT_MAPPING_RE = re.compile(r"(?:\d{1,3}(?:\.\d{1,3}){3}:)?\d{1,5}:\d{1,5}(?:/(?:tcp|udp))?")
_SCRIPT_PATH_RE = re.compile(r"[^\s:@=]++(?<=\.py|\.js|\.sh|\.ts)")
_PACKAGE_SPEC_RE = re.compile(r"(?:@[\w.-]++/)?[\w.-]++(?:@[\w.^~*-]++)?")
_PURE_FLAG_RE = re.compile(r"-[A-Za-z]|--[a-z][a-z-]*+")
_PACKAGE_RUNNERS = frozenset({"bunx", "npx", "uvx"})
_PACKAGE_PROTOCOLS = ("jsr:", "npm:")
_JSON_START_RE = re.compile(r"\s*+[\[{]\s*+[\"'\[{]")
_TOKEN_RE = re.compile(r"[^\s\"']++")
_USER_PASSWORD_RE = re.compile(r"[^:/@]*+:(?!@)")
_SECRET_NAME_PARTS = ("auth", "cookie", "pass", "pwd")
_SECRET_SHORT_FLAGS = frozenset({"-p", "-u"})
_BOOLEAN_FLAGS = frozenset({"--disable-auth", "--no-auth", "--no-password", "--skip-auth"})
_NON_SECRET_NAMES = frozenset({"bypass_cache"})

_REASON_USAGE = "Skill and MCP server use is not observed; the record lists what the pinned agent bundle offers."
_REASON_UNLISTED = "Skills and MCP servers configured by the sandbox image, the workspace repository or node commands are not observed."
_REASON_UNPINNED = "The node pins no agent version, so no skill or MCP server content is known to Farna."
_REASON_VERSION_MISSING = "The pinned agent version was not found."
_REASON_BUNDLE_MISSING = "The pinned agent version has no stored bundle."
_REASON_DIGEST_MISMATCH = "The stored bundle bytes do not match the published bundle digest."
_REASON_BUNDLE_UNREADABLE = "The stored bundle could not be read."
_REASON_METADATA_MISMATCH = "The stored agent version metadata does not match its published digest."
_REASON_MCP_CONTENT = "The MCP server implementation is not available to Farna, so its content has no digest."
_REASON_MCP_REVISION = "An MCP server reports no revision to Farna."
_REASON_CONFIG_UNREADABLE = "The bundled MCP client configuration could not be read."
_REASON_TOOLS_HASH_MISSING = "No tool definition hash was recorded for this MCP server."


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _unavailable(reason: str) -> dict[str, str]:
    return {"provenance_class": ProvenanceClass.UNAVAILABLE.value, "reason": reason}


def _derived(method: str) -> dict[str, str]:
    return {"provenance_class": ProvenanceClass.DERIVED.value, "method": method}


def _strip_url(match: re.Match[str]) -> str:
    scheme, _, rest = match.group(0).partition("://")
    head = _URL_DELIMITER_RE.split(rest, maxsplit=1)[0]
    tail = rest[len(head) :]
    host = head.rpartition("@")[2]
    if ":" in host and not _HOST_PORT_RE.fullmatch(host) and tail.startswith("#") and "@" in tail:
        rest = tail.partition("@")[2]
        head = _URL_DELIMITER_RE.split(rest, maxsplit=1)[0]
        tail = rest[len(head) :]
    path = tail if tail.startswith("/") else ""
    try:
        parts = urlsplit(f"{scheme}://{head.rpartition('@')[2]}{path}")
        _ = parts.port
    except ValueError:
        return _EXCLUDED
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _strip_bare_userinfo(match: re.Match[str]) -> str:
    token = match.group(0)
    head, at, host = token.rpartition("@")
    if not at or "://" in token or host.startswith("sha256:") or _VERSION_HOST_RE.fullmatch(host):
        return token
    flag, equals, value = head.partition("=") if head.startswith("-") else ("", "", head)
    if value.startswith(_PACKAGE_PROTOCOLS) or not _USER_PASSWORD_RE.match(value):
        return token
    return f"{flag}{equals}{host}"


def _is_secret_name(name: str) -> bool:
    if name in _SECRET_SHORT_FLAGS:
        return True
    normalised = name.lstrip("-").lower().replace("-", "_")
    if is_sensitive_key(normalised) or "pat" in normalised.split("_"):
        return True
    return normalised not in _NON_SECRET_NAMES and any(part in normalised for part in _SECRET_NAME_PARTS)


def _is_package_version(text: str, assignment: re.Match[str]) -> bool:
    name = assignment.group(1)
    if name.startswith("-") or "mcp" not in name.split("-") or is_sensitive_key(name):
        return False
    return _PACKAGE_VERSION_RE.fullmatch(text, assignment.end(1)) is not None


def _has_secret_key(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_is_secret_name(key) or _has_secret_key(item) for key, item in value.items())
    return isinstance(value, list) and any(_has_secret_key(item) for item in value)


def _scrub_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {mask_secret_values_in_text(_URL_RE.sub(_strip_url, key)): _scrub_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return _scrub_list(value)
    return _without_secrets(value) if isinstance(value, str) else value


def _scrub_list(items: list[Any]) -> list[Any]:
    cleaned: list[Any] = []
    exclude_next = False
    for item in items:
        cleaned.append(_EXCLUDED if exclude_next else _scrub_json(item))
        exclude_next = isinstance(item, str) and _takes_secret_value(item)
    return cleaned


def _without_json_secrets(blob: str) -> str:
    prefix = _ASSIGNMENT_RE.match(blob)
    if prefix and _is_secret_name(prefix.group(1)):
        return _EXCLUDED
    try:
        document = json.loads(blob)
        return _EXCLUDED if _has_secret_key(document) else json.dumps(_scrub_json(document), sort_keys=True)
    except (ValueError, RecursionError):
        return _EXCLUDED


def _without_secrets(text: str) -> str:
    position = 0
    while True:
        if _JSON_START_RE.match(text, position):
            return text[:position] + _without_json_secrets(text[position:])
        assignment = _ASSIGNMENT_RE.match(text, position)
        if assignment is None:
            break
        name = assignment.group(1)
        if name in _SECRET_SHORT_FLAGS and _is_open_value(text[assignment.end() :]):
            break
        if _is_secret_name(name) and not _is_package_version(text, assignment):
            return f"{text[: assignment.end()]}{_EXCLUDED}"
        position = assignment.end()
    stripped = _TOKEN_RE.sub(_strip_bare_userinfo, _URL_RE.sub(_strip_url, text))
    return mask_secret_values_in_text(stripped)


def _takes_secret_value(argument: str) -> bool:
    if not argument.startswith("-") or "=" in argument:
        return False
    return argument not in _BOOLEAN_FLAGS and _is_secret_name(argument)


def _is_open_value(value: str) -> bool:
    return bool(_PORT_MAPPING_RE.fullmatch(value) or _SCRIPT_PATH_RE.fullmatch(value))


def _is_package_runner(command: Any) -> bool:
    if not isinstance(command, str):
        return False
    executable = command.replace("\\", "/").rpartition("/")[2]
    return executable.removesuffix(".cmd").removesuffix(".exe") in _PACKAGE_RUNNERS


def _is_runner_option(arguments: list[str], index: int) -> bool:
    leading = arguments[:index]
    return not any(not item.startswith("-") and (position == 0 or leading[position - 1] != "-p") for position, item in enumerate(leading))


def _keeps_value(arguments: list[str], index: int, package_runner: bool) -> bool:
    flag, value = arguments[index - 1], arguments[index]
    if flag not in _SECRET_SHORT_FLAGS:
        return False
    if _is_open_value(value) or _PURE_FLAG_RE.fullmatch(value):
        return True
    return flag == "-p" and package_runner and bool(_PACKAGE_SPEC_RE.fullmatch(value)) and _is_runner_option(arguments, index - 1)


def _without_secret_arguments(arguments: list[Any], package_runner: bool) -> list[str]:
    texts = [str(argument) for argument in arguments]
    cleaned: list[str] = []
    for index, argument in enumerate(texts):
        excluded = index > 0 and _takes_secret_value(texts[index - 1]) and not _keeps_value(texts, index, package_runner)
        cleaned.append(_EXCLUDED if excluded else _without_secrets(argument))
    return cleaned


def _client_config_digest(content: str) -> str | None:
    try:
        document = json.loads(content)
        server = dict(document["server"])
    except (ValueError, KeyError, TypeError):
        return None
    for field in ("url", "command"):
        if isinstance(server.get(field), str):
            server[field] = _without_secrets(server[field])
    if isinstance(server.get("args"), list):
        server["args"] = _without_secret_arguments(server["args"], _is_package_runner(server.get("command")))
    return _sha256(canonical_json_bytes({**document, "server": server}))


def _graph_nodes(graph_json: Any) -> list[Mapping[str, Any]]:
    nodes = graph_json.get("nodes") if isinstance(graph_json, Mapping) else None
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, Mapping)]


def _pinned_version_id(node: Mapping[str, Any]) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(node.get(RESOLVED_AGENT_VERSION_FIELD)))
    except ValueError:
        return None


def pinned_agent_version_ids(graph_json: Any) -> set[uuid.UUID]:
    return {version_id for node in _graph_nodes(graph_json) if (version_id := _pinned_version_id(node)) is not None}


def _bundle_files(version: Any) -> tuple[dict[str, str] | None, str | None]:
    text = getattr(version, "bundle_text", None)
    if not isinstance(text, str) or not text:
        return None, _REASON_BUNDLE_MISSING
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != getattr(version, "bundle_digest", None):
        return None, _REASON_DIGEST_MISMATCH
    try:
        files = {str(entry["path"]): str(entry["content"]) for entry in json.loads(text)["files"]}
    except (ValueError, KeyError, TypeError):
        return None, _REASON_BUNDLE_UNREADABLE
    return files, None


def _resolved_entries(version: Any, key: str) -> list[Mapping[str, Any]]:
    resolved = getattr(version, "resolved_json", None)
    entries = resolved.get(key) if isinstance(resolved, Mapping) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, Mapping)]


def _in_utf16_key_order(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _in_utf16_key_order(value[key]) for key in sorted(value, key=lambda name: name.encode("utf-16-be"))}
    return [_in_utf16_key_order(item) for item in value] if isinstance(value, list) else value


def _matches_resolved_digest(version: Any) -> bool:
    expected: str | None = getattr(version, "resolved_digest", None)
    if not expected:
        return True
    resolved = getattr(version, "resolved_json", None)
    bundle_order = json.dumps(_in_utf16_key_order(resolved), ensure_ascii=False, separators=(",", ":"))
    return any(hashlib.sha256(text.encode("utf-8")).hexdigest() == expected for text in (bundle_order, canonical_json_text(resolved)))


def _skill_records(version: Any, files: Mapping[str, str]) -> list[dict[str, Any]]:
    skills: dict[str, list[list[str]]] = {}
    for path, content in files.items():
        if not path.startswith(_SKILL_PREFIX):
            continue
        skill_id, _, relative = path.removeprefix(_SKILL_PREFIX).partition("/")
        skills.setdefault(skill_id, []).append([relative, _sha256(content.encode("utf-8"))])
    declared: dict[str, set[str]] = {}
    for entry in _resolved_entries(version, "files"):
        segments = str(entry.get("path", "")).split("/")
        if len(segments) >= 3 and segments[0] == "skill" and entry.get("versionId"):
            declared.setdefault(segments[1], set()).add(str(entry["versionId"]))
    return [
        {
            "skill_id": skill_id,
            "source": _SOURCE_AGENT_BUNDLE,
            "revision": f"sha256:{version.bundle_digest}",
            "declared_by_version_ids": sorted(declared.get(skill_id, set())),
            "content_digest": _sha256(canonical_json_bytes({"files": sorted(skills[skill_id])})),
            "content_provenance": _derived(SKILL_DIGEST_METHOD),
        }
        for skill_id in sorted(skills)
    ]


def _mcp_records(version: Any, files: Mapping[str, str]) -> list[dict[str, Any]]:
    trusted = _matches_resolved_digest(version)
    metadata = {str(entry.get("bundleId")): entry for entry in _resolved_entries(version, "mcpServers")} if trusted else {}
    no_tools_reason = _REASON_TOOLS_HASH_MISSING if trusted else _REASON_METADATA_MISMATCH
    records: list[dict[str, Any]] = []
    for path in sorted(files):
        if not path.startswith(_MCP_PREFIX):
            continue
        server_id = path.removeprefix(_MCP_PREFIX).removesuffix(_MCP_SUFFIX)
        entry = metadata.get(server_id, {})
        tools_hash = entry.get("toolsHash")
        config_digest = _client_config_digest(files[path])
        records.append(
            {
                "server_id": server_id,
                "mcp_server_id": entry.get("mcpServerId"),
                "transport": entry.get("transport"),
                "source": _SOURCE_AGENT_BUNDLE,
                "revision": None,
                "revision_provenance": _unavailable(_REASON_MCP_REVISION),
                "content_digest": None,
                "content_provenance": _unavailable(_REASON_MCP_CONTENT),
                "redacted_client_config_digest": config_digest,
                "redacted_client_config_provenance": _derived(MCP_CONFIG_DIGEST_METHOD) if config_digest else _unavailable(_REASON_CONFIG_UNREADABLE),
                "tool_definitions_digest": f"sha256:{tools_hash}" if tools_hash else None,
                "tool_definitions_as_of": TOOL_DEFINITIONS_AS_OF if tools_hash else None,
                "tool_definitions_provenance": ({"provenance_class": ProvenanceClass.REPORTED.value, "author": TOOL_DEFINITIONS_AUTHOR} if tools_hash else _unavailable(no_tools_reason)),
            }
        )
    return records


def _node_record(node: Mapping[str, Any], version_id: uuid.UUID | None, version: Any) -> dict[str, Any]:
    record: dict[str, Any] = {"node_id": str(node.get("id") or "")}
    if version_id is not None:
        record["agent_version_id"] = str(version_id)
    if version is None:
        missing = _REASON_UNPINNED if version_id is None else _REASON_VERSION_MISSING
        return {**record, "status": "not_observed", "reason": missing}
    files, reason = _bundle_files(version)
    if files is None:
        return {**record, "status": "not_observed", "reason": reason}
    return {
        **record,
        "status": "recorded",
        "bundle_digest": f"sha256:{version.bundle_digest}",
        "skills": _skill_records(version, files),
        "mcp_servers": _mcp_records(version, files),
    }


def build_agent_components(graph_json: Any, agent_versions: Mapping[uuid.UUID, Any]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for node in _graph_nodes(graph_json):
        if node.get("node_type") != "sandbox_agent":
            continue
        version_id = _pinned_version_id(node)
        version = agent_versions.get(version_id) if version_id is not None else None
        nodes.append(_node_record(node, version_id, version))
    return {
        "usage": _unavailable(_REASON_USAGE),
        "unlisted_sources": _unavailable(_REASON_UNLISTED),
        "nodes": sorted(nodes, key=lambda record: record["node_id"]),
    }


__all__ = [
    "AGENT_COMPONENTS_KEY",
    "MCP_CONFIG_DIGEST_METHOD",
    "SKILL_DIGEST_METHOD",
    "TOOL_DEFINITIONS_AS_OF",
    "TOOL_DEFINITIONS_AUTHOR",
    "build_agent_components",
    "pinned_agent_version_ids",
]
