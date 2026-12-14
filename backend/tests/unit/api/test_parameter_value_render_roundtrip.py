"""Round-trip contract: every value the parameter validator accepts must render.

The parameter validator (``core.parameter_validation.validate_parameter_values``,
re-exported by ``api.routes.parameter_schemas``) is a pure function over a flat
``{name: value}`` dict; it is shared by the REST ``/validate`` endpoint, the MCP
``validate_parameter_schema`` tool and the DISPATCH gate. The renderer consumes
the same values at execution time from three places: the per-node prompt template
(``_render_agent_prompt``), the sandbox prompt and agent command
(``_render_sandbox_prompt_and_command``), and composite parameter injection
(``_inject_parameters``). The two components share no type system, so this module
pins the contract between them - including that the dispatch gate refuses a
rejected value before the renderer sees it.

Established facts (each observed against this tree; the tests below are the
executable statement of them):

* **The validator's accepted type set, per declared ``type``.** ``string`` (and
  a missing ``type``, which defaults to it) accepts ``str`` only, including the
  empty string. ``number`` accepts ``int`` or ``float`` - which includes ``bool``
  (an ``int`` subclass) and ``nan`` - and applies ``minimum``/``maximum`` only
  when declared. ``boolean`` accepts ``bool`` only. ``select`` accepts any value
  whose ``str()`` form is one of the declared ``options``, and accepts *any*
  value when no options are declared. Any other declared type string
  (``integer``, ``object``, ``array``, ...) gets no type check at all.
  ``required`` is decided by ``values.get(name) is None``: absent and explicit
  ``None`` are the same verdict, while ``""``, ``0`` and ``False`` satisfy it.
  Undeclared keys are ignored.
* **The renderers coerce on output, never on input.** The two Jinja paths put
  the native Python value into the template context (so ``{{ parameter.n + 1 }}``
  distinguishes an ``int`` from a ``str``) and stringify it at render, which is
  why ``None`` renders as the text ``None`` and a dict/list renders as its
  Python repr. Composite injection substitutes ``str(value)`` textually.

Properties proven here are 1 (acceptance implies renderability) and 4 (type
fidelity). Properties 2, 3 and 5 belong to the resolution path and are proven
in ``tests/unit/db/test_parameter_resolution_precedence.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from farna.api.routes.parameter_schemas import validate_parameter_values
from farna.core.composite_engine.expander import _inject_parameters
from farna.core.parameter_validation import PARAMETER_DECLARATIONS_KEY, ParameterValueValidationError
from farna.core.pipeline_engine.node_runner import (
    _render_agent_prompt,
    _render_sandbox_prompt_and_command,
)
from farna.db.crud.pipeline_snapshot import _resolve_node_parameters
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.parameter_set import ParameterSet
from farna.util.sandbox_render import TemplateRenderError

_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_SET_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")

#: Every (declared parameter definition, values the validator ACCEPTS) pair the
#: generator draws from. Boundary types and nested structures are deliberate:
#: the nested values are only reachable through a ``select`` with no options or
#: through an unknown declared type, which is exactly how the validator admits
#: a structure into a prompt.
_ACCEPTED_CORPUS: tuple[tuple[dict[str, Any], tuple[Any, ...]], ...] = (
    ({"type": "string"}, ("", "plain", "unicode - ok", "{{ parameter.other }}")),
    ({"type": "number"}, (0, -3, 2.5, 1_000_000, True)),
    ({"type": "boolean"}, (True, False)),
    ({"type": "select", "options": ["alpha", "beta"]}, ("alpha", "beta")),
    ({"type": "select"}, ({"nested": [1, {"deep": None}]}, ["a", 1], 7)),
    ({"type": "integer"}, ({"a": 1}, [1, 2], "any", 3)),
)


def _accepted_pairs() -> Iterator[tuple[str, dict[str, Any], Any]]:
    """Generate ``(case id, parameter definition, accepted value)`` triples."""
    for p_def, values in _ACCEPTED_CORPUS:
        for index, value in enumerate(values):
            yield (f"{p_def.get('type', 'string')}[{index}]", p_def, value)


def _resolved_from_override(p_def: dict[str, Any], value: Any) -> dict[str, Any]:
    """Resolve a single parameter whose value arrives through the override layer.

    Uses the real snapshot resolver, so an accepted value is carried by the same
    code path a run uses rather than being hand-placed in the render context.
    """
    schema = ParameterSchema(id=_SCHEMA_ID, parameters=[{"name": "p", **p_def}])
    return _resolve_node_parameters(schema, {}, {"parameter_overrides": {"p": value}})


def _render_agent(prompt_template: str, resolved: dict[str, Any], declarations: list[dict[str, Any]] | None = None) -> str:
    node_def: dict[str, Any] = {"id": "n1", "_resolved_parameters": resolved}
    if declarations is not None:
        node_def[PARAMETER_DECLARATIONS_KEY] = declarations
    rendered, _mode = _render_agent_prompt(
        state={},
        run_context={},
        raw_input=None,
        prompt_template=prompt_template,
        node_def=node_def,
    )
    return rendered


def _render_sandbox(prompt_template: str, command: str, resolved: dict[str, Any], declarations: list[dict[str, Any]] | None = None) -> tuple[str, str] | dict[str, Any]:
    node_def: dict[str, Any] = {"id": "n1", "_resolved_parameters": resolved}
    if declarations is not None:
        node_def[PARAMETER_DECLARATIONS_KEY] = declarations
    return _render_sandbox_prompt_and_command(
        state={},
        node_def=node_def,
        sandbox_mode="llm",
        agent_command=command,
        agent_prompt_template=prompt_template,
        run_context={},
        raw_input=None,
        run_id="run-1",
        node_id="n1",
    )


# ---------------------------------------------------------------------------
# The accepted type set, pinned explicitly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("p_def", "value", "expected_messages"),
    [
        ({"type": "string"}, 1, ["Expected a string value."]),
        ({"type": "string"}, True, ["Expected a string value."]),
        ({"type": "string"}, "", None),
        ({"type": "number"}, "42", ["Expected a numeric value."]),
        ({"type": "number"}, True, None),
        ({"type": "number"}, float("nan"), None),
        ({"type": "number", "minimum": 3}, 2, ["Value must be >= 3."]),
        ({"type": "number", "maximum": 3}, 4, ["Value must be <= 3."]),
        ({"type": "boolean"}, 1, ["Expected a boolean value."]),
        ({"type": "boolean"}, True, None),
        ({"type": "select", "options": ["1", "2"]}, 1, None),
        ({"type": "select", "options": ["a"]}, "b", ["Value must be one of: a."]),
        ({"type": "select"}, {"any": "structure"}, None),
        ({"type": "integer"}, {"a": 1}, None),
        ({}, 1, ["Expected a string value."]),
    ],
    ids=[
        "string-rejects-int",
        "string-rejects-bool",
        "string-accepts-empty",
        "number-rejects-quoted",
        "number-accepts-bool",
        "number-accepts-nan",
        "number-rejects-below-minimum",
        "number-rejects-above-maximum",
        "boolean-rejects-int",
        "boolean-accepts-true",
        "select-compares-the-string-form",
        "select-rejects-outside-options",
        "select-without-options-accepts-anything",
        "unknown-type-accepts-anything",
        "missing-type-defaults-to-string",
    ],
)
def test_accepted_type_set_per_declared_type(p_def: dict[str, Any], value: Any, expected_messages: list[str] | None) -> None:
    """Pin the exact acceptance verdict for every declared-type branch.

    The expected messages are the validator's own, so a widening or
    narrowing of any branch fails here rather than silently changing which
    values the renderer must tolerate.
    """
    errors = validate_parameter_values([{"name": "p", **p_def}], {"p": value})
    assert [error.message for error in errors] == (expected_messages or [])


@pytest.mark.parametrize(
    ("p_def", "values", "expected_messages"),
    [
        ({"type": "string", "required": True}, {}, ["This field is required."]),
        ({"type": "string", "required": True}, {"p": None}, ["This field is required."]),
        ({"type": "string", "required": True}, {"p": ""}, []),
        ({"type": "number", "required": True}, {"p": 0}, []),
        ({"type": "boolean", "required": True}, {"p": False}, []),
        ({"type": "string", "required": True}, {"other": "ignored"}, ["This field is required."]),
    ],
)
def test_required_is_decided_by_none_not_by_key_presence(p_def: dict[str, Any], values: dict[str, Any], expected_messages: list[str]) -> None:
    """``required`` means "not None": absent and explicit ``None`` are one verdict.

    A falsy-but-present value of the declared type (``""``, ``0``, ``False``)
    satisfies the requirement, which is the opposite of the composite port
    check proven in the resolution module.
    """
    errors = validate_parameter_values([{"name": "p", **p_def}], values)
    assert [error.message for error in errors] == expected_messages


# ---------------------------------------------------------------------------
# Property 1 - acceptance implies renderability
# ---------------------------------------------------------------------------


def test_accepted_value_always_renders_through_every_renderer() -> None:
    """Every accepted (schema, value) pair renders identically in all three paths.

    This is property 1 as a generator over the corpus: the validator admits the
    value, the resolver carries it unchanged, and each renderer emits exactly
    ``str(value)`` once - no raise, no dropped placeholder, no re-render of the
    value's own text. A value that passes the validator but fails here would be
    the accept-but-fail case, so it fails loudly instead.
    """
    cases = list(_accepted_pairs())
    assert cases
    for case_id, p_def, value in cases:
        declaration = {"name": "p", **p_def}
        assert not validate_parameter_values([declaration], {"p": value}), case_id

        resolved = _resolved_from_override(p_def, value)
        assert resolved["p"] == value, case_id

        assert _render_agent("v={{ parameter.p }}", resolved, [declaration]) == f"v={value}", case_id

        sandbox_result = _render_sandbox("v={{ parameter.p }}", "echo {{ parameter.p }}", resolved, [declaration])
        assert isinstance(sandbox_result, tuple), case_id
        rendered_prompt, rendered_command = sandbox_result
        assert rendered_prompt == f"v={value}", case_id
        assert rendered_command == f"echo {value}", case_id

        assert _inject_parameters("v={{parameter.p}}", resolved) == f"v={value}", case_id


# ---------------------------------------------------------------------------
# Property 4 - type fidelity
# ---------------------------------------------------------------------------


def test_resolution_preserves_the_validated_type() -> None:
    """The resolver never coerces: the type the validator judged is the type rendered.

    ``bool`` is asserted by identity of type rather than by equality, because
    ``True == 1`` would hide exactly the int/bool confusion the validator's
    ``number`` branch admits.
    """
    cases = list(_accepted_pairs())
    assert cases
    for case_id, p_def, value in cases:
        resolved = _resolved_from_override(p_def, value)
        assert type(resolved["p"]) is type(value), case_id


@pytest.mark.parametrize(
    ("value", "expected"),
    [(7, "8"), (2.5, "3.5"), (True, "2"), (-3, "-2")],
)
def test_numeric_type_reaches_the_jinja_renderer(value: Any, expected: str) -> None:
    """Arithmetic is the observation that the numeric type survives to render.

    If a quoted number ever reached this template the render would raise
    (``str + int``), and an ``int``/``float``/``bool`` all add rather than
    concatenate - so the rendered sum is proof of the type, not of the value.
    """
    resolved = _resolved_from_override({"type": "number"}, value)
    assert _render_agent("{{ parameter.p + 1 }}", resolved, [{"name": "p", "type": "number"}]) == expected


def test_quoted_number_is_refused_at_dispatch() -> None:
    """The failure half of type fidelity: ``"42"`` for a ``number`` never renders.

    ``"7" + 1`` raises ``TypeError`` rather than producing ``"71"``, because
    Jinja refuses str/int addition; the agent-prompt path lets that propagate as
    the typed ``TemplateRenderError`` (carrying the ``TypeError``) when no
    declaration is supplied to gate it. When the parameter IS declared, the
    dispatch gate validates the resolved dict against the declared type BEFORE
    the template runs, so the typed ``ParameterValueValidationError`` refusal is
    the observable outcome in production and the post-fix anchor for this test.
    """
    with pytest.raises(TemplateRenderError) as raised:
        _render_agent("{{ parameter.p + 1 }}", {"p": "7"})
    assert isinstance(raised.value.cause, TypeError)

    with pytest.raises(ParameterValueValidationError) as excinfo:
        _render_agent("{{ parameter.p + 1 }}", {"p": "7"}, [{"name": "p", "type": "number"}])
    assert [violation.parameter for violation in excinfo.value.violations] == ["p"]


# ---------------------------------------------------------------------------
# The contract gap, now closed: dispatch refuses what the validator rejects
# ---------------------------------------------------------------------------


def test_a_rejected_value_is_refused_at_dispatch_from_every_layer() -> None:
    """Validator-rejects-and-executes is closed: every supply layer is refused.

    The validator refuses a quoted number for a ``number`` parameter. All three
    supply layers (schema default, parameter-set value, node override) still
    resolve that quoted value into the node's merged dict - precedence and
    resolution are unchanged - but the dispatch gate now rejects it before the
    prompt is rendered, with the typed error naming the parameter, its declared
    type and the class of the value that arrived. Both the agent path and the
    sandbox path raise, so the sandbox "skipped, exit 0" escape no longer exists.

    Prove-the-fix: with the ``guard_resolved_parameters`` call removed from
    either renderer this test fails - the agent renderer would return the
    concatenated text and the sandbox renderer would return ``{"status":
    "skipped"}`` instead of raising.
    """
    quoted = "42"
    number_declaration = {"name": "p", "type": "number"}
    assert validate_parameter_values([number_declaration], {"p": quoted})

    defaulted = ParameterSchema(id=_SCHEMA_ID, parameters=[{"name": "p", "type": "number", "default": quoted}])
    bare = ParameterSchema(id=_SCHEMA_ID, parameters=[{"name": "p", "type": "number"}])
    parameter_set = ParameterSet(id=_SET_ID, values={"p": quoted})
    set_bound = {"parameter_set_id": str(_SET_ID)}

    with pytest.raises(TemplateRenderError) as raised:
        _render_agent("{{ parameter.p + 1 }}", {"p": quoted})
    assert isinstance(raised.value.cause, TypeError)

    resolved_by_layer = {
        "default": _resolve_node_parameters(defaulted, {}, {}),
        "set": _resolve_node_parameters(bare, {_SET_ID: parameter_set}, set_bound),
        "override": _resolve_node_parameters(bare, {}, {"parameter_overrides": {"p": quoted}}),
    }

    for layer, resolved in resolved_by_layer.items():
        # Resolution is unchanged: the value the validator rejected still
        # reaches the node's resolved dict from every layer.
        assert resolved["p"] == quoted, layer

        with pytest.raises(ParameterValueValidationError) as agent_exc:
            _render_agent("{{ parameter.p + 1 }}", resolved, [number_declaration])
        violation = agent_exc.value.violations[0]
        assert (violation.parameter, violation.declared_type, violation.value_class) == ("p", "number", "str"), layer

        with pytest.raises(ParameterValueValidationError) as sandbox_exc:
            _render_sandbox("{{ parameter.p + 1 }}", "echo hi", resolved, [number_declaration])
        assert sandbox_exc.value.violations[0].parameter == "p", layer
