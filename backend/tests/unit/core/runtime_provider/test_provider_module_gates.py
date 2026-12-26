"""Unit tests for shared runner-provider gates and credential-scrubbed remediation.

The boot seed, first-run readiness and ``build_hub`` must answer the same
"will this provider actually register" question — including whether the
provider's concrete module imports (an optional dependency like ``aiodocker``
can be absent). A configured-but-unimportable provider must NOT be seeded, and
an unusable Docker endpoint's remediation must never log URL userinfo.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.runtime_provider import (
    _provider_module_importable,
    build_hub,
    configured_runner_providers,
)
from farna.core.runtime_provider.docker_endpoint import docker_endpoint_unusable_reason
from farna.db.seed import seed_bundled_runner_profile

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


def _fake_import_raising(module_name: str) -> Any:
    """A builtins.__import__ replacement that fails only for *module_name*."""
    real_import = cast(Any, __import__)

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == module_name or name.startswith(module_name + "."):
            raise ImportError(f"{module_name} dependency missing")
        return real_import(name, *args, **kwargs)

    return _fake_import


def _seed_session() -> MagicMock:
    session = MagicMock()
    result = MagicMock()
    result.first = MagicMock(return_value=None)
    session.execute = AsyncMock(return_value=result)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


async def test_docker_module_import_failure_excluded_from_gate_hub_and_seed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    session = _seed_session()

    with (
        patch("builtins.__import__", side_effect=_fake_import_raising("farna.core.runtime_provider.docker")),
        caplog.at_level(logging.WARNING, logger="farna.db.seed"),
    ):
        configured = configured_runner_providers()
        hub = build_hub()
        engine_configured = docker_engine_configured()
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not configured
    assert hub.get("runner_docker") is None
    assert engine_configured is False
    assert session.add.call_count == 0
    assert session.flush.await_count == 0
    skipped = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert len(skipped) == 1
    remediation = str(skipped[0].remediation)
    assert "farna.core.runtime_provider.docker" in remediation
    assert "aiodocker" in remediation
    assert "FARNA_CONTROL_DOCKER_HOST" not in remediation


async def test_e2b_module_import_failure_excluded_from_gate_hub_and_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "e2b-test-key")
    session = _seed_session()

    with patch("builtins.__import__", side_effect=_fake_import_raising("farna.core.runtime_provider.e2b")):
        configured = configured_runner_providers()
        hub = build_hub()
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not configured
    assert hub.get("e2b") is None
    assert session.add.call_count == 0
    assert session.flush.await_count == 0


async def test_kubernetes_module_import_failure_excluded_from_gate_hub_and_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    session = _seed_session()

    with patch("builtins.__import__", side_effect=_fake_import_raising("farna.core.runtime_provider.k8s")):
        configured = configured_runner_providers()
        hub = build_hub()
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert not configured
    assert hub.get("kubernetes") is None
    assert session.add.call_count == 0
    assert session.flush.await_count == 0


def test_unknown_provider_type_is_not_importable() -> None:
    assert _provider_module_importable("not-a-provider") is False


def test_docker_endpoint_unusable_reason_scrubs_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://alice:hunter2@remote-engine:2375")

    reason = docker_endpoint_unusable_reason()

    assert reason is not None
    assert "requires TLS" in reason
    assert "***@" in reason
    assert "hunter2" not in reason
    assert "alice:" not in reason


async def test_seed_remediation_scrubs_docker_endpoint_credentials(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://alice:hunter2@remote-engine:2375")
    session = _seed_session()

    with caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    assert session.add.call_count == 0
    skipped = [record for record in caplog.records if "seed.runner_profile_skipped_no_provider" in record.getMessage()]
    assert len(skipped) == 1
    remediation = str(skipped[0].remediation)
    assert "requires TLS" in remediation
    assert "***@" in remediation
    assert "hunter2" not in remediation
    assert "alice:" not in remediation
