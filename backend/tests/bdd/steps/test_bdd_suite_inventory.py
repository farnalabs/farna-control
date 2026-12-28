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
_MIN_EXECUTING_SCENARIO_HEADINGS = 2027


def _scenarios_string_literals(tree: ast.AST) -> list[str]:
    literals: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "scenarios":
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.endswith(".feature"):
            literals.append(first.value)
    return literals


def test_every_scenarios_literal_targets_an_existing_feature_file() -> None:
    missing: set[str] = set()
    for module in sorted(_BDD_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        for literal in _scenarios_string_literals(tree):
            target = (module.parent / literal).resolve()
            if target.is_file():
                continue
            missing.add(f"{module.relative_to(_BDD_ROOT).as_posix()}: {literal}")

    unexpected = missing - _KNOWN_MISSING_TARGETS
    assert not unexpected, "scenarios registrations point at missing feature files; the file must exist or the registration silently runs zero scenarios:\n  " + "\n  ".join(sorted(unexpected))
    stale = _KNOWN_MISSING_TARGETS - missing
    assert not stale, "known-missing scenarios targets that now resolve or were removed; shrink _KNOWN_MISSING_TARGETS:\n  " + "\n  ".join(sorted(stale))


def _executing_scenario_headings() -> int:
    executing = 0
    for feature in sorted(_FEATURES.rglob("*.feature")):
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
    assert executing >= _MIN_EXECUTING_SCENARIO_HEADINGS, f"only {executing} executing scenario headings found (floor {_MIN_EXECUTING_SCENARIO_HEADINGS}); the restored suite had 2027 executing headings, so a drop means scenarios were deselected, dropped, or retagged @awaiting-implementation"
