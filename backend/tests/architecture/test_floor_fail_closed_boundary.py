"""Architecture tests: every mint and dispatch seam fails closed on floor absence (FLOOR-04).

The policy decision point, the policy enforcement point and the egress mediator
are required policy-floor components. The mint gate and each dispatch seam must
invoke the shared presence check - a dropped call site would silently restore an
unguarded execution path - so this test asserts the call sites mechanically over
the source tree and pins the closed vocabulary shape.
"""

from __future__ import annotations

import ast
from pathlib import Path

from farna.floor_components import (
    FLOOR_COMPONENT_ABSENT_SENTENCES,
    FLOOR_COMPONENT_FAILURE_CODES,
    FLOOR_COMPONENTS,
    FloorComponent,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = BACKEND_ROOT / "src" / "farna"

_DB_RUN = SRC_ROOT / "db" / "crud" / "run.py"
_POLICY_GATE = SRC_ROOT / "core" / "bundled_runner" / "policy_gate.py"
_RUNNER_DISPATCH = SRC_ROOT / "core" / "bundled_runner" / "runner_dispatch.py"
_SANDBOX_ENTRYPOINT = SRC_ROOT / "core" / "pipeline_engine" / "sandbox_agent" / "entrypoint.py"
_SANDBOX_COMMANDS = SRC_ROOT / "core" / "pipeline_engine" / "node_sandbox_commands.py"


def _function_node(source: str, function_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            return node
    raise AssertionError(f"function {function_name!r} was not found")


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def _required_components(node: ast.AST) -> set[str]:
    components: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if not isinstance(func, ast.Name) or func.id != "require_floor_component":
            continue
        for arg in child.args:
            if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name) and arg.value.id == "FloorComponent":
                components.add(arg.attr)
    return components


def test_run_mint_creation_requires_every_floor_component_before_insert() -> None:
    create_run = _function_node(_DB_RUN.read_text(encoding="utf-8"), "create_run")
    assert "_enforce_run_creation_gates" in _called_names(create_run)
    gates = _function_node(_DB_RUN.read_text(encoding="utf-8"), "_enforce_run_creation_gates")
    assert "require_floor_components" in _called_names(gates)


def test_dispatch_seams_require_every_floor_component_before_a_job_starts() -> None:
    bundled = _function_node(_RUNNER_DISPATCH.read_text(encoding="utf-8"), "run_bundled_runner_node")
    assert "require_floor_components" in _called_names(bundled)
    sandbox = _function_node(_SANDBOX_ENTRYPOINT.read_text(encoding="utf-8"), "_sandbox_agent_impl")
    assert "require_floor_components" in _called_names(sandbox)


def test_policy_gate_requires_the_enforcement_point_and_env_builder_the_egress_mediator() -> None:
    policy_gate = _function_node(_POLICY_GATE.read_text(encoding="utf-8"), "enforce_runner_dispatch_policy")
    assert _required_components(policy_gate) == {"POLICY_ENFORCEMENT_POINT"}
    env_builder = _function_node(_SANDBOX_COMMANDS.read_text(encoding="utf-8"), "_build_sandbox_envs")
    assert _required_components(env_builder) == {"EGRESS_MEDIATOR"}


def test_call_site_scanners_detect_a_missing_floor_component_check() -> None:
    empty_source = "def create_run():\n    return None\n"
    guarded_source = "def create_run():\n    require_floor_components()\n    return None\n"
    targeted_source = "def gate():\n    require_floor_component(FloorComponent.EGRESS_MEDIATOR)\n"
    assert "require_floor_components" not in _called_names(_function_node(empty_source, "create_run"))
    assert "require_floor_components" in _called_names(_function_node(guarded_source, "create_run"))
    assert not _required_components(_function_node(empty_source, "create_run"))
    assert _required_components(_function_node(targeted_source, "gate")) == {"EGRESS_MEDIATOR"}


def test_floor_component_vocabulary_has_one_named_code_and_one_sentence_each() -> None:
    assert set(FLOOR_COMPONENTS) == {member.value for member in FloorComponent}
    assert set(FLOOR_COMPONENT_FAILURE_CODES) == set(FLOOR_COMPONENTS)
    assert len(set(FLOOR_COMPONENT_FAILURE_CODES.values())) == 3
    for component in FLOOR_COMPONENTS:
        sentence = FLOOR_COMPONENT_ABSENT_SENTENCES[component]
        assert FLOOR_COMPONENT_FAILURE_CODES[component].startswith("floor.")
        assert sentence.endswith(".")
        assert sentence.count(".") == 1
