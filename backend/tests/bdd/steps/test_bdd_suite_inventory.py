from __future__ import annotations

import ast
from pathlib import Path

_BDD_ROOT = Path(__file__).resolve().parent.parent
_FEATURES = _BDD_ROOT / "features"
_KNOWN_MISSING_TARGETS = frozenset(
    {
        "steps/test_connectors.py: ../features/connectors/google_docs.feature",
    }
)
_MIN_EXECUTING_SCENARIO_HEADINGS = 2023


def _module_level_constants(tree: ast.Module) -> dict[str, ast.expr]:
    constants: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            constants[node.target.id] = node.value
    return constants


def _resolve_path_expr(expr: ast.expr, module: Path, constants: dict[str, ast.expr], seen: frozenset[str]) -> Path | None:
    """Resolve a ``scenarios(...)`` target expression to a filesystem path.

    Handles string literals, ``str(...)``, a ``Path(__file__).resolve().parent``
    chain joined with ``/`` segments, and references to module-level constants
    (such as the directory registration ``scenarios(_features_dir)``). Returns
    ``None`` for an expression it cannot resolve so callers skip it rather than
    flag a false positive.
    """
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return Path(expr.value)
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name) and func.id in {"str", "Path"} and len(expr.args) == 1:
            return _resolve_path_expr(expr.args[0], module, constants, seen)
        if isinstance(func, ast.Attribute) and func.attr == "resolve" and not expr.args:
            return _resolve_path_expr(func.value, module, constants, seen)
        return None
    if isinstance(expr, ast.Attribute):
        if expr.attr == "resolve":
            return _resolve_path_expr(expr.value, module, constants, seen)
        if expr.attr == "parent":
            base = _resolve_path_expr(expr.value, module, constants, seen)
            return None if base is None else base.parent
        return None
    if isinstance(expr, ast.Name):
        if expr.id == "__file__":
            return module
        if expr.id in constants and expr.id not in seen:
            return _resolve_path_expr(constants[expr.id], module, constants, seen | {expr.id})
        return None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        left = _resolve_path_expr(expr.left, module, constants, seen)
        right = _resolve_path_expr(expr.right, module, constants, seen)
        if left is None or right is None:
            return None
        return left / right
    return None


def _scenarios_targets(module: Path, tree: ast.Module) -> list[tuple[str, Path]]:
    """Return ``(label, resolved target)`` for every ``scenarios(...)`` call."""
    constants = _module_level_constants(tree)
    targets: list[tuple[str, Path]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "scenarios":
            continue
        if not node.args:
            continue
        arg = node.args[0]
        resolved = _resolve_path_expr(arg, module, constants, frozenset())
        if resolved is None:
            continue
        target = resolved if resolved.is_absolute() else module.parent / resolved
        label = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ast.unparse(arg)
        targets.append((label, target.resolve()))
    return targets


def _target_exists(target: Path) -> bool:
    if target.suffix == ".feature":
        return target.is_file()
    return target.is_dir() and any(target.rglob("*.feature"))


def test_every_scenarios_registration_targets_an_existing_feature() -> None:
    missing: set[str] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        for label, target in _scenarios_targets(module, tree):
            if _target_exists(target):
                continue
            missing.add(f"{module.relative_to(_BDD_ROOT).as_posix()}: {label}")

    unexpected = missing - _KNOWN_MISSING_TARGETS
    assert not unexpected, "scenarios registrations point at missing feature files/directories; the target must exist or the registration silently runs zero scenarios:\n  " + "\n  ".join(sorted(unexpected))
    stale = _KNOWN_MISSING_TARGETS - missing
    assert not stale, "known-missing scenarios targets that now resolve or were removed; shrink _KNOWN_MISSING_TARGETS:\n  " + "\n  ".join(sorted(stale))


def _bdd_collected_features() -> set[Path]:
    """Feature files registered by a module under ``tests/bdd/`` (the BDD job's scope)."""
    collected: set[Path] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        for _label, target in _scenarios_targets(module, tree):
            if target.suffix == ".feature":
                if target.is_file():
                    collected.add(target)
            elif target.is_dir():
                collected.update(feature.resolve() for feature in target.rglob("*.feature"))
    return collected


def _executing_scenario_headings() -> int:
    collected = _bdd_collected_features()
    executing = 0
    for feature in sorted(_FEATURES.rglob("*.feature")):
        if feature.resolve() not in collected:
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
        f"only {executing} executing scenario headings collected by pytest tests/bdd/ (floor {_MIN_EXECUTING_SCENARIO_HEADINGS}); the restored suite had 2023 collected headings, so a drop means scenarios were deselected, dropped, or retagged @awaiting-implementation"
    )
