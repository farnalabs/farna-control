"""Unit tests for the ``farna-control apply`` CLI registration (FAR-681 slice 1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click
import httpx
import pytest
import respx
from click.testing import CliRunner

from farna.cli.apply import agent_apply, farna_io, register_apply
from farna.cli.apply.loader import parse_apply_documents

CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  schemas:
    - name: alpha
      description: Alpha schema
"""

BACKEND_CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  model_backends:
    - name: openai
      display_name: OpenAI
      provider: openai
      model_id: gpt-x
      api_key: ${env:SK}
"""


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_TEXT, encoding="utf-8")
    return path


_AGENT_SCHEMA_ID = "00000000-0000-0000-0000-00000000aa01"
_AGENT_BACKEND_ID = "00000000-0000-0000-0000-00000000bb01"
_AGENT_ID = "00000000-0000-0000-0000-000000010001"
_PARENT_AGENT_ID = "00000000-0000-0000-0000-000000010002"
_AGENT_VERSION_ID = "00000000-0000-0000-0000-000000020001"
_PARENT_VERSION_ID = "00000000-0000-0000-0000-000000020002"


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
      model_backend_id: {_AGENT_BACKEND_ID}
      input_schema_id: {_AGENT_SCHEMA_ID}
      output_schema_id: {_AGENT_SCHEMA_ID}
      versions:
{body}
"""


class TestApplyCommandRegistration:
    def test_registered_on_group(self) -> None:
        group = click.Group("test")
        register_apply(group)
        assert "apply" in group.commands

    def test_backup_cli_exports_apply(self) -> None:
        from farna.cli.backup import cli

        assert "apply" in cli.commands


class TestEnvRequired:
    def test_missing_env_errors(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_URL", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_API_KEY", raising=False)
        group = click.Group("test")
        register_apply(group)
        result = runner.invoke(group, ["apply", "-f", str(_config_file(tmp_path))])
        assert result.exception is not None or result.exit_code != 0
        assert "FARNA_CONTROL_URL" in result.output or "FARNA_CONTROL_API_KEY" in result.output


class TestDryRun:
    @respx.mock
    def test_dry_run_exits_zero_and_outputs_json(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        monkeypatch.setenv("SK", "v")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/workspaces", params={"page": "1", "page_size": "100"}).respond(json={"items": [{"id": "00000000-0000-0000-0000-0000000000a0", "name": "Default"}], "total": 1, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/model-backends", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path), "--dry-run", "--output", "json"])
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        created_names = [e["name"] for e in parsed["created"]]
        assert created_names == ["alpha"]
        assert not parsed["failed"]

    @respx.mock
    def test_plan_alias_flag(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        monkeypatch.setenv("SK", "v")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/workspaces", params={"page": "1", "page_size": "100"}).respond(json={"items": [{"id": "00000000-0000-0000-0000-0000000000a0", "name": "Default"}], "total": 1, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/model-backends", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path), "--plan"])
        assert result.exit_code == 0, result.output
        assert "create schema 'alpha'" in result.output


class TestBlockedExitCode:
    @respx.mock
    def test_real_apply_blocked_exits_1(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SK", raising=False)
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/workspaces", params={"page": "1", "page_size": "100"}).respond(json={"items": [{"id": "00000000-0000-0000-0000-0000000000a0", "name": "Default"}], "total": 1, "page": 1, "page_size": 100})
        respx.get(
            "https://api.test/api/v1/model-backends",
            params={"page": "1", "page_size": "100", "include_in_dev": "true"},
        ).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        backend_post = respx.post("https://api.test/api/v1/model-backends")
        schema_post = respx.post("https://api.test/api/v1/schemas")
        group = click.Group("test")
        register_apply(group)
        path = tmp_path / "config.yaml"
        path.write_text(BACKEND_CONFIG_TEXT, encoding="utf-8")
        result = runner.invoke(group, ["apply", "-f", str(path)])
        assert result.exit_code == 1, result.output
        assert backend_post.call_count == 0
        assert schema_post.call_count == 0
        assert "unresolved" in result.output


class TestOutputFormats:
    @respx.mock
    def test_json_alias_flag(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """--json is an alias for --output json."""
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        monkeypatch.setenv("SK", "v")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        respx.get("https://api.test/api/v1/workspaces", params={"page": "1", "page_size": "100"}).respond(json={"items": [{"id": "00000000-0000-0000-0000-0000000000a0", "name": "Default"}], "total": 1, "page": 1, "page_size": 100})
        respx.get(
            "https://api.test/api/v1/model-backends",
            params={"page": "1", "page_size": "100", "include_in_dev": "true"},
        ).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path), "--dry-run", "--json"])
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed["dry_run"] is True

    def test_empty_entities_end_to_end(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty-entities config applies cleanly with just the summary line."""
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        group = click.Group("test")
        register_apply(group)
        path = tmp_path / "config.yaml"
        path.write_text("api_version: farna.dev/v1\nentities: {}\n", encoding="utf-8")
        result = runner.invoke(group, ["apply", "-f", str(path)])
        assert result.exit_code == 0, result.output
        assert "summary:" in result.output
        assert "0 created, 0 updated, 0 unchanged, 0 blocked, 0 failed" in result.output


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
            "agent_versions": {_AGENT_ID: {"1": {"id": _AGENT_VERSION_ID}}, _PARENT_AGENT_ID: {"1": {"id": _PARENT_VERSION_ID}}},
        }
        agent_apply._remove_created_agent_state(current_entities, current_agents, agent, _AGENT_ID)
        assert agent.slug not in current_agents
        assert current_agents == {"other": {"id": _PARENT_AGENT_ID, "slug": "other"}}
        assert current_entities["agents"] == {"Other Agent": _PARENT_AGENT_ID}
        assert current_entities["agent_slugs"] == {"other": _PARENT_AGENT_ID}
        assert current_entities["agent_slug_by_id"] == {_PARENT_AGENT_ID: "other"}
        assert current_entities["agent_versions"] == {_PARENT_AGENT_ID: {"1": {"id": _PARENT_VERSION_ID}}}


class TestAgentsExportErrors:
    def test_agents_export_command_maps_plain_value_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")

        def _raise_value_error(*_args: Any, **_kwargs: Any) -> list[str]:
            msg = "plain value failure"
            raise ValueError(msg)

        monkeypatch.setattr(farna_io, "export_agent_tree", _raise_value_error)
        group = click.Group("test")
        register_apply(group)
        runner = CliRunner()
        result = runner.invoke(group, ["agents", "export", "reviewer", "--output", str(tmp_path)])
        assert result.exit_code != 0
        assert "plain value failure" in result.output


class TestExecutorPhaseErrors:
    """Fetch/executor-phase HTTP failures surface as ClickExceptions, not tracebacks."""

    @respx.mock
    def test_401_becomes_click_exception_with_rejected_message(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "wrong-key")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(status_code=401, json={"detail": "Not authenticated"})
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path)])
        assert result.exit_code == 1
        assert "API key rejected" in result.output

    @respx.mock
    def test_404_becomes_older_version_message(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        respx.get(
            "https://api.test/api/v1/model-backends",
            params={"page": "1", "page_size": "100", "include_in_dev": "true"},
        ).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).respond(status_code=404, json={"detail": "Not Found"})
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path)])
        assert result.exit_code == 1
        assert "server does not expose endpoint /schemas" in result.output
        assert "older version" in result.output

    @respx.mock
    def test_network_error_becomes_click_exception(self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        respx.get("https://api.test/api/v1/schemas", params={"page": "1", "page_size": "100"}).mock(side_effect=httpx.ConnectError("connection refused"))
        group = click.Group("test")
        register_apply(group)
        path = _config_file(tmp_path)
        result = runner.invoke(group, ["apply", "-f", str(path)])
        assert result.exit_code == 1
        assert "apply failed" in result.output
        assert "connection refused" in result.output
