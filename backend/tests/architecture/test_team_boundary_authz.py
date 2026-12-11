"""Axis-2 team-boundary authorization architecture test (FAR-3173).

Axis-1 (``test_authz_coverage.py``) answers "WHO may call this operation": it
walks the live route/MCP set and fails on an entry point with no permission gate
or documented exemption. This file adds axis-2, the **team-scoped-credential
resource boundary**: a credential bound to a team (a team-scoped ``mk_`` API key
or a team-bound OAuth client, carried as ``AuthenticatedPrincipal.team_id``) may
touch only that team's owned rows. The boundary is ONE application-layer
predicate, ``farna.api.run_scope.team_boundary_blocked``, reused by:

* the REST run read clamp (``run_visible_to_principal`` / ``load_run_in_scope``);
* the REST team-gate dependency (``require_team_membership_or_admin`` ->
  ``evaluate_team_gate`` / ``enforce_principal_team_scope``);
* the MCP per-row guard (``mcp_server._team_scoped_key_mismatch``);
* the SQL list clamps ``db.crud.team_scope.team_scope_clause`` (key's team) and
  ``account_team_scope_clause`` (viewer's team memberships).

Why the app layer is load-bearing (not merely defence-in-depth): the
``rls_team_isolation`` policy keys the membership arm off
``app.user_id`` (the ACCOUNT's memberships), never the API key's ``team_id``.
A team-A-scoped key whose owning account is ALSO a member of team B therefore
passes the DB policy for team-B rows — the key's own team boundary exists only in
the application predicate above (FAR-681 records exactly this). The one table
family where even the DB membership arm is absent is ``runs`` (org RLS only, no
team policy, ADR 070 §4), so the run read clamp is the ONLY team control there.

The test asserts the MECHANISM (reachability of the boundary), not a
``{handler: gate}`` snapshot map. For each surface it DERIVES the subject set
from the live app / model registry / route metadata, then requires each subject
to reach a boundary symbol. It therefore fails the moment a handler drops its
gate (or a new ungated handler appears) instead of encoding today's wiring:

1. ``test_mk_capable_by_id_team_routes_carry_the_team_scope_gate`` — every REST
   route that addresses an app-boundary team-owned resource by id AND a team
   ``mk_`` key can reach (credential kind ``any_credential``) must carry the
   ``team_scope`` dependency. A team-scoped key cannot be confined by DB RLS, so
   a by-id route it can reach with no team gate is a cross-team read.
2. ``test_run_family_reads_reach_the_run_team_boundary`` — every REST endpoint
   that loads a run-family row by id must reach a run-boundary gate. ``runs`` has
   no team RLS, so this clamp is the only control.
3. ``test_detector_flags_an_ungated_reader`` — a synthetic ungated run reader is
   flagged and a gated one is not, proving the detector fails on the defect
   rather than always returning "gated" (anti-vacuity guard).
4. ``test_mcp_team_resource_tools_reach_the_key_boundary`` — every registered MCP
   tool that loads/lists a team-owned model must reach the key-boundary guard
   (``_team_scoped_key_mismatch`` / ``team_scope_clause`` / the run predicate).
5. ``test_mcp_known_gaps_are_still_ungated`` — each registered known gap is still
   ungated today (a shrink-only ratchet: fixing one fails this test until its
   entry is removed, so this file can never quietly rubber-stamp a permanent
   hole). Combined with (4), a regression in the DETECTOR (always "gated") is
   caught by (5), and a regression in a HANDLER (gate dropped) is caught by (4).
6. ``test_boundary_predicate_is_single_sourced_across_surfaces`` — the three
   enforcement surfaces delegate to the one ``team_boundary_blocked`` predicate,
   and the two SQL twins keep the allow-org / own-team / fail-closed semantics.

Scope note (deliberate, documented): routes a team ``mk_`` key CANNOT reach
(``jwt_only`` / ``shared_secret`` / ``none``) are out of scope for the key
boundary — a browser JWT carries ``team_id=None`` and their team-private reads are
already bounded by the DB ``rls_team_isolation`` membership arm, which those
routes set with ``set_rls_user_context``. They are counted (the census asserts
the ``any_credential`` subject set is non-empty) but not gated here. Derived /
org-level models (``SuiteRun``, ``Journey``, ``SystemMapNode``, ``Node``,
``PipelineEdge``, ``CollectionInstall``) stay on the org-role floor by design per
ADR 038/070 and are outside this boundary.
"""

from __future__ import annotations

import ast
import inspect
import os
import re
from collections.abc import Iterable
from enum import Enum
from pathlib import Path
from typing import Any

# The app import constructs the database engine during module import. Keep this
# architecture test runnable as a standalone file, like the other app-importing
# architecture tests, without requiring a developer .env file.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

from farna.api.main import app
from farna.db.models import Base
from tests.unit.api.route_introspection import (
    CREDENTIAL_ANY,
    get_all_apiroutes,
    get_applied_dependency_names,
    get_credential_kind,
    get_permission_tag,
)

#: Path params that address an app-boundary team-owned resource by id. Each maps
#: to a model whose read/write is gated by the request-time ``team_scope``
#: resolver family in ``farna.api.team_scope`` (pipelines, triggers derived from
#: their pipeline, lifecycle maps, eval datasets, eval suites).
TEAM_RESOURCE_PATH_PARAMS: frozenset[str] = frozenset(
    {
        "pipeline_id",
        "trigger_id",
        "lifecycle_map_id",
        "dataset_id",
        "suite_id",
    }
)

#: Run-family models that carry ``owner_team_id`` (the org-RLS-only family where
#: the application clamp is the sole team control, ADR 070 §4).
RUN_FAMILY_MODELS: frozenset[str] = frozenset(
    {
        "Run",
        "RunAttempt",
        "RunNodeOutput",
        "RunEvidence",
        "NodeObservation",
        "Evidence",
        "SuiteRun",
        "Journey",
    }
)

#: The seams a handler uses to load a run-family row by id.
RUN_LOAD_SEAMS: frozenset[str] = frozenset(
    {
        "get_run",
        "db_get_run",
        "_run_detail_statement",
        "_load_run_in_scope",
        "load_run_in_scope",
        "get_run_for_update",
    }
)

#: Symbols whose presence proves a handler reached the run team boundary.
RUN_BOUNDARY_GATES: frozenset[str] = frozenset(
    {
        "team_boundary_blocked",
        "run_visible_to_principal",
        "load_run_in_scope",
        "_load_run_in_scope",
        "_run_owned_by_another_team",
        "run_effective_owner_team_id",
        "effective_run_owner_team_id",
        "viewer_run_scope_visible",
        "team_scope_clause",
        "account_team_scope_clause",
        "enforce_principal_team_scope",
        "enforce_run_start_team_gate",
        "evaluate_team_gate",
        "_team_scoped_key_mismatch",
    }
)

#: Symbols whose presence proves an MCP handler reached the KEY team boundary
#: specifically. ``account_team_scope_clause`` is deliberately EXCLUDED: it
#: bounds a VIEWER's account memberships, which is not the key's own team
#: boundary, so it cannot stand in for ``_team_scoped_key_mismatch``/the key-team
#: ``team_scope_clause`` for a team-scoped ``mk_`` key.
MCP_KEY_BOUNDARY_GATES: frozenset[str] = frozenset(
    {
        "team_boundary_blocked",
        "run_visible_to_principal",
        "load_run_in_scope",
        "run_effective_owner_team_id",
        "team_scope_clause",
        "enforce_principal_team_scope",
        "evaluate_team_gate",
        "_team_scoped_key_mismatch",
        "install_visible_to_viewer",
    }
)


# ---------------------------------------------------------------------------
# Reachability: the referenced-name set of a function and its same-module callees.
# ---------------------------------------------------------------------------


def _module_functions(tree: ast.AST) -> dict[str, ast.AST]:
    """All top-level/nested function definitions in *tree*, keyed by bare name."""
    funcs: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, node)
    return funcs


def _referenced_names(source: str, entry: str) -> set[str]:
    """Every Name/Attribute referenced by *entry* and its same-module callees.

    Mirrors the axis-1 mechanism (``test_authz_coverage._reachable_function_names``)
    but is source-based so it can be unit-tested against a synthetic snippet. The
    walk follows direct calls to functions defined in the SAME source, so a
    handler that delegates to a sibling helper (e.g. ``_load_run_in_scope`` ->
    ``load_run_in_scope``) keeps its gate edge.
    """
    tree = ast.parse(source)
    funcs = _module_functions(tree)
    if entry not in funcs:
        return set()
    reached: set[str] = set()
    pending = [entry]
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        node = funcs[name]
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            callee = child.func
            if isinstance(callee, ast.Name) and callee.id in funcs:
                pending.append(callee.id)
            elif isinstance(callee, ast.Attribute) and callee.attr in funcs:
                pending.append(callee.attr)
    refs: set[str] = set()
    for name in reached:
        for child in ast.walk(funcs[name]):
            if isinstance(child, ast.Name):
                refs.add(child.id)
            elif isinstance(child, ast.Attribute):
                refs.add(child.attr)
    return refs


def _handler_names(route: Any) -> set[str]:
    """Referenced names for a REST route's endpoint, plus its applied dependencies."""
    module = inspect.getmodule(route.endpoint)
    assert module is not None, f"could not resolve the module of route {route.path}"
    refs = _referenced_names(inspect.getsource(module), route.endpoint.__name__)
    return refs | get_applied_dependency_names(route)


def _route_methods(route: Any) -> str:
    methods = (route.methods or set()) - {"HEAD", "OPTIONS"}
    return ",".join(sorted(methods))


def _route_has_team_scope_gate(route: Any) -> bool:
    """True when the route carries a ``team_scope``-tagged dependency."""
    tag = get_permission_tag(route)
    if tag is None:
        return False
    tags = tag.get("tags", [tag])
    return any(t.get("permission_kind") == "team_scope" for t in tags)


def _is_run_reader(refs: Iterable[str]) -> bool:
    """True when *refs* load a run-family row (a run model AND a load seam)."""
    names = set(refs)
    return bool(names & RUN_FAMILY_MODELS) and bool(names & RUN_LOAD_SEAMS)


def _reaches_run_gate(refs: Iterable[str]) -> bool:
    return bool(set(refs) & RUN_BOUNDARY_GATES)


# ---------------------------------------------------------------------------
# MCP surface: cross-file function map + reachability (mcp_server + mcp_tools).
# ---------------------------------------------------------------------------


def _mcp_surface_functions() -> dict[str, ast.AST]:
    """Every function in the MCP surface, keyed by bare name (cross-file walk).

    Mirrors ``test_authz_coverage._mcp_surface_function_nodes`` so a handler that
    delegates to a helper in ``mcp_server.py`` or another ``mcp_tools`` module
    keeps its edge. ``_patch_surface.py`` is skipped: its call-time aliases reuse
    the real names and would shadow them in this name-keyed map.
    """
    from farna.api import mcp_server

    api_root = Path(inspect.getfile(mcp_server)).parent
    paths = [api_root / "mcp_server.py"]
    paths.extend(sorted(p for p in (api_root / "mcp_tools").glob("*.py") if p.name != "_patch_surface.py"))
    funcs: dict[str, ast.AST] = {}
    for path in paths:
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for name, node in _module_functions(tree).items():
            funcs.setdefault(name, node)
    return funcs


def _mcp_referenced_names(handler: Any, funcs: dict[str, ast.AST]) -> set[str]:
    """Referenced names for a registered MCP handler across the MCP surface."""
    entry = getattr(handler, "__name__", None)
    if not entry or entry not in funcs:
        return set()
    reached: set[str] = set()
    pending = [entry]
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        node = funcs[name]
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            callee = child.func
            if isinstance(callee, ast.Name) and callee.id in funcs:
                pending.append(callee.id)
            elif isinstance(callee, ast.Attribute) and callee.attr in funcs:
                pending.append(callee.attr)
    refs: set[str] = set()
    for name in reached:
        for child in ast.walk(funcs[name]):
            if isinstance(child, ast.Name):
                refs.add(child.id)
            elif isinstance(child, ast.Attribute):
                refs.add(child.attr)
    return refs


def _team_owned_model_names() -> set[str]:
    """Class names of every SQLAlchemy model that carries ``owner_team_id``."""
    return {mapper.class_.__name__ for mapper in Base.registry.mappers if "owner_team_id" in {c.key for c in mapper.column_attrs}}


class McpKeyBoundaryExemption(Enum):
    """Typed reason an MCP team-resource handler is not required to reach the gate.

    ``KNOWN_GAP`` is the only category any entry may carry today: it records a
    handler the mechanism detects as UNGATED, so the follow-up is visible and the
    ratchet in ``test_mcp_known_gaps_are_still_ungated`` fires when it is fixed.
    A legitimate org-wide read (intentionally not team-bound) would get its own
    member; none exists for the MCP surface today.
    """

    KNOWN_GAP = "known_gap"


#: MCP tools that load/lists a team-owned model but do NOT reach the key-boundary
#: gate. Each is a REAL boundary gap surfaced by this test and recorded for a
#: follow-up ticket (this slice is test-only; the route/tool code is not changed
#: here). The reasons name the exact leak. A fixed handler must be REMOVED from
#: this map — ``test_mcp_known_gaps_are_still_ungated`` fails the moment one
#: starts reaching the gate.
MCP_KEY_BOUNDARY_EXEMPTIONS: dict[str, tuple[McpKeyBoundaryExemption, str]] = {
    "create_eval_definition": (
        McpKeyBoundaryExemption.KNOWN_GAP,
        "Loads Pipeline by id and persists an Eval onto it with no _team_scoped_key_mismatch(pipeline.owner_team_id). A team-A mk_ key whose owning account is also a member of team B can attach an eval to a team-B pipeline (DB RLS keys on the account, not the key's team).",
    ),
    "list_eval_suites": (
        McpKeyBoundaryExemption.KNOWN_GAP,
        "Lists every EvalSuite filtered only by organisation_id. The sibling get_eval_suite applies _team_scoped_key_mismatch(suite.owner_team_id); the list does not, so a team-A mk_ key whose account is also in team B sees team-B suites.",
    ),
    "get_integration_status": (
        McpKeyBoundaryExemption.KNOWN_GAP,
        "Reads every ConnectorInstance/ModelBackend/Trigger in the org to build a status table with no key-team clamp. REST confines the connector list with team_scope_clause(ConnectorInstance.owner_team_id, principal.team_id); this tool leaks team-private resource names/status to a team key.",
    ),
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_mk_capable_by_id_team_routes_carry_the_team_scope_gate() -> None:
    """A team ``mk_`` key can only reach a by-id team resource through the gate.

    DB ``rls_team_isolation`` keys its membership arm off the account, not the
    key's ``team_id`` (FAR-681), so a team-scoped key is confined ONLY by the
    application gate. Therefore every REST route that (a) addresses an
    app-boundary team-owned resource by a ``*_id`` path param AND (b) is
    ``any_credential`` (a team key can reach it) MUST carry the ``team_scope``
    dependency. Routes a key cannot reach are counted, not gated: a browser JWT
    carries ``team_id=None`` and their team-private reads are bounded by the DB
    membership arm.

    Fails if a by-id ``any_credential`` route drops the dependency (a team-A key
    then reads team-B's pipeline/trigger/lifecycle-map/eval row) or a new one
    appears without it. The positive control asserts the subject set is found, so
    a broken detector cannot pass vacuously.
    """
    violations: list[str] = []
    mk_capable: list[str] = []
    for route in get_all_apiroutes(app):
        path_params = set(re.findall(r"{(\w+)}", route.path))
        if not path_params & TEAM_RESOURCE_PATH_PARAMS:
            continue
        if get_credential_kind(route) != CREDENTIAL_ANY:
            continue
        label = f"{_route_methods(route)} {route.path} ({route.endpoint.__name__})"
        mk_capable.append(label)
        if not _route_has_team_scope_gate(route):
            violations.append(label)
    assert mk_capable, "no team-mk_-capable by-id team-resource route was found — the census is broken"
    assert not violations, "A team-scoped API key can reach these by-id team-resource routes, but they carry no team_scope gate — DB RLS cannot confine the key's own team, so each is a cross-team read:\n" + "\n".join(violations)


def test_run_family_reads_reach_the_run_team_boundary() -> None:
    """Every REST endpoint that loads a run-family row reaches the run clamp.

    ``runs`` carries only the org-isolation RLS policy (ADR 070 §4): the DB has no
    team arm, so ``run_visible_to_principal`` / ``load_run_in_scope`` (both over
    ``team_boundary_blocked``) is the ONLY team boundary on a run read, for JWT
    and API-key callers alike. This census derives the subject set from the live
    app: any endpoint whose own-module call graph references a run-family model
    AND a run-load seam. Each must reach a gate symbol (or the shared loader that
    contains one).

    Fails the instant a run read drops its clamp (a team-A key or a viewer then
    reads team-B run data, which DB RLS will not stop). The positive control
    asserts the subject set is non-empty.
    """
    violations: list[str] = []
    readers: list[str] = []
    for route in get_all_apiroutes(app):
        try:
            refs = _handler_names(route)
        except (OSError, TypeError, AssertionError):
            continue
        if not _is_run_reader(refs):
            continue
        label = f"{_route_methods(route)} {route.path} ({route.endpoint.__name__})"
        readers.append(label)
        if not _reaches_run_gate(refs):
            violations.append(label)
    assert readers, "no run-family REST reader was detected — the census is broken"
    assert not violations, "These REST endpoints load a run-family row by id but never reach the run team clamp (runs has no team RLS; the app clamp is the only control):\n" + "\n".join(violations)


def test_detector_flags_an_ungated_reader() -> None:
    """Anti-vacuity: the run-reader detector must fail on an ungated reader.

    Feeds a synthetic snippet — one ungated reader and one gated reader — through
    the SAME helpers the census uses. The ungated reader MUST be classified as a
    run reader with no gate; the gated one MUST reach the gate. If the detector
    ever degrades into "always gated" (the failure that would make
    ``test_run_family_reads_reach_the_run_team_boundary`` vacuous), this fails.
    """
    source = """
class Run:
    pass


async def get_run(session, run_id):
    return None


async def ungated_reader(session, principal, run_id):
    run = await get_run(session, run_id)
    if run is None:
        return Run
    return run


async def gated_reader(session, principal, run_id):
    run = await get_run(session, run_id)
    return await run_visible_to_principal(session, principal, run)
"""
    ungated = _referenced_names(source, "ungated_reader")
    gated = _referenced_names(source, "gated_reader")
    assert _is_run_reader(ungated), "detector did not recognise a run reader that loads a run-family row"
    assert not _reaches_run_gate(ungated), "detector wrongly attributed a gate to an ungated run reader — it would pass vacuously"
    assert _reaches_run_gate(gated), "detector missed the run gate on a gated run reader"


def test_mcp_team_resource_tools_reach_the_key_boundary() -> None:
    """Every MCP tool that loads/lists a team-owned model reaches the key gate.

    The MCP session sets user context (so DB RLS bounds a USER's memberships) but
    not the key's ``team_id``, so a team-scoped ``mk_`` key is confined only by
    ``_team_scoped_key_mismatch`` / the key-team ``team_scope_clause`` (or the run
    predicate). This census derives the subject set from the live tool registry:
    every tool whose cross-file reachable code references a team-owned model. Each
    must reach a key-boundary symbol, or be a registered typed exemption.

    Fails on a NEW ungated team-resource tool or a tool that drops its guard. The
    positive control asserts both that team-resource tools are found AND that at
    least one reaches the gate, so neither a broken detector nor an empty registry
    can pass vacuously.
    """
    from farna.api.mcp_server import mcp

    funcs = _mcp_surface_functions()
    team_models = _team_owned_model_names()
    violations: list[str] = []
    gated = 0
    team_tools: list[str] = []
    for name, registered in mcp._tool_manager._tools.items():
        refs = _mcp_referenced_names(registered.fn, funcs)
        if not refs & team_models:
            continue
        team_tools.append(name)
        if refs & MCP_KEY_BOUNDARY_GATES:
            gated += 1
            continue
        if name in MCP_KEY_BOUNDARY_EXEMPTIONS:
            continue
        violations.append(name)
    assert team_tools, "no MCP tool touching a team-owned model was found — the census is broken"
    assert gated > 0, "no MCP team-resource tool reaches the key boundary — the detector is broken"
    assert not violations, "These MCP tools load a team-owned model but never reach the key-boundary guard and are not a registered exemption (a team-scoped key can cross teams):\n" + "\n".join(sorted(violations))


def test_mcp_known_gaps_are_still_ungated() -> None:
    """Shrink-only ratchet: each registered gap is still detected as ungated.

    This is the companion to the census, and it pins the DETECTOR against both
    failure directions. The census asserts gated tools stay gated; this asserts
    the recorded gaps stay ungated. If a gap is fixed, this test fails until its
    entry is removed (so the registry cannot rot into a permanent rubber stamp);
    if the detector regresses to "always gated", the census would pass but this
    fails because a recorded gap would suddenly look gated.
    """
    from farna.api.mcp_server import mcp

    funcs = _mcp_surface_functions()
    team_models = _team_owned_model_names()
    problems: list[str] = []
    for name, (kind, reason) in MCP_KEY_BOUNDARY_EXEMPTIONS.items():
        assert reason.strip(), f"exemption {name} must carry a non-empty reason"
        assert kind is McpKeyBoundaryExemption.KNOWN_GAP, f"exemption {name} has an unexpected category {kind!r}"
        registered = mcp._tool_manager._tools.get(name)
        if registered is None:
            problems.append(f"{name}: registered in the exemption map but no longer a live MCP tool — remove the stale entry")
            continue
        refs = _mcp_referenced_names(registered.fn, funcs)
        if not refs & team_models:
            problems.append(f"{name}: no longer touches a team-owned model — remove the stale entry")
            continue
        if refs & MCP_KEY_BOUNDARY_GATES:
            problems.append(f"{name}: now reaches the key-boundary gate — the gap is fixed, remove its exemption entry")
    assert not problems, "MCP key-boundary exemption map is stale:\n" + "\n".join(problems)


def test_boundary_predicate_is_single_sourced_across_surfaces() -> None:
    """The three enforcement surfaces share ONE predicate; the SQL twins match it.

    ``run_visible_to_principal`` (REST run reads), ``enforce_principal_team_scope``
    (REST team gate) and ``_team_scoped_key_mismatch`` (MCP) must each delegate to
    ``run_scope.team_boundary_blocked`` — if one re-implements the boundary the
    surfaces can drift and a key allowed on one path is denied on another. The two
    SQL clamp builders must keep the matching allow-org / own-team semantics, with
    ``account_team_scope_clause`` failing closed on a missing account.

    Fails if any surface forks the predicate or a clamp builder loses a semantic
    arm — the "one boundary, three surfaces" invariant the module docstrings
    promise.
    """
    from farna.api import mcp_server, run_scope
    from farna.api import team_scope as api_team_scope
    from farna.db.crud import team_scope as db_team_scope

    surfaces = {
        "run_scope.run_visible_to_principal": run_scope.run_visible_to_principal,
        "team_scope.enforce_principal_team_scope": api_team_scope.enforce_principal_team_scope,
        "mcp_server._team_scoped_key_mismatch": mcp_server._team_scoped_key_mismatch,
    }
    for label, fn in surfaces.items():
        assert "team_boundary_blocked(" in inspect.getsource(fn), f"{label} must delegate to the shared team_boundary_blocked predicate, not re-implement it"
    assert callable(run_scope.team_boundary_blocked), "the shared team_boundary_blocked predicate must be importable and callable"

    team_clause_src = inspect.getsource(db_team_scope.team_scope_clause)
    assert ".is_(None)" in team_clause_src, "team_scope_clause must keep the org-level (owner IS NULL) allow arm"
    assert "==" in team_clause_src, "team_scope_clause must keep the own-team equality arm"

    account_clause_src = inspect.getsource(db_team_scope.account_team_scope_clause)
    assert "false()" in account_clause_src, "account_team_scope_clause must FAIL CLOSED (false()) on a missing account"
    assert "TeamMembership.team_id" in account_clause_src, "account_team_scope_clause must keep the membership-subquery arm"
