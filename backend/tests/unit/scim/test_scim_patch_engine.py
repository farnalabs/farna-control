"""Unit tests for the SCIM 2.0 PATCH engine (FAR-3225).

The engine is tested at two levels: the pure parser/applier functions against
the registry, and the real HTTP routes for recorded Okta/Entra bodies and the
error envelope.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes.scim import ScimPatchOperation
from farna.api.scim.errors import SCIM_TYPE_INVALID_PATH, SCIM_TYPE_INVALID_SYNTAX, SCIM_TYPE_INVALID_VALUE, SCIM_TYPE_MUTABILITY
from farna.api.scim.patch import (
    GroupPatchTarget,
    apply_group_patch_operations,
    apply_user_patch_operations,
    parse_patch_operations,
)
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA,
    ENTERPRISE_USER_SCHEMA_URN,
    GROUP_SCHEMA,
    READ_ONLY,
    READ_WRITE,
    SCIM_STRING_MAX_LENGTH,
    TYPE_COMPLEX,
    TYPE_STRING,
    USER_SCHEMA,
    ScimAttribute,
    ScimSchema,
)
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    TEAM_ID,
    USER_ID,
    assert_scim_error,
    make_membership,
    make_team,
    make_user,
)

PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def _parse_error(schema: ScimSchema, operations: list[ScimPatchOperation]) -> dict[str, object]:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(schema, operations)
    exc = exc_info.value
    assert exc.status_code == 400
    detail = exc.detail
    assert isinstance(detail, dict)
    return detail


def _apply_user_error(
    schema: ScimSchema,
    account: _Account,
    operations: list[ScimPatchOperation],
) -> dict[str, object]:
    with pytest.raises(HTTPException) as exc_info:
        apply_user_patch_operations(account, schema, operations)
    exc = exc_info.value
    assert exc.status_code == 400
    detail = exc.detail
    assert isinstance(detail, dict)
    return detail


@dataclass
class _Account:
    email: str
    display_name: str
    scim_display_name: str | None = None


class _FakeGroup:
    """A Group patch target that records rename/member mutations in order."""

    def __init__(self, member_ids: list[uuid.UUID]) -> None:
        self.member_ids = list(member_ids)
        self.calls: list[tuple[str, object]] = []

    async def rename(self, name: str) -> None:
        self.calls.append(("rename", name))

    async def list_member_ids(self) -> list[uuid.UUID]:
        return list(self.member_ids)

    async def add_member(self, member_id: uuid.UUID) -> None:
        self.calls.append(("add", member_id))
        if member_id not in self.member_ids:
            self.member_ids.append(member_id)

    async def remove_member(self, member_id: uuid.UUID) -> None:
        self.calls.append(("remove", member_id))
        if member_id in self.member_ids:
            self.member_ids.remove(member_id)

    async def set_external_id(self, external_id: str | None) -> None:
        self.calls.append(("externalId", external_id))


def _group_target(group: _FakeGroup) -> GroupPatchTarget:
    return GroupPatchTarget(
        rename=group.rename,
        list_member_ids=group.list_member_ids,
        add_member=group.add_member,
        remove_member=group.remove_member,
        set_external_id=group.set_external_id,
    )


def _apply_group(group: _FakeGroup, schema: ScimSchema, operations: list[ScimPatchOperation]) -> None:
    asyncio.run(apply_group_patch_operations(_group_target(group), schema, operations))


def _apply_group_error(group: _FakeGroup, schema: ScimSchema, operations: list[ScimPatchOperation]) -> dict[str, object]:
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(apply_group_patch_operations(_group_target(group), schema, operations))
    exc = exc_info.value
    assert exc.status_code == 400
    detail = exc.detail
    assert isinstance(detail, dict)
    return detail


_CUSTOM_USER_SCHEMA = ScimSchema(
    urn="urn:test:custom-user",
    name="CustomUser",
    description="Custom test user",
    attributes=(
        ScimAttribute(
            name="fields",
            type=TYPE_COMPLEX,
            description="A complex attribute with a read-only sub-attribute.",
            sub_attributes=(ScimAttribute(name="locked", type=TYPE_STRING, description="Read-only field.", mutability=READ_ONLY),),
        ),
        ScimAttribute(name="nick", type=TYPE_STRING, description="An unhandled writable attribute."),
    ),
)


# ── Path grammar and operation parsing ───────────────────────────────


def test_path_grammar_resolves_top_level_and_sub_attribute() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [ScimPatchOperation(op="Replace", path=" Name.GivenName ", value="Janet")],
    )
    assert len(parsed) == 1
    operation = parsed[0]
    assert operation.op == "replace"
    assert operation.path.attribute.name == "name"
    assert operation.path.sub_attribute is not None
    assert operation.path.sub_attribute.name == "givenName"
    assert operation.path.value_filter is None
    assert operation.value == "Janet"


def test_path_grammar_resolves_value_filter() -> None:
    parsed = parse_patch_operations(
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path=f'members[VALUE EQ "{USER_ID}"]')],
    )
    operation = parsed[0]
    assert operation.path.attribute.name == "members"
    assert operation.path.sub_attribute is None
    assert operation.path.value_filter is not None
    assert operation.path.value_filter.attribute.name == "value"
    assert operation.path.value_filter.value == str(USER_ID)


def test_path_grammar_accepts_the_resource_schema_urn_prefix() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path=f"{USER_SCHEMA.urn}:name.givenName", value="Janet")],
    )
    assert parsed[0].path.attribute.name == "name"
    assert parsed[0].path.sub_attribute is not None
    assert parsed[0].path.sub_attribute.name == "givenName"


def test_path_grammar_expands_the_extension_root_schema_urn() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [
            ScimPatchOperation(
                op="add",
                path=ENTERPRISE_USER_SCHEMA_URN,
                value={"department": "Platform", "manager": {"value": str(USER_ID)}},
            )
        ],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert [operation.path.attribute.name for operation in parsed] == ["department", "manager"]
    assert [operation.value for operation in parsed] == ["Platform", {"value": str(USER_ID)}]
    with_schemas = parse_patch_operations(
        USER_SCHEMA,
        [
            ScimPatchOperation(
                op="add",
                path=ENTERPRISE_USER_SCHEMA_URN,
                value={"schemas": [ENTERPRISE_USER_SCHEMA_URN], "department": "Platform"},
            )
        ],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert [operation.path.attribute.name for operation in with_schemas] == ["department"]
    removed = parse_patch_operations(
        USER_SCHEMA,
        [ScimPatchOperation(op="remove", path=ENTERPRISE_USER_SCHEMA_URN)],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert {operation.path.attribute.name for operation in removed} == {
        "department",
        "division",
        "organization",
        "employeeNumber",
        "manager",
    }
    assert all(operation.op == "remove" for operation in removed)


@pytest.mark.parametrize(
    "schemas_value",
    [
        pytest.param("not-a-list", id="string"),
        pytest.param([], id="empty"),
        pytest.param([1], id="non-string"),
        pytest.param(["urn:wrong"], id="wrong-urn"),
    ],
)
def test_extension_root_rejects_invalid_embedded_schemas(schemas_value: object) -> None:
    detail = _parse_error_with_extensions(
        USER_SCHEMA,
        ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={"schemas": schemas_value, "department": "Platform"}),
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE


@pytest.mark.parametrize(
    ("operation", "scim_type"),
    [
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value="not-an-object"),
            SCIM_TYPE_INVALID_VALUE,
            id="non-object",
        ),
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={}),
            SCIM_TYPE_INVALID_VALUE,
            id="empty-add",
        ),
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={1: "x"}),
            SCIM_TYPE_INVALID_VALUE,
            id="non-string-key",
        ),
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={"schemas": [ENTERPRISE_USER_SCHEMA_URN]}),
            SCIM_TYPE_INVALID_VALUE,
            id="schemas-only-add",
        ),
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={"costCenter": "x"}),
            SCIM_TYPE_INVALID_PATH,
            id="unimplemented-attribute",
        ),
        pytest.param(
            ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={"manager": {"displayName": "x"}}),
            SCIM_TYPE_MUTABILITY,
            id="read-only-sub-attribute",
        ),
        pytest.param(
            ScimPatchOperation(op="remove", path=ENTERPRISE_USER_SCHEMA_URN, value={"department": "x"}),
            SCIM_TYPE_INVALID_VALUE,
            id="remove-with-value",
        ),
        pytest.param(
            ScimPatchOperation(op="replace", path=USER_SCHEMA.urn, value={"displayName": "x"}),
            SCIM_TYPE_INVALID_PATH,
            id="core-schema-urn-root",
        ),
    ],
)
def test_extension_root_rejects_invalid_values(operation: ScimPatchOperation, scim_type: str) -> None:
    detail = _parse_error_with_extensions(USER_SCHEMA, operation)
    assert detail["scimType"] == scim_type


def _parse_error_with_extensions(schema: ScimSchema, operation: ScimPatchOperation) -> dict[str, object]:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(schema, [operation], extensions=(ENTERPRISE_USER_SCHEMA,))
    exc = exc_info.value
    assert exc.status_code == 400
    detail = exc.detail
    assert isinstance(detail, dict)
    return detail


@pytest.mark.parametrize("schema", [USER_SCHEMA, GROUP_SCHEMA], ids=["user", "group"])
def test_every_registry_attribute_remove_obeys_required_and_mutability(schema: ScimSchema) -> None:
    for attribute in schema.attributes:
        if not attribute.implemented:
            continue
        operation = ScimPatchOperation(op="remove", path=attribute.name)
        if attribute.mutability != READ_WRITE or attribute.required:
            detail = _parse_error(schema, [operation])
            assert detail["scimType"] == SCIM_TYPE_MUTABILITY
            continue
        parsed = parse_patch_operations(schema, [operation])
        assert parsed[0].path.attribute.name == attribute.name


@pytest.mark.parametrize(
    ("schema", "path", "scim_type"),
    [
        pytest.param(USER_SCHEMA, "org_role", SCIM_TYPE_INVALID_PATH, id="unknown-user-attribute"),
        pytest.param(USER_SCHEMA, "nickName", SCIM_TYPE_INVALID_PATH, id="unimplemented-nickName"),
        pytest.param(USER_SCHEMA, "phoneNumbers", SCIM_TYPE_INVALID_PATH, id="unimplemented-phoneNumbers"),
        pytest.param(USER_SCHEMA, "name.nickName", SCIM_TYPE_INVALID_PATH, id="unknown-sub-attribute"),
        pytest.param(USER_SCHEMA, "name.honorificPrefix", SCIM_TYPE_INVALID_PATH, id="unimplemented-sub-attribute"),
        pytest.param(USER_SCHEMA, "userName.givenName", SCIM_TYPE_INVALID_PATH, id="sub-on-scalar"),
        pytest.param(USER_SCHEMA, "name..givenName", SCIM_TYPE_INVALID_PATH, id="malformed-double-dot"),
        pytest.param(USER_SCHEMA, "", SCIM_TYPE_INVALID_PATH, id="empty-path"),
        pytest.param(USER_SCHEMA, "id", SCIM_TYPE_MUTABILITY, id="read-only-top-level"),
        pytest.param(USER_SCHEMA, "meta.created", SCIM_TYPE_MUTABILITY, id="read-only-complex"),
        pytest.param(USER_SCHEMA, "groups", SCIM_TYPE_MUTABILITY, id="read-only-groups"),
        pytest.param(USER_SCHEMA, 'active[value eq "x"]', SCIM_TYPE_INVALID_PATH, id="filter-on-scalar"),
        pytest.param(GROUP_SCHEMA, 'members[display eq "x"]', SCIM_TYPE_INVALID_PATH, id="filter-unimplemented-sub"),
        pytest.param(GROUP_SCHEMA, "members[bad filter]", SCIM_TYPE_INVALID_PATH, id="malformed-filter"),
        pytest.param(GROUP_SCHEMA, 'members[other eq "x"]', SCIM_TYPE_INVALID_PATH, id="filter-unknown-sub"),
        pytest.param(GROUP_SCHEMA, "members.value", SCIM_TYPE_INVALID_PATH, id="sub-on-multi-valued"),
        pytest.param(GROUP_SCHEMA, 'members[value eq "x"].type', SCIM_TYPE_INVALID_PATH, id="filtered-sub-on-multi"),
        pytest.param(GROUP_SCHEMA, "unknown", SCIM_TYPE_INVALID_PATH, id="unknown-group-attribute"),
        pytest.param(GROUP_SCHEMA, 'members[value eq "x"', SCIM_TYPE_INVALID_PATH, id="unclosed-bracket"),
    ],
)
def test_parse_rejects_unknown_unwritable_or_malformed_paths(schema: ScimSchema, path: str, scim_type: str) -> None:
    detail = _parse_error(schema, [ScimPatchOperation(op="replace", path=path, value="value")])
    assert detail["scimType"] == scim_type


def test_parse_uses_registry_sub_attribute_mutability() -> None:
    detail = _parse_error(_CUSTOM_USER_SCHEMA, [ScimPatchOperation(op="replace", path="fields.locked", value="x")])
    assert detail["scimType"] == SCIM_TYPE_MUTABILITY


def test_parse_uses_registry_sub_attribute_mutability_in_value_object() -> None:
    detail = _parse_error(
        _CUSTOM_USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="fields", value={"locked": "x"})],
    )
    assert detail["scimType"] == SCIM_TYPE_MUTABILITY


@pytest.mark.parametrize(
    ("raw_op", "expected_op"),
    [
        pytest.param("add", "add", id="add-lower"),
        pytest.param("Add", "add", id="add-capitalised"),
        pytest.param("ADD", "add", id="add-upper"),
        pytest.param("replace", "replace", id="replace-lower"),
        pytest.param("Replace", "replace", id="replace-capitalised"),
        pytest.param("REPLACE", "replace", id="replace-upper"),
        pytest.param("remove", "remove", id="remove-lower"),
        pytest.param("Remove", "remove", id="remove-capitalised"),
        pytest.param("REMOVE", "remove", id="remove-upper"),
        pytest.param(" Add ", "add", id="add-padded"),
    ],
)
def test_operation_names_are_case_insensitive(raw_op: str, expected_op: str) -> None:
    operation = ScimPatchOperation(op=raw_op, path="active", value=None if expected_op == "remove" else False)
    parsed = parse_patch_operations(USER_SCHEMA, [operation])
    assert parsed[0].op == expected_op


@pytest.mark.parametrize("raw_op", ["merge", ""])
def test_unsupported_operation_name_is_invalid_syntax(raw_op: str) -> None:
    detail = _parse_error(USER_SCHEMA, [ScimPatchOperation(op=raw_op, path="active", value=False)])
    assert detail["scimType"] == SCIM_TYPE_INVALID_SYNTAX


def test_empty_operations_list_is_rejected() -> None:
    detail = _parse_error(USER_SCHEMA, [])
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE


def test_no_path_replace_expands_value_object() -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", value={"userName": "n@example.com", "name": {"givenName": "N"}})],
    )
    assert [operation.path.attribute.name for operation in parsed] == ["userName", "name"]
    assert parsed[0].value == "n@example.com"
    assert parsed[1].value == {"givenName": "N"}


def test_member_ref_accepts_all_implemented_sub_attributes() -> None:
    member = {"value": str(USER_ID), "type": "User", "$ref": f"/scim/v2/Users/{USER_ID}"}
    parsed = parse_patch_operations(GROUP_SCHEMA, [ScimPatchOperation(op="add", path="members", value=member)])
    assert parsed[0].value == [member]


def test_remove_members_allows_absent_or_listed_value() -> None:
    parsed = parse_patch_operations(
        GROUP_SCHEMA,
        [
            ScimPatchOperation(op="remove", path="members"),
            ScimPatchOperation(op="remove", path="members", value={"value": str(USER_ID)}),
        ],
    )
    assert parsed[0].value is None
    assert parsed[1].value == [{"value": str(USER_ID)}]


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        pytest.param(True, True, id="json-true"),
        pytest.param(False, False, id="json-false"),
        pytest.param("True", True, id="string-true"),
        pytest.param("false", False, id="string-false"),
    ],
)
def test_boolean_accepts_json_and_rfc_string_forms(raw_value: object, expected: bool) -> None:
    parsed = parse_patch_operations(
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="active", value=raw_value)],
    )
    assert parsed[0].value is expected


@pytest.mark.parametrize(
    ("schema", "operation", "scim_type"),
    [
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", value="not-an-object"), SCIM_TYPE_INVALID_VALUE, id="no-path-scalar"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", value={}), SCIM_TYPE_INVALID_VALUE, id="no-path-empty-object"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", value={1: "x"}), SCIM_TYPE_INVALID_VALUE, id="no-path-non-string-key"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="active"), SCIM_TYPE_INVALID_VALUE, id="missing-value"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path=f'members[value eq "{USER_ID}"]', value=[]), SCIM_TYPE_INVALID_PATH, id="write-filtered-path"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="remove", path=f'members[value eq "{USER_ID}"]', value=[]), SCIM_TYPE_INVALID_VALUE, id="remove-filtered-with-value"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="remove", path="active", value=True), SCIM_TYPE_INVALID_VALUE, id="remove-scalar-with-value"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="remove", path="userName"), SCIM_TYPE_MUTABILITY, id="remove-required-userName"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="remove", path="displayName"), SCIM_TYPE_MUTABILITY, id="remove-required-displayName"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="remove", path="groups"), SCIM_TYPE_MUTABILITY, id="remove-read-only-groups"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="remove", path="meta"), SCIM_TYPE_MUTABILITY, id="remove-read-only-meta"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="remove", path="id"), SCIM_TYPE_MUTABILITY, id="remove-read-only-id"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="active", value="maybe"), SCIM_TYPE_INVALID_VALUE, id="active-not-boolean"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="active", value=123), SCIM_TYPE_INVALID_VALUE, id="active-number"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="userName", value=123), SCIM_TYPE_INVALID_VALUE, id="userName-number"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="userName", value=""), SCIM_TYPE_INVALID_VALUE, id="userName-empty"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="name", value="not-object"), SCIM_TYPE_INVALID_VALUE, id="name-not-object"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="name", value={"givenName": 1}), SCIM_TYPE_INVALID_VALUE, id="name-sub-invalid-type"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="name", value={"unknown": "x"}), SCIM_TYPE_INVALID_PATH, id="name-unknown-sub"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="name", value={"honorificPrefix": "x"}), SCIM_TYPE_INVALID_PATH, id="name-unimplemented-sub"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="name.givenName", value=1), SCIM_TYPE_INVALID_VALUE, id="sub-path-invalid-type"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value="not-a-list"), SCIM_TYPE_INVALID_VALUE, id="members-not-list"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value=[123]), SCIM_TYPE_INVALID_VALUE, id="member-not-object"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value=[{"type": "User"}]), SCIM_TYPE_INVALID_VALUE, id="member-missing-value"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value=[{"value": ""}]), SCIM_TYPE_INVALID_VALUE, id="member-empty-value"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="replace", path="emails", value=[{"value": "a@example.com", "display": "x"}]), SCIM_TYPE_INVALID_PATH, id="email-unimplemented-sub"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value=[{"value": str(USER_ID), "unknown": "x"}]), SCIM_TYPE_INVALID_PATH, id="member-unknown-sub"),
        pytest.param(GROUP_SCHEMA, ScimPatchOperation(op="replace", path="members", value=[{1: "x"}]), SCIM_TYPE_INVALID_VALUE, id="member-non-string-key"),
        pytest.param(USER_SCHEMA, ScimPatchOperation(op="add", value={"name": {"givenName": 1}}), SCIM_TYPE_INVALID_VALUE, id="no-path-nested-invalid"),
    ],
)
def test_invalid_values_are_rejected(schema: ScimSchema, operation: ScimPatchOperation, scim_type: str) -> None:
    detail = _parse_error(schema, [operation])
    assert detail["scimType"] == scim_type


@pytest.mark.parametrize("op_name", ["add", "replace", "remove"])
def test_member_display_is_accepted_and_discarded(op_name: str) -> None:
    member = {"value": str(USER_ID), "Display": "someone@example.com"}
    parsed = parse_patch_operations(GROUP_SCHEMA, [ScimPatchOperation(op=op_name, path="members", value=[member])])
    assert parsed[0].value == [{"value": str(USER_ID)}]


@pytest.mark.parametrize("op_name", ["add", "replace"])
@pytest.mark.parametrize("key", ["id", "ID", f"{GROUP_SCHEMA.urn}:id"])
def test_no_path_echo_of_own_id_is_dropped(op_name: str, key: str) -> None:
    operation = ScimPatchOperation(op=op_name, value={key: str(TEAM_ID), "displayName": "new name"})
    parsed = parse_patch_operations(GROUP_SCHEMA, [operation], resource_id=TEAM_ID)
    assert [entry.path.attribute.name for entry in parsed] == ["displayName"]


def test_schema_urn_keyed_object_echo_of_own_id_is_dropped() -> None:
    operation = ScimPatchOperation(op="replace", value={USER_SCHEMA.urn: {"id": str(USER_ID), "userName": "n@example.com"}})
    parsed = parse_patch_operations(USER_SCHEMA, [operation], resource_id=USER_ID)
    assert [entry.path.attribute.name for entry in parsed] == ["userName"]


@pytest.mark.parametrize(
    ("operation", "resource_id"),
    [
        pytest.param(ScimPatchOperation(op="replace", value={"id": str(USER_ID)}), TEAM_ID, id="different-id"),
        pytest.param(ScimPatchOperation(op="add", value={"id": 1}), TEAM_ID, id="non-string-id"),
        pytest.param(ScimPatchOperation(op="replace", value={"id": str(TEAM_ID)}), None, id="unknown-target"),
        pytest.param(ScimPatchOperation(op="remove", value={"id": str(TEAM_ID)}), TEAM_ID, id="remove-verb"),
        pytest.param(ScimPatchOperation(op="replace", path="id", value=str(TEAM_ID)), TEAM_ID, id="explicit-path"),
        pytest.param(ScimPatchOperation(op="replace", value={"meta": str(TEAM_ID)}), TEAM_ID, id="other-read-only-key"),
    ],
)
def test_other_id_writes_are_still_mutability_errors(operation: ScimPatchOperation, resource_id: uuid.UUID | None) -> None:
    with pytest.raises(HTTPException) as exc_info:
        parse_patch_operations(GROUP_SCHEMA, [operation], resource_id=resource_id)
    detail = exc_info.value.detail
    assert isinstance(detail, dict)
    assert detail["scimType"] == SCIM_TYPE_MUTABILITY


# ── User application ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("operations", "before", "after"),
    [
        pytest.param([ScimPatchOperation(op="replace", path="name.givenName", value="Janet")], "Jane Doe", "Janet Doe", id="replace-given"),
        pytest.param([ScimPatchOperation(op="replace", path="name.familyName", value="Smith")], "Jane Doe", "Jane Smith", id="replace-family"),
        pytest.param([ScimPatchOperation(op="replace", path="name.formatted", value="Custom Full")], "Jane Doe", "Custom Full", id="replace-formatted"),
        pytest.param([ScimPatchOperation(op="remove", path="name.givenName")], "Jane Doe", "Jane Doe", id="remove-given"),
        pytest.param([ScimPatchOperation(op="remove", path="name.familyName")], "Jane Doe", "Jane Doe", id="remove-family"),
        pytest.param([ScimPatchOperation(op="remove", path="name.formatted")], "Jane Doe", "Jane Doe", id="remove-formatted"),
        pytest.param([ScimPatchOperation(op="replace", path="name", value={"givenName": "Only"})], "Jane Doe", "Only", id="replace-object-given"),
        pytest.param([ScimPatchOperation(op="replace", path="name", value={"givenName": "A", "familyName": "B"})], "Jane Doe", "A B", id="replace-object-both"),
        pytest.param([ScimPatchOperation(op="replace", path="name", value={"formatted": "F", "givenName": "A"})], "Jane Doe", "F", id="replace-object-formatted"),
        pytest.param([ScimPatchOperation(op="replace", path="name", value={})], "Jane Doe", "Jane Doe", id="replace-object-empty"),
        pytest.param([ScimPatchOperation(op="add", path="name", value={"familyName": "New"})], "Jane Doe", "Jane New", id="add-object-merge"),
        pytest.param([ScimPatchOperation(op="add", path="name", value={"givenName": "X", "familyName": "Y"})], "", "X Y", id="add-object-empty-start"),
        pytest.param([ScimPatchOperation(op="add", path="name", value={"formatted": "Added"})], "Jane Doe", "Added", id="add-object-formatted"),
        pytest.param([ScimPatchOperation(op="remove", path="name")], "Jane Doe", "Jane Doe", id="remove-name"),
    ],
)
def test_user_name_paths_apply_without_rederiving_display_name_on_remove(
    operations: list[ScimPatchOperation],
    before: str,
    after: str,
) -> None:
    account = _Account(email="jane@example.com", display_name=before)
    apply_user_patch_operations(account, USER_SCHEMA, operations)
    assert account.display_name == after


def test_user_remove_writable_optional_display_name_is_allowed() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_display_name = "Stored Name"
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="displayName")])
    assert account.scim_display_name is None


def test_recorded_okta_name_patch_applies_exactly() -> None:
    account = _Account(email="scim@example.com", display_name="Scim Okta")
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="name.familyName", value="Okta-Updated")],
    )
    assert account.display_name == "Scim Okta-Updated"


@pytest.mark.parametrize(
    ("op_name", "value", "raw_expected_active"),
    [
        pytest.param("replace", False, False, id="okta-lower-false"),
        pytest.param("Replace", False, False, id="entra-capitalised-false"),
        pytest.param("REPLACE", True, True, id="upper-true"),
        pytest.param("Replace", "False", False, id="entra-string-false"),
    ],
)
def test_recorded_active_patch_bodies_set_membership_flags(
    op_name: str,
    value: object,
    raw_expected_active: bool,
) -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op=op_name, path="active", value=value)],
    )
    assert outcome.activate_requested is raw_expected_active
    assert outcome.deactivate_requested is not raw_expected_active


def test_user_no_path_replace_applies_whole_value_object() -> None:
    account = _Account(email="old@example.com", display_name="Old Name")
    outcome = apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(
                op="Replace",
                value={
                    "userName": "no.path@example.com",
                    "name": {"givenName": "No", "familyName": "Path"},
                    "active": False,
                },
            )
        ],
    )
    assert account.email == "no.path@example.com"
    assert account.display_name == "No Path"
    assert outcome.deactivate_requested is True
    assert outcome.activate_requested is False


def test_user_active_true_then_remove_marks_active_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(op="replace", path="active", value=True),
            ScimPatchOperation(op="remove", path="active"),
        ],
    )
    assert outcome.activate_requested is True
    assert outcome.deactivate_requested is False
    assert outcome.attributes_changed is True
    assert account.scim_unassigned == ["active"]  # type: ignore[attr-defined]


def test_user_add_username_applies() -> None:
    account = _Account(email="old@example.com", display_name="Old Name")
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="Add", value={"userName": "added@example.com"})],
    )
    assert account.email == "added@example.com"


@pytest.mark.parametrize(
    ("operation", "expected_changed", "expected_external_id"),
    [
        pytest.param({"op": "replace", "path": "externalId", "value": "idp-1"}, True, "idp-1", id="replace"),
        pytest.param({"op": "add", "path": "externalId", "value": "idp-2"}, True, "idp-2", id="add"),
        pytest.param({"op": "remove", "path": "externalId"}, True, None, id="remove"),
    ],
)
def test_user_external_id_patch_sets_outcome(
    operation: dict[str, object],
    expected_changed: bool,
    expected_external_id: str | None,
) -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(**operation)])
    assert outcome.external_id_changed is expected_changed
    assert outcome.external_id == expected_external_id


def test_user_external_id_too_long_is_invalid_value() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    detail = _apply_user_error(
        USER_SCHEMA,
        account,
        [ScimPatchOperation(op="replace", path="externalId", value="x" * 256)],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE


def test_user_external_id_at_the_length_bound_is_accepted() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    value = "x" * 255
    outcome = apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="externalId", value=value)],
    )
    assert outcome.external_id == value


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param({"op": "replace", "path": "displayName", "value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}, id="display-name"),
        pytest.param({"op": "replace", "path": "name.givenName", "value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}, id="name-part"),
        pytest.param(
            {"op": "replace", "path": "emails", "value": [{"value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}]},
            id="email-value",
        ),
        pytest.param(
            {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:department", "value": "x" * (SCIM_STRING_MAX_LENGTH + 1)},
            id="enterprise-field",
        ),
        pytest.param(
            {"op": "replace", "path": "manager", "value": {"value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}},
            id="manager-value",
        ),
    ],
)
def test_user_overlong_string_attribute_is_invalid_value(operation: dict[str, object]) -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    with pytest.raises(HTTPException) as exc_info:
        apply_user_patch_operations(
            account,
            USER_SCHEMA,
            [ScimPatchOperation(**operation)],
            extensions=(ENTERPRISE_USER_SCHEMA,),
        )
    assert exc_info.value.status_code == 400
    detail = exc_info.value.detail
    assert isinstance(detail, dict)
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE


def test_user_string_attribute_at_the_length_bound_is_accepted() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    value = "x" * SCIM_STRING_MAX_LENGTH
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(op="replace", path="displayName", value=value),
            ScimPatchOperation(op="replace", path="name.givenName", value=value),
        ],
    )
    assert account.display_name == value


def test_user_name_object_combined_parts_over_the_bound_is_invalid_value() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    detail = _apply_user_error(
        USER_SCHEMA,
        account,
        [
            ScimPatchOperation(
                op="replace",
                path="name",
                value={"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": "y" * SCIM_STRING_MAX_LENGTH},
            ),
        ],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert account.display_name == "User Name"


def test_user_name_sub_attribute_combined_parts_over_the_bound_is_invalid_value() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "x" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    detail = _apply_user_error(
        USER_SCHEMA,
        account,
        [ScimPatchOperation(op="replace", path="name.familyName", value="y" * SCIM_STRING_MAX_LENGTH)],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert account.display_name == "User Name"


def test_user_name_object_add_merges_existing_parts_within_the_bound() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "x" * 127  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="add", path="name", value={"familyName": "y" * 127})],
    )
    assert len(account.display_name) == SCIM_STRING_MAX_LENGTH
    assert account.display_name == "x" * 127 + " " + "y" * 127


def test_user_name_object_add_merges_existing_parts_over_the_bound_is_invalid_value() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "x" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    detail = _apply_user_error(
        USER_SCHEMA,
        account,
        [ScimPatchOperation(op="add", path="name", value={"familyName": "y"})],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert account.display_name == "User Name"


def test_user_display_name_at_the_bound_is_accepted() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    value = "x" * SCIM_STRING_MAX_LENGTH
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="displayName", value=value)],
    )
    assert account.display_name == value


def test_user_remove_display_name_preserves_account_display_name_with_long_name_parts() -> None:
    account = _Account(email="user@example.com", display_name="Stale")
    account.scim_display_name = "Stale"  # type: ignore[attr-defined]
    account.scim_name_given = "x" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    account.scim_name_family = "y" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="displayName")])
    assert account.display_name == "Stale"
    assert account.scim_unassigned == ["displayName"]  # type: ignore[attr-defined]


def test_user_remove_display_name_preserves_account_display_name_with_long_email() -> None:
    email = "x" * 320
    account = _Account(email=email, display_name="Stale")
    account.scim_display_name = "Stale"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="displayName")])
    assert account.display_name == "Stale"
    assert account.scim_unassigned == ["displayName"]  # type: ignore[attr-defined]


def test_user_remove_name_sub_attribute_marks_it_without_rederiving_display_name() -> None:
    account = _Account(email="user@example.com", display_name="Stale")
    account.scim_name_given = "x" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    account.scim_name_family = "y" * SCIM_STRING_MAX_LENGTH  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.familyName")])
    assert account.display_name == "Stale"
    assert account.scim_name_family is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name.familyName"]  # type: ignore[attr-defined]


def test_group_display_name_too_long_is_invalid_value() -> None:
    group = _FakeGroup([])
    detail = _apply_group_error(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="replace", path="displayName", value="x" * (SCIM_STRING_MAX_LENGTH + 1))],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE


def test_user_external_id_absent_leaves_outcome_unset() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="active", value=True)])
    assert outcome.external_id_changed is False
    assert outcome.external_id is None


def test_user_engine_rejects_unhandled_registry_attribute() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    detail = _apply_user_error(
        _CUSTOM_USER_SCHEMA,
        account,
        [ScimPatchOperation(op="replace", path="nick", value="x")],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_PATH


def test_user_extension_root_add_merges_replace_replaces_and_remove_unassigns() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(
                op="add",
                path=ENTERPRISE_USER_SCHEMA_URN,
                value={"department": "Platform", "manager": {"value": str(USER_ID)}},
            )
        ],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert outcome.attributes_changed is True
    assert account.scim_department == "Platform"  # type: ignore[attr-defined]
    assert account.scim_manager_value == str(USER_ID)  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="add", path=ENTERPRISE_USER_SCHEMA_URN, value={"division": "Engineering"})],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert account.scim_department == "Platform"  # type: ignore[attr-defined]
    assert account.scim_division == "Engineering"  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="replace", path=ENTERPRISE_USER_SCHEMA_URN, value={"organization": "Farnalabs"})],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert account.scim_department is None  # type: ignore[attr-defined]
    assert account.scim_division is None  # type: ignore[attr-defined]
    assert account.scim_manager_value is None  # type: ignore[attr-defined]
    assert account.scim_organization == "Farnalabs"  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="remove", path=ENTERPRISE_USER_SCHEMA_URN)],
        extensions=(ENTERPRISE_USER_SCHEMA,),
    )
    assert account.scim_organization is None  # type: ignore[attr-defined]
    assert account.scim_employee_number is None  # type: ignore[attr-defined]


def test_user_remove_active_marks_unassigned_without_deactivating() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    outcome = apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="active")])
    assert outcome.deactivate_requested is False
    assert outcome.activate_requested is False
    assert outcome.attributes_changed is True
    assert account.scim_unassigned == ["active"]  # type: ignore[attr-defined]
    restored = apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="active", value=False)])
    assert restored.deactivate_requested is True
    assert restored.attributes_changed is True
    assert account.scim_unassigned is None  # type: ignore[attr-defined]


def test_user_remove_optional_attributes_marks_each_unassigned_and_restores() -> None:
    account = _Account(email="user@example.com", display_name="Jane Doe")
    account.scim_display_name = "Display"  # type: ignore[attr-defined]
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    account.scim_emails = [{"value": "jane@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(op="remove", path="displayName"),
            ScimPatchOperation(op="remove", path="name"),
            ScimPatchOperation(op="remove", path="emails"),
        ],
    )
    assert set(account.scim_unassigned) == {"displayName", "name", "emails"}  # type: ignore[attr-defined]
    assert account.scim_display_name is None  # type: ignore[attr-defined]
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_emails is None  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [
            ScimPatchOperation(op="replace", path="displayName", value="Restored"),
            ScimPatchOperation(op="replace", path="name", value={"givenName": "Restored"}),
            ScimPatchOperation(op="replace", path="emails", value=[{"value": "restored@example.com"}]),
        ],
    )
    assert account.scim_unassigned is None  # type: ignore[attr-defined]
    assert account.scim_display_name == "Restored"  # type: ignore[attr-defined]
    assert account.scim_name_given == "Restored"  # type: ignore[attr-defined]
    assert account.scim_emails == [{"value": "restored@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]


def test_user_remove_emails_value_filter_removing_last_entry_marks_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_emails = [{"value": "only@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path='emails[value eq "only@example.com"]')])
    assert account.scim_emails is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["emails"]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path='emails[value eq "other@example.com"]')])
    assert account.scim_emails is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["emails"]  # type: ignore[attr-defined]


def test_user_remove_name_sub_attribute_marks_sub_unassigned_until_remaining_cleared() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.givenName")])
    assert account.scim_unassigned == ["name.givenName"]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.familyName")])
    assert "name" in account.scim_unassigned  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name")])
    assert account.scim_unassigned == ["name"]  # type: ignore[attr-defined]


def test_user_remove_formatted_then_replace_other_name_sub_attribute_keeps_formatted_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    account.scim_name_formatted = "Jane Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.formatted")])
    assert account.scim_unassigned == ["name.formatted"]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="name.givenName", value="Janet")])
    assert account.scim_name_given == "Janet"  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name.formatted"]  # type: ignore[attr-defined]


def test_user_add_name_object_after_removed_sub_attribute_keeps_other_sub_marker() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.givenName")])
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="add", path="name", value={"familyName": "Smith"})])
    assert account.scim_name_family == "Smith"  # type: ignore[attr-defined]
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name.givenName"]  # type: ignore[attr-defined]


def test_user_add_empty_name_object_after_remove_keeps_name_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name")])
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="add", path="name", value={})])
    assert account.display_name == "User Name"
    assert account.scim_unassigned == ["name"]  # type: ignore[attr-defined]


def test_user_add_empty_emails_after_remove_keeps_emails_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_emails = [{"value": "stored@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="emails")])
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="add", path="emails", value=[])])
    assert account.scim_emails is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["emails"]  # type: ignore[attr-defined]
    apply_user_patch_operations(
        account,
        USER_SCHEMA,
        [ScimPatchOperation(op="add", path="emails", value=[{"value": "restored@example.com", "type": "other", "primary": True}])],
    )
    assert account.scim_emails == [{"value": "restored@example.com", "type": "other", "primary": True}]  # type: ignore[attr-defined]
    assert account.scim_unassigned is None  # type: ignore[attr-defined]


def test_user_replace_empty_name_object_marks_name_unassigned_without_rederiving() -> None:
    account = _Account(email="user@example.com", display_name="Jane Doe")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.givenName")])
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="name", value={})])
    assert account.display_name == "Jane Doe"
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_name_family is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name"]  # type: ignore[attr-defined]


def test_user_replace_empty_name_sub_attribute_marks_it_unassigned_without_rederiving() -> None:
    account = _Account(email="user@example.com", display_name="Jane Doe")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="name.givenName", value="")])
    assert account.display_name == "Jane Doe"
    assert account.scim_name_given is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["name.givenName"]  # type: ignore[attr-defined]


def test_user_replace_empty_emails_marks_emails_unassigned() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_emails = [{"value": "stored@example.com", "type": "work", "primary": True}]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="emails", value=[])])
    assert account.scim_emails is None  # type: ignore[attr-defined]
    assert account.scim_unassigned == ["emails"]  # type: ignore[attr-defined]


def test_user_restore_name_sub_attribute_clears_its_unassigned_marker() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.givenName")])
    assert account.scim_unassigned == ["name.givenName"]  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="replace", path="name.givenName", value="Janet")])
    assert account.scim_name_given == "Janet"  # type: ignore[attr-defined]
    assert account.scim_unassigned is None  # type: ignore[attr-defined]


def test_user_restore_name_sub_attribute_with_add_object_clears_its_unassigned_marker() -> None:
    account = _Account(email="user@example.com", display_name="User Name")
    account.scim_name_given = "Jane"  # type: ignore[attr-defined]
    account.scim_name_family = "Doe"  # type: ignore[attr-defined]
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="remove", path="name.givenName")])
    apply_user_patch_operations(account, USER_SCHEMA, [ScimPatchOperation(op="add", path="name", value={"givenName": "Janet"})])
    assert account.scim_name_given == "Janet"  # type: ignore[attr-defined]
    assert account.scim_unassigned is None  # type: ignore[attr-defined]


# ── Group application ───────────────────────────────────────────────


@pytest.mark.parametrize("op_name", ["add", "Add", "ADD"])
def test_group_add_member_case_insensitive(op_name: str) -> None:
    group = _FakeGroup([])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op=op_name, path="members", value=[{"value": str(USER_ID)}])],
    )
    assert group.calls == [("add", USER_ID)]
    assert group.member_ids == [USER_ID]


def test_group_add_member_accepts_single_object() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="add", path="members", value={"value": str(other_id)})],
    )
    assert group.calls == [("add", other_id)]


def test_group_add_member_deduplicates_payload_values() -> None:
    group = _FakeGroup([])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [
            ScimPatchOperation(
                op="add",
                path="members",
                value=[{"value": str(USER_ID)}, {"value": str(USER_ID)}],
            )
        ],
    )
    assert group.calls == [("add", USER_ID)]


def test_group_remove_value_filter_removes_one_of_multiple_members() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path=f'members[value eq "{USER_ID}"]')],
    )
    assert group.calls == [("remove", USER_ID)]
    assert group.member_ids == [other_id]


def test_group_remove_value_filter_no_match_removes_nothing() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path=f'members[value eq "{other_id}"]')],
    )
    assert not group.calls
    assert group.member_ids == [USER_ID]


def test_group_remove_value_filter_matches_type_case_insensitively() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path='members[TYPE EQ "user"]')],
    )
    assert group.calls == [("remove", USER_ID), ("remove", other_id)]
    assert not group.member_ids


def test_group_remove_value_filter_on_missing_entry_key_removes_nothing() -> None:
    group = _FakeGroup([USER_ID])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path='members[$ref eq "urn:x"]')],
    )
    assert not group.calls
    assert group.member_ids == [USER_ID]


def test_group_remove_value_filter_invalid_uuid_is_invalid_value() -> None:
    group = _FakeGroup([USER_ID])
    detail = _apply_group_error(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path='members[value eq "not-a-uuid"]')],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert not group.calls


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"value": str(USER_ID)}, id="single-object"),
        pytest.param([{"value": str(USER_ID)}], id="list"),
    ],
)
def test_group_remove_members_by_value_shapes(value: object) -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", path="members", value=value)],
    )
    assert group.calls == [("remove", USER_ID)]
    assert group.member_ids == [other_id]


def test_group_remove_members_without_value_removes_all() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(group, GROUP_SCHEMA, [ScimPatchOperation(op="remove", path="members")])
    assert group.calls == [("remove", USER_ID), ("remove", other_id)]
    assert not group.member_ids


def test_group_replace_members_matches_payload_exactly() -> None:
    other_id = uuid.uuid4()
    added_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [
            ScimPatchOperation(
                op="Replace",
                path="members",
                value=[{"value": str(other_id)}, {"value": str(added_id)}],
            )
        ],
    )
    assert group.calls == [("remove", USER_ID), ("add", added_id)]
    assert set(group.member_ids) == {other_id, added_id}


def test_group_no_path_replace_applies_display_name_and_members() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [
            ScimPatchOperation(
                op="replace",
                value={"displayName": "Renamed", "members": [{"value": str(USER_ID)}]},
            )
        ],
    )
    assert group.calls == [("rename", "Renamed"), ("remove", other_id)]
    assert group.member_ids == [USER_ID]


def test_group_no_path_remove_expands_members_value() -> None:
    other_id = uuid.uuid4()
    group = _FakeGroup([USER_ID, other_id])
    _apply_group(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="remove", value={"members": [{"value": str(USER_ID)}]})],
    )
    assert group.calls == [("remove", USER_ID)]
    assert group.member_ids == [other_id]


def test_group_add_invalid_member_uuid_is_invalid_value() -> None:
    group = _FakeGroup([])
    detail = _apply_group_error(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="add", path="members", value=[{"value": "not-a-uuid"}])],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert not group.calls


@pytest.mark.parametrize(
    ("operation", "expected_external_id"),
    [
        pytest.param({"op": "replace", "path": "externalId", "value": "grp-1"}, "grp-1", id="replace"),
        pytest.param({"op": "remove", "path": "externalId"}, None, id="remove"),
    ],
)
def test_group_external_id_patch_calls_target(
    operation: dict[str, object],
    expected_external_id: str | None,
) -> None:
    group = _FakeGroup([])
    _apply_group(group, GROUP_SCHEMA, [ScimPatchOperation(**operation)])
    assert group.calls == [("externalId", expected_external_id)]


def test_group_external_id_too_long_is_invalid_value() -> None:
    group = _FakeGroup([])
    detail = _apply_group_error(
        group,
        GROUP_SCHEMA,
        [ScimPatchOperation(op="replace", path="externalId", value="x" * 256)],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_VALUE
    assert not group.calls


def test_group_external_id_patch_without_target_callback_is_invalid_path() -> None:
    group = _FakeGroup([])
    target = GroupPatchTarget(
        rename=group.rename,
        list_member_ids=group.list_member_ids,
        add_member=group.add_member,
        remove_member=group.remove_member,
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            apply_group_patch_operations(
                target,
                GROUP_SCHEMA,
                [ScimPatchOperation(op="replace", path="externalId", value="grp-1")],
            )
        )
    assert exc_info.value.status_code == 400


def test_group_engine_rejects_unhandled_registry_attribute() -> None:
    group = _FakeGroup([])
    detail = _apply_group_error(
        group,
        _CUSTOM_USER_SCHEMA,
        [ScimPatchOperation(op="replace", path="nick", value="x")],
    )
    assert detail["scimType"] == SCIM_TYPE_INVALID_PATH


# ── HTTP route integration ──────────────────────────────────────────


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


@pytest.fixture
def client(scim_client: Callable[..., TestClient]) -> TestClient:
    return scim_client()


def test_http_recorded_okta_name_patch_applies_and_renders(client: TestClient) -> None:
    account = make_user(display_name="Scim Okta")
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "name.familyName", "value": "Okta-Updated"}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert account.display_name == "Scim Okta-Updated"
    payload = resp.json()
    assert payload["name"]["givenName"] == "Scim"
    assert payload["name"]["familyName"] == "Okta-Updated"


def test_http_recorded_entra_capitalised_replace_deactivates(client: TestClient) -> None:
    account = make_user()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "Replace", "path": "active", "value": False}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(return_value=account)) as deactivate,
        patch("farna.api.routes.scim.assert_not_last_admin", new=AsyncMock()),
        patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["active"] is False
    deactivate.assert_awaited_once()


def test_http_no_path_replace_applies_and_renders(client: TestClient) -> None:
    account = make_user(display_name="Old Name")
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [
            {
                "op": "replace",
                "value": {
                    "userName": "no.path@example.com",
                    "name": {"givenName": "No", "familyName": "Path"},
                },
            }
        ],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert account.email == "no.path@example.com"
    assert account.display_name == "No Path"


def test_http_unknown_path_is_400_invalid_path(client: TestClient) -> None:
    account = make_user(display_name="Jane Doe")
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "nickName", "value": "x"}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="invalidPath")
    assert account.display_name == "Jane Doe"


def test_http_invalid_value_is_400_invalid_value(client: TestClient) -> None:
    account = make_user()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "active", "value": "maybe"}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="invalidValue")


def test_http_extension_root_patch_add_replace_remove_renders_consistently(client: TestClient) -> None:
    account = make_user(display_name="Jane Doe")
    membership = make_membership()

    def _body(operation: dict[str, object]) -> dict[str, object]:
        return {"schemas": [PATCH_SCHEMA], "Operations": [operation]}

    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        added = client.patch(
            f"/scim/v2/Users/{USER_ID}",
            json=_body(
                {
                    "op": "add",
                    "path": ENTERPRISE_USER_SCHEMA_URN,
                    "value": {"department": "Platform", "manager": {"value": str(USER_ID)}},
                }
            ),
            headers=AUTH_HEADERS,
        )
        replaced = client.patch(
            f"/scim/v2/Users/{USER_ID}",
            json=_body({"op": "replace", "path": ENTERPRISE_USER_SCHEMA_URN, "value": {"division": "Engineering"}}),
            headers=AUTH_HEADERS,
        )
        removed = client.patch(
            f"/scim/v2/Users/{USER_ID}",
            json=_body({"op": "remove", "path": ENTERPRISE_USER_SCHEMA_URN}),
            headers=AUTH_HEADERS,
        )

    assert added.status_code == 200, added.text
    assert added.json()[ENTERPRISE_USER_SCHEMA_URN] == {
        "department": "Platform",
        "manager": {
            "value": str(USER_ID),
            "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}",
            "displayName": "Manager",
        },
    }
    assert ENTERPRISE_USER_SCHEMA_URN in added.json()["schemas"]
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()[ENTERPRISE_USER_SCHEMA_URN] == {"division": "Engineering"}
    assert ENTERPRISE_USER_SCHEMA_URN in replaced.json()["schemas"]
    assert removed.status_code == 200, removed.text
    assert ENTERPRISE_USER_SCHEMA_URN not in removed.json()
    assert removed.json()["schemas"] == [USER_SCHEMA.urn]


def test_http_remove_optional_attributes_omits_them_from_the_patch_response(client: TestClient) -> None:
    account = make_user(
        email="jane@example.com",
        display_name="Jane Doe",
        scim_display_name="Display",
        scim_name_given="Jane",
        scim_name_family="Doe",
        scim_emails=[{"value": "jane@example.com", "type": "work", "primary": True}],
    )
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [
            {"op": "remove", "path": "displayName"},
            {"op": "remove", "path": "name"},
            {"op": "remove", "path": "emails"},
            {"op": "remove", "path": "active"},
        ],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=make_membership())),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert "displayName" not in payload
    assert "name" not in payload
    assert "emails" not in payload
    assert "active" not in payload
    assert set(account.scim_unassigned) == {"displayName", "name", "emails", "active"}


def test_http_emails_add_without_stored_list_returns_only_the_added_emails(client: TestClient) -> None:
    account = make_user(email="jane@example.com", display_name="Jane Doe", scim_emails=None)
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "add", "path": "emails", "value": [{"value": "added@example.com", "type": "other", "primary": True}]}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=make_membership())),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["emails"] == [{"value": "added@example.com", "type": "other", "primary": True}]


def test_http_value_filter_removes_one_member_from_multi_member_group(client: TestClient) -> None:
    other_id = uuid.uuid4()
    team = make_team()
    memberships = [make_membership(account_id=USER_ID), make_membership(account_id=other_id)]
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "remove", "path": f'members[value eq "{USER_ID}"]'}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_group", return_value=team),
        patch("farna.api.routes.scim.scim_list_group_members", return_value=memberships),
        patch("farna.api.routes.scim.scim_remove_group_member", new=AsyncMock(return_value=True)) as remove_member,
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    remove_member.assert_awaited_once()
    assert remove_member.await_args.args[2] == USER_ID


def test_http_add_member_persists_viewer_role_through_crud(client: TestClient) -> None:
    team = make_team()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "Add", "path": "members", "value": [{"value": str(USER_ID)}]}],
    }
    membership = make_membership(account_id=USER_ID, role="viewer")
    with (
        patch("farna.api.routes.scim.scim_get_group", return_value=team),
        patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
        patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
        patch("farna.db.crud.scim.get_membership_by_team_and_account", new=AsyncMock(return_value=None)),
        patch("farna.db.crud.scim.add_team_member", new=AsyncMock(return_value=membership)) as add_team_member,
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    add_team_member.assert_awaited_once()
    assert add_team_member.await_args.kwargs["role"] == "viewer"


def test_http_okta_group_member_add_with_display_is_accepted(client: TestClient) -> None:
    team = make_team()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "add", "path": "members", "value": [{"value": str(USER_ID), "display": "someone@example.com"}]}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_group", return_value=team),
        patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
        patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
        patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    add_member.assert_awaited_once()
    assert add_member.await_args.kwargs["user_id"] == USER_ID


def test_http_okta_group_rename_echoing_own_id_is_accepted(client: TestClient) -> None:
    team = make_team()
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "value": {"id": str(TEAM_ID), "displayName": "new name"}}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_group", return_value=team),
        patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
        patch("farna.api.routes.scim.scim_update_group", new=AsyncMock()) as update_group,
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    update_group.assert_awaited_once()
    assert update_group.await_args.kwargs == {"name": "new name"}


def test_http_user_no_path_replace_echoing_own_id_is_accepted(client: TestClient) -> None:
    account = make_user(display_name="Scim Okta")
    body = {
        "schemas": [PATCH_SCHEMA],
        "Operations": [{"op": "replace", "value": {"id": str(USER_ID), "name": {"familyName": "Renamed"}}}],
    }
    with (
        patch("farna.api.routes.scim.scim_get_user", return_value=account),
        patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        patch("farna.api.routes.scim.set_rls_org"),
    ):
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["name"]["familyName"] == "Renamed"
