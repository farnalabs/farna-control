"""Shared constants and factories for SCIM unit tests."""

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from httpx import Response

if TYPE_CHECKING:
    from farna.settings import Settings

VALID_32 = "a" * 32
ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
TEAM_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
NOW = datetime(2025, 1, 1, tzinfo=UTC)

#: The one media type every SCIM response must carry (FAR-3224).
SCIM_MEDIA_TYPE = "application/scim+json"
#: RFC 7644's error document schema URN.
SCIM_ERROR_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:Error"

SCIM_TOKEN = "test-scim-token-12345"
AUTH_HEADERS = {"Authorization": f"Bearer {SCIM_TOKEN}"}

USER_CREATE_BODY = {
    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
    "userName": "jane@example.com",
    "name": {"givenName": "Jane", "familyName": "Doe"},
    "emails": [{"value": "jane@example.com", "primary": True}],
    "active": True,
}

GROUP_CREATE_BODY = {
    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
    "displayName": "Engineering",
    "members": [{"value": str(USER_ID), "type": "User"}],
}

PATCH_USER_BODY = {
    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
    "Operations": [{"op": "replace", "path": "active", "value": False}],
}

#: A re-enable PATCH: an explicit ``active=true`` must revive a suspended
#: membership rather than no-op and echo ``active=false`` (FAR-3229).
PATCH_USER_ACTIVATE_BODY = {
    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
    "Operations": [{"op": "replace", "path": "active", "value": True}],
}

#: A PATCH that touches no active attribute: only identity fields change, and
#: the route must flush without reviving or tombstoning the membership.
PATCH_USER_RENAME_BODY = {
    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
    "Operations": [{"op": "replace", "value": {"userName": "renamed@example.com"}}],
}

PATCH_GROUP_ADD_MEMBER = {
    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
    "Operations": [{"op": "add", "path": "members", "value": [{"value": str(USER_ID)}]}],
}


def make_settings(**overrides: object) -> "Settings":
    """Build a minimal Settings for SCIM tests; override any field via kwargs."""
    from farna.settings import Settings

    base: dict[str, object] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": VALID_32,
        "fernet_key": VALID_32,
        "admin_password": "testpass",
        "license_key": "team-license",
        "scim_token": SCIM_TOKEN,
        "public_url": "http://localhost:8000",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def make_mock_session() -> MagicMock:
    """Build a MagicMock session whose transaction context is fully mocked."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.flush = AsyncMock()
    session.delete = AsyncMock()
    session.rollback = AsyncMock()
    session.refresh = AsyncMock()
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def make_user(**overrides: object) -> MagicMock:
    """Build a user row double; any column can be overridden via kwargs.

    ``kind`` / ``is_break_glass`` are set EXPLICITLY: a bare ``MagicMock``
    attribute is truthy, so an unset break-glass flag would make every double
    look like a break-glass account (FAR-3231).
    """
    user = MagicMock()
    user.id = overrides.get("id", USER_ID)
    user.kind = overrides.get("kind", "human")
    user.is_break_glass = overrides.get("is_break_glass", False)
    user.is_system_admin = overrides.get("is_system_admin", False)
    user.password_hash = overrides.get("password_hash")
    user.organisation_id = overrides.get("organisation_id", ORG_ID)
    user.email = overrides.get("email", "jane@example.com")
    user.display_name = overrides.get("display_name", "Jane Doe")
    user.active = overrides.get("active", True)
    user.org_role = overrides.get("org_role", "runner")
    user.auth_provider = overrides.get("auth_provider", "scim")
    user.created_at = overrides.get("created_at", NOW)
    user.updated_at = overrides.get("updated_at", NOW)
    user.scim_external_id = overrides.get("external_id")
    user.scim_display_name = overrides.get("scim_display_name")
    user.scim_name_given = overrides.get("scim_name_given")
    user.scim_name_middle = overrides.get("scim_name_middle")
    user.scim_name_family = overrides.get("scim_name_family")
    user.scim_name_formatted = overrides.get("scim_name_formatted")
    user.scim_emails = overrides.get("scim_emails")
    user.scim_department = overrides.get("scim_department")
    user.scim_division = overrides.get("scim_division")
    user.scim_organization = overrides.get("scim_organization")
    user.scim_employee_number = overrides.get("scim_employee_number")
    user.scim_manager_value = overrides.get("scim_manager_value")
    user.scim_unassigned = overrides.get("scim_unassigned")
    user.scim_created_at = overrides.get("scim_created_at")
    user.scim_updated_at = overrides.get("scim_updated_at")
    return user


def make_team(**overrides: object) -> MagicMock:
    """Build a team row double; any column can be overridden via kwargs."""
    team = MagicMock()
    team.id = overrides.get("id", TEAM_ID)
    team.organisation_id = overrides.get("organisation_id", ORG_ID)
    team.name = overrides.get("name", "Engineering")
    team.description = overrides.get("description")
    team.created_by = overrides.get("created_by", USER_ID)
    team.created_at = overrides.get("created_at", NOW)
    team.updated_at = overrides.get("updated_at", NOW)
    team.scim_external_id = overrides.get("scim_external_id")
    return team


def make_membership(**overrides: object) -> MagicMock:
    """Build a team-membership row double; any column can be overridden via kwargs."""
    membership = MagicMock()
    membership.id = overrides.get("id", uuid.uuid4())
    membership.team_id = overrides.get("team_id", TEAM_ID)
    membership.account_id = overrides.get("account_id", overrides.get("user_id", USER_ID))
    membership.user_id = overrides.get("user_id", membership.account_id)
    # FAR-3230: a team membership role must be one ck_team_memberships_role
    # accepts (viewer | runner | operator) — "member" violates the CHECK.
    membership.role = overrides.get("role", "viewer")
    membership.created_at = overrides.get("created_at", NOW)
    return membership


def only_org_owns(user_id: uuid.UUID) -> object:
    """Side effect for ``scim_get_user``: only ``user_id`` is visible to the caller.

    SCIM looks users up scoped to the caller's organisation, so a foreign-org
    id resolves to ``None`` and must be rejected rather than added to a group.
    """
    default_user = make_user()

    def _get_user(_session: MagicMock, _org_id: uuid.UUID, uid: uuid.UUID, **_kwargs: object) -> MagicMock | None:
        return default_user if uid == user_id else None

    return _get_user


def assert_scim_media_type(response: Response) -> None:
    """Assert the response carries ``application/scim+json``.

    A ``charset`` parameter is allowed (the RFC permits it); the media type
    itself is not optional.
    """
    content_type = response.headers["content-type"]
    assert content_type.split(";")[0].strip() == SCIM_MEDIA_TYPE


def assert_scim_error(
    response: Response,
    status_code: int,
    *,
    scim_type: str | None = None,
) -> dict[str, object]:
    """Assert a complete RFC 7644 error document and return its body.

    A SCIM error is the *only* accepted failure shape on the surface: the body
    must be the Error schema with a STRING ``status``, and it must never be the
    application's Problem Details body (which carries ``type``/``title``).
    ``scim_type`` is the exact keyword to expect; the default of ``None``
    asserts the keyword is absent (the RFC omits it when none applies).
    """
    assert response.status_code == status_code, response.text
    assert_scim_media_type(response)
    body = response.json()
    assert body["schemas"] == [SCIM_ERROR_SCHEMA_URN]
    assert body["status"] == str(status_code)
    assert isinstance(body["detail"], str)
    assert body["detail"]
    assert "type" not in body, "RFC 7807 problem body leaked on the SCIM surface"
    assert body.get("scimType") == scim_type
    return body
