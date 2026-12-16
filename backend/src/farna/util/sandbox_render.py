"""One typed, bounded render path for every sandboxed Jinja template.

Templates are rendered at four production entry points: the ``agent`` node
prompt (``node_runner._render_agent_prompt``), the ``sandbox_agent`` prompt and
command (``node_runner._render_sandbox_prompt_and_command``), the Bundled Runner
prompt and command (``runner_dispatch._render_agent_template``), and the generic
REST connector's URL/header/body templates (``RestConnector._render``). Before
this module each one compiled and rendered Jinja directly, so a failure surfaced
as whatever Jinja (or CPython) happened to raise: ``TemplateSyntaxError`` for an
ordinary syntax error, but ``SecurityError``/``UndefinedError`` from the sandbox,
``RecursionError`` for deeply nested expressions, and a builtins ``SyntaxError``
or ``IndentationError`` from Jinja's generated Python for deeply nested blocks.
A caller catching ``jinja2.TemplateSyntaxError`` therefore missed most of them.

This module makes the render itself the only failure boundary:

* :class:`TemplateRenderError` wraps EVERY compile/render failure and preserves
  the originating error on :attr:`~TemplateRenderError.cause`, so one ``except``
  catches them all and a caller that still needs the specific behaviour (the
  "skip on a missing input" and "run a legacy command verbatim" contracts)
  inspects ``cause``;
* :class:`RenderedOutputTooLargeError` bounds a render that expands without
  limit, naming the byte limit that was exceeded.

It lives in ``farna.util`` because it is shared across the layer boundary: the
``connectors-do-not-import-core`` import-linter contract (declared in
``backend/.importlinter``) forbids ``farna.connectors`` from reaching into
``farna.core`` except for narrow documented exceptions (such as the shared SSRF
primitive), so the shared leaf is the only place a render guard can live that BOTH
``farna.core`` and ``farna.connectors`` enforce through one implementation.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import jinja2
from jinja2.sandbox import SandboxedEnvironment

#: Hard ceiling on the number of UTF-8 bytes a single template render may emit.
#: Taken from the pipeline engine's own per-node output cap,
#: ``farna.core.pipeline_engine.node_runner_common._MAX_ARTIFACT_LOG`` (512000
#: bytes), because a rendered prompt, command or request body IS node output and
#: 512 KB is already the engine's accepted upper bound for one node's captured
#: output (a realistic long session streams 364 KB+). It sits four orders of
#: magnitude above a normal template, well above the largest legitimate template
#: the render invariants exercise (200 KB), and far below what an accidental
#: runaway expansion produces. A test pins it equal to ``_MAX_ARTIFACT_LOG`` so
#: the two cannot drift apart silently.
MAX_RENDERED_OUTPUT_BYTES: Final[int] = 512_000

#: Failure types a Jinja compile/render can raise. ``jinja2.TemplateError``
#: covers ``TemplateSyntaxError`` (and ``TemplateAssertionError``),
#: ``UndefinedError``, ``SecurityError`` and the runtime errors. Deeply nested
#: expressions and blocks additionally raise plain CPython errors while Jinja
#: builds and compiles its generated Python: ``RecursionError`` for deep
#: expression nesting, and a builtins ``SyntaxError`` (``IndentationError`` is a
#: subclass) for deeply nested blocks. ``TypeError`` is an expression error the
#: pipeline render paths already treat as a missing/invalid input reference (they
#: degrade it to an explicit skip), so it is part of the same one boundary.
#:
#: The trailing ``Exception`` is the broad fallback that keeps the boundary
#: total: ANY other ``Exception`` a template triggers while rendering (a
#: ``ZeroDivisionError`` from ``{{ 1/0 }}``, an ``AttributeError`` on an
#: unexpected leaf, ...) is wrapped as the one typed error with its cause
#: preserved, so no runtime failure class escapes untyped. ``BaseException``
#: subclasses that are NOT ``Exception`` (``asyncio.CancelledError``,
#: ``KeyboardInterrupt``, ``SystemExit``) deliberately stay unwrapped so
#: cancellation and process control are never masked by a render error.
_RENDER_FAILURES: Final[tuple[type[BaseException], ...]] = (
    jinja2.TemplateError,
    RecursionError,
    SyntaxError,
    TypeError,
    Exception,
)


class TemplateRenderError(ValueError):
    """Any failure to compile or render a template, with the cause preserved.

    Subclasses ``ValueError`` so the REST connector's documented
    "render failures raise ValueError" contract keeps holding for every existing
    caller, while adding one typed identity every render entry point shares.
    """

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.cause = cause


class RenderedOutputTooLargeError(TemplateRenderError):
    """A render succeeded but emitted more than the allowed number of bytes."""

    def __init__(self, *, label: str, limit_bytes: int, actual_bytes: int) -> None:
        super().__init__(f"{label} produced {actual_bytes} bytes, exceeding the {limit_bytes}-byte rendered-output limit")
        self.limit_bytes = limit_bytes
        self.actual_bytes = actual_bytes


def sandbox_environment() -> SandboxedEnvironment:
    """Return the single construction point for the sandboxed render environment.

    Both ``sandbox_mode.sandbox_jinja_environment()`` (the core pipeline paths and
    the save-time validator) and the REST connector construct their environment
    here, so there is exactly one ``SandboxedEnvironment`` construction in the
    backend and no inline construction can drift away from the guarded render.
    """
    return SandboxedEnvironment()


def compile_template(env: SandboxedEnvironment, source: str, *, label: str) -> jinja2.Template:
    """Compile *source* on *env*, surfacing every failure as :class:`TemplateRenderError`."""
    try:
        return env.from_string(source)
    except _RENDER_FAILURES as exc:
        raise TemplateRenderError(_describe(label, exc), cause=exc) from exc


def render_template(
    env: SandboxedEnvironment,
    source: str,
    *,
    context: Mapping[str, Any],
    label: str,
    limit_bytes: int = MAX_RENDERED_OUTPUT_BYTES,
) -> str:
    """Compile and render *source*, typed and bounded.

    *label* names the thing being rendered (it prefixes every error message and
    the cap message), so a failure names the template class the caller supplied.
    """
    template = compile_template(env, source, label=label)
    try:
        rendered = template.render(**dict(context))
    except _RENDER_FAILURES as exc:
        raise TemplateRenderError(_describe(label, exc), cause=exc) from exc
    actual_bytes = len(rendered.encode("utf-8"))
    if actual_bytes > limit_bytes:
        raise RenderedOutputTooLargeError(label=label, limit_bytes=limit_bytes, actual_bytes=actual_bytes)
    return rendered


def _describe(label: str, exc: BaseException) -> str:
    """A stable, cause-carrying message: ``<label> error: <CauseType>: <detail>``."""
    return f"{label} error: {type(exc).__name__}: {exc}"
