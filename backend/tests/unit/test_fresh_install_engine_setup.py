"""FAR-3490: a fresh install's seeded profiles and refusal match its configured engines."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.db_error_handling import mint_refusal_http
from farna.composition_root.binding_validation import validate_snapshot_installation_bindings
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core.runtime_provider import build_hub, env_var_for_provider_type
from farna.db.bundled_runner_template import (
    BUNDLED_RUNNER_IMAGE_REF,
    BUNDLED_RUNNER_PROVIDER_TYPE,
    KUBERNETES_RUNNER_PROFILE_NAME,
    KUBERNETES_RUNNER_PROVIDER_TYPE,
    TEMPLATE_PROFILE_NAME,
    configured_runner_providers,
)
from farna.db.seed import seed_bundled_runner_profile
from farna.ports import UNBOUND_SLOT_ERROR_CODE, UnboundSlotError

_ENGINE_ENV = (
    "FARNA_CONTROL_E2B_API_KEY",
    "FARNA_CONTROL_DOCKER_HOST",
    "DOCKER_HOST",
    "FARNA_CONTROL_KUBERNETES_ENABLED",
)
_ORG = uuid.uuid4()
_ACCOUNT = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENGINE_ENV:
        monkeypatch.delenv(name, raising=False)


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
