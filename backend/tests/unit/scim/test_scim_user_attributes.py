"""Unit tests for SCIM User attribute coverage (FAR-3227).

Covers the persisted SCIM User attributes on the org membership (displayName,
name parts, multi-valued emails, enterprise extension, manager), the computed
read-only groups projection, and the PATCH/validation/serialisation paths.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes import scim as scim_routes
from farna.api.routes.scim import (
    ScimUserRequest,
    _account_display_name,
    _attributes_from_payload,
    _group_to_scim,
    _load_page_projection,
    _load_user_projection,
    _manager_display_from_map,
    _parse_projection,
    _ScimProjectionError,
    _user_to_scim,
)
from farna.api.scim.errors import (
    SCIM_TYPE_INVALID_PATH,
    SCIM_TYPE_INVALID_VALUE,
    SCIM_TYPE_MUTABILITY,
)
from farna.api.scim.patch import (
    UserPatchOutcome,
    apply_user_patch_operations,
    normalize_emails,
    parse_patch_operations,
)
from farna.api.scim.validation import validate_resource_request
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.crud.scim import (
    ScimGroupRef,
    ScimUserAttributes,
    scim_load_user_profile,
    scim_refresh_user_timestamps,
    scim_set_user_attributes,
    scim_stamp_user_timestamps,
    scim_user_attributes_from_account,
    scim_user_groups_map,
    scim_user_manager_display_map,
)
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA,
    ENTERPRISE_USER_SCHEMA_URN,
    GROUP_SCHEMA,
    GROUP_SCHEMA_URN,
    SCIM_STRING_MAX_LENGTH,
    USER_SCHEMA,
    USER_SCHEMA_URN,
    USERNAME_MAX_LENGTH,
)
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    NOW,
    ORG_ID,
    USER_ID,
    assert_scim_error,
    make_membership,
    make_mock_session,
    make_team,
    make_user,
)

PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
BASE_URL = "https://control.farna.dev"


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.clear()


class _Account:
    def __init__(self, email: str = "jane@example.com", display_name: str = "Jane Doe") -> None:
        self.email = email
        self.display_name = display_name


def _normalized_operations(operations: list[object]) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            op=operation.op,  # type: ignore[attr-defined]
            path=operation.path,  # type: ignore[attr-defined]
            value=getattr(operation, "value", None),
        )
        for operation in operations
    ]


def _apply(account: object, operations: list[object]) -> UserPatchOutcome:
    return apply_user_patch_operations(
        account,  # type: ignore[arg-type]
        USER_SCHEMA,
        _normalized_operations(operations),  # type: ignore[arg-type]
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )


# ── normalize_emails ─────────────────────────────────────────────────


def test_normalize_emails_defaults_type_and_primary() -> None:
    assert normalize_emails([{"value": "a@example.com"}]) == [{"value": "a@example.com", "type": "work", "primary": True}]


def test_normalize_emails_preserves_supplied_type_and_primary() -> None:
    entries = [
        {"value": "home@example.com", "type": "home", "primary": False},
        {"value": "work@example.com", "type": "work", "primary": True},
    ]
    assert normalize_emails(entries) == entries


def test_normalize_emails_drops_invalid_entries_and_marks_first_primary() -> None:
    entries = [
        "not-a-mapping",
        {"value": ""},
        {"value": "  "},
        {"value": "first@example.com", "type": "  ", "primary": "yes"},
        {"value": "second@example.com", "type": "other"},
    ]
    normalized = normalize_emails(entries)  # type: ignore[arg-type]
    assert normalized == [
        {"value": "first@example.com", "type": "work", "primary": True},
        {"value": "second@example.com", "type": "other", "primary": False},
    ]


def test_normalize_emails_none_and_empty_return_empty_list() -> None:
    assert not normalize_emails(None)
    assert not normalize_emails([])


def test_normalize_emails_accepts_mixed_case_entry_keys_and_returns_canonical_keys() -> None:
    entries = [
        {"VALUE": "Mixed@Example.com", "Type": "home", "PRIMARY": True},
        {"value": "canon@example.com", "TYPE": "work", "Primary": False},
    ]
    assert normalize_emails(entries) == [
        {"value": "Mixed@Example.com", "type": "home", "primary": True},
        {"value": "canon@example.com", "type": "work", "primary": False},
    ]


def test_attributes_from_payload_extracts_mixed_case_nested_and_extension_keys() -> None:
    payload = {
        "USERNAME": "jane@example.com",
        "NAME": {"GIVENNAME": "Jane", "FAMILYNAME": "Doe"},
        "EMAILS": [{"VALUE": "jane@example.com", "TYPE": "work", "PRIMARY": True}],
        ENTERPRISE_USER_SCHEMA_URN.upper(): {
            "DEPARTMENT": "Platform",
            "MANAGER": {"VALUE": str(USER_ID)},
        },
    }
    attributes = _attributes_from_payload(payload)
    assert attributes.name_given == "Jane"
    assert attributes.name_family == "Doe"
    assert attributes.emails == [{"value": "jane@example.com", "type": "work", "primary": True}]
    assert attributes.department == "Platform"
    assert attributes.manager_value == str(USER_ID)


def test_attributes_from_payload_derives_manager_value_from_a_ref_uri() -> None:
    payload = {
        ENTERPRISE_USER_SCHEMA_URN: {
            "MANAGER": {"$REF": f"{BASE_URL}/scim/v2/Users/{USER_ID}"},
        },
    }
    attributes = _attributes_from_payload(payload)
    assert attributes.manager_value == str(USER_ID)


def test_normalize_emails_demotes_extra_primary_entries() -> None:
    entries = [
        {"value": "first@example.com", "type": "work", "primary": True},
        {"value": "second@example.com", "type": "home", "primary": True},
        {"value": "third@example.com", "type": "other", "primary": False},
    ]
    assert normalize_emails(entries) == [
        {"value": "first@example.com", "type": "work", "primary": True},
        {"value": "second@example.com", "type": "home", "primary": False},
        {"value": "third@example.com", "type": "other", "primary": False},
    ]


# ── Payload extraction helpers ───────────────────────────────────────


def test_attributes_from_payload_extracts_every_supported_attribute() -> None:
    payload = {
        "userName": "jane@example.com",
        "displayName": "Jane Q. Doe",
        "name": {"formatted": "Jane Q. Doe", "givenName": "Jane", "middleName": "Q", "familyName": "Doe"},
        "emails": [
            {"value": "jane@example.com", "type": "work", "primary": True},
            {"value": "jane.home@example.com", "type": "home", "primary": False},
        ],
        ENTERPRISE_USER_SCHEMA_URN: {
            "department": "Platform",
            "division": "Engineering",
            "organization": "Farnalabs",
            "employeeNumber": "E-42",
            "manager": {"value": str(USER_ID)},
        },
    }
    attributes = _attributes_from_payload(payload)
    assert attributes == ScimUserAttributes(
        display_name="Jane Q. Doe",
        name_given="Jane",
        name_middle="Q",
        name_family="Doe",
        name_formatted="Jane Q. Doe",
        emails=[
            {"value": "jane@example.com", "type": "work", "primary": True},
            {"value": "jane.home@example.com", "type": "home", "primary": False},
        ],
        department="Platform",
        division="Engineering",
        organization="Farnalabs",
        employee_number="E-42",
        manager_value=str(USER_ID),
    )


def test_attributes_from_payload_prefers_populated_case_variants_over_default_empty_fields() -> None:
    payload = {
        "userName": None,
        "displayName": None,
        "name": None,
        "emails": [],
        "USERNAME": "case@example.com",
        "displayname": "Case Name",
        "NAME": {"GIVENNAME": "Case", "FAMILYNAME": "Name"},
        "EMAILS": [{"value": "case@example.com", "type": "work", "primary": True}],
    }
    attributes = _attributes_from_payload(payload)
    assert attributes.display_name == "Case Name"
    assert attributes.name_given == "Case"
    assert attributes.name_family == "Name"
    assert attributes.emails == [{"value": "case@example.com", "type": "work", "primary": True}]


def test_attributes_from_payload_skips_empty_container_case_variants() -> None:
    payload = {
        "name": {},
        "emails": [],
        "NAME": {"GIVENNAME": "Empty"},
        "EMAILS": [{"value": "empty@example.com"}],
    }
    attributes = _attributes_from_payload(payload)
    assert attributes.name_given == "Empty"
    assert attributes.emails == [{"value": "empty@example.com", "type": "work", "primary": True}]


def test_attributes_from_payload_handles_case_varied_subkeys_under_canonical_name() -> None:
    payload = {
        "name": {
            "formatted": None,
            "givenName": None,
            "middleName": None,
            "familyName": None,
            "givenname": "Case",
            "FAMILYNAME": "Name",
        },
        "emails": [],
        "Emails": [{"value": "case@example.com", "type": "work", "primary": True}],
    }
    attributes = _attributes_from_payload(payload)
    assert attributes.name_given == "Case"
    assert attributes.name_family == "Name"
    assert attributes.emails == [{"value": "case@example.com", "type": "work", "primary": True}]


def test_attributes_from_payload_tolerates_absent_and_malformed_sections() -> None:
    attributes = _attributes_from_payload(
        {
            "name": "not-a-mapping",
            "emails": "not-a-list",
            ENTERPRISE_USER_SCHEMA_URN: "not-a-mapping",
        }
    )
    assert attributes == ScimUserAttributes(emails=None)


def test_attributes_from_payload_skips_manager_without_value_and_non_mapping_manager() -> None:
    assert _attributes_from_payload({ENTERPRISE_USER_SCHEMA_URN: {"manager": {"displayName": "x"}}}).manager_value is None
    assert _attributes_from_payload({ENTERPRISE_USER_SCHEMA_URN: {"manager": "x"}}).manager_value is None


def test_attributes_from_payload_prefers_differently_cased_extra_over_canonical_empty_defaults() -> None:
    """A dumped model carries canonical ``None``/``[]`` beside the client's folded extra."""
    request = ScimUserRequest(
        schemas=[USER_SCHEMA_URN],
        userName="jane@example.com",
        displayName=None,
        name=None,
        emails=[],
        displayname="Folded Display",
        NAME={"givenName": "Folded"},
        EMAILS=[{"value": "folded@example.com", "type": "work", "primary": True}],
    )
    attributes = _attributes_from_payload(request.model_dump())
    assert attributes.display_name == "Folded Display"
    assert attributes.name_given == "Folded"
    assert attributes.emails == [{"value": "folded@example.com", "type": "work", "primary": True}]


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        pytest.param(ScimUserAttributes(display_name="Display"), "Display", id="display-name"),
        pytest.param(ScimUserAttributes(name_formatted="Formatted"), "Formatted", id="formatted"),
        pytest.param(ScimUserAttributes(name_given="Jane", name_family="Doe"), "Jane Doe", id="given-family"),
        pytest.param(ScimUserAttributes(), "jane@example.com", id="user-name-fallback"),
    ],
)
def test_account_display_name_precedence(attributes: ScimUserAttributes, expected: str) -> None:
    assert _account_display_name(attributes, "jane@example.com") == expected


def test_account_display_name_bounds_combined_overlength_name_parts() -> None:
    given = "g" * SCIM_STRING_MAX_LENGTH
    family = "f" * SCIM_STRING_MAX_LENGTH
    attributes = ScimUserAttributes(name_given=given, name_family=family)
    assert _account_display_name(attributes, "jane@example.com") == given


def test_account_display_name_bounds_the_overlength_user_name_fallback() -> None:
    user_name = "u" * USERNAME_MAX_LENGTH
    assert _account_display_name(ScimUserAttributes(), user_name) == user_name[:SCIM_STRING_MAX_LENGTH]


def test_account_display_name_bounds_explicit_display_and_formatted_values() -> None:
    assert _account_display_name(ScimUserAttributes(display_name="d" * 300), "jane@example.com") == "d" * 255
    assert _account_display_name(ScimUserAttributes(name_formatted="f" * 300), "jane@example.com") == "f" * 255


def test_manager_display_from_map_parses_uuid_and_rejects_invalid() -> None:
    resolved = {str(USER_ID): "Manager Name"}
    assert _manager_display_from_map(str(USER_ID), resolved) == "Manager Name"
    assert _manager_display_from_map(str(USER_ID), {}) is None
    assert _manager_display_from_map("not-a-uuid", resolved) is None
    assert _manager_display_from_map(None, resolved) is None


async def test_user_projection_omits_manager_display_name_derived_from_user_name() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "derived-manager@example.com", "derived-manager@example.com", None, None, None, None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    attributes = ScimUserAttributes(manager_value=str(USER_ID))
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={str(USER_ID): "derived-manager@example.com"}),
        ),
    ):
        groups, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    assert not groups
    assert manager_display_name is None


async def test_user_projection_keeps_manager_display_name_with_its_own_name() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "named-manager@example.com", "Named Manager", None, None, None, None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    attributes = ScimUserAttributes(manager_value=str(USER_ID))
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={str(USER_ID): "Named Manager"}),
        ),
    ):
        groups, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    assert not groups
    assert manager_display_name == "Named Manager"


async def test_user_projection_ignores_non_uuid_manager_keys_when_filtering_fallback_names() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "derived-manager@example.com", "derived-manager@example.com", None, None, None, None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    attributes = ScimUserAttributes(manager_value=str(USER_ID))
    resolved = {"not-a-uuid": "Ignored Noise", str(USER_ID): "derived-manager@example.com"}
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value=resolved)),
    ):
        _, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    assert manager_display_name is None


async def test_user_projection_skips_manager_query_when_all_manager_keys_are_invalid() -> None:
    session = make_mock_session()
    attributes = ScimUserAttributes(manager_value="not-a-uuid")
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={"not-a-uuid": "Ignored Noise"}),
        ),
    ):
        _, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    session.execute.assert_not_awaited()
    assert manager_display_name is None


async def test_user_projection_keeps_manager_display_name_from_stored_scim_display_name() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "stored-manager@example.com", "stored-manager@example.com", "Stored Manager", None, None, None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    attributes = ScimUserAttributes(manager_value=str(USER_ID))
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={str(USER_ID): "Stored Manager"}),
        ),
    ):
        _, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    assert manager_display_name == "Stored Manager"


async def test_user_projection_keeps_manager_display_name_from_stored_name_parts() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "parts-manager@example.com", "Jane Manager", None, "Jane", "Manager", None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    attributes = ScimUserAttributes(manager_value=str(USER_ID))
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={str(USER_ID): "Jane Manager"}),
        ),
    ):
        _, manager_display_name = await _load_user_projection(session, ORG_ID, make_user(), attributes)
    assert manager_display_name == "Jane Manager"


async def test_page_projection_omits_manager_display_name_derived_from_user_name() -> None:
    session = make_mock_session()
    manager_row = MagicMock()
    manager_row.all.return_value = [
        (USER_ID, "derived-manager@example.com", "derived-manager@example.com", None, None, None, None),
    ]
    session.execute = AsyncMock(return_value=manager_row)
    account = make_user(scim_manager_value=str(USER_ID))
    with (
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch(
            "farna.api.routes.scim.scim_user_manager_display_map",
            new=AsyncMock(return_value={str(USER_ID): "derived-manager@example.com"}),
        ),
    ):
        groups_map, manager_map = await _load_page_projection(session, ORG_ID, [account])
    assert not groups_map
    assert not manager_map


# ── Serialiser ───────────────────────────────────────────────────────


def test_user_to_scim_echoes_all_persisted_attributes_and_extension() -> None:
    group_id = uuid.uuid4()
    created = datetime(2025, 2, 3, tzinfo=UTC)
    updated = datetime(2025, 2, 4, tzinfo=UTC)
    account = make_user(
        scim_display_name="Display Name",
        scim_name_given="Jane",
        scim_name_middle="Q",
        scim_name_family="Doe",
        scim_name_formatted="Jane Q. Doe",
        scim_emails=[
            {"value": "jane@example.com", "type": "work", "primary": True},
            {"value": "jane.home@example.com", "type": "home", "primary": False},
        ],
        scim_department="Platform",
        scim_division="Engineering",
        scim_organization="Farnalabs",
        scim_employee_number="E-42",
        scim_manager_value=str(USER_ID),
        scim_created_at=created,
        scim_updated_at=updated,
    )
    payload = _user_to_scim(
        account,
        BASE_URL,
        active=True,
        external_id="ext-1",
        groups=[ScimGroupRef(team_id=group_id, display_name="Engineering")],
        manager_display_name="Manager Name",
    )
    assert payload["displayName"] == "Display Name"
    assert payload["name"] == {
        "formatted": "Jane Q. Doe",
        "givenName": "Jane",
        "middleName": "Q",
        "familyName": "Doe",
    }
    assert payload["emails"] == [
        {"value": "jane@example.com", "type": "work", "primary": True},
        {"value": "jane.home@example.com", "type": "home", "primary": False},
    ]
    assert payload["groups"] == [
        {
            "value": str(group_id),
            "$ref": f"{BASE_URL}/scim/v2/Groups/{group_id}",
            "display": "Engineering",
        }
    ]
    extension = payload[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert extension["department"] == "Platform"
    assert extension["division"] == "Engineering"
    assert extension["organization"] == "Farnalabs"
    assert extension["employeeNumber"] == "E-42"
    assert extension["manager"] == {
        "value": str(USER_ID),
        "$ref": f"{BASE_URL}/scim/v2/Users/{USER_ID}",
        "displayName": "Manager Name",
    }
    assert ENTERPRISE_USER_SCHEMA_URN in payload["schemas"]
    meta = payload["meta"]
    assert isinstance(meta, dict)
    assert meta["resourceType"] == "User"
    assert meta["created"] == created.isoformat()
    assert meta["lastModified"] == updated.isoformat()
    assert meta["location"] == f"{BASE_URL}/scim/v2/Users/{account.id}"
    assert "version" not in meta


def test_user_to_scim_omits_extension_when_no_enterprise_attributes_are_stored() -> None:
    payload = _user_to_scim(make_user(), BASE_URL)
    assert ENTERPRISE_USER_SCHEMA_URN not in payload
    assert payload["schemas"] == [USER_SCHEMA_URN]


def test_user_to_scim_manager_echoes_ref_and_omits_unresolved_display_name() -> None:
    account = make_user(scim_manager_value=str(USER_ID))
    payload = _user_to_scim(account, BASE_URL, manager_display_name=None)
    extension = payload[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert extension["manager"] == {
        "value": str(USER_ID),
        "$ref": f"{BASE_URL}/scim/v2/Users/{USER_ID}",
    }


def test_user_to_scim_emails_fall_back_to_primary_work_address() -> None:
    account = make_user(email="fallback@example.com", scim_emails=None)
    payload = _user_to_scim(account, BASE_URL)
    assert payload["emails"] == [{"value": "fallback@example.com", "type": "work", "primary": True}]


def test_user_to_scim_omits_explicitly_unassigned_attributes() -> None:
    account = make_user(
        email="fallback@example.com",
        display_name="Account Name",
        scim_display_name="Stored Display",
        scim_name_given="Stored",
        scim_name_family="Name",
        scim_emails=[{"value": "stored@example.com", "type": "work", "primary": True}],
        scim_unassigned=["displayName", "name", "emails", "active"],
    )
    payload = _user_to_scim(account, BASE_URL, active=True)
    assert "displayName" not in payload
    assert "name" not in payload
    assert "emails" not in payload
    assert "active" not in payload


def test_user_to_scim_unassigned_name_sub_attribute_renders_as_unassigned() -> None:
    account = make_user(scim_name_given="Stored", scim_name_family="Name", scim_unassigned=["name.givenName"])
    payload = _user_to_scim(account, BASE_URL)
    assert payload["name"] == {
        "formatted": "Name",
        "givenName": None,
        "middleName": None,
        "familyName": "Name",
    }


def test_user_to_scim_each_unassigned_name_sub_attribute_renders_as_null() -> None:
    account = make_user(
        scim_name_given="Jane",
        scim_name_middle="Q",
        scim_name_family="Doe",
        scim_name_formatted="Jane Q. Doe",
        scim_unassigned=["name.formatted", "name.middleName", "name.familyName"],
    )
    payload = _user_to_scim(account, BASE_URL)
    assert payload["name"] == {
        "formatted": None,
        "givenName": "Jane",
        "middleName": None,
        "familyName": None,
    }


def test_user_to_scim_account_name_fallback_respects_unassigned_sub_markers() -> None:
    account = make_user(
        display_name="Fallback Name",
        scim_unassigned=["name.formatted", "name.givenName", "name.middleName", "name.familyName"],
    )
    payload = _user_to_scim(account, BASE_URL)
    assert payload["name"] == {
        "formatted": None,
        "givenName": None,
        "middleName": None,
        "familyName": None,
    }


def test_user_to_scim_never_stored_fallbacks_still_render_without_markers() -> None:
    account = make_user(display_name="Fallback Name", scim_unassigned=None)
    payload = _user_to_scim(account, BASE_URL, active=True)
    assert payload["displayName"] == "Fallback Name"
    assert payload["name"]["givenName"] == "Fallback"
    assert payload["emails"] == [{"value": "jane@example.com", "type": "work", "primary": True}]
    assert payload["active"] is True


def test_user_to_scim_emails_render_skipped_when_stored_list_has_no_valid_entry() -> None:
    account = make_user(email="fallback@example.com", scim_emails=["not-a-mapping", {"type": "work"}])
    payload = _user_to_scim(account, BASE_URL)
    assert payload["emails"] == [{"value": "fallback@example.com", "type": "work", "primary": True}]


def test_user_to_scim_emails_skips_non_mapping_and_blank_entries_from_explicit_attributes() -> None:
    account = make_user(email="fallback@example.com")
    attributes = ScimUserAttributes(
        emails=[
            "not-a-mapping",
            {"value": ""},
            {"value": "kept@example.com", "type": "home", "primary": True},
        ]
    )
    payload = _user_to_scim(account, BASE_URL, attributes=attributes)
    assert payload["emails"] == [{"value": "kept@example.com", "type": "home", "primary": True}]


def test_render_enterprise_extension_skips_attributes_with_no_renderer(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from farna.scim.schema import TYPE_STRING, ScimAttribute

    extra = ScimAttribute(name="unrendered", type=TYPE_STRING, description="Read-only extra.")
    replaced = dataclasses.replace(ENTERPRISE_USER_SCHEMA, attributes=(*ENTERPRISE_USER_SCHEMA.attributes, extra))
    monkeypatch.setattr(scim_routes, "ENTERPRISE_USER_SCHEMA", replaced)
    payload = _user_to_scim(make_user(scim_department="Platform"), BASE_URL)
    extension = payload[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert extension == {"department": "Platform"}


def test_user_to_scim_name_and_display_name_fall_back_to_account_display_name() -> None:
    account = make_user(display_name="Mary Jane Watson")
    payload = _user_to_scim(account, BASE_URL)
    assert payload["displayName"] == "Mary Jane Watson"
    assert payload["name"]["givenName"] == "Mary"
    assert payload["name"]["middleName"] is None
    assert payload["name"]["familyName"] == "Jane Watson"
    assert payload["name"]["formatted"] == "Mary Jane Watson"


def test_user_to_scim_display_name_omitted_when_unset_everywhere() -> None:
    account = make_user(display_name=None)
    payload = _user_to_scim(account, BASE_URL)
    assert "displayName" not in payload


def test_user_to_scim_stored_name_without_formatted_derives_from_parts() -> None:
    account = make_user(display_name="Account Name", scim_name_given="Stored", scim_name_family="Name")
    payload = _user_to_scim(account, BASE_URL)
    assert payload["name"] == {
        "formatted": "Stored Name",
        "givenName": "Stored",
        "middleName": None,
        "familyName": "Name",
    }


def test_user_to_scim_uses_account_timestamps_when_membership_ones_absent() -> None:
    account = make_user(scim_created_at=None, scim_updated_at=None, created_at=NOW, updated_at=NOW)
    payload = _user_to_scim(account, BASE_URL)
    assert payload["meta"]["created"] == NOW.isoformat()
    assert payload["meta"]["lastModified"] == NOW.isoformat()


def test_user_to_scim_uses_latest_of_membership_and_account_timestamps() -> None:
    membership_created = datetime(2025, 1, 1, tzinfo=UTC)
    account_created = datetime(2024, 12, 31, tzinfo=UTC)
    membership_updated = datetime(2025, 1, 2, tzinfo=UTC)
    account_updated = datetime(2025, 1, 3, tzinfo=UTC)
    account = make_user(
        created_at=account_created,
        updated_at=account_updated,
        scim_created_at=membership_created,
        scim_updated_at=membership_updated,
    )
    payload = _user_to_scim(account, BASE_URL)
    assert payload["meta"]["created"] == membership_created.isoformat()
    assert payload["meta"]["lastModified"] == account_updated.isoformat()


def _projected_user(
    *,
    attributes: str | None = None,
    excluded_attributes: str | None = None,
    manager_display_name: str | None = "Manager Name",
) -> dict[str, Any]:
    account = make_user(
        scim_display_name="Display Name",
        scim_name_given="Jane",
        scim_name_middle="Q",
        scim_name_family="Doe",
        scim_name_formatted="Jane Q. Doe",
        scim_emails=[
            {"value": "jane@example.com", "type": "work", "primary": True},
            {"value": "jane.home@example.com", "type": "home", "primary": False},
        ],
        scim_department="Platform",
        scim_division="Engineering",
        scim_manager_value=str(USER_ID),
    )
    projection = _parse_projection(
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
        attributes=attributes,
        excluded_attributes=excluded_attributes,
    )
    return _user_to_scim(
        account,
        BASE_URL,
        active=True,
        external_id="ext-1",
        groups=[ScimGroupRef(team_id=uuid.uuid4(), display_name="Engineering")],
        manager_display_name=manager_display_name,
        projection=projection,
    )


def test_projection_absent_leaves_default_representation_unchanged() -> None:
    assert _parse_projection(USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,)) is None
    payload = _projected_user()
    assert payload["userName"] == "jane@example.com"
    assert payload["name"] == {
        "formatted": "Jane Q. Doe",
        "givenName": "Jane",
        "middleName": "Q",
        "familyName": "Doe",
    }
    assert payload[ENTERPRISE_USER_SCHEMA_URN]["department"] == "Platform"
    assert payload["emails"][1]["value"] == "jane.home@example.com"


def test_projection_attributes_keeps_requested_and_core_context_only() -> None:
    payload = _projected_user(attributes="displayName")
    assert set(payload) == {"schemas", "id", "meta", "displayName"}
    assert payload["displayName"] == "Display Name"
    assert payload["id"] == str(USER_ID)
    assert payload["schemas"] == [USER_SCHEMA_URN]
    meta = payload["meta"]
    assert isinstance(meta, dict)
    assert meta["resourceType"] == "User"


def test_projection_attributes_schemas_keeps_core_context_only() -> None:
    payload = _projected_user(attributes="schemas")
    assert set(payload) == {"schemas", "id", "meta"}
    assert payload["schemas"] == [USER_SCHEMA_URN]


def test_projection_nested_sub_attributes_use_canonical_names_case_insensitively() -> None:
    payload = _projected_user(attributes="NAME.givenname,EMAILS.value")
    name = payload["name"]
    assert isinstance(name, dict)
    assert name == {"givenName": "Jane"}
    emails = payload["emails"]
    assert isinstance(emails, list)
    assert emails == [{"value": "jane@example.com"}, {"value": "jane.home@example.com"}]
    assert "displayName" not in payload
    assert "userName" not in payload


def test_projection_excluded_attributes_removes_optional_and_keeps_core_context() -> None:
    payload = _projected_user(excluded_attributes="emails,name,active,id,meta,schemas")
    assert "emails" not in payload
    assert "name" not in payload
    assert "active" not in payload
    assert payload["userName"] == "jane@example.com"
    assert payload["displayName"] == "Display Name"
    assert payload["id"] == str(USER_ID)
    assert "meta" in payload
    assert "schemas" in payload
    assert ENTERPRISE_USER_SCHEMA_URN in payload


def test_projection_extension_urn_paths_and_sub_attributes() -> None:
    payload = _projected_user(attributes=f"userName,{ENTERPRISE_USER_SCHEMA_URN.lower()}:manager.value")
    assert set(payload) == {"schemas", "id", "meta", "userName", ENTERPRISE_USER_SCHEMA_URN}
    extension = payload[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert extension == {"manager": {"value": str(USER_ID)}}
    assert payload["schemas"] == [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN]


def test_projection_accepts_the_manager_ref_sub_attribute() -> None:
    payload = _projected_user(attributes=f"{ENTERPRISE_USER_SCHEMA_URN}:manager.$ref", manager_display_name=None)
    assert payload[ENTERPRISE_USER_SCHEMA_URN] == {
        "manager": {"$ref": f"{BASE_URL}/scim/v2/Users/{USER_ID}"},
    }


def test_projection_extension_attributes_and_exclusion() -> None:
    included = _projected_user(attributes=f"{ENTERPRISE_USER_SCHEMA_URN}:department")
    extension = included[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert extension == {"department": "Platform"}
    assert "userName" not in included
    excluded = _projected_user(excluded_attributes=f"{ENTERPRISE_USER_SCHEMA_URN}:department")
    excluded_extension = excluded[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(excluded_extension, dict)
    assert "department" not in excluded_extension
    assert excluded_extension["division"] == "Engineering"


def test_projection_omits_complex_parent_with_no_selected_sub_attribute() -> None:
    payload = _projected_user(
        attributes=f"{ENTERPRISE_USER_SCHEMA_URN}:manager.displayName",
        manager_display_name=None,
    )
    assert ENTERPRISE_USER_SCHEMA_URN not in payload
    assert payload["schemas"] == [USER_SCHEMA_URN]


def test_projection_both_parameters_applies_inclusion_then_exclusion() -> None:
    payload = _projected_user(attributes="userName,displayName", excluded_attributes="displayName,active")
    assert set(payload) == {"schemas", "id", "meta", "userName"}
    excluded_sub = _projected_user(attributes="name.givenName", excluded_attributes="name.givenName")
    assert "name" not in excluded_sub


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("unknown", id="unknown-top-level"),
        pytest.param("nickName", id="unimplemented-attribute"),
        pytest.param("name.honorificPrefix", id="unimplemented-sub-attribute"),
        pytest.param("name.unknown", id="unknown-sub-attribute"),
        pytest.param("emails.display", id="unimplemented-email-sub-attribute"),
        pytest.param("phoneNumbers.value", id="unimplemented-parent-attribute"),
        pytest.param(f"{ENTERPRISE_USER_SCHEMA_URN}:unknown", id="unknown-extension-attribute"),
        pytest.param("urn:ietf:params:scim:schemas:core:2.0:User", id="core-urn-alone"),
        pytest.param("name.", id="trailing-dot"),
        pytest.param("name..givenName", id="empty-segment"),
        pytest.param(f"{ENTERPRISE_USER_SCHEMA_URN}:", id="extension-urn-trailing-colon"),
        pytest.param("", id="empty-path"),
    ],
)
def test_projection_rejects_unknown_or_unsupported_attribute_paths(path: str) -> None:
    with pytest.raises(_ScimProjectionError):
        _parse_projection(USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,), attributes=path)
    with pytest.raises(_ScimProjectionError):
        _parse_projection(USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,), excluded_attributes=path)


def test_projection_rejects_user_attribute_paths_on_group_schema() -> None:
    with pytest.raises(_ScimProjectionError):
        _parse_projection(GROUP_SCHEMA, attributes="userName")


def test_group_projection_preserves_members_sub_attributes_and_excludes_optional_attributes() -> None:
    team = make_team()
    members = [{"value": str(USER_ID), "$ref": f"{BASE_URL}/scim/v2/Users/{USER_ID}", "type": "User"}]
    included = _parse_projection(GROUP_SCHEMA, attributes="displayName,members.value")
    payload = _group_to_scim(team, members, BASE_URL, projection=included)
    assert set(payload) == {"schemas", "id", "meta", "displayName", "members"}
    assert payload["schemas"] == [GROUP_SCHEMA_URN]
    assert payload["members"] == [{"value": str(USER_ID)}]
    excluded = _parse_projection(GROUP_SCHEMA, excluded_attributes="displayName,members")
    excluded_payload = _group_to_scim(team, members, BASE_URL, projection=excluded)
    assert set(excluded_payload) == {"schemas", "id", "meta"}


def test_projection_accepts_whole_extension_urn_and_core_schema_urn_prefix() -> None:
    extension_only = _projected_user(attributes=ENTERPRISE_USER_SCHEMA_URN)
    extension = extension_only[ENTERPRISE_USER_SCHEMA_URN]
    assert isinstance(extension, dict)
    assert set(extension) == {"department", "division", "manager"}
    assert "userName" not in extension_only
    colon_form = _projected_user(attributes=f"{USER_SCHEMA_URN}:displayName")
    assert set(colon_form) == {"schemas", "id", "meta", "displayName"}


def test_projection_apply_handles_unknown_keys_and_defensive_shapes() -> None:
    projection = _parse_projection(
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
        attributes="emails.value,groups.value",
    )
    assert projection is not None
    payload: dict[str, object] = {
        "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN, 42],
        "id": str(USER_ID),
        "meta": {"resourceType": "User"},
        "unknownField": "kept",
        "emails": [{"value": "a@example.com", "type": "work"}, {"type": "work"}, "skip"],
        "groups": [],
        ENTERPRISE_USER_SCHEMA_URN: "not-a-mapping",
    }
    projected = projection.apply(payload)
    assert projected["unknownField"] == "kept"
    assert projected["emails"] == [{"value": "a@example.com"}, "skip"]
    assert "groups" not in projected
    assert ENTERPRISE_USER_SCHEMA_URN not in projected
    assert projected["schemas"] == [USER_SCHEMA_URN, 42]
    excluded_projection = _parse_projection(
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
        excluded_attributes="name",
    )
    assert excluded_projection is not None
    empty_multi = excluded_projection.apply({"schemas": [USER_SCHEMA_URN], "id": str(USER_ID), "meta": {}, "emails": [], "name": {"givenName": "Jane"}})
    assert not empty_multi["emails"]
    assert "name" not in empty_multi
    included_name = _parse_projection(USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,), attributes="name,emails")
    assert included_name is not None
    odd_shapes = included_name.apply({"id": str(USER_ID), "meta": {}, "name": "scalar", "emails": "not-a-list"})
    assert odd_shapes["name"] == "scalar"
    assert odd_shapes["emails"] == "not-a-list"
    assert "schemas" not in odd_shapes


# ── PATCH engine: user attributes and enterprise extension ───────────


def test_patch_accepts_extension_attribute_with_urn_prefix_and_bare_name() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [
            type("Op", (), {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:department", "value": "Platform"})(),
            type("Op", (), {"op": "replace", "path": "division", "value": "Engineering"})(),
        ],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert parsed[0].path.attribute.name == "department"
    assert parsed[0].path.extension_urn == ENTERPRISE_USER_SCHEMA_URN
    assert parsed[1].path.attribute.name == "division"
    assert parsed[1].path.extension_urn == ENTERPRISE_USER_SCHEMA_URN


def test_patch_no_path_extension_object_expands() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": None,
                    "value": {ENTERPRISE_USER_SCHEMA_URN: {"department": "Platform", "organization": "Farnalabs"}},
                },
            )()
        ],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert [(operation.path.attribute.name, operation.value) for operation in parsed] == [
        ("department", "Platform"),
        ("organization", "Farnalabs"),
    ]


def test_patch_no_path_extension_object_requires_an_object() -> None:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(
            USER_SCHEMA,
            [type("Op", (), {"op": "replace", "path": None, "value": {ENTERPRISE_USER_SCHEMA_URN: "bad"}})()],
            extensions=(ENTERPRISE_USER_SCHEMA,),
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_no_path_extension_object_rejects_non_string_attribute_key() -> None:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(
            USER_SCHEMA,
            [type("Op", (), {"op": "replace", "path": None, "value": {ENTERPRISE_USER_SCHEMA_URN: {1: "x"}}})()],
            extensions=(ENTERPRISE_USER_SCHEMA,),
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_extension_prefix_limits_resolution_to_that_existing_schema() -> None:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(
            USER_SCHEMA,
            [type("Op", (), {"op": "replace", "path": f"{USER_SCHEMA_URN}:department", "value": "Platform"})()],
            extensions=(ENTERPRISE_USER_SCHEMA,),
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_PATH  # type: ignore[index]


def test_patch_extension_manager_ref_sets_the_stored_manager_value() -> None:
    account = _Account()
    manager_id = uuid.uuid4()
    _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": f"{ENTERPRISE_USER_SCHEMA_URN}:manager.$ref",
                    "value": f"{BASE_URL}/scim/v2/Users/{manager_id}",
                },
            )()
        ],
    )
    assert account.scim_manager_value == str(manager_id)  # type: ignore[attr-defined]


def test_patch_extension_unknown_attribute_is_invalid_path() -> None:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(
            USER_SCHEMA,
            [type("Op", (), {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:unknown", "value": "x"})()],
            extensions=(ENTERPRISE_USER_SCHEMA,),
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_PATH  # type: ignore[index]


def test_patch_mixed_case_paths_and_value_objects_are_canonicalised() -> None:
    account = _Account()
    other = uuid.uuid4()
    outcome = _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": "NAME",
                    "value": {"GIVENNAME": "Case", "FAMILYNAME": "Test"},
                },
            )(),
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": "EMAILS",
                    "value": [{"VALUE": "mixed@example.com", "TYPE": "home", "PRIMARY": True}],
                },
            )(),
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": ENTERPRISE_USER_SCHEMA_URN.upper(),
                    "value": {"DEPARTMENT": "Platform", "MANAGER": {"VALUE": str(other)}},
                },
            )(),
        ],
    )
    assert outcome.attributes_changed is True
    assert account.scim_name_given == "Case"  # type: ignore[attr-defined]
    assert account.scim_name_family == "Test"  # type: ignore[attr-defined]
    assert account.scim_emails == [{"value": "mixed@example.com", "type": "home", "primary": True}]  # type: ignore[attr-defined]
    assert account.scim_department == "Platform"  # type: ignore[attr-defined]
    assert account.scim_manager_value == str(other)  # type: ignore[attr-defined]


def test_patch_no_path_mixed_case_value_object_is_canonicalised() -> None:
    account = _Account()
    outcome = _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": None,
                    "value": {"DISPLAYNAME": "No Path", "NAME": {"GIVENNAME": "No"}},
                },
            )(),
        ],
    )
    assert outcome.attributes_changed is True
    assert account.scim_display_name == "No Path"  # type: ignore[attr-defined]
    assert account.scim_name_given == "No"  # type: ignore[attr-defined]


@pytest.mark.parametrize("manager_ref", ["/", "https://control.example/scim/v2/Users/"])
def test_patch_manager_ref_invalid_value_is_rejected(manager_ref: str) -> None:
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [type("Op", (), {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:manager.$ref", "value": manager_ref})()],
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_manager_ref_overlong_value_is_rejected() -> None:
    account = _Account()
    overlong = "https://control.example/scim/v2/Users/" + "x" * (SCIM_STRING_MAX_LENGTH + 1)
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [type("Op", (), {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:manager.$ref", "value": overlong})()],
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_manager_object_with_only_ref_sets_the_manager_value() -> None:
    account = _Account()
    other = uuid.uuid4()
    _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": "manager",
                    "value": {"$REF": f"{BASE_URL}/scim/v2/Users/{other}"},
                },
            )()
        ],
    )
    assert account.scim_manager_value == str(other)  # type: ignore[attr-defined]


def test_patch_manager_object_with_invalid_ref_is_rejected() -> None:
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [type("Op", (), {"op": "replace", "path": "manager", "value": {"$ref": "/"}})()],
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_manager_display_name_is_read_only_mutability() -> None:
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [
                type(
                    "Op",
                    (),
                    {
                        "op": "replace",
                        "path": None,
                        "value": {ENTERPRISE_USER_SCHEMA_URN: {"manager": {"displayName": "x"}}},
                    },
                )(),
            ],
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_MUTABILITY  # type: ignore[index]


def test_patch_sets_display_name_and_all_name_parts() -> None:
    account = _Account()
    outcome = _apply(
        account,
        [
            type("Op", (), {"op": "replace", "path": "displayName", "value": "Display"})(),
            type("Op", (), {"op": "replace", "path": "name.formatted", "value": "Formatted"})(),
            type("Op", (), {"op": "replace", "path": "name.givenName", "value": "Jane"})(),
            type("Op", (), {"op": "replace", "path": "name.middleName", "value": "Q"})(),
            type("Op", (), {"op": "replace", "path": "name.familyName", "value": "Doe"})(),
        ],
    )
    assert outcome.attributes_changed is True
    assert account.scim_display_name == "Display"  # type: ignore[attr-defined]
    assert account.scim_name_given == "Jane"  # type: ignore[attr-defined]
    assert account.scim_name_middle == "Q"  # type: ignore[attr-defined]
    assert account.scim_name_family == "Doe"  # type: ignore[attr-defined]
    assert account.scim_name_formatted is None  # type: ignore[attr-defined]
    assert account.display_name == "Jane Doe"


def test_patch_name_part_change_clears_stale_formatted_name() -> None:
    account = _Account(display_name="Patched Name")
    account.scim_display_name = "Patched Name"  # type: ignore[attr-defined]
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_middle = "Q"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    account.scim_name_formatted = "Jane Q. Doe"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "replace", "path": "name.givenName", "value": "Janet"})()])
    assert account.scim_name_given == "Janet"  # type: ignore[attr-defined]
    assert account.scim_name_formatted is None  # type: ignore[attr-defined]
    assert account.display_name == "Janet Doe"


@pytest.mark.parametrize(
    "attributes",
    [
        pytest.param({"scim_name_formatted": "Janet Q. Doe"}, id="formatted"),
        pytest.param({"scim_name_given": "Janet", "scim_name_family": "Doe"}, id="given-family"),
        pytest.param({}, id="email-fallback"),
        pytest.param({"email": ""}, id="empty-fallback"),
    ],
)
def test_patch_remove_display_name_marks_unassigned_without_rederiving(
    attributes: dict[str, str],
) -> None:
    account = _Account(display_name="Stale Name")
    account.scim_display_name = "Stale Name"  # type: ignore[attr-defined]
    for attribute, value in attributes.items():
        setattr(account, attribute, value)
    _apply(account, [type("Op", (), {"op": "remove", "path": "displayName"})()])
    assert account.scim_display_name is None  # type: ignore[attr-defined]
    assert account.display_name == "Stale Name"
    assert account.scim_unassigned == ["displayName"]  # type: ignore[attr-defined]


def test_patch_name_parts_combined_over_the_bound_is_invalid_value() -> None:
    given = "g" * SCIM_STRING_MAX_LENGTH
    family = "f" * SCIM_STRING_MAX_LENGTH
    account = _Account(display_name="")
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [
                type("Op", (), {"op": "replace", "path": "name.givenName", "value": given})(),
                type("Op", (), {"op": "replace", "path": "name.familyName", "value": family})(),
            ],
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]
    assert account.display_name == given


def test_patch_name_object_combined_over_the_bound_is_invalid_value() -> None:
    given = "g" * SCIM_STRING_MAX_LENGTH
    family = "f" * SCIM_STRING_MAX_LENGTH
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(
            account,
            [type("Op", (), {"op": "replace", "path": "name", "value": {"givenName": given, "familyName": family}})()],
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]
    assert account.display_name == "Jane Doe"


def test_patch_remove_display_name_preserves_account_display_name_with_long_name_parts() -> None:
    given = "g" * SCIM_STRING_MAX_LENGTH
    family = "f" * SCIM_STRING_MAX_LENGTH
    account = _Account()
    account.scim_display_name = "Stale Name"  # type: ignore[attr-defined]
    account.scim_name_given = given  # type: ignore[attr-defined]
    account.scim_name_family = family  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "remove", "path": "displayName"})()])
    assert account.display_name == "Jane Doe"
    assert account.scim_unassigned == ["displayName"]  # type: ignore[attr-defined]


def test_patch_remove_display_name_preserves_account_display_name_with_long_email() -> None:
    email = "e" * USERNAME_MAX_LENGTH
    account = _Account(email=email)
    account.scim_display_name = "Stale Name"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "remove", "path": "displayName"})()])
    assert account.display_name == "Jane Doe"
    assert account.scim_unassigned == ["displayName"]  # type: ignore[attr-defined]


def test_patch_removes_display_name_and_name_parts() -> None:
    account = _Account()
    account.scim_display_name = "Display"  # type: ignore[attr-defined]
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_middle = "Q"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    account.scim_name_formatted = "Jane Q Doe"  # type: ignore[attr-defined]
    _apply(
        account,
        [
            type("Op", (), {"op": "remove", "path": "displayName"})(),
            type("Op", (), {"op": "remove", "path": "name.middleName"})(),
            type("Op", (), {"op": "remove", "path": "name.givenName"})(),
            type("Op", (), {"op": "remove", "path": "name.familyName"})(),
            type("Op", (), {"op": "remove", "path": "name.formatted"})(),
        ],
    )
    assert account.scim_display_name is None  # type: ignore[attr-defined]
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_name_middle is None  # type: ignore[attr-defined]
    assert account.scim_name_family is None  # type: ignore[attr-defined]
    assert account.scim_name_formatted is None  # type: ignore[attr-defined]
    assert "displayName" in account.scim_unassigned  # type: ignore[attr-defined]
    assert "name" in account.scim_unassigned  # type: ignore[attr-defined]


def test_patch_name_object_add_merges_and_replace_resets() -> None:
    account = _Account(display_name="Jane Doe")
    _apply(account, [type("Op", (), {"op": "add", "path": "name", "value": {"middleName": "Q", "familyName": "Smith"}})()])
    assert account.scim_name_given == "Jane"  # type: ignore[attr-defined]
    assert account.scim_name_middle == "Q"  # type: ignore[attr-defined]
    assert account.scim_name_family == "Smith"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "replace", "path": "name", "value": {"formatted": "Custom"}})()])
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_name_family is None  # type: ignore[attr-defined]
    assert account.scim_name_formatted == "Custom"  # type: ignore[attr-defined]
    assert account.display_name == "Custom"


def test_patch_name_object_add_clears_stale_formatted_name() -> None:
    account = _Account(display_name="Jane Q. Doe")
    account.scim_display_name = "Jane Q. Doe"  # type: ignore[attr-defined]
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_middle = "Q"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    account.scim_name_formatted = "Jane Q. Doe"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "add", "path": "name", "value": {"givenName": "Janet"}})()])
    assert account.scim_name_given == "Janet"  # type: ignore[attr-defined]
    assert account.scim_name_formatted is None  # type: ignore[attr-defined]
    assert account.display_name == "Janet Doe"
    _apply(account, [type("Op", (), {"op": "remove", "path": "displayName"})()])
    assert account.scim_display_name is None  # type: ignore[attr-defined]
    assert account.display_name == "Janet Doe"


def test_patch_name_remove_clears_everything_and_marks_name_unassigned() -> None:
    account = _Account()
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "remove", "path": "name"})()])
    assert account.display_name == "Jane Doe"
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name"]  # type: ignore[attr-defined]


def test_patch_emails_replace_add_remove_and_value_filter() -> None:
    account = _Account(email="jane@example.com")
    _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "replace",
                    "path": "emails",
                    "value": [
                        {"value": "jane@example.com", "type": "work", "primary": True},
                        {"value": "jane.home@example.com", "type": "home"},
                    ],
                },
            )()
        ],
    )
    assert account.scim_emails == [  # type: ignore[attr-defined]
        {"value": "jane@example.com", "type": "work", "primary": True},
        {"value": "jane.home@example.com", "type": "home", "primary": False},
    ]
    _apply(
        account,
        [
            type(
                "Op",
                (),
                {
                    "op": "add",
                    "path": "emails",
                    "value": [
                        {"value": "jane.home@example.com", "type": "home"},
                        {"value": "new@example.com", "type": "other"},
                    ],
                },
            )()
        ],
    )
    values = [entry["value"] for entry in account.scim_emails]  # type: ignore[attr-defined]
    assert values == ["jane@example.com", "jane.home@example.com", "new@example.com"]
    _apply(account, [type("Op", (), {"op": "remove", "path": 'emails[value eq "NEW@example.com"]'})()])
    values = [entry["value"] for entry in account.scim_emails]  # type: ignore[attr-defined]
    assert values == ["jane@example.com", "jane.home@example.com"]
    _apply(account, [type("Op", (), {"op": "remove", "path": "emails"})()])
    assert account.scim_emails is None  # type: ignore[attr-defined]


def test_patch_emails_add_without_stored_list_uses_incoming_values() -> None:
    account = _Account(email="jane@example.com")
    _apply(account, [type("Op", (), {"op": "add", "path": "emails", "value": [{"value": "extra@example.com"}]})()])
    assert account.scim_emails == [{"value": "extra@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]


def test_patch_emails_value_filter_on_unset_derived_list() -> None:
    account = _Account(email="jane@example.com")
    _apply(account, [type("Op", (), {"op": "remove", "path": 'emails[value eq "other@example.com"]'})()])
    assert account.scim_emails == [{"value": "jane@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]


def test_patch_emails_value_filter_matches_type_sub_attribute() -> None:
    account = _Account()
    account.scim_emails = [  # type: ignore[attr-defined]
        {"value": "work@example.com", "type": "work", "primary": True},
        {"value": "home@example.com", "type": "home", "primary": False},
    ]
    _apply(account, [type("Op", (), {"op": "remove", "path": 'emails[type eq "HOME"]'})()])
    assert account.scim_emails == [{"value": "work@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]


def test_patch_emails_value_filter_matches_primary_sub_attribute() -> None:
    account = _Account()
    account.scim_emails = [  # type: ignore[attr-defined]
        {"value": "work@example.com", "type": "work", "primary": True},
        {"value": "home@example.com", "type": "home", "primary": False},
    ]
    _apply(account, [type("Op", (), {"op": "remove", "path": 'emails[primary eq "true"]'})()])
    assert account.scim_emails == [{"value": "home@example.com", "type": "home", "primary": True}]  # type: ignore[attr-defined]


def test_patch_emails_add_demotes_new_primary_when_one_exists() -> None:
    account = _Account()
    account.scim_emails = [  # type: ignore[attr-defined]
        {"value": "main@example.com", "type": "work", "primary": True},
        {"value": "home@example.com", "type": "home", "primary": False},
    ]
    _apply(
        account,
        [type("Op", (), {"op": "add", "path": "emails", "value": [{"value": "new@example.com", "type": "other", "primary": True}]})()],
    )
    assert account.scim_emails == [  # type: ignore[attr-defined]
        {"value": "main@example.com", "type": "work", "primary": True},
        {"value": "home@example.com", "type": "home", "primary": False},
        {"value": "new@example.com", "type": "other", "primary": False},
    ]


def test_patch_emails_replace_empty_clears_stored_list_and_marks_unassigned() -> None:
    account = _Account()
    account.scim_emails = [{"value": "a@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "replace", "path": "emails", "value": []})()])
    assert account.scim_emails is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["emails"]  # type: ignore[attr-defined]


def test_patch_current_emails_empty_when_account_email_missing() -> None:
    account = _Account(email="")
    account.scim_emails = None  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "add", "path": "emails", "value": [{"value": "x@example.com"}]})()])
    assert account.scim_emails == [{"value": "x@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]


def test_patch_enterprise_scalar_attributes_and_remove() -> None:
    account = _Account()
    _apply(
        account,
        [
            type("Op", (), {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:department", "value": "Platform"})(),
            type("Op", (), {"op": "replace", "path": "division", "value": "Engineering"})(),
            type("Op", (), {"op": "replace", "path": "organization", "value": "Farnalabs"})(),
            type("Op", (), {"op": "replace", "path": "employeeNumber", "value": "E-42"})(),
        ],
    )
    assert account.scim_department == "Platform"  # type: ignore[attr-defined]
    assert account.scim_division == "Engineering"  # type: ignore[attr-defined]
    assert account.scim_organization == "Farnalabs"  # type: ignore[attr-defined]
    assert account.scim_employee_number == "E-42"  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "remove", "path": "department"})()])
    assert account.scim_department is None  # type: ignore[attr-defined]


def test_patch_manager_value_object_sub_attribute_and_remove() -> None:
    account = _Account()
    _apply(account, [type("Op", (), {"op": "replace", "path": "manager", "value": {"value": str(USER_ID)}})()])
    assert account.scim_manager_value == str(USER_ID)  # type: ignore[attr-defined]
    other = uuid.uuid4()
    _apply(account, [type("Op", (), {"op": "replace", "path": "manager.value", "value": str(other)})()])
    assert account.scim_manager_value == str(other)  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "remove", "path": "manager"})()])
    assert account.scim_manager_value is None  # type: ignore[attr-defined]


def test_patch_manager_empty_object_is_invalid_value() -> None:
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(account, [type("Op", (), {"op": "replace", "path": "manager", "value": {}})()])
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_patch_manager_value_empty_string_clears_value() -> None:
    account = _Account()
    account.scim_manager_value = str(USER_ID)  # type: ignore[attr-defined]
    _apply(account, [type("Op", (), {"op": "replace", "path": "manager.value", "value": ""})()])
    assert account.scim_manager_value is None  # type: ignore[attr-defined]


def test_patch_unknown_attribute_still_rejected() -> None:
    account = _Account()
    with pytest.raises(HTTPException) as exc_info:
        _apply(account, [type("Op", (), {"op": "replace", "path": "unknown", "value": "x"})()])
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_PATH  # type: ignore[index]


# ── Validation of the extension object ───────────────────────────────


def test_validate_resource_request_accepts_extension_payload() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {"department": "Platform", "manager": {"value": str(USER_ID)}},
            },
        )
        is None
    )


def test_validate_resource_request_rejects_non_object_extension() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_request(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", ENTERPRISE_USER_SCHEMA_URN: "not-an-object"},
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_validate_resource_request_ignores_read_only_manager_display_name() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {"manager": {"displayName": "Manager"}},
            },
        )
        is None
    )


@pytest.mark.parametrize(
    "extension",
    [
        pytest.param({"department": 123}, id="string-attribute-non-string"),
        pytest.param({"manager": "not-an-object"}, id="complex-attribute-non-object"),
        pytest.param({"manager": {"value": 123}}, id="complex-sub-attribute-non-string"),
    ],
)
def test_validate_resource_request_rejects_wrongly_typed_extension_values(extension: dict[str, object]) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_request(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", ENTERPRISE_USER_SCHEMA_URN: extension},
        )
    assert exc_info.value.detail["scimType"] == SCIM_TYPE_INVALID_VALUE  # type: ignore[index]


def test_validate_resource_request_accepts_case_varied_and_ignores_read_only_manager_display_name() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {
                    "DEPARTMENT": "Platform",
                    "manager": {"value": str(USER_ID), "$ref": "ignored", "displayName": "Manager"},
                },
            },
        )
        is None
    )


def test_validate_resource_request_accepts_case_insensitive_extension_urn_key() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", ENTERPRISE_USER_SCHEMA_URN.lower(): {"department": "P"}},
        )
        is None
    )


# ── CRUD helpers ─────────────────────────────────────────────────────


def test_attributes_from_account_treats_non_string_and_non_list_values_as_unset() -> None:
    account = MagicMock()
    assert scim_user_attributes_from_account(account) == ScimUserAttributes()


def test_attributes_from_account_extracts_emails_and_strings() -> None:
    account = make_user(
        scim_display_name="Display",
        scim_name_given="Jane",
        scim_emails=[{"value": "a@example.com", "type": "work", "primary": True}, "skip"],
        scim_unassigned=["displayName", "name", 123],
    )
    attributes = scim_user_attributes_from_account(account)
    assert attributes.display_name == "Display"
    assert attributes.name_given == "Jane"
    assert attributes.emails == [{"value": "a@example.com", "type": "work", "primary": True}]
    assert attributes.unassigned == ["displayName", "name"]


async def test_set_user_attributes_writes_every_column_and_refreshes() -> None:
    session = make_mock_session()
    membership = make_membership()
    membership.scim_emails = None
    membership.scim_manager_value = None
    membership.scim_created_at = NOW
    membership.scim_updated_at = NOW
    with patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=membership)):
        result = await scim_set_user_attributes(
            session,
            org_id=ORG_ID,
            account_id=USER_ID,
            attributes=ScimUserAttributes(
                display_name="Display",
                name_given="Jane",
                name_middle="Q",
                name_family="Doe",
                name_formatted="Jane Q. Doe",
                emails=[{"value": "a@example.com", "type": "work", "primary": True}],
                department="Platform",
                division="Engineering",
                organization="Farnalabs",
                employee_number="E-42",
                manager_value=str(USER_ID),
                unassigned=["name", "emails"],
            ),
        )
    assert result is membership
    assert membership.scim_display_name == "Display"
    assert membership.scim_name_given == "Jane"
    assert membership.scim_name_middle == "Q"
    assert membership.scim_name_family == "Doe"
    assert membership.scim_name_formatted == "Jane Q. Doe"
    assert membership.scim_emails == [{"value": "a@example.com", "type": "work", "primary": True}]
    assert membership.scim_department == "Platform"
    assert membership.scim_division == "Engineering"
    assert membership.scim_organization == "Farnalabs"
    assert membership.scim_employee_number == "E-42"
    assert membership.scim_manager_value == str(USER_ID)
    assert membership.scim_unassigned == ["emails", "name"]
    session.flush.assert_awaited_once()
    session.refresh.assert_awaited_once_with(membership)


async def test_set_user_attributes_without_membership_fails_loud() -> None:
    session = make_mock_session()
    with (
        patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=None)),
        pytest.raises(ValueError, match="has no membership"),
    ):
        await scim_set_user_attributes(session, org_id=ORG_ID, account_id=USER_ID, attributes=ScimUserAttributes())


async def test_load_user_profile_stamps_membership_and_skips_missing() -> None:
    account = make_user()
    membership = make_membership()
    membership.scim_display_name = "Display"
    membership.scim_external_id = "ext"
    membership.created_at = NOW
    membership.updated_at = NOW
    session = make_mock_session()
    with patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=membership)):
        await scim_load_user_profile(session, ORG_ID, account)
    assert account.scim_display_name == "Display"
    assert account.scim_external_id == "ext"
    forbidden = MagicMock()
    forbidden.id = "not-a-uuid"
    await scim_load_user_profile(session, ORG_ID, forbidden)
    empty_account = make_user()
    with patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=None)):
        await scim_load_user_profile(session, ORG_ID, empty_account)
    assert scim_user_attributes_from_account(empty_account) == ScimUserAttributes()


def test_stamp_timestamps_ignores_non_datetime_values() -> None:
    account = MagicMock()
    account.scim_created_at = "old"
    account.scim_updated_at = "old"
    membership = MagicMock()
    membership.created_at = "not-a-datetime"
    membership.updated_at = NOW
    scim_stamp_user_timestamps(account, membership)
    assert account.scim_created_at == "old"
    assert account.scim_updated_at == NOW


def test_stamp_timestamps_uses_deactivated_at_when_newer() -> None:
    deactivated = datetime(2025, 1, 2, tzinfo=UTC)
    account = MagicMock()
    account.scim_created_at = None
    account.scim_updated_at = None
    membership = MagicMock()
    membership.created_at = NOW
    membership.updated_at = NOW
    membership.deactivated_at = deactivated
    scim_stamp_user_timestamps(account, membership)
    assert account.scim_created_at == NOW
    assert account.scim_updated_at == deactivated


def test_stamp_timestamps_ignores_membership_without_real_timestamps() -> None:
    account = MagicMock()
    account.scim_created_at = "old"
    account.scim_updated_at = "old"
    membership = MagicMock()
    membership.created_at = "bad"
    membership.updated_at = "bad"
    membership.deactivated_at = None
    scim_stamp_user_timestamps(account, membership)
    assert account.scim_created_at == "old"
    assert account.scim_updated_at == "old"


async def test_refresh_user_timestamps_uses_deactivated_at() -> None:
    deactivated = datetime(2025, 1, 2, tzinfo=UTC)
    account = make_user(scim_created_at=None, scim_updated_at=None)
    membership = make_membership()
    membership.created_at = NOW
    membership.updated_at = NOW
    membership.deactivated_at = deactivated
    result = MagicMock()
    result.scalar_one_or_none.return_value = membership
    session = make_mock_session()
    session.execute = AsyncMock(return_value=result)
    await scim_refresh_user_timestamps(session, org_id=ORG_ID, account=account)
    assert account.scim_created_at == NOW
    assert account.scim_updated_at == deactivated


async def test_refresh_user_timestamps_stamps_and_handles_absent_rows() -> None:
    updated = datetime(2025, 1, 2, tzinfo=UTC)
    session = make_mock_session()
    membership = make_membership()
    membership.created_at = NOW
    membership.updated_at = updated
    result = MagicMock()
    result.scalar_one_or_none.return_value = membership
    session.execute = AsyncMock(return_value=result)
    account = make_user(scim_created_at=None, scim_updated_at=None)

    await scim_refresh_user_timestamps(session, org_id=ORG_ID, account=account)
    assert account.scim_created_at == NOW
    assert account.scim_updated_at == updated

    invalid = MagicMock()
    invalid.id = "not-a-uuid"
    await scim_refresh_user_timestamps(session, org_id=ORG_ID, account=invalid)
    assert session.execute.await_count == 1

    result.scalar_one_or_none.return_value = None
    await scim_refresh_user_timestamps(session, org_id=ORG_ID, account=account)
    assert session.execute.await_count == 2
    assert account.scim_updated_at == updated


async def test_user_groups_map_returns_empty_without_ids() -> None:
    session = make_mock_session()
    result = await scim_user_groups_map(session, ORG_ID, [])
    assert not result
    session.execute.assert_not_awaited()


async def test_user_groups_map_groups_rows_per_account() -> None:
    session = make_mock_session()
    first_team = uuid.uuid4()
    second_team = uuid.uuid4()
    other_account = uuid.uuid4()
    result = MagicMock()
    result.all.return_value = [
        (USER_ID, first_team, "Alpha"),
        (USER_ID, second_team, "Beta"),
        (other_account, second_team, "Beta"),
    ]
    session.execute = AsyncMock(return_value=result)
    groups = await scim_user_groups_map(session, ORG_ID, [USER_ID, other_account])
    assert groups[USER_ID] == [ScimGroupRef(first_team, "Alpha"), ScimGroupRef(second_team, "Beta")]
    assert groups[other_account] == [ScimGroupRef(second_team, "Beta")]
    session.execute.assert_awaited_once()


async def test_manager_display_map_skips_invalid_values_and_resolves_display_names() -> None:
    session = make_mock_session()
    unresolved = await scim_user_manager_display_map(session, ORG_ID, [None, "", "not-a-uuid"])
    assert not unresolved
    session.execute.assert_not_awaited()
    fallback_id = uuid.uuid4()
    non_string_id = uuid.uuid4()
    nameless_id = uuid.uuid4()
    unassigned_id = uuid.uuid4()
    result = MagicMock()
    result.all.return_value = [
        (USER_ID, "Account Display", "SCIM Display", None),
        (fallback_id, "Fallback Display", None, None),
        (non_string_id, "Non String SCIM", 123, None),
        (nameless_id, None, None, None),
        (unassigned_id, "Account Display", None, ["displayName"]),
    ]
    session.execute = AsyncMock(return_value=result)
    resolved = await scim_user_manager_display_map(
        session,
        ORG_ID,
        [str(USER_ID), str(fallback_id), str(non_string_id), str(nameless_id), str(unassigned_id)],
    )
    assert resolved[str(USER_ID)] == "SCIM Display"
    assert resolved[str(fallback_id)] == "Fallback Display"
    assert resolved[str(non_string_id)] == "Non String SCIM"
    assert str(nameless_id) not in resolved
    assert str(unassigned_id) not in resolved


# ── Routes: create / replace / patch round-trip ──────────────────────


def _user_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
        "userName": "jane@example.com",
        "displayName": "Display Name",
        "name": {"formatted": "Jane Q. Doe", "givenName": "Jane", "middleName": "Q", "familyName": "Doe"},
        "emails": [
            {"value": "jane@example.com", "type": "work", "primary": True},
            {"value": "jane.home@example.com", "type": "home", "primary": False},
        ],
        ENTERPRISE_USER_SCHEMA_URN: {
            "department": "Platform",
            "division": "Engineering",
            "organization": "Farnalabs",
            "employeeNumber": "E-42",
            "manager": {"value": str(USER_ID)},
        },
        "active": True,
    }
    body.update(overrides)
    return body


def test_create_user_persists_and_echoes_attributes(scim_client: Callable[..., TestClient]) -> None:
    created = make_user()
    membership = make_membership()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
        patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post("/scim/v2/Users", json=_user_body(), headers=AUTH_HEADERS)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["displayName"] == "Display Name"
    assert body["name"]["middleName"] == "Q"
    assert body["emails"][1] == {"value": "jane.home@example.com", "type": "home", "primary": False}
    assert body[ENTERPRISE_USER_SCHEMA_URN]["department"] == "Platform"
    assert body[ENTERPRISE_USER_SCHEMA_URN]["manager"] == {
        "value": str(USER_ID),
        "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}",
        "displayName": "Manager",
    }
    assert ENTERPRISE_USER_SCHEMA_URN in body["schemas"]
    assert not body["groups"]
    written = set_attrs.await_args.kwargs["attributes"]
    assert written.manager_value == str(USER_ID)
    assert written.name_middle == "Q"
    assert len(written.emails or []) == 2


def test_create_user_rejects_combined_overlength_name_parts_with_invalid_value(
    scim_client: Callable[..., TestClient],
) -> None:
    created = make_user()
    membership = make_membership()
    given = "g" * SCIM_STRING_MAX_LENGTH
    family = "f" * SCIM_STRING_MAX_LENGTH
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)) as create_mock,
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post(
            "/scim/v2/Users",
            json=_user_body(displayName=None, name={"givenName": given, "familyName": family}),
            headers=AUTH_HEADERS,
        )
    assert_scim_error(resp, 400, scim_type="invalidValue")
    create_mock.assert_not_awaited()


def test_create_user_bounds_derived_display_name_for_overlength_user_name_fallback(
    scim_client: Callable[..., TestClient],
) -> None:
    created = make_user()
    membership = make_membership()
    user_name = "u" * USERNAME_MAX_LENGTH
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)) as create_mock,
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post(
            "/scim/v2/Users",
            json=_user_body(userName=user_name, displayName=None, name=None),
            headers=AUTH_HEADERS,
        )
    assert resp.status_code == 201, resp.text
    assert create_mock.await_args.kwargs["display_name"] == user_name[:SCIM_STRING_MAX_LENGTH]


def test_create_user_idempotent_echoes_existing_attributes(scim_client: Callable[..., TestClient]) -> None:
    existing = make_user()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_load_user_profile", new=AsyncMock()),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create_mock,
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post("/scim/v2/Users", json=_user_body(externalId="ext-1"), headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["displayName"] == existing.display_name
    create_mock.assert_not_awaited()


def test_get_user_returns_persisted_attributes_groups_and_manager(scim_client: Callable[..., TestClient]) -> None:
    group_id = uuid.uuid4()
    user = make_user(
        scim_display_name="Display",
        scim_name_middle="Q",
        scim_manager_value=str(USER_ID),
        scim_department="Platform",
        scim_emails=[{"value": "jane@example.com", "type": "work", "primary": True}],
    )
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch(
            "farna.api.routes.scim.scim_user_groups_map",
            new=AsyncMock(return_value={USER_ID: [ScimGroupRef(group_id, "Engineering")]}),
        ),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["displayName"] == "Display"
    assert body["groups"][0]["display"] == "Engineering"
    assert body[ENTERPRISE_USER_SCHEMA_URN]["manager"]["displayName"] == "Manager"


def test_get_user_manager_ref_is_echoed_without_display_name_when_not_a_member(
    scim_client: Callable[..., TestClient],
) -> None:
    user = make_user(scim_manager_value=str(USER_ID))
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()[ENTERPRISE_USER_SCHEMA_URN]["manager"] == {
        "value": str(USER_ID),
        "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}",
    }


def test_get_user_without_attributes_uses_fallbacks(scim_client: Callable[..., TestClient]) -> None:
    user = make_user()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["emails"] == [{"value": "jane@example.com", "type": "work", "primary": True}]


def test_list_users_projects_attributes_and_resolves_groups_and_managers_in_bulk(scim_client: Callable[..., TestClient]) -> None:
    second_id = uuid.uuid4()
    group_id = uuid.uuid4()
    first = make_user(id=USER_ID, scim_manager_value=str(second_id), scim_department="Platform")
    second = make_user(id=second_id, email="second@example.com", display_name="Second User")
    client = scim_client()
    groups_mock = AsyncMock(return_value={USER_ID: [ScimGroupRef(group_id, "Engineering")]})
    managers_mock = AsyncMock(return_value={str(second_id): "Second User"})
    with (
        patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(return_value=([first, second], 2))),
        patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={USER_ID: True, second_id: True})),
        patch("farna.api.routes.scim.scim_user_groups_map", new=groups_mock),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=managers_mock),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    resources = resp.json()["Resources"]
    assert resources[0]["groups"][0]["value"] == str(group_id)
    assert resources[0][ENTERPRISE_USER_SCHEMA_URN]["manager"]["displayName"] == "Second User"
    assert groups_mock.await_args.args[2] == [USER_ID, second_id]
    assert managers_mock.await_args.args[2] == [str(second_id), None]


def test_get_user_projection_honours_attributes_and_excluded_attributes(
    scim_client: Callable[..., TestClient],
) -> None:
    user = make_user(
        scim_display_name="Display",
        scim_name_given="Jane",
        scim_name_middle="Q",
        scim_name_family="Doe",
        scim_name_formatted="Jane Q. Doe",
        scim_emails=[{"value": "jane@example.com", "type": "work", "primary": True}],
        scim_department="Platform",
        scim_division="Engineering",
        scim_manager_value=str(USER_ID),
    )
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        included = client.get(
            f"/scim/v2/Users/{USER_ID}",
            params={"attributes": "displayName,name.givenName,emails.value"},
            headers=AUTH_HEADERS,
        )
        excluded = client.get(
            f"/scim/v2/Users/{USER_ID}",
            params={"excludedAttributes": "name,emails,groups,active"},
            headers=AUTH_HEADERS,
        )
    assert included.status_code == 200, included.text
    included_body = included.json()
    assert set(included_body) == {"schemas", "id", "meta", "displayName", "name", "emails"}
    assert included_body["name"] == {"givenName": "Jane"}
    assert included_body["emails"] == [{"value": "jane@example.com"}]
    assert "userName" not in included_body
    assert ENTERPRISE_USER_SCHEMA_URN not in included_body
    assert excluded.status_code == 200, excluded.text
    excluded_body = excluded.json()
    assert "name" not in excluded_body
    assert "emails" not in excluded_body
    assert "groups" not in excluded_body
    assert "active" not in excluded_body
    assert excluded_body["userName"] == "jane@example.com"
    assert excluded_body["meta"]["resourceType"] == "User"


def test_list_users_projection_honours_attributes_and_excluded_attributes(
    scim_client: Callable[..., TestClient],
) -> None:
    user = make_user(
        scim_display_name="Display",
        scim_name_given="Jane",
        scim_name_family="Doe",
        scim_emails=[{"value": "jane@example.com", "type": "work", "primary": True}],
    )
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(return_value=([user], 1))),
        patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={USER_ID: True})),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        included = client.get(
            "/scim/v2/Users",
            params={"attributes": "userName,emails.value"},
            headers=AUTH_HEADERS,
        )
        excluded = client.get(
            "/scim/v2/Users",
            params={"excludedAttributes": "name,emails,active"},
            headers=AUTH_HEADERS,
        )
    assert included.status_code == 200, included.text
    included_body = included.json()
    assert included_body["totalResults"] == 1
    assert included_body["itemsPerPage"] == 1
    assert included_body["startIndex"] == 1
    resource = included_body["Resources"][0]
    assert set(resource) == {"schemas", "id", "meta", "userName", "emails"}
    assert resource["emails"] == [{"value": "jane@example.com"}]
    assert "displayName" not in resource
    assert "name" not in resource
    assert excluded.status_code == 200, excluded.text
    excluded_body = excluded.json()
    assert excluded_body["totalResults"] == 1
    excluded_resource = excluded_body["Resources"][0]
    assert excluded_resource["userName"] == "jane@example.com"
    assert excluded_resource["displayName"] == "Display"
    assert "name" not in excluded_resource
    assert "emails" not in excluded_resource
    assert "active" not in excluded_resource
    assert excluded_resource["meta"]["resourceType"] == "User"


@pytest.mark.parametrize("endpoint", ["/scim/v2/Users", f"/scim/v2/Users/{USER_ID}"])
@pytest.mark.parametrize("parameter", ["attributes", "excludedAttributes"])
def test_user_read_endpoints_reject_unknown_projection_path_with_invalid_path(
    scim_client: Callable[..., TestClient],
    endpoint: str,
    parameter: str,
) -> None:
    resp = scim_client().get(endpoint, params={parameter: "unknown,nickName"}, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="invalidPath")


def test_replace_user_persists_and_echoes_all_attributes(scim_client: Callable[..., TestClient]) -> None:
    existing = make_user()
    updated = make_user()
    membership = make_membership()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_update_user", new=AsyncMock(return_value=updated)),
        patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=_user_body(), headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["displayName"] == "Display Name"
    assert body[ENTERPRISE_USER_SCHEMA_URN]["division"] == "Engineering"
    assert body[ENTERPRISE_USER_SCHEMA_URN]["manager"]["displayName"] == "Manager"
    written = set_attrs.await_args.kwargs["attributes"]
    assert written.department == "Platform"
    assert written.name_middle == "Q"


def test_replace_user_with_active_false_still_persists_attributes(scim_client: Callable[..., TestClient]) -> None:
    existing = make_user()
    deactivated = make_user()
    membership = make_membership()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(return_value=deactivated)),
        patch("farna.api.routes.scim.assert_not_last_admin", new=AsyncMock()),
        patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
        patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=_user_body(active=False), headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["active"] is False
    assert set_attrs.await_args.kwargs["attributes"].display_name == "Display Name"


def test_patch_user_persists_and_echoes_new_attributes(scim_client: Callable[..., TestClient]) -> None:
    existing = make_user()
    membership = make_membership()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [
            {"op": "replace", "path": "displayName", "value": "Patched Display"},
            {"op": "replace", "path": "name.givenName", "value": "Janet"},
            {"op": "replace", "path": "name.middleName", "value": "Q"},
            {"op": "replace", "path": "emails", "value": [{"value": "janet@example.com", "type": "work", "primary": True}]},
            {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:department", "value": "Platform"},
            {"op": "replace", "path": "manager", "value": {"value": str(USER_ID)}},
        ],
    }
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    echoed = resp.json()
    assert echoed["displayName"] == "Patched Display"
    assert echoed["name"]["givenName"] == "Janet"
    assert echoed["name"]["middleName"] == "Q"
    assert echoed["emails"] == [{"value": "janet@example.com", "type": "work", "primary": True}]
    assert echoed[ENTERPRISE_USER_SCHEMA_URN]["department"] == "Platform"
    assert echoed[ENTERPRISE_USER_SCHEMA_URN]["manager"]["displayName"] == "Manager"
    written = set_attrs.await_args.kwargs["attributes"]
    assert written.display_name == "Patched Display"
    assert written.name_given == "Janet"
    assert written.name_middle == "Q"
    assert written.department == "Platform"
    assert written.manager_value == str(USER_ID)


def test_patch_user_without_attribute_ops_does_not_write_attributes(scim_client: Callable[..., TestClient]) -> None:
    existing = make_user()
    client = scim_client()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "userName", "value": "renamed@example.com"}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock()) as set_attrs,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    set_attrs.assert_not_awaited()
    assert resp.json()["userName"] == "renamed@example.com"


def test_patch_user_external_id_only_refreshes_meta_timestamp(scim_client: Callable[..., TestClient]) -> None:
    updated = datetime(2025, 1, 2, tzinfo=UTC)
    existing = make_user(scim_created_at=NOW, scim_updated_at=NOW)
    client = scim_client()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "externalId", "value": "idp-ext-1"}],
    }

    async def _refresh(_session: object, *, org_id: object, account: object) -> None:
        assert org_id == ORG_ID
        account.scim_updated_at = updated  # type: ignore[attr-defined]

    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
        patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()) as set_external_id,
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock()) as set_attrs,
        patch("farna.api.routes.scim.scim_refresh_user_timestamps", new=AsyncMock(side_effect=_refresh)) as refresh,
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["meta"]["lastModified"] == updated.isoformat()
    assert resp.json()["externalId"] == "idp-ext-1"
    set_external_id.assert_awaited_once()
    set_attrs.assert_not_awaited()
    refresh.assert_awaited_once()


def test_patch_user_groups_is_mutability_400(scim_client: Callable[..., TestClient]) -> None:
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "groups", "value": [{"value": str(USER_ID)}]}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = scim_client().patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="mutability")


def test_create_user_groups_is_ignored(scim_client: Callable[..., TestClient]) -> None:
    created = make_user()
    membership = make_membership()
    client = scim_client()
    with (
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post(
            "/scim/v2/Users",
            json=_user_body(groups=[{"value": str(USER_ID)}]),
            headers=AUTH_HEADERS,
        )
    assert resp.status_code == 201, resp.text
    assert not resp.json()["groups"]


def test_create_user_read_only_manager_display_name_is_ignored(scim_client: Callable[..., TestClient]) -> None:
    created = make_user()
    membership = make_membership()
    client = scim_client()
    body = _user_body()
    body[ENTERPRISE_USER_SCHEMA_URN] = {"manager": {"displayName": "Manager"}}
    with (
        patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
    ):
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 201, resp.text
    assert ENTERPRISE_USER_SCHEMA_URN not in resp.json()


def test_renderer_coverage_checks_enterprise_schema() -> None:
    assert callable(scim_routes._ENTERPRISE_VALUE_RENDERERS["department"])
    assert set(scim_routes._ENTERPRISE_VALUE_RENDERERS) == {attribute.name for attribute in ENTERPRISE_USER_SCHEMA.attributes}


def test_group_schema_is_unchanged_by_user_extension() -> None:
    assert GROUP_SCHEMA.find("members").implemented is True
