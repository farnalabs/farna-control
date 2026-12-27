"""Architecture test: metadata-only Agent activity copy (RUN-02).

The Agent activity view is metadata and configuration only. Its interface copy
must never use the excluded phrase "see every internals" or any equivalent
raw-internals claim that promises seeing inside an agent runtime. This check
fails when such a claim appears on a shipped Agent activity copy surface, and
a negative control proves the detector catches mutated copy.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from farna.api.routes.agent_activity import AgentActivityCaptureRecord, AgentActivityResponse
from farna.capture.activity import AGENT_ACTIVITY_CAPTURE_SCOPE, AGENT_ACTIVITY_SCOPE_NOTE

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
VIEW_PATH = REPO_ROOT / "frontend" / "src" / "views" / "RunAgentActivityView.vue"
RECORD_COMPONENT_PATH = REPO_ROOT / "frontend" / "src" / "components" / "runs" / "AgentActivityRecord.vue"
ROUTE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "api" / "routes" / "agent_activity.py"
ACTIVITY_CORE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "capture" / "activity.py"

_LOCALE_BLOCKS = ("RunDetailView", "RunAgentActivityView", "AgentActivityRecord")

_EXCLUDED_RAW_INTERNALS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("see every internals", re.compile(r"\bsee\s+every\s+internals?\b")),
    ("every internals", re.compile(r"\bevery\s+internals?\b")),
    ("all internals", re.compile(r"\b(?:see|view|inspect|read|show|expose)\s+(?:all|the)\s+internals?\b")),
    ("raw internals", re.compile(r"\braw\s+internals?\b")),
    ("see inside agent runtime", re.compile(r"\b(?:see|look|view|read|inspect)\s+inside\s+(?:the\s+)?(?:agent|runtime|model)\b")),
    ("see what agent is thinking", re.compile(r"\b(?:see|watch|read|view)\s+what\s+(?:the\s+)?(?:agent|model)\s+is\s+think(?:ing)?\b")),
    ("watch agent think", re.compile(r"\bwatch\s+(?:the\s+)?(?:agent|model)\s+think\b")),
    ("live reasoning", re.compile(r"\blive\s+reasoning\b")),
    ("raw reasoning", re.compile(r"\braw\s+reasoning\b")),
    ("chain of thought", re.compile(r"\bchain[\s-]of[\s-]thought\b")),
    ("private runtime state", re.compile(r"\bprivate\s+runtime\s+state\b")),
    ("internal monologue", re.compile(r"\binternal\s+monologue\b")),
    ("agent memory", re.compile(r"\bagent(?:'s)?\s+(?:private\s+)?memor(?:y|ies)\b")),
    ("raw memory", re.compile(r"\braw\s+memor(?:y|ies)\b")),
)


def find_raw_internals_claims(text: str) -> list[str]:
    """Return every raw-internals claim found in *text* (case-insensitive)."""
    lowered = re.sub(r"\s+", " ", text.lower())
    found: list[str] = []
    for label, pattern in _EXCLUDED_RAW_INTERNALS_PATTERNS:
        if pattern.search(lowered):
            found.append(label)
    return found


def _locale_block(locale_text: str, block_name: str) -> str:
    marker = f'"{block_name}": {{'
    start = locale_text.index(marker)
    depth = 0
    in_string = False
    escaped = False
    for index in range(start + len(marker) - 1, len(locale_text)):
        char = locale_text[index]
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
                return locale_text[start : index + 1]
    raise AssertionError(f"unbalanced locale block {block_name!r}")


_TEMPLATE_TAG = re.compile(r"<template\b[^>]*>|</template\s*>")


def _vue_template(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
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
    raise AssertionError(f"unbalanced template block in {path}")


def _docstrings(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node)
            if doc:
                parts.append(doc)
    return "\n".join(parts)


def _copy_surfaces() -> dict[str, str]:
    locale_text = LOCALE_PATH.read_text(encoding="utf-8")
    surfaces = {f"locale:{block}": _locale_block(locale_text, block) for block in _LOCALE_BLOCKS}
    surfaces["frontend:RunAgentActivityView.vue template"] = _vue_template(VIEW_PATH)
    surfaces["frontend:AgentActivityRecord.vue template"] = _vue_template(RECORD_COMPONENT_PATH)
    surfaces["backend:agent_activity route docstrings"] = _docstrings(ROUTE_PATH)
    surfaces["backend:capture activity docstrings"] = _docstrings(ACTIVITY_CORE_PATH)
    surfaces["api:scope_note"] = str(AgentActivityResponse.model_fields["scope_note"].default)
    surfaces["api:scope_constant"] = AGENT_ACTIVITY_SCOPE_NOTE
    surfaces["api:capture_scope"] = str(AgentActivityResponse.model_fields["capture_scope"].default)
    surfaces["api:capture_record_fields"] = str(AgentActivityCaptureRecord.model_fields["fields"].annotation)
    return surfaces


def test_agent_activity_interface_copy_has_no_raw_internals_claim() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        claims = find_raw_internals_claims(text)
        if claims:
            offenders.append(f"  {name}: {', '.join(claims)}")
    assert not offenders, "a raw-internals claim appears in Agent activity interface copy:\n" + "\n".join(offenders)


def test_every_agent_activity_copy_surface_rejects_an_injected_raw_internals_claim() -> None:
    survivors: list[str] = []
    for name, text in _copy_surfaces().items():
        if not find_raw_internals_claims(text + "\nSee every internals."):
            survivors.append(name)
    assert not survivors, "these Agent activity copy surfaces did not fail closed on an injected raw-internals claim: " + ", ".join(survivors)


def test_raw_internals_detector_flags_excluded_phrase_and_equivalents() -> None:
    samples = (
        "See every internals of your agent run.",
        "See every internal thought.",
        "View all internals of the runtime.",
        "Look inside the agent runtime.",
        "Watch the agent think in real time.",
        "Stream the live reasoning and chain of thought.",
        "Show private runtime state and agent memory.",
        "Read the raw internals.",
    )
    for sample in samples:
        assert find_raw_internals_claims(sample), f"raw-internals claim escaped the gate: {sample!r}"
    assert not find_raw_internals_claims("Allowlisted metadata and configuration only. Records outside the allowlist are withheld.")


def test_agent_activity_scope_copy_states_metadata_and_configuration_only() -> None:
    assert AGENT_ACTIVITY_CAPTURE_SCOPE == "metadata_and_configuration"
    assert "metadata and configuration only" in AGENT_ACTIVITY_SCOPE_NOTE.lower()
    locale_blocks = [text for name, text in _copy_surfaces().items() if name.startswith("locale:")]
    combined = "\n".join(locale_blocks).lower()
    assert "metadata and configuration only" in combined
    assert "capture degraded" in combined


def test_agent_activity_copy_surfaces_read_their_own_sources() -> None:
    surfaces = _copy_surfaces()
    assert "scope" in surfaces["frontend:RunAgentActivityView.vue template"].lower()
    assert "agent-activity-record" in surfaces["frontend:AgentActivityRecord.vue template"]
    assert "allowlist" in surfaces["backend:agent_activity route docstrings"].lower()
    assert "allowlist" in surfaces["backend:capture activity docstrings"].lower()
    view_text = VIEW_PATH.read_text(encoding="utf-8")
    assert 'data-testid="agent-activity-title"' in view_text
