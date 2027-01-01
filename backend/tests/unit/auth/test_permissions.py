"""Unit tests for the centralized permission registry (ADR 047).

Covers ``assert_org_role`` boundary matrix, ``resolve_required`` fail-fast
behaviour, and the import-time registry validation.
"""

import pytest

from farna.auth.permissions import (
    PERMISSIONS,
    PermissionConfigurationError,
    PermissionDenied,
    assert_org_role,
    is_delegable,
    resolve_required,
)
from farna.auth.team_rbac import ORG_ROLE_HIERARCHY


class TestAssertOrgRole:
    """Boundary matrix: each role x each required level x unknown/empty/None."""

    @pytest.mark.parametrize("required", ["viewer", "runner", "operator", "admin"])
    def test_sufficient_role_passes(self, required: str) -> None:
        assert assert_org_role(required, required, "test.permission") is None

    @pytest.mark.parametrize(
        ("role", "required"),
        [
            ("viewer", "runner"),
            ("viewer", "operator"),
            ("viewer", "admin"),
            ("runner", "operator"),
            ("runner", "admin"),
            ("operator", "admin"),
        ],
    )
    def test_insufficient_role_denied(self, role: str, required: str) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role(role, required, "test.permission")
        assert excinfo.value.permission == "test.permission"
        assert excinfo.value.required_role == required
        assert excinfo.value.actual_role == role

    @pytest.mark.parametrize("required", ["viewer", "runner", "operator", "admin"])
    def test_unknown_role_denied(self, required: str) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role("superadmin", required, "test.permission")
        assert excinfo.value.reason == "unknown_role"
        assert excinfo.value.actual_role == "superadmin"

    @pytest.mark.parametrize("required", ["viewer", "runner", "operator", "admin"])
    def test_empty_string_role_denied(self, required: str) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role("", required, "test.permission")
        assert excinfo.value.reason == "unknown_role"
        assert not excinfo.value.actual_role

    @pytest.mark.parametrize("required", ["viewer", "runner", "operator", "admin"])
    def test_none_role_denied(self, required: str) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role(None, required, "test.permission")
        assert excinfo.value.reason == "unknown_role"
        assert excinfo.value.actual_role is None

    def test_whitespace_only_role_denied(self) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role("   ", "runner", "test.permission")
        assert excinfo.value.reason == "unknown_role"

    def test_unknown_required_role_is_configuration_error(self) -> None:
        with pytest.raises(PermissionConfigurationError):
            assert_org_role("admin", "superadmin", "test.permission")

    def test_message_contains_required_and_actual(self) -> None:
        with pytest.raises(PermissionDenied) as excinfo:
            assert_org_role("viewer", "operator", "test.permission")
        message = str(excinfo.value)
        assert "test.permission" in message
        assert "operator" in message
        assert "viewer" in message


class TestResolveRequired:
    def test_known_key_returns_role(self) -> None:
        assert resolve_required("pipeline.graph.update") == "operator"
        assert resolve_required("run.trigger") == "runner"
        assert resolve_required("metrics.ingest") == "viewer"
        assert resolve_required("org.email.manage") == "admin"
        assert resolve_required("guardrail.manage") == "admin"

    def test_privileged_surface_keys_are_dedicated_admin_permissions(self) -> None:
        """The redacted view and key rotation do not inherit broad config access."""
        privileged = ("admin.rotation.manage", "admin.sensitive.manage", "runs.agent_activity.read")
        for permission in privileged:
            assert permission in PERMISSIONS
            assert resolve_required(permission) == "admin"
            assert permission != "system.config.manage"
            assert is_delegable(permission) is False
            for role in ("viewer", "runner", "operator"):
                with pytest.raises(PermissionDenied):
                    assert_org_role(role, "admin", permission)

    def test_tool_event_ingest_is_dedicated_runner_key(self) -> None:
        """FAR-3795: tool-event ingest has its own runner-level key, not run.trigger."""
        assert PERMISSIONS["tool_event.ingest"] == "runner"
        assert resolve_required("tool_event.ingest") == "runner"
        assert assert_org_role("runner", "runner", "tool_event.ingest") is None
        assert assert_org_role("operator", "runner", "tool_event.ingest") is None
        assert assert_org_role("admin", "runner", "tool_event.ingest") is None
        with pytest.raises(PermissionDenied):
            assert_org_role("viewer", "runner", "tool_event.ingest")

    def test_tool_event_ingest_does_not_near_collide_with_viewer_key(self) -> None:
        from farna.auth.permissions import effective_permission_denied

        assert effective_permission_denied("viewer", None, "tool_event.ingest") is not None
        viewer_keys = {key for key, role in PERMISSIONS.items() if role == "viewer"}
        for key in viewer_keys:
            assert not _is_one_edit_apart("tool_event.ingest", key), f"near-collision with viewer key {key!r}"

    def test_guardrail_manage_registered_admin_level(self) -> None:
        """FAR-309 PR A: ``guardrail.manage`` is a registered admin-level key
        (mirrors ``org.guardrails.kill_switch.manage``) gating guardrail
        definition/binding management and the elevated config read."""
        assert PERMISSIONS["guardrail.manage"] == "admin"
        assert resolve_required("guardrail.manage") == "admin"
        # Admin may assert it; operator/runner/viewer are denied.
        assert assert_org_role("admin", "admin", "guardrail.manage") is None
        for low_role in ("operator", "runner", "viewer"):
            with pytest.raises(PermissionDenied):
                assert_org_role(low_role, "admin", "guardrail.manage")

    def test_read_floors_and_mutation_floors_are_distinct(self) -> None:
        viewer_reads = ("run.list", "trigger.list", "trigger.events.list", "hitl.list")
        for permission in viewer_reads:
            assert resolve_required(permission) == "viewer"
            assert assert_org_role("viewer", resolve_required(permission), permission) is None

        mutations = {
            "run.trigger": "runner",
            "run.cancel": "runner",
            "trigger.create": "operator",
            "trigger.update": "operator",
            "trigger.delete": "operator",
            "hitl.claim": "runner",
            "hitl.approve": "operator",
            "hitl.reject": "operator",
            "hitl.deliver_manual": "operator",
        }
        for permission, required in mutations.items():
            assert resolve_required(permission) == required
            with pytest.raises(PermissionDenied):
                assert_org_role("viewer", required, permission)

    def test_system_maps_access_registered_operator_level(self) -> None:
        """FAR-2230: ``system_maps_access`` is a registered operator-level key
        and is delegable to API keys."""
        assert PERMISSIONS["system_maps_access"] == "operator"
        assert resolve_required("system_maps_access") == "operator"
        assert is_delegable("system_maps_access") is True
        assert assert_org_role("operator", "operator", "system_maps_access") is None
        for low_role in ("runner", "viewer"):
            with pytest.raises(PermissionDenied):
                assert_org_role(low_role, "operator", "system_maps_access")

    def test_system_maps_read_is_distinct_viewer_key(self) -> None:
        """FAR-2363: the published-read key is viewer-level and separate from authoring.

        ``system_maps.read`` and ``system_maps_access`` must never collide: the
        latter is the operator authoring gate, the former a viewer read floor.
        """
        from farna.auth.permissions import SYSTEM_MAPS_READ_PERMISSION

        assert SYSTEM_MAPS_READ_PERMISSION == "system_maps.read"
        assert PERMISSIONS[SYSTEM_MAPS_READ_PERMISSION] == "viewer"
        assert resolve_required(SYSTEM_MAPS_READ_PERMISSION) == "viewer"
        assert is_delegable(SYSTEM_MAPS_READ_PERMISSION) is True
        assert assert_org_role("viewer", "viewer", SYSTEM_MAPS_READ_PERMISSION) is None
        assert PERMISSIONS["system_maps_access"] == "operator"
        assert SYSTEM_MAPS_READ_PERMISSION != "system_maps_access"

    def test_unknown_key_raises_configuration_error(self) -> None:
        with pytest.raises(PermissionConfigurationError):
            resolve_required("nonexistent.permission")

    def test_key_resolves_match_required_adr_keys(self) -> None:
        expected = {
            "pipeline.graph.update": "operator",
            "run.trigger": "runner",
            "connector.create": "operator",
            "connector.delete": "operator",
            "secret.manage": "operator",
            "run.list": "viewer",
            "trigger.list": "viewer",
            "trigger.events.list": "viewer",
            "hitl.list": "viewer",
            "api_key.create": "runner",
            "api_key.update": "runner",
            "api_key.list": "operator",
            "api_key.revoke": "runner",
            "api_key.manage_any": "admin",
            "metrics.ingest": "viewer",
            "oauth.client.create": "operator",
            "oauth.client.list": "operator",
            "trigger.cleanup": "runner",
            "org.email.view": "operator",
            "org.email.manage": "admin",
            "org.license.view": "operator",
        }
        for permission, role in expected.items():
            assert PERMISSIONS[permission] == role, permission


class TestRegistryValidation:
    def test_all_values_are_known_org_roles(self) -> None:
        for permission, role in PERMISSIONS.items():
            assert role in ORG_ROLE_HIERARCHY, f"{permission} maps to unknown role '{role}'"

    def test_adr_required_keys_present(self) -> None:
        required = {
            "pipeline.graph.update",
            "run.trigger",
            "connector.create",
            "connector.delete",
            "secret.manage",
            "trigger.events.list",
            "api_key.create",
            "api_key.update",
            "api_key.list",
            "api_key.revoke",
            "api_key.manage_any",
            "metrics.ingest",
            "oauth.client.create",
            "oauth.client.list",
            "trigger.cleanup",
            "org.email.view",
            "org.email.manage",
            "org.license.view",
        }
        assert required <= set(PERMISSIONS)

    def test_api_key_permission_keys_role_matrix(self) -> None:
        """KEYS-01 / O-03: the API-key lifecycle keys have dedicated role floors.

        The admin override for another owner's user-scoped key is its own
        ``api_key.manage_any`` key: general roles (including operator) never
        imply it and it is never delegable to a credential. The owner-bound
        update/revoke operations ride the runner floor plus the ownership guard.
        """
        from farna.auth.permissions import API_KEY_MANAGE_ANY_PERMISSION

        assert API_KEY_MANAGE_ANY_PERMISSION == "api_key.manage_any"
        keys = (
            "api_key.create",
            "api_key.update",
            "api_key.revoke",
            "api_key.list",
            "api_key.manage_any",
        )
        assert {key: PERMISSIONS[key] for key in keys} == {
            "api_key.create": "runner",
            "api_key.update": "runner",
            "api_key.revoke": "runner",
            "api_key.list": "operator",
            "api_key.manage_any": "admin",
        }
        assert is_delegable(API_KEY_MANAGE_ANY_PERMISSION) is False

        allowed_by_role = {
            "viewer": set(),
            "runner": {"api_key.create", "api_key.update", "api_key.revoke"},
            "operator": {"api_key.create", "api_key.update", "api_key.revoke", "api_key.list"},
            "admin": set(keys),
        }
        for role, allowed in allowed_by_role.items():
            for key in keys:
                if key in allowed:
                    assert assert_org_role(role, PERMISSIONS[key], key) is None
                else:
                    with pytest.raises(PermissionDenied):
                        assert_org_role(role, PERMISSIONS[key], key)


def test_secret_use_minimal_key_and_effective_permission_helper() -> None:
    from farna.auth.permissions import SECRET_USE_PERMISSION, has_effective_permission

    assert SECRET_USE_PERMISSION == "secret.use"
    assert PERMISSIONS[SECRET_USE_PERMISSION] == "operator"
    assert is_delegable(SECRET_USE_PERMISSION) is True
    assert has_effective_permission("operator", None, SECRET_USE_PERMISSION, kill_switch_eligible=False) is True
    assert has_effective_permission("admin", frozenset({SECRET_USE_PERMISSION}), SECRET_USE_PERMISSION) is True
    assert has_effective_permission("operator", frozenset({"library.manage"}), SECRET_USE_PERMISSION) is False
    assert has_effective_permission("viewer", frozenset({SECRET_USE_PERMISSION}), SECRET_USE_PERMISSION) is False
    assert has_effective_permission("runner", None, SECRET_USE_PERMISSION) is False


def test_effective_permission_denied_distinguishes_grant_and_role_denials() -> None:
    from farna.auth.permissions import SECRET_USE_PERMISSION, effective_permission_denied

    assert effective_permission_denied("operator", None, SECRET_USE_PERMISSION, kill_switch_eligible=False) is None
    grant_denied = effective_permission_denied(
        "operator",
        frozenset({"library.manage"}),
        SECRET_USE_PERMISSION,
        kill_switch_eligible=False,
    )
    assert grant_denied is not None
    assert grant_denied.reason == "not_granted"
    assert grant_denied.actual_role is None
    role_denied = effective_permission_denied(
        "viewer",
        frozenset({SECRET_USE_PERMISSION}),
        SECRET_USE_PERMISSION,
        kill_switch_eligible=False,
    )
    assert role_denied is not None
    assert role_denied.reason == "insufficient"
    assert role_denied.actual_role == "viewer"


def _is_one_edit_apart(left: str, right: str) -> bool:
    """True when two keys differ by a single insertion, deletion or substitution."""
    if abs(len(left) - len(right)) > 1:
        return False
    if left == right:
        return False
    if len(left) == len(right):
        return sum(1 for a, b in zip(left, right, strict=True) if a != b) == 1
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    index = 0
    for char in longer:
        if index < len(shorter) and shorter[index] == char:
            index += 1
    return index == len(shorter)
