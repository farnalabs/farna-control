#!/usr/bin/env python3
"""Diff-scoped mutation testing gated on ZERO NEW SURVIVORS (FAR-2706).

Coverage proves a line runs; it never proves a test *checks* the line. Mutation
testing is the only metric that measures test strength, but repo-wide mutation
is tens of thousands of core-hours and uninterpretable (5-15% of mutants are
equivalent), so this harness never computes a repo-wide mutation score.

Two modes, both deterministic - no LLM anywhere:

``diff`` (default)
    Map the pull request's changed lines, to the enclosing functions, to mutmut
    mutant key prefixes; run mutmut scoped to those changed functions with a
    10-15 minute budget; fail if a surviving mutant falls inside a changed
    function and is not listed in the reviewed baseline, and fail if a changed
    function is INCONCLUSIVE (no killed mutant, or any ``no tests`` /
    ``not checked`` / ``timeout`` / ``suspicious`` verdict among its mutants).

``kill-rate``
    Run mutmut over named modules and compare each module's kill rate against
    the committed floor in the same baseline file; fail on a regression. This
    is the weekly trend that replaces "did the score go up".

The pipeline is four explicit steps, each independently testable:

1. ``parse_diff``     - git unified diff -> ``{path: frozenset[changed lines]}``.
2. ``function_scopes`` - AST of the *current* file -> function/method spans,
   walked exactly the way mutmut 3 walks them: module-level functions and the
   DIRECT methods of a top-level class. A nested-class member is never
   trampolined by mutmut, so it is reported as unmutatable instead of gated.
3. ``mutant_prefixes`` - span -> ``<module>.<mangled-name>__mutmut_``; a mutant
   belongs to a function when its name starts with that prefix.
4. ``new_survivors``  - survived mutants inside the changed functions, minus the
   reviewed baseline AND minus the reviewed-equivalent register.

The two reviewed registers in the baseline file are DIFFERENT classes:

* ``survivors`` - tolerated-but-unkilled mutants; the ratchet guard freezes it
  against additions (adding one is a loosening), so this is effectively a
  shrink-only list.
* ``equivalent_survivors`` - mutants proven behaviour-equivalent to the original
  (no input can distinguish them). This is the honest remedy when a surviving
  mutant cannot be killed because it is not a real defect (FAR-3174): each entry
  carries a ``justification``, an ``owner`` and a ``reviewed`` date, the ratchet
  guard treats a well-formed addition as tightenable rather than loosening, and
  this gate fails closed if a registered equivalent is no longer generated for
  its (changed) function, so the register cannot rot.

Fail closed - a run that measured nothing is never a pass. A gated function is
CLEAN only when mutmut decided every one of its mutants and at least one was
KILLED. A function whose mutants are all ``no tests`` (mutmut exit 33), or which
has no generated mutant at all, is INCONCLUSIVE: there was no test to notice the
change, which is exactly the defect the gate exists to catch. So are ``timeout``,
``suspicious``, ``not checked``, ``skipped`` and ``segfault`` mutants - mutmut
never delivered a verdict, so the change is unproven either way.

Exit codes: 0 clean, 1 gate failure (new survivor / inconclusive / regression /
fail-closed), 2 budget exhausted (inconclusive - the run is not evidence either
way), 3 configuration error (bad budget, missing mutmut, unknown module),
4 NOT APPLICABLE (nothing changed inside ``[tool.mutmut] only_mutate``, so no
mutant was measured - a distinct non-zero code so "measured nothing" is
machine-distinguishable from a clean pass; the CI workflow surfaces it as a
warning and keeps the job green, never red - FAR-3201).
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import datetime as dt
import fnmatch
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
#: Single source of the backend project filename, so the two call sites that
#: build a path to it never repeat the literal (S1192).
PYPROJECT_FILENAME = "pyproject.toml"
PYPROJECT = BACKEND_DIR / PYPROJECT_FILENAME

#: Only Python under this prefix is in the mutation surface's path space.
SOURCE_ROOT = "backend/src/farna"

#: ``[tool.mutmut] source_paths`` are relative to ``backend/`` (``src/farna/...``).
SURFACE_PREFIX = "src/farna"

DEFAULT_BASELINE = "backend/tests/architecture/mutation_survivor_baseline.json"

DEFAULT_BUDGET_MINUTES = 12
MIN_BUDGET_MINUTES = 10
MAX_BUDGET_MINUTES = 15

EXIT_CLEAN = 0
EXIT_FAILED = 1
EXIT_BUDGET = 2
EXIT_CONFIG = 3
#: Nothing changed inside ``[tool.mutmut] only_mutate``, so the gate measured
#: nothing. This is deliberately NON-ZERO and distinct from :data:`EXIT_CLEAN`:
#: a caller (or a log parser) can tell "no mutant was measured" from "every
#: gated function is proven" without scraping English. The CI workflow maps it
#: to a green job with a ::warning:: annotation, because a docs-only or
#: out-of-surface PR must be visibly NOT APPLICABLE, never red (FAR-3201).
EXIT_NOT_APPLICABLE = 4

#: mutmut 3.8's separator between class and method in a mangled function name
#: (``mutmut.mutation.trampoline_templates.CLASS_NAME_SEPARATOR``). Pinned
#: here so the mapper has no import-time dependency on mutmut, and asserted
#: against the real constant by the unit tests.
CLASS_NAME_SEPARATOR = "\u01c1"

MUTANT_SUFFIX = "__mutmut_"

#: mutmut 3.8's exit-code -> status table (``mutmut.stats.status_by_exit_code``).
#: Pinned and drift-checked by the unit tests. In diff mode ``survived`` gates a
#: changed function and every status outside :data:`DIFF_DECIDED` makes it
#: inconclusive; ``caught by type check`` is NOT counted as a kill, because no
#: test was asked to notice the change.
EXIT_CODE_STATUS: dict[int | None, str] = {
    1: "killed",
    3: "killed",  # internal error in the test runner still means a kill
    0: "survived",
    5: "no tests",
    2: "check was interrupted by user",
    None: "not checked",
    33: "no tests",
    34: "skipped",
    35: "suspicious",
    36: "timeout",
    37: "caught by type check",
    -24: "timeout",
    24: "timeout",
    152: "timeout",
    255: "timeout",
    -11: "segfault",
    -9: "segfault",
}

#: Statuses a kill rate treats as "a test was asked to notice this and did".
KILL_RATE_KILLED = "killed"

#: Denominator statuses for a kill rate: everything that asked the suite for a
#: verdict. ``no tests`` / ``skipped`` / ``not checked`` never had a test to run
#: and are excluded, so an untested module cannot look strong.
KILL_RATE_MEASURED = frozenset({"killed", "survived", "timeout", "suspicious", "segfault"})

#: The only verdicts a GATED (changed) function's mutants may carry. Everything
#: else means mutmut never got a usable answer - ``no tests`` (exit 33: nothing
#: covers the function), ``not checked`` (mutmut wrote the key at generation time
#: and never ran it), ``timeout``, ``suspicious``, ``skipped``, ``segfault``,
#: ``check was interrupted by user`` - and a change nobody tested is exactly what
#: this gate must refuse to call clean.
DIFF_DECIDED = frozenset({"killed", "survived"})

#: The one status that proves a changed function's logic is constrained. A gated
#: function with zero kills (all survivors, or no mutants at all) is inconclusive.
DIFF_PROVEN = "killed"

_HUNK_RE = re.compile(r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@")
_PLUS_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(?P<path>\S+)$")
_TICKET_RE = re.compile(r"^FAR-\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: A base revision is a revision NAME, never an option. It cannot start with
#: ``-`` and admits only SHAs, branch/tag names (``origin/main``), ancestor/range
#: forms (``HEAD~3``, ``a..b``) and refspec punctuation, so a tainted value can
#: never be read by git as an option or smuggled as a second argument (S8705).
_GIT_REF_RE = re.compile(r"^(?a:\w)(?a:[\w./~^@{}-])*$")


class DiffParseError(ValueError):
    """The diff is not the git unified diff this harness understands."""


class BaselineError(ValueError):
    """The reviewed baseline is malformed; fail closed rather than guess."""


@dataclasses.dataclass(frozen=True)
class FunctionScope:
    """One mutation unit: the function/method mutmut wraps in a trampoline.

    ``qualname`` is dotted when the function is a method and bare for a
    module-level function. Nested-class members are retained only as
    ``mutmut_eligible=False`` evidence: mutmut does not trampoline them.
    ``start`` already includes decorators, so a change to a decorator attributes
    to the decorated function.
    """

    module: str
    qualname: str
    start: int
    end: int
    #: False when mutmut 3 never creates a trampoline for this function (see
    #: ``_is_mutmut_eligible``), so a change here cannot be mutation-tested.
    mutmut_eligible: bool = True

    @property
    def mangled(self) -> str:
        """mutmut's mangled function name for this scope."""
        class_name, _, func_name = self.qualname.rpartition(".")
        if class_name:
            return f"x{CLASS_NAME_SEPARATOR}{class_name}{CLASS_NAME_SEPARATOR}{func_name}"
        return f"x_{self.qualname}"

    @property
    def mutant_prefix(self) -> str:
        """Every mutant key for this function starts with this prefix."""
        return f"{self.module}.{self.mangled}{MUTANT_SUFFIX}"


@dataclasses.dataclass(frozen=True)
class MutationPlan:
    """What the diff resolved to: modules to run, functions to gate on."""

    changed: dict[str, frozenset[int]]
    scopes: tuple[FunctionScope, ...]
    modules: tuple[str, ...]
    uncovered_lines: dict[str, frozenset[int]]
    outside_surface: tuple[str, ...]
    #: Changed functions mutmut never mutates (nested/decorated/never-mutate).
    unmutatable: tuple[FunctionScope, ...] = ()
    #: Changed module-level lines for which mutmut has no function trampoline.
    unmutatable_lines: dict[str, frozenset[int]] = dataclasses.field(default_factory=dict)

    @property
    def prefixes(self) -> tuple[str, ...]:
        return tuple(sorted(scope.mutant_prefix for scope in self.scopes))


# ---------------------------------------------------------------------------
# 1. git diff -> changed lines per file
# ---------------------------------------------------------------------------
def parse_diff(diff_text: str) -> dict[str, frozenset[int]]:
    """Parse ``git diff --unified=0`` output into ``{repo-relative path: lines}``.

    Only the NEW side matters: those are the lines whose behaviour the pull
    request changed, and the functions that enclose them are the functions the
    mutation run must gate on.

    A pure deletion (``+start,0``) reports the line the deletion sits before,
    so deleting a statement inside a function still attributes to that function.

    Raises :class:`DiffParseError` on anything that is not a diff we understand
    rather than guessing - an unparsable diff must never silently pass.
    """
    changed: dict[str, set[int]] = {}
    current: str | None = None
    skipping_deleted = False
    saw_header = False
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            saw_header = True
            current = None
            skipping_deleted = False
        elif raw_line.startswith("+++ "):
            current, skipping_deleted = _apply_plus_header(raw_line, changed)
        elif raw_line.startswith("@@"):
            _apply_hunk_header(raw_line, current, skipping_deleted, changed)
    if diff_text.strip() and not saw_header:
        raise DiffParseError("diff has content but no 'diff --git' header; refusing to interpret it")
    return {path: frozenset(lines) for path, lines in changed.items()}


def _apply_plus_header(raw_line: str, changed: dict[str, set[int]]) -> tuple[str | None, bool]:
    """Record a ``+++`` file header; return ``(current path, skipping_deleted)``."""
    match = _PLUS_FILE_RE.match(raw_line)
    if not match:
        raise DiffParseError(f"unparsable +++ header: {raw_line!r}")
    path = match.group("path")
    # A deleted file has no new side: its hunks are on the old side only.
    if path == "/dev/null":
        return None, True
    changed.setdefault(path, set())
    return path, False


def _apply_hunk_header(raw_line: str, current: str | None, skipping_deleted: bool, changed: dict[str, set[int]]) -> None:
    """Attribute one hunk's new-side lines to the current file, if any."""
    if skipping_deleted:
        return
    if current is None:
        raise DiffParseError(f"hunk header before a usable +++ header: {raw_line!r}")
    changed[current].update(_parse_hunk_header(raw_line))


def _parse_hunk_header(raw_line: str) -> set[int]:
    match = _HUNK_RE.match(raw_line)
    if not match:
        raise DiffParseError(f"unparsable hunk header: {raw_line!r}")
    start = int(match.group("new_start"))
    count = int(match.group("new_count")) if match.group("new_count") is not None else 1
    if count == 0:
        # Pure deletion: attribute to the line it sits before (1 when at BOF).
        return {max(start, 1)}
    return set(range(start, start + count))


# ---------------------------------------------------------------------------
# 2. AST -> function scopes (mutmut's walk, exactly)
# ---------------------------------------------------------------------------
def module_name_for_path(relpath: str) -> str:
    """``backend/src/farna/core/x/rules.py`` -> ``farna.core.x.rules``.

    ``__init__.py`` drops the trailing segment because mutmut's own mutant names
    do (``get_mutant_name`` strips ``.__init__``), keeping keys comparable.
    """
    path = relpath.replace("\\", "/")
    path = path.removeprefix("backend/")
    path = path.removeprefix("src/")
    if not path.endswith(".py"):
        raise ValueError(f"not a python source path: {relpath!r}")
    module = path[: -len(".py")].replace("/", ".")
    return module.removesuffix(".__init__")


def function_scopes(source: str, module: str, *, filename: str = "<source>") -> list[FunctionScope]:
    """Every mutmut-relevant function in ``source``, in source order.

    Mutmut's ``OuterFunctionProvider`` indexes module-level functions and the
    DIRECT methods of top-level classes. It does not recurse into nested
    classes, so their methods are returned as ``mutmut_eligible=False`` evidence
    for the plan but never enter ``scopes`` or the mutmut filter.
    """
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise ValueError(f"{filename}: not valid Python: {exc}") from exc
    scopes: list[FunctionScope] = []
    _collect_scopes(tree.body, module=module, class_prefix="", into=scopes, nested_class=False)
    return sorted(scopes, key=lambda scope: (scope.start, scope.end, scope.qualname))


def _collect_scopes(
    body: list[ast.stmt],
    *,
    module: str,
    class_prefix: str,
    into: list[FunctionScope],
    nested_class: bool,
) -> None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            into.append(
                FunctionScope(
                    module=module,
                    qualname=f"{class_prefix}.{node.name}" if class_prefix else node.name,
                    start=_start_line(node),
                    end=node.end_lineno or node.lineno,
                    mutmut_eligible=not nested_class and _is_mutmut_eligible(node),
                )
            )
        elif isinstance(node, ast.ClassDef):
            # Mutmut trampolines only direct methods of a top-level class. Keep
            # nested-class methods as explicit unmutatable evidence, but never
            # make them eligible scopes or recurse them into the mutmut filter.
            next_prefix = f"{class_prefix}.{node.name}" if class_prefix else node.name
            _collect_scopes(node.body, module=module, class_prefix=next_prefix, into=into, nested_class=bool(class_prefix) or nested_class)


#: Names mutmut never generates a trampoline for, however they are declared.
NEVER_MUTATE_FUNCTION_NAMES = frozenset({"__getattribute__", "__setattr__", "__new__"})

#: The only decorators under which mutmut still mutates the function body. Every
#: other decorator (``@property``, ``@lru_cache``, a route decorator...) makes
#: mutmut skip the whole function, so a change there has no mutants to kill.
MUTATABLE_DECORATORS = frozenset({"staticmethod", "classmethod"})


def _is_mutmut_eligible(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Mirror mutmut 3's decorated-function decision exactly.

    ``MutationVisitor._skip_node_and_children`` skips an undecorated function's
    mutants only for the never-mutate names; a decorated function is mutated
    ONLY when it carries exactly ONE decorator and that decorator is the bare
    name ``staticmethod`` or ``classmethod``. Two decorators, or any other
    decorator (``@property``, ``@lru_cache``, a route decorator), means mutmut
    generates no mutant for the function at all.
    """
    if node.name in NEVER_MUTATE_FUNCTION_NAMES:
        return False
    if not node.decorator_list:
        return True
    if len(node.decorator_list) != 1:
        return False
    (decorator,) = node.decorator_list
    return isinstance(decorator, ast.Name) and decorator.id in MUTATABLE_DECORATORS


def _start_line(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    decorators = [decorator.lineno for decorator in node.decorator_list]
    return min([node.lineno, *decorators])


def affected_scopes(scopes: list[FunctionScope], changed_lines: frozenset[int]) -> list[FunctionScope]:
    """Scopes whose span contains at least one changed line."""
    return [scope for scope in scopes if any(scope.start <= line <= scope.end for line in changed_lines)]


def uncovered_lines(scopes: list[FunctionScope], changed_lines: frozenset[int]) -> frozenset[int]:
    """Changed lines outside every function: mutmut generates no mutant for these."""
    covered = {line for scope in scopes for line in range(scope.start, scope.end + 1)}
    return frozenset(line for line in changed_lines if line not in covered)


# ---------------------------------------------------------------------------
# 3. Diff + surface -> mutation plan
# ---------------------------------------------------------------------------
def load_mutation_surface(pyproject_path: Path = PYPROJECT) -> tuple[str, ...]:
    """The effective MUTABLE surface from ``[tool.mutmut]``, as fnmatch patterns.

    ``source_paths`` is the copy root: mutmut COPIES every file under it into
    ``mutants/`` so the mutated package is importable, and only mutates the
    files that pass ``only_mutate``. That split is what lets the gate keep a
    small generation cost (mutate three modules) without breaking the import of
    the rest of the package (type it all in). When ``only_mutate`` is set it is
    the real surface and the gate must not claim more than that; otherwise the
    surface is ``source_paths`` itself.

    Patterns are matched with ``fnmatch`` against the ``backend/``-relative path
    (``fnmatch``'s ``*`` crosses ``/``, so ``src/farna/core/x/*`` covers the
    whole subtree).
    """
    import tomllib

    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    try:
        tool = data["tool"]["mutmut"]
    except KeyError as exc:
        raise ValueError(f"{pyproject_path}: no [tool.mutmut] table") from exc
    source_paths = _string_list(tool.get("source_paths"), pyproject_path, "source_paths")
    only_mutate = _string_list(tool.get("only_mutate", []), pyproject_path, "only_mutate")
    if only_mutate:
        return tuple(sorted(pattern.replace("\\", "/") for pattern in only_mutate))
    patterns: list[str] = []
    for entry in source_paths:
        normalised = entry.replace("\\", "/").rstrip("/")
        patterns.append(normalised if normalised.endswith(".py") else f"{normalised}/*")
    return tuple(sorted(patterns))


def _string_list(value: Any, pyproject_path: Path, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(entry, str) and entry for entry in value):
        raise ValueError(f"{pyproject_path}: [tool.mutmut] {key} must be a list of non-empty strings")
    return value


def path_in_surface(relpath: str, surface: tuple[str, ...]) -> bool:
    """True when the repo-relative path is inside the effective mutable surface."""
    if not relpath.startswith(SOURCE_ROOT):
        return False
    backend_relative = relpath[len("backend/") :].replace("\\", "/")
    return any(fnmatch.fnmatchcase(backend_relative, pattern) for pattern in surface)


def build_plan(
    changed: dict[str, frozenset[int]],
    *,
    repo_root: Path = REPO_ROOT,
    surface: tuple[str, ...],
) -> MutationPlan:
    """Resolve a parsed diff into the modules to run and the functions to gate."""
    scopes: list[FunctionScope] = []
    modules: set[str] = set()
    outside: list[str] = []
    uncovered: dict[str, frozenset[int]] = {}
    in_surface: dict[str, frozenset[int]] = {}
    unmutatable: list[FunctionScope] = []
    for relpath in sorted(changed):
        lines = changed[relpath]
        if not relpath.endswith(".py") or not relpath.startswith(SOURCE_ROOT):
            continue
        if not path_in_surface(relpath, surface):
            outside.append(relpath)
            continue
        source_path = repo_root / relpath
        if not source_path.is_file():
            # Deleted file: no mutants can exist on the new side.
            continue
        in_surface[relpath] = lines
        module = module_name_for_path(relpath)
        file_scopes = function_scopes(source_path.read_text(encoding="utf-8"), module, filename=relpath)
        hits = affected_scopes(file_scopes, lines)
        gated = [scope for scope in hits if scope.mutmut_eligible]
        unmutatable.extend(scope for scope in hits if not scope.mutmut_eligible)
        scopes.extend(gated)
        if gated:
            modules.add(module)
        # Always compute changed lines outside a function, even when another
        # changed line in this same file hit a function. A module-level edit
        # must never disappear merely because the file also has a gated method.
        outside_functions = uncovered_lines(file_scopes, lines)
        if outside_functions:
            uncovered[relpath] = outside_functions
    return MutationPlan(
        changed=in_surface,
        scopes=tuple(scopes),
        modules=tuple(sorted(modules)),
        uncovered_lines=uncovered,
        outside_surface=tuple(outside),
        unmutatable=tuple(unmutatable),
        unmutatable_lines={path: lines for path, lines in uncovered.items() if lines},
    )


def module_key_prefixes(module: str) -> tuple[str, str]:
    """Mutant-key prefixes for ONE module's own units.

    ``<module>.x_`` catches module-level functions; ``<module>.x<sep>`` catches
    methods. Neither crosses the dot that separates a submodule, so running the
    package ``farna.core.graph_validator`` does not re-run
    ``farna.core.graph_validator.rules``.
    """
    return (f"{module}.x_", f"{module}.x{CLASS_NAME_SEPARATOR}")


def mutant_wildcards(module: str) -> list[str]:
    """fnmatch patterns mutmut accepts to scope a run to ONE module's own units."""
    return [f"{prefix}*" for prefix in module_key_prefixes(module)]


def scope_wildcard_factory(scopes: tuple[FunctionScope, ...]) -> Callable[[str], list[str]]:
    """Module -> fnmatch factory scoped to the gated functions' mutant prefixes.

    Diff mode must measure only the functions the pull request touched: mutmut
    still generates every mutant in the configured surface, but filtering the
    run to the changed functions keeps the per-mutant test loop inside the
    10-15 minute budget even for a large module such as graph_validator.
    """
    by_module: dict[str, set[str]] = {}
    for scope in scopes:
        by_module.setdefault(scope.module, set()).add(f"{scope.mutant_prefix}*")

    def factory(module: str) -> list[str]:
        return sorted(by_module.get(module, ()))

    return factory


def module_subtree_prefixes(module: str) -> tuple[str, ...]:
    """Mutant-key prefixes for a module AND everything beneath it.

    The weekly trend's unit is the module as a reviewer thinks of it: the
    package ``farna.core.graph_validator`` includes ``.mask_sentinel``,
    ``._types`` and the rest, not only its ``__init__``.
    """
    return (f"{module}.",)


def module_subtree_wildcards(module: str) -> list[str]:
    """One mutmut filter covering a module and its submodules."""
    return [f"{module}.*"]


# ---------------------------------------------------------------------------
# 4. Results -> survivors
# ---------------------------------------------------------------------------
def read_mutant_statuses(mutants_dir: Path) -> dict[str, str]:
    """Every recorded mutant verdict under ``mutants_dir``, from mutmut's ``.meta`` files.

    ``mutants/<source path>.meta`` is mutmut's own per-module result store
    (``SourceFileMutationData``); reading it is the same data ``mutmut results``
    prints, without parsing a progress display.
    """
    statuses: dict[str, str] = {}
    if not mutants_dir.is_dir():
        return statuses
    for meta_path in sorted(mutants_dir.glob("**/*.meta")):
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"{meta_path}: unreadable mutant metadata: {exc}") from exc
        exit_codes = payload.get("exit_code_by_key")
        if not isinstance(exit_codes, dict):
            raise ValueError(f"{meta_path}: missing exit_code_by_key")
        for name, exit_code in exit_codes.items():
            statuses[name] = EXIT_CODE_STATUS.get(exit_code, "suspicious")
    return statuses


def mutants_for_prefixes(statuses: dict[str, str], prefixes: tuple[str, ...]) -> dict[str, str]:
    return {name: status for name, status in statuses.items() if any(name.startswith(prefix) for prefix in prefixes)}


def new_survivors(statuses: dict[str, str], prefixes: tuple[str, ...], baseline: frozenset[str], equivalents: frozenset[str] = frozenset()) -> list[str]:
    """Survivors inside the gated functions that neither the reviewed baseline
    nor the reviewed-equivalent register allows.

    ``equivalents`` is the FAR-3174 remedy: a survived mutant named there is a
    proven behaviour-equivalent, not an untested change, so it is exempt exactly
    like a ``survivors`` entry - but it lives in a distinct register the ratchet
    guard treats as tightenable (a well-formed addition passes) instead of as a
    loser baseline (an addition fails).
    """
    in_scope = mutants_for_prefixes(statuses, prefixes)
    allowed = baseline | equivalents
    return sorted(name for name, status in in_scope.items() if status == "survived" and name not in allowed)


def stale_equivalents(statuses: dict[str, str], gated_prefixes: tuple[str, ...], equivalents: frozenset[str]) -> list[str]:
    """Registered equivalent mutants that are no longer a needed exemption.

    An ``equivalent_survivors`` entry only earns its place while the mutant it
    names actually SURVIVES a gated function. If this run measured that function
    (the key starts with a gated prefix) and the mutant is not surviving, the
    exemption is no longer needed and the gate fails closed so the register is
    cleaned instead of lingering forever:

    * the mutant is ABSENT from the generated mutants - the code changed under
      the exemption, so the entry names a mutant that no longer exists;
    * the mutant is PRESENT but KILLED (a test now distinguishes it) or UNDECIDED
      (``not checked`` / ``timeout`` / ``suspicious``) - it is no longer a
      survivor, so exempting it is decoration.

    This is the anti-rot half the ratchet guard cannot provide (it validates the
    entry's shape but never sees mutants). An entry for a function this run did
    not touch is left alone: it cannot be verified here and is inert until that
    function is next mutation-tested.
    """
    stale: list[str] = []
    for name in sorted(equivalents):
        if not any(name.startswith(prefix) for prefix in gated_prefixes):
            continue
        status = statuses.get(name)
        if status is None:
            stale.append(f"{name}: registered as an equivalent mutant but no longer generated for its changed function; remove the stale equivalent_survivors entry")
        elif status != "survived":
            stale.append(f"{name}: registered as an equivalent mutant but it is {status!r}, not surviving, for its changed function - the exemption is no longer needed; remove the equivalent_survivors entry")
    return stale


def kill_rate(statuses: dict[str, str], prefixes: tuple[str, ...]) -> tuple[int, int]:
    """``(killed, measured)`` for the matching mutants."""
    in_scope = mutants_for_prefixes(statuses, prefixes)
    killed = sum(1 for status in in_scope.values() if status == KILL_RATE_KILLED)
    measured = sum(1 for status in in_scope.values() if status in KILL_RATE_MEASURED)
    return killed, measured


@dataclasses.dataclass(frozen=True)
class ScopeVerdict:
    """One changed function's mutation verdict, and why it is not clean."""

    scope: FunctionScope
    mutants: int
    killed: int
    decided: int
    reasons: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.reasons


def scope_verdicts(statuses: dict[str, str], scopes: tuple[FunctionScope, ...]) -> list[ScopeVerdict]:
    """Judge every gated function: at least one KILL and no undecided mutant.

    A gated function is CLEAN only when it has at least one ``killed`` mutant and
    every mutant mutmut recorded for it is a real verdict (``killed`` or
    ``survived``). Everything else is inconclusive and must fail the gate:

    * no mutant at all - the change generated nothing mutmut will run, so the
      gate measured this function's logic not at all;
    * ``no tests`` - mutmut exit 33: the function is not covered by any selected
      test, which is the canonical "new function, no test written" defect;
    * ``not checked`` - mutmut wrote the key at generation time and never ran it;
    * ``timeout`` / ``suspicious`` / ``skipped`` / ``segfault`` - no verdict;
    * zero kills - every mutant survived, so nothing constrains the change.
    """
    verdicts: list[ScopeVerdict] = []
    for scope in scopes:
        in_scope = mutants_for_prefixes(statuses, (scope.mutant_prefix,))
        killed = sum(1 for status in in_scope.values() if status == DIFF_PROVEN)
        decided = sum(1 for status in in_scope.values() if status in DIFF_DECIDED)
        reasons: list[str] = []
        if not in_scope:
            reasons.append("mutmut generated no mutant for this function, so the change was never measured")
        else:
            undecided = sorted({status for status in in_scope.values() if status not in DIFF_DECIDED})
            if undecided:
                reasons.append(f"mutmut returned no usable verdict ({', '.join(undecided)}) for {len(in_scope) - decided} of {len(in_scope)} mutant(s)")
            if not killed:
                reasons.append(f"no mutant was killed ({len(in_scope)} mutant(s) recorded), so no test constrains this change")
        verdicts.append(ScopeVerdict(scope=scope, mutants=len(in_scope), killed=killed, decided=decided, reasons=tuple(reasons)))
    return verdicts


def inconclusive_verdicts(verdicts: list[ScopeVerdict]) -> list[ScopeVerdict]:
    """Only the gated functions the run could not prove anything about."""
    return [verdict for verdict in verdicts if not verdict.clean]


# ---------------------------------------------------------------------------
# Baseline (survivors + kill-rate are shrink-only, registered in
# scripts/run_check_ratchet_baseline.py; equivalent_survivors is a reviewed
# register the ratchet guard treats as tightenable - FAR-3174)
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class MutationBaseline:
    survivors: frozenset[str]
    kill_rate: dict[str, float]
    #: Proven-equivalent survivors (FAR-3174). A DISTINCT class from
    #: ``survivors``: each names one mutant no input can distinguish from the
    #: original, so the diff gate must not report it as a new survivor. Adding a
    #: well-formed entry here is not a loosening (the ratchet guard allows it),
    #: whereas adding to ``survivors`` is. Kept separate from ``survivors`` in the
    #: dataclass so a caller can tell an accepted-but-unkilled mutant apart from
    #: a proven-equivalent one.
    equivalents: frozenset[str] = frozenset()


def _require_reviewed(entry: Any, *, source: str, name: str) -> None:
    if not isinstance(entry, dict):
        raise BaselineError(f"{source}: entry {name!r} must be an object")
    ticket = entry.get("ticket")
    reviewed = entry.get("reviewed")
    if not isinstance(ticket, str) or not _TICKET_RE.match(ticket):
        raise BaselineError(f"{source}: entry {name!r} needs a 'ticket' like FAR-1234, got {ticket!r}")
    if not isinstance(reviewed, str) or not _DATE_RE.match(reviewed):
        raise BaselineError(f"{source}: entry {name!r} needs a 'reviewed' ISO date, got {reviewed!r}")
    try:
        dt.date.fromisoformat(reviewed)
    except ValueError as exc:
        raise BaselineError(f"{source}: entry {name!r} has an invalid 'reviewed' date: {reviewed!r}") from exc


def load_baseline(text: str, *, source: str = "baseline") -> MutationBaseline:
    """Validate and load the survivor/kill-rate baseline.

    Every survivor entry must name the ticket that triaged it and the date a
    human last reviewed it: an unreviewed growth is exactly the silent loosening
    this file exists to prevent, and the ratchet guard compares the key set.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BaselineError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise BaselineError(f"{source}: expected a JSON object")
    if payload.get("version") != 1:
        raise BaselineError(f"{source}: expected 'version': 1, got {payload.get('version')!r}")
    return MutationBaseline(
        survivors=_reviewed_survivors(payload, source),
        kill_rate=_reviewed_kill_rates(payload, source),
        equivalents=_reviewed_equivalents(payload, source),
    )


def _reviewed_survivors(payload: dict[str, Any], source: str) -> frozenset[str]:
    """Validate the ``survivors`` map: every key is a mutant name with a review."""
    survivors = payload.get("survivors", {})
    if not isinstance(survivors, dict):
        raise BaselineError(f"{source}: 'survivors' must be an object keyed by mutant name")
    for name, entry in survivors.items():
        if not isinstance(name, str) or MUTANT_SUFFIX not in name:
            raise BaselineError(f"{source}: survivor key {name!r} is not a mutmut mutant name")
        _require_reviewed(entry, source=source, name=name)
    return frozenset(survivors)


def _reviewed_equivalents(payload: dict[str, Any], source: str) -> frozenset[str]:
    """Validate the ``equivalent_survivors`` register (FAR-3174).

    Every entry names ONE mutant that is provably behaviour-equivalent to the
    original (no input distinguishes the two), carries a ``justification`` (the
    equivalence argument), an ``owner`` (the ticket that reviewed it) and a
    ``reviewed`` ISO date (when a human last confirmed the equivalence). This is
    the honest remedy for the equivalent-mutant deadlock: the diff gate exempts
    exactly this mutant, a genuinely new survivor is still refused, and a
    well-formed addition is a reviewed decision rather than an unexplained
    allowance. An ill-formed entry fails closed so the register can never become
    a silent loosening.
    """
    equivalents = payload.get("equivalent_survivors", {})
    if not isinstance(equivalents, dict):
        raise BaselineError(f"{source}: 'equivalent_survivors' must be an object keyed by mutant name")
    for name, entry in equivalents.items():
        if not isinstance(name, str) or MUTANT_SUFFIX not in name:
            raise BaselineError(f"{source}: equivalent_survivors key {name!r} is not a mutmut mutant name")
        _require_equivalent_reviewed(entry, source=source, name=name)
    return frozenset(equivalents)


def _require_equivalent_reviewed(entry: Any, *, source: str, name: str) -> None:
    """An equivalent must state WHY it is equivalent (justification), WHO reviewed it (owner), and WHEN (reviewed)."""
    if not isinstance(entry, dict):
        raise BaselineError(f"{source}: equivalent_survivors entry {name!r} must be an object")
    justification = entry.get("justification")
    owner = entry.get("owner")
    reviewed = entry.get("reviewed")
    if not isinstance(justification, str) or not justification.strip():
        raise BaselineError(f"{source}: equivalent_survivors entry {name!r} needs a non-empty 'justification' (why the mutant is behaviour-equivalent)")
    if not isinstance(owner, str) or not _TICKET_RE.match(owner):
        raise BaselineError(f"{source}: equivalent_survivors entry {name!r} needs an 'owner' like FAR-1234, got {owner!r}")
    if not isinstance(reviewed, str) or not _DATE_RE.match(reviewed):
        raise BaselineError(f"{source}: equivalent_survivors entry {name!r} needs a 'reviewed' ISO date, got {reviewed!r}")
    try:
        dt.date.fromisoformat(reviewed)
    except ValueError as exc:
        raise BaselineError(f"{source}: equivalent_survivors entry {name!r} has an invalid 'reviewed' date: {reviewed!r}") from exc


def _reviewed_kill_rates(payload: dict[str, Any], source: str) -> dict[str, float]:
    """Validate the ``kill_rate`` map: every module carries a reviewed floor in [0, 1]."""
    rates = payload.get("kill_rate", {})
    if not isinstance(rates, dict):
        raise BaselineError(f"{source}: 'kill_rate' must be an object keyed by module")
    parsed_rates: dict[str, float] = {}
    for module, entry in rates.items():
        if not isinstance(module, str) or not module:
            raise BaselineError(f"{source}: kill_rate key {module!r} must be a module name")
        _require_reviewed(entry, source=source, name=module)
        value = entry.get("min_rate")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0.0 <= float(value) <= 1.0:
            raise BaselineError(f"{source}: kill_rate[{module!r}].min_rate must be a number in [0, 1], got {value!r}")
        parsed_rates[module] = float(value)
    return parsed_rates


# ---------------------------------------------------------------------------
# Running mutmut
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class MutmutRun:
    """One ``mutmut run`` invocation's outcome."""

    modules: tuple[str, ...]
    returncode: int
    matched_nothing: bool
    seconds: float


def mutmut_command(wildcards: list[str], *, python: str | None = None) -> list[str]:
    return [python or sys.executable, "-m", "mutmut", "run", *wildcards]


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _run_modules(
    modules: tuple[str, ...],
    *,
    backend_dir: Path,
    deadline: float,
    emit: Any,
    wildcard_factory: Any = mutant_wildcards,
) -> tuple[list[MutmutRun], str | None]:
    """Run mutmut over the affected modules; return the runs and a failure reason.

    One invocation covers every module because mutant GENERATION walks the whole
    configured surface once; repeating it per module would pay that cost again.
    If the combined filter matches no generated mutant (a module with only
    pragma-excluded code), fall back to one invocation per module so the one
    empty module does not take the real ones down with it.

    ``wildcard_factory`` chooses the mutmut filters: diff mode asks for exactly
    the changed functions' mutant prefixes, kill-rate mode asks for a module's
    whole subtree.
    """
    combined, failure = _run_once(
        tuple(modules),
        wildcards=[wildcard for module in modules for wildcard in wildcard_factory(module)],
        backend_dir=backend_dir,
        deadline=deadline,
        emit=emit,
    )
    if failure is not None or not combined.matched_nothing:
        return ([combined] if failure is None else []), failure
    emit("[diff-mutation] the combined filter matched no mutants; retrying module by module")
    runs: list[MutmutRun] = []
    for module in modules:
        run, failure = _run_once((module,), wildcards=wildcard_factory(module), backend_dir=backend_dir, deadline=deadline, emit=emit)
        if failure is not None:
            return runs, failure
        runs.append(run)
        if run.matched_nothing:
            emit(f"[diff-mutation] {module}: no generated mutants matched (nothing to mutate here)")
    return runs, None


def _run_once(
    modules: tuple[str, ...],
    *,
    wildcards: list[str],
    backend_dir: Path,
    deadline: float,
    emit: Any,
) -> tuple[MutmutRun, str | None]:
    remaining = _remaining(deadline)
    label = ", ".join(modules)
    if remaining <= 1.0:
        return MutmutRun(modules=modules, returncode=-1, matched_nothing=False, seconds=0.0), f"budget exhausted before running {label!r}"
    started = time.monotonic()
    emit(f"[diff-mutation] mutmut run {' '.join(wildcards)} (budget {remaining:.0f}s left)")
    try:
        completed = subprocess.run(
            mutmut_command(wildcards),
            cwd=backend_dir,
            capture_output=True,
            text=True,
            timeout=remaining,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return MutmutRun(modules=modules, returncode=-1, matched_nothing=False, seconds=time.monotonic() - started), f"budget exhausted while running {label!r}"
    except OSError as exc:
        return MutmutRun(modules=modules, returncode=-1, matched_nothing=False, seconds=time.monotonic() - started), f"could not start mutmut for {label!r}: {exc}"
    elapsed = time.monotonic() - started
    combined = f"{completed.stdout}\n{completed.stderr}"
    matched_nothing = "nothing matches" in combined.lower()
    run = MutmutRun(modules=modules, returncode=completed.returncode, matched_nothing=matched_nothing, seconds=elapsed)
    if completed.returncode != 0 and not matched_nothing:
        tail = combined.strip().splitlines()[-15:]
        return run, f"mutmut failed for {label!r} (exit {completed.returncode}):\n" + "\n".join(tail)
    return run, None


def _annotate(level: str, title: str, message: str) -> str:
    """One GitHub Actions workflow command, newlines escaped as the runner expects."""
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level} title={title}::{escaped}"


def _allowed_output_roots(repo_root: Path) -> tuple[Path, ...]:
    """Roots a CLI-supplied report path may be written under.

    The report is operator-named; CI writes it to the system temp dir and a
    local run may write it inside the repo. Both are fixed, known roots, so
    containing the write to them rejects an absolute escape or a ``..``
    traversal (S8707) without breaking legitimate use.
    """
    return (repo_root.resolve(), Path(tempfile.gettempdir()).resolve())


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_output_path(raw: str | Path, repo_root: Path) -> Path:
    """Resolve ``raw`` and require it stays inside a permitted output root.

    Fails closed (raises ``ValueError``) on any path that resolves outside the
    repo root and the system temp dir. The check runs on the fully resolved
    path, so a symlink cannot smuggle a write through it.
    """
    resolved = Path(raw).expanduser().resolve()
    roots = _allowed_output_roots(repo_root)
    if not any(_is_within(root, resolved) for root in roots):
        permitted = ", ".join(str(root) for root in roots)
        raise ValueError(f"report path {str(raw)!r} resolves outside the permitted roots ({permitted})")
    return resolved


def _write_json_report(raw_path: str, payload: dict[str, Any], *, repo_root: Path, emit: Any, prefix: str, announce: bool) -> int | None:
    """Write the JSON report inside a permitted root; return an exit code on refusal."""
    try:
        target = _safe_output_path(raw_path, repo_root)
    except ValueError as exc:
        emit(f"{prefix} FAILED CLOSED: {exc}")
        return EXIT_FAILED
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if announce:
        emit(f"{prefix} wrote {raw_path}")
    return None


# ---------------------------------------------------------------------------
# Subcommand: diff
# ---------------------------------------------------------------------------
def _git_diff(base: str, *, repo_root: Path) -> str:
    if _GIT_REF_RE.fullmatch(base) is None:
        raise RuntimeError(f"base revision {base!r} is not a safe git revision name")
    completed = subprocess.run(
        ["git", "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", "--end-of-options", base, "--", SOURCE_ROOT],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git diff against {base!r} failed (exit {completed.returncode}): {completed.stderr.strip()}")
    return completed.stdout


def _invalid_budget_message(budget_minutes: int) -> str | None:
    """The config-error message for an out-of-range budget, else ``None``."""
    if MIN_BUDGET_MINUTES <= budget_minutes <= MAX_BUDGET_MINUTES:
        return None
    return f"[diff-mutation] --budget-minutes must be between {MIN_BUDGET_MINUTES} and {MAX_BUDGET_MINUTES}, got {budget_minutes}"


def _load_plan(args: argparse.Namespace, *, repo_root: Path, backend_dir: Path, emit: Any) -> tuple[MutationPlan, MutationBaseline] | None:
    """Load the baseline and resolve the diff to a plan; ``None`` after emitting a failure."""
    baseline_path = repo_root / args.baseline
    try:
        baseline = load_baseline(baseline_path.read_text(encoding="utf-8"), source=str(baseline_path))
        surface = load_mutation_surface(backend_dir / PYPROJECT_FILENAME)
        changed = parse_diff(_git_diff(args.base, repo_root=repo_root))
        plan = build_plan(changed, repo_root=repo_root, surface=surface)
    except (ValueError, RuntimeError, OSError) as exc:
        emit(f"[diff-mutation] FAILED CLOSED: {exc}")
        if args.github_annotations:
            emit(_annotate("error", "Mutation diff mapping failed", str(exc)))
        return None
    return plan, baseline


def _finish_no_modules(args: argparse.Namespace, plan: MutationPlan, *, budget_seconds: float, started: float, emit: Any) -> int:
    """Report a plan with no runnable modules as not-a-pass, never a clean pass."""
    if plan.changed:
        reason = "changed in-surface code resolved to no mutatable function; the run is inconclusive, not clean"
        emit(f"[diff-mutation] FAILED CLOSED: {reason}")
        return _finish(args, plan, survivors=[], statuses={}, inconclusive=[reason], budget_seconds=budget_seconds, started=started, emit=emit)
    emit("[diff-mutation] no changed file is in the configured mutation surface; nothing in surface, check skipped (not a pass).")
    return _finish(args, plan, survivors=[], statuses={}, inconclusive=[], budget_seconds=budget_seconds, started=started, emit=emit)


def _finish_run_failure(failure: str, args: argparse.Namespace, *, emit: Any) -> int:
    """Map a mutmut run failure to its exit code (budget exhaustion is inconclusive)."""
    budget_hit = "budget exhausted" in failure
    emit(f"[diff-mutation] {'BUDGET' if budget_hit else 'FAILED'}: {failure}")
    if args.github_annotations:
        emit(_annotate("error", "Mutation diff run incomplete", failure))
    return EXIT_BUDGET if budget_hit else EXIT_FAILED


def _read_statuses_or_fail(backend_dir: Path, emit: Any, *, prefix: str, empty_message: str) -> tuple[dict[str, str] | None, int | None]:
    """Read mutmut's recorded statuses; return ``(None, EXIT_FAILED)`` if it produced none."""
    try:
        statuses = read_mutant_statuses(backend_dir / "mutants")
    except ValueError as exc:
        emit(f"{prefix} FAILED CLOSED: {exc}")
        return None, EXIT_FAILED
    if not statuses:
        emit(empty_message)
        return None, EXIT_FAILED
    return statuses, None


def run_diff(args: argparse.Namespace, *, emit: Any) -> int:
    started = time.monotonic()
    repo_root = Path(args.repo_root).resolve()
    backend_dir = repo_root / "backend"
    budget_minutes = args.budget_minutes
    budget_message = _invalid_budget_message(budget_minutes)
    if budget_message is not None:
        emit(budget_message)
        return EXIT_CONFIG

    inputs = _load_plan(args, repo_root=repo_root, backend_dir=backend_dir, emit=emit)
    if inputs is None:
        return EXIT_FAILED
    plan, baseline = inputs

    _report_plan(plan, emit)
    budget_seconds = budget_minutes * 60
    if not plan.modules:
        return _finish_no_modules(args, plan, budget_seconds=budget_seconds, started=started, emit=emit)

    deadline = time.monotonic() + budget_seconds
    runs, failure = _run_modules(
        plan.modules,
        backend_dir=backend_dir,
        deadline=deadline,
        emit=emit,
        wildcard_factory=scope_wildcard_factory(plan.scopes),
    )
    if failure is not None:
        return _finish_run_failure(failure, args, emit=emit)

    statuses, status_exit = _read_statuses_or_fail(
        backend_dir,
        emit,
        prefix="[diff-mutation]",
        empty_message="[diff-mutation] FAILED CLOSED: mutmut produced no mutant results; the run is not evidence of anything.",
    )
    if status_exit is not None:
        return status_exit

    verdicts = scope_verdicts(statuses, plan.scopes)
    survivors = new_survivors(statuses, plan.prefixes, baseline.survivors, baseline.equivalents)
    stale = stale_equivalents(statuses, plan.prefixes, baseline.equivalents)
    _report_run_summary(runs, statuses, plan, survivors, baseline, verdicts, stale, emit)
    inconclusive = [reason for verdict in inconclusive_verdicts(verdicts) for reason in verdict.reasons]
    inconclusive += stale
    return _finish(
        args,
        plan,
        survivors=survivors,
        statuses=statuses,
        verdicts=verdicts,
        inconclusive=inconclusive,
        equivalents=baseline.equivalents,
        stale=stale,
        budget_seconds=budget_seconds,
        started=started,
        emit=emit,
    )


def _report_plan(plan: MutationPlan, emit: Any) -> None:
    emit(f"[diff-mutation] changed files in the mutation surface: {len(plan.changed)}")
    for path, lines in sorted(plan.changed.items()):
        emit(f"  {path}: {_condense(sorted(lines))}")
    if plan.outside_surface:
        emit(f"[diff-mutation] outside [tool.mutmut] only_mutate (NOT MEASURED by this gate): {', '.join(plan.outside_surface)}")
    for path, lines in sorted(plan.unmutatable_lines.items()):
        emit(f"[diff-mutation] {path}: changed line(s) {_condense(sorted(lines))} are at module level; mutmut creates no trampoline there, so they are unmutatable (not gated)")
    emit(f"[diff-mutation] changed functions to gate: {len(plan.scopes)}")
    for scope in plan.scopes:
        emit(f"  {scope.module}.{scope.qualname} (lines {scope.start}-{scope.end}) -> {scope.mutant_prefix}*")
    for scope in plan.unmutatable:
        emit(f"[diff-mutation] {scope.module}.{scope.qualname} (lines {scope.start}-{scope.end}) changed but is unmutatable (nested class, non-staticmethod/classmethod decorator, or never-mutate name); mutmut generates no mutant for it, so it is NOT gated")
    emit(f"[diff-mutation] modules to run: {', '.join(plan.modules) or '(none)'}")
    if not plan.changed:
        emit("[diff-mutation] NOTHING IN SURFACE: no changed file is under [tool.mutmut] only_mutate. This check measured nothing and must not be read as a pass.")


def _condense(lines: list[int]) -> str:
    """``[1, 2, 3, 7]`` -> ``"1-3, 7"``."""
    if not lines:
        return "(none)"
    ranges: list[str] = []
    start = previous = lines[0]
    for line in lines[1:]:
        if line == previous + 1:
            previous = line
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = line
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ", ".join(ranges)


def _format_status_counts(in_scope: dict[str, str]) -> str:
    """Render ``survived=2, killed=5`` for the recorded mutants, or ``none``."""
    counts: dict[str, int] = {}
    for status in in_scope.values():
        counts[status] = counts.get(status, 0) + 1
    return ", ".join(f"{key}={value}" for key, value in sorted(counts.items())) or "none"


def _survivors_matching(in_scope: dict[str, str], names: frozenset[str]) -> list[str]:
    """Surviving mutant ids that are members of ``names``, sorted."""
    return sorted(name for name, status in in_scope.items() if status == "survived" and name in names)


def _emit_section(emit: Any, title: str, items: list[str], prefix: str = "") -> None:
    """Emit a ``title: count`` line then one indented line per item, when any."""
    if not items:
        return
    emit(f"[diff-mutation] {title}: {len(items)}")
    for item in items:
        emit(f"  {prefix}{item}")


def _report_run_summary(
    runs: list[MutmutRun],
    statuses: dict[str, str],
    plan: MutationPlan,
    survivors: list[str],
    baseline: MutationBaseline,
    verdicts: list[ScopeVerdict],
    stale: list[str],
    emit: Any,
) -> None:
    in_scope = mutants_for_prefixes(statuses, plan.prefixes)
    emit(f"[diff-mutation] mutants recorded for the changed functions: {len(in_scope)} ({_format_status_counts(in_scope)})")
    _emit_section(emit, "survivors already reviewed in the baseline", _survivors_matching(in_scope, baseline.survivors), "(allowed) ")
    _emit_section(emit, "survivors exempted as proven equivalent", _survivors_matching(in_scope, baseline.equivalents), "(equivalent) ")
    _emit_section(emit, "STALE equivalent_survivors entries (mutant no longer generated)", stale)
    for run in runs:
        emit(f"[diff-mutation] {'+'.join(run.modules)}: exit {run.returncode} in {run.seconds:.1f}s")
    for verdict in verdicts:
        scope = verdict.scope
        if verdict.clean:
            emit(f"[diff-mutation] GATED {scope.module}.{scope.qualname}: {verdict.killed} killed of {verdict.mutants} mutant(s) - tests constrain this change")
        else:
            emit(f"[diff-mutation] INCONCLUSIVE {scope.module}.{scope.qualname}: {'; '.join(verdict.reasons)}")
    if survivors:
        emit(f"[diff-mutation] NEW SURVIVORS in changed functions: {len(survivors)}")
        for name in survivors:
            emit(f"  {name}")
    else:
        emit("[diff-mutation] no new survivors in changed functions.")


def _diff_disposition(plan: MutationPlan, survivors: list[str], inconclusive: list[str]) -> str:
    """How the check should be read: measured, nothing-in-surface, or inconclusive."""
    if not plan.changed:
        return "nothing-in-surface"
    if inconclusive or survivors:
        return "inconclusive" if inconclusive else "failed"
    if not plan.scopes:
        return "inconclusive"
    return "measured"


@dataclasses.dataclass(frozen=True)
class _DiffReport:
    """The diff-mode report plus the values the outcome emit and annotations need."""

    report: dict[str, Any]
    exit_code: int
    disposition: str
    blocking: bool
    elapsed: float


def _build_diff_report(
    args: argparse.Namespace,
    plan: MutationPlan,
    *,
    survivors: list[str],
    statuses: dict[str, str],
    budget_seconds: float,
    started: float,
    inconclusive: list[str],
    verdicts: list[ScopeVerdict] | None,
    equivalents: frozenset[str] = frozenset(),
    stale: list[str] | None = None,
) -> _DiffReport:
    """Assemble the machine-readable diff report and the values its emit needs."""
    elapsed = time.monotonic() - started
    blocking = bool(getattr(args, "blocking", False))
    disposition = _diff_disposition(plan, survivors, inconclusive)
    # FAR-3201: "nothing-in-surface" is a distinct exit code, not EXIT_CLEAN.
    # A green pass must mean "every gated function is proven"; measuring nothing
    # is NOT APPLICABLE and must be machine-distinguishable from that pass.
    if survivors or inconclusive:
        exit_code = EXIT_FAILED
    elif disposition == "nothing-in-surface":
        exit_code = EXIT_NOT_APPLICABLE
    else:
        exit_code = EXIT_CLEAN
    in_scope = mutants_for_prefixes(statuses, plan.prefixes) if statuses else {}
    report = {
        "mode": "diff",
        "base": args.base,
        "budget_seconds": budget_seconds,
        "elapsed_seconds": round(elapsed, 2),
        # Whether a failure blocks the merge. The workflow passes --blocking from
        # MUTATION_DIFF_BLOCKING; the run itself always reports its true result.
        "blocking": blocking,
        # "measured" (something was gated), "nothing-in-surface" (nothing changed
        # inside [tool.mutmut] only_mutate - NOT a pass), "inconclusive", "failed".
        "disposition": disposition,
        "changed_files": {path: sorted(lines) for path, lines in plan.changed.items()},
        "outside_surface": list(plan.outside_surface),
        "unmutatable_lines": {path: sorted(lines) for path, lines in plan.unmutatable_lines.items() if lines},
        "gated_functions": [{"module": scope.module, "qualname": scope.qualname, "start": scope.start, "end": scope.end, "mutant_prefix": scope.mutant_prefix} for scope in plan.scopes],
        "unmutatable_functions": [{"module": scope.module, "qualname": scope.qualname, "start": scope.start, "end": scope.end} for scope in plan.unmutatable],
        "modules": list(plan.modules),
        "mutants_in_scope": len(in_scope),
        "decided_mutants_in_scope": sum(1 for status in in_scope.values() if status in DIFF_DECIDED),
        "killed_mutants_in_scope": sum(1 for status in in_scope.values() if status == DIFF_PROVEN),
        "survivors_in_scope": sorted(name for name, status in in_scope.items() if status == "survived"),
        # Why an unused entry is present even when some survivors are unreported.
        "equivalent_survivors_exempted": sorted(name for name, status in in_scope.items() if status == "survived" and name in equivalents),
        "stale_equivalents": list(stale or []),
        "new_survivors": survivors,
        "gated_function_verdicts": [{"qualname": verdict.scope.qualname, "module": verdict.scope.module, "mutants": verdict.mutants, "killed": verdict.killed, "clean": verdict.clean, "reasons": list(verdict.reasons)} for verdict in (verdicts or [])],
        "inconclusive": inconclusive,
        "exit_code": exit_code,
    }
    return _DiffReport(report=report, exit_code=exit_code, disposition=disposition, blocking=blocking, elapsed=elapsed)


def _emit_outcome(disposition: str, inconclusive: list[str], survivors: list[str], elapsed: float, budget_seconds: float, emit: Any) -> None:
    """Emit the human-readable disposition summary and the timing line."""
    if disposition == "nothing-in-surface":
        emit("[diff-mutation] OK - but NOTHING IN SURFACE: nothing changed inside [tool.mutmut] only_mutate, so this check measured nothing. Treat it as not applicable, never as a pass.")
    elif inconclusive:
        emit(f"[diff-mutation] FAILED (inconclusive): {len(inconclusive)} finding(s) - a changed function could not be proved constrained")
    elif survivors:
        emit(f"[diff-mutation] FAILED: {len(survivors)} new surviving mutant(s)")
    else:
        emit("[diff-mutation] OK: every gated function has a killed mutant")
    emit(f"[diff-mutation] finished in {elapsed:.1f}s of the {budget_seconds:.0f}s budget")


def _emit_annotations(args: argparse.Namespace, disposition: str, inconclusive: list[str], survivors: list[str], blocking: bool, emit: Any) -> None:
    """Emit the GitHub Actions annotations for this run, if requested."""
    level = "error" if blocking else "warning"
    if inconclusive and args.github_annotations:
        emit(_annotate(level, "Mutation diff inconclusive", "\n".join(inconclusive) + "\nAdd a test that fails without the mutation: a 'no tests' function is a fail, not a pass."))
    if survivors and args.github_annotations:
        listing = "\n".join(f"{name} (new surviving mutant in a changed function)" for name in survivors)
        emit(
            _annotate(
                level,
                "Mutation survivors in changed functions",
                listing
                + "\nAdd a test that fails without the mutation. If the mutant is PROVABLY behaviour-equivalent (no input can distinguish it), register it under 'equivalent_survivors' in backend/tests/architecture/mutation_survivor_baseline.json with a 'justification' and an 'owner' ticket - NOT under 'survivors', which the ratchet guard freezes against additions.",
            )
        )
    if disposition == "nothing-in-surface" and args.github_annotations:
        # FAR-3201: a WARNING, not a notice, and worded so a reader of the check
        # cannot mistake the green tick for "a test constrains this change". The
        # exit code is EXIT_NOT_APPLICABLE (4); the workflow keeps the job green
        # (the merge queue's checks_pass requires `success`) but carries this
        # annotation and the step summary so the non-pass is impossible to miss.
        emit(_annotate("warning", "Mutation diff not applicable", "NOT APPLICABLE: nothing changed inside [tool.mutmut] only_mutate, so NO mutant was measured. A green check here does NOT mean a test constrains this change - do not read it as a pass."))


def _finish(
    args: argparse.Namespace,
    plan: MutationPlan,
    *,
    survivors: list[str],
    statuses: dict[str, str],
    budget_seconds: float,
    started: float,
    emit: Any,
    inconclusive: list[str] | None = None,
    verdicts: list[ScopeVerdict] | None = None,
    equivalents: frozenset[str] = frozenset(),
    stale: list[str] | None = None,
) -> int:
    inconclusive = list(inconclusive or [])
    built = _build_diff_report(
        args,
        plan,
        survivors=survivors,
        statuses=statuses,
        budget_seconds=budget_seconds,
        started=started,
        inconclusive=inconclusive,
        verdicts=verdicts,
        equivalents=equivalents,
        stale=stale,
    )
    if args.json_out:
        refusal = _write_json_report(args.json_out, built.report, repo_root=Path(args.repo_root).resolve(), emit=emit, prefix="[diff-mutation]", announce=True)
        if refusal is not None:
            return refusal
    _emit_outcome(built.disposition, inconclusive, survivors, built.elapsed, budget_seconds, emit)
    _emit_annotations(args, built.disposition, inconclusive, survivors, built.blocking, emit)
    return built.exit_code


# ---------------------------------------------------------------------------
# Subcommand: kill-rate
# ---------------------------------------------------------------------------
def _kill_rate_inputs(args: argparse.Namespace, *, repo_root: Path, backend_dir: Path, emit: Any) -> tuple[MutationBaseline, tuple[str, ...]] | None:
    """Load the baseline and surface for kill-rate mode; ``None`` after emitting a failure."""
    baseline_path = repo_root / args.baseline
    try:
        baseline = load_baseline(baseline_path.read_text(encoding="utf-8"), source=str(baseline_path))
        surface = load_mutation_surface(backend_dir / PYPROJECT_FILENAME)
    except (ValueError, OSError) as exc:
        emit(f"[mutation-kill-rate] FAILED CLOSED: {exc}")
        return None
    return baseline, surface


def _select_kill_rate_modules(args: argparse.Namespace, baseline: MutationBaseline, surface: tuple[str, ...], emit: Any) -> tuple[tuple[str, ...] | None, int | None]:
    """Validate the requested modules; return ``(modules, None)`` or ``(None, exit_code)``."""
    modules = tuple(module.strip() for module in args.modules.split(",") if module.strip())
    if not modules:
        emit("[mutation-kill-rate] --modules must name at least one module")
        return None, EXIT_CONFIG
    unknown = [module for module in modules if not _module_in_surface(module, surface)]
    if unknown:
        emit(f"[mutation-kill-rate] module(s) outside [tool.mutmut] source_paths: {', '.join(unknown)}")
        return None, EXIT_CONFIG
    missing_floor = [module for module in modules if module not in baseline.kill_rate]
    if missing_floor:
        emit(f"[mutation-kill-rate] FAILED CLOSED: no reviewed kill-rate floor for {', '.join(missing_floor)}; add one to {args.baseline} with a ticket and review date.")
        return None, EXIT_FAILED
    return modules, None


def _kill_rate_row(module: str, killed: int, measured: int, floor: float) -> tuple[dict[str, Any], str | None, str | None, str]:
    """One module's row, regression reason, inconclusive reason and emit line."""
    if measured == 0:
        row = {"module": module, "killed": killed, "measured": measured, "rate": None, "floor": floor, "verdict": "INCONCLUSIVE"}
        return row, None, f"{module}: no measured mutants (skipped scoring; mutmut did not produce a usable result)", f"  {module} | {killed} | {measured} | n/a | {floor:.3f} | INCONCLUSIVE"
    rate = killed / measured
    verdict = "OK" if rate + 1e-9 >= floor else "REGRESSION"
    row = {"module": module, "killed": killed, "measured": measured, "rate": round(rate, 4), "floor": floor, "verdict": verdict}
    regression = None if rate + 1e-9 >= floor else f"{module}: kill rate {rate:.3f} < committed floor {floor:.3f}"
    return row, regression, None, f"  {module} | {killed} | {measured} | {rate:.3f} | {floor:.3f} | {verdict}"


def _evaluate_kill_rates(modules: tuple[str, ...], statuses: dict[str, str], baseline: MutationBaseline, emit: Any) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Score every module; return ``(rows, regressions, inconclusive)``."""
    regressions: list[str] = []
    inconclusive: list[str] = []
    rows: list[dict[str, Any]] = []
    emit("[mutation-kill-rate] module | killed | measured | rate | floor | verdict")
    for module in modules:
        killed, measured = kill_rate(statuses, module_subtree_prefixes(module))
        floor = baseline.kill_rate[module]
        row, regression, inconclusive_reason, line = _kill_rate_row(module, killed, measured, floor)
        rows.append(row)
        emit(line)
        if regression is not None:
            regressions.append(regression)
        if inconclusive_reason is not None:
            inconclusive.append(inconclusive_reason)
    return rows, regressions, inconclusive


def _report_kill_rate_outcome(args: argparse.Namespace, regressions: list[str], inconclusive: list[str], emit: Any) -> int:
    """Emit the kill-rate findings and return the mode's exit code."""
    if inconclusive:
        emit("[mutation-kill-rate] INCONCLUSIVE modules:")
        for reason in inconclusive:
            emit(f"  {reason}")
    if regressions:
        emit("[mutation-kill-rate] REGRESSION against the committed floor:")
        for regression in regressions:
            emit(f"  {regression}")
        if args.github_annotations:
            emit(_annotate("error", "Mutation kill rate regressed", "\n".join(regressions)))
    if inconclusive:
        if args.github_annotations:
            emit(_annotate("error", "Mutation kill rate inconclusive", "\n".join(inconclusive)))
        return EXIT_FAILED
    if regressions:
        return EXIT_FAILED
    return EXIT_CLEAN


def run_kill_rate(args: argparse.Namespace, *, emit: Any) -> int:
    started = time.monotonic()
    repo_root = Path(args.repo_root).resolve()
    backend_dir = repo_root / "backend"
    inputs = _kill_rate_inputs(args, repo_root=repo_root, backend_dir=backend_dir, emit=emit)
    if inputs is None:
        return EXIT_FAILED
    baseline, surface = inputs

    modules, selection_exit = _select_kill_rate_modules(args, baseline, surface, emit)
    if selection_exit is not None:
        return selection_exit

    deadline = time.monotonic() + args.budget_minutes * 60
    _runs, failure = _run_modules(modules, backend_dir=backend_dir, deadline=deadline, emit=emit, wildcard_factory=module_subtree_wildcards)
    if failure is not None:
        emit(f"[mutation-kill-rate] {'BUDGET' if 'budget exhausted' in failure else 'FAILED'}: {failure}")
        return EXIT_BUDGET if "budget exhausted" in failure else EXIT_FAILED

    statuses, status_exit = _read_statuses_or_fail(
        backend_dir,
        emit,
        prefix="[mutation-kill-rate]",
        empty_message="[mutation-kill-rate] FAILED CLOSED: mutmut produced no statuses; the run is not evidence of anything.",
    )
    if status_exit is not None:
        return status_exit

    rows, regressions, inconclusive = _evaluate_kill_rates(modules, statuses, baseline, emit)
    elapsed = time.monotonic() - started
    emit(f"[mutation-kill-rate] {len(rows)} module(s) checked in {elapsed:.1f}s")
    if args.json_out:
        payload = {"mode": "kill-rate", "elapsed_seconds": round(elapsed, 2), "modules": rows, "regressions": regressions, "inconclusive": inconclusive}
        refusal = _write_json_report(args.json_out, payload, repo_root=repo_root, emit=emit, prefix="[mutation-kill-rate]", announce=False)
        if refusal is not None:
            return refusal
    return _report_kill_rate_outcome(args, regressions, inconclusive, emit)


def _module_in_surface(module: str, surface: tuple[str, ...]) -> bool:
    """True when a dotted module's source or package file is in the mutable surface."""
    # Module names already start with ``farna.``: the file path starts at ``src/``.
    stem = f"src/{module.replace('.', '/')}"
    return any(fnmatch.fnmatchcase(candidate, pattern) for candidate in (f"{stem}.py", f"{stem}/__init__.py") for pattern in surface)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Diff-scoped mutation testing gated on zero new survivors (FAR-2706).")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="repository root (default: this script's parent)")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help=f"reviewed baseline, repo-relative (default {DEFAULT_BASELINE})")
    parser.add_argument("--json-out", default=None, help="write a machine-readable run report here")
    parser.add_argument("--github-annotations", action="store_true", help="emit ::error::/::warning:: workflow commands")
    parser.add_argument("--blocking", action="store_true", help="annotate new survivors as errors rather than warnings (mirrors MUTATION_DIFF_BLOCKING)")
    parser.add_argument("--kill-rate", action="store_true", help="weekly mode: compare per-module kill rates against the committed floor")
    parser.add_argument("--modules", default="", help="comma-separated dotted modules for --kill-rate")
    parser.add_argument("--base", default="origin/main", help="base revision to diff against (diff mode, default origin/main)")
    parser.add_argument("--budget-minutes", type=int, default=None, help=f"wall-clock budget: diff mode {MIN_BUDGET_MINUTES}-{MAX_BUDGET_MINUTES} (default {DEFAULT_BUDGET_MINUTES}), kill-rate mode default 60")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.budget_minutes is None:
        args.budget_minutes = 60 if args.kill_rate else DEFAULT_BUDGET_MINUTES

    def emit(message: str) -> None:
        print(message, flush=True)

    if args.kill_rate:
        return run_kill_rate(args, emit=emit)
    return run_diff(args, emit=emit)


if __name__ == "__main__":
    sys.exit(main())
