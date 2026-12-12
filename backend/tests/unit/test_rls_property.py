"""Hypothesis property-based tests for RLS/authz deny-by-default and cross-tenant isolation.

The thesis: "One leaked cross-org row invalidates the entire pitch."
These tests generate (org, role, resource, operation) tuples and assert the
invariants that hold in the real RBAC/RLS implementation rather than only
documenting intent:

* property-fuzz the generic-backend ORM tenant filter (``_inject_tenant_filter``)
  — any SELECT/UPDATE/DELETE touching an org-scoped entity receives a tenant
  predicate bound to the *caller's* org_id, and only those statements;
* no tenant predicate is injected without an org context, for INSERTs, or for
  entities that are not org-scoped;
* ``set_rls_org`` scopes sessions on generic backends, issues ``set_config`` on
  Postgres, requires an active transaction, and no-ops on ``None`` org;
* effective team role is capped at the lower of the org and team privilege
  levels, and unknown roles fall back to ``viewer``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import Column, Integer, MetaData, Table, Uuid, create_engine, delete, event, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, declarative_base, registry
from sqlalchemy.orm import Session as SASession

from farna.auth.team_rbac import (
    ORG_ROLE_HIERARCHY,
    TEAM_ROLE_HIERARCHY,
    get_effective_team_role,
    org_role_level,
    team_role_level,
)
from farna.db.models.base import Base as RealBase
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import (
    _inject_from_from_tables,
    _inject_tenant_filter,
    _org_scoped_table_names,
    set_rls_org,
)

_Base = declarative_base()


class OrgScopedEntity(_Base):
    """Mapped entity carrying an ``organisation_id`` column."""

    __tablename__ = "org_scoped_entity"

    id = Column(Integer, primary_key=True)
    organisation_id = Column(Uuid)


class NonOrgEntity(_Base):
    """Mapped entity with no ``organisation_id`` column."""

    __tablename__ = "non_org_entity"

    id = Column(Integer, primary_key=True)


_ORG_SCOPED_ENTITY = OrgScopedEntity
_NON_ORG_ENTITY = NonOrgEntity
_ENTITY_POOL = (_ORG_SCOPED_ENTITY, _NON_ORG_ENTITY, None, object)
_INJECTABLE_KINDS = ("select", "update", "delete")

ORG_ROLES = tuple(ORG_ROLE_HIERARCHY.keys())
TEAM_ROLES = tuple(TEAM_ROLE_HIERARCHY.keys())


def _org_id() -> st.SearchStrategy[uuid.UUID]:
    return st.uuids()


def _make_session(*, in_tx: bool = True, dialect: str = "postgresql") -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    session.in_transaction.return_value = in_tx
    session.info = {}
    session.execute = AsyncMock()

    bind = MagicMock()
    bind.dialect.name = dialect

    async def _get_bind() -> MagicMock:
        return bind

    session.get_bind = _get_bind
    return session


def _is_org_scoped(entity: object) -> bool:
    return entity is _ORG_SCOPED_ENTITY


class _Mapper:
    """Stand-in for a SQLAlchemy mapper exposing ``class_``."""

    def __init__(self, entity: object) -> None:
        self.class_ = entity


def _make_state(*, org_id: uuid.UUID | None, kind: str, entities: list) -> MagicMock:
    state = MagicMock()
    state.session.info = {}
    if org_id is not None:
        state.session.info["org_id"] = org_id
    state.is_select = kind == "select"
    state.is_update = kind == "update"
    state.is_delete = kind == "delete"
    state.statement = MagicMock()
    # Chain injected predicates onto the same mock so call_count reflects
    # the number of tenant predicates applied, not just the first one.
    state.statement.where.return_value = state.statement
    # ``all_mappers`` is the real SQLAlchemy 2.1 attribute the DML arm reads.
    # Setting it (never the deleted ``all_mapper_classes``) is what makes this
    # double resemble a real ``ORMExecuteState``; a regression back to a
    # fabricated attribute leaves ``all_mappers`` empty and the assertion fails.
    state.all_mappers = []
    if kind == "select":
        state.statement.column_descriptions = [{"entity": e} for e in entities]
    elif kind in ("update", "delete"):
        state.all_mappers = [_Mapper(e) for e in entities]
    return state


# ── RBAC: effective team role is capped by both roles ──────────────────────


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    deadline=None,
)
@given(st.sampled_from(ORG_ROLES), st.sampled_from(TEAM_ROLES))
def test_effective_team_role_is_capped_by_both_roles(org_role: str, team_role: str) -> None:
    """Effective team role never exceeds either the org role or the team role."""
    effective = get_effective_team_role(org_role, team_role)
    assert effective in TEAM_ROLE_HIERARCHY
    assert team_role_level(effective) <= org_role_level(org_role), f"effective {effective} exceeds org role {org_role}"
    assert team_role_level(effective) <= team_role_level(team_role), f"effective {effective} exceeds team role {team_role}"


@settings(
    max_examples=30,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(st.sampled_from(TEAM_ROLES))
def test_admin_org_role_never_caps_team_role(team_role: str) -> None:
    """Admin org role is the top of the hierarchy — team role passes through."""
    assert get_effective_team_role("admin", team_role) == team_role


@settings(
    max_examples=30,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(st.sampled_from(TEAM_ROLES))
def test_viewer_org_role_caps_effective_role_to_viewer(team_role: str) -> None:
    """Viewer org role caps the effective team role to viewer."""
    assert get_effective_team_role("viewer", team_role) == "viewer"


@settings(
    max_examples=100,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    deadline=None,
)
@given(st.text(min_size=1, max_size=30))
def test_unknown_roles_fall_back_to_viewer(role: str) -> None:
    """Unknown roles are denied by default — they map to viewer."""
    assume(role not in ORG_ROLE_HIERARCHY)
    assume(role not in TEAM_ROLE_HIERARCHY)
    assert org_role_level(role) == -1
    assert team_role_level(role) == -1
    assert get_effective_team_role(role, "runner") == "viewer"
    assert get_effective_team_role("admin", role) == "viewer"


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(
    org_role=st.sampled_from(sorted(ORG_ROLE_HIERARCHY)),
    team_role=st.sampled_from(sorted(TEAM_ROLE_HIERARCHY)),
)
def test_effective_team_role_level_is_min_of_org_and_team(org_role: str, team_role: str) -> None:
    """The effective team role never exceeds either the org or team level."""
    effective = get_effective_team_role(org_role, team_role)
    expected = min(ORG_ROLE_HIERARCHY[org_role], TEAM_ROLE_HIERARCHY[team_role])
    assert TEAM_ROLE_HIERARCHY[effective] == expected


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(st.text(min_size=1, max_size=20))
def test_unknown_roles_degrade_to_viewer(role_name: str) -> None:
    """Unrecognised org or team roles must degrade to ``viewer``."""
    assume(role_name not in ORG_ROLE_HIERARCHY and role_name not in TEAM_ROLE_HIERARCHY)
    assert get_effective_team_role(role_name, "viewer") == "viewer"
    assert get_effective_team_role("viewer", role_name) == "viewer"
    assert get_effective_team_role(role_name, role_name) == "viewer"


def test_org_role_hierarchy_is_contiguous_total_order() -> None:
    levels = sorted(ORG_ROLE_HIERARCHY.values())
    assert levels == list(range(len(levels)))


def test_team_role_hierarchy_is_contiguous_total_order() -> None:
    levels = sorted(TEAM_ROLE_HIERARCHY.values())
    assert levels == list(range(len(levels)))


# ── RLS: tenant filter injection invariant ─────────────────────────────────


@settings(
    max_examples=150,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(
    org_id=st.uuids() | st.none(),
    kind=st.sampled_from(("select", "update", "delete", "insert")),
    entities=st.lists(st.sampled_from(_ENTITY_POOL), min_size=0, max_size=5),
)
def test_tenant_filter_injection_invariant(
    org_id: uuid.UUID | None,
    kind: str,
    entities: list,
) -> None:
    """A tenant predicate is injected iff an org context exists AND an
    org-scoped entity is touched by a SELECT/UPDATE/DELETE."""
    state = _make_state(org_id=org_id, kind=kind, entities=entities)
    org_scoped_count = sum(1 for e in entities if _is_org_scoped(e))
    expect_injection = org_id is not None and kind in _INJECTABLE_KINDS and org_scoped_count > 0

    _inject_tenant_filter(state)

    if expect_injection:
        assert state.statement.where.call_count == org_scoped_count, f"expected {org_scoped_count} tenant predicate(s) for kind={kind} entities={entities!r}, got {state.statement.where.call_count}"
        predicate = state.statement.where.call_args[0][0]
        assert predicate.left.name == "organisation_id"
        assert predicate.right.value == org_id
    else:
        assert state.statement.where.call_count == 0, f"unexpected tenant injection for org_id={org_id} kind={kind} entities={entities!r}"


def test_no_org_context_never_injects() -> None:
    """Explicit guard for the deny-by-default baseline: without an org in
    ``session.info`` no tenant predicate may ever be injected."""
    for kind in ("select", "update", "delete", "insert"):
        state = _make_state(org_id=None, kind=kind, entities=[_ORG_SCOPED_ENTITY])
        _inject_tenant_filter(state)
        assert state.statement.where.call_count == 0, f"injected without org context for kind={kind}"


# ── RLS: the UPDATE/DELETE arm runs on the REAL ORMExecuteState ────────────
# FAR-3142: the old guard keyed off ``all_mapper_classes``, an attribute
# SQLAlchemy 2.1 never exposes, so the UPDATE/DELETE arm was dead and its unit
# test fabricated the missing attribute. These tests drive the real class and
# assert on the SQL that actually reached the driver.


def test_orm_execute_state_exposes_all_mappers_not_the_fabricated_name() -> None:
    """Pin the real API the tenant filter and the tripwire both read."""
    assert hasattr(ORMExecuteState, "all_mappers")
    assert hasattr(ORMExecuteState, "bind_mapper")
    assert not hasattr(ORMExecuteState, "all_mapper_classes"), "SQLAlchemy grew back the deleted attribute — re-audit the filter"


def _seed_two_orgs_and_capture(org_id: uuid.UUID) -> tuple[SASession, list[tuple[str, Any]]]:
    """A real SQLite session wired to the tenant filter, seeded with two orgs.

    Every emitted ``(SQL, bound parameters)`` pair is captured from
    ``before_cursor_execute`` so the assertions below run against the statement
    the driver actually received, never a mock call.
    """
    org_b = uuid.uuid4()
    engine = create_engine("sqlite://")
    _Base.metadata.create_all(engine)
    captured: list[tuple[str, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: Any,
        _context: object,
        _executemany: bool,
    ) -> None:
        captured.append((statement, parameters))

    session = SASession(engine)
    event.listen(session, "do_orm_execute", _inject_tenant_filter)
    session.add_all(
        [
            OrgScopedEntity(id=1, organisation_id=org_id),
            OrgScopedEntity(id=2, organisation_id=org_b),
        ]
    )
    session.commit()
    session.info["org_id"] = org_id
    return session, captured


def test_real_bulk_update_is_tenant_scoped() -> None:
    """A real bulk UPDATE under org A cannot touch org B's row (rowcount 0).

    Rows: id=1 → org A, id=2 → org B. The UPDATE targets id=2 while org A is the
    bound context, so the injected predicate must exclude it. The emitted SQL is
    also checked so this cannot pass because the statement was merely rejected
    for another reason.
    """
    org_a = uuid.uuid4()
    session, captured = _seed_two_orgs_and_capture(org_a)
    captured.clear()

    result = session.execute(update(OrgScopedEntity).where(OrgScopedEntity.id == 2).values(id=2))

    assert result.rowcount == 0, "bulk UPDATE under org A mutated org B's row"
    statements = [stmt for stmt, _params in captured]
    assert any("organisation_id" in stmt for stmt in statements), statements
    assert any(org_a.hex in str(params) for _stmt, params in captured), captured


def test_real_bulk_delete_is_tenant_scoped() -> None:
    """A real bulk DELETE under org A cannot touch org B's row (rowcount 0)."""
    org_a = uuid.uuid4()
    session, captured = _seed_two_orgs_and_capture(org_a)
    captured.clear()

    result = session.execute(delete(OrgScopedEntity).where(OrgScopedEntity.id == 2))

    assert result.rowcount == 0, "bulk DELETE under org A removed org B's row"
    statements = [stmt for stmt, _params in captured]
    assert any("organisation_id" in stmt for stmt in statements), statements
    assert any(org_a.hex in str(params) for _stmt, params in captured), captured


# ── RLS: the third arm scopes a bare count(*) (FAR-3178) ────────────────────
# The two arms above anchor on a column entity / mapper; a bare
# ``select(func.count()).select_from(Model)`` exposes neither. The third arm
# recovers the outer FROM tables and scopes each org-scoped one. These tests drive
# REAL org-scoped models through the real listener and inspect the SQL the driver
# actually received (``organisation_id = `` is the WHERE predicate form; the bare
# ``organisation_id`` also appears in a column projection, so the marker is exact).


def _real_model_capture(tables: list[Any]) -> tuple[SASession, list[tuple[str, Any]]]:
    """A real SQLite session over REAL org-scoped models, capturing emitted SQL."""
    engine = create_engine("sqlite://")
    RealBase.metadata.create_all(engine, tables=list(tables))
    captured: list[tuple[str, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: Any,
        _context: object,
        _executemany: bool,
    ) -> None:
        captured.append((statement, parameters))

    session = SASession(engine)
    event.listen(session, "do_orm_execute", _inject_tenant_filter)
    return session, captured


def test_bare_count_star_emits_exactly_one_org_predicate() -> None:
    """A bare count gains exactly one org predicate, bound to the caller's org."""
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    session, captured = _real_model_capture([Team.__table__])
    session.add_all(
        [
            Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4()),
            Team(id=uuid.uuid4(), organisation_id=org_b, name="b", account_id=uuid.uuid4()),
        ]
    )
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    count = session.execute(select(func.count()).select_from(Team)).scalar_one()

    sql = captured[-1][0]
    assert count == 1, f"bare count(*) leaked a foreign org: {count}"
    assert sql.count("organisation_id = ") == 1, f"expected exactly one org predicate, got: {sql}"
    assert org_a.hex in str(captured[-1][1]), captured


def test_join_count_emits_one_org_predicate_per_scoped_table() -> None:
    """A join of two org-scoped tables gains exactly one predicate per table."""
    org_a = uuid.uuid4()
    session, captured = _real_model_capture([Team.__table__, TeamMembership.__table__])
    team_a = Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4())
    session.add(team_a)
    session.add(TeamMembership(id=uuid.uuid4(), organisation_id=org_a, team_id=team_a.id, account_id=uuid.uuid4()))
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    session.execute(select(func.count()).select_from(TeamMembership).join(Team, TeamMembership.team_id == Team.id))

    sql = captured[-1][0]
    assert sql.count("organisation_id = ") == 2, f"expected one predicate per scoped table, got: {sql}"
    assert "team_memberships.organisation_id = " in sql, sql
    assert "teams.organisation_id = " in sql, sql


def test_subquery_count_is_not_wrongly_scoped() -> None:
    """A table only inside a subquery is skipped, never scoped at the outer level."""
    org_a = uuid.uuid4()
    session, captured = _real_model_capture([Team.__table__])
    session.add(Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4()))
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    count = session.execute(select(func.count()).select_from(select(Team.id).subquery())).scalar_one()

    sql = captured[-1][0]
    assert count == 1, f"subquery count should return its own row, got {count}"
    assert "organisation_id" not in sql, f"a nested table must not be scoped at the outer level: {sql}"


def test_compound_select_is_left_unchanged_not_raised() -> None:
    """A compound (UNION) select is left unchanged, never raising.

    ``CompoundSelect`` is a ``SelectBase`` but not a ``Select``: it exposes no
    single outer FROM and has no ``get_final_froms``/``where``. The third arm must
    return it unchanged (unscoped), which is what the shape did before FAR-3178.
    Guarding on ``SelectBase`` instead raised
    ``AttributeError: 'CompoundSelect' object has no attribute 'get_final_froms'``.
    """
    org_a = uuid.uuid4()
    session, captured = _real_model_capture([Team.__table__])
    session.add_all(
        [
            Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4()),
            Team(id=uuid.uuid4(), organisation_id=uuid.uuid4(), name="b", account_id=uuid.uuid4()),
        ]
    )
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    stmt = select(func.count()).select_from(Team).union(select(func.count()).select_from(Team))
    rows = session.execute(stmt).scalars().all()

    sql = captured[-1][0]
    assert rows == [2], f"a compound select must execute unscoped over both orgs, got {rows}"
    assert "organisation_id = " not in sql, f"a compound select must be left unchanged: {sql}"


def test_compound_select_passed_directly_is_returned_by_identity() -> None:
    """``_inject_from_from_tables`` returns a compound select unchanged (by identity),
    the same signal the caller uses to detect that nothing was scoped."""
    stmt = select(func.count()).select_from(Team).union(select(func.count()).select_from(Team))

    scoped = _inject_from_from_tables(stmt, uuid.uuid4())

    assert scoped is stmt


def test_entity_select_is_not_double_injected_by_the_third_arm() -> None:
    """When the column-description arm already scoped, the third arm adds nothing."""
    org_a = uuid.uuid4()
    session, captured = _real_model_capture([Team.__table__])
    session.add(Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4()))
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    session.execute(select(Team))

    sql = captured[-1][0]
    assert sql.count("organisation_id = ") == 1, f"entity SELECT was double-injected: {sql}"


def test_bare_count_star_with_no_org_context_emits_no_predicate() -> None:
    """With no org bound the third arm injects nothing (deny-by-default no-context)."""
    session, captured = _real_model_capture([Team.__table__])
    session.add(Team(id=uuid.uuid4(), organisation_id=uuid.uuid4(), name="a", account_id=uuid.uuid4()))
    session.commit()
    captured.clear()

    session.execute(select(func.count()).select_from(Team))

    sql = captured[-1][0]
    assert "organisation_id" not in sql, f"no org context must not inject: {sql}"


def test_join_with_unmapped_org_column_table_scopes_only_the_mapped_table() -> None:
    """A raw table that merely HAS an ``organisation_id`` column but is not a mapped
    org-scoped model is skipped — and hitting it must not abort the walk before a
    later scoped table is reached.

    This pins both guards in the outer-FROM walk: membership is keyed on the
    org-scoped model set (a raw tenant-shaped table is not one), and a skipped
    element continues to the next table rather than stopping. The raw table is
    first in the join's FROM, so a walk that skipped-by-breaking would leave the
    mapped table unscoped and leak a foreign org.
    """
    org_a = uuid.uuid4()
    engine = create_engine("sqlite://")
    RealBase.metadata.create_all(engine, tables=[Team.__table__])
    probe = Table(
        "probe_unmapped_tenant",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("organisation_id", Integer, nullable=False),
    )
    probe.create(engine)
    captured: list[tuple[str, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: Any,
        _context: object,
        _executemany: bool,
    ) -> None:
        captured.append((statement, parameters))

    session = SASession(engine)
    event.listen(session, "do_orm_execute", _inject_tenant_filter)
    session.add(Team(id=uuid.uuid4(), organisation_id=org_a, name="a", account_id=uuid.uuid4()))
    session.commit()
    session.info["org_id"] = org_a
    captured.clear()

    session.execute(select(func.count()).select_from(probe).join(Team, probe.c.id == Team.id))

    sql = captured[-1][0]
    assert sql.count("organisation_id = ") == 1, f"expected the mapped table scoped exactly once, got: {sql}"
    assert "teams.organisation_id = " in sql, sql
    assert "probe_unmapped_tenant.organisation_id" not in sql, f"an unmapped raw table must not be scoped: {sql}"


def test_repeated_org_scoped_table_gains_one_predicate() -> None:
    """A table referenced twice in the outer FROM is scoped exactly once.

    The outer-FROM walk keys its dedup on the table NAME, so a self-join (the same
    org-scoped table supplied twice) must yield one predicate, not one per
    reference. The ON clause is a deliberate no-condition placeholder (``true()``):
    the assertion inspects the compiled FROM shape, not an executable statement, so
    an unaliased self-join — which is not valid to run on every backend — still
    exercises exactly "one predicate per distinct table name", the contract under
    test.
    """
    org_a = uuid.uuid4()
    stmt = select(func.count()).select_from(Team).join(Team, true())

    scoped = _inject_from_from_tables(stmt, org_a)

    sql = str(scoped)
    assert sql.count("organisation_id = ") == 1, f"a repeated table must gain exactly one predicate: {sql}"


def test_org_scoped_table_names_skips_a_mapper_whose_local_table_is_not_a_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mapped class whose ``local_table`` is not a ``Table`` contributes no name.

    ``_org_scoped_table_names`` collects a name only when the mapper's
    ``local_table`` is a real ``Table``. A class can be mapped imperatively against
    a non-table selectable (here a ``Subquery``), so that false arm must skip the
    mapper rather than add a bogus name or raise. The throwaway registry keeps the
    process-wide ``Base.registry`` unpolluted — it is swapped in only for the call.
    The two pre-assertions prove the mapper clears the ``organisation_id`` guard, so
    the skip is caused by the table-type check under test, not by an earlier one.
    """
    local_registry = registry()

    class _SubqueryMapped:
        pass

    subquery = select(Team.__table__.c.id, Team.__table__.c.organisation_id).subquery()
    local_registry.map_imperatively(
        _SubqueryMapped,
        subquery,
        properties={"organisation_id": subquery.c.organisation_id},
    )
    mapper = next(iter(local_registry.mappers))
    assert "organisation_id" in {attr.key for attr in mapper.column_attrs}
    assert not isinstance(mapper.local_table, Table)

    monkeypatch.setattr(RealBase, "registry", local_registry)

    assert not _org_scoped_table_names()


def test_unscoped_outer_from_table_returns_the_statement_unchanged() -> None:
    """A mapped table with no ``organisation_id`` is skipped and the statement is
    returned by identity, which is how the caller detects that nothing was scoped."""
    stmt = select(func.count()).select_from(NonOrgEntity)

    scoped = _inject_from_from_tables(stmt, uuid.uuid4())

    assert scoped is stmt
    assert "organisation_id" not in str(scoped)


# ── RLS: tenant scoping is org-aware ───────────────────────────────────────


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(_org_id())
async def test_set_rls_org_generic_backend_scopes_session(org_id: uuid.UUID) -> None:
    """On generic backends, RLS stores the org in session.info for the tenant filter."""
    session = _make_session(dialect="sqlite")

    await set_rls_org(session, org_id)

    assert session.info["org_id"] == org_id
    session.execute.assert_not_awaited()


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(_org_id())
async def test_set_rls_org_postgres_uses_set_config(org_id: uuid.UUID) -> None:
    """On Postgres, RLS sets the org via set_config with a bound parameter."""
    session = _make_session(dialect="postgresql")

    await set_rls_org(session, org_id)

    session.execute.assert_awaited_once()
    call_args = session.execute.await_args
    assert call_args is not None
    compiled = str(call_args.args[0].compile())
    assert "set_config" in compiled
    assert call_args.args[1]["oid"] == str(org_id)


@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow],
    deadline=None,
)
@given(_org_id())
async def test_set_rls_org_requires_active_transaction(org_id: uuid.UUID) -> None:
    """Deny-by-default: setting RLS outside a transaction raises instead of silently no-oping."""
    session = _make_session(in_tx=False)

    with pytest.raises(RuntimeError, match="requires an active transaction"):
        await set_rls_org(session, org_id)


async def test_set_rls_org_none_skips_scoping() -> None:
    """A None org (system context) must not inject tenant scoping."""
    session = _make_session(dialect="sqlite")

    await set_rls_org(session, None)

    assert not session.info
    session.execute.assert_not_awaited()


async def test_set_rls_org_none_is_noop() -> None:
    """``set_rls_org(None)`` (system admin, no org claim) must not touch the
    session — no ``set_config`` call and no ``session.info`` scoping."""
    session = MagicMock()
    session.info = {}
    session.in_transaction.return_value = True
    bind = MagicMock()
    bind.dialect.name = "postgresql"
    session.get_bind = _async_returning(bind)

    await set_rls_org(session, None)

    session.execute.assert_not_called()
    assert "org_id" not in session.info


def _async_returning(value: object):
    async def _get() -> object:
        return value

    return _get
