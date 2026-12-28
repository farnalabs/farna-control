"""Unit tests for the shared permission-denial audit helpers (FAR-366)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core import audit_coverage, audit_denials
from farna.core.audit_denials import (
    PERMISSION_DENIED_EVENT,
    append_permission_denied_fresh,
    append_permission_denied_with_session,
    permission_denied_payload,
)

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
_RESOURCE_ID = uuid.UUID("00000000-0000-0000-0000-000000000012")
_LOG_KEY = "audit_denials.permission_denied.append_failed"


def _async_session_double() -> MagicMock:
    """An AsyncSession-shaped double whose ``begin()`` is an async context manager."""
    session = MagicMock(spec=AsyncSession)
    begin_ctx = MagicMock()
    begin_ctx.__aenter__ = AsyncMock(return_value=None)
    begin_ctx.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_ctx)
    return session


def _fake_audit_session(session: MagicMock) -> Callable[[], AsyncGenerator[AsyncSession, None]]:
    async def _gen() -> AsyncGenerator[AsyncSession, None]:
        yield session

    return _gen


def _patch_helpers(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    set_org = AsyncMock()
    set_user = AsyncMock()
    append = AsyncMock()
    monkeypatch.setattr(audit_denials, "set_rls_org", set_org)
    monkeypatch.setattr(audit_denials, "set_rls_user_context", set_user)
    monkeypatch.setattr(audit_denials, "append_audit_event", append)
    return set_org, set_user, append


class TestPermissionDeniedPayload:
    def test_minimal_payload_omits_optional_fields(self) -> None:
        payload = permission_denied_payload(
            permission="pipeline.read",
            required_role="admin",
            actual_role="viewer",
            surface="rest",
        )
        assert payload["permission"] == "pipeline.read"
        assert payload["required_role"] == "admin"
        assert payload["actual_role"] == "viewer"
        assert payload["surface"] == "rest"
        assert payload["resource_id"] is None
        assert "detail" not in payload
        assert "tool" not in payload
        assert "method" not in payload
        assert "path" not in payload

    def test_full_payload_includes_optional_fields_and_stringifies_resource(self) -> None:
        payload = permission_denied_payload(
            permission="pipeline.read",
            required_role="admin",
            actual_role="viewer",
            surface="mcp",
            detail="denied by policy",
            tool="get_pipeline",
            method="GET",
            path="/api/v1/pipelines/abc",
            resource_id=_RESOURCE_ID,
        )
        assert payload == {
            "permission": "pipeline.read",
            "required_role": "admin",
            "actual_role": "viewer",
            "surface": "mcp",
            "resource_id": str(_RESOURCE_ID),
            "detail": "denied by policy",
            "tool": "get_pipeline",
            "method": "GET",
            "path": "/api/v1/pipelines/abc",
        }


class TestAppendPermissionDeniedWithSession:
    async def test_skips_non_async_session(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        _set_org, _set_user, append = _patch_helpers(monkeypatch)
        with caplog.at_level(logging.DEBUG, logger="farna.core.audit_denials"):
            await append_permission_denied_with_session(
                object(),  # type: ignore[arg-type]
                org_id=_ORG_ID,
                actor_user_id=None,
                org_role=None,
                payload={"permission": "pipeline.read"},
                resource_id=None,
            )
        append.assert_not_awaited()
        messages = [record.getMessage() for record in caplog.records]
        assert "audit_denials.permission_denied.skipped_non_session" in messages

    async def test_appends_event_with_actor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_org, set_user, append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        payload = {"permission": "pipeline.read", "surface": "rest"}
        await append_permission_denied_with_session(
            session,
            org_id=_ORG_ID,
            actor_user_id=_USER_ID,
            org_role="admin",
            payload=payload,
            resource_id=_RESOURCE_ID,
        )
        session.begin.assert_called_once_with()
        set_org.assert_awaited_once_with(session, _ORG_ID)
        set_user.assert_awaited_once_with(session, _USER_ID, "admin")
        append.assert_awaited_once_with(
            session,
            org_id=_ORG_ID,
            event_type=PERMISSION_DENIED_EVENT,
            actor_user_id=_USER_ID,
            resource_type="authorization",
            resource_id=_RESOURCE_ID,
            payload_json=payload,
        )

    async def test_skips_user_context_without_actor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_org, set_user, append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        await append_permission_denied_with_session(
            session,
            org_id=_ORG_ID,
            actor_user_id=None,
            org_role=None,
            payload={"permission": "pipeline.read"},
            resource_id=None,
        )
        set_org.assert_awaited_once_with(session, _ORG_ID)
        set_user.assert_not_awaited()
        append.assert_awaited_once_with(
            session,
            org_id=_ORG_ID,
            event_type=PERMISSION_DENIED_EVENT,
            actor_user_id=None,
            resource_type="authorization",
            resource_id=None,
            payload_json={"permission": "pipeline.read"},
        )

    async def test_defaults_org_role_to_empty_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set_org, set_user, _append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        await append_permission_denied_with_session(
            session,
            org_id=_ORG_ID,
            actor_user_id=_USER_ID,
            org_role=None,
            payload={"permission": "pipeline.read"},
            resource_id=None,
        )
        set_user.assert_awaited_once_with(session, _USER_ID, "")

    async def test_reraises_cancelled_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set_org, _set_user, append = _patch_helpers(monkeypatch)
        monkeypatch.setattr(audit_denials, "set_rls_org", AsyncMock(side_effect=asyncio.CancelledError))
        session = _async_session_double()
        with pytest.raises(asyncio.CancelledError):
            await append_permission_denied_with_session(
                session,
                org_id=_ORG_ID,
                actor_user_id=_USER_ID,
                org_role="admin",
                payload={"permission": "pipeline.read"},
                resource_id=None,
            )
        append.assert_not_awaited()

    async def test_fails_open_and_logs_warning_on_error(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        _set_org, _set_user, append = _patch_helpers(monkeypatch)
        monkeypatch.setattr(audit_denials, "set_rls_org", AsyncMock(side_effect=RuntimeError("audit down")))
        session = _async_session_double()
        with caplog.at_level(logging.WARNING, logger="farna.core.audit_denials"):
            await append_permission_denied_with_session(
                session,
                org_id=_ORG_ID,
                actor_user_id=_USER_ID,
                org_role="admin",
                payload={"permission": "pipeline.read"},
                resource_id=None,
            )
        append.assert_not_awaited()
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.levelno == logging.WARNING
        assert record.getMessage() == _LOG_KEY
        assert record.org_id == str(_ORG_ID)  # type: ignore[attr-defined]
        assert record.permission == "pipeline.read"  # type: ignore[attr-defined]
        assert record.exc_info is not None


class TestAppendPermissionDeniedFresh:
    async def test_appends_event_with_actor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_org, set_user, append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        monkeypatch.setattr(audit_coverage, "audit_session", _fake_audit_session(session))
        payload = {"permission": "pipeline.read", "surface": "mcp"}
        await append_permission_denied_fresh(
            org_id=_ORG_ID,
            actor_user_id=_USER_ID,
            org_role="admin",
            payload=payload,
            resource_id=_RESOURCE_ID,
        )
        session.begin.assert_called_once_with()
        set_org.assert_awaited_once_with(session, _ORG_ID)
        set_user.assert_awaited_once_with(session, _USER_ID, "admin")
        append.assert_awaited_once_with(
            session,
            org_id=_ORG_ID,
            event_type=PERMISSION_DENIED_EVENT,
            actor_user_id=_USER_ID,
            resource_type="authorization",
            resource_id=_RESOURCE_ID,
            payload_json=payload,
        )

    async def test_skips_user_context_without_actor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_org, set_user, append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        monkeypatch.setattr(audit_coverage, "audit_session", _fake_audit_session(session))
        await append_permission_denied_fresh(
            org_id=_ORG_ID,
            actor_user_id=None,
            org_role=None,
            payload={"permission": "pipeline.read"},
            resource_id=None,
        )
        set_org.assert_awaited_once_with(session, _ORG_ID)
        set_user.assert_not_awaited()
        append.assert_awaited_once_with(
            session,
            org_id=_ORG_ID,
            event_type=PERMISSION_DENIED_EVENT,
            actor_user_id=None,
            resource_type="authorization",
            resource_id=None,
            payload_json={"permission": "pipeline.read"},
        )

    async def test_defaults_org_role_to_empty_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set_org, set_user, _append = _patch_helpers(monkeypatch)
        session = _async_session_double()
        monkeypatch.setattr(audit_coverage, "audit_session", _fake_audit_session(session))
        await append_permission_denied_fresh(
            org_id=_ORG_ID,
            actor_user_id=_USER_ID,
            org_role=None,
            payload={"permission": "pipeline.read"},
            resource_id=None,
        )
        set_user.assert_awaited_once_with(session, _USER_ID, "")

    async def test_reraises_cancelled_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set_org, _set_user, append = _patch_helpers(monkeypatch)
        monkeypatch.setattr(audit_denials, "set_rls_org", AsyncMock(side_effect=asyncio.CancelledError))
        session = _async_session_double()
        monkeypatch.setattr(audit_coverage, "audit_session", _fake_audit_session(session))
        with pytest.raises(asyncio.CancelledError):
            await append_permission_denied_fresh(
                org_id=_ORG_ID,
                actor_user_id=_USER_ID,
                org_role="admin",
                payload={"permission": "pipeline.read"},
                resource_id=None,
            )
        append.assert_not_awaited()

    async def test_fails_open_and_logs_warning_on_error(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        _set_org, _set_user, append = _patch_helpers(monkeypatch)
        monkeypatch.setattr(audit_denials, "set_rls_org", AsyncMock(side_effect=RuntimeError("audit down")))
        session = _async_session_double()
        monkeypatch.setattr(audit_coverage, "audit_session", _fake_audit_session(session))
        with caplog.at_level(logging.WARNING, logger="farna.core.audit_denials"):
            await append_permission_denied_fresh(
                org_id=_ORG_ID,
                actor_user_id=_USER_ID,
                org_role="admin",
                payload={"permission": "pipeline.read"},
                resource_id=None,
            )
        append.assert_not_awaited()
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.levelno == logging.WARNING
        assert record.getMessage() == _LOG_KEY
        assert record.org_id == str(_ORG_ID)  # type: ignore[attr-defined]
        assert record.permission == "pipeline.read"  # type: ignore[attr-defined]
        assert record.exc_info is not None
