"""FAR-3490: a fresh install's seeded profiles and refusal match its configured engines."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.db_error_handling import mint_refusal_http
from farna.composition_root.binding_validation import validate_snapshot_installation_bindings
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core.runtime_provider import (
    ProviderNotConfiguredError,
    build_hub,
    configured_runner_providers,
    env_var_for_provider_type,
    kubernetes_registration_blocked_reason,
)
from farna.db.bundled_runner_template import (
    BUNDLED_RUNNER_IMAGE_REF,
    BUNDLED_RUNNER_IMAGE_REPOSITORY,
    BUNDLED_RUNNER_PROVIDER_TYPE,
    KUBERNETES_RUNNER_PROFILE_NAME,
    KUBERNETES_RUNNER_PROVIDER_TYPE,
    TEMPLATE_CONFIG_JSON,
    TEMPLATE_PROFILE_NAME,
    build_kubernetes_runner_profile_values,
    template_drift_fields,
)
from farna.db.seed import seed_bundled_runner_profile
from farna.ports import UNBOUND_SLOT_ERROR_CODE, UnboundSlotError

_ENGINE_ENV = (
    "FARNA_CONTROL_E2B_API_KEY",
    "FARNA_CONTROL_DOCKER_HOST",
    "DOCKER_HOST",
    "FARNA_CONTROL_KUBERNETES_ENABLED",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT",
)
_ORG = uuid.uuid4()
_ACCOUNT = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from farna.core.runtime_config.store import RuntimeConfigStore

    for name in _ENGINE_ENV:
        monkeypatch.delenv(name, raising=False)
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


def _session(existing: bool) -> MagicMock:
    session = MagicMock()
    result = MagicMock()
    result.first = MagicMock(return_value=("row",) if existing else None)
    session.execute = AsyncMock(return_value=result)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


def _added_profiles(session: MagicMock) -> list[Any]:
    return [call.args[0] for call in session.add.call_args_list]


async def test_fresh_install_default_seeds_no_profile_for_an_unregistered_provider(caplog: pytest.LogCaptureFixture) -> None:
    session = _session(existing=False)
    with caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not _added_profiles(session)
    assert session.flush.await_count == 0
    warnings = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert len(warnings) == 1
    assert "FARNA_CONTROL_KUBERNETES_ENABLED" in str(warnings[0].remediation)


async def test_fresh_install_profile_less_run_creation_refusal_names_missing_configuration() -> None:
    hub = build_hub()
    try:
        assert hub.get("e2b") is None
        with pytest.raises(UnboundSlotError) as exc_info:
            await validate_snapshot_installation_bindings(
                AsyncMock(),
                SimpleNamespace(environment_profile_id=None),
                hub=hub,
            )
    finally:
        await hub.aclose()

    error = exc_info.value
    message = str(error)
    assert error.code == UNBOUND_SLOT_ERROR_CODE
    assert "required slot 'execution_environment' is unbound" in message
    assert "FARNA_CONTROL_E2B_API_KEY" in message
    assert "FARNA_CONTROL_DOCKER_HOST" in message
    assert "FARNA_CONTROL_KUBERNETES_ENABLED" in message
    assert "binding.unbound_slot" not in message


def test_mint_refusal_http_detail_is_actionable_without_raw_code() -> None:
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="default e2b provider is not configured")

    response = mint_refusal_http(error)

    assert response.status_code == 409
    assert "binding.unbound_slot" not in response.detail
    assert "FARNA_CONTROL_E2B_API_KEY" in response.detail
    assert "default e2b provider is not configured" in response.detail


async def test_docker_configured_install_seeds_bundled_runner_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    session = _session(existing=False)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    profiles = _added_profiles(session)
    assert len(profiles) == 1
    seeded = profiles[0]
    assert seeded.name == TEMPLATE_PROFILE_NAME
    assert seeded.provider_type == BUNDLED_RUNNER_PROVIDER_TYPE
    assert seeded.image_ref == BUNDLED_RUNNER_IMAGE_REF
    assert seeded.persistence_policy == "ephemeral"


async def test_kubernetes_enabled_install_seeds_matching_profile_and_mints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    session = _session(existing=False)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    profiles = _added_profiles(session)
    assert len(profiles) == 1
    seeded = profiles[0]
    assert seeded.name == KUBERNETES_RUNNER_PROFILE_NAME
    assert seeded.provider_type == KUBERNETES_RUNNER_PROVIDER_TYPE
    assert seeded.image_ref == BUNDLED_RUNNER_IMAGE_REF
    assert seeded.persistence_policy == "ephemeral"
    assert seeded.visibility == "org"
    assert seeded.capabilities_json == ["harness:opencodev1", "bootstrapper:farna-bootstrapper"]

    hub = build_hub()
    try:
        assert hub.get("kubernetes") is not None
        profile_view = SimpleNamespace(
            id=uuid.uuid4(),
            name=seeded.name,
            provider_type=seeded.provider_type,
            provider_hint=None,
            image_ref=seeded.image_ref,
            config_json=seeded.config_json,
            network_policy=seeded.network_policy,
            persistence_policy=seeded.persistence_policy,
        )
        with patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile_view)):
            decision = await validate_snapshot_installation_bindings(
                AsyncMock(),
                SimpleNamespace(environment_profile_id=profile_view.id),
                hub=hub,
            )
    finally:
        await hub.aclose()

    assert decision.eligible is True
    assert decision.refusal_code is None


async def test_kubernetes_enabled_install_seed_is_idempotent_when_profile_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    session = _session(existing=True)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not _added_profiles(session)
    assert session.flush.await_count == 0


async def test_e2b_configured_install_seeds_no_runner_profile(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "e2b-test-key")
    session = _session(existing=False)
    with caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not _added_profiles(session)
    skipped = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert not skipped


def test_configured_runner_providers_matches_registration_signals() -> None:
    assert not configured_runner_providers({})
    assert not configured_runner_providers({"FARNA_CONTROL_DOCKER_HOST": "   "})
    assert not configured_runner_providers({"FARNA_CONTROL_DOCKER_HOST": "tcp://remote-engine:2375"})
    assert configured_runner_providers({"DOCKER_HOST": "tcp://127.0.0.1:2375"}) == ("runner_docker",)
    assert configured_runner_providers({"FARNA_CONTROL_DOCKER_HOST": "unix:///var/run/docker.sock"}) == ("runner_docker",)
    assert configured_runner_providers({"FARNA_CONTROL_DOCKER_HOST": "", "DOCKER_HOST": "unix:///var/run/docker.sock"}) == ("runner_docker",)
    assert configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "1"}) == ("kubernetes",)
    assert configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "TRUE"}) == ("kubernetes",)
    assert not configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": ""})
    assert not configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "0"})
    assert not configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "false"})
    assert not configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "no"})
    assert not configured_runner_providers({"FARNA_CONTROL_KUBERNETES_ENABLED": "off"})
    assert configured_runner_providers({"FARNA_CONTROL_E2B_API_KEY": "key"}) == ("e2b",)
    assert not configured_runner_providers({"FARNA_CONTROL_E2B_API_KEY": "   "})
    assert configured_runner_providers(
        {
            "FARNA_CONTROL_DOCKER_HOST": "unix:///var/run/docker.sock",
            "FARNA_CONTROL_KUBERNETES_ENABLED": "1",
            "FARNA_CONTROL_E2B_API_KEY": "key",
        }
    ) == ("runner_docker", "kubernetes", "e2b")
    assert env_var_for_provider_type("runner_docker") in ("FARNA_CONTROL_DOCKER_HOST", "DOCKER_HOST")
    assert env_var_for_provider_type("kubernetes") == "FARNA_CONTROL_KUBERNETES_ENABLED"


async def test_unusable_docker_endpoint_seeds_no_profile_and_refusal_names_tls(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://remote-engine:2375")
    session = _session(existing=False)
    with caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not _added_profiles(session)
    assert session.flush.await_count == 0
    assert not configured_runner_providers()
    skipped = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert len(skipped) == 1
    assert "requires TLS" in str(skipped[0].remediation)

    hub = build_hub()
    try:
        assert hub.get("runner_docker") is None
        with pytest.raises(ProviderNotConfiguredError) as exc_info:
            hub.resolve(SimpleNamespace(provider_type="runner_docker", provider_hint=None))
    finally:
        await hub.aclose()
    assert "requires TLS" in str(exc_info.value)
    assert "DOCKER_TLS_VERIFY" in str(exc_info.value)


async def test_kubernetes_enabled_without_sdk_seeds_no_profile_and_hub_agrees(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    real_import = cast(Any, __import__)

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "kubernetes_asyncio" or name.startswith("kubernetes_asyncio."):
            raise ImportError("kubernetes_asyncio not installed")
        return real_import(name, *args, **kwargs)

    session = _session(existing=False)
    with patch("builtins.__import__", side_effect=_fake_import), caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        configured = configured_runner_providers()
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)
        hub = build_hub()
        try:
            registered = hub.get("kubernetes")
        finally:
            await hub.aclose()

    assert not configured
    assert not _added_profiles(session)
    assert registered is None
    skipped = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert len(skipped) == 1
    remediation = str(skipped[0].remediation)
    assert "kubernetes-asyncio" in remediation
    assert "FARNA_CONTROL_E2B_API_KEY" not in remediation


def test_kubernetes_registration_blocked_reason_distinguishes_flag_and_sdk() -> None:
    assert kubernetes_registration_blocked_reason({"FARNA_CONTROL_KUBERNETES_ENABLED": "0"}) is None
    with patch("farna.core.runtime_provider._kubernetes_sdk_available", return_value=True):
        assert kubernetes_registration_blocked_reason({"FARNA_CONTROL_KUBERNETES_ENABLED": "1"}) is None
    with patch("farna.core.runtime_provider._kubernetes_sdk_available", return_value=False):
        blocked = kubernetes_registration_blocked_reason({"FARNA_CONTROL_KUBERNETES_ENABLED": "1"})
    assert blocked is not None
    assert "kubernetes-asyncio SDK is not installed" in blocked
    assert "install kubernetes-asyncio" in blocked


async def test_e2b_runtime_override_is_seen_by_seed_gate_and_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.runtime_config.store import get_runtime_config_store

    monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)
    store = get_runtime_config_store()
    store.set_override("FARNA_CONTROL_E2B_API_KEY", "hot-key")
    session = _session(existing=False)
    try:
        assert configured_runner_providers() == ("e2b",)
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)
        assert not _added_profiles(session)
        hub = build_hub()
        try:
            assert hub.get("e2b") is not None
        finally:
            await hub.aclose()
    finally:
        store.clear_override("FARNA_CONTROL_E2B_API_KEY")


def test_seeded_kubernetes_profile_participates_in_template_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """A release image advance reaches the seeded Kubernetes Runner via drift."""
    values = build_kubernetes_runner_profile_values()
    advanced = BUNDLED_RUNNER_IMAGE_REPOSITORY + "@sha256:" + "9" * 64
    monkeypatch.setattr("farna.db.bundled_runner_template.BUNDLED_RUNNER_IMAGE_REF", advanced)

    drift = template_drift_fields(
        provider_type=values["provider_type"],
        name=values["name"],
        image_ref=values["image_ref"],
        network_policy=values["network_policy"],
        persistence_policy=values["persistence_policy"],
        config_json=dict(values["config_json"]),
    )

    assert drift["is_seeded"] is True
    assert drift["drifted_fields"] == ["image_ref"]
    assert drift["drifted"] is True


async def test_apply_template_advances_seeded_kubernetes_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """apply-template refreshes the Kubernetes Runner with ITS OWN template fields."""
    from farna.db.crud.environment_profile import apply_bundled_runner_template

    values = build_kubernetes_runner_profile_values()
    advanced = BUNDLED_RUNNER_IMAGE_REPOSITORY + "@sha256:" + "9" * 64
    monkeypatch.setattr("farna.db.bundled_runner_template.BUNDLED_RUNNER_IMAGE_REF", advanced)
    profile = MagicMock()
    profile.id = uuid.uuid4()
    profile.name = values["name"]
    profile.provider_type = values["provider_type"]
    profile.image_ref = values["image_ref"]
    profile.network_policy = "none"
    profile.persistence_policy = "retained"
    profile.config_json = {"template": "bundled-runner-docker", "timeout_seconds": 42, "operator_note": "keep me"}
    session = MagicMock()
    session.flush = AsyncMock()

    with patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile)):
        applied = await apply_bundled_runner_template(session, profile.id)

    assert applied is profile
    assert profile.image_ref == advanced
    assert profile.network_policy == values["network_policy"]
    assert profile.persistence_policy == values["persistence_policy"]
    assert profile.config_json["template"] == values["config_json"]["template"]
    assert profile.config_json["template"] == "kubernetes-runner"
    assert profile.config_json["template"] != TEMPLATE_CONFIG_JSON["template"]
    assert profile.config_json["timeout_seconds"] == values["config_json"]["timeout_seconds"]
    assert profile.config_json["operator_note"] == "keep me"


async def test_operator_created_kubernetes_profile_is_not_template_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator-created Kubernetes profile is not drift/apply material."""
    from farna.db.crud.environment_profile import apply_bundled_runner_template

    advanced = BUNDLED_RUNNER_IMAGE_REPOSITORY + "@sha256:" + "9" * 64
    monkeypatch.setattr("farna.db.bundled_runner_template.BUNDLED_RUNNER_IMAGE_REF", advanced)
    drift = template_drift_fields(
        provider_type=KUBERNETES_RUNNER_PROVIDER_TYPE,
        name="Team Kubernetes",
        image_ref=None,
        network_policy="none",
        persistence_policy="retained",
        config_json={},
    )
    assert drift == {"is_seeded": False, "drifted": False, "drifted_fields": []}

    profile = MagicMock()
    profile.id = uuid.uuid4()
    profile.name = "Team Kubernetes"
    profile.provider_type = KUBERNETES_RUNNER_PROVIDER_TYPE
    profile.image_ref = None
    profile.network_policy = "none"
    profile.persistence_policy = "retained"
    profile.config_json = {}
    session = MagicMock()
    session.flush = AsyncMock()

    with patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile)):
        applied = await apply_bundled_runner_template(session, profile.id)

    assert applied is None
    assert profile.image_ref is None
    assert profile.network_policy == "none"
    assert profile.persistence_policy == "retained"
    assert not profile.config_json
