"""Shared static testid scanner for frontend templates.

Both the product-map architecture gate and ``scripts/pr_ready.py`` need the
same definition of a statically-known testid so the two gates cannot drift.
Covers plain/bound string/bound template ``data-testid`` and testid-valued
component props such as ``row-testid`` / ``test-id`` / ``testid`` (plain
value, bound literal or literal-only ternary). A dynamic binding is
deliberately not collected: it may evaluate to a value the manifest cannot
know, and the architecture reverse route guard does not require it either.
"""

from __future__ import annotations

import re

#: Static ``data-testid`` literals contributing to each element inventory are
#: qualified with the exact attribute form they must appear as in the sources.
#: A ``data-testid`` is *static* in three template forms:
#:
#: - a plain attribute ``data-testid="lit"`` (matched with a ``(?<!:)``
#:   guard so the ``:data-testid="expr"`` dynamic-binding form is excluded —
#:   a bare-identifier expression like ``:data-testid="dataTestId"`` would
#:   otherwise be misread as a literal testid);
#: - a bound single-quoted string ``:data-testid="'lit'"``;
#: - a bound template literal ``:data-testid="`lit`"`` (no interpolation).
#:
#: Any other binding evaluates to a dynamic value and is not an element.
TESTID_LITERAL = re.compile(
    r"(?<!:)data-testid=\"([a-zA-Z0-9_-]+)\""
    r"|:data-testid=\"'([a-zA-Z0-9_-]+)'\""
    r"|:data-testid=\"`([a-zA-Z0-9_-]+)`\""
)

#: A testid is not only ever the ``data-testid`` attribute: shared components
#: accept it as a PROP and forward it to the rendered control, e.g.
#: ``<Pagination prev-testid="runs-list-prev-page" />`` or
#: ``<DataTable row-testid="admin-errors-row" />``. That value ships as a real
#: testid but carries no ``data-testid`` spelling, so the literal scan above is
#: blind to it and a documented element fails
#: ``test_element_testids_exist_in_frontend`` even though the surface exists.
#: Collect any attribute name ending in ``testid`` or ``test-id`` as well —
#: including the BARE spellings ``testid`` and ``test-id`` (e.g.
#: ``<Thing test-id="thing-x" />``, used in-tree by ``HitlNode.vue`` /
#: ``RouterNode.vue`` / ``AdminAssistantView.vue``). Three static shapes count:
#:
#: - a plain attribute value ``x-testid="lit"`` / ``test-id="lit"`` /
#:   ``testid="lit"`` (either quote style);
#: - a bound string literal ``:x-testid="'lit'"`` / ``:test-id="'lit'"`` /
#:   ``:testid="'lit'"`` (or ``'"lit"'`` / ``"`lit`"``);
#: - a simple ternary whose BOTH branches are string literals, e.g.
#:   ``:row-testid="open ? 'row-open' : 'row-closed'"``.
TESTID_ATTR_NAME = r"(?:[A-Za-z][\w-]*(?:testid|test-id)|testid|test-id)"
TESTID_ATTR_STATIC = re.compile(rf"""(?<![\w.:@-]){TESTID_ATTR_NAME}\s*=\s*(?:"([a-zA-Z0-9_-]+)"|'([a-zA-Z0-9_-]+)')""")
TESTID_ATTR_BOUND = re.compile(rf"""(?<![\w.:@-])(?:v-bind:|:){TESTID_ATTR_NAME}\s*=\s*(?:"([^"]*)"|'([^']*)')""")
TESTID_STRING_LITERAL = re.compile(r"""^(?:'([a-zA-Z0-9_-]+)'|"([a-zA-Z0-9_-]+)"|`([a-zA-Z0-9_-]+)`)$""")
TESTID_TERNARY = re.compile(
    r"""^[^?:]+\?\s*(?:'([a-zA-Z0-9_-]+)'|"([a-zA-Z0-9_-]+)"|`([a-zA-Z0-9_-]+)`)"""
    r"""\s*:\s*(?:'([a-zA-Z0-9_-]+)'|"([a-zA-Z0-9_-]+)"|`([a-zA-Z0-9_-]+)`)$"""
)

#: The repo's element-coverage guard and Playwright's ``getByTestId`` both key
#: on the exact attribute ``data-testid`` (``TESTID_LITERAL`` deliberately
#: matches only that spelling). A ``data-test-id`` typo renders a DIFFERENT
#: attribute: the browser keeps it, this suite's literal scan skips it, and
#: Playwright's ``getByTestId`` cannot find it — so the control ships but stays
#: invisible to the product map and to the e2e suite. The 2026-10-05 walk found
#: the whole ``CheckEditorView`` policy-gate surface (operator toggle,
#: confirmation dialogs, action radios, error/retry, dirty-confirm) plus three
#: ``PageHeader`` titles written as ``data-test-id``.
DATA_TEST_ID_TYPO = re.compile(r"data-test-id\s*=")


def static_testids_in_expression(expression: str) -> set[str]:
    """The literal testid(s) a bound attribute expression statically names.

    Returns the empty set for anything computed (an identifier, a concatenation,
    an interpolated template literal, a ternary with a dynamic branch), so a
    dynamic value is never mistaken for a shipped literal.
    """
    stripped = expression.strip()
    literal = TESTID_STRING_LITERAL.match(stripped)
    if literal is not None:
        return {group for group in literal.groups() if group}
    ternary = TESTID_TERNARY.match(stripped)
    if ternary is not None:
        return {group for group in ternary.groups() if group}
    return set()


def static_testids_in_text(text: str) -> set[str]:
    """Every statically-known testid literal in one source file's text.

    Unions the exact ``data-testid`` literal forms with the testid-valued
    component-prop forms (see ``TESTID_ATTR_STATIC`` / ``TESTID_ATTR_BOUND``),
    so a testid forwarded through a prop is recognised as shipped.
    """
    found: set[str] = set()
    for match in TESTID_LITERAL.finditer(text):
        found.update(group for group in match.groups() if group)
    for match in TESTID_ATTR_STATIC.finditer(text):
        found.update(group for group in match.groups() if group)
    for match in TESTID_ATTR_BOUND.finditer(text):
        expression = match.group(1) if match.group(1) is not None else match.group(2)
        found.update(static_testids_in_expression(expression))
    return found
