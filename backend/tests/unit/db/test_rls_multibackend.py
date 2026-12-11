"""Unit tests for db/rls.py multi-backend behavior — set_rls_org, _inject_tenant_filter."""

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import Column, Uuid
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.rls import (
    _inject_from_mapper_classes,
    _inject_tenant_filter,
    _operation_label,
    set_rls_org,
    set_rls_user_context,
)

_TENANT_KEY = "org_id"
_TENANT_COLUMN = "organisation_id"
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_ORG_ROLE = "admin"


class EntityWithOrg:
    organisation_id = None
    id = None


class AnotherEntityWithOrg:
    organisation_id = None
    id = None


class EntityWithoutOrg:
    id = None


class EntityWithOrgColumn:
    """Entity exposing a REAL ``organisation_id`` column rather than ``None``.

    A real column makes the injected predicate a SQLAlchemy expression whose
    bound value can be read back, so a test can pin the org the tenant
    predicate is scoped to. (A plain ``None`` class attribute is compared in
    Python and yields no inspectable bind.)
    """

    organisation_id = Column("organisation_id", Uuid)


class _WhereRecorder:
    """Statement double recording each predicate passed to ``.where()``."""

    def __init__(self) -> None:
        self.predicates: list[Any] = []

    def where(self, predicate: Any) -> "_WhereRecorder":
        self.predicates.append(predicate)
        return self


def _make_session(*, in_tx: bool = True, dialect: str = "postgresql", org_id: uuid.UUID | None = None) -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    session.in_transaction.return_value = in_tx
    session.execute = AsyncMock()

    bind = MagicMock()
    bind.dialect.name = dialect

    async def _get_bind() -> MagicMock:
        return bind

    session.get_bind = _get_bind
    session.info = {}
    if org_id is not None:
        session.info[_TENANT_KEY] = org_id
    return session


def _make_execute_state(
    *,
    org_id: uuid.UUID | None = _ORG_ID,
    is_select: bool = True,
    column_descriptions: list[dict] | None = None,
    all_mappers: list | None = None,
) -> MagicMock:
    state = MagicMock()
    state.session.info = {_TENANT_KEY: org_id} if org_id else {}
    state.is_select = is_select
    state.is_update = False
    state.is_delete = False
    state.statement = MagicMock()
    if column_descriptions is not None:
        state.statement.column_descriptions = column_descriptions
    # ``all_mappers`` is the real SQLAlchemy 2.1 attribute the filter reads for
    # UPDATE/DELETE; always expose it (a real state always carries it) so the
    # double cannot pass by fabricating the deleted ``all_mapper_classes``.
    state.all_mappers = [] if all_mappers is None else all_mappers
    return state


class TestSetRlsOrgMultiBackend:
    """Verify set_rls_org dispatches correctly for postgres vs generic backends."""

    async def test_postgres_calls_set_config(self) -> None:
        session = _make_session(dialect="postgresql")
        await set_rls_org(session, _ORG_ID)
        session.execute.assert_awaited_once()
        call_text = str(session.execute.await_args[0][0].compile())
        assert "set_config" in call_text
        assert "app.organisation_id" in call_text

    async def test_generic_stores_in_session_info(self) -> None:
        session = _make_session(dialect="sqlite")
        await set_rls_org(session, _ORG_ID)
        session.execute.assert_not_called()
        assert session.info[_TENANT_KEY] == _ORG_ID

    async def test_raises_without_active_transaction(self) -> None:
        session = _make_session(in_tx=False)
        with pytest.raises(RuntimeError, match="requires an active transaction"):
            await set_rls_org(session, _ORG_ID)

    async def test_normalizes_postgresql_dialect_to_postgres(self) -> None:
        session = _make_session(dialect="postgresql")
        await set_rls_org(session, _ORG_ID)
        session.execute.assert_awaited_once()


class TestInjectTenantFilter:
    """Verify _inject_tenant_filter adds WHERE clauses for all backends."""

    def test_select_single_entity_injects_where(self) -> None:
        state = _make_execute_state(
            column_descriptions=[{"entity": EntityWithOrg}],
        )
        original_where = state.statement.where

        _inject_tenant_filter(state)

        original_where.assert_called_once()
        assert state.statement is original_where.return_value

    def test_select_skips_when_no_org_id_in_session(self) -> None:
        state = _make_execute_state(org_id=None, column_descriptions=[{"entity": EntityWithOrg}])

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()

    def test_select_skips_non_select_update_delete(self) -> None:
        state = _make_execute_state(
            is_select=False,
            column_descriptions=[{"entity": EntityWithOrg}],
        )
        state.is_insert = True

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()

    def test_select_skips_entities_without_org_column(self) -> None:
        state = _make_execute_state(
            column_descriptions=[{"entity": EntityWithoutOrg}],
        )

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()

    def test_select_skips_none_and_object_entities(self) -> None:
        state = _make_execute_state(
            column_descriptions=[
                {"entity": None},
                {"entity": object},
            ],
        )

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()

    def test_join_query_injects_for_all_org_entities(self) -> None:
        state = _make_execute_state(
            column_descriptions=[
                {"entity": EntityWithOrg},
                {"entity": AnotherEntityWithOrg},
                {"entity": EntityWithoutOrg},
            ],
        )
        original_where = state.statement.where

        _inject_tenant_filter(state)

        original_where.assert_called_once()
        original_where.return_value.where.assert_called_once()

    def test_dml_uses_all_mappers(self) -> None:
        mapper1 = MagicMock()
        mapper1.class_ = EntityWithOrg
        mapper2 = MagicMock()
        mapper2.class_ = EntityWithoutOrg
        state = _make_execute_state(
            is_select=False,
            all_mappers=[mapper1, mapper2],
        )
        state.is_update = True
        original_where = state.statement.where

        _inject_tenant_filter(state)

        original_where.assert_called_once()

    def test_dml_skips_when_mapper_has_no_org_column(self) -> None:
        mapper = MagicMock()
        mapper.class_ = EntityWithoutOrg
        state = _make_execute_state(
            is_select=False,
            all_mappers=[mapper],
        )
        state.is_delete = True

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()

    def test_operation_label_covers_update_and_delete_kinds(self) -> None:
        update_state = _make_execute_state(is_select=False)
        update_state.is_update = True
        delete_state = _make_execute_state(is_select=False)

        assert _operation_label(update_state) == "update/delete"
        assert _operation_label(delete_state) == "delete"

    def test_missing_org_context_for_insert_is_silent(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="farna.db.rls")
        state = _make_execute_state(org_id=None, is_select=False)
        state.is_insert = True

        _inject_tenant_filter(state)

        state.statement.where.assert_not_called()
        assert not caplog.records

    def test_statement_without_column_descriptions_and_no_mappers_is_untouched(self) -> None:
        state = _make_execute_state(all_mappers=[])
        statement = MagicMock(spec=object)
        state.statement = statement

        _inject_tenant_filter(state)

        assert state.statement is statement


class TestMapperArmPinsTheTenantScope:
    """FAR-3142 mutation gate: pin the DML arm's observable contract.

    ``_inject_from_mapper_classes`` reports whether it applied a predicate and
    binds it to the caller's org; ``_inject_tenant_filter`` must write that
    scoped statement back. A surviving mutant in any of those would let the
    tenant filter report success while leaving a bulk UPDATE/DELETE unscoped,
    so each assertion below is on the statement the driver would receive.
    """

    def test_helper_reports_no_injection_when_there_are_no_mappers(self) -> None:
        state = SimpleNamespace(all_mappers=[])
        stmt = _WhereRecorder()

        returned_stmt, injected = _inject_from_mapper_classes(stmt, state, _ORG_ID)

        assert returned_stmt is stmt
        assert injected is False
        assert not stmt.predicates

    def test_helper_reports_no_injection_when_the_class_is_not_org_scoped(self) -> None:
        mapper = MagicMock()
        mapper.class_ = EntityWithoutOrg
        state = SimpleNamespace(all_mappers=[mapper])
        stmt = _WhereRecorder()

        _, injected = _inject_from_mapper_classes(stmt, state, _ORG_ID)

        assert injected is False
        assert not stmt.predicates

    def test_helper_binds_the_callers_org_id(self) -> None:
        mapper = MagicMock()
        mapper.class_ = EntityWithOrgColumn
        state = SimpleNamespace(all_mappers=[mapper])
        stmt = _WhereRecorder()

        _, injected = _inject_from_mapper_classes(stmt, state, _ORG_ID)

        assert injected is True
        assert len(stmt.predicates) == 1
        bound = getattr(stmt.predicates[0].right, "value", None)
        assert bound == _ORG_ID

    def test_bulk_update_writes_the_org_scoped_statement_back(self) -> None:
        mapper = MagicMock()
        mapper.class_ = EntityWithOrgColumn
        state = _make_execute_state(is_select=False, all_mappers=[mapper])
        state.is_update = True
        original_where = state.statement.where
        filtered = MagicMock()
        original_where.return_value = filtered

        _inject_tenant_filter(state)

        assert state.statement is filtered
        assert original_where.call_count == 1
        bound = getattr(original_where.call_args[0][0].right, "value", None)
        assert bound == _ORG_ID

    def test_select_binds_the_callers_org_id(self) -> None:
        state = _make_execute_state(column_descriptions=[{"entity": EntityWithOrgColumn}])
        original_where = state.statement.where

        _inject_tenant_filter(state)

        assert original_where.call_count == 1
        bound = getattr(original_where.call_args[0][0].right, "value", None)
        assert bound == _ORG_ID


class TestSetRlsUserContextMultiBackend:
    """Verify set_rls_user_context dispatches correctly for postgres vs generic backends."""

    async def test_postgres_calls_set_config_for_user_and_role(self) -> None:
        session = _make_session(dialect="postgresql")
        user_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
        org_role = "admin"

        await set_rls_user_context(session, user_id, org_role)

        assert session.execute.await_count == 2
        first_call = session.execute.await_args_list[0]
        compiled_1 = first_call[0][0].compile()
        assert "set_config" in str(compiled_1)
        assert "app.user_id" in str(compiled_1)
        assert first_call[0][1]["uid"] == str(_USER_ID)

        second_call = session.execute.await_args_list[1]
        compiled_2 = second_call[0][0].compile()
        assert "set_config" in str(compiled_2)
        assert "app.org_role" in str(compiled_2)
        assert second_call[0][1]["role"] == _ORG_ROLE

    async def test_generic_stores_in_session_info(self) -> None:
        session = _make_session(dialect="sqlite")
        user_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
        org_role = "admin"

        await set_rls_user_context(session, user_id, org_role)

        session.execute.assert_not_called()
        assert session.info["user_id"] == user_id
        assert session.info["org_role"] == org_role

    async def test_raises_without_active_transaction(self) -> None:
        session = _make_session(in_tx=False)
        user_id = uuid.UUID("00000000-0000-0000-0000-000000000004")
        org_role = "admin"

        with pytest.raises(RuntimeError, match="requires an active transaction"):
            await set_rls_user_context(session, user_id, org_role)

    async def test_generic_resets_on_new_session(self) -> None:
        """Verify session.info is scoped to a single session — no cross-session leak."""
        session1 = _make_session(dialect="sqlite")
        session2 = _make_session(dialect="sqlite")
        user_id = uuid.UUID("00000000-0000-0000-0000-000000000005")
        org_role = "admin"

        await set_rls_user_context(session1, user_id, org_role)

        assert session1.info["user_id"] == user_id
        assert session2.info.get("user_id") is None
        assert session2.info.get("org_role") is None
