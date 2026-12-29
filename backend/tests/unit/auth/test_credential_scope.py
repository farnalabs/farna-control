from __future__ import annotations

import ast
import inspect
import re
import uuid
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.api_key import is_run_scoped_api_key
from farna.auth.credential_scope import (
    apply_principal_credential_scope,
    credential_scope_for_principal,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.rls import CREDENTIAL_SCOPE_GUC, CREDENTIAL_SCOPE_ORG

_SRC_DIR = Path(__file__).resolve().parents[3] / "src" / "farna"
_RUN_MODELS = frozenset({"Run", "RunAttempt", "RunNodeOutput", "RunEvidence"})
_RUN_MODEL_MODULES = frozenset(
    {
        "farna.db.models.run",
        "farna.db.models.run_attempt",
        "farna.db.models.run_node_outputs",
        "farna.db.models.run_evidence",
    }
)
_RUN_TABLE_LITERALS = frozenset({"run_evidence", "run_attempts", "run_node_outputs"})
_RUN_TABLE_SQL_RE = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+(?:public\.)?runs\b", re.IGNORECASE)
_GRAPH_SOURCE_RE = re.compile(r"Run|run_evidence|run_attempts|run_node_outputs|set_rls_org")
_ANY_CREDENTIAL_AUTH_MARKERS = frozenset(
    {
        "require_permission_any_credential",
        "require_system_permission_any_credential",
        "require_feature_any_credential",
        "require_team_membership_or_admin_any_credential",
        "require_org_feature_any_credential",
        "get_plan_context_any_credential",
        "deny_break_glass_mint_any_credential",
        "get_current_tenant_user_or_api_key",
        "get_current_user_or_api_key",
        "_require_system_admin_any_credential",
        "_require_internal_lifecycle_map_access",
    }
)
_ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace", "api_route", "websocket"})
_REQUIRED_DISCOVERY_MODULES = frozenset(
    {
        "farna.api.routes.activity_reports",
        "farna.api.routes.admin",
        "farna.api.routes.admin_housekeeping",
        "farna.api.routes.admin_run_retention",
        "farna.api.routes.agent_activity",
        "farna.api.routes.agent_bundles",
        "farna.api.routes.analytics",
        "farna.api.routes.audit",
        "farna.api.routes.checks",
        "farna.api.routes.compliance",
        "farna.api.routes.costs",
        "farna.api.routes.dashboard",
        "farna.api.routes.detection_only",
        "farna.api.routes.deployment",
        "farna.api.routes.errors",
        "farna.api.routes.evidence",
        "farna.api.routes.feedback",
        "farna.api.routes.hitl",
        "farna.api.routes.in_app_notifications",
        "farna.api.routes.library",
        "farna.api.routes.lifecycle_maps",
        "farna.api.routes.model_backends",
        "farna.api.routes.pipelines",
        "farna.api.routes.run_ws",
        "farna.api.routes.runners",
        "farna.api.routes.runs",
        "farna.api.routes.slack",
        "farna.api.routes.triggers",
        "farna.api.routes.variant_batches",
        "farna.api.routes.variants",
        "farna.api.routes.viewmodel",
        "farna.api.routes.webhooks",
        "farna.api.routes.workspace_rules",
        "farna.api.mcp_tools.admin",
        "farna.api.mcp_tools.hitl",
        "farna.api.mcp_tools.pipelines",
        "farna.api.mcp_tools.runs",
        "farna.api.mcp_tools.triggers",
    }
)

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000101")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000102")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-000000000103")


def _tenant_principal(**overrides: object) -> TenantPrincipal:
    values: dict[str, object] = {
        "username": "key",
        "organisation_id": _ORG_ID,
        "account_id": _ACCOUNT_ID,
        "org_role": "runner",
    }
    values.update(overrides)
    return TenantPrincipal(**values)


def _org_scoped_teamless_key(**overrides: object) -> TenantPrincipal:
    return _tenant_principal(via_api_key=True, key_scope="org", team_id=None, **overrides)


class TestCredentialScopeDerivation:
    def test_org_scoped_teamless_api_key_gets_the_org_arm(self) -> None:
        assert credential_scope_for_principal(_org_scoped_teamless_key()) == CREDENTIAL_SCOPE_ORG

    def test_browser_jwt_gets_no_credential_scope(self) -> None:
        principal = _tenant_principal(via_api_key=False, key_scope="org")
        assert credential_scope_for_principal(principal) is None

    def test_user_scoped_api_key_gets_no_credential_scope(self) -> None:
        principal = _tenant_principal(via_api_key=True, key_scope="user", team_id=None)
        assert credential_scope_for_principal(principal) is None

    def test_team_scoped_api_key_gets_no_credential_scope(self) -> None:
        principal = _tenant_principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID)
        assert credential_scope_for_principal(principal) is None

    def test_legacy_key_without_a_scope_stamp_fails_closed(self) -> None:
        principal = _tenant_principal(via_api_key=True, key_scope=None, team_id=None)
        assert credential_scope_for_principal(principal) is None

    def test_run_scoped_api_key_gets_no_credential_scope(self) -> None:
        principal = _tenant_principal(via_api_key=True, key_scope="org", team_id=None, run_scoped_key=True)
        assert credential_scope_for_principal(principal) is None

    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            (SimpleNamespace(run_id=_ORG_ID, name="any"), True),
            (SimpleNamespace(run_id=None, name="run:00000000-0000-0000-0000-000000000101:node:n1"), True),
            (SimpleNamespace(run_id=None, name="run:abc:node:n1"), False),
            (SimpleNamespace(run_id=None, name="run:abc"), False),
            (SimpleNamespace(run_id=None, name="other"), False),
            (SimpleNamespace(run_id=None, name=None), False),
        ],
    )
    def test_run_scoped_key_detection(self, key: object, expected: bool) -> None:
        assert is_run_scoped_api_key(key) is expected

    def test_mcp_principal_carries_run_scoped_flag(self) -> None:
        from farna.api import mcp_server as ms

        tokens = [
            ms._ctx_user_id.set(_ACCOUNT_ID),
            ms._ctx_role.set("runner"),
            ms._ctx_auth_type.set("api_key"),
            ms._ctx_key_scope.set("org"),
            ms._ctx_key_run_scoped.set(True),
        ]
        try:
            principal = ms._ctx_authenticated_principal(_ORG_ID)
        finally:
            for var, token in reversed(list(zip((ms._ctx_user_id, ms._ctx_role, ms._ctx_auth_type, ms._ctx_key_scope, ms._ctx_key_run_scoped), tokens, strict=True))):
                var.reset(token)
        assert principal.run_scoped_key is True

    def test_principal_without_an_organisation_gets_no_credential_scope(self) -> None:
        principal = AuthenticatedPrincipal(
            username="key",
            organisation_id=None,
            account_id=_ACCOUNT_ID,
            org_role="runner",
            via_api_key=True,
            key_scope="org",
            team_id=None,
        )
        assert credential_scope_for_principal(principal) is None

    def test_derivation_reads_only_server_side_principal_fields(self) -> None:
        signature = inspect.signature(credential_scope_for_principal)
        assert list(signature.parameters) == ["principal"]
        assert signature.parameters["principal"].default is inspect.Parameter.empty

        tree = ast.parse(inspect.getsource(credential_scope_for_principal))
        function = tree.body[0]
        assert isinstance(function, ast.FunctionDef)
        body = function.body[1:] if function.body and isinstance(function.body[0], ast.Expr) and isinstance(function.body[0].value, ast.Constant) else function.body
        principal_attrs: set[str] = set()
        loaded_names: set[str] = set()
        for statement in body:
            for node in ast.walk(statement):
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "principal":
                    principal_attrs.add(node.attr)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2 and isinstance(node.args[0], ast.Name) and node.args[0].id == "principal" and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    principal_attrs.add(node.args[1].value)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    loaded_names.add(node.id)
        assert principal_attrs <= {"via_api_key", "organisation_id", "key_scope", "team_id", "run_scoped_key"}
        assert not (loaded_names & {"request", "body", "payload", "query", "headers", "form", "args"})


class TestApplyPrincipalCredentialScope:
    async def test_sets_org_scope_for_the_org_scoped_teamless_key(self) -> None:
        session = MagicMock()
        principal = _org_scoped_teamless_key()
        with patch("farna.db.rls.set_rls_credential_scope", new=AsyncMock()) as setter:
            await apply_principal_credential_scope(session, principal)

        setter.assert_awaited_once_with(session, CREDENTIAL_SCOPE_ORG)

    @pytest.mark.parametrize(
        "principal",
        [
            _tenant_principal(via_api_key=False),
            _tenant_principal(via_api_key=True, key_scope="user", team_id=None),
            _tenant_principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID),
            _tenant_principal(via_api_key=True, key_scope=None, team_id=None),
            _tenant_principal(via_api_key=True, key_scope="org", team_id=None, run_scoped_key=True),
        ],
    )
    async def test_other_principals_issue_no_statement_at_all(self, principal: TenantPrincipal) -> None:
        session = MagicMock()
        with patch("farna.db.rls.set_rls_credential_scope", new=AsyncMock()) as setter:
            await apply_principal_credential_scope(session, principal)

        setter.assert_not_awaited()


class _SessionFactory:
    def __init__(self, session: MagicMock) -> None:
        self._session = session

    def __call__(self) -> _SessionFactory:
        return self

    async def __aenter__(self) -> MagicMock:
        return self._session

    async def __aexit__(self, *_exc: object) -> bool:
        return False


async def test_runs_request_path_transaction_threads_the_resolved_principal() -> None:
    from farna.api.routes import runs as runs_module

    session = MagicMock(spec=AsyncSession)
    session.begin = MagicMock()
    begin = AsyncMock()
    begin.__aenter__ = AsyncMock(return_value=None)
    begin.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = begin

    principal = _org_scoped_teamless_key()
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()) as set_org,
        patch.object(runs_module, "set_rls_user_context", new=AsyncMock()) as set_user,
        patch.object(runs_module, "get_child_run_rollup", new=AsyncMock(return_value={})),
        patch.object(runs_module, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
    ):
        await runs_module._do_get_child_run_rollup(_SessionFactory(session), principal, uuid.uuid4())

    set_org.assert_awaited_once_with(session, _ORG_ID)
    set_user.assert_awaited_once_with(session, _ACCOUNT_ID, "runner")
    apply_scope.assert_awaited_once_with(session, principal)

    jwt_principal = _tenant_principal(via_api_key=False)
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()),
        patch.object(runs_module, "set_rls_user_context", new=AsyncMock()) as set_user_jwt,
        patch.object(runs_module, "get_child_run_rollup", new=AsyncMock(return_value={})),
        patch("farna.db.rls.set_rls_credential_scope", new=AsyncMock()) as raw_setter,
    ):
        await runs_module._do_get_child_run_rollup(_SessionFactory(session), jwt_principal, uuid.uuid4())
    set_user_jwt.assert_awaited_once_with(session, _ACCOUNT_ID, "runner")
    raw_setter.assert_not_awaited()


async def test_otel_endpoint_helper_threads_the_principal_and_returns_the_endpoint() -> None:
    from farna.api.routes import runs as runs_module

    session = MagicMock(spec=AsyncSession)
    session.begin = MagicMock()
    begin = AsyncMock()
    begin.__aenter__ = AsyncMock(return_value=None)
    begin.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = begin
    principal = _org_scoped_teamless_key()
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()) as set_org,
        patch.object(runs_module, "set_rls_user_context", new=AsyncMock()) as set_user,
        patch.object(runs_module, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
        patch.object(runs_module, "get_otel_config", new=AsyncMock(return_value={"otlp_endpoint": "http://otel:4317"})),
    ):
        endpoint = await runs_module._do_get_otel_endpoint(_SessionFactory(session), principal)

    assert endpoint == "http://otel:4317"
    set_org.assert_awaited_once_with(session, _ORG_ID)
    set_user.assert_awaited_once_with(session, _ACCOUNT_ID, "runner")
    apply_scope.assert_awaited_once_with(session, principal)


def _python_sources() -> list[Path]:
    return sorted(path for path in _SRC_DIR.rglob("*.py") if "migrations" not in path.parts)


def _relative(path: Path) -> str:
    return path.relative_to(_SRC_DIR).as_posix()


def test_only_rls_module_carries_the_credential_scope_set_config_sql() -> None:
    offenders: list[str] = []
    pattern = re.compile(r"set_config\(\s*['\"]app\.credential_scope['\"]", re.IGNORECASE)
    for path in _python_sources():
        if pattern.search(path.read_text(encoding="utf-8")):
            rel = _relative(path)
            if rel != "db/rls.py":
                offenders.append(rel)

    assert not offenders, f"raw app.credential_scope writes outside db/rls.py: {offenders}"


def test_only_the_principal_binding_calls_the_credential_scope_setter() -> None:
    offenders: list[str] = []
    for path in _python_sources():
        rel = _relative(path)
        if rel == "auth/credential_scope.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases: set[str] = {"set_rls_credential_scope"}
        for import_node in ast.walk(tree):
            if isinstance(import_node, ast.ImportFrom) and import_node.module == "farna.db.rls":
                for alias in import_node.names:
                    if alias.name == "set_rls_credential_scope":
                        aliases.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (isinstance(func, ast.Name) and func.id in aliases) or (isinstance(func, ast.Attribute) and func.attr == "set_rls_credential_scope"):
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, f"set_rls_credential_scope called outside the principal binding: {offenders}"


def test_no_api_module_imports_the_raw_credential_scope_setter() -> None:
    offenders: list[str] = []
    for path in _python_sources():
        rel = _relative(path)
        if not rel.startswith("api/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "farna.db.rls" and any(alias.name == "set_rls_credential_scope" for alias in node.names):
                offenders.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.ImportFrom) and node.module == "farna.db" and any(alias.name == "rls" for alias in node.names):
                offenders.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.Import) and any(alias.name == "farna.db.rls" for alias in node.names):
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, f"api module imports the raw credential-scope setter: {offenders}"


def test_any_credential_markers_remain_defined_in_the_dependency_modules() -> None:
    paths = [*(_SRC_DIR / relative for relative in ("auth/dependencies.py", "api/dependencies.py")), *sorted((_SRC_DIR / "api" / "routes").glob("*.py"))]
    source = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    missing = sorted(marker for marker in _ANY_CREDENTIAL_AUTH_MARKERS if f"def {marker}" not in source and f"{marker} =" not in source)
    assert not missing, f"any-credential markers missing from dependencies: {missing}"


def test_every_request_path_run_reader_binds_user_context_and_credential_scope() -> None:
    modules = _module_sources()
    defs, class_methods = _function_defs(modules)
    roots = _reader_roots(modules)
    run_functions, edges = _run_reading_functions(modules, defs, class_methods, roots)
    readers = _discovered_run_readers(roots, run_functions)
    forwarders = set(_patch_surface_forward_edges(modules, defs))
    providers = _transaction_providers(defs)

    discovered_modules = {reader.module for reader in readers}
    missing = sorted(_REQUIRED_DISCOVERY_MODULES - discovered_modules)
    assert not missing, f"run-reader discovery missed expected modules: {missing}"

    offenders: list[str] = []
    for reader in readers:
        handler = defs[(reader.module, reader.handler)]
        transactions = _local_transaction_functions(
            handler,
            reader.module,
            defs,
            edges,
            run_functions=run_functions,
            providers=providers,
            forwarders=forwarders,
        )
        if not transactions:
            if not _uses_system_db_session(handler, reader.module, modules):
                offenders.append(f"{reader.module}.{reader.handler}: discovered reader yielded zero checked transactions")
            continue
        for key, transaction in transactions:
            for names in _transaction_context_blocks(transaction):
                if _is_system_context(names):
                    continue
                if "set_rls_user_context" not in names:
                    offenders.append(f"{reader.module}.{key[1]} (via {reader.handler}): missing direct set_rls_user_context")
                if "apply_principal_credential_scope" not in names:
                    offenders.append(f"{reader.module}.{key[1]} (via {reader.handler}): missing direct apply_principal_credential_scope")

    assert not offenders, f"run-reader transactions missing unconditional principal context: {offenders}"


def test_every_any_credential_route_transaction_binds_credential_scope() -> None:
    modules = _module_sources()
    defs, class_methods = _function_defs(modules)
    forwards = _patch_surface_forward_edges(modules, defs)
    roots: set[tuple[str, str]] = set()
    for module, (tree, _path, _is_package) in modules.items():
        if not (module.startswith(("farna.api.routes.", "farna.api.mcp_tools.")) or module == "farna.api.mcp_server"):
            continue
        source = modules[module][1].read_text(encoding="utf-8").splitlines()
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if module != "farna.api.routes." and not module.startswith("farna.api.routes.") and _is_mcp_entrypoint(node):
                roots.add((module, node.name))
                continue
            segment = "\n".join(source[node.lineno - 1 : node.end_lineno])
            if any(marker in segment for marker in _ANY_CREDENTIAL_AUTH_MARKERS):
                roots.add((module, node.name))
    seen: set[tuple[str, str]] = set()
    stack = list(roots)
    while stack:
        key = stack.pop()
        if key in seen or key not in defs:
            continue
        seen.add(key)
        tree, _path, is_package = modules[key[0]]
        aliases = _module_import_aliases(tree, key[0], is_package)
        targets = _function_edge_targets(defs[key], key[0], aliases, defs, class_methods) | forwards.get(key, set())
        for target in targets:
            if target in defs and target not in seen:
                stack.append(target)
    offenders: list[str] = []
    checked: list[str] = []
    excluded_modules = ("farna.auth.", "farna.core.audit", "farna.core.dispatch", "farna.core.secret_use", "farna.db.")
    excluded_functions = {
        ("farna.core.agent_version_service", "_append_agent_exported_event"),
        ("farna.core.library_service", "_scoped_execute"),
        ("farna.core.run_outputs_dualwrite", "_emit_error_event"),
    }
    for module, name in sorted(seen):
        if module.startswith(excluded_modules) or (module, name) in excluded_functions:
            continue
        names = set(_call_names(defs[(module, name)]))
        if "set_rls_org" not in names:
            continue
        if "apply_background_grant" in names:
            continue
        if "begin" not in names:
            continue
        checked.append(f"{module}.{name}")
        if "apply_principal_credential_scope" not in names:
            offenders.append(f"{module}.{name}")
    assert checked, "credential-scope sweep checked zero transactions"
    assert not offenders, f"any-credential route transactions missing credential scope: {offenders}"


def test_mcp_session_binds_both_contexts_before_yielding() -> None:
    tree = ast.parse((_SRC_DIR / "api" / "mcp_server.py").read_text(encoding="utf-8"))
    session_fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_session")
    names = _call_names(session_fn)
    assert "set_rls_org" in names
    assert "set_rls_user_context" in names
    assert "apply_principal_credential_scope" in names
    yield_line = min(node.lineno for node in ast.walk(session_fn) if isinstance(node, ast.Yield))
    context_lines = [node.lineno for node in ast.walk(session_fn) if isinstance(node, ast.Call) and _call_name(node) in {"set_rls_user_context", "apply_principal_credential_scope"}]
    assert max(context_lines) < yield_line


async def test_mcp_session_applies_org_scoped_api_key_credential_scope() -> None:
    from farna.api import mcp_server as ms

    session = MagicMock()
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    factory = MagicMock()
    factory.return_value = session_cm

    tokens = [
        ms._ctx_org_id.set(_ORG_ID),
        ms._ctx_user_id.set(_ACCOUNT_ID),
        ms._ctx_role.set("runner"),
        ms._ctx_auth_type.set("api_key"),
        ms._ctx_key_scope.set("org"),
        ms._ctx_team_id.set(None),
    ]
    try:
        with (
            patch.object(ms, "_get_session_factory", return_value=factory),
            patch.object(ms, "set_rls_org", new=AsyncMock()),
            patch.object(ms, "set_rls_user_context", new=AsyncMock()),
            patch.object(ms, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
            patch("farna.composition_root.binding_validation.drain_pending_capability_refusal_audits", new=AsyncMock()),
        ):
            async with ms._session(_ORG_ID) as yielded:
                assert yielded is session
    finally:
        for var, token in zip(
            (
                ms._ctx_org_id,
                ms._ctx_user_id,
                ms._ctx_role,
                ms._ctx_auth_type,
                ms._ctx_key_scope,
                ms._ctx_team_id,
            ),
            tokens,
            strict=True,
        ):
            var.reset(token)

    principal = apply_scope.await_args.args[1]
    assert apply_scope.await_args.args[0] is session
    assert principal.via_api_key is True
    assert principal.key_scope == "org"
    assert principal.team_id is None
    assert principal.organisation_id == _ORG_ID


def test_every_runs_request_path_transaction_binds_both_contexts() -> None:
    tree = ast.parse((_SRC_DIR / "api" / "routes" / "runs.py").read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        names = _call_names(node)
        if "set_rls_org" not in names:
            continue
        if "set_rls_user_context" not in names:
            offenders.append(f"runs.py:{node.lineno} {node.name} missing set_rls_user_context")
        if "apply_principal_credential_scope" not in names:
            offenders.append(f"runs.py:{node.lineno} {node.name} missing apply_principal_credential_scope")

    assert not offenders, f"runs.py request-path transaction(s) missing context: {offenders}"


def test_credential_scope_calls_pass_the_resolved_principal_not_client_input() -> None:
    allowed_names = {"principal", "current_user", "user", "_principal", "_current_user"}
    offenders: list[str] = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _call_name(node) != "apply_principal_credential_scope":
                continue
            if len(node.args) != 2 or not isinstance(node.args[1], ast.Name) or node.args[1].id not in allowed_names:
                offenders.append(f"{_relative(path)}:{node.lineno}")

    assert not offenders, f"credential-scope call not threaded a resolved principal: {offenders}"


_TRANSACTION_CONTEXT_CALLS = frozenset({"set_rls_org", "apply_background_grant", "set_rls_execution_context", "set_rls_user_context", "apply_principal_credential_scope"})
_SYSTEM_CONTEXT_CALLS = frozenset({"apply_background_grant", "set_rls_execution_context"})
_PRINCIPAL_CONTEXT_CALLS = frozenset({"set_rls_user_context", "apply_principal_credential_scope"})
_PRINCIPAL_GUARD_MARKER = "__principal_guard__"


def _awaited_statement_call(statement: ast.stmt) -> str | None:
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Await):
        return None
    call = statement.value.value
    if not isinstance(call, ast.Call):
        return None
    return _call_name(call)


def _is_optional_principal_guard(statement: ast.If) -> bool:
    test = statement.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id in {"principal", "current_user", "user", "org_id"}
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.IsNot)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _is_execution_context_guard(statement: ast.If) -> bool:
    return isinstance(statement.test, ast.Name) and statement.test.id == "execution_context"


def _is_system_context(names: set[str]) -> bool:
    return bool(names & _SYSTEM_CONTEXT_CALLS) and not (names & (_PRINCIPAL_CONTEXT_CALLS | {_PRINCIPAL_GUARD_MARKER}))


def _context_calls_in_statements(statements: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for statement in statements:
        name = _awaited_statement_call(statement)
        if name in _TRANSACTION_CONTEXT_CALLS:
            names.add(name)
        if isinstance(statement, ast.If) and _is_optional_principal_guard(statement):
            names.add(_PRINCIPAL_GUARD_MARKER)
            names.update(_context_calls_in_statements(statement.body))
        elif isinstance(statement, ast.If) and _is_execution_context_guard(statement):
            names.update(_context_calls_in_statements(statement.body))
            names.update(_context_calls_in_statements(statement.orelse))
        if isinstance(statement, ast.Try):
            names.update(_context_calls_in_statements(statement.body))
    return names


def _transaction_context_blocks(transaction: ast.FunctionDef | ast.AsyncFunctionDef) -> list[set[str]]:
    blocks: list[set[str]] = []
    for node in ast.walk(transaction):
        if isinstance(node, ast.AsyncWith):
            names = _context_calls_in_statements(node.body)
            if names & {"set_rls_org", "apply_background_grant"}:
                blocks.append(names)
    if blocks:
        return blocks
    return [_context_calls_in_statements(transaction.body)]


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _call_names(node: ast.AST) -> list[str]:
    return [name for call in ast.walk(node) if isinstance(call, ast.Call) if (name := _call_name(call)) is not None]


@dataclass(frozen=True)
class _DiscoveredReader:
    module: str
    handler: str
    line: int


@cache
def _parsed_tree(path: str) -> ast.Module:
    return ast.parse(Path(path).read_text(encoding="utf-8"))


def _module_sources() -> dict[str, tuple[ast.Module, Path, bool]]:
    modules: dict[str, tuple[ast.Module, Path, bool]] = {}
    for path in _python_sources():
        relative = path.relative_to(_SRC_DIR).as_posix()
        if not relative.startswith("api/") and not _GRAPH_SOURCE_RE.search(path.read_text(encoding="utf-8")):
            continue
        tree = _parsed_tree(str(path))
        rel_parts = list(path.relative_to(_SRC_DIR).with_suffix("").parts)
        is_package = rel_parts[-1] == "__init__"
        if is_package:
            rel_parts = rel_parts[:-1]
        module = ".".join(["farna", *rel_parts]) if rel_parts else "farna"
        modules[module] = (tree, path, is_package)
    return modules


def _resolve_import_from(module: str, is_package: bool, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    package = module if is_package else module.rsplit(".", 1)[0]
    package_parts = package.split(".")
    keep = len(package_parts) - node.level + 1
    base = ".".join(package_parts[:keep])
    if node.module is None:
        return base
    return f"{base}.{node.module}"


@cache
def _module_import_aliases(tree: ast.Module, module: str, is_package: bool) -> dict[str, tuple[str, str | None]]:
    aliases: dict[str, tuple[str, str | None]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            target = _resolve_import_from(module, is_package, node)
            for alias in node.names:
                if alias.name == "*":
                    continue
                aliases[alias.asname or alias.name] = (target, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is None:
                    continue
                aliases[alias.asname] = (alias.name, None)
    return aliases


def _function_defs(
    modules: dict[str, tuple[ast.Module, Path, bool]],
) -> tuple[
    dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef],
    dict[tuple[str, str], set[str]],
]:
    defs: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef] = {}
    class_methods: dict[tuple[str, str], set[str]] = {}
    for module, (tree, _path, _is_package) in modules.items():
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                defs[(module, node.name)] = node
            elif isinstance(node, ast.ClassDef):
                methods = {child.name for child in node.body if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)}
                class_methods[(module, node.name)] = methods
                for child in node.body:
                    if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                        defs[(module, child.name)] = child
    return defs, class_methods


def _direct_run_reference(node: ast.AST, aliases: dict[str, tuple[str, str | None]]) -> bool:
    model_aliases = {name for name, (target, imported) in aliases.items() if target in _RUN_MODEL_MODULES and imported in _RUN_MODELS}
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and (child.id in _RUN_MODELS or child.id in model_aliases):
            return True
        if isinstance(child, ast.Attribute) and child.attr in _RUN_MODELS:
            return True
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and (child.value in _RUN_TABLE_LITERALS or _RUN_TABLE_SQL_RE.search(child.value)):
            return True
    return False


def _resolve_symbol(
    func: ast.expr,
    module: str,
    aliases: dict[str, tuple[str, str | None]],
) -> tuple[str, str] | None:
    if isinstance(func, ast.Name):
        alias = aliases.get(func.id)
        if alias is not None and alias[1] is not None:
            return (alias[0], alias[1])
        return (module, func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        alias = aliases.get(func.value.id)
        if alias is not None:
            return (alias[0], func.attr)
    return None


def _local_instance_types(
    node: ast.AST,
    module: str,
    aliases: dict[str, tuple[str, str | None]],
    class_methods: dict[tuple[str, str], set[str]],
) -> dict[str, tuple[str, str]]:
    instances: dict[str, tuple[str, str]] = {}
    for child in ast.walk(node):
        if not isinstance(child, ast.Assign) or not isinstance(child.value, ast.Call):
            continue
        symbol = _resolve_symbol(child.value.func, module, aliases)
        if symbol is None or symbol not in class_methods:
            continue
        for target in child.targets:
            if isinstance(target, ast.Name):
                instances[target.id] = symbol
    return instances


def _resolve_call_target(
    call: ast.Call,
    module: str,
    aliases: dict[str, tuple[str, str | None]],
    defs: dict[tuple[str, str], ast.AST],
    class_methods: dict[tuple[str, str], set[str]],
    instances: dict[str, tuple[str, str]],
) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Name):
        if (module, func.id) in defs:
            return (module, func.id)
        alias = aliases.get(func.id)
        if alias is not None:
            target_module, target_name = alias
            if target_name is not None and (target_module, target_name) in defs:
                return (target_module, target_name)
        return None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        value_name = func.value.id
        if value_name == "self":
            module_class = next(
                (cls for (mod, cls), methods in class_methods.items() if mod == module and func.attr in methods),
                None,
            )
            if module_class is not None and (module, func.attr) in defs:
                return (module, func.attr)
        if value_name in instances:
            cls_module, cls_name = instances[value_name]
            if func.attr in class_methods.get((cls_module, cls_name), set()) and (cls_module, func.attr) in defs:
                return (cls_module, func.attr)
        if (module, func.attr) in defs:
            return (module, func.attr)
        alias = aliases.get(func.value.id)
        if alias is None:
            return None
        target_module, target_name = alias
        if target_name is None and (target_module, func.attr) in defs:
            return (target_module, func.attr)
    return None


def _function_edge_targets(
    node: ast.AST,
    module: str,
    aliases: dict[str, tuple[str, str | None]],
    defs: dict[tuple[str, str], ast.AST],
    class_methods: dict[tuple[str, str], set[str]],
) -> set[tuple[str, str]]:
    targets: set[tuple[str, str]] = set()
    instances = _local_instance_types(node, module, aliases, class_methods)
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            target = _resolve_call_target(child, module, aliases, defs, class_methods, instances)
            if target is not None:
                targets.add(target)
        elif isinstance(child, ast.Name):
            if (module, child.id) in defs:
                targets.add((module, child.id))
            alias = aliases.get(child.id)
            if alias is not None:
                target_module, target_name = alias
                if target_name is not None and (target_module, target_name) in defs:
                    targets.add((target_module, target_name))
    return targets


def _is_route_handler(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute) and decorator.func.attr in _ROUTE_METHODS for decorator in node.decorator_list)


def _is_mcp_entrypoint(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute) and decorator.func.attr in {"tool", "resource", "prompt"} for decorator in node.decorator_list)


def _reader_roots(modules: dict[str, tuple[ast.Module, Path, bool]]) -> set[tuple[str, str]]:
    roots: set[tuple[str, str]] = set()
    for module, (tree, _path, _is_package) in modules.items():
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            is_route = module.startswith("farna.api.routes.") and _is_route_handler(node)
            is_mcp = (module == "farna.api.mcp_server" or module.startswith("farna.api.mcp_tools.")) and _is_mcp_entrypoint(node)
            if is_route or is_mcp:
                roots.add((module, node.name))
    return roots


def _patch_surface_forward_edges(
    modules: dict[str, tuple[ast.Module, Path, bool]],
    defs: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef],
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    patch_module = "farna.api.mcp_tools._patch_surface"
    if patch_module not in modules or "farna.api.mcp_server" not in modules:
        return {}
    mcp_tree, _mcp_path, mcp_is_package = modules["farna.api.mcp_server"]
    mcp_aliases = _module_import_aliases(mcp_tree, "farna.api.mcp_server", mcp_is_package)
    forwards: dict[tuple[str, str], set[tuple[str, str]]] = {}
    tree = modules[patch_module][0]
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name == "_resolve":
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call) or not isinstance(child.func, ast.Name) or child.func.id != "_resolve":
                continue
            if len(child.args) != 1 or not isinstance(child.args[0], ast.Constant) or not isinstance(child.args[0].value, str):
                continue
            name = child.args[0].value
            alias = mcp_aliases.get(name)
            target: tuple[str, str] | None = None
            if alias is not None and alias[1] is not None and (alias[0], alias[1]) in defs:
                target = (alias[0], alias[1])
            elif ("farna.api.mcp_server", name) in defs:
                target = ("farna.api.mcp_server", name)
            if target is not None:
                forwards.setdefault((patch_module, node.name), set()).add(target)
            break
    return forwards


def _run_reading_functions(
    modules: dict[str, tuple[ast.Module, Path, bool]],
    defs: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef],
    class_methods: dict[tuple[str, str], set[str]],
    roots: set[tuple[str, str]],
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], set[tuple[str, str]]]]:
    def aliases_for(module: str) -> dict[str, tuple[str, str | None]]:
        tree, _path, is_package = modules[module]
        return _module_import_aliases(tree, module, is_package)

    forwards = _patch_surface_forward_edges(modules, defs)
    edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    run_functions: set[tuple[str, str]] = set()
    visited: set[tuple[str, str]] = set(roots)
    stack = list(roots)
    while stack:
        key = stack.pop()
        node = defs.get(key)
        if node is None:
            continue
        aliases = aliases_for(key[0])
        if _direct_run_reference(node, aliases):
            run_functions.add(key)
        targets = _function_edge_targets(node, key[0], aliases, defs, class_methods)
        targets |= forwards.get(key, set())
        edges[key] = targets
        for target in targets:
            if target in defs and target not in visited:
                visited.add(target)
                stack.append(target)
    changed = True
    while changed:
        changed = False
        for key in visited:
            if key in run_functions:
                continue
            if edges.get(key, set()) & run_functions:
                run_functions.add(key)
                changed = True
    return run_functions, edges


def _discovered_run_readers(
    roots: set[tuple[str, str]],
    run_functions: set[tuple[str, str]],
) -> list[_DiscoveredReader]:
    readers: list[_DiscoveredReader] = []
    for module, name in roots:
        if (module, name) in run_functions:
            readers.append(_DiscoveredReader(module=module, handler=name, line=0))
    return sorted(readers, key=lambda reader: (reader.module, reader.handler))


def _is_asynccontextmanager(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name) and decorator.id == "asynccontextmanager":
            return True
        if isinstance(decorator, ast.Attribute) and decorator.attr == "asynccontextmanager":
            return True
    return False


def _transaction_providers(
    defs: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef],
) -> set[tuple[str, str]]:
    providers: set[tuple[str, str]] = set()
    for key, node in defs.items():
        if _is_asynccontextmanager(node) and set(_call_names(node)) & {"set_rls_org", "apply_background_grant"}:
            providers.add(key)
    return providers


def _uses_system_db_session(
    handler: ast.FunctionDef | ast.AsyncFunctionDef,
    module: str,
    modules: dict[str, tuple[ast.Module, Path, bool]],
) -> bool:
    tree, _path, is_package = modules[module]
    aliases = _module_import_aliases(tree, module, is_package)
    for node in ast.walk(handler):
        if not isinstance(node, ast.Call) or _call_name(node) != "Depends" or len(node.args) != 1:
            continue
        dependency = node.args[0]
        if not isinstance(dependency, ast.Name):
            continue
        if dependency.id == "get_system_db_session":
            return True
        if aliases.get(dependency.id) == ("farna.api.dependencies", "get_system_db_session"):
            return True
    return False


def _follow_edge(
    source: tuple[str, str],
    target: tuple[str, str],
    reader_module: str,
    run_functions: set[tuple[str, str]],
    providers: set[tuple[str, str]],
    forwarders: set[tuple[str, str]],
) -> bool:
    if source in forwarders or target in forwarders:
        return True
    if target[0] == reader_module:
        return True
    return target in run_functions or target in providers


def _local_transaction_functions(
    handler: ast.FunctionDef | ast.AsyncFunctionDef,
    module: str,
    defs: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef],
    edges: dict[tuple[str, str], set[tuple[str, str]]],
    *,
    run_functions: set[tuple[str, str]],
    providers: set[tuple[str, str]],
    forwarders: set[tuple[str, str]],
) -> list[tuple[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef]]:
    transactions: list[tuple[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef]] = []
    seen: set[tuple[str, str]] = set()
    stack: list[tuple[str, str]] = [(module, handler.name)]
    while stack:
        key = stack.pop()
        if key in seen:
            continue
        seen.add(key)
        node = handler if key == (module, handler.name) else defs[key]
        if set(_call_names(node)) & {"set_rls_org", "apply_background_grant"}:
            transactions.append((key, node))
        for target in edges.get(key, set()):
            if target in defs and target not in seen and _follow_edge(key, target, module, run_functions, providers, forwarders):
                stack.append(target)
    return transactions


def test_credential_scope_guc_is_the_documented_name() -> None:
    assert CREDENTIAL_SCOPE_GUC == "app.credential_scope"
    assert CREDENTIAL_SCOPE_ORG == "org"
