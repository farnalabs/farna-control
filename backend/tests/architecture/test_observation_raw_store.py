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
_STORE_MARKERS = frozenset(
    {
        "capture",
        "captures",
        "observation",
        "observations",
        "trace",
        "traces",
        "transcript",
        "transcripts",
        "store",
        "stores",
    }
)
# These are the shipped redacted read keys. A break-glass raw-store key must
# never be one of them (OBS-04 redacted operator-view key is cross-area).
_OPERATOR_VIEW_KEYS = frozenset({"evidence.read", "observability.view"})
_IDENT_SPLIT = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]+$")
_BREAK_GLASS_KEY = re.compile(r"^[a-z][a-z0-9_.-]*break[_-]?glass[a-z0-9_.-]*$", re.IGNORECASE)
_TIME_BOUND_PHRASES = ("time bound", "expires at", "expires", "expiry", "ttl", "max age", "max duration", "valid until")


@dataclass(frozen=True, slots=True)
class RawStoreDeclaration:
    """One production declaration that names a raw capture/observation store."""

    path: Path
    symbol: str


def _identifier_tokens(name: str) -> set[str]:
    spaced = _CAMEL_BOUNDARY.sub("_", name)
    return {token for token in _IDENT_SPLIT.split(spaced.lower()) if token}


def _is_raw_store_identifier(name: str) -> bool:
    tokens = _identifier_tokens(name)
    return bool(tokens & _RAW_MARKERS) and bool(tokens & _STORE_MARKERS)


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


def _declared_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__tablename__":
                    table_name = _literal_str(node.value)
                    if table_name is not None:
                        names.append(table_name)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "__tablename__":
                table_name = _literal_str(node.value)
                if table_name is not None:
                    names.append(table_name)
        elif isinstance(node, ast.Call):
            if _call_name(node.func) in {"create_table", "Table", "table"} and node.args:
                table_name = _literal_str(node.args[0])
                if table_name is not None:
                    names.append(table_name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _is_simple_identifier(node.value) and _is_raw_store_identifier(node.value):
            names.append(node.value)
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
        names = _declared_names(tree)
        if _is_raw_store_identifier(path.stem):
            findings.append(RawStoreDeclaration(path=path, symbol=f"filename:{path.stem}"))
        for name in names:
            if _is_raw_store_identifier(name):
                findings.append(RawStoreDeclaration(path=path, symbol=name))
    return findings


def _add_optional_term(terms: set[str], value: str | None) -> None:
    if value is not None:
        terms.add(value)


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


def _break_glass_keys(terms: set[str]) -> set[str]:
    return {term for term in terms if "." in term and _BREAK_GLASS_KEY.fullmatch(term) is not None}


def _normalised_term_text(terms: set[str]) -> str:
    parts: list[str] = []
    for term in sorted(terms):
        parts.extend(token for token in _IDENT_SPLIT.split(term.lower()) if token)
    return " " + " ".join(parts) + " "


def _operator_view_keys(registered_permissions: Mapping[str, str]) -> set[str]:
    known = set(_OPERATOR_VIEW_KEYS)
    known.update(key for key in registered_permissions if re.search(r"operator[._-]?view|redact", key, re.IGNORECASE) is not None)
    return known


def _contract_problems(
    backend_root: Path,
    registered_permissions: Mapping[str, str],
) -> list[str]:
    declarations = find_raw_store_declarations(backend_root)
    if not declarations:
        return []
    paths = sorted({declaration.path for declaration in declarations})
    terms: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        terms.update(_source_terms(tree))
    normalised = _normalised_term_text(terms)
    problems: list[str] = []
    keys = _break_glass_keys(terms)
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
    if " reason " not in normalised:
        problems.append("missing a recorded reason requirement")
    if not any(f" {phrase} " in normalised for phrase in _TIME_BOUND_PHRASES):
        problems.append("missing a time bound requirement")
    if " audit " not in normalised:
        problems.append("missing an audit event obligation")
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


def _write_raw_store_fixture(tmp_path: Path, body: str) -> Path:
    backend_root = tmp_path / "farna"
    target = backend_root / "db" / "models" / "raw_capture.py"
    target.parent.mkdir(parents=True)
    target.write_text(body, encoding="utf-8")
    return backend_root


_COMPLETE_BREAK_GLASS_BODY = """\
from __future__ import annotations

BREAK_GLASS_PERMISSION = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"
    reason: str
    expires_at: str


def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    append_audit_event("raw_capture.read", reason=reason, time_bound=time_bound)
    return {"reason": reason, "time_bound": time_bound}
"""


def test_raw_store_fixture_passes_conditional_contract_with_complete_controls(tmp_path: Path) -> None:
    backend_root = _write_raw_store_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    declarations = find_raw_store_declarations(backend_root)
    assert declarations
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert not problems, "; ".join(problems)


def test_raw_store_without_break_glass_controls_fails_closed(tmp_path: Path) -> None:
    backend_root = _write_raw_store_fixture(
        tmp_path,
        """\
class RawCaptureStore:
    __tablename__ = "raw_capture_store"
""",
    )
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("break-glass permission key" in problem for problem in problems)
    assert any("reason" in problem for problem in problems)
    assert any("time bound" in problem for problem in problems)
    assert any("audit event" in problem for problem in problems)


def test_raw_store_reusing_redacted_operator_view_key_fails_closed(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace("capture.break_glass.read", "evidence.read")
    backend_root = _write_raw_store_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("reuses a redacted operator-view permission key" in problem for problem in problems)
    assert any("missing a separate break-glass permission key" in problem for problem in problems)


def test_raw_store_break_glass_key_must_be_registered_in_permission_matrix(tmp_path: Path) -> None:
    backend_root = _write_raw_store_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("not in the permission registry" in problem for problem in problems)
