"""Unit tests for the Bundled Runner seeding + persistence lock (FAR-590 D4).

Covers the CRUD-level ephemeral-lock validator and the per-org
org-creation seeding hook (idempotent, template-valued, owned by the
org's account).
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.bundled_runner.profile import (
    BUNDLED_RUNNER_IMAGE_REF,
    TEMPLATE_CONFIG_JSON,
    TEMPLATE_PROFILE_NAME,
    build_bundled_runner_profile_values,
)
from farna.db.crud.environment_profile import validate_runner_docker_persistence
from farna.db.seed import (
    seed_bundled_runner_profile,
    seed_bundled_runner_profile_guarded,
)

_ORG = uuid.uuid4()
_ACCOUNT = uuid.uuid4()


@pytest.fixture(autouse=True)
def _configured_docker_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    monkeypatch.delenv("FARNA_CONTROL_KUBERNETES_ENABLED", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)


# ---------------------------------------------------------------------------
# Persistence lock (runner_docker -> ephemeral, everywhere)
# ---------------------------------------------------------------------------


def test_lock_rejects_retained() -> None:
    with pytest.raises(ValueError, match="locks persistence_policy"):
        validate_runner_docker_persistence("runner_docker", "retained")


def test_lock_rejects_cache() -> None:
    with pytest.raises(ValueError, match="locks persistence_policy"):
        validate_runner_docker_persistence("runner_docker", "cache")


def test_lock_allows_ephemeral() -> None:
    assert validate_runner_docker_persistence("runner_docker", "ephemeral") is None


def test_lock_ignores_other_providers() -> None:
    assert validate_runner_docker_persistence("e2b", "cache") is None
    assert validate_runner_docker_persistence("e2b", "retained") is None
    assert validate_runner_docker_persistence("local", "retained") is None


# ---------------------------------------------------------------------------
# Org-creation seeding hook
# ---------------------------------------------------------------------------


def _session(existing: bool) -> MagicMock:
    session = MagicMock()
    result = MagicMock()
    # FAR-2981: the idempotency probe is an ORM ``select(...).limit(1)`` so the
    # dialect renders the Uuid bind (a raw text bind misses on SQLite's hex
    # storage); the mocked result therefore answers ``.first()``.
    result.first = MagicMock(return_value=("row",) if existing else None)
    session.execute = AsyncMock(return_value=result)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


async def test_seed_inserts_template_profile_for_new_org() -> None:
    session = _session(existing=False)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    session.add.assert_called_once()
    profile = session.add.call_args.args[0]
    assert profile.organisation_id == _ORG
    assert profile.account_id == _ACCOUNT
    assert profile.name == TEMPLATE_PROFILE_NAME
    assert profile.provider_type == "runner_docker"
    assert profile.persistence_policy == "ephemeral"
    assert profile.config_json == TEMPLATE_CONFIG_JSON
    assert profile.visibility == "org"
    session.flush.assert_awaited_once()


async def test_seed_profile_advertises_harness_and_bootstrapper_capabilities() -> None:
    from farna.db.bundled_runner_template import (
        BUNDLED_RUNNER_BOOTSTRAPPER_CAPABILITY,
        BUNDLED_RUNNER_CAPABILITIES,
        BUNDLED_RUNNER_HARNESS_CAPABILITY,
    )

    session = _session(existing=False)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    profile = session.add.call_args.args[0]
    assert profile.capabilities_json == list(BUNDLED_RUNNER_CAPABILITIES)
    assert BUNDLED_RUNNER_HARNESS_CAPABILITY in profile.capabilities_json
    assert BUNDLED_RUNNER_BOOTSTRAPPER_CAPABILITY in profile.capabilities_json


async def test_seed_is_idempotent_when_org_already_has_one() -> None:
    session = _session(existing=True)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    session.add.assert_not_called()
    session.flush.assert_not_awaited()


async def test_seed_carries_current_template_values() -> None:
    session = _session(existing=False)

    await seed_bundled_runner_profile(session, _ORG, _ACCOUNT)

    profile = session.add.call_args.args[0]
    values = build_bundled_runner_profile_values()
    assert profile.description == values["description"]
    assert profile.image_ref == values["image_ref"]
    # Invariant: org seeding writes the SHIPPED reference (the single source of
    # truth), so a release-time advance reaches new orgs without re-seeding.
    assert profile.image_ref == BUNDLED_RUNNER_IMAGE_REF
    assert profile.capabilities_json == values["capabilities_json"]
    assert profile.network_policy == values["network_policy"]
    assert profile.initialisation_strategy == values["initialisation_strategy"]
    assert profile.secret_refs_json == values["secret_refs_json"]


# ---------------------------------------------------------------------------
# Best-effort guarded seeding hook
# ---------------------------------------------------------------------------


async def test_guarded_seed_propagates_cancellation() -> None:
    """A cancelled seed must stay cancelled: the guard re-raises, never logs.

    ``seed_bundled_runner_profile_guarded`` swallows ordinary failures so the
    caller's account grant survives, but ``CancelledError`` means the whole
    operation is being torn down and must propagate rather than be absorbed.
    """
    session = _session(existing=False)
    with (
        patch(
            "farna.db.seed.seed_bundled_runner_profile",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await seed_bundled_runner_profile_guarded(session, _ORG, _ACCOUNT, log_key="test.seed_cancelled")
