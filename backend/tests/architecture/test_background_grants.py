"""Architecture gate: a background lane must acquire a GRANTED session (ADR 070 section 3).

``farna.db.background.background_session`` is the ONE way for background code to
obtain a session: it opens a transaction, sets ``app.organisation_id``, and
applies the execution-context grant, so the lane can read its team-scoped rows
org-wide. Everything else - a fresh ``async_sessionmaker``, ``AsyncSessionLocal``,
a caller's ``session_factory()`` - leaves the session ORG-ONLY.

That is not a style preference. ADR 070 Phase 1B gives the runs family the team
predicate, and an org-only session then reads ZERO rows from it: a job that sees
nothing concludes "no work to do" and reports success. The shape is silent by
construction, which is why ``db.rls_tripwire`` logs it. A tripwire is not a gate:
it never fails a build, and production does not register it at all. This module
is the gate.

The rule (deliberately a conjunction, because either half alone drowns in noise)
-------------------------------------------------------------------------------
A module is a **background reader** when it BOTH

1. opens its own database session - an ``async_sessionmaker(...)`` /
   ``sessionmaker(...)`` / ``AsyncSessionLocal`` acquisition, a call to a
   session-factory-shaped callee (a name ending ``_factory`` that mentions
   ``session``, e.g. ``session_factory()``, ``_make_session_factory()``,
   ``engine_session_factory()``, ``get_or_create_session_factory()``), OR a
   ``connect()`` / ``begin()`` call on an engine-shaped base
   (``engine.connect()``, ``async_engine.begin()``, ``self._engine.connect()``,
   a name bound to ``create_async_engine(...)`` or annotated ``AsyncEngine``); AND
2. references at least one TEAM-SCOPED model - ``Run``, ``Pipeline``,
   ``ConnectorInstance``, ``ModelBackend``, ``EnvironmentProfile``, ``Agent``,
   ``ExternalAgent``, ``EvalSuite``, ``EvalDataset``, ``LibraryPrimitive``,
   ``LifecycleMap``, ``McpServer``, ``SystemMap``, ``Trigger``, ``PipelineEdge``
   and the runs-family children ``RunAttempt``, ``RunEvidence``,
   ``RunNodeOutput`` - by import / attribute reference in the AST, never by
   searching the file text. A reference counts however it is spelled: a bare
   import (``from farna.db.models import Run``), an ALIASED import
   (``from farna.db.models.run import Run as RunModel`` - the model is ``Run``
   whatever local name it is bound to), and a module-qualified attribute
   (``models.Run`` after ``import farna.db.models as models``,
   ``farna.db.models.Run`` after a plain ``import farna.db.models``,
   ``run_model.Run`` after ``from farna.db.models import run as run_model``).

Such a module FAILS unless it calls ``background_session`` or
``apply_background_grant``, or holds an explicit allowlist entry
(``background_grant_allowlist.txt``) carrying a category and a reasoned
justification.

Why the conjunction is what keeps the false positives out
--------------------------------------------------------
* Requiring the model reference excludes the plumbing: ``api/dependencies.py``,
  ``db/session.py``, ``api/main.py``, ``core/audit_coverage.py`` and the other
  40-odd modules that build engines and session factories for OTHER people own
  no team-scoped table, so they cannot under-read one.
* Requiring an acquisition excludes the 90-odd modules that merely *use* a
  team-scoped model (every route and CRUD helper) but take their session from
  the caller.
* The acquisition predicate is name/shape-based on purpose: it counts
  ``session_factory`` / ``*_session_factory`` callables, the two sessionmaker
  constructors, and ``connect()`` / ``begin()`` on an engine-shaped base. An
  engine-level connection opens no Session at all, which is why it evaded the
  original sessionmaker-only lens - and why ``core/run_admission.py``'s sweeps
  read team-scoped rows org-only through it. A statement factory
  (``sqlalchemy.dialects.postgresql.insert`` reached as ``insert_factory``,
  ``snapshot_factory``) opens no session, so ``db/crud/run_node_outputs.py`` and
  ``core/pipeline_engine/workspace_input_audit.py`` are correctly not flagged.
* A model name is only counted when the AST actually binds it (``Run`` or
  ``Run.id``, an ``import``/``from`` binding, or a module-qualified attribute), so
  a docstring that says "runs" is not a reference and an org-scoped model
  (``Organisation``, ``Account``) is not in the set at all.

Measured on the tree this gate shipped against: 893 modules are scanned, 90 of
them acquire a session, and only 48 of those also name a team-scoped model - so
the model half of the conjunction discards 42 session acquirers that own no team
table and cannot under-read one. Of the 48 background readers, 5 already route
through the grant and the other 43 are enumerated in the allowlist, one category
and one reason per entry (17 of which are ``pending_conversion``: a real to-do,
not a justification).

The second rule: one definition of the org scope
------------------------------------------------
``db/rls.py`` and ``db/background.py`` are the only modules allowed to carry the
literal ``set_config('app.organisation_id', ...)``. A new module that writes
that statement has re-defined the org scope - the duplication a review of the
Phase 1A conversion caught in ``core/pipeline_execution.py`` and
``core/run_admission.py``, both of which are enumerated here rather than
tolerated. A docstring QUOTING the statement is prose, not a definition, and is
not counted.

Documented limitations
----------------------
* Module granularity. One granted call satisfies the gate for the whole module,
  so a NEW ungranted lane added inside an already-converted module (``saq_worker``
  and ``cron_helpers`` are the live examples) is not caught. Per-call-site
  analysis is future work; this gate closes the class where it is cheapest - the
  next new module.
* An acquisition reached through a name this predicate does not know (a helper
  called something other than a ``*_factory``) is not detected. Adding a lane
  that way bypasses the gate; the allowlist's ``pending_conversion`` entries and
  ``db.rls_tripwire`` are the compensating controls.
* Engine-level opens are recognised on an engine-SHAPED base: a name bound to
  ``create_async_engine``, annotated ``AsyncEngine``/``Engine``, or named
  engine-like (``engine``, ``aengine``, ``self._engine``). ``pool.connect()`` on
  a bare pool, or a connection obtained from a helper whose name carries no
  engine shape, is not counted; the ``raw_engine`` allowlist category exists so
  the lanes that ARE seen are classified rather than silently missed.
* ORM reads on a caller-supplied ``AsyncSession`` are out of scope: the module
  is a consumer, not an acquirer (``caller_granted`` covers the ones that build
  the factory themselves and hand it on).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tests.unit._source_scan import iter_source_text

BACKEND_DIR = Path(__file__).resolve().parents[2]
SRC_DIR = BACKEND_DIR / "src" / "farna"
ALLOWLIST_PATH = Path(__file__).resolve().parent / "background_grant_allowlist.txt"

#: The models whose table is (or becomes, in ADR 070 Phase 1B) TEAM-scoped.
#: Derived from ``db.rls_tripwire.TEAM_SCOPED_TABLES`` - the authoritative table
#: set (the eleven declared ``rls_team_isolation`` tables plus the runs family
#: Phase 1B flips) - and PINNED to it by
#: ``test_team_scoped_model_set_covers_every_tripwire_table``, so a table that
#: joins the tripwire's set cannot leave this gate blind to its readers.
TEAM_SCOPED_MODELS: frozenset[str] = frozenset(
    {
        "Agent",
        "ConnectorInstance",
        "EnvironmentProfile",
        "EvalDataset",
        "EvalSuite",
        "ExternalAgent",
        "LibraryPrimitive",
        "LifecycleMap",
        "McpServer",
        "ModelBackend",
        "Pipeline",
        "PipelineEdge",
        "Run",
        "RunAttempt",
        "RunEvidence",
        "RunNodeOutput",
        "SystemMap",
        "Trigger",
    }
)

#: Models this gate treats as team-scoped even though ``TEAM_SCOPED_TABLES`` does
#: not carry their table yet, each for a stated reason:
#:   ``agents``         - ADR 070 Phase 2 flips it;
#:   ``triggers``       - ADR 070 Phase 1A gives it the parent pipeline's team
#:                        (no own visibility column, so no own policy arm);
#:   ``pipeline_edges`` - the same Phase 1A parent-derived ownership.
#: ``test_team_scoped_model_set_covers_every_tripwire_table`` asserts this set is
#: EXACT, so a model can only leave the gate by an explicit edit here.
TEAM_SCOPED_BEYOND_THE_TRIPWIRE: frozenset[str] = frozenset({"Agent", "PipelineEdge", "Trigger"})

#: The two entry points that constitute "the background grant" (ADR 070 section 3).
GRANT_FUNCTION_NAMES: frozenset[str] = frozenset({"apply_background_grant", "background_session"})

#: Callees that ARE a database session acquisition by name. ``AsyncSessionLocal``
#: is the process factory object itself (dragged in as a Name reference, not only
#: as a call), so it is handled separately.
SESSION_MAKER_NAMES: frozenset[str] = frozenset({"async_sessionmaker", "sessionmaker", "AsyncSessionLocal"})

#: Session-acquiring helpers whose names do not end in ``*_factory``. Each is a
#: module-private context manager or opener that yields a session
#: (``cron_helpers._open_factory`` is the canonical one: it builds the factory for
#: every cron lane).
EXTRA_ACQUISITION_CALLEE_NAMES: frozenset[str] = frozenset({"_open_factory", "_open_session", "_open_system_factory"})

#: The modules that OWN the grant definitions: ``rls.py`` writes the GUC and
#: ``background.py`` is the only composition of "what a background grant is".
#: Every other module must call them instead of restating them.
GRANT_DEFINITION_MODULES: frozenset[str] = frozenset({"db/background.py", "db/rls.py"})

#: Directories under ``src/farna`` that are out of scope. ``db/migrations`` is
#: historical, immutable by policy, and is where the RLS POLICIES themselves must
#: live - scanning it for org-scope statements would fire on the policy text.
SKIP_PREFIXES: tuple[str, ...] = ("db/migrations/",)

#: A literal org-scope write, i.e. a second definition of "scope this session to
#: an organisation". ``current_setting`` (a READ) and ``app.user_id`` /
#: ``app.execution_context`` are not matched: only the write that db/rls.py owns.
#: Case-insensitive because SQL keywords and function names are: the database
#: accepts ``SELECT SET_CONFIG('app.organisation_id', ...)`` and so must the gate.
_RAW_ORG_SCOPE_SQL = re.compile(r"set_config\(\s*['\"]app\.organisation_id['\"]", re.IGNORECASE)

#: The dotted package the team-scoped models are defined under. A reference is
#: resolved against this package so the qualified spellings - ``models.Run``
#: after ``import farna.db.models as models``, ``farna.db.models.Run`` after
#: ``import farna.db.models``, and ``run_model.Run`` after ``from farna.db.models
#: import run as run_model`` - count as model references, not just a bare name.
MODELS_PACKAGE = "farna.db.models"

#: Constructors whose return value IS an engine, so a name bound to one is an
#: engine-shaped base for ``.connect()`` / ``.begin()``.
ENGINE_CONSTRUCTOR_NAMES: frozenset[str] = frozenset({"create_async_engine", "create_engine"})

#: Type annotations that declare an engine.
ENGINE_TYPE_NAMES: frozenset[str] = frozenset({"AsyncEngine", "Engine"})

#: Attribute calls that open a database session at the CONNECTION level rather
#: than through a sessionmaker. ``engine.connect()`` yields a Connection and
#: ``engine.begin()`` a transaction on one; neither routes through
#: ``background_session`` (which returns a Session), so an engine-shaped base is
#: itself an acquisition - the lane has bypassed the session factory entirely.
CONNECTION_OPENER_ATTRS: frozenset[str] = frozenset({"connect", "begin"})

#: Every category an allowlist entry may carry, with the justification each one
#: is allowed to replace. A category is a claim about WHY the module may hold an
#: org-only (or separately-granted) session, and the gate asserts the reason text
#: is a real sentence, not a placeholder.
BACKGROUND_GRANT_CATEGORIES: dict[str, str] = {
    "request_scoped": "The session is acquired inside a web/MCP/WebSocket request and scoped to the caller's organisation (and user) from the authenticated principal.",
    "preauth_ingress": "Webhook/Slack/OAuth ingress: there is no user identity, so the org is derived from the authenticated bootstrap row and set explicitly per transaction (ADR 070 section 3 names this class).",
    "caller_granted": "An open session, a session factory or a re-applied RLS context is supplied by a caller that owns the grant; the reason names that caller.",
    "self_granted": "The module applies the canonical grant itself through the db.rls helpers (org, then execution context) without routing through apply_background_grant - equivalent today, and the duplication this gate keeps from spreading.",
    "system_bypass": "Deliberately org-less cross-org work on the farna_control_system (BYPASSRLS) factory, which background_session refuses by construction.",
    "boot_seed": "Boot-time seeding that runs before any tenant context exists, so there is no organisation to grant yet.",
    "operator_cli": "An operator-invoked CLI command rather than a background lane; it runs under the operator's own environment.",
    "audit_only": "The self-acquired session writes audit_events/audit-chain rows only, which ADR 070 section 6 keeps org-scoped (a per-team filter would leak the chain through gaps).",
    "team_blind_escape": "The named fail-closed team-blind read with save/restore that ADR 070 section 3 allows, and the sanctioned owner of the raw org-scope statements.",
    "raw_engine": "The lane opens a dedicated engine-level connection (engine.connect() / engine.begin()) rather than a session, which background_session - a session factory - cannot supply; the reason states what that connection is actually used for.",
    "not_a_team_table": "The team-scoped model name appears only in a type annotation; the module performs no data access against it. (Reserved: no module needs it on the tree this gate shipped against.)",
    "pending_conversion": "A real background lane that should obtain its session from background_session and does not yet. The only category that is a to-do; it becomes a stale-entry failure the moment the lane is converted.",
}

#: The two rules an entry can excuse.
_ALLOWLIST_RULES: frozenset[str] = frozenset({"acquisition", "raw_org_scope"})

_FIELD_SEPARATOR = " | "
#: A reason shorter than this is a placeholder, not a justification.
_MIN_REASON_LENGTH = 25


# ---------------------------------------------------------------------------
# Scanning one module
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Acquisition:
    """One site where a module opens its own database session."""

    callee: str
    lineno: int
    scope: str


@dataclass(frozen=True)
class _ModuleFacts:
    """What the gate needs to know about one module."""

    module: str
    acquisitions: tuple[_Acquisition, ...]
    team_models: frozenset[str]
    grants: tuple[str, ...]
    raw_org_scope_lines: tuple[int, ...]

    @property
    def opens_session(self) -> bool:
        """Whether the module acquires a session of its own."""
        return bool(self.acquisitions)

    @property
    def needs_grant(self) -> bool:
        """Whether the module is a background reader: own session AND a team-scoped model."""
        return self.opens_session and bool(self.team_models)

    @property
    def routed_through_grant(self) -> bool:
        """Whether the module calls one of the two grant entry points."""
        return bool(self.grants)


def _callee_name(func: ast.expr) -> str | None:
    """The final name of a called expression (``x.y.z`` -> ``z``), or ``None``."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_session_factory_callee(name: str) -> bool:
    """Whether *name* is a session-factory-shaped callable.

    ``session`` is required in the name: a ``*_factory`` that builds a SQL
    statement (``insert_factory``) or a client (``_client_factory``) acquires no
    session, and counting it would fire on pure statement builders.
    """
    if name in SESSION_MAKER_NAMES or name in EXTRA_ACQUISITION_CALLEE_NAMES:
        return True
    return name.endswith("_factory") and "session" in name


def _docstring_constant_ids(tree: ast.Module) -> set[int]:
    """Ids of the ``Constant`` nodes that are module/class/function docstrings.

    A docstring that QUOTES ``set_config('app.organisation_id', ...)`` is prose
    describing the grant, not a second definition of it. ``id`` comparison is
    safe here because the tree is walked once and stays alive for the whole scan.
    """
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if not isinstance(first, ast.Expr):
            continue
        value = first.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            ids.add(id(value))
    return ids


def _dotted_name(node: ast.expr) -> str | None:
    """The dotted text of an expression built only from names and attributes.

    ``models.Run`` -> ``"models.Run"``; ``self._engine.connect`` ->
    ``"self._engine.connect"``. Returns ``None`` for anything else (a call, a
    subscript, a literal), which is the signal to stop resolving.
    """
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _is_models_module(path: str) -> bool:
    """Whether *path* names the models package or a submodule of it."""
    return path == MODELS_PACKAGE or path.startswith(MODELS_PACKAGE + ".")


def _model_referenced_by_path(path: str) -> str | None:
    """The team-scoped model a fully-resolved reference names, if any.

    ``farna.db.models.Run`` / ``farna.db.models.run.Run`` -> ``"Run"``;
    ``farna.db.models.run`` -> ``None`` (that is the module, not the model).
    """
    if not _is_models_module(path):
        return None
    leaf = path.rsplit(".", 1)[-1]
    return leaf if leaf in TEAM_SCOPED_MODELS else None


def _looks_like_engine_name(name: str) -> bool:
    """Whether a bare name is engine-shaped (``engine``, ``aengine``,
    ``async_engine``, ``self._engine``, ``engine_pool``).

    The predicate is only ever applied to the base of a ``.connect()`` /
    ``.begin()`` call, so over-matching a name is harmless: a non-engine object
    called ``something_engine`` would still have to open a connection.
    """
    normalized = name.lstrip("_").lower()
    return normalized.startswith("engine") or normalized.endswith("engine")


def _engine_factory_callee(value: ast.expr) -> str | None:
    """The callee name when *value* is an engine constructor call, else ``None``."""
    if not isinstance(value, ast.Call):
        return None
    name = _callee_name(value.func)
    if name is None:
        return None
    if name in ENGINE_CONSTRUCTOR_NAMES or name.endswith("engine"):
        return name
    return None


def _declared_engine_names(tree: ast.Module) -> set[str]:
    """Names the module itself declares as engines.

    Collected in a pre-pass rather than during the walk, so a use is recognised
    regardless of where the binding sits: ``db = create_async_engine(url)`` at
    the bottom of the module still makes an earlier ``db.connect()`` an
    acquisition. Only names the code declares are added here - the name-shape
    predicate covers the rest (``engine`` / ``async_engine: AsyncEngine``).
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _engine_factory_callee(node.value) is not None:
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            annotation = _dotted_name(node.annotation) if node.annotation is not None else None
            if (annotation is not None and annotation.rsplit(".", 1)[-1] in ENGINE_TYPE_NAMES) or (node.value is not None and _engine_factory_callee(node.value) is not None):
                names.add(node.target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            for arg in args:
                annotation = _dotted_name(arg.annotation) if arg.annotation is not None else None
                if annotation is not None and annotation.rsplit(".", 1)[-1] in ENGINE_TYPE_NAMES:
                    names.add(arg.arg)
    return names


class _ModuleVisitor(ast.NodeVisitor):
    """Collect acquisitions, team-scoped model references, grants and raw org SQL."""

    def __init__(self, docstring_ids: set[int], engine_names: set[str] | None = None) -> None:
        self._docstring_ids = docstring_ids
        self._engine_names = engine_names or set()
        #: Local binding name -> the module path it imports, for
        #: ``import farna.db.models as models`` (``{"models": "farna.db.models"}``)
        #: and its ``from``-form. A qualified reference is rewritten through this
        #: map before the models-package check, so the binding spelling - not
        #: just the literal source text - decides what it points at.
        self._module_aliases: dict[str, str] = {}
        self._scope: list[str] = []
        self.acquisitions: list[_Acquisition] = []
        self.team_models: set[str] = set()
        self.grants: list[str] = []
        self.raw_org_scope_lines: list[int] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scoped(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scoped(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scoped(node)

    def _visit_scoped(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        # generic_visit (not body-only) so a model named in a signature ANNOTATION
        # or a decorator is still a reference: the `not_a_team_table` category
        # exists precisely because annotation-only references are worth seeing.
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            # The MODEL is named by ``alias.name`` whatever local name it is
            # bound to: ``from farna.db.models import Run as RunModel`` imports
            # the team-scoped ``Run`` even though the module only ever writes
            # ``RunModel``. Recording the asname alone let that spelling - used
            # by api/routes/variant_batches.py and node_runner.py - fall through.
            if alias.name in TEAM_SCOPED_MODELS:
                self.team_models.add(alias.name)
            # A module imported from a package (``from farna.db.models import
            # run``) is remembered so ``run.Run`` resolves; a model class is not.
            if node.level == 0 and node.module is not None and _is_models_module(f"{node.module}.{alias.name}") and not alias.name[:1].isupper():
                self._module_aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
            bound = alias.asname or alias.name
            if bound in TEAM_SCOPED_MODELS:
                self.team_models.add(bound)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname is not None and _is_models_module(alias.name):
                # ``import farna.db.models as models`` binds ``models`` to the
                # package. A plain ``import farna.db.models`` binds the ROOT name
                # ``farna``, so the reference already reads as the full dotted
                # path - registering it would rewrite every other ``farna.*``
                # reference through the models package.
                self._module_aliases[alias.asname] = alias.name
            bound = (alias.asname or alias.name).rsplit(".", 1)[-1]
            if bound in TEAM_SCOPED_MODELS:
                self.team_models.add(bound)
        self.generic_visit(node)

    def _resolve_module_path(self, dotted: str) -> str:
        """Rewrite a qualified reference through the module aliases it uses."""
        root, separator, rest = dotted.partition(".")
        imported = self._module_aliases.get(root)
        if imported is None:
            return dotted
        if dotted == imported or dotted.startswith(imported + "."):
            return dotted
        return imported + (separator + rest if separator else "")

    def _is_engine_base(self, node: ast.expr) -> bool:
        """Whether *node* is an engine-shaped base for ``.connect()`` / ``.begin()``.

        Either the code declared the name as an engine (``x = create_async_engine(...)``,
        ``async_engine: AsyncEngine``) or the name is engine-shaped
        (``engine``, ``aengine``, ``self._engine``). A ``Session`` / ``Connection``
        base matches neither, so ``session.begin()`` and ``conn.begin()`` stay out.
        """
        if isinstance(node, ast.Name):
            return node.id in self._engine_names or _looks_like_engine_name(node.id)
        if isinstance(node, ast.Attribute):
            dotted = _dotted_name(node)
            if dotted is None:
                return False
            if dotted in self._engine_names:
                return True
            return _looks_like_engine_name(dotted.rsplit(".", 1)[-1])
        if isinstance(node, ast.Call):
            callee = _engine_factory_callee(node)
            if callee is not None:
                return True
            name = _callee_name(node.func)
            return name is not None and _looks_like_engine_name(name)
        if isinstance(node, ast.Await):
            return self._is_engine_base(node.value)
        return False

    def visit_Call(self, node: ast.Call) -> None:
        name = _callee_name(node.func)
        if name is not None:
            if _is_session_factory_callee(name):
                self.acquisitions.append(_Acquisition(callee=name, lineno=node.lineno, scope=".".join(self._scope) or "<module>"))
            elif isinstance(node.func, ast.Attribute) and node.func.attr in CONNECTION_OPENER_ATTRS and self._is_engine_base(node.func.value):
                # ``async with engine.connect() as conn:`` / ``engine.begin()``
                # never touches a sessionmaker, so the acquisition lens missed
                # the whole lane - and with it both the grant rule and the
                # org-scope rule the module was relying on.
                callee = _dotted_name(node.func) or node.func.attr
                self.acquisitions.append(_Acquisition(callee=callee, lineno=node.lineno, scope=".".join(self._scope) or "<module>"))
            if name in GRANT_FUNCTION_NAMES:
                self.grants.append(name)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in TEAM_SCOPED_MODELS:
            self.team_models.add(node.id)
        elif node.id == "AsyncSessionLocal":
            # The process factory object: acquired even when it is assigned to a
            # name and called later (``factory = AsyncSessionLocal``).
            self.acquisitions.append(_Acquisition(callee=node.id, lineno=node.lineno, scope=".".join(self._scope) or "<module>"))
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = _dotted_name(node)
        if dotted is not None:
            # Resolve ``models.Run`` / ``farna.db.models.Run`` / ``run_model.Run``
            # through the import bindings and test the MODEL position, so a
            # module-qualified reference counts wherever it appears.
            model = _model_referenced_by_path(self._resolve_module_path(dotted))
            if model is not None:
                self.team_models.add(model)
        if isinstance(node.value, ast.Name) and node.value.id in TEAM_SCOPED_MODELS:
            self.team_models.add(node.value.id)
        elif node.attr == "AsyncSessionLocal":
            self.acquisitions.append(_Acquisition(callee=node.attr, lineno=node.lineno, scope=".".join(self._scope) or "<module>"))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and id(node) not in self._docstring_ids and _RAW_ORG_SCOPE_SQL.search(node.value):
            self.raw_org_scope_lines.append(node.lineno)
        self.generic_visit(node)


def _scan_source(module: str, source: str) -> _ModuleFacts:
    """Scan one module's source. Pure, so the synthetic controls use the same code."""
    tree = ast.parse(source)
    visitor = _ModuleVisitor(_docstring_constant_ids(tree), _declared_engine_names(tree))
    visitor.visit(tree)
    return _ModuleFacts(
        module=module,
        acquisitions=tuple(visitor.acquisitions),
        team_models=frozenset(visitor.team_models),
        grants=tuple(visitor.grants),
        raw_org_scope_lines=tuple(sorted(visitor.raw_org_scope_lines)),
    )


def _in_scope(module: str) -> bool:
    """Whether *module* is scanned at all (see ``SKIP_PREFIXES``)."""
    return not module.startswith(SKIP_PREFIXES)


@cache
def _current_facts() -> dict[str, _ModuleFacts]:
    """Every in-scope module's facts, keyed by its path under ``src/farna``."""
    facts: dict[str, _ModuleFacts] = {}
    for path, source in iter_source_text(SRC_DIR):
        module = path.relative_to(SRC_DIR).as_posix()
        if not _in_scope(module):
            continue
        facts[module] = _scan_source(module, source)
    return facts


# ---------------------------------------------------------------------------
# The two rules
# ---------------------------------------------------------------------------


def _current_offenders() -> dict[str, _ModuleFacts]:
    """Background readers that do NOT route their acquisition through the grant."""
    return {module: fact for module, fact in _current_facts().items() if fact.needs_grant and not fact.routed_through_grant}


def _current_raw_org_scope() -> dict[str, _ModuleFacts]:
    """Modules that restate the org-scope write outside the grant definition modules."""
    return {module: fact for module, fact in _current_facts().items() if fact.raw_org_scope_lines and module not in GRANT_DEFINITION_MODULES}


# ---------------------------------------------------------------------------
# The allowlist
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AllowlistEntry:
    """One checked-in justification for a module that may skip the rule."""

    rule: str
    module: str
    category: str
    reason: str


def _read_allowlist() -> tuple[_AllowlistEntry, ...]:
    """Every non-comment allowlist line, in file order.

    A line that does not carry exactly four fields fails loudly with its own line
    number: a silently mis-parsed entry would drop an exemption (making the gate
    fire on a deliberate case) or, worse, drop the reason that justifies it.
    """
    entries: list[_AllowlistEntry] = []
    for lineno, raw in enumerate(ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split(_FIELD_SEPARATOR)
        if len(fields) != 4:
            msg = f"{ALLOWLIST_PATH.name}:{lineno}: expected 4 fields separated by {_FIELD_SEPARATOR!r}, got {len(fields)}: {stripped!r}"
            raise AssertionError(msg)
        rule, module, category, reason = (field.strip() for field in fields)
        entries.append(_AllowlistEntry(rule=rule, module=module, category=category, reason=reason))
    return tuple(entries)


def _allowlisted(rule: str) -> frozenset[str]:
    """The modules the allowlist excuses for *rule*."""
    return frozenset(entry.module for entry in _read_allowlist() if entry.rule == rule)


def _format_offenders(offenders: dict[str, _ModuleFacts]) -> list[str]:
    """Render each offending module with the acquisition sites that tripped it."""
    rendered: list[str] = []
    for module, fact in sorted(offenders.items()):
        where = "\n".join(f"      {acquisition.callee}() at line {acquisition.lineno} in {acquisition.scope}" for acquisition in fact.acquisitions)
        rendered.append(f"  {module} (team-scoped: {', '.join(sorted(fact.team_models))})\n{where}")
    return rendered


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def test_every_ungranted_background_reader_routes_through_the_background_grant() -> None:
    """A module that opens its own session AND reads a team-scoped model must get
    its session from ``background_session`` / ``apply_background_grant``, or hold
    an allowlist entry with a category and a reason.

    Anything else is an org-only session that will silently under-read the runs
    family the moment ADR 070 Phase 1B flips it, and report success on zero rows.
    """
    allowlisted = _allowlisted("acquisition")
    offenders = {module: fact for module, fact in _current_offenders().items() if module not in allowlisted}
    rendered = _format_offenders(offenders)
    assert not offenders, (
        f"Found {len(offenders)} module(s) that open their own database session and read a\n"
        "team-scoped model without the ADR 070 section 3 background grant.\n"
        "Acquire the session with `async with background_session(org_id, ...) as session:` (or apply\n"
        "`apply_background_grant(session, org_id)` inside an already-open transaction). If the module\n"
        "legitimately must not (request-scoped, caller-granted, system bypass, audit-only, ...), add\n"
        "one line to tests/architecture/background_grant_allowlist.txt with a category and a reason.\n\n" + "\n\n".join(rendered)
    )


def test_allowlist_has_no_stale_entries() -> None:
    """Every allowlist entry must still describe a real offender.

    When a lane is converted, its entry must go in the same change: the list can
    only shrink, so a fixed lane cannot silently re-open and a stale entry cannot
    keep excusing the NEXT ungranted lane added to that module.
    """
    offenders = set(_current_offenders())
    raw_org_scope = set(_current_raw_org_scope())
    stale: list[str] = []
    for entry in _read_allowlist():
        if entry.rule == "acquisition" and entry.module not in offenders:
            stale.append(f"  acquisition | {entry.module} - no longer opens an ungranted session; delete this entry")
        elif entry.rule == "raw_org_scope" and entry.module not in raw_org_scope:
            stale.append(f"  raw_org_scope | {entry.module} - no longer restates the org scope; delete this entry")
    assert not stale, f"{len(stale)} background-grant allowlist entry/entries no longer match the tree.\nThe allowlist only shrinks: remove each entry in the change that converted (or deleted) the lane.\n\n" + "\n".join(stale)


def test_org_scope_is_defined_only_in_the_grant_modules() -> None:
    """``db/rls.py`` and ``db/background.py`` are the only definitions of the org
    scope. A module carrying its own ``set_config('app.organisation_id', ...)``
    has re-defined it, so a fix to the one definition cannot reach it - the
    duplication a Phase 1A review found in the sweep transactions.
    """
    allowlisted = _allowlisted("raw_org_scope")
    offenders = {module: fact for module, fact in _current_raw_org_scope().items() if module not in allowlisted}
    rendered = [f"  {module} at line(s) {', '.join(str(line) for line in fact.raw_org_scope_lines)}" for module, fact in sorted(offenders.items())]
    assert not offenders, (
        f"Found {len(offenders)} module(s) that write app.organisation_id with a literal set_config()\n"
        "outside the grant definition modules (db/rls.py, db/background.py).\n"
        "Call `farna.db.rls.set_rls_org(session, org_id)` (or background_session / apply_background_grant)\n"
        "so the org scope keeps exactly one definition. If the statement is the ADR 070 section 3\n"
        "team-blind save/restore escape, add a `raw_org_scope` allowlist entry with a category and a reason.\n\n" + "\n".join(rendered)
    )


def test_allowlist_entries_are_well_formed() -> None:
    """Every entry names a real module, a known rule, a known category and a real
    reason. A category with no justification is a rubber stamp, so the reason
    must read as a sentence rather than a placeholder."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for entry in _read_allowlist():
        if entry.rule not in _ALLOWLIST_RULES:
            problems.append(f"  {entry.module}: unknown rule {entry.rule!r} (expected one of {sorted(_ALLOWLIST_RULES)})")
        if entry.category not in BACKGROUND_GRANT_CATEGORIES:
            problems.append(f"  {entry.module}: unknown category {entry.category!r}")
        if len(entry.reason) < _MIN_REASON_LENGTH:
            problems.append(f"  {entry.module}: reason is too short to justify the exemption ({entry.reason!r})")
        if not (SRC_DIR / entry.module).is_file():
            problems.append(f"  {entry.module}: no such module under src/farna")
        if (entry.rule, entry.module) in seen:
            problems.append(f"  {entry.module}: duplicate {entry.rule} entry")
        seen.add((entry.rule, entry.module))
    assert not problems, "background_grant_allowlist.txt is malformed:\n" + "\n".join(problems)


def test_allowlist_is_canonical() -> None:
    """Entries are sorted by (rule, module) and separated by exactly four fields,
    so regeneration is idempotent and a review diff is one line per lane."""
    entries = _read_allowlist()
    keys = [(entry.rule, entry.module) for entry in entries]
    assert keys == sorted(keys), "background_grant_allowlist.txt is not sorted by (rule, module)"


# ---------------------------------------------------------------------------
# Enumerator guards - a scan that silently matched nothing would pass vacuously
# ---------------------------------------------------------------------------


def test_scan_sees_the_granted_lanes() -> None:
    """The grant predicate must keep recognising the converted lanes.

    If the grant lens broke, every converted lane would become an offender and the
    gate would fail loudly - but if BOTH lenses broke together the gate would pass
    vacuously. This pins the positive side: these modules are detected AND are
    excused by their own ``background_session`` / ``apply_background_grant`` call,
    not by the allowlist.
    """
    facts = _current_facts()
    granted = {module for module, fact in facts.items() if fact.routed_through_grant}
    expected = {
        "core/cron_helpers.py",
        "core/notifier/__init__.py",
        "core/pipeline_execution.py",
        "core/saq_worker.py",
        "core/worker_handoff.py",
    }
    missing = expected - granted
    assert not missing, f"the scan no longer sees the grant call in: {sorted(missing)}"
    excused_by_grant = expected - set(_current_offenders())
    assert excused_by_grant == expected, f"these granted lanes are still reported as offenders: {sorted(expected - excused_by_grant)}"


def test_scan_sees_the_known_ungranted_lanes() -> None:
    """The acquisition lens plus the model lens must still flag the live
    org-only lanes, so a regression in either cannot make the gate vacuous."""
    offenders = set(_current_offenders())
    expected = {
        "core/dispatch.py",
        "core/hitl_manager/expiry_job.py",
        "core/pipeline_engine/node_runner.py",
        "db/crud/run.py",
    }
    missing = expected - offenders
    assert not missing, f"the scan no longer flags these ungranted lanes: {sorted(missing)}"


def test_scan_ignores_modules_without_a_team_scoped_model() -> None:
    """Precision guard: a module that opens sessions but owns no team-scoped table
    cannot under-read one, so it must never be an offender.

    ``core/hitl_email_alerts.py``, ``core/run_teardown.py`` and
    ``connectors/shell/__init__.py`` each acquire a session and read org-scoped
    tables only.
    """
    facts = _current_facts()
    acquirers_without_models = {module for module, fact in facts.items() if fact.opens_session and not fact.team_models}
    assert {"core/hitl_email_alerts.py", "core/run_teardown.py", "connectors/shell/__init__.py"} <= acquirers_without_models
    offenders = set(_current_offenders())
    leaked = offenders & acquirers_without_models
    assert not leaked, f"modules with no team-scoped model were flagged: {sorted(leaked)}"


def test_scan_ignores_statement_factories() -> None:
    """A ``*_factory`` that builds a SQL statement is not a session acquisition.

    ``db/crud/run_node_outputs.py`` and ``core/pipeline_engine/workspace_input_audit.py``
    call a ``insert_factory`` (``sqlalchemy.postgresql.insert``), and
    ``db/crud/org_deletion.py`` builds a ``snapshot_factory`` from an
    ``async_sessionmaker``. Only the last of the three opens a session, and the
    gate must agree with that reading.
    """
    facts = _current_facts()
    assert facts["db/crud/run_node_outputs.py"].opens_session is False
    assert facts["core/pipeline_engine/workspace_input_audit.py"].opens_session is False
    assert facts["db/crud/org_deletion.py"].opens_session is True


def test_scan_excludes_migrations() -> None:
    """The migration tree is historical and is where the RLS policies themselves
    live; scanning it would fire the org-scope rule on the policy text."""
    scanned = set(_current_facts())
    assert not {module for module in scanned if module.startswith(SKIP_PREFIXES)}, "the migration tree leaked into the scanned set"
    assert "db/migrations/versions/0351_baseline_rls.py" not in scanned


def test_team_scoped_model_set_covers_every_tripwire_table() -> None:
    """The model list this gate matches must cover the tables the tripwire already
    treats as team-scoped.

    ``db.rls_tripwire.TEAM_SCOPED_TABLES`` is the authoritative table set: the
    eleven declared ``rls_team_isolation`` tables plus the runs family Phase 1B
    flips. If a table joins it and its model is missing here, the gate would go
    blind to that model's readers - the exact silent under-read it exists to
    prevent - so the two lists are pinned together.
    """
    from farna.db.models import Base
    from farna.db.rls_tripwire import TEAM_SCOPED_TABLES

    mapped = {mapper.class_.__name__: mapper.class_.__tablename__ for mapper in Base.registry.mappers if mapper.class_.__tablename__ in TEAM_SCOPED_TABLES}
    missing_models = set(mapped) - TEAM_SCOPED_MODELS
    assert not missing_models, f"team-scoped models the gate does not scan: {sorted(missing_models)}"
    beyond_the_tripwire = set(TEAM_SCOPED_MODELS) - set(mapped)
    assert beyond_the_tripwire == TEAM_SCOPED_BEYOND_THE_TRIPWIRE, (
        "the set of models this gate treats as team-scoped beyond the tripwire's table list changed: "
        f"new={sorted(beyond_the_tripwire - TEAM_SCOPED_BEYOND_THE_TRIPWIRE)} "
        f"gone={sorted(TEAM_SCOPED_BEYOND_THE_TRIPWIRE - beyond_the_tripwire)}. "
        "Add the model to TEAM_SCOPED_MODELS and justify it here, or remove it from TEAM_SCOPED_MODELS."
    )


def test_background_module_defines_both_grant_entry_points() -> None:
    """Anchor the gate to the module it enforces: the allowlist and the failure
    message both name ``background_session`` and ``apply_background_grant``, so a
    rename of either must fail here rather than quietly weakening the gate."""
    facts = _current_facts()
    background = facts["db/background.py"]
    defined = {node.name for node in ast.walk(ast.parse((SRC_DIR / "db/background.py").read_text(encoding="utf-8"))) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert defined >= GRANT_FUNCTION_NAMES
    assert not background.raw_org_scope_lines


# ---------------------------------------------------------------------------
# Synthetic positive/negative controls for each lens
# ---------------------------------------------------------------------------


def test_acquisition_lens_flags_every_documented_spelling() -> None:
    """Synthetic control: each spelling the predicate promises to catch does trip it."""
    spellings = (
        "factory = async_sessionmaker(engine, expire_on_commit=False)\n",
        "factory = sessionmaker(engine)\n",
        "from farna.db.session import AsyncSessionLocal\nsession = AsyncSessionLocal()\n",
        "async with session_factory() as session:\n    pass\n",
        "async with self._session_factory() as session:\n    pass\n",
        "factory = engine_session_factory()\n",
        "factory = _open_factory()\n",
        "factory = _make_session_factory(a, b)\n",
        "factory = get_or_create_session_factory(engine)\n",
    )
    for source in spellings:
        facts = _scan_source("synthetic.py", source)
        assert facts.opens_session, f"acquisition lens missed: {source!r}"


def test_acquisition_lens_flags_engine_level_connections() -> None:
    """Synthetic control: ``connect()`` / ``begin()`` on an engine is an acquisition.

    An engine-level connection never touches a sessionmaker, so the original lens
    saw no acquisition at all and the lane evaded both the grant rule and the raw
    org-scope rule. Each spelling the predicate promises to catch is pinned here.
    """
    spellings = (
        "async with engine.connect() as conn:\n    pass\n",
        "async with async_engine.connect() as conn, conn.begin():\n    pass\n",
        "async with self._engine.connect() as conn:\n    pass\n",
        "async with aengine.begin() as conn:\n    pass\n",
        "lock_conn = await engine.connect()\n",
        "eng = create_async_engine(url)\nasync with eng.connect() as conn:\n    pass\n",
        "bind = create_engine(url)\nwith bind.begin() as conn:\n    pass\n",
        "async def sweep(pool: AsyncEngine) -> None:\n    async with pool.connect() as conn:\n        pass\n",
    )
    for source in spellings:
        facts = _scan_source("synthetic.py", source)
        assert facts.opens_session, f"acquisition lens missed an engine connection: {source!r}"


def test_acquisition_lens_ignores_non_engine_connection_opens() -> None:
    """Synthetic control: ``begin()``/``connect()`` on a session or connection is not
    a new acquisition - the session was already counted when it was made."""
    negatives = (
        "async with session.begin():\n    pass\n",
        "async with conn.begin():\n    pass\n",
        "transaction = connection.begin()\n",
        "async with httpx_client.connect() as stream:\n    pass\n",
    )
    for source in negatives:
        facts = _scan_source("synthetic.py", source)
        assert facts.opens_session is False, f"acquisition lens false-positived on: {source!r}"


def test_acquisition_lens_ignores_non_session_factories() -> None:
    """Synthetic control: statement and client factories acquire no session."""
    negatives = (
        "stmt = insert_factory(RunNodeOutput).values(**values)\n",
        "factory = snapshot_factory(bind=conn)\n",
        "client = _client_factory(settings)\n",
        "coro = coro_factory()\n",
    )
    for source in negatives:
        facts = _scan_source("synthetic.py", source)
        assert facts.opens_session is False, f"acquisition lens false-positived on: {source!r}"


def test_model_lens_reads_imports_and_attributes_not_text() -> None:
    """Synthetic control: the model lens sees ``Run``/``Run.id`` bindings, a bare,
    aliased or module-qualified import, and ignores the word 'run' in a docstring
    or identifier."""
    positives = (
        "from farna.db.models import Run\n",
        "from farna.db.models import Run as RunModel\n",
        "stmt = select(Run).where(Run.id == run_id)\n",
        "async def f(session):\n    return await session.get(Pipeline, pid)\n",
        "import farna.db.models as models\nstmt = select(models.Run)\n",
        "import farna.db.models\nstmt = select(farna.db.models.Run)\n",
        "from farna.db.models import run as run_model\nstmt = select(run_model.Run)\n",
    )
    for source in positives:
        facts = _scan_source("synthetic.py", source)
        assert facts.team_models, f"model lens missed: {source!r}"
        assert facts.needs_grant is False, "this control has no acquisition and must not become an offender"
    negatives = (
        '"""This lane reads every run from the run table."""\nrun_id = 1\nrunning = True\n',
        "from farna.db.models import Account, Organisation\n",
        "import farna.db.models as models\nstmt = select(models.Organisation)\n",
        "from farna.db.models import run as run_model\nstmt = select(run_model.id)\n",
        "from farna.db.models import pipeline\n",
    )
    for source in negatives:
        facts = _scan_source("synthetic.py", source)
        assert not facts.team_models, f"model lens false-positived on: {source!r}"


def test_the_review_spellings_now_produce_needs_grant() -> None:
    """Synthetic control: the exact shapes the review found were silently
    ``needs_grant=False`` now satisfy the whole conjunction.

    Each case is a spelling from the tree - the aliased imports behind
    ``api/routes/variant_batches.py`` (``Run as RunModel``),
    ``core/pipeline_engine/node_runner.py`` (``Run as _RunModel``) and
    ``core/guardrails/conformance.py`` (``EnvironmentProfile as EpModel``), the
    module-qualified forms, and the engine sweeps in ``core/run_admission.py``
    (``async_engine.connect()`` / ``conn.begin()``). A lens that records the
    acquisition but not the model - or the model but not the acquisition -
    leaves ``needs_grant`` False, so asserting it here is the non-vacuity proof
    for each half at once. (Those real modules also import their model under its
    plain name, which is why they were still caught before this fix; the
    isolated spellings here are the gap that would bite a module using only the
    alias.)
    """
    cases = {
        "aliased import": "from farna.db.models.run import Run as RunModel\nfactory = async_sessionmaker(engine)\nq = select(RunModel)\n",
        "module alias attribute": "import farna.db.models as models\nfactory = async_sessionmaker(engine)\nq = select(models.Pipeline)\n",
        "direct module path": "import farna.db.models\nfactory = sessionmaker(engine)\nq = select(farna.db.models.Run)\n",
        "engine connect": "from farna.db.models.run import Run as _RunModel\nasync with async_engine.connect() as conn, conn.begin():\n    await conn.execute(select(_RunModel))\n",
        "engine begin": "from farna.db.models.environment_profile import EnvironmentProfile as EpModel\nbind = create_async_engine(url)\nasync with bind.begin() as conn:\n    await conn.execute(select(EpModel))\n",
    }
    expected_models = {
        "aliased import": "Run",
        "module alias attribute": "Pipeline",
        "direct module path": "Run",
        "engine connect": "Run",
        "engine begin": "EnvironmentProfile",
    }
    for label, source in cases.items():
        facts = _scan_source("synthetic.py", source)
        assert facts.needs_grant, f"{label}: still needs_grant=False - {source!r}"
        assert expected_models[label] in facts.team_models, f"{label}: model not recorded, got {sorted(facts.team_models)}"


def test_grant_lens_flags_both_spellings() -> None:
    """Synthetic control: both entry points are recognised, bare or attribute-qualified."""
    positives = (
        "async with background_session(org_id) as session:\n    pass\n",
        "await apply_background_grant(session, org_id)\n",
        "async with background.background_session(org_id) as session:\n    pass\n",
        "await background.apply_background_grant(session, org_id)\n",
    )
    for source in positives:
        facts = _scan_source("synthetic.py", source)
        assert facts.routed_through_grant, f"grant lens missed: {source!r}"
    negatives = (
        "await set_rls_org(session, org_id)\n",
        "await set_rls_execution_context(session)\n",
        '"""background_session is the only way."""\n',
    )
    for source in negatives:
        facts = _scan_source("synthetic.py", source)
        assert facts.routed_through_grant is False, f"grant lens false-positived on: {source!r}"


def test_org_scope_lens_flags_sql_but_not_prose() -> None:
    """Synthetic control: a real statement constant is flagged; the same text in a
    docstring (describing the grant) is prose, not a definition."""
    positive = "_SQL_SET_ORG_ID = \"SELECT set_config('app.organisation_id', :val, true)\"\n"
    assert _scan_source("synthetic.py", positive).raw_org_scope_lines == (1,)
    uppercase = "_SQL_SET_ORG_ID = \"SELECT SET_CONFIG('app.organisation_id', :val, true)\"\n"
    assert _scan_source("synthetic.py", uppercase).raw_org_scope_lines == (1,), "SQL keywords are case-insensitive, so SET_CONFIG must match"
    mixed_case = "stmt = text(\"select Set_Config('app.organisation_id', :val, true)\")\n"
    assert _scan_source("synthetic.py", mixed_case).raw_org_scope_lines == (1,)
    quoted = 'def f() -> None:\n    """Scope with ``set_config(\'app.organisation_id\', :val, true)``."""\n'
    assert not _scan_source("synthetic.py", quoted).raw_org_scope_lines
    other_gucs = "stmt = text(\"SELECT set_config('app.user_id', :val, true)\")\n"
    assert not _scan_source("synthetic.py", other_gucs).raw_org_scope_lines
    reading = "stmt = text(\"SELECT current_setting('app.organisation_id', true)\")\n"
    assert not _scan_source("synthetic.py", reading).raw_org_scope_lines
