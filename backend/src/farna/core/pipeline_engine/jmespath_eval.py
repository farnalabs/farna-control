"""Shared JMESPath condition evaluation for the pipeline engine.

Centralises the one truthiness rule (``bool(...)``) used across the
pipeline-engine JMESPath guard sites (conditional edges, loop counters, HITL
gate conditions, and the Router node). Previously each site compiled +
searched inline; consolidating here keeps the semantics identical and gives
the Router a single evaluator to lower onto. Every guard site goes through
:func:`evaluate_jmespath_result` (or :func:`evaluate_jmespath_condition`), so
the additive guard functions below (notably ``lower``) are available to all of
them.

Data-extraction JMESPath is NOT evaluated here: polling-trigger conditions
(``trigger_engine/polling.py``), composite schema mapping and scatter/join
projection compile and search directly, because they project a connector
result's ``records`` or a node's output rather than deciding a pipeline guard.
They intentionally do not receive the guard functions.

The truthiness rule is deliberately ``bool(result)`` — NOT a richer
list/dict/number-aware check — to preserve the exact behaviour of the original
inline sites (graph_cache conditional router used ``_is_truthy`` == ``bool``).
"""

from __future__ import annotations

from typing import Any

import jmespath
from jmespath.exceptions import JMESPathError


class _GuardFunctions(jmespath.functions.Functions):
    """Additive JMESPath functions available to pipeline guards.

    ``lower`` lets a guard compare a caller-supplied value case-insensitively
    without mutating the state. The escalation floor needs it: its Python
    matcher lowercases each changed path, and JMESPath's ``contains`` is
    case-sensitive, so a guard built only from ``contains`` would miss an
    upper-case protected path that the Python floor caught.
    """

    @jmespath.functions.signature({"types": ["string"]})
    def _func_lower(self, value: str) -> str:
        return value.lower()


#: Guard evaluation options: stock JMESPath plus the additive guard functions.
_GUARD_OPTIONS = jmespath.Options(custom_functions=_GuardFunctions())

#: Process-wide cache of compiled JMESPath expressions keyed by source string.
_COMPILED_CACHE: dict[str, Any] = {}


def compile_jmespath(expr: str | None) -> Any:
    """Compile a JMESPath *expr* (or ``None``) to a compiled expression.

    Raises ``ValueError`` (with the offending expression) when *expr* is not
    valid JMESPath. A ``None``/empty expr compiles to ``None`` so callers can
    treat "no guard" as falsy without special-casing.
    """
    if not expr:
        return None
    cached = _COMPILED_CACHE.get(expr)
    if cached is not None:
        return cached
    try:
        compiled = jmespath.compile(expr)
    except JMESPathError as exc:
        raise ValueError(f"Invalid JMESPath expression: {expr}") from exc
    _COMPILED_CACHE[expr] = compiled
    return compiled


def evaluate_jmespath_result(state: Any, expr: str | None) -> Any:
    """Evaluate JMESPath *expr* against *state* with the guard functions.

    Returns the raw result (so callers that need the matched value, such as the
    HITL gate condition, get it). An empty/``None`` expr evaluates to ``None``.
    """
    if not expr:
        return None
    compiled = compile_jmespath(expr)
    if compiled is None:
        return None
    return compiled.search(state, options=_GUARD_OPTIONS)


def evaluate_jmespath_condition(state: Any, expr: str | None) -> bool:
    """Evaluate JMESPath *expr* against *state*, returning ``bool(...)`` truthiness.

    An empty/``None`` expr is treated as falsy (no guard present).
    """
    return bool(evaluate_jmespath_result(state, expr))
