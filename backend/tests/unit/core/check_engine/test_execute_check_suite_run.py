"""Scheduled/event-driven check execution (FAR-377) — runner + guards.

Covers, without Docker (in-memory SQLite async engine + CheckEngine):

* the end-to-end runner: build a CheckSuiteRun from a dataset + definitions, execute
  it (regex/human_set deterministic checks), persist per-case CheckResults with
  the FAR-382 ``check_definition_version`` stamp, reconcile counts, and reach the
  terminal state;
* the artifact contract: empty dataset refuses loudly; a suite with no active
  definitions never silently passes;
* the separate spend pool (``check_suite_runs`` ledger, never ``runs``);
* the loop guard: check/family exclusion + no Run/TriggerEvent write;
* the failure sink: an orchestration failure transitions the run to ``failed``
  with ``error_detail`` populated and escalates to the Error Dashboard.
"""

import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.check_engine.discovery_check import DISCOVERY_CHECK_FUNCTION, normalise_discovery_output
from farna.core.check_engine.execute_suite_run import (
    CHECK_WATCH_EVENT_FAMILIES,
    CheckSuiteRunEmptyDatasetError,
    CheckSuiteRunExecutionError,
    CheckSuiteRunSpendExceededError,
    _case_result_row,
    _case_results,
    _case_results_async,
    _claim_case_cost,
    _discovery_result_json,
    _suite_run_transition,
    build_suite_run,
    build_suite_run_tuple,
    exclude_check_families,
    execute_suite_run,
    is_check_trigger,
    suite_run_daily_spend_exceeded,
    suite_run_daily_spend_used,
    suite_run_daily_spend_used_for_trigger,
)
from farna.core.check_engine.typed_judge import (
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeOutcome,
    JudgeVerdict,
)
from farna.core.system_maps_discovery import DiscoverySource, discover_draft
from farna.credential_redaction import REDACTED_VALUE
from farna.db.models import Base
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.check import Check
from farna.db.models.check_dataset import CheckCase, CheckDataset
from farna.db.models.check_result import CheckResult
from farna.db.models.check_suite import CheckSuite
from farna.db.models.check_suite_run import CheckSuiteRun, CheckSuiteRunState
from farna.db.models.model_backend import ModelBackend
from farna.db.models.run import Run
from farna.db.models.trigger_event import TriggerEvent


def _tables() -> list[Any]:
    return [
        CheckSuite.__table__,
        CheckDataset.__table__,
        CheckCase.__table__,
        Check.__table__,
        CheckSuiteRun.__table__,
        CheckResult.__table__,
        ModelBackend.__table__,
        Run.__table__,
        TriggerEvent.__table__,
        # FAR-1561: the SAQ job appends lifecycle events, so the audit chain the
        # CheckSuiteRun lifecycle writes into must exist in these fixtures too.
        AuditEvent.__table__,
        AuditChainHead.__table__,
    ]


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _org() -> uuid.UUID:
    return uuid.uuid4()


async def seed_suite(session, org_id: uuid.UUID) -> tuple[CheckSuite, CheckDataset, list[Check], ModelBackend]:
    suite = CheckSuite(organisation_id=org_id, name="suite-a", check_definition_ids=[])
    dataset = CheckDataset(organisation_id=org_id, name="ds-a", version=1)
    backend = ModelBackend(
        organisation_id=org_id,
        name="backend-a",
        display_name="Backend A",
        provider="openai",
        model_id="gpt-4o",
        credentials_ciphertext=b"x",
        account_id=org_id,
    )
    session.add_all([suite, dataset, backend])
    await session.flush()

    # FAR-1729: definitions live in ``checks`` (the storage source since the
    # 0254 cutover) — the suite loader reads that table, not the frozen snapshot.
    regex_def = Check(
        organisation_id=org_id,
        pipeline_id=uuid.uuid4(),
        name="category-regex",
        check_type="regex",
        config_json={"pattern": "^billing$", "field": "output.category"},
        check_suite_id=suite.id,
        account_id=org_id,
    )
    session.add(regex_def)
    await session.flush()
    suite.check_definition_ids = [str(regex_def.id)]
    return suite, dataset, [regex_def], backend


async def seed_cases(session, org_id: uuid.UUID, dataset: CheckDataset, payloads: list[dict[str, Any]]) -> list[CheckCase]:
    from farna.db.models.check_dataset import compute_input_hash

    cases = []
    for payload in payloads:
        case = CheckCase(
            organisation_id=org_id,
            dataset_id=dataset.id,
            input_payload=payload,
            input_hash=compute_input_hash(payload),
        )
        cases.append(case)
    session.add_all(cases)
    await session.flush()
    return cases


# --------------------------------------------------------------------------- #
# Runner end-to-end                                                           #
# --------------------------------------------------------------------------- #
async def test_execute_suite_run_executes_discovery_adapter_not_input_echo(session) -> None:
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    sources = [
        {"kind": "pipeline", "identifier": "p1", "name": "Build"},
        {"kind": "trigger", "identifier": "t1", "name": "Push", "pipeline_id": "p1"},
    ]
    expected = normalise_discovery_output(discover_draft([DiscoverySource(**source) for source in sources]))
    for existing_definition in (await session.execute(select(Check).where(Check.check_suite_id == suite.id))).scalars():
        await session.delete(existing_definition)
    await session.flush()
    discovery_def = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="system-map-discovery",
        check_type="custom_function",
        config_json={"function": DISCOVERY_CHECK_FUNCTION},
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(discovery_def)
    await session.flush()
    await seed_cases(session, org, dataset, [{"sources": sources}])

    case = (await session.execute(select(CheckCase).where(CheckCase.dataset_id == dataset.id))).scalar_one()
    case.expected_output = expected
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)

    stats = await execute_suite_run(session, run)
    await session.flush()

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    discovery_row = next(row for row in rows if row.check_id == discovery_def.id)
    assert discovery_row.passed is True
    assert discovery_row.judge_result_json["actual"] == expected
    assert discovery_row.judge_result_json["provenance"]["evaluator_version"]
    assert discovery_row.judge_result_json["actual"] != {"sources": sources}


async def test_non_custom_definition_with_discovery_function_uses_declared_evaluator(session, monkeypatch) -> None:
    org = await _org()
    suite, dataset, definitions, backend = await seed_suite(session, org)
    definitions[0].config_json = {
        "pattern": "^billing$",
        "field": "output.category",
        "function": DISCOVERY_CHECK_FUNCTION,
    }
    await seed_cases(session, org, dataset, [{"category": "billing"}])

    def _unexpected_discovery(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("discovery adapter must not handle non-custom definitions")

    monkeypatch.setattr(
        "farna.core.check_engine.execute_suite_run.evaluate_discovery_case",
        _unexpected_discovery,
    )

    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    stats = await execute_suite_run(session, run)

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    result = (await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalar_one()
    assert result.check_id == definitions[0].id
    assert result.passed is True
    assert result.judge_result_json is None


async def test_execute_suite_run_completes_and_persists_results(session) -> None:
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}, {"category": "sales"}])

    run = await build_suite_run(
        session,
        org_id=org,
        suite_id=suite.id,
        dataset_id=dataset.id,
        model_backend_id=backend.id,
        scenario_inputs=None,
    )
    assert run.state == CheckSuiteRunState.PENDING.value

    from farna.core.check_engine.execute_suite_run import _suite_run_transition

    await _suite_run_transition(session, run, CheckSuiteRunState.RUNNING)
    await session.flush()

    stats = await execute_suite_run(session, run, check_definition_version=7)
    await session.flush()

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    assert stats["total_cases"] == 2
    assert stats["passed_cases"] == 1
    assert stats["failed_cases"] == 1
    assert stats["excluded_case_count"] == 0

    # The runner feeds the SEPARATE suite-run daily spend pool by mirroring the
    # row-locked ``claimed_cost`` ledger into ``total_cost_usd``. A deterministic
    # suite claims nothing, so it must be 0 (not NULL) — proving the column the
    # ``suite_run_daily_spend_used`` pool sums is actually written.
    assert run.total_cost_usd == Decimal(0)

    rows = list((await session.execute(__import__("sqlalchemy").select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    assert len(rows) == 2
    for row in rows:
        assert row.suite_run_id == run.id
        assert row.check_definition_version == 7
        assert row.organisation_id == org


async def test_execute_suite_run_rejects_empty_dataset(session) -> None:
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    # A dataset with zero active cases is refused LOUDLY at construction — never
    # a silent pass (artifact contract).
    with pytest.raises(CheckSuiteRunEmptyDatasetError, match="no active cases"):
        await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)


async def test_partial_run_keeps_one_row_per_definition_per_case(session) -> None:
    """Some — not all — cases excluded is ``partial``, with no dropped rows."""
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}, {"category": "other"}])
    judge_def = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="judge",
        check_type="model_judge",
        config_json={"field": "output", "model_backend_id": str(uuid.uuid4())},
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(judge_def)
    await session.flush()
    suite.check_definition_ids = [*suite.check_definition_ids, str(judge_def.id)]

    def _judge(output: dict[str, Any], check_def: Any) -> dict[str, Any]:
        content = str(check_def.config.get("_judge_content", ""))
        if "'other'" in content:
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_UNAVAILABLE, "judge unavailable for this case")
        return {"passed": True, "score": 1.0, "detail": "ok"}

    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    await _suite_run_transition(session, run, CheckSuiteRunState.RUNNING)
    stats = await execute_suite_run(session, run, model_judge_callable=_judge)

    assert stats["state"] == CheckSuiteRunState.PARTIAL.value
    assert stats["passed_cases"] == 1
    assert stats["excluded_case_count"] == 1
    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    # 2 cases x 2 definitions, including the errored judge row.
    assert len(rows) == 4
    error_rows = [row for row in rows if row.outcome == "error"]
    assert len(error_rows) == 1
    assert error_rows[0].check_id == judge_def.id
    assert error_rows[0].score is None


async def test_model_judge_without_callable_persists_error_and_fails_run(session) -> None:
    """No judge callable is an ERROR outcome, not a silent refusal or a fail.

    ADR 066 D6/D13: an check that produced no verdict is still exactly ONE row
    per definition per case (``outcome='error'``, NULL score, coded reason), the
    case is excluded, and a run in which EVERY case is excluded terminalises
    ``failed`` rather than ``partial``.
    """
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])
    judge_def = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="judge",
        check_type="model_judge",
        config_json={"field": "output", "prompt": "grade"},
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(judge_def)
    await session.flush()
    suite.check_definition_ids = [*suite.check_definition_ids, str(judge_def.id)]

    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    await _suite_run_transition(session, run, CheckSuiteRunState.RUNNING)
    stats = await execute_suite_run(session, run)

    assert run.state == CheckSuiteRunState.FAILED.value
    assert stats["state"] == CheckSuiteRunState.FAILED.value
    assert run.excluded_case_count == 1
    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    judge_rows = [row for row in rows if row.check_id == judge_def.id]
    assert len(judge_rows) == 1
    judge_row = judge_rows[0]
    assert judge_row.outcome == "error"
    assert judge_row.score is None
    assert judge_row.passed is False
    assert judge_row.error_code == "judge.unavailable"
    assert judge_row.judge_result_json is not None


async def test_execute_suite_run_runs_model_judge_when_callable_provided(session) -> None:
    """The counterpart to the refusal test: a wired callable runs the judge.

    Prove-the-fix (FAR-1712): the runner hard-refuses a judge-bearing suite when
    no callable is provided (the test above). With a callable provided — the
    state the SAQ job now wires — the runner must score the case, persist the
    judge's score on the CheckResult, and reach the terminal state.
    """
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])
    llm_def = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="judge",
        check_type="model_judge",
        config_json={"field": "output", "model_backend_id": str(uuid.uuid4())},
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(llm_def)
    await session.flush()

    calls: list[uuid.UUID] = []

    def _callable(output: dict[str, Any], check_def: Any) -> dict[str, Any]:
        calls.append(check_def.id)
        return {"passed": True, "score": 0.66, "detail": "stub judge"}

    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    stats = await execute_suite_run(session, run, model_judge_callable=_callable)
    await session.flush()

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    assert stats["passed_cases"] == 1
    assert calls == [llm_def.id]

    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    # One result per suite definition (the seeded regex def + the judge def).
    assert len(rows) == 2
    judge_rows = [r for r in rows if r.check_id == llm_def.id]
    assert len(judge_rows) == 1
    assert judge_rows[0].score == pytest.approx(0.66)
    assert judge_rows[0].passed is True


async def test_failure_sink_ingests_error_event(session, monkeypatch) -> None:
    """The monitored failure sink escalates to the Error Dashboard.

    Prove-the-fix: without ``_fail_run``'s ``ErrorIngestionService().ingest``
    call the error event is never surfaced — the run would be failed with
    ``error_detail`` set but no monitored event, so the Error Dashboard and the
    missed-run watchers would see nothing.
    """
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])

    ingest = AsyncMock()

    class _FakeIngestionService:
        def __init__(self, *a: Any, **k: Any) -> None:
            self.ingest = ingest

    monkeypatch.setattr("farna.core.error_tracking.ErrorIngestionService", _FakeIngestionService)

    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    # No definitions -> orchestration error -> failure sink.
    for d in (await session.execute(__import__("sqlalchemy").select(Check))).scalars():
        await session.delete(d)

    with pytest.raises(CheckSuiteRunExecutionError):
        await execute_suite_run(session, run)
    assert run.state == CheckSuiteRunState.FAILED.value
    ingest.assert_awaited_once()
    payload = ingest.await_args.args[2]
    assert payload["level"] == "error"
    assert payload["source"] == "suite_run"
    assert str(run.id) in payload["message"]
    assert payload["context_json"]["suite_run_id"] == str(run.id)


async def test_execute_suite_run_rejects_no_definitions(session) -> None:
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    case = CheckCase(organisation_id=org, dataset_id=dataset.id, input_payload={"a": 1}, input_hash="h" * 64)
    session.add(case)
    await session.flush()
    # Remove all definitions -> no active definitions.
    for d in (await session.execute(__import__("sqlalchemy").select(Check))).scalars():
        await session.delete(d)
    await session.flush()

    # build_suite_run refuses a suite with no active definitions (never silent).
    with pytest.raises(CheckSuiteRunExecutionError):
        await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)


# --------------------------------------------------------------------------- #
# Loop guard                                                                  #
# --------------------------------------------------------------------------- #
def test_is_check_trigger_discriminator() -> None:
    class _Trigger:
        run_kind = "suite_run"
        check_suite_id = uuid.uuid4()

    class _RunTrigger:
        run_kind = "run"
        check_suite_id = None

    assert is_check_trigger(_Trigger()) is True
    assert is_check_trigger(_RunTrigger()) is False
    # A plain object without the columns (pre-migration) is a 'run' trigger.
    g = type("G", (), {"run_kind": "run", "check_suite_id": None})()
    assert is_check_trigger(g) is False
    s = type("S", (), {"run_kind": "suite_run", "check_suite_id": None})()
    assert is_check_trigger(s) is True


def test_exclude_check_families_drops_check_events() -> None:
    # Production watch set filtered through exclude_check_families can never
    # re-fire a trigger from an check/feedback write.
    watch = {"run_failed", "run_stalled", "check_regression", "feedback", "suite_run"}
    assert exclude_check_families(watch) == {"run_failed", "run_stalled"}
    assert {"check_regression", "check_blocked", "suite_run", "check_result", "feedback"} <= CHECK_WATCH_EVENT_FAMILIES
    assert not exclude_check_families(None)


async def test_suite_run_completion_writes_only_check_results(session) -> None:
    """A CheckSuiteRun execution persists CheckResult rows and nothing else.

    The ``runs`` and ``trigger_events`` surfaces are created alongside the check
    tables here, so a loop-guard regression that wrote a ``Run`` or a
    ``TriggerEvent`` would be observable. Reaching ``completed`` with zero rows
    in BOTH proves the loop-guard: a finished check writes ONLY into the check
    surface, never into the webhook/trigger-watch source.
    """
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    from farna.core.check_engine.execute_suite_run import _suite_run_transition

    await _suite_run_transition(session, run, CheckSuiteRunState.RUNNING)
    stats = await execute_suite_run(session, run, check_definition_version=1)
    await session.flush()
    assert stats["state"] == CheckSuiteRunState.COMPLETED.value

    # Loop guard: a finished check writes NO pipeline Run and NO TriggerEvent.
    runs = list((await session.execute(__import__("sqlalchemy").select(Run))).scalars())
    assert runs == []
    events = list((await session.execute(__import__("sqlalchemy").select(TriggerEvent))).scalars())
    assert events == []
    # But the per-case CheckResults ARE persisted.
    results = list((await session.execute(__import__("sqlalchemy").select(CheckResult))).scalars())
    assert len(results) == 1
    assert results[0].suite_run_id == run.id


# --------------------------------------------------------------------------- #
# Runner from ``pending`` (the SAQ execute_suite_run path)                    #
# --------------------------------------------------------------------------- #
async def test_execute_suite_run_from_pending_self_transitions_to_running(session) -> None:
    """The runner handles a run still in ``pending`` — the SAQ job path.

    ``fire_suite_run_trigger`` (cron_helpers) builds a ``pending`` CheckSuiteRun and
    the SAQ ``execute_suite_run`` job hands it straight to this runner WITHOUT a
    prior ``pending -> running`` transition. The runner's own contract is
    "(pending -> terminal)", so it must self-transition a ``pending`` run to
    ``running`` before evaluation.

    Prove-the-fix: without this self-transition the runner calls
    ``_suite_run_transition(session, run, COMPLETED)`` while the run is still
    ``pending`` — an ILLEGAL edge (``pending`` only allows ``{running,
    cancelled}``) that raises ``IllegalStateTransitionError`` and leaves the run
    stuck ``pending`` forever, never surfaced as failed.
    """
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])
    # build_suite_run leaves the run PENDING — exactly the fire_path state.
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
    assert run.state == CheckSuiteRunState.PENDING.value
    # NO manual _suite_run_transition to RUNNING here — the runner must do it.
    stats = await execute_suite_run(session, run, check_definition_version=1)
    await session.flush()
    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    assert run.state == CheckSuiteRunState.COMPLETED.value


# --------------------------------------------------------------------------- #
# Separate spend pool                                                         #
# --------------------------------------------------------------------------- #
def test_suite_run_spend_is_independent_of_production_pool() -> None:
    # The suite-run daily limit is enforced over check_suite_runs cost; a production
    # run at its limit does NOT gate a suite-run trigger and vice versa.
    assert suite_run_daily_spend_exceeded(Decimal("10.0"), Decimal("10.0")) is True
    assert suite_run_daily_spend_exceeded(Decimal("9.99"), Decimal("10.0")) is False
    assert suite_run_daily_spend_exceeded(Decimal(5), None) is False


async def test_suite_run_daily_spend_used_ignores_production_runs(session) -> None:
    """The suite-run spend pool SUMs ``check_suite_runs`` cost — never ``runs``.

    Prove-the-fix: if ``suite_run_daily_spend_used`` queried the production
    ``runs`` table (the pool production triggers enforce over), a run costing
    $100 would be counted against the suite-run limit. Here a production Run
    costs $100 and a CheckSuiteRun costs $2; the suite-run today-pool must be $2.
    """
    org = await _org()
    prod_run = Run(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="cron",
        run_number=1,
        input_hash="h" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        total_cost_usd=Decimal("100.00"),
    )
    suite_run = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="a" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.COMPLETED.value,
        total_cost_usd=Decimal("2.00"),
    )
    session.add_all([prod_run, suite_run])
    await session.flush()

    used = await suite_run_daily_spend_used(session, org)
    assert used == Decimal("2.00")
    # A second org never sees the first's suite-run spend (org isolation).
    other = await suite_run_daily_spend_used(session, uuid.uuid4())
    assert other == Decimal(0)


async def test_suite_run_daily_spend_used_scoped_per_trigger(session) -> None:
    """The suite-run daily spend pool is PER TRIGGER, not per org.

    ``daily_spend_limit`` is a per-trigger knob. Two suite-run triggers in the
    same org at different limits must gate independently: a spend-hungry trigger
    must NOT consume a quieter trigger's pool. The owning trigger id is stamped
    onto ``check_suite_runs.extra`` at fire time, so the per-trigger pool sums only
    rows whose ``extra->>'trigger_id'`` matches (matching production's
    ``_spend_limit_skip`` over ``runs.trigger_id``).

    Prove-the-fix (FAR-377 reviewer major finding): the previous implementation
    summed the whole org's ``check_suite_runs`` cost, so the smallest limit gated
    every trigger and the configured per-trigger limits were meaningless.
    """
    org = await _org()
    trigger_a = uuid.uuid4()
    trigger_b = uuid.uuid4()
    suite_run_a = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="a" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.COMPLETED.value,
        total_cost_usd=Decimal("40.00"),
        extra={"trigger_id": str(trigger_a)},
    )
    suite_run_b = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="b" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.COMPLETED.value,
        total_cost_usd=Decimal("3.00"),
        extra={"trigger_id": str(trigger_b)},
    )
    session.add_all([suite_run_a, suite_run_b])
    await session.flush()

    used_a = await suite_run_daily_spend_used_for_trigger(session, org, trigger_a)
    used_b = await suite_run_daily_spend_used_for_trigger(session, org, trigger_b)
    assert used_a == Decimal("40.00")
    assert used_b == Decimal("3.00")
    # A trigger at limit does NOT pull from a different trigger's pool.
    assert used_a + used_b == Decimal("43.00")


# --------------------------------------------------------------------------- #
# Baseline tuple snapshot                                                     #
# --------------------------------------------------------------------------- #
def test_build_suite_run_tuple_snapshots_version() -> None:
    tup, checksum, sig = build_suite_run_tuple(
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        dataset_version=3,
        definition_snapshots=[{"id": str(uuid.uuid4()), "check_type": "regex", "config_json": {"pattern": "x"}}],
        model_backend_id=uuid.uuid4(),
        scenario_inputs=None,
    )
    assert tup["dataset_version"] == 3
    assert sig is None
    assert len(checksum) == 64


# --------------------------------------------------------------------------- #
# Trigger dispatch (prove-the-fix)                                            #
# --------------------------------------------------------------------------- #
def _suite_run_trigger() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        run_kind="suite_run",
        check_suite_id=uuid.uuid4(),
        active=True,
        max_concurrent_runs=1,
        daily_spend_limit=None,
        config_json={
            "dataset_id": uuid.uuid4(),
            "model_backend_id": uuid.uuid4(),
            "scenario_inputs": {"lang": "en"},
            "entity_thresholds": {"absolute_drop": 0.15},
            "suite_ceiling": "5.00",
            "check_definition_version": 1,
        },
    )


def test_suite_run_execution_jobs_are_registered_on_runs_worker() -> None:
    """The dispatch wiring exists: the runs worker registers both suite jobs.

    Prove-the-fix: without the FAR-377 wiring, a ``suite_run`` trigger would
    enqueue ``execute_run`` (a pipeline Run). The runs worker must register the
    CheckSuiteRun execution + per-item fire jobs so a dispatched CheckSuiteRun actually
    runs.
    """
    from farna.core.saq_worker import _runs_functions

    names = {n for n, _ in _runs_functions()}
    assert "farna.core.saq_worker.execute_suite_run" in names
    assert "farna.core.saq_worker.fire_suite_run_trigger" in names


# --------------------------------------------------------------------------- #
# Transaction-boundary failure persistence (FAR-377 Critical)                 #
# --------------------------------------------------------------------------- #
async def test_saq_job_persists_orchestration_failure_across_rollback(monkeypatch) -> None:
    """Prove-the-fix (Critical): an orchestration failure in the SAQ job must
    leave the CheckSuiteRun ``failed`` -- NEVER stranded ``pending``.

    The runner (`execute_suite_run`) transitions the run to ``failed`` + writes
    ``error_detail`` + ingests the Error-Ingestion event, but it runs INSIDE the
    job's ``async with factory() as session, session.begin():`` block. When the
    runner re-raises, that context manager ROLLS BACK the transaction, silently
    discarding the ``failed`` transition + ``error_detail`` + event — the run
    reverts to ``pending`` and is stranded forever (never terminal, never
    surfaced). The job must re-persist the failure in its OWN committed
    transaction (``_persist_suite_run_execution_failure``) so it survives.

    Without the fix the final re-read (re-loading fresh) is ``pending``; with it,
    the run is ``failed`` with ``error_detail`` populated.
    """
    from datetime import UTC, datetime

    import farna.core.saq_worker as sw

    org = await _org()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, _, backend = await seed_suite(s, org)
        # Seed the run DIRECTLY (not via build_suite_run — it refuses a suite
        # with no active definitions): the job loads it and the runner must fail
        # on the empty definition set.
        run = CheckSuiteRun(
            organisation_id=org,
            suite_id=suite.id,
            dataset_id=dataset.id,
            dataset_version=1,
            definition_checksum="a" * 64,
            model_backend_id=backend.id,
            baseline_tuple={},
            scenario_signature=None,
            state=CheckSuiteRunState.PENDING.value,
            version=0,
            total_cases=0,
            passed_cases=0,
            failed_cases=0,
            excluded_case_count=0,
            claimed_cost=Decimal(0),
            created_at=datetime.now(UTC),
        )
        s.add(run)
        await s.flush()
        # Remove every definition so the runner raises "no active definitions".
        for d in (await s.execute(__import__("sqlalchemy").select(Check))).scalars():
            await s.delete(d)
        await s.flush()
        rid, oid = str(run.id), str(org)

    class _FakeIngestionService:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def ingest(self, *a: Any, **k: Any) -> None:
            return None

    monkeypatch.setattr("farna.core.error_tracking.ErrorIngestionService", _FakeIngestionService)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    with pytest.raises(CheckSuiteRunExecutionError, match="no active check definitions"):
        await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    async with factory() as s:
        fresh = await s.get(CheckSuiteRun, uuid.UUID(rid))
        assert fresh is not None
        assert fresh.state == CheckSuiteRunState.FAILED.value
        assert "no active check definitions" in (fresh.error_detail or "")

    # FAR-1561: the re-persisted ``failed`` state is recorded post-commit too —
    # start (the pending -> running promotion landed) + terminal, both with the
    # honest SYSTEM actor.
    from sqlalchemy import select

    async with factory() as s:
        events = list((await s.execute(select(AuditEvent))).scalars())
    by_type = {event.event_type: event.payload_json for event in events}
    assert set(by_type) == {"suite_run_started", "suite_run_completed"}
    assert by_type["suite_run_completed"]["state"] == CheckSuiteRunState.FAILED.value
    assert by_type["suite_run_started"]["actor_source"] == "execute_suite_run"
    assert all(event.account_id is None for event in events)

    await engine.dispose()


async def test_saq_job_persists_raw_db_error_as_failed(monkeypatch) -> None:
    """Prove-the-fix: a RAW ``SQLAlchemyError`` (not ``CheckSuiteRunExecutionError``)
    thrown inside the runner also terminalises the CheckSuiteRun to ``failed``.

    Previously a raw DB error (IntegrityError/ProgrammingError/...) escaped the
    runner UNCAUGHT — the run was never terminalised and the error surfaced only
    via the after_process sink. The runner now maps it to a status code
    (ProgrammingError -> 501), routes it through ``_fail_run``, and re-raises a
    typed error; the SAQ job persists the failure in its OWN committed
    transaction. The     final re-read must be ``failed`` with the mapped code in
    ``error_detail``.
    """
    from datetime import UTC, datetime

    from sqlalchemy.exc import ProgrammingError

    import farna.core.saq_worker as sw

    org = await _org()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, _, backend = await seed_suite(s, org)
        run = CheckSuiteRun(
            organisation_id=org,
            suite_id=suite.id,
            dataset_id=dataset.id,
            dataset_version=1,
            definition_checksum="a" * 64,
            model_backend_id=backend.id,
            baseline_tuple={},
            scenario_signature=None,
            state=CheckSuiteRunState.PENDING.value,
            version=0,
            total_cases=0,
            passed_cases=0,
            failed_cases=0,
            excluded_case_count=0,
            claimed_cost=Decimal(0),
            created_at=datetime.now(UTC),
        )
        s.add(run)
        await s.flush()
        rid, oid = str(run.id), str(org)

    async def _raise_programming_error(*a: Any, **k: Any) -> None:
        raise ProgrammingError("SELECT ...", {}, Exception("boom"))

    monkeypatch.setattr("farna.core.check_engine.execute_suite_run.load_suite_definitions", _raise_programming_error)

    class _FakeIngestionService:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def ingest(self, *a: Any, **k: Any) -> None:
            return None

    monkeypatch.setattr("farna.core.error_tracking.ErrorIngestionService", _FakeIngestionService)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    with pytest.raises(CheckSuiteRunExecutionError, match="501"):
        await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    async with factory() as s:
        fresh = await s.get(CheckSuiteRun, uuid.UUID(rid))
        assert fresh is not None
        assert fresh.state == CheckSuiteRunState.FAILED.value
        assert "501" in (fresh.error_detail or "")

    await engine.dispose()


async def test_saq_job_records_lifecycle_audit_events(monkeypatch) -> None:
    """FAR-1561: a successful execution writes real ``suite_run_started`` +
    ``suite_run_completed`` events onto the org's audit chain.

    Composed-system proof: the SAQ wrapper's post-commit append, the shared
    background helper's re-select guard and ``append_audit_event``'s chained
    write all have to work together for these rows to exist — the wiring unit
    tests patch each layer in isolation.
    """
    from sqlalchemy import select

    import farna.core.saq_worker as sw

    org = await _org()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, _, backend = await seed_suite(s, org)
        await seed_cases(s, org, dataset, [{"category": "billing"}])
        run = await build_suite_run(
            s,
            org_id=org,
            suite_id=suite.id,
            dataset_id=dataset.id,
            model_backend_id=backend.id,
        )
        rid, oid = str(run.id), str(org)

    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    stats = await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value

    async with factory() as s:
        events = list((await s.execute(select(AuditEvent).where(AuditEvent.organisation_id == org))).scalars())
    by_type = {event.event_type: event.payload_json for event in events}
    assert set(by_type) == {"suite_run_started", "suite_run_completed"}

    started = by_type["suite_run_started"]
    assert started["actor"] == "system"
    assert started["actor_source"] == "execute_suite_run"
    assert started["summary"] == "CheckSuiteRun started by execute_suite_run"
    assert started["suite_run_id"] == rid

    completed = by_type["suite_run_completed"]
    assert completed["actor"] == "system"
    assert completed["state"] == CheckSuiteRunState.COMPLETED.value
    assert completed["suite_run_id"] == rid
    assert completed["passed_cases"] == 1

    # No fabricated actor: SYSTEM events carry actor_user_id=NULL.
    assert all(event.account_id is None for event in events)

    await engine.dispose()


# --------------------------------------------------------------------------- #
# FAR-1729: source-table pin — the suite loader reads ``checks``               #
# --------------------------------------------------------------------------- #
class TestFar1729SuiteLoaderSourcePin:
    """``load_suite_definitions`` must query ``checks``, never the frozen table.

    ``check_definitions`` was frozen by the 0254 cutover (no production write
    path post-cutover); reading it would execute the pre-cutover definition
    set forever. The pin fails if the source is reverted.
    """

    def test_loader_compiles_against_checks_table(self) -> None:
        import asyncio

        from farna.core.check_engine.execute_suite_run import load_suite_definitions

        captured: list[str] = []

        class _CaptureResult:
            def scalars(self):
                return self

            def __iter__(self):
                return iter([])

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=lambda stmt, *a, **k: captured.append(str(stmt)) or _CaptureResult())

        rows = asyncio.run(load_suite_definitions(session, uuid.uuid4(), uuid.uuid4()))
        assert rows == []
        assert captured, "the loader must issue a definition lookup"
        compiled = captured[0]
        assert "checks" in compiled, f"loader must read the checks table, got: {compiled}"
        assert "check_definitions" not in compiled, f"loader must not read the frozen table, got: {compiled}"


def test_an_unexpected_engine_failure_still_produces_an_error_row() -> None:
    """Every definition produces exactly one row; a crash is an error row."""
    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={"output": "x"})
    definition = SimpleNamespace(id=uuid.uuid4(), node_id="")

    class _RaisingEngine:
        def evaluate_result(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("engine boom")

    results, errored = _case_results(
        run,
        case,
        [definition],
        _RaisingEngine(),
        None,
        None,
        check_definition_version=1,
    )

    assert len(results) == 1
    assert errored == 1
    assert results[0].outcome == "error"
    assert results[0].error_code == "judge.unavailable"
    assert results[0].score is None


async def test_judging_budget_exhaustion_terminalises_honestly(session) -> None:
    """A spent run budget records error rows and fails the run — never a hang."""
    org = await _org()
    suite, dataset, _, backend = await seed_suite(session, org)
    await seed_cases(session, org, dataset, [{"category": "billing"}])
    run = await build_suite_run(
        session,
        org_id=org,
        suite_id=suite.id,
        dataset_id=dataset.id,
        model_backend_id=backend.id,
    )
    await _suite_run_transition(session, run, CheckSuiteRunState.RUNNING)

    stats = await execute_suite_run(session, run, judging_budget_seconds=1e-9)

    assert stats["state"] == CheckSuiteRunState.FAILED.value
    assert stats["excluded_case_count"] == 1
    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    assert len(rows) == 1
    assert rows[0].outcome == "error"
    assert rows[0].error_code == "judge.timeout"


# --------------------------------------------------------------------------- #
# Discovery adapter outcome branches                                          #
# --------------------------------------------------------------------------- #
def _discovery_definition() -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        name="system-map-discovery",
        check_type=CheckType.CUSTOM_FUNCTION,
        config={"function": DISCOVERY_CHECK_FUNCTION},
    )


def _discovery_case(input_payload: Any, expected_output: Any) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), input_payload=input_payload, expected_output=expected_output)


def _expectation_for(sources: list[dict[str, Any]]) -> dict[str, Any]:
    return normalise_discovery_output(discover_draft([DiscoverySource(**source) for source in sources]))


def test_discovery_case_error_produces_error_outcome() -> None:
    definition = _discovery_definition()
    case = _discovery_case({"sources": []}, None)

    results, errored = _case_results(
        SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
        case,
        [definition],
        SimpleNamespace(),
        None,
        None,
        check_definition_version=1,
    )

    assert errored == 1
    row = results[0]
    assert row.outcome == "error"
    assert row.passed is False
    assert row.score is None
    assert row.error_code == JudgeErrorCode.JUDGE_CONFIGURATION.value
    assert row.judge_result_json["error"] is True


def test_discovery_case_mismatch_produces_fail_outcome() -> None:
    sources = [{"kind": "pipeline", "identifier": "p1", "name": "Build"}]
    expected = _expectation_for(sources)
    expected["nodes"][0]["display_name"] = "Wrong"
    definition = _discovery_definition()
    case = _discovery_case({"sources": sources}, expected)

    results, errored = _case_results(
        SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
        case,
        [definition],
        SimpleNamespace(),
        None,
        None,
        check_definition_version=1,
    )

    assert errored == 0
    row = results[0]
    assert row.outcome == "fail"
    assert row.passed is False
    assert row.score == 0.0
    assert row.error_code is None
    assert row.judge_result_json["passed"] is False


def test_discovery_result_json_ignores_non_string_detail() -> None:
    assert _discovery_result_json(SimpleNamespace(detail=None)) is None
    assert _discovery_result_json(SimpleNamespace(detail={"provenance": {}})) is None


async def test_async_case_results_runs_discovery_adapter() -> None:
    sources = [{"kind": "pipeline", "identifier": "p1", "name": "Build"}]
    definition = _discovery_definition()
    case = _discovery_case({"sources": sources}, _expectation_for(sources))

    results, errored = await _case_results_async(
        SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
        case,
        [definition],
        SimpleNamespace(),
        None,
        None,
        check_definition_version=1,
    )

    assert errored == 0
    assert results[0].outcome == "pass"
    assert results[0].judge_result_json["passed"] is True


def test_case_result_row_scrubs_detail_and_judge_result_json() -> None:
    """OBS-02: check result detail and judge_result_json are scrubbed before
    persistence, and truncation happens AFTER masking so a straddling token
    cannot survive as a prefix."""
    from types import SimpleNamespace

    seeded = "ghp_" + ("a" * 40)
    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
    definition = SimpleNamespace(id=uuid.uuid4())
    verdict = SimpleNamespace(
        to_json=lambda: {"detail": f"judge saw {seeded}", "api_key": "opaque-judge-secret"},
        confidence_kind=SimpleNamespace(value="unavailable"),
        error_code=None,
    )
    result = SimpleNamespace(
        outcome=JudgeOutcome.PASS,
        passed=True,
        score=1.0,
        detail=("x" * 1995) + seeded,
        judge_verdict=verdict,
    )
    row = _case_result_row(run, definition, result, check_definition_version=1)
    assert row.detail is not None
    assert seeded not in row.detail
    assert row.judge_result_json is not None
    assert seeded not in str(row.judge_result_json)
    assert "opaque-judge-secret" not in str(row.judge_result_json)
    assert row.judge_result_json["api_key"] == REDACTED_VALUE


def test_case_result_row_persists_question_set_cost_and_escalation_columns() -> None:
    from farna.core.check_engine.typed_judge import CostBasis, JudgeConfidenceKind, JudgeVerdict

    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
    definition = SimpleNamespace(id=uuid.uuid4())
    verdict = JudgeVerdict(
        outcome=JudgeOutcome.PASS,
        score=0.9,
        confidence=0.95,
        confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
        escalated=True,
        question_set_hash="a" * 64,
        cost_basis=CostBasis.PROVIDER_REPORTED,
        estimated_cost_usd=0.002,
    )
    result = SimpleNamespace(
        outcome=JudgeOutcome.PASS,
        passed=True,
        score=0.9,
        detail="ok",
        judge_verdict=verdict,
    )

    row = _case_result_row(run, definition, result, check_definition_version=3)

    assert row.question_set_hash == "a" * 64
    assert row.escalated is True
    assert row.cost_basis == "provider_reported"
    assert row.estimated_cost_usd == Decimal("0.002")
    assert row.judge_result_json is not None
    assert not row.judge_result_json["rungs"]


def test_case_result_row_unpriced_verdict_leaves_estimate_null() -> None:
    from farna.core.check_engine.typed_judge import CostBasis, JudgeConfidenceKind, JudgeVerdict

    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
    definition = SimpleNamespace(id=uuid.uuid4())
    verdict = JudgeVerdict(
        outcome=JudgeOutcome.FAIL,
        score=0.2,
        confidence=0.2,
        confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
        cost_basis=CostBasis.UNPRICED,
        estimated_cost_usd=None,
    )
    result = SimpleNamespace(outcome=JudgeOutcome.FAIL, passed=False, score=0.2, detail="no", judge_verdict=verdict)

    row = _case_result_row(run, definition, result, check_definition_version=1)

    assert row.cost_basis == "unpriced"
    assert row.estimated_cost_usd is None
    assert row.escalated is False


async def test_fail_run_scrubs_error_detail_before_truncation(monkeypatch) -> None:
    """OBS-02: SuiteRun failure detail is scrubbed before the 2000-char cut."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.execute_suite_run import _fail_run

    seeded = "ghp_" + ("c" * 40)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        state=CheckSuiteRunState.FAILED.value,
        error_detail=None,
    )
    session = MagicMock()
    session.flush = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=cm)
    monkeypatch.setattr(suite_mod, "_suite_run_transition", AsyncMock())
    monkeypatch.setattr("farna.core.error_tracking.ErrorIngestionService.ingest", AsyncMock())
    await _fail_run(session, run, ("x" * 1990) + seeded)
    assert run.error_detail is not None
    assert "ghp_" not in run.error_detail


async def test_async_case_results_budget_exhaustion_records_error_row() -> None:
    import asyncio

    async def _never() -> Any:
        await asyncio.sleep(10)
        return None

    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="regex",
        check_type=CheckType.CUSTOM_FUNCTION,
        config={},
    )
    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None)
    engine = SimpleNamespace(evaluate_result_async=lambda *args, **kwargs: _never())

    results, errored = await _case_results_async(
        run,
        case,
        [definition],
        engine,
        None,
        None,
        check_definition_version=1,
        judging_deadline=0.0,
    )

    assert errored == 1
    assert results[0].outcome == "error"
    assert results[0].error_code == JudgeErrorCode.JUDGE_TIMEOUT.value


async def test_score_case_async_escalation_reservation_claims_extra_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.execute_suite_run import _score_case
    from farna.core.check_engine.typed_judge.cascade import reserve_escalation_rung

    claim = AsyncMock()
    monkeypatch.setattr(suite_mod, "_claim_case_cost", claim)

    async def _fake_evaluate(*args: Any, **kwargs: Any) -> Any:
        await reserve_escalation_rung()
        return SimpleNamespace(outcome=JudgeOutcome.PASS, passed=True, score=1.0, detail="ok", judge_verdict=None)

    monkeypatch.setattr(suite_mod, "_evaluate_within_budget", _fake_evaluate)
    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={},
    )
    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4(), claimed_cost=None)
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None)

    results, errored = await _score_case(
        SimpleNamespace(),
        run,
        case,
        suite_defs=[definition],
        engine=SimpleNamespace(),
        model_judge_callable=SimpleNamespace(ajudge=AsyncMock()),
        scenario_inputs=None,
        check_definition_version=1,
        claims_llm=True,
        suite_ceiling=None,
        cost_per_llm_case=Decimal("0.001"),
        judging_deadline=None,
    )

    assert claim.await_count == 2
    assert errored == 0
    assert len(results) == 1


async def test_score_case_sync_judge_preclaims_worst_case_escalation_units(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.execute_suite_run import _score_case

    claim = AsyncMock()
    monkeypatch.setattr(suite_mod, "_claim_case_cost", claim)
    monkeypatch.setattr(suite_mod, "_case_results", lambda *args, **kwargs: ([], 0))
    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={
            "backing": {"kind": "decision_model"},
            "cascade": {
                "enabled": True,
                "escalate_to": {"kind": "model_backend", "model_backend_id": str(uuid.uuid4())},
            },
        },
    )
    run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4(), claimed_cost=None)
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None)

    results, errored = await _score_case(
        SimpleNamespace(),
        run,
        case,
        suite_defs=[definition],
        engine=SimpleNamespace(),
        model_judge_callable=lambda output, check_def: {},
        scenario_inputs=None,
        check_definition_version=1,
        claims_llm=True,
        suite_ceiling=None,
        cost_per_llm_case=Decimal("0.001"),
        judging_deadline=None,
    )

    assert claim.await_count == 2
    assert not results
    assert errored == 0


async def test_claim_case_cost_ceiling_rejection_does_not_increment(session) -> None:
    org = uuid.uuid4()
    run = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="c" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.PENDING.value,
        claimed_cost=Decimal("4.00"),
    )
    session.add(run)
    await session.flush()

    with pytest.raises(CheckSuiteRunSpendExceededError):
        await _claim_case_cost(session, run, Decimal("1.00"), Decimal("5.00"))

    await session.refresh(run)
    assert run.claimed_cost == Decimal("4.00")

    await _claim_case_cost(session, run, Decimal("0.50"), Decimal("5.00"))
    await session.refresh(run)
    assert run.claimed_cost == Decimal("4.50")


async def test_score_case_escalation_over_ceiling_propagates_not_error_row(session, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.execute_suite_run import _score_case
    from farna.core.check_engine.typed_judge.cascade import reserve_escalation_rung

    org = uuid.uuid4()
    run = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="d" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.RUNNING.value,
        claimed_cost=None,
    )
    session.add(run)
    await session.flush()

    async def _fake_evaluate(*args: Any, **kwargs: Any) -> Any:
        await reserve_escalation_rung()
        return SimpleNamespace(outcome=JudgeOutcome.PASS, passed=True, score=1.0, detail="ok", judge_verdict=None)

    monkeypatch.setattr(suite_mod, "_evaluate_within_budget", _fake_evaluate)
    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={},
    )
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None)

    with pytest.raises(CheckSuiteRunSpendExceededError):
        await _score_case(
            session,
            run,
            case,
            suite_defs=[definition],
            engine=SimpleNamespace(),
            model_judge_callable=SimpleNamespace(ajudge=AsyncMock()),
            scenario_inputs=None,
            check_definition_version=1,
            claims_llm=True,
            suite_ceiling=Decimal("0.0015"),
            cost_per_llm_case=Decimal("0.001"),
            judging_deadline=None,
        )

    await session.refresh(run)
    assert run.claimed_cost == Decimal("0.001")


class _RealCascadeJudge:
    async def ajudge(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        from farna.core.check_engine.typed_judge.cascade import run_typed_cascade

        async def _primary() -> JudgeVerdict:
            return JudgeVerdict(
                outcome=JudgeOutcome.FAIL,
                score=0.0,
                confidence=0.1,
                confidence_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                judge=JudgeIdentity(mechanism="decision_model", judge_backend_id="dm-1", vendor="jev"),
            )

        async def _escalation() -> JudgeVerdict:
            raise AssertionError("escalation must not run after reservation rejection")

        verdict = await run_typed_cascade(
            check_def.config,
            primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            primary=_primary,
            escalation=_escalation,
        )
        return verdict.to_json()


def _real_cascade_config() -> dict[str, Any]:
    return {
        "field": "output",
        "backing": {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True},
        "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        "verdict_kind": "assessment",
        "cascade": {
            "enabled": True,
            "threshold": 0.9,
            "escalate_to": {
                "kind": "model_backend",
                "model_backend_id": "11111111-1111-1111-1111-111111111111",
            },
        },
    }


async def test_score_case_real_cascade_over_ceiling_propagates_without_error_row(session) -> None:
    from farna.core.check_engine.execute_suite_run import _score_case

    org = uuid.uuid4()
    run = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="e" * 64,
        model_backend_id=uuid.uuid4(),
        state=CheckSuiteRunState.RUNNING.value,
        claimed_cost=None,
    )
    session.add(run)
    await session.flush()

    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=_real_cascade_config(),
    )
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={"output": "value"}, expected_output=None)

    with pytest.raises(CheckSuiteRunSpendExceededError):
        await _score_case(
            session,
            run,
            case,
            suite_defs=[definition],
            engine=CheckEngine(),
            model_judge_callable=_RealCascadeJudge(),
            scenario_inputs=None,
            check_definition_version=1,
            claims_llm=True,
            suite_ceiling=Decimal("0.0015"),
            cost_per_llm_case=Decimal("0.001"),
            judging_deadline=None,
        )

    await session.refresh(run)
    assert run.claimed_cost == Decimal("0.001")


async def test_execute_suite_run_real_cascade_over_ceiling_fails_without_error_rows(session) -> None:
    org = await _org()
    suite, dataset, existing_defs, backend = await seed_suite(session, org)
    for existing_definition in existing_defs:
        await session.delete(existing_definition)
    await session.flush()
    judge_def = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="judge",
        check_type="model_judge",
        config_json=_real_cascade_config(),
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(judge_def)
    await session.flush()
    suite.check_definition_ids = [str(judge_def.id)]
    await seed_cases(session, org, dataset, [{"output": "value"}])
    run = await build_suite_run(
        session,
        org_id=org,
        suite_id=suite.id,
        dataset_id=dataset.id,
        model_backend_id=backend.id,
    )

    with pytest.raises(CheckSuiteRunSpendExceededError):
        await execute_suite_run(
            session,
            run,
            model_judge_callable=_RealCascadeJudge(),
            suite_ceiling=Decimal("0.0015"),
            cost_per_llm_case=Decimal("0.001"),
        )

    await session.refresh(run)
    assert run.state == CheckSuiteRunState.FAILED.value
    assert run.claimed_cost == Decimal("0.001")
    rows = list((await session.execute(select(CheckResult).where(CheckResult.suite_run_id == run.id))).scalars())
    assert not rows


def test_case_results_propagate_spend_exceeded_from_sync_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise CheckSuiteRunSpendExceededError("over ceiling")

    monkeypatch.setattr(suite_mod, "_evaluate_case_output", _raise)
    definition = CheckDefinition(id=uuid.uuid4(), org_id=uuid.uuid4(), name="judge", check_type=CheckType.MODEL_JUDGE, config={})

    with pytest.raises(CheckSuiteRunSpendExceededError):
        _case_results(
            SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
            SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None),
            [definition],
            SimpleNamespace(),
            None,
            None,
            check_definition_version=1,
        )


async def test_case_results_async_propagate_spend_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.typed_judge.cascade import CascadeReservationRejectedError

    async def _raise(*args: Any, **kwargs: Any) -> Any:
        raise CascadeReservationRejectedError("over ceiling")

    monkeypatch.setattr(suite_mod, "_evaluate_within_budget", _raise)
    definition = CheckDefinition(id=uuid.uuid4(), org_id=uuid.uuid4(), name="judge", check_type=CheckType.MODEL_JUDGE, config={})

    with pytest.raises(CascadeReservationRejectedError):
        await _case_results_async(
            SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
            SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None),
            [definition],
            SimpleNamespace(),
            None,
            None,
            check_definition_version=1,
        )


async def test_score_case_non_llm_keeps_existing_cost_and_initialises_missing_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.check_engine import execute_suite_run as suite_mod
    from farna.core.check_engine.execute_suite_run import _score_case

    monkeypatch.setattr(suite_mod, "_case_results", lambda *args, **kwargs: ([], 0))
    definition = CheckDefinition(id=uuid.uuid4(), org_id=uuid.uuid4(), name="regex", check_type=CheckType.REGEX, config={})
    case = SimpleNamespace(id=uuid.uuid4(), input_payload={}, expected_output=None)

    existing = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4(), claimed_cost=Decimal(2))
    await _score_case(
        SimpleNamespace(),
        existing,
        case,
        suite_defs=[definition],
        engine=SimpleNamespace(),
        model_judge_callable=None,
        scenario_inputs=None,
        check_definition_version=1,
        claims_llm=False,
        suite_ceiling=None,
        cost_per_llm_case=Decimal("0.001"),
        judging_deadline=None,
    )
    assert existing.claimed_cost == Decimal(2)

    missing = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4(), claimed_cost=None)
    await _score_case(
        SimpleNamespace(),
        missing,
        case,
        suite_defs=[definition],
        engine=SimpleNamespace(),
        model_judge_callable=None,
        scenario_inputs=None,
        check_definition_version=1,
        claims_llm=False,
        suite_ceiling=None,
        cost_per_llm_case=Decimal("0.001"),
        judging_deadline=None,
    )
    assert missing.claimed_cost == Decimal(0)
