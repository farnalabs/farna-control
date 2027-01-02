"""Unit tests for the DB-layer org cost-state advisory lock (FAR-1833)."""

import ast
import inspect

from farna.core import runner_capacity
from farna.db.crud import org_cost_state_lock


def test_db_module_is_the_definition_and_core_reexports_it() -> None:
    assert org_cost_state_lock.lock_org_cost_state.__module__ == "farna.db.crud.org_cost_state_lock"
    assert runner_capacity.lock_org_cost_state is org_cost_state_lock.lock_org_cost_state
    assert runner_capacity.org_cost_state_lock_keys is org_cost_state_lock.org_cost_state_lock_keys


def test_db_module_imports_only_db_layer_and_stdlib() -> None:
    tree = ast.parse(inspect.getsource(org_cost_state_lock))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
    core_imports = [name for name in imported if name == "farna.core" or name.startswith("farna.core.")]
    assert not core_imports
