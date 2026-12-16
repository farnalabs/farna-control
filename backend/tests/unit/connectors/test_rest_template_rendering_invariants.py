"""FAR-3250: template-rendering invariants for the REST connector's own environment.

The generic REST connector does not use ``sandbox_mode.sandbox_jinja_environment``:
it builds its own environment through the shared
``farna.util.sandbox_render`` factory (``RestConnector.__init__``) and renders
configured URL/header/body templates through ``RestConnector._render``, which
routes every render through the shared typed, bounded guard
(``TemplateRenderError``, a ``ValueError``).
This module proves that second environment carries the same invariants the
pipeline render paths are pinned to in
``tests/unit/core/test_template_rendering_invariants.py``:

* it is sandboxed - an unsafe attribute reach is refused, never evaluated;
* raw blocks round-trip byte for byte;
* a name is not ambient: it only resolves from the context dictionary passed
  into the render call, never from an earlier call's context;
* undefined behaviour is the same lenient default (bare -> empty, chained ->
  raise), surfaced as the shared ``TemplateRenderError`` wrapper.
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.connectors.rest import RestConnector
from farna.util.sandbox_render import TemplateRenderError


def _connector() -> RestConnector:
    """A REST connector with no transport: only the render path is exercised."""
    return RestConnector({"base_url": "https://api.example.com"}, {"auth_mode": "bearer", "token": "t"})


def test_rest_render_refuses_unsafe_attribute_reach() -> None:
    """An unsafe walk raises (wrapped) and never evaluates to a value."""
    connector = _connector()
    with pytest.raises(TemplateRenderError, match="unsafe"):
        connector._render("{{ ''.__class__.__mro__ }}", {})


def test_rest_render_unsafe_attribute_is_never_evaluated() -> None:
    """A single unsafe attribute contributes no bytes - it is not rendered as a value."""
    assert _connector()._render("[{{ ''.__class__ }}]", {}) == "[]"


def test_rest_render_preserves_raw_block_bytes() -> None:
    """A raw block is emitted literally, including template syntax and non-ASCII."""
    raw = "{{ untouched }} caf\u00e9 \u4e2d\u6587 \U0001f600\t"
    assert _connector()._render("{% raw %}" + raw + "{% endraw %}", {}) == raw


def test_rest_render_preserves_non_string_leaves() -> None:
    """Only string leaves are rendered; structured values round-trip unchanged."""
    rendered: Any = _connector()._render(
        {"count": 3, "flag": True, "nested": ["{{ value }} ok"]},
        {"value": "rendered"},
    )
    assert rendered == {"count": 3, "flag": True, "nested": ["rendered ok"]}


def test_rest_render_does_not_resolve_a_name_absent_from_the_context() -> None:
    """A bare name the caller did not pass renders empty, even if another call passed it."""
    connector = _connector()
    assert connector._render("{{ secret }}", {"secret": "S3CRET"}) == "S3CRET"
    assert connector._render("[{{ secret }}]", {}) == "[]"


def test_rest_render_nested_undefined_raises_the_typed_render_error() -> None:
    """A chained reference to a missing name raises the typed render error (a ValueError)."""
    connector = _connector()
    with pytest.raises(TemplateRenderError, match="REST template error"):
        connector._render("{{ missing.field }}", {})
