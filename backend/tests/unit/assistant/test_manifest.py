import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

SAMPLE_MANIFEST = {
    "schema_version": 1,
    "routes": {
        "/": {
            "name": "dashboard",
            "testid": "page-dashboard",
            "breadcrumb": "Dashboard",
            "parent": None,
            "product_map": None,
            "i18n_key": "nav.dashboard",
            "sidebar_group": "core",
            "sidebar_order": 1,
            "type": "page",
            "required_roles": None,
            "required_permissions": None,
            "deprecated": False,
        }
    },
    "elements": {
        "/": [
            {
                "testid": "dashboard-metrics-overview",
                "type": "section",
                "label": "Metrics Overview",
                "dynamic_testid": False,
            }
        ]
    },
    "sidebar_groups": {"core": {"label": "Core", "order": 1, "default_expanded": True, "simple_mode": False}},
}


def _reset_manifest():
    import farna.core.manifest as m

    m._MANIFEST = None


class TestManifestLoad:
    def test_load_yaml_successfully(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        assert manifest is not None
        assert "schema_version" in manifest
        assert manifest["schema_version"] == 1
        assert "routes" in manifest
        assert "sidebar_groups" in manifest
        assert "elements" in manifest

    def test_load_yaml_contains_expected_routes(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        routes = manifest.get("routes", {})
        assert "/" in routes
        assert "/admin/users" in routes
        assert "/admin/assistant" in routes
        assert "/admin/costs" in routes
        assert "/admin/errors" in routes
        assert "/settings/teams" in routes
        assert "/settings/assistant" in routes
        assert "/feedback/inbox" in routes

    def test_manifest_sidebar_groups(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        groups = manifest.get("sidebar_groups", {})
        # FAR-2605 reshaped the sidebar into these groups; the Dashboard moved
        # out of the groups to a pinned row, so it is not a sidebar_group here.
        expected_groups = {
            "pipelines",
            "controls",
            "runs",
            "configuration",
            "administration",
            "system",
        }
        assert set(groups.keys()) == expected_groups

    def test_returns_empty_dicts_when_file_missing(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_path = Path(tmpdir) / "nonexistent.yaml"
            with patch.dict(os.environ, {"MANIFEST_PATH": str(fake_path)}):
                result = load_manifest()
                assert result == {"routes": {}, "elements": {}, "sidebar_groups": {}}

    def test_get_manifest_returns_cached(self):
        _reset_manifest()
        from farna.core.manifest import get_manifest

        first = get_manifest()
        assert first is not None
        second = get_manifest()
        assert second is first

    def test_dynamic_route_has_pattern_and_params(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        run_detail = manifest["routes"].get("/runs/:id", {})
        assert run_detail.get("pattern") == "/runs/:id"
        assert "id" in run_detail.get("dynamic_params", [])

        error_detail = manifest["routes"].get("/admin/errors/:id", {})
        assert error_detail.get("pattern") == "/admin/errors/:id"
        assert "id" in error_detail.get("dynamic_params", [])

    def test_yaml_anchors_resolve(self):
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        for path, route in manifest["routes"].items():
            # FAR-2665 replaced the commercial `required_tier` with
            # `required_entitlement`; a route now declares ROLES and PERMISSIONS
            # and only names an entitlement when the capability is commercial.
            assert "required_roles" in route, f"Route {path} missing required_roles"
            assert "required_permissions" in route, f"Route {path} missing required_permissions"

    def test_free_routes_have_null_roles(self):
        """Routes with no commercial entitlement default to null required_roles.

        FAR-2665: the free tier is the ABSENCE of a ``required_entitlement``,
        not a ``required_tier`` string — tier is now a projection of the
        entitlement grant. The FAR-462 exception is unchanged: a free route MAY
        declare an EXPLICIT role list when the nav item must be role-gated
        independently of the capability — the frontend router enforces
        required_roles as a separate gate from the entitlement (see
        frontend/src/router/index.ts route guard and
        frontend/src/config/navigation.ts canSeeItem), so the explicit list
        preserves admin-only navigation while the route stays free. Any
        explicit list is constrained to exactly ["admin"], or to the
        operator+admin dev-gated set when the route is hidden behind a
        dev-only visibility gate paired with its own grant — `unreleased` +
        `library.search.in_dev` (FAR-2200 internal lifecycle-map surfaces) or
        `unreleased` + `system_maps_access` (FAR-2288 System Maps
        authoring surfaces) — by test_free_routes_roles_are_admin_only.
        """
        _reset_manifest()
        from farna.core.manifest import load_manifest

        manifest = load_manifest()
        for path, route in manifest["routes"].items():
            if route.get("required_entitlement") is None:
                roles = route["required_roles"]
                assert roles is None or isinstance(roles, list), f"Route {path} should have null roles or an explicit role list"

    def test_free_routes_roles_are_admin_only(self):
        """A free route declaring explicit roles stays admin-gated.

        Pins the FAR-462 escape hatch (/admin/users is free but admin-role-gated
        for nav) so it cannot widen silently to other roles.

        A widened free route is permitted only by an explicit policy
        exception:

        - ``unreleased`` + ``library.search.in_dev`` - the retained internal
          lifecycle-map surfaces (FAR-2200);
        - ``unreleased`` + ``system_maps_access`` - the System Maps
          authoring surfaces (FAR-2288), which deliberately use their own grant
          separate from the lifecycle-map one; or
        - ``unreleased`` + ``system_maps.read`` - the System Maps read
          surfaces (``/system-maps`` and ``/system-maps/:id`` only), which stay
          authenticated viewer routes behind the dedicated ``system_maps.read``
          permission. FAR-2363 originally made these published reads ``public``
          in manifest vocabulary; **FAR-2638 reverses that**: System Maps now
          ships at Beta and is no longer a published surface, so both the list
          and the detail route are hidden from customers and the read-only demo
          as ``unreleased``. The viewer role and the permission gate are
          unchanged, and the reversal is deliberate here - not a regression.
          Drafts still 404 for any caller without the internal gate; the
          backend's published-only filter remains pinned by
          ``tests/unit/api/test_system_maps_routes.py`` and
          ``tests/integration/test_system_maps_published_read.py``; or
        - ``unreleased`` + ``agent.list`` - the remaining FAR-3525 Agents
          scaffolding placeholders (``/agents``, ``/agents/:id`` and
          ``/agents/:id/versions`` only), which stay hidden from normal
          navigation behind ``unreleased`` until FAR-3527 delivers the UI while
          admitting the viewer, operator and admin roles behind their dedicated
          permission; or
        - ``snippet.list`` - the delivered FAR-3526 ``/agents/snippets`` snippet
          library route, which is live (not ``unreleased``) and admits the
          viewer, operator and admin roles behind its dedicated permission.

        Every widened route must therefore carry a matching permission gate;
        no widened free route may be ``public`` any more. Mutations remain
        operator-only behind the separate ``system_maps_access`` grant.
        """
        _reset_manifest()
        from farna.core.manifest import load_manifest

        # FAR-3326: route visibility has one release-gated value (`unreleased`),
        # so the widening is now discriminated by the route's own permission
        # grant rather than by two visibility spellings.
        dev_gate_permissions = {
            "library.search.in_dev",
            "system_maps_access",
        }
        # Deliberately viewer-readable FREE routes (FAR-2363): the System Maps
        # read surfaces for every authenticated principal, gated by the
        # dedicated system_maps.read permission. FAR-2638 moved System Maps to
        # Beta, so these are `unreleased` now - hidden from customers and
        # the read-only demo - while the viewer role and the permission gate
        # stay required, so the surface can never become effectively public
        # without a permission gate. The set must be fully present (non-vacuity
        # checked below), not silently skipped.
        viewer_readable_system_map_routes = {
            "/system-maps": "system_maps.read",
            "/system-maps/:id": "system_maps.read",
        }
        # FAR-3525: the remaining Agents navigation scaffolding placeholders
        # are unreleased (hidden from normal navigation until FAR-3527 delivers
        # the UI) and admit viewer, operator and admin behind their dedicated
        # read permission. Pinned exactly by path and permission so no other
        # free route may silently widen to this role set.
        unreleased_viewer_readable_agent_routes = {
            "/agents": ["agent.list"],
            "/agents/:id": ["agent.list"],
            "/agents/:id/versions": ["agent.list"],
        }
        # FAR-3526: the delivered snippet library route is live behind its
        # dedicated snippet.list permission with the same viewer/operator/admin
        # role floor, pinned exactly so the live route family stays closed.
        live_viewer_readable_agent_routes = {
            "/agents/snippets": ["snippet.list"],
        }
        viewer_visible_agent_roles = ["viewer", "operator", "admin"]
        # FAR-2356: the error dashboard is a FREE admin surface that also admits
        # the demo org's read-only viewer. It was team-tier before FAR-2665, so
        # this test never saw it; the exception (pinned exactly by
        # test_admin_routes_require_admin_role) must be honoured here too now
        # that the route carries no entitlement. FAR-3297 added `operator`, the
        # role that debugs a failed run, to match the backend guard
        # (`require_permission("errors.resolve")`, a viewer floor).
        error_dashboard_roles = ["viewer", "operator", "admin"]
        viewer_visible_admin_routes = {"/admin/errors", "/admin/errors/:id"}
        manifest = load_manifest()
        seen_system_map_routes: set[str] = set()
        seen_unreleased_agent_routes: set[str] = set()
        seen_live_agent_routes: set[str] = set()
        for path, route in manifest["routes"].items():
            if route.get("required_entitlement") is not None or route["required_roles"] is None:
                continue
            if route["required_roles"] == ["admin"]:
                continue
            if path in viewer_visible_admin_routes:
                assert route["required_roles"] == error_dashboard_roles, f"Viewer-readable admin route {path} must require exactly {error_dashboard_roles}"
                continue
            if path in viewer_readable_system_map_routes:
                read_permission = viewer_readable_system_map_routes[path]
                seen_system_map_routes.add(path)
                assert route.get("visibility") == "unreleased", f"Viewer-readable free route {path} must be unreleased (FAR-2638 hides System Maps until Beta)"
                assert "viewer" in route["required_roles"], f"Viewer-readable free route {path} must include the viewer role"
                assert route.get("required_permissions") == [read_permission], f"Viewer-readable free route {path} must require only {read_permission}"
                continue
            if path in unreleased_viewer_readable_agent_routes:
                agent_permissions = unreleased_viewer_readable_agent_routes[path]
                seen_unreleased_agent_routes.add(path)
                assert route.get("visibility") == "unreleased", f"Viewer-readable free route {path} must be unreleased (FAR-3525 hides Agents scaffolding until the UIs ship)"
                assert route["required_roles"] == viewer_visible_agent_roles, f"Viewer-readable free route {path} must require exactly {viewer_visible_agent_roles}"
                assert route.get("required_permissions") == agent_permissions, f"Viewer-readable free route {path} must require only {agent_permissions}"
                continue
            if path in live_viewer_readable_agent_routes:
                agent_permissions = live_viewer_readable_agent_routes[path]
                seen_live_agent_routes.add(path)
                assert route.get("visibility") is None, f"Delivered free route {path} must not be unreleased (FAR-3526 ships the snippet library)"
                assert route["required_roles"] == viewer_visible_agent_roles, f"Viewer-readable free route {path} must require exactly {viewer_visible_agent_roles}"
                assert route.get("required_permissions") == agent_permissions, f"Viewer-readable free route {path} must require only {agent_permissions}"
                continue
            visibility = route.get("visibility")
            assert visibility == "unreleased", f"Free route {path} may only widen roles to ['operator', 'admin'] behind the dev-only `unreleased` visibility gate"
            granted = set(route.get("required_permissions") or [])
            assert granted & dev_gate_permissions, f"Free route {path} widened roles without one of the dev-gate permissions {sorted(dev_gate_permissions)}"
            assert route["required_roles"] == ["operator", "admin"], f"Free route {path} with explicit roles must require exactly ['admin'] or the dev-gated ['operator', 'admin'] set"
        assert seen_system_map_routes == set(viewer_readable_system_map_routes), f"Both System Maps read routes must exist as viewer-readable unreleased routes; expected {sorted(viewer_readable_system_map_routes)}, saw {sorted(seen_system_map_routes)}"
        assert seen_unreleased_agent_routes == set(unreleased_viewer_readable_agent_routes), f"All Agents scaffolding placeholder routes must exist as viewer-readable unreleased routes; expected {sorted(unreleased_viewer_readable_agent_routes)}, saw {sorted(seen_unreleased_agent_routes)}"
        assert seen_live_agent_routes == set(live_viewer_readable_agent_routes), f"All delivered Agents UI routes must exist as live viewer-readable routes; expected {sorted(live_viewer_readable_agent_routes)}, saw {sorted(seen_live_agent_routes)}"

    def test_admin_routes_require_admin_role(self):
        """Admin /admin routes require the admin org-role, except system_admin_only routes.

        A `system_admin_only: true` route is an INSTANCE-level gate; its
        org-ROLE requirement does not apply (FAR-1795). `/admin/product-analytics`
        uses `<<: *admin` (which injects `required_roles: [admin]`) and then
        overrides it to null, so the explicit key must win and the route is
        gated by `system_admin_only` alone. The frontend
        `manifestGating.spec.ts` pins the same contract.

        FAR-2665: a /admin surface is admin-gated either because it carries a
        commercial ``required_entitlement`` or because its manifest entry
        declares an explicit role list; both must stay ``["admin"]``. A free
        /admin route that declares no org role (for example ``/admin/evidence``)
        is gated elsewhere (a dedicated permission) and is out of scope here.

        Exception (FAR-2356, widened by FAR-3297): the error dashboard is
        deliberately reachable by the demo org's read-only `viewer` principal and
        by the `operator` who debugs a failed run, as well as an `admin`, so
        these routes carry `required_roles: [viewer, operator, admin]` - the
        roles the backend `require_permission("errors.resolve")` guard admits.
        The exception is an explicit allowlist: any other /admin route widening
        past `["admin"]` still fails here.
        """
        _reset_manifest()
        from farna.core.manifest import load_manifest

        error_dashboard_roles = ["viewer", "operator", "admin"]
        viewer_visible_admin_routes = {"/admin/errors", "/admin/errors/:id"}
        manifest = load_manifest()
        for path, route in manifest["routes"].items():
            if not path.startswith("/admin/"):
                continue
            if route.get("required_entitlement") is None and route.get("required_roles") is None:
                continue
            if route.get("system_admin_only") is True:
                assert route["required_roles"] is None, f"system_admin_only route {path} must not carry an org-role gate"
            else:
                expected_roles = error_dashboard_roles if path in viewer_visible_admin_routes else ["admin"]
                assert route["required_roles"] == expected_roles, f"Route {path} should require {expected_roles} role(s)"


class TestManifestEndpoint:
    @pytest.mark.asyncio
    async def test_manifest_endpoint_returns_valid_json(self):
        _reset_manifest()
        from farna.api.routes.manifest import manifest_endpoint

        response = await manifest_endpoint()
        assert isinstance(response, dict)
        assert "routes" in response
        assert "elements" in response
        assert "sidebar_groups" in response

    def test_manifest_yaml_is_valid_yaml(self):
        from farna.core.manifest import get_manifest_path

        path = get_manifest_path()
        assert path.exists(), f"Manifest file not found at {path}"
        with path.open() as f:
            data = yaml.safe_load(f)
        assert data is not None
        assert data.get("schema_version") == 1


class TestGetManifestPathFiltering:
    def _reset_manifest(self):
        import farna.core.manifest as m

        m._MANIFEST = None

    def test_returns_full_manifest_when_no_path(self):
        self._reset_manifest()
        from farna.core.manifest import get_manifest

        manifest = get_manifest()
        assert "routes" in manifest
        assert "elements" in manifest
        assert "sidebar_groups" in manifest
        assert manifest["routes"]

    def test_returns_route_and_elements_for_known_path(self):
        self._reset_manifest()
        from farna.core.manifest import get_manifest

        manifest = get_manifest()
        path = "/"
        route = manifest.get("routes", {}).get(path)
        elements = manifest.get("elements", {}).get(path, [])
        assert route is not None
        assert route.get("name") == "dashboard"
        assert isinstance(elements, list)

    def test_returns_none_for_unknown_path(self):
        self._reset_manifest()
        from farna.core.manifest import get_manifest

        manifest = get_manifest()
        path = "/nonexistent/route"
        route = manifest.get("routes", {}).get(path)
        elements = manifest.get("elements", {}).get(path, [])
        assert route is None
        assert elements == []


class TestManifestErrorHandling:
    def _reset_manifest(self):
        import farna.core.manifest as m

        m._MANIFEST = None

    def test_raises_on_malformed_yaml(self):
        self._reset_manifest()
        from farna.core.manifest import load_manifest

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_yaml = Path(tmpdir) / "manifest.yaml"
            bad_yaml.write_text("{{{{broken: [yaml")
            with (
                patch.dict(os.environ, {"MANIFEST_PATH": str(bad_yaml)}),
                pytest.raises(RuntimeError, match="Failed to load manifest"),
            ):
                load_manifest()

    def test_returns_empty_on_missing_file(self):
        self._reset_manifest()
        from farna.core.manifest import load_manifest

        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "no-such-file.yaml"
            with patch.dict(os.environ, {"MANIFEST_PATH": str(missing)}):
                result = load_manifest()
                assert result == {"routes": {}, "elements": {}, "sidebar_groups": {}}


class TestDuplicateKeyDetection:
    def _reset_manifest(self):
        import farna.core.manifest as m

        m._MANIFEST = None

    def test_duplicate_route_key_raises(self):
        self._reset_manifest()
        from farna.core.manifest import load_manifest

        dup_yaml = """
routes:
  /:
    name: dashboard
  /:
    name: dashboard-again
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "manifest.yaml"
            p.write_text(dup_yaml)
            with (
                patch.dict(os.environ, {"MANIFEST_PATH": str(p)}),
                pytest.raises(RuntimeError, match="duplicate mapping key"),
            ):
                load_manifest()

    def test_duplicate_sidebar_group_key_raises(self):
        self._reset_manifest()
        from farna.core.manifest import load_manifest

        dup_yaml = """
sidebar_groups:
  core:
    label: BUILD
  core:
    label: DUPLICATE
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "manifest.yaml"
            p.write_text(dup_yaml)
            with (
                patch.dict(os.environ, {"MANIFEST_PATH": str(p)}),
                pytest.raises(RuntimeError, match="duplicate mapping key"),
            ):
                load_manifest()

    def test_anchor_merge_override_still_works(self):
        """A route overriding an anchored field via merge keys is NOT a duplicate."""
        self._reset_manifest()
        from farna.core.manifest import load_manifest

        yaml_text = """
x-community: &community
  required_entitlement: identity
  required_roles: null
routes:
  /ok:
    <<: *community
    name: dashboard
    required_roles: ["admin"]
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "manifest.yaml"
            p.write_text(yaml_text)
            with patch.dict(os.environ, {"MANIFEST_PATH": str(p)}):
                manifest = load_manifest()
        assert manifest["routes"]["/ok"]["required_roles"] == ["admin"]
        assert manifest["routes"]["/ok"]["required_entitlement"] == "identity"
