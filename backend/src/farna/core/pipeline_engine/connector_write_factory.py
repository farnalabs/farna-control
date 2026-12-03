"""Shared factory for connector-write pipeline nodes.

The triage-apply node (FAR-2938) and the publish-review node are both connector
*write* nodes: they read their binding off the node definition, resolve the
connector and target, then delegate to a runner. Building the cancellable,
named node function was duplicated verbatim in both modules, so a change to one
(the wrapping, the name, the kwargs it forwards) could silently leave the other
stale. This module holds that one factory; each node module supplies its own
runner and name prefix.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from farna.core.pipeline_engine.decorator import cancellable_node

__all__ = ["make_connector_write_node_fn"]

NodeRunner = Callable[..., Awaitable[dict[str, Any]]]


def make_connector_write_node_fn(
    node_def: dict[str, Any],
    *,
    runner: NodeRunner,
    name_prefix: str,
    timeout: float | None = None,
    session_factory: Any | None = None,
) -> Any:
    """Return a cancellable node function that delegates to *runner*.

    *runner* must accept the keyword arguments ``node_id``, ``binding``,
    ``connector_type``, ``allowed_connectors``, ``session_factory`` and
    ``node_def``.
    """
    node_id: str = str(node_def["id"])
    binding = node_def.get("connector_binding") or {}
    connector_type: str = str(binding.get("type", ""))
    scope = node_def.get("capability_scope") or {}
    allowed_connectors: list[str] | None = scope.get("allowed_connectors")

    @cancellable_node(timeout=timeout)
    async def _node(state: dict[str, Any]) -> dict[str, Any]:
        return await runner(
            state,
            node_id=node_id,
            binding=binding,
            connector_type=connector_type,
            allowed_connectors=allowed_connectors,
            session_factory=session_factory,
            node_def=node_def,
        )

    _node.__name__ = f"{name_prefix}_{node_id}"
    return _node
