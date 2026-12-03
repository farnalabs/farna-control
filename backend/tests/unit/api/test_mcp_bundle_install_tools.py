"""FAR-2841: MCP parity for library-bundle onboarding.

Drives the four tools the ticket adds — ``install_bundle``, ``preflight_bundle``,
``get_bundle_install`` and ``grant_bundle_agents`` — over the SAME server-side
primitives the UI uses (patched at the tool-module boundary here). Covers the
ticket's acceptance:

* idempotency: a fresh install returns ``installed`` and a repeat returns
  ``already_installed``, each emitting its own audit event;
* a preflight failure returns ``installable=False`` and emits
  ``bundle_install_preflight_failed``;
* a no-connector, model-free bundle reports no model requirement at all;
* a model backend is reported ONLY when the bundle's graph uses a model;
* readiness reads emit ``bundle_readiness_checked``;
* the grant wrapper flips ``agents_granted`` and mirrors the REST audit event;
* the four tools are registered and carry the approved permission keys.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.api.mcp_server import mcp
from farna.api.mcp_tools import library as library_mod
from farna.core.library_service.grant import NotRegistrySourcedError
from farna.core.library_service.install import (
    CollectionInstallError,
    CollectionNotPublishedError,
    ConnectorBindingUnresolvedError,
    LibraryItemInstallResult,
    PinResolutionError,
)
from farna.core.library_service.preflight import (
    BundlePreflightReport,
    ModelBackendRequirement,
    PreflightIssue,
)
from farna.core.library_service.runnability import Readiness, ReadinessRequirement
from farna.core.mcp.scope_validator import READ_ONLY_TOOLS, TOOL_SCOPE_REQUIREMENTS
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _primitive(*, status: str = "published") -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        source="local",
        primitive_type="library_collection",
        name="My Bundle",
        slug="my-bundle",
        author="a",
        version="1.0",
        content_json={},
        manifest_pins=[{"slug": "my-schema", "version": "1.0"}],
        owner_team_id=None,
        status=status,
    )


def _install_row(
    *,
    agents_granted: bool = False,
    checklist: list[dict[str, Any]] | None = None,
) -> CollectionInstall:
    install = CollectionInstall(
        install_id=uuid.uuid4(),
        collection_id=uuid.uuid4(),
        collection_version="1.0",
        organisation_id=_ORG_ID,
        status="installed",
        created_at=datetime.now(UTC),
    )
    install.owner_team_id = None
    install.connector_checklist = checklist
    install.registry_sourced = True
    install.agents_granted = agents_granted
    install.resolved_manifest = {"pipeline_id": str(uuid.uuid4()), "trigger_ids": [], "warnings": []}
    return install


def _report(
    *,
    installable: bool,
    issues: list[PreflightIssue] | None = None,
    model_backend: ModelBackendRequirement | None = None,
    pending: list[dict[str, Any]] | None = None,
) -> BundlePreflightReport:
    return BundlePreflightReport(
        bundle_id=uuid.uuid4(),
        bundle_slug="my-bundle",
        bundle_name="My Bundle",
        bundle_version="1.0",
        installable=installable,
        published=True,
        flag_state={"library_collection": False},
        team_visible=True,
        permission_shortfall=[],
        slug_collisions=[],
        already_installed=False,
        unresolvable_connector_types=[],
        model_backend=model_backend,
        pending_connector_requirements=list(pending or []),
        issues=list(issues or []),
    )


def _session_context(session: Any) -> Any:
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.fixture(autouse=True)
def mcp_context() -> Any:
    """Set and tear down the request-scoped MCP ContextVars for every test."""
    from farna.api.mcp_server import (
        _ctx_auth_token,
        _ctx_auth_type,
        _ctx_key_grants,
        _ctx_org_id,
        _ctx_role,
        _ctx_team_id,
        _ctx_user_id,
    )

    _ctx_org_id.set(_ORG_ID)
    _ctx_role.set("operator")
    _ctx_user_id.set(_USER_ID)
    _ctx_auth_token.set("mk_test_prefix_secret")
    _ctx_auth_type.set("api_key")
    _ctx_team_id.set(None)
    _ctx_key_grants.set(None)
    try:
        yield
    finally:
        _ctx_org_id.set(None)
        _ctx_role.set(None)
        _ctx_user_id.set(None)
        _ctx_auth_token.set(None)
        _ctx_auth_type.set(None)
        _ctx_team_id.set(None)
        _ctx_key_grants.set(None)


@pytest.fixture
def tool_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Patch the shared tool-scaffolding (auth, scope, session, audit)."""
    session = MagicMock(name="session")
    monkeypatch.setattr(library_mod, "_session", MagicMock(return_value=_session_context(session)))
    monkeypatch.setattr("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.api.mcp_server._check_agent_tool_scope", MagicMock())
    audit = AsyncMock()
    monkeypatch.setattr(library_mod, "_append_bundle_audit", audit)
    return SimpleNamespace(session=session, audit=audit)


def _patch_install(monkeypatch: pytest.MonkeyPatch, install: CollectionInstall, *, already_installed: bool) -> None:
    monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
    monkeypatch.setattr(
        library_mod,
        "install_library_item",
        AsyncMock(return_value=LibraryItemInstallResult(install=install, already_installed=already_installed, primitive_type="library_collection")),
    )
    monkeypatch.setattr(
        library_mod,
        "load_install_entities",
        AsyncMock(return_value=[{"entity_type": "pipeline", "entity_id": str(uuid.uuid4())}]),
    )
    monkeypatch.setattr(library_mod, "compute_readiness", AsyncMock(return_value=Readiness(runnable=True, unmet=[])))


class TestInstallBundle:
    async def test_fresh_install_returns_installed_and_audits_bundle_installed(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        install = _install_row(checklist=[{"connector_type_id": "github", "status": "pending"}])
        _patch_install(monkeypatch, install, already_installed=False)

        result = await library_mod.install_bundle(bundle=str(install.collection_id))

        assert result["status"] == "installed"
        assert result["install_id"] == str(install.install_id)
        assert result["readiness"]["runnable"] is True
        assert result["pending_prerequisites"] == [{"connector_type_id": "github", "status": "pending"}]
        assert tool_env.audit.await_count == 1
        assert tool_env.audit.await_args.args[0] == "bundle_installed"

    async def test_repeat_install_returns_already_installed_and_audits_it(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        install = _install_row()
        _patch_install(monkeypatch, install, already_installed=True)

        result = await library_mod.install_bundle(bundle="my-bundle", version="1.0")

        assert result["status"] == "already_installed"
        assert result["install_id"] == str(install.install_id)
        assert tool_env.audit.await_count == 1
        assert tool_env.audit.await_args.args[0] == "bundle_already_installed"

    async def test_missing_bundle_returns_bundle_not_found(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=None))

        result = await library_mod.install_bundle(bundle="does-not-exist")

        assert result["error"] == "bundle_not_found"
        assert not tool_env.audit.await_count

    async def test_unpublished_bundle_returns_bundle_not_published(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive(status="draft")))
        monkeypatch.setattr(
            library_mod,
            "install_library_item",
            AsyncMock(side_effect=CollectionNotPublishedError("not published")),
        )

        result = await library_mod.install_bundle(bundle="my-bundle")

        assert result["error"] == "bundle_not_published"

    async def test_version_mismatch_returns_version_mismatch(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))

        result = await library_mod.install_bundle(bundle="my-bundle", version="2.0")

        assert result["error"] == "version_mismatch"
        assert not tool_env.audit.await_count

    async def test_bundle_not_visible_returns_bundle_not_found(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
        monkeypatch.setattr(library_mod, "install_visible_to_viewer", MagicMock(return_value=False))

        result = await library_mod.install_bundle(bundle="my-bundle")

        assert result["error"] == "bundle_not_found"

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (CollectionInstallError("failed"), "install_failed"),
            (PinResolutionError("pin"), "pin_resolution_failed"),
            (ConnectorBindingUnresolvedError("connector"), "connector_unresolved"),
        ],
    )
    async def test_install_domain_errors_map_to_error_envelopes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tool_env: SimpleNamespace,
        error: CollectionInstallError,
        expected: str,
    ) -> None:
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
        monkeypatch.setattr(library_mod, "install_library_item", AsyncMock(side_effect=error))

        result = await library_mod.install_bundle(bundle="my-bundle")

        assert result["error"] == expected


class TestPreflightBundle:
    async def test_preflight_failure_returns_issues_and_audits_failure(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        report = _report(installable=False, issues=[PreflightIssue(code="bundle_not_published", detail="draft")])
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
        monkeypatch.setattr(library_mod, "_preflight_bundle_primitive", AsyncMock(return_value=report))

        result = await library_mod.preflight_bundle(bundle="my-bundle")

        assert result["installable"] is False
        assert result["issues"][0]["code"] == "bundle_not_published"
        assert tool_env.audit.await_count == 1
        assert tool_env.audit.await_args.args[0] == "bundle_install_preflight_failed"

    async def test_no_connector_model_free_bundle_reports_no_model_backend(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        report = _report(installable=True, model_backend=None, pending=[])
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
        monkeypatch.setattr(library_mod, "_preflight_bundle_primitive", AsyncMock(return_value=report))

        result = await library_mod.preflight_bundle(bundle="my-bundle")

        assert result["installable"] is True
        assert "model_backend" not in result
        assert not result["pending_connector_requirements"]
        assert not tool_env.audit.await_count

    async def test_missing_model_backend_is_reported_only_when_needed(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        report = _report(
            installable=True,
            model_backend=ModelBackendRequirement(needs_model_backend=True, present=False),
        )
        monkeypatch.setattr(library_mod, "resolve_bundle_primitive", AsyncMock(return_value=_primitive()))
        monkeypatch.setattr(library_mod, "_preflight_bundle_primitive", AsyncMock(return_value=report))

        result = await library_mod.preflight_bundle(bundle="my-bundle")

        assert result["model_backend"]["needs_model_backend"] is True
        assert result["model_backend"]["missing"] is True


class TestGetBundleInstall:
    async def test_readiness_read_returns_verdict_and_audits_it(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        install = _install_row()
        readiness = Readiness(runnable=False, unmet=[ReadinessRequirement(code="connector.unbound", detail="github")])
        monkeypatch.setattr(library_mod, "load_install", AsyncMock(return_value=install))
        monkeypatch.setattr(library_mod, "load_install_entities", AsyncMock(return_value=[]))
        monkeypatch.setattr(library_mod, "compute_readiness", AsyncMock(return_value=readiness))

        result = await library_mod.get_bundle_install(install_id=str(install.install_id))

        assert result["install_id"] == str(install.install_id)
        assert result["readiness"]["runnable"] is False
        assert result["readiness"]["unmet"][0]["code"] == "connector.unbound"
        assert tool_env.audit.await_count == 1
        assert tool_env.audit.await_args.args[0] == "bundle_readiness_checked"

    async def test_missing_install_returns_install_not_found(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        monkeypatch.setattr(library_mod, "load_install", AsyncMock(return_value=None))

        result = await library_mod.get_bundle_install(install_id=str(uuid.uuid4()))

        assert result["error"] == "install_not_found"


class TestGrantBundleAgents:
    async def test_grant_flips_agents_granted_and_audits_collection_grant(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        install = _install_row(agents_granted=False)
        granted = _install_row(agents_granted=True)
        granted.install_id = install.install_id
        monkeypatch.setattr(library_mod, "load_install", AsyncMock(return_value=install))
        monkeypatch.setattr(library_mod, "grant_collection_agents", AsyncMock(return_value=granted))
        monkeypatch.setattr(library_mod, "load_install_entities", AsyncMock(return_value=[]))
        monkeypatch.setattr(library_mod, "compute_readiness", AsyncMock(return_value=Readiness(runnable=False, unmet=[])))

        result = await library_mod.grant_bundle_agents(install_id=str(install.install_id))

        assert result["agents_granted"] is True
        assert tool_env.audit.await_count == 1
        assert tool_env.audit.await_args.args[0] == "collection_agents_granted"

    async def test_non_registry_install_returns_not_registry_sourced(self, monkeypatch: pytest.MonkeyPatch, tool_env: SimpleNamespace) -> None:
        install = _install_row()
        monkeypatch.setattr(library_mod, "load_install", AsyncMock(return_value=install))
        monkeypatch.setattr(
            library_mod,
            "grant_collection_agents",
            AsyncMock(side_effect=NotRegistrySourcedError("local")),
        )

        result = await library_mod.grant_bundle_agents(install_id=str(install.install_id))

        assert result["error"] == "not_registry_sourced"


class TestToolRegistrationAndScope:
    def test_the_four_tools_are_registered(self) -> None:
        registered = set(mcp._tool_manager._tools)
        assert {"install_bundle", "preflight_bundle", "get_bundle_install", "grant_bundle_agents"} <= registered

    def test_approved_permission_keys_are_registered(self) -> None:
        assert TOOL_SCOPE_REQUIREMENTS["install_bundle"] == "pipeline.create"
        assert TOOL_SCOPE_REQUIREMENTS["preflight_bundle"] == "library.search"
        assert TOOL_SCOPE_REQUIREMENTS["get_bundle_install"] == "library.search"
        assert TOOL_SCOPE_REQUIREMENTS["grant_bundle_agents"] == "library.manage"

    def test_none_of_the_four_sits_on_the_read_only_allowlist(self) -> None:
        assert "install_bundle" not in READ_ONLY_TOOLS
        assert "preflight_bundle" not in READ_ONLY_TOOLS
        assert "get_bundle_install" not in READ_ONLY_TOOLS
        assert "grant_bundle_agents" not in READ_ONLY_TOOLS
