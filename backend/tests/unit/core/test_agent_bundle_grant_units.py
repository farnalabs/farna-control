"""FAR-3521 - unit branch coverage for bundle grant service, route and wiring."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from farna.core import agent_bundle_grants as grants
from farna.core.agent_bundle_grants import (
    AGENT_BUNDLE_TOKEN_ENV,
    CONTROL_URL_ENV,
    AgentBundleFetchResult,
    AgentBundleGrantDeniedError,
    AgentBundleGrantError,
    _audit_denial,
    _validate_and_load_bundle,
    audit_agent_bundle_refusal,
    fetch_agent_bundle_with_grant,
    hash_bundle_token,
    mint_agent_bundle_grant,
    resolve_agent_bundle_grant_org,
    resolve_generic_api_key_org,
    revoke_agent_bundle_grant_sweep,
    revoke_agent_bundle_grants_for_attempt,
    revoke_agent_bundle_grants_for_attempt_with_factory,
    revoke_agent_bundle_grants_for_run,
)
from farna.core.credential_issuer import default_credential_issuer

_ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
_RUN = uuid.UUID("22222222-2222-2222-2222-222222222222")
_NODE = uuid.UUID("33333333-3333-3333-3333-333333333333")
_VER = uuid.UUID("44444444-4444-4444-4444-444444444444")
_SNAP = uuid.UUID("55555555-5555-5555-5555-555555555555")


def _valid_bundle_text(agent_version_id: uuid.UUID) -> str:
    from farna.core.agent_bundle import canonical_json

    return canonical_json(
        {
            "schemaVersion": 1,
            "agentId": "bundle-agent",
            "agentVersionId": str(agent_version_id),
            "harness": "opencodev1",
            "personaId": "builder",
            "modelId": "gpt-4o-mini",
            "files": [{"path": "personas/builder.yaml", "content": "name: builder\n"}],
        }
    )


class _Result:
    def __init__(self, *, scalar: Any = None, rowcount: int = 0, scalars_value: Any = None, first_value: Any = None) -> None:
        self._scalar = scalar
        self.rowcount = rowcount
        self._scalars = scalars_value
        self._first = first_value

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalar_one(self) -> Any:
        return self._scalar

    def scalars(self) -> Any:
        return self._scalars if self._scalars is not None else []

    def first(self) -> Any:
        return self._first


class _FakeSession:
    def __init__(self, results: list[_Result] | None = None) -> None:
        self._results = list(results or [])
        self.added: list[Any] = []
        self.flush_count = 0

    async def execute(self, _stmt: Any, _params: dict[str, Any] | None = None) -> _Result:
        if self._results:
            return self._results.pop(0)
        return _Result()

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        self.flush_count += 1


class _Begin:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FactorySession(_FakeSession):
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def begin(self) -> _Begin:
        return _Begin()


def _patch_background(monkeypatch: pytest.MonkeyPatch, sessions: list[_FakeSession]) -> None:
    @asynccontextmanager
    async def _bg(_org: Any, *, session_factory: Any = None):
        session = sessions.pop(0) if sessions else _FakeSession()
        yield session

    monkeypatch.setattr(grants, "background_session", _bg)


def _grant_row(**overrides: Any) -> SimpleNamespace:
    token = "abg_" + "a" * 32
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "run_id": _RUN,
        "snapshot_id": _SNAP,
        "node_id": _NODE,
        "attempt_id": "run:r:node:n:1",
        "agent_version_id": _VER,
        "bundle_digest": "a" * 64,
        "audience": "agent-bundle-fetch",
        "lookup_prefix": token[4:12],
        "hashed_secret": hash_bundle_token(token),
        "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        "revoked_at": None,
        "revoked_reason": None,
        "last_used_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _run_row(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": _RUN,
        "snapshot_id": _SNAP,
        "pipeline_id": uuid.UUID("66666666-6666-6666-6666-666666666666"),
        "status": "running",
        "started_at": datetime.now(UTC),
        "created_at": datetime.now(UTC),
        "sandbox_dispatch_state": '{"state":"dispatching","attempt_key":"run:r:node:n:1"}',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class TestMintBranches:
    async def test_mint_validates_identifiers_and_attempt(self) -> None:
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_org_invalid"):
            await mint_agent_bundle_grant(lambda: None, org_id="bad", run_id=_RUN, node_id=_NODE, attempt_id="a", agent_version_id=_VER, sandbox_timeout=60)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_invalid"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id="bad", node_id=_NODE, attempt_id="a", agent_version_id=_VER, sandbox_timeout=60)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_node_invalid"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id="bad", attempt_id="a", agent_version_id=_VER, sandbox_timeout=60)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_version_invalid"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="a", agent_version_id="bad", sandbox_timeout=60)
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_attempt_invalid"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="", agent_version_id=_VER, sandbox_timeout=60)

    @pytest.mark.parametrize(
        ("run", "expected"),
        [
            (None, "agent_bundle_run_missing"),
            (_run_row(status="complete"), "agent_bundle_run_terminal"),
            (_run_row(sandbox_dispatch_state='{"state":"cleared_at_hitl"}'), "agent_bundle_attempt_inactive"),
        ],
    )
    async def test_mint_refuses_missing_run_terminal_or_inactive_attempt(self, monkeypatch: pytest.MonkeyPatch, run: Any, expected: str) -> None:
        _patch_background(monkeypatch, [_FakeSession([_Result(scalar=run)])])
        with pytest.raises(AgentBundleGrantError, match=expected):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="run:r:node:n:1", agent_version_id=_VER, sandbox_timeout=60)

    @pytest.mark.parametrize(
        ("pin", "version", "expected"),
        [
            (None, None, "agent_bundle_pin_missing"),
            (SimpleNamespace(agent_version_id=uuid.uuid4(), bundle_digest="a" * 64), None, "agent_bundle_pin_mismatch"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), None, "agent_bundle_version_not_published"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), SimpleNamespace(status="draft", bundle_text="x", bundle_digest="a" * 64), "agent_bundle_version_not_published"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), SimpleNamespace(status="published", bundle_text=None, bundle_digest="a" * 64), "agent_bundle_text_missing"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), SimpleNamespace(status="published", bundle_text="x", bundle_digest=None), "agent_bundle_digest_mismatch"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), SimpleNamespace(status="published", bundle_text="x", bundle_digest="b" * 64), "agent_bundle_digest_mismatch"),
            (SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64), SimpleNamespace(status="published", bundle_text="x", bundle_digest="a" * 64), "agent_bundle_digest_mismatch"),
        ],
        ids=[
            "missing-pin",
            "pin-version-mismatch",
            "version-missing",
            "version-draft",
            "bundle-text-missing",
            "version-digest-missing",
            "version-digest-mismatch",
            "bytes-digest-mismatch",
        ],
    )
    async def test_mint_refuses_bad_pin_version_or_digest(self, monkeypatch: pytest.MonkeyPatch, pin: Any, version: Any, expected: str) -> None:
        _patch_background(
            monkeypatch,
            [
                _FakeSession(
                    [
                        _Result(scalar=_run_row()),
                        _Result(scalar=pin),
                        _Result(scalar=version),
                    ]
                )
            ],
        )
        with pytest.raises(AgentBundleGrantError, match=expected):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="run:r:node:n:1", agent_version_id=_VER, sandbox_timeout=60)

    async def test_mint_refuses_missing_or_exhausted_run_budget_and_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        text_value = "{}"
        digest = grants._sha256_hex(text_value)
        pin = SimpleNamespace(agent_version_id=_VER, bundle_digest=digest)
        version = SimpleNamespace(status="published", bundle_text=text_value, bundle_digest=digest)
        _patch_background(monkeypatch, [_FakeSession([_Result(scalar=_run_row()), _Result(scalar=pin), _Result(scalar=version), _Result(scalar=None)])])
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_budget_missing"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="run:r:node:n:1", agent_version_id=_VER, sandbox_timeout=60)

        old = datetime.now(UTC) - timedelta(hours=5)
        _patch_background(monkeypatch, [_FakeSession([_Result(scalar=_run_row(started_at=old)), _Result(scalar=pin), _Result(scalar=version), _Result(scalar=3600)])])
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_budget_exhausted"):
            await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="run:r:node:n:1", agent_version_id=_VER, sandbox_timeout=60)

        audit = AsyncMock()
        monkeypatch.setattr("farna.core.audit_logger.append_audit_event", audit)
        session = _FakeSession([_Result(scalar=_run_row()), _Result(scalar=pin), _Result(scalar=version), _Result(scalar=3600), _Result(rowcount=1)])
        _patch_background(monkeypatch, [session])
        issued = await mint_agent_bundle_grant(lambda: None, org_id=_ORG, run_id=_RUN, node_id=_NODE, attempt_id="run:r:node:n:1", agent_version_id=_VER, sandbox_timeout=60)
        assert issued.secret.startswith("abg_")
        assert issued.bundle_digest == digest
        assert len(session.added) == 1
        assert session.flush_count == 1
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["event_type"] == "agent_bundle_grant_minted"


class TestValidationBranches:
    async def test_invalid_token_fails_before_query(self) -> None:
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(_FakeSession(), org_id=_ORG, token="nope", version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason == "grant_invalid"
        assert exc.value.http_status == 401

    @pytest.mark.parametrize(
        ("grant_overrides", "expected"),
        [
            ({"revoked_at": datetime.now(UTC)}, "grant_revoked"),
            ({"expires_at": datetime.now(UTC) - timedelta(seconds=1)}, "grant_expired"),
            ({"audience": "other"}, "audience_mismatch"),
            ({"agent_version_id": uuid.uuid4()}, "version_mismatch"),
        ],
    )
    async def test_grant_claim_failures(self, grant_overrides: dict[str, Any], expected: str) -> None:
        token = "abg_" + "a" * 32
        grant = _grant_row(**grant_overrides)
        session = _FakeSession([_Result(scalar=grant)])
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason == expected

    async def test_missing_grant_and_hash_mismatch(self) -> None:
        token = "abg_" + "a" * 32
        with pytest.raises(AgentBundleGrantDeniedError) as missing:
            await _validate_and_load_bundle(_FakeSession([_Result(scalar=None)]), org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert missing.value.reason == "grant_invalid"
        with pytest.raises(AgentBundleGrantDeniedError) as mismatch:
            await _validate_and_load_bundle(_FakeSession([_Result(scalar=_grant_row(hashed_secret="0" * 64))]), org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert mismatch.value.reason == "grant_invalid"

    @pytest.mark.parametrize(
        "run_value",
        [None, _run_row(status="complete")],
    )
    async def test_inactive_run_is_denied(self, run_value: Any) -> None:
        token = "abg_" + "a" * 32
        session = _FakeSession([_Result(scalar=_grant_row()), _Result(scalar=run_value)])
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason == "run_inactive"

    async def test_attempt_and_pin_mismatch_branches(self) -> None:
        token = "abg_" + "a" * 32
        session = _FakeSession([_Result(scalar=_grant_row()), _Result(scalar=_run_row(sandbox_dispatch_state=None))])
        with pytest.raises(AgentBundleGrantDeniedError) as attempt:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert attempt.value.reason == "attempt_inactive"

        for pin in (
            None,
            SimpleNamespace(agent_version_id=uuid.uuid4(), bundle_digest="a" * 64),
            SimpleNamespace(agent_version_id=_VER, bundle_digest="b" * 64),
        ):
            session = _FakeSession([_Result(scalar=_grant_row()), _Result(scalar=_run_row()), _Result(scalar=pin)])
            with pytest.raises(AgentBundleGrantDeniedError) as pin_exc:
                await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
            assert pin_exc.value.reason == "snapshot_pin_mismatch"

    @pytest.mark.parametrize(
        "version_value",
        [
            None,
            SimpleNamespace(status="archived", bundle_text="x", bundle_digest="a" * 64),
            SimpleNamespace(status="published", bundle_text=None, bundle_digest="a" * 64),
            SimpleNamespace(status="published", bundle_text="x", bundle_digest="b" * 64),
            SimpleNamespace(status="published", bundle_text="{}", bundle_digest="a" * 64),
        ],
    )
    async def test_version_and_bundle_failure_branches(self, version_value: Any) -> None:
        token = "abg_" + "a" * 32
        results = [_Result(scalar=_grant_row()), _Result(scalar=_run_row()), _Result(scalar=SimpleNamespace(agent_version_id=_VER, bundle_digest="a" * 64)), _Result(scalar=version_value)]
        session = _FakeSession(results)
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason in {"version_not_published", "bundle_missing", "bundle_digest_mismatch"}

    async def test_valid_bundle_sets_last_used_and_returns_bytes(self) -> None:
        token = "abg_" + "a" * 32
        text_value = _valid_bundle_text(_VER)
        digest = grants._sha256_hex(text_value)
        grant = _grant_row(hashed_secret=hash_bundle_token(token), bundle_digest=digest)
        version = SimpleNamespace(status="published", bundle_text=text_value, bundle_digest=digest)
        session = _FakeSession(
            [
                _Result(scalar=grant),
                _Result(scalar=_run_row()),
                _Result(scalar=SimpleNamespace(agent_version_id=_VER, bundle_digest=digest)),
                _Result(scalar=version),
            ]
        )
        now = datetime.now(UTC)
        result = await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=now)
        assert result.bundle_bytes == text_value.encode("utf-8")
        assert result.bundle_digest == digest
        assert grant.last_used_at == now
        assert session.flush_count == 1

    @pytest.mark.parametrize(
        "bad_text",
        [
            "not-json",
            '{"schemaVersion":1}',
            '{"schemaVersion":1,"agentId":"bundle-agent","agentVersionId":"other-version","harness":"opencodev1","personaId":"builder","modelId":"gpt-4o-mini","files":[{"path":"personas/builder.yaml","content":"name: builder\\n"}]}',
        ],
        ids=["malformed-json", "missing-fields", "wrong-version-identity"],
    )
    async def test_invalid_bundle_bytes_are_denied_before_return(self, bad_text: str) -> None:
        token = "abg_" + "a" * 32
        digest = grants._sha256_hex(bad_text)
        grant = _grant_row(hashed_secret=hash_bundle_token(token), bundle_digest=digest)
        version = SimpleNamespace(status="published", bundle_text=bad_text, bundle_digest=digest)
        session = _FakeSession(
            [
                _Result(scalar=grant),
                _Result(scalar=_run_row()),
                _Result(scalar=SimpleNamespace(agent_version_id=_VER, bundle_digest=digest)),
                _Result(scalar=version),
            ]
        )
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason == "bundle_invalid"

    async def test_secret_reference_bundle_bytes_are_denied_before_return(self) -> None:
        from farna.core.agent_bundle import canonical_json

        token = "abg_" + "a" * 32
        bad_text = canonical_json(
            {
                "schemaVersion": 1,
                "agentId": "bundle-agent",
                "agentVersionId": str(_VER),
                "harness": "opencodev1",
                "personaId": "builder",
                "modelId": "gpt-4o-mini",
                "files": [{"path": "personas/builder.yaml", "content": "key: secretref://vault/key\n"}],
            }
        )
        digest = grants._sha256_hex(bad_text)
        grant = _grant_row(hashed_secret=hash_bundle_token(token), bundle_digest=digest)
        version = SimpleNamespace(status="published", bundle_text=bad_text, bundle_digest=digest)
        session = _FakeSession(
            [
                _Result(scalar=grant),
                _Result(scalar=_run_row()),
                _Result(scalar=SimpleNamespace(agent_version_id=_VER, bundle_digest=digest)),
                _Result(scalar=version),
            ]
        )
        with pytest.raises(AgentBundleGrantDeniedError) as exc:
            await _validate_and_load_bundle(session, org_id=_ORG, token=token, version_id=_VER, now=datetime.now(UTC))
        assert exc.value.reason == "bundle_invalid"


class TestFetchAuditRevokeAndLookupBranches:
    async def test_fetch_wrapper_success_and_denial(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = "abg_" + "a" * 32
        denial = AsyncMock()
        monkeypatch.setattr(grants, "_audit_denial", denial)
        audit = AsyncMock()
        monkeypatch.setattr("farna.core.audit_logger.append_audit_event", audit)
        result_value = AgentBundleFetchResult(
            bundle_bytes=b"{}",
            bundle_digest="a" * 64,
            grant_id=uuid.uuid4(),
            run_id=_RUN,
            snapshot_id=_SNAP,
            node_id=_NODE,
            attempt_id="run:r:node:n:1",
            agent_version_id=_VER,
        )
        validate = AsyncMock(return_value=result_value)
        monkeypatch.setattr(grants, "_validate_and_load_bundle", validate)
        _patch_background(monkeypatch, [_FakeSession()])
        result = await fetch_agent_bundle_with_grant(lambda: None, org_id=_ORG, token=token, version_id=_VER)
        assert result is result_value
        audit.assert_awaited_once()

        validate.side_effect = AgentBundleGrantDeniedError("grant_invalid", http_status=401)
        with pytest.raises(AgentBundleGrantDeniedError):
            await fetch_agent_bundle_with_grant(lambda: None, org_id=_ORG, token=token, version_id=_VER)
        denial.assert_awaited_once()

    async def test_audit_denial_success_failure_and_cancellation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        audit = AsyncMock()
        monkeypatch.setattr("farna.core.audit_logger.append_audit_event", audit)
        _patch_background(monkeypatch, [_FakeSession()])
        await _audit_denial(lambda: None, org_id=_ORG, version_id=_VER, payload={"reason": "x"})
        audit.assert_awaited_once()

        class _BoomContext:
            async def __aenter__(self) -> Any:
                raise RuntimeError("db down")

            async def __aexit__(self, *_args: object) -> bool:
                return False

        monkeypatch.setattr(grants, "background_session", lambda *_a, **_k: _BoomContext())
        await _audit_denial(lambda: None, org_id=_ORG, version_id=_VER, payload={"reason": "x"})

        class _CancelContext:
            async def __aenter__(self) -> Any:
                raise asyncio.CancelledError

            async def __aexit__(self, *_args: object) -> bool:
                return False

        monkeypatch.setattr(grants, "background_session", lambda *_a, **_k: _CancelContext())
        with pytest.raises(asyncio.CancelledError):
            await _audit_denial(lambda: None, org_id=_ORG, version_id=_VER, payload={"reason": "x"})

    async def test_audit_refusal_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        denial = AsyncMock()
        monkeypatch.setattr(grants, "_audit_denial", denial)
        await audit_agent_bundle_refusal(lambda: None, org_id=_ORG, version_id=_VER, reason="generic")
        denial.assert_awaited_once()

    async def test_revoke_functions_validate_reason_and_counts(self) -> None:
        session = _FakeSession([_Result(rowcount=2), _Result(rowcount=4), _Result(rowcount=5)])
        assert await revoke_agent_bundle_grants_for_attempt(session, org_id=_ORG, run_id=_RUN, attempt_id="a") == 2
        assert await revoke_agent_bundle_grants_for_run(session, org_id=_ORG, run_id=_RUN) == 4
        assert await revoke_agent_bundle_grants_for_run(session, org_id=_ORG, run_id=_RUN, reason="sweep") == 5
        with pytest.raises(ValueError, match="unknown agent bundle grant revocation reason"):
            await revoke_agent_bundle_grants_for_attempt(session, org_id=_ORG, run_id=_RUN, attempt_id="a", reason="bad")
        with pytest.raises(ValueError, match="unknown agent bundle grant revocation reason"):
            await revoke_agent_bundle_grants_for_run(session, org_id=_ORG, run_id=_RUN, reason="bad")
        odd_session = _FakeSession([_Result(rowcount=MagicMock())])
        assert await revoke_agent_bundle_grants_for_run(odd_session, org_id=_ORG, run_id=_RUN) == 0

    async def test_revoke_with_factory_handles_missing_context_and_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await revoke_agent_bundle_grants_for_attempt_with_factory(None, org_id=_ORG, run_id=_RUN, attempt_id="a") == 0
        assert await revoke_agent_bundle_grants_for_attempt_with_factory(lambda: None, org_id=_ORG, run_id=_RUN, attempt_id="") == 0
        assert await revoke_agent_bundle_grants_for_attempt_with_factory(lambda: None, org_id="bad", run_id=_RUN, attempt_id="a") == 0
        _patch_background(monkeypatch, [_FakeSession([_Result(rowcount=2)])])
        assert await revoke_agent_bundle_grants_for_attempt_with_factory(lambda: None, org_id=_ORG, run_id=_RUN, attempt_id="a") == 2

    async def test_resolve_grant_org_postgres_and_sqlite_branches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await resolve_agent_bundle_grant_org(lambda: _FactorySession(), "bad") is None
        token = "abg_" + "a" * 32
        monkeypatch.setattr("farna.db.crud.run.get_dialect_name", AsyncMock(return_value="postgresql"))
        factory = MagicMock(return_value=_FactorySession([_Result(scalar=str(_ORG))]))
        assert await resolve_agent_bundle_grant_org(factory, token) == _ORG
        factory = MagicMock(return_value=_FactorySession([_Result(scalar=None)]))
        assert await resolve_agent_bundle_grant_org(factory, token) is None
        monkeypatch.setattr("farna.db.crud.run.get_dialect_name", AsyncMock(return_value="sqlite"))
        factory = MagicMock(return_value=_FactorySession([_Result(first_value=(_ORG,))]))
        assert await resolve_agent_bundle_grant_org(factory, token) == _ORG
        factory = MagicMock(return_value=_FactorySession([_Result(first_value=None)]))
        assert await resolve_agent_bundle_grant_org(factory, token) is None

    async def test_resolve_generic_key_org_branches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await resolve_generic_api_key_org(lambda: None, "bad") is None
        assert await resolve_generic_api_key_org(lambda: None, "mk_short") is None
        token = "mk_" + "abcdefgh" + "x" * 32
        monkeypatch.setattr("farna.db.crud.run.get_dialect_name", AsyncMock(return_value="postgresql"))
        factory = MagicMock(return_value=_FactorySession([_Result(scalar=str(_ORG))]))
        assert await resolve_generic_api_key_org(factory, token) == _ORG
        factory = MagicMock(return_value=_FactorySession([_Result(scalar=None)]))
        assert await resolve_generic_api_key_org(factory, token) is None
        monkeypatch.setattr("farna.db.crud.run.get_dialect_name", AsyncMock(return_value="sqlite"))
        factory = MagicMock(return_value=_FactorySession([_Result(first_value=(_ORG,))]))
        assert await resolve_generic_api_key_org(factory, token) == _ORG
        factory = MagicMock(return_value=_FactorySession([_Result(first_value=None)]))
        assert await resolve_generic_api_key_org(factory, token) is None

    async def test_sweep_handles_org_list_error_and_self_selection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        @asynccontextmanager
        async def _null_org(_org: Any):
            yield None

        real_background_session = grants.background_session
        monkeypatch.setattr("farna.core.cron_helpers._bound_org", _null_org)
        _patch_background(monkeypatch, [_FakeSession([_Result(rowcount=3)])])
        outcome = await revoke_agent_bundle_grant_sweep(lambda: None, org_ids=[_ORG])
        assert outcome == {"scanned": 3, "revoked": 3, "errors": 0}

        _patch_background(monkeypatch, [])
        outcome = await revoke_agent_bundle_grant_sweep(lambda: None, org_ids=[_ORG], budget_seconds=-1)
        assert outcome == {"scanned": 0, "revoked": 0, "errors": 0}

        class _ExplodingContext:
            async def __aenter__(self) -> Any:
                raise RuntimeError("boom")

            async def __aexit__(self, *_args: object) -> bool:
                return False

        class _CancelledContext:
            async def __aenter__(self) -> Any:
                raise asyncio.CancelledError

            async def __aexit__(self, *_args: object) -> bool:
                return False

        monkeypatch.setattr(grants, "background_session", lambda *_a, **_k: _ExplodingContext())
        outcome = await revoke_agent_bundle_grant_sweep(lambda: None, org_ids=[_ORG])
        assert outcome["errors"] == 1

        monkeypatch.setattr(grants, "background_session", lambda *_a, **_k: _CancelledContext())
        with pytest.raises(asyncio.CancelledError):
            await revoke_agent_bundle_grant_sweep(lambda: None, org_ids=[_ORG])

        monkeypatch.setattr("farna.core.cron_helpers._bound_org", _null_org)
        _patch_background(monkeypatch, [_FakeSession([_Result(rowcount=0)])])
        org_result = _Result(scalars_value=[_ORG])
        factory = MagicMock(return_value=_FactorySession([org_result]))
        outcome = await revoke_agent_bundle_grant_sweep(factory)
        assert outcome["errors"] == 0

        def _failing_factory() -> Any:
            raise RuntimeError("factory down")

        monkeypatch.setattr(grants, "background_session", real_background_session)
        outcome = await revoke_agent_bundle_grant_sweep(_failing_factory, org_ids=[_ORG])
        assert outcome["errors"] == 1
        outcome = await revoke_agent_bundle_grant_sweep(_failing_factory)
        assert outcome["errors"] == 1


class TestIssuerRouteAndWiringBranches:
    async def test_issuer_success_and_cancellation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        issued = SimpleNamespace(secret="abg_" + "a" * 32)
        monkeypatch.setattr("farna.core.agent_bundle_grants.mint_agent_bundle_grant", AsyncMock(return_value=issued))
        result = await default_credential_issuer().issue_agent_bundle_grant(
            session_factory=lambda: None,
            org_id=_ORG,
            run_id=_RUN,
            node_id=_NODE,
            attempt_id="a",
            agent_version_id=_VER,
            sandbox_timeout=60,
        )
        assert result is issued
        monkeypatch.setattr("farna.core.agent_bundle_grants.mint_agent_bundle_grant", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await default_credential_issuer().issue_agent_bundle_grant(
                session_factory=lambda: None,
                org_id=_ORG,
                run_id=_RUN,
                node_id=_NODE,
                attempt_id="a",
                agent_version_id=_VER,
                sandbox_timeout=60,
            )
        monkeypatch.setattr("farna.core.agent_bundle_grants.mint_agent_bundle_grant", AsyncMock(side_effect=AgentBundleGrantError("agent_bundle_pin_missing")))
        with pytest.raises(AgentBundleGrantError, match="agent_bundle_pin_missing"):
            await default_credential_issuer().issue_agent_bundle_grant(
                session_factory=lambda: None,
                org_id=_ORG,
                run_id=_RUN,
                node_id=_NODE,
                attempt_id="a",
                agent_version_id=_VER,
                sandbox_timeout=60,
            )

    async def test_route_require_grant_branches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.routes import agent_bundles

        with pytest.raises(HTTPException) as missing:
            await agent_bundles.require_agent_bundle_grant("", version_id=_VER, factory=lambda: None)
        assert missing.value.status_code == 401

        audit = AsyncMock()
        monkeypatch.setattr(agent_bundles, "audit_agent_bundle_refusal", audit)
        monkeypatch.setattr(agent_bundles, "resolve_generic_api_key_org", AsyncMock(return_value=_ORG))
        with pytest.raises(HTTPException) as generic:
            await agent_bundles.require_agent_bundle_grant("mk_key", version_id=_VER, factory=lambda: None)
        assert generic.value.status_code == 403
        audit.assert_awaited_once()

        monkeypatch.setattr(agent_bundles, "resolve_generic_api_key_org", AsyncMock(side_effect=RuntimeError("boom")))
        with pytest.raises(HTTPException) as generic_err:
            await agent_bundles.require_agent_bundle_grant("mk_key", version_id=_VER, factory=lambda: None)
        assert generic_err.value.status_code == 403

        with pytest.raises(HTTPException) as non_grant:
            await agent_bundles.require_agent_bundle_grant("eyJ.jwt.token", version_id=_VER, factory=lambda: None)
        assert non_grant.value.status_code == 403

        with pytest.raises(HTTPException) as malformed:
            await agent_bundles.require_agent_bundle_grant("abg_short", version_id=_VER, factory=lambda: None)
        assert malformed.value.status_code == 401

        monkeypatch.setattr(agent_bundles, "resolve_agent_bundle_grant_org", AsyncMock(return_value=None))
        with pytest.raises(HTTPException) as unknown:
            await agent_bundles.require_agent_bundle_grant("abg_" + "a" * 32, version_id=_VER, factory=lambda: None)
        assert unknown.value.status_code == 401

        monkeypatch.setattr(agent_bundles, "resolve_agent_bundle_grant_org", AsyncMock(side_effect=RuntimeError("db down")))
        with pytest.raises(HTTPException) as lookup_failed:
            await agent_bundles.require_agent_bundle_grant("abg_" + "a" * 32, version_id=_VER, factory=lambda: None)
        assert lookup_failed.value.status_code == 503

        monkeypatch.setattr(agent_bundles, "resolve_agent_bundle_grant_org", AsyncMock(return_value=_ORG))
        assert await agent_bundles.require_agent_bundle_grant("abg_" + "a" * 32, version_id=_VER, factory=lambda: None) == _ORG

    async def test_route_endpoint_success_and_denied_mapping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.routes import agent_bundles

        monkeypatch.setattr(agent_bundles, "require_agent_bundle_grant", AsyncMock(return_value=_ORG))
        result = AgentBundleFetchResult(
            bundle_bytes=b"{}",
            bundle_digest="a" * 64,
            grant_id=uuid.uuid4(),
            run_id=_RUN,
            snapshot_id=_SNAP,
            node_id=_NODE,
            attempt_id="a",
            agent_version_id=_VER,
        )
        monkeypatch.setattr(agent_bundles, "fetch_agent_bundle_with_grant", AsyncMock(return_value=result))
        response = await agent_bundles.get_agent_version_bundle(_VER, credentials=SimpleNamespace(credentials="abg_" + "a" * 32), factory=lambda: None)
        assert response.body == b"{}"
        assert response.headers["x-farna-bundle-digest"] == "a" * 64

        monkeypatch.setattr(agent_bundles, "fetch_agent_bundle_with_grant", AsyncMock(side_effect=AgentBundleGrantDeniedError("grant_revoked", http_status=401)))
        with pytest.raises(HTTPException) as denied_401:
            await agent_bundles.get_agent_version_bundle(_VER, credentials=SimpleNamespace(credentials="abg_" + "a" * 32), factory=lambda: None)
        assert denied_401.value.status_code == 401

        monkeypatch.setattr(agent_bundles, "fetch_agent_bundle_with_grant", AsyncMock(side_effect=AgentBundleGrantDeniedError("snapshot_pin_mismatch")))
        with pytest.raises(HTTPException) as denied_403:
            await agent_bundles.get_agent_version_bundle(_VER, credentials=None, factory=lambda: None)
        assert denied_403.value.status_code == 403

    async def test_node_sandbox_bootstrap_helper_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.pipeline_engine import node_sandbox_commands as commands

        sentinel = object()
        prepare = AsyncMock(return_value=sentinel)
        monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", prepare)
        ctx = commands._SandboxExecContext(
            session_factory=lambda: None,
            org_id=str(_ORG),
            run_id=str(_RUN),
            node_id=str(_NODE),
            claim_lease="token",
            sandbox_timeout=60,
            provider="e2b",
            attempt_key="run:r:node:n:1",
        )
        result = await commands._exec_issue_agent_bundle_bootstrap(ctx, agent_version_id=str(_VER))
        assert result is sentinel
        prepare.assert_awaited_once()
        assert prepare.await_args.kwargs["agent_version_id"] == str(_VER)

    async def test_dispatch_marker_clear_logs_revoke_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.pipeline_engine import node_sandbox_commands as commands

        monkeypatch.setattr(commands, "_sandbox_clear_dispatch_marker", AsyncMock())
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", AsyncMock(side_effect=RuntimeError("boom")))
        ctx = commands._SandboxExecContext(
            session_factory=lambda: None,
            org_id=str(_ORG),
            run_id=str(_RUN),
            node_id=str(_NODE),
            claim_lease="token",
            sandbox_timeout=60,
            provider="e2b",
            attempt_key="run:r:node:n:1",
        )
        await commands._exec_clear_dispatch_marker(ctx)
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await commands._exec_clear_dispatch_marker(ctx)
        monkeypatch.setattr(commands, "_sandbox_clear_dispatch_marker", AsyncMock(side_effect=asyncio.CancelledError))
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", AsyncMock(return_value=1))
        with pytest.raises(asyncio.CancelledError):
            await commands._exec_clear_dispatch_marker(ctx)

    async def test_run_teardown_revoke_credentials_combines_keys_and_grants(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import run_teardown

        monkeypatch.setattr("farna.auth.api_key.revoke_run_api_key", AsyncMock(return_value=2))
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_run", AsyncMock(return_value=3))
        monkeypatch.setattr("farna.db.rls.set_rls_org", AsyncMock())
        monkeypatch.setattr("farna.db.rls.set_rls_execution_context", AsyncMock())
        session = _FactorySession()
        count = await run_teardown._revoke_credentials(run_id=_RUN, org_id=_ORG, session_factory=MagicMock(return_value=session))
        assert count == 5

    async def test_runner_dispatch_teardown_revokes_attempt_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.bundled_runner import runner_dispatch

        revoke = AsyncMock(return_value=1)
        monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grants_for_attempt_with_factory", revoke)
        route = SimpleNamespace(provider=None, hub=None)
        await runner_dispatch._teardown_and_clear(
            route=route,
            session_factory=lambda: None,
            state={},
            run_id=str(_RUN),
            org_id=str(_ORG),
            _attempt_key="run:r:node:n:1",
            dispatch_marker_set=False,
        )
        revoke.assert_awaited_once()

    def test_get_shared_session_factory_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api import dependencies

        sentinel = object()
        monkeypatch.setattr(dependencies, "get_or_create_session_factory", lambda engine: sentinel)
        assert dependencies.get_shared_session_factory(engine=object()) is sentinel
        assert AGENT_BUNDLE_TOKEN_ENV != CONTROL_URL_ENV
