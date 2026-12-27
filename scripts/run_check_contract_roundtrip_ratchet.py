#!/usr/bin/env python3
"""Fast static pre-push check for the contract round-trip ratchet (FAR-3615).

The full contract round-trip gate (``backend/tests/integration/test_contract_roundtrip.py``,
CI job ``contract-roundtrip``) needs Postgres + the FastAPI app and so only runs
after a push. PRs 4677, 4739 and 4656 changed an API route handler without a
sample in the round-trip module and failed that slow gate.

This script is the fast local mirror. It starts no server and opens no
database. It parses source only:

* the changed API route files (``backend/src/farna/api/**``) for route
  decorators (``@router.get``, ``@router.post``, ``@router.put``,
  ``@router.delete``, ``@router.patch``, ``@router.api_route``), resolving a
  module-level router prefix and simple module string constants;
* the changed line ranges from ``git diff --unified=0 <base>...HEAD`` resolved
  to the enclosing handler functions (the same handler granularity the CI
  ratchet uses, so an untouched sibling route in the same module is not
  dragged in);
* the sampled route sets (``SAMPLED_ROUTES``, ``CONTRACT_SAMPLED_ROUTES``,
  ``REFUSAL_SAMPLED_ROUTES``, ``SHAPED_SAMPLED_ROUTES``, ``MACHINE_ONLY_ROUTES``)
  and the ``SAMPLE_PAYLOADS`` keys parsed from the round-trip test module by
  AST, plus the committed ``contract_roundtrip_baseline.json``.

A changed route handler fails when it has no round-trip case. Matching the CI
ratchet (``test_a_changed_handler_is_not_excused_by_the_baseline``), a baseline
entry does NOT excuse a CHANGED handler: the baseline only tolerates routes
that predate the mechanism and are untouched. A baseline-covered route whose
handler did not change is not examined here and passes.

A changed contract-only sample (``CONTRACT_SAMPLED_ROUTES``) must also still
have a ``SAMPLE_PAYLOADS`` entry.

Details the static parser deliberately approximates (documented, fail-closed):
a decorator path that cannot be resolved statically is reported as an
unresolved route and therefore fails until the sample/parser is updated; a
route decorator with ``include_in_schema=False`` is skipped (it is not in the
OpenAPI inventory the CI ratchet validates).

Usage::

    python scripts/run_check_contract_roundtrip_ratchet.py
    python scripts/run_check_contract_roundtrip_ratchet.py --base origin/main
    python scripts/run_check_contract_roundtrip_ratchet.py --repo-root /path/to/checkout

Exit 0 when no backend API route changed or every changed route has a case;
1 when a changed route lacks a sample or git/parse failed; 2 on usage error.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

API_SOURCE_PREFIX = "backend/src/farna/api/"
TEST_MODULE_REL = "backend/tests/integration/test_contract_roundtrip.py"
BASELINE_REL = "backend/tests/architecture/contract_roundtrip_baseline.json"

ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace"})
ROUTE_SAMPLE_COLLECTIONS = (
    "SAMPLED_ROUTES",
    "CONTRACT_SAMPLED_ROUTES",
    "REFUSAL_SAMPLED_ROUTES",
    "SHAPED_SAMPLED_ROUTES",
)
CONTRACT_ONLY_COLLECTION = "CONTRACT_SAMPLED_ROUTES"
MACHINE_ONLY_COLLECTION = "MACHINE_ONLY_ROUTES"

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$")


@dataclass(frozen=True)
class StaticRoute:
    """One route decorator on a handler function in a changed API module."""

    method: str
    path: str
    handler: str
    file: str
    start_line: int
    end_line: int

    @property
    def route_id(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True)
class RoundtripSamples:
    """The statically parsed coverage declarations from the round-trip module."""

    covered: frozenset[str]
    contract_only: frozenset[str]
    baseline: frozenset[str]
    payload_keys: frozenset[str]


class ContractRatchetError(RuntimeError):
    """A git/parse failure that must fail the gate rather than skip it."""


def _string_constant(node: ast.AST | None, consts: dict[str, str]) -> str | None:
    """Resolve a string literal, a simple module string constant, or ``+`` of them."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_constant(node.left, consts)
        right = _string_constant(node.right, consts)
        if left is not None and right is not None:
            return left + right
    return None


def _target_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    return None


def _assignment_value(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.AnnAssign):
        return node.value
    if isinstance(node, ast.Assign):
        return node.value
    return None


def _route_dict_entry(node: ast.Dict, consts: dict[str, str]) -> tuple[str, str] | None:
    """``(method, path)`` from a sample dict literal, or ``None`` when absent."""
    values: dict[str, ast.AST] = {}
    for key, value in zip(node.keys, node.values, strict=False):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            values[key.value] = value
    method = _string_constant(values.get("method"), consts)
    path = _string_constant(values.get("path"), consts)
    if method is None or path is None:
        return None
    return method.lower(), path


def _route_entries_from_node(node: ast.AST | None, consts: dict[str, str], route_env: dict[str, tuple[str, str]]) -> list[tuple[str, str]]:
    """Walk a route-collection expression and return ``(method, path)`` pairs."""
    if node is None:
        return []
    if isinstance(node, ast.Dict):
        entry = _route_dict_entry(node, consts)
        return [entry] if entry is not None else []
    if isinstance(node, ast.Tuple | ast.List):
        entries: list[tuple[str, str]] = []
        for element in node.elts:
            entries.extend(_route_entries_from_node(element, consts, route_env))
        return entries
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _route_entries_from_node(node.left, consts, route_env) + _route_entries_from_node(node.right, consts, route_env)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"tuple", "list", "frozenset", "set"} and node.args:
        return _route_entries_from_node(node.args[0], consts, route_env)
    if isinstance(node, ast.Name):
        return list(route_env.get(node.id, ()))
    return []


def _machine_route_strings(node: ast.AST | None) -> list[str]:
    if node is None:
        return []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Set | ast.Tuple | ast.List):
        return [element.value for element in node.elts if isinstance(element, ast.Constant) and isinstance(element.value, str)]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
        return _machine_route_strings(node.args[0])
    return []


def _dict_keys_from_node(node: ast.AST | None, key_env: dict[str, frozenset[str]]) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return set(key_env.get(node.id, ()))
    if isinstance(node, ast.Dict):
        keys: set[str] = set()
        for key, value in zip(node.keys, node.values, strict=False):
            if key is None:
                keys.update(_dict_keys_from_node(value, key_env))
            elif isinstance(key, ast.Constant) and isinstance(key.value, str):
                keys.add(key.value)
        return keys
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
        return _dict_keys_from_node(node.args[0], key_env)
    return set()


def parse_roundtrip_samples(test_module_text: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Return ``(covered_route_ids, contract_only_route_ids, sample_payload_keys)``.

    Parses the module AST only - it never imports the test module (which imports
    httpx/sqlalchemy and the whole app).
    """
    tree = ast.parse(test_module_text)
    consts: dict[str, str] = {}
    route_env: dict[str, list[tuple[str, str]]] = {}
    machine_routes: set[str] = set()
    key_env: dict[str, frozenset[str]] = {}
    covered: set[str] = set()
    contract_only: set[str] = set()
    payload_keys: set[str] = set()

    for node in tree.body:
        name = _target_name(node)
        if name is None:
            continue
        value = _assignment_value(node)
        if value is None:
            continue
        simple = _string_constant(value, consts)
        if simple is not None and isinstance(value, ast.Constant | ast.BinOp):
            consts[name] = simple
        if name in ROUTE_SAMPLE_COLLECTIONS:
            entries = _route_entries_from_node(value, consts, route_env)
            route_env[name] = entries
            ids = {f"{method} {path}" for method, path in entries}
            covered.update(ids)
            if name == CONTRACT_ONLY_COLLECTION:
                contract_only.update(ids)
        elif name == MACHINE_ONLY_COLLECTION:
            machine_routes.update(_machine_route_strings(value))
        elif name == "SAMPLE_PAYLOADS":
            payload_keys.update(_dict_keys_from_node(value, key_env))

    # ALL_SAMPLED_ROUTES (SAMPLED_ROUTES + CONTRACT_SAMPLED_ROUTES) is folded into
    # `covered` by the loop above because both contributing collections were seen;
    # the machine-only set is added for parity with `_covered_route_ids`.
    covered.update(machine_routes)
    if not covered:
        raise ContractRatchetError("could not parse any sampled routes from test_contract_roundtrip.py (parser returned nothing)")
    return frozenset(covered), frozenset(contract_only), frozenset(payload_keys)


def _module_source_path(repo_root: Path, module: str, relpath: str) -> Path | None:
    if module.startswith("farna."):
        candidate = repo_root / "backend" / "src" / (module.replace(".", "/") + ".py")
        return candidate if candidate.is_file() else None
    if not module:
        return None
    return None


def _literal_module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level literal string constants (direct constants only)."""
    consts: dict[str, str] = {}
    for node in tree.body:
        name = _target_name(node)
        value = _assignment_value(node)
        if name is None or value is None:
            continue
        resolved = _string_constant(value, consts)
        if resolved is not None and isinstance(value, ast.Constant | ast.BinOp):
            consts[name] = resolved
    return consts


def _imported_string_constants(tree: ast.Module, repo_root: Path | None, relpath: str) -> dict[str, str]:
    """Simple ``from ... import NAME`` string constants resolved from source AST."""
    if repo_root is None:
        return {}
    resolved: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        module_path = _module_source_path(repo_root, module, relpath)
        if module_path is None:
            continue
        try:
            imported_tree = ast.parse(module_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        imported_consts = _literal_module_constants(imported_tree)
        for alias in node.names:
            if alias.name in imported_consts:
                resolved[alias.asname or alias.name] = imported_consts[alias.name]
    return resolved


def _module_string_constants(tree: ast.Module, repo_root: Path | None = None, relpath: str = "") -> dict[str, str]:
    consts: dict[str, str] = {}
    if repo_root is not None:
        consts.update(_imported_string_constants(tree, repo_root, relpath))
    consts.update(_literal_module_constants(tree))
    return consts


def _router_prefixes(tree: ast.Module, consts: dict[str, str]) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for node in tree.body:
        name = _target_name(node)
        value = _assignment_value(node)
        if name is None or not isinstance(value, ast.Call):
            continue
        func = value.func
        func_name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if "router" not in func_name.lower():
            continue
        prefix: str | None = ""
        for keyword in value.keywords:
            if keyword.arg == "prefix":
                prefix = _string_constant(keyword.value, consts)
        if prefix is None:
            prefix = "<unresolved-prefix>"
        prefixes[name] = prefix
    return prefixes


def _join_route_path(prefix: str, path: str) -> str:
    if prefix in {"", "/"}:
        return path or "/"
    if not path:
        return prefix
    if path.startswith("/"):
        return prefix.rstrip("/") + path
    return prefix.rstrip("/") + "/" + path


_PATH_CONVERTER_RE = re.compile(r"\{([^{}:]+):[^}]+\}")


def _normalise_route_path(path: str) -> str:
    """Strip Starlette converters (``{slug:path}`` -> ``{slug}``) to match OpenAPI."""
    return _PATH_CONVERTER_RE.sub(r"{\1}", path)


def _decorator_routes(dec: ast.Call, consts: dict[str, str], prefixes: dict[str, str]) -> list[tuple[str, str]]:
    assert isinstance(dec.func, ast.Attribute)
    attr = dec.func.attr
    receiver = dec.func.value
    receiver_name = receiver.id if isinstance(receiver, ast.Name) else ""
    prefix = prefixes.get(receiver_name, "")
    include_in_schema = True
    path_node: ast.AST | None = dec.args[0] if dec.args else None
    methods_arg: ast.AST | None = None
    for keyword in dec.keywords:
        if keyword.arg == "path":
            path_node = keyword.value
        elif keyword.arg == "include_in_schema":
            if isinstance(keyword.value, ast.Constant) and keyword.value.value is False:
                include_in_schema = False
        elif keyword.arg == "methods":
            methods_arg = keyword.value
    if not include_in_schema:
        return []
    raw_path = _string_constant(path_node, consts)
    if raw_path is None:
        raw_path = f"<unresolved:{ast.unparse(path_node) if path_node is not None else 'missing'}>"
    methods = ([m.lower() for m in _machine_route_strings(methods_arg)] or ["get"]) if attr == "api_route" else [attr.lower()]
    full_path = _normalise_route_path(_join_route_path(prefix, raw_path))
    return [(method, full_path) for method in methods]


def extract_static_routes(source: str, relpath: str, repo_root: Path | None = None) -> list[StaticRoute]:
    """Parse one API module and return its route decorators (raises SyntaxError)."""
    tree = ast.parse(source, filename=relpath)
    consts = _module_string_constants(tree, repo_root, relpath)
    prefixes = _router_prefixes(tree, consts)
    routes: list[StaticRoute] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        active = [dec for dec in node.decorator_list if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in ROUTE_METHODS | {"api_route"}]
        if not active:
            continue
        start_line = min([dec.lineno for dec in active] + [node.lineno])
        end_line = node.end_lineno or node.lineno
        for dec in active:
            for method, full_path in _decorator_routes(dec, consts, prefixes):
                routes.append(StaticRoute(method=method, path=full_path, handler=node.name, file=relpath, start_line=start_line, end_line=end_line))
    return routes


def diff_line_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """New-file changed line ranges per path from a ``git diff --unified=0``."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        match = _DIFF_FILE_RE.match(line)
        if match:
            current = match.group(1)
            ranges.setdefault(current, [])
            continue
        if line.startswith("+++ /dev/null"):
            current = None
            continue
        hunk = _HUNK_RE.match(line)
        if hunk is None or current is None:
            continue
        start = int(hunk.group(1))
        count = int(hunk.group(2) or 1)
        if count == 0:
            ranges[current].append((start, start))
            ranges[current].append((start + 1, start + 1))
        else:
            ranges[current].append((start, start + count - 1))
    return {path: spans for path, spans in ranges.items() if spans}


def changed_routes_from_diff(diff_text: str, sources: dict[str, str], repo_root: Path | None = None) -> list[StaticRoute]:
    """Routes whose handler function overlaps a changed line range.

    *sources* maps a changed repo-relative API path to its current file text.
    A changed file with no parsed hunk (e.g. a mode-only change) fails closed:
    every route handler in the file is treated as changed.
    """
    ranges = diff_line_ranges(diff_text)
    changed: list[StaticRoute] = []
    for relpath, source in sorted(sources.items()):
        routes = extract_static_routes(source, relpath, repo_root)
        file_ranges = ranges.get(relpath)
        if not file_ranges:
            changed.extend(routes)
            continue
        for route in routes:
            overlaps = any(span_start <= route.end_line and span_end >= route.start_line for span_start, span_end in file_ranges)
            if overlaps:
                changed.append(route)
    return changed


def ratchet_findings(
    changed_routes: list[StaticRoute],
    covered: frozenset[str],
    contract_only: frozenset[str],
    payload_keys: frozenset[str],
    baseline: frozenset[str],
) -> list[str]:
    """Findings for changed route handlers with no round-trip sample."""
    findings: list[str] = []
    for route in changed_routes:
        route_id = route.route_id
        if route_id in covered:
            if route_id in contract_only and route.path not in payload_keys:
                findings.append(f"{route_id} (handler {route.handler} in {route.file} changed): contract-only sample has no SAMPLE_PAYLOADS entry")
            continue
        if route_id in baseline:
            findings.append(f"{route_id} (handler {route.handler} in {route.file} changed): no round-trip case; contract_roundtrip_baseline.json only excuses unchanged routes (matching test_contract_roundtrip.py)")
        else:
            findings.append(f"{route_id} (handler {route.handler} in {route.file} changed): no round-trip case in test_contract_roundtrip.py; add it to SAMPLED_ROUTES/CONTRACT_SAMPLED_ROUTES/REFUSAL_SAMPLED_ROUTES/SHAPED_SAMPLED_ROUTES")
    return findings


def load_samples(repo_root: Path) -> RoundtripSamples:
    test_module = repo_root / TEST_MODULE_REL
    baseline_path = repo_root / BASELINE_REL
    try:
        text = test_module.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContractRatchetError(f"cannot read {TEST_MODULE_REL}: {exc}") from exc
    try:
        covered, contract_only, payload_keys = parse_roundtrip_samples(text)
    except SyntaxError as exc:
        raise ContractRatchetError(f"cannot parse {TEST_MODULE_REL}: {exc}") from exc
    try:
        baseline_payload = json.loads(baseline_path.read_text(encoding="utf-8"))
        baseline = frozenset(str(route) for route in baseline_payload["uncovered_routes"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ContractRatchetError(f"cannot read {BASELINE_REL}: {exc}") from exc
    return RoundtripSamples(covered=covered, contract_only=contract_only, baseline=baseline, payload_keys=payload_keys)


def _git(repo_root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ContractRatchetError(f"git {' '.join(args)} failed: {detail or 'exit ' + str(completed.returncode)}")
    return completed.stdout


def changed_api_files(repo_root: Path, base: str) -> list[str]:
    output = _git(repo_root, "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD", "--", API_SOURCE_PREFIX)
    return [line.strip() for line in output.splitlines() if line.strip().startswith(API_SOURCE_PREFIX) and line.strip().endswith(".py")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast static pre-push contract round-trip ratchet check.")
    parser.add_argument("--base", default="origin/main", help="Base ref to diff against (default: origin/main).")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root to check (default: this checkout).")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    try:
        api_files = changed_api_files(repo_root, args.base)
        if not api_files:
            print("contract-roundtrip-ratchet: no changed API route files — nothing to check")
            return 0
        samples = load_samples(repo_root)
        sources: dict[str, str] = {}
        for relpath in api_files:
            path = repo_root / relpath
            if path.exists():
                sources[relpath] = path.read_text(encoding="utf-8")
        diff_text = _git(repo_root, "diff", "--unified=0", "--no-color", f"{args.base}...HEAD", "--", *api_files)
        changed_routes = changed_routes_from_diff(diff_text, sources, repo_root)
    except (ContractRatchetError, SyntaxError, OSError) as exc:
        print(f"contract-roundtrip-ratchet: FAILED - {exc}", file=sys.stderr)
        return 1

    if not changed_routes:
        print(f"contract-roundtrip-ratchet: {len(api_files)} changed API file(s), no route handler changed — nothing to check")
        return 0

    findings = ratchet_findings(changed_routes, samples.covered, samples.contract_only, samples.payload_keys, samples.baseline)
    if findings:
        print("contract-roundtrip-ratchet: FAILED - changed route handler(s) without a round-trip case:", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding}", file=sys.stderr)
        print(
            "\nAdd a deterministic sample in backend/tests/integration/test_contract_roundtrip.py (SAMPLED_ROUTES / CONTRACT_SAMPLED_ROUTES / REFUSAL_SAMPLED_ROUTES / SHAPED_SAMPLED_ROUTES) and a SAMPLE_PAYLOADS entry where required.",
            file=sys.stderr,
        )
        return 1
    print(f"contract-roundtrip-ratchet: OK - {len(changed_routes)} changed route handler(s) have a round-trip case")
    return 0


if __name__ == "__main__":
    sys.exit(main())
