"""Architecture gate: the run-admission use case lives in the facade (FAR-2508).

``farna.api.routes.runs`` is the API's highest-coupling module. The manual
trigger and rerun handlers used to carry the whole run-admission use case
inline - snapshot creation, entry-node/agent validation, trigger rate limiting,
run-row insertion and the relationship eager-attachment - so every persistence
collaborator the use case needs was imported into the route module as well, and
the route handler that owns HTTP concerns also owned transaction-local
orchestration.

The use case now lives in ``farna.api.services.run_application``. That is only
a real decoupling while the route module stops importing those collaborators;
a single ``from ... import`` would put the coupling straight back, and nothing
in the type checker or the endpoint tests would notice. This module pins both
halves of the split:

* the route module does NOT bind the use case's persistence collaborators, and
* the facade module DOES bind them and defines both entry points.

It is a structural assertion on purpose: the refactor changes no observable
behaviour, so no request-level test can distinguish "the use case moved" from
"the route still runs it inline".

Why this is a focused architecture test and not an import-linter contract
(docs/architecture.md, "Import Contracts"): the rule is symbol-level. The route
module must keep importing the *rest* of ``farna.db.crud.run`` (``get_run``,
``count_active_runs_for_org``, ``request_cancellation``, ...) and the rest of
``farna.db``, so a module-level ``forbidden`` contract cannot express "not
``create_run``, but everything else is fine". This is the same backstop shape
and the same justification as ``test_runtime_provider_contract.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "farna"
_ROUTE_MODULE = SRC / "api" / "routes" / "runs.py"
_FACADE_MODULE = SRC / "api" / "services" / "run_application.py"

#: The persistence collaborators the run-admission use case needs. They belong
#: to the facade; binding any of them in the route module re-couples the two
#: layers that FAR-2508 separated.
_USE_CASE_COLLABORATORS = frozenset({"get_pipeline", "create_snapshot_from_live_graph", "create_run"})

#: The use-case entry points the facade must define.
_FACADE_ENTRY_POINTS = ("create_manual_run", "create_rerun_run")


def _bound_names(tree: ast.Module) -> set[str]:
    """Every name the module binds via an ``import`` / ``from ... import``."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names


def _module_level_functions(tree: ast.Module) -> set[str]:
    return {node.name for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_route_module_does_not_bind_the_use_case_collaborators() -> None:
    tree = ast.parse(_ROUTE_MODULE.read_text())
    violations = sorted(_USE_CASE_COLLABORATORS & _bound_names(tree))
    assert not violations, f"farna/api/routes/runs.py must drive the run-admission use case through farna.api.services.run_application instead of importing its persistence collaborators (FAR-2508). Move the use of {', '.join(violations)} into the facade."


def test_facade_binds_the_use_case_collaborators() -> None:
    tree = ast.parse(_FACADE_MODULE.read_text())
    missing = sorted(_USE_CASE_COLLABORATORS - _bound_names(tree))
    assert not missing, f"farna/api/services/run_application.py must bind the use case's collaborators; missing {', '.join(missing)}."


def test_facade_defines_both_run_start_entry_points() -> None:
    tree = ast.parse(_FACADE_MODULE.read_text())
    defined = _module_level_functions(tree)
    missing = [name for name in _FACADE_ENTRY_POINTS if name not in defined]
    assert not missing, f"farna/api/services/run_application.py must define the run-start entry points; missing {', '.join(missing)}."
