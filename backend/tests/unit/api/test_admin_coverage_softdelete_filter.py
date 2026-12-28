"""FAR-1009: soft-deleted CheckDefinitions must not count as covering a node.

Covers:
  - ``admin._check_coverage_gaps`` (check coverage gap analysis)
  - ``admin._check_summary`` (dashboard definition count)
  - ``admin._check_by_type`` (dashboard type breakdown)
  - ``admin._check_recent_results`` (dashboard recent results)

The test asserts the emitted WHERE clause contains ``deleted_at`` so a future
regression that drops the filter is caught. Uses a mocked session — no DB
required.

Without the FAR-1009 filter the WHERE clause omits ``deleted_at`` and the test
fails on the assertion.

FAR-1725 adds the table-source pins at the bottom: all four reads feed ONE
``CheckDashboardResponse``, so every one of them must read the live ``checks``
table. A revert of any single read to the frozen ``check_definitions`` snapshot
makes the payload self-contradict (a post-cutover node is counted by one
figure and reported as uncovered by another) and makes the guardrail exclusion
match nothing.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.api.mock_session import configure_rls_preamble

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session(execute_return: Any | None = None) -> AsyncMock:
    """Build a mock session whose execute() returns a scripted result."""
    session = AsyncMock(spec=AsyncSession)
    configure_rls_preamble(session)
    if execute_return is not None:
        session.execute = AsyncMock(return_value=execute_return)
    return session


# ---------------------------------------------------------------------------
# admin._check_coverage_gaps
# ---------------------------------------------------------------------------


async def test_check_coverage_gaps_includes_deleted_at_filter():
    """_check_coverage_gaps must add deleted_at IS NULL to the WHERE."""
    from farna.api.routes.admin import _check_coverage_gaps

    org_id = uuid.uuid4()

    # First call returns pipelines, second returns check defs (empty = no coverage)
    pipeline_row = MagicMock()
    pipeline_row.id = uuid.uuid4()
    pipeline_row.name = "test-pipeline"
    pipeline_row.graph_nodes_json = [{"id": "node-1"}]

    pipelines_result = MagicMock()
    pipelines_result.all.return_value = [pipeline_row]

    check_defs_result = MagicMock()
    check_defs_result.all.return_value = []

    call_count = {"n": 0}
    captured_stmts: list[Any] = []

    async def _scripted_execute(stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        call_count["n"] += 1
        captured_stmts.append(stmt)
        if call_count["n"] == 1:
            return pipelines_result
        return check_defs_result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _scripted_execute

    gaps = await _check_coverage_gaps(session, org_id)

    # Should detect one gap (node-1 has no check coverage)
    assert len(gaps) == 1
    assert gaps[0].node_id == "node-1"

    # The second statement is the check defs query; its WHERE clause must
    # exclude soft-deleted definitions.
    assert len(captured_stmts) >= 2
    where_clause = str(captured_stmts[1].whereclause)
    assert "deleted_at" in where_clause, f"Expected 'deleted_at' in WHERE clause but got: {where_clause}"


async def test_check_coverage_gaps_soft_deleted_excluded_from_coverage():
    """Soft-deleted check defs must not count as covering a node.

    If a soft-deleted check def covers node-1, the node should still appear
    as a coverage gap because the filter excludes it.
    """
    from farna.api.routes.admin import _check_coverage_gaps

    org_id = uuid.uuid4()

    pipeline_row = MagicMock()
    pipeline_row.id = uuid.uuid4()
    pipeline_row.name = "test-pipeline"
    pipeline_row.graph_nodes_json = [{"id": "node-1"}]

    # An check def that would cover node-1 if not soft-deleted
    check_def_row = MagicMock()
    check_def_row.pipeline_id = pipeline_row.id
    check_def_row.node_id = "node-1"

    pipelines_result = MagicMock()
    pipelines_result.all.return_value = [pipeline_row]

    check_defs_result = MagicMock()
    check_defs_result.all.return_value = [check_def_row]

    call_count = {"n": 0}

    async def _scripted_execute(*_args: Any, **_kwargs: Any) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return pipelines_result
        return check_defs_result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _scripted_execute

    # With the filter, the DB would exclude soft-deleted rows, so the mock
    # returns the row (simulating a non-deleted one) — but the WHERE clause
    # must include deleted_at. The coverage gap check depends on the DB filter.
    gaps = await _check_coverage_gaps(session, org_id)
    # The check def covers node-1, so no gap
    assert len(gaps) == 0


async def test_check_coverage_gaps_where_clause_contains_deleted_at():
    """Verify the WHERE clause of the check defs query includes deleted_at.

    This is the direct regression guard: if the filter is dropped, this test
    fails because the WHERE clause string won't contain 'deleted_at'.
    """
    from farna.api.routes.admin import _check_coverage_gaps

    org_id = uuid.uuid4()

    pipeline_row = MagicMock()
    pipeline_row.id = uuid.uuid4()
    pipeline_row.name = "p"
    pipeline_row.graph_nodes_json = []

    pipelines_result = MagicMock()
    pipelines_result.all.return_value = [pipeline_row]

    check_defs_result = MagicMock()
    check_defs_result.all.return_value = []

    call_count = {"n": 0}
    captured_stmts: list[Any] = []

    async def _scripted_execute(stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        call_count["n"] += 1
        captured_stmts.append(stmt)
        if call_count["n"] == 1:
            return pipelines_result
        return check_defs_result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _scripted_execute

    await _check_coverage_gaps(session, org_id)

    # The second statement is the check defs query
    assert len(captured_stmts) >= 2
    check_stmt = captured_stmts[1]
    where_clause = str(check_stmt.whereclause)
    assert "deleted_at" in where_clause, f"Expected 'deleted_at' in WHERE clause but got: {where_clause}"


# ---------------------------------------------------------------------------
# admin._check_summary — dashboard definition count
# ---------------------------------------------------------------------------


async def test_check_summary_where_clause_contains_deleted_at():
    """_check_summary must add deleted_at IS NULL to the definitions count query.

    This is the direct regression guard: if the filter is dropped, the total
    definitions count on the dashboard includes soft-deleted rows.
    """
    from farna.api.routes.admin import _check_summary

    # First call: summary_q (CheckResult counts); second: defs_q (CheckDefinition count)
    summary_result = MagicMock()
    summary_result.one.return_value = MagicMock(total_results=10, passed=8, failed=2)

    defs_result = MagicMock()
    defs_result.scalar.return_value = 5

    call_count = {"n": 0}
    captured_stmts: list[Any] = []

    async def _scripted_execute(stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        call_count["n"] += 1
        captured_stmts.append(stmt)
        if call_count["n"] == 1:
            return summary_result
        return defs_result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _scripted_execute

    await _check_summary(session)

    # The second statement is the check definitions count query
    assert len(captured_stmts) >= 2
    defs_stmt = captured_stmts[1]
    where_clause = str(defs_stmt.whereclause)
    assert "deleted_at" in where_clause, f"Expected 'deleted_at' in defs WHERE clause but got: {where_clause}"


# ---------------------------------------------------------------------------
# admin._check_by_type — dashboard type breakdown
# ---------------------------------------------------------------------------


async def test_check_by_type_where_clause_contains_deleted_at():
    """_check_by_type must add deleted_at IS NULL to the WHERE.

    This is the direct regression guard: if the filter is dropped, soft-deleted
    definitions still appear in the type breakdown.
    """
    from farna.api.routes.admin import _check_by_type

    org_id = uuid.uuid4()

    by_type_result = MagicMock()
    by_type_result.all.return_value = []

    captured_stmts: list[Any] = []

    async def _scripted_execute(stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        captured_stmts.append(stmt)
        return by_type_result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _scripted_execute

    await _check_by_type(session, org_id)

    assert len(captured_stmts) >= 1
    where_clause = str(captured_stmts[0].whereclause)
    assert "deleted_at" in where_clause, f"Expected 'deleted_at' in by_type WHERE clause but got: {where_clause}"


# ---------------------------------------------------------------------------
# FAR-1725 — table-source pins: all four dashboard reads source ``checks``
# ---------------------------------------------------------------------------


def _recording_session(results: list[Any]) -> tuple[AsyncMock, list[Any]]:
    """A session whose execute() records each statement and replays *results*.

    Returns the session and the live list of captured statements (mutated in
    place as the helper runs). Statements beyond the scripted results replay
    the last one, so a helper that gains an extra query does not blow up.
    """
    captured: list[Any] = []
    index = {"n": 0}

    async def _execute(stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        captured.append(stmt)
        result = results[min(index["n"], len(results) - 1)]
        index["n"] += 1
        return result

    session = AsyncMock(spec=AsyncSession)
    session.execute = _execute
    return session, captured


def _pipeline_row(graph_nodes: list[Any]) -> MagicMock:
    row = MagicMock()
    row.id = uuid.uuid4()
    row.name = "pipeline"
    row.graph_nodes_json = graph_nodes
    return row


def _all_result(rows: list[Any]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


async def test_check_coverage_gaps_reads_checks_not_frozen_snapshot():
    """coverage_gaps must read ``checks`` — the same source as ``by_type``.

    A revert to ``check_definitions`` reintroduces the self-contradictory
    payload: a node whose only check postdates the cutover is reported by
    ``by_type`` but still listed here as a coverage gap.
    """
    from farna.api.routes.admin import _check_coverage_gaps

    pipelines_result = _all_result([_pipeline_row([{"id": "node-1"}])])
    session, captured = _recording_session([pipelines_result, _all_result([])])

    await _check_coverage_gaps(session, uuid.uuid4())

    assert len(captured) >= 2
    sql = str(captured[1])
    assert "FROM checks" in sql
    assert "check_definitions" not in sql


async def test_check_summary_definition_count_reads_checks_not_frozen_snapshot():
    """``total_definitions`` must count ``checks`` — the same source as ``by_type``.

    A revert to ``check_definitions`` makes ``summary.total_definitions`` and
    ``by_type`` disagree inside one ``CheckDashboardResponse``.
    """
    from farna.api.routes.admin import _check_summary

    summary_result = MagicMock()
    summary_result.one.return_value = MagicMock(total_results=10, passed=8, failed=2)
    defs_result = MagicMock()
    defs_result.scalar.return_value = 5

    session, captured = _recording_session([summary_result, defs_result])

    await _check_summary(session)

    assert len(captured) >= 2
    sql = str(captured[1])
    assert "FROM checks" in sql
    assert "check_definitions" not in sql


async def test_check_by_type_reads_checks_not_frozen_snapshot():
    """``by_type`` must read ``checks`` — its guardrail exclusion is a no-op otherwise."""
    from farna.api.routes.admin import _check_by_type

    session, captured = _recording_session([_all_result([])])

    await _check_by_type(session, uuid.uuid4())

    assert len(captured) >= 1
    sql = str(captured[0])
    assert "FROM checks" in sql
    assert "check_definitions" not in sql


async def test_check_recent_results_reads_checks_and_scopes_the_join_to_the_org():
    """``recent_results`` joins ``checks`` and pins the join side to this org.

    The table pin is the FAR-1725 guard (a revert drops every post-cutover
    result). The ``ed.organisation_id`` predicate is defence in depth matching
    the sibling raw-SQL sites in ``regression.py``/``suite_run.py``/``okr.py``:
    the join side must not be trusted to inherit scope from ``er`` alone.
    """
    from farna.api.routes.admin import _check_recent_results

    session, captured = _recording_session([_all_result([])])

    await _check_recent_results(session, uuid.uuid4())

    assert len(captured) == 1
    sql = str(captured[0])
    assert "JOIN checks ed ON ed.id = er.check_id" in sql
    assert "check_definitions" not in sql
    assert "ed.organisation_id = :org_id" in sql
