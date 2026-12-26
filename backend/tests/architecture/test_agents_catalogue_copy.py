from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from farna.core.agent_catalogue import agent_catalogue_bundle_payload, list_agent_catalogue_bundles

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
CATALOGUE_VIEW = REPO_ROOT / "frontend" / "src" / "views" / "AgentCatalogueView.vue"
EDITOR_VIEW = REPO_ROOT / "frontend" / "src" / "views" / "AgentEditorView.vue"

EXCLUDED_BUYER_TERMS: tuple[str, ...] = (
    "software factory",
    "factory stack",
    "control plane",
    "see every internals",
    "policy decision point",
    "pdp",
    "policy enforcement point",
    "pep",
    "governance envelope",
    "port",
    "adapter",
    "binding",
    "conformance kit",
)

COMMERCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brat(?:ed|ings?)\b", re.IGNORECASE),
    re.compile(r"\baverage_rating\b", re.IGNORECASE),
    re.compile(r"\breview_count\b", re.IGNORECASE),
    re.compile(r"\bdownload_count\b", re.IGNORECASE),
    re.compile(r"\bpurchas(?:e|es|ed|ing|able)\b", re.IGNORECASE),
    re.compile(r"\bbuy(?:s|ing)?\b", re.IGNORECASE),
    re.compile(r"\bcheckouts?\b", re.IGNORECASE),
    re.compile(r"\bcarts?\b", re.IGNORECASE),
    re.compile(r"\bmarketplaces?\b", re.IGNORECASE),
    re.compile(r"\blistings?\b", re.IGNORECASE),
    re.compile(r"\bcommerce\b", re.IGNORECASE),
    re.compile(r"\bsell(?:er|ers|ing)?\b", re.IGNORECASE),
    re.compile(r"\bpric(?:e|es|ed|ing)\b", re.IGNORECASE),
)

AFFECTED_LOCALE_BLOCKS: tuple[str, ...] = (
    "AgentCatalogueView",
    "AgentEditorView",
    "GovernanceStackView",
    "LibraryPipelineWizard",
    "LibraryView",
    "ParameterSchemasView",
    "SchemaListView",
    "SidebarNav",
)


def _term_forms(term: str) -> tuple[str, ...]:
    lower = term.lower()
    if lower.endswith("y"):
        return (lower, lower[:-1] + "ies")
    if lower.endswith("s"):
        return (lower, lower)
    return (lower, lower + "s")


EXCLUDED_TERM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple((term, re.compile(r"\b(?:" + "|".join(re.escape(form) for form in _term_forms(term)) + r")\b")) for term in EXCLUDED_BUYER_TERMS)

_PLURAL_AGENTS = re.compile(r"\bAgents\b")
_ALLOWED_PLURAL_AGENTS_KEYS = frozenset(
    {
        "components.SidebarNav.item_agents",
        "views.AgentsListView.placeholder_title",
        "views.AgentsPageHeader.tab_agents",
        "views.AgentsPageHeader.title",
    }
)
_CATALOGUE_KEY_PREFIX = "views.AgentCatalogueView."


def _locale_strings(text: str) -> dict[str, str]:
    strings: dict[str, str] = {}
    stack: list[str] = []
    block_re = re.compile(r'^(\s*)"([^"]+)": \{\s*$')
    value_re = re.compile(r'^(\s*)"([^"]+)":\s*"((?:[^"\\]|\\.)*)",?\s*$')
    for line in text.splitlines():
        block = block_re.match(line)
        if block:
            stack.append(block.group(2))
            continue
        value = value_re.match(line)
        if value:
            key = ".".join([*stack, value.group(2)])
            strings[key] = value.group(3)
            continue
        if line.strip() in ("},", "}") and stack:
            stack.pop()
    return strings


def _locale_block(text: str, block_name: str) -> str:
    marker = f'"{block_name}": {{'
    start = text.index(marker)
    depth = 0
    in_string = False
    escaped = False
    for index in range(start + len(marker) - 1, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unbalanced locale block {block_name!r}")


_TEMPLATE_TAG = re.compile(r"<template\b[^>]*>|</template\s*>")


def _template(vue_path: Path) -> str:
    text = vue_path.read_text(encoding="utf-8")
    depth = 0
    start: int | None = None
    for tag in _TEMPLATE_TAG.finditer(text):
        token = tag.group(0)
        if token.startswith("</"):
            depth -= 1
            if depth == 0 and start is not None:
                return text[start : tag.end()]
            continue
        if depth == 0:
            start = tag.start()
        depth += 1
    raise AssertionError(f"unbalanced template block in {vue_path}")


def find_excluded_terms(text: str) -> list[str]:
    lowered = text.lower()
    found: list[str] = []
    for term, pattern in EXCLUDED_TERM_PATTERNS:
        if pattern.search(lowered):
            found.append(term)
    return found


def find_commerce_affordances(text: str) -> list[str]:
    return [pattern.pattern for pattern in COMMERCE_PATTERNS if pattern.search(text)]


def _payload_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _payload_strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _payload_strings(child)


def _bundle_copy_offenders(payload: dict[str, Any]) -> list[str]:
    text = "\n".join(_payload_strings(payload))
    offenders = find_excluded_terms(text)
    matches = find_commerce_affordances(text)
    if matches:
        offenders.extend(matches)
    return offenders


def test_catalogue_bundle_copy_has_no_excluded_terms_or_marketplace_chrome() -> None:
    offenders: list[str] = []
    for bundle in list_agent_catalogue_bundles():
        bundle_offenders = _bundle_copy_offenders(agent_catalogue_bundle_payload(bundle))
        if bundle_offenders:
            offenders.append(f"  {bundle.identifier}: {', '.join(bundle_offenders)}")
    assert not offenders, "excluded buyer-facing terminology or marketplace chrome appears in shipped catalogue bundles:\n" + "\n".join(offenders)


def ambiguous_plural_agents_keys(strings: dict[str, str]) -> list[str]:
    offenders: list[str] = []
    for key, value in sorted(strings.items()):
        if not _PLURAL_AGENTS.search(value):
            continue
        if key in _ALLOWED_PLURAL_AGENTS_KEYS:
            continue
        if key.startswith(_CATALOGUE_KEY_PREFIX):
            continue
        offenders.append(f"{key} = {value!r}")
    return offenders


def _copy_surfaces(
    locale_text: str,
    *,
    catalogue_template: str | None = None,
    editor_template: str | None = None,
) -> dict[str, str]:
    surfaces = {
        "view:AgentCatalogueView": catalogue_template if catalogue_template is not None else _template(CATALOGUE_VIEW),
        "view:AgentEditorView": editor_template if editor_template is not None else _template(EDITOR_VIEW),
    }
    for block in AFFECTED_LOCALE_BLOCKS:
        surfaces[f"locale:{block}"] = _locale_block(locale_text, block)
    return surfaces


def _excluded_term_offenders(
    locale_text: str,
    *,
    catalogue_template: str | None = None,
    editor_template: str | None = None,
) -> list[str]:
    offenders: list[str] = []
    surfaces = _copy_surfaces(
        locale_text,
        catalogue_template=catalogue_template,
        editor_template=editor_template,
    )
    for name, text in surfaces.items():
        terms = find_excluded_terms(text)
        if terms:
            offenders.append(f"  {name}: {', '.join(terms)}")
    return offenders


def _catalogue_commerce_offenders(locale_text: str, template: str) -> list[str]:
    catalogue_copy = _locale_block(locale_text, "AgentCatalogueView")
    offenders: list[str] = []
    for name, text in (("locale:AgentCatalogueView", catalogue_copy), ("view:AgentCatalogueView", template)):
        matches = find_commerce_affordances(text)
        if matches:
            offenders.append(f"  {name}: {', '.join(matches)}")
    return offenders


def test_catalogue_and_editor_copy_carry_no_excluded_buyer_terms() -> None:
    locale_text = LOCALE_PATH.read_text(encoding="utf-8")
    offenders = _excluded_term_offenders(locale_text)
    assert not offenders, "excluded buyer-facing terminology appears in the Agents catalogue/editor copy:\n" + "\n".join(offenders)


def test_catalogue_has_no_marketplace_chrome() -> None:
    locale_text = LOCALE_PATH.read_text(encoding="utf-8")
    template = _template(CATALOGUE_VIEW)
    offenders = _catalogue_commerce_offenders(locale_text, template)
    assert not offenders, "the Agents catalogue carries marketplace chrome:\n" + "\n".join(offenders)


def test_agents_label_is_used_only_for_the_catalogue() -> None:
    strings = _locale_strings(LOCALE_PATH.read_text(encoding="utf-8"))
    assert strings["components.SidebarNav.item_agents"] == "Agents"
    assert strings["views.AgentCatalogueView.title"] == "Agents"
    assert strings["views.GovernanceStackView.level_agents_title"] == "Agent definitions"
    assert strings["views.LibraryView.type_agents"] == "Agent definitions"
    assert strings["views.ParameterSchemasView.agents_using"] == "Agent definitions using this schema"
    offenders = ambiguous_plural_agents_keys(strings)
    assert not offenders, "the plural word Agents is used outside the Agents catalogue (ambiguous with the existing Agent entity):\n" + "\n".join(offenders)


def test_negative_controls_flag_injected_copy_defects() -> None:
    assert find_excluded_terms("Start with the software factory stack")
    assert find_excluded_terms("The adapter binds this port")
    for term in EXCLUDED_BUYER_TERMS:
        singular, plural = _term_forms(term)
        injected = f"Copy mentions {singular} and {plural} together."
        found = find_excluded_terms(injected)
        assert term in found, f"plural/variant copy for {term!r} escaped the gate: {injected!r}"
    assert find_commerce_affordances("Buy now - 5 stars and ratings")
    assert find_commerce_affordances("Browse community listings")
    assert find_commerce_affordances("Our commerce hub")
    assert find_commerce_affordances("Purchasing and purchased bundles")
    assert find_commerce_affordances("Pricing plans and a top rated bundle")
    assert find_commerce_affordances("Buying bundles or selling them")
    bundle_payload = agent_catalogue_bundle_payload(list_agent_catalogue_bundles()[0])
    injected_bundle = {
        **bundle_payload,
        "description": "Buy now - rated 5 stars, browse listings in our commerce hub",
    }
    assert _bundle_copy_offenders(injected_bundle)

    locale_text = LOCALE_PATH.read_text(encoding="utf-8")
    template = _template(CATALOGUE_VIEW)
    injected_template = template.replace(
        "</template>",
        '<button type="button">Browse listings in the commerce hub</button></template>',
    )
    assert injected_template != template
    marketplace_offenders = _catalogue_commerce_offenders(locale_text, injected_template)
    assert any("view:AgentCatalogueView" in entry for entry in marketplace_offenders)

    editor_template = _template(EDITOR_VIEW)
    assert 'data-testid="agent-editor-template-id"' in editor_template
    editor_close = editor_template.rfind("</template>")
    assert editor_close > 0
    injected_editor = editor_template[:editor_close] + "<span>tool adapters</span>" + editor_template[editor_close:]
    assert injected_editor != editor_template
    editor_offenders = _excluded_term_offenders(locale_text, editor_template=injected_editor)
    assert any("view:AgentEditorView" in entry for entry in editor_offenders)

    mutated_locale = locale_text.replace(
        "runner configuration Farna Control dispatches",
        "runner bindings Farna Control dispatches",
    )
    assert mutated_locale != locale_text
    scope_offenders = _excluded_term_offenders(mutated_locale)
    assert any("locale:GovernanceStackView" in entry for entry in scope_offenders)

    strings = _locale_strings(locale_text)
    mutated = dict(strings)
    mutated["views.LibraryView.type_agents"] = "Agents"
    offenders = ambiguous_plural_agents_keys(mutated)
    assert any("views.LibraryView.type_agents" in entry for entry in offenders)
