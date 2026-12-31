from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

import pytest

from farna.api.routes import onboarding_reference
from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.first_run.readiness import RunnerReadiness
from farna.core.first_run.reference_stack_wizard import (
    STEP_LABELS,
    ConnectionsFacts,
    ExecutionEnvironmentFacts,
    ModelRoutingFacts,
    ReferenceStackPolicyDecision,
    ReferenceStackReceipt,
    ReferenceStackRunRefusedError,
    ReferenceStackRunRequirements,
    ReferenceStackSnapshotIdentity,
    ResolvedConnector,
    WorkspaceRulesFacts,
    build_receipt_provenance,
    build_reference_stack_preflight,
    check_reference_stack_run_requirements,
    repository_probe_declined_error,
)
from farna.core.repository_probe import ProbeOutcome, RepositoryProbeResult
from tests.architecture.test_agents_catalogue_copy import EXCLUDED_BUYER_TERMS

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
LOCALE_BLOCK_NAME = "ReferenceStackWizard"
VUE_PATH = REPO_ROOT / "frontend" / "src" / "components" / "onboarding" / "ReferenceStackWizard.vue"
ACTION_SCREEN_PATH = REPO_ROOT / "frontend" / "src" / "components" / "onboarding" / "FirstRunWizardActionScreen.vue"
RUN_FIELD_PROVENANCE_PATH = REPO_ROOT / "frontend" / "src" / "components" / "runs" / "RunFieldProvenance.vue"
COMPOSABLE_PATH = REPO_ROOT / "frontend" / "src" / "composables" / "useReferenceStackWizard.ts"
SCHEMA_PATH = REPO_ROOT / "frontend" / "src" / "lib" / "api" / "schema.ts"
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"
MANIFEST_FEATURE_MARKER = "    feat-core-first-run-wizard:\n"
ROUTE_MODULE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "api" / "routes" / "onboarding_reference.py"
WIZARD_MODULE_PATH = REPO_ROOT / "backend" / "src" / "farna" / "core" / "first_run" / "reference_stack_wizard.py"
SCHEMA_MODEL_NAMES = (
    "ReferenceStackStep",
    "ReferenceStackStopState",
    "ReferenceStackPreflight",
    "ReferenceStackSnapshotIdentity",
    "ReferenceStackPolicyDecision",
    "ReferenceStackReceipt",
    "ReferenceStackRunRequest",
)
SCHEMA_ROUTE_PATHS = (
    "/api/v1/onboarding/reference-stack",
    "/api/v1/onboarding/reference-stack/run",
)


def _term_forms(term: str) -> tuple[str, ...]:
    lower = term.lower()
    if lower.endswith("y"):
        return (lower, lower[:-1] + "ies")
    if lower.endswith("s"):
        return (lower, lower)
    return (lower, lower + "s")


def _find_excluded_terms(text: str) -> list[str]:
    normalised = re.sub(r"\s+", " ", re.sub(r"[_-]+", " ", text.lower()))
    found: list[str] = []
    for term in EXCLUDED_BUYER_TERMS:
        pattern = re.compile(r"\b(?:" + "|".join(re.escape(form) for form in _term_forms(term)) + r")\b")
        if pattern.search(normalised):
            found.append(term)
    return found


REFUSAL_CODES = (
    "first_run.reference_stack.tracker_connection_missing",
    "first_run.reference_stack.source_host_connection_missing",
    "first_run.reference_stack.tracker_connection_team_private",
    "first_run.reference_stack.source_host_connection_team_private",
    "first_run.reference_stack.connection_capability_missing",
    "first_run.reference_stack.model_routing_missing",
    "first_run.reference_stack.execution_environment_missing",
    "first_run.reference_stack.execution_environment_team_private",
    "first_run.reference_stack.execution_environment_not_ready",
    "first_run.reference_stack.execution_environment_unavailable",
    "first_run.reference_stack.tracker_connection_unsupported",
    "first_run.reference_stack.source_host_connection_unsupported",
    "first_run.reference_stack.connection_missing",
    "first_run.reference_stack.connection_credentials_invalid",
    "first_run.reference_stack.delivery_pending",
    "first_run.reference_stack.receipt_unavailable",
    "first_run.reference_stack.snapshot_missing",
    "first_run.reference_stack.invalid_input",
    "first_run.reference_stack.wizard_pipeline_conflict",
    "first_run.reference_stack.wizard_pipeline_archived",
    "first_run.reference_stack.wizard_pipeline_paused",
    "first_run.reference_stack.repository_probe_declined",
)


def _locale_block(block_name: str = LOCALE_BLOCK_NAME) -> str:
    text = LOCALE_PATH.read_text(encoding="utf-8")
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
    raise AssertionError(f"unbalanced locale block {block_name!r} in en-US.js")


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


def _module_strings(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    excluded: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
            for child in ast.walk(node.value):
                if isinstance(child, ast.Constant):
                    excluded.add(id(child))
    values = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in excluded]
    return "\n".join(values)


def _schema_reference_stack_copy() -> str:
    text = SCHEMA_PATH.read_text(encoding="utf-8")
    blocks: list[str] = []
    for name in SCHEMA_MODEL_NAMES:
        match = re.search(rf"(?ms)^        {re.escape(name)}: \{{.*?^        \}};", text)
        assert match is not None, f"schema.ts is missing the {name} block"
        blocks.append(match.group(0))
    for route in SCHEMA_ROUTE_PATHS:
        match = re.search(rf'(?ms)^    "{re.escape(route)}": \{{.*?^    \}};', text)
        assert match is not None, f"schema.ts is missing the {route} route block"
        blocks.append(match.group(0))
    return "\n".join(blocks)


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
    elif variant == "degraded":
        preflight = build_reference_stack_preflight(
            connections=ConnectionsFacts(tracker_connectors=("jira",), source_host_connectors=("gitlab",)),
            model_routing=ModelRoutingFacts(active_backends=("Primary",), inactive_backends=()),
            workspace_rules=WorkspaceRulesFacts(
                source_file_count=3,
                drift_state=None,
                drift_detail=None,
                compiled_digest="sha256:" + "a" * 64,
                author="python-workspace-rules",
            ),
            execution_environment=ExecutionEnvironmentFacts(
                profile_name="Kubernetes Runner",
                readiness=RunnerReadiness(
                    state="not_ready",
                    runner="Kubernetes Runner",
                    reason="The image is missing.",
                    fix="Set the image on the Runners page.",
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


def _connector(kind: str) -> ResolvedConnector:
    return ResolvedConnector(
        instance_id=uuid.uuid4(),
        connector_type_id=kind,
        allowed_operations=("read", "write"),
        visibility="org",
    )


def _refusal_copy() -> str:
    tracker = _connector("linear")
    source_host = _connector("github")
    profile_id = uuid.uuid4()

    def requirements(**overrides: object) -> ReferenceStackRunRequirements:
        values: dict[str, object] = {
            "tracker": tracker,
            "source_host": source_host,
            "environment_profile_id": profile_id,
            "active_model_backends": ("Primary",),
            "environment_ready": True,
        }
        values.update(overrides)
        return ReferenceStackRunRequirements(**values)

    refusal_variants = (
        requirements(tracker=None),
        requirements(tracker=None, tracker_team_private=True),
        requirements(tracker=None, tracker_capability_missing=True),
        requirements(source_host=None),
        requirements(source_host=None, source_host_team_private=True),
        requirements(source_host=None, source_host_capability_missing=True),
        requirements(active_model_backends=()),
        requirements(environment_profile_id=None),
        requirements(environment_profile_id=None, environment_profile_team_private=True),
        requirements(environment_ready=False),
    )
    parts: list[str] = []
    for variant in refusal_variants:
        with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
            check_reference_stack_run_requirements(variant)
        parts.append(f"{excinfo.value.code} {excinfo.value.message} {excinfo.value.remedy}")

    class _UnsupportedRow:
        connector_type_id = "not-supported"
        allowed_operations = ("read", "write")
        visibility = "org"

    for builder in (onboarding_reference._build_tracker_port, onboarding_reference._build_source_host_port):
        with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
            builder(_UnsupportedRow(), object())
        parts.append(f"{excinfo.value.code} {excinfo.value.message} {excinfo.value.remedy}")
    decline = RepositoryProbeResult(
        outcome=ProbeOutcome.DECLINE,
        stack_id="python-uv-pytest",
        stack_name="Python with uv and pytest",
        reason_code="repository_unrecognised",
        reason="The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.",
        evidence=(ProvenanceRecord(field="repository.pyproject", provenance_class=ProvenanceClass.OBSERVED, value="pyproject.toml not present"),),
    )
    probe_error = repository_probe_declined_error(decline)
    parts.append(f"{probe_error.code} {probe_error.message} {probe_error.remedy}")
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
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        outcome="created",
        outcome_method="ticket_to_pr.dedupe_lookup",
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
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        outcome="deduplicated",
        outcome_method="ticket_to_pr.delivery_status",
        branch_name="agent/far-123",
        pull_request_url=None,
        ticket_title=None,
        tracker_author="tester",
        snapshot_identity=ReferenceStackSnapshotIdentity(run_id=None, minted_at=None, snapshot_digest="sha256:" + "f" * 64),
        policy_decisions=[],
    )
    receipt = ReferenceStackReceipt(
        outcome="created",
        ticket_ref="FAR-123",
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        snapshot_identity=snapshot,
        policy_decisions=decisions,
        per_field_provenance=complete,
    )
    return "\n".join(
        [
            *(record.model_dump_json() for record in (*complete, *sparse)),
            receipt.model_dump_json(),
        ]
    )


def _copy_surfaces() -> dict[str, str]:
    return {
        "locale:ReferenceStackWizard": _locale_block(),
        "locale:components.ErrorAlert": _locale_block("ErrorAlert"),
        "locale:components.RunFieldProvenance": _locale_block("RunFieldProvenance"),
        "locale:components.onboarding.FirstRunWizard": _locale_block("FirstRunWizard"),
        "frontend:ReferenceStackWizard.vue": VUE_PATH.read_text(encoding="utf-8"),
        "frontend:FirstRunWizardActionScreen.vue": ACTION_SCREEN_PATH.read_text(encoding="utf-8"),
        "frontend:RunFieldProvenance.vue": RUN_FIELD_PROVENANCE_PATH.read_text(encoding="utf-8"),
        "frontend:useReferenceStackWizard.ts": COMPOSABLE_PATH.read_text(encoding="utf-8"),
        "manifest:feat-core-first-run-wizard": _manifest_feature_copy(),
        "backend:routes/onboarding_reference.py strings": _module_strings(ROUTE_MODULE_PATH),
        "backend:core/first_run/reference_stack_wizard.py strings": _module_strings(WIZARD_MODULE_PATH),
        "frontend:lib/api/schema.ts reference-stack descriptions": _schema_reference_stack_copy(),
        "backend:preflight ready copy": _preflight_copy("ready"),
        "backend:preflight empty copy": _preflight_copy("empty"),
        "backend:preflight incomplete copy": _preflight_copy("incomplete"),
        "backend:preflight degraded copy": _preflight_copy("degraded"),
        "backend:refusal copy": _refusal_copy(),
        "backend:receipt provenance copy": _receipt_provenance_copy(),
        "backend:step labels": "\n".join(STEP_LABELS.values()),
    }


def test_first_run_wizard_copy_carries_no_excluded_buyer_term() -> None:
    offenders: list[str] = []
    for name, text in _copy_surfaces().items():
        terms = _find_excluded_terms(text)
        if terms:
            offenders.append(f"  {name}: excluded buyer term {', '.join(terms)}")
    assert not offenders, "the first-run wizard copy surface uses excluded terms:\n" + "\n".join(offenders)


def test_first_run_wizard_copy_scans_every_refusal_code_and_error_string() -> None:
    backend_copy = _module_strings(ROUTE_MODULE_PATH) + "\n" + _module_strings(WIZARD_MODULE_PATH)
    for code in REFUSAL_CODES:
        assert code in backend_copy, f"refusal code {code} is missing from the scanned backend copy"
    assert "The setup steps could not be loaded." in _locale_block()


def test_first_run_wizard_copy_detector_flags_injected_excluded_terms() -> None:
    assert _find_excluded_terms(_locale_block() + '\n"Injected": "The adapter binds this port."')
    assert _find_excluded_terms(_vue_template() + "<p>The control plane runs a policy decision point.</p>")
    assert _find_excluded_terms(_preflight_copy("ready") + " The conformance kit ships with a software factory.")
    assert _find_excluded_terms(_refusal_copy() + " Reconnect the adapter through the control plane.")
    assert _find_excluded_terms(_receipt_provenance_copy() + " Carries a binding on this port.")
    assert _find_excluded_terms("method: binding_snapshot.canonical_digest")
    assert _find_excluded_terms("One persisted control-plane policy decision read for the receipt.")
    assert len(EXCLUDED_BUYER_TERMS) >= 10


def test_first_run_wizard_copy_names_the_five_buyer_facing_steps() -> None:
    labels = [STEP_LABELS[key] for key in STEP_LABELS]
    assert labels == ["Connections", "Model routing", "Workspace rules", "Execution environment", "Components"]
    locale_copy = _locale_block()
    assert "governed ticket-to-PR" in locale_copy
