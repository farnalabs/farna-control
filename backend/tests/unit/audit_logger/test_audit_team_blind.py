"""ADR 070: the audit-event listing is TEAM-BLIND under a caller's team GUC.

``list_audit_events`` is an org-wide read: a caller carrying a team-scoped RLS
context must still see the whole organisation's audit trail. It wraps its reads
in :func:`farna.db.crud.team_scope.team_blind_org_scope`, which on Postgres
sets ``app.execution_context = 'true'`` (transaction-local) around the read and
restores the caller's GUCs on exit. These tests drive a Postgres-dialect session
double so the widen/restore statements are observable without a database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from farna.core.audit_logger import list_audit_events
from farna.db.crud.team_scope import TeamBlindScopeOrgMismatchError

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_EVENT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000e1")
_FOREIGN_ORG = uuid.UUID("00000000-0000-0000-0000-000000000002")

_READ_GUCS = "current_setting('app.organisation_id', true), current_setting('app.execution_context', true)"
_WIDEN = "set_config('app.organisation_id', :oid, true), set_config('app.execution_context', 'true', true)"
_RESTORE = "set_config('app.organisation_id', :oid, true), set_config('app.execution_context', :exec_ctx, true)"


def _event() -> SimpleNamespace:
    return SimpleNamespace(
        id=_EVENT_ID,
        event_type="pipeline_created",
        account_id=None,
        resource_type=None,
        resource_id=None,
        payload_json={},
        request_id=None,
        previous_hash=None,
        created_at=datetime(2026, 1, 15, tzinfo=UTC),
    )


class _PostgresSessionDouble:
    """A postgres-dialect session double serving the GUC + audit reads."""

    def __init__(self, *, gucs: tuple[object, object], total: int = 1, rows: list[Any] | None = None) -> None:
        self._gucs = gucs
        self._total = total
        self._rows = rows if rows is not None else [_event()]
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        self.get_bind = MagicMock(return_value=bind)

    async def execute(self, stmt: object, params: dict[str, Any] | None = None) -> MagicMock:
        sql = str(stmt)
        self.calls.append((sql, params))
        result = MagicMock()
        if _READ_GUCS in sql:
            result.one.return_value = self._gucs
        elif _WIDEN in sql or _RESTORE in sql:
            result.one.return_value = ("", "")
        elif "count(" in sql:
            result.scalar.return_value = self._total
        else:
            result.scalars.return_value = list(self._rows)
        return result


async def test_list_audit_events_widens_the_team_clause_and_restores_it() -> None:
    session = _PostgresSessionDouble(gucs=(str(_ORG_ID), ""))

    result = await list_audit_events(session, _ORG_ID)

    assert result["total"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == str(_EVENT_ID)
    sqls = [sql for sql, _params in session.calls]
    assert len(sqls) == 5, sqls
    assert _WIDEN in sqls[1], "the team clause must be widened before the reads"
    assert "count(" in sqls[2], "the count read must run inside the widened scope"
    assert _RESTORE in sqls[4], "the caller's GUCs must be restored after the read"
    assert session.calls[1][1] == {"oid": str(_ORG_ID)}
    assert session.calls[4][1] == {"oid": str(_ORG_ID), "exec_ctx": ""}


async def test_list_audit_events_refuses_a_foreign_org_session_instead_of_widening() -> None:
    """The widen never adopts or overwrites the org — a mismatch is refused."""
    session = _PostgresSessionDouble(gucs=(str(_FOREIGN_ORG), ""))

    with pytest.raises(TeamBlindScopeOrgMismatchError):
        await list_audit_events(session, _ORG_ID)

    # Only the GUC read ran; no count/page read and no widen statement.
    sqls = [sql for sql, _params in session.calls]
    assert len(sqls) == 1, sqls
    assert _WIDEN not in sqls[0]
