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
    untyped: list[str] | None = None,
    checklist: list[dict[str, Any]] | None = None,
    uses_model: bool = False,
    backend_present: bool = True,
    flag_on: bool = True,
    existing_install: object | None = None,
) -> None:
    monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=flag_on)))
    monkeypatch.setattr(preflight_mod, "_build_preflight_bundle", AsyncMock(return_value=(bundle, [])))
    monkeypatch.setattr(
        preflight_mod,
        "_connector_binding_gaps",
        AsyncMock(
            return_value=preflight_mod._ConnectorBindingGaps(
                unresolvable_connector_types=list(unresolvable or []),
                untyped_node_names=list(untyped or []),
            )
        ),
    )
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

    async def test_untyped_connector_binding_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The installer raises ConnectorBindingUnresolvedError for a binding
        # dict naming no type; preflight must not report that bundle installable.
        _patch_preflight(monkeypatch, bundle=_bundle(uses_model=False), untyped=["n1"])
        report = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            _primitive(),
            viewer_team_id=None,
            role="operator",
            grants=None,
        )

        assert not report.installable
        assert "connector_binding_untyped" in {issue.code for issue in report.issues}
        assert any("n1" in issue.detail for issue in report.issues)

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

    async def test_onboarding_job_manual_placeholder_reports_model_requirement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bundle = {
            "pipeline": {
                "graph_nodes_json": [{"id": "deliver-ticket", "node_type": "manual"}],
                "config_json": {"onboarding_job": {"job": "deliver-a-ticket"}},
            },
            "agents": [],
            "triggers": [],
        }
        _patch_preflight(
            monkeypatch,
            bundle=bundle,
            checklist=[],
            uses_model=False,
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

    async def test_grouped_connector_requirements_are_collapsed_in_preflight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            checklist=[
                {"connector_type_id": "github", "status": "pending", "requirement_group": "code_source"},
                {"connector_type_id": "gitlab", "status": "pending", "requirement_group": "code_source"},
            ],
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
        assert report.pending_connector_requirements == [{"connector_type_id": "github | gitlab", "status": "pending", "requirement_group": "code_source"}]

    async def test_alternative_group_connector_requirements_are_collapsed_in_preflight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_preflight(
            monkeypatch,
            bundle=_bundle(uses_model=False),
            checklist=[
                {"connector_type_id": "github", "status": "pending", "alternative_group": "code_source"},
                {"connector_type_id": "gitlab", "status": "pending", "alternative_group": "code_source"},
            ],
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
        assert report.pending_connector_requirements == [{"connector_type_id": "github | gitlab", "status": "pending", "alternative_group": "code_source"}]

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


# ---------------------------------------------------------------------------
# Direct coverage of the module's helpers (the decision-logic tests above
# monkeypatch these at the boundary, so their own branches need their own
# tests to satisfy the changed-lines coverage gate).
# ---------------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402

from farna.core.library_service.install import CollectionInstallError  # noqa: E402
from farna.core.library_service.preflight import (  # noqa: E402
    SlugCollision,
    _build_preflight_bundle,
    _connector_binding_gaps,
    _graph_nodes,
    _slug_collisions,
    load_install,
    resolve_bundle_primitive,
)


class TestResolveBundlePrimitive:
    async def test_uuid_reference_resolves_a_visible_primitive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        monkeypatch.setattr(preflight_mod, "_resolve_visible_primitive", AsyncMock(return_value=primitive))

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, str(primitive.id))

        assert result is primitive

    async def test_uuid_reference_that_is_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "_resolve_visible_primitive", AsyncMock(return_value=None))

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, str(uuid.uuid4()))

        assert result is None

    async def test_soft_deleted_uuid_reference_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        primitive.deleted_at = datetime.now(UTC)
        monkeypatch.setattr(preflight_mod, "_resolve_visible_primitive", AsyncMock(return_value=primitive))

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, str(primitive.id))

        assert result is None

    async def test_slug_reference_resolves_through_the_type_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        by_slug = AsyncMock(return_value=primitive)
        monkeypatch.setattr(preflight_mod, "get_primitive_by_slug", by_slug)

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, "my-bundle", "1.0")

        assert result is primitive
        assert by_slug.await_args.kwargs["version"] == "1.0"

    async def test_unknown_slug_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "get_primitive_by_slug", AsyncMock(return_value=None))

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, "missing")

        assert result is None

    async def test_soft_deleted_slug_falls_through_and_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        primitive.deleted_at = datetime.now(UTC)
        monkeypatch.setattr(preflight_mod, "get_primitive_by_slug", AsyncMock(return_value=primitive))

        result = await resolve_bundle_primitive(MagicMock(), _ORG_ID, "my-bundle")

        assert result is None


class TestGraphNodes:
    def test_non_dict_pipeline_yields_no_nodes(self) -> None:
        assert not _graph_nodes({"pipeline": []})

    def test_non_list_graph_nodes_yields_no_nodes(self) -> None:
        assert not _graph_nodes({"pipeline": {"graph_nodes_json": "not-a-list"}})

    def test_non_dict_node_entries_are_filtered_out(self) -> None:
        nodes = _graph_nodes({"pipeline": {"graph_nodes_json": [{"node_type": "manual"}, "bad"]}})

        assert nodes == [{"node_type": "manual"}]


class TestConnectorBindingGaps:
    async def test_missing_and_duplicate_typed_bindings_are_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resolve = AsyncMock(side_effect=lambda _s, _o, ctid, prefer_org_visibility: {"instance_id": f"id-{ctid}"})
        monkeypatch.setattr(preflight_mod, "resolve_connector_type", resolve)
        nodes = [
            {"label": "no-binding"},
            {"connector_binding": {"connector_type_id": "github"}},
            {"connector_binding": {"connector_type_id": "github"}},
        ]

        gaps = await _connector_binding_gaps(MagicMock(), _ORG_ID, nodes)

        assert not gaps.unresolvable_connector_types
        assert not gaps.untyped_node_names
        assert resolve.await_count == 1

    async def test_untyped_binding_is_reported_by_label_id_and_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A binding dict that names no type is a refusal in the installer
        # (ConnectorBindingUnresolvedError), so preflight must report the node
        # rather than silently skip it. The label/id/"?" fallback names it.
        monkeypatch.setattr(preflight_mod, "resolve_connector_type", AsyncMock(return_value={"instance_id": "id"}))
        nodes = [
            {"label": "labelled", "connector_binding": {}},
            {"id": "node-id", "connector_binding": {"operation": "x"}},
            {"connector_binding": {}},
        ]

        gaps = await _connector_binding_gaps(MagicMock(), _ORG_ID, nodes)

        assert not gaps.unresolvable_connector_types
        assert gaps.untyped_node_names == ["labelled", "node-id", "?"]

    async def test_unresolved_type_is_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "resolve_connector_type", AsyncMock(return_value={"instance_id": None}))

        gaps = await _connector_binding_gaps(MagicMock(), _ORG_ID, [{"connector_binding": {"connector_type_id": "jira"}}])

        assert gaps.unresolvable_connector_types == ["jira"]
        assert not gaps.untyped_node_names


class TestSlugCollisions:
    async def test_agent_and_pipeline_collisions_are_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        monkeypatch.setattr(preflight_mod, "get_existing_agent_names", AsyncMock(return_value={"Existing Agent"}))
        monkeypatch.setattr(preflight_mod, "get_existing_pipeline_names", AsyncMock(return_value={primitive.name}))
        bundle = {"agents": [{"name": "Existing Agent"}, "not-a-dict", {"name": 123}]}

        collisions = await _slug_collisions(MagicMock(), _ORG_ID, primitive, bundle)

        assert SlugCollision(entity_type="agent", slug="Existing Agent") in collisions
        assert SlugCollision(entity_type="pipeline", slug=primitive.name) in collisions

    async def test_no_collisions_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "get_existing_agent_names", AsyncMock(return_value=set()))
        monkeypatch.setattr(preflight_mod, "get_existing_pipeline_names", AsyncMock(return_value=set()))

        collisions = await _slug_collisions(MagicMock(), _ORG_ID, _primitive(), {"agents": [{"name": "New Agent"}]})

        assert not collisions


class TestBuildPreflightBundle:
    async def test_unsupported_primitive_type_is_an_issue(self) -> None:
        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, _primitive(primitive_type="schema"))

        assert bundle is None
        assert issues[0].code == "bundle_not_installable"

    async def test_collection_bundle_resolves_its_pins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pins = [_primitive()]
        monkeypatch.setattr(preflight_mod, "_resolve_manifest_pins", AsyncMock(return_value=pins))
        built = {"pipeline": {"graph_nodes_json": [{"node_type": "manual"}]}}
        build = AsyncMock(return_value=built)
        monkeypatch.setattr(preflight_mod, "_build_install_bundle", build)

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, _primitive())

        assert bundle is built
        assert not issues
        assert build.await_args.args[3] == pins

    async def test_template_bundle_uses_the_primitive_as_its_own_pin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built = {"pipeline": {"graph_nodes_json": [{"node_type": "manual"}]}}
        build = AsyncMock(return_value=built)
        monkeypatch.setattr(preflight_mod, "_build_install_bundle", build)
        primitive = _primitive(primitive_type="pipeline_template")

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, primitive)

        assert bundle is built
        assert not issues
        assert build.await_args.args[3] == [primitive]

    async def test_schema_only_empty_graph_is_an_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Mirrors install_library_item's _reject_empty_pipeline_graph: a
        # schema-only collection assembles zero nodes and the installer refuses
        # it, so preflight must report the same refusal, not installable=true.
        monkeypatch.setattr(preflight_mod, "_resolve_manifest_pins", AsyncMock(return_value=[_primitive()]))
        monkeypatch.setattr(preflight_mod, "_build_install_bundle", AsyncMock(return_value={"pipeline": {"graph_nodes_json": []}}))

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, _primitive())

        assert bundle is None
        assert issues[0].code == "bundle_empty_pipeline"
        assert "empty pipeline" in issues[0].detail

    async def test_empty_pipeline_template_is_an_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "_build_install_bundle", AsyncMock(return_value={"pipeline": {}}))
        primitive = _primitive(primitive_type="pipeline_template")

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, primitive)

        assert bundle is None
        assert issues[0].code == "bundle_empty_pipeline"

    async def test_schema_only_collection_is_rejected_by_real_bundle_assembly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Mirrors TestEmptyPipelineGraphGuard.test_schema_only_collection_is_rejected:
        # the REAL pin walker assembles a schema-only collection into a bundle
        # with zero graph nodes, and the shared installer guard must make
        # preflight report the same refusal (no mocked empty bundle here).
        schema_pin = _primitive(primitive_type="schema")
        monkeypatch.setattr(preflight_mod, "_resolve_manifest_pins", AsyncMock(return_value=[schema_pin]))

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, _primitive())

        assert bundle is None
        assert issues[0].code == "bundle_empty_pipeline"
        assert "would install an empty pipeline" in issues[0].detail

    async def test_empty_pipeline_template_is_rejected_by_real_bundle_assembly(self) -> None:
        # Mirrors TestEmptyPipelineGraphGuard.test_pipeline_template_with_no_graph_is_rejected:
        # an empty content_json assembles zero nodes through the real pin walker.
        primitive = _primitive(primitive_type="pipeline_template")

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, primitive)

        assert bundle is None
        assert issues[0].code == "bundle_empty_pipeline"

    async def test_unbuildable_bundle_is_an_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight_mod, "_resolve_manifest_pins", AsyncMock(return_value=[_primitive()]))
        monkeypatch.setattr(preflight_mod, "_build_install_bundle", AsyncMock(side_effect=CollectionInstallError("bad pins")))

        bundle, issues = await _build_preflight_bundle(MagicMock(), _ORG_ID, _primitive())

        assert bundle is None
        assert issues[0].code == "bundle_unbuildable"


class TestLoadInstall:
    async def test_live_install_in_org_is_returned(self) -> None:
        session = MagicMock()
        install = SimpleNamespace(deleted_at=None, organisation_id=_ORG_ID)
        session.get = AsyncMock(return_value=install)

        assert await load_install(session, _ORG_ID, uuid.uuid4()) is install

    async def test_missing_install_returns_none(self) -> None:
        session = MagicMock()
        session.get = AsyncMock(return_value=None)

        assert await load_install(session, _ORG_ID, uuid.uuid4()) is None

    async def test_soft_deleted_install_returns_none(self) -> None:
        session = MagicMock()
        session.get = AsyncMock(return_value=SimpleNamespace(deleted_at=datetime.now(UTC), organisation_id=_ORG_ID))

        assert await load_install(session, _ORG_ID, uuid.uuid4()) is None

    async def test_foreign_org_install_returns_none(self) -> None:
        session = MagicMock()
        session.get = AsyncMock(return_value=SimpleNamespace(deleted_at=None, organisation_id=uuid.uuid4()))

        assert await load_install(session, _ORG_ID, uuid.uuid4()) is None


class TestPreflightAgentDefinitionAndEnvironmentProfile:
    async def test_versioned_agent_plan_failure_blocks_install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bundle = {
            "pipeline": {"graph_nodes_json": [{"node_type": "agent"}]},
            "agents": [{"name": "Broken", "agent_version": 1}],
            "triggers": [],
        }
        _patch_preflight(monkeypatch, bundle=bundle)
        monkeypatch.setattr(preflight_mod, "plan_agent_version_import", AsyncMock(side_effect=ValueError("bad snippet")))

        report = await preflight_bundle(MagicMock(), _ORG_ID, _primitive(), viewer_team_id=None, role="operator", grants=None)

        assert not report.installable
        assert any(issue.code == "agent_definition_invalid" and "bad snippet" in issue.detail for issue in report.issues)

    async def test_versioned_agent_plan_non_dict_entries_are_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bundle = {"pipeline": {"graph_nodes_json": [{"node_type": "manual"}]}, "agents": ["not-a-dict"], "triggers": []}
        _patch_preflight(monkeypatch, bundle=bundle)
        plan_mock = AsyncMock()
        monkeypatch.setattr(preflight_mod, "plan_agent_version_import", plan_mock)

        report = await preflight_bundle(MagicMock(), _ORG_ID, _primitive(), viewer_team_id=None, role="operator", grants=None)

        assert report.installable
        plan_mock.assert_not_awaited()

    async def test_agent_definition_issues_non_list_agents_returns_empty(self) -> None:
        issues = await preflight_mod._agent_definition_issues(MagicMock(), _ORG_ID, {"agents": "bad"})
        assert issues == []

    async def test_environment_profile_binding_failure_blocks_install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.environment_profile_pinning import EnvironmentProfileBindingError

        bundle = {
            "pipeline": {"graph_nodes_json": [{"node_type": "agent", "environment_profile_id": str(uuid.uuid4())}]},
            "agents": [],
            "triggers": [],
        }
        _patch_preflight(monkeypatch, bundle=bundle)
        monkeypatch.setattr(
            preflight_mod,
            "validate_node_environment_profile_bindings",
            AsyncMock(side_effect=EnvironmentProfileBindingError("profile not found")),
        )

        report = await preflight_bundle(MagicMock(), _ORG_ID, _primitive(), viewer_team_id=None, role="operator", grants=None)

        assert not report.installable
        assert any(issue.code == "environment_profile_unresolved" for issue in report.issues)

    async def test_environment_profile_binding_valid_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bundle = {
            "pipeline": {"graph_nodes_json": [{"node_type": "composite", "composite_ref": str(uuid.uuid4())}]},
            "agents": [],
            "triggers": [],
        }
        _patch_preflight(monkeypatch, bundle=bundle)
        validate = AsyncMock()
        monkeypatch.setattr(preflight_mod, "validate_node_environment_profile_bindings", validate)

        report = await preflight_bundle(MagicMock(), _ORG_ID, _primitive(), viewer_team_id=None, role="operator", grants=None)

        assert report.installable
        validate.assert_awaited_once()


class TestTemplateAgentInvalidVersionPreflight:
    async def test_invalid_template_agent_version_is_a_preflight_issue(self) -> None:
        primitive = LibraryPrimitive(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            source="local",
            primitive_type="pipeline_template",
            name="Bad Template",
            slug="bad-template",
            author="a",
            version="1.0",
            content_json={
                "agents": [{"name": "Bad Template Agent", "prompt_template": "pt", "agent_version": "one"}],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
                "edges": [],
            },
            manifest_pins=[],
            status="published",
        )
        bundle, issues = await preflight_mod._build_preflight_bundle(MagicMock(), _ORG_ID, primitive)
        assert bundle is None
        assert issues[0].code == "bundle_unbuildable"
        assert "invalid agent_version" in issues[0].detail
        assert "Bad Template Agent" in issues[0].detail


class TestPreflightSecretUsePermission:
    async def test_preflight_resolves_secret_use_when_not_supplied(self, monkeypatch: pytest.MonkeyPatch) -> None:
        primitive = _primitive()
        bundle = {
            "pipeline": {"graph_nodes_json": [{"node_type": "manual"}]},
            "agents": [],
            "triggers": [],
        }
        _patch_preflight(monkeypatch, bundle=bundle)
        monkeypatch.setattr(preflight_mod, "has_effective_permission", MagicMock(return_value=True))
        report = await preflight_bundle(MagicMock(), _ORG_ID, primitive, viewer_team_id=None, role="operator", grants=None)
        assert report.installable
        preflight_mod.has_effective_permission.assert_called_once()
        explicit = await preflight_bundle(
            MagicMock(),
            _ORG_ID,
            primitive,
            viewer_team_id=None,
            role="operator",
            grants=frozenset({"pipeline.create"}),
            secret_use_allowed=False,
        )
        assert explicit.installable
        assert preflight_mod.has_effective_permission.call_count == 1
