"""Architecture check: no prevention claim attaches to the Workspace rules surface.

Projected rule files and hook outputs are reported detection-only data. This
suite fails when the Workspace rules interface copy, API labels, route or view
docstrings, product-map entry or architecture section attaches a prevention
claim to projected rules or hooks, and the negative controls prove the scanner
catches a mutated copy surface.
"""

from __future__ import annotations

import ast
from pathlib import Path

from farna.api.routes.workspace_rules import WorkspaceRulesResponse
from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DETECTION_ONLY_LABEL,
    find_prevention_claims,
)
from farna.provenance_classes import ProvenanceClass
from tests.architecture.test_agents_catalogue_copy import find_excluded_terms

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
LOCALE_BLOCK_NAME = "WorkspaceRulesView"
PRODUCT_MAP_DOC = REPO_ROOT / "docs" / "product-map" / "core" / "workspace-rules.md"
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "architecture.md"
ARCHITECTURE_HEADING = "### Workspace rules surface"
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"
VUE_VIEW_PATH = REPO_ROOT / "frontend" / "src" / "views" / "WorkspaceRulesView.vue"
ROUTE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "api" / "routes" / "workspace_rules.py"
VIEW_BUILDER_PATH = REPO_ROOT / "backend" / "src" / "farna" / "composition_root" / "workspace_rules.py"
HELPER_PATH = REPO_ROOT / "backend" / "src" / "farna" / "workspace_rules.py"
CRUD_PATH = REPO_ROOT / "backend" / "src" / "farna" / "db" / "crud" / "workspace_rules.py"
MIGRATION_PATH = REPO_ROOT / "backend" / "src" / "farna" / "db" / "migrations" / "versions" / "0400_workspace_rules.py"
BACKEND_SURFACE_PATHS = {
    "backend:workspace rules route docstrings": ROUTE_PATH,
    "backend:workspace rules view docstrings": VIEW_BUILDER_PATH,
    "backend:workspace rules helper docstrings": HELPER_PATH,
    "backend:workspace rules crud docstrings": CRUD_PATH,
    "backend:0400_workspace_rules migration docstrings": MIGRATION_PATH,
}


def _locale_block() -> str:
    """Return the ``views.WorkspaceRulesView`` locale block text."""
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


def _vue_template() -> str:
    text = VUE_VIEW_PATH.read_text(encoding="utf-8")
    start = text.index("<template>")
    end = text.index("</template>", start) + len("</template>")
    return text[start:end]


def _docstrings(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node)
            if doc:
                parts.append(doc)
    return "\n".join(parts)


def _architecture_section_copy() -> str:
    text = ARCHITECTURE_DOC.read_text(encoding="utf-8")
    start = text.index(ARCHITECTURE_HEADING)
    end = text.find("\n### ", start + len(ARCHITECTURE_HEADING))
    return text[start:] if end == -1 else text[start:end]


def _manifest_feature_copy() -> str:
    text = MANIFEST_PATH.read_text(encoding="utf-8")
    marker = "    feat-core-workspace-rules:\n"
    start = text.index(marker)
    end = text.find("\n    feat-", start + len(marker))
    return text[start:] if end == -1 else text[start:end]


def _api_copy_strings() -> tuple[str, ...]:
    return (
        DETECTION_ONLY_DISCLOSURE,
        str(WorkspaceRulesResponse.model_fields["disclosure"].default),
        str(WorkspaceRulesResponse.model_fields["label"].default),
        str(WorkspaceRulesResponse.model_fields["provenance_class"].default),
        str(WorkspaceRulesResponse.model_fields["detection_only"].default),
    )


def _copy_surfaces() -> dict[str, str]:
    surfaces: dict[str, str] = {
        "locale:WorkspaceRulesView": _locale_block(),
        "frontend:WorkspaceRulesView.vue template": _vue_template(),
        "docs/product-map/core/workspace-rules.md": PRODUCT_MAP_DOC.read_text(encoding="utf-8"),
        "docs/architecture.md workspace rules section": _architecture_section_copy(),
        "frontend:manifest feat-core-workspace-rules": _manifest_feature_copy(),
        **{name: _docstrings(path) for name, path in BACKEND_SURFACE_PATHS.items()},
        **{f"api-copy:{index}": value for index, value in enumerate(_api_copy_strings())},
    }
    return surfaces


def test_workspace_rules_copy_carries_no_prevention_claim_or_excluded_buyer_term() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        claims = find_prevention_claims(text)
        if claims:
            offenders.append(f"  {name}: prevention claim {', '.join(claims)}")
    for name in ("locale:WorkspaceRulesView", "frontend:WorkspaceRulesView.vue template"):
        terms = find_excluded_terms(_copy_surfaces()[name])
        if terms:
            offenders.append(f"  {name}: excluded buyer term {', '.join(terms)}")
    assert not offenders, "the Workspace rules copy surface violates the copy contract:\n" + "\n".join(offenders)


def test_workspace_rules_copy_detector_flags_injected_prevention_claims() -> None:
    surfaces = _copy_surfaces()
    survivors = [name for name, text in surfaces.items() if not find_prevention_claims(text + "\nThe projected rule prevents secret commits.")]
    assert not survivors, "these copy surfaces did not fail closed on an injected prevention claim: " + ", ".join(survivors)
    assert find_prevention_claims(_vue_template() + "\n<p>The hook prevents secret commits.</p>")
    assert find_prevention_claims(_locale_block() + '\n"Injected": "This hook blocks unsafe commits."')
    assert find_excluded_terms(_locale_block() + '\n"Injected": "The adapter binds this port."')


def test_workspace_rules_api_contract_labels_are_reported_detection_only() -> None:
    assert WorkspaceRulesResponse.model_fields["label"].default == DETECTION_ONLY_LABEL
    assert WorkspaceRulesResponse.model_fields["provenance_class"].default == ProvenanceClass.REPORTED
    assert WorkspaceRulesResponse.model_fields["detection_only"].default is True
    assert WorkspaceRulesResponse.model_fields["disclosure"].default == DETECTION_ONLY_DISCLOSURE
    block = _locale_block()
    assert "Detection only" in block
    assert "Reported" in block
    assert "projected" in block.lower()
    assert "hook outputs" in block.lower()


def test_workspace_rules_route_reuses_canonical_detection_only_label() -> None:
    """The route must import the canonical label rather than re-declare it."""
    tree = ast.parse(ROUTE_PATH.read_text(encoding="utf-8"))
    imported = {alias.name for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "farna.detection_only" for alias in node.names}
    assert "DETECTION_ONLY_LABEL" in imported
