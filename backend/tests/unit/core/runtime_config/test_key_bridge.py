"""Tests for the FAR-1135 store-override bridges (key_bridge)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest

from farna.core.runtime_config import key_bridge
from farna.core.runtime_config.key_bridge import (
    get_override,
    override_int_or,
    override_or,
)
from farna.core.runtime_config.store import RuntimeConfigStore


@pytest.fixture(autouse=True)
def _clean_store() -> Iterator[None]:
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()
    key_bridge._BOOT_LOG_LEVEL = None


class TestGetOverride:
    def test_returns_none_when_unset(self) -> None:
        assert get_override("FARNA_CONTROL_SCIM_TOKEN") is None

    def test_returns_override_value(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        get_runtime_config_store().set_override("FARNA_CONTROL_SCIM_TOKEN", "hot-token")
        assert get_override("FARNA_CONTROL_SCIM_TOKEN") == "hot-token"

    def test_empty_string_override_is_not_none(self) -> None:
        """Explicitly clearing SCIM to "" must disable it, not fall back."""
        from farna.core.runtime_config.store import get_runtime_config_store

        get_runtime_config_store().set_override("FARNA_CONTROL_SCIM_TOKEN", "")
        value = get_override("FARNA_CONTROL_SCIM_TOKEN")
        assert value is not None  # distinguish "" (set) from None (unset)
        assert not value  # the override really is the empty string

    def test_empty_key_returns_none(self) -> None:
        assert get_override("") is None

    def test_returns_none_when_store_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A torn-down store degrades to the fallback rather than raising.

        Only a ``RuntimeError`` (the singleton torn down) is swallowed; any
        other exception is a real bug and must propagate.
        """

        def _raise_runtime_error() -> None:
            raise RuntimeError("store torn down")

        monkeypatch.setattr(key_bridge, "get_runtime_config_store", _raise_runtime_error)
        assert get_override("FARNA_CONTROL_SCIM_TOKEN") is None

    def test_store_unexpected_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-RuntimeError from the store accessor is not silently masked."""

        def _raise_value_error() -> None:
            raise ValueError("real bug")

        monkeypatch.setattr(key_bridge, "get_runtime_config_store", _raise_value_error)
        with pytest.raises(ValueError, match="real bug"):
            get_override("FARNA_CONTROL_SCIM_TOKEN")


class TestOverrideOr:
    def test_falls_back_when_no_override(self) -> None:
        assert override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", "boot-token") == "boot-token"

    def test_override_wins_over_fallback(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        get_runtime_config_store().set_override("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", "hot-token")
        assert override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", "boot-token") == "hot-token"

    def test_clear_reverts_to_fallback(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", "hot-token")
        store.clear_override("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN")
        assert override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", "boot-token") == "boot-token"


class TestOverrideIntOr:
    def test_parses_integer_override(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        get_runtime_config_store().set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "7")
        assert override_int_or("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", 2) == 7

    def test_falls_back_when_unset(self) -> None:
        assert override_int_or("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", 2) == 2

    def test_invalid_override_falls_back(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        get_runtime_config_store().set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "not-a-number")
        assert override_int_or("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", 2) == 2


class TestPublicUrlIsConfigured:
    """Direct coverage for the shared "is FARNA_CONTROL_PUBLIC_URL a real origin" test."""

    def _settings(self, public_url: str) -> Any:
        from farna.settings import Settings

        return Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key="a" * 32,
            fernet_key="a" * 32,
            public_url=public_url,
        )

    def test_true_for_real_public_origin(self) -> None:
        assert key_bridge.public_url_is_configured(self._settings("https://control.example.com")) is True

    def test_false_for_default_placeholder(self) -> None:
        assert key_bridge.public_url_is_configured(self._settings("http://localhost:8000")) is False

    def test_false_for_empty_public_url(self) -> None:
        assert key_bridge.public_url_is_configured(self._settings("")) is False

    def test_whitespace_only_is_treated_as_configured(self) -> None:
        """The check is a raw non-empty test; it does not strip whitespace."""
        assert key_bridge.public_url_is_configured(self._settings("   ")) is True

    def test_runtime_override_to_real_origin_wins_over_placeholder(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        settings = self._settings("http://localhost:8000")
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_PUBLIC_URL", "https://hot.example.com")
        assert key_bridge.public_url_is_configured(settings) is True
        store.clear_override("FARNA_CONTROL_PUBLIC_URL")
        assert key_bridge.public_url_is_configured(settings) is False

    def test_runtime_override_to_placeholder_disables_real_origin(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        settings = self._settings("https://control.example.com")
        get_runtime_config_store().set_override("FARNA_CONTROL_PUBLIC_URL", "http://localhost:8000")
        assert key_bridge.public_url_is_configured(settings) is False

    def test_empty_runtime_override_disables_configured_origin(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        settings = self._settings("https://control.example.com")
        get_runtime_config_store().set_override("FARNA_CONTROL_PUBLIC_URL", "")
        assert key_bridge.public_url_is_configured(settings) is False


class TestApplyLogLevel:
    def test_apply_sets_root_level_from_override(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        root = logging.getLogger()
        original = root.level
        try:
            get_runtime_config_store().set_override("FARNA_CONTROL_LOG_LEVEL", "ERROR")
            key_bridge.apply_log_level()
            assert root.level == logging.ERROR
        finally:
            root.setLevel(original)

    def test_clear_restores_pre_override_level(self) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        root = logging.getLogger()
        original = root.level
        try:
            get_runtime_config_store().set_override("FARNA_CONTROL_LOG_LEVEL", "ERROR")
            key_bridge.apply_log_level()
            get_runtime_config_store().clear_override("FARNA_CONTROL_LOG_LEVEL")
            key_bridge.apply_log_level()
            assert root.level == original
        finally:
            root.setLevel(original)

    def test_reapply_keeps_original_boot_level(self) -> None:
        """Changing the override while one is active must not re-capture the
        boot level; the pre-override root level survives to the eventual clear."""
        from farna.core.runtime_config.store import get_runtime_config_store

        root = logging.getLogger()
        original = root.level
        try:
            store = get_runtime_config_store()
            store.set_override("FARNA_CONTROL_LOG_LEVEL", "ERROR")
            key_bridge.apply_log_level()
            assert original == key_bridge._BOOT_LOG_LEVEL
            store.set_override("FARNA_CONTROL_LOG_LEVEL", "DEBUG")
            key_bridge.apply_log_level()
            assert root.level == logging.DEBUG
            assert original == key_bridge._BOOT_LOG_LEVEL
        finally:
            root.setLevel(original)

    def test_invalid_override_keeps_current_level(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store

        root = logging.getLogger()
        original = root.level
        try:
            get_runtime_config_store().set_override("FARNA_CONTROL_LOG_LEVEL", "NOT_A_LEVEL")
            with caplog.at_level(logging.WARNING, logger="farna.core.runtime_config.key_bridge"):
                key_bridge.apply_log_level()
            assert root.level == original
            assert any("invalid FARNA_CONTROL_LOG_LEVEL" in r.getMessage() for r in caplog.records)
        finally:
            root.setLevel(original)

    def test_noop_when_no_override(self) -> None:
        root = logging.getLogger()
        original = root.level
        key_bridge.apply_log_level()
        assert root.level == original


class TestConsumerWiring:
    """Prove-the-fix: the registered consumers actually read the override."""

    def test_local_provider_reads_concurrency_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.local import create_local_provider_from_env

        monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
        monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)
        get_runtime_config_store().set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "5")
        provider = create_local_provider_from_env()
        assert provider._max_concurrency == 5

    def test_scim_token_override_is_ignored_because_the_key_is_boot_only(self) -> None:
        """FAR-3233: the SCIM token is boot-only, so an override cannot rotate it.

        The old classification let an admin "rotate" the token in memory; a
        restart lost the override and the boot-time (possibly leaked) value
        returned. Now the boot-time Settings value wins even while an override
        is present, and the key is classified boot-only with a reason.
        """
        import uuid

        from fastapi import HTTPException
        from fastapi.security import HTTPAuthorizationCredentials

        from farna.auth.scim_auth import get_scim_principal
        from farna.core.runtime_config.store import (
            BOOT_ONLY_REASONS,
            HOT_RELOADABLE_KEYS,
            get_runtime_config_store,
        )
        from farna.settings import Settings

        assert "FARNA_CONTROL_SCIM_TOKEN" in BOOT_ONLY_REASONS
        assert "FARNA_CONTROL_SCIM_TOKEN" not in HOT_RELOADABLE_KEYS

        settings = Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key="a" * 32,
            fernet_key="a" * 32,
            scim_token="boot-token",
            scim_default_org_id=str(uuid.uuid4()),
        )
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_SCIM_TOKEN", "hot-token")
        try:
            # The boot token still authenticates while the override sits in the
            # store, and the override value is rejected as a credential.
            principal = get_scim_principal(
                HTTPAuthorizationCredentials(scheme="Bearer", credentials="boot-token"),
                settings,
            )
            assert principal is not None
            with pytest.raises(HTTPException) as exc:
                get_scim_principal(
                    HTTPAuthorizationCredentials(scheme="Bearer", credentials="hot-token"),
                    settings,
                )
            assert exc.value.status_code == 401
        finally:
            store.clear_override("FARNA_CONTROL_SCIM_TOKEN")

    def test_scim_token_empty_override_cannot_disable_scim(self) -> None:
        """An empty override must not disable a boot-configured SCIM token (FAR-3233)."""
        import uuid

        from fastapi.security import HTTPAuthorizationCredentials

        from farna.auth.scim_auth import get_scim_principal
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.settings import Settings

        org_id = uuid.uuid4()
        settings = Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key="a" * 32,
            fernet_key="a" * 32,
            scim_token="boot-token",
            scim_default_org_id=str(org_id),
        )
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_SCIM_TOKEN", "")
        try:
            principal = get_scim_principal(
                HTTPAuthorizationCredentials(scheme="Bearer", credentials="boot-token"),
                settings,
            )
            assert principal.organisation_id == org_id
        finally:
            store.clear_override("FARNA_CONTROL_SCIM_TOKEN")

    def _boot_settings(self, **extra: object) -> Any:
        from farna.settings import Settings

        values: dict[str, Any] = {
            "database_url": "postgresql+asyncpg://localhost/test",
            "secret_key": "a" * 32,
            "fernet_key": "a" * 32,
        }
        values.update(extra)
        return Settings(**values)

    def test_public_url_override_wins_in_frontend_url_resolver(self) -> None:
        """FAR-1159 prove-the-fix: a runtime FARNA_CONTROL_PUBLIC_URL override reaches
        the frontend-URL resolver; clearing it reverts to the boot Settings."""
        from farna.api.frontend_url import resolve_frontend_url
        from farna.core.runtime_config.store import get_runtime_config_store

        settings = self._boot_settings(public_url="https://boot.example.com")
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_PUBLIC_URL", "https://hot.example.com")
        try:
            # Fails without the bridge: the resolver would read Settings only.
            assert resolve_frontend_url(settings) == "https://hot.example.com"
        finally:
            store.clear_override("FARNA_CONTROL_PUBLIC_URL")
        assert resolve_frontend_url(settings) == "https://boot.example.com"

    def test_public_url_override_wins_in_hitl_run_link(self) -> None:
        """FAR-1159 prove-the-fix: the HITL email run link honours the override."""
        import uuid

        from farna.core.hitl_email_alerts import _run_link
        from farna.core.runtime_config.store import get_runtime_config_store

        settings = self._boot_settings(public_url="https://boot.example.com")
        run_id = uuid.uuid4()
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_PUBLIC_URL", "https://hot.example.com")
        try:
            # Fails without the bridge: the link would be built from Settings only.
            assert _run_link(settings, run_id) == f"https://hot.example.com/runs/{run_id}"
        finally:
            store.clear_override("FARNA_CONTROL_PUBLIC_URL")
        assert _run_link(settings, run_id) == f"https://boot.example.com/runs/{run_id}"

    def test_e2b_registration_gate_reads_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-1159 prove-the-fix: the build_hub registration gate resolves
        FARNA_CONTROL_E2B_API_KEY via the bridge — an override registers E2B with no
        env var, and clearing it fails closed (provider not registered)."""
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider import build_hub
        from farna.core.runtime_provider.e2b import E2BRuntimeProvider

        monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_DOCKER_HOST", raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_E2B_API_KEY", "hot-key")
        try:
            # Fails without the bridge: the gate reads os.environ directly.
            hub = build_hub()
            provider = hub.get("e2b")
            assert isinstance(provider, E2BRuntimeProvider)
            assert provider._api_key == "hot-key"
        finally:
            store.clear_override("FARNA_CONTROL_E2B_API_KEY")
        # Fail-closed after clear: no override, no env -> E2B not registered.
        assert build_hub().get("e2b") is None

    def test_e2b_constructor_reads_override_and_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-1159: the E2B provider constructor resolves the override and
        still refuses (typed ValueError) when no key exists at all."""
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.e2b import E2BRuntimeProvider

        monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)
        store = get_runtime_config_store()

        # Fail-closed: neither override nor env -> typed refusal.
        with pytest.raises(ValueError, match="E2B API key is required"):
            E2BRuntimeProvider()

        store.set_override("FARNA_CONTROL_E2B_API_KEY", "hot-key")
        try:
            # Fails without the bridge: the constructor reads os.environ only.
            provider = E2BRuntimeProvider()
            assert provider._api_key == "hot-key"
        finally:
            store.clear_override("FARNA_CONTROL_E2B_API_KEY")

        # Fail-closed again once the override is cleared.
        with pytest.raises(ValueError, match="E2B API key is required"):
            E2BRuntimeProvider()
