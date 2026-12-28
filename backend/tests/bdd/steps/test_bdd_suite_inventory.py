from __future__ import annotations

import ast
from pathlib import Path

_BDD_ROOT = Path(__file__).resolve().parent.parent
_TESTS_ROOT = _BDD_ROOT.parent
_FEATURES = _BDD_ROOT / "features"
_INTEGRATION_ROOT = _TESTS_ROOT / "integration"
_KNOWN_MISSING_TARGETS = frozenset(
    {
        "steps/test_connectors.py: ../features/connectors/google_docs.feature",
    }
)
_MIN_EXECUTING_SCENARIO_HEADINGS = 2023


def _evaluate_path_expression(node: ast.AST, module: Path, constants: dict[str, str | Path]) -> str | Path | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return str(module)
        return constants.get(node.id)
    if isinstance(node, ast.Attribute):
        value = _evaluate_path_expression(node.value, module, constants)
        if isinstance(value, Path) and node.attr == "parent":
            return value.parent
        return None
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "str" and len(node.args) == 1 and not node.keywords:
            value = _evaluate_path_expression(node.args[0], module, constants)
            return None if value is None else str(value)
        if isinstance(func, ast.Name) and func.id == "Path" and not node.keywords:
            parts = [_evaluate_path_expression(arg, module, constants) for arg in node.args]
            if any(not isinstance(part, (str, Path)) for part in parts):
                return None
            return Path(*(str(part) for part in parts))
        if isinstance(func, ast.Attribute) and func.attr == "resolve" and not node.args and not node.keywords:
            value = _evaluate_path_expression(func.value, module, constants)
            if isinstance(value, Path):
                return value.resolve()
            return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _evaluate_path_expression(node.left, module, constants)
        right = _evaluate_path_expression(node.right, module, constants)
        if isinstance(left, Path) and isinstance(right, (str, Path)):
            return left / right
    return None


def _module_constants(tree: ast.Module, module: Path) -> dict[str, str | Path]:
    constants: dict[str, str | Path] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                continue
            name = statement.targets[0].id
            value_node = statement.value
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            name = statement.target.id
            value_node = statement.value
        else:
            continue
        value = _evaluate_path_expression(value_node, module, constants)
        if value is not None:
            constants[name] = value
    return constants


def _scenarios_targets(module: Path, tree: ast.Module) -> tuple[list[tuple[Path, str]], list[str]]:
    constants = _module_constants(tree, module)
    targets: list[tuple[Path, str]] = []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "scenarios" or not node.args:
            continue
        first = node.args[0]
        value = _evaluate_path_expression(first, module, constants)
        if not isinstance(value, (str, Path)):
            unresolved.append(f"{module}: scenarios() target at line {node.lineno} could not be statically resolved")
            continue
        target = Path(value)
        if not target.is_absolute():
            target = module.parent / target
        label = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ast.unparse(first)
        targets.append((target.resolve(), label))
    return targets, unresolved


def _target_contains_features(target: Path) -> bool:
    if target.is_file():
        return target.suffix == ".feature"
    return target.is_dir() and any(target.rglob("*.feature"))


def _integration_hosted_features() -> set[Path]:
    hosted: set[Path] = set()
    unresolved: list[str] = []
    for module in sorted(_INTEGRATION_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        targets, unresolved_targets = _scenarios_targets(module, tree)
        unresolved.extend(unresolved_targets)
        for target, _label in targets:
            if target.is_file():
                hosted.add(target)
            elif target.is_dir():
                hosted.update(path.resolve() for path in target.rglob("*.feature"))
    assert not unresolved, "integration scenarios registrations have targets that cannot be statically resolved:\n  " + "\n  ".join(sorted(unresolved))
    return hosted


def test_every_scenarios_registration_targets_an_existing_feature_file() -> None:
    missing: set[str] = set()
    unresolved: set[str] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        targets, unresolved_targets = _scenarios_targets(module, tree)
        unresolved.update(unresolved_targets)
        for target, label in targets:
            if _target_contains_features(target):
                continue
            missing.add(f"{module.relative_to(_BDD_ROOT).as_posix()}: {label}")

    assert not unresolved, "scenarios registrations have targets that cannot be statically resolved, so a missing target could silently run zero scenarios:\n  " + "\n  ".join(sorted(unresolved))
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
        f"only {executing} executing scenario headings found (floor {_MIN_EXECUTING_SCENARIO_HEADINGS}); the restored tests/bdd/ suite had 2023 executing headings (integration-hosted features excluded), so a drop means scenarios were deselected, dropped, or retagged @awaiting-implementation"
    )
