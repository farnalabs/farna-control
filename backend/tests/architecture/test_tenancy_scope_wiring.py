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
   pass an organisation scope to the constructor (or assign
   ``.<x>.organisation_id`` in the same function). On Postgres a NULL/wrong org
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
from pathlib import Path
from typing import Any

from sqlalchemy.orm import DeclarativeBase

import farna.db.models  # noqa: F401  (populate Base.registry with every model)
from farna.db import tenant_scope
from farna.db.models.base import Base

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_SRC_DIR = _BACKEND_DIR / "src" / "farna"
_REPOSITORY_DIRS = (_SRC_DIR / "db" / "crud", _SRC_DIR / "db" / "repositories")


def _org_scoped_model_names() -> dict[str, str]:
    """Map ``ClassName -> __tablename__`` for every org-scoped mapped model."""
    assert issubclass(Base, DeclarativeBase)
    models: dict[str, str] = {}
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        if cls.__dict__.get("__abstract__"):
            continue
        column_keys = {attr.key for attr in mapper.column_attrs}
        if "organisation_id" in column_keys:
            models[cls.__name__] = cls.__tablename__
    return models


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


def _function_assigns_organisation_id(node: ast.AST) -> bool:
    """True when the function assigns ``<anything>.organisation_id`` anywhere."""
    for child in ast.walk(node):
        targets: list[ast.AST] = []
        if isinstance(child, ast.Assign):
            targets = list(child.targets)
        elif isinstance(child, (ast.AnnAssign, ast.AugAssign)):
            targets = [child.target]
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == "organisation_id":
                return True
    return False


def _construction_sites() -> tuple[int, list[str]]:
    """Scan the repository layer for org-model constructions lacking an org scope.

    Returns ``(inspected, violations)``. ``inspected`` is the number of org-model
    construction calls seen, so the gate can prove it did real work.
    """
    inspected = 0
    violations: list[str] = []
    for directory in _REPOSITORY_DIRS:
        for path in sorted(directory.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                assigns_org = _function_assigns_organisation_id(node)
                for call in ast.walk(node):
                    if not isinstance(call, ast.Call):
                        continue
                    func = call.func
                    if not isinstance(func, ast.Name):
                        continue
                    if func.id not in _ORG_MODELS:
                        continue
                    inspected += 1
                    keyword_names = {kw.arg for kw in call.keywords if kw.arg is not None}
                    if keyword_names & _ORG_KWARGS:
                        continue
                    if assigns_org:
                        # ``row = Model(); row.organisation_id = org`` — accepted.
                        continue
                    violations.append(f"{path.relative_to(_BACKEND_DIR)}:{call.lineno}: {node.name}() builds {func.id} without an organisation scope")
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
