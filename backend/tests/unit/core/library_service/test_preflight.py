"""FAR-2841: library-bundle preflight primitive.

Covers the findings the ``preflight_bundle`` MCP tool reports:

* a bundle that is not published is not installable;
* a caller whose role lacks an install permission sees the shortfall;
* a bundle owned by another team is not visible (and therefore not installable);
* a node-level connector type with no active local instance blocks the install;
* a no-connector, model-free bundle is installable and reports NO model
  requirement at all;
* a bundle whose graph uses a model reports the model-backend requirement
  (present or missing) — and only then.

The DB-touching helpers are monkeypatched at the module boundary, so this is a
pure unit test of the decision logic.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.library_service import preflight as preflight_mod
from farna.core.library_service.preflight import (
    ModelBackendRequirement,
    PreflightIssue,
    preflight_bundle,
)
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")


def _primitive(
    *,
    status: str | None = "published",
    owner_team_id: uuid.UUID | None = None,
    primitive_type: str = "library_collection",
) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        source="local",
        primitive_type=primitive_type,
        name="My Bundle",
        slug="my-bundle",
        author="a",
        version="1.0",
        content_json={},
        manifest_pins=[{"slug": "my-schema", "version": "1.0"}],
        owner_team_id=owner_team_id,
        status=status,
    )


def _bundle(*, uses_model: bool) -> dict[str, Any]:
    node = {"node_type": "agent"} if uses_model else {"node_type": "manual"}
    return {"pipeline": {"graph_nodes_json": [node]}, "agents": [], "triggers": []}


def _patch_preflight(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bundle: dict[str, Any] | None,
    unresolvable: list[str] | None = None,
    checklist: list[dict[str, Any]] | None = None,
    uses_model: bool = False,
    backend_present: bool = True,
    flag_on: bool = True,
    existing_install: object | None = None,
) -> None:
    monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=flag_on)))
    monkeypatch.setattr(preflight_mod, "_build_preflight_bundle", AsyncMock(return_value=(bundle, [])))
    monkeypatch.setattr(preflight_mod, "_unresolvable_connector_types", AsyncMock(return_value=list(unresolvable or [])))
    monkeypatch.setattr(preflight_mod, "_build_connector_checklist", MagicMock(return_value=list(checklist or [])))
    monkeypatch.setattr(preflight_mod, "_slug_collisions", AsyncMock(return_value=[]))
    monkeypatch.setattr(preflight_mod, "_graph_uses_model", MagicMock(return_value=uses_model))
    monkeypatch.setattr(preflight_mod, "_org_has_model_backend", AsyncMock(return_value=backend_present))
    monkeypatch.setattr(preflight_mod, "_find_live_install_for_slug", AsyncMock(return_value=existing_install))


class TestPreflightBlockingFindings:
    async def test_unpublished_bundle_is_not_installable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=None)
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(status="draft"),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert not report.installable
        assert not report.published
        assert "bundle_not_published" in {issue.code for issue in report.issues}

    async def test_permission_shortfall_is_reported_and_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False))
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="viewer",
            grants=None,
        )

        assert not report.installable
        assert "pipeline.create" in report.permission_shortfall
        assert "permission_shortfall" in {issue.code for issue in report.issues}

    async def test_operator_has_no_install_permission_shortfall(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False))
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert not report.permission_shortfall
        assert report.installable

    async def test_bundle_hidden_from_viewers_team_is_not_installable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False))
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(owner_team_id=_TEAM_A),
            viewer_team_id=_TEAM_B,
            role="operator",
            grants=None,
        )

        assert not report.team_visible
        assert not report.installable
        assert "bundle_not_visible" in {issue.code for issue in report.issues}

    async def test_unresolvable_connector_type_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False), unresolvable=["github"])
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert not report.installable
        assert report.unresolvable_connector_types == ["github"]
        assert "connector_unresolved" in {issue.code for issue in report.issues}

    async def test_pipeline_template_with_no_status_is_not_publish_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Built-in pipeline_template/workflow rows carry status=None; the
        # installer only requires ``published`` for a library_collection, so
        # preflight must not report them as un-installable.
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False))
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(status=None, primitive_type="pipeline_template"),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.published is False
        assert "bundle_not_published" not in {issue.code for issue in report.issues}
        assert report.installable

    async def test_unenforced_permission_shortfall_does_not_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Only pipeline.create is enforced by the install surfaces; a union key
        # the caller lacks (library.copy) is informational, not blocking.
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False))
        monkeypatch.setattr(preflight_mod, "_permission_shortfall", MagicMock(return_value=["library.copy"]))
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.permission_shortfall == ["library.copy"]
        assert "permission_shortfall" not in {issue.code for issue in report.issues}
        assert report.installable


class TestPreflightInformationalFindings:
    async def test_no_connector_model_free_bundle_is_installable_without_model_requirement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            unresolvable=[],
            checklist=[],
            uses_model=False,
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.installable
        assert report.model_backend is None
        assert not report.pending_connector_requirements
        assert not report.unresolvable_connector_types
        assert "model_backend" not in report.to_dict()

    async def test_model_using_bundle_reports_a_missing_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=True),
            uses_model=True,
            backend_present=False,
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.model_backend is not None
        assert report.model_backend.needs_model_backend
        assert not report.model_backend.present
        # A missing model backend is a readiness gap, not an install blocker.
        assert report.installable
        assert report.to_dict()["model_backend"]["missing"] is True

    async def test_model_using_bundle_reports_a_present_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=True),
            uses_model=True,
            backend_present=True,
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.model_backend is not None
        assert report.model_backend.present
        assert report.to_dict()["model_backend"]["missing"] is False

    async def test_pending_connector_requirements_do_not_block_install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            checklist=[{"connector_type_id": "github", "status": "pending"}],
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.installable
        assert report.pending_connector_requirements == [{"connector_type_id": "github", "status": "pending"}]

    async def test_flag_state_is_reported_but_does_not_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            flag_on=False,
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.flag_state == {"library_collection": False}
        assert report.installable

    async def test_already_installed_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        existing = SimpleNamespace(install_id=uuid.uuid4())
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            existing_install=existing,
        )
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert report.already_installed


class TestPreflightIssueRendering:
    async def test_to_dict_renders_blocking_issues(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(monkeypatch, bundle=None)
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(status="draft"),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )
        rendered = report.to_dict()

        assert rendered["installable"] is False
        codes = {issue["code"] for issue in rendered["issues"]}
        assert "bundle_not_published" in codes
        # PreflightIssue is a value object, not mutated by rendering.
        assert PreflightIssue(code="x", detail="y").code == "x"
        assert ModelBackendRequirement(needs_model_backend=True, present=False).present is False
