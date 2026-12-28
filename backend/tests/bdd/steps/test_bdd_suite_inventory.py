from __future__ import annotations

import ast
from pathlib import Path

_TESTS_ROOT = Path(__file__).resolve().parents[2]
_BDD_ROOT = _TESTS_ROOT / "bdd"
_FEATURES = _BDD_ROOT / "features"
_KNOWN_MISSING_TARGETS = frozenset(
    {
        "steps/test_connectors.py: ../features/connectors/google_docs.feature",
    }
)
_MIN_EXECUTING_SCENARIO_HEADINGS = 2023


def _resolve_path_expr(node: ast.AST, module: Path, env: dict[str, Path]) -> Path | None:
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return module.parent / node.value
    if isinstance(node, ast.Attribute):
        base = _resolve_path_expr(node.value, module, env)
        if base is None:
            return None
        if node.attr == "parent":
            return base.parent
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _resolve_path_expr(node.left, module, env)
        if left is not None and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
            return left / node.right.value
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "Path" and len(node.args) == 1 and not node.keywords:
            return _resolve_path_expr(node.args[0], module, env)
        if node.func.id == "str" and len(node.args) == 1 and not node.keywords:
            return _resolve_path_expr(node.args[0], module, env)
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "resolve" and not node.args and not node.keywords:
            return _resolve_path_expr(node.func.value, module, env)
        return None
    return None


def _module_path_env(tree: ast.Module, module: Path) -> dict[str, Path]:
    env: dict[str, Path] = {"__file__": module}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            value = _resolve_path_expr(stmt.value, module, env)
            if value is not None:
                env[name] = value
    return env


def _scenarios_targets(module: Path) -> list[tuple[Path | None, str]]:
    tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
    env = _module_path_env(tree, module)
    targets: list[tuple[Path | None, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "scenarios":
            continue
        if not node.args:
            continue
        first = node.args[0]
        display = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ast.unparse(first)
        targets.append((_resolve_path_expr(first, module, env), display))
    return targets


def _target_feature_files(target: Path) -> set[Path]:
    if target.is_file():
        return {target.resolve()}
    if target.is_dir():
        return {path.resolve() for path in target.rglob("*.feature")}
    return set()


def _integration_hosted_features() -> set[Path]:
    hosted: set[Path] = set()
    for module in sorted(_TESTS_ROOT.rglob("*.py")):
        if _BDD_ROOT in module.parents:
            continue
        for target, _ in _scenarios_targets(module):
            if target is not None:
                hosted.update(_target_feature_files(target))
    return hosted


def test_every_scenarios_target_resolves_to_an_existing_feature_file_or_directory() -> None:
    missing: set[str] = set()
    unresolved: set[str] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        for target, display in _scenarios_targets(module):
            if target is None:
                unresolved.add(f"{module.relative_to(_BDD_ROOT).as_posix()}: {display}")
                continue
            if target.is_file():
                continue
            if target.is_dir() and any(target.rglob("*.feature")):
                continue
            missing.add(f"{module.relative_to(_BDD_ROOT).as_posix()}: {display}")

    assert not unresolved, "scenarios registrations could not be statically resolved; extend the guard or use a literal/directory target:\n  " + "\n  ".join(sorted(unresolved))
    unexpected = missing - _KNOWN_MISSING_TARGETS
    assert not unexpected, "scenarios registrations point at missing feature files; the file must exist or the registration silently runs zero scenarios:\n  " + "\n  ".join(sorted(unexpected))
    stale = _KNOWN_MISSING_TARGETS - missing
    assert not stale, "known-missing scenarios targets that now resolve or were removed; shrink _KNOWN_MISSING_TARGETS:\n  " + "\n  ".join(sorted(stale))


def _executing_scenario_headings() -> int:
    integration_hosted = _integration_hosted_features()
    executing = 0
    for feature in sorted(_FEATURES.rglob("*.feature")):
        if feature.resolve() in integration_hosted:
            continue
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
    executing = _executing_scenario_headings()
    assert executing >= _MIN_EXECUTING_SCENARIO_HEADINGS, (
        f"only {executing} executing scenario headings collected by pytest tests/bdd/ (floor {_MIN_EXECUTING_SCENARIO_HEADINGS}); "
        "the restored suite had 2023 executing headings (excluding integration-hosted features), so a drop means scenarios were "
        "deselected, dropped, or retagged @awaiting-implementation"
    )
