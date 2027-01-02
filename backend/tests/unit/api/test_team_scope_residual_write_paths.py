"""FAR-2880: every any-credential write surface honours the credential's team.

PR #3628 (FAR-2781) bound the shared owner-team validators and the pipeline
PATCH transition. This module covers the write surfaces that sweep did not
reach:

* trigger writes (the in-transaction gate locked the pipeline but only bounded
  TEAM-PRIVATE rows through ``evaluate_team_gate``);
* model-backend create and update (any-credential routes that persisted a
  client-supplied ``owner_team_id`` and had no shared validator at all);
* manual run creation (``POST /runs``);
* the pipeline in-transaction mutation gate (pause/resume and every other
  mutation funnel);
* the MCP ``set_resource_owner_team`` NEW-owner direction.

Each surface is driven with a team-A-scoped principal and a team-B-owned target
and must refuse with the SAME typed boundary error (the machine-readable code,
not prose); the write must never be awaited. Controls cover the org-wide key,
the same-team target and the NULL-owner (org-level) target.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.sql import Select

import farna.api.mcp_server as ms
from farna.api.mcp_tools import pipelines as mcp_pipelines
from farna.api.routes import model_backends as model_backends_module
from farna.api.routes.model_backends import ModelBackendCreate, ModelBackendUpdate, _EndpointUpdate
from farna.api.routes.pipelines import _reapply_team_gate_inside_mutation_txn
from farna.api.routes.triggers import _require_team_gate_in_txn
from farna.api.services import run_application as run_application_module
from farna.api.services.run_application import ManualRunCommand, create_manual_run
from farna.api.team_scope import TEAM_BOUNDARY_VIOLATION_CODE, enforce_principal_team_scope
from farna.auth.jwt import TenantPrincipal
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.api.test_mcp_server_coverage_gaps import _AuthContext

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
_BACKEND_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d4")


def _principal(*, team_id: uuid.UUID | None, org_role: str = "operator") -> TenantPrincipal:
    return TenantPrincipal(
        username="apply-key",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=org_role,
        via_api_key=True,
        team_id=team_id,
    )


def _boundary_exception(principal_team_id: uuid.UUID, owner_team_id: uuid.UUID) -> HTTPException:
    """Build the production typed boundary refusal via its real constructor."""
    with pytest.raises(HTTPException) as exc_info:
        enforce_principal_team_scope(_principal(team_id=principal_team_id), owner_team_id)
    return exc_info.value


def _assert_typed_boundary(exc_info: Any) -> None:
    """Assert the refusal is the shared typed boundary error (code, not prose)."""
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["error"] == TEAM_BOUNDARY_VIOLATION_CODE


async def _run_gate_then_write(gate: Any, write: AsyncMock) -> None:
    """Await *gate*, then the caller's write — a refusal must leave the write unreached."""
    await gate
    await write()


def _pipeline_row(*, owner_team_id: uuid.UUID | None, visibility: str = "org") -> MagicMock:
    row = MagicMock()
    row.id = _PIPELINE_ID
    row.owner_team_id = owner_team_id
    row.visibility = visibility
    return row


def _session_serving_pipeline(row: MagicMock) -> AsyncMock:
    """Strict session double whose pipeline SELECT returns *row*."""
    session = configure_mock_session(AsyncMock())
    fallback = session.execute.side_effect

    async def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(stmt, Select) and "FROM pipelines" in str(stmt):
            result = MagicMock()
            result.scalar_one_or_none.return_value = row
            return result
        return fallback(stmt, *args, **kwargs)

    session.execute = AsyncMock(side_effect=_execute)
    return session


# ---------------------------------------------------------------------------
# 1. Trigger writes: the locked pipeline's owner team
# ---------------------------------------------------------------------------


class TestTriggerWrites:
    """``_require_team_gate_in_txn`` bounds ANY owned pipeline, not just team-private."""

    async def _gate(self, principal: TenantPrincipal, row: MagicMock) -> Any:
        session = _session_serving_pipeline(row)
        return await _require_team_gate_in_txn(session, principal, _PIPELINE_ID)

    async def test_team_a_key_cannot_write_triggers_on_a_team_b_org_visible_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        create_trigger = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await _run_gate_then_write(self._gate(_principal(team_id=_TEAM_A), row), create_trigger)
        _assert_typed_boundary(exc_info)
        create_trigger.assert_not_awaited()

    async def test_admin_role_team_a_key_cannot_write_triggers_on_a_team_b_pipeline(self) -> None:
        """The boundary is decided on the locked row BEFORE the evaluator's admin arm."""
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        with pytest.raises(HTTPException) as exc_info:
            await self._gate(_principal(team_id=_TEAM_A, org_role="admin"), row)
        _assert_typed_boundary(exc_info)

    async def test_org_wide_key_may_write_triggers_on_a_team_b_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        resolved = await self._gate(_principal(team_id=None), row)
        assert resolved is row

    async def test_team_a_key_may_write_triggers_on_its_own_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_A, visibility="team")
        resolved = await self._gate(_principal(team_id=_TEAM_A), row)
        assert resolved is row

    async def test_null_owner_target_is_writable_by_a_team_scoped_key(self) -> None:
        row = _pipeline_row(owner_team_id=None, visibility="org")
        resolved = await self._gate(_principal(team_id=_TEAM_A), row)
        assert resolved is row


# ---------------------------------------------------------------------------
# 2. Pipeline mutation gate (pause / resume and every sibling mutation)
# ---------------------------------------------------------------------------


class TestPipelineMutationGate:
    """``_reapply_team_gate_inside_mutation_txn`` bounds the locked row's owner."""

    async def _gate(self, principal: TenantPrincipal, row: MagicMock) -> Any:
        session = _session_serving_pipeline(row)
        return await _reapply_team_gate_inside_mutation_txn(session, principal, _PIPELINE_ID)

    async def test_team_a_key_cannot_mutate_a_team_b_org_visible_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        mutation = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await _run_gate_then_write(self._gate(_principal(team_id=_TEAM_A), row), mutation)
        _assert_typed_boundary(exc_info)
        mutation.assert_not_awaited()

    async def test_admin_role_team_a_key_cannot_mutate_a_team_b_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        with pytest.raises(HTTPException) as exc_info:
            await self._gate(_principal(team_id=_TEAM_A, org_role="admin"), row)
        _assert_typed_boundary(exc_info)

    async def test_org_wide_key_may_mutate_a_team_b_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_B, visibility="org")
        locked = await self._gate(_principal(team_id=None), row)
        assert locked is row

    async def test_team_a_key_may_mutate_its_own_pipeline(self) -> None:
        row = _pipeline_row(owner_team_id=_TEAM_A, visibility="org")
        locked = await self._gate(_principal(team_id=_TEAM_A), row)
        assert locked is row

    async def test_null_owner_target_is_mutable_by_a_team_scoped_key(self) -> None:
        row = _pipeline_row(owner_team_id=None, visibility="org")
        locked = await self._gate(_principal(team_id=_TEAM_A), row)
        assert locked is row


# ---------------------------------------------------------------------------
# 3. POST /runs -> create_manual_run
# ---------------------------------------------------------------------------


class TestManualRunBoundary:
    """A run is never created for a pipeline outside the credential's team."""

    @staticmethod
    def _req() -> ManualRunCommand:
        return ManualRunCommand(pipeline_id=_PIPELINE_ID, input_payload={}, work_item_refs=None)

    async def _create(
        self,
        principal: TenantPrincipal,
        pipeline: MagicMock,
    ) -> tuple[MagicMock, MagicMock, AsyncMock]:
        create_run = AsyncMock(return_value=MagicMock())
        snapshot = MagicMock(graph_json={})
        with (
            patch.object(run_application_module, "get_pipeline", new=AsyncMock(return_value=pipeline)),
            patch.object(run_application_module, "create_snapshot_from_live_graph", new=AsyncMock(return_value=snapshot)) as snapshot_write,
            patch.object(run_application_module, "_validate_run_input_basics", new=AsyncMock()),
            patch.object(run_application_module, "_enforce_trigger_rate_limit", new=AsyncMock(return_value="rl")),
            patch.object(run_application_module, "create_run", new=create_run),
        ):
            await create_manual_run(AsyncMock(), principal, self._req())
        return pipeline, snapshot_write, create_run

    async def test_team_a_key_cannot_create_a_run_on_a_team_b_pipeline(self) -> None:
        create_run = AsyncMock()
        with (
            patch.object(run_application_module, "get_pipeline", new=AsyncMock(return_value=_pipeline_row(owner_team_id=_TEAM_B))),
            patch.object(run_application_module, "create_snapshot_from_live_graph", new=AsyncMock()) as snapshot_write,
            patch.object(run_application_module, "create_run", new=create_run),
            pytest.raises(HTTPException) as exc_info,
        ):
            await create_manual_run(AsyncMock(), _principal(team_id=_TEAM_A), self._req())
        _assert_typed_boundary(exc_info)
        snapshot_write.assert_not_awaited()
        create_run.assert_not_awaited()

    async def test_org_wide_key_may_create_a_run_on_a_team_b_pipeline(self) -> None:
        _pipeline, _snapshot, create_run = await self._create(
            _principal(team_id=None),
            _pipeline_row(owner_team_id=_TEAM_B),
        )
        create_run.assert_awaited_once()

    async def test_team_a_key_may_create_a_run_on_its_own_pipeline(self) -> None:
        _pipeline, _snapshot, create_run = await self._create(
            _principal(team_id=_TEAM_A),
            _pipeline_row(owner_team_id=_TEAM_A),
        )
        create_run.assert_awaited_once()

    async def test_null_owner_pipeline_is_runnable_by_a_team_scoped_key(self) -> None:
        _pipeline, _snapshot, create_run = await self._create(
            _principal(team_id=_TEAM_A),
            _pipeline_row(owner_team_id=None),
        )
        create_run.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. Model-backend create (any-credential)
# ---------------------------------------------------------------------------


def _backend_session(*, team_found: bool = True) -> AsyncMock:
    """Session double serving the team lookup and the uniqueness SELECT."""
    session = configure_mock_session(AsyncMock())
    fallback = session.execute.side_effect

    async def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        statement = str(stmt) if isinstance(stmt, Select) else ""
        if isinstance(stmt, Select) and "FROM teams" in statement:
            result = MagicMock()
            result.first.return_value = (_TEAM_A,) if team_found else None
            return result
        if isinstance(stmt, Select) and "FROM model_backends" in statement:
            result = MagicMock()
            result.scalar_one_or_none.return_value = None
            return result
        return fallback(stmt, *args, **kwargs)

    session.execute = AsyncMock(side_effect=_execute)
    return session


class TestModelBackendCreateBoundary:
    """``_create_backend_in_transaction`` validates the client-supplied owner team."""

    @staticmethod
    def _request(owner_team_id: uuid.UUID | None) -> ModelBackendCreate:
        return ModelBackendCreate(
            name="team-a-backend",
            workspace_id=uuid.uuid4(),
            display_name="Team A Backend",
            provider="openai",
            model_id="gpt-4",
            api_key="sk-literal",
            owner_team_id=owner_team_id,
        )

    async def _create(
        self,
        principal: TenantPrincipal,
        owner_team_id: uuid.UUID | None,
        *,
        team_found: bool = True,
    ) -> tuple[AsyncMock, AsyncMock]:
        create_backend = AsyncMock(return_value=MagicMock(id=_BACKEND_ID))
        resolve_credential = AsyncMock(return_value=("sk-literal", AsyncMock()))
        with (
            patch.object(model_backends_module, "set_mutation_row_lock_timeout", new=AsyncMock()),
            patch.object(model_backends_module, "set_rls_org", new=AsyncMock()),
            patch.object(model_backends_module, "set_rls_user_context", new=AsyncMock()),
            patch.object(model_backends_module, "_resolve_credential_or_422", new=resolve_credential),
            patch.object(model_backends_module, "_encrypt", new=MagicMock(return_value=b"cipher")),
            patch.object(model_backends_module, "create_model_backend", new=create_backend),
            patch.object(model_backends_module, "require_workspace_open", new=AsyncMock()),
            patch("farna.api.team_scope.team_membership_exists", new=AsyncMock(return_value=True)),
        ):
            await model_backends_module._create_backend_in_transaction(
                _backend_session(team_found=team_found),
                self._request(owner_team_id),
                principal,
                MagicMock(),
                {},
                None,
            )
        return create_backend, resolve_credential

    async def test_team_a_key_cannot_create_a_team_b_backend(self) -> None:
        create_backend = AsyncMock()
        resolve_credential = AsyncMock()
        with (
            patch.object(model_backends_module, "set_mutation_row_lock_timeout", new=AsyncMock()),
            patch.object(model_backends_module, "set_rls_org", new=AsyncMock()),
            patch.object(model_backends_module, "set_rls_user_context", new=AsyncMock()),
            patch.object(model_backends_module, "_resolve_credential_or_422", new=resolve_credential),
            patch.object(model_backends_module, "create_model_backend", new=create_backend),
            patch.object(model_backends_module, "require_workspace_open", new=AsyncMock()),
            pytest.raises(HTTPException) as exc_info,
        ):
            await model_backends_module._create_backend_in_transaction(
                _backend_session(),
                self._request(_TEAM_B),
                _principal(team_id=_TEAM_A, org_role="admin"),
                MagicMock(),
                {},
                None,
            )
        _assert_typed_boundary(exc_info)
        resolve_credential.assert_not_awaited()
        create_backend.assert_not_awaited()

    async def test_org_wide_key_may_assign_a_team_b_backend(self) -> None:
        create_backend, _resolve = await self._create(_principal(team_id=None, org_role="admin"), _TEAM_B)
        create_backend.assert_awaited_once()

    async def test_team_a_key_may_create_its_own_team_backend(self) -> None:
        create_backend, _resolve = await self._create(_principal(team_id=_TEAM_A), _TEAM_A)
        create_backend.assert_awaited_once()

    async def test_null_owner_backend_is_creatable_by_a_team_scoped_key(self) -> None:
        create_backend, _resolve = await self._create(_principal(team_id=_TEAM_A), None)
        create_backend.assert_awaited_once()


# ---------------------------------------------------------------------------
# 5. Model-backend update (any-credential)
# ---------------------------------------------------------------------------


def _update_context(*, owner_team_id: uuid.UUID | None) -> SimpleNamespace:
    existing = SimpleNamespace(
        owner_team_id=owner_team_id,
        visibility="org",
        default_params={},
        credentials_ciphertext=b"encrypted",
    )
    return SimpleNamespace(
        existing=existing,
        secrets_backend=AsyncMock(),
        secret_payload={"api_key": "sk-literal"},
        credential_base_url=None,
        existing_legacy=None,
        current_base_url=None,
        credential_present=True,
    )


class TestModelBackendUpdateBoundary:
    """``_update_backend_tx`` gates an owner-team / visibility transition."""

    @staticmethod
    @contextmanager
    def _patched_update(update_backend: AsyncMock, *, current_owner: uuid.UUID | None) -> Iterator[None]:
        context = _update_context(owner_team_id=current_owner)
        with (
            patch.object(model_backends_module, "set_rls_org", new=AsyncMock()),
            patch.object(model_backends_module, "set_rls_user_context", new=AsyncMock()),
            patch.object(model_backends_module, "_stringify_fallback_ids", new=AsyncMock()),
            patch.object(model_backends_module, "_load_update_state", new=AsyncMock(return_value=context)),
            patch.object(
                model_backends_module,
                "_resolve_endpoint_update",
                new=MagicMock(return_value=_EndpointUpdate(update=False, requested_base_url=None, changed=False)),
            ),
            patch.object(model_backends_module, "_recover_stored_api_key", new=AsyncMock()),
            patch.object(model_backends_module, "_apply_api_key_update", new=AsyncMock(return_value=None)),
            patch.object(model_backends_module, "_apply_endpoint_secret_update", new=MagicMock()),
            patch.object(model_backends_module, "_persist_secret_payload", new=AsyncMock()),
            patch.object(model_backends_module, "update_model_backend", new=update_backend),
            patch.object(model_backends_module, "_effective_base_url", new=MagicMock(return_value=None)),
            patch.object(model_backends_module, "_to_response", new=MagicMock(return_value=MagicMock())),
            patch.object(model_backends_module, "_health_credential", new=MagicMock(return_value=None)),
            patch.object(model_backends_module, "_build_endpoint_audit", new=MagicMock(return_value=None)),
            patch("farna.api.team_scope.team_membership_exists", new=AsyncMock(return_value=True)),
        ):
            yield

    async def _update(
        self,
        principal: TenantPrincipal,
        *,
        current_owner: uuid.UUID | None,
        new_owner: uuid.UUID | None,
    ) -> AsyncMock:
        update_backend = AsyncMock(return_value=MagicMock())
        with self._patched_update(update_backend, current_owner=current_owner):
            await model_backends_module._update_backend_tx(
                _backend_session(),
                _BACKEND_ID,
                principal,
                ModelBackendUpdate(owner_team_id=new_owner),
                MagicMock(),
                {"owner_team_id": new_owner},
            )
        return update_backend

    async def test_team_a_key_cannot_reassign_its_backend_to_team_b(self) -> None:
        update_backend = AsyncMock()
        with (
            self._patched_update(update_backend, current_owner=_TEAM_A),
            pytest.raises(HTTPException) as exc_info,
        ):
            await model_backends_module._update_backend_tx(
                _backend_session(),
                _BACKEND_ID,
                _principal(team_id=_TEAM_A, org_role="admin"),
                ModelBackendUpdate(owner_team_id=_TEAM_B),
                MagicMock(),
                {"owner_team_id": _TEAM_B},
            )
        _assert_typed_boundary(exc_info)
        update_backend.assert_not_awaited()

    async def test_org_wide_key_may_reassign_a_team_a_backend_to_team_b(self) -> None:
        update_backend = await self._update(
            _principal(team_id=None, org_role="admin"),
            current_owner=_TEAM_A,
            new_owner=_TEAM_B,
        )
        update_backend.assert_awaited_once()

    async def test_team_a_key_may_keep_its_backend_in_team_a(self) -> None:
        update_backend = await self._update(
            _principal(team_id=_TEAM_A),
            current_owner=_TEAM_A,
            new_owner=_TEAM_A,
        )
        update_backend.assert_awaited_once()

    async def test_null_owner_backend_keeps_a_null_owner_for_a_team_scoped_key(self) -> None:
        update_backend = await self._update(
            _principal(team_id=_TEAM_A),
            current_owner=None,
            new_owner=None,
        )
        update_backend.assert_awaited_once()


# ---------------------------------------------------------------------------
# 6. MCP set_resource_owner_team: both directions, one typed envelope
# ---------------------------------------------------------------------------


def _mcp_principal(team_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
        team_id=team_id,
    )


class TestMcpOwnerTeamHelpers:
    """The two helpers raise the tool's own typed arm for BOTH team directions."""

    async def test_simple_helper_new_owner_boundary_raises_the_typed_arm(self) -> None:
        row = SimpleNamespace(organisation_id=_ORG_ID, owner_team_id=_TEAM_A, visibility="org")
        update_backend = AsyncMock()
        with (
            patch("farna.db.crud.model_backend.get_model_backend", new=AsyncMock(return_value=row)),
            patch("farna.db.crud.model_backend.update_model_backend", new=update_backend),
            pytest.raises(mcp_pipelines._OwnerTeamScopeDeniedError),
        ):
            await mcp_pipelines._apply_owner_team_simple(
                AsyncMock(),
                _mcp_principal(_TEAM_A),
                "model_backend",
                _BACKEND_ID,
                _TEAM_B,
                _ORG_ID,
            )
        update_backend.assert_not_awaited()

    async def test_pipeline_helper_new_owner_boundary_raises_the_typed_arm(self) -> None:
        locked = _pipeline_row(owner_team_id=_TEAM_A, visibility="org")
        update_pipeline = AsyncMock()
        with (
            patch(
                "farna.api.routes.pipelines._reapply_team_gate_inside_mutation_txn",
                new=AsyncMock(return_value=locked),
            ),
            patch("farna.api.routes.pipelines._enforce_stored_bindings_on_team_change", new=AsyncMock()),
            patch("farna.db.crud.pipeline.update_pipeline", new=update_pipeline),
            pytest.raises(mcp_pipelines._OwnerTeamScopeDeniedError),
        ):
            await mcp_pipelines._apply_owner_team_pipeline(
                AsyncMock(),
                _mcp_principal(_TEAM_A),
                _PIPELINE_ID,
                _TEAM_B,
                _ORG_ID,
            )
        update_pipeline.assert_not_awaited()

    async def test_pipeline_helper_current_owner_boundary_raises_the_typed_arm(self) -> None:
        typed = _boundary_exception(_TEAM_A, _TEAM_B)
        with (
            patch(
                "farna.api.routes.pipelines._reapply_team_gate_inside_mutation_txn",
                new=AsyncMock(side_effect=typed),
            ),
            pytest.raises(mcp_pipelines._OwnerTeamScopeDeniedError),
        ):
            await mcp_pipelines._apply_owner_team_pipeline(
                AsyncMock(),
                _mcp_principal(_TEAM_A),
                _PIPELINE_ID,
                None,
                _ORG_ID,
            )


class TestMcpToolEnvelope(_AuthContext):
    """The public tool returns the SAME typed envelope for either direction."""

    async def test_helper_boundary_refusal_is_the_typed_envelope(self) -> None:
        """A helper's typed refusal must not collapse into ``validation_failed``.

        The credential context var is left unbound so the tool's own NEW-owner
        pre-check cannot short-circuit: the refusal here comes from the shared
        validators inside the helper, exactly the path FAR-2781 left untyped.
        """
        typed = _boundary_exception(_TEAM_A, _TEAM_B)
        with (
            patch.object(ms, "validate_current_auth", new=AsyncMock(return_value=True)),
            patch.object(ms, "_pipeline_owner_team_id", new=AsyncMock(return_value=None)),
            patch.object(ms, "_apply_owner_team_pipeline", new=AsyncMock(side_effect=typed)),
        ):
            result = await ms.set_resource_owner_team("pipeline", str(_PIPELINE_ID), str(_TEAM_B))
        assert result["error"] == TEAM_BOUNDARY_VIOLATION_CODE

    async def test_current_owner_refusal_is_the_typed_envelope(self) -> None:
        ms._ctx_team_id.set(_TEAM_A)
        with (
            patch.object(ms, "validate_current_auth", new=AsyncMock(return_value=True)),
            patch.object(ms, "_pipeline_owner_team_id", new=AsyncMock(return_value=_TEAM_B)),
        ):
            result = await ms.set_resource_owner_team("pipeline", str(_PIPELINE_ID), None)
        assert result["error"] == TEAM_BOUNDARY_VIOLATION_CODE
