"""Suite-run model-judge wiring (FAR-1712).

Covers, without Docker (in-memory SQLite async engine + a stub judge backend):

* the org-scoped hub builder: no active backend -> ``None``; active rows ->
  an initialised hub; a cross-org active backend is never resolvable;
* the per-definition dispatch callable: a missing / malformed
  ``model_backend_id`` raises a coded configuration error that the engine
  persists as ``outcome=error``; two definitions with different backends each
  resolve their OWN backend;
* the SAQ ``execute_suite_run`` job: a judge-bearing suite runs end-to-end,
  the judge is actually invoked, the hub is torn down; a judge suite with no
  active backend persists error rows and terminalises ``failed`` (never a
  silent pass); and a suite with no judge definition builds no hub.
"""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.check_engine.execute_suite_run import (
    build_suite_run,
)
from farna.core.check_engine.suite_run_judge import (
    build_org_model_backend_hub,
    build_suite_run_model_judge_callable,
)
from farna.core.check_engine.typed_judge import (
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeOutcome,
    JudgeVerdict,
)
from farna.core.check_engine.typed_judge_backends import (
    DecisionModelBackendRow,
    ResolvedDecisionModelBacking,
)
from farna.core.model_backend_hub import ModelBackendHub
from farna.db.models import Base
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.check import Check
from farna.db.models.check_dataset import CheckCase, CheckDataset
from farna.db.models.check_result import CheckResult
from farna.db.models.check_suite import CheckSuite
from farna.db.models.check_suite_run import CheckSuiteRun, CheckSuiteRunState
from farna.db.models.model_backend import ModelBackend
from farna.db.models.run import Run
from farna.db.models.trigger_event import TriggerEvent
from farna.model_backends.base import ModelBackendBase


def _tables() -> list[Any]:
    return [
        CheckSuite.__table__,
        CheckDataset.__table__,
        CheckCase.__table__,
        Check.__table__,
        CheckSuiteRun.__table__,
        CheckResult.__table__,
        ModelBackend.__table__,
        Run.__table__,
        TriggerEvent.__table__,
        AuditEvent.__table__,
        AuditChainHead.__table__,
    ]


@pytest.fixture(autouse=True)
def _enable_typed_judge_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import feature_flags as ff

    monkeypatch.setattr(ff.FeatureFlagRegistry, "_overrides", {"typed_judge": True})
    monkeypatch.setattr(ff, "get_registry", lambda: ff.FeatureFlagRegistry(current_tier="community"))


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


class _FixedJudgeAdapter(ModelBackendBase):
    """Async stub backend returning a fixed judge JSON response.

    Records every prompt so a test can prove the judge was actually invoked.
    """

    def __init__(self, response: str) -> None:
        self._response = response
        self.calls: list[str] = []

    async def invoke(
        self,
        messages: list[BaseMessage],
        output_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> BaseMessage:
        self.calls.append(str(messages[0].content if messages else ""))
        return AIMessage(content=self._response)

    def stream(
        self,
        messages: list[BaseMessage],
        tools: list[dict[str, Any]] | None = None,
        output_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[BaseMessage]:
        raise NotImplementedError("the suite-run judge only exercises invoke")

    @property
    def backend_id(self) -> str:
        return "stub-judge"


def _judge_def(org: uuid.UUID, backend_id: str | None, *, field: str = "output") -> CheckDefinition:
    config: dict[str, Any] = {"field": field}
    if backend_id is not None:
        config["model_backend_id"] = backend_id
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=config,
    )


async def _seed_suite(
    session,
    org: uuid.UUID,
    *,
    subject_status: str = "active",
) -> tuple[CheckSuite, CheckDataset, ModelBackend]:
    suite = CheckSuite(organisation_id=org, name="suite", check_definition_ids=[])
    dataset = CheckDataset(organisation_id=org, name="ds", version=1)
    backend = ModelBackend(
        organisation_id=org,
        name="subject",
        display_name="Subject",
        provider="openai",
        model_id="gpt-4o",
        credentials_ciphertext=b"x",
        account_id=org,
        status=subject_status,
    )
    session.add_all([suite, dataset, backend])
    await session.flush()
    return suite, dataset, backend


async def _add_judge_def(session, org: uuid.UUID, suite: CheckSuite, config: dict[str, Any]) -> Check:
    row = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="judge",
        check_type="model_judge",
        config_json=config,
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(row)
    await session.flush()
    suite.check_definition_ids = [str(row.id)]
    return row


async def _add_regex_def(session, org: uuid.UUID, suite: CheckSuite) -> Check:
    row = Check(
        organisation_id=org,
        pipeline_id=uuid.uuid4(),
        name="category-regex",
        check_type="regex",
        config_json={"pattern": "^billing$", "field": "output.category"},
        check_suite_id=suite.id,
        account_id=org,
    )
    session.add(row)
    await session.flush()
    suite.check_definition_ids = [str(row.id)]
    return row


async def _add_case(session, org: uuid.UUID, dataset: CheckDataset, payload: dict[str, Any]) -> CheckCase:
    case = CheckCase(
        organisation_id=org,
        dataset_id=dataset.id,
        input_payload=payload,
        input_hash="h" * 64,
    )
    session.add(case)
    await session.flush()
    return case


# --------------------------------------------------------------------------- #
# build_org_model_backend_hub                                                 #
# --------------------------------------------------------------------------- #
async def test_build_hub_returns_none_without_active_backends(session) -> None:
    org = uuid.uuid4()
    session.add(
        ModelBackend(
            organisation_id=org,
            name="inactive",
            display_name="Inactive",
            provider="openai",
            model_id="gpt-4o",
            credentials_ciphertext=b"x",
            account_id=org,
            status="inactive",
        )
    )
    await session.flush()

    hub = await build_org_model_backend_hub(session, org)

    assert hub is None


async def test_build_hub_never_resolves_a_cross_org_backend(session) -> None:
    org = uuid.uuid4()
    other = uuid.uuid4()
    session.add(
        ModelBackend(
            organisation_id=other,
            name="other-org",
            display_name="Other org",
            provider="openai",
            model_id="gpt-4o",
            credentials_ciphertext=b"x",
            account_id=other,
            status="active",
        )
    )
    await session.flush()

    hub = await build_org_model_backend_hub(session, org)

    assert hub is None


async def test_build_hub_builds_and_initialises_active_rows(session, monkeypatch) -> None:
    org = uuid.uuid4()
    backend = ModelBackend(
        organisation_id=org,
        name="local",
        display_name="Local",
        provider="ollama",
        model_id="llama3",
        credentials_ciphertext=b"",
        account_id=org,
        status="active",
    )
    session.add(backend)
    await session.flush()

    seen: list[list[Any]] = []

    async def _fake_initialise(self: Any, instances: Any, secrets_backend: Any) -> None:
        seen.append(list(instances))

    monkeypatch.setattr(ModelBackendHub, "initialise", _fake_initialise)
    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", lambda **_: object())
    monkeypatch.setattr("farna.settings.get_settings", lambda: type("_S", (), {"fernet_key": "k"})())

    hub = await build_org_model_backend_hub(session, org)

    assert hub is not None
    assert len(seen) == 1
    assert [row.id for row in seen[0]] == [backend.id]
    await hub.__aexit__(None, None, None)


async def test_build_hub_tears_down_when_initialise_fails(session, monkeypatch) -> None:
    """An ``initialise`` failure after ``__aenter__`` must not leak the hub.

    A raise from ``hub.initialise`` (bad credentials, unknown provider, ...)
    would strand the entered hub's transport resources. The builder must tear
    the hub down (via the executor's ``_teardown_hub``) before re-raising, and
    the original exception must still propagate.
    """
    org = uuid.uuid4()
    backend = ModelBackend(
        organisation_id=org,
        name="local",
        display_name="Local",
        provider="ollama",
        model_id="llama3",
        credentials_ciphertext=b"",
        account_id=org,
        status="active",
    )
    session.add(backend)
    await session.flush()

    entered: list[ModelBackendHub] = []
    torn_down: list[Any] = []

    async def _raising_initialise(self: Any, instances: Any, secrets_backend: Any) -> None:
        raise RuntimeError("backend initialise boom")

    real_aenter = ModelBackendHub.__aenter__

    async def _tracking_aenter(self: ModelBackendHub) -> Any:
        entered.append(self)
        return await real_aenter(self)

    async def _fake_teardown(hub: Any) -> None:
        torn_down.append(hub)

    monkeypatch.setattr(ModelBackendHub, "__aenter__", _tracking_aenter)
    monkeypatch.setattr(ModelBackendHub, "initialise", _raising_initialise)
    monkeypatch.setattr("farna.core.pipeline_engine.executor._teardown_hub", _fake_teardown)
    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", lambda **_: object())
    monkeypatch.setattr("farna.settings.get_settings", lambda: type("_S", (), {"fernet_key": "k"})())

    with pytest.raises(RuntimeError, match="initialise boom"):
        await build_org_model_backend_hub(session, org)

    assert len(torn_down) == 1
    assert torn_down[0] is entered[0]


# --------------------------------------------------------------------------- #
# build_suite_run_model_judge_callable                                          #
# --------------------------------------------------------------------------- #
def test_judge_callable_missing_backend_id_is_a_configuration_error() -> None:
    hub = ModelBackendHub()
    judge = build_suite_run_model_judge_callable(hub)

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), None))

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "model_backend_id" in exc_info.value.detail


def test_judge_callable_malformed_backend_id_is_a_configuration_error() -> None:
    hub = ModelBackendHub()
    judge = build_suite_run_model_judge_callable(hub)

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), "not-a-uuid"))

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "malformed" in exc_info.value.detail


def test_judge_callable_absent_backend_id_is_a_configuration_error() -> None:
    """A valid UUID the hub does not hold means the judge cannot run.

    A deleted/deactivated/cross-org backend is absent from the hub, so
    ``hub.get`` raises ``BackendNotFoundError``. That is a configuration
    failure (no verdict), persisted as ``outcome=error``; it is never a
    failing verdict.
    """
    hub = ModelBackendHub()
    judge = build_suite_run_model_judge_callable(hub)

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(uuid.uuid4())))

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "model_backend_id" in exc_info.value.detail


def test_judge_callable_dispatches_each_definition_to_its_own_backend() -> None:
    org = uuid.uuid4()
    id_a = uuid.uuid4()
    id_b = uuid.uuid4()
    hub = ModelBackendHub()
    hub.register(id_a, _FixedJudgeAdapter('{"passed": true, "score": 0.13, "detail": "A"}'))
    hub.register(id_b, _FixedJudgeAdapter('{"passed": true, "score": 0.87, "detail": "B"}'))
    judge = build_suite_run_model_judge_callable(hub)

    result_a = judge({"output": "x"}, _judge_def(org, str(id_a)))
    result_b = judge({"output": "x"}, _judge_def(org, str(id_b)))

    assert result_a["score"] == pytest.approx(0.13)
    assert result_b["score"] == pytest.approx(0.87)


def test_judge_callable_typed_uses_only_the_backing_backend() -> None:
    """A top-level ``model_backend_id`` must not override ``backing`` here either."""
    org = uuid.uuid4()
    top_level_id = uuid.uuid4()
    backing_id = uuid.uuid4()
    hub = ModelBackendHub()
    hub.register(top_level_id, _FixedJudgeAdapter('{"answers": {"q": false}, "detail": "A"}'))
    hub.register(backing_id, _FixedJudgeAdapter('{"answers": {"q": true}, "detail": "B"}'))
    judge = build_suite_run_model_judge_callable(hub)
    check_def = CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={
            "field": "output",
            "answer_contract": "typed_questions",
            "backing": {"kind": "model_backend", "model_backend_id": str(backing_id)},
            "model_backend_id": str(top_level_id),
            "questions": [{"id": "q", "type": "noul", "weight": 1.0, "required": True}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        },
    )

    result = judge({"output": "x"}, check_def)

    assert result["outcome"] == "pass"
    assert result["detail"] == "B"


def test_judge_callable_dispatches_a_decision_model_definition_with_its_org_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed decision_model backing bypasses the hub and resolves by org."""
    org = uuid.uuid4()
    other_org = uuid.uuid4()
    row_id = uuid.uuid4()
    loader_calls: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def _loader(org_id: uuid.UUID, backing: dict[str, Any]) -> ResolvedDecisionModelBacking:
        loader_calls.append((org_id, dict(backing)))
        return ResolvedDecisionModelBacking(
            row=DecisionModelBackendRow(
                id=row_id,
                vendor="jev",
                model_class="system_one",
                base_url="https://jev.example.test",
            ),
            api_key="sk-suite-secret",
        )

    captured: list[dict[str, Any]] = []

    async def _jev(**kwargs: Any) -> JudgeVerdict:
        captured.append(kwargs)
        return JudgeVerdict(
            outcome=JudgeOutcome.PASS,
            score=0.8,
            detail="",
            confidence=0.9,
            confidence_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            judge=kwargs["identity"],
        )

    monkeypatch.setattr("farna.core.check_engine.typed_judge_backends.load_decision_model_credentials", _loader)
    monkeypatch.setattr("farna.core.check_engine.typed_judge_jev.judge_questions_with_jev", _jev)

    config = {
        "field": "output",
        "answer_contract": "typed_questions",
        "backing": {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True},
        "questions": [{"id": "q", "type": "noul", "weight": 1.0, "required": True}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
    }
    judge = build_suite_run_model_judge_callable(ModelBackendHub())
    first_def = CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=config,
    )
    second_def = CheckDefinition(
        id=uuid.uuid4(),
        org_id=other_org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=config,
    )

    first = judge({"output": "x"}, first_def)
    second = judge({"output": "x"}, first_def)
    third = judge({"output": "x"}, second_def)

    assert first["outcome"] == "pass"
    assert second["outcome"] == "pass"
    assert third["outcome"] == "pass"
    assert loader_calls[0][0] == org
    assert loader_calls[1][0] == org
    assert loader_calls[2][0] == other_org
    assert captured[0]["api_key"] == "sk-suite-secret"
    assert captured[0]["identity"].mechanism == "decision_model"
    assert captured[0]["identity"].judge_backend_id == str(row_id)
    assert captured[0]["identity"].vendor == "jev"


def test_judge_callable_refuses_a_stored_decision_model_config_without_hosted_egress_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-opt-in stored decision_model config is refused before any credential load."""
    org = uuid.uuid4()
    loader_calls: list[tuple[Any, ...]] = []

    async def _loader(*args: Any, **kwargs: Any) -> Any:
        loader_calls.append(args)
        raise AssertionError("credential resolution must not run without the hosted-egress opt-in")

    monkeypatch.setattr("farna.core.check_engine.typed_judge_backends.load_decision_model_credentials", _loader)
    config = {
        "field": "output",
        "answer_contract": "typed_questions",
        "backing": {"kind": "decision_model", "vendor": "jev"},
        "questions": [{"id": "q", "type": "noul", "weight": 1.0, "required": True}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
    }
    judge = build_suite_run_model_judge_callable(ModelBackendHub())
    definition = CheckDefinition(
        id=uuid.uuid4(),
        org_id=org,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config=config,
    )

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, definition)

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "allow_hosted_egress" in exc_info.value.detail
    assert not loader_calls


@pytest.mark.parametrize(
    "invalid_backing",
    [
        {"kind": "decision_model", "vendor": "jev"},
        {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": False},
        {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": "true"},
        {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": 1},
    ],
    ids=["missing", "false", "string-true", "int-one"],
)
def test_judge_callable_handles_mixed_decision_model_definitions_in_both_orders(
    monkeypatch: pytest.MonkeyPatch,
    invalid_backing: dict[str, Any],
) -> None:
    """The cache must never bypass or misapply the per-definition opt-in.

    Two decision_model definitions in the same org/vendor/model_class share one
    dispatcher. The opted-in definition executes; the non-opted-in definition
    is refused with JUDGE_CONFIGURATION and causes zero extra credential loads
    or Jev calls, regardless of which definition is called first.
    """
    org = uuid.uuid4()
    row_id = uuid.uuid4()
    loader_calls: list[uuid.UUID] = []
    jev_calls: list[str] = []

    async def _loader(org_id: uuid.UUID, backing: dict[str, Any]) -> ResolvedDecisionModelBacking:
        loader_calls.append(org_id)
        return ResolvedDecisionModelBacking(
            row=DecisionModelBackendRow(
                id=row_id,
                vendor="jev",
                model_class="system_one",
                base_url=None,
            ),
            api_key="sk-mixed-suite-secret",
        )

    async def _jev(**kwargs: Any) -> JudgeVerdict:
        jev_calls.append(kwargs["api_key"])
        return JudgeVerdict(
            outcome=JudgeOutcome.PASS,
            score=0.8,
            detail="",
            confidence=0.9,
            confidence_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            judge=kwargs["identity"],
        )

    monkeypatch.setattr("farna.core.check_engine.typed_judge_backends.load_decision_model_credentials", _loader)
    monkeypatch.setattr("farna.core.check_engine.typed_judge_jev.judge_questions_with_jev", _jev)

    def _definition(backing: dict[str, Any]) -> CheckDefinition:
        return CheckDefinition(
            id=uuid.uuid4(),
            org_id=org,
            name="judge",
            check_type=CheckType.MODEL_JUDGE,
            config={
                "field": "output",
                "answer_contract": "typed_questions",
                "backing": backing,
                "questions": [{"id": "q", "type": "noul", "weight": 1.0, "required": True}],
                "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
            },
        )

    opted_in = _definition({"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True})
    refused = _definition(invalid_backing)

    # Opted-in first: it runs and caches its callable. The refused definition
    # must NOT reuse that cached callable.
    judge = build_suite_run_model_judge_callable(ModelBackendHub())
    assert judge({"output": "x"}, opted_in)["outcome"] == "pass"
    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, refused)
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "allow_hosted_egress" in exc_info.value.detail
    assert len(loader_calls) == 1
    assert len(jev_calls) == 1

    # Refused first on a fresh dispatcher: refused with zero loads, and the
    # later opted-in definition still executes (nothing poisoned the cache).
    loader_calls.clear()
    jev_calls.clear()
    judge = build_suite_run_model_judge_callable(ModelBackendHub())
    with pytest.raises(JudgeExecutionError) as exc_info_second:
        judge({"output": "x"}, refused)
    assert exc_info_second.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "allow_hosted_egress" in exc_info_second.value.detail
    assert not loader_calls
    assert not jev_calls
    assert judge({"output": "x"}, opted_in)["outcome"] == "pass"
    assert len(loader_calls) == 1
    assert len(jev_calls) == 1


def test_judge_callable_caches_each_built_backend_across_calls() -> None:
    """A second call for the same backend id reuses the cached judge.

    The suite runner hands ONE callable to every case x definition, so the
    per-backend cache must serve the repeat key without rebuilding the judge.
    """
    org = uuid.uuid4()
    backend_id = uuid.uuid4()
    hub = ModelBackendHub()
    adapter = _FixedJudgeAdapter('{"passed": true, "score": 0.5, "detail": "cached"}')
    hub.register(backend_id, adapter)
    judge = build_suite_run_model_judge_callable(hub)
    definition = _judge_def(org, str(backend_id))

    first = judge({"output": "x"}, definition)
    second = judge({"output": "x"}, definition)

    assert first["score"] == pytest.approx(0.5)
    assert second["score"] == pytest.approx(0.5)
    assert len(adapter.calls) == 2


# --------------------------------------------------------------------------- #
# _maybe_wire_suite_judge                                                     #
# --------------------------------------------------------------------------- #
async def test_maybe_wire_no_judge_defs_builds_no_hub(session, monkeypatch) -> None:
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    suite, dataset, backend = await _seed_suite(session, org)
    await _add_regex_def(session, org, suite)
    await _add_case(session, org, dataset, {"category": "billing"})
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)

    calls: list[uuid.UUID] = []

    async def _spy(session_: Any, org_: uuid.UUID) -> Any:
        calls.append(org_)
        return None

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _spy)

    kwargs: dict[str, Any] = {}
    hub = await sw._maybe_wire_suite_judge(session, run, kwargs)

    assert hub is None
    assert not calls
    assert "model_judge_callable" not in kwargs


async def test_maybe_wire_judge_def_sets_callable_and_returns_hub(session, monkeypatch) -> None:
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    suite, dataset, backend = await _seed_suite(session, org)
    await _add_judge_def(session, org, suite, {"field": "output", "model_backend_id": str(uuid.uuid4())})
    await _add_case(session, org, dataset, {"text": "hello"})
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)

    sentinel = object()

    async def _fake(session_: Any, org_: uuid.UUID) -> Any:
        assert org_ == org
        return sentinel

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _fake)

    kwargs: dict[str, Any] = {}
    hub = await sw._maybe_wire_suite_judge(session, run, kwargs)

    assert hub is sentinel
    assert callable(kwargs["model_judge_callable"])


async def test_maybe_wire_no_active_backend_leaves_kwargs_untouched(session, monkeypatch) -> None:
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    suite, dataset, backend = await _seed_suite(session, org, subject_status="inactive")
    await _add_judge_def(session, org, suite, {"field": "output", "model_backend_id": str(uuid.uuid4())})
    await _add_case(session, org, dataset, {"text": "hello"})
    run = await build_suite_run(session, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)

    async def _none(session_: Any, org_: uuid.UUID) -> Any:
        return None

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _none)

    kwargs: dict[str, Any] = {}
    hub = await sw._maybe_wire_suite_judge(session, run, kwargs)

    assert hub is None
    assert "model_judge_callable" not in kwargs


# --------------------------------------------------------------------------- #
# SAQ job end-to-end                                                          #
# --------------------------------------------------------------------------- #
async def test_saq_job_runs_judge_end_to_end_and_tears_down_hub(monkeypatch) -> None:
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    judge_backend_id = uuid.uuid4()
    async with factory() as s, s.begin():
        suite, dataset, backend = await _seed_suite(s, org)
        await _add_judge_def(s, org, suite, {"field": "output", "model_backend_id": str(judge_backend_id)})
        await _add_case(s, org, dataset, {"text": "hello"})
        run = await build_suite_run(s, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
        rid, oid = str(run.id), str(org)

    adapter = _FixedJudgeAdapter('{"passed": true, "score": 0.77, "detail": "judged"}')
    hub = ModelBackendHub()
    await hub.__aenter__()
    hub.register(judge_backend_id, adapter)

    async def _fake_build(session_: Any, org_: uuid.UUID) -> Any:
        return hub

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _fake_build)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    stats = await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    assert stats["state"] == CheckSuiteRunState.COMPLETED.value
    assert stats["passed_cases"] == 1
    # The judge really ran (the adapter saw the rendered prompt)...
    assert adapter.calls
    # ...and the job tore the hub down (no leak).
    assert not hub.backend_ids

    async with factory() as s:
        rows = list((await s.execute(select(CheckResult).where(CheckResult.suite_run_id == uuid.UUID(rid)))).scalars())
    assert len(rows) == 1
    assert rows[0].score == pytest.approx(0.77)
    assert rows[0].passed is True

    await engine.dispose()


async def test_saq_job_missing_backend_id_persists_error_and_fails_run(monkeypatch) -> None:
    """A judge def with NO ``model_backend_id`` records an error verdict row.

    The missing id must never raise out of the per-case loop, and it must never
    be recorded as a failing verdict. Every case is excluded (the only
    definition errored) so the run terminalises ``failed``, with one error row
    carrying the coded reason.
    """
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, backend = await _seed_suite(s, org)
        # No model_backend_id at all in the judge config.
        await _add_judge_def(s, org, suite, {"field": "output"})
        await _add_case(s, org, dataset, {"text": "hello"})
        run = await build_suite_run(s, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
        rid, oid = str(run.id), str(org)

    # A hub IS built (an active backend exists); the callable itself fails the
    # check closed on the missing id without raising.
    hub = ModelBackendHub()
    await hub.__aenter__()

    async def _fake_build(session_: Any, org_: uuid.UUID) -> Any:
        return hub

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _fake_build)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    stats = await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    assert stats["state"] == CheckSuiteRunState.FAILED.value
    assert stats["failed_cases"] == 0
    assert stats["excluded_case_count"] == 1

    async with factory() as s:
        rows = list((await s.execute(select(CheckResult).where(CheckResult.suite_run_id == uuid.UUID(rid)))).scalars())
    assert len(rows) == 1
    assert rows[0].outcome == "error"
    assert rows[0].score is None
    assert rows[0].passed is False
    assert rows[0].error_code == "judge.configuration"
    assert "model_backend_id" in (rows[0].detail or "")

    await engine.dispose()


async def test_saq_job_logs_and_continues_when_hub_teardown_fails(monkeypatch) -> None:
    """A hub teardown failure is logged and must never mask the run result.

    ``execute_suite_run`` tears the judge hub down in a ``finally``; a failure
    there is swallowed with a log so the terminal stats are still returned.
    Pin that guard so a raising ``__aexit__`` cannot turn a completed run into
    an orchestration failure.
    """
    import farna.core.saq_worker as sw
    from farna.core.check_engine import suite_run_judge

    org = uuid.uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, backend = await _seed_suite(s, org)
        # No model_backend_id: the callable fails the check closed without ever
        # dereferencing the (stub) hub, so only teardown remains to exercise.
        await _add_judge_def(s, org, suite, {"field": "output"})
        await _add_case(s, org, dataset, {"text": "hello"})
        run = await build_suite_run(s, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
        rid, oid = str(run.id), str(org)

    class _RaisingTeardownHub:
        async def __aexit__(self, *exc: object) -> None:
            raise RuntimeError("hub teardown boom")

    async def _fake_build(session_: Any, org_: uuid.UUID) -> Any:
        return _RaisingTeardownHub()

    monkeypatch.setattr(suite_run_judge, "build_org_model_backend_hub", _fake_build)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    stats = await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    assert stats["state"] == CheckSuiteRunState.FAILED.value
    assert stats["excluded_case_count"] == 1

    await engine.dispose()


async def test_saq_job_judge_suite_without_active_backend_records_errors(monkeypatch) -> None:
    import farna.core.saq_worker as sw

    org = uuid.uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_tables())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s, s.begin():
        suite, dataset, backend = await _seed_suite(s, org, subject_status="inactive")
        await _add_judge_def(s, org, suite, {"field": "output", "model_backend_id": str(uuid.uuid4())})
        await _add_case(s, org, dataset, {"text": "hello"})
        run = await build_suite_run(s, org_id=org, suite_id=suite.id, dataset_id=dataset.id, model_backend_id=backend.id)
        rid, oid = str(run.id), str(org)

    class _FakeIngestionService:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def ingest(self, *a: Any, **k: Any) -> None:
            return None

    monkeypatch.setattr("farna.core.error_tracking.ErrorIngestionService", _FakeIngestionService)
    monkeypatch.setattr(sw, "_make_session_factory", lambda: factory)

    stats = await sw.execute_suite_run({}, suite_run_id=rid, org_id=oid)

    async with factory() as s:
        fresh = await s.get(CheckSuiteRun, uuid.UUID(rid))
        rows = list((await s.execute(select(CheckResult).where(CheckResult.suite_run_id == uuid.UUID(rid)))).scalars())
    assert fresh is not None
    assert fresh.state == CheckSuiteRunState.FAILED.value
    assert stats["excluded_case_count"] == 1
    assert len(rows) == 1
    assert rows[0].outcome == "error"
    assert rows[0].error_code == "judge.unavailable"

    await engine.dispose()


def test_a_raw_backend_not_found_from_a_judge_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A judge that leaks the raw hub error is still mapped to no-verdict.

    ``build_model_judge_callable`` normally converts this already; the suite's
    own arm is the backstop for any other judge adapter.
    """
    from farna.core.model_backend_hub import BackendNotFoundError

    backend_id = uuid.uuid4()

    class _LeakingJudge:
        def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
            raise BackendNotFoundError(backend_id)

    monkeypatch.setattr(
        "farna.core.pipeline_engine.llm_judge.build_model_judge_callable",
        lambda hub, key: _LeakingJudge(),
    )
    judge = build_suite_run_model_judge_callable(ModelBackendHub())

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(backend_id)))

    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "not an active model backend" in exc_info.value.detail


def test_a_raw_backend_initialisation_error_surfaces_its_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A judge that leaks BackendInitialisationError surfaces the real
    init-failure cause (it subclasses BackendNotFoundError, so the init arm
    must be checked first)."""
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()
    init_exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub",
        reason="KeyError: missing",
        credentials_failed=True,
    )

    class _LeakingJudge:
        def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
            raise init_exc

    monkeypatch.setattr(
        "farna.core.pipeline_engine.llm_judge.build_model_judge_callable",
        lambda hub, key: _LeakingJudge(),
    )
    judge = build_suite_run_model_judge_callable(ModelBackendHub())

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(backend_id)))

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(backend_id) in detail
    assert "Stub" in detail
    assert "KeyError: missing" in detail
    assert "not an active model backend" not in detail


def test_a_raw_backend_initialisation_failure_from_a_judge_names_the_cause(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.core.model_backend_hub import BackendInitialisationError

    backend_id = uuid.uuid4()

    class _LeakingJudge:
        def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
            raise BackendInitialisationError(
                backend_id=backend_id,
                backend_name="Stub Model (Demo)",
                reason="BackendDecryptError: Failed to decrypt credentials",
                credentials_failed=True,
            )

    monkeypatch.setattr(
        "farna.core.pipeline_engine.llm_judge.build_model_judge_callable",
        lambda hub, key: _LeakingJudge(),
    )
    judge = build_suite_run_model_judge_callable(ModelBackendHub())
    caplog.set_level(logging.ERROR, logger="farna.core.check_engine.suite_run_judge")

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(backend_id)))

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(backend_id) in detail
    assert "Stub Model (Demo)" in detail
    assert "credentials could not be resolved or decrypted" in detail
    assert "not an active model backend" not in detail
    assert any(record.getMessage() == "suite_run_judge.backend_initialisation_failed" for record in caplog.records)


async def test_a_resolve_time_init_failure_surfaces_through_the_typed_async_engine() -> None:
    """A real ``_ModelJudgeCallable.ajudge`` on the typed path maps a hub.get
    init failure through CheckEngine to a coded configuration error, not
    JUDGE_UNAVAILABLE with the cause dropped."""
    from farna.core.check_engine import CheckEngine
    from farna.core.model_backend_hub import BackendInitialisationError
    from farna.core.pipeline_engine.llm_judge import build_model_judge_callable

    backend_id = uuid.uuid4()
    init_exc = BackendInitialisationError(
        backend_id=backend_id,
        backend_name="Stub",
        reason="KeyError: missing",
        credentials_failed=True,
    )

    class _GetRaisingHub:
        async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> Any:
            raise init_exc

    check_def = CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_id="n1",
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={
            "answer_contract": "typed_questions",
            "field": "output",
            "backing": {"kind": "model_backend", "model_backend_id": str(backend_id)},
            "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        },
        failure_behaviour="warn",
    )
    judge = build_model_judge_callable(_GetRaisingHub(), str(backend_id))

    result = await CheckEngine().evaluate_result_async(
        {"output": "agent output"},
        check_def,
        model_judge_callable=judge,
    )

    assert result.outcome is JudgeOutcome.ERROR
    assert result.passed is False
    assert result.judge_verdict is not None
    assert result.judge_verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert "KeyError: missing" in result.detail


async def test_a_suite_judge_real_hub_init_failure_surfaces_the_cause_without_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cryptography.fernet import Fernet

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
    judge = build_suite_run_model_judge_callable(hub)
    caplog.set_level(logging.ERROR, logger="farna.core.pipeline_engine.llm_judge")

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(row.id)))

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(row.id) in detail
    assert "Stub Model (Demo)" in detail
    assert "credentials could not be resolved or decrypted" in detail
    assert "not an active model backend" not in detail
    assert canary not in detail
    assert canary not in caplog.text


async def test_a_suite_judge_pydantic_validation_init_failure_never_leaks_the_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cryptography.fernet import Fernet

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
    judge = build_suite_run_model_judge_callable(hub)

    with pytest.raises(JudgeExecutionError) as exc_info:
        judge({"output": "x"}, _judge_def(uuid.uuid4(), str(row.id)))

    detail = exc_info.value.detail
    assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
    assert str(row.id) in detail
    assert "Leaky Backend" in detail
    assert "hub initialisation failed" in detail
    assert "invalid model backend configuration or credentials" in detail
    assert "not an active model backend" not in detail
    assert canary not in detail
    assert canary not in caplog.text
