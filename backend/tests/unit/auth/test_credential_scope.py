"""Unit tests for the ADR 070 §5 credential-scope binding (FAR-3668).

The credential-scope GUC (``app.credential_scope``) is INERT until the Phase 1B
policy flip, but its binding is a security boundary in its own right:

* only an org-scoped API key with no team gets the value ``'org'`` (the named
  team-blind-within-org arm); every other principal gets no value at all;
* the value is derived from the RESOLVED ``TenantPrincipal`` — never from
  request data, because request bodies carry a team field;
* the raw GUC write exists only in ``db/rls.py`` and only
  ``auth/dependencies.py`` calls the setter (the ``apply_principal_credential_scope``
  binding), so a route that bypasses the principal binding fails these tests.
"""

from __future__ import annotations

import ast
import inspect
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.dependencies import (
    apply_principal_credential_scope,
    credential_scope_for_principal,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.rls import CREDENTIAL_SCOPE_GUC, CREDENTIAL_SCOPE_ORG

_SRC_DIR = Path(__file__).resolve().parents[3] / "src" / "farna"
_SWEPT_REQUEST_MODULES = ("api/routes/runs.py", "api/routes/checks.py")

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
    return TenantPrincipal(**values)  # type: ignore[arg-type]


def _org_scoped_teamless_key(**overrides: object) -> TenantPrincipal:
    return _tenant_principal(via_api_key=True, key_scope="org", team_id=None, **overrides)


class TestCredentialScopeDerivation:
    """Only an org-scoped API key with no team gets the org credential arm."""

    def test_org_scoped_teamless_api_key_gets_the_org_arm(self) -> None:
        assert credential_scope_for_principal(_org_scoped_teamless_key()) == CREDENTIAL_SCOPE_ORG

    def test_browser_jwt_gets_no_credential_scope(self) -> None:
        """A JWT, even stamped with key_scope, never triggers the credential arm."""
        principal = _tenant_principal(via_api_key=False, key_scope="org")
        assert credential_scope_for_principal(principal) is None

    def test_user_scoped_api_key_gets_no_credential_scope(self) -> None:
        """A user-scoped key acts as its human owner and uses their membership."""
        principal = _tenant_principal(via_api_key=True, key_scope="user", team_id=None)
        assert credential_scope_for_principal(principal) is None

    def test_team_scoped_api_key_gets_no_credential_scope(self) -> None:
        """A team-scoped key keeps its team boundary — it must not become team-blind."""
        principal = _tenant_principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID)
        assert credential_scope_for_principal(principal) is None

    def test_legacy_key_without_a_scope_stamp_fails_closed(self) -> None:
        principal = _tenant_principal(via_api_key=True, key_scope=None, team_id=None)
        assert credential_scope_for_principal(principal) is None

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
        """A client-supplied value (team field or otherwise) has no input path.

        The function's whole signature is the principal, and its body reads
        only the principal's server-resolved credential fields. There is no
        request/body/payload/query parameter and no such name in its code.
        """
        signature = inspect.signature(credential_scope_for_principal)
        assert list(signature.parameters) == ["principal"]
        assert signature.parameters["principal"].default is inspect.Parameter.empty

        tree = ast.parse(inspect.getsource(credential_scope_for_principal))
        function = tree.body[0]
        assert isinstance(function, ast.FunctionDef)
        # Drop the leading docstring so prose about the request body cannot
        # affect the code check.
        body = function.body[1:] if function.body and isinstance(function.body[0], ast.Expr) and isinstance(function.body[0].value, ast.Constant) else function.body
        principal_attrs: set[str] = set()
        loaded_names: set[str] = set()
        for statement in body:
            for node in ast.walk(statement):
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "principal":
                    principal_attrs.add(node.attr)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    loaded_names.add(node.id)
        assert principal_attrs <= {"via_api_key", "organisation_id", "key_scope", "team_id"}
        assert not (loaded_names & {"request", "body", "payload", "query", "headers", "form", "args"})


class TestApplyPrincipalCredentialScope:
    """The route-facing binding issues the setter only when a scope applies."""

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
    """A swept runs.py transaction calls the principal-bound helper.

    ``_do_get_child_run_rollup`` is a request-path transaction that sets only
    the org context; with an org-scoped teamless API key it must bind the
    credential scope from the principal, and with a browser JWT it must not.
    """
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
        patch.object(runs_module, "get_child_run_rollup", new=AsyncMock(return_value={})),
        patch.object(runs_module, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
    ):
        await runs_module._do_get_child_run_rollup(_SessionFactory(session), principal, uuid.uuid4())

    set_org.assert_awaited_once_with(session, _ORG_ID)
    apply_scope.assert_awaited_once_with(session, principal)

    jwt_principal = _tenant_principal(via_api_key=False)
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()),
        patch.object(runs_module, "get_child_run_rollup", new=AsyncMock(return_value={})),
        patch("farna.db.rls.set_rls_credential_scope", new=AsyncMock()) as raw_setter,
    ):
        await runs_module._do_get_child_run_rollup(_SessionFactory(session), jwt_principal, uuid.uuid4())
    raw_setter.assert_not_awaited()


async def test_otel_endpoint_helper_threads_the_principal_and_returns_the_endpoint() -> None:
    """The org-only helper now takes the resolved principal and derives the scope."""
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
        patch.object(runs_module, "apply_principal_credential_scope", new=AsyncMock()) as apply_scope,
        patch.object(runs_module, "get_otel_config", new=AsyncMock(return_value={"otlp_endpoint": "http://otel:4317"})),
    ):
        endpoint = await runs_module._do_get_otel_endpoint(_SessionFactory(session), principal)

    assert endpoint == "http://otel:4317"
    set_org.assert_awaited_once_with(session, _ORG_ID)
    apply_scope.assert_awaited_once_with(session, principal)


def _python_sources() -> list[Path]:
    return sorted(path for path in _SRC_DIR.rglob("*.py") if "migrations" not in path.parts)


def _relative(path: Path) -> str:
    return path.relative_to(_SRC_DIR).as_posix()


def test_only_rls_module_carries_the_credential_scope_set_config_sql() -> None:
    """No other module may write the GUC with raw SQL (only db/rls.py defines it)."""
    offenders: list[str] = []
    pattern = re.compile(r"set_config\(\s*['\"]app\.credential_scope['\"]", re.IGNORECASE)
    for path in _python_sources():
        if pattern.search(path.read_text(encoding="utf-8")):
            rel = _relative(path)
            if rel != "db/rls.py":
                offenders.append(rel)

    assert not offenders, f"raw app.credential_scope writes outside db/rls.py: {offenders}"


def test_only_the_principal_binding_calls_the_credential_scope_setter() -> None:
    """``set_rls_credential_scope`` has ONE caller: auth/dependencies.py.

    A route that calls the raw setter itself has bypassed the principal
    binding (and could pass a client-influenced value); this guard fails.
    """
    offenders: list[str] = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name == "set_rls_credential_scope" and _relative(path) != "auth/dependencies.py":
                offenders.append(f"{_relative(path)}:{node.lineno}")

    assert not offenders, f"set_rls_credential_scope called outside the principal binding: {offenders}"


def test_no_api_module_imports_the_raw_credential_scope_setter() -> None:
    """The API layer wires the principal-bound helper, never the raw setter."""
    offenders: list[str] = []
    for path in _python_sources():
        rel = _relative(path)
        if not rel.startswith("api/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "farna.db.rls" and any(alias.name == "set_rls_credential_scope" for alias in node.names):
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, f"api module imports the raw credential-scope setter: {offenders}"


def test_every_swept_request_path_org_context_site_threads_the_principal() -> None:
    """Every set_rls_org in runs.py/checks.py also binds the credential scope.

    This is the structural sweep guard: a new request-path transaction that
    sets only the org context fails here until it threads its resolved
    principal into ``apply_principal_credential_scope``.
    """
    offenders: list[str] = []
    for rel in _SWEPT_REQUEST_MODULES:
        tree = ast.parse((_SRC_DIR / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [call for call in ast.walk(node) if isinstance(call, ast.Call)]
            names = [_call_name(call) for call in calls]
            if "set_rls_org" in names and "apply_principal_credential_scope" not in names:
                offenders.append(f"{rel}:{node.lineno} {node.name}")

    assert not offenders, f"request-path transaction(s) missing the credential-scope binding: {offenders}"


def test_credential_scope_calls_pass_the_resolved_principal_not_client_input() -> None:
    """Every ``apply_principal_credential_scope`` call passes a resolved principal.

    The second argument must be a plain variable (the resolved principal
    parameter in scope) — never a request/body/query expression or a literal,
    so client data cannot become the credential-scope input.
    """
    allowed_names = {"principal", "current_user", "user"}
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


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def test_credential_scope_guc_is_the_documented_name() -> None:
    assert CREDENTIAL_SCOPE_GUC == "app.credential_scope"
    assert CREDENTIAL_SCOPE_ORG == "org"
