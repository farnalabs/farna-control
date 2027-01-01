"""Opt-in OpenCode trace correlation config for agent sandboxes.

Pure helpers that attach the OpenCode Langfuse observability plugin to the
per-run ``OPENCODE_CONFIG_CONTENT`` Farna already composes at sandbox boot and
derive the correlation tags for one dispatch attempt.

The OpenCode 1.x plugin config form is a two-element plugin entry:

    "plugin": [["@langfuse/opencode-observability-plugin", {"tags": [...]}]]

The plugin reads ``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY`` and
``LANGFUSE_BASE_URL`` from the environment. When env credentials are used the
plugin ignores config-file tags, which is why the correlation tags are passed
as a plugin option (not in a separate config key).

Default off: nothing is added unless the organisation opted into a trace
destination. When an organisation HAS opted in but a dispatch cannot honour it
(malformed existing config, unresolvable vault ref), the typed
:class:`AgentTraceUnavailableError` surfaces the failure instead of a silent
no-op. Nodes that are determinably not an OpenCode harness skip tracing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

#: The OpenCode Langfuse observability plugin spec (MIT).
OPENCODE_TRACE_PLUGIN_SPEC = "@langfuse/opencode-observability-plugin"

LANGFUSE_PUBLIC_KEY_ENV = "LANGFUSE_PUBLIC_KEY"
LANGFUSE_SECRET_KEY_ENV = "LANGFUSE_SECRET_KEY"
LANGFUSE_BASE_URL_ENV = "LANGFUSE_BASE_URL"

AGENT_TRACE_PROVIDER_LANGFUSE = "langfuse"

#: Sandbox templates that are the OpenCode runtime (see graph_validator's
#: ``_KNOWN_SANDBOX_TEMPLATES``).
_OPENCODE_TEMPLATE_IDS: frozenset[str] = frozenset({"opencode", "modulo-opencode"})
#: An ``opencode`` executable token in a configured agent command.
_OPENCODE_COMMAND_RE = re.compile(r"(?:^|[\s;&|/])opencode(?:\.exe)?(?:\s|$)")
#: Explicit harness names that mean an OpenCode agent runtime.
_OPENCODE_HARNESS_NAMES: frozenset[str] = frozenset({"opencode", "opencodev1"})


class OpenCodeTraceConfigError(ValueError):
    """The existing ``OPENCODE_CONFIG_CONTENT`` cannot carry the trace plugin."""


class AgentTraceError(RuntimeError):
    """An organisation opted into agent tracing but the dispatch cannot honour it.

    ``error_code`` is a registered canonical code so the executor's
    ``exception_error_code`` maps the refusal to ``config.error`` rather than
    the ``harness.unknown`` bucket.
    """

    error_code = "config.error"


class AgentTraceUnavailableError(AgentTraceError):
    """The configured trace destination could not be applied to this dispatch."""


@dataclass(frozen=True)
class AgentTracePayload:
    """Resolved trace destination for one dispatch.

    The key values are excluded from ``repr`` so an accidental log or traceback
    formatting of the payload never embeds a Langfuse credential.
    """

    base_url: str
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    tags: tuple[str, ...]


def _parse_existing_opencode_config(existing_content: str | None) -> dict[str, Any]:
    """Parse ``OPENCODE_CONFIG_CONTENT`` strictly, or return ``{}`` when absent.

    Unlike the egress helper's lenient parser, invalid content raises: if the
    egress config that was already written cannot be read, silently replacing
    it would drop the mediated provider routing and lose the trace plugin.
    """
    if existing_content is None or not existing_content.strip():
        return {}
    try:
        parsed = json.loads(existing_content)
    except (TypeError, ValueError) as exc:
        raise OpenCodeTraceConfigError("OPENCODE_CONFIG_CONTENT is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise OpenCodeTraceConfigError("OPENCODE_CONFIG_CONTENT must be a JSON object")
    return parsed


def _same_plugin_entry(entry: object, plugin_spec: str) -> bool:
    """True when *entry* is a plugin entry (bare string or [spec, options]) for *plugin_spec*."""
    if isinstance(entry, str):
        return entry == plugin_spec
    return isinstance(entry, list) and bool(entry) and entry[0] == plugin_spec


def _merge_plugin_list(plugins: list[Any], plugin_spec: str, tag_list: list[str]) -> list[Any]:
    """Return a plugin list carrying exactly one tag-option entry for our plugin."""
    merged: list[Any] = []
    matched = False
    for entry in plugins:
        if not _same_plugin_entry(entry, plugin_spec):
            merged.append(entry)
            continue
        if matched:
            # Drop duplicate entries for the same plugin so repeated composes
            # stay idempotent.
            continue
        matched = True
        existing_options: dict[str, Any] = {}
        if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict):
            existing_options = dict(entry[1])
        existing_options["tags"] = tag_list
        merged.append([plugin_spec, existing_options])
    if not matched:
        merged.append([plugin_spec, {"tags": tag_list}])
    return merged


def build_opencode_trace_config(
    existing_content: str | None,
    plugin_spec: str,
    tags: Sequence[str],
) -> str:
    """Merge the trace plugin + correlation tags into ``OPENCODE_CONFIG_CONTENT``.

    Existing config content (notably the egress broker's ``provider`` block) is
    preserved. Any existing ``plugin`` entries are preserved in order; an entry
    for the same plugin is updated in place (its other options kept, ``tags``
    replaced) and duplicates are collapsed, so repeated calls are idempotent.
    """
    if not isinstance(plugin_spec, str) or not plugin_spec.strip():
        raise OpenCodeTraceConfigError("plugin_spec must be a non-empty string")
    tag_list = [str(tag) for tag in tags]
    if not tag_list or any(not tag.strip() for tag in tag_list):
        raise OpenCodeTraceConfigError("at least one non-empty trace tag is required")
    merged = _parse_existing_opencode_config(existing_content)
    plugins_raw = merged.get("plugin")
    if plugins_raw is None:
        plugins: list[Any] = []
    elif isinstance(plugins_raw, list):
        plugins = list(plugins_raw)
    else:
        raise OpenCodeTraceConfigError("OPENCODE_CONFIG_CONTENT 'plugin' must be a list")
    merged["plugin"] = _merge_plugin_list(plugins, plugin_spec, tag_list)
    return json.dumps(merged, separators=(",", ":"), sort_keys=True)


def build_agent_trace_tags(
    *,
    run_id: str,
    node_id: str,
    attempt_number: str,
) -> tuple[str, ...]:
    """Return the exact farna correlation tags passed to the trace plugin."""
    values = {"run_id": run_id, "node_id": node_id, "attempt": attempt_number}
    for name, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise AgentTraceUnavailableError(f"agent trace tag {name} cannot be built from an empty value")
    return (
        f"farna:run_id={run_id}",
        f"farna:node_id={node_id}",
        f"farna:attempt={attempt_number}",
    )


def attempt_suffix_from_attempt_key(attempt_key: str | None) -> str:
    """Return the attempt suffix used for the ``farna:attempt`` tag.

    The dispatch attempt_key has the shape
    ``run:<run_id>:node:<node_id>:<claim_count>``; the suffix IS the claim
    count on the DB-atomic dispatch path (and the claim-token discriminator on
    the fail-open path). This reuses the one shared parser instead of
    inventing a second counter.
    """
    if not isinstance(attempt_key, str) or not attempt_key.strip():
        raise AgentTraceUnavailableError("agent tracing is enabled but this dispatch has no attempt_key to derive the farna:attempt tag from")
    from farna.db.crud.run_node_outputs import marker_attempt_suffix

    suffix = marker_attempt_suffix(attempt_key)
    if suffix is None:
        raise AgentTraceUnavailableError(f"agent tracing is enabled but the dispatch attempt_key {attempt_key!r} has no run:<run_id>:node:<node_id>:<suffix> shape")
    return suffix


def node_supports_opencode_trace(node_def: dict[str, Any], sandbox_mode: str) -> tuple[bool, str]:
    """Whether the node is determinably an OpenCode harness the plugin can wrap.

    Returns ``(supported, reason)``. The harness target of a pinned agent bundle
    (``opencodev1`` / ``claudecode``) is not resolved at env-build time, so this
    decides from what the node definition carries: script mode is never an
    OpenCode agent, an explicit ``harness``/``agent_harness`` field wins, an
    ``opencode`` command token is determinable, and the known OpenCode sandbox
    templates (``opencode`` / ``modulo-opencode``) are treated as the OpenCode
    runtime. A node that is determinably not an OpenCode runtime (for example
    script mode or an explicit non-OpenCode harness) returns ``False`` so the
    caller skips tracing rather than failing an unrelated dispatch.
    """
    if sandbox_mode == "script":
        return False, "script-mode sandbox nodes have no OpenCode agent harness"
    for key in ("harness", "agent_harness"):
        raw_harness = node_def.get(key)
        if isinstance(raw_harness, str) and raw_harness.strip():
            harness = raw_harness.strip().lower()
            if harness in _OPENCODE_HARNESS_NAMES:
                return True, f"harness {harness!r} is an OpenCode runtime"
            return False, f"harness {harness!r} is not an OpenCode runtime"
    commands: list[str] = []
    raw_commands = node_def.get("agent_commands")
    if isinstance(raw_commands, list):
        commands.extend(str(cmd) for cmd in raw_commands)
    raw_command = node_def.get("agent_command")
    if isinstance(raw_command, str) and raw_command.strip():
        commands.append(raw_command)
    if any(_OPENCODE_COMMAND_RE.search(cmd) for cmd in commands):
        return True, "agent command invokes opencode"
    template_id = str(node_def.get("template_id") or "opencode").strip().lower()
    if template_id in _OPENCODE_TEMPLATE_IDS:
        return True, f"template {template_id!r} is the OpenCode sandbox runtime"
    return False, f"cannot determine that the node runs OpenCode (template_id={template_id!r}, no opencode command or harness)"
