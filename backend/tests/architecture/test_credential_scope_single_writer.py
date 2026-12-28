"""ADR 070 §5: the credential-scope GUC has ONE writer and no client input.

``app.credential_scope = 'org'`` is the org-scoped-credential arm. It is
transaction-local, cleared at pool checkout, derived ONLY from the server-side
principal binding, and reserved to an org-scoped API key with no team. A value a
client could influence would be an authority grant, so these source-level checks
pin the structure that makes that impossible:

1. the literal ``app.credential_scope`` appears as a string constant only in
   ``db/rls.py`` (no other module stores or interpolates the GUC name);
2. the only function that issues the ``set_config`` write for it is
   ``rls.set_rls_credential_scope`` and the write is ``is_local=true``;
3. the low-level setter is called only from
   ``auth.dependencies.set_rls_credential_scope_for_principal``;
4. the derivation function reads only the principal's server-stamped fields
   (``via_api_key``, ``key_scope``, ``team_id``) and takes no other input;
5. every call site of the principal helper passes a resolved principal name and
   never request/body data.
"""

from __future__ import annotations

import ast
import os
from functools import lru_cache
from pathlib import Path

from tests.unit._source_scan import iter_source_text

# The app import builds the database engine at import time; keep this file
# runnable standalone like the other app-importing architecture tests.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "farna"

#: The credential-scope GUC name — must be a string constant only in db/rls.py.
_CREDENTIAL_SCOPE_GUC = "app.credential_scope"

#: Server-stamped principal fields the derivation may read (ADR 070 §5).
_ALLOWED_PRINCIPAL_FIELDS = frozenset({"via_api_key", "key_scope", "team_id"})

#: Local variable names that hold a resolved server-side principal.
_ALLOWED_PRINCIPAL_NAMES = frozenset({"principal", "current_user", "user"})

#: Request-derived names that must never appear as a credential-scope argument.
_CLIENT_INPUT_NAMES = frozenset({"request", "req", "body", "payload"})


@lru_cache(maxsize=1)
def _python_files() -> tuple[tuple[str, str, ast.Module], ...]:
    out: list[tuple[str, str, ast.Module]] = []
    for path, source in iter_source_text(SRC_ROOT):
        rel = path.relative_to(SRC_ROOT).as_posix()
        out.append((rel, source, ast.parse(source, filename=rel)))
    return tuple(out)


def _docstring_constant_ids(tree: ast.Module) -> set[int]:
    """The id() of every docstring Constant node (excluded from literal scans)."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if not body:
                continue
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _enclosing_function(tree: ast.Module, lineno: int) -> str:
    """The name of the innermost function containing *lineno* (or ``<module>``)."""
    best: tuple[int, int, str] | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno <= lineno <= node.end_lineno:
            span = node.end_lineno - node.lineno
            if best is None or span < best[0]:
                best = (span, node.lineno, node.name)
    return best[2] if best is not None else "<module>"


def _calls_to(tree: ast.Module, name: str) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name]


def _function_def(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def test_credential_scope_guc_literal_appears_only_in_db_rls() -> None:
    """No module outside ``db/rls.py`` stores the credential-scope GUC name."""
    offenders: list[str] = []
    occurrences = 0
    for rel, _source, tree in _python_files():
        docstrings = _docstring_constant_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docstrings:
                continue
            if node.value == _CREDENTIAL_SCOPE_GUC:
                occurrences += 1
                if rel != "db/rls.py":
                    offenders.append(f"{rel}:{node.lineno}")

    assert occurrences > 0, "the credential-scope GUC constant was not found anywhere — the scan is broken"
    assert not offenders, "the credential-scope GUC name is written outside db/rls.py:\n" + "\n".join(offenders)


def test_no_module_inlines_set_config_for_the_credential_scope() -> None:
    """No module embeds a raw ``set_config`` statement naming the GUC."""
    offenders: list[str] = []
    for rel, _source, tree in _python_files():
        docstrings = _docstring_constant_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docstrings:
                continue
            lowered = node.value.lower()
            if "set_config" in lowered and "credential_scope" in lowered:
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, "a module embeds a set_config for app.credential_scope:\n" + "\n".join(offenders)


def test_the_single_setter_is_transaction_local() -> None:
    """``rls.set_rls_credential_scope`` is the ONE writer and it is is_local=true."""
    files = {rel: (source, tree) for rel, source, tree in _python_files()}
    _source, tree = files["db/rls.py"]
    fn = _function_def(tree, "set_rls_credential_scope")
    assert fn is not None, "rls.set_rls_credential_scope is missing"

    set_config_sql: list[str] = []
    binds_guc_name = False
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        callee = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if callee == "text" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                set_config_sql.append(first.value)
        if callee == "execute" and len(node.args) >= 2 and isinstance(node.args[1], ast.Dict):
            for key, value in zip(node.args[1].keys, node.args[1].values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "name" and isinstance(value, ast.Name) and value.id == "CREDENTIAL_SCOPE_GUC":
                    binds_guc_name = True

    assert "SELECT set_config(:name, :scope, true)" in set_config_sql, "the credential-scope write must be set_config(..., true)"
    assert binds_guc_name, "the setter must bind the credential-scope GUC constant"


def test_the_api_key_binding_takes_team_id_from_the_key_row() -> None:
    """``_bind_api_key_principal`` sources ``team_id`` from the validated key row only."""
    files = {rel: (source, tree) for rel, source, tree in _python_files()}
    _source, tree = files["auth/dependencies.py"]
    fn = _function_def(tree, "_bind_api_key_principal")
    assert fn is not None, "_bind_api_key_principal is missing"

    team_id_sources: list[ast.expr] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "TenantPrincipal":
            for kw in node.keywords:
                if kw.arg == "team_id":
                    team_id_sources.append(kw.value)

    assert len(team_id_sources) == 1, "expected exactly one team_id= binding on the API-key principal"
    source_expr = team_id_sources[0]
    assert isinstance(source_expr, ast.Call)
    assert isinstance(source_expr.func, ast.Name)
    assert source_expr.func.id == "getattr"
    assert isinstance(source_expr.args[0], ast.Name)
    assert source_expr.args[0].id == "key"
    assert isinstance(source_expr.args[1], ast.Constant)
    assert source_expr.args[1].value == "team_id"
    names = {node.id for node in ast.walk(source_expr) if isinstance(node, ast.Name)}
    assert not (names & _CLIENT_INPUT_NAMES), "team_id is sourced from client input"


def test_the_low_level_setter_is_called_only_from_auth_dependencies() -> None:
    """Only ``auth.dependencies.set_rls_credential_scope_for_principal`` calls the setter."""
    callers: set[tuple[str, str]] = set()
    for rel, _source, tree in _python_files():
        for call in _calls_to(tree, "set_rls_credential_scope"):
            callers.add((rel, _enclosing_function(tree, call.lineno)))

    assert callers == {("auth/dependencies.py", "set_rls_credential_scope_for_principal")}, "set_rls_credential_scope must be called only by auth.dependencies.set_rls_credential_scope_for_principal; found: " + repr(sorted(callers))


def test_derivation_reads_only_server_stamped_principal_fields() -> None:
    """``credential_scope_for_principal`` reads only the principal's trusted fields."""
    files = {rel: (source, tree) for rel, source, tree in _python_files()}
    _source, tree = files["auth/dependencies.py"]
    fn = _function_def(tree, "credential_scope_for_principal")
    assert fn is not None, "credential_scope_for_principal is missing"

    args = fn.args
    declared = [a.arg for a in args.posonlyargs] + [a.arg for a in args.args] + [a.arg for a in args.kwonlyargs]
    assert declared == ["principal"], "the derivation must take only the resolved principal"

    observed: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "principal":
            observed.add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "principal" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
            observed.add(node.args[1].value)

    assert observed, "the derivation did not read any principal field — the scan is broken"
    assert observed <= _ALLOWED_PRINCIPAL_FIELDS, "the derivation reads a non-principal field: " + repr(sorted(observed - _ALLOWED_PRINCIPAL_FIELDS))


def test_every_principal_helper_call_passes_a_resolved_principal() -> None:
    """Every call site passes a resolved principal, never request/body data."""
    offenders: list[str] = []
    calls_seen = 0
    for rel, _source, tree in _python_files():
        for call in _calls_to(tree, "set_rls_credential_scope_for_principal"):
            calls_seen += 1
            if call.keywords:
                offenders.append(f"{rel}:{call.lineno} passes keyword arguments")
                continue
            if len(call.args) < 2:
                offenders.append(f"{rel}:{call.lineno} is missing the principal argument")
                continue
            principal_arg = call.args[1]
            is_named_principal = isinstance(principal_arg, ast.Name) and principal_arg.id in _ALLOWED_PRINCIPAL_NAMES
            if not is_named_principal:
                offenders.append(f"{rel}:{call.lineno} passes {ast.dump(principal_arg)}")
            names = {node.id for node in ast.walk(principal_arg) if isinstance(node, ast.Name)}
            if names & _CLIENT_INPUT_NAMES:
                offenders.append(f"{rel}:{call.lineno} references client input")

    assert calls_seen > 0, "no set_rls_credential_scope_for_principal call site was found — the scan is broken"
    assert not offenders, "a credential-scope helper call does not pass a resolved principal:\n" + "\n".join(offenders)


def _org_only_blocks(source: str, tree: ast.Module) -> list[tuple[str, int, bool]]:
    blocks: list[tuple[str, int, bool]] = []
    lines = source.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        context_exprs = " ".join(ast.get_source_segment(source, item.context_expr) or "" for item in node.items)
        if "begin()" not in context_exprs:
            continue
        segment = "\n".join(lines[node.lineno - 1 : node.end_lineno])
        if "set_rls_org(" not in segment or "set_rls_user_context(" in segment:
            continue
        enclosing = _enclosing_function(tree, node.lineno)
        has_scope = "set_rls_credential_scope_for_principal(" in segment
        blocks.append((enclosing, node.lineno, has_scope))
    return blocks


def _same_module_reachable(tree: ast.Module, entry: str) -> set[str]:
    funcs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, []).append(node)
    if entry not in funcs:
        return set()
    seen: set[str] = set()
    pending = [entry]
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for fn in funcs.get(name, []):
            for child in ast.walk(fn):
                if not isinstance(child, ast.Call):
                    continue
                callee = child.func
                if isinstance(callee, ast.Name) and callee.id in funcs:
                    pending.append(callee.id)
                elif isinstance(callee, ast.Attribute) and callee.attr in funcs:
                    pending.append(callee.attr)
    return seen


def test_any_credential_org_only_transactions_set_the_credential_scope() -> None:
    """Every API-key-reachable org-only transaction threads the credential scope.

    A route that accepts an ``mk_`` API key (``any_credential``) can be reached
    by an org-scoped key, so an org-only transaction on that request path must
    set ``app.credential_scope`` from the resolved principal. This pins the
    sweep against future regressions: a new org-only transaction on an
    any-credential route without the call fails here.

    Reachability follows same-module calls from the route endpoint, mirroring
    the other architecture censuses; a cross-module helper is outside this scan.
    """
    from farna.api.main import app
    from tests.unit.api.route_introspection import CREDENTIAL_ANY, get_all_apiroutes, get_credential_kind

    parsed: dict[str, tuple[str, ast.Module]] = {}
    for rel, source, tree in _python_files():
        parsed[rel] = (source, tree)

    violations: list[str] = []
    checked = 0
    for route in get_all_apiroutes(app):
        if get_credential_kind(route) != CREDENTIAL_ANY:
            continue
        module = route.endpoint.__module__
        if not module.startswith("farna."):
            continue
        rel = module.removeprefix("farna.").replace(".", "/") + ".py"
        if rel not in parsed:
            continue
        source, tree = parsed[rel]
        reachable = _same_module_reachable(tree, route.endpoint.__name__)
        for enclosing, lineno, has_scope in _org_only_blocks(source, tree):
            if enclosing not in reachable:
                continue
            checked += 1
            if not has_scope:
                violations.append(f"{rel}:{lineno} ({route.endpoint.__name__} -> {enclosing})")

    assert checked > 0, "no API-key-reachable org-only transaction was found — the census is broken"
    assert not violations, "API-key-reachable org-only transactions missing set_rls_credential_scope_for_principal:\n" + "\n".join(violations)
