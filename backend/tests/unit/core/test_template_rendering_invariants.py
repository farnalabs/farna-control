"""FAR-3250: behavioural proof of the template-rendering invariants.

Prompts and templates are documented as opaque bytes: a raw Jinja block is never
reconstructed and whitespace is never normalised. That invariant is silent when
lost, because the rendered prompt still looks plausible. This module pins it,
plus sandbox enforcement, context isolation, undefined-variable behaviour and
totality, at every production render entry point:

* ``node_runner._render_agent_prompt`` - the ``agent`` (LLM) node path.
* ``node_runner._render_sandbox_prompt_and_command`` - the ``sandbox_agent``
  llm-mode path (prompt and ``agent_command``), which also backs the save-time
  validator through ``sandbox_mode.sandbox_jinja_environment``.
* ``runner_dispatch._render_agent_template`` - the Bundled Runner path.
* ``sandbox_mode.sandbox_jinja_environment`` - the shared environment those
  paths use.

The REST connector builds its own ``SandboxedEnvironment``; it is proved in
``tests/unit/connectors/test_rest_template_rendering_invariants.py``.

FAR-3275 made every render failure at these entry points uniformly typed: each
below asserts ``TemplateRenderError`` (a ``ValueError``) and inspects its
``cause`` for the specific error the environment raised, so the assertions still
pin the same underlying behaviour. The helper in this module renders the
environment DIRECTLY (no typed wrapper), which is deliberate: it pins the
environment's own semantics rather than the entry-point guard, and the guard
itself is pinned in ``test_template_render_bounds.py``.

Observed byte-fidelity limits of the render step (pinned below, reported on the
ticket): newline sequences in template source are canonicalised to ``\\n``
(CRLF and lone CR included, inside raw blocks as well), and a template's own
final newline is dropped unless it sits inside a trailing raw block. Every other
raw-block character - braces, tabs, spaces, non-ASCII - is preserved exactly.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import jinja2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from langchain_core.messages import AIMessage

from farna.core.bundled_runner import runner_dispatch as rd
from farna.core.pipeline_engine import node_runner as nr
from farna.core.pipeline_engine.sandbox_mode import sandbox_jinja_environment
from farna.util.sandbox_render import TemplateRenderError

# ---------------------------------------------------------------------------
# Helpers and grammar strategies
# ---------------------------------------------------------------------------

_UNSAFE_TEMPLATE = "{{ ''.__class__.__mro__ }}"

# Grammar alphabets. ``_SAFE_TEXT_ALPHABET`` deliberately omits every Jinja
# delimiter, so a generated text fragment can never open a tag. Raw content may
# contain delimiters (raw suppresses them); comments may too. CR is excluded
# everywhere a fragment's bytes are asserted, because the lexer canonicalises
# every newline sequence to LF before the template is compiled.
_SAFE_TEXT_ALPHABET = "abcXYZ0123456789 /:=+.-_\t\u00e9\u4e2d\U0001f600"
_RAW_ALPHABET = _SAFE_TEXT_ALPHABET + "{}\"%#'\n"
_COMMENT_ALPHABET = _SAFE_TEXT_ALPHABET + "{}\"'\n"
_VALUE_ALPHABET = _SAFE_TEXT_ALPHABET + "{}\"%#'\n"

# A sentinel no generated value can contain: it carries a snowman, which is
# absent from every alphabet above.
_DECOY = "\u2603decoy\u2603"

_TEMPLATE_VARS = frozenset(
    {
        "state",
        "run_context",
        "input",
        "parameter",
        "model",
        "work_item_refs",
        "self",
        "range",
        "dict",
        "lipsum",
        "cycler",
        "joiner",
        "namespace",
    }
)

_identifier = st.from_regex(r"n[a-z0-9_]{0,8}", fullmatch=True).filter(lambda name: name not in _TEMPLATE_VARS)


def _render(source: str, *, variables: dict[str, Any] | None = None) -> str:
    """Render *source* through the canonical shared sandbox environment."""
    return sandbox_jinja_environment().from_string(source).render(**(variables or {}))


def _fragment_strategies(value: str) -> list[st.SearchStrategy[tuple[str, str]]]:
    """One strategy per grammar alternative, each carrying (source, expected)."""
    return [
        st.builds(lambda text: (text, text), st.text(alphabet=_SAFE_TEXT_ALPHABET, max_size=40)),
        st.builds(
            lambda raw: ("{% raw %}" + raw + "{% endraw %}", raw),
            st.text(alphabet=_RAW_ALPHABET, max_size=40).filter(lambda raw: "endraw" not in raw),
        ),
        st.builds(
            lambda comment: ("{#" + comment + "#}", ""),
            st.text(alphabet=_COMMENT_ALPHABET, max_size=40).filter(lambda comment: "#}" not in comment),
        ),
        st.just(("{{ val }}", value)),
        st.just(("{% if flag %}IN{% endif %}", "IN")),
        st.just(("{% for item in items %}{{ item }}{% endfor %}", "ab")),
    ]


@st.composite
def _template_program(draw: st.DrawFn) -> tuple[str, str, str]:
    """Compose a template from grammar fragments and its expected rendered bytes."""
    value = draw(st.text(alphabet=_VALUE_ALPHABET, max_size=20))
    fragments = draw(st.lists(st.one_of(*_fragment_strategies(value)), min_size=1, max_size=5))
    source = "".join(fragment[0] for fragment in fragments)
    expected = "".join(fragment[1] for fragment in fragments)
    return source, expected, value


@st.composite
def _isolation_program(draw: st.DrawFn) -> tuple[str, str, list[str]]:
    """Compose bare-name references and the run-context decoy keys that carry those names."""
    names = draw(st.lists(_identifier, min_size=1, max_size=4, unique=True))
    source = "".join("{{ " + name + " }}|" for name in names)
    expected = "|" * len(names)
    return source, expected, names


class _RecordingBackend:
    """Model backend that records the prompt it was handed."""

    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    async def invoke(self, messages: list[Any], **kwargs: Any) -> AIMessage:
        self._sink.append(messages[0].content)
        return AIMessage(content='{"ok": true}')


class _RecordingHub:
    """Model backend hub returning a prompt-recording backend."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> _RecordingBackend:
        return _RecordingBackend(self.prompts)


# ---------------------------------------------------------------------------
# Entry-point audit: every production render path is sandboxed
# ---------------------------------------------------------------------------


def test_shared_environment_blocks_unsafe_attribute_reach() -> None:
    """The canonical environment refuses the classic ``__class__.__mro__`` reach."""
    with pytest.raises(jinja2.exceptions.SecurityError):
        _render(_UNSAFE_TEMPLATE)


def test_agent_prompt_render_is_sandboxed() -> None:
    """The agent (LLM) node render path raises instead of evaluating."""

    def render() -> None:
        nr._render_agent_prompt(state={}, run_context={}, raw_input={}, prompt_template=_UNSAFE_TEMPLATE, node_def={})

    with pytest.raises(TemplateRenderError) as raised:
        render()
    assert isinstance(raised.value.cause, jinja2.exceptions.SecurityError)


def test_sandbox_agent_prompt_and_command_render_is_sandboxed() -> None:
    """The sandbox_agent llm-mode render path raises instead of evaluating."""

    def render() -> None:
        nr._render_sandbox_prompt_and_command(
            state={},
            node_def={"id": "n1"},
            sandbox_mode="llm",
            agent_command="echo hi",
            agent_prompt_template=_UNSAFE_TEMPLATE,
            run_context={},
            raw_input={},
            run_id="run-1",
            node_id="n1",
        )

    with pytest.raises(TemplateRenderError) as raised:
        render()
    assert isinstance(raised.value.cause, jinja2.exceptions.SecurityError)


def test_bundled_runner_render_is_sandboxed() -> None:
    """The Bundled Runner render path raises instead of evaluating."""

    def render() -> None:
        rd._render_agent_template(
            sandbox_mode="llm",
            agent_command="echo hi",
            agent_prompt_template=_UNSAFE_TEMPLATE,
            state={},
            scoped_run_context={},
            raw_input=None,
            run_id="run-1",
            node_id="n1",
        )

    with pytest.raises(TemplateRenderError) as raised:
        render()
    assert isinstance(raised.value.cause, jinja2.exceptions.SecurityError)


# ---------------------------------------------------------------------------
# Property 1: round-trip stability of raw blocks and ordinary text
# ---------------------------------------------------------------------------


def test_raw_block_preserves_template_syntax_byte_for_byte() -> None:
    """Jinja syntax inside a raw block is emitted literally, never re-parsed."""
    source = "before {% raw %}{{ user.name }} {% if x %}y{% endif %} {# note #}{% endraw %} after"
    assert _render(source) == "before {{ user.name }} {% if x %}y{% endif %} {# note #} after"


def test_raw_block_preserves_tabs_and_spaces() -> None:
    """Unusual interior whitespace inside a raw block survives unchanged."""
    raw = "  \t\t two  spaces\tand\ttabs \t "
    assert _render("{% raw %}" + raw + "{% endraw %}") == raw


def test_raw_block_preserves_non_ascii_bytes() -> None:
    """Non-ASCII content inside a raw block survives unchanged."""
    raw = "caf\u00e9 \u4e2d\u6587 \U0001f600 \u2014"
    assert _render("{% raw %}" + raw + "{% endraw %}") == raw


def test_nested_raw_block_is_a_deterministic_syntax_error() -> None:
    """A raw block is closed by the FIRST ``{% endraw %}``; the stray second one is rejected.

    Jinja's raw block is not nestable. With both closers present the leftover
    ``endraw`` is an unknown tag - a syntax error, never a corrupted-but-
    plausible render. With only one closer the inner ``{% raw %}`` is literal
    content, which is the same non-nesting rule stated the other way round.
    """
    with pytest.raises(jinja2.TemplateSyntaxError, match="endraw"):
        _render("A{% raw %}1{% raw %}2{% endraw %}3{% endraw %}B")
    assert _render("{% raw %}outer {% raw %}inner{% endraw %}") == "outer {% raw %}inner"


def test_comment_is_removed_and_its_contents_never_render() -> None:
    """A comment contributes no bytes and any template syntax inside it is inert."""
    assert _render("A{# {{ secret }} {% if x %} #}B") == "AB"


def test_newline_sequences_are_canonicalised_to_lf_even_inside_raw() -> None:
    """Byte-fidelity limit: CRLF and lone CR become LF in template source, raw included."""
    rendered = _render("{% raw %}a\r\nb\rc{% endraw %}")
    assert rendered == "a\nb\nc"
    assert "\r" not in rendered


def test_template_trailing_newline_is_dropped_outside_raw() -> None:
    """Byte-fidelity limit: the template's own final newline is not part of the render."""
    assert _render("line\n") == "line"


def test_raw_trailing_newline_is_preserved() -> None:
    """A newline inside a trailing raw block IS part of the render."""
    assert _render("{% raw %}line\n{% endraw %}") == "line\n"


def test_agent_prompt_render_preserves_raw_bytes_at_the_entry_point() -> None:
    """The agent-node render entry point emits the raw block's bytes unchanged."""
    source = "P {% raw %}  {{ untouched }}\u00e9\t {% endraw %} end"
    rendered, routing_mode = nr._render_agent_prompt(
        state={},
        run_context={},
        raw_input={},
        prompt_template=source,
        node_def={},
    )
    assert rendered == "P   {{ untouched }}\u00e9\t  end"
    assert routing_mode is None


@settings(max_examples=30, deadline=None)
@given(program=_template_program())
def test_grammar_fragments_render_to_their_composed_bytes(program: tuple[str, str, str]) -> None:
    """Hypothesis: any composition of text/raw/comment/expression/block fragments renders exactly."""
    source, expected, value = program
    rendered = _render(source, variables={"val": value, "flag": True, "items": ["a", "b"]})
    assert rendered == expected


# ---------------------------------------------------------------------------
# Property 2: context isolation
# ---------------------------------------------------------------------------


def test_bare_name_does_not_resolve_from_the_run_context() -> None:
    """A bare name is not resolved from run_context; only its namespace is reachable."""
    rendered, _ = nr._render_agent_prompt(
        state={},
        run_context={"secret_token": "S3CRET"},
        raw_input={},
        prompt_template="[{{ secret_token }}]",
        node_def={},
    )
    assert rendered == "[]"


def test_namespaced_reference_does_resolve_from_the_run_context() -> None:
    """The same value IS reachable through its explicit namespace (proves the test above)."""
    rendered, _ = nr._render_agent_prompt(
        state={},
        run_context={"secret_token": "S3CRET"},
        raw_input={},
        prompt_template="[{{ run_context.secret_token }}]",
        node_def={},
    )
    assert rendered == "[S3CRET]"


def test_missing_names_do_not_resolve_from_environment_or_globals() -> None:
    """Python/module names are not ambient in the template context."""
    for name in ("os", "sys", "environ", "__import__", "open", "getattr"):
        assert _render("[{{ " + name + " }}]") == "[]"


def test_module_namespace_reach_raises_rather_than_evaluating() -> None:
    """Attribute access on an unreachable module name raises before any call runs."""
    with pytest.raises(jinja2.UndefinedError):
        _render("{{ os.system('id') }}")


def test_agent_prompt_context_scope_hides_out_of_scope_run_context_keys() -> None:
    """The need-to-know scope bounds the run_context view fed to an agent prompt."""
    rendered, _ = nr._render_agent_prompt(
        state={"run_context": {"input": {"task": "T"}, "secret_tokens": "S3CRET"}},
        run_context={"input": {"task": "T"}, "secret_tokens": "S3CRET"},
        raw_input={"task": "T"},
        prompt_template="a={{ run_context.secret_tokens }} b={{ run_context.input.task }}",
        node_def={"capability_scope": {"context_scope": ["input"]}},
    )
    assert "S3CRET" not in rendered
    assert rendered == "a= b=T"


@pytest.mark.asyncio
async def test_agent_node_scopes_the_state_run_context_view() -> None:
    """``state.run_context`` is scoped too - a template cannot bypass the boundary via state."""
    from farna.core.pipeline_engine.node_runner import make_node_fn

    node_def = {
        "id": "agent-1",
        "agent_id": "22222222-2222-2222-2222-222222222222",
        "prompt_template": ("a={{ run_context.secret_tokens }} b={{ state.run_context.secret_tokens }} c={{ run_context.input.task }}"),
        "model_backend_id": "11111111-1111-1111-1111-111111111111",
        "capability_scope": {"context_scope": ["input"]},
    }
    state = {
        "run_context": {"input": {"task": "T"}, "secret_tokens": "S3CRET"},
        "artifacts": [],
    }
    hub = _RecordingHub()
    with (
        patch("farna.core.pipeline_engine.node_runner.get_conformance_ctx", return_value=None),
        patch("farna.core.pipeline_engine.decorator.get_model_backend_hub", return_value=hub),
    ):
        await make_node_fn(node_def)(state)

    prompt = hub.prompts[0]
    assert "S3CRET" not in prompt
    assert "a= b= c=T" in prompt


def test_sandbox_agent_prompt_context_scope_hides_out_of_scope_keys() -> None:
    """The sandbox_agent path scopes both the run_context view and the state view."""
    result = nr._render_sandbox_prompt_and_command(
        state={"run_context": {"input": {"task": "T"}, "secret_tokens": "S3CRET"}},
        node_def={"id": "n1", "capability_scope": {"context_scope": ["input"]}},
        sandbox_mode="llm",
        agent_command="echo {{ run_context.secret_tokens }}",
        agent_prompt_template=("a={{ run_context.secret_tokens }} b={{ state.run_context.secret_tokens }} c={{ run_context.input.task }}"),
        run_context={"input": {"task": "T"}, "secret_tokens": "S3CRET"},
        raw_input={"task": "T"},
        run_id="run-1",
        node_id="n1",
    )
    assert isinstance(result, tuple)
    rendered_prompt, rendered_command = result
    assert "S3CRET" not in rendered_prompt
    assert rendered_prompt == "a= b= c=T"
    assert rendered_command == "echo "


def test_sandbox_agent_prompt_without_scope_sees_the_full_run_context() -> None:
    """Absent context_scope keeps the legacy full view (proves the scope tests above)."""
    rendered_prompt, rendered_command = nr._render_sandbox_prompt_and_command(
        state={"run_context": {"input": {"task": "T"}, "secret_tokens": "S3CRET"}},
        node_def={"id": "n1"},
        sandbox_mode="llm",
        agent_command="echo {{ run_context.secret_tokens }}",
        agent_prompt_template="a={{ state.run_context.secret_tokens }}",
        run_context={"input": {"task": "T"}, "secret_tokens": "S3CRET"},
        raw_input={"task": "T"},
        run_id="run-1",
        node_id="n1",
    )
    assert rendered_prompt == "a=S3CRET"
    assert rendered_command == "echo S3CRET"


def test_work_item_refs_are_not_injected_unless_declared() -> None:
    """A template cannot read work-item refs the node did not opt into."""
    rendered, _ = nr._render_agent_prompt(
        state={},
        run_context={},
        raw_input={},
        prompt_template="[{{ work_item_refs }}]",
        node_def={},
        work_item_refs=None,
    )
    assert rendered == "[]"


def test_work_item_refs_are_visible_when_declared() -> None:
    """When the node declares the input property, the refs are an explicit top-level variable."""
    rendered, _ = nr._render_agent_prompt(
        state={},
        run_context={},
        raw_input={},
        prompt_template="[{{ work_item_refs[0].ref }}]",
        node_def={},
        work_item_refs=[{"kind": "linear", "ref": "FAR-3250"}],
    )
    assert rendered == "[FAR-3250]"


@settings(max_examples=30, deadline=None)
@given(program=_isolation_program())
def test_grammar_absent_names_never_resolve_from_the_run_context(
    program: tuple[str, str, list[str]],
) -> None:
    """Hypothesis: a bare name absent from the intended context contributes no bytes.

    Even when the run_context carries a key of exactly that name, the template
    sees nothing - the value has to be reached through its namespace.
    """
    source, expected, names = program
    run_context = dict.fromkeys(names, _DECOY)
    rendered, _ = nr._render_agent_prompt(
        state={},
        run_context=run_context,
        raw_input={},
        prompt_template=source,
        node_def={},
    )
    assert rendered == expected
    assert _DECOY not in rendered


# ---------------------------------------------------------------------------
# Property 4: undefined-variable behaviour, pinned explicitly
# ---------------------------------------------------------------------------


def test_undefined_bare_name_renders_empty() -> None:
    """Pinned: a bare undefined name renders the empty string (lenient Undefined)."""
    assert _render("[{{ absent }}]") == "[]"


def test_undefined_attribute_access_raises() -> None:
    """Pinned: reading an attribute of an undefined name raises UndefinedError."""
    with pytest.raises(jinja2.UndefinedError, match="absent"):
        _render("{{ absent.attr }}")


def test_undefined_call_raises() -> None:
    """Pinned: calling an undefined name raises UndefinedError."""
    with pytest.raises(jinja2.UndefinedError, match="absent"):
        _render("{{ absent() }}")


def test_undefined_iteration_renders_nothing() -> None:
    """Pinned: iterating an undefined name yields zero iterations, silently."""
    assert not _render("{% for item in absent %}{{ item }}{% endfor %}")


def test_undefined_is_reflected_by_the_defined_tests_and_default_filter() -> None:
    """Pinned: ``is defined``/``is undefined`` and ``default`` see the undefined state."""
    assert _render("{% if absent is defined %}defined{% else %}undefined{% endif %}") == "undefined"
    assert _render("{{ absent|default('fallback') }}") == "fallback"


def test_missing_dict_key_renders_empty_bare_but_raises_when_chained() -> None:
    """Pinned: a missing mapping key is lenient bare and raises when navigated further."""
    assert _render("[{{ input.missing }}]", variables={"input": {}}) == "[]"
    with pytest.raises(jinja2.UndefinedError, match="missing"):
        _render("{{ input.missing.field }}", variables={"input": {}})


def test_agent_prompt_nested_undefined_raises_at_the_entry_point() -> None:
    """The agent-node render path raises UndefinedError for nested missing input."""

    def render() -> None:
        nr._render_agent_prompt(
            state={},
            run_context={},
            raw_input={"task": "T"},
            prompt_template="{{ input.missing.field }}",
            node_def={},
        )

    with pytest.raises(TemplateRenderError) as raised:
        render()
    assert isinstance(raised.value.cause, jinja2.UndefinedError)


def test_sandbox_agent_nested_undefined_is_skipped_not_rendered_empty() -> None:
    """The sandbox_agent path converts nested missing input into an explicit skip."""
    result = nr._render_sandbox_prompt_and_command(
        state={"run_context": {"input": {"task": "T"}}},
        node_def={"id": "n1"},
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template="{{ input.missing.field }}",
        run_context={"input": {"task": "T"}},
        raw_input={"task": "T"},
        run_id="run-1",
        node_id="n1",
    )
    assert isinstance(result, dict)
    assert result["status"] == "skipped"
    assert "missing input fields" in result["summary"]


def test_bundled_runner_nested_undefined_is_skipped_not_rendered_empty() -> None:
    """The Bundled Runner path converts nested missing input into an explicit skip."""
    result = rd._render_agent_template(
        sandbox_mode="llm",
        agent_command="echo hi",
        agent_prompt_template="{{ input.missing.field }}",
        state={"run_context": {"input": {"task": "T"}}},
        scoped_run_context={"input": {"task": "T"}},
        raw_input={"task": "T"},
        run_id="run-1",
        node_id="n1",
    )
    assert isinstance(result, dict)
    assert result["status"] == "skipped"
    assert "missing input fields" in result["summary"]


# ---------------------------------------------------------------------------
# Property 5: totality - pathological inputs terminate deterministically
# ---------------------------------------------------------------------------


def test_very_long_text_template_renders_completely() -> None:
    """A 200 KB literal renders in full, with every byte preserved."""
    source = "x" * 200_000
    rendered = _render(source)
    assert len(rendered) == 200_000
    assert rendered == source


def test_template_with_many_variables_renders_completely() -> None:
    """2000 distinct expression references all resolve."""
    count = 2000
    source = "".join("{{ v" + str(index) + " }}" for index in range(count))
    variables = {"v" + str(index): "a" for index in range(count)}
    assert _render(source, variables=variables) == "a" * count


def test_deeply_nested_expression_raises_deterministically() -> None:
    """Deep expression nesting terminates with an exception, never a hang.

    The observed type is Python's ``RecursionError``, raised at compile time -
    NOT a ``jinja2.TemplateSyntaxError`` - so a caller that only catches the
    Jinja error type will not catch it. Pinned because it is deterministic (the
    same template raises it every time) and cannot render a wrong prompt.
    """
    source = "{{ " + "(" * 200 + "1" + ")" * 200 + " }}"
    for _ in range(2):
        with pytest.raises(RecursionError):
            _render(source)


def test_deeply_nested_blocks_raise_a_syntax_error_deterministically() -> None:
    """Deep block nesting terminates with ``SyntaxError``, never a hang.

    The error comes from Jinja's generated Python, so it is a builtins
    ``SyntaxError`` rather than ``jinja2.TemplateSyntaxError``.
    ``IndentationError`` is a ``SyntaxError`` subclass, so both observed
    regimes are covered.
    """
    depth = 100
    source = "".join("{% for a" + str(index) + " in [1] %}" for index in range(depth))
    source += "z"
    source += "{% endfor %}" * depth
    with pytest.raises(SyntaxError):
        _render(source)


def test_bounded_output_expansion_terminates() -> None:
    """A large-but-bounded loop and multiplication render fully and terminate."""
    assert _render("{% for item in items %}x{% endfor %}", variables={"items": list(range(50_000))}) == "x" * 50_000
    assert _render('{{ "a" * count }}', variables={"count": 100_000}) == "a" * 100_000
