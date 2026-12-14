"""Unit tests for check-related executor and HITL gate behaviour.

Retired suite-aggregation tests (evaluate_suite, CheckSuiteBlockedError,
SuiteCheckResult) removed in FAR-1105 chunk 5c.
"""

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest


class TestCheckResultCascadeConfig:
    """DB-level cascade from checks to check_results is configured (PRD 8.17).

    check_results.check_id carries ``ondelete="CASCADE"`` so deleting an check
    removes its stored results. Verified against the SQLAlchemy FK metadata
    (the behaviour is DB-enforced at the constraint level). After the FAR-1100
    read cutover the FK targets the ``checks`` table, not ``check_definitions``.
    """

    def test_check_result_fk_cascades_on_check_delete(self) -> None:
        from farna.db.models.check_result import CheckResult

        fk = next(iter(CheckResult.__table__.c.check_id.foreign_keys))
        assert fk.ondelete == "CASCADE"
        assert fk.column.table.name == "checks"


# ---------------------------------------------------------------------------
# Executor check-definition loading — pipeline-level (no node_id) defs excluded
# ---------------------------------------------------------------------------


def _make_check_row(
    *,
    check_id: uuid.UUID | None = None,
    node_id: uuid.UUID | None = None,
    name: str = "check",
    suite_id: str | None = None,
    pass_threshold: float | None = None,
    pipeline_id: uuid.UUID | None = None,
) -> MagicMock:
    """A mock ``Check`` ORM row with the attributes the executor reads."""
    row = MagicMock()
    row.id = check_id or uuid4()
    row.node_id = node_id
    row.name = name
    row.check_type = "regex"
    row.config_json = {"pattern": "x"}
    row.pass_threshold = pass_threshold
    row.suite_id = suite_id
    row.version = 1
    row.pipeline_id = pipeline_id or uuid4()
    return row


def _make_policy_gate_row(*, action: str = "warn") -> MagicMock:
    """A mock ``PolicyGate`` ORM row carrying the ``action`` the executor reads."""
    gate = MagicMock()
    gate.action = action
    return gate


class TestBuildCheckDefsByNode:
    def test_pipeline_level_def_without_node_id_is_skipped(self) -> None:
        """An check definition with no node_id is pipeline-level — the executor
        must NOT attach it to any node for check-before-interrupt."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_uuid = uuid4()
        rows = [
            (_make_check_row(node_id=node_uuid, name="node-scoped"), _make_policy_gate_row()),
            (_make_check_row(node_id=None, name="pipeline-level"), None),
        ]
        org_id = uuid4()
        pipeline_id = uuid4()

        by_node = PipelineExecutor._build_check_defs_by_node(rows, org_id, pipeline_id)

        assert list(by_node.keys()) == [str(node_uuid)]
        attached = by_node[str(node_uuid)]
        assert len(attached) == 1
        assert attached[0].name == "node-scoped"

    def test_empty_rows_returns_empty_map(self) -> None:
        from farna.core.pipeline_engine.executor import PipelineExecutor

        by_node = PipelineExecutor._build_check_defs_by_node([], uuid4(), uuid4())
        assert by_node == {}

    def test_node_id_used_as_dict_key(self) -> None:
        """The DTO key is the node id string — gate nodes use it to look up checks."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_uuid = uuid4()
        rows = [
            (_make_check_row(node_id=node_uuid, name="e1"), _make_policy_gate_row()),
            (_make_check_row(node_id=node_uuid, name="e2"), _make_policy_gate_row()),
        ]
        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())
        assert len(by_node[str(node_uuid)]) == 2


class TestLoadCheckDefsForPipeline:
    async def test_only_node_scoped_defs_are_loaded(self) -> None:
        """The executor's loading query filters to node_id IS NOT NULL — a
        pipeline-level def (no node_id) never reaches the check-before-interrupt
        gate function."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        session = AsyncMock()
        node_scoped = _make_check_row(node_id=uuid4(), name="node-check")
        pipeline_level = _make_check_row(node_id=None, name="pipeline-check")
        result = MagicMock()
        result.scalars.return_value.all.return_value = [node_scoped, pipeline_level]
        session.execute = AsyncMock(return_value=result)

        executor = PipelineExecutor(MagicMock())
        await executor._load_check_defs_for_pipeline(session, uuid4())

        # Assert on the compiled WHERE clause, not on the mock rows: the mock
        # returns whatever the SQL returns, so checking the returned names can
        # never detect a dropped `node_id IS NOT NULL` filter.
        stmt = session.execute.call_args[0][0]
        where_sql = str(stmt.whereclause) if stmt.whereclause is not None else ""
        assert "node_id" in where_sql, f"loading query must filter on node_id, got: {where_sql}"
        assert "IS NOT NULL" in where_sql, f"loading query must filter node_id IS NOT NULL, got: {where_sql}"


# ---------------------------------------------------------------------------
# HITL gate condition edge cases — falsy values and invalid expressions
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _interrupt_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the gate's interrupt() raise GraphInterrupt so a truthy condition
    reaching the interrupt is distinguishable from a falsy-condition skip."""

    def raise_interrupt(value: Any) -> None:
        from langgraph.errors import GraphInterrupt
        from langgraph.types import Interrupt

        raise GraphInterrupt((Interrupt(value=value),))

    monkeypatch.setattr("farna.core.pipeline_engine.node_runner.interrupt", raise_interrupt)


class TestHitlReviewConditionFalsy:
    def test_condition_false_literal_skips_gate(self) -> None:
        """JMESPath condition evaluating to the ``False`` literal → falsy → skip."""
        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> dict[str, Any]:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "ready == `false`"})
            return await node_fn({"ready": True, "artifacts": []})

        result = asyncio.run(_run())
        assert result["artifacts"][0]["status"] == "condition_skipped"

    def test_condition_empty_list_skips_gate(self) -> None:
        """JMESPath condition returning an empty list → falsy → gate skipped."""
        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> dict[str, Any]:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "items"})
            return await node_fn({"items": [], "artifacts": []})

        result = asyncio.run(_run())
        assert result["artifacts"][0]["status"] == "condition_skipped"

    def test_condition_empty_dict_skips_gate(self) -> None:
        """JMESPath condition returning an empty dict → falsy → gate skipped."""
        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> dict[str, Any]:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "obj"})
            return await node_fn({"obj": {}, "artifacts": []})

        result = asyncio.run(_run())
        assert result["artifacts"][0]["status"] == "condition_skipped"

    def test_condition_non_empty_list_is_truthy(self) -> None:
        """A non-empty list is truthy — the gate proceeds to the interrupt."""
        from langgraph.errors import GraphInterrupt

        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> None:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "items"})
            await node_fn({"items": [1], "artifacts": [], "_hitl_reviews": []})

        with pytest.raises(GraphInterrupt):
            asyncio.run(_run())

    def test_condition_invalid_expression_raises_value_error(self) -> None:
        """An unparseable JMESPath expression raises ValueError (percolates as
        a node error instead of silently treating the gate as pass-through)."""
        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> None:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "items[0"})
            await node_fn({"artifacts": []})

        with pytest.raises(ValueError, match="Invalid HITL gate condition expression"):
            asyncio.run(_run())

    def test_condition_runtime_error_percolates_as_jmespath_error(self) -> None:
        """A JMESPath runtime error during search (e.g. type error in a function)
        propagates as a JMESPathError node error rather than being swallowed."""
        import jmespath

        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> None:
            node_fn = make_hitl_review_fn({"review_id": "g", "condition": "abs(score)"})
            await node_fn({"score": "not-a-number", "artifacts": []})

        with pytest.raises(jmespath.exceptions.JMESPathError):
            asyncio.run(_run())


class TestCheckBlockShortCircuitsRemainingChecks:
    def test_block_failure_skips_remaining_checks(self) -> None:
        """A block-level check failure short-circuits the check loop — checks
        listed AFTER the failing one are never evaluated. This is the
        check_block.feature "remaining checks are not evaluated" expectation."""
        from farna.core.check_engine import CheckBlockedError, CheckDefinition, CheckType
        from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

        async def _run() -> None:
            check_blocking = CheckDefinition(
                id=uuid4(),
                org_id=uuid4(),
                name="blocking-check",
                check_type=CheckType.REGEX,
                config={"pattern": "pass", "field": "level"},
                failure_behaviour="block",
            )
            check_after = CheckDefinition(
                id=uuid4(),
                org_id=uuid4(),
                name="should-not-run",
                check_type=CheckType.REGEX,
                config={"pattern": "ALWAYS-PASS", "field": "level"},
                failure_behaviour="block",
            )
            node_fn = make_hitl_review_fn(
                {"review_id": "g"},
                check_definitions=[check_blocking, check_after],
            )
            await node_fn({"level": "fail", "artifacts": [], "_hitl_reviews": []})

        with pytest.raises(CheckBlockedError, match="blocking-check"):
            asyncio.run(_run())
        # The raised error names the FIRST check ("blocking-check"). If the loop
        # had reached "should-not-run", its pattern ALWAYS-PASS also fails to
        # match state {"level": "fail"} (re.search is literal here), so it
        # would raise a SECOND CheckBlockedError naming "should-not-run". The
        # single raise on the first failing check proves the loop stopped there.
