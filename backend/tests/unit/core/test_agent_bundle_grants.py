"""FAR-3521 - unit coverage for bundle grant tokens, TTL, URL and env injection."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.agent_bundle_grants import (
    AGENT_BUNDLE_TOKEN_ENV,
    CONTROL_URL_ENV,
    AgentBundleGrantError,
    IssuedAgentBundleGrant,
    active_dispatch_attempt_key,
    bundle_token_prefix,
    compute_agent_bundle_grant_ttl_seconds,
    generate_bundle_token,
    hash_bundle_token,
    inject_agent_bundle_grant_env,
    resolve_agent_bundle_control_url,
)
from farna.core.credential_issuer import ModuloCredentialIssuer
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


def _patch_public_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    import farna.settings as settings_module

    monkeypatch.setattr(settings_module, "get_settings", lambda: SimpleNamespace(public_url=url))
    import farna.core.runtime_config.key_bridge as key_bridge

    monkeypatch.setattr(key_bridge, "get_public_url", lambda _settings: url)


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

    def test_issued_grant_repr_hides_secret(self) -> None:
        issued = _grant()
        assert "abg_secret_token" not in repr(issued)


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


class TestIssuerAndInjection:
    async def test_issuer_refuses_without_session_factory(self) -> None:
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_grant_context_missing"):
            await ModuloCredentialIssuer().issue_agent_bundle_grant(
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
            await ModuloCredentialIssuer().issue_agent_bundle_grant(
                session_factory=lambda: None,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id=_NODE_ID,
                attempt_id="run:r:node:n:1",
                agent_version_id=_VERSION_ID,
                sandbox_timeout=300,
            )

    async def test_injection_skips_unpinned_legacy_nodes(self) -> None:
        env: dict[str, str] = {}
        result = await inject_agent_bundle_grant_env(
            env,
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
        assert not env

    async def test_injection_sets_reserved_env_vars_for_a_pinned_node(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "https://control.example.test")
        issued = _grant()
        issuer = SimpleNamespace(issue_agent_bundle_grant=AsyncMock(return_value=issued))
        monkeypatch.setattr("farna.core.credential_issuer.default_credential_issuer", lambda: issuer)
        env = {AGENT_BUNDLE_TOKEN_ENV: "node-supplied", CONTROL_URL_ENV: "node-supplied"}
        result = await inject_agent_bundle_grant_env(
            env,
            session_factory=lambda: None,
            org_id=str(_ORG_ID),
            run_id=str(_RUN_ID),
            node_id=str(_NODE_ID),
            attempt_id="run:r:node:n:1",
            agent_version_id=str(_VERSION_ID),
            sandbox_timeout=300,
            provider_type="e2b",
        )
        assert result is issued
        assert env[AGENT_BUNDLE_TOKEN_ENV] == "abg_secret_token"
        assert env[CONTROL_URL_ENV] == "https://control.example.test"
        assert issuer.issue_agent_bundle_grant.await_args.kwargs["attempt_id"] == "run:r:node:n:1"

    async def test_injection_refuses_pinned_node_without_session_factory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_public_url(monkeypatch, "https://control.example.test")
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_grant_context_missing"):
            await inject_agent_bundle_grant_env(
                {},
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
        assert is_reserved_env_var(AGENT_BUNDLE_TOKEN_ENV)
        assert is_reserved_env_var(CONTROL_URL_ENV)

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
