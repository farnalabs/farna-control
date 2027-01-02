"""Unit tests for SCIM discovery endpoints (/Schemas, /ResourceTypes) (FAR-3221).

RFC 7643 sections 5 and 6 require the schema and resource-type discovery
documents; Microsoft Entra fetches both while configuring provisioning. These
tests pin the ListResponse envelope, the SCIM media type, the registry-derived
attribute metadata, truthful omission of unimplemented attributes, the per-id
lookups and the RFC 7644 noTarget error, the ServiceProviderConfig meta and
documentationUri, and the Entra-style discovery walk.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes import scim as scim_routes
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA_URN,
    GROUP_SCHEMA,
    GROUP_SCHEMA_URN,
    LIST_RESPONSE_SCHEMA_URN,
    RESOURCE_TYPE_SCHEMA_URN,
    SCHEMA_DOCUMENT_SCHEMA_URN,
    SERVICE_PROVIDER_CONFIG_SCHEMA_URN,
    TYPE_STRING,
    USER_SCHEMA,
    USER_SCHEMA_URN,
    ScimAttribute,
)
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    PATCH_USER_BODY,
    USER_ID,
    assert_scim_error,
    assert_scim_media_type,
    make_settings,
)

#: A configured public origin (not the placeholder default) for absolute meta.location.
CONFIGURED_PUBLIC_URL = "https://control.example.com"


def _team_plan() -> DbPlanContext:
    return DbPlanContext(FeatureFlagRegistry(current_tier="team"))


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    app.dependency_overrides[get_scim_plan_context] = _team_plan
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


def _get(client: TestClient, path: str) -> object:
    return client.get(path, headers=AUTH_HEADERS)


def _resource_by_id(resources: list[dict[str, object]], resource_id: str) -> dict[str, object]:
    return next(resource for resource in resources if resource["id"] == resource_id)


# ── /Schemas ─────────────────────────────────────────────────────────


class TestSchemasList:
    def test_returns_scim_list_response_with_all_registry_schemas(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/Schemas", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        body = resp.json()
        assert body["schemas"] == [LIST_RESPONSE_SCHEMA_URN]
        assert body["totalResults"] == 3
        assert body["itemsPerPage"] == 3
        assert body["startIndex"] == 1
        ids = {resource["id"] for resource in body["Resources"]}
        assert ids == {USER_SCHEMA_URN, GROUP_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN}

    def test_each_schema_document_is_an_rfc_7643_schema_resource(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/Schemas", headers=AUTH_HEADERS)
        resources = resp.json()["Resources"]
        for resource in resources:
            assert resource["schemas"] == [SCHEMA_DOCUMENT_SCHEMA_URN]
            assert isinstance(resource["name"], str)
            assert resource["name"]
            assert isinstance(resource["description"], str)
            assert resource["description"]
            assert isinstance(resource["attributes"], list)
            meta = resource["meta"]
            assert meta["resourceType"] == "Schema"
            assert meta["location"] == f"/scim/v2/Schemas/{resource['id']}"

    def test_publishes_registry_attributes_and_omits_unimplemented_ones(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resources = scim_client().get("/scim/v2/Schemas", headers=AUTH_HEADERS).json()["Resources"]
        user = _resource_by_id(resources, USER_SCHEMA_URN)
        user_attributes = {attribute["name"]: attribute for attribute in user["attributes"]}
        assert "userName" in user_attributes
        assert user_attributes["userName"]["required"] is True
        assert "name" in user_attributes
        assert "active" in user_attributes
        assert "displayName" in user_attributes
        assert "emails" in user_attributes
        assert user_attributes["emails"]["multiValued"] is True
        assert "groups" in user_attributes
        assert user_attributes["groups"]["mutability"] == "readOnly"
        assert "id" not in user_attributes
        assert "externalId" in user_attributes
        assert user_attributes["externalId"]["type"] == TYPE_STRING
        assert "meta" not in user_attributes
        assert "nickName" not in user_attributes
        name_sub_attributes = [sub["name"] for sub in user_attributes["name"]["subAttributes"]]
        assert name_sub_attributes == ["formatted", "givenName", "middleName", "familyName"]
        email_sub_attributes = {sub["name"] for sub in user_attributes["emails"]["subAttributes"]}
        assert email_sub_attributes == {"value", "type", "primary"}
        group_sub_attributes = {sub["name"] for sub in user_attributes["groups"]["subAttributes"]}
        assert group_sub_attributes == {"value", "$ref", "display"}

        group = _resource_by_id(resources, GROUP_SCHEMA_URN)
        group_attributes = {attribute["name"]: attribute for attribute in group["attributes"]}
        assert group_attributes["displayName"]["required"] is True
        assert "externalId" in group_attributes
        assert group_attributes["externalId"]["type"] == TYPE_STRING
        members = group_attributes["members"]
        member_sub_attributes = {sub["name"]: sub for sub in members["subAttributes"]}
        assert "$ref" in member_sub_attributes
        assert member_sub_attributes["$ref"]["referenceTypes"] == ["User", "Group"]
        assert member_sub_attributes["type"]["canonicalValues"] == ["User", "Group"]
        assert "display" not in member_sub_attributes

        enterprise = _resource_by_id(resources, ENTERPRISE_USER_SCHEMA_URN)
        enterprise_attributes = {attribute["name"]: attribute for attribute in enterprise["attributes"]}
        assert set(enterprise_attributes) == {"department", "division", "organization", "employeeNumber", "manager"}
        manager_sub_attributes = {sub["name"]: sub for sub in enterprise_attributes["manager"]["subAttributes"]}
        assert set(manager_sub_attributes) == {"value", "$ref", "displayName"}
        assert manager_sub_attributes["displayName"]["mutability"] == "readOnly"

    def test_get_schema_by_urn(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get(f"/scim/v2/Schemas/{USER_SCHEMA_URN}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        document = resp.json()
        assert document["id"] == USER_SCHEMA_URN
        assert document["name"] == "User"
        assert document["meta"]["resourceType"] == "Schema"
        assert document["meta"]["location"] == f"/scim/v2/Schemas/{USER_SCHEMA_URN}"

    def test_get_schema_is_case_insensitive(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get(f"/scim/v2/Schemas/{USER_SCHEMA_URN.upper()}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["id"] == USER_SCHEMA_URN

    def test_unknown_schema_is_404_no_target_in_the_scim_envelope(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/Schemas/urn:unknown:schema", headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")


# ── /ResourceTypes ───────────────────────────────────────────────────


class TestResourceTypes:
    def test_list_returns_user_and_group_with_endpoints_schemas_and_meta(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/ResourceTypes", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        body = resp.json()
        assert body["schemas"] == [LIST_RESPONSE_SCHEMA_URN]
        assert body["totalResults"] == 2
        assert body["itemsPerPage"] == 2
        resources = body["Resources"]
        assert {resource["id"] for resource in resources} == {"User", "Group"}

        user = _resource_by_id(resources, "User")
        assert user["schemas"] == [RESOURCE_TYPE_SCHEMA_URN]
        assert user["name"] == "User"
        assert user["endpoint"] == "/Users"
        assert user["schema"] == USER_SCHEMA_URN
        assert user["schemaExtensions"] == [{"schema": ENTERPRISE_USER_SCHEMA_URN, "required": False}]
        assert user["meta"]["resourceType"] == "ResourceType"
        assert user["meta"]["location"] == "/scim/v2/ResourceTypes/User"

        group = _resource_by_id(resources, "Group")
        assert group["schemas"] == [RESOURCE_TYPE_SCHEMA_URN]
        assert group["endpoint"] == "/Groups"
        assert group["schema"] == GROUP_SCHEMA_URN
        assert "schemaExtensions" not in group
        assert group["meta"]["location"] == "/scim/v2/ResourceTypes/Group"

    @pytest.mark.parametrize(
        ("resource_type_id", "expected_urn"),
        [
            pytest.param("User", USER_SCHEMA_URN, id="User"),
            pytest.param("Group", GROUP_SCHEMA_URN, id="Group"),
            pytest.param("user", USER_SCHEMA_URN, id="case-insensitive"),
        ],
    )
    def test_get_resource_type_by_id(
        self,
        scim_client: Callable[..., TestClient],
        resource_type_id: str,
        expected_urn: str,
    ) -> None:
        resp = scim_client().get(f"/scim/v2/ResourceTypes/{resource_type_id}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        document = resp.json()
        assert document["schema"] == expected_urn
        assert document["meta"]["resourceType"] == "ResourceType"

    def test_unknown_resource_type_is_404_no_target_in_the_scim_envelope(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/ResourceTypes/Device", headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")


# ── ServiceProviderConfig discovery metadata ─────────────────────────


class TestServiceProviderConfigMetadata:
    def test_advertises_documentation_uri_and_meta(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        resp = scim_client().get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        document = resp.json()
        assert document["schemas"] == [SERVICE_PROVIDER_CONFIG_SCHEMA_URN]
        assert document["documentationUri"] == "https://farna.dev/docs/scim-provisioning"
        assert document["meta"]["resourceType"] == "ServiceProviderConfig"
        assert document["meta"]["location"] == "/scim/v2/ServiceProviderConfig"

    def test_uses_a_relative_location_when_public_url_is_unset(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        client = scim_client(settings=lambda: make_settings(public_url=""))
        resp = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["meta"]["location"] == "/scim/v2/ServiceProviderConfig"

    def test_uses_a_relative_location_for_the_placeholder_default_public_url(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        client = scim_client(settings=lambda: make_settings(public_url="http://localhost:8000"))
        resp = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["meta"]["location"] == "/scim/v2/ServiceProviderConfig"

    def test_uses_a_configured_public_url_for_absolute_locations(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        client = scim_client(settings=lambda: make_settings(public_url=f"{CONFIGURED_PUBLIC_URL}/"))
        spc = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert spc.status_code == 200
        assert spc.json()["meta"]["location"] == f"{CONFIGURED_PUBLIC_URL}/scim/v2/ServiceProviderConfig"
        schemas = client.get("/scim/v2/Schemas", headers=AUTH_HEADERS)
        assert schemas.status_code == 200
        locations = {resource["meta"]["location"] for resource in schemas.json()["Resources"]}
        assert f"{CONFIGURED_PUBLIC_URL}/scim/v2/Schemas/{USER_SCHEMA_URN}" in locations
        resource_types = client.get("/scim/v2/ResourceTypes", headers=AUTH_HEADERS)
        assert resource_types.status_code == 200
        resource_type_locations = {resource["meta"]["location"] for resource in resource_types.json()["Resources"]}
        assert f"{CONFIGURED_PUBLIC_URL}/scim/v2/ResourceTypes/User" in resource_type_locations


# ── Entra-style discovery walk and auth ──────────────────────────────


class TestDiscoveryWalk:
    def test_service_provider_config_resource_types_then_schemas(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        client = scim_client()
        provider_config = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert provider_config.status_code == 200
        resource_types_response = client.get("/scim/v2/ResourceTypes", headers=AUTH_HEADERS)
        assert resource_types_response.status_code == 200
        resource_types = resource_types_response.json()["Resources"]
        for resource_type in resource_types:
            schema_response = client.get(f"/scim/v2/Schemas/{resource_type['schema']}", headers=AUTH_HEADERS)
            assert schema_response.status_code == 200
            schema_document = schema_response.json()
            assert schema_document["id"] == resource_type["schema"]
            registered = next(schema for schema in (USER_SCHEMA, GROUP_SCHEMA) if schema.urn == resource_type["schema"])
            assert f"/scim/v2{resource_type['endpoint']}" == registered.endpoint
        schemas_response = client.get("/scim/v2/Schemas", headers=AUTH_HEADERS)
        assert schemas_response.status_code == 200
        assert schemas_response.json()["totalResults"] == 3

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param("/scim/v2/Schemas", id="schemas-list"),
            pytest.param(f"/scim/v2/Schemas/{USER_SCHEMA_URN}", id="schema-by-id"),
            pytest.param("/scim/v2/ResourceTypes", id="resource-types-list"),
            pytest.param("/scim/v2/ResourceTypes/User", id="resource-type-by-id"),
        ],
    )
    def test_unauthenticated_request_is_the_scim_401_envelope(
        self,
        scim_client: Callable[..., TestClient],
        path: str,
    ) -> None:
        client = scim_client(principal=False)
        resp = client.get(path)
        assert_scim_error(resp, 401)
        assert resp.headers["www-authenticate"] == "Bearer"


# ── Advertised-unsupported capabilities are refused (AC7) ───────────


class TestAdvertisedUnsupportedCapabilities:
    @pytest.mark.parametrize(
        "query",
        [
            pytest.param("sortBy=userName", id="sort-by"),
            pytest.param("sortOrder=ascending", id="sort-order"),
            pytest.param("sortBy=userName&sortOrder=ascending", id="both"),
        ],
    )
    def test_sorting_parameters_on_users_are_scim_errors(
        self,
        scim_client: Callable[..., TestClient],
        query: str,
    ) -> None:
        client = scim_client()
        with patch("farna.api.routes.scim.scim_list_users", new=AsyncMock()) as list_users:
            resp = client.get(f"/scim/v2/Users?{query}", headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        list_users.assert_not_awaited()

    def test_sorting_parameters_on_groups_are_scim_errors(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with patch("farna.api.routes.scim.scim_list_groups", new=AsyncMock()) as list_groups:
            resp = client.get("/scim/v2/Groups?sortBy=displayName", headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        list_groups.assert_not_awaited()

    @pytest.mark.parametrize("header", ["If-Match", "If-None-Match"])
    def test_conditional_headers_are_scim_412_errors(self, scim_client: Callable[..., TestClient], header: str) -> None:
        client = scim_client()
        headers = {**AUTH_HEADERS, header: 'W/"does-not-exist"'}
        with patch("farna.api.routes.scim.scim_get_user", new=AsyncMock()) as get_user:
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=headers)
        assert_scim_error(resp, 412)
        get_user.assert_not_awaited()

    def test_conditional_header_on_a_list_is_also_refused(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with patch("farna.api.routes.scim.scim_list_users", new=AsyncMock()) as list_users:
            resp = client.get("/scim/v2/Users", headers={**AUTH_HEADERS, "If-None-Match": '"anything"'})
        assert_scim_error(resp, 412)
        list_users.assert_not_awaited()


# ── Registry metadata helpers ────────────────────────────────────────


class TestDiscoveryMetadataHelpers:
    def test_registry_exposes_canonical_values_and_reference_types(self) -> None:
        assert USER_SCHEMA.find("emails.type").to_dict()["canonicalValues"] == ["work", "home", "other"]
        assert GROUP_SCHEMA.find("members.$ref").to_dict()["referenceTypes"] == ["User", "Group"]
        assert GROUP_SCHEMA.find("members.type").to_dict()["canonicalValues"] == ["User", "Group"]

    def test_canonical_values_apply_only_to_string_attributes(self) -> None:
        with pytest.raises(ValueError, match="canonical values apply only to string"):
            ScimAttribute(name="ref", type="reference", description="A reference.", canonical_values=("x",))

    def test_reference_types_apply_only_to_reference_attributes(self) -> None:
        with pytest.raises(ValueError, match="reference types apply only to reference"):
            ScimAttribute(name="label", type=TYPE_STRING, description="A label.", reference_types=("User",))

    def test_relative_endpoint_rejects_a_path_outside_the_scim_prefix(self) -> None:
        with pytest.raises(ValueError, match="not under /scim/v2"):
            scim_routes._relative_resource_endpoint("/api/v1/People")
