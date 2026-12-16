"""Dispatch-time validation of a node's RESOLVED parameter dict.

The validator (``core.parameter_validation.validate_parameter_values``) was
advisory before this change: parameter-set creation, snapshot mint and dispatch
never called it, so a value the validator rejected could reach the renderer and
either kill the node (agent path, ``TypeError``) or silently skip it (sandbox
path, exit code 0). This module pins the fix on the execution path:

* the snapshot resolver bakes the DECLARED definitions next to the resolved
  values (the only place both the schema and the merge result are in hand);
* the dispatch gate validates that merge RESULT before the prompt is rendered,
  and refuses with a typed error naming the parameter, its declared type and the
  class of the value that arrived;
* nothing is coerced, precedence is unchanged, undeclared keys are kept (and
  surfaced) rather than silently untyped, and the validator's ``required`` rule
  governs execution.

Prove-the-fix anchors: the renderer tests below fail if ``guard_resolved_parameters``
is removed from ``_render_agent_prompt`` / ``_render_sandbox_prompt_and_command``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest

from farna.core.parameter_validation import (
    PARAMETER_DECLARATIONS_KEY,
    ParameterValueValidationError,
    assert_parameter_values_valid,
    guard_resolved_parameters,
    undeclared_parameter_names,
)
from farna.core.pipeline_engine.node_runner import (
    _render_agent_prompt,
    _render_sandbox_prompt_and_command,
)
from farna.db.crud.pipeline_snapshot import _resolve_node_parameters, _resolve_parameter_bindings
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.parameter_set import ParameterSet

_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-00000000ded1")
_SET_ID = uuid.UUID("00000000-0000-0000-0000-00000000ded2")


def _render_agent(prompt: str, resolved: dict[str, Any], declarations: list[dict[str, Any]]) -> str:
    rendered, _mode = _render_agent_prompt(
        state={},
        run_context={},
        raw_input=None,
        prompt_template=prompt,
        node_def={"id": "n1", "_resolved_parameters": resolved, PARAMETER_DECLARATIONS_KEY: declarations},
    )
    return rendered


def _render_sandbox(prompt: str, resolved: dict[str, Any], declarations: list[dict[str, Any]]) -> tuple[str, str] | dict[str, Any]:
    return _render_sandbox_prompt_and_command(
        state={},
        node_def={"id": "n1", "_resolved_parameters": resolved, PARAMETER_DECLARATIONS_KEY: declarations},
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template=prompt,
        run_context={},
        raw_input=None,
        run_id="run-1",
        node_id="n1",
    )


# ---------------------------------------------------------------------------
# The typed refusal names the parameter, its declared type, and the value class
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declaration", "value", "expected_parameter", "expected_type", "expected_class"),
    [
        ({"name": "p", "type": "number"}, "42", "p", "number", "str"),
        ({"name": "p", "type": "string"}, 42, "p", "string", "int"),
        ({"name": "p", "type": "boolean"}, 1, "p", "boolean", "int"),
        ({"name": "p", "type": "select", "options": ["a", "b"]}, "c", "p", "select", "str"),
        ({"name": "p", "type": "number", "minimum": 3}, 2, "p", "number", "int"),
        ({"name": "p", "type": "number", "maximum": 3}, 4, "p", "number", "int"),
        ({"name": "p", "type": "string", "required": True}, None, "p", "string", "NoneType"),
        ({"name": "p", "required": True}, None, "p", "string", "NoneType"),
    ],
    ids=[
        "number-rejects-quoted",
        "string-rejects-int",
        "boolean-rejects-int",
        "select-outside-options",
        "number-below-minimum",
        "number-above-maximum",
        "required-resolving-to-none",
        "required-none-missing-type-defaults-to-string",
    ],
)
def test_refusal_names_parameter_declared_type_and_value_class(
    declaration: dict[str, Any],
    value: Any,
    expected_parameter: str,
    expected_type: str,
    expected_class: str,
) -> None:
    """Every rejection class carries the three facts a reader needs, not free text."""
    with pytest.raises(ParameterValueValidationError) as excinfo:
        assert_parameter_values_valid([declaration], {declaration["name"]: value})

    violation = excinfo.value.violations[0]
    assert (violation.parameter, violation.declared_type, violation.value_class) == (
        expected_parameter,
        expected_type,
        expected_class,
    )
    # The rendered message repeats the same three facts, so a run log or API
    # detail reads on its own.
    message = str(excinfo.value)
    assert f"'{expected_parameter}'" in message
    assert f"'{expected_type}'" in message
    assert expected_class in message


def test_every_offending_parameter_is_reported_together() -> None:
    """One refusal names ALL violations, not the first - no fix-one-retry loop."""
    declarations = [{"name": "bad_num", "type": "number"}, {"name": "bad_bool", "type": "boolean"}]
    with pytest.raises(ParameterValueValidationError) as excinfo:
        assert_parameter_values_valid(declarations, {"bad_num": "1", "bad_bool": "yes"})
    assert [violation.parameter for violation in excinfo.value.violations] == ["bad_num", "bad_bool"]
    assert excinfo.value.node_id is None


# ---------------------------------------------------------------------------
# Never coerce, and precedence unchanged
# ---------------------------------------------------------------------------


def test_a_refused_value_is_never_coerced() -> None:
    """The refused value keeps its original class; the resolved dict is untouched.

    Coercion would silently change what the author meant - ``"42"`` is not the
    number ``42`` - so the gate refuses and leaves the resolved value exactly as
    the resolver produced it.
    """
    schema = ParameterSchema(id=_SCHEMA_ID, parameters=[{"name": "p", "type": "number"}])
    resolved = _resolve_node_parameters(schema, {}, {"parameter_overrides": {"p": "42"}})
    assert resolved == {"p": "42"}

    with pytest.raises(ParameterValueValidationError):
        assert_parameter_values_valid(schema.parameters, resolved)

    assert resolved == {"p": "42"}
    assert type(resolved["p"]) is str


def test_override_layer_is_the_one_validated() -> None:
    """The merge RESULT is validated, so an override that fixes a bad set runs.

    Precedence is default -> set -> override; validating the result (not each
    layer) means the deepest layer decides both the value and its validity.
    """
    schema = ParameterSchema(id=_SCHEMA_ID, parameters=[{"name": "p", "type": "number", "default": "bad"}])
    parameter_set = ParameterSet(id=_SET_ID, values={"p": "still-bad"})
    node = {"parameter_set_id": str(_SET_ID), "parameter_overrides": {"p": 7}}
    resolved = _resolve_node_parameters(schema, {_SET_ID: parameter_set}, node)
    assert resolved == {"p": 7}

    # No refusal: the override layer supplied a valid value.
    assert_parameter_values_valid(schema.parameters, resolved)


# ---------------------------------------------------------------------------
# Required resolving to None fails BEFORE execution
# ---------------------------------------------------------------------------


def test_required_resolving_to_none_fails_before_rendering_a_prompt() -> None:
    """A required parameter with no value is refused, never rendered as ``None``.

    The validator treats an explicit ``None`` as missing (``required`` means
    "not None"), and the dispatch gate makes that verdict load-bearing: the node
    fails with the typed error instead of handing the model the literal word
    ``None``. Both execution paths are exercised, so neither the agent render nor
    the sandbox "skipped, exit 0" escape can swallow it.
    """
    declaration = {"name": "must", "type": "string", "required": True}
    resolved = {"must": None}

    with pytest.raises(ParameterValueValidationError) as agent_exc:
        _render_agent("v={{ parameter.must }}", resolved, [declaration])
    assert agent_exc.value.violations[0].value_class == "NoneType"
    assert "required" in agent_exc.value.violations[0].message

    with pytest.raises(ParameterValueValidationError):
        _render_sandbox("v={{ parameter.must }}", resolved, [declaration])


# ---------------------------------------------------------------------------
# Every accepted value still runs (including the boundaries)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declaration", "value"),
    [
        ({"name": "p", "type": "string"}, ""),
        ({"name": "p", "type": "string"}, "plain"),
        ({"name": "p", "type": "number"}, 0),
        ({"name": "p", "type": "number"}, 2.5),
        ({"name": "p", "type": "number"}, True),
        ({"name": "p", "type": "number", "minimum": 3}, 3),
        ({"name": "p", "type": "number", "maximum": 3}, 3),
        ({"name": "p", "type": "boolean"}, False),
        ({"name": "p", "type": "select", "options": ["a", "b"]}, "b"),
        ({"name": "p", "type": "select"}, {"any": "structure"}),
        ({"name": "p", "type": "integer"}, [1, 2]),
        ({"name": "p", "type": "boolean", "required": True}, False),
    ],
    ids=[
        "string-empty",
        "string-plain",
        "number-zero",
        "number-float",
        "number-bool",
        "number-at-minimum",
        "number-at-maximum",
        "boolean-false",
        "select-in-options",
        "select-no-options",
        "unknown-type",
        "required-falsy-is-present",
    ],
)
def test_every_accepted_value_passes_the_gate_and_renders(declaration: dict[str, Any], value: Any) -> None:
    """Acceptance implies execution: the gate refuses only what the validator rejects."""
    assert_parameter_values_valid([declaration], {"p": value})
    assert _render_agent("v={{ parameter.p }}", {"p": value}, [declaration]) == f"v={value}"


# ---------------------------------------------------------------------------
# Undeclared keys: kept, and surfaced (never silently untyped)
# ---------------------------------------------------------------------------


def test_undeclared_keys_are_kept_and_logged_not_rejected(caplog: pytest.LogCaptureFixture) -> None:
    """An undeclared key still reaches the render context, but is announced.

    Dropping it would break existing pipelines that reference it; rejecting it
    would be a wider blast radius than this fix. Keeping it SILENTLY is the one
    option ruled out - the key can never be type-checked, so it is logged once
    per node with the offending key names, and the value still renders.
    """
    declarations = [{"name": "declared", "type": "string"}]
    resolved = {"declared": "x", "extra": [1, 2]}

    assert undeclared_parameter_names(declarations, resolved) == ["extra"]

    with caplog.at_level(logging.WARNING, logger="farna.core.parameter_validation"):
        rendered = _render_agent("v={{ parameter.extra }}", resolved, declarations)

    assert rendered == "v=[1, 2]"
    undeclared_records = [record for record in caplog.records if record.message == "parameter_undeclared_keys"]
    assert len(undeclared_records) == 1
    assert undeclared_records[0].undeclared_parameter_keys == ["extra"]
    assert undeclared_records[0].node_id == "n1"


def test_declared_only_dict_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """The negative control: a fully declared dict announces nothing."""
    with caplog.at_level(logging.WARNING, logger="farna.core.parameter_validation"):
        guard_resolved_parameters({"id": "n1", "_resolved_parameters": {"p": "x"}, PARAMETER_DECLARATIONS_KEY: [{"name": "p", "type": "string"}]})
    assert not [record for record in caplog.records if record.message == "parameter_undeclared_keys"]


# ---------------------------------------------------------------------------
# The gate is inert when the declarations were never baked
# ---------------------------------------------------------------------------


def test_gate_is_inert_without_baked_declarations() -> None:
    """A node with no baked declarations is not governed (snapshot predating the fix).

    Every run mints a fresh snapshot, so from the first run after deployment the
    declarations are present; an older snapshot keeps the pre-fix behaviour
    rather than failing on a key it never carried.
    """
    guard_resolved_parameters({"id": "n1", "_resolved_parameters": {"p": "42"}})
    # And the renderer still renders it, because no gate fired.
    rendered, _mode = _render_agent_prompt(
        state={},
        run_context={},
        raw_input=None,
        prompt_template="v={{ parameter.p }}",
        node_def={"id": "n1", "_resolved_parameters": {"p": "42"}},
    )
    assert rendered == "v=42"


def test_gate_is_inert_when_declarations_or_values_are_the_wrong_shape(caplog: pytest.LogCaptureFixture) -> None:
    """Defensive: a non-list declaration or non-dict resolved value is skipped."""
    with caplog.at_level(logging.WARNING, logger="farna.core.parameter_validation"):
        guard_resolved_parameters({"id": "n1", "_resolved_parameters": {"p": "42"}, PARAMETER_DECLARATIONS_KEY: "not-a-list"})
        guard_resolved_parameters({"id": "n1", "_resolved_parameters": ["not", "a", "dict"], PARAMETER_DECLARATIONS_KEY: [{"name": "p", "type": "number"}]})
    # Neither call raises, and neither announces undeclared keys: the malformed
    # shape bails out before the undeclared-key warning or the type check runs.
    assert not [record for record in caplog.records if record.message == "parameter_undeclared_keys"]


# ---------------------------------------------------------------------------
# Snapshot mint bakes the declarations next to the resolved values
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _FakeSchemaSession:
    """Minimal session double: the one schema lookup the resolver makes."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _statement: Any) -> _FakeResult:
        return _FakeResult(self._rows)


async def test_snapshot_resolver_bakes_declarations_next_to_resolved_values() -> None:
    """Mint writes BOTH keys the dispatch gate reads, on the same node.

    Prove-the-wiring: this is the only place the schema declarations and the
    merge result are available together. The node key asserted here is the
    literal the DB layer writes; comparing it to ``PARAMETER_DECLARATIONS_KEY``
    is what keeps the two spellings from drifting.
    """
    parameters = [{"name": "p", "type": "number", "default": 5}]
    schema = ParameterSchema(id=_SCHEMA_ID, parameters=parameters)
    node: dict[str, Any] = {"id": "n1", "parameter_schema_id": str(_SCHEMA_ID)}
    session = _FakeSchemaSession([schema])

    bindings = await _resolve_parameter_bindings(session, [node], {_SCHEMA_ID})

    assert node[PARAMETER_DECLARATIONS_KEY] == parameters
    assert node["_resolved_parameters"] == {"p": 5}
    assert bindings["n1"]["resolved_values"] == {"p": 5}

    # The baked pair is exactly what the gate consumes, so mint -> dispatch is a
    # single hand-off rather than two independent lookups.
    guard_resolved_parameters(node)
