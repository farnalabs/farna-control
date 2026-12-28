"""Architecture check: first-run wizard buyer copy carries no excluded terms.

The first-run wizard's locale block, Vue template, manifest feature entry and
backend response copy are buyer-facing. Excluded internal terms never appear in
them, and the negative control proves the scanner catches an injected term.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from farna.core.first_run.readiness import RunnerReadiness
from farna.core.first_run.reference_stack_wizard import (
    STEP_LABELS,
    ConnectionsFacts,
    ExecutionEnvironmentFacts,
    ModelRoutingFacts,
    ReferenceStackPolicyDecision,
    ReferenceStackRunRefusedError,
    ReferenceStackRunRequirements,
    ReferenceStackSnapshotIdentity,
    WorkspaceRulesFacts,
    build_receipt_provenance,
    build_reference_stack_preflight,
    check_reference_stack_run_requirements,
)
from tests.architecture.test_agents_catalogue_copy import EXCLUDED_BUYER_TERMS, find_excluded_terms

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
LOCALE_BLOCK_NAME = "ReferenceStackWizard"
VUE_PATH = REPO_ROOT / "frontend" / "src" / "components" / "onboarding" / "ReferenceStackWizard.vue"
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"
MANIFEST_FEATURE_MARKER = "    feat-core-first-run-wizard:\n"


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


def _vue_template() -> str:
    text = VUE_PATH.read_text(encoding="utf-8")
    start = text.index("<template>")
    end = text.index("</template>", start) + len("</template>")
    return text[start:end]


def _manifest_feature_copy() -> str:
    text = MANIFEST_PATH.read_text(encoding="utf-8")
    start = text.index(MANIFEST_FEATURE_MARKER)
    end = text.find("\n    feat-", start + len(MANIFEST_FEATURE_MARKER))
    return text[start:] if end == -1 else text[start:end]


def _preflight_copy(variant: str) -> str:
    common = {
        "manifest": None,
    }
    if variant == "ready":
        preflight = build_reference_stack_preflight(
            connections=ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=("github",)),
            model_routing=ModelRoutingFacts(active_backends=("Primary",), inactive_backends=()),
            workspace_rules=WorkspaceRulesFacts(
                source_file_count=2,
                drift_state="in_sync",
                drift_detail="digests match",
                compiled_digest="sha256:" + "b" * 64,
                author="python-workspace-rules",
            ),
            execution_environment=ExecutionEnvironmentFacts(
                profile_name="Bundled Runner (Docker)",
                readiness=RunnerReadiness(state="ready", runner="Bundled Runner (Docker)", reason=None, fix=None),
            ),
            **common,
        )
    elif variant == "empty":
        preflight = build_reference_stack_preflight(
            connections=ConnectionsFacts(tracker_connectors=(), source_host_connectors=()),
            model_routing=ModelRoutingFacts(active_backends=(), inactive_backends=()),
            workspace_rules=WorkspaceRulesFacts(
                source_file_count=0,
                drift_state=None,
                drift_detail=None,
                compiled_digest=None,
                author="python-workspace-rules",
            ),
            execution_environment=ExecutionEnvironmentFacts(
                profile_name=None,
                readiness=RunnerReadiness(
                    state="not_ready",
                    runner=None,
                    reason="No runner profile exists.",
                    fix="Create a profile on the Runners page.",
                ),
            ),
            **common,
        )
    else:
        preflight = build_reference_stack_preflight(
            connections=ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=()),
            model_routing=ModelRoutingFacts(active_backends=(), inactive_backends=("Primary",)),
            workspace_rules=WorkspaceRulesFacts(
                source_file_count=1,
                drift_state="source_changed",
                drift_detail="repository source changed",
                compiled_digest="sha256:" + "c" * 64,
                author="python-workspace-rules",
            ),
            execution_environment=ExecutionEnvironmentFacts(
                profile_name="Bundled Runner (Docker)",
                readiness=RunnerReadiness(state="unknown", runner="bundled-runner", reason="probe stale", fix=None),
            ),
            **common,
        )
    return preflight.model_dump_json()


def _refusal_copy() -> str:
    parts: list[str] = []
    missing_variants = (
        ReferenceStackRunRequirements(tracker=None, source_host=None, environment_profile_id=None),
        ReferenceStackRunRequirements(tracker=None, source_host=None, environment_profile_id=uuid.uuid4()),
    )
    for requirements in missing_variants:
        with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
            check_reference_stack_run_requirements(requirements)
        parts.append(f"{excinfo.value.code} {excinfo.value.message} {excinfo.value.remedy}")
    return "\n".join(parts)


def _receipt_provenance_copy() -> str:
    snapshot = ReferenceStackSnapshotIdentity(
        run_id="run-1",
        minted_at="2026-12-28T10:00:00Z",
        snapshot_digest="sha256:" + "d" * 64,
    )
    decisions = [
        ReferenceStackPolicyDecision(
            decision_id="decision-1",
            action="tool.invoke",
            outcome="allow",
            reason="allowed by workspace policy",
            policy_bundle_id="bundle-1",
            policy_bundle_version="3",
            policy_bundle_digest="sha256:" + "e" * 64,
        )
    ]
    complete = build_receipt_provenance(
        run_id=uuid.uuid4(),
        ticket_ref="FAR-123",
        outcome="created",
        branch_name="agent/far-123",
        pull_request_url="https://github.com/acme/repo/pull/1",
        ticket_title="Add a feature",
        tracker_author="tester",
        snapshot_identity=snapshot,
        policy_decisions=decisions,
    )
    sparse = build_receipt_provenance(
        run_id=uuid.uuid4(),
        ticket_ref="FAR-123",
        outcome="deduplicated",
        branch_name="agent/far-123",
        pull_request_url=None,
        ticket_title=None,
        tracker_author="tester",
        snapshot_identity=ReferenceStackSnapshotIdentity(run_id=None, minted_at=None, snapshot_digest="sha256:" + "f" * 64),
        policy_decisions=[],
    )
    return "\n".join(record.model_dump_json() for record in (*complete, *sparse))


def _copy_surfaces() -> dict[str, str]:
    return {
        "locale:ReferenceStackWizard": _locale_block(),
        "frontend:ReferenceStackWizard.vue template": _vue_template(),
        "manifest:feat-core-first-run-wizard": _manifest_feature_copy(),
        "backend:preflight ready copy": _preflight_copy("ready"),
        "backend:preflight empty copy": _preflight_copy("empty"),
        "backend:preflight incomplete copy": _preflight_copy("incomplete"),
        "backend:refusal copy": _refusal_copy(),
        "backend:receipt provenance copy": _receipt_provenance_copy(),
        "backend:step labels": "\n".join(STEP_LABELS.values()),
    }


def test_first_run_wizard_copy_carries_no_excluded_buyer_term() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        terms = find_excluded_terms(text)
        if terms:
            offenders.append(f"  {name}: excluded buyer term {', '.join(terms)}")
    assert not offenders, "the first-run wizard copy surface uses excluded terms:\n" + "\n".join(offenders)


def test_first_run_wizard_copy_detector_flags_injected_excluded_terms() -> None:
    assert find_excluded_terms(_locale_block() + '\n"Injected": "The adapter binds this port."')
    assert find_excluded_terms(_vue_template() + "<p>The control plane runs a policy decision point.</p>")
    assert find_excluded_terms(_preflight_copy("ready") + " The conformance kit ships with a software factory.")
    assert len(EXCLUDED_BUYER_TERMS) >= 10


def test_first_run_wizard_copy_names_the_five_buyer_facing_steps() -> None:
    labels = [STEP_LABELS[key] for key in STEP_LABELS]
    assert labels == ["Connections", "Model routing", "Workspace rules", "Execution environment", "Components"]
    locale_copy = _locale_block()
    assert "governed ticket-to-PR" in locale_copy
