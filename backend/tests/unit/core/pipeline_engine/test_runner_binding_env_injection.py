"""Tests for FAR-592 / D6 runner-binding env injection in node_runner.

Covers the new lines in ``core/pipeline_engine/node_runner.py``:
``_build_sandbox_envs(..., runner_bindings=...)`` precedence and
``_runner_binding_env_profile_id()`` (the Local tier-refusal signal).
"""

import json
import uuid

import pytest

from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot
from farna.core.egress_broker import (
    EGRESS_BROKER_AUDIENCE_ENV,
    EGRESS_BROKER_TOKEN_ENV,
    EGRESS_BROKER_URL_ENV,
    EgressBrokerBindingUnsupportedError,
    ProviderCredentialLeakError,
    default_egress_broker,
    reset_default_egress_broker,
)
from farna.core.pipeline_engine.node_runner import (
    _build_sandbox_envs,
    _conformance_ctx_cv,
    _runner_binding_env_profile_id,
    set_conformance_ctx,
)


@pytest.fixture(autouse=True)
def _reset_broker():
    reset_default_egress_broker()
    yield
    reset_default_egress_broker()


def test_build_sandbox_envs_issues_broker_token_instead_of_runner_bindings(monkeypatch):
    monkeypatch.delenv("FARNA_CONTROL_OPENCODE_API_KEY", raising=False)
    env = _build_sandbox_envs(
        run_id="run-1",
        pipeline_id="pipe-1",
        org_id="org-1",
        input_json="{}",
        sandbox_mode="llm",
        env_vars_extra={"NODE_VAR": "node"},
        runner_bindings={"OPENAI_API_KEY": "binding-key", "ANTHROPIC_API_KEY": "binding-anthropic"},
        sandbox_timeout=120,
    )
    assert env["FARNA_CONTROL_RUN_ID"] == "run-1"
    assert env["FARNA_CONTROL_PIPELINE_ID"] == "pipe-1"
    assert env["NODE_VAR"] == "node"
    assert "OPENAI_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "binding-key" not in env.values()
    assert "binding-anthropic" not in env.values()
    assert EGRESS_BROKER_TOKEN_ENV in env
    assert env[EGRESS_BROKER_AUDIENCE_ENV] == "model-egress"
    host_credentials = default_egress_broker().resolve_host_credentials(
        env[EGRESS_BROKER_TOKEN_ENV],
        run_id="run-1",
        audience="model-egress",
    )
    assert host_credentials == {"OPENAI_API_KEY": "binding-key", "ANTHROPIC_API_KEY": "binding-anthropic"}
    opencode_config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert set(opencode_config["provider"]) == {"openai", "anthropic"}
    assert opencode_config["provider"]["openai"]["options"]["apiKey"] == env[EGRESS_BROKER_TOKEN_ENV]


def test_build_sandbox_envs_seals_the_frozen_run_endpoint_profile() -> None:
    snapshots = build_slot_snapshots(
        endpoint_profile={"profile": "gateway", "base_url": "https://gateway.example.test/"},
    )
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        env = _build_sandbox_envs(
            run_id="run-profile",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={},
            runner_bindings={"OPENAI_API_KEY": "binding-key"},
            sandbox_timeout=120,
        )
    finally:
        clear_run_binding_snapshot()

    claims = default_egress_broker().verify_token(
        env[EGRESS_BROKER_TOKEN_ENV],
        run_id="run-profile",
        audience="model-egress",
    )
    assert claims.endpoint_profile == {
        "profile": "gateway",
        "base_url": "https://gateway.example.test",
    }


def test_build_sandbox_envs_refuses_script_mode_runner_bindings():
    with pytest.raises(EgressBrokerBindingUnsupportedError, match="script-mode sandbox"):
        _build_sandbox_envs(
            run_id="run-script",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="script",
            env_vars_extra={},
            runner_bindings={"OPENCODE_API_KEY": "binding-key"},
        )


def test_build_sandbox_envs_refuses_unsupported_runner_binding_target():
    with pytest.raises(EgressBrokerBindingUnsupportedError, match="no mediated egress broker provider endpoint"):
        _build_sandbox_envs(
            run_id="run-unsupported",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={},
            runner_bindings={"CUSTOM_SECRET": "binding-key"},
        )


def test_build_sandbox_envs_rejects_provider_key_in_node_env_vars():
    with pytest.raises(ProviderCredentialLeakError, match="environment"):
        _build_sandbox_envs(
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="script",
            env_vars_extra={"OPENAI_API_KEY": "node-key"},
        )


def test_build_sandbox_envs_rejects_runner_secret_under_another_env_name():
    with pytest.raises(ProviderCredentialLeakError, match="environment"):
        _build_sandbox_envs(
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="script",
            env_vars_extra={"CUSTOM": "binding-key"},
            runner_bindings={"OPENCODE_API_KEY": "binding-key"},
        )


def test_build_sandbox_envs_no_bindings_still_issues_token():
    env = _build_sandbox_envs(
        run_id="run-2",
        pipeline_id="pipe-2",
        org_id="org-2",
        input_json="{}",
        sandbox_mode="script",
        env_vars_extra={"A": "b"},
    )
    assert "OPENAI_API_KEY" not in env
    assert env["A"] == "b"
    assert EGRESS_BROKER_TOKEN_ENV in env
    assert env[EGRESS_BROKER_AUDIENCE_ENV] == "model-egress"
    assert EGRESS_BROKER_URL_ENV not in env
    assert "OPENCODE_CONFIG_CONTENT" not in env


def test_build_sandbox_envs_non_script_injects_github_pat_but_no_opencode_provider_key(monkeypatch):
    monkeypatch.delenv("GITHUB_DOGFOOD_PAT_ALL", raising=False)
    monkeypatch.delenv("GITHUB_DOGFOOD_PAT_WR", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "host-pat")
    monkeypatch.setenv("FARNA_CONTROL_OPENCODE_API_KEY", "host-opencode-key")
    env = _build_sandbox_envs(
        run_id="run-3",
        pipeline_id="pipe-3",
        org_id="org-3",
        input_json="{}",
        sandbox_mode="sandbox",
        env_vars_extra={},
        runner_bindings={"OPENAI_API_KEY": "binding-key"},
    )
    assert env["GITHUB_TOKEN"] == "host-pat"
    assert "FARNA_CONTROL_OPENCODE_API_KEY" not in env
    assert "host-opencode-key" not in env.values()
    assert "OPENAI_API_KEY" not in env
    assert "binding-key" not in env.values()
    assert EGRESS_BROKER_TOKEN_ENV in env
    host_credentials = default_egress_broker().resolve_host_credentials(
        env[EGRESS_BROKER_TOKEN_ENV],
        run_id="run-3",
        audience="model-egress",
    )
    assert host_credentials["FARNA_CONTROL_OPENCODE_API_KEY"] == "host-opencode-key"
    assert host_credentials["OPENAI_API_KEY"] == "binding-key"
    assert EGRESS_BROKER_URL_ENV in env
    broker_token = env[EGRESS_BROKER_TOKEN_ENV]
    opencode_config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    options = opencode_config["provider"]["opencode-go"]["options"]
    assert options["apiKey"] == broker_token
    assert options["baseURL"].endswith("/api/v1/egress/broker/run-3/proxy/FARNA_CONTROL_OPENCODE_API_KEY/v1")
    assert set(opencode_config["provider"]) == {"opencode-go", "opencode", "openai"}
    assert "host-opencode-key" not in env["OPENCODE_CONFIG_CONTENT"]
    assert "binding-key" not in env["OPENCODE_CONFIG_CONTENT"]


def test_build_sandbox_envs_rejects_provider_key_smuggled_in_opencode_config_content():
    with pytest.raises(ProviderCredentialLeakError, match="environment"):
        _build_sandbox_envs(
            run_id="run-4",
            pipeline_id="pipe-4",
            org_id="org-4",
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={"OPENCODE_CONFIG_CONTENT": json.dumps({"provider": {"opencode-go": {"options": {"apiKey": "binding-key"}}}})},
            runner_bindings={"OPENCODE_API_KEY": "binding-key"},
        )


def test_build_sandbox_envs_rejects_distinct_provider_api_key_in_opencode_config_content(monkeypatch):
    monkeypatch.delenv("FARNA_CONTROL_OPENCODE_API_KEY", raising=False)
    with pytest.raises(ProviderCredentialLeakError, match="environment"):
        _build_sandbox_envs(
            run_id="run-5",
            pipeline_id="pipe-5",
            org_id="org-5",
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={"OPENCODE_CONFIG_CONTENT": json.dumps({"provider": {"unmatched": {"options": {"apiKey": "foreign-provider-key"}}}})},
            runner_bindings={},
        )


class TestRunnerBindingEnvProfileId:
    def teardown_method(self):
        _conformance_ctx_cv.set(None)

    def test_returns_profile_id_from_conformance_ctx(self):
        profile_id = uuid.uuid4()
        set_conformance_ctx(session_factory=None, org_id=None, environment_profile_id=profile_id, pipeline_id=None)
        assert _runner_binding_env_profile_id() == profile_id

    def test_returns_none_when_ctx_absent(self):
        _conformance_ctx_cv.set(None)
        assert _runner_binding_env_profile_id() is None

    def test_returns_none_when_ctx_too_short(self):
        _conformance_ctx_cv.set((None,))
        assert _runner_binding_env_profile_id() is None

    def test_returns_none_for_unparseable_profile_id(self):
        set_conformance_ctx(session_factory=None, org_id=None, environment_profile_id="not-a-uuid", pipeline_id=None)
        assert _runner_binding_env_profile_id() is None
