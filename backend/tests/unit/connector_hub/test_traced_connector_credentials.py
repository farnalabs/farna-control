from __future__ import annotations

from unittest.mock import MagicMock

from farna.connectors.base import ConnectorBase, ConnectorResult, ConnectorType, HealthResult
from farna.connectors.credential_issuance import (
    AgentIdentity,
    ConnectorCredentialRequest,
    IssuedConnectorCredential,
)
from farna.core.connector_hub import _TracedConnector

_IDENTITY = AgentIdentity(
    organisation_id="11111111-1111-4111-8111-111111111111",
    pipeline_id="22222222-2222-4222-8222-222222222222",
    node_id="node-1",
    agent_version="33333333-3333-4333-8333-333333333333",
)


def _credential() -> IssuedConnectorCredential:
    return IssuedConnectorCredential(
        issuer="github_app",
        credential_class="short_lived",
        secret="ghs_installationsecretvalue",
    )


class _BareConnector(ConnectorBase):
    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.FILESYSTEM

    async def health_check(self) -> HealthResult:
        return HealthResult(ok=True, detail="ok")

    async def query(self, q):
        return ConnectorResult(records=[], total=0)

    async def write(self, payload):
        return {}


class _MintingConnector(_BareConnector):
    credential_class = "short_lived"

    def __init__(self) -> None:
        self.replacement = _BareConnector()
        self.credential = _credential()
        self.issued: list[ConnectorCredentialRequest] = []
        self.revoked: list[IssuedConnectorCredential] = []

    def with_agent_identity(self, identity: AgentIdentity) -> ConnectorBase:
        return self.replacement

    def with_issued_credential(self, credential: IssuedConnectorCredential) -> ConnectorBase:
        return self.replacement

    async def issue_connector_credential(self, request: ConnectorCredentialRequest) -> IssuedConnectorCredential | None:
        self.issued.append(request)
        return self.credential

    async def revoke_connector_credential(self, credential: IssuedConnectorCredential) -> bool:
        self.revoked.append(credential)
        return True


async def test_connector_base_credential_hooks_are_inert_defaults() -> None:
    bare = _BareConnector()

    assert bare.credential_class == "static"
    assert bare.with_agent_identity(_IDENTITY) is bare
    assert bare.with_issued_credential(_credential()) is bare
    assert await bare.issue_connector_credential(ConnectorCredentialRequest(identity=_IDENTITY)) is None
    assert await bare.revoke_connector_credential(_credential()) is False


def test_traced_connector_copies_credential_class_and_rewraps_identity_change() -> None:
    inner = _MintingConnector()
    tracer = MagicMock()
    acl = MagicMock()
    traced = _TracedConnector(inner, tracer=tracer, org_id="org-1", acl=acl)

    wrapped = traced.with_agent_identity(_IDENTITY)

    assert traced.credential_class == "short_lived"
    assert wrapped is not traced
    assert isinstance(wrapped, _TracedConnector)
    assert wrapped._inner is inner.replacement
    assert wrapped._tracer is tracer
    assert wrapped._acl is acl
    assert wrapped._base_attrs["connector.org_id"] == "org-1"


def test_traced_connector_rewraps_issued_credential() -> None:
    inner = _MintingConnector()
    traced = _TracedConnector(inner, tracer=MagicMock(), org_id="org-1")

    wrapped = traced.with_issued_credential(_credential())

    assert wrapped is not traced
    assert isinstance(wrapped, _TracedConnector)
    assert wrapped._inner is inner.replacement
    assert wrapped._base_attrs["connector.org_id"] == "org-1"


def test_traced_connector_keeps_itself_when_inner_ignores_credentials() -> None:
    traced = _TracedConnector(_BareConnector(), tracer=MagicMock())

    assert traced.credential_class == "static"
    assert traced.with_agent_identity(_IDENTITY) is traced
    assert traced.with_issued_credential(_credential()) is traced


async def test_traced_connector_forwards_issue_and_revoke() -> None:
    inner = _MintingConnector()
    traced = _TracedConnector(inner, tracer=MagicMock())
    request = ConnectorCredentialRequest(identity=_IDENTITY)
    credential = _credential()

    assert await traced.issue_connector_credential(request) is inner.credential
    assert await traced.revoke_connector_credential(credential) is True
    assert inner.issued == [request]
    assert inner.revoked == [credential]
