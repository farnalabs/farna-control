"""Unit tests for the SCIM resource schema registry (FAR-3220).

The registry is the single description of every SCIM attribute the install
understands, so these tests pin three properties:

* the core User, Group and enterprise User attributes exist with the RFC 7643
  flags the protocol depends on (required, mutability, multi-valued, ...);
* the resource serialisers build their payloads FROM the registry - removing or
  renaming a registry attribute changes the rendered resource;
* the ServiceProviderConfig document advertises the registry's URN rather than
  a private literal.

Nothing here starts a server, a database or a settings object: the registry and
the serialisers are pure functions.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from farna.api.routes import scim as scim_routes
from farna.api.routes.scim import _group_to_scim, _scim_error, _user_to_scim
from farna.scim import schema as scim_schema
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA,
    ERROR_SCHEMA_URN,
    GROUP_SCHEMA,
    READ_ONLY,
    READ_WRITE,
    RETURNED_ALWAYS,
    RETURNED_DEFAULT,
    SERVICE_PROVIDER_CONFIG_SCHEMA_URN,
    TYPE_BOOLEAN,
    TYPE_COMPLEX,
    TYPE_REFERENCE,
    TYPE_STRING,
    UNIQUENESS_GLOBAL,
    UNIQUENESS_NONE,
    UNIQUENESS_SERVER,
    USER_SCHEMA,
    ScimAttribute,
    ScimSchema,
    group_member_ref,
)
from tests.unit.scim.helpers import TEAM_ID, USER_ID, make_settings, make_team, make_user

BASE_URL = "https://control.farna.dev"


# ── Core User attribute definitions ──────────────────────────────────


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param(
            "userName",
            (TYPE_STRING, False, True, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_SERVER, False, True),
            id="userName",
        ),
        pytest.param(
            "externalId",
            (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True),
            id="externalId",
        ),
        pytest.param(
            "name",
            (TYPE_COMPLEX, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True),
            id="name",
        ),
        pytest.param("displayName", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True), id="displayName"),
        pytest.param("nickName", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="nickName"),
        pytest.param("profileUrl", (TYPE_REFERENCE, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="profileUrl"),
        pytest.param("title", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="title"),
        pytest.param("userType", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="userType"),
        pytest.param("preferredLanguage", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="preferredLanguage"),
        pytest.param("locale", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="locale"),
        pytest.param("timezone", (TYPE_STRING, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="timezone"),
        pytest.param("active", (TYPE_BOOLEAN, False, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True), id="active"),
        pytest.param("emails", (TYPE_COMPLEX, True, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True), id="emails"),
        pytest.param("phoneNumbers", (TYPE_COMPLEX, True, False, READ_WRITE, RETURNED_DEFAULT, UNIQUENESS_NONE, False, False), id="phoneNumbers"),
        pytest.param("groups", (TYPE_COMPLEX, True, False, READ_ONLY, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True), id="groups"),
        pytest.param("meta", (TYPE_COMPLEX, False, False, READ_ONLY, RETURNED_DEFAULT, UNIQUENESS_NONE, False, True), id="meta"),
        pytest.param(
            "id",
            (TYPE_STRING, False, True, READ_ONLY, RETURNED_ALWAYS, UNIQUENESS_GLOBAL, True, True),
            id="id",
        ),
    ],
)
def test_user_schema_declares_the_core_attribute_flags(path: str, expected: tuple[object, ...]) -> None:
    """Every core User attribute carries the RFC 7643 flags validation relies on."""
    attribute = USER_SCHEMA.find(path)
    assert (
        attribute.type,
        attribute.multi_valued,
        attribute.required,
        attribute.mutability,
        attribute.returned,
        attribute.uniqueness,
        attribute.case_exact,
        attribute.implemented,
    ) == expected


def test_user_schema_urn_and_resource_type() -> None:
    assert USER_SCHEMA.urn == "urn:ietf:params:scim:schemas:core:2.0:User"
    assert USER_SCHEMA.resource_type == "User"
    assert USER_SCHEMA.endpoint == "/scim/v2/Users"


def test_name_sub_attributes_are_declared_in_registry_order() -> None:
    """The sub-attributes are all declared; their order is the registry's, not RFC 7643's.

    RFC 7643 lists them as formatted, familyName, givenName, middleName. Order is
    not functionally significant for SCIM, so the wire shape is left as declared.
    """
    assert tuple(sub.name for sub in USER_SCHEMA.find("name").sub_attributes) == (
        "formatted",
        "givenName",
        "middleName",
        "familyName",
        "honorificPrefix",
        "honorificSuffix",
    )


def test_multi_valued_sub_attributes_are_declared() -> None:
    assert tuple(sub.name for sub in USER_SCHEMA.find("emails").sub_attributes) == ("value", "type", "primary", "display")
    assert tuple(sub.name for sub in USER_SCHEMA.find("phoneNumbers").sub_attributes) == ("value", "type")
    assert tuple(sub.name for sub in USER_SCHEMA.find("groups").sub_attributes) == ("value", "$ref", "display")


def test_meta_sub_attributes_and_the_unimplemented_version() -> None:
    meta = USER_SCHEMA.find("meta")
    assert tuple(sub.name for sub in meta.sub_attributes) == ("resourceType", "created", "lastModified", "location", "version")
    assert not meta.find_sub_attribute("version").implemented


def test_common_attributes_are_flagged_and_shared() -> None:
    user_common = tuple(attribute.name for attribute in USER_SCHEMA.attributes if attribute.common)
    group_common = tuple(attribute.name for attribute in GROUP_SCHEMA.attributes if attribute.common)
    assert user_common == ("id", "externalId", "meta")
    assert group_common == ("id", "externalId", "meta")


def test_unimplemented_attributes_carry_a_truthful_note() -> None:
    """A discovery document must be able to report the gap, so the note exists."""
    unimplemented = [attribute for attribute in USER_SCHEMA.attributes if not attribute.implemented]
    assert unimplemented
    for attribute in unimplemented:
        assert attribute.note, f"{attribute.name} is unimplemented with no note"


def _attributes_by_effective_implementation(attributes: tuple[ScimAttribute, ...], parent_implemented: bool) -> list[tuple[ScimAttribute, bool]]:
    """Pair each attribute with whether this install honours it, under its parents' flag.

    A sub-attribute of an unimplemented attribute is itself unwritable even where
    its own ``implemented`` default is ``True``, so its effective implementation is
    the conjunction down the tree.
    """
    pairs: list[tuple[ScimAttribute, bool]] = []
    for attribute in attributes:
        effective = parent_implemented and attribute.implemented
        pairs.append((attribute, effective))
        pairs.extend(_attributes_by_effective_implementation(attribute.sub_attributes, effective))
    return pairs


def test_unimplemented_attributes_carry_no_required_constraint() -> None:
    """``required`` is a write-validation contract, so only written attributes claim it.

    An unimplemented attribute (for example ``phoneNumbers`` or the read-only
    ``emails.display``) has no write-validation contract, so neither it nor its
    sub-attributes may be required; the written Group ``members.value`` keeps its
    required flag.
    """
    offenders = [f"{schema.name}.{attribute.name}" for schema in scim_schema.SCHEMAS for attribute, effective in _attributes_by_effective_implementation(schema.attributes, True) if not effective and attribute.required]
    assert not offenders, f"unimplemented attributes must not be required: {offenders}"
    assert GROUP_SCHEMA.find("members.value").required is True


# ── Core Group attribute definitions ─────────────────────────────────


def test_group_schema_urn_and_resource_type() -> None:
    assert GROUP_SCHEMA.urn == "urn:ietf:params:scim:schemas:core:2.0:Group"
    assert GROUP_SCHEMA.resource_type == "Group"
    assert GROUP_SCHEMA.endpoint == "/scim/v2/Groups"


def test_external_id_is_implemented_on_both_resources() -> None:
    assert USER_SCHEMA.find("externalId").implemented is True
    assert GROUP_SCHEMA.find("externalId").implemented is True


def test_group_display_name_is_required_and_server_unique() -> None:
    display_name = GROUP_SCHEMA.find("displayName")
    assert display_name.required is True
    assert display_name.uniqueness == UNIQUENESS_SERVER
    assert display_name.implemented is True


def test_group_members_are_multi_valued_with_a_reference_shape() -> None:
    members = GROUP_SCHEMA.find("members")
    assert members.multi_valued is True
    assert members.type == TYPE_COMPLEX
    assert tuple(sub.name for sub in members.sub_attributes) == ("value", "$ref", "display", "type")
    assert members.find_sub_attribute("value").required is True
    assert not members.find_sub_attribute("display").implemented


# ── Enterprise User extension ────────────────────────────────────────


def test_enterprise_extension_uses_the_extension_urn() -> None:
    assert ENTERPRISE_USER_SCHEMA.urn == "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
    assert ENTERPRISE_USER_SCHEMA.extension is True
    assert not ENTERPRISE_USER_SCHEMA.resource_type


def test_enterprise_extension_declares_the_supported_subset() -> None:
    assert tuple(attribute.name for attribute in ENTERPRISE_USER_SCHEMA.attributes) == (
        "department",
        "division",
        "organization",
        "employeeNumber",
        "manager",
    )


def test_enterprise_manager_matches_rfc_7643_mutability_and_types() -> None:
    """RFC 7643 section 4.3: only ``displayName`` is readOnly; ``value`` is a string id."""
    manager = ENTERPRISE_USER_SCHEMA.find("manager")
    assert manager.mutability == READ_WRITE
    assert tuple(sub.name for sub in manager.sub_attributes) == ("value", "$ref", "displayName")
    value = manager.find_sub_attribute("value")
    assert value.type == TYPE_STRING
    assert value.mutability == READ_WRITE
    reference = manager.find_sub_attribute("$ref")
    assert reference.type == TYPE_REFERENCE
    assert reference.mutability == READ_WRITE
    assert manager.find_sub_attribute("displayName").mutability == READ_ONLY
    assert manager.implemented is True
    assert reference.implemented is False


def test_enterprise_attributes_are_marked_implemented() -> None:
    """The extension subset is persisted and echoed, so discovery advertises it."""
    assert [attribute.name for attribute in ENTERPRISE_USER_SCHEMA.attributes if attribute.implemented] == [
        "department",
        "division",
        "organization",
        "employeeNumber",
        "manager",
    ]
    assert not ENTERPRISE_USER_SCHEMA.find("manager").find_sub_attribute("$ref").implemented


# ── Registry container and lookups ───────────────────────────────────


def test_registry_lists_every_schema() -> None:
    assert scim_schema.SCHEMAS == (USER_SCHEMA, GROUP_SCHEMA, ENTERPRISE_USER_SCHEMA)


def test_find_is_case_insensitive_including_sub_attributes() -> None:
    assert USER_SCHEMA.find("USERNAME").name == "userName"
    assert USER_SCHEMA.find("Name.GivenName").name == "givenName"


def test_find_rejects_an_unknown_attribute() -> None:
    with pytest.raises(KeyError, match="not a User attribute"):
        USER_SCHEMA.find("nickNameTypo")


def test_find_rejects_an_unknown_sub_attribute() -> None:
    with pytest.raises(KeyError, match="not a SCIM sub-attribute"):
        USER_SCHEMA.find("name.nickName")
    with pytest.raises(KeyError, match="not a SCIM sub-attribute"):
        USER_SCHEMA.find("userName.givenName")


def test_registry_objects_are_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        USER_SCHEMA.name = "Account"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        USER_SCHEMA.find("userName").required = False  # type: ignore[misc]
    assert isinstance(USER_SCHEMA.attributes, tuple)


# ── Definition validation ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        pytest.param({"type": "varchar"}, "unknown SCIM attribute type", id="type"),
        pytest.param({"type": TYPE_STRING, "mutability": "writeOnly"}, "unknown SCIM mutability", id="mutability"),
        pytest.param({"type": TYPE_STRING, "returned": "sometimes"}, "unknown SCIM returned value", id="returned"),
        pytest.param({"type": TYPE_STRING, "uniqueness": "tenant"}, "unknown SCIM uniqueness", id="uniqueness"),
    ],
)
def test_attribute_rejects_an_unknown_rfc_vocabulary_value(kwargs: dict[str, str], message: str) -> None:
    """A typo in an RFC flag would otherwise publish a false capability claim."""
    with pytest.raises(ValueError, match=message):
        ScimAttribute(name="field", description="A field.", **kwargs)  # type: ignore[arg-type]


def test_attribute_rejects_sub_attributes_on_a_non_complex_type() -> None:
    with pytest.raises(ValueError, match="only a complex attribute"):
        ScimAttribute(name="field", type=TYPE_STRING, description="A field.", sub_attributes=(ScimAttribute(name="sub", type=TYPE_STRING, description="A sub."),))


def test_attribute_rejects_duplicate_sub_attribute_names() -> None:
    sub = ScimAttribute(name="value", type=TYPE_STRING, description="A value.")
    with pytest.raises(ValueError, match="duplicate sub-attribute"):
        ScimAttribute(name="field", type=TYPE_COMPLEX, description="A field.", sub_attributes=(sub, sub))


def test_schema_rejects_duplicate_attribute_names() -> None:
    attribute = ScimAttribute(name="userName", type=TYPE_STRING, description="A name.")
    with pytest.raises(ValueError, match="duplicate attribute name"):
        ScimSchema(urn="urn:test", name="Test", description="Test", attributes=(attribute, attribute))


# ── Discovery serialisation ──────────────────────────────────────────


def test_schema_to_dict_publishes_external_id_but_omits_other_common_attributes() -> None:
    document = USER_SCHEMA.to_dict()
    assert document["schemas"] == [scim_schema.SCHEMA_DOCUMENT_SCHEMA_URN]
    assert document["id"] == USER_SCHEMA.urn
    assert document["name"] == "User"
    published = [attribute["name"] for attribute in document["attributes"]]  # type: ignore[union-attr]
    assert "userName" in published
    assert "id" not in published
    assert "externalId" in published
    assert "meta" not in published


def test_schema_to_dict_hides_local_implementation_metadata() -> None:
    """``implemented``/``note`` are local, not RFC 7643 attribute fields."""
    published = USER_SCHEMA.to_dict()["attributes"]
    for attribute in published:  # type: ignore[union-attr]
        assert "implemented" not in attribute
        assert "note" not in attribute


def test_attribute_to_dict_only_emits_sub_attributes_when_complex() -> None:
    assert "subAttributes" not in USER_SCHEMA.find("userName").to_dict()
    sub_attributes = USER_SCHEMA.find("name").to_dict()["subAttributes"]
    assert [sub["name"] for sub in sub_attributes] == [  # type: ignore[union-attr]
        "formatted",
        "givenName",
        "middleName",
        "familyName",
        "honorificPrefix",
        "honorificSuffix",
    ]


# ── Serialisers build from the registry ──────────────────────────────


def test_user_payload_uses_only_registry_attributes() -> None:
    payload = _user_to_scim(make_user(), BASE_URL)
    declared = {attribute.name for attribute in USER_SCHEMA.attributes}
    assert set(payload) - {"schemas"} <= declared
    assert payload["schemas"] == [USER_SCHEMA.urn]


def test_removing_a_registry_attribute_removes_it_from_the_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry - not the serialiser - owns the attribute list."""
    without_emails = dataclasses.replace(USER_SCHEMA, attributes=tuple(attribute for attribute in USER_SCHEMA.attributes if attribute.name != "emails"))
    monkeypatch.setattr(scim_routes, "USER_SCHEMA", without_emails)
    payload = _user_to_scim(make_user(), BASE_URL)
    assert "emails" not in payload
    assert payload["userName"] == "jane@example.com"


def test_user_location_is_built_from_the_schema_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    moved = dataclasses.replace(USER_SCHEMA, endpoint="/scim/v2/People")
    monkeypatch.setattr(scim_routes, "USER_SCHEMA", moved)
    payload = _user_to_scim(make_user(), BASE_URL)
    meta = payload["meta"]
    assert isinstance(meta, dict)
    assert meta["resourceType"] == "User"
    assert meta["location"] == f"{BASE_URL}/scim/v2/People/{USER_ID}"


def test_removing_the_members_attribute_removes_it_from_a_group_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    without_members = dataclasses.replace(GROUP_SCHEMA, attributes=tuple(attribute for attribute in GROUP_SCHEMA.attributes if attribute.name != "members"))
    monkeypatch.setattr(scim_routes, "GROUP_SCHEMA", without_members)
    payload = _group_to_scim(make_team(), [], BASE_URL)
    assert "members" not in payload
    assert payload["displayName"] == "Engineering"


def test_group_payload_keeps_the_wire_shape() -> None:
    members = [group_member_ref(str(USER_ID), BASE_URL)]
    payload = _group_to_scim(make_team(), members, BASE_URL)
    assert payload["schemas"] == [GROUP_SCHEMA.urn]
    assert payload["members"] == [{"value": str(USER_ID), "$ref": f"{BASE_URL}/scim/v2/Users/{USER_ID}", "type": "User"}]
    meta = payload["meta"]
    assert isinstance(meta, dict)
    assert meta["location"] == f"{BASE_URL}/scim/v2/Groups/{TEAM_ID}"


def test_group_member_ref_uses_only_implemented_sub_attributes() -> None:
    reference = group_member_ref("abc", "https://example.test")
    members = GROUP_SCHEMA.find("members")
    assert set(reference) == {sub.name for sub in members.sub_attributes if sub.implemented}
    assert "display" not in reference


def test_renderer_coverage_check_accepts_the_imported_registry() -> None:
    """The serialisers' import-time check passes for the shipped registry."""
    scim_schema.assert_renderers(USER_SCHEMA.attributes, scim_routes._USER_VALUE_RENDERERS)


def test_renderer_coverage_check_rejects_an_implemented_attribute_without_a_renderer() -> None:
    attribute = ScimAttribute(name="unrendered", type=TYPE_STRING, description="A field.")
    with pytest.raises(RuntimeError, match="register no renderer"):
        scim_schema.assert_renderers((attribute,), {})


# ── Protocol URNs ────────────────────────────────────────────────────


def test_error_responses_use_the_registry_urn() -> None:
    assert _scim_error(400, "bad").detail["schemas"] == [ERROR_SCHEMA_URN]


def test_service_provider_config_uses_the_registry_urn() -> None:
    document = asyncio.run(scim_routes.get_service_provider_config(make_settings(), None))  # type: ignore[arg-type]
    assert document["schemas"] == [SERVICE_PROVIDER_CONFIG_SCHEMA_URN]


def test_service_provider_config_reads_the_urn_from_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A patched registry constant changes the document: no private literal."""
    monkeypatch.setattr(scim_routes, "SERVICE_PROVIDER_CONFIG_SCHEMA_URN", "urn:test:spc")
    document = asyncio.run(scim_routes.get_service_provider_config(make_settings(), None))  # type: ignore[arg-type]
    assert document["schemas"] == ["urn:test:spc"]
