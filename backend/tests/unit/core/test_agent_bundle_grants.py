"""FAR-3521 - unit coverage for bundle grants, isolated bootstrap fetch and URL resolution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.agent_bundle_grants import (
    AGENT_BUNDLE_DIGEST_ENV,
    AGENT_BUNDLE_ERROR_ENV,
    AGENT_BUNDLE_PATH_ENV,
    AGENT_BUNDLE_TOKEN_ENV,
    AGENT_BUNDLE_VERSION_ENV,
    BOOTSTRAP_FETCH_SCRIPT,
    CONTROL_URL_ENV,
    AgentBundleBootstrap,
    AgentBundleGrantError,
    IssuedAgentBundleGrant,
    _bootstrap_error_path,
    _is_local_or_unspecified_host,
    _is_loopback_or_unspecified_address,
    _kill_bootstrap_process,
    _parse_legacy_ipv4_host,
    _read_bootstrap_error,
    _revoke_live_grants_in_session,
    _typed_bootstrap_error,
    active_dispatch_attempt_key,
    bundle_token_prefix,
    compute_agent_bundle_grant_ttl_seconds,
    generate_bundle_token,
    hash_bundle_token,
    prepare_agent_bundle_bootstrap,
    resolve_agent_bundle_control_url,
    run_agent_bundle_bootstrap_fetch,
)
from farna.core.credential_issuer import default_credential_issuer
from farna.db.runner_binding_constraints import is_reserved_env_var

_RUN_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_NODE_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
_VERSION_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")


def _grant() -> IssuedAgentBundleGrant:
    return IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=_RUN_ID,
        snapshot_id=uuid.uuid4(),
        node_id=_NODE_ID,
        attempt_id="run:r:node:n:1",
        agent_version_id=_VERSION_ID,
        bundle_digest="a" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret="abg_secret_token",
    )


def _bootstrap() -> AgentBundleBootstrap:
    grant = _grant()
    fetch_env = {
        CONTROL_URL_ENV: "https://control.example.test",
        AGENT_BUNDLE_TOKEN_ENV: grant.secret,
        AGENT_BUNDLE_VERSION_ENV: str(grant.agent_version_id),
        AGENT_BUNDLE_DIGEST_ENV: grant.bundle_digest,
        AGENT_BUNDLE_PATH_ENV: "/home/user/.farna/agent-bundle.json",
        "PATH": "/usr/bin",
    }
    return AgentBundleBootstrap(grant=grant, fetch_env=fetch_env)


def _patch_urls(
    monkeypatch: pytest.MonkeyPatch,
    *,
    public: str = "http://localhost:8000",
    bundle_url: str = "",
    egress_url: str = "",
) -> None:
    import farna.settings as settings_module

    settings = SimpleNamespace(public_url=public, agent_bundle_control_url=bundle_url, egress_broker_url=egress_url)
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    import farna.core.runtime_config.key_bridge as key_bridge

    monkeypatch.setattr(key_bridge, "get_public_url", lambda _settings: public)


def _patch_public_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    _patch_urls(monkeypatch, public=url)


class TestBundleTokens:
    def test_generated_token_is_prefixed_prefixed_hashable_and_prefix_matches(self) -> None:
        token, prefix, hashed = generate_bundle_token()
        assert token.startswith("abg_")
        assert len(token) == 36
        assert len(prefix) == 8
        assert token[4:12] == prefix
        assert hash_bundle_token(token) == hashed
        assert bundle_token_prefix(token) == prefix

    def test_malformed_tokens_have_no_prefix(self) -> None:
        for value in ("mk_abc", "abg_short", "abg_" + "a" * 31, "abg_" + "a" * 33, "abg_" + "a" * 31 + "!"):
            assert bundle_token_prefix(value) is None

    def test_issued_grant_and_bootstrap_repr_hide_secrets(self) -> None:
        issued = _grant()
        assert "abg_secret_token" not in repr(issued)
        bootstrap = _bootstrap()
        assert "abg_secret_token" not in repr(bootstrap)
        assert "abg_secret_token" not in repr(bootstrap.grant)


class TestActiveAttempt:
    def test_dispatching_and_script_markers_are_active(self) -> None:
        assert active_dispatch_attempt_key('{"state":"dispatching","attempt_key":"run:r:node:n:1"}') == "run:r:node:n:1"
        assert active_dispatch_attempt_key('{"state":"script_executing","attempt_key":"run:r:node:n:1"}') == "run:r:node:n:1"

    def test_cleared_or_invalid_marker_is_inactive(self) -> None:
        assert active_dispatch_attempt_key('{"state":"cleared_at_hitl"}') is None
        assert active_dispatch_attempt_key("not-json") is None
        assert active_dispatch_attempt_key(None) is None
        assert active_dispatch_attempt_key("[]") is None
        assert active_dispatch_attempt_key('{"state":"dispatching","attempt_key":""}') is None
        assert active_dispatch_attempt_key('{"state":"dispatching","attempt_key":5}') is None


class TestControlUrl:
    def test_public_https_url_is_returned_trimmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "https://control.example.test/")
        assert resolve_agent_bundle_control_url("e2b") == "https://control.example.test"

    def test_docker_rewrites_loopback_to_host_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "http://localhost:8000")
        assert resolve_agent_bundle_control_url("runner_docker") == "http://host.docker.internal:8000"

    def test_local_allows_loopback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "http://127.0.0.1:8000")
        assert resolve_agent_bundle_control_url("local") == "http://127.0.0.1:8000"

    def test_container_provider_refuses_loopback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "http://localhost:8000")
        for provider in ("e2b", "kubernetes", None):
            with pytest.raises(AgentBundleGrantError, match="agent_bundle_control_url_unreachable"):
                resolve_agent_bundle_control_url(provider)

    def test_e2b_uses_explicit_runner_reachable_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, public="http://localhost:8000", bundle_url="https://bundle.control.internal")
        assert resolve_agent_bundle_control_url("e2b") == "https://bundle.control.internal"

    def test_kubernetes_uses_explicit_private_service_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, public="http://localhost:8000", bundle_url="http://farna-control.default.svc.cluster.local:8000")
        assert resolve_agent_bundle_control_url("kubernetes") == "http://farna-control.default.svc.cluster.local:8000"

    def test_kubernetes_refuses_loopback_explicit_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, bundle_url="http://127.0.0.1:8000")
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_control_url_unreachable"):
            resolve_agent_bundle_control_url("kubernetes")

    def test_egress_broker_url_is_a_container_reachable_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, public="http://localhost:8000", egress_url="https://egress.control.internal/")
        assert resolve_agent_bundle_control_url("e2b") == "https://egress.control.internal"

    def test_docker_uses_docker_specific_broker_origin_over_global(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, public="https://control.example.test", egress_url="https://egress.control.internal")
        monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "http://backend:8000")
        assert resolve_agent_bundle_control_url("runner_docker") == "http://backend:8000"
        assert resolve_agent_bundle_control_url("e2b") == "https://egress.control.internal"

    def test_unmediated_docker_ignores_the_mediated_control_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, public="https://control.example.test")
        monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
        monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "http://backend:8000")
        assert resolve_agent_bundle_control_url("runner_docker") == "https://control.example.test"

    def test_docker_explicit_host_route_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_urls(monkeypatch, bundle_url="http://192.168.1.20:8000")
        assert resolve_agent_bundle_control_url("runner_docker") == "http://192.168.1.20:8000"

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "127.0.0.2",
            "127.255.255.254",
            "127.1",
            "2130706433",
            "0x7f000001",
            "017700000001",
            "::1",
            "localhost",
            "localhost.",
            "0.0.0.0",  # noqa: S104 - host input under test, not a bind address
            "::",
            "::ffff:127.0.0.1",
        ],
        ids=[
            "canonical-ipv4",
            "ipv4-low",
            "ipv4-high",
            "short-ipv4",
            "decimal-ipv4",
            "hex-ipv4",
            "octal-ipv4",
            "ipv6-loopback",
            "localhost",
            "localhost-fqdn",
            "ipv4-unspecified",
            "ipv6-unspecified",
            "ipv4-mapped-loopback",
        ],
    )
    @pytest.mark.parametrize("provider", ["e2b", "kubernetes", None], ids=["e2b", "kubernetes", "default-e2b"])
    def test_container_providers_refuse_every_local_or_unspecified_form(
        self,
        host: str,
        provider: str | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bracketed = f"[{host}]" if ":" in host else host
        _patch_urls(monkeypatch, public=f"http://{bracketed}:8000")
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_control_url_unreachable"):
            resolve_agent_bundle_control_url(provider)

    @pytest.mark.parametrize(
        "host",
        [
            "127.1",
            "2130706433",
            "0x7f000001",
            "localhost.",
            "0.0.0.0",  # noqa: S104 - host input under test, not a bind address
            "::",
        ],
        ids=["short-ipv4", "decimal-ipv4", "hex-ipv4", "localhost-fqdn", "ipv4-unspecified", "ipv6-unspecified"],
    )
    def test_docker_rewrites_every_local_or_unspecified_form(
        self,
        host: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bracketed = f"[{host}]" if ":" in host else host
        _patch_urls(monkeypatch, bundle_url=f"http://{bracketed}:8000")
        assert resolve_agent_bundle_control_url("runner_docker") == "http://host.docker.internal:8000"

    def test_url_with_credentials_or_bad_scheme_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for url, code in (
            ("https://user:pass@control.example.test", "agent_bundle_control_url_invalid"),
            ("ftp://control.example.test", "agent_bundle_control_url_invalid"),
            ("", "agent_bundle_control_url_missing"),
        ):
            _patch_public_url(monkeypatch, url)
            with pytest.raises(AgentBundleGrantError, match=code):
                resolve_agent_bundle_control_url("e2b")


class TestGrantTtl:
    def test_ttl_is_bounded_by_node_timeout_and_remaining_run(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        started = now - timedelta(seconds=100)
        ttl = compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=300, run_started_at=started, run_created_at=started, max_duration_seconds=1000, now=now)
        assert ttl == 360

    def test_remaining_run_budget_bounds_a_long_node_timeout(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        started = now - timedelta(seconds=350)
        ttl = compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=300, run_started_at=started, run_created_at=started, max_duration_seconds=360, now=now)
        assert ttl == 10

    def test_exhausted_or_missing_budget_fails_closed(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        started = now - timedelta(seconds=400)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_budget_exhausted"):
            compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=300, run_started_at=started, run_created_at=started, max_duration_seconds=360, now=now)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_budget_missing"):
            compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=300, run_started_at=started, run_created_at=started, max_duration_seconds=None, now=now)

    def test_naive_timestamps_and_missing_start_are_handled(self) -> None:
        naive_now = datetime(2026, 1, 1, 12, 0)
        naive_start = datetime(2026, 1, 1, 11, 59)
        ttl = compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=60, run_started_at=naive_start, run_created_at=None, max_duration_seconds=3600, now=naive_now)
        assert ttl == 120
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_start_missing"):
            compute_agent_bundle_grant_ttl_seconds(node_timeout_seconds=60, run_started_at=None, run_created_at=None, max_duration_seconds=3600, now=naive_now)


class TestIssuerAndBootstrap:
    async def test_issuer_refuses_without_session_factory(self) -> None:
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_grant_context_missing"):
            await default_credential_issuer().issue_agent_bundle_grant(
                session_factory=None,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id=_NODE_ID,
                attempt_id="run:r:node:n:1",
                agent_version_id=_VERSION_ID,
                sandbox_timeout=300,
            )

    async def test_issuer_wraps_mint_failure_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _boom(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("db offline")

        monkeypatch.setattr("farna.core.agent_bundle_grants.mint_agent_bundle_grant", _boom)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_grant_mint_failed"):
            await default_credential_issuer().issue_agent_bundle_grant(
                session_factory=lambda: None,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id=_NODE_ID,
                attempt_id="run:r:node:n:1",
                agent_version_id=_VERSION_ID,
                sandbox_timeout=300,
            )

    async def test_bootstrap_skips_unpinned_legacy_nodes(self) -> None:
        result = await prepare_agent_bundle_bootstrap(
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            attempt_id="run:r:node:n:1",
            agent_version_id=None,
            sandbox_timeout=300,
            provider_type="e2b",
        )
        assert result is None

    async def test_prepare_bootstrap_returns_fetch_channel_not_harness_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "https://control.example.test")
        issued = _grant()
        issuer = SimpleNamespace(issue_agent_bundle_grant=AsyncMock(return_value=issued))
        monkeypatch.setattr("farna.core.credential_issuer.default_credential_issuer", lambda: issuer)
        result = await prepare_agent_bundle_bootstrap(
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            attempt_id="run:r:node:n:1",
            agent_version_id=str(_VERSION_ID),
            sandbox_timeout=300,
            provider_type="e2b",
        )
        assert result is not None
        assert result.grant is issued
        assert result.fetch_env[AGENT_BUNDLE_TOKEN_ENV] == "abg_secret_token"
        assert result.fetch_env[CONTROL_URL_ENV] == "https://control.example.test"
        assert result.fetch_env[AGENT_BUNDLE_VERSION_ENV] == str(_VERSION_ID)
        assert result.fetch_env[AGENT_BUNDLE_DIGEST_ENV] == "a" * 64
        assert result.fetch_env[AGENT_BUNDLE_PATH_ENV] == result.bundle_path
        assert "abg_secret_token" not in repr(result)
        assert issuer.issue_agent_bundle_grant.await_args.kwargs["attempt_id"] == "run:r:node:n:1"

    async def test_prepare_bootstrap_refuses_pinned_node_without_session_factory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "https://control.example.test")
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_grant_context_missing"):
            await prepare_agent_bundle_bootstrap(
                session_factory=None,
                org_id=str(_ORG_ID),
                run_id=str(_RUN_ID),
                node_id=str(_NODE_ID),
                attempt_id="run:r:node:n:1",
                agent_version_id=str(_VERSION_ID),
                sandbox_timeout=300,
                provider_type="e2b",
            )

    def test_bundle_env_names_are_reserved(self) -> None:
        for name in (AGENT_BUNDLE_TOKEN_ENV, CONTROL_URL_ENV, AGENT_BUNDLE_VERSION_ENV, AGENT_BUNDLE_DIGEST_ENV, AGENT_BUNDLE_PATH_ENV):
            assert is_reserved_env_var(name)

    async def test_run_bootstrap_fetch_uses_env_only_and_maps_for_local_provider(self) -> None:
        bootstrap = _bootstrap()
        recorded: dict[str, object] = {}

        class _Process:
            exit_code = 0
            error = None

            @property
            def chunks(self):
                async def _gen():
                    yield SimpleNamespace(data="")
                    yield SimpleNamespace(data="ok")

                return _gen()

        class _Provider:
            def map_sandbox_env(self, provider_ref: str, environment: dict[str, str]) -> dict[str, str]:
                recorded["mapped_for"] = provider_ref
                return {**environment, AGENT_BUNDLE_PATH_ENV: "/mapped/agent-bundle.json"}

            async def exec_command_stream(self, provider_ref: str, command: list[str], *, environment: dict[str, str] | None = None):
                recorded["command"] = list(command)
                recorded["environment"] = dict(environment or {})
                return _Process()

        await run_agent_bundle_bootstrap_fetch(_Provider(), "sbx-1", bootstrap)
        command = recorded["command"]
        environment = recorded["environment"]
        joined = " ".join(command)
        assert "abg_secret_token" not in joined
        assert environment[AGENT_BUNDLE_TOKEN_ENV] == "abg_secret_token"
        assert recorded["mapped_for"] == "sbx-1"
        assert environment[AGENT_BUNDLE_PATH_ENV] == "/mapped/agent-bundle.json"
        assert command[:2] == ["python3", "-c"]

    async def test_run_bootstrap_fetch_maps_env_once_for_prefix_host_paths(self) -> None:
        bootstrap = _bootstrap()
        bootstrap.fetch_env[AGENT_BUNDLE_ERROR_ENV] = "/home/user/.farna/bootstrap-error.json"
        bootstrap.fetch_env["HOME"] = "/home/user"
        recorded: dict[str, object] = {}

        class _Process:
            exit_code = 0
            error = None

            @property
            def chunks(self):
                async def _gen():
                    yield SimpleNamespace(data="ok")

                return _gen()

        class _Provider:
            def map_sandbox_env(self, provider_ref: str, environment: dict[str, str]) -> dict[str, str]:
                mapped: dict[str, str] = {}
                for key, value in environment.items():
                    if value == "/home/user":
                        mapped[key] = "/workspace/host-home"
                    elif value.startswith("/home/user/"):
                        mapped[key] = "/workspace/host-home" + value[len("/home/user") :]
                    elif value.startswith("/workspace/"):
                        mapped[key] = "/workspace/host-home" + value[len("/workspace") :]
                    else:
                        mapped[key] = value
                return mapped

            async def exec_command_stream(self, provider_ref: str, command: list[str], *, environment: dict[str, str] | None = None):
                recorded["environment"] = dict(environment or {})
                return _Process()

        await run_agent_bundle_bootstrap_fetch(_Provider(), "sbx-prefix", bootstrap)
        environment = recorded["environment"]
        assert environment[AGENT_BUNDLE_PATH_ENV] == "/workspace/host-home/.farna/agent-bundle.json"
        assert environment["HOME"] == "/workspace/host-home"
        assert bootstrap.fetch_env[AGENT_BUNDLE_PATH_ENV] == "/workspace/host-home/.farna/agent-bundle.json"
        assert bootstrap.fetch_env["HOME"] == "/workspace/host-home"
        assert bootstrap.fetch_env[AGENT_BUNDLE_ERROR_ENV] == "/workspace/host-home/.farna/bootstrap-error.json"

    async def test_run_bootstrap_fetch_error_read_uses_persisted_mapped_error_path(self) -> None:
        bootstrap = _bootstrap()
        bootstrap.fetch_env[AGENT_BUNDLE_ERROR_ENV] = "/home/user/.farna/bootstrap-error.json"
        seen: list[str] = []

        class _ExitProcess:
            exit_code = 3
            error = None

            @property
            def chunks(self):
                async def _gen():
                    yield SimpleNamespace(data="failed")

                return _gen()

        class _Provider:
            def map_sandbox_env(self, provider_ref: str, environment: dict[str, str]) -> dict[str, str]:
                mapped: dict[str, str] = {}
                for key, value in environment.items():
                    if value.startswith("/home/user/"):
                        mapped[key] = "/workspace/host-home" + value[len("/home/user") :]
                    else:
                        mapped[key] = value
                return mapped

            async def exec_command_stream(self, provider_ref: str, command: list[str], *, environment: dict[str, str] | None = None):
                return _ExitProcess()

            async def exec_command(self, provider_ref: str, command: list[str], *, cmd_timeout: int | None = None):
                seen.append(" ".join(command))
                return SimpleNamespace(exit_code=0, stdout="", stderr="")

        with pytest.raises(AgentBundleGrantError, match="exit 3"):
            await run_agent_bundle_bootstrap_fetch(_Provider(), "sbx-prefix", bootstrap)
        assert any("/workspace/host-home/.farna/bootstrap-error.json" in command for command in seen)

    async def test_run_bootstrap_fetch_failure_branches(self) -> None:
        bootstrap = _bootstrap()

        class _ErrorProcess:
            exit_code = 0
            error = "stream exploded"

            @property
            def chunks(self):
                async def _gen():
                    return
                    yield None

                return _gen()

        class _Provider:
            def __init__(self, process=None, *, raise_error=None):
                self._process = process
                self._raise_error = raise_error

            async def exec_command_stream(self, provider_ref: str, command: list[str], *, environment: dict[str, str] | None = None):
                if self._raise_error is not None:
                    raise self._raise_error
                return self._process

        with pytest.raises(AgentBundleGrantError, match="agent_bundle_bootstrap_failed"):
            await run_agent_bundle_bootstrap_fetch(_Provider(_ErrorProcess()), "sbx", bootstrap)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_bootstrap_failed"):
            await run_agent_bundle_bootstrap_fetch(_Provider(raise_error=RuntimeError("spawn failed")), "sbx", bootstrap)
        with pytest.raises(asyncio.CancelledError):
            await run_agent_bundle_bootstrap_fetch(_Provider(raise_error=asyncio.CancelledError()), "sbx", bootstrap)

        class _ExitProcess:
            exit_code = 3
            error = None

            @property
            def chunks(self):
                async def _gen():
                    yield SimpleNamespace(data="agent_bundle_bootstrap: fetch_failed abg_secret_token")

                return _gen()

        with pytest.raises(AgentBundleGrantError) as exit_exc:
            await run_agent_bundle_bootstrap_fetch(_Provider(_ExitProcess()), "sbx", bootstrap)
        assert "exit 3" in str(exit_exc.value)
        assert "abg_secret_token" not in str(exit_exc.value)
        no_token_bootstrap = AgentBundleBootstrap(
            grant=bootstrap.grant,
            fetch_env={**bootstrap.fetch_env, AGENT_BUNDLE_TOKEN_ENV: ""},
        )
        with pytest.raises(AgentBundleGrantError, match="exit 3"):
            await run_agent_bundle_bootstrap_fetch(_Provider(_ExitProcess()), "sbx", no_token_bootstrap)

        class _TimeoutProcess:
            exit_code = None
            error = None
            killed = False

            @property
            def chunks(self):
                async def _gen():
                    await asyncio.sleep(5)
                    yield SimpleNamespace(data="late")

                return _gen()

            async def kill(self) -> None:
                self.killed = True

        timeout_process = _TimeoutProcess()
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_bootstrap_timeout"):
            await run_agent_bundle_bootstrap_fetch(_Provider(timeout_process), "sbx", bootstrap, timeout_seconds=0.01)
        assert timeout_process.killed

        class _CancelProcess:
            exit_code = None
            error = None
            killed = False

            @property
            def chunks(self):
                async def _gen():
                    raise asyncio.CancelledError
                    yield None

                return _gen()

            async def kill(self) -> None:
                self.killed = True

        cancel_process = _CancelProcess()
        with pytest.raises(asyncio.CancelledError):
            await run_agent_bundle_bootstrap_fetch(_Provider(cancel_process), "sbx", bootstrap)
        assert cancel_process.killed


class _BundleHandler(BaseHTTPRequestHandler):
    body = b"{}"
    status = 200

    def do_GET(self) -> None:
        if "Bearer good-token" not in self.headers.get("Authorization", ""):
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *_args: object) -> None:
        return


def _serve_bundle(body: bytes, *, status: int = 200) -> tuple[ThreadingHTTPServer, int]:
    handler = type("_Handler", (_BundleHandler,), {"body": body, "status": status})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_port


def test_bootstrap_fetch_script_writes_verified_bundle_without_token_leak(tmp_path) -> None:
    body = json.dumps({"schemaVersion": 1, "agentVersionId": "v1"}).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    server, port = _serve_bundle(body)
    target = tmp_path / "nested" / "agent-bundle.json"
    error_path = tmp_path / "errors" / "bootstrap-error.json"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "FARNA_BOOTSTRAP_ERROR_PATH": str(error_path),
        CONTROL_URL_ENV: f"http://127.0.0.1:{port}",
        AGENT_BUNDLE_TOKEN_ENV: "good-token",
        AGENT_BUNDLE_VERSION_ENV: "v1",
        AGENT_BUNDLE_DIGEST_ENV: digest,
        AGENT_BUNDLE_PATH_ENV: str(target),
    }
    try:
        completed = subprocess.run([sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT], env=env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - fixed test script and local fixture server
    finally:
        server.shutdown()
        server.server_close()
    assert completed.returncode == 0
    assert target.read_bytes() == body
    assert "good-token" not in target.read_text(encoding="utf-8")
    assert "good-token" not in completed.stdout
    assert "good-token" not in completed.stderr

    server, port = _serve_bundle(body)
    env = {**env, CONTROL_URL_ENV: f"http://127.0.0.1:{port}", AGENT_BUNDLE_DIGEST_ENV: "0" * 64, AGENT_BUNDLE_PATH_ENV: str(tmp_path / "wrong.json")}
    try:
        mismatch = subprocess.run([sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT], env=env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - fixed test script and local fixture server
    finally:
        server.shutdown()
        server.server_close()
    assert mismatch.returncode == 78
    assert "digest_mismatch" in mismatch.stderr
    assert "good-token" not in mismatch.stderr
    assert not (tmp_path / "wrong.json").exists()
    mismatch_error = json.loads(error_path.read_text(encoding="utf-8"))
    assert mismatch_error["error_code"] == "agent_bundle.digest_mismatch"

    missing_env = {k: v for k, v in env.items() if k not in {CONTROL_URL_ENV, AGENT_BUNDLE_TOKEN_ENV, AGENT_BUNDLE_VERSION_ENV, AGENT_BUNDLE_DIGEST_ENV}}
    missing_env["FARNA_BOOTSTRAP_ERROR_PATH"] = str(tmp_path / "missing-error.json")
    missing = subprocess.run([sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT], env=missing_env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - fixed test script
    assert missing.returncode == 78
    assert "missing_config" in missing.stderr
    assert json.loads((tmp_path / "missing-error.json").read_text(encoding="utf-8"))["error_code"] == "bootstrap.control_url_missing"

    server, port = _serve_bundle(body, status=500)
    env = {**env, "FARNA_BOOTSTRAP_ERROR_PATH": str(tmp_path / "bad-error.json"), CONTROL_URL_ENV: f"http://127.0.0.1:{port}", AGENT_BUNDLE_DIGEST_ENV: digest, AGENT_BUNDLE_PATH_ENV: str(tmp_path / "badstatus.json")}
    try:
        bad_status = subprocess.run([sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT], env=env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - fixed test script and local fixture server
    finally:
        server.shutdown()
        server.server_close()
    assert bad_status.returncode == 78
    assert json.loads((tmp_path / "bad-error.json").read_text(encoding="utf-8"))["error_code"] == "agent_bundle.unreachable"
    assert not (tmp_path / "badstatus.json").exists()


def test_bootstrap_fetch_script_wrong_token_maps_auth_failed_without_bundle(tmp_path) -> None:
    body = json.dumps({"schemaVersion": 1, "agentVersionId": "v1"}).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    server, port = _serve_bundle(body)
    target = tmp_path / "wrong-token" / "agent-bundle.json"
    error_path = tmp_path / "wrong-token" / "bootstrap-error.json"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "FARNA_BOOTSTRAP_ERROR_PATH": str(error_path),
        CONTROL_URL_ENV: f"http://127.0.0.1:{port}",
        AGENT_BUNDLE_TOKEN_ENV: "bad-token",
        AGENT_BUNDLE_VERSION_ENV: "v1",
        AGENT_BUNDLE_DIGEST_ENV: digest,
        AGENT_BUNDLE_PATH_ENV: str(target),
    }
    try:
        completed = subprocess.run([sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT], env=env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - fixed test script and local fixture server
    finally:
        server.shutdown()
        server.server_close()
    assert completed.returncode == 78
    assert "http_status" in completed.stderr
    assert "bad-token" not in completed.stderr
    payload = json.loads(error_path.read_text(encoding="utf-8"))
    assert payload["error_code"] == "agent_bundle.auth_failed"
    assert payload["detail"] == "401"
    assert "bad-token" not in error_path.read_text(encoding="utf-8")
    assert not target.exists()


def test_bootstrap_fetch_script_clears_stale_error_envelope_on_successful_retry(tmp_path) -> None:
    body = json.dumps({"schemaVersion": 1, "agentVersionId": "v1"}).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    server, port = _serve_bundle(body)
    target = tmp_path / "retry" / "agent-bundle.json"
    error_path = tmp_path / "retry" / "bootstrap-error.json"
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "FARNA_BOOTSTRAP_ERROR_PATH": str(error_path),
        CONTROL_URL_ENV: f"http://127.0.0.1:{port}",
        AGENT_BUNDLE_VERSION_ENV: "v1",
        AGENT_BUNDLE_DIGEST_ENV: digest,
        AGENT_BUNDLE_PATH_ENV: str(target),
    }
    try:
        failed = subprocess.run(  # noqa: S603 - fixed test script and local fixture server
            [sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT],
            env={**base_env, AGENT_BUNDLE_TOKEN_ENV: "bad-token"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert failed.returncode == 78
        assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == "agent_bundle.auth_failed"
        assert not target.exists()

        succeeded = subprocess.run(  # noqa: S603 - fixed test script and local fixture server
            [sys.executable, "-c", BOOTSTRAP_FETCH_SCRIPT],
            env={**base_env, AGENT_BUNDLE_TOKEN_ENV: "good-token"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert succeeded.returncode == 0, succeeded.stderr
    assert target.read_bytes() == body
    assert not error_path.exists()


class TestDispatchMarkerTeardown:
    async def test_dispatch_marker_clear_revokes_attempt_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.pipeline_engine import node_sandbox_commands as commands

        clear = AsyncMock()
        revoke = AsyncMock(return_value=1)
        monkeypatch.setattr(commands, "_sandbox_clear_dispatch_marker", clear)
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", revoke)
        ctx = commands._SandboxExecContext(
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            claim_lease="claim-token",
            sandbox_timeout=300,
            provider="e2b",
            attempt_key="run:r:node:n:1",
        )
        await commands._exec_clear_dispatch_marker(ctx)
        clear.assert_awaited_once()
        revoke.assert_awaited_once()
        assert revoke.await_args.kwargs["attempt_id"] == "run:r:node:n:1"
        assert revoke.await_args.kwargs["reason"] == "node_completed"

    async def test_marker_clear_failure_still_revokes_grant_and_reraises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.pipeline_engine import node_sandbox_commands as commands

        clear = AsyncMock(side_effect=RuntimeError("marker clear failed"))
        revoke = AsyncMock(return_value=1)
        monkeypatch.setattr(commands, "_sandbox_clear_dispatch_marker", clear)
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", revoke)
        ctx = commands._SandboxExecContext(
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            claim_lease="claim-token",
            sandbox_timeout=300,
            provider="e2b",
            attempt_key="run:r:node:n:1",
        )
        with pytest.raises(RuntimeError, match="marker clear failed"):
            await commands._exec_clear_dispatch_marker(ctx)
        revoke.assert_awaited_once()

    async def test_marker_clear_failure_wins_over_cancelled_revoke(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.pipeline_engine import node_sandbox_commands as commands

        monkeypatch.setattr(commands, "_sandbox_clear_dispatch_marker", AsyncMock(side_effect=RuntimeError("marker clear failed")))
        revoke = AsyncMock(side_effect=asyncio.CancelledError)
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", revoke)
        ctx = commands._SandboxExecContext(
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            claim_lease="claim-token",
            sandbox_timeout=300,
            provider="e2b",
            attempt_key="run:r:node:n:1",
        )
        with pytest.raises(RuntimeError, match="marker clear failed"):
            await commands._exec_clear_dispatch_marker(ctx)
        revoke.assert_awaited_once()

    async def test_revoke_live_grants_rejects_unknown_reason(self) -> None:
        from farna.core.agent_bundle_grants import AgentBundleGrantError as _Err

        class _Session:
            async def execute(self, _stmt):
                raise _Err("agent_bundle_unexpected")

        with pytest.raises(ValueError, match="unknown agent bundle grant revocation reason"):
            await _revoke_live_grants_in_session(_Session(), org_id=_ORG_ID, run_id=_RUN_ID, node_id=_NODE_ID, reason="bad")

    async def test_kill_bootstrap_process_handles_missing_kill_and_errors(self) -> None:
        class _NoKill:
            pass

        await _kill_bootstrap_process(_NoKill())

        class _RaisingKill:
            async def kill(self) -> None:
                raise RuntimeError("kill failed")

        await _kill_bootstrap_process(_RaisingKill())

        class _CancellingKill:
            async def kill(self) -> None:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _kill_bootstrap_process(_CancellingKill())


class TestTypedBootstrapErrorParsing:
    async def test_read_bootstrap_error_returns_dict_or_none(self) -> None:
        class _Provider:
            def __init__(self, stdout: object) -> None:
                self._stdout = stdout

            async def exec_command(self, *_args: object, **_kwargs: object):
                return SimpleNamespace(stdout=self._stdout)

        class ProviderUnreachableError(RuntimeError):
            pass

        class _RaisingProvider:
            def __init__(self, error: BaseException) -> None:
                self._error = error

            async def exec_command(self, *_args: object, **_kwargs: object):
                raise self._error

        assert await _read_bootstrap_error(_Provider('{"error_code": "agent_bundle.invalid"}'), "sbx", "/x") == {"error_code": "agent_bundle.invalid"}
        assert await _read_bootstrap_error(_Provider("[]"), "sbx", "/x") is None
        assert await _read_bootstrap_error(_Provider("not-json"), "sbx", "/x") is None
        assert await _read_bootstrap_error(object(), "sbx", "/x") is None
        assert await _read_bootstrap_error(_RaisingProvider(ProviderUnreachableError("provider down")), "sbx", "/x") is None
        with pytest.raises(asyncio.CancelledError):
            await _read_bootstrap_error(_RaisingProvider(asyncio.CancelledError()), "sbx", "/x")

    def test_bootstrap_error_path_prefers_env_and_falls_back_to_bundle_sibling(self) -> None:
        bootstrap = _bootstrap()
        assert _bootstrap_error_path(bootstrap).endswith("bootstrap-error.json")

        with_env = AgentBundleBootstrap(
            grant=bootstrap.grant,
            fetch_env={"FARNA_BOOTSTRAP_ERROR_PATH": "/tmp/custom-error.json"},
            bundle_path="/tmp/nested/bundle.json",
        )
        assert _bootstrap_error_path(with_env) == "/tmp/custom-error.json"

    def test_typed_bootstrap_error_maps_raw_codes_and_fallbacks(self) -> None:
        assert _typed_bootstrap_error(None, "exit 3: detail").code == "agent_bundle_bootstrap_failed"
        assert _typed_bootstrap_error({"error_code": "digest_mismatch", "detail": "d"}, "x").code == "agent_bundle.digest_mismatch"
        assert _typed_bootstrap_error({"error_code": "missing_config"}, "x").code == "bootstrap.control_url_missing"
        assert "x" in str(_typed_bootstrap_error({"error_code": "bootstrap.token_missing"}, "x"))
        assert "bad" in str(_typed_bootstrap_error({"error_code": "agent_bundle.invalid", "detail": "bad"}, "x"))
        assert _typed_bootstrap_error({"error_code": "token_missing"}, "x").code == "token_missing"


class TestHostClassificationHelpers:
    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("127.1", "127.0.0.1"),
            ("127.0.0.2", "127.0.0.2"),
            ("2130706433", "127.0.0.1"),
            ("0x7f000001", "127.0.0.1"),
            ("017700000001", "127.0.0.1"),
            ("0.0.0.0", "0.0.0.0"),  # noqa: S104 - host input under test
            ("127.1.2.3", "127.1.2.3"),
        ],
        ids=["short", "full", "decimal", "hex", "octal", "unspecified", "mixed"],
    )
    def test_parse_legacy_ipv4_host_accepts_numeric_forms(self, host: str, expected: str) -> None:
        parsed = _parse_legacy_ipv4_host(host)
        assert parsed is not None
        assert str(parsed) == expected

    @pytest.mark.parametrize(
        "host",
        [
            "",
            "127.0.0.1.5",
            "1..2",
            "not-an-ip",
            "127.0.0.256",
            "256.0.0.1",
            "4294967296",
            "-1",
            "127.0.0.1.1",
            "127.1.16777216",
            "127.0.0.4294967296",
            "fe80::1",
        ],
        ids=[
            "empty",
            "too-many-parts",
            "empty-part",
            "non-numeric",
            "final-octet-overflow",
            "first-octet-overflow",
            "single-decimal-overflow",
            "negative",
            "four-parts-with-trailing-dot-value",
            "two-part-overflow",
            "four-part-last-overflow",
            "ipv6",
        ],
    )
    def test_parse_legacy_ipv4_host_rejects_invalid(self, host: str) -> None:
        assert _parse_legacy_ipv4_host(host) is None

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("127.0.0.1", True),
            ("0.0.0.0", True),  # noqa: S104 - host input under test
            ("::1", True),
            ("::", True),
            ("::ffff:127.0.0.1", True),
            ("::ffff:0.0.0.0", True),
            ("192.168.1.1", False),
            ("not-an-ip", False),
        ],
        ids=[
            "loopback-v4",
            "unspecified-v4",
            "loopback-v6",
            "unspecified-v6",
            "mapped-loopback",
            "mapped-unspecified",
            "private",
            "invalid",
        ],
    )
    def test_is_loopback_or_unspecified_address(self, value: str, expected: bool) -> None:
        assert _is_loopback_or_unspecified_address(value) is expected

    def test_is_local_host_handles_dns_error_and_empty_results(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import socket as socket_mod

        assert _is_local_or_unspecified_host("   ") is False
        monkeypatch.setattr(socket_mod, "getaddrinfo", lambda *_args, **_kwargs: (_ for _ in ()).throw(socket_mod.gaierror("dns down")))
        assert _is_local_or_unspecified_host("unresolvable.invalid") is False
        monkeypatch.setattr(socket_mod, "getaddrinfo", lambda *_args, **_kwargs: [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", ())])
        assert _is_local_or_unspecified_host("empty-sockaddr.invalid") is False
        monkeypatch.setattr(
            socket_mod,
            "getaddrinfo",
            lambda *_args, **_kwargs: [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", ("127.0.0.1", 0))],
        )
        assert _is_local_or_unspecified_host("alias.invalid") is True
