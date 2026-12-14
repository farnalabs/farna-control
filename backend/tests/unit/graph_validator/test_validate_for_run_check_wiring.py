"""Wire-level constraints on ``validate_for_run``'s per-check dispatch.

Run-start validation is a fixed sequence of check calls. Each call must receive
the snapshot's real graph, the live session, and the SAME result object that
the caller strips and returns. If any of those arguments is silently dropped or
replaced with ``None``, a check validates a different graph (or appends to a
throwaway result) and the run is admitted on the strength of checks that never
ran against the data being admitted.

These tests pin that wiring directly: every check method is replaced with a spy
and the values it receives are asserted. They exist because the mutation gate
considers any mutant in a changed function a survivor unless a test fails
without it, and a nulled argument is only observable at the dispatch site.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from farna.core.graph_validator import GraphValidator, ValidationResult
from tests.unit.graph_validator._helpers import snapshot as _snapshot

# Every check method `validate_for_run` dispatches to. Keep in the order the
# method calls them so a future reordering is visible in the diff.
_DISPATCHED_CHECKS = [
    "_check_topology",
    "_check_schema_compatibility_deep",
    "_check_input_schema_compatibility",
    "_check_sandbox_agent_config",
    "_check_node_idempotent",
    "_check_failure_and_retry",
    "_check_node_send_budget_bindings",
    "_check_edges",
    "_check_ports",
    "_check_parallel_run_context_writes",
    "_check_connector_bindings",
    "_check_model_backends",
    "_check_environment_capabilities",
    "_check_composite_nodes",
    "_check_parameter_references",
]


async def test_validate_for_run_passes_real_arguments_to_every_check(monkeypatch):
    """Each dispatched check receives non-None real objects and a shared result.

    A check that is handed ``None`` for the graph, session or result either
    explodes or quietly validates nothing; either way the run-start gate stops
    being a gate. Asserting the identity of the real arguments catches a mutant
    that nulls or drops one of them.
    """
    graph = {"nodes": [], "edges": []}
    profile_id = uuid.uuid4()
    snap = _snapshot(graph, created_at=datetime(2026, 7, 23, tzinfo=UTC), environment_profile_id=profile_id)
    session = AsyncMock()
    validator = GraphValidator()

    calls: dict[str, tuple[tuple, dict]] = {}

    for name in _DISPATCHED_CHECKS:
        if inspect.iscoroutinefunction(getattr(GraphValidator, name)):

            async def _async_spy(*args, _name: str = name, **kwargs) -> None:
                calls[_name] = (args, kwargs)

            monkeypatch.setattr(validator, name, _async_spy)
        else:

            def _sync_spy(*args, _name: str = name, **kwargs) -> None:
                calls[_name] = (args, kwargs)

            monkeypatch.setattr(validator, name, _sync_spy)

    result = await validator.validate_for_run(snap, {}, session)

    assert isinstance(result, ValidationResult)
    for name in _DISPATCHED_CHECKS:
        assert name in calls, f"{name} was never dispatched"
        args, kwargs = calls[name]
        assert all(arg is not None for arg in args), f"{name} received a None positional argument: {args!r}"
        assert all(value is not None for value in kwargs.values()), f"{name} received a None keyword argument: {kwargs!r}"

    # Keyword arguments a mutation can drop entirely (leaving no None to spot).
    assert calls["_check_sandbox_agent_config"][1].get("environment_profile_id") == profile_id
    assert calls["_check_connector_bindings"][1].get("graph_json") is graph

    # The graph-first checks receive the snapshot's own graph object, and every
    # check that takes a result appends to the one object the caller returns.
    for name in (
        "_check_node_idempotent",
        "_check_failure_and_retry",
        "_check_node_send_budget_bindings",
        "_check_edges",
        "_check_ports",
        "_check_parallel_run_context_writes",
        "_check_composite_nodes",
        "_check_parameter_references",
    ):
        assert calls[name][0][0] is graph, f"{name} did not receive the snapshot graph"

    result_args = [arg for args, _kwargs in calls.values() for arg in args if isinstance(arg, ValidationResult)]
    assert len(result_args) == len(_DISPATCHED_CHECKS)
    assert all(arg is result_args[0] for arg in result_args), "checks did not share one result object"
