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
from farna.capture.contract import CAPTURE_CLASSES, FORBIDDEN_FIELD_CATEGORIES
from farna.core.evidence_redaction import REDACTION_CLASS_FIELDS

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BACKEND_ROOT = REPO_ROOT / "backend" / "src" / "farna"

_IDENT_SPLIT = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _identifier_token_list(name: str) -> list[str]:
    spaced = _CAMEL_BOUNDARY.sub("_", name)
    return [token for token in _IDENT_SPLIT.split(spaced.lower()) if token]


def _identifier_tokens(name: str) -> set[str]:
    return set(_identifier_token_list(name))


_RAW_MARKERS = frozenset({"raw", "unredacted"})
_BETA_CAPTURE_CLASSES = frozenset(
    {
        "configuration_snapshot",
        "governance_event",
        "tool_call_metadata",
        "model_call_metadata",
        "approval",
        "policy_decision",
    }
)
_NARROW_STORE_MARKERS = frozenset({"capture", "captures", "observation", "observations", "trace", "traces", "transcript", "transcripts", "store", "stores"})
_SHARED_CONTENT_TOKENS = frozenset(
    token
    for term in (
        *(term for terms in FORBIDDEN_FIELD_CATEGORIES.values() for term in terms),
        *(key for keys in REDACTION_CLASS_FIELDS.values() for key in keys),
    )
    for token in _identifier_token_list(term)
    if token not in {"raw", "of", "the", "a", "an"}
)
_SHARED_RAW_CONTENT_TERMS: tuple[tuple[str, ...], ...] = tuple(
    dict.fromkeys(
        tokens
        for term in (
            *(term for terms in FORBIDDEN_FIELD_CATEGORIES.values() for term in terms),
            *REDACTION_CLASS_FIELDS["sensitive_output"],
        )
        for tokens in (tuple(_identifier_token_list(term)),)
        if tokens and tokens != ("raw",)
    )
)
_AMBIGUOUS_SHARED_RAW_CONTENT_TERMS = frozenset({("prompt",), ("output", "text")})
_NON_CONTENT_SUFFIXES = frozenset(
    {
        "hash",
        "hashes",
        "digest",
        "digests",
        "marker",
        "markers",
        "count",
        "counts",
        "size",
        "sizes",
        "bytes",
        "length",
        "lengths",
        "flag",
        "flags",
        "checksum",
        "checksums",
        "id",
        "ids",
        "at",
        "timestamp",
        "timestamps",
        "path",
        "paths",
        "url",
        "urls",
        "effort",
        "efforts",
        "status",
        "statuses",
        "enabled",
        "disabled",
        "limit",
        "limits",
        "budget",
        "budgets",
        "mb",
        "kb",
        "gb",
        "version",
        "versions",
        "mode",
        "modes",
        "level",
        "levels",
        "policy",
        "policies",
        "setting",
        "settings",
        "config",
        "configuration",
        "type",
        "types",
        "kind",
        "kinds",
        "name",
        "names",
        "provider",
        "providers",
        "endpoint",
        "endpoints",
        "visible",
        "visibility",
        "format",
        "formats",
        "interval",
        "intervals",
        "retention",
        "retentions",
        "timeout",
        "timeouts",
        "days",
        "minutes",
        "seconds",
        "retries",
        "ttl",
    }
)
_DECLARATION_CONTENT_NOUNS = frozenset(
    {
        "content",
        "contents",
        "payload",
        "payloads",
        "transcript",
        "transcripts",
        "text",
        "texts",
        "message",
        "messages",
        "prompt",
        "prompts",
        "output",
        "outputs",
        "reasoning",
        "thinking",
        "thoughts",
        "thought",
        "monologue",
        "scratchpad",
        "analysis",
        "memory",
        "memories",
    }
)
_COLUMN_CONTENT_NOUNS = frozenset(
    {
        "content",
        "contents",
        "text",
        "texts",
        "transcript",
        "transcripts",
        "message",
        "messages",
        "prompt",
        "prompts",
        "output",
        "outputs",
        "reasoning",
        "thinking",
        "thoughts",
        "thought",
        "monologue",
        "scratchpad",
        "analysis",
        "memory",
        "memories",
        "response",
        "responses",
    }
)
_BROAD_STORE_MARKERS = (
    _NARROW_STORE_MARKERS
    | _SHARED_CONTENT_TOKENS
    | frozenset(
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
)
_RAW_COLUMN_MARKERS = _BROAD_STORE_MARKERS
_NON_STORE_MARKERS = frozenset({"error", "errors", "exception", "denied", "deny", "forbidden", "rejected", "refused", "invalid", "not", "allowed"})
_NON_STORE_SUFFIXES = frozenset(
    {
        "request",
        "requests",
        "command",
        "commands",
        "event",
        "events",
        "marker",
        "markers",
        "error",
        "errors",
        "exception",
        "exceptions",
    }
)
_OPERATOR_VIEW_KEYS = frozenset({"evidence.read", "observability.view"})
_OPERATOR_VIEW_KEY_PATTERN = re.compile(r"operator[._-]?view|redacted", re.IGNORECASE)
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]+$")
_CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([A-Za-z0-9_.]+)", re.IGNORECASE)
_CREATE_TABLE_OPEN = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([A-Za-z0-9_.]+)[\"']?\s*\(",
    re.IGNORECASE,
)
_ALTER_TABLE_ADD_COLUMN = re.compile(
    r"ALTER\s+TABLE\s+(?:ONLY\s+)?[\"']?([A-Za-z0-9_.]+)[\"']?\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([A-Za-z_][A-Za-z0-9_]*)[\"']?",
    re.IGNORECASE,
)
_DDL_COLUMN_NAME = re.compile(r"^[\"']?([A-Za-z_][A-Za-z0-9_]*)[\"']?")
_DDL_TABLE_CONSTRAINT_KEYWORDS = frozenset(
    {
        "constraint",
        "primary",
        "foreign",
        "unique",
        "check",
        "exclude",
        "like",
        "inherits",
        "partition",
        "using",
    }
)
_BREAK_GLASS_KEY = re.compile(r"^[a-z][a-z0-9_.-]*break[_-]?glass[a-z0-9_.-]*$", re.IGNORECASE)
_TIME_BOUND_PHRASES = ("time bound", "expires at", "expires", "expiry", "ttl", "max age", "max duration", "valid until")
_AUDIT_CALL_PREFIXES = frozenset({"append", "emit", "record", "write", "log", "audit"})


@dataclass(frozen=True, slots=True)
class RawStoreDeclaration:
    """One production declaration that names a raw capture/observation store."""

    path: Path
    symbol: str
    kind: str


def _contains_term(token_list: list[str], term: tuple[str, ...]) -> bool:
    length = len(term)
    if not length or length > len(token_list):
        return False
    return any(tuple(token_list[index : index + length]) == term for index in range(len(token_list) - length + 1))


def _matching_raw_content_terms(token_list: list[str]) -> list[tuple[str, ...]]:
    return [term for term in _SHARED_RAW_CONTENT_TERMS if _contains_term(token_list, term)]


def _has_raw_content_vocabulary(name: str) -> bool:
    token_list = _identifier_token_list(name)
    if not token_list or token_list[-1] in _NON_CONTENT_SUFFIXES:
        return False
    if _matching_raw_content_terms(token_list):
        return True
    return bool(set(token_list) & _DECLARATION_CONTENT_NOUNS)


def _is_raw_store_identifier(name: str, *, broad: bool = False) -> bool:
    tokens = _identifier_tokens(name)
    if tokens & _NON_STORE_MARKERS:
        return False
    token_list = _identifier_token_list(name)
    narrow_store = bool(tokens & _NARROW_STORE_MARKERS)
    if token_list and token_list[-1] in _NON_STORE_SUFFIXES and not narrow_store:
        return False
    store_markers = _BROAD_STORE_MARKERS if broad else _NARROW_STORE_MARKERS
    if tokens & _RAW_MARKERS and tokens & store_markers:
        return True
    if not broad or not narrow_store:
        return False
    return _has_raw_content_vocabulary(name)


def _is_raw_content_column(column_name: str, table_name: str) -> bool:
    token_list = _identifier_token_list(column_name)
    if not token_list or token_list[-1] in _NON_CONTENT_SUFFIXES:
        return False
    tokens = set(token_list)
    table_narrow = bool(_identifier_tokens(table_name) & _NARROW_STORE_MARKERS)
    matched_terms = _matching_raw_content_terms(token_list)
    if any(term not in _AMBIGUOUS_SHARED_RAW_CONTENT_TERMS for term in matched_terms):
        return True
    if matched_terms and table_narrow:
        return True
    if not tokens & _RAW_MARKERS:
        return False
    if tokens & _COLUMN_CONTENT_NOUNS:
        return True
    return table_narrow and bool(tokens & _RAW_COLUMN_MARKERS)


def _matching_paren(sql: str, open_index: int) -> int:
    depth = 0
    quote: str | None = None
    index = open_index
    while index < len(sql):
        char = sql[index]
        if quote is not None:
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _split_sql_columns(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    start = 0
    index = 0
    while index < len(body):
        char = body[index]
        if quote is not None:
            if char == quote:
                if index + 1 < len(body) and body[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(depth - 1, 0)
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
        index += 1
    parts.append(body[start:])
    return parts


def _sql_ddl_raw_columns(sql: str) -> list[str]:
    upper = sql.upper()
    if "CREATE" not in upper and "ALTER" not in upper:
        return []
    raw_columns: list[str] = []
    for match in _CREATE_TABLE_OPEN.finditer(sql):
        table_name = match.group(1)
        open_index = match.end() - 1
        close_index = _matching_paren(sql, open_index)
        if close_index == -1:
            continue
        for part in _split_sql_columns(sql[open_index + 1 : close_index]):
            name_match = _DDL_COLUMN_NAME.match(part.strip())
            if name_match is None:
                continue
            column_name = name_match.group(1)
            if column_name.lower() in _DDL_TABLE_CONSTRAINT_KEYWORDS:
                continue
            if _is_raw_content_column(column_name, table_name) and column_name not in raw_columns:
                raw_columns.append(column_name)
    for match in _ALTER_TABLE_ADD_COLUMN.finditer(sql):
        table_name, column_name = match.group(1), match.group(2)
        if column_name.lower() in _DDL_TABLE_CONSTRAINT_KEYWORDS:
            continue
        if _is_raw_content_column(column_name, table_name) and column_name not in raw_columns:
            raw_columns.append(column_name)
    return raw_columns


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


def _explicit_column_names(call: ast.Call) -> list[str]:
    names: list[str] = []
    if call.args:
        first = _literal_str(call.args[0])
        if first is not None:
            names.append(first)
    for keyword in call.keywords:
        if keyword.arg == "name":
            name = _literal_str(keyword.value)
            if name is not None and name not in names:
                names.append(name)
    return names


def _column_definition_names(node: ast.AST | None) -> list[str]:
    if not isinstance(node, ast.Call):
        return []
    if _call_name(node.func) not in {"mapped_column", "Column"}:
        return []
    return _explicit_column_names(node)


def _class_table_name(node: ast.ClassDef) -> str | None:
    for child in node.body:
        if isinstance(child, (ast.Assign, ast.AnnAssign)) and "__tablename__" in _target_names(child):
            return _literal_str(child.value)
    return None


def _raw_column_names(node: ast.ClassDef, table_name: str) -> list[str]:
    names: list[str] = []
    for child in node.body:
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        candidates = [*_target_names(child), *_column_definition_names(child.value)]
        for candidate in candidates:
            if candidate not in names and _is_raw_content_column(candidate, table_name):
                names.append(candidate)
    return names


def _add_column_raw_name(node: ast.Call) -> tuple[str, str] | None:
    if _call_name(node.func) != "add_column" or not node.args:
        return None
    table_name = _literal_str(node.args[0])
    column_node: ast.AST | None
    if table_name is not None and len(node.args) >= 2:
        column_node = node.args[1]
    elif table_name is None:
        column_node = node.args[0]
    else:
        return None
    if not isinstance(column_node, ast.Call):
        return None
    if _call_name(column_node.func) not in {"Column", "mapped_column"}:
        return None
    for column_name in _explicit_column_names(column_node):
        if _is_raw_content_column(column_name, table_name or ""):
            return (table_name or "", column_name)
    return None


def _table_call_raw_columns(node: ast.Call, table_name: str) -> list[str]:
    raw_columns: list[str] = []
    for argument in [*node.args[1:], *(keyword.value for keyword in node.keywords)]:
        if not isinstance(argument, ast.Call) or _call_name(argument.func) not in {"Column", "mapped_column"}:
            continue
        for column_name in _explicit_column_names(argument):
            if column_name not in raw_columns and _is_raw_content_column(column_name, table_name):
                raw_columns.append(column_name)
    return raw_columns


def _declared_names(tree: ast.AST) -> list[tuple[str, str]]:
    names: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            names.append(("class", node.name))
            table_name = _class_table_name(node)
            if table_name is not None:
                names.extend(("raw_column", column) for column in _raw_column_names(node, table_name))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and "__tablename__" in _target_names(node):
            table_name = _literal_str(node.value)
            if table_name is not None:
                names.append(("table", table_name))
        elif isinstance(node, ast.Call):
            if _call_name(node.func) in {"create_table", "Table", "table"} and node.args:
                table_name = _literal_str(node.args[0])
                if table_name is not None:
                    names.append(("table", table_name))
                    names.extend(("raw_column", column) for column in _table_call_raw_columns(node, table_name))
            raw_column = _add_column_raw_name(node)
            if raw_column is not None:
                _table_name, column_name = raw_column
                names.append(("raw_column", column_name))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _is_simple_identifier(node.value):
                names.append(("constant", node.value))
            for match in _CREATE_TABLE.finditer(node.value):
                names.append(("sql_table", match.group(1)))
            names.extend(("raw_column", column) for column in _sql_ddl_raw_columns(node.value))
    return names


def _iter_python_files(backend_root: Path) -> Iterable[Path]:
    yield from sorted(backend_root.rglob("*.py"))


def find_raw_store_declarations(backend_root: Path) -> list[RawStoreDeclaration]:
    """Return every production declaration naming a raw capture/observation store."""
    findings: list[RawStoreDeclaration] = []
    for path in _iter_python_files(backend_root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _is_raw_store_identifier(path.stem, broad=True):
            findings.append(RawStoreDeclaration(path=path, symbol=path.stem, kind="filename"))
        for kind, name in _declared_names(tree):
            if kind == "raw_column" or _is_raw_store_identifier(name, broad=kind in {"class", "table", "sql_table"}):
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
        if "permission" not in name or not name.startswith("require"):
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


def _has_time_bound_phrase(normalised: str) -> bool:
    return any(f" {phrase} " in normalised for phrase in _TIME_BOUND_PHRASES)


def _required_argument_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    required = {argument.arg for argument in positional[: len(positional) - len(arguments.defaults)]}
    for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        if default is None:
            required.add(argument.arg)
    return required


def _audit_calls(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name is None:
            continue
        tokens = _identifier_token_list(name)
        if tokens and tokens[0] in _AUDIT_CALL_PREFIXES and "audit" in tokens:
            calls.append(node)
    return calls


def _call_value_identifiers(call: ast.Call) -> set[str]:
    identifiers: set[str] = set()
    for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
        for node in ast.walk(argument):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
    return identifiers


def _is_audited_read_handler(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    break_glass_keys: set[str],
    assignments: Mapping[str, str],
) -> bool:
    if _gate_targets(function, assignments) & break_glass_keys == set():
        return False
    required = _required_argument_names(function)
    if "reason" not in required:
        return False
    time_bound_arguments = {name for name in required if _has_time_bound_phrase(_normalised_term_text({name}))}
    if not time_bound_arguments:
        return False
    for call in _audit_calls(function):
        identifiers = _call_value_identifiers(call)
        if "reason" in identifiers and identifiers & time_bound_arguments:
            return True
    return False


def _operator_view_keys(registered_permissions: Mapping[str, str]) -> set[str]:
    known = set(_OPERATOR_VIEW_KEYS)
    known.update(key for key in registered_permissions if _OPERATOR_VIEW_KEY_PATTERN.search(key) is not None)
    return known


def _break_glass_keys(terms: set[str]) -> set[str]:
    return {term for term in terms if "." in term and _BREAK_GLASS_KEY.fullmatch(term) is not None}


def _related_facts(
    paths: list[Path],
    global_assignments: Mapping[str, str],
) -> tuple[set[str], set[str], list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    terms: set[str] = set()
    gate_targets: set[str] = set()
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        terms.update(_source_terms(tree))
        gate_targets.update(_gate_targets(tree, global_assignments))
        functions.extend(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    return terms, gate_targets, functions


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
    global_assignments = _global_assignments(backend_root)
    terms, gate_targets, functions = _related_facts(related, global_assignments)
    keys = _break_glass_keys(terms) | {target for target in gate_targets if _BREAK_GLASS_KEY.fullmatch(target)}
    problems: list[str] = []
    if not keys:
        problems.append("missing a separate break-glass permission key")
    reused = sorted((terms | gate_targets) & _operator_view_keys(registered_permissions))
    if reused:
        problems.append("reuses a redacted operator-view permission key: " + ", ".join(reused))
    unregistered = sorted(key for key in keys if key not in registered_permissions)
    if unregistered:
        problems.append("break-glass permission key is not in the permission registry: " + ", ".join(unregistered))
    ungated = sorted(key for key in keys if key in registered_permissions and key not in gate_targets)
    if ungated:
        problems.append("break-glass permission key does not gate a route: " + ", ".join(ungated))
    wrong_role = sorted(key for key in keys if registered_permissions.get(key) not in {None, "admin"})
    if wrong_role:
        problems.append("break-glass permission key must resolve to admin: " + ", ".join(wrong_role))
    gated_functions = [function for function in functions if _gate_targets(function, global_assignments) & keys]
    if not gated_functions:
        problems.append("missing a read handler that calls the break-glass gate and requires a reason and time bound and emits an audit event")
    elif any(not _is_audited_read_handler(function, keys, global_assignments) for function in gated_functions):
        problems.append("every gated raw-store read handler must require a reason and time bound and emit an audit event carrying them")
    return problems


def test_beta_has_no_raw_observation_store() -> None:
    """OBS-06: Beta must not introduce a raw capture or observation store."""
    declarations = find_raw_store_declarations(DEFAULT_BACKEND_ROOT)
    rendered = ", ".join(f"{entry.path.name}:{entry.symbol}" for entry in declarations)
    assert not declarations, "raw observation stores are v1-conditional and must not ship in Beta: " + rendered
    raw_permission_keys = sorted(key for key in PERMISSIONS if _is_raw_store_identifier(key, broad=True))
    assert not raw_permission_keys, "Beta must not register a raw-store permission key: " + ", ".join(raw_permission_keys)
    assert set(CAPTURE_CLASSES) == _BETA_CAPTURE_CLASSES, "Beta capture classes must remain the closed metadata vocabulary"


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
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason, "time_bound": time_bound})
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
from somewhere import require_permission

_CODE_BREAK_GLASS = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"


def read_raw_capture(*, reason: str, expires_at: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    audit = "not an event"
    return {"reason": reason, "expires_at": expires_at, "audit": audit}
""",
    )
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("read handler" in problem for problem in problems)


def _handler_problems(tmp_path: Path, function_body: str) -> list[str]:
    body = (
        """\
from somewhere import append_audit_event, require_permission

_CODE_BREAK_GLASS = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"


"""
        + function_body
    )
    backend_root = _write_fixture(tmp_path, body)
    return _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})


def test_raw_store_with_optional_reason_argument_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str | None = None, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason, "time_bound": time_bound})
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_with_optional_time_bound_argument_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str | None = None) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason, "time_bound": time_bound})
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_handler_missing_reason_argument_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, why: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": why, "time_bound": time_bound})
    return {"why": why, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_handler_without_audit_emission_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_handler_audit_call_missing_reason_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"time_bound": time_bound})
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_handler_audit_call_missing_time_bound_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason})
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_handler_audit_call_with_static_placeholders_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": "static", "time_bound": "1h"})
    return {"reason": reason, "time_bound": time_bound}
""",
    )
    assert any("read handler" in problem for problem in problems)


def test_raw_store_mixed_valid_and_invalid_gated_handlers_fails_closed(tmp_path: Path) -> None:
    problems = _handler_problems(
        tmp_path,
        """\
def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason, "time_bound": time_bound})
    return {"reason": reason, "time_bound": time_bound}


def export_raw_capture() -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    return {"ok": "yes"}
""",
    )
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


def test_raw_store_with_unrelated_audited_function_is_not_a_read_handler(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
from somewhere import append_audit_event, require_permission

_CODE_BREAK_GLASS = "capture.break_glass.read"


class RawCaptureStore:
    __tablename__ = "raw_capture_store"


def read_raw_capture() -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    return {"ok": "yes"}


def unrelated_note(reason: str, ttl: int) -> None:
    append_audit_event(session, org_id=org_id, event_type="note", payload_json={"reason": reason, "ttl": ttl})
""",
    )
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("read handler" in problem for problem in problems)


def test_raw_store_reusing_cross_area_operator_view_key_fails_closed(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace("capture.break_glass.read", "observability.operator_view.read")
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, {**PERMISSIONS, "observability.operator_view.read": "viewer"})
    assert any("reuses a redacted operator-view permission key" in problem for problem in problems)


def test_raw_store_reusing_imported_operator_view_constant_fails_closed(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    models = backend_root / "db" / "models"
    auth = backend_root / "auth"
    models.mkdir(parents=True)
    auth.mkdir(parents=True)
    (auth / "perm_codes.py").write_text(
        '_CODE_BREAK_GLASS = "capture.break_glass.read"\n_CODE_EVIDENCE_READ = "evidence.read"\n',
        encoding="utf-8",
    )
    (models / "raw_capture.py").write_text(
        """\
from somewhere import append_audit_event, require_permission


class RawCaptureStore:
    __tablename__ = "raw_capture_store"


def read_raw_capture(*, reason: str, time_bound: str) -> dict[str, str]:
    require_permission(_CODE_BREAK_GLASS)
    require_permission(_CODE_EVIDENCE_READ)
    append_audit_event(session, org_id=org_id, event_type="raw_capture.read", payload_json={"reason": reason, "time_bound": time_bound})
    return {"reason": reason, "time_bound": time_bound}
""",
        encoding="utf-8",
    )
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("reuses a redacted operator-view permission key" in problem for problem in problems)


def test_raw_store_may_also_require_another_permission_alongside_break_glass(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace(
        "principal = require_permission(_CODE_BREAK_GLASS)",
        'principal = require_permission(_CODE_BREAK_GLASS)\n    require_permission("pipeline.graph.read")',
    )
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert not problems, "; ".join(problems)


def test_raw_store_break_glass_key_must_be_registered(tmp_path: Path) -> None:
    backend_root = _write_fixture(tmp_path, _COMPLETE_BREAK_GLASS_BODY)
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("not in the permission registry" in problem for problem in problems)


def test_raw_store_break_glass_key_must_gate_a_route(tmp_path: Path) -> None:
    body = _COMPLETE_BREAK_GLASS_BODY.replace("principal = require_permission(_CODE_BREAK_GLASS)", "principal = None")
    backend_root = _write_fixture(tmp_path, body)
    problems = _contract_problems(backend_root, {**PERMISSIONS, "capture.break_glass.read": "admin"})
    assert any("does not gate a route" in problem for problem in problems)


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


class RawCaptureEvents:
    __tablename__ = "raw_capture_events"
""",
        filename="unredacted_store.py",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "RawOutputStore" in symbols
    assert "raw_outputs" in symbols
    assert "unredacted_store" in symbols
    assert "raw_capture_events" in symbols


def test_raw_store_detector_catches_raw_reasoning_and_memory_forms(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    models = backend_root / "db" / "models"
    models.mkdir(parents=True)
    (models / "raw_reasoning.py").write_text(
        'class RawMemory:\n    __tablename__ = "raw_memory_table"\n',
        encoding="utf-8",
    )
    (models / "sql_ddl.py").write_text(
        'DDL = "CREATE TABLE raw_reasoning_dump (content text)"\n',
        encoding="utf-8",
    )
    (models / "observation_capture.py").write_text(
        'class ObservationCapture:\n    __tablename__ = "observation_captures"\n    raw_memory_column: str\n',
        encoding="utf-8",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "raw_reasoning" in symbols
    assert "raw_memory_table" in symbols
    assert "raw_reasoning_dump" in symbols
    assert "raw_memory_column" in symbols


def test_raw_store_detector_catches_sqlalchemy_and_migration_declarations(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    models = backend_root / "db" / "models"
    models.mkdir(parents=True)
    (models / "schema_ops.py").write_text(
        """\
def upgrade(op, metadata):
    op.create_table("raw_observation_blob")
    Table("raw_payload_sink", metadata)
    op.add_column("observation_captures", Column("raw_transcript_column"))
""",
        encoding="utf-8",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "raw_observation_blob" in symbols
    assert "raw_payload_sink" in symbols
    assert "raw_transcript_column" in symbols


def test_raw_store_detector_covers_shared_forbidden_vocabulary(tmp_path: Path) -> None:
    names = ("raw_chain_of_thought", "raw_private_state", "raw_model_response", "raw_tool_input")
    for name in names:
        root = tmp_path / name
        models = root / "db" / "models"
        models.mkdir(parents=True)
        (models / "schema_ops.py").write_text(
            f'DDL = "CREATE TABLE {name} (content text)"\n',
            encoding="utf-8",
        )
        symbols = {declaration.symbol for declaration in find_raw_store_declarations(root)}
        assert name in symbols
    observation_root = tmp_path / "observation"
    models = observation_root / "db" / "models"
    models.mkdir(parents=True)
    (models / "observation_capture.py").write_text(
        'class ObservationCapture:\n    __tablename__ = "observation_captures"\n    raw_chain_of_thought: str\n',
        encoding="utf-8",
    )
    column_symbols = {declaration.symbol for declaration in find_raw_store_declarations(observation_root)}
    assert "raw_chain_of_thought" in column_symbols


def test_raw_store_detector_catches_raw_columns_on_observation_models(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
class ObservationCapture:
    __tablename__ = "observation_captures"
    raw_payload: str
""",
        filename="observation_capture.py",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "raw_payload" in symbols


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


def test_raw_store_detector_catches_forbidden_vocabulary_store_and_column_names(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    models = backend_root / "db" / "models"
    models.mkdir(parents=True)
    (models / "raw_vocabulary.py").write_text(
        """\
class TranscriptStore:
    __tablename__ = "transcript_store"


class ObservationContent:
    __tablename__ = "observation_contents"


class CapturePayload:
    __tablename__ = "capture_payloads"


class ObservationCapture:
    __tablename__ = "observation_captures"
    chain_of_thought: str
    transcript: str
    model_response: str
    prompt: str
    output_text: str
""",
        encoding="utf-8",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    for expected in (
        "TranscriptStore",
        "transcript_store",
        "ObservationContent",
        "observation_contents",
        "CapturePayload",
        "capture_payloads",
        "chain_of_thought",
        "transcript",
        "model_response",
        "prompt",
        "output_text",
    ):
        assert expected in symbols
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("break-glass permission key" in problem for problem in problems)
    assert any("read handler" in problem for problem in problems)


def test_raw_store_detector_catches_raw_output_column_on_non_observation_model(tmp_path: Path) -> None:
    backend_root = _write_fixture(
        tmp_path,
        """\
class Run:
    __tablename__ = "runs"
    raw_output: str
    attempt_count: int
""",
        filename="run.py",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "raw_output" in symbols
    assert "attempt_count" not in symbols
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("break-glass permission key" in problem for problem in problems)


def test_raw_store_detector_catches_raw_output_column_added_by_migration(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    migrations = backend_root / "db" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "0500_add.py").write_text(
        """\
def upgrade(op, metadata):
    op.add_column("runs", Column("raw_output"))
    op.add_column("runs", Column("attempt_count"))
    op.create_table("runs_shadow", Column("raw_output"))
    Table("runs_shadow", metadata, Column("model_response"))
""",
        encoding="utf-8",
    )
    symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
    assert "raw_output" in symbols
    assert "model_response" in symbols
    assert "attempt_count" not in symbols
    problems = _contract_problems(backend_root, PERMISSIONS)
    assert any("break-glass permission key" in problem for problem in problems)


def test_raw_store_detector_catches_other_raw_column_declaration_paths(tmp_path: Path) -> None:
    cases = (
        (
            "raw_sql_add_column",
            'def upgrade(op):\n    op.execute("ALTER TABLE runs ADD COLUMN raw_output text")\n',
            "raw_output",
        ),
        (
            "raw_sql_create_table",
            'DDL = "CREATE TABLE runs (id int, chain_of_thought text, note text)"\n',
            "chain_of_thought",
        ),
        (
            "batch_add_column",
            'def upgrade(batch_op):\n    batch_op.add_column(Column("raw_output"))\n',
            "raw_output",
        ),
        (
            "mapped_column_db_name",
            'class Run(Base):\n    __tablename__ = "runs"\n    legacy_text = mapped_column("raw_output_text", Text)\n',
            "raw_output_text",
        ),
    )
    for case_name, source, expected in cases:
        backend_root = tmp_path / case_name / "farna"
        models = backend_root / "db" / "models"
        models.mkdir(parents=True)
        (models / f"{case_name}.py").write_text(source, encoding="utf-8")
        symbols = {declaration.symbol for declaration in find_raw_store_declarations(backend_root)}
        assert expected in symbols, case_name


def test_raw_store_detector_ignores_legitimate_non_raw_names(tmp_path: Path) -> None:
    backend_root = tmp_path / "farna"
    models = backend_root / "db" / "models"
    models.mkdir(parents=True)
    (models / "legitimate.py").write_text(
        """\
def upgrade(op, metadata):
    op.add_column("agents", Column("prompt_template"))
    op.create_table("licence_gate_verdicts", Column("output_text"))
    Table("run_node_outputs", metadata, Column("raw_output_markers"), Column("outputs_json"))


class ObservationCapture:
    __tablename__ = "observation_captures"
    payload: dict
    capture_degraded: bool


class Agent:
    __tablename__ = "agents"
    prompt_template: str
    prompt_version_history: str
    reasoning_effort: str
    analysis_status: str
    memory_limit_mb: int
    thinking_budget: int
    messages_enabled: bool
    system_prompt_version: str
    response_text_format: str
    reasoning_interval_minutes: int


class ChatMessage:
    __tablename__ = "chat_messages"
    content: str


class LicenceGateVerdict:
    __tablename__ = "licence_gate_verdicts"
    output_text: str


class RunNodeOutput:
    __tablename__ = "run_node_outputs"
    raw_output_markers: str
    outputs_json: str


class WebhookPayload:
    __tablename__ = "webhook_payloads"
    raw_payload: str
    raw_body: str


class TriggerEvent:
    __tablename__ = "trigger_events"
    raw_payload_hash: str


class Check:
    __tablename__ = "checks"
    pre_version_raw: str


class McpServerObservationResponse:
    pass


class ObservationResult:
    pass


class RuntimeConfigStore:
    __tablename__ = "runtime_config_store"


class NodeObservation:
    __tablename__ = "node_observations"
""",
        encoding="utf-8",
    )
    assert not find_raw_store_declarations(backend_root)
    assert not _contract_problems(backend_root, PERMISSIONS)
