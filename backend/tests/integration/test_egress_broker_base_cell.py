"""Live base-cell inspection for the egress broker token and provider-key absence."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import aiodocker
import pytest

from farna.core.bundled_runner.runner_dispatch import _write_file_via_exec
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_MODEL,
    EGRESS_BROKER_AUDIENCE_ENV,
    EGRESS_BROKER_TOKEN_ENV,
    EGRESS_BROKER_URL_ENV,
    ProviderCredentialLeakError,
    assert_no_provider_credentials_in_container,
    default_egress_broker,
    inspect_container_snapshot_for_provider_credentials,
    reset_default_egress_broker,
)
from farna.core.pipeline_engine.node_runner import _build_sandbox_envs
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider

pytestmark = pytest.mark.integration

_IMAGE = "postgres:16-alpine"
_PROVIDER_SECRET = "sk-live-base-cell-provider-secret"


def _parse_env_lines(entries: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in entries:
        if "=" in line:
            key, _, value = line.partition("=")
            parsed[key] = value
    return parsed


async def _read_file(provider: DockerRuntimeProvider, ref: str, path: str) -> str:
    result = await provider.exec_command(ref, ["cat", path])
    assert result.exit_code == 0, result.stderr
    return result.stdout


async def _read_command(provider: DockerRuntimeProvider, ref: str, command: list[str]) -> str:
    result = await provider.exec_command(ref, command)
    assert result.exit_code == 0, result.stderr
    return result.stdout


async def test_live_base_cell_carries_broker_token_and_no_provider_credential() -> None:
    """Inspect the live job container's env, mounts and visible config for a provider key leak."""
    reset_default_egress_broker()
    run_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    pipeline_id = "pipe-live"
    sandbox_envs = _build_sandbox_envs(
        run_id=run_id,
        pipeline_id=pipeline_id,
        org_id=org_id,
        input_json="{}",
        sandbox_mode="llm",
        env_vars_extra={"SAFE_VAR": "value"},
        runner_bindings={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        sandbox_timeout=120,
    )
    broker_token = sandbox_envs[EGRESS_BROKER_TOKEN_ENV]
    assert EGRESS_BROKER_AUDIENCE_ENV in sandbox_envs
    assert EGRESS_BROKER_URL_ENV in sandbox_envs
    opencode_config = json.loads(sandbox_envs["OPENCODE_CONFIG_CONTENT"])
    assert opencode_config["provider"]["opencode-go"]["options"]["apiKey"] == broker_token
    assert _PROVIDER_SECRET not in sandbox_envs["OPENCODE_CONFIG_CONTENT"]

    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.UUID(org_id),
        run_id=uuid.UUID(run_id),
        image_ref=_IMAGE,
        resource_limits={"memory_mb": 256},
        egress_policy="none",
        labels=dict(sandbox_envs),
        secret_values=(_PROVIDER_SECRET,),
    )
    ref = await provider.create_workspace(spec)
    try:
        container_id = provider._workspaces[ref]
        async with aiodocker.Docker() as docker:
            container = await docker.containers.get(container_id)
            snapshot = await container.show()

        container_env = _parse_env_lines(list(snapshot.get("Config", {}).get("Env") or []))
        assert container_env[EGRESS_BROKER_TOKEN_ENV] == broker_token
        assert container_env[EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL
        assert container_env[EGRESS_BROKER_URL_ENV] == sandbox_envs[EGRESS_BROKER_URL_ENV]
        assert container_env["SAFE_VAR"] == "value"
        assert "OPENCODE_API_KEY" not in container_env
        assert _PROVIDER_SECRET not in str(snapshot)

        # Read the live base cell, not only Docker's create response. This
        # checks the process environment and mount table visible from inside
        # the running job, where an accidental host-side injection would land.
        live_environment = await _read_command(provider, ref, ["sh", "-c", "tr '\\0' '\\n' < /proc/1/environ"])
        live_mounts = await _read_command(provider, ref, ["cat", "/proc/self/mountinfo"])
        live_env = _parse_env_lines(live_environment.splitlines())
        assert live_env[EGRESS_BROKER_TOKEN_ENV] == broker_token
        assert live_env[EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL
        assert live_env[EGRESS_BROKER_URL_ENV] == sandbox_envs[EGRESS_BROKER_URL_ENV]
        assert "OPENCODE_API_KEY" not in live_env
        assert _PROVIDER_SECRET not in live_environment
        assert live_mounts.strip()
        assert "docker.sock" not in live_mounts
        assert _PROVIDER_SECRET not in live_mounts
        assert broker_token not in live_mounts
        mounts = snapshot.get("Mounts")
        assert isinstance(mounts, list), "Docker inspect must report mount metadata"
        assert mounts, "expected the workspace image volume to appear in mount metadata"
        assert all(_PROVIDER_SECRET not in str(mount) for mount in mounts)
        assert all("docker.sock" not in str(mount) for mount in mounts)

        # Visible config is the production-generated OPENCODE_CONFIG_CONTENT
        # the job process actually sees, not a test-authored file.
        live_config_content = live_env["OPENCODE_CONFIG_CONTENT"]
        assert live_config_content == sandbox_envs["OPENCODE_CONFIG_CONTENT"]
        live_config = json.loads(live_config_content)
        live_options = live_config["provider"]["opencode-go"]["options"]
        assert live_options["apiKey"] == broker_token
        expected_base_url = f"{sandbox_envs[EGRESS_BROKER_URL_ENV].rstrip('/')}/OPENCODE_API_KEY/v1"
        assert live_options["baseURL"] == expected_base_url
        assert _PROVIDER_SECRET not in live_config_content

        job_files = {
            "/home/user/prompt.md": "Do the task",
            "/home/user/input.json": "{}",
            "/home/user/agent_command.sh": "opencode run --model opencode-go/demo --auto < /home/user/prompt.md",
        }
        for path, content in job_files.items():
            await _write_file_via_exec(provider, ref, path, content)
        mounted_files = {path: await _read_file(provider, ref, path) for path in job_files}
        assert mounted_files == job_files
        snapshot_findings = inspect_container_snapshot_for_provider_credentials(
            snapshot,
            files=mounted_files,
            secret_values=[_PROVIDER_SECRET],
        )
        assert not snapshot_findings
        assert all(_PROVIDER_SECRET not in content for content in mounted_files.values())

        # Host-side redemption works across a broker restart (the credential is
        # sealed in the encrypted token, not in process-local state).
        reset_default_egress_broker()
        host_credentials = default_egress_broker().resolve_host_credentials(
            broker_token,
            run_id=run_id,
            audience=EGRESS_AUDIENCE_MODEL,
            now=datetime.now(UTC),
        )
        assert host_credentials == {"OPENCODE_API_KEY": _PROVIDER_SECRET}

        # Negative seeds, one surface at a time, so each detector is proven to
        # fail closed independently. A clean second surface must not mask a
        # missing detector on the seeded one.
        seeded_path = "/home/user/seeded.env"
        await _write_file_via_exec(provider, ref, seeded_path, f"key={_PROVIDER_SECRET}\n")
        seeded_content = await _read_file(provider, ref, seeded_path)
        with pytest.raises(ProviderCredentialLeakError, match="files"):
            assert_no_provider_credentials_in_container(
                files={seeded_path: seeded_content},
                secret_values=[_PROVIDER_SECRET],
            )
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            assert_no_provider_credentials_in_container(
                environment={"NEUTRAL_VAR": _PROVIDER_SECRET},
                secret_values=[_PROVIDER_SECRET],
            )
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            assert_no_provider_credentials_in_container(
                environment={"OPENCODE_API_KEY": "sk-neutral-env-name-only"},
            )
        foreign_opencode_config = json.dumps({"provider": {"opencode-go": {"options": {"apiKey": "sk-foreign-provider-key"}}}})
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            assert_no_provider_credentials_in_container(
                environment={"OPENCODE_CONFIG_CONTENT": foreign_opencode_config},
            )
        seeded_mount = {
            "Type": "bind",
            "Source": f"/host/{_PROVIDER_SECRET}",
            "Destination": "/home/user/data",
            "Mode": "ro",
        }
        with pytest.raises(ProviderCredentialLeakError, match="configuration"):
            assert_no_provider_credentials_in_container(
                configuration={"Mounts": [seeded_mount]},
                secret_values=[_PROVIDER_SECRET],
            )
        seeded_snapshot = {"Config": {"Env": []}, "Mounts": [seeded_mount]}
        seeded_snapshot_findings = inspect_container_snapshot_for_provider_credentials(
            seeded_snapshot,
            secret_values=[_PROVIDER_SECRET],
        )
        assert [finding.surface for finding in seeded_snapshot_findings] == ["configuration"]
    finally:
        await provider.close()


async def test_live_seeded_provider_key_in_container_labels_fails_create_workspace() -> None:
    """Negative seed: a provider key in the container env/labels fails the container path."""
    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref=_IMAGE,
        resource_limits={"memory_mb": 256},
        egress_policy="none",
        labels={"OPENAI_API_KEY": _PROVIDER_SECRET},
        secret_values=(_PROVIDER_SECRET,),
    )
    try:
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            await provider.create_workspace(spec)
        assert not provider._workspaces
    finally:
        await provider.close()


async def test_live_seeded_provider_key_under_neutral_label_fails_create_workspace() -> None:
    """Negative seed: a provider SECRET VALUE under a neutral env name also fails closed."""
    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref=_IMAGE,
        resource_limits={"memory_mb": 256},
        egress_policy="none",
        labels={"NEUTRAL_VAR": _PROVIDER_SECRET},
        secret_values=(_PROVIDER_SECRET,),
    )
    try:
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            await provider.create_workspace(spec)
        assert not provider._workspaces
    finally:
        await provider.close()
