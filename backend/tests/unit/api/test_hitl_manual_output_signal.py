"""FAR-3152: the manual-OUTPUT signal must come from the submit route.

``submit_manual_output`` shares the manager's ``approve`` write path (a manual
node's output IS a decision), so the run-scoped evidence pack cannot tell the
two apart from its arguments alone. The submit route therefore passes an
EXPLICIT ``manual_output=True``, and ``HITLManager.approve`` records
``outcome="manual_output_submitted"`` with a null ``required_approvals``.

That single keyword argument is the entire basis for the distinction, so it is
pinned here: delete it from the route and the evidence silently reverts to a
false gate approval ("approved, 1 approval") while every other test stays
green. It is deliberately NOT inferred from a missing gate config, because
legacy gates share that shape.

The routes are called DIRECTLY (session, engine, principal and manager are
mocked) rather than through a ``TestClient``, so this module collects without
loading the application singleton.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from farna.api.routes.hitl import (
    ApproveRequest,
    ManualOutputRequest,
    approve_review,
    submit_manual_output,
)
from farna.auth.jwt import TenantPrincipal
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000100")
_REVIEW_ID = "gate-1"
_CLAIM_TOKEN = "tok-123"


def _principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="cr",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
        via_api_key=False,
        client_kind="browser",
    )


def _session() -> AsyncMock:
    session = AsyncMock()
    configure_mock_session(session, allow_empty_execute=True)
    return session


def _patched_route(manager_cls: MagicMock) -> list[object]:
    """Patch every route collaborator except the manual-output signal path.

    ``_prepare_hitl_decision``, ``_admit_gate_action``, ``set_rls_org`` and
    ``_build_resume_executor`` are the route's DB/engine seams - they are
    replaced so no database is needed. The SIGNAL path is left intact:
    route -> ``_run_hitl_manager`` -> ``_invoke_hitl_manager`` -> ``mgr.approve``.
    """
    return [
        patch("farna.api.routes.hitl.HITLManager", manager_cls),
        patch("farna.api.routes.hitl._prepare_hitl_decision", AsyncMock(return_value=None)),
        patch("farna.api.routes.hitl._admit_gate_action", AsyncMock(return_value=None)),
        patch("farna.api.routes.hitl.set_rls_org", AsyncMock(return_value=None)),
        patch(
            "farna.api.routes.hitl._build_resume_executor",
            MagicMock(return_value=MagicMock(resume=AsyncMock(return_value=None))),
        ),
    ]


async def _submit_manual_output(manager_cls: MagicMock) -> MagicMock:
    """Drive the manual-output submit route and return the manager instance."""
    manager_cls.return_value.approve = AsyncMock(return_value=MagicMock())
    patchers = _patched_route(manager_cls)
    for patcher in patchers:
        patcher.start()
    try:
        await submit_manual_output(
            run_id=_RUN_ID,
            review_id=_REVIEW_ID,
            req=ManualOutputRequest(claim_token=_CLAIM_TOKEN, output={"text": "human wrote this"}),
            session=_session(),
            engine=MagicMock(),
            principal=_principal(),
        )
    finally:
        for patcher in patchers:
            patcher.stop()
    return manager_cls.return_value


async def test_submit_manual_output_route_forwards_the_manual_output_signal() -> None:
    """Deleting ``manual_output=True`` from the submit route fails this test."""
    manager = await _submit_manual_output(MagicMock())

    assert manager.approve.await_args is not None
    assert manager.approve.await_args.kwargs["manual_output"] is True


async def test_plain_approve_route_never_passes_the_manual_output_signal() -> None:
    """A gate approval must never be recorded as a manual-output submission."""
    manager = MagicMock()
    manager.approve = AsyncMock(return_value=MagicMock())
    patchers = _patched_route(MagicMock(return_value=manager))
    for patcher in patchers:
        patcher.start()
    try:
        await approve_review(
            run_id=_RUN_ID,
            review_id=_REVIEW_ID,
            req=ApproveRequest(claim_token=_CLAIM_TOKEN),
            session=_session(),
            engine=MagicMock(),
            principal=_principal(),
        )
    finally:
        for patcher in patchers:
            patcher.stop()

    assert manager.approve.await_args is not None
    manual_output = manager.approve.await_args.kwargs.get("manual_output", False)
    assert manual_output is False
