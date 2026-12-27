"""Architecture gate for the OBS-06 conditional raw-store contract.

Beta observation capture is metadata and configuration only. This gate keeps
that absence executable and makes any future raw capture store fail closed
unless the same major change declares its separate break-glass contract.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from farna.auth.permissions import PERMISSIONS

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BACKEND_ROOT = REPO_ROOT / "backend" / "src" / "farna"

_RAW_MARKERS = frozenset({"raw", "unredacted"})
_NARROW_STORE_MARKERS = frozenset({"capture", "captures", "observation", "observations", "trace", "traces", "transcript", "transcripts", "store", "stores"})
_BROAD_STORE_MARKERS = _NARROW_STORE_MARKERS | frozenset(
    {
        "output",
        "outputs",
        "payload",
        "payloads",
        "archive",
        "archives",
        "blob",
        "blobs",
        "sink",
        "sinks",
        "log",
        "logs",
        "content",
        "contents",
        "data",
        "record",
        "records",
    }
)
_NON_STORE_MARKERS = frozenset({"error", "errors", "exception", "denied", "deny", "forbidden", "rejected", "refused", "invalid", "not", "allowed"})
_NON_STORE_SUFFIXES = frozenset({"request", "response", "command", "event", "marker", "markers", "error", "exception"})
# These are the shipped redacted read keys. A break-glass raw-store key must
# never be one of them (OBS-04 redacted operator-view key is cross-area).
_OPERATOR_VIEW_KEYS = frozenset({"evidence.read", "observability.view"})
_OPERATOR_VIEW_KEY_PATTERN = re.compile(r"operator[._-]?view|redact", re.IGNORECASE)
_IDENT_SPLIT = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]+$")
_CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([A-Za-z0-9_.]+)", re.IGNORECASE)
_BREAK_GLASS_KEY = re.compile(r"^[a-z][a-z0-9_.-]*break[_-]?glass[a-z0-9_.-]*$", re.IGNORECASE)
_TIME_BOUND_PHRASES = ("time bound", "expires at", "expires", "expiry", "ttl", "max age", "max duration", "valid until")


@dataclass(frozen=True, slots=True)
class RawStoreDeclaration:
    """One production declaration that names a raw capture/observation store."""

    path: Path
    symbol: str
    kind: str


def _identifier_token_list(name: str) -> list[str]:
    spaced = _CAMEL_BOUNDARY.sub("_", name)
    return [token for token in _IDENT_SPLIT.split(spaced.lower()) if token]


def _identifier_tokens(name: str) -> set[str]:
    return set(_identifier_token_list(name))


def _is_raw_store_identifier(name: str, *, broad: bool = False) -> bool:
    tokens = _identifier_tokens(name)
    if tokens & _NON_STORE_MARKERS:
        return False
    token_list = _identifier_token_list(name)
    if token_list and token_list[-1] in _NON_STORE_SUFFIXES:
        return False
    store_markers = _BROAD_STORE_MARKERS if broad else _NARROW_STORE_MARKERS
    return bool(tokens & _RAW_MARKERS) and bool(tokens & store_markers)


def _is_simple_identifier(value: str) -> bool:
    return _SIMPLE_IDENTIFIER.fullmatch(value) is not None


def _literal_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Assign):
        targets: list[ast.expr] = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        return set()
    return {target.id for target in targets if isinstance(target, ast.Name)}


def _declared_names(tree: ast.AST) -> list[tuple[str, str]]:
    names: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            names.append(("class", node.name))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and "__tablename__" in _target_names(node):
            table_name = _literal_str(node.value)
            if table_name is not None:
                names.append(("table", table_name))
        elif isinstance(node, ast.Call):
            if _call_name(node.func) in {"create_table", "Table", "table"} and node.args:
                table_name = _literal_str(node.args[0])
                if table_name is not None:
                    names.append(("table", table_name))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _is_simple_identifier(node.value):
                names.append(("constant", node.value))
            for match in _CREATE_TABLE.finditer(node.value):
                names.append(("sql_table", match.group(1)))
    return names


def _iter_python_files(backend_root: Path) -> Iterable[Path]:
    seen: set[Path] = set()
    for path in backend_root.rglob("*.py"):
        if path not in seen:
            seen.add(path)
            yield path


def find_raw_store_declarations(backend_root: Path) -> list[RawStoreDeclaration]:
    """Return every production declaration naming a raw capture/observation store."""
    findings: list[RawStoreDeclaration] = []
    for path in _iter_python_files(backend_root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _is_raw_store_identifier(path.stem, broad=True):
            findings.append(RawStoreDeclaration(path=path, symbol=path.stem, kind="filename"))
        for kind, name in _declared_names(tree):
            broad = kind in {"class", "table", "sql_table"}
            if _is_raw_store_identifier(name, broad=broad):
                findings.append(RawStoreDeclaration(path=path, symbol=name, kind=kind))
    return findings


def _source_terms(tree: ast.AST) -> set[str]:
    terms: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            terms.add(node.id)
        elif isinstance(node, ast.Attribute):
            terms.add(node.attr)
        elif isinstance(node, ast.arg):
            terms.add(node.arg)
        elif isinstance(node, ast.keyword):
            _add_optional_term(terms, node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _is_simple_identifier(node.value):
            terms.add(node.value)
    return terms


def _add_optional_term(terms: set[str], value: str | None) -> None:
    if value is not None:
        terms.add(value)


def _normalised_term_text(terms: set[str]) -> str:
    parts: list[str] = []
    for term in sorted(terms):
        parts.extend(token for token in _IDENT_SPLIT.split(term.lower()) if token)
    return " " + " ".join(parts) + " "


def _assignments(tree: ast.AST) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = _literal_str(node.value)
            if value is None:
                continue
            for target in _target_names(node):
                if _is_simple_identifier(value):
                    mapping[target] = value
    return mapping


def _gate_targets(tree: ast.AST, assignments: Mapping[str, str]) -> set[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = (_call_name(node.func) or "").lower()
        if "permission" not in name and not name.startswith("require"):
            continue
        for arg in [*node.args, *(keyword.value for keyword in node.keywords)]:
            value = _literal_str(arg)
            if value is None and isinstance(arg, ast.Name):
                value = assignments.get(arg.id)
            if value is not None:
                targets.add(value)
    return targets


def _related_files(backend_root: Path, declarations: list[RawStoreDeclaration]) -> list[Path]:
    declaration_paths = {declaration.path for declaration in declarations}
    symbols = {declaration.symbol for declaration in declarations if declaration.kind != "filename"}
    related: set[Path] = set(declaration_paths)
    if not symbols:
        return sorted(related)
    for path in _iter_python_files(backend_root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        terms = _source_terms(tree)
        if terms & symbols:
            related.add(path)
    return sorted(related)


def _function_call_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name is not None:
                names.add(name)
    return names


def _is_audited_read_handler(function: ast.AST) -> bool:
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    normalised = _normalised_term_text(_source_terms(function))
    if " reason " not in normalised:
        return False
    if not any(f" {phrase} " in normalised for phrase in _TIME_BOUND_PHRASES):
        return False
    return any("audit" in _identifier_tokens(name) for name in _function_call_names(function))


def _operator_view_keys(registered_permissions: Mapping[str, str]) -> set[str]:
    known = set(_OPERATOR_VIEW_KEYS)
    known.update(key for key in registered_permissions if _OPERATOR_VIEW_KEY_PATTERN.search(key) is not None)
    return known


def _break_glass_keys(terms: set[str]) -> set[str]:
    return {term for term in terms if "." in term and _BREAK_GLASS_KEY.fullmatch(term) is not None}


def _related_facts(paths: list[Path], global_assignments: Mapping[str, str]) -> tuple[set[str], set[str], int]:
    terms: set[str] = set()
    gate_targets: set[str] = set()
    audited_handlers = 0
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        terms.update(_source_terms(tree))
        gate_targets.update(_gate_targets(tree, global_assignments))
        audited_handlers += sum(1 for node in ast.walk(tree) if _is_audited_read_handler(node))
    return terms, gate_targets, audited_handlers


def _global_assignments(backend_root: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for path in _iter_python_files(backend_root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        mapping.update(_assignments(tree))
    return mapping


def _contract_problems(
    backend_root: Path,
    registered_permissions: Mapping[str, str],
) -> list[str]:
    declarations = find_raw_store_declarations(backend_root)
    if not declarations:
        return []
    related = _related_files(backend_root, declarations)
    terms, gate_targets, audited_handlers = _related_facts(related, _global_assignments(backend_root))
    keys = _break_glass_keys(terms) | {target for target in gate_targets if _BREAK_GLASS_KEY.fullmatch(target)}
    problems: list[str] = []
    if not keys:
        problems.append("missing a separate break-glass permission key")
    reused = sorted(terms & _operator_view_keys(registered_permissions))
    if reused:
        problems.append("reuses a redacted operator-view permission key: " + ", ".join(reused))
    other_permission_keys = sorted(term for term in terms if "." in term and term in registered_permissions and _BREAK_GLASS_KEY.fullmatch(term) is None)
    if other_permission_keys:
        problems.append("references a non-break-glass permission key: " + ", ".join(other_permission_keys))
    unregistered = sorted(key for key in keys if key not in registered_permissions)
    if unregistered:
        problems.append("break-glass permission key is not in the permission registry: " + ", ".join(unregistered))
    ungated = sorted(key for key in keys if key in registered_permissions and key not in gate_targets)
    if ungated:
        problems.append("break-glass permission key does not gate a route: " + ", ".join(ungated))
    wrong_role = sorted(key for key in keys if registered_permissions.get(key) not in {None, "admin"})
    if wrong_role:
        problems.append("break-glass permission key must resolve to admin: " + ", ".join(wrong_role))
    if audited_handlers == 0:
        problems.append("missing a read handler that requires a reason and time bound and emits an audit event")
    return problems


def test_beta_has_no_raw_observation_store() -> None:
    """OBS-06: Beta must not introduce a raw capture or observation store."""
    declarations = find_raw_store_declarations(DEFAULT_BACKEND_ROOT)
    rendered = ", ".join(f"{entry.path.name}:{entry.symbol}" for entry in declarations)
    assert not declarations, "raw observation stores are v1-conditional and must not ship in Beta: " + rendered
    raw_permission_keys = sorted(key for key in PERMISSIONS if _is_raw_store_identifier(key))
    assert not raw_permission_keys, "Beta must not register a raw-store permission key: " + ", ".join(raw_permission_keys)


def test_future_raw_store_declares_separate_break_glass_contract() -> None:
    """A future raw store fails closed unless its controls ship in the same change."""
    problems = _contract_problems(DEFAULT_BACKEND_ROOT, PERMISSIONS)
    assert not problems, "raw-store break-glass contract is incomplete: " + "; ".join(problems)


def _write_fixture(tmp_path: Path, body: str, filename: str = "raw_capture.py") -> Path:
    backend_root = tmp_path / "farna"
    target = backend_root / "db" / "models" / filename
    target.parent.mkdir(parents=True)
    target.write_text(body, encoding="utf-8")
    return backend_root


_COMPLETE_BREAK_GLASS_BODY = """\
from __future__ import annotations

from somewhere import append_audit_event, require_permission

_CODE_BREAK_GLASS = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"
    reason: str
    expires_at: str


def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    principal = require_permission(_CODE_BREAK_GLASS)
    append_audit_event("raw_capture.read", reason=reason, time_bound=time_bound)
    return {"reason": reason, "time_bound": time_bound, "principal": str(principal)}
"""


def test_raw_store_fixture_passes_conditional_contract_with_complete_controls(tmp_path: Path) -> None:
    backend_root = _write_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    declarations = find_raw_store_declarations(backend_root)
    assert declarations
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert not problems, "; ".join(problems)


def test_raw_store_without_break_glass_controls_fails_closed(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
class RawCaptureStore:
    __tablename__ = "raw_capture_store"
""",
    )
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("break-glass permission key" in problem for problem in problems)
    assert any("read handler" in problem for problem in problems)


def test_raw_store_with_unrelated_audit_variable_is_not_a_read_handler(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
_CODE_BREAK_GLASS = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"


def read_raw_capture(*, reason: str, expires_at: str) -> dict[str, str]:
    audit = "not an event"
    return {"reason": reason, "expires_at": expires_at, "audit": audit}
""",
    )
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("read handler" in problem for problem in problems)


def test_raw_store_reusing_redacted_operator_view_key_fails_closed(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace("capture.break_glass.read", "evidence.read")
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("reuses a redacted operator-view permission key" in problem for problem in problems)
    assert any("missing a separate break-glass permission key" in problem for problem in problems)


def test_raw_store_reusing_observability_view_key_fails_closed(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace("capture.break_glass.read", "observability.view")
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("reuses a redacted operator-view permission key" in problem for problem in problems)


def test_raw_store_referencing_another_registered_permission_fails_closed(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY + '\n_OTHER = "pipeline.graph.update"\n'
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("non-break-glass permission key" in problem for problem in problems)


def test_raw_store_break_glass_key_must_be_registered_and_gate_a_route(tmp_path: Path) -> None:
    backend_root = _write_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("not in the permission registry" in problem for problem in problems)


def test_raw_store_break_glass_key_must_resolve_to_admin(tmp_path: Path) -> None:
    backend_root = _write_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "viewer"})
    assert any("must resolve to admin" in problem for problem in problems)


def test_raw_store_detector_catches_broad_names_and_unredacted_identifier(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
class RawOutputStore:
    __tablename__ = "raw_outputs"
""",
        filename="unredacted_store.py",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "RawOutputStore" in symbols
    assert "raw_outputs" in symbols
    assert "unredacted_store" in symbols


def test_raw_store_detector_ignores_refusal_names(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
class RawCaptureDeniedError(Exception):
    pass


_CODE_RAW_CAPTURE_NOT_ALLOWED = "raw_capture_not_allowed"
""",
        filename="refusal.py",
    )
    assert not find_raw_store_declarations(backend_root)
