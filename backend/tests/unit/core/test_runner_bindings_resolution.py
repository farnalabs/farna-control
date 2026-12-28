"""Unit tests for the real ``resolve_agent_bindings`` provision-time body (FAR-592 / D6).

The integration suite (``tests/integration/crud/test_agent_runner_binding.py``)
exercises this path against a real Postgres, but the integration suite does NOT
feed SonarCloud's new-code coverage (only ``backend-test``'s unit coverage does).
The earlier unit tests for ``runner_bindings`` mock ``resolve_agent_bindings``
out entirely, so the real function body was uncovered by the unit suite. These
tests cover the real body with a mocked session + ModelBackendHub so the
provision-time resolution surface counts toward the SonarCloud gate.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.binding_snapshot import build_slot_snapshots
from farna.core.air_gap import AIR_GAP_MODE_KEY
from farna.core.model_backend_hub import AirGapModelBackendRefusedError, BackendDecryptError
from farna.core.runner_bindings import (
    AgentBindingResolutionError,
    LocalProviderBindingsRefusedError,
    resolve_agent_bindings,
)
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store


def _binding(model_backend_id: uuid.UUID, target_env_var: str, source_field: str) -> SimpleNamespace:
    return SimpleNamespace(
        model_backend_id=model_backend_id,
        target_env_var=target_env_var,
        source_field=source_field,
    )


def _backend(bid: uuid.UUID, name: str = "openai") -> SimpleNamespace:
    return SimpleNamespace(id=bid, name=name, organisation_id=uuid.UUID(int=0))


def _make_result(rows: list[object] | None = None, scalar: object = None) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value = list(rows or [])
    result.scalar_one_or_none.return_value = scalar
    return result


def _make_session(execute_results: list[MagicMock]) -> tuple[MagicMock, AsyncMock]:
    session = AsyncMock()
    session.execute.side_effect = list(execute_results)
    # ``resolve_agent_bindings`` does ``async with session_factory() as session,
    # session.begin():`` — make both the factory result and ``session.begin()``
    # async context managers that resolve back to the same session object so the
    # body's ``session.execute`` calls land on our side_effect.
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session_factory = MagicMock(return_value=session)
    return session_factory, session


@pytest.mark.asyncio
async def test_resolve_empty_when_inputs_missing() -> None:
    assert not await resolve_agent_bindings(session_factory=None, org_id=None, agent_id=None)
    assert not await resolve_agent_bindings(session_factory=MagicMock(), org_id=None, agent_id=uuid.uuid4())
    assert not await resolve_agent_bindings(session_factory=MagicMock(), org_id=uuid.uuid4(), agent_id=None)


@pytest.mark.asyncio
async def test_resolve_empty_when_no_bindings() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    session_factory, _ = _make_session([_make_result(rows=[])])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
    ):
        resolved = await resolve_agent_bindings(session_factory=session_factory, org_id=org_id, agent_id=agent_id)
    assert resolved == {}


@pytest.mark.asyncio
async def test_resolve_local_provider_refused_without_opt_in() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    env_profile_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    profile = SimpleNamespace(provider_type="local", config_json={})
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
            _make_result(scalar=profile),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "secret"})
        model_hub.return_value.__aenter__.return_value = hub
        with pytest.raises(LocalProviderBindingsRefusedError):
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=env_profile_id,
            )


@pytest.mark.asyncio
async def test_resolve_local_provider_opt_in_allows_bindings() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    env_profile_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    profile = SimpleNamespace(provider_type="local", config_json={"allow_runner_env_bindings": True})
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
            _make_result(scalar=profile),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "secret"})
        model_hub.return_value.__aenter__.return_value = hub
        resolved = await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            environment_profile_id=env_profile_id,
        )
    assert resolved == {"OPENCODE_API_KEY": "secret"}


@pytest.mark.asyncio
async def test_resolve_source_field_missing_raises() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={})  # no creds at all
        model_hub.return_value.__aenter__.return_value = hub
        with pytest.raises(AgentBindingResolutionError):
            await resolve_agent_bindings(session_factory=session_factory, org_id=org_id, agent_id=agent_id)


@pytest.mark.asyncio
async def test_resolve_happy_path_injects_credentials() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "topsecret"})
        model_hub.return_value.__aenter__.return_value = hub
        resolved = await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            run_id="run-1",
            node_id="node-1",
        )
    assert resolved == {"OPENCODE_API_KEY": "topsecret"}


@pytest.mark.asyncio
async def test_resolve_fail_closed_when_env_profile_unresolvable() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    env_profile_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    # The env-profile query resolves to None -> fail-closed refusal (FAR-592 D6 F10).
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
            _make_result(scalar=None),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        model_hub.return_value.__aenter__.return_value = AsyncMock()
        with pytest.raises(LocalProviderBindingsRefusedError) as exc_info:
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=env_profile_id,
            )
    # The refusal must carry the fail-closed rationale (never fall open to E2B default).
    assert "fail-closed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_resolve_local_string_opt_in_not_honoured() -> None:
    # A truthy STRING ("true") is NOT a JSON boolean opt-in, so the Local tier
    # must still refuse (FAR-592 D6 F10 strict-boolean opt-in).
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    env_profile_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    profile = SimpleNamespace(provider_type="local", config_json={"allow_runner_env_bindings": "true"})
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
            _make_result(scalar=profile),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        model_hub.return_value.__aenter__.return_value = AsyncMock()
        with pytest.raises(LocalProviderBindingsRefusedError):
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=env_profile_id,
            )


@pytest.mark.asyncio
async def test_resolve_hub_decrypt_error_classified_as_resolution_failure() -> None:
    # A hub credential-decrypt failure must escape as a typed
    # AgentBindingResolutionError (retryable), not a bare ValueError (FAR-592 D6 F4).
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = _backend(binding.model_backend_id)
    agent = SimpleNamespace(name="agent-x")
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(side_effect=BackendDecryptError("decrypt boom"))
        model_hub.return_value.__aenter__.return_value = hub
        with pytest.raises(AgentBindingResolutionError):
            await resolve_agent_bindings(session_factory=session_factory, org_id=org_id, agent_id=agent_id)


@pytest.mark.asyncio
async def test_resolve_missing_backend_raises_typed_resolution_error() -> None:
    # FAR-592 (D6 F3): a binding whose backend row is absent from the org's
    # visible backends must raise the typed, non-retried resolution error in
    # the PRE-PASS (before the hub is built) rather than a bare KeyError.
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    agent = SimpleNamespace(name="agent-x")
    # Backends query returns nothing for the referenced id -> missing in backends_by_id.
    session_factory, _ = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[]),
            _make_result(scalar=agent),
        ]
    )
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        model_hub.return_value.__aenter__.return_value = AsyncMock()
        with pytest.raises(AgentBindingResolutionError) as exc_info:
            await resolve_agent_bindings(session_factory=session_factory, org_id=org_id, agent_id=agent_id)
    assert "no longer visible to the organisation" in str(exc_info.value)


@pytest.mark.asyncio
async def test_resolve_air_gap_refuses_cloud_bound_agent_when_mode_on() -> None:
    """FAR-2978: an agent bound to a cloud backend is refused at provision time.

    The real ModelBackendHub guards ``creds_for`` — the exact entry point this
    resolver uses to inject the decrypted key into the sandbox env — so a
    retained cloud backend's credential can never be provisioned while air-gap
    mode is ON. The typed refusal must escape (NOT be wrapped as the retryable
    ``AgentBindingResolutionError``) so the executor classifies it as the
    deterministic ``model.air_gap_refused``.
    """
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    try:
        org_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
        backend = SimpleNamespace(
            id=binding.model_backend_id,
            name="cloud-openai",
            organisation_id=org_id,
            provider="openai",
            model_id="gpt-4",
            default_params=None,
            credentials_ciphertext=None,
        )
        agent = SimpleNamespace(name="agent-x")
        session_factory, _ = _make_session(
            [
                _make_result(rows=[binding]),
                _make_result(rows=[backend]),
                _make_result(scalar=agent),
            ]
        )
        secrets_backend = MagicMock()
        secrets_backend.get_secret = AsyncMock(return_value='{"api_key": "sk-cloud"}')
        with (
            patch("farna.db.rls.set_rls_org"),
            patch("farna.db.rls.set_rls_execution_context"),
            patch("farna.settings.get_settings") as get_settings,
            patch("farna.core.secrets_backend.create_secrets_backend", return_value=secrets_backend),
        ):
            get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
            with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
                await resolve_agent_bindings(session_factory=session_factory, org_id=org_id, agent_id=agent_id)

        assert exc_info.value.provider == "openai"
        assert exc_info.value.backend_name == "cloud-openai"
        assert "cloud-openai" in str(exc_info.value)
    finally:
        RuntimeConfigStore.reset()


def _frozen_profile(profile_id: uuid.UUID, org_id: uuid.UUID, *, provider_type: str, config_json: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id,
        organisation_id=org_id,
        name="frozen-profile",
        provider_type=provider_type,
        image_ref="python:3.12-slim",
        capabilities_json=[],
        config_json=config_json,
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=1800,
        visibility="org",
        owner_team_id=None,
        status="active",
    )


def _frozen_snapshot(
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    backend_id: uuid.UUID,
    profile: SimpleNamespace | None,
    runner_bindings: list[dict[str, object]] | None = None,
    frozen_backends: tuple[dict[str, object], ...] = (),
) -> tuple[object, ...]:
    return build_slot_snapshots(
        environment_profile=profile,
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "present": True,
                "name": "frozen-agent",
                "runner_bindings": (
                    runner_bindings
                    if runner_bindings is not None
                    else [
                        {
                            "target_env_var": "OPENCODE_API_KEY",
                            "source_field": "api_key",
                            "model_backend_id": str(backend_id),
                        }
                    ]
                ),
            },
        ),
        runner_binding_backends=frozen_backends
        or (
            {
                "model_backend_id": str(backend_id),
                "name": "frozen-backend",
                "provider": "custom",
                "model_id": "frozen-model",
                "default_params": {"fixture_map": {"hi": "hello"}},
                "fallback_backend_ids": [],
            },
        ),
    )


def _credential_result(rows: list[tuple[object, object, str]]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


@pytest.mark.asyncio
async def test_resolve_frozen_uses_frozen_profile_bindings_and_backend_facts() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    profile = _frozen_profile(profile_id, org_id, provider_type="local", config_json={"allow_runner_env_bindings": True})
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=profile)
    session_factory, session = _make_session([_credential_result([(backend_id, b"cipher", "active")])])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "frozen-secret"})
        model_hub.return_value.__aenter__.return_value = hub
        resolved = await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            environment_profile_id=profile_id,
            frozen_snapshot=snapshots,
        )
    assert resolved == {"OPENCODE_API_KEY": "frozen-secret"}
    assert session.execute.await_count == 1
    rows = hub.initialise.await_args.args[0]
    assert rows[0].provider == "custom"
    assert rows[0].model_id == "frozen-model"
    assert rows[0].name == "frozen-backend"


@pytest.mark.asyncio
async def test_resolve_frozen_local_profile_without_opt_in_refuses_without_live_reads() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    profile = _frozen_profile(profile_id, org_id, provider_type="local", config_json={})
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=profile)
    session_factory, _session = _make_session([])
    with patch("farna.db.rls.set_rls_org"), patch("farna.db.rls.set_rls_execution_context"), pytest.raises(LocalProviderBindingsRefusedError):
        await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            environment_profile_id=profile_id,
            frozen_snapshot=snapshots,
        )
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_frozen_missing_profile_for_bound_profile_refuses() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=None)
    session_factory, _ = _make_session([])
    with pytest.raises(LocalProviderBindingsRefusedError, match="fail-closed"):
        await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            environment_profile_id=uuid.uuid4(),
            frozen_snapshot=snapshots,
        )
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_frozen_missing_agent_or_bindings_returns_empty() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=None, runner_bindings=[])
    session_factory, _ = _make_session([])
    assert not await resolve_agent_bindings(
        session_factory=session_factory,
        org_id=org_id,
        agent_id=agent_id,
        frozen_snapshot=snapshots,
    )
    other_agent = uuid.uuid4()
    assert not await resolve_agent_bindings(
        session_factory=session_factory,
        org_id=org_id,
        agent_id=other_agent,
        frozen_snapshot=snapshots,
    )


@pytest.mark.asyncio
async def test_resolve_frozen_missing_backend_metadata_refuses() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "present": True,
                "name": "frozen-agent",
                "runner_bindings": [
                    {
                        "target_env_var": "OPENCODE_API_KEY",
                        "source_field": "api_key",
                        "model_backend_id": str(backend_id),
                    }
                ],
            },
        ),
    )
    session_factory, _ = _make_session([_credential_result([(backend_id, b"cipher", "active")])])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        with pytest.raises(AgentBindingResolutionError, match="not frozen"):
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                frozen_snapshot=snapshots,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("credential_rows", "fragment"),
    [
        ([], "no longer visible"),
        ([(uuid.uuid4(), b"cipher", "active")], "no longer visible"),
        ([("__BACKEND__", b"cipher", "disabled")], "is not active"),
    ],
)
async def test_resolve_frozen_backend_must_be_live_and_active(credential_rows: list[tuple[object, object, str]], fragment: str) -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=None)
    resolved_rows = [(backend_id if row[0] == "__BACKEND__" else row[0], row[1], row[2]) for row in credential_rows]
    session_factory, _ = _make_session([_credential_result(resolved_rows)])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        with pytest.raises(AgentBindingResolutionError, match=fragment) as exc_info:
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                frozen_snapshot=snapshots,
            )
    assert exc_info.value.backend_id == backend_id


@pytest.mark.asyncio
async def test_resolve_frozen_filters_malformed_and_duplicate_bindings() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = _frozen_snapshot(
        org_id=org_id,
        agent_id=agent_id,
        backend_id=backend_id,
        profile=None,
        runner_bindings=[
            "not-a-mapping",
            {},
            {"target_env_var": "OPENCODE_API_KEY", "source_field": "api_key", "model_backend_id": "not-a-uuid"},
            {"target_env_var": "OPENCODE_API_KEY", "source_field": "api_key", "model_backend_id": str(backend_id)},
            {"target_env_var": "opencode_api_key", "source_field": "api_key", "model_backend_id": str(backend_id)},
            {"target_env_var": "SECOND_VAR", "source_field": "api_key", "model_backend_id": str(backend_id)},
        ],
    )
    session_factory, _session = _make_session([_credential_result([(backend_id, b"cipher", "active")])])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "secret"})
        model_hub.return_value.__aenter__.return_value = hub
        resolved = await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            frozen_snapshot=snapshots,
        )
    assert resolved == {"OPENCODE_API_KEY": "secret", "SECOND_VAR": "secret"}


@pytest.mark.asyncio
async def test_resolve_frozen_non_list_bindings_returns_empty() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "present": True,
                "name": "frozen-agent",
                "runner_bindings": "not-a-list",
            },
        ),
        runner_binding_backends=(
            {
                "model_backend_id": str(backend_id),
                "name": "frozen-backend",
                "provider": "custom",
                "model_id": "frozen-model",
                "default_params": {},
                "fallback_backend_ids": [],
            },
        ),
    )
    session_factory, _session = _make_session([])
    assert not await resolve_agent_bindings(
        session_factory=session_factory,
        org_id=org_id,
        agent_id=agent_id,
        frozen_snapshot=snapshots,
    )


@pytest.mark.asyncio
async def test_resolve_frozen_non_local_profile_allows_bindings() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    profile = _frozen_profile(uuid.uuid4(), org_id, provider_type="e2b", config_json={})
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=profile)
    session_factory, _session = _make_session([_credential_result([(backend_id, b"cipher", "active")])])
    with (
        patch("farna.db.rls.set_rls_org"),
        patch("farna.db.rls.set_rls_execution_context"),
        patch("farna.settings.get_settings") as get_settings,
        patch("farna.core.secrets_backend.create_secrets_backend"),
        patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
    ):
        get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        hub = AsyncMock()
        hub.creds_for = MagicMock(return_value={"api_key": "secret"})
        model_hub.return_value.__aenter__.return_value = hub
        resolved = await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
            environment_profile_id=profile.id,
            frozen_snapshot=snapshots,
        )
    assert resolved == {"OPENCODE_API_KEY": "secret"}


def test_profile_opt_in_treats_non_dict_config_as_unopted() -> None:
    from farna.core.runner_bindings import _profile_opt_in_from_profile

    opted_in, rationale = _profile_opt_in_from_profile(SimpleNamespace(provider_type="local", config_json=None), "agent")
    assert opted_in is False
    assert rationale is None


@pytest.mark.asyncio
async def test_resolve_live_inactive_backend_refuses_injection() -> None:
    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    binding = _binding(uuid.uuid4(), "OPENCODE_API_KEY", "api_key")
    backend = SimpleNamespace(id=binding.model_backend_id, name="disabled-backend", organisation_id=org_id, status="disabled")
    agent = SimpleNamespace(name="agent-x")
    session_factory, _session = _make_session(
        [
            _make_result(rows=[binding]),
            _make_result(rows=[backend]),
            _make_result(scalar=agent),
        ]
    )
    with patch("farna.db.rls.set_rls_org"), patch("farna.db.rls.set_rls_execution_context"), pytest.raises(AgentBindingResolutionError, match="is not active"):
        await resolve_agent_bindings(
            session_factory=session_factory,
            org_id=org_id,
            agent_id=agent_id,
        )


@pytest.mark.asyncio
async def test_resolve_frozen_per_node_profile_live_override_refuses_local_without_opt_in() -> None:
    from farna.core.environment_profile_pinning import NodeProfileBindingContext, reset_node_profile_binding_context, set_node_profile_binding_context

    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    node_profile_id = uuid.uuid4()
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=None)
    live_profile = _frozen_profile(node_profile_id, org_id, provider_type="local", config_json={})
    session_factory, _session = _make_session([_make_result(scalar=live_profile)])
    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(node_profile_id), scope_source="node", pinned_digest=None, has_pin=False))
    try:
        with patch("farna.db.rls.set_rls_org"), patch("farna.db.rls.set_rls_execution_context"), pytest.raises(LocalProviderBindingsRefusedError):
            await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=node_profile_id,
                frozen_snapshot=snapshots,
            )
    finally:
        reset_node_profile_binding_context(token)


@pytest.mark.asyncio
async def test_resolve_frozen_per_node_profile_live_override_allows_opt_in() -> None:
    from farna.core.environment_profile_pinning import NodeProfileBindingContext, reset_node_profile_binding_context, set_node_profile_binding_context

    org_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    node_profile_id = uuid.uuid4()
    snapshots = _frozen_snapshot(org_id=org_id, agent_id=agent_id, backend_id=backend_id, profile=None)
    live_profile = _frozen_profile(node_profile_id, org_id, provider_type="local", config_json={"allow_runner_env_bindings": True})
    session_factory, _session = _make_session([_make_result(scalar=live_profile), _credential_result([(backend_id, b"cipher", "active")])])
    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(node_profile_id), scope_source="node", pinned_digest=None, has_pin=False))
    try:
        with (
            patch("farna.db.rls.set_rls_org"),
            patch("farna.db.rls.set_rls_execution_context"),
            patch("farna.settings.get_settings") as get_settings,
            patch("farna.core.secrets_backend.create_secrets_backend"),
            patch("farna.core.model_backend_hub.ModelBackendHub") as model_hub,
        ):
            get_settings.return_value = SimpleNamespace(fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
            hub = AsyncMock()
            hub.creds_for = MagicMock(return_value={"api_key": "node-secret"})
            model_hub.return_value.__aenter__.return_value = hub
            resolved = await resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=node_profile_id,
                frozen_snapshot=snapshots,
            )
    finally:
        reset_node_profile_binding_context(token)
    assert resolved == {"OPENCODE_API_KEY": "node-secret"}
