"""Architecture test: the SCIM conformance matrix and its cited tests stay truthful.

FAR-3238 publishes ``docs/scim/conformance-matrix.yaml`` as the machine-readable
record of what this build implements, partially implements or deliberately does
not support against RFC 7643 and RFC 7644, plus a readable companion at
``docs/scim/conformance-matrix.md``. This guard is structural, not a conformance
run: it loads the matrix, checks the required sections and statuses, proves every
cited ``path::test`` or ``path::Class::test`` resolves to a real non-skipped and
non-xfail test using AST parsing, proves the companion stays in sync, and scans
the SCIM test corpus for documented known-defect markers that must not return.

Documented known-defect scanner patterns:

* ``deactivated-user-asserted-active`` - a SCIM test asserts
  ``user.active is True`` or describes DELETE as a hard delete, pinning the old
  wrong behaviour where a deprovisioned user was reported active.
* ``invalid-schema-asserted-201`` - a test about an invalid, unknown, wrong or
  mismatching schema expects HTTP 201; the conformant contract is 400
  ``invalidValue``.
* ``group-invalid-member-accepted`` - a test about an invalid group member
  expects HTTP 200 or 201; invalid members must be rejected as 400.
* ``bare-token-filter`` - a 2xx filter request uses a literal ``filter=`` value
  with no SCIM operator/logical grammar, pinning the old raw substring search.
* ``spc-filter-claim-without-grammar`` - ServiceProviderConfig tests assert
  ``filter`` is supported while the SCIM corpus carries no filter-grammar and
  rejection proof, pinning an unbacked capability claim.

It never contacts a live server and is fast and hermetic.
"""

from __future__ import annotations

import ast
import re
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
MATRIX_PATH = REPO_ROOT / "docs" / "scim" / "conformance-matrix.yaml"
COMPANION_PATH = REPO_ROOT / "docs" / "scim" / "conformance-matrix.md"

VALID_STATUSES = frozenset({"implemented", "partial", "not_supported"})
REQUIRED_STANDARDS = frozenset({"RFC 7643", "RFC 7644"})
REQUIRED_ROW_IDS = frozenset(
    {
        "rfc7643-resource-schemas",
        "rfc7643-attributes",
        "rfc7643-extension",
        "rfc7643-meta",
        "rfc7644-discovery",
        "rfc7644-authentication",
        "rfc7644-filtering",
        "rfc7644-sorting",
        "rfc7644-pagination",
        "rfc7644-create",
        "rfc7644-read",
        "rfc7644-replace",
        "rfc7644-patch",
        "rfc7644-delete",
        "rfc7644-bulk",
        "rfc7644-etag",
        "rfc7644-errors",
        "rfc7644-media-types",
        "rfc7644-me",
        "rfc7644-search",
        "rfc7644-change-password",
        "rfc7644-per-tenant-tokens",
        "deployment-frontdoor-routing",
        "deployment-native-single-port",
    }
)
REQUIRED_NON_GOAL_IDS = frozenset(
    {
        "bulk",
        "sorting",
        "etag",
        "me",
        "search",
        "password-change",
        "per-tenant-tokens",
    }
)
REQUIRED_KNOWN_GAP_IDS = frozenset(
    {
        "emails-filter-secondary",
        "manager-ref-not-echoed",
        "mixed-case-keys-not-remapped",
        "single-port-spa-fallback",
    }
)

SCIM_TEST_ROOTS = (
    Path("backend/tests/unit/scim"),
    Path("backend/tests/integration/scim"),
)
SCIM_TEST_FILES = (
    Path("backend/tests/unit/api/test_scim_route_branch.py"),
    Path("backend/tests/unit/db/crud/test_scim.py"),
    Path("backend/tests/bdd/steps/test_scim_provisioning.py"),
)
REQUIRED_SCANNED_PATHS = frozenset(
    {
        "backend/tests/unit/scim/test_scim_provisioning.py",
        "backend/tests/unit/scim/test_scim_filter.py",
        "backend/tests/unit/api/test_scim_route_branch.py",
        "backend/tests/unit/db/crud/test_scim.py",
        "backend/tests/bdd/steps/test_scim_provisioning.py",
        "backend/tests/integration/scim/test_scim_postgres_conformance.py",
    }
)

_SKIP_MARKERS = frozenset({"skip", "skipif", "xfail"})
_STATUS_2XX = re.compile(r"assert[^\n]*\b(?:200|201)\b")
_STATUS_201 = re.compile(r"assert[^\n]*\b201\b")
_OPERATOR = re.compile(r"\b(?:eq|ne|co|sw|ew|pr|and|or|not)\b", re.IGNORECASE)
_QUERY_FILTER_LITERAL = re.compile(r"[?&]filter=(?P<expression>[^&]*)")
_ACTIVE_TRUE_ASSERTION = re.compile(r"(?<![\w.])user\.active\s+is\s+True\b")
_HARD_DELETE_MARKER = re.compile(r"\bdelete\s+is\s+hard-delete\b|\bhard-delete\b", re.IGNORECASE)
_SPC_FILTER_CLAIM = re.compile(
    r"""(?:(?:\[["']filter["']\]|["']filter["'])\s*(?:==|:)\s*\{[^}]*["']supported["']\s*:\s*True)"""
    r"""|(?:\[["']filter["']\]\[["']supported["']\]\s+is\s+True)"""
)


def _load_matrix() -> dict[str, Any]:
    assert MATRIX_PATH.is_file(), f"missing SCIM conformance matrix at {MATRIX_PATH}"
    loaded = yaml.safe_load(MATRIX_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "conformance-matrix.yaml root must be a mapping"
    return loaded


def _matrix_rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = data.get("rows")
    assert isinstance(rows, list), "conformance-matrix.yaml must declare a rows list"
    assert rows, "conformance-matrix.yaml must declare at least one row"
    for row in rows:
        assert isinstance(row, dict), f"matrix row must be a mapping, got {row!r}"
    return rows


def _rows_by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    rows_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_id = row.get("id")
        assert isinstance(row_id, str), f"matrix row id must be a string, got {row_id!r}"
        assert row_id, "matrix row id must not be blank"
        assert row_id not in rows_by_id, f"duplicate matrix row id {row_id!r}"
        rows_by_id[row_id] = row
    return rows_by_id


# ── Matrix structure, statuses, non-goals and known gaps ─────────────


def test_matrix_has_required_sections_and_valid_statuses() -> None:
    data = _load_matrix()
    assert data.get("matrix_version") == 1, "matrix_version must be 1"
    rows = _matrix_rows(data)
    _rows_by_id(rows)

    required_keys = {"id", "standard", "section", "requirement", "status", "tests", "note"}
    for row in rows:
        missing = required_keys - set(row)
        assert not missing, f"matrix row {row.get('id')!r} is missing keys {sorted(missing)}"
        for key in ("id", "standard", "section", "requirement", "note"):
            value = row[key]
            assert isinstance(value, str), f"matrix row {row.get('id')!r} field {key!r} must be a string"
            assert value.strip(), f"matrix row {row.get('id')!r} field {key!r} must not be blank"
        status = row["status"]
        assert status in VALID_STATUSES, f"matrix row {row['id']!r} has invalid status {status!r}"
        tests = row["tests"]
        assert isinstance(tests, list), f"matrix row {row['id']!r} tests must be a list"
        for ref in tests:
            assert isinstance(ref, str), f"matrix row {row['id']!r} test reference must be a string"
            assert ref.strip(), f"matrix row {row['id']!r} has a blank test reference"
        if status != "not_supported":
            assert tests, f"matrix row {row['id']!r} is {status} but has no proving test"

    row_ids = {row["id"] for row in rows}
    missing_ids = REQUIRED_ROW_IDS - row_ids
    assert not missing_ids, f"conformance matrix is missing required sections: {sorted(missing_ids)}"
    standards = {row["standard"] for row in rows}
    missing_standards = REQUIRED_STANDARDS - standards
    assert not missing_standards, f"conformance matrix is missing standards: {sorted(missing_standards)}"


def test_declared_non_goals_are_not_marked_implemented() -> None:
    data = _load_matrix()
    rows = _matrix_rows(data)
    rows_by_id = _rows_by_id(rows)
    non_goals = data.get("non_goals")
    assert isinstance(non_goals, list), "conformance-matrix.yaml must declare a non_goals list"
    assert non_goals, "conformance-matrix.yaml must declare at least one non-goal"

    seen: set[str] = set()
    for non_goal in non_goals:
        assert isinstance(non_goal, dict), f"non_goal must be a mapping, got {non_goal!r}"
        non_goal_id = non_goal.get("id")
        assert isinstance(non_goal_id, str), f"non_goal id must be a string, got {non_goal_id!r}"
        assert non_goal_id not in seen, f"duplicate non_goal id {non_goal_id!r}"
        seen.add(non_goal_id)
        row_id = non_goal.get("row")
        assert isinstance(row_id, str), f"non_goal {non_goal_id!r} must name a row"
        row = rows_by_id.get(row_id)
        assert row is not None, f"non_goal {non_goal_id!r} names unknown row {row_id!r}"
        assert row["status"] == "not_supported", f"non_goal {non_goal_id!r} must not be marked {row['status']!r}"
        summary = non_goal.get("summary")
        assert isinstance(summary, str), f"non_goal {non_goal_id!r} must have a summary"
        assert summary.strip(), f"non_goal {non_goal_id!r} summary must not be blank"

    missing_non_goals = REQUIRED_NON_GOAL_IDS - seen
    assert not missing_non_goals, f"conformance matrix is missing required non-goals: {sorted(missing_non_goals)}"
    declared_not_supported = {row["id"] for row in rows if row["status"] == "not_supported"}
    non_goal_rows = {non_goal["row"] for non_goal in non_goals}
    assert declared_not_supported == non_goal_rows, "every not_supported row must be listed in non_goals and every non_goal row must be not_supported"


def test_declared_known_gaps_are_partial_rows() -> None:
    data = _load_matrix()
    rows = _matrix_rows(data)
    rows_by_id = _rows_by_id(rows)
    known_gaps = data.get("known_gaps")
    assert isinstance(known_gaps, list), "conformance-matrix.yaml must declare a known_gaps list"
    assert known_gaps, "conformance-matrix.yaml must declare at least one known gap"

    seen: set[str] = set()
    for gap in known_gaps:
        assert isinstance(gap, dict), f"known gap must be a mapping, got {gap!r}"
        gap_id = gap.get("id")
        assert isinstance(gap_id, str), f"known gap id must be a string, got {gap_id!r}"
        assert gap_id not in seen, f"duplicate known gap id {gap_id!r}"
        seen.add(gap_id)
        row_id = gap.get("row")
        assert isinstance(row_id, str), f"known gap {gap_id!r} must name a row"
        row = rows_by_id.get(row_id)
        assert row is not None, f"known gap {gap_id!r} names unknown row {row_id!r}"
        assert row["status"] == "partial", f"known gap {gap_id!r} must point at a partial row, got {row['status']!r}"
        summary = gap.get("summary")
        assert isinstance(summary, str), f"known gap {gap_id!r} must have a summary"
        assert summary.strip(), f"known gap {gap_id!r} summary must not be blank"

    missing_gaps = REQUIRED_KNOWN_GAP_IDS - seen
    assert not missing_gaps, f"conformance matrix is missing required known gaps: {sorted(missing_gaps)}"


def _companion_sections(text: str) -> dict[str, tuple[str, str]]:
    heading = re.compile(r"^### ([a-z0-9-]+) \((implemented|partial|not_supported)\)$", flags=re.MULTILINE)
    matches = list(heading.finditer(text))
    sections: dict[str, tuple[str, str]] = {}
    for match in matches:
        start = match.end()
        next_section = re.search(r"^#{2,3} ", text[start:], flags=re.MULTILINE)
        end = start + next_section.start() if next_section else len(text)
        sections[match.group(1)] = (match.group(2), text[start:end])
    return sections


def _expected_summary(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int, int, int]]:
    statuses = ("implemented", "partial", "not_supported")
    counts: dict[str, list[int]] = {}
    for row in rows:
        bucket = counts.setdefault(row["standard"], [0, 0, 0, 0])
        bucket[statuses.index(row["status"])] += 1
        bucket[3] += 1
    expected: dict[str, tuple[int, int, int, int]] = {standard: (bucket[0], bucket[1], bucket[2], bucket[3]) for standard, bucket in counts.items()}
    expected["**Total**"] = (
        sum(bucket[0] for bucket in counts.values()),
        sum(bucket[1] for bucket in counts.values()),
        sum(bucket[2] for bucket in counts.values()),
        sum(bucket[3] for bucket in counts.values()),
    )
    return expected


def _companion_summary(text: str) -> dict[str, tuple[int, int, int, int]]:
    pattern = re.compile(
        r"^\|\s*(?P<standard>\*\*Total\*\*|[A-Za-z0-9][A-Za-z0-9 .-]*?)\s*"
        r"\|\s*(?P<implemented>\d+)\s*\|\s*(?P<partial>\d+)\s*\|"
        r"\s*(?P<not_supported>\d+)\s*\|\s*(?P<total>\d+)\s*\|$",
        flags=re.MULTILINE,
    )
    parsed: dict[str, tuple[int, int, int, int]] = {}
    for match in pattern.finditer(text):
        parsed[match.group("standard")] = (
            int(match.group("implemented")),
            int(match.group("partial")),
            int(match.group("not_supported")),
            int(match.group("total")),
        )
    return parsed


def test_companion_markdown_matches_matrix() -> None:
    data = _load_matrix()
    rows = _matrix_rows(data)
    assert COMPANION_PATH.is_file(), f"missing SCIM conformance companion at {COMPANION_PATH}"
    text = COMPANION_PATH.read_text(encoding="utf-8")

    sections = _companion_sections(text)
    expected_headings = {row["id"]: row["status"] for row in rows}
    actual_headings = {row_id: status for row_id, (status, _body) in sections.items()}
    assert actual_headings == expected_headings, f"companion Markdown headings out of sync with the matrix: actual={sorted(actual_headings)}, expected={sorted(expected_headings)}"
    for row in rows:
        _status, body = sections[row["id"]]
        for field in ("section", "requirement", "note"):
            expected_line = f"- **{field.capitalize()}:** {row[field]}"
            assert expected_line in body, f"companion Markdown row {row['id']!r} is missing {expected_line!r}"
        if row["tests"]:
            for ref in row["tests"]:
                assert f"`{ref}`" in body, f"companion Markdown row {row['id']!r} is missing cited test {ref!r}"
        else:
            assert "- **Proving tests:** none" in body, f"companion Markdown row {row['id']!r} should declare no proving tests"
    for non_goal in data["non_goals"]:
        marker = f"`{non_goal['id']}` (`{non_goal['row']}`)"
        assert marker in text, f"companion Markdown is missing non-goal {marker!r}"
    for gap in data["known_gaps"]:
        marker = f"`{gap['id']}` (`{gap['row']}`)"
        assert marker in text, f"companion Markdown is missing known gap {marker!r}"
    assert _companion_summary(text) == _expected_summary(rows), "companion summary-by-standard counts are out of sync with the matrix"


# ── Static test-reference resolution (path::test / path::Class::test) ─


def _contains_skip_marker(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Call):
        return _contains_skip_marker(expr.func)
    if isinstance(expr, ast.Attribute):
        return expr.attr in _SKIP_MARKERS
    if isinstance(expr, ast.Name):
        return expr.id in _SKIP_MARKERS
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_contains_skip_marker(element) for element in expr.elts)
    return False


def _module_has_skip_marker(tree: ast.Module) -> bool:
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            has_pytestmark = any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in statement.targets)
            if has_pytestmark and _contains_skip_marker(statement.value):
                return True
        if isinstance(statement, ast.AnnAssign):
            target = statement.target
            if isinstance(target, ast.Name) and target.id == "pytestmark" and statement.value is not None and _contains_skip_marker(statement.value):
                return True
    return False


def _body_has_pytest_skip_call(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Attribute) and func.attr in _SKIP_MARKERS and isinstance(func.value, ast.Name) and func.value.id == "pytest":
            return True
    return False


def _resolve_test_ref(ref: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    parts = ref.split("::")
    assert len(parts) in (2, 3), f"test reference {ref!r} must be path::test or path::Class::test"
    relative_path = parts[0]
    names = parts[1:]
    assert relative_path.endswith(".py"), f"test reference {ref!r} must name a Python test file"
    assert all(names), f"test reference {ref!r} has an empty test or class name"
    path = (REPO_ROOT / relative_path).resolve()
    assert path.is_file(), f"test reference {ref!r} points at a missing file"
    assert path.is_relative_to(REPO_ROOT.resolve()), f"test reference {ref!r} escapes the repository"

    tree = ast.parse(path.read_text(encoding="utf-8"))
    assert not _module_has_skip_marker(tree), f"test reference {ref!r} resolves inside a module marked skip/xfail"

    owner: ast.ClassDef | None = None
    if len(names) == 2:
        class_name, test_name = names
        owner = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name), None)
        assert owner is not None, f"test reference {ref!r} names missing class {class_name!r}"
        assert not any(_contains_skip_marker(decorator) for decorator in owner.decorator_list), f"test reference {ref!r} resolves inside a class marked skip/xfail"
        candidates = owner.body
    else:
        test_name = names[0]
        candidates = tree.body

    test = next((node for node in candidates if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == test_name), None)
    assert test is not None, f"test reference {ref!r} names missing test {test_name!r}"
    assert test.name.startswith("test_"), f"test reference {ref!r} does not name a test_ function"
    assert not any(_contains_skip_marker(decorator) for decorator in test.decorator_list), f"test reference {ref!r} resolves to a skipped or xfail test"
    assert not _body_has_pytest_skip_call(test), f"test reference {ref!r} body calls pytest.skip or pytest.xfail"
    return test


def test_every_cited_test_resolves_to_a_real_non_skipped_test() -> None:
    rows = _matrix_rows(_load_matrix())
    for row in rows:
        for ref in row["tests"]:
            test = _resolve_test_ref(ref)
            assert test.name.startswith("test_"), f"test reference {ref!r} did not resolve to a test_"


# ── Known-defect scanner over the SCIM test corpus ───────────────────


def _scim_test_sources() -> dict[str, str]:
    paths: set[Path] = set()
    for relative_root in SCIM_TEST_ROOTS:
        root = REPO_ROOT / relative_root
        assert root.is_dir(), f"missing SCIM test directory {root}"
        paths.update(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)
    for relative_file in SCIM_TEST_FILES:
        path = REPO_ROOT / relative_file
        assert path.is_file(), f"missing SCIM test file {path}"
        paths.add(path)
    return {path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8") for path in sorted(paths)}


def _test_function_segments(source: str) -> list[tuple[str, str, int]]:
    tree = ast.parse(source)
    segments: list[tuple[str, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            segments.append((node.name, ast.get_source_segment(source, node) or "", node.lineno))
    return segments


def _line_pattern_findings(sources: Mapping[str, str], pattern: re.Pattern[str], message: str) -> list[str]:
    findings: list[str] = []
    for path, source in sorted(sources.items()):
        for lineno, line in enumerate(source.splitlines(), 1):
            if pattern.search(line):
                findings.append(f"{path}:{lineno}: {message}")
    return findings


def _rule_deactivated_user_asserted_active(sources: Mapping[str, str]) -> list[str]:
    findings = _line_pattern_findings(sources, _ACTIVE_TRUE_ASSERTION, "deprovisioned user is asserted active")
    findings.extend(_line_pattern_findings(sources, _HARD_DELETE_MARKER, "SCIM delete is described as a hard delete"))
    return findings


def _rule_invalid_schema_asserted_201(sources: Mapping[str, str]) -> list[str]:
    findings: list[str] = []
    for path, source in sorted(sources.items()):
        for name, segment, lineno in _test_function_segments(source):
            lowered = name.lower()
            if "schema" not in lowered:
                continue
            if not re.search(r"invalid|unknown|wrong|mismatch", lowered):
                continue
            if _STATUS_201.search(segment):
                findings.append(f"{path}:{lineno}: {name} expects 201 for an invalid schema; the contract is 400 invalidValue")
    return findings


def _rule_group_invalid_member_accepted(sources: Mapping[str, str]) -> list[str]:
    findings: list[str] = []
    for path, source in sorted(sources.items()):
        for name, segment, lineno in _test_function_segments(source):
            lowered = name.lower()
            if "invalid" not in lowered or "member" not in lowered:
                continue
            if any(word in lowered for word in ("reject", "refus", "deny", "invalid_value")):
                continue
            if _STATUS_2XX.search(segment):
                findings.append(f"{path}:{lineno}: {name} accepts an invalid group member with a 2xx expectation; invalid members must be 400")
    return findings


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _filter_literals(test_node: ast.AST) -> list[str]:
    expressions: list[str] = []

    def _visit(current: ast.AST) -> None:
        if isinstance(current, ast.JoinedStr):
            return
        if isinstance(current, ast.Constant) and isinstance(current.value, str):
            for match in _QUERY_FILTER_LITERAL.finditer(current.value):
                expressions.append(match.group("expression"))
        if isinstance(current, ast.Call):
            for keyword in current.keywords:
                if keyword.arg != "params" or not isinstance(keyword.value, ast.Dict):
                    continue
                for key, value in zip(keyword.value.keys, keyword.value.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "filter" and isinstance(value, ast.Constant) and isinstance(value.value, str):
                        expressions.append(value.value)
        for child in ast.iter_child_nodes(current):
            _visit(child)

    _visit(test_node)
    return list(dict.fromkeys(expressions))


def _rule_bare_token_filter(sources: Mapping[str, str]) -> list[str]:
    findings: list[str] = []
    for path, source in sorted(sources.items()):
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")):
                continue
            segment = ast.get_source_segment(source, node) or ""
            if not _STATUS_2XX.search(segment):
                continue
            for raw_expression in _filter_literals(node):
                expression = urllib.parse.unquote_plus(raw_expression)
                if not expression.strip() or _OPERATOR.search(expression):
                    continue
                findings.append(f"{path}:{node.lineno}: {node.name} expects 2xx for a bare-token filter {expression.strip()!r} with no SCIM operator grammar")
    return findings


def _is_filter_rejection_context(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call) or _call_name(expr) not in {"raises", "assertRaises"}:
        return False
    candidates = [*expr.args, *(keyword.value for keyword in expr.keywords)]
    return any((isinstance(candidate, ast.Name) and candidate.id == "ScimFilterError") or (isinstance(candidate, ast.Attribute) and candidate.attr == "ScimFilterError") for candidate in candidates)


def _corpus_proves_filter_grammar_and_rejection(sources: Mapping[str, str]) -> bool:
    grammar_call_seen = False
    rejection_proof_seen = False
    for source in sources.values():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == "parse_user_filter":
                grammar_call_seen = True
            if isinstance(node, ast.With) and any(_is_filter_rejection_context(item.context_expr) for item in node.items):
                proof_in_body = any(isinstance(child, ast.Call) and _call_name(child) == "parse_user_filter" for statement in node.body for child in ast.walk(statement))
                if proof_in_body:
                    rejection_proof_seen = True
    return grammar_call_seen and rejection_proof_seen


def _rule_spc_filter_claim_without_grammar(sources: Mapping[str, str]) -> list[str]:
    claims: list[tuple[str, int]] = []
    for path, source in sorted(sources.items()):
        for lineno, line in enumerate(source.splitlines(), 1):
            if _SPC_FILTER_CLAIM.search(line):
                claims.append((path, lineno))
    if not claims:
        return []
    if _corpus_proves_filter_grammar_and_rejection(sources):
        return []
    return [f"{path}:{lineno}: ServiceProviderConfig advertises filter support without a filter-grammar and rejection proof in the SCIM test corpus" for path, lineno in claims]


@dataclass(frozen=True)
class _ScannerRule:
    name: str
    run: Callable[[Mapping[str, str]], list[str]]
    sample: str


_SCANNER_RULES: tuple[_ScannerRule, ...] = (
    _ScannerRule(
        name="deactivated-user-asserted-active",
        run=_rule_deactivated_user_asserted_active,
        sample=('def test_delete_deactivates_user():\n    assert user.active is True, "Expected user to still be active (delete is hard-delete)"\n'),
    ),
    _ScannerRule(
        name="invalid-schema-asserted-201",
        run=_rule_invalid_schema_asserted_201,
        sample=("def test_create_user_with_invalid_schema_returns_201():\n    assert resp.status_code == 201\n"),
    ),
    _ScannerRule(
        name="group-invalid-member-accepted",
        run=_rule_group_invalid_member_accepted,
        sample=("def test_create_group_invalid_member_is_accepted():\n    assert resp.status_code == 201\n"),
    ),
    _ScannerRule(
        name="bare-token-filter",
        run=_rule_bare_token_filter,
        sample=("def test_filter_by_email_substring_match():\n    resp = client.get('/scim/v2/Users?filter=alice@example.com')\n    assert resp.status_code == 200\n"),
    ),
    _ScannerRule(
        name="spc-filter-claim-without-grammar",
        run=_rule_spc_filter_claim_without_grammar,
        sample=('def test_service_provider_config_claims_filter_support():\n    assert data["filter"] == {"supported": True, "maxResults": 100}\n'),
    ),
)


@pytest.mark.parametrize("rule", _SCANNER_RULES, ids=[rule.name for rule in _SCANNER_RULES])
def test_scanner_catches_synthetic_sample_for_each_known_defect(rule: _ScannerRule) -> None:
    synthetic_sources = {"backend/tests/unit/scim/test_synthetic_sample.py": rule.sample}
    findings = rule.run(synthetic_sources)
    assert findings, f"scanner rule {rule.name!r} did not catch its documented known-defect synthetic sample"


def test_scanner_finds_no_known_defects_in_the_current_scim_tests() -> None:
    sources = _scim_test_sources()
    missing_paths = REQUIRED_SCANNED_PATHS - set(sources)
    assert not missing_paths, f"scanner did not load expected SCIM test paths: {sorted(missing_paths)}"
    findings: list[str] = []
    for rule in _SCANNER_RULES:
        findings.extend(rule.run(sources))
    assert not findings, "documented SCIM known-defect marker returned:\n" + "\n".join(findings)


def test_bare_token_filter_rule_scans_params_literals_and_skips_interpolated_filters() -> None:
    params_literal = "def test_filter_by_params_literal():\n    resp = client.get('/scim/v2/Users', params={'filter': 'alice@example.com'})\n    assert resp.status_code == 200\n"
    assert _rule_bare_token_filter({"backend/tests/unit/scim/test_synthetic.py": params_literal})
    params_with_operator = "def test_filter_by_params_operator():\n    resp = client.get('/scim/v2/Users', params={'filter': 'userName eq \"alice\"'})\n    assert resp.status_code == 200\n"
    assert _rule_bare_token_filter({"backend/tests/unit/scim/test_synthetic.py": params_with_operator}) == []
    interpolated_url = "def test_filter_fstring_url():\n    expression = 'userName eq \"alice\"'\n    resp = client.get(f'/scim/v2/Users?filter={expression}')\n    assert resp.status_code == 200\n"
    assert _rule_bare_token_filter({"backend/tests/unit/scim/test_synthetic.py": interpolated_url}) == []
    interpolated_params = "def test_filter_fstring_params():\n    expression = 'userName eq \"alice\"'\n    resp = client.get('/scim/v2/Users', params={'filter': f'userName eq \"{expression}\"'})\n    assert resp.status_code == 200\n"
    assert _rule_bare_token_filter({"backend/tests/unit/scim/test_synthetic.py": interpolated_params}) == []


def test_spc_filter_claim_requires_real_grammar_and_rejection_proof() -> None:
    claim = 'def test_service_provider_config_claims_filter_support():\n    assert data["filter"] == {"supported": True, "maxResults": 100}\n'
    substring_only = claim + 'def test_mentions_names_only():\n    """parse_user_filter ScimFilterError"""\n'
    assert _rule_spc_filter_claim_without_grammar({"backend/tests/unit/scim/test_synthetic.py": substring_only})
    call_without_rejection = claim + "def test_calls_parser():\n    parse_user_filter(filter_text)\n"
    assert _rule_spc_filter_claim_without_grammar({"backend/tests/unit/scim/test_synthetic.py": call_without_rejection})
    proof = "def test_filter_rejects_bad_grammar():\n    with pytest.raises(ScimFilterError):\n        parse_user_filter(filter_text)\n"
    sources = {
        "backend/tests/unit/scim/test_discovery.py": claim,
        "backend/tests/unit/scim/test_filter.py": proof,
    }
    assert _rule_spc_filter_claim_without_grammar(sources) == []
