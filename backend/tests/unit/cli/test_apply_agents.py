"""Unit tests for declarative agent and agent-version apply (FAR-3524)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from farna.cli.apply import agent_apply
from farna.cli.apply.executor import ApplyExecutor, ApplyHttpError
from farna.cli.apply.loader import ApplyLoadError, parse_apply_documents
from farna.cli.apply.models import AgentEntity, AgentVersionEntity, ApplyConfig, ApplyGraphNode, SnippetEntity
from farna.cli.apply.plan import KIND_AGENT, KIND_BACKEND, KIND_PIPELINE, KIND_SCHEMA, KIND_SNIPPET
from tests.unit.cli._http_mock import respx
from tests.unit.cli.test_apply_executor import PAGE_SIZE

_BASE = "https://api.test"
_LIST_PARAMS = {"page": "1", "page_size": str(PAGE_SIZE)}
_CURSOR_PARAMS = {"limit": str(PAGE_SIZE)}
_BACKENDS_PARAMS = {"page": "1", "page_size": str(PAGE_SIZE), "include_in_dev": "true"}

_SCHEMA_ID = "00000000-0000-0000-0000-00000000aa01"
_BACKEND_ID = "00000000-0000-0000-0000-00000000bb01"
_PARAM_SCHEMA_ID = "00000000-0000-0000-0000-00000000cc01"
_PROFILE_ID = "00000000-0000-0000-0000-00000000dd01"
_SNIPPET_ID = "00000000-0000-0000-0000-00000000ee01"
_SNIPPET_VERSION_ID = "00000000-0000-0000-0000-00000000ee02"
_MCP_ID = "00000000-0000-0000-0000-00000000ff01"
_AGENT_ID = "00000000-0000-0000-0000-000000010001"
_PARENT_AGENT_ID = "00000000-0000-0000-0000-000000010002"
_PARENT_VERSION_ID = "00000000-0000-0000-0000-000000020002"
_VERSION_ID = "00000000-0000-0000-0000-000000020001"
_TOOLS_HASH = "b" * 64
_NEW_TOOLS_HASH = "c" * 64


def _schema_row(schema_id: str = _SCHEMA_ID) -> dict:
    return {
        "id": schema_id,
        "organisation_id": str(uuid.uuid4()),
        "name": f"schema-{schema_id[-4:]}",
        "description": None,
        "abstract_name": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _backend_row(backend_id: str = _BACKEND_ID) -> dict:
    return {
        "id": backend_id,
        "organisation_id": str(uuid.uuid4()),
        "name": f"backend-{backend_id[-4:]}",
        "display_name": "Backend",
        "provider": "openai",
        "model_id": "gpt-test",
        "has_credentials": True,
        "default_params": {},
        "visibility": "org",
        "tier": "native",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _agent_row(
    *,
    agent_id: str = _AGENT_ID,
    slug: str = "reviewer",
    name: str = "Reviewer",
    description: str = "Reviews changes.",
    kind: str = "harness",
) -> dict:
    return {
        "id": agent_id,
        "organisation_id": str(uuid.uuid4()),
        "name": name,
        "description": description,
        "is_executable": True,
        "input_schema_id": _SCHEMA_ID,
        "input_schema_version": "latest",
        "output_schema_id": _SCHEMA_ID,
        "output_schema_version": "latest",
        "prompt_template": "Prompt",
        "prompt_version_history": [],
        "model_backend_id": _BACKEND_ID,
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": None,
        "agent_commands": None,
        "parameter_schema_id": None,
        "schema_profile": None,
        "kind": kind,
        "slug": slug,
        "current_version_id": None,
        "created_by": str(uuid.uuid4()),
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _version_row(
    version_no: int = 1,
    *,
    version_id: str = _VERSION_ID,
    status: str = "draft",
    parent_version_id: str | None = None,
    kind: str = "harness",
    harness: str | None = "opencodev1",
    model_class: str | None = "builder",
    prompt_template: str | None = None,
    model_backend_id: str | None = None,
    agent_commands: list[str] | None = None,
    token_budget: int | None = None,
    parameter_schema_id: str | None = None,
    input_schema_id: str | None = None,
    input_schema_version: str | None = None,
    output_schema_id: str | None = None,
    output_schema_version: str | None = None,
    schema_profile: str | None = None,
    required_environment_capabilities: list[str] | None = None,
    permissions_json: dict | None = None,
    snippets: list[dict] | None = None,
    files: list[dict] | None = None,
    mcp_servers: list[dict] | None = None,
    secret_refs: list[dict] | None = None,
) -> dict:
    return {
        "id": version_id,
        "organisation_id": str(uuid.uuid4()),
        "agent_id": _AGENT_ID,
        "version_no": version_no,
        "status": status,
        "kind": kind,
        "parent_version_id": parent_version_id,
        "harness": harness,
        "model_class": model_class,
        "model_backend_id": model_backend_id,
        "prompt_template": prompt_template,
        "agent_commands": agent_commands,
        "token_budget": token_budget,
        "parameter_schema_id": parameter_schema_id,
        "input_schema_id": input_schema_id,
        "input_schema_version": input_schema_version,
        "output_schema_id": output_schema_id,
        "output_schema_version": output_schema_version,
        "schema_profile": schema_profile,
        "required_environment_capabilities": required_environment_capabilities or [],
        "permissions_json": permissions_json or {},
        "resolved_json": None,
        "resolved_digest": None,
        "bundle_digest": None,
        "source": "authored",
        "created_by": None,
        "published_by": None,
        "published_at": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "snippets": snippets or [],
        "files": files or [],
        "mcp_servers": mcp_servers or [],
        "secret_refs": secret_refs or [],
    }


def _snippet_list_row() -> dict:
    return {
        "id": _SNIPPET_ID,
        "organisation_id": str(uuid.uuid4()),
        "folder_id": None,
        "name": "Base role",
        "slug": "role-base",
        "kind": "role",
        "tags": [],
        "latest_version": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _snippet_version_row(version_no: int = 1, body: str = "Role.\n") -> dict:
    return {
        "id": _SNIPPET_VERSION_ID if version_no == 1 else f"00000000-0000-0000-0000-00000000ee1{version_no}",
        "organisation_id": str(uuid.uuid4()),
        "snippet_id": _SNIPPET_ID,
        "version_no": version_no,
        "body": body,
        "body_sha256": "a" * 64,
        "config_json": {},
        "created_by": None,
        "created_at": "2026-01-01T00:00:00Z",
    }


def _mcp_row(
    *,
    server_id: str = _MCP_ID,
    name: str = "docs-mcp",
    transport: str = "http",
    approval_status: str = "approved",
    tools_hash: str | None = _TOOLS_HASH,
) -> dict:
    return {
        "id": server_id,
        "organisation_id": str(uuid.uuid4()),
        "name": name,
        "transport": transport,
        "endpoint": "https://mcp.example.test",
        "command": None,
        "declared_scopes": [],
        "owner_account_id": None,
        "has_credentials": False,
        "tools_json": [],
        "tools_hash": tools_hash,
        "approval_status": approval_status,
        "approved_by": None,
        "approved_at": None,
        "approved_hash": None,
        "last_observed_at": None,
        "visibility": "org",
        "owner_team_id": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _envelope(payload: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}}


def _secrets_envelope(keys: list[str]) -> dict:
    return _envelope({"secrets": [{"key": key} for key in keys], "total": len(keys)})


def _mock_schema_backend_lists(schemas: list[dict], backends: list[dict]) -> None:
    respx.get(f"{_BASE}/api/v1/schemas", params=_LIST_PARAMS).respond(json={"items": schemas, "total": len(schemas), "page": 1, "page_size": PAGE_SIZE})
    respx.get(f"{_BASE}/api/v1/model-backends", params=_BACKENDS_PARAMS).respond(json={"items": backends, "total": len(backends), "page": 1, "page_size": PAGE_SIZE})


def _mock_core(
    *,
    agents: list[dict] | None = None,
    agent_versions: dict[str, list[dict]] | None = None,
    schemas: list[dict] | None = None,
    backends: list[dict] | None = None,
    snippets: list[dict] | None = None,
    snippet_versions: dict[str, list[dict]] | None = None,
    mcp_servers: list[dict] | None = None,
    parameter_schemas: list[dict] | None = None,
) -> None:
    _mock_schema_backend_lists(schemas or [], backends or [])
    if agents is not None:
        respx.get(f"{_BASE}/api/v1/agents", params=_LIST_PARAMS).respond(json={"items": agents, "total": len(agents), "page": 1, "page_size": PAGE_SIZE})
    for agent_id, versions in (agent_versions or {}).items():
        respx.get(f"{_BASE}/api/v1/agents/{agent_id}/versions", params=_CURSOR_PARAMS).respond(json={"items": versions, "total": len(versions), "next_cursor": None, "has_more": False})
    if snippets is not None:
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": snippets, "total": len(snippets), "next_cursor": None, "has_more": False})
    for snippet_id, versions in (snippet_versions or {}).items():
        respx.get(f"{_BASE}/api/v1/snippets/{snippet_id}/versions", params=_CURSOR_PARAMS).respond(json={"items": versions, "total": len(versions), "next_cursor": None, "has_more": False})
    if mcp_servers is not None:
        respx.get(f"{_BASE}/api/v1/mcp-servers", params=_LIST_PARAMS).respond(json={"items": mcp_servers, "total": len(mcp_servers), "page": 1, "page_size": PAGE_SIZE})
    if parameter_schemas is not None:
        respx.get(f"{_BASE}/api/v1/parameter-schemas", params=_LIST_PARAMS).respond(json={"items": parameter_schemas, "total": len(parameter_schemas), "page": 1, "page_size": PAGE_SIZE})


def _mock_secret_permissions(permissions: list[str] | None = None) -> None:
    payload = ["secret.use"] if permissions is None else permissions
    respx.get(f"{_BASE}/api/v1/auth/permissions").respond(json={"permissions": payload})


def _run(config_text: str, *, dry_run: bool) -> dict:
    config = parse_apply_documents(config_text)
    return _run_config(config, dry_run=dry_run)


def _run_config(config: ApplyConfig, *, dry_run: bool) -> dict:
    with httpx.Client() as client:
        executor = ApplyExecutor(_BASE, "key", client=client)
        return executor.run(config, dry_run=dry_run)


def _names(report: dict, status: str) -> list[str]:
    return [entry["name"] for entry in report[status] if entry["kind"] == KIND_AGENT]


def _base_agent_config(body: str) -> str:
    return f"""
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews changes.
      kind: harness
      prompt_template: Prompt
      model_backend_id: {_BACKEND_ID}
      input_schema_id: {_SCHEMA_ID}
      output_schema_id: {_SCHEMA_ID}
      versions:
{body}
"""


def _minimal_world() -> None:
    _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])


class TestAgentModels:
    def test_valid_agent_and_version(self) -> None:
        config = parse_apply_documents(_base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder"))
        agent = config.entities.agents[0]
        assert agent.kind == "harness"
        assert agent.versions[0].harness == "opencodev1"
        assert isinstance(config, ApplyConfig)

    def test_duplicate_versions_and_self_extends_rejected(self) -> None:
        with pytest.raises(ApplyLoadError, match="version 1 is declared more than once"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews.
      versions:
        - version: 1
        - version: 1
"""
            )
        with pytest.raises(ApplyLoadError, match="cannot extend itself"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews.
      versions:
        - version: 1
          extends: {agent: reviewer, version: 1}
"""
            )

    def test_declared_extends_cycle_rejected(self) -> None:
        with pytest.raises(ApplyLoadError, match="extends cycle"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  agents:
    - slug: one
      name: One
      description: One.
      versions:
        - version: 1
          extends: {agent: two, version: 1}
    - slug: two
      name: Two
      description: Two.
      versions:
        - version: 1
          extends: {agent: one, version: 1}
"""
            )

    def test_duplicate_agent_slugs_rejected(self) -> None:
        with pytest.raises(ApplyLoadError, match="duplicate agents"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  agents:
    - slug: one
      name: One
      description: One.
      versions: [{version: 1}]
    - slug: one
      name: Two
      description: Two.
      versions: [{version: 1}]
"""
            )

    def test_secret_ref_literals_rejected_and_template_normalised(self) -> None:
        with pytest.raises(ValueError, match="agent_secret_ref_invalid"):
            AgentVersionEntity.model_validate({"version": 1, "secret_refs": [{"env_var": "OPENAI_KEY", "secret_key": "sk-literal"}]})
        with pytest.raises(ValueError, match="reserved"):
            AgentVersionEntity.model_validate({"version": 1, "secret_refs": [{"env_var": "PATH", "secret_key": "secretref://K"}]})
        with pytest.raises(ValueError, match="requires a secretref"):
            AgentVersionEntity.model_validate({"version": 1, "secret_refs": [{"env_var": "OPENAI_KEY"}]})
        version = AgentVersionEntity.model_validate({"version": 1, "secret_refs": [{"env_var": "openai_key", "secret_key": "{{ secrets.OPENAI_KEY }}"}]})
        ref = version.secret_refs[0]
        assert ref.env_var == "OPENAI_KEY"
        assert ref.secret_key == "secretref://OPENAI_KEY"

    def test_mcp_and_file_reference_validation(self) -> None:
        with pytest.raises(ValueError, match="exactly one of name"):
            AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{}]})
        with pytest.raises(ValueError, match="64-character"):
            AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{"name": "mcp", "tools_hash": "bad"}]})
        with pytest.raises(ValueError, match="declared more than once"):
            AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{"name": "mcp"}, {"name": "mcp"}]})
        with pytest.raises(ValueError, match="non-empty"):
            AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{"name": "mcp", "allowed_tools": [" "]}]})
        with pytest.raises(ValueError, match="declared more than once"):
            AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{"name": "mcp", "allowed_tools": ["a", "a"]}]})
        with pytest.raises(ValueError, match="requires content"):
            AgentVersionEntity.model_validate({"version": 1, "files": [{"path": "skill/x/SKILL.md"}]})
        with pytest.raises(ValueError, match="must not declare content"):
            AgentVersionEntity.model_validate({"version": 1, "files": [{"path": "skill/x/SKILL.md", "mode": "remove", "content": "x"}]})
        with pytest.raises(ValueError, match="path"):
            AgentVersionEntity.model_validate({"version": 1, "files": [{"path": "../evil", "content": "x"}]})
        with pytest.raises(ValueError, match="declared more than once"):
            AgentVersionEntity.model_validate(
                {
                    "version": 1,
                    "files": [
                        {"path": "skill/x/SKILL.md", "content": "one\n"},
                        {"path": "skill/x/Skill.md", "content": "two\n"},
                    ],
                }
            )
        with pytest.raises(ValueError, match="credential-shaped"):
            AgentVersionEntity.model_validate({"version": 1, "files": [{"path": "skill/x/SKILL.md", "content": "token ghp_00112233445566778899aabbccddeeff00112233\n"}]})

    def test_snippet_ref_and_permission_validation(self) -> None:
        with pytest.raises(ValueError, match="requires a version"):
            AgentVersionEntity.model_validate({"version": 1, "snippets": [{"snippet": "role-base"}]})
        removed = AgentVersionEntity.model_validate({"version": 1, "snippets": [{"snippet": "role-base", "mode": "remove"}]})
        assert removed.snippets[0].version is None
        assert removed.snippets[0].target_key == "role-base"
        assert removed.snippets[0].ordinal == 0
        with pytest.raises(ValueError, match="ordinal 0 is declared more than once"):
            AgentVersionEntity.model_validate(
                {
                    "version": 1,
                    "snippets": [
                        {"snippet": "one", "version": 1, "ordinal": 0},
                        {"snippet": "two", "version": 1, "ordinal": 0},
                    ],
                }
            )
        with pytest.raises(ValueError, match="more than one override or remove"):
            AgentVersionEntity.model_validate(
                {
                    "version": 1,
                    "snippets": [
                        {"snippet": "one", "version": 1, "mode": "override"},
                        {"snippet": "one", "version": 2, "mode": "remove"},
                    ],
                }
            )
        with pytest.raises(ValueError, match="permission key is not a known category"):
            AgentVersionEntity.model_validate({"version": 1, "permissions": {"unknown": "allow"}})
        with pytest.raises(ValueError, match="wildcard permission cannot be combined"):
            AgentVersionEntity.model_validate({"version": 1, "permissions": {"*": "allow", "read": "allow"}})
        with pytest.raises(ValueError, match="bounded capability tokens"):
            AgentVersionEntity.model_validate({"version": 1, "required_environment_capabilities": ["bad token"]})

    def test_agent_identity_validation_and_graph_node_ref(self) -> None:
        with pytest.raises(ValueError, match="lower-case kebab-case identifier"):
            AgentEntity.model_validate({"slug": "Bad", "name": "n", "description": "d", "versions": [{"version": 1}]})
        with pytest.raises(ValueError, match="name must not be blank"):
            AgentEntity.model_validate({"slug": "ok", "name": " ", "description": "d", "versions": [{"version": 1}]})
        with pytest.raises(ValueError, match="description must not be blank"):
            AgentEntity.model_validate({"slug": "ok", "name": "n", "description": " ", "versions": [{"version": 1}]})
        with pytest.raises(ValueError, match="version 1 is declared more than once"):
            AgentEntity.model_validate({"slug": "ok", "name": "n", "description": "d", "versions": [{"version": 1}, {"version": 1}]})
        node_id = str(uuid.uuid4())
        with pytest.raises(ValueError, match="agent_version requires agent"):
            ApplyGraphNode.model_validate({"id": node_id, "position": {"x": 0, "y": 0}, "agent_version": 1})
        with pytest.raises(ValueError, match="agent_version is only allowed"):
            ApplyGraphNode.model_validate({"id": node_id, "node_type": "manual", "agent": "x", "agent_version": 1, "position": {"x": 0, "y": 0}})
        node = ApplyGraphNode.model_validate({"id": node_id, "node_type": "agent", "agent": "x", "agent_version": 2, "position": {"x": 0, "y": 0}})
        assert "agent_version" not in node.api_node_payload()

    def test_agent_version_invalid_scalar_fields(self) -> None:
        with pytest.raises(ValueError, match="model_class"):
            AgentVersionEntity.model_validate({"version": 1, "model_class": "Bad Class"})
        with pytest.raises(ValueError, match="bounded capability"):
            AgentEntity.model_validate({"slug": "ok", "name": "n", "description": "d", "required_environment_capabilities": ["bad token"], "versions": [{"version": 1}]})
        version = AgentVersionEntity.model_validate({"version": 1})
        assert version.agent_commands is None
        with pytest.raises(ApplyLoadError):
            parse_apply_documents(_base_agent_config("        - version: 0"))


class TestAgentPlanAndApply:
    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_create_harness_agent_with_refs(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        respx.get(f"{_BASE}/api/v1/mcp-servers", params=_LIST_PARAMS).respond(json={"items": [_mcp_row()], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        _mock_secret_permissions()
        respx.post(f"{_BASE}/mcp/").respond(json=_secrets_envelope(["OPENAI_KEY"]))
        respx.post(f"{_BASE}/api/v1/snippets").respond(status_code=201, json=_snippet_list_row())
        respx.post(f"{_BASE}/api/v1/snippets/{_SNIPPET_ID}/versions").respond(status_code=201, json=_snippet_version_row())
        agent_post = respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row())
        expected_version = {"snippets": [{"snippet_version_id": _SNIPPET_VERSION_ID, "mode": "include", "target_key": "role-base", "ordinal": 0}]}
        draft = _version_row(
            snippets=expected_version["snippets"],
            files=[{"path": "skill/review/SKILL.md", "mode": "include", "content": "Review.\n", "sha256": "x" * 64}],
            mcp_servers=[{"mcp_server_id": _MCP_ID, "mode": "include", "tools_hash": _TOOLS_HASH, "allowed_tools": None}],
            secret_refs=[{"env_var": "OPENAI_KEY", "mode": "include", "secret_key": "•" * 6, "purpose": "model"}],
            permissions_json={"read": "allow", "shell": "deny"},
            required_environment_capabilities=["harness:opencodev1"],
        )
        version_post = respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      versions:
        - version: 1
          body: "Role.\\n"
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews changes.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
          permissions:
            read: allow
            shell: deny
          required_environment_capabilities: [harness:opencodev1]
          snippets:
            - snippet: role-base
              version: 1
          files:
            - path: skill/review/SKILL.md
              content: "Review.\\n"
          mcp_servers:
            - name: docs-mcp
          secret_refs:
            - env_var: OPENAI_KEY
              secret_key: secretref://OPENAI_KEY
              purpose: model
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["reviewer"]
        assert not report["failed"]
        assert agent_post.called
        version_payload = json.loads(version_post.calls.last.request.content)
        assert version_payload["snippets"] == expected_version["snippets"]
        assert version_payload["mcp_servers"][0]["tools_hash"] == _TOOLS_HASH
        assert version_payload["secret_refs"][0]["secret_key"] == "secretref://OPENAI_KEY"
        assert len(version_payload["files"][0]["sha256"]) == 64

    @respx.mock
    def test_existing_matching_agent_unchanged_and_same_published_conflict(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=True)
        assert _names(report, "unchanged") == ["reviewer"]

    @respx.mock
    def test_published_version_digest_conflict_blocks(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published", model_class="other")]},
        )
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert len(blocked) == 1
        assert "published agent versions are immutable" in blocked[0]["reason"]

    @respx.mock
    def test_archived_version_blocks(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="archived")]},
        )
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=True)
        assert "archived" in report["blocked"][0]["reason"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_existing_draft_same_content_publishes(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="draft")]},
        )
        publish = respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json=_version_row(status="published"))
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["reviewer"]
        assert publish.called
        assert not report["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_existing_draft_different_content_patched_then_published(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="draft", model_class="old")]},
        )
        patch = respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}").respond(json=_version_row(status="draft"))
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json=_version_row(status="published"))
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["reviewer"]
        assert patch.called
        assert not report["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_metadata_update_patches_agent(self) -> None:
        _mock_core(
            agents=[_agent_row(name="Old")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        patch = respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(json=_agent_row())
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["reviewer"]
        assert patch.called
        assert not report["failed"]

    @respx.mock
    def test_kind_mismatch_and_gap_block(self) -> None:
        _mock_core(
            agents=[_agent_row(kind="inline_llm")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: []},
        )
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        mismatch = _run(config, dry_run=True)
        assert "kind is immutable" in mismatch["blocked"][0]["reason"]

        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: []},
        )
        gap_config = _base_agent_config("        - version: 2\n          harness: opencodev1\n          model_class: builder")
        gap = _run(gap_config, dry_run=True)
        assert "contiguous" in gap["blocked"][0]["reason"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_new_version_allocation_mismatch_fails(self) -> None:
        _mock_core(
            agents=[_agent_row()],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: []},
        )
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(json=_version_row(version_no=2))
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "allocation mismatch" in report["failed"][0]["error"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_extends_live_parent_and_declared_parent_order(self) -> None:
        parent_row = _agent_row(agent_id=_PARENT_AGENT_ID, slug="base", name="Base")
        _mock_core(
            agents=[parent_row],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_PARENT_AGENT_ID: [_version_row(version_id=_PARENT_VERSION_ID, status="published")]},
        )
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row(slug="child", name="Child"))
        child_draft = _version_row(parent_version_id=_PARENT_VERSION_ID)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=child_draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**child_draft, "status": "published"})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: child
      name: Child
      description: Child agent.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          extends: {agent: base, version: 1}
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["child"]
        assert not report["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_declared_parent_created_before_child(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        first_agent = _agent_row(agent_id="00000000-0000-0000-0000-000000010011", slug="base", name="Base")
        second_agent = _agent_row(agent_id="00000000-0000-0000-0000-000000010012", slug="child", name="Child")
        respx.post(f"{_BASE}/api/v1/agents").mock(side_effect=[httpx.Response(201, json=first_agent), httpx.Response(201, json=second_agent)])
        parent_draft = _version_row(version_id="00000000-0000-0000-0000-000000020011")
        child_draft = _version_row(version_id="00000000-0000-0000-0000-000000020012", parent_version_id="00000000-0000-0000-0000-000000020011")
        respx.post(f"{_BASE}/api/v1/agents/{first_agent['id']}/versions").respond(status_code=201, json=parent_draft)
        respx.post(f"{_BASE}/api/v1/agents/{first_agent['id']}/versions/{parent_draft['id']}/publish").respond(json={**parent_draft, "status": "published"})
        respx.post(f"{_BASE}/api/v1/agents/{second_agent['id']}/versions").respond(status_code=201, json=child_draft)
        respx.post(f"{_BASE}/api/v1/agents/{second_agent['id']}/versions/{child_draft['id']}/publish").respond(json={**child_draft, "status": "published"})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: child
      name: Child
      description: Child agent.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          extends: {agent: base, version: 1}
          harness: opencodev1
          model_class: builder
    - slug: base
      name: Base
      description: Base agent.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert sorted(_names(report, "created")) == ["base", "child"]
        assert not report["failed"]

    @respx.mock
    def test_missing_and_unpublished_parent_block(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        config = _base_agent_config("        - version: 1\n          extends: {agent: missing, version: 1}\n          harness: opencodev1\n          model_class: builder")
        missing = _run(config, dry_run=True)
        assert "not found" in missing["blocked"][0]["reason"]

        parent_row = _agent_row(agent_id=_PARENT_AGENT_ID, slug="base", name="Base")
        _mock_core(
            agents=[parent_row],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_PARENT_AGENT_ID: [_version_row(version_id=_PARENT_VERSION_ID, status="draft")]},
        )
        config_child = _base_agent_config("        - version: 1\n          extends: {agent: base, version: 1}\n          harness: opencodev1\n          model_class: builder")
        draft_parent = _run(config_child, dry_run=True)
        assert "not published" in draft_parent["blocked"][0]["reason"]

    @respx.mock
    def test_parent_kind_mismatch_blocks(self) -> None:
        parent_row = _agent_row(agent_id=_PARENT_AGENT_ID, slug="base", name="Base", kind="inline_llm")
        _mock_core(
            agents=[parent_row],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_PARENT_AGENT_ID: [_version_row(version_id=_PARENT_VERSION_ID, status="published", kind="inline_llm")]},
        )
        config = _base_agent_config("        - version: 1\n          extends: {agent: base, version: 1}\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=True)
        assert "has kind" in report["blocked"][0]["reason"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_snippet_refs_resolve_live_and_declared(self) -> None:
        _mock_core(
            agents=[],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            snippets=[_snippet_list_row()],
            snippet_versions={_SNIPPET_ID: [_snippet_version_row()]},
        )
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row())
        draft = _version_row(snippets=[{"mode": "include", "target_key": "role-base", "snippet_version_id": _SNIPPET_VERSION_ID, "ordinal": 0}])
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          snippets:\n            - snippet: role-base\n              version: 1")
        report = _run(config, dry_run=False)
        assert not report["failed"]

    @respx.mock
    def test_missing_snippet_ref_and_blocked_snippet_ref_block(self) -> None:
        _mock_core(
            agents=[],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            snippets=[],
        )
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          snippets:\n            - snippet: missing\n              version: 1")
        report = _run(config, dry_run=True)
        assert "not found in target org or apply config" in report["blocked"][-1]["reason"]

        blocked_snippet_config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: missing
      name: Missing
      kind: role
      versions: [{version: 2, body: "x\\n"}]
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
          snippets:
            - snippet: missing
              version: 2
"""
        _mock_schema_backend_lists([_schema_row()], [_backend_row()])
        respx.get(f"{_BASE}/api/v1/agents", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        blocked = _run(blocked_snippet_config, dry_run=True)
        reasons = [entry["reason"] for entry in blocked["blocked"] if entry["kind"] == KIND_AGENT]
        assert reasons
        assert "blocked upstream" in reasons[0]

    @respx.mock
    def test_mcp_reference_missing_and_errors_block(self) -> None:
        base_config = "        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp"
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], mcp_servers=[])
        missing = _run(_base_agent_config(base_config.replace("docs-mcp", "missing-mcp")), dry_run=True)
        assert "never auto-creates MCP servers" in missing["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_reference_unapproved_blocks(self) -> None:
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp")
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], mcp_servers=[_mcp_row(approval_status="approved-stale")])
        unapproved = _run(config, dry_run=True)
        assert "not approved" in unapproved["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_reference_transport_only_blocks(self) -> None:
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp")
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], mcp_servers=[_mcp_row(transport="sse")])
        bad_transport = _run(config, dry_run=True)
        assert "not supported" in bad_transport["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_reference_missing_tools_hash_blocks(self) -> None:
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp")
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], mcp_servers=[_mcp_row(tools_hash=None)])
        no_hash = _run(config, dry_run=True)
        assert "observed tools_hash" in no_hash["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_reference_ambiguous_name_blocks(self) -> None:
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp")
        _mock_core(
            agents=[],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            mcp_servers=[_mcp_row(name="docs-mcp"), _mcp_row(server_id="00000000-0000-0000-0000-00000000ff02")],
        )
        ambiguous = _run(config, dry_run=True)
        assert "ambiguous" in ambiguous["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_server_fetch_failure_blocks(self) -> None:
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp")
        _mock_schema_backend_lists([_schema_row()], [_backend_row()])
        respx.get(f"{_BASE}/api/v1/agents", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/mcp-servers", params=_LIST_PARAMS).respond(status_code=500, json={"detail": "mcp down"})
        fetch_error = _run(config, dry_run=True)
        assert "cannot resolve MCP references" in fetch_error["blocked"][-1]["reason"]

    @respx.mock
    def test_mcp_tools_hash_mismatch_blocks(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], mcp_servers=[_mcp_row()])
        config = _base_agent_config(f"        - version: 1\n          harness: opencodev1\n          model_class: builder\n          mcp_servers:\n            - name: docs-mcp\n              tools_hash: {_NEW_TOOLS_HASH}")
        report = _run(config, dry_run=(True))
        assert "does not match" in report["blocked"][-1]["reason"]

    @respx.mock
    def test_secret_ref_missing_vault_and_listing_failure_block(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        _mock_secret_permissions()
        respx.post(f"{_BASE}/mcp/").respond(json=_secrets_envelope([]))
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          secret_refs:\n            - env_var: OPENAI_KEY\n              secret_key: secretref://OPENAI_KEY")
        missing = _run(config, dry_run=True)
        assert "not found in the org vault" in missing["blocked"][-1]["reason"]

        _mock_schema_backend_lists([_schema_row()], [_backend_row()])
        respx.get(f"{_BASE}/api/v1/agents", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        _mock_secret_permissions()
        respx.post(f"{_BASE}/mcp/").respond(status_code=500, json={"detail": "vault down"})
        failed = _run(config, dry_run=True)
        assert "cannot verify agent secret references" in failed["blocked"][-1]["reason"]

    @respx.mock
    def test_secret_ref_requires_effective_secret_use_permission(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        _mock_secret_permissions(["agent.create", "agent.update"])
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          secret_refs:\n            - env_var: OPENAI_KEY\n              secret_key: secretref://OPENAI_KEY")
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "lacks the effective 'secret.use' permission" in blocked[0]["reason"]

    @respx.mock
    def test_secret_ref_permission_lookup_failure_fails_closed(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/auth/permissions").respond(status_code=401, json={"detail": "Invalid token"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          secret_refs:\n            - env_var: OPENAI_KEY\n              secret_key: secretref://OPENAI_KEY")
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "cannot verify caller effective permission 'secret.use'" in blocked[0]["reason"]

    @respx.mock
    def test_secret_ref_permission_malformed_response_fails_closed(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/auth/permissions").respond(json={"permissions": "tree"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          secret_refs:\n            - env_var: OPENAI_KEY\n              secret_key: secretref://OPENAI_KEY")
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "returned no permission list" in blocked[0]["reason"]

    @respx.mock
    def test_secret_ref_remove_also_requires_secret_use_permission(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        _mock_secret_permissions([])
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder\n          secret_refs:\n            - env_var: OPENAI_KEY\n              mode: remove")
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "lacks the effective 'secret.use' permission" in blocked[0]["reason"]

    @respx.mock
    def test_backend_schema_and_parameter_schema_refs_block(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[], parameter_schemas=[])
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=True)
        assert "model_backend_id" in report["blocked"][-1]["reason"]

        _mock_core(agents=[], schemas=[], backends=[_backend_row()])
        report_schema = _run(config, dry_run=True)
        assert "input_schema_id" in report_schema["blocked"][-1]["reason"]

        param_config = _base_agent_config(f"        - version: 1\n          harness: opencodev1\n          model_class: builder\n          parameter_schema_id: {_PARAM_SCHEMA_ID}")
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], parameter_schemas=[])
        report_param = _run(param_config, dry_run=True)
        assert "parameter_schema_id" in report_param["blocked"][-1]["reason"]

        _mock_schema_backend_lists([_schema_row()], [_backend_row()])
        respx.get(f"{_BASE}/api/v1/agents", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/parameter-schemas", params=_LIST_PARAMS).respond(status_code=500, json={"detail": "boom"})
        report_error = _run(param_config, dry_run=True)
        assert "cannot resolve parameter_schema_id" in report_error["blocked"][-1]["reason"]

    @respx.mock
    def test_parameter_schema_identity_ref_validated(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()], parameter_schemas=[{"id": _PARAM_SCHEMA_ID, "name": "ps"}])
        config = f"""
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews.
      kind: harness
      prompt_template: Prompt
      model_backend_id: {_BACKEND_ID}
      input_schema_id: {_SCHEMA_ID}
      output_schema_id: {_SCHEMA_ID}
      parameter_schema_id: {_PARAM_SCHEMA_ID}
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=True)
        assert _names(report, "created") == ["reviewer"]

    @respx.mock
    def test_inline_agent_requires_inline_fields(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: inline
      name: Inline
      description: Inline agent.
      kind: inline_llm
      versions:
        - version: 1
          prompt_template: "Prompt"
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
"""
        report = _run(config, dry_run=True)
        assert "cannot be created" in report["blocked"][-1]["reason"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_inline_agent_create_and_draft_update(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row(slug="inline", name="Inline", kind="inline_llm"))
        draft = _version_row(kind="inline_llm", harness=None, model_class=None, status="draft", prompt_template="Prompt", model_backend_id=_BACKEND_ID)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: inline
      name: Inline
      description: Inline agent.
      kind: inline_llm
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          prompt_template: Prompt
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["inline"]
        assert not report["failed"]

        _mock_core(
            agents=[_agent_row(slug="inline", name="Inline", kind="inline_llm")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [draft]},
        )
        respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(json=_agent_row(slug="inline", name="Inline", description="Inline agent.", kind="inline_llm"))
        patch = respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}").respond(json=draft)
        changed = config.replace("prompt_template: Prompt\n          model_backend_id:", "prompt_template: Changed\n          model_backend_id:", 1)
        updated = _run(changed, dry_run=False)
        assert _names(updated, "updated") == ["inline"]
        assert patch.called

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_harness_agent_creation_falls_back_to_mcp(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[])
        respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"id": _AGENT_ID, "name": "Marvin", "description": "No legacy fields"}))
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=_version_row())
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json=_version_row(status="published"))
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: No legacy fields.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["marvin"]
        assert not report["failed"]

    @respx.mock
    def test_harness_mcp_create_error_fails_entity(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[])
        respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"error": "validation_failed", "detail": "bad slug"}))
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: No legacy fields.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "refused" in report["failed"][0]["error"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_apply_failure_isolated_and_missing_state_update(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=422, json={"detail": "bad agent"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "bad agent" in report["failed"][0]["error"]

        config_obj = parse_apply_documents(config)
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            current = executor.fetch_current(config_obj)
        report2 = {"created": [], "updated": [{"kind": KIND_AGENT, "name": "reviewer"}], "unchanged": [], "blocked": [], "failed": []}
        agent_apply.apply_agents(executor, {"agent": [("reviewer", config_obj.entities.agents[0])]}, config_obj.entities, current, report2)
        assert report2["failed"]
        assert "missing from the fetched state" in report2["failed"][0]["error"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_remove_modes_and_duplicate_snippet_refs(self) -> None:
        parent_row = _agent_row(agent_id=_PARENT_AGENT_ID, slug="base", name="Base")
        _mock_core(
            agents=[parent_row],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_PARENT_AGENT_ID: [_version_row(version_id=_PARENT_VERSION_ID, status="published")]},
            snippets=[_snippet_list_row()],
            snippet_versions={_SNIPPET_ID: [_snippet_version_row()]},
        )
        _mock_secret_permissions()
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row())
        draft = _version_row(
            parent_version_id=_PARENT_VERSION_ID,
            snippets=[
                {"mode": "include", "target_key": "role-base", "snippet_version_id": _SNIPPET_VERSION_ID, "ordinal": 0},
                {"mode": "remove", "target_key": "role-base", "snippet_version_id": None, "ordinal": 1},
                {"mode": "remove", "target_key": "file-target", "snippet_version_id": None, "ordinal": 2},
            ],
            files=[{"path": "skill/x/SKILL.md", "mode": "remove", "content": None, "sha256": None}],
            mcp_servers=[{"mcp_server_id": _MCP_ID, "mode": "remove", "tools_hash": None, "allowed_tools": None}],
            secret_refs=[{"env_var": "OPENAI_KEY", "mode": "remove", "secret_key": None, "purpose": None}],
        )
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        respx.get(f"{_BASE}/api/v1/mcp-servers", params=_LIST_PARAMS).respond(json={"items": [_mcp_row()], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        config = _base_agent_config(
            """        - version: 1
          extends: {agent: base, version: 1}
          harness: opencodev1
          model_class: builder
          snippets:
            - snippet: role-base
              version: 1
            - snippet: role-base
              version: 1
              mode: remove
          files:
            - path: skill/x/SKILL.md
              mode: remove
          mcp_servers:
            - name: docs-mcp
              mode: remove
          secret_refs:
            - env_var: OPENAI_KEY
              mode: remove
"""
        )
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["reviewer"]
        assert not report["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_pipeline_node_agent_and_profile_refs(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/environment-profiles", params=_LIST_PARAMS).respond(json={"items": [{"id": _PROFILE_ID, "name": "profile"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row())
        draft = _version_row()
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        respx.post(f"{_BASE}/api/v1/pipelines").respond(status_code=201, json={"id": "00000000-0000-0000-0000-000000000999"})
        patch_pipeline = respx.patch(f"{_BASE}/api/v1/pipelines/00000000-0000-0000-0000-000000000999").respond(json={"id": "00000000-0000-0000-0000-000000000999"})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviews.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: sandbox_agent
            agent: reviewer
            environment_profile_id: 00000000-0000-0000-0000-00000000dd01
            agent_prompt: "Work"
            agent_commands: ["echo hi"]
            template_id: opencode
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["reviewer"]
        assert not report["failed"]
        payload = json.loads(patch_pipeline.calls.last.request.content)
        assert payload["graph_json"]["nodes"][0]["agent_id"] == _AGENT_ID
        assert payload["graph_json"]["nodes"][0]["environment_profile_id"] == _PROFILE_ID

    @respx.mock
    def test_pipeline_node_agent_version_rejected_with_explicit_preflight_error(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: live-agent
            agent_version: 2
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=False)
        pipeline_blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert pipeline_blocked
        assert "does not persist an exact agent version" in pipeline_blocked[0]["reason"]
        assert "snapshot-pinning" in pipeline_blocked[0]["reason"]


class TestMcpToolCall:
    @respx.mock
    def test_call_mcp_tool_success_variants(self) -> None:
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"id": "x"}))
            assert executor.call_mcp_tool("create_agent", {"name": "x"}) == {"id": "x"}
            respx.post(f"{_BASE}/mcp/").respond(json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"id": "y"}}})
            assert executor.call_mcp_tool("create_agent", {}) == {"id": "y"}

    @respx.mock
    def test_call_mcp_tool_error_paths(self) -> None:
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            respx.post(f"{_BASE}/mcp/").respond(json={"error": {"message": "denied"}})
            with pytest.raises(ApplyHttpError, match="denied"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"error": "plain"})
            with pytest.raises(ApplyHttpError, match="plain"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": {"isError": True, "content": [{"text": "bad"}]}})
            with pytest.raises(ApplyHttpError, match="reported an error"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": {"isError": True}})
            with pytest.raises(ApplyHttpError, match="reported an error"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": {"content": [{"text": "not json"}]}})
            with pytest.raises(ApplyHttpError, match="non-JSON"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": {"content": [{"text": "[]"}]}})
            with pytest.raises(ApplyHttpError, match="non-object payload"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": {}})
            with pytest.raises(ApplyHttpError, match="no content"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json=["bad"])
            with pytest.raises(ApplyHttpError, match="non-object response"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(json={"result": None})
            with pytest.raises(ApplyHttpError, match="no result"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(content=b"not-json")
            with pytest.raises(ApplyHttpError, match="invalid JSON"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").respond(status_code=500, json={"detail": "down"})
            with pytest.raises(ApplyHttpError, match="-> 500"):
                executor.call_mcp_tool("create_agent", {})
            respx.post(f"{_BASE}/mcp/").mock(side_effect=httpx.ConnectError("refused"))
            with pytest.raises(ApplyHttpError, match="request failed"):
                executor.call_mcp_tool("create_agent", {})

    @respx.mock
    def test_call_mcp_tool_refused_payload(self) -> None:
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"error": "validation_failed", "detail": "nope"}))
            with pytest.raises(ValueError, match="refused"):
                executor.call_mcp_tool("create_agent", {})


class TestFailureMessages:
    def test_403_adds_secret_use_hint(self) -> None:
        from farna.cli.apply.executor import _failure_message

        message = _failure_message(ApplyHttpError("denied", status_code=403))
        assert "secret.use" in message
        assert "FAR-3523" in message


def test_ordered_agent_entities_cycle_guard() -> None:
    from farna.cli.apply.models import ApplyEntityResolutionError

    agent = AgentEntity.model_validate(
        {
            "slug": "a",
            "name": "A",
            "description": "A.",
            "versions": [{"version": 1}],
        }
    )
    ordered = agent_apply.ordered_agent_entities([agent])
    assert [item.slug for item in ordered] == ["a"]
    assert issubclass(ApplyEntityResolutionError, ValueError)


class TestAdditionalCoveragePaths:
    def test_agent_support_helpers_cover_validation_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hashlib

        from farna.cli.apply import agent_support

        with pytest.raises(ValueError, match="must be a string"):
            agent_support.normalise_agent_file_content(1, "skill/x/SKILL.md")
        with pytest.raises(ValueError, match="UTF-8 BOM"):
            agent_support.normalise_agent_file_content("\ufeffx", "skill/x/SKILL.md")
        with pytest.raises(ValueError, match="NUL character"):
            agent_support.normalise_agent_file_content("a\x00b", "skill/x/SKILL.md")
        with pytest.raises(ValueError, match="valid UTF-8"):
            agent_support.normalise_agent_file_content("\ud800", "skill/x/SKILL.md")
        monkeypatch.setattr(agent_support, "MAX_FILE_BYTES", 2)
        with pytest.raises(ValueError, match="size cap"):
            agent_support.normalise_agent_file_content("abc", "skill/x/SKILL.md")
        monkeypatch.setattr(agent_support, "MAX_FILE_BYTES", 1024)
        with pytest.raises(ValueError, match="must not be empty"):
            agent_support.normalise_agent_file_content("  \n", "skill/x/SKILL.md")
        with pytest.raises(ValueError, match="credential-shaped"):
            agent_support.normalise_agent_file_content("token ghp_00112233445566778899aabbccddeeff00112233", "skill/x/SKILL.md")
        assert agent_support.normalise_agent_file_content("a\r\nb\r", "skill/x/SKILL.md") == "a\nb\n"
        assert agent_support.normalise_agent_file_path("skill/x/SKILL.md") == "skill/x/SKILL.md"
        assert agent_support.file_sha256("a") == hashlib.sha256(b"a").hexdigest()
        with pytest.raises(ValueError, match="agent_file_path_unsafe"):
            agent_support.normalise_agent_file_path("../x")
        with pytest.raises(ValueError, match="target_env_var"):
            agent_support.validate_secret_env_var("bad-name")
        assert agent_support.validate_secret_env_var("lower") == "LOWER"

    def test_model_edge_branches(self) -> None:
        from farna.cli.apply.models import ApplyAgentMcpRef, ApplyAgentSecretRef

        no_folder = SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "versions": [{"version": 1, "body": "x\n"}]})
        assert no_folder.folder is None
        with pytest.raises(ValueError, match="name must not be blank"):
            ApplyAgentMcpRef.model_validate({"name": "   "})
        ref = ApplyAgentMcpRef.model_validate({"name": " mcp ", "allowed_tools": [" b ", " a "]})
        assert ref.name == "mcp"
        assert ref.allowed_tools == ["b", "a"]
        assert ref.identity_key() == "name:mcp"
        id_ref = ApplyAgentMcpRef.model_validate({"mcp_server_id": _MCP_ID})
        assert id_ref.identity_key() == f"id:{_MCP_ID}"
        secret = ApplyAgentSecretRef.model_validate({"env_var": "OPENAI_KEY", "mode": "remove"})
        assert secret.secret_key is None
        assert secret.managed_view() == {"env_var": "OPENAI_KEY", "mode": "remove", "purpose": None}
        with pytest.raises(ValueError, match="declared more than once"):
            AgentVersionEntity.model_validate(
                {
                    "version": 1,
                    "secret_refs": [
                        {"env_var": "OPENAI_KEY", "secret_key": "secretref://A"},
                        {"env_var": "OPENAI_KEY", "secret_key": "secretref://B"},
                    ],
                }
            )

    def test_resolve_parent_declared_edge_branches(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.models import ApplyEntityResolutionError

        harness_config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: base
      name: Base
      description: Base.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
    - slug: child
      name: Child
      description: Child.
      kind: harness
      versions:
        - version: 1
          extends: {agent: base, version: 1}
          harness: opencodev1
          model_class: builder
"""
        )
        child = harness_config.entities.agents[1]
        version = child.versions[0]
        missing_config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: base
      name: Base
      description: Base.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
    - slug: child
      name: Child
      description: Child.
      kind: harness
      versions:
        - version: 1
          extends: {agent: base, version: 2}
          harness: opencodev1
          model_class: builder
"""
        )
        missing_child = missing_config.entities.agents[1]
        with pytest.raises(ApplyEntityResolutionError, match="not found in target org or apply config"):
            agent_apply._resolve_parent(
                missing_child,
                missing_child.versions[0],
                missing_config.entities,
                {KIND_AGENT: {}},
                for_execution=False,
                agent_blocked={},
            )
        wrong_node = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: base
      name: Base
      description: Base.
      kind: inline_llm
      versions:
        - version: 1
    - slug: child
      name: Child
      description: Child.
      kind: harness
      versions:
        - version: 1
          extends: {agent: base, version: 1}
"""
        )
        wrong_child = wrong_node.entities.agents[1]
        with pytest.raises(ApplyEntityResolutionError, match="has kind"):
            agent_apply._resolve_parent(
                wrong_child,
                wrong_child.versions[0],
                wrong_node.entities,
                {KIND_AGENT: {}},
                for_execution=False,
                agent_blocked={},
            )
        with pytest.raises(ApplyEntityResolutionError, match="blocked upstream"):
            agent_apply._resolve_parent(
                child,
                version,
                harness_config.entities,
                {KIND_AGENT: {}},
                for_execution=False,
                agent_blocked={"base": "broken"},
            )
        with pytest.raises(ApplyEntityResolutionError, match="not published upstream"):
            agent_apply._resolve_parent(
                child,
                version,
                harness_config.entities,
                {KIND_AGENT: {}},
                for_execution=True,
                agent_blocked={},
            )
        ordered_config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviewer.
      kind: harness
      versions:
        - version: 1
          extends: {agent: reviewer, version: 2}
          harness: opencodev1
          model_class: builder
        - version: 2
          harness: opencodev1
          model_class: builder
"""
        )
        reviewer = ordered_config.entities.agents[0]
        with pytest.raises(ApplyEntityResolutionError, match="cannot be created before"):
            agent_apply._resolve_parent(
                reviewer,
                reviewer.versions[0],
                ordered_config.entities,
                {KIND_AGENT: {}},
                for_execution=False,
                agent_blocked={},
            )

    def test_declared_snippet_and_execution_uncreated_branches(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.models import ApplyEntityResolutionError

        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base
      kind: role
      versions: [{version: 1, body: "Role.\\n"}]
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviewer.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
          snippets:
            - snippet: role-base
              version: 1
"""
        )
        agent = config.entities.agents[0]
        version = agent.versions[0]
        payload, view = agent_apply._resolve_snippets(
            version,
            config.entities,
            {KIND_SNIPPET: {}},
            for_execution=False,
            snippet_blocked=set(),
        )
        assert payload[0]["snippet_version_id"] is None
        assert view[0]["snippet_version_id"] == "declared:role-base:1"
        with pytest.raises(ApplyEntityResolutionError, match="was not created upstream"):
            agent_apply._resolve_snippets(
                version,
                config.entities,
                {KIND_SNIPPET: {}},
                for_execution=True,
                snippet_blocked=set(),
            )

    def test_resolve_mcp_by_id_and_allowed_tools(self) -> None:
        from farna.cli.apply import agent_apply

        version = AgentVersionEntity.model_validate({"version": 1, "mcp_servers": [{"mcp_server_id": _MCP_ID, "allowed_tools": ["b", "a"]}]})
        payload, view = agent_apply._resolve_mcp(
            version,
            {"mcp_servers": {"by_id": {_MCP_ID: _mcp_row()}, "by_name": {}, "error": None}},
        )
        assert payload[0]["mcp_server_id"] == _MCP_ID
        assert view[0]["allowed_tools"] == ["a", "b"]

    def test_ordered_agents_cycle_and_version_reference_errors(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.models import ApplyEntityResolutionError

        one = AgentEntity.model_validate(
            {
                "slug": "one",
                "name": "One",
                "description": "One.",
                "versions": [{"version": 1, "extends": {"agent": "two", "version": 1}}],
            }
        )
        two = AgentEntity.model_validate(
            {
                "slug": "two",
                "name": "Two",
                "description": "Two.",
                "versions": [{"version": 1, "extends": {"agent": "one", "version": 1}}],
            }
        )
        with pytest.raises(ApplyEntityResolutionError, match="cycle"):
            agent_apply.ordered_agent_entities([one, two])
        missing_backend = AgentVersionEntity.model_validate({"version": 1, "model_backend_id": _BACKEND_ID})
        assert "model_backend_id" in str(agent_apply._version_reference_ids(missing_backend, {KIND_BACKEND: {}, KIND_SCHEMA: {}}))
        missing_schema = AgentVersionEntity.model_validate({"version": 1, "input_schema_id": _SCHEMA_ID})
        assert "input_schema_id" in str(
            agent_apply._version_reference_ids(
                missing_schema,
                {KIND_BACKEND: {}, KIND_SCHEMA: {}},
            )
        )
        valid = AgentVersionEntity.model_validate({"version": 1, "model_backend_id": _BACKEND_ID, "input_schema_id": _SCHEMA_ID})
        assert (
            agent_apply._version_reference_ids(
                valid,
                {KIND_BACKEND: {"b": {"id": _BACKEND_ID}}, KIND_SCHEMA: {"s": {"id": _SCHEMA_ID}}},
            )
            is None
        )

    @respx.mock
    def test_create_identity_direct_errors(self) -> None:
        from farna.cli.apply import agent_apply

        inline_config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: inline
      name: Inline
      description: Inline.
      kind: inline_llm
      versions:
        - version: 1
          prompt_template: Prompt
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
"""
        )
        harness_config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: Marvin.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        )
        respx.post(f"{_BASE}/mcp/").respond(json=_envelope({}))
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(ValueError, match="cannot be created"):
                agent_apply._create_agent_identity(executor, inline_config.entities.agents[0])
            with pytest.raises(ValueError, match="returned no agent id"):
                agent_apply._create_agent_identity(executor, harness_config.entities.agents[0])

    def test_apply_version_direct_conflicts_and_archived(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.plan import KIND_AGENT as AGENT_KIND

        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviewer.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        )
        agent = config.entities.agents[0]
        version = agent.versions[0]
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            archived_view = agent_apply.normalise_live_version(_version_row(status="archived"), "harness")
            current_agent = {
                "id": _AGENT_ID,
                "slug": "reviewer",
                "name": "Reviewer",
                "description": "Reviewer.",
                "kind": "harness",
                "versions": {1: {"id": _VERSION_ID, "status": "archived", "version_no": 1, "view": archived_view}},
            }
            current_entities = {AGENT_KIND: {"reviewer": current_agent}}
            with pytest.raises(ValueError, match="archived"):
                agent_apply._apply_agent_version(executor, config.entities, agent, version, current_entities, current_agent)
            conflict_view = agent_apply.normalise_live_version(_version_row(status="published", model_class="old"), "harness")
            current_agent["versions"][1] = {"id": _VERSION_ID, "status": "published", "version_no": 1, "view": conflict_view}
            with pytest.raises(ValueError, match="immutable"):
                agent_apply._apply_agent_version(executor, config.entities, agent, version, current_entities, current_agent)

    def test_apply_agents_empty_and_skipped_unchanged_agent(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.plan import KIND_AGENT as AGENT_KIND

        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: first
      name: First
      description: First.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
    - slug: second
      name: Second
      description: Second.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        )
        first = config.entities.agents[0]
        view = agent_apply.normalise_live_version(_version_row(status="published"), "harness")
        current_agent = {
            "id": _AGENT_ID,
            "slug": "first",
            "name": "First",
            "description": "First.",
            "kind": "harness",
            "versions": {1: {"id": _VERSION_ID, "status": "published", "version_no": 1, "view": view}},
        }
        current_entities = {AGENT_KIND: {"first": current_agent}}
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            empty_report: dict = {"created": [], "updated": [], "unchanged": [], "blocked": [], "failed": []}
            agent_apply.apply_agents(executor, {KIND_AGENT: []}, config.entities, current_entities, empty_report)
            assert not empty_report["failed"]
            report: dict = {
                "created": [],
                "updated": [{"kind": KIND_AGENT, "name": "first"}],
                "unchanged": [{"kind": KIND_AGENT, "name": "second"}],
                "blocked": [],
                "failed": [],
            }
            agent_apply.apply_agents(
                executor,
                {KIND_AGENT: [("first", first)]},
                config.entities,
                current_entities,
                report,
            )
            assert not report["failed"]

    @respx.mock
    def test_version_reference_error_in_plan_branch(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        broken = config.replace("        - version: 1", f"        - version: 1\n          model_backend_id: {_PARAM_SCHEMA_ID}")
        report = _run(broken, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "model_backend_id" in blocked[0]["reason"]

    @respx.mock
    def test_pipeline_agent_refs_live_slug_and_name(self) -> None:
        _mock_core(
            agents=[{**_agent_row(slug="live-agent", name="Live Agent"), "slug": "live-agent", "name": "Live Agent"}],
            schemas=[],
            backends=[],
        )
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: live-agent
            position: {x: 0, y: 0}
          - id: 00000000-0000-0000-0000-0000000000a2
            node_type: agent
            agent: Live Agent
            position: {x: 10, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        assert any(entry["kind"] == KIND_PIPELINE and entry["name"] == "sample" for entry in report["created"])
        assert not report["blocked"]

    @respx.mock
    def test_pipeline_agent_version_preflight_rejection_covers_all_forms(self) -> None:
        _mock_core(agents=[_agent_row(agent_id=_PARENT_AGENT_ID, slug="live-agent", name="Live Agent")], schemas=[], backends=[])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: live-agent
            agent_version: 1
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert blocked
        assert "agent_version 1" in blocked[0]["reason"]
        assert "does not persist an exact agent version" in blocked[0]["reason"]

    @respx.mock
    def test_pipeline_declared_agent_blocked_upstream(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: broken
      name: Broken
      description: Broken.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: broken
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        pipeline_blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert pipeline_blocked
        assert "blocked upstream" in pipeline_blocked[0]["reason"]

    @respx.mock
    def test_pipeline_agent_version_inline_also_rejected(self) -> None:
        _mock_core(agents=[_agent_row(kind="inline_llm")], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: live-agent
            agent_version: 1
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert blocked
        assert "does not persist an exact agent version" in blocked[0]["reason"]

    @respx.mock
    def test_pipeline_node_profile_missing_and_fetch_error(self) -> None:
        _mock_core(schemas=[], backends=[])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/environment-profiles", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: sandbox_agent
            environment_profile_id: 00000000-0000-0000-0000-00000000dd01
            agent_prompt: Work
            agent_commands: ["echo hi"]
            template_id: opencode
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert blocked
        assert "does not resolve" in blocked[0]["reason"]

    @respx.mock
    def test_pipeline_node_profile_fetch_failure_blocks(self) -> None:
        _mock_core(schemas=[], backends=[])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/environment-profiles", params=_LIST_PARAMS).respond(status_code=500, json={"detail": "profiles down"})
        config = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: sandbox_agent
            environment_profile_id: 00000000-0000-0000-0000-00000000dd01
            agent_prompt: Work
            agent_commands: ["echo hi"]
            template_id: opencode
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_PIPELINE]
        assert blocked
        assert "cannot resolve node environment_profile_id" in blocked[0]["reason"]

    def test_resolve_node_profile_wrong_node_type(self) -> None:
        from types import SimpleNamespace

        from farna.cli.apply.pipeline_apply import resolve_node_environment_profiles

        class Node:
            node_type = "manual"
            environment_profile_id = uuid.UUID(_PROFILE_ID)
            id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")

        entity = SimpleNamespace(graph=SimpleNamespace(nodes=[Node()]))
        reason = resolve_node_environment_profiles(entity, {"environment_profiles": {_PROFILE_ID: {}}})
        assert "only allowed on sandbox_agent" in str(reason)

    @respx.mock
    def test_pipeline_live_version_by_name_and_slug_with_mcp_invalid_row(self) -> None:
        _mock_core(
            agents=[_agent_row(slug="live-agent", name="Live Agent")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            mcp_servers=[
                {"approval_status": "approved", "transport": "http", "tools_hash": _TOOLS_HASH},
                _mcp_row(),
            ],
        )
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviewer.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
          mcp_servers:
            - name: docs-mcp
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: live-agent
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        assert any(entry["kind"] == KIND_PIPELINE and entry["name"] == "sample" for entry in report["created"])
        assert any(entry["kind"] == KIND_AGENT and entry["name"] == "reviewer" for entry in report["created"])

    @respx.mock
    def test_direct_fetch_and_pagination_helpers(self) -> None:
        config = parse_apply_documents("api_version: farna.dev/v1\nentities: {}\n")
        respx.get(f"{_BASE}/api/v1/snippet-folders").respond(content=b"not-json")
        respx.get(f"{_BASE}/api/v1/snippets", params={"limit": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "next_cursor": "ignored", "has_more": True})
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            assert executor._fetch_snippets_bundle(config) == {"snippets": {}, "snippet_folders": {}, "snippet_folders_error": None}
            with pytest.raises(ApplyHttpError, match="invalid JSON"):
                executor._get_list("/snippet-folders")
            respx.get(f"{_BASE}/api/v1/snippet-folders").respond(json={"not": "list"})
            with pytest.raises(ApplyHttpError, match="non-list"):
                executor._get_list("/snippet-folders")
            assert not executor._get_cursor_paginated("/snippets")

    @respx.mock
    def test_cursor_paginated_two_pages(self) -> None:
        respx.get(f"{_BASE}/api/v1/snippets", params={"limit": str(PAGE_SIZE)}).mock(
            side_effect=[
                httpx.Response(200, json={"items": [{"id": "1"}], "next_cursor": "c1", "has_more": True}),
                httpx.Response(200, json={"items": [{"id": "2"}], "next_cursor": None, "has_more": False}),
            ]
        )
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            assert executor._get_cursor_paginated("/snippets") == [{"id": "1"}, {"id": "2"}]

    @respx.mock
    def test_snippet_folder_invalid_entries_are_ignored(self) -> None:
        _mock_schema_backend_lists([], [])
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        respx.get(f"{_BASE}/api/v1/snippet-folders").respond(json=["bad", {"bad": 1}, {"id": _SCHEMA_ID, "name": "Guides"}])
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base
      kind: role
      folder: Guides
      versions: [{version: 1, body: "Base.\\n"}]
"""
        report = _run(config, dry_run=True)
        assert not report["blocked"]
        assert any(entry["kind"] == "snippet" for entry in report["created"])


class TestFreshEyesFixes:
    @respx.mock
    def test_schema_versions_default_latest_are_idempotent(self) -> None:
        live_view = _version_row(
            status="published",
            input_schema_id=_SCHEMA_ID,
            input_schema_version="latest",
            output_schema_id=_SCHEMA_ID,
            output_schema_version="latest",
        )
        _mock_core(
            agents=[_agent_row()],
            agent_versions={_AGENT_ID: [live_view]},
            schemas=[_schema_row()],
            backends=[_backend_row()],
        )
        config = _base_agent_config(
            f"""        - version: 1
          harness: opencodev1
          model_class: builder
          input_schema_id: {_SCHEMA_ID}
          output_schema_id: {_SCHEMA_ID}
"""
        )
        report = _run(config, dry_run=True)
        assert _names(report, "unchanged") == ["reviewer"]
        assert not report["blocked"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_new_version_sends_resolved_latest_schema_versions(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=201, json=_agent_row())
        draft = _version_row(
            input_schema_id=_SCHEMA_ID,
            input_schema_version="latest",
            output_schema_id=_SCHEMA_ID,
            output_schema_version="latest",
        )
        version_post = respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        config = _base_agent_config(
            f"""        - version: 1
          harness: opencodev1
          model_class: builder
          input_schema_id: {_SCHEMA_ID}
          output_schema_id: {_SCHEMA_ID}
"""
        )
        report = _run(config, dry_run=False)
        assert not report["failed"]
        payload = json.loads(version_post.calls.last.request.content)
        assert payload["input_schema_version"] == "latest"
        assert payload["output_schema_version"] == "latest"

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_rest_create_401_falls_back_to_mcp_create(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=401, json={"detail": "invalid token"})
        respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"id": _AGENT_ID, "name": "Reviewer", "description": "Reviews."}))
        draft = _version_row()
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(json={**draft, "status": "published"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["reviewer"]
        assert not report["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_rest_create_500_is_not_masked_by_mcp_fallback(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=500, json={"detail": "server exploded"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "server exploded" in report["failed"][0]["error"]

    @respx.mock
    def test_mcp_fallback_rejects_unsupported_declared_identity_fields(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[])
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: No legacy fields.
      kind: harness
      schema_profile: verbatim
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "not supported by the MCP create_agent fallback" in report["failed"][0]["error"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_identity_metadata_update_401_reports_jwt_requirement(self) -> None:
        _mock_core(
            agents=[_agent_row(name="Old")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(status_code=401, json={"detail": "invalid token"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "requires a JWT" in report["failed"][0]["error"]

    def test_declared_inline_parent_cannot_be_published_by_apply(self) -> None:
        from farna.cli.apply import agent_apply
        from farna.cli.apply.models import ApplyEntityResolutionError

        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  agents:
    - slug: base
      name: Base
      description: Base.
      kind: inline_llm
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          prompt_template: Prompt
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
    - slug: child
      name: Child
      description: Child.
      kind: inline_llm
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          extends: {agent: base, version: 1}
          prompt_template: Prompt
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
"""
        )
        child = config.entities.agents[1]
        with pytest.raises(ApplyEntityResolutionError, match="cannot be published by apply"):
            agent_apply._resolve_parent(
                child,
                child.versions[0],
                config.entities,
                {KIND_AGENT: {}},
                for_execution=False,
                agent_blocked={},
            )

    @respx.mock
    def test_pipeline_references_new_declared_agent_by_name(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: Reviewer
      description: Reviewer.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: Reviewer
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=True)
        assert any(entry["kind"] == KIND_PIPELINE and entry["name"] == "sample" for entry in report["created"])
        assert not report["blocked"]

    @respx.mock
    def test_mcp_reference_matches_exported_bundle_id_and_skips_bad_uuid(self) -> None:
        bundle_id = f"mcp-{uuid.UUID(_MCP_ID).hex[:16]}"
        _mock_core(
            agents=[],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            mcp_servers=[
                {"id": "not-a-uuid", "name": "bad-row", "approval_status": "approved", "transport": "http", "tools_hash": _TOOLS_HASH},
                _mcp_row(),
            ],
        )
        config = _base_agent_config(
            f"""        - version: 1
          harness: opencodev1
          model_class: builder
          mcp_servers:
            - name: {bundle_id}
"""
        )
        report = _run(config, dry_run=True)
        assert any(entry["kind"] == KIND_AGENT and entry["name"] == "reviewer" for entry in report["created"])
        assert not report["blocked"]


class TestPrePRReviewMajorFixes:
    @respx.mock
    def test_mcp_fallback_refuses_prompt_always_visible(self) -> None:
        _mock_core(agents=[], schemas=[], backends=[])
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: Marvin.
      kind: harness
      prompt_always_visible: true
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "prompt_always_visible" in report["failed"][0]["error"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_identity_patch_non_auth_error_propagates(self) -> None:
        _mock_core(
            agents=[_agent_row(name="Old")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(status_code=500, json={"detail": "server exploded"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert report["failed"]
        assert "server exploded" in report["failed"][0]["error"]
        assert "requires a JWT" not in report["failed"][0]["error"]

    @respx.mock
    def test_declared_agent_name_colliding_with_another_slug(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: one
      name: two
      description: One.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
    - slug: two
      name: two
      description: Two.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
"""
        report = _run(config, dry_run=True)
        assert sorted(_names(report, "created")) == ["one", "two"]
        assert not report["blocked"]


class TestPrePRReviewRound2Fixes:
    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_inline_agent_creation_falls_back_to_mcp(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/api/v1/agents").respond(status_code=401, json={"detail": "jwt only"})
        mcp = respx.post(f"{_BASE}/mcp/").respond(json=_envelope({"id": _AGENT_ID, "name": "Inline", "description": "Inline agent."}))
        draft = _version_row(kind="inline_llm", harness=None, model_class=None, status="draft", prompt_template="Prompt", model_backend_id=_BACKEND_ID)
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=draft)
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: inline
      name: Inline
      description: Inline agent.
      kind: inline_llm
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          prompt_template: Prompt
          model_backend_id: 00000000-0000-0000-0000-00000000bb01
"""
        report = _run(config, dry_run=False)
        assert _names(report, "created") == ["inline"]
        assert not report["failed"]
        call = json.loads(mcp.calls.last.request.content)
        arguments = call["params"]["arguments"]
        assert arguments["kind"] == "inline_llm"
        assert arguments["prompt_template"] == "Prompt"
        assert arguments["model_backend_id"] == _BACKEND_ID
        assert arguments["input_schema_id"] == _SCHEMA_ID
        assert arguments["output_schema_id"] == _SCHEMA_ID

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_extends_inherited_identity_apply_then_plan_idempotent(self) -> None:
        base_id = "00000000-0000-0000-0000-000000010011"
        child_id = "00000000-0000-0000-0000-000000010012"
        base_version_id = "00000000-0000-0000-0000-000000020011"
        child_version_id = "00000000-0000-0000-0000-000000020012"
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/mcp/").mock(
            side_effect=[
                httpx.Response(200, json=_envelope({"id": base_id, "name": "Base", "description": "Base."})),
                httpx.Response(200, json=_envelope({"id": child_id, "name": "Child", "description": "Child."})),
            ]
        )
        base_draft = _version_row(version_id=base_version_id)
        child_draft = _version_row(version_id=child_version_id, parent_version_id=base_version_id)
        base_published = {**base_draft, "status": "published", "harness": "opencodev1", "model_class": "builder"}
        child_published = {**child_draft, "status": "published", "harness": "opencodev1", "model_class": "builder"}
        respx.post(f"{_BASE}/api/v1/agents/{base_id}/versions").respond(status_code=201, json=base_draft)
        respx.post(f"{_BASE}/api/v1/agents/{base_id}/versions/{base_version_id}/publish").respond(json=base_published)
        respx.post(f"{_BASE}/api/v1/agents/{child_id}/versions").respond(status_code=201, json=child_draft)
        respx.post(f"{_BASE}/api/v1/agents/{child_id}/versions/{child_version_id}/publish").respond(json=child_published)
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: base
      name: Base
      description: Base.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
    - slug: child
      name: Child
      description: Child.
      kind: harness
      versions:
        - version: 1
          extends: {agent: base, version: 1}
"""
        applied = _run(config, dry_run=False)
        assert sorted(_names(applied, "created")) == ["base", "child"]
        assert not applied["failed"]

        _mock_core(
            agents=[
                _agent_row(agent_id=base_id, slug="base", name="Base", description="Base."),
                _agent_row(agent_id=child_id, slug="child", name="Child", description="Child."),
            ],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={base_id: [base_published], child_id: [child_published]},
        )
        planned = _run(config, dry_run=True)
        assert sorted(_names(planned, "unchanged")) == ["base", "child"]
        assert not planned["blocked"]
        assert not planned["failed"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_farna_extends_inherited_model_apply_then_plan_idempotent(self, tmp_path: Path) -> None:
        from farna.cli.apply.farna_io import build_apply_config_from_farna

        base_id = "00000000-0000-0000-0000-000000010021"
        child_id = "00000000-0000-0000-0000-000000010022"
        base_version_id = "00000000-0000-0000-0000-000000020021"
        child_version_id = "00000000-0000-0000-0000-000000020022"
        root = tmp_path / ".farna"
        (root / "personas").mkdir(parents=True)
        (root / "config.jsonc").write_text(
            json.dumps({"schemaVersion": 1, "targets": {"opencodev1": {"active": "base"}}, "models": {"builder": {"opencodev1": "gpt-test"}}}),
            encoding="utf-8",
        )
        (root / "personas" / "base.yaml").write_text("kind: persona\nid: base\ndisplayName: Base\npurpose: Base.\nmodel: builder\n", encoding="utf-8")
        (root / "personas" / "child.yaml").write_text("kind: persona\nid: child\ndisplayName: Child\npurpose: Child.\nextends: base\n", encoding="utf-8")
        config = build_apply_config_from_farna(root)
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.post(f"{_BASE}/mcp/").mock(
            side_effect=[
                httpx.Response(200, json=_envelope({"id": base_id, "name": "Base", "description": "Base."})),
                httpx.Response(200, json=_envelope({"id": child_id, "name": "Child", "description": "Child."})),
            ]
        )
        base_draft = _version_row(version_id=base_version_id)
        child_draft = _version_row(version_id=child_version_id, parent_version_id=base_version_id)
        base_published = {**base_draft, "status": "published", "harness": "opencodev1", "model_class": "builder"}
        child_published = {**child_draft, "status": "published", "harness": "opencodev1", "model_class": "builder"}
        respx.post(f"{_BASE}/api/v1/agents/{base_id}/versions").respond(status_code=201, json=base_draft)
        respx.post(f"{_BASE}/api/v1/agents/{base_id}/versions/{base_version_id}/publish").respond(json=base_published)
        respx.post(f"{_BASE}/api/v1/agents/{child_id}/versions").respond(status_code=201, json=child_draft)
        respx.post(f"{_BASE}/api/v1/agents/{child_id}/versions/{child_version_id}/publish").respond(json=child_published)

        applied = _run_config(config, dry_run=False)
        assert sorted(_names(applied, "created")) == ["base", "child"]
        assert not applied["failed"]

        _mock_core(
            agents=[
                _agent_row(agent_id=base_id, slug="base", name="Base", description="Base."),
                _agent_row(agent_id=child_id, slug="child", name="Child", description="Child."),
            ],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={base_id: [base_published], child_id: [child_published]},
        )
        planned = _run_config(config, dry_run=True)
        assert sorted(_names(planned, "unchanged")) == ["base", "child"]
        assert not planned["blocked"]
        assert not planned["failed"]


class TestPrePRReviewRound3Fixes:
    @respx.mock
    def test_mcp_fallback_rejects_derived_version_identity_fields(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        config = f"""
api_version: farna.dev/v1
entities:
  agents:
    - slug: marvin
      name: Marvin
      description: Marvin.
      kind: harness
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
          schema_profile: runtime-sdk
          token_budget: 500
          input_schema_id: {_SCHEMA_ID}
          input_schema_version: v1
          output_schema_id: {_SCHEMA_ID}
          output_schema_version: v2
"""
        report = _run(config, dry_run=False)
        assert report["failed"]
        error = report["failed"][0]["error"]
        for field in ("schema_profile", "token_budget", "input_schema_version", "output_schema_version"):
            assert field in error
        assert "not supported by the MCP create_agent fallback" in error

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_rename_updates_name_map_for_pipeline_reference(self) -> None:
        _mock_core(
            agents=[_agent_row(name="Old")],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        patch_agent = respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(json=_agent_row(name="New"))
        respx.post(f"{_BASE}/api/v1/pipelines").respond(status_code=201, json={"id": "00000000-0000-0000-0000-000000000999"})
        patch_pipeline = respx.patch(f"{_BASE}/api/v1/pipelines/00000000-0000-0000-0000-000000000999").respond(json={"id": "00000000-0000-0000-0000-000000000999"})
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: reviewer
      name: New
      description: Reviews changes.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: New
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=False)
        assert patch_agent.called
        assert [entry["name"] for entry in report["created"] if entry["kind"] == KIND_PIPELINE] == ["sample"]
        assert not report["failed"]
        payload = json.loads(patch_pipeline.calls.last.request.content)
        assert payload["graph_json"]["nodes"][0]["agent_id"] == _AGENT_ID

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_failed_created_agent_not_resolvable_by_pipeline(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.post(f"{_BASE}/api/v1/agents").respond(
            status_code=201,
            json=_agent_row(agent_id=_AGENT_ID, slug="broken", name="Broken Agent", description="Broken."),
        )
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions").respond(status_code=201, json=_version_row(status="draft"))
        respx.post(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}/publish").respond(
            status_code=500,
            json={"detail": "publish exploded"},
        )
        config = """
api_version: farna.dev/v1
entities:
  agents:
    - slug: broken
      name: Broken Agent
      description: Broken.
      kind: harness
      prompt_template: Prompt
      model_backend_id: 00000000-0000-0000-0000-00000000bb01
      input_schema_id: 00000000-0000-0000-0000-00000000aa01
      output_schema_id: 00000000-0000-0000-0000-00000000aa01
      versions:
        - version: 1
          harness: opencodev1
          model_class: builder
  pipelines:
    - name: sample
      description: Sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: Broken Agent
            position: {x: 0, y: 0}
        edges: []
"""
        report = _run(config, dry_run=False)
        assert any(entry["kind"] == KIND_AGENT for entry in report["failed"])
        pipeline_failures = [entry for entry in report["failed"] if entry["kind"] == KIND_PIPELINE]
        assert pipeline_failures
        assert "not found in target org" in pipeline_failures[0]["error"]

    @respx.mock
    def test_harness_version_without_effective_identity_blocked_before_create(self) -> None:
        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        missing_harness = _base_agent_config("        - version: 1")
        report = _run(missing_harness, dry_run=False)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_AGENT]
        assert blocked
        assert "must resolve a supported harness target" in blocked[0]["reason"]
        assert not report["failed"]

        missing_model = _base_agent_config("        - version: 1\n          harness: opencodev1")
        model_report = _run(missing_model, dry_run=False)
        model_blocked = [entry for entry in model_report["blocked"] if entry["kind"] == KIND_AGENT]
        assert model_blocked
        assert "must resolve a model class" in model_blocked[0]["reason"]
        assert not model_report["failed"]


class TestPrePRReviewRound4Fixes:
    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_metadata_patch_includes_required_current_fields(self) -> None:
        row = _agent_row(name="Old")
        template_id = "00000000-0000-0000-0000-00000000f001"
        row["template_id"] = template_id
        row["required_environment_capabilities"] = ["harness:opencodev1"]
        _mock_core(
            agents=[row],
            schemas=[_schema_row()],
            backends=[_backend_row()],
            agent_versions={_AGENT_ID: [_version_row(status="published")]},
        )
        patch = respx.patch(f"{_BASE}/api/v1/agents/{_AGENT_ID}").respond(json={**row, "name": "Reviewer"})
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder")
        report = _run(config, dry_run=False)
        assert not report["failed"]
        payload = json.loads(patch.calls.last.request.content)
        assert payload["name"] == "Reviewer"
        assert payload["required_environment_capabilities"] == ["harness:opencodev1"]
        assert payload["template_id"] == template_id

    @respx.mock
    def test_parameter_schema_validation_reads_second_page_past_100(self) -> None:
        rows = [{"id": str(uuid.uuid4()), "name": f"ps-{index}"} for index in range(125)]
        target_id = rows[120]["id"]
        seen_pages: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            page = int(request.url.params.get("page", "1"))
            size = int(request.url.params.get("page_size", str(PAGE_SIZE)))
            seen_pages.append(page)
            batch = rows[(page - 1) * size : page * size]
            return httpx.Response(200, json={"items": batch, "total": len(rows), "page": page, "page_size": size})

        _mock_core(agents=[], schemas=[_schema_row()], backends=[_backend_row()])
        respx.get(f"{_BASE}/api/v1/parameter-schemas").mock(side_effect=handler)
        config = _base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder").replace("      versions:", f"      parameter_schema_id: {target_id}\n      versions:")
        report = _run(config, dry_run=True)
        assert any(entry["kind"] == KIND_AGENT and entry["name"] == "reviewer" for entry in report["created"])
        assert not report["blocked"]
        assert seen_pages == [1, 2]


class TestRemoveCreatedAgentState:
    def test_rolls_back_target_entries_and_preserves_other_agents(self) -> None:
        config = parse_apply_documents(_base_agent_config("        - version: 1\n          harness: opencodev1\n          model_class: builder"))
        agent = config.entities.agents[0]
        current_agents = {
            agent.slug: {"id": _AGENT_ID, "slug": agent.slug},
            "other": {"id": _PARENT_AGENT_ID, "slug": "other"},
        }
        current_entities = {
            "agents": {agent.name: _AGENT_ID, "Other Agent": _PARENT_AGENT_ID, "Alias": _AGENT_ID},
            "agent_slugs": {agent.slug: _AGENT_ID, "other": _PARENT_AGENT_ID},
            "agent_slug_by_id": {_AGENT_ID: agent.slug, _PARENT_AGENT_ID: "other"},
            "agent_versions": {_AGENT_ID: {"1": {"id": _VERSION_ID}}, _PARENT_AGENT_ID: {"1": {"id": _PARENT_VERSION_ID}}},
        }
        agent_apply._remove_created_agent_state(current_entities, current_agents, agent, _AGENT_ID)
        assert agent.slug not in current_agents
        assert current_agents == {"other": {"id": _PARENT_AGENT_ID, "slug": "other"}}
        assert current_entities["agents"] == {"Other Agent": _PARENT_AGENT_ID}
        assert current_entities["agent_slugs"] == {"other": _PARENT_AGENT_ID}
        assert current_entities["agent_slug_by_id"] == {_PARENT_AGENT_ID: "other"}
        assert current_entities["agent_versions"] == {_PARENT_AGENT_ID: {"1": {"id": _PARENT_VERSION_ID}}}
