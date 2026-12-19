"""BDD step definitions: first-run readiness and per-account wizard dismissal."""

import contextlib
import uuid
from unittest.mock import AsyncMock, patch

from pytest_bdd import given, parsers, scenarios, then, when

from farna.core.first_run import FirstRunReadiness, RunnerReadiness

with contextlib.suppress(FileNotFoundError, OSError):
    scenarios("../features/onboarding/sdlc_onboarding.feature")

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _state(request) -> dict[str, object]:
    state = getattr(request.node, "_first_run_state", None)
    if state is None:
        state = {
            "dismissed": False,
            "actionable_steps": ["model_backend", "pipeline"],
            "runner_state": "not_ready",
        }
        request.node._first_run_state = state
    return state


def _readiness(request) -> FirstRunReadiness:
    state = _state(request)
    actionable = list(state["actionable_steps"])  # type: ignore[arg-type]
    dismissed = bool(state["dismissed"])
    return FirstRunReadiness(
        model_backend_configured=False,
        pipeline_exists=False,
        successful_terminal_run_exists=False,
        runner_readiness=RunnerReadiness(
            state=state["runner_state"],  # type: ignore[arg-type]
            runner="Bundled Runner (Docker)",
            reason="No Docker engine endpoint is configured on this deployment, so the bundled runner cannot dispatch.",
            fix="Point FARNA_CONTROL_DOCKER_HOST (or DOCKER_HOST) at a reachable Docker engine, then re-check the Runners page.",
        ),
        actionable_steps=actionable,
        dismissed=dismissed,
        should_show=(not dismissed) and bool(actionable),
    )


def _readiness_patches(request):
    async def _record(session, org_id, account_id) -> None:
        _ = session, org_id, account_id
        _state(request)["dismissed"] = True

    return (
        patch("farna.api.routes.onboarding.docker_engine_configured", return_value=False),
        patch(
            "farna.api.routes.onboarding.build_first_run_readiness",
            new=AsyncMock(side_effect=lambda *args, **kwargs: _readiness(request)),
        ),
        patch("farna.api.routes.onboarding._record_dismissal", new=AsyncMock(side_effect=_record)),
    )


def _read_readiness(client, request) -> None:
    with contextlib.ExitStack() as stack:
        for patcher in _readiness_patches(request):
            stack.enter_context(patcher)
        request.node._resp = client.get("/api/v1/onboarding/first-run")


@given("a fresh first-run readiness state")
def fresh_readiness_state(request) -> None:
    request.node._first_run_state = None
    _state(request)


@given("the caller cannot complete any first-run step")
def caller_cannot_complete_any_step(request) -> None:
    _state(request)["actionable_steps"] = []
    _state(request)["runner_state"] = "unknown"


@when("I GET the first-run readiness")
def get_first_run_readiness(client, request) -> None:
    _read_readiness(client, request)


@when("I dismiss the first-run wizard")
def dismiss_first_run_wizard(client, request) -> None:
    with contextlib.ExitStack() as stack:
        for patcher in _readiness_patches(request):
            stack.enter_context(patcher)
        request.node._resp = client.post("/api/v1/onboarding/dismiss")


@then("a subsequent first-run readiness read reports dismissed true and should_show false")
def subsequent_readiness_reports_dismissed(client, request) -> None:
    _read_readiness(client, request)
    body = request.node._resp.json()
    assert body["dismissed"] is True, f"Expected dismissed=true, got {body}"
    assert body["should_show"] is False, f"Expected should_show=false, got {body}"


@then("the readiness reports should_show true for model_backend and pipeline")
def readiness_reports_actionable_steps(request) -> None:
    body = request.node._resp.json()
    assert body["should_show"] is True, f"Expected should_show=true, got {body}"
    assert body["actionable_steps"] == ["model_backend", "pipeline"], f"Unexpected actionable_steps: {body}"
    assert body["dismissed"] is False, f"Expected dismissed=false, got {body}"


@then(parsers.parse("the readiness reports a {state} runner without gating the wizard"))
def readiness_reports_runner(state: str, request) -> None:
    body = request.node._resp.json()
    runner = body["runner_readiness"]
    assert runner["state"] == state, f"Expected runner state {state}, got {runner}"
    assert runner["required_for_first_run"] is False, f"Runner must not gate the first run: {runner}"


@then("the readiness reports should_show false with no actionable steps")
def readiness_reports_not_shown(request) -> None:
    body = request.node._resp.json()
    assert body["should_show"] is False, f"Expected should_show=false, got {body}"
    assert not body["actionable_steps"], f"Expected no actionable_steps, got {body}"
    assert body["dismissed"] is False, f"Expected dismissed=false, got {body}"
