"""Decision-model backing resolution and typed-judge callable (ADR 066 S3).

Covers the active-registry lookup, vault-secret loader, the async and sync
callable paths, error mapping (never a raw exception, never a leaked secret),
and the resolver's decision-model branch that needs no model-backend hub.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import farna.core.check_engine.typed_judge_backends as backing_mod
import farna.core.pipeline_engine.llm_judge as llm_judge
from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.check_engine.typed_judge import (
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeOutcome,
    JudgeVerdict,
)
from farna.core.check_engine.typed_judge_backends import (
    DecisionModelBackendRow,
    ResolvedDecisionModelBacking,
    build_decision_model_judge_callable,
    decision_model_backing,
    load_decision_model_credentials,
    resolve_decision_model_backend,
)
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO
from farna.db.models import Base
from farna.db.models.model_backend import ModelBackend
from farna.db.models.typed_judge_backend import TypedJudgeBackend

_SECRET = "sk-jev-secret-do-not-leak"


@pytest.fixture(autouse=True)
def _enable_typed_judge_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import feature_flags as ff

    monkeypatch.setattr(ff.FeatureFlagRegistry, "_overrides", {"typed_judge": True})
    monkeypatch.setattr(ff, "get_registry", lambda: ff.FeatureFlagRegistry(current_tier="community"))


@pytest.fixture
async def session() -> AsyncIterator[Any]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[ModelBackend.__table__, TypedJudgeBackend.__table__],
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _seed_decision_row(
    session: Any,
    *,
    org_id: uuid.UUID,
    name: str = "jev-judge",
    vendor: str = "jev",
    model_class: str = "system_one",
    credential_secret_key: str = "secretref://jev-key",
    base_url: str | None = "https://jev.example.test",
    status: str = "active",
) -> TypedJudgeBackend:
    row = TypedJudgeBackend(
        organisation_id=org_id,
        name=name,
        kind="decision_model",
        vendor=vendor,
        model_class=model_class,
        model_backend_id=None,
        credential_secret_key=credential_secret_key,
        base_url=base_url,
        cost_per_call_usd=None,
        status=status,
    )
    session.add(row)
    await session.flush()
    return row


def _typed_decision_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "answer_contract": "typed_questions",
        "field": "output",
        "backing": {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True},
        "questions": [
            {
                "id": "q1",
                "type": "noul",
                "instructions": "Is the answer good?",
                "weight": 1.0,
                "required": True,
            }
        ],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        "timeouts": {"per_question_seconds": 2, "per_definition_seconds": 40},
    }
    config.update(overrides)
    return config


def _check_def(org_id: uuid.UUID, config: dict[str, Any]) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=org_id,
        node_id="node-1",
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=config,
        failure_behaviour="warn",
    )


def _dto(org_id: uuid.UUID, config: dict[str, Any]) -> CheckDefDTO:
    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=org_id,
        name="judge",
        check_type="model_judge",
        config=config,
        failure_behaviour="warn",
    )


def _resolved(
    row_id: uuid.UUID | None = None,
    *,
    base_url: str | None = "https://jev.example.test",
    api_key: str = _SECRET,
) -> ResolvedDecisionModelBacking:
    return ResolvedDecisionModelBacking(
        row=DecisionModelBackendRow(
            id=row_id or uuid.uuid4(),
            vendor="jev",
            model_class="system_one",
            base_url=base_url,
        ),
        api_key=api_key,
    )


def _patch_loader(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[tuple[uuid.UUID, Any]]:
    calls: list[tuple[uuid.UUID, Any]] = []

    async def _fake(org_id: uuid.UUID, backing: Any) -> Any:
        calls.append((org_id, backing))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(backing_mod, "load_decision_model_credentials", _fake)
    return calls


def _patch_jev_judge(
    monkeypatch: pytest.MonkeyPatch,
    *,
    captured: list[dict[str, Any]] | None = None,
    exc: BaseException | None = None,
) -> list[dict[str, Any]]:
    calls = captured if captured is not None else []

    async def _fake(**kwargs: Any) -> JudgeVerdict:
        calls.append(kwargs)
        if exc is not None:
            raise exc
        return JudgeVerdict(
            outcome=JudgeOutcome.PASS,
            score=0.9,
            detail="",
            confidence=0.85,
            confidence_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            judge=kwargs["identity"],
        )

    monkeypatch.setattr("farna.core.check_engine.typed_judge_jev.judge_questions_with_jev", _fake)
    return calls


class _FakeSecretsBackend:
    def __init__(
        self,
        *,
        value: Any = _SECRET,
        exc: BaseException | None = None,
        organisation_scoped: bool = True,
    ) -> None:
        self.value = value
        self.exc = exc
        self.organisation_scoped = organisation_scoped
        self.keys: list[str] = []

    async def get_secret(self, key: str) -> Any:
        self.keys.append(key)
        if self.exc is not None:
            raise self.exc
        return self.value


@asynccontextmanager
async def _fake_background_session(org_id: uuid.UUID, session: Any, seen: list[uuid.UUID]) -> AsyncIterator[Any]:
    seen.append(org_id)
    yield session


def _patch_background(monkeypatch: pytest.MonkeyPatch, session: Any) -> list[uuid.UUID]:
    seen: list[uuid.UUID] = []

    def _factory(org_id: uuid.UUID) -> Any:
        return _fake_background_session(org_id, session, seen)

    monkeypatch.setattr("farna.db.background.background_session", _factory)
    return seen


def _patch_settings(monkeypatch: pytest.MonkeyPatch, *, multi_org_enabled: bool = False) -> None:
    monkeypatch.setattr(
        "farna.settings.get_settings",
        lambda: SimpleNamespace(fernet_key="fernet-key", multi_org_enabled=multi_org_enabled),
    )


def _patch_secrets(
    monkeypatch: pytest.MonkeyPatch,
    backend: _FakeSecretsBackend,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _factory(**kwargs: Any) -> _FakeSecretsBackend:
        captured.update(kwargs)
        return backend

    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", _factory)
    return captured


def _block_sdk_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = importlib.import_module

    def _import(name: str, package: str | None = None) -> Any:
        if name == "typesafe_sdk":
            raise ModuleNotFoundError("No module named 'typesafe_sdk'", name="typesafe_sdk")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _import)


# --------------------------------------------------------------------------- #
# Registry lookup + backing helpers                                           #
# --------------------------------------------------------------------------- #
class TestResolveDecisionModelBackend:
    async def test_returns_the_active_org_row_for_normalised_vendor_and_class(self, session: Any) -> None:
        org = uuid.uuid4()
        active = await _seed_decision_row(session, org_id=org, name="active")
        await _seed_decision_row(session, org_id=org, name="inactive", status="inactive")
        await _seed_decision_row(session, org_id=uuid.uuid4(), name="other-org")

        row = await resolve_decision_model_backend(
            session,
            org,
            vendor="JEV",
            model_class="SYSTEM_ONE",
        )

        assert row is not None
        assert row.id == active.id

    async def test_defaults_vendor_and_model_class_when_omitted(self, session: Any) -> None:
        org = uuid.uuid4()
        active = await _seed_decision_row(session, org_id=org)

        row = await resolve_decision_model_backend(session, org)

        assert row is not None
        assert row.id == active.id

    async def test_returns_none_when_no_active_row_exists(self, session: Any) -> None:
        org = uuid.uuid4()

        assert await resolve_decision_model_backend(session, org) is None

    async def test_rejects_ambiguous_active_rows(self) -> None:
        """The defensive ambiguity guard still refuses two active rows.

        The partial unique index now makes this state unreachable by a normal
        insert, so the resolver's guard is exercised with a query result that
        returns two rows.
        """
        org = uuid.uuid4()
        first = TypedJudgeBackend(
            organisation_id=org,
            name="first",
            kind="decision_model",
            vendor="jev",
            model_class="system_one",
            credential_secret_key="secretref://jev-key",
            status="active",
        )
        second = TypedJudgeBackend(
            organisation_id=org,
            name="second",
            kind="decision_model",
            vendor="jev",
            model_class="system_one",
            credential_secret_key="secretref://jev-key",
            status="active",
        )

        class _Result:
            def scalars(self) -> list[TypedJudgeBackend]:
                return [first, second]

        class _FakeSession:
            async def execute(self, stmt: Any) -> _Result:
                return _Result()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await resolve_decision_model_backend(_FakeSession(), org)  # type: ignore[arg-type]

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "ambiguous" in exc_info.value.detail

    @pytest.mark.parametrize(
        ("vendor", "model_class", "match"),
        [
            (5, None, "must be a non-empty string"),
            (" ", None, "must be a non-empty string"),
            ("acme", None, "unsupported decision-model vendor"),
            ("jev", "other", "unsupported decision-model model_class"),
        ],
        ids=["non-string", "blank", "unsupported-vendor", "unsupported-model-class"],
    )
    async def test_rejects_unsupported_or_malformed_backing_identifiers(
        self,
        session: Any,
        vendor: Any,
        model_class: Any,
        match: str,
    ) -> None:
        with pytest.raises(JudgeExecutionError) as exc_info:
            await resolve_decision_model_backend(
                session,
                uuid.uuid4(),
                vendor=vendor,
                model_class=model_class,
            )

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert match in exc_info.value.detail


class TestBackingHelpers:
    def test_decision_model_backing_selects_only_typed_decision_model_configs(self) -> None:
        backing = {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True}

        assert decision_model_backing(_typed_decision_config()) == backing
        assert decision_model_backing(_typed_decision_config(backing={"kind": "model_backend"})) is None
        assert decision_model_backing({"field": "output"}) is None
        assert decision_model_backing(_typed_decision_config(backing="not-a-dict")) is None
        assert decision_model_backing(None) is None


# --------------------------------------------------------------------------- #
# Credential loader                                                           #
# --------------------------------------------------------------------------- #
class TestLoadDecisionModelCredentials:
    async def test_resolves_the_active_row_and_reads_the_vault_secret(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row = await _seed_decision_row(session, org_id=org)
        seen_orgs = _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        secrets_backend = _FakeSecretsBackend(value=_SECRET)
        secrets_kwargs = _patch_secrets(monkeypatch, secrets_backend)

        resolved = await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert resolved.row.id == row.id
        assert resolved.row.vendor == "jev"
        assert resolved.row.model_class == "system_one"
        assert resolved.row.base_url == "https://jev.example.test"
        assert resolved.api_key == _SECRET
        assert secrets_backend.keys == ["jev-key"]
        assert secrets_kwargs["fernet_key"] == "fernet-key"
        assert secrets_kwargs["session"] is session
        assert seen_orgs == [org]
        assert _SECRET not in repr(resolved)

    async def test_a_missing_active_row_is_a_configuration_error(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend())

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "no active decision-model judge backend" in exc_info.value.detail
        assert _SECRET not in exc_info.value.detail

    async def test_a_blank_credential_reference_is_a_configuration_error(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend())

        async def _row_without_reference(*args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(id=uuid.uuid4(), credential_secret_key="", base_url=None)

        monkeypatch.setattr(backing_mod, "resolve_decision_model_backend", _row_without_reference)

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "no credential reference configured" in exc_info.value.detail

    async def test_an_invalid_credential_reference_is_a_configuration_error(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        await _seed_decision_row(session, org_id=org, credential_secret_key="not-a-vault-reference")
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend())

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "credential reference could not be resolved" in exc_info.value.detail

    async def test_a_missing_vault_key_is_a_configuration_error_without_the_secret(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        await _seed_decision_row(session, org_id=org)
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend(exc=KeyError("jev-key")))

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "credential reference could not be resolved" in exc_info.value.detail
        assert "not found" in exc_info.value.detail
        assert _SECRET not in exc_info.value.detail

    async def test_an_empty_vault_secret_is_a_configuration_error(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        await _seed_decision_row(session, org_id=org)
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend(value=""))

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "empty value" in exc_info.value.detail

    async def test_refuses_an_unscoped_backend_when_multi_org_is_enabled(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        await _seed_decision_row(session, org_id=org)
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch, multi_org_enabled=True)
        secrets_backend = _FakeSecretsBackend(value=_SECRET, organisation_scoped=False)
        _patch_secrets(monkeypatch, secrets_backend)

        with pytest.raises(JudgeExecutionError) as exc_info:
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "not organisation-scoped" in exc_info.value.detail
        assert _SECRET not in exc_info.value.detail
        assert not secrets_backend.keys

    async def test_cancellation_while_reading_the_vault_is_not_swallowed(self, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        await _seed_decision_row(session, org_id=org)
        _patch_background(monkeypatch, session)
        _patch_settings(monkeypatch)
        _patch_secrets(monkeypatch, _FakeSecretsBackend(exc=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError):
            await load_decision_model_credentials(org, {"kind": "decision_model", "vendor": "jev"})


# --------------------------------------------------------------------------- #
# Decision-model callable                                                     #
# --------------------------------------------------------------------------- #
class TestDecisionModelCallable:
    async def test_async_path_calls_jev_with_registry_identity_and_derived_confidence(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org = uuid.uuid4()
        row_id = uuid.uuid4()
        resolved = _resolved(row_id)
        loader_calls = _patch_loader(monkeypatch, resolved)
        captured = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config(confidence_kind="model_self_reported")
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        result = await judge.ajudge({"output": "agent output"}, check_def)

        assert loader_calls == [(org, config["backing"])]
        assert len(captured) == 1
        call = captured[0]
        assert call["api_key"] == _SECRET
        assert call["content"] == "agent output"
        assert call["questions"][0]["id"] == "q1"
        assert call["pass_rule"] == config["pass_rule"]
        assert call["identity"] == JudgeIdentity(
            mechanism="decision_model",
            judge_backend_id=str(row_id),
            vendor="jev",
            model=None,
        )
        assert call["base_url"] == resolved.row.base_url
        assert call["per_definition_seconds"] == pytest.approx(40.0)
        assert "confidence_kind" not in call
        assert result["confidence_kind"] == "vendor_claimed_calibrated"
        assert result["outcome"] == "pass"
        assert result["judge"]["mechanism"] == "decision_model"
        assert result["judge"]["vendor"] == "jev"
        assert result["judge"]["judge_backend_id"] == str(row_id)
        assert _SECRET not in json.dumps(result)

    def test_sync_path_bridges_through_run_coroutine_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row_id = uuid.uuid4()
        _patch_loader(monkeypatch, _resolved(row_id))
        captured = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        result = judge({"output": "agent output"}, check_def)

        assert len(captured) == 1
        assert result["outcome"] == "pass"
        assert result["confidence_kind"] == "vendor_claimed_calibrated"
        assert result["judge"]["judge_backend_id"] == str(row_id)

    async def test_a_tuple_resolution_is_accepted_and_absent_pass_rule_passes_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org = uuid.uuid4()
        row = DecisionModelBackendRow(
            id=uuid.uuid4(),
            vendor="jev",
            model_class="system_one",
            base_url=None,
        )
        _patch_loader(monkeypatch, (row, "sk-tuple-secret"))
        captured = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config()
        del config["pass_rule"]
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        result = await judge.ajudge({"output": "agent output"}, check_def)

        assert captured[0]["api_key"] == "sk-tuple-secret"
        assert captured[0]["pass_rule"] is None
        assert result["outcome"] == "pass"

    async def test_a_resolution_without_a_secret_is_configuration_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row = DecisionModelBackendRow(
            id=uuid.uuid4(),
            vendor="jev",
            model_class="system_one",
            base_url=None,
        )
        _patch_loader(monkeypatch, (row, ""))
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "credential is missing" in error.detail
        assert error.judge is not None
        assert error.judge.mechanism == "decision_model"

    async def test_a_missing_registry_row_is_configuration_error_with_decision_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org = uuid.uuid4()
        _patch_loader(
            monkeypatch,
            JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                "no active decision-model judge backend is registered",
            ),
        )
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "no active decision-model judge backend" in error.detail
        assert error.judge is not None
        assert error.judge.mechanism == "decision_model"
        assert error.judge.vendor == "jev"
        assert error.judge.judge_backend_id is None

    async def test_a_missing_registry_row_uses_the_default_vendor_for_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org = uuid.uuid4()
        _patch_loader(
            monkeypatch,
            JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                "no active decision-model judge backend is registered",
            ),
        )
        config = _typed_decision_config(backing={"kind": "decision_model", "allow_hosted_egress": True})
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        assert exc_info.value.judge is not None
        assert exc_info.value.judge.vendor == "jev"

    async def test_a_credential_loader_failure_is_a_configuration_error_without_raw_detail(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org = uuid.uuid4()
        _patch_loader(monkeypatch, RuntimeError(f"vault exploded {_SECRET}"))
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "could not be resolved" in error.detail
        assert "vault exploded" not in error.detail
        assert _SECRET not in error.detail
        assert error.judge is not None
        assert error.judge.mechanism == "decision_model"

    async def test_cancellation_during_resolution_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        _patch_loader(monkeypatch, asyncio.CancelledError())
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(asyncio.CancelledError):
            await judge.ajudge({"output": "agent output"}, check_def)

    async def test_an_adapter_judge_error_keeps_its_code_and_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        _patch_loader(monkeypatch, _resolved())
        adapter_identity = JudgeIdentity(
            mechanism="decision_model",
            judge_backend_id="adapter-backend",
            vendor="jev",
        )
        _patch_jev_judge(
            monkeypatch,
            exc=JudgeExecutionError(
                JudgeErrorCode.PROVIDER_AUTHENTICATION,
                "credential rejected",
                judge=adapter_identity,
            ),
        )
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.PROVIDER_AUTHENTICATION
        assert error.detail == "credential rejected"
        assert error.judge == adapter_identity

    async def test_an_unexpected_adapter_failure_maps_to_judge_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row_id = uuid.uuid4()
        _patch_loader(monkeypatch, _resolved(row_id))
        _patch_jev_judge(monkeypatch, exc=RuntimeError(f"adapter boom {_SECRET}"))
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_UNAVAILABLE
        assert "adapter boom" not in error.detail
        assert _SECRET not in error.detail
        assert error.judge is not None
        assert error.judge.judge_backend_id == str(row_id)

    @pytest.mark.parametrize(
        "backing",
        [
            {"kind": "decision_model", "vendor": "jev"},
            {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": False},
            {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": "true"},
            {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": 1},
        ],
        ids=["missing", "false", "string-true", "int-one"],
    )
    async def test_a_stored_config_without_a_boolean_hosted_egress_opt_in_is_refused_before_credentials_or_egress(
        self,
        monkeypatch: pytest.MonkeyPatch,
        backing: dict[str, Any],
    ) -> None:
        org = uuid.uuid4()
        loader_calls: list[tuple[uuid.UUID, Any]] = []

        async def _loader(org_id: uuid.UUID, given_backing: Any) -> Any:
            loader_calls.append((org_id, given_backing))
            raise AssertionError("credential resolution must not run without the hosted-egress opt-in")

        async def _resolve_flag(**kwargs: Any) -> bool:
            raise AssertionError("the flag lookup must not run before the hosted-egress opt-in check")

        monkeypatch.setattr(backing_mod, "load_decision_model_credentials", _loader)
        monkeypatch.setattr(backing_mod, "resolve_typed_judge", _resolve_flag)
        jev_calls = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config(backing=backing)
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(backing, org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "hosted" in error.detail
        assert "off the deployment" in error.detail
        assert "allow_hosted_egress" in error.detail
        assert error.judge is not None
        assert error.judge.mechanism == "decision_model"
        assert error.judge.vendor == "jev"
        assert not loader_calls
        assert not jev_calls

    def test_a_stored_config_without_the_opt_in_refuses_the_sync_path_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        loader_calls = _patch_loader(monkeypatch, _resolved())
        jev_calls = _patch_jev_judge(monkeypatch)
        backing = {"kind": "decision_model", "vendor": "jev"}
        check_def = _check_def(org, _typed_decision_config(backing=backing))

        judge = build_decision_model_judge_callable(backing, org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            judge({"output": "agent output"}, check_def)

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "allow_hosted_egress" in exc_info.value.detail
        assert not loader_calls
        assert not jev_calls

    async def test_the_typed_judge_flag_off_refuses_before_credentials_or_egress(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import feature_flags as ff

        monkeypatch.setattr(ff.FeatureFlagRegistry, "_overrides", {})
        org = uuid.uuid4()
        loader_calls = _patch_loader(monkeypatch, _resolved())
        jev_calls = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "typed_judge" in error.detail
        assert "not enabled" in error.detail
        assert not loader_calls
        assert not jev_calls

    def test_the_typed_judge_flag_off_refuses_the_sync_path_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import feature_flags as ff

        monkeypatch.setattr(ff.FeatureFlagRegistry, "_overrides", {})
        org = uuid.uuid4()
        loader_calls = _patch_loader(monkeypatch, _resolved())
        jev_calls = _patch_jev_judge(monkeypatch)
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            judge({"output": "agent output"}, check_def)

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert not loader_calls
        assert not jev_calls

    async def test_a_content_resolution_failure_gets_the_decision_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        config = _typed_decision_config(field="missing.field")
        check_def = _check_def(org, config)
        loader_calls = _patch_loader(monkeypatch, _resolved())

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert exc_info.value.judge is not None
        assert exc_info.value.judge.mechanism == "decision_model"
        assert not loader_calls

    async def test_absent_optional_sdk_fails_loudly_naming_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row_id = uuid.uuid4()
        _patch_loader(monkeypatch, _resolved(row_id))
        _block_sdk_import(monkeypatch)
        config = _typed_decision_config()
        check_def = _check_def(org, config)

        judge = build_decision_model_judge_callable(config["backing"], org_id=org)
        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge.ajudge({"output": "agent output"}, check_def)

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "optional 'jev' extra" in error.detail
        assert "farna-control[jev]" in error.detail
        assert _SECRET not in error.detail
        assert error.judge is not None
        assert error.judge.judge_backend_id == str(row_id)


# --------------------------------------------------------------------------- #
# Resolver wiring                                                             #
# --------------------------------------------------------------------------- #
class TestResolveModelJudgeCallableDecisionModel:
    def test_returns_a_working_callable_without_any_model_backend_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        row_id = uuid.uuid4()
        _patch_loader(monkeypatch, _resolved(row_id))
        captured = _patch_jev_judge(monkeypatch)

        def _hub_must_not_be_read() -> Any:
            raise AssertionError("a decision_model backing must not read the model backend hub")

        monkeypatch.setattr("farna.core.pipeline_engine.decorator.get_model_backend_hub", _hub_must_not_be_read)
        config = _typed_decision_config()
        dto = _dto(org, config)

        judge = llm_judge.resolve_model_judge_callable(dto)

        assert judge is not None
        result = judge({"output": "agent output"}, _check_def(org, config))
        assert len(captured) == 1
        assert result["outcome"] == "pass"
        assert result["judge"]["judge_backend_id"] == str(row_id)

    def test_resolution_uses_the_dtos_org_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        org = uuid.uuid4()
        loader_calls = _patch_loader(monkeypatch, _resolved())
        _patch_jev_judge(monkeypatch)
        dto = _dto(org, _typed_decision_config())

        judge = llm_judge.resolve_model_judge_callable(dto)

        assert judge is not None
        _ = judge({"output": "agent output"}, _check_def(org, _typed_decision_config()))
        assert loader_calls[0][0] == org
