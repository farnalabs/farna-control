"""Activity-report route principal-context wiring."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from farna.api.routes import activity_reports as route
from farna.auth.jwt import TenantPrincipal

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000201")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000202")
_NEXT_SEND = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="activity-reader",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="operator",
        via_api_key=True,
        key_scope="org",
        team_id=None,
    )


def _session() -> MagicMock:
    session = MagicMock()
    begin = MagicMock()
    begin.__aenter__ = AsyncMock(return_value=None)
    begin.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = begin
    return session


def _schedule_row(*, report_type: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-000000000203"),
        name="weekly report",
        report_type=report_type,
        cron_expression="0 9 * * 1",
        next_send_at=_NEXT_SEND,
        active=True,
    )


async def test_get_activity_report_binds_the_principal_context() -> None:
    session = _session()
    principal = _principal()
    report = {"report": "{}"}
    with (
        patch.object(route, "set_rls_org", new=AsyncMock()) as set_org,
        patch.object(route, "set_rls_user_context", new=AsyncMock()) as set_user,
        patch.object(route, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
        patch.object(route, "generate_activity_report", new=AsyncMock(return_value=report)),
    ):
        result = await route.get_activity_report(
            date_from=None,
            date_to=None,
            format="json",
            principal=principal,
            session=session,
        )

    assert result == report
    set_org.assert_awaited_once_with(session, _ORG_ID)
    set_user.assert_awaited_once_with(session, _ACCOUNT_ID, "operator")
    apply_scope.assert_awaited_once_with(session, principal)


async def test_create_digest_schedule_binds_the_principal_context() -> None:
    session = _session()
    principal = _principal()
    request = route.ActivityReportScheduleRequest(
        name="weekly report",
        cron_expression="0 9 * * 1",
        format="digest",
        recipients=["ops@example.com"],
    )
    row = _schedule_row(report_type="digest")
    with (
        patch.object(route, "compute_next_send", return_value=_NEXT_SEND),
        patch.object(route, "set_rls_org", new=AsyncMock()) as set_org,
        patch.object(route, "set_rls_user_context", new=AsyncMock()) as set_user,
        patch.object(route, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
        patch.object(route, "create_weekly_digest_scheduled_report", new=AsyncMock(return_value=row)),
    ):
        response = await route.create_activity_report_schedule(request=request, principal=principal, session=session)

    assert response.id == str(row.id)
    set_org.assert_awaited_once_with(session, _ORG_ID)
    set_user.assert_awaited_once_with(session, _ACCOUNT_ID, "operator")
    apply_scope.assert_awaited_once_with(session, principal)


async def test_create_activity_schedule_binds_the_principal_context() -> None:
    session = _session()
    principal = _principal()
    request = route.ActivityReportScheduleRequest(
        name="weekly report",
        cron_expression="0 9 * * 1",
        format="json",
        recipients=["ops@example.com"],
    )
    row = _schedule_row(report_type="activity")
    with (
        patch.object(route, "compute_next_send", return_value=_NEXT_SEND),
        patch.object(route, "set_rls_org", new=AsyncMock()) as set_org,
        patch.object(route, "set_rls_user_context", new=AsyncMock()) as set_user,
        patch.object(route, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
        patch.object(route, "create_activity_scheduled_report", new=AsyncMock(return_value=row)),
    ):
        response = await route.create_activity_report_schedule(request=request, principal=principal, session=session)

    assert response.id == str(row.id)
    set_org.assert_awaited_once_with(session, _ORG_ID)
    set_user.assert_awaited_once_with(session, _ACCOUNT_ID, "operator")
    apply_scope.assert_awaited_once_with(session, principal)
