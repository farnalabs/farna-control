"""Live base-cell inspection for the egress broker token and provider-key absence."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import aiodocker
import pytest

from farna.core.egress_broker import (
    EGRESS_AUDIENCE_MODEL,
    EGRESS_BROKER_AUDIENCE_ENV,
    EGRESS_BROKER_TOKEN_ENV,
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


def _parse_env(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            parsed[key] = value
    return parsed


async def _exec_env(provider: DockerRuntimeProvider, ref: str, environment: dict[str, str]) -> tuple[str, dict[str, str]]:
    process = await provider.exec_command_stream(ref, ["env"], environment=environment)
    chunks: list[str] = []
    async for chunk in process.chunks:
        if chunk.data:
            chunks.append(chunk.data)
    assert process.exit_code == 0
    text = "".join(chunks)
    return text, _parse_env(text)


async def test_live_base_cell_carries_broker_token_and_no_provider_credential() -> None:
    reset_default_egress_broker()
    run_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.UUID(org_id),
        run_id=uuid.UUID(run_id),
        image_ref=_IMAGE,
        resource_limits={"memory_mb": 256},
        egress_policy="none",
    )
    ref = await provider.create_workspace(spec)
    try:
        sandbox_envs = _build_sandbox_envs(
            run_id=run_id,
            pipeline_id="pipe-live",
            org_id=org_id,
            input_json="{}",
            sandbox_mode="script",
            env_vars_extra={"SAFE_VAR": "value"},
            runner_bindings={"OPENCODE_API_KEY": _PROVIDER_SECRET},
            sandbox_timeout=120,
        )
        env_text, exec_environment = await _exec_env(provider, ref, sandbox_envs)

        assert EGRESS_BROKER_TOKEN_ENV in exec_environment
        assert exec_environment[EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL
        assert exec_environment["SAFE_VAR"] == "value"
        assert _PROVIDER_SECRET not in env_text
        assert "OPENCODE_API_KEY" not in exec_environment
        host_credentials = default_egress_broker().resolve_host_credentials(
            exec_environment[EGRESS_BROKER_TOKEN_ENV],
            run_id=run_id,
            audience=EGRESS_AUDIENCE_MODEL,
            now=datetime.now(UTC),
        )
        assert host_credentials == {"OPENCODE_API_KEY": _PROVIDER_SECRET}

        clean_write = await provider.exec_command(ref, ["sh", "-c", "printf 'SAFE_VAR=value\\n' > /tmp/config.env"])
        assert clean_write.exit_code == 0
        clean_read = await provider.exec_command(ref, ["cat", "/tmp/config.env"])
        assert clean_read.exit_code == 0
        files = {"/tmp/config.env": clean_read.stdout}

        container_id = provider._workspaces[ref]
        async with aiodocker.Docker() as docker:
            container = await docker.containers.get(container_id)
            snapshot = await container.show()
        snapshot_findings = inspect_container_snapshot_for_provider_credentials(
            snapshot,
            files=files,
            secret_values=[_PROVIDER_SECRET],
        )
        assert not snapshot_findings
        assert _PROVIDER_SECRET not in str(snapshot)

        seeded_write = await provider.exec_command(ref, ["sh", "-c", "printf 'OPENAI_API_KEY=seeded-key\\n' > /tmp/seeded.env"])
        assert seeded_write.exit_code == 0
        seeded_read = await provider.exec_command(ref, ["cat", "/tmp/seeded.env"])
        with pytest.raises(ProviderCredentialLeakError, match="files"):
            assert_no_provider_credentials_in_container(
                files={"/tmp/seeded.env": seeded_read.stdout},
                secret_values=[_PROVIDER_SECRET],
            )
    finally:
        await provider.close()


async def test_live_negative_seed_finds_provider_key_in_container_snapshot() -> None:
    config = {
        "Image": _IMAGE,
        "Cmd": ["sleep", "infinity"],
        "Env": [f"OPENAI_API_KEY={_PROVIDER_SECRET}", "SAFE=value"],
        "HostConfig": {"AutoRemove": True, "NetworkMode": "none", "Memory": 128 * 1024 * 1024},
    }
    async with aiodocker.Docker() as docker:
        container = await docker.containers.create(config=config)
        try:
            await container.start()
            snapshot = await container.show()
            findings = inspect_container_snapshot_for_provider_credentials(
                snapshot,
                secret_values=[_PROVIDER_SECRET],
            )
            assert findings
            sources = {finding.source for finding in findings}
            assert "OPENAI_API_KEY" in sources
            assert _PROVIDER_SECRET not in repr(findings)
        finally:
            await container.delete(force=True)
