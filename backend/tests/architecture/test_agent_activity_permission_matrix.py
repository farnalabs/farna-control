"""Architecture test: the redacted operator view permission matrix (OBS-04).

The metadata-only Agent activity view is the redacted operator view. It sits
behind its own dedicated permission key: no general org role and no sibling
read key implies access, it is never delegable to a credential, the route and
the manifest declare that key only, and every view access leaves an
attributable audit event.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest
import yaml

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

from farna.api.main import app
from farna.auth.permissions import (
    PERMISSIONS,
    RUNS_AGENT_ACTIVITY_PERMISSION,
    PermissionDenied,
    assert_org_role,
    is_delegable,
    resolve_required,
)
from tests.unit.api.route_introspection import get_all_apiroutes, get_applied_dependency_names, get_permission_tag

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"
ROUTE_FILE = REPO_ROOT / "backend" / "src" / "farna" / "api" / "routes" / "agent_activity.py"
ROUTE_PATH = "/api/v1/runs/{run_id}/agent-activity"
MANIFEST_ROUTE = "/runs/:id/activity"
AUDIT_EVENT_TYPE = "run_agent_activity_viewed"

_GENERAL_READ_KEYS = (
    "run.status",
    "run.list",
    "run.output",
    "run.checks",
    "audit.list",
    "audit.manage",
    "evidence.read",
    "evidence.redaction.manage",
    "errors.resolve",
    "errors.manage",
    "system.config.manage",
)


def _edit_distance_at_most_one(left: str, right: str) -> bool:
    if left == right or abs(len(left) - len(right)) > 1:
        return left == right
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right, strict=True)) <= 1
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    i = j = 0
    edits = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] == longer[j]:
            i += 1
        else:
            edits += 1
        j += 1
    return edits <= 1


def test_dedicated_key_is_admin_floor_non_delegable_and_not_a_viewer_near_collision() -> None:
    assert RUNS_AGENT_ACTIVITY_PERMISSION == "runs.agent_activity.read"
    assert PERMISSIONS[RUNS_AGENT_ACTIVITY_PERMISSION] == "admin"
    assert resolve_required(RUNS_AGENT_ACTIVITY_PERMISSION) == "admin"
    assert is_delegable(RUNS_AGENT_ACTIVITY_PERMISSION) is False
    viewer_keys = [key for key, role in PERMISSIONS.items() if role == "viewer"]
    assert viewer_keys
    near_collisions = [key for key in viewer_keys if _edit_distance_at_most_one(RUNS_AGENT_ACTIVITY_PERMISSION, key)]
    assert not near_collisions


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        ("viewer", False),
        ("runner", False),
        ("operator", False),
        ("admin", True),
    ],
)
def test_role_matrix_allows_only_admin_for_the_dedicated_key(role: str, allowed: bool) -> None:
    required = resolve_required(RUNS_AGENT_ACTIVITY_PERMISSION)
    if allowed:
        assert assert_org_role(role, required, RUNS_AGENT_ACTIVITY_PERMISSION) is None
    else:
        with pytest.raises(PermissionDenied):
            assert_org_role(role, required, RUNS_AGENT_ACTIVITY_PERMISSION)


def test_other_permission_keys_do_not_imply_the_dedicated_key() -> None:
    assert set(_GENERAL_READ_KEYS) <= set(PERMISSIONS)
    for key in _GENERAL_READ_KEYS:
        assert key != RUNS_AGENT_ACTIVITY_PERMISSION
    grants = frozenset(_GENERAL_READ_KEYS)
    from farna.auth.permissions import grants_permit

    assert grants_permit(grants, RUNS_AGENT_ACTIVITY_PERMISSION) is False
    assert grants_permit(frozenset({RUNS_AGENT_ACTIVITY_PERMISSION}), RUNS_AGENT_ACTIVITY_PERMISSION) is False


def test_agent_activity_route_is_gated_only_by_the_dedicated_key() -> None:
    routes = [route for route in get_all_apiroutes(app) if route.path == ROUTE_PATH and "GET" in (route.methods or set())]
    assert len(routes) == 1
    route = routes[0]
    tag = get_permission_tag(route)
    assert tag is not None
    tags = tag.get("tags", [tag])
    assert [one["permission"] for one in tags] == [RUNS_AGENT_ACTIVITY_PERMISSION]
    assert tags[0]["permission_kind"] == "tenant_or_api_key"
    assert "get_current_tenant_user_or_api_key" in get_applied_dependency_names(route)


def test_agent_activity_route_declares_attributable_view_audit() -> None:
    tree = ast.parse(ROUTE_FILE.read_text(encoding="utf-8"))
    endpoint = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_run_agent_activity_endpoint")
    decorators = [node for node in endpoint.decorator_list if isinstance(node, ast.Call)]
    audited_calls = [sub for decorator in decorators for sub in ast.walk(decorator) if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "audited"]
    assert len(audited_calls) == 1
    args = [arg.value for arg in audited_calls[0].args if isinstance(arg, ast.Constant)]
    assert args == [AUDIT_EVENT_TYPE, "run"]
    keywords = {keyword.arg: keyword.value for keyword in audited_calls[0].keywords if keyword.arg}
    principal_dep = keywords["principal_dep"]
    assert isinstance(principal_dep, ast.Name)
    assert principal_dep.id == "get_current_tenant_user_or_api_key"
    fail_closed = keywords["fail_closed"]
    assert isinstance(fail_closed, ast.Constant)
    assert fail_closed.value is True


def test_manifest_route_requires_only_the_dedicated_permission() -> None:
    manifest = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    route = manifest["routes"][MANIFEST_ROUTE]
    assert route["required_permissions"] == [RUNS_AGENT_ACTIVITY_PERMISSION]
    assert not route.get("required_roles")
