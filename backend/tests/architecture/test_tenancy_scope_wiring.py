"""Architecture gate: the repository layer cannot escape the tenant boundary (FAR-3118).

This is the half of the tenancy sweep that keeps the guarantee true AFTER the
PR merges. The behavioural property tests in
``tests/unit/test_tenancy_sweep_property.py`` prove isolation over every
org-scoped model in the live registry; this module makes two ways of *skipping*
the tenant scope a CI failure on every pull request (no Docker required):

1. **A new org-scoped model that nobody declared.** Every mapped class carrying
   an ``organisation_id`` column must have a ``TableScope`` entry in
   ``farna.db.tenant_scope`` (ADR 070 §1). The integration gate
   ``tests/integration/test_tenant_scope_registry.py`` binds that registry to the
   live schema, but it only runs in the Docker lane; this no-DB assertion fails a
   new model on the ordinary PR lane, which is where the omission would otherwise
   be introduced.

2. **A new repository write path that forgets to stamp the organisation.** Every
   construction of an org-scoped model in ``db/crud`` / ``db/repositories`` must
   pass an organisation scope to the constructor, or assign
   ``organisation_id`` to the same variable it is bound to in the same function.
   The scope check is per-construction (a stamp on one variable does not vouch for
   a sibling construction) and the constructed class is resolved through imports,
   so an aliased import (``Run as R; R()``) or a module-qualified call
   (``models.Run()``) is inspected like a bare name. On Postgres a NULL/wrong org
   insert is rejected by the RLS ``WITH CHECK`` policy, but on the generic
   (test-only) backend ``_inject_tenant_filter`` does not cover INSERT, so an
   unstamped row is a genuine cross-org write there. Catching it statically is
   the durable fix.

Scope discovery is mechanical — the org-scoped model set is derived from
``Base.registry.mappers`` and the construction call sites from ``ast`` — so a new
model or a new write path is covered automatically. Nothing here searches for a
type or constant name by hand.

Not covered here (by design, see the ticket report): seeding modules
(``db/seed*.py``) and the ``core/`` writers construct org models too, but they are
not repository-layer query paths; their inserts run inside an org-scoped
transaction or a superuser maintenance connection.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from farna.db import tenant_scope
from tests.helpers.org_models import org_scoped_models

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_SRC_DIR = _BACKEND_DIR / "src" / "farna"
_REPOSITORY_DIRS = (_SRC_DIR / "db" / "crud", _SRC_DIR / "db" / "repositories")


def _org_scoped_model_names() -> dict[str, str]:
    """Map ``ClassName -> __tablename__`` for every org-scoped mapped model.

    Delegates the enumeration to the shared helper so this gate and the
    behavioural sweep in ``tests/unit/test_tenancy_sweep_property.py`` recognise
    the org-scoped set identically and cannot drift.
    """
    return {cls.__name__: cls.__tablename__ for cls in org_scoped_models()}


_ORG_MODELS = _org_scoped_model_names()


# ---------------------------------------------------------------------------
# 1. Every org-scoped model declares a tenant scope (ADR 070 §1)
# ---------------------------------------------------------------------------


def test_org_model_enumeration_is_not_vacuous() -> None:
    """The enumeration must find real models, or every gate below passes vacuously."""
    assert _ORG_MODELS, "no org-scoped models found — Base.registry or the column probe is broken"


def test_enumeration_includes_known_org_scoped_models() -> None:
    """Positive controls: representative models must be in the enumerated set.

    Guards against a broad ``__abstract__`` skip (the FAR-1025 vacuous-gate
    regression) silently dropping concrete OrgScoped subclasses.
    """
    for name in ("Pipeline", "Run", "OrgDailyRunCount", "Evidence", "AuditEvent", "Team"):
        assert name in _ORG_MODELS, f"{name} (an org-scoped model) was not enumerated — the gate may be vacuous"


def test_every_org_scoped_model_declares_a_tenant_scope() -> None:
    """A new org-scoped model with no ``tenant_scope`` entry fails this gate.

    This is the model-registry half of "a new repository path that skips the
    tenant scope fails CI": the table cannot be queried through the repository
    layer without first being declared (and, in the integration lane, backed by a
    real RLS policy). Undeclared models are listed so the fix is obvious.
    """
    declared = tenant_scope.all_tables()
    undeclared = sorted({table for table in _ORG_MODELS.values() if table not in declared})
    assert not undeclared, f"{len(undeclared)} org-scoped model table(s) carry no tenant-scope declaration: {undeclared}. Add one TableScope per table to farna/db/tenant_scope.py (ADR 070 §1: default 'team'; 'org_global' needs a written justification)."


# ---------------------------------------------------------------------------
# 2. Every repository-layer construction of an org model stamps the org
# ---------------------------------------------------------------------------

_ORG_KWARGS = frozenset({"organisation_id", "org_id"})


def _iter_own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield *node*'s descendants without descending into nested scopes.

    Per-construction scope tracking must not leak a stamp from an enclosing
    function into a nested one, nor count a nested construction twice, so the
    walk stops at nested function / lambda / class definitions.
    """
    for child in ast.iter_child_nodes(node):
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield from _iter_own_nodes(child)


def _org_model_aliases(tree: ast.AST) -> dict[str, str]:
    """Map each local import name that binds an org model to its class name.

    ``from m import Run`` binds ``Run``; ``from m import Run as R`` binds ``R``.
    Without this, an aliased construction (``R()``) is invisible to the scan.
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _ORG_MODELS:
                    aliases[alias.asname or alias.name] = alias.name
    return aliases


def _resolved_model(func: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve a construction target to an org-model class name, or ``None``.

    Handles a bare name (``Run()``, or an aliased ``R()`` via *aliases*) and an
    attribute call (``models.Run()``), so neither an aliased import nor a
    module-qualified call can escape the scan.
    """
    if isinstance(func, ast.Name):
        if func.id in aliases:
            return aliases[func.id]
        return func.id if func.id in _ORG_MODELS else None
    if isinstance(func, ast.Attribute):
        return func.attr if func.attr in _ORG_MODELS else None
    return None


def _stamped_variable_names(function: ast.AST) -> set[str]:
    """Local variable names whose ``.organisation_id`` is assigned in *function*.

    Scoped to the function's OWN body (nested scopes excluded) so a stamp in one
    function cannot vouch for a construction in another.
    """
    names: set[str] = set()
    for child in _iter_own_nodes(function):
        targets: list[ast.AST] = []
        if isinstance(child, ast.Assign):
            targets = list(child.targets)
        elif isinstance(child, (ast.AnnAssign, ast.AugAssign)):
            targets = [child.target]
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == "organisation_id" and isinstance(target.value, ast.Name):
                names.add(target.value.id)
    return names


def _construction_bindings(function: ast.AST) -> dict[int, set[str]]:
    """Map ``id(construction call) -> variable name(s) it is assigned to``.

    Only ``name = <call>`` / ``name: T = <call>`` bindings are recorded (a call
    used inline — returned or passed as an argument — has no binding and must
    therefore carry its org scope as a keyword). Keyed by ``id`` of the call node
    so the per-construction stamp can be looked up during the same walk.
    """
    bindings: dict[int, set[str]] = {}
    for child in _iter_own_nodes(function):
        value: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(child, ast.Assign):
            value = child.value
            targets = list(child.targets)
        elif isinstance(child, ast.AnnAssign) and child.value is not None:
            value = child.value
            targets = [child.target]
        if value is None:
            continue
        names = {target.id for target in targets if isinstance(target, ast.Name)}
        if not names:
            continue
        for sub in ast.walk(value):
            if isinstance(sub, ast.Call):
                bindings.setdefault(id(sub), set()).update(names)
    return bindings


def _scan_module(source: str, label: str) -> tuple[int, list[str]]:
    """Scan one module's *source* for org-model constructions lacking an org scope.

    Returns ``(inspected, violations)``. A construction is accepted when it passes
    ``organisation_id=``/``org_id=`` as a keyword, or when the specific variable
    it is bound to (in the same function) later gets ``.organisation_id``
    assigned. A stamp on a *different* variable in the same function does not
    vouch for it, and aliased/attribute construction targets are resolved.
    """
    tree = ast.parse(source)
    aliases = _org_model_aliases(tree)
    inspected = 0
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        stamped = _stamped_variable_names(node)
        bindings = _construction_bindings(node)
        for call in _iter_own_nodes(node):
            if not isinstance(call, ast.Call):
                continue
            model = _resolved_model(call.func, aliases)
            if model is None:
                continue
            inspected += 1
            keyword_names = {kw.arg for kw in call.keywords if kw.arg is not None}
            if keyword_names & _ORG_KWARGS:
                continue
            if bindings.get(id(call), set()) & stamped:
                # ``row = Model(); row.organisation_id = org`` — accepted.
                continue
            violations.append(f"{label}:{call.lineno}: {node.name}() builds {model} without an organisation scope")
    return inspected, violations


def _construction_sites() -> tuple[int, list[str]]:
    """Scan the repository layer for org-model constructions lacking an org scope.

    Returns ``(inspected, violations)``. ``inspected`` is the number of org-model
    construction calls seen, so the gate can prove it did real work.
    """
    inspected = 0
    violations: list[str] = []
    for directory in _REPOSITORY_DIRS:
        for path in sorted(directory.rglob("*.py")):
            count, found = _scan_module(path.read_text(encoding="utf-8"), str(path.relative_to(_BACKEND_DIR)))
            inspected += count
            violations.extend(found)
    return inspected, violations


def test_repository_org_model_constructions_stamp_the_organisation() -> None:
    """Every org-model construction in the repository layer carries an org scope."""
    inspected, violations = _construction_sites()
    assert inspected > 0, "the construction scan found no org-model constructions — the AST walk is broken"
    assert not violations, "repository-layer org-model constructions without an organisation scope (a cross-org write on the generic backend, rejected only by Postgres RLS):\n" + "\n".join(f"  - {v}" for v in violations)


def test_construction_scan_is_non_vacuous() -> None:
    """A meaningful floor: the repository layer should build several org models."""
    inspected, _violations = _construction_sites()
    # Conservative floor (65 observed on the FAR-3118 baseline). A drop to 0 means
    # the scan stopped seeing real code; a genuine refactor can lower it, so this
    # is a sanity floor, not an exact count.
    assert inspected >= 20, f"only {inspected} org-model construction(s) inspected in the repository layer — the scan is likely broken"


def test_scan_flags_a_function_wide_stamp_that_does_not_cover_every_construction() -> None:
    """A stamp on one variable must not vouch for a second, unstamped construction.

    Regresses the reviewer-found bypass: the old gate accepted every org-model
    construction in a function once *any* ``.organisation_id`` assignment
    appeared, so a second unstamped row slipped through.
    """
    source = "def build(session, org_id, account):\n    stamped = Team(account_id=account)\n    stamped.organisation_id = org_id\n    unstamped = Team(account_id=account)\n    session.add_all([stamped, unstamped])\n"
    inspected, violations = _scan_module(source, "synthetic.py")
    assert inspected == 2, f"expected both constructions inspected, got {inspected}"
    assert len(violations) == 1, f"the unstamped construction should be the only violation: {violations}"
    assert "build() builds Team without an organisation scope" in violations[0]


def test_scan_resolves_aliased_and_attribute_constructions() -> None:
    """Aliased (``R()``) and attribute (``models.Team()``) constructions are inspected.

    Regresses the reviewer-found bypass: the old gate only matched ``ast.Name``
    calls whose id was literally in the model set, so an aliased import or a
    module-qualified call escaped both the count and the violation check.
    """
    source = "from farna.db.models.team import Team as T\nimport farna.db.models as models\n\ndef aliased(account):\n    return T(account_id=account)\n\ndef qualified():\n    return models.Team()\n"
    inspected, violations = _scan_module(source, "synthetic.py")
    assert inspected == 2, f"aliased and attribute constructions must both be inspected, got {inspected}"
    assert len(violations) == 2, f"both unscoped constructions should be flagged: {violations}"
    assert any("aliased() builds Team without an organisation scope" in v for v in violations)
    assert any("qualified() builds Team without an organisation scope" in v for v in violations)


def test_scan_accepts_keyword_and_per_variable_stamps() -> None:
    """The accepted forms (keyword scope, per-variable stamp) raise no violation."""
    source = "def by_keyword(org_id, account):\n    return Team(organisation_id=org_id, account_id=account)\n\ndef by_stamp(org_id, account):\n    row = Team(account_id=account)\n    row.organisation_id = org_id\n    return row\n"
    inspected, violations = _scan_module(source, "synthetic.py")
    assert inspected == 2, f"expected both constructions inspected, got {inspected}"
    assert violations == [], f"scoped constructions must not be flagged: {violations}"


# ---------------------------------------------------------------------------
# 3. The filter mechanism remains reachable (guard against the guard)
# ---------------------------------------------------------------------------


def test_tenant_filter_is_the_single_injection_point() -> None:
    """The generic-backend tenant filter is still the documented mechanism.

    A rename or removal of ``_inject_tenant_filter`` would leave the behavioural
    property tests importing a missing symbol; this pins the entry point and that
    it is registered by ``register_tenant_filter`` behind the non-Postgres gate.
    """
    from farna.db import rls

    filter_fn: Any = rls._inject_tenant_filter
    assert callable(filter_fn)
    source = Path(rls.__file__).read_text(encoding="utf-8")
    assert "def register_tenant_filter(" in source
    assert 'event.listen(SASession, "do_orm_execute", _inject_tenant_filter)' in source
