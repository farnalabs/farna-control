#!/usr/bin/env python3
"""Static PR-readiness report for a farna-control branch.

Default mode is static: it reads the git diff and the working tree, runs no
tests, no network and no git hooks.  ``--verify`` adds an explicit, bounded,
serial run of the whole affected test files.  ``--pr-body`` delegates the
``Proves:`` marker to the real checker (``scripts/run_check_prove_the_fix.py``)
instead of re-implementing it.

The report separates three kinds of result:

* **blocker** - determinable now, and CI or a reviewer would reject the PR;
* **advice** - worth checking by hand; static analysis cannot decide it;
* **deferred** - deliberately not run here (Docker/browser suites, PR metadata
  applied at creation time, generated artefacts that need a toolchain).

Exit codes: ``0`` no blockers, ``1`` at least one blocker, ``2`` usage error or
the changed-path scope could not be established (never guessed, never widened
to the full suite).

Usage::

    python scripts/pr_ready.py
    python scripts/pr_ready.py --json
    python scripts/pr_ready.py --pr-body /tmp/pr-body.md
    python scripts/pr_ready.py --history /tmp/test-history.json
    python scripts/pr_ready.py --pr-base dist/far-3529-base
    python scripts/pr_ready.py --verify --max-files 20 --time-budget-seconds 900

A non-main ``--pr-base`` queries GitHub for open pull requests through
``scripts/run_check_pr_base.py`` and must be the head branch of an open PR;
``main`` (the default) is allowed without any network call.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from importlib.machinery import SourceFileLoader
from importlib.util import find_spec, module_from_spec, spec_from_loader
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn

TOOL_VERSION = 1
DEFAULT_BASE = "origin/main"
DEFAULT_MAX_FILES = 40
DEFAULT_TIME_BUDGET_SECONDS = 600
DEFAULT_PER_FILE_TIMEOUT = 120
DEFAULT_STATIC_TOOL_TIMEOUT = 60
DEFAULT_PR_BASE = "main"
PR_BASE_CHECKER = "run_check_pr_base.py"
_GITHUB_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)
_GITHUB_REMOTE_RE = re.compile(r"github\.com[/:](?P<owner>[A-Za-z0-9][A-Za-z0-9._-]*)/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*?)(?:\.git)?/?$", re.ASCII)
CHECK_PR_BASE = "pr-base"
_CHECK_AFFECTED_TESTS = "affected-tests"
_CHECK_SHARED_STATE = "shared-state"
_CHECK_GENERATED_SCHEMA = "generated-schema"
_CHECK_MIGRATION_GATE = "migration-gate"
_CHECK_RATCHET_BASELINES = "ratchet-baselines"
_CHECK_TEST_STYLE = "test-style"
_CHECK_SLOW_SUITES = "slow-suites"
_FLAG_NAME_ONLY = "--name-only"
_FLAG_BASE = "--base"
_FLAG_PR_BODY = "--pr-body"
_FLAG_HISTORY = "--history"
_FLAG_PER_FILE_TIMEOUT = "--per-file-timeout"
_WORKFLOW_WORKING_DIRECTORY = "working-directory"
_PR_BASE_SUGGESTION = "Retarget the PR at main, or stack it on the head branch of an open PR; never target a synthetic integration branch."

BACKEND_SRC_PREFIX = "backend/src/"
API_SRC_PREFIX = "backend/src/farna/api/"
FRONTEND_SRC_PREFIX = "frontend/src/"
E2E_TESTS_PREFIX = "frontend/tests/e2e/"
BACKEND_TESTS_PREFIX = "backend/tests/"
PRODUCT_PREFIXES = (BACKEND_SRC_PREFIX, FRONTEND_SRC_PREFIX)
WORKFLOWS_PREFIX = ".github/workflows/"
YAML_SUFFIXES = (".yml", ".yaml")
MIGRATIONS_PREFIX = "backend/src/farna/db/migrations/versions/"
SCHEMA_TS = "frontend/src/lib/api/schema.ts"
MANIFEST = "frontend/src/manifest.yaml"
LOCALE_FILE = "frontend/src/locales/en-US.js"
NAV_TS = "frontend/src/config/navigation.ts"
E2E_ROUTE_METHODS_SCRIPT = "scripts/run_check_e2e_route_methods.py"

#: Vitest owns specs under frontend/src (``vitest run src``); Playwright owns
#: frontend/tests/e2e.  The vitest spec suffixes mirror the repo's actual specs.
_FRONTEND_SPEC_SUFFIXES = (".spec.ts", ".test.ts", ".spec.tsx", ".test.tsx", ".spec.js", ".test.js", ".spec.jsx", ".test.jsx")
_FRONTEND_SOURCE_SUFFIXES = (".vue", ".ts", ".js", ".tsx", ".jsx")
_IMPORT_SPECIFIER_RES = (
    re.compile(r"""\bfrom\s+['"]([^'"]+)['"]"""),
    re.compile(r"""\bimport\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\bimport\s+['"]([^'"]+)['"]"""),
    re.compile(r"""\bvi\.(?:mock|doMock|unmock)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\brequire\s*\(\s*['"]([^'"]+)['"]"""),
)

#: Test roots an advisory history recommendation may name.  A history entry is
#: never executed and never narrows the static selection.
HISTORY_TEST_ROOTS = (BACKEND_TESTS_PREFIX, FRONTEND_SRC_PREFIX, "frontend/tests/")

_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_I18N_CALL_RE = re.compile(r"(?:\$t|(?<![.$\w])t)\(\s*['\"]([A-Za-z0-9_.-]+)['\"]\s*[,)]")

#: Allow-list for a caller-supplied input path.  The value is derived through
#: ``fullmatch(...).group(0)`` and then resolved/confined to an allowed root, so
#: a tainted path cannot escape the repository or temp roots
#: (pythonsecurity:S8707).  Spaces are allowed because legitimate temp paths
#: can contain them; the path is never passed through a shell.
_INPUT_PATH_CHARS_RE = re.compile(r"[A-Za-z0-9._/\\: @+,=~-]+", re.ASCII)
#: A git revision name: never starts with ``-`` and admits no shell/argv
#: metacharacters or whitespace (pythonsecurity:S8705).
_SAFE_REF_RE = re.compile(r"\w[\w./~^@{}-]*", re.ASCII)
#: A backend pytest path for --verify: repo-relative, under backend/tests, .py.
#: Group 1 is the path relative to backend/ (as pytest receives it).
_VERIFY_TEST_PATH_RE = re.compile(
    r"backend/(tests/(?:\w[\w.-]*/)*\w[\w.-]*\.py)",
    re.ASCII,
)
#: A positive integer option token with no sign or whitespace.
_POSITIVE_INT_TOKEN_RE = re.compile(r"[1-9]\d{0,8}", re.ASCII)

#: Workflow script references: a path token anchored at a path boundary so a
#: longer path like ``backend/scripts/foo.py`` or ``tests/unit/scripts/foo.py``
#: is not misread as a repo-root ``scripts/`` reference. Relative ``./`` and
#: ``../`` prefixes are preserved and resolved against the job/step cwd.
_SCRIPT_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+", re.ASCII)
_SCRIPT_RELATIVE_PREFIXES = ("./", "../")
_SCRIPT_ROOT_PREFIXES = ("scripts/", ".github/scripts/")
_SCRIPT_SUFFIXES = ("py", "sh", "ps1")
OWNED_PAGES_TEST = "backend/tests/architecture/test_product_map_consistency.py"
TEST_STYLE_SCANNER = "backend/tests/architecture/test_test_suite_quality.py"
#: A bounded, pure-AST subset of the scanner's lenses run in-process. They
#: never import pytest, spawn subprocesses or start xdist workers.
_TEST_STYLE_LENS_NAMES = (
    "test_no_always_pass_or_fail_assertions",
    "test_no_bare_except",
    "test_no_debugger_remnants",
    "test_no_stray_print_in_test_code",
    "test_no_empty_container_literal_equality",
    "test_no_empty_container_membership",
    "test_no_compound_boolean_assertions",
    "test_no_computed_wall_clock_sleep",
    "test_no_redundant_bool_in_assert",
    "test_no_negated_comparison_asserts",
    "test_no_environ_mutation_without_monkeypatch",
    "test_no_cwd_mutation_without_monkeypatch",
)


class Scope:
    """The resolved changed-file scope for a branch."""

    def __init__(self, changed: list[str], dirty: bool, merge_base: str) -> None:
        self.changed = changed
        self.dirty = dirty
        self.merge_base = merge_base


class Report:
    """A report accumulating blockers, advice and deferred items."""

    def __init__(self, base: str, repo: Path) -> None:
        self.base = base
        self.repo = repo
        self.blockers: list[dict[str, Any]] = []
        self.advice: list[dict[str, Any]] = []
        self.deferred: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.changed: list[str] = []
        self.dirty = False
        self.selected_tests: list[str] = []
        self.history_recommendations: list[dict[str, Any]] = []
        self.verify: dict[str, Any] = {"requested": False, "ran": [], "deferred": []}
        self.scope_unknown = False

    def add(self, bucket: str, check: str, message: str, files: list[str] | None = None, suggestion: str | None = None, reason: str | None = None) -> None:
        entry: dict[str, Any] = {"check": check, "message": message}
        if files:
            entry["files"] = sorted(files)
        if suggestion:
            entry["suggestion"] = suggestion
        if reason:
            entry["reason"] = reason
        getattr(self, bucket).append(entry)

    def blocker(self, check: str, message: str, files: list[str] | None = None, suggestion: str | None = None, reason: str | None = None) -> None:
        self.add("blockers", check, message, files, suggestion, reason)

    def advise(self, check: str, message: str, files: list[str] | None = None, suggestion: str | None = None, reason: str | None = None) -> None:
        self.add("advice", check, message, files, suggestion, reason)

    def defer(self, check: str, message: str, files: list[str] | None = None, suggestion: str | None = None, reason: str | None = None) -> None:
        self.add("deferred", check, message, files, suggestion, reason)

    def check(self, name: str, status: str, detail: str = "", reason: str | None = None) -> None:
        entry: dict[str, Any] = {"name": name, "status": status}
        if detail:
            entry["detail"] = detail
        if reason:
            entry["reason"] = reason
        self.checks.append(entry)

    def as_dict(self, status: str) -> dict[str, Any]:
        return {
            "tool": "pr_ready",
            "version": TOOL_VERSION,
            "status": status,
            "base": self.base,
            "repo": self.repo.as_posix(),
            "dirty": self.dirty,
            "changed_files": self.changed,
            "blockers": self.blockers,
            "advice": self.advice,
            "deferred": self.deferred,
            "checks": self.checks,
            "selected_tests": self.selected_tests,
            "history_recommendations": self.history_recommendations,
            "verify": self.verify,
        }


def _run_git(repo: Path, *args: str, strip: bool = True) -> str | None:
    """Run a read-only git command; ``None`` means the command failed."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() if strip else completed.stdout


def _status_paths(status_output: str) -> list[str]:
    """Extract repo-relative paths from ``git status --porcelain -z`` output.

    NUL-separated entries preserve leading spaces in both the status columns and
    the path; stripping the whole output or the path would corrupt modified
    tracked paths and filenames with leading spaces. Rename/copy entries carry
    the original path as the next NUL field, which is skipped.
    """
    paths: list[str] = []
    entries = status_output.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        raw = entry[3:]
        if "R" in code or "C" in code:
            index += 1
        if raw:
            paths.append(raw.replace("\\", "/"))
    return paths


def resolve_scope(repo: Path, base: str) -> Scope | None:
    """Resolve the changed files against *base*.

    ``None`` means the scope cannot be established (no merge base, a failed
    ``git diff``/``git status``), which is reported as unknown - never treated
    as an empty or full scope.
    """
    try:
        safe_base = _sanitize_git_ref(base)
    except ValueError:
        return None
    merge_base = _run_git(repo, "merge-base", safe_base, "HEAD")
    if not merge_base:
        return None
    committed = _run_git(repo, "diff", _FLAG_NAME_ONLY, f"{merge_base}...HEAD")
    status = _run_git(repo, "status", "--porcelain", "-z", "--untracked-files=all", strip=False)
    if committed is None or status is None:
        return None
    working = _status_paths(status)
    changed = sorted({*committed.splitlines(), *working})
    return Scope(changed, bool(working), merge_base)


def _is_safe_repo_relative(rel: str) -> bool:
    """True for a plain repo-relative path with no traversal segment."""
    if not rel or rel.startswith("/") or _WINDOWS_ABSOLUTE_RE.match(rel):
        return False
    return ".." not in Path(rel).parts


def _read_text(repo: Path, rel: str) -> str | None:
    """Read a repo-relative text file, confined to the repository."""
    if not _is_safe_repo_relative(rel):
        return None
    path = (repo / rel).resolve()
    try:
        if not path.is_relative_to(repo.resolve()):
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _save_text(repo: Path, rel: str) -> str | None:
    """Read a working-tree file without letting it escape *repo*."""
    return _read_text(repo, rel)


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _allowed_input_roots(repo: Path) -> tuple[Path, ...]:
    """Roots a CLI-supplied input file may live under.

    The repo and the system temp directory cover local runs, CI workflow files
    and tests.  macOS ``/tmp`` resolves to ``/private/tmp``, which is not under
    ``tempfile.gettempdir()``; include it when it exists so a documented
    ``/tmp/pr-body.md`` still works.
    """
    roots = [repo.resolve(), Path(tempfile.gettempdir()).resolve()]
    if os.name != "nt":
        system_tmp = Path(os.sep, "tmp").resolve()
        if system_tmp.is_dir() and all(system_tmp != root for root in roots):
            roots.append(system_tmp)
    return tuple(roots)


def _sanitize_input_file(raw: str | Path, label: str, repo: Path) -> Path:
    """Bound a CLI-supplied input path to plain chars and an allowed root.

    Mirrors ``scripts/run_check_prove_the_fix.py``: derive the path through
    ``fullmatch(...).group(0)`` (dropping the taint SonarCloud tracks into
    filesystem sinks), reject a leading ``-`` or a ``.``/``..`` traversal
    segment, then resolve and require containment under the repository or the
    system temp directory (pythonsecurity:S8707).  Raises ``ValueError`` with a
    clear message on refusal.
    """
    text = str(raw)
    matched = _INPUT_PATH_CHARS_RE.fullmatch(text)
    if matched is None:
        raise ValueError(f"invalid {label}: {text!r} is not a plain file path")
    safe = matched.group(0)
    if safe.startswith("-"):
        raise ValueError(f"invalid {label}: {text!r} must not start with '-'")
    if any(part in {".", ".."} for part in re.split(r"[\\/]", safe)):
        raise ValueError(f"invalid {label}: {text!r} contains a traversal segment")
    candidate = Path(safe)
    if _WINDOWS_ABSOLUTE_RE.match(safe) and not candidate.is_absolute():
        raise ValueError(f"invalid {label}: {text!r} resolves outside the repository and temp directory")
    resolved = candidate.resolve()
    if not any(_is_within(root, resolved) for root in _allowed_input_roots(repo)):
        raise ValueError(f"invalid {label}: {text!r} resolves outside the repository and temp directory")
    return resolved


def _sanitize_git_ref(value: str, label: str = _FLAG_BASE) -> str:
    """Return a fresh, argv-safe git revision name or raise ``ValueError``."""
    matched = _SAFE_REF_RE.fullmatch(value or "")
    if matched is None or matched.group(0).startswith("-"):
        raise ValueError(f"invalid {label}: {value!r} is not a safe git revision name")
    return matched.group(0)


def _sanitize_argv_path(value: str | Path, label: str) -> str:
    """Return a fresh, argv-safe path string for a fixed-program argv list."""
    text = str(value)
    matched = _INPUT_PATH_CHARS_RE.fullmatch(text)
    if matched is None or matched.group(0).startswith("-"):
        raise ValueError(f"invalid {label}: {text!r} is not a safe path argument")
    return matched.group(0)


def _positive_int_token(value: object, label: str) -> str:
    """Return a fresh positive-integer argv token or raise ``ValueError``."""
    matched = _POSITIVE_INT_TOKEN_RE.fullmatch(str(value))
    if matched is None:
        raise ValueError(f"invalid {label}: {value!r} must be a positive integer")
    return matched.group(0)


def _load_module(path: Path, name: str) -> ModuleType | None:
    if not path.is_file():
        return None
    loader = SourceFileLoader(name, str(path))
    spec = spec_from_loader(name, loader)
    if spec is None:
        return None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


_SCRIPT_CACHE: dict[Path, ModuleType | None] = {}


def _load_script(repo: Path, filename: str, module_name: str) -> ModuleType | None:
    """Load a sibling script from *repo* or this script's own scripts directory."""
    candidates = (repo / "scripts" / filename, Path(__file__).resolve().parent / filename)
    for path in candidates:
        resolved = path.resolve()
        if resolved in _SCRIPT_CACHE:
            module = _SCRIPT_CACHE[resolved]
        else:
            try:
                module = _load_module(path, module_name)
            except Exception:
                module = None
            _SCRIPT_CACHE[resolved] = module
        if module is not None:
            return module
    return None


def _load_affected(repo: Path) -> ModuleType | None:
    """Load the repo's own affected-tests discovery module."""
    try:
        return _load_module(repo / "scripts" / "run_affected_tests.py", "pr_ready_affected_tests")
    except Exception:
        return None


def _load_affected_for_suites(repo: Path) -> ModuleType | None:
    """Load the affected-tests module used for suite classification."""
    return _load_affected(repo) or _load_script(repo, "run_affected_tests.py", "pr_ready_affected_suites")


def _changed_test_sources(changed: list[str]) -> list[str]:
    """Python files under backend/tests, including conftest support modules."""
    return [path for path in changed if path.startswith(BACKEND_TESTS_PREFIX) and path.endswith(".py")]


def _changed_test_files(changed: list[str]) -> list[str]:
    return [path for path in changed if path.startswith(BACKEND_TESTS_PREFIX) and path.endswith(".py") and Path(path).name not in {"conftest.py", "__init__.py"} and (Path(path).name.startswith("test_") or Path(path).name.endswith("_test.py"))]


def _is_frontend_test_spec(path: str) -> bool:
    """True for a changed frontend Vitest or Playwright spec file."""
    return path.startswith("frontend/") and path.endswith(_FRONTEND_SPEC_SUFFIXES)


def _is_vitest_spec(path: str) -> bool:
    """True for a Vitest unit spec under frontend/src."""
    return path.startswith(FRONTEND_SRC_PREFIX) and path.endswith(_FRONTEND_SPEC_SUFFIXES)


def _is_e2e_spec(path: str) -> bool:
    """True for a Playwright spec under frontend/tests/e2e."""
    return path.startswith(E2E_TESTS_PREFIX) and path.endswith(_FRONTEND_SPEC_SUFFIXES)


def _spec_base_name(path: str) -> str:
    """Return ``Foo`` for ``Foo.spec.ts`` / ``Foo.test.ts`` (extension and suffix stripped)."""
    name = Path(path).name
    for suffix in _FRONTEND_SPEC_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(path).stem


def _all_vitest_specs(repo: Path) -> list[str]:
    """Every Vitest spec file on disk under frontend/src (repo-relative)."""
    root = repo / "frontend" / "src"
    if not root.is_dir():
        return []
    specs: list[str] = []
    for match in root.rglob("*"):
        if not match.is_file():
            continue
        rel = match.relative_to(repo).as_posix()
        if _is_vitest_spec(rel):
            specs.append(rel)
    return sorted(specs)


def _import_module_paths(spec_rel: str, text: str) -> set[str]:
    """Resolve a spec's relative and ``@/`` import specifiers to repo paths."""
    paths: set[str] = set()
    spec_dir = Path(spec_rel).parent
    for pattern in _IMPORT_SPECIFIER_RES:
        for specifier in pattern.findall(text):
            if specifier.startswith("@/"):
                candidate = f"frontend/src/{specifier[2:]}"
            elif specifier.startswith("."):
                candidate = (spec_dir / specifier).as_posix()
            else:
                continue
            normalized = posixpath.normpath(candidate)
            if normalized == ".." or normalized.startswith("../"):
                continue
            paths.add(normalized)
    return paths


def _import_keys_for_source(source_rel: str) -> set[str]:
    """Paths an import specifier may use to point at *source_rel*."""
    path = Path(source_rel)
    keys = {source_rel}
    if path.suffix:
        keys.add(path.with_suffix("").as_posix())
    if path.name.startswith("index."):
        keys.add(path.parent.as_posix())
        keys.add((path.parent / "index").as_posix())
    return keys


def _spec_imports(repo: Path, specs: list[str]) -> dict[str, set[str]]:
    imports: dict[str, set[str]] = {}
    for spec in specs:
        text = _read_text(repo, spec)
        if text is not None:
            imports[spec] = _import_module_paths(spec, text)
    return imports


def _spec_matches_source(spec: str, spec_base: str, source: str, imports: dict[str, set[str]]) -> bool:
    stem = Path(source).stem
    if spec_base == stem or spec_base.startswith((f"{stem}-", f"{stem}.", f"{stem}_")):
        return True
    return bool(_import_keys_for_source(source) & imports.get(spec, set()))


def _frontend_related_specs(repo: Path, changed: list[str]) -> set[str]:
    """Changed frontend specs plus Vitest specs related to changed frontend source.

    A changed frontend source file maps to a Vitest spec where the mapping is
    reliably discoverable: the spec filename stem matches the source stem
    (optionally followed by ``-``, ``.`` or ``_``), or the spec imports the
    source through a relative or ``@/`` module specifier.  No speculative
    fuzzy matching is attempted; an unmapped source change is reported as an
    explicit frontend deferral instead.
    """
    selected = {path for path in changed if _is_frontend_test_spec(path)}
    sources = [path for path in changed if path.startswith(FRONTEND_SRC_PREFIX) and not _is_vitest_spec(path) and path.endswith(_FRONTEND_SOURCE_SUFFIXES)]
    if not sources:
        return selected
    specs = _all_vitest_specs(repo)
    if not specs:
        return selected
    spec_bases = {spec: _spec_base_name(spec) for spec in specs}
    imports = _spec_imports(repo, specs)
    for spec in specs:
        if any(_spec_matches_source(spec, spec_bases[spec], source, imports) for source in sources):
            selected.add(spec)
    return selected


def _dotted_module(rel: str) -> str | None:
    if not rel.startswith(BACKEND_SRC_PREFIX) or not rel.endswith(".py"):
        return None
    dotted = rel.removeprefix(BACKEND_SRC_PREFIX).removesuffix(".py").replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted.removesuffix(".__init__")
    return dotted


def _tests_importing_module(repo: Path, dotted: str) -> set[str]:
    """Test modules that mention a changed backend module's dotted import path."""
    hits: set[str] = set()
    tests_root = repo / "backend" / "tests"
    if not tests_root.is_dir():
        return hits
    for match in tests_root.rglob("test_*.py"):
        try:
            text = match.read_text(encoding="utf-8")
        except OSError:
            continue
        if dotted in text:
            hits.add(match.relative_to(repo).as_posix())
    return hits


def _tests_mentioning_name(repo: Path, name: str) -> set[str]:
    """Test modules that mention a changed file's basename (pins/contracts)."""
    hits: set[str] = set()
    tests_root = repo / "backend" / "tests"
    if not name or not tests_root.is_dir():
        return hits
    for match in tests_root.rglob("test_*.py"):
        try:
            text = match.read_text(encoding="utf-8")
        except OSError:
            continue
        if name in text:
            hits.add(match.relative_to(repo).as_posix())
    return hits


def _affected_test_files(repo: Path, changed: list[str], report: Report) -> set[str]:
    affected = _load_affected(repo)
    if affected is None:
        report.advise(_CHECK_AFFECTED_TESTS, "scripts/run_affected_tests.py is missing; affected discovery was not applied")
        return set()
    previous = Path.cwd()
    try:
        os.chdir(repo)
        return set(affected._select_test_files(changed))
    except (OSError, ValueError, AttributeError) as exc:
        report.advise(_CHECK_AFFECTED_TESTS, f"affected-tests discovery could not run ({exc}); run scripts/run_affected_tests.py by hand")
        return set()
    finally:
        os.chdir(previous)


def _related_tests_for_changed(repo: Path, changed: list[str]) -> set[str]:
    selected: set[str] = set()
    for rel in changed:
        dotted = _dotted_module(rel)
        if dotted is not None:
            selected.update(_tests_importing_module(repo, dotted))
        if rel.startswith(MIGRATIONS_PREFIX):
            selected.add("backend/tests/architecture/test_migration_gate.py")
            selected.add("backend/tests/unit/scripts/test_run_check_migration_heads.py")
        if rel == MANIFEST:
            selected.add("backend/tests/architecture/test_product_map_consistency.py")
        if rel.startswith(WORKFLOWS_PREFIX):
            selected.update(_tests_mentioning_name(repo, Path(rel).name))
            selected.add("backend/tests/unit/scripts/test_ci_workflow_contract.py")
        if rel == LOCALE_FILE:
            selected.update(_tests_mentioning_name(repo, Path(rel).name))
    return selected


def _defer_support_modules(changed: list[str], report: Report) -> None:
    for rel in changed:
        if rel.startswith(BACKEND_TESTS_PREFIX) and Path(rel).name in {"conftest.py", "__init__.py"}:
            report.defer(
                _CHECK_AFFECTED_TESTS,
                f"{rel} is a conftest/support module; pytest collects no tests from it directly and auto-loads it into selected suites",
                [rel],
                "Run the suite whose conftest changed (or the affected tests); do not pass conftest.py as a pytest target.",
            )


def select_static_tests(repo: Path, changed: list[str], report: Report) -> list[str]:
    """Select whole test files to run, using existing discovery plus imports.

    The selection is purely additive: a history recommendation can never remove
    a file from it and is never run by ``--verify``.
    """
    selected: set[str] = set(_changed_test_files(changed))
    selected.update(_frontend_related_specs(repo, changed))
    selected.update(_affected_test_files(repo, changed, report))
    selected.update(_related_tests_for_changed(repo, changed))
    _defer_support_modules(changed, report)
    surviving = sorted(path for path in selected if (repo / path).is_file())
    missing = sorted(path for path in selected if not (repo / path).is_file())
    if missing:
        report.advise(_CHECK_AFFECTED_TESTS, "some selected test files no longer exist", missing)
    return surviving


def scan_shared_state(repo: Path, changed: list[str], report: Report) -> None:
    """Detect changed tests that leak process-global state between tests.

    Focused on writes a static reader can prove: module-scope environment
    mutation and module-scope working-directory changes are blockers; a direct
    environment write inside a test (rather than through ``monkeypatch``) and a
    module-scope ``sys.path`` edit are advice with the cleanup to apply.  Each
    finding names the writer and the fix, so the leak can be fixed where it is
    written instead of being papered over in a later test.
    """
    for rel in _changed_test_sources(changed):
        text = _read_text(repo, rel)
        if text is None:
            report.advise(_CHECK_SHARED_STATE, f"{rel} could not be read for shared-state analysis", [rel])
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            report.defer(_CHECK_SHARED_STATE, f"{rel} could not be parsed; shared-state analysis deferred", [rel])
            continue
        _scan_shared_state_tree(rel, tree, report)


def _module_scope_expressions(node: ast.AST) -> Iterator[ast.AST]:
    """Yield expressions executed at import time, including nested blocks.

    Module-level ``if``/``try``/``with``/``for`` blocks run at import and their
    writes leak exactly like a bare top-level assignment. Function bodies are
    skipped (handled by the per-function scan); class bodies are import-time.
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    if isinstance(node, ast.Expr):
        yield node.value
        return
    if isinstance(node, ast.ClassDef):
        for child in node.body:
            yield from _module_scope_expressions(child)
        return
    if isinstance(node, ast.stmt) and not isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.Match)):
        yield node
        return
    for member in ast.iter_child_nodes(node):
        if isinstance(member, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from _module_scope_expressions(member)


def _scan_shared_state_tree(rel: str, tree: ast.Module, report: Report) -> None:
    module_expressions = list(_module_scope_expressions(tree))
    module_env_writes = [node for node in module_expressions if _is_env_write(node)]
    module_chdir = [node for node in module_expressions if _is_chdir_call(node)]
    module_sys_path = [node for node in module_expressions if _is_sys_path_mutation(node)]
    if module_env_writes:
        message = f"{rel} mutates os.environ at import time; the change can leak into later tests in the same worker"
        if rel.startswith("backend/tests/unit/"):
            report.blocker(_CHECK_SHARED_STATE, message, [rel], "Use monkeypatch.setenv/delenv inside the test, or a fixture with yield teardown; never write os.environ at module scope.")
        else:
            report.advise(_CHECK_SHARED_STATE, f"{message} (this suite may run in its own process; verify the writes are restored)", [rel], "If the suite shares a worker, replace the module-scope writes with a fixture that restores them.")
    if module_chdir:
        message = f"{rel} calls os.chdir at import time; the working directory can leak into later tests"
        if rel.startswith("backend/tests/unit/"):
            report.blocker(_CHECK_SHARED_STATE, message, [rel], "Use monkeypatch.chdir(tmp_path) inside the test instead of chdir at module scope.")
        else:
            report.advise(_CHECK_SHARED_STATE, f"{message} (verify this suite runs in its own process)", [rel], "Use monkeypatch.chdir or save and restore the directory in a fixture.")
    if module_sys_path:
        report.advise(_CHECK_SHARED_STATE, f"{rel} edits sys.path at import time; the entry leaks across tests in the same worker", [rel], "Prefer importing the module through importlib in the test, or save and restore sys.path in a fixture.")

    feature_flag_note = "FeatureFlagRegistry._overrides is process-global. Central per-test isolation is being added in PR #4362; rely on that fixture instead of adding a second per-file cleanup."
    if any(_is_feature_flag_override(node) for node in ast.walk(tree)):
        report.defer(_CHECK_SHARED_STATE, f"{rel} writes FeatureFlagRegistry state without an in-file teardown", [rel], feature_flag_note)

    seen_function_findings: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_function_shared_state(rel, node, report, seen_function_findings)


def _finally_cleanup_write(function: ast.AST, target: ast.AST, predicate: Callable[[ast.AST], bool]) -> bool:
    """True when *target* is a finally-block cleanup for a write in the try body."""
    for node in ast.walk(function):
        if not isinstance(node, ast.Try) or not node.finalbody:
            continue
        in_finally = any(target is nested for stmt in node.finalbody for nested in ast.walk(stmt))
        if not in_finally:
            continue
        if any(predicate(nested) for stmt in node.body for nested in ast.walk(stmt)):
            return True
    return False


def _unprotected_write(function: ast.AST, target: ast.AST, predicate: Callable[[ast.AST], bool]) -> bool:
    return not (_inside_try_finally(function, target) or _finally_cleanup_write(function, target, predicate))


def _scan_function_shared_state(rel: str, node: ast.FunctionDef | ast.AsyncFunctionDef, report: Report, seen: set[str]) -> None:
    for child in ast.walk(node):
        if _is_env_write(child) and _unprotected_write(node, child, _is_env_write) and "env" not in seen:
            seen.add("env")
            report.advise(
                _CHECK_SHARED_STATE,
                f"{rel} writes os.environ inside {node.name} without a try/finally restore",
                [rel],
                "Use monkeypatch.setenv/delenv so teardown is automatic, or restore the previous value in a finally block.",
            )
        if _is_chdir_call(child) and _unprotected_write(node, child, _is_chdir_call) and "chdir" not in seen:
            seen.add("chdir")
            report.advise(
                _CHECK_SHARED_STATE,
                f"{rel} calls os.chdir inside {node.name} without a try/finally restore",
                [rel],
                "Use monkeypatch.chdir(tmp_path) so the previous working directory is restored on teardown.",
            )


def _protected_children(node: ast.AST, protected: bool) -> Iterator[tuple[ast.AST, bool]]:
    for field, value in ast.iter_fields(node):
        children = value if isinstance(value, list) else [value]
        protected_child = protected or (isinstance(node, ast.Try) and field == "body" and bool(node.finalbody))
        for child in children:
            if isinstance(child, ast.AST):
                yield child, protected_child


def _inside_try_finally(function: ast.AST, target: ast.AST) -> bool:
    stack: list[tuple[ast.AST, bool]] = [(function, False)]
    while stack:
        node, protected = stack.pop()
        if node is target:
            return protected
        stack.extend(_protected_children(node, protected))
    return False


def _is_os_environ(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"


def _is_env_write(node: ast.AST) -> bool:
    if isinstance(node, ast.Assign):
        return any(isinstance(target, ast.Subscript) and _is_os_environ(target.value) for target in node.targets)
    if isinstance(node, ast.AugAssign):
        return isinstance(node.target, ast.Subscript) and _is_os_environ(node.target.value)
    if isinstance(node, ast.Delete):
        return any(isinstance(target, ast.Subscript) and _is_os_environ(target.value) for target in node.targets)
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and _is_os_environ(func.value) and func.attr in {"update", "pop", "popitem", "clear", "setdefault"}:
            return True
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "os" and func.attr in {"putenv", "unsetenv"}:
            return True
    return False


def _is_chdir_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return bool(isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "os" and func.attr == "chdir")


def _is_sys_path_mutation(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in {"insert", "append", "extend"}:
        return False
    target = func.value
    return isinstance(target, ast.Attribute) and target.attr == "path" and isinstance(target.value, ast.Name) and target.value.id == "sys"


def _is_feature_flag_override(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        return isinstance(func, ast.Attribute) and func.attr in {"set_override", "clear_overrides"}
    if isinstance(node, ast.Assign):
        return any(isinstance(target, ast.Subscript) and isinstance(target.value, ast.Attribute) and target.value.attr == "_overrides" for target in node.targets)
    return False


def check_proof(repo: Path, changed: list[str], pr_body: str | None, base: str, report: Report) -> None:
    """Apply the real proof checker when product source changed."""
    product = [path for path in changed if path.startswith(PRODUCT_PREFIXES)]
    if not product:
        report.check("proof", "pass", "no product source changed")
        return
    if not pr_body:
        report.blocker(
            "proof",
            "product source changed but no PR body was supplied, so the Proves: marker cannot be checked",
            product,
            "Write the PR body to a file and rerun with --pr-body PATH; CI's prove-the-fix job will otherwise fail.",
        )
        report.check("proof", "blocker", "PR body not supplied")
        return
    code, output = run_proof_checker(repo, changed, pr_body, base)
    if code == 0:
        report.check("proof", "pass", output.strip().splitlines()[-1] if output.strip() else "proved")
        return
    report.blocker(
        "proof",
        f"the real prove-the-fix checker rejected the PR body: {output.strip() or 'run scripts/run_check_prove_the_fix.py directly'}",
        product,
        "Name one touched test that fails without the change on its own Proves: line (no comma in the title).",
    )
    report.check("proof", "blocker", f"exit {code}")


def run_proof_checker(repo: Path, changed: list[str], pr_body: str, base: str) -> tuple[int, str]:
    """Invoke ``scripts/run_check_prove_the_fix.py`` (the real gate).

    The PR body is copied into a tempfile before the checker sees it: the real
    checker's input-path guard rejects spaces and confines reads to the system
    temp directory plus the repo, while a user-supplied path can contain spaces
    or live under macOS ``/tmp`` (which resolves to ``/private/tmp``).
    """
    script = repo / "scripts" / "run_check_prove_the_fix.py"
    if not script.is_file():
        return 2, "scripts/run_check_prove_the_fix.py is missing"
    try:
        safe_body_path = _sanitize_input_file(pr_body, _FLAG_PR_BODY, repo)
        safe_base = _sanitize_git_ref(base)
        safe_script = _sanitize_argv_path(script, "prove-the-fix script")
        safe_repo = _sanitize_argv_path(repo, "--repo-root")
    except ValueError as exc:
        return 2, str(exc)
    try:
        body_text = safe_body_path.read_text(encoding="utf-8")
    except OSError as exc:
        return 2, f"could not read the PR body file: {exc}"
    body_handle, body_copy_path = tempfile.mkstemp(prefix="pr-ready-body-", suffix=".md")
    changed_path: str | None = None
    try:
        with os.fdopen(body_handle, "w", encoding="utf-8") as stream:
            stream.write(body_text)
        changed_handle, changed_path = tempfile.mkstemp(prefix="pr-ready-changed-", suffix=".txt")
        with os.fdopen(changed_handle, "w", encoding="utf-8") as stream:
            stream.write("\n".join(changed) + "\n")
        completed = subprocess.run(
            [
                sys.executable,
                safe_script,
                _FLAG_PR_BODY,
                body_copy_path,
                "--changed-files",
                changed_path,
                "--repo-root",
                safe_repo,
                "--base-ref",
                safe_base,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 2, f"could not run the prove-the-fix checker: {exc}"
    finally:
        Path(body_copy_path).unlink(missing_ok=True)
        if changed_path is not None:
            Path(changed_path).unlink(missing_ok=True)
    return completed.returncode, (completed.stderr or completed.stdout).strip()


def check_metadata(report: Report, changed: list[str], pr_body: str | None) -> None:
    """Metadata that only exists at PR creation time is reported as deferred."""
    if not any(path.startswith(PRODUCT_PREFIXES) for path in changed):
        report.check("metadata", "pass", "no product source changed")
        return
    if pr_body:
        try:
            safe_body = _sanitize_input_file(pr_body, _FLAG_PR_BODY, report.repo)
        except ValueError as exc:
            report.blocker("metadata", f"invalid --pr-body input: {exc}", suggestion="Pass a PR body file under the repository or the system temp directory.")
            report.check("metadata", "blocker", "invalid input")
            return
        try:
            text = safe_body.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if not re.search(r"\bFAR-\d+\b", text):
            report.advise("metadata", "the PR body carries no FAR-### ticket reference; the merge queue closes tickets by PR title", suggestion="Put the ticket id in the PR title (feat(FAR-xxx): ...).")
    report.defer(
        "metadata",
        "PR title must carry FAR-xxx and the PR needs a changelog: classification label",
        suggestion="Apply one changelog: label (fix/feature/breaking/none) and put FAR-xxx in the title when opening the PR; gh pr edit silently no-ops, so verify with gh api.",
    )
    report.check("metadata", "deferred", "PR title/label applied at creation")


def _resolve_github_repository(repo: Path, explicit: str | None) -> str | None:
    """Resolve an owner/name slug for the GitHub open-PR lookup."""
    if explicit is not None:
        matched = _GITHUB_SLUG_RE.fullmatch(explicit.strip())
        return matched.group(0) if matched else None
    matched = _GITHUB_SLUG_RE.fullmatch(os.environ.get("GITHUB_REPOSITORY", "").strip())
    if matched:
        return matched.group(0)
    remote = _run_git(repo, "remote", "get-url", "origin")
    if not remote:
        return None
    parsed = _GITHUB_REMOTE_RE.search(remote.strip())
    if parsed is None:
        return None
    matched = _GITHUB_SLUG_RE.fullmatch(f"{parsed.group('owner')}/{parsed.group('name')}")
    return matched.group(0) if matched else None


def _current_branch(repo: Path) -> str:
    branch = _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        return ""
    return branch


def check_pr_base_branch(repo: Path, pr_base: str, pr_head: str | None, pr_repository: str | None, report: Report) -> None:
    """Reject a PR base branch that is neither main nor an open PR head."""
    try:
        base = _sanitize_git_ref(pr_base, "--pr-base")
    except ValueError as exc:
        report.blocker(CHECK_PR_BASE, str(exc), suggestion=_PR_BASE_SUGGESTION)
        report.check(CHECK_PR_BASE, "blocker", "invalid PR base branch")
        return
    if base == DEFAULT_PR_BASE:
        report.check(CHECK_PR_BASE, "pass", f"PR base branch '{base}' is allowed")
        return
    slug = _resolve_github_repository(repo, pr_repository)
    if slug is None:
        detail = f"invalid --pr-repository {pr_repository!r}" if pr_repository else "no GitHub repository could be resolved (pass --pr-repository OWNER/NAME, set GITHUB_REPOSITORY, or use a github.com origin remote)"
        report.blocker(CHECK_PR_BASE, f"cannot verify non-main PR base branch {base!r}: {detail}", suggestion=_PR_BASE_SUGGESTION)
        report.check(CHECK_PR_BASE, "blocker", "GitHub repository unresolved")
        return
    checker = _load_script(repo, PR_BASE_CHECKER, "pr_ready_pr_base_guard")
    if checker is None:
        report.blocker(CHECK_PR_BASE, f"cannot verify non-main PR base branch {base!r}: scripts/{PR_BASE_CHECKER} is missing", suggestion=_PR_BASE_SUGGESTION)
        report.check(CHECK_PR_BASE, "blocker", "guard script missing")
        return
    head = pr_head if pr_head is not None else _current_branch(repo)
    try:
        verdict = checker.check_pr_base(base, repo=slug, head=head)
    except checker.PrBaseGuardError as exc:
        report.blocker(CHECK_PR_BASE, f"could not verify non-main PR base branch {base!r} against open pull requests: {exc}", suggestion=_PR_BASE_SUGGESTION)
        report.check(CHECK_PR_BASE, "blocker", "base verification failed")
        return
    if verdict.allowed:
        report.check(CHECK_PR_BASE, "pass", verdict.message)
        return
    report.blocker(CHECK_PR_BASE, verdict.message, suggestion=_PR_BASE_SUGGESTION)
    report.check(CHECK_PR_BASE, "blocker", verdict.message)


def check_generated_schema(report: Report, changed: list[str]) -> None:
    api_changed = [path for path in changed if path.startswith(API_SRC_PREFIX) and path.endswith(".py")]
    if not api_changed:
        report.check(_CHECK_GENERATED_SCHEMA, "pass", "no backend API source changed")
        return
    if SCHEMA_TS in changed:
        report.defer(_CHECK_GENERATED_SCHEMA, "schema.ts changed with the API; CI owns the authoritative freshness check")
        report.check(_CHECK_GENERATED_SCHEMA, "pass", "schema.ts changed with the API")
        return
    report.advise(
        _CHECK_GENERATED_SCHEMA,
        "backend API source changed without frontend/src/lib/api/schema.ts; the schema-freshness job may fail",
        api_changed,
        "If the OpenAPI surface changed, regenerate schema.ts with pnpm dlx openapi-typescript@7.13.0 (never the worktree-broken wrapper).",
    )
    report.defer(_CHECK_GENERATED_SCHEMA, "schema freshness needs the generated diff; CI owns the authoritative check")
    report.check(_CHECK_GENERATED_SCHEMA, "advice", "verify generated schema")


class _LocaleParser:
    """Parser for the quoted-key object subset of a locale file."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.keys: set[str] = set()

    def _skip_spaces(self, index: int) -> int:
        while index < len(self.text) and self.text[index].isspace():
            index += 1
        return index

    def _skip_line_comment(self, index: int) -> int:
        newline = self.text.find("\n", index)
        return len(self.text) if newline == -1 else newline + 1

    def _skip_block_comment(self, index: int) -> int:
        end_comment = self.text.find("*/", index + 2)
        return len(self.text) if end_comment == -1 else end_comment + 2

    def skip_ws(self, index: int) -> int:
        while True:
            index = self._skip_spaces(index)
            if self.text.startswith("//", index):
                index = self._skip_line_comment(index)
                continue
            if self.text.startswith("/*", index):
                index = self._skip_block_comment(index)
                continue
            return index

    def parse_string(self, index: int) -> tuple[str, int] | None:
        quote = self.text[index]
        index += 1
        chars: list[str] = []
        while index < len(self.text):
            char = self.text[index]
            if char == "\\":
                index += 2
                continue
            if char == quote:
                return "".join(chars), index + 1
            chars.append(char)
            index += 1
        return None

    def skip_value(self, index: int) -> int | None:
        index = self.skip_ws(index)
        if index >= len(self.text):
            return None
        if self.text[index] in {'"', "'", "`"}:
            parsed = self.parse_string(index)
            return None if parsed is None else self.skip_ws(parsed[1])
        return self._skip_unquoted_value(index)

    def _skip_unquoted_value(self, index: int) -> int | None:
        depth = 0
        while index < len(self.text):
            char = self.text[index]
            if char in "{[(":
                depth += 1
            elif char in "}])":
                if depth == 0:
                    return index
                depth -= 1
            elif char == "," and depth == 0:
                return index
            index += 1
        return None

    def _parse_member(self, index: int, prefix: str) -> int | None:
        if self.text.startswith("...", index):
            next_index = self.skip_value(index + 3)
            return None if next_index is None else self.skip_ws(next_index)
        if self.text[index] not in {'"', "'"}:
            return None
        parsed = self.parse_string(index)
        if parsed is None:
            return None
        key, index = parsed
        index = self.skip_ws(index)
        if index >= len(self.text) or self.text[index] != ":":
            return None
        index = self.skip_ws(index + 1)
        full = f"{prefix}.{key}" if prefix else key
        if index < len(self.text) and self.text[index] == "{":
            return self.parse_object(index, full)
        self.keys.add(full)
        return self.skip_value(index)

    def _skip_separator(self, index: int) -> int:
        index = self.skip_ws(index)
        if index < len(self.text) and self.text[index] == ",":
            return index + 1
        return index

    def parse_object(self, index: int, prefix: str) -> int | None:
        index = self.skip_ws(index)
        if index >= len(self.text) or self.text[index] != "{":
            return None
        index += 1
        while True:
            index = self.skip_ws(index)
            if index >= len(self.text):
                return None
            if self.text[index] == "}":
                return index + 1
            next_index = self._parse_member(index, prefix)
            if next_index is None:
                return None
            index = self._skip_separator(next_index)
            if index < len(self.text) and self.text[index] == "}":
                return index + 1


def _parse_locale_keys(text: str) -> set[str] | None:
    """Parse the quoted-key object subset of a locale file into dotted keys."""
    parser = _LocaleParser(text)
    start = text.find("{")
    if start == -1:
        return None
    end = parser.parse_object(start, "")
    if end is None:
        return None
    return parser.keys


def _report_missing_locale(changed: list[str], frontend_sources: list[str], report: Report) -> None:
    if frontend_sources or LOCALE_FILE in changed:
        report.blocker("locale", f"{LOCALE_FILE} is missing; literal i18n keys cannot resolve", [LOCALE_FILE], "Restore frontend/src/locales/en-US.js or fix the locale filename.")
        report.check("locale", "blocker", "locale file missing")
    else:
        report.check("locale", "pass", "no locale file")


def _missing_source_keys(text: str, locale_keys: set[str]) -> list[str]:
    missing: list[str] = []
    for key in sorted(set(_I18N_CALL_RE.findall(text))):
        if "." not in key or key.endswith((".", "_")):
            continue
        if key not in locale_keys:
            missing.append(key)
    return missing


def _missing_locale_keys(repo: Path, frontend_sources: list[str], locale_keys: set[str]) -> dict[str, list[str]]:
    missing: dict[str, list[str]] = {}
    for rel in frontend_sources:
        text = _save_text(repo, rel)
        if text is None:
            continue
        keys = _missing_source_keys(text, locale_keys)
        if keys:
            missing[rel] = keys
    return missing


def check_locales(repo: Path, changed: list[str], report: Report) -> None:
    """Verify literal $t() keys exist and a changed locale file parses."""
    frontend_sources = [path for path in changed if path.startswith(FRONTEND_SRC_PREFIX) and path.endswith((".vue", ".ts", ".js")) and path != LOCALE_FILE]
    locale_text = _save_text(repo, LOCALE_FILE)
    if locale_text is None:
        _report_missing_locale(changed, frontend_sources, report)
        return
    locale_keys = _parse_locale_keys(locale_text)
    if locale_keys is None:
        report.blocker("locale", f"{LOCALE_FILE} could not be parsed as a keyed object", [LOCALE_FILE], "Fix the locale syntax; the i18n loader will fail at build time.")
        report.check("locale", "blocker", "locale parse failed")
        return
    if LOCALE_FILE in changed:
        report.check("locale", "pass", "locale file parses")
    missing = _missing_locale_keys(repo, frontend_sources, locale_keys)
    if missing:
        for rel, keys in sorted(missing.items()):
            report.blocker(
                "locale",
                f"{rel} uses i18n keys that do not resolve in {LOCALE_FILE}: {', '.join(keys)}",
                [rel, LOCALE_FILE],
                "Add the keys under the correct namespace in en-US.js (and any other shipped locale files).",
            )
        report.check("locale", "blocker", "missing i18n keys")
    else:
        report.check("locale", "pass", "literal i18n keys resolve")


def _is_owned_pages_assignment(node: ast.AST) -> bool:
    if not isinstance(node, ast.Assign) or len(node.targets) != 1:
        return False
    target = node.targets[0]
    return isinstance(target, ast.Name) and target.id == "OWNED_PAGES"


def _owned_views(views: object) -> list[str] | None:
    if isinstance(views, str):
        return [views]
    if isinstance(views, (tuple, list)):
        return [str(item) for item in views]
    return None


def _owned_pages_from_tree(tree: ast.Module) -> dict[str, list[str]] | None:
    candidate = next((node for node in tree.body if isinstance(node, ast.Assign) and _is_owned_pages_assignment(node)), None)
    if candidate is None:
        return None
    try:
        value = ast.literal_eval(candidate.value)
    except (ValueError, SyntaxError):
        return None
    if not isinstance(value, dict):
        return None
    owned: dict[str, list[str]] = {}
    for route, views in value.items():
        normalized = _owned_views(views)
        if normalized is not None:
            owned[str(route)] = normalized
    return owned


def _owned_pages(repo: Path) -> dict[str, list[str]] | None:
    """Load the architecture gate's route -> owning-view map from its AST.

    Reading the literal ``OWNED_PAGES`` mapping keeps this check route-scoped
    against the same ownership table the product-map architecture test enforces,
    without importing the test module (which needs pytest/yaml at import time).
    """
    text = _save_text(repo, OWNED_PAGES_TEST)
    if text is None:
        return None
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    return _owned_pages_from_tree(tree)


def _manifest_elements(manifest: str, report: Report) -> dict[str, set[str]] | None:
    """Load route -> documented testids from the manifest's elements mapping."""
    try:
        import yaml
    except ImportError:
        report.defer("testids", "PyYAML is unavailable; route-scoped testid check deferred to CI")
        return None
    try:
        parsed = yaml.safe_load(manifest)
    except yaml.YAMLError:
        report.blocker("testids", f"{MANIFEST} is not valid YAML; elements cannot be read", [MANIFEST])
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("elements"), dict):
        report.blocker("testids", f"{MANIFEST} has no elements mapping; static testids cannot be verified", [MANIFEST])
        return None
    documented: dict[str, set[str]] = {}
    for route, items in parsed["elements"].items():
        if not isinstance(items, list):
            continue
        ids = {str(item["testid"]) for item in items if isinstance(item, dict) and item.get("testid")}
        documented[str(route)] = ids
    return documented


def _changed_vue_sources(changed: list[str]) -> list[str]:
    return [path for path in changed if path.startswith(("frontend/src/views/", "frontend/src/components/")) and path.endswith(".vue")]


def _new_testids_for_file(repo: Path, rel: str, merge_base: str | None) -> set[str] | None:
    scanner = _load_script(repo, "testid_scanner.py", "pr_ready_testid_scanner")
    text = _save_text(repo, rel)
    if scanner is None or text is None:
        return None
    testids: set[str] = set(scanner.static_testids_in_text(text))
    if merge_base is not None:
        base_text = _run_git(repo, "show", f"{merge_base}:{rel}", strip=False)
        if base_text is not None:
            testids -= set(scanner.static_testids_in_text(base_text))
    return testids


def _missing_route_testids(repo: Path, rel: str, owned_pages: dict[str, list[str]], elements: dict[str, set[str]], merge_base: str | None) -> list[tuple[str, list[str]]]:
    testids = _new_testids_for_file(repo, rel, merge_base)
    if not testids:
        return []
    missing_by_route: list[tuple[str, list[str]]] = []
    for route, owned in owned_pages.items():
        if rel not in owned:
            continue
        missing = sorted(testids - elements.get(route, set()))
        if missing:
            missing_by_route.append((route, missing))
    return missing_by_route


def _report_missing_testids(repo: Path, targets: list[str], owned_pages: dict[str, list[str]], elements: dict[str, set[str]], merge_base: str | None, report: Report) -> bool:
    found_blocker = False
    for rel in targets:
        for route, missing in _missing_route_testids(repo, rel, owned_pages, elements, merge_base):
            found_blocker = True
            report.blocker(
                "testids",
                f"{rel} ships static testids missing from the product map elements for route {route}: {', '.join(missing)}",
                [rel, MANIFEST],
                f"Register each testid under elements[{route!r}] in frontend/src/manifest.yaml (backend/tests/architecture/test_product_map_consistency.py enforces this).",
            )
    return found_blocker


def check_testids(repo: Path, changed: list[str], report: Report, merge_base: str | None = None) -> None:
    """Check static testids from changed views/owned components per route.

    Only testids newly present relative to *merge_base* are required in the
    route's elements inventory: pre-existing prop-form testids that the
    architecture reverse gate does not require must not block an incidental
    edit to the owning view.
    """
    vue_sources = _changed_vue_sources(changed)
    if not vue_sources:
        report.check("testids", "pass", "no changed frontend view or component")
        return
    if _load_script(repo, "testid_scanner.py", "pr_ready_testid_scanner") is None:
        report.defer("testids", "scripts/testid_scanner.py could not be loaded; route-scoped testid check deferred", vue_sources)
        report.check("testids", "deferred", "scanner unavailable")
        return
    owned_pages = _owned_pages(repo)
    if owned_pages is None:
        report.defer("testids", f"{OWNED_PAGES_TEST} OWNED_PAGES could not be read; route-scoped testid check deferred", vue_sources)
        report.check("testids", "deferred", "OWNED_PAGES unavailable")
        return
    owned_views = {view for owned in owned_pages.values() for view in owned}
    targets = [rel for rel in vue_sources if rel in owned_views]
    unowned = [rel for rel in vue_sources if rel not in owned_views]
    if unowned:
        report.defer("testids", "changed views/components are not mapped owning views in OWNED_PAGES; route-scoped testid check skipped", unowned)
    if not targets:
        report.check("testids", "deferred", "no mapped owning view changed")
        return
    manifest = _save_text(repo, MANIFEST)
    if manifest is None:
        report.blocker("testids", f"{MANIFEST} could not be read; static testids cannot be registered", targets)
        report.check("testids", "blocker", "manifest missing")
        return
    elements = _manifest_elements(manifest, report)
    if elements is None:
        report.check("testids", "deferred" if not report.blockers else "blocker", "manifest elements unavailable")
        return
    if _report_missing_testids(repo, targets, owned_pages, elements, merge_base, report):
        report.check("testids", "blocker", "unregistered route testids")
        return
    report.check("testids", "pass", "static testids registered on their routes")


def _load_existing_migrations(repo: Path) -> dict[str, dict[str, Any]]:
    versions = repo / MIGRATIONS_PREFIX
    existing: dict[str, dict[str, Any]] = {}
    if not versions.is_dir():
        return existing
    for path in sorted(versions.glob("*.py")):
        rel = path.relative_to(repo).as_posix()
        info = _migration_info(path.read_text(encoding="utf-8", errors="replace"), path.name)
        if info is not None:
            existing[rel] = info
    return existing


def _changed_migrations(repo: Path, migrating: list[str], report: Report) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    changed_infos: dict[str, dict[str, Any]] = {}
    problems: list[tuple[str, str]] = []
    for rel in migrating:
        text = _save_text(repo, rel)
        if text is None:
            problems.append((rel, "could not be read"))
            continue
        info = _migration_info(text, Path(rel).name)
        if info is None:
            report.defer("migration", f"{rel} could not be parsed; run scripts/run_check_migration_heads.py", [rel])
            continue
        changed_infos[rel] = info
    return changed_infos, problems


def _colliding_migrations(existing: dict[str, dict[str, Any]], changed_infos: dict[str, dict[str, Any]], rel: str, matches: Callable[[dict[str, Any]], bool]) -> list[str]:
    others = [other for other, info in existing.items() if other != rel and matches(info)]
    others.extend(other for other, info in changed_infos.items() if other != rel and matches(info))
    return others


def _chain_messages(rel: str, info: dict[str, Any], existing: dict[str, dict[str, Any]], changed_infos: dict[str, dict[str, Any]], known_revisions: set[str]) -> list[str]:
    """Chain-integrity checks not covered by run_check_migration_heads.py."""
    messages: list[str] = []
    roots = _colliding_migrations(existing, changed_infos, rel, lambda other: other["parent"] is None)
    if info["parents"] == (None,) and roots:
        messages.append(f"creates a second migration root; the existing root is {roots[0]}")
    messages.extend(f"down_revision {parent!r} does not exist" for parent in info["parents"] if parent is not None and parent not in known_revisions)
    return messages


def _migration_graph_messages(changed_infos: dict[str, dict[str, Any]], existing: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Head-uniqueness and cycle checks on the migration graph.

    Collision (duplicate prefix/revision/down_revision), second-root and
    dangling-parent rules stay delegated to ``run_check_migration_heads.py`` and
    ``_chain_messages``; this adds the single-head and cycle invariants the
    changed migration must not break.
    """
    messages: dict[str, list[str]] = {rel: [] for rel in changed_infos}
    parents_by_revision: dict[str, tuple[str, ...]] = {}
    for source in (existing, changed_infos):
        for info in source.values():
            parents_by_revision[info["revision"]] = tuple(parent for parent in info["parents"] if parent is not None)
    revisions = set(parents_by_revision)
    all_parents = {parent for parents in parents_by_revision.values() for parent in parents}
    heads = sorted(revisions - all_parents)
    if len(heads) > 1:
        changed_heads = sorted(rel for rel, info in changed_infos.items() if info["revision"] in heads)
        for rel in changed_heads:
            messages[rel].append(f"leaves {len(heads)} migration heads ({', '.join(heads)}); the graph must have a single head")
    for rel, info in sorted(changed_infos.items()):
        cycle = _revision_cycle(info["revision"], parents_by_revision)
        if cycle is not None:
            messages[rel].append("migration chain contains a cycle: " + " -> ".join(cycle))
    return messages


def _revision_cycle(start: str, parents_by_revision: dict[str, tuple[str, ...]]) -> list[str] | None:
    """Return one revision cycle reachable from *start*, or ``None``."""
    path = [start]
    on_path = {start}
    stack: list[tuple[str, Iterator[str]]] = [(start, iter(parents_by_revision.get(start, ())))]
    while stack:
        revision, parents = stack[-1]
        try:
            parent = next(parents)
        except StopIteration:
            stack.pop()
            on_path.discard(revision)
            path.pop()
            continue
        if parent not in parents_by_revision:
            continue
        if parent in on_path:
            return [*path[path.index(parent) :], parent]
        path.append(parent)
        on_path.add(parent)
        stack.append((parent, iter(parents_by_revision.get(parent, ()))))
    return None


def _module_available(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _migration_gate_dependencies_available() -> bool:
    return _module_available("alembic") and _module_available("sqlalchemy")


def _load_migration_gate(repo: Path) -> ModuleType | None:
    return _load_script(repo, "migration_gate.py", "pr_ready_migration_gate")


def _classify_changed_migrations(repo: Path, migrating: list[str], changed_infos: dict[str, dict[str, Any]], report: Report) -> None:
    """Classify changed migration bodies with the shipped expand-only gate."""
    candidates = [rel for rel in migrating if rel in changed_infos and changed_infos[rel].get("has_upgrade")]
    if not candidates:
        reason = "no changed migration defines upgrade() to classify"
        report.defer(_CHECK_MIGRATION_GATE, reason, migrating, reason=reason)
        report.check(_CHECK_MIGRATION_GATE, "deferred", reason, reason=reason)
        return
    if not _migration_gate_dependencies_available():
        reason = "backend dependencies (alembic/sqlalchemy) are unavailable in this interpreter"
        report.defer(
            _CHECK_MIGRATION_GATE,
            f"changed migration expand-only classification deferred: {reason}",
            candidates,
            "Run pr_ready under the backend environment (uv run --project backend) or let CI run scripts/migration_gate.py.",
            reason=reason,
        )
        report.check(_CHECK_MIGRATION_GATE, "deferred", "classifier dependencies unavailable", reason=reason)
        return
    classifier = _load_migration_gate(repo)
    if classifier is None:
        reason = "scripts/migration_gate.py could not be loaded"
        report.defer(_CHECK_MIGRATION_GATE, f"migration-gate classification deferred: {reason}", candidates, reason=reason)
        report.check(_CHECK_MIGRATION_GATE, "deferred", reason, reason=reason)
        return
    violations: list[tuple[str, str]] = []
    deferred: list[tuple[str, str]] = []
    for rel in candidates:
        path = repo / rel
        try:
            file_violations = classifier.classify_file(path)
        except Exception as exc:  # tool failure must defer, not fail silently
            reason = f"classifier failed for {rel}: {type(exc).__name__}: {exc}"
            deferred.append((rel, reason))
            continue
        violations.extend((rel, violation.render().strip()) for violation in file_violations)
    for rel, reason in deferred:
        report.defer(_CHECK_MIGRATION_GATE, reason, [rel], reason=reason)
    if violations:
        for rel, rendered in violations:
            report.blocker(
                _CHECK_MIGRATION_GATE,
                f"{rel}: {rendered}",
                [rel],
                "Keep changed migrations expand-only (additive only); contraction belongs behind a declared upgrade stop. Run scripts/migration_gate.py for the full verdict.",
            )
        detail = f"{len(violations)} expand-only violation(s)"
        if deferred:
            detail += f"; {len(deferred)} migration(s) deferred"
        report.check(_CHECK_MIGRATION_GATE, "blocker", detail)
        return
    if deferred:
        report.check(_CHECK_MIGRATION_GATE, "deferred", f"{len(deferred)} changed migration(s) deferred", reason=deferred[0][1])
        return
    report.check(_CHECK_MIGRATION_GATE, "pass", f"{len(candidates)} changed migration(s) are expand-only")


def check_migration(repo: Path, changed: list[str], report: Report) -> None:
    """Detect migration collisions, chain breaks, heads and contraction.

    Collision detection delegates to ``scripts/run_check_migration_heads.py`` so
    the pre-commit gate and pr-ready apply the same rules, including its
    intentional-fork exemption for merge-parent revisions.  Expand-only
    classification delegates to the shipped ``farna.migration_gate`` core via
    ``scripts/migration_gate.py``; it never runs a test suite.
    """
    migrating = [path for path in changed if path.startswith(MIGRATIONS_PREFIX) and path.endswith(".py")]
    if not migrating:
        report.check("migration", "pass", "no migration changed")
        report.check(_CHECK_MIGRATION_GATE, "pass", "no migration changed")
        return
    checker = _load_script(repo, "run_check_migration_heads.py", "pr_ready_migration_heads")
    existing = _load_existing_migrations(repo)
    changed_infos, problems = _changed_migrations(repo, migrating, report)
    known_revisions = {info["revision"] for info in existing.values()} | {info["revision"] for info in changed_infos.values()}
    for rel, info in changed_infos.items():
        problems.extend((rel, message) for message in _chain_messages(rel, info, existing, changed_infos, known_revisions))
    for rel, messages in _migration_graph_messages(changed_infos, existing).items():
        problems.extend((rel, message) for message in messages)
    if checker is None:
        reason = "scripts/run_check_migration_heads.py could not be loaded"
        report.defer("migration", f"migration collision check deferred: {reason}", migrating, reason=reason)
        report.check("migration", "deferred", "checker unavailable", reason=reason)
    else:
        changed_names = [Path(path).name for path in migrating]
        for name, message in checker.collision_problems(repo / MIGRATIONS_PREFIX, changed_names):
            problems.append((f"{MIGRATIONS_PREFIX}{name}", message))
    if problems:
        for rel, problem in problems:
            report.blocker("migration", f"{rel}: {problem}", [rel], "Renumber the migration to the next free prefix and point down_revision at the current head; run scripts/run_check_migration_heads.py.")
        report.check("migration", "blocker", "migration collision or chain break")
    elif checker is not None:
        report.check("migration", "pass", "no migration collision, chain break or extra head")
    _classify_changed_migrations(repo, migrating, changed_infos, report)


def _assigned_migration_field(node: ast.stmt) -> tuple[str | None, ast.expr | None]:
    if isinstance(node, ast.Assign):
        target: ast.expr | None = node.targets[0] if len(node.targets) == 1 else None
        value: ast.expr | None = node.value
    elif isinstance(node, ast.AnnAssign):
        target = node.target
        value = node.value
    else:
        return None, None
    return (target.id if isinstance(target, ast.Name) else None), value


def _migration_values(tree: ast.Module) -> dict[str, Any] | None:
    values: dict[str, Any] = {}
    for node in tree.body:
        name, value = _assigned_migration_field(node)
        if name not in {"revision", "down_revision"} or value is None:
            continue
        try:
            values[name] = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return None
    return values


def _down_revision_parents(down: Any) -> tuple[tuple[str | None, ...], str | None] | None:
    if down is None:
        return (None,), None
    if isinstance(down, str):
        return (down,), down
    if isinstance(down, tuple) and all(isinstance(item, str) for item in down):
        return down, down[0] if len(down) == 1 else None
    return None


def _migration_info(text: str, name: str) -> dict[str, Any] | None:
    """Return revision/prefix/parents for a migration, or ``None`` if unreadable."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    values = _migration_values(tree)
    if values is None:
        return None
    revision = values.get("revision")
    if not isinstance(revision, str) or not revision:
        return None
    parsed = _down_revision_parents(values.get("down_revision"))
    if parsed is None:
        return None
    parents, parent = parsed
    prefix_match = re.match(r"^(\d{4})_", name)
    has_upgrade = any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "upgrade" for node in ast.walk(tree))
    return {
        "revision": revision,
        "parent": parent,
        "parents": parents,
        "prefix": prefix_match.group(1) if prefix_match else None,
        "has_upgrade": has_upgrade,
    }


def _default_working_directory(defaults: object) -> str | None:
    if not isinstance(defaults, dict):
        return ""
    run = defaults.get("run")
    if not isinstance(run, dict):
        return ""
    value = run.get(_WORKFLOW_WORKING_DIRECTORY)
    if not isinstance(value, str) or not value.strip():
        return ""
    normalized = value.strip().replace("\\", "/")
    if normalized in {"${{ github.workspace }}", "${{github.workspace}}"}:
        return ""
    return None if "${{" in normalized else normalized


def _step_working_directory(step: dict[str, Any], job_cwd: str | None) -> str | None:
    value = step.get(_WORKFLOW_WORKING_DIRECTORY)
    if isinstance(value, str) and value.strip():
        return _default_working_directory({"run": {_WORKFLOW_WORKING_DIRECTORY: value}})
    return job_cwd


def _is_script_reference(token: str) -> bool:
    """Return whether a path token references a repo script by boundary and suffix."""
    rest = token
    while rest.startswith(_SCRIPT_RELATIVE_PREFIXES):
        rest = rest[rest.index("/") + 1 :]
    prefix = next((candidate for candidate in _SCRIPT_ROOT_PREFIXES if rest.startswith(candidate)), None)
    if prefix is None:
        return False
    parts = rest[len(prefix) :].split(".")
    return len(parts) >= 2 and parts[-1] in _SCRIPT_SUFFIXES and all(parts[:-1])


def _script_candidates(run: str, working_directory: str | None) -> list[str]:
    """Return anchored script reference tokens from non-comment run lines."""
    if working_directory is None:
        return []
    tokens: list[str] = []
    for line in run.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for token in _SCRIPT_TOKEN_RE.findall(line):
            if _is_script_reference(token) and token not in tokens:
                tokens.append(token)
    return tokens


def _script_reference_exists(repo: Path, token: str, working_directory: str) -> bool:
    normalized = posixpath.normpath(posixpath.join(working_directory, token) if working_directory else token)
    if normalized in {"..", "."} or normalized.startswith("../"):
        return True
    return (repo / normalized).is_file()


def _uses_problems(repo: Path, label: str, uses: object) -> list[str]:
    """Validate an action/workflow ``uses`` reference shape and local path."""
    if not isinstance(uses, str) or not uses.strip():
        return [f"{label} has an invalid uses reference"]
    value = uses.strip()
    if "${{" in value:
        return []
    if value.startswith(("./", "../")):
        normalized = posixpath.normpath(value)
        if normalized in {"..", "."} or normalized.startswith("../"):
            return [f"{label} references a local action/workflow outside the repository: {value}"]
        if not (repo / normalized).exists():
            return [f"{label} references missing local action/workflow {value}"]
        return []
    if "@" not in value or value.startswith("@") or value.endswith("@"):
        return [f"{label} uses reference {value!r} must be owner/repo@ref or a local ./ path"]
    return []


def _step_problems(repo: Path, job_id: str, step: object, job_cwd: str | None = "") -> list[str]:
    if not isinstance(step, dict):
        return [f"job {job_id!r} has a non-mapping step"]
    problems: list[str] = []
    if "uses" not in step and "run" not in step:
        problems.append(f"job {job_id!r} has a step with neither uses nor run")
    if "uses" in step and "run" in step:
        problems.append(f"job {job_id!r} has a step with both uses and run")
    if "uses" in step:
        problems.extend(_uses_problems(repo, f"job {job_id!r} step", step.get("uses")))
    working_directory = _step_working_directory(step, job_cwd)
    run = str(step.get("run", ""))
    tokens = _script_candidates(run, working_directory)
    problems.extend(f"step references missing script {token}" for token in tokens if not _script_reference_exists(repo, token, working_directory or ""))
    return problems


def _job_problems(repo: Path, job_id: str, job: object, workflow_cwd: str | None = "") -> list[str]:
    if not isinstance(job, dict):
        return [f"job {job_id!r} is not a mapping"]
    problems: list[str] = []
    if "runs-on" not in job and "uses" not in job:
        problems.append(f"job {job_id!r} has neither runs-on nor uses")
    if "uses" in job:
        problems.extend(_uses_problems(repo, f"job {job_id!r}", job.get("uses")))
        return problems
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append(f"job {job_id!r} has no steps")
        return problems
    job_default = _default_working_directory(job.get("defaults"))
    job_cwd = workflow_cwd if job_default == "" else job_default
    for step in steps:
        problems.extend(_step_problems(repo, job_id, step, job_cwd))
    return problems


def _parsed_workflow_problems(repo: Path, parsed: object) -> list[str]:
    if not isinstance(parsed, dict):
        return ["workflow must be a mapping"]
    jobs = parsed.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return ["workflow has no jobs"]
    workflow_cwd = _default_working_directory(parsed.get("defaults"))
    problems: list[str] = []
    for job_id, job in jobs.items():
        problems.extend(_job_problems(repo, job_id, job, workflow_cwd))
    return problems


def _workflow_file_problems(repo: Path, rel: str, yaml_module: ModuleType) -> list[str]:
    text = _save_text(repo, rel)
    if text is None:
        return ["could not be read"]
    try:
        parsed = yaml_module.safe_load(text)
    except yaml_module.YAMLError as exc:
        return [f"invalid YAML: {exc.__class__.__name__}"]
    return _parsed_workflow_problems(repo, parsed)


def check_workflow_contracts(repo: Path, changed: list[str], report: Report) -> None:
    """Check changed workflows parse and reference scripts that exist."""
    workflows = [path for path in changed if path.startswith(WORKFLOWS_PREFIX) and path.endswith(YAML_SUFFIXES)]
    if not workflows:
        report.check("workflow", "pass", "no workflow changed")
        return
    try:
        import yaml
    except ImportError:
        reason = "PyYAML is unavailable in this interpreter"
        report.defer("workflow", f"workflow contract checks deferred: {reason}", workflows, reason=reason)
        report.check("workflow", "deferred", "yaml unavailable", reason=reason)
        return
    problems: list[tuple[str, str]] = []
    for rel in workflows:
        problems.extend((rel, problem) for problem in _workflow_file_problems(repo, rel, yaml))
    if problems:
        for rel, problem in problems:
            report.blocker("workflow", f"{rel}: {problem}", [rel], "Keep needs:, step order, dispatch inputs and CI commands in parity with the workflow contract.")
        report.check("workflow", "blocker", "workflow contract violation")
        return
    report.check("workflow", "pass", "workflow parses, references local actions/scripts that exist")


_STATIC_TOOL_DEPENDENCY_MARKERS = (
    "ModuleNotFoundError",
    "No module named",
    "ImportError:",
    "command not found",
    "is not recognized as an internal or external command",
    "cannot import name",
)
_STATIC_TOOL_USAGE_MARKERS = (
    "unrecognized arguments",
    "no such option",
    "unrecognized option",
)


def _static_tool_dependency_missing(output: str) -> bool:
    return any(marker in output for marker in _STATIC_TOOL_DEPENDENCY_MARKERS)


def _static_tool_usage_error_detail(code: int, output: str) -> str | None:
    if code != 4:
        return None
    lowered_lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in lowered_lines:
        if any(marker in line.lower() for marker in _STATIC_TOOL_USAGE_MARKERS):
            return line
    return None


def _last_output_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _run_static_command(repo: Path, command: list[str], *, timeout: int, cwd: Path | None = None, env: dict[str, str] | None = None) -> tuple[int | None, str]:
    """Run one bounded local static command; return ``(exit_code, output)``.

    ``None`` means the command could not complete (timeout or spawn failure).
    The command runs in its own process group so a timeout kills any child
    processes it spawned instead of leaving them alive. No shell is used.
    """
    try:
        code, stdout, stderr = _run_process_group(
            command,
            cwd=cwd or repo,
            env=env if env is not None else dict(os.environ),
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run: {exc}"
    if code == 124:
        return None, f"timed out after {timeout}s"
    output = "\n".join(part for part in ((stderr or "").strip(), (stdout or "").strip()) if part).strip()
    return code, output


def _run_repo_script(repo: Path, rel_script: str, args: list[str], *, timeout: int, cwd: Path | None = None) -> tuple[str, str]:
    """Run a repo static script and classify the outcome without false passes."""
    script = repo / rel_script
    if not script.is_file():
        return "deferred", f"{rel_script} is unavailable in this repository"
    try:
        safe_script = _sanitize_argv_path(script, rel_script)
    except ValueError as exc:
        return "deferred", str(exc)
    code, output = _run_static_command(repo, [sys.executable, safe_script, *args], timeout=timeout, cwd=cwd)
    if code is None:
        return "deferred", output
    if code == 0:
        return "pass", _last_output_line(output) or "clean"
    if _static_tool_dependency_missing(output):
        dependency_line = next(
            (line.strip() for line in output.splitlines() if any(marker in line for marker in _STATIC_TOOL_DEPENDENCY_MARKERS)),
            "",
        )
        return "deferred", dependency_line or _last_output_line(output) or f"exit {code}"
    usage_detail = _static_tool_usage_error_detail(code, output)
    if usage_detail is not None:
        return "deferred", usage_detail
    return "blocker", output[-4000:] if output else f"exit {code}"


def check_ratchet_baselines(repo: Path, base: str, report: Report) -> None:
    """Run the real shrink-only ratchet guard against the selected base."""
    try:
        safe_base = _sanitize_git_ref(base)
    except ValueError as exc:
        report.defer(_CHECK_RATCHET_BASELINES, f"ratchet guard not run: {exc}", reason=str(exc))
        report.check(_CHECK_RATCHET_BASELINES, "deferred", str(exc), reason=str(exc))
        return
    status, detail = _run_repo_script(repo, "scripts/run_check_ratchet_baseline.py", [_FLAG_BASE, safe_base], timeout=DEFAULT_STATIC_TOOL_TIMEOUT)
    if status == "pass":
        report.check(_CHECK_RATCHET_BASELINES, "pass", f"no ratchet loosened against {safe_base}")
        return
    if status == "deferred":
        report.defer(
            _CHECK_RATCHET_BASELINES,
            f"ratchet baseline guard not run locally: {detail}",
            reason=detail,
            suggestion="Run python scripts/run_check_ratchet_baseline.py --base <base> under the backend environment or let CI's workflow-contract job run it.",
        )
        report.check(_CHECK_RATCHET_BASELINES, "deferred", detail, reason=detail)
        return
    excerpt = _ratchet_failure_excerpt(detail)
    report.blocker(
        _CHECK_RATCHET_BASELINES,
        f"the real ratchet guard reports a loosening against {safe_base}: {excerpt}",
        suggestion="A shrink-only ratchet may only tighten. Fix the drift or get a human decision; run python scripts/run_check_ratchet_baseline.py --base <base> for details.",
    )
    report.check(_CHECK_RATCHET_BASELINES, "blocker", f"ratchet loosened against {safe_base}")


def _ratchet_failure_excerpt(output: str) -> str:
    """Keep only the actionable failure lines from the ratchet guard output."""
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    start = next((index for index, line in enumerate(lines) if "LOOSENED against" in line or "FAILED CLOSED" in line), None)
    selected = lines[start:] if start is not None else lines
    filtered = [line for line in selected if "ratchet-baseline guard: OK" not in line and "ratchet-baseline guard: WARNING" not in line and not line.lstrip().startswith("A shrink-only ratchet may only")]
    return "\n".join(filtered[:20]) or _last_output_line(output)


def _record_static_script_result(report: Report, name: str, rel_script: str, status: str, detail: str, target_files: list[str], suggestion: str) -> None:
    if status == "blocker":
        report.check(name, "blocker", _last_output_line(detail) or "blocker")
        report.blocker(name, f"{rel_script} reported a blocker: {detail}", target_files, suggestion)
        return
    report.check(name, status, detail, reason=detail if status == "deferred" else None)
    if status == "deferred":
        report.defer(name, f"{name} static check deferred: {detail}", target_files, suggestion, reason=detail)


def _frontend_graph_sources(repo: Path, changed: list[str]) -> list[str]:
    return [path for path in changed if path.startswith(FRONTEND_SRC_PREFIX) and path.endswith(_FRONTEND_SOURCE_SUFFIXES) and not _is_vitest_spec(path) and _is_safe_repo_relative(path) and not path.startswith("-") and (repo / path).is_file()]


def _changed_workflows(changed: list[str]) -> list[str]:
    return [path for path in changed if path.startswith(WORKFLOWS_PREFIX) and path.endswith(YAML_SUFFIXES)]


def _run_contract_check(
    repo: Path,
    report: Report,
    *,
    name: str,
    script: str,
    triggered: bool,
    target_files: list[str],
    suggestion: str,
    skipped_reason: str,
    args: list[str] | None = None,
    cwd: Path | None = None,
) -> None:
    if not triggered:
        report.check(name, "skipped", skipped_reason, reason=skipped_reason)
        return
    status, detail = _run_repo_script(repo, script, list(args or []), timeout=DEFAULT_STATIC_TOOL_TIMEOUT, cwd=cwd)
    _record_static_script_result(report, name, script, status, detail, target_files, suggestion)


def _check_nav_contracts(repo: Path, changed: list[str], report: Report, skipped_reason: str) -> None:
    _run_contract_check(
        repo,
        report,
        name="nav-config",
        script="scripts/run_validate_nav_config.py",
        triggered=any(path in {MANIFEST, NAV_TS} for path in changed),
        target_files=[MANIFEST, NAV_TS],
        suggestion="Run python scripts/run_validate_nav_config.py and fix the manifest/navigation structure.",
        skipped_reason=skipped_reason,
    )
    _run_contract_check(
        repo,
        report,
        name="translations",
        script="scripts/run_validate_translations.py",
        triggered=any(path in {MANIFEST, NAV_TS, LOCALE_FILE} for path in changed),
        target_files=[MANIFEST, NAV_TS, LOCALE_FILE],
        suggestion="Run python scripts/run_validate_translations.py and restore the sidebar nav locale keys.",
        skipped_reason=skipped_reason,
    )


def _check_architecture_source_contracts(repo: Path, changed: list[str], report: Report, skipped_reason: str) -> None:
    frontend_sources = _frontend_graph_sources(repo, changed)
    _run_contract_check(
        repo,
        report,
        name="graph-schema",
        script="scripts/run_validate_graph_schema.py",
        triggered=bool(frontend_sources),
        target_files=frontend_sources,
        args=["--", *frontend_sources],
        suggestion="Run python scripts/run_validate_graph_schema.py <changed frontend files> and use the canonical graph schema helper.",
        skipped_reason=skipped_reason,
    )
    workflows = _changed_workflows(changed)
    _run_contract_check(
        repo,
        report,
        name="workflow-ascii",
        script="scripts/run_check_c1_chars.py",
        triggered=bool(workflows),
        target_files=workflows,
        suggestion="Run python scripts/run_check_c1_chars.py and remove the BOM/C1/non-ASCII workflow character.",
        skipped_reason=skipped_reason,
    )
    production = [path for path in changed if path.startswith(PRODUCT_PREFIXES)]
    _run_contract_check(
        repo,
        report,
        name="ticket-id-comments",
        script="scripts/run_check_ticket_id_comments.py",
        triggered=bool(production),
        target_files=production,
        suggestion="Remove the new bracketed ticket id from production comments/docstrings (the ratchet only shrinks).",
        skipped_reason=skipped_reason,
    )
    semgrep_rules = [path for path in changed if path.startswith(".semgrep/") and path.endswith(YAML_SUFFIXES)]
    _run_contract_check(
        repo,
        report,
        name="semgrep-rules",
        script="scripts/run_validate_semgrep_rules.py",
        triggered=bool(semgrep_rules),
        target_files=semgrep_rules,
        suggestion="Run python scripts/run_validate_semgrep_rules.py and fix the rule-file shape (no BOM, top-level rules:).",
        skipped_reason=skipped_reason,
    )
    e2e_targets = [path for path in changed if path.startswith((E2E_TESTS_PREFIX, API_SRC_PREFIX))]
    e2e_trigger_files = frozenset({E2E_ROUTE_METHODS_SCRIPT, f"{WORKFLOWS_PREFIX}ci.yml"})
    e2e_trigger = bool(e2e_targets) or any(path in e2e_trigger_files for path in changed)
    _run_contract_check(
        repo,
        report,
        name="e2e-route-methods",
        script=E2E_ROUTE_METHODS_SCRIPT,
        triggered=e2e_trigger,
        target_files=e2e_targets,
        suggestion=f"Run python {E2E_ROUTE_METHODS_SCRIPT} from backend/ and align the E2E methods with the live API routes.",
        skipped_reason=skipped_reason,
        cwd=repo / "backend",
    )


def check_architecture_contracts(repo: Path, changed: list[str], report: Report) -> None:
    """Run cheap existing architecture-contract scripts keyed to changed files."""
    skipped_reason = "not applicable to the changed files"
    _check_nav_contracts(repo, changed, report, skipped_reason)
    _check_architecture_source_contracts(repo, changed, report, skipped_reason)


def _scanner_changed_test_files(repo: Path, base: str) -> set[str]:
    """Mirror the A/C/M/R test-file collection the scanner performs."""
    files: set[str] = set()
    for diff_args in (
        ("diff", _FLAG_NAME_ONLY, "--diff-filter=ACMR", f"{base}...HEAD"),
        ("diff", _FLAG_NAME_ONLY, "--diff-filter=ACMR", "HEAD"),
    ):
        output = _run_git(repo, *diff_args)
        if output:
            files.update(path for path in output.splitlines() if path.startswith(BACKEND_TESTS_PREFIX) and path.endswith(".py"))
    return files


def _classify_test_style_targets(repo: Path, test_files: list[str]) -> tuple[list[str], list[str]]:
    tracked = [path for path in test_files if _run_git(repo, "ls-files", "--error-unmatch", "--", path) is not None]
    existing_tracked = [path for path in tracked if (repo / path).is_file()]
    untracked = [path for path in test_files if path not in tracked and (repo / path).is_file()]
    return existing_tracked, untracked


def _defer_untracked_test_files(report: Report, untracked: list[str], *, only_changes: bool) -> None:
    if only_changes:
        reason = "changed test files are untracked or not visible to the git diff the scanner reads"
        report.defer(
            _CHECK_TEST_STYLE,
            f"changed test-style scanner deferred: {reason}",
            untracked,
            "Commit or stage the test files, or run python scripts/run_test_suite_quality.py --changed-files <base> after staging.",
            reason=reason,
        )
        report.check(_CHECK_TEST_STYLE, "deferred", reason, reason=reason)
        return
    reason = "untracked test files are outside the git diff the scanner reads"
    report.defer(_CHECK_TEST_STYLE, f"some changed test files were not scanned: {reason}", untracked, "Commit or stage them before relying on the scanner.", reason=reason)


def _load_test_style_scanner(repo: Path, scannable: list[str]) -> tuple[ModuleType | None, str | None]:
    """Load the scanner module with a scoped AST warm-up, no pytest/subprocess.

    The module warms its AST cache at import, so the scope env var is set to
    the exact changed files before loading it and restored immediately after.
    A hidden module copy is loaded so no stale cached module or scope survives
    between runs.
    """
    scanner_path = repo / TEST_STYLE_SCANNER
    if not scanner_path.is_file():
        return None, f"{TEST_STYLE_SCANNER} is unavailable in this repository"
    hidden_path = scanner_path.parent / f".pr_ready_test_style_scanner_{os.getpid()}.py"
    env_var = "FARNA_CONTROL_TEST_STYLE_SCOPE"
    previous = os.environ.get(env_var)
    os.environ[env_var] = os.pathsep.join(str((repo / rel).resolve()) for rel in scannable)
    try:
        shutil.copyfile(scanner_path, hidden_path)
        return _load_module(hidden_path, "pr_ready_test_style_scanner"), None
    except Exception as exc:
        return None, f"test-style scanner could not be loaded: {type(exc).__name__}: {exc}"
    finally:
        hidden_path.unlink(missing_ok=True)
        if previous is None:
            os.environ.pop(env_var, None)
        else:
            os.environ[env_var] = previous


def _run_test_style_lenses(scanner: ModuleType, scannable: list[str], report: Report) -> None:
    violations: list[tuple[str, str]] = []
    lens_errors: list[tuple[str, str]] = []
    for name in _TEST_STYLE_LENS_NAMES:
        lens = getattr(scanner, name, None)
        if not callable(lens):
            lens_errors.append((name, "lens is unavailable in the repository scanner"))
            continue
        try:
            lens()
        except AssertionError as exc:
            violations.append((name, str(exc).strip()))
        except Exception as exc:  # tool failure must defer, never fail silently
            lens_errors.append((name, f"{type(exc).__name__}: {exc}"))
    for name, reason in lens_errors:
        report.defer(_CHECK_TEST_STYLE, f"AST lens {name} could not run: {reason}", scannable, reason=reason)
    if violations:
        for name, message in violations:
            report.blocker(
                _CHECK_TEST_STYLE,
                f"{name}: {message[:4000]}",
                scannable,
                "Fix the reported test-style violations in place (never suppress or delete tests); run the changed-test scanner via pytest in CI.",
            )
        detail = f"{len(violations)} AST lens(es) reported violations"
        if lens_errors:
            detail += f"; {len(lens_errors)} lens error(s)"
        report.check(_CHECK_TEST_STYLE, "blocker", detail)
        return
    if lens_errors:
        reason = "; ".join(f"{name}: {message}" for name, message in lens_errors)
        report.check(_CHECK_TEST_STYLE, "deferred", reason, reason=reason)
        return
    report.check(_CHECK_TEST_STYLE, "pass", f"{len(scannable)} changed test file(s) scanned by {len(_TEST_STYLE_LENS_NAMES)} AST lens(es)")


def check_test_style(repo: Path, changed: list[str], base: str, report: Report) -> None:
    """Scan changed backend test files with cheap in-process AST lenses.

    No pytest, xdist worker or subprocess is started: the repository scanner's
    pure-AST lens functions run directly against the scoped changed files. The
    diff filter is ACMR, matching the scanner, so deletions are neither scanned
    nor counted as changed files.
    """
    test_files = [path for path in changed if path.startswith(BACKEND_TESTS_PREFIX) and path.endswith(".py")]
    if not test_files:
        report.check(_CHECK_TEST_STYLE, "skipped", "no changed backend test files", reason="no changed backend test files")
        return
    try:
        safe_base = _sanitize_git_ref(base)
    except ValueError as exc:
        report.defer(_CHECK_TEST_STYLE, f"changed test-style scanner deferred: {exc}", test_files, reason=str(exc))
        report.check(_CHECK_TEST_STYLE, "deferred", str(exc), reason=str(exc))
        return
    existing_tracked, untracked = _classify_test_style_targets(repo, test_files)
    if not existing_tracked:
        if untracked:
            _defer_untracked_test_files(report, untracked, only_changes=True)
            return
        report.check(_CHECK_TEST_STYLE, "pass", "0 changed test file(s) scanned")
        return
    acmr = _scanner_changed_test_files(repo, safe_base)
    scannable = [path for path in existing_tracked if path in acmr]
    if untracked:
        _defer_untracked_test_files(report, untracked, only_changes=False)
    if not scannable:
        report.check(_CHECK_TEST_STYLE, "pass", "0 changed test file(s) scanned")
        return
    scanner, load_error = _load_test_style_scanner(repo, scannable)
    if scanner is None:
        reason = load_error or "test-style scanner could not be loaded"
        report.defer(_CHECK_TEST_STYLE, f"changed test-style scanner deferred: {reason}", scannable, reason=reason)
        report.check(_CHECK_TEST_STYLE, "deferred", reason, reason=reason)
        return
    _run_test_style_lenses(scanner, scannable, report)


def record_static_deferrals(report: Report) -> None:
    """State explicitly that coverage and slow suites are intentionally not run here."""
    names = {str(entry.get("name")) for entry in report.checks}
    if "coverage" not in names:
        coverage_reason = "coverage measurement is CI-only; static preflight never runs pytest coverage reports"
        report.check("coverage", "deferred", "changed-lines coverage intentionally not run locally", reason=coverage_reason)
        report.defer(
            "coverage",
            "changed-lines coverage is intentionally not run locally by pr_ready",
            reason=coverage_reason,
            suggestion="CI runs the changed-lines coverage gate; run scripts/check_changed_coverage.py manually if needed.",
        )
    if _CHECK_SLOW_SUITES not in names:
        slow_reason = "slow or environment-dependent suites are intentionally not run locally by static preflight"
        report.check(_CHECK_SLOW_SUITES, "deferred", "unit, integration, BDD, E2E, mutation and Docker suites deferred to CI", reason=slow_reason)
        report.defer(
            _CHECK_SLOW_SUITES,
            "backend unit/integration/BDD, frontend Vitest/Playwright, mutation and Docker suites are intentionally not run locally",
            reason=slow_reason,
            suggestion="CI runs the merge-train suites; --verify only runs bounded selected backend files when explicitly requested.",
        )


def _validate_history_paths(index: int, entry: object) -> tuple[str, str]:
    if not isinstance(entry, dict):
        raise ValueError(f"associations[{index}] is not an object")
    file = entry.get("file")
    test = entry.get("test")
    if not isinstance(file, str) or not isinstance(test, str):
        raise ValueError(f"associations[{index}] needs string file and test")
    file = file.replace("\\", "/")
    test = test.replace("\\", "/")
    if not _is_safe_repo_relative(file) or not _is_safe_repo_relative(test):
        raise ValueError(f"associations[{index}] has an unsafe path")
    if not test.startswith(HISTORY_TEST_ROOTS) or not test.endswith((".py", ".ts", ".js", ".tsx", ".jsx")):
        raise ValueError(f"associations[{index}] test is not under a test root")
    return file, test


def _validate_history_count(index: int, count: object) -> int:
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise ValueError(f"associations[{index}] count must be a positive integer")
    return count


def _validate_history_confidence(index: int, confidence: object) -> str:
    if not isinstance(confidence, str) or confidence not in {"confirmed", "cooccurrence"}:
        raise ValueError(f"associations[{index}] confidence must be confirmed or cooccurrence")
    return confidence


def _history_association(index: int, entry: object, repo: Path) -> dict[str, Any] | None:
    file, test = _validate_history_paths(index, entry)
    if not isinstance(entry, dict):
        return None
    count = _validate_history_count(index, entry.get("count"))
    confidence = _validate_history_confidence(index, entry.get("confidence"))
    if not (repo / test).is_file():
        return None
    return {"file": file, "test": test, "count": count, "confidence": confidence}


def load_history(path: str, repo: Path) -> list[dict[str, Any]]:
    """Load and validate ``--history`` JSON.

    Raises ``ValueError`` on malformed input.  Every path is confined to a test
    root and checked for traversal before it is accepted; nothing is executed.
    """
    safe_path = _sanitize_input_file(path, _FLAG_HISTORY, repo)
    try:
        raw = safe_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read history file: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"history file is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("associations"), list):
        raise ValueError("history JSON must be an object with an associations list")
    associations: list[dict[str, Any]] = []
    for index, entry in enumerate(payload["associations"]):
        association = _history_association(index, entry, repo)
        if association is not None:
            associations.append(association)
    return associations


def history_recommendations(associations: list[dict[str, Any]], changed: list[str], report: Report) -> list[dict[str, Any]]:
    """Advise tests from history that watched a changed file. Never executed."""
    changed_set = set(changed)
    recommendations: list[dict[str, Any]] = []
    for entry in associations:
        if entry["file"] not in changed_set:
            continue
        recommendation = dict(entry)
        recommendation["reason"] = f"{entry['confidence']} association with {entry['file']} ({entry['count']}x); advisory only"
        recommendations.append(recommendation)
    seen = {entry["test"] for entry in recommendations}
    for entry in recommendations:
        report.advise("history", f"history suggests running {entry['test']} for {entry['file']}", [str(entry["test"])], "Advisory only; --verify never executes a history-only path. Add it to the diff if it should run.")
    if not seen and associations:
        report.check("history", "pass", "no association for a changed file")
    return sorted(recommendations, key=lambda item: (str(item["file"]), str(item["test"])))


def verify_boundaries(test_paths: list[str], max_files: int, repo: Path | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    """Split selected tests into runnable whole files and explicit deferrals."""
    unique_paths = sorted(set(test_paths))
    affected = _load_affected_for_suites(repo or Path(__file__).resolve().parent.parent)
    if affected is None:
        return [], [{"file": path, "reason": "suite classifier scripts/run_affected_tests.py is unavailable"} for path in unique_paths]
    deferred_suites = affected._PREPUSH_DEFERRED_SUITES
    runnable: list[str] = []
    deferred: list[dict[str, Any]] = []
    for path in unique_paths:
        if not path.startswith(BACKEND_TESTS_PREFIX) or not path.endswith(".py"):
            if _is_vitest_spec(path):
                deferred.append({"file": path, "reason": "frontend Vitest suite deferred to CI; run pnpm --dir frontend exec vitest run <file>"})
            elif _is_e2e_spec(path):
                deferred.append({"file": path, "reason": f"frontend e2e suite deferred: {deferred_suites.get('e2e', 'needs Playwright browsers and a running app')}"})
            else:
                deferred.append({"file": path, "reason": "not a backend pytest file; run the frontend suite in CI"})
            continue
        suite = affected._suite_of(path)
        reason = deferred_suites.get(suite)
        if reason:
            deferred.append({"file": path, "reason": f"suite [{suite}] deferred: {reason}"})
            continue
        runnable.append(path)
    if len(runnable) > max_files:
        deferred.extend({"file": path, "reason": f"bounded to {max_files} files; run the remainder explicitly or let CI run them"} for path in runnable[max_files:])
        runnable = runnable[:max_files]
    return runnable, deferred


def run_verify(
    repo: Path,
    test_paths: list[str],
    max_files: int,
    time_budget: float,
    per_file_timeout: int,
    report: Report,
    extra_deferred: list[dict[str, Any]] | None = None,
) -> None:
    """Run selected whole test files serially, bounded by count, time and timeout."""
    report.verify["requested"] = True
    runnable, deferred = verify_boundaries(test_paths, max_files, repo=repo)
    if extra_deferred:
        deferred = [*extra_deferred, *deferred]
    report.verify["deferred"] = deferred
    if not runnable:
        if not deferred:
            deferred.append({"file": "", "reason": "no runnable backend test files were selected"})
        reasons = "; ".join(f"{entry['file'] or 'selection'}: {entry['reason']}" for entry in deferred)
        report.defer("verify", f"no runnable backend test files were selected ({reasons})", suggestion="Check the selection or let CI run the suites above.")
        report.check("verify", "deferred", "nothing runnable")
        return
    started = time.monotonic()
    for rel in runnable:
        remaining = time_budget - (time.monotonic() - started)
        if remaining <= 0:
            report.verify["deferred"].append({"file": rel, "reason": f"the {time_budget:.0f}s verify budget was exhausted"})
            continue
        wall_timeout = max(1, int(remaining))
        code, tail = _run_verify_file(repo, rel, per_file_timeout, wall_timeout)
        result = {"file": rel, "exit": code, "tail": tail}
        report.verify["ran"].append(result)
        if code == 124:
            report.verify["deferred"].append({"file": rel, "reason": f"exceeded the {wall_timeout}s wall bound; not reported as failing"})
            continue
        if code != 0:
            report.blocker("verify", f"{rel} failed (exit {code}): {tail}", [rel], f"Rerun: cd backend && uv run --no-sync --frozen pytest --tb=short -q --timeout={per_file_timeout} {rel.removeprefix('backend/')}")
    if any(entry["exit"] not in {0, 124} for entry in report.verify["ran"]):
        report.check("verify", "blocker", "a selected test file failed")
    elif report.verify["deferred"]:
        report.check("verify", "deferred", "some files deferred")
    else:
        report.check("verify", "pass", f"{len(report.verify['ran'])} file(s) passed")


def _descendant_pids(root_pid: int) -> list[int]:
    """Return every descendant PID of *root_pid* from ``/proc`` (empty elsewhere)."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    descendants: list[int] = []
    pending = [root_pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            descendants.append(child)
            pending.append(child)
    return descendants


def _process_group_pids(pgid: int) -> list[int]:
    """Return live (non-zombie) PIDs whose process group is *pgid*."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    pids: list[int] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if fields[0] != "Z" and int(fields[2]) == pgid:
                pids.append(int(entry.name))
        except (OSError, IndexError, ValueError):
            continue
    return pids


def _kill_process_group(process: subprocess.Popen[str]) -> int | None:
    """Kill *process* and every descendant in its session/process group.

    Returns the POSIX process-group id so the caller can sweep it again after
    reaping the leader: a child forked concurrently with the initial group
    signal can otherwise survive in the same group.
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(OSError):
                process.kill()
        return None
    try:
        pgid = os.getpgid(process.pid)
    except OSError:
        pgid = process.pid
    descendants = _descendant_pids(process.pid)
    for pid in descendants:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            process.kill()
    return pgid


def _sweep_process_group(pgid: int) -> None:
    """Keep signalling *pgid* until no live member remains (bounded)."""
    if pgid == os.getpgrp():
        return
    for _ in range(25):
        pids = _process_group_pids(pgid)
        if not pids:
            return
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.02)


def _run_process_group(command: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> tuple[int, str, str]:
    """Run *command* in its own process group, killing the group on timeout.

    A plain ``subprocess.run(timeout=...)`` only kills the direct child; the
    ``uv run`` wrapper spawns pytest (which can spawn further children), and
    those descendants could survive the wall bound.  Starting a fresh
    session/process group and signalling the whole group on timeout guarantees
    the entire test tree is gone before returning.
    """
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        **popen_kwargs,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        pgid = _kill_process_group(process)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        if process.poll() is None:
            process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        if pgid is not None:
            _sweep_process_group(pgid)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        return 124, "", f"exceeded the {timeout}s wall bound"
    return int(process.returncode), stdout, stderr


def _run_verify_file(repo: Path, rel: str, per_test_timeout: int, wall_timeout: int) -> tuple[int, str]:
    """Run ONE whole test file from backend/, with an isolated pytest temp root."""
    matched = _VERIFY_TEST_PATH_RE.fullmatch(rel)
    if matched is None:
        return 2, f"invalid verify test path: {rel!r} must be a backend/tests/*.py repo-relative path"
    try:
        safe_test_arg = matched.group(1)
        safe_timeout = _positive_int_token(per_test_timeout, _FLAG_PER_FILE_TIMEOUT)
    except ValueError as exc:
        return 2, str(exc)
    if not isinstance(wall_timeout, int) or isinstance(wall_timeout, bool) or wall_timeout <= 0:
        return 2, f"invalid wall timeout: {wall_timeout!r} must be a positive integer"
    affected = _load_affected(repo)
    owned_temp_roots: list[str] = []
    env: dict[str, str]
    if affected is not None:
        try:
            env = dict(affected._child_env())
            owned_temp_roots.append(env["PYTEST_DEBUG_TEMPROOT"])
        except (OSError, ImportError, AttributeError, KeyError):
            env = dict(os.environ)
    else:
        env = dict(os.environ)
    temp_root = tempfile.mkdtemp(prefix="pr-ready-pytest-")
    owned_temp_roots.append(temp_root)
    env["PYTEST_DEBUG_TEMPROOT"] = temp_root
    command = [
        "uv",
        "run",
        "--no-sync",
        "--frozen",
        "pytest",
        "--tb=short",
        "-q",
        f"--timeout={safe_timeout}",
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "--disable-warnings",
        "--",
        safe_test_arg,
    ]
    try:
        returncode, stdout, stderr = _run_process_group(command, cwd=repo / "backend", env=env, timeout=wall_timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 2, f"could not run pytest: {exc}"
    finally:
        for root in owned_temp_roots:
            shutil.rmtree(root, ignore_errors=True)
    if returncode == 124:
        return 124, stderr.strip() or f"exceeded the {wall_timeout}s wall bound"
    output = (stderr or stdout).strip()
    return returncode, output[-4000:]


def _validated_base(report: Report, base: str) -> str | None:
    """Return a sanitized base ref or record an invalid-base blocker."""
    try:
        safe_base = _sanitize_git_ref(base)
    except ValueError as exc:
        report.scope_unknown = True
        report.blocker("scope", str(exc), suggestion="Pass a plain git revision name (for example origin/main or HEAD); it cannot start with '-' or contain whitespace.")
        report.check("scope", "blocker", "invalid base")
        return None
    report.base = safe_base
    return safe_base


def _apply_history(report: Report, history_path: str | None, repo: Path, changed: list[str]) -> None:
    """Record skipped/invalid/valid advisory history results on the report."""
    if not history_path:
        report.check("history", "skipped", "no --history file supplied")
        return
    try:
        associations = load_history(history_path, repo)
    except (ValueError, TypeError) as exc:
        report.blocker("history", f"invalid --history input: {exc}", suggestion="Provide {associations:[{file, test, count, confidence}]} with repo-relative test paths.")
        report.check("history", "blocker", "invalid input")
        return
    report.history_recommendations = history_recommendations(associations, changed, report)
    report.check("history", "pass", f"{len(report.history_recommendations)} recommendation(s)")


def build_report(
    repo: Path,
    base: str,
    pr_body: str | None,
    history_path: str | None,
    verify_requested: bool,
    allow_dirty: bool,
    max_files: int,
    time_budget: float,
    per_file_timeout: int,
    *,
    pr_base: str = DEFAULT_PR_BASE,
    pr_head: str | None = None,
    pr_repository: str | None = None,
) -> tuple[Report, int | None]:
    """Build the report; a non-None exit code means the run must stop."""
    report = Report(base, repo)
    safe_base = _validated_base(report, base)
    if safe_base is None:
        return report, 2
    base = safe_base
    scope = resolve_scope(repo, base)
    if scope is None:
        report.scope_unknown = True
        report.blocker(
            "scope",
            f"cannot resolve the changed-path scope against {base}; nothing was guessed and the full suite was not used",
            suggestion="Fetch the base ref (git fetch origin main) or pass a valid --base, then rerun.",
        )
        report.check("scope", "blocker", "unknown")
        return report, 2
    report.changed = scope.changed
    report.dirty = scope.dirty
    report.check("scope", "pass", f"{len(scope.changed)} changed file(s); merge-base {scope.merge_base[:12]}")
    record_static_deferrals(report)
    check_pr_base_branch(repo, pr_base, pr_head, pr_repository, report)
    if scope.dirty and not allow_dirty:
        report.blocker("scope", "the worktree is dirty; uncommitted work would be left out of the PR", suggestion="Commit or stash the work, or pass --allow-dirty to analyse it deliberately.")
    elif scope.dirty:
        report.advise("scope", "the worktree is dirty; the analysis includes uncommitted files")
    if not scope.changed:
        report.advise("scope", f"no files differ from {base}; nothing to review")
        report.check("scope", "pass", "empty scope")
        return report, None

    check_proof(repo, scope.changed, pr_body, base, report)
    check_metadata(report, scope.changed, pr_body)
    report.selected_tests = select_static_tests(repo, scope.changed, report)
    backend_product = [path for path in scope.changed if path.startswith(BACKEND_SRC_PREFIX)]
    frontend_product = [path for path in scope.changed if path.startswith(FRONTEND_SRC_PREFIX)]
    selected_backend = [path for path in report.selected_tests if path.startswith(BACKEND_TESTS_PREFIX)]
    selected_frontend = [path for path in report.selected_tests if path.startswith("frontend/")]
    verify_extra_deferred: list[dict[str, Any]] = []
    if backend_product and not selected_backend:
        report.defer(
            _CHECK_AFFECTED_TESTS,
            "no backend test file maps to the changed backend source; verify manually, run --history for advisory candidates, or let CI run the suite",
            backend_product,
            "Add or update a backend test for the changed source, or rely on CI's affected-test gate.",
        )
        verify_extra_deferred.extend({"file": path, "reason": "no mapped backend test; backend tests are deferred to CI"} for path in backend_product)
    if frontend_product and not selected_frontend:
        report.defer(
            _CHECK_AFFECTED_TESTS,
            "no frontend test file maps to the changed frontend source; frontend tests are deferred to CI (run pnpm --dir frontend exec vitest run)",
            frontend_product,
            "Add or update a Vitest spec for the changed frontend file, or let CI run the frontend unit suite.",
        )
        verify_extra_deferred.extend({"file": path, "reason": "no mapped frontend test; frontend tests are deferred to CI"} for path in frontend_product)
    scan_shared_state(repo, scope.changed, report)
    check_generated_schema(report, scope.changed)
    check_locales(repo, scope.changed, report)
    check_testids(repo, scope.changed, report, merge_base=scope.merge_base)
    check_migration(repo, scope.changed, report)
    check_workflow_contracts(repo, scope.changed, report)
    check_architecture_contracts(repo, scope.changed, report)
    check_ratchet_baselines(repo, scope.merge_base, report)
    check_test_style(repo, scope.changed, scope.merge_base, report)

    _apply_history(report, history_path, repo, scope.changed)

    if verify_requested:
        run_verify(repo, report.selected_tests, max_files, time_budget, per_file_timeout, report, extra_deferred=verify_extra_deferred)
    return report, None


def _status(report: Report) -> str:
    if report.scope_unknown:
        return "unknown"
    return "blockers" if report.blockers else "ready"


def _print_entries(title: str, entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    print(f"\n{title}:")
    for entry in entries:
        print(f"  - [{entry['check']}] {entry['message']}")
        files = entry.get("files")
        if files:
            print(f"    files: {', '.join(str(item) for item in files)}")
        suggestion = entry.get("suggestion")
        if suggestion:
            print(f"    fix: {suggestion}")


def _print_static_checks(report: Report) -> None:
    if not report.checks:
        return
    print("\nstatic checks:")
    for entry in report.checks:
        line = f"  - [{entry['name']}] {entry['status']}"
        detail = entry.get("detail")
        if detail:
            line += f": {detail}"
        reason = entry.get("reason")
        if reason and reason != detail:
            line += f" (reason: {reason})"
        print(line)


def _print_selected_tests(report: Report) -> None:
    if not report.selected_tests:
        return
    print(f"\nselected tests ({len(report.selected_tests)}):")
    for path in report.selected_tests:
        print(f"  {path}")


def _print_history_recommendations(report: Report) -> None:
    if not report.history_recommendations:
        return
    print("\nhistory recommendations (advisory, not executed):")
    for entry in report.history_recommendations:
        print(f"  {entry['test']} <- {entry['file']} [{entry['confidence']}, {entry['count']}x]")


def _print_verify(report: Report) -> None:
    if not report.verify["requested"]:
        return
    ran = report.verify["ran"]
    print(f"\nverify: ran {len(ran)} file(s)")
    for entry in ran:
        print(f"  exit {entry['exit']}: {entry['file']}")
    for entry in report.verify["deferred"]:
        print(f"  deferred: {entry['file']} - {entry['reason']}")


def render_text(report: Report) -> None:
    """Print a compact human report."""
    print(f"PR readiness against {report.base} ({report.repo})")
    print(f"changed: {len(report.changed)} file(s); dirty: {'yes' if report.dirty else 'no'}")
    for title, entries in (("BLOCKERS", report.blockers), ("ADVICE", report.advice), ("DEFERRED", report.deferred)):
        _print_entries(title, entries)
    _print_static_checks(report)
    _print_selected_tests(report)
    _print_history_recommendations(report)
    _print_verify(report)
    print(f"\nstatus: {_status(report).upper()}")


def _positive_int(value: str, flag: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{flag} expects an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"{flag} expects a positive integer")
    return parsed


class _UsageError(Exception):
    """argparse reported invalid command-line usage (process exit code 2)."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        raise _UsageError(f"{self.prog}: error: {message}")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(description="Static PR-readiness report; --verify adds a bounded serial test run.")
    parser.add_argument(_FLAG_BASE, default=DEFAULT_BASE, help="Diff base ref (default: origin/main).")
    parser.add_argument("--repo", default=None, help="Repository root (default: this script's repository).")
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    parser.add_argument(_FLAG_PR_BODY, default=None, help="PR body file; invokes the real prove-the-fix checker.")
    parser.add_argument(_FLAG_HISTORY, default=None, help="Optional test-association JSON for advisory recommendations.")
    parser.add_argument("--verify", action="store_true", help="Run the selected whole test files serially (bounded).")
    parser.add_argument("--max-files", type=lambda value: _positive_int(value, "--max-files"), default=DEFAULT_MAX_FILES)
    parser.add_argument("--time-budget-seconds", type=lambda value: _positive_int(value, "--time-budget-seconds"), default=DEFAULT_TIME_BUDGET_SECONDS)
    parser.add_argument(_FLAG_PER_FILE_TIMEOUT, type=lambda value: _positive_int(value, _FLAG_PER_FILE_TIMEOUT), default=DEFAULT_PER_FILE_TIMEOUT)
    parser.add_argument("--allow-dirty", action="store_true", help="Downgrade the dirty-worktree blocker to advice.")
    parser.add_argument("--pr-base", default=DEFAULT_PR_BASE, help="Target branch of the PR being opened or updated (default: main). A non-main base must be the head branch of an open PR; a synthetic integration branch is rejected.")
    parser.add_argument("--pr-head", default=None, help="Head branch of the PR being opened (default: the current git branch).")
    parser.add_argument("--pr-repository", default=None, help="GitHub owner/name for the open-PR base lookup (default: $GITHUB_REPOSITORY or the origin remote).")
    return parser.parse_args(argv)


def _cli_input_error(args: argparse.Namespace, repo: Path) -> str | None:
    """Validate CLI-supplied file paths; return a clear error message or None."""
    if args.pr_body is not None:
        try:
            safe_pr_body = _sanitize_input_file(args.pr_body, _FLAG_PR_BODY, repo)
        except ValueError as exc:
            return str(exc)
        if not safe_pr_body.is_file():
            return f"{_FLAG_PR_BODY} file does not exist: {args.pr_body}"
    if args.history is not None:
        try:
            _sanitize_input_file(args.history, _FLAG_HISTORY, repo)
        except ValueError as exc:
            return str(exc)
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""
    try:
        args = _parse_args(argv if argv is not None else sys.argv[1:])
    except _UsageError as exc:
        print(exc, file=sys.stderr)
        return 2
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent
    if not repo.is_dir():
        print(f"error: repository root does not exist: {repo}", file=sys.stderr)
        return 2
    input_error = _cli_input_error(args, repo)
    if input_error is not None:
        print(f"error: {input_error}", file=sys.stderr)
        return 2
    report, stop = build_report(
        repo,
        args.base,
        args.pr_body,
        args.history,
        bool(args.verify),
        bool(args.allow_dirty),
        args.max_files,
        float(args.time_budget_seconds),
        args.per_file_timeout,
        pr_base=args.pr_base,
        pr_head=args.pr_head,
        pr_repository=args.pr_repository,
    )
    status = _status(report)
    if args.json:
        print(json.dumps(report.as_dict(status), indent=2, sort_keys=True))
    else:
        render_text(report)
    if stop is not None:
        return stop
    return 1 if report.blockers else 0


if __name__ == "__main__":
    sys.exit(main())
