#!/usr/bin/env python3
"""Run the changed-lines coverage gate locally, before opening a PR.

The merge train rejects a batch when the changed-lines branch-coverage gate
(98% line and 98% branch on changed lines) is not met. This helper runs the
backend unit suite with branch coverage, then the SAME gate script CI uses, so
an implementing agent can see the failure in a worktree instead of discovering
it 40-70 minutes later on the train.

Full mode (default) is the CI-shaped check::

    python3 scripts/check_changed_coverage.py

It runs ``coverage-thresholds.sh auto run`` from ``backend/`` - the script's
single-job mode, which runs the whole unit suite with branch coverage and
enforces the 89% whole-suite floor and the per-module floors - then
``scripts/run_coverage_gate.py --compare-branch origin/main``. The verdict is
the coverage job's verdict.

Fast mode measures only the tests you select, which is useful while iterating::

    python3 scripts/check_changed_coverage.py \
        --modules core/license,api/routes/runs \
        --tests tests/unit/core/test_license.py

Fast mode is NOT a substitute for a full run: a changed production file whose
tests were not selected has no coverage data and will be counted as unmeasured.
Always run full mode before raising a high-confidence PR.

Prerequisites: ``uv sync --frozen`` in ``backend/`` (the helper uses
``uv run --no-build --no-sync``).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_ROOT = REPO_ROOT / "backend"
COVERAGE_XML = BACKEND_ROOT / "coverage.xml"
DEFAULT_BASE = "origin/main"
FULL_RUNTIME_HINT = "~10-25 min (the full unit suite on `-n auto`)"
FAST_RUNTIME_HINT = "~1-5 min (only the selected tests)"

_MISSING_LINES_RE = re.compile(r"^Missing lines?\s+(.+)$", re.MULTILINE)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


@dataclass(frozen=True)
class Arguments:
    """Parsed command-line options."""

    base: str = DEFAULT_BASE
    modules: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()

    @property
    def fast(self) -> bool:
        return bool(self.modules or self.tests)


def _split_values(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(item.strip() for value in values for item in value.split(",") if item.strip())


def parse_args(argv: Sequence[str] | None = None) -> Arguments:
    """Parse helper arguments without running anything."""
    parser = argparse.ArgumentParser(
        description=("Run the backend changed-lines coverage gate locally. Use --modules/--tests for fast mode while iterating."),
        epilog=("Full mode scans tests/unit with branch coverage. Fast mode runs only the selected tests, so unselected changed files are unmeasured."),
    )
    parser.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help=f"Git ref to diff against, three-dot (default: {DEFAULT_BASE}).",
    )
    parser.add_argument(
        "--modules",
        action="append",
        default=[],
        metavar="MODULE[,MODULE...]",
        help=("Fast mode: source modules whose tests should run, e.g. core/license or farna.api.routes.runs. Repeatable/comma-separated."),
    )
    parser.add_argument(
        "--tests",
        action="append",
        default=[],
        metavar="PYTEST_PATH[,PYTEST_PATH...]",
        help="Fast mode: explicit pytest paths. Repeatable/comma-separated.",
    )
    parsed = parser.parse_args(argv)
    return Arguments(
        base=parsed.base,
        modules=_split_values(parsed.modules),
        tests=_split_values(parsed.tests),
    )


def module_to_test_candidates(module: str) -> list[str]:
    """Return candidate pytest paths for a module specification.

    Accepts a dotted module (``farna.core.license``), an import-root-relative
    path (``core/license``), or a source path
    (``backend/src/farna/core/license.py``).  Candidates mirror the
    ``tests/unit`` tree; only paths that exist are returned by
    :func:`resolve_module_tests`.
    """
    spec = module.strip()
    if not spec:
        return []
    spec = spec.removeprefix("./").removeprefix("backend/")
    spec = spec.removeprefix("src/farna/").removeprefix("tests/unit/")
    spec = spec.removesuffix(".py")
    if "." in spec and "/" not in spec:
        spec = spec.removeprefix("farna.").replace(".", "/")
    parts = [part for part in spec.split("/") if part]
    if not parts:
        return []

    leaf = parts[-1]
    parent = "/".join(parts[:-1])
    base = "tests/unit" if not parent else f"tests/unit/{parent}"
    candidates = [
        f"{base}/{leaf}",
        f"{base}/test_{leaf}.py",
        f"{base}/{leaf}.py",
    ]
    if parent:
        candidates.insert(0, f"{base}/test_{leaf}*.py")
    return candidates


def resolve_module_tests(module: str) -> list[str]:
    """Resolve a module specification to existing pytest paths in the worktree.

    Returned paths are relative to ``backend/`` because pytest runs there.
    """
    resolved: list[str] = []
    for candidate in module_to_test_candidates(module):
        path = BACKEND_ROOT / candidate
        if "*" in candidate:
            resolved.extend(str(p.relative_to(BACKEND_ROOT)) for p in sorted(path.parent.glob(path.name)))
        elif path.exists():
            resolved.append(candidate)
    # Preserve first-seen order while removing duplicates.
    return list(dict.fromkeys(resolved))


def select_fast_targets(
    modules: Sequence[str],
    tests: Sequence[str],
    resolver: Callable[[str], list[str]] = resolve_module_tests,
) -> tuple[list[str], list[str]]:
    """Return ``(pytest_targets, unresolved_modules)`` for fast mode.

    Explicit ``--tests`` paths win first; each ``--modules`` entry is then
    expanded through *resolver*.  A module that resolves to nothing is
    reported so the caller can fail loudly instead of silently measuring less
    than the agent intended.
    """
    targets = list(tests)
    unresolved: list[str] = []
    for module in modules:
        resolved = resolver(module)
        if resolved:
            targets.extend(resolved)
        else:
            unresolved.append(module)
    return list(dict.fromkeys(targets)), unresolved


def build_fast_command(args: Arguments) -> list[str]:
    """Build the fast-mode pytest command for the selected targets."""
    targets, unresolved = select_fast_targets(args.modules, args.tests)
    if unresolved:
        raise ValueError("no tests found for module(s): " + ", ".join(unresolved) + " — pass explicit --tests paths")
    if not targets:
        raise ValueError("fast mode selected no tests")
    return [
        "uv",
        "run",
        "--no-build",
        "--no-sync",
        "pytest",
        *targets,
        "-n",
        "auto",
        "--cov=src/farna",
        "--cov-branch",
        "--cov-report=xml:coverage.xml",
        "--cov-fail-under=0",
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "--disable-warnings",
    ]


def build_full_command() -> list[str]:
    """Build CI's single-job coverage command: whole suite plus every floor.

    Full mode must enforce the same whole-suite 89% floor and per-module floors
    (auth 93, pipeline_engine 91, rls 95) as CI, not just the changed-lines
    gate. Delegating to ``coverage-thresholds.sh run`` - the script's documented
    single-job/local mode - keeps this helper on the exact CI flow instead of
    duplicating the thresholds, which could silently drift.
    """
    return ["bash", "../.github/scripts/coverage-thresholds.sh", "auto", "run"]


def build_command(args: Arguments) -> list[str]:
    """Build the coverage command for full or fast mode."""
    return build_fast_command(args) if args.fast else build_full_command()


def build_gate_command(base: str) -> list[str]:
    """Build the exact gate invocation for the local Python leg (full mode)."""
    return [
        "uv",
        "run",
        "--no-build",
        "--no-sync",
        "python",
        "../scripts/run_coverage_gate.py",
        "--compare-branch",
        base,
        "--python-report",
        "coverage.xml",
        # The helper does not run the frontend suite. Tolerating the missing
        # LCOV report is exactly what CI does when the frontend produced no
        # coverage; the Python leg stays strict.
        "--allow-missing-js-report",
    ]


# Fast mode runs a subset of tests, so the gate's whole-project floor (a
# ratchet over the full suite) cannot be evaluated meaningfully and would
# always fail. This driver imports the gate's own ``evaluate`` and exit logic
# and runs ONLY the Python changed-lines leg; it is not a reimplementation.
_FAST_GATE_DRIVER = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("run_coverage_gate", sys.argv[1])
gate = importlib.util.module_from_spec(spec)
sys.modules["run_coverage_gate"] = gate
spec.loader.exec_module(gate)

result = gate.evaluate(
    "Python",
    gate.Path("coverage.xml"),
    sys.argv[2],
    gate.COVERAGE_THRESHOLD,
    branch_fail_under=gate.BRANCH_COVERAGE_THRESHOLD,
)
print(result.summary())
sys.exit(0 if result.passed and result.branch_passed is not False else 1)
"""


def build_fast_gate_command(base: str) -> list[str]:
    """Build the fast-mode gate invocation (changed-lines leg, no floors)."""
    return [
        "uv",
        "run",
        "--no-build",
        "--no-sync",
        "python",
        "-c",
        _FAST_GATE_DRIVER,
        "../scripts/run_coverage_gate.py",
        base,
    ]


def changed_lines(base: str) -> dict[str, set[int]]:
    """Return added backend source lines per repo-relative path.

    Diffs the merge base of *base* and ``HEAD`` against the working tree, so
    committed, staged and unstaged changes are all included - the same range
    diff-cover reports on.
    """
    merge_base = subprocess.run(
        ["git", "merge-base", base, "HEAD"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        raise RuntimeError(f"git merge-base failed against {base}: {merge_base.stderr.strip()}")
    result = subprocess.run(
        ["git", "diff", "--unified=0", "--no-color", merge_base.stdout.strip(), "--", "backend/src"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff failed against {base}: {result.stderr.strip()}")
    lines: dict[str, set[int]] = {}
    current: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("+++ b/"):
            current = line[len("+++ b/") :]
            lines.setdefault(current, set())
        elif line.startswith("+++ /dev/null"):
            current = None
        elif current is not None:
            match = _HUNK_RE.match(line)
            if match:
                start = int(match.group(1))
                count = int(match.group(2) or "1")
                lines[current].update(range(start, start + count))
    return lines


def _parse_coverage_tree(report_path: Path):
    """Parse the local Cobertura report with defusedxml when available.

    ``--help`` must work under a bare ``python3`` outside the backend venv, so
    the dependency is imported lazily. The fallback parses a coverage file
    produced by this repository's own pytest run, never remote input.
    """
    try:
        from defusedxml import ElementTree
    except ModuleNotFoundError:
        import xml.etree.ElementTree as ET

        return ET.parse(report_path)  # noqa: S314 - local coverage.xml only
    return ElementTree.parse(report_path)


def _normalise_report_path(filename: str) -> str:
    path = filename.replace("\\", "/").removeprefix("./")
    if path.startswith("backend/"):
        return path
    return f"backend/{path}"


_CoverageEntry = tuple[int, bool, float | None]


def _branch_percent(line_node: Element) -> float | None:
    """Return a line's branch-completion percentage, or None when it has none."""
    condition = line_node.get("condition-coverage")
    if not condition:
        return None
    match = _PERCENT_RE.search(condition)
    return float(match.group(1)) if match else None


def _coverage_entries(
    root: Element,
    lines_by_file: dict[str, set[int]],
) -> dict[str, dict[int, _CoverageEntry]]:
    """Index the report's per-line data for the files that changed."""
    coverage: dict[str, dict[int, _CoverageEntry]] = {}
    for class_node in root.iter("class"):
        filename = class_node.get("filename")
        if not filename:
            continue
        path = _normalise_report_path(filename)
        if path not in lines_by_file:
            continue
        entries = coverage.setdefault(path, {})
        for line_node in class_node.iter("line"):
            number = line_node.get("number")
            if number is None:
                continue
            entries[int(number)] = (
                int(line_node.get("hits", "0")),
                line_node.get("branch") == "true",
                _branch_percent(line_node),
            )
    return coverage


def _uncovered_reason(entry: _CoverageEntry) -> str | None:
    """Classify a changed line, or return None when it is fully covered."""
    hits, has_branch, percent = entry
    if hits == 0:
        return "not covered"
    if has_branch and percent is not None and percent < 100.0:
        return f"branch {percent:g}%"
    return None


def uncovered_changed_lines(
    report_path: Path,
    lines_by_file: dict[str, set[int]],
) -> list[tuple[str, int, str]]:
    """Intersect the changed lines with coverage data, returning uncovered spots."""
    if not report_path.exists():
        return []
    root = _parse_coverage_tree(report_path).getroot()
    coverage = _coverage_entries(root, lines_by_file)
    uncovered: list[tuple[str, int, str]] = []
    for path, changed in sorted(lines_by_file.items()):
        for number in sorted(changed):
            entry = coverage.get(path, {}).get(number)
            if entry is None:
                continue
            reason = _uncovered_reason(entry)
            if reason is not None:
                uncovered.append((path, number, reason))
    return uncovered


def format_failure(uncovered: Sequence[tuple[str, int, str]]) -> str:
    """Render the failure block listing uncovered changed lines and the rule."""
    if uncovered:
        listing = "\n".join(f"  {path}:{number} ({reason})" for path, number, reason in uncovered)
        heading = "Uncovered changed lines:"
    else:
        listing = "  (no uncovered line data could be read from coverage.xml)"
        heading = ""
    lines = ["", "Changed-lines coverage gate FAILED."]
    if heading:
        lines.extend([heading, listing])
    else:
        lines.append(listing)
    lines.append("Add tests for those lines or branches; do NOT lower the gate or add # pragma: no cover.")
    return "\n".join(lines)


def _runtime_hint(args: Arguments) -> str:
    return FAST_RUNTIME_HINT if args.fast else FULL_RUNTIME_HINT


def _run_streaming(command: Sequence[str]) -> int:
    print("Running: " + " ".join(command), flush=True)
    return subprocess.run(command, cwd=BACKEND_ROOT, text=True, check=False).returncode


def _run_captured(command: Sequence[str]) -> tuple[int, str]:
    completed = subprocess.run(
        command,
        cwd=BACKEND_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    output = completed.stdout
    if completed.stderr:
        output += "\n" + completed.stderr
    return completed.returncode, output


def main(argv: Sequence[str] | None = None) -> int:
    """Run coverage, then the CI gate, and return the gate's exit status."""
    args = parse_args(argv)
    if args.fast:
        print("FAST MODE — only the selected tests were measured. A changed production file whose tests were not selected is counted as unmeasured, and the project-wide floor is not evaluated (it needs the full suite). Run full mode before raising the PR.")
    else:
        print("FULL MODE — measuring the whole backend unit suite and the full CI gate.")
    print(f"Estimated runtime: {_runtime_hint(args)}")

    try:
        pytest_command = build_command(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    started = time.monotonic()
    pytest_rc = _run_streaming(pytest_command)
    if pytest_rc != 0:
        elapsed = time.monotonic() - started
        print(f"Coverage run failed after {elapsed:.1f}s (pytest exit {pytest_rc}).")
        return pytest_rc

    gate_command = build_fast_gate_command(args.base) if args.fast else build_gate_command(args.base)
    gate_rc, gate_output = _run_captured(gate_command)
    print(gate_output, end="" if gate_output.endswith("\n") else "\n")

    elapsed = time.monotonic() - started
    print(f"Coverage + gate runtime: {elapsed:.1f}s")

    if gate_rc != 0:
        try:
            uncovered = uncovered_changed_lines(COVERAGE_XML, changed_lines(args.base))
        except (RuntimeError, OSError, SyntaxError) as exc:
            print(f"Could not compute the uncovered line list: {exc}", file=sys.stderr)
            uncovered = []
        print(format_failure(uncovered))
    return gate_rc


if __name__ == "__main__":
    sys.exit(main())
