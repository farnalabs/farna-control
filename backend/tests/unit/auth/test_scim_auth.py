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
from farna.settings import SCIM_TOKEN_MIN_LENGTH, Settings, scim_token_weakness, validate_scim_boot_config

#: A token that clears the FAR-3233 strength bar (37 chars, mixed alphabet).
_VALID_TOKEN = "scim-7d41c9a2f0b84e63a15c7d90e2b64f18"


def _settings(scim_token: str = _VALID_TOKEN, default_org_id: str = "", *, scim_enabled: bool = False) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        scim_token=scim_token,
        scim_default_org_id=default_org_id,
        scim_enabled=scim_enabled,
    )


def _credentials(token: str = _VALID_TOKEN) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class TestGetScimPrincipal:
    def test_valid_token_with_default_org_id(self) -> None:
        org_id = uuid.uuid4()
        settings = _settings(default_org_id=str(org_id))
        principal = get_scim_principal(_credentials(), settings)
        assert isinstance(principal, ScimPrincipal)
        assert principal.organisation_id == org_id

    def test_missing_default_org_id_fails_closed(self) -> None:
        """FAR-2956: no explicit target org is a configuration error, not a guess.

        The retired behaviour resolved whichever organisation was created first,
        which meant enabling SCIM could silently provision into an organisation
        the operator never named. The auth dependency no longer receives a
        database session at all, so the fallback cannot be reintroduced without
        failing this test.
        """
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 500
        assert exc.value.detail == SCIM_TARGET_ORG_NOT_CONFIGURED
        assert "FARNA_CONTROL_SCIM_DEFAULT_ORG_ID" in exc.value.detail
        assert "session" not in inspect.signature(get_scim_principal).parameters, "get_scim_principal must not take a database session: the target org is configured explicitly, never discovered from the database"

    def test_missing_credentials_returns_401(self) -> None:
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(None, settings)
        assert exc.value.status_code == 401
        assert "Missing SCIM token" in exc.value.detail

    def test_missing_scim_token_returns_501(self) -> None:
        settings = _settings(scim_token="")
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 501
        assert "SCIM is not configured" in exc.value.detail

    def test_wrong_token_returns_401(self) -> None:
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(_credentials("wrong-token"), settings)
        assert exc.value.status_code == 401
        assert "Invalid SCIM token" in exc.value.detail

    def test_non_ascii_token_returns_401_without_raising(self) -> None:
        """A non-ASCII bearer token must produce a clean 401, not a 500.

        Starlette decodes the Authorization header as latin-1, so a single high
        byte reaches the comparator as a non-ASCII str — and
        ``hmac.compare_digest`` raises TypeError on those instead of returning
        False.
        """
        settings = _settings()
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(_credentials(_VALID_TOKEN + "-é"), settings)
        assert exc.value.status_code == 401
        assert "Invalid SCIM token" in exc.value.detail

    def test_invalid_uuid_in_default_org_id_returns_500(self) -> None:
        settings = _settings(default_org_id="not-a-uuid")
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(_credentials(), settings)
        assert exc.value.status_code == 500
        assert "not a valid UUID" in exc.value.detail


class TestScimTokenStrength:
    """FAR-3233: the boot-only SCIM bearer must clear a minimum strength bar."""

    @pytest.mark.parametrize(
        ("token", "fragment"),
        [
            ("a" * (SCIM_TOKEN_MIN_LENGTH - 1), "characters long"),
            ("a" * 40, "too few distinct characters"),
            ("Ab1!" * 10, "too few distinct characters"),
            ("Ab1!Cd2@" * 5, "block repeated to fill the length"),
            ("abcdefghijklmnopqrstuvwxyz012345", "long sequential run"),
        ],
    )
    def test_weak_tokens_are_identified(self, token: str, fragment: str) -> None:
        weakness = scim_token_weakness(token)
        assert weakness is not None
        assert fragment in weakness

    def test_strong_token_passes(self) -> None:
        assert scim_token_weakness(_VALID_TOKEN) is None


class TestScimBootGuard:
    """FAR-3233: an enabled surface refuses a weak token at boot, loudly."""

    def test_enabled_surface_refuses_a_weak_token(self) -> None:
        weak = "z" * 40
        with pytest.raises(RuntimeError) as exc:
            validate_scim_boot_config(_settings(scim_token=weak, scim_enabled=True))
        assert "SCIM boot config assertion FAILED" in str(exc.value)
        assert "too weak" in str(exc.value)
        assert weak not in str(exc.value)

    def test_enabled_surface_accepts_a_strong_token(self) -> None:
        assert validate_scim_boot_config(_settings(scim_enabled=True)) is None

    def test_disabled_surface_does_not_check_the_dormant_token(self) -> None:
        """A legacy weak value must not block an unrelated boot while SCIM is off."""
        assert validate_scim_boot_config(_settings(scim_token="short", scim_enabled=False)) is None

    def test_missing_token_is_left_to_the_not_configured_path(self) -> None:
        assert validate_scim_boot_config(_settings(scim_token="", scim_enabled=True)) is None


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
