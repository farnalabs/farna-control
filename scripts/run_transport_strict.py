#!/usr/bin/env python3
"""Run the strict respx transport policy and compare against the baseline (FAR-2702).

Runs a selected set of backend test modules with ``FARNA_STRICT_TRANSPORT=1``,
parses the violation report the instrumentation writes, and exits non-zero when
a violation appears that the baseline does not already record.

Default selection is the test modules changed versus ``--base-ref`` (CI feeds
the PR base). This is deliberately NOT the full suite: the policy is a ratchet,
and the whole point is to hold the line on the tests a change touches.

Usage (from anywhere; the script runs pytest from ``backend/``)::

    python scripts/run_transport_strict.py                     # changed modules
    python scripts/run_transport_strict.py backend/tests/bdd/steps/test_n8n.py
    python scripts/run_transport_strict.py --all               # every respx module
    python scripts/run_transport_strict.py --all --write-baseline
    python scripts/run_transport_strict.py --all --shrink-baseline

Deterministic and LLM-free: the only inputs are the test files, the report and
the baseline.

The plugin fails a test ONLY for a violation the baseline does not record;
baselined findings are still recorded in the report but never fail the test.
That is what makes pytest's exit code trustworthy: any exit code outside
``{0, 5}`` is a real problem (a new violation, or a genuine assertion failure),
never the ordinary consequence of running a module with known findings.

Exit codes:
    0   no violation outside the baseline, and pytest itself exited 0 or 5
    1   a new violation, or pytest exited with any other non-zero code
        (a real test failure). ``--write-baseline`` also returns 1 rather than
        write a baseline from a failed run.
    2   the invocation itself was unusable (unresolvable base ref, failed git
        diff, modules selected but no report produced), or ``--write-baseline``
        was given an explicitly requested module that produced no report rows.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND = REPO_ROOT / "backend"
BASELINE = BACKEND / "tests" / "architecture" / "transport_policy_baseline.json"
ENV_FLAG = "FARNA_STRICT_TRANSPORT"
ENV_REPORT = "FARNA_STRICT_TRANSPORT_REPORT"

#: A base ref is a revision NAME, never an option. It already cannot start with
#: ``-``; this stricter allow-list means a tainted value can never be read as a
#: git option or smuggled as a second argument (S8705). It admits SHAs, branch
#: and tag names (``origin/main``), ancestor/range forms (``HEAD~3``, ``a..b``)
#: and refspec punctuation, and nothing else.
_SAFE_REF_RE = re.compile(r"\w[\w./~^@{}-]*", re.ASCII)


def _allowed_input_roots() -> tuple[Path, ...]:
    """Roots a CLI-supplied baseline file may live under.

    The default baseline is repo-relative; local runs and tests write it under
    the system temp dir. Both are fixed, known roots, so containing the read/write
    to them rejects an absolute escape or a ``..`` traversal (S8707) without
    breaking legitimate use.
    """
    return (REPO_ROOT, Path(tempfile.gettempdir()).resolve())


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_input_path(raw: str | Path, label: str) -> Path:
    """Resolve ``raw`` and require it stays inside a permitted input root.

    Fails closed (raises ``ValueError``) on any path that resolves outside the
    repo root and the system temp dir. The check runs on the fully resolved path,
    so a symlink pointing outside an allowed directory cannot smuggle a
    read/write through it.
    """
    resolved = Path(raw).expanduser().resolve()
    roots = _allowed_input_roots()
    if not any(_is_within(root, resolved) for root in roots):
        permitted = ", ".join(str(root) for root in roots)
        raise ValueError(f"{label} {str(raw)!r} resolves outside the permitted roots ({permitted})")
    return resolved


def _is_safe_module(path: Path) -> bool:
    """True when an explicitly requested module is a collectable file under ``backend/``."""
    resolved = path.resolve()
    return _is_within(BACKEND.resolve(), resolved) and _is_collectable(resolved.name)


#: Repo-relative globs that the changed-module scan must never auto-select.
#: The Tier-1b suites (``tests/integration/test_tier1b_*.py``) pull multi-GB
#: container images (GitLab CE, vLLM, TGI) with multi-minute boot times and a
#: *session-scoped* ``SSRF_ALLOW_PRIVATE_RANGES`` loopback opt-in. The SCIM
#: front-door e2e suite boots the shipped Docker compose stack and makes real
#: HTTP calls through the published proxy port; it runs in its own dedicated CI
#: job. Every other PR CI job runs them in a dedicated job or nightly and ignores
#: this glob (see ci.yml, merge-validate.yml, main-integration.yml); a single PR
#: pytest process that also contains them would (a) time the heavy images out
#: and (b) let their session-scoped env fixture leak into the unit modules that
#: run later in the same process. An explicitly requested path is still
#: honoured - this only constrains the automatic changed-module selection.
EXCLUDED_CHANGED_MODULE_GLOBS = (
    "backend/tests/integration/test_tier1b_*.py",
    "backend/tests/e2e/scim_frontdoor/test_*.py",
)


def _is_collectable(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_excluded_changed_module(repo_relative: str) -> bool:
    """True when an auto-selected changed module belongs to an excluded suite."""
    return any(fnmatch.fnmatch(repo_relative, pattern) for pattern in EXCLUDED_CHANGED_MODULE_GLOBS)


def _relative(path: Path) -> str:
    """``backend/tests/...`` -> ``tests/...`` (the node-id prefix pytest uses)."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(BACKEND).as_posix()
    except ValueError:
        return resolved.as_posix()


class BaseRefError(RuntimeError):
    """The base revision (or the diff against it) is unusable.

    Distinct from "no changed modules": returning ``[]`` for a failed diff made
    the whole policy a silent no-op whenever git or the base ref misbehaved,
    which is exactly the failure mode the policy cannot afford.
    """


def _load_baseline(path: Path) -> dict:
    safe = _safe_input_path(path, "baseline path")
    if not safe.exists():
        return {"version": 2, "modules": [], "violations": {}}
    return json.loads(safe.read_text(encoding="utf-8"))


def _baseline_keys(baseline: dict) -> set[tuple[str, str, str]]:
    return {(node, entry["kind"], entry["fingerprint"]) for node, entries in baseline.get("violations", {}).items() for entry in entries}


def _git_diff_changed_modules(base_ref: str) -> list[Path]:
    if not base_ref or base_ref.startswith("-") or _SAFE_REF_RE.fullmatch(base_ref) is None:
        raise BaseRefError(f"base ref {base_ref!r} is empty, option-like or not a safe revision name")
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base_ref}^{{commit}}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if resolved.returncode != 0 or not resolved.stdout.strip():
        raise BaseRefError(f"base ref {base_ref!r} does not resolve to a commit in this repository")
    result = subprocess.run(
        ["git", "diff", "--name-only", "--end-of-options", f"{base_ref}...HEAD", "--", "backend/tests"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BaseRefError(f"git diff against {base_ref} failed: {result.stderr.strip() or result.stdout.strip()}")
    modules = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or not _is_collectable(line.rsplit("/", 1)[-1]):
            continue
        if _is_excluded_changed_module(line):
            continue
        candidate = REPO_ROOT / line
        if candidate.exists():
            modules.append(candidate)
    return sorted(set(modules))


def _baseline_modules(baseline: dict) -> list[Path]:
    modules = []
    for rel in sorted(baseline.get("modules", [])):
        candidate = BACKEND / rel
        if candidate.exists():
            modules.append(candidate)
    return modules


def _read_report(path: Path) -> set[tuple[str, str, str]]:
    """Merge the JSON-lines report and every per-process shard beside it."""
    found: set[tuple[str, str, str]] = set()
    for shard in [path, *sorted(path.parent.glob(f"{path.name}.*.jsonl"))]:
        if not shard.exists():
            continue
        for raw_line in shard.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            payload = json.loads(line)
            fingerprint = payload.get("fingerprint") or _fingerprint(payload.get("detail", ""))
            found.add((payload["test"], payload["kind"], fingerprint))
    return found


def _fingerprint(detail: str) -> str:
    """Local copy of the instrumentation's fingerprint (keeps this script import-free)."""
    import hashlib
    import re

    normalised = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "<uuid>", detail)
    normalised = re.sub(r"0x[0-9a-fA-F]+", "<addr>", normalised)
    normalised = re.sub(r"\b[0-9a-fA-F]{16,}\b", "<hex>", normalised)
    normalised = re.sub(r"\b\d+\b", "<n>", normalised)
    return hashlib.sha1(" ".join(normalised.split()).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def _module_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def _report_produced(path: Path) -> bool:
    return path.exists() or any(path.parent.glob(f"{path.name}.*.jsonl"))


def _pytest_module_arg(module: Path) -> str:
    """A backend-relative posix path for a collectable module under ``backend/``.

    Every module handed to pytest is validated against the allow-list here, so a
    path outside ``backend/`` (or a non-collectable file) can never reach the
    pytest argv; it raises instead of being passed through (S8705).
    """
    resolved = module.resolve()
    if not _is_within(BACKEND.resolve(), resolved) or not _is_collectable(resolved.name):
        raise ValueError(f"module {str(module)!r} is not a collectable file under backend/")
    return resolved.relative_to(BACKEND.resolve()).as_posix()


def _run_pytest(modules: list[Path], report: Path, timeout: int, jobs: int, baseline_path: Path, *, record: bool = False) -> int:
    relative = [_pytest_module_arg(module) for module in modules]
    env = dict(os.environ)
    env[ENV_FLAG] = "1"
    env[ENV_REPORT] = str(report)
    # The in-test hooks must compare against the SAME baseline the runner is
    # about to compare against, or a baselined finding would fail its test and
    # every run over a module with known findings would exit non-zero.
    env["FARNA_STRICT_TRANSPORT_BASELINE"] = str(baseline_path)
    if record:
        # Baseline generation must not fail on the findings it is recording: a
        # stale baseline would fail exactly those tests, and the runner refuses
        # to write a failed run. In record mode the hooks never fail a test; the
        # report is still the complete record.
        env["FARNA_STRICT_TRANSPORT_RECORD"] = "1"
    else:
        env.pop("FARNA_STRICT_TRANSPORT_RECORD", None)
    # ``-p no:randomly`` is a no-op when the plugin is absent; it keeps ordering
    # stable when it is present. --jobs > 1 is for local baseline generation
    # only: each xdist worker writes its own report shard, and every finding is
    # attributed per test (the instrumentation resets per test), so the merged
    # set is identical to a serial run.
    # The unraisable-warning gate is mandatory on every pytest invocation
    # (see backend/tests/conftest.py UNRAISABLE_ESCALATION and the
    # architecture guard that compares this argv): a leaked never-awaited
    # coroutine surfaces at GC as PytestUnraisableExceptionWarning, and a
    # large enough flood of them wedges pytest's terminal writer.
    command = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-q",
        "--tb=short",
        f"--timeout={timeout}",
        "-p",
        "no:randomly",
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "-W",
        "error::ResourceWarning",
        "--disable-warnings",
    ]
    if jobs > 1:
        command.extend(["-n", str(jobs)])
    # ``--`` ends option parsing, so a CLI-supplied module path can never be read
    # as a pytest flag (S8705). Options stay BEFORE it so they are still parsed
    # as options; every argument after it is unconditionally a path.
    if relative:
        command.extend(["--", *relative])
    print("+ " + " ".join(command))
    completed = subprocess.run(command, cwd=BACKEND, env=env, check=False)
    return completed.returncode


def _respx_modules() -> list[str]:
    """Every collectable ``tests/test_*.py`` module importing respx (backend-relative)."""
    modules: list[str] = []
    for path in sorted((BACKEND / "tests").rglob("*.py")):
        if not _is_collectable(path.name):
            continue
        raw = path.read_bytes()
        if b"respx" not in raw:
            continue
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError):  # pragma: no cover - test tree is valid Python
            continue
        imports_respx = any(
            (isinstance(node, ast.Import) and any(alias.name == "respx" or alias.name.startswith("respx.") for alias in node.names)) or (isinstance(node, ast.ImportFrom) and node.module is not None and (node.module == "respx" or node.module.startswith("respx."))) for node in ast.walk(tree)
        )
        if imports_respx:
            modules.append(path.relative_to(BACKEND).as_posix())
    return modules


def _write_baseline(path: Path, baseline: dict, report: set[tuple[str, str, str]], scanned_modules: set[str], *, preserve: frozenset[str] = frozenset()) -> None:
    """Write the v2 (fingerprinted) baseline for the scanned modules.

    ``report`` is the set of ``(nodeid, kind, fingerprint)`` identities the run
    observed. Every identity is preserved - two dead stubs in one test are two
    entries, which is the whole point of fingerprinting.

    ``preserve`` names scanned modules that produced NO report rows. Their
    existing entries are kept rather than deleted: a module that produced no
    rows is indistinguishable from a module that was skipped wholesale, and
    silently deleting its baseline is how a loosening (or a permanent, unexplained
    loss) can happen behind a green exit. Removing entries stays the explicit
    ``--shrink-baseline`` action.
    """
    path = _safe_input_path(path, "baseline path")
    # Refresh the module inventory too: a new respx-using module must be
    # enumerated for the policy scan to cover it, and a module that stopped
    # importing respx must leave (shrink-only).
    baseline["version"] = 2
    baseline["modules"] = _respx_modules()
    # A v1 entry is a bare kind with no fingerprint. It cannot be carried over,
    # but ``--all`` re-scans every module below, so it is re-derived with a
    # fingerprint instead of being lost.
    entries: dict[str, set[tuple[str, str]]] = {node: {(entry["kind"], entry["fingerprint"]) for entry in node_entries if isinstance(entry, dict)} for node, node_entries in baseline.get("violations", {}).items()}
    entries = {node: node_entries for node, node_entries in entries.items() if node_entries}
    # Collect the dropped nodes first, then delete: mutating the dict while
    # iterating it would raise, and copying it just to iterate is avoidable.
    removable = [node for node in entries if _module_of(node) in scanned_modules and _module_of(node) not in preserve]
    for node in removable:
        del entries[node]
    for node, kind, fingerprint in report:
        if _module_of(node) in scanned_modules:
            entries.setdefault(node, set()).add((kind, fingerprint))
    known = set(baseline["modules"])
    baseline["violations"] = {node: [{"kind": kind, "fingerprint": fingerprint} for kind, fingerprint in sorted(entries[node])] for node in sorted(entries) if _module_of(node) in known or node.startswith("<")}
    path.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    total = sum(len(entries[node]) for node in baseline["violations"])
    preserved = sorted(preserve)
    extra = f"; preserved entries for {len(preserved)} module(s) that produced no rows" if preserved else ""
    print(f"baseline written: {path} ({len(baseline['modules'])} module(s), {total} violation(s){extra})")


def _resolve_arg(raw: str) -> Path:
    """Resolve a CLI path relative to the repo root or to ``backend/``.

    CI passes ``backend/tests/...`` (repo-relative); a local run from
    ``backend/`` naturally passes ``tests/...``. Accept both rather than
    silently filtering the module out.
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    for base in (REPO_ROOT, BACKEND):
        resolved = base / candidate
        if resolved.exists():
            return resolved
    return REPO_ROOT / candidate


def _requested_modules(args: argparse.Namespace) -> tuple[list[Path] | None, int | None]:
    """Resolve explicitly named modules; refuse a missing or out-of-backend one."""
    requested = [_resolve_arg(p) for p in args.paths]
    missing = [path for path in requested if not path.exists() or not _is_collectable(path.name)]
    if missing:
        # A caller that names modules asked for THOSE modules. Silently
        # dropping a nonexistent one would turn a typo (or a deleted test)
        # into a green no-op.
        print(
            f"::error::strict transport policy was given module(s) that do not exist or are not collectable: {', '.join(str(path) for path in missing)}. Refusing to pass.",
            file=sys.stderr,
        )
        return None, 2
    # Reject any module that resolves outside backend/, so a CLI argument can
    # never point pytest at an arbitrary file elsewhere on disk (S8705).
    unsafe = [path for path in requested if not _is_safe_module(path)]
    if unsafe:
        print(
            f"::error::strict transport policy was given module(s) outside backend/: {', '.join(str(path) for path in unsafe)}. Refusing to pass.",
            file=sys.stderr,
        )
        return None, 2
    return requested, None


def _select_modules(args: argparse.Namespace, baseline: dict) -> tuple[list[Path] | None, int | None]:
    """Pick the modules to run from the CLI selection; ``(None, exit_code)`` on refusal."""
    if args.paths:
        return _requested_modules(args)
    if args.all:
        return _baseline_modules(baseline), None
    try:
        return _git_diff_changed_modules(args.base_ref), None
    except BaseRefError as exc:
        print(f"::error::strict transport policy cannot select changed modules: {exc}. Refusing to pass with an unusable base ref.", file=sys.stderr)
        return None, 2


def _handle_empty_selection(args: argparse.Namespace, *, explicitly_requested: bool) -> int | None:
    """Handle an empty post-filter selection; ``None`` when it is a legitimate no-op."""
    if explicitly_requested:
        print("::error::strict transport policy was given only modules that were filtered out; refusing to pass with an empty selection.", file=sys.stderr)
        return 2
    # Still create the report when one was requested: CI runs the ratchet
    # architecture test unconditionally against that path, and a missing
    # file must mean "the runner never ran", never "nothing changed".
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("", encoding="utf-8")
        print(f"report: {args.report} (empty)")
    print("No collectable test modules to check - strict transport policy is a no-op for this change.")
    return None


def _order_integration_last(modules: list[Path]) -> list[Path]:
    """Order the selected modules so ``tests/integration/`` runs LAST.

    The integration package installs SESSION-scoped env (``DATABASE_URL`` and
    ``FARNA_CONTROL_SYSTEM_DATABASE_URL`` pointing at its testcontainer) that
    survives the rest of the pytest process. A later unit module that builds a
    ``TestClient`` then lazily creates a real asyncpg engine on that test's
    private portal loop, and when the loop is torn down the pending
    ``Connection._cancel`` coroutine surfaces as an unraisable
    ``PytestUnraisableExceptionWarning``/``ResourceWarning`` under this job's
    warning gate. Running every other suite first means the integration env can
    never reach a module that runs after it; the integration conftest already
    disposes leftover process-global engine caches at its boundary, which
    assumes the neighbouring suites have already run. Ties keep their sorted
    (deterministic) order so the report is unchanged.
    """

    def _key(module: Path) -> tuple[bool, str]:
        relative = _relative(module)
        return (relative.startswith("tests/integration/"), relative)

    return sorted(modules, key=_key)


def _run_and_read(args: argparse.Namespace, modules: list[Path]) -> tuple[int, set[tuple[str, str, str]], bool]:
    """Run pytest over ``modules`` and read its report; return ``(rc, report, produced)``."""
    modules = _order_integration_last(modules)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        for stale_shard in args.report.parent.glob(f"{args.report.name}.*.jsonl"):
            stale_shard.unlink(missing_ok=True)
        report_path = args.report
        pytest_rc = _run_pytest(modules, report_path, args.timeout, args.jobs, args.baseline, record=args.write_baseline)
        print(f"report: {report_path}")
        return pytest_rc, _read_report(report_path), _report_produced(report_path)
    with tempfile.TemporaryDirectory(prefix="farna-strict-transport-") as tmp:
        report_path = Path(tmp) / "report.jsonl"
        pytest_rc = _run_pytest(modules, report_path, args.timeout, args.jobs, args.baseline, record=args.write_baseline)
        return pytest_rc, _read_report(report_path), _report_produced(report_path)


def _write_baseline_stage(
    args: argparse.Namespace,
    baseline: dict,
    report: set[tuple[str, str, str]],
    scanned_modules: set[str],
    pytest_rc: int,
    *,
    explicitly_requested: bool,
) -> int:
    """Write the baseline, refusing a run it cannot trust; return the exit code."""
    # Writing the baseline is the ONE operation that can loosen the policy,
    # so it must never succeed on a run it cannot trust.
    #
    # (a) pytest rc outside {0, 5}. Baselined findings never fail their
    #     test, so anything else is a genuine failure (a broken module, a
    #     failed assertion, a collection error). Recording its report would
    #     pin a broken run as the new truth.
    if pytest_rc not in (0, 5):
        print(
            f"::error::--write-baseline refuses to write: pytest exited {pytest_rc} (outside {{0, 5}}), so this report does not describe a healthy run. Fix the failure and regenerate.",
            file=sys.stderr,
        )
        return 1
    # (b) A module that produced no rows. Replacing a scanned module's
    #     entries with "nothing" silently deletes them, and an explicitly
    #     requested module that reported nothing almost always means it was
    #     skipped wholesale (missing marker, missing env, a typo in the
    #     selector). Refuse; the caller either fixes the selection or uses
    #     --shrink-baseline deliberately.
    modules_with_rows = {_module_of(node) for node, _kind, _fingerprint in report}
    empty = sorted(scanned_modules - modules_with_rows)
    if explicitly_requested and empty:
        print(
            "::error::--write-baseline refuses to write: explicitly requested module(s) produced no report rows: " + ", ".join(empty) + ". That usually means the module was not collected or was skipped wholesale. Fix the selection, or use --shrink-baseline to drop entries deliberately.",
            file=sys.stderr,
        )
        return 2
    # A module in a --all / baseline-derived scan that produced no rows
    # keeps its existing entries: it may simply have no findings, and
    # deleting them is what --shrink-baseline is for.
    _write_baseline(args.baseline, baseline, report, scanned_modules, preserve=frozenset(empty))
    return 0


def _shrink_baseline(path: Path, baseline: dict, baseline_keys: set[tuple[str, str, str]], stale: list[tuple[str, str, str]]) -> None:
    """Drop the stale entries from the baseline and write it back."""
    remaining = baseline_keys - set(stale)
    by_node: dict[str, set[tuple[str, str]]] = {}
    for node, kind, fingerprint in remaining:
        by_node.setdefault(node, set()).add((kind, fingerprint))
    baseline["version"] = 2
    baseline["violations"] = {node: [{"kind": kind, "fingerprint": fingerprint} for kind, fingerprint in sorted(by_node[node])] for node in sorted(by_node)}
    path.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"baseline shrunk: {path} ({sum(len(v) for v in by_node.values())} violation(s))")


def _report_ratchet(
    args: argparse.Namespace,
    baseline: dict,
    report: set[tuple[str, str, str]],
    scanned_modules: set[str],
    pytest_rc: int,
) -> int:
    """Compare the run against the baseline, emit findings, and return the exit code."""
    baseline_keys = _baseline_keys(baseline)

    new_violations = sorted(report - baseline_keys)

    stale = sorted((node, kind, fingerprint) for node, kind, fingerprint in baseline_keys if _module_of(node) in scanned_modules and (node, kind, fingerprint) not in report)

    for node, kind, fingerprint in stale:
        print(f"  baseline may shrink: {node} [{kind}] {fingerprint} no longer reproduces")

    if args.shrink_baseline:
        _shrink_baseline(args.baseline, baseline, baseline_keys, stale)

    if new_violations:
        print("\nNew strict-transport violations (not in the baseline):")
        for node, kind, fingerprint in new_violations:
            print(f"  {node} [{kind}] {fingerprint}")
        print(
            "\nFix the test (use every registered route, stub every outbound request, send the write headers) or, only for a pre-existing defect outside this change's scope, record it deliberately with --write-baseline and say why in the PR.",
        )
        return 1

    if report:
        print(f"\n{len(report)} violation(s) reproduced, all already in the baseline.")
    else:
        print("\nNo strict-transport violations.")

    if pytest_rc not in (0, 5):
        # Baselined findings no longer fail their tests, so any non-zero code
        # other than "no tests collected" (5) is a genuine test failure. Never
        # infer this from whether the report looks clean: a module with one real
        # assertion failure and no transport finding used to slip through here.
        print(
            f"::error::pytest exited {pytest_rc}; that is outside {{0, 5}} and means a real test failure (a new violation or a failed assertion), not a baselined finding.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="Test modules to run (default: changed vs --base-ref)")
    parser.add_argument("--base-ref", default="origin/main", help="Ref to diff changed test modules against")
    parser.add_argument("--all", action="store_true", help="Run every respx-using module listed in the baseline")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--shrink-baseline", action="store_true", help="Drop baseline entries that no longer reproduce")
    parser.add_argument("--write-baseline", action="store_true", help="Record the report as the baseline for the scanned modules")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--jobs", type=int, default=1, help="xdist workers (local baseline generation only; default serial)")
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Keep the violation report here (plus per-process shards) instead of a temp dir; CI points FARNA_STRICT_TRANSPORT_REPORT at it so the architecture ratchet reads the same file",
    )
    args = parser.parse_args(argv)

    try:
        args.baseline = _safe_input_path(args.baseline, "--baseline")
    except ValueError as exc:
        print(f"::error::strict transport policy: {exc}", file=sys.stderr)
        return 2

    baseline = _load_baseline(args.baseline)

    explicitly_requested = bool(args.paths)
    selected, selection_exit = _select_modules(args, baseline)
    if selection_exit is not None:
        return selection_exit

    modules = [m for m in (selected or []) if m.exists() and _is_collectable(m.name)]
    if not modules:
        empty_exit = _handle_empty_selection(args, explicitly_requested=explicitly_requested)
        return 0 if empty_exit is None else empty_exit

    scanned_modules = {_relative(m) for m in modules}
    print(f"Strict transport policy over {len(modules)} module(s):")
    for module in modules:
        print(f"  {_relative(module)}")

    pytest_rc, report, produced = _run_and_read(args, modules)
    if not produced:
        # Modules were selected and pytest ran, but the instrumentation wrote
        # nothing - not even the empty file start_session creates. The policy
        # did not actually run; that must never look like a clean pass.
        print(
            f"::error::strict transport policy selected {len(modules)} module(s) but no report was produced (pytest rc={pytest_rc}). The instrumentation did not run.",
            file=sys.stderr,
        )
        return 2

    if args.write_baseline:
        return _write_baseline_stage(args, baseline, report, scanned_modules, pytest_rc, explicitly_requested=explicitly_requested)

    return _report_ratchet(args, baseline, report, scanned_modules, pytest_rc)


if __name__ == "__main__":
    raise SystemExit(main())
