"""Parameter resolution precedence, required-ness and explicit absence.

The rendered parameters a node executes with are produced by
``db.crud.pipeline_snapshot._resolve_node_parameters`` at snapshot mint, not by
the validator. This module pins the precedence that resolver implements, the
"required" contract at each layer, and how an absent optional value reaches the
renderer - properties 2, 3 and 5 of the round-trip contract. Properties 1 and 4
(the validator's accepted set and type fidelity) live in
``tests/unit/api/test_parameter_value_render_roundtrip.py``.

Established facts:

* **Precedence.** Every parameter declared by the referenced ``ParameterSchema``
  is seeded with its ``default`` (``None`` when the definition declares none),
  then the bound ``ParameterSet.values`` are merged, then
  ``node.parameter_overrides``. Later layers win; a parameter no layer supplies
  is present in the resolved dict with the value ``None``. No layer is coerced
  and no layer is validated.
* **The validator has no precedence to check.** It is handed a flat dict and is
  reached only through the REST validate endpoint and the MCP validate tool, so
  the required-ness it enforces never gates a run.
* **The composite path resolves differently.** A composite node's
  ``composite_parameter_values`` are used directly - no schema defaults, no set,
  no override layer - and ``graph_validator`` treats a required port as
  satisfied when the key is merely *present*, even when its value is ``None``.
"""

from __future__ import annotations

import random
import uuid
from typing import Any
from unittest.mock import MagicMock

from farna.api.routes.parameter_schemas import validate_parameter_values
from farna.core.composite_engine.expander import _inject_parameters
from farna.core.graph_validator import ValidationResult, _check_composite_node
from farna.core.pipeline_engine.node_runner import _render_agent_prompt, _render_sandbox_prompt_and_command
from farna.db.crud.pipeline_snapshot import _resolve_node_parameters
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.parameter_set import ParameterSet

_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_SET_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_COMPOSITE_REF = uuid.UUID("00000000-0000-0000-0000-0000000000cc")

#: Deterministic seed for the layer matrix: the same cells on every run, so a
#: precedence change cannot pass by landing on an untested combination.
_MATRIX_SEED = 3251
_LAYER_VALUE = {"default": 10, "set": 20, "override": 30}
_PRECEDENCE = ("default", "set", "override")


def _schema(parameters: list[dict[str, Any]]) -> ParameterSchema:
    return ParameterSchema(id=_SCHEMA_ID, parameters=parameters)


def _render_agent(prompt_template: str, resolved: dict[str, Any]) -> str:
    rendered, _mode = _render_agent_prompt(
        state={},
        run_context={},
        raw_input=None,
        prompt_template=prompt_template,
        node_def={"id": "n1", "_resolved_parameters": resolved},
    )
    return rendered


def _render_sandbox(prompt_template: str, resolved: dict[str, Any]) -> tuple[str, str] | dict[str, Any]:
    return _render_sandbox_prompt_and_command(
        state={},
        node_def={"id": "n1", "_resolved_parameters": resolved},
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template=prompt_template,
        run_context={},
        raw_input=None,
        run_id="run-1",
        node_id="n1",
    )


def _composite_template(*ports: dict[str, Any]) -> MagicMock:
    template = MagicMock()
    template.id = _COMPOSITE_REF
    template.parameter_ports_json = list(ports)
    template.sub_pipeline_graph_json = {"nodes": [{"id": "sub"}], "edges": []}
    return template


def _composite_issues(node: dict[str, Any]) -> list[str]:
    result = ValidationResult()
    validator = MagicMock()
    _check_composite_node(node, {"comp": _COMPOSITE_REF}, {_COMPOSITE_REF: _composite_template({"name": "must", "required": True})}, validator, result)
    return [issue.code for issue in result.issues]


# ---------------------------------------------------------------------------
# Property 3 - merge order
# ---------------------------------------------------------------------------


def test_precedence_matrix_resolves_each_parameter_by_its_deepest_layer() -> None:
    """A seeded matrix over every default/set/override combination.

    Each parameter's expected value is derived from the layers that supplied
    it alone (the deepest present layer, ``None`` when none), never by
    re-running a merge, so the assertion stays an independent statement of the
    declared precedence rather than a tautology over the same algorithm.
    """
    rng = random.Random(_MATRIX_SEED)
    names = [f"p{index}" for index in range(6)]
    for _cell in range(25):
        defaults: dict[str, Any] = {}
        set_values: dict[str, Any] = {}
        overrides: dict[str, Any] = {}
        expected: dict[str, Any] = {}
        targets = {"default": defaults, "set": set_values, "override": overrides}
        for name in names:
            supplied = [layer for layer in _PRECEDENCE if rng.random() < 0.6]
            for layer in supplied:
                targets[layer][name] = _LAYER_VALUE[layer]
            expected[name] = _LAYER_VALUE[supplied[-1]] if supplied else None

        parameters = [{"name": name, "type": "number", "default": defaults.get(name)} for name in names]
        node = {"parameter_set_id": str(_SET_ID), "parameter_overrides": overrides}
        resolved = _resolve_node_parameters(_schema(parameters), {_SET_ID: ParameterSet(id=_SET_ID, values=set_values)}, node)
        assert resolved == expected


def test_override_beats_set_which_beats_the_declared_default() -> None:
    """The tie-break when all three layers carry the same parameter."""
    parameters = [{"name": "p", "type": "number", "default": 1}]
    parameter_set = ParameterSet(id=_SET_ID, values={"p": 2})
    node = {"parameter_set_id": str(_SET_ID), "parameter_overrides": {"p": 3}}
    assert _resolve_node_parameters(_schema(parameters), {_SET_ID: parameter_set}, node) == {"p": 3}


def test_set_value_beats_the_declared_default() -> None:
    """With no override, the set layer still wins over the schema default."""
    parameters = [{"name": "p", "type": "number", "default": 1}]
    parameter_set = ParameterSet(id=_SET_ID, values={"p": 2})
    assert _resolve_node_parameters(_schema(parameters), {_SET_ID: parameter_set}, {"parameter_set_id": str(_SET_ID)}) == {"p": 2}


# ---------------------------------------------------------------------------
# Property 2 - required means present (and what "present" actually means)
# ---------------------------------------------------------------------------


def test_every_declared_parameter_is_present_even_when_no_layer_supplies_it() -> None:
    """Required and optional parameters alike are present, with ``None``.

    The render context therefore never sees an undefined name: the renderer
    emits the text ``None`` instead (property 5, below). The validator still
    reports the required one missing for that same dict, which is the proof it
    is not consulted before execution.
    """
    parameters = [{"name": "must", "type": "string", "required": True}, {"name": "may", "type": "string"}]
    resolved = _resolve_node_parameters(_schema(parameters), {}, {})
    assert resolved == {"must": None, "may": None}
    assert _render_agent("v={{ parameter.must }}", resolved) == "v=None"

    errors = validate_parameter_values(parameters, resolved)
    assert [error.field for error in errors] == ["must"]


def test_undeclared_layer_keys_reach_the_render_context_unvalidated() -> None:
    """A set or override key with no schema declaration survives resolution.

    It is renderable (``{{ parameter.extra }}`` resolves) yet invisible to the
    validator, which only iterates declared names - so its value's type is
    never checked on any path.
    """
    parameters = [{"name": "declared", "type": "string"}]
    parameter_set = ParameterSet(id=_SET_ID, values={"declared": "x", "extra": [1, 2]})
    node = {"parameter_set_id": str(_SET_ID), "parameter_overrides": {"also_extra": {"k": 1}}}
    resolved = _resolve_node_parameters(_schema(parameters), {_SET_ID: parameter_set}, node)
    assert resolved == {"declared": "x", "extra": [1, 2], "also_extra": {"k": 1}}
    assert _render_agent("v={{ parameter.extra }}", resolved) == "v=[1, 2]"
    assert not validate_parameter_values(parameters, resolved)


def test_composite_required_port_is_satisfied_by_a_present_key_even_when_none() -> None:
    """The composite layer's "required" is key presence, not non-None-ness.

    This is the opposite of the validator's verdict for the same shape, so a
    composite node passes graph validation and then injects the text ``None``.
    """
    node = {"id": "comp", "composite_ref": str(_COMPOSITE_REF), "composite_parameter_values": {"must": None}}
    assert not _composite_issues(node)


def test_composite_required_port_absent_is_flagged() -> None:
    """The negative control: an absent key is still rejected at validation."""
    node = {"id": "comp", "composite_ref": str(_COMPOSITE_REF), "composite_parameter_values": {"other": "x"}}
    assert _composite_issues(node) == ["COMPOSITE_MISSING_PARAMETER"]


# ---------------------------------------------------------------------------
# Property 5 - absence is explicit (what an absent optional value renders as)
# ---------------------------------------------------------------------------


def test_absent_optional_parameter_renders_as_none_text_not_as_empty() -> None:
    """An unset optional parameter reaches both prompts as the literal ``None``.

    ``None`` and ``""`` are different values (the validator even accepts ``""``
    for the same declaration), so an absent optional parameter is not
    indistinguishable from an explicitly empty one in the rendered prompt: the
    model is handed the word ``None``.
    """
    absent = _resolve_node_parameters(_schema([{"name": "opt", "type": "string"}]), {}, {})
    assert _render_agent("v=[{{ parameter.opt }}]", absent) == "v=[None]"
    explicit_empty = {"opt": ""}
    assert _render_agent("v=[{{ parameter.opt }}]", explicit_empty) == "v=[]"

    sandbox_result = _render_sandbox("v=[{{ parameter.opt }}]", absent)
    assert isinstance(sandbox_result, tuple)
    assert sandbox_result[0] == "v=[None]"


def test_composite_renderer_leaves_an_absent_placeholder_in_the_prompt() -> None:
    """The composite path's third absence behaviour: the placeholder survives.

    Unlike the Jinja paths it has no ``None`` to print - a name that is not in
    the mapping is left verbatim and logged, so the sub-prompt carries template
    syntax rather than a value.
    """
    assert _inject_parameters("v={{parameter.gone}}", {"other": 1}) == "v={{parameter.gone}}"


def test_composite_renderer_only_matches_the_unspaced_placeholder_form() -> None:
    """The composite substitution is a regex, not Jinja: spaces defeat it.

    ``{{ parameter.p }}`` (the Jinja spelling used everywhere else) is left
    untouched by composite injection, so the same placeholder text renders in
    one path and leaks in the other.
    """
    assert _inject_parameters("a={{parameter.p}} b={{ parameter.p }}", {"p": 1}) == "a=1 b={{ parameter.p }}"
