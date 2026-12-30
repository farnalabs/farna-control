"""Block e2e through the REAL create_run seam (FAR-223 item 13.1).

Proves that when a block-action guardrail fires at the ingestion edge:

* the run is created TERMINAL ``check_failed`` (error_code ``check_blocked``);
  NO node executes — the run is never dispatched: ``started_at`` is NULL, the
  per-node store (``run_node_outputs``) has NO rows for the run, and the run
  counters (``claim_count`` / ``node_attempt_count``) are untouched at 0;
* the guardrail evidence rows are persisted (a guardrail result with the
  ``guardrail_blocked`` trigger-event vocabulary), so the block is visible in
  the run list without ever reaching the pipeline.

This is the prove-the-fix analogue of the ticket: if a blocked run were ever
dispatched, one of these assertions would fail.
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.dispatch import dispatch_run
from farna.db.crud.run import create_run
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.evidence import Evidence
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.run_node_outputs import RunNodeOutput
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Pipeline.__table__,
        Account.__table__,
        Team.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        PipelineSnapshot.__table__,
        Journey.__table__,
        CheckResult.__table__,
        Evidence.__table__,
        Check.__table__,
        AuditEvent.__table__,
        AuditChainHead.__table__,
        EnvironmentProfile.__table__,
        ConnectorInstance.__table__,
        RunNodeOutput.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        RunBindingSnapshot.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed(
    session: AsyncSession,
    *,
    kill_switch: bool = False,
    graph_json: dict[str, Any] | None = None,
    run_context_defaults: dict[str, Any] | None = None,
) -> None:
    from tests.helpers.run_binding import seed_bound_local_profile

    session.add(
        Organisation(
            id=_ORG,
            name="test org",
            slug="test-org",
            guardrails_kill_switch=kill_switch,
            guardrails_kill_switch_at=datetime.now(UTC) if kill_switch else None,
        )
    )
    session.add(Account(id=_ACCOUNT, email="admin@example.com", display_name="admin"))
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="pipeline", account_id=_ACCOUNT, visibility="org", workspace_id=uuid.uuid4()))
    profile_id = await seed_bound_local_profile(session, org_id=_ORG, account_id=_ACCOUNT)
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json=graph_json or {"nodes": [], "edges": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            guardrail_pins_json=None,
            run_context_defaults=run_context_defaults or {},
            environment_profile_id=profile_id,
        )
    )
    await session.flush()


async def _seed_guardrail(
    session: AsyncSession,
    *,
    name: str,
    action: str,
    config: dict[str, Any] | None = None,
) -> uuid.UUID:
    cfg: dict[str, Any] = {
        "action": action,
        "interception_point": "input",
        "type": "regex",
        "field": "body",
        "pattern": r"SECRET_[A-Z0-9]{8}",
    }
    if config:
        cfg.update(config)
    guardrail_id = uuid.uuid4()
    check_row = Check(
        id=guardrail_id,
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=None,
        name=name,
        check_type="guardrail",
        config_json=cfg,
        account_id=_ACCOUNT,
    )
    session.add(check_row)
    await session.flush()
    return guardrail_id


async def _create(session: AsyncSession, *, input_payload: dict[str, Any] | None = None) -> Run:
    return await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload=input_payload or {},
    )


async def test_block_e2e_node_effect_prevented(session: AsyncSession):
    """A block at ingestion creates a terminal run whose node never executes."""
    await _seed(session)
    await _seed_guardrail(session, name="no-secrets", action="block")
    run = await _create(session, input_payload={"body": "leak SECRET_ABC12345"})

    # 1. Terminal, never dispatched.
    assert run.status == "check_failed"
    assert run.error_code == "check.blocked"
    assert run.started_at is None  # never dispatched — no execution start

    # 2. Node effect prevented: no output, no telemetry, no claim, no attempt.
    #    FAR-583 B1: the per-node store is the single blob surface — the
    #    blocked run must have ZERO rows there (the legacy ``runs`` blob
    #    columns are unmapped and never written post-B1).
    store_rows = (await session.execute(select(RunNodeOutput).where(RunNodeOutput.run_id == run.id))).scalars().all()
    assert not store_rows
    assert run.claim_count == 0
    assert run.node_attempt_count == 0

    # 3. The block evidence is persisted (guardrail result row) so the failure
    #    is visible without reaching the pipeline. The detail never embeds the
    #    raw payload (no-raw-persist contract).
    rows = (await session.execute(select(CheckResult).where(CheckResult.run_id == run.id))).scalars().all()
    assert len(rows) == 1
    assert rows[0].passed is True  # regex matched = violation detected
    # FAR-2040: the guardrail write path sets the NOT NULL outcome. A missing
    # outcome aborts create_run entirely (no server default by design).
    assert rows[0].outcome == "pass"
    assert "SECRET_ABC12345" not in (rows[0].detail or "")


async def test_block_e2e_clean_input_dispatches_normally(session: AsyncSession):
    """Control: a clean input with the same guardrail creates a pending run
    with NO guardrail evidence and no block — the guardrail is a no-op on a
    clean payload (proves the block above is attributable to the violation)."""
    await _seed(session)
    await _seed_guardrail(session, name="no-secrets", action="block")
    run = await _create(session, input_payload={"body": "clean text"})
    assert run.status == "pending"
    assert run.error_code is None
    rows = (await session.execute(select(CheckResult).where(CheckResult.run_id == run.id))).scalars().all()
    # A clean block-guardrail run still records the detection (passed=False,
    # no violation) so the pass is observable but never blocks.
    assert len(rows) == 1
    assert rows[0].passed is False
    assert rows[0].outcome == "fail"


async def test_kill_switch_downgrades_block_to_observe(session: AsyncSession):
    """Kill-switch ON downgrades a bound block guardrail to observe (shadow-only):
    a violating payload creates a PENDING run (never blocked, never dispatched as
    check_failed) with observe-mode evidence — the run is not created terminal."""
    await _seed(session, kill_switch=True)
    await _seed_guardrail(session, name="no-secrets", action="block")
    run = await _create(session, input_payload={"body": "leak SECRET_ABC12345"})

    # Downgrade: the run is pending, not terminal check_failed.
    assert run.status == "pending"
    assert run.error_code is None

    # Observe-mode evidence: the guardrail is marked observed and the regex
    # matched (passed=True = violation detected) but no block outcome.
    rows = (await session.execute(select(CheckResult).where(CheckResult.run_id == run.id))).scalars().all()
    assert len(rows) == 1
    assert rows[0].observed is True
    assert rows[0].passed is True  # regex matched = violation detected in observe mode
    assert "SECRET_ABC12345" not in (rows[0].detail or "")


# FAR-2950: the frozen snapshot config the real dispatch seam must read. The
# live pipeline row carries NO graph/defaults, so a read of it cannot produce a
# verdict — that is what proves the snapshot is the source.
_VERDICT_INSTANCE = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_VERDICT_GRAPH: dict[str, Any] = {
    "nodes": [
        {
            "id": "publish-verdict",
            "node_type": "connector",
            "connector_binding": {
                "instance_id": str(_VERDICT_INSTANCE),
                "operation": "write",
                "resource": "commit_status",
                "data": {
                    "repo": "",
                    "sha": "",
                    "state": "success",
                    "context": "farna-control/verdict",
                },
            },
        }
    ],
    "edges": [],
}


async def test_block_e2e_publishes_terminal_verdict_through_real_dispatch(
    session: AsyncSession,
    engine: AsyncEngine,
) -> None:
    """FAR-2950: a guardrail-blocked run publishes its snapshot-configured verdict.

    The run is created terminal at the ingestion edge, committed, then passed
    through the REAL ``dispatch_run``: the terminal branch detects the
    ``check_failed`` / ``check_blocked`` pair and publishes through the executor's
    ONE publisher. The config and binding come from the run's frozen SNAPSHOT
    (the live pipeline read is asserted not to happen), and the forced verdict
    overrides the binding's ``state: success`` placeholder.
    """
    await _seed(
        session,
        graph_json=_VERDICT_GRAPH,
        run_context_defaults={"terminal_verdict": {"node_id": "publish-verdict"}},
    )
    await _seed_guardrail(session, name="no-secrets", action="block")
    run = await _create(
        session,
        input_payload={"body": "leak SECRET_ABC12345", "repo": "acme/thing", "sha": "deadbeef"},
    )
    await session.commit()
    assert run.status == "check_failed"
    assert run.error_code == "check.blocked"

    connector = MagicMock()
    connector.credential_class = "static"
    connector.with_agent_identity = MagicMock(return_value=connector)
    connector.with_issued_credential = MagicMock(return_value=connector)
    connector.issue_connector_credential = AsyncMock(return_value=None)
    connector.revoke_connector_credential = AsyncMock(return_value=False)
    connector.write = AsyncMock(return_value={"state": "failure"})
    hub = MagicMock()
    hub.get = MagicMock(return_value=connector)
    teardown = AsyncMock()

    with (
        patch("farna.api.dependencies.get_or_create_engine", return_value=engine),
        patch(
            "farna.core.pipeline_engine.executor.PipelineExecutor._init_connector_hub",
            new_callable=AsyncMock,
            return_value=hub,
        ),
        patch("farna.core.pipeline_engine.executor._teardown_hub", new=teardown),
        patch("farna.core.pipeline_engine.executor.set_connector_hub", new=MagicMock()),
        # The verdict must come from the SNAPSHOT. Any live-pipeline read is a
        # test failure, not a fallback.
        patch("farna.core.pipeline_engine.executor.get_pipeline", side_effect=AssertionError("live pipeline read")),
        patch("farna.core.dispatch.get_settings", return_value=MagicMock(saq_run_retries=5, saq_runs_queue="runs")),
    ):
        outcome, job_id = await dispatch_run(str(run.id), str(_ORG))

    assert outcome == "terminal_skipped"
    assert job_id is None
    connector.write.assert_awaited_once()
    payload = connector.write.await_args.args[0]
    assert payload.resource == "commit_status"
    assert payload.data["state"] == "failure"
    assert payload.data["repo"] == "acme/thing"
    assert payload.data["sha"] == "deadbeef"
    assert payload.data["context"] == "farna-control/verdict"
    assert "no-secrets" in payload.data["description"]
    hub.get.assert_called_once_with(_VERDICT_INSTANCE)
    teardown.assert_awaited_once_with(hub)
