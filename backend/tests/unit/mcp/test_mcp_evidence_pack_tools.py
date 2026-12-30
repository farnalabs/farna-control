"""Unit tests for the FAR-3213 evidence-pack MCP tools.

Covers ``export_evidence_pack`` and ``get_verification_key``. Both mirror the
REST audit routes (``GET /api/v1/admin/audit/evidence-pack`` and
``GET /api/v1/admin/audit/verification-key``) and keep the SAME ``audit.manage``
gate through ``_check_agent_tool_scope``. The single-run pack is Community tier,
so neither tool applies the ``audit_evidence`` entitlement.

Every test stubs the underlying route handler, so no database or signing key is
needed; the route handlers themselves are covered by
``tests/unit/api/test_audit_evidence_pack_route.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.exc import InvalidRequestError, ProgrammingError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from farna.api.mcp_tools.admin import export_evidence_pack, get_verification_key
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import verify_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.mcp.scope_validator import TOOL_SCOPE_REQUIREMENTS
from farna.db.crud.observation_capture import CaptureDegradedSummary
from tests.unit.mcp.helpers import ORG_ID, USER_ID, AuthContext

_RUN_ID = "00000000-0000-0000-0000-0000000000c1"

#: The signed run/delivery record the route stubs in, so the pack carries a real
#: extra file that the offline verifier checks.
_RUN_RECORD_BYTES = b'{"record_version":"1","run_id":"00000000-0000-0000-0000-0000000000c1","status":"complete"}\n'

_PACK: dict[str, Any] = {
    "pack_version": "1",
    "manifest": {"run_ids": [_RUN_ID]},
    "signature": {"algorithm": "ed25519", "value": "sig"},
    "verification_key": {"public_key_pem": "-----BEGIN PUBLIC KEY-----"},
    "files": {"audit-events.ndjson": {"size": 1}},
}

_KEY: dict[str, Any] = {
    "algorithm": "ed25519",
    "public_key_pem": "-----BEGIN PUBLIC KEY-----\nKEY\n-----END PUBLIC KEY-----\n",
    "key_id": "abcdef0123456789",
}


class _AdminContext(AuthContext):
    """An org admin: ``audit.manage`` resolves to the admin role."""

    def setup_method(self) -> None:
        super().setup_method()
        from farna.api.mcp_server import _ctx_role

        _ctx_role.set("admin")


class _OperatorContext(AuthContext):
    """An operator: below the admin floor ``audit.manage`` requires."""

    def setup_method(self) -> None:
        super().setup_method()
        from farna.api.mcp_server import _ctx_role

        _ctx_role.set("operator")


def _route_patch(target: str, **kwargs: Any):
    return patch(target, new=AsyncMock(**kwargs))


class TestEvidencePackToolRegistration:
    def test_both_tools_are_scoped_to_audit_manage(self) -> None:
        assert TOOL_SCOPE_REQUIREMENTS["export_evidence_pack"] == "audit.manage"
        assert TOOL_SCOPE_REQUIREMENTS["get_verification_key"] == "audit.manage"

    def test_both_tools_are_registered(self) -> None:
        from farna.api.mcp_server import mcp

        names = set(mcp._tool_manager._tools.keys())
        assert "export_evidence_pack" in names
        assert "get_verification_key" in names


class TestExportEvidencePack(_AdminContext):
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=False))
    async def test_revoked_token_returns_auth_expired(self) -> None:
        result = await export_evidence_pack(run_id=_RUN_ID)
        assert result["error"] == "auth_expired"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_success_returns_the_pack(self) -> None:
        with (
            patch("farna.api.mcp_server.get_settings", return_value=MagicMock()),
            _route_patch("farna.api.routes.audit.evidence_pack_endpoint", return_value=_PACK) as route,
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["pack_version"] == "1"
        assert result["manifest"]["run_ids"] == [_RUN_ID]
        kwargs = route.await_args.kwargs
        assert kwargs["run_id"] == _RUN_ID
        assert kwargs["principal"].organisation_id == ORG_ID
        assert kwargs["principal"].org_role == "admin"
        assert kwargs["principal"].account_id == USER_ID

    @patch("farna.api.mcp_server._require_plan_entitlement", new_callable=AsyncMock)
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_community_tier_never_applies_the_estate_entitlement(self, entitlement: AsyncMock) -> None:
        """FAR-3213: the single-run pack must not gate on ``audit_evidence``."""
        with (
            patch("farna.api.mcp_server.get_settings", return_value=MagicMock()),
            _route_patch("farna.api.routes.audit.evidence_pack_endpoint", return_value=_PACK),
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert "error" not in result
        entitlement.assert_not_awaited()

    @patch("farna.api.mcp_server._require_plan_entitlement", new_callable=AsyncMock)
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_run_not_found_maps_to_not_found(self, entitlement: AsyncMock) -> None:
        exc = StarletteHTTPException(status_code=404, detail=f"Run {_RUN_ID} was not found in this organisation.")
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "not_found"
        assert result["status"] == 404
        entitlement.assert_not_awaited()

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_no_signing_key_maps_to_the_distinct_code(self) -> None:
        exc = StarletteHTTPException(
            status_code=503,
            detail="No evidence signing key configured — set FARNA_CONTROL_EVIDENCE_SIGNING_KEY.",
        )
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "evidence_signing_not_configured"
        assert result["status"] == 503

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_database_outage_503_is_not_reported_as_signing(self) -> None:
        exc = StarletteHTTPException(status_code=503, detail="Database connection failed. Please try again.")
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "database_unavailable"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_could_not_sign_manifest_503_is_reported_as_signing(self) -> None:
        """A signing FAILURE names the act, not the key, and is still signing.

        ``EvidenceSigningError`` renders ``"could not sign the evidence manifest: ..."``
        when the key exists but signing throws; without this marker that 503 was
        misreported as ``database_unavailable``.
        """
        exc = StarletteHTTPException(status_code=503, detail="could not sign the evidence manifest: bad key material")
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "evidence_signing_not_configured"
        assert result["status"] == 503

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_dict_detail_on_404_maps_to_not_found_without_raising(self) -> None:
        """A non-503 route refusal with a DICT detail still maps cleanly.

        The route answers some refusals with a structured ``detail``; the
        payload builder must not assume a string and must not raise.
        """
        exc = StarletteHTTPException(status_code=404, detail={"error": "some_route_code"})
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "not_found"
        assert result["status"] == 404

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_bad_run_id_maps_to_validation_failed(self) -> None:
        exc = StarletteHTTPException(status_code=422, detail="A run_id is required: the evidence pack is scoped to a single run.")
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id="")

        assert result["error"] == "validation_failed"
        assert result["status"] == 422

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_missing_relation_maps_to_migration_required(self) -> None:
        exc = StarletteHTTPException(status_code=501, detail="This feature is not available on this deployment.")
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "migration_required"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_structured_detail_without_markers_is_a_database_error(self) -> None:
        exc = StarletteHTTPException(status_code=503, detail={"error": "something_else"})
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", side_effect=exc):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "database_unavailable"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_programming_error_maps_to_migration_required(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.evidence_pack_endpoint",
            side_effect=ProgrammingError("SELECT", {}, Exception()),
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "migration_required"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_sqlalchemy_error_maps_to_database_unavailable(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.evidence_pack_endpoint",
            side_effect=SQLAlchemyError("connection refused"),
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "database_unavailable"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_session_contract_error_keeps_its_own_code(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.evidence_pack_endpoint",
            side_effect=InvalidRequestError("bad session state"),
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "session_contract_error"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_unexpected_error_maps_to_server_error(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.evidence_pack_endpoint",
            side_effect=RuntimeError("boom"),
        ):
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "server_error"


class TestExportEvidencePackPermission(_OperatorContext):
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_operator_is_refused_insufficient_scope(self) -> None:
        with _route_patch("farna.api.routes.audit.evidence_pack_endpoint", return_value=_PACK) as route:
            result = await export_evidence_pack(run_id=_RUN_ID)

        assert result["error"] == "insufficient_scope"
        route.assert_not_awaited()


class TestGetVerificationKey(_AdminContext):
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=False))
    async def test_revoked_token_returns_auth_expired(self) -> None:
        result = await get_verification_key()
        assert result["error"] == "auth_expired"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_success_returns_the_key(self) -> None:
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", return_value=_KEY):
            result = await get_verification_key()

        assert result["algorithm"] == "ed25519"
        assert result["key_id"] == "abcdef0123456789"
        assert result["public_key_pem"].startswith("-----BEGIN PUBLIC KEY-----")

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_no_signing_key_404_carries_its_own_code(self) -> None:
        exc = StarletteHTTPException(
            status_code=404,
            detail={
                "error": "evidence_signing_not_configured",
                "detail": "This instance does not publish an evidence verification key.",
            },
        )
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", side_effect=exc):
            result = await get_verification_key()

        assert result["error"] == "evidence_signing_not_configured"
        assert result["status"] == 404

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_bare_404_maps_to_not_found(self) -> None:
        exc = StarletteHTTPException(status_code=404, detail="Not found")
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", side_effect=exc):
            result = await get_verification_key()

        assert result["error"] == "not_found"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_structured_404_without_a_code_maps_to_not_found(self) -> None:
        exc = StarletteHTTPException(status_code=404, detail={"detail": "missing"})
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", side_effect=exc):
            result = await get_verification_key()

        assert result["error"] == "not_found"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_server_error_maps_to_server_error(self) -> None:
        exc = StarletteHTTPException(status_code=500, detail="Internal error")
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", side_effect=exc):
            result = await get_verification_key()

        assert result["error"] == "server_error"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_programming_error_maps_to_migration_required(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.verification_key_endpoint",
            side_effect=ProgrammingError("SELECT", {}, Exception()),
        ):
            result = await get_verification_key()

        assert result["error"] == "migration_required"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_sqlalchemy_error_maps_to_database_unavailable(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.verification_key_endpoint",
            side_effect=SQLAlchemyError("connection refused"),
        ):
            result = await get_verification_key()

        assert result["error"] == "database_unavailable"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_session_contract_error_keeps_its_own_code(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.verification_key_endpoint",
            side_effect=InvalidRequestError("bad session state"),
        ):
            result = await get_verification_key()

        assert result["error"] == "session_contract_error"

    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_unexpected_error_maps_to_server_error(self) -> None:
        with _route_patch(
            "farna.api.routes.audit.verification_key_endpoint",
            side_effect=RuntimeError("boom"),
        ):
            result = await get_verification_key()

        assert result["error"] == "server_error"


class TestGetVerificationKeyPermission(_OperatorContext):
    @patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True))
    async def test_operator_is_refused_insufficient_scope(self) -> None:
        with _route_patch("farna.api.routes.audit.verification_key_endpoint", return_value=_KEY) as route:
            result = await get_verification_key()

        assert result["error"] == "insufficient_scope"
        route.assert_not_awaited()


def _linked_run_events(event_types: list[str]) -> list[dict[str, Any]]:
    """A correctly hash-linked run-scoped event stream for real verification."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, event_type in enumerate(event_types, start=1):
        event_id = f"evt-{index:03d}"
        created_at = f"2026-01-01T00:00:{index:02d}+00:00"
        payload: dict[str, Any] = {"seq": index}
        previous_hash = previous
        previous = compute_event_hash(
            event_type,
            None,
            "run",
            _RUN_ID,
            payload,
            None,
            previous_hash,
            event_id,
            str(ORG_ID),
            created_at,
        )
        events.append(
            {
                "id": event_id,
                "event_type": event_type,
                "actor_user_id": None,
                "resource_type": "run",
                "resource_id": _RUN_ID,
                "payload_json": payload,
                "request_id": None,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    return events


async def _stream(events: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    for event in events:
        yield event


def _settings_namespace(key_pem: str) -> SimpleNamespace:
    return SimpleNamespace(evidence_signing_key=key_pem, evidence_exporter_identity="mcp-test")


class TestExportEvidencePackEndToEnd(_AdminContext):
    """The ticket's VALID acceptance: export via MCP, then verify offline.

    Nothing here is mocked at the pack level: the MCP tool drives the REAL route
    handler, which streams a hash-linked run-scoped chain, builds and SIGNS the
    pack. The pack is then verified with :func:`verify_evidence_pack` — the same
    verifier the ``farna-control evidence verify`` CLI uses — so this is the
    artefact-level proof that an MCP-exported pack verifies VALID offline.
    """

    async def test_pack_exported_through_mcp_verifies_offline(self) -> None:
        private_pem, public_pem = generate_keypair()
        namespace = _settings_namespace(private_pem)
        events = _linked_run_events(["event.a", "run.completed"])

        with (
            patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
            patch("farna.api.mcp_server.get_settings", return_value=namespace),
            patch("farna.api.routes.audit._audit_session_factory", return_value=MagicMock()),
            patch(
                "farna.api.routes.audit._build_run_record_extra_files",
                new=AsyncMock(return_value=({RUN_RECORD_FILE: _RUN_RECORD_BYTES}, CaptureDegradedSummary())),
            ),
            patch("farna.api.routes.audit.stream_export_chain", side_effect=lambda **_: _stream(events)),
            patch("farna.core.evidence_pack.signing.get_settings", lambda: namespace),
            patch("farna.core.evidence_pack.build.get_settings", lambda: namespace),
        ):
            pack = await export_evidence_pack(run_id=_RUN_ID)

            assert "error" not in pack
            assert pack["manifest"]["run_ids"] == [_RUN_ID]
            assert pack["manifest"]["organisation_id"] == str(ORG_ID)

            # Publish the key through the SAME MCP surface, exactly as an
            # auditor would fetch it before verifying offline.
            with patch("farna.api.routes.audit.configured_public_key_pem", return_value=public_pem):
                key = await get_verification_key()

        assert key["public_key_pem"] == public_pem
        result = verify_evidence_pack(pack, public_key_pem=key["public_key_pem"])
        assert result.valid is True
        assert not result.errors
