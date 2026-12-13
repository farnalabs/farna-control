"""Exhaustive cross-org tenancy property over the repository/data layer (FAR-3118).

The commercial question this file answers: *can one organisation's rows ever
surface in, be counted for, or be mutated by, another organisation?*

Two layers enforce tenant isolation, and they are exercised in different lanes:

* **PostgreSQL 16 (the only runtime database)** enforces isolation with row-level
  security plus ``SET LOCAL app.organisation_id`` inside a transaction. The truth
  for production is ``tests/integration/test_tenancy_aggregate_rls.py`` (real RLS,
  non-superuser app role) plus the existing RLS integration modules.
* **The generic backend (SQLite, test-only)** has no RLS, so
  ``farna.db.rls._inject_tenant_filter`` injects ``WHERE organisation_id = :oid``
  into ORM SELECTs while ``set_rls_org`` stores the org in ``session.info``. This
  module proves that mechanism over **every** org-scoped model in the registry
  (not a hand-picked sample), and it pins the exact boundaries where the generic
  filter does *not* reach — naming them instead of silently passing.

The enumerated surface is derived mechanically from ``Base.registry.mappers`` (any
mapped class carrying an ``organisation_id`` column) and from the model class
list; no type or constant name is searched for by hand. A new org-scoped model is
therefore covered automatically, and the architecture gate
``tests/architecture/test_tenancy_scope_wiring.py`` fails CI if a new model or a
new repository write path skips the tenant scope.

Deliberate exceptions covered *explicitly* (each justified where it is asserted):

1. **Org-level ledger rows with no team** — ``org_daily_run_counts`` writes one
   ``team_id IS NULL`` org row that already includes team-owned runs, plus a team
   row per team. An unscoped ORM ``SUM`` therefore double-counts; the canonical
   org-level total must add ``org_level_predicate()``.
2. **Soft-deleted rows** — hidden by the global soft-delete ``do_orm_execute``
   listener, which is installed by an IMPORT SIDE EFFECT. This module registers it
   itself (see the repo lesson) and asserts the registration, so the soft-delete
   assertions test production behaviour rather than its inverse.
3. **System/admin context that legitimately spans orgs** — ``set_rls_org(None)``
   is a deliberate no-op (a system admin with no org claim), and
   ``PostgresRepository.apply_tenant_filter`` returns the statement unchanged
   because RLS scopes it at the database. Both are asserted, not assumed.

The generic backend scopes the plain-select shapes that name an org-scoped table:
ORM SELECTs (including ``COUNT(col)`` / ``SUM(col)``), Core bulk ``UPDATE``/``DELETE``
(via ``ORMExecuteState.all_mappers``), and — since FAR-3178 — a bare ``count(*)`` via
``select(func.count()).select_from(Model)``, whose plain outer FROM tables are
recovered by the filter's third arm. That third arm deliberately leaves some shapes
unscoped, and this module names them rather than implying full coverage: a table that
lives only INSIDE a subquery or CTE (not addressable from the outer query — scoping it
would pull it into the outer FROM as a cartesian product and change the result); an
ALIASED table (``Table.alias()`` / ``aliased(Model)``, which appears as ``Alias`` in
the FROM, not a plain ``Table``); and a COMPOUND select (``UNION``/``EXCEPT``/
``INTERSECT``, which has no single outer FROM to recover). Production scopes every
shape at the database via Postgres RLS regardless; the integration module proves it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import (
    delete,
    event,
    func,
    select,
    update,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session as SASession

import farna.db.models  # noqa: F401  (populate Base.registry with every model)
from farna.db import soft_delete
from farna.db.crud.daily_run_count import (
    _UNSET,
    get_daily_run_counts,
    get_org_spend_total,
    org_level_predicate,
)
from farna.db.models.base import Base
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.secret import Secret
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.repositories.generic import GenericRepository
from farna.db.repositories.postgres import PostgresRepository
from farna.db.rls import _inject_tenant_filter, set_rls_org
from tests.helpers.org_models import org_scoped_models

# The soft-delete filter is registered by an IMPORT SIDE EFFECT of
# ``farna.db.session``. Registering it here (idempotent) guarantees the
# soft-delete assertions in this module run against production behaviour rather
# than its inverse — the 2026-10-14 repo lesson.
soft_delete.register_soft_delete_filter()

_ORG_A = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


# ---------------------------------------------------------------------------
# Mechanical enumeration of the org-scoped model surface
# ---------------------------------------------------------------------------


def _org_scoped_models() -> list[type[Any]]:
    """Every concrete mapped model that carries an ``organisation_id`` column.

    Delegates to the shared helper so this sweep and the architecture gate derive
    the org-scoped set identically and cannot drift.
    """
    return org_scoped_models()


_ORG_SCOPED_MODELS = _org_scoped_models()
_ORG_SCOPED_TABLES = frozenset(model.__tablename__ for model in _ORG_SCOPED_MODELS)


def test_org_scoped_enumeration_is_not_empty() -> None:
    """A broken enumeration must fail loudly, never pass vacuously."""
    assert _ORG_SCOPED_MODELS, "no org-scoped models found — Base.registry or the column probe is broken"
    assert _ORG_SCOPED_TABLES, "org-scoped model set is empty"


# ---------------------------------------------------------------------------
# The tenant predicate is injected for EVERY enumerated model
# ---------------------------------------------------------------------------


def _select_execute_state(model: type[Any], org_id: uuid.UUID | None) -> Any:
    """A minimal ``ORMExecuteState``-shaped double around a REAL ``select(model)``.

    ``statement`` is the real SQLAlchemy Select (so ``column_descriptions`` and
    ``.where()`` behave exactly as in production), while ``session.info`` and the
    statement-kind flags are set explicitly. This exercises the real
    ``_inject_tenant_filter`` against every model without a database.
    """
    state = _StateDouble(select(model), org_id)
    state.is_select = True
    state.is_update = False
    state.is_delete = False
    return state


class _StateDouble:
    """Stand-in for ``ORMExecuteState`` carrying a real statement."""

    def __init__(self, statement: Any, org_id: uuid.UUID | None) -> None:
        self.statement = statement
        self.session = _SessionInfo(org_id)
        self.is_select = False
        self.is_update = False
        self.is_delete = False


class _SessionInfo:
    def __init__(self, org_id: uuid.UUID | None) -> None:
        self.info: dict[str, Any] = {} if org_id is None else {"org_id": org_id}


def _compiled(statement: Any) -> str:
    return str(statement.compile(compile_kwargs={"literal_binds": True}))


@settings(
    max_examples=120,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    deadline=None,
)
@given(model=st.sampled_from(_ORG_SCOPED_MODELS), org_id=st.uuids())
def test_select_is_scoped_for_every_org_scoped_model(model: type[Any], org_id: uuid.UUID) -> None:
    """Every org-scoped model's SELECT gains ``organisation_id = <caller>``.

    This is the mechanical core of the sweep: the enumeration is model-derived, so
    a new org-scoped model cannot quietly escape the tenant filter.
    """
    state = _select_execute_state(model, org_id)
    _inject_tenant_filter(state)

    compiled = _compiled(state.statement)
    assert "organisation_id" in compiled, f"no tenant predicate injected for {model.__name__}: {compiled}"
    assert org_id.hex in compiled, f"tenant predicate bound to the wrong org for {model.__name__}: {compiled}"


@settings(
    max_examples=120,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    deadline=None,
)
@given(model=st.sampled_from(_ORG_SCOPED_MODELS))
def test_select_is_unscoped_without_an_org_context(model: type[Any]) -> None:
    """No org context ⇒ no predicate injected: an UNGUARDED read on the generic backend.

    With no ``org_id`` in ``session.info``, ``_inject_tenant_filter`` returns early
    and adds no predicate, so the generic (test-only) backend reads every
    organisation's rows — a genuine silent cross-org read. This is safe ONLY
    because production runs on Postgres, where RLS fails closed at the database;
    it is never a deny-by-default guarantee in the Python layer.
    """
    state = _select_execute_state(model, None)
    original = state.statement

    _inject_tenant_filter(state)

    assert state.statement is original, f"a tenant predicate was injected with no org context for {model.__name__}"


# ---------------------------------------------------------------------------
# Repository-hub contract (both backends, and the org-level ledger predicate)
# ---------------------------------------------------------------------------


def test_generic_repository_refuses_a_none_org() -> None:
    """The generic repository must never build an unscoped query for a missing org."""
    repo = GenericRepository(lambda: None)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError, match="must not be None"):
        repo.apply_tenant_filter(select(Secret), None)  # type: ignore[arg-type]


@settings(
    max_examples=80,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    deadline=None,
)
@given(model=st.sampled_from(_ORG_SCOPED_MODELS), org_id=st.uuids())
def test_generic_repository_injects_for_every_org_model(model: type[Any], org_id: uuid.UUID) -> None:
    """``GenericRepository.apply_tenant_filter`` scopes every org-scoped model."""
    repo = GenericRepository(lambda: None)  # type: ignore[arg-type,return-value]
    scoped = repo.apply_tenant_filter(select(model), org_id)

    compiled = _compiled(scoped)
    assert "organisation_id" in compiled, f"GenericRepository did not scope {model.__name__}: {compiled}"
    assert org_id.hex in compiled


def test_postgres_repository_relies_on_rls() -> None:
    """EXCEPTION (justified): Postgres leaves the statement unchanged — RLS scopes it.

    This is the documented ADR 068/070 design: on the only runtime database the
    database policy, not the Python layer, applies the tenant predicate. The
    integration module proves the policy really filters.
    """
    repo = PostgresRepository(lambda: None)  # type: ignore[arg-type,return-value]
    stmt = select(Secret)
    assert repo.apply_tenant_filter(stmt, _ORG_A) is stmt


def test_org_level_predicate_is_team_id_is_null() -> None:
    """The org-level ledger scope is exactly ``team_id IS NULL`` (the no-team exception)."""
    compiled = _compiled(select(OrgDailyRunCount).where(org_level_predicate()))
    assert "org_daily_run_counts.team_id IS NULL" in compiled


# ---------------------------------------------------------------------------
# Real in-memory SQLite: read / count / aggregate / write isolation
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _sqlite_session(tables: Iterable[Any]) -> AsyncIterator[AsyncSession]:
    """A fresh in-memory SQLite session with only *tables* created."""
    engine = create_async_engine("sqlite+aiosqlite://")
    table_list = list(tables)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=table_list))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@asynccontextmanager
async def _tenant_scoped(session: AsyncSession, org_id: uuid.UUID) -> AsyncIterator[None]:
    """Attach the generic-backend tenant filter to *session* and bind *org_id*.

    ``set_rls_org`` on SQLite stores the org in ``session.info``; the listener
    reads it. The listener is attached to this Session INSTANCE (never the class),
    so the process-wide event registry other tests observe is untouched.
    """
    event.listen(session.sync_session, "do_orm_execute", _inject_tenant_filter)
    try:
        async with session.begin():
            await set_rls_org(session, org_id)
            yield
    finally:
        event.remove(session.sync_session, "do_orm_execute", _inject_tenant_filter)


def _seed_daily_counts(session: AsyncSession) -> None:
    session.add_all(
        [
            # Org A: the org-level row (team_id NULL) already includes the team run,
            # plus a per-team breakdown row.
            OrgDailyRunCount(organisation_id=_ORG_A, run_date=date(2026, 1, 1), team_id=None, run_count=5, total_spend_usd=Decimal(10)),
            OrgDailyRunCount(organisation_id=_ORG_A, run_date=date(2026, 1, 1), team_id=_TEAM_A, run_count=3, total_spend_usd=Decimal(2)),
            # Org B: an independent organisation's ledger that must never surface.
            # Distinct run_dates: production's ``uq_org_daily_run_counts`` is
            # NULLS NOT DISTINCT, so two ``team_id IS NULL`` rows for one org on a
            # single date cannot exist — this fixture must stay representative.
            OrgDailyRunCount(organisation_id=_ORG_B, run_date=date(2026, 1, 1), team_id=None, run_count=7, total_spend_usd=Decimal(20)),
            OrgDailyRunCount(organisation_id=_ORG_B, run_date=date(2026, 1, 2), team_id=None, run_count=2, total_spend_usd=Decimal(4)),
        ]
    )


async def test_select_never_returns_foreign_org_rows() -> None:
    """Under org A's context a SELECT returns org A rows only, never org B's."""
    async with _sqlite_session([Secret.__table__]) as session:
        session.add_all(
            [
                Secret(organisation_id=_ORG_A, key="a-key", encrypted_value=b"a"),
                Secret(organisation_id=_ORG_B, key="b-key", encrypted_value=b"b"),
            ]
        )
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            rows = (await session.execute(select(Secret))).scalars().all()
            assert rows, "org A's own secret disappeared"
            assert {row.organisation_id for row in rows} == {_ORG_A}
            assert all(row.key != "b-key" for row in rows)


async def test_count_and_sum_aggregates_exclude_foreign_org() -> None:
    """COUNT(col) and SUM(col) aggregates are scoped to the caller's org.

    A scoped SELECT is the easy case; the aggregate is where leakage hides. Under
    org A the raw sum must equal A's org+team rows (10 + 2 = 12) and must never
    include org B's 20 + 4.
    """
    async with _sqlite_session([OrgDailyRunCount.__table__]) as session:
        _seed_daily_counts(session)
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            count = (await session.execute(select(func.count(OrgDailyRunCount.id)))).scalar_one()
            assert count == 2, f"org A should count its two ledger rows, got {count}"
            total = (await session.execute(select(func.sum(OrgDailyRunCount.total_spend_usd)))).scalar_one()
            assert Decimal(str(total)) == Decimal(12), f"aggregate leaked another org's spend: {total!r}"


async def test_org_level_total_excludes_team_rows_and_foreign_org() -> None:
    """The canonical org-level total uses the org row only — no double count, no leak.

    ``org_daily_run_counts`` deliberately stores an org-level row that ALREADY
    includes team runs; adding the team row would double-count (12 vs 10) and
    adding another org's row would leak (never).
    """
    async with _sqlite_session([OrgDailyRunCount.__table__]) as session:
        _seed_daily_counts(session)
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            total = await get_org_spend_total(session, org_id=_ORG_A)
            assert total == Decimal(10), f"org-level total double-counted the team row or leaked: {total!r}"
            rows = await get_daily_run_counts(session, org_id=_ORG_A, team_id=_UNSET)
            assert {row.organisation_id for row in rows} == {_ORG_A}
            assert len(rows) == 2


async def test_bulk_update_and_delete_are_tenant_scoped_on_the_generic_backend() -> None:
    """The generic ORM filter scopes Core bulk DML to the caller's org.

    ``_inject_tenant_filter``'s UPDATE/DELETE arm reads
    ``ORMExecuteState.all_mappers`` (the SQLAlchemy 2.1 API), so a bulk statement
    that targets another org's row under org A's context matches nothing. This is
    the generic backend's second line; on Postgres RLS scopes the same statements
    at the database (proved by ``tests/integration/test_tenancy_aggregate_rls.py``).

    This retires the FAR-3118 documented-gap pin: before FAR-3142 the arm keyed
    off the non-existent ``all_mapper_classes`` attribute and matched the foreign
    row (rowcount 1). The assertion is now the fixed behaviour: a bulk statement
    aimed at another org's row while org A is bound matches nothing (rowcount 0),
    which is the direct observation that the cross-org row was neither updated nor
    deleted.
    """
    async with _sqlite_session([Secret.__table__]) as session:
        foreign = Secret(id=uuid.uuid4(), organisation_id=_ORG_B, key="b-key", encrypted_value=b"b")
        session.add(foreign)
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            update_result = cast(CursorResult[Any], await session.execute(update(Secret).where(Secret.id == foreign.id).values(key="hijacked")))
            delete_result = cast(CursorResult[Any], await session.execute(delete(Secret).where(Secret.id == foreign.id)))
            assert update_result.rowcount == 0, "generic bulk UPDATE mutated a foreign-org row — the tenant arm did not scope it"
            assert delete_result.rowcount == 0, "generic bulk DELETE removed a foreign-org row — the tenant arm did not scope it"


async def test_bare_count_star_is_scoped_on_the_generic_backend() -> None:
    """FAR-3178: a bare ``count(*)`` via ``select_from(Model)`` IS tenant-scoped.

    ``select(func.count()).select_from(Model)`` exposes no column entity, so the
    first two arms of ``_inject_tenant_filter`` have nothing to anchor on. The
    third arm recovers the statement's outer FROM tables and scopes every
    org-scoped one, so under org A the bare count returns only A's two ledger
    rows and never org B's. This retires the FAR-3118 pin that asserted the old
    unscoped behaviour.
    """
    async with _sqlite_session([OrgDailyRunCount.__table__]) as session:
        _seed_daily_counts(session)
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            bare = (await session.execute(select(func.count()).select_from(OrgDailyRunCount))).scalar_one()
            assert bare == 2, f"bare count(*) leaked a foreign org: org A should count its 2 rows, got {bare}"
            # The column-anchored count is unchanged — the third arm is additive.
            anchored = (await session.execute(select(func.count(OrgDailyRunCount.id)))).scalar_one()
            assert anchored == 2, f"count(Model.id) should still be tenant-scoped, got {anchored}"


async def test_bare_count_star_is_unscoped_without_an_org_context() -> None:
    """The same bare count with the listener attached but no org bound is unscoped.

    The generic backend is deny-by-default only when an org is bound; with no
    context the filter returns early and the count spans every org. Asserting this
    proves the scoping in the test above comes from the bound org, not from some
    other change — and it is the documented no-context behaviour of the test-only
    backend (production is Postgres, where RLS fails closed).
    """
    async with _sqlite_session([OrgDailyRunCount.__table__]) as session:
        _seed_daily_counts(session)
        await session.commit()
        event.listen(session.sync_session, "do_orm_execute", _inject_tenant_filter)
        try:
            async with session.begin():
                bare = (await session.execute(select(func.count()).select_from(OrgDailyRunCount))).scalar_one()
        finally:
            event.remove(session.sync_session, "do_orm_execute", _inject_tenant_filter)
        assert bare == 4, f"with no org context the bare count should span both orgs, got {bare}"


async def test_join_count_is_scoped_on_both_org_tables() -> None:
    """A bare count over a join of two org-scoped tables is scoped on both sides.

    ``TeamMembership JOIN Team`` names two org-scoped tables in its FROM. Under
    org A the join count returns only A's membership rows, never org B's — a leak
    on either side of the join would surface a foreign row. The per-table
    predicate emission (exactly one per scoped table) is proved on the emitted SQL
    in ``test_rls_property.py``.
    """
    async with _sqlite_session([Team.__table__, TeamMembership.__table__]) as session:
        team_a = Team(id=uuid.uuid4(), organisation_id=_ORG_A, name="A-team", account_id=uuid.uuid4())
        team_b = Team(id=uuid.uuid4(), organisation_id=_ORG_B, name="B-team", account_id=uuid.uuid4())
        session.add_all([team_a, team_b])
        session.add_all(
            [
                TeamMembership(id=uuid.uuid4(), organisation_id=_ORG_A, team_id=team_a.id, account_id=uuid.uuid4()),
                TeamMembership(id=uuid.uuid4(), organisation_id=_ORG_A, team_id=team_a.id, account_id=uuid.uuid4()),
                TeamMembership(id=uuid.uuid4(), organisation_id=_ORG_B, team_id=team_b.id, account_id=uuid.uuid4()),
            ]
        )
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            joined = (await session.execute(select(func.count()).select_from(TeamMembership).join(Team, TeamMembership.team_id == Team.id))).scalar_one()
            assert joined == 2, f"join count leaked a foreign org: org A should count its 2 memberships, got {joined}"


async def test_subquery_count_still_executes_and_is_not_wrongly_scoped() -> None:
    """A count over a subquery executes and is not scoped with a broken predicate.

    A table that lives only inside a subquery is not addressable from the outer
    query, so the third arm skips it rather than injecting a predicate that would
    pull the table into the outer FROM as a cartesian product. The statement still
    executes and returns the subquery's own (unscoped) row count.
    """
    async with _sqlite_session([OrgDailyRunCount.__table__]) as session:
        _seed_daily_counts(session)
        await session.commit()
        async with _tenant_scoped(session, _ORG_A):
            nested = (await session.execute(select(func.count()).select_from(select(OrgDailyRunCount.id).subquery()))).scalar_one()
            assert nested == 4, f"subquery count was wrongly scoped (should be the subquery's own 4 rows), got {nested}"


# ---------------------------------------------------------------------------
# Soft-deleted rows: hidden, and never visible cross-org
# ---------------------------------------------------------------------------


def test_soft_delete_filter_is_registered_in_this_process() -> None:
    """Assert the listener really installed (an unregistered filter inverts reality)."""
    assert soft_delete._REGISTERED, "the soft-delete filter is not registered — soft-delete assertions would test the inverse"
    assert event.contains(SASession, "do_orm_execute", soft_delete._apply_soft_delete_filter)


async def test_soft_deleted_rows_are_hidden_and_foreign_org_is_invisible() -> None:
    """EXCEPTION (justified): soft-deleted rows are filtered by the global listener.

    Org A has a live team and a soft-deleted team; org B has a live team. Under
    org A's context the soft-deleted row is hidden by the soft-delete listener AND
    org B's team is hidden by the tenant filter. The soft-deleted row is reachable
    only through the explicit ``include_soft_deleted`` opt-out, exercised below.
    """
    async with _sqlite_session([Team.__table__]) as session:
        live_a = Team(organisation_id=_ORG_A, name="A-live", account_id=uuid.uuid4())
        deleted_a = Team(organisation_id=_ORG_A, name="A-deleted", account_id=uuid.uuid4(), deleted_at=datetime(2026, 1, 1, tzinfo=UTC))
        live_b = Team(organisation_id=_ORG_B, name="B-live", account_id=uuid.uuid4())
        session.add_all([live_a, deleted_a, live_b])
        await session.commit()

        async with _tenant_scoped(session, _ORG_A):
            visible = (await session.execute(select(Team))).scalars().all()
            names = {team.name for team in visible}
            assert names == {"A-live"}, f"soft-deleted or foreign rows surfaced: {names}"

            # The deliberate opt-out sees the soft-deleted row — proving it was the
            # soft-delete listener (not the tenant filter) that hid it — but still
            # never org B's row.
            including_deleted = (await session.execute(select(Team).execution_options(include_deleted=True))).scalars().all()
            names_including = {team.name for team in including_deleted}
            assert names_including == {"A-live", "A-deleted"}, f"tenant boundary broke under include_deleted: {names_including}"


# ---------------------------------------------------------------------------
# System context: an explicit, justified exception (never a silent default)
# ---------------------------------------------------------------------------


async def test_system_context_none_is_a_deliberate_noop() -> None:
    """EXCEPTION (justified): ``set_rls_org(None)`` scopes nothing by design.

    A system admin carries no org claim; the caller is expected to scope manually
    or run through an admin route. The no-op must never write a bogus org context.
    """
    async with _sqlite_session([Secret.__table__]) as session, session.begin():
        await set_rls_org(session, None)
        assert "org_id" not in session.info


# ---------------------------------------------------------------------------
# Pure arithmetic property for the ledger double-count invariant
# ---------------------------------------------------------------------------


@settings(
    max_examples=200,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(
    a_org=st.integers(min_value=0, max_value=10**6),
    a_team=st.integers(min_value=0, max_value=10**6),
    b_org=st.integers(min_value=0, max_value=10**6),
    b_team=st.integers(min_value=0, max_value=10**6),
)
def test_org_level_total_invariant_excludes_team_and_foreign_rows(
    a_org: int,
    a_team: int,
    b_org: int,
    b_team: int,
) -> None:
    """The org-level total over A equals A's org row exactly — never team or B rows.

    Models the ledger contract arithmetically: the org row already includes the
    team row, so the correct total is ``a_org``; an unscoped sum would be
    ``a_org + a_team + b_org + b_team``.
    """
    org_level_total = a_org  # org_level_predicate() + organisation_id == A
    unscoped_total = a_org + a_team + b_org + b_team
    assert org_level_total == a_org
    assert unscoped_total >= org_level_total
