"""Unit tests for ``.farna`` export/import and its CLI commands (FAR-3524)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import click
import httpx
import pytest
from click.testing import CliRunner

from farna.api.routes.agent_versions import AgentVersionPreviewResponse
from farna.cli.apply import farna_io, register_apply
from farna.cli.apply.executor import ApplyExecutor
from farna.cli.apply.farna_io import (
    EXPORT_MANIFEST_NAME,
    FarnaIOError,
    build_apply_config_from_farna,
    export_agent_tree,
    parse_jsonc,
    render_export_manifest,
    validate_export_files,
    validate_safe_relative_path,
    write_farna_export,
)
from farna.core.agent_composition import AgentIdentity, AgentVersionInput, McpOperation, McpServerInput
from farna.core.agent_resolution import resolve_agent_version
from farna.settings import get_settings
from tests.unit.cli._http_mock import respx
from tests.unit.cli.test_apply_executor import PAGE_SIZE

_BASE = "https://api.test"
_GOLDEN = Path(__file__).resolve().parent / "golden" / "farna_export_manifest.golden.json"
_AGENT_ID = "00000000-0000-0000-0000-000000000111"
_AGENT_VERSION_ID = "00000000-0000-0000-0000-000000000222"
_DIGEST = "a" * 64
_MCP_TOOLS_HASH = "b" * 64

_CONFIG_JSONC = (
    json.dumps(
        {"schemaVersion": 1, "targets": {"opencodev1": {"active": "reviewer"}}, "models": {"builder": {"opencodev1": "gpt-test"}}},
        indent=2,
    )
    + "\n"
)
_PERSONA_YAML = """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews changes.
model: builder
resources:
  - rule/role-base
  - guidance/guide
  - permission/reviewer-tools
  - mcp/docs-mcp
  - skill/review-skill
"""
_RULE_MD = "---\nkind: rule\nid: role-base\ndisplayName: Base role\n---\n\nRole body.\n"
_GUIDANCE_MD = '---\nkind: guidance\nid: guide\ndisplayName: Guide\nload: scoped\nemit: router\nscope: ["backend/**"]\n---\n\nGuidance body.\n'
_PERMISSION_JSONC = json.dumps({"kind": "permission", "id": "reviewer-tools", "tools": {"read": "allow", "shell": "deny"}}) + "\n"
_MCP_JSONC = json.dumps({"kind": "mcp", "id": "docs-mcp", "server": {"type": "http", "url": "https://mcp.example.test", "headers": {"Authorization": {"fromEnv": "MCP_TOKEN"}}}}) + "\n"
_SKILL_MD = "---\nname: review-skill\n---\n\nUse the skill.\n"


def _export_payload() -> dict[str, Any]:
    return {
        "agent_id": _AGENT_ID,
        "agent_version_id": _AGENT_VERSION_ID,
        "version_no": 1,
        "format": "farna",
        "bundle_digest": _DIGEST,
        "mcp_tools_hashes": {"docs-mcp": _MCP_TOOLS_HASH},
        "files": [
            {"path": "config.jsonc", "content": _CONFIG_JSONC},
            {"path": "personas/reviewer.yaml", "content": _PERSONA_YAML},
            {"path": "resources/rules/role-base.md", "content": _RULE_MD},
            {"path": "resources/guidance/guide.md", "content": _GUIDANCE_MD},
            {"path": "resources/permissions/reviewer-tools.jsonc", "content": _PERMISSION_JSONC},
            {"path": "resources/mcp/docs-mcp.jsonc", "content": _MCP_JSONC},
            {"path": "resources/skills/review-skill/SKILL.md", "content": _SKILL_MD},
        ],
    }


def _preview_payload(resolved_json: dict[str, Any]) -> dict[str, Any]:
    return AgentVersionPreviewResponse(
        resolved_json=resolved_json,
        resolved_digest=_DIGEST,
        bundle_digest=_DIGEST,
        provenance={},
    ).model_dump(mode="json")


def _resolved_json_with_mcp() -> dict[str, Any]:
    version = AgentVersionInput(
        id=_AGENT_VERSION_ID,
        agent_id=_AGENT_ID,
        organisation_id="org-1",
        version_no=1,
        status="published",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        mcp_servers=(
            McpOperation(
                mode="include",
                mcp_server_id="mcp-docs",
                server=McpServerInput(
                    mcp_server_id="mcp-docs",
                    bundle_id="docs-mcp",
                    transport="http",
                    approval_status="approved",
                    observed_tools_hash=_MCP_TOOLS_HASH,
                    endpoint="https://mcp.example.test",
                ),
                tools_hash=_MCP_TOOLS_HASH,
            ),
        ),
    )
    identity = AgentIdentity(
        agent_id=_AGENT_ID,
        agent_version_id=_AGENT_VERSION_ID,
        persona_id="reviewer",
        display_name="Reviewer",
        purpose="Reviews changes.",
    )
    return resolve_agent_version(version, {}, snippets={}, identity=identity, resolved_model_id="gpt-test").resolved_json


def _write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _tree_files() -> dict[str, str]:
    return {
        "config.jsonc": _CONFIG_JSONC,
        "export-manifest.json": json.dumps({"schemaVersion": 1, "format": "farna", "mcp_tools_hashes": {"docs-mcp": _MCP_TOOLS_HASH}}, sort_keys=True) + "\n",
        "personas/reviewer.yaml": _PERSONA_YAML,
        "resources/rules/role-base.md": _RULE_MD,
        "resources/guidance/guide.md": _GUIDANCE_MD,
        "resources/permissions/reviewer-tools.jsonc": _PERMISSION_JSONC,
        "resources/mcp/docs-mcp.jsonc": _MCP_JSONC,
        "resources/skills/review-skill/SKILL.md": _SKILL_MD,
        "resources/skills/review-skill/helper.txt": "help\n",
    }


class TestJsoncAndPaths:
    def test_parse_jsonc_handles_comments_trailing_and_strings(self) -> None:
        text = """{
          // line comment
          "a": "http://example.test/*not-comment*/",
          "b": [1, 2,],
          /* block */
          "c": {"d": true},
        }"""
        assert parse_jsonc(text, path="config.jsonc") == {"a": "http://example.test/*not-comment*/", "b": [1, 2], "c": {"d": True}}
        assert parse_jsonc('{"x": 1}', path="config.jsonc") == {"x": 1}

    def test_parse_jsonc_errors(self) -> None:
        with pytest.raises(FarnaIOError, match="unterminated block"):
            parse_jsonc("{ /* nope", path="config.jsonc")
        with pytest.raises(FarnaIOError, match="invalid JSONC"):
            parse_jsonc("{bad", path="config.jsonc")

    @pytest.mark.parametrize(
        ("path", "message"),
        [
            ("", "bounded non-empty"),
            ("a" * 600, "bounded non-empty"),
            ("a\\b", "relative POSIX"),
            ("/abs", "relative POSIX"),
            ("C:/x", "relative POSIX"),
            ("a\x00b", "control"),
            ("./a", "normalised"),
            ("a/../b", "normalised"),
            (".hidden/x", "unsafe segment"),
        ],
        ids=["empty", "too-long", "backslash", "absolute", "drive", "control", "dot-prefix", "traversal", "hidden"],
    )
    def test_unsafe_paths_rejected(self, path: str, message: str) -> None:
        with pytest.raises(FarnaIOError, match=message):
            validate_safe_relative_path(path)

    def test_safe_path_returned(self) -> None:
        assert validate_safe_relative_path("resources/rules/a.md") == "resources/rules/a.md"


class TestExportValidationAndWrite:
    def test_validate_export_files_success(self) -> None:
        files = validate_export_files(_export_payload())
        assert set(files) == {entry["path"] for entry in _export_payload()["files"]}

    def test_validate_export_files_rejects_bad_payloads(self) -> None:
        with pytest.raises(FarnaIOError, match="must be an object"):
            validate_export_files([])  # type: ignore[arg-type]
        with pytest.raises(FarnaIOError, match="format"):
            validate_export_files({**_export_payload(), "format": "json"})
        with pytest.raises(FarnaIOError, match="carries no files"):
            validate_export_files({**_export_payload(), "files": []})
        with pytest.raises(FarnaIOError, match="entry must be an object"):
            validate_export_files({**_export_payload(), "files": ["bad"]})

    def test_validate_export_files_rejects_bad_entries(self) -> None:
        payload = _export_payload()
        bad_path = {**payload, "files": [{"path": "../evil", "content": "x"}]}
        with pytest.raises(FarnaIOError, match="unsafe segment"):
            validate_export_files(bad_path)
        duplicate = {
            **payload,
            "files": [
                {"path": "resources/skills/x/Skill.md", "content": "x"},
                {"path": "resources/skills/x/skill.md", "content": "y"},
            ],
        }
        with pytest.raises(FarnaIOError, match="case-colliding"):
            validate_export_files(duplicate)
        non_string = {**payload, "files": [{"path": "resources/rules/a.md", "content": 1}]}
        with pytest.raises(FarnaIOError, match="content must be a string"):
            validate_export_files(non_string)
        nul = {**payload, "files": [{"path": "resources/rules/a.md", "content": "x\x00y"}]}
        with pytest.raises(FarnaIOError, match="NUL or BOM"):
            validate_export_files(nul)
        bom = {**payload, "files": [{"path": "resources/rules/a.md", "content": "\ufeffx"}]}
        with pytest.raises(FarnaIOError, match="NUL or BOM"):
            validate_export_files(bom)
        surrogate = {**payload, "files": [{"path": "resources/rules/a.md", "content": "\ud800"}]}
        with pytest.raises(FarnaIOError, match="valid UTF-8"):
            validate_export_files(surrogate)
        secret_ref = {**payload, "files": [{"path": "resources/rules/a.md", "content": "value secretref://KEY"}]}
        with pytest.raises(FarnaIOError, match="refusing secret reference"):
            validate_export_files(secret_ref)
        literal = {**payload, "files": [{"path": "resources/rules/a.md", "content": "token ghp_00112233445566778899aabbccddeeff00112233"}]}
        with pytest.raises(FarnaIOError, match="refusing secret reference"):
            validate_export_files(literal)

    def test_manifest_matches_golden(self) -> None:
        assert render_export_manifest(_export_payload()) == _GOLDEN.read_text(encoding="utf-8")

    def test_manifest_requires_fields(self) -> None:
        payload = _export_payload()
        payload["agent_id"] = ""
        with pytest.raises(FarnaIOError, match="agent_id"):
            render_export_manifest(payload)
        payload = _export_payload()
        payload["version_no"] = "bad"
        with pytest.raises(ValueError, match="invalid literal"):
            render_export_manifest(payload)

    def test_write_tree_and_manifest(self, tmp_path: Path) -> None:
        output = tmp_path / "exported"
        written = write_farna_export(output, _export_payload())
        assert EXPORT_MANIFEST_NAME in written
        assert (output / "config.jsonc").read_text(encoding="utf-8") == _CONFIG_JSONC
        assert (output / "personas" / "reviewer.yaml").read_text(encoding="utf-8") == _PERSONA_YAML
        assert (output / EXPORT_MANIFEST_NAME).read_text(encoding="utf-8") == render_export_manifest(_export_payload())

    def test_write_rejects_unsafe_targets(self, tmp_path: Path) -> None:
        output_file = tmp_path / "file"
        output_file.write_text("x", encoding="utf-8")
        with pytest.raises(FarnaIOError, match="not a directory"):
            write_farna_export(output_file, _export_payload())

        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real_dir)
        with pytest.raises(FarnaIOError, match="into symlink"):
            write_farna_export(link, _export_payload())

        output = tmp_path / "out"
        output.mkdir()
        (output / "config.jsonc").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(FarnaIOError, match="through symlink"):
            write_farna_export(output, _export_payload())

        output2 = tmp_path / "out2"
        output2.mkdir()
        (output2 / "personas").mkdir()
        (output2 / "personas" / "reviewer.yaml").mkdir()
        with pytest.raises(FarnaIOError, match="is a directory"):
            write_farna_export(output2, _export_payload())

        output3 = tmp_path / "out3"
        output3.mkdir()
        (output3 / "personas").write_text("not dir", encoding="utf-8")
        with pytest.raises(FarnaIOError, match="not a directory"):
            write_farna_export(output3, _export_payload())

        existing = tmp_path / "out4"
        existing.mkdir()
        (existing / "config.jsonc").write_text("old", encoding="utf-8")
        with pytest.raises(FarnaIOError, match="refusing to overwrite existing export file"):
            write_farna_export(existing, _export_payload())
        assert not (existing / "personas").exists()

    @respx.mock
    def test_export_agent_tree_from_api(self, tmp_path: Path) -> None:
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer", "name": "Reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        export_route = respx.get(
            f"{_BASE}/api/v1/agents/{_AGENT_ID}/export",
            params={"format": "farna", "version": "1"},
        ).respond(json=_export_payload())
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json=_preview_payload({"mcpServers": [{"bundleId": "docs-mcp", "toolsHash": _MCP_TOOLS_HASH}]}))
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            written = export_agent_tree(executor, slug="reviewer", version="1", output_dir=tmp_path)
        assert export_route.called
        assert "config.jsonc" in written
        manifest = json.loads((tmp_path / EXPORT_MANIFEST_NAME).read_text(encoding="utf-8"))
        assert manifest["mcp_tools_hashes"] == {"docs-mcp": _MCP_TOOLS_HASH}

    @respx.mock
    def test_export_agent_tree_consumes_real_preview_contract(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        registry = tmp_path / "model-management.json"
        registry.write_text(json.dumps({"classes": {"builder": {"model": "gpt-test"}}}), encoding="utf-8")
        monkeypatch.setattr(get_settings(), "model_class_registry_path", str(registry))
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=_export_payload())
        preview_route = respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json=_preview_payload(_resolved_json_with_mcp()))
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path)
        assert preview_route.called
        manifest = json.loads((tmp_path / EXPORT_MANIFEST_NAME).read_text(encoding="utf-8"))
        assert manifest["mcp_tools_hashes"] == {"docs-mcp": _MCP_TOOLS_HASH}

    @respx.mock
    def test_export_agent_tree_errors(self, tmp_path: Path) -> None:
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match="not found"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path)
            respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(
                json={
                    "items": [{"id": "1", "slug": "reviewer"}, {"id": "2", "slug": "reviewer"}],
                    "total": 2,
                    "page": 1,
                    "page_size": PAGE_SIZE,
                }
            )
            with pytest.raises(FarnaIOError, match="ambiguous"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path)


class TestImportMapping:
    def test_round_trip_golden_export_tree(self, tmp_path: Path) -> None:
        write_farna_export(tmp_path, _export_payload())
        config = build_apply_config_from_farna(tmp_path)
        assert [snippet.slug for snippet in config.entities.snippets] == ["role-base", "guide"]
        assert len(config.entities.agents) == 1
        agent = config.entities.agents[0]
        assert agent.slug == "reviewer"
        assert agent.kind == "harness"
        version = agent.versions[0]
        assert version.harness == "opencodev1"
        assert version.model_class == "builder"
        assert [ref.snippet for ref in version.snippets] == ["role-base", "guide"]
        assert version.permissions == {"read": "allow", "shell": "deny"}
        assert version.mcp_servers[0].name == "docs-mcp"
        assert version.mcp_servers[0].tools_hash == _MCP_TOOLS_HASH
        assert {file.path for file in version.files} == {"skill/review-skill/SKILL.md"}

    def test_import_extends_and_permission_merge(self, tmp_path: Path) -> None:
        files = _tree_files()
        files["personas/base.yaml"] = """kind: persona
id: base
displayName: Base
purpose: Base agent.
model: builder
resources:
  - rule/role-base
  - permission/reviewer-tools
"""
        files["resources/permissions/extra.jsonc"] = json.dumps({"kind": "permission", "id": "extra", "tools": {"read": "deny", "write": "ask"}})
        files["personas/child.yaml"] = """kind: persona
id: child
displayName: Child
purpose: Child agent.
extends: base
resources:
  - permission/extra
"""
        _write_files(tmp_path, files)
        config = build_apply_config_from_farna(tmp_path)
        agents = {agent.slug: agent for agent in config.entities.agents}
        base = agents["base"]
        child = agents["child"]
        assert base.versions[0].model_class == "builder"
        assert child.versions[0].model_class is None
        assert child.versions[0].extends is not None
        assert child.versions[0].extends.agent == "base"
        assert child.versions[0].permissions == {"read": "deny", "write": "ask"}
        assert not child.versions[0].snippets

    def test_import_skill_and_guidance_normalised(self, tmp_path: Path) -> None:
        _write_files(tmp_path, _tree_files())
        config = build_apply_config_from_farna(tmp_path)
        guidance = next(snippet for snippet in config.entities.snippets if snippet.slug == "guide")
        assert guidance.kind == "guidance"
        assert guidance.versions[0].config_json["load"] == "scoped"

    def test_import_missing_files_and_config_errors(self, tmp_path: Path) -> None:
        def tree(name: str, files: dict[str, str]) -> Path:
            root = tmp_path / name
            root.mkdir()
            _write_files(root, files)
            return root

        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(FarnaIOError, match="contains no files"):
            build_apply_config_from_farna(empty)
        with pytest.raises(FarnaIOError, match=r"config\.jsonc: missing"):
            build_apply_config_from_farna(tree("c1", {"personas/reviewer.yaml": _PERSONA_YAML}))
        with pytest.raises(FarnaIOError, match="config must be an object"):
            build_apply_config_from_farna(tree("c2", {"config.jsonc": "[]"}))
        with pytest.raises(FarnaIOError, match="schemaVersion must be 1"):
            build_apply_config_from_farna(tree("c3", {"config.jsonc": '{"schemaVersion": 2}'}))
        with pytest.raises(FarnaIOError, match="exactly one harness target"):
            build_apply_config_from_farna(tree("c4", {"config.jsonc": '{"schemaVersion": 1, "targets": {}}'}))
        with pytest.raises(FarnaIOError, match="harness target"):
            build_apply_config_from_farna(tree("c5", {"config.jsonc": '{"schemaVersion": 1, "targets": {"bogus": {}}}'}))
        with pytest.raises(FarnaIOError, match="models must be an object"):
            build_apply_config_from_farna(tree("c6", {"config.jsonc": '{"schemaVersion": 1, "targets": {"opencodev1": {}}, "models": []}'}))
        with pytest.raises(FarnaIOError, match="each model class"):
            build_apply_config_from_farna(tree("c7", {"config.jsonc": '{"schemaVersion": 1, "targets": {"opencodev1": {}}, "models": {"builder": "bad"}}', "personas/reviewer.yaml": _PERSONA_YAML}))
        with pytest.raises(FarnaIOError, match="no personas"):
            build_apply_config_from_farna(tree("c8", {"config.jsonc": '{"schemaVersion": 1, "targets": {"opencodev1": {}}}'}))
        with pytest.raises(FarnaIOError, match="unsupported root file"):
            build_apply_config_from_farna(tree("c9", {"config.jsonc": _CONFIG_JSONC, "notes.md": "hi"}))

    def test_import_persona_errors(self, tmp_path: Path) -> None:
        base = {"config.jsonc": _CONFIG_JSONC}
        cases = {
            "bad-yaml.yaml": "kind: [unclosed",
            "not-mapping.yaml": "- item\n",
            "unknown-field.yaml": "kind: persona\nid: reviewer\ndisplayName: R\npurpose: P\nmode: primary\n",
            "bad-kind.yaml": "kind: agent\nid: reviewer\ndisplayName: R\npurpose: P\n",
            "id-mismatch.yaml": "kind: persona\nid: other\ndisplayName: R\npurpose: P\n",
            "missing-name.yaml": "kind: persona\nid: reviewer\npurpose: P\n",
            "missing-purpose.yaml": "kind: persona\nid: reviewer\ndisplayName: R\n",
            "bad-model.yaml": "kind: persona\nid: reviewer\ndisplayName: R\npurpose: P\nmodel: [1]\n",
            "bad-extends.yaml": "kind: persona\nid: reviewer\ndisplayName: R\npurpose: P\nextends: [1]\n",
            "bad-resources.yaml": "kind: persona\nid: reviewer\ndisplayName: R\npurpose: P\nresources: bad\n",
            "nested.yaml/outside.yaml": _PERSONA_YAML,
            "bad.txt": "hello",
        }
        for filename, content in cases.items():
            tree = tmp_path / filename.replace("/", "_").replace(".", "_")
            files = dict(base)
            files[f"personas/{filename}"] = content
            _write_files(tree, files)
            with pytest.raises(FarnaIOError):
                build_apply_config_from_farna(tree)

    def test_import_resource_errors(self, tmp_path: Path) -> None:
        base = {
            "config.jsonc": _CONFIG_JSONC,
            "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources: []
""",
        }
        checks = [
            ({"resources/commands/run.md": "x"}, "unsupported resource kind"),
            ({"resources/rules/sub/x.md": "x"}, "must be one file per resource"),
            ({"resources/rules/rule-base.txt": "x"}, "must be Markdown"),
            ({"resources/rules/rule-base.md": "no frontmatter"}, "missing YAML frontmatter"),
            ({"resources/rules/rule-base.md": "---\nkind: rule\nid: rule-base\nbody"}, "unterminated YAML frontmatter"),
            ({"resources/rules/rule-base.md": "---\nkind: rule\nid: rule-base\nunknown: x\n---\nbody"}, "unsupported rule frontmatter"),
            ({"resources/rules/role-base.md": "---\nkind: guidance\nid: role-base\n---\nbody"}, "frontmatter kind"),
            ({"resources/rules/role-base.md": "---\nkind: rule\nid: other\n---\nbody"}, "frontmatter id"),
            ({"resources/rules/role-base.md": "---\nkind: rule\nid: role-base\ndisplayName: [1]\n---\nbody"}, "displayName"),
            ({"resources/guidance/guide.md": "---\nkind: guidance\nid: guide\nunknown: x\n---\nbody"}, "unsupported guidance frontmatter"),
            ({"resources/guidance/guide.md": "---\nkind: guidance\nid: guide\ndisplayName: [1]\n---\nbody"}, "displayName"),
            ({"resources/permissions/p.jsonc": "bad jsonc"}, "invalid JSONC"),
            ({"resources/permissions/p.jsonc": "[]"}, "resource must be a JSON object"),
            ({"resources/permissions/p.jsonc": '{"kind":"rule","id":"p","tools":{}}'}, "kind must be"),
            ({"resources/permissions/p.jsonc": '{"kind":"permission","id":"other","tools":{}}'}, "id must match"),
            ({"resources/permissions/p.jsonc": '{"kind":"permission","id":"p","tools":{},"patterns":{}}'}, "unsupported permission field"),
            ({"resources/permissions/p.jsonc": '{"kind":"permission","id":"p","tools":[]}'}, "tools must be a string mapping"),
            ({"resources/permissions/p.jsonc": '{"kind":"permission","id":"p","tools":{"unknown":"allow"}}'}, "permission key"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"http","url":"https://x","headers":{"a":"literal"}}}'}, "fromEnv"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio"}}'}, "requires a command"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"x","args":["ok"],"env":{"A":{"fromEnv":"bad-name"}}}}'}, "fromEnv must be"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"x","headers":{}}}'}, "cannot declare headers"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"http","url":"https://x","env":{}}}'}, "cannot declare env"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"sse"}}'}, "unsupported MCP transport"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"token ghp_00112233445566778899aabbccddeeff00112233"}}'}, "credential-shaped"),
            ({"resources/skills/s/other.md": "x"}, "must include SKILL.md"),
            ({"resources/skills/s/SKILL.md": _SKILL_MD}, None),
        ]
        for extra, reason in checks:
            tree = tmp_path / f"case-{abs(hash(tuple(sorted(extra))))}"
            files = dict(base)
            files.update(extra)
            _write_files(tree, files)
            if reason is None:
                build_apply_config_from_farna(tree)
            else:
                with pytest.raises(FarnaIOError, match=reason):
                    build_apply_config_from_farna(tree)

    def test_import_extension_symlink_and_caps(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write_files(tmp_path, {**_tree_files(), "binary.bin": "data"})
        with pytest.raises(FarnaIOError, match="not an allowed text extension"):
            build_apply_config_from_farna(tmp_path)

        symlink_tree = tmp_path / "symlink"
        _write_files(symlink_tree, {"config.jsonc": _CONFIG_JSONC})
        (symlink_tree / "personas").symlink_to(tmp_path / "outside.txt")
        with pytest.raises(FarnaIOError, match="symlinks are not allowed"):
            build_apply_config_from_farna(symlink_tree)

        file_tree = tmp_path / "file-link"
        _write_files(file_tree, {"config.jsonc": _CONFIG_JSONC})
        (file_tree / "personas.yaml").symlink_to(tmp_path / "outside.txt")
        with pytest.raises(FarnaIOError, match="symlinks are not allowed"):
            build_apply_config_from_farna(file_tree)

        real = tmp_path / "real-dir"
        real.mkdir()
        link_root = tmp_path / "link-root"
        link_root.symlink_to(real)
        with pytest.raises(FarnaIOError, match="regular directory"):
            build_apply_config_from_farna(link_root)

        not_dir = tmp_path / "not-dir"
        not_dir.write_text("x", encoding="utf-8")
        with pytest.raises(FarnaIOError, match="regular directory"):
            build_apply_config_from_farna(not_dir)

        cap_tree = tmp_path / "cap"
        _write_files(cap_tree, _tree_files())
        monkeypatch.setattr(farna_io, "MAX_IMPORT_FILES", 1)
        with pytest.raises(FarnaIOError, match="file cap"):
            build_apply_config_from_farna(cap_tree)

        monkeypatch.setattr(farna_io, "MAX_IMPORT_FILES", 1000)
        monkeypatch.setattr(farna_io, "MAX_FILE_BYTES", 2)
        with pytest.raises(FarnaIOError, match="per-file size cap"):
            build_apply_config_from_farna(cap_tree)

        monkeypatch.setattr(farna_io, "MAX_FILE_BYTES", 1024 * 1024)
        monkeypatch.setattr(farna_io, "MAX_IMPORT_TOTAL_BYTES", 2)
        with pytest.raises(FarnaIOError, match="total size cap"):
            build_apply_config_from_farna(cap_tree)

    def test_import_text_read_errors(self, tmp_path: Path) -> None:
        _write_files(tmp_path, _tree_files())
        (tmp_path / "resources/rules/role-base.md").write_bytes(b"\xff\xfe")
        with pytest.raises(FarnaIOError, match="not valid UTF-8"):
            build_apply_config_from_farna(tmp_path)
        (tmp_path / "resources/rules/role-base.md").write_bytes(b"a\x00b")
        with pytest.raises(FarnaIOError, match="NUL byte"):
            build_apply_config_from_farna(tmp_path)
        (tmp_path / "resources/rules/role-base.md").write_bytes(b"\xef\xbb\xbfabc")
        with pytest.raises(FarnaIOError, match="BOM"):
            build_apply_config_from_farna(tmp_path)

    def test_import_resource_reference_errors(self, tmp_path: Path) -> None:
        base = {"config.jsonc": _CONFIG_JSONC}
        _write_files(
            tmp_path,
            {
                **base,
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources:
  - badref
""",
            },
        )
        with pytest.raises(FarnaIOError, match="kind/id"):
            build_apply_config_from_farna(tmp_path)
        _write_files(
            tmp_path,
            {
                **base,
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources:
  - hook/x
""",
            },
        )
        with pytest.raises(FarnaIOError, match="unsupported resource kind"):
            build_apply_config_from_farna(tmp_path)
        for ref in ("rule/missing", "permission/missing", "mcp/missing", "skill/missing"):
            _write_files(
                tmp_path,
                {
                    **base,
                    "personas/reviewer.yaml": f"""kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources:
  - {ref}
""",
                },
            )
            with pytest.raises(FarnaIOError, match="not present in this import"):
                build_apply_config_from_farna(tmp_path)

    def test_import_model_and_extends_errors(self, tmp_path: Path) -> None:
        _write_files(
            tmp_path,
            {
                "config.jsonc": _CONFIG_JSONC,
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: missing-model
""",
            },
        )
        with pytest.raises(FarnaIOError, match=r"not defined in config\.jsonc models"):
            build_apply_config_from_farna(tmp_path)
        _write_files(
            tmp_path,
            {
                "config.jsonc": json.dumps({"schemaVersion": 1, "targets": {"opencodev1": {}}, "models": {"builder": {}}}),
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
""",
            },
        )
        with pytest.raises(FarnaIOError, match="has no mapping for target"):
            build_apply_config_from_farna(tmp_path)
        _write_files(
            tmp_path,
            {
                "config.jsonc": _CONFIG_JSONC,
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
extends: missing-base
""",
            },
        )
        with pytest.raises(FarnaIOError, match="refusing to flatten"):
            build_apply_config_from_farna(tmp_path)
        _write_files(
            tmp_path,
            {
                "config.jsonc": _CONFIG_JSONC,
                "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
""",
            },
        )
        with pytest.raises(FarnaIOError, match="no model class and no extends"):
            build_apply_config_from_farna(tmp_path)


class TestCliCommands:
    @click.group("test")
    def _group() -> None:
        pass

    register_apply(_group)

    def test_registers_agents_export(self) -> None:
        assert "agents" in self._group.commands
        agents_group = self._group.commands["agents"]
        assert "export" in agents_group.commands
        assert "apply" in self._group.commands

    @respx.mock
    def test_agents_export_command_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", _BASE)
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=_export_payload())
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json=_preview_payload({"mcpServers": [{"bundleId": "docs-mcp", "toolsHash": _MCP_TOOLS_HASH}]}))
        runner = CliRunner()
        result = runner.invoke(self._group, ["agents", "export", "reviewer", "--output", str(tmp_path)])
        assert result.exit_code == 0
        assert "exported reviewer" in result.output
        assert (tmp_path / "config.jsonc").exists()

    @respx.mock
    def test_agents_export_command_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", _BASE)
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        runner = CliRunner()
        result = runner.invoke(self._group, ["agents", "export", "missing", "--output", str(tmp_path)])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_apply_requires_exactly_one_source(self, tmp_path: Path) -> None:
        runner = CliRunner()
        no_source = runner.invoke(self._group, ["apply"])
        assert no_source.exit_code != 0
        assert "exactly one of --file or --from-farna" in no_source.output
        config_file = tmp_path / "config.yaml"
        config_file.write_text("api_version: farna.dev/v1\nentities: {}\n", encoding="utf-8")
        tree = tmp_path / "tree"
        _write_files(tree, _tree_files())
        both = runner.invoke(self._group, ["apply", "-f", str(config_file), "--from-farna", str(tree)])
        assert both.exit_code != 0
        assert "exactly one of --file or --from-farna" in both.output

    @respx.mock
    def test_apply_from_farna_dry_run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", _BASE)
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        _write_files(tmp_path, _tree_files())
        respx.get(f"{_BASE}/api/v1/schemas", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/model-backends", params={"page": "1", "page_size": str(PAGE_SIZE), "include_in_dev": "true"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/snippets", params={"limit": str(PAGE_SIZE)}).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        respx.get(f"{_BASE}/api/v1/mcp-servers", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(
            json={
                "items": [
                    {
                        "id": "00000000-0000-0000-0000-00000000ff01",
                        "name": "docs-mcp",
                        "transport": "http",
                        "approval_status": "approved",
                        "tools_hash": "b" * 64,
                    }
                ],
                "total": 1,
                "page": 1,
                "page_size": PAGE_SIZE,
            }
        )
        runner = CliRunner()
        result = runner.invoke(self._group, ["apply", "--from-farna", str(tmp_path), "--dry-run", "--output", "json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert any(entry["name"] == "reviewer" for entry in parsed["created"])

    def test_apply_from_farna_load_error(self, tmp_path: Path) -> None:
        bad_tree = tmp_path / "bad"
        _write_files(bad_tree, {"config.jsonc": "{}"})
        runner = CliRunner()
        result = runner.invoke(self._group, ["apply", "--from-farna", str(bad_tree), "--dry-run"])
        assert result.exit_code != 0
        assert "schemaVersion" in result.output

    def test_agents_export_requires_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_URL", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_API_KEY", raising=False)
        runner = CliRunner()
        result = runner.invoke(self._group, ["agents", "export", "reviewer", "--output", str(tmp_path)])
        assert result.exit_code != 0
        assert "FARNA_CONTROL_URL" in result.output


class TestFarnaAdditionalCoverage:
    def test_jsonc_escaped_string_and_unescaped_quote(self) -> None:
        text = '{"a": "x \\" y", "b": "c\\\\d", "c": 1}'
        assert parse_jsonc(text, path="config.jsonc") == {"a": 'x " y', "b": "c\\d", "c": 1}

    def test_frontmatter_variants_and_errors(self) -> None:
        parsed, body = farna_io._split_frontmatter("---\nkind: rule\nid: x\n---\nbody", "r.md")
        assert parsed["id"] == "x"
        assert body == "body"
        parsed, body = farna_io._split_frontmatter("---\nkind: rule\nid: x\n---", "r.md")
        assert parsed["id"] == "x"
        assert body == ""
        parsed, body = farna_io._split_frontmatter("---\nkind: rule\nid: x\n---\r\nbody", "r.md")
        assert body == "body"
        with pytest.raises(FarnaIOError, match="malformed frontmatter"):
            farna_io._split_frontmatter("---\nkind: rule\nid: x\n---X", "r.md")
        with pytest.raises(FarnaIOError, match="invalid YAML frontmatter"):
            farna_io._split_frontmatter("---\na: [1\n---\nbody", "r.md")
        with pytest.raises(FarnaIOError, match="frontmatter must be a mapping"):
            farna_io._split_frontmatter("---\n- x\n---\nbody", "r.md")
        with pytest.raises(FarnaIOError, match="identifier"):
            farna_io._require_identifier("Bad", field="id", path="p")
        with pytest.raises(FarnaIOError, match="cannot read file"):
            farna_io._read_text(Path("/tmp/definitely-missing-dir"), "missing.txt", total_bytes=0)

    def test_resource_extra_errors(self, tmp_path: Path) -> None:
        base = {
            "config.jsonc": _CONFIG_JSONC,
            "personas/reviewer.yaml": """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources: []
""",
        }
        checks = [
            ({"resources/badfile.txt": "x"}, "files must sit under resources"),
            ({"resources/skills/s.md": "x"}, "skill files must sit under resources/skills"),
            ({"resources/permissions/p.txt": "x"}, "must be JSONC"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":"bad"}'}, "server must be an object"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"x","args":"bad"}}'}, "args must be a list"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"http"}}'}, "requires a url"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"x","env":[]}}'}, "env must be an object"),
            ({"resources/mcp/m.jsonc": '{"kind":"mcp","id":"m","server":{"type":"stdio","command":"x","env":{"A":{"fromEnv":"X","extra":1}}}}'}, "env reference object"),
        ]
        for index, (extra, reason) in enumerate(checks):
            root = tmp_path / f"extra-{index}"
            files = dict(base)
            files.update(extra)
            _write_files(root, files)
            with pytest.raises(FarnaIOError, match=reason):
                build_apply_config_from_farna(root)

    def test_resource_reference_dedup_and_cycle(self, tmp_path: Path) -> None:
        files = _tree_files()
        files["personas/reviewer.yaml"] = """kind: persona
id: reviewer
displayName: Reviewer
purpose: Reviews.
model: builder
resources:
  - rule/role-base
  - rule/role-base
  - guidance/guide
  - guidance/guide
  - mcp/docs-mcp
  - mcp/docs-mcp
  - skill/review-skill
  - skill/review-skill
"""
        root = tmp_path / "dedup"
        _write_files(root, files)
        config = build_apply_config_from_farna(root)
        agent = config.entities.agents[0]
        assert [ref.snippet for ref in agent.versions[0].snippets] == ["role-base", "guide"]
        assert len(agent.versions[0].mcp_servers) == 1
        assert len(agent.versions[0].files) == 2

        cycle_root = tmp_path / "cycle"
        _write_files(
            cycle_root,
            {
                "config.jsonc": _CONFIG_JSONC,
                "personas/one.yaml": """kind: persona
id: one
displayName: One
purpose: One.
model: builder
extends: two
resources: []
""",
                "personas/two.yaml": """kind: persona
id: two
displayName: Two
purpose: Two.
model: builder
extends: one
resources: []
""",
            },
        )
        with pytest.raises(FarnaIOError, match=r"invalid \.farna import"):
            build_apply_config_from_farna(cycle_root)

    def test_directory_symlink_rejected(self, tmp_path: Path) -> None:
        real = tmp_path / "real-personas"
        real.mkdir()
        (real / "reviewer.yaml").write_text(_PERSONA_YAML, encoding="utf-8")
        root = tmp_path / "linked"
        _write_files(root, {"config.jsonc": _CONFIG_JSONC})
        (root / "personas").symlink_to(real, target_is_directory=True)
        with pytest.raises(FarnaIOError, match="symlinks are not allowed"):
            build_apply_config_from_farna(root)


class TestImportSafetyFixes:
    def test_unknown_top_level_path_and_secret_scan(self, tmp_path: Path) -> None:
        root = tmp_path / "unknown"
        _write_files(root, {**_tree_files(), "extra/notes.txt": "notes\n"})
        with pytest.raises(FarnaIOError, match="unsupported top-level path"):
            build_apply_config_from_farna(root)

        ref_root = tmp_path / "secret-ref"
        _write_files(ref_root, {"config.jsonc": _CONFIG_JSONC, "resources/rules/role-base.md": "---\nkind: rule\nid: role-base\n---\nUse secretref://OPENAI_KEY\n"})
        with pytest.raises(FarnaIOError, match="secret references are not allowed"):
            build_apply_config_from_farna(ref_root)

        literal_root = tmp_path / "secret-literal"
        _write_files(literal_root, {"config.jsonc": _CONFIG_JSONC, "resources/rules/role-base.md": "---\nkind: rule\nid: role-base\n---\ntoken ghp_00112233445566778899aabbccddeeff00112233\n"})
        with pytest.raises(FarnaIOError, match="credential-shaped literal"):
            build_apply_config_from_farna(literal_root)

    def test_mcp_unknown_fields_rejected(self, tmp_path: Path) -> None:
        base = {
            "config.jsonc": _CONFIG_JSONC,
            "personas/reviewer.yaml": _PERSONA_YAML,
        }
        root = tmp_path / "mcp-extra"
        _write_files(root, {**base, "resources/mcp/docs-mcp.jsonc": json.dumps({"kind": "mcp", "id": "docs-mcp", "server": {"type": "http", "url": "https://x", "headers": {"A": {"fromEnv": "A"}}}, "extra": "x"})})
        with pytest.raises(FarnaIOError, match="unsupported fields"):
            build_apply_config_from_farna(root)
        server_extra = tmp_path / "mcp-server-extra"
        _write_files(server_extra, {**base, "resources/mcp/docs-mcp.jsonc": json.dumps({"kind": "mcp", "id": "docs-mcp", "server": {"type": "http", "url": "https://x", "headers": {}, "credentials": "x"}})})
        with pytest.raises(FarnaIOError, match="unsupported fields"):
            build_apply_config_from_farna(server_extra)

    def test_exported_mcp_bundle_id_import_round_trip(self, tmp_path: Path) -> None:
        bundle_id = f"mcp-{uuid.UUID('00000000-0000-0000-0000-00000000ff01').hex[:16]}"
        files = _tree_files()
        files["personas/reviewer.yaml"] = _PERSONA_YAML.replace("mcp/docs-mcp", f"mcp/{bundle_id}")
        files.pop("resources/mcp/docs-mcp.jsonc")
        files["export-manifest.json"] = json.dumps({"schemaVersion": 1, "format": "farna", "mcp_tools_hashes": {bundle_id: _MCP_TOOLS_HASH}}, sort_keys=True) + "\n"
        files[f"resources/mcp/{bundle_id}.jsonc"] = json.dumps({"kind": "mcp", "id": bundle_id, "server": {"type": "http", "url": "https://mcp.example.test"}})
        root = tmp_path / "mcp-bundle"
        _write_files(root, files)
        config = build_apply_config_from_farna(root)
        agent = config.entities.agents[0]
        assert agent.versions[0].mcp_servers[0].name == bundle_id

    def test_export_manifest_digest_does_not_fail_import_secret_scan(self, tmp_path: Path) -> None:
        payload = _export_payload()
        payload["bundle_digest"] = "0123abcd" * 8
        root = tmp_path / "manifest-digest"
        write_farna_export(root, payload)
        config = build_apply_config_from_farna(root)
        assert config.entities.agents[0].slug == "reviewer"


class TestFarnaImportExportPinAndLayoutFixes:
    def test_validate_export_layout_rejects_unsupported_paths(self) -> None:
        payload = _export_payload()
        bad_paths = [
            ("resources/commands/run.md", "unsupported .farna resource kind 'commands'"),
            ("resources/hooks/h.jsonc", "unsupported .farna resource kind 'hooks'"),
            ("notes.md", "outside the supported .farna layout"),
            ("personas/reviewer.txt", "outside the supported .farna layout"),
            ("resources/rules/sub/x.md", "must be a single Markdown file"),
            ("resources/permissions/p.txt", "must be a single JSONC file"),
            ("resources/skills/s", "skill files must sit under"),
        ]
        for path, reason in bad_paths:
            candidate = {**payload, "files": [{"path": path, "content": "x"}]}
            with pytest.raises(FarnaIOError, match=reason):
                validate_export_files(candidate)
        bad_skill = {**payload, "files": [{"path": "resources/skills/x/Malware.exe", "content": "x"}]}
        with pytest.raises(FarnaIOError, match="not an allowed text extension"):
            validate_export_files(bad_skill)

    @respx.mock
    def test_export_agent_tree_rejects_unsupported_layout_before_pin_fetch(self, tmp_path: Path) -> None:
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        bad_payload = _export_payload()
        bad_payload["files"].append({"path": "resources/commands/run.md", "content": "x"})
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=bad_payload)
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match=r"unsupported \.farna resource kind 'commands'"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path / "out")

    def test_export_manifest_mcp_pin_validation(self) -> None:
        payload = _export_payload()
        with pytest.raises(FarnaIOError, match="64-character lower-case hex"):
            render_export_manifest(payload, mcp_tools_hashes={"docs-mcp": "bad"})
        with pytest.raises(FarnaIOError, match="non-empty resource ids"):
            render_export_manifest(payload, mcp_tools_hashes={"": _MCP_TOOLS_HASH})
        bad_payload = {**payload, "mcp_tools_hashes": "bad"}
        with pytest.raises(FarnaIOError, match="mcp_tools_hashes must be an object"):
            render_export_manifest(bad_payload)

    def test_write_refuses_mcp_without_pins(self, tmp_path: Path) -> None:
        payload = _export_payload()
        payload.pop("mcp_tools_hashes")
        with pytest.raises(FarnaIOError, match="have no tools_hash pin"):
            write_farna_export(tmp_path / "no-pins", payload)

    def test_write_existing_regular_target_is_refused(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing"
        existing.mkdir()
        (existing / "resources" / "rules").mkdir(parents=True)
        target = existing / "resources" / "rules" / "role-base.md"
        target.write_text("old", encoding="utf-8")
        with pytest.raises(FarnaIOError, match="refusing to overwrite existing export file"):
            write_farna_export(existing, _export_payload())
        assert target.read_text(encoding="utf-8") == "old"

    @respx.mock
    def test_export_agent_tree_fails_without_version_pin_detail(self, tmp_path: Path) -> None:
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=_export_payload())
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json={})
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match="no resolved_json"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path / "out1")
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json={"resolved_json": {"mcpServers": []}})
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match="cannot preserve MCP tools_hash"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path / "out2")

    def test_import_mcp_resource_requires_manifest_pin(self, tmp_path: Path) -> None:
        files = _tree_files()
        files.pop("export-manifest.json")
        root = tmp_path / "no-pin"
        _write_files(root, files)
        with pytest.raises(FarnaIOError, match="has no tools_hash pin"):
            build_apply_config_from_farna(root)

    def test_import_manifest_pin_errors(self, tmp_path: Path) -> None:
        bad_manifests = [
            ("not json", "invalid JSON"),
            ("[]", "manifest must be a JSON object"),
            (json.dumps({"mcp_tools_hashes": []}), "mcp_tools_hashes must be an object"),
            (json.dumps({"mcp_tools_hashes": {"docs-mcp": "bad"}}), "64-character lower-case hex"),
            (json.dumps({"mcp_tools_hashes": {"docs-mcp": _MCP_TOOLS_HASH, "other": _MCP_TOOLS_HASH}}), "unknown MCP resource"),
        ]
        for index, (manifest, reason) in enumerate(bad_manifests):
            files = _tree_files()
            files["export-manifest.json"] = manifest
            root = tmp_path / f"bad-manifest-{index}"
            _write_files(root, files)
            with pytest.raises(FarnaIOError, match=reason):
                build_apply_config_from_farna(root)


class TestExportImportCoverageBranches:
    def test_render_export_manifest_without_mcp_pins(self) -> None:
        payload = _export_payload()
        payload.pop("mcp_tools_hashes")
        manifest = json.loads(render_export_manifest(payload))
        assert "mcp_tools_hashes" not in manifest

    @respx.mock
    def test_export_missing_version_id_and_mcp_servers_errors(self, tmp_path: Path) -> None:
        respx.get(f"{_BASE}/api/v1/agents", params={"page": "1", "page_size": str(PAGE_SIZE)}).respond(json={"items": [{"id": _AGENT_ID, "slug": "reviewer"}], "total": 1, "page": 1, "page_size": PAGE_SIZE})
        payload_no_version = _export_payload()
        payload_no_version.pop("agent_version_id")
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=payload_no_version)
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match="no agent_version_id"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path / "out1")
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/export", params={"format": "farna"}).respond(json=_export_payload())
        respx.get(f"{_BASE}/api/v1/agents/{_AGENT_ID}/versions/{_AGENT_VERSION_ID}/preview").respond(json={"resolved_json": {"mcpServers": "bad"}})
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(FarnaIOError, match="no mcpServers list"):
                export_agent_tree(executor, slug="reviewer", version=None, output_dir=tmp_path / "out2")

    def test_merge_permissions_weaker_does_not_override(self) -> None:
        target = {"read": "deny"}
        farna_io._merge_permissions(target, {"read": "allow"})
        assert target == {"read": "deny"}
        farna_io._merge_permissions(target, {"write": "ask"})
        assert target == {"read": "deny", "write": "ask"}

    def test_import_persona_branch_errors(self, tmp_path: Path) -> None:
        base = {"config.jsonc": _CONFIG_JSONC}
        cases = [
            ("missing-display.yaml", "kind: persona\nid: missing-display\npurpose: P\n", "displayName is required"),
            ("missing-purpose.yaml", "kind: persona\nid: missing-purpose\ndisplayName: N\n", "purpose is required"),
            ("bad-model.yaml", "kind: persona\nid: bad-model\ndisplayName: N\npurpose: P\nmodel: [1]\n", "model must be a string"),
            ("bad-extends.yaml", "kind: persona\nid: bad-extends\ndisplayName: N\npurpose: P\nextends: [1]\n", "extends must be a persona id string"),
            ("bad-resources.yaml", "kind: persona\nid: bad-resources\ndisplayName: N\npurpose: P\nresources: bad\n", "resources must be a list"),
        ]
        for filename, content, reason in cases:
            root = tmp_path / filename.replace(".", "_")
            files = dict(base)
            files[f"personas/{filename}"] = content
            _write_files(root, files)
            with pytest.raises(FarnaIOError, match=reason):
                build_apply_config_from_farna(root)


class TestPrePRReviewRound3DuplicateIdentifiers:
    def test_duplicate_persona_stem_yaml_yml_rejected(self, tmp_path: Path) -> None:
        files = _tree_files()
        files["personas/reviewer.yml"] = files["personas/reviewer.yaml"]
        root = tmp_path / "duplicate-persona"
        _write_files(root, files)
        with pytest.raises(FarnaIOError, match="duplicate persona id 'reviewer'"):
            build_apply_config_from_farna(root)

    def test_duplicate_resource_identifier_rejected(self, tmp_path: Path) -> None:
        files = _tree_files()
        files["resources/rules/role-base.MD"] = files["resources/rules/role-base.md"]
        root = tmp_path / "duplicate-rule"
        _write_files(root, files)
        with pytest.raises(FarnaIOError, match="duplicate rules resource id 'role-base'"):
            build_apply_config_from_farna(root)

        perm_files = _tree_files()
        perm_files["resources/permissions/reviewer-tools.JSONC"] = perm_files["resources/permissions/reviewer-tools.jsonc"]
        perm_root = tmp_path / "duplicate-permission"
        _write_files(perm_root, perm_files)
        with pytest.raises(FarnaIOError, match="duplicate permissions resource id 'reviewer-tools'"):
            build_apply_config_from_farna(perm_root)

    def test_duplicate_skill_path_case_rejected(self, tmp_path: Path) -> None:
        files = _tree_files()
        files["resources/skills/review-skill/skill.md"] = "duplicate\n"
        root = tmp_path / "duplicate-skill"
        _write_files(root, files)
        with pytest.raises(FarnaIOError, match=r"duplicate skill file path 'skill\.md'"):
            build_apply_config_from_farna(root)
