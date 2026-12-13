"""Parameter value validation: the single validator, and the dispatch gate.

The pure validator (:func:`validate_parameter_values`) is the ONE definition of
what a schema-bound parameter value must satisfy. It is shared by three
consumers and must not drift between them:

* the REST ``POST /parameter-schemas/{id}/validate`` endpoint,
* the MCP ``validate_parameter_schema`` tool, and
* the DISPATCH gate (:func:`guard_resolved_parameters`), which refuses a node
  whose resolved parameters are invalid BEFORE the prompt is rendered.

The dispatch gate is what makes validation load-bearing. Before it existed the
validator was advisory: a schema default, a parameter-set value or a node
override could carry a wrong-typed value into the renderer, where the agent path
raised ``TypeError`` (node died) or the sandbox path silently skipped the node
with exit code 0. Validation ran only on demand.

Decisions this module encodes (all deliberate, all pinned by tests):

* **Validate the RESOLVED dict, at dispatch.** The snapshot resolver merges
  schema defaults, then the parameter set, then node overrides, and bakes the
  result onto the node as ``_resolved_parameters``. It ALSO bakes the declared
  parameter definitions as ``_parameter_declarations`` (the resolver is in the
  DB layer, which may not import core, so it writes the literal key). The gate
  runs on the merge RESULT, so whatever layer supplied the bad value is caught
  by one check at one point - the last determinate moment before execution.
* **Never coerce.** A wrong-typed value is rejected, never converted. Coercion
  would silently change what the author meant (``"42"`` is not ``42``).
* **Undeclared keys are kept, and surfaced.** A set or override key with no
  schema declaration still reaches the render context (dropping it would break
  existing pipelines that reference it), but it is logged as a structured
  warning rather than passing silently - it can never be type-checked, so the
  author must be able to see it.
* **The validator's "required" governs execution.** ``required`` means
  ``values.get(name) is not None``: an explicit ``None`` is missing, while
  ``""``/``0``/``False`` satisfy it. The composite port check has a different
  notion (key PRESENCE), but it runs at graph-save time against composite
  templates whose ports carry no declared type, so it is not an execution gate
  and does not govern dispatch. For schema-bound parameters the rule here wins,
  which is why a required parameter resolving to ``None`` now fails at dispatch
  instead of rendering the literal word ``None`` into a prompt.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

_log = logging.getLogger(__name__)

#: The node key the snapshot resolver bakes the declared parameter definitions
#: onto. Kept as a literal in ``db.crud.pipeline_snapshot`` (the DB layer may not
#: import core); this constant is the single documented spelling on the read
#: side and is what the dispatch gate looks for.
PARAMETER_DECLARATIONS_KEY = "_parameter_declarations"


# One validation failure: the declared parameter name and why it failed. Kept
# as a plain comment rather than a class docstring so it stays out of the
# generated OpenAPI description (the wire shape of this response model is
# unchanged by moving it out of the API module).
class ValidationErrorItem(BaseModel):
    field: str
    message: str


def _validate_number_param(
    p_name: str,
    p_def: dict[str, Any],
    value: Any,
    errors: list[ValidationErrorItem],
) -> None:
    """Validate a ``number`` parameter: numeric type, then optional min/max bounds.

    A non-numeric value reports the type error and skips the bounds checks, so
    a mistyped value never also produces spurious range errors.
    """
    if not isinstance(value, (int, float)):
        errors.append(ValidationErrorItem(field=p_name, message="Expected a numeric value."))
        return
    p_min = p_def.get("minimum")
    p_max = p_def.get("maximum")
    if p_min is not None and value < p_min:
        errors.append(ValidationErrorItem(field=p_name, message=f"Value must be >= {p_min}."))
    if p_max is not None and value > p_max:
        errors.append(ValidationErrorItem(field=p_name, message=f"Value must be <= {p_max}."))


def _validate_select_param(
    p_name: str,
    p_def: dict[str, Any],
    value: Any,
    errors: list[ValidationErrorItem],
) -> None:
    """Validate a ``select`` parameter's value against its declared options.

    An empty/absent ``options`` list means "any value is acceptable" and is
    never an error.
    """
    options = p_def.get("options", [])
    if options and str(value) not in options:
        errors.append(
            ValidationErrorItem(
                field=p_name,
                message=f"Value must be one of: {', '.join(str(o) for o in options)}.",
            )
        )


def _validate_one_param(
    p_name: str,
    p_def: dict[str, Any],
    values: dict[str, Any],
    errors: list[ValidationErrorItem],
) -> None:
    """Validate one declared parameter, appending any errors to ``errors``.

    Required/absent handling short-circuits the remaining checks: a missing
    required value reports "required" and stops; an absent optional value is
    silently skipped. Everything else delegates to the per-type helper for that
    parameter's declared ``type`` (an unknown type validates as acceptable).
    Errors accumulate into the shared list in the order the parameters are
    declared, so callers see a stable ordering.
    """
    p_type = p_def.get("type", "string")
    p_required = p_def.get("required", False)
    value = values.get(p_name)

    if p_required and value is None:
        errors.append(ValidationErrorItem(field=p_name, message="This field is required."))
        return
    if value is None:
        return

    if p_type == "string" and not isinstance(value, str):
        errors.append(ValidationErrorItem(field=p_name, message="Expected a string value."))
    elif p_type == "number":
        _validate_number_param(p_name, p_def, value, errors)
    elif p_type == "boolean" and not isinstance(value, bool):
        errors.append(ValidationErrorItem(field=p_name, message="Expected a boolean value."))
    elif p_type == "select":
        _validate_select_param(p_name, p_def, value, errors)


def validate_parameter_values(
    parameters: Any,
    values: dict[str, Any],
) -> list[ValidationErrorItem]:
    """Pure validation of parameter values against a schema definition.

    Shared by the REST ``/validate`` endpoint, the MCP ``validate_parameter_schema``
    tool and the dispatch gate so the validation rules (types, required, numeric
    bounds, select options) stay in exactly one place and cannot drift.

    ``parameters`` is the schema ``parameters`` field (expected to be a list of dicts);
    any non-list is treated as empty. Only declared parameters are validated, so values
    for unknown keys are silently ignored (the dispatch gate surfaces those separately).
    """
    errors: list[ValidationErrorItem] = []
    params = parameters if isinstance(parameters, list) else []
    param_map = {p.get("name", ""): p for p in params if isinstance(p, dict)}

    for p_name, p_def in param_map.items():
        _validate_one_param(p_name, p_def, values, errors)

    return errors


@dataclass(frozen=True)
class ParameterViolation:
    """One dispatch refusal: the parameter, its declared type and what arrived.

    ``value_class`` is ``type(value).__name__`` (``"str"``, ``"list"``,
    ``"NoneType"``, ...), so a reader can tell a wrong type from a missing value
    without decoding a free-text message.
    """

    parameter: str
    declared_type: str
    value_class: str
    message: str


class ParameterValueValidationError(ValueError):
    """A node's RESOLVED parameter dict is invalid - refused before execution.

    Raised by the dispatch gate. It names every offending parameter with its
    declared type and the class of the value that arrived; it never coerces and
    never continues. Because it is raised before the prompt is rendered, the run
    fails with this typed error instead of dying on a renderer ``TypeError`` or
    being silently skipped with exit code 0.
    """

    def __init__(self, violations: Sequence[ParameterViolation], *, node_id: str | None = None) -> None:
        self.violations: tuple[ParameterViolation, ...] = tuple(violations)
        self.node_id = node_id
        super().__init__(self._render_message())

    def _render_message(self) -> str:
        scope = f"node '{self.node_id}'" if self.node_id else "node"
        details = "; ".join(f"parameter '{violation.parameter}' declared as '{violation.declared_type}' received {violation.value_class} ({violation.message})" for violation in self.violations)
        return f"invalid parameter value(s) at dispatch for {scope}: {details}"


def parameter_violations(parameters: Any, values: dict[str, Any]) -> list[ParameterViolation]:
    """Enrich the validator's verdicts with the declared type and the arrived class.

    The validator reports a field name and a message. The dispatch refusal must
    also say WHAT type the parameter declared and WHAT arrived, so this maps each
    error through the same declaration map the validator iterated.
    """
    params = parameters if isinstance(parameters, list) else []
    declarations = {p.get("name", ""): p for p in params if isinstance(p, dict)}
    violations: list[ParameterViolation] = []
    for error in validate_parameter_values(parameters, values):
        declared = declarations.get(error.field, {})
        raw_declared_type = declared.get("type")
        violations.append(
            ParameterViolation(
                parameter=error.field,
                # Mirror the validator's default: an absent (or null) declared
                # type validates as ``string``, so a required-None refusal on
                # such a parameter reports the type it was judged against.
                declared_type="string" if raw_declared_type is None else str(raw_declared_type),
                value_class=type(values.get(error.field)).__name__,
                message=error.message,
            )
        )
    return violations


def assert_parameter_values_valid(parameters: Any, values: dict[str, Any], *, node_id: str | None = None) -> None:
    """Raise :class:`ParameterValueValidationError` when *values* are invalid.

    The shared refusal point: the dispatch gate calls this, so "invalid" has one
    meaning and one exception type everywhere parameters are enforced.
    """
    violations = parameter_violations(parameters, values)
    if violations:
        raise ParameterValueValidationError(violations, node_id=node_id)


def undeclared_parameter_names(parameters: Any, values: dict[str, Any]) -> list[str]:
    """Keys in *values* that the schema does not declare, sorted for stability.

    These reach the render context but can never be type-checked, so the dispatch
    gate logs them rather than dropping or rejecting them.
    """
    params = parameters if isinstance(parameters, list) else []
    declared = {p.get("name", "") for p in params if isinstance(p, dict)}
    return sorted(key for key in values if key not in declared)


def guard_resolved_parameters(node_def: dict[str, Any], *, node_id: str | None = None) -> None:
    """The dispatch gate: validate a node's resolved parameters before rendering.

    Reads the two keys the snapshot resolver bakes onto the node and does
    nothing when either is absent - a node with no schema binding (a connector,
    manual or composite node, or a snapshot minted before the declarations were
    baked) is not governed here. A wrong-typed or missing required value raises
    :class:`ParameterValueValidationError`; undeclared keys are logged, not
    rejected.
    """
    declarations = node_def.get(PARAMETER_DECLARATIONS_KEY)
    resolved = node_def.get("_resolved_parameters")
    if not isinstance(declarations, list) or not isinstance(resolved, dict):
        return
    resolved_node_id = node_id or node_def.get("id")
    undeclared = undeclared_parameter_names(declarations, resolved)
    if undeclared:
        _log.warning(
            "parameter_undeclared_keys",
            extra={"node_id": resolved_node_id, "undeclared_parameter_keys": undeclared},
        )
    assert_parameter_values_valid(declarations, resolved, node_id=resolved_node_id)
