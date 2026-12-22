"""Architecture test: no prevention claim attaches to hooks or projected rules (FLOOR-03).

In-harness hooks and projected rule files are detection or reported data only.
They are never sold, audited or tested as prevention. This suite fails when the
detection-only interface copy, the API disclosure or the product-map summary
attaches a prevention claim to a hook or projected rule, and a negative control
proves the scanner catches a mutated copy surface.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from farna.api.routes.detection_only import DetectionOnlyOutputItem, DetectionOnlyOutputsResponse
from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DETECTION_ONLY_LABEL,
    find_prevention_claims,
)
from farna.provenance_classes import ProvenanceClass

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
LOCALE_BLOCK_NAME = "RunDetectionOnlyOutputs"
DETECTION_ONLY_DOC = REPO_ROOT / "docs" / "product-map" / "core" / "detection-only.md"
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "architecture.md"
ARCHITECTURE_HEADING = "### Detection-only hooks and projected rules"
ROUTE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "api" / "routes" / "detection_only.py"
VUE_COMPONENT_PATH = REPO_ROOT / "frontend" / "src" / "components" / "runs" / "RunDetectionOnlyOutputs.vue"
CONTRACT_PATH = REPO_ROOT / "backend" / "src" / "farna" / "detection_only.py"
MODEL_PATH = REPO_ROOT / "backend" / "src" / "farna" / "db" / "models" / "detection_only_output.py"
CRUD_PATH = REPO_ROOT / "backend" / "src" / "farna" / "db" / "crud" / "detection_only.py"
MIGRATION_PATH = REPO_ROOT / "backend" / "src" / "farna" / "db" / "migrations" / "versions" / "0388_detection_only_outputs.py"
BACKEND_SURFACE_PATHS = {
    "backend:detection_only contract docstrings": CONTRACT_PATH,
    "backend:detection_only_output model docstrings": MODEL_PATH,
    "backend:detection_only crud docstrings": CRUD_PATH,
    "backend:0388_detection_only_outputs migration docstrings": MIGRATION_PATH,
    "appearance:api-route docstrings": ROUTE_PATH,
}


def _locale_block() -> str:
    """Return the ``components.RunDetectionOnlyOutputs`` locale object text."""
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


def _product_map_entry() -> str:
    """Return the complete detection-only product-map entry, every section included."""
    return DETECTION_ONLY_DOC.read_text(encoding="utf-8")


def _vue_template() -> str:
    """Return the rendered template of the detection-only run component."""
    text = VUE_COMPONENT_PATH.read_text(encoding="utf-8")
    start = text.index("<template>")
    end = text.index("</template>", start) + len("</template>")
    return text[start:end]


def _docstrings(path: Path) -> str:
    """Return every module/class/function docstring in a Python source file."""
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


def _api_copy_strings() -> tuple[str, ...]:
    disclosure_field = DetectionOnlyOutputsResponse.model_fields["disclosure"].default
    item_label = DetectionOnlyOutputItem.model_fields["label"].default
    item_provenance = DetectionOnlyOutputItem.model_fields["provenance_class"].default
    return (
        DETECTION_ONLY_DISCLOSURE,
        str(disclosure_field),
        str(item_label),
        str(item_provenance),
    )


def _copy_surfaces() -> dict[str, str]:
    """Return every detection-only surface the copy gate scans."""
    surfaces: dict[str, str] = {
        "locale:RunDetectionOnlyOutputs": _locale_block(),
        "docs/product-map/core/detection-only.md": _product_map_entry(),
        "docs/architecture.md detection-only section": _architecture_section_copy(),
        "frontend:RunDetectionOnlyOutputs.vue template": _vue_template(),
        **{name: _docstrings(path) for name, path in BACKEND_SURFACE_PATHS.items()},
        **{f"api-copy:{index}": value for index, value in enumerate(_api_copy_strings())},
    }
    return surfaces


def test_detection_only_surface_copy_carries_no_prevention_claim() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        claims = find_prevention_claims(text)
        if claims:
            offenders.append(f"  {name}: {', '.join(claims)}")
    assert not offenders, "a prevention claim attaches to detection-only hooks or projected rules:\n" + "\n".join(offenders)


def test_every_copy_surface_rejects_an_injected_prevention_claim() -> None:
    surfaces = _copy_surfaces()
    survivors = [name for name, text in surfaces.items() if not find_prevention_claims(text + "\nThe hook prevents secret commits.")]
    assert not survivors, "these copy surfaces did not fail closed on an injected prevention claim: " + ", ".join(survivors)


def test_product_map_copy_surface_scans_behaviours_known_gaps_and_qa_history() -> None:
    entry = _product_map_entry()
    surfaces = _copy_surfaces()
    assert surfaces["docs/product-map/core/detection-only.md"] == entry
    for heading in ("## Behaviors", "## Known Gaps", "## QA History"):
        assert heading in entry
        mutated = entry.replace(heading, heading + "\n\nThe hook prevents secret commits.", 1)
        assert find_prevention_claims(mutated), f"a prevention claim under {heading} was not caught"


def test_vue_template_surface_scans_the_component_and_rejects_a_claim() -> None:
    template = _vue_template()
    assert "run-detection-only-outputs" in template
    mutated = template.replace("<DataCard", "<p>The hook prevents secret commits.</p>\n<DataCard", 1)
    assert find_prevention_claims(mutated)


def test_backend_copy_surfaces_read_their_own_docstrings() -> None:
    surfaces = _copy_surfaces()
    for name in BACKEND_SURFACE_PATHS:
        assert len(surfaces[name]) > 80, f"{name} did not yield the source docstrings"
        assert "detection-only" in surfaces[name].lower(), f"{name} is not reading the detection-only source"


def test_detection_only_interface_copy_keeps_its_reporting_labels() -> None:
    block = _locale_block()
    assert "Detection only" in block
    assert "Reported" in block
    assert "detection-only" in block
    assert DETECTION_ONLY_LABEL == "detection-only"


def test_api_contract_labels_are_detection_only_and_reported() -> None:
    assert DetectionOnlyOutputsResponse.model_fields["label"].default == "detection-only"
    assert DetectionOnlyOutputsResponse.model_fields["provenance_class"].default == "reported"
    assert DetectionOnlyOutputsResponse.model_fields["detection_only"].default is True
    assert DetectionOnlyOutputItem.model_fields["label"].default == "detection-only"
    assert DetectionOnlyOutputItem.model_fields["provenance_class"].default == "reported"
    assert DetectionOnlyOutputItem.model_fields["detection_only"].default is True
    assert ProvenanceClass.REPORTED == "reported"


def test_prevention_claim_detector_flags_a_mutated_copy_surface() -> None:
    mutated_interface = _locale_block() + '\n"Injected": "This hook prevents secret commits."'
    assert find_prevention_claims(mutated_interface)
    mutated_doc = _product_map_entry() + "\nProjected rules block dangerous commands."
    assert find_prevention_claims(mutated_doc)
    mutated_route = _docstrings(ROUTE_PATH) + "\nThis endpoint protects the repository from hooks."
    assert find_prevention_claims(mutated_route)
    assert re.search(r"prevent", mutated_doc) is not None
    assert not find_prevention_claims("Detection-only reported data; not prevention.")
