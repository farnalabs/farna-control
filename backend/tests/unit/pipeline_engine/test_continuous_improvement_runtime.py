"""FAR-2939 — the engine wrappers record findings, dedupe and coverage.

Drives ``wrap_continuous_improvement_node`` with the real runtime and an SQLite
session factory (no Docker, no model call):

* the output wrapper records the finding, forces the entry's artefact kind and
  merges the deterministic envelope into the node output;
* a second identical run is suppressed, so the finding is not re-opened;
* the coverage wrapper writes a coverage row for a run that found nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.core.continuous_improvement import runtime, store
from farna.core.continuous_improvement.runtime import (
    ROLE_BUG_HUNTER_OUTPUT,
    ROLE_COVERAGE,
    ROLE_IMPROVE_CODEBASE_OUTPUT,
)
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.continuous_improvement_nodes import _merge_output, _parse_uuid, _persist, wrap_continuous_improvement_node
from farna.core.pipeline_engine.graph_cache import _make_node_fn, _maybe_wrap_continuous_improvement
from farna.core.pipeline_engine.node_runner import set_conformance_ctx
from farna.db.models.base import Base
from farna.db.models.continuous_improvement import (
    ContinuousImprovementCoverage,
    ContinuousImprovementFinding,
)

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ci_runtime.db'}")
    async with created.begin() as conn:
        await conn.run_sync(
            lambda connection: Base.metadata.create_all(
                connection,
                tables=[ContinuousImprovementFinding.__table__, ContinuousImprovementCoverage.__table__],
            )
        )
    try:
        yield created
    finally:
        await created.dispose()


def _bug_output() -> dict[str, object]:
    return {
        "findings": [
            {
                "path": "src/parse.py",
                "title": "IndexError on empty input",
                "signature": "parse-empty",
            }
        ],
        "title": "IndexError on empty input",
        "body": "Reproduced with parse(''); candidate fix on bugfix/empty-input.",
        "reproduction": "parse('') -> IndexError",
        "failing_test": "tests/unit/test_parse.py::test_empty_input",
        "candidate_branch": "bugfix/empty-input",
        "candidate_fix": "guard the empty list before indexing",
        # A model must not be able to turn the bug hunter into a pull request.
        "output_kind": "pull_request",
        "artefact_kind": "pull_request",
    }


async def _run(engine: AsyncEngine, role: str, state: dict, output: dict) -> dict:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_conformance_ctx(maker, _ORG_ID, None, _PIPELINE_ID, [], False, run_id=_RUN_ID)

    async def _base(_state: dict) -> dict:
        return {"output": dict(output), "artifacts": [{"node_id": "n", "status": "completed", "output": dict(output)}]}

    wrapped = wrap_continuous_improvement_node(_base, {"id": "n"}, role=role, session_factory=maker)
    return await wrapped(state)


@pytest.mark.asyncio
async def test_bug_hunter_output_is_recorded_as_an_issue_and_deduped(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)

    first = await _run(engine, ROLE_BUG_HUNTER_OUTPUT, {}, _bug_output())
    assert first["output"]["output_kind"] == "issue"
    assert first["output"]["emitted"] == 1

    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1
    assert rows[0].artefact_kind == "issue"
    assert rows[0].artefact_ref == "bugfix/empty-input"

    # A second run of the same finding is suppressed and records no new row.
    second = await _run(engine, ROLE_BUG_HUNTER_OUTPUT, {}, _bug_output())
    assert second["output"]["emitted"] == 0
    assert second["output"]["suppressed"] == 1
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_improve_codebase_output_is_a_pull_request(engine: AsyncEngine) -> None:
    output = {
        "findings": [{"path": "src/app.py", "title": "Duplicate handler"}],
        "title": "Remove duplicate handler",
        "body": "Keep the tested handler.",
        "candidate_branch": "chore/duplicate-handler",
    }
    result = await _run(engine, ROLE_IMPROVE_CODEBASE_OUTPUT, {}, output)
    assert result["output"]["output_kind"] == "pull_request"


@pytest.mark.asyncio
async def test_coverage_wrapper_writes_a_row_when_nothing_was_found(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    state = {"output": {"output_kind": "pull_request", "findings_found": 0, "emitted": 0, "suppressed": 0}}
    own = {"checked": ["dead code", "duplication"], "summary": "Checked two scopes and found nothing."}

    result = await _run(engine, ROLE_COVERAGE, state, own)

    assert result["output"]["coverage"]["outcome"] == "nothing_found"
    assert result["output"]["coverage"]["checked"] == ["dead code", "duplication"]
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementCoverage))).scalars().all()
    assert len(rows) == 1
    assert rows[0].outcome == "nothing_found"
    assert rows[0].run_id == _RUN_ID


@pytest.mark.asyncio
async def test_persistence_failure_does_not_fail_the_node(engine: AsyncEngine) -> None:
    """A broken session factory must not turn a completed model node into a failure."""
    calls = {"count": 0}

    def _broken_factory():
        calls["count"] += 1
        raise RuntimeError("boom")

    set_conformance_ctx(_broken_factory, _ORG_ID, None, _PIPELINE_ID, [], False, run_id=_RUN_ID)

    async def _base(_state: dict) -> dict:
        return {"output": dict(_bug_output())}

    wrapped = wrap_continuous_improvement_node(_base, {"id": "n"}, role=ROLE_BUG_HUNTER_OUTPUT, session_factory=_broken_factory)
    result = await wrapped({})

    assert result["output"]["title"] == "IndexError on empty input"
    assert calls["count"] == 1


def test_graph_cache_wraps_only_the_continuous_improvement_roles() -> None:
    async def _base(_state: dict) -> dict:
        return {"output": {}}

    assert _maybe_wrap_continuous_improvement(_base, {"id": "n"}, role=None, session_factory=None) is _base
    assert _maybe_wrap_continuous_improvement(_base, {"id": "n"}, role="some-other-role", session_factory=None) is _base
    wrapped = _maybe_wrap_continuous_improvement(_base, {"id": "n"}, role=ROLE_COVERAGE, session_factory=None)
    assert wrapped is not _base


@pytest.mark.asyncio
async def test_a_wrapped_node_without_a_session_still_returns_its_output() -> None:
    async def _base(_state: dict) -> dict:
        return {"output": {"summary": "done"}}

    wrapped = _maybe_wrap_continuous_improvement(_base, {"id": "n"}, role=ROLE_COVERAGE, session_factory=None)
    assert await wrapped({}) == {"output": {"summary": "done"}}


def test_runtime_helpers_cover_their_guards() -> None:
    with pytest.raises(ValueError, match="not a continuous-improvement output role"):
        runtime.entry_for_role("nope")
    assert runtime._entry_from_output({"output_kind": "issue"}) == "bug-hunter"
    assert runtime.candidate_from_dict({"path": "", "title": ""}) is None
    assert not runtime._string_list("not-a-list")


@pytest.mark.asyncio
async def test_store_returns_nothing_for_an_empty_fingerprint_set(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        recorded = await store.load_recorded(session, pipeline_id=_PIPELINE_ID, fingerprints=set(), since=datetime(2026, 1, 1, tzinfo=UTC))
    assert not recorded


def test_parse_uuid_returns_none_for_an_invalid_value() -> None:
    assert _parse_uuid(object()) is None


@pytest.mark.asyncio
async def test_persist_guards_skip_when_the_context_is_incomplete() -> None:
    state: dict = {}
    result: dict = {"output": "not-a-dict"}
    await _persist(ROLE_COVERAGE, state, result, object())

    node_runner._conformance_ctx_cv.set((None,))
    await _persist(ROLE_COVERAGE, state, result, object())

    node_runner.set_conformance_ctx(object(), "not-a-uuid", None, "also-bad", [], False, run_id=_RUN_ID)
    await _persist(ROLE_COVERAGE, state, result, object())

    node_runner.set_conformance_ctx(object(), _ORG_ID, None, _PIPELINE_ID, [], False)
    await _persist(ROLE_COVERAGE, state, result, object())

    # Every guard returned before the merge step, so the raw output is untouched.
    assert result["output"] == "not-a-dict"


def test_get_run_id_is_none_when_the_context_has_no_run_id() -> None:
    node_runner._conformance_ctx_cv.set(None)
    assert node_runner.get_run_id_from_conformance_ctx() is None


def test_a_hitl_agent_node_with_a_continuous_improvement_role_is_built() -> None:
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "hitl",
        "agent_id": str(uuid.uuid4()),
        "role": ROLE_COVERAGE,
        "hitl_config": {},
    }
    fn = _make_node_fn(node, timeout=5, session_factory=None, single_sandbox_node=False)
    assert callable(fn)


@pytest.mark.asyncio
async def test_a_non_dict_output_is_replaced_by_the_deterministic_envelope(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_conformance_ctx(maker, _ORG_ID, None, _PIPELINE_ID, [], False, run_id=_RUN_ID)

    async def _base(_state: dict) -> dict:
        return {"output": "a plain string the model returned"}

    wrapped = wrap_continuous_improvement_node(_base, {"id": "n"}, role=ROLE_COVERAGE, session_factory=maker)
    result = await wrapped({})
    assert isinstance(result["output"], dict)
    assert result["output"]["coverage"]["outcome"] == "nothing_found"


def test_merge_output_skips_artifacts_without_a_dict_output() -> None:
    result = {"output": {}, "artifacts": [{"output": "not-a-dict"}, "not-a-dict", {"output": {"kept": True}}]}
    _merge_output(result, {"output_kind": "issue"})
    assert result["output"]["output_kind"] == "issue"
    assert result["artifacts"][2]["output"]["output_kind"] == "issue"


@pytest.mark.asyncio
async def test_coverage_reads_a_present_envelope_and_reports_found(engine: AsyncEngine) -> None:
    state = {"output": {"output_kind": "pull_request", "findings_found": 1, "emitted": 1, "suppressed": 0}}
    own = {"checked": ["dead code"], "summary": "Found one."}
    result = await _run(engine, ROLE_COVERAGE, state, own)
    assert result["output"]["coverage"]["outcome"] == "found"


@pytest.mark.asyncio
async def test_bug_hunter_reads_evidence_declared_on_the_finding_item(engine: AsyncEngine) -> None:
    """The scout schema puts the evidence on the finding item, not the top level.

    A schema-valid output that carries no top-level reproduction/failing_test/
    candidate_branch/candidate_fix must still record the finding instead of
    raising inside the failure-isolated wrapper and losing the record.
    """
    maker = async_sessionmaker(engine, expire_on_commit=False)
    output = {
        "findings": [
            {
                "path": "src/parse.py",
                "title": "IndexError on empty input",
                "signature": "parse-empty",
                "reproduction": "parse('') -> IndexError",
                "failing_test": "tests/unit/test_parse.py::test_empty_input",
                "candidate_branch": "bugfix/empty-input",
                "candidate_fix": "guard the empty list before indexing",
            }
        ],
        "title": "IndexError on empty input",
        "body": "Reproduced with parse('').",
        "checked": ["error handling paths"],
    }

    result = await _run(engine, ROLE_BUG_HUNTER_OUTPUT, {}, output)

    assert result["output"]["emitted"] == 1
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1
    assert rows[0].artefact_kind == "issue"
    assert rows[0].artefact_ref == "bugfix/empty-input"


@pytest.mark.asyncio
async def test_multiple_distinct_findings_record_only_one_artefact(engine: AsyncEngine) -> None:
    """The entry promises one finding per run; the cap is structural, not prompt-only."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    output = {
        "findings": [
            {"path": "", "title": ""},
            {"path": "src/a.py", "title": "First finding"},
            {"path": "src/b.py", "title": "Second finding"},
        ],
        "title": "First finding",
        "body": "Body.",
        "candidate_branch": "chore/first",
    }

    result = await _run(engine, ROLE_IMPROVE_CODEBASE_OUTPUT, {}, output)

    assert result["output"]["findings_found"] == 1
    assert result["output"]["emitted"] == 1
    assert result["output"]["suppressed"] == 0
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_identical_findings_in_one_output_are_recorded_once(engine: AsyncEngine) -> None:
    """Two identical findings cannot both bypass the pre-run dedupe snapshot."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    finding = {"path": "src/a.py", "title": "Same finding"}
    output = {"findings": [dict(finding), dict(finding)], "title": "Same finding", "body": "Body."}

    result = await _run(engine, ROLE_IMPROVE_CODEBASE_OUTPUT, {}, output)

    assert result["output"]["findings_found"] == 1
    assert result["output"]["emitted"] == 1
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_coverage_without_an_envelope_counts_raw_findings_as_emitted(engine: AsyncEngine) -> None:
    """A raw upstream output carrying findings but no envelope still writes a row."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    state = {"output": {"findings": [{"path": "src/app.py", "title": "Duplicate handler"}]}}
    own = {"checked": ["dead code"], "summary": "Found one."}

    result = await _run(engine, ROLE_COVERAGE, state, own)

    coverage = result["output"]["coverage"]
    assert coverage["findings_found"] == 1
    assert coverage["emitted"] == 1
    assert coverage["suppressed"] == 0
    assert coverage["outcome"] == "found"
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementCoverage))).scalars().all()
    assert len(rows) == 1
    assert rows[0].findings_found == 1
