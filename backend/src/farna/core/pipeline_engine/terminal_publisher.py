"""Terminal verdict publisher — pure helpers for the hard-stop external verdict.

FAR-2888. A blocking check or guardrail gate raises ``CheckBlockedError`` /
``GuardrailBlockedError``; the streaming exception wrapper maps it to the
terminal pair ``check_failed`` / ``check_blocked`` and the graph ends there. No
downstream node runs, so a "publish the failure" connector node on the same
graph can never execute. A pipeline that must report the verdict externally —
the GitHub pull-request recipe publishes the required
``farna-control/verdict`` commit status — therefore needs the ENGINE to publish
it, after the terminal status has committed.

A pipeline opts in through its ``run_context_defaults`` (frozen onto
``PipelineSnapshot.run_context_defaults`` at snapshot creation, so a run reads
the snapshot, never the live pipeline)::

    {"terminal_verdict": {"node_id": "<graph node id>"}}

The referenced node must be a ``connector`` node whose binding routes the
``write`` verb, and that write resource must be ``commit_status`` (the only
implemented forge-status write resource). Any other write resource is refused, so
a verdict is never injected into an unrelated write. The binding supplies the
connector instance id, type, resource, filters and data, so the instance is
configured once in the graph and no instance id leaks into run context. The
engine forces the verdict field (``state="failure"``, the commit-status
contract) and a ``description`` naming the blocking gate; every other configured
value — ``context`` above all — is preserved.

This module is PURE: config resolution/validation and payload construction only,
so ``executor_parts/finalize.py`` stays thin and the rules are unit-testable.
The I/O (snapshot read, fresh connector hub, connector write) lives beside the
other fresh-hub side effects in ``executor_parts/hubs.py``.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from farna.connectors.base import ConnectorPayload, connector_binding_operation
from farna.core.pipeline_engine.error_codes import sanitize_error_text

#: ``run_context_defaults`` key that opts a pipeline into the hard-stop publish.
TERMINAL_VERDICT_KEY = "terminal_verdict"

#: GitHub caps a commit-status ``description`` at 140 characters.
DESCRIPTION_MAX_LENGTH = 140
_DESCRIPTION_PREFIX = "Blocked by gate: "
_DESCRIPTION_FALLBACK = "Farna Control: a blocking gate ended the run."

#: Bound the sanitizer input before the (ReDoS-hardened) secret patterns run.
_SANITIZE_INPUT_LIMIT = 2000

_WHITESPACE = re.compile(r"\s+")

#: The only implemented forge-status write resource a verdict can be published to.
#: A ``commit_status`` write carries a ``state`` field; any other write resource
#: would receive the forced verdict in a field it does not understand.
SUPPORTED_VERDICT_RESOURCES = frozenset({"commit_status"})


class TerminalVerdictConfigError(ValueError):
    """A pipeline's ``run_context_defaults.terminal_verdict`` is malformed.

    Raised by :func:`resolve_terminal_verdict_target`. The save-time pipeline
    write turns it into a 422; the runtime publisher logs it and returns — a
    bad config never changes an already-committed run status.
    """


@dataclass(frozen=True)
class TerminalVerdictTarget:
    """A validated terminal-verdict publisher: the node and its write binding."""

    node_id: str
    instance_id: uuid.UUID
    connector_type: str | None
    resource: str
    filters: dict[str, Any]
    data: dict[str, Any]


def _invalid(reason: str) -> TerminalVerdictConfigError:
    return TerminalVerdictConfigError(f"{TERMINAL_VERDICT_KEY}.{reason}")


def _graph_nodes(graph_json: Any) -> list[dict[str, Any]]:
    if not isinstance(graph_json, dict):
        return []
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _find_verdict_node(graph_json: Any, node_id: str) -> dict[str, Any]:
    """Return the graph node named by *node_id*, or raise ``TerminalVerdictConfigError``."""
    node = next((candidate for candidate in _graph_nodes(graph_json) if str(candidate.get("id")) == node_id), None)
    if node is None:
        raise _invalid(f"node_id {node_id!r} is not a node in the pipeline graph")
    return node


def _parse_binding_instance_id(node_id: str, raw_instance_id: Any) -> uuid.UUID:
    """Parse the binding's ``instance_id``, or raise ``TerminalVerdictConfigError``."""
    try:
        return uuid.UUID(str(raw_instance_id))
    except (AttributeError, TypeError, ValueError):
        raise _invalid(f"node_id {node_id!r} connector_binding has no valid instance_id") from None


def resolve_terminal_verdict_target(
    graph_json: Any,
    run_context_defaults: Any,
) -> TerminalVerdictTarget | None:
    """Resolve the configured terminal-verdict publisher, or ``None``.

    ``None`` means "this pipeline did not opt in". Every present-but-malformed
    configuration raises :class:`TerminalVerdictConfigError` naming what is
    wrong, so the caller never silently ignores a config it cannot honour.

    The rules (FAR-2888): ``terminal_verdict`` is an object with a non-empty
    string ``node_id``; that node exists in the graph, is a ``connector`` node,
    has a ``connector_binding`` that routes the ``write`` verb (the SAME routed
    verb the engine uses, via :func:`connector_binding_operation`), targets a
    :data:`SUPPORTED_VERDICT_RESOURCES` resource, and carries a parseable
    ``instance_id``.
    """
    defaults = run_context_defaults if isinstance(run_context_defaults, dict) else {}
    raw = defaults.get(TERMINAL_VERDICT_KEY)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _invalid("must be an object with a string node_id")
    node_id = raw.get("node_id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise _invalid("must be an object with a string node_id")
    node = _find_verdict_node(graph_json, node_id)
    node_type = node.get("node_type")
    if node_type != "connector":
        raise _invalid(f"node_id {node_id!r} is a {node_type!r} node; only a connector node can publish")
    binding = node.get("connector_binding")
    if not isinstance(binding, dict) or not binding:
        raise _invalid(f"node_id {node_id!r} has no connector_binding")
    operation = connector_binding_operation(node)
    if operation != "write":
        raise _invalid(f"node_id {node_id!r} routes the {operation!r} connector verb; only 'write' can publish")
    resource = binding.get("resource")
    if not isinstance(resource, str) or resource not in SUPPORTED_VERDICT_RESOURCES:
        supported = ", ".join(sorted(SUPPORTED_VERDICT_RESOURCES))
        raise _invalid(f"node_id {node_id!r} has resource {resource!r}; the only supported verdict resource is {supported!r}")
    raw_instance_id = binding.get("instance_id")
    instance_id = _parse_binding_instance_id(node_id, raw_instance_id)
    connector_type = binding.get("type")
    return TerminalVerdictTarget(
        node_id=node_id,
        instance_id=instance_id,
        connector_type=connector_type if isinstance(connector_type, str) else None,
        resource=resource,
        filters=dict(binding.get("filters") or {}),
        data=dict(binding.get("data") or {}),
    )


def assert_terminal_verdict_valid(
    graph_json: Any,
    run_context_defaults: Any,
) -> None:
    """Validate a pipeline's ``run_context_defaults.terminal_verdict`` (FAR-2888).

    The ONE save-time gate shared by every write path that can change either the
    defaults or the graph they resolve against: REST create, the ``PATCH``
    defaults path, the full-replace graph write (``PUT /{id}/graph`` and the
    ``graph_json`` form of ``PATCH``), the node-conversion save chokepoint
    (``_save_locked_graph``), the MCP full-graph write, the MCP connector-bind
    path (``bind_connector_to_node``, which rewrites one node's binding while
    keeping the pipeline's defaults) and the snapshot rollback (which rewrites
    the graph while keeping the defaults). A present-but-malformed config raises
    :class:`TerminalVerdictConfigError` naming what is wrong, so a config the
    runtime publisher could only reject at terminalization is refused at save
    time instead. An absent config is a no-op.

    Thin named wrapper over :func:`resolve_terminal_verdict_target`: the rules
    live in ONE place, so the REST gate, the MCP gate and the runtime publisher
    can never disagree about what a valid target is.
    """
    resolve_terminal_verdict_target(graph_json, run_context_defaults)


def _one_line(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def describe_blocking_gate(error_detail: Any) -> str:
    """A commit-status ``description`` naming the gate that blocked the run.

    Derived from the run's ``error_detail`` (the gate's own message), sanitised
    through the shared secret-redacting sanitizer, collapsed to one line, and
    capped at :data:`DESCRIPTION_MAX_LENGTH` so a long detail is truncated
    rather than rejected by the provider.
    """
    detail = _one_line(sanitize_error_text(error_detail, limit=_SANITIZE_INPUT_LIMIT))
    if not detail:
        return _DESCRIPTION_FALLBACK
    description = f"{_DESCRIPTION_PREFIX}{detail}"
    if len(description) <= DESCRIPTION_MAX_LENGTH:
        return description
    return description[: DESCRIPTION_MAX_LENGTH - 1].rstrip() + "…"


def build_terminal_write_payload(
    target: TerminalVerdictTarget,
    *,
    run_input: Any,
    error_detail: Any,
) -> ConnectorPayload:
    """Build the connector write for the terminal verdict.

    Inputs merge with the SAME rule a connector node uses
    (:func:`farna.core.pipeline_engine.node_runner._connector_inputs`): a run
    input key fills a value the binding already declares in ``data`` and
    otherwise slots into ``filters``, which is why the recipe's publish nodes
    declare ``repo``/``sha``/``branch`` placeholders in ``data``. The rule is
    mirrored here rather than imported: this module is also imported by the API
    write path (save-time validation), and importing ``node_runner`` would drag
    LangGraph into the API layer, which the layering check forbids. The parity
    test ``test_terminal_publisher.py::TestMergeRuleParity`` pins the mirror
    against the engine function, so the two cannot drift unnoticed.

    The verdict fields are then FORCED, so trigger input can never turn a
    hard-stop into a success: ``state="failure"`` and a ``description`` naming
    the blocking gate. The configured required-check ``context`` is FORCED too,
    when the binding declares one: the mirrored merge lets a run-input key
    overwrite a value the binding already carries in ``data``, so without this
    a run-input ``context`` would rename the required check the recipe
    configures. Every other configured value survives.
    """
    filters = dict(target.filters)
    data = dict(target.data)
    if isinstance(run_input, dict):
        filters.update({key: value for key, value in run_input.items() if key not in data})
        data.update({key: value for key, value in run_input.items() if key not in filters})
    data["state"] = "failure"
    data["description"] = describe_blocking_gate(error_detail)
    # ``context`` is the required-check identity. Restore the configured value
    # after the merge so the verdict always lands on the check the pipeline
    # published, never one a run input renamed.
    if "context" in target.data:
        data["context"] = target.data["context"]
    return ConnectorPayload(resource=target.resource, data=data)
