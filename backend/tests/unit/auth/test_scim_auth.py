"""Unit tests for SCIM auth: token validation, plan context, feature gating."""

import inspect
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.models.problem import ProblemException
from farna.auth.scim_auth import (
    SCIM_TARGET_ORG_NOT_CONFIGURED,
    ScimPrincipal,
    get_scim_plan_context,
    get_scim_principal,
    require_scim_feature,
)
from farna.settings import Settings


def _settings(scim_token: str = "valid-scim-token", default_org_id: str = "") -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        scim_token=scim_token,
        scim_default_org_id=default_org_id,
    )


def _credentials(token: str = "valid-scim-token") -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class TestGetScimPrincipal:
    async def test_valid_token_with_default_org_id(self) -> None:
        org_id = uuid.uuid4()
        settings = _settings(default_org_id=str(org_id))
        principal = await get_scim_principal(_credentials(), settings)
        assert isinstance(principal, ScimPrincipal)
        assert principal.organisation_id == org_id

    async def test_missing_default_org_id_fails_closed(self) -> None:
        """FAR-2956: no explicit target org is a configuration error, not a guess.

        The retired behaviour resolved whichever organisation was created first,
        which meant enabling SCIM could silently provision into an organisation
        the operator never named. The auth dependency no longer receives a
        database session at all, so the fallback cannot be reintroduced without
        failing this test.
        """
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 500
        assert exc.value.detail == SCIM_TARGET_ORG_NOT_CONFIGURED
        assert "FARNA_CONTROL_SCIM_DEFAULT_ORG_ID" in exc.value.detail
        assert "session" not in inspect.signature(get_scim_principal).parameters, "get_scim_principal must not take a database session: the target org is configured explicitly, never discovered from the database"

    async def test_missing_credentials_returns_401(self) -> None:
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(None, settings)
        assert exc.value.status_code == 401
        assert "Missing SCIM token" in exc.value.detail

    async def test_missing_scim_token_returns_501(self) -> None:
        settings = _settings(scim_token="")
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 501
        assert "SCIM is not configured" in exc.value.detail

    async def test_wrong_token_returns_401(self) -> None:
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(_credentials("wrong-token"), settings)
        assert exc.value.status_code == 401
        assert "Invalid SCIM token" in exc.value.detail

    async def test_non_ascii_token_returns_401_without_raising(self) -> None:
        """A non-ASCII bearer token must produce a clean 401, not a 500.

        Starlette decodes the Authorization header as latin-1, so a single high
        byte reaches the comparator as a non-ASCII str — and
        ``hmac.compare_digest`` raises TypeError on those instead of returning
        False.
        """
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(_credentials("valid-scim-token-é"), settings)
        assert exc.value.status_code == 401
        assert "Invalid SCIM token" in exc.value.detail

    async def test_invalid_uuid_in_default_org_id_returns_500(self) -> None:
        settings = _settings(default_org_id="not-a-uuid")
        with pytest.raises(HTTPException) as exc:
            await get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 500
        assert "not a valid UUID" in exc.value.detail


class TestGetScimPlanContext:
    async def test_programming_error_returns_501(self) -> None:
        principal = ScimPrincipal(organisation_id=uuid.uuid4())
        settings = _settings()
        session = AsyncMock(spec=AsyncSession)
        begin_cm = AsyncMock()
        begin_cm.__aenter__ = AsyncMock(side_effect=ProgrammingError("mock", {}, None))
        begin_cm.__aexit__ = AsyncMock(return_value=False)
        session.begin = MagicMock(return_value=begin_cm)
        with pytest.raises(HTTPException) as exc:
            await get_scim_plan_context(principal, settings, session)
        assert exc.value.status_code == 501
        assert "Run database migrations" in exc.value.detail


class TestRequireScimFeature:
    async def test_feature_disabled_returns_problem(self) -> None:
        ctx = MagicMock()
        ctx.feature_enabled.return_value = False
        with pytest.raises(ProblemException) as exc:
            await require_scim_feature(ctx)
        assert "scim" in exc.value.detail.lower()
