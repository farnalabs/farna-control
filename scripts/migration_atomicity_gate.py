"""Static gate for side connections opened by Alembic migrations.

The online Alembic environment owns one transaction for the complete upgrade
chain. A migration that checks out an engine connection directly escapes that
transaction, so every such exception must be named and justified in the
adjacent allowlist.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

ALLOWLIST_NAME = "migration_side_connection_allowlist.txt"
_SIDE_CONNECTION_METHODS = frozenset({"connect", "begin", "raw_connection"})
_ENGINE_CONSTRUCTORS = frozenset({"create_engine", "engine_from_config"})


@dataclass(frozen=True)
class AllowlistEntry:
    key: str
    non_transactional_reason: str
    rerun_safety_reason: str


@dataclass(frozen=True)
class Violation:
    path: Path
    key: str
    line: int
    expression: str

    def render(self) -> str:
        return f"{self.path.name} ({self.key!r}) line {self.line}: side connection {self.expression!r} is not allowlisted in {ALLOWLIST_NAME}"


def parse_allowlist(path: Path) -> dict[str, AllowlistEntry]:
    """Read the three-field, reviewable side-connection exception list."""
    entries: dict[str, AllowlistEntry] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        fields = [field.strip() for field in line.split(" | ")]
        if len(fields) != 3 or not all(fields):
            raise ValueError(f"{path}:{line_number}: expected key | non-transactional reason | re-run safety reason")
        key, non_transactional_reason, rerun_safety_reason = fields
        if key in entries:
            raise ValueError(f"{path}:{line_number}: duplicate key {key!r}")
        entries[key] = AllowlistEntry(key, non_transactional_reason, rerun_safety_reason)
    return entries


def _revision(tree: ast.Module, path: Path) -> str:
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "revision" for target in targets) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            return statement.value.value
    raise ValueError(f"{path}: migration does not declare a literal revision")


def _attribute_chain(node: ast.AST) -> tuple[str, ...]:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return tuple(reversed(parts))


def _parents(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _is_side_call_receiver(attribute: ast.Attribute, parents: dict[ast.AST, ast.AST]) -> bool:
    parent = parents.get(attribute)
    return isinstance(parent, ast.Attribute) and parent.attr in _SIDE_CONNECTION_METHODS and parent.value is attribute and isinstance(parents.get(parent), ast.Call) and parents[parent].func is parent


def _is_execution_options_escape(node: ast.Call, chain: tuple[str, ...]) -> bool:
    if chain[-1] != "execution_options":
        return False
    source = ast.unparse(node).upper()
    return "AUTOCOMMIT" in source or "ISOLATION_LEVEL" in source


def _node_hits(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[tuple[int, str]]:
    if isinstance(node, ast.Attribute):
        if node.attr == "engine" and not _is_side_call_receiver(node, parents):
            return [(node.lineno, ".".join(_attribute_chain(node)))]
        return []
    if not isinstance(node, ast.Call):
        return []
    chain = _attribute_chain(node.func)
    if not chain:
        return []
    if chain[-1] in _SIDE_CONNECTION_METHODS or chain[-1] in _ENGINE_CONSTRUCTORS:
        return [(node.lineno, ".".join(chain))]
    if _is_execution_options_escape(node, chain):
        return [(node.lineno, ".".join(chain))]
    return []


def _version_hits(tree: ast.Module) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    parents = _parents(tree)
    for node in ast.walk(tree):
        hits.extend(_node_hits(node, parents))
    return sorted(set(hits))


def classify_file(path: Path, allowlist: dict[str, AllowlistEntry]) -> list[Violation]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    revision = _revision(tree, path)
    if revision in allowlist:
        return []
    return [Violation(path, revision, line, expression) for line, expression in _version_hits(tree)]


def classify_env_file(path: Path, allowlist: dict[str, AllowlistEntry]) -> list[Violation]:
    """Detect a side connection opened from the migration connection in env.py.

    The runner's own engine acquisitions (advisory lock, at-head probe, the
    main migration transaction, rehearsal) are intentionally not hits; only a
    second connection taken from the live migration ``connection`` escapes the
    chain transaction.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str, str]] = []

    def walk(node: ast.AST, scope: tuple[str, ...]) -> None:
        next_scope = (*scope, node.name) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope
        if isinstance(node, ast.Call):
            chain = _attribute_chain(node.func)
            if len(chain) == 3 and chain[0] == "connection" and chain[1] == "engine" and chain[2] in _SIDE_CONNECTION_METHODS:
                expression = ".".join(chain)
                hits.append((node.lineno, f"{path.name}:{'.'.join(next_scope)}:{expression}", expression))
        for child in ast.iter_child_nodes(node):
            walk(child, next_scope)

    walk(tree, ())
    return [Violation(path, site_key, line, expression) for line, site_key, expression in hits if site_key not in allowlist]


def scan_versions(versions_dir: Path, allowlist: dict[str, AllowlistEntry]) -> list[Violation]:
    violations: list[Violation] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        violations.extend(classify_file(path, allowlist))
    return violations


def scan_migrations(migrations_dir: Path, allowlist_path: Path) -> list[Violation]:
    allowlist = parse_allowlist(allowlist_path)
    violations = scan_versions(migrations_dir / "versions", allowlist)
    env_path = migrations_dir / "env.py"
    if env_path.is_file():
        violations.extend(classify_env_file(env_path, allowlist))
    return violations
