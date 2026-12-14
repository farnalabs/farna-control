"""FAR-3275: render failures are uniformly typed and rendered output is bounded.

FAR-3250 pinned the template-rendering invariants and recorded two robustness
gaps. First, a pathological template raised a plain Python error rather than a
Jinja one - ``RecursionError`` for deeply nested expressions, a builtins
``SyntaxError`` and an ``IndentationError`` for deeply nested blocks - so a
caller catching ``jinja2.TemplateSyntaxError`` missed all three. Second, nothing
bounded how much a template could expand, so a runaway render consumed the node
slot until the timeout fired.

This module pins the fix at every production render entry point and on the shared
helper that backs them: one ``TemplateRenderError`` for every failure class, with
the originating error preserved on ``cause``, and a rendered-output cap that
fires as ``RenderedOutputTooLargeError`` naming the byte limit. The documented
skip / verbatim contracts the pipeline paths already relied on are pinned too, so
the typed boundary provably preserves them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest

from farna.connectors.rest import RestConnector
from farna.core.bundled_runner import runner_dispatch as rd
from farna.core.pipeline_engine import node_runner as nr
from farna.core.pipeline_engine.sandbox_mode import validate_sandbox_agent_command_jinja
from farna.util.sandbox_render import (
    MAX_RENDERED_OUTPUT_BYTES,
    RenderedOutputTooLargeError,
    TemplateRenderError,
    render_template,
    sandbox_environment,
)

# Depth 200 of expression parentheses is the regime FAR-3250 pinned as
# ``RecursionError``; it is raised while Jinja compiles the generated Python.
_DEEP_EXPRESSION = "{{ " + "(" * 200 + "1" + ")" * 200 + " }}"


def _deep_blocks(depth: int) -> str:
    """Nested ``{% for %}`` blocks; Jinja's generated Python is invalid past ~22."""
    return "".join("{% for a" + str(index) + " in [1] %}" for index in range(depth)) + "z" + "{% endfor %}" * depth


# At 24 blocks CPython rejects the generated code with a plain SyntaxError
# ("too many statically nested blocks"); at 100 it rejects it with
# IndentationError ("too many levels of indentation"). Distinct classes, both
# pinned below.
_BLOCKS_SYNTAX_ERROR = _deep_blocks(24)
_BLOCKS_INDENTATION_ERROR = _deep_blocks(100)


def _rest_connector() -> RestConnector:
    """A REST connector with no transport: only the render path is exercised."""
    return RestConnector({"base_url": "https://api.example.com"}, {"auth_mode": "bearer", "token": "t"})


def _render_agent_prompt(source: str) -> object:
    return nr._render_agent_prompt(state={}, run_context={}, raw_input={}, prompt_template=source, node_def={})


def _render_sandbox_prompt(source: str) -> object:
    return nr._render_sandbox_prompt_and_command(
        state={},
        node_def={"id": "n1"},
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template=source,
        run_context={},
        raw_input={},
        run_id="run-1",
        node_id="n1",
    )


def _render_bundled_runner_prompt(source: str) -> object:
    return rd._render_agent_template(
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template=source,
        state={},
        scoped_run_context={},
        raw_input=None,
        run_id="run-1",
        node_id="n1",
    )


def _render_rest(source: str) -> object:
    return _rest_connector()._render(source, {})


def _render_sandbox_command(command: str) -> object:
    return nr._render_sandbox_prompt_and_command(
        state={},
        node_def={"id": "n1"},
        sandbox_mode="llm",
        agent_command=command,
        agent_prompt_template="hello",
        run_context={},
        raw_input={},
        run_id="run-1",
        node_id="n1",
    )


def _render_bundled_runner_command(command: str) -> object:
    return rd._render_agent_template(
        sandbox_mode="llm",
        agent_command=command,
        agent_prompt_template="hello",
        state={},
        scoped_run_context={},
        raw_input=None,
        run_id="run-1",
        node_id="n1",
    )


_ENTRY_POINTS: tuple[Callable[[str], object], ...] = (
    _render_agent_prompt,
    _render_sandbox_prompt,
    _render_bundled_runner_prompt,
    _render_rest,
)


# ---------------------------------------------------------------------------
# Finding 1: every failure class surfaces as the one typed error
# ---------------------------------------------------------------------------


def test_deep_expression_nesting_raises_the_typed_error() -> None:
    """``RecursionError`` at compile time becomes ``TemplateRenderError``."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_agent_prompt(_DEEP_EXPRESSION)
    assert isinstance(raised.value.cause, RecursionError)


def test_deep_block_nesting_raises_the_typed_error_for_the_builtin_syntax_error() -> None:
    """The builtins ``SyntaxError`` from 24 nested blocks becomes ``TemplateRenderError``."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_agent_prompt(_BLOCKS_SYNTAX_ERROR)
    cause = raised.value.cause
    assert isinstance(cause, SyntaxError)
    assert not isinstance(cause, IndentationError)


def test_deep_block_nesting_raises_the_typed_error_for_the_indentation_error() -> None:
    """The ``IndentationError`` from 100 nested blocks becomes ``TemplateRenderError``."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_agent_prompt(_BLOCKS_INDENTATION_ERROR)
    assert isinstance(raised.value.cause, IndentationError)


def test_shared_environment_render_is_typed() -> None:
    """The shared helper itself wraps the failure, not only the entry points."""
    with pytest.raises(TemplateRenderError) as raised:
        render_template(sandbox_environment(), _DEEP_EXPRESSION, context={}, label="test template")
    assert isinstance(raised.value.cause, RecursionError)


@pytest.mark.parametrize("entry_point", _ENTRY_POINTS, ids=lambda point: point.__name__)
def test_every_entry_point_raises_the_same_typed_error(entry_point: Callable[[str], object]) -> None:
    """One failure class is catchable as one type at every production entry point."""
    with pytest.raises(TemplateRenderError) as raised:
        entry_point(_DEEP_EXPRESSION)
    assert isinstance(raised.value.cause, RecursionError)


def test_save_time_validator_reports_a_pathological_command_instead_of_raising() -> None:
    """The save-time gate turns a pathological template into a config error message."""
    message = validate_sandbox_agent_command_jinja({"id": "n1", "mode": "llm", "agent_commands": [_DEEP_EXPRESSION]})
    assert message is not None
    assert "not valid Jinja2" in message


# ---------------------------------------------------------------------------
# The typed boundary preserves the documented skip / verbatim contracts
# ---------------------------------------------------------------------------


def test_sandbox_prompt_expression_type_error_is_skipped() -> None:
    """A TypeError in a prompt expression keeps the documented explicit skip."""
    result = _render_sandbox_prompt("{{ 1 + 'a' }}")
    assert isinstance(result, dict)
    assert result["status"] == "skipped"
    assert "missing input fields" in result["summary"]


def test_sandbox_command_expression_type_error_is_skipped() -> None:
    """A TypeError in the command template keeps the documented explicit skip."""
    result = _render_sandbox_command("{{ 1 + 'a' }}")
    assert isinstance(result, dict)
    assert result["status"] == "skipped"
    assert "missing input fields" in result["summary"]


def test_sandbox_command_pathological_template_is_a_hard_failure() -> None:
    """A pathological command template is never skipped or run verbatim."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_sandbox_command(_DEEP_EXPRESSION)
    assert isinstance(raised.value.cause, RecursionError)


def test_bundled_runner_command_undefined_reference_is_skipped() -> None:
    """A missing command reference keeps the documented explicit skip."""
    result = _render_bundled_runner_command("{{ missing.field }}")
    assert isinstance(result, dict)
    assert result["status"] == "skipped"


def test_bundled_runner_command_expression_type_error_falls_back_verbatim() -> None:
    """A legacy command that fails to render runs verbatim, as before the guard."""
    command = "opencode --model {{ 1 + 'a' }} --auto"
    result = _render_bundled_runner_command(command)
    assert isinstance(result, tuple)
    assert result[1] == command


def test_bundled_runner_command_pathological_template_is_a_hard_failure() -> None:
    """A pathological command template is never run verbatim."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_bundled_runner_command(_DEEP_EXPRESSION)
    assert isinstance(raised.value.cause, RecursionError)


def test_rest_render_expression_type_error_is_the_typed_error() -> None:
    """The connector's old broad ``except Exception`` contract now names one type."""
    with pytest.raises(TemplateRenderError) as raised:
        _render_rest("{{ 1 + 'a' }}")
    assert isinstance(raised.value.cause, TypeError)


def test_runtime_error_in_a_template_is_the_typed_error_with_cause() -> None:
    """A runtime error (``ZeroDivisionError``) is wrapped with its cause preserved."""
    with pytest.raises(TemplateRenderError) as raised:
        render_template(sandbox_environment(), "{{ 1/0 }}", context={}, label="test template")
    assert isinstance(raised.value.cause, ZeroDivisionError)


def test_rest_render_runtime_error_keeps_the_connector_valueerror_contract() -> None:
    """A runtime error at the connector surfaces as TemplateRenderError (a ValueError).

    The old broad ``except Exception`` converted every render failure - including
    ``{{ 1/0 }}``'s ``ZeroDivisionError`` - into a ``ValueError``. The typed
    boundary must preserve that, so ``health_check``'s
    ``except (ValueError, httpx.HTTPError)`` still degrades to a not-ok result
    rather than crashing.
    """
    with pytest.raises(TemplateRenderError) as raised:
        _render_rest("{{ 1/0 }}")
    assert isinstance(raised.value, ValueError)
    assert isinstance(raised.value.cause, ZeroDivisionError)


@pytest.mark.parametrize("entry_point", _ENTRY_POINTS, ids=lambda point: point.__name__)
def test_runtime_error_raises_the_same_typed_error_at_every_entry_point(entry_point: Callable[[str], object]) -> None:
    """A runtime error is one typed failure at every production render entry point."""
    with pytest.raises(TemplateRenderError) as raised:
        entry_point("{{ 1/0 }}")
    assert isinstance(raised.value.cause, ZeroDivisionError)


class _ExplodingTemplate:
    """A template stand-in whose ``render`` raises a caller-supplied BaseException."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def render(self, **_kwargs: Any) -> str:
        raise self._exc


class _ExplodingEnvironment:
    """A render-environment stand-in that always yields :class:`_ExplodingTemplate`."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def from_string(self, _source: str) -> _ExplodingTemplate:
        return _ExplodingTemplate(self._exc)


def test_base_exception_is_not_swallowed_by_the_render_boundary() -> None:
    """A ``BaseException`` that is not an ``Exception`` propagates unwrapped.

    ``asyncio.CancelledError`` (and ``KeyboardInterrupt``/``SystemExit``) must
    never be converted to a render error, so cancellation and process control
    are not masked by the typed boundary.
    """
    env = cast(Any, _ExplodingEnvironment(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        render_template(env, "{{ x }}", context={"x": "y"}, label="test template")


# ---------------------------------------------------------------------------
# Finding 2: rendered output is bounded, and legitimate output still renders
# ---------------------------------------------------------------------------


def test_render_cap_matches_the_pipeline_artifact_retention_cap() -> None:
    """The cap is taken from an existing limit; drift between the two is a failure."""
    from farna.core.pipeline_engine.node_runner_common import _MAX_ARTIFACT_LOG

    assert MAX_RENDERED_OUTPUT_BYTES == _MAX_ARTIFACT_LOG


def test_large_but_reasonable_template_still_renders_at_the_entry_point() -> None:
    """A 200 KB template renders in full through the capped entry point."""
    source = "x" * 200_000
    rendered, routing_mode = nr._render_agent_prompt(state={}, run_context={}, raw_input={}, prompt_template=source, node_def={})
    assert rendered == source
    assert len(rendered) == 200_000
    assert routing_mode is None


def test_render_exactly_at_the_limit_is_not_rejected() -> None:
    """The cap is inclusive: output of exactly the limit renders."""
    rendered = render_template(
        sandbox_environment(),
        "{{ 'a' * count }}",
        context={"count": MAX_RENDERED_OUTPUT_BYTES},
        label="test template",
    )
    assert len(rendered) == MAX_RENDERED_OUTPUT_BYTES


def test_render_over_the_limit_raises_the_typed_cap_error_naming_the_limit() -> None:
    """One byte over the limit raises the typed error, which names the limit."""
    over_by_one = MAX_RENDERED_OUTPUT_BYTES + 1
    with pytest.raises(RenderedOutputTooLargeError) as raised:
        render_template(
            sandbox_environment(),
            "{{ 'a' * count }}",
            context={"count": over_by_one},
            label="test template",
        )
    error = raised.value
    assert error.limit_bytes == MAX_RENDERED_OUTPUT_BYTES
    assert error.actual_bytes == over_by_one
    assert str(MAX_RENDERED_OUTPUT_BYTES) in str(error)


def test_the_cap_applies_at_the_agent_prompt_entry_point() -> None:
    """A runaway prompt expansion fails fast with the typed cap error."""
    with pytest.raises(RenderedOutputTooLargeError):
        _render_agent_prompt("{{ 'a' * 600000 }}")


def test_the_cap_applies_at_the_rest_connector_entry_point() -> None:
    """A runaway connector template fails fast with the typed cap error."""
    with pytest.raises(RenderedOutputTooLargeError):
        _render_rest("{{ 'a' * 600000 }}")
