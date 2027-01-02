from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from farna.connectors.credential_issuance import (
    AGENT_IDENTITY_HEADER,
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    AgentIdentity,
    ConnectorCredentialRequest,
    ConnectorCredentialScopeError,
    IssuedConnectorCredential,
)
from farna.connectors.github import GitHubAPIError, GitHubAuthError, GitHubConnector
from farna.connectors.github.app_auth import (
    GitHubAppCredentials,
    derive_github_installation_scope,
    github_app_credentials_from_config,
    parse_installation_token_response,
)

IDENTITY = AgentIdentity(
    organisation_id="11111111-1111-4111-8111-111111111111",
    pipeline_id="22222222-2222-4222-8222-222222222222",
    node_id="node-1",
    agent_version="33333333-3333-4333-8333-333333333333",
)
INSTALLATION_TOKEN = "ghs_installationsecretvalue"


def _private_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _public_key(pem: str) -> Any:
    return serialization.load_pem_private_key(pem.encode("utf-8"), password=None).public_key()


@pytest.fixture(scope="module")
def private_key() -> str:
    return _private_key_pem()


def _app(private_key: str) -> GitHubAppCredentials:
    return GitHubAppCredentials(app_id="42", installation_id="77", private_key=private_key)


def _request(**overrides: Any) -> ConnectorCredentialRequest:
    values: dict[str, Any] = {
        "identity": IDENTITY,
        "capability_scope": {"allowed_connectors": ["github"]},
        "operation": "query",
        "resources": ("pulls",),
        "filters": {"repo": "octo/hello"},
        "data": {},
    }
    values.update(overrides)
    return ConnectorCredentialRequest(**values)


def test_github_app_credentials_reject_blank_fields() -> None:
    with pytest.raises(ValueError, match="app_id"):
        GitHubAppCredentials(app_id="", installation_id="77", private_key="pem")
    with pytest.raises(ValueError, match="installation_id"):
        GitHubAppCredentials(app_id="42", installation_id="", private_key="pem")
    with pytest.raises(ValueError, match="private_key"):
        GitHubAppCredentials(app_id="42", installation_id="77", private_key="  ")


def test_app_jwt_signs_rs256_payload_and_hides_private_key() -> None:
    pem = _private_key_pem()
    credentials = GitHubAppCredentials(app_id="42", installation_id="77", private_key=pem)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    token = credentials.app_jwt(now=now)
    decoded = jwt.decode(token, _public_key(pem), algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})

    assert decoded["iss"] == "42"
    assert decoded["iat"] == int(now.timestamp()) - 60
    assert decoded["exp"] == int(now.timestamp()) + 540
    assert pem not in repr(credentials)


def test_derive_installation_scope_query_repository_and_read_permissions() -> None:
    scope = derive_github_installation_scope(
        capability_scope={"allowed_connectors": ["github"]},
        operation="query",
        resources=("pulls",),
        filters={"repo": "octo/hello"},
        data={},
    )

    assert scope.repositories == ("hello",)
    assert scope.permissions == {"pull_requests": "read"}
    assert scope.request_body() == {"repositories": ["hello"], "permissions": {"pull_requests": "read"}}
    assert scope.to_dict() == {"repositories": ["hello"], "permissions": {"pull_requests": "read"}}


def test_github_query_permission_map_covers_every_documented_query_resource() -> None:
    from farna.connectors.github.app_auth import _GITHUB_QUERY_PERMISSIONS

    docstring = GitHubConnector.__doc__ or ""
    query_section = docstring.split("Supported query resources:", 1)[1].split("Every query result", 1)[0]
    documented = set(re.findall(r'^ {6}"([a-z_]+)"\s', query_section, flags=re.MULTILINE))
    assert documented
    unsupported_installation_resource = {"repos"}
    assert not (unsupported_installation_resource & set(_GITHUB_QUERY_PERMISSIONS))
    missing = documented - unsupported_installation_resource - set(_GITHUB_QUERY_PERMISSIONS)
    assert not missing


@pytest.mark.parametrize("resource", ["commit_files", "compare_files"])
def test_derive_installation_scope_changed_file_queries_require_contents_read(resource: str) -> None:
    scope = derive_github_installation_scope(
        capability_scope={"allowed_connectors": ["github"]},
        operation="query",
        resources=(resource,),
        filters={"repo": "octo/hello"},
        data={},
    )

    assert scope.permissions == {"contents": "read"}


def test_derive_installation_scope_maps_review_read_resources() -> None:
    scope = derive_github_installation_scope(
        capability_scope={},
        operation="query",
        resources=("pull_reviews", "checks"),
        filters={"repo": "octo/hello"},
        data={},
    )

    assert scope.repositories == ("hello",)
    assert scope.permissions == {"checks": "read", "pull_requests": "read"}
    assert scope.request_body() == {"repositories": ["hello"], "permissions": {"checks": "read", "pull_requests": "read"}}


def test_derive_installation_scope_unions_write_permissions_for_multiple_resources() -> None:
    scope = derive_github_installation_scope(
        capability_scope={},
        operation="write",
        resources=("issue_label", "issue_comment", "pr_merge"),
        filters={},
        data={"repo": "hello"},
    )

    assert scope.repositories == ("hello",)
    assert scope.permissions == {"contents": "write", "issues": "write", "pull_requests": "write"}


def test_derive_installation_scope_honours_capability_scope_hints() -> None:
    scope = derive_github_installation_scope(
        capability_scope={
            "allowed_repositories": ["octo/hello", "octo/world"],
            "allowed_github_permissions": {"contents": "read"},
        },
        operation="write",
        resources=("file",),
        filters={"repo": "octo/hello"},
        data={},
    )

    assert scope.repositories == ("hello", "world")
    assert scope.permissions == {"contents": "read"}


def test_derive_installation_scope_rejects_repo_outside_capability_scope() -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        derive_github_installation_scope(
            capability_scope={"allowed_repositories": ["octo/world"]},
            operation="query",
            resources=("pull",),
            filters={"repo": "octo/hello"},
            data={},
        )

    assert excinfo.value.code == "github_scope_outside_allowed"


@pytest.mark.parametrize(
    ("capability_scope", "operation", "resources", "filters", "data", "code"),
    [
        pytest.param({"allowed_connectors": ["github"]}, "query", ("pulls",), {}, {}, "github_scope_unresolvable", id="no-repo"),
        pytest.param({}, "query", ("unknown_resource",), {"repo": "hello"}, {}, "github_scope_unresolvable", id="unknown-resource"),
        pytest.param({}, "dispatch", ("pulls",), {"repo": "hello"}, {}, "github_scope_unresolvable", id="dispatch-operation"),
        pytest.param({}, "query", (), {"repo": "hello"}, {}, "github_scope_unresolvable", id="no-resources"),
        pytest.param(["not", "a", "mapping"], "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_invalid", id="malformed-scope"),
        pytest.param({"allowed_repositories": "hello"}, "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_invalid", id="repo-hint-not-list"),
        pytest.param({"allowed_repositories": ["../bad"]}, "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_unresolvable", id="malformed-repo"),
        pytest.param({"allowed_github_permissions": {}}, "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_invalid", id="empty-permission-hint"),
        pytest.param({"allowed_github_permissions": {"contents": "admin"}}, "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_invalid", id="invalid-permission-level"),
        pytest.param({"allowed_github_permissions": {"Bad-Name": "read"}}, "query", ("pulls",), {"repo": "hello"}, {}, "github_scope_invalid", id="invalid-permission-name"),
        pytest.param({}, "query", ("pull",), {"repo": "a/b/c"}, {}, "github_scope_unresolvable", id="repo-too-many-segments"),
    ],
)
def test_derive_installation_scope_fails_closed(
    capability_scope: Any,
    operation: str,
    resources: tuple[str, ...],
    filters: dict[str, Any],
    data: dict[str, Any],
    code: str,
) -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        derive_github_installation_scope(
            capability_scope=capability_scope,
            operation=operation,
            resources=resources,
            filters=filters,
            data=data,
        )

    assert excinfo.value.code == code


def test_parse_installation_token_response_accepts_github_shape() -> None:
    token, expires_at = parse_installation_token_response(
        {"token": INSTALLATION_TOKEN, "expires_at": "2026-06-01T13:00:00Z"},
    )

    assert token == INSTALLATION_TOKEN
    assert expires_at == datetime(2026, 6, 1, 13, 0, tzinfo=UTC)


def test_parse_installation_token_response_attaches_utc_to_naive_timestamp() -> None:
    _token, expires_at = parse_installation_token_response(
        {"token": INSTALLATION_TOKEN, "expires_at": "2026-06-01T13:00:00"},
    )

    assert expires_at.tzinfo is UTC


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(None, id="not-an-object"),
        pytest.param({"expires_at": "2026-06-01T13:00:00Z"}, id="missing-token"),
        pytest.param({"token": ""}, id="empty-token"),
        pytest.param({"token": INSTALLATION_TOKEN}, id="missing-expiry"),
        pytest.param({"token": INSTALLATION_TOKEN, "expires_at": "not-a-date"}, id="bad-expiry"),
    ],
)
def test_parse_installation_token_response_rejects_malformed_body(body: Any) -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        parse_installation_token_response(body)

    assert excinfo.value.code == "github_token_malformed"


def test_connector_credential_class_reflects_auth_mode(private_key: str) -> None:
    app_connector = GitHubConnector(app=_app(private_key))
    pat_connector = GitHubConnector(token="ghp_fallback")

    assert app_connector.credential_class == CREDENTIAL_CLASS_SHORT_LIVED
    assert pat_connector.credential_class == CREDENTIAL_CLASS_STATIC


def test_constructor_requires_token_or_app() -> None:
    with pytest.raises(ValueError, match="requires a token or GitHub App credentials"):
        GitHubConnector()


def test_headers_stamp_agent_identity(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key), agent_identity=IDENTITY)

    assert connector._headers()[AGENT_IDENTITY_HEADER] == IDENTITY.canonical


@pytest.mark.asyncio
async def test_issue_connector_credential_mints_scoped_token(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "token": INSTALLATION_TOKEN,
                "expires_at": "2026-06-01T13:00:00Z",
                "permissions": {"pull_requests": "read"},
                "repository_selection": "selected",
            },
        )

    connector = GitHubConnector(
        app=_app(private_key),
        agent_identity=IDENTITY,
        transport=httpx.MockTransport(handler),
    )

    credential = await connector.issue_connector_credential(_request())

    assert credential is not None
    assert credential.issuer == "github_app"
    assert credential.credential_class == CREDENTIAL_CLASS_SHORT_LIVED
    assert credential.secret == INSTALLATION_TOKEN
    assert credential.revocation_supported is True
    assert credential.scopes == {"repositories": ["hello"], "permissions": {"pull_requests": "read"}}
    assert captured["method"] == "POST"
    assert captured["path"] == "/app/installations/77/access_tokens"
    assert captured["body"] == {"repositories": ["hello"], "permissions": {"pull_requests": "read"}}
    assert captured["headers"][AGENT_IDENTITY_HEADER.lower()] == IDENTITY.canonical
    auth_header = captured["headers"]["authorization"]
    assert auth_header.startswith("Bearer ")
    decoded = jwt.decode(auth_header.split(" ", 1)[1], _public_key(private_key), algorithms=["RS256"])
    assert decoded["iss"] == "42"
    assert INSTALLATION_TOKEN not in repr(credential)


@pytest.mark.asyncio
async def test_issue_connector_credential_returns_none_for_pat_mode() -> None:
    connector = GitHubConnector(token="ghp_fallback")

    credential = await connector.issue_connector_credential(_request())

    assert credential is None


@pytest.mark.parametrize(
    ("status_code", "error_class"),
    [
        pytest.param(401, GitHubAuthError, id="unauthorized"),
        pytest.param(403, GitHubAuthError, id="forbidden"),
        pytest.param(422, GitHubAPIError, id="unprocessable"),
    ],
)
@pytest.mark.asyncio
async def test_issue_connector_credential_raises_typed_error_on_failure(
    private_key: str,
    status_code: int,
    error_class: type[Exception],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="upstream refused the installation token request")

    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))

    with pytest.raises(error_class) as excinfo:
        await connector.issue_connector_credential(_request())

    assert excinfo.value.status_code == status_code


@pytest.mark.asyncio
async def test_issue_connector_credential_raises_network_error(private_key: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))

    with pytest.raises(ValueError, match="installation token request failed"):
        await connector.issue_connector_credential(_request())


@pytest.mark.asyncio
async def test_issue_connector_credential_raises_on_malformed_response(private_key: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"unexpected": True})

    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))

    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        await connector.issue_connector_credential(_request())

    assert excinfo.value.code == "github_token_malformed"


@pytest.mark.asyncio
async def test_issue_connector_credential_propagates_scope_error(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(lambda request: httpx.Response(500)))

    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        await connector.issue_connector_credential(_request(filters={}))

    assert excinfo.value.code == "github_scope_unresolvable"


@pytest.mark.asyncio
async def test_revoke_connector_credential_deletes_installation_token(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(204)

    connector = GitHubConnector(
        app=_app(private_key),
        agent_identity=IDENTITY,
        transport=httpx.MockTransport(handler),
    )
    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret=INSTALLATION_TOKEN,
        scopes={"repositories": ["hello"], "permissions": {"pull_requests": "read"}},
    )

    assert await connector.revoke_connector_credential(credential) is True
    assert captured["method"] == "DELETE"
    assert captured["path"] == "/installation/token"
    assert captured["authorization"] == f"Bearer {INSTALLATION_TOKEN}"


def _revoke_server_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500)


def _revoke_network_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(_revoke_server_error, id="server-error"),
        pytest.param(_revoke_network_error, id="network-error"),
    ],
)
@pytest.mark.asyncio
async def test_revoke_connector_credential_is_best_effort(private_key: str, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))
    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret=INSTALLATION_TOKEN,
    )

    assert await connector.revoke_connector_credential(credential) is False


@pytest.mark.asyncio
async def test_revoke_connector_credential_skips_unsupported(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key))
    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret=INSTALLATION_TOKEN,
        revocation_supported=False,
    )

    assert await connector.revoke_connector_credential(credential) is False


def test_with_agent_identity_returns_copy_with_identity(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(lambda request: httpx.Response(200)))

    stamped = connector.with_agent_identity(IDENTITY)

    assert stamped is not connector
    assert stamped._headers()[AGENT_IDENTITY_HEADER] == IDENTITY.canonical
    assert stamped.credential_class == CREDENTIAL_CLASS_SHORT_LIVED
    assert stamped.with_agent_identity(IDENTITY) is stamped


def test_with_issued_credential_builds_per_node_connector(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key), agent_identity=IDENTITY)
    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret=INSTALLATION_TOKEN,
    )

    issued = connector.with_issued_credential(credential)

    assert issued._headers()["Authorization"] == f"Bearer {INSTALLATION_TOKEN}"
    assert issued._headers()[AGENT_IDENTITY_HEADER] == IDENTITY.canonical
    assert issued.credential_class == CREDENTIAL_CLASS_SHORT_LIVED


def test_commit_message_appends_agent_identity_trailer(private_key: str) -> None:
    connector = GitHubConnector(app=_app(private_key), agent_identity=IDENTITY)

    message = connector._commit_message("feat: do the thing")

    assert message == f"feat: do the thing\n\nFarna-Agent-Identity: {IDENTITY.canonical}"
    assert connector._commit_message(message) == message


def test_commit_message_without_identity_is_unchanged() -> None:
    connector = GitHubConnector(token="ghp_fallback")

    assert connector._commit_message("feat: do the thing") == "feat: do the thing"


@pytest.mark.asyncio
async def test_commit_write_includes_identity_trailer_and_header(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/octo/hello/commits/main":
            return httpx.Response(200, json={"sha": "a" * 40})
        if request.method == "POST" and request.url.path == "/repos/octo/hello/git/blobs":
            return httpx.Response(201, json={"sha": "b" * 40})
        if request.method == "POST" and request.url.path == "/repos/octo/hello/git/trees":
            return httpx.Response(201, json={"sha": "c" * 40})
        if request.method == "POST" and request.url.path == "/repos/octo/hello/git/commits":
            captured["body"] = json.loads(request.content)
            captured["identity_header"] = request.headers.get(AGENT_IDENTITY_HEADER.lower())
            return httpx.Response(201, json={"sha": "d" * 40})
        if request.method == "PATCH" and request.url.path == "/repos/octo/hello/git/refs/refs/heads/main":
            return httpx.Response(200, json={"ref": "refs/heads/main", "object": {"sha": "d" * 40}})
        return httpx.Response(404, json={"message": "not found"})

    connector = GitHubConnector(
        app=_app(private_key),
        agent_identity=IDENTITY,
        transport=httpx.MockTransport(handler),
    )

    await connector._write_commit(
        _payload(
            "files",
            {"repo": "octo/hello", "ref": "main", "message": "feat: commit", "actions": [{"action": "create", "path": "a.txt", "content": "x"}]},
        ),
    )

    assert captured["body"]["message"] == f"feat: commit\n\nFarna-Agent-Identity: {IDENTITY.canonical}"
    assert captured["identity_header"] == IDENTITY.canonical


def _payload(resource: str, data: dict[str, Any]) -> Any:
    from farna.connectors.base import ConnectorPayload

    return ConnectorPayload(resource=resource, data=data)


@pytest.mark.asyncio
async def test_app_mode_health_check_uses_app_jwt(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"slug": "farna-control"})

    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))

    result = await connector.health_check()

    assert result.ok is True
    assert result.detail == "farna-control"
    assert captured["path"] == "/app"
    token = captured["authorization"].split(" ", 1)[1]
    decoded = jwt.decode(token, _public_key(private_key), algorithms=["RS256"])
    assert decoded["iss"] == "42"
    assert connector._token is None


@pytest.mark.asyncio
async def test_app_mode_health_check_reports_failed_authentication(private_key: str) -> None:
    connector = GitHubConnector(
        app=_app(private_key),
        transport=httpx.MockTransport(lambda request: httpx.Response(401, text="bad credentials")),
    )

    result = await connector.health_check()

    assert result.ok is False
    assert "HTTP 401" in result.detail


@pytest.mark.asyncio
async def test_app_mode_health_check_reports_network_failure(private_key: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    connector = GitHubConnector(app=_app(private_key), transport=httpx.MockTransport(handler))

    result = await connector.health_check()

    assert result.ok is False
    assert result.detail == "down"


def test_derive_scope_accepts_absent_capability_scope() -> None:
    scope = derive_github_installation_scope(
        capability_scope=None,
        operation="query",
        resources=("pulls",),
        filters={"repo": "octo/hello"},
    )

    assert scope.repositories == ("hello",)
    assert scope.permissions == {"pull_requests": "read"}


def test_derive_scope_rejects_non_mapping_capability_scope() -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        derive_github_installation_scope(
            capability_scope=cast("Any", "not-a-mapping"),
            operation="query",
            resources=("pulls",),
            filters={"repo": "octo/hello"},
        )

    assert excinfo.value.code == "github_scope_invalid"


def test_derive_scope_deduplicates_allowed_repositories() -> None:
    scope = derive_github_installation_scope(
        capability_scope={"allowed_repositories": ["octo/hello", "hello"]},
        operation="query",
        resources=("pulls",),
        filters={"repo": "octo/hello"},
    )

    assert scope.repositories == ("hello",)


@pytest.mark.parametrize("repo_value", ["   ", 123])
def test_derive_scope_rejects_blank_or_non_string_repo(repo_value: Any) -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        derive_github_installation_scope(
            capability_scope={},
            operation="query",
            resources=("pulls",),
            filters={"repo": repo_value},
        )

    assert excinfo.value.code == "github_scope_unresolvable"


@pytest.mark.asyncio
async def test_app_health_check_without_app_credentials_fails_actionably() -> None:
    result = await GitHubConnector(token="ghp_fallback")._app_health_check()

    assert result.ok is False
    assert "GitHub App credentials are not configured" in result.detail
    assert "ghp_fallback" not in result.detail


@pytest.mark.asyncio
async def test_app_health_check_reports_non_200_status(private_key: str) -> None:
    connector = GitHubConnector(
        app=_app(private_key),
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text="boom")),
    )

    result = await connector.health_check()

    assert result.ok is False
    assert "HTTP 500" in result.detail


@pytest.mark.asyncio
async def test_app_health_check_reports_unparseable_body(private_key: str) -> None:
    connector = GitHubConnector(
        app=_app(private_key),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="not json")),
    )

    result = await connector.health_check()

    assert result.ok is False


def test_headers_without_agent_identity_omit_identity_header() -> None:
    connector = GitHubConnector(token="ghp_fallback")

    headers = connector._headers()

    assert headers["Authorization"] == "Bearer ghp_fallback"
    assert AGENT_IDENTITY_HEADER not in headers


@pytest.mark.asyncio
async def test_verify_scopes_fine_grained_pat_uses_accepted_permissions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"login": "octocat"},
            headers={"X-Accepted-GitHub-Permissions": "contents:read, contents:write, pull_requests:write"},
        )

    connector = GitHubConnector(token="github_pat_example", transport=httpx.MockTransport(handler))

    assert not await connector.verify_scopes()


@pytest.mark.asyncio
async def test_verify_scopes_classic_pat_uses_oauth_scopes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "octocat"}, headers={"X-OAuth-Scopes": "repo, read:org"})

    connector = GitHubConnector(token="ghp_fallback", transport=httpx.MockTransport(handler))

    assert not await connector.verify_scopes()


@pytest.mark.asyncio
async def test_health_check_classic_pat_reports_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "octocat"}, headers={"X-OAuth-Scopes": "repo, read:org"})

    connector = GitHubConnector(token="ghp_fallback", transport=httpx.MockTransport(handler))

    result = await connector.health_check()

    assert result.ok is True
    assert result.detail == "octocat"


@pytest.mark.asyncio
async def test_health_check_fine_grained_pat_with_all_permissions_is_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"login": "octocat"},
            headers={"X-Accepted-GitHub-Permissions": "contents:read, contents:write, pull_requests:write"},
        )

    connector = GitHubConnector(token="github_pat_example", transport=httpx.MockTransport(handler))

    result = await connector.health_check()

    assert result.ok is True
    assert result.detail == "octocat"


@pytest.mark.asyncio
async def test_health_check_fine_grained_pat_reports_missing_permissions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "octocat"}, headers={"X-Accepted-GitHub-Permissions": "contents:read"})

    connector = GitHubConnector(token="github_pat_example", transport=httpx.MockTransport(handler))

    result = await connector.health_check()

    assert result.ok is False
    assert "missing_scope:contents:write" in result.detail


def test_derive_scope_rejects_repos_resource_for_installation_tokens() -> None:
    with pytest.raises(ConnectorCredentialScopeError) as excinfo:
        derive_github_installation_scope(
            capability_scope={},
            operation="query",
            resources=("repos",),
            filters={"repo": "octo/hello"},
        )

    assert excinfo.value.code == "github_scope_unresolvable"


def test_github_app_credentials_from_config_requires_all_fields() -> None:
    pem = _private_key_pem()
    assert github_app_credentials_from_config({}, None) is None
    with pytest.raises(ValueError, match="app_private_key"):
        github_app_credentials_from_config({"github_app_id": "42", "github_installation_id": "77"}, None)
    with pytest.raises(ValueError, match="github_app_id"):
        github_app_credentials_from_config({}, {"app_private_key": pem})
    credentials = github_app_credentials_from_config(
        {"github_app_id": "42", "github_installation_id": "77"},
        {"app_private_key": pem},
    )
    assert credentials is not None
    assert credentials.app_id == "42"
    assert credentials.installation_id == "77"


@pytest.mark.asyncio
async def test_health_check_with_malformed_private_key_reports_redacted_failure() -> None:
    secret = "not-a-valid-private-key-secret"
    connector = GitHubConnector(
        app=GitHubAppCredentials(app_id="42", installation_id="77", private_key=secret),
    )

    result = await connector.health_check()

    assert result.ok is False
    assert secret not in result.detail


@pytest.mark.asyncio
async def test_pr_merge_commit_message_includes_agent_identity_trailer(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"sha": "a" * 40, "merged": True})

    connector = GitHubConnector(
        app=_app(private_key),
        agent_identity=IDENTITY,
        transport=httpx.MockTransport(handler),
    )
    from farna.connectors.base import ConnectorPayload

    await connector.write(
        ConnectorPayload(
            resource="pr_merge",
            data={"repo": "octo/hello", "pull_number": "1", "commit_message": "merge it"},
        ),
    )

    assert captured["body"]["commit_message"] == f"merge it\n\nFarna-Agent-Identity: {IDENTITY.canonical}"


@pytest.mark.asyncio
async def test_pr_merge_without_commit_message_does_not_add_one(private_key: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"sha": "a" * 40, "merged": True})

    connector = GitHubConnector(
        app=_app(private_key),
        agent_identity=IDENTITY,
        transport=httpx.MockTransport(handler),
    )
    from farna.connectors.base import ConnectorPayload

    await connector.write(
        ConnectorPayload(
            resource="pr_merge",
            data={"repo": "octo/hello", "pull_number": "1", "merge_method": "squash"},
        ),
    )

    assert "commit_message" not in captured["body"]
    assert captured["body"]["merge_method"] == "squash"


def test_github_app_credentials_reject_non_numeric_installation_id() -> None:
    with pytest.raises(ValueError, match="numeric installation_id"):
        GitHubAppCredentials(app_id="42", installation_id="../77", private_key="pem")


def test_installation_scope_to_dict_matches_request_body() -> None:
    from farna.connectors.github.app_auth import GitHubInstallationScope

    scope = GitHubInstallationScope(
        repositories=("octo/hello",),
        permissions={"pull_requests": "read"},
    )

    body = scope.request_body()
    assert scope.to_dict() == body
    body["repositories"].append("mutated")
    assert scope.to_dict()["repositories"] == ["octo/hello"]
