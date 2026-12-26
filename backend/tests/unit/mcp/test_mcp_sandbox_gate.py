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
from unittest.mock import AsyncMock, MagicMock, patch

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


class _AgentScalars:
    """``Result.scalars()`` double that both ITERATES (the FAR-488a sync does
    ``for agent in result.scalars():``) and exposes ``.all()`` (the overlay
    loader does ``.scalars().all()``), so one arm serves both callers."""

    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def all(self) -> list[object]:
        return list(self._rows)


class _AgentResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalars(self) -> _AgentScalars:
        return _AgentScalars(self._rows)

    def scalar_one_or_none(self) -> object | None:
        return self._rows[0] if self._rows else None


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
            return _AgentResult(self._agent_rows)
        if "FROM composite_templates" in sql:
            result = MagicMock()
            result.all.return_value = []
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
    overlay check the write proceeds and the first run fails.

    The rejection is a RAISED ``SandboxOverlayValidationError`` (not a returned
    envelope) precisely so the enclosing transaction ROLLS BACK the Agent-row
    sync that ran first (FAR-3144 review MAJOR 1) — see the rollback test below.
    """
    from unittest.mock import AsyncMock, patch

    from farna.api.mcp_tools.pipelines import (
        SandboxOverlayValidationError,
        _replace_pipeline_graph_txn,
    )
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
        pytest.raises(SandboxOverlayValidationError) as raised,
    ):
        await _replace_pipeline_graph_txn(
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
    assert raised.value.detail == str(exc_info.value)
    # FAR-3203: the MCP full-graph write keeps the default (no Agent naming), so
    # its refusal is the byte-identical base message REST produces — the
    # supplying-Agent clause is reserved for library install / workflow import.
    assert "supplied by Agent" not in raised.value.detail
    assert raised.value.field == "nodes"
    replace_mock.assert_not_awaited()


class _TransactionalGraphWriteSession:
    """Session double that models the real transaction's commit/rollback.

    On a clean ``async with`` exit the mutations the body made (the FAR-488a
    sync sets ``agent.agent_commands`` in place) are COMMITTED — nothing is
    restored. On an exception they are ROLLED BACK — every Agent row's
    ``agent_commands`` is restored to its pre-transaction value. That is exactly
    what ``_session`` (``async with factory() as s, s.begin():``) does, and what
    makes this a prove-the-fix: the buggy return-not-raise shape commits the
    rejected write's sync, and the assertion below catches it.
    """

    def __init__(self, pipeline_row: object, agent_rows: list[object]) -> None:
        self._pipeline_row = pipeline_row
        self._agent_rows = agent_rows
        self._prior: list[object] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, stmt: object, *args: object, **kwargs: object):
        sql = str(stmt)
        if "FROM pipelines" in sql:
            result = MagicMock()
            result.scalar_one_or_none.return_value = self._pipeline_row
            return result
        if "FROM agents" in sql:
            return _AgentResult(self._agent_rows)
        if "FROM composite_templates" in sql:
            result = MagicMock()
            result.all.return_value = []
            return result
        raise AssertionError(f"unexpected query: {sql}")

    def get_bind(self):
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        return bind

    async def __aenter__(self):
        self._prior = [None if getattr(a, "agent_commands", None) is None else list(a.agent_commands) for a in self._agent_rows]
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if exc_type is None:
            self.committed = True
        else:
            for row, prior in zip(self._agent_rows, self._prior, strict=True):
                row.agent_commands = prior
            self.rolled_back = True
        return False


async def test_full_graph_write_rejection_rolls_back_the_agent_row_sync():
    """FAR-3144 MAJOR 1 prove-the-fix: a REJECTED MCP write leaves the bound
    Agent row's ``agent_commands`` unchanged.

    Reachable case from the review: Agent X has ``agent_commands=[]`` and is
    bound to node A (declares commands) and node B (script mode). The FAR-488a
    sync runs BEFORE the overlay check and sets X to node A's list; the overlay
    then rejects node B. Because the check RAISES, the transaction rolls the
    sync back — without the raise (the reviewed bug) the sync is committed while
    the graph is refused, corrupting an Agent bound by many pipelines.
    """
    from unittest.mock import AsyncMock, patch

    from farna.api.mcp_tools.pipelines import (
        SandboxOverlayValidationError,
        _replace_pipeline_graph_txn,
    )

    agent_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node_a = {
        "id": str(uuid.uuid4()),
        "node_type": "llm",
        "agent_id": str(agent_id),
        "agent_commands": ["opencode run"],
        "position": {"x": 0, "y": 0},
    }
    node_b = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "python3 main.py",
        "agent_id": str(agent_id),
        "position": {"x": 0, "y": 0},
    }
    agent_row = MagicMock()
    agent_row.id = agent_id
    agent_row.agent_commands = []
    pipeline_row = SimpleNamespace(
        id=pipeline_id,
        owner_team_id=None,
        graph_nodes_json=[],
        run_context_defaults=None,
    )
    session = _TransactionalGraphWriteSession(pipeline_row, [agent_row])

    with (
        patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
        patch("farna.db.crud.pipeline.get_pipeline", AsyncMock(return_value=pipeline_row)),
        patch("farna.db.crud.pipeline.replace_pipeline_graph", AsyncMock()) as replace_mock,
        patch("farna.core.team_visibility.find_connector_team_mismatches", AsyncMock(return_value=[])),
        patch("farna.core.agent_command_sync.append_published_version", new_callable=AsyncMock) as append_mock,
        pytest.raises(SandboxOverlayValidationError, match="mutually exclusive"),
    ):
        await _replace_pipeline_graph_txn(
            _ORG_ID,
            pipeline_id,
            str(pipeline_id),
            [node_a, node_b],
            [],
            is_privileged=False,
            graph_account_id=None,
            is_guardrail_admin=False,
        )

    # The transaction rolled back: the sync's mutation of Agent X was discarded,
    # and the graph write was never reached.
    assert session.rolled_back
    assert not session.committed
    assert not agent_row.agent_commands
    assert append_mock.await_count == 1
    replace_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# FAR-3144 (review FAIL): the PUBLIC tool path must surface the rejection as the
# REST-parity ``validation_failed`` envelope. The tests above drive
# ``_replace_pipeline_graph_txn`` directly and assert the RAISED exception; none
# exercised ``_update_pipeline_graph_impl``'s ``except
# SandboxOverlayValidationError`` handler (pipelines.py:1900), so the envelope
# the caller actually receives was never asserted. This drives the public
# ``update_pipeline_graph`` through the REAL transaction double to the raise and
# back out through the handler.
# ---------------------------------------------------------------------------


def _set_mcp_ctx() -> None:
    from farna.api.mcp_server import _ctx_auth_token, _ctx_auth_type, _ctx_org_id, _ctx_role, _ctx_user_id

    _ctx_org_id.set(_ORG_ID)
    _ctx_role.set("operator")
    _ctx_user_id.set(uuid.UUID("00000000-0000-0000-0000-000000000002"))
    _ctx_auth_token.set("mk_testprefix_testsecretkey1234567890abc")
    _ctx_auth_type.set("api_key")


def _clear_mcp_ctx() -> None:
    from farna.api.mcp_server import _ctx_auth_token, _ctx_auth_type, _ctx_org_id, _ctx_role, _ctx_user_id

    _ctx_org_id.set(None)
    _ctx_role.set(None)
    _ctx_user_id.set(None)
    _ctx_auth_token.set(None)
    _ctx_auth_type.set(None)


async def test_public_tool_returns_the_rest_parity_envelope_on_sandbox_overlay_rejection():
    """FAR-3144 review FAIL prove-the-fix: ``update_pipeline_graph`` (the public
    MCP tool) maps the raised ``SandboxOverlayValidationError`` to the SAME
    ``validation_failed`` envelope REST's save validation returns, with
    ``field == "nodes"`` and the shared mode-check message as ``detail``.

    Without the handler at pipelines.py:1900 the exception would escape the
    impl; the tool wrapper's generic ``except Exception`` would then answer
    ``server_error`` instead of an actionable validation refusal.
    """
    from unittest.mock import AsyncMock, patch

    from farna.api.mcp_server import update_pipeline_graph
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config

    _set_mcp_ctx()
    try:
        agent_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        node = {
            "id": str(uuid.uuid4()),
            "node_type": "sandbox_agent",
            "mode": "script",
            "script_command": "python3 main.py",
            "agent_id": str(agent_id),
            "template_id": "opencode",
            "position": {"x": 0, "y": 0},
        }
        agent_row = MagicMock()
        agent_row.id = agent_id
        # Non-empty Agent commands: the snapshot overlay would turn this script
        # node into "both command kinds present", so the save must refuse it.
        agent_row.agent_commands = ["opencode run"]
        pipeline_row = SimpleNamespace(
            id=pipeline_id,
            owner_team_id=None,
            graph_nodes_json=[],
            run_context_defaults=None,
        )
        session = _GraphWriteSession(pipeline_row, [agent_row])

        with (
            patch("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True)),
            patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
            patch("farna.db.crud.pipeline.get_pipeline", AsyncMock(return_value=pipeline_row)),
            patch("farna.db.crud.pipeline.replace_pipeline_graph", AsyncMock()) as replace_mock,
            patch("farna.core.team_visibility.find_connector_team_mismatches", AsyncMock(return_value=[])),
        ):
            result = await update_pipeline_graph(
                pipeline_id=str(pipeline_id),
                nodes=[node],
                edges=[],
            )

        # The same message REST's save validation surfaces for the OVERLAID node.
        with pytest.raises(ValueError, match="mutually exclusive") as exc_info:
            _validate_sandbox_mode_config({**node, "agent_commands": ["opencode run"]})

        assert result == {
            "error": "validation_failed",
            "field": "nodes",
            "detail": str(exc_info.value),
        }
        # FAR-3203: the public MCP tool must carry the base message with no
        # supplying-Agent label (MCP == REST parity, FAR-3144).
        assert "supplied by Agent" not in result["detail"]
        # The graph write was never reached: the raise unwound the transaction.
        replace_mock.assert_not_awaited()
    finally:
        _clear_mcp_ctx()


# ---------------------------------------------------------------------------
# FAR-3180: the MCP write surfaces must reject a graph whose first run fails
# the sandbox COMMAND checks after the run snapshot overlays the bound Agent's
# ``agent_commands``.
#
# Gap 1 — the raw node gate (``_validate_sandbox_nodes``) validates the node's
# OWN commands, before the overlay, so it cannot see a broken template the bound
# Agent supplies. The overlay helper now runs the shared Jinja check too.
# Gap 2 — ``bind_connector_to_node`` re-persists the graph and mints a snapshot
# with no overlay check at all, so it could re-save a legacy conflicting graph.
# It cannot INTRODUCE the conflict (a bind only changes ``connector_binding`` /
# ``idempotent``); when the check fails the stored graph already conflicted, and
# the bind is refused rather than persisting it again.
# ---------------------------------------------------------------------------

_BROKEN_JINJA_COMMANDS = ["opencode --model {{ \\\\ }}"]


def _sandbox_overlay_node(agent_id: uuid.UUID, **overrides: object) -> dict:
    node: dict = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "agent_prompt": "Do the thing",
        "agent_commands": ["opencode run --auto"],
        "agent_id": str(agent_id),
    }
    node.update(overrides)
    return node


def _bound_agent_row(agent_id: uuid.UUID, commands: list[str]) -> MagicMock:
    row = MagicMock()
    row.id = agent_id
    row.agent_commands = commands
    row.token_budget = None
    row.prompt_template = None
    row.model_backend_id = None
    row.parameter_schema_id = None
    row.schema_profile = None
    return row


async def _invoke_bind_on_graph(
    *,
    graph_nodes: list[dict],
    agent_rows: list[object],
    node_id: uuid.UUID,
    snapshot_mock: AsyncMock | None = None,
) -> tuple[dict, object]:
    """Drive the real ``bind_connector_to_node`` against a doubled DB session.

    The session serves the pipeline row lock first and, when *agent_rows* is
    non-empty, the overlay loader's Agent query second — the exact order the
    tool issues them.
    """
    from farna.api.mcp_server import bind_connector_to_node

    pipeline_id = uuid.uuid4()
    pipeline_row = SimpleNamespace(
        id=pipeline_id,
        owner_team_id=None,
        graph_nodes_json=graph_nodes,
        run_context_defaults=None,
    )
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = pipeline_row
    if agent_rows:
        agent_result = MagicMock()
        agent_result.scalars.return_value.all.return_value = agent_rows
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[pipeline_result, agent_result])
    else:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=pipeline_result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    connector = MagicMock(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        organisation_id=_ORG_ID,
        name="gh",
        visibility="org",
        owner_team_id=None,
        connector_type_id="github",
        allowed_operations=["read"],
    )
    mint = snapshot_mock if snapshot_mock is not None else AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    _set_mcp_ctx()
    try:
        with (
            patch("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True)),
            patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
            patch(
                "farna.db.crud.connector_instance.get_connector_instance",
                new=AsyncMock(return_value=connector),
            ),
            patch("farna.db.crud.pipeline_snapshot.create_snapshot_edit", new=mint),
        ):
            result = await bind_connector_to_node(
                pipeline_id=str(pipeline_id),
                node_id=str(node_id),
                connector_type="github",
                connector_instance_id=str(connector.id),
                operation="query",
                resource="pr_files",
            )
    finally:
        _clear_mcp_ctx()
    return result, pipeline_row


async def test_bind_refuses_to_resave_a_graph_whose_bound_agent_supplies_broken_jinja():
    """FAR-3180 gap 2 (and gap 1 on the public surface): a bind re-persists the
    graph and mints a snapshot, so it must not re-save a graph whose first run
    fails ``SANDBOX_BAD_JINJA_TEMPLATE``.

    The Agent row was edited to a broken template AFTER the graph was saved, so
    the node's OWN commands are still valid (a bind does not sync them). The
    refusal carries the SAME message run-start validation produces."""
    node_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    connector_node = {"id": str(node_id), "node_type": "connector"}
    graph_nodes = [_sandbox_overlay_node(agent_id), connector_node]

    snapshot_mock = AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    result, pipeline_row = await _invoke_bind_on_graph(
        graph_nodes=graph_nodes,
        agent_rows=[_bound_agent_row(agent_id, _BROKEN_JINJA_COMMANDS)],
        node_id=node_id,
        snapshot_mock=snapshot_mock,
    )

    from farna.core.pipeline_engine.sandbox_mode import validate_sandbox_agent_command_jinja

    conflict_node = graph_nodes[0]
    expected = validate_sandbox_agent_command_jinja({**conflict_node, "agent_commands": _BROKEN_JINJA_COMMANDS})
    assert expected is not None
    assert result == {"error": "validation_failed", "field": "nodes", "detail": expected}
    # Nothing was persisted: the connector node on the row is untouched and no
    # edit snapshot was minted for the refused write.
    assert "connector_binding" not in pipeline_row.graph_nodes_json[1]
    snapshot_mock.assert_not_awaited()


async def test_bind_refuses_to_resave_a_legacy_graph_that_fails_the_mode_check():
    """FAR-3180 gap 2: the same refusal for the ``SANDBOX_MISSING_COMMAND``
    conflict the full-graph writer already rejects (FAR-3144). A script-mode
    node bound to an Agent that supplies commands would materialise BOTH command
    kinds in the run snapshot; the bind must not re-save it."""
    node_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    connector_node = {"id": str(node_id), "node_type": "connector"}
    conflict_node = _sandbox_overlay_node(agent_id, mode="script", script_command="python3 main.py")
    conflict_node.pop("agent_commands")
    graph_nodes = [conflict_node, connector_node]

    snapshot_mock = AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    result, pipeline_row = await _invoke_bind_on_graph(
        graph_nodes=graph_nodes,
        agent_rows=[_bound_agent_row(agent_id, ["opencode run"])],
        node_id=node_id,
        snapshot_mock=snapshot_mock,
    )

    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config

    with pytest.raises(ValueError, match="mutually exclusive") as exc_info:
        _validate_sandbox_mode_config({**conflict_node, "agent_commands": ["opencode run"]})
    assert result == {"error": "validation_failed", "field": "nodes", "detail": str(exc_info.value)}
    assert "connector_binding" not in pipeline_row.graph_nodes_json[1]
    snapshot_mock.assert_not_awaited()


async def test_bind_does_not_block_a_no_op_rebind_on_a_conflicting_graph():
    """FAR-3180 over-blocking guard: a re-bind that changes NOTHING writes no new
    graph state and mints no snapshot, so it is not refused over a pre-existing
    sandbox problem it could not have introduced (and never issues the overlay's
    Agent load)."""
    node_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    connector_binding = {
        "type": "github",
        "instance_id": "11111111-1111-1111-1111-111111111111",
        "operation": "query",
        "resource": "pr_files",
    }
    connector_node = {"id": str(node_id), "node_type": "connector", "connector_binding": connector_binding}
    graph_nodes = [_sandbox_overlay_node(agent_id, mode="script", script_command="python3 main.py"), connector_node]
    graph_nodes[0].pop("agent_commands")

    pipeline_row = SimpleNamespace(
        id=uuid.uuid4(),
        owner_team_id=None,
        graph_nodes_json=graph_nodes,
        run_context_defaults=None,
    )
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = pipeline_row
    session = AsyncMock()
    session.execute = AsyncMock(return_value=pipeline_result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    connector = MagicMock(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        organisation_id=_ORG_ID,
        name="gh",
        visibility="org",
        owner_team_id=None,
        connector_type_id="github",
        allowed_operations=["read"],
    )
    from farna.api.mcp_server import bind_connector_to_node

    _set_mcp_ctx()
    try:
        with (
            patch("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True)),
            patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
            patch(
                "farna.db.crud.connector_instance.get_connector_instance",
                new=AsyncMock(return_value=connector),
            ),
            patch("farna.db.crud.pipeline._graph_content_unchanged", return_value=True),
            patch(
                "farna.db.crud.pipeline_snapshot.create_snapshot_edit",
                new=AsyncMock(return_value=SimpleNamespace(snapshot_version=1)),
            ) as snapshot_mock,
        ):
            result = await bind_connector_to_node(
                pipeline_id=str(pipeline_row.id),
                node_id=str(node_id),
                connector_type="github",
                connector_instance_id=str(connector.id),
                operation="query",
                resource="pr_files",
            )
    finally:
        _clear_mcp_ctx()

    assert result["status"] == "bound"
    # One query (the pipeline row lock) and nothing else: the overlay's Agent
    # load never ran, and no edit snapshot was minted for an unchanged graph.
    assert session.execute.await_count == 1
    snapshot_mock.assert_not_awaited()


async def test_bind_still_persists_a_valid_changed_graph_and_mints_its_snapshot():
    """FAR-3180: the added overlay check must not disturb a normal bind. A valid
    graph that the bind changes is still persisted and still records its edit
    snapshot — the happy path the refusal tests sit beside."""
    node_id = uuid.uuid4()
    connector_node = {"id": str(node_id), "node_type": "connector"}
    graph_nodes = [connector_node]

    pipeline_row = SimpleNamespace(
        id=uuid.uuid4(),
        owner_team_id=None,
        graph_nodes_json=graph_nodes,
        run_context_defaults=None,
    )
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = pipeline_row
    session = AsyncMock()
    session.execute = AsyncMock(return_value=pipeline_result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    connector = MagicMock(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        organisation_id=_ORG_ID,
        name="gh",
        visibility="org",
        owner_team_id=None,
        connector_type_id="github",
        allowed_operations=["read"],
    )
    snapshot_mock = AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    from farna.api.mcp_server import bind_connector_to_node

    _set_mcp_ctx()
    try:
        with (
            patch("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True)),
            patch("farna.api.mcp_server._session", MagicMock(return_value=session)),
            patch(
                "farna.db.crud.connector_instance.get_connector_instance",
                new=AsyncMock(return_value=connector),
            ),
            patch(
                "farna.db.crud.pipeline_snapshot.create_snapshot_edit",
                new=snapshot_mock,
            ),
        ):
            result = await bind_connector_to_node(
                pipeline_id=str(pipeline_row.id),
                node_id=str(node_id),
                connector_type="github",
                connector_instance_id=str(connector.id),
                operation="query",
                resource="pr_files",
            )
    finally:
        _clear_mcp_ctx()

    assert result["status"] == "bound", result
    assert pipeline_row.graph_nodes_json[0]["connector_binding"]["resource"] == "pr_files"
    snapshot_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# FAR-3180 residual: two more run-path checks read the OVERLAID agent_commands
# and are reachable through an Agent row (Agent create/update does not validate
# them). The bind path re-persists the graph and mints a snapshot WITHOUT the
# FAR-488a Agent-row sync, so a bind can re-save an Agent edit made after the
# graph was written — the reachable surface where the first run would then fail.
# ---------------------------------------------------------------------------

_HEREDOC_ITEM_COMMANDS = ["cat <<'PY' > /tmp/x.py\nprint(1)\nPY", "python3 /tmp/x.py"]
_LITERAL_GIT_CLONE_COMMANDS = ["git clone https://github.com/org/repo.git repo"]
_VALID_WORKSPACE_INPUT = {"dest": "/home/user/repo", "url": "https://github.com/org/repo.git", "ref": {"kind": "branch"}}


async def test_bind_refuses_to_resave_a_graph_whose_bound_agent_supplies_a_heredoc_terminator_item():
    """FAR-3180 prove-the-fix (heredoc, real write path): the node's own commands
    are valid; the Agent row was edited afterwards to a multi-item list whose item
    ends in its own heredoc terminator. The bind mints a snapshot from that row,
    so it must refuse with ``SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM`` rather than
    re-save a graph whose first run fails it."""
    node_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    connector_node = {"id": str(node_id), "node_type": "connector"}
    graph_nodes = [_sandbox_overlay_node(agent_id), connector_node]

    snapshot_mock = AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    result, pipeline_row = await _invoke_bind_on_graph(
        graph_nodes=graph_nodes,
        agent_rows=[_bound_agent_row(agent_id, _HEREDOC_ITEM_COMMANDS)],
        node_id=node_id,
        snapshot_mock=snapshot_mock,
    )

    from farna.core.graph_validator import ValidationResult, _check_sandbox_heredoc_list_item

    check = ValidationResult()
    _check_sandbox_heredoc_list_item({**graph_nodes[0], "agent_commands": _HEREDOC_ITEM_COMMANDS}, graph_nodes[0]["id"], check)
    expected = next(i.message for i in check.issues if i.code == "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM")

    assert result == {"error": "validation_failed", "field": "nodes", "detail": expected}
    assert "connector_binding" not in pipeline_row.graph_nodes_json[1]
    snapshot_mock.assert_not_awaited()


async def test_bind_refuses_to_resave_a_graph_whose_bound_agent_supplies_a_literal_git_clone():
    """FAR-3180 prove-the-fix (managed inputs, real write path): the node declares
    managed workspace inputs and its OWN commands are valid; the Agent row was
    edited afterwards to a literal ``git clone``. The bind mints a snapshot from
    that row, so it must refuse with ``SANDBOX_MANAGED_INPUTS_INVALID``."""
    node_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    connector_node = {"id": str(node_id), "node_type": "connector"}
    graph_nodes = [
        _sandbox_overlay_node(agent_id, workspace_inputs=[_VALID_WORKSPACE_INPUT]),
        connector_node,
    ]

    snapshot_mock = AsyncMock(return_value=SimpleNamespace(snapshot_version=1))
    result, pipeline_row = await _invoke_bind_on_graph(
        graph_nodes=graph_nodes,
        agent_rows=[_bound_agent_row(agent_id, _LITERAL_GIT_CLONE_COMMANDS)],
        node_id=node_id,
        snapshot_mock=snapshot_mock,
    )

    from farna.core.graph_validator import ValidationResult, _check_sandbox_managed_inputs

    check = ValidationResult()
    _check_sandbox_managed_inputs({**graph_nodes[0], "agent_commands": _LITERAL_GIT_CLONE_COMMANDS}, graph_nodes[0]["id"], check)
    expected = next(i.message for i in check.issues if i.code == "SANDBOX_MANAGED_INPUTS_INVALID")

    assert result == {"error": "validation_failed", "field": "nodes", "detail": expected}
    assert "literal 'git clone'" in result["detail"]
    assert "connector_binding" not in pipeline_row.graph_nodes_json[1]
    snapshot_mock.assert_not_awaited()
