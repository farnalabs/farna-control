from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from farna.connectors.credential_issuance import (
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    UNPINNED_AGENT_VERSION,
    AgentIdentity,
    ConnectorCredentialRequest,
    ConnectorCredentialScopeError,
    IssuedConnectorCredential,
    agent_identities_for_nodes,
    agent_identities_from_snapshot,
    agent_identity_for_node,
    connector_credential_class,
    current_agent_identity,
    github_app_config_present,
    run_agent_identities,
    set_run_agent_identities,
)

_ORG = "11111111-1111-4111-8111-111111111111"
_PIPELINE = "22222222-2222-4222-8222-222222222222"
_NODE = "node-review"
_VERSION = "33333333-3333-4333-8333-333333333333"


def test_agent_identity_canonical_digest_and_header() -> None:
    identity = AgentIdentity(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )

    assert identity.canonical == f"{_ORG}/{_PIPELINE}/{_NODE}/{_VERSION}"
    assert identity.digest == hashlib.sha256(identity.canonical.encode("utf-8")).hexdigest()
    assert identity.header_value == identity.canonical


def test_agent_identity_to_dict_round_trips() -> None:
    identity = agent_identity_for_node(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )

    restored = AgentIdentity.from_dict(identity.to_dict())

    assert restored == identity


@pytest.mark.parametrize("bad", ["", "   ", "line\nbreak", "nul\x00byte"])
def test_agent_identity_rejects_blank_or_multiline_parts(bad: str) -> None:
    with pytest.raises(ValueError, match="agent identity"):
        AgentIdentity(
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            node_id=bad,
            agent_version=_VERSION,
        )


def test_agent_identity_from_dict_rejects_malformed_shapes() -> None:
    assert AgentIdentity.from_dict(None) is None
    assert AgentIdentity.from_dict({"organisation_id": _ORG}) is None
    assert AgentIdentity.from_dict({"organisation_id": _ORG, "pipeline_id": _PIPELINE, "node_id": "", "agent_version": _VERSION}) is None


def test_agent_identity_for_node_defaults_to_unpinned() -> None:
    identity = agent_identity_for_node(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=None,
    )

    assert identity.agent_version == UNPINNED_AGENT_VERSION


def test_agent_identities_for_nodes_maps_pinned_versions() -> None:
    version = SimpleNamespace(id=uuid.UUID(_VERSION))
    identities = agent_identities_for_nodes(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        nodes=[{"id": _NODE}, {"id": "other-node"}, "not-a-node"],
        agent_versions_by_node={_NODE: version},
    )

    assert identities[_NODE].agent_version == _VERSION
    assert identities["other-node"].agent_version == UNPINNED_AGENT_VERSION


def test_agent_identities_from_snapshot_prefers_recorded_binding_identity() -> None:
    recorded = agent_identity_for_node(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id="connector-node",
        agent_version=_VERSION,
    )
    snapshot = SimpleNamespace(
        organisation_id=uuid.UUID(_ORG),
        pipeline_id=uuid.UUID(_PIPELINE),
        graph_json={"nodes": [{"id": "connector-node"}, {"id": "agent-node"}]},
        agent_pins_json={
            "nodes": {
                "agent-node": {
                    "agent_version_id": _VERSION,
                    "agent_identity": agent_identity_for_node(
                        organisation_id=_ORG,
                        pipeline_id=_PIPELINE,
                        node_id="agent-node",
                        agent_version=_VERSION,
                    ).to_dict(),
                },
            },
        },
        connector_bindings_json=[
            {"node_id": "connector-node", "agent_identity": recorded.to_dict()},
            {"node_id": "unpinned-connector"},
            "malformed",
        ],
    )

    identities = agent_identities_from_snapshot(snapshot)

    assert identities["connector-node"] == recorded
    assert identities["agent-node"].agent_version == _VERSION
    assert identities["unpinned-connector"].agent_version == UNPINNED_AGENT_VERSION
    assert "malformed" not in identities


def test_agent_identities_from_snapshot_without_org_returns_empty() -> None:
    snapshot = SimpleNamespace(pipeline_id=_PIPELINE, graph_json={"nodes": [{"id": _NODE}]})

    assert not agent_identities_from_snapshot(snapshot)


def test_agent_identities_from_snapshot_derives_unrecorded_nodes_from_pins() -> None:
    snapshot = SimpleNamespace(
        organisation_id=uuid.UUID(_ORG),
        pipeline_id=uuid.UUID(_PIPELINE),
        graph_json={"nodes": [{"id": _NODE}]},
        agent_pins_json={"nodes": {_NODE: {"agent_version_id": _VERSION}}},
        connector_bindings_json=None,
    )

    identities = agent_identities_from_snapshot(snapshot)

    assert identities[_NODE].agent_version == _VERSION
    assert identities[_NODE].canonical == f"{_ORG}/{_PIPELINE}/{_NODE}/{_VERSION}"


@pytest.mark.parametrize(
    ("connector_type", "config", "expected"),
    [
        ("github", {"github_app_id": "123", "github_installation_id": "456"}, CREDENTIAL_CLASS_SHORT_LIVED),
        ("github", {"github_app_id": "123"}, CREDENTIAL_CLASS_STATIC),
        ("github", {"github_app_id": "  ", "github_installation_id": "456"}, CREDENTIAL_CLASS_STATIC),
        ("github", None, CREDENTIAL_CLASS_STATIC),
        ("linear", {"github_app_id": "123", "github_installation_id": "456"}, CREDENTIAL_CLASS_STATIC),
        ("GITHUB", {"github_app_id": 123, "github_installation_id": 456}, CREDENTIAL_CLASS_SHORT_LIVED),
        (None, {"github_app_id": "123", "github_installation_id": "456"}, CREDENTIAL_CLASS_STATIC),
    ],
)
def test_connector_credential_class(
    connector_type: str | None,
    config: dict[str, Any] | None,
    expected: str,
) -> None:
    assert connector_credential_class(connector_type, config) == expected


def test_github_app_config_present_rejects_non_mapping() -> None:
    assert github_app_config_present({"github_app_id": "1", "github_installation_id": "2"}) is True
    assert github_app_config_present({"github_app_id": "", "github_installation_id": "2"}) is False
    assert github_app_config_present(None) is False


def test_issued_connector_credential_validates_class_and_secret() -> None:
    with pytest.raises(ValueError, match="invalid credential_class"):
        IssuedConnectorCredential(issuer="github_app", credential_class="ephemeral", secret="ghs_x")
    with pytest.raises(ValueError, match="secret must be non-empty"):
        IssuedConnectorCredential(issuer="github_app", credential_class=CREDENTIAL_CLASS_SHORT_LIVED, secret="")


def test_issued_connector_credential_hides_secret_from_repr_and_carries_metadata() -> None:
    expires_at = datetime(2026, 1, 1, tzinfo=UTC)
    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret="ghs_top_secret",
        expires_at=expires_at,
        scopes={"repositories": ["repo"], "permissions": {"contents": "read"}},
    )

    assert "ghs_top_secret" not in repr(credential)
    assert "ghs_top_secret" not in str(credential)
    assert credential.issuer == "github_app"
    assert credential.credential_class == CREDENTIAL_CLASS_SHORT_LIVED
    assert credential.expires_at == expires_at
    assert credential.scopes == {"repositories": ["repo"], "permissions": {"contents": "read"}}


def test_connector_credential_scope_error_carries_code_and_detail() -> None:
    error = ConnectorCredentialScopeError("github_scope_invalid", "bad scope")

    assert error.code == "github_scope_invalid"
    assert error.detail == "bad scope"
    assert "github_scope_invalid" in str(error)


def test_connector_credential_request_defaults() -> None:
    identity = agent_identity_for_node(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )
    request = ConnectorCredentialRequest(identity=identity)

    assert request.operation == "query"
    assert request.ttl_seconds == 3600
    assert not request.resources


def test_run_agent_identities_context_round_trip() -> None:
    identity = agent_identity_for_node(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )
    try:
        set_run_agent_identities({_NODE: identity})
        assert current_agent_identity(_NODE) == identity
        assert current_agent_identity("missing") is None
    finally:
        set_run_agent_identities(None)
    assert current_agent_identity(_NODE) is None


def test_agent_identities_for_nodes_skips_missing_id_and_accepts_plain_version() -> None:
    identities = agent_identities_for_nodes(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        nodes=[{"id": None}, {"id": _NODE}],
        agent_versions_by_node={_NODE: "raw-version"},
    )

    assert list(identities) == [_NODE]
    assert identities[_NODE].agent_version == "raw-version"


def test_agent_identities_from_snapshot_tolerates_malformed_shapes() -> None:
    base = {
        "organisation_id": uuid.UUID(_ORG),
        "pipeline_id": uuid.UUID(_PIPELINE),
        "graph_json": None,
        "agent_pins_json": None,
        "connector_bindings_json": None,
    }

    bad_pins = agent_identities_from_snapshot(SimpleNamespace(**{**base, "agent_pins_json": []}))
    bad_pin_nodes = agent_identities_from_snapshot(SimpleNamespace(**{**base, "agent_pins_json": {"nodes": "bad"}}))
    malformed = agent_identities_from_snapshot(
        SimpleNamespace(
            **{
                **base,
                "agent_pins_json": {"nodes": {"bad-entry": "not-a-mapping"}},
                "connector_bindings_json": [{"node_id": None}, "not-a-mapping"],
                "graph_json": {"nodes": "not-a-list"},
            },
        ),
    )

    assert not bad_pins
    assert not bad_pin_nodes
    assert not malformed


def test_agent_identities_from_snapshot_ignores_non_sequence_bindings() -> None:
    snapshot = SimpleNamespace(
        organisation_id=uuid.UUID(_ORG),
        pipeline_id=uuid.UUID(_PIPELINE),
        graph_json={"nodes": [{"id": _NODE}]},
        agent_pins_json=None,
        connector_bindings_json={"not": "a-sequence"},
    )

    identities = agent_identities_from_snapshot(snapshot)

    assert identities[_NODE].agent_version == UNPINNED_AGENT_VERSION


def test_agent_identities_from_snapshot_pin_without_version_is_unpinned() -> None:
    snapshot = SimpleNamespace(
        organisation_id=uuid.UUID(_ORG),
        pipeline_id=uuid.UUID(_PIPELINE),
        graph_json={"nodes": [{"id": _NODE}]},
        agent_pins_json={"nodes": {_NODE: {}}},
        connector_bindings_json=None,
    )

    identities = agent_identities_from_snapshot(snapshot)

    assert identities[_NODE].agent_version == UNPINNED_AGENT_VERSION


def test_run_agent_identities_context_binds_and_restores_previous_mapping() -> None:
    identity = AgentIdentity(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )
    other = AgentIdentity(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id="node-other",
        agent_version=_VERSION,
    )
    set_run_agent_identities({_NODE: identity})
    try:
        with run_agent_identities({"node-other": other}):
            assert current_agent_identity(_NODE) is None
            assert current_agent_identity("node-other") == other
        assert current_agent_identity(_NODE) == identity
        assert current_agent_identity("node-other") is None
    finally:
        set_run_agent_identities(None)
