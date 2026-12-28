"""ConnectorHub code-source contract methods (descriptor, listings, ACL)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from farna.connectors.base import ConnectorACL, ConnectorBase, ConnectorPayload, ConnectorPermissionError, ConnectorQuery, ConnectorResult, ConnectorType, HealthResult
from farna.connectors.code_source import CodeSourceOperationParams, UnsupportedCodeSourceCapabilityError
from farna.core.connector_hub import ConnectorHub
from farna.core.secrets_backend import create_secrets_backend
from tests.unit.connector_hub.secrets_helpers import SHARED_FERNET_KEY as _KEY
from tests.unit.connector_hub.secrets_helpers import encrypt_credentials


@dataclass
class _FakeCI:
    id: uuid.UUID
    connector_type_id: str
    config_json: dict[str, Any] = field(default_factory=dict)
    credentials_ciphertext: bytes = field(default_factory=lambda: encrypt_credentials({}))
    visibility: str = "org"
    allowed_operations: list[str] | None = None
    name: str = "code-source-test"


async def _hub_for(ci: _FakeCI, credentials: dict[str, Any]) -> ConnectorHub:
    backend = create_secrets_backend(fernet_key=_KEY, backend_name="fernet")
    with patch.object(backend, "get_secret", return_value=json.dumps(credentials)):
        hub = ConnectorHub(secrets_backend=backend)
        await hub.initialise([ci])
    return hub


async def test_code_source_descriptor_and_local_refusals(tmp_path) -> None:
    ci = _FakeCI(id=uuid.uuid4(), connector_type_id="filesystem", config_json={"base_path": str(tmp_path)})
    hub = await _hub_for(ci, {})

    descriptor = hub.code_source_descriptor(ci.id)
    assert descriptor["provider"] == "local"
    assert descriptor["capabilities"] == ["list_files", "read_file"]
    assert descriptor["terminology"]["repository"] == "repository"

    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await hub.code_source_repositories(ci.id)
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await hub.code_source_branches(ci.id, repository="repo")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await hub.code_source_pull_requests(ci.id, repository="repo")


@respx.mock
async def test_code_source_hub_listings_use_connector_query_and_acl() -> None:
    ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
        allowed_operations=["read"],
    )
    hub = await _hub_for(ci, {"token": "ghp_test"})

    respx.get("https://api.github.com/user/repos", params={"per_page": 3}).mock(
        return_value=httpx.Response(200, json=[{"id": 1, "full_name": "owner/repo", "html_url": "https://github.com/owner/repo", "default_branch": "main"}]),
    )
    repos = await hub.code_source_repositories(ci.id, limit=3)
    assert repos.provider.value == "github"
    assert repos.items[0]["name"] == "owner/repo"

    respx.get("https://api.github.com/repos/owner/repo/branches", params={"per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"sha": "abc"}, "protected": True}]),
    )
    branches = await hub.code_source_branches(ci.id, repository="repo", owner="owner", limit=2)
    assert branches.items[0]["commit_sha"] == "abc"

    respx.get("https://api.github.com/repos/owner/repo/pulls", params={"state": "open", "per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"number": 7, "title": "PR", "state": "open", "head": {"ref": "feature"}, "base": {"ref": "main"}}]),
    )
    pulls = await hub.code_source_pull_requests(ci.id, repository="repo", owner="owner", limit=2)
    assert pulls.items[0]["number"] == 7
    assert pulls.items[0]["source_branch"] == "feature"


async def test_traced_code_source_write_bypasses_llm_output_filter() -> None:
    from unittest.mock import MagicMock

    from farna.core.connector_hub import _TracedConnector

    class _ContentConnector(ConnectorBase):
        @property
        def connector_type(self) -> ConnectorType:
            return ConnectorType.GITHUB

        async def health_check(self) -> HealthResult:
            return HealthResult(ok=True)

        async def query(self, q: ConnectorQuery) -> ConnectorResult:
            return ConnectorResult()

        async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
            return await self.write_code_source(payload)

        async def write_code_source(self, payload: ConnectorPayload) -> dict[str, Any]:
            return {"content": payload.data["content"], "direct": True}

    tracer = MagicMock()
    span_cm = MagicMock()
    span_cm.__enter__ = MagicMock(return_value=MagicMock())
    span_cm.__exit__ = MagicMock(return_value=False)
    tracer.start_as_current_span.return_value = span_cm
    traced = _TracedConnector(_ContentConnector(), tracer=tracer, acl=ConnectorACL(visibility="org", allowed_operations=[]))

    with patch("farna.core.pipeline_engine.output_filter.filter_payload_for_injection", side_effect=AssertionError("filter must not run")):
        result = await traced.write_code_source(
            ConnectorPayload(resource="commit", data={"content": "import os\nos.environ['X']"}),
        )
    assert result["direct"] is True
    assert result["content"].startswith("import os")


async def test_code_source_hub_branch_creation_enforces_write_acl() -> None:
    ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
        allowed_operations=["read"],
    )
    hub = await _hub_for(ci, {"token": "ghp_test"})
    with pytest.raises(ConnectorPermissionError):
        await hub.code_source_operation(ci.id, "create_branch", CodeSourceOperationParams(owner="owner", repository="repo", branch="feature"))


@respx.mock
async def test_code_source_hub_listing_enforces_read_acl() -> None:
    ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
        allowed_operations=["write"],
    )
    hub = await _hub_for(ci, {"token": "ghp_test"})
    with pytest.raises(ConnectorPermissionError):
        await hub.code_source_repositories(ci.id)


async def test_code_source_descriptor_fails_closed_for_non_code_source_connector() -> None:
    ci = _FakeCI(id=uuid.uuid4(), connector_type_id="slack", config_json={})
    hub = await _hub_for(ci, {"bot_token": "xoxb-test"})
    from farna.connectors.code_source import CodeSourceError

    with pytest.raises(CodeSourceError):
        hub.code_source_descriptor(ci.id)


async def test_code_source_operation_dispatches_every_operation() -> None:
    from farna.connectors.code_source import CodeSourceList, CodeSourceProvider

    ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
    )
    hub = await _hub_for(ci, {"token": "ghp_test"})

    class _FakeAdapter:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.calls: list[str] = []

        async def get_repository(self, **kwargs: object) -> dict[str, Any]:
            return {"name": "repo"}

        async def resolve_ref(self, ref: str, **kwargs: object) -> dict[str, Any]:
            return {"name": ref}

        async def read_file(self, path: str, **kwargs: object) -> dict[str, Any]:
            return {"path": path}

        async def list_files(self, **kwargs: object) -> CodeSourceList:
            return CodeSourceList(provider=CodeSourceProvider.GITHUB, items=[{"path": "a.py"}], limit=50)

        async def get_pull_request(self, number: str, **kwargs: object) -> dict[str, Any]:
            return {"number": number}

        async def create_branch(self, branch: str, **kwargs: object) -> dict[str, Any]:
            return {"branch": branch}

        async def push_branch(self, branch: str, path: str, content: str, **kwargs: object) -> dict[str, Any]:
            return {"branch": branch, "path": path, "content": content}

        async def create_pull_request(self, title: str, source_branch: str, target_branch: str, **kwargs: object) -> dict[str, Any]:
            return {"title": title, "source": source_branch, "target": target_branch}

        async def post_pull_request_review(self, number: str, decision: str, **kwargs: object) -> dict[str, Any]:
            return {"number": number, "decision": decision}

        async def tracker_read(self, **kwargs: object) -> CodeSourceList:
            return CodeSourceList(provider=CodeSourceProvider.GITHUB, items=[{"id": 1}], limit=50)

    fixtures: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("get_repository", {}, {"name": "repo"}),
        ("resolve_ref", {"ref": "main"}, {"name": "main"}),
        ("read_file", {"path": "README.md"}, {"path": "README.md"}),
        ("list_files", {}, {"provider": "github", "items": [{"path": "a.py"}], "next_cursor": None, "limit": 50}),
        ("get_pull_request", {"number": "4"}, {"number": "4"}),
        ("create_branch", {"branch": "feature"}, {"branch": "feature"}),
        ("push_branch", {"branch": "feature", "path": "a.py", "content": "x"}, {"branch": "feature", "path": "a.py", "content": "x"}),
        ("create_pull_request", {"title": "T", "source_branch": "feature"}, {"title": "T", "source": "feature", "target": "main"}),
        ("post_pull_request_review", {"number": "4", "decision": "approve"}, {"number": "4", "decision": "approve"}),
        ("tracker_read", {}, {"provider": "github", "items": [{"id": 1}], "next_cursor": None, "limit": 50}),
    ]
    with patch("farna.core.connector_hub.CodeSourceAdapter", _FakeAdapter):
        for operation, kwargs, expected in fixtures:
            result = await hub.code_source_operation(ci.id, operation, CodeSourceOperationParams(owner="owner", repository="repo", **kwargs))
            assert result == expected


async def test_code_source_operation_list_files_forwards_cursor() -> None:
    from farna.connectors.code_source import CodeSourceList, CodeSourceProvider

    ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
    )
    hub = await _hub_for(ci, {"token": "ghp_test"})
    seen: list[str] = []

    class _RecordingAdapter:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def list_files(self, **kwargs: object) -> CodeSourceList:
            seen.append(str(kwargs.get("cursor")))
            return CodeSourceList(provider=CodeSourceProvider.GITHUB, items=[{"path": "page-two.py"}], next_cursor="3", limit=50)

    with patch("farna.core.connector_hub.CodeSourceAdapter", _RecordingAdapter):
        result = await hub.code_source_operation(ci.id, "list_files", CodeSourceOperationParams(owner="owner", repository="repo", limit=50, cursor="2"))
    assert seen == ["2"]
    assert result["next_cursor"] == "3"


async def test_code_source_operation_rejects_unknown_operation_and_unsupported_capability(tmp_path) -> None:
    github_ci = _FakeCI(
        id=uuid.uuid4(),
        connector_type_id="github",
        credentials_ciphertext=encrypt_credentials({"token": "ghp_test"}),
    )
    github_hub = await _hub_for(github_ci, {"token": "ghp_test"})
    with pytest.raises(ValueError, match="unsupported code-source operation"):
        await github_hub.code_source_operation(github_ci.id, "not_a_real_operation", CodeSourceOperationParams(owner="owner", repository="repo"))

    local_ci = _FakeCI(id=uuid.uuid4(), connector_type_id="filesystem", config_json={"base_path": str(tmp_path)})
    local_hub = await _hub_for(local_ci, {})
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await local_hub.code_source_operation(local_ci.id, "create_branch", CodeSourceOperationParams(workspace=str(tmp_path), branch="feature"))
