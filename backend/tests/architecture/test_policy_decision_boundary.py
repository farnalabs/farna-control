"""Architecture tests for the policy decision point and enforcement point split (FLOOR-01).

The policy decision point lives in the control plane and owns policy decisions,
policy authoring and their evidence. The thin policy enforcement point lives in
the runtime or runner, consumes a read-only or baked policy bundle and performs
no policy authoring or decision ownership. These tests prove that boundary
mechanically over the enforcement point's source tree.
"""

from __future__ import annotations

import ast
import dataclasses
import re
from pathlib import Path

import pytest

import farna.core.policy_enforcement as enforcement_module
from farna.core.policy_bundle import BakedPolicyBundle, PolicyOutcome, PolicyRule, parse_baked_bundle
from farna.core.policy_decision.authoring import author_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementError, PolicyEnforcementPoint
from farna.db.models.policy_decision import PolicyDecisionRecord

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
SRC_ROOT = BACKEND_ROOT / "src" / "farna"
PEP_ROOT = SRC_ROOT / "core" / "policy_enforcement"
CONTROL_PLANE_ROOT = SRC_ROOT / "core" / "policy_decision"
BUNDLE_ROOT = SRC_ROOT / "core" / "policy_bundle"
POLICY_DECISION_MODEL = SRC_ROOT / "db" / "models" / "policy_decision.py"
POLICY_DECISION_MIGRATION = SRC_ROOT / "db" / "migrations" / "versions" / "0389_policy_decisions.py"
POLICY_DECISION_PRODUCT_MAP = REPO_ROOT / "docs" / "product-map" / "core" / "policy-decision-boundary.md"

_ALLOWED_STDLIB_IMPORTS = frozenset({"__future__", "collections.abc", "dataclasses", "enum", "types", "typing"})
_ALLOWED_POLICY_BUNDLE_NAMES = frozenset({"BakedPolicyBundle", "PolicyOutcome"})
_ALLOWED_ENFORCEMENT_MODULES = ("farna.core.policy_enforcement",)
_FORBIDDEN_IDENTIFIER = re.compile(
    r"author|write|save|persist|store|create|insert|update|delete|mutat|decide|decision|evaluat|record|append|publish|compile|ingest|replace|remove|unlink|rename",
    re.IGNORECASE,
)
_FORBIDDEN_CALLS = frozenset(
    {
        "PolicyRule",
        "BakedPolicyBundle",
        "PolicyBundle",
        "compute_policy_bundle_digest",
        "parse_baked_bundle",
        "load_baked_bundle",
        "author_policy_bundle",
        "bake_policy_bundle",
        "getattr",
        "setattr",
        "delattr",
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
    }
)
_GUARDRAIL_TERM = re.compile(r"guardrail", re.IGNORECASE)


def _python_files(root: Path) -> list[Path]:
    assert root.is_dir(), f"missing package directory: {root}"
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _import_violations(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                violations.append(f"{label}:{node.lineno} relative import is not allowed in the enforcement point")
            module = node.module or ""
            violations.extend(_from_import_violations(module, [alias.name for alias in node.names], label, node.lineno))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("farna"):
                    if not _is_own_enforcement_module(alias.name):
                        violations.append(f"{label}:{node.lineno} imports forbidden Farna module {alias.name!r}")
                    continue
                if alias.name not in _ALLOWED_STDLIB_IMPORTS:
                    violations.append(f"{label}:{node.lineno} imports forbidden module {alias.name!r}")
    return violations


def _from_import_violations(module: str, names: list[str], label: str, lineno: int) -> list[str]:
    violations: list[str] = []
    if _is_own_enforcement_module(module):
        return violations
    if module == "farna.core.policy_bundle":
        for name in names:
            if name not in _ALLOWED_POLICY_BUNDLE_NAMES:
                violations.append(f"{label}:{lineno} imports forbidden policy bundle symbol {name!r}")
        return violations
    if module.startswith("farna"):
        violations.append(f"{label}:{lineno} imports forbidden Farna module {module!r}")
        return violations
    if module not in _ALLOWED_STDLIB_IMPORTS:
        violations.append(f"{label}:{lineno} imports forbidden module {module!r}")
    return violations


def _is_own_enforcement_module(module: str) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in _ALLOWED_ENFORCEMENT_MODULES)


def _identifier_violations(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    docstrings = _docstring_constant_ids(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and _FORBIDDEN_IDENTIFIER.search(node.name):
            violations.append(f"{label}:{node.lineno} definition {node.name!r}")
        elif isinstance(node, ast.Name) and _FORBIDDEN_IDENTIFIER.search(node.id):
            violations.append(f"{label}:{node.lineno} identifier {node.id!r}")
        elif isinstance(node, ast.Attribute) and _FORBIDDEN_IDENTIFIER.search(node.attr):
            violations.append(f"{label}:{node.lineno} attribute .{node.attr}")
        elif isinstance(node, ast.arg) and _FORBIDDEN_IDENTIFIER.search(node.arg):
            violations.append(f"{label}:{node.lineno} parameter {node.arg!r}")
        elif isinstance(node, ast.keyword) and node.arg and _FORBIDDEN_IDENTIFIER.search(node.arg):
            violations.append(f"{label}:{node.lineno} keyword {node.arg!r}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings and _FORBIDDEN_IDENTIFIER.search(node.value):
            violations.append(f"{label}:{node.lineno} string literal {node.value!r}")
    return violations


def _call_violations(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name in _FORBIDDEN_CALLS:
            violations.append(f"{label}:{node.lineno} calls forbidden symbol {name!r}")
    return violations


def _write_open_violations(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name not in {"open", "write_text", "write_bytes", "mkdir", "unlink", "rename", "replace", "remove"}:
            continue
        if name != "open":
            violations.append(f"{label}:{node.lineno} calls {name}()")
            continue
        mode_node = node.args[1] if len(node.args) > 1 else next((keyword.value for keyword in node.keywords if keyword.arg == "mode"), None)
        if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str) and any(flag in mode_node.value for flag in ("w", "a", "x", "+")):
            violations.append(f"{label}:{node.lineno} opens a file for writing with mode {mode_node.value!r}")
    return violations


def test_enforcement_point_imports_only_read_only_bundle_contract() -> None:
    files = _python_files(PEP_ROOT)
    assert files, "the enforcement point package contains no Python modules"
    violations: list[str] = []
    for path in files:
        violations.extend(_import_violations(path.read_text(encoding="utf-8"), str(path.relative_to(SRC_ROOT))))
    assert not violations, "the policy enforcement point must import only the read-only policy bundle view (no policy authoring, control-plane decision, database or API imports):\n" + "\n".join(violations)


def test_enforcement_point_performs_no_policy_authoring_or_decision_ownership() -> None:
    files = _python_files(PEP_ROOT)
    violations: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        label = str(path.relative_to(SRC_ROOT))
        violations.extend(_identifier_violations(source, label))
        violations.extend(_call_violations(source, label))
        violations.extend(_write_open_violations(source, label))
    assert not violations, "the policy enforcement point must not author policy or own policy decisions:\n" + "\n".join(violations)


def test_enforcement_point_public_surface_lists_only_enforcement_symbols() -> None:
    assert set(enforcement_module.__all__) == {"EnforcementResult", "PolicyEnforcementError", "PolicyEnforcementPoint", "enforce_policy_outcome"}
    forbidden_exports = [name for name in enforcement_module.__all__ if _FORBIDDEN_IDENTIFIER.search(name)]
    assert not forbidden_exports, f"the enforcement point exports authoring or decision-ownership symbols: {forbidden_exports}"


def test_baked_policy_bundle_is_read_only() -> None:
    authored = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(PolicyRule(rule_id="allow-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),),
    )
    baked = parse_baked_bundle(authored.to_baked_bytes(), expected_digest=authored.digest)
    assert dataclasses.is_dataclass(baked)
    assert BakedPolicyBundle.__dataclass_params__.frozen is True
    assert dataclasses.is_dataclass(baked.rules[0])
    assert PolicyRule.__dataclass_params__.frozen is True
    assert baked.digest == authored.digest
    with pytest.raises(dataclasses.FrozenInstanceError):
        baked.version = "tampered"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        baked.rules[0].effect = PolicyOutcome.DENY  # type: ignore[misc]


def test_control_plane_owns_policy_decision_record() -> None:
    assert POLICY_DECISION_MODEL.is_file(), "the policy decision ORM model must exist in the db models package"
    point_source = (CONTROL_PLANE_ROOT / "point.py").read_text(encoding="utf-8")
    tree = ast.parse(point_source)
    imported_names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert "PolicyDecisionRecord" in imported_names, "the control-plane policy decision point must own the persisted policy decision record"
    columns = set(PolicyDecisionRecord.__table__.columns.keys())
    assert {"organisation_id", "decision_point", "outcome", "policy_bundle_version", "policy_bundle_digest"} <= columns
    enforcement_sources = [path.read_text(encoding="utf-8") for path in _python_files(PEP_ROOT)]
    for source in enforcement_sources:
        assert "PolicyDecisionRecord" not in source, "the enforcement point must not reference the control-plane policy decision record"
        assert "farna.db" not in source, "the enforcement point must not import the database layer"


def test_policy_decision_code_uses_policy_decision_terminology() -> None:
    sources = [path.read_text(encoding="utf-8") for root in (PEP_ROOT, CONTROL_PLANE_ROOT, BUNDLE_ROOT) for path in _python_files(root)]
    for path in (POLICY_DECISION_MODEL, POLICY_DECISION_MIGRATION, POLICY_DECISION_PRODUCT_MAP):
        sources.append(path.read_text(encoding="utf-8"))
    violations = [source for source in sources if _GUARDRAIL_TERM.search(source)]
    assert not violations, "policy decisions must use 'policy decision' terminology and must not reuse 'guardrail'"


def test_architecture_scanners_reject_authoring_and_decision_ownership() -> None:
    authoring_source = "def author_policy():\n    return {'rule': 'allow'}\n"
    decision_source = "def run(decision_point):\n    return decision_point.record_policy_decision('allow')\n"
    write_source = "def persist(path):\n    return path.write_text('policy')\n"
    assert _identifier_violations(authoring_source, "synthetic.py")
    assert _identifier_violations(decision_source, "synthetic.py")
    assert _write_open_violations(write_source, "synthetic.py")
    forbidden_import = "from farna.core.policy_decision import PolicyDecisionPoint\n"
    db_import = "from farna.db.models.policy_decision import PolicyDecisionRecord\n"
    allowed_import = "from farna.core.policy_bundle import BakedPolicyBundle\n"
    assert _import_violations(forbidden_import, "synthetic.py")
    assert _import_violations(db_import, "synthetic.py")
    assert not _import_violations(allowed_import, "synthetic.py")
    rule_import = "from farna.core.policy_bundle import PolicyRule\n"
    digest_import = "from farna.core.policy_bundle import compute_policy_bundle_digest\n"
    dynamic_import = "import importlib\n"
    os_import = "import os\n"
    assert _import_violations(rule_import, "synthetic.py")
    assert _import_violations(digest_import, "synthetic.py")
    assert _import_violations(dynamic_import, "synthetic.py")
    assert _import_violations(os_import, "synthetic.py")
    authoring_call = "_rules = [PolicyRule(rule_id='r', action='a', effect=PolicyOutcome.ALLOW)]\n"
    bundle_call = "_bundle = BakedPolicyBundle(bundle_id='b', version='1', digest='0', rules=())\n"
    dynamic_call = "_module = __import__('farna.core.policy_' + 'decision')\n"
    getattr_call = "_fn = getattr(object(), 'author' + '_policy')\n"
    assert _call_violations(authoring_call, "synthetic.py")
    assert _call_violations(bundle_call, "synthetic.py")
    assert _call_violations(dynamic_call, "synthetic.py")
    assert _call_violations(getattr_call, "synthetic.py")


def test_enforcement_point_type_checks_bundle_and_fails_closed() -> None:
    authored = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(PolicyRule(rule_id="allow-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),),
    )
    baked = parse_baked_bundle(authored.to_baked_bytes(), expected_digest=authored.digest)
    point = PolicyEnforcementPoint(baked)
    with pytest.raises(TypeError):
        PolicyEnforcementPoint(object())  # type: ignore[arg-type]
    with pytest.raises(PolicyEnforcementError):
        point.enforce(action="sandbox.dispatch", outcome=PolicyOutcome.ALLOW, bundle_version="different", bundle_digest=baked.digest)
