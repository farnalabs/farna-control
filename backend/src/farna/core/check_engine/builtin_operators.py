"""Deterministic built-in operators for ``custom_function`` checks."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

SET_RELATION_FUNCTION = "set_relation"
SET_RELATIONS: tuple[str, ...] = ("subset", "equal", "disjoint")
_SET_RELATION_CONFIG_KEYS = frozenset({"left_field", "right_field", "relation"})


class BuiltinOperatorConfigError(ValueError):
    """Raised when a built-in deterministic operator's config is malformed."""


@dataclass(frozen=True)
class SetRelationConfig:
    """Validated configuration for the ``set_relation`` operator."""

    left_field: str
    right_field: str
    relation: str


BuiltinOperatorEvaluate = Callable[[Mapping[str, Any], Any], dict[str, Any]]
BuiltinOperatorValidate = Callable[[Any], None]


@dataclass(frozen=True)
class BuiltinOperator:
    """A deterministic operator resolved by name for ``custom_function`` checks."""

    evaluate: BuiltinOperatorEvaluate
    validate: BuiltinOperatorValidate


def resolve_output_field(output: Mapping[str, Any], field: str) -> tuple[bool, Any]:
    """Resolve a (possibly dotted) ``field`` path against *output*.

    Returns ``(found, value)``. Segment matching is an EXACT key lookup — never
    a substring match. A single-segment field behaves exactly like a top-level
    ``output.get(field)`` lookup.
    """
    if not field:
        return False, None
    current: Any = output
    for segment in field.split("."):
        if not segment or not isinstance(current, Mapping) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def is_dotted_path(path: str) -> bool:
    """Return whether ``path`` is a non-empty dotted key path."""
    return bool(path) and "" not in path.split(".")


def parse_set_relation_config(raw: Any) -> SetRelationConfig:
    """Validate a ``set_relation`` ``function_config``; raise on malformed input."""
    if not isinstance(raw, Mapping):
        raise BuiltinOperatorConfigError("set_relation configuration must be an object with left_field, right_field and relation")
    unknown = sorted(str(key) for key in set(raw) - _SET_RELATION_CONFIG_KEYS)
    if unknown:
        raise BuiltinOperatorConfigError(f"set_relation configuration has unknown key(s): {', '.join(unknown)}")
    left_field = raw.get("left_field")
    right_field = raw.get("right_field")
    relation = raw.get("relation")
    for name, value in (("left_field", left_field), ("right_field", right_field)):
        if not isinstance(value, str) or not value.strip() or not is_dotted_path(value):
            raise BuiltinOperatorConfigError(f"set_relation '{name}' must be a non-empty dotted field path")
    if not isinstance(relation, str) or relation not in SET_RELATIONS:
        raise BuiltinOperatorConfigError("set_relation 'relation' must be one of subset|equal|disjoint")
    return SetRelationConfig(left_field=str(left_field), right_field=str(right_field), relation=str(relation))


def validate_set_relation_config(raw: Any) -> None:
    """Write-time validator for the ``set_relation`` operator config."""
    parse_set_relation_config(raw)


def _error_payload(detail: str) -> dict[str, Any]:
    # Import from the typed-judge leaf module rather than the package: the
    # package imports this module at package import time.
    from farna.core.check_engine.typed_judge.errors import JUDGE_CONFIGURATION_CODE

    return {"outcome": "error", "error_code": JUDGE_CONFIGURATION_CODE, "detail": detail}


def _verdict_payload(passed: bool, detail: str) -> dict[str, Any]:
    return {"passed": passed, "score": 1.0 if passed else 0.0, "detail": detail}


def _assert_json_safe(value: Any) -> None:
    """Reject types ``json.dumps`` would coerce rather than serialise as JSON.

    JSON has no tuple or non-string object-key concept. Without this guard
    ``json.dumps`` silently serialises a tuple as an array and coerces a
    mapping's non-string keys to strings, making distinct Python values
    compare equal. Fail closed instead.
    """
    if isinstance(value, (type(None), bool, int, float, str)):
        return
    if isinstance(value, list):
        for item in value:
            _assert_json_safe(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"non-string object key type {type(key).__name__}")
            _assert_json_safe(item)
        return
    raise TypeError(f"unsupported JSON type {type(value).__name__}")


def _canonical_element_key(value: Any) -> str:
    _assert_json_safe(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _set_relation_verdict(config: SetRelationConfig, left_keys: set[str], right_keys: set[str]) -> tuple[bool, str]:
    prefix = f"set_relation: left_field {config.left_field!r} {config.relation} right_field {config.right_field!r}"
    if config.relation == "subset":
        passed = left_keys <= right_keys
        return passed, f"{prefix} {'satisfied' if passed else 'not satisfied'} ({len(left_keys)} distinct element(s), {len(left_keys - right_keys)} missing)"
    if config.relation == "equal":
        passed = left_keys == right_keys
        return passed, f"{prefix} {'satisfied' if passed else 'not satisfied'} (left_only={len(left_keys - right_keys)}, right_only={len(right_keys - left_keys)})"
    passed = left_keys.isdisjoint(right_keys)
    return passed, f"{prefix} {'satisfied' if passed else 'not satisfied'} (shared={len(left_keys & right_keys)})"


def evaluate_set_relation(output: Mapping[str, Any], raw_config: Any) -> dict[str, Any]:
    """Evaluate the ``set_relation`` operator against two runtime lists.

    Returns a judge-callable legacy verdict dict for a defined relation and a
    typed ``error`` verdict for malformed config, an unresolvable field, a
    non-list value or a non-JSON-safe value such as a Python-only tuple or a
    mapping with non-string keys (all fail closed). Empty lists are valid sets
    and are evaluated by the relation.
    """
    try:
        config = parse_set_relation_config(raw_config)
    except BuiltinOperatorConfigError as exc:
        return _error_payload(str(exc))

    left_found, left_raw = resolve_output_field(output, config.left_field)
    if not left_found:
        return _error_payload(f"set_relation left_field {config.left_field!r} was not found in the output")
    right_found, right_raw = resolve_output_field(output, config.right_field)
    if not right_found:
        return _error_payload(f"set_relation right_field {config.right_field!r} was not found in the output")

    for name, value in ((config.left_field, left_raw), (config.right_field, right_raw)):
        if not isinstance(value, list):
            return _error_payload(f"set_relation field {name!r} must resolve to a list (got {type(value).__name__})")

    try:
        left_keys = {_canonical_element_key(item) for item in left_raw}
        right_keys = {_canonical_element_key(item) for item in right_raw}
    except (TypeError, ValueError, RecursionError) as exc:
        return _error_payload(f"set_relation encountered a non-JSON element ({type(exc).__name__})")

    passed, detail = _set_relation_verdict(config, left_keys, right_keys)
    return _verdict_payload(passed, detail)


BUILTIN_OPERATORS: dict[str, BuiltinOperator] = {
    SET_RELATION_FUNCTION: BuiltinOperator(
        evaluate=evaluate_set_relation,
        validate=validate_set_relation_config,
    ),
}


def get_builtin_operator(name: str) -> BuiltinOperator | None:
    """Return the built-in operator registered under *name*, or ``None``."""
    return BUILTIN_OPERATORS.get(name)


__all__ = [
    "BUILTIN_OPERATORS",
    "SET_RELATIONS",
    "SET_RELATION_FUNCTION",
    "BuiltinOperator",
    "BuiltinOperatorConfigError",
    "SetRelationConfig",
    "evaluate_set_relation",
    "get_builtin_operator",
    "is_dotted_path",
    "parse_set_relation_config",
    "resolve_output_field",
    "validate_set_relation_config",
]
