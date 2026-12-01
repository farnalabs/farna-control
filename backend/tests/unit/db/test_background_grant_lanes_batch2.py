"""ADR 070 §3 — the batch-2 background lanes apply the grant before their first read.

Phase 1B gives the runs family a TEAM predicate. A background lane that reads a
team-scoped table with org scope only (or no scope at all) then returns ZERO
rows and reports success — the silent failure ``db.background.background_session``
exists to remove. This module proves, for every self-session lane converted in
batch 2, that:

* the lane acquires its session from ``background_session``, so the REAL grant
  helpers run and land BOTH markers (``org_id`` + ``execution_context``) on the
  session BEFORE its first statement executes;
* the non-production ``db.rls_tripwire`` stays quiet when it inspects that
  session's markers on a team-scoped statement;
* the negative control FIRES: strip the execution-context marker (the
  pre-conversion org-only acquisition) and the same statement trips the
  tripwire. Without that arm "quiet" could mean "the listener stopped working".

Each lane is driven through its REAL entry point with a mock session factory and
a ``_FirstStatement`` sentinel raised by the fake session's first ``execute``.
That is the load-bearing property: the grant is applied inside the transaction
*before* any statement of the lane runs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import ORMExecuteState

import farna.db.rls_tripwire as tripwire
from farna.core.bundled_runner import runner_dispatch
from farna.core.connector_hub import health_sweep
from farna.core.cost_controller import finalize as finalize_mod
from farna.core.cost_controller import probe as probe_mod
from farna.core.credential_issuer import ModuloCredentialIssuer
from farna.core.error_tracking import _missed_fire_trigger_rows, saq_hooks
from farna.core.guardrails import conformance, output_intercept
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from tests.unit.api.mock_session import make_session_scope

_TRIPWIRE_LOGGER = "farna.db.rls_tripwire"

_ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
_RUN = uuid.UUID("22222222-2222-2222-2222-222222222222")
_PIPELINE = uuid.UUID("33333333-3333-3333-3333-333333333333")
_PROFILE = uuid.UUID("44444444-4444-4444-4444-444444444444")


class _FirstStatementError(Exception):
    """Raised by the fake session on its FIRST statement (after the grant)."""


@pytest.fixture(autouse=True)
def _reset_tripwire() -> None:
    """Each test starts with a clean "already reported" set."""
    tripwire._REPORTED.clear()


def _tripwire_speaks(session_info: Any, caplog: pytest.LogCaptureFixture) -> list[str]:
    """Run the REAL tripwire listener over *session_info* and return its lines.

    The listener is Postgres-only and reads ``session.info`` (a sync listener
    cannot read the server-side GUCs), so the state double reports the
    postgresql dialect while carrying the markers the lane actually produced.
    """
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    session = SimpleNamespace(info=session_info, get_bind=lambda: bind)
    state = ORMExecuteState(
        session=session,
        statement=select(Run),
        parameters=None,
        execution_options={},
        bind_arguments={},
        compile_state_cls=None,
        events_todo=[],
    )
    tripwire._REPORTED.clear()
    with caplog.at_level(logging.ERROR, logger=_TRIPWIRE_LOGGER):
        tripwire._rls_context_tripwire(state)
    return [record.getMessage() for record in caplog.records if record.name == _TRIPWIRE_LOGGER]


def _factory_stopping_at_the_first_statement() -> MagicMock:
    """A session factory whose yielded session raises on its first statement."""
    session = make_session_scope()
    session.info = {}
    session.execute = AsyncMock(side_effect=_FirstStatementError("first statement"))
    return MagicMock(return_value=session)


async def _drive(lane: Callable[[Any], Any], factory: Any) -> None:
    """Run *lane* against *factory*, tolerating ONLY the fake's first-statement stop."""
    try:
        await lane(factory)
    except _FirstStatementError:
        return


async def _assert_lane_granted(
    lane: Callable[[Any], Any],
    caplog: pytest.LogCaptureFixture,
    *,
    factory: Any | None = None,
) -> dict[str, Any]:
    """Drive one converted lane and prove the tripwire's verdict both ways."""
    factory = factory if factory is not None else _factory_stopping_at_the_first_statement()
    session = factory.return_value

    await _drive(lane, factory)

    markers = dict(session.info)
    # The grant landed on the session the lane used, before its first statement.
    assert markers["org_id"] == _ORG
    assert markers["execution_context"] is True

    # ARM 1 — the tripwire is quiet on this lane's team-scoped read.
    assert not _tripwire_speaks(markers, caplog)

    # ARM 2 — negative control: the SAME markers with the execution-context grant
    # stripped is exactly the pre-conversion org-only acquisition, and it trips.
    org_only = {key: value for key, value in markers.items() if key != "execution_context"}
    lines = _tripwire_speaks(org_only, caplog)
    assert len(lines) == 1
    assert "team_table_without_context" in lines[0]
    assert "runs" in lines[0]
    return markers


# ---------------------------------------------------------------------------
# cost controller — probe sample + the two self-session finalize lanes
# ---------------------------------------------------------------------------


async def test_cost_probe_org_reads_runs_with_the_background_grant(caplog: pytest.LogCaptureFixture) -> None:
    """``_probe_org`` samples ``runs`` through the background grant."""
    await _assert_lane_granted(lambda factory: probe_mod._probe_org(factory, _ORG), caplog)


async def test_cost_terminal_telemetry_reread_reads_runs_with_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The post-commit terminal telemetry re-read of ``runs`` is granted."""
    await _assert_lane_granted(
        lambda factory: finalize_mod.emit_terminal_run_telemetry_for_id(factory, _RUN, _ORG),
        caplog,
    )


async def test_cost_reduced_escape_runs_one_granted_fresh_transaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reduced escape's FRESH transaction is granted, and there is exactly ONE.

    Scope note for the cost controller: this escape deliberately takes NO
    advisory lock and writes NO ledger row — the lock and the ledger live in
    ``_ledger_block`` on the CALLER's transaction (pinned by
    ``test_ledger_block_keeps_the_advisory_lock_and_the_ledger_on_the_callers_transaction``),
    so converting the escape cannot enlarge the lock's transaction scope or
    split the ledger's atomicity.
    """
    ctx = finalize_mod._LedgerEscapeContext(
        run_id=_RUN,
        org_id=_ORG,
        status="failed",
        finalize_fields={},
        session_factory=None,
        claim_token=None,
    )
    factory = _factory_stopping_at_the_first_statement()
    ctx = ctx._replace(session_factory=factory)

    await _assert_lane_granted(lambda _factory: finalize_mod._reduced_escape(AsyncMock(), ctx), caplog, factory=factory)

    # ONE transaction per escape: ``background_session`` entered ``begin()`` once.
    assert factory.return_value.begin.call_count == 1


# ---------------------------------------------------------------------------
# connector health sweep — per-instance write session
# ---------------------------------------------------------------------------


class _ScriptedFactory:
    """A factory returning a fresh session per call (enumeration, then writes)."""

    def __init__(self, sessions: list[Any]) -> None:
        self._sessions = sessions
        self.calls = 0

    def __call__(self) -> Any:
        session = self._sessions[min(self.calls, len(self._sessions) - 1)]
        self.calls += 1
        return session


async def test_connector_health_sweep_writes_each_instance_under_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The per-instance ``connector_instances`` write is org+execution-context granted."""
    instance = MagicMock()
    instance.id = uuid.uuid4()
    instance.organisation_id = _ORG

    enumeration = make_session_scope()
    enumeration_result = MagicMock()
    enumeration_result.scalars.return_value.all.return_value = [instance]
    enumeration.execute = AsyncMock(return_value=enumeration_result)

    write_session = make_session_scope()
    write_session.info = {}
    write_session.execute = AsyncMock(side_effect=_FirstStatementError("update"))

    factory = _ScriptedFactory([enumeration, write_session])
    runtime_hub = MagicMock()
    runtime_hub.aclose = AsyncMock()

    with (
        patch.object(health_sweep, "_build_default_runtime_provider_hub", return_value=runtime_hub),
        patch.object(health_sweep, "_check_instance", new=AsyncMock(return_value="")),
        pytest.raises(_FirstStatementError),
    ):
        await health_sweep.run_connector_health_checks(factory)  # type: ignore[arg-type]

    assert write_session.info["org_id"] == _ORG
    assert write_session.info["execution_context"] is True
    assert not _tripwire_speaks(dict(write_session.info), caplog)
    org_only = {key: value for key, value in write_session.info.items() if key != "execution_context"}
    assert [line for line in _tripwire_speaks(org_only, caplog) if "team_table_without_context" in line]
    runtime_hub.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# error tracking — the missed-fire trigger read + both SAQ hook lanes
# ---------------------------------------------------------------------------


async def test_error_tracking_missed_fire_reads_triggers_with_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The missed-fire probe reads ``triggers`` through the background grant."""
    await _assert_lane_granted(lambda factory: _missed_fire_trigger_rows(factory, _ORG), caplog)


async def test_error_tracking_mark_run_failed_writes_runs_with_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SAQ ``runs`` failure mark is granted (both markers, before the UPDATE)."""
    factory = _factory_stopping_at_the_first_statement()
    with patch.object(saq_hooks, "_open_factory", return_value=factory):
        await _assert_lane_granted(lambda _factory: saq_hooks._mark_run_failed(str(_RUN), str(_ORG)), caplog, factory=factory)


async def test_error_tracking_task_failure_facts_read_runs_with_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The compensating analytics fact re-reads the failed run under the grant."""
    factory = _factory_stopping_at_the_first_statement()
    with patch.object(saq_hooks, "_open_factory", return_value=factory):
        await _assert_lane_granted(
            lambda _factory: saq_hooks._record_task_failure_facts(str(_RUN), str(_ORG)),
            caplog,
            factory=factory,
        )


# ---------------------------------------------------------------------------
# guardrails — conformance re-check + the output-seam flags read
# ---------------------------------------------------------------------------


async def test_guardrail_conformance_run_start_load_uses_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hoisted run-start guardrail load is granted (fail-closed loader)."""
    await _assert_lane_granted(
        lambda factory: conformance.load_claimed_guardrails(factory, org_id=_ORG, pipeline_id=_PIPELINE),
        caplog,
    )


async def test_guardrail_conformance_node_start_load_uses_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The per-node guardrail load (unhoisted path) is granted."""
    await _assert_lane_granted(
        lambda factory: conformance.check_node_start(
            factory,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
        ),
        caplog,
    )


async def test_guardrail_conformance_manifest_read_uses_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The live-manifest acquisition resolves team-scoped connector/profile rows.

    A claimed guardrail forces the second acquisition in ``check_node_start``
    (the hoisted-claims path skips the row load but still builds the manifest),
    so this pins that the manifest builder is handed a GRANTED session.
    """
    factory = _factory_stopping_at_the_first_statement()
    captured: dict[str, Any] = {}

    async def _manifest(session: Any, **_kwargs: Any) -> Any:
        captured.update(dict(session.info))
        raise _FirstStatementError("manifest")

    claimed = MagicMock()
    claimed.node_id = None
    claimed.config = {"required_capabilities": ["read"]}

    with patch.object(conformance, "build_live_manifest", new=_manifest), pytest.raises(_FirstStatementError):
        await conformance.check_node_start(
            factory,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
            claimed_guardrails=[claimed],
        )

    assert captured["org_id"] == _ORG
    assert captured["execution_context"] is True
    assert not _tripwire_speaks(captured, caplog)
    org_only = {key: value for key, value in captured.items() if key != "execution_context"}
    assert [line for line in _tripwire_speaks(org_only, caplog) if "team_table_without_context" in line]


async def test_guardrail_output_interception_flags_read_runs_with_the_background_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The output-seam ``runs.is_replay`` read is granted (it had NO grant before)."""
    await _assert_lane_granted(
        lambda factory: output_intercept.read_output_interception_flags(factory, run_id=_RUN, org_id=_ORG),
        caplog,
    )


# ---------------------------------------------------------------------------
# credential issuer — run-scoped API key minting
# ---------------------------------------------------------------------------


async def test_credential_issuer_mints_under_the_background_grant(caplog: pytest.LogCaptureFixture) -> None:
    """Run-scoped credential issuance resolves the run under the grant."""
    factory = _factory_stopping_at_the_first_statement()
    issuer = ModuloCredentialIssuer()
    await _assert_lane_granted(
        lambda _factory: issuer.issue_for_run(
            session_factory=factory,
            org_id=_ORG,
            run_id=_RUN,
            node_id="n1",
            sandbox_timeout=60,
        ),
        caplog,
        factory=factory,
    )


# ---------------------------------------------------------------------------
# bundled runner dispatch — the two FAR-1598 backstop reads
# ---------------------------------------------------------------------------


async def test_bundled_runner_dispatch_loads_the_environment_profile_under_the_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The bound environment-profile read is granted (team-private rows resolve)."""
    await _assert_lane_granted(
        lambda factory: runner_dispatch.load_environment_profile(factory, _ORG, _PROFILE),
        caplog,
    )


async def test_bundled_runner_dispatch_resolves_the_owner_team_under_the_grant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The FAR-1598 owner-team backstop read of ``pipelines`` is granted."""
    await _assert_lane_granted(
        lambda factory: runner_dispatch._pipeline_owner_team_for_dispatch(factory, _ORG, _PIPELINE),
        caplog,
    )


# ---------------------------------------------------------------------------
# Guard: the lanes must NOT leave a token the tripwire would accept by accident
# ---------------------------------------------------------------------------


def test_a_lane_marker_set_without_the_grant_is_detectable() -> None:
    """The tripwire predicate reads exactly the two markers the grant writes.

    A bare org id (no identity, no execution context) is the shape Phase 1B
    turns into a zero-row read, so the listener must report it — pinned here
    over the same marker dicts the lanes produce.
    """
    assert tripwire._has_identity_or_grant({"org_id": _ORG}) is False
    assert tripwire._has_identity_or_grant({"org_id": _ORG, "execution_context": True}) is True
    assert tripwire._has_identity_or_grant({"org_id": _ORG, "user_id": uuid.uuid4()}) is True
    assert "runs" in tripwire.TEAM_SCOPED_TABLES
    assert "pipelines" in tripwire.TEAM_SCOPED_TABLES


@pytest.mark.parametrize(
    "model",
    [Run, Pipeline],
    ids=["runs", "pipelines"],
)
def test_the_tripwire_covers_both_team_tables_these_lanes_read(model: Any) -> None:
    """Every lane above reads ``runs`` or ``pipelines`` — both are team-scoped."""
    assert model.__table__.name in tripwire.TEAM_SCOPED_TABLES


# ---------------------------------------------------------------------------
# Cost controller — the advisory lock and the ledger stay on the caller's txn
# ---------------------------------------------------------------------------


async def test_ledger_block_keeps_the_advisory_lock_and_the_ledger_on_the_callers_transaction() -> None:
    """The conversion must not move the lock or the ledger off the caller's txn.

    ``_ledger_block`` runs inside the executor's finalisation transaction: it
    takes the per-org cost-state advisory lock, writes the ledger row and the
    org accrual in ONE savepoint, all on the session the CALLER handed in. The
    converted self-session lanes are the terminal telemetry re-read and the
    reduced escape — neither is on this path — so converting them must leave
    ``background_session`` untouched here.
    """
    from farna.db.models.organisation import Organisation
    from farna.db.models.organisation_cost_state import OrganisationCostState

    run = MagicMock(spec=Run)
    run.id = _RUN
    run.ledger_written = False
    run.ledger_refused_at = None
    run.status = "complete"
    run.pipeline_id = _PIPELINE

    org = MagicMock(spec=Organisation)
    org.id = _ORG
    org.triggers_paused = False
    org.settings_json = {}

    def _execute(stmt: object, *_args: object, **_kwargs: object) -> MagicMock:
        text = str(stmt)
        result = MagicMock()
        if "organisations" in text:
            result.scalar_one_or_none = MagicMock(return_value=org)
            result.scalar_one = MagicMock(return_value=org)
        else:
            result.scalar_one = MagicMock(return_value=run)
            result.scalar_one_or_none = MagicMock(return_value=run)
        return result

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_execute)
    session.flush = AsyncMock()

    state = MagicMock(spec=OrganisationCostState)
    state.max_run_cost_cents = None
    state.spend_ceiling_cents = None
    state.org_cumulative_spend_cents = 0

    cannot_acquire = MagicMock(side_effect=AssertionError("the ledger block must never acquire its own session"))
    lock_cost = AsyncMock()
    record_spend = AsyncMock(return_value=(True, None))

    with (
        patch.object(finalize_mod, "background_session", new=cannot_acquire),
        patch.object(finalize_mod, "lock_org_cost_state", new=lock_cost),
        patch.object(finalize_mod, "get_org_cost_state", new=AsyncMock(return_value=state)),
        patch.object(finalize_mod, "increment_org_cumulative_spend", new=AsyncMock()),
        patch.object(finalize_mod, "check_and_record_spend", new=record_spend),
        patch.object(finalize_mod, "check_pipeline_circuit_breaker", new=AsyncMock()),
    ):
        await finalize_mod._ledger_block(
            session,
            run_id=_RUN,
            org_id=_ORG,
            status="complete",
            total=Decimal("3.00"),
            owner_team_id=None,
            run_date=date(2026, 6, 24),
            finalize_fields={},
            session_factory=MagicMock(),
        )

    cannot_acquire.assert_not_called()
    # The advisory lock and the ledger write both ride the CALLER's session.
    lock_cost.assert_awaited_once_with(session, _ORG)
    record_spend.assert_awaited_once()
    assert record_spend.await_args.args[0] is session
    # ... and the ledger write is one savepoint on that same session.
    session.begin_nested.assert_awaited_once()
    assert run.ledger_written is True
