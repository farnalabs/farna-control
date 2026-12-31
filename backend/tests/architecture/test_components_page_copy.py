"""Architecture check: Components page copy and curatorial wording (COMP-01/02/04).

The Components page is buyer-facing. Its visible copy must avoid the excluded
buyer terminology, keep curatorial health a curation signal (never a readiness
assessment), and render the capability deltas in plain wording. Negative
controls prove the detector catches mutated copy.
"""

from __future__ import annotations

from pathlib import Path

from farna.components_inventory import CURATORIAL_HEALTH_NOTE, CURATORIAL_HEALTH_SIGNAL, load_generated_components_inventory
from tests.architecture.test_agents_catalogue_copy import find_excluded_terms

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
LOCALE_BLOCK_NAME = "ComponentsView"
VIEW_PATH = REPO_ROOT / "frontend" / "src" / "views" / "ComponentsView.vue"
ROW_PATH = REPO_ROOT / "frontend" / "src" / "components" / "runs" / "CapabilityDeltaRow.vue"
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"

_EXCLUDED_COMPONENT_FIELDS = ("name", "licence", "pin_source", "note", "pending_reason")


def _locale_block() -> str:
    text = LOCALE_PATH.read_text(encoding="utf-8")
    marker = f'"{LOCALE_BLOCK_NAME}": {{'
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
    raise AssertionError(f"unbalanced locale block {LOCALE_BLOCK_NAME!r} in en-US.js")


def _vue_template(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index("<template>")
    end = text.index("</template>", start) + len("</template>")
    return text[start:end]


def _manifest_feature_copy() -> str:
    text = MANIFEST_PATH.read_text(encoding="utf-8")
    marker = "    feat-components:\n"
    start = text.index(marker)
    end = text.find("\n    feat-", start + len(marker))
    return text[start:] if end == -1 else text[start:end]


def _inventory_buyer_strings() -> str:
    inventory = load_generated_components_inventory()
    parts: list[str] = [inventory.curatorial_health_note, inventory.reference_stack.name, inventory.reference_stack.stack_tuple]
    for component in inventory.components:
        for field in _EXCLUDED_COMPONENT_FIELDS:
            value = getattr(component, field)
            if value:
                parts.append(str(value))
        for link in component.licence_links:
            parts.extend((link.licence, link.url))
    for delta in inventory.capability_deltas:
        parts.extend((delta.source_identity, delta.capability, delta.effect))
    for stack in (*inventory.supported_stack_tuples, *inventory.declared_stack_tuples):
        parts.extend((stack.name, stack.support_window or "", stack.pending_reason or ""))
    for component in inventory.components:
        for declaration in component.compatibility:
            parts.extend((declaration.stack_name, ", ".join(declaration.versions), declaration.reason or ""))
    return "\n".join(parts)


def _copy_surfaces() -> dict[str, str]:
    return {
        "locale:ComponentsView": _locale_block(),
        "frontend:ComponentsView.vue template": _vue_template(VIEW_PATH),
        "frontend:manifest feat-components": _manifest_feature_copy(),
        "inventory:buyer-facing fields": _inventory_buyer_strings(),
    }


def test_components_copy_has_no_excluded_buyer_terms() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        terms = find_excluded_terms(text)
        if terms:
            offenders.append(f"  {name}: excluded buyer term {', '.join(terms)}")
    assert not offenders, "the Components copy surface uses excluded buyer terminology:\n" + "\n".join(offenders)


def test_components_copy_detector_flags_injected_excluded_terms() -> None:
    surfaces = _copy_surfaces()
    survivors = [name for name, text in surfaces.items() if not find_excluded_terms(text + "\nThe adapter binds this port in the software factory stack.")]
    assert not survivors, "these Components copy surfaces did not fail closed on injected excluded terminology: " + ", ".join(survivors)
    assert find_excluded_terms(_locale_block() + '\n"Injected": "The adapter binds this port."')
    assert find_excluded_terms(_vue_template(VIEW_PATH) + "\n<p>The control plane owns this.</p>")


def test_components_curatorial_health_is_labelled_a_curation_signal_not_readiness() -> None:
    assert CURATORIAL_HEALTH_SIGNAL == "curation_only"
    assert "not a readiness assessment" in CURATORIAL_HEALTH_NOTE.lower()
    template = _vue_template(VIEW_PATH)
    assert "inventory.curatorial_health_note" in template
    assert "components-curatorial-health-note" in template
    assert "curatorial health" in _locale_block().lower()


def test_components_compatibility_copy_names_supported_versions_and_unsupported_reasons_in_plain_wording() -> None:
    locale = _locale_block()
    assert '"compatibility_compatible": "Declared compatible"' in locale
    assert '"compatibility_incompatible": "Declared not compatible"' in locale
    assert "compatibility_declared_basis" in locale
    assert "compatibility_load_error" in locale
    assert "compatibility_invalid_response" in locale
    assert "not a runtime compatibility check" in locale
    template = _vue_template(VIEW_PATH)
    assert "components-compatibility-check" in template
    assert "components-item-compatibility" in template
    assert "components-compatibility-basis" in template
    assert not find_excluded_terms(locale + "\n" + _inventory_buyer_strings())


def test_components_delta_sentence_is_one_plain_sentence_without_excluded_terms() -> None:
    locale = _locale_block()
    assert '"{source} is missing the {requirement} capability {capability}, so {effect}."' in locale
    assert "capability_deltas_help" in locale
    sentence_surface = locale + "\n" + _inventory_buyer_strings()
    assert not find_excluded_terms(sentence_surface)
