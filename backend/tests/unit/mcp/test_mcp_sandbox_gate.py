"""Unit tests for the MCP ``update_pipeline_graph`` sandbox gate (FAR-296/FAR-226).

``_validate_sandbox_nodes`` is the API-layer gate applied to the raw node
dicts of ``update_pipeline_graph`` before the graph is persisted. It routes
through the same shared helpers the Pydantic model, node runner, and
GraphValidator use, so save-time and run-time validation agree.

FAR-226: a sandbox_agent ``agent_command`` with broken Jinja syntax must be
rejected HERE (the MCP save path) as a clear config error — not surface later
as an opaque instant-fail for every run of the pipeline.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from farna.api.mcp_server import _validate_sandbox_nodes


def _sandbox_node(**overrides: object) -> dict:
    node: dict = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "agent_prompt": "Do the thing",
        "agent_commands": ["opencode run"],
        "template_id": "opencode",
    }
    node.update(overrides)
    return node


def test_valid_llm_node_passes():
    """A well-formed llm-mode sandbox_agent node passes the gate."""
    assert _validate_sandbox_nodes([_sandbox_node()]) is None


def test_valid_jinja_template_passes():
    """A renderable agent_command with {{ }} references passes the gate."""
    assert _validate_sandbox_nodes([_sandbox_node(agent_commands=["opencode run --model {{ input.model }} --auto"])]) is None


def test_broken_jinja_rejected_at_save_time():
    """FAR-226: an invalid backslash in agent_command is rejected by the MCP save path."""
    err = _validate_sandbox_nodes([_sandbox_node(agent_commands=["opencode --model {{ \\\\ }}"])])
    assert err is not None
    assert err["error"] == "validation_failed"
    assert err["field"] == "nodes"
    assert "agent_commands" in err["detail"]


def test_broken_jinja_rejected_in_agent_commands_list():
    """FAR-226: the joined agent_commands list form is validated too."""
    node = _sandbox_node(agent_commands=[None])
    node["agent_commands"] = ["opencode run", "--model {{ \\\\ }}"]
    err = _validate_sandbox_nodes([node])
    assert err is not None
    assert err["error"] == "validation_failed"
    assert "agent_commands" in err["detail"]


def test_script_mode_not_jinja_checked():
    """FAR-226: script mode runs script_command verbatim — Jinja-ish content passes."""
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "echo {{ not_a_template }}",
        "template_id": "opencode",
    }
    assert _validate_sandbox_nodes([node]) is None


def test_non_sandbox_nodes_skipped():
    """Only sandbox_agent nodes are validated by the gate."""
    agent = {"id": str(uuid.uuid4()), "node_type": "agent", "agent_commands": ["{{ \\\\ }}"]}
    assert _validate_sandbox_nodes([agent]) is None


def test_mode_error_still_surfaced():
    """FAR-296 mode errors (both command kinds present) are surfaced by the gate."""
    node = _sandbox_node(script_command="python3 main.py")
    err = _validate_sandbox_nodes([node])
    assert err is not None
    assert err["error"] == "validation_failed"
    assert "mutually exclusive" in err["detail"]


# ---------------------------------------------------------------------------
# FAR-3144: the MCP FULL-GRAPH write seam must reject a graph whose run
# snapshot would fail SANDBOX_MISSING_COMMAND because the bound Agent overlays
# its ``agent_commands`` onto the node. ``_validate_sandbox_nodes`` runs on the
# RAW body (no session, no overlay), so the parity check lives in the write
# transaction, after the Agent-row sync, and routes through the shared validator.
# ---------------------------------------------------------------------------

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class _GraphWriteSession:
    """Minimal session double for ``_replace_pipeline_graph_txn``.

    Serves the pipeline row lock and the bound-Agent load; the dialect reports
    SQLite so the Postgres-only row-lock timeout is a no-op.
    """

    def __init__(self, pipeline_row: object, agent_rows: list[object]) -> None:
        self._pipeline_row = pipeline_row
        self._agent_rows = agent_rows
        self.queries: list[str] = []

    async def execute(self, stmt: object, *args: object, **kwargs: object):
        sql = str(stmt)
        self.queries.append(sql)
        result = MagicMock()
        if "FROM pipelines" in sql:
            result.scalar_one_or_none.return_value = self._pipeline_row
            return result
        if "FROM agents" in sql:
            result.scalars.return_value.all.return_value = self._agent_rows
            return result
        raise AssertionError(f"unexpected query: {sql}")

    def get_bind(self):
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        return bind

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


async def test_full_graph_write_rejects_snapshot_sandbox_conflict():
    """FAR-3144 prove-the-fix: a script-mode node bound to an Agent whose
    ``agent_commands`` is non-empty is rejected at the MCP write seam with the
    SAME message REST returns, and the graph is never persisted. Without the
    overlay check the write proceeds and the first run fails."""
    from unittest.mock import AsyncMock, patch

    from farna.api.mcp_tools.pipelines import _replace_pipeline_graph_txn
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config

    agent_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "python3 main.py",
        "agent_id": str(agent_id),
        "position": {"x": 0, "y": 0},
    }
    agent_row = MagicMock()
    agent_row.id = agent_id
    agent_row.agent_commands = ["opencode run"]
    pipeline_row = SimpleNamespace(
        id=pipeline_id,
        owner_team_id=None,
        graph_nodes_json=[],
        run_context_defaults=None,
    )
    session = _GraphWriteSession(pipeline_row, [agent_row])

    with (
        patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
        patch("farna.db.crud.pipeline.get_pipeline", AsyncMock(return_value=pipeline_row)),
        patch("farna.db.crud.pipeline.replace_pipeline_graph", AsyncMock()) as replace_mock,
        patch("farna.core.team_visibility.find_connector_team_mismatches", AsyncMock(return_value=[])),
    ):
        outcome = await _replace_pipeline_graph_txn(
            _ORG_ID,
            pipeline_id,
            str(pipeline_id),
            [node],
            [],
            is_privileged=False,
            graph_account_id=None,
            is_guardrail_admin=False,
        )

    # The same message REST's save validation surfaces (issue.message ==
    # str(ValueError) from the shared mode check on the OVERLAID node).
    with pytest.raises(ValueError, match="mutually exclusive") as exc_info:
        _validate_sandbox_mode_config({**node, "agent_commands": ["opencode run"]})
    assert outcome == {"error": "validation_failed", "field": "nodes", "detail": str(exc_info.value)}
    replace_mock.assert_not_awaited()
