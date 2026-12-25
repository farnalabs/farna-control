"""Unit tests for SCIM request validation against the schema registry (FAR-3222)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from farna.api.scim.validation import (
    canonicalize_named_keys,
    canonicalize_object_keys,
    canonicalize_resource_payload,
    manager_value_from_ref,
    validate_patch_schemas,
    validate_required_attributes,
    validate_resource_request,
    validate_resource_schemas,
)
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA,
    ENTERPRISE_USER_SCHEMA_URN,
    GROUP_SCHEMA,
    GROUP_SCHEMA_URN,
    PATCH_OP_SCHEMA_URN,
    READ_ONLY,
    READ_WRITE,
    SCIM_STRING_MAX_LENGTH,
    TYPE_STRING,
    USER_SCHEMA,
    USER_SCHEMA_URN,
    USERNAME_MAX_LENGTH,
    ScimAttribute,
    ScimSchema,
)

INVALID_VALUE = "invalidValue"


def _assert_error(exc_info: pytest.ExceptionInfo[HTTPException], status_code: int, scim_type: str) -> dict[str, object]:
    assert exc_info.value.status_code == status_code
    detail = exc_info.value.detail
    assert isinstance(detail, dict)
    assert detail["status"] == str(status_code)
    assert detail["scimType"] == scim_type
    return detail


# ── Schema URNs ──────────────────────────────────────────────────────


def test_resource_schemas_accept_the_core_schema_case_insensitively() -> None:
    assert validate_resource_schemas([USER_SCHEMA_URN.upper()], USER_SCHEMA) is None
    assert validate_resource_schemas([GROUP_SCHEMA_URN], GROUP_SCHEMA) is None


def test_resource_schemas_accept_an_extension_declared_for_the_resource() -> None:
    assert validate_resource_schemas([USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN], USER_SCHEMA) is None


def test_resource_schemas_reject_an_empty_list() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_schemas([], USER_SCHEMA)
    detail = _assert_error(exc_info, 400, INVALID_VALUE)
    assert USER_SCHEMA_URN in str(detail["detail"])


def test_resource_schemas_reject_the_other_resource_schema() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_schemas([GROUP_SCHEMA_URN], USER_SCHEMA)
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_resource_schemas_reject_an_unknown_urn() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_schemas([USER_SCHEMA_URN, "urn:example:unknown"], USER_SCHEMA)
    _assert_error(exc_info, 400, INVALID_VALUE)


@pytest.mark.parametrize(
    "schemas",
    [
        pytest.param(USER_SCHEMA_URN, id="string"),
        pytest.param(None, id="none"),
        pytest.param(b"bytes", id="bytes"),
    ],
)
def test_resource_schemas_reject_a_non_array_value(schemas: object) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_schemas(schemas, USER_SCHEMA)
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_resource_schemas_reject_a_non_string_entry() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_schemas([USER_SCHEMA_URN, 7], USER_SCHEMA)
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_patch_schemas_accept_the_patch_op_urn() -> None:
    assert validate_patch_schemas([PATCH_OP_SCHEMA_URN]) is None


def test_patch_schemas_reject_a_resource_schema() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_patch_schemas([USER_SCHEMA_URN])
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_patch_schemas_reject_an_empty_list() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_patch_schemas([])
    detail = _assert_error(exc_info, 400, INVALID_VALUE)
    assert PATCH_OP_SCHEMA_URN in str(detail["detail"])


def test_patch_schemas_reject_a_non_array_value() -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_patch_schemas(PATCH_OP_SCHEMA_URN)
    _assert_error(exc_info, 400, INVALID_VALUE)


# ── Mixed-case write-key canonicalisation ────────────────────────────


def test_canonicalize_resource_payload_canonicalises_user_and_extension_keys() -> None:
    payload = {
        "SCHEMAS": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
        "USERNAME": "Jane@Example.com",
        "DISPLAYNAME": "Jane Doe",
        "NAME": {"GIVENNAME": "Jane", "FamilyName": "Doe"},
        "EMAILS": [{"VALUE": "jane@example.com", "Type": "work", "PRIMARY": True}],
        "ACTIVE": False,
        "EXTERNALID": "IdP-123",
        ENTERPRISE_USER_SCHEMA_URN.upper(): {
            "DEPARTMENT": "Platform",
            "MANAGER": {"VALUE": "00000000-0000-0000-0000-000000000002"},
        },
        "unknownField": {"VALUE": "kept untouched"},
    }
    canonical = canonicalize_resource_payload(payload, USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,))
    assert canonical == {
        "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
        "userName": "Jane@Example.com",
        "displayName": "Jane Doe",
        "name": {"givenName": "Jane", "familyName": "Doe"},
        "emails": [{"value": "jane@example.com", "type": "work", "primary": True}],
        "active": False,
        "externalId": "IdP-123",
        ENTERPRISE_USER_SCHEMA_URN: {
            "department": "Platform",
            "manager": {"value": "00000000-0000-0000-0000-000000000002"},
        },
        "unknownField": {"VALUE": "kept untouched"},
    }


def test_canonicalize_resource_payload_canonicalises_group_member_keys() -> None:
    payload = {
        "SCHEMAS": [GROUP_SCHEMA_URN],
        "DISPLAYNAME": "Engineering",
        "MEMBERS": [{"VALUE": "00000000-0000-0000-0000-000000000002", "$REF": "https://x/Users/2", "TYPE": "User"}],
        "EXTERNALID": "ext-group",
    }
    canonical = canonicalize_resource_payload(payload, GROUP_SCHEMA)
    assert canonical == {
        "schemas": [GROUP_SCHEMA_URN],
        "displayName": "Engineering",
        "members": [{"value": "00000000-0000-0000-0000-000000000002", "$ref": "https://x/Users/2", "type": "User"}],
        "externalId": "ext-group",
    }


def test_canonicalize_helpers_prefer_a_populated_duplicate_over_an_empty_one() -> None:
    payload = {"Name": {}, "name": {"givenName": "Populated"}, "USERNAME": None}
    canonical = canonicalize_resource_payload(payload, USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,))
    assert canonical["name"] == {"givenName": "Populated"}
    assert canonical["userName"] is None
    named = canonicalize_named_keys({"OP": "replace", "Path": "active", "VALUE": False}, {"op": "op", "path": "path", "value": "value"})
    assert named == {"op": "replace", "path": "active", "value": False}
    assert canonicalize_object_keys({"GivenName": "Jane"}, USER_SCHEMA.find("name").sub_attributes) == {"givenName": "Jane"}


def test_canonicalize_helpers_keep_the_first_populated_duplicate_and_preserve_non_string_or_unknown_keys() -> None:
    kept = canonicalize_resource_payload(
        {"name": {"givenName": "First"}, "NAME": {"givenName": "Second"}},
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert kept == {"name": {"givenName": "First"}}
    assert canonicalize_object_keys({1: "int-key", "unknown": "kept"}, USER_SCHEMA.find("name").sub_attributes) == {
        1: "int-key",
        "unknown": "kept",
    }
    assert canonicalize_named_keys({1: "int-key"}, {"op": "op"}) == {1: "int-key"}
    assert canonicalize_resource_payload({1: "int-key"}, USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,)) == {1: "int-key"}


@pytest.mark.parametrize(
    "value",
    [None, 7, "", "   ", "/", "///", "https://control.example/scim/v2/Users/", "https://control.example/scim/v2/Users/" + "a" * (SCIM_STRING_MAX_LENGTH + 1)],
    ids=["none", "int", "empty", "blank", "slash", "triple-slash", "trailing-slash", "overlong-segment"],
)
def test_manager_value_from_ref_rejects_values_without_a_valid_segment(value: object) -> None:
    assert manager_value_from_ref(value) is None


def test_manager_value_from_ref_returns_the_trailing_segment() -> None:
    manager_id = "00000000-0000-0000-0000-000000000002"
    assert manager_value_from_ref(f"https://control.example/scim/v2/Users/{manager_id}") == manager_id


# ── Required attributes ──────────────────────────────────────────────


def test_required_attributes_accept_a_present_value() -> None:
    assert validate_required_attributes(USER_SCHEMA, {"userName": "jane@example.com"}) is None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="missing"),
        pytest.param({"userName": None}, id="none"),
        pytest.param({"userName": ""}, id="empty"),
        pytest.param({"userName": "   "}, id="whitespace"),
    ],
)
def test_required_attributes_reject_a_missing_or_blank_value(payload: dict[str, object]) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_required_attributes(USER_SCHEMA, payload)
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_required_attributes_skip_optional_common_and_read_only_attributes() -> None:
    optional = ScimAttribute(name="optional", type=TYPE_STRING, description="An optional field.")
    common_required = ScimAttribute(
        name="id",
        type=TYPE_STRING,
        description="A client-never-supplied common identifier.",
        required=True,
        mutability=READ_ONLY,
        common=True,
    )
    read_only_required = ScimAttribute(
        name="serverField",
        type=TYPE_STRING,
        description="A server-assigned read-only field.",
        required=True,
        mutability=READ_ONLY,
    )
    write_required = ScimAttribute(
        name="userName",
        type=TYPE_STRING,
        description="A required client-supplied field.",
        required=True,
        mutability=READ_WRITE,
    )
    schema = ScimSchema(
        urn="urn:test:required",
        name="RequiredTest",
        description="Synthetic schema for required-attribute branches.",
        attributes=(optional, common_required, read_only_required, write_required),
    )
    assert validate_required_attributes(schema, {"userName": "jane@example.com"}) is None


# ── Required sub-attributes and case-insensitive names ──────────────


def test_required_sub_attribute_accepts_a_present_value() -> None:
    payload = {"displayName": "Engineering", "members": [{"value": "not-a-uuid"}]}
    assert validate_required_attributes(GROUP_SCHEMA, payload) is None


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([{"value": ""}], id="empty"),
        pytest.param([{"value": "   "}], id="whitespace"),
        pytest.param([{}], id="missing"),
        pytest.param([{"value": "ok"}, {"value": "  "}], id="second-entry-blank"),
    ],
)
def test_required_sub_attribute_rejects_a_missing_or_blank_value(members: list[dict[str, object]]) -> None:
    payload = {"displayName": "Engineering", "members": members}
    with pytest.raises(HTTPException) as exc_info:
        validate_required_attributes(GROUP_SCHEMA, payload)
    detail = _assert_error(exc_info, 400, INVALID_VALUE)
    assert "members.value" in str(detail["detail"])


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"USERNAME": "jane@example.com"}, id="upper-case-accepted"),
        pytest.param({"UserName": "jane@example.com"}, id="mixed-case-accepted"),
    ],
)
def test_required_attributes_match_names_case_insensitively(payload: dict[str, object]) -> None:
    assert validate_required_attributes(USER_SCHEMA, payload) is None


@pytest.mark.parametrize("payload", [{"USERNAME": ""}, {"USERNAME": "   "}, {"USERNAME": None}])
def test_required_attributes_reject_a_case_variant_blank_value(payload: dict[str, object]) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_required_attributes(USER_SCHEMA, payload)
    _assert_error(exc_info, 400, INVALID_VALUE)


def test_required_attributes_prefer_a_non_none_case_variant() -> None:
    """A dumped request model carries canonical ``None`` beside a differently-cased extra."""
    assert validate_required_attributes(USER_SCHEMA, {"userName": None, "USERNAME": "jane@example.com"}) is None


@pytest.mark.parametrize(
    "members",
    [
        pytest.param(["not-a-mapping"], id="list-of-non-mapping"),
        pytest.param("not-a-list", id="scalar-value"),
    ],
)
def test_required_sub_attribute_ignores_non_mapping_values(members: object) -> None:
    payload = {"displayName": "Engineering", "members": members}
    assert validate_required_attributes(GROUP_SCHEMA, payload) is None


# ── Combined resource request ────────────────────────────────────────


def test_resource_request_accepts_a_valid_payload() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                "name": {"givenName": "Jane"},
                "nickName": "janie",
            },
        )
        is None
    )


def test_resource_request_ignores_read_only_attributes_on_create_or_replace() -> None:
    user_payload = {
        "schemas": [USER_SCHEMA_URN],
        "userName": "jane@example.com",
        "id": "ignored-id",
        "meta": {"resourceType": "User"},
        "groups": [{"value": "ignored-group", "display": "Ignored"}],
    }
    assert validate_resource_request(USER_SCHEMA, user_payload) is None
    group_payload = {
        "schemas": [GROUP_SCHEMA_URN],
        "displayName": "Engineering",
        "id": "ignored-id",
        "meta": {"resourceType": "Group"},
        "members": [{"value": "not-a-uuid", "display": "Ignored"}],
    }
    assert validate_resource_request(GROUP_SCHEMA, group_payload) is None


def test_resource_request_rejects_a_blank_members_value() -> None:
    payload = {"schemas": [GROUP_SCHEMA_URN], "displayName": "Engineering", "members": [{"value": ""}]}
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_request(GROUP_SCHEMA, payload)
    _assert_error(exc_info, 400, INVALID_VALUE)


@pytest.mark.parametrize(
    ("schema", "payload"),
    [
        pytest.param(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "x" * (USERNAME_MAX_LENGTH + 1)},
            id="user-name",
        ),
        pytest.param(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", "displayName": "x" * (SCIM_STRING_MAX_LENGTH + 1)},
            id="user-display-name",
        ),
        pytest.param(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", "name": {"givenName": "x" * (SCIM_STRING_MAX_LENGTH + 1)}},
            id="name-part",
        ),
        pytest.param(
            USER_SCHEMA,
            {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", "emails": [{"value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}]},
            id="email-value",
        ),
        pytest.param(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {"department": "x" * (SCIM_STRING_MAX_LENGTH + 1)},
            },
            id="enterprise-field",
        ),
        pytest.param(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {"manager": {"value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}},
            },
            id="manager-value",
        ),
        pytest.param(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                ENTERPRISE_USER_SCHEMA_URN: {"manager": {"$ref": "https://control.example/scim/v2/Users/" + "x" * (SCIM_STRING_MAX_LENGTH + 1)}},
            },
            id="manager-ref",
        ),
        pytest.param(
            GROUP_SCHEMA,
            {"schemas": [GROUP_SCHEMA_URN], "displayName": "x" * (SCIM_STRING_MAX_LENGTH + 1)},
            id="group-display-name",
        ),
    ],
)
def test_resource_request_rejects_overlong_string_attributes(schema: ScimSchema, payload: dict[str, object]) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_request(schema, payload)
    detail = _assert_error(exc_info, 400, INVALID_VALUE)
    assert "maximum length" in str(detail["detail"])


def test_resource_request_accepts_user_name_at_the_column_length_bound() -> None:
    user_name = "x" * USERNAME_MAX_LENGTH
    assert validate_resource_request(USER_SCHEMA, {"schemas": [USER_SCHEMA_URN], "userName": user_name}) is None


def test_resource_request_rejects_combined_name_parts_over_the_display_name_bound() -> None:
    payload = {
        "schemas": [USER_SCHEMA_URN],
        "userName": "jane@example.com",
        "name": {"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": "y" * SCIM_STRING_MAX_LENGTH},
    }
    with pytest.raises(HTTPException) as exc_info:
        validate_resource_request(USER_SCHEMA, payload)
    detail = _assert_error(exc_info, 400, INVALID_VALUE)
    assert "maximum length" in str(detail["detail"])


def test_resource_request_accepts_combined_name_at_the_display_name_bound() -> None:
    payload = {
        "schemas": [USER_SCHEMA_URN],
        "userName": "jane@example.com",
        "name": {"givenName": "x" * 127, "familyName": "y" * 127},
    }
    assert validate_resource_request(USER_SCHEMA, payload) is None


@pytest.mark.parametrize(
    "name",
    [
        pytest.param({"givenName": 1, "familyName": "y" * SCIM_STRING_MAX_LENGTH}, id="non-string-given"),
        pytest.param({"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": 2}, id="non-string-family"),
        pytest.param({"givenName": "", "familyName": "y" * SCIM_STRING_MAX_LENGTH}, id="empty-given"),
        pytest.param({"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": ""}, id="empty-family"),
    ],
)
def test_resource_request_combined_name_check_ignores_absent_or_non_string_parts(name: dict[str, object]) -> None:
    payload: dict[str, object] = {"schemas": [USER_SCHEMA_URN], "userName": "jane@example.com", "name": name}
    assert validate_resource_request(USER_SCHEMA, payload) is None


def test_resource_request_accepts_string_attributes_at_the_length_bound() -> None:
    value = "x" * SCIM_STRING_MAX_LENGTH
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                "displayName": value,
                "name": {"givenName": value},
                "emails": [{"value": value}],
                ENTERPRISE_USER_SCHEMA_URN: {"department": value, "manager": {"value": value}},
            },
        )
        is None
    )
    assert validate_resource_request(GROUP_SCHEMA, {"schemas": [GROUP_SCHEMA_URN], "displayName": value}) is None


def test_resource_request_length_validation_skips_absent_and_non_mapping_values() -> None:
    assert (
        validate_resource_request(
            USER_SCHEMA,
            {
                "schemas": [USER_SCHEMA_URN],
                "userName": "jane@example.com",
                "displayName": None,
                "name": "not-a-mapping",
                "emails": ["not-a-mapping"],
            },
        )
        is None
    )
