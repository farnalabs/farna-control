"""Unit tests for the FAR-1652 shared model-judge resolver and sync bridge.

``llm_judge.py`` owns the resolver both check call sites share plus the two
bounds that keep a hung judge from wedging a run.  The gate-level tests in
``test_hitl_review_llm_judge.py`` prove the end-to-end behaviour; this module
pins the branches they do not reach:

* the malformed ``model_backend_id`` fail-closed judge,
* the non-JSON response fallback,
* ``resolve_model_judge_callable``'s ``None`` guards (non-judge check, absent hub),
* the caller-side bridge timeout's two arms — a still-queued future is
  cancelled and its coroutine closed, while an already-running future is left
  to the inner :func:`invoke_backend` bound.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage

import farna.core.pipeline_engine.llm_judge as llm_judge
from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.check_engine.typed_judge import JudgeErrorCode, JudgeExecutionError


class _FakeBackend:
    """Fake model backend whose invoke() returns the configured content."""

    def __init__(self, content: str) -> None:
        self._content = content

    async def invoke(self, messages: list[Any], **kwargs: Any) -> AIMessage:
        return AIMessage(content=self._content)


class _FakeHub:
    """Fake ModelBackendHub returning a single fake backend."""

    def __init__(self, content: str) -> None:
        self._backend = _FakeBackend(content)

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> _FakeBackend:
        return self._backend


def _decision_model_backed_typed_config() -> dict[str, Any]:
    return {
        "answer_contract": "typed_questions",
        "field": "content",
        "backing": {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True},
        "questions": [{"id": "q", "type": "noul", "weight": 1.0, "required": True}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
    }


def _make_check_def(
    *,
    check_type: CheckType = CheckType.MODEL_JUDGE,
    config: dict[str, Any] | None = None,
) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_id="n1",
        name="judge-quality",
        check_type=check_type,
        config=config or {"field": "content"},
        failure_behaviour="warn",
    )


# ---------------------------------------------------------------------------
# build_model_judge_callable: configuration + response failure branches
# ---------------------------------------------------------------------------


def test_malformed_model_backend_id_is_a_configuration_error() -> None:
    """A non-UUID ``model_backend_id`` yields a coded configuration error.

    It never raises out of the check loop uncaught — the engine turns the coded
    error into ``outcome=error`` (no verdict), so sibling checks still run.
    """
    judge = llm_judge.build_model_judge_callable(_FakeHub("ignored"), "not-a-uuid")

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "malformed" in exc_info.value.detail
    assert "not-a-uuid" in exc_info.value.detail


def test_non_json_response_is_a_malformed_response_error() -> None:
    """Prose (not JSON) is a malformed response with no verdict.

    The raw model text is never copied into the human-readable detail — the
    detail carries the instrument failure, not the payload.
    """
    judge = llm_judge.build_model_judge_callable(
        _FakeHub("this is not json"),
        str(uuid.uuid4()),
    )

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE
    assert "non-JSON" in exc_info.value.detail
    assert "this is not json" not in exc_info.value.detail


@pytest.mark.parametrize(
    "raw_response",
    [
        '{"passed": "false", "score": 1.0}',
        '{"passed": "no", "score": 1.0}',
        '{"passed": "False", "score": 1.0}',
        '{"passed": "0", "score": 1.0}',
    ],
)
def test_non_boolean_passed_is_a_malformed_response(raw_response: str) -> None:
    """A JSON string that looks falsy is truthy in Python — never coerce it."""
    judge = llm_judge.build_model_judge_callable(_FakeHub(raw_response), str(uuid.uuid4()))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE


def test_response_detail_null_is_coerced_to_empty_string() -> None:
    """A JSON verdict with ``detail: null`` must not surface a ``None`` detail."""
    judge = llm_judge.build_model_judge_callable(
        _FakeHub('{"passed": true, "score": 1.0, "detail": null}'),
        str(uuid.uuid4()),
    )

    result = judge({"content": "some output"}, _make_check_def())

    assert result["passed"] is True
    assert not result["detail"]


# ---------------------------------------------------------------------------
# resolve_model_judge_callable: the None guards
# ---------------------------------------------------------------------------


def test_resolve_model_judge_returns_none_for_non_judge_check() -> None:
    """A non-model_judge check never resolves a judge, even with a backend id."""
    check_def = _make_check_def(
        check_type=CheckType.REGEX,
        config={"field": "content", "model_backend_id": str(uuid.uuid4())},
    )

    assert llm_judge.resolve_model_judge_callable(check_def) is None


def test_resolve_model_judge_returns_none_when_hub_unavailable() -> None:
    """A model_judge check with no ambient ModelBackendHub resolves to ``None``
    (the caller then fails the check closed, pre-existing behaviour)."""
    check_def = _make_check_def(
        config={"field": "content", "model_backend_id": str(uuid.uuid4())},
    )

    with patch(
        "farna.core.pipeline_engine.decorator.get_model_backend_hub",
        return_value=None,
    ):
        assert llm_judge.resolve_model_judge_callable(check_def) is None


def test_resolve_model_judge_builds_callable_when_hub_present() -> None:
    """With an ambient hub, the resolver returns a working judge backed by it."""
    check_def = _make_check_def(
        config={"field": "content", "model_backend_id": str(uuid.uuid4())},
    )
    hub = _FakeHub('{"passed": true, "score": 0.9, "detail": "ok"}')

    with patch(
        "farna.core.pipeline_engine.decorator.get_model_backend_hub",
        return_value=hub,
    ):
        judge = llm_judge.resolve_model_judge_callable(check_def)

    assert judge is not None
    result = judge({"content": "some output"}, check_def)
    assert result["passed"] is True
    assert result["score"] == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# run_coroutine_sync: the two arms of the caller-side bridge timeout
# ---------------------------------------------------------------------------


class _FakeFuture:
    """Future stub that always reports a caller-side timeout."""

    def __init__(self, *, done: bool, cancellable: bool) -> None:
        self._done = done
        self._cancellable = cancellable
        self.cancelled = False

    def result(self, timeout: float | None = None) -> Any:
        raise TimeoutError("bridge bound fired")

    def done(self) -> bool:
        return self._done

    def cancel(self) -> bool:
        self.cancelled = True
        return self._cancellable


class _RecordingExecutor:
    """Executor stub returning a pre-built future from ``submit``."""

    def __init__(self, future: _FakeFuture) -> None:
        self._future = future

    def submit(self, fn: Any) -> _FakeFuture:
        return self._future


class _FakeCoro:
    """Coroutine stub recording whether ``close`` was called."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_bridge_timeout_cancels_queued_coroutine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bridge timeout on a future that never started cancels it and closes
    the coroutine (so a never-run coroutine does not warn on GC)."""
    future = _FakeFuture(done=False, cancellable=True)
    monkeypatch.setattr(llm_judge, "_JUDGE_EXECUTOR", _RecordingExecutor(future))
    coro = _FakeCoro()

    with pytest.raises(TimeoutError):
        llm_judge.run_coroutine_sync(coro)  # type: ignore[arg-type]

    assert future.cancelled is True
    assert coro.closed is True


def test_bridge_timeout_leaves_running_coroutine_to_inner_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bridge timeout on an already-running future cannot cancel it; the
    worker thread is left to the inner ``invoke_backend`` bound, and the
    caller still sees the ``TimeoutError``."""
    future = _FakeFuture(done=False, cancellable=False)
    monkeypatch.setattr(llm_judge, "_JUDGE_EXECUTOR", _RecordingExecutor(future))
    coro = _FakeCoro()

    with pytest.raises(TimeoutError):
        llm_judge.run_coroutine_sync(coro)  # type: ignore[arg-type]

    assert future.cancelled is True
    assert coro.closed is False


def test_a_typed_config_ignores_a_top_level_model_backend_id() -> None:
    """``backing.model_backend_id`` is the only source for a typed config."""
    backing_id = uuid.uuid4()
    check_def = _make_check_def(
        config={
            "answer_contract": "typed_questions",
            "field": "content",
            "model_backend_id": str(uuid.uuid4()),
            "backing": {"kind": "model_backend", "model_backend_id": str(backing_id)},
        }
    )

    assert llm_judge._judge_backend_id(check_def.config) == str(backing_id)


def test_a_typed_config_without_a_backing_id_does_not_fall_back_to_the_top_level() -> None:
    check_def = _make_check_def(
        config={
            "answer_contract": "typed_questions",
            "field": "content",
            "model_backend_id": str(uuid.uuid4()),
            "backing": {"kind": "model_backend"},
        }
    )

    assert llm_judge._judge_backend_id(check_def.config) is None


# ---------------------------------------------------------------------------
# Failure classification and the remaining parse branches
# ---------------------------------------------------------------------------


class _RaisingBackend:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def invoke(self, messages: list[Any], **kwargs: Any) -> Any:
        raise self._exc


class _RaisingHub:
    def __init__(self, exc: BaseException) -> None:
        self._backend = _RaisingBackend(exc)

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> _RaisingBackend:
        return self._backend


class _ResolveRaisingHub:
    """Hub whose resolve (``get``) fails before any backend is returned."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> Any:
        raise self._exc


def _typed_questions_config(backend_id: uuid.UUID) -> dict[str, Any]:
    return {
        "answer_contract": "typed_questions",
        "field": "content",
        "backing": {"kind": "model_backend", "model_backend_id": str(backend_id)},
        "questions": [{"id": "q", "type": "noul", "weight": 1.0, "instructions": "ok?"}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
    }


class _PlainBackend:
    """Backend whose invoke returns a bare string (no ``.content``)."""

    def __init__(self, content: str) -> None:
        self._content = content

    async def invoke(self, messages: list[Any], **kwargs: Any) -> str:
        return self._content


class _PlainHub:
    def __init__(self, content: str) -> None:
        self._backend = _PlainBackend(content)

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> _PlainBackend:
        return self._backend


def test_a_nan_json_constant_is_a_malformed_response() -> None:
    judge = llm_judge.build_model_judge_callable(
        _FakeHub('{"passed": true, "score": NaN}'),
        str(uuid.uuid4()),
    )

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE


def test_a_non_object_json_response_is_a_malformed_response() -> None:
    judge = llm_judge.build_model_judge_callable(_FakeHub("[]"), str(uuid.uuid4()))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE


def test_a_plain_string_response_is_parsed_like_a_message_content() -> None:
    judge = llm_judge.build_model_judge_callable(
        _PlainHub('{"passed": true, "score": 0.5}'),
        str(uuid.uuid4()),
    )

    assert judge({"content": "some output"}, _make_check_def())["passed"] is True


def test_a_typed_config_builds_the_typed_prompt_and_parses_its_verdict() -> None:
    check_def = _make_check_def(
        config={
            "answer_contract": "typed_questions",
            "backing": {"kind": "model_backend", "model_backend_id": str(uuid.uuid4())},
            "questions": [{"id": "q", "type": "noul", "weight": 1.0, "instructions": "ok?"}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        }
    )
    judge = llm_judge.build_model_judge_callable(_FakeHub('{"answers": {"q": true}}'), str(uuid.uuid4()))

    result = judge({"content": "some output"}, check_def)

    assert result["outcome"] == "pass"


def test_a_decision_model_backed_config_on_the_model_backend_path_is_model_self_reported() -> None:
    """Stored config never decides provenance: this transport is a model backend."""
    check_def = _make_check_def(config=_decision_model_backed_typed_config())
    judge = llm_judge.build_model_judge_callable(_FakeHub('{"answers": {"q": true}}'), str(uuid.uuid4()))

    result = judge({"content": "some output"}, check_def)

    assert result["outcome"] == "pass"
    assert result["confidence_kind"] == "model_self_reported"
    assert result["judge"]["mechanism"] == "model_backend"


async def test_a_decision_model_backed_config_on_the_async_path_is_model_self_reported() -> None:
    check_def = _make_check_def(config=_decision_model_backed_typed_config())
    judge = llm_judge.build_model_judge_callable(_FakeHub('{"answers": {"q": true}}'), str(uuid.uuid4()))

    result = await judge.ajudge({"content": "some output"}, check_def)

    assert result["outcome"] == "pass"
    assert result["confidence_kind"] == "model_self_reported"


def test_discovery_model_judge_stamps_model_self_reported_for_a_decision_model_backed_config() -> None:
    from farna.core.check_engine.discovery_judge import build_discovery_model_judge_callable

    check_def = _make_check_def(config=_decision_model_backed_typed_config())
    judge = build_discovery_model_judge_callable(_FakeHub('{"answers": {"q": true}}'), uuid.uuid4())

    result = judge({"content": "some output"}, check_def)

    assert result["outcome"] == "pass"
    assert result["confidence_kind"] == "model_self_reported"


def test_an_unknown_backend_is_a_configuration_error() -> None:
    from farna.core.model_backend_hub import BackendNotFoundError

    backend_id = uuid.uuid4()
    judge = llm_judge.build_model_judge_callable(_RaisingHub(BackendNotFoundError(backend_id)), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "not an active" in exc_info.value.detail


def test_a_credentials_initialisation_failure_names_the_cause_not_a_missing_backend() -> None:
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub Model (Demo)",
        reason="BackendDecryptError: Failed to decrypt credentials",
        credentials_failed=True,
    )
    judge = llm_judge.build_model_judge_callable(_RaisingHub(exc), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(backend_id) in detail
    assert "Stub Model (Demo)" in detail
    assert "credentials could not be resolved or decrypted" in detail
    assert "not an active model backend" not in detail


def test_a_non_credentials_initialisation_failure_names_hub_initialisation() -> None:
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name=None,
        reason="ValueError: unknown provider",
        credentials_failed=False,
    )
    judge = llm_judge.build_model_judge_callable(_RaisingHub(exc), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(backend_id) in detail
    assert "hub initialisation failed" in detail
    assert "unknown provider" in detail
    assert "not an active model backend" not in detail


async def test_a_real_hub_init_failure_detail_and_log_carry_no_credential_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cryptography.fernet import Fernet

    from farna.core.model_backend_hub import ModelBackendHub

    canary = "sk-CANARY-VALUE-3762"
    row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="custom",
        model_id="stub",
        name="Stub Model (Demo)",
        credentials_ciphertext=Fernet(Fernet.generate_key()).encrypt(canary.encode()),
        default_params={},
        fallback_backend_ids=(),
    )
    secrets = AsyncMock()
    secrets.get_secret = AsyncMock(side_effect=KeyError("missing"))
    settings = SimpleNamespace(fernet_key=Fernet.generate_key().decode(), fernet_key_old="")
    hub = ModelBackendHub()
    with patch("farna.settings.get_settings", return_value=settings):
        await hub.initialise([row], secrets_backend=secrets)
    judge = llm_judge.build_model_judge_callable(hub, str(row.id))
    caplog.set_level(logging.ERROR, logger="farna.core.pipeline_engine.llm_judge")

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(row.id) in detail
    assert "Stub Model (Demo)" in detail
    assert "credentials could not be resolved or decrypted" in detail
    assert canary not in detail
    assert canary not in caplog.text
    assert any(record.getMessage() == "model_judge.backend_initialisation_failed" for record in caplog.records)


async def test_a_pydantic_validation_init_failure_never_leaks_the_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cryptography.fernet import Fernet

    from farna.core.model_backend_hub import ModelBackendHub

    canary = "sk-CANARY-LEAK"
    row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model_id="gpt-4o",
        name="Leaky Backend",
        credentials_ciphertext=b"",
        default_params={},
        fallback_backend_ids=(),
    )
    secrets = AsyncMock()
    secrets.get_secret = AsyncMock(return_value=json.dumps({"api_key": [canary]}))
    settings = SimpleNamespace(fernet_key=Fernet.generate_key().decode(), fernet_key_old="")
    hub = ModelBackendHub()
    caplog.set_level(logging.WARNING, logger="farna.core.model_backend_hub")
    caplog.set_level(logging.ERROR, logger="farna.core.pipeline_engine.llm_judge")
    with patch("farna.settings.get_settings", return_value=settings):
        await hub.initialise([row], secrets_backend=secrets)
    judge = llm_judge.build_model_judge_callable(hub, str(row.id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(row.id) in detail
    assert "Leaky Backend" in detail
    assert "hub initialisation failed" in detail
    assert "invalid model backend configuration or credentials" in detail
    assert canary not in detail
    assert canary not in caplog.text
    assert any(record.getMessage() == "model_judge.backend_initialisation_failed" for record in caplog.records)


def test_backend_initialisation_detail_masks_secrets_and_stays_single_line_and_bounded() -> None:
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    secret = "sk-" + "A" * 30
    exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Leaky",
        reason=f"boom {secret}\nsecond line {'x' * 400}",
        credentials_failed=False,
    )

    detail = llm_judge.backend_initialisation_detail(exc)

    assert secret not in detail
    assert "\n" not in detail
    assert "x" * 201 not in detail
    assert str(backend_id) in detail


def test_an_unclassified_backend_failure_is_a_judge_unavailable_error() -> None:
    judge = llm_judge.build_model_judge_callable(_RaisingHub(RuntimeError("boom")), str(uuid.uuid4()))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_UNAVAILABLE
    assert "no verdict was produced" in exc_info.value.detail


def test_a_keyboard_interrupt_is_never_swallowed() -> None:
    judge = llm_judge.build_model_judge_callable(_RaisingHub(KeyboardInterrupt()), str(uuid.uuid4()))

    with pytest.raises(KeyboardInterrupt):
        judge({"content": "some output"}, _make_check_def())


def test_classify_provider_exception_names_a_missing_backend_configuration() -> None:
    from farna.core.model_backend_hub import BackendNotFoundError

    assert llm_judge._classify_provider_exception(BackendNotFoundError(uuid.uuid4())) is JudgeErrorCode.JUDGE_CONFIGURATION


def test_classify_provider_exception_matches_subclasses_by_isinstance() -> None:
    """The mapping is isinstance-based, not a class-name string check.

    A subclass of BackendNotFoundError (including BackendInitialisationError)
    must map to JUDGE_CONFIGURATION even though its concrete class name is
    something else.
    """
    from farna.core.model_backend_hub import BackendInitialisationError, BackendNotFoundError

    class _SubclassOfNotFoundError(BackendNotFoundError):
        pass

    backend_id = uuid.uuid4()
    subclass_exc = _SubclassOfNotFoundError(backend_id)
    init_exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub",
        reason="decrypt failed",
        credentials_failed=True,
    )

    assert llm_judge._classify_provider_exception(subclass_exc) is JudgeErrorCode.JUDGE_CONFIGURATION
    assert llm_judge._classify_provider_exception(init_exc) is JudgeErrorCode.JUDGE_CONFIGURATION


def test_an_uninitialisable_backend_is_a_configuration_error_with_its_cause() -> None:
    """BackendInitialisationError surfaces the init-failure cause, not the
    static 'not an active model backend' text."""
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    init_exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub",
        reason="KeyError: missing",
        credentials_failed=True,
    )
    judge = llm_judge.build_model_judge_callable(_RaisingHub(init_exc), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"content": "some output"}, _make_check_def())

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "credentials could not be resolved or decrypted" in exc_info.value.detail
    assert "KeyError: missing" in exc_info.value.detail
    assert "not an active" not in exc_info.value.detail


async def test_typed_async_path_surfaces_a_resolve_time_init_failure_cause() -> None:
    """The typed async path maps a hub.get init failure like the sync path:
    a coded JUDGE_CONFIGURATION carrying the init reason, never a raw escape."""
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    init_exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub",
        reason="KeyError: missing",
        credentials_failed=True,
    )
    check_def = _make_check_def(config=_typed_questions_config(backend_id))
    judge = llm_judge.build_model_judge_callable(_ResolveRaisingHub(init_exc), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        await judge.ajudge({"content": "some output"}, check_def)

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "credentials could not be resolved or decrypted" in exc_info.value.detail
    assert "KeyError: missing" in exc_info.value.detail
    assert "not an active" not in exc_info.value.detail


async def test_typed_async_path_maps_a_resolve_time_not_found_to_configuration() -> None:
    from farna.core.model_backend_hub import BackendNotFoundError

    backend_id = uuid.uuid4()
    check_def = _make_check_def(config=_typed_questions_config(backend_id))
    judge = llm_judge.build_model_judge_callable(_ResolveRaisingHub(BackendNotFoundError(backend_id)), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        await judge.ajudge({"content": "some output"}, check_def)

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "not an active model backend" in exc_info.value.detail


async def test_typed_async_path_times_out_on_a_hung_resolve() -> None:
    backend_id = uuid.uuid4()
    check_def = _make_check_def(config=_typed_questions_config(backend_id))
    judge = llm_judge.build_model_judge_callable(_ResolveRaisingHub(TimeoutError("resolve bound fired")), str(backend_id))

    with pytest.raises(JudgeExecutionError) as exc_info:
        await judge.ajudge({"content": "some output"}, check_def)

    assert exc_info.value.code is JudgeErrorCode.JUDGE_TIMEOUT


async def test_typed_async_path_never_swallows_cancellation() -> None:
    backend_id = uuid.uuid4()
    check_def = _make_check_def(config=_typed_questions_config(backend_id))
    judge = llm_judge.build_model_judge_callable(
        _ResolveRaisingHub(asyncio.CancelledError()),
        str(backend_id),
    )

    with pytest.raises(asyncio.CancelledError):
        await judge.ajudge({"content": "some output"}, check_def)


def test_classify_provider_exception_names_a_backend_initialisation_failure_as_configuration() -> None:
    from farna.core.model_backend_hub import BackendInitialisationError

    exc = BackendInitialisationError(
        backend_id=uuid.uuid4(),
        backend_name="Stub",
        reason="boom",
        credentials_failed=True,
    )

    assert llm_judge._classify_provider_exception(exc) is JudgeErrorCode.JUDGE_CONFIGURATION


@pytest.mark.parametrize(
    ("provider_code", "expected"),
    [
        ("provider.authentication", JudgeErrorCode.PROVIDER_AUTHENTICATION),
        ("provider.billing", JudgeErrorCode.PROVIDER_BILLING),
        ("model.insufficient_funds", JudgeErrorCode.JUDGE_UNAVAILABLE),
        (None, JudgeErrorCode.JUDGE_UNAVAILABLE),
    ],
)
def test_classify_provider_exception_reuses_the_run_taxonomy(
    monkeypatch: pytest.MonkeyPatch,
    provider_code: str | None,
    expected: JudgeErrorCode,
) -> None:
    monkeypatch.setattr(
        "farna.core.pipeline_engine.model_backend_errors.non_retryable_provider_code",
        lambda _message: provider_code,
    )

    assert llm_judge._classify_provider_exception(RuntimeError("x")) is expected


def test_classify_provider_exception_fails_open_when_the_classifier_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _broken(_message: str) -> str:
        raise RuntimeError("classifier unavailable")

    monkeypatch.setattr(
        "farna.core.pipeline_engine.model_backend_errors.non_retryable_provider_code",
        _broken,
    )

    assert llm_judge._classify_provider_exception(RuntimeError("x")) is JudgeErrorCode.JUDGE_UNAVAILABLE


def test_a_typed_config_with_a_non_dict_backing_has_no_backend_id() -> None:
    assert llm_judge._judge_backend_id({"answer_contract": "typed_questions", "backing": "x"}) is None


def test_the_guarded_judge_content_wins_over_the_flat_field() -> None:
    """The engine's delimited content is used when present, the flat field otherwise."""
    assert llm_judge._judge_content({"content": "raw"}, {"_judge_content": "guarded"}) == "guarded"
    assert llm_judge._judge_content({"content": "raw"}, {"field": "content"}) == "raw"


# ---------------------------------------------------------------------------
# _build_judge_prompt: the legacy prompt carries authored rubric/instructions
# ---------------------------------------------------------------------------


def test_the_legacy_prompt_carries_the_authored_rubric() -> None:
    """A rubric authored in the pipeline editor reaches the legacy judge prompt.

    Pre-fix the legacy prompt read only ``field``, so the rubric never reached
    the model (the same silent drop this PR fixes in ``correction.py``).
    """
    prompt = llm_judge._build_judge_prompt(
        {"field": "content", "rubric": "must cite a source"},
        "the output",
    )

    assert "Rubric:\nmust cite a source" in prompt
    assert "the output" in prompt


def test_the_legacy_prompt_carries_the_authored_instructions() -> None:
    prompt = llm_judge._build_judge_prompt(
        {"field": "content", "instructions": "be strict"},
        "the output",
    )

    assert "Instructions:\nbe strict" in prompt


def test_the_legacy_prompt_carries_both_guidance_fields_in_order() -> None:
    prompt = llm_judge._build_judge_prompt(
        {"field": "content", "instructions": "be strict", "rubric": "must cite a source"},
        "the output",
    )

    assert prompt.index("Instructions:\nbe strict") < prompt.index("Rubric:\nmust cite a source")


def test_the_legacy_prompt_omits_absent_or_blank_guidance() -> None:
    """No empty sections: an absent, blank or non-string value contributes nothing."""
    prompt = llm_judge._build_judge_prompt(
        {"field": "content", "instructions": "   ", "rubric": None},
        "the output",
    )

    assert "Instructions:" not in prompt
    assert "Rubric:" not in prompt
    assert "the output" in prompt


def test_the_legacy_prompt_ignores_a_non_string_guidance_value() -> None:
    prompt = llm_judge._build_judge_prompt(
        {"field": "content", "instructions": ["not", "a", "string"], "rubric": {"criteria": ["x"]}},
        "the output",
    )

    assert "Instructions:" not in prompt
    assert "Rubric:" not in prompt
