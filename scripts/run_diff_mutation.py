#!/usr/bin/env python3
"""Diff-scoped mutation testing gated on ZERO NEW SURVIVORS (FAR-2706).

Coverage proves a line runs; it never proves a test *checks* the line. Mutation
testing is the only metric that measures test strength, but repo-wide mutation
is tens of thousands of core-hours and uninterpretable (5-15% of mutants are
equivalent), so this harness never computes a repo-wide mutation score.

Two modes, both deterministic - no LLM anywhere:

``diff`` (default)
    Map the pull request's changed lines, to the enclosing functions, to mutmut
    mutant key prefixes; run mutmut scoped to the affected MODULES with a
    10-15 minute budget; fail if a surviving mutant falls inside a changed
    function and is not listed in the reviewed baseline.

``kill-rate``
    Run mutmut over named modules and compare each module's kill rate against
    the committed floor in the same baseline file; fail on a regression. This
    is the weekly trend that replaces "did the score go up".

The pipeline is four explicit steps, each independently testable:

1. ``parse_diff``     - git unified diff -> ``{path: frozenset[changed lines]}``.
2. ``function_scopes`` - AST of the *current* file -> function/method spans,
   walked exactly the way mutmut 3 walks them (module body, recursing only into
   class bodies, so a method's mutants are keyed by its class).
3. ``mutant_prefixes`` - span -> ``<module>.<mangled-name>__mutmut_``; a mutant
   belongs to a function when its name starts with that prefix.
4. ``new_survivors``  - survived mutants inside the changed functions, minus the
   reviewed baseline.

Fail closed: an unparsable hunk header, a malformed diff, a malformed baseline,
or a mutmut run that dies for any reason other than "this filter matched no
mutants" is a hard failure, never a silent pass.

Exit codes: 0 clean, 1 gate failure (new survivor / regression / fail-closed),
2 budget exhausted (inconclusive - the run is not evidence either way),
3 configuration error (bad budget, missing mutmut, unknown module).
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
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
PYPROJECT = BACKEND_DIR / "pyproject.toml"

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

#: mutmut 3.8's separator between class and method in a mangled function name
#: (``mutmut.mutation.trampoline_templates.CLASS_NAME_SEPARATOR``). Pinned
#: here so the mapper has no import-time dependency on mutmut, and asserted
#: against the real constant by the unit tests.
CLASS_NAME_SEPARATOR = "\u01c1"

MUTANT_SUFFIX = "__mutmut_"

#: mutmut 3.8's exit-code -> status table (``mutmut.stats.status_by_exit_code``).
#: Pinned and drift-checked by the unit tests; only ``survived`` gates.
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

_HUNK_RE = re.compile(r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@")
_PLUS_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(?P<path>\S+)$")
_RESULTS_RE = re.compile(r"^\s+(?P<name>\S+): (?P<status>[a-zA-Z][a-zA-Z ]*[a-zA-Z])\s*$")
_TICKET_RE = re.compile(r"^FAR-\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DiffParseError(ValueError):
    """The diff is not the git unified diff this harness understands."""


class BaselineError(ValueError):
    """The reviewed baseline is malformed; fail closed rather than guess."""


@dataclasses.dataclass(frozen=True)
class FunctionScope:
    """One mutation unit: the function/method mutmut wraps in a trampoline.

    ``qualname`` is dotted when the function is a method (``Outer.Inner.method``)
    and bare for a module-level function, matching how mutmut nests class names.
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
    #: Changed functions mutmut never mutates (decorated / never-mutate names).
    unmutatable: tuple[FunctionScope, ...] = ()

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
            continue
        if raw_line.startswith("+++ "):
            match = _PLUS_FILE_RE.match(raw_line)
            if not match:
                raise DiffParseError(f"unparsable +++ header: {raw_line!r}")
            path = match.group("path")
            # A deleted file has no new side: its hunks are on the old side only.
            skipping_deleted = path == "/dev/null"
            current = None if skipping_deleted else path
            if current is not None:
                changed.setdefault(current, set())
            continue
        if raw_line.startswith("@@"):
            if skipping_deleted:
                continue
            if current is None:
                raise DiffParseError(f"hunk header before a usable +++ header: {raw_line!r}")
            changed[current].update(_parse_hunk_header(raw_line))
    if diff_text.strip() and not saw_header:
        raise DiffParseError("diff has content but no 'diff --git' header; refusing to interpret it")
    return {path: frozenset(lines) for path, lines in changed.items()}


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
    """Every mutation unit in ``source``, in source order.

    Mirrors mutmut 3's ``MutationVisitor`` walk: module-level function
    definitions and class bodies (recursively) are the only places a trampoline
    is created. A function nested inside another function is mutated as part of
    its enclosing function, so it is deliberately not a scope of its own.
    """
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise ValueError(f"{filename}: not valid Python: {exc}") from exc
    scopes: list[FunctionScope] = []
    _collect_scopes(tree.body, module=module, class_prefix="", into=scopes)
    return sorted(scopes, key=lambda scope: (scope.start, scope.end, scope.qualname))


def _collect_scopes(body: list[ast.stmt], *, module: str, class_prefix: str, into: list[FunctionScope]) -> None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            into.append(
                FunctionScope(
                    module=module,
                    qualname=f"{class_prefix}.{node.name}" if class_prefix else node.name,
                    start=_start_line(node),
                    end=node.end_lineno or node.lineno,
                    mutmut_eligible=_is_mutmut_eligible(node),
                )
            )
        elif isinstance(node, ast.ClassDef):
            _collect_scopes(node.body, module=module, class_prefix=f"{class_prefix}.{node.name}" if class_prefix else node.name, into=into)


#: Names mutmut never generates a trampoline for, however they are declared.
NEVER_MUTATE_FUNCTION_NAMES = frozenset({"__getattribute__", "__setattr__", "__new__"})

#: The only decorators under which mutmut still mutates the function body. Every
#: other decorator (``@property``, ``@lru_cache``, a route decorator...) makes
#: mutmut skip the whole function, so a change there has no mutants to kill.
MUTATABLE_DECORATORS = frozenset({"staticmethod", "classmethod"})


def _is_mutmut_eligible(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Mirror mutmut 3's ``_ignore_node`` decision for a function definition."""
    if node.name in NEVER_MUTATE_FUNCTION_NAMES:
        return False
    if not node.decorator_list:
        return True
    first = node.decorator_list[0]
    return isinstance(first, ast.Name) and first.id in MUTATABLE_DECORATORS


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
        if not hits:
            uncovered[relpath] = uncovered_lines(file_scopes, lines)
    return MutationPlan(
        changed=in_surface,
        scopes=tuple(scopes),
        modules=tuple(sorted(modules)),
        uncovered_lines=uncovered,
        outside_surface=tuple(outside),
        unmutatable=tuple(unmutatable),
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


def module_subtree_prefixes(module: str) -> tuple[str, ...]:
    """Mutant-key prefixes for a module AND everything beneath it.

    The weekly trend's unit is the module as a reviewer thinks of it: the
    package ``farna.core.graph_validator`` includes ``.mask_sentinel``,
    ``.category_validator`` and the rest, not only its ``__init__``.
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


def parse_results_output(text: str) -> dict[str, str]:
    """Parse ``mutmut results`` stdout (``    <key>: <status>`` lines)."""
    statuses: dict[str, str] = {}
    for line in text.splitlines():
        match = _RESULTS_RE.match(line)
        if match:
            statuses[match.group("name")] = match.group("status")
    return statuses


def mutants_for_prefixes(statuses: dict[str, str], prefixes: tuple[str, ...]) -> dict[str, str]:
    return {name: status for name, status in statuses.items() if any(name.startswith(prefix) for prefix in prefixes)}


def new_survivors(statuses: dict[str, str], prefixes: tuple[str, ...], baseline: frozenset[str]) -> list[str]:
    """Survivors inside the gated functions that the reviewed baseline does not allow."""
    in_scope = mutants_for_prefixes(statuses, prefixes)
    return sorted(name for name, status in in_scope.items() if status == "survived" and name not in baseline)


def kill_rate(statuses: dict[str, str], prefixes: tuple[str, ...]) -> tuple[int, int]:
    """``(killed, measured)`` for the matching mutants."""
    in_scope = mutants_for_prefixes(statuses, prefixes)
    killed = sum(1 for status in in_scope.values() if status == KILL_RATE_KILLED)
    measured = sum(1 for status in in_scope.values() if status in KILL_RATE_MEASURED)
    return killed, measured


# ---------------------------------------------------------------------------
# Baseline (shrink-only; registered in scripts/run_check_ratchet_baseline.py)
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class MutationBaseline:
    survivors: frozenset[str]
    kill_rate: dict[str, float]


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
    survivors = payload.get("survivors", {})
    if not isinstance(survivors, dict):
        raise BaselineError(f"{source}: 'survivors' must be an object keyed by mutant name")
    for name, entry in survivors.items():
        if not isinstance(name, str) or MUTANT_SUFFIX not in name:
            raise BaselineError(f"{source}: survivor key {name!r} is not a mutmut mutant name")
        _require_reviewed(entry, source=source, name=name)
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
    return MutationBaseline(survivors=frozenset(survivors), kill_rate=parsed_rates)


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
    the changed functions' module units, kill-rate mode asks for a module's whole
    subtree.
    """
    combined, failure = _run_once(
        tuple(module for module in modules),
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


# ---------------------------------------------------------------------------
# Subcommand: diff
# ---------------------------------------------------------------------------
def _git_diff(base: str, *, repo_root: Path) -> str:
    completed = subprocess.run(
        ["git", "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", base, "--", SOURCE_ROOT],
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


def run_diff(args: argparse.Namespace, *, emit: Any) -> int:
    started = time.monotonic()
    repo_root = Path(args.repo_root).resolve()
    backend_dir = repo_root / "backend"
    baseline_path = repo_root / args.baseline
    budget_minutes = args.budget_minutes
    if not MIN_BUDGET_MINUTES <= budget_minutes <= MAX_BUDGET_MINUTES:
        emit(f"[diff-mutation] --budget-minutes must be between {MIN_BUDGET_MINUTES} and {MAX_BUDGET_MINUTES}, got {budget_minutes}")
        return EXIT_CONFIG

    try:
        baseline = load_baseline(baseline_path.read_text(encoding="utf-8"), source=str(baseline_path))
        surface = load_mutation_surface(backend_dir / "pyproject.toml")
        changed = parse_diff(_git_diff(args.base, repo_root=repo_root))
        plan = build_plan(changed, repo_root=repo_root, surface=surface)
    except (BaselineError, DiffParseError, ValueError, RuntimeError, OSError) as exc:
        emit(f"[diff-mutation] FAILED CLOSED: {exc}")
        if args.github_annotations:
            emit(_annotate("error", "Mutation diff mapping failed", str(exc)))
        return EXIT_FAILED

    _report_plan(plan, emit)
    if not plan.modules:
        emit("[diff-mutation] no changed function lives in a mutated module; nothing to run.")
        return _finish(args, plan, survivors=[], statuses={}, budget_seconds=budget_minutes * 60, started=started, emit=emit)

    deadline = time.monotonic() + budget_minutes * 60
    runs, failure = _run_modules(plan.modules, backend_dir=backend_dir, deadline=deadline, emit=emit)
    if failure is not None:
        budget_hit = "budget exhausted" in failure
        emit(f"[diff-mutation] {'BUDGET' if budget_hit else 'FAILED'}: {failure}")
        if args.github_annotations:
            emit(_annotate("error", "Mutation diff run incomplete", failure))
        return EXIT_BUDGET if budget_hit else EXIT_FAILED

    try:
        statuses = read_mutant_statuses(backend_dir / "mutants")
    except ValueError as exc:
        emit(f"[diff-mutation] FAILED CLOSED: {exc}")
        return EXIT_FAILED
    if not statuses:
        emit("[diff-mutation] FAILED CLOSED: mutmut produced no mutant results; the run is not evidence of anything.")
        return EXIT_FAILED

    survivors = new_survivors(statuses, plan.prefixes, baseline.survivors)
    _report_run_summary(runs, statuses, plan, survivors, baseline, emit)
    return _finish(args, plan, survivors=survivors, statuses=statuses, budget_seconds=budget_minutes * 60, started=started, emit=emit)


def _report_plan(plan: MutationPlan, emit: Any) -> None:
    emit(f"[diff-mutation] changed files in the mutation surface: {len(plan.changed)}")
    for path, lines in sorted(plan.changed.items()):
        emit(f"  {path}: {_condense(sorted(lines))}")
    if plan.outside_surface:
        emit(f"[diff-mutation] outside [tool.mutmut] source_paths (not gated): {', '.join(plan.outside_surface)}")
    for path, lines in sorted(plan.uncovered_lines.items()):
        emit(f"[diff-mutation] {path}: changed line(s) {_condense(sorted(lines))} are outside any function (mutmut generates no mutant there)")
    emit(f"[diff-mutation] changed functions to gate: {len(plan.scopes)}")
    for scope in plan.scopes:
        emit(f"  {scope.module}.{scope.qualname} (lines {scope.start}-{scope.end}) -> {scope.mutant_prefix}*")
    for scope in plan.unmutatable:
        emit(f"[diff-mutation] {scope.module}.{scope.qualname} (lines {scope.start}-{scope.end}) changed but mutmut never mutates it (decorated or never-mutate name); no mutant can gate this change")
    emit(f"[diff-mutation] modules to run: {', '.join(plan.modules) or '(none)'}")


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


def _report_run_summary(runs: list[MutmutRun], statuses: dict[str, str], plan: MutationPlan, survivors: list[str], baseline: MutationBaseline, emit: Any) -> None:
    in_scope = mutants_for_prefixes(statuses, plan.prefixes)
    counts: dict[str, int] = {}
    for status in in_scope.values():
        counts[status] = counts.get(status, 0) + 1
    emit(f"[diff-mutation] mutants in the changed functions: {len(in_scope)} ({', '.join(f'{k}={v}' for k, v in sorted(counts.items())) or 'none'})")
    allowed = sorted(name for name, status in in_scope.items() if status == "survived" and name in baseline.survivors)
    if allowed:
        emit(f"[diff-mutation] survivors already reviewed in the baseline: {len(allowed)}")
        for name in allowed:
            emit(f"  (allowed) {name}")
    for run in runs:
        emit(f"[diff-mutation] {'+'.join(run.modules)}: exit {run.returncode} in {run.seconds:.1f}s")
    if survivors:
        emit(f"[diff-mutation] NEW SURVIVORS in changed functions: {len(survivors)}")
        for name in survivors:
            emit(f"  {name}")
    else:
        emit("[diff-mutation] no new survivors in changed functions.")


def _finish(args: argparse.Namespace, plan: MutationPlan, *, survivors: list[str], statuses: dict[str, str], budget_seconds: float, started: float, emit: Any) -> int:
    elapsed = time.monotonic() - started
    exit_code = EXIT_FAILED if survivors else EXIT_CLEAN
    in_scope = mutants_for_prefixes(statuses, plan.prefixes) if statuses else {}
    report = {
        "mode": "diff",
        "base": args.base,
        "budget_seconds": budget_seconds,
        "elapsed_seconds": round(elapsed, 2),
        "changed_files": {path: sorted(lines) for path, lines in plan.changed.items()},
        "gated_functions": [{"module": scope.module, "qualname": scope.qualname, "start": scope.start, "end": scope.end, "mutant_prefix": scope.mutant_prefix} for scope in plan.scopes],
        "modules": list(plan.modules),
        "mutants_in_scope": len(in_scope),
        "survivors_in_scope": sorted(name for name, status in in_scope.items() if status == "survived"),
        "new_survivors": survivors,
        "exit_code": exit_code,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        emit(f"[diff-mutation] wrote {args.json_out}")
    emit(f"[diff-mutation] {'FAILED' if survivors else 'OK'} in {elapsed:.1f}s of the {budget_seconds:.0f}s budget")
    if survivors and args.github_annotations:
        listing = "\n".join(f"{name} (new surviving mutant in a changed function)" for name in survivors)
        level = "error" if args.blocking else "warning"
        emit(_annotate(level, "Mutation survivors in changed functions", listing + "\nAdd a test that fails without the mutation, or triage it into the baseline with a ticket."))
    return exit_code


# ---------------------------------------------------------------------------
# Subcommand: kill-rate
# ---------------------------------------------------------------------------
def run_kill_rate(args: argparse.Namespace, *, emit: Any) -> int:
    started = time.monotonic()
    repo_root = Path(args.repo_root).resolve()
    backend_dir = repo_root / "backend"
    baseline_path = repo_root / args.baseline
    try:
        baseline = load_baseline(baseline_path.read_text(encoding="utf-8"), source=str(baseline_path))
        surface = load_mutation_surface(backend_dir / "pyproject.toml")
    except (BaselineError, ValueError, OSError) as exc:
        emit(f"[mutation-kill-rate] FAILED CLOSED: {exc}")
        return EXIT_FAILED

    modules = tuple(module.strip() for module in args.modules.split(",") if module.strip())
    if not modules:
        emit("[mutation-kill-rate] --modules must name at least one module")
        return EXIT_CONFIG
    unknown = [module for module in modules if not _module_in_surface(module, surface)]
    if unknown:
        emit(f"[mutation-kill-rate] module(s) outside [tool.mutmut] source_paths: {', '.join(unknown)}")
        return EXIT_CONFIG
    missing_floor = [module for module in modules if module not in baseline.kill_rate]
    if missing_floor:
        emit(f"[mutation-kill-rate] FAILED CLOSED: no reviewed kill-rate floor for {', '.join(missing_floor)}; add one to {args.baseline} with a ticket and review date.")
        return EXIT_FAILED

    deadline = time.monotonic() + args.budget_minutes * 60
    _runs, failure = _run_modules(modules, backend_dir=backend_dir, deadline=deadline, emit=emit, wildcard_factory=module_subtree_wildcards)
    if failure is not None:
        emit(f"[mutation-kill-rate] {'BUDGET' if 'budget exhausted' in failure else 'FAILED'}: {failure}")
        return EXIT_BUDGET if "budget exhausted" in failure else EXIT_FAILED

    try:
        statuses = read_mutant_statuses(backend_dir / "mutants")
    except ValueError as exc:
        emit(f"[mutation-kill-rate] FAILED CLOSED: {exc}")
        return EXIT_FAILED

    regressions: list[str] = []
    rows: list[dict[str, Any]] = []
    emit("[mutation-kill-rate] module | killed | measured | rate | floor | verdict")
    for module in modules:
        killed, measured = kill_rate(statuses, module_subtree_prefixes(module))
        rate = killed / measured if measured else 0.0
        floor = baseline.kill_rate[module]
        rows.append({"module": module, "killed": killed, "measured": measured, "rate": round(rate, 4), "floor": floor})
        verdict = "OK" if rate + 1e-9 >= floor else "REGRESSION"
        emit(f"  {module} | {killed} | {measured} | {rate:.3f} | {floor:.3f} | {verdict}")
        if rate + 1e-9 < floor:
            regressions.append(f"{module}: kill rate {rate:.3f} < committed floor {floor:.3f}")
    elapsed = time.monotonic() - started
    emit(f"[mutation-kill-rate] {len(rows)} module(s) checked in {elapsed:.1f}s")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"mode": "kill-rate", "elapsed_seconds": round(elapsed, 2), "modules": rows, "regressions": regressions}, indent=2) + "\n", encoding="utf-8")
    if regressions:
        emit("[mutation-kill-rate] REGRESSION against the committed floor:")
        for regression in regressions:
            emit(f"  {regression}")
        if args.github_annotations:
            emit(_annotate("error", "Mutation kill rate regressed", "\n".join(regressions)))
        return EXIT_FAILED
    return EXIT_CLEAN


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
