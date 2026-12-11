"""FAR-3053: pin the save-time overlay WIRING inside the changed functions.

The diff-scoped mutation gate gates every mutant in a function whose body this
change touches. FAR-3053 touches ``_load_bound_sandbox_agent_commands`` (new),
``GraphValidator.validate_definition`` and
``GraphValidator._check_sandbox_agent_config``, so the gate requires each
call-site and argument in those functions to be verifiably correct.

These tests assert the *wiring* directly — that the orchestrators hand the real
graph / result / session / node-id / bound-command map to every downstream check
— and the shape of the Agent-load query. They deliberately do not re-test the
downstream checks' own logic (that belongs to their own tests); they pin only
that the orchestrator passes the right objects, which is exactly what the
argument-substitution mutants break.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import Select

from farna.core.graph_validator import (
    GraphValidator,
    ValidationResult,
    _load_bound_sandbox_agent_commands,
)
from tests.unit.graph_validator._helpers import session_returning

_ID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_ID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

#: A topologically valid linear graph so ``validate_definition`` proceeds past
#: the topology early-return and reaches every downstream check.
_VALID_GRAPH: dict = {
    "nodes": [{"id": _ID_A}, {"id": _ID_B}],
    "edges": [{"source": _ID_A, "target": _ID_B, "type": "normal"}],
}

#: Every ``_check_sandbox_*`` call in ``_check_sandbox_agent_config``'s loop and
#: the positional index of the ``nid`` argument (always 1).
_SANDBOX_CHECKS = (
    "_check_sandbox_command",
    "_check_sandbox_jinja",
    "_check_sandbox_model_var",
    "_check_sandbox_template",
    "_check_sandbox_timeout",
    "_check_sandbox_timeout_e2b_cap",
    "_check_sandbox_heredoc_list_item",
    "_check_sandbox_stall_timeout",
    "_check_sandbox_context_files",
    "_check_sandbox_env_vars",
    "_check_sandbox_output_schema",
    "_check_sandbox_loop_intercept",
    "_check_sandbox_stall_detectors",
    "_check_sandbox_egress",
    "_check_sandbox_resource_limits",
    "_check_sandbox_read_only",
    "_check_sandbox_git_credentials",
    "_check_sandbox_single_pr_per_run",
    "_check_sandbox_wallclock_budget",
    "_check_sandbox_managed_inputs",
    "_check_sandbox_git_content",
)


async def test_validate_definition_forwards_real_objects_to_every_check(monkeypatch):
    """``validate_definition`` passes the real graph/session/result/env/name and
    the loaded bound-command map to each downstream check (never ``None`` and
    never a dropped keyword)."""
    session = session_returning([])
    env_id = uuid.uuid4()
    sentinel_commands = {uuid.uuid4(): ["opencode run"]}

    load_mock = AsyncMock(return_value=sentinel_commands)
    sandbox_mock = MagicMock()
    ports_mock = MagicMock()
    idempotent_mock = MagicMock()
    failure_mock = MagicMock()
    parallel_mock = MagicMock()
    parameter_mock = AsyncMock()

    monkeypatch.setattr("farna.core.graph_validator._load_bound_sandbox_agent_commands", load_mock)
    monkeypatch.setattr(GraphValidator, "_check_sandbox_agent_config", sandbox_mock)
    monkeypatch.setattr(GraphValidator, "_check_ports", ports_mock)
    monkeypatch.setattr(GraphValidator, "_check_node_idempotent", idempotent_mock)
    monkeypatch.setattr(GraphValidator, "_check_failure_and_retry", failure_mock)
    monkeypatch.setattr(GraphValidator, "_check_parallel_run_context_writes", parallel_mock)
    monkeypatch.setattr(GraphValidator, "_check_parameter_references", parameter_mock)

    result = await GraphValidator().validate_definition(
        _VALID_GRAPH,
        session,
        pipeline_name="my-pipeline",
        environment_profile_id=env_id,
    )

    # The Agent-command loader is awaited with the real graph and session.
    load_mock.assert_awaited_once_with(_VALID_GRAPH, session)

    # The sandbox check receives the real graph/result, and the real pipeline
    # name, the save-time unverified-registry allowance, environment profile and
    # the loaded bound-command map (not None / not a dropped kwarg).
    sandbox_mock.assert_called_once()
    sandbox_args, sandbox_kwargs = sandbox_mock.call_args
    assert sandbox_args[0] is _VALID_GRAPH
    assert sandbox_args[1] is result
    assert sandbox_kwargs == {
        "pipeline_name": "my-pipeline",
        "unverified_registry_ok": True,
        "environment_profile_id": env_id,
        "bound_agent_commands": sentinel_commands,
    }

    # Every invoked positional/async check gets the real graph and result.
    ports_mock.assert_called_once_with(_VALID_GRAPH, result)
    idempotent_mock.assert_called_once_with(_VALID_GRAPH, result)
    failure_mock.assert_called_once_with(_VALID_GRAPH, result)
    parallel_mock.assert_called_once_with(_VALID_GRAPH, result)
    parameter_mock.assert_awaited_once_with(_VALID_GRAPH, session, result)


def test_check_sandbox_agent_config_passes_the_real_nid_to_every_check(monkeypatch):
    """Every ``_check_sandbox_*`` call receives the node's real id, not ``None``."""
    nid = "sandbox-node-1"
    node = {"id": nid, "node_type": "sandbox_agent"}
    result = ValidationResult()

    mocks = {}
    for name in _SANDBOX_CHECKS:
        mock = MagicMock()
        monkeypatch.setattr(f"farna.core.graph_validator.{name}", mock)
        mocks[name] = mock

    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)

    for name, mock in mocks.items():
        mock.assert_called_once()
        args = mock.call_args.args
        assert args[0] is node, name
        assert args[1] == nid, f"{name} did not receive the node id"
        assert args[-1] is result, name


def test_check_sandbox_agent_config_handles_a_graph_without_a_nodes_key():
    """A graph with no ``nodes`` key iterates nothing instead of crashing."""
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"edges": []}, result)
    assert result.is_valid


def test_check_sandbox_agent_config_continues_past_a_non_sandbox_node(monkeypatch):
    """A non-sandbox node before a sandbox node must not stop the scan (``continue``
    not ``break``)."""
    sandbox_id = "sandbox-2"
    sandbox_node = {"id": sandbox_id, "node_type": "sandbox_agent"}
    graph = {
        "nodes": [
            {"id": "plain-1", "node_type": "agent"},
            sandbox_node,
        ],
        "edges": [],
    }
    command_mock = MagicMock()
    monkeypatch.setattr("farna.core.graph_validator._check_sandbox_command", command_mock)

    GraphValidator._check_sandbox_agent_config(graph, ValidationResult())

    command_mock.assert_called_once()
    assert command_mock.call_args.args[0] is sandbox_node
    assert command_mock.call_args.args[1] == sandbox_id


class _RecordingSession:
    """Fake async session that records the statement and returns fixed rows."""

    def __init__(self, rows: list):
        self._rows = rows
        self.statements: list = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        scalars = MagicMock()
        scalars.all.return_value = self._rows
        result = MagicMock()
        result.scalars.return_value = scalars
        return result


async def test_load_bound_sandbox_agent_commands_queries_only_the_bound_agent():
    """The loader selects ``Agent`` filtered to exactly the node's bound id — not
    ``None``, not all agents, and never a ``NULL`` select."""
    from farna.db.models import Agent

    agent_id = uuid.uuid4()
    agent = MagicMock()
    agent.id = agent_id
    agent.agent_commands = ["opencode run"]
    session = _RecordingSession([agent])
    graph = {
        "nodes": [{"id": "n1", "node_type": "sandbox_agent", "agent_id": str(agent_id)}],
        "edges": [],
    }

    loaded = await _load_bound_sandbox_agent_commands(graph, session)

    assert loaded == {agent_id: ["opencode run"]}
    stmt = session.statements[0]
    assert isinstance(stmt, Select)
    assert Agent in [d.get("entity") for d in stmt.column_descriptions]
    where_literal = str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert agent_id.hex in where_literal
    assert "NULL" not in where_literal


async def test_load_bound_sandbox_agent_commands_without_nodes_skips_the_query():
    """A graph with no ``nodes`` key yields an empty map and issues no query."""
    session = _RecordingSession([])

    loaded = await _load_bound_sandbox_agent_commands({}, session)

    assert loaded == {}
    assert session.statements == []


async def test_load_bound_sandbox_agent_commands_with_no_bound_sandbox_skips_query():
    """Only sandbox nodes count; a non-sandbox bound node issues no Agent query."""
    session = AsyncMock()
    graph = {"nodes": [{"id": "a", "node_type": "agent", "agent_id": str(uuid.uuid4())}], "edges": []}

    loaded = await _load_bound_sandbox_agent_commands(graph, session)

    assert loaded == {}
    session.execute.assert_not_awaited()
