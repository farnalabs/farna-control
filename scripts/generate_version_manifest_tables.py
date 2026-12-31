#!/usr/bin/env python3
"""Generate and drift-check the tables derived from the pinned version manifest.

The manifest lives at ``backend/src/farna/version_manifest/manifest.yaml``. This
script renders the reference-stack, supported-stack, supported-stack tuple,
component, named binding, capability, proof-cell and CI cell matrix
base-cell tables into the generated block in ``docs/version-manifest.md``. The
reference-stack rows join the version manifest's declared per-port bindings
with each port's adapter capability manifest.

Usage::

    python scripts/generate_version_manifest_tables.py            # drift check
    python scripts/generate_version_manifest_tables.py --write    # regenerate

The check exits 0 only when the committed generated block equals a fresh render
of the manifest. A missing marker, a malformed manifest or a hand-edited table
fails closed with exit 1.
"""

from __future__ import annotations

import argparse
import ast
import copy
import fnmatch
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"
TESTS_ROOT = REPO_ROOT / "backend" / "tests"

if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.ci_cell_matrix.markdown import (
    apply_marked_block,
    extract_marked_block,
    markdown_cell,
    markdown_table,
)
from farna.reference_stack import install_reference_stack
from farna.version_manifest import (
    TUPLE_VERSION_KEYS,
    ProofCell,
    StackTuple,
    VersionManifest,
    VersionManifestError,
    is_exact_version,
    load_manifest,
    load_manifest_file,
)

GENERATED_BEGIN = "<!-- version-manifest:begin -->"
GENERATED_END = "<!-- version-manifest:end -->"
NOT_RECORDED = "not recorded"
SUPPORT_WINDOW_HEADER = "Support window"
PROOF_CELL_HEADER = "Proof cell"
CONTRACT_VERSION_HEADER = "Contract version"


def _detail(parts: Sequence[str | None]) -> str:
    kept = [part.strip() for part in parts if part is not None and part.strip()]
    return "; ".join(kept) if kept else "-"


def _require_supported_stack_evidence(stack: StackTuple, proofs: Mapping[str, ProofCell]) -> ProofCell:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    prefix = f"supported stack {stack.id!r}"
    missing = [key for key in TUPLE_VERSION_KEYS if not (stack.versions.get(key) or "").strip()]
    if missing:
        raise VersionManifestError(f"{prefix} is missing exact version(s) for: {', '.join(missing)}")
    for key in TUPLE_VERSION_KEYS:
        value = stack.versions.get(key)
        if value is not None and not is_exact_version(value):
            raise VersionManifestError(f"{prefix} {key} version {value!r} is not an exact numeric version")
    if not (stack.support_window or "").strip():
        raise VersionManifestError(f"{prefix} must record a support window")
    if not (stack.repository_probe or "").strip():
        raise VersionManifestError(f"{prefix} must record the repository probe outcome")
    if not (stack.declined_outcome or "").strip():
        raise VersionManifestError(f"{prefix} must record the declined outcome")
    if not (stack.proof_cell or "").strip():
        raise VersionManifestError(f"{prefix} must record a passing proof cell")
    proof = proofs.get(stack.proof_cell or "")
    if proof is None or proof.status != "passed" or proof.stack != stack.id:
        raise VersionManifestError(f"{prefix} has no passing proof cell and must not be listed as supported")
    return proof


def supported_stack_rows(manifest: VersionManifest) -> tuple[tuple[StackTuple, ProofCell], ...]:
    """Return ``(stack, proof_cell)`` rows for supported stacks with full evidence.

    The supported-stack generation check rejects any entry marked ``supported``
    that lacks an exact version for every tuple tool, a support window, the
    repository probe and declined outcomes, or a passing proof cell owned by that
    same stack. A tuple missing any of those fails generation with a named error
    instead of being rendered as supported.
    """
    proofs = {cell.id: cell for cell in manifest.proof_cells}
    rows: list[tuple[StackTuple, ProofCell]] = []
    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            continue
        rows.append((stack, _require_supported_stack_evidence(stack, proofs)))
    return tuple(rows)


_SKIP_MARKER_NAMES: frozenset[str] = frozenset(
    {
        "skip",
        "skipif",
        "skipIf",
        "skipUnless",
        "xfail",
        "expectedFailure",
        "importorskip",
    }
)
_SKIP_EXCEPTION_NAMES: frozenset[str] = frozenset({"SkipTest", "Skipped"})
_MARKER_MUTATION_METHODS: frozenset[str] = frozenset({"append", "extend", "insert", "__setitem__", "__iadd__"})
_PYTEST_NAMESPACES: frozenset[str] = frozenset({"pytest", "_pytest", "unittest"})
_E2E_MIN_TOKENS: tuple[str, ...] = ("end", "to", "end")


@dataclass(frozen=True)
class _TestFunctionInfo:
    name: str
    skipped: bool
    meaningful: bool


def _attribute_chain(node: ast.AST) -> tuple[str, ...]:
    parts: list[str] = []
    current: ast.AST = node
    while True:
        if isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        elif isinstance(current, ast.Call):
            current = current.func
        elif isinstance(current, ast.NamedExpr):
            current = current.value
        elif isinstance(current, ast.Name):
            parts.append(current.id)
            break
        else:
            return ()
    parts.reverse()
    return tuple(parts)


def _unwrapped_name(node: ast.AST) -> str | None:
    while isinstance(node, ast.NamedExpr):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _resolve_getattr_call(
    node: ast.Call,
    aliases: Mapping[str, tuple[str, ...]],
    depth: int,
) -> tuple[str, ...]:
    func_chain = _resolve_chain(node.func, aliases, depth + 1)
    if func_chain not in {("getattr",), ("builtins", "getattr")}:
        return ()
    if len(node.args) < 2:
        return ()
    base = _resolve_chain(node.args[0], aliases, depth + 1)
    attribute = node.args[1]
    if not base or not isinstance(attribute, ast.Constant) or not isinstance(attribute.value, str):
        return ()
    return base + (attribute.value,)


def _resolve_chain(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.AST,
    aliases: Mapping[str, tuple[str, ...]],
    depth: int = 0,
) -> tuple[str, ...]:
    if depth > 20:
        return ()
    if isinstance(node, ast.Call):
        getattr_chain = _resolve_getattr_call(node, aliases, depth)
        if getattr_chain:
            return getattr_chain
        return _resolve_chain(node.func, aliases, depth + 1)
    if isinstance(node, ast.NamedExpr):
        return _resolve_chain(node.value, aliases, depth + 1)
    if isinstance(node, ast.IfExp):
        body_chain = _resolve_chain(node.body, aliases, depth + 1)
        return body_chain or _resolve_chain(node.orelse, aliases, depth + 1)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            chain = _resolve_chain(value, aliases, depth + 1)
            if chain:
                return chain
        return ()
    if isinstance(node, ast.Attribute):
        base = _resolve_chain(node.value, aliases, depth + 1)
        if base:
            return base + (node.attr,)
        chain = _attribute_chain(node)
        if not chain:
            return ()
        head = chain[0]
        if head in aliases:
            return aliases[head] + chain[1:]
        return chain
    if isinstance(node, ast.Name):
        if node.id in aliases:
            return aliases[node.id]
        return (node.id,)
    return ()


def _resolve_getattr_call_candidates(
    node: ast.Call,
    aliases: Mapping[str, frozenset[tuple[str, ...]]],
    depth: int,
) -> frozenset[tuple[str, ...]]:
    func_chains = _resolve_chain_candidates(node.func, aliases, depth + 1)
    if not any(chain in {("getattr",), ("builtins", "getattr")} for chain in func_chains):
        return frozenset()
    if len(node.args) < 2:
        return frozenset()
    base = _resolve_chain_candidates(node.args[0], aliases, depth + 1)
    attribute = node.args[1]
    if not base or not isinstance(attribute, ast.Constant) or not isinstance(attribute.value, str):
        return frozenset()
    return frozenset(chain + (attribute.value,) for chain in base)


def _resolve_chain_candidates(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.AST,
    aliases: Mapping[str, frozenset[tuple[str, ...]]],
    depth: int = 0,
) -> frozenset[tuple[str, ...]]:
    if depth > 20:
        return frozenset()
    if isinstance(node, ast.Call):
        getattr_chains = _resolve_getattr_call_candidates(node, aliases, depth)
        if getattr_chains:
            return getattr_chains
        return _resolve_chain_candidates(node.func, aliases, depth + 1)
    if isinstance(node, ast.NamedExpr):
        return _resolve_chain_candidates(node.value, aliases, depth + 1)
    if isinstance(node, ast.IfExp):
        return _resolve_chain_candidates(node.body, aliases, depth + 1) | _resolve_chain_candidates(node.orelse, aliases, depth + 1)
    if isinstance(node, ast.BoolOp):
        result: frozenset[tuple[str, ...]] = frozenset()
        for value in node.values:
            result |= _resolve_chain_candidates(value, aliases, depth + 1)
        return result
    if isinstance(node, ast.Attribute):
        base = _resolve_chain_candidates(node.value, aliases, depth + 1)
        if base:
            return frozenset(chain + (node.attr,) for chain in base)
        chain = _attribute_chain(node)
        if not chain:
            return frozenset()
        head = chain[0]
        if head in aliases:
            return frozenset(alias + chain[1:] for alias in aliases[head])
        return frozenset({chain})
    if isinstance(node, ast.Name):
        if node.id in aliases:
            return aliases[node.id]
        return frozenset({(node.id,)})
    return frozenset()


def _import_aliases(tree: ast.Module) -> dict[str, tuple[str, ...]]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    aliases: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = (alias.name,)
                else:
                    root_name = alias.name.split(".")[0]
                    aliases[root_name] = (root_name,)
        elif isinstance(node, ast.ImportFrom):
            module_parts = tuple((node.module or "").split(".")) if node.module else ()
            for alias in node.names:
                if alias.name == "*":
                    continue
                aliases[alias.asname or alias.name] = module_parts + (alias.name,)
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if not isinstance(node, ast.Assign | ast.AnnAssign):
                continue
            for target_el, assigned_el in _assignment_pairs(node):
                if not isinstance(target_el, ast.Name) or target_el.id in aliases:
                    continue
                resolved = _resolve_chain(assigned_el, aliases)
                if resolved:
                    aliases[target_el.id] = resolved
                    changed = True
    return aliases


def _skip_marker_reference_chain(chain: tuple[str, ...]) -> bool:
    if not chain:
        return False
    terminal = chain[-1]
    allowed_api = chain[0] in _PYTEST_NAMESPACES or len(chain) == 1
    if not allowed_api:
        return False
    if terminal in {"skipif", "skipIf", "skipUnless", "expectedFailure", "importorskip"}:
        return True
    return terminal in {"skip", "xfail"}


def _skip_exception_reference_chain(chain: tuple[str, ...]) -> bool:
    if not chain:
        return False
    terminal = chain[-1]
    if terminal in _SKIP_EXCEPTION_NAMES:
        return chain[0] in _PYTEST_NAMESPACES or len(chain) == 1
    return terminal == "Exception" and "skip" in chain and chain[0] in {"pytest", "_pytest"}


def _is_skip_marker_reference(node: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    """True for a skip/xfail marker or marker factory in a pytest/unittest context.

    A plain method called ``obj.skip()`` is not a pytest skip and returns False.
    """
    return _skip_marker_reference_chain(_resolve_chain(node, aliases))


def _expr_skips(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    expr: ast.AST,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> bool:
    if isinstance(expr, ast.Name) and expr.id in skip_names:
        return True
    if isinstance(expr, ast.NamedExpr):
        return _expr_skips(expr.value, aliases, skip_names)
    if isinstance(expr, ast.List | ast.Tuple | ast.Set):
        return any(_expr_skips(item, aliases, skip_names) for item in expr.elts)
    if isinstance(expr, ast.Subscript):
        return _expr_skips(expr.value, aliases, skip_names)
    if isinstance(expr, ast.Starred):
        return _expr_skips(expr.value, aliases, skip_names)
    if isinstance(expr, ast.BinOp):
        return _expr_skips(expr.left, aliases, skip_names) or _expr_skips(expr.right, aliases, skip_names)
    if isinstance(expr, ast.BoolOp):
        return any(_expr_skips(value, aliases, skip_names) for value in expr.values)
    if isinstance(expr, ast.Dict):
        return any(key is not None and _expr_skips(key, aliases, skip_names) for key in expr.keys) or any(_expr_skips(value, aliases, skip_names) for value in expr.values)
    if isinstance(expr, ast.IfExp):
        return _expr_skips(expr.body, aliases, skip_names) or _expr_skips(expr.orelse, aliases, skip_names)
    if isinstance(expr, ast.ListComp | ast.SetComp | ast.GeneratorExp):
        return _expr_skips(expr.elt, aliases, skip_names) or any(_expr_skips(generator.iter, aliases, skip_names) for generator in expr.generators)
    if isinstance(expr, ast.DictComp):
        return _expr_skips(expr.key, aliases, skip_names) or _expr_skips(expr.value, aliases, skip_names) or any(_expr_skips(generator.iter, aliases, skip_names) for generator in expr.generators)
    if isinstance(expr, ast.Attribute):
        chain = _attribute_chain(expr)
        if chain and ".".join(chain) in skip_names:
            return True
    if isinstance(expr, ast.Call):
        if _is_skip_marker_reference(expr.func, aliases):
            return True
        if isinstance(expr.func, ast.Name) and expr.func.id in skip_names:
            return True
        reduced_callee = _reduce_immediate_lambda_callee(expr.func, aliases, skip_names)
        if isinstance(reduced_callee, ast.Lambda):
            body = _substitute_lambda_body(reduced_callee, expr, aliases, skip_names)
            return _expr_skips(body, aliases, skip_names | {_LAMBDA_SKIP_SENTINEL})
        if isinstance(reduced_callee, ast.Name) and reduced_callee.id in skip_names:
            return True
        chain = _resolve_chain(expr.func, aliases)
        if _skip_exception_reference_chain(chain):
            return True
        if chain and chain[-1] in {"list", "set", "tuple", "frozenset"} and (len(chain) == 1 or chain[0] == "builtins"):
            return any(_expr_skips(argument, aliases, skip_names) for argument in expr.args)
        return _param_marks_contain_skip(expr, aliases)
    return _is_skip_marker_reference(expr, aliases)


def _marks_expression_skips(expr: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    return _expr_skips(expr, aliases, frozenset())


def _param_marks_contain_skip(expr: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    for sub in ast.walk(expr):
        if not isinstance(sub, ast.Call):
            continue
        chain = _resolve_chain(sub.func, aliases)
        if not chain or chain[-1] != "param":
            continue
        for keyword in sub.keywords:
            if keyword.arg == "marks" and _marks_expression_skips(keyword.value, aliases):
                return True
    return False


def _decorator_or_mark_skips(expr: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    if _marks_expression_skips(expr, aliases):
        return True
    return _param_marks_contain_skip(expr, aliases)


def _decorator_or_mark_skips_candidates(
    expr: ast.AST,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if _decorator_or_mark_skips(expr, aliases):
        return True
    return any(isinstance(sub, ast.Call | ast.Attribute | ast.Name) and any(_skip_marker_reference_chain(chain) for chain in _resolve_chain_candidates(sub, alias_candidates)) for sub in ast.walk(expr))


def _getattr_skip_call(node: ast.Call, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    if not isinstance(node.func, ast.Call) or len(node.func.args) < 2:
        return False
    getattr_chain = _resolve_chain(node.func.func, aliases)
    if not getattr_chain or getattr_chain[-1] != "getattr":
        return False
    target_chain = _resolve_chain(node.func.args[0], aliases)
    if not target_chain or target_chain[0] not in _PYTEST_NAMESPACES:
        return False
    attribute = node.func.args[1]
    return isinstance(attribute, ast.Constant) and attribute.value in {"skip", "xfail", "importorskip"}


def _lambda_parameter_names(node: ast.Lambda) -> tuple[str, ...]:
    arguments = node.args
    names = [argument.arg for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)]
    if arguments.vararg is not None:
        names.append(arguments.vararg.arg)
    if arguments.kwarg is not None:
        names.append(arguments.kwarg.arg)
    return tuple(names)


_LAMBDA_SKIP_SENTINEL = "__pytestmark_lambda_skip__"


class _LambdaSubstituter(ast.NodeTransformer):
    def __init__(self, bindings: Mapping[str, ast.expr]) -> None:
        self._bindings = dict(bindings)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        replacement = self._bindings.get(node.id)
        if replacement is not None:
            return copy.deepcopy(replacement)
        return node

    def _visit_with(self, node: ast.AST, bindings: Mapping[str, ast.expr]) -> ast.AST:
        saved = self._bindings
        self._bindings = dict(bindings)
        try:
            return self.visit(node)
        finally:
            self._bindings = saved

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        saved = self._bindings
        bound_names = set(_lambda_parameter_names(node))
        try:
            new_args = copy.deepcopy(node.args)
            new_defaults = [self._visit_with(copy.deepcopy(default), saved) for default in node.args.defaults]
            new_kw_defaults = [None if default is None else self._visit_with(copy.deepcopy(default), saved) for default in node.args.kw_defaults]
            new_args.defaults = [default if isinstance(default, ast.expr) else node.args.defaults[index] for index, default in enumerate(new_defaults)]
            new_args.kw_defaults = [None if default is None else (default if isinstance(default, ast.expr) else node.args.kw_defaults[index]) for index, default in enumerate(new_kw_defaults)]
            self._bindings = {name: expression for name, expression in saved.items() if name not in bound_names}
            new_body = self.visit(copy.deepcopy(node.body))
            if not isinstance(new_body, ast.expr):
                new_body = node.body
            return ast.Lambda(args=new_args, body=new_body)
        finally:
            self._bindings = saved


def _lambda_skip_sentinel() -> ast.expr:
    return ast.Name(id=_LAMBDA_SKIP_SENTINEL, ctx=ast.Load())


def _lambda_parameter_defaults(lambda_node: ast.Lambda) -> dict[str, ast.expr]:
    positional = [argument.arg for argument in (*lambda_node.args.posonlyargs, *lambda_node.args.args)]
    defaults = lambda_node.args.defaults
    offset = len(positional) - len(defaults)
    result: dict[str, ast.expr] = {}
    for index, default in enumerate(defaults):
        result[positional[offset + index]] = default
    for argument, default in zip(lambda_node.args.kwonlyargs, lambda_node.args.kw_defaults, strict=True):
        if default is not None:
            result[argument.arg] = default
    return result


def _named_lambda_assignments(statements: Sequence[ast.AST]) -> tuple[tuple[str, ast.Lambda], ...]:
    assignments: list[tuple[str, ast.Lambda]] = []
    for statement in statements:
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target, value in _assignment_pairs(statement):
            if isinstance(target, ast.Name) and isinstance(value, ast.Lambda):
                assignments.append((target.id, value))
    return tuple(assignments)


def _expr_mutates_pytestmark_skip(
    expression: ast.AST,
    containers: frozenset[str],
    mutators: frozenset[str],
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> bool:
    for sub in ast.walk(expression):
        if not isinstance(sub, ast.Call):
            continue
        arguments = _pytestmark_mutation_arguments(sub, containers, mutators)
        if arguments is not None and any(_expr_skips(argument, aliases, skip_names) for argument in arguments):
            return True
    return False


def _lambda_body_mutates_pytestmark(
    lambda_node: ast.Lambda,
    containers: frozenset[str],
    mutators: frozenset[str],
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> bool:
    return _expr_mutates_pytestmark_skip(lambda_node.body, containers, mutators, aliases, skip_names)


def _lambda_mutation_source_specs(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    lambdas: Sequence[tuple[str, ast.Lambda]],
    containers: frozenset[str],
    mutators: frozenset[str],
) -> dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]]:
    specs: dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]] = {}
    for name, lambda_node in lambdas:
        params = _lambda_parameter_names(lambda_node)
        if not params:
            continue
        param_set = set(params)
        sources: set[str] = set()
        for sub in ast.walk(lambda_node.body):
            if not isinstance(sub, ast.Call):
                continue
            arguments = _pytestmark_mutation_arguments(sub, containers, mutators)
            if arguments is not None:
                for argument in arguments:
                    sources.update(found for found in _free_name_references(argument) if found in param_set)
        if sources:
            kwarg = lambda_node.args.kwarg
            specs[name] = (params, frozenset(sources), _lambda_parameter_defaults(lambda_node), kwarg.arg if kwarg is not None else None)
    return specs


def _keyword_mapping_entries(value: ast.expr) -> list[tuple[str, ast.expr]] | None:
    if isinstance(value, ast.Dict):
        entries: list[tuple[str, ast.expr]] = []
        for key, item in zip(value.keys, value.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                entries.append((key.value, item))
        return entries
    if isinstance(value, ast.Call):
        chain = _attribute_chain(value.func)
        if chain and chain[-1] == "dict" and (len(chain) == 1 or chain[0] == "builtins") and not value.args:
            return [(keyword.arg, keyword.value) for keyword in value.keywords if keyword.arg is not None]
    return None


def _free_name_references(node: ast.AST) -> frozenset[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    names: set[str] = set()

    def visit(current: ast.AST, bound: frozenset[str]) -> None:
        if isinstance(current, ast.Name):
            if current.id not in bound:
                names.add(current.id)
            return
        if isinstance(current, ast.Lambda):
            for default in current.args.defaults:
                visit(default, bound)
            for default in current.args.kw_defaults:
                if default is not None:
                    visit(default, bound)
            visit(current.body, bound | frozenset(_lambda_parameter_names(current)))
            return
        if isinstance(current, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            inner_bound = set(bound)
            for generator in current.generators:
                visit(generator.iter, bound)
                inner_bound.update(_target_names(generator.target))
                for condition in generator.ifs:
                    visit(condition, frozenset(inner_bound))
            for child in ast.iter_child_nodes(current):
                if isinstance(child, ast.comprehension):
                    continue
                visit(child, frozenset(inner_bound))
            return
        for child in ast.iter_child_nodes(current):
            visit(child, bound)

    visit(node, frozenset())
    return frozenset(names)


def _lambda_parameter_bindings(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    lambda_node: ast.Lambda,
    call: ast.Call,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> dict[str, ast.expr]:
    positional_params = [argument.arg for argument in (*lambda_node.args.posonlyargs, *lambda_node.args.args)]
    defaults = lambda_node.args.defaults
    default_offset = len(positional_params) - len(defaults)
    expanded_args: list[ast.expr] = []
    unresolved_starred: ast.expr | None = None
    for argument in call.args:
        if isinstance(argument, ast.Starred):
            if isinstance(argument.value, ast.List | ast.Tuple):
                expanded_args.extend(argument.value.elts)
                continue
            unresolved_starred = argument.value
            break
        expanded_args.append(argument)
    keyword_entries: list[tuple[str | None, ast.expr]] = []
    unresolved_double_star: list[ast.expr] = []
    for keyword in call.keywords:
        if keyword.arg is not None:
            keyword_entries.append((keyword.arg, keyword.value))
        else:
            mapping_entries = _keyword_mapping_entries(keyword.value)
            if mapping_entries is not None:
                keyword_entries.extend(mapping_entries)
            else:
                unresolved_double_star.append(keyword.value)
    keyword_map = {name: value for name, value in keyword_entries if name is not None}
    mapping_skips = any(_expr_skips(expression, aliases, skip_names) for expression in unresolved_double_star)
    bindings: dict[str, ast.expr] = {}
    for index, name in enumerate(positional_params):
        if index < len(expanded_args):
            bindings[name] = expanded_args[index]
            continue
        if unresolved_starred is not None:
            bindings[name] = _lambda_skip_sentinel() if _expr_skips(unresolved_starred, aliases, skip_names) else ast.Constant(None)
            continue
        if name in keyword_map:
            bindings[name] = keyword_map[name]
            continue
        if index >= default_offset:
            bindings[name] = defaults[index - default_offset]
            continue
        if unresolved_double_star:
            bindings[name] = _lambda_skip_sentinel() if mapping_skips else ast.Constant(None)
            continue
        bindings[name] = ast.Constant(None)
    vararg = lambda_node.args.vararg
    if vararg is not None:
        if unresolved_starred is not None:
            bindings[vararg.arg] = _lambda_skip_sentinel() if _expr_skips(unresolved_starred, aliases, skip_names) else ast.Constant(None)
        else:
            bindings[vararg.arg] = ast.Tuple(elts=list(expanded_args[len(positional_params) :]), ctx=ast.Load())
    for argument, default in zip(lambda_node.args.kwonlyargs, lambda_node.args.kw_defaults, strict=True):
        if argument.arg in keyword_map:
            bindings[argument.arg] = keyword_map[argument.arg]
        elif default is not None:
            bindings[argument.arg] = default
        elif unresolved_double_star:
            bindings[argument.arg] = _lambda_skip_sentinel() if mapping_skips else ast.Constant(None)
        else:
            bindings[argument.arg] = ast.Constant(None)
    kwarg = lambda_node.args.kwarg
    if kwarg is not None:
        named_params = set(positional_params) | {argument.arg for argument in lambda_node.args.kwonlyargs}
        extra_keywords = [value for name, value in keyword_entries if name is None or name not in named_params]
        extra_keywords.extend(unresolved_double_star)
        bindings[kwarg.arg] = ast.List(elts=extra_keywords, ctx=ast.Load())
    return bindings


def _substitute_lambda_body(
    lambda_node: ast.Lambda,
    call: ast.Call,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> ast.expr:
    bindings = _lambda_parameter_bindings(lambda_node, call, aliases, skip_names)
    body = copy.deepcopy(lambda_node.body)
    result = _LambdaSubstituter(bindings).visit(body)
    return result if isinstance(result, ast.expr) else body


def _reduce_immediate_lambda_callee(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.expr,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
    depth: int = 0,
) -> ast.expr | None:
    if depth > 20:
        return None
    if isinstance(node, ast.Lambda):
        return node
    if isinstance(node, ast.Name) and node.id in skip_names:
        return node
    if isinstance(node, ast.Call):
        inner = _reduce_immediate_lambda_callee(node.func, aliases, skip_names, depth + 1)
        if inner is None:
            return None
        if isinstance(inner, ast.Lambda):
            body = _substitute_lambda_body(inner, node, aliases, skip_names)
            if isinstance(body, ast.Lambda):
                return body
            if isinstance(body, ast.Name) and body.id in skip_names:
                return body
        if isinstance(inner, ast.Name) and inner.id in skip_names:
            return inner
    return None


def _lambda_body_skips(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.Lambda,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]] | None = None,
    skipping_helpers: frozenset[str] = frozenset(),
) -> bool:
    for sub in ast.walk(node.body):
        if isinstance(sub, ast.Call):
            if alias_candidates is not None:
                if _call_skips_with_candidates(sub, aliases, alias_candidates):
                    return True
                if any(chain and chain[-1] in skipping_helpers for chain in _resolve_chain_candidates(sub.func, alias_candidates)):
                    return True
            else:
                if _call_skips(sub, aliases):
                    return True
                chain = _resolve_chain(sub.func, aliases)
                if chain and chain[-1] in skipping_helpers:
                    return True
        if isinstance(sub, ast.Raise):
            if alias_candidates is not None:
                if _raise_skips_with_candidates(sub, alias_candidates):
                    return True
            elif _raise_skips(sub, aliases):
                return True
    return False


def _call_skips(node: ast.Call, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    """True for a call that raises/records a skip at execution time.

    Marker factories (``pytest.mark.skip(...)``, ``unittest.skip(...)``) return
    decorators and do not skip by themselves, so they are excluded here; they
    are detected from the decorator or ``pytestmark`` they are attached to.
    """
    if isinstance(node.func, ast.Lambda):
        return _lambda_body_skips(node.func, aliases)
    chain = _resolve_chain(node.func, aliases)
    if chain:
        terminal = chain[-1]
        allowed_api = chain[0] in _PYTEST_NAMESPACES or len(chain) == 1
        if terminal == "importorskip" and allowed_api:
            return True
        if terminal in {"skip", "xfail"} and allowed_api and "mark" not in chain and chain[0] != "unittest":
            return True
    return _skip_exception_reference_chain(chain) or _getattr_skip_call(node, aliases)


def _raise_skips(node: ast.Raise, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    if node.exc is None:
        return False
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    chain = _resolve_chain(target, aliases)
    if not chain:
        return False
    terminal = chain[-1]
    if terminal in _SKIP_EXCEPTION_NAMES:
        return chain[0] in _PYTEST_NAMESPACES or len(chain) == 1
    if terminal == "Exception" and "skip" in chain:
        return chain[0] in {"pytest", "_pytest"}
    return False


def _usefixtures_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    nodes: Sequence[ast.AST],
    aliases: Mapping[str, tuple[str, ...]],
    constants: Mapping[str, frozenset[str]] | None = None,
    bindings: Mapping[str, frozenset[str]] | None = None,
) -> frozenset[str]:
    names: set[str] = set()
    resolved_constants = constants or {}
    resolved_bindings = bindings or {}
    for node in nodes:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                names.update(resolved_bindings.get(sub.id, frozenset()))
                continue
            if not isinstance(sub, ast.Call):
                continue
            chain = _resolve_chain(sub.func, aliases)
            if not chain or chain[-1] != "usefixtures":
                continue
            for argument in sub.args:
                names.update(_string_sequence_values(argument, resolved_constants))
    return frozenset(names)


def _usefixtures_bindings(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    constants: Mapping[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    bindings: dict[str, frozenset[str]] = {}
    changed = True
    while changed:
        changed = False
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.Assign | ast.AnnAssign):
                continue
            for target, value in _assignment_pairs(statement):
                if not isinstance(target, ast.Name):
                    continue
                resolved = _usefixtures_names([value], aliases, constants, bindings)
                if resolved and not resolved <= bindings.get(target.id, frozenset()):
                    bindings[target.id] = bindings.get(target.id, frozenset()) | resolved
                    changed = True
        for name, value in _module_scope_named_exprs(tree):
            resolved = _usefixtures_names([value], aliases, constants, bindings)
            if resolved and not resolved <= bindings.get(name, frozenset()):
                bindings[name] = bindings.get(name, frozenset()) | resolved
                changed = True
    return bindings


def _function_parameter_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    arguments = node.args
    names = [argument.arg for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)]
    if arguments.vararg is not None:
        names.append(arguments.vararg.arg)
    if arguments.kwarg is not None:
        names.append(arguments.kwarg.arg)
    return tuple(names)


def _is_pytestmark_target(target: ast.AST, pytestmark_names: frozenset[str]) -> bool:
    if isinstance(target, ast.Name):
        return target.id in pytestmark_names
    if isinstance(target, ast.Subscript):
        base = _unwrapped_name(target.value)
        return base is not None and base in pytestmark_names
    return False


def _pytestmark_mutation_arguments(
    node: ast.Call,
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str] = frozenset(),
) -> list[ast.expr] | None:
    if isinstance(node.func, ast.Name) and node.func.id in mutator_aliases:
        return list(node.args)
    chain = _attribute_chain(node.func)
    if len(chain) != 2 or chain[1] not in _MARKER_MUTATION_METHODS:
        return None
    if chain[0] in pytestmark_names:
        return list(node.args)
    if chain[0] in {"list", "set"} and node.args and _unwrapped_name(node.args[0]) in pytestmark_names:
        return list(node.args[1:])
    return None


class _ModuleScopeCollector(ast.NodeVisitor):
    """Collect module-import-time calls, raises and ``pytestmark`` values.

    Function bodies are deferred, so they are not walked; decorators and
    default arguments are evaluated at definition time and are walked.
    """

    def __init__(
        self,
        pytestmark_names: frozenset[str],
        mutator_aliases: frozenset[str] = frozenset(),
    ) -> None:
        self.calls: list[ast.Call] = []
        self.raises: list[ast.Raise] = []
        self.pytestmark_values: list[ast.expr] = []
        self._pytestmark_names = pytestmark_names
        self._mutator_aliases = mutator_aliases
        self._class_depth = 0

    def _visit_function_header(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        arguments = node.args
        for default in arguments.defaults:
            self.visit(default)
        for kw_default in arguments.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_header(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_header(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._class_depth += 1
        self.generic_visit(node)
        self._class_depth -= 1

    def visit_Lambda(self, node: ast.Lambda) -> None:
        arguments = node.args
        for default in arguments.defaults:
            self.visit(default)
        for kw_default in arguments.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(node)
        if self._class_depth == 0:
            arguments = _pytestmark_mutation_arguments(node, self._pytestmark_names, self._mutator_aliases)
            if arguments is not None:
                self.pytestmark_values.extend(arguments)
        if isinstance(node.func, ast.Lambda):
            self.visit(node.func.body)
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        self.raises.append(node)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._class_depth == 0:
            self.pytestmark_values.extend(_pytestmark_assignment_values(node, self._pytestmark_names))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self._class_depth == 0 and node.value is not None and _is_pytestmark_target(node.target, self._pytestmark_names):
            self.pytestmark_values.append(node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if self._class_depth == 0 and _is_pytestmark_target(node.target, self._pytestmark_names):
            self.pytestmark_values.append(node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        if self._class_depth == 0 and isinstance(node.target, ast.Name) and node.target.id in self._pytestmark_names:
            self.pytestmark_values.append(node.value)
        self.generic_visit(node)


def _iter_module_scope_statements(statements: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    for statement in statements:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        yield statement
        if isinstance(statement, ast.If | ast.Try | ast.With | ast.For | ast.While | ast.Match):
            for nested in _nested_module_statements(statement):
                if not isinstance(nested, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    yield nested


def _pytestmark_names(tree: ast.Module) -> frozenset[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    names: set[str] = {"pytestmark"}
    changed = True
    while changed:
        changed = False
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.Assign | ast.AnnAssign):
                continue
            for target_el, assigned_el in _assignment_pairs(statement):
                if isinstance(target_el, ast.Name) and isinstance(assigned_el, ast.Name) and assigned_el.id in names and target_el.id not in names:
                    names.add(target_el.id)
                    changed = True
        for name, value in _module_scope_named_exprs(tree):
            if isinstance(value, ast.Name) and value.id in names and name not in names:
                names.add(name)
                changed = True
    return frozenset(names)


def _pytestmark_mutator_aliases(tree: ast.Module, pytestmark_names: frozenset[str]) -> frozenset[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.Assign | ast.AnnAssign):
                continue
            for target_el, assigned_el in _assignment_pairs(statement):
                if not isinstance(target_el, ast.Name) or target_el.id in aliases:
                    continue
                is_mutator = False
                if isinstance(assigned_el, ast.Attribute):
                    chain = _attribute_chain(assigned_el)
                    is_mutator = len(chain) == 2 and chain[0] in pytestmark_names and chain[1] in _MARKER_MUTATION_METHODS
                elif isinstance(assigned_el, ast.Name):
                    is_mutator = assigned_el.id in aliases
                if is_mutator:
                    aliases.add(target_el.id)
                    changed = True
        for name, value in _module_scope_named_exprs(tree):
            if isinstance(value, ast.Attribute):
                chain = _attribute_chain(value)
                if len(chain) == 2 and chain[0] in pytestmark_names and chain[1] in _MARKER_MUTATION_METHODS and name not in aliases:
                    aliases.add(name)
                    changed = True
            elif isinstance(value, ast.Name) and value.id in aliases and name not in aliases:
                aliases.add(name)
                changed = True
    return frozenset(aliases)


def _class_skip_valued_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    class_def: ast.ClassDef,
    aliases: Mapping[str, tuple[str, ...]],
    base_names: frozenset[str],
) -> frozenset[str]:
    local_names: set[str] = set()
    mutators: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        known = frozenset(base_names) | frozenset(local_names)
        for statement in class_def.body:
            value: ast.expr | None = None
            targets: list[ast.expr] = []
            if isinstance(statement, ast.Assign):
                value = statement.value
                targets = list(statement.targets)
            elif isinstance(statement, ast.AnnAssign | ast.AugAssign) and statement.value is not None:
                value = statement.value
                targets = [statement.target]
            if isinstance(value, ast.Attribute):
                chain = _attribute_chain(value)
                if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS:
                    for target in targets:
                        for name in _target_names(target):
                            if mutators.get(name) != chain[0]:
                                mutators[name] = chain[0]
                                changed = True
            if value is not None and _expr_skips(value, aliases, known):
                for target in targets:
                    for name in _value_names(target):
                        if name not in local_names:
                            local_names.add(name)
                            changed = True
            for sub in ast.walk(statement):
                if not isinstance(sub, ast.Call):
                    continue
                container: str | None = None
                if isinstance(sub.func, ast.Name) and sub.func.id in mutators:
                    container = mutators[sub.func.id]
                else:
                    chain = _attribute_chain(sub.func)
                    if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and isinstance(sub.func, ast.Attribute):
                        container = chain[0]
                if container is None:
                    continue
                if any(_expr_skips(argument, aliases, known) for argument in sub.args) and container not in local_names:
                    local_names.add(container)
                    changed = True
    return frozenset(f"{class_def.name}.{name}" for name in local_names)


def _expr_calls_helpers(
    expr: ast.AST,
    helpers: frozenset[str],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if not helpers:
        return False
    return any(isinstance(sub, ast.Call) and any(chain and chain[-1] in helpers for chain in _resolve_chain_candidates(sub.func, alias_candidates)) for sub in ast.walk(expr))


def _skip_valued_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]] | None = None,
    skip_return_helpers: frozenset[str] = frozenset(),
) -> frozenset[str]:
    names: set[str] = set()
    pytestmark_names = _pytestmark_names(tree)
    collector = _ModuleScopeCollector(pytestmark_names, _pytestmark_mutator_aliases(tree, pytestmark_names))
    collector.visit(tree)
    candidates = alias_candidates or {}
    changed = True
    while changed:
        changed = False
        known = frozenset(names)
        for statement in _iter_module_scope_statements(tree.body):
            value: ast.expr | None = None
            targets: list[ast.expr] = []
            if isinstance(statement, ast.Assign):
                value = statement.value
                targets = list(statement.targets)
            elif isinstance(statement, ast.AnnAssign | ast.AugAssign) and statement.value is not None:
                value = statement.value
                targets = [statement.target]
            if value is None:
                continue
            if not _expr_skips(value, aliases, known) and not _expr_calls_helpers(value, skip_return_helpers, candidates):
                continue
            for target in targets:
                for name in _value_names(target):
                    if name not in names:
                        names.add(name)
                        changed = True
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.For | ast.AsyncFor):
                continue
            if not _expr_skips(statement.iter, aliases, known) and not _expr_calls_helpers(statement.iter, skip_return_helpers, candidates):
                continue
            for name in _value_names(statement.target):
                if name not in names:
                    names.add(name)
                    changed = True
        for name, named_value in _module_scope_named_exprs(tree):
            if name in names:
                source_name = _unwrapped_name(named_value)
                if source_name is not None and source_name not in names:
                    names.add(source_name)
                    changed = True
                continue
            if _expr_skips(named_value, aliases, known) or _expr_calls_helpers(named_value, skip_return_helpers, candidates):
                names.add(name)
                changed = True
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.Assign | ast.AnnAssign):
                continue
            for target_el, assigned_el in _assignment_pairs(statement):
                if not isinstance(target_el, ast.Name) or target_el.id not in names:
                    continue
                source_name = _unwrapped_name(assigned_el)
                if source_name is not None and source_name not in names:
                    names.add(source_name)
                    changed = True
        for class_def in (node for node in tree.body if isinstance(node, ast.ClassDef)):
            for dotted in _class_skip_valued_names(class_def, aliases, known):
                if dotted not in names:
                    names.add(dotted)
                    changed = True
        for call in collector.calls:
            chain = _attribute_chain(call.func)
            if not chain or chain[-1] not in _MARKER_MUTATION_METHODS or not isinstance(call.func, ast.Attribute):
                continue
            if len(chain) == 2 and chain[0] in {"list", "set"} and call.args:
                target_name = _unwrapped_name(call.args[0])
                if target_name is not None and target_name not in names and any(_expr_skips(argument, aliases, known) or _expr_calls_helpers(argument, skip_return_helpers, candidates) for argument in call.args[1:]):
                    names.add(target_name)
                    changed = True
            elif len(chain) == 2:
                target_name = chain[0]
                if target_name not in names and any(_expr_skips(argument, aliases, known) or _expr_calls_helpers(argument, skip_return_helpers, candidates) for argument in call.args):
                    names.add(target_name)
                    changed = True
            elif len(chain) == 3 and isinstance(call.func.value, ast.Attribute) and isinstance(call.func.value.value, ast.Name):
                target_name = f"{chain[0]}.{chain[1]}"
                if target_name not in names and any(_expr_skips(argument, aliases, known) or _expr_calls_helpers(argument, skip_return_helpers, candidates) for argument in call.args):
                    names.add(target_name)
                    changed = True
    return frozenset(names)


def _function_local_skip_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, tuple[str, ...]],
    base_names: frozenset[str],
) -> frozenset[str]:
    names: set[str] = set(base_names)
    changed = True
    while changed:
        changed = False
        known = frozenset(names)
        for child in _body_nodes(function):
            if isinstance(child, ast.Assign):
                if _expr_skips(child.value, aliases, known):
                    for target in child.targets:
                        for name in _value_names(target):
                            if name not in names:
                                names.add(name)
                                changed = True
            elif isinstance(child, ast.AnnAssign | ast.AugAssign) and child.value is not None:
                if _expr_skips(child.value, aliases, known):
                    for name in _value_names(child.target):
                        if name not in names:
                            names.add(name)
                            changed = True
            elif isinstance(child, ast.For | ast.AsyncFor):
                if _expr_skips(child.iter, aliases, known):
                    for name in _value_names(child.target):
                        if name not in names:
                            names.add(name)
                            changed = True
            elif isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
                if child.target.id not in names and _expr_skips(child.value, aliases, known):
                    names.add(child.target.id)
                    changed = True
                elif child.target.id in names:
                    source_name = _unwrapped_name(child.value)
                    if source_name is not None and source_name not in names:
                        names.add(source_name)
                        changed = True
            elif isinstance(child, ast.Call):
                chain = _attribute_chain(child.func)
                if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and isinstance(child.func, ast.Attribute):
                    target_name: str | None = None
                    skip_arguments: Sequence[ast.expr] = ()
                    if chain[0] not in {"list", "set"}:
                        target_name = chain[0]
                        skip_arguments = child.args
                    elif chain[0] in {"list", "set"} and child.args and _unwrapped_name(child.args[0]) is not None:
                        target_name = _unwrapped_name(child.args[0])
                        skip_arguments = child.args[1:]
                    if target_name is not None and target_name not in names and any(_expr_skips(arg, aliases, known) for arg in skip_arguments):
                        names.add(target_name)
                        changed = True
    return frozenset(names)


def _function_pytestmark_aliases(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str],
) -> tuple[frozenset[str], frozenset[str]]:
    global_names = _function_global_names(function)
    shadowed = _function_local_shadow_names(function, pytestmark_names | mutator_aliases, global_names)
    containers: set[str] = set(pytestmark_names) - shadowed
    mutators: set[str] = set(mutator_aliases) - shadowed
    changed = True
    while changed:
        changed = False
        for child in _body_nodes(function):
            if isinstance(child, ast.Assign):
                value = child.value
                target_names = [name for target in child.targets for name in _value_names(target)]
            elif (isinstance(child, ast.AnnAssign) and child.value is not None and isinstance(child.target, ast.Name)) or (isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name)):
                value = child.value
                target_names = [child.target.id]
            else:
                continue
            pairs = _assignment_pairs(child) if isinstance(child, ast.Assign | ast.AnnAssign) else ()
            for target_el, assigned_el in pairs:
                if isinstance(target_el, ast.Name) and isinstance(assigned_el, ast.Name):
                    if assigned_el.id in containers and target_el.id not in containers:
                        containers.add(target_el.id)
                        changed = True
                    if assigned_el.id in mutators and target_el.id not in mutators:
                        mutators.add(target_el.id)
                        changed = True
            is_container = False
            is_mutator = False
            if isinstance(value, ast.Name):
                is_container = value.id in containers
                is_mutator = value.id in mutators
            elif isinstance(value, ast.Attribute):
                chain = _attribute_chain(value)
                is_mutator = len(chain) == 2 and chain[0] in containers and chain[1] in _MARKER_MUTATION_METHODS
            for name in target_names:
                if is_container and name not in containers:
                    containers.add(name)
                    changed = True
                if is_mutator and name not in mutators:
                    mutators.add(name)
                    changed = True
    return frozenset(containers), frozenset(mutators)


def _expanded_sequence_elements(value: ast.Tuple | ast.List) -> list[ast.expr] | None:
    elements: list[ast.expr] = []
    for element in value.elts:
        if isinstance(element, ast.Starred):
            inner = element.value
            if not isinstance(inner, ast.List | ast.Tuple):
                return None
            nested = _expanded_sequence_elements(inner)
            if nested is None:
                return None
            elements.extend(nested)
        else:
            elements.append(element)
    return elements


def _iter_unpacked_pairs(target: ast.AST, value: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    if isinstance(target, ast.Tuple | ast.List) and isinstance(value, ast.Tuple | ast.List):
        value_elements = _expanded_sequence_elements(value)
        if value_elements is None:
            yield target, value
            return
        star_indices = [index for index, element in enumerate(target.elts) if isinstance(element, ast.Starred)]
        if not star_indices and len(target.elts) == len(value_elements):
            for element, assigned in zip(target.elts, value_elements, strict=True):
                yield from _iter_unpacked_pairs(element, assigned)
            return
        if len(star_indices) == 1 and len(value_elements) >= len(target.elts) - 1:
            star_index = star_indices[0]
            after_count = len(target.elts) - star_index - 1
            for element, assigned in zip(target.elts[:star_index], value_elements[:star_index], strict=True):
                yield from _iter_unpacked_pairs(element, assigned)
            end = len(value_elements) - after_count
            middle = ast.List(elts=list(value_elements[star_index:end]), ctx=ast.Load())
            yield from _iter_unpacked_pairs(target.elts[star_index].value, middle)
            for element, assigned in zip(target.elts[star_index + 1 :], value_elements[end:], strict=True):
                yield from _iter_unpacked_pairs(element, assigned)
            return
    yield target, value


def _assignment_pairs(statement: ast.Assign | ast.AnnAssign) -> Iterator[tuple[ast.AST, ast.AST]]:
    value = statement.value
    if value is None:
        return
    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
    for target in targets:
        yield from _iter_unpacked_pairs(target, value)


def _is_effective_pytestmark_target(
    target: ast.AST,
    pytestmark_names: frozenset[str],
    global_names: frozenset[str] | None = None,
) -> bool:
    if isinstance(target, ast.Name):
        return target.id in pytestmark_names and (global_names is None or target.id in global_names)
    if isinstance(target, ast.Subscript):
        base = _unwrapped_name(target.value)
        return base is not None and base in pytestmark_names
    return False


def _target_contains_pytestmark(
    target: ast.AST,
    pytestmark_names: frozenset[str],
    global_names: frozenset[str] | None = None,
) -> bool:
    if _is_effective_pytestmark_target(target, pytestmark_names, global_names):
        return True
    if isinstance(target, ast.Tuple | ast.List):
        return any(_target_contains_pytestmark(element, pytestmark_names, global_names) for element in target.elts)
    if isinstance(target, ast.Starred):
        return _target_contains_pytestmark(target.value, pytestmark_names, global_names)
    return False


def _pytestmark_target_values(
    target: ast.AST,
    value: ast.expr,
    pytestmark_names: frozenset[str],
    global_names: frozenset[str] | None = None,
) -> Iterator[ast.expr]:
    for pair_target, pair_value in _iter_unpacked_pairs(target, value):
        if _target_contains_pytestmark(pair_target, pytestmark_names, global_names) and isinstance(pair_value, ast.expr):
            yield pair_value


def _pytestmark_assignment_values(
    statement: ast.Assign,
    pytestmark_names: frozenset[str],
    global_names: frozenset[str] | None = None,
) -> list[ast.expr]:
    values: list[ast.expr] = []
    for target in statement.targets:
        values.extend(_pytestmark_target_values(target, statement.value, pytestmark_names, global_names))
    return values


def _function_global_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    names: set[str] = set()
    for child in _body_nodes(node):
        if isinstance(child, ast.Global):
            names.update(child.names)
    return frozenset(names)


def _function_local_shadow_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    candidates: frozenset[str],
    global_names: frozenset[str],
) -> frozenset[str]:
    local: set[str] = set(_function_parameter_names(node))
    for child in _body_nodes(node):
        if isinstance(child, ast.Assign):
            for target in child.targets:
                local.update(_target_names(target))
        elif isinstance(child, ast.AnnAssign | ast.AugAssign):
            local.update(_target_names(child.target))
        elif isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
            local.add(child.target.id)
        elif isinstance(child, ast.For | ast.AsyncFor):
            local.update(_target_names(child.target))
        elif isinstance(child, ast.With | ast.AsyncWith):
            for item in child.items:
                if item.optional_vars is not None:
                    local.update(_target_names(item.optional_vars))
        elif isinstance(child, ast.ExceptHandler) and child.name is not None:
            local.add(child.name)
        elif isinstance(child, ast.Import):
            for alias in child.names:
                local.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(child, ast.ImportFrom):
            for alias in child.names:
                if alias.name != "*":
                    local.add(alias.asname or alias.name)
        elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            local.add(child.name)
    return frozenset(name for name in local - set(global_names) if name in candidates)


def _function_parameter_defaults(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, ast.expr]:
    positional = [argument.arg for argument in (*node.args.posonlyargs, *node.args.args)]
    defaults = node.args.defaults
    offset = len(positional) - len(defaults)
    result: dict[str, ast.expr] = {}
    for index, default in enumerate(defaults):
        result[positional[offset + index]] = default
    for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
        if default is not None:
            result[argument.arg] = default
    return result


def _function_parameter_origins(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, frozenset[str]]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    params = _function_parameter_names(node)
    if not params:
        return {}
    origins: dict[str, set[str]] = {name: {name} for name in params}

    def origins_for(value: ast.AST) -> set[str]:
        found: set[str] = set()
        for name in _free_name_references(value):
            found.update(origins.get(name, set()))
        return found

    def apply_assignment(target: ast.AST, value: ast.expr, *, replace: bool) -> bool:
        if not isinstance(target, ast.Name):
            return False
        found = origins_for(value)
        if replace:
            if found:
                origins[target.id] = found
            else:
                origins.pop(target.id, None)
            return True
        if found and not found <= origins.get(target.id, set()):
            origins.setdefault(target.id, set()).update(found)
            return True
        return False

    def apply_mutation_calls(statement: ast.AST) -> bool:
        changed_here = False
        for child in ast.walk(statement):
            if not isinstance(child, ast.Call):
                continue
            chain = _attribute_chain(child.func)
            container: str | None = None
            arguments: Sequence[ast.expr] = ()
            if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and isinstance(child.func, ast.Attribute):
                container = chain[0]
                arguments = child.args
            elif chain and chain[0] in {"list", "set"} and len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and child.args and isinstance(child.args[0], ast.Name):
                container = child.args[0].id
                arguments = child.args[1:]
            if container is None:
                continue
            found: set[str] = set()
            for argument in arguments:
                found.update(origins_for(argument))
            if found and not found <= origins.get(container, set()):
                origins.setdefault(container, set()).update(found)
                changed_here = True
        return changed_here

    for statement in node.body:
        if isinstance(statement, ast.Assign):
            for target, value in _assignment_pairs(statement):
                apply_assignment(target, value, replace=True)
        elif isinstance(statement, ast.AnnAssign | ast.AugAssign) and statement.value is not None:
            apply_assignment(statement.target, statement.value, replace=True)
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.NamedExpr):
            apply_assignment(statement.value.target, statement.value.value, replace=True)
        elif isinstance(statement, ast.Expr | ast.Call):
            apply_mutation_calls(statement)
    changed = True
    while changed:
        changed = False
        for child in _body_nodes(node):
            pairs: list[tuple[ast.AST, ast.expr]] = []
            if isinstance(child, ast.Assign):
                pairs = list(_assignment_pairs(child))
            elif (isinstance(child, ast.AnnAssign | ast.AugAssign) and child.value is not None) or (isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name)):
                pairs = [(child.target, child.value)]
            for target, value in pairs:
                if apply_assignment(target, value, replace=False):
                    changed = True
            if isinstance(child, ast.Call) and apply_mutation_calls(child):
                changed = True
    return {name: frozenset(values) for name, values in origins.items()}


def _helper_parameter_mutation_targets(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, tuple[str, ...]],
    local_skips: frozenset[str],
) -> dict[str, frozenset[str] | None]:
    params = set(_function_parameter_names(function))
    if not params:
        return {}
    local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
    origins = _function_parameter_origins(function)
    mutated: dict[str, frozenset[str] | None] = {}
    rebound: set[str] = set()
    pure_rebinds: dict[int, set[str]] = {}
    for statement in function.body:
        if isinstance(statement, ast.Assign):
            statement_pairs = list(_assignment_pairs(statement))
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            statement_pairs = [(statement.target, statement.value)]
        else:
            continue
        rebound_names: set[str] = set()
        for target, value in statement_pairs:
            if isinstance(target, ast.Name) and target.id in params and target.id not in _free_name_references(value):
                rebound_names.add(target.id)
        if rebound_names:
            pure_rebinds[id(statement)] = rebound_names

    def record(container: str, expression: ast.expr) -> None:
        if container in rebound or container not in origins:
            return
        if _expr_skips(expression, aliases, local_skips):
            mutated[container] = None
            return
        found: set[str] = set()
        for name in _free_name_references(expression):
            found.update(origins.get(name, frozenset()))
        found &= params
        found.discard(container)
        if not found:
            return
        existing = mutated.get(container, frozenset())
        if existing is not None:
            mutated[container] = existing | found

    for child in _body_nodes(function):
        if isinstance(child, ast.Call):
            for chain in _resolve_chain_candidates(child.func, local_aliases):
                if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and chain[0] in params:
                    for argument in child.args:
                        record(chain[0], argument)
                elif chain and chain[0] in {"list", "set"} and len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and child.args and isinstance(child.args[0], ast.Name) and child.args[0].id in params:
                    for argument in child.args[1:]:
                        record(child.args[0].id, argument)
            lambda_callee = _reduce_immediate_lambda_callee(child.func, aliases, local_skips)
            if isinstance(lambda_callee, ast.Lambda):
                substituted = _substitute_lambda_body(lambda_callee, child, aliases, local_skips)
                for sub in ast.walk(substituted):
                    if not isinstance(sub, ast.Call):
                        continue
                    for chain in _resolve_chain_candidates(sub.func, local_aliases):
                        if len(chain) == 2 and chain[1] in _MARKER_MUTATION_METHODS and chain[0] in params:
                            for argument in sub.args:
                                record(chain[0], argument)
        elif isinstance(child, ast.Assign):
            rebound.update(pure_rebinds.get(id(child), set()))
            for target in child.targets:
                for name in _value_names(target):
                    if name in params:
                        record(name, child.value)
        elif isinstance(child, ast.AnnAssign | ast.AugAssign) and child.value is not None:
            if isinstance(child, ast.AnnAssign):
                rebound.update(pure_rebinds.get(id(child), set()))
            for name in _value_names(child.target):
                if name in params:
                    record(name, child.value)
    return mutated


def _function_kwarg_name(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    kwarg = node.args.kwarg
    return kwarg.arg if kwarg is not None else None


def _bound_call_arguments(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    call: ast.Call,
    params: Sequence[str],
    defaults: Mapping[str, ast.expr] | None = None,
    kwarg_param: str | None = None,
) -> dict[str, ast.expr]:
    bound: dict[str, ast.expr] = {}
    named_params = set(params)
    extra_keyword_values: list[ast.expr] = []
    expanded_args: list[ast.expr] = []
    for argument in call.args:
        if isinstance(argument, ast.Starred) and isinstance(argument.value, ast.List | ast.Tuple):
            expanded_args.extend(argument.value.elts)
        else:
            expanded_args.append(argument)
    for index, argument in enumerate(expanded_args):
        if index < len(params):
            bound[params[index]] = argument
    for keyword in call.keywords:
        if keyword.arg is not None:
            bound[keyword.arg] = keyword.value
            if keyword.arg not in named_params:
                extra_keyword_values.append(keyword.value)
        else:
            mapping_entries = _keyword_mapping_entries(keyword.value)
            if mapping_entries is not None:
                for name, value in mapping_entries:
                    bound[name] = value
                    if name not in named_params:
                        extra_keyword_values.append(value)
            else:
                extra_keyword_values.append(keyword.value)
    if kwarg_param is not None:
        bound[kwarg_param] = ast.List(elts=extra_keyword_values, ctx=ast.Load())
    if defaults is not None:
        for param in params:
            if param not in bound and param in defaults:
                bound[param] = defaults[param]
    return bound


def _parameter_mutating_helper_specs(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
) -> dict[str, tuple[tuple[str, ...], dict[str, frozenset[str] | None], dict[str, ast.expr], str | None]]:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    specs: dict[str, tuple[tuple[str, ...], dict[str, frozenset[str] | None], dict[str, ast.expr], str | None]] = {}
    for function in functions:
        params = _function_parameter_names(function)
        if not params:
            continue
        local_skips = _function_local_skip_names(function, aliases, skip_names)
        mutated = _helper_parameter_mutation_targets(function, aliases, local_skips)
        if mutated:
            specs[function.name] = (params, mutated, _function_parameter_defaults(function), _function_kwarg_name(function))
    changed = True
    while changed:
        changed = False
        for function in functions:
            params = _function_parameter_names(function)
            if not params:
                continue
            param_set = set(params)
            existing = specs.get(function.name)
            mutated: dict[str, frozenset[str] | None] = dict(existing[1]) if existing is not None else {}
            origins = _function_parameter_origins(function)
            local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
            defaults = _function_parameter_defaults(function)
            kwarg_name = _function_kwarg_name(function)
            for child in _body_nodes(function):
                if not isinstance(child, ast.Call):
                    continue
                chains = _resolve_chain_candidates(child.func, local_aliases)
                for chain in chains:
                    if not chain:
                        continue
                    spec = specs.get(chain[-1])
                    if spec is None:
                        continue
                    callee_params, callee_mutated, callee_defaults, callee_kwarg = spec
                    bound = _bound_call_arguments(child, callee_params, callee_defaults, callee_kwarg)
                    for callee_container, callee_sources in callee_mutated.items():
                        container_value = bound.get(callee_container)
                        if container_value is None:
                            continue
                        caller_containers: set[str] = set()
                        for name in _free_name_references(container_value):
                            caller_containers.update(origins.get(name, frozenset()))
                        caller_containers &= param_set
                        for caller_container in caller_containers:
                            if callee_sources is None:
                                mutated[caller_container] = None
                                continue
                            caller_sources: set[str] = set()
                            for source_param in callee_sources:
                                source_value = bound.get(source_param)
                                if source_value is None:
                                    continue
                                for name in _free_name_references(source_value):
                                    caller_sources.update(origins.get(name, frozenset()))
                            caller_sources &= param_set
                            caller_sources.discard(caller_container)
                            if not caller_sources:
                                continue
                            existing_sources = mutated.get(caller_container, frozenset())
                            if existing_sources is not None:
                                mutated[caller_container] = existing_sources | caller_sources
            if mutated and (existing is None or mutated != existing[1]):
                specs[function.name] = (params, mutated, defaults, kwarg_name)
                changed = True
    return specs


def _pytestmark_parameter_source_specs(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str],
) -> dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]]:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    module_lambdas = _named_lambda_assignments(tuple(_iter_module_scope_statements(tree.body)))
    module_aliases = _module_alias_candidates(tree)
    specs: dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]] = {}
    for function in functions:
        params = _function_parameter_names(function)
        if not params:
            continue
        origins = _function_parameter_origins(function)
        defaults = _function_parameter_defaults(function)
        kwarg_name = _function_kwarg_name(function)
        local_containers, local_mutators = _function_pytestmark_aliases(function, pytestmark_names, mutator_aliases)
        global_names = _function_global_names(function)
        local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
        local_lambda_specs = _lambda_mutation_source_specs(_named_lambda_assignments(_body_nodes(function)), local_containers, local_mutators)
        sources: set[str] = set()
        for child in _body_nodes(function):
            values: list[ast.expr] = []
            if isinstance(child, ast.Assign):
                values = _pytestmark_assignment_values(child, local_containers, global_names)
            elif (isinstance(child, ast.AnnAssign | ast.AugAssign) and child.value is not None and _is_effective_pytestmark_target(child.target, local_containers, global_names)) or (
                isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name) and _is_effective_pytestmark_target(child.target, local_containers, global_names)
            ):
                values = [child.value]
            elif isinstance(child, ast.Call):
                arguments = _pytestmark_mutation_arguments(child, local_containers, local_mutators)
                if arguments is not None:
                    values = list(arguments)
                for chain in _resolve_chain_candidates(child.func, local_aliases):
                    if not chain:
                        continue
                    local_spec = local_lambda_specs.get(chain[-1])
                    if local_spec is None:
                        continue
                    cparams, csources, cdefaults, ckwarg = local_spec
                    bound = _bound_call_arguments(child, cparams, cdefaults, ckwarg)
                    for param in csources:
                        value = bound.get(param)
                        if value is None:
                            continue
                        for name in _free_name_references(value):
                            sources.update(origins.get(name, frozenset()))
            for value in values:
                for name in _free_name_references(value):
                    sources.update(origins.get(name, frozenset()))
        if sources:
            specs[function.name] = (params, frozenset(sources), defaults, kwarg_name)
    specs.update(_lambda_mutation_source_specs(module_lambdas, pytestmark_names, mutator_aliases))
    changed = True
    while changed:
        changed = False
        for function in functions:
            params = _function_parameter_names(function)
            if not params:
                continue
            origins = _function_parameter_origins(function)
            defaults = _function_parameter_defaults(function)
            kwarg_name = _function_kwarg_name(function)
            local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
            existing = specs.get(function.name)
            sources = set(existing[1]) if existing is not None else set()
            for child in _body_nodes(function):
                if not isinstance(child, ast.Call):
                    continue
                chains = _resolve_chain_candidates(child.func, local_aliases)
                for chain in chains:
                    if not chain:
                        continue
                    spec = specs.get(chain[-1])
                    if spec is None:
                        continue
                    callee_params, callee_sources, callee_defaults, callee_kwarg = spec
                    bound = _bound_call_arguments(child, callee_params, callee_defaults, callee_kwarg)
                    for param in callee_sources:
                        value = bound.get(param)
                        if value is None:
                            continue
                        for name in _free_name_references(value):
                            sources.update(origins.get(name, frozenset()))
            if sources and (existing is None or frozenset(sources) != existing[1]):
                specs[function.name] = (params, frozenset(sources), defaults, kwarg_name)
                changed = True
        for name, lambda_node in module_lambdas:
            params = _lambda_parameter_names(lambda_node)
            if not params:
                continue
            param_set = set(params)
            existing = specs.get(name)
            sources = set(existing[1]) if existing is not None else set()
            for sub in ast.walk(lambda_node.body):
                if not isinstance(sub, ast.Call):
                    continue
                for chain in _resolve_chain_candidates(sub.func, module_aliases):
                    if not chain:
                        continue
                    spec = specs.get(chain[-1])
                    if spec is None:
                        continue
                    callee_params, callee_sources, callee_defaults, callee_kwarg = spec
                    bound = _bound_call_arguments(sub, callee_params, callee_defaults, callee_kwarg)
                    for param in callee_sources:
                        value = bound.get(param)
                        if value is None:
                            continue
                        for found in _free_name_references(value):
                            if found in param_set:
                                sources.add(found)
            if sources and (existing is None or frozenset(sources) != existing[1]):
                kwarg = lambda_node.args.kwarg
                specs[name] = (params, frozenset(sources), _lambda_parameter_defaults(lambda_node), kwarg.arg if kwarg is not None else None)
                changed = True
    return specs


def _helper_return_parameter_specs(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]]:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    specs: dict[str, tuple[tuple[str, ...], frozenset[str], dict[str, ast.expr], str | None]] = {}
    for function in functions:
        params = _function_parameter_names(function)
        if not params:
            continue
        origins = _function_parameter_origins(function)
        sources: set[str] = set()
        for child in _body_nodes(function):
            if not isinstance(child, ast.Return) or child.value is None:
                continue
            for name in _free_name_references(child.value):
                sources.update(origins.get(name, frozenset()))
        sources &= set(params)
        if sources:
            specs[function.name] = (params, frozenset(sources), _function_parameter_defaults(function), _function_kwarg_name(function))
    for name, lambda_node in _named_lambda_assignments(tuple(_iter_module_scope_statements(tree.body))):
        params = _lambda_parameter_names(lambda_node)
        if not params:
            continue
        param_set = set(params)
        sources = {found for found in _free_name_references(lambda_node.body) if found in param_set}
        if sources:
            kwarg = lambda_node.args.kwarg
            specs[name] = (params, frozenset(sources), _lambda_parameter_defaults(lambda_node), kwarg.arg if kwarg is not None else None)
    changed = True
    while changed:
        changed = False
        for function in functions:
            params = _function_parameter_names(function)
            if not params:
                continue
            origins = _function_parameter_origins(function)
            param_set = set(params)
            local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
            existing = specs.get(function.name)
            sources = set(existing[1]) if existing is not None else set()
            defaults = _function_parameter_defaults(function)
            kwarg_name = _function_kwarg_name(function)
            for child in _body_nodes(function):
                if not isinstance(child, ast.Return) or child.value is None:
                    continue
                for sub in ast.walk(child.value):
                    if not isinstance(sub, ast.Call):
                        continue
                    for chain in _resolve_chain_candidates(sub.func, local_aliases):
                        if not chain:
                            continue
                        spec = specs.get(chain[-1])
                        if spec is None:
                            continue
                        callee_params, callee_sources, callee_defaults, callee_kwarg = spec
                        bound = _bound_call_arguments(sub, callee_params, callee_defaults, callee_kwarg)
                        for param in callee_sources:
                            value = bound.get(param)
                            if value is None:
                                continue
                            for name in _free_name_references(value):
                                sources.update(origins.get(name, frozenset()))
            sources &= param_set
            if sources and (existing is None or frozenset(sources) != existing[1]):
                specs[function.name] = (params, frozenset(sources), defaults, kwarg_name)
                changed = True
    return specs


def _helper_parameter_returns_skip(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
    skip_return_helpers: frozenset[str],
    module_aliases: Mapping[str, frozenset[tuple[str, ...]]],
    expressions: Sequence[ast.expr],
) -> bool:
    specs = _helper_return_parameter_specs(tree, aliases)
    if not specs:
        return False
    for expression in expressions:
        for sub in ast.walk(expression):
            if not isinstance(sub, ast.Call):
                continue
            for chain in _resolve_chain_candidates(sub.func, module_aliases):
                if not chain:
                    continue
                spec = specs.get(chain[-1])
                if spec is None:
                    continue
                params, source_params, defaults, kwarg_name = spec
                bound = _bound_call_arguments(sub, params, defaults, kwarg_name)
                for param in source_params:
                    value = bound.get(param)
                    if value is None:
                        continue
                    if _value_yields_skip(value, aliases, skip_names, skip_return_helpers, module_aliases):
                        return True
    return False


def _pytestmark_mutating_helpers(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str],
    skip_names: frozenset[str],
) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    helpers: set[str] = set()
    for function in functions:
        local_skips = _function_local_skip_names(function, aliases, skip_names)
        local_containers, local_mutators = _function_pytestmark_aliases(function, pytestmark_names, mutator_aliases)
        global_names = _function_global_names(function)
        local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
        local_lambdas = _named_lambda_assignments(_body_nodes(function))
        local_lambda_nodes = dict(local_lambdas)
        local_lambda_specs = _lambda_mutation_source_specs(local_lambdas, local_containers, local_mutators)
        for child in _body_nodes(function):
            mutates = False
            if isinstance(child, ast.Call):
                arguments = _pytestmark_mutation_arguments(child, local_containers, local_mutators)
                if arguments is not None:
                    mutates = any(_expr_skips(argument, aliases, local_skips) for argument in arguments)
                if not mutates:
                    for chain in _resolve_chain_candidates(child.func, local_aliases):
                        if not chain:
                            continue
                        lambda_node = local_lambda_nodes.get(chain[-1])
                        if lambda_node is not None and _lambda_body_mutates_pytestmark(lambda_node, local_containers, local_mutators, aliases, local_skips):
                            mutates = True
                            break
                        local_spec = local_lambda_specs.get(chain[-1])
                        if local_spec is None:
                            continue
                        cparams, csources, cdefaults, ckwarg = local_spec
                        bound = _bound_call_arguments(child, cparams, cdefaults, ckwarg)
                        if any(param in bound and _expr_skips(bound[param], aliases, local_skips) for param in csources):
                            mutates = True
                            break
            elif isinstance(child, ast.Assign):
                mutates = any(_expr_skips(value, aliases, local_skips) for value in _pytestmark_assignment_values(child, local_containers, global_names))
            elif isinstance(child, ast.AnnAssign | ast.AugAssign) and child.value is not None:
                mutates = _is_effective_pytestmark_target(child.target, local_containers, global_names) and _expr_skips(child.value, aliases, local_skips)
            elif isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name) and _is_effective_pytestmark_target(child.target, local_containers, global_names):
                mutates = _expr_skips(child.value, aliases, local_skips)
            if mutates:
                helpers.add(function.name)
                break
    for target, value in _named_lambda_assignments(tuple(_iter_module_scope_statements(tree.body))):
        if _lambda_body_mutates_pytestmark(value, pytestmark_names, mutator_aliases, aliases, skip_names):
            helpers.add(target)
    param_specs = _parameter_mutating_helper_specs(tree, aliases, skip_names)
    source_specs = _pytestmark_parameter_source_specs(tree, aliases, pytestmark_names, mutator_aliases)
    changed = True
    while changed:
        changed = False
        for function in functions:
            if function.name in helpers:
                continue
            local_containers, local_mutators = _function_pytestmark_aliases(function, pytestmark_names, mutator_aliases)
            local_aliases = _function_local_aliases(function, _single_alias_candidates(aliases))
            local_skips = _function_local_skip_names(function, aliases, skip_names)
            for child in _body_nodes(function):
                if not isinstance(child, ast.Call):
                    continue
                chains = _resolve_chain_candidates(child.func, local_aliases)
                for chain in chains:
                    if not chain:
                        continue
                    if chain[-1] in helpers:
                        helpers.add(function.name)
                        changed = True
                        break
                    source_spec = source_specs.get(chain[-1])
                    if source_spec is not None:
                        callee_params, callee_sources, callee_defaults, callee_kwarg = source_spec
                        bound = _bound_call_arguments(child, callee_params, callee_defaults, callee_kwarg)
                        if any(param in bound and _value_yields_skip(bound[param], aliases, local_skips, frozenset(), local_aliases) for param in callee_sources):
                            helpers.add(function.name)
                            changed = True
                            break
                    spec = param_specs.get(chain[-1])
                    if spec is None:
                        continue
                    callee_params, callee_mutated, callee_defaults, callee_kwarg = spec
                    bound = _bound_call_arguments(child, callee_params, callee_defaults, callee_kwarg)
                    for container_param, source_params in callee_mutated.items():
                        container_value = bound.get(container_param)
                        if container_value is None:
                            continue
                        resolves_pytestmark = any(len(resolved) == 1 and (resolved[0] in local_containers or resolved[0] in local_mutators) for resolved in _resolve_chain_candidates(container_value, local_aliases))
                        if not resolves_pytestmark:
                            continue
                        if source_params is None:
                            helpers.add(function.name)
                            changed = True
                            break
                        for source_param in source_params:
                            source_value = bound.get(source_param)
                            if source_value is not None and _expr_skips(source_value, aliases, local_skips):
                                helpers.add(function.name)
                                changed = True
                                break
                        if function.name in helpers:
                            break
                    if function.name in helpers:
                        break
                if function.name in helpers:
                    break
    return frozenset(helpers)


def _helper_parameter_mutates_pytestmark(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
    skip_return_helpers: frozenset[str],
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str],
    calls: Sequence[ast.Call],
) -> bool:
    specs = _parameter_mutating_helper_specs(tree, aliases, skip_names)
    if not specs:
        return False
    module_aliases = _module_alias_candidates(tree)
    for call in calls:
        chains = _resolve_chain_candidates(call.func, module_aliases)
        for chain in chains:
            if not chain:
                continue
            spec = specs.get(chain[-1])
            if spec is None:
                continue
            params, mutated, defaults, kwarg_name = spec
            bound = _bound_call_arguments(call, params, defaults, kwarg_name)
            for container_param, source_params in mutated.items():
                value = bound.get(container_param)
                if value is None:
                    continue
                resolves_pytestmark = any(len(resolved) == 1 and (resolved[0] in pytestmark_names or resolved[0] in mutator_aliases) for resolved in _resolve_chain_candidates(value, module_aliases))
                if not resolves_pytestmark:
                    continue
                if source_params is None:
                    return True
                for source_param in source_params:
                    source_value = bound.get(source_param)
                    if source_value is None:
                        continue
                    if _value_yields_skip(source_value, aliases, skip_names, skip_return_helpers, module_aliases):
                        return True
    return False


def _helper_parameter_sets_pytestmark(
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
    skip_return_helpers: frozenset[str],
    module_aliases: Mapping[str, frozenset[tuple[str, ...]]],
    pytestmark_names: frozenset[str],
    mutator_aliases: frozenset[str],
    calls: Sequence[ast.Call],
) -> bool:
    specs = _pytestmark_parameter_source_specs(tree, aliases, pytestmark_names, mutator_aliases)
    if not specs:
        return False
    for call in calls:
        chain = _resolve_chain(call.func, aliases)
        if not chain:
            continue
        spec = specs.get(chain[-1])
        if spec is None:
            continue
        params, source_params, defaults, kwarg_name = spec
        bound = _bound_call_arguments(call, params, defaults, kwarg_name)
        for param in source_params:
            value = bound.get(param)
            if value is None:
                continue
            if _value_yields_skip(value, aliases, skip_names, skip_return_helpers, module_aliases):
                return True
    return False


def _module_scope_skip(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skipping_helpers: frozenset[str],
) -> bool:
    pytestmark_names = _pytestmark_names(tree)
    mutator_aliases = _pytestmark_mutator_aliases(tree, pytestmark_names)
    module_aliases = _module_alias_candidates(tree)
    skip_return_helpers = _skip_returning_helper_names(tree, aliases, module_aliases)
    skip_names = _skip_valued_names(tree, aliases, module_aliases, skip_return_helpers) | skip_return_helpers
    collector = _ModuleScopeCollector(pytestmark_names, mutator_aliases)
    collector.visit(tree)
    for call in collector.calls:
        reduced = _reduce_immediate_lambda_callee(call.func, aliases, skip_names)
        if isinstance(reduced, ast.Lambda):
            body = _substitute_lambda_body(reduced, call, aliases, skip_names)
            if _expr_mutates_pytestmark_skip(body, pytestmark_names, mutator_aliases, aliases, skip_names):
                return True
    if any(_expr_skips(value, aliases, skip_names) or _expr_calls_helpers(value, skip_return_helpers, module_aliases) for value in collector.pytestmark_values):
        return True
    if _helper_parameter_returns_skip(tree, aliases, skip_names, skip_return_helpers, module_aliases, collector.pytestmark_values):
        return True
    module_constants = _module_string_constants(tree)
    usefixtures_bindings = _usefixtures_bindings(tree, aliases, module_constants)
    if any(_usefixtures_names([value], aliases, module_constants, usefixtures_bindings) & skipping_helpers for value in collector.pytestmark_values):
        return True
    mutation_helpers = _pytestmark_mutating_helpers(tree, aliases, pytestmark_names, mutator_aliases, skip_names)
    all_helpers = skipping_helpers | mutation_helpers
    if _helper_parameter_mutates_pytestmark(tree, aliases, skip_names, skip_return_helpers, pytestmark_names, mutator_aliases, collector.calls):
        return True
    if _helper_parameter_sets_pytestmark(tree, aliases, skip_names, skip_return_helpers, module_aliases, pytestmark_names, mutator_aliases, collector.calls):
        return True
    for call in collector.calls:
        if _call_skips_with_candidates(call, aliases, module_aliases):
            return True
        chains = _resolve_chain_candidates(call.func, module_aliases)
        if any(chain and chain[-1] in all_helpers for chain in chains):
            return True
    return any(_raise_skips_with_candidates(raise_node, module_aliases) for raise_node in collector.raises)


class _FunctionBodyCollector(ast.NodeVisitor):
    """Collect the nodes a function body executes, without nested def bodies."""

    def __init__(self) -> None:
        self.nodes: list[ast.AST] = []

    def generic_visit(self, node: ast.AST) -> None:
        self.nodes.append(node)
        super().generic_visit(node)

    def _visit_nested_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.nodes.append(node)
        for decorator in node.decorator_list:
            self.visit(decorator)
        arguments = node.args
        for default in arguments.defaults:
            self.visit(default)
        for kw_default in arguments.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_nested_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_nested_function(node)


def _body_nodes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[ast.AST, ...]:
    collector = _FunctionBodyCollector()
    for statement in node.body:
        collector.visit(statement)
    return tuple(collector.nodes)


def _merge_alias_candidate(
    candidates: dict[str, frozenset[tuple[str, ...]]],
    name: str,
    resolved: frozenset[tuple[str, ...]],
) -> None:
    filtered = frozenset(chain for chain in resolved if chain and chain != (name,) and chain[0] != name)
    if filtered:
        candidates[name] = candidates.get(name, frozenset()) | filtered


def _iterable_element_chains(
    iterable: ast.expr,
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> frozenset[tuple[str, ...]]:
    if isinstance(iterable, ast.Starred):
        return _iterable_element_chains(iterable.value, alias_candidates)
    if isinstance(iterable, ast.List | ast.Tuple | ast.Set):
        chains: set[tuple[str, ...]] = set()
        for element in iterable.elts:
            if isinstance(element, ast.Starred):
                chains.update(_iterable_element_chains(element.value, alias_candidates))
            else:
                chains.update(_resolve_chain_candidates(element, alias_candidates))
        return frozenset(chains)
    if isinstance(iterable, ast.Dict):
        keys: set[tuple[str, ...]] = set()
        for key in iterable.keys:
            if key is not None:
                keys.update(_resolve_chain_candidates(key, alias_candidates))
        return frozenset(keys)
    return frozenset()


def _module_alias_candidates(tree: ast.Module) -> dict[str, frozenset[tuple[str, ...]]]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    candidates: dict[str, frozenset[tuple[str, ...]]] = {}
    for name, chain in _import_aliases(tree).items():
        candidates[name] = frozenset({chain})
    for statement in _iter_module_scope_statements(tree.body):
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                bound = alias.asname or alias.name.split(".")[0]
                chain = (alias.name,) if alias.asname else (alias.name.split(".")[0],)
                candidates[bound] = candidates.get(bound, frozenset()) | {chain}
            continue
        if isinstance(statement, ast.ImportFrom):
            module_parts = tuple((statement.module or "").split(".")) if statement.module else ()
            for alias in statement.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                candidates[bound] = candidates.get(bound, frozenset()) | {module_parts + (alias.name,)}
            continue
        if isinstance(statement, ast.Assign | ast.AnnAssign):
            for target_el, assigned_el in _assignment_pairs(statement):
                if isinstance(target_el, ast.Name):
                    _merge_alias_candidate(candidates, target_el.id, _resolve_chain_candidates(assigned_el, candidates))
            continue
        if isinstance(statement, ast.For | ast.AsyncFor):
            element_chains = _iterable_element_chains(statement.iter, candidates)
            if element_chains:
                for name in _target_names(statement.target):
                    _merge_alias_candidate(candidates, name, element_chains)
    for name, value in _module_scope_named_exprs(tree):
        _merge_alias_candidate(candidates, name, _resolve_chain_candidates(value, candidates))
    return candidates


def _function_local_aliases(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    module_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> dict[str, frozenset[tuple[str, ...]]]:
    local = {name: frozenset(chains) for name, chains in module_candidates.items()}
    for child in _body_nodes(node):
        if isinstance(child, ast.Import):
            for alias in child.names:
                bound = alias.asname or alias.name.split(".")[0]
                chain = (alias.name,) if alias.asname else (alias.name.split(".")[0],)
                local[bound] = local.get(bound, frozenset()) | {chain}
            continue
        if isinstance(child, ast.ImportFrom):
            module_parts = tuple((child.module or "").split(".")) if child.module else ()
            for alias in child.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                local[bound] = local.get(bound, frozenset()) | {module_parts + (alias.name,)}
            continue
        if isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
            resolved = _resolve_chain_candidates(child.value, local)
            _merge_alias_candidate(local, child.target.id, resolved)
            continue
        if isinstance(child, ast.Assign | ast.AnnAssign):
            for target_el, assigned_el in _assignment_pairs(child):
                if isinstance(target_el, ast.Name):
                    _merge_alias_candidate(local, target_el.id, _resolve_chain_candidates(assigned_el, local))
            continue
        if isinstance(child, ast.For | ast.AsyncFor):
            element_chains = _iterable_element_chains(child.iter, local)
            if element_chains:
                for name in _target_names(child.target):
                    _merge_alias_candidate(local, name, element_chains)
    return local


def _string_constant_values(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    expr: ast.AST,
    constants: Mapping[str, frozenset[str]],
) -> frozenset[str]:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return frozenset({expr.value})
    if isinstance(expr, ast.Name):
        return constants.get(expr.id, frozenset())
    if isinstance(expr, ast.IfExp):
        return _string_constant_values(expr.body, constants) | _string_constant_values(expr.orelse, constants)
    if isinstance(expr, ast.BoolOp):
        result: frozenset[str] = frozenset()
        for value in expr.values:
            result |= _string_constant_values(value, constants)
        return result
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left = _string_constant_values(expr.left, constants)
        right = _string_constant_values(expr.right, constants)
        if not left or not right:
            return frozenset()
        return frozenset(a + b for a in left for b in right)
    if isinstance(expr, ast.JoinedStr):
        parts: list[frozenset[str]] = [frozenset({""})]
        for value in expr.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                part = frozenset({value.value})
            elif isinstance(value, ast.FormattedValue) and value.conversion == -1 and value.format_spec is None:
                part = _string_constant_values(value.value, constants)
            else:
                return frozenset()
            if not part:
                return frozenset()
            parts.append(part)
        result = parts[0]
        for part in parts[1:]:
            result = frozenset(a + b for a in result for b in part)
        return result
    return frozenset()


def _string_sequence_values(
    expr: ast.AST,
    constants: Mapping[str, frozenset[str]],
) -> frozenset[str]:
    """Resolve fixture-name strings from a value or starred literal container.

    Starred arguments unpack a literal list, tuple or set of statically known
    strings; other containers (for example a call result) are outside the
    static boundary and resolve to nothing.
    """
    if isinstance(expr, ast.Starred):
        return _string_sequence_values(expr.value, constants)
    if isinstance(expr, ast.List | ast.Tuple | ast.Set):
        values: set[str] = set()
        for element in expr.elts:
            if isinstance(element, ast.Starred):
                values.update(_string_sequence_values(element.value, constants))
            else:
                values.update(_string_sequence_values(element, constants))
        return frozenset(values)
    return _string_constant_values(expr, constants)


def _assignment_value_and_targets(statement: ast.AST) -> tuple[ast.expr | None, list[ast.expr]]:
    if isinstance(statement, ast.Assign):
        return statement.value, list(statement.targets)
    if isinstance(statement, ast.AnnAssign) and statement.value is not None:
        return statement.value, [statement.target]
    return None, []


def _module_scope_named_exprs(tree: ast.Module) -> tuple[tuple[str, ast.expr], ...]:
    mutations: list[tuple[str, ast.expr]] = []
    for statement in tree.body:
        collector = _WalrusCollector()
        collector.visit(statement)
        mutations.extend(collector.mutations)
    return tuple(mutations)


def _module_string_constants(tree: ast.Module) -> dict[str, frozenset[str]]:
    constants: dict[str, frozenset[str]] = {}
    for statement in _iter_module_scope_statements(tree.body):
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target_el, assigned_el in _assignment_pairs(statement):
            if not isinstance(target_el, ast.Name):
                continue
            resolved = _string_sequence_values(assigned_el, constants)
            if resolved:
                constants[target_el.id] = constants.get(target_el.id, frozenset()) | resolved
    for name, value in _module_scope_named_exprs(tree):
        resolved = _string_sequence_values(value, constants)
        if resolved:
            constants[name] = constants.get(name, frozenset()) | resolved
    return constants


def _function_local_constants(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    module_constants: Mapping[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    constants = {name: frozenset(values) for name, values in module_constants.items()}
    for child in _body_nodes(node):
        if isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
            resolved = _string_sequence_values(child.value, constants)
            if resolved:
                constants[child.target.id] = constants.get(child.target.id, frozenset()) | resolved
            continue
        if isinstance(child, ast.Assign | ast.AnnAssign):
            for target_el, assigned_el in _assignment_pairs(child):
                if not isinstance(target_el, ast.Name):
                    continue
                resolved = _string_sequence_values(assigned_el, constants)
                if resolved:
                    constants[target_el.id] = constants.get(target_el.id, frozenset()) | resolved
    return constants


def _chain_call_skips(chain: tuple[str, ...]) -> bool:
    if not chain:
        return False
    terminal = chain[-1]
    allowed_api = chain[0] in _PYTEST_NAMESPACES or len(chain) == 1
    if terminal == "importorskip" and allowed_api:
        return True
    if terminal in {"skip", "xfail"} and allowed_api and "mark" not in chain and chain[0] != "unittest":
        return True
    return _skip_exception_reference_chain(chain)


def _call_skips_with_candidates(
    node: ast.Call,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if isinstance(node.func, ast.Lambda):
        return _lambda_body_skips(node.func, aliases, alias_candidates)
    return any(_chain_call_skips(chain) for chain in _resolve_chain_candidates(node.func, alias_candidates))


def _raise_chain_skips(chain: tuple[str, ...]) -> bool:
    return _skip_exception_reference_chain(chain)


def _raise_skips_with_candidates(
    node: ast.Raise,
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if node.exc is None:
        return False
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return any(_raise_chain_skips(chain) for chain in _resolve_chain_candidates(target, alias_candidates))


def _single_alias_candidates(aliases: Mapping[str, tuple[str, ...]]) -> dict[str, frozenset[tuple[str, ...]]]:
    return {name: frozenset({chain}) for name, chain in aliases.items()}


def _body_has_skip(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, tuple[str, ...]],
    skipping_helpers: frozenset[str],
    skipping_fixtures: frozenset[str],
    module_constants: Mapping[str, frozenset[str]] | None = None,
    module_aliases: Mapping[str, frozenset[tuple[str, ...]]] | None = None,
) -> bool:
    alias_candidates = module_aliases if module_aliases is not None else _single_alias_candidates(aliases)
    local_aliases = _function_local_aliases(node, alias_candidates)
    constants = _function_local_constants(node, module_constants or {})
    for child in _body_nodes(node):
        if isinstance(child, ast.Call):
            if _call_skips_with_candidates(child, aliases, local_aliases):
                return True
            chains = _resolve_chain_candidates(child.func, local_aliases)
            if any(chain and chain[-1] in skipping_helpers for chain in chains):
                return True
            if any(chain and chain[-1] == "getfixturevalue" for chain in chains):
                for argument in (*child.args, *(keyword.value for keyword in child.keywords)):
                    if _string_constant_values(argument, constants) & skipping_fixtures:
                        return True
        if isinstance(child, ast.Raise) and _raise_skips_with_candidates(child, local_aliases):
            return True
    return False


def _value_yields_skip(
    value: ast.AST,
    aliases: Mapping[str, tuple[str, ...]],
    skip_names: frozenset[str],
    skip_return_helpers: frozenset[str],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if _expr_skips(value, aliases, skip_names) or _expr_calls_helpers(value, skip_return_helpers, alias_candidates):
        return True
    return isinstance(value, ast.Lambda) and _lambda_returns_skip(value, aliases, alias_candidates, skip_return_helpers)


def _lambda_returns_skip(
    lambda_node: ast.Lambda,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
    helpers: frozenset[str],
) -> bool:
    body = lambda_node.body
    return _expr_skips(body, aliases, frozenset()) or _decorator_or_mark_skips_candidates(body, aliases, alias_candidates) or _expr_calls_helpers(body, helpers, alias_candidates)


def _skip_returning_helper_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    lambda_helpers: list[tuple[str, ast.Lambda]] = []
    for statement in _iter_module_scope_statements(tree.body):
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target_el, assigned_el in _assignment_pairs(statement):
            if isinstance(target_el, ast.Name) and isinstance(assigned_el, ast.Lambda):
                lambda_helpers.append((target_el.id, assigned_el))
    helpers: set[str] = set()
    changed = True
    while changed:
        changed = False
        active = frozenset(helpers)
        for name, lambda_node in lambda_helpers:
            if name not in helpers and _lambda_returns_skip(lambda_node, aliases, alias_candidates, active):
                helpers.add(name)
                changed = True
        for function in functions:
            if function.name in helpers:
                continue
            local_skip_names = _function_local_skip_names(function, aliases, frozenset())
            local_aliases = _function_local_aliases(function, alias_candidates)
            for child in _body_nodes(function):
                if not isinstance(child, ast.Return) or child.value is None:
                    continue
                if _expr_skips(child.value, aliases, local_skip_names) or _decorator_or_mark_skips_candidates(child.value, aliases, local_aliases) or _expr_calls_helpers(child.value, active, local_aliases):
                    helpers.add(function.name)
                    changed = True
                    break
    return frozenset(helpers)


def _decorator_uses_helper(
    decorator: ast.AST,
    helpers: frozenset[str],
    alias_candidates: Mapping[str, frozenset[tuple[str, ...]]],
) -> bool:
    if not helpers:
        return False
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return any(chain and chain[-1] in helpers for chain in _resolve_chain_candidates(target, alias_candidates))


def _skipping_helper_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    extra_fixtures: frozenset[str] = frozenset(),
) -> frozenset[str]:
    fixture_names = _fixture_names(tree, aliases)
    module_constants = _module_string_constants(tree)
    module_aliases = _module_alias_candidates(tree)
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    lambda_assignments: list[tuple[str, ast.Lambda]] = []
    for statement in _iter_module_scope_statements(tree.body):
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target_el, assigned_el in _assignment_pairs(statement):
            if isinstance(target_el, ast.Name) and isinstance(assigned_el, ast.Lambda):
                lambda_assignments.append((target_el.id, assigned_el))
    lambda_assignments.extend((name, lambda_node) for name, lambda_node, _autouse in _module_fixture_assignments(tree, aliases))
    skipping: set[str] = set()
    changed = True
    while changed:
        changed = False
        active_helpers = frozenset(skipping)
        active_fixtures = frozenset(name for name in skipping if name in fixture_names) | extra_fixtures
        for name, lambda_node in lambda_assignments:
            if name in skipping:
                continue
            parameter_depends = name in fixture_names and any(param in active_fixtures for param in _lambda_parameter_names(lambda_node))
            body_depends = _lambda_body_skips(lambda_node, aliases, module_aliases, active_helpers | active_fixtures)
            if parameter_depends or body_depends:
                skipping.add(name)
                changed = True
        for function in functions:
            if function.name in skipping:
                continue
            parameter_depends = function.name in fixture_names and any(name in active_fixtures for name in _function_parameter_names(function))
            body_depends = _body_has_skip(
                function,
                aliases,
                active_helpers | active_fixtures,
                active_fixtures,
                module_constants,
                module_aliases,
            )
            if parameter_depends or body_depends:
                skipping.add(function.name)
                changed = True
    return frozenset(skipping)


def _function_has_meaningful_body(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, tuple[str, ...]],
    module_aliases: Mapping[str, frozenset[tuple[str, ...]]] | None = None,
) -> bool:
    alias_candidates = module_aliases if module_aliases is not None else _single_alias_candidates(aliases)
    local_aliases = _function_local_aliases(node, alias_candidates)
    for child in _body_nodes(node):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call):
            if _call_skips_with_candidates(child, aliases, local_aliases):
                continue
            chains = _resolve_chain_candidates(child.func, local_aliases)
            if any(chain and chain[-1] == "print" and chain[0] in {"print", "builtins"} for chain in chains):
                continue
            return True
    return False


def _name_tokens(name: str) -> tuple[str, ...]:
    return tuple(part for part in name.lower().split("_") if part)


def _stack_token_sequence(stack_id: str) -> tuple[str, ...]:
    return tuple(part for part in re.split(r"[^a-z0-9]+", stack_id.lower()) if part)


def _contains_token_run(tokens: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(tokens):
        return False
    return any(tokens[index : index + len(needle)] == needle for index in range(len(tokens) - len(needle) + 1))


def _is_e2e_test_name(name: str) -> bool:
    tokens = _name_tokens(name)
    return "e2e" in tokens or _contains_token_run(tokens, _E2E_MIN_TOKENS)


def _is_fixture_decorator(decorator: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    chain = _resolve_chain(decorator, aliases)
    return bool(chain) and chain[-1] == "fixture"


def _fixture_is_autouse(decorator: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    if not isinstance(decorator, ast.Call):
        return False
    chain = _resolve_chain(decorator.func, aliases)
    if not chain or chain[-1] != "fixture":
        return False
    return any(keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True for keyword in decorator.keywords)


def _call_is_autouse_true(call: ast.Call) -> bool:
    return any(keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True for keyword in call.keywords)


def _fixture_call_lambda(value: ast.AST, aliases: Mapping[str, tuple[str, ...]]) -> tuple[ast.Lambda, bool] | None:
    if not isinstance(value, ast.Call):
        return None
    chain = _resolve_chain(value.func, aliases)
    if not chain or chain[-1] != "fixture":
        return None
    lambda_node = next((argument for argument in value.args if isinstance(argument, ast.Lambda)), None)
    if lambda_node is None:
        return None
    autouse = _call_is_autouse_true(value)
    if not autouse and isinstance(value.func, ast.Call):
        autouse = _call_is_autouse_true(value.func)
    return lambda_node, autouse


def _module_fixture_assignments(
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
) -> tuple[tuple[str, ast.Lambda, bool], ...]:
    assignments: list[tuple[str, ast.Lambda, bool]] = []
    for statement in _iter_module_scope_statements(tree.body):
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target_el, assigned_el in _assignment_pairs(statement):
            if not isinstance(target_el, ast.Name):
                continue
            fixture = _fixture_call_lambda(assigned_el, aliases)
            if fixture is not None:
                lambda_node, autouse = fixture
                assignments.append((target_el.id, lambda_node, autouse))
    return tuple(assignments)


def _fixture_names(tree: ast.Module, aliases: Mapping[str, tuple[str, ...]]) -> frozenset[str]:
    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if any(_is_fixture_decorator(decorator, aliases) for decorator in node.decorator_list):
            names.add(node.name)
    for name, _lambda_node, _autouse in _module_fixture_assignments(tree, aliases):
        names.add(name)
    return frozenset(names)


def _autouse_skipping_fixture(
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    skipping_helpers: frozenset[str],
) -> bool:
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name not in skipping_helpers:
            continue
        if any(_fixture_is_autouse(decorator, aliases) for decorator in node.decorator_list):
            return True
    return any(autouse and name in skipping_helpers for name, _lambda_node, autouse in _module_fixture_assignments(tree, aliases))


def _nested_module_statements(statement: ast.stmt) -> Iterator[ast.stmt]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return
    for field in ("body", "orelse", "finalbody"):
        value = getattr(statement, field, None)
        if isinstance(value, list):
            for child in value:
                if isinstance(child, ast.stmt):
                    yield child
                    yield from _nested_module_statements(child)
    for handler in getattr(statement, "handlers", ()):
        for child in handler.body:
            yield child
            yield from _nested_module_statements(child)
    for case in getattr(statement, "cases", ()):
        for child in case.body:
            yield child
            yield from _nested_module_statements(child)


def _target_names(target: ast.AST) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)
    elif isinstance(target, ast.Tuple | ast.List):
        for element in target.elts:
            yield from _target_names(element)


def _value_names(target: ast.AST) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Starred):
        yield from _value_names(target.value)
    elif isinstance(target, ast.Attribute):
        chain = _attribute_chain(target)
        if chain:
            yield ".".join(chain)
    elif isinstance(target, ast.Subscript):
        yield from _value_names(target.value)
    elif isinstance(target, ast.Tuple | ast.List):
        for element in target.elts:
            yield from _value_names(element)


def _apply_binding_mutation(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    bindings: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
    statement: ast.stmt,
    aliases: Mapping[str, tuple[str, ...]],
    *,
    allow_definition: bool,
) -> None:
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
        if statement.name.startswith("test_"):
            if allow_definition:
                bindings[statement.name] = (statement, False)
            else:
                bindings.pop(statement.name, None)
        return
    if isinstance(statement, ast.ClassDef):
        if statement.name.startswith("test_"):
            bindings.pop(statement.name, None)
        return
    if isinstance(statement, ast.Import):
        for alias in statement.names:
            bound = alias.asname or alias.name.split(".")[0]
            if bound.startswith("test_"):
                bindings.pop(bound, None)
        return
    if isinstance(statement, ast.ImportFrom):
        for alias in statement.names:
            if alias.name == "*":
                bindings.clear()
                continue
            bound = alias.asname or alias.name
            if bound.startswith("test_"):
                bindings.pop(bound, None)
        return
    if isinstance(statement, ast.Delete):
        for target in statement.targets:
            for name in _target_names(target):
                bindings.pop(name, None)
        return
    value: ast.expr | None = None
    targets: list[ast.expr] = []
    if isinstance(statement, ast.Assign):
        value = statement.value
        targets = list(statement.targets)
    elif isinstance(statement, ast.AnnAssign | ast.AugAssign) and statement.value is not None:
        value = statement.value
        targets = [statement.target]
    if value is None:
        return
    skips = _decorator_or_mark_skips(value, aliases)
    for target in targets:
        for name in _target_names(target):
            if not name.startswith("test_"):
                continue
            if skips:
                existing = bindings.get(name)
                if existing is not None:
                    bindings[name] = (existing[0], True)
                continue
            bindings.pop(name, None)


class _WalrusCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.mutations: list[tuple[str, ast.expr]] = []

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        if isinstance(node.target, ast.Name):
            self.mutations.append((node.target.id, node.value))
        self.generic_visit(node)

    def _visit_function_header(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_header(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_header(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return


def _apply_walrus_mutations(
    bindings: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
    statement: ast.stmt,
    aliases: Mapping[str, tuple[str, ...]],
) -> None:
    collector = _WalrusCollector()
    collector.visit(statement)
    for name, value in collector.mutations:
        if not name.startswith("test_"):
            continue
        if _decorator_or_mark_skips(value, aliases):
            existing = bindings.get(name)
            if existing is not None:
                bindings[name] = (existing[0], True)
            continue
        bindings.pop(name, None)


class _BindingTargetCollector(ast.NodeVisitor):
    """Collect module-scope names bound by loops, context managers, exceptions and patterns."""

    def __init__(self) -> None:
        self.names: set[str] = set()

    def visit(self, node: ast.AST) -> None:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
        if isinstance(node, ast.For | ast.AsyncFor):
            self.names.update(_target_names(node.target))
            self.generic_visit(node)
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    self.names.update(_target_names(item.optional_vars))
            self.generic_visit(node)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs):
            if node.name is not None:
                self.names.add(node.name)
            self.generic_visit(node)
        elif isinstance(node, ast.MatchStar):
            if node.name is not None:
                self.names.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest is not None:
                self.names.add(node.rest)
            self.generic_visit(node)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return
        else:
            super().visit(node)


def _apply_extra_binding_targets(
    bindings: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
    statement: ast.stmt,
) -> None:
    collector = _BindingTargetCollector()
    collector.visit(statement)
    for name in collector.names:
        if name.startswith("test_"):
            bindings.pop(name, None)


def _mutation_names_from_nodes(nodes: Sequence[ast.AST]) -> set[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign | ast.Delete):
            for target in node.targets:
                names.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.For | ast.AsyncFor):
            names.update(_target_names(node.target))
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            names.add(node.rest)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _global_rebound_test_names(tree: ast.Module) -> frozenset[str]:
    rebound: set[str] = set()
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)):
        body_nodes = _body_nodes(function)
        declared = {name for node in body_nodes if isinstance(node, ast.Global) for name in node.names if name.startswith("test_")}
        if not declared:
            continue
        rebound.update(_mutation_names_from_nodes(body_nodes) & declared)
    return frozenset(rebound)


def _is_falsy_test_marker(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    value: ast.expr,
    aliases: Mapping[str, tuple[str, ...]],
    falsy_names: frozenset[str] = frozenset(),
) -> bool:
    if isinstance(value, ast.Name) and value.id in falsy_names:
        return True
    if isinstance(value, ast.NamedExpr):
        return _is_falsy_test_marker(value.value, aliases, falsy_names)
    if isinstance(value, ast.IfExp):
        if isinstance(value.test, ast.Constant):
            branch = value.body if value.test.value else value.orelse
            return _is_falsy_test_marker(branch, aliases, falsy_names)
        return _is_falsy_test_marker(value.body, aliases, falsy_names) or _is_falsy_test_marker(value.orelse, aliases, falsy_names)
    if isinstance(value, ast.Constant):
        return not bool(value.value)
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not) and isinstance(value.operand, ast.Constant):
        return bool(value.operand.value)
    if isinstance(value, ast.List | ast.Tuple | ast.Set):
        return not value.elts
    if isinstance(value, ast.Dict):
        return not value.keys
    if isinstance(value, ast.Call) and not value.args and not value.keywords:
        chain = _resolve_chain(value.func, aliases)
        terminal = chain[-1] if chain else ""
        allowed = bool(chain) and (chain[0] == "builtins" or len(chain) == 1)
        return allowed and terminal in {"set", "list", "dict", "tuple", "frozenset", "bytes", "bytearray"}
    if isinstance(value, ast.Call) and len(value.args) == 1 and not value.keywords:
        chain = _resolve_chain(value.func, aliases)
        terminal = chain[-1] if chain else ""
        allowed = bool(chain) and (chain[0] == "builtins" or len(chain) == 1)
        argument = value.args[0]
        return allowed and terminal == "range" and isinstance(argument, ast.Constant) and argument.value == 0
    return False


def _module_falsy_names(tree: ast.Module, aliases: Mapping[str, tuple[str, ...]]) -> frozenset[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    names: set[str] = set()
    changed = True
    while changed:
        changed = False
        known = frozenset(names)
        for statement in _iter_module_scope_statements(tree.body):
            if not isinstance(statement, ast.Assign | ast.AnnAssign):
                continue
            for target_el, assigned_el in _assignment_pairs(statement):
                if isinstance(target_el, ast.Name) and target_el.id not in names and _is_falsy_test_marker(assigned_el, aliases, known):
                    names.add(target_el.id)
                    changed = True
        for name, value in _module_scope_named_exprs(tree):
            if name not in names and _is_falsy_test_marker(value, aliases, known):
                names.add(name)
                changed = True
    return frozenset(names)


def _function_falsy_names(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, tuple[str, ...]],
    base_names: frozenset[str],
) -> frozenset[str]:
    names: set[str] = set(base_names)
    changed = True
    while changed:
        changed = False
        known = frozenset(names)
        for child in _body_nodes(function):
            if isinstance(child, ast.Assign | ast.AnnAssign):
                for target_el, assigned_el in _assignment_pairs(child):
                    if isinstance(target_el, ast.Name) and target_el.id not in names and _is_falsy_test_marker(assigned_el, aliases, known):
                        names.add(target_el.id)
                        changed = True
            elif isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name) and child.target.id not in names and _is_falsy_test_marker(child.value, aliases, known):
                names.add(child.target.id)
                changed = True
    return frozenset(names)


def _global_helper_hides_collection(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
    module_falsy: frozenset[str],
) -> bool:
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)):
        body_nodes = _body_nodes(function)
        if not any(isinstance(node, ast.Global) and "__test__" in node.names for node in body_nodes):
            continue
        falsy_names = _function_falsy_names(function, aliases, module_falsy)
        for node in body_nodes:
            if isinstance(node, ast.Assign | ast.AnnAssign):
                for target_el, assigned_el in _assignment_pairs(node):
                    if not _is_falsy_test_marker(assigned_el, aliases, falsy_names):
                        continue
                    if any(name == "__test__" for name in _target_names(target_el)):
                        return True
            elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name) and node.target.id == "__test__" and _is_falsy_test_marker(node.value, aliases, falsy_names):
                return True
    return False


def _walrus_aliases_in_statement(statement: ast.AST) -> tuple[tuple[str, ast.expr], ...]:
    collector = _WalrusCollector()
    collector.visit(statement)
    return tuple(collector.mutations)


def _walk_module_expression(node: ast.AST) -> Iterator[ast.AST]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    """Yield nodes evaluated at module import time, skipping deferred bodies."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        for decorator in node.decorator_list:
            yield from _walk_module_expression(decorator)
        for default in node.args.defaults:
            yield from _walk_module_expression(default)
        for default in node.args.kw_defaults:
            if default is not None:
                yield from _walk_module_expression(default)
        return
    if isinstance(node, ast.ClassDef):
        for decorator in node.decorator_list:
            yield from _walk_module_expression(decorator)
        for base in node.bases:
            yield from _walk_module_expression(base)
        for keyword in node.keywords:
            yield from _walk_module_expression(keyword.value)
        return
    if isinstance(node, ast.Lambda):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _walk_module_expression(child)


def _module_hides_collection(tree: ast.Module, aliases: Mapping[str, tuple[str, ...]]) -> bool:
    falsy_names = _module_falsy_names(tree, aliases)
    for statement in _iter_module_scope_statements(tree.body):
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        for target_el, assigned_el in _assignment_pairs(statement):
            if not _is_falsy_test_marker(assigned_el, aliases, falsy_names):
                continue
            if any(name == "__test__" for name in _value_names(target_el)):
                return True
    if any(name == "__test__" and _is_falsy_test_marker(value, aliases, falsy_names) for name, value in _module_scope_named_exprs(tree)):
        return True
    return _global_helper_hides_collection(tree, aliases, falsy_names)


def _apply_test_attribute_mutation(  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    bindings: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
    test_aliases: dict[str, str],
    statement: ast.AST,
    aliases: Mapping[str, tuple[str, ...]],
    falsy_names: frozenset[str] = frozenset(),
) -> None:
    if isinstance(statement, ast.Assign | ast.AnnAssign):
        for target_el, assigned_el in _assignment_pairs(statement):
            if _is_falsy_test_marker(assigned_el, aliases, falsy_names) and isinstance(target_el, ast.Attribute) and target_el.attr == "__test__" and isinstance(target_el.value, ast.Name):
                test_name = test_aliases.get(target_el.value.id, target_el.value.id)
                bindings.pop(test_name, None)
            if isinstance(target_el, ast.Name) and isinstance(assigned_el, ast.Name):
                source = assigned_el.id
                resolved_source = source if source in bindings else test_aliases.get(source)
                if resolved_source is not None:
                    test_aliases[target_el.id] = resolved_source
    for name, value in _walrus_aliases_in_statement(statement):
        if isinstance(value, ast.Name):
            source = value.id
            resolved_source = source if source in bindings else test_aliases.get(source)
            if resolved_source is not None:
                test_aliases[name] = resolved_source
    for node in _walk_module_expression(statement):
        if not isinstance(node, ast.Call):
            continue
        chain = _resolve_chain(node.func, aliases)
        if chain not in {("setattr",), ("builtins", "setattr")} or len(node.args) < 3:
            continue
        target, attribute, assigned = node.args[0], node.args[1], node.args[2]
        if isinstance(target, ast.NamedExpr):
            target = target.value
        if isinstance(target, ast.Name) and isinstance(attribute, ast.Constant) and attribute.value == "__test__" and _is_falsy_test_marker(assigned, aliases, falsy_names):
            test_name = test_aliases.get(target.id, target.id)
            bindings.pop(test_name, None)


def _module_effective_bindings(
    tree: ast.Module,
    aliases: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]]:
    bindings: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]] = {}
    test_aliases: dict[str, str] = {}
    falsy_names = _module_falsy_names(tree, aliases)
    direct_statements = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Assign,
        ast.AnnAssign,
        ast.AugAssign,
        ast.Delete,
        ast.Import,
        ast.ImportFrom,
    )
    for statement in tree.body:
        _apply_walrus_mutations(bindings, statement, aliases)
        _apply_extra_binding_targets(bindings, statement)
        if isinstance(statement, direct_statements):
            _apply_binding_mutation(
                bindings,
                statement,
                aliases,
                allow_definition=isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef),
            )
            _apply_test_attribute_mutation(bindings, test_aliases, statement, aliases, falsy_names)
            continue
        _apply_test_attribute_mutation(bindings, test_aliases, statement, aliases, falsy_names)
        for nested in _nested_module_statements(statement):
            _apply_walrus_mutations(bindings, nested, aliases)
            _apply_extra_binding_targets(bindings, nested)
            _apply_binding_mutation(bindings, nested, aliases, allow_definition=False)
            _apply_test_attribute_mutation(bindings, test_aliases, nested, aliases, falsy_names)
    for name in _global_rebound_test_names(tree):
        bindings.pop(name, None)
    return bindings


@dataclass(frozen=True)
class _ConftestIgnoreRule:
    directory: Path
    paths: tuple[str, ...]
    globs: tuple[str, ...]


def _literal_strings(
    expr: ast.AST,
    aliases: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    resolved_aliases = aliases or {}
    values: list[str] = []
    stack: list[ast.AST] = [expr]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Constant) and isinstance(current.value, str):
            values.append(current.value)
        elif isinstance(current, ast.List | ast.Tuple | ast.Set):
            stack.extend(reversed(current.elts))
        elif isinstance(current, ast.BinOp) and isinstance(current.op, ast.Add):
            stack.extend((current.right, current.left))
        elif isinstance(current, ast.Call) and len(current.args) == 1 and not current.keywords:
            chain = _resolve_chain(current.func, resolved_aliases)
            if chain in {("pathlib", "Path"), ("pathlib", "PurePath"), ("pathlib", "PosixPath"), ("Path",), ("PurePath",), ("PosixPath",)}:
                stack.append(current.args[0])
    return tuple(values)


def _conftest_ignore_rule(tree: ast.Module, directory: Path) -> _ConftestIgnoreRule | None:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    paths: set[str] = set()
    globs: set[str] = set()
    aliases = _import_aliases(tree)
    ignore_names = {"collect_ignore", "collect_ignore_glob"}

    def _add(target_name: str, strings: Sequence[str]) -> None:
        if target_name == "collect_ignore":
            paths.update(strings)
        elif target_name == "collect_ignore_glob":
            globs.update(strings)

    for statement in _iter_module_scope_statements(tree.body):
        value, targets = _assignment_value_and_targets(statement)
        if value is not None:
            strings = _literal_strings(value, aliases)
            for target in targets:
                if isinstance(target, ast.Name) and target.id in ignore_names:
                    _add(target.id, strings)
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id in ignore_names:
                    _add(target.value.id, strings)
        if isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name) and statement.target.id in ignore_names:
            _add(statement.target.id, _literal_strings(statement.value, aliases))
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if isinstance(call.func, ast.Attribute) and call.func.attr in _MARKER_MUTATION_METHODS and isinstance(call.func.value, ast.Name) and call.func.value.id in ignore_names:
                for argument in call.args:
                    _add(call.func.value.id, _literal_strings(argument, aliases))
    if not paths and not globs:
        return None
    return _ConftestIgnoreRule(directory=directory, paths=tuple(sorted(paths)), globs=tuple(sorted(globs)))


def _conftest_ignores_module(path: Path, rules: Sequence[_ConftestIgnoreRule]) -> bool:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    resolved = path.resolve()
    for rule in rules:
        directory = rule.directory.resolve()
        for entry in rule.paths:
            candidate = Path(entry)
            if not candidate.is_absolute():
                candidate = directory / candidate
            candidate_resolved = candidate.resolve()
            if resolved == candidate_resolved or candidate_resolved in resolved.parents:
                return True
        if not resolved.is_relative_to(directory):
            continue
        candidate_paths: list[Path] = [resolved]
        current = resolved.parent
        while True:
            candidate_paths.append(current)
            if current in (directory, current.parent):
                break
            current = current.parent
        for pattern in rule.globs:
            pattern_path = Path(pattern)
            if not pattern_path.is_absolute():
                pattern_path = directory / pattern_path
            pattern_string = str(pattern_path)
            if any(fnmatch.fnmatch(str(candidate), pattern_string) for candidate in candidate_paths):
                return True
    return False


def _parse_conftest_chain(
    conftest_paths: Sequence[Path],
) -> tuple[tuple[ast.Module, Mapping[str, tuple[str, ...]], frozenset[str], Path], ...]:
    parsed: list[tuple[ast.Module, Mapping[str, tuple[str, ...]], frozenset[str], Path]] = []
    for path in conftest_paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            continue
        aliases = _import_aliases(tree)
        parsed.append((tree, aliases, _fixture_names(tree, aliases), path.parent))
    return tuple(parsed)


def _conftest_chain_context(
    conftest_paths: Sequence[Path],
) -> tuple[frozenset[str], bool, tuple[_ConftestIgnoreRule, ...]]:
    parsed = _parse_conftest_chain(conftest_paths)
    if not parsed:
        return frozenset(), False, ()
    combined: frozenset[str] = frozenset()
    changed = True
    while changed:
        changed = False
        discovered: set[str] = set(combined)
        for tree, aliases, fixture_names, _directory in parsed:
            helpers = _skipping_helper_names(tree, aliases, combined)
            discovered.update(name for name in helpers if name in fixture_names)
        if frozenset(discovered) != combined:
            combined = frozenset(discovered)
            changed = True
    module_skip = False
    ignore_rules: list[_ConftestIgnoreRule] = []
    for tree, aliases, _fixture_names, directory in parsed:
        helpers = _skipping_helper_names(tree, aliases, combined)
        all_skipping = helpers | combined
        rule = _conftest_ignore_rule(tree, directory)
        if rule is not None:
            ignore_rules.append(rule)
        if _module_scope_skip(tree, aliases, all_skipping) or _autouse_skipping_fixture(tree, aliases, all_skipping):
            module_skip = True
    return combined, module_skip, tuple(ignore_rules)


def _conftest_context(
    path: Path,
    root: Path,
    cache: dict[Path, tuple[frozenset[str], bool, tuple[_ConftestIgnoreRule, ...]]],
) -> tuple[frozenset[str], bool, tuple[_ConftestIgnoreRule, ...]]:
    directory = path.parent
    if not directory.is_relative_to(root):
        return frozenset(), False, ()
    cached = cache.get(directory)
    if cached is not None:
        return cached
    conftest_paths: list[Path] = []
    current = directory
    while True:
        conftest = current / "conftest.py"
        if conftest.is_file():
            conftest_paths.append(conftest)
        if current == root:
            break
        if not current.parent.is_relative_to(root):
            break
        current = current.parent
    result = _conftest_chain_context(conftest_paths)
    cache[directory] = result
    return result


def _module_e2e_functions(
    path: Path,
    extra_skipping_fixtures: frozenset[str] = frozenset(),
    extra_module_skip: bool = False,
) -> tuple[_TestFunctionInfo, ...]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return ()
    aliases = _import_aliases(tree)
    fixture_names = _fixture_names(tree, aliases)
    skipping_helpers = _skipping_helper_names(tree, aliases, extra_skipping_fixtures)
    module_aliases = _module_alias_candidates(tree)
    skip_return_helpers = _skip_returning_helper_names(tree, aliases, module_aliases)
    all_skipping = skipping_helpers | skip_return_helpers | extra_skipping_fixtures
    skipping_fixtures = frozenset(name for name in all_skipping if name in fixture_names) | extra_skipping_fixtures
    module_constants = _module_string_constants(tree)
    usefixtures_bindings = _usefixtures_bindings(tree, aliases, module_constants)
    if extra_module_skip or _module_hides_collection(tree, aliases) or _module_scope_skip(tree, aliases, all_skipping):
        return ()
    if _autouse_skipping_fixture(tree, aliases, all_skipping):
        return ()
    bindings = _module_effective_bindings(tree, aliases)
    infos: list[_TestFunctionInfo] = []
    for name, (node, reassigned_skip) in bindings.items():
        if not _is_e2e_test_name(name):
            continue
        decorator_skip = any(_decorator_or_mark_skips_candidates(decorator, aliases, module_aliases) or _decorator_uses_helper(decorator, skip_return_helpers, module_aliases) for decorator in node.decorator_list)
        if _usefixtures_names(node.decorator_list, aliases, module_constants, usefixtures_bindings) & skipping_fixtures:
            decorator_skip = True
        parameter_skip = any(param in skipping_fixtures for param in _function_parameter_names(node))
        body_skip = _body_has_skip(
            node,
            aliases,
            all_skipping,
            skipping_fixtures,
            module_constants,
            module_aliases,
        )
        skipped = decorator_skip or parameter_skip or body_skip or reassigned_skip
        infos.append(
            _TestFunctionInfo(
                name=name,
                skipped=skipped,
                meaningful=_function_has_meaningful_body(node, aliases, module_aliases),
            )
        )
    return tuple(infos)


def _stack_token_substring(stack_id: str) -> str:
    return "_".join(_stack_token_sequence(stack_id))


def _e2e_modules(root: Path, stack_ids: Sequence[str]) -> tuple[tuple[Path, tuple[_TestFunctionInfo, ...]], ...]:
    normalized_ids = tuple(_stack_token_substring(stack_id) for stack_id in stack_ids)
    modules: list[tuple[Path, tuple[_TestFunctionInfo, ...]]] = []
    conftest_cache: dict[Path, tuple[frozenset[str], bool, tuple[_ConftestIgnoreRule, ...]]] = {}
    for path in sorted(root.rglob("test_*.py")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        collapsed = re.sub(r"_+", "_", text.lower())
        if not any(normalized in collapsed for normalized in normalized_ids):
            continue
        extra_fixtures, extra_module_skip, ignore_rules = _conftest_context(path, root, conftest_cache)
        if _conftest_ignores_module(path, ignore_rules):
            continue
        infos = _module_e2e_functions(path, extra_fixtures, extra_module_skip)
        if infos:
            modules.append((path, infos))
    return tuple(modules)


def _evidence_names(evidence: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", evidence) is not None


def supported_stack_e2e_test_problems(manifest: VersionManifest, tests_root: Path | None = None) -> list[str]:  # NOSONAR python:S3776 - single static AST-analysis pass; behaviour pinned by backend/tests/unit/test_version_manifest.py
    """Return missing dedicated end-to-end-test problems for supported stacks.

    Each supported tuple must ship its own dedicated end-to-end test, parsed
    from the AST of a ``test_*.py`` module under the test root rather than by
    substring search:

    * the test is the effective module-level ``def test_*`` binding (a later
      redefinition wins; a rebinding or ``del`` removes it) whose name contains
      the stack id's normalised tokens and an ``e2e`` or ``end_to_end`` token;
    * the test function's name is cited in the tuple's proof cell evidence;
    * the test is not skipped or xfailed, by a decorator or skipped marker
      reassignment, a module-level ``pytestmark`` assignment or mutation, a
      module-level skip/importorskip call, a runtime
      ``pytest.skip``/``pytest.xfail``/``pytest.importorskip`` call or raised
      skip exception in the body or a module helper it calls, or a same-module
      or ancestor-conftest fixture (including autouse, fixture dependency
      chains and ``getfixturevalue``) it uses;
    * the test body does real work (at least one assertion or a non-print call);
    * the test belongs to exactly one supported stack (a function name matching
      two stack ids is rejected as not dedicated).
    """
    root = TESTS_ROOT if tests_root is None else tests_root
    proofs = {cell.id: cell for cell in manifest.proof_cells}
    supported = [stack for stack in manifest.supported_stacks if stack.status == "supported"]
    if not supported:
        return []
    stack_tokens = {stack.id: _stack_token_sequence(stack.id) for stack in supported}
    modules = _e2e_modules(root, tuple(stack.id for stack in supported))
    problems: list[str] = []
    for stack in supported:
        proof = proofs.get(stack.proof_cell or "")
        if proof is None or proof.status != "passed" or proof.stack != stack.id:
            problems.append(f"supported stack {stack.id!r} has no declared passing proof cell to bind an end-to-end test")
            continue
        evidence = proof.evidence or ""
        matched = False
        reasons: list[str] = []
        for _path, infos in modules:
            for info in infos:
                tokens = _name_tokens(info.name)
                matched_ids = {stack_id for stack_id, id_tokens in stack_tokens.items() if _contains_token_run(tokens, id_tokens)}
                if stack.id not in matched_ids:
                    continue
                if len(matched_ids) > 1:
                    reasons.append(f"{info.name} is shared across stacks {sorted(matched_ids)}")
                    continue
                if not _evidence_names(evidence, info.name):
                    reasons.append(f"{info.name} is not named in the proof cell evidence")
                    continue
                if info.skipped:
                    reasons.append(f"{info.name} is skipped or xfailed")
                    continue
                if not info.meaningful:
                    reasons.append(f"{info.name} has no assertion or call")
                    continue
                matched = True
                break
            if matched:
                break
        if not matched:
            detail = f" ({'; '.join(sorted(set(reasons)))})" if reasons else ""
            problems.append(
                f"supported stack {stack.id!r} proof cell {proof.id!r} has no dedicated module-level end-to-end test naming the stack in its function name and cited in its evidence{detail}",
            )
    return problems


def _render_reference_stack(manifest: VersionManifest) -> list[str]:
    installation = install_reference_stack(manifest)
    lines = [
        "### Reference stack bindings",
        "",
        f"The `{installation.id}` reference stack (version `{installation.version}`) binds every closed port to its default adapter for stack tuple `{installation.stack_tuple}`. Generated from the version manifest, each port's adapter capability manifest and the executed conformance kit result for its contract-reference binding.",
        "",
    ]
    rows = [
        [
            markdown_cell(installation.name, installation.id),
            markdown_cell(installation.version, "-"),
            markdown_cell(installation.stack_tuple, "-"),
            markdown_cell(binding.port, "-"),
            markdown_cell(binding.adapter, "-"),
            markdown_cell(binding.adapter_version, "-"),
            markdown_cell(binding.contract_version, "-"),
            markdown_cell(binding.manifest_digest, "-"),
            markdown_cell(", ".join(binding.required_capabilities), "-"),
            markdown_cell(", ".join(binding.optional_capabilities), "-"),
            markdown_cell(binding.conformance_proof, "no conformance proof"),
        ]
        for binding in installation.bindings
    ]
    return lines + markdown_table(
        [
            "Reference stack",
            "Version",
            "Stack tuple",
            "Port",
            "Adapter",
            "Adapter version",
            CONTRACT_VERSION_HEADER,
            "Manifest digest",
            "Required capabilities",
            "Optional capabilities",
            "Proof",
        ],
        rows,
    )


def _render_supported_stacks(manifest: VersionManifest) -> list[str]:
    supported = supported_stack_rows(manifest)
    lines = ["### Supported stack tuples", ""]
    if not supported:
        lines.append("No supported stack tuples are claimed yet. A tuple is listed here only when the manifest records exact versions for every tuple tool, a support window, the repository probe outcome, the declined outcome and a passing proof cell.")
        return lines
    rows = [
        [
            markdown_cell(stack.name, stack.id),
            markdown_cell(stack.id, "-"),
            stack.milestone,
            markdown_cell(stack.support_window, "missing"),
            markdown_cell(stack.repository_probe, "missing"),
            markdown_cell(stack.declined_outcome, "missing"),
            markdown_cell(proof.id, "missing"),
        ]
        for stack, proof in supported
    ]
    return lines + markdown_table(
        ["Stack", "ID", "Milestone", SUPPORT_WINDOW_HEADER, "Repository probe", "Declined outcome", PROOF_CELL_HEADER],
        rows,
    )


def _render_supported_tuple_table(manifest: VersionManifest) -> list[str]:
    supported = supported_stack_rows(manifest)
    lines = ["### Supported-stack tuple versions", ""]
    if not supported:
        lines.append("No supported-stack tuple versions are recorded yet. A tuple is listed here only with exact versions for language, toolchain, package manager, test and lint, a support window and a passing proof cell; a tuple missing any of those fails generation.")
        return lines
    rows: list[list[str]] = []
    for stack, proof in supported:
        rows.append(
            [
                markdown_cell(stack.name, stack.id),
                markdown_cell(stack.id, "-"),
                markdown_cell(stack.versions.get("language"), "missing"),
                markdown_cell(stack.versions.get("toolchain"), "missing"),
                markdown_cell(stack.versions.get("package_manager"), "missing"),
                markdown_cell(stack.versions.get("test"), "missing"),
                markdown_cell(stack.versions.get("lint"), "missing"),
                markdown_cell(stack.support_window, "missing"),
                markdown_cell(proof.id, "missing"),
            ]
        )
    return lines + markdown_table(
        ["Stack", "ID", "Language", "Toolchain", "Package manager", "Test", "Lint", SUPPORT_WINDOW_HEADER, PROOF_CELL_HEADER],
        rows,
    )


def _render_proof_cells(manifest: VersionManifest) -> list[str]:
    lines = ["### Proof cells", ""]
    if not manifest.proof_cells:
        lines.append("No proof cells are declared yet.")
        return lines
    rows = [
        [
            markdown_cell(cell.id, "-"),
            markdown_cell(cell.kind, "-"),
            markdown_cell(cell.stack, "-"),
            markdown_cell(cell.status, "-"),
            markdown_cell(cell.evidence, "not recorded"),
            markdown_cell(cell.note, "-"),
        ]
        for cell in manifest.proof_cells
    ]
    return lines + markdown_table([PROOF_CELL_HEADER, "Kind", "Stack", "Status", "Evidence", "Note"], rows)


def _render_declared_stacks(stacks: Sequence[StackTuple]) -> list[str]:
    declared = [stack for stack in stacks if stack.status != "supported"]
    lines = ["### Declared stack tuples not yet supported", ""]
    if not declared:
        lines.append("Every declared stack tuple is supported.")
        return lines
    rows = [
        [
            markdown_cell(stack.name, stack.id),
            markdown_cell(stack.id, "-"),
            stack.milestone,
            markdown_cell(stack.status, "-"),
            markdown_cell(stack.versions.get("language"), "pending"),
            markdown_cell(stack.versions.get("toolchain"), "pending"),
            markdown_cell(stack.versions.get("package_manager"), "pending"),
            markdown_cell(stack.versions.get("test"), "pending"),
            markdown_cell(stack.versions.get("lint"), "pending"),
            markdown_cell(stack.support_window, "pending"),
            markdown_cell(stack.repository_probe, "pending"),
            markdown_cell(stack.declined_outcome, "pending"),
            markdown_cell(stack.proof_cell, "pending"),
            markdown_cell(stack.pending_reason, "-"),
        ]
        for stack in declared
    ]
    return lines + markdown_table(
        ["Stack", "ID", "Milestone", "Status", "Language", "Toolchain", "Package manager", "Test", "Lint", SUPPORT_WINDOW_HEADER, "Repository probe", "Declined outcome", PROOF_CELL_HEADER, "Reason not supported"],
        rows,
    )


def _render_components(manifest: VersionManifest) -> list[str]:
    lines = ["### Component inventory", ""]
    rows: list[list[str]] = []
    for component in manifest.components:
        detail = _detail([component.pin_source, component.note, component.pending_reason])
        if component.version is not None and component.version.strip():
            version_text = component.version
        elif component.version_source is not None and component.version_source.strip():
            version_text = f"source: {component.version_source}"
        else:
            version_text = NOT_RECORDED
        rows.append(
            [
                markdown_cell(component.name, component.id),
                markdown_cell(component.id, "-"),
                markdown_cell(version_text, NOT_RECORDED),
                markdown_cell(component.digest, "not pinned"),
                markdown_cell(component.licence, NOT_RECORDED),
                markdown_cell(component.licence_url, NOT_RECORDED),
                markdown_cell(component.status, "-"),
                markdown_cell(detail, "-"),
            ]
        )
    router = manifest.farna_router
    router_licence = f"{router.wrapped_gateway_licence} (wrapped gateway); {router.wrapper_licence} (wrapper)"
    router_licence_links = f"{router.wrapped_gateway_licence_url}; {router.wrapper_licence_url}"
    rows.append(
        [
            markdown_cell(router.name, router.id),
            markdown_cell(router.id, "-"),
            markdown_cell(router.version, NOT_RECORDED),
            markdown_cell(router.digest, "not pinned"),
            markdown_cell(router_licence, NOT_RECORDED),
            markdown_cell(router_licence_links, NOT_RECORDED),
            markdown_cell(router.status, "-"),
            markdown_cell(_detail([router.pin_source, router.note, router.pending_reason]), "-"),
        ]
    )
    return lines + markdown_table(["Component", "ID", "Version", "Digest", "Licence", "Licence link", "Status", "Pin source / pending reason"], rows)


def _render_component_compatibility(manifest: VersionManifest) -> list[str]:
    lines = ["### Component compatibility declarations", ""]
    rows: list[list[str]] = []
    for component in (*manifest.components, manifest.farna_router):
        rows.extend(
            [
                markdown_cell(component.name, component.id),
                markdown_cell(component.id, "-"),
                markdown_cell(declaration.stack_tuple, "-"),
                markdown_cell(declaration.status, "-"),
                markdown_cell(", ".join(declaration.versions), "none"),
                markdown_cell(declaration.reason, "-"),
            ]
            for declaration in component.compatibility
        )
    return lines + markdown_table(["Component", "ID", "Stack tuple", "Status", "Versions", "Reason"], rows)


def _render_bindings(manifest: VersionManifest) -> list[str]:
    lines = ["### Named bindings", ""]
    if not manifest.bindings:
        lines.append("No named bindings are declared yet.")
        return lines
    rows = [
        [
            markdown_cell(binding.role, "-"),
            markdown_cell(binding.port, "-"),
            markdown_cell(binding.adapter, "-"),
            markdown_cell(binding.contract_version, "-"),
        ]
        for binding in manifest.bindings
    ]
    return lines + markdown_table(["Role", "Port", "Named binding", CONTRACT_VERSION_HEADER], rows)


def _render_capabilities(manifest: VersionManifest) -> list[str]:
    lines = ["### Adapter capability manifests", ""]
    if not manifest.capabilities:
        lines.append("No adapter capability manifests are declared yet.")
    else:
        rows = [
            [
                markdown_cell(entry.port, "-"),
                markdown_cell(entry.adapter, "-"),
                markdown_cell(entry.contract_version, "-"),
                markdown_cell(", ".join(entry.required), "-"),
                markdown_cell(", ".join(entry.optional), "-"),
                markdown_cell(entry.status, "-"),
                markdown_cell(entry.proof if entry.status == "supported" else entry.pending_reason, "-"),
            ]
            for entry in manifest.capabilities
        ]
        lines.extend(markdown_table(["Port", "Adapter", CONTRACT_VERSION_HEADER, "Required capabilities", "Optional capabilities", "Status", "Proof / pending reason"], rows))
    lines.extend(["", "### Capability deltas", ""])
    if not manifest.capability_deltas:
        lines.append("No capability deltas are recorded yet.")
    else:
        rows = [
            [
                markdown_cell(delta.port, "-"),
                markdown_cell(delta.adapter, "-"),
                markdown_cell(delta.capability, "-"),
                markdown_cell(delta.requirement, "-"),
                markdown_cell(delta.reason, "-"),
                markdown_cell(delta.effect, "-"),
            ]
            for delta in manifest.capability_deltas
        ]
        lines.extend(markdown_table(["Port", "Adapter", "Capability", "Requirement", "Reason", "Effect"], rows))
    return lines


def _render_ci_matrix(manifest: VersionManifest) -> list[str]:
    lines = ["### CI cell matrix base cell", ""]
    cell = manifest.ci_matrix.base_cell
    rows = [
        [
            markdown_cell(cell.name, cell.id),
            markdown_cell(cell.id, "-"),
            markdown_cell(cell.stack, "-"),
            markdown_cell(cell.packaging_shape, "-"),
        ]
    ]
    return lines + markdown_table(["Cell", "ID", "Stack", "Packaging shape"], rows)


def render_generated_block(manifest: VersionManifest) -> str:
    """Render the complete generated markdown block, markers included."""
    lines: list[str] = [GENERATED_BEGIN, ""]
    lines.extend(_render_reference_stack(manifest))
    lines.append("")
    lines.extend(_render_supported_stacks(manifest))
    lines.append("")
    lines.extend(_render_supported_tuple_table(manifest))
    lines.append("")
    lines.extend(_render_declared_stacks(manifest.supported_stacks))
    lines.append("")
    lines.extend(_render_proof_cells(manifest))
    lines.append("")
    lines.extend(_render_components(manifest))
    lines.append("")
    lines.extend(_render_component_compatibility(manifest))
    lines.append("")
    lines.extend(_render_bindings(manifest))
    lines.append("")
    lines.extend(_render_capabilities(manifest))
    lines.append("")
    lines.extend(_render_ci_matrix(manifest))
    lines.extend(["", GENERATED_END])
    return "\n".join(lines)


def extract_generated_block(docs_text: str) -> str:
    """Return the text from the begin marker through the end marker inclusive."""
    return extract_marked_block(docs_text, GENERATED_BEGIN, GENERATED_END, VersionManifestError)


def generated_block_problems(docs_text: str, manifest: VersionManifest) -> list[str]:
    """Return drift problems for *docs_text* against *manifest*; empty means current."""
    try:
        current = extract_generated_block(docs_text)
        expected = render_generated_block(manifest)
    except VersionManifestError as exc:
        return [str(exc)]
    if current != expected:
        return [("docs/version-manifest.md generated tables are out of date with the version manifest; regenerate with `python scripts/generate_version_manifest_tables.py --write`")]
    return []


def apply_generated_block(docs_text: str, manifest: VersionManifest) -> str:
    """Replace the generated block in *docs_text* with freshly rendered tables."""
    return apply_marked_block(
        docs_text,
        GENERATED_BEGIN,
        GENERATED_END,
        render_generated_block(manifest),
        VersionManifestError,
    )


def check_document(docs_path: Path, manifest: VersionManifest) -> list[str]:
    """Return drift problems for *docs_path* against *manifest*."""
    # ``docs_path`` is an operator-supplied CLI path (--docs on this local
    # generator), never user- or model-supplied, so this S8707 taint flow is a
    # false positive: a caller that can name the path can already read it.
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    return generated_block_problems(docs_text, manifest)


def write_document(docs_path: Path, manifest: VersionManifest) -> list[str]:
    """Rewrite the generated block in *docs_path*; return problems instead on failure."""
    # ``docs_path`` is an operator-supplied CLI path (--docs on this local
    # generator), never user- or model-supplied, so this S8707 taint flow is a
    # false positive: a caller that can name the path can already read/write it.
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    try:
        updated = apply_generated_block(docs_text, manifest)
    except VersionManifestError as exc:
        return [str(exc)]
    try:
        docs_path.write_text(updated, encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot write {docs_path}: {exc}"]
    return []


def _load_manifest(manifest_path: Path | None) -> VersionManifest:
    if manifest_path is None:
        return load_manifest()
    return load_manifest_file(manifest_path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and drift-check the version-manifest derived tables.")
    parser.add_argument("--write", action="store_true", help="Rewrite the generated block in the docs page instead of checking it.")
    parser.add_argument("--manifest", type=Path, default=None, help="Manifest path; defaults to the packaged manifest.")
    parser.add_argument("--docs", type=Path, default=DOCS_PATH, help="Documentation page holding the generated block.")
    args = parser.parse_args(argv)

    try:
        manifest = _load_manifest(args.manifest)
    except VersionManifestError as exc:
        print(f"FAILED: version manifest is invalid: {exc}", file=sys.stderr)
        return 1

    e2e_problems = supported_stack_e2e_test_problems(manifest)
    if e2e_problems:
        for problem in e2e_problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1

    if args.write:
        problems = write_document(args.docs, manifest)
        if problems:
            for problem in problems:
                print(f"FAILED: {problem}", file=sys.stderr)
            return 1
        print(f"Regenerated version manifest tables in {args.docs}", file=sys.stderr)
        return 0

    problems = check_document(args.docs, manifest)
    if problems:
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1
    print("Version manifest tables are current", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
