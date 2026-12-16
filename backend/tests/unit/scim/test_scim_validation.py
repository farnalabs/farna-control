"""Unit tests for SCIM request validation against the schema registry (FAR-3222)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from farna.api.scim.validation import (
    validate_patch_schemas,
    validate_read_only_attributes,
    validate_required_attributes,
    validate_resource_request,
    validate_resource_schemas,
)
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA_URN,
    GROUP_SCHEMA,
    GROUP_SCHEMA_URN,
    PATCH_OP_SCHEMA_URN,
    READ_ONLY,
    READ_WRITE,
    TYPE_COMPLEX,
    TYPE_STRING,
    USER_SCHEMA,
    USER_SCHEMA_URN,
    ScimAttribute,
    ScimSchema,
)

INVALID_VALUE = "invalidValue"
MUTABILITY = "mutability"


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


# ── Read-only attributes ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("payload", "expected_path"),
    [
        pytest.param({"groups": [{"value": "x"}]}, "groups", id="top-level-groups"),
        pytest.param({"GROUPS": []}, "groups", id="case-insensitive-groups"),
        pytest.param({"id": "x"}, "id", id="top-level-id"),
        pytest.param({"meta": {"resourceType": "User"}}, "meta", id="top-level-meta"),
        pytest.param({"members": [{"display": "x"}]}, "members.display", id="nested-list-read-only"),
        pytest.param({"emails": [{"display": "x"}]}, "emails.display", id="nested-unimplemented-parent-read-only"),
    ],
)
def test_read_only_attributes_are_rejected_with_mutability(
    payload: dict[str, object],
    expected_path: str,
) -> None:
    schema = GROUP_SCHEMA if "members" in payload else USER_SCHEMA
    with pytest.raises(HTTPException) as exc_info:
        validate_read_only_attributes(schema, payload)
    detail = _assert_error(exc_info, 400, MUTABILITY)
    assert expected_path in str(detail["detail"])


def test_read_only_attributes_reject_a_nested_single_complex_read_only_sub_attribute() -> None:
    parent = ScimAttribute(
        name="parent",
        type=TYPE_COMPLEX,
        description="A complex attribute.",
        sub_attributes=(ScimAttribute(name="locked", type=TYPE_STRING, description="A read-only field.", mutability=READ_ONLY),),
    )
    schema = ScimSchema(
        urn="urn:test:readonly",
        name="ReadOnlyTest",
        description="Synthetic schema for nested read-only branches.",
        attributes=(parent,),
    )
    with pytest.raises(HTTPException) as exc_info:
        validate_read_only_attributes(schema, {"parent": {"locked": "x"}})
    _assert_error(exc_info, 400, MUTABILITY)


def test_read_only_attributes_ignore_writable_unknown_and_unimplemented_fields() -> None:
    assert (
        validate_read_only_attributes(
            USER_SCHEMA,
            {
                "name": {"givenName": "Jane", "middleName": "Q", "unknownSub": "x"},
                "nickName": "janie",
                "unknownAttribute": "value",
            },
        )
        is None
    )


def test_read_only_attributes_ignore_malformed_values() -> None:
    assert validate_read_only_attributes(USER_SCHEMA, {"name": {1: "non-string-key"}}) is None
    assert validate_read_only_attributes(GROUP_SCHEMA, {"members": ["not-a-mapping"]}) is None
    assert validate_read_only_attributes(USER_SCHEMA, {"name": "not-an-object"}) is None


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
