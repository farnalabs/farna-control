"""ADR 070 §3 — the converted background lanes carry the background grant.

Phase 1B gives the ``runs`` family (and the eleven declared ``rls_team_isolation``
tables) a team predicate.  A background lane that reaches one of those tables on
an ORG-ONLY session then reads zero rows and reports success — the silent
under-read the tripwire exists to make visible.

Each converted module below is driven through its REAL session-acquisition path
against a session double whose ``info`` is a real dict, and the test proves:

* the grant IS applied (``execution_context`` lands on the session the lane
  uses), and the tripwire stays silent on a team-scoped ORM read over that
  session; and
* the NEGATIVE CONTROL: the same session state WITHOUT the execution-context
  marker — exactly the pre-conversion org-only shape — makes the tripwire fire.

That second half is the load-bearing one: without it "the tripwire is quiet"
could pass because the listener stopped working rather than because the grant
is now present.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import ORMExecuteState

import farna.db.rls_tripwire as tripwire
from farna.core.hitl_manager.expiry_job import _expire_org_claims
from farna.core.hitl_manager.review_expiry import _select_expiry_gates
from farna.core.pipeline_engine.classify import _reconcile_classify_run, reconcile_missing_classifications
from farna.core.pipeline_engine.evidence import EvidenceResult, build_default_evidence_provider, run_evidence_probe
from farna.core.pipeline_engine.workspace_input_orchestration import (
    _resolve_credential_scripts_for_input,
    _resolve_url_from_connector_input,
)
from farna.core.rollback_thresholds import _evaluate_org
from farna.db.models.pipeline import Pipeline

_LOGGER = "farna.db.rls_tripwire"


# ---------------------------------------------------------------------------
# Session doubles: a REAL ``info`` dict so the grant helpers record markers
# ---------------------------------------------------------------------------


class _Begin:
    def __init__(self, session: _GrantSession) -> None:
        self._session = session

    async def __aenter__(self) -> _GrantSession:
        self._session.in_tx = True
        return self._session

    async def __aexit__(self, *_exc: object) -> bool:
        self._session.in_tx = False
        return False


class _GrantSession:
    """Duck-typed session: real ``info`` dict, SQLite dialect (marker branch)."""

    def __init__(self, execute: Any) -> None:
        self.info: dict[str, Any] = {}
        self.in_tx = False
        self._execute = execute

    def in_transaction(self) -> bool:
        return self.in_tx

    def begin(self) -> _Begin:
        return _Begin(self)

    def begin_nested(self) -> _Begin:
        return _Begin(self)

    def get_bind(self) -> Any:
        # The generic branch makes ``set_rls_*`` record ``session.info`` markers
        # (exactly what the tripwire reads) without issuing a server-side GUC.
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def execute(self, _stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        return self._execute()

    def add(self, _obj: Any) -> None:
        return None

    async def flush(self) -> None:
        return None


class _SessionCM:
    def __init__(self, session: _GrantSession) -> None:
        self._session = session

    async def __aenter__(self) -> _GrantSession:
        return self._session

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _GrantFactory:
    """A session factory that remembers every session it hands out."""

    def __init__(self, execute: Any) -> None:
        self._execute = execute
        self.sessions: list[_GrantSession] = []

    def __call__(self) -> _SessionCM:
        session = _GrantSession(self._execute)
        self.sessions.append(session)
        return _SessionCM(session)


# ---------------------------------------------------------------------------
# Result shapes
# ---------------------------------------------------------------------------


def _all_result(rows: list[Any]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


def _scalars_result(rows: list[Any]) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value = rows
    return result


def _scalars_all_result(rows: list[Any]) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


def _scalar_one_or_none_result(value: Any) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _first_result(value: Any) -> MagicMock:
    result = MagicMock()
    result.first.return_value = value
    return result


# ---------------------------------------------------------------------------
# Tripwire probes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_tripwire_reported() -> None:
    tripwire._REPORTED.clear()


def _state(info: dict[str, Any]) -> ORMExecuteState:
    """A REAL ``ORMExecuteState`` over a Postgres-reporting session double."""
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    session = SimpleNamespace(info=info, get_bind=lambda: bind)
    return ORMExecuteState(
        session=session,
        statement=select(Pipeline),
        parameters=None,
        execution_options={},
        bind_arguments={},
        compile_state_cls=None,
        events_todo=[],
    )


def _tripwire_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER]


def _assert_grant_and_negative_control(factory: _GrantFactory, caplog: pytest.LogCaptureFixture) -> None:
    """Prove the grant landed AND that its absence fires the tripwire."""
    granted = [session.info for session in factory.sessions if session.info.get("execution_context") is True]
    assert granted, [session.info for session in factory.sessions]

    granted_info = granted[0]
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(granted_info))
    assert not _tripwire_messages(caplog)

    # Negative control: strip the execution-context arm — the exact pre-conversion
    # org-only state. The same team-scoped read must now trip.
    tripwire._REPORTED.clear()
    caplog.clear()
    org_only = {key: value for key, value in granted_info.items() if key != "execution_context"}
    assert org_only.get("execution_context") is None
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(org_only))
    messages = _tripwire_messages(caplog)
    assert len(messages) == 1
    assert "team_table_without_context" in messages[0]


# ---------------------------------------------------------------------------
# hitl_manager/expiry_job.py — _expire_org_claims
# ---------------------------------------------------------------------------


async def test_expiry_org_pass_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    row = SimpleNamespace(id=uuid.uuid4(), run_id=uuid.uuid4(), review_id="gate", account_id=uuid.uuid4())
    calls = {"n": 0}

    def execute() -> MagicMock:
        calls["n"] += 1
        if calls["n"] == 1:
            lock = MagicMock()
            lock.scalar_one.return_value = True
            return lock
        if calls["n"] == 2:
            return _all_result([row])
        return MagicMock()

    factory = _GrantFactory(execute)
    with patch("farna.core.hitl_manager.expiry_job.append_audit_event", new=AsyncMock()):
        await _expire_org_claims(factory, uuid.uuid4(), None, datetime.now(UTC), [])

    _assert_grant_and_negative_control(factory, caplog)


# ---------------------------------------------------------------------------
# hitl_manager/review_expiry.py — _select_expiry_gates
# ---------------------------------------------------------------------------


async def test_review_expiry_selection_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _all_result([]))
    gates = await _select_expiry_gates(factory, org_id=uuid.uuid4(), run_ids=[uuid.uuid4()])
    assert gates == []

    _assert_grant_and_negative_control(factory, caplog)


# ---------------------------------------------------------------------------
# rollback_thresholds.py — _evaluate_org
# ---------------------------------------------------------------------------


async def test_rollback_evaluation_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalars_result([]))
    checked, found, flagged = await _evaluate_org(factory, uuid.uuid4(), datetime.now(UTC), 24, 30)
    assert checked == 0
    assert found == 0
    assert not flagged

    _assert_grant_and_negative_control(factory, caplog)


# ---------------------------------------------------------------------------
# pipeline_engine/evidence.py — provider resolvers + run_evidence_probe
# ---------------------------------------------------------------------------


async def test_evidence_sandbox_resolver_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalar_one_or_none_result(None))
    provider = build_default_evidence_provider(factory, uuid.uuid4())
    resolver = provider._sandbox_id_resolver
    assert resolver is not None

    sandbox_id = await resolver(uuid.uuid4(), "node")
    assert sandbox_id is None

    _assert_grant_and_negative_control(factory, caplog)


async def test_evidence_output_json_loader_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalar_one_or_none_result(None))
    provider = build_default_evidence_provider(factory, uuid.uuid4())
    loader = provider._output_json_loader
    assert loader is not None

    output = await loader(uuid.uuid4(), "node")
    assert output is None

    _assert_grant_and_negative_control(factory, caplog)


class _FakeEvidenceProvider:
    async def git_diff_empty(self, _run_id: uuid.UUID, _node_id: str) -> EvidenceResult:
        return EvidenceResult.verified_empty

    async def sandbox_filesystem_probe(self, _run_id: uuid.UUID, _node_id: str) -> EvidenceResult:
        return EvidenceResult.verified_empty


async def test_run_evidence_probe_write_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _first_result(None))
    result = await run_evidence_probe(
        provider=_FakeEvidenceProvider(),
        session_factory=factory,
        run_id=uuid.uuid4(),
        node_id=str(uuid.uuid4()),
        organisation_id=uuid.uuid4(),
    )
    assert result == EvidenceResult.verified_empty

    _assert_grant_and_negative_control(factory, caplog)


# ---------------------------------------------------------------------------
# pipeline_engine/classify.py — reconciliation sweep (org-scoped branch)
# ---------------------------------------------------------------------------


async def test_classify_single_reconcile_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalar_one_or_none_result(None))
    verdict = await _reconcile_classify_run(factory, SimpleNamespace(id=uuid.uuid4()), uuid.uuid4())
    assert verdict == "skipped"

    _assert_grant_and_negative_control(factory, caplog)


async def test_classify_sweep_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalars_all_result([]))
    summary = await reconcile_missing_classifications(factory, org_ids=[uuid.uuid4()], max_runs=10)
    assert summary["scanned"] == 0

    _assert_grant_and_negative_control(factory, caplog)


# ---------------------------------------------------------------------------
# pipeline_engine/workspace_input_orchestration.py — connector reads
# ---------------------------------------------------------------------------


async def test_connector_url_derivation_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    ci = SimpleNamespace(connector_type_id="github", config_json={"repo": "o/r", "base_url": "https://api.github.com"})
    factory = _GrantFactory(lambda: _scalar_one_or_none_result(ci))

    url = await _resolve_url_from_connector_input(
        {"dest": "/home/user/r", "connector_instance_id": str(uuid.uuid4())},
        factory,
        str(uuid.uuid4()),
    )
    assert url == "https://github.com/o/r.git"

    _assert_grant_and_negative_control(factory, caplog)


async def test_connector_tenancy_check_uses_a_granted_session(caplog: pytest.LogCaptureFixture) -> None:
    factory = _GrantFactory(lambda: _scalar_one_or_none_result(uuid.uuid4()))
    with patch(
        "farna.core.pipeline_engine.workspace_input_credentials.resolve_clone_credential",
        AsyncMock(return_value=None),
    ):
        setup_script, teardown_script = await _resolve_credential_scripts_for_input(
            factory,
            uuid.uuid4(),
            "github.com",
            "/home/user/r",
            str(uuid.uuid4()),
            None,
        )
    assert setup_script == ""
    assert teardown_script == ""

    _assert_grant_and_negative_control(factory, caplog)
