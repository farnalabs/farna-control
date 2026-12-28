from __future__ import annotations

import ast
from pathlib import Path

_BDD_ROOT = Path(__file__).resolve().parent.parent
_KNOWN_MISSING_TARGETS = frozenset(
    {
        "steps/test_connectors.py: ../features/connectors/google_docs.feature",
    }
)
_MIN_EXECUTING_SCENARIO_HEADINGS = 2023


def _resolve_module_assignment(tree: ast.Module, name: str) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return node.value
    return None


def _evaluate_path(node: ast.AST, module: Path) -> Path | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value)
    if isinstance(node, ast.Name) and node.id == "__file__":
        return module
    if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords:
        func = node.func
        if isinstance(func, ast.Name) and func.id in {"str", "Path"}:
            return _evaluate_path(node.args[0], module)
    if isinstance(node, ast.Call) and not node.args and isinstance(node.func, ast.Attribute) and node.func.attr == "resolve":
        return _evaluate_path(node.func.value, module)
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _evaluate_path(node.value, module)
        return base.parent if base is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _evaluate_path(node.left, module)
        right = _evaluate_path(node.right, module)
        if left is not None and right is not None:
            return left / right
    return None


def _scenarios_targets(module: Path) -> tuple[set[Path], set[str], set[str]]:
    tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
    registered: set[Path] = set()
    missing: set[str] = set()
    unresolvable: set[str] = set()
    relative_module = module.relative_to(_BDD_ROOT).as_posix()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_scenarios_call = (isinstance(func, ast.Name) and func.id == "scenarios") or (isinstance(func, ast.Attribute) and func.attr == "scenarios")
        if not is_scenarios_call:
            continue
        if not node.args:
            unresolvable.add(f"{relative_module}: {ast.unparse(node)}")
            continue
        for argument in node.args:
            expression: ast.expr | None = argument
            if isinstance(argument, ast.Name):
                expression = _resolve_module_assignment(tree, argument.id)
            target = _evaluate_path(expression, module) if expression is not None else None
            if target is None:
                unresolvable.add(f"{relative_module}: {ast.unparse(argument)}")
                continue
            if not target.is_absolute():
                target = module.parent / target
            target = target.resolve()
            if target.is_dir():
                registered.update(feature.resolve() for feature in target.rglob("*.feature"))
            elif target.is_file():
                registered.add(target)
            else:
                label = argument.value if isinstance(argument, ast.Constant) and isinstance(argument.value, str) else ast.unparse(argument)
                missing.add(f"{relative_module}: {label}")
    return registered, missing, unresolvable


def _bdd_scenarios() -> tuple[set[Path], set[str], set[str]]:
    registered: set[Path] = set()
    missing: set[str] = set()
    unresolvable: set[str] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        module_registered, module_missing, module_unresolvable = _scenarios_targets(module)
        registered.update(module_registered)
        missing.update(module_missing)
        unresolvable.update(module_unresolvable)
    return registered, missing, unresolvable


def test_every_scenarios_target_exists() -> None:
    _, missing, unresolvable = _bdd_scenarios()

    assert not unresolvable, "scenarios(...) arguments that cannot be statically resolved; use a path literal or a module-level path assignment:\n  " + "\n  ".join(sorted(unresolvable))
    unexpected = missing - _KNOWN_MISSING_TARGETS
    assert not unexpected, "scenarios registrations point at missing feature files or directories; the target must exist or the registration silently runs zero scenarios:\n  " + "\n  ".join(sorted(unexpected))
    stale = _KNOWN_MISSING_TARGETS - missing
    assert not stale, "known-missing scenarios targets that now resolve or were removed; shrink _KNOWN_MISSING_TARGETS:\n  " + "\n  ".join(sorted(stale))


def _executing_scenario_headings(features: set[Path]) -> int:
    executing = 0
    for feature in sorted(features):
        tags: set[str] = set()
        for raw in feature.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("@"):
                tags.update(tag for tag in line.split() if tag.startswith("@"))
                continue
            if line.startswith(("Scenario:", "Scenario Outline:")):
                if "@awaiting-implementation" not in tags:
                    executing += 1
                tags = set()
    return executing


def test_executing_scenario_set_stays_above_the_restored_floor() -> None:
    registered, _, _ = _bdd_scenarios()
    executing = _executing_scenario_headings(registered)
    assert executing >= _MIN_EXECUTING_SCENARIO_HEADINGS, f"only {executing} executing scenario headings are collected by tests/bdd/ (floor {_MIN_EXECUTING_SCENARIO_HEADINGS}); the restored suite had 2023, so a drop means scenarios were deselected, dropped, or retagged @awaiting-implementation"
