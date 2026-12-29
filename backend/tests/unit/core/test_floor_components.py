"""Unit tests for the policy-floor component presence checks (FLOOR-04)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import farna.core.egress_broker as egress_broker
import farna.core.policy_decision.point as policy_decision_point
import farna.core.policy_enforcement.point as policy_enforcement_point
import farna.floor_components as floor_components
from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.pipeline_engine.error_codes import (
    ERROR_CODE_REGISTRY,
    error_code_map_conflicts,
    exception_error_code,
)
from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs
from farna.floor_components import (
    FLOOR_COMPONENT_ABSENT_SENTENCES,
    FLOOR_COMPONENT_FAILURE_CODES,
    FLOOR_COMPONENTS,
    FloorComponent,
    FloorComponentAbsentError,
    floor_component_present,
    require_floor_component,
    require_floor_components,
)

_REMOVALS = [
    (FloorComponent.POLICY_DECISION_POINT, policy_decision_point, "PolicyDecisionPoint"),
    (FloorComponent.POLICY_ENFORCEMENT_POINT, policy_enforcement_point, "PolicyEnforcementPoint"),
    (FloorComponent.EGRESS_MEDIATOR, egress_broker, "default_egress_broker"),
]


def _is_one_sentence(text: str) -> bool:
    return text.endswith(".") and text.count(".") == 1


def test_all_floor_components_are_present_in_a_healthy_install() -> None:
    for component in FLOOR_COMPONENTS:
        assert floor_component_present(component)
    require_floor_components()


def test_floor_component_vocabulary_is_closed_with_distinct_codes_and_one_sentence_each() -> None:
    assert set(FloorComponent) == set(FLOOR_COMPONENTS)
    assert len(FLOOR_COMPONENTS) == 3
    assert set(FLOOR_COMPONENT_FAILURE_CODES) == set(FLOOR_COMPONENTS)
    assert set(FLOOR_COMPONENT_ABSENT_SENTENCES) == set(FLOOR_COMPONENTS)
    assert len(set(FLOOR_COMPONENT_FAILURE_CODES.values())) == 3
    assert len(set(FLOOR_COMPONENT_ABSENT_SENTENCES.values())) == 3
    for component in FLOOR_COMPONENTS:
        assert FLOOR_COMPONENT_FAILURE_CODES[component].startswith("floor.")
        assert _is_one_sentence(FLOOR_COMPONENT_ABSENT_SENTENCES[component])


@pytest.mark.parametrize(("component", "module", "attribute"), _REMOVALS)
def test_removing_each_component_raises_named_failure_code_and_one_sentence(
    component: FloorComponent,
    module: object,
    attribute: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, attribute, None)
    assert not floor_component_present(component)
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        require_floor_component(component)
    error = exc_info.value
    assert error.component is component
    assert error.error_code == FLOOR_COMPONENT_FAILURE_CODES[component]
    assert error.sentence == FLOOR_COMPONENT_ABSENT_SENTENCES[component]
    assert _is_one_sentence(error.sentence)
    assert str(error) == f"{error.error_code}: {error.sentence}"
    with pytest.raises(FloorComponentAbsentError) as bundle_exc:
        require_floor_components()
    assert bundle_exc.value.component is component


def test_component_names_are_normalised_and_unknown_names_are_rejected() -> None:
    error = FloorComponentAbsentError("egress_mediator")
    assert error.component is FloorComponent.EGRESS_MEDIATOR
    assert floor_component_present("egress_mediator")
    require_floor_component("egress_mediator")
    with pytest.raises(ValueError, match="unknown_component"):
        FloorComponentAbsentError("unknown_component")


def test_unimportable_component_module_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_import_error(_name: str) -> object:
        raise ImportError("component module is not installed")

    monkeypatch.setattr(floor_components, "importlib", SimpleNamespace(import_module=_raise_import_error))
    for component in FLOOR_COMPONENTS:
        assert not floor_component_present(component)
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        require_floor_components()
    assert exc_info.value.component is FloorComponent.POLICY_DECISION_POINT


def test_missing_component_symbol_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(policy_decision_point, "PolicyDecisionPoint", raising=True)
    assert not floor_component_present(FloorComponent.POLICY_DECISION_POINT)


def test_non_callable_component_symbol_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy_enforcement_point, "PolicyEnforcementPoint", object())
    assert not floor_component_present(FloorComponent.POLICY_ENFORCEMENT_POINT)


@pytest.mark.parametrize(
    ("broker", "expected_present"),
    [
        (None, False),
        (SimpleNamespace(mint_token=None), False),
        (SimpleNamespace(), False),
        (SimpleNamespace(mint_token=lambda: None), True),
    ],
)
def test_egress_mediator_requires_a_broker_that_can_mint(
    broker: object,
    expected_present: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(egress_broker, "default_egress_broker", lambda: broker)
    assert floor_component_present(FloorComponent.EGRESS_MEDIATOR) is expected_present


def test_egress_mediator_factory_symbol_must_be_callable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_broker, "default_egress_broker", None)
    assert not floor_component_present(FloorComponent.EGRESS_MEDIATOR)


def test_floor_absent_error_maps_to_registered_failure_code() -> None:
    assert not error_code_map_conflicts()
    for component in FLOOR_COMPONENTS:
        code = FLOOR_COMPONENT_FAILURE_CODES[component]
        assert exception_error_code(FloorComponentAbsentError(component)) == code
        assert code in ERROR_CODE_REGISTRY
        assert ERROR_CODE_REGISTRY[code].retryable is False


@pytest.mark.parametrize(("component", "module", "attribute"), _REMOVALS)
def test_translated_and_mint_refusal_responses_carry_code_and_one_sentence(
    component: FloorComponent,
    module: object,
    attribute: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.api import db_error_handling

    monkeypatch.setattr(module, attribute, None)
    error = FloorComponentAbsentError(component)
    response = db_error_handling.mint_refusal_http(error)
    assert response.status_code == 409
    assert response.detail == str(error)
    with pytest.raises(HTTPException) as exc_info:
        db_error_handling._translate_wrapped_exception(error, "floor.test")
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == str(error)


async def test_sandbox_agent_impl_refuses_absent_floor_component_before_route_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Floor refusal happens at the top of _sandbox_agent_impl, before route
    resolution builds a hub or selects a provider."""
    import farna.core.pipeline_engine.node_runner as node_runner
    from farna.core.pipeline_engine.sandbox_agent import entrypoint as sandbox_entrypoint

    route_calls: list[tuple[object, ...]] = []

    async def _route_must_not_resolve(*args: object, **kwargs: object) -> object:
        route_calls.append(args)
        raise AssertionError("route resolution must not run when a floor component is absent")

    monkeypatch.setattr(policy_decision_point, "PolicyDecisionPoint", None)
    monkeypatch.setattr(sandbox_entrypoint, "_resolve_sandbox_dispatch_route_for_run", _route_must_not_resolve)
    config = node_runner._build_sandbox_node_config(
        {
            "id": str(uuid.uuid4()),
            "node_type": "sandbox_agent",
            "mode": "llm",
            "template_id": "opencode",
            "agent_prompt": "inline prompt",
            "agent_commands": ["echo hi"],
        },
        session_factory=lambda: None,
    )
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        await sandbox_entrypoint._sandbox_agent_impl({}, config=config)
    assert exc_info.value.component is FloorComponent.POLICY_DECISION_POINT
    assert route_calls == []


@pytest.mark.parametrize("component", FLOOR_COMPONENTS)
def test_floor_component_refusal_is_never_retried_by_a_failure_policy(component: FloorComponent) -> None:
    from farna.core.pipeline_engine.retry_policy import retry_after_policy

    code = FLOOR_COMPONENT_FAILURE_CODES[component]
    assert retry_after_policy({"on": ["failure"], "max_retries": 1}, "failed", code) is None
    assert retry_after_policy({"max_retries": 1}, "failed", code) is None


def test_executor_marks_floor_refusal_not_retry_policy_eligible() -> None:
    from farna.core.pipeline_engine.executor import PipelineExecutor

    executor = object.__new__(PipelineExecutor)
    error = FloorComponentAbsentError(FloorComponent.POLICY_DECISION_POINT)
    status, error_code, _detail, _usage, eligible = executor._execute_handle_stream_exceptions(
        error,
        run_id=uuid.uuid4(),
        node_token_usage=None,
        retry_policy_eligible=True,
    )
    assert status == "failed"
    assert error_code == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_DECISION_POINT]
    assert eligible is False


async def test_enforce_runner_dispatch_policy_refuses_absent_enforcement_point_before_db_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(policy_enforcement_point, "PolicyEnforcementPoint", None)
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        await enforce_runner_dispatch_policy(session_factory=None, org_id=None, run_id="not-a-uuid")
    assert exc_info.value.component is FloorComponent.POLICY_ENFORCEMENT_POINT
    assert exc_info.value.error_code == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_ENFORCEMENT_POINT]


def test_build_sandbox_envs_refuses_absent_egress_mediator_before_minting(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.pipeline_engine.node_sandbox_commands as sandbox_commands

    def _mint_must_not_run(**_kwargs: object) -> dict[str, str]:
        raise AssertionError("the broker token must not be minted when the mediator is absent")

    monkeypatch.setattr(egress_broker, "default_egress_broker", None)
    monkeypatch.setattr(sandbox_commands, "build_container_egress_env", _mint_must_not_run)
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        _build_sandbox_envs(
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id="org-1",
            input_json="{}",
            sandbox_mode="script",
            env_vars_extra={},
        )
    assert exc_info.value.component is FloorComponent.EGRESS_MEDIATOR
    assert exc_info.value.sentence == FLOOR_COMPONENT_ABSENT_SENTENCES[FloorComponent.EGRESS_MEDIATOR]


async def test_tracker_intake_maps_absent_floor_component_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.api.routes import webhooks

    class _Session:
        def begin(self) -> object:
            class _Tx:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *_args: object) -> bool:
                    return False

            return _Tx()

    async def _raise_floor_absent(**_kwargs: object) -> None:
        raise FloorComponentAbsentError(FloorComponent.POLICY_ENFORCEMENT_POINT)

    monkeypatch.setattr(webhooks, "_receive_tracker_intake", _raise_floor_absent)
    with pytest.raises(HTTPException) as exc_info:
        await webhooks._run_tracker_intake(
            session=_Session(),
            system_session=object(),
            principal=None,
            trigger_id=uuid.uuid4(),
            provider="github",
            request=object(),
            raw_body=b"{}",
            headers={},
            state=SimpleNamespace(),
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == str(FloorComponentAbsentError(FloorComponent.POLICY_ENFORCEMENT_POINT))
