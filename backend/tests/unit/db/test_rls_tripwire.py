"""ADR 070 §3 — the non-production RLS-context tripwire.

The tripwire exists because the Phase 1B failure mode is SILENT: an org-only
session selecting a team-scoped table returns zero rows, so a background job can
report success having seen nothing. These tests pin the three things that make
it trustworthy rather than noisy or dangerous:

* it registers ONLY outside production and only on Postgres (an import-time guard
  on settings);
* it fires on a TEAM table with neither a user identity nor an execution-context
  grant, and stays quiet when either is present;
* it logs once per table-set per process and never raises.

The last section is the regression guard for the false positive this listener
shipped with: a background lane that granted RLS with a hand-rolled
``set_config`` wrote the GUCs but no ``session.info`` markers, so a CORRECTLY
granted cron/polling read logged ``team_table_without_context``. The grant now
goes through ``farna.db.background.apply_background_grant``, and these tests
drive the real helpers to prove the markers land and the tripwire stays quiet.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import ORMExecuteState
from sqlalchemy.orm import Session as SASession
from sqlalchemy.pool import StaticPool

import farna.db.rls_tripwire as tripwire
from farna.db.models.agent import Agent
from farna.db.models.pipeline import Pipeline
from farna.db.rls_tripwire import TEAM_SCOPED_TABLES

_LOGGER = "farna.db.rls_tripwire"


@pytest.fixture(autouse=True)
def _reset_reported() -> None:
    """Every test starts with a clean "already reported" set."""
    tripwire._REPORTED.clear()


def _state(
    *,
    info: dict[str, Any],
    dialect: str = "postgresql",
    statement: Any = None,
    is_select: bool = True,
    all_mappers: Any = (),
) -> SimpleNamespace:
    """A minimal ``ORMExecuteState`` stand-in (only the read attributes).

    ``all_mappers`` mirrors the real SQLAlchemy 2.1 attribute ``_target_tables``
    reads (the fabricated ``all_mapper_classes`` the listener once keyed off no
    longer exists). It defaults empty so the statement's ``column_descriptions``
    path is exercised; the mapper path is driven explicitly by the test that
    needs it.
    """
    bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
    return SimpleNamespace(
        is_select=is_select,
        is_update=False,
        is_delete=False,
        statement=select(Pipeline) if statement is None else statement,
        all_mappers=all_mappers,
        session=SimpleNamespace(info=info, get_bind=lambda: bind),
    )


def _settings(*, db: str, environment: str) -> SimpleNamespace:
    """The two fields ``tripwire_enabled`` reads."""
    return SimpleNamespace(db=db, environment=environment)


# ---------------------------------------------------------------------------
# Registration gate
# ---------------------------------------------------------------------------


def test_tripwire_enabled_matrix() -> None:
    assert tripwire.tripwire_enabled(_settings(db="postgres", environment="development")) is True
    assert tripwire.tripwire_enabled(_settings(db="postgres", environment=" staging ")) is True
    assert tripwire.tripwire_enabled(_settings(db="postgres", environment="production")) is False
    assert tripwire.tripwire_enabled(_settings(db="postgres", environment="PROD")) is False
    assert tripwire.tripwire_enabled(_settings(db="sqlite", environment="development")) is False


def test_register_is_skipped_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production never pays for the diagnostic and never emits it."""
    monkeypatch.setattr(tripwire, "get_settings", lambda: _settings(db="postgres", environment="production"))
    had_listener = event.contains(SASession, "do_orm_execute", tripwire._rls_context_tripwire)

    tripwire.register_rls_context_tripwire()

    assert event.contains(SASession, "do_orm_execute", tripwire._rls_context_tripwire) is had_listener


def test_register_installs_the_listener_outside_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tripwire, "get_settings", lambda: _settings(db="postgres", environment="development"))
    already_installed = event.contains(SASession, "do_orm_execute", tripwire._rls_context_tripwire)

    try:
        tripwire.register_rls_context_tripwire()
        assert event.contains(SASession, "do_orm_execute", tripwire._rls_context_tripwire) is True
        # Idempotent: a second call must not double-register.
        tripwire.register_rls_context_tripwire()
        assert event.contains(SASession, "do_orm_execute", tripwire._rls_context_tripwire) is True
    finally:
        if not already_installed:
            event.remove(SASession, "do_orm_execute", tripwire._rls_context_tripwire)


# ---------------------------------------------------------------------------
# The trip itself
# ---------------------------------------------------------------------------


def test_team_table_with_no_identity_or_grant_is_logged_loudly(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={}))

    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert len(messages) == 1
    assert "team_table_without_context" in messages[0]
    assert "pipelines" in messages[0]


def test_a_user_identity_silences_the_tripwire(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={"user_id": "11111111-1111-1111-1111-111111111111"}))

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_an_execution_context_grant_silences_the_tripwire(caplog: pytest.LogCaptureFixture) -> None:
    """The background grant is exactly what the tripwire treats as authorised."""
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={"execution_context": True}))

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_an_org_scoped_credential_grant_silences_the_tripwire(caplog: pytest.LogCaptureFixture) -> None:
    """The org-scoped API-key arm is an authorised credential, not a missing context."""
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={"credential_scope": "org"}))

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_a_non_team_table_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={}, statement=select(Agent)))

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_all_mappers_contribute_their_target_tables(caplog: pytest.LogCaptureFixture) -> None:
    """A statement carrying ``all_mappers`` is inspected for team-scoped tables.

    ``all_mappers`` (the real SQLAlchemy 2.1 attribute) is the source
    ``_target_tables`` reads for Core bulk DML, which has no
    ``column_descriptions`` — so a team-scoped mapper must trip even when the
    statement's column descriptions are empty (``select(Agent)`` targets a
    non-team table). A mapper whose class has no ``__table__`` is skipped, not
    crashed on.
    """

    class _NoTable:
        pass

    state = _state(
        info={},
        statement=select(Agent),
        all_mappers=[SimpleNamespace(class_=Pipeline), SimpleNamespace(class_=_NoTable)],
    )

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(state)

    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert len(messages) == 1
    assert "pipelines" in messages[0]


def test_an_unreadable_session_info_is_treated_as_granted(caplog: pytest.LogCaptureFixture) -> None:
    """A session double with no readable ``info`` must never trip the wire."""
    session = SimpleNamespace(
        info=None,
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    state = SimpleNamespace(is_select=True, is_update=False, is_delete=False, statement=select(Pipeline), all_mappers=(), session=session)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(state)

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_a_non_postgres_bind_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    """The SQLite test backend has no RLS GUCs — the signal would be noise."""
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={}, dialect="sqlite"))

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_an_unreadable_bind_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    """A tripwire must never fire on a shape it cannot inspect."""
    session = SimpleNamespace(info={}, get_bind=MagicMock(side_effect=RuntimeError("unbound")))
    state = SimpleNamespace(is_select=True, is_update=False, is_delete=False, statement=select(Pipeline), all_mappers=(), session=session)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(state)

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_non_select_statements_are_ignored(caplog: pytest.LogCaptureFixture) -> None:
    state = SimpleNamespace(is_select=False, is_update=False, is_delete=False, statement=select(Pipeline), all_mappers=(), session=SimpleNamespace(info={}))

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(state)

    assert not [record for record in caplog.records if record.name == _LOGGER]


def test_each_table_set_is_reported_once_per_process(caplog: pytest.LogCaptureFixture) -> None:
    """A poll loop must not turn the tripwire into a log flood."""
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_state(info={}))
        tripwire._rls_context_tripwire(_state(info={}))

    assert len([record for record in caplog.records if record.name == _LOGGER]) == 1


def test_the_runs_family_is_declared_team_scoped() -> None:
    """Phase 1B flips these; the tripwire warns BEFORE the flip lands."""
    assert "runs" in TEAM_SCOPED_TABLES
    assert "run_node_outputs" in TEAM_SCOPED_TABLES
    assert "pipelines" in TEAM_SCOPED_TABLES


# ---------------------------------------------------------------------------
# Regression: a CORRECTLY granted background lane must not trip the tripwire
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sqlite_engine() -> AsyncGenerator[AsyncEngine, None]:
    """A private in-memory DB so the REAL grant helpers can run un-stubbed."""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        yield engine
    finally:
        await engine.dispose()


def _real_state(info: dict[str, Any]) -> ORMExecuteState:
    """A REAL ``ORMExecuteState`` over a Postgres-reporting session double.

    The listener is Postgres-only and its evidence is ``session.info``, so the
    markers are supplied by a real grant while the bind reports Postgres (the
    SQLite test backend would make the listener return before it reads them).
    """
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


async def _apply_real_grant(grant: Any, sqlite_engine: AsyncEngine) -> dict[str, Any]:
    """Run ``grant(session, org_id)`` in a real transaction; return its markers."""
    org_id = uuid.uuid4()
    factory = async_sessionmaker(sqlite_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await grant(session, org_id)
        assert session.info["org_id"] == org_id
        return dict(session.info)


async def test_a_cron_granted_session_does_not_trip_the_tripwire(
    sqlite_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Before: the raw ``set_config`` copy left ``session.info`` empty -> ERROR.

    After: ``cron_helpers._set_rls_org`` delegates to the one background grant,
    so the markers the listener reads are present and a correctly granted
    team-scoped read logs nothing.
    """
    from farna.core import cron_helpers

    markers = await _apply_real_grant(cron_helpers._set_rls_org, sqlite_engine)
    assert markers["execution_context"] is True

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_real_state(markers))

    assert not [record for record in caplog.records if record.name == _LOGGER]
    assert not tripwire._REPORTED


async def test_a_polling_granted_session_does_not_trip_the_tripwire(
    sqlite_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same guard for ``trigger_engine.polling._set_rls_org``."""
    from farna.core.trigger_engine import polling

    markers = await _apply_real_grant(polling._set_rls_org, sqlite_engine)
    assert markers["execution_context"] is True

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_real_state(markers))

    assert not [record for record in caplog.records if record.name == _LOGGER]
    assert not tripwire._REPORTED


def test_an_ungranted_session_still_trips_the_tripwire(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative control: the same real state WITHOUT a grant must still fire.

    Without this, "the tripwire stays quiet" could pass because the listener
    stopped working, not because the grant is now correct.
    """
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        tripwire._rls_context_tripwire(_real_state({}))

    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert len(messages) == 1
    assert "rls_context_tripwire.team_table_without_context" in messages[0]
    assert "pipelines" in messages[0]
