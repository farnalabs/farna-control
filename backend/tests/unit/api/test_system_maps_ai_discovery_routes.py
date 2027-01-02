"""Unit coverage for the AI-assisted System Maps discovery route branches.

These exercise the guards inside ``discover_system_map`` and
``_resolve_discovery_check`` directly. The end-to-end behaviour (real Postgres,
real credential decryption) is covered by
``tests/integration/test_system_maps_ai_discovery.py``; this module pins the
route's decision matrix so the changed-lines coverage gate has unit-level
evidence for every branch.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.api.routes import system_maps as routes
from farna.api.schemas.system_maps import SystemMapDiscoveryRequest
from farna.auth.jwt import TenantPrincipal
from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.check_engine.typed_judge import JudgeOutcome
from farna.core.model_backend_hub import (
    BackendInitialisationError,
    BackendNotFoundError,
    BackendUnavailableError,
)
from farna.core.system_maps_ai_discovery import PROMPT_VERSION, RUBRIC_VERSION
from farna.core.system_maps_discovery import DiscoveryDraft
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_MAP_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_REVISION_ID = uuid.UUID("00000000-0000-0000-0000-000000000004")
_BACKEND_ID = uuid.UUID("00000000-0000-0000-0000-000000000005")
_WS = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_CHECK_ID = uuid.UUID("00000000-0000-0000-0000-000000000006")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000007")


def _principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="internal",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
        key_grants=frozenset({"system_maps_access"}),
    )


def _draft() -> DiscoveryDraft:
    return DiscoveryDraft(nodes=(), relationships=(), warnings=(), skipped=())


def _detail(exc: HTTPException) -> dict[str, Any]:
    assert isinstance(exc.detail, dict)
    return exc.detail


def _check_definition() -> CheckDefinition:
    return CheckDefinition(
        id=_CHECK_ID,
        org_id=_ORG_ID,
        pipeline_id=_PIPELINE_ID,
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={"answer_contract": "typed_questions", "questions": []},
        failure_behaviour="block",
        pass_threshold=0.5,
        version=3,
    )


def _check_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": _CHECK_ID,
        "organisation_id": _ORG_ID,
        "pipeline_id": _PIPELINE_ID,
        "name": "judge",
        "check_type": CheckType.MODEL_JUDGE.value,
        "config_json": {"answer_contract": "typed_questions", "questions": []},
        "pass_threshold": 0.5,
        "version": 3,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _inventory_session(backend_rows: list[Any] | None = None) -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    session.execute = AsyncMock()
    session.execute.side_effect = [
        *[MagicMock(scalars=MagicMock(return_value=[])) for _ in range(4)],
        MagicMock(scalars=MagicMock(return_value=backend_rows or [])),
    ]
    return session


class _Hub:
    def __init__(
        self,
        *,
        backend_ids: set[uuid.UUID],
        backend: Any = None,
        get_error: Exception | None = None,
    ) -> None:
        self.backend_ids = frozenset(backend_ids)
        self._backend = backend
        self._get_error = get_error
        self.initialise = AsyncMock()
        self.exited = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        self.exited = True
        return False

    async def get(self, _backend_id: uuid.UUID) -> Any:
        if self._get_error is not None:
            raise self._get_error
        return self._backend


class _CheckEngine:
    def __init__(self, outcome: JudgeOutcome) -> None:
        self._outcome = outcome
        self.calls: list[tuple[Any, Any, Any]] = []

    async def evaluate_result_async(
        self,
        output: Any,
        check_def: Any,
        *,
        model_judge_callable: Any = None,
    ) -> SimpleNamespace:
        self.calls.append((output, check_def, model_judge_callable))
        return SimpleNamespace(outcome=self._outcome)


@pytest.fixture(autouse=True)
def _allow_workspace_open() -> Iterator[None]:
    with patch.object(routes, "require_workspace_open", new_callable=AsyncMock):
        yield


@contextmanager
def _persistable() -> Iterator[None]:
    with patch.object(
        routes,
        "_persist_discovery_draft",
        new=AsyncMock(return_value=(SimpleNamespace(id=_MAP_ID), _REVISION_ID, 1)),
    ):
        yield


async def _call(
    session: AsyncMock,
    *,
    model_backend_id: uuid.UUID | None = None,
    check_definition_id: uuid.UUID | None = None,
) -> Any:
    request = SystemMapDiscoveryRequest(
        name="ai draft",
        workspace_id=_WS,
        model_backend_id=model_backend_id,
        check_definition_id=check_definition_id,
    )
    with _persistable():
        return await routes.discover_system_map(request, session=session, principal=_principal())


async def test_discover_rejects_check_definition_without_backend() -> None:
    session = _inventory_session()

    with pytest.raises(HTTPException) as exc_info:
        await _call(session, check_definition_id=_CHECK_ID)

    assert exc_info.value.status_code == 422
    assert _detail(exc_info.value)["code"] == "invalid_request"


def _check_session(row: Any) -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=row)))
    return session


@pytest.mark.parametrize(
    ("row", "expected_code"),
    [
        (None, "invalid_check_definition"),
        (_check_row(check_type="guardrail"), "invalid_check_definition"),
    ],
)
async def test_resolve_discovery_check_rejects_missing_or_non_model_judge(
    row: Any,
    expected_code: str,
) -> None:
    session = _check_session(row)

    with pytest.raises(HTTPException) as exc_info:
        await routes._resolve_discovery_check(
            session,
            check_id=_CHECK_ID,
            org_id=_ORG_ID,
        )

    assert exc_info.value.status_code == 422
    assert _detail(exc_info.value)["code"] == expected_code


async def test_resolve_discovery_check_does_not_consult_the_team_gate() -> None:
    session = _check_session(_check_row())

    with patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=object())) as gate:
        definition = await routes._resolve_discovery_check(
            session,
            check_id=_CHECK_ID,
            org_id=_ORG_ID,
        )

    gate.assert_not_awaited()
    assert definition.id == _CHECK_ID


async def test_resolve_discovery_check_rejects_non_typed_contract() -> None:
    session = _check_session(_check_row(config_json={"answer_contract": "legacy"}))

    with pytest.raises(HTTPException) as exc_info:
        await routes._resolve_discovery_check(
            session,
            check_id=_CHECK_ID,
            org_id=_ORG_ID,
        )

    assert exc_info.value.status_code == 422
    assert _detail(exc_info.value)["code"] == "invalid_check_definition"


async def test_resolve_discovery_check_builds_definition_from_row() -> None:
    session = _check_session(_check_row())

    definition = await routes._resolve_discovery_check(
        session,
        check_id=_CHECK_ID,
        org_id=_ORG_ID,
    )

    assert definition.id == _CHECK_ID
    assert definition.org_id == _ORG_ID
    assert definition.pipeline_id == _PIPELINE_ID
    assert definition.check_type is CheckType.MODEL_JUDGE
    assert definition.config["answer_contract"] == "typed_questions"
    assert definition.failure_behaviour == "block"
    assert definition.pass_threshold == 0.5
    assert definition.version == 3


async def test_discover_rejects_backend_not_visible_to_org() -> None:
    session = _inventory_session(backend_rows=[])

    with pytest.raises(HTTPException) as exc_info:
        await _call(session, model_backend_id=_BACKEND_ID)

    assert exc_info.value.status_code == 403
    assert _detail(exc_info.value)["code"] == "model_backend_unauthorised"


async def test_discover_rejects_team_scoped_backend() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=uuid.uuid4(), visibility="team")
    session = _inventory_session(backend_rows=[backend])

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=object())),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(session, model_backend_id=_BACKEND_ID)

    assert exc_info.value.status_code == 403
    assert _detail(exc_info.value)["code"] == "model_backend_unauthorised"


async def test_discover_reports_initialisation_failure_when_hub_skips_the_backend() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    init_error = BackendInitialisationError(
        backend_id=_BACKEND_ID,
        backend_name="Broken Backend",
        reason=("BackendDecryptError: Failed to decrypt credentials with key AKIAIOSFODNN7EXAMPLE\nwith details" + "x" * 600),
        credentials_failed=True,
    )
    hub = _Hub(backend_ids=set(), get_error=init_error)

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(session, model_backend_id=_BACKEND_ID)

    detail = _detail(exc_info.value)
    assert exc_info.value.status_code == 503
    assert detail["code"] == "model_backend_unavailable"
    assert detail["message"].startswith("Selected model backend could not be initialised: BackendDecryptError")
    assert "AKIAIOSFODNN7EXAMPLE" not in detail["message"]
    assert "\\nwith details" in detail["message"]
    assert "\n" not in detail["message"]
    assert "Broken Backend" not in detail["message"]
    assert len(detail["message"]) == len("Selected model backend could not be initialised: ") + 500
    assert hub.exited is True


async def test_discover_reports_unknown_backend_as_unauthorised() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids=set(), get_error=BackendNotFoundError(_BACKEND_ID))

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(session, model_backend_id=_BACKEND_ID)

    assert exc_info.value.status_code == 403
    assert _detail(exc_info.value) == {
        "code": "model_backend_unauthorised",
        "message": "Selected model backend is not active and authorised for this organisation",
    }
    assert hub.exited is True


@pytest.mark.parametrize(
    ("get_error", "expected_status", "expected_code"),
    [
        (BackendNotFoundError(_BACKEND_ID), 403, "model_backend_unauthorised"),
        (BackendUnavailableError(_BACKEND_ID), 503, "model_backend_unavailable"),
    ],
)
async def test_discover_maps_hub_get_errors(
    get_error: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID}, get_error=get_error)

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(session, model_backend_id=_BACKEND_ID)

    assert exc_info.value.status_code == expected_status
    assert _detail(exc_info.value)["code"] == expected_code
    assert hub.exited is True


@pytest.mark.parametrize(
    ("outcome", "expected_code"),
    [
        ("error", "model_backend_unavailable"),
        ("fallback", "model_backend_invalid_response"),
    ],
)
async def test_discover_refuses_non_accepted_ai_outcome(outcome: str, expected_code: str) -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID}, backend=MagicMock())

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        patch.object(
            routes,
            "enhance_discovery_with_outcome",
            new=AsyncMock(return_value=(_draft(), outcome)),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(session, model_backend_id=_BACKEND_ID)

    assert exc_info.value.status_code == 503
    assert _detail(exc_info.value)["code"] == expected_code
    assert hub.exited is True


async def test_discover_reraises_and_closes_hub_when_initialise_fails() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID})
    hub.initialise = AsyncMock(side_effect=RuntimeError("hub init failed"))
    request = SystemMapDiscoveryRequest(name="ai draft", workspace_id=_WS, model_backend_id=_BACKEND_ID)

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        pytest.raises(RuntimeError, match="hub init failed"),
    ):
        await routes.discover_system_map.__wrapped__(  # type: ignore[attr-defined]
            request,
            session=session,
            principal=_principal(),
        )

    assert hub.exited is True


async def test_discover_ai_without_check_gate_stays_unrequested() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID}, backend=MagicMock())

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        patch.object(
            routes,
            "enhance_discovery_with_outcome",
            new=AsyncMock(return_value=(_draft(), "accepted")),
        ),
    ):
        report = await _call(session, model_backend_id=_BACKEND_ID)

    assert report.ai_assisted is True
    assert report.check_gate_passed is None
    assert report.check_gate_verdict == "not_requested"
    assert report.provenance.evaluator_version is None
    assert hub.exited is True


async def test_discover_ai_success_records_provenance_and_check_pass() -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID}, backend=MagicMock())
    engine = _CheckEngine(JudgeOutcome.PASS)
    judge = MagicMock()

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        patch.object(
            routes,
            "enhance_discovery_with_outcome",
            new=AsyncMock(return_value=(_draft(), "accepted")),
        ),
        patch.object(routes, "_resolve_discovery_check", new=AsyncMock(return_value=_check_definition())),
        patch.object(routes, "build_discovery_model_judge_callable", return_value=judge),
        patch.object(routes, "CheckEngine", new=lambda: engine),
    ):
        report = await _call(
            session,
            model_backend_id=_BACKEND_ID,
            check_definition_id=_CHECK_ID,
        )

    assert report.ai_assisted is True
    assert report.check_gate_passed is True
    assert report.check_gate_verdict == "pass"
    assert report.provenance.mode == "ai_assisted"
    assert report.provenance.prompt_version == PROMPT_VERSION
    assert report.provenance.rubric_version == RUBRIC_VERSION
    assert report.provenance.evaluator_version == routes._DISCOVERY_EVALUATOR_VERSION
    assert report.provenance.selected_backend_id == _BACKEND_ID
    assert engine.calls[0][2] is judge
    assert hub.exited is True


@pytest.mark.parametrize(
    ("outcome", "verdict"),
    [
        (JudgeOutcome.FAIL, "fail"),
        (JudgeOutcome.ERROR, "error"),
    ],
)
async def test_discover_ai_check_gate_failure_is_422(outcome: JudgeOutcome, verdict: str) -> None:
    backend = SimpleNamespace(id=_BACKEND_ID, owner_team_id=None, visibility="org")
    session = _inventory_session(backend_rows=[backend])
    hub = _Hub(backend_ids={_BACKEND_ID}, backend=MagicMock())
    engine = _CheckEngine(outcome)

    with (
        patch.object(routes, "evaluate_team_gate", new=AsyncMock(return_value=None)),
        patch.object(routes, "create_secrets_backend", return_value=MagicMock()),
        patch.object(routes, "ModelBackendHub", new=lambda: hub),
        patch.object(
            routes,
            "enhance_discovery_with_outcome",
            new=AsyncMock(return_value=(_draft(), "accepted")),
        ),
        patch.object(routes, "_resolve_discovery_check", new=AsyncMock(return_value=_check_definition())),
        patch.object(routes, "build_discovery_model_judge_callable", return_value=MagicMock()),
        patch.object(routes, "CheckEngine", new=lambda: engine),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _call(
            session,
            model_backend_id=_BACKEND_ID,
            check_definition_id=_CHECK_ID,
        )

    assert exc_info.value.status_code == 422
    assert _detail(exc_info.value)["code"] == "check_gate_failed"
    assert _detail(exc_info.value)["verdict"] == verdict
    assert hub.exited is True
